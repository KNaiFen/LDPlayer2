import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  HardDrive,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { fetchSettingsConfig, saveSettingsConfig } from "../../api";
import type { DiskCompactScheduleConfig } from "../../types";
import { defaultDiskCompactScheduleConfig, normalizeCoreOps } from "../settings/logic";
import { ConfirmModal, ModalShell } from "../shared/ui";
import { createOpsJobs, fetchCoreDisks, previewOpsJobs } from "./api";
import {
  buildDiskBackupCleanupPayload,
  buildDiskMaintenancePayload,
  formatDiskAuditStatusMeta,
  formatDiskBytes,
  formatDiskQueryError,
  formatDiskScheduleBlockedLabel,
  formatOpsCompactTimestamp,
  formatOpsQueueError,
  formatOpsTimestamp,
  formatShortJobId,
  formatSignedDiskBytes,
  isBackupEligibleForCleanup,
  isDiskTxProtocolSupported,
  isLatestRequest,
  resolveDecisionPointLabel,
  resolveDiskBackupKindLabel,
  resolveDiskBackupStatusMeta,
  resolveOpsErrorCodeLabel,
  summarizeSelectedBackups,
  validateDiskCompactSchedule,
} from "./logic";
import {
  DEFAULT_DISK_OPTIONS_VALUE,
  OpsDiskOptionsPanel,
  OpsPreviewSummary,
  type DiskOptionsValue,
} from "./OpsJobCreatorModal";
import type {
  CoreDisksResponse,
  DiskActionMode,
  DiskBackupRow,
  DiskEntryRow,
  NodeDiskRow,
  OpsHealthResponse,
  OpsPreviewResponse,
  OpsRequest,
} from "./types";

