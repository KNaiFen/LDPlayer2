import type { CrashSummary, DetectionEvent, NodeTimelineEvent, OperationalEvent } from "../../types";
import { formatDateTime } from "../../utils";
import { maskIpsInText } from "../shared/privacy";

export function sanitizeCrashModuleName(rawName: string): string {
  const trimmed = rawName.trim();
  if (!trimmed) return "";
  const parts = trimmed.split(/[\\/]+/).filter(Boolean);
  return parts.length > 0 ? parts[parts.length - 1] : trimmed;
}

function normalizeCountRecord(
  raw: unknown,
  sanitizeKey: (key: string) => string = (key) => key.trim(),
): Array<[string, number]> {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return [];
  const merged = new Map<string, number>();
  for (const [rawKey, rawValue] of Object.entries(raw as Record<string, unknown>)) {
    const key = sanitizeKey(rawKey);
    const count = typeof rawValue === "number"
      ? rawValue
      : typeof rawValue === "string" && rawValue.trim()
        ? Number(rawValue)
        : NaN;
    if (!key || !Number.isFinite(count) || count <= 0) continue;
    merged.set(key, (merged.get(key) ?? 0) + Math.round(count));
  }
  return Array.from(merged.entries()).sort((left, right) => (
    right[1] - left[1] || left[0].localeCompare(right[0])
  ));
}

export function extractCrashSummary(raw: unknown): CrashSummary | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const moduleEntries = normalizeCountRecord(record.modules, sanitizeCrashModuleName);
  const codeEntries = normalizeCountRecord(record.exception_codes);
  const rawHit = typeof record.hit_count === "number"
    ? record.hit_count
    : typeof record.hit_count === "string" && record.hit_count.trim()
      ? Number(record.hit_count)
      : NaN;
  const hitCount = Number.isFinite(rawHit) && rawHit >= 0
    ? Math.round(rawHit)
    : moduleEntries.reduce((sum, [, count]) => sum + count, 0);
  if (moduleEntries.length === 0 && codeEntries.length === 0 && hitCount <= 0) {
    return null;
  }
  return {
    hit_count: hitCount,
    modules: Object.fromEntries(moduleEntries),
    exception_codes: Object.fromEntries(codeEntries),
  };
}

export function formatCrashModulesSummary(
  modules: Record<string, number> | null | undefined,
  options: { maxItems?: number; separator?: string } = {},
): string {
  const entries = normalizeCountRecord(modules, sanitizeCrashModuleName);
  if (entries.length === 0) return "";
  const maxItems = Math.max(1, Math.floor(options.maxItems ?? 3));
  const separator = options.separator ?? "、";
  const head = entries.slice(0, maxItems).map(([name, count]) => `${name} ×${count}`).join(separator);
  return entries.length > maxItems ? `${head} 等 ${entries.length} 项` : head;
}

export function formatCrashExceptionCodesSummary(
  codes: Record<string, number> | null | undefined,
  options: { maxItems?: number; separator?: string } = {},
): string {
  const entries = normalizeCountRecord(codes);
  if (entries.length === 0) return "";
  const maxItems = Math.max(1, Math.floor(options.maxItems ?? 2));
  const separator = options.separator ?? ", ";
  const head = entries.slice(0, maxItems).map(([code]) => code).join(separator);
  return entries.length > maxItems ? `${head} 等 ${entries.length} 项` : head;
}

export function formatCrashSummaryText(
  summary: CrashSummary | null | undefined,
  options: {
    maxModules?: number;
    maxCodes?: number;
    separator?: string;
    includeExceptionCodes?: boolean;
    emptyText?: string;
  } = {},
): string {
  const normalized = extractCrashSummary(summary);
  const emptyText = options.emptyText ?? "";
  if (!normalized) return emptyText;
  const modulesText = formatCrashModulesSummary(normalized.modules, {
    maxItems: options.maxModules ?? 3,
    separator: options.separator ?? ", ",
  });
  const codesText = options.includeExceptionCodes !== false
    ? formatCrashExceptionCodesSummary(normalized.exception_codes, {
      maxItems: options.maxCodes ?? 2,
      separator: options.separator ?? ", ",
    })
    : "";
  if (modulesText && codesText) return `${modulesText} · ${codesText}`;
  if (modulesText) return modulesText;
  if (codesText) return codesText;
  if (normalized.hit_count > 0) return `命中 ${normalized.hit_count} 台原生崩溃`;
  return emptyText;
}

