import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, CheckCircle2, Play, RefreshCw, ShieldAlert, X, XCircle } from "lucide-react";
import {
  cancelProxyBindingJob,
  fetchNodeActionImpact,
  fetchProxyBindingPreflight,
  previewProxyBindings,
  quitNode,
  recoverProxyBindingJob,
  resumeProxyBindingJob,
  startProxyBindingSync,
  updateProxyBindingRoutes,
} from "../../api";
import type {
  NodeActionImpact,
  NodeInfo,
  ProxyAllocationStrategy,
  ProxyBindingJob,
  ProxyBindingPreflightResponse,
  ProxyBindingPreviewResponse,
  ProxyBindingRoutesResponse,
  ProxyBindingRunningBusinessNode,
  ProxySlotBindingConfig,
} from "../../types";
import { formatDateTime } from "../../utils";
import { NodeActionImpactBody } from "../nodes/NodeLogPanels";
import { validateSsClientHost } from "../settings/proxyLogic";
import { ConfirmModal, ModalShell } from "../shared/ui";
import {
  bindingJobStateMeta,
  bindingRouteActionMeta,
  computeBindingProgress,
  filterSelectableSlotsForRoutes,
  formatBindingConflict,
  formatBindingErrorMessage,
  isBindingJobActive,
  isBindingPreviewHostStale,
  maskIpsInText,
  maskProxyHost,
  proxyAllocationStrategyLabel,
} from "./logic";

function nodeDisplayName(
  nodes: readonly NodeInfo[],
  coreId: string,
  nodeId: number,
  fallbackName?: string | null,
): string {
  const found = nodes.find(
    (node) => (node.core_id ?? "default") === coreId && (node.node_id ?? node.index) === nodeId,
  );
  return found?.name || fallbackName || `节点 ${nodeId}`;
}

