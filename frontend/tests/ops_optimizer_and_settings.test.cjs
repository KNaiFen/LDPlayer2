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

test("cores[].ops roundtrips completely and preserves disk_compact_schedule", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  const fullOps = {
    toolkit_dir: "  D:\\Tools\\ld5_kit  ",
    hide_window_enabled: true,
    graceful_shutdown_enabled: true,
    maintenance_concurrency: 2,
    performance_mode: {
      enabled: true,
      etc_to_bc: true,
      downsample_format: "r11g11b10f",
      skip_minimized_present: true,
      tune_running: true,
      allow_third_party_layers: false,
      affinity_mode: "ccd",
      hidden_active_fps: 12,
      hidden_idle_fps: 6,
      hidden_idle_delay_ms: 3000,
    },
    disk_compact_schedule: {
      enabled: true,
      interval_days: 14,
      window_start: "03:30",
      window_end: "06:00",
      drain_timeout_minutes: 60,
      target_node_ids: [0, 3, 7],
      min_savings_mib: 128,
      repair_duplicate_gte: false,
      repair_ext4: true,
      keep_backup: false,
      compress_system: true,
    },
  };

  const normalized = settings.normalizeSettingsForCompare(makeConfig({ ops: fullOps }));
  assert.equal(normalized.cores[0].ops.toolkit_dir, "D:\\Tools\\ld5_kit");
  assert.equal(normalized.cores[0].ops.hide_window_enabled, true);
  assert.equal(normalized.cores[0].ops.graceful_shutdown_enabled, true);
  assert.equal(normalized.cores[0].ops.maintenance_concurrency, 2);
  assert.deepStrictEqual(normalized.cores[0].ops.performance_mode, fullOps.performance_mode);
  assert.deepStrictEqual(normalized.cores[0].ops.disk_compact_schedule, fullOps.disk_compact_schedule);

  const legacy = settings.normalizeSettingsForCompare(makeConfig({
    global_settings: { fps: 75, audio: 0, fastplay: 1, cleanmode: 0 },
  }));
  assert.deepStrictEqual(legacy.cores[0].ops, settings.defaultCoreOpsConfig());
  assert.equal(legacy.cores[0].global_settings.fps, 75);
  assert.deepStrictEqual(settings.validateSettingsDraft(legacy, ["quick", "normal"]), []);

  const maxConcurrency = makeConfig({
    ops: { ...settings.defaultCoreOpsConfig(), maintenance_concurrency: 12 },
  });
  assert.deepStrictEqual(settings.validateSettingsDraft(maxConcurrency, ["quick", "normal"]), []);

  const badConcurrency = makeConfig({
    ops: { ...settings.defaultCoreOpsConfig(), maintenance_concurrency: 13 },
  });
  assert.ok(
    settings.validateSettingsDraft(badConcurrency, ["quick", "normal"])
      .some((msg) => msg.includes("1 到 12")),
  );

  const badFormat = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      performance_mode: {
        ...settings.defaultPerformanceModeConfig(),
        downsample_format: "bogus",
      },
    },
  });
  assert.ok(
    settings.validateSettingsDraft(badFormat, ["quick", "normal"])
      .some((msg) => msg.includes("降采样格式")),
  );

  // Legacy performance_mode missing the 4 new fields gets safe defaults
  const legacyPerfConfig = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      performance_mode: {
        enabled: true,
        etc_to_bc: true,
        downsample_format: "16f",
        skip_minimized_present: false,
        tune_running: true,
        allow_third_party_layers: false,
      },
    },
  });
  const normalizedLegacyPerf = settings.normalizeSettingsForCompare(legacyPerfConfig);
  assert.equal(normalizedLegacyPerf.cores[0].ops.performance_mode.affinity_mode, "none");
  assert.equal(normalizedLegacyPerf.cores[0].ops.performance_mode.hidden_active_fps, 0);
  assert.equal(normalizedLegacyPerf.cores[0].ops.performance_mode.hidden_idle_fps, 0);
  assert.equal(normalizedLegacyPerf.cores[0].ops.performance_mode.hidden_idle_delay_ms, 3000);
});

test("hidden dynamic FPS presets map cleanly and validate affinity/range/idle<=active", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  assert.equal(
    settings.resolveHiddenFpsPreset({ hidden_active_fps: 0, hidden_idle_fps: 0, hidden_idle_delay_ms: 3000 }),
    "off",
  );
  assert.equal(
    settings.resolveHiddenFpsPreset({ hidden_active_fps: 12, hidden_idle_fps: 6, hidden_idle_delay_ms: 3000 }),
    "afk_recommended",
  );
  assert.equal(
    settings.resolveHiddenFpsPreset({ hidden_active_fps: 12, hidden_idle_fps: 12, hidden_idle_delay_ms: 3000 }),
    "fixed_12",
  );
  assert.equal(
    settings.resolveHiddenFpsPreset({ hidden_active_fps: 15, hidden_idle_fps: 6, hidden_idle_delay_ms: 3000 }),
    "custom",
  );
  assert.equal(
    settings.resolveHiddenFpsPreset({ hidden_active_fps: 0, hidden_idle_fps: 0, hidden_idle_delay_ms: 5000 }),
    "custom",
  );

  assert.deepStrictEqual(settings.applyHiddenFpsPreset("off"), {
    hidden_active_fps: 0,
    hidden_idle_fps: 0,
    hidden_idle_delay_ms: 3000,
  });
  assert.deepStrictEqual(settings.applyHiddenFpsPreset("afk_recommended"), {
    hidden_active_fps: 12,
    hidden_idle_fps: 6,
    hidden_idle_delay_ms: 3000,
  });
  assert.deepStrictEqual(settings.applyHiddenFpsPreset("fixed_12"), {
    hidden_active_fps: 12,
    hidden_idle_fps: 12,
    hidden_idle_delay_ms: 3000,
  });
  assert.equal(settings.applyHiddenFpsPreset("custom"), null);

  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: "standard",
        hide_window_enabled: false,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 12, hidden_idle_fps: 6 },
      },
    }),
    true,
  );
  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: "hidden",
        hide_window_enabled: true,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 12, hidden_idle_fps: 6 },
      },
    }),
    false,
  );
  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: "headless",
        hide_window_enabled: false,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 12, hidden_idle_fps: 6 },
      },
    }),
    false,
  );
  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: "standard",
        hide_window_enabled: false,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 0, hidden_idle_fps: 0 },
      },
    }),
    false,
  );
  // Legacy object without launch_mode falls back to hide_window_enabled
  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: undefined,
        hide_window_enabled: true,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 12, hidden_idle_fps: 6 },
      },
    }),
    false,
  );
  assert.equal(
    settings.shouldShowHiddenFpsRequiresHideWarning({
      ops: {
        ...settings.defaultCoreOpsConfig(),
        launch_mode: undefined,
        hide_window_enabled: false,
        performance_mode: { ...settings.defaultPerformanceModeConfig(), hidden_active_fps: 12, hidden_idle_fps: 6 },
      },
    }),
    true,
  );

  // idle > active validation
  const badIdle = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      performance_mode: {
        ...settings.defaultPerformanceModeConfig(),
        hidden_active_fps: 12,
        hidden_idle_fps: 18,
        hidden_idle_delay_ms: 3000,
      },
    },
  });
  assert.ok(
    settings.validateSettingsDraft(badIdle, ["quick", "normal"])
      .some((msg) => msg.includes("静置帧率") && msg.includes("不能大于活跃帧率")),
  );

  // out-of-range delay, FPS, and invalid affinity_mode
  const badBounds = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      performance_mode: {
        ...settings.defaultPerformanceModeConfig(),
        affinity_mode: "invalid",
        hidden_active_fps: 61,
        hidden_idle_fps: -1,
        hidden_idle_delay_ms: 60001,
      },
    },
  });
  const boundErrors = settings.validateSettingsDraft(badBounds, ["quick", "normal"]);
  assert.ok(boundErrors.some((msg) => msg.includes("亲和模式")));
  assert.ok(boundErrors.some((msg) => msg.includes("活跃帧率")));
  assert.ok(boundErrors.some((msg) => msg.includes("静置帧率")));
  assert.ok(boundErrors.some((msg) => msg.includes("静置延时")));

  // idle > 0 with active === 0 is allowed by contract (only check when both > 0)
  const idleOnly = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      performance_mode: {
        ...settings.defaultPerformanceModeConfig(),
        hidden_active_fps: 0,
        hidden_idle_fps: 6,
        hidden_idle_delay_ms: 3000,
      },
    },
  });
  assert.deepStrictEqual(settings.validateSettingsDraft(idleOnly, ["quick", "normal"]), []);
});

