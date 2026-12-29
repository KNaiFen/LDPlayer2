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

function makeMemoryStorage() {
  const data = new Map();
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: (key) => data.delete(key),
    clear: () => data.clear(),
  };
}

function makeCore(overrides = {}) {
  return {
    id: "win-01",
    name: "主力机",
    token: "",
    token_configured: true,
    token_fingerprint: "abc123",
    paths: {
      dnconsole: "D:\\LD\\dnconsole.exe",
      ldconsole: "D:\\LD\\ldconsole.exe",
      ldexe: "D:\\LD\\ld.exe",
      adb: "D:\\LD\\adb.exe",
      temp_folder: "D:\\LD\\temp",
      output_folder: "D:\\LD\\out",
      temp_screenshots: "D:\\LD\\shots",
    },
    global_settings: { fps: 24, audio: 1, fastplay: 1, cleanmode: 1 },
    cpu_affinity_enabled: false,
    ...overrides,
  };
}

function makeConfig(coreOverrides = {}) {
  const core = makeCore(coreOverrides);
  return {
    paths: { ...core.paths },
    cores: [core],
    console: {
      metrics_db: "data/metrics.sqlite3",
      frontend_dist: "frontend/dist",
      poll_interval_seconds: 5,
      screenshot_cache_seconds: 2,
      preview_jpeg_quality: 80,
      preview_large_max_edge: 0,
      preview_thumbnail_max_edge: 142,
      preview_thumbnail_jpeg_quality: 52,
      preview_live_max_edge: 480,
      preview_live_jpeg_quality: 65,
      preview_compression_mode: "core",
      preview_active_interval_seconds: 30,
      preview_inactive_interval_seconds: 3600,
      preview_request_spacing_seconds: 1,
      preview_history_limit: 360,
      preview_event_retention_days: 7,
      timeline_event_retention_days: 7,
      backend_auto_restart_enabled: false,
      core_auto_restart_enabled: false,
      auto_restart_debounce_seconds: 5,
      task_center_auto_run_on_backend_startup: false,
      auth_username: "admin",
      cors_origins: [],
    },
    global_settings: { fps: 24, audio: 1, fastplay: 1, cleanmode: 1 },
    runtime: {
      max_running_nodes: 16,
      screenshot_interval_seconds: 30,
      loop_interval_seconds: 2,
      idle_reset_sleep_seconds: 1,
      adb_restart_sleep_seconds: 1,
      patch_death_extra_minutes: 5,
      cooldown_minutes: 10,
      random_sleep_base_seconds: 1,
      random_sleep_extra_seconds: 1,
      min_screenshot_bytes: 1000,
    },
    click_targets: { tili_gift: [10, 20] },
    nodes: [
      {
        core_id: "win-01",
        node_id: 1,
        id: 1,
        name: "1号",
        plan_id: null,
        automation_enabled: false,
        runtime_windows: null,
      },
    ],
    hash_list: {},
    screenshot_detection: { regions: {}, rules: [] },
    scheduler: { schema_version: 2, modes: [], plans: [] },
    notifications: {
      email: {
        enabled: false,
        host: "",
        port: 465,
        username: "",
        security: "ssl",
        from_name: "",
        from_email: "",
        timeout_seconds: 10,
      },
      defaults: { recipients: [], subject_prefix: "" },
      policies: [],
    },
  };
}

test("vm_config_guard_enabled defaults to false without false dirty diff and roundtrips cleanly", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  assert.equal(settings.defaultCoreOpsConfig().vm_config_guard_enabled, false);
  const legacyConfig = makeConfig();
  const enabledConfig = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      vm_config_guard_enabled: true,
    },
  });

  const normalizedLegacy = settings.normalizeSettingsForCompare(legacyConfig);
  assert.equal(normalizedLegacy.cores[0].ops.vm_config_guard_enabled, false);
  assert.equal(
    settings.isSettingsDraftDirty(normalizedLegacy, { config: legacyConfig }),
    false,
  );

  const normalizedEnabled = settings.normalizeSettingsForCompare(enabledConfig);
  assert.equal(normalizedEnabled.cores[0].ops.vm_config_guard_enabled, true);
  assert.equal(
    settings.isSettingsDraftDirty(normalizedEnabled, { config: legacyConfig }),
    true,
  );

  const diffEntries = settings.formatSettingsDiffEntries([
    {
      path: "cores",
      before: normalizedLegacy.cores,
      after: normalizedEnabled.cores,
    },
  ]);
  assert.deepStrictEqual(diffEntries, [
    {
      key: "cores.win-01.ops.vm_config_guard_enabled",
      label: "核心 win-01 · 启动前配置守护（严格模式）",
      before: "关闭",
      after: "开启",
    },
  ]);

  const dottedEntries = settings.formatSettingsDiffEntries([
    {
      path: "cores.win-01.ops.vm_config_guard_enabled",
      before: false,
      after: true,
    },
  ]);
  assert.deepStrictEqual(dottedEntries, [
    {
      key: "cores.win-01.ops.vm_config_guard_enabled",
      label: "核心 win-01 · 启动前配置守护（严格模式）",
      before: "关闭",
      after: "开启",
    },
  ]);
});

