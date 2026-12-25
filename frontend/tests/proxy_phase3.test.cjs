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

test("revokeProxyReceiverSource calls encoded endpoint with POST JSON body", async (t) => {
  const api = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: (k) => (k === api.AUTH_KEY ? "bearer-test" : null) });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      json: async () => ({
        ok: true,
        receiver_id: "hk/v2",
        source_id: "broadband_a",
        changed: true,
        sources: { broadband_b: "198.51.100.2" },
      }),
    };
  });

  const res = await api.revokeProxyReceiverSource("hk/v2", "broadband_a");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/proxy/receivers/hk%2Fv2/revoke-source");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.body, JSON.stringify({ source_id: "broadband_a" }));
  assert.deepStrictEqual(res, {
    ok: true,
    receiver_id: "hk/v2",
    source_id: "broadband_a",
    changed: true,
    sources: { broadband_b: "198.51.100.2" },
  });
});

test("operationalEventDisplayText formats proxy_ddns_source_revoked with fallback and privacy masking", () => {
  const { operationalEventDisplayText } = loadTsModule("features/events/formatters.ts");

  assert.equal(
    operationalEventDisplayText({
      id: 101,
      created_at: "2026-12-18T10:15:00Z",
      category: "proxy",
      severity: "info",
      core_id: null,
      node_id: null,
      node_key: null,
      action: "ddns_source_revoked",
      message: "DDNS source revocation confirmed",
      payload: { receiver_id: "hk_shared", receiver_name: "香港多线 VPS", source_id: "broadband_a" },
    }),
    "已从 Receiver 香港多线 VPS 撤销 DDNS 来源 broadband_a",
  );

  assert.equal(
    operationalEventDisplayText({
      id: 102,
      created_at: "2026-12-18T10:15:00Z",
      category: "proxy",
      severity: "info",
      core_id: null,
      node_id: null,
      node_key: null,
      action: "ddns_source_revoked",
      message: "",
      payload: { receiver_id: "hk_shared", source_id: "broadband_b" },
    }),
    "已从 Receiver hk_shared 撤销 DDNS 来源 broadband_b",
  );

  assert.equal(
    operationalEventDisplayText({
      id: 103,
      created_at: "2026-12-18T10:15:00Z",
      category: "proxy",
      severity: "info",
      core_id: null,
      node_id: null,
      node_key: null,
      action: "ddns_source_revoked",
      message: "",
      payload: {},
    }),
    "已从 Receiver 未知 Receiver 撤销 DDNS 来源 未知来源",
  );

  const masked = operationalEventDisplayText(
    {
      id: 104,
      created_at: "2026-12-18T10:15:00Z",
      category: "proxy",
      severity: "info",
      core_id: null,
      node_id: null,
      node_key: null,
      action: "ddns_source_revoked",
      message: "",
      payload: { receiver_id: "r1", receiver_name: "VPS 203.0.113.55", source_id: "broadband_a" },
    },
    { privacyMode: true },
  );
  assert.ok(!masked.includes("203.0.113.55"));
  assert.equal(masked, "已从 Receiver VPS •••.•••.•••.••• 撤销 DDNS 来源 broadband_a");
});

