const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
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

test("proxy binding and line-metrics API functions call expected endpoints and sanitize routes payload", async (t) => {
  const api = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: (k) => (k === api.AUTH_KEY ? "bearer-test" : null) });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true }),
    };
  });

  await api.fetchProxyBindingPreflight("Core 1/a");
  await api.previewProxyBindings("Core_1", { mode: "ports_and_routes", ss_client_host: "172.16.1.2" });
  await api.startProxyBindingSync("Core_1", {
    mode: "ports_and_routes",
    ss_client_host: "172.16.1.2",
    plan_revision: "a".repeat(64),
  });
  await api.updateProxyBindingRoutes("Core_1", {
    mode: "ports_only",
    ss_client_host: "172.16.1.2",
    node_ids: [1],
    switch_to_explicit_only: true,
    plan_revision: "b".repeat(64),
    route_overrides: { "1": "slot2" },
  });
  await api.fetchProxyBindingJob("Core_1");
  await api.resumeProxyBindingJob("Core_1");
  await api.cancelProxyBindingJob("Core_1");
  await api.recoverProxyBindingJob("Core_1");
  await api.fetchProxyLineMetrics("Core_1", 14);
  await api.quitNode({ core_id: "Core_1", node_id: 3, index: 3 });

  assert.equal(calls.length, 10);
  assert.equal(calls[0].url, "/proxy/cores/Core%201%2Fa/bindings/preflight");
  assert.equal(calls[1].url, "/proxy/cores/Core_1/bindings/preview");
  assert.equal(calls[1].init.method, "POST");
  assert.equal(calls[2].url, "/proxy/cores/Core_1/bindings/sync");
  assert.equal(calls[2].init.method, "POST");
  assert.equal(calls[3].url, "/proxy/cores/Core_1/bindings/routes");
  assert.equal(calls[3].init.method, "PUT");
  const routesPayload = JSON.parse(calls[3].init.body);
  assert.equal(routesPayload.mode, "routes_only");
  assert.equal("ss_client_host" in routesPayload, false);
  assert.deepStrictEqual(routesPayload.node_ids, [1]);
  assert.equal(routesPayload.switch_to_explicit_only, true);
  assert.deepStrictEqual(routesPayload.route_overrides, { "1": "slot2" });
  assert.equal(calls[4].url, "/proxy/cores/Core_1/bindings/job");
  assert.equal(calls[5].url, "/proxy/cores/Core_1/bindings/resume");
  assert.equal(calls[5].init.method, "POST");
  assert.equal(calls[6].url, "/proxy/cores/Core_1/bindings/cancel");
  assert.equal(calls[6].init.method, "POST");
  assert.equal(calls[7].url, "/proxy/cores/Core_1/bindings/recover");
  assert.equal(calls[7].init.method, "POST");
  assert.equal(calls[8].url, "/proxy/cores/Core_1/line-metrics?days=14");
  assert.equal(calls[9].url, "/cores/Core_1/nodes/3/quit");
});

test("explicit_only strategy returns unassigned when port has no override and preserves ss_client_host", () => {
  const proxyLogic = loadTsModule("features/settings/proxyLogic.ts");
  const {
    createDefaultCoreProxyConfig,
    normalizeProxySettings,
    PROXY_ALLOCATION_STRATEGIES,
    resolvePortPrimaryAssignment,
    validateProxySettings,
    validateSsClientHost,
  } = proxyLogic;

  assert.ok(PROXY_ALLOCATION_STRATEGIES.some((item) => item.value === "explicit_only"));

  const core = createDefaultCoreProxyConfig("Core_1");
  assert.equal(core.ss_client_host, "");
  core.allocation_strategy = "explicit_only";
  core.shadowsocks.listen_port_start = 8388;
  core.shadowsocks.listen_port_end = 8390;
  core.slots = [
    { slot_id: "slot1", egress_type: "socks5", egress_id: "exit1", enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: false },
    { slot_id: "slot2", egress_type: "socks5", egress_id: "exit2", enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: false },
  ];
  core.slot_overrides = { "8389": "slot2" };
  const sharedEgresses = [
    { id: "exit1", name: "线路一", host: "10.0.0.1", port: 1080 },
    { id: "exit2", name: "线路二", host: "10.0.0.2", port: 1080 },
  ];

  // Port 8388 has NO override under explicit_only -> must NOT fall back to modulo slot1.
  assert.deepStrictEqual(resolvePortPrimaryAssignment(core, 8388, sharedEgresses), {
    inRange: true,
    slotId: null,
    slotEnabled: false,
    egressId: null,
    egressName: null,
    egressType: null,
  });

  // Port 8389 HAS an explicit override -> resolves to slot2.
  assert.deepStrictEqual(resolvePortPrimaryAssignment(core, 8389, sharedEgresses), {
    inRange: true,
    slotId: "slot2",
    slotEnabled: true,
    egressId: "exit2",
    egressName: "线路二",
    egressType: "socks5",
  });

  // ss_client_host validation mirrors backend parse_ss_client_host rules.
  assert.equal(validateSsClientHost(""), null);
  assert.notEqual(validateSsClientHost("", { required: true }), null);
  for (const validHost of ["172.16.1.2", " 192.168.10.8 ", "simulator-gateway.local", "2001:db8::2"]) {
    assert.equal(validateSsClientHost(validHost, { required: true }), null, `expected valid: ${validHost}`);
  }
  for (const badHost of ["0.0.0.0", "127.0.0.1", "127.15.1.9", "localhost", "localhost.", "::", "::1", "::ffff:127.0.0.1", "fe80::1%eth0", "bad host", "999.1.1.1"]) {
    assert.notEqual(validateSsClientHost(badHost), null, `expected invalid: ${badHost}`);
  }

  // Serialization preserves trimmed ss_client_host and explicit_only, and validates bad host.
  const normalized = normalizeProxySettings({
    schema_version: 1,
    egresses: sharedEgresses,
    receivers: [],
    cores: {
      Core_1: {
        ...core,
        ss_client_host: " 172.16.1.2 ",
      },
    },
  });
  assert.equal(normalized.cores.Core_1.ss_client_host, "172.16.1.2");
  assert.equal(normalized.cores.Core_1.allocation_strategy, "explicit_only");
  assert.deepStrictEqual(validateProxySettings(normalized, [{ id: "Core_1", name: "C1" }]), []);

  normalized.cores.Core_1.ss_client_host = "127.0.0.1";
  const errs = validateProxySettings(normalized, [{ id: "Core_1", name: "C1" }]);
  assert.ok(errs.some((item) => item.includes("127.x.x.x") || item.includes("模拟器连接地址")));
});

