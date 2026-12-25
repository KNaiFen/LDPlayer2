import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  RefreshCw,
  Sparkles,
  Undo2,
  X,
} from "lucide-react";
import { fetchNodes } from "../../api";
import type { NodeInfo } from "../../types";
import { ModalShell } from "../shared/ui";
import { ConfigGuardSection } from "./ConfigGuardSection";
import { MemoryMonitorSection } from "./MemoryMonitorSection";
import { OpsPreviewSummary } from "./OpsJobCreatorModal";
import {
  createOpsJobs,
  fetchOpsCoreAdblock,
  fetchOpsJobDetail,
  fetchOpsJobs,
  previewOpsJobs,
} from "./api";
import {
  buildGuestTrimPayload,
  buildHostAdblockPayload,
  extractAdblockConflicts,
  formatAdblockJsonValue,
  formatOpsCompactTimestamp,
  formatOpsInspectError,
  formatOpsQueueError,
  formatShortJobId,
  isLatestRequest,
  normalizeAdblockKey,
  normalizeFirewallRule,
  resolveGuestTrimActionLabel,
  resolveOpsStateMeta,
  resolveVerifiedRuntimeModeMeta,
  summarizeAdblockDetail,
  summarizeLatestGuestTrimByNode,
} from "./logic";
import type {
  GuestTrimAction,
  GuestTrimTier,
  NodeGuestTrimSummary,
  OpsAdblockAuditResponse,
  OpsAdblockConflictItem,
  OpsHealthResponse,
  OpsPreviewResponse,
  OpsRequest,
} from "./types";

type PendingAction = {
  title: string;
  description: string;
  confirmText: string;
  danger?: boolean;
  payload: OpsRequest;
};

type CopySlot = "apply" | "remove" | null;

async function copyTextSafe(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fallback below.
    }
  }
  if (typeof document === "undefined") return false;
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "true");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";
  document.body.appendChild(textarea);
  try {
    textarea.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    textarea.remove();
  }
}

