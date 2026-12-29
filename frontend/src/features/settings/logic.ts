import type {
  AffinityMode,
  AppSettingsConfig,
  BootFlowConfig,
  BootFlowGameWaitMode,
  BootFlowMode,
  BootFlowProxyConnectMode,
  BootFlowScriptTriggerMode,
  BootFlowTapStep,
  CoreConfig,
  CoreOpsConfig,
  DiskCompactScheduleConfig,
  DownsampleFormat,
  LaunchMode,
  NodeConfig,
  PendingRuntimeSwitchInstance,
  PendingRuntimeSwitchItem,
  PerformanceModeConfig,
  ProxyAnomalyCondition,
  ProxyReferences,
  ProxySettingsConfig,
  RuntimeDetectionMode,
  SchedulePlanConfig,
  SchedulerConfig,
  SchedulerModeConfig,
  SettingsConfigResponse,
} from "../../types";
import type { OpsHealthResponse } from "../ops/types";
import { isDateInputValue } from "../shared/date";
import type { SettingsTab } from "./constants";
import { keepDraftRowKey } from "./draftRowKey";
import { clearProxyCredentialDraftFields, normalizeProxySettings, validateProxySettings } from "./proxyLogic";

export type SettingsValidationError = {
  tab: SettingsTab;
  message: string;
};

export const RUNTIME_DEFAULTS = {
  max_auto_reboots_per_run: 2,
  host_memory_guard_min_avail_mib: 3584,
  host_memory_guard_resume_hysteresis_mib: 1024,
  host_memory_guard_per_vm_reserve_mib: 1331,
} as const;

export type RuntimeFieldMeta = {
  key: keyof AppSettingsConfig["runtime"];
  label: string;
  min: number;
  max?: number;
  optional?: boolean;
};

export const RUNTIME_FIELDS: RuntimeFieldMeta[] = [
  { key: "max_running_nodes", label: "日常挂机上限", min: 1 },
  { key: "max_total_running_nodes", label: "全部节点总上限（含维护）", min: 1, optional: true },
  { key: "screenshot_interval_seconds", label: "截图间隔（秒）", min: 1 },
  { key: "loop_interval_seconds", label: "主循环间隔（秒）", min: 1 },
  { key: "idle_reset_sleep_seconds", label: "空闲重置等待（秒）", min: 0 },
  { key: "adb_restart_sleep_seconds", label: "ADB 重启等待（秒）", min: 0 },
  { key: "patch_death_extra_minutes", label: "补丁额外超时（分钟）", min: 0 },
  { key: "cooldown_minutes", label: "成功冷却（分钟）", min: 0 },
  { key: "max_auto_reboots_per_run", label: "单轮自动重启上限（次）", min: 1, max: 10, optional: true },
  { key: "host_memory_guard_min_avail_mib", label: "内存护栏触发阈值（MiB，0=关闭）", min: 0, optional: true },
  { key: "host_memory_guard_resume_hysteresis_mib", label: "内存护栏恢复迟滞（MiB）", min: 0, optional: true },
  { key: "host_memory_guard_per_vm_reserve_mib", label: "单台启动预留预算（MiB）", min: 0, optional: true },
  { key: "random_sleep_base_seconds", label: "随机等待基础（秒）", min: 0 },
  { key: "random_sleep_extra_seconds", label: "随机等待浮动（秒）", min: 0 },
  { key: "min_screenshot_bytes", label: "最小截图大小（字节）", min: 0 },
];

export function normalizeRuntimeSettings(
  raw?: Partial<AppSettingsConfig["runtime"]> | null,
): AppSettingsConfig["runtime"] {
  const src: Record<string, unknown> = isPlainRecord(raw) ? raw : {};
  return {
    ...(src as AppSettingsConfig["runtime"]),
    max_total_running_nodes: finiteNumberOr(
      src.max_total_running_nodes,
      finiteNumberOr(src.max_running_nodes, 1),
    ),
    max_auto_reboots_per_run: finiteNumberOr(
      src.max_auto_reboots_per_run,
      RUNTIME_DEFAULTS.max_auto_reboots_per_run,
    ),
    host_memory_guard_min_avail_mib: finiteNumberOr(
      src.host_memory_guard_min_avail_mib,
      RUNTIME_DEFAULTS.host_memory_guard_min_avail_mib,
    ),
    host_memory_guard_resume_hysteresis_mib: finiteNumberOr(
      src.host_memory_guard_resume_hysteresis_mib,
      RUNTIME_DEFAULTS.host_memory_guard_resume_hysteresis_mib,
    ),
    host_memory_guard_per_vm_reserve_mib: finiteNumberOr(
      src.host_memory_guard_per_vm_reserve_mib,
      RUNTIME_DEFAULTS.host_memory_guard_per_vm_reserve_mib,
    ),
  };
}

export const DETECTION_ACTIONS = ["quit_success", "reboot", "click", "warn", "ignore"];

export const CPU_AFFINITY_HIGH_FPS_WARNING =
  "高帧率下绑单核会导致渲染与 vCPU 抢核漏槽，默认推荐关闭，仅 12–24 FPS 纯挂机经实测有效再开。";

export const DOWNSAMPLE_FORMAT_OPTIONS: ReadonlyArray<{
  value: DownsampleFormat;
  label: string;
}> = [
  { value: "32f", label: "32f（浮点高精度）" },
  { value: "16f", label: "16f（默认平衡）" },
  { value: "r11g11b10f", label: "r11g11b10f（低带宽）" },
  { value: "8", label: "8（8 位兼容）" },
  { value: "singlepass", label: "singlepass（单遍）" },
];

const VALID_DOWNSAMPLE_FORMATS = new Set<string>(DOWNSAMPLE_FORMAT_OPTIONS.map((item) => item.value));

export const AFFINITY_MODE_OPTIONS: ReadonlyArray<{
  value: AffinityMode;
  label: string;
}> = [
  { value: "none", label: "不绑核（推荐，仅 EcoQoS + UI 修剪）" },
  { value: "ccd", label: "按 CCD 分组（多 CCD 锐龙）" },
  { value: "pcore", label: "仅 P 核（Intel 大小核）" },
];

const VALID_AFFINITY_MODES = new Set<string>(AFFINITY_MODE_OPTIONS.map((item) => item.value));

export type HiddenFpsPresetId = "off" | "afk_recommended" | "fixed_12" | "custom";

export const HIDDEN_FPS_PRESET_OPTIONS: ReadonlyArray<{
  value: HiddenFpsPresetId;
  label: string;
  activeFps: number | null;
  idleFps: number | null;
  idleDelayMs: number | null;
}> = [
  { value: "off", label: "关闭（0 帧限制）", activeFps: 0, idleFps: 0, idleDelayMs: 3000 },
  { value: "afk_recommended", label: "挂机推荐（活跃 12 / 静置 6 帧 · 3s）", activeFps: 12, idleFps: 6, idleDelayMs: 3000 },
  { value: "fixed_12", label: "固定 12 帧", activeFps: 12, idleFps: 12, idleDelayMs: 3000 },
  { value: "custom", label: "自定义", activeFps: null, idleFps: null, idleDelayMs: null },
];

export const HIDDEN_FPS_REQUIRES_HIDE_WARNING =
  "隐藏态动态降帧仅在「隐身窗口（--hide）」或「纯无头（headless）」启动形态下生效。";

export const HEADLESS_SHARED_SYSTEM_VMDK_HINT =
  "仅纯无头模式生效；修改后不影响运行中实例，将在下次启动/重启生效。";

export const HEADLESS_SHARED_SYSTEM_VMDK_REQUIRES_HEADLESS_WARNING =
  "当前启动形态非纯无头，共享只读系统盘配置已保存但不会生效；切为「纯无头」后生效。";

export const LAUNCH_MODE_OPTIONS: ReadonlyArray<{
  value: LaunchMode;
  label: string;
  badge?: string;
  description: string;
}> = [
  {
    value: "standard",
    label: "标准窗口",
    description: "常规雷电桌面窗口，兼容 .record",
  },
  {
    value: "hidden",
    label: "隐身窗口",
    badge: "推荐",
    description: "启动时传 --hide 隐藏主窗口并跳过排列，原生兼容 .record",
  },
  {
    value: "headless",
    label: "纯无头",
    description: "零 dnplayer.exe 外壳、不改原盘，需 Vulkan + 2026.12.5+，不执行 .record",
  },
];

const VALID_LAUNCH_MODES = new Set<string>(LAUNCH_MODE_OPTIONS.map((item) => item.value));

export const BOOT_FLOW_MODE_OPTIONS: ReadonlyArray<{
  value: BootFlowMode;
  label: string;
  description: string;
}> = [
  {
    value: "record",
    label: "默认（雷电 .record 回放）",
    description: "沿用雷电内建 playOnBoot .record 回放",
  },
  {
    value: "managed",
    label: "自研托管启动流程",
    description: "按代理 → 执行器 → 游戏就绪 → 脚本触发顺序托管",
  },
];

const VALID_BOOT_FLOW_MODES = new Set<string>(BOOT_FLOW_MODE_OPTIONS.map((item) => item.value));

export const RUNTIME_DETECTION_MODE_OPTIONS: ReadonlyArray<{
  value: RuntimeDetectionMode;
  label: string;
  description: string;
}> = [
  {
    value: "screenshot_only",
    label: "纯识图巡检",
    description: "仅按定时截图规则判断完成与卡死",
  },
  {
    value: "script_assisted",
    label: "脚本主动协同",
    description: "监听脚本完事与卡死信号，加速复核与自愈，定时巡检兜底",
  },
];

const VALID_RUNTIME_DETECTION_MODES = new Set<string>(
  RUNTIME_DETECTION_MODE_OPTIONS.map((item) => item.value),
);

export const RUNTIME_DETECTION_MODE_LABELS: Record<RuntimeDetectionMode, string> = {
  screenshot_only: "纯识图巡检",
  script_assisted: "脚本主动协同",
};

export const BOOT_FLOW_PROXY_CONNECT_OPTIONS: ReadonlyArray<{
  value: BootFlowProxyConnectMode;
  label: string;
}> = [
  { value: "quick_toggle", label: "零 UI 自动连接（QuickToggle）" },
  { value: "tap", label: "点击坐标兜底" },
];

const VALID_BOOT_FLOW_PROXY_CONNECT_MODES = new Set<string>(
  BOOT_FLOW_PROXY_CONNECT_OPTIONS.map((item) => item.value),
);

export const BOOT_FLOW_GAME_WAIT_OPTIONS: ReadonlyArray<{
  value: BootFlowGameWaitMode;
  label: string;
}> = [
  { value: "delay", label: "定时等待" },
  { value: "screen_match", label: "识别指定界面" },
];

const VALID_BOOT_FLOW_GAME_WAIT_MODES = new Set<string>(
  BOOT_FLOW_GAME_WAIT_OPTIONS.map((item) => item.value),
);

export const BOOT_FLOW_SCRIPT_TRIGGER_OPTIONS: ReadonlyArray<{
  value: BootFlowScriptTriggerMode;
  label: string;
}> = [
  { value: "executor_intent", label: "执行器本地直启（推荐）" },
  { value: "tap_sequence", label: "坐标点击序列兜底" },
];

const VALID_BOOT_FLOW_SCRIPT_TRIGGER_MODES = new Set<string>(
  BOOT_FLOW_SCRIPT_TRIGGER_OPTIONS.map((item) => item.value),
);

export const BOOT_FLOW_MAX_TAP_STEPS = 8;
export const BOOT_FLOW_MAX_READY_HASHES = 16;
export const BOOT_FLOW_MAX_GAME_PACKAGES = 16;

const ANDROID_PACKAGE_PATTERN = /^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$/;
const ANDROID_PACKAGE_WILDCARD_PATTERN = /^[A-Za-z0-9_.*]+$/;
const GAME_PACKAGE_SPLIT_PATTERN = /[,，\r\n]+/;
const ANDROID_ACTIVITY_PATTERN = /^[A-Za-z0-9_./$]{1,192}$/;

function isValidGamePackageToken(token: string): boolean {
  if (!token || token.length > 128) return false;
  if (token.includes("*")) {
    if (
      !ANDROID_PACKAGE_WILDCARD_PATTERN.test(token)
      || token.includes("..")
      || token.includes("**")
      || token.startsWith(".")
      || token.endsWith(".")
    ) {
      return false;
    }
    const alnumCount = (token.match(/[A-Za-z0-9]/g) ?? []).length;
    return alnumCount >= 3;
  }
  return ANDROID_PACKAGE_PATTERN.test(token);
}

export function parseGamePackagePatterns(raw: string): {
  patterns: string[];
  invalid: string[];
  tooMany: boolean;
} {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { patterns: [], invalid: [], tooMany: false };
  }
  const patterns: string[] = [];
  const seen = new Set<string>();
  const invalid: string[] = [];
  for (const part of trimmed.split(GAME_PACKAGE_SPLIT_PATTERN)) {
    const token = part.trim();
    if (!token) continue;
    if (!isValidGamePackageToken(token)) {
      invalid.push(token);
      continue;
    }
    if (!seen.has(token)) {
      seen.add(token);
      patterns.push(token);
    }
  }
  if (patterns.length === 0 && invalid.length === 0) {
    invalid.push(trimmed);
  }
  return {
    patterns,
    invalid,
    tooMany: patterns.length > BOOT_FLOW_MAX_GAME_PACKAGES,
  };
}