test("binding job status, progress, line metrics sorting, and structured error formatting", () => {
  const { HttpStatusError } = loadTsModule("api.ts");
  const logic = loadTsModule("features/proxy/logic.ts");

  assert.equal(logic.proxyAllocationStrategyLabel("explicit_only"), "仅显式绑定");
  assert.equal(logic.isBindingJobTerminal("completed"), true);
  assert.equal(logic.isBindingJobTerminal("failed"), true);
  assert.equal(logic.isBindingJobTerminal("cancelled"), true);
  assert.equal(logic.isBindingJobTerminal("waiting_for_slot"), false);
  assert.equal(logic.isBindingJobTerminal("recovery_required"), false);
  assert.equal(logic.isBindingJobActive({ state: "provisioning" }), true);
  assert.equal(logic.isBindingJobActive({ state: "completed" }), false);

  assert.deepStrictEqual(
    logic.computeBindingProgress({
      sync_target_node_ids: [1, 2, 3, 4],
      results: [
        { node_id: 1, port: 8388, ok: true, error: null },
        { node_id: 2, port: 8389, ok: false, error: "adb fail" },
      ],
      state: "provisioning",
    }),
    { total: 4, done: 2, succeeded: 1, failed: 1, percent: 50 },
  );

  // filterSelectableSlotsForRoutes filters disabled slots and conditionally includes direct.
  const slots = [
    { slot_id: "s1", egress_type: "socks5", egress_id: "e1", enabled: true },
    { slot_id: "s2", egress_type: "socks5", egress_id: "e2", enabled: false },
    { slot_id: "s3", egress_type: "direct", egress_id: "d1", enabled: true },
  ];
  assert.deepStrictEqual(logic.filterSelectableSlotsForRoutes(slots, false).map((s) => s.slot_id), ["s1"]);
  assert.deepStrictEqual(logic.filterSelectableSlotsForRoutes(slots, true).map((s) => s.slot_id), ["s1", "s3"]);

  // Line metrics sorting, clamping, and formatting.
  assert.equal(logic.clampLineMetricsDays(0), 1);
  assert.equal(logic.clampLineMetricsDays(120), 90);
  assert.equal(logic.clampLineMetricsDays(Number.NaN), 7);
  assert.equal(logic.formatIncidentsPerNode(null), "—");
  assert.equal(logic.formatIncidentsPerNode(2), "2");
  assert.equal(logic.formatIncidentsPerNode(1.5), "1.5");
  assert.equal(logic.formatIncidentsPerNode(0.3333), "0.33");
  assert.equal(logic.formatLineMetricName({ active_egress_id: "", is_unknown: true, egress_name: "" }, false), "未确认/未绑定");
  assert.equal(logic.formatLineMetricName({ active_egress_id: "e1", is_unknown: false, egress_name: "HK 203.0.113.9" }, true), "HK •••.•••.•••.•••");

  const sampleLines = [
    { active_egress_id: "a", is_unknown: false, egress_name: "A", timeout_count: 1, stuck_reboot_count: 5, total_incidents: 6, affected_node_count: 2, bound_node_count: 4, incidents_per_bound_node: 1.5 },
    { active_egress_id: "b", is_unknown: false, egress_name: "B", timeout_count: 7, stuck_reboot_count: 0, total_incidents: 7, affected_node_count: 3, bound_node_count: 2, incidents_per_bound_node: 3.5 },
    { active_egress_id: "c", is_unknown: false, egress_name: "C", timeout_count: 2, stuck_reboot_count: 1, total_incidents: 3, affected_node_count: 1, bound_node_count: 0, incidents_per_bound_node: null },
  ];
  assert.deepStrictEqual(logic.sortProxyLineMetrics(sampleLines, "total").map((l) => l.active_egress_id), ["b", "a", "c"]);
  assert.deepStrictEqual(logic.sortProxyLineMetrics(sampleLines, "timeout").map((l) => l.active_egress_id), ["b", "c", "a"]);
  assert.deepStrictEqual(logic.sortProxyLineMetrics(sampleLines, "stuck_reboot").map((l) => l.active_egress_id), ["a", "c", "b"]);
  assert.deepStrictEqual(logic.sortProxyLineMetrics(sampleLines, "per_node").map((l) => l.active_egress_id), ["b", "a", "c"]);

  // Structured 409/422 error parsing & privacy masking.
  const shortageErr = new HttpStatusError(409, JSON.stringify({
    detail: {
      message: "binding plan cannot be applied",
      conflicts: [{ type: "duplicate_node_port", port: 8388, node_ids: [1, 2] }],
      port_shortage: 2,
      suggested_port_end: 8410,
    },
  }));
  const shortageMsg = logic.formatBindingErrorMessage(shortageErr, false);
  assert.ok(shortageMsg.includes("缺少 2 个端口"));
  assert.ok(shortageMsg.includes("8410"));
  assert.ok(shortageMsg.includes(":8388"));

  const revErr = new HttpStatusError(409, JSON.stringify({ detail: "binding plan revision changed" }));
  assert.ok(logic.formatBindingErrorMessage(revErr, false).includes("已过期"));

  const ipErr = new HttpStatusError(503, JSON.stringify({ detail: "connect 192.168.1.50 failed" }));
  assert.equal(logic.formatBindingErrorMessage(ipErr, true), "connect •••.•••.•••.••• failed");

  const unpinnedConflict = {
    type: "unpinned_ports_on_explicit_switch",
    ports: [8389, 8390],
    node_ids: [2, 3],
  };
  const conflictMsg = logic.formatBindingConflict(unpinnedConflict);
  assert.ok(conflictMsg.includes(":8389"));
  assert.ok(conflictMsg.includes(":8390"));
  assert.ok(conflictMsg.includes("#2"));
  assert.ok(conflictMsg.includes("#3"));
  assert.ok(conflictMsg.includes("批量分配固定线路"));

  const unpinnedErr = new HttpStatusError(409, JSON.stringify({
    detail: {
      message: "binding plan cannot be applied",
      conflicts: [unpinnedConflict],
      port_shortage: 0,
    },
  }));
  const formattedUnpinned = logic.formatBindingErrorMessage(unpinnedErr, false);
  assert.ok(formattedUnpinned.includes(":8389"));
  assert.ok(formattedUnpinned.includes("#2"));

  const portsOnlyErr = new HttpStatusError(422, JSON.stringify({
    detail: "ports_only cannot switch allocation_strategy to explicit_only",
  }));
  const portsOnlyMsg = logic.formatBindingErrorMessage(portsOnlyErr, false);
  assert.ok(portsOnlyMsg.includes("ports_only"));
  assert.ok(portsOnlyMsg.includes("仅显式绑定"));

  // formatRouteUpdateNotice covers legacy_modulo, gateway offline/unapplied, and hot-applied states.
  const legacyNotice = logic.formatRouteUpdateNotice(
    {
      ok: true,
      updated_ports: [8388],
      route_change_count: 1,
      allocation_strategy: "legacy_modulo",
      route_overrides_effective: false,
      gateway_applied: true,
      tcp_notice: "已有 TCP 连接沿用原线路，新连接使用新线路。",
    },
    "节点 #1（HK-01）",
  );
  assert.ok(legacyNotice.includes("已保存"));
  assert.ok(legacyNotice.includes("legacy_modulo"));
  assert.ok(!legacyNotice.includes("已热切换生效"));

  const unappliedNotice = logic.formatRouteUpdateNotice(
    {
      ok: true,
      updated_ports: [8388],
      route_change_count: 1,
      allocation_strategy: "explicit_only",
      route_overrides_effective: true,
      gateway_applied: false,
      tcp_notice: "已有 TCP 连接沿用原线路，新连接使用新线路。",
    },
    "节点 #1（HK-01）",
  );
  assert.ok(unappliedNotice.includes("已保存"));
  assert.ok(unappliedNotice.includes("离线") || unappliedNotice.includes("未确认"));
  assert.ok(!unappliedNotice.includes("已热切换生效"));

  const appliedNotice = logic.formatRouteUpdateNotice(
    {
      ok: true,
      updated_ports: [8388, 8389],
      route_change_count: 2,
      allocation_strategy: "explicit_only",
      route_overrides_effective: true,
      gateway_applied: true,
      tcp_notice: "已有 TCP 连接沿用原线路，新连接使用新线路。",
    },
  );
  assert.ok(appliedNotice.includes("2 处线路映射"));
  assert.ok(appliedNotice.includes("2 个端口"));
  assert.ok(appliedNotice.includes("已热切换生效"));
  assert.ok(appliedNotice.includes("已有 TCP 连接沿用原线路"));
});

