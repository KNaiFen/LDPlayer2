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

test("planBatchNodeAction classifies launch/quit/reboot targets, skips offline/busy, and summarizes cores", () => {
  const batchLogic = loadTsModule("features/nodes/batchOperationsLogic.ts");
  const mkNode = (coreId, id, overrides = {}) => ({
    core_id: coreId,
    node_id: id,
    node_key: `${coreId}:${id}`,
    index: id,
    name: `节点 ${id}`,
    status: false,
    state: "idle",
    core_online: true,
    attention_level: "normal",
    ...overrides,
  });

  const nodes = [
    mkNode("Core_B", 1, { status: true, state: "running" }),
    mkNode("Core_A", 2, { status: false, state: "idle" }),
    mkNode("Core_A", 3, { status: true, state: "running" }),
    mkNode("Core_A", 4, { status: false, state: "idle", core_online: false }),
    mkNode("Core_A", 5, { status: true, state: "running" }),
  ];
  const activeOps = [makeOp({ op_id: "op-busy", node_key: "Core_A:5", status: "running" })];

  // Quit targets only online non-busy running nodes; skips stopped, busy, and offline.
  const quitPlan = batchLogic.planBatchNodeAction(nodes, "quit", activeOps);
  assert.deepEqual(quitPlan.executable.map((n) => n.node_key), ["Core_B:1", "Core_A:3"]);
  assert.deepEqual(quitPlan.skippedAlreadyStopped.map((n) => n.node_key), ["Core_A:2"]);
  assert.deepEqual(quitPlan.skippedOffline.map((n) => n.node_key), ["Core_A:4"]);
  assert.deepEqual(quitPlan.skippedBusy.map((n) => n.node_key), ["Core_A:5"]);
  assert.deepEqual(quitPlan.coreBreakdown, [
    { coreId: "Core_A", count: 1 },
    { coreId: "Core_B", count: 1 },
  ]);
  assert.deepEqual(batchLogic.formatBatchSkippedSummary(quitPlan), [
    "1 台未启动",
    "1 台已有进行中操作",
    "1 台核心离线",
  ]);

  // Launch targets only online non-busy stopped nodes.
  const launchPlan = batchLogic.planBatchNodeAction(nodes, "launch", activeOps);
  assert.deepEqual(launchPlan.executable.map((n) => n.node_key), ["Core_A:2"]);
  assert.deepEqual(launchPlan.skippedAlreadyRunning.map((n) => n.node_key), ["Core_B:1", "Core_A:3"]);
  assert.equal(batchLogic.formatBatchActionConfirmTitle("launch", 1), "确认批量启动 1 台节点？");

  // Reboot includes both running and stopped online non-busy nodes and counts stopped ones.
  const rebootPlan = batchLogic.planBatchNodeAction(nodes, "reboot", activeOps);
  assert.deepEqual(rebootPlan.executable.map((n) => n.node_key), ["Core_B:1", "Core_A:2", "Core_A:3"]);
  assert.equal(rebootPlan.stoppedForRebootCount, 1);

  // Disabled reasons distinguish empty, already running, already stopped, offline, and busy.
  assert.equal(
    batchLogic.formatBatchActionDisabledReason(batchLogic.planBatchNodeAction([], "quit")),
    "请先选择节点",
  );
  assert.equal(
    batchLogic.formatBatchActionDisabledReason(batchLogic.planBatchNodeAction([nodes[0]], "launch")),
    "所选节点均已在运行",
  );
  assert.equal(
    batchLogic.formatBatchActionDisabledReason(batchLogic.planBatchNodeAction([nodes[1]], "quit")),
    "所选节点均未启动",
  );
  assert.equal(
    batchLogic.formatBatchActionDisabledReason(batchLogic.planBatchNodeAction([nodes[3]], "launch")),
    "所选节点所属核心均离线",
  );
  assert.equal(
    batchLogic.formatBatchActionDisabledReason(batchLogic.planBatchNodeAction([nodes[4]], "quit", activeOps)),
    "所选节点均已有操作正在执行",
  );
});

