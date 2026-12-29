import { HttpStatusError } from "../../api";
import type { LiveInputKey } from "../../types";
import { extractDetailString, normalizeReloginDetection } from "./logic";
import type {
  LoginLocator,
  LoginLocatorTestResponse,
  LoginLocatorType,
  LoginStep,
  LoginStepAction,
  LoginTemplate,
  LoginTemplateAsset,
  UiSnapshotNode,
} from "./types";

export type RecorderPickMode = "crop" | "coords" | "ui" | "activity";

export type LocatorUsage =
  | "tap"
  | "pre_detect_taps"
  | "input_text"
  | "wait_ui"
  | "assert_success"
  | "manual_guards"
  | "logged_in"
  | "logged_out";

export type RecorderQuickStepKind =
  | "tap"
  | "wait_ui"
  | "input_username"
  | "input_password"
  | "input_literal"
  | "assert_success"
  | "wait"
  | "keyevent"
  | "pause_manual";

export const LOCATOR_USAGE_ALLOWED_TYPES: Record<LocatorUsage, readonly LoginLocatorType[]> = {
  tap: ["coords", "ui", "image"],
  pre_detect_taps: ["coords", "ui", "image"],
  input_text: ["coords", "ui", "image", "none"],
  wait_ui: ["ui", "image", "activity"],
  assert_success: ["ui", "image", "activity", "none"],
  manual_guards: ["ui", "image", "activity"],
  logged_in: ["ui", "image", "activity"],
  logged_out: ["ui", "image", "activity"],
};

export const STEP_ACTION_LABELS: Record<LoginStepAction, string> = {
  wait: "等待",
  wait_ui: "等界面",
  tap: "点击",
  input_text: "输入",
  keyevent: "按键",
  pause_manual: "人工",
  assert_success: "校验",
};

export const STEP_ACTION_FULL_OPTIONS: ReadonlyArray<{ value: LoginStepAction; label: string }> = [
  { value: "wait", label: "固定等待" },
  { value: "wait_ui", label: "等待界面出现" },
  { value: "tap", label: "点击目标" },
  { value: "input_text", label: "输入文本 / 账密" },
  { value: "keyevent", label: "发送按键" },
  { value: "pause_manual", label: "暂停人工处理" },
  { value: "assert_success", label: "校验登录成功" },
];

export const RECORDER_PICK_MODE_LABELS: Record<RecorderPickMode, string> = {
  crop: "框选识图",
  coords: "等比坐标",
  ui: "原生控件",
  activity: "当前界面",
};

export const RECORDER_KEYEVENT_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: "back", label: "返回键" },
  { value: "enter", label: "回车键" },
  { value: "tab", label: "切换焦点 (Tab)" },
  { value: "home", label: "主页键" },
  { value: "escape", label: "取消键 (Esc)" },
  { value: "del", label: "退格键" },
  { value: "app_switch", label: "多任务键" },
];

export const KEYEVENT_ALIAS_SET = new Set(RECORDER_KEYEVENT_OPTIONS.map((item) => item.value));

export const RECORDER_TIMEOUT_POLICY_OPTIONS: ReadonlyArray<{
  value: LoginStep["on_timeout"];
  label: string;
}> = [
  { value: "skip", label: "跳过继续" },
  { value: "manual", label: "转人工接管" },
  { value: "fail", label: "直接报错" },
];

export function getAllowedLocatorTypes(usage: LocatorUsage): readonly LoginLocatorType[] {
  return LOCATOR_USAGE_ALLOWED_TYPES[usage];
}

export function isLocatorTypeAllowed(usage: LocatorUsage, type: LoginLocatorType): boolean {
  return LOCATOR_USAGE_ALLOWED_TYPES[usage].includes(type);
}

export function getLocatorUsageFromStepAction(action: LoginStepAction): LocatorUsage | null {
  if (
    action === "tap"
    || action === "input_text"
    || action === "wait_ui"
    || action === "assert_success"
  ) {
    return action;
  }
  return null;
}

export function clampOffsetValue(raw: string | number | undefined | null): number | undefined {
  if (raw === undefined || raw === null || raw === "") return undefined;
  const num = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isFinite(num)) return undefined;
  const rounded = Math.round(num);
  if (rounded === 0) return undefined;
  return Math.max(-2000, Math.min(2000, rounded));
}

export function createDefaultLocatorForUsage(
  usage: LocatorUsage,
  preferredType?: LoginLocatorType,
  baseWidth = 1280,
  baseHeight = 720,
  assets: readonly LoginTemplateAsset[] = [],
): LoginLocator {
  const allowed = getAllowedLocatorTypes(usage);
  const type = preferredType && allowed.includes(preferredType) ? preferredType : allowed[0];
  if (type === "coords") {
    return {
      type: "coords",
      x: Math.max(0, Math.round(baseWidth / 2)),
      y: Math.max(0, Math.round(baseHeight / 2)),
    };
  }
  if (type === "ui") {
    return { type: "ui", text_contains: "" };
  }
  if (type === "image") {
    return { type: "image", asset_id: assets[0]?.asset_id ?? "", threshold: 0.82 };
  }
  if (type === "activity") {
    return { type: "activity", activity_contains: "" };
  }
  return { type: "none" };
}