test("formatNodeProxyFilterLabel handles status filters, egress names, and privacy masking", () => {
  const { formatNodeProxyFilterLabel } = loadTsModule("features/nodes/logic.ts");

  assert.equal(formatNodeProxyFilterLabel("all", false), "全部代理");
  assert.equal(formatNodeProxyFilterLabel("fallback", false), "仅回退中");
  assert.equal(formatNodeProxyFilterLabel("unavailable", false), "不可用/离线");
  assert.equal(formatNodeProxyFilterLabel("unbound", false), "未绑定");
  assert.equal(formatNodeProxyFilterLabel("egress:Direct_1", false), "Direct_1");
  assert.equal(formatNodeProxyFilterLabel("egress:HK-2 (203.0.113.5)", false), "HK-2 (203.0.113.5)");
  assert.equal(formatNodeProxyFilterLabel("egress:HK-2 (203.0.113.5)", true), "HK-2 (•••.•••.•••.•••)");
  assert.equal(formatNodeProxyFilterLabel("egress:", false), "全部代理");
});

test("formatNodeProxyIssueSuffix stays hidden when healthy and surfaces concise suffix on proxy issues", () => {
  const { formatNodeProxyIssueSuffix } = loadTsModule("features/nodes/logic.ts");
  const base = {
    port: 38001,
    gateway_enabled: true,
    gateway_state: "running",
    status_stale: false,
    primary_slot_id: "slot1",
    primary_egress_id: "hk1",
    primary_egress_name: "HK-1 (203.0.113.5)",
    active_egress_id: "hk1",
    active_egress_name: "HK-1 (203.0.113.5)",
    active_egress_type: "socks5",
    is_fallback: false,
    unavailable_reason: null,
    health_state: "healthy",
    last_ok: true,
    last_latency_ms: 42,
  };

  assert.equal(formatNodeProxyIssueSuffix(null, false), null);
  assert.equal(formatNodeProxyIssueSuffix(base, false), null);
  assert.equal(formatNodeProxyIssueSuffix({ ...base, active_egress_type: "direct", health_state: "direct" }, false), null);
  assert.equal(formatNodeProxyIssueSuffix({ ...base, gateway_enabled: false, gateway_state: "disabled" }, false), null);

  const fallback = formatNodeProxyIssueSuffix({ ...base, is_fallback: true }, true);
  assert.equal(fallback.label, "代理回退");
  assert.equal(fallback.tone, "warn");
  assert.ok(!fallback.title.includes("203.0.113.5"));

  const unhealthy = formatNodeProxyIssueSuffix({ ...base, health_state: "unhealthy", last_ok: false }, false);
  assert.equal(unhealthy.label, "代理异常");
  assert.equal(unhealthy.tone, "warn");

  const unavailable = formatNodeProxyIssueSuffix({ ...base, health_state: "unavailable", unavailable_reason: "no_available_egress", active_egress_id: null }, false);
  assert.equal(unavailable.label, "无可用代理");
  assert.equal(unavailable.tone, "error");

  const offline = formatNodeProxyIssueSuffix({ ...base, gateway_state: "offline", health_state: "offline" }, false);
  assert.equal(offline.label, "代理离线");
  assert.equal(offline.tone, "error");
});

test("proxy page core node list filters by core, status, egress route, and search query", () => {
  const {
    collectProxyNodeEgressOptions,
    filterNodesByCore,
    filterProxyCoreNodes,
    formatProxyNodeActiveRoute,
    formatProxyNodePinnedLabel,
  } = loadTsModule("features/proxy/logic.ts");

  const makeNode = (coreId, nodeId, name, proxy) => ({
    core_id: coreId,
    node_id: nodeId,
    node_key: `${coreId}:${nodeId}`,
    index: nodeId,
    name,
    health: "idle",
    proxy,
  });

  const nodes = [
    makeNode("core_a", 12, "十二号节点", {
      port: 38012,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot1",
      primary_egress_id: "hk1",
      primary_egress_name: "HK-1 (198.51.100.1)",
      active_egress_id: "hk1",
      active_egress_name: "HK-1 (198.51.100.1)",
      active_egress_type: "socks5",
      is_fallback: false,
      unavailable_reason: null,
      health_state: "healthy",
      last_ok: true,
      last_latency_ms: 35,
      sync_state: "synced",
      pinned_slot_id: "slot1",
      pinned_egress_id: "hk1",
      pinned_egress_name: "HK-1 (198.51.100.1)",
    }),
    makeNode("core_a", 2, "二号回退节点", {
      port: 38002,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot1",
      primary_egress_id: "hk1",
      primary_egress_name: "HK-1 (198.51.100.1)",
      active_egress_id: "direct_1",
      active_egress_name: "Direct_1",
      active_egress_type: "direct",
      is_fallback: true,
      unavailable_reason: null,
      health_state: "direct",
      last_ok: true,
      last_latency_ms: null,
      sync_state: "needs_sync",
      pinned_slot_id: "slot1",
      pinned_egress_id: "hk1",
      pinned_egress_name: "HK-1 (198.51.100.1)",
    }),
    makeNode("core_a", 5, "五号离线节点", {
      port: 38005,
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
      sync_state: "unsynced",
      pinned_slot_id: null,
      pinned_egress_id: null,
      pinned_egress_name: null,
    }),
    makeNode("core_a", 9, "九号未绑定", null),
    makeNode("core_b", 1, "B核节点", {
      port: 39001,
      gateway_enabled: true,
      gateway_state: "running",
      status_stale: false,
      primary_slot_id: "slot_b",
      primary_egress_id: "us1",
      primary_egress_name: "US-1",
      active_egress_id: "us1",
      active_egress_name: "US-1",
      active_egress_type: "socks5",
      is_fallback: false,
      unavailable_reason: null,
      health_state: "healthy",
      last_ok: true,
      last_latency_ms: 120,
      sync_state: "synced",
      pinned_slot_id: "slot_b",
      pinned_egress_id: "us1",
      pinned_egress_name: "US-1",
    }),
  ];

  // Core scoping + ascending node_id sort
  const coreANodes = filterNodesByCore(nodes, "core_a");
  assert.deepStrictEqual(coreANodes.map((n) => n.node_id), [2, 5, 9, 12]);
  assert.deepStrictEqual(filterNodesByCore(nodes, "core_b").map((n) => n.node_id), [1]);

  // Egress options only include core_a routes
  const coreAEgresses = collectProxyNodeEgressOptions(coreANodes);
  assert.deepStrictEqual(
    coreAEgresses,
    ["Direct_1", "HK-1 (198.51.100.1)", "JP-1"].sort((a, b) => a.localeCompare(b, "zh-CN")),
  );

  // Status filtering
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { statusFilter: "all" }).map((n) => n.node_id), [2, 5, 9, 12]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { statusFilter: "issue" }).map((n) => n.node_id), [2, 5]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { statusFilter: "pending_sync" }).map((n) => n.node_id), [2, 5]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { statusFilter: "unbound" }).map((n) => n.node_id), [9]);

  // Route filtering (matches pinned, primary, or active)
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { egressFilter: "HK-1 (198.51.100.1)" }).map((n) => n.node_id), [2, 12]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { egressFilter: "Direct_1" }).map((n) => n.node_id), [2]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { egressFilter: "US-1" }), []);

  // Keyword filtering (node id, #id, name, port, :port)
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { query: "#5" }).map((n) => n.node_id), [5]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { query: "38012" }).map((n) => n.node_id), [12]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { query: ":38002" }).map((n) => n.node_id), [2]);
  assert.deepStrictEqual(filterProxyCoreNodes(nodes, "core_a", { query: "未绑定" }).map((n) => n.node_id), [9]);

  // Combined filtering
  assert.deepStrictEqual(
    filterProxyCoreNodes(nodes, "core_a", { statusFilter: "issue", egressFilter: "Direct_1", query: "38002" }).map((n) => n.node_id),
    [2],
  );

  // Formatting & privacy masking
  assert.deepStrictEqual(formatProxyNodePinnedLabel(coreANodes[3].proxy, true), {
    text: "HK-1 (•••.•••.•••.•••)",
    slotId: "slot1",
    isPinned: true,
  });
  assert.deepStrictEqual(formatProxyNodePinnedLabel(coreANodes[1].proxy, false), {
    text: "未固定",
    slotId: null,
    isPinned: false,
  });
  const activeHealthy = formatProxyNodeActiveRoute(coreANodes[3].proxy, true);
  assert.equal(activeHealthy.text, "HK-1 (•••.•••.•••.•••) · 35ms");
  assert.equal(activeHealthy.tone, "normal");
  assert.equal(activeHealthy.squareTone, "green");

  const activeFallback = formatProxyNodeActiveRoute(coreANodes[0].proxy, false);
  assert.equal(activeFallback.text, "回退→直连");
  assert.equal(activeFallback.tone, "warn");
  assert.equal(activeFallback.squareTone, "yellow");
});

