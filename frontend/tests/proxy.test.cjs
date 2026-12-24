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

test("proxy API endpoints encode params, send JSON payloads, and export receiver config safely", async (t) => {
  const api = loadTsModule("api.ts");
  mockGlobal(t, "localStorage", { getItem: (k) => (k === api.AUTH_KEY ? "bearer-test" : null) });
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    calls.push({ url, init });
    if (String(url).includes("/export-config")) {
      return {
        ok: true,
        status: 200,
        headers: {
          get: (name) => (name.toLowerCase() === "content-disposition" ? 'attachment; filename="receiver-hk_1.json"' : null),
        },
        blob: async () => new Blob([JSON.stringify({ ddns: { token: "secret-should-not-leak" } })], {
          type: "application/json",
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true, accepted: true, op_id: "op-1" }),
    };
  });

  await api.fetchProxyOverview();
  await api.fetchProxyCoreDetail("Core 1/a");
  await api.triggerProxyProbe("Core_1");
  await api.triggerProxyDdnsSync("Core_1");
  await api.restartProxyGateway("Core_1", { expected_instance_id: "inst-1", target_config_version: "ver-2" });
  await assert.rejects(() => api.restartProxyGateway("Core_1"), /缺少网关实例或配置版本/);
  await assert.rejects(
    () => api.restartProxyGateway("Core_1", { expected_instance_id: "inst-1", target_config_version: "  " }),
    /缺少网关实例或配置版本/,
  );
  await assert.rejects(
    () => api.restartProxyGateway("Core_1", { expected_instance_id: "", target_config_version: "ver-2" }),
    /缺少网关实例或配置版本/,
  );
  await api.disableProxyEgress("Core_1", "exit/1", { duration_seconds: 3600, reason: "check" });
  await api.releaseProxyEgress("Core_1", "exit/1", { target: "manual", reason: "ok" });

  let downloaded = null;
  const exported = await api.exportProxyReceiverConfig("hk/1", (blob, filename) => {
    downloaded = { size: blob.size, filename };
  });

  assert.equal(calls.length, 8);
  assert.equal(calls[0].url, "/proxy/overview");
  assert.equal(calls[1].url, "/proxy/cores/Core%201%2Fa");
  assert.equal(calls[2].url, "/proxy/cores/Core_1/probe");
  assert.equal(calls[2].init.method, "POST");
  assert.equal(calls[3].url, "/proxy/cores/Core_1/ddns/sync");
  assert.equal(calls[4].url, "/proxy/cores/Core_1/restart");
  assert.equal(calls[4].init.body, JSON.stringify({ expected_instance_id: "inst-1", target_config_version: "ver-2" }));
  assert.equal(calls[5].url, "/proxy/cores/Core_1/egresses/exit%2F1/disable");
  assert.equal(calls[5].init.body, JSON.stringify({ duration_seconds: 3600, reason: "check" }));
  assert.equal(calls[6].url, "/proxy/cores/Core_1/egresses/exit%2F1/release");
  assert.equal(calls[6].init.body, JSON.stringify({ target: "manual", reason: "ok" }));
  assert.equal(calls[7].url, "/proxy/receivers/hk%2F1/export-config");
  assert.equal(calls[7].init.cache, "no-store");
  assert.deepStrictEqual(exported, { filename: "receiver-hk_1.json" });
  assert.ok(!JSON.stringify(exported).includes("secret-should-not-leak"));
  assert.equal(downloaded.filename, "receiver-hk_1.json");
  assert.ok(downloaded.size > 0);
});

