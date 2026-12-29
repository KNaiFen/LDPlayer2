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

test("validateLiveInputText accepts printable ASCII preserving edge spaces and rejects invalid text", () => {
  const { validateLiveInputText, isExtendedLiveInputKey } = loadTsModule("features/nodes/livePreviewLogic.ts");

  assert.deepStrictEqual(validateLiveInputText(" aB0!~ "), { ok: true, text: " aB0!~ " });
  assert.deepStrictEqual(validateLiveInputText("x"), { ok: true, text: "x" });
  assert.deepStrictEqual(validateLiveInputText("A".repeat(256)), { ok: true, text: "A".repeat(256) });

  assert.equal(validateLiveInputText("").ok, false);
  assert.equal(validateLiveInputText("A".repeat(257)).ok, false);
  assert.equal(validateLiveInputText("账号").ok, false);
  assert.equal(validateLiveInputText("abc\n123").ok, false);
  assert.equal(validateLiveInputText("abc\x7f").ok, false);
  assert.equal(validateLiveInputText("abc\tdef").ok, false);

  assert.equal(isExtendedLiveInputKey("enter"), true);
  assert.equal(isExtendedLiveInputKey("del"), true);
  assert.equal(isExtendedLiveInputKey("tab"), true);
  assert.equal(isExtendedLiveInputKey("back"), false);
  assert.equal(isExtendedLiveInputKey("home"), false);
  assert.equal(isExtendedLiveInputKey("app_switch"), false);
});

test("formatLiveInputAckFeedback handles text and extended editing keys without echoing text", () => {
  const { formatLiveInputAckFeedback } = loadTsModule("features/nodes/livePreviewLogic.ts");

  assert.equal(formatLiveInputAckFeedback({ action: "text", ok: true }), "已发送键盘文本");
  assert.equal(formatLiveInputAckFeedback({ action: "text", ok: false, error: "bad" }), null);
  assert.equal(formatLiveInputAckFeedback({ action: "key", key: "enter", ok: true }), "已按下回车");
  assert.equal(formatLiveInputAckFeedback({ action: "key", key: "del", ok: true }), "已按下退格");
  assert.equal(formatLiveInputAckFeedback({ action: "key", key: "tab", ok: true }), "已按下 Tab");
});

test("mapKeyboardEventToLiveDirectInput and createLiveTextBatcher throttle direct ASCII input safely", async () => {
  const {
    mapKeyboardEventToLiveDirectInput,
    createLiveTextBatcher,
    isEditableEventTarget,
  } = loadTsModule("features/nodes/livePreviewLogic.ts");

  assert.deepStrictEqual(mapKeyboardEventToLiveDirectInput({ key: "Enter" }), { kind: "key", key: "enter" });
  assert.deepStrictEqual(mapKeyboardEventToLiveDirectInput({ key: "Backspace" }), { kind: "key", key: "del" });
  assert.deepStrictEqual(mapKeyboardEventToLiveDirectInput({ key: "Tab" }), { kind: "key", key: "tab" });
  assert.deepStrictEqual(mapKeyboardEventToLiveDirectInput({ key: "Escape" }), { kind: "key", key: "back" });
  assert.deepStrictEqual(mapKeyboardEventToLiveDirectInput({ key: "a" }), { kind: "text", text: "a" });
  assert.equal(mapKeyboardEventToLiveDirectInput({ key: "a", ctrlKey: true }), null);
  assert.equal(mapKeyboardEventToLiveDirectInput({ key: "a", metaKey: true }), null);
  assert.equal(mapKeyboardEventToLiveDirectInput({ key: "中", isComposing: true }), null);
  assert.equal(mapKeyboardEventToLiveDirectInput({ key: "中" }).kind, "unsupported");
  assert.equal(mapKeyboardEventToLiveDirectInput({ key: "Shift" }), null);

  assert.equal(isEditableEventTarget({ tagName: "input" }), true);
  assert.equal(isEditableEventTarget({ tagName: "TEXTAREA" }), true);
  assert.equal(isEditableEventTarget({ tagName: "div", isContentEditable: true }), true);
  assert.equal(isEditableEventTarget({ tagName: "button" }), false);

  const flushed = [];
  const batcher = createLiveTextBatcher((chunk) => flushed.push(chunk), 25);
  batcher.push("h");
  batcher.push("e");
  batcher.push("l");
  batcher.push("lo");
  assert.equal(flushed.length, 0);
  await new Promise((resolve) => setTimeout(resolve, 45));
  assert.deepStrictEqual(flushed, ["hello"]);

  batcher.push("A".repeat(258));
  assert.equal(flushed[1], "A".repeat(256));
  batcher.flush();
  assert.equal(flushed[2], "AA");
  batcher.reset();
});

