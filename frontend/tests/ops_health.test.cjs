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
    dump: () => Object.fromEntries(data.entries()),
  };
}

function makeHealth(overrides = {}) {
  return {
    status: "healthy",
    unread_baseline_latest_id: 10,
    error_count_since: 0,
    faulted_subsystems: 0,
    recovery_required_jobs: 0,
    core_process_restart_enabled: false,
    backend: [],
    cores: {},
    ...overrides,
  };
}

test("badge summary keeps fault alert active after unread errors are marked read", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const clean = logic.computeOpsBadgeSummary(makeHealth());
  assert.equal(clean.tone, "healthy");
  assert.equal(clean.label, "系统正常");
  assert.equal(clean.hasFault, false);
  assert.equal(clean.hasUnread, false);

  const unreadOnly = logic.computeOpsBadgeSummary(makeHealth({ error_count_since: 4 }));
  assert.equal(unreadOnly.tone, "warning");
  assert.equal(unreadOnly.label, "未读 4");
  assert.equal(unreadOnly.hasFault, false);
  assert.equal(unreadOnly.hasUnread, true);

  // Simulate user clicking "全部标为已读": unread drops to 0, fault remains!
  const storage = createMemoryStorage({ [logic.OPS_READ_CURSOR_STORAGE_KEY]: "2" });
  const faultedBeforeRead = makeHealth({
    status: "degraded",
    unread_baseline_latest_id: 15,
    error_count_since: 3,
    faulted_subsystems: 2,
  });
  const beforeBadge = logic.computeOpsBadgeSummary(faultedBeforeRead);
  assert.equal(beforeBadge.label, "异常 2 · 未读 3");
  assert.equal(beforeBadge.compactLabel, "2/3");

  const saved = logic.writeStoredCursorId(faultedBeforeRead.unread_baseline_latest_id, storage);
  assert.equal(saved, 15);
  assert.equal(logic.readStoredCursorId(storage), 15);

  const afterRead = logic.computeOpsBadgeSummary({ ...faultedBeforeRead, error_count_since: 0 });
  assert.equal(afterRead.unreadErrors, 0);
  assert.equal(afterRead.hasUnread, false);
  assert.equal(afterRead.hasFault, true);
  assert.equal(afterRead.tone, "warning");
  assert.equal(afterRead.label, "异常 2");

  const failedWithRecovery = logic.computeOpsBadgeSummary(makeHealth({
    status: "failed",
    error_count_since: 0,
    faulted_subsystems: 1,
    recovery_required_jobs: 1,
  }));
  assert.equal(failedWithRecovery.tone, "error");
  assert.equal(failedWithRecovery.squareTone, "red");
  assert.equal(failedWithRecovery.hasFault, true);
  assert.equal(failedWithRecovery.label, "异常 2");

  const degradedOfflineCore = logic.computeOpsBadgeSummary(makeHealth({
    status: "degraded",
    error_count_since: 0,
    faulted_subsystems: 0,
    recovery_required_jobs: 0,
  }));
  assert.equal(degradedOfflineCore.hasFault, true);
  assert.equal(degradedOfflineCore.label, "系统降级");
  assert.equal(degradedOfflineCore.tone, "warning");

  const unknown = logic.computeOpsBadgeSummary(null, "HTTP 503");
  assert.equal(unknown.tone, "unknown");
  assert.equal(unknown.label, "健康未知");
});

