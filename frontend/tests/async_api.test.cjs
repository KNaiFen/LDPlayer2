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
  await moduleUnderTest.fetchDashboard(undefined, false);
  assert.match(fetch.mock.calls.at(-1).arguments[0], /include_nodes=false/);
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

test("live queue completes late-start compensation before starting another mount", { timeout: 3000 }, async () => {
  const { startQueuedLiveSession, queueLiveSessionOperation } = loadTsModule("features/nodes/livePreviewLogic.ts");
  const steps = [];
  let cancelled = false;
  let startReply;
  let stopReply;
  const oldMount = startQueuedLiveSession({
    start: () => {
      steps.push("old POST");
      return new Promise((resolve) => { startReply = resolve; });
    },
    cancelled: () => cancelled,
    stop: (id) => {
      steps.push(`compensate ${id}`);
      return new Promise((resolve) => { stopReply = resolve; });
    },
    onStarted: () => assert.fail("cancelled mount must not activate"),
  });
  await new Promise(setImmediate);
  cancelled = true;
  const newMount = startQueuedLiveSession({
    start: async () => { steps.push("new POST"); return { session_id: "new" }; },
    cancelled: () => false,
    stop: () => assert.fail("active mount must not be compensated"),
    onStarted: ({ session_id }) => steps.push(`attach ${session_id}`),
  });
  startReply({ session_id: "old" });
  await new Promise(setImmediate);
  assert.deepEqual(steps, ["old POST", "compensate old"]);
  stopReply();
  await Promise.all([oldMount, newMount]);
  const downgrade = startQueuedLiveSession({
    start: async () => { steps.push("jpeg POST"); return { session_id: "jpeg" }; },
    previousSessionId: "new",
    cancelled: () => false,
    stop: async (id) => { steps.push(`downgrade DELETE ${id}`); },
    onStarted: ({ session_id }) => steps.push(`attach ${session_id}`),
  });
  const queuedStop = queueLiveSessionOperation(async () => { steps.push("explicit DELETE"); });
  await Promise.all([downgrade, queuedStop]);
  assert.deepEqual(steps, [
    "old POST", "compensate old", "new POST", "attach new", "downgrade DELETE new", "jpeg POST", "attach jpeg", "explicit DELETE",
  ]);
});

test("live POST and DELETE deadlines abort requests without blocking later queue entries", { timeout: 3000 }, async (t) => {
  const { startLivePreview, stopLivePreview } = loadTsModule("api.ts");
  const { startQueuedLiveSession, queueLiveSessionOperation } = loadTsModule("features/nodes/livePreviewLogic.ts");
  mockGlobal(t, "localStorage", { getItem: () => null });
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    const handle = Symbol();
    timers.set(handle, { callback, delay });
    return handle;
  });
  t.mock.method(globalThis, "clearTimeout", (handle) => timers.delete(handle));
  const methods = [];
  t.mock.method(globalThis, "fetch", async (_, { method, signal }) => {
    methods.push(method);
    if (methods.length <= 2) {
      return new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
    }
    return { ok: true, json: async () => ({ session_id: "recovered" }) };
  });
  async function expireAt(delay, failure) {
    const assertion = assert.rejects(failure, { name: "TimeoutError" });
    await new Promise(setImmediate);
    assert.equal(timers.size, 1);
    const timer = [...timers.values()][0];
    assert.equal(timer.delay, delay);
    timer.callback();
    await assertion;
  }
  const target = { core_id: "test", node_id: 2, index: 2 };
  const first = queueLiveSessionOperation(async () => { await startLivePreview(target); });
  const second = queueLiveSessionOperation(async () => { await stopLivePreview("previous"); });
  let activeId;
  const recovered = startQueuedLiveSession({
    start: () => startLivePreview(target),
    stop: () => assert.fail("active mount must not be compensated"),
    cancelled: () => false,
    onStarted: ({ session_id }) => { activeId = session_id; },
  });
  await expireAt(15000, first);
  await expireAt(8000, second);
  await recovered;
  assert.deepEqual(methods, ["POST", "DELETE", "POST"]);
  assert.equal(activeId, "recovered");
  assert.equal(timers.size, 0);
});