export type BootFlowWarningCode =
  | "headless_requires_perf_and_toolkit"
  | "headless_record_ignored"
  | "window_mode_with_managed_flow";

export type BootFlowWarning = {
  code: BootFlowWarningCode;
  message: string;
};

export const BOOT_FLOW_WARNING_MESSAGES: Record<BootFlowWarningCode, string> = {
  headless_requires_perf_and_toolkit:
    "纯无头模式需同时启用下方 Vulkan 性能模式并配置 2026.12.5+ 工具包",
  headless_record_ignored:
    "纯无头模式不会执行雷电 .record，建议下方开机启动流程切换为自研托管启动流程",
  window_mode_with_managed_flow:
    "当前为窗口模式，若雷电内仍开启 playOnBoot .record 会与自研流程重复触发，请关闭开机录制或切为纯无头",
};

export const AFFINITY_MODE_LIVE_SAVE_HINT =
  "仅修改调优开关或亲和模式可免停机保存，对后续新启实例生效。";

export const VM_CONFIG_GUARD_STRICT_HINT =
  "严格模式下未纳管节点将被阻止启动，请先在「运维 → 模拟器优化」中纳入监管。";

export function defaultPerformanceModeConfig(): PerformanceModeConfig {
  return {
    enabled: false,
    etc_to_bc: false,
    downsample_format: "16f",
    skip_minimized_present: false,
    tune_running: false,
    allow_third_party_layers: false,
    affinity_mode: "none",
    hidden_active_fps: 0,
    hidden_idle_fps: 0,
    hidden_idle_delay_ms: 3000,
  };
}

export function resolveHiddenFpsPreset(
  perf: Pick<PerformanceModeConfig, "hidden_active_fps" | "hidden_idle_fps" | "hidden_idle_delay_ms">,
): HiddenFpsPresetId {
  for (const option of HIDDEN_FPS_PRESET_OPTIONS) {
    if (
      option.activeFps !== null
      && option.idleFps !== null
      && option.idleDelayMs !== null
      && perf.hidden_active_fps === option.activeFps
      && perf.hidden_idle_fps === option.idleFps
      && perf.hidden_idle_delay_ms === option.idleDelayMs
    ) {
      return option.value;
    }
  }
  return "custom";
}

export function applyHiddenFpsPreset(
  preset: HiddenFpsPresetId,
): Pick<PerformanceModeConfig, "hidden_active_fps" | "hidden_idle_fps" | "hidden_idle_delay_ms"> | null {
  const matched = HIDDEN_FPS_PRESET_OPTIONS.find((item) => item.value === preset);
  if (!matched || matched.activeFps === null || matched.idleFps === null || matched.idleDelayMs === null) {
    return null;
  }
  return {
    hidden_active_fps: matched.activeFps,
    hidden_idle_fps: matched.idleFps,
    hidden_idle_delay_ms: matched.idleDelayMs,
  };
}

export function validateHiddenFpsConfig(
  perf: Pick<PerformanceModeConfig, "hidden_active_fps" | "hidden_idle_fps" | "hidden_idle_delay_ms">,
): string[] {
  const errors: string[] = [];
  if (!Number.isInteger(perf.hidden_active_fps) || perf.hidden_active_fps < 0 || perf.hidden_active_fps > 60) {
    errors.push("隐藏态活跃帧率必须是 0 到 60 的整数");
  }
  if (!Number.isInteger(perf.hidden_idle_fps) || perf.hidden_idle_fps < 0 || perf.hidden_idle_fps > 60) {
    errors.push("隐藏态静置帧率必须是 0 到 60 的整数");
  }
  if (!Number.isInteger(perf.hidden_idle_delay_ms) || perf.hidden_idle_delay_ms < 0 || perf.hidden_idle_delay_ms > 60000) {
    errors.push("隐藏态静置延时必须是 0 到 60000 毫秒的整数");
  }
  if (
    Number.isInteger(perf.hidden_active_fps)
    && Number.isInteger(perf.hidden_idle_fps)
    && perf.hidden_active_fps > 0
    && perf.hidden_idle_fps > 0
    && perf.hidden_idle_fps > perf.hidden_active_fps
  ) {
    errors.push(`隐藏态静置帧率（${perf.hidden_idle_fps}）不能大于活跃帧率（${perf.hidden_active_fps}）`);
  }
  return errors;
}

export function shouldShowHiddenFpsRequiresHideWarning(
  core: Pick<CoreConfig, "ops">,
): boolean {
  const perf = core.ops?.performance_mode;
  if (!perf) return false;
  if (perf.hidden_active_fps <= 0 && perf.hidden_idle_fps <= 0) return false;
  const launchMode: LaunchMode = core.ops?.launch_mode && VALID_LAUNCH_MODES.has(core.ops.launch_mode)
    ? core.ops.launch_mode
    : (core.ops?.hide_window_enabled === true ? "hidden" : "standard");
  return launchMode === "standard";
}

export function shouldShowSharedSystemVmdkRequiresHeadlessWarning(
  core: Pick<CoreConfig, "ops">,
): boolean {
  const ops = core.ops;
  if (!ops || ops.headless_shared_system_vmdk_enabled !== true) return false;
  const launchMode: LaunchMode = ops.launch_mode && VALID_LAUNCH_MODES.has(ops.launch_mode)
    ? ops.launch_mode
    : (ops.hide_window_enabled === true ? "hidden" : "standard");
  return launchMode !== "headless";
}

export function defaultBootFlowConfig(): BootFlowConfig {
  return {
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
  };
}

function finiteNumberOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

export function normalizeBootFlowConfig(raw?: Partial<BootFlowConfig> | null): BootFlowConfig {
  const defaults = defaultBootFlowConfig();
  const src: Record<string, unknown> = isPlainRecord(raw) ? raw : {};
  const mode: BootFlowMode = typeof src.mode === "string" && VALID_BOOT_FLOW_MODES.has(src.mode)
    ? src.mode as BootFlowMode
    : defaults.mode;
  const proxyConnectMode: BootFlowProxyConnectMode =
    typeof src.proxy_connect_mode === "string" && VALID_BOOT_FLOW_PROXY_CONNECT_MODES.has(src.proxy_connect_mode)
      ? src.proxy_connect_mode as BootFlowProxyConnectMode
      : defaults.proxy_connect_mode;
  const gameWaitMode: BootFlowGameWaitMode =
    typeof src.game_wait_mode === "string" && VALID_BOOT_FLOW_GAME_WAIT_MODES.has(src.game_wait_mode)
      ? src.game_wait_mode as BootFlowGameWaitMode
      : defaults.game_wait_mode;
  const scriptTriggerMode: BootFlowScriptTriggerMode =
    typeof src.script_trigger_mode === "string" && VALID_BOOT_FLOW_SCRIPT_TRIGGER_MODES.has(src.script_trigger_mode)
      ? src.script_trigger_mode as BootFlowScriptTriggerMode
      : defaults.script_trigger_mode;

  const readyHashes: string[] = [];
  if (Array.isArray(src.game_ready_hashes)) {
    const seen = new Set<string>();
    for (const item of src.game_ready_hashes) {
      if (typeof item !== "string") continue;
      const trimmed = item.trim();
      if (!trimmed || seen.has(trimmed)) continue;
      seen.add(trimmed);
      readyHashes.push(trimmed);
    }
  }

  const tapSteps: BootFlowTapStep[] = [];
  if (Array.isArray(src.script_tap_steps)) {
    for (const item of src.script_tap_steps) {
      if (!isPlainRecord(item)) continue;
      tapSteps.push({
        x: finiteNumberOr(item.x, 0),
        y: finiteNumberOr(item.y, 0),
        delay_ms: finiteNumberOr(item.delay_ms, 1000),
      });
    }
  }

  return {
    mode,
    proxy_enabled: typeof src.proxy_enabled === "boolean" ? src.proxy_enabled : defaults.proxy_enabled,
    proxy_package: typeof src.proxy_package === "string" ? src.proxy_package.trim() : defaults.proxy_package,
    proxy_connect_mode: proxyConnectMode,
    proxy_tap_x: finiteNumberOr(src.proxy_tap_x, defaults.proxy_tap_x),
    proxy_tap_y: finiteNumberOr(src.proxy_tap_y, defaults.proxy_tap_y),
    proxy_verify_vpn: typeof src.proxy_verify_vpn === "boolean" ? src.proxy_verify_vpn : defaults.proxy_verify_vpn,
    proxy_timeout_seconds: finiteNumberOr(src.proxy_timeout_seconds, defaults.proxy_timeout_seconds),
    executor_enabled: typeof src.executor_enabled === "boolean" ? src.executor_enabled : defaults.executor_enabled,
    executor_package: typeof src.executor_package === "string" ? src.executor_package.trim() : defaults.executor_package,
    executor_ready_delay_seconds: finiteNumberOr(
      src.executor_ready_delay_seconds,
      defaults.executor_ready_delay_seconds,
    ),
    game_package: typeof src.game_package === "string"
      ? (() => {
        const parsed = parseGamePackagePatterns(src.game_package);
        return parsed.invalid.length === 0 && !parsed.tooMany
          ? parsed.patterns.join(", ")
          : src.game_package.trim();
      })()
      : defaults.game_package,
    game_activity: typeof src.game_activity === "string" ? src.game_activity.trim() : defaults.game_activity,
    game_wait_mode: gameWaitMode,
    game_wait_seconds: finiteNumberOr(src.game_wait_seconds, defaults.game_wait_seconds),
    game_ready_region: typeof src.game_ready_region === "string" ? src.game_ready_region.trim() : defaults.game_ready_region,
    game_ready_hashes: readyHashes,
    game_ready_max_distance: finiteNumberOr(src.game_ready_max_distance, defaults.game_ready_max_distance),
    game_ready_timeout_seconds: finiteNumberOr(src.game_ready_timeout_seconds, defaults.game_ready_timeout_seconds),
    game_ready_fallback_start: typeof src.game_ready_fallback_start === "boolean"
      ? src.game_ready_fallback_start
      : defaults.game_ready_fallback_start,
    script_trigger_mode: scriptTriggerMode,
    script_auto_confirm_ui: typeof src.script_auto_confirm_ui === "boolean"
      ? src.script_auto_confirm_ui
      : defaults.script_auto_confirm_ui,
    script_tap_steps: tapSteps,
    guest_memory_trim_enabled: typeof src.guest_memory_trim_enabled === "boolean"
      ? src.guest_memory_trim_enabled
      : defaults.guest_memory_trim_enabled,
  };
}

