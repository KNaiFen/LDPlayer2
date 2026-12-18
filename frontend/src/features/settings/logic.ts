import type {
  AppSettingsConfig,
  NodeConfig,
  ProxyAnomalyCondition,
  ProxyReferences,
  ProxySettingsConfig,
  SchedulePlanConfig,
  SchedulerConfig,
  SchedulerModeConfig,
  SettingsConfigResponse,
} from "../../types";
import { isDateInputValue } from "../shared/date";
import { keepDraftRowKey } from "./draftRowKey";
import { clearProxyCredentialDraftFields, normalizeProxySettings, validateProxySettings } from "./proxyLogic";

export const RUNTIME_FIELDS: Array<{ key: keyof AppSettingsConfig["runtime"]; label: string; min: number }> = [
  { key: "max_running_nodes", label: "最大并发节点", min: 1 },
  { key: "screenshot_interval_seconds", label: "截图间隔（秒）", min: 1 },
  { key: "loop_interval_seconds", label: "主循环间隔（秒）", min: 1 },
  { key: "idle_reset_sleep_seconds", label: "空闲重置等待（秒）", min: 0 },
  { key: "adb_restart_sleep_seconds", label: "ADB 重启等待（秒）", min: 0 },
  { key: "patch_death_extra_minutes", label: "补丁额外超时（分钟）", min: 1 },
  { key: "cooldown_minutes", label: "成功冷却（分钟）", min: 0 },
  { key: "random_sleep_base_seconds", label: "随机等待基础（秒）", min: 0 },
  { key: "random_sleep_extra_seconds", label: "随机等待浮动（秒）", min: 0 },
  { key: "min_screenshot_bytes", label: "最小截图大小（字节）", min: 0 },
];

export const DETECTION_ACTIONS = ["quit_success", "reboot", "click", "warn", "ignore"];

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

function indexIdentifiedArray(items: unknown[]): Map<unknown, Record<string, unknown>> | null {
  const indexed = new Map<unknown, Record<string, unknown>>();
  for (const item of items) {
    if (!isPlainRecord(item)) return null;
    const key = Object.prototype.hasOwnProperty.call(item, "id")
      ? item.id
      : Object.prototype.hasOwnProperty.call(item, "slot_id")
        ? item.slot_id
        : undefined;
    if (key === undefined || indexed.has(key)) {
      return null;
    }
    indexed.set(key, item);
  }
  return indexed;
}

function rebaseIdentifiedArray(saved: unknown[], submitted: unknown[], current: unknown[]): unknown[] | null {
  const savedById = indexIdentifiedArray(saved);
  const submittedById = indexIdentifiedArray(submitted);
  const currentById = indexIdentifiedArray(current);
  if (!savedById || !submittedById || !currentById) return null;

  const rebasedById = new Map<unknown, unknown>();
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
    rebasedById.set(id, rebaseSavedValue(savedById.get(id)!, submittedItem, currentItem));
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
  const emittedIds = new Set<unknown>();
  const rebased: unknown[] = [];
  for (const id of orderedIds) {
    if (emittedIds.has(id) || !rebasedById.has(id)) continue;
    emittedIds.add(id);
    rebased.push(rebasedById.get(id));
  }
  return rebased;
}

function rebaseSavedValue(saved: unknown, submitted: unknown, current: unknown): unknown {
  if (plainValuesEqual(current, submitted)) return cloneRebaseValue(saved, current ?? null);
  if (Array.isArray(saved) && Array.isArray(submitted) && Array.isArray(current)) {
    return rebaseIdentifiedArray(saved, submitted, current) ?? cloneRebaseValue(current);
  }
  if (!isPlainRecord(saved) || !isPlainRecord(submitted) || !isPlainRecord(current)) {
    return cloneRebaseValue(current);
  }

  const rebased: Record<string, unknown> = { ...saved };
  const keys = new Set([...Object.keys(submitted), ...Object.keys(current)]);
  for (const key of keys) {
    const submittedHasKey = Object.prototype.hasOwnProperty.call(submitted, key);
    const currentHasKey = Object.prototype.hasOwnProperty.call(current, key);
    if (!currentHasKey) {
      if (submittedHasKey) delete rebased[key];
      continue;
    }
    if (!submittedHasKey) {
      rebased[key] = cloneRebaseValue(current[key]);
      continue;
    }
    const nextValue = rebaseSavedValue(saved[key], submitted[key], current[key]);
    if (nextValue === undefined) {
      delete rebased[key];
    } else {
      rebased[key] = nextValue;
    }
  }
  return keepDraftRowKey(current, rebased);
}