test("PROXY_MONITOR_TARGET_PRESETS provides reachable mainland China targets without unreachable legacy entries", () => {
  const { PROXY_MONITOR_TARGET_PRESETS } = loadTsModule("features/settings/proxyLogic.ts");
  assert.ok(Array.isArray(PROXY_MONITOR_TARGET_PRESETS));
  assert.equal(PROXY_MONITOR_TARGET_PRESETS.length, 5);
  assert.ok(PROXY_MONITOR_TARGET_PRESETS.some((item) => item.host === "223.5.5.5" && item.port === 443));
  assert.ok(PROXY_MONITOR_TARGET_PRESETS.some((item) => item.host === "1.12.12.12" && item.port === 443));
  assert.ok(PROXY_MONITOR_TARGET_PRESETS.some((item) => item.host === "connectivitycheck.platform.hicloud.com" && item.port === 443));
  assert.ok(PROXY_MONITOR_TARGET_PRESETS.some((item) => item.host === "connect.rom.miui.com" && item.port === 443));
  assert.ok(PROXY_MONITOR_TARGET_PRESETS.some((item) => item.host === "www.baidu.com" && item.port === 443));
  assert.equal(
    PROXY_MONITOR_TARGET_PRESETS.some((item) => ["1.1.1.1", "8.8.8.8"].includes(item.host) || /google|gstatic/i.test(item.host)),
    false,
  );
});

test("resolveEgressHealthMeta, formatProxyEgressHealthKpi, and formatEgressTrafficSummary cover all states and fallbacks", () => {
  const logic = loadTsModule("features/proxy/logic.ts");

  // KPI summary uses monitored_total when present and falls back to total for legacy snapshots.
  assert.deepStrictEqual(
    logic.formatProxyEgressHealthKpi({
      total: 6,
      monitored_total: 5,
      healthy: 5,
      degraded: 0,
      unhealthy: 0,
      unknown: 0,
      unmonitored: 1,
      disabled: 0,
    }),
    {
      primaryValue: "5 / 5",
      subText: "退化 0 · 异常 0 · 禁用 0 · 未监测 1",
      tone: "normal",
    },
  );
  assert.deepStrictEqual(
    logic.formatProxyEgressHealthKpi({
      total: 4,
      healthy: 2,
      unhealthy: 1,
      unknown: 1,
      disabled: 0,
    }),
    {
      primaryValue: "2 / 4",
      subText: "退化 0 · 异常 1 · 禁用 0 · 未监测 0 · 未知 1",
      tone: "alert",
    },
  );

  // resolveEgressHealthMeta covers all 6 stable states + unknown sub-states + legacy fallback.
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "socks5", health_state: "healthy", last_ok: true }),
    { state: "healthy", tone: "green", label: "健康", reasonText: null },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({
      egress_type: "socks5",
      health_state: "degraded",
      health_reason: "consecutive_tcp_failures",
      consecutive_failures: 2,
    }),
    { state: "degraded", tone: "yellow", label: "退化", reasonText: "连续 2 次 TCP 失败" },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({
      egress_type: "socks5",
      health_state: "degraded",
      health_reason: "udp_probe_failing",
      last_udp_ok: false,
    }),
    { state: "degraded", tone: "yellow", label: "退化", reasonText: "UDP 探测异常" },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({
      egress_type: "socks5",
      health_state: "unhealthy",
      health_reason: "consecutive_tcp_failures",
      consecutive_failures: 3,
      last_ok: false,
    }),
    { state: "unhealthy", tone: "red", label: "异常", reasonText: "连续 3 次 TCP 失败" },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "direct", health_state: "unmonitored", monitored: false }),
    { state: "unmonitored", tone: "gray", label: "未监测", reasonText: null },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "socks5", health_state: "unknown", sample_stale: true, health_reason: "sample_stale" }),
    { state: "unknown", tone: "gray", label: "样本过期", reasonText: null },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "socks5", health_state: "unknown", sample_stale: false, health_reason: "probe_config_incomplete" }),
    { state: "unknown", tone: "gray", label: "配置缺失", reasonText: null },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "socks5", health_state: "unknown", sample_stale: false, health_reason: "no_samples" }),
    { state: "unknown", tone: "gray", label: "待探测", reasonText: null },
  );
  assert.deepStrictEqual(
    logic.resolveEgressHealthMeta({ egress_type: "socks5", health_state: "healthy", disabled: true, manual_disabled: true }),
    { state: "disabled", tone: "gray", label: "已禁用", reasonText: null },
  );

  // Legacy snapshots without health_state fall back cleanly via last_ok / egress_type.
  assert.equal(logic.resolveEgressHealthMeta({ egress_type: "socks5", last_ok: true }).state, "healthy");
  assert.equal(logic.resolveEgressHealthMeta({ egress_type: "socks5", last_ok: false }).state, "unhealthy");
  assert.equal(logic.resolveEgressHealthMeta({ egress_type: "direct", last_ok: null }).state, "unmonitored");
  assert.equal(logic.resolveEgressHealthMeta({ egress_type: "socks5", last_ok: null }).state, "unknown");

  // formatEgressTrafficSummary covers empty, < 5 samples avg fallback, >= 5 samples P95, and > 5% fail warning.
  const emptyTraffic = logic.formatEgressTrafficSummary({
    window_seconds: 600,
    tcp_connect_ok: 0,
    tcp_connect_timeout: 0,
    tcp_connect_error: 0,
    tcp_connect_total: 0,
    tcp_connect_fail_rate: null,
    tcp_connect_avg_ms: null,
    tcp_connect_p50_ms: null,
    tcp_connect_p95_ms: null,
  });
  assert.equal(emptyTraffic.hasTraffic, false);
  assert.equal(emptyTraffic.latencyLabel, "暂无流量");

  assert.equal(logic.formatEgressTrafficSummary(null).latencyLabel, "暂无流量");

  const smallTraffic = logic.formatEgressTrafficSummary({
    window_seconds: 600,
    tcp_connect_ok: 4,
    tcp_connect_timeout: 0,
    tcp_connect_error: 0,
    tcp_connect_total: 4,
    tcp_connect_fail_rate: 0,
    tcp_connect_avg_ms: 21.4,
    tcp_connect_p50_ms: 20.1,
    tcp_connect_p95_ms: null,
  });
  assert.equal(smallTraffic.hasTraffic, true);
  assert.equal(smallTraffic.latencyLabel, "均 21ms");
  assert.equal(smallTraffic.failRateLabel, "失败率 0%");
  assert.equal(smallTraffic.countLabel, "4 次");
  assert.equal(smallTraffic.isHighFailure, false);

  const busyTraffic = logic.formatEgressTrafficSummary({
    window_seconds: 600,
    tcp_connect_ok: 18,
    tcp_connect_timeout: 1,
    tcp_connect_error: 1,
    tcp_connect_total: 20,
    tcp_connect_fail_rate: 10,
    tcp_connect_avg_ms: 34.2,
    tcp_connect_p50_ms: 29.0,
    tcp_connect_p95_ms: 78.6,
  });
  assert.equal(busyTraffic.hasTraffic, true);
  assert.equal(busyTraffic.latencyLabel, "P95 79ms");
  assert.equal(busyTraffic.failRateLabel, "失败率 10%");
  assert.equal(busyTraffic.countLabel, "20 次");
  assert.equal(busyTraffic.isHighFailure, true);
});

