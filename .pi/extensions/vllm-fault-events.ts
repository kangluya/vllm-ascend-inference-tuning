import {
	createServer,
	request as httpRequest,
	type IncomingMessage,
	type ServerResponse,
} from "node:http";
import { request as httpsRequest } from "node:https";
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, readdir, rename, unlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const MAX_BODY_BYTES = 64 * 1024;
const DEPLOYMENT_KEY = /^[A-Za-z0-9._-]{1,128}$/;
const INCIDENT_ID = /^[A-Za-z0-9._-]{1,128}$/;

type Route = {
	deploymentDir: string;
	controlHost?: string;
	collectorEndpoint?: string;
	sessionId: string;
};

type FaultEvent = {
	schema_version?: number;
	deployment_key: string;
	incident_id: string;
	event_path: string;
	summary?: Record<string, unknown>;
};

const diagnosisSchema = Type.Object({
	summary: Type.String({ description: "面板诊断标题和结论摘要" }),
	root_cause_category: Type.String({
		description: "稳定的根因分类；尚未确认时填写 undetermined",
	}),
	root_cause: Type.String({ description: "根因或当前最合理的原因说明" }),
	confidence: Type.Optional(Type.String({ description: "high、medium 或 low" })),
	evidence: Type.Array(Type.String(), {
		description: "支持诊断结论的证据描述或事件证据引用",
	}),
	uncertainties: Type.Optional(
		Type.Array(Type.String(), { description: "仍需确认的问题" }),
	),
	excluded_hypotheses: Type.Optional(
		Type.Array(Type.String(), { description: "已经排除的故障假设" }),
	),
});

const recoveryStepSchema = Type.Object({
	step_id: Type.Optional(Type.String()),
	title: Type.String({ description: "可直接展示的步骤名称" }),
	status: Type.String({
		description: "pending、running、completed、failed 或 skipped",
	}),
	action: Type.Optional(Type.String()),
	reason: Type.Optional(Type.String()),
	observations: Type.Optional(Type.Array(Type.String())),
	success_criteria: Type.Optional(Type.Array(Type.String())),
	next_on_failure: Type.Optional(Type.String()),
});

const recoveryPlanSchema = Type.Object({
	strategy: Type.String({ description: "恢复策略名称，例如 restart_service" }),
	requires_user_approval: Type.Boolean({
		description: "执行该方案前是否需要用户确认",
	}),
	current_step_id: Type.Optional(Type.String()),
	steps: Type.Array(recoveryStepSchema, {
		description: "结构化恢复步骤；不能使用纯字符串数组",
	}),
});

let server: ReturnType<typeof createServer> | undefined;
let collectorRetryTimer: ReturnType<typeof setInterval> | undefined;
let currentContext: ExtensionContext | undefined;
const routes = new Map<string, Route>();
const delivered = new Set<string>();
const collectorOutbox =
	process.env.BOOM_DASHBOARD_OUTBOX ||
	join(process.cwd(), ".pi", "fault-dashboard-outbox");

async function postJson(
	endpoint: string,
	payload: Record<string, unknown>,
): Promise<Record<string, unknown>> {
	const target = new URL("/api/v1/incidents/events", endpoint);
	const body = JSON.stringify(payload);
	const token = process.env.BOOM_DASHBOARD_TOKEN;
	const requestFn = target.protocol === "https:" ? httpsRequest : httpRequest;
	return await new Promise<Record<string, unknown>>((resolve, reject) => {
		const request = requestFn(
			target,
			{
				method: "POST",
				headers: {
					"Content-Type": "application/json",
					"Content-Length": Buffer.byteLength(body),
					...(token ? { Authorization: "Bearer " + token } : {}),
				},
				timeout: 5000,
			},
			(response) => {
				const chunks: Buffer[] = [];
				response.on("data", (chunk) => chunks.push(Buffer.from(chunk)));
				response.on("end", () => {
					const text = Buffer.concat(chunks).toString("utf8");
					let value: Record<string, unknown> = {};
					try {
						value = text ? (JSON.parse(text) as Record<string, unknown>) : {};
					} catch {
						value = { response: text };
					}
					if ((response.statusCode ?? 500) >= 300) {
						reject(
							new Error(
								"collector returned HTTP " + (response.statusCode ?? 500),
							),
						);
						return;
					}
					resolve(value);
				});
			},
		);
		request.on("timeout", () => request.destroy(new Error("collector request timed out")));
		request.on("error", reject);
		request.end(body);
	});
}