export function changeStepActionForStep(
  current: LoginStep,
  nextAction: LoginStepAction,
  options?: { baseWidth?: number; baseHeight?: number; assets?: readonly LoginTemplateAsset[] },
): LoginStep {
  const baseWidth = options?.baseWidth ?? 1280;
  const baseHeight = options?.baseHeight ?? 720;
  const assets = options?.assets ?? [];
  const base: LoginStep = {
    id: current.id,
    name: current.name,
    action: nextAction,
    enabled: current.enabled,
    optional: false,
    on_timeout: current.on_timeout,
    after_delay_seconds: current.after_delay_seconds,
  };
  if (
    nextAction !== "wait"
    && nextAction !== "keyevent"
    && nextAction !== "pause_manual"
    && current.timeout_seconds !== undefined
  ) {
    base.timeout_seconds = current.timeout_seconds;
  }

  if (nextAction === "wait") {
    base.on_timeout = "fail";
    base.optional = false;
    base.duration_seconds = current.duration_seconds ?? 3;
    return base;
  }
  if (nextAction === "keyevent") {
    base.on_timeout = "skip";
    base.optional = true;
    base.key = current.key ?? "back";
    return base;
  }
  if (nextAction === "pause_manual") {
    base.on_timeout = "manual";
    base.optional = false;
    base.manual_prompt = current.manual_prompt ?? "请在实时直播窗完成人工处理后点击继续";
    return base;
  }
  if (nextAction === "input_text") {
    base.on_timeout = current.on_timeout === "skip" || current.on_timeout === "fail" ? current.on_timeout : "manual";
    base.optional = base.on_timeout === "skip";
    base.input_source = current.input_source ?? "username";
    if (base.input_source === "literal" && current.literal_value !== undefined) {
      base.literal_value = current.literal_value;
    }
    base.clear_first = current.clear_first ?? true;
    base.hide_keyboard = Boolean(current.hide_keyboard);
    base.locator = current.locator && isLocatorTypeAllowed("input_text", current.locator.type)
      ? { ...current.locator }
      : { type: "none" };
    return base;
  }
  if (nextAction === "tap") {
    base.on_timeout = current.on_timeout === "skip" || current.on_timeout === "fail" ? current.on_timeout : "manual";
    base.optional = base.on_timeout === "skip";
    base.locator = current.locator && isLocatorTypeAllowed("tap", current.locator.type)
      ? { ...current.locator }
      : createDefaultLocatorForUsage("tap", "coords", baseWidth, baseHeight, assets);
    return base;
  }
  if (nextAction === "wait_ui") {
    base.on_timeout = current.on_timeout === "skip" || current.on_timeout === "fail" ? current.on_timeout : "manual";
    base.optional = base.on_timeout === "skip";
    base.locator = current.locator && isLocatorTypeAllowed("wait_ui", current.locator.type)
      ? { ...current.locator }
      : createDefaultLocatorForUsage("wait_ui", "ui", baseWidth, baseHeight, assets);
    return base;
  }
  // assert_success never allows skip or coords
  base.on_timeout = current.on_timeout === "manual" ? "manual" : "fail";
  base.optional = false;
  base.locator = current.locator && isLocatorTypeAllowed("assert_success", current.locator.type)
    ? { ...current.locator }
    : { type: "none" };
  return base;
}

export function isValidKeyeventValue(raw: string): boolean {
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed) return false;
  if (KEYEVENT_ALIAS_SET.has(trimmed)) return true;
  if (/^\d+$/.test(trimmed)) {
    const num = Number(trimmed);
    return Number.isInteger(num) && num >= 1 && num <= 300;
  }
  return false;
}

export function formatKeyeventLabel(key: string | undefined): string {
  const trimmed = (key ?? "back").trim().toLowerCase();
  const alias = RECORDER_KEYEVENT_OPTIONS.find((item) => item.value === trimmed);
  if (alias) return alias.label;
  if (/^\d+$/.test(trimmed)) return `键码 ${trimmed}`;
  return trimmed || "返回键";
}

export function toBaseCoords(
  px: number,
  py: number,
  srcWidth: number,
  srcHeight: number,
  baseWidth: number,
  baseHeight: number,
): { x: number; y: number } {
  if (srcWidth <= 0 || srcHeight <= 0 || baseWidth <= 0 || baseHeight <= 0) {
    return { x: Math.round(px), y: Math.round(py) };
  }
  return {
    x: Math.max(0, Math.min(baseWidth, Math.round((px / srcWidth) * baseWidth))),
    y: Math.max(0, Math.min(baseHeight, Math.round((py / srcHeight) * baseHeight))),
  };
}

export function isValidRegion(value: unknown): value is [number, number, number, number] {
  if (!Array.isArray(value) || value.length !== 4) return false;
  const [x1, y1, x2, y2] = value;
  return (
    typeof x1 === "number" && Number.isFinite(x1)
    && typeof y1 === "number" && Number.isFinite(y1)
    && typeof x2 === "number" && Number.isFinite(x2)
    && typeof y2 === "number" && Number.isFinite(y2)
    && x1 >= 0 && y1 >= 0
    && x2 > x1 && y2 > y1
  );
}

export function cloneRegion(
  region: [number, number, number, number] | null | undefined,
): [number, number, number, number] | undefined {
  if (!isValidRegion(region)) return undefined;
  return [
    Math.round(region[0]),
    Math.round(region[1]),
    Math.round(region[2]),
    Math.round(region[3]),
  ];
}