test("loginRecorderLogic builds steps, reorders, extracts packages/activities, and summarizes locators", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  assert.deepStrictEqual(recorder.toBaseCoords(960, 540, 1920, 1080, 1280, 720), { x: 640, y: 360 });
  assert.equal(recorder.extractPackageNameFromActivity("com.tanyu.cjhwy/.MainActivity"), "com.tanyu.cjhwy");
  assert.equal(recorder.extractShortActivityName("com.tanyu.cjhwy/.LoginActivity"), ".LoginActivity");
  assert.equal(recorder.extractPackageNameFromActivity("invalid"), null);

  const cropLoc = recorder.buildImageCropLocator({
    assetId: "asset_login",
    cropRect: [100, 200, 300, 260],
    srcWidth: 1280,
    srcHeight: 720,
    baseWidth: 1280,
    baseHeight: 720,
    threshold: 0.85,
    withRegion: true,
    regionPadPx: 20,
  });
  assert.deepStrictEqual(cropLoc, {
    type: "image",
    asset_id: "asset_login",
    threshold: 0.85,
    region: [80, 180, 320, 280],
  });

  const tapStep = recorder.buildRecorderStep("tap", cropLoc, { label: "登录按钮" });
  const waitStep = recorder.buildRecorderStep("wait", undefined, { durationSeconds: 4 });
  const userStep = recorder.buildRecorderStep("input_username", { type: "ui", resource_id: "com.g:id/et_user" });
  const passStep = recorder.buildRecorderStep("input_password", { type: "ui", text: "密码" });
  const okStep = recorder.buildRecorderStep("assert_success", { type: "activity", activity_contains: "LobbyActivity" });

  assert.equal(tapStep.name, "点击「登录按钮」");
  assert.equal(waitStep.duration_seconds, 4);
  assert.equal(userStep.input_source, "username");
  assert.equal(passStep.input_source, "password");
  assert.equal(okStep.action, "assert_success");

  const reordered = recorder.moveArrayItem([tapStep, waitStep, okStep], 2, -1);
  assert.deepStrictEqual(reordered.map((s) => s.id), [tapStep.id, okStep.id, waitStep.id]);

  const assets = [{ asset_id: "asset_login", label: "登录按钮", size_bytes: 1234 }];
  assert.match(recorder.summarizeStepLocator(tapStep, assets), /登录按钮/);
  assert.match(recorder.summarizeStepLocator(userStep, assets), /节点账号/);
  assert.match(recorder.summarizeStepLocator(userStep, assets), /et_user/);
  assert.match(recorder.summarizeStepLocator(okStep, assets), /LobbyActivity/);

  assert.equal(recorder.canTestLocator({ type: "none" }), false);
  assert.equal(recorder.canTestLocator({ type: "image", asset_id: "" }), false);
  assert.equal(recorder.canTestLocator(cropLoc), true);
  assert.equal(recorder.canTestLocator({ type: "ui", resource_id: "com.g:id/btn" }), true);
});