export function rebaseSettingsDraftAfterSave<T>(saved: T, submitted: T, current: T): T {
  return rebaseSavedValue(saved, submitted, current) as T;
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
  next.console.task_center_auto_run_on_backend_startup ??= false;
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

export function validateSettingsDraft(
  config: AppSettingsConfig,
  priorities: string[],
  options?: {
    savedProxy?: ProxySettingsConfig | null;
    proxyReferences?: ProxyReferences | null;
  },
): string[] {
  const errors: string[] = [];
  const requiredText: Array<[string, string]> = [
    [config.paths.dnconsole, "dnconsole 路径不能为空"],
    [config.paths.ldconsole, "ldconsole 路径不能为空"],
    [config.paths.ldexe, "ld.exe 路径不能为空"],
    [config.paths.adb, "adb 路径不能为空"],
    [config.paths.temp_folder, "临时截图目录不能为空"],
    [config.paths.output_folder, "输出目录不能为空"],
    [config.paths.temp_screenshots, "共享截图目录不能为空"],
    [config.console.auth_username, "登录用户名不能为空"],
    [config.console.metrics_db, "metrics_db 不能为空"],
    [config.console.frontend_dist, "frontend_dist 不能为空"],
  ];
  for (const [value, message] of requiredText) {
    if (!value.trim()) errors.push(message);
  }
  errors.push(...validatePreviewImageSettings(config.console));

  for (const field of RUNTIME_FIELDS) {
    if (!Number.isInteger(config.runtime[field.key]) || config.runtime[field.key] < field.min) {
      errors.push(`${field.label} 必须 >= ${field.min}`);
    }
  }
  for (const [key, value] of Object.entries(config.global_settings)) {
    if (!Number.isInteger(value) || (key === "fps" ? value < 1 : value < 0 || value > 1)) {
      errors.push(`${key} 数值不合法`);
    }
  }
  if (!Array.isArray(config.nodes) || config.nodes.length === 0) {
    errors.push("nodes 不能为空");
  }
  if (!Array.isArray(config.cores) || config.cores.length === 0) {
    errors.push("cores 不能为空");
  }
  const coreIds = new Set<string>();
  for (const core of config.cores) {
    if (!/^[A-Za-z][A-Za-z0-9_-]*$/.test(core.id)) errors.push(`core id 不合法：${core.id}`);
    if (coreIds.has(core.id)) errors.push(`core id 不能重复：${core.id}`);
    coreIds.add(core.id);
    if (!core.name.trim()) errors.push(`core ${core.id} 名称不能为空`);
    const token = (core.token ?? "").trim();
    if (!core.token_configured && !token) {
      errors.push(`core ${core.id} token 不能为空`);
    } else if (token && !CORE_TOKEN_PATTERN.test(token)) {
      errors.push(`core ${core.id} token 必须由至少 32 字节随机数据生成`);
    }
    for (const [key, value] of Object.entries(core.global_settings)) {
      if (!Number.isInteger(value) || (key === "fps" ? value < 1 : value < 0 || value > 1)) {
        errors.push(`core ${core.id} ${key} 数值不合法`);
      }
    }
  }
  const nodeKeys = config.nodes.map((node) => `${node.core_id || "default"}:${node.node_id ?? node.id}`);
  if (new Set(nodeKeys).size !== nodeKeys.length) {
    errors.push("节点核心 ID + 节点 ID 不能重复");
  }
  const planIds = new Set(config.scheduler.plans.map((plan) => plan.id));
  if (planIds.size !== config.scheduler.plans.length) errors.push("运行计划 id 不能重复");
  for (const node of config.nodes) {
    if (!node.core_id?.trim()) errors.push(`节点 ${node.id} 核心 ID 不能为空`);
    if (!Number.isInteger(node.node_id) || node.node_id < 1) errors.push(`节点 ID 不合法：${node.node_id}`);
    if (node.id !== node.node_id) errors.push(`节点 ${node.core_id}:${node.node_id} 的兼容 id 必须等于节点 ID`);
    if (!node.name.trim()) errors.push(`节点 ${node.id} 名称不能为空`);
    if (node.plan_id && !planIds.has(node.plan_id)) errors.push(`节点 ${node.id} 引用了不存在的运行计划 ${node.plan_id}`);
    if (typeof node.automation_enabled !== "boolean") errors.push(`节点 ${node.id} automation_enabled 必须是布尔值`);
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
        errors.push(`节点 ${node.id} 额外运行时间段限制数值不合法`);
      }
      if (
        Number.isInteger(window.start_hour)
        && Number.isInteger(window.start_minute)
        && Number.isInteger(window.end_hour)
        && Number.isInteger(window.end_minute)
        && window.end_hour * 60 + window.end_minute <= window.start_hour * 60 + window.start_minute
      ) {
        errors.push(`节点 ${node.id} 额外运行时间段限制结束必须晚于开始`);
      }
      if (window.date != null && !isDateInputValue(window.date)) {
        errors.push(`节点 ${node.id} 额外运行时间段限制日期不合法`);
      }
    }
  }

  const planNames = new Set<string>();
  for (const plan of config.scheduler.plans) {
    if (!identifierOk(plan.id)) errors.push(`运行计划 id 不合法：${plan.id}`);
    if (!plan.name.trim()) errors.push(`运行计划 ${plan.id} 名称不能为空`);
    if (planNames.has(plan.name.trim())) errors.push(`运行计划名称不能重复：${plan.name}`);
    planNames.add(plan.name.trim());
    for (const window of plan.schedule) {
      if (!hhmmOk(window.start) || !hhmmOk(window.end)) errors.push(`运行计划 ${plan.name} 的时间必须是 HH:MM`);
      if (hhmmOk(window.start) && hhmmOk(window.end) && window.end <= window.start) errors.push(`运行计划 ${plan.name} 的结束时间必须晚于开始时间`);
      if (!config.scheduler.modes.some((mode) => mode.id === window.mode_id)) errors.push(`运行计划 ${plan.name} 引用了不存在的模式 ${window.mode_id}`);
    }
  }

  const modeIds = new Set<string>();
  const modeNames = new Set<string>();
  for (const mode of config.scheduler.modes) {
    if (!identifierOk(mode.id)) errors.push(`模式 id 不合法：${mode.id}`);
    if (modeIds.has(mode.id)) errors.push(`模式 id 不能重复：${mode.id}`);
    modeIds.add(mode.id);
    if (!mode.name.trim()) errors.push(`模式 ${mode.id} 名称不能为空`);
    if (modeNames.has(mode.name.trim())) errors.push(`模式名称不能重复：${mode.name}`);
    modeNames.add(mode.name.trim());
    if (!Array.isArray(mode.sequence) || mode.sequence.length === 0) errors.push(`模式 ${mode.id} 至少需要一个 cycle`);
    const cycles = new Set<number>();
    for (const step of mode.sequence) {
      if (!Number.isInteger(step.cycle) || step.cycle < 1) errors.push(`模式 ${mode.id} 的 cycle 必须是正整数`);
      if (cycles.has(step.cycle)) errors.push(`模式 ${mode.id} 有重复 cycle ${step.cycle}`);
      cycles.add(step.cycle);
      if (!priorities.includes(step.priority)) errors.push(`模式 ${mode.id} 的优先级不合法：${step.priority}`);
      if (typeof step.require_success !== "boolean") errors.push(`模式 ${mode.id} 的 require_success 必须是布尔值`);
      if (!Number.isInteger(step.death_minutes) || step.death_minutes < 1) errors.push(`模式 ${mode.id} 的运行分钟必须大于 0`);
      runActiveTaskValidation(errors, mode.id, step);
    }
  }

  for (const [key, value] of Object.entries(config.hash_list)) {
    if (!identifierOk(key)) errors.push(`hash key 不合法：${key}`);
    if (!/^[01]{64}$/.test(value)) errors.push(`${key} 必须是 64 位 0/1 hash`);
  }
  for (const [key, coords] of Object.entries(config.click_targets)) {
    if (!identifierOk(key)) errors.push(`点击坐标 key 不合法：${key}`);
    if (!Array.isArray(coords) || coords.length !== 2 || coords.some((item) => !Number.isInteger(item) || item < 0)) {
      errors.push(`${key} 必须是 [x, y] 两个非负整数`);
    }
  }
  if (!config.click_targets.tili_gift) errors.push("click_targets.tili_gift 必须保留");
  if (!config.screenshot_detection || typeof config.screenshot_detection !== "object") {
    errors.push("screenshot_detection 配置缺失");
    return errors;
  }
  const regionIds = new Set(Object.keys(config.screenshot_detection.regions ?? {}));
  for (const [regionId, coords] of Object.entries(config.screenshot_detection.regions ?? {})) {
    if (!identifierOk(regionId)) errors.push(`截图区域 id 不合法：${regionId}`);
    if (!Array.isArray(coords) || coords.length !== 4 || coords.some((item) => !Number.isInteger(item) || item < 0)) {
      errors.push(`截图区域 ${regionId} 必须是 [x0,y0,x1,y1] 四个非负整数`);
    } else if (coords[2] <= coords[0] || coords[3] <= coords[1]) {
      errors.push(`截图区域 ${regionId} 必须满足 x1>x0 且 y1>y0`);
    }
  }
  const ruleIds = new Set<string>();
  for (const rule of config.screenshot_detection.rules ?? []) {
    if (!identifierOk(rule.id)) errors.push(`检测规则 id 不合法：${rule.id}`);
    if (ruleIds.has(rule.id)) errors.push(`检测规则 id 重复：${rule.id}`);
    ruleIds.add(rule.id);
    if (typeof rule.enabled !== "boolean") errors.push(`检测规则 ${rule.id} 的 enabled 必须是布尔值`);
    if (typeof rule.stop_on_match !== "boolean") errors.push(`检测规则 ${rule.id} 的 stop_on_match 必须是布尔值`);
    if (!Array.isArray(rule.conditions) || rule.conditions.length === 0) errors.push(`检测规则 ${rule.id} 至少需要一个条件`);
    if (!DETECTION_ACTIONS.includes(rule.action.type)) errors.push(`检测规则 ${rule.id} 的动作不合法：${rule.action.type}`);
    if (rule.action.type === "click" && (!rule.action.target || !config.click_targets[rule.action.target])) {
      errors.push(`检测规则 ${rule.id} 引用了不存在的点击坐标 ${rule.action.target ?? ""}`);
    }
    if (rule.action.type === "warn" && (!Number.isInteger(rule.action.amount) || (rule.action.amount ?? 0) < 1)) {
      errors.push(`检测规则 ${rule.id} 的警告次数必须大于 0`);
    }
    for (const condition of rule.conditions ?? []) {
      if (!["hash_match", "image_distance"].includes(condition.type)) errors.push(`检测规则 ${rule.id} 的条件类型不合法：${condition.type}`);
      if (!condition.region || !regionIds.has(condition.region)) errors.push(`检测规则 ${rule.id} 引用了不存在的截图区域 ${condition.region}`);
      if (condition.min_distance === undefined && condition.max_distance === undefined) errors.push(`检测规则 ${rule.id} 的条件至少要设置一个距离阈值`);
      if (condition.min_distance !== undefined && (!Number.isInteger(condition.min_distance) || condition.min_distance < 0)) errors.push(`检测规则 ${rule.id} 的 min_distance 不合法`);
      if (condition.max_distance !== undefined && (!Number.isInteger(condition.max_distance) || condition.max_distance < 0)) errors.push(`检测规则 ${rule.id} 的 max_distance 不合法`);
      if (condition.min_distance !== undefined && condition.max_distance !== undefined && condition.min_distance > condition.max_distance) errors.push(`检测规则 ${rule.id} 的 min_distance 不能大于 max_distance`);
      if (condition.type === "hash_match") {
        if (!["before", "now"].includes(condition.image ?? "")) errors.push(`检测规则 ${rule.id} 的 hash_match image 必须是 before 或 now`);
        if (!Array.isArray(condition.hashes) || condition.hashes.length === 0) errors.push(`检测规则 ${rule.id} 的 hash_match 至少需要一个 Hash key`);
        for (const hashKey of condition.hashes ?? []) {
          if (!config.hash_list[hashKey]) errors.push(`检测规则 ${rule.id} 引用了不存在的 Hash ${hashKey}`);
        }
      }
    }
  }
  validateNotificationSettings(errors, config);
  if (config.proxy) {
    errors.push(...validateProxySettings(
      normalizeProxySettings(config.proxy),
      config.cores,
      options?.savedProxy,
      options?.proxyReferences,
    ));
  }
  return errors;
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
    if (!node.automation_enabled || !node.plan_id) continue;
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