const OPERATIONAL_EVENT_TEMPLATES: Record<string, string> = {
  core_connected: "核心 {core} 已连接",
  core_connect: "核心 {core} 已连接",
  core_disconnect: "核心 {core} 已断开",
  task_center_start: "调度中心已启动",
  task_center_stop: "调度中心已停止",
  task_center_pause: "调度中心已暂停",
  task_center_resume: "调度中心已继续",
  task_center_auto_resume_after_backend_restart: "后端自动重启后已继续调度",
  task_center_auto_resume_on_backend_startup: "后端启动后已自动继续调度",
  task_center_auto_start_on_backend_startup: "后端启动后已自动启动调度",
  task_center_auto_run_preserved_paused_on_backend_startup: "后端启动后已保持人工暂停状态",
  task_center_auto_run_skipped_due_to_maintenance: "存在活跃维护任务，已跳过启动自动恢复调度",
  manual_launch: "手动启动节点 {node}",
  node_launch: "手动启动节点 {node}",
  node_launch_failed: "手动启动节点 {node} 失败",
  node_quit: "手动退出节点 {node}",
  node_quit_failed: "手动退出节点 {node} 失败",
  node_reboot: "手动重启节点 {node}",
  node_reboot_failed: "手动重启节点 {node} 失败",
  node_capture_request: "请求节点 {node} 截图",
  node_runtime_windows_saved: "节点 {node} 额外运行时间已保存",
  node_scheduler_launch: "调度请求启动节点 {node}",
  node_scheduler_launch_failed: "调度启动节点 {node} 失败",
  node_scheduler_relaunch: "调度请求补启动节点 {node}",
  node_scheduler_relaunch_failed: "调度补启动节点 {node} 失败",
  scheduler_timeout_stop: "调度请求超时停止节点 {node}",
  node_scheduler_timeout_stop: "调度请求超时停止节点 {node}",
  node_scheduler_timeout_stop_failed: "调度超时停止节点 {node} 失败",
  node_scheduler_stop_success: "调度请求正常停止节点 {node}",
  node_scheduler_stop_success_failed: "调度正常停止节点 {node} 失败",
  node_scheduler_policy_stop: "调度请求策略停止节点 {node}",
  node_scheduler_policy_stop_failed: "调度策略停止节点 {node} 失败",
  node_scheduler_maintenance_yield_stop: "节点 {node} 维护让位退场",
  node_scheduler_maintenance_yield_stop_failed: "节点 {node} 维护让位退场失败",
  node_scheduler_patch_stop: "调度请求补偿停止节点 {node}",
  node_scheduler_patch_stop_failed: "调度补偿停止节点 {node} 失败",
  node_scheduler_unexpected_running_quit: "调度请求退出异常运行节点 {node}",
  node_scheduler_unexpected_running_quit_failed: "调度退出异常运行节点 {node} 失败",
  node_scheduler_reboot: "调度请求重启节点 {node}",
  node_inspection_unavailable: "节点 {node} 画面采集失效，卡死检测不可用",
  node_inspection_recovered: "节点 {node} 画面采集恢复，卡死检测可用",
  node_scheduler_reboot_failed: "调度重启节点 {node} 失败",
  node_scheduler_click: "调度请求点击节点 {node}",
  node_scheduler_click_failed: "调度点击节点 {node} 失败",
  node_scheduler_active_task: "调度请求执行主动任务 {node}",
  node_scheduler_active_task_succeeded: "主动任务执行完成 {node}",
  node_scheduler_active_task_failed: "主动任务执行失败 {node}",
  config_scheduler_saved: "调度配置已保存",
  settings_saved: "设置已保存",
  config_settings_saved: "设置已保存",
  config_backup_restored: "配置备份已恢复",
  preview_recovered: "预览截图已恢复：{node}",
  preview_failed: "预览截图失败：{node}",
  preview_error: "预览截图失败：{node}",
  diagnostics_commands: "核心命令诊断已完成",
  proxy_gateway_error: "核心 {core} 代理网关异常",
  proxy_gateway_recovered: "核心 {core} 代理网关已恢复",
  proxy_gateway_offline: "核心 {core} 代理网关已离线",
  proxy_gateway_online: "核心 {core} 代理网关已上线",
  proxy_monitor_degraded: "核心 {core} 出口监控已降级",
  proxy_monitor_recovered: "核心 {core} 出口监控已恢复",
  proxy_egress_auto_disabled: "核心 {core} 出口 {egress} 已自动禁用",
  proxy_egress_auto_recovered: "核心 {core} 出口 {egress} 已自动恢复",
  proxy_egress_manual_disabled: "核心 {core} 出口 {egress} 已手工禁用",
  proxy_egress_manual_released: "核心 {core} 出口 {egress} 已解除禁用",
  proxy_ddns_failed: "核心 {core} DDNS 同步失败",
  proxy_ddns_recovered: "核心 {core} DDNS 同步已恢复",
  proxy_ddns_source_revoked: "已从 Receiver {receiver} 撤销 DDNS 来源 {source}",
  proxy_gateway_restart_requested: "核心 {core} 已请求热重启代理网关",
  node_config_guard_restored: "节点 {node} 配置已自动恢复",
  node_config_guard_blocked_unmanaged: "节点 {node} 启动被配置守护拦截",
  node_config_guard_restore_failed: "节点 {node} 配置恢复失败",
  node_config_guard_circuit_open: "节点 {node} 配置守护已熔断",
  ops_config_guard_enroll: "核心 {core} 配置守护已执行纳入监管",
  ops_config_guard_adopt: "核心 {core} 配置守护已接纳新基线",
  ops_config_guard_restore: "核心 {core} 配置守护已恢复基线",
  ops_config_guard_unenroll: "核心 {core} 配置守护已移出监管",
  ops_config_guard_reset_circuit: "核心 {core} 配置守护已解除熔断",
  ops_config_guard_update_config: "核心 {core} 配置守护已修改实例运行配置",
  ops_vm_clone_provisioned: "核心 {core} 已完成虚拟机克隆",
  ops_vm_clone_register_failed: "核心 {core} 虚拟机克隆后自动登记节点失败",
  ops_vm_removed: "核心 {core} 已删除虚拟机",
  ops_vm_remove_unregister_failed: "核心 {core} 删除虚拟机后注销节点失败",
  host_memory_guard_paused: "核心 {core} 内存护栏已暂停新开",
  host_memory_guard_resumed: "核心 {core} 内存护栏已恢复放行",
  core_mass_drop_detected: "核心 {core} 检测到多台实例集中掉线",
  native_crash_diagnosis: "核心 {core} 采集到原生崩溃指纹",
  scheduler_relaunch_limit_reached: "节点 {node} 意外停机补拉已达上限",
};