test("chinese emulator switches map bidirectionally with 0/1 integers", () => {
  const settings = loadTsModule("features/settings/logic.ts");
  assert.equal(settings.globalFlagToBool(0), false);
  assert.equal(settings.globalFlagToBool(1), true);
  assert.equal(settings.boolToGlobalFlag(false), 0);
  assert.equal(settings.boolToGlobalFlag(true), 1);
});

test("CPU affinity yellow warning boundary and verbatim copy match spec", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  assert.equal(
    settings.CPU_AFFINITY_HIGH_FPS_WARNING,
    "高帧率下绑单核会导致渲染与 vCPU 抢核漏槽，默认推荐关闭，仅 12–24 FPS 纯挂机经实测有效再开。",
  );

  const perfOff = settings.defaultCoreOpsConfig();
  const perfOn = {
    ...perfOff,
    performance_mode: { ...perfOff.performance_mode, enabled: true },
  };

  assert.equal(settings.shouldShowAffinityWarning({ global_settings: { fps: 12, audio: 0, fastplay: 0, cleanmode: 0 }, ops: perfOff }), false);
  assert.equal(settings.shouldShowAffinityWarning({ global_settings: { fps: 24, audio: 0, fastplay: 0, cleanmode: 0 }, ops: perfOff }), false);
  assert.equal(settings.shouldShowAffinityWarning({ global_settings: { fps: 25, audio: 0, fastplay: 0, cleanmode: 0 }, ops: perfOff }), true);
  assert.equal(settings.shouldShowAffinityWarning({ global_settings: { fps: 24, audio: 0, fastplay: 0, cleanmode: 0 }, ops: perfOn }), true);
  assert.equal(settings.shouldShowAffinityWarning({ global_settings: { fps: 60, audio: 0, fastplay: 0, cleanmode: 0 }, ops: perfOn }), true);
});

test("pending_runtime_switch and runtime_switch_jobs parse numeric and object instances", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  const parsed = settings.parsePendingRuntimeSwitch({
    pending_runtime_switch: [
      {
        core_id: "win-01",
        running_instances: [{ node_id: 2, android_started: true }, 0, { node_id: 2 }],
        target_enabled: true,
        options: {
          etc_to_bc: true,
          downsample_format: "16f",
          skip_minimized_present: true,
          tune_running: false,
          allow_third_party_layers: false,
        },
      },
      {
        core_id: "win-02",
        running_instances: [1],
        target_enabled: false,
        options: {
          etc_to_bc: false,
          downsample_format: "r11g11b10f",
          skip_minimized_present: false,
          tune_running: true,
          allow_third_party_layers: false,
          affinity_mode: "pcore",
          hidden_active_fps: 12,
          hidden_idle_fps: 6,
          hidden_idle_delay_ms: 4000,
        },
      },
    ],
  });
  assert.ok(parsed);
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].core_id, "win-01");
  assert.equal(parsed[0].options.affinity_mode, "none");
  assert.equal(parsed[0].options.hidden_active_fps, 0);
  assert.equal(parsed[0].options.hidden_idle_fps, 0);
  assert.equal(parsed[0].options.hidden_idle_delay_ms, 3000);
  assert.equal(parsed[1].options.affinity_mode, "pcore");
  assert.equal(parsed[1].options.hidden_active_fps, 12);
  assert.equal(parsed[1].options.hidden_idle_fps, 6);
  assert.equal(parsed[1].options.hidden_idle_delay_ms, 4000);
  assert.deepStrictEqual(settings.extractPendingRuntimeSwitchInstances(parsed[0].running_instances), [0, 2]);
  assert.equal(settings.parsePendingRuntimeSwitch({ config: {} }), null);
  assert.deepStrictEqual(settings.parseRuntimeSwitchJobs({ runtime_switch_jobs: ["job-1", "job-2"] }), ["job-1", "job-2"]);
  assert.equal(settings.parseRuntimeSwitchJobs({ config: {} }), null);
});

