import { formatHttpErrorMessage, HttpStatusError } from "../../api";
import type { CrashSummary, DiskCompactScheduleConfig, LaunchMode, PendingRuntimeSwitchItem } from "../../types";
import {
  extractCrashSummary,
  formatCrashExceptionCodesSummary,
  formatCrashModulesSummary,
  formatCrashSummaryText,
} from "../events/formatters";
import type {
  ApkInstallResult,
  ApkPermissionStatus,
  AppSuGrantStatus,
  ArtifactApkMetadata,
  ArtifactKind,
  ArtifactPrefetchResult,
  AutoGrantRootOutcome,
  BreakawayStatus,
  CoreHealthSnapshot,
  CoreHostMemorySnapshot,
  DiskActionMode,
  DiskBackupCleanupResult,
  DiskBackupRow,
  DiskCompactResult,
  DiskEntryRow,
  DiskFrozenTarget,
  DiskLedger,
  DiskResultRow,
  DiskShutdownMode,
  ExecutorScriptPushResult,
  ExecutorScriptVerificationChannel,
  ExecutorSelinuxMode,
  GuestTrimAction,
  GuestTrimTier,
  HostResourceHistoryQuery,
  HostResourcePoint,
  HostResourcePreset,
  HostResourceRangeHint,
  HostResourceSummary,
  JobBreakawayVerified,
  LoginLocator,
  LoginReloginDetection,
  LoginReloginTimeoutPolicy,
  LoginStep,
  LoginTemplate,
  MassDropEvent,
  MemoryProbeNodeRow,
  MemoryProbeRating,
  NodeGuestTrimSummary,
  OpsAdblockAuditResponse,
  OpsAdblockConflictItem,
  OpsAdblockKeyStatus,
  OpsArtifact,
  OpsCoreProbeResponse,
  OpsCoreSummary,
  OpsCreatorMode,
  OpsErrorBoundaryState,
  OpsFirewallRuleStatus,
  OpsHealthResponse,
  OpsJob,
  OpsJobDetail,
  OpsJobItem,
  OpsJobsQuery,
  OpsLaunchGate,
  OpsLogsQuery,
  OpsMode,
  OpsProbeCheckItem,
  OpsRecoveryScope,
  OpsRequest,
  OpsSource,
  OpsState,
  OpsSubTab,
  OpsVerifiedRuntimeMode,
  RequestedHostResourceCore,
  SharedSystemVmdkAuditResponse,
  SharedSystemVmdkReason,
  SharedSystemVmdkRuntimeInstance,
  SharedSystemVmdkStatus,
  StartRuntimeSvcStatus,
  SubsystemState,
  VmConfigGuardAction,
  VmConfigGuardActionResponse,
  VmConfigGuardCounts,
  VmConfigGuardDiffItem,
  VmConfigGuardEditableConfig,
  VmConfigGuardFilter,
  VmConfigGuardGlobalStatus,
  VmConfigGuardInspectResponse,
  VmConfigGuardItem,
  VmConfigGuardPatch,
  VmConfigGuardStatus,
  VmConfigGuardSummary,
} from "./types";

export const OPS_READ_CURSOR_STORAGE_KEY = "ops_logs_read_cursor_id";
export const OPS_HEALTH_POLL_MS = 10_000;
export const OPS_MAX_REASON_LENGTH = 500;
export const OPS_MAX_QUERY_LENGTH = 500;
export const OPS_DEFAULT_LOG_LIMIT = 50;

export const BACKEND_RESTARTABLE_SUBSYSTEMS: ReadonlySet<string> = new Set([
  "preview",
  "runtime_window_cleanup",
  "notifications",
  "operational_events",
  "ops_service",
  "disk_compact_schedule",
]);

export const CORE_RESTARTABLE_SUBSYSTEMS: ReadonlySet<string> = new Set([
  "control_connection",
  "command_worker",
  "capture_command_worker",
  "query_command_worker",
  "proxy_command_worker",
  "diagnostics_forwarder",
  "frame_capture",
  "startup_tuning",
]);

export const OPS_SUBTABS: ReadonlyArray<{
  id: OpsSubTab;
  label: string;
  available: boolean;
  plannedStage?: string;
  description?: string;
}> = [
  {
    id: "health",
    label: "系统健康与日志",
    available: true,
  },
  {
    id: "jobs",
    label: "任务队列",
    available: true,
  },
  {
    id: "disk",
    label: "硬盘瘦身",
    available: true,
  },
  {
    id: "tuning",
    label: "模拟器优化",
    available: true,
  },
  {
    id: "config_guard",
    label: "配置守护",
    available: true,
  },
  {
    id: "memory",
    label: "内存压力与配额",
    available: true,
  },
  {
    id: "artifacts",
    label: "物料与分发",
    available: true,
  },
  {
    id: "vm_manager",
    label: "虚拟机管理",
    available: true,
  },
  {
    id: "login_templates",
    label: "登号模板",
    available: true,
  },
  {
    id: "script_config",
    label: "脚本配置",
    available: true,
  },
];

const SUBSYSTEM_DISPLAY_NAMES: Record<string, string> = {
  preview: "预览抓图",
  runtime_window_cleanup: "运行时窗口清理",
  notifications: "通知服务",
  operational_events: "事件落盘",
  ops_service: "运维调度服务",
  disk_compact_schedule: "定时瘦身调度",
  diagnostics: "诊断存储",
  task_center: "任务中心",
  reconciler: "状态对账",
  control_connection: "控制连接",
  command_worker: "命令执行",
  capture_command_worker: "截图与预览执行",
  query_command_worker: "状态查询执行",
  proxy_command_worker: "代理命令执行",
  diagnostics_forwarder: "诊断上报",
  frame_capture: "帧采集",
  startup_tuning: "启后调优",
};

export function resolveSubsystemDisplayName(name: string): string {
  return SUBSYSTEM_DISPLAY_NAMES[name] ?? name;
}

export function isSubsystemRestartable(
  scope: string,
  component: string,
  coreOnline?: boolean,
): boolean {
  if (!component || component === "process") return false;
  if (scope === "backend") {
    return BACKEND_RESTARTABLE_SUBSYSTEMS.has(component);
  }
  return Boolean(coreOnline) && CORE_RESTARTABLE_SUBSYSTEMS.has(component);
}

export function isSubsystemInWhitelist(scope: string, component: string): boolean {
  if (!component || component === "process") return false;
  return scope === "backend"
    ? BACKEND_RESTARTABLE_SUBSYSTEMS.has(component)
    : CORE_RESTARTABLE_SUBSYSTEMS.has(component);
}

export type StorageLike = Pick<Storage, "getItem" | "setItem">;

export function parseNonNegativeInt(raw: string | null | undefined): number | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < 0) return null;
  return parsed;
}

export function readStoredCursorId(storage?: StorageLike | null): number | null {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    if (!target) return null;
    return parseNonNegativeInt(target.getItem(OPS_READ_CURSOR_STORAGE_KEY));
  } catch {
    return null;
  }
}

export function writeStoredCursorId(cursorId: number, storage?: StorageLike | null): number | null {
  if (!Number.isFinite(cursorId) || cursorId < 0) return null;
  const normalized = Math.floor(cursorId);
  if (!Number.isSafeInteger(normalized)) return null;
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    if (!target) return normalized;
    target.setItem(OPS_READ_CURSOR_STORAGE_KEY, String(normalized));
    return normalized;
  } catch {
    return normalized;
  }
}

export type OpsBadgeTone = "healthy" | "warning" | "error" | "unknown";

export type OpsBadgeSummary = {
  tone: OpsBadgeTone;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  label: string;
  compactLabel: string;
  ariaLabel: string;
  title: string;
  unreadErrors: number;
  faultedSubsystems: number;
  recoveryRequiredJobs: number;
  hasFault: boolean;
  hasUnread: boolean;
};

export function computeOpsBadgeSummary(
  health: OpsHealthResponse | null,
  loadError = "",
): OpsBadgeSummary {
  if (!health) {
    if (loadError) {
      return {
        tone: "unknown",
        squareTone: "yellow",
        label: "健康未知",
        compactLabel: "?",
        ariaLabel: `系统健康检查失败：${loadError}，点击进入运维页面`,
        title: `系统健康检查失败：${loadError}`,
        unreadErrors: 0,
        faultedSubsystems: 0,
        recoveryRequiredJobs: 0,
        hasFault: false,
        hasUnread: false,
      };
    }
    return {
      tone: "unknown",
      squareTone: "gray",
      label: "检查中",
      compactLabel: "…",
      ariaLabel: "正在检查系统健康状态，点击进入运维页面",
      title: "正在检查系统健康状态",
      unreadErrors: 0,
      faultedSubsystems: 0,
      recoveryRequiredJobs: 0,
      hasFault: false,
      hasUnread: false,
    };
  }

  const unreadErrors = Math.max(0, Math.floor(health.error_count_since ?? 0));
  const faultedSubsystems = Math.max(0, Math.floor(health.faulted_subsystems ?? 0));
  const recoveryRequiredJobs = Math.max(0, Math.floor(health.recovery_required_jobs ?? 0));
  const faultCount = faultedSubsystems + recoveryRequiredJobs;
  const statusNotHealthy = health.status !== "healthy";
  const hasFault = faultCount > 0 || statusNotHealthy;
  const hasUnread = unreadErrors > 0;

  if (!hasFault && !hasUnread) {
    const staleSuffix = loadError ? `（最近同步失败：${loadError}）` : "";
    return {
      tone: "healthy",
      squareTone: "green",
      label: "系统正常",
      compactLabel: "正常",
      ariaLabel: `系统正常，无未读错误${staleSuffix}，点击查看系统健康与日志`,
      title: `系统正常${staleSuffix}`,
      unreadErrors: 0,
      faultedSubsystems: 0,
      recoveryRequiredJobs: 0,
      hasFault: false,
      hasUnread: false,
    };
  }

  const isCritical = health.status === "failed" || recoveryRequiredJobs > 0;
  const tone: OpsBadgeTone = isCritical ? "error" : "warning";
  const squareTone = isCritical ? "red" : "orange";

  const parts: string[] = [];
  if (faultCount > 0) parts.push(`异常 ${faultCount}`);
  else if (statusNotHealthy) parts.push(health.status === "failed" ? "系统故障" : "系统降级");
  if (hasUnread) parts.push(`未读 ${unreadErrors}`);

  const compactParts: string[] = [];
  if (faultCount > 0 && hasUnread) {
    compactParts.push(`${faultCount}/${unreadErrors}`);
  } else if (faultCount > 0) {
    compactParts.push(String(faultCount));
  } else if (hasUnread) {
    compactParts.push(String(unreadErrors));
  } else {
    compactParts.push("!");
  }

  const details: string[] = [];
  if (faultedSubsystems > 0) details.push(`故障子系统 ${faultedSubsystems}`);
  if (recoveryRequiredJobs > 0) details.push(`待恢复任务 ${recoveryRequiredJobs}`);
  if (statusNotHealthy && faultCount === 0) details.push(`总体状态 ${resolveOverallStatusLabel(health.status)}`);
  if (hasUnread) details.push(`未读报错 ${unreadErrors}`);
  if (loadError) details.push(`最近刷新失败：${loadError}`);

  const label = parts.join(" · ");
  const compactLabel = compactParts.join("");
  const detailText = details.join("，");

  return {
    tone,
    squareTone,
    label,
    compactLabel,
    ariaLabel: `${detailText}，点击查看系统健康与日志`,
    title: detailText,
    unreadErrors,
    faultedSubsystems,
    recoveryRequiredJobs,
    hasFault,
    hasUnread,
  };
}

export function resolveOverallStatusLabel(status: OpsHealthResponse["status"]): string {
  if (status === "healthy") return "正常";
  if (status === "degraded") return "降级";
  return "故障";
}

export function resolveSubsystemStateMeta(state: SubsystemState): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (state) {
    case "healthy":
      return { label: "正常", squareTone: "green", className: "is-healthy" };
    case "degraded":
      return { label: "降级", squareTone: "yellow", className: "is-degraded" };
    case "restarting":
      return { label: "重启中", squareTone: "orange", className: "is-restarting" };
    case "failed":
      return { label: "故障", squareTone: "red", className: "is-failed" };
    case "stopped":
    default:
      return { label: "已停止", squareTone: "gray", className: "is-stopped" };
  }
}

export function resolveBreakawayProbeLabel(status: BreakawayStatus | StartRuntimeSvcStatus): string {
  switch (status) {
    case "verified":
      return "已验证";
    case "not_required":
      return "无需脱离";
    case "blocked":
      return "受阻";
    case "not_configured":
    default:
      return "未配置";
  }
}

export function resolveBreakawayStatusMeta(probe: JobBreakawayVerified): {
  label: string;
  squareTone: "green" | "red" | "gray";
  className: string;
  detailText: string;
} {
  const vmText = `VM启动: ${resolveBreakawayProbeLabel(probe.core_vm_launch)}`;
  const svcText = `SVC: ${resolveBreakawayProbeLabel(probe.start_runtime_svc)}`;
  const detailText = `${vmText} · ${svcText}`;

  if (probe.status === "verified") {
    return {
      label: "Breakaway 已验证",
      squareTone: "green",
      className: "is-verified",
      detailText,
    };
  }
  if (probe.status === "not_required") {
    return {
      label: "无需 Breakaway",
      squareTone: "gray",
      className: "is-not-required",
      detailText,
    };
  }
  return {
    label: "Breakaway 受阻",
    squareTone: "red",
    className: "is-blocked",
    detailText,
  };
}

export function buildOpsLogsSearchParams(query: OpsLogsQuery): URLSearchParams {
  const params = new URLSearchParams();
  if (query.origin === "backend" || query.origin === "core") {
    params.set("origin", query.origin);
  }
  const coreId = query.core_id?.trim();
  if (coreId) params.set("core_id", coreId);

  if (query.level === "WARNING" || query.level === "ERROR" || query.level === "CRITICAL") {
    params.set("level", query.level);
  }

  const subsystem = query.subsystem?.trim();
  if (subsystem) params.set("subsystem", subsystem);

  if (query.node_id !== undefined && query.node_id !== "") {
    const parsedNodeId = typeof query.node_id === "number"
      ? (Number.isInteger(query.node_id) && query.node_id >= 0 ? query.node_id : null)
      : parseNonNegativeInt(query.node_id);
    if (parsedNodeId !== null) params.set("node_id", String(parsedNodeId));
  }

  const jobId = query.job_id?.trim();
  if (jobId) params.set("job_id", jobId);

  const keyword = query.q?.trim();
  if (keyword) params.set("q", keyword.slice(0, OPS_MAX_QUERY_LENGTH));

  if (query.aggregate) params.set("aggregate", "true");

  const rawLimit = query.limit ?? OPS_DEFAULT_LOG_LIMIT;
  const clampedLimit = Math.min(200, Math.max(1, Math.floor(Number.isFinite(rawLimit) ? rawLimit : OPS_DEFAULT_LOG_LIMIT)));
  params.set("limit", String(clampedLimit));

  const cursor = query.cursor?.trim();
  if (cursor) params.set("cursor", cursor);

  return params;
}

export function extractDetailString(error: HttpStatusError): string {
  if (typeof error.detail === "string" && error.detail.trim()) return error.detail.trim();
  if (error.message && !error.message.startsWith("{")) return error.message.trim();
  return "";
}

