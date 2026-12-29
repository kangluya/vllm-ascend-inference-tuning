// A host may run several components. Keep unidentified services separate without
// counting them as physical hosts or merging unrelated incidents by role.
export function roleOf(service) {
  const role = service?.config?.role;
  return typeof role === "string" && role.trim() ? role.trim() : "未声明角色";
}

function nodeStatus(node) {
  const stages = node.incidents.map((i) => i.agent_status || i.status);
  const serviceStatuses = node.services.map((service) => service.status);
  const failed = node.services.some((s) => s.status === "fault");
  if (stages.some((s) => s === "failed" || s === "waiting_for_user")) return "fault";
  if (stages.length && stages.every((s) => s === "recovering" || s === "validating")) {
    return "recovering";
  }
  if (failed || node.incidents.some((i) => i.panel_status !== "unknown")) return "fault";
  if (serviceStatuses.length && serviceStatuses.every((s) => s === "scheduled_offline")) {
    return "scheduled_offline";
  }
  if (serviceStatuses.some((s) => s === "starting")) return "starting";
  if (stages.length || node.services.some((s) => s.status !== "healthy")) return "unknown";
  return "healthy";
}

// The reporting service is known; its status alone does not establish root cause.
export function eventLink(node, item) {
  const affected = Array.isArray(item?.affected_services) ? item.affected_services : [];
  if (!item?.service || !affected.some((id) => id !== item.service)) return "";
  if (node.services.some((s) => s.service_id === item.service) || node.host === item.node && node.host) {
    return "首报";
  }
  return node.services.some((s) => affected.includes(s.service_id)) ? "关联" : "";
}

// active is ordered by the dashboard's incident priority. A shared incident may
// affect several hosts; preserve this relationship without creating new events.
export function nodeInventory(services, active) {
  const hosts = new Map();
  const byService = new Map();
  const reportedHosts = new Map(active.filter((i) => i.service && i.node).map((i) => [i.service, i.node]));
  function getHost(host, fallback) {
    const id = host ? `host:${host}` : `unknown:${fallback}`;
    if (!hosts.has(id)) {
      hosts.set(id, {id, host, name: host || fallback, services: [], incidents: []});
    }
    return hosts.get(id);
  }
  for (const service of services) {
    const id = service.service_id;
    const node = getHost(service.config?.host || reportedHosts.get(id), id);
    node.services.push(service);
    byService.set(id, node);
  }
  for (const item of active) {
    const affected = Array.isArray(item.affected_services) ? item.affected_services : [];
    const targets = new Set(affected.map((id) => byService.get(id)).filter(Boolean));
    const primary = byService.get(item.service);
    if (primary) targets.add(primary);
    else if (item.node || !targets.size) targets.add(getHost(item.node, item.service || item.incident_id));
    for (const target of targets) target.incidents.push(item);
  }
  const nodes = [...hosts.values()];
  for (const node of nodes) {
    const roles = [...new Set(node.services.map(roleOf))];
    node.role = !node.host ? "未定位" : roles.length > 1 ? "多角色" : roles[0] || "未声明角色";
    node.status = nodeStatus(node);
    node.search = [node.name, node.role, ...roles, ...node.services.map((s) => s.service_id),
      ...node.incidents.map((i) => i.incident_id)].join(" ").toLowerCase();
  }
  return nodes;
}
