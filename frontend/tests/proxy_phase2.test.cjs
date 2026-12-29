const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadTsModule } = require("./ts-loader.cjs");

test("operationalEventDisplayText formats all 13 proxy events with safe egress fallback and privacy masking", () => {
  const { operationalEventDisplayText } = loadTsModule("features/events/formatters.ts");

  const cases = [
    ["gateway_error", { core_id: "Core_1", gateway_state: "error" }, "核心 Core_1 代理网关异常"],
    ["gateway_recovered", { core_id: "Core_1", gateway_state: "running" }, "核心 Core_1 代理网关已恢复"],
    ["gateway_offline", { core_id: "Core_1", gateway_state: "offline" }, "核心 Core_1 代理网关已离线"],
    ["gateway_online", { core_id: "Core_1", gateway_state: "running" }, "核心 Core_1 代理网关已上线"],
    ["monitor_degraded", { core_id: "Core_1" }, "核心 Core_1 出口监控已降级"],
    ["monitor_recovered", { core_id: "Core_1" }, "核心 Core_1 出口监控已恢复"],
    ["egress_auto_disabled", { core_id: "Core_1", egress_id: "exit_a", egress_name: "HK-1" }, "核心 Core_1 出口 HK-1 已自动禁用"],
    ["egress_auto_recovered", { core_id: "Core_1", egress_id: "exit_a", egress_name: "HK-1" }, "核心 Core_1 出口 HK-1 已自动恢复"],
    ["egress_manual_disabled", { core_id: "Core_1", egress_id: "exit_a", egress_name: "HK-1" }, "核心 Core_1 出口 HK-1 已手工禁用"],
    ["egress_manual_released", { core_id: "Core_1", egress_id: "exit_a", egress_name: "HK-1" }, "核心 Core_1 出口 HK-1 已解除禁用"],
    ["ddns_failed", { core_id: "Core_1" }, "核心 Core_1 DDNS 同步失败"],
    ["ddns_recovered", { core_id: "Core_1" }, "核心 Core_1 DDNS 同步已恢复"],
    ["gateway_restart_requested", { core_id: "Core_1" }, "核心 Core_1 已请求热重启代理网关"],
  ];

  for (const [action, payload, expected] of cases) {
    const text = operationalEventDisplayText({
      id: 1,
      created_at: "2026-12-18T10:00:00Z",
      category: "proxy",
      severity: "info",
      core_id: "Core_1",
      node_id: null,
      node_key: null,
      action,
      message: `proxy ${action} on Core Core_1`,
      payload,
    });
    assert.equal(text, expected);
  }

  // Fallback to egress_id when egress_name is missing, and to 未知出口 when both are missing.
  assert.equal(
    operationalEventDisplayText({
      id: 2,
      created_at: "2026-12-18T10:00:00Z",
      category: "proxy",
      severity: "warning",
      core_id: "Core_1",
      node_id: null,
      node_key: null,
      action: "egress_auto_disabled",
      message: "proxy egress_auto_disabled on Core Core_1",
      payload: { core_id: "Core_1", egress_id: "exit_b" },
    }),
    "核心 Core_1 出口 exit_b 已自动禁用",
  );
  assert.equal(
    operationalEventDisplayText({
      id: 3,
      created_at: "2026-12-18T10:00:00Z",
      category: "proxy",
      severity: "warning",
      core_id: null,
      node_id: null,
      node_key: null,
      action: "egress_manual_disabled",
      message: "",
      payload: {},
    }),
    "核心 未知核心 出口 未知出口 已手工禁用",
  );

  // Privacy masking redacts IPv4 addresses when enabled.
  const ipEvent = {
    id: 4,
    created_at: "2026-12-18T10:00:00Z",
    category: "proxy",
    severity: "critical",
    core_id: "Core_1",
    node_id: null,
    node_key: null,
    action: "egress_auto_disabled",
    message: "proxy egress_auto_disabled on Core Core_1",
    payload: { core_id: "Core_1", egress_id: "exit_ip", egress_name: "香港 203.0.113.88", error: "dial 198.51.100.4:1080 timeout" },
  };
  const masked = operationalEventDisplayText(ipEvent, { privacyMode: true });
  assert.ok(!masked.includes("203.0.113.88"));
  assert.ok(!masked.includes("198.51.100.4"));
  assert.ok(masked.includes("•••.•••.•••.•••"));
  assert.ok(operationalEventDisplayText(ipEvent, { privacyMode: false }).includes("203.0.113.88"));
});