const KNOWN_ENGLISH_EVENT_MESSAGES: Record<string, string> = {
  "task center started": "调度中心已启动",
  "task center stopped": "调度中心已停止",
  "task center paused": "调度中心已暂停",
  "task center resumed": "调度中心已继续",
  "scheduler config saved": "调度配置已保存",
  "settings config saved": "设置已保存",
};

const NODE_TIMELINE_EVENT_TEMPLATES: Record<string, string> = {
  manual_launch: "手动启动节点 {node}",
  manual_stop_success: "手动退出节点 {node}",
  manual_reboot: "手动重启节点 {node}",
  manual_error: "手动操作节点 {node} 失败",
  scheduler_launch: "调度请求启动节点 {node}",
  scheduler_timeout_stop: "调度请求超时停止节点 {node}",
  scheduler_stop_success: "调度请求正常停止节点 {node}",
  scheduler_stop_policy: "调度请求策略停止节点 {node}",
  scheduler_reboot: "调度请求重启节点 {node}",
  inspection_unavailable: "节点 {node} 画面采集失效，卡死检测不可用",
  inspection_recovered: "节点 {node} 画面采集恢复，卡死检测可用",
  scheduler_click: "调度请求点击节点 {node}",
  scheduler_active_task: "调度请求执行主动任务 {node}",
  scheduler_active_task_succeeded: "主动任务执行完成 {node}",
  scheduler_active_task_failed: "主动任务执行失败 {node}",
  scheduler_error: "调度操作节点 {node} 失败",
  detection_detection_reboot: "卡死检测请求重启节点 {node}",
  detection_detection_quit_success: "卡死检测请求停止节点 {node}",
  detection_detection_warned: "卡死检测警告节点 {node}",
  detection_detection_click: "卡死检测请求点击节点 {node}",
  detection_detection_error: "卡死检测失败",
  core_config_guard_restored: "配置守护已恢复节点 {node} 配置",
  core_config_guard_blocked_unmanaged: "配置守护拦截节点 {node} 启动",
  core_config_guard_restore_failed: "配置守护恢复节点 {node} 失败",
  core_config_guard_circuit_open: "节点 {node} 配置守护已熔断",
};

