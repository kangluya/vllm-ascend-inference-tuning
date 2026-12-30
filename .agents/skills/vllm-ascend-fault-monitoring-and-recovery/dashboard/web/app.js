import { eventLink, nodeInventory, roleOf } from "./nodes.js";

const $ = (selector) => document.querySelector(selector);
const PAGE_SIZE = 5;
const state = {
  data: null,
  selectedDeployment: null,
  selectedService: null,
  selectedIncident: null,
  layout: "overview",
  nodeView: "issues",
  nodeId: null,
  nodeEvent: null,
  nodeDetail: null,
  nodeDetails: new Map(),
  nodeDetailRequests: new Set(),
  expandedRoles: new Set(),
  detail: null,
  progressView: "current",
  expanded: false,
  page: 1,
  chartSelection: null,
  chartServiceSelections: new Map(),
  chartEpisodeRecords: [],
  chartDetails: new Map(),
  chartDetailRequests: new Set(),
  chartDetailErrors: new Set(),
  chartIncidentModalIndex: null,
  request: null,
};

const STATUS_LABELS = {
  healthy: "正常",
  detected: "发现异常",
  fault: "异常",
  unknown: "未知",
  attention: "需关注",
  no_data: "无数据",
  recovered_observed: "已观察恢复",
  recovered: "已恢复",
  recovered_degraded: "降级恢复",
  processing: "诊断中",
  waiting_for_user: "待人工处理",
  recovering: "恢复中",
  validating: "验收中",
  failed: "处理失败",
  idle: "未处理",
  pending: "待执行",
  running: "进行中",
  completed: "已完成",
  unreachable: "采集不可达",
  scheduled_offline: "下线",
  starting: "启动中",
};

const STATUS_TONES = {
  detected: "fault",
  recovered_observed: "attention",
  recovered: "healthy",
  recovered_degraded: "unknown",
  completed: "healthy",
  processing: "attention",
  waiting_for_user: "unknown",
  recovering: "attention",
  validating: "attention",
  running: "attention",
  pending: "no_data",
  idle: "no_data",
  failed: "fault",
  scheduled_offline: "no_data",
  starting: "attention",
};

const OUTCOME_LABELS = {
  ok: "通过",
  failed: "失败",
  unknown: "未知",
};

const EVENT_TYPE_LABELS = {
  incident_detected: "检测到异常",
  agent_processing: "开始复核",
  diagnosis_completed: "完成诊断",
  waiting_for_user: "等待用户处理",
  recovery_started: "开始恢复",
  recovery_plan: "提交恢复方案",
  recovered: "恢复验收通过",
  recovered_degraded: "完成降级恢复",
  agent_failed: "Agent 处理失败",
  incident_observed: "更新异常状态",
  recovered_observed: "观察到服务恢复",
};

const RESOLVED_INCIDENT_STATES = [
  "recovered",
  "recovered_degraded",
  "recovered_observed",
];