export function formatOpsRestartError(error: unknown): string {
  if (error instanceof HttpStatusError) {
    const detail = extractDetailString(error);
    if (error.status === 404) {
      return "目标 Core 或子系统不存在，或不支持在线重建。";
    }
    if (error.status === 409) {
      if (detail.includes("disabled")) return "Core 进程级重启尚未开放（需先完成 Breakaway 验收）。";
      if (detail.includes("offline")) return "目标 Core 当前离线，上线后才能重启。";
      if (detail.includes("in progress") || detail.includes("still running")) {
        return "已有重建任务在进行中，或上一代实例尚未退出，请稍后再试。";
      }
      return detail ? `当前状态不允许重建：${detail}` : "当前状态不允许重建该子系统。";
    }
    if (error.status === 422) {
      return "重建请求参数校验失败，请检查原因长度（不超过 500 字符）。";
    }
    if (error.status === 503) {
      return "后端诊断服务或目标 Core 未确认受理重建请求，请稍后重试。";
    }
    return detail ? `重建失败（HTTP ${error.status}）：${detail}` : `重建失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "重建请求失败，请检查网络连接。";
}

export function formatOpsLogError(error: unknown): string {
  if (error instanceof HttpStatusError) {
    if (error.status === 503) return "诊断日志存储暂不可用，请稍后重试。";
    if (error.status === 422) return "筛选参数或分页游标无效，请重置筛选后重试。";
    return `日志查询失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "日志查询失败，请检查网络连接。";
}

export function formatOpsExportError(error: unknown): string {
  if (error instanceof HttpStatusError) {
    if (error.status === 503) return "诊断日志存储暂不可用，暂时无法导出诊断包。";
    if (error.status === 422) return "导出参数校验失败，请检查时间范围或 Core 筛选。";
    return `诊断包导出失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "诊断包导出失败，请检查网络连接。";
}

export function formatOpsTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatOpsCompactTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export const INITIAL_OPS_ERROR_BOUNDARY_STATE: OpsErrorBoundaryState = {
  hasError: false,
  message: "",
};

export function computeOpsErrorBoundaryState(error: unknown): OpsErrorBoundaryState {
  const message = error instanceof Error && error.message.trim()
    ? error.message.trim()
    : "运维模块渲染异常";
  return {
    hasError: true,
    message,
  };
}

/* -------------------------------------------------------------------------- */
/* Stage 3B — Task Queue, Dynamic Slots & Launch Gate Helpers                 */
/* -------------------------------------------------------------------------- */

export const OPS_QUEUE_ACTIVE_POLL_MS = 4_000;
export const OPS_QUEUE_IDLE_POLL_MS = 12_000;
export const OPS_DEFAULT_JOB_LIMIT = 50;

export const OPS_ALL_STATES: ReadonlyArray<OpsState> = [
  "queued",
  "running",
  "succeeded",
  "failed",
  "cancelled",
  "recovery_required",
];

export const OPS_ACTIVE_STATES: ReadonlyArray<OpsState> = [
  "queued",
  "running",
  "recovery_required",
];

export const OPS_TERMINAL_STATES: ReadonlySet<OpsState> = new Set<OpsState>([
  "succeeded",
  "failed",
  "cancelled",
]);

export const OPS_KNOWN_JOB_KINDS: ReadonlyArray<string> = [
  "proxy_bind",
  "performance_mode_switch",
  "guest_trim",
  "host_adblock",
  "vm_clone_batch",
  "vm_remove",
  "account_login",
  "artifact_prefetch",
  "apk_install",
  "executor_script_push",
  "executor_config_push",
  "disk_audit",
  "disk_compact",
  "disk_backup_cleanup",
  "noop_node",
  "noop_host",
  "noop",
];

export const OPS_RECOVERY_SCOPE_OPTIONS: ReadonlyArray<{
  value: OpsRecoveryScope;
  label: string;
  description: string;
}> = [
  {
    value: "all",
    label: "全部",
    description: "核验维护实例双进程退场，并校验还原录制启动配置 (.record)。",
  },
  {
    value: "records",
    label: "录制文件 (.record)",
    description: "仅校验并原子还原录制启动配置，不处理维护实例退场。",
  },
  {
    value: "instances",
    label: "维护实例",
    description: "仅核验维护实例双进程退场状态，不修改录制启动配置。",
  },
];

export function isOpsStateActive(state: OpsState): boolean {
  return !OPS_TERMINAL_STATES.has(state);
}

export function isOpsStateTerminal(state: OpsState): boolean {
  return OPS_TERMINAL_STATES.has(state);
}

export function isLatestRequest(requestId: number, currentRequestId: number, aborted: boolean): boolean {
  return !aborted && requestId === currentRequestId;
}

export function resolveOpsStateMeta(state: OpsState): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (state) {
    case "queued":
      return { label: "排队中", squareTone: "gray", className: "is-queued" };
    case "running":
      return { label: "执行中", squareTone: "orange", className: "is-running" };
    case "succeeded":
      return { label: "已完成", squareTone: "green", className: "is-succeeded" };
    case "failed":
      return { label: "失败", squareTone: "red", className: "is-failed" };
    case "cancelled":
      return { label: "已取消", squareTone: "gray", className: "is-cancelled" };
    case "recovery_required":
    default:
      return { label: "需恢复", squareTone: "red", className: "is-recovery" };
  }
}

export function resolveOpsLaunchGateMeta(gate: OpsLaunchGate): {
  label: string;
  shortLabel: string;
  description: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (gate) {
    case "idle":
      return {
        label: "空闲",
        shortLabel: "空闲",
        description: "Launch Gate 空闲，常规与维护均按槽位准入。",
        squareTone: "green",
        className: "is-idle",
      };
    case "draining_regular":
      return {
        label: "排空常规在途启动",
        shortLabel: "排空中",
        description: "正在等待常规在途启动完成并进入观察窗。",
        squareTone: "yellow",
        className: "is-draining",
      };
    case "holding_maintenance":
      return {
        label: "维护组锁定 .record，已在跑常规机不受影响",
        shortLabel: "维护锁",
        description: "当前维护组持有 .record 栅栏，已在运行的常规实例保持运行。",
        squareTone: "orange",
        className: "is-holding",
      };
    case "conflict":
    default:
      return {
        label: "栅栏冲突，需执行恢复",
        shortLabel: "冲突",
        description: "无法确认安全退场或 .record 完整性，已阻断该安装目录新启/重启。",
        squareTone: "red",
        className: "is-conflict",
      };
  }
}

const OPS_KIND_LABELS: Record<string, string> = {
  proxy_bind: "代理绑定",
  performance_mode_switch: "性能模式切换",
  guest_trim: "客机裁剪",
  host_adblock: "宿主机去广告",
  vm_clone_batch: "复制虚拟机",
  vm_remove: "删除虚拟机",
  account_login: "自动登号",
  artifact_prefetch: "物料预拉缓存",
  apk_install: "APK 安装/更新",
  executor_script_push: "脚本推送（XX_Executor）",
  executor_config_push: "脚本配置推送",
  disk_audit: "磁盘离线审计",
  disk_compact: "硬盘瘦身",
  disk_backup_cleanup: "备份受控清理",
  noop_node: "节点维护测试",
  noop_host: "宿主独占测试",
  noop: "无槽任务",
};

export function resolveOpsKindLabel(kind: string): string {
  const trimmed = kind.trim();
  if (!trimmed) return "未知任务";
  return OPS_KIND_LABELS[trimmed] ?? trimmed;
}

export function resolveOpsModeMeta(mode: OpsMode): {
  label: string;
  className: string;
} {
  switch (mode) {
    case "host_exclusive":
      return { label: "宿主机独占", className: "is-host-exclusive" };
    case "node_online":
      return { label: "节点在线并发", className: "is-node-online" };
    case "slotless":
    default:
      return { label: "无槽任务", className: "is-slotless" };
  }
}

export function resolveOpsSourceLabel(source: OpsSource): string {
  return source === "schedule" ? "定时" : "手动";
}

const OPS_WAIT_REASON_LABELS: Record<string, string> = {
  awaiting_reconciliation: "断线对账中（保持占位）",
  awaiting_core: "等待 Core 上线与对账",
  awaiting_recovery: "等待栅栏恢复",
  awaiting_gateway: "等待代理网关版本匹配",
  host_draining: "宿主机排空中",
  awaiting_slot: "等待可用槽位",
  caching_artifact: "预拉物料缓存中（不占 VM 槽）",
  maintenance_window_ending: "维护窗即将结束（停止新盘）",
  external_instance_manager: "检测到雷电多开器（保持排空）",
  unmanaged_running_instances: "存在非纳管运行实例（保持排空）",
  disk_tx_protocol_unsupported: "工具包协议版本过旧（需 ≥ v2）",
  retirement_unconfirmed: "实例退场未确认（禁止写盘）",
  disk_result_unconfirmed: "磁盘执行结果未确认（需恢复）",
  core_restarted: "Core 重启中断（需对账）",
  outcome_unconfirmed: "操作结果未确认",
  manual_intervention_required: "等待人工在直播窗接管处理",
};

export function resolveOpsWaitReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "—";
  const trimmed = reason.trim();
  if (!trimmed) return "—";
  return OPS_WAIT_REASON_LABELS[trimmed] ?? trimmed;
}

const OPS_PHASE_LABELS: Record<string, string> = {
  queued: "排队等待",
  dispatching: "下发中",
  accepted: "已受理",
  executing: "执行中",
  launching_game: "启动游戏",
  detecting_login_state: "检测登录界面",
  waiting_challenge: "等待验证码",
  waiting_manual: "等待人工接管",
  resumed_after_manual: "人工处理完成，继续执行",
  manual_confirmed: "人工确认已登成功",
  settling: "等待登录态落盘",
  disk_cli: "磁盘工具执行",
  host_blocked: "宿主机阻塞等待",
  recovery: "待恢复",
  recovered: "已恢复",
  cancelled: "已取消",
  succeeded: "已完成",
  failed: "已失败",
};

export function resolveOpsPhaseLabel(phase: string | null | undefined): string {
  if (!phase) return "—";
  const trimmed = phase.trim();
  if (!trimmed) return "—";
  if (trimmed.startsWith("step:")) {
    return `执行步骤 ${trimmed.slice(5)}`;
  }
  return OPS_PHASE_LABELS[trimmed] ?? trimmed;
}

export type CoreSlotTelemetry = {
  trusted: boolean;
  label: string;
  kLabel: string;
  freeCount: number;
  regularPct: number;
  maintenancePct: number;
  extraSlotActive: boolean;
  extraSlotOccupied: boolean;
  extraSlotCount: number;
};

export function formatCoreSlotTelemetry(
  core: Pick<OpsCoreSummary, "B" | "C" | "M" | "K" | "extra_slot_active" | "sample_trusted">,
): CoreSlotTelemetry {
  const b = Math.max(0, Math.floor(Number.isFinite(core.B) ? core.B : 0));
  const c = Math.max(0, Math.floor(Number.isFinite(core.C) ? core.C : 0));
  const m = Math.max(0, Math.floor(Number.isFinite(core.M) ? core.M : 0));
  const k = Math.max(0, Math.floor(Number.isFinite(core.K) ? core.K : 0));
  const kLabel = `维护上限 K=${k}`;

  if (!core.sample_trusted) {
    return {
      trusted: false,
      label: "采样未就绪（暂缓放槽）",
      kLabel,
      freeCount: 0,
      regularPct: 0,
      maintenancePct: 0,
      extraSlotActive: false,
      extraSlotOccupied: false,
      extraSlotCount: 0,
    };
  }

  const extraActive = Boolean(core.extra_slot_active);
  const safeC = Math.max(1, c);

  if (extraActive) {
    const regularWithinCap = Math.min(b, c);
    const regularPct = c > 0 ? (regularWithinCap / safeC) * 100 : 100;
    const extraCount = Math.max(1, m);
    const label = m > 0 ? `常规 ${b}/${c} + 专槽 ${m}/1` : `常规 ${b}/${c} + 专槽 0/1`;
    return {
      trusted: true,
      label,
      kLabel,
      freeCount: 0,
      regularPct,
      maintenancePct: 0,
      extraSlotActive: true,
      extraSlotOccupied: m > 0,
      extraSlotCount: extraCount,
    };
  }

  const regularPct = c > 0 ? Math.min(100, (b / safeC) * 100) : 0;
  const remainingPct = Math.max(0, 100 - regularPct);
  const maintenancePct = c > 0 ? Math.min(remainingPct, (m / safeC) * 100) : 0;
  const freeCount = Math.max(0, c - b - m);

  return {
    trusted: true,
    label: `常规 ${b}/${c} · 维护 ${m}/${k}`,
    kLabel,
    freeCount,
    regularPct,
    maintenancePct,
    extraSlotActive: false,
    extraSlotOccupied: false,
    extraSlotCount: 0,
  };
}

export function canCancelOpsJob(job: Pick<OpsJob, "status" | "cancel_requested"> | null | undefined): boolean {
  if (!job) return false;
  return isOpsStateActive(job.status) && !job.cancel_requested;
}

export function isOpsDiskItemPublished(item: Pick<OpsJobItem, "result"> | null | undefined): boolean {
  const backupsCreated = item?.result?.backups_created;
  return Array.isArray(backupsCreated) && backupsCreated.length > 0;
}

function isOpsItemRetryable(
  item: Pick<OpsJobItem, "state" | "result">,
  jobKind?: string,
): boolean {
  if (item.state !== "failed" && item.state !== "cancelled") return false;
  const isDiskKind = jobKind === undefined
    || jobKind === "disk_compact"
    || jobKind === "disk_audit";
  if (isDiskKind && isOpsDiskItemPublished(item)) return false;
  return true;
}

export function countRetryableOpsItems(
  job: (Pick<OpsJobDetail, "items"> & { kind?: string }) | null | undefined,
): number {
  if (!job) return 0;
  return job.items.filter((item) => isOpsItemRetryable(item, job.kind)).length;
}

export function canRetryOpsJob(
  job: (Pick<OpsJobDetail, "status" | "items"> & { kind?: string }) | null | undefined,
): boolean {
  if (!job || !isOpsStateTerminal(job.status)) return false;
  return countRetryableOpsItems(job) > 0;
}

export function canRecoverOpsJob(
  job: Pick<OpsJob, "status"> & { items?: OpsJobDetail["items"] } | null | undefined,
): boolean {
  if (!job) return false;
  if (job.status === "recovery_required") return true;
  if (!job.items) return false;
  return job.items.some(
    (item) => item.state === "recovery_required"
      || (item.state === "running" && item.wait_reason === "awaiting_reconciliation"),
  );
}

export function resolveOpsPollIntervalMs(
  summary: { active_jobs?: number; recovery_required_jobs?: number } | null | undefined,
  activeJobsCount = 0,
): number {
  const hasActive = activeJobsCount > 0
    || (summary?.active_jobs ?? 0) > 0
    || (summary?.recovery_required_jobs ?? 0) > 0;
  return hasActive ? OPS_QUEUE_ACTIVE_POLL_MS : OPS_QUEUE_IDLE_POLL_MS;
}

export function buildOpsJobsSearchParams(query: OpsJobsQuery = {}): URLSearchParams {
  const params = new URLSearchParams();
  const coreId = query.core_id?.trim();
  if (coreId) params.set("core_id", coreId);

  const kind = query.kind?.trim();
  if (kind) params.set("kind", kind);

  if (query.status && OPS_ALL_STATES.includes(query.status)) {
    params.set("status", query.status);
  }

  const rawLimit = query.limit ?? OPS_DEFAULT_JOB_LIMIT;
  const clampedLimit = Math.min(200, Math.max(1, Math.floor(Number.isFinite(rawLimit) ? rawLimit : OPS_DEFAULT_JOB_LIMIT)));
  params.set("limit", String(clampedLimit));

  if (typeof query.cursor === "number" && Number.isSafeInteger(query.cursor) && query.cursor >= 1) {
    params.set("cursor", String(query.cursor));
  }

  return params;
}

export function sanitizeOpsRequestPayload(payload: OpsRequest): OpsRequest {
  const cleaned: OpsRequest = {
    kind: payload.kind,
  };
  if (payload.targets !== undefined) {
    cleaned.targets = payload.targets.map((target) => ({
      core_id: target.core_id,
      node_id: target.node_id,
    }));
  }
  if (payload.core_ids !== undefined) {
    cleaned.core_ids = [...payload.core_ids];
  }
  if (payload.params !== undefined) {
    const nextParams = { ...payload.params };
    // Never forward unauthorized experimental relaxation flags.
    delete nextParams.allow_live_file_changes;
    delete nextParams.skip_vbox_img;
    delete nextParams._disk_targets;
    cleaned.params = nextParams;
  }
  return cleaned;
}

export function mergeUniqueOpsJobs(
  existing: OpsJob[],
  incoming: OpsJob[],
  mode: "replace" | "append",
): OpsJob[] {
  if (mode === "replace") {
    const seen = new Set<string>();
    const result: OpsJob[] = [];
    for (const job of incoming) {
      if (seen.has(job.id)) continue;
      seen.add(job.id);
      result.push(job);
    }
    return result;
  }
  const result = [...existing];
  const indexById = new Map<string, number>();
  result.forEach((job, index) => indexById.set(job.id, index));
  for (const job of incoming) {
    const existingIndex = indexById.get(job.id);
    if (existingIndex !== undefined) {
      result[existingIndex] = job;
    } else {
      indexById.set(job.id, result.length);
      result.push(job);
    }
  }
  return result;
}

export function sortOpsJobsNewestFirst(jobs: OpsJob[]): OpsJob[] {
  return [...jobs].sort((left, right) => {
    const leftMs = Date.parse(left.created_at);
    const rightMs = Date.parse(right.created_at);
    if (Number.isFinite(leftMs) && Number.isFinite(rightMs) && leftMs !== rightMs) {
      return rightMs - leftMs;
    }
    if (left.created_at !== right.created_at) {
      return right.created_at.localeCompare(left.created_at);
    }
    return right.id.localeCompare(left.id);
  });
}

export function formatOpsDuration(
  startedAt: string | null | undefined,
  finishedAt?: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (!startedAt) return "—";
  const startMs = Date.parse(startedAt);
  if (Number.isNaN(startMs)) return "—";
  const endMs = finishedAt ? Date.parse(finishedAt) : nowMs;
  if (Number.isNaN(endMs)) return "—";
  const totalSeconds = Math.max(0, Math.floor((endMs - startMs) / 1000));
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes < 60) return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  const hours = Math.floor(minutes / 60);
  const remMinutes = minutes % 60;
  return `${hours}h ${String(remMinutes).padStart(2, "0")}m`;
}

function formatPreviewConflictSummary(detail: unknown): string {
  if (!detail || typeof detail !== "object") return "";
  const record = detail as { conflicts?: unknown };
  if (!Array.isArray(record.conflicts) || record.conflicts.length === 0) return "";
  const labels = record.conflicts.slice(0, 3).map((item) => {
    if (!item || typeof item !== "object") return "冲突";
    const c = item as { core_id?: string; code?: string; target_key?: string };
    const head = c.target_key || c.core_id || "";
    const rawCode = c.code || "conflict";
    const translated = resolveOpsErrorCodeLabel(rawCode);
    const code = translated && translated !== rawCode ? `${rawCode}（${translated}）` : rawCode;
    return head ? `${head}: ${code}` : code;
  });
  const suffix = record.conflicts.length > 3 ? ` 等 ${record.conflicts.length} 项` : "";
  return `预检冲突（${labels.join("；")}${suffix}）`;
}

export function formatOpsQueueError(
  error: unknown,
  action: "summary" | "list" | "detail" | "cancel" | "retry" | "recover" | "create" | "preview" = "list",
): string {
  if (error instanceof HttpStatusError) {
    const conflictSummary = formatPreviewConflictSummary(error.detail);
    const structured = extractOpsErrorCodeAndMessage(error);
    const detail = extractDetailString(error);
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (structured?.code && error.status !== 409) {
      const label = resolveOpsErrorCodeLabel(structured.code);
      return structured.message
        ? `${label}（${structured.code}）：${structured.message}`
        : `${label}（${structured.code}）`;
    }
    if (error.status === 404) return "目标维护任务不存在或已被裁剪。";
    if (error.status === 422) return "任务请求参数校验失败，请检查筛选或参数。";
    if (error.status === 409) {
      if (conflictSummary) return conflictSummary;
      if (structured?.code) {
        const label = resolveOpsErrorCodeLabel(structured.code);
        return structured.message
          ? `${label}（${structured.code}）：${structured.message}`
          : `${label}（${structured.code}）`;
      }
      if (action === "cancel") {
        return detail.includes("ended") ? "任务已结束，无法再取消。" : (detail || "当前状态不允许取消该任务。");
      }
      if (action === "retry") {
        return detail.includes("no retryable") ? "该任务没有可重试的失败或已取消项。" : (detail || "当前状态不允许重试该任务。");
      }
      if (action === "recover") {
        if (detail.includes("already in progress")) return "目标 Core 正在执行恢复，请稍候。";
        if (detail.includes("no items requiring recovery")) return "该任务当前没有待恢复或待对账项。";
        if (detail.includes("still required")) return "现场状态仍不安全，请确认维护实例已退场后再试。";
        return detail ? `恢复未通过：${detail}` : "当前状态仍不安全，暂时无法完成恢复。";
      }
      if (action === "create" || action === "preview") {
        return detail ? `任务提交冲突：${detail}` : "目标存在活跃维护任务冲突。";
      }
      return detail || "操作与当前状态冲突。";
    }
    if (error.status === 503) {
      if (action === "recover") return "目标 Core 当前不可用或未确认恢复结果，请稍后重试。";
      return "维护调度服务或目标 Core 暂不可用，请稍后重试。";
    }
    return detail ? `请求失败（HTTP ${error.status}）：${detail}` : `请求失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "网络请求失败，请检查连接后重试。";
}

export function formatShortJobId(id: string): string {
  return id.length > 10 ? id.slice(0, 10) : id;
}

/* -------------------------------------------------------------------------- */
/* Stage 5B — Core Process Restart Gate, Probe, Adblock & Guest Trim Helpers  */
/* -------------------------------------------------------------------------- */

export type CoreProcessRestartGate = {
  visible: boolean;
  allowed: boolean;
  reason: string;
};

export function evaluateCoreProcessRestart(
  health: Pick<OpsHealthResponse, "core_process_restart_enabled"> | null | undefined,
  core: Pick<CoreHealthSnapshot, "online" | "job_breakaway_verified" | "unknown_running_vms"> | null | undefined,
): CoreProcessRestartGate {
  if (!health || health.core_process_restart_enabled !== true || !core) {
    return { visible: false, allowed: false, reason: "Core 进程级重启尚未开放" };
  }
  if (!core.online) {
    return { visible: true, allowed: false, reason: "Core 离线" };
  }
  if (core.job_breakaway_verified.status === "blocked") {
    if (core.job_breakaway_verified.core_vm_launch === "blocked") {
      return { visible: true, allowed: false, reason: "Breakaway 探针未通过（VM 启动路径受阻）" };
    }
    if (core.job_breakaway_verified.start_runtime_svc === "blocked") {
      return { visible: true, allowed: false, reason: "Breakaway 探针未通过（Vulkan SVC 路径受阻）" };
    }
    return { visible: true, allowed: false, reason: "Breakaway 探针未通过" };
  }
  if (core.unknown_running_vms === true) {
    return { visible: true, allowed: false, reason: "存在归属不明运行中实例" };
  }
  if (core.unknown_running_vms !== false) {
    return { visible: true, allowed: false, reason: "尚未确认运行中实例归属状态" };
  }
  return { visible: true, allowed: true, reason: "" };
}

export const PROBE_CHECK_LABELS: Record<string, string> = {
  bundle: "独立工具包清单与哈希",
  pwsh: "PowerShell 运行时",
  python: "Python 版本（≥ 3.12）",
  vbox_img: "vbox-img 工具",
  disk: "安装卷类型与空间",
  runtime_status: "Vulkan 运行环境检查",
  com_baseline: "COM 基线只读核对",
  stock_files: "原版运行时文件哈希",
  svc_breakaway: "隔离 SVC Breakaway",
  disk_tx_protocol: "磁盘事务协议版本",
  pending_recovery: "待核对恢复账本",
};

export function formatMibToGib(mib: number): string {
  if (!Number.isFinite(mib)) return "0.0";
  return (Math.max(0, mib) / 1024).toFixed(1);
}

export function resolveHostMemoryStatus(hostMemory: CoreHostMemorySnapshot): {
  usedPct: number;
  tone: "ok" | "warn" | "critical";
} {
  const total = Number.isFinite(hostMemory.phys_total_mib) ? Math.max(0, hostMemory.phys_total_mib) : 0;
  const used = Number.isFinite(hostMemory.phys_used_mib)
    ? Math.max(0, hostMemory.phys_used_mib)
    : Math.max(0, total - (Number.isFinite(hostMemory.phys_avail_mib) ? hostMemory.phys_avail_mib : 0));
  const usedPct = total > 0 ? Math.min(100, Math.max(0, Math.round((used / total) * 100))) : 0;
  const headroom = Number.isFinite(hostMemory.headroom_additional_vms) ? hostMemory.headroom_additional_vms : 0;
  const tone: "ok" | "warn" | "critical" = headroom <= 0 || usedPct >= 90
    ? "critical"
    : headroom <= 1 || usedPct >= 80
      ? "warn"
      : "ok";
  return { usedPct, tone };
}

export const PROBE_FEATURE_LABELS: Record<string, string> = {
  runtime_vulkan: "Vulkan 性能优化",
  tune_running: "运行中异步调优",
  guest_trim: "客机裁剪",
  host_adblock: "宿主机去广告",
  disk_compact: "硬盘瘦身",
  headless_broker: "纯无头管家 (2026.12.5)",
  host_ram_inspector: "宿主物理内存拆解",
};

export function resolveVerifiedRuntimeModeMeta(mode: OpsVerifiedRuntimeMode | string | null | undefined): {
  label: string;
  squareTone: "green" | "orange" | "red" | "gray";
  className: string;
} {
  switch (mode) {
    case "vulkan":
      return { label: "Vulkan v3 隔离", squareTone: "green", className: "is-vulkan" };
    case "stock":
      return { label: "原版 WGL", squareTone: "gray", className: "is-stock" };
    case "conflict":
      return { label: "模式冲突", squareTone: "red", className: "is-conflict" };
    case "unknown":
    default:
      return { label: "未知", squareTone: "orange", className: "is-unknown" };
  }
}

export function resolveProbeCheckTone(
  check: OpsProbeCheckItem,
  probe?: Pick<OpsCoreProbeResponse, "com_baseline_matched" | "python_version_ok">,
): "pass" | "warn" | "fail" {
  if (check.name === "pending_recovery") {
    return Array.isArray(check.manifests) && check.manifests.length > 0 ? "warn" : "pass";
  }
  if (check.ok) return "pass";
  if (check.name === "com_baseline" || probe?.com_baseline_matched === false && check.name === "runtime_status") {
    return "warn";
  }
  if (check.name === "python" && probe && probe.python_version_ok === false) {
    return "fail";
  }
  return "fail";
}

export function resolveProbeSummaryTone(probe: OpsCoreProbeResponse): "pass" | "warn" | "fail" {
  if (probe.ok) {
    const hasPending = Array.isArray(probe.pending_recovery) && probe.pending_recovery.length > 0;
    return hasPending ? "warn" : "pass";
  }
  const hasHardFailure = probe.checks.some((item) => resolveProbeCheckTone(item, probe) === "fail");
  return hasHardFailure ? "fail" : "warn";
}

export function formatProbeCheckNote(check: OpsProbeCheckItem): string {
  if (check.name === "pending_recovery") {
    const count = check.manifests?.length ?? 0;
    return count > 0 ? `存在 ${count} 份待核对账本` : "无待恢复账本";
  }
  if (check.ok) {
    if (check.version) return check.version;
    if (check.path) return check.path;
    return "通过";
  }
  if (check.name === "com_baseline") {
    return `${check.reason ?? "COM 基线不匹配"}（仅禁用 runtime_vulkan，回退原版模式）`;
  }
  if (check.name === "python") {
    const found = check.version ? `当前 ${check.version}，` : "";
    return `${found}${check.reason ?? "工具包需要 Python 3.12 或以上"}`;
  }
  return check.reason ?? "校验未通过";
}

export function buildPerformanceModeSwitchPayload(item: PendingRuntimeSwitchItem): OpsRequest {
  const {
    etc_to_bc,
    downsample_format,
    skip_minimized_present,
    tune_running,
    allow_third_party_layers,
    affinity_mode,
    hidden_active_fps,
    hidden_idle_fps,
    hidden_idle_delay_ms,
  } = item.options;
  const params: Record<string, unknown> = {
    target_enabled: Boolean(item.target_enabled),
    options: {
      etc_to_bc: Boolean(etc_to_bc),
      downsample_format,
      skip_minimized_present: Boolean(skip_minimized_present),
      tune_running: Boolean(tune_running),
      allow_third_party_layers: Boolean(allow_third_party_layers),
      affinity_mode: affinity_mode ?? "none",
      hidden_active_fps: hidden_active_fps ?? 0,
      hidden_idle_fps: hidden_idle_fps ?? 0,
      hidden_idle_delay_ms: hidden_idle_delay_ms ?? 3000,
    },
  };
  if (
    item.target_launch_mode === "standard"
    || item.target_launch_mode === "hidden"
    || item.target_launch_mode === "headless"
  ) {
    params.target_launch_mode = item.target_launch_mode;
  }
  return {
    kind: "performance_mode_switch",
    core_ids: [item.core_id],
    params,
  };
}

export function buildHostAdblockPayload({
  coreId,
  action,
}: {
  coreId: string;
  action: "apply" | "restore";
}): OpsRequest {
  return {
    kind: "host_adblock",
    core_ids: [coreId],
    params: { action },
  };
}

export function buildGuestTrimPayload({
  targets,
  action,
  tier,
  stopUnusedDaemons,
  disableAudioHal,
  immersiveStatusBar,
  maintenanceConcurrency,
}: {
  targets: Array<{ core_id: string; node_id: number }>;
  action: GuestTrimAction;
  tier?: GuestTrimTier;
  stopUnusedDaemons?: boolean;
  disableAudioHal?: boolean;
  immersiveStatusBar?: boolean;
  maintenanceConcurrency?: number;
}): OpsRequest {
  const params: Record<string, unknown> = { action };
  if (action === "apply") {
    params.tier = tier ?? 3;
  } else if (action === "reenforce" && tier !== undefined) {
    params.tier = tier;
  } else if (action === "audit" && tier !== undefined) {
    params.tier = tier;
  }
  if ((action === "apply" || action === "reenforce") && stopUnusedDaemons !== undefined) {
    params.stop_unused_daemons = Boolean(stopUnusedDaemons);
  }
  if (action === "apply") {
    if (disableAudioHal !== undefined) {
      params.disable_audio_hal = Boolean(disableAudioHal);
    }
    if (immersiveStatusBar !== undefined) {
      params.immersive_status_bar = Boolean(immersiveStatusBar);
    }
  }
  if (
    typeof maintenanceConcurrency === "number"
    && Number.isInteger(maintenanceConcurrency)
    && maintenanceConcurrency >= 1
    && maintenanceConcurrency <= 12
  ) {
    params.maintenance_concurrency = maintenanceConcurrency;
  }
  return {
    kind: "guest_trim",
    targets: targets.map((target) => ({ core_id: target.core_id, node_id: target.node_id })),
    params,
  };
}

export function normalizeAdblockKey(raw: Record<string, unknown>): OpsAdblockKeyStatus {
  const read = (lower: string, pascal: string) =>
    Object.prototype.hasOwnProperty.call(raw, lower) ? raw[lower] : raw[pascal];
  return {
    key: String(read("key", "Key") ?? ""),
    present: Boolean(read("present", "Present")),
    value: read("value", "Value"),
    expected: read("expected", "Expected"),
    match: Boolean(read("match", "Match")),
  };
}

export function normalizeFirewallRule(raw: Record<string, unknown>): OpsFirewallRuleStatus {
  const read = (lower: string, pascal: string, snake?: string) => {
    if (Object.prototype.hasOwnProperty.call(raw, lower)) return raw[lower];
    if (snake && Object.prototype.hasOwnProperty.call(raw, snake)) return raw[snake];
    return raw[pascal];
  };
  const rawProgram = read("program", "Program");
  const program = Array.isArray(rawProgram)
    ? rawProgram.map((entry) => String(entry))
    : rawProgram
      ? [String(rawProgram)]
      : [];
  return {
    name: String(read("name", "Name") ?? ""),
    expectedProgram: String(read("expectedProgram", "ExpectedProgram", "expected_program") ?? ""),
    program,
    exists: Boolean(read("exists", "Exists")),
    programMatched: Boolean(read("programMatched", "ProgramMatched", "program_matched")),
    enabled: Boolean(read("enabled", "Enabled")),
    direction: String(read("direction", "Direction") ?? ""),
    action: String(read("action", "Action") ?? ""),
    match: Boolean(read("match", "Match")),
  };
}

export function formatAdblockJsonValue(value: unknown, present = true): string {
  if (!present || value === undefined) return "缺失";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number" || typeof value === "string") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function extractAdblockConflicts(result: Record<string, unknown> | null | undefined): OpsAdblockConflictItem[] {
  if (!result || typeof result !== "object") return [];
  const data = result.data;
  const rawList = data && typeof data === "object"
    ? (data as { conflicts?: unknown }).conflicts
    : result.conflicts;
  if (!Array.isArray(rawList)) return [];
  return rawList
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === "object")
    .map((entry) => ({
      key: String(entry.key ?? ""),
      present: typeof entry.present === "boolean" ? entry.present : undefined,
      current_json: entry.current_json == null ? null : String(entry.current_json),
      applied_json: entry.applied_json == null ? null : String(entry.applied_json),
    }))
    .filter((item) => item.key.length > 0);
}

export function resolveGuestTrimActionLabel(action: string | null | undefined): string {
  switch (action) {
    case "audit":
      return "只读审计";
    case "apply":
      return "应用裁剪";
    case "restore":
      return "还原裁剪";
    case "reenforce":
      return "重新加固";
    default:
      return action ? action : "—";
  }
}

export function summarizeLatestGuestTrimByNode(
  details: OpsJobDetail[],
): Record<string, NodeGuestTrimSummary> {
  const ordered = [...details].sort((left, right) => {
    const leftMs = Date.parse(left.finished_at ?? left.created_at);
    const rightMs = Date.parse(right.finished_at ?? right.created_at);
    if (Number.isFinite(leftMs) && Number.isFinite(rightMs) && leftMs !== rightMs) {
      return rightMs - leftMs;
    }
    return right.created_at.localeCompare(left.created_at);
  });
  const latest: Record<string, NodeGuestTrimSummary> = {};
  for (const job of ordered) {
    if (job.kind !== "guest_trim") continue;
    const action = typeof job.params.action === "string" ? job.params.action : "";
    const tier = typeof job.params.tier === "number" ? job.params.tier : null;
    for (const item of job.items) {
      if (latest[item.target_key]) continue;
      const nodeIdText = item.target_key.split(":").pop() ?? "";
      const nodeId = /^\d+$/.test(nodeIdText) ? Number(nodeIdText) : -1;
      latest[item.target_key] = {
        jobId: job.id,
        targetKey: item.target_key,
        nodeId,
        action,
        tier,
        state: item.state,
        timestamp: item.finished_at ?? item.updated_at ?? job.created_at,
        errorMessage: item.error_message,
      };
    }
  }
  return latest;
}

export function formatOpsInspectError(
  error: unknown,
  scope: "probe" | "adblock" | "shared_system_vmdk",
): string {
  const prefix = scope === "probe"
    ? "工具包校验"
    : scope === "shared_system_vmdk"
      ? "共享系统盘审计"
      : "去广告审计";
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 409) {
      if (error.detail && typeof error.detail === "object") {
        const record = error.detail as { error?: unknown; detail?: unknown };
        const nested = typeof record.error === "string"
          ? record.error
          : typeof record.detail === "string"
            ? record.detail
            : "";
        if (nested) return `${prefix}受阻：${nested}`;
      }
      const detail = extractDetailString(error);
      return detail ? `${prefix}受阻：${detail}` : `${prefix}被拒绝，目标 Core 可能离线或版本过旧。`;
    }
    if (error.status === 503) return `${prefix}超时或 Core 未响应，请稍后重试。`;
    const detail = extractDetailString(error);
    return detail ? `${prefix}失败（HTTP ${error.status}）：${detail}` : `${prefix}失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? `${prefix}失败：${error.message}` : `${prefix}失败，请检查网络连接。`;
}

/* Stage 6B — Artifacts, Distribution Payloads, Error Codes & Result Parsing  */
/* -------------------------------------------------------------------------- */

export const APK_MAX_BYTES = 300 * 1024 * 1024;
export const SCRIPT_MAX_BYTES = 64 * 1024 * 1024;
export const ARTIFACT_UPLOAD_TIMEOUT_MS = 300_000;
export const ARTIFACT_FILENAME_MAX_UTF8_BYTES = 180;
export const ARTIFACT_DISPLAY_NAME_MAX_LENGTH = 120;
export const ARTIFACT_NOTE_MAX_LENGTH = 500;

export const OPS_ERROR_CODE_LABELS: Record<string, string> = {
  login_vault_unavailable: "节点凭据库不可用（损坏或异机 DPAPI 解封失败），请导入迁移包覆盖恢复或显式重置",
  login_vault_node_not_found: "该节点尚未保存加密凭据",
  invalid_login_vault_credential: "须同时提供有效的账号与密码",
  invalid_login_vault_node: "节点编号或 Core ID 无效",
  invalid_login_vault_template: "登号模板 ID 无效",
  invalid_login_vault_passphrase: "迁移口令至少需要 8 个字符",
  login_vault_binding_required: "开启自动重登须同时具备已保存账密与有效登号模板",
  invalid_login_vault_bundle: "迁移口令错误或加密备份包已损坏",
  template_relogin_not_executable: "所选模板不满足无人值守重登要求（须启用掉登检测并含不可跳过的成功校验）",
  invalid_relogin_detection: "掉登录双态检测配置无效",
  boot_relogin_circuit_open: "托管开机自动重登已触发熔断，请排查原因后重置熔断",
  boot_relogin_not_eligible: "节点当前不满足自动重登条件",
  boot_relogin_plan_stale: "自动重登检测计划已失效，等待下次启动重试",
  boot_relogin_already_attempted: "本轮启动已执行过自动重登尝试",
  pending_attempt_unconfirmed: "上次已发密重登结果未确认，已暂停自动重登",
  pending_unconfirmed: "已发密重登结果未确认，待人工核对",
  package_mismatch: "目标游戏包名与绑定模板不匹配",
  unattended_missing_success_evidence: "无人值守重登缺少有效的成功界面校验步骤",
  saved_credential_missing: "节点安全凭据库中不存在已保存的账号密码",
  login_guard_triggered: "命中异常守卫（如验证码/密码错误）",
  explicit_pause_step: "无人值守模式遇到人工暂停步骤",
  step_timeout_manual: "无人值守模式步骤超时触发人工接管",
  repeated_password_input: "检测到重复输入密码，已中止以防误锁账号",
  login_step_no_point: "未找到可点击的目标坐标或控件",
  already_logged_in: "节点当前已有已登录的账号，请先退出旧账号后再执行登号",
  login_state_detect_timeout: "登录态前置检测超时，未检测到登录界面特征",
  login_state_ambiguous: "同时匹配到已登录和掉登录特征，无法判定登录界面",
  relogin_timeout: "托管自动重登超时（90s）",
  relogin_failed: "托管自动重登执行失败",
  credential_session_missing_or_expired: "一次性内存登录凭据缺失或已过期，请重新输入账号密码",
  credential_session_expired: "一次性内存登录凭据已过期或后端重启已清空，请重新发起自动登号",
  manual_intervention_timeout: "等待人工直播接管超时，已安全关机退出",
  manual_intervention_unavailable: "当前环境不支持人工接管交互",
  template_not_found: "找不到指定的登号动作模板",
  template_not_executable: "登号模板尚未配置任何有效点击/输入/校验步骤，请先完善模板",
  template_assets_missing: "登号模板引用的参考图素材缺失，请先在「登号模板」补齐",
  template_assets_payload_too_large: "模板引用的参考图总体积超过单次派发上限（600 KB），请裁剪更紧凑的按钮或图标小图",
  game_package_not_found: "客机未找到匹配的游戏包名，请检查模板适用包名或客机安装状态",
  login_step_timeout: "自动登号步骤超时未找到目标界面元素",
  non_ascii_input_unsupported: "账号或密码包含非 ASCII 字符，请改用直播窗手工输入",
  input_text_failed: "输入凭据文本失败（命令已脱敏）",
  apk_tools_missing: "缺少 Android SDK 工具（仅禁用 APK）",
  apk_unreadable: "APK 包结构不可读或超出 ZIP 安全限额",
  apk_signature_invalid_for_api: "APK 在目标 Android API 下验签失败",
  apk_signature_mismatch: "已装包签名与上传包不兼容（Debug 与 Release 不可互更）",
  apk_abi_incompatible: "APK 与客机 CPU ABI 不兼容",
  apk_min_sdk_incompatible: "客机 Android API 低于 APK 最低要求",
  apk_downgrade_forbidden: "禁止降级安装低于客机已装版本的 APK",
  apk_package_unconfirmed: "客机安装结果与物料版本不一致",
  apk_install_failed: "APK 安装执行失败",
  instance_root_unknown: "无法确认实例级 Root 状态",
  instance_root_not_idle: "实例非空闲，无法切换实例级 Root",
  artifact_prefetch_failed: "物料预拉缓存失败",
  artifact_in_use: "物料正被未结束的运维任务引用，无法删除",
  artifact_too_large: "物料超出上传大小上限（APK ≤ 300 MiB，脚本 ≤ 64 MiB）",
  artifact_media_type: "上传媒体类型必须为 application/octet-stream",
  artifact_filename_invalid: "物料文件名或小写后缀不符合所选类型",
  artifact_empty: "上传的脚本内容为空",
  artifact_not_found: "物料不存在或已被删除",
  artifact_identity_mismatch: "物料 SHA-256 摘要或长度与登记版本不一致",
  artifact_kind_mismatch: "物料类型与所选分发任务不匹配",
  artifact_blob_invalid: "物料文件缺失或大小异常",
  artifact_storage_unsafe: "物料存储路径不安全（非普通文件或目录）",
  artifact_download_forbidden: "Core 缺少有效的物料预拉授权",
  artifact_cache_unsafe: "Core 物料缓存路径不安全",
  artifact_cache_missing: "Core 物料缓存缺失或长度不符",
  artifact_cache_invalid: "Core 物料缓存校验未通过",
  artifact_https_required: "非回环物料下载必须使用 HTTPS 并校验证书",
  artifact_backend_url_invalid: "Core 物料后端地址无效",
  artifact_cache_full: "Core 物料缓存空间不足（上限 2 GiB）",
  artifact_download_failed: "Core 拉取物料失败",
  executor_script_conflict: "存在多份同名脚本且当前选中项未命中，已拒绝盲覆",
  executor_file_unverified: "执行器文件 UID/GID、权限、SELinux 标签或 SHA-256 无法核验，已拒绝发布",
  executor_not_installed: "客机未安装 XX_Executor",
  executor_adb_root_required: "无法验证客机 ADB 维护通道为 UID 0",
  executor_preferences_invalid: "执行器偏好文件 executor.xml 无效或超限",
  unknown_core: "目标 Core 未配置",
  core_offline_or_unsupported: "目标 Core 离线或版本不支持该维护能力",
  inspection_unavailable: "无法获取目标 Core 状态探测",
  recovery_required: "目标 Core 存在待恢复维护任务",
  toolkit_unavailable: "独立工具包不可用或能力受限",
  unknown_target: "目标节点在实机或配置中不存在",
  unknown_template_node: "指定的源虚拟机编号在宿主机实例列表中不存在",
  unknown_remove_node: "指定的待删除虚拟机在宿主机实例列表中不存在",
  notification_policy_references_node: "该虚拟机对应节点被通知策略单独引用，请先调整通知策略后再删除",
  cannot_remove_last_ldp_node: "不能注销系统中最后一个已登记的 LDP 节点（至少需保留 1 个节点，或取消同步注销）",
  cannot_remove_base_vm: "0 号基础虚拟机不可删除",
  config_guard_rename_unsupported: "当前 Core 版本不支持在线修改虚拟机名称，请升级 Core",
  maintenance_overlap: "目标节点与未结束的维护任务重叠",
  records_unavailable: "录制启动配置 (.record) 不可用",
  proxy_binding_unavailable: "代理绑定参数不可用",
  // Stage 8A/8B disk maintenance conflicts, runtime codes & tool refusals
  disk_tx_protocol_unsupported: "工具包磁盘事务协议过旧（需升级至 Stage 7 v2）",
  unknown_disk_target: "精确磁盘地址与实机扫描结果不符",
  maintenance_window_ending: "维护窗即将结束，已停止启动新盘",
  backup_not_retained: "备份不在保留态或未通过校验",
  backup_boot_unverified: "替换盘尚未通过启动验活，禁止清理备份",
  backup_target_running: "目标实例仍在运行，须先关机后再清理备份",
  backup_disk_changed: "实机磁盘路径或 UUID 已变化",
  host_draining: "宿主机排空中",
  external_instance_manager: "检测到外部雷电多开器运行，拒绝强杀并保持排空",
  unmanaged_running_instances: "存在非纳管运行实例，拒绝强杀并保持排空",
  retirement_unconfirmed: "实例双进程退场未确认，已阻断磁盘操作",
  disk_result_unconfirmed: "单盘工具结果未确认，请先执行现场恢复",
  core_restarted: "执行期间 Core 发生重启，需核对现场",
  awaiting_core: "等待 Core 上线与对账",
  awaiting_recovery: "等待现场恢复",
  awaiting_slot: "等待可用槽位",
  awaiting_reconciliation: "断线对账中（保持占位）",
  outcome_unconfirmed: "操作结果未确认",
  operation_failed: "维护操作失败",
  dirty_ext4_with_unproven_duplicate_gte: "脏 ext4 叠加未证重复 GTE（硬拒绝，禁止写盘）",
  duplicate_gte_multiple_live: "重复 GTE 存在多处有效引用（USED/USED 硬拒绝）",
  duplicate_gte_repair_disabled: "检测到重复 GTE，但未启用自动修复",
  ext4_dirty: "ext4 文件系统存在脏标记（未启用修复）",
  ext4_repair_failed: "ext4 文件系统修复失败",
  invalid_image: "磁盘镜像无效或已损坏",
  disk_error: "磁盘读取或处理异常",
  disk_operation_failed: "磁盘工具执行失败",
  disk_refused: "磁盘安全闸门已拒绝",
  core_transport_insecure: "非本机回环 Core 必须使用 HTTPS/WSS 才能传输登录凭据",
  screencap_timeout: "客机抓图超时",
  screencap_failed: "客机抓图失败",
};

export const OPS_PREVIEW_WARNING_LABELS: Record<string, string> = {
  running_instances_will_drain: "受影响的在跑实例将在进入维护前按准入栅栏排空或等待切换。",
  backup_deleted_after_publish: "已关闭保留本次发布备份；发布校验通过后将自动删除新备份（原历史备份不受影响）。",
  root_dialog_auto_click_enabled:
    "安装后会启动应用并通过 ADB 控件识别尝试自动勾选「永久记住选择」并点击「允许」（XX_Executor 会尝试触发 Root 探测并复核记忆，通用 APK 仅监听启动弹窗）；未触发或失败不影响已成功安装的 APK。",
  app_su_requires_manual_confirmation: "雷电 5 首次应用级提权须人工点击「超级用户请求 → 永久记住选择」，系统不会伪造单应用授权绿灯。",
  instance_root_mode_may_change: "已勾选停机启用实例级 Root，维护流程将在目标停机态修改 leidian<N>.config 的 basicSettings.rootMode=true 后再拉起。",
  unselected_duplicate_scripts_may_be_deleted: "已勾选清理未选中的冗余同名副本，原位替换并复核通过后将删除多余副本及已变空的 UUID 子目录。",
};

export const ROOT_FOUR_STATE_GUIDE: ReadonlyArray<{ title: string; detail: string }> = [
  { title: "实例级 rootMode", detail: "对应 leidian<N>.config 的 basicSettings.rootMode，停机态才可安全切换。" },
  { title: "ADB 维护通道", detail: "仅代表 maintenance shell id -u 是否为 0，不等同于单应用已获 SU。" },
  { title: "单应用 SU 授权", detail: "未勾选自动点击时需人工确认「超级用户请求 → 永久记住选择」；控制台不会伪造绿灯。" },
  { title: "执行器记忆偏好", detail: "读取 XX_Executor 的 preferredBackend，仅在 ROOT 且可读时回报。" },
];

export const EXECUTOR_SCRIPT_DEPLOY_NOTICE =
  "脚本部署成功仅表示目标文件已原位核验落盘（维护期不自动拉起运行），不等同于旧版 .record 自动化已适配新版执行器。";

export function resolveOpsErrorCodeLabel(code: string | null | undefined): string {
  if (!code) return "未知错误";
  const trimmed = code.trim();
  if (!trimmed) return "未知错误";
  return OPS_ERROR_CODE_LABELS[trimmed] ?? trimmed;
}

export function resolveOpsWarningLabel(code: string | null | undefined): string {
  if (!code) return "—";
  const trimmed = code.trim();
  if (!trimmed) return "—";
  return OPS_PREVIEW_WARNING_LABELS[trimmed] ?? trimmed;
}

export function extractOpsErrorCodeAndMessage(error: unknown): { code: string; message: string } | null {
  if (!(error instanceof HttpStatusError)) return null;
  const detail = error.detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const record = detail as { code?: unknown; message?: unknown };
    if (typeof record.code === "string" && record.code.trim()) {
      return {
        code: record.code.trim(),
        message: typeof record.message === "string" ? record.message.trim() : "",
      };
    }
  }
  return null;
}

export function detectArtifactKindFromFilename(filename: string): ArtifactKind | null {
  const trimmed = filename.trim();
  if (trimmed.endsWith(".apk")) return "apk";
  if (trimmed.endsWith(".xsp")) return "xsp";
  if (trimmed.endsWith(".lua")) return "lua";
  return null;
}

function utf8ByteLength(text: string): number {
  if (typeof TextEncoder !== "undefined") {
    return new TextEncoder().encode(text).length;
  }
  return unescape(encodeURIComponent(text)).length;
}

const WINDOWS_RESERVED_BASENAME = /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i;
const ILLEGAL_FILENAME_CHARS = /[<>:"/\\|?*\x00-\x1f\x7f]/;

export type ArtifactValidationResult =
  | { ok: true; kind: ArtifactKind; filename: string; maxBytes: number }
  | { ok: false; code: string; message: string };

export function validateArtifactFile(
  file: { name: string; size: number },
  options: { apkToolsAvailable?: boolean; missingTools?: string[] } = {},
): ArtifactValidationResult {
  const filename = file.name.trim();
  if (!filename) {
    return { ok: false, code: "artifact_filename_invalid", message: "请选择有效的物料文件。" };
  }
  const kind = detectArtifactKindFromFilename(filename);
  if (!kind) {
    return {
      ok: false,
      code: "artifact_filename_invalid",
      message: "仅支持严格小写后缀 .apk、.xsp 或 .lua 文件。",
    };
  }
  const suffix = `.${kind}`;
  if (
    filename === suffix
    || filename.startsWith(".")
    || filename.startsWith(" ")
    || ILLEGAL_FILENAME_CHARS.test(filename)
    || WINDOWS_RESERVED_BASENAME.test(filename)
    || utf8ByteLength(filename) > ARTIFACT_FILENAME_MAX_UTF8_BYTES
  ) {
    return {
      ok: false,
      code: "artifact_filename_invalid",
      message: "文件名不合法（含非法字符、保留名、以点/空格开头或超过 180 UTF-8 字节）。",
    };
  }
  if (kind === "apk" && options.apkToolsAvailable === false) {
    const missing = options.missingTools && options.missingTools.length > 0
      ? `：${options.missingTools.join("、")}`
      : "";
    return {
      ok: false,
      code: "apk_tools_missing",
      message: `后端缺少 Android SDK 工具${missing}，当前仅禁用 .apk 上传与安装；.xsp / .lua 脚本仍可正常使用。`,
    };
  }
  if (!Number.isFinite(file.size) || file.size <= 0) {
    return {
      ok: false,
      code: kind === "apk" ? "apk_unreadable" : "artifact_empty",
      message: kind === "apk" ? "APK 文件为空。" : "脚本文件为空。",
    };
  }
  const maxBytes = kind === "apk" ? APK_MAX_BYTES : SCRIPT_MAX_BYTES;
  if (file.size > maxBytes) {
    const maxLabel = kind === "apk" ? "300 MiB" : "64 MiB";
    return {
      ok: false,
      code: "artifact_too_large",
      message: `文件体积 ${formatArtifactSize(file.size)} 超过上限（${kind.toUpperCase()} ≤ ${maxLabel}）。`,
    };
  }
  return { ok: true, kind, filename, maxBytes };
}

export function buildArtifactUploadSearchParams(params: {
  filename: string;
  kind: ArtifactKind;
  display_name?: string;
  note?: string;
}): URLSearchParams {
  const query = new URLSearchParams();
  query.set("filename", params.filename.trim());
  query.set("kind", params.kind);
  const displayName = params.display_name?.trim();
  if (displayName) {
    query.set("display_name", displayName.slice(0, ARTIFACT_DISPLAY_NAME_MAX_LENGTH));
  }
  const note = params.note?.trim();
  if (note) {
    query.set("note", note.slice(0, ARTIFACT_NOTE_MAX_LENGTH));
  }
  return query;
}

export function formatArtifactSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const kib = bytes / 1024;
  if (kib < 1024) return `${kib.toFixed(kib >= 100 ? 0 : 1)} KiB`;
  const mib = kib / 1024;
  if (mib < 1024) return `${mib.toFixed(mib >= 100 ? 0 : 1)} MiB`;
  return `${(mib / 1024).toFixed(2)} GiB`;
}

export function formatShortSha256(sha256: string | null | undefined, length = 10): string {
  if (!sha256) return "—";
  return sha256.length > length ? sha256.slice(0, length) : sha256;
}

export function isApkArtifact(artifact: Pick<OpsArtifact, "kind">): boolean {
  return artifact.kind === "apk";
}

export function isScriptArtifact(artifact: Pick<OpsArtifact, "kind">): boolean {
  return artifact.kind === "xsp" || artifact.kind === "lua";
}

export function getApkMetadata(artifact: OpsArtifact): ArtifactApkMetadata | null {
  if (artifact.kind !== "apk" || !artifact.metadata || typeof artifact.metadata !== "object") return null;
  const meta = artifact.metadata as Partial<ArtifactApkMetadata>;
  if (typeof meta.package_name !== "string") return null;
  return {
    package_name: meta.package_name,
    version_code: typeof meta.version_code === "number" ? meta.version_code : 0,
    version_name: typeof meta.version_name === "string" ? meta.version_name : "—",
    min_sdk: typeof meta.min_sdk === "number" ? meta.min_sdk : 0,
    supported_abis: Array.isArray(meta.supported_abis) ? meta.supported_abis.map(String) : [],
    requested_permissions: Array.isArray(meta.requested_permissions) ? meta.requested_permissions.map(String) : [],
    signing_certificate_digest: typeof meta.signing_certificate_digest === "string" ? meta.signing_certificate_digest : "",
    verified_for_api: typeof meta.verified_for_api === "number" ? meta.verified_for_api : 25,
  };
}

export function getScriptExt(artifact: OpsArtifact): string {
  if (artifact.metadata && typeof artifact.metadata === "object") {
    const ext = (artifact.metadata as { script_ext?: unknown }).script_ext;
    if (typeof ext === "string" && ext) return ext;
  }
  return `.${artifact.kind}`;
}

export function filterArtifactsByCreatorMode(
  artifacts: OpsArtifact[],
  mode: OpsCreatorMode | "all",
): OpsArtifact[] {
  if (mode === "apk") return artifacts.filter(isApkArtifact);
  if (mode === "script") return artifacts.filter(isScriptArtifact);
  if (mode === "guest_trim" || mode === "disk_compact") return [];
  return artifacts;
}

export function formatArtifactError(
  error: unknown,
  action: "list" | "upload" | "delete" = "list",
): string {
  if (error instanceof HttpStatusError) {
    const structured = extractOpsErrorCodeAndMessage(error);
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (structured) {
      const label = resolveOpsErrorCodeLabel(structured.code);
      if (structured.message) return `${label}（${structured.code}）：${structured.message}`;
      return `${label}（${structured.code}）`;
    }
    if (error.status === 413) return resolveOpsErrorCodeLabel("artifact_too_large");
    if (error.status === 415) return resolveOpsErrorCodeLabel("artifact_media_type");
    if (error.status === 409 && action === "delete") return resolveOpsErrorCodeLabel("artifact_in_use");
    if (error.status === 404) return resolveOpsErrorCodeLabel("artifact_not_found");
    if (error.status === 503) {
      return action === "upload"
        ? "物料库或 Android SDK 工具暂不可用，请检查配置后重试。"
        : "物料服务暂不可用，请稍后重试。";
    }
    const detail = extractDetailString(error);
    return detail ? `操作失败（HTTP ${error.status}）：${detail}` : `操作失败（HTTP ${error.status}）。`;
  }
  if (error instanceof DOMException && error.name === "AbortError") {
    return action === "upload" ? "已取消上传。" : "请求已取消。";
  }
  if (error instanceof DOMException && error.name === "TimeoutError") {
    return action === "upload" ? "上传超时（300s），请检查网络或文件大小后重试。" : "请求超时，请稍后重试。";
  }
  return error instanceof Error && error.message ? error.message : "操作失败，请检查网络连接。";
}

export function buildApkInstallPayload({
  artifact,
  targets,
  grantBasicPermissions = false,
  checkOrEnableRoot = false,
  confirmEnableInstanceRoot = false,
  autoGrantRootDialog = false,
  concurrency,
}: {
  artifact: Pick<OpsArtifact, "id" | "sha256">;
  targets: Array<{ core_id: string; node_id: number }>;
  grantBasicPermissions?: boolean;
  checkOrEnableRoot?: boolean;
  confirmEnableInstanceRoot?: boolean;
  autoGrantRootDialog?: boolean;
  concurrency?: number;
}): OpsRequest {
  const enableRootCheck = Boolean(checkOrEnableRoot);
  const params: Record<string, unknown> = {
    artifact_id: artifact.id,
    sha256: artifact.sha256,
    grant_basic_permissions: Boolean(grantBasicPermissions),
    check_or_enable_root: enableRootCheck,
    confirm_enable_instance_root: enableRootCheck && Boolean(confirmEnableInstanceRoot),
  };
  if (enableRootCheck && autoGrantRootDialog) {
    params.auto_grant_root_dialog = true;
  }
  if (
    typeof concurrency === "number"
    && Number.isInteger(concurrency)
    && concurrency >= 1
    && concurrency <= 12
  ) {
    params.concurrency = concurrency;
  }
  return {
    kind: "apk_install",
    targets: targets.map((target) => ({ core_id: target.core_id, node_id: target.node_id })),
    params,
  };
}

export function buildExecutorScriptPushPayload({
  artifact,
  targets,
  setAsSelected = false,
  cleanupDuplicateCopies = false,
  concurrency,
}: {
  artifact: Pick<OpsArtifact, "id" | "sha256">;
  targets: Array<{ core_id: string; node_id: number }>;
  setAsSelected?: boolean;
  cleanupDuplicateCopies?: boolean;
  concurrency?: number;
}): OpsRequest {
  const params: Record<string, unknown> = {
    artifact_id: artifact.id,
    sha256: artifact.sha256,
    set_as_selected: Boolean(setAsSelected),
    cleanup_duplicate_copies: Boolean(cleanupDuplicateCopies),
  };
  if (
    typeof concurrency === "number"
    && Number.isInteger(concurrency)
    && concurrency >= 1
    && concurrency <= 12
  ) {
    params.concurrency = concurrency;
  }
  return {
    kind: "executor_script_push",
    targets: targets.map((target) => ({ core_id: target.core_id, node_id: target.node_id })),
    params,
  };
}

export function resolveApkPermissionStatusMeta(status: ApkPermissionStatus | string): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (status) {
    case "granted":
      return { label: "已授予", squareTone: "green", className: "is-succeeded" };
    case "skipped_not_requested":
      return { label: "未声明（跳过）", squareTone: "gray", className: "is-stopped" };
    case "skipped_unsupported_api":
      return { label: "API 不支持（跳过）", squareTone: "gray", className: "is-stopped" };
    case "failed":
    default:
      return { label: "授予失败", squareTone: "red", className: "is-failed" };
  }
}

export const AUTO_GRANT_OUTCOME_LABELS: Record<AutoGrantRootOutcome, string> = {
  instance_root_disabled: "实例 Root 未开启（未尝试）",
  adb_root_unavailable: "ADB 维护通道非 UID 0（未尝试）",
  budget_exhausted: "剩余维护时间不足（未尝试）",
  cancelled: "已取消自动确认",
  launcher_not_found: "未找到或无法启动主界面",
  dialog_not_triggered: "等待期间未弹出授权窗口",
  dialog_mismatch: "弹窗控件与雷电 5 已验证模板不符",
  timed_out: "自动确认超时",
  command_failed: "ADB 命令或控件树读取失败",
  verification_failed: "已点允许，但未证实 XX_Executor 连接 ROOT",
  granted_and_remembered: "已永久允许并核实 XX_Executor 连接 ROOT",
  allow_clicked_unverified: "已点永久允许（通用应用未验证）",
};

export function resolveAutoGrantOutcomeLabel(
  outcome: AutoGrantRootOutcome | string | null | undefined,
): string {
  if (!outcome) return "—";
  const trimmed = String(outcome).trim();
  if (!trimmed) return "—";
  return (AUTO_GRANT_OUTCOME_LABELS as Record<string, string>)[trimmed] ?? trimmed;
}

export function resolveAutoGrantOutcomeMeta(
  outcome: AutoGrantRootOutcome | string | null | undefined,
): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  const trimmed = outcome ? String(outcome).trim() : "";
  const label = resolveAutoGrantOutcomeLabel(trimmed);
  switch (trimmed) {
    case "granted_and_remembered":
      return { label, squareTone: "green", className: "is-succeeded" };
    case "allow_clicked_unverified":
      return { label, squareTone: "yellow", className: "is-degraded" };
    case "instance_root_disabled":
    case "cancelled":
    case "dialog_not_triggered":
      return { label, squareTone: "gray", className: "is-stopped" };
    case "adb_root_unavailable":
    case "budget_exhausted":
    case "launcher_not_found":
    case "dialog_mismatch":
    case "timed_out":
    case "command_failed":
    case "verification_failed":
      return { label, squareTone: "red", className: "is-failed" };
    default:
      return { label, squareTone: "gray", className: "is-stopped" };
  }
}

export function resolveAppSuGrantStatusMeta(status: AppSuGrantStatus | string | null | undefined): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (status) {
    case "auto_granted_and_remembered":
      return {
        label: "已自动允许并永久记住",
        squareTone: "green",
        className: "is-succeeded",
      };
    case "auto_grant_failed":
      return {
        label: "自动点击未完成（需人工确认）",
        squareTone: "red",
        className: "is-failed",
      };
    case "remembered_unverified":
      return {
        label: "已记忆 ROOT 偏好（单应用授权未核验）",
        squareTone: "yellow",
        className: "is-degraded",
      };
    case "requires_first_manual_confirm":
      return {
        label: "须人工首次点击「超级用户请求 → 永久记住选择」",
        squareTone: "orange",
        className: "is-running",
      };
    case "instance_root_disabled":
      return {
        label: "实例级 Root 未启用",
        squareTone: "gray",
        className: "is-stopped",
      };
    default:
      return {
        label: status ? String(status) : "未知",
        squareTone: "gray",
        className: "is-stopped",
      };
  }
}

export function resolveVerificationChannelLabel(
  channel: ExecutorScriptVerificationChannel | string | null | undefined,
): string {
  if (channel === "run_as") return "run-as（Debug 包）";
  if (channel === "adb_root") return "ADB Root（Release 包）";
  return channel ? String(channel) : "—";
}

export function resolveSelinuxModeLabel(
  mode: ExecutorSelinuxMode | string | null | undefined,
): string {
  switch (mode) {
    case "disabled":
      return "disabled（已确认关闭）";
    case "enforcing":
      return "enforcing";
    case "permissive":
      return "permissive";
    case "unknown":
    default:
      return mode ? String(mode) : "unknown";
  }
}

export function parseArtifactPrefetchResult(
  result: Record<string, unknown> | null | undefined,
): ArtifactPrefetchResult | null {
  if (!result || typeof result !== "object") return null;
  if (typeof result.artifact_id !== "string" || typeof result.sha256 !== "string") return null;
  return {
    ok: Boolean(result.ok),
    artifact_id: result.artifact_id,
    sha256: result.sha256,
    size_bytes: typeof result.size_bytes === "number" ? result.size_bytes : 0,
    cache_hit: Boolean(result.cache_hit),
  };
}

export function parseApkInstallResult(
  result: Record<string, unknown> | null | undefined,
): ApkInstallResult | null {
  if (!result || typeof result !== "object") return null;
  if (typeof result.package_name !== "string") return null;
  const rawPerms = result.permissions && typeof result.permissions === "object"
    ? (result.permissions as Record<string, unknown>)
    : {};
  const permissions: ApkInstallResult["permissions"] = {};
  for (const [key, value] of Object.entries(rawPerms)) {
    if (value && typeof value === "object" && "status" in value) {
      const entry = value as { status?: unknown; message?: unknown };
      permissions[key] = {
        status: String(entry.status ?? "failed") as ApkPermissionStatus,
        ...(typeof entry.message === "string" && entry.message ? { message: entry.message } : {}),
      };
    }
  }
  const rawRoot = result.root && typeof result.root === "object"
    ? (result.root as Record<string, unknown>)
    : null;
  const root: ApkInstallResult["root"] = rawRoot
    ? {
        instance_root_mode: Boolean(rawRoot.instance_root_mode),
        adb_root_uid0: Boolean(rawRoot.adb_root_uid0),
        app_su_grant_status: String(rawRoot.app_su_grant_status ?? "instance_root_disabled") as AppSuGrantStatus,
        executor_preferred_backend: typeof rawRoot.executor_preferred_backend === "string"
          ? rawRoot.executor_preferred_backend
          : null,
        auto_grant_attempted: typeof rawRoot.auto_grant_attempted === "boolean"
          ? rawRoot.auto_grant_attempted
          : false,
        auto_grant_outcome: typeof rawRoot.auto_grant_outcome === "string" && rawRoot.auto_grant_outcome.trim()
          ? rawRoot.auto_grant_outcome.trim()
          : null,
        auto_grant_detail: typeof rawRoot.auto_grant_detail === "string" && rawRoot.auto_grant_detail.trim()
          ? rawRoot.auto_grant_detail.trim()
          : null,
      }
    : null;
  return {
    ok: Boolean(result.ok),
    artifact_id: typeof result.artifact_id === "string" ? result.artifact_id : "",
    sha256: typeof result.sha256 === "string" ? result.sha256 : "",
    package_name: result.package_name,
    version_code: typeof result.version_code === "number" ? result.version_code : 0,
    version_name: typeof result.version_name === "string" ? result.version_name : "—",
    last_update_time: typeof result.last_update_time === "string" ? result.last_update_time : null,
    device_api: typeof result.device_api === "number" ? result.device_api : 0,
    device_abis: Array.isArray(result.device_abis) ? result.device_abis.map(String) : [],
    signing_certificate_digest: typeof result.signing_certificate_digest === "string"
      ? result.signing_certificate_digest
      : "",
    reinstalled: Boolean(result.reinstalled),
    permissions,
    root,
  };
}

export function parseExecutorScriptPushResult(
  result: Record<string, unknown> | null | undefined,
): ExecutorScriptPushResult | null {
  if (!result || typeof result !== "object") return null;
  if (typeof result.target_path !== "string") return null;
  return {
    ok: Boolean(result.ok),
    artifact_id: typeof result.artifact_id === "string" ? result.artifact_id : "",
    sha256: typeof result.sha256 === "string" ? result.sha256 : "",
    target_path: result.target_path,
    selected_script: typeof result.selected_script === "string" ? result.selected_script : null,
    selection_changed: Boolean(result.selection_changed),
    duplicate_copies_preserved: Array.isArray(result.duplicate_copies_preserved)
      ? result.duplicate_copies_preserved.map(String)
      : [],
    duplicate_copies_removed: Array.isArray(result.duplicate_copies_removed)
      ? result.duplicate_copies_removed.map(String)
      : [],
    verification_channel: (result.verification_channel === "run_as" ? "run_as" : "adb_root") as ExecutorScriptVerificationChannel,
    uid_gid: typeof result.uid_gid === "string" ? result.uid_gid : "—",
    mode: typeof result.mode === "string" ? result.mode : "—",
    selinux_mode: (typeof result.selinux_mode === "string" ? result.selinux_mode : "unknown") as ExecutorSelinuxMode,
    selinux_context: typeof result.selinux_context === "string" ? result.selinux_context : null,
  };
}

/* -------------------------------------------------------------------------- */
/* Stage 8B — Disk Audit, Compact, Schedule & Backup Cleanup Helpers          */
/* -------------------------------------------------------------------------- */

export const DISK_TX_MIN_PROTOCOL_VERSION = 2;
export const DISK_HHMM_PATTERN = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
export const DISK_BACKUP_ID_PATTERN = /^[a-f0-9]{32}$/;

export type DiskCompactOptions = {
  minSavingsMib: number;
  repairDuplicateGte: boolean;
  repairExt4: boolean;
  keepBackup: boolean;
  compressSystem: boolean;
};

export const DEFAULT_DISK_COMPACT_OPTIONS: DiskCompactOptions = {
  minSavingsMib: 64,
  repairDuplicateGte: true,
  repairExt4: true,
  keepBackup: true,
  compressSystem: false,
};

export function isDiskTxProtocolSupported(version: number | null | undefined): boolean {
  return typeof version === "number" && Number.isInteger(version) && version >= DISK_TX_MIN_PROTOCOL_VERSION;
}

export function formatDiskBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const kib = bytes / 1024;
  if (kib < 1024) return `${kib.toFixed(kib >= 100 ? 0 : 1)} KiB`;
  const mib = kib / 1024;
  if (mib < 1024) return `${mib.toFixed(mib >= 100 ? 0 : 1)} MiB`;
  const gib = mib / 1024;
  if (gib < 1024) return `${gib.toFixed(2)} GiB`;
  return `${(gib / 1024).toFixed(2)} TiB`;
}

export function formatSignedDiskBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes)) return "—";
  if (bytes === 0) return "0 B";
  const sign = bytes > 0 ? "+" : "-";
  return `${sign}${formatDiskBytes(Math.abs(bytes))}`;
}

export function formatDiskAuditStatusMeta(
  status: string | null | undefined,
  refusalCode?: string | null,
): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
  isDanger: boolean;
} {
  const normalized = (status ?? "").trim().toLowerCase();
  const hasRefusal = Boolean(refusalCode && refusalCode.trim());
  if (normalized === "recovery_required" || refusalCode === "recovery_required") {
    return { label: "需恢复", squareTone: "red", className: "is-recovery", isDanger: true };
  }
  if (normalized === "refused" || hasRefusal) {
    return { label: "已拒绝", squareTone: "red", className: "is-failed", isDanger: true };
  }
  if (normalized === "error" || normalized === "failed") {
    return { label: "失败", squareTone: "red", className: "is-failed", isDanger: true };
  }
  if (normalized === "compacted" || normalized === "succeeded" || normalized === "ok") {
    return { label: normalized === "compacted" ? "已瘦身" : "正常", squareTone: "green", className: "is-succeeded", isDanger: false };
  }
  if (normalized === "repaired") {
    return { label: "已修复", squareTone: "green", className: "is-succeeded", isDanger: false };
  }
  if (normalized === "audited" || normalized === "projected" || normalized === "clean") {
    return { label: "已审计", squareTone: "green", className: "is-succeeded", isDanger: false };
  }
  if (normalized === "skipped" || normalized === "below_threshold") {
    return { label: "已跳过", squareTone: "gray", className: "is-stopped", isDanger: false };
  }
  return {
    label: status?.trim() || "未知",
    squareTone: "yellow",
    className: "is-degraded",
    isDanger: false,
  };
}

export function resolveDecisionPointLabel(point: string | null | undefined): string {
  switch (point) {
    case "candidate_uncommitted":
      return "候选未提交";
    case "publish_intent":
      return "准备发布";
    case "publish_verified":
      return "发布已核验";
    default:
      return point?.trim() || "—";
  }
}

export function resolveDiskBackupKindLabel(kind: string | null | undefined): string {
  switch (kind) {
    case "compact_bak":
      return "瘦身原盘备份 (.vmdk.bak)";
    case "pre_fsck":
      return "fsck 前备份 (_ld5_pre_fsck_backup)";
    default:
      return kind?.trim() || "未知备份类型";
  }
}

export function resolveDiskBackupStatusMeta(status: string | null | undefined): {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
} {
  switch (status) {
    case "retained":
      return { label: "保留中", squareTone: "yellow", className: "is-degraded" };
    case "cleaned":
      return { label: "已清理", squareTone: "green", className: "is-succeeded" };
    case "missing":
      return { label: "文件已缺失", squareTone: "gray", className: "is-stopped" };
    default:
      return { label: status?.trim() || "未知", squareTone: "gray", className: "is-stopped" };
  }
}

export function isBackupEligibleForCleanup(
  backup: Pick<DiskBackupRow, "status" | "verified" | "post_replace_boot_verified">,
): { eligible: boolean; reason: string } {
  if (backup.status !== "retained") {
    const reason = backup.status === "cleaned"
      ? "已完成清理"
      : backup.status === "missing"
        ? "备份文件已缺失"
        : `非保留状态（${backup.status}）`;
    return { eligible: false, reason };
  }
  if (!backup.verified) {
    return { eligible: false, reason: "备份完整性尚未核验" };
  }
  if (!backup.post_replace_boot_verified) {
    return { eligible: false, reason: "需先启动该实例验活后再关机清理" };
  }
  return { eligible: true, reason: "" };
}

export function summarizeSelectedBackups(
  backups: DiskBackupRow[],
  selectedIds: ReadonlySet<string>,
): {
  count: number;
  totalAllocatedBytes: number;
  totalLogicalBytes: number;
  eligibleCount: number;
  unverifiedCount: number;
  cleanedCount: number;
  retainedAllocatedBytes: number;
} {
  let count = 0;
  let totalAllocatedBytes = 0;
  let totalLogicalBytes = 0;
  let eligibleCount = 0;
  let unverifiedCount = 0;
  let cleanedCount = 0;
  let retainedAllocatedBytes = 0;

  for (const backup of backups) {
    if (backup.status === "retained") {
      retainedAllocatedBytes += Number.isFinite(backup.allocated_bytes) ? backup.allocated_bytes : 0;
      if (!backup.post_replace_boot_verified) unverifiedCount += 1;
    } else if (backup.status === "cleaned") {
      cleanedCount += 1;
    }
    const { eligible } = isBackupEligibleForCleanup(backup);
    if (!eligible) continue;
    eligibleCount += 1;
    if (selectedIds.has(backup.id)) {
      count += 1;
      totalAllocatedBytes += Number.isFinite(backup.allocated_bytes) ? backup.allocated_bytes : 0;
      totalLogicalBytes += Number.isFinite(backup.size_bytes) ? backup.size_bytes : 0;
    }
  }

  return {
    count,
    totalAllocatedBytes,
    totalLogicalBytes,
    eligibleCount,
    unverifiedCount,
    cleanedCount,
    retainedAllocatedBytes,
  };
}

export function validateDiskCompactSchedule(
  schedule: DiskCompactScheduleConfig,
): { valid: boolean; errors: Record<string, string> } {
  const errors: Record<string, string> = {};

  if (!DISK_HHMM_PATTERN.test(schedule.window_start)) {
    errors.window_start = "开始时间须为 HH:MM（00:00–23:59）";
  }
  if (!DISK_HHMM_PATTERN.test(schedule.window_end)) {
    errors.window_end = "结束时间须为 HH:MM（00:00–23:59）";
  }
  if (!errors.window_start && !errors.window_end && schedule.window_end <= schedule.window_start) {
    errors.window_end = "结束时间必须晚于开始时间（不支持跨午夜窗口）";
  }
  if (!Number.isInteger(schedule.interval_days) || schedule.interval_days < 1) {
    errors.interval_days = "间隔天数须为 ≥ 1 的整数";
  }
  if (
    !Number.isInteger(schedule.drain_timeout_minutes)
    || schedule.drain_timeout_minutes < 1
    || schedule.drain_timeout_minutes > 1440
  ) {
    errors.drain_timeout_minutes = "定时排空超时须为 1–1440 的整数分钟";
  }
  if (
    !Number.isInteger(schedule.min_savings_mib)
    || schedule.min_savings_mib < 1
    || schedule.min_savings_mib > 1048576
  ) {
    errors.min_savings_mib = "最低节省阈值须为 1–1048576 的整数 MiB";
  }
  if (schedule.target_node_ids !== null) {
    if (!Array.isArray(schedule.target_node_ids)) {
      errors.target_node_ids = "目标节点配置格式无效";
    } else {
      const seen = new Set<number>();
      for (const id of schedule.target_node_ids) {
        if (!Number.isInteger(id) || id < 0 || id > 29990) {
          errors.target_node_ids = "节点编号须为 0–29990 的整数";
          break;
        }
        if (seen.has(id)) {
          errors.target_node_ids = "目标节点列表中存在重复编号";
          break;
        }
        seen.add(id);
      }
    }
  }

  return { valid: Object.keys(errors).length === 0, errors };
}

export function buildDiskMaintenancePayload(input: {
  action: DiskActionMode;
  coreId: string;
  nodeIds?: number[];
  disks?: Array<Pick<DiskEntryRow, "node_id" | "vm_uuid" | "disk_type" | "disk_path">>;
  shutdownMode: DiskShutdownMode;
  drainTimeoutMinutes: number;
  options?: DiskCompactOptions;
}): OpsRequest {
  const timeout = Math.min(1440, Math.max(0, Math.floor(Number.isFinite(input.drainTimeoutMinutes) ? input.drainTimeoutMinutes : 45)));
  const params: Record<string, unknown> = {
    shutdown_mode: input.shutdownMode,
    drain_timeout_minutes: timeout,
  };
  if (input.disks && input.disks.length > 0) {
    params.disks = input.disks.map((disk) => ({
      node_id: disk.node_id,
      vm_uuid: disk.vm_uuid,
      disk_type: disk.disk_type,
      disk_path: disk.disk_path,
    }));
  } else if (input.nodeIds && input.nodeIds.length > 0) {
    params.node_ids = [...new Set(input.nodeIds)].sort((a, b) => a - b);
  }
  if (input.action === "disk_compact") {
    const opts = input.options ?? DEFAULT_DISK_COMPACT_OPTIONS;
    params.min_savings_mib = Math.min(
      1048576,
      Math.max(0, Math.floor(Number.isFinite(opts.minSavingsMib) ? opts.minSavingsMib : 64)),
    );
    params.repair_duplicate_gte = Boolean(opts.repairDuplicateGte);
    params.repair_ext4 = Boolean(opts.repairExt4);
    params.keep_backup = Boolean(opts.keepBackup);
    params.compress_system = Boolean(opts.compressSystem);
  }
  return {
    kind: input.action,
    core_ids: [input.coreId],
    params,
  };
}

export function buildDiskBackupCleanupPayload(coreId: string, backupIds: string[]): OpsRequest {
  const uniqueIds = [...new Set(backupIds.map((id) => id.trim()).filter((id) => DISK_BACKUP_ID_PATTERN.test(id)))];
  return {
    kind: "disk_backup_cleanup",
    core_ids: [coreId],
    params: {
      backup_ids: uniqueIds,
    },
  };
}

export function resolveDiskTargetDisplay(
  targetKey: string,
  params: Record<string, unknown> | null | undefined,
): { primary: string; secondary: string } {
  const rawTargets = params && typeof params === "object" ? params._disk_targets : null;
  if (rawTargets && typeof rawTargets === "object" && !Array.isArray(rawTargets)) {
    const entry = (rawTargets as Record<string, unknown>)[targetKey];
    if (entry && typeof entry === "object" && !Array.isArray(entry)) {
      const target = entry as DiskFrozenTarget;
      const parts: string[] = [];
      if (typeof target.node_id === "number") parts.push(`#${target.node_id}`);
      if (typeof target.disk_type === "string" && target.disk_type) parts.push(target.disk_type);
      if (parts.length > 0) {
        return {
          primary: parts.join(" · "),
          secondary: target.host_rel_key || formatShortJobId(targetKey),
        };
      }
    }
  }
  return {
    primary: targetKey,
    secondary: "",
  };
}

