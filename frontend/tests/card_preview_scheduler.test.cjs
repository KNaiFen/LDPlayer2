const assert = require("node:assert/strict");
const { test } = require("node:test");

const { loadTsModule } = require("./ts-loader.cjs");

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

test("card previews respect global and per-Core limits", async () => {
  const { createCardPreviewScheduler } = loadTsModule("features/nodes/cardPreviewScheduler.ts");
  const scheduler = createCardPreviewScheduler();
  const releases = new Map();
  const activeByCore = new Map();
  let active = 0;
  let peak = 0;
  const starts = [];
  const run = (name, coreId) => scheduler.schedule({ coreId, nodeKey: name }, async () => {
    active += 1;
    activeByCore.set(coreId, (activeByCore.get(coreId) || 0) + 1);
    peak = Math.max(peak, active);
    assert.ok(active <= 2);
    assert.ok(activeByCore.get(coreId) <= 1);
    starts.push(name);
    const gate = deferred();
    releases.set(name, gate);
    await gate.promise;
    active -= 1;
    activeByCore.set(coreId, activeByCore.get(coreId) - 1);
    return name;
  });

  const first = run("a1", "a");
  const sameCore = run("a2", "a");
  const otherCore = run("b1", "b");
  await new Promise(setImmediate);
  assert.deepEqual(starts, ["a1", "b1"]);
  releases.get("a1").resolve();
  await first;
  await new Promise(setImmediate);
  assert.deepEqual(starts, ["a1", "b1", "a2"]);
  releases.get("a2").resolve();
  releases.get("b1").resolve();
  assert.deepEqual(await Promise.all([sameCore, otherCore]), ["a2", "b1"]);
  assert.equal(peak, 2);
});

test("queued abort removes work and lets the next eligible preview start", async () => {
  const { createCardPreviewScheduler } = loadTsModule("features/nodes/cardPreviewScheduler.ts");
  const scheduler = createCardPreviewScheduler({ maxConcurrentTotal: 1, maxConcurrentPerCore: 1 });
  const gate = deferred();
  const started = [];
  const first = scheduler.schedule({ coreId: "a", nodeKey: "first" }, async () => {
    started.push("first");
    await gate.promise;
  });
  const controller = new AbortController();
  const cancelled = scheduler.schedule({ coreId: "b", nodeKey: "cancelled" }, async () => {
    started.push("cancelled");
  }, controller.signal);
  const next = scheduler.schedule({ coreId: "b", nodeKey: "next" }, async () => {
    started.push("next");
    return "done";
  });
  controller.abort();
  await assert.rejects(cancelled, { name: "AbortError" });
  gate.resolve();
  await first;
  assert.equal(await next, "done");
  assert.deepEqual(started, ["first", "next"]);
});

test("first card delay is stable per node and spreads nodes across the interval", () => {
  const { computeCardPreviewInitialDelayMs } = loadTsModule("features/nodes/cardPreviewScheduler.ts");
  const delays = Array.from({ length: 20 }, (_, index) => computeCardPreviewInitialDelayMs(`node-${index}`, 10000, 0));
  assert.ok(delays.every((delay) => delay >= 0 && delay < 10000));
  assert.equal(computeCardPreviewInitialDelayMs("node-4", 10000, 0), delays[4]);
  assert.ok(new Set(delays).size >= 18);
});

test("card preview request enforces its 18 second deadline", { timeout: 3000 }, async (t) => {
  const moduleUnderTest = loadTsModule("api.ts");
  const previousStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => null }, configurable: true });
  t.after(() => {
    if (previousStorage) Object.defineProperty(globalThis, "localStorage", previousStorage);
    else delete globalThis.localStorage;
  });
  let expire;
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    assert.equal(delay, 18000);
    expire = callback;
    return 1;
  });
  t.mock.method(globalThis, "clearTimeout", () => {});
  t.mock.method(globalThis, "fetch", (_url, init) => new Promise((_, reject) => {
    init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
  }));
  const request = moduleUnderTest.fetchCardPreviewObjectUrl({ index: 1 });
  await new Promise(setImmediate);
  expire();
  await assert.rejects(request, { name: "TimeoutError" });
});

