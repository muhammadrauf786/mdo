import assert from "node:assert/strict";

// Exercise the actual transport selection and connector, with network peers
// replaced at their public boundaries. No DOM or implementation-text assertions.
const saved = new Map(), calls = [], events = new Map();
globalThis.sessionStorage = { getItem: key => saved.get(key) || null,
  setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) };
globalThis.window = { addEventListener(type, callback) {
  if (!events.has(type)) events.set(type, []); events.get(type).push(callback);
} };
let reloads = 0;
globalThis.location = { hash: "#/projects/local/sessions/local", reload() { reloads++; } };
globalThis.history = { state: { mdoWorkspace: "old workspace" }, replaceState(state, _, hash) { this.state = state; location.hash = hash; } };
const device = "d".repeat(32), selected = { id: device, owner: "2", name: "目标电脑", mode: "control" };
const token = "a".repeat(32) + "-0", job = "c".repeat(32);
let owner = 2, runtime = "e".repeat(32), sockets = [];
globalThis.fetch = async (path, options = {}) => {
  calls.push({ path, method: options.method || "GET" });
  let data = { local: true };
  if (path === "/api/v1/account") data = { state: "signed_in", profile: { id: owner }, origin: "https://ai.xywhsoft.com" };
  if (path === "/api/v1/connector/devices") data = { job: { id: job } };
  if (path === "/api/v1/connector/state") data = { job: { id: job, state: "done" } };
  if (path === "/api/v1/connector/ticket") data = { ticket: "a".repeat(64), path: "/api/v1/devices/connect",
    protocol: "xadmin.device-relay.v1", payload_limit: 262123 };
  return Response.json({ ok: true, data }, { headers: { "X-Mdo-Write-Token": token } });
};
globalThis.WebSocket = class {
  readyState = 1; sent = [];
  constructor(url, protocols) {
    this.url = url; this.protocols = protocols; sockets.push(this);
    if (url.includes("/devices/connect")) queueMicrotask(() => {
      this.receive({ type: "ready", version: 1, device_id: device, mode: "control", peer_id: "f".repeat(32), payload_limit: 262123 });
      this.receive({ type: "hello", version: 1, runtime_id: runtime, mode: "control", upload_limit: 8388608,
        chunk_limit: 65536, window_bytes: 65536, live: true, live_limit: 2097152 });
    });
  }
  send(value) { this.sent.push(typeof value === "string" ? JSON.parse(value) : value); }
  close() { this.readyState = 3; }
  receive(value) { this.onmessage?.({ data: JSON.stringify(value) }); }
};
const module = () => import(`../app/web/js/api/target.js?context=${Math.random()}`);
const local = await module();
assert.equal((await (await local.targetFetch("/api/v1/settings")).json()).data.local, true);
const localLive = local.targetLiveSocket("ws://127.0.0.1/api/v1/live", ["mdo.live.v1"]);
assert.equal(localLive.url, "ws://127.0.0.1/api/v1/live");
local.setTargetSwitchGuard(async () => false);
await assert.rejects(local.requestTargetSwitch(selected), error => error.code === "target_switch_busy");
assert.equal(reloads, 0); assert.equal(saved.has("mdo.target.v1"), false);
local.setTargetSwitchGuard(async () => true);
await local.requestTargetSwitch(selected);
assert.equal(reloads, 1); assert.equal(history.state.mdoWorkspace, null);
assert.equal(JSON.parse(saved.get("mdo.target.routes.v1")).local, "#/projects/local/sessions/local");
await assert.rejects(local.targetFetch("/api/v1/settings"), error => error.code === "target_changing");
assert.throws(() => local.targetLiveSocket("ws://127.0.0.1/api/v1/live", []), error => error.code === "target_changing");

