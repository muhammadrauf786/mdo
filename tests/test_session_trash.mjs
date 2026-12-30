import assert from "node:assert/strict";
import test from "node:test";
import { loadSession, sessionDetailStore, sessionsStore, trashSession } from "../app/web/js/state/sessions.js";

const active = { project_id: "default", id: "old", title: "Old", status: "active", revision: 2 };
const trashed = { ...active, status: "trash", revision: 3 };
const neighbour = { ...active, id: "keep" };
const reply = data => Response.json({ ok: true, data });

test("trash acknowledgement disables an open session and supersedes its delayed active read", async () => {
  const previous = globalThis.fetch;
  let resolveRead, signal;
  sessionDetailStore.setData(active);
  globalThis.fetch = async (path, options) => {
    if (options.method === "DELETE") {
      assert.equal(options.headers.get("If-Match"), '"mdo-session-old-2"');
      return reply(trashed);
    }
    if (path.endsWith("/old")) {
      signal = options.signal;
      return new Promise(resolve => { resolveRead = () => resolve(reply(active)); });
    }
    return reply({ items: [trashed, neighbour] });
  };
  try {
    const pending = loadSession("default", "old");
    for (let i = 0; !resolveRead && i < 30; ++i) await Promise.resolve();
    assert.equal(typeof resolveRead, "function");
    await trashSession(active);
    assert.equal(sessionDetailStore.get().data.status, "trash");
    assert.equal(signal.aborted, true);
    resolveRead(); await pending;
    assert.equal(sessionDetailStore.get().data.status, "trash");
    assert.equal(sessionDetailStore.get().data.revision, 3);
  } finally { sessionDetailStore.reset(); sessionsStore.reset(); globalThis.fetch = previous; }
});

test("changing selection before trash acknowledgement preserves the newer conversation", async () => {
  const previous = globalThis.fetch;
  let resolveDelete;
  sessionDetailStore.setData(active);
  globalThis.fetch = async (_path, options) => options.method === "DELETE"
    ? new Promise(resolve => { resolveDelete = () => resolve(reply(trashed)); })
    : reply({ items: [trashed, neighbour] });
  try {
    const pending = trashSession(active);
    for (let i = 0; !resolveDelete && i < 30; ++i) await Promise.resolve();
    assert.equal(typeof resolveDelete, "function");
    sessionDetailStore.setData(neighbour);
    resolveDelete(); await pending;
    assert.equal(sessionDetailStore.get().data, neighbour);
  } finally { sessionDetailStore.reset(); sessionsStore.reset(); globalThis.fetch = previous; }
});

test("a refused trash request preserves the selected active session", async () => {
  const previous = globalThis.fetch;
  sessionDetailStore.setData(active);
  globalThis.fetch = async () => Response.json({ ok: false,
    error: { code: "revision_conflict", message: "changed" } }, { status: 412 });
  try {
    await assert.rejects(trashSession(active), error => error.status === 412);
    assert.equal(sessionDetailStore.get().data, active);
  } finally { sessionDetailStore.reset(); globalThis.fetch = previous; }
});

const confirmed = { ...active, created_at: 12345 };
const conflict = (status, code) => Response.json({ ok: false, error: { code, message: code } }, { status });

test("a transient runtime claim or old sidebar revision refreshes the same session before trash", async t => {
  for (const [status, code] of [[409, "session_runtime_busy"], [412, "revision_conflict"]]) {
    const calls = [];
    const mock = t.mock.method(globalThis, "fetch", async (path, options) => {
      assert.ok(path.endsWith("/default/sessions/old"));
      calls.push([options.method, options.headers.get("If-Match")]);
      if (calls.length === 1) return conflict(status, code);
      if (options.method === "GET") return reply({ ...confirmed, revision: 7, access_epoch: 1 });
      return reply({ ...confirmed, status: "trash", revision: 8 });
    });
    const result = await trashSession(confirmed, { refresh: false });
    assert.equal(result.status, "trash");
    assert.deepEqual(calls, [["DELETE", '"mdo-session-old-2"'], ["GET", null], ["DELETE", '"mdo-session-old-7"']]);
    mock.mock.restore();
  }
});

test("another session or a restored session cannot inherit the old trash intent", async t => {
  for (const change of [{ created_at: 23456 }, { access_epoch: 4 }, { status: "archived" }]) {
    let writes = 0;
    const mock = t.mock.method(globalThis, "fetch", async (_, options) => {
      if (options.method === "GET") return reply({ ...confirmed, revision: 5, ...change });
      ++writes;
      return conflict(412, "revision_conflict");
    });
    await assert.rejects(trashSession(confirmed, { refresh: false }));
    assert.equal(writes, 1);
    mock.mock.restore();
  }
});

test("a lost trash acknowledgement only reads back and never resends DELETE", async t => {
  for (const status of ["active", "trash"]) {
    const calls = [];
    const mock = t.mock.method(globalThis, "fetch", async (_, options) => {
      calls.push(options.method);
      if (options.method === "DELETE") throw new TypeError("response lost");
      return reply({ ...confirmed, revision: 3, status });
    });
    const pending = trashSession(confirmed, { refresh: false });
    if (status === "trash") assert.equal((await pending).status, "trash");
    else await assert.rejects(pending, { code: "network_error" });
    assert.deepEqual(calls, ["DELETE", "GET"]);
    mock.mock.restore();
  }
});

test("trash does not retry against a newly running task", async t => {
  const mock = t.mock.method(globalThis, "fetch", async () => conflict(409, "session_busy"));
  await assert.rejects(trashSession(confirmed), { code: "session_busy" });
  assert.equal(mock.mock.callCount(), 1);
});
