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

function createMemoryStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => data.set(key, String(value)),
    removeItem: (key) => data.delete(key),
  };
}

function readSource(relPath) {
  return readFileSync(path.resolve(__dirname, "../src", relPath), "utf8");
}

test("validateArtifactFile enforces lowercase extensions, size limits, filename safety, and SDK degradation", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  // Valid APK and scripts.
  assert.deepStrictEqual(
    logic.validateArtifactFile({ name: "app-x86-debug.apk", size: 51 * 1024 * 1024 }, { apkToolsAvailable: true }),
    { ok: true, kind: "apk", filename: "app-x86-debug.apk", maxBytes: logic.APK_MAX_BYTES },
  );
  assert.deepStrictEqual(
    logic.validateArtifactFile({ name: "main.xsp", size: 1200 }, { apkToolsAvailable: false, missingTools: ["apksigner"] }),
    { ok: true, kind: "xsp", filename: "main.xsp", maxBytes: logic.SCRIPT_MAX_BYTES },
  );
  assert.deepStrictEqual(
    logic.validateArtifactFile({ name: "helper.lua", size: 512 }, { apkToolsAvailable: false, missingTools: ["apkanalyzer"] }),
    { ok: true, kind: "lua", filename: "helper.lua", maxBytes: logic.SCRIPT_MAX_BYTES },
  );

  // SDK missing ONLY blocks .apk while keeping scripts usable.
  const apkBlocked = logic.validateArtifactFile(
    { name: "app.apk", size: 2048 },
    { apkToolsAvailable: false, missingTools: ["aapt2", "apksigner"] },
  );
  assert.equal(apkBlocked.ok, false);
  assert.equal(apkBlocked.code, "apk_tools_missing");
  assert.match(apkBlocked.message, /aapt2/);
  assert.match(apkBlocked.message, /apksigner/);
  assert.match(apkBlocked.message, /\.xsp \/ \.lua/);

  // Strict lowercase extension.
  assert.equal(logic.validateArtifactFile({ name: "APP.APK", size: 100 }).ok, false);
  assert.equal(logic.validateArtifactFile({ name: "script.XSP", size: 100 }).ok, false);
  assert.equal(logic.validateArtifactFile({ name: "payload.zip", size: 100 }).ok, false);
  assert.equal(logic.validateArtifactFile({ name: ".apk", size: 100 }).ok, false);
  assert.equal(logic.validateArtifactFile({ name: "CON.lua", size: 100 }).ok, false);
  assert.equal(logic.validateArtifactFile({ name: "../evil.lua", size: 100 }).ok, false);

  // Empty & oversized checks.
  const emptyApk = logic.validateArtifactFile({ name: "empty.apk", size: 0 });
  assert.equal(emptyApk.ok, false);
  assert.equal(emptyApk.code, "apk_unreadable");
  const emptyScript = logic.validateArtifactFile({ name: "empty.lua", size: 0 });
  assert.equal(emptyScript.ok, false);
  assert.equal(emptyScript.code, "artifact_empty");

  const bigApk = logic.validateArtifactFile({ name: "huge.apk", size: logic.APK_MAX_BYTES + 1 });
  assert.equal(bigApk.ok, false);
  assert.equal(bigApk.code, "artifact_too_large");

  const bigScript = logic.validateArtifactFile({ name: "huge.xsp", size: logic.SCRIPT_MAX_BYTES + 1 });
  assert.equal(bigScript.ok, false);
  assert.equal(bigScript.code, "artifact_too_large");
});