test("node proxy badge, issue suffix, detail health, and filter support degraded, sample_stale, and monitored direct", () => {
  const nodesLogic = loadTsModule("features/nodes/logic.ts");
  const proxyLogic = loadTsModule("features/proxy/logic.ts");
  const base = {
    port: 38001,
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
    health_reason: null,
    sample_stale: false,
    last_ok: true,
    last_latency_ms: 32,
    last_tcp_rtt_ms: 32,
    last_udp_ok: null,
    last_udp_rtt_ms: null,
  };

  // Degraded SOCKS5 node
  const degradedProxy = {
    ...base,
    health_state: "degraded",
    health_reason: "udp_probe_failing",
    last_tcp_rtt_ms: 28,
    last_udp_ok: false,
    last_udp_rtt_ms: null,
  };
  const degradedBadge = nodesLogic.formatNodeProxyBadge(degradedProxy, false);
  assert.equal(degradedBadge.label, ":38001 · HK-1 · 28ms 退化");
  assert.equal(degradedBadge.tone, "warn");
  assert.equal(degradedBadge.squareTone, "yellow");
  assert.ok(degradedBadge.title.includes("UDP 探测异常"));

  const degradedSuffix = nodesLogic.formatNodeProxyIssueSuffix(degradedProxy, false);
  assert.equal(degradedSuffix.label, "代理退化");
  assert.equal(degradedSuffix.tone, "warn");

  const degradedDetail = nodesLogic.formatNodeProxyDetailHealth(degradedProxy, false);
  assert.equal(degradedDetail.isIssue, true);
  assert.ok(degradedDetail.text.includes("退化"));
  assert.ok(degradedDetail.text.includes("UDP 探测异常"));
  assert.ok(degradedDetail.text.includes("TCP 28 ms"));
  assert.ok(degradedDetail.text.includes("UDP 失败"));

  assert.equal(nodesLogic.nodeMatchesProxyFilter({ core_id: "Core_1", node_id: 1, index: 1, name: "n1", proxy: degradedProxy }, "unavailable"), true);
  assert.equal(proxyLogic.isProxyNodeIssue({ core_id: "Core_1", node_id: 1, index: 1, name: "n1", proxy: degradedProxy }), true);

  // Stale unknown node
  const staleProxy = {
    ...base,
    health_state: "unknown",
    health_reason: "sample_stale",
    sample_stale: true,
    last_ok: null,
    last_latency_ms: null,
    last_tcp_rtt_ms: null,
  };
  assert.equal(nodesLogic.nodeProxyHealthLabel(staleProxy), "探测过期");
  const staleBadge = nodesLogic.formatNodeProxyBadge(staleProxy, false);
  assert.equal(staleBadge.label, ":38001 · HK-1 · 探测过期");
  assert.equal(staleBadge.tone, "muted");
  assert.equal(staleBadge.squareTone, "gray");

  // Monitored direct egress states (healthy / degraded / unhealthy) vs unmonitored direct
  const directBase = {
    ...base,
    primary_slot_id: "slot_d",
    primary_egress_id: "direct_1",
    primary_egress_name: "Direct_1",
    active_egress_id: "direct_1",
    active_egress_name: "Direct_1",
    active_egress_type: "direct",
  };
  const directHealthy = nodesLogic.formatNodeProxyBadge({
    ...directBase,
    health_state: "healthy",
    last_latency_ms: 16,
    last_tcp_rtt_ms: 16,
  }, false);
  assert.equal(directHealthy.label, ":38001 · 直连 · 16ms");
  assert.equal(directHealthy.tone, "normal");
  assert.equal(directHealthy.squareTone, "green");
  assert.equal(nodesLogic.formatNodeProxyIssueSuffix({ ...directBase, health_state: "healthy", last_latency_ms: 16 }, false), null);

  const directDegraded = {
    ...directBase,
    health_state: "degraded",
    health_reason: "consecutive_tcp_failures",
    last_latency_ms: null,
    last_tcp_rtt_ms: null,
  };
  const directDegradedBadge = nodesLogic.formatNodeProxyBadge(directDegraded, false);
  assert.equal(directDegradedBadge.label, ":38001 · 直连 · 退化");
  assert.equal(directDegradedBadge.tone, "warn");
  assert.equal(directDegradedBadge.squareTone, "yellow");
  assert.equal(nodesLogic.formatNodeProxyIssueSuffix(directDegraded, false).label, "直连退化");

  const directUnhealthy = {
    ...directBase,
    health_state: "unhealthy",
    health_reason: "consecutive_tcp_failures",
    last_ok: false,
    last_latency_ms: null,
    last_tcp_rtt_ms: null,
  };
  const directUnhealthyBadge = nodesLogic.formatNodeProxyBadge(directUnhealthy, false);
  assert.equal(directUnhealthyBadge.label, ":38001 · 直连 · 异常");
  assert.equal(directUnhealthyBadge.tone, "warn");
  assert.equal(directUnhealthyBadge.squareTone, "orange");
  assert.equal(nodesLogic.formatNodeProxyIssueSuffix(directUnhealthy, false).label, "直连异常");
});

test("isProbeRoundCompleted handles matching instance_id, gateway restart instance change, and legacy null fields", () => {
  const { isProbeRoundCompleted } = loadTsModule("features/proxy/logic.ts");

  assert.equal(isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: 4 }, 5, "inst-1"), false);
  assert.equal(isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: 5 }, 5, "inst-1"), true);
  assert.equal(isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: 6 }, 5, "inst-1"), true);

  // Gateway restarted with a new instance_id -> old target round must not be marked completed.
  assert.equal(isProbeRoundCompleted({ instance_id: "inst-2", monitor_probe_round: 5 }, 5, "inst-1"), false);
  assert.equal(isProbeRoundCompleted({ instance_id: null, monitor_probe_round: 5 }, 5, "inst-1"), false);

  // Legacy gateway returning null / missing monitor_probe_round -> returns false.
  assert.equal(isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: null }, 1, "inst-1"), false);
  assert.equal(isProbeRoundCompleted({ instance_id: "inst-1" }, 1, "inst-1"), false);
  assert.equal(isProbeRoundCompleted(null, 1, "inst-1"), false);
});

