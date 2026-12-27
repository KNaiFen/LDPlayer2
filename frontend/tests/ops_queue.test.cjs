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

function createMemoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: (key) => data.delete(key),
  };
}

function makeJob(overrides = {}) {
  return {
    id: "job-001-abcdef",
    batch_group_id: "batch-001",
    kind: "proxy_bind",
    mode: "node_online",
    core_id: "core-a",
    source: "manual",
    schedule_cycle_key: null,
    params: {},
    status: "running",
    cancel_requested: false,
    created_at: "2026-12-22T00:00:00.000Z",
    started_at: "2026-12-22T00:00:02.000Z",
    finished_at: null,
    ...overrides,
  };
}

function makeItem(overrides = {}) {
  return {
    id: "item-001",
    job_id: "job-001-abcdef",
    target_key: "core-a:1",
    state: "running",
    phase: "executing",
    wait_reason: null,
    cancel_requested: false,
    attempt: 1,
    last_seq: 2,
    result: null,
    error_code: null,
    error_message: null,
    started_at: "2026-12-22T00:00:02.000Z",
    updated_at: "2026-12-22T00:00:10.000Z",
    finished_at: null,
    ...overrides,
  };
}

test("OPS_SUBTABS exposes all operational subtabs with zero placeholders", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  const byId = Object.fromEntries(logic.OPS_SUBTABS.map((tab) => [tab.id, tab]));
  assert.equal(logic.OPS_SUBTABS.length, 10);
  assert.deepEqual(
    logic.OPS_SUBTABS.slice(-3).map((tab) => tab.id),
    ["vm_manager", "login_templates", "script_config"],
  );
  assert.equal(byId.health.available, true);
  assert.equal(byId.jobs.available, true);
  assert.equal(byId.vm_manager.available, true);
  assert.equal(byId.vm_manager.label, "虚拟机管理");
  assert.equal(byId.login_templates.available, true);
  assert.equal(byId.login_templates.label, "登号模板");
  assert.equal(byId.script_config.available, true);
  assert.equal(byId.disk.available, true);
  assert.equal(byId.tuning.available, true);
  assert.equal(byId.config_guard.available, true);
  assert.equal(byId.memory.available, true);
  assert.equal(byId.artifacts.available, true);
  assert.equal(logic.resolveOpsKindLabel("account_login"), "自动登号");
  assert.equal(logic.resolveOpsPhaseLabel("waiting_manual"), "等待人工接管");
  assert.equal(logic.resolveOpsPhaseLabel("step:2/6"), "执行步骤 2/6");
  assert.equal(logic.resolveOpsWaitReasonLabel("manual_intervention_required"), "等待人工在直播窗接管处理");
  assert.match(logic.resolveOpsErrorCodeLabel("template_not_executable"), /尚未配置/);
  assert.match(logic.resolveOpsErrorCodeLabel("template_assets_payload_too_large"), /600 KB/);
});

test("TaskQueueTab passes memoized callbacks to LivePreviewLightbox to prevent poll reconnects", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const source = fs.readFileSync(
    path.join(__dirname, "..", "src", "features", "ops", "TaskQueueTab.tsx"),
    "utf8",
  );
  assert.match(source, /onActiveChange=\{handleManualLiveActiveChange\}/);
  assert.match(source, /onClose=\{handleCloseManualLive\}/);
  assert.doesNotMatch(source, /onActiveChange=\{\(\) => \{\}\}/);
});