test("formatLocatorTestResult, getRecorderTestOverlay, and testLoginTemplateLocator API align with backend contract", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");
  const { HttpStatusError } = loadTsModule("api.ts");

  const hitResponse = {
    matched: true,
    locator_type: "image",
    score: 0.9612,
    point: [640, 360],
    base_point: [640, 360],
    screen_width: 1280,
    screen_height: 720,
    activity: "com.tanyu.cjhwy/.LoginActivity",
    matched_node: {
      text: "登录",
      resource_id: "com.tanyu.cjhwy:id/btn_login",
      content_desc: "",
      class_name: "android.widget.Button",
      bounds: [560, 320, 720, 400],
    },
    duration_ms: 182,
    message: "命中参考图",
  };
  assert.equal(recorder.formatLocatorTestResult(hitResponse), "命中 · 相似度 0.96 · 落点 (640, 360) · 182ms");
  assert.deepStrictEqual(recorder.getRecorderTestOverlay(hitResponse), {
    pointPct: { left: 50, top: 50 },
    boundsPct: { left: 43.75, top: (320 / 720) * 100, width: 12.5, height: (80 / 720) * 100 },
  });

  const missResponse = {
    ...hitResponse,
    matched: false,
    score: null,
    point: null,
    base_point: null,
    matched_node: null,
    duration_ms: 95,
    message: "当前画面未匹配到目标",
  };
  assert.equal(recorder.formatLocatorTestResult(missResponse), "未命中 · 当前画面未匹配到目标 · 95ms");
  assert.match(recorder.formatLocatorTestError(new HttpStatusError(409, JSON.stringify({ detail: "当前 Core 版本不支持实测登号定位器" }))), /不支持实测/);
  assert.match(recorder.formatLocatorTestError(new HttpStatusError(503, JSON.stringify({ detail: "Core 未在线" }))), /未在线/);

  let capturedCall = null;
  t.mock.method(globalThis, "fetch", async (url, init) => {
    capturedCall = { url, init };
    return {
      ok: true,
      status: 200,
      json: async () => hitResponse,
    };
  });

  const result = await opsApi.testLoginTemplateLocator("core-a", 10, {
    locator: { type: "image", asset_id: "asset_login", threshold: 0.82 },
    template_id: "tpl_1",
    base_width: 1280,
    base_height: 720,
  });
  assert.equal(result.matched, true);
  assert.equal(capturedCall.url, "/ops/cores/core-a/nodes/10/login-templates/test-locator");
  assert.equal(capturedCall.init.method, "POST");
  assert.equal(capturedCall.init.cache, "no-store");
  assert.deepStrictEqual(JSON.parse(capturedCall.init.body), {
    locator: { type: "image", asset_id: "asset_login", threshold: 0.82 },
    template_id: "tpl_1",
    base_width: 1280,
    base_height: 720,
  });
});

