const state = {
  data: null,
  selectedDeployment: null,
  selectedService: null,
  selectedIncident: null,
  incidentDetails: {},
  incidentModalOpen: false,
  incidentModalReturnFocus: null,
  search: "",
  status: "all",
  loading: false,
};

const STATUS_LABELS = {
  healthy: "正常",
  fault: "故障",
  unknown: "未知",
  attention: "需关注",
  no_data: "无数据",
  recovered_observed: "已观察恢复",
  recovered: "已恢复",
  recovered_degraded: "降级恢复",
  processing: "诊断中",
  waiting_for_user: "等待用户",
  recovering: "恢复中",
  validating: "验收中",
  failed: "处理失败",
  idle: "未处理",
  pending: "待执行",
  running: "进行中",
  completed: "已完成",
  unreachable: "采集不可达",
};

const STATUS_TONES = {
  recovered_observed: "healthy",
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
};

const OUTCOME_LABELS = {
  ok: "通过",
  failed: "失败",
  unknown: "未知",
};

const EVENT_TYPE_LABELS = {
  incident_detected: "检测到故障",
  incident_observed: "更新故障状态",
  recovered_observed: "观察到服务恢复",
};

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
  return EVENT_TYPE_LABELS[eventType] || eventType;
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
  return `${healthy}/${total} 正常${fault ? ` · ${fault} 故障` : ""}${unknown ? ` · ${unknown} 未知` : ""}`;
}

function deploymentForIncident(incident) {
  return state.data?.deployments?.find(
    (deployment) => deployment.deployment_key === incident?.deployment_key,
  );
}

function incidentSignals(incident) {
  const deployment = deploymentForIncident(incident);
  const service = deployment?.services?.find(
    (item) =>
      item.service_id === incident?.service ||
      (item.incidents || []).some(
        (related) => related.incident_id === incident?.incident_id,
      ),
  );
  if (service?.has_recorded_probe) {
    return Array.isArray(service.signals) ? service.signals : [];
  }
  return Array.isArray(incident?.signals) ? incident.signals : [];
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
  if (!service?.has_recorded_probe) {
    if (service?.probe_round_status === "running") {
      return "当前轮次正在探测，请等待监控进程完成下一轮巡检后查看最新结果。";
    }
    return "当前轮次还没有可展示的探针结果，请等待监控进程完成下一轮巡检。";
  }
  return "当前轮次没有返回可展开的探针明细。";
}

function deploymentMatches(deployment) {
  if (state.status !== "all" && deployment.status !== state.status) return false;
  const haystack = [
    deployment.deployment_key,
    deployment.deployment_dir,
    ...(deployment.services || []).flatMap((service) => [
      service.service_id,
      service.config?.host,
      service.config?.role,
    ]),
  ].join(" ").toLowerCase();
  return haystack.includes(state.search.trim().toLowerCase());
}

function renderSummary() {
  const summary = state.data?.summary || {};
  document.querySelector("#kpi-deployments").textContent = summary.deployment_count ?? "--";
  document.querySelector("#kpi-healthy").textContent = summary.healthy_count ?? "--";
  document.querySelector("#kpi-fault").textContent = summary.fault_count ?? "--";
  document.querySelector("#kpi-unknown").textContent = summary.unknown_count ?? "--";
  document.querySelector("#kpi-incidents").textContent = summary.active_incident_count ?? "--";
}

function renderDeployments() {
  const deployments = (state.data?.deployments || []).filter(deploymentMatches);
  const body = document.querySelector("#deployment-table-body");
  document.querySelector("#deployment-count").textContent = deployments.length;
  document.querySelector("#deployment-empty").classList.toggle("hidden", deployments.length > 0);
  body.innerHTML = deployments.map((deployment) => {
    const selected = deployment.deployment_key === state.selectedDeployment;
    const firstService = deployment.services?.[0]?.config || {};
    return `<tr class="${selected ? "selected" : ""}" data-deployment-key="${escapeHtml(deployment.deployment_key)}">
      <td>
        <div class="deployment-name">${escapeHtml(deployment.deployment_key)}</div>
        <div class="deployment-subtitle">${escapeHtml(firstService.role || firstService.host || "未提供角色")}</div>
      </td>
      <td>${statusBadge(deployment.status)}</td>
      <td><span class="table-note">${escapeHtml(serviceCount(deployment))}</span></td>
      <td><span class="table-note">${escapeHtml(formatAge(deployment.heartbeat_age_seconds))}</span>${deployment.collection_status === "unreachable" ? `<div class="deployment-subtitle">数据已过期</div>` : ""}</td>
      <td>${deployment.active_incidents?.length ? tag(deployment.active_incidents.length, "red") : `<span class="table-note">0</span>`}</td>
    </tr>`;
  }).join("");
  body.querySelectorAll("[data-deployment-key]").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedDeployment = row.dataset.deploymentKey;
      state.selectedService = null;
      state.selectedIncident = null;
      render();
    });
  });
}

