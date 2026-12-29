import React from "react";
import { AlertCircle, Pause, Play, Power, RefreshCw } from "lucide-react";
import type {
  DashboardStatus,
  NodeInfo,
  OperationalEvent,
  PreviewHealthResponse,
  RuntimeMetricsRange,
  RuntimeMetricsResponse,
  SchedulerPreview,
  StuckPreviewResponse,
} from "../../types";
import { CurrentWindowPanel } from "./CurrentWindowPanel";
import { DashboardInsightsSidebar } from "./DashboardInsightsSidebar";
import { OperationalEventsPanel } from "./OperationalEventsPanel";
import { PreviewHealthPanel } from "./PreviewHealthPanel";
import { RuntimeMetricsPanel } from "./RuntimeMetricsPanel";
import { StuckPreviewPanel } from "./StuckPreviewPanel";
import {
  resolveProxySummaryMonitoredTotal,
  resolveProxySummarySquareTone,
  taskCenterDisplayStatus,
} from "./logic";

const HEALTH_STEP_CELLS = 24;

type HealthStepTone = "on" | "warn" | "alert" | "empty";

function buildHealthStepCells(
  healthy: number,
  warning: number,
  critical: number,
  idle: number,
): HealthStepTone[] {
  const buckets: Array<{ tone: HealthStepTone; count: number }> = [
    { tone: "on", count: Math.max(0, healthy) },
    { tone: "warn", count: Math.max(0, warning) },
    { tone: "alert", count: Math.max(0, critical) },
    { tone: "empty", count: Math.max(0, idle) },
  ];
  const total = buckets.reduce((sum, bucket) => sum + bucket.count, 0);
  if (total <= 0) {
    return Array.from({ length: HEALTH_STEP_CELLS }, () => "empty");
  }

  const shares = buckets.map((bucket) => (bucket.count / total) * HEALTH_STEP_CELLS);
  const allocated = shares.map((share, idx) => (
    buckets[idx].count > 0 ? Math.max(1, Math.floor(share)) : 0
  ));

  let sum = allocated.reduce((acc, value) => acc + value, 0);
  while (sum > HEALTH_STEP_CELLS) {
    let trimIdx = -1;
    for (const candidateIdx of [3, 0, 1, 2]) {
      if (allocated[candidateIdx] > 1 && (trimIdx === -1 || allocated[candidateIdx] > allocated[trimIdx])) {
        trimIdx = candidateIdx;
      }
    }
    if (trimIdx === -1) break;
    allocated[trimIdx] -= 1;
    sum -= 1;
  }

  while (sum < HEALTH_STEP_CELLS) {
    let bestIdx = -1;
    let bestRemainder = -Infinity;
    for (let idx = 0; idx < buckets.length; idx += 1) {
      if (buckets[idx].count <= 0) continue;
      const remainder = shares[idx] - allocated[idx];
      if (remainder > bestRemainder) {
        bestRemainder = remainder;
        bestIdx = idx;
      }
    }
    if (bestIdx === -1) break;
    allocated[bestIdx] += 1;
    sum += 1;
  }

  const cells: HealthStepTone[] = [];
  for (let idx = 0; idx < buckets.length; idx += 1) {
    for (let step = 0; step < allocated[idx]; step += 1) {
      cells.push(buckets[idx].tone);
    }
  }
  return cells.slice(0, HEALTH_STEP_CELLS);
}