export function parseDiskCompactResult(
  result: Record<string, unknown> | null | undefined,
): DiskCompactResult | null {
  if (!result || typeof result !== "object") return null;
  if (!Array.isArray(result.disks) && typeof result.tool !== "string") return null;
  const rawDisks = Array.isArray(result.disks) ? result.disks : [];
  const disks: DiskResultRow[] = rawDisks
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === "object")
    .map((entry) => ({
      node_id: typeof entry.node_id === "number" ? entry.node_id : undefined,
      vm_uuid: typeof entry.vm_uuid === "string" ? entry.vm_uuid : undefined,
      disk_type: typeof entry.disk_type === "string" ? entry.disk_type : undefined,
      disk_path: typeof entry.disk_path === "string" ? entry.disk_path : undefined,
      status: typeof entry.status === "string" ? entry.status : (entry.refusal_code ? "refused" : "unknown"),
      refusal_code: typeof entry.refusal_code === "string" ? entry.refusal_code : null,
      error: typeof entry.error === "string" ? entry.error : null,
      bytes_before: typeof entry.bytes_before === "number" ? entry.bytes_before : null,
      bytes_after: typeof entry.bytes_after === "number" ? entry.bytes_after : null,
      savings_bytes: typeof entry.savings_bytes === "number" ? entry.savings_bytes : null,
      ext4_dirty: typeof entry.ext4_dirty === "boolean" ? entry.ext4_dirty : null,
      duplicate_gte_sectors: typeof entry.duplicate_gte_sectors === "number" ? entry.duplicate_gte_sectors : null,
      duplicate_gte_proven_single_live: typeof entry.duplicate_gte_proven_single_live === "boolean"
        ? entry.duplicate_gte_proven_single_live
        : null,
      decision_point: typeof entry.decision_point === "string" ? entry.decision_point : null,
      tx_id: typeof entry.tx_id === "string" ? entry.tx_id : null,
    }));

  const rawLedger = result.ledger && typeof result.ledger === "object"
    ? (result.ledger as Record<string, unknown>)
    : {};
  const ledger: DiskLedger = {
    logical_saved_bytes: typeof rawLedger.logical_saved_bytes === "number" ? rawLedger.logical_saved_bytes : 0,
    retained_backup_bytes: typeof rawLedger.retained_backup_bytes === "number" ? rawLedger.retained_backup_bytes : 0,
    net_volume_freed_bytes: typeof rawLedger.net_volume_freed_bytes === "number" ? rawLedger.net_volume_freed_bytes : 0,
    system_allocated_saved_bytes: typeof rawLedger.system_allocated_saved_bytes === "number"
      ? rawLedger.system_allocated_saved_bytes
      : 0,
  };

  return {
    schema_version: typeof result.schema_version === "number" ? result.schema_version : 2,
    tool: typeof result.tool === "string" ? result.tool : "ld5_vmdk_compact",
    action: typeof result.action === "string" ? result.action : "Audit",
    ok: Boolean(result.ok),
    summary: result.summary && typeof result.summary === "object"
      ? (result.summary as Record<string, unknown>)
      : undefined,
    disks,
    backups_created: Array.isArray(result.backups_created)
      ? result.backups_created.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === "object")
      : [],
    ledger,
    error_code: typeof result.error_code === "string" ? result.error_code : null,
    error: typeof result.error === "string" ? result.error : null,
    recovery_required: Boolean(result.recovery_required),
    disk_publication_at: typeof result.disk_publication_at === "string" ? result.disk_publication_at : null,
  };
}