test("node proxy filtering, port/egress search, and badge formatting", () => {
  const {
    collectNodeProxyEgressNames,
    filterNodes,
    formatNodeProxyBadge,
    resolveNodeProxyFilter,
  } = loadTsModule("features/nodes/logic.ts");

  const makeNode = (id, name, proxy) => ({
    core_id: "Core_1",
    node_id: id,
    node_key: `Core_1:${id}`,
    index: id,
    name,
    plan_id: "daily",
    plan_name: "日常挂机",
    group_id: "daily",
    group_name: "日常挂机",
    status: false,
    state: "idle",
    health: "idle",
    current_action: null,
    last_error: null,
    next_screenshot_at: null,
    screenshot_detection_paused_reason: null,
    cooldown_until: null,
    pending_events: 0,
    last_actor_event: null,
    last_actor_event_time: null,
    death_time: null,
    start_times: null,
    last_screen_time: null,
    screenshot_before: null,
    screenshot_now: null,
    screenshot_warn: null,
    times: 0,
    last_end_time: "",
    automation_enabled: true,
    runtime_windows: null,
    current_reboot_count: 0,
    last_reboot_time: null,
    current_run_seconds: 0,
    daily_metrics: {
      day: "2026-12-18",
      index: String(id),
      run_seconds: 0,
      reboot_count: 0,
      launch_count: 0,
      quit_count: 0,
      screenshot_count: 0,
      success_count: 0,
      timeout_count: 0,
      last_screenshot_name: null,
      last_event: null,
      last_event_time: null,
      last_outcome: null,
      last_outcome_time: null,
    },
    current_plan: null,
    attention_level: "normal",
    attention_score: 0,
    attention_reasons: [],
    proxy,
  });

  const nodes = [
    makeNode(1, "一区主号", {
      port: 8388,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot1",
      primary_egress_id: "hk1",
      primary_egress_name: "HK-1",
      active_egress_id: "hk1",
      active_egress_name: "HK-1",
      active_egress_type: "socks5",
      is_fallback: false,
      unavailable_reason: null,
      health_state: "healthy",
      last_ok: true,
      last_latency_ms: 42.3,
    }),
    makeNode(2, "二区备用", {
      port: 8389,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot1",
      primary_egress_id: "hk1",
      primary_egress_name: "HK-1",
      active_egress_id: "hk2",
      active_egress_name: "HK-2 (203.0.113.5)",
      active_egress_type: "socks5",
      is_fallback: true,
      unavailable_reason: null,
      health_state: "healthy",
      last_ok: true,
      last_latency_ms: 68,
    }),
    makeNode(3, "三区离线", {
      port: 8390,
      gateway_enabled: true,
      gateway_state: "offline",
      status_stale: true,
      primary_slot_id: "slot2",
      primary_egress_id: "jp1",
      primary_egress_name: "JP-1",
      active_egress_id: null,
      active_egress_name: null,
      active_egress_type: null,
      is_fallback: false,
      unavailable_reason: null,
      health_state: "offline",
      last_ok: null,
      last_latency_ms: null,
    }),
    makeNode(4, "四区直连", {
      port: 8391,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot3",
      primary_egress_id: "direct_1",
      primary_egress_name: "本机直连",
      active_egress_id: "direct_1",
      active_egress_name: "本机直连",
      active_egress_type: "direct",
      is_fallback: false,
      unavailable_reason: null,
      health_state: "direct",
      last_ok: null,
      last_latency_ms: null,
    }),
    makeNode(5, "五区未绑定", null),
  ];

  const egressNames = collectNodeProxyEgressNames(nodes);
  assert.deepStrictEqual(egressNames, ["本机直连", "HK-1", "HK-2 (203.0.113.5)", "JP-1"].sort((a, b) => a.localeCompare(b, "zh-CN")));
  assert.equal(resolveNodeProxyFilter("egress:HK-1", egressNames), "egress:HK-1");
  assert.equal(resolveNodeProxyFilter("egress:消失出口", egressNames), "all");

  assert.deepStrictEqual(filterNodes(nodes, "", "all").map((n) => n.node_id), [1, 2, 3, 4, 5]);
  assert.deepStrictEqual(filterNodes(nodes, "", "fallback").map((n) => n.node_id), [2]);
  assert.deepStrictEqual(filterNodes(nodes, "", "unavailable").map((n) => n.node_id), [3]);
  assert.deepStrictEqual(filterNodes(nodes, "", "unbound").map((n) => n.node_id), [5]);
  assert.deepStrictEqual(filterNodes(nodes, "", "egress:HK-1").map((n) => n.node_id), [1, 2]);
  assert.deepStrictEqual(filterNodes(nodes, "", "egress:HK-2 (203.0.113.5)").map((n) => n.node_id), [2]);

  // Port and egress search (including egress names with colons)
  assert.deepStrictEqual(filterNodes(nodes, "8388", "all").map((n) => n.node_id), [1]);
  assert.deepStrictEqual(filterNodes(nodes, ":8389", "all").map((n) => n.node_id), [2]);
  assert.deepStrictEqual(filterNodes(nodes, "jp-1", "all").map((n) => n.node_id), [3]);
  assert.deepStrictEqual(filterNodes(nodes, "Core_1:4", "all").map((n) => n.node_id), [4]);
  const colonEgressNode = makeNode(6, "六区节点", {
    ...nodes[0].proxy,
    port: 8392,
    active_egress_name: "香港: 主线",
  });
  assert.deepStrictEqual(filterNodes([...nodes, colonEgressNode], "香港: 主线", "all").map((n) => n.node_id), [6]);
  const node10 = makeNode(10, "十区节点", null);
  assert.deepStrictEqual(filterNodes([nodes[0], node10], "Core_1:1", "all").map((n) => n.node_id), [1]);

  // Badge formatting & privacy mode
  const healthyBadge = formatNodeProxyBadge(nodes[0].proxy, false);
  assert.equal(healthyBadge.label, ":8388 · HK-1 · 42ms");
  assert.equal(healthyBadge.tone, "normal");

  const fallbackMasked = formatNodeProxyBadge(nodes[1].proxy, true);
  assert.equal(fallbackMasked.label, ":8389 · 回退→HK-2 (•••.•••.•••.•••) · 68ms");
  assert.equal(fallbackMasked.tone, "warn");
  assert.ok(!fallbackMasked.title.includes("203.0.113.5"));

  const offlineBadge = formatNodeProxyBadge(nodes[2].proxy, false);
  assert.equal(offlineBadge.label, ":8390 · 网关离线");
  assert.equal(offlineBadge.tone, "error");

  const directBadge = formatNodeProxyBadge(nodes[3].proxy, false);
  assert.equal(directBadge.label, ":8391 · 直连");
  assert.equal(directBadge.tone, "normal");
});