export function regionsEqual(
  a: [number, number, number, number] | null | undefined,
  b: [number, number, number, number] | null | undefined,
): boolean {
  const validA = isValidRegion(a);
  const validB = isValidRegion(b);
  if (!validA && !validB) return true;
  if (!validA || !validB) return false;
  return (
    Math.round(a[0]) === Math.round(b[0])
    && Math.round(a[1]) === Math.round(b[1])
    && Math.round(a[2]) === Math.round(b[2])
    && Math.round(a[3]) === Math.round(b[3])
  );
}

export function srcRectToBaseRegion(
  rect: [number, number, number, number],
  srcWidth: number,
  srcHeight: number,
  baseWidth: number,
  baseHeight: number,
): [number, number, number, number] {
  const x1Raw = Math.min(rect[0], rect[2]);
  const y1Raw = Math.min(rect[1], rect[3]);
  const x2Raw = Math.max(rect[0], rect[2]);
  const y2Raw = Math.max(rect[1], rect[3]);
  if (srcWidth <= 0 || srcHeight <= 0 || baseWidth <= 0 || baseHeight <= 0) {
    const x1 = Math.max(0, Math.round(x1Raw));
    const y1 = Math.max(0, Math.round(y1Raw));
    return [x1, y1, Math.max(x1 + 1, Math.round(x2Raw)), Math.max(y1 + 1, Math.round(y2Raw))];
  }
  const p1 = toBaseCoords(x1Raw, y1Raw, srcWidth, srcHeight, baseWidth, baseHeight);
  const p2 = toBaseCoords(x2Raw, y2Raw, srcWidth, srcHeight, baseWidth, baseHeight);
  const x1 = Math.max(0, Math.min(baseWidth - 1, p1.x));
  const y1 = Math.max(0, Math.min(baseHeight - 1, p1.y));
  const x2 = Math.max(x1 + 1, Math.min(baseWidth, p2.x));
  const y2 = Math.max(y1 + 1, Math.min(baseHeight, p2.y));
  return [x1, y1, x2, y2];
}

export function computeExpandedRegion(
  cropRect: [number, number, number, number],
  srcWidth: number,
  srcHeight: number,
  baseWidth: number,
  baseHeight: number,
  regionPadPx = 40,
): [number, number, number, number] {
  const pad = Number.isFinite(regionPadPx) ? Math.max(0, regionPadPx) : 40;
  const x1 = Math.min(cropRect[0], cropRect[2]);
  const y1 = Math.min(cropRect[1], cropRect[3]);
  const x2 = Math.max(cropRect[0], cropRect[2]);
  const y2 = Math.max(cropRect[1], cropRect[3]);
  if (srcWidth <= 0 || srcHeight <= 0) {
    return srcRectToBaseRegion(
      [Math.max(0, x1 - pad), Math.max(0, y1 - pad), x2 + pad, y2 + pad],
      srcWidth,
      srcHeight,
      baseWidth,
      baseHeight,
    );
  }
  return srcRectToBaseRegion(
    [
      Math.max(0, x1 - pad),
      Math.max(0, y1 - pad),
      Math.min(srcWidth, x2 + pad),
      Math.min(srcHeight, y2 + pad),
    ],
    srcWidth,
    srcHeight,
    baseWidth,
    baseHeight,
  );
}

export function baseRegionToSrcRect(
  region: [number, number, number, number] | null | undefined,
  baseWidth: number,
  baseHeight: number,
  srcWidth: number,
  srcHeight: number,
): [number, number, number, number] | null {
  if (!isValidRegion(region) || baseWidth <= 0 || baseHeight <= 0 || srcWidth <= 0 || srcHeight <= 0) {
    return null;
  }
  const rx = srcWidth / baseWidth;
  const ry = srcHeight / baseHeight;
  const x1 = Math.max(0, Math.min(srcWidth - 1, region[0] * rx));
  const y1 = Math.max(0, Math.min(srcHeight - 1, region[1] * ry));
  const x2 = Math.max(x1 + 1, Math.min(srcWidth, region[2] * rx));
  const y2 = Math.max(y1 + 1, Math.min(srcHeight, region[3] * ry));
  return [x1, y1, x2, y2];
}

export function formatRegionReadout(region: [number, number, number, number]): string {
  const [x1, y1, x2, y2] = region.map((v) => Math.round(v));
  return `[${x1}, ${y1}, ${x2}, ${y2}] · ${Math.max(0, x2 - x1)}×${Math.max(0, y2 - y1)}`;
}

export function buildImageCropLocator(params: {
  assetId: string;
  cropRect: [number, number, number, number];
  srcWidth: number;
  srcHeight: number;
  baseWidth: number;
  baseHeight: number;
  threshold?: number;
  withRegion?: boolean;
  regionPadPx?: number;
}): LoginLocator {
  const {
    assetId,
    cropRect,
    srcWidth,
    srcHeight,
    baseWidth,
    baseHeight,
    threshold = 0.82,
    withRegion = false,
    regionPadPx = 40,
  } = params;
  const safeThreshold = Math.min(0.99, Math.max(0.5, Number.isFinite(threshold) ? threshold : 0.82));
  const locator: LoginLocator = {
    type: "image",
    asset_id: assetId,
    threshold: Math.round(safeThreshold * 100) / 100,
  };
  if (withRegion && srcWidth > 0 && srcHeight > 0) {
    locator.region = computeExpandedRegion(cropRect, srcWidth, srcHeight, baseWidth, baseHeight, regionPadPx);
  }
  return locator;
}