export function parseDiskBackupCleanupResult(
  result: Record<string, unknown> | null | undefined,
): DiskBackupCleanupResult | null {
  if (!result || typeof result !== "object") return null;
  if (typeof result.backup_id !== "string") return null;
  return {
    ok: Boolean(result.ok),
    backup_id: result.backup_id,
    status: typeof result.status === "string" ? result.status : "unknown",
    freed_bytes: typeof result.freed_bytes === "number" ? result.freed_bytes : 0,
  };
}

export function formatDiskScheduleBlockedLabel(reason: string | null | undefined): string {
  if (!reason) return "无";
  const trimmed = reason.trim();
  if (!trimmed) return "无";
  const label = resolveOpsErrorCodeLabel(trimmed);
  return label !== trimmed ? `${label} (${trimmed})` : trimmed;
}

export function formatDiskQueryError(error: unknown): string {
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 404) return "目标 Core 未在配置中注册。";
    if (error.status === 503) return "运维磁盘服务暂不可用，请稍后重试。";
    const structured = extractOpsErrorCodeAndMessage(error);
    if (structured) {
      const label = resolveOpsErrorCodeLabel(structured.code);
      return structured.message
        ? `${label}（${structured.code}）：${structured.message}`
        : `${label}（${structured.code}）`;
    }
    const detail = extractDetailString(error);
    return detail ? `磁盘信息读取失败（HTTP ${error.status}）：${detail}` : `磁盘信息读取失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? error.message : "磁盘信息读取失败，请检查网络连接。";
}

/* -------------------------------------------------------------------------- */
/* VM Config Guard Helpers                                                    */
/* -------------------------------------------------------------------------- */

export const CONFIG_GUARD_STATUS_META: Record<VmConfigGuardStatus, {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
}> = {
  healthy: { label: "已一致", squareTone: "green", className: "is-healthy" },
  drifted: { label: "已漂移", squareTone: "yellow", className: "is-degraded" },
  corrupt: { label: "已损坏", squareTone: "red", className: "is-failed" },
  missing: { label: "缺失", squareTone: "red", className: "is-failed" },
  vm_uuid_mismatch: { label: "已重建", squareTone: "yellow", className: "is-degraded" },
  circuit_open: { label: "已熔断", squareTone: "red", className: "is-failed" },
  baseline_invalid: { label: "基线无效", squareTone: "red", className: "is-failed" },
  unmanaged: { label: "未纳管", squareTone: "gray", className: "is-stopped" },
};

export function resolveConfigGuardStatusMeta(status: VmConfigGuardStatus) {
  return CONFIG_GUARD_STATUS_META[status] ?? {
    label: status,
    squareTone: "gray" as const,
    className: "is-stopped",
  };
}

export const CONFIG_GUARD_ACTION_LABELS: Record<VmConfigGuardAction, string> = {
  enroll: "纳入监管",
  adopt: "接纳新基线",
  restore: "恢复基线",
  unenroll: "移出监管",
  reset_circuit: "解除熔断",
  update_config: "修改运行配置",
};

export function resolveConfigGuardActionLabel(action: VmConfigGuardAction): string {
  return CONFIG_GUARD_ACTION_LABELS[action] ?? action;
}

export const CONFIG_GUARD_REASON_LABELS: Record<string, string> = {
  manual: "手动恢复",
  semantic_drift: "配置漂移",
  global_config_corrupt: "全局配置损坏",
  unmanaged: "未纳管",
  vm_uuid_mismatch: "实例已重建",
  missing: "配置缺失",
  corrupt: "配置损坏",
};

export function resolveConfigGuardReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "";
  const trimmed = reason.trim();
  return CONFIG_GUARD_REASON_LABELS[trimmed] ?? trimmed;
}

export const CONFIG_GUARD_DIFF_CHANGE_META: Record<VmConfigGuardDiffItem["change"], {
  label: string;
  className: string;
}> = {
  modified: { label: "修改", className: "is-modified" },
  added: { label: "新增", className: "is-added" },
  removed: { label: "删除", className: "is-removed" },
};

export function resolveConfigGuardBannerMeta(
  inspect: Pick<VmConfigGuardInspectResponse, "online" | "supported" | "guard_enabled" | "applied_guard_enabled">,
): {
  label: string;
  squareTone: "green" | "yellow" | "red" | "gray";
  className: string;
} {
  if (!inspect.online) {
    return { label: "Core 离线", squareTone: "red", className: "is-failed" };
  }
  if (!inspect.supported) {
    return { label: "旧版 Core 不支持", squareTone: "yellow", className: "is-degraded" };
  }
  if (inspect.guard_enabled && inspect.applied_guard_enabled === false) {
    return { label: "已开启 · 待 Core 同步", squareTone: "yellow", className: "is-degraded" };
  }
  if (!inspect.guard_enabled && inspect.applied_guard_enabled === true) {
    return { label: "已关闭 · 待 Core 同步", squareTone: "yellow", className: "is-degraded" };
  }
  if (inspect.guard_enabled) {
    return { label: "已启用", squareTone: "green", className: "is-healthy" };
  }
  return { label: "未开启", squareTone: "gray", className: "is-stopped" };
}

export function resolveConfigGuardGlobalMeta(
  globalConfig: VmConfigGuardGlobalStatus | null | undefined,
): {
  label: string;
  squareTone: "green" | "yellow" | "red" | "gray";
} {
  if (!globalConfig) {
    return { label: "未检测", squareTone: "gray" };
  }
  const backupSuffix = globalConfig.has_backup
    ? (globalConfig.backup_valid ? "已备份" : "备份失效")
    : "未备份";
  if (globalConfig.status === "healthy") {
    if (globalConfig.has_backup && globalConfig.backup_valid) {
      return { label: "正常（已备份）", squareTone: "green" };
    }
    return { label: `正常（${backupSuffix}）`, squareTone: "yellow" };
  }
  if (globalConfig.status === "missing") {
    return { label: `缺失（${backupSuffix}）`, squareTone: "red" };
  }
  return { label: `异常（${backupSuffix}）`, squareTone: "red" };
}

export function formatConfigGuardSpec(summary: VmConfigGuardSummary | null | undefined): string {
  if (!summary) return "—";
  const resolution = summary.resolution.replace(/x/i, "×");
  return `${summary.cpu_count}C · ${summary.memory_size}M · ${resolution}`;
}

export function formatConfigGuardFlags(summary: VmConfigGuardSummary | null | undefined): string[] {
  if (!summary) return [];
  const flags: string[] = [];
  if (summary.adb_debug > 0) flags.push("ADB");
  if (summary.root_mode) flags.push("Root");
  if (summary.force_landscape) flags.push("横屏");
  return flags;
}

export function formatConfigGuardDiffValue(value: unknown, missing = false): string {
  if (missing || value === undefined) return "缺失";
  if (value === null) return "null";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number" || typeof value === "string") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function canEnrollConfigGuardItem(item: Pick<VmConfigGuardItem, "status" | "current_summary">): boolean {
  return (item.status === "unmanaged" || item.status === "vm_uuid_mismatch") && item.current_summary !== null;
}

export function canAdoptConfigGuardItem(item: Pick<VmConfigGuardItem, "status" | "current_summary">): boolean {
  return (
    item.status === "drifted"
    || item.status === "circuit_open"
    || item.status === "baseline_invalid"
  ) && item.current_summary !== null;
}

export function canRestoreConfigGuardItem(
  item: Pick<VmConfigGuardItem, "enrolled" | "status" | "running">,
): boolean {
  if (item.running === true) return false;
  return item.enrolled && (
    item.status === "drifted"
    || item.status === "corrupt"
    || item.status === "missing"
    || item.status === "circuit_open"
  );
}

export function isConfigGuardRestoreBlockedByRunning(
  item: Pick<VmConfigGuardItem, "enrolled" | "status" | "running">,
): boolean {
  return item.running === true && canRestoreConfigGuardItem({ ...item, running: false });
}

export function canResetCircuitConfigGuardItem(item: Pick<VmConfigGuardItem, "enrolled" | "status">): boolean {
  return item.enrolled && item.status === "circuit_open";
}

export function canUnenrollConfigGuardItem(item: Pick<VmConfigGuardItem, "enrolled">): boolean {
  return item.enrolled;
}

export function canEditConfigGuardItem(
  item: Pick<VmConfigGuardItem, "status" | "running" | "current_summary">,
): boolean {
  if (item.running === true) return false;
  if (item.current_summary === null) return false;
  return item.status === "healthy" || item.status === "unmanaged";
}

export function isConfigGuardEditBlockedByRunning(
  item: Pick<VmConfigGuardItem, "status" | "running" | "current_summary">,
): boolean {
  return item.running === true && canEditConfigGuardItem({ ...item, running: false });
}

export function getConfigGuardEditBlockReason(
  item: Pick<VmConfigGuardItem, "status" | "running" | "current_summary">,
): string {
  if (item.running === true) return "运行中（需先停机）";
  if (item.status === "drifted") return "已漂移（请先接纳或恢复基线）";
  if (item.status === "circuit_open") return "已熔断（请先恢复或接纳基线）";
  if (item.status === "vm_uuid_mismatch") return "实例已重建（请先重新纳管）";
  if (item.status === "baseline_invalid") return "基线无效（请先接纳新基线）";
  if (item.status === "corrupt" || item.status === "missing" || item.current_summary === null) {
    return "配置损坏或缺失";
  }
  return "";
}

export const VM_CONFIG_CPU_PRESETS = [1, 2, 3, 4, 6, 8] as const;
export const VM_CONFIG_MEMORY_PRESETS = [1024, 1536, 2048, 3072, 4096, 6144, 8192] as const;
export const VM_CONFIG_DPI_PRESETS = [160, 240, 320, 480] as const;
export const VM_CONFIG_RESOLUTION_PRESETS = [
  { label: "960×540", width: 960, height: 540, dpi: 160 },
  { label: "1280×720", width: 1280, height: 720, dpi: 240 },
  { label: "1600×900", width: 1600, height: 900, dpi: 240 },
  { label: "720×1280", width: 720, height: 1280, dpi: 320 },
] as const;

export type VmConfigTriBool = "keep" | "on" | "off";
export type VmConfigAdbChoice = "keep" | "1" | "2";

export type VmConfigEditDraft = {
  playerNameEnabled?: boolean;
  playerName?: string;
  cpuEnabled: boolean;
  cpuCount: string;
  memoryEnabled: boolean;
  memorySize: string;
  resolutionEnabled: boolean;
  resolutionWidth: string;
  resolutionHeight: string;
  dpiEnabled: boolean;
  resolutionDpi: string;
  rootMode: VmConfigTriBool;
  forceLandscape: VmConfigTriBool;
  autoRotate: VmConfigTriBool;
  lockWindow: VmConfigTriBool;
  adbDebug: VmConfigAdbChoice;
};

export type VmConfigCurrentHints = {
  playerNameText: string;
  cpuText: string;
  memoryText: string;
  resolutionText: string;
  dpiText: string;
  rootText: string;
  forceLandscapeText: string;
  autoRotateText: string;
  lockWindowText: string;
  adbDebugText: string;
  initialDraft: VmConfigEditDraft;
};

export function parseConfigGuardSummaryResolution(
  text: string | null | undefined,
): { width: number; height: number; dpi: number } | null {
  if (!text) return null;
  const match = /^(\d+)\s*[x×]\s*(\d+)\s*@\s*(\d+)$/i.exec(text.trim());
  if (!match) return null;
  return { width: Number(match[1]), height: Number(match[2]), dpi: Number(match[3]) };
}

export function resolveItemEditableConfig(
  item: Pick<VmConfigGuardItem, "current_config" | "current_summary">,
): VmConfigGuardEditableConfig | null {
  if (item.current_config) return item.current_config;
  const summary = item.current_summary;
  if (!summary) return null;
  const parsed = parseConfigGuardSummaryResolution(summary.resolution);
  if (!parsed) return null;
  return {
    player_name: summary.player_name,
    cpu_count: summary.cpu_count,
    memory_size: summary.memory_size,
    resolution: { width: parsed.width, height: parsed.height },
    resolution_dpi: parsed.dpi,
    root_mode: summary.root_mode,
    force_landscape: summary.force_landscape,
    auto_rotate: null,
    lock_window: null,
    adb_debug: summary.adb_debug,
  };
}

function summarizeNumericSet(values: number[], unit: string): string {
  if (values.length === 0) return "—";
  const unique = [...new Set(values)].sort((a, b) => a - b);
  if (unique.length === 1) return `${unique[0]} ${unit}`;
  return `多值 (${unique[0]}–${unique[unique.length - 1]} ${unit})`;
}

function summarizeBoolSet(values: Array<boolean | null>): string {
  const known = values.filter((v): v is boolean => v !== null);
  if (known.length === 0) return "未记录";
  const unique = new Set(known);
  if (unique.size === 1) {
    const label = known[0] ? "开启" : "关闭";
    return known.length === values.length ? label : `${label}（部分未记录）`;
  }
  return "多值";
}

function summarizeAdbSet(values: number[]): string {
  if (values.length === 0) return "—";
  const unique = [...new Set(values)];
  if (unique.length === 1) {
    if (unique[0] === 1) return "本地 (1)";
    if (unique[0] === 2) return "远程 (2)";
    return String(unique[0]);
  }
  return "多值";
}

export function summarizeSelectedVmConfigValues(
  items: ReadonlyArray<Pick<VmConfigGuardItem, "current_config" | "current_summary">>,
): VmConfigCurrentHints {
  const configs = items
    .map(resolveItemEditableConfig)
    .filter((cfg): cfg is VmConfigGuardEditableConfig => cfg !== null);
  const first = configs[0] ?? null;

  const resStrings = configs.map((c) => `${c.resolution.width}×${c.resolution.height}`);
  const uniqueRes = [...new Set(resStrings)];
  const resolutionText = uniqueRes.length === 0
    ? "—"
    : uniqueRes.length === 1
      ? uniqueRes[0]
      : `多值 (${uniqueRes.length} 种)`;

  const names = items
    .map((item) => item.current_config?.player_name ?? item.current_summary?.player_name ?? "")
    .map((name) => name.trim())
    .filter(Boolean);
  const uniqueNames = [...new Set(names)];
  const playerNameText = uniqueNames.length === 0
    ? "—"
    : uniqueNames.length === 1
      ? uniqueNames[0]
      : `多值 (${uniqueNames.length} 个)`;

  return {
    playerNameText,
    cpuText: summarizeNumericSet(configs.map((c) => c.cpu_count), "核"),
    memoryText: summarizeNumericSet(configs.map((c) => c.memory_size), "MB"),
    resolutionText,
    dpiText: summarizeNumericSet(configs.map((c) => c.resolution_dpi), "DPI"),
    rootText: summarizeBoolSet(configs.map((c) => c.root_mode)),
    forceLandscapeText: summarizeBoolSet(configs.map((c) => c.force_landscape)),
    autoRotateText: summarizeBoolSet(configs.map((c) => c.auto_rotate)),
    lockWindowText: summarizeBoolSet(configs.map((c) => c.lock_window)),
    adbDebugText: summarizeAdbSet(configs.map((c) => c.adb_debug)),
    initialDraft: {
      playerNameEnabled: false,
      playerName: names[0] ?? "",
      cpuEnabled: false,
      cpuCount: String(first?.cpu_count ?? 2),
      memoryEnabled: false,
      memorySize: String(first?.memory_size ?? 2048),
      resolutionEnabled: false,
      resolutionWidth: String(first?.resolution.width ?? 1280),
      resolutionHeight: String(first?.resolution.height ?? 720),
      dpiEnabled: false,
      resolutionDpi: String(first?.resolution_dpi ?? 240),
      rootMode: "keep",
      forceLandscape: "keep",
      autoRotate: "keep",
      lockWindow: "keep",
      adbDebug: "keep",
    },
  };
}

function parseStrictBoundedInt(raw: string, min: number, max: number): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const num = Number(trimmed);
  if (!Number.isSafeInteger(num) || num < min || num > max) return null;
  return num;
}

export function buildVmConfigPatch(draft: VmConfigEditDraft): {
  patch: VmConfigGuardPatch;
  errors: string[];
  summaryLines: string[];
} {
  const patch: VmConfigGuardPatch = {};
  const errors: string[] = [];
  const summaryLines: string[] = [];

  if (draft.playerNameEnabled) {
    const cleaned = (draft.playerName ?? "").trim();
    if (!cleaned || cleaned.length > 60) {
      errors.push("虚拟机名称必须为 1–60 个非空字符");
    } else if (/[\x00-\x1f\x7f"\\<>|*?/:]/.test(cleaned)) {
      errors.push("虚拟机名称不能包含非法符号或控制字符");
    } else {
      patch.player_name = cleaned;
      summaryLines.push(`虚拟机名 → ${cleaned}`);
    }
  }
  if (draft.cpuEnabled) {
    const val = parseStrictBoundedInt(draft.cpuCount, 1, 16);
    if (val === null) {
      errors.push("核心数必须为 1–16 的整数");
    } else {
      patch.cpu_count = val;
      summaryLines.push(`核心数 → ${val} 核`);
    }
  }
  if (draft.memoryEnabled) {
    const val = parseStrictBoundedInt(draft.memorySize, 512, 16384);
    if (val === null) {
      errors.push("内存上限必须为 512–16384 MB 的整数");
    } else {
      patch.memory_size = val;
      summaryLines.push(`内存上限 → ${val} MB`);
    }
  }
  if (draft.resolutionEnabled) {
    const width = parseStrictBoundedInt(draft.resolutionWidth, 320, 3840);
    const height = parseStrictBoundedInt(draft.resolutionHeight, 320, 3840);
    if (width === null || height === null) {
      errors.push("分辨率宽高必须均为 320–3840 的整数");
    } else {
      patch.resolution = { width, height };
      summaryLines.push(`分辨率 → ${width}×${height}`);
    }
  }
  if (draft.dpiEnabled) {
    const dpi = parseStrictBoundedInt(draft.resolutionDpi, 120, 640);
    if (dpi === null) {
      errors.push("DPI 必须为 120–640 的整数");
    } else {
      patch.resolution_dpi = dpi;
      summaryLines.push(`DPI → ${dpi}`);
    }
  }
  if (draft.rootMode !== "keep") {
    patch.root_mode = draft.rootMode === "on";
    summaryLines.push(`ROOT 权限 → ${patch.root_mode ? "开启" : "关闭"}`);
  }
  if (draft.forceLandscape !== "keep") {
    patch.force_landscape = draft.forceLandscape === "on";
    summaryLines.push(`强制横屏 → ${patch.force_landscape ? "开启" : "关闭"}`);
  }
  if (draft.autoRotate !== "keep") {
    patch.auto_rotate = draft.autoRotate === "on";
    summaryLines.push(`自动旋转 → ${patch.auto_rotate ? "开启" : "关闭"}`);
  }
  if (draft.lockWindow !== "keep") {
    patch.lock_window = draft.lockWindow === "on";
    summaryLines.push(`锁定窗口 → ${patch.lock_window ? "开启" : "关闭"}`);
  }
  if (draft.adbDebug !== "keep") {
    patch.adb_debug = draft.adbDebug === "2" ? 2 : 1;
    summaryLines.push(`ADB 调试 → ${patch.adb_debug === 2 ? "远程连接 (2)" : "本地连接 (1)"}`);
  }

  return { patch, errors, summaryLines };
}

export type VmManagerFilter = "all" | "ldp" | "unregistered" | "running" | "stopped";

export function canRemoveVmItem(
  item: Pick<VmConfigGuardItem, "node_id" | "running"> & { config_exists?: boolean; status?: string },
): boolean {
  if (item.node_id < 1) return false;
  if (item.running === true) return false;
  if (item.config_exists === false || item.status === "missing") return false;
  return true;
}

export function getVmRemoveBlockReason(
  item: Pick<VmConfigGuardItem, "node_id" | "running"> & { config_exists?: boolean; status?: string },
): string {
  if (item.node_id === 0) return "0 号基础虚拟机不可删除";
  if (item.running === true) return "运行中（需先停机后再删除）";
  if (item.config_exists === false || item.status === "missing") return "宿主机配置文件缺失，无法确认实机存在";
  return "";
}

export function matchesVmManagerFilter(
  item: Pick<VmConfigGuardItem, "node_id" | "configured_in_ldp" | "running" | "ldp_name" | "current_summary" | "summary">,
  filter: VmManagerFilter,
  query = "",
): boolean {
  if (filter === "ldp" && !item.configured_in_ldp) return false;
  if (filter === "unregistered" && item.configured_in_ldp) return false;
  if (filter === "running" && item.running !== true) return false;
  if (filter === "stopped" && item.running === true) return false;
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const idText = String(item.node_id);
  const vmName = (item.current_summary?.player_name ?? item.summary?.player_name ?? "").toLowerCase();
  const ldpName = (item.ldp_name ?? "").toLowerCase();
  return idText.includes(q) || `#${idText}`.includes(q) || vmName.includes(q) || ldpName.includes(q);
}