test("probe check tones degrade COM mismatch cleanly and flag Python < 3.12", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const comDegraded = {
    ok: false,
    toolkit_configured: true,
    bundle_version: "1.0.0",
    protocol_version: 1,
    disk_tx_protocol_version: 2,
    python_version: "3.12.7",
    python_version_ok: true,
    com_baseline_matched: false,
    job_breakaway_verified: "verified",
    checks: [
      { name: "com_baseline", ok: false, reason: "COM 基线不匹配" },
      { name: "pending_recovery", ok: true, manifests: ["vmdk_tx/a.json"] },
    ],
    features: { runtime_vulkan: { available: false, reason: "COM 基线不匹配" } },
    verified_runtime_mode: "stock",
    active_service: null,
    running_instances: [],
    pending_recovery: ["vmdk_tx/a.json"],
  };

  assert.equal(opsLogic.resolveProbeCheckTone(comDegraded.checks[0], comDegraded), "warn");
  assert.equal(opsLogic.resolveProbeCheckTone(comDegraded.checks[1], comDegraded), "warn");
  assert.equal(opsLogic.resolveProbeSummaryTone(comDegraded), "warn");
  assert.match(opsLogic.formatProbeCheckNote(comDegraded.checks[0]), /回退原版模式/);

  const badPython = {
    ...comDegraded,
    python_version: "3.11.9",
    python_version_ok: false,
    com_baseline_matched: true,
    checks: [{ name: "python", ok: false, version: "3.11.9", reason: "工具包需要 Python 3.12 或以上" }],
  };
  assert.equal(opsLogic.resolveProbeCheckTone(badPython.checks[0], badPython), "fail");
  assert.equal(opsLogic.resolveProbeSummaryTone(badPython), "fail");
  assert.match(opsLogic.formatProbeCheckNote(badPython.checks[0]), /3\.11\.9/);
  assert.equal(opsLogic.resolveVerifiedRuntimeModeMeta("vulkan").label, "Vulkan v3 隔离");
  assert.equal(opsLogic.resolveVerifiedRuntimeModeMeta("stock").label, "原版 WGL");
  assert.equal(opsLogic.resolveVerifiedRuntimeModeMeta("conflict").label, "模式冲突");
  assert.equal(opsLogic.resolveVerifiedRuntimeModeMeta("unknown").label, "未知");
  assert.equal(opsLogic.PROBE_FEATURE_LABELS.headless_broker, "纯无头管家 (2026.12.5)");
  assert.equal(opsLogic.PROBE_FEATURE_LABELS.host_ram_inspector, "宿主物理内存拆解");
});

test("core process restart gate enforces feature flag, online, breakaway, and ownership", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");
  const verifiedProbe = { status: "verified", core_vm_launch: "verified", start_runtime_svc: "verified" };
  const notRequiredProbe = { status: "not_required", core_vm_launch: "not_required", start_runtime_svc: "not_configured" };

  assert.equal(
    opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: false }, {
      online: true, job_breakaway_verified: verifiedProbe, unknown_running_vms: false,
    }).visible,
    false,
  );
  assert.deepStrictEqual(
    opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
      online: true, job_breakaway_verified: verifiedProbe, unknown_running_vms: false,
    }),
    { visible: true, allowed: true, reason: "" },
  );
  assert.equal(
    opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
      online: true, job_breakaway_verified: notRequiredProbe, unknown_running_vms: false,
    }).allowed,
    true,
  );
  const offline = opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
    online: false, job_breakaway_verified: verifiedProbe, unknown_running_vms: false,
  });
  assert.equal(offline.visible, true);
  assert.equal(offline.allowed, false);
  assert.match(offline.reason, /离线/);

  const vmBlocked = opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
    online: true,
    job_breakaway_verified: { status: "blocked", core_vm_launch: "blocked", start_runtime_svc: "verified" },
    unknown_running_vms: false,
  });
  assert.equal(vmBlocked.allowed, false);
  assert.match(vmBlocked.reason, /Breakaway/);

  const svcBlocked = opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
    online: true,
    job_breakaway_verified: { status: "blocked", core_vm_launch: "verified", start_runtime_svc: "blocked" },
    unknown_running_vms: false,
  });
  assert.equal(svcBlocked.allowed, false);
  assert.match(svcBlocked.reason, /SVC/);

  const unknownVmTrue = opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
    online: true, job_breakaway_verified: verifiedProbe, unknown_running_vms: true,
  });
  assert.equal(unknownVmTrue.allowed, false);
  assert.match(unknownVmTrue.reason, /归属不明/);

  const unknownVmNull = opsLogic.evaluateCoreProcessRestart({ core_process_restart_enabled: true }, {
    online: true, job_breakaway_verified: verifiedProbe, unknown_running_vms: null,
  });
  assert.equal(unknownVmNull.allowed, false);
  assert.match(unknownVmNull.reason, /尚未确认/);
});

test("optimizer payload builders omit mode/mode_override and respect action schemas", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const perfPayload = opsLogic.buildPerformanceModeSwitchPayload({
    core_id: "win-01",
    running_instances: [0],
    target_enabled: true,
    options: {
      etc_to_bc: true,
      downsample_format: "16f",
      skip_minimized_present: true,
      tune_running: true,
      allow_third_party_layers: false,
      affinity_mode: "ccd",
      hidden_active_fps: 12,
      hidden_idle_fps: 6,
      hidden_idle_delay_ms: 3000,
    },
  });
  assert.equal(perfPayload.kind, "performance_mode_switch");
  assert.deepStrictEqual(perfPayload.core_ids, ["win-01"]);
  assert.equal("mode" in perfPayload, false);
  assert.equal("mode_override" in perfPayload, false);
  assert.equal("enabled" in perfPayload.params.options, false);
  assert.equal(perfPayload.params.target_enabled, true);
  assert.equal(perfPayload.params.options.affinity_mode, "ccd");
  assert.equal(perfPayload.params.options.hidden_active_fps, 12);
  assert.equal(perfPayload.params.options.hidden_idle_fps, 6);
  assert.equal(perfPayload.params.options.hidden_idle_delay_ms, 3000);

  const adblockPayload = opsLogic.buildHostAdblockPayload({ coreId: "win-01", action: "restore" });
  assert.deepStrictEqual(adblockPayload, {
    kind: "host_adblock",
    core_ids: ["win-01"],
    params: { action: "restore" },
  });

  const trimApply = opsLogic.buildGuestTrimPayload({
    targets: [{ core_id: "win-01", node_id: 0 }, { core_id: "win-01", node_id: 2 }],
    action: "apply",
    tier: 2,
    stopUnusedDaemons: true,
    disableAudioHal: true,
    immersiveStatusBar: true,
    maintenanceConcurrency: 3,
  });
  assert.deepStrictEqual(trimApply, {
    kind: "guest_trim",
    targets: [{ core_id: "win-01", node_id: 0 }, { core_id: "win-01", node_id: 2 }],
    params: {
      action: "apply",
      tier: 2,
      stop_unused_daemons: true,
      disable_audio_hal: true,
      immersive_status_bar: true,
      maintenance_concurrency: 3,
    },
  });

  const trimRestore = opsLogic.buildGuestTrimPayload({
    targets: [{ core_id: "win-01", node_id: 0 }],
    action: "restore",
    tier: 3,
    stopUnusedDaemons: true,
    disableAudioHal: true,
    immersiveStatusBar: true,
  });
  assert.deepStrictEqual(trimRestore, {
    kind: "guest_trim",
    targets: [{ core_id: "win-01", node_id: 0 }],
    params: { action: "restore" },
  });
  assert.equal("tier" in trimRestore.params, false);
  assert.equal("stop_unused_daemons" in trimRestore.params, false);
  assert.equal("disable_audio_hal" in trimRestore.params, false);
  assert.equal("immersive_status_bar" in trimRestore.params, false);

  const trimAudit = opsLogic.buildGuestTrimPayload({
    targets: [{ core_id: "win-01", node_id: 1 }],
    action: "audit",
    tier: 3,
    stopUnusedDaemons: true,
    disableAudioHal: true,
    immersiveStatusBar: true,
  });
  assert.equal("stop_unused_daemons" in trimAudit.params, false);
  assert.equal("disable_audio_hal" in trimAudit.params, false);
  assert.equal("immersive_status_bar" in trimAudit.params, false);

  const trimReenforce = opsLogic.buildGuestTrimPayload({
    targets: [{ core_id: "win-01", node_id: 1 }],
    action: "reenforce",
    tier: 3,
    stopUnusedDaemons: true,
    disableAudioHal: true,
    immersiveStatusBar: true,
  });
  assert.equal(trimReenforce.params.stop_unused_daemons, true);
  assert.equal("disable_audio_hal" in trimReenforce.params, false);
  assert.equal("immersive_status_bar" in trimReenforce.params, false);
});