async function queueCollectorEvent(
	endpoint: string,
	payload: Record<string, unknown>,
): Promise<{ delivered: boolean; path: string }> {
	await mkdir(collectorOutbox, { recursive: true });
	const eventId = String(payload.event_id || "pi-" + randomUUID());
	const path = join(collectorOutbox, eventId + ".json");
	const temporary = path + ".tmp";
	await writeFile(
		temporary,
		JSON.stringify({ endpoint, payload }, null, 2) + "\n",
		"utf8",
	);
	await rename(temporary, path);
	try {
		await postJson(endpoint, payload);
		await unlink(path);
		return { delivered: true, path };
	} catch {
		return { delivered: false, path };
	}
}

async function relayDetectedIncident(
	route: Route,
	event: FaultEvent,
): Promise<void> {
	if (!route.collectorEndpoint) return;
	const eventId =
		"relay-" +
		createHash("sha256")
			.update(event.deployment_key + ":" + event.incident_id)
			.digest("hex")
			.slice(0, 40);
	const summary = event.summary || {};
	const payload: Record<string, unknown> = {
		schema_version: 1,
		event_id: eventId,
		source: "monitor",
		actor_id: route.sessionId,
		transport: "pi_relay",
		deployment_key: event.deployment_key,
		incident_id: event.incident_id,
		event_type: "incident_detected",
		status: "detected",
		occurred_at: new Date().toISOString(),
		summary: "Pi 已转发监控进程检测到的新故障事件",
		...(typeof summary.service === "string" ? { service: summary.service } : {}),
		...(typeof summary.node === "string" ? { node: summary.node } : {}),
		...(Array.isArray(summary.signals) ? { signals: summary.signals } : {}),
	};
	await queueCollectorEvent(route.collectorEndpoint, payload);
}

async function flushCollectorOutbox(): Promise<void> {
	let names: string[];
	try {
		names = await readdir(collectorOutbox);
	} catch {
		return;
	}
	for (const name of names.filter((value) => value.endsWith(".json")).sort()) {
		const path = join(collectorOutbox, name);
		try {
			const envelope = JSON.parse(await readFile(path, "utf8")) as {
				endpoint?: unknown;
				payload?: unknown;
			};
			if (
				typeof envelope.endpoint !== "string" ||
				!envelope.payload ||
				typeof envelope.payload !== "object"
			) {
				await unlink(path);
				continue;
			}
			await postJson(
				envelope.endpoint,
				envelope.payload as Record<string, unknown>,
			);
			await unlink(path);
		} catch {
			// Leave the envelope for the next retry.
		}
	}
}

function validRelativePath(value: string): boolean {
	return (
		value.length > 0 &&
		!value.startsWith("/") &&
		!value.includes("\\\\") &&
		!value.split("/").includes("..")
	);
}

function sendJson(response: ServerResponse, status: number, payload: unknown): void {
	const body = JSON.stringify(payload);
	response.statusCode = status;
	response.setHeader("Content-Type", "application/json");
	response.setHeader("Content-Length", Buffer.byteLength(body));
	response.end(body);
}

async function readBody(request: IncomingMessage): Promise<string> {
	const chunks: Buffer[] = [];
	let size = 0;
	for await (const chunk of request) {
		const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
		size += buffer.length;
		if (size > MAX_BODY_BYTES) {
			throw new Error("request body is too large");
		}
		chunks.push(buffer);
	}
	return Buffer.concat(chunks).toString("utf8");
}

