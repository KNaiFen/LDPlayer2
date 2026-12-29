import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCheck,
  ChevronDown,
  ChevronRight,
  Download,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Search,
  X,
} from "lucide-react";
import { ModalShell } from "../shared/ui";
import { exportOpsDiagnostics, fetchOpsLogs, restartOpsSubsystem } from "./api";
import { HostResourceMonitorSection } from "./HostResourceMonitorSection";
import {
  evaluateCoreProcessRestart,
  formatMibToGib,
  formatOpsCompactTimestamp,
  formatOpsExportError,
  formatOpsLogError,
  formatOpsRestartError,
  formatOpsTimestamp,
  isSubsystemInWhitelist,
  isSubsystemRestartable,
  OPS_DEFAULT_LOG_LIMIT,
  OPS_MAX_QUERY_LENGTH,
  OPS_MAX_REASON_LENGTH,
  resolveBreakawayProbeLabel,
  resolveBreakawayStatusMeta,
  resolveHostMemoryStatus,
  resolveOverallStatusLabel,
  resolveSubsystemDisplayName,
  resolveSubsystemStateMeta,
} from "./logic";
import type {
  AggregatedLogItem,
  CoreHealthSnapshot,
  CoreHostMemorySnapshot,
  DiagnosticLevel,
  DiagnosticLogItem,
  DiagnosticOrigin,
  OpsHealthResponse,
  RequestedHostResourceCore,
  SubsystemHealth,
} from "./types";

type RestartTarget = {
  scope: string;
  scopeLabel: string;
  component: string;
  displayName: string;
};

type LogFilterDraft = {
  origin: DiagnosticOrigin | "";
  core_id: string;
  level: DiagnosticLevel | "";
  subsystem: string;
  node_id: string;
  job_id: string;
  q: string;
  aggregate: boolean;
};

const EMPTY_FILTERS: LogFilterDraft = {
  origin: "",
  core_id: "",
  level: "",
  subsystem: "",
  node_id: "",
  job_id: "",
  q: "",
  aggregate: false,
};

const EXPORT_HOUR_OPTIONS = [24, 72, 168] as const;

