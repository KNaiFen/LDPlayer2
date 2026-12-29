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

test("relogin_detection normalization clamps bounds and filters coords/none", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const normalized = logic.normalizeReloginDetection({
    enabled: true,
    detect_timeout_seconds: 999,
    poll_interval_seconds: 0.1,
    pre_tap_cooldown_seconds: 99,
    pre_tap_max_triggers: 100,
    on_detect_timeout: "reboot",
    logged_in_locators: [
      { type: "coords", x: 100, y: 200 },
      { type: "none" },
      { type: "ui", text_contains: "主城" },
    ],
    logged_out_locators: Array.from({ length: 12 }, (_, idx) => ({
      type: "ui",
      text_contains: `账号${idx}`,
    })),
  });

  assert.equal(normalized.enabled, true);
  assert.equal(normalized.detect_timeout_seconds, 300);
  assert.equal(normalized.poll_interval_seconds, 0.5);
  assert.equal(normalized.pre_tap_cooldown_seconds, 30);
  assert.equal(normalized.pre_tap_max_triggers, 30);
  assert.equal(normalized.on_detect_timeout, "reboot");
  assert.deepStrictEqual(normalized.logged_in_locators, [{ type: "ui", text_contains: "主城" }]);
  assert.equal(normalized.logged_out_locators.length, 8);
});

test("validateReloginDetection enforces locator, reboot policy, and assert_success rules", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const validAssertStep = {
    enabled: true,
    action: "assert_success",
    on_timeout: "fail",
    locator: { type: "ui", text_contains: "主城" },
  };
  const skippableAssertStep = {
    enabled: true,
    action: "assert_success",
    on_timeout: "skip",
    locator: { type: "ui", text_contains: "主城" },
  };

  // Disabled empty detection is valid.
  assert.deepStrictEqual(
    logic.validateReloginDetection({ relogin_detection: { enabled: false }, steps: [skippableAssertStep] }),
    [],
  );
  assert.equal(
    logic.isTemplateUnattendedReady({ relogin_detection: { enabled: false }, steps: [validAssertStep] }),
    false,
  );

  // Enabled with reboot policy missing both locators and valid assert_success flags all three issues.
  const issues = logic.validateReloginDetection({
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "reboot",
      logged_in_locators: [],
      logged_out_locators: [],
    },
    steps: [skippableAssertStep],
  });
  assert.equal(issues.length, 3);
  assert.match(issues[0], /掉登录特征/);
  assert.match(issues[1], /已登录特征/);
  assert.match(issues[2], /校验登录成功/);

  // Coords or >8 entries are rejected even if enabled is false.
  const rawInvalid = logic.validateReloginDetection({
    relogin_detection: {
      enabled: false,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      logged_in_locators: [{ type: "coords", x: 10, y: 20 }],
      logged_out_locators: Array.from({ length: 9 }, () => ({ type: "ui", text_contains: "登录" })),
    },
    steps: [validAssertStep],
  });
  assert.equal(rawInvalid.length, 2);

  // Fully valid template passes unattended readiness check.
  const readyTemplate = {
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "reboot",
      pre_detect_taps: [
        { type: "image", asset_id: "notice_x", threshold: 0.82 },
        { type: "coords", x: 640, y: 360 },
      ],
      logged_in_locators: [{ type: "ui", text_contains: "进入游戏" }],
      logged_out_locators: [{ type: "image", asset_id: "login_btn", threshold: 0.82 }],
    },
    steps: [validAssertStep],
  };
  assert.deepStrictEqual(logic.validateReloginDetection(readyTemplate), []);
  assert.equal(logic.isTemplateUnattendedReady(readyTemplate), true);

  // pre_detect_taps rejects activity/none, >6 entries, and incomplete entries when enabled.
  const preNormalized = logic.normalizeReloginDetection({
    pre_detect_taps: [
      { type: "activity", activity_contains: "Main" },
      { type: "none" },
      { type: "coords", x: 1120, y: 62 },
      ...Array.from({ length: 8 }, (_, idx) => ({ type: "ui", text_contains: `关${idx}` })),
    ],
  });
  assert.equal(preNormalized.pre_detect_taps.length, 6);
  assert.deepStrictEqual(preNormalized.pre_detect_taps[0], { type: "coords", x: 1120, y: 62 });

  const preInvalid = logic.validateReloginDetection({
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      pre_detect_taps: [
        { type: "activity", activity_contains: "Main" },
        { type: "image", asset_id: "" },
        ...Array.from({ length: 6 }, () => ({ type: "coords", x: 10, y: 10 })),
      ],
      logged_in_locators: [{ type: "ui", text_contains: "进入游戏" }],
      logged_out_locators: [{ type: "ui", text_contains: "登录" }],
    },
    steps: [validAssertStep],
  });
  assert.equal(preInvalid.length, 3);
  assert.match(preInvalid[0], /最多 6 条/);
  assert.match(preInvalid[1], /参考图、控件或固定坐标/);
  assert.match(preInvalid[2], /缺少有效坐标、匹配条件或参考图/);
});