function parseFaultEvent(value: unknown): FaultEvent {
	if (!value || typeof value !== "object") {
		throw new Error("request must be an object");
	}
	const item = value as Record<string, unknown>;
	if (
		typeof item.deployment_key !== "string" ||
		!DEPLOYMENT_KEY.test(item.deployment_key)
	) {
		throw new Error("invalid deployment_key");
	}
	if (
		typeof item.incident_id !== "string" ||
		!INCIDENT_ID.test(item.incident_id)
	) {
		throw new Error("invalid incident_id");
	}
	if (typeof item.event_path !== "string" || !validRelativePath(item.event_path)) {
		throw new Error("event_path must be a relative path without traversal");
	}
	return {
		schema_version: typeof item.schema_version === "number" ? item.schema_version : 1,
		deployment_key: item.deployment_key,
		incident_id: item.incident_id,
		event_path: item.event_path,
		summary:
			item.summary && typeof item.summary === "object"
				? (item.summary as Record<string, unknown>)
				: undefined,
	};
}

async function handleFaultEvent(
	pi: ExtensionAPI,
	request: IncomingMessage,
	response: ServerResponse,
): Promise<void> {
	let event: FaultEvent;
	try {
		event = parseFaultEvent(JSON.parse(await readBody(request)));
	} catch (error) {
		sendJson(response, 400, {
			accepted: false,
			status: "invalid_request",
			error: error instanceof Error ? error.message : String(error),
		});
		return;
	}
	const route = routes.get(event.deployment_key);
	if (!route) {
		sendJson(response, 404, {
			accepted: false,
			status: "deployment_not_registered",
		});
		return;
	}
	const deliveryKey = event.deployment_key + ":" + event.incident_id;
	if (delivered.has(deliveryKey)) {
		sendJson(response, 202, {
			accepted: true,
			status: "duplicate",
			incident_id: event.incident_id,
		});
		return;
	}
	if (!currentContext) {
		sendJson(response, 503, { accepted: false, status: "session_unavailable" });
		return;
	}
	try {
		pi.sendMessage(
			{
				customType: "vllm-fault-event",
				content:
					"检测到新的 vLLM 故障事件。" +
					"请读取事件文件、同一部署的历史 incident、部署清单和相关日志，" +
					"先复盘是否存在相似故障及上次处理结果，" +
					"按照故障恢复 Skill 完成复核、恢复和验收。" +
					"事件编号：" +
					event.incident_id +
					"；事件文件：" +
					event.event_path,
				display: true,
				details: {
					deployment_key: event.deployment_key,
					incident_id: event.incident_id,
					event_path: event.event_path,
					summary: event.summary,
				},
			},
			{
				triggerTurn: true,
				// steer：会话进行中到达的事件注入当前轮（下一条助手消息边界进入，逐条注入），
				// 避免逐事件各开一轮对话；会话空闲时 triggerTurn 直接开新轮。
				deliverAs: "steer",
			},
		);
		delivered.add(deliveryKey);
		void relayDetectedIncident(route, event).catch((error) => {
			console.error(
				"[vllm-fault-events] 无法将新故障快速转发到中央 Collector：" +
					(error instanceof Error ? error.message : String(error)),
			);
		});
		sendJson(response, 202, {
			accepted: true,
			status: "queued",
			incident_id: event.incident_id,
			session_id: route.sessionId,
		});
	} catch (error) {
		sendJson(response, 503, {
			accepted: false,
			status: "session_unavailable",
			error: error instanceof Error ? error.message : String(error),
		});
	}
}

function startServer(pi: ExtensionAPI): void {
	if (server) return;
	const host = "0.0.0.0";
	const port = 8765;
	const candidate = createServer((request, response) => {
		if (request.method === "GET" && request.url === "/health") {
			sendJson(response, 200, {
				status: currentContext ? "ready" : "starting",
				session_id: currentContext?.sessionManager.getSessionId(),
				deployment_keys: [...routes.keys()],
			});
			return;
		}
		if (request.method === "POST" && request.url === "/v1/fault-events") {
			void handleFaultEvent(pi, request, response);
			return;
		}
		sendJson(response, 404, { accepted: false, status: "not_found" });
	});
	candidate.on("error", (error) => {
		if (server === candidate) {
			server = undefined;
		}
		console.error(
			"[vllm-fault-events] 无法在本会话监听 " +
				host +
				":" +
				port +
				"：" +
				error.message +
				"。本会话将以非监听模式运行，不接收故障事件。",
		);
	});
	server = candidate;
	candidate.listen(port, host);
}

async function stopServer(): Promise<void> {
	const active = server;
	server = undefined;
	if (!active) return;
	await new Promise<void>((resolve) => active.close(() => resolve()));
}