const remote = await module();
const beforeOffline = calls.length;
await assert.rejects(remote.targetFetch("/api/v1/settings"), error => error.code === "remote_offline");
await assert.rejects(remote.targetFetch("/api/v1/update/install", { method: "post" }), error => error.code === "remote_offline");
await assert.rejects(remote.targetFetch("/api/v1/update/exit", { method: "post" }), error => error.code === "remote_native_unavailable");
assert.equal(calls.length, beforeOffline, "a remote failure must never invoke a local business route");
owner = 3;
await remote.initializeTarget();
assert.equal(remote.targetState().error.code, "connector_account_changed");
assert.equal(calls.at(-1).path, "/api/v1/account");
assert.equal(sockets.length, 1, "an account mismatch must not obtain or consume a target ticket");
owner = 2;
await remote.initializeTarget();
assert.equal(remote.targetState().connected, true);
remote.setTargetSwitchGuard(async () => false);
await assert.rejects(remote.prepareTargetRestart(), error => error.code === "target_switch_busy");
remote.setTargetSwitchGuard(async () => true);
await remote.prepareTargetRestart();
const socket = sockets.at(-1), localCalls = calls.length;
const read = remote.targetFetch("/api/v1/settings");
const request = socket.sent.at(-1);
socket.receive({ type: "response", id: request.id, status: 204, headers: [] });
socket.receive({ type: "end", id: request.id, bytes: 0 });
assert.equal((await read).status, 204);
assert.equal(calls.length, localCalls, "target business operations use the relay, not controller HTTP");
// An ambiguous policy close cannot discard the workspace, replay a write,
// or bypass the ticket flow. Exercise the real reconnect timer.
const write = remote.targetFetch("/api/v1/projects", { method: "POST" });
const unconfirmed = assert.rejects(write, error => error.code === "remote_result_unconfirmed");
socket.onclose({ code: 1008 });
await unconfirmed;
assert.equal(remote.targetState().error.code, "remote_policy_closed");
const waitUntil = async predicate => {
  for (let i = 0; i < 100 && !predicate(); ++i) await new Promise(resolve => setTimeout(resolve, 25));
  assert(predicate(), "expected automatic remote recovery");
};
await waitUntil(() => remote.targetState().connected);
assert.equal(calls.slice(localCalls).filter(c => c.path === "/api/v1/connector/ticket").length, 1);
assert.notEqual(sockets.at(-1), socket);
assert.equal(sockets.at(-1).sent.length, 0);
assert.equal(remote.targetState().uncertain.length, 1);
sockets.at(-1).onclose({ code: 1006 });
const beforeDisconnected = calls.length;
await assert.rejects(remote.targetFetch("/api/v1/projects", { method: "POST" }), error => error.code === "remote_offline");
assert.equal(calls.length, beforeDisconnected);
assert.deepEqual(remote.targetState().selected, selected);
runtime = "b".repeat(32);
await remote.initializeTarget();
assert.equal(remote.targetState().runtimeChanged, true);
await assert.rejects(remote.targetFetch("/api/v1/settings", { method: "PUT" }), error => error.code === "remote_runtime_changed");
remote.revokeTarget(device,"3");assert.equal(remote.targetState().connected,true,"another account cannot invalidate the selected target");
remote.revokeTarget("0".repeat(32),"2");assert.equal(remote.targetState().connected,true,"another device cannot invalidate the selected target");
remote.revokeTarget(device,"2");
assert.equal(remote.targetState().connected,false);assert.equal(remote.targetState().permissionRevoked,true);assert.deepEqual(remote.targetState().selected,selected);
const beforeRevoked=calls.length;await remote.initializeTarget();
await assert.rejects(remote.targetFetch("/api/v1/projects"),error=>error.code==="remote_offline");
assert.equal(calls.length,beforeRevoked,"revoked workspaces keep context without reconnecting or falling back locally");
const normalFetch=globalThis.fetch;let deliverTicket;
let expired = true, rejection = "", issued = 0;
globalThis.fetch = async (path, options) => {
  if (expired && path === "/api/v1/account")
    return Response.json({ ok:true, data:{ state:"expired", profile:{ id:2 } } });
  if (rejection && path === "/api/v1/connector/state")
    return Response.json({ ok:true, data:{ job:{ id:job, state:"failed", status:403, error:rejection } } });
  if (path === "/api/v1/connector/ticket") ++issued;
  return normalFetch(path, options);
};
const recovering = await module();
await recovering.initializeTarget();
assert.equal(recovering.targetState().error.code, "connector_login_required");
assert.equal(issued, 0);
expired = false;
await waitUntil(() => recovering.targetState().connected);
assert.equal(issued, 1);
rejection = "remote_service_unavailable";
sockets.at(-1).onclose({ code:1008 });
await waitUntil(() => recovering.targetState().error?.code === rejection);
assert(!recovering.targetState().permissionRevoked);
rejection = "remote_revoked";
await waitUntil(() => recovering.targetState().permissionRevoked);
await recovering.initializeTarget();
assert.equal(issued, 1, "confirmed revocation stops admission");
globalThis.fetch = normalFetch;
globalThis.fetch=(path,options)=>path==="/api/v1/connector/ticket"?new Promise(resolve=>deliverTicket=resolve):normalFetch(path,options);
const late=await module(),connecting=late.initializeTarget();
for(let i=0;i<100&&!deliverTicket;i++)await new Promise(r=>setImmediate(r));
assert(deliverTicket);const beforeLate=sockets.length;late.revokeTarget(device,"2");
deliverTicket(Response.json({ok:true,data:{ticket:"a".repeat(64),path:"/api/v1/devices/connect",protocol:"xadmin.device-relay.v1",payload_limit:262123}}));
await connecting;assert.equal(sockets.length,beforeLate,"a late admitted ticket must not reconnect a revoked workspace");
assert.equal(late.targetState().connected,false);assert.equal(late.targetState().permissionRevoked,true);globalThis.fetch=normalFetch;
// An acknowledged restart uses the same selected device, even when a relay
// connection drops first. A changed runtime alone must not clear the write fence.
const { TestElement, testDocument } = await import("./helpers/extension-dom.mjs");
const { createUpdatePanel } = await import("../app/web/js/features/update/update-panel.js");
const target = await import("../app/web/js/api/target.js");
await target.initializeTarget();
const doc = Object.assign(new EventTarget(),testDocument());
globalThis.document = doc;
const root = new TestElement("section");
for (const key of ["status","notes"]) {
  const node = new TestElement("p"); node.setAttribute("data-update-"+key,""); root.append(node);
}
doc.body.append(root);
const verified = "a".repeat(64), installs = [];
let state = { enabled:true, remote_install:true, ready:true, available:true,
  sha256:verified, local_sha256:"0".repeat(64), status:"ready", platform:"windows-x86_64" };