test("buildAccountLoginParams enforces mutex between use_saved_credential and credential_session_id", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const savedParams = logic.buildAccountLoginParams({
    templateId: "tpl_official",
    useSavedCredential: true,
    credentialSessionId: "should_be_ignored",
    saveCredentialsToVault: true,
    gamePackageOverride: "com.tanyu.cjhwy",
  });
  assert.deepStrictEqual(savedParams, {
    template_id: "tpl_official",
    concurrency: 1,
    game_package_override: "com.tanyu.cjhwy",
    use_saved_credential: true,
  });
  assert.equal("credential_session_id" in savedParams, false);
  assert.equal("save_credentials_to_vault" in savedParams, false);

  const manualParams = logic.buildAccountLoginParams({
    templateId: "tpl_official",
    useSavedCredential: false,
    credentialSessionId: "a".repeat(32),
    saveCredentialsToVault: true,
  });
  assert.deepStrictEqual(manualParams, {
    template_id: "tpl_official",
    concurrency: 1,
    credential_session_id: "a".repeat(32),
    save_credentials_to_vault: true,
  });
  assert.equal("use_saved_credential" in manualParams, false);

  assert.throws(
    () => logic.buildAccountLoginParams({
      templateId: "tpl_official",
      useSavedCredential: false,
      credentialSessionId: "",
    }),
    /缺少一次性内存/,
  );
});

test("attachVmCloneVaultAndLoginParams supports decoupled vault save and never leaks plaintext passwords", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  const sessionId = "b".repeat(32);

  // Save only (no immediate auto login).
  const saveOnly = logic.attachVmCloneVaultAndLoginParams(
    {
      template_node_id: 0,
      nodes: [{ name: "n1" }],
      auto_register_nodes: false,
      password: "leak_attempt_password",
      username: "leak_user",
    },
    {
      saveToVault: true,
      autoLogin: false,
      credentialSessionId: sessionId,
      vaultTemplateId: "tpl_channel",
      autoReloginEnabled: true,
    },
  );
  assert.equal(saveOnly.auto_login_credential_session_id, sessionId);
  assert.equal(saveOnly.save_credentials_to_vault, true);
  assert.equal(saveOnly.vault_template_id, "tpl_channel");
  assert.equal(saveOnly.auto_relogin_enabled, true);
  assert.equal(saveOnly.auto_register_nodes, false);
  assert.equal("auto_login_template_id" in saveOnly, false);
  assert.equal(JSON.stringify(saveOnly).includes("leak_attempt_password"), false);
  assert.equal(JSON.stringify(saveOnly).includes("leak_user"), false);

  // Save + immediate login shares one credential session id.
  const both = logic.attachVmCloneVaultAndLoginParams(
    { template_node_id: 0, nodes: [{ name: "n1" }], auto_register_nodes: false },
    {
      saveToVault: true,
      autoLogin: true,
      credentialSessionId: sessionId,
      autoLoginTemplateId: "tpl_official",
      autoLoginConcurrency: 3,
      vaultTemplateId: null,
      autoReloginEnabled: true,
    },
  );
  assert.equal(both.auto_login_credential_session_id, sessionId);
  assert.equal(both.auto_login_template_id, "tpl_official");
  assert.equal(both.auto_login_concurrency, 3);
  assert.equal(both.auto_register_nodes, true);
  assert.equal(both.save_credentials_to_vault, true);
  assert.equal(both.auto_relogin_enabled, true);
  assert.equal("vault_template_id" in both, false);

  // Auto-relogin without template throws.
  assert.throws(
    () => logic.attachVmCloneVaultAndLoginParams(
      { template_node_id: 0, nodes: [] },
      {
        saveToVault: true,
        autoLogin: false,
        credentialSessionId: sessionId,
        vaultTemplateId: null,
        autoReloginEnabled: true,
      },
    ),
    /模板/,
  );
});