function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatTime(value) {
  if (!value) return "暂无时间";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function formatAge(seconds) {
  if (seconds == null) return "暂无心跳";
  if (seconds < 60) return `${Math.round(seconds)} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
}

const SIGNAL_TYPES = {
  process_missing: "进程异常", oom_killed: "内存不足", npu_unhealthy: "NPU 异常",
  container_exited: "容器异常", container_not_running: "容器异常", docker_runtime_error: "容器异常",
  ssh_unreachable: "节点不可达", readiness_failed: "就绪检查失败", service_log_error: "日志异常",
  business_failed: "业务探测失败", probe_execution_error: "探针执行异常",
  startup_timeout: "启动观察超时",
};
const CHART_COLORS = ["#2065ef", "#7951ea", "#13b9b4", "#f6a23c", "#95a6bf"];
const EMPTY = '<div class="empty-state">所选周期内暂无异常记录</div>';
const RATE_NOTE = "恢复时长按首次发现统计，包含监控观察恢复和 Agent 完成恢复；自动恢复率只统计 Agent 无需用户确认并完成验收的事件。";
const shortClock = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
const progressClock = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function duration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return "时长未知";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} 秒`;
  if (s < 3600) return `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
  return `${Math.floor(s / 3600)} 时 ${Math.floor(s / 60) % 60} 分`;
}

function clockAt(value) {
  const time = Date.parse(value);
  return Number.isFinite(time) ? shortClock.format(time) : "";
}

function progressTimeAt(value) {
  const time = Date.parse(value);
  return Number.isFinite(time) ? progressClock.format(time) : "";
}

function incidentIsResolved(incident) {
  return RESOLVED_INCIDENT_STATES.includes(incident.status || incident.panel_status);
}

function incidentCurrentStatus(incident) {
  if (incidentIsResolved(incident)) return incident.status || incident.panel_status;
  return incident.agent_status || incident.status || incident.monitor_status || "detected";
}

function keyFor(incident) {
  return JSON.stringify([incident.deployment_key, incident.incident_id]);
}

function incidentSignals(incident) {
  // Historical events must keep their own signals, even if a new fault appears on the same service.
  const signals = Array.isArray(incident.signals) ? incident.signals : [];
  if (signals.length || incidentIsResolved(incident)) return signals;
  const deployment = state.deployments.get(incident.deployment_key);
  return deployment?.services?.find((s) => s.service_id === incident.service)?.signals || [];
}

function category(incident) {
  const signal = incidentSignals(incident)[0];
  return SIGNAL_TYPES[signal] || signal || "未分类";
}

function unresolvedInstanceKeys(incidents) {
  const keys = new Set();
  for (const incident of incidents) {
    const services = Array.isArray(incident.affected_services) && incident.affected_services.length
      ? incident.affected_services
      : [incident.service || incident.recovery_group || "__deployment__"];
    for (const service of services) {
      if (service) keys.add(JSON.stringify([incident.deployment_key, service]));
    }
  }
  return keys;
}

function renderSummary() {
  const {summary, fault_metrics: metrics} = state.data;
  const open = state.incidents.filter((i) => !incidentIsResolved(i));
  const unresolvedInstances = unresolvedInstanceKeys(open);
  const uncertain = state.data.deployments.filter((d) =>
    !["fault", "healthy", "scheduled_offline", "starting"].includes(d.status)
  );
  $("#kpi-deployments").textContent = summary.deployment_count;
  $("#kpi-healthy").textContent = summary.healthy_count;
  $("#kpi-fault").textContent = summary.fault_count;
  $("#kpi-unknown").textContent = uncertain.length;
  $("#kpi-incidents").textContent = unresolvedInstances.size;
  $("#kpi-offline").textContent = state.data.deployments.filter(
    (deployment) => deployment.status === "scheduled_offline"
  ).length;
  $("#kpi-rate").textContent = metrics.total_detected_count
    ? `${Number((100 * metrics.automatic_recovery_count / metrics.total_detected_count).toFixed(1))}%` : "—";
  $("#kpi-rate").parentElement.title = `${metrics.automatic_recovery_count} / ${metrics.total_detected_count} 起。${RATE_NOTE}`;
}

function renderDaily(days) {
  const max = Math.max(...days.map((day) => day.count));
  if (!max) return EMPTY;
  const step = Math.max(1, Math.ceil(max / 5));
  const ticks = Math.max(2, Math.ceil(max / step));
  const grid = Array.from({length: ticks + 1}, (_, i) =>
    `<div class="gridline" style="bottom:${i / ticks * 100}%"><span>${i * step}</span></div>`
  ).join("");
  const bars = days.map(({date, count}, index) => {
    const title = `${date} UTC · ${count} 起`;
    const label = days.length < 15 || index % 4 === 0 || index === days.length - 1;
    return `<button type="button" class="day" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}"
        data-chart="day" data-value="${index}" ${count ? "" : "disabled"}>
      <span class="column" style="height:${100 * count / (step * ticks)}%"><b>${count || ""}</b></span>
      <span class="date">${label ? escapeHtml(date.slice(5).replace("-", "/")) : ""}</span>
    </button>`;
  }).join("");
  return `<div class="daily ${days.length > 7 ? "dense" : ""}">${grid}${bars}</div>`;
}

function renderBars(rows, kind) {
  const max = Math.max(0, ...rows.map((r) => r.count));
  if (!max) return kind === "bucket" ? '<div class="empty-state">暂无已恢复事件</div>' : EMPTY;
  return rows.map(({label, count}, i) => {
    const text = kind === "bucket" ? label.replace(">= ", "≥ ").replace(" - ", "–") : label;
    return `<button type="button" class="bar-row" data-chart="${kind}" data-value="${i}"
        title="${escapeHtml(text)} · ${count} 起" ${count ? "" : "disabled"}>
      <span class="truncate">${escapeHtml(text)}</span>
      <span class="bar-track"><i style="width:${100 * count / max}%"></i></span>
      <b>${count}</b>
    </button>`;
  }).join("");
}

function renderTypes(rows, total) {
  if (!total) return EMPTY;
  let cursor = 0;
  const stops = rows.map(({count}, i) => {
    const from = cursor;
    cursor += count / total * 360;
    const gap = rows.length > 1 ? Math.min(1, (cursor - from) / 4) : 0;
    return `${CHART_COLORS[i]} ${from}deg ${cursor - gap}deg, white ${cursor - gap}deg ${cursor}deg`;
  });
  const legend = rows.map(({label, count}, i) => `<button type="button" class="legend-row" data-chart="type" data-value="${i}">
    <i style="background:${CHART_COLORS[i]}"></i><span class="truncate">${escapeHtml(label)}</span><b>${count}</b>
  </button>`).join("");
  return `<div class="type-layout">
    <div class="donut" style="background:conic-gradient(${stops.join(",")})"><b>${total} <small>起</small></b></div>
    <div class="legend">${legend}</div>
  </div>`;
}

function groupIncidents(items, labelFor) {
  const groups = new Map();
  for (const item of items) {
    const label = labelFor(item);
    if (!groups.has(label)) groups.set(label, {label, count: 0, incidents: []});
    const row = groups.get(label);
    row.count++;
    row.incidents.push(item);
  }
  return [...groups.values()].sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
}

function renderMetrics() {
  const m = state.data.fault_metrics;
  const days = m.daily_incidents.map((d) => ({
    ...d,
    label: `${d.date} UTC`,
    incidents: d.incidents.map((i) => ({...(state.lookup.get(keyFor(i)) || {}), ...i})),
  }));
  const items = days.flatMap((day) => day.incidents);
  const types = groupIncidents(items, category);
  if (types.length > 5) {
    const others = types.splice(4).flatMap((t) => t.incidents);
    types.push({label: "其他", count: others.length, incidents: others});
  }
  const ranking = groupIncidents(items, (i) => i.deployment_key);
  state.counts = new Map(ranking.map((r) => [r.label, r.count]));
  const buckets = m.recovery_duration_buckets.map((b) => ({...b, incidents: []}));
  for (const day of m.daily_incidents) {
    for (const item of day.incidents) {
      if (item.duration_bucket != null) {
        buckets[item.duration_bucket].incidents.push({...(state.lookup.get(keyFor(item)) || {}), ...item});
      }
    }
  }
  state.charts = {day: days, bucket: buckets, type: types, ranking};
  $("#fault-metric-window").textContent = `近 ${m.window_days} 天共 ${m.total_detected_count} 起 · UTC`;
  $("#recovery-metric-summary").textContent = m.recovered_count
    ? `已恢复 ${m.recovered_count} 起 · 平均 ${duration(m.average_duration_seconds)}` : "已恢复 0 起";
  $("#recovery-metric-summary").title = RATE_NOTE;
  $("#ranking-scope").textContent = `近 ${m.window_days} 天`;
  $("#daily-incident-chart").innerHTML = renderDaily(days);
  $("#recovery-duration-chart").innerHTML = renderBars(buckets, "bucket");
  $("#type-chart").innerHTML = renderTypes(types, items.length);
  $("#ranking-chart").innerHTML = renderBars(ranking.slice(0, 5), "ranking");
}

const PRIORITY = {failed: 0, waiting_for_user: 1, detected: 2, processing: 3, recovering: 4, validating: 5};

function progress(incident) {
  const times = incident.phase_times || {};
  const status = incidentCurrentStatus(incident);
  const active = {detected: 0, processing: 1, recovering: 2, validating: 3}[status] ?? 0;
  const steps = [
    ["发现异常", times.detected || incident.detected_at],
    ["复核诊断", times.processing],
    ["恢复处理", times.recovering],
    ["业务验收", times.validating],
  ];
  let current = active;
  // A blocked incident can stop at any phase. Never invent completion of later phases.
  if (["failed", "waiting_for_user"].includes(status)) {
    current = times.validating ? 3 : times.recovering ? 3 : times.processing || incident.diagnosis ? 2 : 1;
    if (times.failed && status === "waiting_for_user" && current === 3) {
      steps[2] = ["处理失败", times.failed, "failed"];
    }
    steps[current] = [STATUS_LABELS[status], times[status] || incident.updated_at, status === "failed" ? "failed" : "paused"];
  }
  return `<ol class="progress-track" aria-label="异常处理进度">${steps.map(([label, time, override], i) => {
    const mode = override || (i > current ? "pending" : i === 0 ? "detected" : i < current ? "done" : "current");
    const mark = {detected: "!", done: "✓", failed: "×", paused: "Ⅱ"}[mode] || "";
    return `<li class="step ${mode}" title="${escapeHtml(time ? formatTime(time) : label)}">
      <i>${mark}</i><time>${progressTimeAt(time)}</time><span>${label}</span>
    </li>`;
  }).join("")}</ol>`;
}

function currentModels(incidents) {
  // One deployment can have independent router, prefill and decode incidents.
  // Show one real incident's progress; mixing timestamps would imply a false sequence.
  const priority = (i) => PRIORITY[incidentCurrentStatus(i)] ?? 6;
  const ordered = incidents.filter((i) => !incidentIsResolved(i)).sort((a, b) =>
    priority(a) - priority(b) || Date.parse(a.detected_at) - Date.parse(b.detected_at));
  const models = new Map();
  for (const item of ordered) {
    if (!models.has(item.deployment_key)) models.set(item.deployment_key, []);
    models.get(item.deployment_key).push(item);
  }
  return models;
}

const INCIDENT_EPISODE_WINDOW_MS = 120000;

function incidentEpisodeIdentity(incident) {
  return `deployment:${incident.deployment_key}`;
}

function incidentEpisodeGroups(items) {
  const grouped = new Map();
  for (const item of [...items].sort((a, b) => Date.parse(a.detected_at || "") - Date.parse(b.detected_at || ""))) {
    const identity = incidentEpisodeIdentity(item);
    const episodes = grouped.get(identity) || [];
    const timestamp = Date.parse(item.detected_at || "");
    const current = episodes.at(-1);
    if (!current || !Number.isFinite(timestamp) || !Number.isFinite(current.last) || timestamp - current.last > INCIDENT_EPISODE_WINDOW_MS) {
      episodes.push({items: [item], last: timestamp});
    } else {
      current.items.push(item);
      current.last = Math.max(current.last, timestamp);
    }
    grouped.set(identity, episodes);
  }
  return [...grouped.values()].flat();
}

function incidentNodeCount(items) {
  const nodes = new Set(items.flatMap((item) => (
    Array.isArray(item.nodes) && item.nodes.length ? item.nodes : item.node ? [item.node] : []
  )));
  return nodes.size;
}

function incidentRow(items, historical) {
  const item = items[0];
  const episodes = historical ? [{items}] : incidentEpisodeGroups(items);
  const status = incidentCurrentStatus(item);
  const name = item.deployment_key;
  const dep = state.deployments.get(name);
  const blocked = ["waiting_for_user", "failed"].includes(status);
  const urgent = blocked || (item.panel_status !== "unknown" && status === "detected");
  const tone = historical ? "past" : urgent ? "urgent" : "working";
  const starts = items.map((i) => Date.parse(i.detected_at)).filter(Number.isFinite);
  const elapsed = starts.length ? (Date.parse(state.data.generated_at) - Math.min(...starts)) / 1000 : null;
  const label = status === "detected" ? "待复核" : STATUS_LABELS[status] || status;
  const header = historical ? statusBadge(status)
    : `<span class="state-chip">${escapeHtml(label)}</span>`;
  const types = [...new Set(items.map(category))];
  const sub = historical ? item.incident_id : dep?.service_count
    ? `${dep.healthy_service_count}/${dep.service_count} 服务正常` : "暂无服务快照";
  const historicalSub = historical
    ? incidentNodes(dep, item).join("、") || "节点未定位"
    : sub;
  const meta = historical
    ? formatTime(item.detected_at)
    : `${episodes.length} 起异常${incidentNodeCount(items) ? ` · 影响 ${incidentNodeCount(items)} 个节点` : ""} · ${episodes.length > 1 ? "最长" : "持续"} ${duration(elapsed)}`;
  const action = historical ? "查看详情" : "事件详情";
  return `<article class="incident-row ${tone}">
    <div class="event-model">
      <div class="event-title">${header}<strong class="truncate" title="${escapeHtml(name)}">${escapeHtml(name)}</strong></div>
      <div class="event-meta">${escapeHtml(meta)}</div>
    </div>
    <div class="event-fault">
      <div class="event-title"><strong class="truncate" title="${escapeHtml(types.join("、"))}">${escapeHtml(types[0])}${types.length > 1 ? ` 等 ${types.length} 类` : ""}</strong></div>
      <div class="event-meta truncate">${escapeHtml(historicalSub)}</div>
    </div>
    ${historical ? `<div class="past-info truncate">${escapeHtml(item.diagnosis?.summary || item.summary || incidentSummary(item))}</div>` : progress(item)}
    <button type="button" class="action" data-incident="${escapeHtml(keyFor(item))}" aria-label="${escapeHtml(name)} ${action}" ${historical ? "" : "data-model-events"}>${action}<span>›</span></button>
  </article>`;
}

function renderFaultProgress() {
  const history = state.progressView === "history";
  const rows = history ? state.incidents.filter(incidentIsResolved).map((i) => [i]) : [...state.current.values()];
  $("#fault-progress-count").textContent = `${state.current.size} 个模型`;
  $("#event-note").hidden = history || !rows.some((items) => items.length > 1);
  $(".tabs").classList.toggle("quiet", !state.current.size);
  document.querySelectorAll("[data-progress-view]").forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset.progressView === state.progressView));
  });
  const more = $("#toggle-events");
  more.hidden = rows.length <= PAGE_SIZE;
  more.textContent = state.expanded ? "收起 ↑" : `查看全部 ${rows.length}${history ? " 起" : " 个模型"} ›`;
  more.setAttribute("aria-expanded", String(state.expanded));
  const list = $("#fault-progress-list");
  list.classList.toggle("expanded", state.expanded);
  const empty = history ? "暂无已恢复事件" : "当前无异常事件";
  list.innerHTML = (state.expanded ? rows : rows.slice(0, PAGE_SIZE)).map((group) => incidentRow(group, history)).join("")
    || `<div class="empty-state">${empty}</div>`;
}

// The monitor persists incidents, not a time series of successful heartbeats.
// Each cell indicates overlap with an incident during that hour. Cells before
// the monitor started are explicitly marked as not monitored.
function activity(deployment) {
  const hour = 3600000;
  const now = Date.parse(state.data.generated_at);
  const bins = Array(24).fill(0);
  const monitorStartedAt = Date.parse(deployment.monitor_started_at || "");
  for (const item of deployment.incidents || []) {
    const start = Date.parse(item.detected_at);
    const end = incidentIsResolved(item) ? Date.parse(item.recovered_at || item.updated_at) : now;
    if (end < now - 24 * hour || start > now) continue;
    const first = Math.max(0, 24 - Math.ceil((now - start) / hour));
    const last = Math.min(23, 24 - Math.ceil((now - end) / hour));
    for (let i = Math.min(first, 23); i <= last; i++) {
      bins[i] = Math.max(bins[i], item.panel_status === "unknown" ? 1 : 2);
    }
  }
  if (deployment.monitor_stale || deployment.status === "unknown") bins[23] ||= 1;
  if (Number.isFinite(monitorStartedAt)) {
    for (let i = 0; i < bins.length; i++) {
      const to = now - (23 - i) * hour;
      if (to <= monitorStartedAt) bins[i] = 3;
    }
  }
  if (deployment.status === "no_data" && !bins.some(Boolean) && !Number.isFinite(monitorStartedAt)) return "—";
  return `<div class="activity">${bins.map((value, i) => {
    const label = ["无事件记录", "待确认", "异常", "未监控"][value];
    const from = clockAt(new Date(now - (24 - i) * hour));
    const to = clockAt(new Date(now - (23 - i) * hour));
    return `<i class="bin-${value}" title="${from}–${to} · ${label}"></i>`;
  }).join("")}</div>`;
}

function renderPages(total, pageSize) {
  const count = Math.ceil(total / pageSize);
  const nav = $("#pages");
  nav.innerHTML = "";
  if (count <= 1) return;
  const page = state.page;
  const mark = (n, text, title) => `<button type="button" data-page="${n}" aria-label="${title}"
    ${n < 1 || n > count ? "disabled" : ""} ${n === page ? 'aria-current="page"' : ""}>${text}</button>`;
  const start = Math.max(1, Math.min(page - 2, count - 4));
  let html = mark(page - 1, "‹", "上一页");
  let last = 0;
  for (let i = 1; i <= count; i++) {
    if (i !== 1 && i !== count && (i < start || i > start + 4)) continue;
    if (last && last < i - 1) html += "<span>…</span>";
    html += mark(i, i, `第 ${i} 页`);
    last = i;
  }
  nav.innerHTML = html + mark(page + 1, "›", "下一页");
}

function renderDeployments() {
  const search = $("#search-input").value.trim().toLowerCase();
  const status = $("#status-filter").value;
  const deployments = state.data.deployments.filter((d) => {
    if (status === "unconfirmed" && ["healthy", "fault"].includes(d.status)) return false;
    if (!["all", "unconfirmed"].includes(status) && d.status !== status) return false;
    return [d.deployment_key, d.deployment_dir, d.collection_host,
      ...(d.services || []).flatMap((s) => [s.service_id, s.config?.host, s.config?.role]),
    ].join(" ").toLowerCase().includes(search);
  });
  const rank = (d) => ["fault", "unknown", "attention", "no_data", "healthy"].indexOf(d.status);
  deployments.sort((a, b) => rank(a) - rank(b)
    || (state.counts.get(b.deployment_key) || 0) - (state.counts.get(a.deployment_key) || 0));
  $("#deployment-count").textContent = `共 ${deployments.length} 个部署`;
  $("#period-count").textContent = `近 ${state.data.fault_metrics.window_days} 天异常`;
  const empty = $("#deployment-empty");
  empty.hidden = deployments.length > 0;
  empty.textContent = state.data.deployments.length ? "没有匹配的部署" : "暂无部署数据，请检查监控清单或采集源";
  const overview = state.layout === "overview";
  const pageSize = overview ? 20 : PAGE_SIZE;
  state.page = Math.min(state.page, Math.ceil(deployments.length / pageSize) || 1);
  const start = (state.page - 1) * pageSize;
  const slice = deployments.slice(start, start + pageSize);
  document.querySelectorAll("[data-layout]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.layout === state.layout));
  });
  $("#model-grid").hidden = !overview;
  $(".table-scroll").hidden = overview;
  $(".key").hidden = overview;
  $("footer").hidden = overview && deployments.length <= pageSize;
  renderPages(deployments.length, pageSize);
  if (overview) {
    $("#model-grid").innerHTML = slice.map((d) => {
      const key = escapeHtml(d.deployment_key);
      const hint = [d.deployment_key, serviceCount(d), formatAge(d.heartbeat_age_seconds)].join(" · ");
      return `<button class="model-cell ${escapeHtml(d.status)}" type="button" data-deployment-key="${key}" title="${escapeHtml(hint)}">
        <strong class="truncate">${key}</strong>${statusBadge(d.status)}
      </button>`;
    }).join("");
    return;
  }
  $("#deployment-table-body").innerHTML = slice.map((d) => {
    const key = escapeHtml(d.deployment_key);
    const stale = d.collection_status === "unreachable" ? "采集不可达" : d.monitor_stale ? "心跳过期" : "";
    return `<tr data-deployment-key="${key}">
      <td><strong class="truncate" title="${key}">${key}</strong></td>
      <td>${statusBadge(d.status)}</td>
      <td data-label="正常服务" title="${escapeHtml(serviceCount(d))}">${d.service_count ? escapeHtml(`${d.healthy_service_count}/${d.service_count}`) : "—"}</td>
      <td>${activity(d)}</td>
      <td data-label="心跳">${stale ? `<span class="amber">${stale} · </span>` : ""}${escapeHtml(formatAge(d.heartbeat_age_seconds))}</td>
      <td data-label="近 ${state.data.fault_metrics.window_days} 天">${state.counts.get(d.deployment_key) || 0} 起</td>
      <td><button type="button" class="text-button" aria-label="查看 ${key} 部署详情">详情 ›</button></td>
    </tr>`;
  }).join("");
}

function statusBadge(status) {
  const label = STATUS_LABELS[status] || status || "未知";
  const visualStatus = STATUS_TONES[status] || status;
  return `<span class="status-line"><span class="status-dot ${escapeHtml(visualStatus)}"></span><span class="status-text ${escapeHtml(visualStatus)}">${escapeHtml(label)}</span></span>`;
}

function tag(value, tone = "") {
  return `<span class="tag ${tone}">${escapeHtml(value)}</span>`;
}

function eventTypeLabel(event) {
  const eventType = event?.event_type || event?.status || "事件更新";
  return EVENT_TYPE_LABELS[eventType] || STATUS_LABELS[eventType] || eventType;
}

function signalTags(signals, unknown = false) {
  const values = Array.isArray(signals) ? signals : [];
  if (!values.length && !unknown) return `<span class="table-note">无异常信号</span>`;
  if (!values.length && unknown) return `<span class="table-note">暂无可确认信号</span>`;
  return values.map((value) => tag(value, unknown ? "amber" : "red")).join("");
}

function serviceSignalMarkup(service) {
  const signals = Array.isArray(service?.signals) ? service.signals : [];
  const unknown = service?.status === "unknown" || service?.inconclusive_probes?.length > 0;
  if (service?.signals_from_previous_round && signals.length) {
    return `<span class="table-note">沿用上一轮：</span>${signalTags(signals, unknown)}`;
  }
  if (!service?.has_recorded_probe && !signals.length) {
    return `<span class="table-note">本轮探测中</span>`;
  }
  return signalTags(signals, unknown);
}

function serviceCount(deployment) {
  const total = deployment.service_count ?? 0;
  const healthy = deployment.healthy_service_count ?? 0;
  const fault = deployment.fault_service_count ?? 0;
  const unknown = deployment.unknown_service_count ?? 0;
  return `${healthy}/${total} 正常${fault ? ` · ${fault} 异常` : ""}${unknown ? ` · ${unknown} 未知` : ""}`;
}

function timelineContext(event) {
  const affected = Array.isArray(event?.affected_services)
    ? event.affected_services.filter(Boolean).join(", ")
    : "";
  const service = event?.service || affected;
  const signals = Array.isArray(event?.signals)
    ? event.signals.filter(Boolean).join(", ")
    : "";
  return [service, event?.node, signals ? `信号：${signals}` : ""]
    .filter(Boolean)
    .join(" · ");
}

function probeEmptyMessage(service) {
  if (service?.availability_status === "scheduled_offline") {
    return "当前处于计划下线时段，监控进程未执行服务探针。";
  }
  if (service?.availability_status === "starting") {
    return "服务正在启动观察期，探针异常暂不创建故障事件。";
  }
  if (!service?.has_recorded_probe) {
    if (service?.probe_round_status === "running") {
      return "当前轮次正在探测，请等待监控进程完成下一轮巡检后查看最新结果。";
    }
    return "当前轮次还没有可展示的探针结果，请等待监控进程完成下一轮巡检。";
  }
  return "当前轮次没有返回可展开的探针明细。";
}

function renderProbeBlock(service) {
  if (!service) return `<div class="probe-block"><div class="empty-state">没有服务探针数据</div></div>`;
  const probes = service.probe_results || {};
  const entries = Object.entries(probes);
  const observation = service.observation || {};
  const header = `<div class="probe-title"><div><h3>${escapeHtml(service.service_id)}</h3><span class="service-meta">最近一轮结构化探针结果</span></div>${statusBadge(service.status)}</div>`;
  if (!entries.length) {
    return `<div class="probe-block">${header}<div class="empty-state">${escapeHtml(probeEmptyMessage(service))}</div></div>`;
  }
  return `<div class="probe-block">${header}${serviceSignalMarkup(service)}${entries.map(([name, detail]) => {
    const outcome = detail?.outcome || "unknown";
    const kind = detail?.kind || "-";
    return `<div class="probe-row"><span class="probe-name">${escapeHtml(name)}</span><span class="probe-kind">${escapeHtml(kind)}</span><span class="probe-outcome ${escapeHtml(outcome)}">${escapeHtml(OUTCOME_LABELS[outcome] || outcome)}</span></div>`;
  }).join("")}<div class="detail-meta" style="margin-top: 11px"><span>进程：${escapeHtml(String(observation.process_present ?? "未记录"))}</span><span>readiness：${escapeHtml(String(observation.readiness_ok ?? "未记录"))}</span><span>NPU：${escapeHtml(String(observation.npu_healthy ?? "未记录"))}</span></div></div>`;
}

function incidentSummary(incident) {
  const recovery = incident.recovery;
  const diagnosis = incident.diagnosis;
  const validation = incident.validation;
  if (recovery && typeof recovery === "object") {
    const value = recovery.result || recovery.action || recovery.strategy || recovery.status;
    if (value) return `恢复：${value}`;
  }
  if (validation && typeof validation === "object") {
    const value = validation.result || validation.status || validation.summary;
    if (value) return `验收：${value}`;
  }
  if (diagnosis && typeof diagnosis === "object") {
    const value = diagnosis.summary || diagnosis.status;
    if (value) return `诊断：${value}`;
  }
  return incident.status === "detected" ? "等待 Agent 复核" : "暂无恢复摘要";
}

function incidentServiceName(incident) {
  const services = Array.isArray(incident?.services) ? incident.services.filter(Boolean) : [];
  if (services.length > 1) return `${services[0]} 等 ${services.length} 个服务实例`;
  return incident?.service || incident?.recovery_group || "未命名服务";
}

function incidentNodes(deployment, incident) {
  const nodes = Array.isArray(incident?.nodes) ? incident.nodes.filter(Boolean) : [];
  if (nodes.length) return [...new Set(nodes)];
  if (incident?.node) return [incident.node];
  const services = Array.isArray(incident?.services) ? incident.services : [];
  const targets = services.length ? services : [incident?.service];
  return [...new Set(targets.map((serviceId) => (
    deployment?.services?.find((item) => item.service_id === serviceId)?.config?.host
  )).filter(Boolean))];
}

function incidentNodeName(deployment, incident) {
  const nodes = incidentNodes(deployment, incident);
  if (nodes.length) return nodes[0];
  const service = deployment?.services?.find((item) => (
    item.service_id === incident?.service
    || (item.incidents || []).some((related) => related.incident_id === incident?.incident_id)
  ));
  return service?.config?.host || "";
}

function listItems(values, emptyText) {
  const items = Array.isArray(values) ? values.filter(Boolean) : [];
  if (!items.length) return `<div class="table-note">${escapeHtml(emptyText)}</div>`;
  return `<ul class="detail-list">${items.map((item) => `<li>${escapeHtml(typeof item === "string" ? item : JSON.stringify(item))}</li>`).join("")}</ul>`;
}

function renderDiagnosis(incident) {
  const diagnosis = incident?.diagnosis;
  if (!diagnosis || typeof diagnosis !== "object") {
    return `<section class="incident-section"><div class="subsection-title">Agent 诊断</div><div class="empty-inline">Agent 尚未提交结构化诊断。</div></section>`;
  }
  return `<section class="incident-section">
    <div class="subsection-title">Agent 诊断</div>
    <div class="diagnosis-header"><strong>${escapeHtml(diagnosis.summary || "诊断已完成")}</strong></div>
    <dl class="incident-facts">
      <div><dt>根因分类</dt><dd>${escapeHtml(diagnosis.root_cause_category)}</dd></div>
      <div><dt>原因说明</dt><dd>${escapeHtml(diagnosis.root_cause)}</dd></div>
    </dl>
    <div class="minor-heading">诊断证据</div>${listItems(diagnosis.evidence, "暂无诊断证据")}
    ${diagnosis.uncertainties ? `<div class="minor-heading">待确认项</div>${listItems(diagnosis.uncertainties, "无待确认项")}` : ""}
    ${diagnosis.excluded_hypotheses ? `<div class="minor-heading">已排除假设</div>${listItems(diagnosis.excluded_hypotheses, "无")}` : ""}
  </section>`;
}

function renderRecoveryPlan(incident) {
  const plan = incident?.recovery_plan;
  if (!plan || typeof plan !== "object") {
    return `<section class="incident-section"><div class="subsection-title">恢复方案</div><div class="empty-inline">Agent 尚未提交恢复方案。</div></section>`;
  }
  const steps = Array.isArray(plan.steps) ? plan.steps.map((step) => (
    typeof step === "string" ? { title: step, status: "pending" } : step
  )) : [];
  return `<section class="incident-section">
    <div class="subsection-title">恢复方案</div>
    <div class="plan-summary"><strong>${escapeHtml(plan.strategy)}</strong>${plan.requires_user_approval ? tag("需要用户确认", "amber") : tag("无需额外确认", "green")}</div>
    <div class="plan-steps">${steps.length ? steps.map((step, index) => `<div class="plan-step ${escapeHtml(step.status || "pending")}">
      <div class="step-index">${index + 1}</div>
      <div class="step-body">
        <div class="step-title"><strong>${escapeHtml(step.title || step.action || `步骤 ${index + 1}`)}</strong>${statusBadge(step.status || "pending")}</div>
        ${step.reason ? `<p>${escapeHtml(step.reason)}</p>` : ""}
        ${step.observations ? `<div class="minor-heading">观察内容</div>${listItems(step.observations, "暂无")}` : ""}
        ${step.success_criteria ? `<div class="minor-heading">成功标准</div>${listItems(step.success_criteria, "暂无")}` : ""}
        ${step.next_on_failure ? `<div class="step-next">失败后：${escapeHtml(step.next_on_failure)}</div>` : ""}
      </div>
    </div>`).join("") : `<div class="empty-inline">方案尚未拆分为执行步骤。</div>`}</div>
  </section>`;
}

function renderIncidentTimeline(incident) {
  const timeline = Array.isArray(incident?.timeline)
    ? incident.timeline.map((event, index) => ({ event, index })).sort((left, right) => {
      const leftTime = Date.parse(left.event?.occurred_at || "");
      const rightTime = Date.parse(right.event?.occurred_at || "");
      if (Number.isNaN(leftTime) && Number.isNaN(rightTime)) return left.index - right.index;
      if (Number.isNaN(leftTime)) return 1;
      if (Number.isNaN(rightTime)) return -1;
      return rightTime - leftTime || left.index - right.index;
    }).map(({ event }) => event)
    : [];
  return `<section class="incident-section timeline-section">
    <div class="subsection-title">处理时间线</div>
    ${timeline.length ? `<div class="agent-timeline">${timeline.map((event) => `<div class="timeline-entry">
      <div class="timeline-marker"></div>
      <div><div class="timeline-meta">${escapeHtml(formatTime(event.occurred_at))} · ${escapeHtml(event.source || "unknown")}</div><strong>${escapeHtml(eventTypeLabel(event))}${event.repeat_count > 1 ? ` × ${escapeHtml(event.repeat_count)}` : ""}</strong>${timelineContext(event) ? `<div class="timeline-context">${escapeHtml(timelineContext(event))}</div>` : ""}<p>${escapeHtml(event.summary || "无摘要")}${event.last_occurred_at ? `；最近一次 ${escapeHtml(formatTime(event.last_occurred_at))}` : ""}</p></div>
    </div>`).join("")}</div>` : `<div class="empty-inline">${timelineEmptyMessage()}</div>`}
  </section>`;
}

function timelineEmptyMessage() {
  if (state.chartIncidentModalIndex != null && state.data?.source === "central_collector") {
    const record = chartIncidentRecord(state.chartIncidentModalIndex);
    const key = record?.incident_id ? keyFor(record) : null;
    if (key && state.chartDetailRequests.has(key)) return "正在加载 Collector 时间线…";
    if (key && state.chartDetailErrors.has(key)) return "Collector 时间线加载失败，当前显示事件快照。";
    return "当前事件暂无时间线记录。";
  }
  return state.data?.source === "central_collector"
    ? "当前事件暂无时间线记录。"
    : "本地文件模式没有单独的事件时间线记录。";
}

function eventList(incidents) {
  if (!incidents.length) return '<div class="empty-state">暂无事件记录</div>';
  return `<div class="event-block">${incidents.map((incident) =>
    `<button type="button" class="event-row" data-incident="${escapeHtml(keyFor(incident))}">
      <div class="incident-meta">
        <strong>${escapeHtml(incident.deployment_key)} · ${escapeHtml(incidentServiceName(incident))}</strong>
        ${statusBadge(incidentCurrentStatus(incident))}
      </div>
      <div class="incident-subtitle">${escapeHtml(formatTime(incident.detected_at))} · ${escapeHtml(category(incident))} · ${escapeHtml(incidentNodeName(state.deployments.get(incident.deployment_key), incident))}</div>
      <div class="incident-subtitle">${escapeHtml(incidentSummary(incident))}</div>
    </button>`).join("")}</div>`;
}

const NODE_STATES = {
  healthy: "正常", fault: "异常", recovering: "恢复中", starting: "恢复中",
  scheduled_offline: "下线", unknown: "待确认",
};

function nodeHint(node) {
  const services = node.services.map((s) => {
    const npu = s.observation?.npu_healthy;
    const health = npu == null ? "NPU 未上报" : npu ? "NPU 正常" : "NPU 异常";
    return [s.service_id, health, ...(s.signals || [])].join(" · ");
  });
  return [node.name, NODE_STATES[node.status], ...services].join("\n");
}

function renderMatrix(nodes) {
  const counts = {healthy: 0, fault: 0, recovering: 0, scheduled_offline: 0, unknown: 0};
  let missing = 0;
  for (const node of nodes) {
    for (const service of node.services) {
      const status = NODE_STATES[service.status] ? service.status : "unknown";
      const visualStatus = status === "starting" ? "recovering" : status;
      counts[visualStatus]++;
      if (!node.host) missing++;
    }
  }
  const legend = Object.entries(counts).map(([status, count]) =>
    `<span><i class="square ${status}"></i>${NODE_STATES[status]} <b>${count}</b></span>`
  ).join("");
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
  $("#node-summary").innerHTML = `<div class="matrix-title">节点概览 <span class="note">共 ${total} 个服务实例${missing ? ` · ${missing} 项未定位` : ""}</span></div>
    <div class="node-legend">${legend}</div>`;
  const groups = new Map();
  for (const node of nodes) {
    for (const service of node.services) {
      const role = roleOf(service);
      if (!groups.has(role)) groups.set(role, []);
      groups.get(role).push({node, service});
    }
  }
  const grouped = [...groups.entries()].sort((a, b) =>
    a[0].localeCompare(b[0], "zh-CN"));
  const matrix = $("#node-matrix");
  const scroll = matrix.scrollTop;
  matrix.innerHTML = grouped.map(([role, entries]) => {
    const blocks = entries.sort((a, b) =>
      a.service.service_id.localeCompare(b.service.service_id) || a.node.name.localeCompare(b.node.name)
    ).map(({node, service}) => {
      const status = NODE_STATES[service.status] ? service.status : "unknown";
      const visualStatus = status === "starting" ? "recovering" : status;
      const hint = escapeHtml([node.name, service.service_id, NODE_STATES[status],
        ...(service.signals || []).map((signal) => SIGNAL_TYPES[signal] || signal),
      ].join(" · "));
      return `<button type="button" class="square instance-block ${visualStatus}"
        data-node="${escapeHtml(node.id)}" data-service-id="${escapeHtml(service.service_id)}"
        title="${hint}" aria-label="${hint}"
        aria-pressed="${state.nodeId === node.id && state.selectedService === service.service_id}"></button>`;
    }).join("");
    return `<div class="matrix-node-row">
      <span class="matrix-node-name" title="按服务身份分组">${escapeHtml(role)}</span>
      <div class="instance-blocks" role="group" aria-label="${escapeHtml(role)} 服务实例">${blocks || '<span class="note">暂无实例数据</span>'}</div>
    </div>`;
  }).join("");
  matrix.scrollTop = scroll;
}

function nodeRow(node) {
  const item = node.incidents[0];
  const services = node.services.map((s) => s.service_id).join("、");
  const reason = item ? category(item) : node.services.flatMap((s) => s.signals || []).map((s) => SIGNAL_TYPES[s] || s).join("、");
  const text = item ? STATUS_LABELS[incidentCurrentStatus(item)] : NODE_STATES[node.status];
  const link = eventLink(node, item);
  const time = item ? clockAt(item.detected_at) : "";
  return `<button type="button" class="node-row" data-node="${escapeHtml(node.id)}"
      aria-pressed="${state.nodeId === node.id}" title="${escapeHtml(nodeHint(node))}">
      <b class="truncate">${escapeHtml(node.name)}</b><span class="truncate">${escapeHtml(services || item?.service || "—")}</span>
      <span class="node-condition ${node.status}">${escapeHtml(text)}</span>
      <span class="truncate">${link ? `${link} · ` : ""}${escapeHtml(reason || "—")}</span><time>${escapeHtml(time)}</time>
    </button>`;
}

function renderNodes(deployment, active) {
  const nodes = nodeInventory(deployment?.services || [], active);
  const order = new Map(active.map((i, index) => [i, index]));
  const issues = nodes.filter((n) => !["healthy", "starting", "scheduled_offline"].includes(n.status)).sort((a, b) =>
    (order.get(a.incidents[0]) ?? Infinity) - (order.get(b.incidents[0]) ?? Infinity));
  const search = $("#node-search").value.trim().toLowerCase();
  if (!state.nodeView) state.nodeView = issues.length ? "issues" : "all";
  for (const button of document.querySelectorAll("[data-nodes]")) {
    const all = button.dataset.nodes === "all";
    const count = (all ? nodes : issues).filter((n) => n.host).length;
    const unknown = (all ? nodes : issues).length - count;
    button.textContent = `${all ? "全部节点" : "异常节点"} ${count}${unknown ? ` + ${unknown} 未定位` : ""}`;
    button.setAttribute("aria-pressed", String(button.dataset.nodes === state.nodeView));
  }
  const rows = (state.nodeView === "issues" ? issues : nodes)
    .filter((n) => n.search.includes(search));
  const selected = rows.find((n) => n.id === state.nodeId)
    || rows.find((n) => active[0] && n.incidents.includes(active[0]) && n.services.some((s) => s.service_id === active[0].service))
    || rows.find((n) => active[0] && n.incidents.includes(active[0])) || rows[0];
  state.nodeId = selected?.id;
  const preferredService = state.selectedService || selected?.incidents[0]?.service;
  state.selectedService = selected?.services.some((service) => service.service_id === preferredService)
    ? preferredService : selected?.services[0]?.service_id || null;
  renderMatrix(nodes);
  const list = $("#node-list");
  const scroll = list.scrollTop;
  list.innerHTML = rows.map(nodeRow).join("") ||
    `<div class="empty-state">${search ? "没有匹配的节点或服务" : "没有异常节点"}</div>`;
  list.scrollTop = scroll;
  return selected;
}

function setPanel(panel, html) {
  const opened = new Set([...panel.querySelectorAll("details[open] summary")].map((s) => s.textContent));
  panel.innerHTML = html;
  for (const section of panel.querySelectorAll("details")) {
    section.open = opened.has(section.querySelector("summary")?.textContent);
  }
}

function serviceIncidents(node, serviceId) {
  const direct = node.incidents.filter((incident) => incident.service === serviceId);
  if (direct.length) return direct;
  return node.incidents.filter((incident) => (
    Array.isArray(incident.affected_services) && incident.affected_services.includes(serviceId)
  ));
}

function renderNodeDetail(node, deployment) {
  const panel = $("#detail-panel");
  if (!node) {
    panel.innerHTML = "";
    return;
  }
  const picker = node.services.length > 1 ? `<div class="switch node-service-picker" role="group" aria-label="节点服务">${node.services.map((service) =>
    `<button type="button" data-service-id="${escapeHtml(service.service_id)}" aria-pressed="${service.service_id === state.selectedService}">${escapeHtml(service.service_id)}</button>`
  ).join("")}</div>` : "";
  const incidents = serviceIncidents(node, state.selectedService);
  const item = incidents[0] || null;
  const record = item ? state.nodeDetails.get(keyFor(item)) || item : null;
  const service = node.services.find((candidate) => candidate.service_id === state.selectedService);
  const probeContent = service ? renderProbeBlock(service) : "";
  const history = state.incidents.filter((incident) => incident.deployment_key === state.selectedDeployment && incidentIsResolved(incident));
  const metadata = deployment ? `<p class="detail-meta">${escapeHtml(deployment.deployment_dir)} · ${escapeHtml(serviceCount(deployment))} · 心跳 ${escapeHtml(formatAge(deployment.heartbeat_age_seconds))}
    ${deployment.monitor_stale ? tag("心跳过期", "amber") : ""}${deployment.collection_status === "unreachable" ? tag("采集不可达", "red") : ""}</p>` : "";
  setPanel(panel, `<div class="node-info">
      <h3>${escapeHtml(node.name)}</h3>
      ${node.incidents[0] && eventLink(node, node.incidents[0]) ? tag(`${eventLink(node, node.incidents[0])}节点`) : ""}
      ${node.incidents[0] ? `<span>${escapeHtml(formatTime(node.incidents[0].detected_at))}</span>` : ""}
    </div>
    ${picker}
    ${record ? `<div class="detail-meta">${escapeHtml(incidentContext(record, deployment))}</div>${renderEvidence(record)}` : `<div class="empty-inline">当前服务没有关联异常事件。</div>`}
    ${probeContent ? `<details><summary>查看服务探针</summary>${probeContent}</details>` : ""}
    ${history.length ? `<details><summary>模型历史事件（${history.length}）</summary>${eventList(history)}</details>` : ""}
    ${metadata}`);
}

function renderDetail() {
  const panel = $("#detail-panel");
  const title = $("#detail-title");
  $("#node-browser").hidden = Boolean(state.chartSelection);
  if (state.chartSelection) {
    const {kind, label} = state.chartSelection;
    const row = state.charts[kind].find((r) => r.label === label);
    title.textContent = `${label} · ${row?.count || 0} 起事件`;
    panel.innerHTML = renderMetricOverview(row?.incidents || []);
    return;
  }
  const d = state.deployments.get(state.selectedDeployment);
  const active = state.current.get(state.selectedDeployment) || [];
  const episodes = incidentEpisodeGroups(active);
  const nodeCount = incidentNodeCount(active);
  title.textContent = `${state.selectedDeployment} · ${active.length ? `${episodes.length} 起未恢复异常${nodeCount ? ` · ${nodeCount} 个节点` : ""}` : "运行详情"}`;
  const node = renderNodes(d, active);
  renderNodeDetail(node, d);
  for (const incident of node?.incidents || []) void loadNodeIncidentDetail(incident);
}

function openDetails(deploymentKey, chartSelection = null) {
  state.selectedDeployment = deploymentKey;
  state.selectedService = null;
  state.chartSelection = chartSelection;
  state.chartServiceSelections.clear();
  state.chartEpisodeRecords = [];
  state.chartDetails.clear();
  state.chartDetailRequests.clear();
  state.chartDetailErrors.clear();
  state.chartIncidentModalIndex = null;
  state.nodeEvent = state.nodeView = state.nodeId = state.nodeDetail = null;
  state.nodeDetails.clear();
  state.nodeDetailRequests.clear();
  state.expandedRoles.clear();
  $("#node-search").value = "";
  $("#detail-panel").replaceChildren();
  renderDetail();
  $("#detail-modal").showModal();
  $("#detail-modal").scrollTop = 0;
  $("#node-list").scrollTop = 0;
  $("#node-matrix").scrollTop = 0;
}

function incidentContext(item, deployment) {
  const affected = [
    ...(Array.isArray(item.affected_services) ? item.affected_services : []),
    ...(Array.isArray(item.services) ? item.services : []),
  ].filter(Boolean);
  const instances = [...new Set(affected)];
  const primary = item.service || instances[0] || "";
  const peers = instances.filter((id) => id !== primary);
  const origin = [primary || incidentServiceName(item), incidentNodeName(deployment, item)].filter(Boolean).join(" · ");
  return [peers.length ? `首报实例 ${origin}` : origin, incidentSignals(item).join(" · "),
    peers.length ? `关联实例 ${peers.slice(0, 3).join("、")}${peers.length > 3 ? ` 等 ${peers.length} 项` : ""}` : "",
  ].filter(Boolean).join(" · ");
}

function metricIncidentRecords(item) {
  const ids = Array.isArray(item?.incident_ids) ? item.incident_ids : [];
  const records = ids
    .map((incidentId) => state.lookup.get(JSON.stringify([item.deployment_key, incidentId])))
    .filter(Boolean);
  if (records.length) return records;
  const services = new Set([
    ...(Array.isArray(item?.services) ? item.services : []),
    ...(Array.isArray(item?.affected_services) ? item.affected_services : []),
  ]);
  return state.incidents.filter((incident) => (
    incident.deployment_key === item?.deployment_key
    && (!services.size || services.has(incident.service))
  ));
}

function chartIncidentRecord(index) {
  const selection = state.chartSelection;
  const row = selection ? state.charts[selection.kind]?.find((item) => item.label === selection.label) : null;
  const item = state.chartEpisodeRecords[index] || row?.incidents?.[index];
  if (!item) return null;
  const records = metricIncidentRecords(item);
  const services = metricServiceIds(item, records);
  const selectedService = state.chartServiceSelections.get(index) || records[0]?.service || services[0];
  return records.find((incident) => incident.service === selectedService) || records[0] || item;
}

function metricServiceIds(item, records) {
  return [...new Set([
    ...(Array.isArray(item?.services) ? item.services : []),
    ...(Array.isArray(item?.affected_services) ? item.affected_services : []),
    ...records.map((incident) => incident.service),
  ].filter(Boolean))];
}

function renderMetricIncident(item, index) {
  const records = metricIncidentRecords(item);
  const services = metricServiceIds(item, records);
  const selectedService = state.chartServiceSelections.get(index) || records[0]?.service || services[0];
  const baseRecord = records.find((incident) => incident.service === selectedService) || records[0] || item;
  const record = state.chartDetails.get(keyFor(baseRecord)) || baseRecord;
  const deployment = state.deployments.get(item.deployment_key);
  return `<article class="chart-incident-detail">
    <div class="detail-meta">首次发现 ${escapeHtml(formatTime(item.detected_at || record?.detected_at))} · 涉及 ${services.length} 个服务实例</div>
    <div class="chart-service-picker" role="group" aria-label="异常服务实例">
      ${services.map((serviceId) => `<button type="button" data-chart-incident="${index}" data-chart-service="${escapeHtml(serviceId)}" aria-pressed="${serviceId === selectedService}">${escapeHtml(serviceId)}</button>`).join("")}
    </div>
    ${record ? `<div class="detail-meta">${escapeHtml(incidentContext(record, deployment))}</div>${renderEvidence(record)}` : `<div class="empty-inline">暂无对应服务实例详情。</div>`}
  </article>`;
}

function renderMetricIncidents(items) {
  if (!items.length) return '<div class="empty-state">暂无异常事件记录</div>';
  return `<div class="chart-incident-list">${items.map((item, index) => renderMetricIncident(item, index)).join("")}</div>`;
}

function renderMetricOverview(items) {
  if (!items.length) return '<div class="empty-state">暂无异常事件记录</div>';
  const ordered = [...items].sort((left, right) => {
    const leftTime = Date.parse(left.detected_at || left.updated_at || "") || 0;
    const rightTime = Date.parse(right.detected_at || right.updated_at || "") || 0;
    if (rightTime !== leftTime) return rightTime - leftTime;
    return (Date.parse(right.updated_at || "") || 0) - (Date.parse(left.updated_at || "") || 0);
  });
  state.chartEpisodeRecords = ordered;
  return `<div class="event-block">${ordered.map((incident, index) =>
    `<button type="button" class="event-row" data-incident="${escapeHtml(keyFor(incident))}" data-chart-episode="${index}">
      <div class="incident-meta">
        <strong>${escapeHtml(incident.deployment_key)} · ${escapeHtml(incidentServiceName(incident))}</strong>
        ${statusBadge(incidentCurrentStatus(incident))}
      </div>
      <div class="incident-subtitle">${escapeHtml(formatTime(incident.detected_at))} · ${escapeHtml(category(incident))} · ${escapeHtml(incidentNodeName(state.deployments.get(incident.deployment_key), incident))}</div>
      <div class="incident-subtitle">${escapeHtml(incidentSummary(incident))}</div>
    </button>`).join("")}</div>`;
}

function renderEvidence(item) {
  const monitor = item.monitor_status || item.panel_status;
  const agent = item.agent_status || (item.status !== "recovered_observed" ? item.status : null);

  const evidence = [["执行记录", item.recovery], ["验收结果", item.validation]]
    .filter(([, value]) => value != null)
    .map(([label, value]) => `<details><summary>${label}</summary><pre>${escapeHtml(JSON.stringify(value, null, 2))}</pre></details>`).join("");
  return `<div class="incident-meta">
      <div>监控 ${statusBadge(monitor || "unknown")}</div><div>Agent ${statusBadge(agent || "idle")}</div>
    </div>
    ${item.summary && item.summary !== item.diagnosis?.summary ? `<p>${escapeHtml(item.summary)}</p>` : ""}
    ${item.status === "recovered_observed" ? '<p class="amber">监控已观察到恢复，尚无 Agent 完整验收结论。</p>' : ""}
    <div class="incident-detail-grid">${renderDiagnosis(item)}${renderRecoveryPlan(item)}${renderIncidentTimeline(item)}</div>
    ${evidence}`;
}

function renderIncidentModal() {
  state.chartIncidentModalIndex = null;
  const item = state.detail || state.lookup.get(state.selectedIncident);
  $("#incident-modal-title").textContent = item ? `${item.deployment_key} · ${incidentServiceName(item)}` : "事件详情";
  $("#incident-modal-context").textContent = item ? formatTime(item.detected_at || item.updated_at) : "";
  $("#incident-modal-signals").textContent = item ? incidentContext(item, state.deployments.get(item.deployment_key)) : "";
  setPanel($("#incident-modal-content"), item ? renderEvidence(item) : '<div class="empty-state">未找到事件记录</div>');
}

function renderChartIncidentModal(index) {
  state.chartIncidentModalIndex = index;
  const selection = state.chartSelection;
  const row = selection ? state.charts[selection.kind].find((item) => item.label === selection.label) : null;
  const item = state.chartEpisodeRecords[index] || row?.incidents?.[index];
  $("#incident-modal-title").textContent = item ? `${item.deployment_key} · 服务实例详情` : "事件详情";
  $("#incident-modal-context").textContent = item ? `${item.deployment_key} · ${formatTime(item.detected_at)}` : "";
  $("#incident-modal-signals").textContent = item ? `本次异常涉及 ${metricServiceIds(item, metricIncidentRecords(item)).length} 个服务实例` : "";
  setPanel($("#incident-modal-content"), item ? renderMetricIncident(item, index) : '<div class="empty-state">未找到异常事件记录</div>');
  void loadChartIncidentDetail(index);
}

async function loadIncidentDetail(forNode = false) {
  const field = forNode ? "nodeEvent" : "selectedIncident";
  const selected = state[field];
  if (!selected || state.data.source !== "central_collector") return;
  const path = JSON.parse(selected).map(encodeURIComponent).join("/");
  try {
    const response = await fetch(`/api/v1/incidents/${path}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const item = await response.json();
    if (state[field] !== selected) return;
    if (forNode) {
      state.nodeDetail = item;
      renderDetail();
    } else {
      state.detail = item;
      renderIncidentModal();
    }
  } catch {
    if (state[field] === selected) {
      const target = forNode ? $("#detail-panel .detail-meta") : $("#incident-modal-signals");
      if (target) target.textContent += " · 详细时间线获取失败，正在展示快照";
    }
  }
}