test("unified locator usage matrix, changeStepActionForStep, and summarizeLocator enforce constraints and offsets", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  // Usage matrix matches contract.
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("tap"), ["coords", "ui", "image"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("pre_detect_taps"), ["coords", "ui", "image"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("input_text"), ["coords", "ui", "image", "none"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("wait_ui"), ["ui", "image", "activity"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("assert_success"), ["ui", "image", "activity", "none"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("manual_guards"), ["ui", "image", "activity"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("logged_in"), ["ui", "image", "activity"]);
  assert.deepStrictEqual(recorder.getAllowedLocatorTypes("logged_out"), ["ui", "image", "activity"]);

  assert.equal(recorder.isLocatorTypeAllowed("tap", "activity"), false);
  assert.equal(recorder.isLocatorTypeAllowed("tap", "none"), false);
  assert.equal(recorder.isLocatorTypeAllowed("input_text", "activity"), false);
  assert.equal(recorder.isLocatorTypeAllowed("wait_ui", "coords"), false);
  assert.equal(recorder.isLocatorTypeAllowed("manual_guards", "coords"), false);

  // changeStepActionForStep strips illegal coords and resets skip on assert_success.
  const coordsTap = {
    id: "s1",
    name: "点击开始",
    action: "tap",
    enabled: true,
    optional: true,
    on_timeout: "skip",
    timeout_seconds: 10,
    after_delay_seconds: 1.5,
    locator: { type: "coords", x: 300, y: 200 },
  };
  const asWaitUi = recorder.changeStepActionForStep(coordsTap, "wait_ui", { baseWidth: 1280, baseHeight: 720 });
  assert.equal(asWaitUi.action, "wait_ui");
  assert.equal(asWaitUi.locator.type, "ui");
  assert.equal("x" in asWaitUi.locator, false);

  const asAssert = recorder.changeStepActionForStep(coordsTap, "assert_success");
  assert.equal(asAssert.action, "assert_success");
  assert.equal(asAssert.locator.type, "none");
  assert.equal(asAssert.on_timeout, "fail");
  assert.equal(asAssert.optional, false);

  const asWait = recorder.changeStepActionForStep(coordsTap, "wait");
  assert.equal("locator" in asWait, false);
  assert.equal("timeout_seconds" in asWait, false);
  assert.equal(asWait.duration_seconds, 3);

  // summarizeLocator renders non-zero offsets and hides zero offsets.
  const assets = [{ asset_id: "img_btn", label: "登录", size_bytes: 120 }];
  assert.match(
    recorder.summarizeLocator({ type: "image", asset_id: "img_btn", threshold: 0.85, offset_x: 12, offset_y: -8 }, assets),
    /偏移\(\+12,-8\)/,
  );
  assert.equal(
    recorder.summarizeLocator({ type: "ui", text: "确定", offset_x: 0, offset_y: 0 }, assets).includes("偏移"),
    false,
  );
  assert.match(
    recorder.summarizeLocator({ type: "ui", resource_id: "com.g:id/item", index: 2, offset_x: -4, offset_y: 0 }, assets),
    /\[2\].*偏移\(-4,0\)/,
  );

  // Keyevent validation supports aliases and numeric Android keycodes 1..300.
  assert.equal(recorder.isValidKeyeventValue("back"), true);
  assert.equal(recorder.isValidKeyeventValue("66"), true);
  assert.equal(recorder.isValidKeyeventValue("300"), true);
  assert.equal(recorder.isValidKeyeventValue("0"), false);
  assert.equal(recorder.isValidKeyeventValue("301"), false);
  assert.equal(recorder.formatKeyeventLabel("66"), "键码 66");
});

test("UI index calculation runs on full snapshot.ui_nodes and mergeCapturedLocator preserves same-type params", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  const mkNode = (overrides) => ({
    resource_id: "",
    text: "",
    content_desc: "",
    class_name: "android.widget.EditText",
    clickable: true,
    focusable: true,
    enabled: true,
    bounds: [0, 0, 100, 40],
    center: [50, 20],
    ...overrides,
  });

  const fullNodes = [
    mkNode({ resource_id: "com.g:id/input", bounds: [10, 10, 200, 50], center: [105, 30] }),
    mkNode({ resource_id: "com.g:id/other", text: "标题", bounds: [10, 60, 200, 100], center: [105, 80] }),
    mkNode({ resource_id: "com.g:id/input", bounds: [10, 120, 200, 160], center: [105, 140] }),
    mkNode({ resource_id: "com.g:id/input", bounds: [10, 180, 200, 220], center: [105, 200] }),
  ];

  const thirdMatch = recorder.buildUiLocatorFromNodeWithIndex(fullNodes[3], fullNodes);
  assert.equal(thirdMatch.matchCount, 3);
  assert.equal(thirdMatch.matchPosition, 3);
  assert.equal(thirdMatch.index, 2);
  assert.deepStrictEqual(thirdMatch.locator, {
    type: "ui",
    resource_id: "com.g:id/input",
    index: 2,
  });

  const firstMatch = recorder.buildUiLocatorFromNodeWithIndex(fullNodes[0], fullNodes);
  assert.equal(firstMatch.matchCount, 3);
  assert.equal(firstMatch.matchPosition, 1);
  assert.equal(firstMatch.index, 0);
  assert.equal(firstMatch.exceedsIndexLimit, false);
  assert.equal("index" in firstMatch.locator, false);

  // Object identity breaks ties for identical bounds, and >50 matches flag exceedsIndexLimit.
  const identicalNodes = Array.from({ length: 53 }, () => mkNode({ resource_id: "com.g:id/dup", bounds: [0, 0, 50, 20], center: [25, 10] }));
  const dupSecond = recorder.buildUiLocatorFromNodeWithIndex(identicalNodes[1], identicalNodes);
  assert.equal(dupSecond.index, 1);
  assert.equal(dupSecond.exceedsIndexLimit, false);
  const dupOverflow = recorder.buildUiLocatorFromNodeWithIndex(identicalNodes[51], identicalNodes);
  assert.equal(dupOverflow.matchPosition, 52);
  assert.equal(dupOverflow.exceedsIndexLimit, true);

  // Same-type image update preserves threshold, offset_x, offset_y.
  const imgMerged = recorder.mergeCapturedLocator(
    { type: "image", asset_id: "old_img", threshold: 0.91, offset_x: 15, offset_y: -6 },
    { type: "image", asset_id: "new_img", threshold: 0.82, region: [10, 20, 100, 80] },
  );
  assert.equal(imgMerged.typeChanged, false);
  assert.deepStrictEqual(imgMerged.locator, {
    type: "image",
    asset_id: "new_img",
    threshold: 0.91,
    region: [10, 20, 100, 80],
    offset_x: 15,
    offset_y: -6,
  });

  // Same-type UI update preserves offset_x, offset_y.
  const uiMerged = recorder.mergeCapturedLocator(
    { type: "ui", text: "旧按钮", offset_x: 8, offset_y: 4 },
    { type: "ui", resource_id: "com.g:id/new_btn", index: 1 },
  );
  assert.equal(uiMerged.typeChanged, false);
  assert.deepStrictEqual(uiMerged.locator, {
    type: "ui",
    resource_id: "com.g:id/new_btn",
    index: 1,
    offset_x: 8,
    offset_y: 4,
  });

  // Cross-type update flags typeChanged and does not leak old threshold/offsets.
  const switched = recorder.mergeCapturedLocator(
    { type: "image", asset_id: "old_img", threshold: 0.95, offset_x: 12, offset_y: -3 },
    { type: "ui", text: "登录" },
  );
  assert.equal(switched.typeChanged, true);
  assert.deepStrictEqual(switched.locator, { type: "ui", text: "登录" });
});

test("findAssetReferences and scaleTemplateLocatorsForResolution work across all template buckets", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  const tpl = {
    schema_version: 1,
    id: "tpl_a",
    name: "测试模板",
    description: "",
    game_packages: [],
    base_width: 1280,
    base_height: 720,
    launch_game: true,
    force_stop_before_launch: true,
    step_timeout_seconds: 25,
    manual_timeout_seconds: 900,
    settle_seconds: 5,
    steps: [
      {
        id: "s1",
        name: "点击开始",
        action: "tap",
        enabled: true,
        on_timeout: "manual",
        after_delay_seconds: 1,
        locator: { type: "coords", x: 640, y: 360 },
      },
      {
        id: "s2",
        name: "点登录",
        action: "tap",
        enabled: true,
        on_timeout: "manual",
        after_delay_seconds: 1,
        locator: { type: "image", asset_id: "a1", threshold: 0.85, region: [100, 100, 300, 200], offset_x: 10, offset_y: -10 },
      },
    ],
    manual_guards: [
      { id: "g1", name: "验证码", enabled: true, prompt: "处理", locator: { type: "image", asset_id: "a1", threshold: 0.82 } },
    ],
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      pre_detect_taps: [{ type: "image", asset_id: "a1", threshold: 0.82 }],
      logged_in_locators: [{ type: "image", asset_id: "a2", threshold: 0.82 }],
      logged_out_locators: [{ type: "image", asset_id: "a1", threshold: 0.82 }],
    },
    assets: [],
  };

  const refs = recorder.findAssetReferences(tpl, "a1");
  assert.equal(refs.length, 4);
  assert.equal(recorder.findAssetReferences(tpl, "a2").length, 1);
  assert.equal(recorder.findAssetReferences(tpl, "unused").length, 0);

  const scaled = recorder.scaleTemplateLocatorsForResolution(tpl, 1280, 720, 1920, 1080);
  assert.deepStrictEqual(scaled.steps[0].locator, { type: "coords", x: 960, y: 540 });
  assert.deepStrictEqual(scaled.steps[1].locator.region, [150, 150, 450, 300]);
  assert.equal(scaled.steps[1].locator.offset_x, 15);
  assert.equal(scaled.steps[1].locator.offset_y, -15);
});

test("resolveAssetDefaultRegion prioritizes asset default_region and falls back across template buckets", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  const assets = [
    { asset_id: "img_with_default", label: "公告关闭", size_bytes: 200, default_region: [900, 40, 1220, 180] },
    { asset_id: "img_legacy_step", label: "开始游戏", size_bytes: 300 },
    { asset_id: "img_legacy_relogin", label: "重登按钮", size_bytes: 250 },
    { asset_id: "img_legacy_pre", label: "前置弹窗", size_bytes: 180 },
    { asset_id: "img_legacy_guard", label: "验证码图", size_bytes: 190 },
    { asset_id: "img_no_region", label: "无区图", size_bytes: 120 },
  ];

  const tpl = {
    steps: [
      { id: "s1", locator: { type: "image", asset_id: "img_with_default", region: [10, 10, 50, 50] } },
      { id: "s2", locator: { type: "image", asset_id: "img_legacy_step", region: [200, 300, 500, 420] } },
    ],
    relogin_detection: {
      enabled: true,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      on_detect_timeout: "fallback_start",
      logged_in_locators: [{ type: "image", asset_id: "img_legacy_relogin", region: [100, 20, 320, 120] }],
      logged_out_locators: [{ type: "image", asset_id: "img_legacy_guard", region: [0, 0, 100, 0] }], // invalid height -> skipped
      pre_detect_taps: [{ type: "image", asset_id: "img_legacy_pre", region: [800, 80, 1180, 240] }],
    },
    manual_guards: [
      { id: "g1", locator: { type: "image", asset_id: "img_legacy_guard", region: [300, 150, 980, 560] } },
    ],
  };

  // Explicit asset.default_region wins over step region and returns a fresh cloned array.
  const direct = recorder.resolveAssetDefaultRegion("img_with_default", assets, tpl);
  assert.deepStrictEqual(direct, [900, 40, 1220, 180]);
  direct[0] = 0;
  assert.deepStrictEqual(assets[0].default_region, [900, 40, 1220, 180]);

  // Fallback scanning order across template buckets.
  assert.deepStrictEqual(recorder.resolveAssetDefaultRegion("img_legacy_step", assets, tpl), [200, 300, 500, 420]);
  assert.deepStrictEqual(recorder.resolveAssetDefaultRegion("img_legacy_relogin", assets, tpl), [100, 20, 320, 120]);
  assert.deepStrictEqual(recorder.resolveAssetDefaultRegion("img_legacy_pre", assets, tpl), [800, 80, 1180, 240]);
  assert.deepStrictEqual(recorder.resolveAssetDefaultRegion("img_legacy_guard", assets, tpl), [300, 150, 980, 560]);
  assert.equal(recorder.resolveAssetDefaultRegion("img_no_region", assets, tpl), undefined);
  assert.equal(recorder.resolveAssetDefaultRegion("", assets, tpl), undefined);
});