test("dynamic slot telemetry formats 16+1, 12+4, 11+4, and untrusted sampling accurately", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const extra = logic.formatCoreSlotTelemetry({
    B: 16, C: 16, M: 1, K: 4, extra_slot_active: true, sample_trusted: true,
  });
  assert.equal(extra.trusted, true);
  assert.equal(extra.label, "常规 16/16 + 专槽 1/1");
  assert.equal(extra.kLabel, "维护上限 K=4");
  assert.equal(extra.extraSlotActive, true);
  assert.equal(extra.extraSlotOccupied, true);
  assert.equal(extra.regularPct, 100);
  assert.equal(extra.maintenancePct, 0);
  assert.equal(extra.freeCount, 0);

  const fullMaint = logic.formatCoreSlotTelemetry({
    B: 12, C: 16, M: 4, K: 4, extra_slot_active: false, sample_trusted: true,
  });
  assert.equal(fullMaint.label, "常规 12/16 · 维护 4/4");
  assert.equal(fullMaint.regularPct, 75);
  assert.equal(fullMaint.maintenancePct, 25);
  assert.equal(fullMaint.freeCount, 0);

  const oneFree = logic.formatCoreSlotTelemetry({
    B: 11, C: 16, M: 4, K: 4, extra_slot_active: false, sample_trusted: true,
  });
  assert.equal(oneFree.label, "常规 11/16 · 维护 4/4");
  assert.equal(oneFree.regularPct, 68.75);
  assert.equal(oneFree.maintenancePct, 25);
  assert.equal(oneFree.freeCount, 1);

  const untrusted = logic.formatCoreSlotTelemetry({
    B: 10, C: 16, M: 0, K: 4, extra_slot_active: false, sample_trusted: false,
  });
  assert.equal(untrusted.trusted, false);
  assert.equal(untrusted.label, "采样未就绪（暂缓放槽）");
  assert.equal(untrusted.kLabel, "维护上限 K=4");
  assert.equal(untrusted.regularPct, 0);
  assert.equal(untrusted.maintenancePct, 0);
  assert.equal(untrusted.freeCount, 0);

  const zeroCap = logic.formatCoreSlotTelemetry({
    B: 0, C: 0, M: 0, K: 2, extra_slot_active: false, sample_trusted: true,
  });
  assert.equal(zeroCap.regularPct, 0);
  assert.equal(zeroCap.maintenancePct, 0);
  assert.equal(zeroCap.freeCount, 0);
});

test("launch gate, 6-state, kind, mode, source, and awaiting_reconciliation labels map accurately", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  assert.equal(logic.resolveOpsLaunchGateMeta("idle").label, "空闲");
  assert.equal(logic.resolveOpsLaunchGateMeta("idle").squareTone, "green");
  assert.equal(logic.resolveOpsLaunchGateMeta("draining_regular").label, "排空常规在途启动");
  assert.equal(logic.resolveOpsLaunchGateMeta("draining_regular").squareTone, "yellow");
  assert.match(logic.resolveOpsLaunchGateMeta("holding_maintenance").label, /维护组锁定 \.record/);
  assert.equal(logic.resolveOpsLaunchGateMeta("holding_maintenance").squareTone, "orange");
  assert.match(logic.resolveOpsLaunchGateMeta("conflict").label, /栅栏冲突/);
  assert.equal(logic.resolveOpsLaunchGateMeta("conflict").squareTone, "red");

  const states = {
    queued: "排队中",
    running: "执行中",
    succeeded: "已完成",
    failed: "失败",
    cancelled: "已取消",
    recovery_required: "需恢复",
  };
  for (const [state, label] of Object.entries(states)) {
    assert.equal(logic.resolveOpsStateMeta(state).label, label);
  }

  assert.equal(logic.resolveOpsWaitReasonLabel("awaiting_reconciliation"), "断线对账中（保持占位）");
  assert.equal(logic.resolveOpsWaitReasonLabel("caching_artifact"), "预拉物料缓存中（不占 VM 槽）");
  assert.equal(logic.resolveOpsWaitReasonLabel("host_draining"), "宿主机排空中");
  assert.equal(logic.resolveOpsWaitReasonLabel(null), "—");
  assert.equal(logic.resolveOpsWaitReasonLabel("future_reason"), "future_reason");

  assert.equal(logic.resolveOpsPhaseLabel("disk_cli"), "磁盘工具执行");
  assert.equal(logic.resolveOpsPhaseLabel("host_blocked"), "宿主机阻塞等待");
  assert.equal(logic.isSubsystemRestartable("backend", "disk_compact_schedule"), true);
  assert.equal(logic.resolveSubsystemDisplayName("disk_compact_schedule"), "定时瘦身调度");

  assert.equal(logic.resolveOpsKindLabel("proxy_bind"), "代理绑定");
  assert.equal(logic.resolveOpsKindLabel("artifact_prefetch"), "物料预拉缓存");
  assert.equal(logic.resolveOpsKindLabel("apk_install"), "APK 安装/更新");
  assert.equal(logic.resolveOpsKindLabel("executor_script_push"), "脚本推送（XX_Executor）");
  assert.equal(logic.resolveOpsKindLabel("noop_node"), "节点维护测试");
  assert.equal(logic.resolveOpsKindLabel("noop_host"), "宿主独占测试");
  assert.equal(logic.resolveOpsKindLabel("noop"), "无槽任务");
  assert.equal(logic.resolveOpsKindLabel("disk_audit"), "磁盘离线审计");
  assert.equal(logic.resolveOpsKindLabel("disk_compact"), "硬盘瘦身");
  assert.equal(logic.resolveOpsKindLabel("disk_backup_cleanup"), "备份受控清理");
  assert.equal(logic.resolveOpsKindLabel("future_unknown_kind"), "future_unknown_kind");

  assert.equal(logic.resolveOpsModeMeta("host_exclusive").label, "宿主机独占");
  assert.equal(logic.resolveOpsModeMeta("node_online").label, "节点在线并发");
  assert.equal(logic.resolveOpsModeMeta("slotless").label, "无槽任务");
  assert.equal(logic.resolveOpsSourceLabel("manual"), "手动");
  assert.equal(logic.resolveOpsSourceLabel("schedule"), "定时");
});