test("validateMonitorTargetHost and validateProxySettings enforce backend target_host rules", () => {
  const {
    createDefaultCoreProxyConfig,
    normalizeProxySettings,
    validateMonitorTargetHost,
    validateProxySettings,
  } = loadTsModule("features/settings/proxyLogic.ts");

  for (const validHost of [
    "223.5.5.5",
    " 1.12.12.12 ",
    "127.0.0.1",
    "::1",
    "2001:db8::1",
    "::ffff:127.0.0.1",
    "localhost",
    "localhost.",
    "www.baidu.com",
    "www.baidu.com.",
    "sub-1.example.com",
  ]) {
    assert.equal(validateMonitorTargetHost(validHost), null, `expected valid target_host: ${validHost}`);
  }

  for (const invalidHost of [
    "",
    "   ",
    "https://www.baidu.com/",
    "http://223.5.5.5",
    "www.baidu.com/path",
    "223.5.5.5:443",
    "[::1]:443",
    "[::1]",
    "www.baidu.com:443",
    "0.0.0.0",
    "::",
    "0:0:0:0:0:0:0:0",
    "::ffff:0.0.0.0",
    "::ffff:0:0",
    "fe80::1%eth0",
    "999.999.999.999",
    "1.2.3",
    "12345",
    "223.5.5.5.",
    "www.baidu.com..",
    ".baidu.com",
    "-bad.example.com",
    "bad host.com",
    "bad_host.example.com",
  ]) {
    assert.notEqual(validateMonitorTargetHost(invalidHost), null, `expected invalid target_host: ${invalidHost}`);
  }

  const core = createDefaultCoreProxyConfig("Core_1");
  const validSettings = normalizeProxySettings({
    schema_version: 1,
    egresses: [],
    receivers: [],
    cores: {
      Core_1: {
        ...core,
        monitor: { ...core.monitor, target_host: "www.baidu.com." },
      },
    },
  });
  assert.deepStrictEqual(validateProxySettings(validSettings, [{ id: "Core_1", name: "C1" }]), []);

  validSettings.cores.Core_1.monitor.target_host = "https://www.baidu.com/";
  const urlErrors = validateProxySettings(validSettings, [{ id: "Core_1", name: "C1" }]);
  assert.ok(urlErrors.some((item) => item.includes("核心 Core_1") && item.includes("探测目标主机")));

  validSettings.cores.Core_1.monitor.target_host = "223.5.5.5:443";
  const portErrors = validateProxySettings(validSettings, [{ id: "Core_1", name: "C1" }]);
  assert.ok(portErrors.some((item) => item.includes("核心 Core_1") && item.includes("探测目标主机")));
});

test("Phase A fixes: recovering_from_failures, sample_stale suffix, dual/single TCP failure detail, probe instance guard, ok_samples null, traffic title, and dashboard monitored total", () => {
  const nodesLogic = loadTsModule("features/nodes/logic.ts");
  const proxyLogic = loadTsModule("features/proxy/logic.ts");
  const dashboardLogic = loadTsModule("features/dashboard/logic.ts");

  assert.equal(nodesLogic.formatProxyHealthReason("recovering_from_failures"), "恢复确认中");
  assert.deepStrictEqual(
    proxyLogic.resolveEgressHealthMeta({
      egress_type: "socks5",
      health_state: "unhealthy",
      health_reason: "recovering_from_failures",
      consecutive_failures: 0,
      last_ok: true,
    }),
    { state: "unhealthy", tone: "red", label: "异常", reasonText: "恢复确认中" },
  );

  const baseProxy = {
    port: 38001,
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
    health_reason: null,
    sample_stale: false,
    last_ok: true,
    last_tcp_ok: true,
    last_latency_ms: 25,
    last_tcp_rtt_ms: 25,
    last_udp_ok: null,
    last_udp_rtt_ms: null,
  };

  // sample_stale issue suffix for socks5 and direct
  const staleSocksSuffix = nodesLogic.formatNodeProxyIssueSuffix({
    ...baseProxy,
    health_state: "unknown",
    health_reason: "sample_stale",
    sample_stale: true,
    last_ok: null,
    last_tcp_ok: null,
    last_latency_ms: null,
    last_tcp_rtt_ms: null,
  }, false);
  assert.equal(staleSocksSuffix.label, "探测过期");
  assert.equal(staleSocksSuffix.tone, "warn");

  const staleDirectSuffix = nodesLogic.formatNodeProxyIssueSuffix({
    ...baseProxy,
    active_egress_type: "direct",
    health_state: "unknown",
    health_reason: "sample_stale",
    sample_stale: true,
    last_ok: null,
    last_tcp_ok: null,
    last_latency_ms: null,
    last_tcp_rtt_ms: null,
  }, false);
  assert.equal(staleDirectSuffix.label, "直连过期");
  assert.equal(staleDirectSuffix.tone, "warn");

  assert.equal(nodesLogic.formatNodeProxyIssueSuffix({
    ...baseProxy,
    health_state: "unknown",
    sample_stale: false,
  }, false), null);

  // formatNodeProxyDetailHealth: dual TCP+UDP failure, single TCP failure (with & without UDP), and recovering_from_failures
  const dualFailDetail = nodesLogic.formatNodeProxyDetailHealth({
    ...baseProxy,
    health_state: "unhealthy",
    health_reason: "consecutive_tcp_failures",
    last_ok: false,
    last_tcp_ok: false,
    last_tcp_rtt_ms: null,
    last_latency_ms: null,
    last_udp_ok: false,
    last_udp_rtt_ms: null,
  }, false);
  assert.equal(dualFailDetail.isIssue, true);
  assert.ok(dualFailDetail.text.includes("TCP 失败"), dualFailDetail.text);
  assert.ok(dualFailDetail.text.includes("UDP 失败"), dualFailDetail.text);

  const singleTcpFailNoUdp = nodesLogic.formatNodeProxyDetailHealth({
    ...baseProxy,
    health_state: "unhealthy",
    health_reason: "consecutive_tcp_failures",
    last_ok: false,
    last_tcp_ok: false,
    last_tcp_rtt_ms: null,
    last_latency_ms: null,
  }, false);
  assert.equal(singleTcpFailNoUdp.isIssue, true);
  assert.ok(singleTcpFailNoUdp.text.includes("TCP 失败"), singleTcpFailNoUdp.text);

  const singleTcpFailWithUdpOk = nodesLogic.formatNodeProxyDetailHealth({
    ...baseProxy,
    health_state: "unhealthy",
    health_reason: "consecutive_tcp_failures",
    last_ok: false,
    last_tcp_ok: false,
    last_tcp_rtt_ms: null,
    last_latency_ms: 42,
    last_udp_ok: true,
    last_udp_rtt_ms: 42,
  }, false);
  assert.ok(singleTcpFailWithUdpOk.text.includes("TCP 失败"), singleTcpFailWithUdpOk.text);
  assert.ok(singleTcpFailWithUdpOk.text.includes("UDP 42 ms"), singleTcpFailWithUdpOk.text);

  const recoveringDetail = nodesLogic.formatNodeProxyDetailHealth({
    ...baseProxy,
    health_state: "unhealthy",
    health_reason: "recovering_from_failures",
    last_ok: true,
    last_tcp_ok: true,
    last_tcp_rtt_ms: 25,
  }, false);
  assert.equal(recoveringDetail.isIssue, true);
  assert.ok(recoveringDetail.text.includes("恢复确认中"), recoveringDetail.text);
  assert.ok(recoveringDetail.text.includes("TCP 25 ms"), recoveringDetail.text);

  // evaluateProbeRoundStatus, resolveProbeExpectedInstanceId, and strict expectedInstanceId check in isProbeRoundCompleted
  assert.equal(proxyLogic.resolveProbeExpectedInstanceId("inst-resp", "inst-rt"), "inst-resp");
  assert.equal(proxyLogic.resolveProbeExpectedInstanceId(null, "inst-rt"), "inst-rt");
  assert.equal(proxyLogic.resolveProbeExpectedInstanceId("", null), null);

  assert.equal(proxyLogic.evaluateProbeRoundStatus({ instance_id: "inst-1", monitor_probe_round: 5 }, 5, "inst-1"), "completed");
  assert.equal(proxyLogic.evaluateProbeRoundStatus({ instance_id: "inst-1", monitor_probe_round: 4 }, 5, "inst-1"), "pending");
  assert.equal(proxyLogic.evaluateProbeRoundStatus({ instance_id: "inst-2", monitor_probe_round: 1 }, 5, "inst-1"), "restarted");
  assert.equal(proxyLogic.evaluateProbeRoundStatus({ instance_id: "inst-1", monitor_probe_round: 5 }, 5, null), "pending");
  assert.equal(proxyLogic.isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: 5 }, 5, null), false);
  assert.equal(proxyLogic.isProbeRoundCompleted({ instance_id: "inst-1", monitor_probe_round: 5 }, 5, ""), false);

  // Legacy ok_samples: null handling & traffic tooltip wording
  assert.equal(proxyLogic.formatProxyWindowSampleCount({ samples: 10, ok_samples: null }), "n=10");
  assert.equal(proxyLogic.formatProxyWindowSampleCount({ samples: 10, ok_samples: undefined }), "n=10");
  assert.equal(proxyLogic.formatProxyWindowSampleCount({ samples: 10, ok_samples: 0 }), "0/10");
  assert.equal(proxyLogic.formatProxyWindowSampleCount({ samples: 10, ok_samples: 10 }), "10/10");
  assert.equal(proxyLogic.formatProxyWindowSampleCount({ samples: 0, ok_samples: 0 }), "0 样本");

  assert.ok(proxyLogic.formatEgressTrafficSummary(null).title.includes("近 10m 经该出口的端到端真实 TCP 建连（含代理握手"));
  assert.ok(
    proxyLogic.formatEgressTrafficSummary({
      window_seconds: 600,
      tcp_connect_ok: 3,
      tcp_connect_timeout: 0,
      tcp_connect_error: 0,
      tcp_connect_total: 3,
      tcp_connect_fail_rate: 0,
      tcp_connect_avg_ms: 19,
      tcp_connect_p50_ms: 19,
      tcp_connect_p95_ms: null,
    }).title.includes("近 10m 经该出口的端到端真实 TCP 建连（含代理握手"),
  );

  // Dashboard proxy summary denominator & degraded square tone
  assert.equal(
    dashboardLogic.resolveProxySummaryMonitoredTotal({
      egress_total: 6,
      egress_monitored_total: 5,
      egress_unmonitored: 1,
    }),
    5,
  );
  assert.equal(
    dashboardLogic.resolveProxySummaryMonitoredTotal({
      egress_total: 6,
      egress_unmonitored: 1,
    }),
    5,
  );
  assert.equal(
    dashboardLogic.resolveProxySummaryMonitoredTotal({
      egress_total: 1,
      egress_monitored_total: 0,
      egress_unmonitored: 1,
    }),
    0,
  );

  const dashSummaryBase = {
    configured_cores: 1,
    enabled_cores: 1,
    running_cores: 1,
    offline_or_error_cores: 0,
    restart_required_cores: 0,
    active_connections: 0,
    egress_total: 6,
    egress_monitored_total: 5,
    egress_healthy: 4,
    egress_degraded: 1,
    egress_unhealthy: 0,
    egress_unmonitored: 1,
    egress_disabled: 0,
    ddns_error_cores: 0,
  };
  assert.equal(dashboardLogic.resolveProxySummarySquareTone(dashSummaryBase), "yellow");
  assert.equal(dashboardLogic.resolveProxySummarySquareTone({ ...dashSummaryBase, egress_degraded: 0, egress_healthy: 5 }), "green");
  assert.equal(dashboardLogic.resolveProxySummarySquareTone({ ...dashSummaryBase, offline_or_error_cores: 1 }), "red");
});