export function validateBootFlowConfig(
  bootFlow: BootFlowConfig,
  context?: {
    regions?: ReadonlySet<string> | Record<string, unknown>;
    hashList?: ReadonlySet<string> | Record<string, unknown>;
  },
): string[] {
  const errors: string[] = [];
  if (!VALID_BOOT_FLOW_MODES.has(bootFlow.mode)) {
    errors.push(`开机启动流程模式不合法：${String(bootFlow.mode)}`);
  }
  if (!VALID_BOOT_FLOW_PROXY_CONNECT_MODES.has(bootFlow.proxy_connect_mode)) {
    errors.push(`代理连接方式不合法：${String(bootFlow.proxy_connect_mode)}`);
  }
  if (!VALID_BOOT_FLOW_GAME_WAIT_MODES.has(bootFlow.game_wait_mode)) {
    errors.push(`游戏就绪判定方式不合法：${String(bootFlow.game_wait_mode)}`);
  }
  if (!VALID_BOOT_FLOW_SCRIPT_TRIGGER_MODES.has(bootFlow.script_trigger_mode)) {
    errors.push(`脚本触发方式不合法：${String(bootFlow.script_trigger_mode)}`);
  }

  if (!Number.isInteger(bootFlow.proxy_tap_x) || bootFlow.proxy_tap_x < 0 || bootFlow.proxy_tap_x > 4096) {
    errors.push("代理点击 X 坐标必须是 0 到 4096 的整数");
  }
  if (!Number.isInteger(bootFlow.proxy_tap_y) || bootFlow.proxy_tap_y < 0 || bootFlow.proxy_tap_y > 4096) {
    errors.push("代理点击 Y 坐标必须是 0 到 4096 的整数");
  }
  if (
    !Number.isInteger(bootFlow.proxy_timeout_seconds)
    || bootFlow.proxy_timeout_seconds < 3
    || bootFlow.proxy_timeout_seconds > 120
  ) {
    errors.push("代理连接超时必须是 3 到 120 秒的整数");
  }
  if (
    !Number.isInteger(bootFlow.executor_ready_delay_seconds)
    || bootFlow.executor_ready_delay_seconds < 0
    || bootFlow.executor_ready_delay_seconds > 60
  ) {
    errors.push("执行器预热等待必须是 0 到 60 秒的整数");
  }
  if (
    !Number.isInteger(bootFlow.game_wait_seconds)
    || bootFlow.game_wait_seconds < 0
    || bootFlow.game_wait_seconds > 180
  ) {
    errors.push("游戏定时等待必须是 0 到 180 秒的整数");
  }
  if (
    !Number.isInteger(bootFlow.game_ready_max_distance)
    || bootFlow.game_ready_max_distance < 0
    || bootFlow.game_ready_max_distance > 64
  ) {
    errors.push("游戏就绪汉明距离阈值必须是 0 到 64 的整数");
  }
  if (
    !Number.isInteger(bootFlow.game_ready_timeout_seconds)
    || bootFlow.game_ready_timeout_seconds < 5
    || bootFlow.game_ready_timeout_seconds > 300
  ) {
    errors.push("游戏就绪识别超时必须是 5 到 300 秒的整数");
  }

  if (!Array.isArray(bootFlow.script_tap_steps)) {
    errors.push("脚本坐标点击序列必须是数组");
  } else {
    if (bootFlow.script_tap_steps.length > BOOT_FLOW_MAX_TAP_STEPS) {
      errors.push(`脚本坐标点击序列最多 ${BOOT_FLOW_MAX_TAP_STEPS} 步`);
    }
    bootFlow.script_tap_steps.forEach((step, idx) => {
      if (!step || typeof step !== "object") {
        errors.push(`脚本点击第 ${idx + 1} 步格式不合法`);
        return;
      }
      if (!Number.isInteger(step.x) || step.x < 0 || step.x > 4096) {
        errors.push(`脚本点击第 ${idx + 1} 步 X 坐标必须是 0 到 4096 的整数`);
      }
      if (!Number.isInteger(step.y) || step.y < 0 || step.y > 4096) {
        errors.push(`脚本点击第 ${idx + 1} 步 Y 坐标必须是 0 到 4096 的整数`);
      }
      if (!Number.isInteger(step.delay_ms) || step.delay_ms < 0 || step.delay_ms > 30000) {
        errors.push(`脚本点击第 ${idx + 1} 步延迟毫秒必须是 0 到 30000 的整数`);
      }
    });
  }

  const checkPkg = (value: string, label: string, required: boolean) => {
    const trimmed = value.trim();
    if (!trimmed) {
      if (required) errors.push(`${label}不能为空`);
      return;
    }
    if (trimmed.length > 128 || !ANDROID_PACKAGE_PATTERN.test(trimmed)) {
      errors.push(`${label}格式不合法：${trimmed}`);
    }
  };

  const isManaged = bootFlow.mode === "managed";
  checkPkg(bootFlow.proxy_package, "代理包名", isManaged && bootFlow.proxy_enabled);
  checkPkg(
    bootFlow.executor_package,
    "执行器包名",
    isManaged && (bootFlow.executor_enabled || bootFlow.script_trigger_mode === "executor_intent"),
  );
  const trimmedGamePackage = bootFlow.game_package.trim();
  if (!trimmedGamePackage) {
    if (isManaged && bootFlow.game_wait_mode === "screen_match") {
      errors.push("游戏包名不能为空");
    }
  } else {
    const parsedGamePackages = parseGamePackagePatterns(trimmedGamePackage);
    if (parsedGamePackages.invalid.length > 0) {
      errors.push(`游戏包名格式不合法：${parsedGamePackages.invalid[0]}`);
    } else if (parsedGamePackages.tooMany) {
      errors.push(`游戏包名最多 ${BOOT_FLOW_MAX_GAME_PACKAGES} 项`);
    }
  }

  const trimmedActivity = bootFlow.game_activity.trim();
  if (trimmedActivity && !ANDROID_ACTIVITY_PATTERN.test(trimmedActivity)) {
    errors.push(`游戏启动 Activity 格式不合法：${trimmedActivity}`);
  }

  const readyHashes = Array.isArray(bootFlow.game_ready_hashes) ? bootFlow.game_ready_hashes : [];
  if (readyHashes.length > BOOT_FLOW_MAX_READY_HASHES) {
    errors.push(`游戏就绪目标 Hash 最多 ${BOOT_FLOW_MAX_READY_HASHES} 项`);
  }

  if (isManaged && bootFlow.game_wait_mode === "screen_match") {
    const hasKey = (collection: ReadonlySet<string> | Record<string, unknown> | undefined, key: string): boolean => {
      if (!collection) return true;
      if (collection instanceof Set) return collection.has(key);
      return Object.prototype.hasOwnProperty.call(collection, key);
    };
    const region = bootFlow.game_ready_region.trim();
    if (!region) {
      errors.push("游戏界面识别模式必须选择识别区域");
    } else if (!hasKey(context?.regions, region)) {
      errors.push(`游戏就绪识别区域不存在：${region}`);
    }
    if (readyHashes.length === 0) {
      errors.push("游戏界面识别模式至少选择一个目标 Hash");
    } else {
      for (const hashKey of readyHashes) {
        if (!hasKey(context?.hashList, hashKey)) {
          errors.push(`游戏就绪目标 Hash 不存在：${hashKey}`);
        }
      }
    }
  }

  if (isManaged && bootFlow.script_trigger_mode === "tap_sequence") {
    if (!Array.isArray(bootFlow.script_tap_steps) || bootFlow.script_tap_steps.length === 0) {
      errors.push("坐标点击序列模式至少需要添加 1 个点击步骤");
    }
  }

  return errors;
}

export function findBootFlowWarnings(
  ops: Pick<CoreOpsConfig, "launch_mode" | "toolkit_dir" | "performance_mode" | "boot_flow">,
): BootFlowWarning[] {
  const warnings: BootFlowWarning[] = [];
  const launchMode = ops.launch_mode;
  const bootMode = ops.boot_flow?.mode ?? "record";

  if (launchMode === "headless" && (!ops.performance_mode?.enabled || !ops.toolkit_dir.trim())) {
    warnings.push({
      code: "headless_requires_perf_and_toolkit",
      message: BOOT_FLOW_WARNING_MESSAGES.headless_requires_perf_and_toolkit,
    });
  }
  if (launchMode === "headless" && bootMode === "record") {
    warnings.push({
      code: "headless_record_ignored",
      message: BOOT_FLOW_WARNING_MESSAGES.headless_record_ignored,
    });
  }
  if ((launchMode === "standard" || launchMode === "hidden") && bootMode === "managed") {
    warnings.push({
      code: "window_mode_with_managed_flow",
      message: BOOT_FLOW_WARNING_MESSAGES.window_mode_with_managed_flow,
    });
  }
  return warnings;
}

export type HostMemoryConcurrencyWarning = {
  coreId: string;
  physAvailMib: number;
  physTotalMib: number;
  estimatedSafeMaxVms: number;
  coreRunningVms: number;
  headroomAdditionalVms: number;
  perVmBudgetMib: number;
};

export function findHostMemoryConcurrencyWarnings(
  opsHealth: Pick<OpsHealthResponse, "cores"> | null | undefined,
  maxRunningNodes: number,
): HostMemoryConcurrencyWarning[] {
  if (!opsHealth?.cores || !Number.isFinite(maxRunningNodes) || maxRunningNodes <= 0) {
    return [];
  }
  const warnings: HostMemoryConcurrencyWarning[] = [];
  const entries = Object.entries(opsHealth.cores).sort(([left], [right]) => left.localeCompare(right));
  for (const [coreId, core] of entries) {
    if (!core || !core.online || !core.host_memory) continue;
    const mem = core.host_memory;
    if (!Number.isFinite(mem.estimated_safe_max_vms)) continue;
    if (mem.estimated_safe_max_vms < maxRunningNodes) {
      warnings.push({
        coreId,
        physAvailMib: mem.phys_avail_mib,
        physTotalMib: mem.phys_total_mib,
        estimatedSafeMaxVms: mem.estimated_safe_max_vms,
        coreRunningVms: mem.core_running_vms,
        headroomAdditionalVms: mem.headroom_additional_vms,
        perVmBudgetMib: mem.per_vm_budget_mib,
      });
    }
  }
  return warnings;
}

export function defaultDiskCompactScheduleConfig(): DiskCompactScheduleConfig {
  return {
    enabled: false,
    interval_days: 30,
    window_start: "05:00",
    window_end: "07:00",
    drain_timeout_minutes: 45,
    target_node_ids: null,
    min_savings_mib: 64,
    repair_duplicate_gte: true,
    repair_ext4: true,
    keep_backup: true,
    compress_system: false,
  };
}

export function defaultCoreOpsConfig(): CoreOpsConfig {
  return {
    toolkit_dir: "",
    launch_mode: "standard",
    hide_window_enabled: false,
    headless_shared_system_vmdk_enabled: false,
    graceful_shutdown_enabled: false,
    vm_config_guard_enabled: false,
    memory_pressure_patrol_enabled: false,
    runtime_detection_mode: "screenshot_only",
    maintenance_concurrency: 4,
    performance_mode: defaultPerformanceModeConfig(),
    disk_compact_schedule: defaultDiskCompactScheduleConfig(),
    boot_flow: defaultBootFlowConfig(),
  };
}

export function normalizeCoreOps(raw?: Partial<CoreOpsConfig> | null): CoreOpsConfig {
  const perfDefaults = defaultPerformanceModeConfig();
  const diskDefaults = defaultDiskCompactScheduleConfig();
  const rawPerf: Record<string, unknown> = isPlainRecord(raw?.performance_mode) ? raw.performance_mode : {};
  const rawDisk: Record<string, unknown> = isPlainRecord(raw?.disk_compact_schedule) ? raw.disk_compact_schedule : {};
  const rawLaunchMode = typeof raw?.launch_mode === "string" && VALID_LAUNCH_MODES.has(raw.launch_mode)
    ? raw.launch_mode as LaunchMode
    : (raw?.hide_window_enabled === true ? "hidden" : "standard");
  const rawRuntimeDetectionMode: RuntimeDetectionMode =
    typeof raw?.runtime_detection_mode === "string" && VALID_RUNTIME_DETECTION_MODES.has(raw.runtime_detection_mode)
      ? raw.runtime_detection_mode as RuntimeDetectionMode
      : "screenshot_only";
  const rawFormat = typeof rawPerf.downsample_format === "string" ? rawPerf.downsample_format : perfDefaults.downsample_format;
  const downsampleFormat: DownsampleFormat = VALID_DOWNSAMPLE_FORMATS.has(rawFormat)
    ? rawFormat as DownsampleFormat
    : perfDefaults.downsample_format;
  const rawAffinityMode = typeof rawPerf.affinity_mode === "string" ? rawPerf.affinity_mode : perfDefaults.affinity_mode;
  const affinityMode: AffinityMode = VALID_AFFINITY_MODES.has(rawAffinityMode)
    ? rawAffinityMode as AffinityMode
    : perfDefaults.affinity_mode;
  const hiddenActiveFps = typeof rawPerf.hidden_active_fps === "number" && Number.isFinite(rawPerf.hidden_active_fps)
    ? rawPerf.hidden_active_fps
    : perfDefaults.hidden_active_fps;
  const hiddenIdleFps = typeof rawPerf.hidden_idle_fps === "number" && Number.isFinite(rawPerf.hidden_idle_fps)
    ? rawPerf.hidden_idle_fps
    : perfDefaults.hidden_idle_fps;
  const hiddenIdleDelayMs = typeof rawPerf.hidden_idle_delay_ms === "number" && Number.isFinite(rawPerf.hidden_idle_delay_ms)
    ? rawPerf.hidden_idle_delay_ms
    : perfDefaults.hidden_idle_delay_ms;
  const rawTargetIds = rawDisk.target_node_ids;
  const targetNodeIds = Array.isArray(rawTargetIds)
    ? rawTargetIds.filter((item): item is number => typeof item === "number")
    : null;

  return {
    toolkit_dir: typeof raw?.toolkit_dir === "string" ? raw.toolkit_dir.trim() : "",
    launch_mode: rawLaunchMode,
    hide_window_enabled: rawLaunchMode === "hidden",
    headless_shared_system_vmdk_enabled: raw?.headless_shared_system_vmdk_enabled === true,
    graceful_shutdown_enabled: Boolean(raw?.graceful_shutdown_enabled),
    vm_config_guard_enabled: Boolean(raw?.vm_config_guard_enabled),
    memory_pressure_patrol_enabled: Boolean(raw?.memory_pressure_patrol_enabled),
    runtime_detection_mode: rawRuntimeDetectionMode,
    maintenance_concurrency: typeof raw?.maintenance_concurrency === "number"
      ? raw.maintenance_concurrency
      : 4,
    performance_mode: {
      enabled: Boolean(rawPerf.enabled),
      etc_to_bc: Boolean(rawPerf.etc_to_bc),
      downsample_format: downsampleFormat,
      skip_minimized_present: Boolean(rawPerf.skip_minimized_present),
      tune_running: Boolean(rawPerf.tune_running),
      allow_third_party_layers: Boolean(rawPerf.allow_third_party_layers),
      affinity_mode: affinityMode,
      hidden_active_fps: hiddenActiveFps,
      hidden_idle_fps: hiddenIdleFps,
      hidden_idle_delay_ms: hiddenIdleDelayMs,
    },
    disk_compact_schedule: {
      enabled: Boolean(rawDisk.enabled),
      interval_days: typeof rawDisk.interval_days === "number" ? rawDisk.interval_days : diskDefaults.interval_days,
      window_start: typeof rawDisk.window_start === "string" ? rawDisk.window_start : diskDefaults.window_start,
      window_end: typeof rawDisk.window_end === "string" ? rawDisk.window_end : diskDefaults.window_end,
      drain_timeout_minutes: typeof rawDisk.drain_timeout_minutes === "number"
        ? rawDisk.drain_timeout_minutes
        : diskDefaults.drain_timeout_minutes,
      target_node_ids: targetNodeIds,
      min_savings_mib: typeof rawDisk.min_savings_mib === "number" ? rawDisk.min_savings_mib : diskDefaults.min_savings_mib,
      repair_duplicate_gte: typeof rawDisk.repair_duplicate_gte === "boolean"
        ? rawDisk.repair_duplicate_gte
        : diskDefaults.repair_duplicate_gte,
      repair_ext4: typeof rawDisk.repair_ext4 === "boolean" ? rawDisk.repair_ext4 : diskDefaults.repair_ext4,
      keep_backup: typeof rawDisk.keep_backup === "boolean" ? rawDisk.keep_backup : diskDefaults.keep_backup,
      compress_system: typeof rawDisk.compress_system === "boolean"
        ? rawDisk.compress_system
        : diskDefaults.compress_system,
    },
    boot_flow: normalizeBootFlowConfig(raw?.boot_flow),
  };
}

