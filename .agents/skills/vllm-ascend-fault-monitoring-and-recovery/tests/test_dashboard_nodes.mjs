// Run from the skill directory with node --test tests/test_dashboard_nodes.mjs.
import test from "node:test";
import assert from "node:assert/strict";
import { eventLink, nodeInventory, roleOf } from "../dashboard/web/nodes.js";

function service(service_id, host, status = "healthy") {
  return { service_id, config: { host, role: service_id.split("-")[0] }, status };
}

test("18 hosts in one model, with independent fault, diagnosis and recovery", () => {
  const services = Array.from({ length: 18 }, (_, index) =>
    service(index === 0 ? "router" : index <= 5 ? `prefill-${index}` : `decode-${index}`, `node-${index}`));
  const incidents = [
    { service: "router", status: "waiting_for_user" },
    { service: "prefill-3", status: "processing" },
    { service: "decode-11", status: "recovering" },
  ];
  const nodes = nodeInventory(services, incidents);
  assert.equal(nodes.length, 18);
  assert.deepEqual(nodes.filter(n => n.status !== "healthy").map(n => n.status), ["fault", "fault", "recovering"]);
  assert.equal(nodes.filter(n => n.role === "decode").length, 12);
  assert.ok(nodes[3].search.includes("prefill-3"));
});

test("one physical host retains its components and all active incidents in priority order", () => {
  const services = [service("router", "n1"), service("decode", "n1")];
  const incidents = [
    { service: "router", status: "failed", affected_services: ["router", "decode"] },
    { service: "decode", status: "recovering" },
  ];
  const [node] = nodeInventory(services, incidents);
  assert.equal(node.role, "多角色");
  assert.equal(node.status, "fault");
  assert.deepEqual(node.services, services);
  assert.deepEqual(node.incidents, incidents);
});

test("a single incident can affect multiple hosts without duplicating itself on one host", () => {
  const incident = {service: "router", affected_services: ["router", "decode"], status: "processing"};
  const nodes = nodeInventory([service("router", "a"), service("decode", "b")], [incident]);
  assert.equal(nodes.length, 2);
  for (const node of nodes) assert.deepEqual(node.incidents, [incident]);
  assert.equal(eventLink(nodes[0], incident), "首报");
  assert.equal(eventLink(nodes[1], incident), "关联");
});

test("preserve stale, probe-only and not-yet-identified nodes", () => {
  const nodes = nodeInventory([service("a", "n1", "attention"), service("b"), service("c")], [
    {service: "d", node: "n2", panel_status: "unknown", status: "detected"},
  ]);
  assert.equal(nodes.filter(n => !n.host).length, 2);
  assert.deepEqual(nodes.filter(n => n.host).map(n => n.status), ["unknown", "unknown"]);
});

test("keep each of 1000 hosts accessible when roles are collapsed", () => {
  const services = Array.from({length: 1000}, (_, n) => service(`decode-${n}`, `host-${n}`));
  const nodes = nodeInventory(services, []);
  assert.equal(nodes.length, 1000);
  assert.equal(nodes.at(-1).name, "host-999");
});

test("derive service identity groups from explicit roles or instance names", () => {
  assert.equal(roleOf(service("router-0", "node-a")), "router");
  assert.equal(roleOf(service("prefill-1", "node-b")), "prefill");
  assert.equal(
    roleOf({service_id: "kv-master-0", config: {host: "node-c", role: "kv-master"}}),
    "kv-master",
  );
  assert.equal(roleOf({service_id: "model-worker", config: {host: "node-c"}}), "未声明角色");
});