test("formatHttpErrorMessage extracts structured 409 config_guard_* message cleanly", () => {
  const api = loadTsModule("api.ts");
  const structured409 = new api.HttpStatusError(
    409,
    JSON.stringify({ detail: { code: "config_guard_unmanaged", message: "实例 1 未纳管，请先纳管" } }),
  );
  assert.equal(api.formatHttpErrorMessage(structured409, "操作失败"), "实例 1 未纳管，请先纳管");

  const string409 = new api.HttpStatusError(409, JSON.stringify({ detail: "当前状态不允许操作" }));
  assert.equal(api.formatHttpErrorMessage(string409, "操作失败"), "当前状态不允许操作");

  const rawJson = new api.HttpStatusError(500, JSON.stringify({ detail: { foo: "bar" } }));
  assert.equal(api.formatHttpErrorMessage(rawJson, "操作失败"), "操作失败（HTTP 500）");
});

test("fetchConfigGuard and mutateConfigGuard send exact paths, queries, payloads and parse 409", async (t) => {
  const storage = makeMemoryStorage();
  storage.setItem("ldplayer2.console.auth", "test-token");
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent() {}, location: { protocol: "http:", host: "127.0.0.1:5173" } });

  const calls = [];
  mockGlobal(t, "fetch", async (url, init) => {
    calls.push({ url, init });
    if (url.includes("/actions")) {
      if (init.body.includes("reset_circuit")) {
        return new Response(
          JSON.stringify({ detail: { code: "config_guard_unsupported", message: "该 Core 不支持实例配置守护" } }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          core_id: "win-01",
          action: "enroll",
          ok: true,
          succeeded_count: 2,
          failed_count: 0,
          results: [
            { node_id: 1, ok: true, warnings: [] },
            { node_id: 2, ok: true, warnings: [] },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    return new Response(
      JSON.stringify({
        core_id: "win-01",
        online: true,
        supported: true,
        guard_enabled: true,
        applied_guard_enabled: true,
        items: [],
        counts: {
          total: 0, enrolled: 0, unmanaged: 0, healthy: 0, drifted: 0,
          corrupt: 0, missing: 0, vm_uuid_mismatch: 0, circuit_open: 0, baseline_invalid: 0,
        },
        global_config: null,
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  });

  const opsApi = loadTsModule("features/ops/api.ts");
  const opsLogic = loadTsModule("features/ops/logic.ts");

  await opsApi.fetchConfigGuard("win/01");
  assert.equal(calls[0].url, "/ops/cores/win%2F01/config-guard");
  assert.equal(calls[0].init.headers.Authorization, "Bearer test-token");

  await opsApi.fetchConfigGuard("win-01", 12);
  assert.equal(calls[1].url, "/ops/cores/win-01/config-guard?node_id=12");

  const mutated = await opsApi.mutateConfigGuard("win-01", { action: "enroll", node_ids: [1, 2] });
  assert.equal(calls[2].url, "/ops/cores/win-01/config-guard/actions");
  assert.equal(calls[2].init.method, "POST");
  assert.deepStrictEqual(JSON.parse(calls[2].init.body), { action: "enroll", node_ids: [1, 2] });
  assert.equal(mutated.succeeded_count, 2);

  await assert.rejects(
    () => opsApi.mutateConfigGuard("win-01", { action: "reset_circuit", node_ids: [1] }),
    (err) => opsLogic.formatConfigGuardError(err, "action") === "该 Core 不支持实例配置守护",
  );
});

test("config guard helpers cover banner, global backup, eligibility, filters, counts and results", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: false, supported: false, guard_enabled: true, applied_guard_enabled: null,
    }).label,
    "Core 离线",
  );
  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: true, supported: false, guard_enabled: true, applied_guard_enabled: null,
    }).label,
    "旧版 Core 不支持",
  );
  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: true, supported: true, guard_enabled: true, applied_guard_enabled: false,
    }).label,
    "已开启 · 待 Core 同步",
  );
  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: true, supported: true, guard_enabled: false, applied_guard_enabled: true,
    }).label,
    "已关闭 · 待 Core 同步",
  );
  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: true, supported: true, guard_enabled: true, applied_guard_enabled: true,
    }).label,
    "已启用",
  );
  assert.equal(
    opsLogic.resolveConfigGuardBannerMeta({
      online: true, supported: true, guard_enabled: false, applied_guard_enabled: false,
    }).label,
    "未开启",
  );

  assert.equal(
    opsLogic.resolveConfigGuardGlobalMeta({ status: "healthy", has_backup: true, backup_valid: true }).label,
    "正常（已备份）",
  );
  assert.equal(
    opsLogic.resolveConfigGuardGlobalMeta({ status: "healthy", has_backup: false, backup_valid: false }).label,
    "正常（未备份）",
  );
  assert.equal(
    opsLogic.resolveConfigGuardGlobalMeta({ status: "corrupt", has_backup: true, backup_valid: true }).label,
    "异常（已备份）",
  );
  assert.equal(
    opsLogic.resolveConfigGuardGlobalMeta({ status: "missing", has_backup: true, backup_valid: false }).label,
    "缺失（备份失效）",
  );
  assert.equal(opsLogic.resolveConfigGuardGlobalMeta(null).label, "未检测");

  const healthySummary = {
    player_name: "一区-01",
    cpu_count: 1,
    memory_size: 4096,
    resolution: "1280x720@240",
    adb_debug: 1,
    root_mode: true,
    force_landscape: true,
  };
  assert.equal(opsLogic.formatConfigGuardSpec(healthySummary), "1C · 4096M · 1280×720@240");
  assert.deepStrictEqual(opsLogic.formatConfigGuardFlags(healthySummary), ["ADB", "Root", "横屏"]);
  assert.equal(opsLogic.formatConfigGuardDiffValue(undefined, true), "缺失");
  assert.equal(opsLogic.formatConfigGuardDiffValue(false), "false");
  assert.equal(opsLogic.formatConfigGuardDiffValue({ width: 1280, height: 720 }), "{\"width\":1280,\"height\":720}");

  const items = [
    { status: "healthy", enrolled: true, current_summary: healthySummary },
    { status: "drifted", enrolled: true, current_summary: healthySummary },
    { status: "corrupt", enrolled: true, current_summary: null },
    { status: "missing", enrolled: true, current_summary: null },
    { status: "vm_uuid_mismatch", enrolled: true, current_summary: healthySummary },
    { status: "circuit_open", enrolled: true, current_summary: healthySummary },
    { status: "baseline_invalid", enrolled: true, current_summary: healthySummary },
    { status: "unmanaged", enrolled: false, current_summary: healthySummary },
    { status: "unmanaged", enrolled: false, current_summary: null },
  ];

  const counts = opsLogic.computeConfigGuardCounts(items);
  assert.equal(counts.total, 9);
  assert.equal(counts.enrolled, 7);
  assert.equal(opsLogic.configGuardAttentionCount(counts), 5);
  assert.equal(items.filter((item) => opsLogic.matchesConfigGuardFilter(item, "attention")).length, 5);
  assert.equal(items.filter((item) => opsLogic.canEnrollConfigGuardItem(item)).length, 2);
  assert.equal(items.filter((item) => opsLogic.canAdoptConfigGuardItem(item)).length, 3);
  assert.equal(items.filter((item) => opsLogic.canRestoreConfigGuardItem(item)).length, 4);
  assert.equal(items.filter((item) => opsLogic.canResetCircuitConfigGuardItem(item)).length, 1);
  assert.equal(items.filter((item) => opsLogic.canUnenrollConfigGuardItem(item)).length, 7);

  const partial = opsLogic.summarizeConfigGuardActionResult({
    core_id: "win-01",
    action: "enroll",
    ok: false,
    succeeded_count: 2,
    failed_count: 1,
    results: [
      { node_id: 1, ok: true },
      { node_id: 2, ok: true },
      { node_id: 3, ok: false, error: "配置文件为空" },
    ],
  });
  assert.equal(partial.tone, "warning");
  assert.match(partial.text, /成功 2 台，失败 1 台/);
  assert.deepStrictEqual(partial.failures, [{ node_id: 3, reason: "配置文件为空" }]);
});