test("proxyLogic validates v1 single-core vs v2 multi-core unique source_id, paths, and inline conflicts", () => {
  const {
    collectDraftReceiverDdnsBindings,
    collectReceiverDdnsConflicts,
    createDefaultCoreProxyConfig,
    ddnsV2ApiPath,
    normalizeProxySettings,
    validateProxySettings,
  } = loadTsModule("features/settings/proxyLogic.ts");

  assert.equal(ddnsV2ApiPath("/sync-source-ip"), "/sync-source-ip/v2");
  assert.equal(ddnsV2ApiPath("/"), "/v2");

  const cores = [
    { id: "Core_1", name: "一线" },
    { id: "Core_2", name: "二线" },
  ];

  const makeCore = (id, sourceId, ddnsSlotEnabled = true) => {
    const cfg = createDefaultCoreProxyConfig(id);
    cfg.enabled = true;
    cfg.source_id = sourceId;
    cfg.shadowsocks.password = "secret-pass";
    cfg.ddns.enabled = true;
    cfg.slots = [{
      slot_id: "slot1",
      egress_type: "socks5",
      egress_id: "exitA",
      enabled: true,
      allow_fallback: false,
      monitor_enabled: true,
      ddns_enabled: ddnsSlotEnabled,
    }];
    return cfg;
  };

  const baseProxy = () => ({
    schema_version: 1,
    egresses: [{
      id: "exitA",
      name: "HK Exit",
      host: "203.0.113.10",
      port: 1080,
      receiver_id: "recv_shared",
    }],
    receivers: [{
      id: "recv_shared",
      name: "Shared VPS",
      host: "203.0.113.10",
      protocol_version: 2,
      ddns_api_port_lan: 9051,
      ddns_api_port_wan: 9051,
      token_configured: true,
      header_name: "X-SS2SOCKS5-Signature",
      timestamp_header_name: "X-SS2SOCKS5-Timestamp",
      max_clock_skew_seconds: 120,
      api_path: "/sync-source-ip",
      monitor_probe_path: "/monitor-probe",
    }],
    cores: {
      Core_1: makeCore("Core_1", "broadband_a"),
      Core_2: makeCore("Core_2", "broadband_b"),
    },
  });

  // Valid v2 multi-core config with distinct source_ids passes.
  const validV2 = normalizeProxySettings(baseProxy());
  assert.equal(validV2.receivers[0].protocol_version, 2);
  assert.deepStrictEqual(validateProxySettings(validV2, cores), []);

  // Duplicate source_id on v2 receiver is rejected.
  const dupSource = baseProxy();
  dupSource.cores.Core_2.source_id = "broadband_a";
  const dupErrors = validateProxySettings(normalizeProxySettings(dupSource), cores);
  assert.ok(dupErrors.some((e) => e.includes("v2 Receiver recv_shared 要求共享 DDNS 的 Core 使用互不相同的 source_id")));

  // Invalid source_id format when bound to active v2 DDNS is rejected.
  const badSource = baseProxy();
  badSource.cores.Core_2.source_id = "123_invalid";
  const badSourceErrors = validateProxySettings(normalizeProxySettings(badSource), cores);
  assert.ok(badSourceErrors.some((e) => e.includes("source_id") && e.includes("Core_2")));

  // Invalid protocol_version (3 / "2" / true) is rejected after normalization.
  for (const invalidVer of [0, 3, 2.5, "2", true]) {
    const badVer = baseProxy();
    badVer.receivers[0].protocol_version = invalidVer;
    const verErrors = validateProxySettings(normalizeProxySettings(badVer), cores);
    assert.ok(verErrors.some((e) => e.includes("protocol_version")), `expected error for ${String(invalidVer)}`);
  }

  // monitor_probe_path colliding with v2 path is rejected.
  const v2PathClash = baseProxy();
  v2PathClash.receivers[0].monitor_probe_path = "/sync-source-ip/v2";
  const pathErrors = validateProxySettings(normalizeProxySettings(v2PathClash), cores);
  assert.ok(pathErrors.some((e) => e.includes("/sync-source-ip/v2")));

  // Disabled core/ddns/slot does NOT trigger duplicate source_id rejection.
  const disabledSecond = baseProxy();
  disabledSecond.cores.Core_2.source_id = "broadband_a";
  disabledSecond.cores.Core_2.slots[0].ddns_enabled = false;
  assert.deepStrictEqual(validateProxySettings(normalizeProxySettings(disabledSecond), cores), []);

  // Inline bindings & conflict helpers for Receiver editor UI.
  const bindings = collectDraftReceiverDdnsBindings(dupSource);
  assert.deepStrictEqual(bindings.recv_shared, [
    { coreId: "Core_1", sourceId: "broadband_a" },
    { coreId: "Core_2", sourceId: "broadband_a" },
  ]);
  const dupInline = collectReceiverDdnsConflicts(dupSource.receivers[0], bindings.recv_shared);
  assert.ok(dupInline.some((msg) => msg.includes("broadband_a") && msg.includes("Core_1") && msg.includes("Core_2")));

  const v1Inline = collectReceiverDdnsConflicts({ protocol_version: 1 }, bindings.recv_shared);
  assert.ok(v1Inline.some((msg) => msg.includes("v1 仅支持单个 Core")));
});