const EVENT_REASON_TEXT: Record<string, string> = {
  scheduler_launch: "计划启动",
  unexpected_stopped: "核心未见运行，补启动",
  unexpected_running: "未登记但核心正在运行",
  timeout: "运行超时",
  policy_stop: "超出允许运行时间",
  detection_quit_success: "卡死检测判定成功",
  detection_reboot: "卡死检测请求重启",
  detection_click: "卡死检测请求点击",
  active_task: "主动任务",
  manual: "手动恢复",
  semantic_drift: "配置漂移",
  global_config_corrupt: "全局配置损坏",
  unmanaged: "未纳管",
  vm_uuid_mismatch: "实例已重建",
  missing: "配置缺失",
  corrupt: "配置损坏",
  host_memory_low: "宿主机可用内存不足",
  host_memory_guard_paused: "内存护栏暂停新开",
  host_memory_guard_resumed: "内存护栏恢复放行",
  core_mass_drop_detected: "检测到多台实例同时掉线",
  scheduler_relaunch_limit_reached: "意外停机补拉已达上限",
};

export function operationalEventDisplayText(
  event: OperationalEvent,
  options: { privacyMode?: boolean } = {},
): string {
  const payload = eventPayloadWithMessageError(event.payload, event.message);
  let text = "";
  if (event.action === "core_mass_drop_detected") {
    const core = event.core_id || eventPayloadText(payload, "core_id") || "未知核心";
    const suddenlyMissing = eventPayloadNumber(payload, "suddenly_missing");
    const logicalRunning = eventPayloadNumber(payload, "logical_running");
    const crashText = formatCrashSummaryText(extractCrashSummary(payload.crash_summary), {
      maxModules: 3,
      separator: "、",
      includeExceptionCodes: true,
      emptyText: "",
    });
    if (suddenlyMissing !== null && logicalRunning !== null) {
      const base = `核心 ${core} 检测到集中掉线：${Math.round(suddenlyMissing)} / ${Math.round(logicalRunning)} 台`;
      text = crashText ? `${base}（${crashText}）` : base;
    } else {
      const base = formatEventTemplate(OPERATIONAL_EVENT_TEMPLATES.core_mass_drop_detected, { core });
      const withContext = withEventContext(base, payload);
      text = crashText ? `${withContext}（${crashText}）` : withContext;
    }
  } else if (event.action === "native_crash_diagnosis") {
    const core = event.core_id || eventPayloadText(payload, "core_id") || "未知核心";
    const modulesText = formatCrashModulesSummary(extractCrashSummary(payload)?.modules, {
      maxItems: 3,
      separator: "、",
    });
    const codesText = formatCrashExceptionCodesSummary(extractCrashSummary(payload)?.exception_codes, {
      maxItems: 2,
      separator: "、",
    });
    const hitCount = eventPayloadNumber(payload, "hit_count");
    const detail = modulesText
      || codesText
      || (hitCount !== null && hitCount > 0 ? `命中 ${Math.round(hitCount)} 次` : "未知模块");
    text = `核心 ${core} 采集到原生崩溃指纹：${detail}`;
  } else if (event.action === "scheduler_timeout_stop" && isExpectedTimeoutPayload(payload)) {
    text = withEventContext(formatEventTemplate("预期超时完成节点 {node}", {
      node: operationalEventNodeText(event),
    }), payload);
  } else if (event.category === "node" && event.action === "config_guard_restored") {
    const base = eventPayloadText(payload, "reason") === "manual"
      ? `节点 ${operationalEventNodeText(event)} 配置已手动恢复`
      : formatEventTemplate(OPERATIONAL_EVENT_TEMPLATES.node_config_guard_restored, {
        node: operationalEventNodeText(event),
      });
    text = withEventContext(base, payload);
  } else if (event.category === "node" && event.action === "config_guard_restore_failed") {
    const base = formatEventTemplate(OPERATIONAL_EVENT_TEMPLATES.node_config_guard_restore_failed, {
      node: operationalEventNodeText(event),
    });
    const detailText = event.message.trim();
    text = withEventContext(
      detailText && detailText !== base ? `${base}：${shortEventText(detailText)}` : base,
      payload,
    );
  } else {
    const template =
      (event.category === "node" && event.action === "screenshot" ? OPERATIONAL_EVENT_TEMPLATES.node_capture_request : undefined)
      ?? OPERATIONAL_EVENT_TEMPLATES[`${event.category}_${event.action}`]
      ?? OPERATIONAL_EVENT_TEMPLATES[event.action];
    if (template) {
      const egress = eventPayloadText(payload, "egress_name")
        || eventPayloadText(payload, "egress_id")
        || "未知出口";
      const receiver = eventPayloadText(payload, "receiver_name")
        || eventPayloadText(payload, "receiver_id")
        || "未知 Receiver";
      const source = eventPayloadText(payload, "source_id")
        || "未知来源";
      text = withEventContext(formatEventTemplate(template, {
        core: event.core_id || eventPayloadText(payload, "core_id") || "未知核心",
        node: operationalEventNodeText(event),
        egress,
        receiver,
        source,
      }), payload, { includeError: event.action.endsWith("_failed") || event.severity === "critical" });
    } else {
      const translated = translateKnownEnglishMessage(event.message, payload);
      text = translated || event.message;
    }
  }
  return maskIpsInText(text, Boolean(options.privacyMode));
}