test("binding preview debounce guard (#110) and unified egress_id + pinned_* filtering (#111)", () => {
  const nodesLogic = loadTsModule("features/nodes/logic.ts");
  const proxyLogic = loadTsModule("features/proxy/logic.ts");

  // #110: stale host check during 350ms debounce window
  assert.equal(proxyLogic.isBindingPreviewHostStale("172.16.1.3", "172.16.1.2"), true);
  assert.equal(proxyLogic.isBindingPreviewHostStale(" 172.16.1.2 ", "172.16.1.2"), false);
  assert.equal(proxyLogic.isBindingPreviewHostStale("", null), false);
  assert.equal(proxyLogic.isBindingPreviewHostStale("172.16.1.2", null), true);

  // #111: duplicate egress names stay distinct by egress_id and offline pinned egress stays visible
  const nodes = [
    {
      core_id: "Core_1",
      node_id: 1,
      node_key: "Core_1:1",
      index: 1,
      name: "节点一",
      plan_id: null,
      group_id: null,
      proxy: {
        port: 38001,
        gateway_enabled: true,
        gateway_state: "running",
        status_stale: false,
        primary_slot_id: "s1",
        primary_egress_id: "hk_a",
        primary_egress_name: "香港专线",
        active_egress_id: "hk_a",
        active_egress_name: "香港专线",
        active_egress_type: "socks5",
        is_fallback: false,
        unavailable_reason: null,
        health_state: "healthy",
        last_ok: true,
        last_latency_ms: 20,
        pinned_slot_id: "s1",
        pinned_egress_id: "hk_a",
        pinned_egress_name: "香港专线",
      },
    },
    {
      core_id: "Core_1",
      node_id: 2,
      node_key: "Core_1:2",
      index: 2,
      name: "节点二",
      plan_id: null,
      group_id: null,
      proxy: {
        port: 38002,
        gateway_enabled: true,
        gateway_state: "offline",
        status_stale: true,
        primary_slot_id: null,
        primary_egress_id: null,
        primary_egress_name: null,
        active_egress_id: null,
        active_egress_name: null,
        active_egress_type: null,
        is_fallback: false,
        unavailable_reason: null,
        health_state: "offline",
        last_ok: null,
        last_latency_ms: null,
        pinned_slot_id: "s2",
        pinned_egress_id: "hk_b",
        pinned_egress_name: "香港专线",
      },
    },
    {
      core_id: "Core_1",
      node_id: 3,
      node_key: "Core_1:3",
      index: 3,
      name: "节点三",
      plan_id: null,
      group_id: null,
      proxy: {
        port: 38003,
        gateway_enabled: true,
        gateway_state: "offline",
        status_stale: true,
        primary_slot_id: null,
        primary_egress_id: null,
        primary_egress_name: null,
        active_egress_id: null,
        active_egress_name: null,
        active_egress_type: null,
        is_fallback: false,
        unavailable_reason: null,
        health_state: "offline",
        last_ok: null,
        last_latency_ms: null,
        pinned_slot_id: "s3",
        pinned_egress_id: "jp_pin",
        pinned_egress_name: "日本固定 (198.51.100.9)",
      },
    },
  ];

  const options = nodesLogic.collectNodeProxyEgressOptions(nodes);
  assert.deepStrictEqual(options, [
    { id: "jp_pin", label: "日本固定 (198.51.100.9)" },
    { id: "hk_a", label: "香港专线" },
    { id: "hk_b", label: "香港专线" },
  ]);

  // Shared helper matches proxy page options
  assert.deepStrictEqual(proxyLogic.collectProxyNodeEgressFilterOptions(nodes), options);

  // Duplicate names get disambiguated with egress_id; IP is masked in privacyMode
  assert.equal(nodesLogic.formatNodeProxyEgressOptionLabel(options[1], options, false), "香港专线 (hk_a)");
  assert.equal(nodesLogic.formatNodeProxyEgressOptionLabel(options[2], options, false), "香港专线 (hk_b)");
  assert.equal(nodesLogic.formatNodeProxyEgressOptionLabel(options[0], options, true), "日本固定 (•••.•••.•••.•••)");
  assert.equal(nodesLogic.formatNodeProxyFilterLabel("egress-id:hk_b", true, options), "香港专线 (hk_b)");

  // resolveNodeProxyFilter keeps offline pinned egress active
  assert.equal(nodesLogic.resolveNodeProxyFilter("egress-id:jp_pin", options), "egress-id:jp_pin");
  assert.equal(nodesLogic.resolveNodeProxyFilter("egress-id:missing", options), "all");

  // Filtering by egress-id isolates duplicate-named egresses accurately
  assert.deepStrictEqual(nodesLogic.filterNodes(nodes, "", "egress-id:hk_a").map((n) => n.node_id), [1]);
  assert.deepStrictEqual(nodesLogic.filterNodes(nodes, "", "egress-id:hk_b").map((n) => n.node_id), [2]);
  assert.deepStrictEqual(nodesLogic.filterNodes(nodes, "", "egress-id:jp_pin").map((n) => n.node_id), [3]);
  assert.deepStrictEqual(proxyLogic.filterProxyCoreNodes(nodes, "Core_1", { egressIdFilter: "hk_b" }).map((n) => n.node_id), [2]);
  assert.deepStrictEqual(proxyLogic.filterProxyCoreNodes(nodes, "Core_1", { egressIdFilter: "jp_pin" }).map((n) => n.node_id), [3]);

  // Search covers pinned_egress_id / pinned_egress_name on nodes page too
  assert.deepStrictEqual(nodesLogic.filterNodes(nodes, "jp_pin", "all").map((n) => n.node_id), [3]);
  assert.deepStrictEqual(nodesLogic.filterNodes(nodes, "日本固定", "all").map((n) => n.node_id), [3]);
});

