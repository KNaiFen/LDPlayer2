import type { DashboardBurstAlert, DashboardProxySummary, DashboardStatus } from "../../types";

type TaskCenterStatusTone = "running" | "paused" | "stopped" | "busy";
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
  const state = dashboard?.task_center.state
    ?? dashboard?.task_center.scheduler.lifecycle_state
    ?? (dashboard?.task_center.running ? "running" : "stopped");
  if (state === "paused") {
    return { label: "调度暂停", tone: "paused" };
  }
  if (dashboard?.task_center.stop_requested || state === "stopping") {
    return { label: "正在停止", tone: "busy" };
  }
  if (state === "starting") {
    return { label: "正在启动", tone: "busy" };
  }
  if (dashboard?.task_center.running || state === "running") {
    return { label: "调度继续", tone: "running" };
  }
  if (dashboard?.task_center.resume_available || dashboard?.task_center.scheduler.resume_available) {
    return { label: "可继续", tone: "paused" };
  }
  return { label: "未启动", tone: "stopped" };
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