test("proxy credential draft clearing, save rebase, and dirty comparison", () => {
  const settingsLogic = loadTsModule("features/settings/logic.ts");
  const proxyLogic = loadTsModule("features/settings/proxyLogic.ts");
  const { draftRowKey, keepDraftRowKey } = loadTsModule("features/settings/draftRowKey.ts");
  const {
    clearCredentialDraftFields,
    isSettingsDraftDirty,
    rebaseSettingsDraftAfterSave,
    settingsDraftFromResponse,
  } = settingsLogic;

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
      policies: [],
    },
    proxy: {
      schema_version: 1,
      egresses: [{
        id: "exitA", name: "香港出口", host: "10.0.0.2", port: 1080, username: "u1",
        password: "draft-password", clear_password: true,
        password_configured: true, password_fingerprint: "1234567890ab",
        receiver_id: "recvA", monitor_probe_host: null, monitor_probe_port: null,
      }],
      receivers: [{
        id: "recvA", name: "香港 VPS", host: "203.0.113.10", protocol_version: 1,
        ddns_api_port_lan: 9051, ddns_api_port_wan: 9051,
        token: "draft-receiver-token", token_configured: true, token_fingerprint: "fedcba098765",
        header_name: "X-SS2SOCKS5-Signature", timestamp_header_name: "X-SS2SOCKS5-Timestamp",
        max_clock_skew_seconds: 120, api_path: "/sync-source-ip", monitor_probe_path: "/monitor-probe",
      }],
      cores: {
        Core_1: {
          ...proxyLogic.createDefaultCoreProxyConfig("Core_1"),
          enabled: true,
          shadowsocks: {
            listen_host: "0.0.0.0", listen_port_start: 8388, listen_port_end: 8390,
            method: "aes-256-gcm", password: "draft-ss-password",
            password_configured: true, password_fingerprint: "abcdef123456",
          },
          slots: [{
            slot_id: "slotA", egress_type: "socks5", egress_id: "exitA",
            enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: true,
          }],
        },
      },
    },
  };

  const cleared = clearCredentialDraftFields(baseConfig);
  assert.strictEqual(cleared.proxy.egresses[0].password, undefined);
  assert.strictEqual(cleared.proxy.egresses[0].clear_password, undefined);
  assert.strictEqual(cleared.proxy.receivers[0].token, undefined);
  assert.strictEqual(cleared.proxy.cores.Core_1.shadowsocks.password, undefined);
  assert.strictEqual(cleared.proxy.egresses[0].password_configured, true);

  const responsePayload = {
    config: cleared,
    password_configured: true,
    smtp_password_configured: false,
    available_priorities: ["quick", "normal"],
    references: { modes: {}, groups: {}, plans: {} },
    recognition_references: { hashes: {}, regions: {}, click_targets: {} },
    warnings: [],
    field_groups: [],
    restart_required: false,
    replan_required: false,
    changed_fields: [],
    auth_session_invalidated: false,
  };
  const draft = settingsDraftFromResponse(responsePayload.config);
  assert.strictEqual(isSettingsDraftDirty(draft, responsePayload), false);

  draft.proxy.egresses[0].clear_password = true;
  assert.strictEqual(isSettingsDraftDirty(draft, responsePayload), true);

  // Concurrent edit while saving: user edits egress name and slot flag while credentials were submitted.
  const submitted = JSON.parse(JSON.stringify(baseConfig));
  const current = JSON.parse(JSON.stringify(submitted));
  const exitKey = draftRowKey(current.proxy.egresses[0]);
  const slotKey = draftRowKey(current.proxy.cores.Core_1.slots[0]);
  current.proxy.egresses[0] = keepDraftRowKey(current.proxy.egresses[0], { ...current.proxy.egresses[0], name: "香港出口-并发编辑" });
  current.proxy.cores.Core_1.slots[0] = keepDraftRowKey(current.proxy.cores.Core_1.slots[0], { ...current.proxy.cores.Core_1.slots[0], allow_fallback: true });

  const saved = settingsDraftFromResponse(cleared);
  const rebased = rebaseSettingsDraftAfterSave(saved, submitted, current);
  assert.strictEqual(rebased.proxy.egresses[0].name, "香港出口-并发编辑");
  assert.strictEqual(rebased.proxy.egresses[0].password, undefined);
  assert.strictEqual(rebased.proxy.egresses[0].clear_password, undefined);
  assert.strictEqual(rebased.proxy.receivers[0].token, undefined);
  assert.strictEqual(rebased.proxy.cores.Core_1.shadowsocks.password, undefined);
  assert.strictEqual(rebased.proxy.cores.Core_1.slots[0].allow_fallback, true);
  assert.strictEqual(draftRowKey(rebased.proxy.egresses[0]), exitKey);
  assert.strictEqual(draftRowKey(rebased.proxy.cores.Core_1.slots[0]), slotKey);
});

