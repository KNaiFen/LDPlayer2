import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { fetchConfigGuard, mutateConfigGuard } from "./api";
import {
  ConfigGuardConfirmModal,
  ConfigGuardDiffTable,
  ConfigGuardStatusChip,
  type ConfigGuardConfirmState,
} from "./ConfigGuardShared";
import {
  buildConfigGuardSummaryPills,
  canAdoptConfigGuardItem,
  canEnrollConfigGuardItem,
  canResetCircuitConfigGuardItem,
  canRestoreConfigGuardItem,
  canUnenrollConfigGuardItem,
  computeConfigGuardCounts,
  configGuardAttentionCount,
  formatConfigGuardError,
  formatConfigGuardFlags,
  formatConfigGuardSpec,
  isConfigGuardRestoreBlockedByRunning,
  isLatestRequest,
  matchesConfigGuardFilter,
  resolveConfigGuardBannerMeta,
  resolveConfigGuardGlobalMeta,
  resolveConfigGuardReasonLabel,
  summarizeConfigGuardActionResult,
} from "./logic";
import type {
  VmConfigGuardAction,
  VmConfigGuardDiffItem,
  VmConfigGuardFilter,
  VmConfigGuardInspectResponse,
  VmConfigGuardItem,
} from "./types";

type DiffCacheEntry = {
  loading: boolean;
  diff: VmConfigGuardDiffItem[] | null;
  diffCount: number | null;
  error: string;
};

type ActionNotice = {
  tone: "success" | "warning" | "error";
  text: string;
  failures: Array<{ node_id: number; reason: string }>;
};

const FILTER_TABS: ReadonlyArray<{ id: VmConfigGuardFilter; label: string }> = [
  { id: "all", label: "全部" },
  { id: "healthy", label: "已一致" },
  { id: "drifted", label: "已漂移" },
  { id: "attention", label: "需处理" },
  { id: "unmanaged", label: "未纳管" },
];