test("artifact APIs use raw octet-stream upload (no FormData), query params, 300s timeout, and handle 204/409", async (t) => {
  mockGlobal(t, "localStorage", createMemoryStorage({ "ldplayer2.console.auth": "tok-6b" }));
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const timeoutSpy = t.mock.method(globalThis, "setTimeout");
  const opsApi = loadTsModule("features/ops/api.ts");
  const logic = loadTsModule("features/ops/logic.ts");

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    if (url === "/ops/artifacts" && (!init || !init.method || init.method === "GET")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          items: [],
          apk_tools: { available: false, missing: ["apksigner"] },
        }),
      };
    }
    if (url.startsWith("/ops/artifacts?") && init.method === "POST") {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          id: "art-1",
          kind: "apk",
          filename: "app-x86-debug.apk",
          display_name: "执行器",
          sha256: "a".repeat(64),
          size_bytes: 512,
          metadata: { package_name: "com.xxexecutor.app" },
          note: "测试备注",
          uploaded_at: "2026-12-22T00:00:00Z",
          latest_deployment: null,
        }),
      };
    }
    if (url === "/ops/artifacts/art-ok" && init.method === "DELETE") {
      return { ok: true, status: 204, text: async () => "" };
    }
    if (url === "/ops/artifacts/art-busy" && init.method === "DELETE") {
      return {
        ok: false,
        status: 409,
        text: async () => JSON.stringify({ detail: { code: "artifact_in_use", message: "物料仍被未结束的运维任务引用" } }),
      };
    }
    throw new Error(`unexpected fetch: ${url} ${init?.method}`);
  });

  const list = await opsApi.fetchOpsArtifacts();
  assert.deepStrictEqual(list.apk_tools, { available: false, missing: ["apksigner"] });

  const blob = new Blob(["binary-apk-bytes"], { type: "application/vnd.android.package-archive" });
  const uploaded = await opsApi.uploadOpsArtifact({
    file: blob,
    filename: "app-x86-debug.apk",
    kind: "apk",
    display_name: " 执行器 ",
    note: " 测试备注 ",
  });
  assert.equal(uploaded.id, "art-1");

  const uploadCall = calls[1];
  const parsedUrl = new URL(uploadCall.url, "http://127.0.0.1");
  assert.equal(parsedUrl.pathname, "/ops/artifacts");
  assert.equal(parsedUrl.searchParams.get("filename"), "app-x86-debug.apk");
  assert.equal(parsedUrl.searchParams.get("kind"), "apk");
  assert.equal(parsedUrl.searchParams.get("display_name"), "执行器");
  assert.equal(parsedUrl.searchParams.get("note"), "测试备注");
  assert.equal(uploadCall.init.headers["Content-Type"], "application/octet-stream");
  assert.equal(uploadCall.init.headers.Authorization, "Bearer tok-6b");
  assert.equal(uploadCall.init.body, blob);
  assert.equal(uploadCall.init.body instanceof FormData, false);
  assert.ok(timeoutSpy.mock.calls.some((call) => call.arguments[1] === 300_000));

  // DELETE 204 returns cleanly with no JSON parse.
  await opsApi.deleteOpsArtifact("art-ok");

  // DELETE 409 artifact_in_use formats structured code cleanly.
  await assert.rejects(
    () => opsApi.deleteOpsArtifact("art-busy"),
    (err) => {
      const msg = logic.formatArtifactError(err, "delete");
      return msg.includes("artifact_in_use") && msg.includes("引用");
    },
  );
});