test("proxy settings pre-validation checks SS secrets, port ranges, auth pairing, and v1 DDNS single-core rule", () => {
  const proxyLogic = loadTsModule("features/settings/proxyLogic.ts");
  const { createDefaultCoreProxyConfig, validateProxySettings } = proxyLogic;

  const cores = [
    { id: "Core_1", name: "C1" },
    { id: "Core_2", name: "C2" },
  ];

  const baseCore1 = createDefaultCoreProxyConfig("Core_1");
  baseCore1.enabled = true;
  baseCore1.ddns.enabled = true;
  baseCore1.slots = [{
    slot_id: "slot1", egress_type: "socks5", egress_id: "exitA",
    enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: true,
  }];
  baseCore1.slot_overrides = { "8399": "missing_slot" };

  const baseCore2 = createDefaultCoreProxyConfig("Core_2");
  baseCore2.enabled = true;
  baseCore2.shadowsocks.password = "ss-secret-pass";
  baseCore2.ddns.enabled = true;
  baseCore2.slots = [{
    slot_id: "slot2", egress_type: "socks5", egress_id: "exitA",
    enabled: true, allow_fallback: false, monitor_enabled: true, ddns_enabled: true,
  }];

  const invalidProxy = {
    schema_version: 1,
    egresses: [{
      id: "exitA", name: "Exit A", host: "1.2.3.4", port: 1080,
      username: "only-user", password: "", password_configured: false,
      receiver_id: "recv1",
    }],
    receivers: [{
      id: "recv1", name: "Recv 1", host: "1.2.3.4", protocol_version: 1,
      ddns_api_port_lan: 9051, ddns_api_port_wan: 9051,
      header_name: "X-Sig", timestamp_header_name: "x-sig",
      max_clock_skew_seconds: 120, api_path: "/sync", monitor_probe_path: "/sync",
    }],
    cores: {
      Core_1: baseCore1,
      Core_2: baseCore2,
    },
  };

  const errors = validateProxySettings(invalidProxy, cores);
  assert.ok(errors.some((e) => e.includes("同时填写用户名和密码")));
  assert.ok(errors.some((e) => e.includes("签名请求头与时间戳请求头不能相同")));
  assert.ok(errors.some((e) => e.includes("api_path 与 monitor_probe_path 不能相同")));
  assert.ok(errors.some((e) => e.includes("Shadowsocks 密码")));
  assert.ok(errors.some((e) => e.includes("超出监听端口范围")));
  assert.ok(errors.some((e) => e.includes("不存在的槽位")));
  assert.ok(errors.some((e) => e.includes("v1 Receiver recv1 仅支持单个 Core 同时启用 DDNS")));

  // Fix issues -> should produce 0 errors
  invalidProxy.egresses[0].password = "socks-pass";
  invalidProxy.receivers[0].timestamp_header_name = "X-Ts";
  invalidProxy.receivers[0].monitor_probe_path = "/probe";
  invalidProxy.cores.Core_1.shadowsocks.password = "ss-pass-1";
  invalidProxy.cores.Core_1.slot_overrides = { "8388": "slot1" };
  invalidProxy.cores.Core_2.slots[0].ddns_enabled = false;
  assert.deepStrictEqual(validateProxySettings(invalidProxy, cores), []);
});