export function globalFlagToBool(value: number): boolean {
  return value === 1;
}

export function boolToGlobalFlag(enabled: boolean): 0 | 1 {
  return enabled ? 1 : 0;
}

export function shouldShowAffinityWarning(
  core: Pick<CoreConfig, "global_settings" | "ops">,
): boolean {
  return Boolean(core.ops?.performance_mode?.enabled) || core.global_settings.fps > 24;
}

export const RUNTIME_SWITCH_MIXED_CHANGES_NOTICE =
  "本次确认仅执行性能模式（及配套启动模式）切换，其余未保存修改暂未落盘；切换完成后请留在本页继续保存。";

export function extractPendingRuntimeSwitchInstances(instances: PendingRuntimeSwitchInstance[]): number[] {
  const ids = new Set<number>();
  for (const item of instances) {
    if (typeof item === "number" && Number.isInteger(item) && item >= 0) {
      ids.add(item);
    } else if (item && typeof item === "object" && typeof item.node_id === "number" && Number.isInteger(item.node_id) && item.node_id >= 0) {
      ids.add(item.node_id);
    }
  }
  return [...ids].sort((left, right) => left - right);
}

export function parsePendingRuntimeSwitch(payload: unknown): PendingRuntimeSwitchItem[] | null {
  if (!isPlainRecord(payload) || !Array.isArray(payload.pending_runtime_switch)) return null;
  const items: PendingRuntimeSwitchItem[] = [];
  for (const raw of payload.pending_runtime_switch) {
    if (!isPlainRecord(raw) || typeof raw.core_id !== "string" || typeof raw.target_enabled !== "boolean") {
      continue;
    }
    const rawOpts = isPlainRecord(raw.options) ? raw.options : {};
    const perfDefaults = defaultPerformanceModeConfig();
    const fmt = typeof rawOpts.downsample_format === "string" && VALID_DOWNSAMPLE_FORMATS.has(rawOpts.downsample_format)
      ? rawOpts.downsample_format as DownsampleFormat
      : perfDefaults.downsample_format;
    const affinityMode: AffinityMode = typeof rawOpts.affinity_mode === "string" && VALID_AFFINITY_MODES.has(rawOpts.affinity_mode)
      ? rawOpts.affinity_mode as AffinityMode
      : perfDefaults.affinity_mode;
    const hiddenActiveFps = typeof rawOpts.hidden_active_fps === "number" && Number.isFinite(rawOpts.hidden_active_fps)
      ? rawOpts.hidden_active_fps
      : perfDefaults.hidden_active_fps;
    const hiddenIdleFps = typeof rawOpts.hidden_idle_fps === "number" && Number.isFinite(rawOpts.hidden_idle_fps)
      ? rawOpts.hidden_idle_fps
      : perfDefaults.hidden_idle_fps;
    const hiddenIdleDelayMs = typeof rawOpts.hidden_idle_delay_ms === "number" && Number.isFinite(rawOpts.hidden_idle_delay_ms)
      ? rawOpts.hidden_idle_delay_ms
      : perfDefaults.hidden_idle_delay_ms;
    const targetLaunchMode: LaunchMode | undefined = typeof raw.target_launch_mode === "string"
      && VALID_LAUNCH_MODES.has(raw.target_launch_mode)
      ? raw.target_launch_mode as LaunchMode
      : undefined;
    items.push({
      core_id: raw.core_id,
      running_instances: Array.isArray(raw.running_instances)
        ? raw.running_instances as PendingRuntimeSwitchInstance[]
        : [],
      target_enabled: raw.target_enabled,
      ...(targetLaunchMode ? { target_launch_mode: targetLaunchMode } : {}),
      options: {
        etc_to_bc: Boolean(rawOpts.etc_to_bc),
        downsample_format: fmt,
        skip_minimized_present: Boolean(rawOpts.skip_minimized_present),
        tune_running: Boolean(rawOpts.tune_running),
        allow_third_party_layers: Boolean(rawOpts.allow_third_party_layers),
        affinity_mode: affinityMode,
        hidden_active_fps: hiddenActiveFps,
        hidden_idle_fps: hiddenIdleFps,
        hidden_idle_delay_ms: hiddenIdleDelayMs,
      },
    });
  }
  return items;
}

export function enrichPendingRuntimeSwitchWithDraft(
  items: PendingRuntimeSwitchItem[],
  draft: AppSettingsConfig | null,
  saved: AppSettingsConfig | null,
): PendingRuntimeSwitchItem[] {
  return items.map((item) => {
    if (item.target_launch_mode && VALID_LAUNCH_MODES.has(item.target_launch_mode)) {
      return item;
    }
    if (item.target_enabled || !draft || !saved) return item;
    const draftCore = draft.cores.find((core) => core.id === item.core_id);
    const savedCore = saved.cores.find((core) => core.id === item.core_id);
    if (!draftCore || !savedCore) return item;
    const savedOps = normalizeCoreOps(savedCore.ops);
    const draftOps = normalizeCoreOps(draftCore.ops);
    if (
      savedOps.launch_mode === "headless"
      && (draftOps.launch_mode === "standard" || draftOps.launch_mode === "hidden")
    ) {
      return { ...item, target_launch_mode: draftOps.launch_mode };
    }
    return item;
  });
}

function stripSwitchedFieldsForCompare(
  config: AppSettingsConfig,
  switchCoreSet: ReadonlySet<string> | null,
  includeLaunchModeCoreSet: ReadonlySet<string> | null,
): AppSettingsConfig {
  const normalized = normalizeSettingsForCompare(config);
  normalized.cores = normalized.cores.map((core) => {
    const coreSwitched = switchCoreSet === null || switchCoreSet.has(core.id);
    if (!coreSwitched || !core.ops) return core;
    const ops = { ...core.ops };
    delete (ops as Partial<CoreOpsConfig>).performance_mode;
    const launchSwitched = includeLaunchModeCoreSet === null || includeLaunchModeCoreSet.has(core.id);
    if (launchSwitched) {
      delete (ops as Partial<CoreOpsConfig>).launch_mode;
      delete (ops as Partial<CoreOpsConfig>).hide_window_enabled;
    }
    return { ...core, ops };
  });
  return normalized;
}

export function hasNonPerformanceSwitchChanges(
  draft: AppSettingsConfig | null,
  saved: AppSettingsConfig | null,
  switchItems?: ReadonlyArray<Pick<PendingRuntimeSwitchItem, "core_id" | "target_launch_mode">> | null,
): boolean {
  if (!draft || !saved) return false;
  if (switchItems && switchItems.length > 0) {
    const switchCoreSet = new Set(switchItems.map((item) => item.core_id));
    const launchModeCoreSet = new Set(
      switchItems
        .filter((item) => item.target_launch_mode === "standard" || item.target_launch_mode === "hidden" || item.target_launch_mode === "headless")
        .map((item) => item.core_id),
    );
    return !plainValuesEqual(
      stripSwitchedFieldsForCompare(draft, switchCoreSet, launchModeCoreSet),
      stripSwitchedFieldsForCompare(saved, switchCoreSet, launchModeCoreSet),
    );
  }
  const normalizedDraft = normalizeSettingsForCompare(draft);
  const normalizedSaved = normalizeSettingsForCompare(saved);
  const launchModeCoreSet = new Set<string>();
  for (const draftCore of normalizedDraft.cores) {
    const savedCore = normalizedSaved.cores.find((core) => core.id === draftCore.id);
    if (!savedCore) continue;
    const savedLaunch = normalizeCoreOps(savedCore.ops).launch_mode;
    const draftLaunch = normalizeCoreOps(draftCore.ops).launch_mode;
    if (savedLaunch === "headless" && (draftLaunch === "standard" || draftLaunch === "hidden")) {
      launchModeCoreSet.add(draftCore.id);
    }
  }
  return !plainValuesEqual(
    stripSwitchedFieldsForCompare(draft, null, launchModeCoreSet),
    stripSwitchedFieldsForCompare(saved, null, launchModeCoreSet),
  );
}

export function parseRuntimeSwitchJobs(payload: unknown): string[] | null {
  if (!isPlainRecord(payload) || !Array.isArray(payload.runtime_switch_jobs)) return null;
  return payload.runtime_switch_jobs.filter((id): id is string => typeof id === "string" && id.length > 0);
}

export function partitionPendingRuntimeSwitch<T extends Pick<PendingRuntimeSwitchItem, "core_id">>(
  items: readonly T[],
  queuedCores: Readonly<Record<string, readonly string[]>>,
): { pending: T[]; alreadyQueued: T[] } {
  const pending: T[] = [];
  const alreadyQueued: T[] = [];
  for (const item of items) {
    if ((queuedCores[item.core_id]?.length ?? 0) > 0) {
      alreadyQueued.push(item);
    } else {
      pending.push(item);
    }
  }
  return { pending, alreadyQueued };
}

export function collectRecognitionReferences(
  detection: AppSettingsConfig["screenshot_detection"],
  cores: ReadonlyArray<Pick<CoreConfig, "id" | "ops">> = [],
): {
  hashes: Record<string, string[]>;
  regions: Record<string, string[]>;
  click_targets: Record<string, string[]>;
} {
  const references = {
    hashes: {} as Record<string, string[]>,
    regions: {} as Record<string, string[]>,
    click_targets: {} as Record<string, string[]>,
  };
  const pushUnique = (map: Record<string, string[]>, key: string, label: string) => {
    if (!key) return;
    const list = map[key] ?? [];
    if (!list.includes(label)) {
      map[key] = [...list, label];
    }
  };
  for (const rule of detection?.rules ?? []) {
    const label = `规则 ${rule.id}`;
    for (const condition of rule.conditions ?? []) {
      if (condition.region) {
        pushUnique(references.regions, condition.region, label);
      }
      if (condition.type === "hash_match") {
        for (const hash of condition.hashes ?? []) {
          pushUnique(references.hashes, hash, label);
        }
      }
    }
    if (rule.action.type === "click" && rule.action.target) {
      pushUnique(references.click_targets, rule.action.target, label);
    }
  }
  for (const core of cores) {
    const bootFlow = core.ops?.boot_flow;
    if (!bootFlow || bootFlow.mode !== "managed" || bootFlow.game_wait_mode !== "screen_match") continue;
    const label = `Core ${core.id} 托管启动`;
    const region = bootFlow.game_ready_region?.trim();
    if (region) {
      pushUnique(references.regions, region, label);
    }
    for (const hash of bootFlow.game_ready_hashes ?? []) {
      const trimmed = hash.trim();
      if (trimmed) {
        pushUnique(references.hashes, trimmed, label);
      }
    }
  }
  return references;
}

export const PROXY_ANOMALY_CONDITION_OPTIONS: ReadonlyArray<{
  value: ProxyAnomalyCondition;
  label: string;
}> = [
  { value: "gateway_offline", label: "代理网关离线" },
  { value: "gateway_error", label: "代理网关错误 / 应用失败" },
  { value: "egress_auto_disabled", label: "出口自动禁用" },
  { value: "egress_unhealthy", label: "出口探测异常" },
  { value: "ddns_failed", label: "DDNS 同步失败" },
  { value: "monitor_degraded", label: "出口监控降级" },
];

export const DEFAULT_PROXY_ANOMALY_CONDITIONS: ProxyAnomalyCondition[] = [
  "gateway_offline",
  "gateway_error",
  "egress_auto_disabled",
  "ddns_failed",
];

const PROXY_ANOMALY_CONDITION_SET = new Set<string>(
  PROXY_ANOMALY_CONDITION_OPTIONS.map((item) => item.value),
);
const CORE_TOKEN_RANDOM_BYTES = 32;
const CORE_TOKEN_PATTERN = /^[A-Za-z0-9_-]{43,256}$/;

