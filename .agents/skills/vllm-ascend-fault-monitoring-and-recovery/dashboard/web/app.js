const state = {
  data: null,
  selectedDeployment: null,
  selectedService: null,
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
};

const OUTCOME_LABELS = {
  ok: "通过",
  failed: "失败",
  unknown: "未知",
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
  const visualStatus = status === "recovered_observed" ? "healthy" : status;
  return `<span class="status-line"><span class="status-dot ${escapeHtml(visualStatus)}"></span><span class="status-text ${escapeHtml(visualStatus)}">${escapeHtml(label)}</span></span>`;
}

function tag(value, tone = "") {
  return `<span class="tag ${tone}">${escapeHtml(value)}</span>`;
}

function signalTags(signals, unknown = false) {
  const values = Array.isArray(signals) ? signals : [];
  if (!values.length && !unknown) return `<span class="table-note">无异常信号</span>`;
  return values.map((value) => tag(value, unknown ? "amber" : "red")).join("");
}

function serviceCount(deployment) {
  const total = deployment.service_count ?? 0;
  const healthy = deployment.healthy_service_count ?? 0;
  const fault = deployment.fault_service_count ?? 0;
  const unknown = deployment.unknown_service_count ?? 0;
  return `${healthy}/${total} 正常${fault ? ` · ${fault} 故障` : ""}${unknown ? ` · ${unknown} 未知` : ""}`;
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
      <td><span class="table-note">${escapeHtml(formatAge(deployment.heartbeat_age_seconds))}</span></td>
      <td>${deployment.active_incidents?.length ? tag(deployment.active_incidents.length, "red") : `<span class="table-note">0</span>`}</td>
    </tr>`;
  }).join("");
  body.querySelectorAll("[data-deployment-key]").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedDeployment = row.dataset.deploymentKey;
      state.selectedService = null;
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
    const signals = Array.isArray(incident.signals) ? incident.signals : [];
    return `<button class="incident-item" type="button" data-incident-key="${escapeHtml(incident.deployment_key)}">
      <div class="incident-meta"><span>${escapeHtml(formatTime(incident.updated_at || incident.detected_at))}</span>${statusBadge(panelStatus)}</div>
      <div class="incident-name">${escapeHtml(incident.service || incident.recovery_group || "未命名服务")}</div>
      <div class="incident-subtitle">${escapeHtml(incident.deployment_key)} · ${escapeHtml(incident.status || "detected")}</div>
      <div class="incident-signals">${signalTags(signals, panelStatus === "unknown")}</div>
    </button>`;
  }).join("");
  list.querySelectorAll("[data-incident-key]").forEach((item) => {
    item.addEventListener("click", () => {
      state.selectedDeployment = item.dataset.incidentKey;
      state.selectedService = null;
      render();
      document.querySelector("#detail-panel")?.scrollIntoView({ behavior: "smooth", block: "start" });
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
        <td>${signalTags(service.signals, service.status === "unknown" || service.inconclusive_probes?.length > 0)}</td>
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
    return `<div class="probe-block">${header}<div class="empty-state">该部署目录还没有记录完整的 service_results，请等待监控进程完成下一轮巡检。</div></div>`;
  }
  return `<div class="probe-block">${header}${entries.map(([name, detail]) => {
    const outcome = detail?.outcome || "unknown";
    const kind = detail?.kind || "-";
    const code = detail?.returncode == null ? "-" : detail.returncode;
    const elapsed = detail?.elapsed_ms == null ? "-" : `${detail.elapsed_ms} ms`;
    return `<div class="probe-row"><span class="probe-name">${escapeHtml(name)}</span><span class="probe-kind">${escapeHtml(kind)} · rc ${escapeHtml(code)} · ${escapeHtml(elapsed)}</span><span class="probe-outcome ${escapeHtml(outcome)}">${escapeHtml(OUTCOME_LABELS[outcome] || outcome)}</span></div>`;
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
    const value = diagnosis.conclusion || diagnosis.summary || diagnosis.status;
    if (value) return `诊断：${value}`;
  }
  return incident.status === "detected" ? "等待 Agent 复核" : "暂无恢复摘要";
}

function renderEventBlock(deployment) {
  const incidents = (deployment.incidents || []).slice(0, 12);
  if (!incidents.length) return `<div class="event-block"><div class="empty-state">暂无事件记录</div></div>`;
  return `<div class="event-block">${incidents.map((incident) => `<button class="event-row" type="button">
    <div class="incident-meta"><span>${escapeHtml(formatTime(incident.updated_at || incident.detected_at))}</span>${statusBadge(incident.panel_status || "fault")}</div>
    <div class="incident-name">${escapeHtml(incident.incident_id || "incident")}</div>
    <div class="incident-subtitle">${escapeHtml(incident.status || "detected")} · ${escapeHtml((incident.signals || []).join(", ") || "无信号")}</div>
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
      <div><p class="eyebrow">DEPLOYMENT DETAIL</p><h2>${escapeHtml(deployment.deployment_key)}</h2><div class="detail-meta"><span>目录：${escapeHtml(deployment.deployment_dir)}</span><span>最近心跳：${escapeHtml(formatAge(deployment.heartbeat_age_seconds))}</span><span>巡检次数：${escapeHtml(deployment.heartbeat_count ?? "-")}</span></div></div>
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
}

function render() {
  renderSummary();
  renderDeployments();
  renderIncidents();
  renderDetail();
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
    }
    render();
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

loadDashboard();
setInterval(loadDashboard, 10000);