test("proxy operations formatting, privacy masking, unix timestamps, and action payloads", () => {
  const logic = loadTsModule("features/proxy/logic.ts");
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: false, proxy_gateway_supported: false, core_online: false, gateway_state: "not_configured" }), { label: "未配置", tone: "gray" });
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: true, proxy_gateway_supported: false, core_online: true, gateway_state: "running" }), { label: "不支持", tone: "gray" });
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: true, proxy_gateway_supported: true, core_online: false, gateway_state: "running" }), { label: "离线", tone: "red" });
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: true, proxy_gateway_supported: true, core_online: true, gateway_state: "running" }), { label: "运行中", tone: "green" });
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: true, proxy_gateway_supported: true, core_online: true, gateway_state: "disabled" }), { label: "已停用", tone: "gray" });
  assert.deepStrictEqual(logic.proxyGatewayStateMeta({ configured: true, proxy_gateway_supported: true, core_online: true, gateway_state: "error" }), { label: "异常", tone: "red" });

  assert.equal(logic.formatProxyRate(null), "—");
  assert.equal(logic.formatProxyRate(100), "100%");
  assert.equal(logic.formatProxyRate(98.46), "98.5%");
  assert.equal(logic.formatProxyLatency(null), "—");
  assert.equal(logic.formatProxyLatency(8.34), "8.3 ms");
  assert.equal(logic.formatProxyLatency(42.7), "43 ms");
  assert.equal(logic.formatProxyLatency(42.7, true), "43ms");

  assert.equal(logic.formatProxyUnixTime(null), "无");
  assert.ok(logic.formatProxyUnixTime(1766000000).includes("2025"));
  assert.equal(logic.formatProxyDurationLeft(null), "永久");
  assert.equal(logic.formatProxyDurationLeft(1000, 900 * 1000), "1分40秒后恢复");
  assert.equal(logic.formatProxyDurationLeft(900, 1000 * 1000), "即将自动恢复");

  assert.equal(logic.maskProxyIp("203.0.113.10", false), "203.0.113.10");
  assert.equal(logic.maskProxyIp("203.0.113.10", true), "•••.•••.•••.•••");
  assert.equal(logic.maskIpsInText("timeout on 198.51.100.22:19051", true), "timeout on •••.•••.•••.•••:19051");
  assert.equal(logic.maskIpsInText("timeout on 198.51.100.22:19051", false), "timeout on 198.51.100.22:19051");
  assert.equal(logic.maskProxyEndpoint("http://203.0.113.10:9051/sync-source-ip", true), "http://•••:9051/sync-source-ip");

  assert.deepStrictEqual(logic.buildRestartPayload({ runtime: { instance_id: "inst-abc", desired_config_version: "ver-xyz" } }), {
    expected_instance_id: "inst-abc",
    target_config_version: "ver-xyz",
  });
  assert.equal(logic.buildRestartPayload({ runtime: { instance_id: null, desired_config_version: null } }), null);
  assert.equal(logic.buildRestartPayload({ runtime: { instance_id: "inst-abc", desired_config_version: " " } }), null);

  assert.deepStrictEqual(logic.buildDisableEgressPayload("forever", "", "维护中"), {
    ok: true,
    payload: { duration_seconds: null, reason: "维护中" },
  });
  assert.deepStrictEqual(logic.buildDisableEgressPayload("custom", "15", "测试"), {
    ok: true,
    payload: { duration_seconds: 900, reason: "测试" },
  });
  assert.equal(logic.buildDisableEgressPayload("custom", "0", "").ok, false);

  assert.equal(logic.resolveReleaseDefaultTarget({ manual_disabled: true, auto_disabled: true }), "all");
  assert.equal(logic.resolveReleaseDefaultTarget({ manual_disabled: true, auto_disabled: false }), "manual");
  assert.equal(logic.resolveReleaseDefaultTarget({ manual_disabled: false, auto_disabled: true }), "auto");

  const rows = logic.resolveReceiverRows({
    ddns: {
      enabled: true,
      receivers: {
        r1: { name: "R1", endpoint: "http://1.2.3.4:9051/sync", status: "synced", synced_ip: "9.8.7.6", last_synced_at: 1766000000, last_error: null },
      },
    },
    receivers: [
      { id: "r1", name: "R1", host: "1.2.3.4", protocol_version: 1, ddns_api_port_lan: 9051, ddns_api_port_wan: 9051, token_configured: true, header_name: "X-S", timestamp_header_name: "X-T", max_clock_skew_seconds: 120, api_path: "/sync", monitor_probe_path: "/probe" },
      { id: "r2", name: "R2", host: "5.6.7.8", protocol_version: 1, ddns_api_port_lan: null, ddns_api_port_wan: 9051, token_configured: false, header_name: "X-S", timestamp_header_name: "X-T", max_clock_skew_seconds: 120, api_path: "/sync", monitor_probe_path: "/probe" },
    ],
  });
  assert.equal(rows.length, 2);
  assert.equal(rows[0].canExport, true);
  assert.equal(rows[0].syncedIp, "9.8.7.6");
  assert.equal(rows[1].canExport, false);
  assert.equal(rows[1].status, "unreferenced");
});