test("cursor storage helper safely handles missing, invalid, and throwing storage", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  assert.equal(logic.readStoredCursorId(createMemoryStorage()), null);
  assert.equal(logic.readStoredCursorId(createMemoryStorage({ ops_logs_read_cursor_id: "0" })), 0);
  assert.equal(logic.readStoredCursorId(createMemoryStorage({ ops_logs_read_cursor_id: "-5" })), null);
  assert.equal(logic.readStoredCursorId(createMemoryStorage({ ops_logs_read_cursor_id: "abc" })), null);
  assert.equal(logic.readStoredCursorId(createMemoryStorage({ ops_logs_read_cursor_id: "12.3" })), null);

  const brokenStorage = {
    getItem() {
      throw new Error("storage blocked");
    },
    setItem() {
      throw new Error("quota exceeded");
    },
  };
  assert.equal(logic.readStoredCursorId(brokenStorage), null);
  assert.equal(logic.writeStoredCursorId(42, brokenStorage), 42);
  assert.equal(logic.writeStoredCursorId(-1, brokenStorage), null);
});

test("job_breakaway_verified tri-state meta renders exact statuses", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const verified = logic.resolveBreakawayStatusMeta({
    status: "verified",
    core_vm_launch: "verified",
    start_runtime_svc: "not_configured",
  });
  assert.equal(verified.label, "Breakaway 已验证");
  assert.equal(verified.squareTone, "green");
  assert.match(verified.detailText, /VM启动: 已验证/);
  assert.match(verified.detailText, /SVC: 未配置/);

  const notRequired = logic.resolveBreakawayStatusMeta({
    status: "not_required",
    core_vm_launch: "not_required",
    start_runtime_svc: "not_configured",
  });
  assert.equal(notRequired.label, "无需 Breakaway");
  assert.equal(notRequired.squareTone, "gray");

  const blocked = logic.resolveBreakawayStatusMeta({
    status: "blocked",
    core_vm_launch: "blocked",
    start_runtime_svc: "blocked",
  });
  assert.equal(blocked.label, "Breakaway 受阻");
  assert.equal(blocked.squareTone, "red");
  assert.match(blocked.detailText, /VM启动: 受阻/);
  assert.match(blocked.detailText, /SVC: 受阻/);
});

test("restart whitelist matches Stage 1A and strictly forbids process restart", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  for (const name of ["preview", "runtime_window_cleanup", "notifications", "operational_events"]) {
    assert.equal(logic.isSubsystemRestartable("backend", name), true, `backend/${name} should be restartable`);
    assert.equal(logic.isSubsystemInWhitelist("backend", name), true);
  }
  for (const name of ["diagnostics", "task_center", "reconciler", "process", "unknown"]) {
    assert.equal(logic.isSubsystemRestartable("backend", name), false, `backend/${name} must not be restartable`);
    assert.equal(logic.isSubsystemInWhitelist("backend", name), false);
  }

  for (const name of [
    "control_connection",
    "command_worker",
    "proxy_command_worker",
    "diagnostics_forwarder",
    "frame_capture",
    "startup_tuning",
  ]) {
    assert.equal(logic.isSubsystemInWhitelist("core-a", name), true);
    assert.equal(logic.isSubsystemRestartable("core-a", name, true), true);
    assert.equal(logic.isSubsystemRestartable("core-a", name, false), false);
  }
  assert.equal(logic.isSubsystemInWhitelist("core-a", "process"), false);
  assert.equal(logic.isSubsystemRestartable("core-a", "process", true), false);
  assert.equal(logic.isSubsystemRestartable("core-a", "diagnostics", true), false);
});

test("ops logs search params normalize filters, clamp limit/q, and preserve cursor", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  const longQuery = "x".repeat(600);
  const params = logic.buildOpsLogsSearchParams({
    origin: "core",
    core_id: " win-01 ",
    level: "ERROR",
    subsystem: "frame_capture",
    node_id: "7",
    job_id: " job-9 ",
    q: `  ${longQuery}  `,
    aggregate: true,
    limit: 500,
    cursor: "cur_abc",
  });
  assert.equal(params.get("origin"), "core");
  assert.equal(params.get("core_id"), "win-01");
  assert.equal(params.get("level"), "ERROR");
  assert.equal(params.get("subsystem"), "frame_capture");
  assert.equal(params.get("node_id"), "7");
  assert.equal(params.get("job_id"), "job-9");
  assert.equal(params.get("q").length, 500);
  assert.equal(params.get("aggregate"), "true");
  assert.equal(params.get("limit"), "200");
  assert.equal(params.get("cursor"), "cur_abc");

  const empty = logic.buildOpsLogsSearchParams({ origin: "", level: "", q: "   ", node_id: "bad", limit: 0 });
  assert.equal(empty.get("origin"), null);
  assert.equal(empty.get("level"), null);
  assert.equal(empty.get("q"), null);
  assert.equal(empty.get("node_id"), null);
  assert.equal(empty.get("aggregate"), null);
  assert.equal(empty.get("limit"), "1");
});