test("proxy/logic validates source_id, resolves v2 receiver rows, freezes revoke snapshot, and masks IPv4", () => {
  const logic = loadTsModule("features/proxy/logic.ts");

  assert.deepStrictEqual(logic.validateRevokeSourceId("  broadband_a-1 "), { ok: true, sourceId: "broadband_a-1" });
  assert.equal(logic.validateRevokeSourceId("   ").ok, false);
  assert.equal(logic.validateRevokeSourceId("1broadband").ok, false);
  assert.equal(logic.validateRevokeSourceId("bad id").ok, false);
  assert.equal(logic.validateRevokeSourceId(`a${"b".repeat(64)}`).ok, false);

  assert.deepStrictEqual(
    logic.getReceiverRevokeCapability({
      protocol_version: 2,
      host: "203.0.113.10",
      ddns_api_port_wan: 9051,
      token_configured: true,
    }),
    { canRevoke: true, reason: "" },
  );
  const missingCap = logic.getReceiverRevokeCapability({
    protocol_version: 2,
    host: "",
    ddns_api_port_wan: null,
    token_configured: false,
  });
  assert.equal(missingCap.canRevoke, false);
  assert.ok(missingCap.reason.includes("主机地址") && missingCap.reason.includes("WAN API 端口") && missingCap.reason.includes("DDNS Token"));

  assert.equal(logic.formatReceiverWanAddress("203.0.113.10", 9051, true), "•••:9051");
  assert.equal(logic.formatReceiverWanAddress("203.0.113.10", 9051, false), "203.0.113.10:9051");

  // resolveReceiverRows merges detail runtime with overview revocation state and distinguishes null vs {}.
  const overviewReceivers = [
    {
      id: "r_v2",
      name: "香港 203.0.113.10",
      protocol_version: 2,
      host: "203.0.113.10",
      ddns_api_port_lan: 9051,
      ddns_api_port_wan: 9051,
      api_path: "/sync-source-ip",
      token_configured: true,
      bound_ddns_cores: [
        { core_id: "Core_1", name: "一线", source_id: "broadband_a", enabled: true },
        { core_id: "Core_2", name: "二线", source_id: "broadband_b", enabled: false },
      ],
      last_synced_sources: { broadband_a: "198.51.100.1", broadband_old: "198.51.100.2" },
      last_synced_at: 1766000000,
      last_revoked_sources: {},
      last_revoked_at: "2026-12-18T10:20:00+00:00",
    },
  ];
  const rows = logic.resolveReceiverRows(
    {
      ddns: {
        enabled: true,
        receivers: {
          r_v2: {
            name: "香港 203.0.113.10",
            endpoint: "http://203.0.113.10:9051/sync-source-ip",
            status: "synced",
            synced_ip: "198.51.100.1",
            last_synced_at: 1766000000,
            last_error: null,
            protocol_version: 2,
            active_sources: { broadband_a: "198.51.100.1", broadband_old: "198.51.100.2" },
          },
        },
      },
      receivers: [
        {
          id: "r_v2",
          name: "香港 203.0.113.10",
          host: "203.0.113.10",
          protocol_version: 2,
          ddns_api_port_lan: 9051,
          ddns_api_port_wan: 9051,
          token_configured: true,
          header_name: "X-Sig",
          timestamp_header_name: "X-Ts",
          max_clock_skew_seconds: 120,
          api_path: "/sync-source-ip",
          monitor_probe_path: "/monitor-probe",
        },
      ],
    },
    overviewReceivers,
  );
  assert.equal(rows.length, 1);
  assert.equal(rows[0].protocolVersion, 2);
  assert.deepStrictEqual(rows[0].activeSources, { broadband_a: "198.51.100.1", broadband_old: "198.51.100.2" });
  assert.deepStrictEqual(rows[0].lastRevokedSources, {});
  assert.equal(rows[0].canRevoke, true);

  // Snapshot freezes target and detects active bound core names only for enabled matching source_id.
  const snapshot = logic.createRevokeSourceSnapshot(overviewReceivers[0], "broadband_a");
  assert.deepStrictEqual(snapshot, {
    receiverId: "r_v2",
    receiverName: "香港 203.0.113.10",
    sourceId: "broadband_a",
    activeBoundCoreNames: ["一线 (Core_1)"],
  });
  overviewReceivers[0].bound_ddns_cores.push({ core_id: "Core_3", name: "三线", source_id: "broadband_a", enabled: true });
  assert.deepStrictEqual(snapshot.activeBoundCoreNames, ["一线 (Core_1)"]);

  const inactiveSnapshot = logic.createRevokeSourceSnapshot(overviewReceivers[0], "broadband_b");
  assert.deepStrictEqual(inactiveSnapshot.activeBoundCoreNames, []);

  // State updates and notices/errors.
  const updatedReceivers = logic.applyRevokeResultToReceivers(
    overviewReceivers,
    { receiver_id: "r_v2", sources: { broadband_a: "198.51.100.1" } },
    "2026-12-18T10:30:00Z",
  );
  assert.deepStrictEqual(updatedReceivers[0].last_revoked_sources, { broadband_a: "198.51.100.1" });
  assert.equal(updatedReceivers[0].last_revoked_at, "2026-12-18T10:30:00Z");

  const noticeRemoved = logic.formatRevokeSuccessNotice(
    "香港 203.0.113.10",
    { source_id: "broadband_old", changed: true, sources: { broadband_a: "198.51.100.1" } },
    true,
  );
  assert.ok(noticeRemoved.includes("已移除"));
  assert.ok(!noticeRemoved.includes("203.0.113.10"));

  const noticeIdempotent = logic.formatRevokeSuccessNotice(
    "香港",
    { source_id: "broadband_old", changed: false, sources: {} },
    false,
  );
  assert.ok(noticeIdempotent.includes("来源本就不存在（幂等确认）"));

  const timeoutErr = Object.assign(
    new Error(JSON.stringify({ detail: "Receiver timed out; it may have applied the change. Retrying is idempotent." })),
    { status: 503 },
  );
  assert.equal(
    logic.formatRevokeErrorMessage(timeoutErr, true),
    "请求超时，远端可能已提交变更，可安全重试撤销",
  );

  const badGatewayErr = Object.assign(
    new Error(JSON.stringify({ detail: "bad response from 203.0.113.10:9051" })),
    { status: 502 },
  );
  const badGatewayMasked = logic.formatRevokeErrorMessage(badGatewayErr, true);
  assert.ok(!badGatewayMasked.includes("203.0.113.10"));
  assert.ok(badGatewayMasked.includes("•••.•••.•••.•••"));

  // IPv6 literals are masked without corrupting ISO timestamps or node keys.
  const privacy = loadTsModule("features/shared/privacy.ts");
  assert.equal(
    privacy.maskIpsInText("VPS [2001:db8::1]:9051 / 2001:db8::2 at 2026-12-18T10:20:00+00:00 Core_1:1", true),
    "VPS [•••:•••]:9051 / •••:••• at 2026-12-18T10:20:00+00:00 Core_1:1",
  );
  assert.equal(privacy.maskIpsInText("2001:db8::1", false), "2001:db8::1");
});