test("APK and script distribution payload builders enforce strict contracts without accessibility or mode override", () => {
  const logic = loadTsModule("features/ops/logic.ts");
  const apk = { id: "art-apk-1", sha256: "b".repeat(64) };
  const script = { id: "art-xsp-1", sha256: "c".repeat(64) };

  const apkPayload = logic.buildApkInstallPayload({
    artifact: apk,
    targets: [{ core_id: "win-01", node_id: 0 }],
    grantBasicPermissions: true,
    checkOrEnableRoot: true,
    confirmEnableInstanceRoot: true,
    concurrency: 2,
  });
  assert.deepStrictEqual(apkPayload, {
    kind: "apk_install",
    targets: [{ core_id: "win-01", node_id: 0 }],
    params: {
      artifact_id: "art-apk-1",
      sha256: "b".repeat(64),
      grant_basic_permissions: true,
      check_or_enable_root: true,
      confirm_enable_instance_root: true,
      concurrency: 2,
    },
  });
  assert.equal("accessibility" in apkPayload.params, false);
  assert.equal("grant_accessibility" in apkPayload.params, false);
  assert.equal("maintenance_concurrency" in apkPayload.params, false);
  assert.equal("mode" in apkPayload, false);

  // confirm_enable_instance_root and auto_grant_root_dialog must never be sent true if check_or_enable_root is false.
  const apkNoRoot = logic.buildApkInstallPayload({
    artifact: apk,
    targets: [{ core_id: "win-01", node_id: 0 }],
    checkOrEnableRoot: false,
    confirmEnableInstanceRoot: true,
    autoGrantRootDialog: true,
  });
  assert.equal(apkNoRoot.params.check_or_enable_root, false);
  assert.equal(apkNoRoot.params.confirm_enable_instance_root, false);
  assert.equal("auto_grant_root_dialog" in apkNoRoot.params, false);

  // auto_grant_root_dialog defaults off and is only sent as true when check_or_enable_root is true and opted in.
  assert.equal("auto_grant_root_dialog" in apkPayload.params, false);
  const apkAutoOff = logic.buildApkInstallPayload({
    artifact: apk,
    targets: [{ core_id: "win-01", node_id: 0 }],
    checkOrEnableRoot: true,
    autoGrantRootDialog: false,
  });
  assert.equal("auto_grant_root_dialog" in apkAutoOff.params, false);
  const apkAutoOn = logic.buildApkInstallPayload({
    artifact: apk,
    targets: [{ core_id: "win-01", node_id: 0 }],
    checkOrEnableRoot: true,
    autoGrantRootDialog: true,
  });
  assert.equal(apkAutoOn.params.check_or_enable_root, true);
  assert.equal(apkAutoOn.params.auto_grant_root_dialog, true);
  assert.equal(apkAutoOn.params.confirm_enable_instance_root, false);

  // Script push defaults both checkboxes to false.
  const scriptDefault = logic.buildExecutorScriptPushPayload({
    artifact: script,
    targets: [{ core_id: "win-01", node_id: 0 }],
  });
  assert.deepStrictEqual(scriptDefault, {
    kind: "executor_script_push",
    targets: [{ core_id: "win-01", node_id: 0 }],
    params: {
      artifact_id: "art-xsp-1",
      sha256: "c".repeat(64),
      set_as_selected: false,
      cleanup_duplicate_copies: false,
    },
  });

  const scriptBoth = logic.buildExecutorScriptPushPayload({
    artifact: script,
    targets: [{ core_id: "win-01", node_id: 2 }],
    setAsSelected: true,
    cleanupDuplicateCopies: true,
    concurrency: 3,
  });
  assert.equal(scriptBoth.params.set_as_selected, true);
  assert.equal(scriptBoth.params.cleanup_duplicate_copies, true);
  assert.equal(scriptBoth.params.concurrency, 3);
});