test("ProxyNodesSection resets egressFilter state when selected egress temporarily disappears", () => {
  const src = readFileSync(
    path.resolve(__dirname, "../src/features/proxy/ProxyNodesSection.tsx"),
    "utf8",
  );
  assert.match(
    src,
    /useEffect\(\(\) => \{\s*if \(egressFilter !== "all" && !egressOptions\.some\(\(opt\) => opt\.id === egressFilter\)\) \{\s*setEgressFilter\("all"\);\s*\}\s*\}, \[egressFilter, egressOptions\]\);/,
  );
  assert.match(
    src,
    /const effectiveEgressFilter = egressFilter !== "all" && egressOptions\.some\(\(opt\) => opt\.id === egressFilter\)\s*\?\s*egressFilter\s*:\s*"all";/,
  );
});

test("Wave 1-D proxy regressions: preview signature gating, error split, line-metrics days match, polling & empty states", () => {
  const React = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const proxyCss = readFileSync(path.resolve(__dirname, "../src/styles/proxy.css"), "utf8");
  const pageSrc = readFileSync(path.resolve(__dirname, "../src/features/proxy/ProxyPage.tsx"), "utf8");
  const modalSrc = readFileSync(path.resolve(__dirname, "../src/features/proxy/ProxyBindingModals.tsx"), "utf8");
  const metricsSrc = readFileSync(path.resolve(__dirname, "../src/features/proxy/ProxyLineMetricsSection.tsx"), "utf8");
  const {
    RestartGatewayConfirmModal,
    ExportReceiverConfirmModal,
    RevokeSourceConfirmModal,
  } = loadTsModule("features/proxy/ProxyModals.tsx");

  // Subnav divider, centered empty state, hairline row accent without border-left shift, aligned full-width topbar baseline.
  assert.match(proxyCss, /\.proxy-subnav-tab:not\(:first-child\)::before/);
  assert.match(proxyCss, /\.proxy-empty-state\.is-compact/);
  assert.match(proxyCss, /\.proxy-egress-row\.is-unhealthy\s*\{\s*box-shadow:\s*inset 2px 0 0 var\(--accent\);/);
  assert.match(proxyCss, /\.proxy-line-metric-row\.has-incidents\s*\{\s*box-shadow:\s*inset 2px 0 0 var\(--accent\);/);
  assert.match(proxyCss, /\.proxy-node-row\.has-issue\s*\{\s*box-shadow:\s*inset 2px 0 0 var\(--accent\);/);
  assert.doesNotMatch(proxyCss, /calc\(\(100% - 1560px\) \/ 2\)/);
  assert.match(proxyCss, /\.proxy-binding-toggles \.inline-check\s*\{\s*align-self:\s*center;/);

  // ProxyPage: onOpenProxySettings contract, onConsumeRequestedCore, retry restores loading, chained timeout poll, single orange restart button.
  assert.match(pageSrc, /onConsumeRequestedCore\?:\s*\(\) => void/);
  assert.match(pageSrc, /tab:\s*"emulator"/);
  assert.match(pageSrc, /tab:\s*"proxy",\s*proxyTab:\s*"cores"/);
  assert.match(pageSrc, /setLoading\(true\);\s*setError\(""\);\s*void loadProxyState\(\);/);
  assert.match(pageSrc, /window\.setTimeout\(\(\) => \{\s*timer = null;\s*void pollJob\(\);/s);
  assert.doesNotMatch(pageSrc, /window\.setInterval\(\(\) => void pollJob\(\)/);
  assert.match(pageSrc, /matchedDetail\.core_online && \(matchedDetail\.restart_required \|\| matchedDetail\.code_update_pending\)/);

  // ProxyBindingModals: signature match guard + split previewError/submitError so failed reload keeps submitError and clears stale preview.
  assert.match(modalSrc, /const \[previewError, setPreviewError\] = useState\(""\);/);
  assert.match(modalSrc, /const \[submitError, setSubmitError\] = useState\(""\);/);
  assert.match(modalSrc, /previewMatchesCurrent/);
  assert.match(modalSrc, /setPreviewState\(null\);\s*setPreviewError\(/s);
  assert.match(modalSrc, /if \(!preview \|\| !previewMatchesCurrent \|\| previewError \|\| loading \|\| applying\) return;/);

  // ProxyLineMetricsSection: matches metrics.days === days and coalesces same-target in-flight requests.
  assert.match(metricsSrc, /metrics\.core_id === coreId && metrics\.days === days/);
  assert.match(metricsSrc, /inFlightRef\.current\.coreId === coreId && inFlightRef\.current\.days === days/);

  // ProxyModals: neutral metadata panel instead of all-red modal-warning, no orange button clash on revoke modal.
  const restartHtml = renderToStaticMarkup(React.createElement(RestartGatewayConfirmModal, {
    snapshot: {
      coreId: "Core_1",
      coreName: "主核心",
      expectedInstanceId: "inst-1234567890",
      targetConfigVersion: "ver-1234567890",
      restartRequiredFields: ["shadowsocks.method"],
      codeUpdatePending: true,
      canSubmit: true,
    },
    stale: false,
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(restartHtml.includes("proxy-impact-neutral"));
  assert.ok(restartHtml.includes("impact-warning warning"));

  const exportHtml = renderToStaticMarkup(React.createElement(ExportReceiverConfirmModal, {
    receiver: {
      id: "r1",
      name: "VPS 1",
      protocolVersion: 2,
      transport: "tcp",
      config: { host: "example.com", ddns_api_port_lan: 9051, ddns_api_port_wan: 9052 },
    },
    privacyMode: false,
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(exportHtml.includes("proxy-impact-neutral"));

  const revokeHtml = renderToStaticMarkup(React.createElement(RevokeSourceConfirmModal, {
    snapshot: {
      receiverId: "r1",
      receiverName: "VPS 1",
      sourceId: "broadband_a",
      activeBoundCoreNames: ["主核心 (Core_1)"],
    },
    privacyMode: false,
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(revokeHtml.includes("proxy-impact-neutral"));
  assert.ok(revokeHtml.includes('class="dark-button"'));
  assert.ok(!revokeHtml.includes('class="primary-button"'));
});