export function ConfigGuardSection({
  coreId,
  coreOnline,
  refreshNonce = 0,
  onChanged,
}: {
  coreId: string;
  coreOnline: boolean;
  refreshNonce?: number;
  onChanged?: () => void;
}) {
  const [inspect, setInspect] = useState<VmConfigGuardInspectResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<VmConfigGuardFilter>("all");
  const [onlyLdp, setOnlyLdp] = useState(true);
  const [listExpanded, setListExpanded] = useState(false);
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [expandedIds, setExpandedIds] = useState<number[]>([]);
  const [diffCache, setDiffCache] = useState<Record<string, DiffCacheEntry>>({});
  const [mutating, setMutating] = useState(false);
  const [notice, setNotice] = useState<ActionNotice | null>(null);
  const [confirmState, setConfirmState] = useState<ConfigGuardConfirmState | null>(null);

  const mountedRef = useRef(true);
  const scanControllerRef = useRef<AbortController | null>(null);
  const scanReqIdRef = useRef(0);
  const diffControllersRef = useRef<Map<string, AbortController>>(new Map());
  const diffCacheRef = useRef<Record<string, DiffCacheEntry>>(diffCache);
  const hasAutoToggledLdpRef = useRef<string>("");

  diffCacheRef.current = diffCache;

  const abortAllDiffs = useCallback(() => {
    for (const controller of diffControllersRef.current.values()) {
      controller.abort();
    }
    diffControllersRef.current.clear();
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      scanControllerRef.current?.abort();
      abortAllDiffs();
    };
  }, [abortAllDiffs]);

  const loadInspect = useCallback(async (targetCoreId: string, clearDiffs = true) => {
    scanControllerRef.current?.abort();
    if (!targetCoreId) {
      setInspect(null);
      setError("");
      return;
    }
    if (clearDiffs) {
      abortAllDiffs();
      diffCacheRef.current = {};
      setDiffCache({});
      setExpandedIds([]);
    }
    const controller = new AbortController();
    scanControllerRef.current = controller;
    const reqId = ++scanReqIdRef.current;
    setLoading(true);
    setError("");
    try {
      const response = await fetchConfigGuard(targetCoreId, null, controller.signal);
      if (!mountedRef.current || !isLatestRequest(reqId, scanReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setInspect(response);
      setError("");
      const availableIds = new Set(response.items.map((item) => item.node_id));
      setSelectedIds((current) => current.filter((id) => availableIds.has(id)));
      setExpandedIds((current) => current.filter((id) => availableIds.has(id)));
      if (response.online && response.supported && response.items.length > 0 && hasAutoToggledLdpRef.current !== targetCoreId) {
        hasAutoToggledLdpRef.current = targetCoreId;
        const hasLdp = response.items.some((item) => item.configured_in_ldp);
        setOnlyLdp(hasLdp);
      }
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(reqId, scanReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setError(formatConfigGuardError(err, "inspect"));
    } finally {
      if (mountedRef.current && reqId === scanReqIdRef.current) {
        setLoading(false);
      }
    }
  }, [abortAllDiffs]);

  useEffect(() => {
    setSelectedIds([]);
    setExpandedIds([]);
    setFilter("all");
    setListExpanded(false);
    setNotice(null);
    setConfirmState(null);
    setInspect(null);
    void loadInspect(coreId, true);
  }, [coreId, loadInspect]);

  const initialRefreshRef = useRef(refreshNonce);
  useEffect(() => {
    if (refreshNonce === initialRefreshRef.current) return;
    initialRefreshRef.current = refreshNonce;
    if (coreId) void loadInspect(coreId, true);
  }, [coreId, loadInspect, refreshNonce]);

  const loadNodeDiff = useCallback(async (nodeId: number, force = false) => {
    if (!coreId) return;
    const cacheKey = `${coreId}:${nodeId}`;
    const existing = diffCacheRef.current[cacheKey];
    if (!force && existing && (existing.loading || existing.diff !== null)) return;

    diffControllersRef.current.get(cacheKey)?.abort();
    const controller = new AbortController();
    diffControllersRef.current.set(cacheKey, controller);

    const loadingEntry: DiffCacheEntry = { loading: true, diff: null, diffCount: null, error: "" };
    diffCacheRef.current = { ...diffCacheRef.current, [cacheKey]: loadingEntry };
    setDiffCache((prev) => ({
      ...prev,
      [cacheKey]: loadingEntry,
    }));

    try {
      const detail = await fetchConfigGuard(coreId, nodeId, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      const target = detail.items.find((item) => item.node_id === nodeId);
      if (!detail.online || !detail.supported || !target) {
        const nextEntry: DiffCacheEntry = {
          loading: false,
          diff: null,
          diffCount: null,
          error: !detail.online
            ? "Core 离线，无法读取差异"
            : !detail.supported
              ? "当前 Core 不支持配置守护"
              : "未找到该节点配置详情",
        };
        diffCacheRef.current = { ...diffCacheRef.current, [cacheKey]: nextEntry };
        setDiffCache((prev) => ({
          ...prev,
          [cacheKey]: nextEntry,
        }));
        return;
      }
      const nextEntry: DiffCacheEntry = {
        loading: false,
        diff: target.diff ?? [],
        diffCount: target.diff_count,
        error: target.error ?? "",
      };
      diffCacheRef.current = { ...diffCacheRef.current, [cacheKey]: nextEntry };
      setDiffCache((prev) => ({
        ...prev,
        [cacheKey]: nextEntry,
      }));
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      const nextEntry: DiffCacheEntry = {
        loading: false,
        diff: null,
        diffCount: null,
        error: formatConfigGuardError(err, "inspect"),
      };
      diffCacheRef.current = { ...diffCacheRef.current, [cacheKey]: nextEntry };
      setDiffCache((prev) => ({
        ...prev,
        [cacheKey]: nextEntry,
      }));
    } finally {
      if (diffControllersRef.current.get(cacheKey) === controller) {
        diffControllersRef.current.delete(cacheKey);
      }
    }
  }, [coreId]);

  function toggleDiffRow(nodeId: number) {
    const isExpanded = expandedIds.includes(nodeId);
    if (isExpanded) {
      setExpandedIds((current) => current.filter((id) => id !== nodeId));
      return;
    }
    setExpandedIds((current) => [...current, nodeId]);
    void loadNodeDiff(nodeId);
  }

  const allItems = inspect?.items ?? [];
  const ldpItemCount = useMemo(() => allItems.filter((item) => item.configured_in_ldp).length, [allItems]);
  const nonLdpItemCount = allItems.length - ldpItemCount;

  const scopedItems = useMemo(
    () => (onlyLdp && ldpItemCount > 0 ? allItems.filter((item) => item.configured_in_ldp) : allItems),
    [allItems, ldpItemCount, onlyLdp],
  );

  const scopedCounts = useMemo(() => computeConfigGuardCounts(scopedItems), [scopedItems]);
  const filteredItems = useMemo(
    () => scopedItems.filter((item) => matchesConfigGuardFilter(item, filter)),
    [filter, scopedItems],
  );

  const itemById = useMemo(
    () => new Map(allItems.map((item) => [item.node_id, item])),
    [allItems],
  );

  const selectedItems = useMemo(
    () => selectedIds.map((id) => itemById.get(id)).filter((item): item is VmConfigGuardItem => Boolean(item)),
    [itemById, selectedIds],
  );

  const enrollableInView = useMemo(
    () => filteredItems.filter((item) => canEnrollConfigGuardItem(item)),
    [filteredItems],
  );
  const selectedEnrollIds = useMemo(
    () => selectedItems.filter(canEnrollConfigGuardItem).map((item) => item.node_id),
    [selectedItems],
  );
  const selectedAdoptIds = useMemo(
    () => selectedItems.filter(canAdoptConfigGuardItem).map((item) => item.node_id),
    [selectedItems],
  );
  const selectedRestoreItems = useMemo(
    () => selectedItems.filter(canRestoreConfigGuardItem),
    [selectedItems],
  );
  const selectedRestoreBlockedRunningItems = useMemo(
    () => selectedItems.filter(isConfigGuardRestoreBlockedByRunning),
    [selectedItems],
  );
  const selectedResetIds = useMemo(
    () => selectedItems.filter(canResetCircuitConfigGuardItem).map((item) => item.node_id),
    [selectedItems],
  );
  const selectedUnenrollItems = useMemo(
    () => selectedItems.filter(canUnenrollConfigGuardItem),
    [selectedItems],
  );

  const visibleAllSelected = filteredItems.length > 0 && filteredItems.every((item) => selectedIds.includes(item.node_id));

  function toggleRowSelection(nodeId: number) {
    setSelectedIds((current) =>
      current.includes(nodeId) ? current.filter((id) => id !== nodeId) : [...current, nodeId].sort((a, b) => a - b),
    );
  }

  function toggleVisibleSelection() {
    if (visibleAllSelected) {
      const visibleSet = new Set(filteredItems.map((item) => item.node_id));
      setSelectedIds((current) => current.filter((id) => !visibleSet.has(id)));
      return;
    }
    const merged = new Set([...selectedIds, ...filteredItems.map((item) => item.node_id)]);
    setSelectedIds([...merged].sort((a, b) => a - b));
  }

  function selectEnrollableInView() {
    setSelectedIds(enrollableInView.map((item) => item.node_id).sort((a, b) => a - b));
  }

  async function executeAction(action: VmConfigGuardAction, nodeIds: number[]) {
    if (!coreId || nodeIds.length === 0 || mutating) return;
    setMutating(true);
    setNotice(null);
    try {
      const result = await mutateConfigGuard(coreId, { action, node_ids: nodeIds });
      if (!mountedRef.current) return;
      const summary = summarizeConfigGuardActionResult(result);
      setNotice(summary);
      setSelectedIds([]);
      setConfirmState(null);
      await loadInspect(coreId, true);
      onChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setConfirmState(null);
      setNotice({
        tone: "error",
        text: formatConfigGuardError(err, "action"),
        failures: [],
      });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  function requestConfirmedAction(action: "restore" | "unenroll", items: VmConfigGuardItem[]) {
    if (items.length === 0 || mutating) return;
    setConfirmState({ action, items });
  }

  const bannerMeta = inspect ? resolveConfigGuardBannerMeta(inspect) : null;
  const globalMeta = inspect ? resolveConfigGuardGlobalMeta(inspect.global_config) : null;
  const canOperate = Boolean(inspect?.online && inspect?.supported && !mutating);
  const summaryPills = useMemo(() => buildConfigGuardSummaryPills(scopedCounts), [scopedCounts]);

  function handleSummaryPillClick(tabId: VmConfigGuardFilter) {
    setFilter(tabId);
    setListExpanded(true);
  }

  function tabCount(tabId: VmConfigGuardFilter): number {
    if (tabId === "all") return scopedCounts.total;
    if (tabId === "healthy") return scopedCounts.healthy;
    if (tabId === "drifted") return scopedCounts.drifted;
    if (tabId === "unmanaged") return scopedCounts.unmanaged;
    return configGuardAttentionCount(scopedCounts);
  }

  return (
    <section className="ops-section ops-opt-section ops-cg-section" aria-labelledby="ops-config-guard-heading">
      <div className="ops-section-header">
        <div className="ops-logs-title-group ops-cg-title-group">
          <h3 id="ops-config-guard-heading" className="ops-opt-heading">实例配置守护</h3>
          {bannerMeta && (
            <span className={`ops-state-chip ops-cg-status-chip ${bannerMeta.className}`}>
              <span className={`sq ${bannerMeta.squareTone}`} aria-hidden="true" />
              <span>{bannerMeta.label}</span>
            </span>
          )}
          {inspect?.online && inspect?.supported && globalMeta && (
            <span className="ops-cg-global-meta">
              <span className={`sq ${globalMeta.squareTone}`} aria-hidden="true" />
              <span>全局兜底：{globalMeta.label}</span>
            </span>
          )}
        </div>
        <div className="ops-opt-actions">
          <button
            className={`secondary-button ops-compact-btn ${loading ? "is-refreshing" : ""}`.trim()}
            type="button"
            disabled={loading || mutating}
            onClick={() => void loadInspect(coreId, true)}
          >
            <RefreshCw size={13} aria-hidden="true" />
            <span>扫描配置</span>
          </button>
        </div>
      </div>

      {notice && (
        <div className={`ops-notice ops-cg-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
          <div className="ops-notice-content ops-cg-notice-content">
            <span>{notice.text}</span>
            {notice.failures.length > 0 && (
              <div className="ops-cg-failure-list mono">
                {notice.failures.slice(0, 10).map((failure) => (
                  <span key={failure.node_id}>#{failure.node_id}：{failure.reason}</span>
                ))}
                {notice.failures.length > 10 && <span>…其余 {notice.failures.length - 10} 台失败</span>}
              </div>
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

      {error && (
        <div className="ops-inline-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{error}</span>
          <button
            className="secondary-button ops-inline-retry"
            type="button"
            onClick={() => void loadInspect(coreId, true)}
          >
            重试
          </button>
        </div>
      )}

      {loading && !inspect ? (
        <div className="ops-skeleton-rows ops-cg-skeleton" aria-label="正在扫描实例配置">
          <div className="ops-skeleton-line" />
          <div className="ops-skeleton-line" />
          <div className="ops-skeleton-line" />
        </div>
      ) : inspect && !inspect.online ? (
        <div className="ops-cg-empty-state">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{coreOnline ? "Core 连接尚未就绪，暂无法扫描实例配置。" : "Core 当前离线，上线后可扫描并管理黄金基线。"}</span>
        </div>
      ) : inspect && !inspect.supported ? (
        <div className="ops-cg-empty-state">
          <ShieldCheck size={15} aria-hidden="true" />
          <span>当前连接的 Core 版本不支持实例配置守护（需升级 Core）。</span>
        </div>
      ) : inspect && allItems.length === 0 ? (
        <div className="ops-group-empty">未扫描到任何模拟器实例配置文件。</div>
      ) : inspect ? (
        <>
          <div className="ops-collapse-summary-bar tabular-nums" role="region" aria-label="实例配置守护汇总">
            {listExpanded ? (
              <div className="ops-collapse-meta">
                <span className="ops-collapse-stat">
                  共 <strong>{scopedCounts.total}</strong> 台 · 当前筛选 <strong>{filteredItems.length}</strong> 台
                </span>
              </div>
            ) : (
              <div className="ops-collapse-pills">
                {summaryPills.map((pill) => (
                  <button
                    key={pill.id}
                    type="button"
                    className={`ops-summary-pill is-${pill.tone}`.trim()}
                    onClick={() => handleSummaryPillClick(pill.id)}
                  >
                    <span>{pill.label}</span>
                    <strong>{pill.count}</strong>
                  </button>
                ))}
              </div>
            )}
            <button
              className="ops-collapse-toggle-btn"
              type="button"
              aria-expanded={listExpanded}
              onClick={() => setListExpanded((open) => !open)}
            >
              {listExpanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
              <span>{listExpanded ? "收起列表" : `展开节点列表 (${scopedCounts.total})`}</span>
            </button>
          </div>

          {listExpanded && (
            <>
              <div className="ops-cg-filter-bar">
                <div className="ops-cg-filter-tabs" role="tablist" aria-label="配置守护状态筛选">
                  {FILTER_TABS.map((tab) => {
                    const count = tabCount(tab.id);
                    const isActive = filter === tab.id;
                    const isAttention = tab.id === "attention" && count > 0;
                    return (
                      <button
                        key={tab.id}
                        type="button"
                        role="tab"
                        aria-selected={isActive}
                        className={`ops-cg-filter-tab ${isActive ? "active" : ""} ${isAttention ? "has-alert" : ""}`.trim()}
                        onClick={() => setFilter(tab.id)}
                      >
                        <span>{tab.label}</span>
                        <em className="tabular-nums">{count}</em>
                      </button>
                    );
                  })}
                </div>
                {nonLdpItemCount > 0 && (
                  <label className="sequence-toggle ops-cg-ldp-toggle">
                    <input
                      type="checkbox"
                      checked={onlyLdp}
                      onChange={(event) => setOnlyLdp(event.target.checked)}
                    />
                    <span className="tabular-nums">仅看 LDP 节点（另 {nonLdpItemCount} 台非 LDP）</span>
                  </label>
                )}
              </div>

              <div className="ops-cg-batch-bar">
                <div className="ops-cg-batch-lead">
                  <span className="ops-cursor-hint tabular-nums">已选 {selectedIds.length} 台</span>
                  <button
                    className="ghost-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || enrollableInView.length === 0}
                    onClick={selectEnrollableInView}
                  >
                    全选可纳管 ({enrollableInView.length})
                  </button>
                  {selectedIds.length > 0 && (
                    <button
                      className="ghost-button ops-compact-btn"
                      type="button"
                      disabled={mutating}
                      onClick={() => setSelectedIds([])}
                    >
                      清空
                    </button>
                  )}
                </div>
                <div className="ops-cg-batch-actions">
                  <button
                    className="primary-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || selectedEnrollIds.length === 0}
                    title="仅支持未纳管或已重建的健康节点"
                    onClick={() => void executeAction("enroll", selectedEnrollIds)}
                  >
                    纳入监管{selectedEnrollIds.length > 0 ? ` (${selectedEnrollIds.length})` : ""}
                  </button>
                  <button
                    className="dark-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || selectedAdoptIds.length === 0}
                    title="仅支持已漂移、已熔断或基线无效的健康节点"
                    onClick={() => void executeAction("adopt", selectedAdoptIds)}
                  >
                    接纳新基线{selectedAdoptIds.length > 0 ? ` (${selectedAdoptIds.length})` : ""}
                  </button>
                  <button
                    className="secondary-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || selectedRestoreItems.length === 0}
                    title={selectedRestoreBlockedRunningItems.length > 0
                      ? `已自动排除 ${selectedRestoreBlockedRunningItems.length} 台运行中实例（需先停机后再恢复）`
                      : "仅停机节点可安全恢复基线"}
                    onClick={() => requestConfirmedAction("restore", selectedRestoreItems)}
                  >
                    恢复基线{selectedRestoreItems.length > 0 ? ` (${selectedRestoreItems.length})` : ""}
                  </button>
                  <button
                    className="secondary-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || selectedResetIds.length === 0}
                    title="仅支持已熔断节点"
                    onClick={() => void executeAction("reset_circuit", selectedResetIds)}
                  >
                    解除熔断{selectedResetIds.length > 0 ? ` (${selectedResetIds.length})` : ""}
                  </button>
                  <button
                    className="danger-button ops-compact-btn"
                    type="button"
                    disabled={!canOperate || selectedUnenrollItems.length === 0}
                    title="仅支持已纳管节点"
                    onClick={() => requestConfirmedAction("unenroll", selectedUnenrollItems)}
                  >
                    移出监管{selectedUnenrollItems.length > 0 ? ` (${selectedUnenrollItems.length})` : ""}
                  </button>
                </div>
                {selectedRestoreBlockedRunningItems.length > 0 && (
                  <div className="ops-cg-batch-note tabular-nums" role="status">
                    已排除 {selectedRestoreBlockedRunningItems.length} 台运行中实例（需先停机后再恢复）：
                    <span className="mono">
                      {selectedRestoreBlockedRunningItems.slice(0, 8).map((item) => `#${item.node_id}`).join("、")}
                      {selectedRestoreBlockedRunningItems.length > 8 ? ` 等` : ""}
                    </span>
                  </div>
                )}
              </div>

              {filteredItems.length === 0 ? (
                <div className="ops-group-empty">当前筛选条件下无匹配实例。</div>
              ) : (
                <div className="ops-cg-table" role="table" aria-label="实例配置守护列表">
                  <div className="ops-cg-head" role="row">
                    <span className="ops-cg-check-col" role="columnheader">
                      <input
                        type="checkbox"
                        aria-label="全选当前筛选实例"
                        checked={visibleAllSelected}
                        onChange={toggleVisibleSelection}
                      />
                    </span>
                    <span role="columnheader">节点</span>
                    <span role="columnheader">状态</span>
                    <span role="columnheader">核心规格</span>
                    <span role="columnheader">差异 / 恢复</span>
                    <span className="ops-cg-action-col" role="columnheader">操作</span>
                  </div>
                  {filteredItems.map((item) => {
                    const checked = selectedIds.includes(item.node_id);
                    const expanded = expandedIds.includes(item.node_id);
                    const cacheKey = `${coreId}:${item.node_id}`;
                    const diffEntry = diffCache[cacheKey];
                    const summary = item.current_summary ?? item.summary ?? null;
                    const specText = formatConfigGuardSpec(summary);
                    const specFlags = formatConfigGuardFlags(summary);
                    const primaryName = item.ldp_name || summary?.player_name || `实例 ${item.node_id}`;
                    const secondaryName = item.ldp_name && summary?.player_name && item.ldp_name !== summary.player_name
                      ? summary.player_name
                      : (!item.configured_in_ldp ? "非 LDP 实例" : "");
                    const showEnroll = canEnrollConfigGuardItem(item);
                    const showAdopt = canAdoptConfigGuardItem(item);
                    const showRestore = canRestoreConfigGuardItem(item);
                    const restoreBlockedByRunning = isConfigGuardRestoreBlockedByRunning(item);
                    const showReset = canResetCircuitConfigGuardItem(item);
                    const showDiff = item.enrolled && (
                      item.status === "drifted"
                      || (item.status === "circuit_open" && (item.diff_count ?? 0) > 0)
                    );
                    const showUnenroll = item.enrolled && item.status === "healthy";
                    const showUnenrollSecondary = item.enrolled && item.status === "baseline_invalid";
                    const restoreCount = item.restore_count ?? 0;

                    return (
                      <div className={`ops-cg-item ${checked ? "is-selected" : ""}`.trim()} key={item.node_id} role="rowgroup">
                        <div className="ops-cg-row" role="row">
                          <span className="ops-cg-cell ops-cg-check-col" role="cell">
                            <input
                              type="checkbox"
                              aria-label={`选择实例 #${item.node_id} ${primaryName}`}
                              checked={checked}
                              onChange={() => toggleRowSelection(item.node_id)}
                            />
                          </span>
                          <span className="ops-cg-cell ops-cg-node-cell" role="cell" data-label="节点">
                            <span className="ops-cg-node-main">
                              <strong className="mono">#{String(item.node_id).padStart(2, "0")}</strong>
                              <span className="ops-cg-node-name" title={primaryName}>{primaryName}</span>
                            </span>
                            {secondaryName && (
                              <span className="ops-cg-node-sub" title={secondaryName}>{secondaryName}</span>
                            )}
                          </span>
                          <span className="ops-cg-cell" role="cell" data-label="状态">
                            <ConfigGuardStatusChip status={item.status} />
                          </span>
                          <span className="ops-cg-cell ops-cg-spec-cell" role="cell" data-label="核心规格">
                            <span className="mono">{specText}</span>
                            {(specFlags.length > 0 || item.running === true) && (
                              <span className="ops-cg-spec-flags">
                                {specFlags.join(" · ")}
                                {specFlags.length > 0 && item.running === true ? " · " : ""}
                                {item.running === true && <em className="ops-cg-running-mark">运行中</em>}
                              </span>
                            )}
                          </span>
                          <span className="ops-cg-cell ops-cg-meta-cell" role="cell" data-label="差异/恢复">
                            {item.status === "drifted" && typeof item.diff_count === "number" ? (
                              <span className="ops-cg-warn-text tabular-nums">{item.diff_count} 项变更</span>
                            ) : item.status === "circuit_open" ? (
                              <span className="ops-cg-circuit-meta">
                                <span className="ops-cg-error-text tabular-nums">
                                  {restoreCount > 0 ? `已恢复 ${restoreCount} 次` : "连续复坏"}
                                  {item.circuit_reason ? ` · ${resolveConfigGuardReasonLabel(item.circuit_reason)}` : ""}
                                </span>
                                {item.error && (
                                  <span className="ops-cg-error-detail" title={item.error}>{item.error}</span>
                                )}
                              </span>
                            ) : item.error ? (
                              <span className="ops-cg-error-text" title={item.error}>{item.error}</span>
                            ) : restoreCount > 0 ? (
                              <span className="ops-cg-muted-text tabular-nums">
                                已恢复 {restoreCount} 次
                                {item.last_restore_reason ? ` · ${resolveConfigGuardReasonLabel(item.last_restore_reason)}` : ""}
                              </span>
                            ) : item.warnings.length > 0 ? (
                              <span className="ops-cg-muted-text" title={item.warnings.join("；")}>{item.warnings[0]}</span>
                            ) : item.status === "unmanaged" && item.current_summary !== null ? (
                              <span className="ops-cg-muted-text">可纳入监管</span>
                            ) : (
                              <span className="ops-readonly-mark">—</span>
                            )}
                          </span>
                          <span className="ops-cg-cell ops-cg-action-col" role="cell" data-label="操作">
                            {showDiff && (
                              <button
                                className="ghost-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                aria-expanded={expanded}
                                onClick={() => toggleDiffRow(item.node_id)}
                              >
                                {expanded ? <ChevronDown size={13} aria-hidden="true" /> : <ChevronRight size={13} aria-hidden="true" />}
                                <span>{expanded ? "收起" : "查看差异"}</span>
                              </button>
                            )}
                            {showEnroll && (
                              <button
                                className="secondary-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                disabled={!canOperate}
                                onClick={() => void executeAction("enroll", [item.node_id])}
                              >
                                {item.status === "vm_uuid_mismatch" ? "重新纳管" : "纳管"}
                              </button>
                            )}
                            {showAdopt && (
                              <button
                                className="secondary-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                disabled={!canOperate}
                                onClick={() => void executeAction("adopt", [item.node_id])}
                              >
                                接纳
                              </button>
                            )}
                            {(showRestore || restoreBlockedByRunning) && (
                              <button
                                className="secondary-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                disabled={!canOperate || restoreBlockedByRunning}
                                title={restoreBlockedByRunning ? "需先停机后再恢复" : undefined}
                                aria-label={restoreBlockedByRunning ? `恢复实例 #${item.node_id}（需先停机后再恢复）` : undefined}
                                onClick={() => {
                                  if (!restoreBlockedByRunning) {
                                    requestConfirmedAction("restore", [item]);
                                  }
                                }}
                              >
                                恢复
                              </button>
                            )}
                            {restoreBlockedByRunning && (
                              <span className="ops-cg-row-hint">需先停机后再恢复</span>
                            )}
                            {showReset && (
                              <button
                                className="secondary-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                disabled={!canOperate}
                                onClick={() => void executeAction("reset_circuit", [item.node_id])}
                              >
                                解除熔断
                              </button>
                            )}
                            {(showUnenroll || showUnenrollSecondary) && (
                              <button
                                className="ghost-button ops-row-btn ops-cg-row-btn"
                                type="button"
                                disabled={!canOperate}
                                onClick={() => requestConfirmedAction("unenroll", [item])}
                              >
                                移出
                              </button>
                            )}
                          </span>
                        </div>
                        {expanded && (
                          <div className="ops-cg-diff-drawer">
                            <ConfigGuardDiffTable
                              diff={diffEntry?.diff ?? null}
                              diffCount={diffEntry?.diffCount ?? item.diff_count}
                              loading={Boolean(diffEntry?.loading)}
                              error={diffEntry?.error ?? ""}
                              onRetry={() => void loadNodeDiff(item.node_id, true)}
                            />
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </>
      ) : null}

      {confirmState && createPortal(
        <ConfigGuardConfirmModal
          state={confirmState}
          coreId={coreId}
          busy={mutating}
          onCancel={() => {
            if (!mutating) setConfirmState(null);
          }}
          onConfirm={() => {
            const targetIds = confirmState.action === "restore"
              ? confirmState.items.filter((item) => item.running !== true).map((item) => item.node_id)
              : confirmState.items.map((item) => item.node_id);
            if (targetIds.length > 0) {
              void executeAction(confirmState.action, targetIds);
            } else {
              setConfirmState(null);
            }
          }}
        />,
        document.body,
      )}
    </section>
  );
}