export function generateCoreToken(): string {
  const bytes = new Uint8Array(CORE_TOKEN_RANDOM_BYTES);
  globalThis.crypto.getRandomValues(bytes);
  const binary = String.fromCharCode(...bytes);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function schedulerConfigFromDraft(draft: AppSettingsConfig, response: SettingsConfigResponse): SchedulerConfig {
  return {
    schema_version: draft.scheduler.schema_version,
    modes: draft.scheduler.modes,
    plans: draft.scheduler.plans,
    available_priorities: response.available_priorities,
    references: schedulerReferences(draft.scheduler, draft.nodes),
    warnings: response.warnings,
  };
}

export function cloneSettingsConfig(config: AppSettingsConfig): AppSettingsConfig {
  return JSON.parse(JSON.stringify(config)) as AppSettingsConfig;
}

export function clonePlain<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

function plainValuesEqual(left: unknown, right: unknown): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function recordIdentityKey(row: Record<string, unknown>): string | null {
  if (Object.prototype.hasOwnProperty.call(row, "id")) {
    return JSON.stringify([row.core_id, row.id]);
  }
  if (Object.prototype.hasOwnProperty.call(row, "slot_id")) {
    return JSON.stringify(["slot", row.slot_id]);
  }
  return null;
}

function cloneRebaseValue(value: unknown, current: unknown = value): unknown {
  if (Array.isArray(value)) {
    if (!Array.isArray(current)) return clonePlain(value);
    // The server may reorder rows; match saved records by their persisted identity.
    const byId = new Map<string, Record<string, unknown>>();
    for (const row of current) {
      if (!isPlainRecord(row)) continue;
      const key = recordIdentityKey(row);
      if (key !== null) byId.set(key, row);
    }
    return value.map((item, index) => {
      const key = isPlainRecord(item) ? recordIdentityKey(item) : null;
      const source = current === value ? item
        : key !== null ? byId.get(key)
        : current.length === value.length ? current[index] : null;
      return cloneRebaseValue(item, source ?? null);
    });
  }
  if (!isPlainRecord(value)) return value;
  if (!isPlainRecord(current)) return clonePlain(value);
  const copy = Object.fromEntries(Object.entries(value)
    .filter(([, entry]) => entry !== undefined)
    .map(([key, entry]) => [key, cloneRebaseValue(entry, current[key] ?? null)]));
  return keepDraftRowKey(current, copy);
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isCredentialFieldPath(path: readonly string[]): boolean {
  if (path.length === 2 && path[0] === "console" && path[1] === "auth_password") return true;
  if (path.length === 3 && path[0] === "notifications" && path[1] === "email" && path[2] === "password") return true;
  if (path.length === 3 && path[0] === "cores" && path[1] === "[]" && path[2] === "token") return true;
  if (path.length === 4 && path[0] === "proxy" && path[1] === "receivers" && path[2] === "[]" && path[3] === "token") return true;
  if (path.length === 4 && path[0] === "proxy" && path[1] === "egresses" && path[2] === "[]" && path[3] === "password") return true;
  if (path.length === 5 && path[0] === "proxy" && path[1] === "cores" && path[3] === "shadowsocks" && path[4] === "password") return true;
  return false;
}

function credentialTrimmedEqual(left: unknown, right: unknown): boolean {
  const normLeft = left === undefined || left === null ? "" : typeof left === "string" ? left.trim() : left;
  const normRight = right === undefined || right === null ? "" : typeof right === "string" ? right.trim() : right;
  return normLeft === normRight;
}

function indexIdentifiedArray(items: unknown[]): Map<string, Record<string, unknown>> | null {
  const indexed = new Map<string, Record<string, unknown>>();
  for (const item of items) {
    if (!isPlainRecord(item)) return null;
    const key = recordIdentityKey(item);
    if (key === null || indexed.has(key)) {
      return null;
    }
    indexed.set(key, item);
  }
  return indexed;
}

function rebaseIdentifiedArray(
  saved: unknown[],
  submitted: unknown[],
  current: unknown[],
  path: readonly string[],
): unknown[] | null {
  const savedById = indexIdentifiedArray(saved);
  const submittedById = indexIdentifiedArray(submitted);
  const currentById = indexIdentifiedArray(current);
  if (!savedById || !submittedById || !currentById) return null;

  const itemPath = [...path, "[]"];
  const rebasedById = new Map<string, unknown>();
  for (const [id, currentItem] of currentById) {
    if (!submittedById.has(id)) {
      rebasedById.set(id, cloneRebaseValue(currentItem));
      continue;
    }
    const submittedItem = submittedById.get(id)!;
    if (!savedById.has(id)) {
      if (!plainValuesEqual(currentItem, submittedItem)) {
        rebasedById.set(id, cloneRebaseValue(currentItem));
      }
      continue;
    }
    rebasedById.set(id, rebaseSavedValue(savedById.get(id)!, submittedItem, currentItem, itemPath));
  }
  for (const [id, savedItem] of savedById) {
    if (!submittedById.has(id) && !currentById.has(id)) {
      rebasedById.set(id, cloneRebaseValue(savedItem));
    }
  }

  const submittedIds = [...submittedById.keys()];
  const currentIds = [...currentById.keys()];
  const primaryOrder = plainValuesEqual(currentIds, submittedIds) ? savedById : currentById;
  const secondaryOrder = primaryOrder === savedById ? currentById : savedById;
  const orderedIds = [...primaryOrder.keys(), ...secondaryOrder.keys()];
  const emittedIds = new Set<string>();
  const rebased: unknown[] = [];
  for (const id of orderedIds) {
    if (emittedIds.has(id) || !rebasedById.has(id)) continue;
    emittedIds.add(id);
    rebased.push(rebasedById.get(id));
  }
  return rebased;
}

function rebaseSavedValue(saved: unknown, submitted: unknown, current: unknown, path: readonly string[] = []): unknown {
  if (isCredentialFieldPath(path)) {
    if (credentialTrimmedEqual(current, submitted)) return cloneRebaseValue(saved, current ?? null);
    return cloneRebaseValue(current);
  }
  if (plainValuesEqual(current, submitted)) return cloneRebaseValue(saved, current ?? null);
  if (Array.isArray(saved) && Array.isArray(submitted) && Array.isArray(current)) {
    return rebaseIdentifiedArray(saved, submitted, current, path) ?? cloneRebaseValue(current);
  }
  if (!isPlainRecord(saved) || !isPlainRecord(submitted) || !isPlainRecord(current)) {
    return cloneRebaseValue(current);
  }

  const rebased: Record<string, unknown> = { ...saved };
  const keys = new Set([...Object.keys(submitted), ...Object.keys(current)]);
  for (const key of keys) {
    const childPath = [...path, key];
    const submittedHasKey = Object.prototype.hasOwnProperty.call(submitted, key);
    const currentHasKey = Object.prototype.hasOwnProperty.call(current, key);
    if (isCredentialFieldPath(childPath)) {
      if (credentialTrimmedEqual(current[key], submitted[key])) {
        if (Object.prototype.hasOwnProperty.call(saved, key) && saved[key] !== undefined) {
          rebased[key] = cloneRebaseValue(saved[key], current[key] ?? null);
        } else {
          delete rebased[key];
        }
      } else if (currentHasKey && current[key] !== undefined) {
        rebased[key] = cloneRebaseValue(current[key]);
      } else {
        delete rebased[key];
      }
      continue;
    }
    if (!currentHasKey) {
      if (submittedHasKey) delete rebased[key];
      continue;
    }
    if (!submittedHasKey) {
      rebased[key] = cloneRebaseValue(current[key]);
      continue;
    }
    const nextValue = rebaseSavedValue(saved[key], submitted[key], current[key], childPath);
    if (nextValue === undefined) {
      delete rebased[key];
    } else {
      rebased[key] = nextValue;
    }
  }
  return keepDraftRowKey(current, rebased);
}

export function rebaseSettingsDraftAfterSave<T>(saved: T, submitted: T, current: T): T {
  return rebaseSavedValue(saved, submitted, current, []) as T;
}

export function clearCredentialDraftFields(config: AppSettingsConfig): AppSettingsConfig {
  const next = cloneSettingsConfig(config);
  next.console.auth_password = "";
  next.notifications.email.password = "";
  next.cores = next.cores.map((core) => ({ ...core, token: "" }));
  if (next.proxy) {
    next.proxy = clearProxyCredentialDraftFields(next.proxy);
  }
  return next;
}

export function settingsDraftFromResponse(config: AppSettingsConfig): AppSettingsConfig {
  return clearCredentialDraftFields(normalizeSettingsForCompare(config));
}

export function normalizeSettingsForCompare(config: AppSettingsConfig): AppSettingsConfig {
  const next = cloneSettingsConfig(config);
  next.console.preview_jpeg_quality ??= 80;
  next.console.preview_large_max_edge ??= 0;
  const legacyConsole = next.console as AppSettingsConfig["console"] & Record<string, unknown>;
  next.console.preview_thumbnail_max_edge ??= Number(legacyConsole.preview_timeline_max_edge ?? 142);
  next.console.preview_thumbnail_jpeg_quality ??= Number(legacyConsole.preview_timeline_jpeg_quality ?? 52);
  next.console.preview_live_max_edge ??= 480;
  next.console.preview_live_jpeg_quality ??= 65;
  next.console.script_trace_abnormal_enabled ??= true;
  next.console.script_trace_abnormal_retention_days ??= 7;
  next.console.script_trace_abnormal_max_mb ??= 200;
  next.console.script_trace_completed_enabled ??= true;
  next.console.script_trace_completed_retention_days ??= 3;
  next.console.script_trace_completed_max_mb ??= 100;
  next.console.script_trace_capture_max_kb ??= 1024;
  next.console.script_trace_live_max_kb ??= 1024;
  next.console.task_center_auto_run_on_backend_startup ??= false;
  next.runtime = normalizeRuntimeSettings(next.runtime);
  delete legacyConsole.preview_small_max_edge;
  delete legacyConsole.preview_small_jpeg_quality;
  delete legacyConsole.preview_timeline_max_edge;
  delete legacyConsole.preview_timeline_jpeg_quality;
  if (!next.console.auth_password) {
    delete next.console.auth_password;
  }
  if (!next.notifications.email.password) {
    delete next.notifications.email.password;
  }
  next.cores = next.cores.map((core) => ({
    ...core,
    id: core.id.trim(),
    name: core.name.trim(),
    token: (core.token ?? "").trim(),
    token_configured: Boolean(core.token_configured),
    token_fingerprint: String(core.token_fingerprint ?? ""),
    paths: { ...core.paths },
    global_settings: { ...core.global_settings },
    cpu_affinity_enabled: Boolean(core.cpu_affinity_enabled),
    ops: normalizeCoreOps(core.ops),
  }));
  if (next.notifications?.policies) {
    next.notifications.policies = next.notifications.policies.map((policy) => {
      if (policy.kind === "alert" && policy.trigger.type === "proxy_anomaly") {
        const rawConditions = Array.isArray(policy.trigger.conditions) ? policy.trigger.conditions : [];
        return {
          ...policy,
          trigger: {
            type: "proxy_anomaly",
            conditions: Array.from(new Set(rawConditions)),
          },
        };
      }
      return policy;
    });
  }
  if (next.proxy) {
    next.proxy = normalizeProxySettings(next.proxy);
  }
  return next;
}

export function stripTransientSettings(config: AppSettingsConfig): AppSettingsConfig {
  return normalizeSettingsForCompare(config);
}

export function isSettingsDraftDirty(draft: AppSettingsConfig | null, response: SettingsConfigResponse | null): boolean {
  if (!draft || !response) return false;
  return JSON.stringify(normalizeSettingsForCompare(draft)) !== JSON.stringify(normalizeSettingsForCompare(response.config));
}

export function uniqueId(prefix: string, existing: string[]): string {
  let index = 1;
  let id = prefix;
  while (existing.includes(id)) {
    index += 1;
    id = `${prefix}_${index}`;
  }
  return id;
}

export function parseTokenList(value: string): string[] {
  return value
    .split(/[,\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function validateSettingsDraftDetailed(
  config: AppSettingsConfig,
  priorities: string[],
  options?: {
    savedProxy?: ProxySettingsConfig | null;
    proxyReferences?: ProxyReferences | null;
  },
): SettingsValidationError[] {
  const errors: SettingsValidationError[] = [];
  const push = (tab: SettingsTab, message: string) => errors.push({ tab, message });
  const requiredText: Array<[SettingsTab, string, string]> = [
    ["emulator", config.paths.dnconsole, "dnconsole 路径不能为空"],
    ["emulator", config.paths.ldconsole, "ldconsole 路径不能为空"],
    ["emulator", config.paths.ldexe, "ld.exe 路径不能为空"],
    ["emulator", config.paths.adb, "adb 路径不能为空"],
    ["emulator", config.paths.temp_folder, "临时截图目录不能为空"],
    ["emulator", config.paths.output_folder, "输出目录不能为空"],
    ["emulator", config.paths.temp_screenshots, "共享截图目录不能为空"],
    ["console", config.console.auth_username, "登录用户名不能为空"],
    ["console", config.console.metrics_db, "metrics_db 不能为空"],
    ["console", config.console.frontend_dist, "frontend_dist 不能为空"],
  ];
  for (const [tab, value, message] of requiredText) {
    if (!value.trim()) push(tab, message);
  }
  for (const msg of validatePreviewImageSettings(config.console)) push("console", msg);
  for (const msg of validateScriptTraceSettings(config.console)) push("console", msg);

  for (const field of RUNTIME_FIELDS) {
    const value = config.runtime[field.key];
    if (field.optional && (value === undefined || value === null)) continue;
    if (
      typeof value !== "number"
      || !Number.isInteger(value)
      || value < field.min
      || (field.max !== undefined && value > field.max)
    ) {
      push(
        "runtime",
        field.max !== undefined
          ? `${field.label} 必须是 ${field.min} 到 ${field.max} 的整数`
          : `${field.label} 必须 >= ${field.min}`,
      );
    }
  }
  const dailyLimit = config.runtime.max_running_nodes;
  const totalLimit = config.runtime.max_total_running_nodes;
  if (typeof dailyLimit === "number" && typeof totalLimit === "number"
      && Number.isInteger(dailyLimit) && Number.isInteger(totalLimit) && totalLimit < dailyLimit) {
    push("runtime", "全部节点总上限必须大于等于日常挂机上限");
  }
  for (const [key, value] of Object.entries(config.global_settings)) {
    if (!Number.isInteger(value) || (key === "fps" ? value < 1 : value < 0 || value > 1)) {
      push("emulator", `${key} 数值不合法`);
    }
  }
  if (!Array.isArray(config.nodes) || config.nodes.length === 0) {
    push("nodes", "nodes 不能为空");
  }
  if (!Array.isArray(config.cores) || config.cores.length === 0) {
    push("emulator", "cores 不能为空");
  }
  const coreIds = new Set<string>();
  for (const core of config.cores) {
    if (!/^[A-Za-z][A-Za-z0-9_-]*$/.test(core.id)) push("emulator", `core id 不合法：${core.id}`);
    if (coreIds.has(core.id)) push("emulator", `core id 不能重复：${core.id}`);
    coreIds.add(core.id);
    if (!core.name.trim()) push("emulator", `core ${core.id} 名称不能为空`);
    const token = (core.token ?? "").trim();
    if (!core.token_configured && !token) {
      push("emulator", `core ${core.id} token 不能为空`);
    } else if (token && !CORE_TOKEN_PATTERN.test(token)) {
      push("emulator", `core ${core.id} token 必须由至少 32 字节随机数据生成`);
    }
    for (const [key, value] of Object.entries(core.global_settings)) {
      if (!Number.isInteger(value) || (key === "fps" ? value < 1 : value < 0 || value > 1)) {
        push("emulator", `core ${core.id} ${key} 数值不合法`);
      }
    }
    if (core.ops) {
      if (core.ops.launch_mode !== undefined && !VALID_LAUNCH_MODES.has(core.ops.launch_mode)) {
        push("emulator", `core ${core.id} 启动形态不合法`);
      }
      if (
        core.ops.runtime_detection_mode !== undefined
        && !VALID_RUNTIME_DETECTION_MODES.has(core.ops.runtime_detection_mode)
      ) {
        push("emulator", `core ${core.id} 运行协同模式不合法`);
      }
      const concurrency = core.ops.maintenance_concurrency;
      if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 12) {
        push("emulator", `core ${core.id} 维护并发上限必须是 1 到 12 的整数`);
      }
      if (core.ops.performance_mode) {
        const perf = core.ops.performance_mode;
        if (!VALID_DOWNSAMPLE_FORMATS.has(perf.downsample_format)) {
          push("emulator", `core ${core.id} 降采样格式不合法`);
        }
        if (perf.affinity_mode !== undefined && !VALID_AFFINITY_MODES.has(perf.affinity_mode)) {
          push("emulator", `core ${core.id} 亲和模式不合法`);
        }
        for (const msg of validateHiddenFpsConfig({
          hidden_active_fps: perf.hidden_active_fps ?? 0,
          hidden_idle_fps: perf.hidden_idle_fps ?? 0,
          hidden_idle_delay_ms: perf.hidden_idle_delay_ms ?? 3000,
        })) {
          push("emulator", `core ${core.id} ${msg}`);
        }
      }
      if (core.ops.boot_flow) {
        const bootErrors = validateBootFlowConfig(core.ops.boot_flow, {
          regions: config.screenshot_detection?.regions ?? {},
          hashList: config.hash_list ?? {},
        });
        for (const msg of bootErrors) {
          push("emulator", `core ${core.id} ${msg}`);
        }
      }
    }
  }
  const nodeKeys = config.nodes.map((node) => `${node.core_id || "default"}:${node.node_id ?? node.id}`);
  if (new Set(nodeKeys).size !== nodeKeys.length) {
    push("nodes", "节点核心 ID + 节点 ID 不能重复");
  }
  const planIds = new Set(config.scheduler.plans.map((plan) => plan.id));
  if (planIds.size !== config.scheduler.plans.length) push("scheduler", "运行计划 id 不能重复");
  for (const node of config.nodes) {
    const trimmedCoreId = node.core_id?.trim() ?? "";
    if (!trimmedCoreId) {
      push("nodes", `节点 ${node.id} 核心 ID 不能为空`);
    } else if (coreIds.size > 0 && !coreIds.has(trimmedCoreId)) {
      push("nodes", `节点 ${node.id} 引用了不存在的核心 ${trimmedCoreId}`);
    }
    if (!Number.isInteger(node.node_id) || node.node_id < 0) push("nodes", `节点 ID 不合法：${node.node_id}`);
    if (node.id !== node.node_id) push("nodes", `节点 ${node.core_id}:${node.node_id} 的兼容 id 必须等于节点 ID`);
    if (!node.name.trim()) push("nodes", `节点 ${node.id} 名称不能为空`);
    if (node.plan_id && !planIds.has(node.plan_id)) push("nodes", `节点 ${node.id} 引用了不存在的运行计划 ${node.plan_id}`);
    if (typeof node.automation_enabled !== "boolean") push("nodes", `节点 ${node.id} automation_enabled 必须是布尔值`);
    for (const window of node.runtime_windows ?? []) {
      if (
        !Number.isInteger(window.start_hour)
        || !Number.isInteger(window.start_minute)
        || !Number.isInteger(window.end_hour)
        || !Number.isInteger(window.end_minute)
        || window.start_hour < 0
        || window.start_hour > 23
        || window.end_hour < 0
        || window.end_hour > 23
        || window.start_minute < 0
        || window.start_minute > 59
        || window.end_minute < 0
        || window.end_minute > 59
      ) {
        push("nodes", `节点 ${node.id} 额外运行时间段限制数值不合法`);
      }
      if (
        Number.isInteger(window.start_hour)
        && Number.isInteger(window.start_minute)
        && Number.isInteger(window.end_hour)
        && Number.isInteger(window.end_minute)
        && window.end_hour * 60 + window.end_minute <= window.start_hour * 60 + window.start_minute
      ) {
        push("nodes", `节点 ${node.id} 额外运行时间段限制结束必须晚于开始`);
      }
      if (window.date != null && !isDateInputValue(window.date)) {
        push("nodes", `节点 ${node.id} 额外运行时间段限制日期不合法`);
      }
    }
  }

  const planNames = new Set<string>();
  for (const plan of config.scheduler.plans) {
    if (!identifierOk(plan.id)) push("scheduler", `运行计划 id 不合法：${plan.id}`);
    if (!plan.name.trim()) push("scheduler", `运行计划 ${plan.id} 名称不能为空`);
    if (planNames.has(plan.name.trim())) push("scheduler", `运行计划名称不能重复：${plan.name}`);
    planNames.add(plan.name.trim());
    for (const window of plan.schedule) {
      if (!hhmmOk(window.start) || !hhmmOk(window.end)) push("scheduler", `运行计划 ${plan.name} 的时间必须是 HH:MM`);
      if (hhmmOk(window.start) && hhmmOk(window.end) && window.end <= window.start) push("scheduler", `运行计划 ${plan.name} 的结束时间必须晚于开始时间`);
      if (!config.scheduler.modes.some((mode) => mode.id === window.mode_id)) push("scheduler", `运行计划 ${plan.name} 引用了不存在的模式 ${window.mode_id}`);
    }
  }

  const modeIds = new Set<string>();
  const modeNames = new Set<string>();
  const activeTaskErrors: string[] = [];
  for (const mode of config.scheduler.modes) {
    if (!identifierOk(mode.id)) push("scheduler", `模式 id 不合法：${mode.id}`);
    if (modeIds.has(mode.id)) push("scheduler", `模式 id 不能重复：${mode.id}`);
    modeIds.add(mode.id);
    if (!mode.name.trim()) push("scheduler", `模式 ${mode.id} 名称不能为空`);
    if (modeNames.has(mode.name.trim())) push("scheduler", `模式名称不能重复：${mode.name}`);
    modeNames.add(mode.name.trim());
    if (!Array.isArray(mode.sequence) || mode.sequence.length === 0) push("scheduler", `模式 ${mode.id} 至少需要一个 cycle`);
    const cycles = new Set<number>();
    for (const step of mode.sequence) {
      if (!Number.isInteger(step.cycle) || step.cycle < 1) push("scheduler", `模式 ${mode.id} 的 cycle 必须是正整数`);
      if (cycles.has(step.cycle)) push("scheduler", `模式 ${mode.id} 有重复 cycle ${step.cycle}`);
      cycles.add(step.cycle);
      if (!priorities.includes(step.priority)) push("scheduler", `模式 ${mode.id} 的优先级不合法：${step.priority}`);
      if (typeof step.require_success !== "boolean") push("scheduler", `模式 ${mode.id} 的 require_success 必须是布尔值`);
      if (!Number.isInteger(step.death_minutes) || step.death_minutes < 1) push("scheduler", `模式 ${mode.id} 的运行分钟必须大于 0`);
      runActiveTaskValidation(activeTaskErrors, mode.id, step);
    }
  }
  for (const msg of activeTaskErrors) push("scheduler", msg);

  for (const [key, value] of Object.entries(config.hash_list)) {
    if (!identifierOk(key)) push("recognition", `hash key 不合法：${key}`);
    if (!/^[01]{64}$/.test(value)) push("recognition", `${key} 必须是 64 位 0/1 hash`);
  }
  for (const [key, coords] of Object.entries(config.click_targets)) {
    if (!identifierOk(key)) push("recognition", `点击坐标 key 不合法：${key}`);
    if (!Array.isArray(coords) || coords.length !== 2 || coords.some((item) => !Number.isInteger(item) || item < 0)) {
      push("recognition", `${key} 必须是 [x, y] 两个非负整数`);
    }
  }
  if (!config.click_targets.tili_gift) push("recognition", "click_targets.tili_gift 必须保留");
  if (!config.screenshot_detection || typeof config.screenshot_detection !== "object") {
    push("recognition", "screenshot_detection 配置缺失");
    return errors;
  }
  const regionIds = new Set(Object.keys(config.screenshot_detection.regions ?? {}));
  for (const [regionId, coords] of Object.entries(config.screenshot_detection.regions ?? {})) {
    if (!identifierOk(regionId)) push("recognition", `截图区域 id 不合法：${regionId}`);
    if (!Array.isArray(coords) || coords.length !== 4 || coords.some((item) => !Number.isInteger(item) || item < 0)) {
      push("recognition", `截图区域 ${regionId} 必须是 [x0,y0,x1,y1] 四个非负整数`);
    } else if (coords[2] <= coords[0] || coords[3] <= coords[1]) {
      push("recognition", `截图区域 ${regionId} 必须满足 x1>x0 且 y1>y0`);
    }
  }
  const ruleIds = new Set<string>();
  for (const rule of config.screenshot_detection.rules ?? []) {
    if (!identifierOk(rule.id)) push("recognition", `检测规则 id 不合法：${rule.id}`);
    if (ruleIds.has(rule.id)) push("recognition", `检测规则 id 重复：${rule.id}`);
    ruleIds.add(rule.id);
    if (typeof rule.enabled !== "boolean") push("recognition", `检测规则 ${rule.id} 的 enabled 必须是布尔值`);
    if (typeof rule.stop_on_match !== "boolean") push("recognition", `检测规则 ${rule.id} 的 stop_on_match 必须是布尔值`);
    if (!Array.isArray(rule.conditions) || rule.conditions.length === 0) push("recognition", `检测规则 ${rule.id} 至少需要一个条件`);
    if (!DETECTION_ACTIONS.includes(rule.action.type)) push("recognition", `检测规则 ${rule.id} 的动作不合法：${rule.action.type}`);
    if (rule.action.type === "click" && (!rule.action.target || !config.click_targets[rule.action.target])) {
      push("recognition", `检测规则 ${rule.id} 引用了不存在的点击坐标 ${rule.action.target ?? ""}`);
    }
    if (rule.action.type === "warn" && (!Number.isInteger(rule.action.amount) || (rule.action.amount ?? 0) < 1)) {
      push("recognition", `检测规则 ${rule.id} 的警告次数必须大于 0`);
    }
    for (const condition of rule.conditions ?? []) {
      if (!["hash_match", "image_distance"].includes(condition.type)) push("recognition", `检测规则 ${rule.id} 的条件类型不合法：${condition.type}`);
      if (!condition.region || !regionIds.has(condition.region)) push("recognition", `检测规则 ${rule.id} 引用了不存在的截图区域 ${condition.region}`);
      if (condition.min_distance === undefined && condition.max_distance === undefined) push("recognition", `检测规则 ${rule.id} 的条件至少要设置一个距离阈值`);
      if (condition.min_distance !== undefined && (!Number.isInteger(condition.min_distance) || condition.min_distance < 0)) push("recognition", `检测规则 ${rule.id} 的 min_distance 不合法`);
      if (condition.max_distance !== undefined && (!Number.isInteger(condition.max_distance) || condition.max_distance < 0)) push("recognition", `检测规则 ${rule.id} 的 max_distance 不合法`);
      if (condition.min_distance !== undefined && condition.max_distance !== undefined && condition.min_distance > condition.max_distance) push("recognition", `检测规则 ${rule.id} 的 min_distance 不能大于 max_distance`);
      if (condition.type === "hash_match") {
        if (!["before", "now"].includes(condition.image ?? "")) push("recognition", `检测规则 ${rule.id} 的 hash_match image 必须是 before 或 now`);
        if (!Array.isArray(condition.hashes) || condition.hashes.length === 0) push("recognition", `检测规则 ${rule.id} 的 hash_match 至少需要一个 Hash key`);
        for (const hashKey of condition.hashes ?? []) {
          if (!config.hash_list[hashKey]) push("recognition", `检测规则 ${rule.id} 引用了不存在的 Hash ${hashKey}`);
        }
      }
    }
  }
  const notificationErrors: string[] = [];
  validateNotificationSettings(notificationErrors, config);
  for (const msg of notificationErrors) push("notifications", msg);
  if (config.proxy) {
    for (const msg of validateProxySettings(
      normalizeProxySettings(config.proxy),
      config.cores,
      options?.savedProxy,
      options?.proxyReferences,
    )) {
      push("proxy", msg);
    }
  }
  return errors;
}

export function validateSettingsDraft(
  config: AppSettingsConfig,
  priorities: string[],
  options?: {
    savedProxy?: ProxySettingsConfig | null;
    proxyReferences?: ProxyReferences | null;
  },
): string[] {
  return validateSettingsDraftDetailed(config, priorities, options).map((item) => item.message);
}

export function validatePreviewImageSettings(consoleSettings: AppSettingsConfig["console"]): string[] {
  const errors: string[] = [];
  const qualities: Array<[number, string]> = [
    [consoleSettings.preview_jpeg_quality, "大图 JPG 质量"],
    [consoleSettings.preview_thumbnail_jpeg_quality, "缩略图 JPG 质量"],
    [consoleSettings.preview_live_jpeg_quality, "直播图 JPG 质量"],
  ];
  for (const [value, label] of qualities) {
    if (!Number.isInteger(value) || value < 1 || value > 100) {
      errors.push(`${label} 必须是 1 到 100 的整数`);
    }
  }

  const largeMaxEdge = consoleSettings.preview_large_max_edge;
  const thumbnailMaxEdge = consoleSettings.preview_thumbnail_max_edge;
  const liveMaxEdge = consoleSettings.preview_live_max_edge;
  if (!Number.isInteger(largeMaxEdge) || largeMaxEdge < 0) {
    errors.push("大图最长边必须是非负整数");
  }
  if (!Number.isInteger(thumbnailMaxEdge) || thumbnailMaxEdge < 1) {
    errors.push("缩略图最长边必须是正整数");
  }
  if (!Number.isInteger(liveMaxEdge) || liveMaxEdge < 1) {
    errors.push("直播图最长边必须是正整数");
  }
  if (
    Number.isInteger(largeMaxEdge)
    && largeMaxEdge > 0
    && Number.isInteger(thumbnailMaxEdge)
    && thumbnailMaxEdge > largeMaxEdge
  ) {
    errors.push("缩略图最长边不能大于大图最长边");
  }
  return errors;
}

export function validateScriptTraceSettings(consoleSettings: AppSettingsConfig["console"]): string[] {
  const errors: string[] = [];
  const boolFields: Array<[boolean | undefined, string]> = [
    [consoleSettings.script_trace_abnormal_enabled, "异常 / 卡死留档开关"],
    [consoleSettings.script_trace_completed_enabled, "正常跑完留档开关"],
  ];
  for (const [value, label] of boolFields) {
    if (value !== undefined && typeof value !== "boolean") {
      errors.push(`${label} 必须是布尔值`);
    }
  }
  const intFields: Array<[number | undefined, string]> = [
    [consoleSettings.script_trace_abnormal_retention_days, "异常 / 卡死留档保留天数"],
    [consoleSettings.script_trace_abnormal_max_mb, "异常 / 卡死留档最大占用（MB）"],
    [consoleSettings.script_trace_completed_retention_days, "正常跑完留档滚动保留天数"],
    [consoleSettings.script_trace_completed_max_mb, "正常跑完留档最大占用（MB）"],
  ];
  for (const [value, label] of intFields) {
    if (value !== undefined && (!Number.isInteger(value) || value < 1)) {
      errors.push(`${label} 必须是 >= 1 的整数`);
    }
  }
  const kbFields: Array<[number | undefined, string]> = [
    [consoleSettings.script_trace_capture_max_kb, "单份自动留档上限（KB）"],
    [consoleSettings.script_trace_live_max_kb, "实时抓取上限（KB）"],
  ];
  for (const [value, label] of kbFields) {
    if (value !== undefined && (!Number.isInteger(value) || value < 64 || value > 4096)) {
      errors.push(`${label} 必须是 64 到 4096 之间的整数`);
    }
  }
  return errors;
}

export function runActiveTaskValidation(
  errors: string[],
  modeId: string,
  step: SchedulerModeConfig["sequence"][number],
) {
  const tasks = step.active_tasks ?? [];
  const taskIds = new Set<string>();
  for (const task of tasks) {
    if (!identifierOk(task.id)) errors.push(`模式 ${modeId} 第 ${step.cycle} 轮主动任务 id 不合法：${task.id}`);
    if (taskIds.has(task.id)) errors.push(`模式 ${modeId} 第 ${step.cycle} 轮主动任务 id 不能重复：${task.id}`);
    taskIds.add(task.id);
    if (!task.name.trim()) errors.push(`模式 ${modeId} 第 ${step.cycle} 轮主动任务名称不能为空`);
    if (typeof task.enabled !== "boolean") errors.push(`主动任务 ${task.id} 的 enabled 必须是布尔值`);
    if (!Number.isInteger(task.start_after_seconds) || task.start_after_seconds < 0) errors.push(`主动任务 ${task.id} 的启动后秒数必须是非负整数`);
    if (!Array.isArray(task.steps) || task.steps.length === 0) errors.push(`主动任务 ${task.id} 至少需要一个步骤`);
    let elapsed = task.start_after_seconds;
    let executableSteps = 0;
    for (const taskStep of task.steps ?? []) {
      if (taskStep.type === "launch_app") {
        executableSteps += 1;
        if (!taskStep.package_name?.trim()) errors.push(`主动任务 ${task.id} 的启动APP包名不能为空`);
        if (/[\s"']/.test(taskStep.package_name ?? "")) errors.push(`主动任务 ${task.id} 的启动APP包名不能包含空格或引号`);
        if (taskStep.activity && /[\s"']/.test(taskStep.activity)) errors.push(`主动任务 ${task.id} 的 Activity 不能包含空格或引号`);
      } else if (taskStep.type === "wait") {
        if (!Number.isInteger(taskStep.seconds) || (taskStep.seconds ?? 0) < 1) errors.push(`主动任务 ${task.id} 的等待秒数必须大于 0`);
        elapsed += taskStep.seconds ?? 0;
      } else if (taskStep.type === "tap") {
        executableSteps += 1;
        if (!Number.isInteger(taskStep.x) || (taskStep.x ?? -1) < 0) errors.push(`主动任务 ${task.id} 的点击 X 必须是非负整数`);
        if (!Number.isInteger(taskStep.y) || (taskStep.y ?? -1) < 0) errors.push(`主动任务 ${task.id} 的点击 Y 必须是非负整数`);
      } else {
        errors.push(`主动任务 ${task.id} 的步骤类型不合法：${taskStep.type}`);
      }
    }
    if (executableSteps === 0) errors.push(`主动任务 ${task.id} 至少需要启动APP或点击步骤`);
    if (Number.isInteger(step.death_minutes) && elapsed >= step.death_minutes * 60) {
      errors.push(`主动任务 ${task.id} 的执行时间必须早于本轮超时分钟`);
    }
  }
}

export function moveArrayItem<T>(items: T[], from: number, to: number): T[] {
  const next = [...items];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

export function extractErrorMessage(err: unknown): string {
  if (!(err instanceof Error)) return "保存设置失败";
  try {
    const parsed = JSON.parse(err.message) as { detail?: unknown };
    if (typeof parsed.detail === "string") return parsed.detail;
    if (parsed.detail && typeof parsed.detail === "object" && "message" in parsed.detail) {
      return String((parsed.detail as { message: unknown }).message);
    }
    return JSON.stringify(parsed.detail ?? parsed);
  } catch {
    return err.message || "保存设置失败";
  }
}

function schedulerReferences(
  scheduler: Pick<SchedulerConfig, "modes" | "plans">,
  nodes: NodeConfig[],
): SchedulerConfig["references"] {
  const modeRefs: SchedulerConfig["references"]["modes"] = {};
  const planRefs: Record<string, string[]> = {};
  for (const node of nodes) {
    if (!node.plan_id) continue;
    planRefs[node.plan_id] = [...(planRefs[node.plan_id] ?? []), `${node.core_id || "default"}:${node.node_id ?? node.id}`];
  }
  for (const plan of scheduler.plans) {
    planRefs[plan.id] = planRefs[plan.id] ?? [];
    for (const window of plan.schedule) {
      modeRefs[window.mode_id] = [
        ...(modeRefs[window.mode_id] ?? []),
        {
          group_id: plan.id,
          group_name: plan.name,
          plan_id: plan.id,
          plan_name: plan.name,
          mode_id: window.mode_id,
          start: window.start,
          end: window.end,
        },
      ];
    }
  }
  return { modes: modeRefs, groups: planRefs, plans: planRefs };
}

function identifierOk(value: string): boolean {
  return /^[A-Za-z][A-Za-z0-9_]*$/.test(value);
}

function hhmmOk(value: string): boolean {
  return /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value);
}

function validateNotificationSettings(errors: string[], config: AppSettingsConfig) {
  const notifications = config.notifications;
  if (!notifications || typeof notifications !== "object") {
    errors.push("notifications 配置缺失");
    return;
  }
  const email = notifications.email;
  if (!email || typeof email !== "object") {
    errors.push("SMTP 配置缺失");
    return;
  }
  if (email.enabled) {
    if (!email.host.trim()) errors.push("SMTP host 不能为空");
    if (!Number.isInteger(email.port) || email.port < 1) errors.push("SMTP port 必须 >= 1");
    if (!email.from_email.trim()) errors.push("SMTP from_email 不能为空");
    if (email.from_email && !emailAddressOk(email.from_email)) errors.push("SMTP from_email 格式不合法");
  } else if (email.from_email && !emailAddressOk(email.from_email)) {
    errors.push("SMTP from_email 格式不合法");
  }
  if (!Number.isInteger(email.timeout_seconds) || email.timeout_seconds < 1) {
    errors.push("SMTP timeout_seconds 必须 >= 1");
  }

  for (const recipient of notifications.defaults.recipients ?? []) {
    if (!emailAddressOk(recipient)) {
      errors.push(`默认收件人格式不合法：${recipient}`);
    }
  }

  const policyIds = new Set<string>();
  const policyNames = new Set<string>();
  for (const policy of notifications.policies ?? []) {
    if (!policy.id.trim()) {
      errors.push("通知规则 id 不能为空");
    } else if (policyIds.has(policy.id.trim())) {
      errors.push(`通知规则 id 不能重复：${policy.id}`);
    } else {
      policyIds.add(policy.id.trim());
    }
    if (!policy.name.trim()) {
      errors.push(`通知规则 ${policy.id || "未命名"} 名称不能为空`);
    } else if (policyNames.has(policy.name.trim())) {
      errors.push(`通知规则名称不能重复：${policy.name}`);
    } else {
      policyNames.add(policy.name.trim());
    }
    for (const recipient of policy.recipients ?? []) {
      if (!emailAddressOk(recipient)) {
        errors.push(`通知规则 ${policy.id} 收件人格式不合法：${recipient}`);
      }
    }

    if (policy.kind === "alert") {
      if (!Number.isInteger(policy.cooldown_minutes) || policy.cooldown_minutes < 0) {
        errors.push(`通知规则 ${policy.id} 的 cooldown_minutes 必须 >= 0`);
      }
      const trigger = policy.trigger;
      if (trigger.type === "proxy_anomaly") {
        if (policy.scope.type !== "global" && policy.scope.type !== "core") {
          errors.push(`通知规则 ${policy.id} 的 proxy_anomaly 只能用于全局或核心作用域`);
        }
        const conditions = Array.isArray(trigger.conditions) ? trigger.conditions : [];
        if (conditions.length === 0) {
          errors.push(`通知规则 ${policy.id} 至少需要选择一个代理异常条件`);
        } else {
          const invalidConditions = conditions.filter((item) => !PROXY_ANOMALY_CONDITION_SET.has(item));
          if (invalidConditions.length > 0) {
            errors.push(`通知规则 ${policy.id} 包含不支持的代理异常条件：${invalidConditions.join(", ")}`);
          }
        }
      } else {
        if (!("window_minutes" in trigger) || !Number.isInteger(trigger.window_minutes) || trigger.window_minutes < 1) {
          errors.push(`通知规则 ${policy.id} 的 window_minutes 必须 > 0`);
        }
        if (!("threshold" in trigger) || !Number.isInteger(trigger.threshold) || trigger.threshold < 1) {
          errors.push(`通知规则 ${policy.id} 的 threshold 必须 >= 1`);
        }
        if (trigger.type === "rolling_node_reboots" && policy.scope.type !== "node") {
          errors.push(`通知规则 ${policy.id} 的 rolling_node_reboots 只能用于节点作用域`);
        }
        if ((trigger.type === "rolling_total_reboots" || trigger.type === "rolling_abnormal_nodes") && policy.scope.type === "node") {
          errors.push(`通知规则 ${policy.id} 的 ${trigger.type} 只能用于全局或核心作用域`);
        }
        if (trigger.type === "rolling_abnormal_nodes") {
          if (!Array.isArray(trigger.severities) || trigger.severities.length === 0) {
            errors.push(`通知规则 ${policy.id} 的 severities 不能为空`);
          }
        }
      }
    }

    if (policy.kind === "report") {
      if (policy.scope.type === "node") {
        errors.push(`通知规则 ${policy.id} 的 daily_report 只能用于全局或核心作用域`);
      }
      if (policy.trigger.type !== "daily_report") {
        errors.push(`通知规则 ${policy.id} 的日报触发器必须是 daily_report`);
      }
      if (!hhmmOk(policy.trigger.send_time)) {
        errors.push(`通知规则 ${policy.id} 的 send_time 必须是合法 HH:MM`);
      }
    }
  }
}

function emailAddressOk(value: string): boolean {
  return /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(value.trim());
}

export type SettingsDiffEntry = {
  key: string;
  label: string;
  before: string;
  after: string;
};

function formatDiffScalar(value: unknown): string {
  if (value === null || value === undefined || value === "") return "空";
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  if (typeof value === "string" || typeof value === "number") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

const CORE_OPS_SCALAR_DIFF_LABELS: ReadonlyArray<[string, string]> = [
  ["vm_config_guard_enabled", "启动前配置守护（严格模式）"],
  ["memory_pressure_patrol_enabled", "巡检顺带内存压力预警"],
  ["headless_shared_system_vmdk_enabled", "纯无头共享只读系统盘（system.vmdk）"],
  ["runtime_detection_mode", "运行协同模式"],
  ["graceful_shutdown_enabled", "优雅退场"],
  ["launch_mode", "启动形态"],
  ["hide_window_enabled", "隐身窗口"],
  ["maintenance_concurrency", "维护并发上限"],
  ["toolkit_dir", "工具包目录"],
];

const CORE_PERF_DIFF_LABELS: ReadonlyArray<[string, string]> = [
  ["enabled", "性能优化模式"],
  ["etc_to_bc", "ETC 转 BC 纹理"],
  ["downsample_format", "降采样格式"],
  ["skip_minimized_present", "最小化跳过 Present"],
  ["tune_running", "运行中异步调优"],
  ["allow_third_party_layers", "允许第三方 Vulkan 层"],
  ["affinity_mode", "运行中亲和模式"],
  ["hidden_active_fps", "隐藏态活跃帧率"],
  ["hidden_idle_fps", "隐藏态静置帧率"],
  ["hidden_idle_delay_ms", "隐藏态静置延时"],
];

const CORE_BOOT_FLOW_DIFF_LABELS: ReadonlyArray<[string, string]> = [
  ["mode", "开机启动流程模式"],
  ["guest_memory_trim_enabled", "开机 ROOT 内存轻量化"],
  ["proxy_enabled", "托管开机启用代理"],
  ["proxy_connect_mode", "代理连接方式"],
  ["proxy_verify_vpn", "校验 tun0 在线"],
  ["executor_enabled", "托管开机启用执行器"],
  ["game_wait_mode", "游戏就绪判定方式"],
  ["game_wait_seconds", "游戏定时等待秒数"],
  ["script_trigger_mode", "脚本触发方式"],
  ["script_auto_confirm_ui", "自动确认脚本弹窗"],
];

const CORE_OPS_DIFF_LABEL_MAP = new Map<string, string>([
  ...CORE_OPS_SCALAR_DIFF_LABELS.map(([key, label]): [string, string] => [`ops.${key}`, label]),
  ...CORE_PERF_DIFF_LABELS.map(([key, label]): [string, string] => [`ops.performance_mode.${key}`, `性能模式 · ${label}`]),
  ...CORE_BOOT_FLOW_DIFF_LABELS.map(([key, label]): [string, string] => [`ops.boot_flow.${key}`, `托管开机 · ${label}`]),
]);

const RUNTIME_DIFF_LABEL_MAP = new Map<string, string>([
  ["runtime.max_running_nodes", "运行参数 · 日常挂机上限"],
  ["runtime.max_total_running_nodes", "运行参数 · 全部节点总上限（含维护）"],
  ["runtime.patch_death_extra_minutes", "运行参数 · 补丁额外超时（分钟）"],
  ["runtime.max_auto_reboots_per_run", "运行参数 · 单轮自动重启上限（次）"],
  ["runtime.host_memory_guard_min_avail_mib", "运行参数 · 内存护栏触发阈值（MiB）"],
  ["runtime.host_memory_guard_resume_hysteresis_mib", "运行参数 · 内存护栏恢复迟滞（MiB）"],
  ["runtime.host_memory_guard_per_vm_reserve_mib", "运行参数 · 单台启动预留预算（MiB）"],
]);

const CONSOLE_DIFF_LABEL_MAP = new Map<string, string>([
  ["console.script_trace_abnormal_enabled", "控制台 · 异常 / 卡死脚本日志留档"],
  ["console.script_trace_abnormal_retention_days", "控制台 · 异常脚本日志保留天数"],
  ["console.script_trace_abnormal_max_mb", "控制台 · 异常脚本日志最大体积（MB）"],
  ["console.script_trace_completed_enabled", "控制台 · 正常跑完脚本日志留档"],
  ["console.script_trace_completed_retention_days", "控制台 · 正常脚本日志滚动保留天数"],
  ["console.script_trace_completed_max_mb", "控制台 · 正常脚本日志最大体积（MB）"],
  ["console.script_trace_capture_max_kb", "控制台 · 单份自动留档上限（KB）"],
  ["console.script_trace_live_max_kb", "控制台 · 实时抓取上限（KB）"],
]);

export function formatSettingsDiffPathLabel(path: string): string {
  const runtimeLabel = RUNTIME_DIFF_LABEL_MAP.get(path);
  if (runtimeLabel) return runtimeLabel;
  const consoleLabel = CONSOLE_DIFF_LABEL_MAP.get(path);
  if (consoleLabel) return consoleLabel;
  const dottedCoreOps = /^cores\.([^.]+)\.(ops\..+)$/.exec(path);
  if (dottedCoreOps) {
    const label = CORE_OPS_DIFF_LABEL_MAP.get(dottedCoreOps[2]);
    if (label) return `核心 ${dottedCoreOps[1]} · ${label}`;
  }
  const indexedCoreOps = /^cores\[(\d+)\]\.(ops\..+)$/.exec(path);
  if (indexedCoreOps) {
    const label = CORE_OPS_DIFF_LABEL_MAP.get(indexedCoreOps[2]);
    if (label) return `核心 #${Number(indexedCoreOps[1]) + 1} · ${label}`;
  }
  return path;
}

function diffRecordFields(
  entries: SettingsDiffEntry[],
  coreId: string,
  prefix: string,
  beforeObj: Record<string, unknown>,
  afterObj: Record<string, unknown>,
  fields: ReadonlyArray<[string, string]>,
  labelPrefix = "",
): Set<string> {
  const handled = new Set<string>();
  for (const [key, label] of fields) {
    handled.add(key);
    const bVal = beforeObj[key];
    const aVal = afterObj[key];
    if (JSON.stringify(bVal) === JSON.stringify(aVal)) continue;
    entries.push({
      key: `cores.${coreId}.${prefix}.${key}`,
      label: `核心 ${coreId} · ${labelPrefix}${label}`,
      before: formatDiffScalar(bVal),
      after: formatDiffScalar(aVal),
    });
  }
  return handled;
}

function stripHandledKeys(obj: Record<string, unknown>, handled: ReadonlySet<string>): Record<string, unknown> {
  const rest: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(obj)) {
    if (!handled.has(key)) rest[key] = value;
  }
  return rest;
}

export function formatSettingsDiffEntries(
  changes: ReadonlyArray<{ path: string; before: unknown; after: unknown }>,
): SettingsDiffEntry[] {
  const entries: SettingsDiffEntry[] = [];
  for (const change of changes) {
    if (change.path === "cores" && Array.isArray(change.before) && Array.isArray(change.after)) {
      const beforeById = new Map<string, Record<string, unknown>>();
      const afterById = new Map<string, Record<string, unknown>>();
      for (const item of change.before) {
        if (isPlainRecord(item) && typeof item.id === "string") beforeById.set(item.id, item);
      }
      for (const item of change.after) {
        if (isPlainRecord(item) && typeof item.id === "string") afterById.set(item.id, item);
      }
      const sameCoreSet = beforeById.size === afterById.size && beforeById.size > 0;
      const expandedEntries: SettingsDiffEntry[] = [];
      let hasOtherCoreChange = !sameCoreSet;
      for (const [id, afterCore] of afterById) {
        const beforeCore = beforeById.get(id);
        if (!beforeCore) {
          hasOtherCoreChange = true;
          continue;
        }
        const beforeOps = isPlainRecord(beforeCore.ops) ? beforeCore.ops : {};
        const afterOps = isPlainRecord(afterCore.ops) ? afterCore.ops : {};

        const handledOps = diffRecordFields(
          expandedEntries,
          id,
          "ops",
          beforeOps,
          afterOps,
          CORE_OPS_SCALAR_DIFF_LABELS,
        );

        const beforePerf = isPlainRecord(beforeOps.performance_mode) ? beforeOps.performance_mode : {};
        const afterPerf = isPlainRecord(afterOps.performance_mode) ? afterOps.performance_mode : {};
        const handledPerf = diffRecordFields(
          expandedEntries,
          id,
          "ops.performance_mode",
          beforePerf,
          afterPerf,
          CORE_PERF_DIFF_LABELS,
          "性能模式 · ",
        );

        const beforeBoot = isPlainRecord(beforeOps.boot_flow) ? beforeOps.boot_flow : {};
        const afterBoot = isPlainRecord(afterOps.boot_flow) ? afterOps.boot_flow : {};
        const handledBoot = diffRecordFields(
          expandedEntries,
          id,
          "ops.boot_flow",
          beforeBoot,
          afterBoot,
          CORE_BOOT_FLOW_DIFF_LABELS,
          "托管开机 · ",
        );

        // Also surface any other changed boot_flow fields not in the label list.
        for (const key of new Set([...Object.keys(beforeBoot), ...Object.keys(afterBoot)])) {
          if (handledBoot.has(key)) continue;
          const bVal = beforeBoot[key];
          const aVal = afterBoot[key];
          if (JSON.stringify(bVal) === JSON.stringify(aVal)) continue;
          expandedEntries.push({
            key: `cores.${id}.ops.boot_flow.${key}`,
            label: `核心 ${id} · 托管开机 · ${key}`,
            before: formatDiffScalar(bVal),
            after: formatDiffScalar(aVal),
          });
          handledBoot.add(key);
        }

        const strippedBeforeOps = stripHandledKeys(beforeOps, new Set([...handledOps, "performance_mode", "boot_flow"]));
        const strippedAfterOps = stripHandledKeys(afterOps, new Set([...handledOps, "performance_mode", "boot_flow"]));
        const strippedBeforePerf = stripHandledKeys(beforePerf, handledPerf);
        const strippedAfterPerf = stripHandledKeys(afterPerf, handledPerf);
        const strippedBeforeBoot = stripHandledKeys(beforeBoot, handledBoot);
        const strippedAfterBoot = stripHandledKeys(afterBoot, handledBoot);
        const strippedBeforeCore = {
          ...beforeCore,
          ops: {
            ...strippedBeforeOps,
            ...(Object.keys(strippedBeforePerf).length > 0 ? { performance_mode: strippedBeforePerf } : {}),
            ...(Object.keys(strippedBeforeBoot).length > 0 ? { boot_flow: strippedBeforeBoot } : {}),
          },
        };
        const strippedAfterCore = {
          ...afterCore,
          ops: {
            ...strippedAfterOps,
            ...(Object.keys(strippedAfterPerf).length > 0 ? { performance_mode: strippedAfterPerf } : {}),
            ...(Object.keys(strippedAfterBoot).length > 0 ? { boot_flow: strippedAfterBoot } : {}),
          },
        };
        if (JSON.stringify(strippedBeforeCore) !== JSON.stringify(strippedAfterCore)) {
          hasOtherCoreChange = true;
        }
      }
      if (expandedEntries.length > 0) {
        entries.push(...expandedEntries);
        if (!hasOtherCoreChange) {
          continue;
        }
        entries.push({
          key: change.path,
          label: "cores（其余核心字段变更）",
          before: `${change.before.length} 个核心`,
          after: `${change.after.length} 个核心`,
        });
        continue;
      }
    }
    entries.push({
      key: change.path,
      label: formatSettingsDiffPathLabel(change.path),
      before: formatDiffScalar(change.before),
      after: formatDiffScalar(change.after),
    });
  }
  return entries;
}