test("login vault error translations and API helpers handle 404, 503, and 204 cleanly", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");
  const logic = loadTsModule("features/ops/logic.ts");
  const { HttpStatusError } = loadTsModule("api.ts");

  const requiredCodes = [
    "login_vault_unavailable",
    "login_vault_node_not_found",
    "invalid_login_vault_credential",
    "invalid_login_vault_node",
    "login_vault_binding_required",
    "invalid_login_vault_bundle",
    "template_relogin_not_executable",
    "boot_relogin_circuit_open",
    "pending_attempt_unconfirmed",
    "package_mismatch",
    "unattended_missing_success_evidence",
  ];
  for (const code of requiredCodes) {
    assert.notEqual(logic.resolveOpsErrorCodeLabel(code), code, `missing translation for ${code}`);
  }

  const err404 = new HttpStatusError(404, JSON.stringify({ detail: { code: "login_vault_node_not_found", message: "missing" } }));
  const err503 = new HttpStatusError(503, JSON.stringify({ detail: { code: "login_vault_unavailable", message: "locked" } }));
  assert.equal(logic.isLoginVaultNotFoundError(err404), true);
  assert.equal(logic.isLoginVaultUnavailableError(err404), false);
  assert.equal(logic.isLoginVaultUnavailableError(err503), true);
  assert.match(logic.formatLoginVaultError(err503), /DPAPI/);

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    if (url === "/ops/login-vault/nodes/core-a/1" && init?.method === "DELETE") {
      return { ok: true, status: 204, text: async () => "" };
    }
    if (url === "/ops/login-vault/reset" && init?.method === "POST") {
      return { ok: true, status: 204, text: async () => "" };
    }
    if (url === "/ops/login-vault/export") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ schema_version: 1, node_count: 2, exported_at: "2026-12-27T00:00:00Z" }),
      };
    }
    if (url === "/ops/login-vault/import") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ imported: 1, skipped: 1, total: 2 }),
      };
    }
    throw new Error(`unexpected fetch: ${url}`);
  });

  await opsApi.deleteLoginVaultNode("core-a", 1);
  await opsApi.resetLoginVault();
  const exported = await opsApi.exportLoginVaultBundle("StrongPass123");
  const imported = await opsApi.importLoginVaultBundle({ bundle: exported, passphrase: "StrongPass123", overwrite: true });

  assert.equal(exported.node_count, 2);
  assert.deepStrictEqual(imported, { imported: 1, skipped: 1, total: 2 });
  assert.deepStrictEqual(JSON.parse(calls[1].init.body), { confirm: true });
  assert.deepStrictEqual(JSON.parse(calls[3].init.body).overwrite, true);
});

test("updateImageLocatorAsset drops stale region and offsets on asset switch and clearImageLocatorRegion clears region", () => {
  const recorderLogic = loadTsModule("features/ops/loginRecorderLogic.ts");

  const original = {
    type: "image",
    asset_id: "img_enter_btn",
    threshold: 0.95,
    region: [465, 540, 818, 684],
    offset_x: 12,
    offset_y: -8,
  };

  // Switching to a different reference asset drops stale region AND stale offsets.
  const switched = recorderLogic.updateImageLocatorAsset(original, "img_notice_x");
  assert.deepStrictEqual(switched, {
    type: "image",
    asset_id: "img_notice_x",
    threshold: 0.95,
  });
  assert.equal("region" in switched, false);
  assert.equal("offset_x" in switched, false);
  assert.equal("offset_y" in switched, false);

  // Keeping the same asset preserves its region and offsets.
  const unchanged = recorderLogic.updateImageLocatorAsset(original, "img_enter_btn");
  assert.deepStrictEqual(unchanged.region, [465, 540, 818, 684]);
  assert.equal(unchanged.offset_x, 12);
  assert.equal(unchanged.offset_y, -8);

  // Clearing region explicitly removes it without touching asset_id, threshold, or offsets.
  const cleared = recorderLogic.clearImageLocatorRegion(original);
  assert.deepStrictEqual(cleared, {
    type: "image",
    asset_id: "img_enter_btn",
    threshold: 0.95,
    offset_x: 12,
    offset_y: -8,
  });
});