test("cancel, retry, and recover button enablement rules enforce state guards", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  assert.equal(logic.canCancelOpsJob(makeJob({ status: "queued", cancel_requested: false })), true);
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "running", cancel_requested: false })), true);
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "recovery_required", cancel_requested: false })), true);
  // Already requested -> forbidden to double-submit cancel.
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "running", cancel_requested: true })), false);
  // Terminal states -> forbidden to cancel.
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "succeeded", cancel_requested: false })), false);
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "failed", cancel_requested: false })), false);
  assert.equal(logic.canCancelOpsJob(makeJob({ status: "cancelled", cancel_requested: false })), false);

  // Retry only for terminal jobs with failed or cancelled items.
  assert.equal(logic.canRetryOpsJob({ ...makeJob({ status: "failed" }), items: [makeItem({ state: "failed" })] }), true);
  assert.equal(logic.canRetryOpsJob({ ...makeJob({ status: "cancelled" }), items: [makeItem({ state: "cancelled" })] }), true);
  assert.equal(logic.canRetryOpsJob({ ...makeJob({ status: "succeeded" }), items: [makeItem({ state: "succeeded" })] }), false);
  assert.equal(logic.canRetryOpsJob({ ...makeJob({ status: "running" }), items: [makeItem({ state: "failed" })] }), false);
  assert.equal(logic.canRetryOpsJob({ ...makeJob({ status: "recovery_required" }), items: [makeItem({ state: "failed" })] }), false);

  // Recover for recovery_required jobs/items OR running awaiting_reconciliation items.
  assert.equal(logic.canRecoverOpsJob(makeJob({ status: "recovery_required" })), true);
  assert.equal(logic.canRecoverOpsJob({ ...makeJob({ status: "running" }), items: [makeItem({ state: "running", wait_reason: "awaiting_reconciliation" })] }), true);
  assert.equal(logic.canRecoverOpsJob({ ...makeJob({ status: "running" }), items: [makeItem({ state: "running", wait_reason: "awaiting_slot" })] }), false);
  assert.equal(logic.canRecoverOpsJob({ ...makeJob({ status: "succeeded" }), items: [makeItem({ state: "succeeded" })] }), false);
});