export function buildVmRemovePayload(params: {
  coreId: string;
  nodeIds: readonly number[];
  autoUnregisterNodes: boolean;
}): OpsRequest {
  const uniqueIds = Array.from(new Set(params.nodeIds.map((id) => Math.trunc(id))))
    .filter((id) => Number.isInteger(id) && id >= 1 && id <= 999)
    .sort((a, b) => a - b)
    .slice(0, 20);
  return {
    kind: "vm_remove",
    core_ids: [params.coreId],
    params: {
      node_ids: uniqueIds,
      auto_unregister_nodes: Boolean(params.autoUnregisterNodes),
    },
  };
}

export function isConfigGuardAttentionStatus(status: VmConfigGuardStatus): boolean {
  return (
    status === "corrupt"
    || status === "missing"
    || status === "vm_uuid_mismatch"
    || status === "circuit_open"
    || status === "baseline_invalid"
  );
}

export function matchesConfigGuardFilter(
  item: Pick<VmConfigGuardItem, "status">,
  filter: VmConfigGuardFilter,
): boolean {
  if (filter === "all") return true;
  if (filter === "healthy") return item.status === "healthy";
  if (filter === "drifted") return item.status === "drifted";
  if (filter === "unmanaged") return item.status === "unmanaged";
  return isConfigGuardAttentionStatus(item.status);
}