test("stage 3C mappings, adblock normalization, conflicts, and guest_trim summary", () => {
  const opsLogic = loadTsModule("features/ops/logic.ts");

  assert.equal(opsLogic.BACKEND_RESTARTABLE_SUBSYSTEMS.has("ops_service"), true);
  assert.equal(opsLogic.resolveSubsystemDisplayName("ops_service"), "运维调度服务");
  for (const [kind, label] of [
    ["performance_mode_switch", "性能模式切换"],
    ["guest_trim", "客机裁剪"],
    ["host_adblock", "宿主机去广告"],
  ]) {
    assert.ok(opsLogic.OPS_KNOWN_JOB_KINDS.includes(kind));
    assert.equal(opsLogic.resolveOpsKindLabel(kind), label);
  }

  const rule = opsLogic.normalizeFirewallRule({
    Name: "LD5_AdBlock_dnplayer_Out",
    ExpectedProgram: "D:\\LD\\dnplayer.exe",
    Program: ["D:\\LD\\dnplayer.exe"],
    Exists: true,
    ProgramMatched: true,
    Enabled: true,
    Direction: "Outbound",
    Action: "Block",
    Match: true,
  });
  assert.equal(rule.name, "LD5_AdBlock_dnplayer_Out");
  assert.equal(rule.match, true);
  assert.equal(rule.direction, "Outbound");

  const conflicts = opsLogic.extractAdblockConflicts({
    ok: false,
    error_code: "adblock_config_conflict",
    data: { conflicts: [{ key: "showBroadScreen", current_json: "true", applied_json: "false" }] },
  });
  assert.deepStrictEqual(conflicts, [
    { key: "showBroadScreen", present: undefined, current_json: "true", applied_json: "false" },
  ]);

  const summary = opsLogic.summarizeLatestGuestTrimByNode([
    {
      id: "job-old",
      kind: "guest_trim",
      params: { action: "audit", tier: 3 },
      created_at: "2026-12-22T01:00:00Z",
      finished_at: "2026-12-22T01:01:00Z",
      items: [{
        id: "i1", target_key: "win-01:0", state: "succeeded", updated_at: "2026-12-22T01:01:00Z",
        finished_at: "2026-12-22T01:01:00Z", error_message: null,
      }],
    },
    {
      id: "job-new",
      kind: "guest_trim",
      params: { action: "apply", tier: 2 },
      created_at: "2026-12-22T02:00:00Z",
      finished_at: "2026-12-22T02:02:00Z",
      items: [{
        id: "i2", target_key: "win-01:0", state: "succeeded", updated_at: "2026-12-22T02:02:00Z",
        finished_at: "2026-12-22T02:02:00Z", error_message: null,
      }],
    },
  ]);
  assert.equal(summary["win-01:0"].jobId, "job-new");
  assert.equal(summary["win-01:0"].action, "apply");
  assert.equal(summary["win-01:0"].tier, 2);
});

test("launch_mode syncs legacy hide_window_enabled cleanly in both directions", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  const legacyTrue = settings.normalizeCoreOps({ hide_window_enabled: true });
  assert.equal(legacyTrue.launch_mode, "hidden");
  assert.equal(legacyTrue.hide_window_enabled, true);

  const legacyFalse = settings.normalizeCoreOps({ hide_window_enabled: false });
  assert.equal(legacyFalse.launch_mode, "standard");
  assert.equal(legacyFalse.hide_window_enabled, false);

  const explicitHeadless = settings.normalizeCoreOps({ launch_mode: "headless", hide_window_enabled: true });
  assert.equal(explicitHeadless.launch_mode, "headless");
  assert.equal(explicitHeadless.hide_window_enabled, false);

  const explicitStandard = settings.normalizeCoreOps({ launch_mode: "standard", hide_window_enabled: true });
  assert.equal(explicitStandard.launch_mode, "standard");
  assert.equal(explicitStandard.hide_window_enabled, false);

  const explicitHidden = settings.normalizeCoreOps({ launch_mode: "hidden", hide_window_enabled: false });
  assert.equal(explicitHidden.launch_mode, "hidden");
  assert.equal(explicitHidden.hide_window_enabled, true);

  const invalidLaunchMode = makeConfig({
    ops: { ...settings.defaultCoreOpsConfig(), launch_mode: "invalid_mode" },
  });
  assert.ok(
    settings.validateSettingsDraft(invalidLaunchMode, ["quick", "normal"])
      .some((msg) => msg.includes("启动形态")),
  );
});