test("restart modal snapshot freezes metadata, blocks missing fields, and detects stale refreshes", () => {
  const logic = loadTsModule("features/proxy/logic.ts");
  const fields = ["shadowsocks.listen_port_start"];
  const snapshot = logic.createRestartModalSnapshot({
    core_id: "Core_1",
    name: "主核心",
    code_update_pending: true,
    runtime: {
      instance_id: "inst-100",
      desired_config_version: "cfg-v1",
      restart_required_fields: fields,
    },
  });
  fields.push("shadowsocks.method");

  assert.deepStrictEqual(snapshot, {
    coreId: "Core_1",
    coreName: "主核心",
    expectedInstanceId: "inst-100",
    targetConfigVersion: "cfg-v1",
    restartRequiredFields: ["shadowsocks.listen_port_start"],
    codeUpdatePending: true,
    canSubmit: true,
  });
  assert.deepStrictEqual(logic.buildRestartPayload(snapshot), {
    expected_instance_id: "inst-100",
    target_config_version: "cfg-v1",
  });

  const missingInstance = logic.createRestartModalSnapshot({
    core_id: "Core_1",
    name: "",
    code_update_pending: false,
    runtime: { instance_id: null, desired_config_version: "cfg-v1", restart_required_fields: null },
  });
  assert.equal(missingInstance.coreName, "Core_1");
  assert.equal(missingInstance.expectedInstanceId, null);
  assert.equal(missingInstance.canSubmit, false);
  assert.equal(logic.buildRestartPayload(missingInstance), null);

  const missingVersion = logic.createRestartModalSnapshot({
    core_id: "Core_1",
    name: "主核心",
    code_update_pending: false,
    runtime: { instance_id: "inst-100", desired_config_version: "  ", restart_required_fields: [] },
  });
  assert.equal(missingVersion.targetConfigVersion, null);
  assert.equal(missingVersion.canSubmit, false);
  assert.equal(logic.buildRestartPayload(missingVersion), null);

  assert.equal(
    logic.isRestartSnapshotStale(snapshot, {
      core_id: "Core_1",
      runtime: { instance_id: "inst-100", desired_config_version: "cfg-v1" },
    }),
    false,
  );
  assert.equal(
    logic.isRestartSnapshotStale(snapshot, {
      core_id: "Core_1",
      runtime: { instance_id: "inst-101", desired_config_version: "cfg-v1" },
    }),
    true,
  );
  assert.equal(
    logic.isRestartSnapshotStale(snapshot, {
      core_id: "Core_1",
      runtime: { instance_id: "inst-100", desired_config_version: "cfg-v2" },
    }),
    true,
  );
  assert.equal(
    logic.isRestartSnapshotStale(snapshot, {
      core_id: "Core_1",
      runtime: { instance_id: null, desired_config_version: "cfg-v1" },
    }),
    true,
  );
  assert.equal(
    logic.isRestartSnapshotStale(snapshot, {
      core_id: "Core_2",
      runtime: { instance_id: "inst-200", desired_config_version: "cfg-v9" },
    }),
    false,
  );
  assert.equal(logic.isRestartSnapshotStale(snapshot, null), false);
});