export function computeConfigGuardCounts(items: ReadonlyArray<Pick<VmConfigGuardItem, "status" | "enrolled">>): VmConfigGuardCounts {
  const counts: VmConfigGuardCounts = {
    total: 0,
    enrolled: 0,
    unmanaged: 0,
    healthy: 0,
    drifted: 0,
    corrupt: 0,
    missing: 0,
    vm_uuid_mismatch: 0,
    circuit_open: 0,
    baseline_invalid: 0,
  };
  for (const item of items) {
    counts.total += 1;
    if (item.enrolled) counts.enrolled += 1;
    counts[item.status] += 1;
  }
  return counts;
}

export function configGuardAttentionCount(counts: VmConfigGuardCounts): number {
  return counts.corrupt + counts.missing + counts.vm_uuid_mismatch + counts.circuit_open + counts.baseline_invalid;
}

export function formatConfigGuardError(error: unknown, mode: "inspect" | "action" = "inspect"): string {
  const actionText = mode === "inspect" ? "配置守护扫描失败" : "配置守护操作失败";
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 404) return "目标 Core 未在配置中注册。";
    if (error.status === 409) {
      return formatHttpErrorMessage(error, actionText);
    }
    if (error.status === 422) {
      return formatHttpErrorMessage(error, "请求参数不合法，请刷新后重试。");
    }
    if (error.status === 503) {
      return formatHttpErrorMessage(error, `${actionText}，Core 暂不可用。`);
    }
    return formatHttpErrorMessage(error, `${actionText}（HTTP ${error.status}）。`);
  }
  return formatHttpErrorMessage(error, `${actionText}，请检查网络连接。`);
}

export function summarizeConfigGuardActionResult(response: VmConfigGuardActionResponse): {
  tone: "success" | "warning" | "error";
  text: string;
  failures: Array<{ node_id: number; reason: string }>;
} {
  const label = resolveConfigGuardActionLabel(response.action);
  const failures = response.results
    .filter((item) => !item.ok)
    .map((item) => ({
      node_id: item.node_id,
      reason: item.error || item.error_code || "执行失败",
    }));
  if (response.failed_count === 0) {
    if (response.action === "update_config") {
      const hasChangeDetails = response.results.some((item) => Array.isArray(item.changed_keys));
      if (hasChangeDetails) {
        const updatedCount = response.results.filter((item) => (item.changed_keys?.length ?? 0) > 0).length;
        const unchangedCount = response.succeeded_count - updatedCount;
        if (updatedCount === 0) {
          return {
            tone: "success",
            text: `${label}完成：所选 ${response.succeeded_count} 台原配置均已一致，无需写入。`,
            failures: [],
          };
        }
        if (unchangedCount > 0) {
          return {
            tone: "success",
            text: `${label}完成：已更新 ${updatedCount} 台，另有 ${unchangedCount} 台原配置已一致（下次启动生效）。`,
            failures: [],
          };
        }
        return {
          tone: "success",
          text: `${label}完成：已更新 ${updatedCount} 台（已纳管节点已同步基线，下次启动生效）。`,
          failures: [],
        };
      }
    }
    return {
      tone: "success",
      text: `${label}完成：成功 ${response.succeeded_count} 台。`,
      failures: [],
    };
  }
  if (response.succeeded_count > 0) {
    return {
      tone: "warning",
      text: `${label}部分完成：成功 ${response.succeeded_count} 台，失败 ${response.failed_count} 台。`,
      failures,
    };
  }
  return {
    tone: "error",
    text: `${label}失败：${response.failed_count} 台未成功。`,
    failures,
  };
}

/* -------------------------------------------------------------------------- */
/* Scheme 1 — Guest Memory Trim Telemetry & Live Pressure Probe Helpers       */
/* -------------------------------------------------------------------------- */

export const MEMORY_RUN_DAY_OPTIONS = [1, 3, 7] as const;
export const MEMORY_PROBE_DURATION_SECONDS = 10;

export const MEMORY_PILOT_NODE_IDS: ReadonlySet<number> = new Set([
  1, 2, 3, 4, 5, 6, 7, 8,
  12, 13, 14, 15, 16, 17, 18, 19,
]);

export type MemoryProbeFilter = "all" | "abnormal" | "pilot";

export function computeMemoryProbeTimeoutMs(durationSeconds = MEMORY_PROBE_DURATION_SECONDS): number {
  const safeDuration = Number.isFinite(durationSeconds) && durationSeconds > 0
    ? durationSeconds
    : MEMORY_PROBE_DURATION_SECONDS;
  return Math.max(45_000, Math.round((safeDuration + 30) * 1000));
}

export function filterMemoryProbeRows(
  items: ReadonlyArray<MemoryProbeNodeRow>,
  filter: MemoryProbeFilter,
): MemoryProbeNodeRow[] {
  if (filter === "abnormal") {
    return items.filter((item) => item.rating === "warning" || item.rating === "critical" || Boolean(item.error));
  }
  if (filter === "pilot") {
    return items.filter((item) => MEMORY_PILOT_NODE_IDS.has(item.node_id));
  }
  return [...items];
}

export function resolveMemoryProbeRatingMeta(rating: MemoryProbeRating): {
  label: string;
  squareTone: "green" | "yellow" | "red" | "gray";
  className: string;
} {
  switch (rating) {
    case "healthy":
      return { label: "正常", squareTone: "green", className: "is-healthy" };
    case "warning":
      return { label: "偏紧", squareTone: "yellow", className: "is-degraded" };
    case "critical":
      return { label: "抖动或杀后台", squareTone: "red", className: "is-failed" };
    default:
      return { label: "未知", squareTone: "gray", className: "is-stopped" };
  }
}

export function summarizeMemoryProbeRatings(items: ReadonlyArray<MemoryProbeNodeRow>): {
  healthy: number;
  warning: number;
  critical: number;
  unknown: number;
  abnormal: number;
  pilot: number;
} {
  let healthy = 0;
  let warning = 0;
  let critical = 0;
  let unknown = 0;
  let abnormal = 0;
  let pilot = 0;
  for (const item of items) {
    if (item.rating === "healthy") healthy += 1;
    else if (item.rating === "warning") warning += 1;
    else if (item.rating === "critical") critical += 1;
    else unknown += 1;
    if (item.rating === "warning" || item.rating === "critical" || Boolean(item.error)) {
      abnormal += 1;
    }
    if (MEMORY_PILOT_NODE_IDS.has(item.node_id)) {
      pilot += 1;
    }
  }
  return { healthy, warning, critical, unknown, abnormal, pilot };
}

export function formatMemoryRatePct(rate: number | null | undefined): string {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

export function formatMemoryDurationSec(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—";
  const rounded = Math.round(seconds);
  if (rounded < 60) return `${rounded}s`;
  const mins = Math.floor(rounded / 60);
  const secs = rounded % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, "0")}s`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hours}h ${String(remMins).padStart(2, "0")}m`;
}

export function formatMemoryNumber(value: number | null | undefined, decimals = 0): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  if (decimals <= 0) return String(Math.round(value));
  return value.toFixed(decimals);
}

export function formatMemoryTrimFlag(applied: boolean | null | undefined): string {
  if (applied === true) return "已启用";
  if (applied === false) return "关闭";
  return "未知";
}

export function formatMemoryQuotaMb(ramSizeMb: number | null | undefined): string {
  if (typeof ramSizeMb !== "number" || !Number.isFinite(ramSizeMb) || ramSizeMb <= 0) return "未记录";
  return `${Math.round(ramSizeMb)} MB`;
}

export function formatMemoryInspectError(error: unknown, scope: "runs" | "probe"): string {
  const prefix = scope === "runs" ? "内存运行统计加载" : "实时压力体检";
  if (error instanceof DOMException && error.name === "TimeoutError") {
    return `${prefix}超时，请减少目标节点或稍后重试。`;
  }
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 404) return `${prefix}接口未就绪，请确认后端已升级。`;
    if (error.status === 409) {
      const detail = extractDetailString(error);
      return detail ? `${prefix}受阻：${detail}` : `${prefix}受阻，目标 Core 可能离线或正在维护。`;
    }
    if (error.status === 503) return `${prefix}超时或 Core 未响应，请稍后重试。`;
    const detail = extractDetailString(error);
    return detail ? `${prefix}失败（HTTP ${error.status}）：${detail}` : `${prefix}失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message ? `${prefix}失败：${error.message}` : `${prefix}失败，请检查网络连接。`;
}

/* -------------------------------------------------------------------------- */
/* Optimizer Collapse Summary Helpers                                         */
/* -------------------------------------------------------------------------- */

export type ConfigGuardSummaryPill = {
  id: VmConfigGuardFilter;
  label: string;
  count: number;
  tone: "neutral" | "ok" | "warn" | "alert";
};

export function buildConfigGuardSummaryPills(counts: VmConfigGuardCounts): ConfigGuardSummaryPill[] {
  const attention = configGuardAttentionCount(counts);
  return [
    { id: "all", label: "总计", count: counts.total, tone: "neutral" },
    { id: "healthy", label: "已一致", count: counts.healthy, tone: "ok" },
    { id: "drifted", label: "已漂移", count: counts.drifted, tone: counts.drifted > 0 ? "warn" : "neutral" },
    { id: "attention", label: "需处理", count: attention, tone: attention > 0 ? "alert" : "neutral" },
    { id: "unmanaged", label: "未纳管", count: counts.unmanaged, tone: "neutral" },
  ];
}

export type AdblockDetailSummary = {
  totalKeys: number;
  matchedKeys: number;
  mismatchedKeys: number;
  totalRules: number;
  activeRules: number;
  conflictRules: number;
  unconfiguredRules: number;
  isClean: boolean;
};

export function summarizeAdblockDetail(
  adblock: Pick<OpsAdblockAuditResponse, "config_applied" | "keys" | "firewall"> | null | undefined,
  conflictCount = 0,
): AdblockDetailSummary {
  if (!adblock) {
    return {
      totalKeys: 0,
      matchedKeys: 0,
      mismatchedKeys: 0,
      totalRules: 0,
      activeRules: 0,
      conflictRules: 0,
      unconfiguredRules: 0,
      isClean: true,
    };
  }
  const normalizedKeys = (adblock.keys ?? []).map((row) => normalizeAdblockKey(row));
  const totalKeys = normalizedKeys.length;
  const matchedKeys = normalizedKeys.filter((row) => row.match).length;
  const mismatchedKeys = totalKeys - matchedKeys;

  const normalizedRules = (adblock.firewall?.rules ?? []).map((row) => normalizeFirewallRule(row));
  const totalRules = normalizedRules.length;
  const activeRules = normalizedRules.filter((rule) => rule.match).length;
  const conflictRules = normalizedRules.filter((rule) => rule.exists && !rule.match).length;
  const unconfiguredRules = normalizedRules.filter((rule) => !rule.exists).length;
  const isClean = Boolean(adblock.config_applied)
    && mismatchedKeys === 0
    && conflictCount === 0
    && conflictRules === 0;

  return {
    totalKeys,
    matchedKeys,
    mismatchedKeys,
    totalRules,
    activeRules,
    conflictRules,
    unconfiguredRules,
    isClean,
  };
}

/* -------------------------------------------------------------------------- */
/* Headless Shared Readonly system.vmdk (Scheme A) Audit Helpers              */
/* -------------------------------------------------------------------------- */

export const SHARED_SYSTEM_VMDK_REASON_LABELS: Record<SharedSystemVmdkReason, string> = {
  source_missing: "安装目录源系统盘缺失",
  invalid_vmdk: "VMDK 头或映射结构非法",
  unsupported_vmdk_layout: "VMDK 布局不受支持",
  unclean_shutdown: "VMDK 标记为非正常关闭",
  compressed_vmdk: "压缩型 VMDK 不支持",
  source_uuid_unreadable: "源盘 UUID 不可读取",
  copy_failed: "受管共享副本准备失败",
  uuid_assignment_failed: "共享副本 UUID 赋值失败",
  shared_uuid_invalid: "共享副本 UUID 校验失败",
  shared_copy_invalid: "共享副本逻辑内容校验失败",
  node_disk_missing: "节点自身系统盘缺失",
  node_disk_source_alias: "节点系统盘指向安装目录原始盘",
  capacity_mismatch: "源盘与节点盘容量不一致",
  logical_content_mismatch: "逻辑虚拟盘内容不一致",
  node_disk_changed_during_audit: "审计期间节点盘发生变化",
};

export function resolveSharedSystemVmdkReasonLabel(
  reason: SharedSystemVmdkReason | string | null | undefined,
): string {
  if (!reason) return "";
  const trimmed = String(reason).trim();
  if (!trimmed) return "";
  return (SHARED_SYSTEM_VMDK_REASON_LABELS as Record<string, string>)[trimmed] ?? trimmed;
}

export type SharedSystemVmdkStatusMeta = {
  label: string;
  squareTone: "green" | "orange" | "red" | "yellow" | "gray";
  className: string;
  description: string;
};

export function resolveSharedSystemVmdkStatusMeta(
  status: SharedSystemVmdkStatus,
): SharedSystemVmdkStatusMeta {
  switch (status) {
    case "ready":
      return {
        label: "已就绪",
        squareTone: "green",
        className: "is-succeeded",
        description: "受管只读共享系统盘已准备完成。",
      };
    case "not_prepared":
      return {
        label: "待准备",
        squareTone: "yellow",
        className: "is-degraded",
        description: "已开启，将在下次合格无头实例启动时自动准备受管只读副本。",
      };
    case "preparation_failed":
      return {
        label: "准备失败",
        squareTone: "red",
        className: "is-failed",
        description: "受管共享副本准备失败，新无头实例已安全回退独立盘。",
      };
    case "not_headless":
      return {
        label: "非纯无头未生效",
        squareTone: "yellow",
        className: "is-degraded",
        description: "开关已启用，但当前启动形态非纯无头，新启动不生效。",
      };
    case "disabled":
      return {
        label: "未启用",
        squareTone: "gray",
        className: "is-stopped",
        description: "共享只读系统盘开关未启用。",
      };
    case "not_configured":
      return {
        label: "未配置工具包",
        squareTone: "gray",
        className: "is-stopped",
        description: "尚未配置独立工具包目录，请在设置中配置并校验工具包。",
      };
    case "unsupported":
      return {
        label: "当前 Core 不支持",
        squareTone: "yellow",
        className: "is-degraded",
        description: "当前 Core 版本不支持共享只读系统盘查询，或当前为测试 Core。",
      };
    case "offline":
    default:
      return {
        label: "Core 离线",
        squareTone: "red",
        className: "is-failed",
        description: "目标 Core 当前离线，无法查询共享系统盘状态。",
      };
  }
}

export function resolveSharedSystemVmdkInstanceModeMeta(
  mode: SharedSystemVmdkRuntimeInstance["mode"] | string,
): {
  label: string;
  squareTone: "green" | "yellow" | "gray";
  className: string;
} {
  switch (mode) {
    case "shared_readonly":
      return { label: "共享只读", squareTone: "green", className: "is-succeeded" };
    case "own_normal":
      return { label: "独立盘", squareTone: "yellow", className: "is-degraded" };
    case "unknown":
    default:
      return { label: "未知", squareTone: "gray", className: "is-stopped" };
  }
}

export function resolveSharedSystemVmdkLaunchModeLabel(mode: LaunchMode | string | null | undefined): string {
  switch (mode) {
    case "headless":
      return "纯无头";
    case "hidden":
      return "隐身窗口";
    case "standard":
    default:
      return "标准窗口";
  }
}

export type SharedSystemVmdkIntentMeta = {
  intentLabel: string;
  appliedLabel: string;
  pendingSync: boolean;
  launchModeLabel: string;
};

export function resolveSharedSystemVmdkIntentMeta(
  audit: Pick<SharedSystemVmdkAuditResponse, "online" | "supported" | "enabled" | "applied_enabled" | "launch_mode">,
): SharedSystemVmdkIntentMeta {
  const intentLabel = audit.enabled ? "配置：已开启" : "配置：未开启";
  const launchModeLabel = resolveSharedSystemVmdkLaunchModeLabel(audit.launch_mode);
  if (!audit.online || !audit.supported) {
    return {
      intentLabel,
      appliedLabel: "",
      pendingSync: false,
      launchModeLabel,
    };
  }
  if (audit.applied_enabled === null) {
    return {
      intentLabel,
      appliedLabel: "Core 应用态：待同步",
      pendingSync: true,
      launchModeLabel,
    };
  }
  const pendingSync = audit.applied_enabled !== audit.enabled;
  const appliedLabel = pendingSync
    ? (audit.applied_enabled ? "Core 已应用：开启（待同步）" : "Core 已应用：关闭（待同步）")
    : (audit.applied_enabled ? "Core 已应用：开启" : "Core 已应用：关闭");
  return {
    intentLabel,
    appliedLabel,
    pendingSync,
    launchModeLabel,
  };
}

export function formatSharedSystemVmdkHash(
  sha256: string | null | undefined,
  length = 12,
): string {
  if (!sha256) return "—";
  const trimmed = sha256.trim();
  if (!trimmed) return "—";
  return trimmed.length > length ? `${trimmed.slice(0, length)}…` : trimmed;
}

export type SharedSystemVmdkAuditSummary = {
  runtimeTotal: number;
  runtimeShared: number;
  runtimeOwn: number;
  runtimeUnknown: number;
  runtimeFallbackCount: number;
  cacheTotal: number;
  cacheCompatible: number;
  cacheIncompatible: number;
  hasAttention: boolean;
  shouldDefaultExpand: boolean;
};

export function summarizeSharedSystemVmdkAudit(
  audit: SharedSystemVmdkAuditResponse | null | undefined,
): SharedSystemVmdkAuditSummary {
  if (!audit) {
    return {
      runtimeTotal: 0,
      runtimeShared: 0,
      runtimeOwn: 0,
      runtimeUnknown: 0,
      runtimeFallbackCount: 0,
      cacheTotal: 0,
      cacheCompatible: 0,
      cacheIncompatible: 0,
      hasAttention: false,
      shouldDefaultExpand: false,
    };
  }
  const instances = Array.isArray(audit.runtime?.instances) ? audit.runtime.instances : [];
  const entries = Array.isArray(audit.cache?.entries) ? audit.cache.entries : [];
  const runtimeShared = Math.max(0, Math.floor(audit.runtime?.shared_readonly ?? 0));
  const runtimeOwn = Math.max(0, Math.floor(audit.runtime?.own_normal ?? 0));
  const runtimeUnknown = Math.max(0, Math.floor(audit.runtime?.unknown ?? 0));
  const runtimeTotal = Math.max(instances.length, runtimeShared + runtimeOwn + runtimeUnknown);
  const runtimeFallbackCount = instances.filter((item) => Boolean(item.fallback_reason && String(item.fallback_reason).trim())).length;

  const cacheCompatible = Math.max(0, Math.floor(audit.cache?.compatible ?? 0));
  const cacheIncompatible = Math.max(0, Math.floor(audit.cache?.incompatible ?? 0));
  const cacheTotal = Math.max(entries.length, Math.floor(audit.cache?.cached ?? 0));

  const hasAttention = audit.status === "preparation_failed"
    || cacheIncompatible > 0
    || runtimeFallbackCount > 0;

  return {
    runtimeTotal,
    runtimeShared,
    runtimeOwn,
    runtimeUnknown,
    runtimeFallbackCount,
    cacheTotal,
    cacheCompatible,
    cacheIncompatible,
    hasAttention,
    shouldDefaultExpand: hasAttention,
  };
}

/* -------------------------------------------------------------------------- */
/* Host System Resource History (CPU & Memory Trend Monitor) Helpers          */
/* -------------------------------------------------------------------------- */

export const HOST_RESOURCE_DEFAULT_PRESET: HostResourcePreset = "6h";
export const HOST_RESOURCE_DEFAULT_MAX_POINTS = 180;
export const HOST_RESOURCE_REFRESH_MS = 30_000;
export const HOST_RESOURCE_MASS_DROP_OVERVIEW_WINDOW_MS = 24 * 60 * 60 * 1000;
export const HOST_RESOURCE_MASS_DROP_ANCHOR_PAD_MS = 30 * 60 * 1000;
export const HOST_RESOURCE_MAX_CUSTOM_SPAN_MS = 14 * 24 * 60 * 60 * 1000;
export const HOST_RESOURCE_MARKER_CLUSTER_GAP_PX = 12;
export const HOST_RESOURCE_MARKER_HIT_RADIUS_PX = 10;

export const HOST_RESOURCE_MAIN_PRESETS: ReadonlyArray<{ value: HostResourcePreset; label: string }> = [
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "today", label: "今天" },
  { value: "yesterday", label: "昨天" },
];

export const HOST_RESOURCE_MORE_PRESETS: ReadonlyArray<{ value: HostResourcePreset; label: string }> = [
  { value: "12h", label: "12h" },
  { value: "3d", label: "近三天" },
  { value: "7d", label: "近七天" },
];

export type HostResourceRangeSelection =
  | { kind: "preset"; preset: HostResourcePreset }
  | { kind: "custom"; startIso: string; endIso: string; startMs: number; endMs: number };

export function shouldAutoRefreshHostResource(range: HostResourceRangeSelection): boolean {
  return range.kind === "preset" && range.preset !== "yesterday";
}

export function buildHostResourceSearchParams(query: HostResourceHistoryQuery = {}): URLSearchParams {
  const params = new URLSearchParams();
  const hasCustomStart = typeof query.start === "string" && query.start.trim().length > 0;
  const hasCustomEnd = typeof query.end === "string" && query.end.trim().length > 0;
  if (hasCustomStart && hasCustomEnd) {
    params.set("start", query.start!.trim());
    params.set("end", query.end!.trim());
  } else {
    params.set("preset", query.preset ?? HOST_RESOURCE_DEFAULT_PRESET);
  }
  const rawMax = query.max_points;
  const maxPoints = typeof rawMax === "number" && Number.isFinite(rawMax)
    ? Math.min(1000, Math.max(10, Math.floor(rawMax)))
    : HOST_RESOURCE_DEFAULT_MAX_POINTS;
  params.set("max_points", String(maxPoints));
  return params;
}

export function formatHostResourcePresetLabel(preset: HostResourcePreset): string {
  switch (preset) {
    case "1h": return "近 1 小时";
    case "6h": return "近 6 小时";
    case "12h": return "近 12 小时";
    case "today": return "今天";
    case "yesterday": return "昨天";
    case "3d": return "近三天";
    case "7d": return "近七天";
    default: return preset;
  }
}

export function formatHostResourceRangeLabel(range: HostResourceRangeSelection): string {
  if (range.kind === "preset") {
    return formatHostResourcePresetLabel(range.preset);
  }
  return `${formatHostResourceTick(range.startMs / 1000, 72 * 3600)} – ${formatHostResourceTick(range.endMs / 1000, 72 * 3600)}`;
}

export function formatHostResourcePercent(value: number | null | undefined, decimals = 1): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const clamped = Math.max(0, Math.min(100, value));
  return `${clamped.toFixed(decimals)}%`;
}

export function formatHostResourceVmCount(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${Math.max(0, Math.round(value))} 台`;
}