export function buildUiLocatorFromNode(node: UiSnapshotNode): LoginLocator {
  const locator: LoginLocator = { type: "ui" };
  if (node.resource_id) {
    locator.resource_id = node.resource_id;
  } else if (node.text) {
    locator.text = node.text;
  } else if (node.content_desc) {
    locator.content_desc = node.content_desc;
  } else if (node.class_name) {
    locator.class_name = node.class_name;
  }
  return locator;
}

/**
 * Mirrors ldplayer2_core/login_automation.py:match_ui_nodes so index selection
 * matches runtime behavior on the full snapshot.ui_nodes list.
 */
export function matchUiNodes(
  nodes: readonly UiSnapshotNode[],
  locator: LoginLocator,
): UiSnapshotNode[] {
  if (locator.type !== "ui") return [];
  const rid = locator.resource_id?.trim() || "";
  const exactText = locator.text;
  const textContains = locator.text_contains?.trim() || "";
  const contentDesc = locator.content_desc?.trim() || "";
  const className = locator.class_name?.trim() || "";
  if (!rid && exactText === undefined && !textContains && !contentDesc && !className) {
    return [];
  }
  return nodes.filter((node) => {
    if (rid) {
      const nRid = node.resource_id || "";
      if (nRid !== rid && !nRid.endsWith(`/${rid}`)) return false;
    }
    if (exactText !== undefined && (node.text || "") !== exactText) {
      return false;
    }
    if (
      textContains
      && !(node.text || "").includes(textContains)
      && !(node.content_desc || "").includes(textContains)
    ) {
      return false;
    }
    if (contentDesc && !(node.content_desc || "").includes(contentDesc)) {
      return false;
    }
    if (className) {
      const nCls = node.class_name || "";
      if (nCls !== className && !nCls.endsWith(`.${className}`)) return false;
    }
    return true;
  });
}

function sameUiNodeIdentity(a: UiSnapshotNode, b: UiSnapshotNode): boolean {
  if (a === b) return true;
  return (
    a.resource_id === b.resource_id
    && a.text === b.text
    && a.content_desc === b.content_desc
    && a.class_name === b.class_name
    && a.bounds[0] === b.bounds[0]
    && a.bounds[1] === b.bounds[1]
    && a.bounds[2] === b.bounds[2]
    && a.bounds[3] === b.bounds[3]
  );
}

export function buildUiLocatorFromNodeWithIndex(
  node: UiSnapshotNode,
  allNodes: readonly UiSnapshotNode[],
): {
  locator: LoginLocator;
  index: number;
  matchCount: number;
  matchPosition: number;
  exceedsIndexLimit: boolean;
} {
  const locator = buildUiLocatorFromNode(node);
  const matches = matchUiNodes(allNodes, locator);
  const refIdx = matches.indexOf(node);
  const matchIdx = refIdx >= 0
    ? refIdx
    : matches.findIndex((candidate) => sameUiNodeIdentity(candidate, node));
  const exceedsIndexLimit = matchIdx > 50;
  const resolvedIndex = matchIdx >= 0 ? Math.min(50, matchIdx) : 0;
  if (resolvedIndex > 0) {
    locator.index = resolvedIndex;
  }
  return {
    locator,
    index: resolvedIndex,
    matchCount: matches.length,
    matchPosition: matchIdx >= 0 ? matchIdx + 1 : 1,
    exceedsIndexLimit,
  };
}

export function mergeCapturedLocator(
  currentLocator: LoginLocator | undefined,
  nextLocator: LoginLocator,
): { locator: LoginLocator; typeChanged: boolean } {
  const hasCurrentConcrete = Boolean(currentLocator && currentLocator.type !== "none");
  const sameType = Boolean(currentLocator && currentLocator.type === nextLocator.type);
  const merged: LoginLocator = { ...nextLocator };

  if (sameType && currentLocator) {
    if (nextLocator.type === "image") {
      if (typeof currentLocator.threshold === "number" && Number.isFinite(currentLocator.threshold)) {
        merged.threshold = Math.min(0.99, Math.max(0.5, currentLocator.threshold));
      }
      const ox = clampOffsetValue(currentLocator.offset_x);
      const oy = clampOffsetValue(currentLocator.offset_y);
      if (ox !== undefined) merged.offset_x = ox;
      else delete merged.offset_x;
      if (oy !== undefined) merged.offset_y = oy;
      else delete merged.offset_y;
    } else if (nextLocator.type === "ui") {
      const ox = clampOffsetValue(currentLocator.offset_x);
      const oy = clampOffsetValue(currentLocator.offset_y);
      if (ox !== undefined) merged.offset_x = ox;
      else delete merged.offset_x;
      if (oy !== undefined) merged.offset_y = oy;
      else delete merged.offset_y;
    }
  }

  return {
    locator: merged,
    typeChanged: hasCurrentConcrete && !sameType,
  };
}