test("event and timeline formatters render Chinese copy for all config guard actions", () => {
  const formatters = loadTsModule("features/events/formatters.ts");

  assert.equal(formatters.nodeEventSourceText("core"), "核心");
  assert.equal(formatters.nodeEventKindText("config_guard_restored"), "配置已恢复");
  assert.equal(formatters.nodeEventKindText("config_guard_blocked_unmanaged"), "配置守护拦截");
  assert.equal(formatters.nodeEventKindText("config_guard_restore_failed"), "配置恢复失败");
  assert.equal(formatters.nodeEventKindText("config_guard_circuit_open"), "配置守护熔断");

  const restoredText = formatters.operationalEventDisplayText({
    id: 1,
    created_at: "2026-12-25T00:00:00Z",
    category: "node",
    action: "config_guard_restored",
    severity: "warning",
    core_id: "win-01",
    node_id: 5,
    node_key: "win-01:5",
    message: "已恢复实例 5 的配置",
    payload: {
      source: "core",
      reason: "semantic_drift",
      changed_keys: [
        "advancedSettings.cpuCount",
        "advancedSettings.memorySize",
        "basicSettings.rootMode",
        "basicSettings.adbDebug",
        "statusSettings.playerName",
      ],
    },
  });
  assert.match(restoredText, /节点 win-01:5 配置已自动恢复/);
  assert.match(restoredText, /原因 配置漂移/);
  assert.match(restoredText, /变动 5 项：advancedSettings\.cpuCount/);
  assert.match(restoredText, /…/);

  const blockedText = formatters.operationalEventDisplayText({
    id: 2,
    created_at: "2026-12-25T00:00:00Z",
    category: "node",
    action: "config_guard_blocked_unmanaged",
    severity: "warning",
    core_id: "win-01",
    node_id: 6,
    node_key: "win-01:6",
    message: "实例 6 未纳管，请先纳管",
    payload: { source: "core", reason: "unmanaged" },
  });
  assert.match(blockedText, /节点 win-01:6 启动被配置守护拦截（原因 未纳管）/);

  const failText = formatters.operationalEventDisplayText({
    id: 3,
    created_at: "2026-12-25T00:00:00Z",
    category: "node",
    action: "config_guard_restore_failed",
    severity: "critical",
    core_id: "win-01",
    node_id: 7,
    node_key: "win-01:7",
    message: "实例 7 配置守护失败：实例仍在运行，拒绝覆盖配置",
    payload: { source: "core" },
  });
  assert.match(failText, /节点 win-01:7 配置恢复失败/);
  assert.match(failText, /实例仍在运行，拒绝覆盖配置/);

  const circuitText = formatters.operationalEventDisplayText({
    id: 4,
    created_at: "2026-12-25T00:00:00Z",
    category: "node",
    action: "config_guard_circuit_open",
    severity: "critical",
    core_id: "win-01",
    node_id: 8,
    node_key: "win-01:8",
    message: "实例 8 连续两次恢复后再次损坏，配置守护已熔断",
    payload: { source: "core", reason: "corrupt" },
  });
  assert.match(circuitText, /节点 win-01:8 配置守护已熔断（原因 配置损坏）/);

  const opsActions = [
    ["config_guard_enroll", "纳入监管"],
    ["config_guard_adopt", "接纳新基线"],
    ["config_guard_restore", "恢复基线"],
    ["config_guard_unenroll", "移出监管"],
    ["config_guard_reset_circuit", "解除熔断"],
  ];
  for (const [action, label] of opsActions) {
    const text = formatters.operationalEventDisplayText({
      id: 10,
      created_at: "2026-12-25T00:00:00Z",
      category: "ops",
      action,
      severity: "info",
      core_id: "win-01",
      node_id: null,
      node_key: null,
      message: `配置守护 ${action}`,
      payload: { succeeded_node_ids: [1, 2], failed_count: 1 },
    });
    assert.ok(text.includes(label), `${action} should include ${label}, got: ${text}`);
    assert.match(text, /成功 2 项，失败 1 项/);
  }

  const timelineRestored = formatters.nodeTimelineEventDisplayText({
    id: "operational:9",
    created_at: "2026-12-25T00:00:00Z",
    source: "core",
    kind: "config_guard_restored",
    severity: "warning",
    label: "配置已恢复",
    message: "已恢复实例 5 的配置",
    timeline_kind: null,
    payload: { reason: "manual", changed_keys: ["basicSettings.rootMode"] },
  });
  assert.match(timelineRestored, /手动恢复/);
  assert.match(timelineRestored, /变动 1 项：basicSettings\.rootMode/);
});