async function loadChartIncidentDetail(index) {
  if (state.data?.source !== "central_collector") return;
  const baseRecord = chartIncidentRecord(index);
  if (!baseRecord?.incident_id) return;
  const key = keyFor(baseRecord);
  if (state.chartDetails.has(key) || state.chartDetailRequests.has(key)) return;
  state.chartDetailRequests.add(key);
  state.chartDetailErrors.delete(key);
  const path = JSON.parse(key).map(encodeURIComponent).join("/");
  try {
    const response = await fetch(`/api/v1/incidents/${path}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.chartDetails.set(key, {...baseRecord, ...(await response.json())});
    if (state.chartIncidentModalIndex === index && $("#incident-modal").open) {
      renderChartIncidentModal(index);
    }
  } catch {
    state.chartDetailErrors.add(key);
    if (state.chartIncidentModalIndex === index && $("#incident-modal").open) {
      renderChartIncidentModal(index);
    }
  } finally {
    state.chartDetailRequests.delete(key);
  }
}

async function loadNodeIncidentDetail(incident) {
  if (!incident || state.data.source !== "central_collector") return;
  const key = keyFor(incident);
  if (state.nodeDetails.has(key) || state.nodeDetailRequests.has(key)) return;
  state.nodeDetailRequests.add(key);
  const path = JSON.parse(key).map(encodeURIComponent).join("/");
  try {
    const response = await fetch(`/api/v1/incidents/${path}`, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.nodeDetails.set(key, await response.json());
    if ($("#detail-modal").open) renderDetail();
  } catch {
    // The materialized incident remains visible when its detailed timeline is unavailable.
  } finally {
    state.nodeDetailRequests.delete(key);
  }
}

function renderDashboard(data) {
  state.data = data;
  state.deployments = new Map(data.deployments.map((d) => [d.deployment_key, d]));
  state.incidents = data.incidents;
  state.current = currentModels(data.incidents);
  state.lookup = new Map(data.incidents.map((i) => [keyFor(i), i]));
  const scope = $("#scope-filter");
  const keys = [...new Set(data.deployment_keys || [...state.deployments.keys()])];
  const selected = scope.value;
  if (keys.join("\n") !== [...scope.options].slice(1).map((o) => o.value).join("\n")) {
    scope.replaceChildren(new Option("全部部署", ""), ...keys.map((key) => new Option(key, key)));
  }
  scope.value = selected && keys.includes(selected) ? selected : "";
  $("#source").textContent = data.source === "central_collector" ? "中央采集" : "本地文件";
  renderSummary();
  renderMetrics();
  renderFaultProgress();
  renderDeployments();
  const chartModalIndex = state.chartIncidentModalIndex;
  const chartModalWasOpen = $("#incident-modal").open && chartModalIndex != null && Boolean(state.chartSelection);
  if ($("#detail-modal").open) {
    state.nodeDetails.clear();
    state.nodeDetailRequests.clear();
    renderDetail();
  }
  if (chartModalWasOpen) {
    state.chartIncidentModalIndex = chartModalIndex;
    renderChartIncidentModal(chartModalIndex);
    if (!$("#incident-modal").open) $("#incident-modal").showModal();
    return;
  }
  if ($("#incident-modal").open) {
    if (state.chartIncidentModalIndex != null && state.chartSelection) {
      renderChartIncidentModal(state.chartIncidentModalIndex);
      return;
    }
    const updated = state.lookup.get(state.selectedIncident);
    state.detail = updated && state.detail ? {...updated, timeline: state.detail.timeline} : null;
    renderIncidentModal();
    void loadIncidentDetail();
  }
}

async function loadDashboard(force = false) {
  if (state.request && !force) return;
  state.request?.abort();
  const request = new AbortController();
  state.request = request;
  const refresh = $("#refresh-button");
  refresh.setAttribute("aria-busy", "true");
  const query = new URLSearchParams({window_days: $("#period-filter").value});
  const scope = $("#scope-filter").value;
  if (scope) query.set("deployment_key", scope);
  try {
    const response = await fetch(`/api/dashboard?${query}`, {cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (request !== state.request) return;
    const deploymentKeys = new Set(data.deployment_keys || data.deployments.map((item) => item.deployment_key));
    if (scope && !deploymentKeys.has(scope)) {
      $("#scope-filter").value = "";
      $("#search-input").value = "";
      $("#status-filter").value = "all";
      state.scope = "";
      state.expanded = false;
      state.page = 1;
      if ($("#detail-modal").open) $("#detail-modal").close();
      if ($("#incident-modal").open) $("#incident-modal").close();
      void loadDashboard(true);
      return;
    }
    renderDashboard(data);
    $("#load-error").hidden = true;
    $("#refresh-status").textContent = `${formatTime(data.generated_at)} 更新`;
    state.scope = scope;
  } catch (error) {
    if (request.signal.aborted) return;
    $("#scope-filter").value = state.scope || "";
    $("#period-filter").value = state.data?.fault_metrics?.window_days || 7;
    $("#load-error").hidden = false;
    $("#load-error").textContent = `刷新失败（${error.message}）。${state.data ? "显示上次成功获取的快照。" : "请检查看板服务。"}10 秒后重试。`;
    if (!state.data) $("#refresh-status").textContent = "重试";
  } finally {
    if (request === state.request) {
      state.request = null;
      refresh.setAttribute("aria-busy", "false");
    }
  }
}

function setEventView(view) {
  state.progressView = view;
  state.expanded = false;
  renderFaultProgress();
  $("#fault-progress-list").scrollTop = 0;
}

function resetTable() {
  state.page = 1;
  if (state.data) renderDeployments();
}

$("#refresh-button").addEventListener("click", () => loadDashboard(true));
for (const control of [$("#scope-filter"), $("#period-filter")]) {
  control.addEventListener("change", () => {
    if (control.id === "scope-filter") {
      $("#search-input").value = "";
      $("#status-filter").value = "all";
      state.expanded = false;
      state.page = 1;
    }
    void loadDashboard(true);
  });
}
$("#search-input").addEventListener("input", resetTable);
$("#status-filter").addEventListener("change", resetTable);

$("#detail-modal").addEventListener("close", () => {
  state.nodeEvent = null;
  state.nodeDetail = null;
  state.nodeDetails.clear();
  state.nodeDetailRequests.clear();
  state.chartServiceSelections.clear();
});
$("#node-search").addEventListener("input", () => {
  $("#node-list").scrollTop = 0;
  renderDetail();
});

document.addEventListener("click", (event) => {
  const element = event.target.closest(".incident-row")?.querySelector(".action")
    || event.target.closest("button, tr, dialog");
  if (!element) return;
  if (element.hasAttribute("data-close") || (event.target === element && element.matches("dialog"))) {
    element.closest("dialog").close();
    return;
  }
  if (!state.data) return;
  const {kpi, page, incident, chart, value, progressView} = element.dataset;
  const row = element.closest("tr");
  const {layout, nodes, node, role, nodeEvent, serviceId, chartIncident, chartService, chartEpisode} = element.dataset;
  if (chartIncident != null && chartService) {
    state.chartServiceSelections.set(Number(chartIncident), chartService);
    renderChartIncidentModal(Number(chartIncident));
  } else if (chartEpisode != null) {
    renderChartIncidentModal(Number(chartEpisode));
    if (!$("#incident-modal").open) $("#incident-modal").showModal();
  } else if (layout) {
    state.layout = layout;
    resetTable();
  } else if (nodes) {
    state.nodeView = nodes;
    $("#node-list").scrollTop = 0;
    renderDetail();
  } else if (node) {
    if (element.closest("#node-matrix")) {
      $("#node-search").value = "";
      if (element.classList.contains("healthy")) state.nodeView = "all";
    }
    state.nodeId = node;
    state.selectedService = serviceId || null;
    renderDetail();
    $("#node-list [aria-pressed=true]")?.scrollIntoView({block: "nearest"});
  } else if (role) {
    if (state.expandedRoles.has(role)) state.expandedRoles.delete(role);
    else state.expandedRoles.add(role);
    renderDetail();
  } else if (nodeEvent) {
    state.nodeEvent = nodeEvent;
    state.nodeDetail = null;
    state.selectedService = null;
    renderDetail();
  } else if (serviceId) {
    state.selectedService = serviceId;
    renderDetail();
  } else if (incident && element.hasAttribute("data-model-events")) {
    openDetails(JSON.parse(incident)[0]);
  } else if (incident) {
    state.selectedIncident = incident;
    state.detail = null;
    renderIncidentModal();
    if (!$("#incident-modal").open) $("#incident-modal").showModal();
    void loadIncidentDetail();
  } else if (chart) {
    openDetails(null, {kind: chart, label: state.charts[chart][value].label});
  } else if (element.dataset.deploymentKey || row?.dataset.deploymentKey) {
    openDetails(element.dataset.deploymentKey || row.dataset.deploymentKey);
  } else if (progressView) {
    setEventView(progressView);
  } else if (element.id === "toggle-events") {
    state.expanded = !state.expanded;
    renderFaultProgress();
  } else if (page) {
    state.page = Number(page);
    renderDeployments();
  } else if (kpi) {
    if (kpi === "incidents" || kpi === "rate") {
      setEventView(kpi === "rate" ? "history" : "current");
      $("#events").scrollIntoView({block: "nearest"});
    } else {
      $("#search-input").value = "";
      $("#status-filter").value = {unknown: "unconfirmed", deployments: "all"}[kpi] || kpi;
      resetTable();
      $("#deployments").scrollIntoView({block: "nearest"});
    }
  }
});
$("#incident-modal").addEventListener("close", () => {
  state.selectedIncident = null;
  state.detail = null;
  state.chartDetails.clear();
  state.chartDetailRequests.clear();
  state.chartDetailErrors.clear();
  state.chartIncidentModalIndex = null;
});

loadDashboard();
setInterval(loadDashboard, 10000);