const panel = createUpdatePanel({ root, transport:{
  get:async () => ({data:state}),
  post:async (path,body) => {
    installs.push({path,body});
    state = {...state,busy:true,status:"installing"};
  }
} });
const flush = () => new Promise(resolve=>setImmediate(resolve));
try {
  await flush(); panel.open();
  const install = doc.body.querySelector("dialog").querySelector("[data-update-action=install]");
  window.confirm = () => false;
  install.click(); await flush(); assert.equal(installs.length,0);
  window.confirm = message => message.includes(selected.name);
  install.click(); await flush();
  assert.deepEqual(installs,[{path:"/update/install",body:{sha256:verified}}]);
  const before = reloads;
  sockets.at(-1).onclose({code:1006});
  await target.initializeTarget(); await flush();
  assert.equal(reloads,before);
  sockets.at(-1).onclose({code:1006}); runtime = "9".repeat(32);
  state = {...state,busy:false,ready:false,local_sha256:verified,status:"current"};
  await target.initializeTarget(); await flush();
  assert.equal(reloads,before+1,"verified new runtime must reload the selected workspace");
  assert.deepEqual(JSON.parse(saved.get("mdo.target.v1")),selected);
  assert.equal(installs.length,1,"reconnection must not replay the installation");
} finally { panel.destroy(); }
for (const callback of events.get("pagehide") || []) callback();
console.log("PASS target selection, account binding, route isolation, switch fence, native-only actions, no local fallback and changed runtime guard");