test("config guard blocks restoring running instances and shows circuit_open item.error", () => {
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const opsLogic = loadTsModule("features/ops/logic.ts");

  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "drifted", running: false }), true);
  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "drifted", running: null }), true);
  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "drifted", running: true }), false);
  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "circuit_open", running: true }), false);
  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "corrupt", running: true }), false);
  assert.equal(opsLogic.canRestoreConfigGuardItem({ enrolled: true, status: "missing", running: true }), false);

  assert.equal(opsLogic.isConfigGuardRestoreBlockedByRunning({ enrolled: true, status: "drifted", running: true }), true);
  assert.equal(opsLogic.isConfigGuardRestoreBlockedByRunning({ enrolled: true, status: "drifted", running: false }), false);
  assert.equal(opsLogic.isConfigGuardRestoreBlockedByRunning({ enrolled: true, status: "healthy", running: true }), false);
  assert.equal(opsLogic.isConfigGuardRestoreBlockedByRunning({ enrolled: false, status: "unmanaged", running: true }), false);

  const sectionSrc = readFileSync(path.resolve(__dirname, "../src/features/ops/ConfigGuardSection.tsx"), "utf8");
  assert.match(sectionSrc, /isConfigGuardRestoreBlockedByRunning/);
  assert.match(sectionSrc, /需先停机后再恢复/);
  assert.match(sectionSrc, /ops-cg-circuit-meta/);
  assert.match(sectionSrc, /ops-cg-error-detail/);

  const sharedSrc = readFileSync(path.resolve(__dirname, "../src/features/ops/ConfigGuardShared.tsx"), "utf8");
  assert.match(sharedSrc, /item\.running !== true/);
  assert.match(sharedSrc, /已排除以下运行中实例（需先停机后再恢复）/);
});