test("runtime and DDNS error texts mask IPv4 when privacyMode is enabled and preserve raw text when disabled", () => {
  const logic = loadTsModule("features/proxy/logic.ts");
  const detail = {
    runtime: {
      config_error: "push failed to 10.20.30.40:8080",
      control_error: "rpc timeout from 172.16.0.5",
      last_apply_error: "bind 192.168.1.9:8388 failed",
      last_error: "upstream 203.0.113.11:1080 unreachable",
      monitor_degraded: true,
      monitor_error: "db locked while probing 198.51.100.8:9051",
    },
  };

  const maskedIssues = logic.collectRuntimeIssues(detail, true);
  assert.deepStrictEqual(maskedIssues, [
    "配置同步异常：push failed to •••.•••.•••.•••:8080",
    "控制通道异常：rpc timeout from •••.•••.•••.•••",
    "配置应用失败：bind •••.•••.•••.•••:8388 failed",
    "网关运行异常：upstream •••.•••.•••.•••:1080 unreachable",
    "监控存储降级：db locked while probing •••.•••.•••.•••:9051",
  ]);
  for (const ip of ["10.20.30.40", "172.16.0.5", "192.168.1.9", "203.0.113.11", "198.51.100.8"]) {
    assert.ok(maskedIssues.every((line) => !line.includes(ip)));
  }

  const rawIssues = logic.collectRuntimeIssues(detail, false);
  assert.deepStrictEqual(rawIssues, [
    "配置同步异常：push failed to 10.20.30.40:8080",
    "控制通道异常：rpc timeout from 172.16.0.5",
    "配置应用失败：bind 192.168.1.9:8388 failed",
    "网关运行异常：upstream 203.0.113.11:1080 unreachable",
    "监控存储降级：db locked while probing 198.51.100.8:9051",
  ]);

  const nonDegradedMonitor = logic.collectRuntimeIssues({
    runtime: {
      config_error: null,
      control_error: null,
      last_apply_error: null,
      last_error: null,
      monitor_degraded: false,
      monitor_error: "probe error at 198.51.100.77",
    },
  }, true);
  assert.deepStrictEqual(nonDegradedMonitor, ["监控运行异常：probe error at •••.•••.•••.•••"]);

  const ddnsErr = "DDNS sync failed against http://203.0.113.99:9051/sync-source-ip";
  assert.equal(logic.maskIpsInText(ddnsErr, true), "DDNS sync failed against http://•••.•••.•••.•••:9051/sync-source-ip");
  assert.equal(logic.maskIpsInText(ddnsErr, false), ddnsErr);
});

test("proxy default builders auto-generate unique random stable IDs and friendly names", () => {
  const proxyLogic = loadTsModule("features/settings/proxyLogic.ts");
  const {
    createDefaultCoreProxyConfig,
    createDefaultProxyDirectEgress,
    createDefaultProxyEgress,
    createDefaultProxyReceiver,
    createDefaultProxySlot,
    validateProxySettings,
  } = proxyLogic;

  const r1 = createDefaultProxyReceiver([], "tok-1", []);
  const r2 = createDefaultProxyReceiver([r1.id], "tok-2", [r1.name]);
  assert.match(r1.id, /^receiver-[0-9a-f]{12}$/);
  assert.match(r2.id, /^receiver-[0-9a-f]{12}$/);
  assert.notEqual(r1.id, r2.id);
  assert.equal(r1.name, "Receiver 1");
  assert.equal(r2.name, "Receiver 2");
  assert.equal(r1.host, "");

  const e1 = createDefaultProxyEgress([], []);
  const e2 = createDefaultProxyEgress([e1.id], [e1.name]);
  assert.match(e1.id, /^socks-[0-9a-f]{12}$/);
  assert.match(e2.id, /^socks-[0-9a-f]{12}$/);
  assert.notEqual(e1.id, e2.id);
  assert.equal(e1.name, "SOCKS5 出口 1");
  assert.equal(e2.name, "SOCKS5 出口 2");
  assert.equal(e1.host, "");

  const d1 = createDefaultProxyDirectEgress([e1.id, e2.id], []);
  assert.match(d1.id, /^direct-[0-9a-f]{12}$/);
  assert.equal(d1.name, "直连出口 1");

  const s1 = createDefaultProxySlot([], "socks5", e1.id);
  const s2 = createDefaultProxySlot([s1.slot_id], "direct", d1.id);
  assert.match(s1.slot_id, /^slot-[0-9a-f]{12}$/);
  assert.notEqual(s1.slot_id, s2.slot_id);

  // Filling only hosts (never touching IDs) passes full proxy validation cleanly
  r1.host = "203.0.113.10";
  e1.host = "203.0.113.10";
  e1.receiver_id = r1.id;
  const coreCfg = createDefaultCoreProxyConfig("Core_1");
  coreCfg.direct_egresses = [d1];
  coreCfg.slots = [s1, s2];
  assert.deepStrictEqual(
    validateProxySettings(
      { schema_version: 1, egresses: [e1], receivers: [r1], cores: { Core_1: coreCfg } },
      [{ id: "Core_1", name: "主机" }],
    ),
    [],
  );
});