test("BootFlowConfig defaults, normalization, bounds validation, and combo warnings match contract", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  const defaults = settings.defaultBootFlowConfig();
  assert.deepStrictEqual(defaults, {
    mode: "record",
    proxy_enabled: true,
    proxy_package: "com.github.shadowsocks",
    proxy_connect_mode: "quick_toggle",
    proxy_tap_x: 0,
    proxy_tap_y: 0,
    proxy_verify_vpn: true,
    proxy_timeout_seconds: 20,
    executor_enabled: true,
    executor_package: "com.xxexecutor.app",
    executor_ready_delay_seconds: 3,
    game_package: "com.tanyu.cjhwy",
    game_activity: "",
    game_wait_mode: "delay",
    game_wait_seconds: 15,
    game_ready_region: "",
    game_ready_hashes: [],
    game_ready_max_distance: 10,
    game_ready_timeout_seconds: 45,
    game_ready_fallback_start: true,
    script_trigger_mode: "executor_intent",
    script_auto_confirm_ui: true,
    script_tap_steps: [],
    guest_memory_trim_enabled: false,
  });

  // Normalization trims strings, deduplicates hashes, and coerces invalid enums safely
  const normalized = settings.normalizeBootFlowConfig({
    mode: "managed",
    proxy_package: "  com.github.shadowsocks  ",
    proxy_connect_mode: "bogus",
    game_activity: "  .MainActivity  ",
    game_ready_hashes: ["  h1 ", "h2", "h1", "", 42],
    script_tap_steps: [{ x: 100, y: 200, delay_ms: 500 }, "bad"],
  });
  assert.equal(normalized.mode, "managed");
  assert.equal(normalized.proxy_package, "com.github.shadowsocks");
  assert.equal(normalized.proxy_connect_mode, "quick_toggle");
  assert.equal(normalized.game_activity, ".MainActivity");
  assert.deepStrictEqual(normalized.game_ready_hashes, ["h1", "h2"]);
  assert.deepStrictEqual(normalized.script_tap_steps, [{ x: 100, y: 200, delay_ms: 500 }]);

  // Valid managed config with screen_match and tap_sequence passes draft validation
  const validConfig = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      launch_mode: "headless",
      toolkit_dir: "D:\\Tools\\ld5_kit",
      performance_mode: { ...settings.defaultPerformanceModeConfig(), enabled: true },
      boot_flow: {
        ...defaults,
        mode: "managed",
        game_wait_mode: "screen_match",
        game_ready_region: "lobby",
        game_ready_hashes: ["lobby_ok"],
        script_trigger_mode: "tap_sequence",
        script_tap_steps: [{ x: 120, y: 340, delay_ms: 800 }],
      },
    },
  });
  validConfig.screenshot_detection = { regions: { lobby: [0, 0, 100, 100] }, rules: [] };
  validConfig.hash_list = { lobby_ok: "0".repeat(64) };
  assert.deepStrictEqual(settings.validateSettingsDraft(validConfig, ["quick", "normal"]), []);

  // Invalid package names and activity
  const badPkgErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    proxy_package: "not a package",
    executor_package: "singleword",
    game_wait_mode: "screen_match",
    game_package: "",
    game_activity: "bad activity;",
  });
  assert.ok(badPkgErrors.some((msg) => msg.includes("代理包名")));
  assert.ok(badPkgErrors.some((msg) => msg.includes("执行器包名")));
  assert.ok(badPkgErrors.some((msg) => msg.includes("游戏包名")));
  assert.ok(badPkgErrors.some((msg) => msg.includes("Activity")));

  // executor_intent requires executor_package even if executor_enabled is false
  const intentRequiresExecutorErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    executor_enabled: false,
    executor_package: "",
    script_trigger_mode: "executor_intent",
  });
  assert.ok(intentRequiresExecutorErrors.some((msg) => msg.includes("执行器包名")));

  // Disabled proxy/executor + tap_sequence + delay allows empty packages; numeric segment package is valid
  const disabledPkgsErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    proxy_enabled: false,
    proxy_package: "",
    executor_enabled: false,
    executor_package: "",
    game_package: "",
    game_wait_mode: "delay",
    script_trigger_mode: "tap_sequence",
    script_tap_steps: [{ x: 100, y: 200, delay_ms: 1000 }],
  });
  assert.deepStrictEqual(disabledPkgsErrors, []);
  assert.deepStrictEqual(settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    game_package: "com.360.app",
  }), []);

  // Numeric bounds (including 4096 / 30000 / 16 hashes / length caps)
  const badBoundsErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    proxy_tap_x: 4097,
    proxy_tap_y: 1.5,
    proxy_timeout_seconds: 2,
    executor_ready_delay_seconds: 61,
    game_wait_seconds: 181,
    game_ready_max_distance: 65,
    game_ready_timeout_seconds: 4,
    game_ready_hashes: Array.from({ length: 17 }, (_, i) => `h${i}`),
    game_activity: "A".repeat(193),
    script_tap_steps: [{ x: 4097, y: 0, delay_ms: 30001 }],
  });
  assert.ok(badBoundsErrors.some((msg) => msg.includes("代理点击 X")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("代理点击 Y")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("代理连接超时")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("最多 16 项")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("Activity")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("第 1 步 X")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("第 1 步延迟")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("执行器预热等待")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("游戏定时等待")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("汉明距离")));
  assert.ok(badBoundsErrors.some((msg) => msg.includes("游戏就绪识别超时")));

  // screen_match missing region/hash and unknown references
  const missingMatchErrors = settings.validateBootFlowConfig(
    { ...defaults, mode: "managed", game_wait_mode: "screen_match", game_ready_region: "", game_ready_hashes: [] },
    { regions: { lobby: [0, 0, 100, 100] }, hashList: { lobby_ok: "0".repeat(64) } },
  );
  assert.ok(missingMatchErrors.some((msg) => msg.includes("识别区域")));
  assert.ok(missingMatchErrors.some((msg) => msg.includes("目标 Hash")));

  const missingRefErrors = settings.validateBootFlowConfig(
    {
      ...defaults,
      mode: "managed",
      game_wait_mode: "screen_match",
      game_ready_region: "deleted_region",
      game_ready_hashes: ["deleted_hash"],
    },
    { regions: { lobby: [0, 0, 100, 100] }, hashList: { lobby_ok: "0".repeat(64) } },
  );
  assert.ok(missingRefErrors.some((msg) => msg.includes("识别区域不存在")));
  assert.ok(missingRefErrors.some((msg) => msg.includes("目标 Hash 不存在")));

  // tap_sequence empty and > 8 steps
  const emptyTapErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    script_trigger_mode: "tap_sequence",
    script_tap_steps: [],
  });
  assert.ok(emptyTapErrors.some((msg) => msg.includes("至少需要添加 1 个点击步骤")));

  const tooManySteps = Array.from({ length: 9 }, () => ({ x: 1, y: 2, delay_ms: 100 }));
  const overflowTapErrors = settings.validateBootFlowConfig({
    ...defaults,
    mode: "managed",
    script_trigger_mode: "tap_sequence",
    script_tap_steps: tooManySteps,
  });
  assert.ok(overflowTapErrors.some((msg) => msg.includes("最多 8 步")));

  // Combo warnings (all 3 cases + clean cases)
  const basePerfOff = settings.defaultPerformanceModeConfig();
  const basePerfOn = { ...basePerfOff, enabled: true };

  const headlessBareWarnings = settings.findBootFlowWarnings({
    launch_mode: "headless",
    toolkit_dir: "  ",
    performance_mode: basePerfOff,
    boot_flow: { ...defaults, mode: "record" },
  });
  assert.deepStrictEqual(
    headlessBareWarnings.map((item) => item.code),
    ["headless_requires_perf_and_toolkit", "headless_record_ignored"],
  );

  const headlessCleanWarnings = settings.findBootFlowWarnings({
    launch_mode: "headless",
    toolkit_dir: "D:\\Tools\\ld5_kit",
    performance_mode: basePerfOn,
    boot_flow: { ...defaults, mode: "managed" },
  });
  assert.deepStrictEqual(headlessCleanWarnings, []);

  for (const mode of ["standard", "hidden"]) {
    const windowManagedWarnings = settings.findBootFlowWarnings({
      launch_mode: mode,
      toolkit_dir: "",
      performance_mode: basePerfOff,
      boot_flow: { ...defaults, mode: "managed" },
    });
    assert.deepStrictEqual(
      windowManagedWarnings.map((item) => item.code),
      ["window_mode_with_managed_flow"],
    );
  }

  const hiddenRecordWarnings = settings.findBootFlowWarnings({
    launch_mode: "hidden",
    toolkit_dir: "",
    performance_mode: basePerfOff,
    boot_flow: { ...defaults, mode: "record" },
  });
  assert.deepStrictEqual(hiddenRecordWarnings, []);
});