test("updateImageLocatorAsset inherits new region, clears stale region/offsets, and handles empty asset", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");
  const prev = {
    type: "image",
    asset_id: "img_a",
    threshold: 0.9,
    region: [10, 20, 120, 80],
    offset_x: 12,
    offset_y: -6,
  };

  // Switching to B with inherited default region replaces region and strips old offsets, preserving threshold.
  const nextRegion = [400, 500, 780, 620];
  const switchedWithRegion = recorder.updateImageLocatorAsset(prev, "img_b", nextRegion);
  assert.deepStrictEqual(switchedWithRegion, {
    type: "image",
    asset_id: "img_b",
    threshold: 0.9,
    region: [400, 500, 780, 620],
  });
  nextRegion[0] = 999;
  assert.equal(switchedWithRegion.region[0], 400);

  // Switching to C with no default region strips A's region and offsets to prevent cross-asset leak.
  const switchedNoRegion = recorder.updateImageLocatorAsset(prev, "img_c");
  assert.deepStrictEqual(switchedNoRegion, {
    type: "image",
    asset_id: "img_c",
    threshold: 0.9,
  });

  // Clearing asset_id also strips region even if an inherited region is accidentally passed.
  const cleared = recorder.updateImageLocatorAsset(prev, "", [1, 2, 10, 20]);
  assert.deepStrictEqual(cleared, {
    type: "image",
    asset_id: "",
    threshold: 0.9,
  });

  // Same asset_id is a no-op returning the original reference.
  assert.equal(recorder.updateImageLocatorAsset(prev, "img_a", [0, 0, 100, 100]), prev);
});