test("config guard runtime config edit helpers, API payload and event formatter work cleanly", async (t) => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const opsApi = loadTsModule("features/ops/api.ts");
  const formatters = loadTsModule("features/events/formatters.ts");

  const summary = {
    player_name: "节点1",
    cpu_count: 2,
    memory_size: 4096,
    resolution: "1280x720@240",
    adb_debug: 1,
    root_mode: true,
    force_landscape: true,
  };

  assert.equal(opsLogic.canEditConfigGuardItem({ status: "healthy", running: false, current_summary: summary }), true);
  assert.equal(opsLogic.canEditConfigGuardItem({ status: "unmanaged", running: false, current_summary: summary }), true);
  assert.equal(opsLogic.canEditConfigGuardItem({ status: "healthy", running: true, current_summary: summary }), false);
  assert.equal(opsLogic.canEditConfigGuardItem({ status: "drifted", running: false, current_summary: summary }), false);
  assert.equal(opsLogic.canEditConfigGuardItem({ status: "corrupt", running: false, current_summary: null }), false);
  assert.equal(opsLogic.isConfigGuardEditBlockedByRunning({ status: "healthy", running: true, current_summary: summary }), true);
  assert.equal(opsLogic.isConfigGuardEditBlockedByRunning({ status: "drifted", running: true, current_summary: summary }), false);
  assert.match(opsLogic.getConfigGuardEditBlockReason({ status: "healthy", running: true, current_summary: summary }), /运行中/);
  assert.match(opsLogic.getConfigGuardEditBlockReason({ status: "drifted", running: false, current_summary: summary }), /已漂移/);

  const hints = opsLogic.summarizeSelectedVmConfigValues([
    {
      current_summary: summary,
      current_config: {
        cpu_count: 2,
        memory_size: 2048,
        resolution: { width: 1280, height: 720 },
        resolution_dpi: 240,
        root_mode: true,
        force_landscape: true,
        auto_rotate: false,
        lock_window: true,
        adb_debug: 1,
      },
    },
    {
      current_summary: { ...summary, cpu_count: 4, memory_size: 4096 },
      current_config: {
        cpu_count: 4,
        memory_size: 4096,
        resolution: { width: 1280, height: 720 },
        resolution_dpi: 240,
        root_mode: false,
        force_landscape: true,
        auto_rotate: false,
        lock_window: true,
        adb_debug: 1,
      },
    },
  ]);
  assert.equal(hints.cpuText, "多值 (2–4 核)");
  assert.equal(hints.memoryText, "多值 (2048–4096 MB)");
  assert.equal(hints.resolutionText, "1280×720");
  assert.equal(hints.rootText, "多值");
  assert.equal(hints.forceLandscapeText, "开启");
  assert.equal(hints.autoRotateText, "关闭");
  assert.equal(hints.lockWindowText, "开启");
  assert.equal(hints.adbDebugText, "本地 (1)");

  const built = opsLogic.buildVmConfigPatch({
    ...hints.initialDraft,
    cpuEnabled: true,
    cpuCount: "2",
    memoryEnabled: true,
    memorySize: "3072",
    resolutionEnabled: true,
    resolutionWidth: "960",
    resolutionHeight: "540",
    dpiEnabled: true,
    resolutionDpi: "160",
    rootMode: "on",
    adbDebug: "2",
  });
  assert.deepStrictEqual(built.errors, []);
  assert.deepStrictEqual(built.patch, {
    cpu_count: 2,
    memory_size: 3072,
    resolution: { width: 960, height: 540 },
    resolution_dpi: 160,
    root_mode: true,
    adb_debug: 2,
  });
  assert.equal(built.summaryLines.length, 6);

  const invalidBuilt = opsLogic.buildVmConfigPatch({
    ...hints.initialDraft,
    cpuEnabled: true,
    cpuCount: "0",
    memoryEnabled: true,
    memorySize: "128",
  });
  assert.equal(invalidBuilt.errors.length, 2);

  const storage = makeMemoryStorage();
  storage.setItem("ldplayer2.console.auth", "test-token");
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent() {}, location: { protocol: "http:", host: "127.0.0.1:5173" } });
  const calls = [];
  mockGlobal(t, "fetch", async (url, init) => {
    calls.push({ url, init });
    return new Response(
      JSON.stringify({
        core_id: "win-01",
        action: "update_config",
        ok: true,
        succeeded_count: 2,
        failed_count: 0,
        results: [
          { node_id: 1, ok: true, changed_keys: ["advancedSettings.memorySize"] },
          { node_id: 2, ok: true, changed_keys: [] },
        ],
      }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  });

  const result = await opsApi.mutateConfigGuard("win-01", {
    action: "update_config",
    node_ids: [1, 2],
    config_patch: { memory_size: 3072, cpu_count: 2 },
  });
  assert.equal(calls[0].url, "/ops/cores/win-01/config-guard/actions");
  assert.deepStrictEqual(JSON.parse(calls[0].init.body), {
    action: "update_config",
    node_ids: [1, 2],
    config_patch: { memory_size: 3072, cpu_count: 2 },
  });
  const summarized = opsLogic.summarizeConfigGuardActionResult(result);
  assert.equal(summarized.tone, "success");
  assert.match(summarized.text, /已更新 1 台，另有 1 台原配置已一致/);

  const eventText = formatters.operationalEventDisplayText({
    id: 99,
    created_at: "2026-12-27T00:00:00Z",
    category: "ops",
    action: "config_guard_update_config",
    severity: "info",
    core_id: "win-01",
    node_id: null,
    node_key: null,
    message: "配置守护 update_config",
    payload: { succeeded_node_ids: [1, 2], failed_count: 0, changed_keys: ["cpu_count", "memory_size"] },
  });
  assert.match(eventText, /修改实例运行配置/);
  assert.match(eventText, /cpu_count、memory_size/);
});