test("probeOpsCore and fetchOpsCoreAdblock send authenticated requests", async (t) => {
  mockGlobal(t, "localStorage", {
    getItem: (k) => (k === "ldplayer2.console.auth" ? "tok-5b" : null),
    setItem: () => undefined,
    removeItem: () => undefined,
  });
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  });

  await opsApi.probeOpsCore("win-01");
  await opsApi.fetchOpsCoreAdblock("win-01");
  assert.equal(calls[0].url, "/ops/cores/win-01/probe");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers.Authorization, "Bearer tok-5b");
  assert.equal(calls[1].url, "/ops/cores/win-01/adblock");
  assert.equal(calls[1].init.headers.Authorization, "Bearer tok-5b");
});

test("pending_runtime_switch and performance_mode_switch pass sibling target_launch_mode and detect mixed edits", () => {
  const settings = loadTsModule("features/settings/logic.ts");
  const opsLogic = loadTsModule("features/ops/logic.ts");

  const parsed = settings.parsePendingRuntimeSwitch({
    pending_runtime_switch: [
      {
        core_id: "win-01",
        running_instances: [0],
        target_enabled: false,
        target_launch_mode: "hidden",
        options: { downsample_format: "16f" },
      },
      {
        core_id: "win-02",
        running_instances: [1],
        target_enabled: false,
        target_launch_mode: "bogus",
        options: { downsample_format: "16f" },
      },
    ],
  });
  assert.equal(parsed[0].target_launch_mode, "hidden");
  assert.equal("target_launch_mode" in parsed[1], false);

  const payload = opsLogic.buildPerformanceModeSwitchPayload(parsed[0]);
  assert.equal(payload.params.target_launch_mode, "hidden");
  assert.equal("target_launch_mode" in payload.params.options, false);

  const payloadWithoutMode = opsLogic.buildPerformanceModeSwitchPayload(parsed[1]);
  assert.equal("target_launch_mode" in payloadWithoutMode.params, false);
  assert.equal("target_launch_mode" in payloadWithoutMode.params.options, false);

  const savedConfig = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      launch_mode: "headless",
      hide_window_enabled: false,
      performance_mode: { ...settings.defaultPerformanceModeConfig(), enabled: true },
    },
  });
  const pureSwitchDraft = makeConfig({
    ops: {
      ...settings.defaultCoreOpsConfig(),
      launch_mode: "hidden",
      hide_window_enabled: true,
      performance_mode: { ...settings.defaultPerformanceModeConfig(), enabled: false },
    },
  });
  const enriched = settings.enrichPendingRuntimeSwitchWithDraft(
    [{ core_id: "win-01", running_instances: [0], target_enabled: false, options: settings.defaultPerformanceModeConfig() }],
    pureSwitchDraft,
    savedConfig,
  );
  assert.equal(enriched[0].target_launch_mode, "hidden");
  assert.equal(settings.hasNonPerformanceSwitchChanges(pureSwitchDraft, savedConfig, enriched), false);

  const mixedDraft = JSON.parse(JSON.stringify(pureSwitchDraft));
  mixedDraft.runtime.max_running_nodes = 24;
  assert.equal(settings.hasNonPerformanceSwitchChanges(mixedDraft, savedConfig, enriched), true);
  assert.equal(settings.hasNonPerformanceSwitchChanges(mixedDraft, savedConfig), true);
  assert.equal(settings.hasNonPerformanceSwitchChanges(pureSwitchDraft, savedConfig), false);
});