test("region mapping helpers preserve image fields and handle resolution scaling and reverse drags", () => {
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  const original = {
    type: "image",
    asset_id: "img_btn",
    threshold: 0.88,
    region: [100, 200, 300, 280],
    offset_x: 6,
    offset_y: -4,
  };
  const updated = recorder.applyRegionToLocator(original, [600, 400, 960, 620]);
  assert.deepStrictEqual(updated, {
    type: "image",
    asset_id: "img_btn",
    threshold: 0.88,
    region: [600, 400, 960, 620],
    offset_x: 6,
    offset_y: -4,
  });
  assert.deepStrictEqual(recorder.applyRegionToLocator(updated, null), {
    type: "image",
    asset_id: "img_btn",
    threshold: 0.88,
    offset_x: 6,
    offset_y: -4,
  });

  // Reverse drag on 1920x1080 mapped down to 1280x720 base resolution.
  assert.deepStrictEqual(
    recorder.srcRectToBaseRegion([1440, 810, 960, 270], 1920, 1080, 1280, 720),
    [640, 180, 960, 540],
  );
  assert.deepStrictEqual(
    recorder.baseRegionToSrcRect([640, 180, 960, 540], 1280, 720, 1920, 1080),
    [960, 270, 1440, 810],
  );
  assert.deepStrictEqual(
    recorder.computeExpandedRegion([100, 200, 300, 260], 1280, 720, 1280, 720, 40),
    [60, 160, 340, 300],
  );
  assert.equal(recorder.regionsEqual([10, 20, 30, 40], [10, 20, 30, 40]), true);
  assert.equal(recorder.regionsEqual([10, 20, 30, 40], [10, 20, 31, 40]), false);
  assert.equal(recorder.formatRegionReadout([60, 160, 340, 300]), "[60, 160, 340, 300] · 280×140");
});