export function isBucketedHostResourcePoint(
  point: Pick<HostResourcePoint, "sample_count">,
  bucketSeconds: number | null | undefined,
): boolean {
  const bucketedByWindow = typeof bucketSeconds === "number" && Number.isFinite(bucketSeconds) && bucketSeconds > 30;
  const bucketedBySamples = typeof point.sample_count === "number" && Number.isFinite(point.sample_count) && point.sample_count > 1;
  return bucketedByWindow || bucketedBySamples;
}

export function hasHostResourceVmDrop(
  point: Pick<HostResourcePoint, "core_running_vms" | "core_running_vms_min" | "sample_count">,
  bucketSeconds: number | null | undefined,
): boolean {
  if (!isBucketedHostResourcePoint(point, bucketSeconds)) return false;
  if (typeof point.core_running_vms !== "number" || !Number.isFinite(point.core_running_vms)) return false;
  if (typeof point.core_running_vms_min !== "number" || !Number.isFinite(point.core_running_vms_min)) return false;
  return point.core_running_vms_min < point.core_running_vms;
}

export function hasHostResourceMemDrop(
  point: Pick<HostResourcePoint, "mem_percent" | "mem_min_percent">,
): boolean {
  if (typeof point.mem_min_percent !== "number" || !Number.isFinite(point.mem_min_percent)) return false;
  if (typeof point.mem_percent !== "number" || !Number.isFinite(point.mem_percent)) return false;
  return point.mem_min_percent < point.mem_percent;
}

export function formatHostResourceTooltipVmText(
  point: Pick<HostResourcePoint, "core_running_vms" | "core_running_vms_min" | "sample_count">,
  bucketSeconds: number | null | undefined,
): string {
  if (
    hasHostResourceVmDrop(point, bucketSeconds)
    && typeof point.core_running_vms_min === "number"
    && typeof point.core_running_vms === "number"
  ) {
    return `最低 ${Math.max(0, Math.round(point.core_running_vms_min))} / 最高 ${Math.max(0, Math.round(point.core_running_vms))} 台`;
  }
  return formatHostResourceVmCount(point.core_running_vms);
}

export function formatHostResourceVmKpiSub(summary: HostResourceSummary | null | undefined): string {
  const peak = summary?.peak_running_vms;
  const min = summary?.min_running_vms;
  const hasPeak = typeof peak === "number" && Number.isFinite(peak);
  const hasMin = typeof min === "number" && Number.isFinite(min);
  if (hasMin && hasPeak) {
    return `谷值 ${formatHostResourceVmCount(min)} · 峰值 ${formatHostResourceVmCount(peak)}`;
  }
  return `峰值 ${formatHostResourceVmCount(peak)}`;
}

export function resolveHostResourceMassDropCount(
  summary: HostResourceSummary | null | undefined,
  events?: ReadonlyArray<MassDropEvent> | null,
): number {
  if (typeof summary?.mass_drop_count === "number" && Number.isFinite(summary.mass_drop_count)) {
    return Math.max(0, Math.round(summary.mass_drop_count));
  }
  return Array.isArray(events) ? events.length : 0;
}

export function buildMassDropDrilldownRange(
  eventTsSeconds: number,
  halfWindowMinutes = 30,
): Extract<HostResourceRangeSelection, { kind: "custom" }> {
  const safeHalfMin = Number.isFinite(halfWindowMinutes) && halfWindowMinutes > 0 ? halfWindowMinutes : 30;
  const centerMs = Math.round(eventTsSeconds * 1000);
  const halfMs = Math.round(safeHalfMin * 60 * 1000);
  const startMs = centerMs - halfMs;
  const endMs = centerMs + halfMs;
  return {
    kind: "custom",
    startIso: new Date(startMs).toISOString(),
    endIso: new Date(endMs).toISOString(),
    startMs,
    endMs,
  };
}

export function buildMassDropOverviewRange(
  anchorUtc?: string | null,
  nowMs = Date.now(),
): Extract<HostResourceRangeSelection, { kind: "custom" }> {
  const safeNowMs = Number.isFinite(nowMs) ? Math.round(nowMs) : Date.now();
  let startMs = safeNowMs - HOST_RESOURCE_MASS_DROP_OVERVIEW_WINDOW_MS;
  let endMs = safeNowMs;

  const parsedAnchorMs = typeof anchorUtc === "string" && anchorUtc.trim()
    ? Date.parse(anchorUtc.trim())
    : NaN;
  if (Number.isFinite(parsedAnchorMs)) {
    const anchorMs = Math.round(parsedAnchorMs);
    const anchorStartMs = anchorMs - HOST_RESOURCE_MASS_DROP_ANCHOR_PAD_MS;
    if (anchorStartMs < startMs) {
      startMs = anchorStartMs;
    }
    if (anchorMs > endMs && anchorMs - endMs <= 60 * 60 * 1000) {
      endMs = anchorMs + 1000;
    }
  }

  if (endMs - startMs > HOST_RESOURCE_MAX_CUSTOM_SPAN_MS) {
    startMs = endMs - HOST_RESOURCE_MAX_CUSTOM_SPAN_MS;
  }

  return {
    kind: "custom",
    startIso: new Date(startMs).toISOString(),
    endIso: new Date(endMs).toISOString(),
    startMs,
    endMs,
  };
}

export function resolveRequestedHostResourceRange(
  rangeHint?: HostResourceRangeHint | null,
  nowMs = Date.now(),
): HostResourceRangeSelection | null {
  if (!rangeHint) return null;
  if (rangeHint.kind === "last24h") {
    return buildMassDropOverviewRange(rangeHint.anchorUtc, nowMs);
  }
  return null;
}

export type HostResourceRequestedCoreResolution = {
  selectedCoreId: string;
  nextRange: HostResourceRangeSelection | null;
  pendingRequest: RequestedHostResourceCore | null;
  appliedRequestNonce: number | null;
};

export function resolveHostResourceCoreSelection(params: {
  coreIds: readonly string[];
  currentCoreId: string;
  pendingRequest: RequestedHostResourceCore | null;
  nowMs?: number;
}): HostResourceRequestedCoreResolution {
  const { coreIds, currentCoreId, pendingRequest, nowMs } = params;
  const targetCoreId = pendingRequest?.coreId.trim() ?? "";
  const normalizedPending = pendingRequest && targetCoreId
    ? { ...pendingRequest, coreId: targetCoreId }
    : null;

  if (coreIds.length === 0) {
    return {
      selectedCoreId: "",
      nextRange: null,
      pendingRequest: normalizedPending,
      appliedRequestNonce: null,
    };
  }

  if (normalizedPending && coreIds.includes(normalizedPending.coreId)) {
    return {
      selectedCoreId: normalizedPending.coreId,
      nextRange: resolveRequestedHostResourceRange(normalizedPending.rangeHint, nowMs),
      pendingRequest: null,
      appliedRequestNonce: normalizedPending.nonce,
    };
  }

  const fallbackCoreId = currentCoreId && coreIds.includes(currentCoreId) ? currentCoreId : coreIds[0];
  return {
    selectedCoreId: fallbackCoreId,
    nextRange: null,
    pendingRequest: normalizedPending,
    appliedRequestNonce: null,
  };
}

export function formatMassDropCrashTooltipText(summary: CrashSummary | null | undefined): string {
  return formatCrashSummaryText(summary, {
    maxModules: 3,
    maxCodes: 2,
    separator: ", ",
    includeExceptionCodes: true,
    emptyText: "未采集到原生崩溃指纹",
  });
}

export type MassDropCrashTooltipParts = {
  modulesText: string;
  codesText: string;
  fallbackText: string;
  isEmpty: boolean;
};

export function formatMassDropCrashTooltipParts(
  summary: CrashSummary | null | undefined,
): MassDropCrashTooltipParts {
  const normalized = extractCrashSummary(summary);
  if (!normalized) {
    return {
      modulesText: "",
      codesText: "",
      fallbackText: "未采集到原生崩溃指纹",
      isEmpty: true,
    };
  }
  const modulesText = formatCrashModulesSummary(normalized.modules, {
    maxItems: 3,
    separator: ", ",
  });
  const codesText = formatCrashExceptionCodesSummary(normalized.exception_codes, {
    maxItems: 2,
    separator: ", ",
  });
  if (modulesText || codesText) {
    return {
      modulesText,
      codesText,
      fallbackText: "",
      isEmpty: false,
    };
  }
  if (normalized.hit_count > 0) {
    return {
      modulesText: "",
      codesText: "",
      fallbackText: `命中 ${normalized.hit_count} 台原生崩溃`,
      isEmpty: false,
    };
  }
  return {
    modulesText: "",
    codesText: "",
    fallbackText: "未采集到原生崩溃指纹",
    isEmpty: true,
  };
}

export type MassDropBucketTelemetry = {
  point: HostResourcePoint;
  hasVmDrop: boolean;
  vmText: string | null;
  hasMemDrop: boolean;
  memMinPercent: number | null;
  memPercent: number | null;
  memMinText: string | null;
  memMinValueText: string | null;
  memAvgText: string | null;
  hasDrop: boolean;
};

export function findMassDropBucketTelemetry(
  points: ReadonlyArray<HostResourcePoint> | null | undefined,
  eventTs: number,
  bucketSeconds: number | null | undefined,
): MassDropBucketTelemetry | null {
  if (!Array.isArray(points) || points.length === 0 || !Number.isFinite(eventTs)) {
    return null;
  }
  const safeBucket = typeof bucketSeconds === "number" && Number.isFinite(bucketSeconds) && bucketSeconds > 0
    ? bucketSeconds
    : 0;

  let matched: HostResourcePoint | null = null;
  if (safeBucket > 30) {
    // Backend buckets stamp pt.ts with the bucket's latest sample, covering [pt.ts - safeBucket, pt.ts].
    // Prefer the earliest covering bucket unconditionally; only fall back to the nearest trailing bucket
    // within min(safeBucket, 60)s when no covering bucket exists (e.g. after the chart's final point).
    const trailingTolerance = Math.min(safeBucket, 60);
    let next: HostResourcePoint | null = null;
    let prev: HostResourcePoint | null = null;

    for (const pt of points) {
      if (!Number.isFinite(pt.ts)) continue;
      if (pt.ts >= eventTs) {
        if (pt.ts - eventTs <= safeBucket && (!next || pt.ts < next.ts)) {
          next = pt;
        }
      } else if (eventTs - pt.ts <= trailingTolerance && (!prev || pt.ts > prev.ts)) {
        prev = pt;
      }
    }

    matched = next ?? prev;
  } else {
    const rawTolerance = 60;
    let prev: HostResourcePoint | null = null;
    let next: HostResourcePoint | null = null;

    for (const pt of points) {
      if (!Number.isFinite(pt.ts)) continue;
      if (pt.ts < eventTs) {
        if (eventTs - pt.ts <= rawTolerance && (!prev || pt.ts > prev.ts)) {
          prev = pt;
        }
      } else if (pt.ts - eventTs <= rawTolerance && (!next || pt.ts < next.ts)) {
        next = pt;
      }
    }

    if (prev && next) {
      matched = (next.ts - eventTs) <= (eventTs - prev.ts) ? next : prev;
    } else {
      matched = next ?? prev;
    }
  }

  if (!matched) return null;

  const hasVmDrop = hasHostResourceVmDrop(matched, bucketSeconds);
  const vmText = typeof matched.core_running_vms === "number" && Number.isFinite(matched.core_running_vms)
    ? formatHostResourceTooltipVmText(matched, bucketSeconds)
    : null;
  const hasMemDrop = hasHostResourceMemDrop(matched);
  const memMinPercent = hasMemDrop && typeof matched.mem_min_percent === "number"
    ? matched.mem_min_percent
    : null;
  const memPercent = typeof matched.mem_percent === "number" && Number.isFinite(matched.mem_percent)
    ? matched.mem_percent
    : null;
  const memMinValueText = memMinPercent !== null ? formatHostResourcePercent(memMinPercent) : null;
  const memMinText = memMinValueText !== null ? `谷值 ${memMinValueText}` : null;
  const memAvgText = memPercent !== null ? formatHostResourcePercent(memPercent) : null;

  return {
    point: matched,
    hasVmDrop,
    vmText,
    hasMemDrop,
    memMinPercent,
    memPercent,
    memMinText,
    memMinValueText,
    memAvgText,
    hasDrop: hasVmDrop || hasMemDrop,
  };
}

const HOST_RESOURCE_VM_AXIS_STEPS: readonly number[] = [1, 2, 3, 4, 5, 8, 10, 15, 20, 25, 30, 40, 50];

export function computeHostResourceVmAxisMax(maxValue: number | null | undefined): number {
  if (typeof maxValue !== "number" || !Number.isFinite(maxValue) || maxValue <= 0) {
    return 4;
  }
  const target = Math.max(4, Math.ceil(maxValue * 1.1));
  for (const step of HOST_RESOURCE_VM_AXIS_STEPS) {
    if (step * 4 >= target) {
      return step * 4;
    }
  }
  const step = Math.ceil(target / 40) * 10;
  return step * 4;
}

export function formatHostResourceBucket(bucketSeconds: number | null | undefined): string {
  if (typeof bucketSeconds !== "number" || !Number.isFinite(bucketSeconds) || bucketSeconds <= 0) {
    return "—";
  }
  const sec = Math.round(bucketSeconds);
  if (sec < 60) return `${sec}s/点`;
  if (sec < 3600) {
    const mins = sec / 60;
    return `${Number.isInteger(mins) ? mins : mins.toFixed(1)}m/点`;
  }
  const hours = sec / 3600;
  return `${Number.isInteger(hours) ? hours : hours.toFixed(1)}h/点`;
}

export function formatHostResourceTick(tsSeconds: number, spanSeconds: number): string {
  if (!Number.isFinite(tsSeconds)) return "—";
  const date = new Date(tsSeconds * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  const hm = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  if (spanSeconds > 36 * 3600) {
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${hm}`;
  }
  return hm;
}

export function formatHostResourceFullTime(tsSeconds: number, recordedAt?: string | null): string {
  const date = Number.isFinite(tsSeconds) ? new Date(tsSeconds * 1000) : (recordedAt ? new Date(recordedAt) : null);
  if (!date || Number.isNaN(date.getTime())) return recordedAt || "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function computeHostResourceGapThresholdSeconds(bucketSeconds: number | null | undefined): number {
  const safeBucket = typeof bucketSeconds === "number" && Number.isFinite(bucketSeconds) && bucketSeconds > 0
    ? bucketSeconds
    : 30;
  return Math.max(safeBucket * 5, 180);
}

export function sortHostResourcePoints(points: ReadonlyArray<HostResourcePoint>): HostResourcePoint[] {
  return [...points]
    .filter((point) => Number.isFinite(point.ts))
    .sort((a, b) => a.ts - b.ts);
}

export function splitHostResourceSegments(
  points: ReadonlyArray<HostResourcePoint>,
  bucketSeconds: number | null | undefined,
): HostResourcePoint[][] {
  const sorted = sortHostResourcePoints(points);
  if (sorted.length === 0) return [];
  const gapThreshold = computeHostResourceGapThresholdSeconds(bucketSeconds);
  const segments: HostResourcePoint[][] = [];
  let current: HostResourcePoint[] = [sorted[0]];
  for (let i = 1; i < sorted.length; i += 1) {
    const prev = sorted[i - 1];
    const point = sorted[i];
    if (point.ts - prev.ts > gapThreshold) {
      segments.push(current);
      current = [point];
    } else {
      current.push(point);
    }
  }
  segments.push(current);
  return segments;
}

export type HostResourceSvgPoint = {
  x: number;
  y: number;
  ts: number;
  value: number;
  index: number;
};

export type HostResourceSeriesGeometry = {
  linePath: string;
  areaPath: string;
  singlePoints: HostResourceSvgPoint[];
  validCount: number;
};

export type HostResourceVmDropRange = {
  index: number;
  ts: number;
  x: number;
  maxValue: number;
  minValue: number;
  avgValue: number | null;
  yTop: number;
  yBottom: number;
  bandX: number;
  bandWidth: number;
};

export type HostResourceMassDropMarker = {
  event: MassDropEvent;
  x: number;
  xRatio: number;
  percentLeft: number;
};

export type HostResourceMassDropMarkerCluster = {
  id: string;
  markers: HostResourceMassDropMarker[];
  x: number;
  minX: number;
  maxX: number;
  xRatio: number;
  percentLeft: number;
};

export type HostResourceSvgGeometry = {
  width: number;
  height: number;
  margin: { top: number; right: number; bottom: number; left: number };
  plotWidth: number;
  plotHeight: number;
  domainStartTs: number;
  domainEndTs: number;
  spanSeconds: number;
  sortedPoints: HostResourcePoint[];
  yTicks: ReadonlyArray<{ value: number; y: number; label: string }>;
  vmAxisMax: number;
  vmTicks: ReadonlyArray<{ value: number; y: number; label: string }>;
  xTicks: ReadonlyArray<{ ts: number; x: number; label: string }>;
  cpu: HostResourceSeriesGeometry;
  mem: HostResourceSeriesGeometry;
  vms: HostResourceSeriesGeometry;
  vmDropRanges: HostResourceVmDropRange[];
  massDropMarkers: HostResourceMassDropMarker[];
  massDropMarkerClusters: HostResourceMassDropMarkerCluster[];
};

export function buildHostResourceMassDropMarkers(
  events: ReadonlyArray<MassDropEvent> | null | undefined,
  domainStartTs: number,
  domainEndTs: number,
  margin: { left: number },
  plotWidth: number,
  width: number,
): HostResourceMassDropMarker[] {
  if (!Array.isArray(events) || events.length === 0) return [];
  const spanSeconds = domainEndTs - domainStartTs;
  if (!Number.isFinite(spanSeconds) || spanSeconds <= 0 || plotWidth <= 0 || width <= 0) return [];
  return [...events]
    .filter((ev) => Number.isFinite(ev.ts) && ev.ts >= domainStartTs && ev.ts <= domainEndTs)
    .sort((left, right) => left.ts - right.ts || left.event_id - right.event_id)
    .map((event) => {
      const ratio = Math.max(0, Math.min(1, (event.ts - domainStartTs) / spanSeconds));
      const x = margin.left + ratio * plotWidth;
      return {
        event,
        x,
        xRatio: ratio,
        percentLeft: (x / width) * 100,
      };
    });
}

export function clusterMassDropMarkers(
  markers: ReadonlyArray<HostResourceMassDropMarker>,
  clusterGapPx = HOST_RESOURCE_MARKER_CLUSTER_GAP_PX,
): HostResourceMassDropMarkerCluster[] {
  if (!Array.isArray(markers) || markers.length === 0) return [];
  const safeGap = Number.isFinite(clusterGapPx) && clusterGapPx >= 0
    ? clusterGapPx
    : HOST_RESOURCE_MARKER_CLUSTER_GAP_PX;
  const sorted = [...markers]
    .filter((item) => Number.isFinite(item.x))
    .sort((left, right) => (
      left.x - right.x
      || left.event.ts - right.event.ts
      || left.event.event_id - right.event.event_id
    ));
  if (sorted.length === 0) return [];

  const groups: HostResourceMassDropMarker[][] = [[sorted[0]]];
  for (let i = 1; i < sorted.length; i += 1) {
    const marker = sorted[i];
    const currentGroup = groups[groups.length - 1];
    const prev = currentGroup[currentGroup.length - 1];
    if (marker.x - prev.x <= safeGap) {
      currentGroup.push(marker);
    } else {
      groups.push([marker]);
    }
  }

  return groups.map((group) => {
    const first = group[0];
    const last = group[group.length - 1];
    const orderedMarkers = [...group].sort(
      (left, right) => left.event.ts - right.event.ts || left.event.event_id - right.event.event_id,
    );
    return {
      id: orderedMarkers.map((item) => item.event.event_id).join(","),
      markers: orderedMarkers,
      x: (first.x + last.x) / 2,
      minX: first.x,
      maxX: last.x,
      xRatio: (first.xRatio + last.xRatio) / 2,
      percentLeft: (first.percentLeft + last.percentLeft) / 2,
    };
  });
}

export function findMassDropMarkerClusterAtX(
  markers: ReadonlyArray<HostResourceMassDropMarker>,
  svgX: number,
  hitRadiusPx = HOST_RESOURCE_MARKER_HIT_RADIUS_PX,
  clusterGapPx = HOST_RESOURCE_MARKER_CLUSTER_GAP_PX,
): HostResourceMassDropMarkerCluster | null {
  if (
    !Array.isArray(markers)
    || markers.length === 0
    || !Number.isFinite(svgX)
    || !Number.isFinite(hitRadiusPx)
    || hitRadiusPx < 0
  ) {
    return null;
  }
  const clusters = clusterMassDropMarkers(markers, clusterGapPx);
  let best: HostResourceMassDropMarkerCluster | null = null;
  let bestDist = Infinity;
  let bestCenterDist = Infinity;

  for (const cluster of clusters) {
    const spanDist = svgX < cluster.minX
      ? cluster.minX - svgX
      : svgX > cluster.maxX
        ? svgX - cluster.maxX
        : 0;
    if (spanDist > hitRadiusPx) continue;
    const centerDist = Math.abs(svgX - cluster.x);
    if (spanDist < bestDist || (spanDist === bestDist && centerDist < bestCenterDist)) {
      best = cluster;
      bestDist = spanDist;
      bestCenterDist = centerDist;
    }
  }
  return best;
}

function buildSeriesPaths(
  segments: ReadonlyArray<ReadonlyArray<HostResourcePoint>>,
  indexByPoint: ReadonlyMap<HostResourcePoint, number>,
  getValue: (point: HostResourcePoint) => number | null | undefined,
  xOf: (ts: number) => number,
  yOf: (value: number) => number,
  baselineY: number,
  clampMax = 100,
): HostResourceSeriesGeometry {
  const lineParts: string[] = [];
  const areaParts: string[] = [];
  const singlePoints: HostResourceSvgPoint[] = [];
  let validCount = 0;

  for (const segment of segments) {
    // Also split within a contiguous time segment whenever a metric value is null (e.g. missing cpu_percent).
    let run: HostResourceSvgPoint[] = [];
    const flushRun = () => {
      if (run.length === 0) return;
      if (run.length === 1) {
        singlePoints.push(run[0]);
      } else {
        const line = run.map((pt, idx) => `${idx === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
        lineParts.push(line);
        const first = run[0];
        const last = run[run.length - 1];
        areaParts.push(`${line} L${last.x.toFixed(1)},${baselineY.toFixed(1)} L${first.x.toFixed(1)},${baselineY.toFixed(1)} Z`);
      }
      run = [];
    };

    for (const point of segment) {
      const value = getValue(point);
      if (typeof value !== "number" || !Number.isFinite(value)) {
        flushRun();
        continue;
      }
      validCount += 1;
      run.push({
        x: xOf(point.ts),
        y: yOf(value),
        ts: point.ts,
        value: Math.max(0, Math.min(clampMax, value)),
        index: indexByPoint.get(point) ?? 0,
      });
    }
    flushRun();
  }

  return {
    linePath: lineParts.join(" "),
    areaPath: areaParts.join(" "),
    singlePoints,
    validCount,
  };
}