export function resolveAssetDefaultRegion(
  assetId: string,
  assets: readonly LoginTemplateAsset[],
  template?: Pick<LoginTemplate, "steps" | "manual_guards" | "relogin_detection" | "remote_challenges"> | null,
): [number, number, number, number] | undefined {
  const trimmed = assetId.trim();
  if (!trimmed) return undefined;
  const asset = assets.find((item) => item.asset_id === trimmed);
  const direct = cloneRegion(asset?.default_region);
  if (direct) return direct;
  if (!template) return undefined;

  for (const step of template.steps) {
    if (step.locator?.type === "image" && step.locator.asset_id === trimmed) {
      const region = cloneRegion(step.locator.region);
      if (region) return region;
    }
  }
  const detection = normalizeReloginDetection(template.relogin_detection);
  for (const list of [
    detection.logged_in_locators,
    detection.logged_out_locators,
    detection.pre_detect_taps ?? [],
  ]) {
    for (const loc of list) {
      if (loc.type === "image" && loc.asset_id === trimmed) {
        const region = cloneRegion(loc.region);
        if (region) return region;
      }
    }
  }
  for (const guard of template.manual_guards) {
    if (guard.locator?.type === "image" && guard.locator.asset_id === trimmed) {
      const region = cloneRegion(guard.locator.region);
      if (region) return region;
    }
  }
  for (const rule of template.remote_challenges ?? []) {
    for (const loc of [rule.locator, rule.input_locator, rule.submit_locator]) {
      if (loc?.type === "image" && loc.asset_id === trimmed) {
        const region = cloneRegion(loc.region);
        if (region) return region;
      }
    }
  }
  return undefined;
}

export function updateImageLocatorAsset(
  locator: LoginLocator,
  nextAssetId: string,
  inheritedRegion?: [number, number, number, number] | null,
): LoginLocator {
  if (locator.type !== "image") {
    return { ...locator, asset_id: nextAssetId };
  }
  if ((locator.asset_id ?? "") === nextAssetId) {
    return locator;
  }
  const {
    region: _droppedRegion,
    offset_x: _droppedOffsetX,
    offset_y: _droppedOffsetY,
    ...rest
  } = locator;
  const cloned = nextAssetId ? cloneRegion(inheritedRegion) : undefined;
  if (cloned) {
    return { ...rest, asset_id: nextAssetId, region: cloned };
  }
  return { ...rest, asset_id: nextAssetId };
}

export function applyRegionToLocator(
  locator: LoginLocator,
  region: [number, number, number, number] | null | undefined,
): LoginLocator {
  const cloned = cloneRegion(region);
  if (cloned) {
    return { ...locator, region: cloned };
  }
  if (!locator.region) return locator;
  const { region: _droppedRegion, ...rest } = locator;
  return rest;
}

export function resolveKeyeventToLiveKey(rawKey: string | undefined): LiveInputKey | null {
  const normalized = (rawKey ?? "back").trim().toLowerCase();
  if (normalized === "back" || normalized === "escape" || normalized === "4") return "back";
  if (normalized === "home" || normalized === "3") return "home";
  if (normalized === "app_switch" || normalized === "187") return "app_switch";
  if (normalized === "enter" || normalized === "66") return "enter";
  if (normalized === "del" || normalized === "67") return "del";
  if (normalized === "tab" || normalized === "61") return "tab";
  return null;
}

export function computeNormalizedTapFromBase(
  x: number | undefined,
  y: number | undefined,
  baseWidth: number,
  baseHeight: number,
): { x: number; y: number } | null {
  if (
    typeof x !== "number" || !Number.isFinite(x)
    || typeof y !== "number" || !Number.isFinite(y)
    || baseWidth <= 0 || baseHeight <= 0
  ) {
    return null;
  }
  return {
    x: Math.round(Math.max(0, Math.min(1, x / baseWidth)) * 10_000) / 10_000,
    y: Math.round(Math.max(0, Math.min(1, y / baseHeight)) * 10_000) / 10_000,
  };
}

export function computeNormalizedTapFromTestResult(
  result: Pick<LoginLocatorTestResponse, "matched" | "point" | "base_point" | "screen_width" | "screen_height">,
  baseWidth: number,
  baseHeight: number,
): { x: number; y: number } | null {
  if (!result.matched) return null;
  if (result.point && result.screen_width > 0 && result.screen_height > 0) {
    return {
      x: Math.round(Math.max(0, Math.min(1, result.point[0] / result.screen_width)) * 10_000) / 10_000,
      y: Math.round(Math.max(0, Math.min(1, result.point[1] / result.screen_height)) * 10_000) / 10_000,
    };
  }
  if (result.base_point && baseWidth > 0 && baseHeight > 0) {
    return computeNormalizedTapFromBase(result.base_point[0], result.base_point[1], baseWidth, baseHeight);
  }
  return null;
}

export function clampStepTimeoutSeconds(
  step: Pick<LoginStep, "timeout_seconds">,
  templateStepTimeoutSeconds: number,
): number {
  const raw = step.timeout_seconds ?? templateStepTimeoutSeconds;
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return 25;
  return Math.max(1, Math.min(180, raw));
}

export function clearImageLocatorRegion(locator: LoginLocator): LoginLocator {
  if (!locator.region) return locator;
  const { region: _droppedRegion, ...rest } = locator;
  return rest;
}

export function extractShortActivityName(topActivity: string): string {
  const trimmed = topActivity.trim();
  if (!trimmed) return "";
  if (trimmed.includes("/")) {
    return trimmed.split("/")[1] || trimmed;
  }
  return trimmed;
}

export function extractPackageNameFromActivity(topActivity: string): string | null {
  const trimmed = topActivity.trim();
  if (!trimmed) return null;
  const candidate = trimmed.includes("/") ? trimmed.split("/")[0].trim() : trimmed;
  return /^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$/.test(candidate) ? candidate : null;
}

export function buildActivityLocator(topActivity: string): LoginLocator {
  return {
    type: "activity",
    activity_contains: extractShortActivityName(topActivity),
  };
}

export function createRecorderStepId(prefix = "step"): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