function renderIncidents() {
  const incidents = (state.data?.incidents || []).filter((incident) => {
    if (["recovered", "recovered_degraded", "recovered_observed"].includes(incident.status)) return false;
    if (!state.data?.deployments?.some((deployment) => deploymentMatches(deployment))) return true;
    const matchingDeployment = state.data.deployments.find((deployment) => deployment.deployment_key === incident.deployment_key);
    return matchingDeployment ? deploymentMatches(matchingDeployment) : true;
  }).slice(0, 20);
  const list = document.querySelector("#incident-list");
  document.querySelector("#incident-count").textContent = incidents.length;
  document.querySelector("#incident-empty").classList.toggle("hidden", incidents.length > 0);
  list.innerHTML = incidents.map((incident) => {
    const panelStatus = incident.panel_status || "fault";
    const signals = incidentSignals(incident);
    return `<button class="incident-item" type="button" data-incident-key="${escapeHtml(incident.deployment_key)}" data-incident-id="${escapeHtml(incident.incident_id || "")}">
      <div class="incident-meta"><span>${escapeHtml(formatTime(incident.updated_at || incident.detected_at))}</span>${statusBadge(panelStatus)}</div>
      <div class="incident-name">${escapeHtml(incident.service || incident.recovery_group || "未命名服务")}</div>
      <div class="incident-subtitle">${escapeHtml(incident.deployment_key)} · ${escapeHtml(incident.status || "detected")}</div>
      <div class="incident-signals">当前信号：${signalTags(signals, panelStatus === "unknown")}</div>
    </button>`;
  }).join("");
  list.querySelectorAll("[data-incident-key]").forEach((item) => {
    item.addEventListener("click", () => {
      openIncidentModal(item.dataset.incidentKey, item.dataset.incidentId || null, item);
    });
  });
}

function renderServiceTable(deployment) {
  const services = deployment.services || [];
  if (!services.length) return `<div class="empty-state">清单中没有 services</div>`;
  const selectedService = services.find((service) => service.service_id === state.selectedService) || services.find((service) => service.status !== "healthy") || services[0];
  state.selectedService = selectedService?.service_id || null;
  return `<div class="service-table-wrap"><table>
    <thead><tr><th>服务</th><th>角色 / 节点</th><th>状态</th><th>探针信号</th></tr></thead>
    <tbody>${services.map((service) => {
      const config = service.config || {};
      return `<tr class="${service.service_id === state.selectedService ? "active" : ""}" data-service-id="${escapeHtml(service.service_id)}">
        <td><strong>${escapeHtml(service.service_id)}</strong><div class="service-meta">${escapeHtml(config.deployment_mode || "container")}</div></td>
        <td><div>${escapeHtml(config.role || "-")}</div><div class="service-meta">${escapeHtml(config.host || "-")}</div></td>
        <td>${statusBadge(service.status)}</td>
        <td>${serviceSignalMarkup(service)}</td>
      </tr>`;
    }).join("")}</tbody>
  </table></div>`;
}

function selectedServiceFor(deployment) {
  return deployment.services?.find((service) => service.service_id === state.selectedService) || deployment.services?.find((service) => service.status !== "healthy") || deployment.services?.[0];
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
  return `<div class="probe-block">${header}${entries.map(([name, detail]) => {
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

function incidentFor(deployment) {
  const incidents = deployment.incidents || [];
  const current = incidents.find((incident) => incident.incident_id === state.selectedIncident)
    || incidents.find((incident) => !["recovered", "recovered_degraded", "recovered_observed"].includes(incident.status))
    || incidents[0];
  if (!current) return null;
  state.selectedIncident = current.incident_id || null;
  return state.incidentDetails[`${deployment.deployment_key}:${current.incident_id}`] || current;
}

function incidentServiceName(incident) {
  return incident?.service || incident?.recovery_group || "未命名服务";
}

function incidentNodeName(deployment, incident) {
  if (incident?.node) return incident.node;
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
    </div>`).join("")}</div>` : `<div class="empty-inline">点击事件后加载 Collector 时间线；本地文件模式只显示当前事件内容。</div>`}
  </section>`;
}

