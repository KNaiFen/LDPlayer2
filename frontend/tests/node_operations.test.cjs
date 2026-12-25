const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadTsModule } = require("./ts-loader.cjs");

function makeOp(overrides = {}) {
  return {
    op_id: "op-1",
    core_id: "core-a",
    node_id: 1,
    node_key: "core-a:1",
    node_name: "节点甲",
    action: "reboot",
    status: "running",
    phase: "正在重启",
    created_at: "2026-12-25T10:00:00.000Z",
    started_at: "2026-12-25T10:00:00.000Z",
    finished_at: null,
    error: null,
    error_code: null,
    ...overrides,
  };
}

test("node operations polling toggles strictly on queued/running records", () => {
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  assert.equal(logic.shouldPollNodeOperations([]), false);
  assert.equal(logic.shouldPollNodeOperations([makeOp({ status: "succeeded" }), makeOp({ op_id: "op-2", status: "failed" })]), false);
  assert.equal(logic.shouldPollNodeOperations([makeOp({ status: "queued" })]), true);
  assert.equal(logic.shouldPollNodeOperations([makeOp({ status: "running" })]), true);
  assert.equal(logic.shouldPollNodeOperations([makeOp({ status: "succeeded" }), makeOp({ op_id: "op-2", status: "running" })]), true);
});

test("reconcileNodeOperations merges state, sorts active first, and emits settled only on active-to-terminal transitions", () => {
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const initialFinished = makeOp({
    op_id: "old-done",
    node_key: "core-a:9",
    status: "succeeded",
    phase: "已完成",
    created_at: "2026-12-25T09:50:00.000Z",
    finished_at: "2026-12-25T09:50:10.000Z",
  });
  const active = makeOp({
    op_id: "op-run",
    node_key: "core-a:2",
    status: "running",
    created_at: "2026-12-25T10:01:00.000Z",
  });
  const queued = makeOp({
    op_id: "op-queue",
    node_key: "core-a:3",
    status: "queued",
    phase: "排队中",
    created_at: "2026-12-25T10:02:00.000Z",
  });

  // Initial mount load must NOT emit settled callbacks for already-finished server history.
  const firstMount = logic.reconcileNodeOperations([], [initialFinished, active, queued]);
  assert.equal(firstMount.settled.length, 0);
  assert.deepEqual(firstMount.operations.map((op) => op.op_id), ["op-queue", "op-run", "old-done"]);

  // Transition op-run to succeeded and op-queue to failed.
  const settledRun = { ...active, status: "succeeded", phase: "已完成", finished_at: "2026-12-25T10:01:12.000Z" };
  const settledQueue = { ...queued, status: "failed", phase: "执行失败", error: "连接超时", finished_at: "2026-12-25T10:02:05.000Z" };
  const nextPoll = logic.reconcileNodeOperations(firstMount.operations, [initialFinished, settledRun, settledQueue]);
  assert.deepEqual(nextPoll.settled.map((op) => op.op_id).sort(), ["op-queue", "op-run"]);
  assert.equal(logic.shouldPollNodeOperations(nextPoll.operations), false);

  // Subsequent poll with identical terminal records must NOT re-emit settled callbacks.
  const repeatPoll = logic.reconcileNodeOperations(nextPoll.operations, [initialFinished, settledRun, settledQueue]);
  assert.equal(repeatPoll.settled.length, 0);
});