test("runtime restart/memory guard defaults, validation boundaries, and diff labels", () => {
  const settings = loadTsModule("features/settings/logic.ts");

  // Legacy config omitting all 4 new fields gets safe defaults without dirtying draft.
  const legacyConfig = makeConfig();
  const normalized = settings.normalizeSettingsForCompare(legacyConfig);
  assert.equal(normalized.runtime.max_auto_reboots_per_run, 2);
  assert.equal(normalized.runtime.host_memory_guard_min_avail_mib, 3584);
  assert.equal(normalized.runtime.host_memory_guard_resume_hysteresis_mib, 1024);
  assert.equal(normalized.runtime.host_memory_guard_per_vm_reserve_mib, 1331);
  assert.equal(settings.isSettingsDraftDirty(normalized, { config: legacyConfig }), false);
  assert.deepStrictEqual(settings.validateSettingsDraft(legacyConfig, ["quick", "normal"]), []);
  assert.deepStrictEqual(settings.validateSettingsDraft(normalized, ["quick", "normal"]), []);

  // patch_death_extra_minutes = 0 is valid; negative is rejected.
  const zeroPatch = settings.cloneSettingsConfig(normalized);
  zeroPatch.runtime.patch_death_extra_minutes = 0;
  assert.deepStrictEqual(settings.validateSettingsDraft(zeroPatch, ["quick", "normal"]), []);
  const negativePatch = settings.cloneSettingsConfig(normalized);
  negativePatch.runtime.patch_death_extra_minutes = -1;
  assert.ok(
    settings.validateSettingsDraft(negativePatch, ["quick", "normal"])
      .some((msg) => msg.includes("补丁额外超时（分钟）") && msg.includes(">= 0")),
  );

  // max_auto_reboots_per_run accepts 1..10 integers and rejects 0, 11, float, NaN.
  for (const okValue of [1, 2, 10]) {
    const candidate = settings.cloneSettingsConfig(normalized);
    candidate.runtime.max_auto_reboots_per_run = okValue;
    assert.deepStrictEqual(settings.validateSettingsDraft(candidate, ["quick", "normal"]), []);
  }
  for (const badValue of [0, 11, 2.5, Number.NaN]) {
    const candidate = settings.cloneSettingsConfig(normalized);
    candidate.runtime.max_auto_reboots_per_run = badValue;
    assert.ok(
      settings.validateSettingsDraft(candidate, ["quick", "normal"])
        .some((msg) => msg.includes("单轮自动重启上限（次）") && msg.includes("1 到 10")),
      `expected rejection for max_auto_reboots_per_run=${String(badValue)}`,
    );
  }

  // host_memory_guard_* accept 0 and positive integers; reject negative, float, NaN.
  const guardKeys = [
    ["host_memory_guard_min_avail_mib", "内存护栏触发阈值（MiB，0=关闭）"],
    ["host_memory_guard_resume_hysteresis_mib", "内存护栏恢复迟滞（MiB）"],
    ["host_memory_guard_per_vm_reserve_mib", "单台启动预留预算（MiB）"],
  ];
  for (const [key, label] of guardKeys) {
    const zeroCandidate = settings.cloneSettingsConfig(normalized);
    zeroCandidate.runtime[key] = 0;
    assert.deepStrictEqual(settings.validateSettingsDraft(zeroCandidate, ["quick", "normal"]), []);
    for (const badValue of [-1, 12.5, Number.NaN]) {
      const badCandidate = settings.cloneSettingsConfig(normalized);
      badCandidate.runtime[key] = badValue;
      assert.ok(
        settings.validateSettingsDraft(badCandidate, ["quick", "normal"])
          .some((msg) => msg.includes(label) && msg.includes(">= 0")),
        `expected rejection for ${key}=${String(badValue)}`,
      );
    }
  }

  // stripTransientSettings fills missing or NaN new fields with finite defaults for PUT payload.
  const partialForSave = makeConfig();
  partialForSave.runtime.host_memory_guard_min_avail_mib = Number.NaN;
  const payload = settings.stripTransientSettings(partialForSave);
  assert.equal(payload.runtime.max_auto_reboots_per_run, 2);
  assert.equal(payload.runtime.host_memory_guard_min_avail_mib, 3584);
  assert.equal(payload.runtime.host_memory_guard_resume_hysteresis_mib, 1024);
  assert.equal(payload.runtime.host_memory_guard_per_vm_reserve_mib, 1331);
  for (const value of Object.values(payload.runtime)) {
    assert.ok(typeof value === "number" && Number.isFinite(value));
  }

  // RuntimeSettingsSection renders relaxed min=0, 1..10 range, defaults, and tabular hints.
  const React = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const { RuntimeSettingsSection } = loadTsModule("features/settings/GeneralSettingsSections.tsx");
  const html = renderToStaticMarkup(React.createElement(RuntimeSettingsSection, {
    runtime: legacyConfig.runtime,
    onChange: () => {},
  }));
  assert.match(html, /重启与内存护栏/);
  assert.match(html, /单轮自动重启上限（次）.*min="1" max="10" value="2"/);
  assert.match(html, /补丁额外超时（分钟）.*min="0" value="5"/);
  assert.match(html, /迟滞恢复 4608 MiB · 放行需 ≥ 4915 MiB（含预扣）/);
  assert.match(html, /约 1\.3 GiB\/台/);
  assert.match(html, /tabular-nums/);

  const hysteresisHigherHtml = renderToStaticMarkup(React.createElement(RuntimeSettingsSection, {
    runtime: { ...normalized.runtime, host_memory_guard_resume_hysteresis_mib: 1536 },
    onChange: () => {},
  }));
  assert.match(hysteresisHigherHtml, /恢复阈值 5120 MiB（触发 \+ 迟滞）/);

  const disabledGuardHtml = renderToStaticMarkup(React.createElement(RuntimeSettingsSection, {
    runtime: { ...normalized.runtime, host_memory_guard_min_avail_mib: 0 },
    onChange: () => {},
  }));
  assert.match(disabledGuardHtml, /0 = 关闭内存护栏/);

  // Diff labels for runtime.* fields.
  assert.equal(
    settings.formatSettingsDiffPathLabel("runtime.max_auto_reboots_per_run"),
    "运行参数 · 单轮自动重启上限（次）",
  );
  assert.equal(
    settings.formatSettingsDiffPathLabel("runtime.host_memory_guard_min_avail_mib"),
    "运行参数 · 内存护栏触发阈值（MiB）",
  );
});