test("vm manager helpers support single-VM rename, safe remove guards, filtering, and tab deduplication", () => {
  const { readFileSync } = require("node:fs");
  const path = require("node:path");
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const renameBuilt = opsLogic.buildVmConfigPatch({
    playerNameEnabled: true,
    playerName: "大号-10",
    cpuEnabled: false,
    cpuCount: "2",
    memoryEnabled: false,
    memorySize: "2048",
    resolutionEnabled: false,
    resolutionWidth: "1280",
    resolutionHeight: "720",
    dpiEnabled: false,
    resolutionDpi: "240",
    rootMode: "keep",
    forceLandscape: "keep",
    autoRotate: "keep",
    lockWindow: "keep",
    adbDebug: "keep",
  });
  assert.deepStrictEqual(renameBuilt.errors, []);
  assert.deepStrictEqual(renameBuilt.patch, { player_name: "大号-10" });

  const badRename = opsLogic.buildVmConfigPatch({
    playerNameEnabled: true,
    playerName: "bad/name",
    cpuEnabled: false,
    cpuCount: "2",
    memoryEnabled: false,
    memorySize: "2048",
    resolutionEnabled: false,
    resolutionWidth: "1280",
    resolutionHeight: "720",
    dpiEnabled: false,
    resolutionDpi: "240",
    rootMode: "keep",
    forceLandscape: "keep",
    autoRotate: "keep",
    lockWindow: "keep",
    adbDebug: "keep",
  });
  assert.equal(badRename.errors.length, 1);

  assert.equal(opsLogic.canRemoveVmItem({ node_id: 0, running: false }), false);
  assert.match(opsLogic.getVmRemoveBlockReason({ node_id: 0, running: false }), /0 号基础虚拟机/);
  assert.equal(opsLogic.canRemoveVmItem({ node_id: 5, running: true }), false);
  assert.match(opsLogic.getVmRemoveBlockReason({ node_id: 5, running: true }), /停机/);
  assert.equal(opsLogic.canRemoveVmItem({ node_id: 5, running: false, config_exists: false, status: "missing" }), false);
  assert.match(opsLogic.getVmRemoveBlockReason({ node_id: 5, running: false, config_exists: false, status: "missing" }), /缺失/);
  assert.equal(opsLogic.canRemoveVmItem({ node_id: 5, running: false, config_exists: true, status: "healthy" }), true);

  const removePayload = opsLogic.buildVmRemovePayload({
    coreId: "Core_1",
    nodeIds: [0, 9, 5, 9],
    autoUnregisterNodes: true,
  });
  assert.equal(removePayload.kind, "vm_remove");
  assert.deepStrictEqual(removePayload.core_ids, ["Core_1"]);
  assert.deepStrictEqual(removePayload.params, { node_ids: [5, 9], auto_unregister_nodes: true });

  const tplItem = { node_id: 0, configured_in_ldp: false, running: false, ldp_name: null, current_summary: { player_name: "模板机" }, summary: null };
  const ldpItem = { node_id: 10, configured_in_ldp: true, running: true, ldp_name: "十号机", current_summary: { player_name: "leidian10" }, summary: null };
  assert.equal(opsLogic.matchesVmManagerFilter(tplItem, "unregistered", "模板"), true);
  assert.equal(opsLogic.matchesVmManagerFilter(tplItem, "ldp", ""), false);
  assert.equal(opsLogic.matchesVmManagerFilter(ldpItem, "running", "十号"), true);
  assert.equal(opsLogic.matchesVmManagerFilter(ldpItem, "stopped", ""), false);

  const scriptSrc = readFileSync(path.resolve(__dirname, "../src/features/ops/ScriptConfigTab.tsx"), "utf8");
  assert.doesNotMatch(scriptSrc, /vm_clone_batch/);
  assert.doesNotMatch(scriptSrc, /从模板机新建节点/);

  const cgSrc = readFileSync(path.resolve(__dirname, "../src/features/ops/ConfigGuardSection.tsx"), "utf8");
  assert.doesNotMatch(cgSrc, /ConfigGuardEditModal/);

  const vmSrc = readFileSync(path.resolve(__dirname, "../src/features/ops/VmManagerTab.tsx"), "utf8");
  assert.match(vmSrc, /ConfigGuardEditModal/);
  assert.match(vmSrc, /buildVmCloneBatchPayload/);
  assert.match(vmSrc, /buildQuickBatchVmClonePayload/);
  assert.match(vmSrc, /批量复制/);
  assert.match(vmSrc, /hasBatchVmCloneIdPlaceholder/);
  assert.match(vmSrc, /hasBatchVmCloneNumberPlaceholder/);
  assert.match(vmSrc, /LDP 节点名称模板/);
  assert.match(vmSrc, /mode === "batch"\s*\?\s*isBatchInputValid/);
  assert.match(vmSrc, /buildVmRemovePayload/);
});