export default function vllmFaultEvents(pi: ExtensionAPI): void {
	pi.registerTool({
		name: "vllm_fault_register_deployment",
		label: "Register vLLM fault route",
		description:
			"Register a deployment key so the current Pi session can receive its fault events.",
		parameters: Type.Object({
			deployment_key: Type.String(),
			deployment_dir: Type.String(),
			control_host: Type.Optional(Type.String()),
			collector_endpoint: Type.Optional(Type.String()),
		}),
		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			const sessionId = ctx.sessionManager.getSessionId();
			routes.set(params.deployment_key, {
				deploymentDir: params.deployment_dir,
				controlHost: params.control_host,
				collectorEndpoint: params.collector_endpoint,
				sessionId,
			});
			return {
				content: [
					{
						type: "text",
						text:
							"已登记故障通知路由：" +
							params.deployment_key +
							"，当前 session：" +
							sessionId,
					},
				],
				details: {
					deployment_key: params.deployment_key,
					session_id: sessionId,
				},
			};
		},
	});

	pi.registerTool({
		name: "vllm_fault_publish_incident_event",
		label: "Publish fault incident update",
		description:
			"Publish structured Agent diagnosis, recovery plan, progress, or validation state. Use the exact diagnosis and recovery_plan fields in this tool schema so the dashboard can render them.",
		parameters: Type.Object({
			deployment_key: Type.String(),
			incident_id: Type.String(),
			event_type: Type.String(),
			status: Type.String(),
			summary: Type.Optional(Type.String()),
			event_version: Type.Optional(Type.Number()),
			diagnosis: Type.Optional(diagnosisSchema),
			recovery_plan: Type.Optional(recoveryPlanSchema),
			recovery: Type.Optional(Type.Any()),
			validation: Type.Optional(Type.Any()),
			evidence: Type.Optional(Type.Any()),
		}),
		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			const route = routes.get(params.deployment_key);
			if (!route) {
				throw new Error("deployment is not registered in the current Pi session");
			}
			if (!route.collectorEndpoint) {
				throw new Error("collector_endpoint is not configured for this deployment");
			}
			const sessionId = ctx.sessionManager.getSessionId();
			const payload: Record<string, unknown> = {
				schema_version: 1,
				event_id: "pi-" + randomUUID(),
				source: "pi_agent",
				actor_id: sessionId,
				deployment_key: params.deployment_key,
				incident_id: params.incident_id,
				event_type: params.event_type,
				status: params.status,
				occurred_at: new Date().toISOString(),
				...(params.summary ? { summary: params.summary } : {}),
				...(params.event_version != null
					? { event_version: params.event_version }
					: {}),
				...(params.diagnosis != null ? { diagnosis: params.diagnosis } : {}),
				...(params.recovery_plan != null
					? { recovery_plan: params.recovery_plan }
					: {}),
				...(params.recovery != null ? { recovery: params.recovery } : {}),
				...(params.validation != null ? { validation: params.validation } : {}),
				...(params.evidence != null ? { evidence: params.evidence } : {}),
			};
			const delivery = await queueCollectorEvent(route.collectorEndpoint, payload);
			return {
				content: [
					{
						type: "text",
						text:
							(delivery.delivered
								? "已同步故障事件状态到中央看板："
								: "中央看板暂不可达，事件已进入本地待发送队列：") +
							params.incident_id +
							" -> " +
							params.status,
					},
				],
				details: {
					delivered: delivery.delivered,
					outbox_path: delivery.delivered ? undefined : delivery.path,
				},
			};
		},
	});

	pi.on("session_start", async (_event, ctx) => {
		currentContext = ctx;
		startServer(pi);
		await flushCollectorOutbox();
		if (!collectorRetryTimer) {
			collectorRetryTimer = setInterval(() => {
				void flushCollectorOutbox();
			}, 10000);
		}
	});

	pi.on("session_shutdown", async () => {
		if (collectorRetryTimer) {
			clearInterval(collectorRetryTimer);
			collectorRetryTimer = undefined;
		}
		await stopServer();
		currentContext = undefined;
		routes.clear();
		delivered.clear();
	});
}