export function OptimizerTab({
  health,
  onOpenQueue,
  onOpsChanged,
}: {
  health: OpsHealthResponse | null;
  onOpenQueue?: () => void;
  onOpsChanged?: () => void;
}) {
  const coreIds = useMemo(
    () => Object.keys(health?.cores ?? {}).sort((a, b) => a.localeCompare(b)),
    [health?.cores],
  );
  const [selectedCoreId, setSelectedCoreId] = useState<string>(() => coreIds[0] ?? "");

  useEffect(() => {
    if (coreIds.length === 0) return;
    if (!selectedCoreId || !coreIds.includes(selectedCoreId)) {
      setSelectedCoreId(coreIds[0]);
    }
  }, [coreIds, selectedCoreId]);

  const [adblock, setAdblock] = useState<OpsAdblockAuditResponse | null>(null);
  const [adblockLoading, setAdblockLoading] = useState(false);
  const [adblockError, setAdblockError] = useState("");
  const [adblockConflicts, setAdblockConflicts] = useState<OpsAdblockConflictItem[]>([]);
  const [adblockConflictJobId, setAdblockConflictJobId] = useState<string | null>(null);
  const [adblockExpanded, setAdblockExpanded] = useState(false);
  const [trimListExpanded, setTrimListExpanded] = useState(false);
  const adblockUserToggledCoreRef = useRef<string>("");

  const [coreNodes, setCoreNodes] = useState<NodeInfo[]>([]);
  const [trimHistory, setTrimHistory] = useState<Record<string, NodeGuestTrimSummary>>({});
  const [nodesLoading, setNodesLoading] = useState(false);
  const [nodesError, setNodesError] = useState("");

  const [selectedNodeIds, setSelectedNodeIds] = useState<number[]>([]);
  const [trimTier, setTrimTier] = useState<GuestTrimTier>(3);
  const [stopUnusedDaemons, setStopUnusedDaemons] = useState(false);
  const [disableAudioHal, setDisableAudioHal] = useState(false);
  const [immersiveStatusBar, setImmersiveStatusBar] = useState(false);
  const [trimConcurrency, setTrimConcurrency] = useState(4);

  const [copiedSlot, setCopiedSlot] = useState<CopySlot>(null);
  const [guardRefreshNonce, setGuardRefreshNonce] = useState(0);
  const [notice, setNotice] = useState<{ tone: "success" | "info" | "warning"; text: string; jobIds?: string[] } | null>(null);

  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");

  const mountedRef = useRef(true);
  const adblockControllerRef = useRef<AbortController | null>(null);
  const adblockReqIdRef = useRef(0);
  const trimControllerRef = useRef<AbortController | null>(null);
  const trimReqIdRef = useRef(0);
  const previewControllerRef = useRef<AbortController | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      adblockControllerRef.current?.abort();
      trimControllerRef.current?.abort();
      previewControllerRef.current?.abort();
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  const loadAdblock = useCallback(async (coreId: string) => {
    adblockControllerRef.current?.abort();
    if (!coreId) {
      setAdblock(null);
      setAdblockError("");
      setAdblockConflicts([]);
      setAdblockConflictJobId(null);
      return;
    }
    const controller = new AbortController();
    adblockControllerRef.current = controller;
    const reqId = ++adblockReqIdRef.current;
    setAdblockLoading(true);
    setAdblockError("");

    try {
      const [auditRes, recentAdblockJobs] = await Promise.allSettled([
        fetchOpsCoreAdblock(coreId, controller.signal),
        fetchOpsJobs({ core_id: coreId, kind: "host_adblock", limit: 3 }, controller.signal),
      ]);
      if (!mountedRef.current || !isLatestRequest(reqId, adblockReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      if (auditRes.status === "fulfilled") {
        setAdblock(auditRes.value);
        setAdblockError("");
      } else {
        setAdblock(null);
        setAdblockError(formatOpsInspectError(auditRes.reason, "adblock"));
      }

      let foundConflicts: OpsAdblockConflictItem[] = [];
      let conflictJobId: string | null = null;
      if (recentAdblockJobs.status === "fulfilled") {
        const failedJob = recentAdblockJobs.value.items.find(
          (job) => job.status === "failed" || job.status === "recovery_required",
        );
        if (failedJob) {
          try {
            const detail = await fetchOpsJobDetail(failedJob.id, controller.signal);
            if (!mountedRef.current || !isLatestRequest(reqId, adblockReqIdRef.current, controller.signal.aborted)) {
              return;
            }
            for (const item of detail.items) {
              const extracted = extractAdblockConflicts(item.result);
              if (extracted.length > 0) {
                foundConflicts = extracted;
                conflictJobId = failedJob.id;
                break;
              }
            }
          } catch {
            // Best-effort conflict enrichment; ignore.
          }
        }
      }
      if (mountedRef.current && isLatestRequest(reqId, adblockReqIdRef.current, controller.signal.aborted)) {
        setAdblockConflicts(foundConflicts);
        setAdblockConflictJobId(conflictJobId);
      }
    } finally {
      if (mountedRef.current && reqId === adblockReqIdRef.current) {
        setAdblockLoading(false);
      }
    }
  }, []);

  const loadTrimData = useCallback(async (coreId: string) => {
    trimControllerRef.current?.abort();
    if (!coreId) {
      setCoreNodes([]);
      setTrimHistory({});
      setNodesError("");
      return;
    }
    const controller = new AbortController();
    trimControllerRef.current = controller;
    const reqId = ++trimReqIdRef.current;
    setNodesLoading(true);
    setNodesError("");

    try {
      const [nodesRes, jobsRes] = await Promise.allSettled([
        fetchNodes(controller.signal),
        fetchOpsJobs({ core_id: coreId, kind: "guest_trim", limit: 15 }, controller.signal),
      ]);
      if (!mountedRef.current || !isLatestRequest(reqId, trimReqIdRef.current, controller.signal.aborted)) {
        return;
      }

      if (nodesRes.status === "fulfilled") {
        const filtered = nodesRes.value.nodes
          .filter((node) => (node.core_id ?? "default") === coreId && (node.node_id ?? node.index) <= 999)
          .sort((a, b) => (a.node_id ?? a.index) - (b.node_id ?? b.index));
        setCoreNodes(filtered);
        setNodesError("");
      } else {
        setCoreNodes([]);
        setNodesError(nodesRes.reason instanceof Error ? nodesRes.reason.message : "节点列表加载失败");
      }

      if (jobsRes.status === "fulfilled" && jobsRes.value.items.length > 0) {
        const topJobs = jobsRes.value.items.slice(0, 6);
        const detailResults = await Promise.allSettled(
          topJobs.map((job) => fetchOpsJobDetail(job.id, controller.signal)),
        );
        if (!mountedRef.current || !isLatestRequest(reqId, trimReqIdRef.current, controller.signal.aborted)) {
          return;
        }
        const details = detailResults
          .filter((entry): entry is PromiseFulfilledResult<Awaited<ReturnType<typeof fetchOpsJobDetail>>> => entry.status === "fulfilled")
          .map((entry) => entry.value);
        setTrimHistory(summarizeLatestGuestTrimByNode(details));
      } else {
        setTrimHistory({});
      }
    } finally {
      if (mountedRef.current && reqId === trimReqIdRef.current) {
        setNodesLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    setSelectedNodeIds([]);
    setAdblockExpanded(false);
    setTrimListExpanded(false);
    adblockUserToggledCoreRef.current = "";
    if (!selectedCoreId) return;
    void loadAdblock(selectedCoreId);
    void loadTrimData(selectedCoreId);
  }, [loadAdblock, loadTrimData, selectedCoreId]);

  const normalizedKeys = useMemo(
    () => (adblock?.keys ?? []).map((row) => normalizeAdblockKey(row)),
    [adblock?.keys],
  );
  const normalizedRules = useMemo(
    () => (adblock?.firewall?.rules ?? []).map((row) => normalizeFirewallRule(row)),
    [adblock?.firewall?.rules],
  );
  const adblockSummary = useMemo(
    () => summarizeAdblockDetail(adblock, adblockConflicts.length),
    [adblock, adblockConflicts.length],
  );

  useEffect(() => {
    if (!adblock || adblockUserToggledCoreRef.current === selectedCoreId) return;
    setAdblockExpanded(!adblockSummary.isClean);
  }, [adblock, adblockSummary.isClean, selectedCoreId]);
  const coreOnline = selectedCoreId ? Boolean(health?.cores?.[selectedCoreId]?.online) : false;
  const runtimeModeMeta = resolveVerifiedRuntimeModeMeta(adblock?.verified_runtime_mode);

  const selectableNodeIds = useMemo(
    () => coreNodes.map((node) => node.node_id ?? node.index),
    [coreNodes],
  );
  const allSelected = selectableNodeIds.length > 0 && selectableNodeIds.every((id) => selectedNodeIds.includes(id));

  function toggleNodeSelection(nodeId: number) {
    setSelectedNodeIds((current) =>
      current.includes(nodeId) ? current.filter((id) => id !== nodeId) : [...current, nodeId].sort((a, b) => a - b),
    );
  }

  function selectAllNodes() {
    setSelectedNodeIds(selectableNodeIds);
  }

  function clearNodeSelection() {
    setSelectedNodeIds([]);
  }

  async function handleCopyCommand(slot: "apply" | "remove", command: string) {
    if (!command) return;
    const ok = await copyTextSafe(command);
    if (!mountedRef.current) return;
    if (ok) {
      setCopiedSlot(slot);
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        if (mountedRef.current) setCopiedSlot(null);
      }, 1800);
    } else {
      setNotice({ tone: "warning", text: "剪贴板不可用，请手动选中命令复制。" });
    }
  }

  async function openActionPreview(action: PendingAction) {
    previewControllerRef.current?.abort();
    const controller = new AbortController();
    previewControllerRef.current = controller;
    setPendingAction(action);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    setPreviewLoading(true);
    try {
      const result = await previewOpsJobs(action.payload, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewData(result);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewError(formatOpsQueueError(err, "preview"));
    } finally {
      if (mountedRef.current && previewControllerRef.current === controller) {
        setPreviewLoading(false);
      }
    }
  }

  function closePendingModal() {
    if (submitBusy) return;
    previewControllerRef.current?.abort();
    setPendingAction(null);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    setPreviewLoading(false);
  }

  async function confirmPendingAction() {
    if (!pendingAction || submitBusy || previewLoading || !previewData?.ok) return;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(pendingAction.payload);
      if (!mountedRef.current) return;
      const ids = created.jobs.map((job) => job.id);
      setPendingAction(null);
      setPreviewData(null);
      setNotice({
        tone: "success",
        text: `已提交 ${pendingAction.title}（${ids.map(formatShortJobId).join("、")}）。`,
        jobIds: ids,
      });
      onOpsChanged?.();
      if (pendingAction.payload.kind === "guest_trim") {
        void loadTrimData(selectedCoreId);
      } else if (pendingAction.payload.kind === "host_adblock") {
        void loadAdblock(selectedCoreId);
      }
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  function requestAdblockAction(action: "apply" | "restore") {
    if (!selectedCoreId) return;
    const payload = buildHostAdblockPayload({ coreId: selectedCoreId, action });
    const isRestore = action === "restore";
    void openActionPreview({
      title: isRestore ? "条件回滚 8 键去广告" : "应用 8 键去广告",
      description: isRestore
        ? `Core: ${selectedCoreId}（仅当 8 键未被外部修改时恢复首次账本原值，冲突将中止并回报）`
        : `Core: ${selectedCoreId}（宿主机独占模式，执行前需全部实例停止）`,
      confirmText: isRestore ? "确认回滚 8 键" : "确认应用 8 键",
      danger: isRestore,
      payload,
    });
  }

  function requestGuestTrimAction(action: GuestTrimAction) {
    if (!selectedCoreId || selectedNodeIds.length === 0) return;
    const targets = selectedNodeIds.map((node_id) => ({ core_id: selectedCoreId, node_id }));
    const payload = buildGuestTrimPayload({
      targets,
      action,
      tier: action === "restore" ? undefined : trimTier,
      stopUnusedDaemons: action === "apply" ? stopUnusedDaemons : undefined,
      disableAudioHal: action === "apply" ? disableAudioHal : undefined,
      immersiveStatusBar: action === "apply" ? immersiveStatusBar : undefined,
      maintenanceConcurrency: trimConcurrency,
    });
    const label = resolveGuestTrimActionLabel(action);
    const tierSuffix = action === "restore" ? "" : ` · Tier ${trimTier}`;
    const extras: string[] = [];
    if (action === "apply") {
      if (stopUnusedDaemons) extras.push("停用闲置守护进程");
      if (disableAudioHal) extras.push("禁用音频 HAL（安全保留 audioserver）");
      if (immersiveStatusBar) extras.push("沉浸式状态栏");
    }
    const extrasSuffix = extras.length > 0 ? ` · 附加项：${extras.join("、")}` : "";
    void openActionPreview({
      title: `客机裁剪：${label}${tierSuffix}`,
      description: `Core: ${selectedCoreId} · 目标节点 ${selectedNodeIds.map((id) => `#${id}`).join(", ")}（并发上限 ${trimConcurrency}）${extrasSuffix}`,
      confirmText: `确认${label}`,
      danger: action === "restore",
      payload,
    });
  }

  function refreshAll() {
    if (!selectedCoreId) return;
    setGuardRefreshNonce((nonce) => nonce + 1);
    void loadAdblock(selectedCoreId);
    void loadTrimData(selectedCoreId);
  }

  if (coreIds.length === 0) {
    return (
      <section className="ops-placeholder-panel" aria-live="polite">
        <div className="ops-placeholder-inner">
          <h2>模拟器优化</h2>
          <p>暂无已配置的 Core 节点，请先在设置中配置并连接 Core。</p>
        </div>
      </section>
    );
  }

  return (
    <div className="ops-optimizer">
      {notice && (
        <div className={`ops-notice is-${notice.tone}`} role="status">
          <div className="ops-notice-content">
            <span>{notice.text}</span>
            {notice.jobIds && notice.jobIds.length > 0 && onOpenQueue && (
              <button
                className="secondary-button ops-inline-retry"
                type="button"
                onClick={onOpenQueue}
              >
                前往任务队列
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

      {/* Top Core Context Strip */}
      <div className="ops-summary-strip ops-optimizer-toolbar">
        <div className="ops-summary-lead">
          <h2 className="ops-section-title">模拟器优化</h2>
          <label className="ops-inline-core-select">
            <span>目标 Core</span>
            <select
              className="ops-select"
              value={selectedCoreId}
              onChange={(event) => setSelectedCoreId(event.target.value)}
            >
              {coreIds.map((id) => (
                <option key={id} value={id}>{id}</option>
              ))}
            </select>
          </label>
          <span className={`ops-online-chip ${coreOnline ? "is-online" : "is-offline"}`}>
            <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
            <span>{coreOnline ? "在线" : "离线"}</span>
          </span>
          {adblock && (
            <span className={`ops-runtime-mode-chip ${runtimeModeMeta.className}`} title="只读实机核验运行模式">
              <span className={`sq ${runtimeModeMeta.squareTone}`} aria-hidden="true" />
              <span>{runtimeModeMeta.label}</span>
            </span>
          )}
        </div>
        <div className="ops-summary-actions">
          <button
            className={`secondary-button ops-compact-btn ${adblockLoading || nodesLoading ? "is-refreshing" : ""}`.trim()}
            type="button"
            disabled={adblockLoading || nodesLoading}
            onClick={refreshAll}
          >
            <RefreshCw size={14} aria-hidden="true" />
            <span>刷新审计</span>
          </button>
        </div>
      </div>

      {/* VM Config Guard Section */}
      <ConfigGuardSection
        coreId={selectedCoreId}
        coreOnline={coreOnline}
        refreshNonce={guardRefreshNonce}
        onChanged={onOpsChanged}
      />

      {/* Scheme 1: Memory Pressure & RAM Quota Comparison */}
      <MemoryMonitorSection
        coreId={selectedCoreId}
        coreOnline={coreOnline}
        refreshNonce={guardRefreshNonce}
      />

      {/* Upper Section: Host Adblock & Persistent Firewall */}
      <section className="ops-section ops-opt-section" aria-labelledby="ops-adblock-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-adblock-heading" className="ops-opt-heading">宿主机去广告 &amp; 防火墙</h3>
            {adblock && (
              <div className="ops-opt-status-tags">
                <span className={`ops-state-chip ${adblock.config_applied ? "is-succeeded" : "is-degraded"}`}>
                  <span className={`sq ${adblock.config_applied ? "green" : "yellow"}`} aria-hidden="true" />
                  <span>{adblock.config_applied ? "8 键已对齐" : "待对齐"}</span>
                </span>
                <span className="ops-cursor-hint">
                  {adblock.ledger_present ? "存在回滚账本" : "无回滚账本"}
                </span>
              </div>
            )}
          </div>
          <div className="ops-opt-actions">
            <button
              className="dark-button ops-compact-btn"
              type="button"
              disabled={!coreOnline || adblockLoading}
              onClick={() => requestAdblockAction("apply")}
            >
              <Sparkles size={13} aria-hidden="true" />
              <span>应用 8 键去广告</span>
            </button>
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              disabled={!coreOnline || adblockLoading || !adblock?.ledger_present}
              title={!adblock?.ledger_present ? "当前无回滚账本" : "条件回滚 8 键至首次账本原值"}
              onClick={() => requestAdblockAction("restore")}
            >
              <Undo2 size={13} aria-hidden="true" />
              <span>条件回滚 8 键</span>
            </button>
          </div>
        </div>

        {adblockError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{adblockError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadAdblock(selectedCoreId)}
            >
              重试
            </button>
          </div>
        )}

        {adblockConflicts.length > 0 && (
          <div className="ops-opt-conflicts" role="alert">
            <div className="ops-opt-conflicts-head">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>
                最近去广告回滚检测到键冲突
                {adblockConflictJobId ? `（任务 ${formatShortJobId(adblockConflictJobId)}）` : ""}
              </span>
            </div>
            <div className="ops-opt-conflict-list">
              {adblockConflicts.map((item) => (
                <div className="ops-opt-conflict-row mono" key={item.key}>
                  <strong>{item.key}</strong>
                  <span>当前：{item.current_json ?? "缺失"}</span>
                  <span>账本：{item.applied_json ?? "—"}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {adblockLoading && !adblock ? (
          <div className="ops-skeleton-rows" aria-label="正在读取去广告与防火墙审计">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : adblock ? (
          <>
            <div className="ops-collapse-summary-bar tabular-nums" role="region" aria-label="宿主机去广告与防火墙汇总">
              <div className="ops-collapse-meta">
                <span className={`ops-collapse-stat ${adblockSummary.mismatchedKeys > 0 || !adblock.config_applied ? "is-warn" : "is-ok"}`}>
                  8 键已对齐 <strong>{adblockSummary.matchedKeys}/{adblockSummary.totalKeys}</strong>
                </span>
                <span className="ops-collapse-sep" aria-hidden="true">·</span>
                <span className={`ops-collapse-stat ${adblockSummary.conflictRules > 0 ? "is-alert" : ""}`}>
                  防火墙生效 <strong>{adblockSummary.activeRules}/{adblockSummary.totalRules}</strong>
                  {adblockSummary.conflictRules > 0 ? `（${adblockSummary.conflictRules} 条需核对）` : adblockSummary.unconfiguredRules > 0 ? `（${adblockSummary.unconfiguredRules} 条未配置）` : ""}
                </span>
                {adblockConflicts.length > 0 && (
                  <>
                    <span className="ops-collapse-sep" aria-hidden="true">·</span>
                    <span className="ops-collapse-stat is-alert">
                      回滚冲突 <strong>{adblockConflicts.length}</strong>
                    </span>
                  </>
                )}
              </div>
              <button
                className="ops-collapse-toggle-btn"
                type="button"
                aria-expanded={adblockExpanded}
                onClick={() => {
                  adblockUserToggledCoreRef.current = selectedCoreId;
                  setAdblockExpanded((open) => !open);
                }}
              >
                {adblockExpanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                <span>{adblockExpanded ? "收起明细" : "展开明细"}</span>
              </button>
            </div>

            {adblockExpanded && (
              <>
                {/* 8-Key Audit Table */}
                <div className="ops-opt-table" role="table" aria-label="8 键去广告配置审计明细">
                  <div className="ops-opt-head is-keys" role="row">
                    <span role="columnheader">键名</span>
                    <span role="columnheader">当前值</span>
                    <span role="columnheader">目标值</span>
                    <span role="columnheader">匹配状态</span>
                  </div>
                  {normalizedKeys.length === 0 ? (
                    <div className="ops-group-empty">未返回配置键明细。</div>
                  ) : (
                    normalizedKeys.map((row) => (
                      <div className="ops-opt-row is-keys" key={row.key} role="row">
                        <span className="ops-opt-cell mono ops-opt-key" role="cell" data-label="键名">{row.key}</span>
                        <span className="ops-opt-cell mono" role="cell" data-label="当前值">
                          {formatAdblockJsonValue(row.value, row.present)}
                        </span>
                        <span className="ops-opt-cell mono" role="cell" data-label="目标值">
                          {formatAdblockJsonValue(row.expected, true)}
                        </span>
                        <span className="ops-opt-cell" role="cell" data-label="状态">
                          <span className={`ops-state-chip ${row.match ? "is-succeeded" : row.present ? "is-degraded" : "is-failed"}`}>
                            <span className={`sq ${row.match ? "green" : row.present ? "yellow" : "red"}`} aria-hidden="true" />
                            <span>{row.match ? "匹配" : row.present ? "不匹配" : "缺失"}</span>
                          </span>
                        </span>
                      </div>
                    ))
                  )}
                </div>

                {/* Firewall Rules Read-only Table */}
                <div className="ops-opt-subblock">
                  <div className="ops-opt-subhead">
                    <h4>持久化防火墙规则（只读检测）</h4>
                    {adblock.boundary_note && (
                      <span className="ops-opt-boundary">{adblock.boundary_note}</span>
                    )}
                  </div>

                  <div className="ops-opt-table" role="table" aria-label="持久化防火墙只读检测表">
                    <div className="ops-opt-head is-fw" role="row">
                      <span role="columnheader">规则名</span>
                      <span role="columnheader">程序路径匹配</span>
                      <span role="columnheader">启用</span>
                      <span role="columnheader">方向 / 动作</span>
                      <span role="columnheader">状态</span>
                    </div>
                    {normalizedRules.length === 0 ? (
                      <div className="ops-group-empty">暂无防火墙检测项。</div>
                    ) : (
                      normalizedRules.map((rule) => (
                        <div className="ops-opt-row is-fw" key={rule.name} role="row">
                          <span className="ops-opt-cell mono ops-opt-key" role="cell" data-label="规则名">{rule.name}</span>
                          <span
                            className="ops-opt-cell mono ops-opt-path"
                            role="cell"
                            data-label="路径"
                            title={rule.program.join(", ") || rule.expectedProgram}
                          >
                            {rule.exists
                              ? (rule.programMatched ? "匹配" : "路径不符")
                              : "未创建"}
                          </span>
                          <span className="ops-opt-cell" role="cell" data-label="启用">
                            {rule.exists ? (rule.enabled ? "已启用" : "已禁用") : "—"}
                          </span>
                          <span className="ops-opt-cell mono" role="cell" data-label="方向/动作">
                            {rule.exists ? `${rule.direction || "—"} / ${rule.action || "—"}` : "—"}
                          </span>
                          <span className="ops-opt-cell" role="cell" data-label="状态">
                            <span className={`ops-state-chip ${rule.match ? "is-succeeded" : rule.exists ? "is-degraded" : "is-stopped"}`}>
                              <span className={`sq ${rule.match ? "green" : rule.exists ? "yellow" : "gray"}`} aria-hidden="true" />
                              <span>{rule.match ? "已生效" : rule.exists ? "需核对" : "未配置"}</span>
                            </span>
                          </span>
                        </div>
                      ))
                    )}
                  </div>

                  {/* UAC Command Copy Strips */}
                  {adblock.firewall?.supported && (
                    <div className="ops-uac-commands">
                      <div className="ops-uac-row">
                        <span className="ops-uac-label">UAC 提权应用命令</span>
                        <code className="ops-uac-code mono">{adblock.firewall.apply_uac_command}</code>
                        <button
                          className={`secondary-button ops-compact-btn ops-copy-btn ${copiedSlot === "apply" ? "is-copied" : ""}`.trim()}
                          type="button"
                          onClick={() => void handleCopyCommand("apply", adblock.firewall.apply_uac_command)}
                        >
                          {copiedSlot === "apply" ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
                          <span>{copiedSlot === "apply" ? "已复制" : "复制"}</span>
                        </button>
                      </div>
                      <div className="ops-uac-row">
                        <span className="ops-uac-label">UAC 提权卸载命令</span>
                        <code className="ops-uac-code mono">{adblock.firewall.remove_uac_command}</code>
                        <button
                          className={`secondary-button ops-compact-btn ops-copy-btn ${copiedSlot === "remove" ? "is-copied" : ""}`.trim()}
                          type="button"
                          onClick={() => void handleCopyCommand("remove", adblock.firewall.remove_uac_command)}
                        >
                          {copiedSlot === "remove" ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
                          <span>{copiedSlot === "remove" ? "已复制" : "复制"}</span>
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </>
            )}
          </>
        ) : !adblockError ? (
          <div className="ops-group-empty">点击「刷新审计」读取去广告与防火墙状态。</div>
        ) : null}
      </section>

      {/* Lower Section: Guest Trim (Tier 1 / 2 / 3) */}
      <section className="ops-section ops-queue-section ops-opt-section" aria-labelledby="ops-guest-trim-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-guest-trim-heading" className="ops-opt-heading">客机裁剪（Tier 1 / 2 / 3）</h3>
            <span className="ops-cursor-hint tabular-nums">已选 {selectedNodeIds.length} / {coreNodes.length} 台</span>
          </div>
          <div className="ops-opt-actions">
            <button
              className="ghost-button ops-compact-btn"
              type="button"
              disabled={coreNodes.length === 0 || allSelected}
              onClick={selectAllNodes}
            >
              全选
            </button>
            <button
              className="ghost-button ops-compact-btn"
              type="button"
              disabled={selectedNodeIds.length === 0}
              onClick={clearNodeSelection}
            >
              清空
            </button>
          </div>
        </div>

        <div className="ops-trim-controls">
          <label className="ops-filter-field ops-filter-narrow">
            <span>裁剪层级</span>
            <select
              className="ops-select"
              value={trimTier}
              onChange={(event) => setTrimTier(Number(event.target.value) as GuestTrimTier)}
            >
              <option value={1}>Tier 1</option>
              <option value={2}>Tier 2</option>
              <option value={3}>Tier 3</option>
            </select>
          </label>
          <label className="ops-filter-field ops-filter-narrow">
            <span>维护并发</span>
            <input
              className="ops-input tabular-nums"
              type="number"
              min={1}
              max={12}
              value={trimConcurrency}
              onChange={(event) => {
                const parsed = Math.floor(Number(event.target.value));
                if (Number.isFinite(parsed)) {
                  setTrimConcurrency(Math.min(12, Math.max(1, parsed)));
                }
              }}
            />
          </label>
          <div className="ops-trim-toggles">
            <label className="sequence-toggle ops-trim-daemon-toggle">
              <input
                type="checkbox"
                checked={stopUnusedDaemons}
                onChange={(event) => setStopUnusedDaemons(event.target.checked)}
              />
              <span>停用闲置守护进程</span>
            </label>
            <label className="sequence-toggle ops-trim-daemon-toggle">
              <input
                type="checkbox"
                checked={disableAudioHal}
                onChange={(event) => setDisableAudioHal(event.target.checked)}
              />
              <span>禁用音频 HAL（安全保留 audioserver）</span>
            </label>
            <label className="sequence-toggle ops-trim-daemon-toggle">
              <input
                type="checkbox"
                checked={immersiveStatusBar}
                onChange={(event) => setImmersiveStatusBar(event.target.checked)}
              />
              <span>沉浸式状态栏</span>
            </label>
          </div>
          <div className="ops-trim-action-buttons">
            <button
              className="secondary-button ops-compact-btn"
              type="button"
              disabled={!coreOnline || selectedNodeIds.length === 0}
              title={selectedNodeIds.length === 0 ? "请先选择至少一个节点" : "执行只读 Audit（无副作用）"}
              onClick={() => requestGuestTrimAction("audit")}
            >
              只读审计
            </button>
            <button
              className="primary-button ops-compact-btn"
              type="button"
              disabled={!coreOnline || selectedNodeIds.length === 0}
              title={selectedNodeIds.length === 0 ? "请先选择至少一个节点" : `应用 Tier ${trimTier} 客机裁剪`}
              onClick={() => requestGuestTrimAction("apply")}
            >
              应用裁剪
            </button>
            <button
              className="danger-button ops-compact-btn"
              type="button"
              disabled={!coreOnline || selectedNodeIds.length === 0}
              title={selectedNodeIds.length === 0 ? "请先选择至少一个节点" : "按原始账本还原客机裁剪"}
              onClick={() => requestGuestTrimAction("restore")}
            >
              还原裁剪
            </button>
          </div>
        </div>

        {nodesError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>节点读取失败：{nodesError}</span>
          </div>
        )}

        {nodesLoading && coreNodes.length === 0 ? (
          <div className="ops-skeleton-rows" aria-label="正在加载节点与裁剪历史">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : coreNodes.length === 0 ? (
          <div className="ops-group-empty">当前 Core 下暂无可用节点（客机裁剪仅支持编号 0–999）。</div>
        ) : (
          <>
            <button
              className={`ops-collapse-trigger-bar tabular-nums ${trimListExpanded ? "is-expanded" : ""}`.trim()}
              type="button"
              aria-expanded={trimListExpanded}
              onClick={() => setTrimListExpanded((open) => !open)}
            >
              <span className="ops-collapse-trigger-lead">
                {trimListExpanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                <span>节点列表（共 {coreNodes.length} 台 · 已选 {selectedNodeIds.length} 台）</span>
              </span>
              <span className="ops-collapse-trigger-action">
                {trimListExpanded ? "收起列表" : "展开选择节点"}
              </span>
            </button>

            {trimListExpanded && (
              <div className="ops-opt-table" role="table" aria-label="客机裁剪目标节点列表">
                <div className="ops-opt-head is-nodes" role="row">
                  <span role="columnheader">选择</span>
                  <span role="columnheader">节点</span>
                  <span role="columnheader">运行状态</span>
                  <span role="columnheader">最近裁剪核验</span>
                  <span role="columnheader">任务</span>
                </div>
                {coreNodes.map((node) => {
                  const nodeId = node.node_id ?? node.index;
                  const nodeKey = node.node_key ?? `${selectedCoreId}:${nodeId}`;
                  const checked = selectedNodeIds.includes(nodeId);
                  const latest = trimHistory[nodeKey];
                  const latestStateMeta = latest ? resolveOpsStateMeta(latest.state) : null;

                  return (
                    <label
                      className={`ops-opt-row is-nodes ops-node-select-row ${checked ? "is-selected" : ""}`.trim()}
                      key={nodeKey}
                      role="row"
                    >
                      <span className="ops-opt-cell ops-node-check-cell" role="cell">
                        <input
                          type="checkbox"
                          aria-label={`选择节点 #${nodeId} ${node.name}`}
                          checked={checked}
                          onChange={() => toggleNodeSelection(nodeId)}
                        />
                      </span>
                      <span className="ops-opt-cell ops-opt-node-id" role="cell" data-label="节点">
                        <strong className="mono">#{nodeId}</strong>
                        <span>{node.name}</span>
                      </span>
                      <span className="ops-opt-cell mono" role="cell" data-label="状态">
                        {node.state}
                      </span>
                      <span className="ops-opt-cell ops-opt-latest" role="cell" data-label="最近核验">
                        {latest && latestStateMeta ? (
                          <span className="ops-opt-latest-inline">
                            <span className={`ops-state-chip ${latestStateMeta.className}`}>
                              <span className={`sq ${latestStateMeta.squareTone}`} aria-hidden="true" />
                              <span>{latestStateMeta.label}</span>
                            </span>
                            <span>
                              {resolveGuestTrimActionLabel(latest.action)}
                              {latest.tier !== null ? ` Tier ${latest.tier}` : ""}
                            </span>
                            <span className="mono ops-cursor-hint">
                              {formatOpsCompactTimestamp(latest.timestamp)}
                            </span>
                          </span>
                        ) : (
                          <span className="ops-readonly-mark">暂无记录</span>
                        )}
                      </span>
                      <span className="ops-opt-cell mono" role="cell" data-label="任务">
                        {latest ? formatShortJobId(latest.jobId) : "—"}
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </>
        )}
      </section>

      {/* Preview + In-app Confirm Modal */}
      {pendingAction && (
        <ModalShell className="small" onClose={closePendingModal}>
          <div className="modal-header">
            <div>
              <h2>{pendingAction.title}</h2>
              <p className="mono">{pendingAction.description}</p>
            </div>
          </div>

          <OpsPreviewSummary
            preview={previewData}
            loading={previewLoading}
            error={previewError}
          />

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
              data-modal-focus
              disabled={submitBusy}
              onClick={closePendingModal}
            >
              取消
            </button>
            <button
              className={pendingAction.danger ? "danger-button" : "primary-button"}
              type="button"
              disabled={submitBusy || previewLoading || !previewData?.ok}
              onClick={() => void confirmPendingAction()}
            >
              {submitBusy ? "提交中..." : pendingAction.confirmText}
            </button>
          </div>
        </ModalShell>
      )}
    </div>
  );
}