test("receiver transport normalizes, validates, preserves HTTP fields on switch, and masks tcp endpoints", () => {
  const {
    createDefaultProxyReceiver,
    normalizeProxySettings,
    validateProxySettings,
  } = loadTsModule("features/settings/proxyLogic.ts");
  const proxyLogic = loadTsModule("features/proxy/logic.ts");
  const cores = [{ id: "Core_1", name: "一线" }];

  // Default receiver uses http transport.
  const created = createDefaultProxyReceiver([], "tok-abc", []);
  assert.equal(created.transport, "http");

  const makeProxy = (transport) => ({
    schema_version: 1,
    egresses: [],
    receivers: [{
      id: "recv_tcp",
      name: "TCP VPS",
      host: "203.0.113.20",
      protocol_version: 2,
      ...(transport === undefined ? {} : { transport }),
      ddns_api_port_lan: 9051,
      ddns_api_port_wan: 9052,
      token_configured: true,
      header_name: "X-Custom-Sig",
      timestamp_header_name: "X-Custom-Ts",
      max_clock_skew_seconds: 90,
      api_path: "/custom-sync",
      monitor_probe_path: "/custom-probe",
    }],
    cores: {},
  });

  // Missing / null / empty string normalize to "http".
  for (const emptyVal of [undefined, null, "", "   "]) {
    const normalized = normalizeProxySettings(makeProxy(emptyVal));
    assert.equal(normalized.receivers[0].transport, "http");
    assert.deepStrictEqual(validateProxySettings(normalized, cores), []);
  }

  // Switching http -> tcp -> http keeps all 4 HTTP-only fields intact.
  const tcpNorm = normalizeProxySettings(makeProxy("tcp"));
  assert.equal(tcpNorm.receivers[0].transport, "tcp");
  assert.equal(tcpNorm.receivers[0].api_path, "/custom-sync");
  assert.equal(tcpNorm.receivers[0].monitor_probe_path, "/custom-probe");
  assert.equal(tcpNorm.receivers[0].header_name, "X-Custom-Sig");
  assert.equal(tcpNorm.receivers[0].timestamp_header_name, "X-Custom-Ts");
  assert.deepStrictEqual(validateProxySettings(tcpNorm, cores), []);

  const roundTripHttp = normalizeProxySettings({
    ...tcpNorm,
    receivers: [{ ...tcpNorm.receivers[0], transport: "http" }],
  });
  assert.equal(roundTripHttp.receivers[0].transport, "http");
  assert.equal(roundTripHttp.receivers[0].api_path, "/custom-sync");
  assert.equal(roundTripHttp.receivers[0].monitor_probe_path, "/custom-probe");
  assert.equal(roundTripHttp.receivers[0].header_name, "X-Custom-Sig");
  assert.equal(roundTripHttp.receivers[0].timestamp_header_name, "X-Custom-Ts");

  // Invalid transport values are rejected.
  for (const badTransport of ["https", "grpc", "TCP", 123, true]) {
    const badNorm = normalizeProxySettings(makeProxy(badTransport));
    const errs = validateProxySettings(badNorm, cores);
    assert.ok(errs.some((msg) => msg.includes("transport")), `expected transport error for ${String(badTransport)}`);
  }

  // tcp:// endpoint fallback for v1 and v2 + privacy masking.
  assert.equal(proxyLogic.maskProxyEndpoint("tcp://203.0.113.20:9052", true), "tcp://•••:9052");
  assert.equal(proxyLogic.maskProxyEndpoint("tcp://203.0.113.20:9052/v2", true), "tcp://•••:9052/v2");
  assert.equal(proxyLogic.maskProxyEndpoint("tcp://[2001:db8::1]:9052/v2", true), "tcp://•••:9052/v2");
  assert.equal(proxyLogic.maskProxyEndpoint("tcp://203.0.113.20:9052/v2", false), "tcp://203.0.113.20:9052/v2");
  assert.equal(proxyLogic.formatReceiverTransportLabel("tcp"), "明文 TCP");
  assert.equal(proxyLogic.formatReceiverTransportLabel("http"), "HTTP");
  assert.equal(proxyLogic.formatReceiverTransportTag("tcp"), "TCP");
  assert.equal(proxyLogic.formatReceiverTransportTag("http"), "HTTP");

  const v1TcpRows = proxyLogic.resolveReceiverRows({
    ddns: { enabled: false, receivers: {} },
    receivers: [{
      id: "r_v1_tcp",
      name: "V1 TCP",
      host: "203.0.113.20",
      protocol_version: 1,
      transport: "tcp",
      ddns_api_port_lan: 9051,
      ddns_api_port_wan: 9052,
      token_configured: true,
      header_name: "X-Sig",
      timestamp_header_name: "X-Ts",
      max_clock_skew_seconds: 120,
      api_path: "/sync-source-ip",
      monitor_probe_path: "/monitor-probe",
    }],
  }, []);
  assert.equal(v1TcpRows[0].transport, "tcp");
  assert.equal(v1TcpRows[0].endpoint, "tcp://203.0.113.20:9052");

  const v2TcpRows = proxyLogic.resolveReceiverRows({
    ddns: { enabled: false, receivers: {} },
    receivers: [{
      id: "r_v2_tcp",
      name: "V2 TCP",
      host: "203.0.113.20",
      protocol_version: 2,
      transport: "tcp",
      ddns_api_port_lan: 9051,
      ddns_api_port_wan: 9052,
      token_configured: true,
      header_name: "X-Sig",
      timestamp_header_name: "X-Ts",
      max_clock_skew_seconds: 120,
      api_path: "/sync-source-ip",
      monitor_probe_path: "/monitor-probe",
    }],
  }, []);
  assert.equal(v2TcpRows[0].transport, "tcp");
  assert.equal(v2TcpRows[0].endpoint, "tcp://203.0.113.20:9052/v2");

  // Runtime-only row infers tcp transport when endpoint starts with tcp://.
  const runtimeTcpRows = proxyLogic.resolveReceiverRows({
    ddns: {
      enabled: true,
      receivers: {
        r_rt: {
          name: "RT TCP",
          endpoint: "tcp://203.0.113.21:9055/v2",
          status: "synced",
          synced_ip: "198.51.100.3",
          last_synced_at: 1766000000,
          last_error: null,
          protocol_version: 2,
        },
      },
    },
    receivers: [],
  }, []);
  assert.equal(runtimeTcpRows[0].transport, "tcp");
});