export function nodeEventSourceText(source: string): string {
  if (source === "scheduler") return "调度";
  if (source === "manual") return "手动";
  if (source === "detection") return "检测";
  if (source === "core") return "核心";
  return source;
}

export function nodeEventKindText(kind: string): string {
  return {
    launch: "启动",
    stop_success: "正常停止",
    timeout_stop: "超时停止",
    stop_policy: "策略停止",
    reboot: "重启",
    click: "点击",
    active_task: "主动任务",
    active_task_failed: "主动任务失败",
    detection_reboot: "卡死重启",
    detection_quit_success: "检测成功",
    detection_warned: "警告加分",
    detection_click: "检测点击",
    detection_error: "检测失败",
    config_guard_restored: "配置已恢复",
    config_guard_blocked_unmanaged: "配置守护拦截",
    config_guard_restore_failed: "配置恢复失败",
    config_guard_circuit_open: "配置守护熔断",
    core_mass_drop_detected: "集中掉线",
    error: "错误",
  }[kind] ?? kind;
}

export function nodeTimelineKindText(kind: string): string {
  if (kind === "launch") return "时间线：启动";
  if (kind === "stop_success") return "时间线：停止";
  if (kind === "timeout_stop") return "时间线：超时";
  if (kind === "reboot") return "时间线：卡死重启";
  if (kind === "other") return "时间线：其它";
  return `时间线：${kind}`;
}

export function nodeTimelineEventDisplayText(
  event: NodeTimelineEvent,
  options: { privacyMode?: boolean } = {},
): string {
  const privacyMode = Boolean(options.privacyMode);
  if (event.message.trim().startsWith("卡死检测：")) return maskIpsInText(event.message, privacyMode);
  const payload = eventPayloadWithMessageError(event.payload, event.message);
  if (event.kind === "core_mass_drop_detected" || eventPayloadText(payload, "association") === "core_mass_drop_detected") {
    const context: string[] = [];
    const suddenlyMissing = eventPayloadNumber(payload, "suddenly_missing");
    const logicalRunning = eventPayloadNumber(payload, "logical_running");
    if (suddenlyMissing !== null && logicalRunning !== null) {
      context.push(`掉线 ${Math.round(suddenlyMissing)} / ${Math.round(logicalRunning)} 台`);
    }
    const crashText = formatCrashSummaryText(extractCrashSummary(payload.crash_summary), {
      maxModules: 2,
      separator: "、",
      includeExceptionCodes: false,
      emptyText: "",
    });
    if (crashText) context.push(crashText);
    const base = "核心集中掉线，槽位已释放重排";
    return maskIpsInText(context.length > 0 ? `${base}（${context.join("，")}）` : base, privacyMode);
  }
  const node = nodeTimelineEventNodeText(event);
  const failureText = nodeTimelineFailureText(event, node);
  if (failureText) {
    return maskIpsInText(withEventContext(failureText, payload, { includeError: true }), privacyMode);
  }
  if (event.source === "scheduler" && event.kind === "timeout_stop" && isExpectedTimeoutPayload(payload)) {
    return maskIpsInText(withEventContext(`预期超时完成节点 ${node}`, payload), privacyMode);
  }
  if (event.kind === "config_guard_restored") {
    const base = eventPayloadText(payload, "reason") === "manual"
      ? `配置守护已手动恢复节点 ${node} 配置`
      : formatEventTemplate(NODE_TIMELINE_EVENT_TEMPLATES.core_config_guard_restored, { node });
    return maskIpsInText(withEventContext(base, payload), privacyMode);
  }
  if (event.kind === "config_guard_restore_failed") {
    const base = formatEventTemplate(NODE_TIMELINE_EVENT_TEMPLATES.core_config_guard_restore_failed, { node });
    const detailText = event.message.trim();
    return maskIpsInText(withEventContext(
      detailText && detailText !== base ? `${base}：${shortEventText(detailText)}` : base,
      payload,
    ), privacyMode);
  }
  const template = NODE_TIMELINE_EVENT_TEMPLATES[nodeTimelineEventTemplateKey(event)];
  if (template) {
    return maskIpsInText(withEventContext(formatEventTemplate(template, { node }), payload), privacyMode);
  }
  const translated = translateKnownEnglishMessage(event.message, payload);
  if (translated) return maskIpsInText(translated, privacyMode);
  return maskIpsInText(event.message || `${nodeEventSourceText(event.source)}：${event.label}`, privacyMode);
}