export function HealthLogsTab({
  health,
  requestedResourceCore = null,
  onConsumeRequestedResourceCore,
  healthLoading,
  healthRefreshing,
  healthError,
  healthUpdatedAt,
  readCursorId,
  onRefreshHealth,
  onMarkAllRead,
}: {
  health: OpsHealthResponse | null;
  requestedResourceCore?: RequestedHostResourceCore | null;
  onConsumeRequestedResourceCore?: (nonce?: number) => void;
  healthLoading: boolean;
  healthRefreshing: boolean;
  healthError: string;
  healthUpdatedAt: Date | null;
  readCursorId: number | null;
  onRefreshHealth: () => Promise<void>;
  onMarkAllRead: (latestId?: number | null) => boolean;
}) {
  const [restartTarget, setRestartTarget] = useState<RestartTarget | null>(null);
  const [restartReason, setRestartReason] = useState("");
  const [restartBusy, setRestartBusy] = useState(false);
  const [restartError, setRestartError] = useState("");
  const [opsNotice, setOpsNotice] = useState<{ tone: "success" | "info"; text: string } | null>(null);
  const followUpTimerRef = useRef<number | null>(null);

  const [draftFilters, setDraftFilters] = useState<LogFilterDraft>(EMPTY_FILTERS);
  const [appliedFilters, setAppliedFilters] = useState<LogFilterDraft>(EMPTY_FILTERS);
  const [items, setItems] = useState<DiagnosticLogItem[]>([]);
  const [aggregated, setAggregated] = useState<AggregatedLogItem[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [droppedCoreEvents, setDroppedCoreEvents] = useState(0);
  const [logsLoading, setLogsLoading] = useState(true);
  const [logsLoadingMore, setLogsLoadingMore] = useState(false);
  const [logsError, setLogsError] = useState("");
  const [expandedKey, setExpandedKey] = useState<string | null>(null);

  const [exportHours, setExportHours] = useState<number>(24);
  const [exportBusy, setExportBusy] = useState(false);
  const [exportError, setExportError] = useState("");

  const logsControllerRef = useRef<AbortController | null>(null);
  const logsRequestIdRef = useRef(0);
  const lastFailedLogsRequestRef = useRef<{ filters: LogFilterDraft; cursor: string | null; append: boolean } | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      logsControllerRef.current?.abort();
      if (followUpTimerRef.current !== null) {
        window.clearTimeout(followUpTimerRef.current);
      }
    };
  }, []);

  const loadLogs = useCallback(async (
    filters: LogFilterDraft,
    options: { cursor?: string | null; append?: boolean } = {},
  ) => {
    logsControllerRef.current?.abort();
    const controller = new AbortController();
    logsControllerRef.current = controller;
    const requestId = ++logsRequestIdRef.current;

    if (options.append) {
      setLogsLoadingMore(true);
    } else {
      setLogsLoading(true);
      setLogsError("");
    }

    try {
      const response = await fetchOpsLogs(
        {
          origin: filters.origin,
          core_id: filters.core_id,
          level: filters.level,
          subsystem: filters.subsystem,
          node_id: filters.node_id,
          job_id: filters.job_id,
          q: filters.q,
          aggregate: filters.aggregate,
          limit: OPS_DEFAULT_LOG_LIMIT,
          cursor: options.cursor ?? null,
        },
        controller.signal,
      );
      if (!mountedRef.current || controller.signal.aborted || requestId !== logsRequestIdRef.current) {
        return;
      }
      setDroppedCoreEvents(response.total_dropped_core_events ?? 0);
      setNextCursor(response.next_cursor ?? null);
      if (filters.aggregate) {
        setAggregated(response.aggregated ?? []);
        setItems([]);
      } else if (options.append) {
        setItems((current) => [...current, ...response.items]);
      } else {
        setItems(response.items);
        setAggregated([]);
      }
      setLogsError("");
      lastFailedLogsRequestRef.current = null;
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted || requestId !== logsRequestIdRef.current) {
        return;
      }
      lastFailedLogsRequestRef.current = {
        filters,
        cursor: options.cursor ?? null,
        append: Boolean(options.append),
      };
      setLogsError(formatOpsLogError(err));
    } finally {
      if (mountedRef.current && requestId === logsRequestIdRef.current) {
        setLogsLoading(false);
        setLogsLoadingMore(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadLogs(appliedFilters);
  }, [appliedFilters, loadLogs]);

  const coreEntries = useMemo(
    () => Object.entries(health?.cores ?? {}).sort(([a], [b]) => a.localeCompare(b)),
    [health?.cores],
  );
  const coreIds = useMemo(() => coreEntries.map(([id]) => id), [coreEntries]);
  const onlineCoreCount = useMemo(
    () => coreEntries.filter(([, core]) => core.online).length,
    [coreEntries],
  );

  const knownSubsystems = useMemo(() => {
    const names = new Set<string>();
    for (const item of health?.backend ?? []) names.add(item.name);
    for (const [, core] of coreEntries) {
      for (const item of core.subsystems) names.add(item.name);
    }
    return [...names].sort();
  }, [coreEntries, health?.backend]);

  const hasActiveFilters = useMemo(() => (
    Boolean(
      draftFilters.origin
      || draftFilters.core_id
      || draftFilters.level
      || draftFilters.subsystem
      || draftFilters.node_id
      || draftFilters.job_id
      || draftFilters.q
      || draftFilters.aggregate,
    )
  ), [draftFilters]);

  function openRestartModal(scope: string, scopeLabel: string, component: string) {
    setRestartTarget({
      scope,
      scopeLabel,
      component,
      displayName: component === "process" ? "Core 代理进程" : resolveSubsystemDisplayName(component),
    });
    setRestartReason("");
    setRestartError("");
  }

  function closeRestartModal() {
    if (restartBusy) return;
    setRestartTarget(null);
    setRestartReason("");
    setRestartError("");
  }

  async function submitRestart(event: React.FormEvent) {
    event.preventDefault();
    if (!restartTarget || restartBusy) return;
    setRestartBusy(true);
    setRestartError("");
    try {
      await restartOpsSubsystem(restartTarget.scope, restartTarget.component, {
        confirm: true,
        reason: restartReason,
      });
      const label = `${restartTarget.scopeLabel} / ${restartTarget.displayName}`;
      setRestartTarget(null);
      setRestartReason("");
      setOpsNotice({ tone: "success", text: `已受理 ${label} 重建请求，正在等待健康状态刷新。` });
      void onRefreshHealth();
      if (followUpTimerRef.current !== null) {
        window.clearTimeout(followUpTimerRef.current);
      }
      followUpTimerRef.current = window.setTimeout(() => {
        if (mountedRef.current) void onRefreshHealth();
      }, 1500);
    } catch (err) {
      setRestartError(formatOpsRestartError(err));
    } finally {
      if (mountedRef.current) setRestartBusy(false);
    }
  }

  function applyFilters(event?: React.FormEvent) {
    event?.preventDefault();
    setExpandedKey(null);
    setAppliedFilters({ ...draftFilters });
  }

  function resetFilters() {
    setExpandedKey(null);
    setDraftFilters(EMPTY_FILTERS);
    setAppliedFilters(EMPTY_FILTERS);
  }

  function toggleAggregate() {
    setExpandedKey(null);
    setDraftFilters((current) => {
      const next = { ...current, aggregate: !current.aggregate };
      setAppliedFilters(next);
      return next;
    });
  }

  function handleMarkAllRead() {
    if (!health) return;
    if (onMarkAllRead(health.unread_baseline_latest_id)) {
      const faultSuffix = health.faulted_subsystems > 0 || health.recovery_required_jobs > 0 || health.status !== "healthy"
        ? "，未读错误已清零（当前仍保留故障告警状态）"
        : "";
      setOpsNotice({
        tone: "info",
        text: `已更新本地已读游标至 #${health.unread_baseline_latest_id}${faultSuffix}。`,
      });
    }
  }

  async function handleExportDiagnostics() {
    if (exportBusy) return;
    setExportBusy(true);
    setExportError("");
    try {
      const { filename } = await exportOpsDiagnostics({
        hours: exportHours,
        include_logs: true,
        ...(appliedFilters.core_id.trim() ? { core_ids: [appliedFilters.core_id.trim()] } : {}),
      });
      setOpsNotice({ tone: "success", text: `诊断包已生成并开始下载：${filename}` });
    } catch (err) {
      setExportError(formatOpsExportError(err));
    } finally {
      if (mountedRef.current) setExportBusy(false);
    }
  }

  const overallTone = !health
    ? (healthError ? "yellow" : "gray")
    : health.status === "failed"
      ? "red"
      : health.status === "degraded"
        ? "orange"
        : "green";

  const unreadCount = Math.max(0, health?.error_count_since ?? 0);

  return (
    <div className="ops-health-logs">
      {opsNotice && (
        <div className={`ops-notice is-${opsNotice.tone}`} role="status">
          <span>{opsNotice.text}</span>
          <button
            className="ops-notice-dismiss"
            type="button"
            title="关闭提示"
            aria-label="关闭提示"
            onClick={() => setOpsNotice(null)}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Host System CPU & Memory Trend Chart */}
      <HostResourceMonitorSection
        health={health}
        requestedCore={requestedResourceCore}
        onConsumeRequestedCore={onConsumeRequestedResourceCore}
      />

      {/* Section 1: Subsystem Health */}
      <section className="ops-section" aria-labelledby="ops-health-heading">
        <div className="ops-summary-strip">
          <div className="ops-summary-lead">
            <h2 id="ops-health-heading" className="ops-section-title">子系统健康监控</h2>
            <span className={`ops-overall-status is-${health?.status ?? "unknown"}`}>
              <span className={`sq ${overallTone}`} aria-hidden="true" />
              <span>{health ? `系统${resolveOverallStatusLabel(health.status)}` : healthError ? "状态未知" : "检查中"}</span>
            </span>
            {health && (
              <div className="ops-summary-metrics tabular-nums">
                <span>
                  故障子系统 <strong className={health.faulted_subsystems > 0 ? "is-alert" : ""}>{health.faulted_subsystems}</strong>
                </span>
                <span>
                  待恢复任务 <strong className={health.recovery_required_jobs > 0 ? "is-alert" : ""}>{health.recovery_required_jobs}</strong>
                </span>
                <span>
                  Core 在线 <strong>{onlineCoreCount}/{coreEntries.length}</strong>
                </span>
                <span>
                  未读报错 <strong className={unreadCount > 0 ? "is-alert" : ""}>{unreadCount}</strong>
                </span>
              </div>
            )}
          </div>
          <div className="ops-summary-actions">
            {healthUpdatedAt && (
              <span className="ops-updated-at mono">
                更新于 {healthUpdatedAt.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}
              </span>
            )}
            <button
              className={`secondary-button ops-compact-btn ${healthRefreshing ? "is-refreshing" : ""}`.trim()}
              type="button"
              onClick={() => void onRefreshHealth()}
              disabled={healthRefreshing}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>刷新健康</span>
            </button>
          </div>
        </div>

        {healthError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>健康状态同步失败：{healthError}</span>
          </div>
        )}

        {healthLoading && !health ? (
          <div className="ops-skeleton-rows" aria-label="正在加载健康状态">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : health ? (
          <div className="ops-health-groups">
            <HealthGroupTable
              scope="backend"
              title="Backend"
              online
              subsystems={health.backend}
              onRequestRestart={(component) => openRestartModal("backend", "Backend", component)}
            />

            {coreEntries.length === 0 ? (
              <div className="ops-group">
                <div className="ops-group-header">
                  <div className="ops-group-title">
                    <span className="ops-group-name mono">Cores</span>
                    <span className="ops-group-meta">暂无已配置的 Core 节点</span>
                  </div>
                </div>
              </div>
            ) : (
              coreEntries.map(([coreId, core]) => (
                <HealthGroupTable
                  key={coreId}
                  scope={coreId}
                  title={`Core: ${coreId}`}
                  online={core.online}
                  breakaway={core.job_breakaway_verified}
                  hostMemory={core.host_memory ?? null}
                  subsystems={core.subsystems}
                  coreProcessRestart={evaluateCoreProcessRestart(health, core)}
                  onRequestProcessRestart={() => openRestartModal(coreId, `Core (${coreId})`, "process")}
                  onRequestRestart={(component) => openRestartModal(coreId, `Core (${coreId})`, component)}
                />
              ))
            )}
          </div>
        ) : null}
      </section>

      {/* Section 2: Structured Error Logs */}
      <section className="ops-section ops-logs-section" aria-labelledby="ops-logs-heading">
        <div className="ops-logs-header">
          <div className="ops-logs-title-group">
            <h2 id="ops-logs-heading" className="ops-section-title">结构化报错日志</h2>
            {readCursorId !== null && (
              <span className="ops-cursor-hint mono">已读游标 #{readCursorId}</span>
            )}
          </div>
          <div className="ops-logs-actions">
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              onClick={handleMarkAllRead}
              disabled={!health}
            >
              <CheckCheck size={14} aria-hidden="true" />
              <span>全部标为已读</span>
            </button>
            <div className="ops-export-group">
              <select
                className="ops-select ops-export-select"
                aria-label="诊断包时间范围"
                value={exportHours}
                onChange={(event) => setExportHours(Number(event.target.value))}
                disabled={exportBusy}
              >
                {EXPORT_HOUR_OPTIONS.map((hours) => (
                  <option key={hours} value={hours}>近 {hours} 小时</option>
                ))}
              </select>
              <button
                className="primary-button ops-compact-btn"
                type="button"
                onClick={() => void handleExportDiagnostics()}
                disabled={exportBusy}
              >
                <Download size={14} aria-hidden="true" />
                <span>{exportBusy ? "导出中..." : "导出诊断包"}</span>
              </button>
            </div>
          </div>
        </div>

        {droppedCoreEvents > 0 && (
          <div className="ops-inline-warning" role="status">
            <AlertTriangle size={15} aria-hidden="true" />
            <span className="tabular-nums">Core 内存缓冲累计已丢弃 {droppedCoreEvents} 条低优先级日志。</span>
          </div>
        )}

        {exportError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{exportError}</span>
          </div>
        )}

        <form className="ops-filter-bar" onSubmit={applyFilters}>
          <label className="ops-filter-field">
            <span>来源</span>
            <select
              className="ops-select"
              value={draftFilters.origin}
              onChange={(event) => setDraftFilters((current) => ({ ...current, origin: event.target.value as DiagnosticOrigin | "" }))}
            >
              <option value="">全部</option>
              <option value="backend">Backend</option>
              <option value="core">Core</option>
            </select>
          </label>
          <label className="ops-filter-field">
            <span>Core</span>
            <select
              className="ops-select"
              value={draftFilters.core_id}
              onChange={(event) => setDraftFilters((current) => ({ ...current, core_id: event.target.value }))}
            >
              <option value="">全部</option>
              {coreIds.map((coreId) => (
                <option key={coreId} value={coreId}>{coreId}</option>
              ))}
            </select>
          </label>
          <label className="ops-filter-field">
            <span>级别</span>
            <select
              className="ops-select"
              value={draftFilters.level}
              onChange={(event) => setDraftFilters((current) => ({ ...current, level: event.target.value as DiagnosticLevel | "" }))}
            >
              <option value="">全部</option>
              <option value="WARNING">WARNING</option>
              <option value="ERROR">ERROR</option>
              <option value="CRITICAL">CRITICAL</option>
            </select>
          </label>
          <label className="ops-filter-field">
            <span>子系统</span>
            <input
              className="ops-input"
              type="text"
              list="ops-subsystem-options"
              placeholder="全部子系统"
              value={draftFilters.subsystem}
              onChange={(event) => setDraftFilters((current) => ({ ...current, subsystem: event.target.value }))}
            />
            <datalist id="ops-subsystem-options">
              {knownSubsystems.map((name) => (
                <option key={name} value={name} />
              ))}
            </datalist>
          </label>
          <label className="ops-filter-field ops-filter-narrow">
            <span>节点 ID</span>
            <input
              className="ops-input tabular-nums"
              type="text"
              inputMode="numeric"
              placeholder="全部"
              value={draftFilters.node_id}
              onChange={(event) => setDraftFilters((current) => ({ ...current, node_id: event.target.value.replace(/[^\d]/g, "") }))}
            />
          </label>
          <label className="ops-filter-field">
            <span>任务 ID</span>
            <input
              className="ops-input mono"
              type="text"
              placeholder="全部"
              value={draftFilters.job_id}
              onChange={(event) => setDraftFilters((current) => ({ ...current, job_id: event.target.value }))}
            />
          </label>
          <label className="ops-filter-field ops-filter-keyword">
            <span>关键词</span>
            <span className="ops-search-input-wrap">
              <Search size={14} aria-hidden="true" />
              <input
                className="ops-input"
                type="text"
                maxLength={OPS_MAX_QUERY_LENGTH}
                placeholder="搜索消息或堆栈"
                value={draftFilters.q}
                onChange={(event) => setDraftFilters((current) => ({ ...current, q: event.target.value }))}
              />
            </span>
          </label>
          <div className="ops-filter-controls">
            <button
              className={`ops-toggle-btn ${draftFilters.aggregate ? "active" : ""}`.trim()}
              type="button"
              aria-pressed={draftFilters.aggregate}
              onClick={toggleAggregate}
            >
              高频聚合
            </button>
            <button className="dark-button ops-compact-btn" type="submit" disabled={logsLoading}>
              查询
            </button>
            <button
              className="ghost-button ops-compact-btn"
              type="button"
              onClick={resetFilters}
              disabled={!hasActiveFilters && !logsError}
            >
              <RotateCcw size={13} aria-hidden="true" />
              <span>重置</span>
            </button>
          </div>
        </form>

        {logsError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{logsError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => {
                const failed = lastFailedLogsRequestRef.current;
                if (failed) {
                  void loadLogs(failed.filters, { cursor: failed.cursor, append: failed.append });
                } else {
                  void loadLogs(appliedFilters);
                }
              }}
            >
              {lastFailedLogsRequestRef.current?.append ? "重试加载更多" : "重试"}
            </button>
          </div>
        )}

        {logsLoading ? (
          <div className="ops-skeleton-rows" aria-label="正在加载报错日志">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : appliedFilters.aggregate ? (
          aggregated.length === 0 ? (
            <OpsEmptyLogs
              filtered={hasActiveFilters}
              onReset={resetFilters}
            />
          ) : (
            <div className="ops-log-list" role="region" aria-label="聚合报错日志列表">
              <div className="ops-log-row-head is-aggregate" aria-hidden="true">
                <span>次数</span>
                <span>级别</span>
                <span>子系统</span>
                <span>代表消息</span>
                <span>时间范围</span>
              </div>
              {aggregated.map((group) => {
                const key = `agg:${group.dedup_key}`;
                const expanded = expandedKey === key;
                return (
                  <div className="ops-log-entry" key={key}>
                    <button
                      className={`ops-log-row is-aggregate ${expanded ? "is-expanded" : ""}`.trim()}
                      type="button"
                      aria-expanded={expanded}
                      onClick={() => setExpandedKey(expanded ? null : key)}
                    >
                      <span className="ops-log-cell ops-log-count mono">
                        {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                        <strong className={group.count >= 5 ? "is-alert" : ""}>×{group.count}</strong>
                      </span>
                      <span className="ops-log-cell">
                        <LevelBadge level={group.sample.level} />
                      </span>
                      <span className="ops-log-cell ops-log-subsystem mono" title={group.sample.subsystem}>
                        {group.sample.subsystem}
                      </span>
                      <span className="ops-log-cell ops-log-message" title={group.sample.message}>
                        {group.sample.message}
                      </span>
                      <span className="ops-log-cell ops-log-time-range mono">
                        {formatOpsCompactTimestamp(group.first_utc)} → {formatOpsCompactTimestamp(group.last_utc)}
                      </span>
                    </button>
                    {expanded && <LogExpandedDetail item={group.sample} aggregated={group} />}
                  </div>
                );
              })}
            </div>
          )
        ) : items.length === 0 ? (
          <OpsEmptyLogs
            filtered={hasActiveFilters}
            onReset={resetFilters}
          />
        ) : (
          <div className="ops-log-list" role="region" aria-label="报错日志列表">
            <div className="ops-log-row-head" aria-hidden="true">
              <span>时间</span>
              <span>级别</span>
              <span>来源</span>
              <span>子系统</span>
              <span>节点 / 任务</span>
              <span>摘要消息</span>
            </div>
            {items.map((item) => {
              const key = `log:${item.id}`;
              const expanded = expandedKey === key;
              const targetParts: string[] = [];
              if (item.node_id !== null) targetParts.push(`#${item.node_id}`);
              if (item.job_id) targetParts.push(item.job_id);
              const targetLabel = targetParts.length > 0 ? targetParts.join(" · ") : "—";
              const originLabel = item.origin === "core" ? `core:${item.core_id || "?"}` : "backend";

              return (
                <div className="ops-log-entry" key={key}>
                  <button
                    className={`ops-log-row ${expanded ? "is-expanded" : ""}`.trim()}
                    type="button"
                    aria-expanded={expanded}
                    onClick={() => setExpandedKey(expanded ? null : key)}
                  >
                    <span className="ops-log-cell ops-log-time mono">
                      {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                      <span>{formatOpsCompactTimestamp(item.timestamp_utc)}</span>
                    </span>
                    <span className="ops-log-cell">
                      <LevelBadge level={item.level} />
                    </span>
                    <span className="ops-log-cell ops-log-origin mono" title={originLabel}>
                      {originLabel}
                    </span>
                    <span className="ops-log-cell ops-log-subsystem mono" title={item.subsystem}>
                      {item.subsystem}
                    </span>
                    <span className="ops-log-cell ops-log-target mono" title={targetLabel}>
                      {targetLabel}
                    </span>
                    <span className="ops-log-cell ops-log-message" title={item.message}>
                      {item.message}
                    </span>
                  </button>
                  {expanded && <LogExpandedDetail item={item} />}
                </div>
              );
            })}
          </div>
        )}

        {!logsLoading && (appliedFilters.aggregate ? aggregated.length > 0 : items.length > 0) && (
          <div className="ops-logs-footer">
            <span className="ops-logs-count tabular-nums">
              {appliedFilters.aggregate
                ? `已聚合 ${aggregated.length} 类报错`
                : `已显示 ${items.length} 条`}
            </span>
            {!appliedFilters.aggregate && nextCursor !== null && (
              <button
                className="secondary-button ops-compact-btn"
                type="button"
                disabled={logsLoadingMore}
                onClick={() => void loadLogs(appliedFilters, { cursor: nextCursor, append: true })}
              >
                {logsLoadingMore ? "加载中..." : "加载更多"}
              </button>
            )}
          </div>
        )}
      </section>

      {restartTarget && (
        <ModalShell className="small" onClose={closeRestartModal}>
          <form onSubmit={(event) => void submitRestart(event)}>
            <div className="modal-header">
              <div>
                <h2>{restartTarget.component === "process" ? "确认受控重启 Core 进程" : "确认重建子系统"}</h2>
                <p className="mono">{restartTarget.scopeLabel} / {restartTarget.component}</p>
              </div>
            </div>
            <div className="ops-restart-impact">
              {restartTarget.component === "process" ? (
                <p>
                  仅重启 <strong>{restartTarget.scopeLabel}</strong> 的代理进程，已通过 Breakaway 校验且脱离监督 Job 的在跑挂机实例不会被误杀中断。重启期间控制连接将短暂重连。
                </p>
              ) : (
                <p>
                  将取消 <strong>{restartTarget.displayName}</strong> 当前运行实例并等待其退出，随后拉起新代次实例。期间该子系统会出现短暂中断。
                </p>
              )}
            </div>
            <label className="field-line compact-field ops-reason-field">
              <span className="ops-reason-label">
                <span>操作原因（可选）</span>
                <span className="mono">{restartReason.length}/{OPS_MAX_REASON_LENGTH}</span>
              </span>
              <textarea
                rows={3}
                maxLength={OPS_MAX_REASON_LENGTH}
                placeholder="例如：长时间无进度，手动重建恢复"
                value={restartReason}
                disabled={restartBusy}
                onChange={(event) => setRestartReason(event.target.value)}
              />
            </label>
            {restartError && (
              <div className="ops-inline-error ops-modal-error" role="alert">
                <AlertTriangle size={15} aria-hidden="true" />
                <span>{restartError}</span>
              </div>
            )}
            <div className="button-row confirm-actions">
              <button
                className="secondary-button"
                type="button"
                data-modal-focus
                onClick={closeRestartModal}
                disabled={restartBusy}
              >
                取消
              </button>
              <button
                className="primary-button"
                type="submit"
                disabled={restartBusy}
              >
                <RotateCw size={14} aria-hidden="true" />
                <span>
                  {restartBusy
                    ? "提交中..."
                    : restartTarget.component === "process"
                      ? "确认重启进程"
                      : "确认重建"}
                </span>
              </button>
            </div>
          </form>
        </ModalShell>
      )}
    </div>
  );
}

function HealthGroupTable({
  scope,
  title,
  online,
  breakaway,
  hostMemory,
  subsystems,
  coreProcessRestart,
  onRequestProcessRestart,
  onRequestRestart,
}: {
  scope: string;
  title: string;
  online: boolean;
  breakaway?: CoreHealthSnapshot["job_breakaway_verified"];
  hostMemory?: CoreHostMemorySnapshot | null;
  subsystems: SubsystemHealth[];
  coreProcessRestart?: { visible: boolean; allowed: boolean; reason: string };
  onRequestProcessRestart?: () => void;
  onRequestRestart: (component: string) => void;
}) {
  const breakawayMeta = breakaway ? resolveBreakawayStatusMeta(breakaway) : null;
  const hostMemStatus = scope !== "backend" && hostMemory ? resolveHostMemoryStatus(hostMemory) : null;

  return (
    <div className="ops-group">
      <div className="ops-group-header">
        <div className="ops-group-title">
          <span className="ops-group-name mono">{title}</span>
          {scope !== "backend" && (
            <span className={`ops-online-chip ${online ? "is-online" : "is-offline"}`}>
              <span className={`sq ${online ? "green" : "red"}`} aria-hidden="true" />
              <span>{online ? "在线" : "离线"}</span>
            </span>
          )}
          {breakaway && breakawayMeta && (
            <span
              className={`ops-breakaway-chip ${breakawayMeta.className}`}
              title={breakawayMeta.detailText}
            >
              <span className={`sq ${breakawayMeta.squareTone}`} aria-hidden="true" />
              <span>{breakawayMeta.label}</span>
            </span>
          )}
        </div>
        <div className="ops-group-actions">
          {breakaway && (
            <span className="ops-breakaway-detail mono">
              VM 启动: {resolveBreakawayProbeLabel(breakaway.core_vm_launch)} · SVC: {resolveBreakawayProbeLabel(breakaway.start_runtime_svc)}
            </span>
          )}
          {coreProcessRestart?.visible && onRequestProcessRestart && (
            <div className="ops-process-restart-control">
              {!coreProcessRestart.allowed && coreProcessRestart.reason && (
                <span className="ops-process-restart-reason">{coreProcessRestart.reason}</span>
              )}
              <button
                className="secondary-button ops-row-btn"
                type="button"
                disabled={!coreProcessRestart.allowed}
                title={coreProcessRestart.allowed ? "仅受控重启 Core 代理进程，不误杀脱离 Job 的挂机实例" : coreProcessRestart.reason}
                onClick={onRequestProcessRestart}
              >
                <RotateCw size={12} aria-hidden="true" />
                <span>受控重启 Core 进程</span>
              </button>
            </div>
          )}
        </div>
      </div>

      {hostMemory && hostMemStatus && (
        <div className="ops-host-memory-strip tabular-nums" aria-label={`${title} 所在宿主物理内存水位`}>
          <div className="ops-host-memory-main">
            <span className="ops-host-memory-label">所在宿主物理内存</span>
            <div
              className="ops-host-memory-bar"
              role="progressbar"
              aria-label={`${title} 所在宿主物理内存占用率`}
              aria-valuenow={hostMemStatus.usedPct}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              <div
                className={`ops-host-memory-fill is-${hostMemStatus.tone}`}
                style={{ width: `${hostMemStatus.usedPct}%` }}
              />
            </div>
            <span className="ops-host-memory-value">
              可用 {formatMibToGib(hostMemory.phys_avail_mib)} / 总计 {formatMibToGib(hostMemory.phys_total_mib)} GiB
            </span>
          </div>
          <span className="ops-host-memory-capacity">
            估算安全并发上限 <strong>{hostMemory.estimated_safe_max_vms}</strong> 台（当前在跑 {hostMemory.core_running_vms} + 余量 {hostMemory.headroom_additional_vms}，按 ~{formatMibToGib(hostMemory.per_vm_budget_mib)} GiB/台估算）
          </span>
        </div>
      )}

      {subsystems.length === 0 ? (
        <div className="ops-group-empty">
          {online ? "暂无子系统心跳快照" : "Core 当前离线，未上报子系统快照"}
        </div>
      ) : (
        <div className="ops-sub-table" role="table" aria-label={`${title} 子系统列表`}>
          <div className="ops-sub-head" role="row">
            <span role="columnheader">子系统</span>
            <span role="columnheader">状态</span>
            <span role="columnheader">代次</span>
            <span role="columnheader">上次进度</span>
            <span role="columnheader">重启</span>
            <span role="columnheader">队列</span>
            <span role="columnheader">最近错误 / 详情</span>
            <span role="columnheader">操作</span>
          </div>
          {subsystems.map((item) => {
            const stateMeta = resolveSubsystemStateMeta(item.state);
            const inWhitelist = isSubsystemInWhitelist(scope, item.name);
            const canRestart = isSubsystemRestartable(scope, item.name, online);
            const summaryText = item.last_error || item.detail || "—";

            return (
              <div className="ops-sub-row" key={`${scope}:${item.name}`} role="row">
                <span className="ops-sub-cell ops-sub-name" role="cell">
                  <strong>{resolveSubsystemDisplayName(item.name)}</strong>
                  <span className="mono">{item.name}</span>
                </span>
                <span className="ops-sub-cell" role="cell" data-label="状态">
                  <span className={`ops-state-chip ${stateMeta.className}`}>
                    <span className={`sq ${stateMeta.squareTone}`} aria-hidden="true" />
                    <span>{stateMeta.label}</span>
                  </span>
                </span>
                <span className="ops-sub-cell mono" role="cell" data-label="代次">
                  #{item.generation}
                </span>
                <span className="ops-sub-cell mono" role="cell" data-label="上次进度" title={formatOpsTimestamp(item.last_progress_utc)}>
                  {formatOpsCompactTimestamp(item.last_progress_utc)}
                </span>
                <span className={`ops-sub-cell mono ${item.restart_count > 0 ? "is-warn-num" : ""}`.trim()} role="cell" data-label="重启">
                  {item.restart_count}
                </span>
                <span className="ops-sub-cell mono" role="cell" data-label="队列">
                  {item.queue_depth}
                </span>
                <span
                  className={`ops-sub-cell ops-sub-error ${item.last_error ? "has-error" : ""}`.trim()}
                  role="cell"
                  data-label={item.last_error ? "错误" : "详情"}
                  title={summaryText}
                >
                  {summaryText}
                </span>
                <span className="ops-sub-cell ops-sub-action" role="cell">
                  {inWhitelist ? (
                    <button
                      className="secondary-button ops-row-btn"
                      type="button"
                      disabled={!canRestart}
                      title={!canRestart ? "Core 离线，无法重建" : `重建 ${resolveSubsystemDisplayName(item.name)}`}
                      onClick={() => onRequestRestart(item.name)}
                    >
                      重建
                    </button>
                  ) : (
                    <span className="ops-readonly-mark">只读</span>
                  )}
                </span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function LevelBadge({ level }: { level: DiagnosticLevel }) {
  const tone = level === "CRITICAL" ? "is-critical" : level === "ERROR" ? "is-error" : "is-warning";
  return <span className={`ops-level-badge mono ${tone}`}>{level}</span>;
}

function LogExpandedDetail({
  item,
  aggregated,
}: {
  item: DiagnosticLogItem;
  aggregated?: AggregatedLogItem;
}) {
  return (
    <div className="ops-log-detail">
      <div className="ops-log-meta-grid">
        <div>
          <span>时间（UTC）</span>
          <strong className="mono">{formatOpsTimestamp(item.timestamp_utc)}</strong>
        </div>
        <div>
          <span>Event ID</span>
          <strong className="mono">{item.event_id}</strong>
        </div>
        <div>
          <span>Request ID</span>
          <strong className="mono">{item.request_id || "—"}</strong>
        </div>
        <div>
          <span>错误码</span>
          <strong className="mono">{item.error_code || "—"}</strong>
        </div>
        <div>
          <span>异常类型</span>
          <strong className="mono">{item.exception_type || "—"}</strong>
        </div>
        <div>
          <span>Dedup Key</span>
          <strong className="mono">{item.dedup_key}</strong>
        </div>
        <div>
          <span>Job / Item</span>
          <strong className="mono">{item.job_id || "—"} / {item.item_id || "—"}</strong>
        </div>
        <div>
          <span>来源 / 节点</span>
          <strong className="mono">
            {item.origin}
            {item.core_id ? `:${item.core_id}` : ""}
            {item.node_id !== null ? ` / #${item.node_id}` : ""}
          </strong>
        </div>
        {aggregated && (
          <div>
            <span>聚合窗口</span>
            <strong className="mono">
              {formatOpsTimestamp(aggregated.first_utc)} → {formatOpsTimestamp(aggregated.last_utc)}（共 {aggregated.count} 次）
            </strong>
          </div>
        )}
      </div>
      <div className="ops-log-full-message">
        <span>完整消息</span>
        <p>{item.message}</p>
      </div>
      {item.traceback && (
        <div className="ops-log-trace">
          <span>脱敏堆栈</span>
          <pre className="mono">{item.traceback}</pre>
        </div>
      )}
    </div>
  );
}

function OpsEmptyLogs({ filtered, onReset }: { filtered: boolean; onReset: () => void }) {
  return (
    <div className="ops-empty-state">
      <p>{filtered ? "当前筛选条件下暂无报错日志。" : "暂无 WARNING 及以上报错记录。"}</p>
      {filtered && (
        <button className="secondary-button ops-compact-btn" type="button" onClick={onReset}>
          重置筛选
        </button>
      )}
    </div>
  );
}