test("Stage 6A error codes, preview warnings, ROOT 4-state copy, and result parsers are complete", () => {
  const logic = loadTsModule("features/ops/logic.ts");

  const requiredErrorCodes = [
    "apk_tools_missing",
    "apk_unreadable",
    "apk_signature_invalid_for_api",
    "apk_signature_mismatch",
    "apk_abi_incompatible",
    "apk_min_sdk_incompatible",
    "apk_downgrade_forbidden",
    "artifact_in_use",
    "artifact_too_large",
    "executor_script_conflict",
    "executor_file_unverified",
  ];
  for (const code of requiredErrorCodes) {
    assert.notEqual(logic.resolveOpsErrorCodeLabel(code), code, `missing Chinese label for ${code}`);
  }

  const requiredWarnings = [
    "root_dialog_auto_click_enabled",
    "app_su_requires_manual_confirmation",
    "instance_root_mode_may_change",
    "unselected_duplicate_scripts_may_be_deleted",
  ];
  for (const warning of requiredWarnings) {
    assert.notEqual(logic.resolveOpsWarningLabel(warning), warning, `missing Chinese warning for ${warning}`);
  }
  assert.match(logic.resolveOpsWarningLabel("root_dialog_auto_click_enabled"), /永久记住选择/);
  assert.match(logic.resolveOpsWarningLabel("root_dialog_auto_click_enabled"), /XX_Executor/);

  assert.equal(logic.ROOT_FOUR_STATE_GUIDE.length, 4);
  assert.match(logic.resolveAppSuGrantStatusMeta("requires_first_manual_confirm").label, /超级用户请求/);
  assert.match(logic.resolveAppSuGrantStatusMeta("remembered_unverified").label, /未核验/);
  assert.match(logic.resolveAppSuGrantStatusMeta("instance_root_disabled").label, /未启用/);
  assert.equal(logic.resolveAppSuGrantStatusMeta("auto_granted_and_remembered").label, "已自动允许并永久记住");
  assert.equal(logic.resolveAppSuGrantStatusMeta("auto_granted_and_remembered").squareTone, "green");
  assert.equal(logic.resolveAppSuGrantStatusMeta("auto_grant_failed").label, "自动点击未完成（需人工确认）");
  assert.equal(logic.resolveAppSuGrantStatusMeta("auto_grant_failed").squareTone, "red");
  assert.equal(logic.resolveAppSuGrantStatusMeta("future_status").label, "future_status");

  const requiredAutoGrantOutcomes = [
    "instance_root_disabled",
    "adb_root_unavailable",
    "budget_exhausted",
    "cancelled",
    "launcher_not_found",
    "dialog_not_triggered",
    "dialog_mismatch",
    "timed_out",
    "command_failed",
    "verification_failed",
    "granted_and_remembered",
    "allow_clicked_unverified",
  ];
  for (const outcome of requiredAutoGrantOutcomes) {
    assert.notEqual(logic.resolveAutoGrantOutcomeLabel(outcome), outcome, `missing Chinese label for ${outcome}`);
  }
  assert.equal(logic.resolveAutoGrantOutcomeLabel("unknown_future_code"), "unknown_future_code");
  assert.equal(logic.resolveAutoGrantOutcomeLabel(null), "—");
  assert.equal(logic.resolveAutoGrantOutcomeMeta("granted_and_remembered").squareTone, "green");
  assert.equal(logic.resolveAutoGrantOutcomeMeta("allow_clicked_unverified").squareTone, "yellow");
  assert.equal(logic.resolveAutoGrantOutcomeMeta("dialog_mismatch").squareTone, "red");
  assert.equal(logic.resolveAutoGrantOutcomeMeta("dialog_not_triggered").squareTone, "gray");
  assert.match(logic.EXECUTOR_SCRIPT_DEPLOY_NOTICE, /\.record/);

  // Structured result parsers.
  const prefetch = logic.parseArtifactPrefetchResult({
    ok: true,
    artifact_id: "a1",
    sha256: "d".repeat(64),
    size_bytes: 1024,
    cache_hit: true,
  });
  assert.equal(prefetch.cache_hit, true);

  const apkRes = logic.parseApkInstallResult({
    ok: true,
    artifact_id: "a1",
    sha256: "d".repeat(64),
    package_name: "com.xxexecutor.app",
    version_code: 1,
    version_name: "0.1.0",
    device_api: 25,
    device_abis: ["x86"],
    signing_certificate_digest: "abcd",
    reinstalled: true,
    permissions: {
      SYSTEM_ALERT_WINDOW: { status: "granted" },
      READ_EXTERNAL_STORAGE: { status: "skipped_not_requested" },
    },
    root: {
      instance_root_mode: true,
      adb_root_uid0: true,
      app_su_grant_status: "requires_first_manual_confirm",
      executor_preferred_backend: "ROOT",
    },
  });
  assert.equal(apkRes.reinstalled, true);
  assert.equal(apkRes.permissions.SYSTEM_ALERT_WINDOW.status, "granted");
  assert.equal(apkRes.root.app_su_grant_status, "requires_first_manual_confirm");
  assert.equal(apkRes.root.auto_grant_attempted, false);
  assert.equal(apkRes.root.auto_grant_outcome, null);
  assert.equal(apkRes.root.auto_grant_detail, null);

  const apkAutoRes = logic.parseApkInstallResult({
    ok: true,
    artifact_id: "a1",
    sha256: "d".repeat(64),
    package_name: "com.xxexecutor.app",
    version_code: 1,
    version_name: "0.1.0",
    device_api: 25,
    device_abis: ["x86"],
    signing_certificate_digest: "abcd",
    reinstalled: false,
    permissions: {},
    root: {
      instance_root_mode: true,
      adb_root_uid0: true,
      app_su_grant_status: "auto_granted_and_remembered",
      executor_preferred_backend: "ROOT",
      auto_grant_attempted: true,
      auto_grant_outcome: "granted_and_remembered",
      auto_grant_detail: "应用停止未确认",
    },
  });
  assert.equal(apkAutoRes.root.app_su_grant_status, "auto_granted_and_remembered");
  assert.equal(apkAutoRes.root.auto_grant_attempted, true);
  assert.equal(apkAutoRes.root.auto_grant_outcome, "granted_and_remembered");
  assert.equal(apkAutoRes.root.auto_grant_detail, "应用停止未确认");

  const scriptRes = logic.parseExecutorScriptPushResult({
    ok: true,
    artifact_id: "s1",
    sha256: "e".repeat(64),
    target_path: "/data/data/com.xxexecutor.app/files/scripts/main.xsp",
    selected_script: "/data/data/com.xxexecutor.app/files/scripts/main.xsp",
    selection_changed: false,
    duplicate_copies_preserved: ["/data/user/0/com.xxexecutor.app/files/scripts/copy/main.xsp"],
    duplicate_copies_removed: [],
    verification_channel: "adb_root",
    uid_gid: "10042:10042",
    mode: "0600",
    selinux_mode: "disabled",
    selinux_context: null,
  });
  assert.equal(scriptRes.verification_channel, "adb_root");
  assert.equal(scriptRes.selinux_mode, "disabled");
  assert.equal(scriptRes.duplicate_copies_preserved.length, 1);
  assert.equal(logic.resolveVerificationChannelLabel("run_as"), "run-as（Debug 包）");
  assert.equal(logic.resolveVerificationChannelLabel("adb_root"), "ADB Root（Release 包）");
});