export function nodeEventScreenshotText(event: NodeTimelineEvent): string {
  const screenshotName = payloadString(event.payload, "screenshot_name");
  if (!screenshotName) return "";
  const parts = [screenshotName];
  const capturedAt = payloadString(event.payload, "screenshot_captured_at");
  if (capturedAt) parts.push(formatDateTime(capturedAt));
  const previewUploaded = payloadBoolean(event.payload, "preview_uploaded");
  if (previewUploaded === true) {
    parts.push("已入预览");
  } else if (previewUploaded === false) {
    const error = payloadString(event.payload, "preview_publish_error");
    parts.push(error ? `预览发布失败：${error}` : "预览发布失败");
  }
  return parts.join(" · ");
}

export function detectionResultText(result: string): string {
  return {
    skipped: "已跳过",
    no_match: "未命中",
    ignored: "正常静止",
    warned: "警告加分",
    click: "自动点击",
    quit_success: "成功退出",
    reboot: "重启",
    threshold_reboot: "警告阈值重启",
  }[result] ?? result;
}

export function detectionSkipReasonText(reason: string): string {
  if (reason === "not_moved") return "截图未移动到主机";
  if (reason === "missing_previous_screenshot") return "缺少上一张截图";
  if (reason === "invalid_screenshot") return "截图缺失、过小或无法解码";
  if (reason === "baseline_unavailable") return "上次画面不可用，已重建基线";
  return reason;
}

export function detectionFlagsText(event: DetectionEvent): string {
  const flags = [];
  if (event.need_quit) flags.push("需要成功退出");
  if (event.need_reboot) flags.push("需要重启");
  if (event.need_click) flags.push(`需要点击 ${event.need_click.join(",")}`);
  return flags.length > 0 ? flags.join("，") : "无后续动作";
}

export function mergeNodeTimelineEvents(...groups: NodeTimelineEvent[][]): NodeTimelineEvent[] {
  const merged = new Map<string, NodeTimelineEvent>();
  groups.flat().forEach((event) => {
    if (!merged.has(event.id)) merged.set(event.id, event);
  });
  return Array.from(merged.values()).sort((left, right) => new Date(right.created_at).getTime() - new Date(left.created_at).getTime());
}

export function mergeDetectionEvents(...groups: DetectionEvent[][]): DetectionEvent[] {
  const merged = new Map<number, DetectionEvent>();
  groups.flat().forEach((event) => {
    if (!merged.has(event.id)) merged.set(event.id, event);
  });
  return Array.from(merged.values()).sort((left, right) => new Date(right.created_at).getTime() - new Date(left.created_at).getTime());
}

function formatEventTemplate(template: string, values: Record<string, string>): string {
  return template.replace(/\{(\w+)\}/g, (_, key: string) => values[key] || "");
}

function operationalEventNodeText(event: OperationalEvent): string {
  return (
    event.node_key
    || eventPayloadText(event.payload, "node_key")
    || (event.core_id && event.node_id !== null ? `${event.core_id}:${event.node_id}` : "")
    || nodeKeyFromMessage(event.message)
    || "未知节点"
  );
}

function nodeKeyFromMessage(message: string): string {
  const match = /\bnode\s+([A-Za-z0-9_.-]+:\d+)\b/.exec(message);
  return match?.[1] ?? "";
}