export function buildHostResourceSvgGeometry(
  points: ReadonlyArray<HostResourcePoint>,
  startAtIso: string | null | undefined,
  endAtIso: string | null | undefined,
  bucketSeconds: number | null | undefined,
  options: { width?: number; height?: number; massDropEvents?: ReadonlyArray<MassDropEvent> | null } = {},
): HostResourceSvgGeometry {
  const width = Math.max(280, Math.round(options.width ?? 960));
  const height = Math.max(180, Math.round(options.height ?? 232));
  const margin = {
    top: 14,
    right: width < 440 ? 34 : 40,
    bottom: 28,
    left: width < 440 ? 36 : 42,
  };
  const plotWidth = Math.max(40, width - margin.left - margin.right);
  const plotHeight = Math.max(40, height - margin.top - margin.bottom);
  const sortedPoints = sortHostResourcePoints(points);

  const parsedStart = startAtIso ? Date.parse(startAtIso) / 1000 : NaN;
  const parsedEnd = endAtIso ? Date.parse(endAtIso) / 1000 : NaN;
  const pointMinTs = sortedPoints.length > 0 ? sortedPoints[0].ts : NaN;
  const pointMaxTs = sortedPoints.length > 0 ? sortedPoints[sortedPoints.length - 1].ts : NaN;

  let domainStartTs = Number.isFinite(parsedStart) ? parsedStart : pointMinTs;
  let domainEndTs = Number.isFinite(parsedEnd) ? parsedEnd : pointMaxTs;
  if (!Number.isFinite(domainStartTs) || !Number.isFinite(domainEndTs)) {
    const nowSec = Math.floor(Date.now() / 1000);
    domainEndTs = nowSec;
    domainStartTs = nowSec - 6 * 3600;
  }
  if (Number.isFinite(pointMinTs) && pointMinTs < domainStartTs) domainStartTs = pointMinTs;
  if (Number.isFinite(pointMaxTs) && pointMaxTs > domainEndTs) domainEndTs = pointMaxTs;
  if (domainEndTs <= domainStartTs) {
    domainEndTs = domainStartTs + 60;
  }
  const spanSeconds = domainEndTs - domainStartTs;

  let maxRunningVms = 0;
  for (const pt of sortedPoints) {
    if (typeof pt.core_running_vms === "number" && Number.isFinite(pt.core_running_vms) && pt.core_running_vms > maxRunningVms) {
      maxRunningVms = pt.core_running_vms;
    }
  }
  const vmAxisMax = computeHostResourceVmAxisMax(maxRunningVms);

  const xOf = (ts: number) => {
    const ratio = (ts - domainStartTs) / spanSeconds;
    return margin.left + Math.max(0, Math.min(1, ratio)) * plotWidth;
  };
  const yOf = (val: number) => {
    const ratio = Math.max(0, Math.min(100, val)) / 100;
    return margin.top + (1 - ratio) * plotHeight;
  };
  const yOfVm = (val: number) => {
    const ratio = Math.max(0, Math.min(vmAxisMax, val)) / vmAxisMax;
    return margin.top + (1 - ratio) * plotHeight;
  };
  const baselineY = margin.top + plotHeight;

  const indexByPoint = new Map<HostResourcePoint, number>();
  sortedPoints.forEach((pt, idx) => indexByPoint.set(pt, idx));
  const segments = splitHostResourceSegments(sortedPoints, bucketSeconds);

  const yValues = [0, 25, 50, 75, 100];
  const yTicks = yValues.map((value) => ({
    value,
    y: yOf(value),
    label: `${value}%`,
  }));

  const vmStep = vmAxisMax / 4;
  const vmTicks = [0, 1, 2, 3, 4].map((index) => {
    const value = index * vmStep;
    return {
      value,
      y: yOfVm(value),
      label: `${value}台`,
    };
  });

  const xTickCount = width < 440 ? 4 : width < 720 ? 5 : 6;
  const xTicks: Array<{ ts: number; x: number; label: string }> = [];
  for (let i = 0; i < xTickCount; i += 1) {
    const ratio = i / (xTickCount - 1);
    const ts = domainStartTs + ratio * spanSeconds;
    xTicks.push({
      ts,
      x: margin.left + ratio * plotWidth,
      label: formatHostResourceTick(ts, spanSeconds),
    });
  }

  const massDropMarkers = buildHostResourceMassDropMarkers(
    options.massDropEvents,
    domainStartTs,
    domainEndTs,
    margin,
    plotWidth,
    width,
  );
  const massDropMarkerClusters = clusterMassDropMarkers(
    massDropMarkers,
    HOST_RESOURCE_MARKER_CLUSTER_GAP_PX,
  );

  // Only keep persistent vertical drop range/stem/min-dot markers on buckets tied to
  // confirmed mass-drop incidents; routine buckets still expose min/max in hover tooltips.
  const massDropBucketTs = new Set<number>();
  for (const marker of massDropMarkers) {
    const telemetry = findMassDropBucketTelemetry(sortedPoints, marker.event.ts, bucketSeconds);
    if (telemetry && telemetry.hasVmDrop) {
      massDropBucketTs.add(telemetry.point.ts);
    }
  }

  const bucketPx = typeof bucketSeconds === "number" && Number.isFinite(bucketSeconds) && bucketSeconds > 0
    ? (bucketSeconds / spanSeconds) * plotWidth
    : 8;
  const bandWidth = Math.max(4, Math.min(12, bucketPx * 0.65));
  const vmDropRanges: HostResourceVmDropRange[] = [];
  if (massDropBucketTs.size > 0) {
    sortedPoints.forEach((pt, idx) => {
      if (!massDropBucketTs.has(pt.ts)) return;
      if (!hasHostResourceVmDrop(pt, bucketSeconds)) return;
      if (typeof pt.core_running_vms !== "number" || typeof pt.core_running_vms_min !== "number") return;
      const x = xOf(pt.ts);
      const yTop = yOfVm(pt.core_running_vms);
      const yBottom = yOfVm(pt.core_running_vms_min);
      const rawBandX = x - bandWidth / 2;
      const bandX = Math.max(margin.left, Math.min(margin.left + plotWidth - bandWidth, rawBandX));
      vmDropRanges.push({
        index: idx,
        ts: pt.ts,
        x,
        maxValue: pt.core_running_vms,
        minValue: pt.core_running_vms_min,
        avgValue: typeof pt.core_running_vms_avg === "number" && Number.isFinite(pt.core_running_vms_avg)
          ? pt.core_running_vms_avg
          : null,
        yTop,
        yBottom,
        bandX,
        bandWidth,
      });
    });
  }

  return {
    width,
    height,
    margin,
    plotWidth,
    plotHeight,
    domainStartTs,
    domainEndTs,
    spanSeconds,
    sortedPoints,
    yTicks,
    vmAxisMax,
    vmTicks,
    xTicks,
    cpu: buildSeriesPaths(segments, indexByPoint, (pt) => pt.cpu_percent, xOf, yOf, baselineY),
    mem: buildSeriesPaths(segments, indexByPoint, (pt) => pt.mem_percent, xOf, yOf, baselineY),
    vms: buildSeriesPaths(segments, indexByPoint, (pt) => pt.core_running_vms, xOf, yOfVm, baselineY, vmAxisMax),
    vmDropRanges,
    massDropMarkers,
    massDropMarkerClusters,
  };
}

export function findNearestHostResourcePointIndex(
  sortedPoints: ReadonlyArray<HostResourcePoint>,
  targetTs: number,
): number | null {
  if (sortedPoints.length === 0 || !Number.isFinite(targetTs)) return null;
  if (sortedPoints.length === 1) return 0;
  let lo = 0;
  let hi = sortedPoints.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (sortedPoints[mid].ts < targetTs) lo = mid + 1;
    else hi = mid;
  }
  const idx = lo;
  if (idx === 0) return 0;
  const prev = sortedPoints[idx - 1];
  const curr = sortedPoints[idx];
  return Math.abs(targetTs - prev.ts) <= Math.abs(curr.ts - targetTs) ? idx - 1 : idx;
}

export function computeHostResourceTooltipAlign(xRatio: number): "left" | "right" {
  return xRatio > 0.5 ? "right" : "left";
}

export function formatHostResourceError(error: unknown): string {
  if (error instanceof DOMException && error.name === "TimeoutError") {
    return "宿主机性能曲线请求超时，请稍后重试。";
  }
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    if (error.status === 404) return "性能趋势接口未就绪，请确认后端已升级。";
    if (error.status === 400 || error.status === 422) {
      const detail = extractDetailString(error);
      return detail ? `时间范围参数无效：${detail}` : "时间范围参数无效，请重新选择。";
    }
    if (error.status === 503) return "性能采样存储暂不可用，请稍后重试。";
    const detail = extractDetailString(error);
    return detail ? `性能曲线加载失败（HTTP ${error.status}）：${detail}` : `性能曲线加载失败（HTTP ${error.status}）。`;
  }
  return error instanceof Error && error.message
    ? `性能曲线加载失败：${error.message}`
    : "性能曲线加载失败，请检查网络连接。";
}

/* -------------------------------------------------------------------------- */
/* Login Vault & Unattended Boot Auto-Relogin Helpers                         */
/* -------------------------------------------------------------------------- */

export const MAX_RELOGIN_LOCATORS = 8;
export const MAX_PRE_DETECT_TAPS = 6;
export const MAX_STEPS_PER_TEMPLATE = 40;
export const MAX_GUARDS_PER_TEMPLATE = 20;

const BOOT_RELOGIN_STATUS_LABELS: Record<string, string> = {
  logged_in: "已确认在游戏内",
  detect_timeout: "检测超时（未领密）",
  succeeded: "自动重登成功",
  guard_triggered: "命中异常守卫已中止",
  manual_required: "触发人工接管条件已中止",
  failed: "自动重登失败",
  pending_unconfirmed: "已发密待确认",
};

export function resolveBootReloginStatusLabel(status: string | null | undefined): string {
  if (!status) return "暂无记录";
  const trimmed = status.trim();
  if (!trimmed) return "暂无记录";
  return BOOT_RELOGIN_STATUS_LABELS[trimmed] ?? OPS_ERROR_CODE_LABELS[trimmed] ?? trimmed;
}

export function isLoginVaultUnavailableError(error: unknown): boolean {
  if (!(error instanceof HttpStatusError)) return false;
  if (error.status !== 503) return false;
  const structured = extractOpsErrorCodeAndMessage(error);
  return structured?.code === "login_vault_unavailable";
}

export function isLoginVaultNotFoundError(error: unknown): boolean {
  if (!(error instanceof HttpStatusError)) return false;
  if (error.status !== 404) return false;
  const structured = extractOpsErrorCodeAndMessage(error);
  return !structured || structured.code === "login_vault_node_not_found";
}

export function formatLoginVaultError(error: unknown, fallback = "凭据库操作失败"): string {
  if (error instanceof HttpStatusError) {
    if (error.status === 401) return "登录会话已失效，请重新登录。";
    const structured = extractOpsErrorCodeAndMessage(error);
    if (structured) {
      return resolveOpsErrorCodeLabel(structured.code) !== structured.code
        ? resolveOpsErrorCodeLabel(structured.code)
        : (structured.message || `${fallback}（${structured.code}）`);
    }
    const detail = extractDetailString(error);
    if (error.status === 503) return OPS_ERROR_CODE_LABELS.login_vault_unavailable;
    return detail ? `${fallback}：${detail}` : `${fallback}（HTTP ${error.status}）`;
  }
  return error instanceof Error && error.message ? error.message : fallback;
}

function clampFinite(value: unknown, min: number, max: number, fallback: number): number {
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) return fallback;
  return Math.min(max, Math.max(min, Math.round(num * 1000) / 1000));
}

function isLocatorUsableForRelogin(locator: LoginLocator | null | undefined): boolean {
  if (!locator) return false;
  if (locator.type === "ui") {
    return Boolean(
      locator.resource_id?.trim()
      || locator.text?.trim()
      || locator.text_contains?.trim()
      || locator.content_desc?.trim()
      || locator.class_name?.trim(),
    );
  }
  if (locator.type === "image") {
    return Boolean(locator.asset_id?.trim());
  }
  if (locator.type === "activity") {
    return Boolean(locator.activity_contains?.trim());
  }
  return false;
}

function isLocatorUsableForPreDetectTap(locator: LoginLocator | null | undefined): boolean {
  if (!locator) return false;
  if (locator.type === "coords") {
    return Number.isFinite(locator.x) && Number.isFinite(locator.y);
  }
  if (locator.type === "activity" || locator.type === "none") return false;
  return isLocatorUsableForRelogin(locator);
}

export function normalizeReloginDetection(
  raw?: Partial<LoginReloginDetection> | null,
): LoginReloginDetection {
  const policy: LoginReloginTimeoutPolicy = raw?.on_detect_timeout === "reboot"
    ? "reboot"
    : "fallback_start";
  const sanitizeList = (list: unknown): LoginLocator[] => {
    if (!Array.isArray(list)) return [];
    return list
      .filter((loc): loc is LoginLocator => (
        Boolean(loc)
        && typeof loc === "object"
        && (loc as LoginLocator).type !== "coords"
        && (loc as LoginLocator).type !== "none"
      ))
      .slice(0, MAX_RELOGIN_LOCATORS)
      .map((loc) => ({ ...loc }));
  };
  const sanitizePreTaps = (list: unknown): LoginLocator[] => {
    if (!Array.isArray(list)) return [];
    return list
      .filter((loc): loc is LoginLocator => (
        Boolean(loc)
        && typeof loc === "object"
        && (loc as LoginLocator).type !== "activity"
        && (loc as LoginLocator).type !== "none"
      ))
      .slice(0, MAX_PRE_DETECT_TAPS)
      .map((loc) => ({ ...loc }));
  };
  return {
    enabled: Boolean(raw?.enabled),
    detect_timeout_seconds: clampFinite(raw?.detect_timeout_seconds, 5, 300, 30),
    poll_interval_seconds: clampFinite(raw?.poll_interval_seconds, 0.5, 5, 1.5),
    pre_tap_cooldown_seconds: clampFinite(raw?.pre_tap_cooldown_seconds, 0.5, 30, 2.5),
    pre_tap_max_triggers: Math.round(clampFinite(raw?.pre_tap_max_triggers, 1, 30, 6)),
    on_detect_timeout: policy,
    pre_detect_taps: sanitizePreTaps(raw?.pre_detect_taps),
    logged_in_locators: sanitizeList(raw?.logged_in_locators),
    logged_out_locators: sanitizeList(raw?.logged_out_locators),
  };
}

export function hasUnattendedSuccessAssertion(
  steps: ReadonlyArray<Pick<LoginStep, "enabled" | "action" | "on_timeout" | "locator">>,
): boolean {
  return steps.some((step) => (
    step.enabled !== false
    && step.action === "assert_success"
    && step.on_timeout !== "skip"
    && isLocatorUsableForRelogin(step.locator)
  ));
}

export function validateReloginDetection(
  template: Pick<LoginTemplate, "relogin_detection" | "steps"> & { manual_guards?: ReadonlyArray<unknown> },
): string[] {
  const issues: string[] = [];
  const rawDetection = template.relogin_detection;
  const detection = normalizeReloginDetection(rawDetection);
  const rawPre = Array.isArray(rawDetection?.pre_detect_taps) ? rawDetection.pre_detect_taps : [];
  const rawIn = Array.isArray(rawDetection?.logged_in_locators) ? rawDetection.logged_in_locators : [];
  const rawOut = Array.isArray(rawDetection?.logged_out_locators) ? rawDetection.logged_out_locators : [];
  if (template.steps.length > MAX_STEPS_PER_TEMPLATE) {
    issues.push(`动作步骤最多 ${MAX_STEPS_PER_TEMPLATE} 步（当前 ${template.steps.length} 步）`);
  }
  if (Array.isArray(template.manual_guards) && template.manual_guards.length > MAX_GUARDS_PER_TEMPLATE) {
    issues.push(`异常守卫最多 ${MAX_GUARDS_PER_TEMPLATE} 条（当前 ${template.manual_guards.length} 条）`);
  }
  if (rawPre.length > MAX_PRE_DETECT_TAPS) {
    issues.push(`检测前自动点击最多 ${MAX_PRE_DETECT_TAPS} 条`);
  }
  if (rawPre.some((loc) => loc?.type === "activity" || loc?.type === "none")) {
    issues.push("检测前自动点击仅支持参考图、控件或固定坐标");
  }
  if (rawIn.length > MAX_RELOGIN_LOCATORS || rawOut.length > MAX_RELOGIN_LOCATORS) {
    issues.push(`已登录/掉登录特征各最多 ${MAX_RELOGIN_LOCATORS} 条`);
  }
  if ([...rawIn, ...rawOut].some((loc) => loc?.type === "coords" || loc?.type === "none")) {
    issues.push("掉登录检测不支持固定坐标或空定位");
  }
  if (!detection.enabled) return issues;

  if ((detection.pre_detect_taps ?? []).some((loc) => !isLocatorUsableForPreDetectTap(loc))) {
    issues.push("部分检测前自动点击缺少有效坐标、匹配条件或参考图");
  }

  if (detection.logged_out_locators.length === 0) {
    issues.push("启用检测时至少需配置 1 条掉登录特征");
  } else if (detection.logged_out_locators.some((loc) => !isLocatorUsableForRelogin(loc))) {
    issues.push("部分掉登录特征缺少有效匹配条件或参考图");
  }
  if (detection.on_detect_timeout === "reboot" && detection.logged_in_locators.length === 0) {
    issues.push("选择「超时重启」时至少需配置 1 条已登录特征");
  } else if (detection.logged_in_locators.some((loc) => !isLocatorUsableForRelogin(loc))) {
    issues.push("部分已登录特征缺少有效匹配条件或参考图");
  }
  if (template.steps.some((step) => step.enabled !== false && step.action === "pause_manual")) {
    issues.push("托管无人值守重登不能包含启用的「人工暂停」步骤，请禁用或移除后再启用");
  }
  if (!hasUnattendedSuccessAssertion(template.steps)) {
    issues.push("托管无人值守重登须至少包含 1 条启用、不可跳过且带定位器的「校验登录成功」步骤");
  }
  return issues;
}

export function evaluateTemplateExecutable(
  template: Pick<LoginTemplate, "steps"> & { manual_guards?: ReadonlyArray<unknown> },
): { executable: boolean; issues: string[] } {
  const issues: string[] = [];
  if (template.steps.length === 0) {
    issues.push("至少需要 1 个动作步骤");
  } else if (template.steps.length > MAX_STEPS_PER_TEMPLATE) {
    issues.push(`动作步骤最多 ${MAX_STEPS_PER_TEMPLATE} 步（当前 ${template.steps.length} 步）`);
  }
  if (Array.isArray(template.manual_guards) && template.manual_guards.length > MAX_GUARDS_PER_TEMPLATE) {
    issues.push(`异常守卫最多 ${MAX_GUARDS_PER_TEMPLATE} 条（当前 ${template.manual_guards.length} 条）`);
  }
  const enabledSteps = template.steps.filter((step) => step.enabled !== false);
  if (template.steps.length > 0 && enabledSteps.length === 0) {
    issues.push("没有已启用的步骤");
  }
  let hasActionOrEvidence = false;
  for (const step of enabledSteps) {
    if (step.action === "assert_success") {
      if (!step.locator || step.locator.type === "none" || !isLocatorUsableForRelogin(step.locator) || step.on_timeout === "skip") {
        issues.push(`成功校验步骤「${step.name || step.id}」须配置有效定位条件且不可设为跳过`);
      } else {
        hasActionOrEvidence = true;
      }
    } else if (step.action === "pause_manual") {
      hasActionOrEvidence = true;
    } else if (
      (step.action === "tap" || step.action === "input_text" || step.action === "wait_ui")
      && step.on_timeout !== "skip"
    ) {
      hasActionOrEvidence = true;
    }
  }
  if (enabledSteps.length > 0 && !hasActionOrEvidence) {
    issues.push("须至少包含 1 个不可跳过的点击、输入、等待界面、成功校验或人工暂停步骤");
  }
  return { executable: issues.length === 0, issues };
}

export function isTemplateUnattendedReady(
  template: (Pick<LoginTemplate, "relogin_detection" | "steps"> & { manual_guards?: ReadonlyArray<unknown> }) | null | undefined,
): boolean {
  if (!template) return false;
  const detection = normalizeReloginDetection(template.relogin_detection);
  return detection.enabled
    && evaluateTemplateExecutable(template).executable
    && validateReloginDetection(template).length === 0;
}

export function buildAccountLoginParams(input: {
  templateId: string;
  useSavedCredential: boolean;
  credentialSessionId?: string | null;
  saveCredentialsToVault?: boolean;
  gamePackageOverride?: string;
  concurrency?: number;
}): Record<string, unknown> {
  const templateId = input.templateId.trim();
  const params: Record<string, unknown> = {
    template_id: templateId,
    concurrency: Math.max(1, Math.min(4, Math.trunc(input.concurrency ?? 1))),
  };
  const pkg = input.gamePackageOverride?.trim();
  if (pkg) {
    params.game_package_override = pkg;
  }
  if (input.useSavedCredential) {
    params.use_saved_credential = true;
  } else {
    const sessionId = input.credentialSessionId?.trim();
    if (!sessionId) {
      throw new Error("缺少一次性内存登录凭据会话 ID");
    }
    params.credential_session_id = sessionId;
    if (input.saveCredentialsToVault) {
      params.save_credentials_to_vault = true;
    }
  }
  return params;
}

export function attachVmCloneVaultAndLoginParams(
  baseParams: Record<string, unknown>,
  options: {
    saveToVault: boolean;
    autoLogin: boolean;
    credentialSessionId?: string | null;
    autoLoginTemplateId?: string | null;
    autoLoginConcurrency?: number;
    vaultTemplateId?: string | null;
    autoReloginEnabled?: boolean;
  },
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...baseParams };
  // Defensive guard: never allow plaintext credentials into ops job params.
  delete next.username;
  delete next.password;
  delete next.credentials;
  delete next.auto_login_template_id;
  delete next.auto_login_credential_session_id;
  delete next.auto_login_concurrency;
  delete next.save_credentials_to_vault;
  delete next.vault_template_id;
  delete next.auto_relogin_enabled;

  const needSession = options.saveToVault || options.autoLogin;
  if (!needSession) return next;

  const sessionId = options.credentialSessionId?.trim();
  if (!sessionId) {
    throw new Error("启用克隆后自动登号或保存到凭据库需要提供一次性内存凭据会话 ID");
  }
  next.auto_login_credential_session_id = sessionId;

  const loginTpl = options.autoLogin ? (options.autoLoginTemplateId?.trim() || "") : "";
  if (options.autoLogin) {
    if (!loginTpl) {
      throw new Error("请选择自动登号动作模板");
    }
    next.auto_login_template_id = loginTpl;
    next.auto_login_concurrency = Math.max(1, Math.min(4, Math.trunc(options.autoLoginConcurrency ?? 1)));
    next.auto_register_nodes = true;
  }

  if (options.saveToVault) {
    next.save_credentials_to_vault = true;
    const vaultTpl = options.vaultTemplateId?.trim() || "";
    if (vaultTpl) {
      next.vault_template_id = vaultTpl;
    }
    const effectiveTpl = vaultTpl || loginTpl;
    if (options.autoReloginEnabled && effectiveTpl) {
      next.auto_relogin_enabled = true;
    } else if (options.autoReloginEnabled && !effectiveTpl) {
      throw new Error("克隆后默认开启自动重登须选择绑定的登号模板");
    }
  }
  return next;
}