test("mergeSingleNodeOperation upserts 202/409 records and extractConflictNodeOperation validates 409 payload", () => {
  const { HttpStatusError } = loadTsModule("api.ts");
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const op1 = makeOp({ op_id: "op-1", node_key: "core-a:1", status: "running", created_at: "2026-12-25T10:00:00.000Z" });
  const op2 = makeOp({ op_id: "op-2", node_key: "core-a:2", status: "running", created_at: "2026-12-25T10:01:00.000Z" });

  const inserted = logic.mergeSingleNodeOperation([op1], op2);
  assert.deepEqual(inserted.operations.map((op) => op.op_id), ["op-2", "op-1"]);
  assert.equal(inserted.settled.length, 0);

  const conflictErr = new HttpStatusError(409, JSON.stringify({
    detail: { code: "node_operation_in_progress", message: "该节点已有手动操作正在执行", operation: op1 },
  }));
  assert.deepEqual(logic.extractConflictNodeOperation(conflictErr), op1);

  const offlineErr = new HttpStatusError(409, JSON.stringify({
    detail: { code: "core_offline", message: "核心离线" },
  }));
  assert.equal(logic.extractConflictNodeOperation(offlineErr), null);
});

test("dismiss and clearFinished only hide terminal operations and keep active operations visible", () => {
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const active = makeOp({ op_id: "op-active", node_key: "core-a:1", status: "running" });
  const done = makeOp({ op_id: "op-done", node_key: "core-a:2", status: "succeeded", phase: "已完成" });
  const failed = makeOp({ op_id: "op-failed", node_key: "core-a:3", status: "failed", phase: "执行失败", error: "err" });
  const ops = [active, done, failed];

  // Attempting to dismiss an active op must be ignored.
  const dismissedActive = logic.dismissNodeOperationId(new Set(), ops, "op-active");
  assert.equal(dismissedActive.has("op-active"), false);
  assert.equal(logic.getVisibleNodeOperations(ops, dismissedActive).length, 3);

  // Dismissing a single finished op hides only that op.
  const dismissedOne = logic.dismissNodeOperationId(dismissedActive, ops, "op-done");
  assert.deepEqual(
    logic.getVisibleNodeOperations(ops, dismissedOne).map((op) => op.op_id),
    ["op-active", "op-failed"],
  );

  // clearFinished hides all terminal ops while preserving active ops.
  const cleared = logic.clearFinishedNodeOperationIds(dismissedOne, ops);
  assert.deepEqual(
    logic.getVisibleNodeOperations(ops, cleared).map((op) => op.op_id),
    ["op-active"],
  );
  assert.equal(logic.findActiveOperationForNode(ops, "core-a:1").op_id, "op-active");
  assert.equal(logic.findLatestVisibleOperationForNode(logic.getVisibleNodeOperations(ops, cleared), "core-a:2"), null);
});

test("formatOperationElapsed formats active and settled durations in tabular MM:SS / H:MM:SS", () => {
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const start = Date.parse("2026-12-25T10:00:00.000Z");
  const active = makeOp({ started_at: "2026-12-25T10:00:00.000Z", status: "running" });
  assert.equal(logic.formatOperationElapsed(active, start + 8000), "00:08");
  assert.equal(logic.formatOperationElapsed(active, start + 3665000), "1:01:05");
  assert.equal(logic.formatOperationElapsed(active, start - 5000), "00:00");

  const done = makeOp({
    started_at: "2026-12-25T10:00:00.000Z",
    finished_at: "2026-12-25T10:00:12.000Z",
    status: "succeeded",
  });
  assert.equal(logic.formatOperationElapsed(done, start + 99000), "00:12");
  assert.equal(logic.dockSummarySquareTone([active, done]), "orange");
  assert.equal(logic.dockSummarySquareTone([done]), "green");
  assert.equal(logic.dockSummarySquareTone([done, makeOp({ op_id: "x", status: "failed" })]), "red");
});