test("scheduler disposes late resolved values after abort and never reuses delivered entries", async () => {
  const { createCardPreviewScheduler } = loadTsModule("features/nodes/cardPreviewScheduler.ts");
  const scheduler = createCardPreviewScheduler({ maxConcurrentTotal: 1, maxConcurrentPerCore: 1 });
  const gate1 = deferred();
  const gate2 = deferred();
  const disposed = [];
  const starts = [];

  const controller1 = new AbortController();
  const first = scheduler.schedule(
    { coreId: "a", nodeKey: "a:1" },
    async () => {
      starts.push("first");
      return gate1.promise;
    },
    controller1.signal,
    { dispose: (value) => disposed.push(value) },
  );
  await new Promise(setImmediate);
  assert.deepEqual(starts, ["first"]);

  controller1.abort();
  await assert.rejects(first, { name: "AbortError" });

  // While first is still cleaning up in flight, a fresh schedule for the same key must NOT reuse the rejected promise.
  const second = scheduler.schedule(
    { coreId: "a", nodeKey: "a:1" },
    async () => {
      starts.push("second");
      return gate2.promise;
    },
  );
  await new Promise(setImmediate);
  assert.deepEqual(starts, ["first"]);

  gate1.resolve("blob:stale");
  await new Promise(setImmediate);
  assert.deepEqual(disposed, ["blob:stale"]);
  assert.deepEqual(starts, ["first", "second"]);

  gate2.resolve("blob:fresh");
  assert.equal(await second, "blob:fresh");
});

test("scheduler skips entry.run when aborted before microtask executes", async () => {
  const { createCardPreviewScheduler } = loadTsModule("features/nodes/cardPreviewScheduler.ts");
  const scheduler = createCardPreviewScheduler({ maxConcurrentTotal: 1, maxConcurrentPerCore: 1 });
  const controller = new AbortController();
  let ranFirst = false;
  const first = scheduler.schedule(
    { coreId: "a", nodeKey: "a:1" },
    async () => {
      ranFirst = true;
      return "should-not-run";
    },
    controller.signal,
  );
  const second = scheduler.schedule(
    { coreId: "a", nodeKey: "a:2" },
    async () => "second-ok",
  );
  // Abort synchronously right after pump queued the microtask.
  controller.abort();
  await assert.rejects(first, { name: "AbortError" });
  assert.equal(await second, "second-ok");
  assert.equal(ranFirst, false);
});

test("fetchCardPreviewObjectUrl checks abort before URL.createObjectURL", async (t) => {
  const api = loadTsModule("api.ts");
  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => null }, configurable: true });
  t.after(() => {
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage);
    else delete globalThis.localStorage;
  });
  let created = 0;
  t.mock.method(URL, "createObjectURL", () => {
    created += 1;
    return "blob:leaked";
  });
  const controller = new AbortController();
  t.mock.method(globalThis, "fetch", async () => ({
    ok: true,
    status: 200,
    blob: async () => {
      controller.abort();
      return new Blob(["img"], { type: "image/jpeg" });
    },
  }));
  await assert.rejects(
    api.fetchCardPreviewObjectUrl({ core_id: "c1", node_id: 1, index: 1 }, controller.signal),
    { name: "AbortError" },
  );
  assert.equal(created, 0);
});

test("latestScreenshotPath uses stable latest_file_mtime version and fetchLatestScreenshotObjectUrl enforces timeout and abort safety", async (t) => {
  const api = loadTsModule("api.ts");
  assert.equal(
    api.latestScreenshotPath({ core_id: "east", node_id: 3, index: 3 }, "2026-12-25T10:00:00Z"),
    "/cores/east/nodes/3/preview/latest?v=2026-12-25T10%3A00%3A00Z",
  );
  assert.equal(
    api.latestScreenshotPath({ core_id: "east", node_id: 3, index: 3 }, null),
    "/cores/east/nodes/3/preview/latest",
  );
  assert.doesNotMatch(api.latestScreenshotPath({ core_id: "east", node_id: 3, index: 3 }), /[?&]t=/);

  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => null }, configurable: true });
  t.after(() => {
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage);
    else delete globalThis.localStorage;
  });

  let expire;
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (cb, delay) => {
    assert.equal(delay, api.READ_TIMEOUT_MS);
    expire = cb;
    const id = Symbol();
    timers.set(id, cb);
    return id;
  });
  t.mock.method(globalThis, "clearTimeout", (id) => timers.delete(id));
  t.mock.method(globalThis, "fetch", (_url, init) => new Promise((_, reject) => {
    init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
  }));
  const timed = api.fetchLatestScreenshotObjectUrl({ core_id: "east", node_id: 3, index: 3 }, undefined, "v1");
  await new Promise(setImmediate);
  expire();
  await assert.rejects(timed, { name: "TimeoutError" });
  assert.equal(timers.size, 0);

  let created = 0;
  t.mock.method(URL, "createObjectURL", () => {
    created += 1;
    return "blob:latest-leaked";
  });
  const controller = new AbortController();
  t.mock.method(globalThis, "fetch", async () => ({
    ok: true,
    status: 200,
    blob: async () => {
      controller.abort();
      return new Blob(["img"], { type: "image/jpeg" });
    },
  }));
  await assert.rejects(
    api.fetchLatestScreenshotObjectUrl({ core_id: "east", node_id: 3, index: 3 }, controller.signal, "v1"),
    { name: "AbortError" },
  );
  assert.equal(created, 0);
});