test("proxy_anomaly notification policy validation, normalization, and rolling regressions", () => {
  const settingsLogic = loadTsModule("features/settings/logic.ts");
  const { stripTransientSettings, validateSettingsDraft } = settingsLogic;

  const baseConfig = {
    paths: {
      dnconsole: "dn.exe", ldconsole: "ld.exe", ldexe: "ldexe.exe", adb: "adb.exe",
      temp_folder: "tmp", output_folder: "out", temp_screenshots: "shots",
    },
    cores: [{
      id: "Core_1", name: "主核心", token_configured: true, token_fingerprint: "aaa",
      paths: {
        dnconsole: "dn.exe", ldconsole: "ld.exe", ldexe: "ldexe.exe", adb: "adb.exe",
        temp_folder: "tmp", output_folder: "out", temp_screenshots: "shots",
      },
      global_settings: { fps: 30, audio: 0, fastplay: 1, cleanmode: 1 },
      cpu_affinity_enabled: false,
    }],
    console: {
      metrics_db: "m.db", frontend_dist: "dist", poll_interval_seconds: 5,
      screenshot_cache_seconds: 5, preview_jpeg_quality: 80, preview_large_max_edge: 0,
      preview_thumbnail_max_edge: 142, preview_thumbnail_jpeg_quality: 52,
      preview_live_max_edge: 480, preview_live_jpeg_quality: 65,
      preview_compression_mode: "core", preview_active_interval_seconds: 30,
      preview_inactive_interval_seconds: 3600, preview_request_spacing_seconds: 1,
      preview_history_limit: 360, preview_event_retention_days: 7,
      timeline_event_retention_days: 7, backend_auto_restart_enabled: false,
      core_auto_restart_enabled: false, auto_restart_debounce_seconds: 5,
      task_center_auto_run_on_backend_startup: false, auth_username: "admin", cors_origins: [],
    },
    global_settings: { fps: 30, audio: 0, fastplay: 1, cleanmode: 1 },
    runtime: {
      max_running_nodes: 2, screenshot_interval_seconds: 10, loop_interval_seconds: 5,
      idle_reset_sleep_seconds: 1, adb_restart_sleep_seconds: 1, patch_death_extra_minutes: 5,
      cooldown_minutes: 5, random_sleep_base_seconds: 1, random_sleep_extra_seconds: 1, min_screenshot_bytes: 100,
    },
    click_targets: { tili_gift: [10, 10] },
    nodes: [{ core_id: "Core_1", node_id: 1, id: 1, name: "n1", plan_id: null, automation_enabled: false, runtime_windows: null }],
    hash_list: {},
    screenshot_detection: { regions: {}, rules: [] },
    scheduler: { schema_version: 2, modes: [], plans: [] },
    notifications: {
      email: { enabled: false, host: "", port: 465, username: "", security: "ssl", from_name: "", from_email: "", timeout_seconds: 10 },
      defaults: { recipients: [], subject_prefix: "" },
      policies: [
        {
          id: "proxy_global",
          name: "全局代理告警",
          enabled: true,
          kind: "alert",
          channel: "email",
          scope: { type: "global" },
          recipients: null,
          cooldown_minutes: 15,
          trigger: {
            type: "proxy_anomaly",
            conditions: ["gateway_offline", "ddns_failed"],
          },
        },
        {
          id: "proxy_core",
          name: "核心代理告警",
          enabled: true,
          kind: "alert",
          channel: "email",
          scope: { type: "core", core_id: "Core_1" },
          recipients: ["ops@example.com"],
          cooldown_minutes: 30,
          trigger: {
            type: "proxy_anomaly",
            conditions: ["egress_auto_disabled", "monitor_degraded"],
          },
        },
        {
          id: "node_reboots",
          name: "节点重启告警",
          enabled: true,
          kind: "alert",
          channel: "email",
          scope: { type: "node", core_id: "Core_1", node_id: 1 },
          recipients: null,
          cooldown_minutes: 10,
          trigger: { type: "rolling_node_reboots", window_minutes: 60, threshold: 3 },
        },
      ],
    },
  };

  // Valid proxy_anomaly (global + core) and rolling_node_reboots pass without requiring window/threshold on proxy_anomaly.
  assert.deepStrictEqual(validateSettingsDraft(baseConfig, ["quick", "normal"]), []);

  // Normalization deduplicates conditions and drops stray window_minutes / threshold keys.
  const dirtyTrigger = JSON.parse(JSON.stringify(baseConfig));
  dirtyTrigger.notifications.policies[0].trigger = {
    type: "proxy_anomaly",
    conditions: ["gateway_offline", "ddns_failed", "gateway_offline"],
    window_minutes: 60,
    threshold: 3,
  };
  const stripped = stripTransientSettings(dirtyTrigger);
  assert.deepStrictEqual(stripped.notifications.policies[0].trigger, {
    type: "proxy_anomaly",
    conditions: ["gateway_offline", "ddns_failed"],
  });
  assert.equal("window_minutes" in stripped.notifications.policies[0].trigger, false);
  assert.equal("threshold" in stripped.notifications.policies[0].trigger, false);

  // Rejects node scope on proxy_anomaly.
  const badNodeScope = JSON.parse(JSON.stringify(baseConfig));
  badNodeScope.notifications.policies[0].scope = { type: "node", core_id: "Core_1", node_id: 1 };
  assert.ok(validateSettingsDraft(badNodeScope, ["quick", "normal"]).some((e) => e.includes("全局或核心作用域")));

  // Rejects empty conditions.
  const emptyConditions = JSON.parse(JSON.stringify(baseConfig));
  emptyConditions.notifications.policies[0].trigger.conditions = [];
  assert.ok(validateSettingsDraft(emptyConditions, ["quick", "normal"]).some((e) => e.includes("至少需要选择一个代理异常条件")));

  // Rejects unsupported condition value.
  const unknownCondition = JSON.parse(JSON.stringify(baseConfig));
  unknownCondition.notifications.policies[0].trigger.conditions = ["bad_condition"];
  assert.ok(validateSettingsDraft(unknownCondition, ["quick", "normal"]).some((e) => e.includes("不支持的代理异常条件")));

  // Existing rolling regression: rolling_total_reboots still requires window_minutes & threshold and rejects node scope.
  const badRolling = JSON.parse(JSON.stringify(baseConfig));
  badRolling.notifications.policies[2].trigger = { type: "rolling_total_reboots", window_minutes: 0, threshold: 0 };
  const rollingErrors = validateSettingsDraft(badRolling, ["quick", "normal"]);
  assert.ok(rollingErrors.some((e) => e.includes("window_minutes")));
  assert.ok(rollingErrors.some((e) => e.includes("threshold")));
  assert.ok(rollingErrors.some((e) => e.includes("全局或核心作用域")));
});

