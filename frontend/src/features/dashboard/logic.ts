import type {
  DashboardBurstAlert,
  DashboardProxySummary,
  DashboardStatus,
  HostMemoryGuardCoreStatus,
  RecentMassDropCore,
  RuntimeMetricsRange,
  RuntimeMetricsResponse,
  SchedulerPreview,
} from "../../types";
import { formatDateTime } from "../../utils";
import { formatCrashSummaryText } from "../events/formatters";
import { maskIpsInText } from "../shared/privacy";

type TaskCenterStatusTone = "running" | "paused" | "stopped" | "busy" | "unknown";
type WindowProgressItem = DashboardStatus["window_progress"][number];
type WindowProgressCycle = WindowProgressItem["cycle_progress"][number];

function formatPendingNodeLabel(node: WindowProgressCycle["pending_nodes"][number]): string {
  const identity = node.node_id != null ? `节点 ${node.node_id}` : node.node_key;
  if (node.name && node.name !== String(node.node_id ?? "")) {
    return `${identity}（${node.name}）`;
  }
  return identity;
}

export function taskCenterDisplayStatus(dashboard: DashboardStatus | null): { label: string; tone: TaskCenterStatusTone } {
  if (!dashboard) {
    return { label: "状态未知", tone: "unknown" };
  }
  const state = dashboard.task_center.state
    ?? dashboard.task_center.scheduler.lifecycle_state
    ?? (dashboard.task_center.running ? "running" : "stopped");
  if (state === "paused") {
    return { label: "调度暂停", tone: "paused" };
  }
  if (dashboard.task_center.stop_requested || state === "stopping") {
    return { label: "正在停止", tone: "busy" };
  }
  if (state === "starting") {
    return { label: "正在启动", tone: "busy" };
  }
  if (dashboard.task_center.running || state === "running") {
    return { label: "调度运行中", tone: "running" };
  }
  if (dashboard.task_center.resume_available || dashboard.task_center.scheduler.resume_available) {
    return { label: "可继续", tone: "paused" };
  }
  return { label: "未启动", tone: "stopped" };
}

