import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Play,
  Radio,
  RefreshCw,
  RotateCcw,
  RotateCw,
  ShieldAlert,
  Square,
  X,
} from "lucide-react";
import { fetchNodes } from "../../api";
import type { NodeInfo } from "../../types";
import { LivePreviewLightbox } from "../nodes/LivePreviewLightbox";
import { ModalShell } from "../shared/ui";
import {
  cancelOpsJob,
  fetchOpsJobDetail,
  fetchOpsJobs,
  fetchOpsSummary,
  recoverOpsJob,
  retryOpsJob,
  sendOpsManualDecision,
} from "./api";
import {
  canCancelOpsJob,
  canRecoverOpsJob,
  canRetryOpsJob,
  countRetryableOpsItems,
  EXECUTOR_SCRIPT_DEPLOY_NOTICE,
  formatArtifactSize,
  formatCoreSlotTelemetry,
  formatDiskAuditStatusMeta,
  formatDiskBytes,
  formatOpsCompactTimestamp,
  formatOpsDuration,
  formatOpsQueueError,
  formatOpsTimestamp,
  formatShortJobId,
  formatShortSha256,
  formatSignedDiskBytes,
  isLatestRequest,
  isOpsStateActive,
  mergeUniqueOpsJobs,
  OPS_ACTIVE_STATES,
  OPS_ALL_STATES,
  OPS_DEFAULT_JOB_LIMIT,
  OPS_KNOWN_JOB_KINDS,
  OPS_QUEUE_ACTIVE_POLL_MS,
  OPS_RECOVERY_SCOPE_OPTIONS,
  parseApkInstallResult,
  parseArtifactPrefetchResult,
  parseDiskBackupCleanupResult,
  parseDiskCompactResult,
  parseExecutorScriptPushResult,
  resolveApkPermissionStatusMeta,
  resolveAppSuGrantStatusMeta,
  resolveAutoGrantOutcomeMeta,
  resolveDecisionPointLabel,
  resolveDiskBackupStatusMeta,
  resolveDiskTargetDisplay,
  resolveOpsErrorCodeLabel,
  resolveOpsKindLabel,
  resolveOpsLaunchGateMeta,
  resolveOpsModeMeta,
  resolveOpsPhaseLabel,
  resolveOpsPollIntervalMs,
  resolveOpsSourceLabel,
  resolveOpsStateMeta,
  resolveOpsWaitReasonLabel,
  resolveSelinuxModeLabel,
  resolveVerificationChannelLabel,
  sortOpsJobsNewestFirst,
} from "./logic";
import type {
  ManualDecisionAction,
  OpsCoreSummary,
  OpsJob,
  OpsJobDetail,
  OpsJobItem,
  OpsRecoveryScope,
  OpsState,
  OpsSummaryResponse,
} from "./types";

type JobFilterDraft = {
  core_id: string;
  kind: string;
  status: OpsState | "";
};

const EMPTY_JOB_FILTERS: JobFilterDraft = {
  core_id: "",
  kind: "",
  status: "",
};

type ConfirmDialogState =
  | { kind: "cancel"; job: OpsJob }
  | { kind: "retry"; job: OpsJobDetail }
  | { kind: "recover"; job: OpsJob; detail: OpsJobDetail | null };