test("dry-run pure helpers and asset PATCH / test-locator inline image API contracts", async (t) => {
  const storage = createMemoryStorage({ "ldplayer2.console.auth": "ops-token" });
  mockGlobal(t, "localStorage", storage);
  mockGlobal(t, "window", { dispatchEvent: () => true, setTimeout });
  const opsApi = loadTsModule("features/ops/api.ts");
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");

  assert.equal(recorder.resolveKeyeventToLiveKey("back"), "back");
  assert.equal(recorder.resolveKeyeventToLiveKey("escape"), "back");
  assert.equal(recorder.resolveKeyeventToLiveKey("4"), "back");
  assert.equal(recorder.resolveKeyeventToLiveKey("66"), "enter");
  assert.equal(recorder.resolveKeyeventToLiveKey("67"), "del");
  assert.equal(recorder.resolveKeyeventToLiveKey("61"), "tab");
  assert.equal(recorder.resolveKeyeventToLiveKey("home"), "home");
  assert.equal(recorder.resolveKeyeventToLiveKey("187"), "app_switch");
  assert.equal(recorder.resolveKeyeventToLiveKey("24"), null);

  assert.deepStrictEqual(recorder.computeNormalizedTapFromBase(640, 360, 1280, 720), { x: 0.5, y: 0.5 });
  assert.deepStrictEqual(
    recorder.computeNormalizedTapFromTestResult({
      matched: true,
      point: [960, 540],
      base_point: [640, 360],
      screen_width: 1920,
      screen_height: 1080,
    }, 1280, 720),
    { x: 0.5, y: 0.5 },
  );
  assert.equal(
    recorder.computeNormalizedTapFromTestResult({
      matched: false,
      point: [100, 100],
      base_point: [100, 100],
      screen_width: 1280,
      screen_height: 720,
    }, 1280, 720),
    null,
  );
  assert.equal(recorder.clampStepTimeoutSeconds({ timeout_seconds: undefined }, 25), 25);
  assert.equal(recorder.clampStepTimeoutSeconds({ timeout_seconds: 0.2 }, 25), 1);
  assert.equal(recorder.clampStepTimeoutSeconds({ timeout_seconds: 999 }, 25), 180);

  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, method: init.method, body: JSON.parse(init.body) });
    return {
      ok: true,
      status: 200,
      json: async () => ({ asset_id: "img_1", label: "按钮", size_bytes: 100, default_region: [10, 20, 30, 40] }),
    };
  });

  // testLoginTemplateLocator forwards image_png_base64 and crop.
  await opsApi.testLoginTemplateLocator("core-a", 3, {
    locator: { type: "image", asset_id: "preview_crop", threshold: 0.82 },
    image_png_base64: "iVBORw0KGgo=",
    crop: [10, 20, 50, 60],
    base_width: 1280,
    base_height: 720,
  });
  assert.deepStrictEqual(calls[0].body, {
    locator: { type: "image", asset_id: "preview_crop", threshold: 0.82 },
    base_width: 1280,
    base_height: 720,
    image_png_base64: "iVBORw0KGgo=",
    crop: [10, 20, 50, 60],
  });

  // uploadLoginTemplateAsset forwards default_region.
  await opsApi.uploadLoginTemplateAsset("tpl_1", {
    png_base64: "iVBORw0KGgo=",
    label: "按钮",
    crop: [10, 20, 50, 60],
    default_region: [0, 0, 120, 140],
  });
  assert.equal(calls[1].url, "/ops/login-templates/tpl_1/assets");
  assert.equal(calls[1].method, "POST");
  assert.deepStrictEqual(calls[1].body.default_region, [0, 0, 120, 140]);

  // updateLoginTemplateAsset uses PATCH and supports explicit null to clear.
  await opsApi.updateLoginTemplateAsset("tpl_1", "img_1", { default_region: [10, 20, 30, 40] });
  assert.equal(calls[2].url, "/ops/login-templates/tpl_1/assets/img_1");
  assert.equal(calls[2].method, "PATCH");
  assert.deepStrictEqual(calls[2].body, { default_region: [10, 20, 30, 40] });

  await opsApi.updateLoginTemplateAsset("tpl_1", "img_1", { default_region: null });
  assert.deepStrictEqual(calls[3].body, { default_region: null });
});