test("OpsErrorBoundary isolates render crashes locally and resets cleanly", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  const { OpsErrorBoundary } = loadTsModule("features/ops/OpsErrorBoundary.tsx");

  const derived = OpsErrorBoundary.getDerivedStateFromError(new Error("boom inside ops"));
  assert.deepStrictEqual(derived, { hasError: true, message: "boom inside ops" });
  assert.deepStrictEqual(logic.computeOpsErrorBoundaryState("non-error"), {
    hasError: true,
    message: "运维模块渲染异常",
  });

  const instance = new OpsErrorBoundary({ children: "OK", resetKey: 1 });
  instance.state = derived;
  const renderedFallback = instance.render();
  assert.equal(renderedFallback.props.role, "alert");

  let nextState = null;
  instance.setState = (value) => {
    nextState = value;
    instance.state = value;
  };
  instance.props = { children: "OK", resetKey: 2 };
  instance.componentDidUpdate({ children: "OK", resetKey: 1 });
  assert.deepStrictEqual(nextState, logic.INITIAL_OPS_ERROR_BOUNDARY_STATE);
  assert.equal(instance.render(), "OK");
});

test("ops API helpers send bearer token, handle restart 409, and download zip export", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "secret-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");
  const logic = loadTsModule("features/ops/logic.ts");

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/process/restart")) {
      return {
        ok: false,
        status: 409,
        text: async () => JSON.stringify({ detail: "core process restart disabled until Stage 5 VM/SVC breakaway verification" }),
      };
    }
    if (url.includes("/restart")) {
      return { ok: true, status: 202, json: async () => ({ accepted: true, scope: "backend", component: "preview" }) };
    }
    if (url.startsWith("/ops/health")) {
      return { ok: true, status: 200, json: async () => makeHealth({ error_count_since: 2 }) };
    }
    if (url.startsWith("/ops/logs")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ items: [], next_cursor: null, total_dropped_core_events: 0 }),
      };
    }
    if (url === "/ops/diagnostics/export") {
      return {
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Disposition": 'attachment; filename="ldplayer2-diagnostics.zip"' }),
        blob: async () => new Blob(["zipdata"], { type: "application/zip" }),
      };
    }
    throw new Error(`unexpected fetch: ${url}`);
  });

  const health = await opsApi.fetchOpsHealth(0);
  assert.equal(health.error_count_since, 2);
  assert.equal(calls[0].url, "/ops/health?since_id=0");
  assert.equal(calls[0].init.headers.Authorization, "Bearer secret-token");

  const accepted = await opsApi.restartOpsSubsystem("backend", "preview", { confirm: true, reason: "  stuck  " });
  assert.deepStrictEqual(accepted, { accepted: true, scope: "backend", component: "preview" });
  assert.deepStrictEqual(JSON.parse(calls[1].init.body), { confirm: true, reason: "stuck" });

  await assert.rejects(
    () => opsApi.restartOpsSubsystem("core-1", "process", { confirm: true }),
    (err) => logic.formatOpsRestartError(err).includes("Breakaway"),
  );

  let downloaded = null;
  const result = await opsApi.exportOpsDiagnostics({ hours: 72 }, (_blob, filename) => {
    downloaded = filename;
  });
  assert.equal(result.filename, "ldplayer2-diagnostics.zip");
  assert.equal(downloaded, "ldplayer2-diagnostics.zip");

  t.mock.method(globalThis, "fetch", async () => ({
    ok: false,
    status: 503,
    text: async () => JSON.stringify({ detail: "diagnostic log storage unavailable" }),
  }));
  await assert.rejects(
    () => opsApi.exportOpsDiagnostics({ hours: 24 }),
    (err) => logic.formatOpsExportError(err).includes("暂不可用"),
  );
  await assert.rejects(
    () => opsApi.fetchOpsLogs({}),
    (err) => logic.formatOpsLogError(err).includes("暂不可用"),
  );
});