function renderIncidentDetail(deployment) {
  const incident = incidentFor(deployment);
  if (!incident) return `<div class="incident-detail"><div class="empty-state">当前部署没有故障事件</div></div>`;
  return `<div class="incident-detail">
    <div class="incident-detail-head">
      <div><p class="eyebrow">INCIDENT DETAIL</p><h3>故障事件：${escapeHtml(incidentServiceName(incident))}</h3><div class="incident-subtitle">${escapeHtml(formatTime(incident.updated_at || incident.detected_at))}</div></div>
      <div class="incident-status-stack"><span>监控：${escapeHtml(STATUS_LABELS[incident.monitor_status] || incident.monitor_status || incident.panel_status || "未知")}</span><span>Agent：${escapeHtml(STATUS_LABELS[incident.agent_status] || incident.agent_status || incident.status || "未处理")}</span></div>
    </div>
    <div class="incident-detail-grid">${renderDiagnosis(incident)}${renderRecoveryPlan(incident)}${renderIncidentTimeline(incident)}</div>
  </div>`;
}

function renderIncidentModal() {
  const modal = document.querySelector("#incident-modal");
  const content = document.querySelector("#incident-modal-content");
  const deployment = state.data?.deployments?.find((item) => item.deployment_key === state.selectedDeployment);
  const visible = Boolean(state.incidentModalOpen && deployment);
  modal.classList.toggle("hidden", !visible);
  modal.setAttribute("aria-hidden", String(!visible));
  document.body.classList.toggle("modal-open", visible);
  if (visible) {
    content.innerHTML = renderIncidentDetail(deployment);
    const incident = incidentFor(deployment);
    const serviceName = incidentServiceName(incident);
    const nodeName = incidentNodeName(deployment, incident);
    const signals = incident ? incidentSignals(incident) : [];
    document.querySelector("#incident-modal-title").textContent = `故障事件：${serviceName}`;
    document.querySelector("#incident-modal-context").textContent = [
      nodeName,
      deployment.deployment_key,
      formatTime(incident?.updated_at || incident?.detected_at),
    ].filter(Boolean).join(" · ");
    const signalElement = document.querySelector("#incident-modal-signals");
    signalElement.textContent = signals.length ? `当前信号：${signals.join(", ")}` : "";
    signalElement.classList.toggle("hidden", !signals.length);
  } else {
    content.innerHTML = "";
  }
}

function openIncidentModal(deploymentKey, incidentId, returnFocus = null) {
  state.selectedDeployment = deploymentKey;
  state.selectedIncident = incidentId || null;
  state.incidentModalOpen = true;
  state.incidentModalReturnFocus = returnFocus;
  render();
  document.querySelector("#incident-modal-close")?.focus();
  void loadIncidentDetail(deploymentKey, incidentId);
}

function closeIncidentModal() {
  state.incidentModalOpen = false;
  const returnFocus = state.incidentModalReturnFocus;
  state.incidentModalReturnFocus = null;
  render();
  if (returnFocus && document.contains(returnFocus)) returnFocus.focus();
}

function renderEventBlock(deployment) {
  const incidents = (deployment.incidents || []).slice(0, 12);
  if (!incidents.length) return `<div class="event-block"><div class="empty-state">暂无事件记录</div></div>`;
  return `<div class="event-block">${incidents.map((incident) => `<button class="event-row ${incident.incident_id === state.selectedIncident ? "selected" : ""}" type="button" data-event-id="${escapeHtml(incident.incident_id || "")}">
    <div class="incident-meta"><span>${escapeHtml(formatTime(incident.updated_at || incident.detected_at))}</span>${statusBadge(incident.panel_status || "fault")}</div>
    <div class="incident-name">故障事件：${escapeHtml(incidentServiceName(incident))}</div>
    <div class="incident-subtitle">${escapeHtml(incident.status || "detected")} · 当前信号：${escapeHtml(incidentSignals(incident).join(", ") || "无当前信号")}</div>
    <div class="incident-subtitle">${escapeHtml(incidentSummary(incident))}</div>
  </button>`).join("")}</div>`;
}