test("filter search params, polling interval, request sanitization, and stale discard logic", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const params = logic.buildOpsJobsSearchParams({
    core_id: " core-a ",
    kind: " proxy_bind ",
    status: "recovery_required",
    limit: 999,
    cursor: 42,
  });
  assert.equal(params.get("core_id"), "core-a");
  assert.equal(params.get("kind"), "proxy_bind");
  assert.equal(params.get("status"), "recovery_required");
  assert.equal(params.get("limit"), "200");
  assert.equal(params.get("cursor"), "42");

  const invalid = logic.buildOpsJobsSearchParams({
    core_id: "  ",
    kind: "",
    status: "",
    limit: 0,
    cursor: 0,
  });
  assert.equal(invalid.get("core_id"), null);
  assert.equal(invalid.get("kind"), null);
  assert.equal(invalid.get("status"), null);
  assert.equal(invalid.get("limit"), "1");
  assert.equal(invalid.get("cursor"), null);

  assert.equal(logic.buildOpsJobsSearchParams({ cursor: -3 }).get("cursor"), null);
  assert.equal(logic.buildOpsJobsSearchParams({ cursor: 1.5 }).get("cursor"), null);

  assert.equal(logic.isLatestRequest(3, 3, false), true);
  assert.equal(logic.isLatestRequest(2, 3, false), false);
  assert.equal(logic.isLatestRequest(3, 3, true), false);

  assert.equal(logic.resolveOpsPollIntervalMs({ active_jobs: 1, recovery_required_jobs: 0 }, 0), 4000);
  assert.equal(logic.resolveOpsPollIntervalMs({ active_jobs: 0, recovery_required_jobs: 1 }, 0), 4000);
  assert.equal(logic.resolveOpsPollIntervalMs({ active_jobs: 0, recovery_required_jobs: 0 }, 1), 4000);
  assert.equal(logic.resolveOpsPollIntervalMs({ active_jobs: 0, recovery_required_jobs: 0 }, 0), 12000);

  // Never send mode / mode_override in OpsRequest payloads.
  const sanitized = logic.sanitizeOpsRequestPayload({
    kind: "noop_node",
    targets: [{ core_id: "core-a", node_id: 2 }],
    params: { maintenance_concurrency: 2 },
    mode: "host_exclusive",
    mode_override: "slotless",
  });
  assert.deepStrictEqual(Object.keys(sanitized).sort(), ["kind", "params", "targets"]);
  assert.equal("mode" in sanitized, false);
  assert.equal("mode_override" in sanitized, false);

  // Deduplicating pagination merge.
  const merged = logic.mergeUniqueOpsJobs(
    [makeJob({ id: "j2" }), makeJob({ id: "j1" })],
    [makeJob({ id: "j1", status: "succeeded" }), makeJob({ id: "j0" })],
    "append",
  );
  assert.deepStrictEqual(merged.map((j) => j.id), ["j2", "j1", "j0"]);
  assert.equal(merged[1].status, "succeeded");
});