test("host_memory concurrency warnings evaluate each online core independently without summing", () => {
  const settings = loadTsModule("features/settings/logic.ts");
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const makeMem = (overrides = {}) => ({
    phys_total_mib: 32768,
    phys_avail_mib: 8192,
    phys_used_mib: 24576,
    commit_total_mib: 28000,
    commit_limit_mib: 40000,
    core_running_vms: 4,
    headroom_additional_vms: 5,
    estimated_safe_max_vms: 9,
    per_vm_budget_mib: 920,
    host_reserve_mib: 3072,
    ...overrides,
  });

  // Two online cores reporting 9 each: 9 + 9 = 18 >= 16, yet BOTH must warn independently (no cross-core sum)
  const health = makeHealth({
    cores: {
      "win-b": { online: true, subsystems: [], job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" }, host_memory: makeMem({ estimated_safe_max_vms: 12, phys_avail_mib: 10240 }) },
      "win-a": { online: true, subsystems: [], job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" }, host_memory: makeMem({ estimated_safe_max_vms: 9, phys_avail_mib: 8192 }) },
      "win-offline": { online: false, subsystems: [], job_breakaway_verified: { status: "not_required", core_vm_launch: "not_required", start_runtime_svc: "not_configured" }, host_memory: makeMem({ estimated_safe_max_vms: 2 }) },
      "win-null": { online: true, subsystems: [], job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" }, host_memory: null },
      "win-missing": { online: true, subsystems: [], job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" } },
      "win-exact": { online: true, subsystems: [], job_breakaway_verified: { status: "verified", core_vm_launch: "verified", start_runtime_svc: "not_configured" }, host_memory: makeMem({ estimated_safe_max_vms: 16 }) },
    },
  });

  const warnings = settings.findHostMemoryConcurrencyWarnings(health, 16);
  assert.deepStrictEqual(warnings.map((item) => item.coreId), ["win-a", "win-b"]);
  assert.equal(warnings[0].estimatedSafeMaxVms, 9);
  assert.equal(warnings[1].estimatedSafeMaxVms, 12);
  assert.deepStrictEqual(settings.findHostMemoryConcurrencyWarnings(health, 9), []);
  assert.deepStrictEqual(settings.findHostMemoryConcurrencyWarnings(null, 16), []);
  assert.deepStrictEqual(settings.findHostMemoryConcurrencyWarnings(undefined, 16), []);

  assert.equal(opsLogic.formatMibToGib(920), "0.9");
  assert.equal(opsLogic.formatMibToGib(16384), "16.0");
  assert.deepStrictEqual(opsLogic.resolveHostMemoryStatus(makeMem({ phys_total_mib: 1000, phys_used_mib: 500, headroom_additional_vms: 5 })), { usedPct: 50, tone: "ok" });
  assert.deepStrictEqual(opsLogic.resolveHostMemoryStatus(makeMem({ phys_total_mib: 1000, phys_used_mib: 820, headroom_additional_vms: 3 })), { usedPct: 82, tone: "warn" });
  assert.deepStrictEqual(opsLogic.resolveHostMemoryStatus(makeMem({ phys_total_mib: 1000, phys_used_mib: 910, headroom_additional_vms: 0 })), { usedPct: 91, tone: "critical" });
});
