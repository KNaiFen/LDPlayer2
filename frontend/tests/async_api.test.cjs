const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

function mockGlobal(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, name, previous);
    else delete globalThis[name];
  });
}

test("poll deadline aborts fetch and response body and releases timers", { timeout: 3000 }, async (t) => {
  const moduleUnderTest = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: () => null });
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    const handle = Symbol();
    timers.set(handle, { callback, delay });
    return handle;
  });
  t.mock.method(globalThis, "clearTimeout", (handle) => timers.delete(handle));
  const fetch = t.mock.method(globalThis, "fetch");
  const untilAbort = (signal) => new Promise((_, reject) => {
    assert(signal instanceof AbortSignal);
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  });
  const expire = (delay) => {
    assert.strictEqual(timers.size, 1);
    const timer = [...timers.values()][0];
    assert.strictEqual(timer.delay, delay);
    timer.callback();
  };

  fetch.mock.mockImplementation((_, { signal }) => untilAbort(signal));
  const read = moduleUnderTest.fetchDashboard();
  expire(15000);
  await assert.rejects(read, { name: "TimeoutError" });
  assert.strictEqual(timers.size, 0);

  fetch.mock.mockImplementation(async (_, { signal }) => ({
    ok: true,
    blob: () => untilAbort(signal),
  }));
  const frame = moduleUnderTest.fetchLivePreviewFrameObjectUrl("session");
  await new Promise(setImmediate);
  expire(8000);
  await assert.rejects(frame, { name: "TimeoutError" });
  assert.strictEqual(timers.size, 0);

  fetch.mock.mockImplementation((_, { signal }) => untilAbort(signal));
  const controller = new AbortController();
  const ping = moduleUnderTest.pingViewer(controller.signal);
  controller.abort();
  await assert.rejects(ping, { name: "AbortError" });
  assert.strictEqual(timers.size, 0);

  fetch.mock.mockImplementation(async () => ({ ok: true, json: async () => ({ nodes: [] }) }));
  assert.deepStrictEqual(await moduleUnderTest.fetchNodes(), { nodes: [] });
  await moduleUnderTest.setNodeWindows({ index: 1 }, null);
  assert.strictEqual(timers.size, 0);
});

test("stale 401 does not clear a newer auth token", { timeout: 3000 }, async (t) => {
  const moduleUnderTest = loadTsModule("api.ts");
  const values = new Map();
  mockGlobal(t, "localStorage", {
    getItem: (key) => values.has(key) ? values.get(key) : null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key),
  });
  const dispatched = [];
  mockGlobal(t, "CustomEvent", class CustomEvent {
    constructor(type) { this.type = type; }
  });
  mockGlobal(t, "window", { dispatchEvent: (event) => dispatched.push(event.type) });
  let resolveFetch;
  t.mock.method(globalThis, "fetch", () => new Promise((resolve) => { resolveFetch = resolve; }));

  localStorage.setItem(moduleUnderTest.AUTH_KEY, "old-token");
  localStorage.setItem(moduleUnderTest.LEGACY_AUTH_KEY, "old-token");
  const pending = moduleUnderTest.fetchDashboard();
  localStorage.setItem(moduleUnderTest.AUTH_KEY, "new-token");
  localStorage.setItem(moduleUnderTest.LEGACY_AUTH_KEY, "new-token");
  resolveFetch({ status: 401, ok: false, text: async () => "expired" });
  await assert.rejects(pending);

  assert.strictEqual(localStorage.getItem(moduleUnderTest.AUTH_KEY), "new-token");
  assert.strictEqual(localStorage.getItem(moduleUnderTest.LEGACY_AUTH_KEY), "new-token");
  assert.deepStrictEqual(dispatched, []);
});

test("settings save rebases edits made while request is in flight", () => {
  const moduleUnderTest = loadTsModule("features/settings/logic.ts");
  const { rebaseSettingsDraftAfterSave } = moduleUnderTest;
  const { draftRowKey, keepDraftRowKey } = loadTsModule("features/settings/draftRowKey.ts");
  assert.strictEqual(typeof rebaseSettingsDraftAfterSave, "function");
  const submitted = {
    console: { poll_interval_seconds: 5, auth_password: "submitted-password" },
    notifications: { email: { password: "submitted-smtp-password" } },
    cores: [
      { id: "default", name: "Original", token: "submitted-token" },
      { id: "other", name: "Other", token: "other-submitted-token" },
    ],
    nodes: [{ id: 1, name: "One" }],
  };
  const current = JSON.parse(JSON.stringify(submitted));
  current.console.poll_interval_seconds = 9;
  current.cores[0].name = "Edited while saving";
  const defaultKey = draftRowKey(current.cores[0]);
  const otherKey = draftRowKey(current.cores[1]);
  const renamed = keepDraftRowKey(current.cores[0], { ...current.cores[0], id: "renamed" });
  assert.strictEqual(draftRowKey(renamed), defaultKey);
  const saved = JSON.parse(JSON.stringify(submitted));
  saved.console.auth_password = "";
  saved.notifications.email.password = "";
  saved.cores.forEach((core) => { core.token = ""; });

  const rebased = rebaseSettingsDraftAfterSave(saved, submitted, current);
  assert.strictEqual(rebased.console.poll_interval_seconds, 9);
  assert.strictEqual(rebased.cores[0].name, "Edited while saving");
  assert.strictEqual(rebased.console.auth_password, "");
  assert.strictEqual(rebased.notifications.email.password, "");
  assert.strictEqual(rebased.cores[0].token, "");
  assert.strictEqual(draftRowKey(rebased.cores[0]), defaultKey);

  const reorderedSaved = JSON.parse(JSON.stringify(saved));
  reorderedSaved.cores.reverse();
  const reordered = rebaseSettingsDraftAfterSave(reorderedSaved, submitted, current);
  const reorderedById = new Map(reordered.cores.map((core) => [core.id, core]));
  assert.strictEqual(reorderedById.get("default").name, "Edited while saving");
  assert.strictEqual(reorderedById.get("default").token, "");
  assert.strictEqual(reorderedById.get("other").name, "Other");
  assert.strictEqual(reorderedById.get("other").token, "");
  assert.strictEqual(draftRowKey(reorderedById.get("default")), defaultKey);
  assert.strictEqual(draftRowKey(reorderedById.get("other")), otherKey);
});