test("ops queue APIs align with Stage 3A contract and handle 202, 409, and 503 responses", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const requestTimer = t.mock.method(globalThis, "setTimeout");
  const opsApi = loadTsModule("features/ops/api.ts");
  const logic = loadTsModule("features/ops/logic.ts");

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    if (url === "/ops/summary") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          active_jobs: 1,
          recovery_required_jobs: 0,
          cores: {
            "core-a": {
              online: true, B: 16, C: 16, M: 1, K: 4, extra_slot_active: true,
              launch_gate: "holding_maintenance", sample_trusted: true,
            },
          },
        }),
      };
    }
    if (url === "/ops/jobs/preview") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, split_cores: ["core-a"], affected_running_nodes: [], conflicts: [], warnings: [] }),
      };
    }
    if (url === "/ops/jobs" && init?.method === "POST") {
      return {
        ok: true,
        status: 202,
        json: async () => ({ batch_group_id: "bg-1", jobs: [makeJob()] }),
      };
    }
    if (url.startsWith("/ops/jobs?")) {
      return { ok: true, status: 200, json: async () => ({ items: [makeJob()], next_cursor: 10 }) };
    }
    if (url === "/ops/jobs/job-1/cancel") {
      return { ok: true, status: 202, json: async () => ({ ...makeJob({ id: "job-1", cancel_requested: true }), items: [] }) };
    }
    if (url === "/ops/jobs/job-1/retry") {
      return { ok: true, status: 202, json: async () => ({ batch_group_id: "bg-2", jobs: [makeJob({ id: "job-2" })] }) };
    }
    if (url === "/ops/jobs/job-1/recover") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, recovered: true, pending_recovery: false, job: { ...makeJob({ id: "job-1", status: "succeeded" }), items: [] } }),
      };
    }
    if (url === "/ops/jobs/job-conflict/recover") {
      return {
        ok: false,
        status: 409,
        text: async () => JSON.stringify({ detail: "Core recovery is still required" }),
      };
    }
    if (url === "/ops/jobs/job-down/recover") {
      return {
        ok: false,
        status: 503,
        text: async () => JSON.stringify({ detail: "Core is unavailable" }),
      };
    }
    if (url === "/ops/jobs/job-conflict/cancel") {
      return {
        ok: false,
        status: 409,
        text: async () => JSON.stringify({ detail: "maintenance job has ended" }),
      };
    }
    if (url === "/ops/jobs/job-conflict-preview") {
      return { ok: false, status: 404, text: async () => JSON.stringify({ detail: "not found" }) };
    }
    throw new Error(`unexpected fetch: ${url}`);
  });

  const summary = await opsApi.fetchOpsSummary();
  assert.equal(summary.active_jobs, 1);
  assert.equal(calls[0].init.headers.Authorization, "Bearer ops-token");

  await opsApi.previewOpsJobs({
    kind: "noop_node",
    targets: [{ core_id: "core-a", node_id: 0 }],
    mode: "host_exclusive",
  });
  assert.equal("mode" in JSON.parse(calls[1].init.body), false);
  assert.equal(requestTimer.mock.calls.at(-1).arguments[1], 85_000);

  const created = await opsApi.createOpsJobs({
    kind: "noop_host",
    core_ids: ["core-a"],
    mode_override: "slotless",
  });
  assert.equal(created.batch_group_id, "bg-1");
  assert.equal("mode_override" in JSON.parse(calls[2].init.body), false);
  assert.equal(requestTimer.mock.calls.at(-1).arguments[1], 85_000);

  const listed = await opsApi.fetchOpsJobs({ core_id: "core-a", limit: 20, cursor: 50 });
  assert.equal(listed.next_cursor, 10);
  assert.equal(calls[3].url, "/ops/jobs?core_id=core-a&limit=20&cursor=50");

  const cancelled = await opsApi.cancelOpsJob("job-1");
  assert.equal(cancelled.cancel_requested, true);
  assert.equal(calls[4].init.method, "POST");
  assert.equal(calls[4].init.body, undefined);

  const retried = await opsApi.retryOpsJob("job-1");
  assert.equal(retried.batch_group_id, "bg-2");

  const recovered = await opsApi.recoverOpsJob("job-1", { scope: "records" });
  assert.equal(recovered.recovered, true);
  assert.deepStrictEqual(JSON.parse(calls[6].init.body), { scope: "records" });
  assert.equal(requestTimer.mock.calls.at(-1).arguments[1], 275_000);

  await assert.rejects(
    () => opsApi.recoverOpsJob("job-conflict"),
    (err) => logic.formatOpsQueueError(err, "recover").includes("不安全"),
  );
  await assert.rejects(
    () => opsApi.recoverOpsJob("job-down"),
    (err) => logic.formatOpsQueueError(err, "recover").includes("不可用"),
  );
  await assert.rejects(
    () => opsApi.cancelOpsJob("job-conflict"),
    (err) => logic.formatOpsQueueError(err, "cancel").includes("已结束"),
  );

  const { HttpStatusError } = loadTsModule("api.ts");
  const previewConflictErr = new HttpStatusError(409, JSON.stringify({
    detail: { ok: false, conflicts: [{ core_id: "core-a", code: "maintenance_overlap", target_key: "core-a:1" }] },
  }));
  assert.match(logic.formatOpsQueueError(previewConflictErr, "create"), /预检冲突.*core-a:1: maintenance_overlap/);
});