export function DashboardPage({
  dashboard,
  nodes,
  schedulerPreview,
  previewHealth,
  stuckPreviews,
  stuckPreviewsLoading,
  stuckPreviewsError,
  runtimeMetrics,
  runtimeMetricsRange,
  operationalEvents,
  operationsError,
  error,
  onRetry,
  onRuntimeMetricsRangeChange,
  onStart,
  onStop,
  onPause,
  onResume,
  lifecycleBusy,
  privacyMode,
  onOpenNode,
  onOpenProxy,
  onOpenOpsResource,
  onOpenOpsQueue,
  onAcknowledgeAlerts,
  acknowledgingAlerts = false,
}: {
  dashboard: DashboardStatus | null;
  nodes: NodeInfo[];
  schedulerPreview: SchedulerPreview | null;
  previewHealth: PreviewHealthResponse | null;
  stuckPreviews: StuckPreviewResponse | null;
  stuckPreviewsLoading: boolean;
  stuckPreviewsError: string;
  runtimeMetrics: RuntimeMetricsResponse | null;
  runtimeMetricsRange: RuntimeMetricsRange;
  operationalEvents: OperationalEvent[];
  operationsError: string;
  error?: string;
  onRetry?: () => void;
  onRuntimeMetricsRangeChange: (range: RuntimeMetricsRange) => void;
  onStart: () => void;
  onStop: () => void;
  onPause: () => void;
  onResume: () => void;
  lifecycleBusy: boolean;
  privacyMode: boolean;
  onOpenNode: (node: NodeInfo) => void;
  onOpenProxy?: () => void;
  onOpenOpsResource?: (coreId: string, options?: { latestAtUtc?: string }) => void;
  onOpenOpsQueue?: () => void;
  onAcknowledgeAlerts?: () => Promise<void> | void;
  acknowledgingAlerts?: boolean;
}) {
  const hasSnapshot = dashboard !== null;
  const controlsDisabled = lifecycleBusy || !hasSnapshot;
  const summary = dashboard?.summary;
  const attention = dashboard?.attention_summary ?? {};
  const criticalCount = attention.critical ?? 0;
  const warningCount = attention.warning ?? 0;
  const activeCount = attention.active ?? 0;
  const queueSize = summary?.launch_queue_size ?? 0;
  const runningNodes = summary?.running_nodes ?? 0;
  const totalNodes = summary?.total_nodes ?? nodes.length;
  const availableSlots = schedulerPreview?.capacity.available_slots;

  const healthCounts = dashboard?.health_counts ?? {};
  const healthyCount = healthCounts.healthy ?? 0;
  const warningHealthCount = healthCounts.warning ?? 0;
  const criticalHealthCount = healthCounts.critical ?? 0;
  const idleCount = healthCounts.idle ?? 0;
  const healthStepCells = hasSnapshot
    ? buildHealthStepCells(healthyCount, warningHealthCount, criticalHealthCount, idleCount)
    : Array.from({ length: HEALTH_STEP_CELLS }, () => "empty" as HealthStepTone);

  const healthTone = !hasSnapshot
    ? "unknown"
    : criticalCount > 0
      ? "critical"
      : warningCount > 0
        ? "warning"
        : "healthy";
  const healthLabel = !hasSnapshot
    ? (error ? "加载失败" : "状态未知")
    : criticalCount > 0
      ? "异常"
      : warningCount > 0
        ? "留意"
        : "健康";
  const healthInlineCount = hasSnapshot
    ? (criticalCount > 0 ? `${criticalCount} 异常` : warningCount > 0 ? `${warningCount} 预警` : null)
    : null;

  const windowProgress = dashboard?.window_progress ?? [];
  const progressTotal = windowProgress.reduce((total, item) => total + item.total, 0);
  const progressDone = windowProgress.reduce((total, item) => total + item.completed, 0);
  const progressRemaining = windowProgress.reduce((total, item) => total + item.remaining, 0);

  const successes = summary?.total_successes ?? 0;
  const timeouts = summary?.total_timeouts ?? 0;
  const reboots = summary?.total_reboots ?? 0;
  const outcomeTotal = successes + timeouts;
  const successRateText = hasSnapshot && outcomeTotal > 0 ? `${Math.round((successes / outcomeTotal) * 100)}%` : "—";

  const currentWindows = dashboard?.task_center.scheduler.current_windows ?? [];
  const taskCenterState = dashboard?.task_center.state
    ?? dashboard?.task_center.scheduler.lifecycle_state
    ?? (dashboard?.task_center.running ? "running" : "stopped");
  const taskCenterStatus = taskCenterDisplayStatus(dashboard);
  const statusSqClass = taskCenterStatus.tone === "running"
    ? "green"
    : taskCenterStatus.tone === "paused"
      ? "yellow"
      : taskCenterStatus.tone === "busy"
        ? "orange"
        : taskCenterStatus.tone === "unknown"
          ? (error ? "red" : "gray")
          : "gray";
  const canResume = Boolean(dashboard?.task_center.resume_available ?? dashboard?.task_center.scheduler.resume_available);
  const currentWindowSummary = !hasSnapshot
    ? (error ? "加载失败，暂无法获取调度状态" : "暂未获取调度快照")
    : currentWindows.length > 0
      ? currentWindows.map((item) => `${item.plan_name ?? item.group_name} ${item.start}-${item.end} · ${item.mode}`).join(" / ")
      : "当前不在运行时间段";
  const proxySummary = dashboard?.proxy_summary;
  const showProxySummary = Boolean(proxySummary && proxySummary.configured_cores > 0);
  const proxySummarySquareTone = resolveProxySummarySquareTone(proxySummary);
  const monitoredEgressTotal = proxySummary ? resolveProxySummaryMonitoredTotal(proxySummary) : 0;
  const opsMaintenance = dashboard?.ops_maintenance ?? null;
  const maintenanceBlockingTaskCenter = Boolean(opsMaintenance?.blocking_task_center);
  const maintenanceNoticeText = (() => {
    if (!maintenanceBlockingTaskCenter) return "";
    const parts: string[] = [];
    if ((opsMaintenance?.recovery_required_jobs ?? 0) > 0) {
      parts.push(`${opsMaintenance?.recovery_required_jobs} 个待恢复维护任务`);
    }
    if ((opsMaintenance?.active_jobs ?? 0) > 0) {
      parts.push(`${opsMaintenance?.active_jobs} 个进行中/排队中维护任务`);
    }
    const hostCores = opsMaintenance?.host_exclusive_cores ?? [];
    if (hostCores.length > 0) {
      parts.push(`宿主机独占维护（${hostCores.join("、")}）`);
    }
    const detail = parts.length > 0 ? parts.join("、") : "运维维护占位";
    return `当前存在${detail}，任务中心暂无法启动或继续；如需解除请等待完成或前往运维队列处理。`;
  })();
  const startResumeDisabledTitle = maintenanceBlockingTaskCenter ? maintenanceNoticeText : undefined;

  return (
    <div className="dashboard-page">
      {!hasSnapshot && (error || onRetry) && (
        <div className="dashboard-operations-notice is-error" role="alert">
          <div className="dashboard-notice-copy">
            <AlertCircle size={15} aria-hidden="true" />
            <span>{error ? `状态未知 / 加载失败：${error}` : "状态未知，暂未获取控制台快照"}</span>
          </div>
          {onRetry && (
            <button className="secondary-button" type="button" onClick={onRetry}>
              <RefreshCw size={14} aria-hidden="true" /> 重试
            </button>
          )}
        </div>
      )}
      {operationsError && (
        <div className="dashboard-operations-notice" role="status">
          <div className="dashboard-notice-copy">
            <AlertCircle size={15} aria-hidden="true" />
            <span>{operationsError}</span>
          </div>
        </div>
      )}
      {maintenanceBlockingTaskCenter && (
        <div className="dashboard-operations-notice" role="status">
          <div className="dashboard-notice-copy">
            <AlertCircle size={15} aria-hidden="true" />
            <span>{maintenanceNoticeText}</span>
          </div>
          {onOpenOpsQueue && (
            <button className="secondary-button" type="button" onClick={onOpenOpsQueue}>
              查看运维队列
            </button>
          )}
        </div>
      )}

      <section className="command-strip" aria-label="任务中心指挥舱">
        <div className="command-status-group">
          <span className={`command-status mono ${taskCenterStatus.tone}`}>
            <span className={`sq ${statusSqClass}`} aria-hidden="true" />
            <span>{taskCenterStatus.label}</span>
          </span>
          <p className="command-window-summary mono" title={currentWindowSummary}>{currentWindowSummary}</p>
        </div>
        <div className="command-controls">
          <button className="ghost-button cmd-btn-pause" type="button" onClick={onPause} disabled={controlsDisabled}>
            <Pause size={14} aria-hidden="true" /> 暂停
          </button>
          <button
            className="ghost-button cmd-btn-resume"
            type="button"
            onClick={onResume}
            disabled={controlsDisabled || maintenanceBlockingTaskCenter || (!canResume && taskCenterState !== "paused")}
            title={startResumeDisabledTitle}
          >
            <RefreshCw size={14} aria-hidden="true" /> 继续
          </button>
          <button className="secondary-button cmd-btn-stop" type="button" onClick={onStop} disabled={controlsDisabled}>
            <Power size={14} aria-hidden="true" /> 停止
          </button>
          <button
            className="primary-button cmd-btn-start"
            type="button"
            onClick={onStart}
            disabled={controlsDisabled || maintenanceBlockingTaskCenter}
            title={startResumeDisabledTitle}
          >
            <Play size={14} aria-hidden="true" /> 启动
          </button>
        </div>
      </section>

      <section className="kpi-band" aria-label="关键运行指标">
        <div className="kpi-cell">
          <span className="kpi-label mono">01 // 总体健康</span>
          <strong className={`kpi-value ${healthTone}`}>
            <span>{healthLabel}</span>
            {healthInlineCount && <small className="kpi-inline-count mono">{healthInlineCount}</small>}
          </strong>
          <div className="step-bar" aria-label="节点健康分布">
            {healthStepCells.map((tone, idx) => (
              <span
                key={idx}
                className={`step-cell ${tone === "empty" ? "" : tone}`.trim()}
              />
            ))}
          </div>
          <span className="kpi-sub mono">
            {hasSnapshot
              ? `健康 ${healthyCount} · 警告 ${warningHealthCount} · 异常 ${criticalHealthCount} · 空闲 ${idleCount}`
              : (error ? "加载失败，暂无健康快照" : "等待首次健康快照")}
          </span>
        </div>

        <div className="kpi-cell">
          <span className="kpi-label mono">02 // 队列压力</span>
          <strong className="kpi-value mono">{hasSnapshot ? `${runningNodes} / ${totalNodes}` : "— / —"}</strong>
          <span className="kpi-sub mono">
            {hasSnapshot
              ? `活跃 ${activeCount} · 排队 ${queueSize} · 空位 ${availableSlots ?? "—"}`
              : "活跃 — · 排队 — · 空位 —"}
          </span>
        </div>

        <div className="kpi-cell">
          <span className="kpi-label mono">03 // 当前窗口进度</span>
          <strong className="kpi-value mono">
            {!hasSnapshot ? "—" : progressTotal > 0 ? `${progressDone} / ${progressTotal}` : "无窗口"}
          </strong>
          <span className="kpi-sub mono">
            {!hasSnapshot
              ? "等待窗口快照"
              : windowProgress.length > 0
                ? `剩余 ${progressRemaining} 节点`
                : "等待下一时间段"}
          </span>
        </div>

        <div className="kpi-cell">
          <span className="kpi-label mono">04 // 今日结果</span>
          <strong className="kpi-value mono">
            {hasSnapshot ? (
              <>
                {successes} / {timeouts}
                <small className="kpi-inline-unit">超时</small>
              </>
            ) : "— / —"}
          </strong>
          <span className="kpi-sub mono">
            {hasSnapshot
              ? `成功率 ${successRateText} · 重启 ${reboots} 次`
              : "成功率 — · 重启 — 次"}
          </span>
        </div>
      </section>

      {showProxySummary && proxySummary && (
        <section className="proxy-summary-strip" aria-label="代理网络健康摘要">
          <div className="proxy-summary-lead">
            <span className={`sq ${proxySummarySquareTone}`} aria-hidden="true" />
            <span className="proxy-summary-title mono">代理网络</span>
          </div>
          <div className="proxy-summary-metrics mono tabular-nums">
            <span className="proxy-summary-item">
              核心 <strong>{proxySummary.running_cores}/{proxySummary.enabled_cores}</strong> 运行
            </span>
            {proxySummary.offline_or_error_cores > 0 && (
              <span className="proxy-summary-item is-alert">
                异常/离线 <strong>{proxySummary.offline_or_error_cores}</strong>
              </span>
            )}
            <span className="proxy-summary-item">
              出口 <strong>{proxySummary.egress_healthy}/{monitoredEgressTotal}</strong> 健康
            </span>
            {proxySummary.egress_unhealthy > 0 && (
              <span className="proxy-summary-item is-alert">
                异常出口 <strong>{proxySummary.egress_unhealthy}</strong>
              </span>
            )}
            {proxySummary.egress_disabled > 0 && (
              <span className="proxy-summary-item is-warn">
                禁用出口 <strong>{proxySummary.egress_disabled}</strong>
              </span>
            )}
            <span className="proxy-summary-item">
              活跃连接 <strong>{proxySummary.active_connections}</strong>
            </span>
            {proxySummary.ddns_error_cores > 0 && (
              <span className="proxy-summary-item is-alert">
                DDNS 失败 <strong>{proxySummary.ddns_error_cores}</strong>
              </span>
            )}
            {proxySummary.restart_required_cores > 0 && (
              <span className="proxy-summary-item is-warn">
                待重启 <strong>{proxySummary.restart_required_cores}</strong>
              </span>
            )}
          </div>
          {onOpenProxy && (
            <button className="inline-link-button proxy-summary-link" type="button" onClick={onOpenProxy}>
              查看代理 →
            </button>
          )}
        </section>
      )}

      <section className="dashboard-split">
        <div className="dashboard-primary-col">
          <CurrentWindowPanel
            dashboard={dashboard}
            schedulerPreview={schedulerPreview}
          />
          <RuntimeMetricsPanel
            metrics={runtimeMetrics}
            range={runtimeMetricsRange}
            onRangeChange={onRuntimeMetricsRangeChange}
          />
        </div>

        <aside className="dashboard-secondary-col">
          <DashboardInsightsSidebar
            ranking={dashboard?.anomaly_ranking ?? []}
            burstAlerts={dashboard?.burst_alerts ?? []}
            recentMassDrops={dashboard?.recent_mass_drops ?? null}
            nodes={nodes}
            privacyMode={privacyMode}
            unavailable={!hasSnapshot}
            error={error}
            onRetry={onRetry}
            onOpenNode={onOpenNode}
            onOpenOpsResource={onOpenOpsResource}
            onAcknowledgeAlerts={onAcknowledgeAlerts}
            acknowledgingAlerts={acknowledgingAlerts}
          />
          <StuckPreviewPanel
            stuckPreviews={stuckPreviews}
            loading={stuckPreviewsLoading}
            error={stuckPreviewsError}
          />
          <section className="system-pulse-section" aria-label="系统脉搏">
            <PreviewHealthPanel health={previewHealth} />
            <div className="section-divider" />
            <OperationalEventsPanel events={operationalEvents} privacyMode={privacyMode} />
          </section>
        </aside>
      </section>
    </div>
  );
}