export function TaskQueueTab({
  requestedJob,
  onOpsChanged,
}: {
  requestedJob?: { jobId: string; nonce: number } | null;
  onOpsChanged?: () => void;
}) {
  const [summary, setSummary] = useState<OpsSummaryResponse | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(true);
  const [summaryError, setSummaryError] = useState("");
  const [activeJobs, setActiveJobs] = useState<OpsJob[]>([]);
  const [activeError, setActiveError] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<Date | null>(null);

  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [selectedDetail, setSelectedDetail] = useState<OpsJobDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");

  const [draftFilters, setDraftFilters] = useState<JobFilterDraft>(EMPTY_JOB_FILTERS);
  const [appliedFilters, setAppliedFilters] = useState<JobFilterDraft>(EMPTY_JOB_FILTERS);
  const [historyJobs, setHistoryJobs] = useState<OpsJob[]>([]);
  const [historyNextCursor, setHistoryNextCursor] = useState<number | null>(null);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyLoadingMore, setHistoryLoadingMore] = useState(false);
  const [historyError, setHistoryError] = useState("");

  const [dialog, setDialog] = useState<ConfirmDialogState | null>(null);
  const [recoverScope, setRecoverScope] = useState<OpsRecoveryScope>("all");
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState<{ tone: "success" | "info" | "warning"; text: string } | null>(null);
  const [manualDecisionBusyItemId, setManualDecisionBusyItemId] = useState<string | null>(null);
  const [manualLiveNode, setManualLiveNode] = useState<NodeInfo | null>(null);
  const handleCloseManualLive = useCallback(() => setManualLiveNode(null), []);
  const handleManualLiveActiveChange = useCallback((_active: boolean) => {}, []);

  const mountedRef = useRef(true);
  const overviewControllerRef = useRef<AbortController | null>(null);
  const overviewRequestIdRef = useRef(0);
  const detailControllerRef = useRef<AbortController | null>(null);
  const detailRequestIdRef = useRef(0);
  const historyControllerRef = useRef<AbortController | null>(null);
  const historyRequestIdRef = useRef(0);
  const selectedJobIdRef = useRef<string | null>(null);
  const appliedFiltersRef = useRef<JobFilterDraft>(EMPTY_JOB_FILTERS);
  const pollTimerRef = useRef<number | null>(null);
  const detailSectionRef = useRef<HTMLElement | null>(null);
  const pollIntervalRef = useRef<number>(OPS_QUEUE_ACTIVE_POLL_MS);
  const prevActiveIdsKeyRef = useRef<string | null>(null);

  selectedJobIdRef.current = selectedJobId;
  appliedFiltersRef.current = appliedFilters;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      overviewControllerRef.current?.abort();
      detailControllerRef.current?.abort();
      historyControllerRef.current?.abort();
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, []);

  const loadOverview = useCallback(async (options: { silent?: boolean } = {}) => {
    overviewControllerRef.current?.abort();
    const controller = new AbortController();
    overviewControllerRef.current = controller;
    const requestId = ++overviewRequestIdRef.current;

    if (!options.silent && mountedRef.current) {
      setRefreshing(true);
    }

    try {
      const [summaryResult, ...activeResults] = await Promise.allSettled([
        fetchOpsSummary(controller.signal),
        ...OPS_ACTIVE_STATES.map((status) => fetchOpsJobs({ status, limit: 100 }, controller.signal)),
      ]);
      if (!mountedRef.current || !isLatestRequest(requestId, overviewRequestIdRef.current, controller.signal.aborted)) {
        return;
      }

      if (summaryResult.status === "fulfilled") {
        setSummary(summaryResult.value);
        setSummaryError("");
      } else {
        setSummaryError(formatOpsQueueError(summaryResult.reason, "summary"));
      }

      const collected: OpsJob[] = [];
      let activeFailed: unknown = null;
      for (const result of activeResults) {
        if (result.status === "fulfilled") {
          collected.push(...result.value.items);
        } else if (activeFailed === null) {
          activeFailed = result.reason;
        }
      }
      if (activeFailed === null || collected.length > 0) {
        setActiveJobs(sortOpsJobsNewestFirst(mergeUniqueOpsJobs([], collected, "replace")));
      }
      if (activeFailed !== null) {
        setActiveError(formatOpsQueueError(activeFailed, "list"));
      } else {
        setActiveError("");
      }

      if (summaryResult.status === "fulfilled" || activeFailed === null) {
        setLastUpdatedAt(new Date());
      }
      if (mountedRef.current) {
        const nextSummary = summaryResult.status === "fulfilled" ? summaryResult.value : null;
        pollIntervalRef.current = resolveOpsPollIntervalMs(nextSummary, collected.length);
      }
    } finally {
      if (mountedRef.current && requestId === overviewRequestIdRef.current) {
        setSummaryLoading(false);
        setRefreshing(false);
      }
    }
  }, []);

  const loadJobDetail = useCallback(async (jobId: string, options: { silent?: boolean } = {}) => {
    detailControllerRef.current?.abort();
    const controller = new AbortController();
    detailControllerRef.current = controller;
    const requestId = ++detailRequestIdRef.current;

    if (!options.silent && mountedRef.current) {
      setDetailLoading(true);
      setDetailError("");
    }

    try {
      const detail = await fetchOpsJobDetail(jobId, controller.signal);
      if (!mountedRef.current || !isLatestRequest(requestId, detailRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      if (selectedJobIdRef.current === jobId) {
        setSelectedDetail(detail);
        setDetailError("");
      }
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(requestId, detailRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      if (selectedJobIdRef.current === jobId) {
        setDetailError(formatOpsQueueError(err, "detail"));
      }
    } finally {
      if (mountedRef.current && requestId === detailRequestIdRef.current) {
        setDetailLoading(false);
      }
    }
  }, []);

  const loadHistory = useCallback(async (
    filters: JobFilterDraft,
    options: { cursor?: number | null; append?: boolean; silent?: boolean } = {},
  ) => {
    historyControllerRef.current?.abort();
    const controller = new AbortController();
    historyControllerRef.current = controller;
    const requestId = ++historyRequestIdRef.current;

    if (options.append) {
      setHistoryLoadingMore(true);
    } else if (!options.silent) {
      setHistoryLoading(true);
      setHistoryError("");
    }

    try {
      const response = await fetchOpsJobs(
        {
          core_id: filters.core_id,
          kind: filters.kind,
          status: filters.status,
          limit: OPS_DEFAULT_JOB_LIMIT,
          cursor: options.cursor ?? null,
        },
        controller.signal,
      );
      if (!mountedRef.current || !isLatestRequest(requestId, historyRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      setHistoryNextCursor(response.next_cursor ?? null);
      if (options.append) {
        setHistoryJobs((current) => mergeUniqueOpsJobs(current, response.items, "append"));
      } else {
        setHistoryJobs(mergeUniqueOpsJobs([], response.items, "replace"));
      }
      setHistoryError("");
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(requestId, historyRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      setHistoryError(formatOpsQueueError(err, "list"));
    } finally {
      if (mountedRef.current && requestId === historyRequestIdRef.current) {
        setHistoryLoading(false);
        setHistoryLoadingMore(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadHistory(appliedFilters);
  }, [appliedFilters, loadHistory]);

  const activeIdsKey = useMemo(
    () => activeJobs.map((job) => job.id).sort().join(","),
    [activeJobs],
  );

  useEffect(() => {
    if (prevActiveIdsKeyRef.current !== null && prevActiveIdsKeyRef.current !== activeIdsKey) {
      void loadHistory(appliedFiltersRef.current, { silent: true });
    }
    prevActiveIdsKeyRef.current = activeIdsKey;
  }, [activeIdsKey, loadHistory]);

  const pollIntervalMs = useMemo(
    () => resolveOpsPollIntervalMs(summary, activeJobs.length),
    [activeJobs.length, summary],
  );

  useEffect(() => {
    pollIntervalRef.current = pollIntervalMs;
  }, [pollIntervalMs]);

  useEffect(() => {
    let cancelled = false;

    const scheduleNext = () => {
      if (cancelled || !mountedRef.current) return;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
      }
      pollTimerRef.current = window.setTimeout(async () => {
        if (cancelled || !mountedRef.current) return;
        if (document.visibilityState === "visible") {
          const jobs: Promise<void>[] = [loadOverview({ silent: true })];
          const currentSelected = selectedJobIdRef.current;
          if (currentSelected) {
            jobs.push(loadJobDetail(currentSelected, { silent: true }));
          }
          await Promise.allSettled(jobs);
        }
        scheduleNext();
      }, pollIntervalRef.current);
    };

    void loadOverview();
    scheduleNext();

    const handleWake = () => {
      if (document.visibilityState === "visible") {
        void loadOverview({ silent: true });
        if (selectedJobIdRef.current) {
          void loadJobDetail(selectedJobIdRef.current, { silent: true });
        }
      }
    };
    document.addEventListener("visibilitychange", handleWake);
    window.addEventListener("focus", handleWake);

    return () => {
      cancelled = true;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
      document.removeEventListener("visibilitychange", handleWake);
      window.removeEventListener("focus", handleWake);
    };
  }, [loadJobDetail, loadOverview]);

  const handleManualRefresh = useCallback(async () => {
    const tasks: Promise<void>[] = [
      loadOverview(),
      loadHistory(appliedFiltersRef.current, { silent: true }),
    ];
    if (selectedJobIdRef.current) {
      tasks.push(loadJobDetail(selectedJobIdRef.current));
    }
    await Promise.allSettled(tasks);
  }, [loadHistory, loadJobDetail, loadOverview]);

  const selectJob = useCallback((jobId: string, scrollIntoView = false) => {
    const changed = selectedJobIdRef.current !== jobId;
    setSelectedJobId(jobId);
    if (changed) {
      setSelectedDetail(null);
      setDetailError("");
    }
    void loadJobDetail(jobId, { silent: !changed });
    if (scrollIntoView) {
      window.setTimeout(() => {
        detailSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }, 40);
    }
  }, [loadJobDetail]);

  useEffect(() => {
    if (requestedJob?.jobId) {
      selectJob(requestedJob.jobId, true);
    }
  }, [requestedJob?.jobId, requestedJob?.nonce, selectJob]);

  function closeDetail() {
    detailControllerRef.current?.abort();
    setSelectedJobId(null);
    setSelectedDetail(null);
    setDetailError("");
    setDetailLoading(false);
  }

  function openCancelDialog(job: OpsJob) {
    if (!canCancelOpsJob(job)) return;
    setActionError("");
    setDialog({ kind: "cancel", job });
  }

  function openRetryDialog(job: OpsJobDetail) {
    if (!canRetryOpsJob(job)) return;
    setActionError("");
    setDialog({ kind: "retry", job });
  }

  function openRecoverDialog(job: OpsJob, detail: OpsJobDetail | null) {
    const target = detail && detail.id === job.id ? detail : job;
    if (!canRecoverOpsJob(target)) return;
    setRecoverScope("all");
    setActionError("");
    setDialog({ kind: "recover", job, detail: detail && detail.id === job.id ? detail : null });
  }

  function closeDialog() {
    if (actionBusy) return;
    setDialog(null);
    setActionError("");
  }

  async function confirmCancel(job: OpsJob) {
    if (actionBusy) return;
    setActionBusy(true);
    setActionError("");
    try {
      const updated = await cancelOpsJob(job.id);
      if (!mountedRef.current) return;
      setDialog(null);
      if (selectedJobIdRef.current === updated.id) {
        setSelectedDetail(updated);
      }
      setNotice({
        tone: "info",
        text: `已对任务 ${resolveOpsKindLabel(updated.kind)}（${formatShortJobId(updated.id)}）提交安全取消请求，等待在途清理退场。`,
      });
      await Promise.allSettled([
        loadOverview({ silent: true }),
        loadHistory(appliedFiltersRef.current, { silent: true }),
      ]);
      onOpsChanged?.();
    } catch (err) {
      if (mountedRef.current) setActionError(formatOpsQueueError(err, "cancel"));
    } finally {
      if (mountedRef.current) setActionBusy(false);
    }
  }

  async function confirmRetry(job: OpsJobDetail) {
    if (actionBusy) return;
    setActionBusy(true);
    setActionError("");
    try {
      const created = await retryOpsJob(job.id);
      if (!mountedRef.current) return;
      setDialog(null);
      const firstNew = created.jobs[0];
      if (firstNew) {
        setSelectedJobId(firstNew.id);
        setSelectedDetail(null);
        void loadJobDetail(firstNew.id);
      }
      setNotice({
        tone: "success",
        text: `已创建重试批次（${formatShortJobId(created.batch_group_id)}，共 ${created.jobs.length} 个任务）。`,
      });
      await Promise.allSettled([
        loadOverview({ silent: true }),
        loadHistory(appliedFiltersRef.current, { silent: true }),
      ]);
      onOpsChanged?.();
    } catch (err) {
      if (mountedRef.current) setActionError(formatOpsQueueError(err, "retry"));
    } finally {
      if (mountedRef.current) setActionBusy(false);
    }
  }

  async function confirmRecover(job: OpsJob) {
    if (actionBusy) return;
    setActionBusy(true);
    setActionError("");
    try {
      const result = await recoverOpsJob(job.id, { scope: recoverScope });
      if (!mountedRef.current) return;
      setDialog(null);
      if (result.job && selectedJobIdRef.current === result.job.id) {
        setSelectedDetail(result.job);
      }
      const scopeLabel = OPS_RECOVERY_SCOPE_OPTIONS.find((opt) => opt.value === recoverScope)?.label ?? recoverScope;
      if (result.pending_recovery) {
        setNotice({
          tone: "warning",
          text: `恢复操作已执行（范围：${scopeLabel}），但仍有未结清恢复项，请核查现场后重试。`,
        });
      } else {
        setNotice({
          tone: "success",
          text: `现场恢复已完成（范围：${scopeLabel}）。`,
        });
      }
      await Promise.allSettled([
        loadOverview({ silent: true }),
        loadHistory(appliedFiltersRef.current, { silent: true }),
        selectedJobIdRef.current ? loadJobDetail(selectedJobIdRef.current, { silent: true }) : Promise.resolve(),
      ]);
      onOpsChanged?.();
    } catch (err) {
      if (mountedRef.current) setActionError(formatOpsQueueError(err, "recover"));
    } finally {
      if (mountedRef.current) setActionBusy(false);
    }
  }

  function applyFilters(event?: React.FormEvent) {
    event?.preventDefault();
    setAppliedFilters({ ...draftFilters });
  }

  function resetFilters() {
    setDraftFilters(EMPTY_JOB_FILTERS);
    setAppliedFilters(EMPTY_JOB_FILTERS);
  }

  const coreEntries = useMemo(
    () => Object.entries(summary?.cores ?? {}).sort(([a], [b]) => a.localeCompare(b)),
    [summary?.cores],
  );

  const coreOptions = useMemo(() => {
    const names = new Set<string>(coreEntries.map(([id]) => id));
    for (const job of activeJobs) names.add(job.core_id);
    for (const job of historyJobs) names.add(job.core_id);
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [activeJobs, coreEntries, historyJobs]);

  const kindOptions = useMemo(() => {
    const names = new Set<string>(OPS_KNOWN_JOB_KINDS);
    for (const job of activeJobs) names.add(job.kind);
    for (const job of historyJobs) names.add(job.kind);
    return [...names];
  }, [activeJobs, historyJobs]);

  const hasActiveFilters = Boolean(draftFilters.core_id || draftFilters.kind || draftFilters.status);
  const recoveryCount = summary?.recovery_required_jobs ?? activeJobs.filter((j) => j.status === "recovery_required").length;
  const activeCount = summary?.active_jobs ?? activeJobs.length;
  const selectedFromLists = useMemo(() => {
    if (!selectedJobId) return null;
    return activeJobs.find((job) => job.id === selectedJobId)
      ?? historyJobs.find((job) => job.id === selectedJobId)
      ?? null;
  }, [activeJobs, historyJobs, selectedJobId]);
  const handleOpenManualLive = useCallback(async (targetKey: string) => {
    const sep = targetKey.lastIndexOf(":");
    const coreId = sep > 0 ? targetKey.slice(0, sep) : "default";
    const nodeId = sep > 0 ? Number(targetKey.slice(sep + 1)) : 0;
    try {
      const res = await fetchNodes();
      const matched = res.nodes.find((n) => (n.core_id ?? "default") === coreId && (n.node_id ?? n.index) === nodeId);
      if (matched) {
        setManualLiveNode({ ...matched, status: true });
        return;
      }
    } catch {
      // Fall back to minimal placeholder node info so live takeover remains usable.
    }
    setManualLiveNode({
      core_id: coreId,
      node_id: nodeId,
      node_key: targetKey,
      index: nodeId,
      status: true,
      state: "running",
      health: "warning",
      current_action: "等待人工登号接管",
      last_error: null,
      next_screenshot_at: null,
      screenshot_detection_paused_reason: null,
      cooldown_until: null,
      pending_events: 0,
      last_actor_event: null,
      last_actor_event_time: null,
      death_time: null,
      start_times: null,
      last_screen_time: null,
      screenshot_before: null,
      screenshot_now: null,
      screenshot_warn: null,
      times: 0,
      last_end_time: "",
      group_id: null,
      group_name: null,
      plan_id: null,
      plan_name: null,
      name: `节点 ${nodeId}`,
      automation_enabled: false,
      runtime_windows: null,
      current_reboot_count: 0,
      last_reboot_time: null,
      current_run_seconds: 0,
      daily_metrics: {
        day: "",
        index: String(nodeId),
        run_seconds: 0,
        reboot_count: 0,
        launch_count: 0,
        quit_count: 0,
        screenshot_count: 0,
        success_count: 0,
        timeout_count: 0,
        last_screenshot_name: null,
        last_event: null,
        last_event_time: null,
        last_outcome: null,
        last_outcome_time: null,
      },
      current_plan: null,
      attention_level: "warning",
      attention_score: 0,
      attention_reasons: ["等待人工登号接管"],
    });
  }, []);

  const handleManualDecision = useCallback(async (jobId: string, itemId: string, action: ManualDecisionAction) => {
    if (manualDecisionBusyItemId) return;
    setManualDecisionBusyItemId(itemId);
    try {
      await sendOpsManualDecision(jobId, itemId, action);
      if (!mountedRef.current) return;
      const labels: Record<ManualDecisionAction, string> = {
        resume: "已通知继续自动登号",
        mark_succeeded: "已标记人工登号成功，等待优雅关机收尾",
        cancel: "已下发取消指令，等待优雅关机退出",
      };
      setNotice({ tone: "success", text: labels[action] });
      await Promise.all([
        loadOverview({ silent: true }),
        loadJobDetail(jobId, { silent: true }),
      ]);
      onOpsChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "warning", text: err instanceof Error ? err.message : "下发人工接管指令失败" });
    } finally {
      if (mountedRef.current) setManualDecisionBusyItemId(null);
    }
  }, [loadJobDetail, loadOverview, manualDecisionBusyItemId, onOpsChanged]);

  const detailJob: OpsJob | null = selectedDetail ?? selectedFromLists;

  const pollModeLabel = pollIntervalMs <= OPS_QUEUE_ACTIVE_POLL_MS ? "4s 实时" : "12s 空载";

  return (
    <div className="ops-queue">
      {notice && (
        <div className={`ops-notice is-${notice.tone}`} role="status">
          <span>{notice.text}</span>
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

      {/* Section 1: Summary Strip & Dynamic Core Slot / Launch Gate Telemetry */}
      <section className="ops-section" aria-labelledby="ops-queue-summary-heading">
        <div className="ops-summary-strip">
          <div className="ops-summary-lead">
            <h2 id="ops-queue-summary-heading" className="ops-section-title">任务队列</h2>
            <div className="ops-summary-metrics tabular-nums">
              <span>
                活跃任务 <strong className={activeCount > 0 ? "is-accent" : ""}>{activeCount}</strong>
              </span>
              <span>
                需恢复任务 <strong className={recoveryCount > 0 ? "is-alert" : ""}>{recoveryCount}</strong>
              </span>
              <span>
                轮询周期 <strong className="mono">{pollModeLabel}</strong>
              </span>
            </div>
          </div>
          <div className="ops-summary-actions">
            {lastUpdatedAt && (
              <span className="ops-updated-at mono">
                更新于 {lastUpdatedAt.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })}
              </span>
            )}
            <button
              className={`secondary-button ops-compact-btn ${refreshing ? "is-refreshing" : ""}`.trim()}
              type="button"
              onClick={() => void handleManualRefresh()}
              disabled={refreshing}
            >
              <RefreshCw size={14} aria-hidden="true" />
              <span>刷新队列</span>
            </button>
          </div>
        </div>

        {summaryError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>水位与队列汇总读取失败：{summaryError}</span>
          </div>
        )}

        {summaryLoading && !summary ? (
          <div className="ops-skeleton-rows" aria-label="正在加载槽位水位">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : coreEntries.length === 0 ? (
          <div className="ops-group-empty">暂无已配置的 Core 节点。</div>
        ) : (
          <div className="ops-core-telemetry-list" role="region" aria-label="各 Core 实时槽位水位与 Launch Gate">
            {coreEntries.map(([coreId, core]) => (
              <CoreSlotTelemetryRow key={coreId} coreId={coreId} core={core} />
            ))}
          </div>
        )}
      </section>

      {/* Section 2: Active Maintenance Jobs */}
      <section className="ops-section ops-queue-section" aria-labelledby="ops-active-jobs-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h2 id="ops-active-jobs-heading" className="ops-section-title">活跃维护任务</h2>
            <span className="ops-cursor-hint tabular-nums">{activeJobs.length} 项</span>
          </div>
        </div>

        {activeError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>活跃任务读取失败：{activeError}</span>
          </div>
        )}

        {summaryLoading && activeJobs.length === 0 ? (
          <div className="ops-skeleton-rows" aria-label="正在加载活跃任务">
            <div className="ops-skeleton-line" />
          </div>
        ) : activeJobs.length === 0 ? (
          <div className="ops-empty-state ops-empty-compact">
            <p>当前没有排队、执行中或待恢复的维护任务。</p>
          </div>
        ) : (
          <div className="ops-active-grid">
            {activeJobs.map((job) => {
              const stateMeta = resolveOpsStateMeta(job.status);
              const modeMeta = resolveOpsModeMeta(job.mode);
              const isSelected = selectedJobId === job.id;
              const canCancel = canCancelOpsJob(job);
              const canRecover = canRecoverOpsJob(job);

              return (
                <article
                  key={job.id}
                  className={`ops-job-item ${isSelected ? "is-selected" : ""} ${job.status === "recovery_required" ? "is-recovery" : ""}`.trim()}
                >
                  <div className="ops-job-item-head">
                    <div className="ops-job-item-title">
                      <span className={`ops-state-chip ${stateMeta.className}`}>
                        <span className={`sq ${stateMeta.squareTone}`} aria-hidden="true" />
                        <span>{stateMeta.label}</span>
                      </span>
                      <strong>{resolveOpsKindLabel(job.kind)}</strong>
                    </div>
                    <span className={`ops-mode-chip ${modeMeta.className}`}>{modeMeta.label}</span>
                  </div>

                  <div className="ops-job-item-meta tabular-nums">
                    <span className="mono">{job.core_id}</span>
                    <span>{resolveOpsSourceLabel(job.source)}</span>
                    <span className="mono" title={job.id}>{formatShortJobId(job.id)}</span>
                    {job.cancel_requested && (
                      <span className="ops-cancel-pending">取消请求中</span>
                    )}
                  </div>

                  <div className="ops-job-item-times mono">
                    <span>创建 {formatOpsCompactTimestamp(job.created_at)}</span>
                    <span>
                      已耗时{" "}
                      <OpsElapsedDuration
                        startAt={job.started_at ?? job.created_at}
                        endAt={job.finished_at}
                        running={job.status === "running"}
                      />
                    </span>
                  </div>

                  <div className="ops-job-item-actions">
                    <button
                      className={isSelected ? "dark-button ops-row-btn" : "secondary-button ops-row-btn"}
                      type="button"
                      onClick={() => selectJob(job.id, true)}
                    >
                      {isSelected ? "正在查看" : "查看明细"}
                    </button>
                    {canRecover && (
                      <button
                        className="primary-button ops-row-btn"
                        type="button"
                        onClick={() => openRecoverDialog(job, selectedDetail)}
                      >
                        <ShieldAlert size={13} aria-hidden="true" />
                        <span>现场恢复</span>
                      </button>
                    )}
                    {isOpsStateActive(job.status) && (
                      <button
                        className="danger-button ops-row-btn"
                        type="button"
                        disabled={!canCancel}
                        title={job.cancel_requested ? "已提交安全取消请求，等待在途清理退场" : "标记安全取消"}
                        onClick={() => openCancelDialog(job)}
                      >
                        <Square size={11} aria-hidden="true" />
                        <span>{job.cancel_requested ? "取消请求中" : "安全取消"}</span>
                      </button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* Section 3: Selected Job Detail Panel */}
      {selectedJobId && (
        <section
          ref={detailSectionRef}
          className="ops-section ops-queue-section ops-detail-section"
          aria-labelledby="ops-job-detail-heading"
        >
          <div className="ops-detail-header">
            <div className="ops-detail-title-block">
              <div className="ops-detail-title-row">
                <h2 id="ops-job-detail-heading" className="ops-section-title">
                  {detailJob ? `${resolveOpsKindLabel(detailJob.kind)} · 逐节点明细` : "任务明细"}
                </h2>
                {detailJob && (
                  <>
                    <OpsStateBadge state={detailJob.status} />
                    <span className={`ops-mode-chip ${resolveOpsModeMeta(detailJob.mode).className}`}>
                      {resolveOpsModeMeta(detailJob.mode).label}
                    </span>
                    {detailJob.cancel_requested && isOpsStateActive(detailJob.status) && (
                      <span className="ops-cancel-pending">取消请求中</span>
                    )}
                  </>
                )}
              </div>
              {detailJob && (
                <div className="ops-detail-meta mono">
                  <span>ID {detailJob.id}</span>
                  <span>Core {detailJob.core_id}</span>
                  <span>来源 {resolveOpsSourceLabel(detailJob.source)}</span>
                  <span title={formatOpsTimestamp(detailJob.created_at)}>
                    创建 {formatOpsCompactTimestamp(detailJob.created_at)}
                  </span>
                  <span>
                    耗时{" "}
                    <OpsElapsedDuration
                      startAt={detailJob.started_at ?? detailJob.created_at}
                      endAt={detailJob.finished_at}
                      running={detailJob.status === "running"}
                    />
                  </span>
                </div>
              )}
            </div>

            <div className="ops-detail-actions">
              {selectedDetail && typeof selectedDetail.params?._prefetch_job_id === "string" && selectedDetail.params._prefetch_job_id && (
                <button
                  className="secondary-button ops-compact-btn"
                  type="button"
                  onClick={() => selectJob(String(selectedDetail.params._prefetch_job_id), true)}
                >
                  <span>查看预拉任务</span>
                </button>
              )}
              {detailJob && canRecoverOpsJob(selectedDetail ?? detailJob) && (
                <button
                  className="primary-button ops-compact-btn"
                  type="button"
                  onClick={() => openRecoverDialog(detailJob, selectedDetail)}
                >
                  <ShieldAlert size={13} aria-hidden="true" />
                  <span>现场恢复</span>
                </button>
              )}
              {selectedDetail && canRetryOpsJob(selectedDetail) && (
                <button
                  className="secondary-button ops-compact-btn"
                  type="button"
                  onClick={() => openRetryDialog(selectedDetail)}
                >
                  <RotateCw size={13} aria-hidden="true" />
                  <span>重试失败项</span>
                </button>
              )}
              {detailJob && isOpsStateActive(detailJob.status) && (
                <button
                  className="danger-button ops-compact-btn"
                  type="button"
                  disabled={!canCancelOpsJob(detailJob)}
                  title={detailJob.cancel_requested ? "已提交安全取消请求，等待在途清理退场" : "标记安全取消"}
                  onClick={() => openCancelDialog(detailJob)}
                >
                  <Square size={11} aria-hidden="true" />
                  <span>{detailJob.cancel_requested ? "取消请求中" : "安全取消"}</span>
                </button>
              )}
              <button
                className="ghost-button ops-icon-close"
                type="button"
                title="关闭任务明细"
                aria-label="关闭任务明细"
                onClick={closeDetail}
              >
                <X size={15} aria-hidden="true" />
              </button>
            </div>
          </div>

          {detailError && (
            <div className="ops-inline-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>明细加载失败：{detailError}</span>
              <button
                className="secondary-button ops-inline-retry"
                type="button"
                onClick={() => void loadJobDetail(selectedJobId)}
              >
                重试
              </button>
            </div>
          )}

          {detailLoading && !selectedDetail ? (
            <div className="ops-skeleton-rows" aria-label="正在加载任务明细">
              <div className="ops-skeleton-line" />
              <div className="ops-skeleton-line" />
            </div>
          ) : selectedDetail ? (
            selectedDetail.items.length === 0 ? (
              <div className="ops-empty-state ops-empty-compact">
                <p>该任务暂无执行项记录。</p>
              </div>
            ) : (
              <div className="ops-detail-table" role="table" aria-label="逐节点进度明细">
                <div className="ops-detail-head" role="row">
                  <span role="columnheader">目标</span>
                  <span role="columnheader">状态</span>
                  <span role="columnheader">阶段</span>
                  <span role="columnheader">等待原因</span>
                  <span role="columnheader">尝试</span>
                  <span role="columnheader">耗时</span>
                  <span role="columnheader">错误码 / 错误信息</span>
                </div>
                {selectedDetail.items.map((item) => {
                  const waitText = resolveOpsWaitReasonLabel(item.wait_reason);
                  const isReconciling = item.wait_reason === "awaiting_reconciliation";
                  const errorCodeLabel = item.error_code ? resolveOpsErrorCodeLabel(item.error_code) : "";
                  const formattedCode = item.error_code
                    ? (errorCodeLabel && errorCodeLabel !== item.error_code
                        ? `${errorCodeLabel} (${item.error_code})`
                        : item.error_code)
                    : "";
                  const errorSummary = formattedCode || item.error_message
                    ? [formattedCode, item.error_message].filter(Boolean).join(" — ")
                    : "—";
                  const isRunningAccountLogin = selectedDetail.kind === "account_login" && item.state === "running";
                  const hasStructuredResult = isRunningAccountLogin || (
                    selectedDetail.kind === "artifact_prefetch"
                    || selectedDetail.kind === "apk_install"
                    || selectedDetail.kind === "executor_script_push"
                    || selectedDetail.kind === "account_login"
                    || selectedDetail.kind === "disk_audit"
                    || selectedDetail.kind === "disk_compact"
                    || selectedDetail.kind === "disk_backup_cleanup"
                  ) && item.result !== null;
                  const targetDisplay = (
                    selectedDetail.kind === "disk_audit"
                    || selectedDetail.kind === "disk_compact"
                    || selectedDetail.kind === "disk_backup_cleanup"
                  )
                    ? resolveDiskTargetDisplay(item.target_key, selectedDetail.params)
                    : { primary: item.target_key, secondary: "" };
                  return (
                    <React.Fragment key={item.id}>
                      <div className={`ops-detail-row ${hasStructuredResult ? "has-result" : ""}`.trim()} role="row">
                        <span className="ops-detail-cell ops-detail-target mono" role="cell" data-label="目标" title={item.target_key}>
                          <strong>{targetDisplay.primary}</strong>
                          {targetDisplay.secondary && (
                            <span className="ops-detail-target-sub">{targetDisplay.secondary}</span>
                          )}
                          {item.cancel_requested && isOpsStateActive(item.state) && (
                            <span className="ops-cancel-pending">取消中</span>
                          )}
                        </span>
                        <span className="ops-detail-cell" role="cell" data-label="状态">
                          <OpsStateBadge state={item.state} />
                        </span>
                        <span className="ops-detail-cell" role="cell" data-label="阶段" title={item.phase}>
                          {resolveOpsPhaseLabel(item.phase)}
                        </span>
                        <span
                          className={`ops-detail-cell ops-detail-wait ${isReconciling ? "is-reconciling" : ""}`.trim()}
                          role="cell"
                          data-label="等待"
                          title={item.wait_reason ?? undefined}
                        >
                          {waitText}
                        </span>
                        <span className="ops-detail-cell mono" role="cell" data-label="尝试">
                          #{item.attempt}
                        </span>
                        <span className="ops-detail-cell mono" role="cell" data-label="耗时">
                          <OpsElapsedDuration
                            startAt={item.started_at}
                            endAt={item.finished_at}
                            running={item.state === "running"}
                          />
                        </span>
                        <span
                          className={`ops-detail-cell ops-detail-error ${formattedCode || item.error_message ? "has-error" : ""}`.trim()}
                          role="cell"
                          data-label="错误"
                        >
                          {errorSummary}
                        </span>
                      </div>
                      {hasStructuredResult && (
                        <OpsItemResultPanel
                          kind={selectedDetail.kind}
                          item={item}
                          jobId={selectedDetail.id}
                          manualBusy={manualDecisionBusyItemId === item.id}
                          onOpenManualLive={() => void handleOpenManualLive(item.target_key)}
                          onManualDecision={(action) => void handleManualDecision(selectedDetail.id, item.id, action)}
                        />
                      )}
                    </React.Fragment>
                  );
                })}
              </div>
            )
          ) : null}
        </section>
      )}

      {/* Section 4: History Jobs List with Filters & Cursor Pagination */}
      <section className="ops-section ops-queue-section" aria-labelledby="ops-history-jobs-heading">
        <div className="ops-logs-header">
          <div className="ops-logs-title-group">
            <h2 id="ops-history-jobs-heading" className="ops-section-title">历史任务记录</h2>
          </div>
        </div>

        <form className="ops-filter-bar ops-queue-filter-bar" onSubmit={applyFilters}>
          <label className="ops-filter-field">
            <span>Core</span>
            <select
              className="ops-select"
              value={draftFilters.core_id}
              onChange={(event) => setDraftFilters((current) => ({ ...current, core_id: event.target.value }))}
            >
              <option value="">全部</option>
              {coreOptions.map((coreId) => (
                <option key={coreId} value={coreId}>{coreId}</option>
              ))}
            </select>
          </label>
          <label className="ops-filter-field">
            <span>类型</span>
            <select
              className="ops-select"
              value={draftFilters.kind}
              onChange={(event) => setDraftFilters((current) => ({ ...current, kind: event.target.value }))}
            >
              <option value="">全部</option>
              {kindOptions.map((kind) => (
                <option key={kind} value={kind}>{resolveOpsKindLabel(kind)}</option>
              ))}
            </select>
          </label>
          <label className="ops-filter-field">
            <span>状态</span>
            <select
              className="ops-select"
              value={draftFilters.status}
              onChange={(event) => setDraftFilters((current) => ({ ...current, status: event.target.value as OpsState | "" }))}
            >
              <option value="">全部</option>
              {OPS_ALL_STATES.map((status) => (
                <option key={status} value={status}>{resolveOpsStateMeta(status).label}</option>
              ))}
            </select>
          </label>
          <div className="ops-filter-controls">
            <button className="dark-button ops-compact-btn" type="submit" disabled={historyLoading}>
              查询
            </button>
            <button
              className="ghost-button ops-compact-btn"
              type="button"
              onClick={resetFilters}
              disabled={!hasActiveFilters && !historyError}
            >
              <RotateCcw size={13} aria-hidden="true" />
              <span>重置</span>
            </button>
          </div>
        </form>

        {historyError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{historyError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadHistory(appliedFilters)}
            >
              重试
            </button>
          </div>
        )}

        {historyLoading ? (
          <div className="ops-skeleton-rows" aria-label="正在加载历史任务">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : historyJobs.length === 0 ? (
          <div className="ops-empty-state">
            <p>{hasActiveFilters ? "当前筛选条件下暂无维护任务。" : "暂无维护任务记录。"}</p>
            {hasActiveFilters && (
              <button className="secondary-button ops-compact-btn" type="button" onClick={resetFilters}>
                重置筛选
              </button>
            )}
          </div>
        ) : (
          <div className="ops-history-table" role="region" aria-label="历史维护任务列表">
            <div className="ops-history-head" aria-hidden="true">
              <span>任务</span>
              <span>状态</span>
              <span>模式</span>
              <span>Core</span>
              <span>来源</span>
              <span>创建时间</span>
              <span>耗时</span>
              <span>明细</span>
            </div>
            {historyJobs.map((job) => {
              const isSelected = selectedJobId === job.id;
              const modeMeta = resolveOpsModeMeta(job.mode);
              return (
                <button
                  key={job.id}
                  type="button"
                  aria-current={isSelected ? "true" : undefined}
                  className={`ops-history-row ${isSelected ? "is-selected" : ""}`.trim()}
                  onClick={() => selectJob(job.id, true)}
                >
                  <span className="ops-history-cell ops-history-name">
                    <strong>{resolveOpsKindLabel(job.kind)}</strong>
                    <span className="mono">{formatShortJobId(job.id)}</span>
                  </span>
                  <span className="ops-history-cell" data-label="状态">
                    <OpsStateBadge state={job.status} />
                  </span>
                  <span className="ops-history-cell" data-label="模式">
                    <span className={`ops-mode-chip ${modeMeta.className}`}>{modeMeta.label}</span>
                  </span>
                  <span className="ops-history-cell mono" data-label="Core">
                    {job.core_id}
                  </span>
                  <span className="ops-history-cell" data-label="来源">
                    {resolveOpsSourceLabel(job.source)}
                  </span>
                  <span className="ops-history-cell mono" data-label="创建" title={formatOpsTimestamp(job.created_at)}>
                    {formatOpsCompactTimestamp(job.created_at)}
                  </span>
                  <span className="ops-history-cell mono" data-label="耗时">
                    <OpsElapsedDuration
                      startAt={job.started_at ?? job.created_at}
                      endAt={job.finished_at}
                      running={job.status === "running"}
                    />
                  </span>
                  <span className="ops-history-cell ops-history-action">
                    <span className={`ops-row-link ${isSelected ? "is-selected" : ""}`.trim()}>
                      {isSelected ? "已选中" : "查看"}
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        )}

        {!historyLoading && historyJobs.length > 0 && (
          <div className="ops-logs-footer">
            <span className="ops-logs-count tabular-nums">已显示 {historyJobs.length} 条任务</span>
            {historyNextCursor !== null && (
              <button
                className="secondary-button ops-compact-btn"
                type="button"
                disabled={historyLoadingMore}
                onClick={() => void loadHistory(appliedFilters, { cursor: historyNextCursor, append: true })}
              >
                {historyLoadingMore ? "加载中..." : "加载更多"}
              </button>
            )}
          </div>
        )}
      </section>

      {/* In-app Confirmation Modal: Safe Cancel */}
      {dialog?.kind === "cancel" && (
        <ModalShell className="small" onClose={closeDialog}>
          <div className="modal-header">
            <div>
              <h2>确认安全取消任务</h2>
              <p className="mono">{resolveOpsKindLabel(dialog.job.kind)} / {dialog.job.core_id} / {formatShortJobId(dialog.job.id)}</p>
            </div>
          </div>
          <div className="ops-restart-impact">
            <p>不会强杀设备，仅标记安全取消并等待在途清理退场。</p>
          </div>
          {actionError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{actionError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              data-modal-focus
              disabled={actionBusy}
              onClick={closeDialog}
            >
              取消
            </button>
            <button
              className="danger-button"
              type="button"
              disabled={actionBusy}
              onClick={() => void confirmCancel(dialog.job)}
            >
              {actionBusy ? "提交中..." : "确认安全取消"}
            </button>
          </div>
        </ModalShell>
      )}

      {/* In-app Confirmation Modal: Retry Failed/Cancelled Items */}
      {dialog?.kind === "retry" && (
        <ModalShell className="small" onClose={closeDialog}>
          <div className="modal-header">
            <div>
              <h2>确认重试失败项</h2>
              <p className="mono">{resolveOpsKindLabel(dialog.job.kind)} / {dialog.job.core_id} / {formatShortJobId(dialog.job.id)}</p>
            </div>
          </div>
          <div className="ops-restart-impact">
            <p>
              将为 <strong>{countRetryableOpsItems(dialog.job)}</strong> 个失败或已取消目标创建新维护批次，原任务记录将保留审计。
            </p>
          </div>
          {actionError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{actionError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              data-modal-focus
              disabled={actionBusy}
              onClick={closeDialog}
            >
              取消
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={actionBusy}
              onClick={() => void confirmRetry(dialog.job)}
            >
              <RotateCw size={14} aria-hidden="true" />
              <span>{actionBusy ? "创建中..." : "确认重试"}</span>
            </button>
          </div>
        </ModalShell>
      )}

      {/* In-app Confirmation Modal: Field Recovery with Scope Picker */}
      {dialog?.kind === "recover" && (
        <ModalShell className="small" onClose={closeDialog}>
          <form
            onSubmit={(event) => {
              event.preventDefault();
              void confirmRecover(dialog.job);
            }}
          >
            <div className="modal-header">
              <div>
                <h2>执行现场恢复</h2>
                <p className="mono">{dialog.job.core_id} / {formatShortJobId(dialog.job.id)}</p>
              </div>
            </div>
            <fieldset className="ops-recover-fieldset" disabled={actionBusy}>
              <legend>恢复范围</legend>
              {OPS_RECOVERY_SCOPE_OPTIONS.map((option) => (
                <label
                  key={option.value}
                  className={`ops-recover-option ${recoverScope === option.value ? "is-selected" : ""}`.trim()}
                >
                  <input
                    type="radio"
                    name="ops-recover-scope"
                    value={option.value}
                    checked={recoverScope === option.value}
                    onChange={() => setRecoverScope(option.value)}
                  />
                  <span className="ops-recover-option-body">
                    <strong>{option.label}</strong>
                    <span>{option.description}</span>
                  </span>
                </label>
              ))}
            </fieldset>
            {actionError && (
              <div className="ops-inline-error ops-modal-error" role="alert">
                <AlertTriangle size={15} aria-hidden="true" />
                <span>{actionError}</span>
              </div>
            )}
            <div className="button-row confirm-actions">
              <button
                className="secondary-button"
                type="button"
                data-modal-focus
                disabled={actionBusy}
                onClick={closeDialog}
              >
                取消
              </button>
              <button
                className="primary-button"
                type="submit"
                disabled={actionBusy}
              >
                <ShieldAlert size={14} aria-hidden="true" />
                <span>{actionBusy ? "恢复中..." : "开始恢复"}</span>
              </button>
            </div>
          </form>
        </ModalShell>
      )}
      {manualLiveNode && (
        <LivePreviewLightbox
          node={manualLiveNode}
          onClose={handleCloseManualLive}
          onActiveChange={handleManualLiveActiveChange}
        />
      )}
    </div>
  );
}

function CoreSlotTelemetryRow({ coreId, core }: { coreId: string; core: OpsCoreSummary }) {
  const slot = formatCoreSlotTelemetry(core);
  const gate = resolveOpsLaunchGateMeta(core.launch_gate);

  return (
    <div className="ops-core-row">
      <div className="ops-core-identity">
        <span className="ops-group-name mono">{coreId}</span>
        <span className={`ops-online-chip ${core.online ? "is-online" : "is-offline"}`}>
          <span className={`sq ${core.online ? "green" : "red"}`} aria-hidden="true" />
          <span>{core.online ? "在线" : "离线"}</span>
        </span>
      </div>

      <div className="ops-slot-telemetry">
        <div className="ops-slot-readout tabular-nums">
          <span className={slot.trusted ? "ops-slot-main" : "ops-slot-untrusted"}>
            {!slot.trusted && <AlertTriangle size={13} aria-hidden="true" />}
            <span>{slot.label}</span>
          </span>
          <span className="ops-slot-meta mono">
            {slot.kLabel}
            {slot.trusted && !slot.extraSlotActive ? ` · 空闲 ${slot.freeCount}` : ""}
          </span>
        </div>

        <div
          className={`ops-slot-gauge ${slot.trusted ? "" : "is-untrusted"} ${slot.extraSlotActive ? "has-extra" : ""}`.trim()}
          role="img"
          aria-label={slot.trusted ? `${coreId} 槽位水位：${slot.label}，${slot.kLabel}` : `${coreId} 采样未就绪，暂缓放槽`}
        >
          <div className="ops-slot-track">
            {slot.trusted && slot.regularPct > 0 && (
              <span
                className="ops-slot-seg is-regular"
                style={{ width: `${slot.regularPct}%` }}
              />
            )}
            {slot.trusted && slot.maintenancePct > 0 && (
              <span
                className="ops-slot-seg is-maintenance"
                style={{ width: `${slot.maintenancePct}%` }}
              />
            )}
          </div>
          {slot.extraSlotActive && (
            <span
              className={`ops-slot-extra ${slot.extraSlotOccupied ? "is-active" : ""}`.trim()}
              title="满槽 +1 专用维护槽已激活"
            >
              +1
            </span>
          )}
        </div>
      </div>

      <div className="ops-gate-cell">
        <span className={`ops-gate-chip ${gate.className}`} title={gate.description}>
          <span className={`sq ${gate.squareTone}`} aria-hidden="true" />
          <span className="mono ops-gate-code">{core.launch_gate}</span>
        </span>
        <span className="ops-gate-desc">{gate.label}</span>
      </div>
    </div>
  );
}

function OpsStateBadge({ state }: { state: OpsState }) {
  const meta = resolveOpsStateMeta(state);
  return (
    <span className={`ops-state-chip ${meta.className}`}>
      <span className={`sq ${meta.squareTone}`} aria-hidden="true" />
      <span>{meta.label}</span>
    </span>
  );
}

function OpsElapsedDuration({
  startAt,
  endAt,
  running,
}: {
  startAt: string | null | undefined;
  endAt: string | null | undefined;
  running: boolean;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (!running || endAt) return undefined;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [endAt, running]);

  return <>{formatOpsDuration(startAt, endAt, nowMs)}</>;
}

const OpsItemResultPanel = React.memo(function OpsItemResultPanel({
  kind,
  item,
  jobId,
  manualBusy,
  onOpenManualLive,
  onManualDecision,
}: {
  kind: string;
  item: OpsJobItem;
  jobId?: string;
  manualBusy?: boolean;
  onOpenManualLive?: () => void;
  onManualDecision?: (action: ManualDecisionAction) => void;
}) {
  if (kind === "account_login" && (item.state === "running" || (item.result && typeof item.result === "object"))) {
    const detail = item.result && typeof item.result === "object"
      ? (item.result as Record<string, unknown>)
      : {};
    const isRunning = item.state === "running";
    const waitingManual = isRunning && item.phase === "waiting_manual";
    const hasTemplateMeta = typeof detail.template_name === "string" || detail.template_id !== undefined;
    const templateName = typeof detail.template_name === "string"
      ? detail.template_name
      : detail.template_id !== undefined
        ? String(detail.template_id)
        : "—";
    const stepName = typeof detail.step_name === "string" ? detail.step_name : "";
    const matchedGuard = typeof detail.matched_guard === "string" ? detail.matched_guard : "";
    const manualPrompt = typeof detail.manual_prompt === "string" ? detail.manual_prompt : "";
    const gamePackage = typeof detail.game_package === "string" ? detail.game_package : "";
    const completedSteps = Array.isArray(detail.completed_steps) ? detail.completed_steps.length : null;
    const interventions = typeof detail.manual_interventions === "number" ? detail.manual_interventions : 0;
    const showGrid = hasTemplateMeta || Boolean(stepName) || Boolean(gamePackage) || completedSteps !== null;

    return (
      <div
        className={`ops-item-result-panel${waitingManual ? " lt-manual-takeover-panel" : ""}`}
        aria-label={`${item.target_key} 自动登号详情`}
        data-job-id={jobId}
      >
        {waitingManual ? (
          <div className="lt-manual-banner" role="alert">
            <div className="lt-manual-banner-copy">
              <strong>等待人工直播接管{matchedGuard ? ` · ${matchedGuard}` : ""}</strong>
              <p>{manualPrompt || "自动登号检测到需要人工干预的画面，请打开实时直播窗完成操作。"}</p>
            </div>
            <div className="lt-manual-banner-actions">
              <button
                type="button"
                className="primary-button sc-mini-btn"
                onClick={onOpenManualLive}
              >
                <Radio size={13} aria-hidden="true" />
                <span>打开实时直播接管</span>
              </button>
              <button
                type="button"
                className="secondary-button sc-mini-btn"
                disabled={manualBusy}
                onClick={() => onManualDecision?.("resume")}
              >
                <Play size={12} aria-hidden="true" />
                <span>处理完成，继续执行</span>
              </button>
              <button
                type="button"
                className="secondary-button sc-mini-btn"
                disabled={manualBusy}
                onClick={() => onManualDecision?.("mark_succeeded")}
              >
                <CheckCircle2 size={12} aria-hidden="true" />
                <span>已手动进游戏，标记成功</span>
              </button>
              <button
                type="button"
                className="danger-button sc-mini-btn"
                disabled={manualBusy}
                onClick={() => onManualDecision?.("cancel")}
              >
                <Square size={11} aria-hidden="true" />
                <span>取消登号</span>
              </button>
            </div>
          </div>
        ) : isRunning ? (
          <div className="lt-live-watch-bar" role="status">
            <div className="lt-live-watch-meta">
              <span className="sq orange is-pulsing" aria-hidden="true" />
              <span className="lt-live-watch-text">
                自动登号 · {resolveOpsPhaseLabel(item.phase)}
              </span>
              <span className="lt-live-watch-hint">只读围观</span>
            </div>
            <button
              type="button"
              className="secondary-button sc-mini-btn lt-live-watch-btn"
              onClick={onOpenManualLive}
            >
              <Radio size={13} aria-hidden="true" />
              <span>直播围观</span>
            </button>
          </div>
        ) : null}
        {showGrid && (
          <div className="ops-item-result-grid tabular-nums">
            <div className="ops-item-result-kv">
              <span>登号模板</span>
              <span>{templateName}</span>
            </div>
            {stepName && (
              <div className="ops-item-result-kv">
                <span>当前步骤</span>
                <span>{stepName}</span>
              </div>
            )}
            {gamePackage && (
              <div className="ops-item-result-kv">
                <span>目标游戏包</span>
                <span className="mono">{gamePackage}</span>
              </div>
            )}
            {completedSteps !== null && (
              <div className="ops-item-result-kv">
                <span>已完成步骤 / 人工接管</span>
                <span className="mono">{completedSteps} 步 · {interventions} 次人工接管</span>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  if (kind === "artifact_prefetch") {
    const parsed = parseArtifactPrefetchResult(item.result);
    if (!parsed) return null;
    return (
      <div className="ops-item-result-panel" aria-label={`${item.target_key} 预拉缓存回执`}>
        <div className="ops-item-result-grid tabular-nums">
          <div className="ops-item-result-kv">
            <span>缓存状态</span>
            <span className={`ops-state-chip ${parsed.cache_hit ? "is-succeeded" : "is-running"}`}>
              <span className={`sq ${parsed.cache_hit ? "green" : "orange"}`} aria-hidden="true" />
              <span>{parsed.cache_hit ? "命中本地缓存" : "已流式拉取入缓存"}</span>
            </span>
          </div>
          <div className="ops-item-result-kv">
            <span>校验 SHA-256</span>
            <span className="mono" title={parsed.sha256}>{formatShortSha256(parsed.sha256, 16)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>文件体积</span>
            <span className="mono">{formatArtifactSize(parsed.size_bytes)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>物料 ID</span>
            <span className="mono">{formatShortJobId(parsed.artifact_id)}</span>
          </div>
        </div>
      </div>
    );
  }

  if (kind === "apk_install") {
    const parsed = parseApkInstallResult(item.result);
    if (!parsed) return null;
    const permEntries = Object.entries(parsed.permissions);
    const rootMeta = parsed.root ? resolveAppSuGrantStatusMeta(parsed.root.app_su_grant_status) : null;

    return (
      <div className="ops-item-result-panel" aria-label={`${item.target_key} APK 安装回执`}>
        <div className="ops-item-result-grid tabular-nums">
          <div className="ops-item-result-kv">
            <span>安装版本</span>
            <span className="mono">
              {parsed.package_name} · {parsed.version_name} ({parsed.version_code})
              {parsed.reinstalled ? " · 同版本重装" : ""}
            </span>
          </div>
          <div className="ops-item-result-kv">
            <span>客机环境</span>
            <span className="mono">API {parsed.device_api} · {parsed.device_abis.join("/") || "noarch"}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>签名摘要</span>
            <span className="mono" title={parsed.signing_certificate_digest}>
              {formatShortSha256(parsed.signing_certificate_digest, 14)}
            </span>
          </div>
          <div className="ops-item-result-kv">
            <span>物料摘要</span>
            <span className="mono" title={parsed.sha256}>{formatShortSha256(parsed.sha256, 12)}</span>
          </div>
        </div>

        <div className="ops-item-result-block">
          <div className="ops-item-result-subtitle">基础权限核验</div>
          {permEntries.length === 0 ? (
            <span className="ops-readonly-mark">本次未请求授予基础权限。</span>
          ) : (
            <div className="ops-perm-list">
              {permEntries.map(([name, entry]) => {
                const meta = resolveApkPermissionStatusMeta(entry.status);
                return (
                  <div className="ops-perm-row" key={name}>
                    <span className="mono ops-perm-name">{name}</span>
                    <span className={`ops-state-chip ${meta.className}`}>
                      <span className={`sq ${meta.squareTone}`} aria-hidden="true" />
                      <span>{meta.label}</span>
                    </span>
                    {entry.message && <span className="ops-perm-msg">{entry.message}</span>}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {parsed.root && rootMeta && (
          <div className="ops-item-result-block">
            <div className="ops-item-result-subtitle">ROOT 四态核验</div>
            <div className="ops-root-state-grid">
              <div className="ops-item-result-kv">
                <span>实例级 rootMode</span>
                <span className="mono">{parsed.root.instance_root_mode ? "已开启 (true)" : "未开启 (false)"}</span>
              </div>
              <div className="ops-item-result-kv">
                <span>ADB 维护通道</span>
                <span className="mono">{parsed.root.adb_root_uid0 ? "uid=0 (Root)" : "非 Root"}</span>
              </div>
              <div className="ops-item-result-kv">
                <span>应用级 SU 授权</span>
                <span className={`ops-state-chip ${rootMeta.className}`}>
                  <span className={`sq ${rootMeta.squareTone}`} aria-hidden="true" />
                  <span>{rootMeta.label}</span>
                </span>
              </div>
              <div className="ops-item-result-kv">
                <span>XX_Executor 记忆偏好</span>
                <span className="mono">{parsed.root.executor_preferred_backend ?? "未观察到"}</span>
              </div>
            </div>
            {(parsed.root.auto_grant_attempted || parsed.root.auto_grant_outcome) && (
              <div className="ops-root-auto-grant">
                <div className="ops-root-auto-grant-row">
                  <span className="ops-root-auto-grant-label">
                    {parsed.root.auto_grant_attempted ? "自动授权结果" : "自动授权（未进入流程）"}
                  </span>
                  {(() => {
                    const outcomeMeta = parsed.root.auto_grant_outcome
                      ? resolveAutoGrantOutcomeMeta(parsed.root.auto_grant_outcome)
                      : null;
                    return outcomeMeta ? (
                      <>
                        <span className={`ops-state-chip ${outcomeMeta.className}`}>
                          <span className={`sq ${outcomeMeta.squareTone}`} aria-hidden="true" />
                          <span>{outcomeMeta.label}</span>
                        </span>
                        <span className="ops-preview-code mono">({parsed.root.auto_grant_outcome})</span>
                      </>
                    ) : (
                      <span className="ops-readonly-mark">已进入流程，无返回结果码</span>
                    );
                  })()}
                </div>
                {parsed.root.auto_grant_detail && (
                  <div className="ops-root-auto-grant-detail">{parsed.root.auto_grant_detail}</div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  if (kind === "executor_script_push") {
    const parsed = parseExecutorScriptPushResult(item.result);
    if (!parsed) return null;
    return (
      <div className="ops-item-result-panel" aria-label={`${item.target_key} 脚本推送回执`}>
        <div className="ops-item-result-grid tabular-nums">
          <div className="ops-item-result-kv is-wide">
            <span>原位路径（保留字面值）</span>
            <span className="mono ops-result-path">{parsed.target_path}</span>
          </div>
          <div className="ops-item-result-kv is-wide">
            <span>selected_script</span>
            <span className="mono ops-result-path">
              {parsed.selected_script ?? "无"}
              {parsed.selection_changed ? "（本次已更新）" : "（保持原值）"}
            </span>
          </div>
          <div className="ops-item-result-kv">
            <span>复核通道</span>
            <span>{resolveVerificationChannelLabel(parsed.verification_channel)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>UID:GID / 权限</span>
            <span className="mono">{parsed.uid_gid} · {parsed.mode}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>SELinux 模式</span>
            <span className="mono">{resolveSelinuxModeLabel(parsed.selinux_mode)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>SELinux 标签</span>
            <span className="mono">{parsed.selinux_context ?? "—"}</span>
          </div>
        </div>

        <div className="ops-item-result-block">
          <div className="ops-item-result-subtitle">冗余同名副本汇报</div>
          <div className="ops-item-result-copies">
            <div>
              <span className="ops-copy-tag">已保留（未删除）：</span>
              <span className="mono">
                {parsed.duplicate_copies_preserved.length > 0
                  ? parsed.duplicate_copies_preserved.join("；")
                  : "无"}
              </span>
            </div>
            <div>
              <span className="ops-copy-tag">已清理：</span>
              <span className="mono">
                {parsed.duplicate_copies_removed.length > 0
                  ? parsed.duplicate_copies_removed.join("；")
                  : "无"}
              </span>
            </div>
          </div>
        </div>

        <div className="ops-item-result-notice">
          {EXECUTOR_SCRIPT_DEPLOY_NOTICE}
        </div>
      </div>
    );
  }

  if (kind === "disk_audit" || kind === "disk_compact") {
    const parsed = parseDiskCompactResult(item.result);
    if (!parsed) return null;
    const isNetNegative = parsed.ledger.net_volume_freed_bytes < 0;
    return (
      <div className="ops-item-result-panel" aria-label={`${item.target_key} 磁盘维护回执`}>
        <div className="ops-item-result-grid tabular-nums">
          <div className="ops-item-result-kv">
            <span>工具动作 / 协议</span>
            <span className="mono">{parsed.action} · schema v{parsed.schema_version}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>逻辑缩减</span>
            <span className="mono">{formatDiskBytes(parsed.ledger.logical_saved_bytes)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>保留备份分配</span>
            <span className="mono">{formatDiskBytes(parsed.ledger.retained_backup_bytes)}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>
              {parsed.ledger.system_allocated_saved_bytes > 0
                ? "卷净释放 / system.vmdk"
                : isNetNegative
                  ? "本次卷净变化"
                  : "卷净释放"}
            </span>
            <span className={`mono ${isNetNegative ? "ops-disk-net-neg" : ""}`.trim()}>
              {formatSignedDiskBytes(parsed.ledger.net_volume_freed_bytes)}
              {parsed.ledger.system_allocated_saved_bytes > 0
                ? ` · sys ${formatSignedDiskBytes(parsed.ledger.system_allocated_saved_bytes)}`
                : ""}
            </span>
          </div>
        </div>

        {parsed.recovery_required && (
          <div className="ops-item-result-notice is-danger">
            该单盘结果标记为需恢复（recovery_required），系统已阻断自动开机，请先执行现场恢复核验。
          </div>
        )}

        {(parsed.error_code || parsed.error) && (
          <div className="ops-disk-refusal-detail" role="alert">
            <ShieldAlert size={13} aria-hidden="true" />
            <span>
              {parsed.error_code && (
                <>
                  <strong>{resolveOpsErrorCodeLabel(parsed.error_code)}</strong>
                  {resolveOpsErrorCodeLabel(parsed.error_code) !== parsed.error_code && (
                    <span className="mono"> ({parsed.error_code})</span>
                  )}
                </>
              )}
              {parsed.error ? `${parsed.error_code ? "：" : ""}${parsed.error}` : ""}
            </span>
          </div>
        )}

        {parsed.disks.length > 0 && (
          <div className="ops-item-result-block">
            <div className="ops-item-result-subtitle">逐盘结果</div>
            <div className="ops-disk-result-list tabular-nums">
              {parsed.disks.map((disk, idx) => {
                const statusMeta = formatDiskAuditStatusMeta(disk.status, disk.refusal_code);
                const refusalLabel = disk.refusal_code ? resolveOpsErrorCodeLabel(disk.refusal_code) : "";
                return (
                  <div
                    key={`${disk.disk_type ?? "disk"}:${disk.tx_id ?? idx}`}
                    className={`ops-disk-result-row ${statusMeta.isDanger ? "is-refused" : ""}`.trim()}
                  >
                    <div className="ops-disk-result-head">
                      <span className="mono">
                        {typeof disk.node_id === "number" ? `#${disk.node_id} · ` : ""}
                        {disk.disk_type ?? "vmdk"}
                      </span>
                      <span className={`ops-state-chip ${statusMeta.className}`}>
                        <span className={`sq ${statusMeta.squareTone}`} aria-hidden="true" />
                        <span>{statusMeta.label}</span>
                      </span>
                      {typeof disk.savings_bytes === "number" && (
                        <span className="mono">节省 {formatDiskBytes(disk.savings_bytes)}</span>
                      )}
                      {disk.decision_point && (
                        <span className="mono">决策点：{resolveDecisionPointLabel(disk.decision_point)}</span>
                      )}
                    </div>
                    <div className="ops-disk-result-meta mono">
                      <span>
                        大小：{formatDiskBytes(disk.bytes_before)} → {formatDiskBytes(disk.bytes_after)}
                      </span>
                      <span>ext4：{disk.ext4_dirty === true ? "脏" : disk.ext4_dirty === false ? "干净" : "—"}</span>
                      <span>
                        重复 GTE：{typeof disk.duplicate_gte_sectors === "number" ? disk.duplicate_gte_sectors : "—"}
                        {disk.duplicate_gte_proven_single_live === true ? "（单活已证）" : ""}
                      </span>
                    </div>
                    {(disk.refusal_code || disk.error) && (
                      <div className="ops-disk-refusal-detail">
                        <ShieldAlert size={13} aria-hidden="true" />
                        <span>
                          {disk.refusal_code && (
                            <>
                              <strong>{refusalLabel}</strong>
                              {refusalLabel !== disk.refusal_code && <span className="mono"> ({disk.refusal_code})</span>}
                            </>
                          )}
                          {disk.error ? `${disk.refusal_code ? "：" : ""}${disk.error}` : ""}
                        </span>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>
    );
  }

  if (kind === "disk_backup_cleanup") {
    const parsed = parseDiskBackupCleanupResult(item.result);
    if (!parsed) return null;
    const statusMeta = resolveDiskBackupStatusMeta(parsed.status);
    return (
      <div className="ops-item-result-panel" aria-label={`${item.target_key} 备份清理回执`}>
        <div className="ops-item-result-grid tabular-nums">
          <div className="ops-item-result-kv is-wide">
            <span>备份 ID</span>
            <span className="mono">{parsed.backup_id}</span>
          </div>
          <div className="ops-item-result-kv">
            <span>清理状态</span>
            <span className={`ops-state-chip ${statusMeta.className}`}>
              <span className={`sq ${statusMeta.squareTone}`} aria-hidden="true" />
              <span>{statusMeta.label}</span>
            </span>
          </div>
          <div className="ops-item-result-kv">
            <span>实际释放空间</span>
            <span className="mono">{formatDiskBytes(parsed.freed_bytes)}</span>
          </div>
        </div>
      </div>
    );
  }

  return null;
});