test("validateReloginDetection and evaluateTemplateExecutable enforce pause_manual, step/guard limits, and executability", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const validAssert = {
    id: "ok_1",
    name: "成功校验",
    enabled: true,
    action: "assert_success",
    on_timeout: "fail",
    locator: { type: "ui", text_contains: "主城" },
    after_delay_seconds: 0,
  };

  // Enabled pause_manual blocks unattended readiness.
  const pauseIssues = logic.validateReloginDetection({
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      logged_in_locators: [],
      logged_out_locators: [{ type: "ui", text_contains: "账号" }],
    },
    steps: [
      { id: "p1", name: "人工验证", enabled: true, action: "pause_manual", on_timeout: "manual", after_delay_seconds: 0 },
      validAssert,
    ],
    manual_guards: [],
  });
  assert.equal(pauseIssues.some((msg) => /人工暂停/.test(msg)), true);

  // > 40 steps and > 20 guards are flagged.
  const limitIssues = logic.validateReloginDetection({
    relogin_detection: { enabled: false },
    steps: Array.from({ length: 41 }, (_, idx) => ({ ...validAssert, id: `s_${idx}` })),
    manual_guards: Array.from({ length: 21 }, (_, idx) => ({ id: `g_${idx}` })),
  });
  assert.equal(limitIssues.some((msg) => /40 步/.test(msg)), true);
  assert.equal(limitIssues.some((msg) => /20 条/.test(msg)), true);

  // Disabled pause_manual does NOT block unattended readiness.
  const disabledPauseOk = logic.isTemplateUnattendedReady({
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      logged_in_locators: [],
      logged_out_locators: [{ type: "ui", text_contains: "账号" }],
    },
    steps: [
      { id: "p1", name: "人工验证", enabled: false, action: "pause_manual", on_timeout: "manual", after_delay_seconds: 0 },
      validAssert,
    ],
    manual_guards: [],
  });
  assert.equal(disabledPauseOk, true);

  // Hollow wait-only template is not executable.
  const waitOnly = logic.evaluateTemplateExecutable({
    steps: [{ id: "w1", name: "等待", enabled: true, action: "wait", on_timeout: "fail", duration_seconds: 3, after_delay_seconds: 0 }],
    manual_guards: [],
  });
  assert.equal(waitOnly.executable, false);

  // assert_success with none locator is not executable.
  const noneAssert = logic.evaluateTemplateExecutable({
    steps: [{ ...validAssert, locator: { type: "none" } }],
    manual_guards: [],
  });
  assert.equal(noneAssert.executable, false);
});

test("AccountLoginModal and LoginVaultBackupModal enforce missing-template warning, overwrite reset, and busy mutex", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const root = path.resolve(__dirname, "..", "src", "features", "ops");

  const accountModalSrc = fs.readFileSync(path.join(root, "AccountLoginModal.tsx"), "utf8");
  assert.match(accountModalSrc, /missingBoundTemplateId/);
  assert.match(accountModalSrc, /原绑定模板已失效/);
  assert.match(accountModalSrc, /if \(submitting\) return;/);

  const vaultModalSrc = fs.readFileSync(path.join(root, "LoginVaultBackupModal.tsx"), "utf8");
  assert.match(vaultModalSrc, /const busy = exporting \|\| importing \|\| resetting \|\| readingFile;/);
  assert.match(vaultModalSrc, /prevVaultHealthyRef\.current === false && nextHealthy/);
  assert.match(vaultModalSrc, /if \(busy \|\| actionLockRef\.current\) return;/);
  assert.equal(/\bDPAPI\b/.test(vaultModalSrc), false);
});