export function buildRecorderStep(
  kind: RecorderQuickStepKind,
  locator?: LoginLocator,
  options?: {
    label?: string;
    durationSeconds?: number;
    key?: string;
    baseWidth?: number;
    baseHeight?: number;
  },
): LoginStep {
  const label = options?.label?.trim() || "";
  const centerX = Math.max(0, Math.round((options?.baseWidth ?? 1280) / 2));
  const centerY = Math.max(0, Math.round((options?.baseHeight ?? 720) / 2));
  if (kind === "wait") {
    const secs = options?.durationSeconds ?? 3;
    return {
      id: createRecorderStepId("wait"),
      name: label || `等待 ${secs} 秒`,
      action: "wait",
      enabled: true,
      on_timeout: "fail",
      duration_seconds: secs,
      after_delay_seconds: 0,
    };
  }
  if (kind === "keyevent") {
    const key = options?.key ?? "back";
    return {
      id: createRecorderStepId("key"),
      name: label || `按下${formatKeyeventLabel(key)}`,
      action: "keyevent",
      enabled: true,
      on_timeout: "skip",
      optional: true,
      key,
      after_delay_seconds: 0.5,
    };
  }
  if (kind === "pause_manual") {
    return {
      id: createRecorderStepId("pause"),
      name: label || "人工处理暂停",
      action: "pause_manual",
      enabled: true,
      on_timeout: "manual",
      manual_prompt: "请在实时直播窗完成人工验证后点击继续",
      after_delay_seconds: 1,
    };
  }
  if (kind === "input_username" || kind === "input_password" || kind === "input_literal") {
    const isUser = kind === "input_username";
    const isLiteral = kind === "input_literal";
    return {
      id: createRecorderStepId(isUser ? "user" : isLiteral ? "text" : "pass"),
      name: label || (isUser ? "输入账号" : isLiteral ? "输入固定文本" : "输入密码"),
      action: "input_text",
      enabled: true,
      on_timeout: "manual",
      input_source: isUser ? "username" : isLiteral ? "literal" : "password",
      ...(isLiteral ? { literal_value: "" } : {}),
      clear_first: true,
      hide_keyboard: kind === "input_password",
      after_delay_seconds: 0.5,
      locator: locator ?? { type: "none" },
    };
  }
  if (kind === "assert_success") {
    return {
      id: createRecorderStepId("ok"),
      name: label ? `校验「${label}」` : "校验登录成功",
      action: "assert_success",
      enabled: true,
      on_timeout: "fail",
      after_delay_seconds: 0,
      locator: locator ?? { type: "none" },
    };
  }
  if (kind === "wait_ui") {
    return {
      id: createRecorderStepId("waitui"),
      name: label ? `等待「${label}」` : "等待目标出现",
      action: "wait_ui",
      enabled: true,
      on_timeout: "manual",
      after_delay_seconds: 0.5,
      locator: locator ?? { type: "ui", text_contains: "" },
    };
  }
  return {
    id: createRecorderStepId("tap"),
    name: label ? `点击「${label}」` : "点击目标",
    action: "tap",
    enabled: true,
    optional: false,
    on_timeout: "manual",
    after_delay_seconds: 1,
    locator: locator ?? { type: "coords", x: centerX, y: centerY },
  };
}

export function moveArrayItem<T>(items: readonly T[], index: number, delta: -1 | 1): T[] {
  const target = index + delta;
  if (index < 0 || index >= items.length || target < 0 || target >= items.length) {
    return [...items];
  }
  const next = [...items];
  [next[index], next[target]] = [next[target], next[index]];
  return next;
}

export function reorderSteps<T>(steps: readonly T[], fromIndex: number, toIndex: number): T[] {
  if (
    fromIndex < 0
    || fromIndex >= steps.length
    || toIndex < 0
    || toIndex >= steps.length
    || fromIndex === toIndex
  ) {
    return [...steps];
  }
  const next = [...steps];
  const [moved] = next.splice(fromIndex, 1);
  next.splice(toIndex, 0, moved);
  return next;
}

export function computeReorderedIndex(
  fromIndex: number,
  targetIndex: number,
  position: "before" | "after",
): number {
  const rawInsert = position === "before" ? targetIndex : targetIndex + 1;
  return fromIndex < rawInsert ? rawInsert - 1 : rawInsert;
}

function formatOffsetSuffix(locator: LoginLocator): string {
  const ox = clampOffsetValue(locator.offset_x) ?? 0;
  const oy = clampOffsetValue(locator.offset_y) ?? 0;
  if (!ox && !oy) return "";
  const sx = ox > 0 ? `+${ox}` : String(ox);
  const sy = oy > 0 ? `+${oy}` : String(oy);
  return ` 偏移(${sx},${sy})`;
}