function eventPayloadText(payload: Record<string, unknown>, key: string): string {
  const value = payload[key];
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

function eventPayloadNumber(payload: Record<string, unknown>, key: string): number | null {
  const value = payload[key];
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function eventPayloadWithMessageError(payload: Record<string, unknown>, message: string): Record<string, unknown> {
  if (eventPayloadText(payload, "error")) return payload;
  const error = eventErrorFromMessage(message);
  return error ? { ...payload, error } : payload;
}

function isExpectedTimeoutPayload(payload: Record<string, unknown>): boolean {
  return payload.require_success === false;
}

function withEventContext(text: string, payload: Record<string, unknown>, options: { includeError?: boolean } = {}): string {
  const context = eventContextParts(payload, options);
  return context.length > 0 ? `${text}（${context.join("，")}）` : text;
}

function eventContextParts(payload: Record<string, unknown>, options: { includeError?: boolean } = {}): string[] {
  const parts: string[] = [];
  const plan = eventPayloadText(payload, "plan_name") || eventPayloadText(payload, "plan_id");
  const mode = eventPayloadText(payload, "mode_id");
  const cycle = eventPayloadNumber(payload, "cycle");
  const reason = eventPayloadText(payload, "reason");
  const deathMinutes = eventPayloadNumber(payload, "death_minutes");
  const backupId = eventPayloadText(payload, "backup_id");
  const activeTaskName = eventPayloadText(payload, "active_task_name") || eventPayloadText(payload, "active_task_id");
  const activeTaskAction = eventPayloadText(payload, "active_task_action_type");
  const dueSeconds = eventPayloadNumber(payload, "due_seconds");
  const lateBySeconds = eventPayloadNumber(payload, "late_by_seconds");
  if (plan) parts.push(`计划 ${plan}`);
  if (mode) parts.push(`模式 ${mode}`);
  if (cycle !== null) parts.push(`第 ${cycle} 轮`);
  if (deathMinutes !== null) parts.push(`限时 ${deathMinutes} 分钟`);
  if (activeTaskName) parts.push(`任务 ${activeTaskName}`);
  if (activeTaskAction) parts.push(`动作 ${activeTaskActionLabel(activeTaskAction)}`);
  if (dueSeconds !== null) parts.push(`启动后 ${dueSeconds} 秒`);
  if (lateBySeconds !== null && lateBySeconds > 0) parts.push(`延迟 ${lateBySeconds} 秒`);
  if (payload.require_success === false) parts.push("不要求成功");
  if (reason) parts.push(`原因 ${EVENT_REASON_TEXT[reason] ?? reason}`);
  const changedKeys = Array.isArray(payload.changed_keys)
    ? payload.changed_keys.filter((item): item is string => typeof item === "string" && item.trim().length > 0)
    : [];
  if (changedKeys.length > 0) {
    const preview = changedKeys.slice(0, 4).join("、");
    parts.push(`变动 ${changedKeys.length} 项：${preview}${changedKeys.length > 4 ? "…" : ""}`);
  }
  if (Array.isArray(payload.succeeded_node_ids)) {
    parts.push(`成功 ${payload.succeeded_node_ids.length} 项`);
  }
  const failedCount = eventPayloadNumber(payload, "failed_count");
  if (failedCount !== null && (failedCount > 0 || Array.isArray(payload.succeeded_node_ids))) {
    parts.push(`失败 ${failedCount} 项`);
  }
  if (backupId) parts.push(`备份 ${backupId}`);
  if (options.includeError) {
    const error = eventPayloadText(payload, "error");
    if (error) parts.push(`错误 ${shortEventText(error)}`);
  }
  return parts;
}

function activeTaskActionLabel(action: string): string {
  if (action === "launch_app") return "启动APP";
  if (action === "tap") return "点击";
  if (action === "wait") return "等待";
  return action;
}

function shortEventText(value: string): string {
  const normalized = value.replace(/\s+/g, " ").trim();
  return normalized.length > 80 ? `${normalized.slice(0, 80)}...` : normalized;
}

function eventErrorFromMessage(message: string): string {
  const failedIndex = message.indexOf(" failed:");
  if (failedIndex >= 0) return message.slice(failedIndex + " failed:".length).trim();
  const previewIndex = message.indexOf("preview failed for");
  const colonIndex = message.lastIndexOf(":");
  if (previewIndex >= 0 && colonIndex >= 0) return message.slice(colonIndex + 1).trim();
  return "";
}

function translateKnownEnglishMessage(message: string, payload: Record<string, unknown> = {}): string {
  const trimmed = message.trim();
  if (!trimmed) return "";
  if (KNOWN_ENGLISH_EVENT_MESSAGES[trimmed]) return KNOWN_ENGLISH_EVENT_MESSAGES[trimmed];

  let match = /^task center resumed after backend auto restart$/.exec(trimmed);
  if (match) return withEventContext("后端自动重启后已继续调度", payload);

  match = /^core\s+(.+)\s+connected$/.exec(trimmed);
  if (match) return `核心 ${match[1]} 已连接`;
  match = /^core\s+(.+)\s+disconnected$/.exec(trimmed);
  if (match) return `核心 ${match[1]} 已断开`;

  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+manually launched$/.exec(trimmed);
  if (match) return `手动启动节点 ${match[1]}`;
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+manually quit$/.exec(trimmed);
  if (match) return `手动退出节点 ${match[1]}`;
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+manually rebooted$/.exec(trimmed);
  if (match) return `手动重启节点 ${match[1]}`;
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+screenshot requested$/.exec(trimmed);
  if (match) return `请求节点 ${match[1]} 截图`;
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+runtime windows saved$/.exec(trimmed);
  if (match) return withEventContext(`节点 ${match[1]} 额外运行时间已保存`, payload);

  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+scheduled launch requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求启动节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+unexpected stopped, relaunch requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求补启动节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+scheduled reboot requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求重启节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+scheduled click requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求点击节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+successful stop requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求正常停止节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+expected timeout completed$/.exec(trimmed);
  if (match) return withEventContext(`预期超时完成节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+timeout stop requested$/.exec(trimmed);
  if (match) {
    const text = isExpectedTimeoutPayload(payload) ? "预期超时完成节点" : "调度请求超时停止节点";
    return withEventContext(`${text} ${match[1]}`, payload);
  }
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+policy stop requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求策略停止节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+maintenance yield stop requested$/.exec(trimmed);
  if (match) return withEventContext(`节点 ${match[1]} 维护让位退场`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+patch stop requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求补偿停止节点 ${match[1]}`, payload);
  match = /^node\s+([A-Za-z0-9_.-]+:\d+)\s+unexpected running, quit patch requested$/.exec(trimmed);
  if (match) return withEventContext(`调度请求退出异常运行节点 ${match[1]}`, payload);

  match = /^preview recovered for\s+([A-Za-z0-9_.-]+:\d+)$/.exec(trimmed);
  if (match) return `预览截图已恢复：${match[1]}`;
  match = /^preview failed for\s+([A-Za-z0-9_.-]+:\d+):\s*(.+)$/.exec(trimmed);
  if (match) return `预览截图失败：${match[1]}（错误 ${shortEventText(match[2])}）`;

  match = /^config backup restored:\s*(.+)$/.exec(trimmed);
  if (match) return `配置备份已恢复（备份 ${match[1]}）`;

  return "";
}

function nodeTimelineEventNodeText(event: NodeTimelineEvent): string {
  return eventPayloadText(event.payload, "node_key") || nodeKeyFromMessage(event.message) || "当前节点";
}

function nodeTimelineEventTemplateKey(event: NodeTimelineEvent): string {
  if (event.source === "manual" && event.kind === "stop_success") return "manual_stop_success";
  if (event.source === "manual" && event.kind === "error") return "manual_error";
  if (event.source === "manual") return `manual_${event.kind}`;
  if (event.source === "scheduler" && event.kind === "stop_policy") return "scheduler_stop_policy";
  if (event.source === "scheduler" && event.kind === "error") return "scheduler_error";
  if (event.source === "scheduler") return `scheduler_${event.kind}`;
  if (event.source === "detection") return `detection_${event.kind}`;
  return `${event.source}_${event.kind}`;
}

function nodeTimelineFailureText(event: NodeTimelineEvent, node: string): string {
  const message = event.message;
  if (!message || event.kind !== "error") return "";
  if (message.includes("scheduled launch failed")) return `调度启动节点 ${node} 失败`;
  if (message.includes("unexpected stopped relaunch failed")) return `调度补启动节点 ${node} 失败`;
  if (message.includes("scheduled reboot failed")) return `调度重启节点 ${node} 失败`;
  if (message.includes("scheduled click failed")) return `调度点击节点 ${node} 失败`;
  if (message.includes("scheduler_timeout_stop_failed")) return `调度超时停止节点 ${node} 失败`;
  if (message.includes("scheduler_stop_success_failed")) return `调度正常停止节点 ${node} 失败`;
  if (message.includes("scheduler_policy_stop_failed")) return `调度策略停止节点 ${node} 失败`;
  if (message.includes("scheduler_maintenance_yield_stop_failed")) return `节点 ${node} 维护让位退场失败`;
  if (message.includes("scheduler_patch_stop_failed")) return `调度补偿停止节点 ${node} 失败`;
  if (message.includes("scheduler_unexpected_running_quit_failed")) return `调度退出异常运行节点 ${node} 失败`;
  if (message.includes("launch failed")) return `手动启动节点 ${node} 失败`;
  if (message.includes("quit failed")) return `手动退出节点 ${node} 失败`;
  if (message.includes("reboot failed")) return `手动重启节点 ${node} 失败`;
  return "";
}

export function payloadString(payload: Record<string, unknown>, key: string): string {
  const value = payload[key];
  return typeof value === "string" ? value : "";
}

export function payloadBoolean(payload: Record<string, unknown>, key: string): boolean | null {
  const value = payload[key];
  return typeof value === "boolean" ? value : null;
}