test("NodeModal and OpsJobCreatorModal enforce quick maintenance entries, locked target, and strict option counts", () => {
  const nodeModalSource = readSource("features/nodes/NodeModal.tsx");
  assert.match(nodeModalSource, /快捷维护/);
  assert.match(nodeModalSource, /setOpsCreatorMode\("apk"\)/);
  assert.match(nodeModalSource, /setOpsCreatorMode\("script"\)/);
  assert.match(nodeModalSource, /setOpsCreatorMode\("guest_trim"\)/);
  assert.match(nodeModalSource, /setOpsCreatorMode\("disk_compact"\)/);
  assert.match(nodeModalSource, /lockedTarget=\{\{\s*core_id:\s*nodeCoreId,\s*node_id:\s*targetNodeId\s*\}\}/);

  const creatorSource = readSource("features/ops/OpsJobCreatorModal.tsx");
  assert.match(creatorSource, /不含无障碍服务授权/);
  assert.match(creatorSource, /grant_basic_permissions/);
  assert.match(creatorSource, /check_or_enable_root/);
  assert.match(creatorSource, /confirm_enable_instance_root/);
  assert.match(creatorSource, /自动点击“超级用户请求”授权弹窗/);
  assert.match(creatorSource, /DEFAULT_APK_DISTRIBUTION_OPTIONS[\s\S]*checkOrEnableRoot:\s*false[\s\S]*confirmEnableInstanceRoot:\s*false[\s\S]*autoGrantRootDialog:\s*false/);
  assert.match(creatorSource, /autoGrantRootDialog:\s*checked\s*\?\s*value\.autoGrantRootDialog\s*:\s*false/);
  assert.match(creatorSource, /autoGrantRootDialog:\s*apkOptions\.autoGrantRootDialog/);
  assert.match(creatorSource, /set_as_selected/);
  assert.match(creatorSource, /cleanup_duplicate_copies/);
  assert.match(creatorSource, /DEFAULT_SCRIPT_DISTRIBUTION_OPTIONS[\s\S]*setAsSelected:\s*false[\s\S]*cleanupDuplicateCopies:\s*false/);

  const distributeSource = readSource("features/ops/ArtifactsDistributeTab.tsx");
  assert.match(distributeSource, /autoGrantRootDialog:\s*apkOptions\.autoGrantRootDialog/);
});