export function summarizeLocator(
  locator: LoginLocator | undefined,
  assets: readonly LoginTemplateAsset[],
): string {
  if (!locator || locator.type === "none") return "无需定位";
  if (locator.type === "coords") {
    return `坐标 (${locator.x ?? 0}, ${locator.y ?? 0})`;
  }
  if (locator.type === "image") {
    const asset = assets.find((item) => item.asset_id === locator.asset_id);
    const name = asset?.label || locator.asset_id || "未选参考图";
    const threshold = typeof locator.threshold === "number" ? locator.threshold.toFixed(2) : "0.82";
    const region = Array.isArray(locator.region) && locator.region.length === 4 ? " 限定区" : "";
    return `识图 ${name} ≥${threshold}${region}${formatOffsetSuffix(locator)}`;
  }
  if (locator.type === "activity") {
    return `Activity ${locator.activity_contains || "未填"}`;
  }
  const parts: string[] = [];
  if (locator.text) parts.push(`"${locator.text}"`);
  else if (locator.text_contains) parts.push(`含"${locator.text_contains}"`);
  else if (locator.content_desc) parts.push(`desc:"${locator.content_desc}"`);
  if (locator.resource_id) {
    const shortId = locator.resource_id.includes("/")
      ? locator.resource_id.split("/").pop() || locator.resource_id
      : locator.resource_id;
    parts.push(`#${shortId}`);
  }
  if (parts.length === 0 && locator.class_name) {
    parts.push(locator.class_name.split(".").pop() || locator.class_name);
  }
  const idxSuffix = typeof locator.index === "number" && locator.index > 0 ? ` [${locator.index}]` : "";
  return parts.length > 0
    ? `控件 ${parts.join(" ")}${idxSuffix}${formatOffsetSuffix(locator)}`
    : "控件未填条件";
}

export function summarizeStepLocator(
  step: LoginStep,
  assets: readonly LoginTemplateAsset[],
): string {
  if (step.action === "wait") return `${step.duration_seconds ?? 2}s`;
  if (step.action === "keyevent") return `按键 ${formatKeyeventLabel(step.key)}`;
  if (step.action === "pause_manual") return step.manual_prompt?.trim() || "等待人工处理";
  if (step.action === "input_text") {
    const src = step.input_source === "password"
      ? "节点密码"
      : step.input_source === "literal"
        ? "固定文本"
        : "节点账号";
    return `${src} · ${summarizeLocator(step.locator, assets)}`;
  }
  return summarizeLocator(step.locator, assets);
}

export function findAssetReferences(
  template: Pick<LoginTemplate, "steps" | "manual_guards" | "relogin_detection" | "remote_challenges"> | null | undefined,
  assetId: string,
): string[] {
  if (!template || !assetId) return [];
  const refs: string[] = [];
  template.steps.forEach((step, idx) => {
    if (step.locator?.type === "image" && step.locator.asset_id === assetId) {
      refs.push(`步骤 #${idx + 1}「${step.name || step.id}」`);
    }
  });
  template.manual_guards.forEach((guard, idx) => {
    if (guard.locator?.type === "image" && guard.locator.asset_id === assetId) {
      refs.push(`守卫 #${idx + 1}「${guard.name || guard.id}」`);
    }
  });
  (template.remote_challenges ?? []).forEach((rule, idx) => {
    const label = `远程验证码 #${idx + 1}「${rule.name || rule.id}」`;
    if (rule.locator?.type === "image" && rule.locator.asset_id === assetId) {
      refs.push(`${label}（触发图）`);
    }
    if (rule.input_locator?.type === "image" && rule.input_locator.asset_id === assetId) {
      refs.push(`${label}（输入框）`);
    }
    if (rule.submit_locator?.type === "image" && rule.submit_locator.asset_id === assetId) {
      refs.push(`${label}（提交按钮）`);
    }
  });
  const detection = normalizeReloginDetection(template.relogin_detection);
  (detection.pre_detect_taps ?? []).forEach((loc, idx) => {
    if (loc.type === "image" && loc.asset_id === assetId) refs.push(`前置点击 #${idx + 1}`);
  });
  detection.logged_in_locators.forEach((loc, idx) => {
    if (loc.type === "image" && loc.asset_id === assetId) refs.push(`已登录特征 #${idx + 1}`);
  });
  detection.logged_out_locators.forEach((loc, idx) => {
    if (loc.type === "image" && loc.asset_id === assetId) refs.push(`掉登录特征 #${idx + 1}`);
  });
  return refs;
}

export function scaleLocatorForResolution(
  locator: LoginLocator,
  fromWidth: number,
  fromHeight: number,
  toWidth: number,
  toHeight: number,
): LoginLocator {
  if (fromWidth <= 0 || fromHeight <= 0 || toWidth <= 0 || toHeight <= 0) {
    return locator;
  }
  const rx = toWidth / fromWidth;
  const ry = toHeight / fromHeight;
  const clampCoord = (v: number, min = 0, max = 8192) => Math.max(min, Math.min(max, Math.round(v)));
  if (locator.type === "coords") {
    return {
      ...locator,
      x: clampCoord((locator.x ?? 0) * rx),
      y: clampCoord((locator.y ?? 0) * ry),
    };
  }
  if (locator.type === "image") {
    const next: LoginLocator = { ...locator };
    if (Array.isArray(locator.region) && locator.region.length === 4) {
      const x1 = clampCoord(locator.region[0] * rx, 0, 8191);
      const y1 = clampCoord(locator.region[1] * ry, 0, 8191);
      const x2 = clampCoord(locator.region[2] * rx, x1 + 1, 8192);
      const y2 = clampCoord(locator.region[3] * ry, y1 + 1, 8192);
      next.region = [x1, y1, x2, y2];
    }
    const ox = clampOffsetValue(locator.offset_x !== undefined ? locator.offset_x * rx : undefined);
    const oy = clampOffsetValue(locator.offset_y !== undefined ? locator.offset_y * ry : undefined);
    if (ox !== undefined) next.offset_x = ox;
    else delete next.offset_x;
    if (oy !== undefined) next.offset_y = oy;
    else delete next.offset_y;
    return next;
  }
  if (locator.type === "ui") {
    const next: LoginLocator = { ...locator };
    const ox = clampOffsetValue(locator.offset_x !== undefined ? locator.offset_x * rx : undefined);
    const oy = clampOffsetValue(locator.offset_y !== undefined ? locator.offset_y * ry : undefined);
    if (ox !== undefined) next.offset_x = ox;
    else delete next.offset_x;
    if (oy !== undefined) next.offset_y = oy;
    else delete next.offset_y;
    return next;
  }
  return locator;
}