test("node_ports sequential assignment, primary egress preview, orphan detection, and validation", () => {
  const {
    assignSequentialNodePorts,
    createDefaultCoreProxyConfig,
    findOrphanNodePorts,
    resolvePortPrimaryAssignment,
    validateProxySettings,
  } = loadTsModule("features/settings/proxyLogic.ts");

  const coreConfig = createDefaultCoreProxyConfig("Core_1");
  coreConfig.shadowsocks.listen_port_start = 8388;
  coreConfig.shadowsocks.listen_port_end = 8389;
  coreConfig.direct_egresses = [{ id: "local_1", name: "本机直连", local_host: "0.0.0.0", allow_fallback: true }];
  coreConfig.slots = [
    { slot_id: "slot1", egress_type: "socks5", egress_id: "exitA", enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: false },
    { slot_id: "slot2", egress_type: "direct", egress_id: "local_1", enabled: false, allow_fallback: false, monitor_enabled: false, ddns_enabled: false },
  ];
  coreConfig.slot_overrides = { "8389": "slot1" };
  const sharedEgresses = [{ id: "exitA", name: "香港节点A", host: "10.0.0.1", port: 1080 }];
  const coreNodes = [
    { core_id: "Core_1", node_id: 0, id: 0, name: "模板机", plan_id: null, automation_enabled: false, runtime_windows: null },
    { core_id: "Core_1", node_id: 1, id: 1, name: "一号", plan_id: null, automation_enabled: true, runtime_windows: null },
    { core_id: "Core_1", node_id: 3, id: 3, name: "三号", plan_id: null, automation_enabled: true, runtime_windows: null },
    { core_id: "Core_1", node_id: 4, id: 4, name: "四号", plan_id: null, automation_enabled: true, runtime_windows: null },
  ];

  // Sequential assignment stops at listen_port_end without creating out-of-range bindings.
  const assigned = assignSequentialNodePorts(coreConfig, coreNodes);
  assert.deepStrictEqual(assigned, { "0": 8388, "1": 8389 });

  // Invalid port range produces empty mapping.
  assert.deepStrictEqual(
    assignSequentialNodePorts({ ...coreConfig, shadowsocks: { ...coreConfig.shadowsocks, listen_port_start: 8395, listen_port_end: 8388 } }, coreNodes),
    {},
  );

  // Port primary assignment preview honors fixed_slot_with_fallback + slot_overrides and legacy_modulo.
  assert.deepStrictEqual(resolvePortPrimaryAssignment(coreConfig, 8388, sharedEgresses), {
    inRange: true,
    slotId: "slot1",
    slotEnabled: true,
    egressId: "exitA",
    egressName: "香港节点A",
    egressType: "socks5",
  });
  assert.deepStrictEqual(resolvePortPrimaryAssignment(coreConfig, 8389, sharedEgresses), {
    inRange: true,
    slotId: "slot1",
    slotEnabled: true,
    egressId: "exitA",
    egressName: "香港节点A",
    egressType: "socks5",
  });
  assert.deepStrictEqual(
    resolvePortPrimaryAssignment({ ...coreConfig, slot_overrides: {} }, 8389, sharedEgresses),
    {
      inRange: true,
      slotId: "slot2",
      slotEnabled: false,
      egressId: "local_1",
      egressName: "本机直连",
      egressType: "direct",
    },
  );
  assert.deepStrictEqual(
    resolvePortPrimaryAssignment({ ...coreConfig, allocation_strategy: "legacy_modulo" }, 8389, sharedEgresses),
    {
      inRange: true,
      slotId: "slot1",
      slotEnabled: true,
      egressId: "exitA",
      egressName: "香港节点A",
      egressType: "socks5",
    },
  );
  assert.equal(resolvePortPrimaryAssignment(coreConfig, 8390, sharedEgresses).inRange, false);

  // Orphan node detection sorts numerically.
  assert.deepStrictEqual(
    findOrphanNodePorts({ "1": 8388, "12": 8389, "2": 8388, "01": 8388 }, coreNodes),
    [
      { nodeKey: "01", port: 8388 },
      { nodeKey: "2", port: 8388 },
      { nodeKey: "12", port: 8389 },
    ],
  );

  // Zero is a valid node key; leading zeroes, negatives, and out-of-range ports remain invalid.
  const cores = [{ id: "Core_1", name: "C1" }];
  const invalidProxy = {
    schema_version: 1,
    egresses: sharedEgresses,
    receivers: [],
    cores: {
      Core_1: {
        ...coreConfig,
        node_ports: {
          "01": 8388,
          "-1": 8388,
          "3": 8392,
        },
      },
    },
  };
  const errors = validateProxySettings(invalidProxy, cores);
  assert.ok(errors.some((e) => e.includes('节点端口映射键 "01"')));
  assert.ok(errors.some((e) => e.includes('节点端口映射键 "-1"')));
  assert.ok(errors.some((e) => e.includes("节点 3 绑定端口 8392 超出监听端口范围 8388-8389")));

  invalidProxy.cores.Core_1.node_ports = { "0": 8388 };
  assert.deepStrictEqual(validateProxySettings(invalidProxy, cores), []);

  invalidProxy.cores.Core_1.node_ports = assigned;
  assert.deepStrictEqual(validateProxySettings(invalidProxy, cores), []);
});