export function DiskCompactTab({
  health,
  onOpenQueue,
  onOpsChanged,
}: {
  health: OpsHealthResponse | null;
  onOpenQueue?: (jobId?: string) => void;
  onOpsChanged?: () => void;
}) {
  const [configCoreIds, setConfigCoreIds] = useState<string[]>([]);
  const coreIds = useMemo(() => {
    const set = new Set<string>([...Object.keys(health?.cores ?? {}), ...configCoreIds]);
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [configCoreIds, health?.cores]);

  const [selectedCoreId, setSelectedCoreId] = useState<string>(() => coreIds[0] ?? "");
  const [data, setData] = useState<CoreDisksResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [lastUpdatedAt, setLastUpdatedAt] = useState<Date | null>(null);

  const [selectedNodeIds, setSelectedNodeIds] = useState<number[]>([]);
  const [scheduleDraft, setScheduleDraft] = useState<DiskCompactScheduleConfig>(() => defaultDiskCompactScheduleConfig());
  const [scheduleDirty, setScheduleDirty] = useState(false);
  const [scheduleSaving, setScheduleSaving] = useState(false);
  const [scheduleError, setScheduleError] = useState("");
  const [scheduleNotice, setScheduleNotice] = useState("");

  const [notice, setNotice] = useState<{ tone: "success" | "info" | "warning"; text: string; jobId?: string } | null>(null);
  const [actionModal, setActionModal] = useState<{ action: DiskActionMode } | null>(null);
  const [cleanupModalOpen, setCleanupModalOpen] = useState(false);
  const [pendingCoreSwitch, setPendingCoreSwitch] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const reqControllerRef = useRef<AbortController | null>(null);
  const reqIdRef = useRef(0);
  const dataCoreIdRef = useRef<string | null>(null);
  const scheduleDirtyRef = useRef(false);
  const selectedCoreIdRef = useRef(selectedCoreId);

  scheduleDirtyRef.current = scheduleDirty;
  dataCoreIdRef.current = data?.core_id ?? null;
  selectedCoreIdRef.current = selectedCoreId;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      reqControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    void fetchSettingsConfig()
      .then((res) => {
        if (cancelled || !mountedRef.current) return;
        setConfigCoreIds(res.config.cores.map((core) => core.id));
      })
      .catch(() => {
        // Fallback to health cores list only.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (coreIds.length === 0) return;
    if (!selectedCoreId || !coreIds.includes(selectedCoreId)) {
      setSelectedCoreId(coreIds[0]);
    }
  }, [coreIds, selectedCoreId]);

  const loadCoreDisks = useCallback(async (coreId: string, options: { silent?: boolean; forceSyncSchedule?: boolean } = {}) => {
    if (coreId !== selectedCoreIdRef.current) {
      return;
    }
    reqControllerRef.current?.abort();
    if (!coreId) {
      dataCoreIdRef.current = null;
      setData(null);
      setLoadError("");
      setLoading(false);
      setRefreshing(false);
      return;
    }
    const controller = new AbortController();
    reqControllerRef.current = controller;
    const reqId = ++reqIdRef.current;

    if (!options.silent && mountedRef.current) {
      setRefreshing(true);
      if (dataCoreIdRef.current !== coreId) {
        setLoading(true);
      }
    }

    try {
      const response = await fetchCoreDisks(coreId, controller.signal);
      if (
        !mountedRef.current
        || coreId !== selectedCoreIdRef.current
        || !isLatestRequest(reqId, reqIdRef.current, controller.signal.aborted)
      ) {
        return;
      }
      const scanError = typeof response.scan_error === "string" ? response.scan_error.trim() : "";
      dataCoreIdRef.current = response.core_id;
      setData(response);
      setLoadError("");
      if (!scanError) {
        setLastUpdatedAt(new Date());
      }
      if (options.forceSyncSchedule || !scheduleDirtyRef.current) {
        setScheduleDraft({
          ...response.schedule,
          target_node_ids: response.schedule.target_node_ids ? [...response.schedule.target_node_ids] : null,
        });
        setScheduleDirty(false);
        setScheduleError("");
      }
      // Preserve user node selections when online scan fails and cached snapshot is returned.
      if (!scanError) {
        const validIds = new Set(response.nodes.map((node) => node.node_id));
        setSelectedNodeIds((current) => current.filter((id) => validIds.has(id)));
      }
    } catch (err) {
      if (
        !mountedRef.current
        || coreId !== selectedCoreIdRef.current
        || !isLatestRequest(reqId, reqIdRef.current, controller.signal.aborted)
      ) {
        return;
      }
      setLoadError(formatDiskQueryError(err));
    } finally {
      if (mountedRef.current && coreId === selectedCoreIdRef.current && reqId === reqIdRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    reqControllerRef.current?.abort();
    reqIdRef.current += 1;
    dataCoreIdRef.current = null;
    setData(null);
    setLoadError("");
    setLoading(Boolean(selectedCoreId));
    setRefreshing(false);
    setLastUpdatedAt(null);
    setSelectedNodeIds([]);
    setScheduleDirty(false);
    setScheduleNotice("");
    setScheduleError("");
    setActionModal(null);
    setCleanupModalOpen(false);
    void loadCoreDisks(selectedCoreId, { forceSyncSchedule: true });
  }, [loadCoreDisks, selectedCoreId]);

  const scanError = typeof data?.scan_error === "string" ? data.scan_error.trim() : "";

  const protocolVersion = data?.toolkit_disk_tx_protocol_version ?? null;
  const protocolSupported = isDiskTxProtocolSupported(protocolVersion);
  const coreOnline = data?.online ?? Boolean(health?.cores[selectedCoreId]?.online);

  const backupSummary = useMemo(
    () => summarizeSelectedBackups(data?.backups ?? [], new Set()),
    [data?.backups],
  );

  const eligibleBackups = useMemo(
    () => (data?.backups ?? []).filter((row) => isBackupEligibleForCleanup(row).eligible),
    [data?.backups],
  );

  const eligibleReclaimBytes = useMemo(
    () => eligibleBackups.reduce((sum, row) => sum + (Number.isFinite(row.allocated_bytes) ? row.allocated_bytes : 0), 0),
    [eligibleBackups],
  );

  const volumeFreePct = useMemo(() => {
    const total = data?.volume.total_bytes;
    const free = data?.volume.free_bytes;
    if (typeof total !== "number" || total <= 0 || typeof free !== "number") return null;
    return Math.min(100, Math.max(0, ((total - free) / total) * 100));
  }, [data?.volume.free_bytes, data?.volume.total_bytes]);

  const scheduleValidation = useMemo(
    () => validateDiskCompactSchedule(scheduleDraft),
    [scheduleDraft],
  );

  const allNodeIds = useMemo(() => (data?.nodes ?? []).map((node) => node.node_id), [data?.nodes]);
  const selectedNodeSet = useMemo(() => new Set(selectedNodeIds), [selectedNodeIds]);
  const allSelected = allNodeIds.length > 0 && allNodeIds.every((id) => selectedNodeSet.has(id));

  function toggleNodeSelection(nodeId: number) {
    setSelectedNodeIds((current) => (
      current.includes(nodeId)
        ? current.filter((id) => id !== nodeId)
        : [...current, nodeId].sort((a, b) => a - b)
    ));
  }

  function toggleAllNodes() {
    if (allSelected) {
      setSelectedNodeIds([]);
    } else {
      setSelectedNodeIds([...allNodeIds]);
    }
  }

  function patchSchedule(patch: Partial<DiskCompactScheduleConfig>) {
    setScheduleDraft((current) => ({ ...current, ...patch }));
    setScheduleDirty(true);
    setScheduleNotice("");
    setScheduleError("");
  }

  function toggleScheduleTargetNode(nodeId: number) {
    const current = scheduleDraft.target_node_ids ?? [];
    const next = current.includes(nodeId)
      ? current.filter((id) => id !== nodeId)
      : [...current, nodeId].sort((a, b) => a - b);
    patchSchedule({ target_node_ids: next });
  }

  async function handleSaveSchedule(event: React.FormEvent) {
    event.preventDefault();
    const savingCoreId = selectedCoreId;
    if (!savingCoreId || scheduleSaving) return;
    if (!scheduleValidation.valid) {
      const firstErr = Object.values(scheduleValidation.errors)[0];
      setScheduleError(firstErr ?? "定时瘦身配置校验未通过");
      return;
    }
    const scheduleSnapshot: DiskCompactScheduleConfig = {
      ...scheduleDraft,
      target_node_ids: scheduleDraft.target_node_ids === null
        ? null
        : [...new Set(scheduleDraft.target_node_ids)].sort((a, b) => a - b),
    };
    setScheduleSaving(true);
    setScheduleError("");
    setScheduleNotice("");
    try {
      const latest = await fetchSettingsConfig();
      if (!mountedRef.current || selectedCoreIdRef.current !== savingCoreId) return;
      const targetIndex = latest.config.cores.findIndex((core) => core.id === savingCoreId);
      if (targetIndex < 0) {
        setScheduleError(`配置中未找到 Core「${savingCoreId}」`);
        return;
      }
      const nextCores = latest.config.cores.map((core, index) => {
        if (index !== targetIndex) return core;
        const normalizedOps = normalizeCoreOps(core.ops);
        return {
          ...core,
          ops: {
            ...normalizedOps,
            disk_compact_schedule: scheduleSnapshot,
          },
        };
      });
      const result = await saveSettingsConfig({
        ...latest.config,
        cores: nextCores,
      });
      if (!mountedRef.current || selectedCoreIdRef.current !== savingCoreId) return;
      if ("pending_runtime_switch" in result || "runtime_switch_jobs" in result) {
        setScheduleError("保存被运行时切换确认拦截，请前往「设置」页核对性能模式状态后再试。");
        return;
      }
      setScheduleDirty(false);
      setScheduleNotice(`已保存 ${savingCoreId} 的自动定期瘦身配置。`);
      await loadCoreDisks(savingCoreId, { silent: true, forceSyncSchedule: true });
      if (!mountedRef.current || selectedCoreIdRef.current !== savingCoreId) return;
      onOpsChanged?.();
    } catch (err) {
      if (mountedRef.current && selectedCoreIdRef.current === savingCoreId) {
        setScheduleError(err instanceof Error && err.message ? err.message : "保存定时瘦身配置失败。");
      }
    } finally {
      if (mountedRef.current) setScheduleSaving(false);
    }
  }

  function handleResetSchedule() {
    if (!data) return;
    setScheduleDraft({
      ...data.schedule,
      target_node_ids: data.schedule.target_node_ids ? [...data.schedule.target_node_ids] : null,
    });
    setScheduleDirty(false);
    setScheduleError("");
    setScheduleNotice("");
  }

  const targetNodeIdsForModal = selectedNodeIds.length > 0 ? selectedNodeIds : allNodeIds;
  const canOpenManualAction = Boolean(selectedCoreId) && targetNodeIdsForModal.length > 0 && coreOnline;

  return (
    <div className="ops-disk">
      {notice && (
        <div className={`ops-notice is-${notice.tone}`} role="status">
          <div className="ops-disk-notice-content">
            <span>{notice.text}</span>
            {notice.jobId && onOpenQueue && (
              <button
                className="inline-link-button ops-disk-notice-link"
                type="button"
                onClick={() => onOpenQueue(notice.jobId)}
              >
                查看任务队列 →
              </button>
            )}
          </div>
          <button
            className="ops-notice-dismiss"
            type="button"
            title="关闭提示"
            aria-label="关闭提示"
            onClick={() => setNotice(null)}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Section 1: Core Selector, Protocol Version, Volume Bar & Actions */}
      <section className="ops-section" aria-labelledby="ops-disk-heading">
        <div className="ops-summary-strip ops-disk-topbar">
          <div className="ops-disk-lead">
            <h2 id="ops-disk-heading" className="ops-section-title">硬盘瘦身</h2>
            <label className="ops-disk-core-picker">
              <span>Core</span>
              <select
                className="ops-select"
                aria-label="选择目标 Core"
                value={selectedCoreId}
                onChange={(event) => {
                  const nextCoreId = event.target.value;
                  if (nextCoreId === selectedCoreId) return;
                  if (scheduleDirty) {
                    setPendingCoreSwitch(nextCoreId);
                    return;
                  }
                  setSelectedCoreId(nextCoreId);
                }}
                disabled={coreIds.length === 0 || scheduleSaving}
              >
                {coreIds.length === 0 ? (
                  <option value="">无可用 Core</option>
                ) : (
                  coreIds.map((id) => (
                    <option key={id} value={id}>{id}</option>
                  ))
                )}
              </select>
            </label>

            {selectedCoreId && (
              <div className="ops-disk-status-chips tabular-nums">
                <span className={`ops-online-chip ${coreOnline ? "is-online" : "is-offline"}`}>
                  <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
                  <span>{coreOnline ? "在线" : "离线"}</span>
                </span>
                <span
                  className={`ops-breakaway-chip ${protocolSupported ? "is-verified" : "is-blocked"}`}
                  title="Stage 7 工具包磁盘写前事务协议版本（要求 ≥ v2）"
                >
                  <span className={`sq ${protocolSupported ? "green" : "red"}`} aria-hidden="true" />
                  <span className="mono">
                    {protocolVersion !== null ? `协议 v${protocolVersion}` : "协议未知"}
                  </span>
                </span>
                {data && (
                  <span className="ops-disk-volume-chip" title="宿主机模拟器安装卷可用空间 / 总空间（进度条表示已用比例）">
                    <HardDrive size={13} aria-hidden="true" />
                    <span className="mono">
                      可用 {formatDiskBytes(data.volume.free_bytes)} / {formatDiskBytes(data.volume.total_bytes)}
                    </span>
                    {data.volume.fs_type && <span className="ops-disk-fs mono">{data.volume.fs_type}</span>}
                    {volumeFreePct !== null && (
                      <span className="ops-disk-vol-bar" aria-hidden="true">
                        <span style={{ width: `${volumeFreePct}%` }} />
                      </span>
                    )}
                  </span>
                )}
              </div>
            )}
          </div>

          <div className="ops-disk-actions">
            {lastUpdatedAt && (
              <span className="ops-updated-at mono">
                {lastUpdatedAt.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}
              </span>
            )}
            <button
              className={`secondary-button ops-compact-btn ${refreshing ? "is-refreshing" : ""}`.trim()}
              type="button"
              disabled={!selectedCoreId || refreshing}
              title="仅在线 stat 扫描逻辑文件大小，不占 VM 槽，不更新离线审计估算"
              onClick={() => void loadCoreDisks(selectedCoreId)}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>刷新大小</span>
            </button>
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              disabled={!canOpenManualAction}
              title={!coreOnline ? "Core 离线，无法发起离线审计" : "发起停机只读离线审计"}
              onClick={() => setActionModal({ action: "disk_audit" })}
            >
              <Sparkles size={14} aria-hidden="true" />
              <span>离线审计</span>
            </button>
            <button
              className="primary-button ops-compact-btn"
              type="button"
              disabled={!canOpenManualAction || !protocolSupported}
              title={!protocolSupported ? "需升级至 Stage 7 v2 工具包才可执行写盘瘦身" : "发起精确单盘串行瘦身"}
              onClick={() => setActionModal({ action: "disk_compact" })}
            >
              <HardDrive size={14} aria-hidden="true" />
              <span>手动瘦身</span>
            </button>
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              disabled={!selectedCoreId || (data?.backups.length ?? 0) === 0}
              onClick={() => setCleanupModalOpen(true)}
            >
              <Trash2 size={14} aria-hidden="true" />
              <span className="tabular-nums">
                一键清理备份
                {eligibleBackups.length > 0 ? ` (${eligibleBackups.length})` : ""}
              </span>
            </button>
          </div>
        </div>

        {scanError && (
          <div className="ops-inline-warning" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>
              {(data?.nodes.length ?? 0) > 0
                ? `在线磁盘扫描失败，正在展示上次缓存快照（已保留勾选）：${scanError}`
                : `在线磁盘扫描失败，暂无最新快照：${scanError}`}
            </span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              disabled={!selectedCoreId || refreshing}
              onClick={() => void loadCoreDisks(selectedCoreId)}
            >
              重试扫描
            </button>
          </div>
        )}

        {data && !protocolSupported && (
          <div className="ops-inline-warning" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>
              当前工具包磁盘事务协议版本为{" "}
              <strong className="mono">{protocolVersion === null ? "未上报" : `v${protocolVersion}`}</strong>
              ，低于安全要求 <strong className="mono">v2</strong>。请升级至 Stage 7 v2 独立工具包后，再执行写盘瘦身与受控备份清理（只读离线审计仍可用）。
            </span>
          </div>
        )}

        {loadError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{loadError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadCoreDisks(selectedCoreId)}
            >
              重试
            </button>
          </div>
        )}

        {/* Section 2: Three-Ledger Space KPI Band (Frameless 1px Hairline Grid) */}
        <div className="ops-disk-kpi-band tabular-nums" role="region" aria-label="三口径磁盘空间指标">
          <div className="ops-disk-kpi-cell">
            <span className="ops-disk-kpi-label">总占盘（在线逻辑大小）</span>
            <strong className="ops-disk-kpi-value mono">{formatDiskBytes(data?.kpi.total_disk_bytes)}</strong>
            <span className="ops-disk-kpi-sub">仅在线 stat 扫描 · 不占 VM 槽</span>
          </div>

          <div className="ops-disk-kpi-cell">
            <span className="ops-disk-kpi-label">上次离线预计可省</span>
            <strong className="ops-disk-kpi-value mono">{formatDiskBytes(data?.kpi.last_projected_savings_bytes)}</strong>
            <span className="ops-disk-kpi-sub">
              不随在线刷新变化 · 累计逻辑缩减{" "}
              <span className="mono">{formatDiskBytes(data?.kpi.logical_saved_bytes ?? 0)}</span>
            </span>
          </div>

          <div className="ops-disk-kpi-cell">
            <span className="ops-disk-kpi-label">当前保留备份占用</span>
            <strong className="ops-disk-kpi-value mono">{formatDiskBytes(data?.kpi.retained_backup_bytes ?? 0)}</strong>
            <span className="ops-disk-kpi-sub">
              实际分配字节 · 可清理{" "}
              <span className="mono">{eligibleBackups.length}</span> 项
              {eligibleReclaimBytes > 0 ? `（预计 ${formatDiskBytes(eligibleReclaimBytes)}）` : ""}
            </span>
          </div>

          <div className="ops-disk-kpi-cell">
            <span className="ops-disk-kpi-label">累计实际卷净释放</span>
            <strong
              className={`ops-disk-kpi-value mono ${
                (data?.kpi.cumulative_net_freed_bytes ?? 0) < 0
                  ? "is-negative"
                  : (data?.kpi.cumulative_net_freed_bytes ?? 0) > 0
                    ? "is-positive"
                    : ""
              }`.trim()}
            >
              {data ? formatSignedDiskBytes(data.kpi.cumulative_net_freed_bytes) : "—"}
            </strong>
            <span className="ops-disk-kpi-sub">保留备份期间新旧盘并存，可能暂呈负值</span>
          </div>
        </div>
      </section>

      {/* Section 3: Auto Disk Compact Schedule Config */}
      <section className="ops-section ops-disk-section" aria-labelledby="ops-disk-schedule-heading">
        <div className="ops-section-header ops-disk-section-header">
          <div className="ops-logs-title-group">
            <CalendarClock size={16} aria-hidden="true" />
            <h2 id="ops-disk-schedule-heading" className="ops-section-title">自动定期瘦身配置</h2>
          </div>
          <div className="ops-disk-schedule-state tabular-nums">
            <span>
              下次窗口：
              <strong className="mono">
                {data?.schedule_state.next_window ? formatOpsCompactTimestamp(data.schedule_state.next_window) : "未启用"}
              </strong>
            </span>
            <span>
              上次周期：
              <strong className="mono">{data?.schedule_state.last_cycle_key ?? "—"}</strong>
            </span>
            <span className={data?.schedule_state.blocked_reason ? "is-blocked" : ""}>
              阻塞原因：
              <strong>{formatDiskScheduleBlockedLabel(data?.schedule_state.blocked_reason)}</strong>
            </span>
            {data?.schedule_state.active_job_id && onOpenQueue && (
              <button
                className="inline-link-button ops-disk-active-job-link mono"
                type="button"
                onClick={() => onOpenQueue(data.schedule_state.active_job_id ?? undefined)}
              >
                活跃任务 {formatShortJobId(data.schedule_state.active_job_id)} →
              </button>
            )}
          </div>
        </div>

        <form className="ops-disk-schedule-form" onSubmit={(event) => void handleSaveSchedule(event)}>
          <div className="ops-disk-schedule-row">
            <label className="ops-dist-check ops-disk-schedule-enable">
              <input
                type="checkbox"
                checked={scheduleDraft.enabled}
                disabled={scheduleSaving || !selectedCoreId}
                onChange={(event) => patchSchedule({ enabled: event.target.checked })}
              />
              <span className="ops-dist-check-body">
                <strong>启用自动定期瘦身</strong>
                <span>仅在 Backend 本地时区的 [开始, 结束) 窗口内触发，错过窗口不强跑。</span>
              </span>
            </label>
          </div>

          <div className="ops-disk-schedule-grid">
            <label className="ops-filter-field">
              <span>间隔天数（≥ 1）</span>
              <input
                className="ops-input tabular-nums"
                type="number"
                min={1}
                disabled={scheduleSaving}
                value={scheduleDraft.interval_days}
                onChange={(event) => patchSchedule({ interval_days: Math.floor(Number(event.target.value)) })}
              />
              {scheduleValidation.errors.interval_days && (
                <em className="ops-field-err">{scheduleValidation.errors.interval_days}</em>
              )}
            </label>

            <label className="ops-filter-field">
              <span>窗口开始（HH:MM）</span>
              <input
                className="ops-input mono tabular-nums"
                type="text"
                placeholder="05:00"
                disabled={scheduleSaving}
                value={scheduleDraft.window_start}
                onChange={(event) => patchSchedule({ window_start: event.target.value.trim() })}
              />
              {scheduleValidation.errors.window_start && (
                <em className="ops-field-err">{scheduleValidation.errors.window_start}</em>
              )}
            </label>

            <label className="ops-filter-field">
              <span>窗口结束（不支持跨午夜）</span>
              <input
                className="ops-input mono tabular-nums"
                type="text"
                placeholder="07:00"
                disabled={scheduleSaving}
                value={scheduleDraft.window_end}
                onChange={(event) => patchSchedule({ window_end: event.target.value.trim() })}
              />
              {scheduleValidation.errors.window_end && (
                <em className="ops-field-err">{scheduleValidation.errors.window_end}</em>
              )}
            </label>

            <label className="ops-filter-field">
              <span>软排空超时（1–1440 分钟）</span>
              <input
                className="ops-input tabular-nums"
                type="number"
                min={1}
                max={1440}
                disabled={scheduleSaving}
                value={scheduleDraft.drain_timeout_minutes}
                onChange={(event) => patchSchedule({ drain_timeout_minutes: Math.floor(Number(event.target.value)) })}
              />
              {scheduleValidation.errors.drain_timeout_minutes && (
                <em className="ops-field-err">{scheduleValidation.errors.drain_timeout_minutes}</em>
              )}
            </label>

            <label className="ops-filter-field">
              <span>最低节省（1–1048576 MiB）</span>
              <input
                className="ops-input tabular-nums"
                type="number"
                min={1}
                max={1048576}
                disabled={scheduleSaving}
                value={scheduleDraft.min_savings_mib}
                onChange={(event) => patchSchedule({ min_savings_mib: Math.floor(Number(event.target.value)) })}
              />
              {scheduleValidation.errors.min_savings_mib && (
                <em className="ops-field-err">{scheduleValidation.errors.min_savings_mib}</em>
              )}
            </label>
          </div>

          <div className="ops-disk-schedule-targets">
            <div className="ops-dist-options-title">目标节点范围</div>
            <div className="ops-disk-target-mode">
              <label className="ops-disk-inline-radio">
                <input
                  type="radio"
                  name="ops-disk-sched-targets"
                  checked={scheduleDraft.target_node_ids === null}
                  disabled={scheduleSaving}
                  onChange={() => patchSchedule({ target_node_ids: null })}
                />
                <span>全部已配置节点</span>
              </label>
              <label className="ops-disk-inline-radio">
                <input
                  type="radio"
                  name="ops-disk-sched-targets"
                  checked={scheduleDraft.target_node_ids !== null}
                  disabled={scheduleSaving}
                  onChange={() => patchSchedule({ target_node_ids: allNodeIds.length > 0 ? [...allNodeIds] : [] })}
                />
                <span>自选节点</span>
              </label>
            </div>
            {scheduleDraft.target_node_ids !== null && (
              <div className="ops-disk-target-chips">
                {allNodeIds.length === 0 ? (
                  <span className="ops-readonly-mark">暂无已扫描节点，请先刷新在线大小或切换回「全部已配置节点」。</span>
                ) : (
                  allNodeIds.map((nodeId) => {
                    const checked = scheduleDraft.target_node_ids?.includes(nodeId) ?? false;
                    return (
                      <label
                        key={nodeId}
                        className={`ops-disk-node-chip ${checked ? "is-checked" : ""}`.trim()}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          disabled={scheduleSaving}
                          onChange={() => toggleScheduleTargetNode(nodeId)}
                        />
                        <span className="mono">#{nodeId}</span>
                      </label>
                    );
                  })
                )}
              </div>
            )}
            {scheduleValidation.errors.target_node_ids && (
              <em className="ops-field-err">{scheduleValidation.errors.target_node_ids}</em>
            )}
          </div>

          <div className="ops-disk-check-grid ops-disk-schedule-checks">
            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={scheduleDraft.repair_duplicate_gte}
                disabled={scheduleSaving}
                onChange={(event) => patchSchedule({ repair_duplicate_gte: event.target.checked })}
              />
              <span className="ops-dist-check-body">
                <strong>修复单活重复 GTE</strong>
                <span>dirty + 未证重复 GTE 仍硬拒绝。</span>
              </span>
            </label>
            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={scheduleDraft.repair_ext4}
                disabled={scheduleSaving}
                onChange={(event) => patchSchedule({ repair_ext4: event.target.checked })}
              />
              <span className="ops-dist-check-body">
                <strong>修复脏 ext4</strong>
                <span>仅在候选副本修复后单次发布。</span>
              </span>
            </label>
            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={scheduleDraft.keep_backup}
                disabled={scheduleSaving}
                onChange={(event) => patchSchedule({ keep_backup: event.target.checked })}
              />
              <span className="ops-dist-check-body">
                <strong>保留原盘备份</strong>
                <span>启动验活关机后再手动受控清理。</span>
              </span>
            </label>
            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={scheduleDraft.compress_system}
                disabled={scheduleSaving}
                onChange={(event) => patchSchedule({ compress_system: event.target.checked })}
              />
              <span className="ops-dist-check-body">
                <strong>压缩 system.vmdk</strong>
                <span>独立记录系统盘分配变化。</span>
              </span>
            </label>
          </div>

          {scheduleError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{scheduleError}</span>
            </div>
          )}

          {scheduleNotice && (
            <div className="ops-preview-block is-ok" role="status">
              <span>{scheduleNotice}</span>
            </div>
          )}

          <div className="ops-disk-schedule-actions">
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              disabled={!scheduleDirty || scheduleSaving}
              onClick={handleResetSchedule}
            >
              还原修改
            </button>
            <button
              className="primary-button ops-compact-btn"
              type="submit"
              disabled={scheduleSaving || !selectedCoreId || !scheduleValidation.valid}
            >
              {scheduleSaving ? "保存中..." : "保存定期配置"}
            </button>
          </div>
        </form>
      </section>

      {/* Section 4: Managed Backups Summary Strip */}
      <section className="ops-section ops-disk-section" aria-labelledby="ops-disk-backup-heading">
        <div className="ops-disk-backup-strip">
          <div className="ops-disk-backup-meta tabular-nums">
            <h2 id="ops-disk-backup-heading" className="ops-section-title">受管备份账本</h2>
            <span className="ops-disk-backup-stat">
              总计 <strong>{data?.backups.length ?? 0}</strong> 条
            </span>
            <span className="ops-disk-backup-stat">
              保留中 <strong>{(data?.backups ?? []).filter((b) => b.status === "retained").length}</strong> 条
            </span>
            <span className="ops-disk-backup-stat is-ok">
              已验活可清理 <strong>{backupSummary.eligibleCount}</strong> 条
              {eligibleReclaimBytes > 0 ? `（${formatDiskBytes(eligibleReclaimBytes)}）` : ""}
            </span>
            {backupSummary.cleanedCount > 0 && (
              <span className="ops-disk-backup-stat">
                已清理历史 <strong>{backupSummary.cleanedCount}</strong> 条
              </span>
            )}
            {backupSummary.unverifiedCount > 0 && (
              <span className="ops-disk-backup-stat is-warn">
                待启动验活 <strong>{backupSummary.unverifiedCount}</strong> 条
              </span>
            )}
          </div>
          <button
            className="secondary-button ops-compact-btn"
            type="button"
            disabled={!selectedCoreId || (data?.backups.length ?? 0) === 0}
            onClick={() => setCleanupModalOpen(true)}
          >
            <Trash2 size={14} aria-hidden="true" />
            <span>管理与清理备份</span>
          </button>
        </div>
      </section>

      {/* Section 5: Node Disk Details & Refusal Table */}
      <section className="ops-section ops-disk-section" aria-labelledby="ops-disk-nodes-heading">
        <div className="ops-section-header ops-disk-section-header">
          <div className="ops-logs-title-group">
            <h2 id="ops-disk-nodes-heading" className="ops-section-title">节点磁盘明细</h2>
            <span className="ops-cursor-hint tabular-nums">
              {data ? `${data.nodes.length} 台实例` : "—"}
              {selectedNodeIds.length > 0 ? ` · 已选 ${selectedNodeIds.length} 台` : " · 未勾选时默认作用于全部实例"}
            </span>
          </div>
          {allNodeIds.length > 0 && (
            <div className="ops-disk-selection-actions">
              <button className="ghost-button ops-compact-btn" type="button" onClick={toggleAllNodes}>
                {allSelected ? "取消全选" : "全选节点"}
              </button>
            </div>
          )}
        </div>

        {loading && !data ? (
          <div className="ops-skeleton-rows" aria-label="正在加载节点磁盘明细">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : !data || data.nodes.length === 0 ? (
          <div className="ops-empty-state ops-empty-compact">
            <p>{coreOnline ? "未扫描到包含 leidian.vbox 的实例磁盘。" : "Core 当前离线且尚无运行期快照；历史审计与备份账本仍可查。"}</p>
          </div>
        ) : (
          <div className="ops-disk-table" role="region" aria-label="在线磁盘大小与上次离线审计明细">
            <div className="ops-disk-table-head" aria-hidden="true">
              <span className="ops-disk-check-col">
                <input
                  type="checkbox"
                  aria-label="全选所有节点"
                  checked={allSelected}
                  onChange={toggleAllNodes}
                />
              </span>
              <span>实例 / 运行态</span>
              <span>在线文件大小（stat）</span>
              <span>上次离线审计（只读快照）</span>
            </div>

            {data.nodes.map((node) => (
              <DiskNodeTableRow
                key={`${node.node_id}:${node.vm_uuid}`}
                node={node}
                checked={selectedNodeSet.has(node.node_id)}
                onToggle={() => toggleNodeSelection(node.node_id)}
              />
            ))}
          </div>
        )}
      </section>

      {actionModal && selectedCoreId && (
        <DiskActionModal
          coreId={selectedCoreId}
          nodeIds={targetNodeIdsForModal}
          initialAction={actionModal.action}
          protocolSupported={protocolSupported}
          protocolVersion={protocolVersion}
          onClose={() => setActionModal(null)}
          onSubmitted={(jobIds) => {
            setActionModal(null);
            setNotice({
              tone: "success",
              text: `已提交 ${actionModal.action === "disk_audit" ? "磁盘离线审计" : "硬盘瘦身"} 任务（${jobIds.map(formatShortJobId).join("、")}）。`,
              jobId: jobIds[0],
            });
            void loadCoreDisks(selectedCoreId, { silent: true });
            onOpsChanged?.();
          }}
          onOpenQueue={onOpenQueue}
        />
      )}

      {cleanupModalOpen && data && (
        <DiskBackupCleanupModal
          coreId={selectedCoreId}
          backups={data.backups}
          protocolSupported={protocolSupported}
          protocolVersion={protocolVersion}
          onClose={() => setCleanupModalOpen(false)}
          onSubmitted={(jobIds) => {
            setCleanupModalOpen(false);
            setNotice({
              tone: "success",
              text: `已提交受控备份清理任务（${jobIds.map(formatShortJobId).join("、")}，不占 VM 槽）。`,
              jobId: jobIds[0],
            });
            void loadCoreDisks(selectedCoreId, { silent: true });
            onOpsChanged?.();
          }}
          onOpenQueue={onOpenQueue}
        />
      )}

      {pendingCoreSwitch !== null && (
        <ConfirmModal
          title="放弃未保存的定时瘦身草稿？"
          description={<span className="mono">{selectedCoreId} → {pendingCoreSwitch}</span>}
          body={(
            <p>
              当前 Core「{selectedCoreId}」的自动定期瘦身配置有未保存修改。切换至「{pendingCoreSwitch}」将丢弃这些草稿改动。
            </p>
          )}
          confirmText="放弃并切换"
          cancelText="留在当前 Core"
          onCancel={() => setPendingCoreSwitch(null)}
          onConfirm={() => {
            const target = pendingCoreSwitch;
            setPendingCoreSwitch(null);
            setScheduleDirty(false);
            setSelectedCoreId(target);
          }}
        />
      )}
    </div>
  );
}

function DiskNodeTableRow({
  node,
  checked,
  onToggle,
}: {
  node: NodeDiskRow;
  checked: boolean;
  onToggle: () => void;
}) {
  const runningLabel = node.running === true ? "运行中" : node.running === false ? "已停机" : "状态未知";
  const runningTone = node.running === true ? "orange" : node.running === false ? "gray" : "yellow";
  const nodeTotalBytes = node.disks.reduce((sum, disk) => sum + (Number.isFinite(disk.size_bytes) ? disk.size_bytes : 0), 0);

  return (
    <div className={`ops-disk-node-row ${checked ? "is-selected" : ""}`.trim()}>
      <span className="ops-disk-check-col">
        <input
          type="checkbox"
          aria-label={`选择节点 ${node.node_id}`}
          checked={checked}
          onChange={onToggle}
        />
      </span>

      <div className="ops-disk-node-id">
        <div className="ops-disk-node-title">
          <strong className="mono">#{node.node_id}</strong>
          <span className="ops-state-chip">
            <span className={`sq ${runningTone}`} aria-hidden="true" />
            <span>{runningLabel}</span>
          </span>
        </div>
        <span className="ops-disk-uuid mono" title={node.vm_uuid}>
          {node.vm_uuid.slice(0, 8)}… · 合计 {formatDiskBytes(nodeTotalBytes)}
        </span>
      </div>

      <div className="ops-disk-files-col tabular-nums">
        {node.disks.length === 0 ? (
          <span className="ops-readonly-mark">未发现 vmdk 文件</span>
        ) : (
          node.disks.map((disk) => (
            <div key={disk.disk_type} className="ops-disk-file-line">
              <span className="mono ops-disk-type">{disk.disk_type}</span>
              <span className="mono ops-disk-size">{formatDiskBytes(disk.size_bytes)}</span>
            </div>
          ))
        )}
      </div>

      <div className="ops-disk-audits-col tabular-nums">
        {node.disks.filter((disk) => disk.disk_type !== "system.vmdk").map((disk) => (
          <DiskLastAuditLine key={disk.disk_type} disk={disk} />
        ))}
      </div>
    </div>
  );
}

function DiskLastAuditLine({ disk }: { disk: DiskEntryRow }) {
  const audit = disk.last_audit;
  if (!audit) {
    return (
      <div className="ops-disk-audit-line is-empty">
        <span className="mono ops-disk-type">{disk.disk_type}</span>
        <span className="ops-readonly-mark">尚无离线审计记录</span>
      </div>
    );
  }
  const meta = formatDiskAuditStatusMeta(audit.status, audit.refusal_code);
  const refusalLabel = audit.refusal_code ? resolveOpsErrorCodeLabel(audit.refusal_code) : "";
  const hasRefusal = Boolean(audit.refusal_code || audit.error || meta.isDanger);

  return (
    <div className={`ops-disk-audit-line ${hasRefusal ? "is-refused" : ""}`.trim()}>
      <div className="ops-disk-audit-head">
        <span className="mono ops-disk-type">{disk.disk_type}</span>
        <span className={`ops-state-chip ${meta.className}`}>
          <span className={`sq ${meta.squareTone}`} aria-hidden="true" />
          <span>{meta.label}</span>
        </span>
        {typeof audit.savings_bytes === "number" && (
          <span className="mono ops-disk-savings">可省 {formatDiskBytes(audit.savings_bytes)}</span>
        )}
        <span className="ops-disk-audit-time mono" title={formatOpsTimestamp(audit.audited_at)}>
          {formatOpsCompactTimestamp(audit.audited_at)}
        </span>
      </div>

      <div className="ops-disk-audit-flags mono">
        <span>ext4：{audit.ext4_dirty === true ? "脏" : audit.ext4_dirty === false ? "干净" : "—"}</span>
        <span>
          重复 GTE：{typeof audit.duplicate_gte_sectors === "number" ? audit.duplicate_gte_sectors : "—"}
          {audit.duplicate_gte_proven_single_live === true ? "（单活已证）" : ""}
        </span>
        {audit.decision_point && (
          <span>决策点：{resolveDecisionPointLabel(audit.decision_point)}</span>
        )}
      </div>

      {(audit.refusal_code || audit.error) && (
        <div className="ops-disk-refusal-detail" role="alert">
          <ShieldAlert size={13} aria-hidden="true" />
          <span>
            {audit.refusal_code && (
              <>
                <strong>{refusalLabel}</strong>
                {refusalLabel !== audit.refusal_code && <span className="mono"> ({audit.refusal_code})</span>}
              </>
            )}
            {audit.error && (
              <span>{audit.refusal_code ? `：${audit.error}` : audit.error}</span>
            )}
          </span>
        </div>
      )}
    </div>
  );
}

function DiskActionModal({
  coreId,
  nodeIds,
  initialAction,
  protocolSupported,
  protocolVersion,
  onClose,
  onSubmitted,
  onOpenQueue,
}: {
  coreId: string;
  nodeIds: number[];
  initialAction: DiskActionMode;
  protocolSupported: boolean;
  protocolVersion: number | null;
  onClose: () => void;
  onSubmitted: (jobIds: string[]) => void;
  onOpenQueue?: (jobId?: string) => void;
}) {
  const [options, setOptions] = useState<DiskOptionsValue>({
    ...DEFAULT_DISK_OPTIONS_VALUE,
    action: initialAction === "disk_compact" && !protocolSupported ? "disk_audit" : initialAction,
  });
  const [step, setStep] = useState<"configure" | "preview" | "done">("configure");
  const [pendingPayload, setPendingPayload] = useState<OpsRequest | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [createdJobIds, setCreatedJobIds] = useState<string[]>([]);
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const canPreview = nodeIds.length > 0
    && (options.action === "disk_audit" || protocolSupported)
    && (options.shutdownMode !== "graceful_now" || options.gracefulConfirmed);

  async function startPreview() {
    if (!canPreview) return;
    const payload = buildDiskMaintenancePayload({
      action: options.action,
      coreId,
      nodeIds,
      shutdownMode: options.shutdownMode,
      drainTimeoutMinutes: options.drainTimeoutMinutes,
      options: options.compactOptions,
    });
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setPendingPayload(payload);
    setStep("preview");
    setPreviewLoading(true);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    try {
      const response = await previewOpsJobs(payload, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewData(response);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewError(formatOpsQueueError(err, "preview"));
    } finally {
      if (mountedRef.current && abortRef.current === controller) {
        setPreviewLoading(false);
      }
    }
  }

  async function confirmSubmit() {
    if (!pendingPayload || submitBusy || previewLoading || !previewData?.ok) return;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(pendingPayload);
      if (!mountedRef.current) return;
      const jobIds = created.jobs.map((job) => job.id);
      setCreatedJobIds(jobIds);
      setStep("done");
      onSubmitted(jobIds);
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  function handleClose() {
    if (submitBusy) return;
    abortRef.current?.abort();
    onClose();
  }

  const title = step === "done"
    ? "磁盘维护任务已提交"
    : step === "preview"
      ? "磁盘维护预检确认"
      : options.action === "disk_compact"
        ? "发起手动硬盘瘦身"
        : "发起磁盘离线审计";

  return (
    <ModalShell className="ops-creator-modal ops-disk-modal" onClose={handleClose}>
      <div className="modal-header">
        <div>
          <h2 data-modal-focus tabIndex={-1}>{title}</h2>
          <p className="mono">
            {coreId} · 目标节点 {nodeIds.length > 10 ? `${nodeIds.slice(0, 10).map((id) => `#${id}`).join("、")} 等 ${nodeIds.length} 台` : nodeIds.map((id) => `#${id}`).join("、")}
          </p>
        </div>
        <button className="icon-button" type="button" aria-label="关闭" disabled={submitBusy} onClick={handleClose}>
          <X size={18} />
        </button>
      </div>

      {step === "configure" && (
        <div className="ops-creator-body">
          <OpsDiskOptionsPanel
            value={options}
            protocolSupported={protocolSupported}
            protocolVersion={protocolVersion}
            onChange={setOptions}
          />
          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>取消</button>
            <button className="primary-button" type="button" disabled={!canPreview} onClick={() => void startPreview()}>
              预检目标磁盘
            </button>
          </div>
        </div>
      )}

      {step === "preview" && (
        <div className="ops-creator-body">
          <OpsPreviewSummary preview={previewData} loading={previewLoading} error={previewError} />
          {submitError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{submitError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              disabled={submitBusy}
              onClick={() => {
                abortRef.current?.abort();
                setPreviewLoading(false);
                setStep("configure");
              }}
            >
              返回修改
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={submitBusy || previewLoading || !previewData?.ok}
              onClick={() => void confirmSubmit()}
            >
              {submitBusy ? "提交中..." : "确认提交任务"}
            </button>
          </div>
        </div>
      )}

      {step === "done" && (
        <div className="ops-creator-body">
          <div className="ops-preview-block is-ok">
            <div className="ops-preview-title">
              <CheckCircle2 size={15} aria-hidden="true" />
              <span>任务已入队</span>
            </div>
            <div className="ops-creator-done-meta mono">
              <span>{createdJobIds.map(formatShortJobId).join("、")}</span>
            </div>
          </div>
          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>关闭</button>
            {onOpenQueue && (
              <button
                className="primary-button"
                type="button"
                onClick={() => {
                  handleClose();
                  onOpenQueue(createdJobIds[0]);
                }}
              >
                前往任务队列
              </button>
            )}
          </div>
        </div>
      )}
    </ModalShell>
  );
}

function DiskBackupCleanupModal({
  coreId,
  backups,
  protocolSupported,
  protocolVersion,
  onClose,
  onSubmitted,
  onOpenQueue,
}: {
  coreId: string;
  backups: DiskBackupRow[];
  protocolSupported: boolean;
  protocolVersion: number | null;
  onClose: () => void;
  onSubmitted: (jobIds: string[]) => void;
  onOpenQueue?: (jobId?: string) => void;
}) {
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [step, setStep] = useState<"select" | "preview" | "done">("select");
  const [pendingPayload, setPendingPayload] = useState<OpsRequest | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [createdJobIds, setCreatedJobIds] = useState<string[]>([]);
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const summary = useMemo(() => summarizeSelectedBackups(backups, selectedSet), [backups, selectedSet]);
  const eligibleIds = useMemo(
    () => backups.filter((b) => isBackupEligibleForCleanup(b).eligible).map((b) => b.id),
    [backups],
  );

  function toggleBackup(backup: DiskBackupRow) {
    if (!isBackupEligibleForCleanup(backup).eligible) return;
    setSelectedIds((current) => (
      current.includes(backup.id)
        ? current.filter((id) => id !== backup.id)
        : [...current, backup.id]
    ));
  }

  async function startPreview() {
    if (selectedIds.length === 0 || !protocolSupported) return;
    const payload = buildDiskBackupCleanupPayload(coreId, selectedIds);
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setPendingPayload(payload);
    setStep("preview");
    setPreviewLoading(true);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    try {
      const response = await previewOpsJobs(payload, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewData(response);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewError(formatOpsQueueError(err, "preview"));
    } finally {
      if (mountedRef.current && abortRef.current === controller) {
        setPreviewLoading(false);
      }
    }
  }

  async function confirmCleanup() {
    if (!pendingPayload || submitBusy || previewLoading || !previewData?.ok) return;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(pendingPayload);
      if (!mountedRef.current) return;
      const jobIds = created.jobs.map((job) => job.id);
      setCreatedJobIds(jobIds);
      setStep("done");
      onSubmitted(jobIds);
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  function handleClose() {
    if (submitBusy) return;
    abortRef.current?.abort();
    onClose();
  }

  return (
    <ModalShell className="ops-creator-modal ops-disk-cleanup-modal" onClose={handleClose}>
      <div className="modal-header">
        <div>
          <h2 data-modal-focus tabIndex={-1}>
            {step === "done" ? "备份清理已提交" : step === "preview" ? "预检受控备份清理" : "一键受控清理备份"}
          </h2>
          <p className="mono">{coreId} · slotless（不占 VM 槽，仅与同盘发布互斥）</p>
        </div>
        <button className="icon-button" type="button" aria-label="关闭" disabled={submitBusy} onClick={handleClose}>
          <X size={18} />
        </button>
      </div>

      {!protocolSupported && (
        <div className="ops-inline-error ops-modal-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>工具包协议版本为 {protocolVersion ?? "未知"}，需升级至 Stage 7 v2 后方可受控清理备份。</span>
        </div>
      )}

      {step === "select" && (
        <div className="ops-creator-body">
          <div className="ops-disk-cleanup-toolbar tabular-nums">
            <div className="ops-disk-cleanup-counts">
              <span>已选 <strong>{summary.count}</strong> 项</span>
              <span>预计净释放 <strong className="mono">{formatDiskBytes(summary.totalAllocatedBytes)}</strong></span>
            </div>
            <div className="ops-disk-cleanup-btns">
              <button
                className="ghost-button ops-compact-btn"
                type="button"
                disabled={eligibleIds.length === 0}
                onClick={() => setSelectedIds(eligibleIds)}
              >
                全选可清理
              </button>
              <button
                className="ghost-button ops-compact-btn"
                type="button"
                disabled={selectedIds.length === 0}
                onClick={() => setSelectedIds([])}
              >
                清空
              </button>
            </div>
          </div>

          {backups.length === 0 ? (
            <div className="ops-empty-state ops-empty-compact">
              <p>当前 Core 暂无受管备份记录。</p>
            </div>
          ) : (
            <div className="ops-disk-backup-list" role="region" aria-label="受管备份明细">
              {backups.map((backup) => {
                const { eligible, reason } = isBackupEligibleForCleanup(backup);
                const statusMeta = resolveDiskBackupStatusMeta(backup.status);
                const checked = selectedSet.has(backup.id);

                return (
                  <label
                    key={backup.id}
                    className={`ops-disk-backup-row ${eligible ? "is-eligible" : "is-locked"} ${checked ? "is-checked" : ""}`.trim()}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={!eligible}
                      onChange={() => toggleBackup(backup)}
                    />
                    <div className="ops-disk-backup-info">
                      <div className="ops-disk-backup-row-head">
                        <strong className="mono">#{backup.node_id} · {backup.disk_type}</strong>
                        <span className={`ops-state-chip ${statusMeta.className}`}>
                          <span className={`sq ${statusMeta.squareTone}`} aria-hidden="true" />
                          <span>{statusMeta.label}</span>
                        </span>
                        <span className="ops-disk-kind-tag">{resolveDiskBackupKindLabel(backup.backup_kind)}</span>
                      </div>
                      <div className="ops-disk-backup-row-meta mono tabular-nums">
                        <span>分配 {formatDiskBytes(backup.allocated_bytes)}</span>
                        <span>逻辑 {formatDiskBytes(backup.size_bytes)}</span>
                        <span title={formatOpsTimestamp(backup.created_at)}>创建 {formatOpsCompactTimestamp(backup.created_at)}</span>
                        <span title={backup.id}>ID {formatShortJobId(backup.id)}</span>
                      </div>
                      <div className="ops-disk-backup-row-verify">
                        {eligible ? (
                          <span className="is-verified-ok">
                            已验活启动（{formatOpsCompactTimestamp(backup.post_replace_boot_verified_at)}）
                          </span>
                        ) : (
                          <span className="is-verified-blocked">{reason}</span>
                        )}
                      </div>
                    </div>
                  </label>
                );
              })}
            </div>
          )}

          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>取消</button>
            <button
              className="danger-button"
              type="button"
              disabled={!protocolSupported || summary.count === 0}
              onClick={() => void startPreview()}
            >
              预检并清理（{summary.count} 项）
            </button>
          </div>
        </div>
      )}

      {step === "preview" && (
        <div className="ops-creator-body">
          <OpsPreviewSummary preview={previewData} loading={previewLoading} error={previewError} />
          {submitError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{submitError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              disabled={submitBusy}
              onClick={() => {
                abortRef.current?.abort();
                setPreviewLoading(false);
                setStep("select");
              }}
            >
              返回勾选
            </button>
            <button
              className="danger-button"
              type="button"
              disabled={submitBusy || previewLoading || !previewData?.ok}
              onClick={() => void confirmCleanup()}
            >
              {submitBusy ? "提交中..." : "确认清理所选备份"}
            </button>
          </div>
        </div>
      )}

      {step === "done" && (
        <div className="ops-creator-body">
          <div className="ops-preview-block is-ok">
            <div className="ops-preview-title">
              <CheckCircle2 size={15} aria-hidden="true" />
              <span>受控备份清理任务已入队</span>
            </div>
            <div className="ops-creator-done-meta mono">
              <span>{createdJobIds.map(formatShortJobId).join("、")}</span>
            </div>
          </div>
          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>关闭</button>
            {onOpenQueue && (
              <button
                className="primary-button"
                type="button"
                onClick={() => {
                  handleClose();
                  onOpenQueue(createdJobIds[0]);
                }}
              >
                前往任务队列
              </button>
            )}
          </div>
        </div>
      )}
    </ModalShell>
  );
}