export function scaleTemplateLocatorsForResolution(
  template: LoginTemplate,
  fromWidth: number,
  fromHeight: number,
  toWidth: number,
  toHeight: number,
): LoginTemplate {
  const scale = (loc: LoginLocator) => scaleLocatorForResolution(loc, fromWidth, fromHeight, toWidth, toHeight);
  const detection = normalizeReloginDetection(template.relogin_detection);
  return {
    ...template,
    base_width: toWidth,
    base_height: toHeight,
    steps: template.steps.map((step) => (step.locator ? { ...step, locator: scale(step.locator) } : step)),
    manual_guards: template.manual_guards.map((guard) => ({ ...guard, locator: scale(guard.locator) })),
    relogin_detection: {
      ...detection,
      pre_detect_taps: (detection.pre_detect_taps ?? []).map(scale),
      logged_in_locators: detection.logged_in_locators.map(scale),
      logged_out_locators: detection.logged_out_locators.map(scale),
    },
  };
}

export function canTestLocator(locator: LoginLocator | undefined): boolean {
  if (!locator || locator.type === "none") return false;
  if (locator.type === "image") return Boolean(locator.asset_id?.trim());
  if (locator.type === "activity") return Boolean(locator.activity_contains?.trim());
  if (locator.type === "ui") {
    return Boolean(
      locator.resource_id?.trim()
      || locator.text?.trim()
      || locator.text_contains?.trim()
      || locator.content_desc?.trim()
      || locator.class_name?.trim(),
    );
  }
  return locator.type === "coords" && Number.isFinite(locator.x) && Number.isFinite(locator.y);
}

export function formatLocatorTestResult(result: LoginLocatorTestResponse): string {
  const parts: string[] = [result.matched ? "命中" : "未命中"];
  if (typeof result.score === "number" && Number.isFinite(result.score)) {
    parts.push(`相似度 ${result.score.toFixed(2)}`);
  }
  if (result.point) {
    parts.push(`落点 (${result.point[0]}, ${result.point[1]})`);
  } else if (!result.matched) {
    parts.push(result.message || "当前画面未匹配到目标");
  } else if (result.locator_type === "activity" && result.activity) {
    parts.push(extractShortActivityName(result.activity));
  }
  parts.push(`${Math.round(result.duration_ms)}ms`);
  return parts.join(" · ");
}

export function getRecorderTestOverlay(result: LoginLocatorTestResponse): {
  pointPct: { left: number; top: number } | null;
  boundsPct: { left: number; top: number; width: number; height: number } | null;
} {
  const w = result.screen_width;
  const h = result.screen_height;
  if (w <= 0 || h <= 0) {
    return { pointPct: null, boundsPct: null };
  }
  const pointPct = result.point
    ? {
      left: Math.max(0, Math.min(100, (result.point[0] / w) * 100)),
      top: Math.max(0, Math.min(100, (result.point[1] / h) * 100)),
    }
    : null;
  const bounds = result.matched_node?.bounds;
  const boundsPct = bounds
    ? {
      left: Math.max(0, Math.min(100, (bounds[0] / w) * 100)),
      top: Math.max(0, Math.min(100, (bounds[1] / h) * 100)),
      width: Math.max(0, Math.min(100, ((bounds[2] - bounds[0]) / w) * 100)),
      height: Math.max(0, Math.min(100, ((bounds[3] - bounds[1]) / h) * 100)),
    }
    : null;
  return { pointPct, boundsPct };
}

export function formatLocatorTestError(error: unknown): string {
  if (error instanceof HttpStatusError) {
    const detail = extractDetailString(error);
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 404) return detail || "找不到目标 Core、模板或参考图素材。";
    if (error.status === 409) return detail || "当前节点或 Core 版本暂不支持定位器实测。";
    if (error.status === 422) return detail || "定位器参数无效，请检查后重试。";
    if (error.status === 503) return detail || "Core 离线或实测超时，请稍后重试。";
    return detail ? `定位器实测失败（HTTP ${error.status}）：${detail}` : `定位器实测失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "定位器实测失败，请检查网络连接。";
}

export function createNewRecorderDraft(count: number): LoginTemplate {
  return {
    schema_version: 1,
    id: "",
    name: `新登号模板 ${count + 1}`,
    description: "",
    game_packages: [],
    base_width: 1280,
    base_height: 720,
    launch_game: true,
    force_stop_before_launch: true,
    step_timeout_seconds: 25,
    manual_timeout_seconds: 900,
    settle_seconds: 5,
    steps: [],
    manual_guards: [],
    relogin_detection: {
      enabled: false,
      detect_timeout_seconds: 30,
      poll_interval_seconds: 1.5,
      pre_tap_cooldown_seconds: 2.5,
      pre_tap_max_triggers: 6,
      on_detect_timeout: "fallback_start",
      logged_in_locators: [],
      logged_out_locators: [],
    },
    assets: [],
  };
}
