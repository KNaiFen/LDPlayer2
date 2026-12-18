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