test("scheduler memory guard notice stays hidden when healthy and renders paused, stale, and blocked states", () => {
  const React = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const dashboardLogic = loadTsModule("features/dashboard/logic.ts");
  const { SchedulerPreviewPanel } = loadTsModule("features/dashboard/SchedulerPreviewPanel.tsx");
  const formatters = loadTsModule("features/events/formatters.ts");

  const basePreview = {
    ok: true,
    generated_at: "2026-12-26T12:00:00Z",
    scenario: "current",
    active_windows: [],
    capacity: { max_running_nodes: 16, running_nodes: 8, available_slots: 8 },
    running_nodes: [],
    launch_queue: [],
    eligible_nodes: [],
    blocked_nodes: [],
    notes: [],
  };

  // No pressure and no host_memory_low blocked nodes -> notice is completely absent.
  const healthyPreview = {
    ...basePreview,
    memory_pressure_cores: {
      "win-01": {
        paused: false,
        stale: false,
        phys_avail_mib: 12000,
        pending_reserve_mib: 0,
        effective_avail_mib: 12000,
        min_avail_mib: 3584,
        resume_avail_mib: 4608,
        per_vm_reserve_mib: 1331,
      },
    },
  };
  assert.equal(dashboardLogic.resolveSchedulerMemoryGuardNotice(healthyPreview), null);
  const healthyHtml = renderToStaticMarkup(React.createElement(SchedulerPreviewPanel, {
    preview: healthyPreview,
    mode: "candidates",
  }));
  assert.doesNotMatch(healthyHtml, /scheduler-memory-guard-notice/);

  // Guard disabled (min_avail_mib <= 0) must not emit stale/paused alerts.
  const disabledGuardPreview = {
    ...basePreview,
    memory_pressure_cores: {
      "win-01": {
        paused: false,
        stale: true,
        phys_avail_mib: null,
        pending_reserve_mib: 0,
        effective_avail_mib: null,
        min_avail_mib: 0,
        resume_avail_mib: 0,
        per_vm_reserve_mib: 1331,
      },
    },
  };
  assert.equal(dashboardLogic.resolveSchedulerMemoryGuardNotice(disabledGuardPreview), null);

  // Paused core with pending reserve renders core ID, effective avail, trigger and effective release target.
  const pausedPreview = {
    ...basePreview,
    blocked_nodes: [
      {
        core_id: "win-01",
        node_id: 3,
        node_key: "win-01:3",
        name: "3号",
        reason: "host_memory_low",
        detail: "有效可用 2900 MiB，低于触发阈值 3584 MiB",
      },
    ],
    memory_pressure_cores: {
      "win-01": {
        paused: true,
        stale: false,
        phys_avail_mib: 4231,
        pending_reserve_mib: 1331,
        effective_avail_mib: 2900,
        min_avail_mib: 3584,
        resume_avail_mib: 4608,
        per_vm_reserve_mib: 1331,
      },
    },
  };
  const pausedHtml = renderToStaticMarkup(React.createElement(SchedulerPreviewPanel, {
    preview: pausedPreview,
    mode: "candidates",
  }));
  assert.match(pausedHtml, /宿主机内存护栏已暂停新开/);
  assert.match(pausedHtml, /受阻 1 节点/);
  assert.match(pausedHtml, /win-01/);
  assert.match(pausedHtml, /有效可用 2900 MiB（含预留 1331 MiB） \/ 触发 3584 MiB · 恢复需 ≥ 4915 MiB（迟滞 4608 \/ 含单台预扣 4915 MiB）/);

  // Paused core where hysteresis already exceeds min + per_vm_reserve keeps concise resume label.
  const pausedConciseNotice = dashboardLogic.resolveSchedulerMemoryGuardNotice({
    ...basePreview,
    memory_pressure_cores: {
      "win-01": {
        paused: true,
        stale: false,
        phys_avail_mib: 3000,
        pending_reserve_mib: 0,
        effective_avail_mib: 3000,
        min_avail_mib: 3584,
        resume_avail_mib: 5120,
        per_vm_reserve_mib: 1331,
      },
    },
  });
  assert.ok(pausedConciseNotice);
  assert.equal(
    pausedConciseNotice.cores[0].summaryText,
    "有效可用 3000 MiB / 触发 3584 MiB · 恢复 5120 MiB",
  );

  // Stale + paused core with enabled guard shows both stale hint and effective release target.
  const pausedAndStaleNotice = dashboardLogic.resolveSchedulerMemoryGuardNotice({
    ...basePreview,
    memory_pressure_cores: {
      "win-02": {
        paused: true,
        stale: true,
        phys_avail_mib: 3100,
        pending_reserve_mib: 0,
        effective_avail_mib: 3100,
        min_avail_mib: 3584,
        resume_avail_mib: 4608,
        per_vm_reserve_mib: 1331,
      },
    },
  });
  assert.ok(pausedAndStaleNotice);
  assert.equal(pausedAndStaleNotice.title, "宿主机内存护栏已暂停新开");
  assert.equal(
    pausedAndStaleNotice.cores[0].summaryText,
    "样本过期暂缓新开（有效可用 3100 MiB / 触发 3584 MiB · 恢复需 ≥ 4915 MiB（迟滞 4608 / 含单台预扣 4915 MiB））",
  );

  // Stale-only core renders explicit stale hint.
  const stalePreview = {
    ...basePreview,
    memory_pressure_cores: {
      "win-02": {
        paused: false,
        stale: true,
        phys_avail_mib: null,
        pending_reserve_mib: 0,
        effective_avail_mib: null,
        min_avail_mib: 3584,
        resume_avail_mib: 4608,
        per_vm_reserve_mib: 1331,
      },
    },
  };
  const staleHtml = renderToStaticMarkup(React.createElement(SchedulerPreviewPanel, {
    preview: stalePreview,
    mode: "candidates",
  }));
  assert.match(staleHtml, /宿主机内存样本过期暂缓新开/);
  assert.match(staleHtml, /win-02/);
  assert.match(staleHtml, /样本过期暂缓新开/);

  // Legacy blocked_nodes with host_memory_low but no memory_pressure_cores still shows notice.
  const blockedOnlyPreview = {
    ...basePreview,
    blocked_nodes: [
      {
        core_id: "win-03",
        node_id: 5,
        node_key: "win-03:5",
        name: "5号",
        reason: "host_memory_low",
        detail: "核心内存紧张暂缓启动",
      },
    ],
  };
  const blockedOnlyNotice = dashboardLogic.resolveSchedulerMemoryGuardNotice(blockedOnlyPreview);
  assert.ok(blockedOnlyNotice);
  assert.equal(blockedOnlyNotice.blockedCount, 1);
  assert.match(blockedOnlyNotice.blockedDetail, /win-03：核心内存紧张暂缓启动/);

  // Reason and operational event label mappings.
  assert.equal(dashboardLogic.schedulerBlockedReasonText("host_memory_low"), "宿主机可用内存不足");
  assert.equal(dashboardLogic.schedulerBlockedReasonText("scheduler_relaunch_limit_reached"), "意外停机补拉已达上限");
  assert.match(
    formatters.operationalEventDisplayText({
      id: 1,
      created_at: "2026-12-26T12:00:00Z",
      category: "scheduler",
      severity: "warning",
      core_id: "win-01",
      node_id: null,
      node_key: null,
      action: "host_memory_guard_paused",
      message: "paused",
      payload: {},
    }),
    /核心 win-01 内存护栏已暂停新开/,
  );
  assert.match(
    formatters.operationalEventDisplayText({
      id: 2,
      created_at: "2026-12-26T12:05:00Z",
      category: "scheduler",
      severity: "info",
      core_id: "win-01",
      node_id: null,
      node_key: null,
      action: "host_memory_guard_resumed",
      message: "resumed",
      payload: {},
    }),
    /核心 win-01 内存护栏已恢复放行/,
  );
  assert.match(
    formatters.operationalEventDisplayText({
      id: 3,
      created_at: "2026-12-26T12:06:00Z",
      category: "core",
      severity: "warning",
      core_id: "win-01",
      node_id: null,
      node_key: null,
      action: "core_mass_drop_detected",
      message: "mass drop",
      payload: {},
    }),
    /核心 win-01 检测到多台实例集中掉线/,
  );
  assert.match(
    formatters.operationalEventDisplayText({
      id: 4,
      created_at: "2026-12-26T12:07:00Z",
      category: "node",
      severity: "warning",
      core_id: "win-01",
      node_id: 2,
      node_key: "win-01:2",
      action: "scheduler_relaunch_limit_reached",
      message: "limit reached",
      payload: { reason: "scheduler_relaunch_limit_reached" },
    }),
    /节点 win-01:2 意外停机补拉已达上限（原因 意外停机补拉已达上限）/,
  );
});