test("node events sends the cursor and keeps before compatible with legacy backends", async (t) => {
  const { fetchNodeEvents } = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: () => null });
  const paths = [];
  t.mock.method(globalThis, "fetch", async (path) => {
    paths.push(new URL(path, "http://local.test"));
    return { ok: true, json: async () => ({ next_cursor: "next", events: [] }) };
  });
  const node = { core_id: "east", node_id: 7, index: 7 };
  assert.equal((await fetchNodeEvents(node, { cursor: "page+&=" })).next_cursor, "next");
  await fetchNodeEvents(node, { before: "2026-09-07T00:00:00Z" });
  assert.equal(paths[0].pathname, "/cores/east/nodes/7/events");
  assert.equal(paths[0].searchParams.get("cursor"), "page+&=");
  assert.equal(paths[0].searchParams.get("before"), null);
  assert.equal(paths[1].searchParams.get("before"), "2026-09-07T00:00:00Z");
  assert.equal(paths[1].searchParams.get("cursor"), null);
});

test("H.264 reports a new init generation and waits for current decoded data instead of resize metadata", (t) => {
  const { LiveMsePlayer } = loadTsModule("features/nodes/liveMsePlayer.ts");
  mockGlobal(t, "MediaSource", class extends EventTarget {
    static isTypeSupported() { return true; }
  });
  t.mock.method(URL, "createObjectURL", () => "blob:test");
  t.mock.method(URL, "revokeObjectURL", () => {});
  const video = Object.assign(new EventTarget(), {
    readyState: 1, videoWidth: 960, videoHeight: 540,
    pause() {}, removeAttribute() {}, load() { this.readyState = 1; },
  });
  const ready = [];
  const player = new LiveMsePlayer(video, {
    onInitGenerationChange: () => ready.push("init"),
    onFrameReady: (size) => ready.push(size),
    onError: (error) => assert.fail(error),
  });
  t.after(() => player.dispose());
  const packet = new Uint8Array();
  player.pushPacket(1, 1, packet);
  player.pushPacket(2, 1, packet);
  video.dispatchEvent(new Event("resize"));
  assert.deepEqual(ready, ["init"]);
  video.readyState = 2;
  video.dispatchEvent(new Event("loadeddata"));
  assert.deepEqual(ready, ["init", { width: 960, height: 540 }]);
  player.pushPacket(1, 2, packet);
  video.videoWidth = 540;
  video.videoHeight = 960;
  video.dispatchEvent(new Event("resize"));
  assert.deepEqual(ready, ["init", { width: 960, height: 540 }, "init"]);
  player.pushPacket(2, 2, packet);
  video.readyState = 2;
  video.dispatchEvent(new Event("loadeddata"));
  assert.deepEqual(ready, ["init", { width: 960, height: 540 }, "init", { width: 540, height: 960 }]);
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

test("rebaseSettingsDraftAfterSave keys multi-core nodes by core_id+id and trims credential comparisons", () => {
  const { rebaseSettingsDraftAfterSave, stripTransientSettings } = loadTsModule("features/settings/logic.ts");
  const submitted = {
    console: { poll_interval_seconds: 5, auth_password: "  console-pass  " },
    notifications: { email: { password: "  smtp-pass  " } },
    cores: [
      { id: "Core_1", name: "C1", token: "  tok-1  " },
      { id: "Core_2", name: "C2", token: "  tok-2  " },
    ],
    nodes: [
      { core_id: "Core_1", node_id: 1, id: 1, name: "C1-1" },
      { core_id: "Core_2", node_id: 1, id: 1, name: "C2-1" },
    ],
    proxy: {
      egresses: [{ id: "e1", name: "E1", password: "  eg-pass  " }],
      receivers: [{ id: "r1", name: "R1", token: "  rc-tok  " }],
      cores: {
        Core_1: { shadowsocks: { password: "  ss-pass  " } },
      },
    },
  };
  const current = JSON.parse(JSON.stringify(submitted));
  // Concurrent edit only on Core_2's node #1 while Core_1's node #1 was normalized by server.
  current.nodes[1].name = "C2-1-edited";
  // Concurrent edit on Core_2 token must still be preserved.
  current.cores[1].token = "  tok-2-new  ";
  // Whitespace-only edit on receiver token matches trimmed empty submitted token.
  current.proxy.receivers[0].token = "   ";

  const saved = {
    console: { poll_interval_seconds: 5 },
    notifications: { email: {} },
    cores: [
      { id: "Core_1", name: "C1", token: "" },
      { id: "Core_2", name: "C2", token: "" },
    ],
    nodes: [
      { core_id: "Core_1", node_id: 1, id: 1, name: "C1-1-server" },
      { core_id: "Core_2", node_id: 1, id: 1, name: "C2-1" },
    ],
    proxy: {
      egresses: [{ id: "e1", name: "E1" }],
      receivers: [{ id: "r1", name: "R1" }],
      cores: {
        Core_1: { shadowsocks: {} },
      },
    },
  };

  // Even if submitted was already trimmed by stripTransientSettings-style preprocessing:
  const trimmedSubmitted = JSON.parse(JSON.stringify(submitted));
  trimmedSubmitted.console.auth_password = "console-pass";
  trimmedSubmitted.notifications.email.password = "smtp-pass";
  trimmedSubmitted.cores[0].token = "tok-1";
  trimmedSubmitted.cores[1].token = "tok-2";
  trimmedSubmitted.proxy.egresses[0].password = "eg-pass";
  delete trimmedSubmitted.proxy.receivers[0].token;
  trimmedSubmitted.proxy.cores.Core_1.shadowsocks.password = "ss-pass";
  assert.equal(typeof stripTransientSettings, "function");

  const rebased = rebaseSettingsDraftAfterSave(saved, trimmedSubmitted, current);
  assert.strictEqual(rebased.nodes[0].name, "C1-1-server");
  assert.strictEqual(rebased.nodes[1].name, "C2-1-edited");
  assert.strictEqual(rebased.console.auth_password, undefined);
  assert.strictEqual(rebased.notifications.email.password, undefined);
  assert.strictEqual(rebased.cores[0].token, "");
  assert.strictEqual(rebased.cores[1].token, "  tok-2-new  ");
  assert.strictEqual(rebased.proxy.egresses[0].password, undefined);
  assert.strictEqual(rebased.proxy.receivers[0].token, undefined);
  assert.strictEqual(rebased.proxy.cores.Core_1.shadowsocks.password, undefined);
});

test("acknowledgeDashboardAlerts posts scope payload to /dashboard/alerts/acknowledge", async (t) => {
  const { acknowledgeDashboardAlerts } = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: () => "tok" });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({ path, method: init.method, body: JSON.parse(init.body) });
    return {
      ok: true,
      text: async () => JSON.stringify({
        ok: true,
        scope: JSON.parse(init.body).scope ?? "all",
        cleared_nodes: 2,
        cleared_burst_alerts: 1,
        cleared_mass_drops: 1,
        remaining_realtime_abnormal: 0,
        acknowledged_at: "2026-12-30T05:00:00",
      }),
    };
  });

  const allResult = await acknowledgeDashboardAlerts();
  assert.strictEqual(allResult.cleared_nodes, 2);
  assert.deepStrictEqual(calls[0], {
    path: "/dashboard/alerts/acknowledge",
    method: "POST",
    body: { scope: "all" },
  });

  await acknowledgeDashboardAlerts({ scope: "node", core_id: "Core_1", node_id: 7 });
  assert.deepStrictEqual(calls[1], {
    path: "/dashboard/alerts/acknowledge",
    method: "POST",
    body: { scope: "node", core_id: "Core_1", node_id: 7 },
  });
});