export function BindingSyncModal({
  coreId,
  coreName,
  slots,
  initialSsClientHost,
  initialStrategy,
  gatewayEnabled,
  ssProvisionSupported,
  job,
  nodes,
  privacyMode,
  onJobChange,
  onRefreshCore,
  onClose,
}: {
  coreId: string;
  coreName: string;
  slots: readonly ProxySlotBindingConfig[];
  initialSsClientHost: string;
  initialStrategy: ProxyAllocationStrategy;
  gatewayEnabled: boolean;
  ssProvisionSupported: boolean;
  job: ProxyBindingJob | null;
  nodes: readonly NodeInfo[];
  privacyMode: boolean;
  onJobChange: (job: ProxyBindingJob | null) => void;
  onRefreshCore: () => Promise<void> | void;
  onClose: () => void;
}) {
  const activeJob = job && isBindingJobActive(job) ? job : null;
  const [viewMode, setViewMode] = useState<"plan" | "job">(() => (activeJob ? "job" : "plan"));
  const [ssHost, setSsHost] = useState(initialSsClientHost);
  const [editingSsHost, setEditingSsHost] = useState(false);
  const [assignRoutes, setAssignRoutes] = useState(true);
  const [includeDirect, setIncludeDirect] = useState(true);
  const [switchToExplicitOnly, setSwitchToExplicitOnly] = useState(initialStrategy !== "explicit_only");
  const [routeOverrides, setRouteOverrides] = useState<Record<string, string>>({});
  const [preflight, setPreflight] = useState<ProxyBindingPreflightResponse | null>(null);
  const [loadingPreflight, setLoadingPreflight] = useState(true);
  const [preflightError, setPreflightError] = useState("");
  const [previewState, setPreviewState] = useState<{ signature: string; data: ProxyBindingPreviewResponse } | null>(null);
  const [loadingPreview, setLoadingPreview] = useState(true);
  const [previewError, setPreviewError] = useState("");
  const [actionBusy, setActionBusy] = useState<"" | "sync" | "resume" | "cancel" | "recover" | "quit">("");
  const [actionError, setActionError] = useState("");
  const [confirmStartOpen, setConfirmStartOpen] = useState(false);
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  const [quitTarget, setQuitTarget] = useState<ProxyBindingRunningBusinessNode | null>(null);
  const [quitImpact, setQuitImpact] = useState<NodeActionImpact | null>(null);
  const [quitImpactError, setQuitImpactError] = useState("");

  const ssHostInputId = useId();
  const preflightRequestIdRef = useRef(0);
  const previewRequestIdRef = useRef(0);
  const preflightAbortRef = useRef<AbortController | null>(null);
  const previewAbortRef = useRef<AbortController | null>(null);
  const lastPreviewHostRef = useRef<string | null>(null);
  const ssHostRef = useRef(ssHost);
  ssHostRef.current = ssHost;
  const prevSsHostRef = useRef(ssHost);

  const selectableSlots = useMemo(
    () => filterSelectableSlotsForRoutes(slots, includeDirect),
    [includeDirect, slots],
  );
  const hasDirectSlot = useMemo(
    () => slots.some((slot) => slot.enabled && slot.egress_type === "direct"),
    [slots],
  );

  useEffect(() => {
    if (!privacyMode) {
      setEditingSsHost(false);
    }
  }, [privacyMode]);

  useEffect(() => {
    if (activeJob) {
      setViewMode("job");
    }
  }, [activeJob]);

  const loadPreflight = useCallback(async () => {
    preflightAbortRef.current?.abort();
    const controller = new AbortController();
    preflightAbortRef.current = controller;
    const requestId = ++preflightRequestIdRef.current;
    setLoadingPreflight(true);
    setPreflightError("");
    try {
      const next = await fetchProxyBindingPreflight(coreId, controller.signal);
      if (controller.signal.aborted || requestId !== preflightRequestIdRef.current) return;
      setPreflight(next);
    } catch (err) {
      if (controller.signal.aborted || requestId !== preflightRequestIdRef.current) return;
      setPreflight(null);
      setPreflightError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      if (!controller.signal.aborted && requestId === preflightRequestIdRef.current) {
        setLoadingPreflight(false);
      }
    }
  }, [coreId, privacyMode]);

  const buildSyncPreviewSignature = useCallback((hostValue: string) => JSON.stringify({
    coreId,
    mode: assignRoutes ? "ports_and_routes" : "ports_only",
    ss_client_host: hostValue.trim(),
    switch_to_explicit_only: assignRoutes ? switchToExplicitOnly : false,
    include_direct: assignRoutes ? includeDirect : true,
    route_overrides: assignRoutes
      ? Object.entries(routeOverrides).sort(([left], [right]) => left.localeCompare(right))
      : [],
  }), [assignRoutes, coreId, includeDirect, routeOverrides, switchToExplicitOnly]);

  const currentPreviewSignature = useMemo(
    () => buildSyncPreviewSignature(ssHost),
    [buildSyncPreviewSignature, ssHost],
  );
  const preview = previewState?.data ?? null;
  const previewMatchesCurrent = Boolean(previewState && previewState.signature === currentPreviewSignature);

  const loadPreview = useCallback(async (hostOverride?: string) => {
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;
    const requestId = ++previewRequestIdRef.current;
    setLoadingPreview(true);
    setPreviewError("");

    const candidateHost = (hostOverride ?? ssHostRef.current).trim();
    const hostValidationError = candidateHost ? validateSsClientHost(candidateHost) : null;
    const effectiveHost = hostValidationError ? undefined : candidateHost;
    const effectiveSwitchToExplicitOnly = assignRoutes ? switchToExplicitOnly : false;
    const effectiveIncludeDirect = assignRoutes ? includeDirect : true;
    const effectiveRouteOverrides = assignRoutes ? routeOverrides : {};
    const requestSignature = buildSyncPreviewSignature(effectiveHost ?? "");

    try {
      const next = await previewProxyBindings(
        coreId,
        {
          mode: assignRoutes ? "ports_and_routes" : "ports_only",
          ss_client_host: effectiveHost,
          switch_to_explicit_only: effectiveSwitchToExplicitOnly,
          include_direct: effectiveIncludeDirect,
          route_overrides: effectiveRouteOverrides,
        },
        controller.signal,
      );
      if (controller.signal.aborted || requestId !== previewRequestIdRef.current) return;
      lastPreviewHostRef.current = effectiveHost ?? null;
      setPreviewState({ signature: requestSignature, data: next });
    } catch (err) {
      if (controller.signal.aborted || requestId !== previewRequestIdRef.current) return;
      setPreviewState(null);
      setPreviewError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      if (!controller.signal.aborted && requestId === previewRequestIdRef.current) {
        setLoadingPreview(false);
      }
    }
  }, [assignRoutes, buildSyncPreviewSignature, coreId, includeDirect, privacyMode, routeOverrides, switchToExplicitOnly]);

  useEffect(() => {
    if (viewMode !== "plan") return undefined;
    void loadPreflight();
    return () => {
      preflightAbortRef.current?.abort();
    };
  }, [loadPreflight, viewMode]);

  useEffect(() => {
    if (viewMode !== "plan") return undefined;
    void loadPreview();
    return () => {
      previewAbortRef.current?.abort();
    };
  }, [loadPreview, viewMode]);

  useEffect(() => {
    if (viewMode !== "plan") return undefined;
    if (prevSsHostRef.current === ssHost) return undefined;
    prevSsHostRef.current = ssHost;
    const trimmed = ssHost.trim();
    if (trimmed && validateSsClientHost(trimmed)) return undefined;
    const timer = window.setTimeout(() => {
      void loadPreview(trimmed);
    }, 350);
    return () => window.clearTimeout(timer);
  }, [loadPreview, ssHost, viewMode]);

  useEffect(() => {
    if (!quitTarget) {
      setQuitImpact(null);
      setQuitImpactError("");
      return;
    }
    let cancelled = false;
    setQuitImpact(null);
    setQuitImpactError("");
    void fetchNodeActionImpact(
      { core_id: quitTarget.core_id, node_id: quitTarget.node_id, index: quitTarget.node_id },
      "quit",
    )
      .then((impact) => {
        if (!cancelled) setQuitImpact(impact);
      })
      .catch((err) => {
        if (!cancelled) setQuitImpactError(formatBindingErrorMessage(err, privacyMode));
      });
    return () => {
      cancelled = true;
    };
  }, [privacyMode, quitTarget]);

  const loadingPlan = loadingPreflight || loadingPreview;
  const maskedCoreName = maskIpsInText(coreName || coreId, privacyMode);
  const ssHostValidation = validateSsClientHost(ssHost, { required: true });
  const previewHostStale = !ssHostValidation && isBindingPreviewHostStale(ssHost, lastPreviewHostRef.current);
  const hasBlockingPreviewIssues = Boolean(
    !preview
    || preview.port_shortage > 0
    || preview.conflicts.length > 0
    || !preflight?.ok
    || preflight.recovery_state.pending,
  );
  const canStartSync = Boolean(
    !loadingPlan
    && !previewHostStale
    && previewMatchesCurrent
    && !previewError
    && !actionBusy
    && gatewayEnabled
    && ssProvisionSupported
    && !ssHostValidation
    && !hasBlockingPreviewIssues,
  );

  function setNodeRouteOverride(nodeId: number, slotId: string) {
    setActionError("");
    setRouteOverrides((current) => {
      const key = String(nodeId);
      if (!slotId) {
        if (!(key in current)) return current;
        const next = { ...current };
        delete next[key];
        return next;
      }
      if (current[key] === slotId) return current;
      return { ...current, [key]: slotId };
    });
  }

  async function handleConfirmStart() {
    if (!preview || !previewMatchesCurrent || previewError || actionBusy || loadingPreview || ssHostValidation || previewHostStale) return;
    const effectiveSwitchToExplicitOnly = assignRoutes ? switchToExplicitOnly : false;
    const effectiveIncludeDirect = assignRoutes ? includeDirect : true;
    const effectiveRouteOverrides = assignRoutes ? routeOverrides : {};
    try {
      setActionBusy("sync");
      setActionError("");
      const response = await startProxyBindingSync(coreId, {
        mode: assignRoutes ? "ports_and_routes" : "ports_only",
        ss_client_host: ssHost.trim(),
        switch_to_explicit_only: effectiveSwitchToExplicitOnly,
        include_direct: effectiveIncludeDirect,
        route_overrides: effectiveRouteOverrides,
        plan_revision: preview.plan_revision,
      });
      setConfirmStartOpen(false);
      onJobChange(response.job);
      setViewMode("job");
      await onRefreshCore();
    } catch (err) {
      setConfirmStartOpen(false);
      setActionError(formatBindingErrorMessage(err, privacyMode));
      void loadPreflight();
      void loadPreview();
    } finally {
      setActionBusy("");
    }
  }

  async function handleResume() {
    if (actionBusy) return;
    try {
      setActionBusy("resume");
      setActionError("");
      const res = await resumeProxyBindingJob(coreId);
      onJobChange(res.job);
      await onRefreshCore();
    } catch (err) {
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      setActionBusy("");
    }
  }

  async function handleRecover() {
    if (actionBusy) return;
    try {
      setActionBusy("recover");
      setActionError("");
      const res = await recoverProxyBindingJob(coreId);
      onJobChange(res.job);
      await onRefreshCore();
      if (viewMode === "plan") {
        void loadPreflight();
        void loadPreview();
      }
    } catch (err) {
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      setActionBusy("");
    }
  }

  async function handleConfirmCancel() {
    if (actionBusy) return;
    try {
      setActionBusy("cancel");
      setActionError("");
      const res = await cancelProxyBindingJob(coreId);
      setConfirmCancelOpen(false);
      onJobChange(res.job);
      await onRefreshCore();
    } catch (err) {
      setConfirmCancelOpen(false);
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      setActionBusy("");
    }
  }

  async function handleConfirmQuitNode() {
    if (!quitTarget || actionBusy) return;
    try {
      setActionBusy("quit");
      setActionError("");
      await quitNode({
        core_id: quitTarget.core_id,
        node_id: quitTarget.node_id,
        index: quitTarget.node_id,
      });
      setQuitTarget(null);
      await onRefreshCore();
      if (job?.state === "waiting_for_slot") {
        const res = await resumeProxyBindingJob(coreId);
        onJobChange(res.job);
      }
    } catch (err) {
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      setActionBusy("");
    }
  }

  const displayJob = job;
  const progress = displayJob ? computeBindingProgress(displayJob) : null;
  const jobMeta = displayJob ? bindingJobStateMeta(displayJob.state) : null;
  const completedNodeIds = new Set((displayJob?.results ?? []).map((item) => item.node_id));
  const pendingNodeIds = (displayJob?.sync_target_node_ids ?? []).filter((id) => !completedNodeIds.has(id));
  const isCancellable = Boolean(
    displayJob
    && (displayJob.state === "running" || displayJob.state === "provisioning" || displayJob.state === "waiting_for_slot"),
  );

  return (
    <>
      <ModalShell
        className="proxy-binding-modal"
        onClose={() => {
          if (!actionBusy && !confirmStartOpen && !confirmCancelOpen && !quitTarget) onClose();
        }}
      >
        <div className="modal-header">
          <div>
            <h2>{viewMode === "job" && displayJob ? "端口绑定维护进度" : "端口绑定模式"}</h2>
            <p className="mono">{maskedCoreName} ({coreId})</p>
          </div>
          <button
            className="icon-button"
            type="button"
            title="关闭"
            aria-label="关闭"
            disabled={Boolean(actionBusy)}
            onClick={onClose}
          >
            <X size={18} />
          </button>
        </div>

        {actionError && (
          <div className="form-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{actionError}</span>
          </div>
        )}

        {viewMode === "job" && displayJob && progress && jobMeta ? (
          <div className="proxy-binding-job-view">
            <div className="proxy-binding-scroll-body">
            <div className="proxy-binding-progress-head">
              <div className="proxy-binding-job-status">
                <span className={`sq ${jobMeta.tone}`} aria-hidden="true" />
                <strong>{jobMeta.label}</strong>
                {displayJob.target_node_id !== null && (
                  <span className="mono">
                    目标：<span className="privacy-node-name">{nodeDisplayName(nodes, coreId, displayJob.target_node_id)}</span> (#{displayJob.target_node_id})
                  </span>
                )}
              </div>
              <span className="mono tabular-nums">
                {progress.done} / {progress.total} ({progress.percent}%)
              </span>
            </div>

            <div className="proxy-progress-track" aria-label="绑定进度">
              <div
                className={`proxy-progress-fill ${displayJob.state === "recovery_required" || displayJob.state === "failed" ? "is-alert" : ""}`.trim()}
                style={{ width: `${progress.percent}%` }}
              />
            </div>

            {displayJob.state === "recovery_required" && (
              <div className="proxy-binding-modal-alert is-recovery" role="alert">
                <ShieldAlert size={16} aria-hidden="true" />
                <div className="proxy-binding-modal-alert-body">
                  <strong>需要确认现场恢复后才能解除调度锁定</strong>
                  <p className="mono">
                    {maskIpsInText(displayJob.error || "请确认维护实例已退出，开机脚本已还原。", privacyMode)}
                  </p>
                </div>
                <button
                  className="primary-button"
                  type="button"
                  disabled={!ssProvisionSupported || Boolean(actionBusy)}
                  onClick={() => void handleRecover()}
                >
                  <RefreshCw size={14} className={actionBusy === "recover" ? "spin" : ""} aria-hidden="true" />
                  {actionBusy === "recover" ? "恢复中..." : "执行恢复"}
                </button>
              </div>
            )}

            {displayJob.state === "waiting_for_slot" && (
              <div className="proxy-binding-waiting-panel">
                <div className="proxy-binding-waiting-head">
                  <div>
                    <strong>当前无足够空闲并发槽位，维护已暂停等待</strong>
                    <span className="mono tabular-nums">
                      当前总占用：{displayJob.occupied_count} 个槽位
                      {displayJob.unavailable_core_ids.length > 0
                        ? ` · 无法核清状态 Core：${displayJob.unavailable_core_ids.join("、")}`
                        : ""}
                    </span>
                  </div>
                  <button
                    className="primary-button"
                    type="button"
                    disabled={Boolean(actionBusy)}
                    onClick={() => void handleResume()}
                  >
                    <RefreshCw size={14} className={actionBusy === "resume" ? "spin" : ""} aria-hidden="true" />
                    {actionBusy === "resume" ? "复检中..." : "复检空位继续"}
                  </button>
                </div>

                {displayJob.running_business_nodes.length === 0 ? (
                  <div className="proxy-v2-muted mono">
                    暂无运行中业务节点列表（请检查上方未核清的 Core 或点击复检空位）。
                  </div>
                ) : (
                  <div className="proxy-waiting-node-list">
                    {displayJob.running_business_nodes.map((item) => {
                      const label = nodeDisplayName(nodes, item.core_id, item.node_id);
                      const isManaged = item.managed !== false;
                      return (
                        <div className="proxy-waiting-node-row" key={item.node_key}>
                          <div className="proxy-waiting-node-meta">
                            <strong className="privacy-node-name">{label}</strong>
                            <span className="mono tabular-nums">{item.node_key}</span>
                            {isManaged && (
                              <span className="mono tabular-nums">
                                {item.death_time ? `计划结束 ${formatDateTime(item.death_time)}` : "无定时截止"}
                              </span>
                            )}
                          </div>
                          {isManaged ? (
                            <button
                              className="danger-button"
                              type="button"
                              disabled={Boolean(actionBusy)}
                              onClick={() => setQuitTarget(item)}
                            >
                              手动退出
                            </button>
                          ) : (
                            <span className="proxy-waiting-unmanaged-note mono">
                              非纳管实例 · 请在雷电多开器中手动关闭
                            </span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {displayJob.error && displayJob.state !== "recovery_required" && (
              <div className="form-error" role="alert">
                {maskIpsInText(displayJob.error, privacyMode)}
              </div>
            )}

            <div className="proxy-binding-results-list" aria-label="逐节点同步结果">
              <div className="proxy-binding-results-head mono">
                <span>节点</span>
                <span>端口</span>
                <span>结果</span>
              </div>
              {displayJob.results.map((item) => (
                <div className={`proxy-binding-result-row ${item.ok ? "" : "is-failed"}`.trim()} key={`done-${item.node_id}`}>
                  <div className="proxy-binding-node-cell">
                    <strong className="privacy-node-name">{nodeDisplayName(nodes, coreId, item.node_id)}</strong>
                    <span className="mono">#{item.node_id}</span>
                  </div>
                  <span className="mono tabular-nums">:{item.port}</span>
                  <div className="proxy-binding-status-cell">
                    <span className="mono">
                      <span className={`sq ${item.ok ? "green" : "red"}`} aria-hidden="true" />{" "}
                      {item.ok ? "已写入并校验" : "失败"}
                    </span>
                    {item.error && (
                      <span className="proxy-binding-item-error mono">
                        {maskIpsInText(item.error, privacyMode)}
                      </span>
                    )}
                  </div>
                </div>
              ))}
              {pendingNodeIds.map((nodeId) => {
                const isTarget = displayJob.target_node_id === nodeId && displayJob.state === "provisioning";
                return (
                  <div className="proxy-binding-result-row is-pending" key={`pending-${nodeId}`}>
                    <div className="proxy-binding-node-cell">
                      <strong className="privacy-node-name">{nodeDisplayName(nodes, coreId, nodeId)}</strong>
                      <span className="mono">#{nodeId}</span>
                    </div>
                    <span className="mono tabular-nums">—</span>
                    <div className="proxy-binding-status-cell">
                      <span className="mono">
                        <span className={`sq ${isTarget ? "orange" : "gray"}`} aria-hidden="true" />{" "}
                        {isTarget ? "正在写入校验" : "排队等待"}
                      </span>
                    </div>
                  </div>
                );
              })}
              {displayJob.results.length === 0 && pendingNodeIds.length === 0 && (
                <div className="proxy-v2-muted mono">本次无需要启动写入的节点。</div>
              )}
            </div>
            </div>

            <div className="button-row confirm-actions proxy-binding-modal-footer">
              {!isBindingJobActive(displayJob) && (
                <button
                  className="secondary-button"
                  type="button"
                  onClick={() => setViewMode("plan")}
                >
                  重新检查绑定
                </button>
              )}
              {isCancellable && (
                <button
                  className="danger-button"
                  type="button"
                  disabled={Boolean(actionBusy)}
                  onClick={() => setConfirmCancelOpen(true)}
                >
                  <XCircle size={14} aria-hidden="true" /> 取消维护
                </button>
              )}
              <button
                className="dark-button"
                type="button"
                data-modal-focus
                disabled={Boolean(actionBusy)}
                onClick={onClose}
              >
                {isBindingJobActive(displayJob) ? "后台继续运行" : "关闭"}
              </button>
            </div>
          </div>
        ) : (
          <div className="proxy-binding-plan-view">
            <div className="proxy-binding-scroll-body">
            {displayJob && !isBindingJobActive(displayJob) && (
              <div className="proxy-binding-last-job-note">
                <span className="mono">
                  最近一次任务：{bindingJobStateMeta(displayJob.state).label}（{displayJob.results.length}/{displayJob.sync_target_node_ids.length}）
                </span>
                <button className="inline-link-button" type="button" onClick={() => setViewMode("job")}>
                  查看结果 →
                </button>
              </div>
            )}

            <div className="proxy-binding-controls-grid">
              <div className="field-line compact-field">
                <label htmlFor={ssHostInputId}>模拟器连接地址 (ss_client_host)</label>
                {privacyMode && Boolean(ssHost.trim()) && !editingSsHost ? (
                  <div className="proxy-host-masked-row">
                    <span className="proxy-host-masked-value mono tabular-nums">
                      {maskProxyHost(ssHost.trim(), true)}
                    </span>
                    <button
                      className="secondary-button proxy-host-toggle-btn"
                      type="button"
                      disabled={Boolean(actionBusy)}
                      onClick={() => setEditingSsHost(true)}
                    >
                      修改
                    </button>
                  </div>
                ) : (
                  <div className="proxy-host-input-row">
                    <input
                      id={ssHostInputId}
                      type="text"
                      value={ssHost}
                      placeholder="172.16.1.2"
                      disabled={Boolean(actionBusy)}
                      onChange={(event) => setSsHost(event.target.value)}
                      onBlur={() => {
                        const trimmed = ssHost.trim();
                        if (!validateSsClientHost(trimmed) && trimmed !== (lastPreviewHostRef.current ?? "")) {
                          void loadPreview(trimmed);
                        }
                      }}
                    />
                    {privacyMode && Boolean(ssHost.trim()) && (
                      <button
                        className="secondary-button proxy-host-toggle-btn"
                        type="button"
                        disabled={Boolean(actionBusy)}
                        onClick={() => setEditingSsHost(false)}
                      >
                        收起
                      </button>
                    )}
                  </div>
                )}
              </div>
              <div className="proxy-binding-toggles">
                <label className="inline-check">
                  <input
                    type="checkbox"
                    checked={assignRoutes}
                    disabled={Boolean(actionBusy)}
                    onChange={(event) => {
                      const checked = event.target.checked;
                      setAssignRoutes(checked);
                      if (!checked) {
                        setRouteOverrides({});
                        if (initialStrategy !== "explicit_only") {
                          setSwitchToExplicitOnly(false);
                        }
                      }
                    }}
                  />
                  同时分配固定线路
                </label>
                {hasDirectSlot && (
                  <label className="inline-check">
                    <input
                      type="checkbox"
                      checked={assignRoutes && includeDirect}
                      disabled={Boolean(actionBusy) || !assignRoutes}
                      onChange={(event) => {
                        const checked = event.target.checked;
                        setIncludeDirect(checked);
                        if (!checked) {
                          const directIds = new Set(
                            slots.filter((slot) => slot.egress_type === "direct").map((slot) => slot.slot_id),
                          );
                          setRouteOverrides((current) => Object.fromEntries(
                            Object.entries(current).filter(([, slotId]) => !directIds.has(slotId)),
                          ));
                        }
                      }}
                    />
                    包含直连槽位
                  </label>
                )}
                <label className="inline-check">
                  <input
                    type="checkbox"
                    checked={initialStrategy === "explicit_only" || (assignRoutes && switchToExplicitOnly)}
                    disabled={Boolean(actionBusy) || initialStrategy === "explicit_only" || !assignRoutes}
                    onChange={(event) => setSwitchToExplicitOnly(event.target.checked)}
                  />
                  {initialStrategy === "explicit_only" ? "已为仅显式绑定策略" : "切换为仅显式绑定 (explicit_only)"}
                </label>
              </div>
              <button
                className="secondary-button"
                type="button"
                disabled={loadingPlan || Boolean(actionBusy)}
                onClick={() => {
                  void loadPreflight();
                  void loadPreview(ssHost);
                }}
              >
                <RefreshCw size={14} className={loadingPlan ? "spin" : ""} aria-hidden="true" />
                重新预检预览
              </button>
            </div>

            {!assignRoutes && initialStrategy !== "explicit_only" && (
              <div className="proxy-v2-inline-hint proxy-binding-helper-hint mono">
                仅分配端口时不切换策略，避免存量未固定端口断流
              </div>
            )}

            {!ssHost.trim() && (
              <div className="proxy-v2-inline-hint mono">
                未设置模拟器连接地址，建议填写宿主机局域网 IP（如 172.16.1.2）。
              </div>
            )}
            {ssHost.trim() && ssHostValidation && (
              <div className="form-error" role="alert">{ssHostValidation}</div>
            )}
            {previewHostStale && !loadingPreview && (
              <div className="proxy-v2-inline-hint mono" role="status">
                地址已修改，等待预览刷新后可启动端口绑定。
              </div>
            )}

            {preflightError && (
              <div className="form-error" role="alert">{preflightError}</div>
            )}
            {preflight && (
              <div className="proxy-preflight-strip mono tabular-nums">
                <span className="proxy-preflight-item">
                  <span className={`sq ${preflight.list2_ok ? "green" : "red"}`} aria-hidden="true" />
                  {preflight.list2_ok
                    ? `实例检测正常（运行中 ${preflight.running_instances.length} 台）`
                    : `实例检测失败：${preflight.list2_error || "未知错误"}`}
                </span>
                <span className="proxy-preflight-item">
                  <span className={`sq ${preflight.records_status.ok ? "green" : "red"}`} aria-hidden="true" />
                  {preflight.records_status.ok
                    ? `开机脚本可保护（${preflight.records_status.play_on_boot_files.length} 个脚本）`
                    : `开机脚本异常：${preflight.records_status.errors.join("；")}`}
                </span>
                <span className="proxy-preflight-item">
                  <span className={`sq ${preflight.recovery_state.pending ? "red" : "green"}`} aria-hidden="true" />
                  {preflight.recovery_state.pending ? "存在待恢复现场" : "无挂起恢复记录"}
                </span>
                {(preflight.gateway_status.restart_required || preflight.gateway_status.last_apply_error || preflight.gateway_status.config_error) && (
                  <span className="proxy-preflight-item is-warn">
                    <span className="sq yellow" aria-hidden="true" />
                    网关存在待重启或配置告警
                  </span>
                )}
              </div>
            )}

            {preflight?.recovery_state.pending && (
              <div className="proxy-binding-modal-alert is-recovery" role="alert">
                <ShieldAlert size={16} aria-hidden="true" />
                <div className="proxy-binding-modal-alert-body">
                  <strong>Core 存在未完成的维护恢复记录</strong>
                  <p className="mono">
                    {maskIpsInText(preflight.recovery_state.error || "请先执行恢复再启动新的绑定任务。", privacyMode)}
                  </p>
                </div>
                <button
                  className="primary-button"
                  type="button"
                  disabled={Boolean(actionBusy)}
                  onClick={() => void handleRecover()}
                >
                  {actionBusy === "recover" ? "恢复中..." : "执行恢复"}
                </button>
              </div>
            )}

            {previewError && <div className="form-error" role="alert">{previewError}</div>}

            {loadingPlan && !preview ? (
              <div className="loading-state">正在计算端口与线路分配方案...</div>
            ) : preview ? (
              <>
                {preview.port_shortage > 0 && (
                  <div className="form-error" role="alert">
                    端口不足：缺少 {preview.port_shortage} 个可用端口（未分配节点：{preview.unallocated_node_ids.join("、")}）
                    {preview.suggested_port_end ? `，建议在设置中将结束端口调整至 ${preview.suggested_port_end}` : ""}。
                  </div>
                )}

                {preview.conflicts.length > 0 && (
                  <div className="form-error" role="alert">
                    <div>
                      {preview.conflicts.map((conflict, idx) => (
                        <div key={`${conflict.type}-${idx}`}>{formatBindingConflict(conflict)}</div>
                      ))}
                    </div>
                  </div>
                )}

                <div className="proxy-preview-summary mono tabular-nums">
                  <span>需启动同步 {preview.sync_target_node_ids.length} 台</span>
                  <span>总节点 {preview.nodes.length} 台</span>
                  <span>目标策略 {proxyAllocationStrategyLabel((assignRoutes && switchToExplicitOnly) ? "explicit_only" : preview.allocation_strategy)}</span>
                  {Object.keys(preview.reclaimed_orphan_ports).length > 0 && (
                    <span>回收孤立端口 {Object.keys(preview.reclaimed_orphan_ports).length} 个</span>
                  )}
                  {Object.keys(preview.preserved_orphan_ports).length > 0 && (
                    <span>保留运行中孤立端口 {Object.keys(preview.preserved_orphan_ports).length} 个</span>
                  )}
                  {assignRoutes && Object.keys(routeOverrides).length > 0 && (
                    <button
                      className="inline-link-button proxy-preview-reset-btn"
                      type="button"
                      disabled={Boolean(actionBusy)}
                      onClick={() => setRouteOverrides({})}
                    >
                      重置自动方案
                    </button>
                  )}
                </div>

                <div className="proxy-preview-node-list">
                  <div className="proxy-preview-head mono">
                    <span>节点</span>
                    <span>端口</span>
                    <span>SS 同步</span>
                    <span>{assignRoutes ? "固定线路变化" : "线路"}</span>
                  </div>
                  {preview.nodes.map((item) => {
                    const actionMeta = bindingRouteActionMeta(item.route_action);
                    const currentLine = maskIpsInText(item.current_egress_name || item.current_slot_id || "未固定", privacyMode);
                    const plannedLine = maskIpsInText(item.planned_egress_name || item.planned_slot_id || "未分配", privacyMode);
                    const overrideVal = routeOverrides[String(item.node_id)] ?? "";
                    return (
                      <div className="proxy-preview-row" key={item.node_id}>
                        <div className="proxy-binding-node-cell">
                          <strong className="privacy-node-name">{item.name || `节点 ${item.node_id}`}</strong>
                          <span className="mono">#{item.node_id}</span>
                        </div>
                        <div className="proxy-preview-port mono tabular-nums">
                          {item.port !== null ? (
                            <>
                              <span>:{item.port}</span>
                              {item.current_port === null && <em className="proxy-preview-tag is-new">新分配</em>}
                            </>
                          ) : (
                            <span className="is-shortage">无可用端口</span>
                          )}
                        </div>
                        <div className="mono">
                          <span className={`sq ${item.requires_sync ? "orange" : "green"}`} aria-hidden="true" />{" "}
                          {item.requires_sync ? "需写入同步" : "已同步"}
                        </div>
                        <div className="proxy-preview-route">
                          {assignRoutes ? (
                            <>
                              {item.port !== null ? (
                                <div className="proxy-preview-route-main">
                                  <select
                                    className="proxy-preview-route-select"
                                    aria-label={`节点 ${item.node_id} 目标线路`}
                                    value={overrideVal}
                                    disabled={Boolean(actionBusy) || selectableSlots.length === 0}
                                    onChange={(event) => setNodeRouteOverride(item.node_id, event.target.value)}
                                  >
                                    <option value="">
                                      {!overrideVal && (item.planned_egress_name || item.planned_slot_id)
                                        ? `自动：${plannedLine}`
                                        : selectableSlots.length === 0
                                          ? "暂无可用槽位"
                                          : "自动分配"}
                                    </option>
                                    {selectableSlots.map((slot) => {
                                      const dist = preview.slot_distribution.find((d) => d.slot_id === slot.slot_id);
                                      const slotLabel = maskIpsInText(dist?.egress_name || slot.egress_id || slot.slot_id, privacyMode);
                                      const typeTag = slot.egress_type === "direct" ? " [直连]" : "";
                                      return (
                                        <option key={slot.slot_id} value={slot.slot_id}>
                                          {slotLabel} ({slot.slot_id}){typeTag}
                                        </option>
                                      );
                                    })}
                                  </select>
                                  <span className={`proxy-type-tag mono is-${actionMeta.tone}`}>{actionMeta.label}</span>
                                </div>
                              ) : (
                                <div className="proxy-preview-route-main">
                                  <span className="proxy-v2-muted mono">需先分配端口</span>
                                  <span className={`proxy-type-tag mono is-${actionMeta.tone}`}>{actionMeta.label}</span>
                                </div>
                              )}
                              {item.route_action === "change" && item.current_slot_id && (
                                <span className="proxy-preview-route-from mono">原线路：{currentLine}</span>
                              )}
                            </>
                          ) : (
                            <span className="mono">{currentLine}</span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </>
            ) : null}

            {!previewMatchesCurrent && !loadingPreview && !previewError && preview && (
              <div className="proxy-v2-inline-hint mono" role="status">
                参数已变更，等待预览刷新后可启动端口绑定。
              </div>
            )}
            </div>

            <div className="button-row confirm-actions proxy-binding-modal-footer">
              <button className="secondary-button" type="button" data-modal-focus onClick={onClose} disabled={Boolean(actionBusy)}>
                取消
              </button>
              <button
                className="primary-button"
                type="button"
                disabled={!canStartSync}
                onClick={() => setConfirmStartOpen(true)}
              >
                <Play size={14} aria-hidden="true" /> 启动端口绑定
              </button>
            </div>
          </div>
        )}
      </ModalShell>

      {confirmStartOpen && preview && createPortal(
        <ConfirmModal
          title="确认启动端口绑定模式？"
          description={`核心：${maskedCoreName} (${coreId})`}
          privacyMode={privacyMode}
          body={(
            <div className="action-impact-body">
              <p>启动后将暂停调度中心新开节点、暂时关闭雷电开机脚本（完成后自动恢复），并逐台启动目标节点写入校验 Shadowsocks 配置。</p>
              <div className="action-impact-panel mono">
                <span>模拟器连接地址：{maskProxyHost(ssHost.trim(), privacyMode)}</span>
                <span>
                  {preview.sync_target_node_ids.length > 0
                    ? `将依次启动并写入 ${preview.sync_target_node_ids.length} 台节点（仅包含尚未验证的节点）`
                    : "所有节点均已验证匹配，本次仅提交绑定配置而不启动模拟器"}
                </span>
              </div>
            </div>
          )}
          confirmText="确认启动"
          busy={actionBusy === "sync" || loadingPreview || previewHostStale || !previewMatchesCurrent || Boolean(previewError)}
          onCancel={() => { if (!actionBusy) setConfirmStartOpen(false); }}
          onConfirm={() => void handleConfirmStart()}
        />,
        document.body,
      )}

      {confirmCancelOpen && displayJob && createPortal(
        <ConfirmModal
          title="确认取消端口绑定维护？"
          description={`核心：${maskedCoreName} (${coreId})`}
          privacyMode={privacyMode}
          body={displayJob.state === "provisioning"
            ? "当前正在写入模拟器配置，取消维护将中止当前操作并进入「需要恢复」状态，需再执行恢复以确认实例退出及脚本还原。"
            : "取消维护后将停止后续节点的写入任务，并恢复调度中心原运行状态。"}
          confirmText="确认取消维护"
          busy={actionBusy === "cancel"}
          onCancel={() => { if (!actionBusy) setConfirmCancelOpen(false); }}
          onConfirm={() => void handleConfirmCancel()}
        />,
        document.body,
      )}

      {quitTarget && createPortal(
        <ConfirmModal
          title={(
            <>
              确认手动退出节点{" "}
              <span className="privacy-node-name">{nodeDisplayName(nodes, quitTarget.core_id, quitTarget.node_id)}</span>
              ？
            </>
          )}
          description={(
            <>
              节点 <span className="privacy-node-name">{quitTarget.node_key}</span>
            </>
          )}
          privacyMode={privacyMode}
          body={(
            <NodeActionImpactBody
              body="退出该运行中业务节点以释放并发槽位供端口绑定使用。此操作会向真实 LDPlayer 发送退出指令。"
              impact={quitImpact}
              error={quitImpactError}
            />
          )}
          confirmText="确认退出并复检"
          busy={actionBusy === "quit"}
          onCancel={() => { if (!actionBusy) setQuitTarget(null); }}
          onConfirm={() => void handleConfirmQuitNode()}
        />,
        document.body,
      )}
    </>
  );
}

export function RouteAllocationModal({
  coreId,
  coreName,
  slots,
  initialStrategy,
  privacyMode,
  onApplied,
  onClose,
}: {
  coreId: string;
  coreName: string;
  slots: readonly ProxySlotBindingConfig[];
  initialStrategy: ProxyAllocationStrategy;
  privacyMode: boolean;
  onApplied: (result: ProxyBindingRoutesResponse) => Promise<void> | void;
  onClose: () => void;
}) {
  const [includeDirect, setIncludeDirect] = useState(true);
  const [switchToExplicitOnly, setSwitchToExplicitOnly] = useState(initialStrategy !== "explicit_only");
  const [rebalanceNodeIds, setRebalanceNodeIds] = useState<number[]>([]);
  const [routeOverrides, setRouteOverrides] = useState<Record<string, string>>({});
  const [previewState, setPreviewState] = useState<{ signature: string; data: ProxyBindingPreviewResponse } | null>(null);
  const [loading, setLoading] = useState(true);
  const [previewError, setPreviewError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const [applying, setApplying] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const requestIdRef = useRef(0);
  const previewAbortRef = useRef<AbortController | null>(null);

  const selectableSlots = useMemo(
    () => filterSelectableSlotsForRoutes(slots, includeDirect),
    [includeDirect, slots],
  );

  const currentPreviewSignature = useMemo(() => JSON.stringify({
    coreId,
    include_direct: includeDirect,
    switch_to_explicit_only: switchToExplicitOnly,
    rebalance_node_ids: [...rebalanceNodeIds].sort((left, right) => left - right),
    route_overrides: Object.entries(routeOverrides).sort(([left], [right]) => left.localeCompare(right)),
  }), [coreId, includeDirect, rebalanceNodeIds, routeOverrides, switchToExplicitOnly]);

  const preview = previewState?.data ?? null;
  const previewMatchesCurrent = Boolean(previewState && previewState.signature === currentPreviewSignature);

  const loadPreview = useCallback(async () => {
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;
    const requestId = ++requestIdRef.current;
    const requestSignature = currentPreviewSignature;
    setLoading(true);
    setPreviewError("");
    try {
      const next = await previewProxyBindings(coreId, {
        mode: "routes_only",
        include_direct: includeDirect,
        switch_to_explicit_only: switchToExplicitOnly,
        rebalance_node_ids: rebalanceNodeIds,
        route_overrides: routeOverrides,
      }, controller.signal);
      if (controller.signal.aborted || requestId !== requestIdRef.current) return;
      setPreviewState({ signature: requestSignature, data: next });
    } catch (err) {
      if (controller.signal.aborted || requestId !== requestIdRef.current) return;
      setPreviewState(null);
      setPreviewError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      if (!controller.signal.aborted && requestId === requestIdRef.current) {
        setLoading(false);
      }
    }
  }, [coreId, currentPreviewSignature, includeDirect, privacyMode, rebalanceNodeIds, routeOverrides, switchToExplicitOnly]);

  useEffect(() => {
    void loadPreview();
    return () => {
      previewAbortRef.current?.abort();
    };
  }, [loadPreview]);

  function toggleRebalanceAll(enable: boolean) {
    if (!preview) return;
    setSubmitError("");
    setRouteOverrides({});
    if (enable) {
      setRebalanceNodeIds(
        preview.nodes.filter((item) => item.port !== null).map((item) => item.node_id),
      );
    } else {
      setRebalanceNodeIds([]);
    }
  }

  function toggleNodeRebalance(nodeId: number, checked: boolean) {
    setSubmitError("");
    setRouteOverrides((current) => {
      const key = String(nodeId);
      if (!(key in current)) return current;
      const next = { ...current };
      delete next[key];
      return next;
    });
    setRebalanceNodeIds((current) => (
      checked
        ? Array.from(new Set([...current, nodeId]))
        : current.filter((id) => id !== nodeId)
    ));
  }

  function setNodeOverride(nodeId: number, slotId: string) {
    setSubmitError("");
    setRebalanceNodeIds((current) => current.filter((id) => id !== nodeId));
    setRouteOverrides((current) => {
      const key = String(nodeId);
      if (!slotId) {
        const next = { ...current };
        delete next[key];
        return next;
      }
      return { ...current, [key]: slotId };
    });
  }

  async function confirmApply() {
    if (!preview || !previewMatchesCurrent || previewError || loading || applying) return;
    try {
      setApplying(true);
      setSubmitError("");
      const result = await updateProxyBindingRoutes(coreId, {
        mode: "routes_only",
        plan_revision: preview.plan_revision,
        include_direct: includeDirect,
        switch_to_explicit_only: switchToExplicitOnly,
        rebalance_node_ids: rebalanceNodeIds,
        route_overrides: routeOverrides,
      });
      setConfirmOpen(false);
      await onApplied(result);
    } catch (err) {
      setConfirmOpen(false);
      setSubmitError(formatBindingErrorMessage(err, privacyMode));
      void loadPreview();
    } finally {
      setApplying(false);
    }
  }

  const maskedCoreName = maskIpsInText(coreName || coreId, privacyMode);
  const changedNodes = (preview?.nodes ?? []).filter(
    (item) => item.route_action === "assign" || item.route_action === "change",
  );
  const strategyChanging = switchToExplicitOnly && initialStrategy !== "explicit_only";
  const hasConflicts = Boolean(preview && preview.conflicts.length > 0);
  const canApply = Boolean(
    preview
    && previewMatchesCurrent
    && !previewError
    && !loading
    && !applying
    && !hasConflicts
    && (changedNodes.length > 0 || strategyChanging),
  );
  const maxDistributionCount = Math.max(
    1,
    ...(preview?.slot_distribution ?? []).map((slot) => Math.max(slot.before_count, slot.after_count)),
  );
  const visibleDistribution = (preview?.slot_distribution ?? []).filter((slot) => (
    selectableSlots.some((item) => item.slot_id === slot.slot_id)
    || slot.before_count > 0
    || slot.after_count > 0
  ));

  return (
    <>
      <ModalShell
        className="proxy-binding-modal"
        onClose={() => { if (!applying && !confirmOpen) onClose(); }}
      >
        <div className="modal-header">
          <div>
            <h2>线路均摊分配与热改线</h2>
            <p className="mono">{maskedCoreName} ({coreId})</p>
          </div>
          <button
            className="icon-button"
            type="button"
            title="关闭"
            aria-label="关闭"
            disabled={applying}
            onClick={onClose}
          >
            <X size={18} />
          </button>
        </div>

        <div className="proxy-route-toolbar">
          <div className="proxy-binding-toggles">
            <label className="inline-check">
              <input
                type="checkbox"
                checked={includeDirect}
                disabled={applying}
                onChange={(event) => {
                  const checked = event.target.checked;
                  setSubmitError("");
                  setIncludeDirect(checked);
                  if (!checked) {
                    const directIds = new Set(slots.filter((s) => s.egress_type === "direct").map((s) => s.slot_id));
                    setRouteOverrides((cur) => Object.fromEntries(
                      Object.entries(cur).filter(([, slotId]) => !directIds.has(slotId)),
                    ));
                  }
                }}
              />
              包含直连槽位
            </label>
            <label className="inline-check">
              <input
                type="checkbox"
                checked={initialStrategy === "explicit_only" || switchToExplicitOnly}
                disabled={applying || initialStrategy === "explicit_only"}
                onChange={(event) => {
                  setSubmitError("");
                  setSwitchToExplicitOnly(event.target.checked);
                }}
              />
              {initialStrategy === "explicit_only" ? "已为仅显式绑定策略" : "同时切换为仅显式绑定"}
            </label>
          </div>
          <div className="proxy-route-quick-actions">
            <button
              className="secondary-button"
              type="button"
              disabled={!preview || applying}
              onClick={() => toggleRebalanceAll(true)}
            >
              全部重新均摊
            </button>
            <button
              className="secondary-button"
              type="button"
              disabled={!preview || applying || (rebalanceNodeIds.length === 0 && Object.keys(routeOverrides).length === 0)}
              onClick={() => toggleRebalanceAll(false)}
            >
              仅补未固定线路
            </button>
          </div>
        </div>

        {initialStrategy === "legacy_modulo" && !switchToExplicitOnly && (
          <div className="proxy-modal-signal-alert" role="status">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>当前为旧版取模策略，若不切换为仅显式绑定，固定线路覆盖不会改变实际出口。</span>
          </div>
        )}

        {submitError && <div className="form-error" role="alert">{submitError}</div>}
        {previewError && <div className="form-error" role="alert">{previewError}</div>}

        {loading && !preview ? (
          <div className="loading-state">正在计算线路分布方案...</div>
        ) : preview ? (
          <div className="proxy-route-body">
            {preview.conflicts.length > 0 && (
              <div className="form-error" role="alert">
                <div>
                  {preview.conflicts.map((conflict, idx) => (
                    <div key={`${conflict.type}-${idx}`}>{formatBindingConflict(conflict)}</div>
                  ))}
                </div>
              </div>
            )}

            <div className="proxy-slot-dist-panel">
              <div className="proxy-slot-dist-title mono">
                各线路节点分布（分配前 → 分配后）
              </div>
              {visibleDistribution.length === 0 ? (
                <div className="proxy-v2-muted mono">暂无可用的启用线路槽位</div>
              ) : (
                <div className="proxy-slot-dist-grid">
                  {visibleDistribution.map((slot) => {
                    const delta = slot.after_count - slot.before_count;
                    const widthPct = Math.round((slot.after_count / maxDistributionCount) * 100);
                    return (
                      <div className="proxy-slot-dist-item" key={slot.slot_id}>
                        <div className="proxy-slot-dist-head">
                          <strong>{maskIpsInText(slot.egress_name || slot.egress_id, privacyMode)}</strong>
                          <span className="mono tabular-nums">
                            {slot.before_count} → {slot.after_count}
                            {delta !== 0 ? ` (${delta > 0 ? `+${delta}` : delta})` : ""}
                          </span>
                        </div>
                        <div className="proxy-slot-dist-bar">
                          <div className="proxy-slot-dist-fill" style={{ width: `${widthPct}%` }} />
                        </div>
                        <span className="proxy-slot-dist-nodes mono tabular-nums">
                          {slot.after_node_ids.length > 0
                            ? `节点 ${slot.after_node_ids.join(", ")}`
                            : `${slot.slot_id} · 空闲`}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="proxy-route-node-list">
              <div className="proxy-route-head mono">
                <span>节点与端口</span>
                <span>重摊</span>
                <span>当前线路</span>
                <span>目标线路（可微调）</span>
                <span>变更</span>
              </div>
              {preview.nodes.map((item) => {
                const actionMeta = bindingRouteActionMeta(item.route_action);
                const overrideVal = routeOverrides[String(item.node_id)] ?? "";
                const isRebalancing = rebalanceNodeIds.includes(item.node_id);
                const unmapped = item.port === null;
                return (
                  <div className="proxy-route-row" key={item.node_id}>
                    <div className="proxy-binding-node-cell">
                      <strong className="privacy-node-name">{item.name || `节点 ${item.node_id}`}</strong>
                      <span className="mono tabular-nums">
                        #{item.node_id} · {item.port !== null ? `:${item.port}` : "未绑端口"}
                      </span>
                    </div>
                    <label className="proxy-route-rebalance-check" title={unmapped ? "需先分配端口" : "勾选后将重新按均摊算法分配线路"}>
                      <input
                        type="checkbox"
                        aria-label={`重新均衡节点 ${item.node_id}`}
                        checked={isRebalancing}
                        disabled={unmapped || applying}
                        onChange={(event) => toggleNodeRebalance(item.node_id, event.target.checked)}
                      />
                    </label>
                    <span className="proxy-route-current">
                      {maskIpsInText(item.current_egress_name || item.current_slot_id || "未固定", privacyMode)}
                    </span>
                    <div className="proxy-route-select-cell">
                      <select
                        aria-label={`节点 ${item.node_id} 目标线路`}
                        value={overrideVal}
                        disabled={unmapped || applying}
                        onChange={(event) => setNodeOverride(item.node_id, event.target.value)}
                      >
                        <option value="">
                          {item.planned_egress_name || item.planned_slot_id
                            ? `自动：${maskIpsInText(item.planned_egress_name || item.planned_slot_id || "", privacyMode)}`
                            : "自动分配"}
                        </option>
                        {selectableSlots.map((slot) => {
                          const dist = preview.slot_distribution.find((d) => d.slot_id === slot.slot_id);
                          const label = maskIpsInText(dist?.egress_name || slot.egress_id || slot.slot_id, privacyMode);
                          const typeTag = slot.egress_type === "direct" ? " [直连]" : "";
                          return (
                            <option key={slot.slot_id} value={slot.slot_id}>
                              {label} ({slot.slot_id}){typeTag}
                            </option>
                          );
                        })}
                      </select>
                    </div>
                    <span className={`proxy-type-tag mono is-${actionMeta.tone}`}>{actionMeta.label}</span>
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}

        <div className="proxy-route-footer">
          <span className="proxy-route-footer-note mono tabular-nums">
            <CheckCircle2 size={14} aria-hidden="true" />
            将变更 {changedNodes.length} 台节点线路{strategyChanging ? "并切换为仅显式绑定" : ""} · 不启动模拟器
          </span>
          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" data-modal-focus onClick={onClose} disabled={applying}>
              取消
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={!canApply}
              onClick={() => setConfirmOpen(true)}
            >
              应用线路分配
            </button>
          </div>
        </div>
      </ModalShell>

      {confirmOpen && preview && createPortal(
        <ConfirmModal
          title="确认热更新节点线路？"
          description={`核心：${maskedCoreName} (${coreId})`}
          privacyMode={privacyMode}
          body={(
            <div className="action-impact-body">
              <p>
                {initialStrategy === "legacy_modulo" && !switchToExplicitOnly
                  ? "当前为旧版取模策略，本次仅保存固定线路配置，不会改变实际出口。"
                  : "已有 TCP 连接沿用原线路，新连接立即使用新线路；全程不启动模拟器、不走 ADB。"}
              </p>
              <div className="action-impact-panel mono">
                <span>本次变更线路节点：{changedNodes.length} 台</span>
                {strategyChanging && <span>策略变更：将切换为仅显式绑定 (explicit_only)</span>}
              </div>
            </div>
          )}
          confirmText="确认应用"
          busy={applying}
          onCancel={() => { if (!applying) setConfirmOpen(false); }}
          onConfirm={() => void confirmApply()}
        />,
        document.body,
      )}
    </>
  );
}