test("reconcileNodeOperations synthesizes dismissible lost state when active ops vanish", () => {
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const active = makeOp({ op_id: "op-lost", node_key: "core-a:1", status: "running" });
  const other = makeOp({ op_id: "op-live", node_key: "core-a:2", status: "running" });

  // Disappearing active op becomes failed/operation_state_lost and emits settled once.
  const vanished = logic.reconcileNodeOperations([active, other], [other], { nowIso: "2026-12-25T10:05:00.000Z" });
  assert.equal(vanished.settled.length, 1);
  const lost = vanished.settled[0];
  assert.equal(lost.op_id, "op-lost");
  assert.equal(lost.status, "failed");
  assert.equal(lost.error_code, logic.NODE_OPERATION_LOST_ERROR_CODE);
  assert.equal(lost.error, logic.NODE_OPERATION_LOST_MESSAGE);
  assert.equal(lost.finished_at, "2026-12-25T10:05:00.000Z");

  // Subsequent poll without op-lost preserves the dismissible warning without re-emitting settled.
  const nextPoll = logic.reconcileNodeOperations(vanished.operations, [other]);
  assert.equal(nextPoll.settled.length, 0);
  assert.ok(nextPoll.operations.some((op) => op.op_id === "op-lost" && op.error_code === "operation_state_lost"));

  // Dismissing hides the synthetic failed record cleanly.
  const dismissed = logic.dismissNodeOperationId(new Set(), nextPoll.operations, "op-lost");
  assert.deepEqual(
    logic.getVisibleNodeOperations(nextPoll.operations, dismissed).map((op) => op.op_id),
    ["op-live"],
  );

  // preserveMissingActive still keeps active ops unchanged when explicitly requested.
  const preserved = logic.reconcileNodeOperations([active], [], { preserveMissingActive: true });
  assert.equal(preserved.settled.length, 0);
  assert.equal(preserved.operations[0].status, "running");

  // A real record with the same op_id supersedes the synthetic lost record.
  const recovered = logic.reconcileNodeOperations(
    vanished.operations,
    [other, { ...active, status: "succeeded", phase: "已完成", finished_at: "2026-12-25T10:05:02.000Z" }],
  );
  assert.equal(recovered.operations.find((op) => op.op_id === "op-lost").status, "succeeded");
});

test("pollOperations guards in-flight requests and startNodeOperation enforces READ_TIMEOUT_MS", async (t) => {
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const hookSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/useNodeOperations.ts"), "utf8");
  assert.match(hookSrc, /if \(pollInFlightRef\.current\) return;/);
  assert.match(hookSrc, /NODE_OPERATIONS_POLL_ERROR_THRESHOLD/);
  assert.match(hookSrc, /NODE_OPERATIONS_SYNC_ERROR_TEXT/);
  assert.match(hookSrc, /setTimeout\(/);
  assert.doesNotMatch(hookSrc, /pollOperations\s*=\s*useCallback\(async \(\) => \{\s*pollControllerRef\.current\?\.abort\(\)/);

  const modalSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/NodeModal.tsx"), "utf8");
  assert.match(modalSrc, /isRequestTimeoutError/);
  assert.match(modalSrc, /NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE/);

  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  assert.equal(logic.isRequestTimeoutError(new DOMException("请求超时", "TimeoutError")), true);
  assert.equal(logic.isRequestTimeoutError(Object.assign(new Error("timeout"), { name: "TimeoutError" })), true);
  assert.equal(logic.isRequestTimeoutError(new Error("other")), false);

  const api = loadTsModule("api.ts");
  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => null }, configurable: true });
  t.after(() => {
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage);
    else delete globalThis.localStorage;
  });
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (cb, delay) => {
    const id = Symbol();
    timers.set(id, { cb, delay });
    return id;
  });
  t.mock.method(globalThis, "clearTimeout", (id) => timers.delete(id));
  t.mock.method(globalThis, "fetch", (_, { signal }) => new Promise((__, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  }));

  const pending = api.startNodeOperation({ core_id: "core-a", node_id: 1, index: 1 }, { action: "reboot" });
  assert.equal(timers.size, 1);
  const timer = [...timers.values()][0];
  assert.equal(timer.delay, api.READ_TIMEOUT_MS);
  timer.cb();
  await assert.rejects(pending, { name: "TimeoutError" });
  assert.equal(timers.size, 0);
});