function renderDetail() {
  const deployment = state.data?.deployments?.find((item) => item.deployment_key === state.selectedDeployment) || state.data?.deployments?.[0];
  const panel = document.querySelector("#detail-panel");
  if (!deployment) {
    panel.innerHTML = `<div class="empty-state">没有可展示的部署。请确认 --root 或 --manifest 指向包含 monitor-manifest.json 的目录。</div>`;
    return;
  }
  state.selectedDeployment = deployment.deployment_key;
  const selectedService = selectedServiceFor(deployment);
  panel.innerHTML = `<div class="detail-content">
    <div class="detail-top">
      <div><p class="eyebrow">DEPLOYMENT DETAIL</p><h2>${escapeHtml(deployment.deployment_key)}</h2><div class="detail-meta"><span>目录：${escapeHtml(deployment.deployment_dir)}</span></div></div>
      <div class="detail-actions"><span class="detail-label">当前状态</span>${statusBadge(deployment.status)}</div>
    </div>
    <div class="detail-grid">
      <div><div class="subsection-title">服务状态</div>${renderServiceTable(deployment)}</div>
      <div><div class="subsection-title">当前服务探针</div>${renderProbeBlock(selectedService)}<div class="subsection-title" style="margin-top: 18px">事件时间线</div>${renderEventBlock(deployment)}</div>
    </div>
  </div>`;
  panel.querySelectorAll("[data-service-id]").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedService = row.dataset.serviceId;
      renderDetail();
    });
  });
  panel.querySelectorAll("[data-event-id]").forEach((row) => {
    row.addEventListener("click", () => {
      openIncidentModal(deployment.deployment_key, row.dataset.eventId || null, row);
    });
  });
}

async function loadIncidentDetail(deploymentKey, incidentId) {
  if (!deploymentKey || !incidentId) return;
  const cacheKey = `${deploymentKey}:${incidentId}`;
  try {
    const response = await fetch(`/api/v1/incidents/${encodeURIComponent(deploymentKey)}/${encodeURIComponent(incidentId)}`, { cache: "no-store" });
    if (!response.ok) return;
    state.incidentDetails[cacheKey] = await response.json();
    renderIncidentModal();
  } catch {
    // Local-file mode intentionally has no central incident timeline endpoint.
  }
}

function render() {
  renderSummary();
  renderDeployments();
  renderIncidents();
  renderDetail();
  renderIncidentModal();
}

async function loadDashboard() {
  if (state.loading) return;
  state.loading = true;
  document.querySelector("#refresh-status").textContent = "正在刷新...";
  try {
    const response = await fetch("/api/dashboard", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.data = await response.json();
    const available = state.data.deployments || [];
    if (!available.some((deployment) => deployment.deployment_key === state.selectedDeployment)) {
      state.selectedDeployment = available[0]?.deployment_key || null;
      state.selectedService = null;
      state.selectedIncident = null;
    }
    render();
    if (state.selectedDeployment && state.selectedIncident) {
      void loadIncidentDetail(state.selectedDeployment, state.selectedIncident);
    }
    document.querySelector("#refresh-status").textContent = `更新于 ${formatTime(state.data.generated_at)}`;
  } catch (error) {
    document.querySelector("#refresh-status").textContent = `读取失败：${error.message}`;
  } finally {
    state.loading = false;
  }
}

document.querySelector("#refresh-button").addEventListener("click", loadDashboard);
document.querySelector("#search-input").addEventListener("input", (event) => {
  state.search = event.target.value;
  render();
});
document.querySelector("#status-filter").addEventListener("change", (event) => {
  state.status = event.target.value;
  render();
});

document.querySelector("#incident-modal-close").addEventListener("click", closeIncidentModal);
document.querySelector("#incident-modal").addEventListener("click", (event) => {
  if (event.target.matches("[data-close-incident]")) closeIncidentModal();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && state.incidentModalOpen) closeIncidentModal();
});

loadDashboard();
setInterval(loadDashboard, 10000);