test("204 No Content delete requests succeed cleanly and findAssetReferences scans remote_challenges", async (t) => {
  mockGlobal(t, "localStorage", createMemoryStorage({ ldplayer2_console_token: "tok" }));
  const recorder = loadTsModule("features/ops/loginRecorderLogic.ts");
  const opsApi = loadTsModule("features/ops/api.ts");

  const deletedUrls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    deletedUrls.push({ url, method: init.method });
    return {
      ok: true,
      status: 204,
      text: async () => "",
      json: async () => {
        throw new SyntaxError("Unexpected end of JSON input");
      },
    };
  });

  await assert.doesNotReject(() => opsApi.deleteLoginTemplate("tpl_del"));
  await assert.doesNotReject(() => opsApi.deleteLoginTemplateAsset("tpl_del", "img_del"));
  await assert.doesNotReject(() => opsApi.revokeLoginCredentialSession("sess_del"));
  assert.deepStrictEqual(deletedUrls, [
    { url: "/ops/login-templates/tpl_del", method: "DELETE" },
    { url: "/ops/login-templates/tpl_del/assets/img_del", method: "DELETE" },
    { url: "/ops/login/sessions/sess_del", method: "DELETE" },
  ]);

  const refs = recorder.findAssetReferences(
    {
      steps: [],
      manual_guards: [],
      relogin_detection: { enabled: false, logged_in_locators: [], logged_out_locators: [], pre_detect_taps: [] },
      remote_challenges: [
        {
          id: "sms_1",
          name: "短信验证码",
          enabled: true,
          challenge_type: "sms_code",
          prompt: "请输入验证码",
          locator: { type: "image", asset_id: "img_sms_trigger" },
          input_locator: { type: "image", asset_id: "img_sms_input" },
          submit_locator: { type: "image", asset_id: "img_sms_submit" },
        },
      ],
    },
    "img_sms_input",
  );
  assert.deepStrictEqual(refs, ["远程验证码 #1「短信验证码」（输入框）"]);

  const challengeRegion = recorder.resolveAssetDefaultRegion(
    "img_sms_trigger",
    [{ asset_id: "img_sms_trigger", label: "短信触发图", size_bytes: 120 }],
    {
      steps: [],
      manual_guards: [],
      relogin_detection: { enabled: false, logged_in_locators: [], logged_out_locators: [], pre_detect_taps: [] },
      remote_challenges: [
        {
          id: "sms_1",
          name: "短信验证码",
          enabled: true,
          challenge_type: "sms_code",
          prompt: "请输入验证码",
          locator: { type: "image", asset_id: "img_sms_trigger", region: [200, 150, 600, 320] },
          input_locator: { type: "image", asset_id: "img_sms_input" },
        },
      ],
    },
  );
  assert.deepStrictEqual(challengeRegion, [200, 150, 600, 320]);
});

test("reorderSteps and computeReorderedIndex reorder immutably and guard bounds", () => {
  const { reorderSteps, computeReorderedIndex } = loadTsModule("features/ops/loginRecorderLogic.ts");
  const original = ["a", "b", "c", "d"];
  const snapshot = [...original];

  assert.deepStrictEqual(reorderSteps(original, 0, 2), ["b", "c", "a", "d"]);
  assert.deepStrictEqual(reorderSteps(original, 3, 1), ["a", "d", "b", "c"]);
  assert.deepStrictEqual(reorderSteps(original, 1, 1), ["a", "b", "c", "d"]);
  assert.notStrictEqual(reorderSteps(original, 1, 1), original);
  assert.deepStrictEqual(reorderSteps(original, -1, 2), ["a", "b", "c", "d"]);
  assert.deepStrictEqual(reorderSteps(original, 0, 4), ["a", "b", "c", "d"]);
  assert.deepStrictEqual(reorderSteps([], 0, 0), []);
  assert.deepStrictEqual(original, snapshot, "original array must not be mutated");

  assert.equal(computeReorderedIndex(0, 1, "before"), 0);
  assert.equal(computeReorderedIndex(0, 1, "after"), 1);
  assert.equal(computeReorderedIndex(0, 2, "after"), 2);
  assert.equal(computeReorderedIndex(2, 0, "before"), 0);
  assert.equal(computeReorderedIndex(2, 1, "after"), 2);
  assert.equal(computeReorderedIndex(2, 1, "before"), 1);
});

test("createNewRecorderDraft initializes configurable relogin pre-tap defaults", () => {
  const { createNewRecorderDraft } = loadTsModule("features/ops/loginRecorderLogic.ts");
  const draft = createNewRecorderDraft(0);
  assert.equal(draft.relogin_detection.detect_timeout_seconds, 30);
  assert.equal(draft.relogin_detection.poll_interval_seconds, 1.5);
  assert.equal(draft.relogin_detection.pre_tap_cooldown_seconds, 2.5);
  assert.equal(draft.relogin_detection.pre_tap_max_triggers, 6);
});