test("proxy modals display transport mode in export dialog and mask role=alert errors (#109)", () => {
  const React = require("react");
  const { renderToStaticMarkup } = require("react-dom/server");
  const {
    DisableEgressModal,
    ExportReceiverConfirmModal,
    ReleaseEgressModal,
  } = loadTsModule("features/proxy/ProxyModals.tsx");

  const sampleEgress = {
    egress_id: "hk_1",
    name: "香港 203.0.113.10",
    egress_type: "socks5",
    disabled: true,
    manual_disabled: true,
    auto_disabled: false,
  };

  const disableHtml = renderToStaticMarkup(React.createElement(DisableEgressModal, {
    egress: sampleEgress,
    privacyMode: true,
    error: "dial 203.0.113.10:1080 failed",
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(disableHtml.includes('role="alert"'));
  assert.ok(disableHtml.includes("•••.•••.•••.•••:1080"));
  assert.ok(!disableHtml.includes("203.0.113.10"));

  const releaseHtml = renderToStaticMarkup(React.createElement(ReleaseEgressModal, {
    egress: sampleEgress,
    privacyMode: true,
    error: "release denied from 198.51.100.8",
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(releaseHtml.includes('role="alert"'));
  assert.ok(releaseHtml.includes("•••.•••.•••.•••"));
  assert.ok(!releaseHtml.includes("198.51.100.8"));

  const exportTcpHtml = renderToStaticMarkup(React.createElement(ExportReceiverConfirmModal, {
    receiver: {
      id: "r_tcp",
      name: "VPS 203.0.113.10",
      protocolVersion: 2,
      transport: "tcp",
      config: {
        id: "r_tcp",
        name: "VPS 203.0.113.10",
        host: "203.0.113.10",
        protocol_version: 2,
        transport: "tcp",
        ddns_api_port_lan: 9051,
        ddns_api_port_wan: 9052,
        token_configured: true,
        header_name: "X-Sig",
        timestamp_header_name: "X-Ts",
        max_clock_skew_seconds: 120,
        api_path: "/sync-source-ip",
        monitor_probe_path: "/monitor-probe",
      },
      status: "synced",
      endpoint: "tcp://203.0.113.10:9052/v2",
      syncedIp: null,
      lastSyncedAt: null,
      lastError: null,
      activeSources: null,
      lastRevokedSources: null,
      lastRevokedAt: null,
      canExport: true,
      exportDisabledReason: "",
      canRevoke: true,
      revokeDisabledReason: "",
    },
    privacyMode: true,
    error: "export failed at 203.0.113.10",
    busy: false,
    onCancel: () => {},
    onConfirm: () => {},
  }));
  assert.ok(exportTcpHtml.includes("明文 TCP（TCP）"));
  assert.ok(exportTcpHtml.includes('role="alert"'));
  assert.ok(!exportTcpHtml.includes("203.0.113.10"));
  assert.ok(exportTcpHtml.includes("•••.•••.•••.•••"));
});