test("batch selection range toggle, select-all toggle, pruning, and task-center notices", () => {
  const batchLogic = loadTsModule("features/nodes/batchOperationsLogic.ts");
  const ordered = [1, 2, 3, 4, 5].map((id) => ({
    core_id: "Core_1",
    node_id: id,
    node_key: `Core_1:${id}`,
    index: id,
  }));

  // Click node 2, then Shift+Click node 4 -> selects 2, 3, 4.
  let sel = batchLogic.toggleNodeSelectionRange(new Set(), ordered, null, "Core_1:2", false);
  sel = batchLogic.toggleNodeSelectionRange(sel, ordered, "Core_1:2", "Core_1:4", true);
  assert.deepEqual([...sel].sort(), ["Core_1:2", "Core_1:3", "Core_1:4"]);

  // Shift+Click node 3 while selected -> deselects 2..3 (anchor=2, target=3, target was selected => uncheck range).
  sel = batchLogic.toggleNodeSelectionRange(sel, ordered, "Core_1:2", "Core_1:3", true);
  assert.deepEqual([...sel], ["Core_1:4"]);

  // Select all visible adds missing visible nodes; calling again deselects them.
  const all = batchLogic.toggleSelectAllVisibleNodes(sel, ordered);
  assert.equal(all.size, 5);
  const cleared = batchLogic.toggleSelectAllVisibleNodes(all, ordered);
  assert.equal(cleared.size, 0);

  // Pruning removes keys that no longer exist in canonical node list.
  const pruned = batchLogic.pruneSelectedNodeKeys(new Set(["Core_1:1", "Core_1:99"]), ordered);
  assert.deepEqual([...pruned], ["Core_1:1"]);

  // Paused quit notice explains breakpoint preservation; running quit notice warns of auto-relaunch.
  const pausedQuit = batchLogic.formatBatchTaskCenterNotice("quit", "paused");
  assert.equal(pausedQuit.tone, "info");
  assert.match(pausedQuit.text, /保留断点快照/);
  const runningQuit = batchLogic.formatBatchTaskCenterNotice("quit", "running");
  assert.equal(runningQuit.tone, "warning");
  assert.match(runningQuit.text, /暂停任务中心/);

  // Batch submit notice stays quiet on clean acceptance and summarizes conflicts/skips.
  assert.equal(
    batchLogic.formatBatchSubmitNotice({
      action: "quit",
      accepted: [makeOp()],
      already_in_progress: [],
      skipped: [],
    }),
    "",
  );
  assert.equal(
    batchLogic.formatBatchSubmitNotice({
      action: "quit",
      accepted: [makeOp()],
      already_in_progress: [makeOp({ op_id: "op-2" })],
      skipped: [{ core_id: "Core_2", node_id: 9, node_key: "Core_2:9", node_name: "9", code: "core_offline", message: "核心离线" }],
    }),
    "已提交 1 台退出；1 台已有进行中操作；1 台跳过（核心离线）",
  );
});

test("mergeBatchNodeOperations, countNodeOperationStates, and batch API client + UI wiring", async (t) => {
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const logic = loadTsModule("features/nodes/nodeOperationsLogic.ts");
  const api = loadTsModule("api.ts");

  const running = makeOp({ op_id: "op-1", node_key: "core-a:1", status: "running", created_at: "2026-12-25T10:00:00.000Z" });
  const queued = makeOp({ op_id: "op-2", node_key: "core-a:2", status: "queued", phase: "排队中", started_at: null, created_at: "2026-12-25T10:01:00.000Z" });
  const done = makeOp({ op_id: "op-3", node_key: "core-a:3", status: "succeeded", phase: "已完成", created_at: "2026-12-25T09:50:00.000Z" });

  const merged = logic.mergeBatchNodeOperations([done], [running, queued]);
  assert.deepEqual(merged.operations.map((op) => op.op_id), ["op-2", "op-1", "op-3"]);
  assert.deepEqual(logic.countNodeOperationStates(merged.operations), {
    queued: 1,
    running: 1,
    active: 2,
    succeeded: 1,
    failed: 0,
    finished: 1,
  });

  // Verify startBatchNodeOperations and cancelQueuedNodeOperations send exact endpoints/payloads.
  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => "tok" }, configurable: true });
  t.after(() => {
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage);
    else delete globalThis.localStorage;
  });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, method: init.method, body: JSON.parse(init.body) });
    return new Response(
      JSON.stringify(
        url.endsWith("/cancel-queued")
          ? { cancelled_count: 1, cancelled: [queued], operations: [running] }
          : { action: "quit", accepted: [queued], already_in_progress: [], skipped: [] },
      ),
      { status: 202, headers: { "Content-Type": "application/json" } },
    );
  });

  await api.startBatchNodeOperations(
    [{ core_id: "Core_1", node_id: 2, index: 2 }, { core_id: "Core_2", node_id: 5, index: 5 }],
    { action: "quit" },
  );
  await api.cancelQueuedNodeOperations(["op-2"]);
  assert.deepEqual(calls[0], {
    url: "/nodes/operations/batch",
    method: "POST",
    body: {
      action: "quit",
      targets: [
        { core_id: "Core_1", node_id: 2 },
        { core_id: "Core_2", node_id: 5 },
      ],
    },
  });
  assert.deepEqual(calls[1], {
    url: "/nodes/operations/cancel-queued",
    method: "POST",
    body: { op_ids: ["op-2"] },
  });

  // Component wiring guards for batch UI, paused quick-quit banner, pause-before-quit option, and dock queue cancel.
  const nodesPageSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/NodesPage.tsx"), "utf8");
  assert.match(nodesPageSrc, /nodes-paused-banner/);
  assert.match(nodesPageSrc, /退出全部运行中/);
  assert.match(nodesPageSrc, /nodes-batch-bar/);
  assert.match(nodesPageSrc, /先暂停任务中心（保留断点进度），再退出所选节点/);

  const dockSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/NodeOperationsDock.tsx"), "utf8");
  assert.match(dockSrc, /取消排队/);
  assert.match(dockSrc, /countNodeOperationStates/);

  const cardSrc = readFileSync(path.resolve(__dirname, "../src/features/nodes/NodeCard.tsx"), "utf8");
  assert.match(cardSrc, /role="checkbox"/);
  assert.match(cardSrc, /node-select-box/);
});
