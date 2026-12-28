import assert from "node:assert/strict";
import test from "node:test";
import { createDraftStore, projectDraftKey } from "../app/web/js/features/chat/draft-store.js";
import { createNewTaskController } from "../app/web/js/features/chat/new-task-controller.js";

const globalPath = "/api/v1/draft";
const profile = { model_id: "model", reasoning_effort: "high", permission_profile: "balanced" };
const empty = revision => ({ revision, text: "", attachments: [], submissions: [],
  run_admission_uncertain: false, new_task: null, submission: null });
const id = "a".repeat(32);
const key = projectDraftKey("alpha");
const projectPath = "/api/v1/projects/alpha/draft";
const text = "检查目录结构";

async function fixture(t, { initial = {}, peer = {}, lost = false, race, project, lostRetry = false } = {}) {
  const docs = new Map([[globalPath, { ...empty(4), ...initial }]]);
  const writes = [], errors = [], creates = [], reviews = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    const saved = docs.get(path) ?? empty(0);
    if (options.method === "GET") return Response.json({ ok: true, data: saved });
    const body = JSON.parse(options.body);
    if (path === globalPath) {
      writes.push(body);
      if (lost && writes.length === 1) throw new TypeError("lost acknowledgement");
      if (race && writes.length === 2) {
        docs.set(path, { ...empty(8), ...race });
      }
    }
    if (body.revision !== (docs.get(path) ?? saved).revision)
      return Response.json({ ok: false, error: { code: "draft_conflict" } }, { status: 409 });
    const next = { ...body, revision: body.revision + 1 };
    docs.set(path, next);
    if (lostRetry && path === globalPath && writes.length === 2)
      throw new TypeError("retry acknowledged too late");
    return Response.json({ ok: true, data: next });
  });
  const original = globalThis.window;
  globalThis.window = { setTimeout, clearTimeout, addEventListener() {} };
  t.after(() => { globalThis.window = original; });
  const store = createDraftStore({ onRestore() {}, onSaved() {}, onError(e) { errors.push(e.code); } });
  await store.ensureLoaded("");
  store.select(key);
  await store.ensureLoaded(key);
  store.capture(key, text);
  assert.equal(await store.flush(key), true);
  // Another page can create a task in an unrelated project and finish
  // moving it to its own session while this page keeps the original revision.
  docs.set(globalPath, { ...empty(7), ...peer });
  if (project) docs.set(projectPath, project);
  const migrated = Promise.withResolvers();
  const ctl = createNewTaskController({ draftStore: store, newId: () => id,
    async createSession(input) { creates.push(input); return { id: input.client_session_id }; },
    onPersisted(item) { store.clearIfMatches("", item.text); store.select(""); },
    onMigrated: migrated.resolve, onReview(error) { reviews.push(error); migrated.resolve(); }, onChange() {} });
  const sent = await ctl.submit({ projectId: "alpha", text, profile });
  if (sent) await migrated.promise;
  return { sent, docs, store, writes, creates, errors, reviews, ctl };
}

for (const lostRetry of [false, true]) {
  test("claim empty global draft once after another project finished" +
    (lostRetry ? " despite losing the retry acknowledgement" : ""), async t => {
    const { sent, writes, errors, creates, docs, reviews } = await fixture(t, { lostRetry });
    assert.equal(sent, true);
    assert.deepEqual(errors, []);
    assert.deepEqual(reviews, []);
    assert.deepEqual(writes.map(w => w.revision), [4, 7, 8, 9]);
    assert.deepEqual(writes[1], { ...writes[0], revision: 7 });
    assert.deepEqual(creates.map(x => x.client_session_id), [id]);
    assert.equal(docs.get(globalPath).new_task, null);
    assert.equal(docs.get(projectPath).text, "");
    const saved = docs.get("/api/v1/projects/alpha/sessions/" + id + "/draft");
    assert.deepEqual(saved.submissions.map(s => [s.id, s.text]), [[id, text]]);
  });
}

for (const [label, options] of Object.entries({
  "peer text": { peer: { text: "unfinished" } },
  "peer attachments": { peer: { attachments: ["b".repeat(32)] } },
  "peer profile": { peer: { composer_profile: profile } },
  "peer task": { peer: { new_task: { ...profile, project_id: "other", session_id: "b".repeat(32),
    title: "other", agent_id: "mdo.default", phase: "creating" } } },
  "pending submission": { peer: { submissions: [{ id, text, attachments: [], interrupt: false, state: "prepared" }] } },
  "uncertain run": { peer: { run_admission_uncertain: true } },
  "incomplete confirmation": { peer: { run_admission_uncertain: undefined } },
  "project text already consumed": { project: empty(2) },
  "new project revision with identical text": { project: { ...empty(2), text } },
  "lost acknowledgement": { lost: true },
  "previously occupied journal": { initial: { text: "legacy" } },
  "second conflict": { race: { text: "later edit" } },
  "second conflict even if still empty": { race: {} },
})) {
  test("do not reclaim a global draft on " + label, async t => {
    const { sent, writes, errors, creates, docs, store, ctl } = await fixture(t, options);
    assert.equal(sent, false);
    assert.deepEqual(errors, ["draft_conflict"]);
    assert.equal(store.hasConflict(""), true);
    assert.equal(await ctl.review(profile), false);
    assert.equal(creates.length, 0);
    assert.equal(writes.length, options.race ? 2 : 1);
    assert.equal(store.submissions("")[0].text, text);
    if (options.project) assert.deepEqual(docs.get(projectPath), options.project);
    else assert.equal(docs.get(projectPath).text, text);
    assert.deepEqual(docs.get(globalPath), options.race ? { ...empty(8), ...options.race }
      : { ...empty(7), ...options.peer });
  });
}