function localDayString(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function runtimeMetricsMatchesRange(
  metrics: Pick<RuntimeMetricsResponse, "range" | "start_day" | "end_day"> | null | undefined,
  range: RuntimeMetricsRange,
  now = new Date(),
): boolean {
  if (!metrics) return false;
  if (range === "yesterday") {
    const yesterday = new Date(now);
    yesterday.setDate(yesterday.getDate() - 1);
    const expectedDay = localDayString(yesterday);
    return (
      metrics.range === "day"
      && metrics.start_day === expectedDay
      && (metrics.end_day == null || metrics.end_day === expectedDay)
    );
  }
  if (range === "day") {
    const today = localDayString(now);
    return (
      metrics.range === "day"
      && (metrics.start_day == null || metrics.start_day === today)
    );
  }
  return metrics.range === range;
}

export function reconcileWindowProgressCycleSelection(
  windowProgress: Array<Pick<WindowProgressItem, "key" | "selected_cycle" | "cycle_progress">>,
  currentSelection: Record<string, number>,
): Record<string, number> {
  const next: Record<string, number> = {};
  for (const item of windowProgress) {
    const availableCycles = item.cycle_progress.map((cycle) => cycle.cycle);
    const fallbackCycle = item.selected_cycle ?? availableCycles[0] ?? 1;
    const currentCycle = currentSelection[item.key];
    next[item.key] = currentCycle != null && availableCycles.includes(currentCycle) ? currentCycle : fallbackCycle;
  }
  return next;
}

export function resolveWindowProgressSnapshot(
  item: Pick<WindowProgressItem, "total" | "completed" | "running" | "queued" | "cycle_progress" | "selected_cycle" | "estimated_remaining_minutes">,
  preferredCycle?: number | null,
): {
  selectedCycle: number;
  selectedCycleProgress: WindowProgressCycle | null;
  value: number;
  running: number;
  queued: number;
  percent: number;
  pendingTooltip: string;
} {
  const selectedCycle = preferredCycle ?? item.selected_cycle ?? item.cycle_progress[0]?.cycle ?? 1;
  const selectedCycleProgress = item.cycle_progress.find((cycle) => cycle.cycle === selectedCycle) ?? item.cycle_progress[0] ?? null;
  const value = selectedCycleProgress?.completed ?? selectedCycleProgress?.active ?? item.completed;
  const running = selectedCycleProgress?.running ?? item.running;
  const queued = selectedCycleProgress?.queued ?? item.queued;
  const percent = item.total > 0 ? Math.min(100, Math.round((value / item.total) * 100)) : 0;
  const pendingNodes = selectedCycleProgress?.pending_nodes ?? [];
  const pendingTooltip = pendingNodes.length > 0
    ? `第 ${selectedCycle} 轮未完成节点：${pendingNodes.map(formatPendingNodeLabel).join("、")}`
    : `第 ${selectedCycle} 轮节点已全部完成`;
  return {
    selectedCycle,
    selectedCycleProgress,
    value,
    running,
    queued,
    percent,
    pendingTooltip,
  };
}

export function burstAlertActionText(result: string): string {
  if (result === "threshold_reboot") {
    return "连续告警重启";
  }
  if (result === "reboot") {
    return "规则触发重启";
  }
  return "异常重启";
}

export function formatBurstAlertSummary(alert: DashboardBurstAlert): {
  headline: string;
  meta: string;
  tooltip: string;
} {
  const actionText = burstAlertActionText(alert.result);
  const headline = `${alert.core_id} · ${alert.rule_id}`;
  const meta = `近 ${alert.window_minutes} 分钟 · 最近一次：${actionText}`;
  const previewNodes = alert.node_keys.slice(0, 8);
  const remaining = Math.max(0, alert.node_keys.length - previewNodes.length);
  const nodesText = previewNodes.length > 0
    ? `；涉及节点：${previewNodes.join("、")}${remaining > 0 ? ` 等 ${alert.node_keys.length} 个` : ""}`
    : "";
  const tooltip = `${headline}（${meta}，${alert.affected_nodes} 节点 / ${alert.event_count} 次）${nodesText}`;
  return { headline, meta, tooltip };
}

export function formatRecentMassDropCoreSummary(
  core: RecentMassDropCore,
  options: { privacyMode?: boolean } = {},
): {
  coreLabel: string;
  latestTime: string;
  dropLabel: string;
  crashText: string;
  meta: string;
  tooltip: string;
} {
  const privacyMode = Boolean(options.privacyMode);
  const coreLabel = maskIpsInText(core.core_id, privacyMode);
  const latestRaw = core.latest_at_local || core.latest_at_utc;
  const latestTime = latestRaw ? formatDateTime(latestRaw) : "—";
  const missing = Math.max(0, Math.round(core.max_single_drop.suddenly_missing));
  const logical = Math.max(0, Math.round(core.max_single_drop.logical_running));
  const dropLabel = `最大单次 ${missing} / ${logical} 台`;
  const crashText = maskIpsInText(
    formatCrashSummaryText(core.crash_summary, {
      maxModules: 2,
      separator: ", ",
      includeExceptionCodes: false,
      emptyText: "",
    }),
    privacyMode,
  );
  const fullCrashText = maskIpsInText(
    formatCrashSummaryText(core.crash_summary, {
      maxModules: 3,
      maxCodes: 2,
      separator: ", ",
      includeExceptionCodes: true,
      emptyText: "",
    }),
    privacyMode,
  );
  const meta = crashText ? `${dropLabel} · ${crashText}` : dropLabel;
  const tooltipParts = [
    `${coreLabel} 近 24h 集中掉线 ${core.count} 次`,
    `最近 ${latestTime}`,
    dropLabel,
  ];
  if (fullCrashText) tooltipParts.push(`崩溃指纹：${fullCrashText}`);
  tooltipParts.push("点击查看宿主机趋势图");
  return {
    coreLabel,
    latestTime,
    dropLabel,
    crashText,
    meta,
    tooltip: tooltipParts.join(" · "),
  };
}

export function resolveProxySummaryMonitoredTotal(
  proxySummary: Pick<DashboardProxySummary, "egress_total" | "egress_monitored_total" | "egress_unmonitored">,
): number {
  return proxySummary.egress_monitored_total
    ?? Math.max(0, proxySummary.egress_total - (proxySummary.egress_unmonitored ?? 0));
}

export function resolveProxySummarySquareTone(
  proxySummary: DashboardProxySummary | null | undefined,
): "green" | "yellow" | "red" | "gray" {
  if (!proxySummary || proxySummary.enabled_cores === 0) {
    return "gray";
  }
  if (proxySummary.offline_or_error_cores > 0 || proxySummary.ddns_error_cores > 0) {
    return "red";
  }
  if (
    proxySummary.egress_unhealthy > 0
    || (proxySummary.egress_degraded ?? 0) > 0
    || proxySummary.restart_required_cores > 0
    || proxySummary.egress_disabled > 0
  ) {
    return "yellow";
  }
  return proxySummary.running_cores > 0 ? "green" : "gray";
}

const SCHEDULER_BLOCKED_REASON_LABELS: Record<string, string> = {
  host_memory_low: "宿主机可用内存不足",
  scheduler_relaunch_limit_reached: "意外停机补拉已达上限",
};

export function schedulerBlockedReasonText(reason?: string | null): string {
  if (!reason) return "已阻塞";
  return SCHEDULER_BLOCKED_REASON_LABELS[reason] ?? reason;
}

export type SchedulerMemoryGuardNoticeCore = {
  coreId: string;
  paused: boolean;
  stale: boolean;
  summaryText: string;
};

export type SchedulerMemoryGuardNotice = {
  title: string;
  cores: SchedulerMemoryGuardNoticeCore[];
  blockedCount: number;
  blockedDetail: string | null;
};

function formatMemoryGuardReleaseText(status: HostMemoryGuardCoreStatus): string {
  const resumeAvail = status.resume_avail_mib;
  if (status.paused && status.min_avail_mib > 0) {
    const reserveFloor = status.min_avail_mib + status.per_vm_reserve_mib;
    const effectiveReleaseTarget = Math.max(resumeAvail, reserveFloor);
    if (effectiveReleaseTarget > resumeAvail) {
      return `恢复需 ≥ ${effectiveReleaseTarget} MiB（迟滞 ${resumeAvail} / 含单台预扣 ${reserveFloor} MiB）`;
    }
  }
  return `恢复 ${resumeAvail} MiB`;
}

function formatMemoryGuardCoreSummary(status: HostMemoryGuardCoreStatus): string {
  const availMib = status.effective_avail_mib ?? status.phys_avail_mib;
  const availText = typeof availMib === "number" && Number.isFinite(availMib) ? `${availMib} MiB` : "未知";
  const releaseText = formatMemoryGuardReleaseText(status);
  if (status.stale) {
    if (status.paused) {
      return typeof availMib === "number" && Number.isFinite(availMib)
        ? `样本过期暂缓新开（有效可用 ${availText} / 触发 ${status.min_avail_mib} MiB · ${releaseText}）`
        : `样本过期暂缓新开（触发 ${status.min_avail_mib} MiB · ${releaseText}）`;
    }
    return "样本过期暂缓新开";
  }
  const reserveNote = status.pending_reserve_mib > 0 ? `（含预留 ${status.pending_reserve_mib} MiB）` : "";
  return `有效可用 ${availText}${reserveNote} / 触发 ${status.min_avail_mib} MiB · ${releaseText}`;
}

export function resolveSchedulerMemoryGuardNotice(
  preview: Pick<SchedulerPreview, "memory_pressure_cores" | "blocked_nodes"> | null | undefined,
): SchedulerMemoryGuardNotice | null {
  if (!preview) return null;

  const cores: SchedulerMemoryGuardNoticeCore[] = [];
  const coveredCoreIds = new Set<string>();
  const coreEntries = Object.entries(preview.memory_pressure_cores ?? {}).sort(([left], [right]) => (
    left.localeCompare(right)
  ));
  for (const [coreId, status] of coreEntries) {
    if (!status || status.min_avail_mib <= 0 || (!status.paused && !status.stale)) continue;
    coveredCoreIds.add(coreId);
    cores.push({
      coreId,
      paused: Boolean(status.paused),
      stale: Boolean(status.stale),
      summaryText: formatMemoryGuardCoreSummary(status),
    });
  }

  const memoryBlockedNodes = (preview.blocked_nodes ?? []).filter((node) => node.reason === "host_memory_low");
  const blockedCount = memoryBlockedNodes.length;
  if (cores.length === 0 && blockedCount === 0) return null;

  const uncoveredBlocked = memoryBlockedNodes.filter((node) => !coveredCoreIds.has(node.core_id));
  let blockedDetail: string | null = null;
  if (uncoveredBlocked.length > 0) {
    const first = uncoveredBlocked[0];
    const uncoveredCoreIds = Array.from(new Set(uncoveredBlocked.map((node) => node.core_id))).sort();
    const detailText = first.detail?.trim() || schedulerBlockedReasonText(first.reason);
    blockedDetail = uncoveredCoreIds.length > 0
      ? `${uncoveredCoreIds.join("、")}：${detailText}`
      : detailText;
  }

  const hasPaused = cores.some((item) => item.paused) || blockedCount > 0;
  const hasStaleOnly = cores.some((item) => item.stale && !item.paused);
  const title = hasPaused && hasStaleOnly
    ? "宿主机内存护栏受限（含样本过期）"
    : hasPaused
      ? "宿主机内存护栏已暂停新开"
      : "宿主机内存样本过期暂缓新开";

  return {
    title,
    cores,
    blockedCount,
    blockedDetail,
  };
}
