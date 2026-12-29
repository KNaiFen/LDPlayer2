import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, CheckSquare, ChevronDown, Layers, Play, Power, RotateCw, Search, Settings, X } from "lucide-react";
import { formatHttpErrorMessage } from "../../api";
import type {
  BatchNodeOperationsResponse,
  NodeInfo,
  NodeOperationRecord,
  NodePreviewHealth,
  PreviewHealthResponse,
} from "../../types";
import { ConfirmModal } from "../shared/ui";
import { nodeIdentity } from "./utils";
import { NodeCard } from "./NodeCard";
import {
  formatBatchActionConfirmTitle,
  formatBatchActionDisabledReason,
  formatBatchActionLabel,
  formatBatchSkippedSummary,
  formatBatchTaskCenterNotice,
  planBatchNodeAction,
  pruneSelectedNodeKeys,
  toggleNodeSelectionRange,
  toggleSelectAllVisibleNodes,
  type BatchNodeAction,
  type BatchNodeActionPlan,
} from "./batchOperationsLogic";
import {
  countNodesByRunState,
  filterNodesByStatus,
  formatNodeProxyEgressOptionLabel,
  formatNodeProxyFilterLabel,
  isNodeAbnormalForDisplay,
  isNodeActiveOrOpsForDisplay,
  isNodeRunningForDisplay,
  nodeSortGroup,
  partitionNodesByRunState,
  type NodeProxyEgressOption,
  type NodeProxyFilterValue,
  type NodeSortMode,
  type NodeStatusFilter,
} from "./logic";
import { isRequestTimeoutError, NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE } from "./nodeOperationsLogic";

export type { NodeProxyFilterValue, NodeSortMode, NodeStatusFilter } from "./logic";

const EMPTY_ACTIVE_OPERATIONS: readonly NodeOperationRecord[] = [];
const CONFIRM_PREVIEW_NODE_LIMIT = 8;

const PROXY_STATUS_FILTER_OPTIONS: ReadonlyArray<{ value: NodeProxyFilterValue; label: string }> = [
  { value: "all", label: "全部代理" },
  { value: "fallback", label: "仅回退中" },
  { value: "unavailable", label: "代理不可用或离线" },
  { value: "unbound", label: "未绑定代理" },
];

const EMPTY_STATUS_MESSAGES: Record<NodeStatusFilter, string> = {
  all: "暂无节点",
  running: "当前没有运行中的节点",
  stopped: "当前没有未启动的节点",
  abnormal: "当前没有异常节点",
};

export function NodesPage({
  nodes,
  allNodes,
  previewHealth,
  query,
  sortMode,
  statusFilter = "all",
  groupByStatus = false,
  hasProxyNodes,
  proxyFilter,
  proxyEgressOptions,
  privacyMode,
  cardPreviewPaused,
  cardPreviewIntervalSeconds,
  taskCenterState = null,
  activeOperations = EMPTY_ACTIVE_OPERATIONS,
  hostExclusiveCores,
  loadError = "",
  onQuery,
  onSortModeChange,
  onStatusFilterChange,
  onGroupByStatusChange,
  onProxyFilterChange,
  onOpenNode,
  onBatch,
  onBatchWithSelection,
  onSubmitBatchOperation,
  onAcknowledgeAlerts,
  acknowledgingAlerts = false,
}: {
  nodes: NodeInfo[];
  allNodes?: NodeInfo[];
  previewHealth: PreviewHealthResponse | null;
  query: string;
  sortMode: NodeSortMode;
  statusFilter?: NodeStatusFilter;
  groupByStatus?: boolean;
  hasProxyNodes: boolean;
  proxyFilter: NodeProxyFilterValue;
  proxyEgressOptions: Array<NodeProxyEgressOption | string>;
  privacyMode: boolean;
  cardPreviewPaused: boolean;
  cardPreviewIntervalSeconds: number;
  taskCenterState?: string | null;
  activeOperations?: readonly NodeOperationRecord[];
  hostExclusiveCores?: readonly string[];
  loadError?: string;
  onQuery: (value: string) => void;
  onSortModeChange: (value: NodeSortMode) => void;
  onStatusFilterChange?: (value: NodeStatusFilter) => void;
  onGroupByStatusChange?: (value: boolean) => void;
  onProxyFilterChange: (value: NodeProxyFilterValue) => void;
  onOpenNode: (node: NodeInfo) => void;
  onBatch: () => void;
  onBatchWithSelection?: (selectedNodes: NodeInfo[]) => void;
  onSubmitBatchOperation?: (
    targets: NodeInfo[],
    payload: { action: BatchNodeAction },
    options?: { pauseTaskCenterFirst?: boolean },
  ) => Promise<BatchNodeOperationsResponse>;
  onAcknowledgeAlerts?: () => Promise<void> | void;
  acknowledgingAlerts?: boolean;
}) {
  const [proxyMenuOpen, setProxyMenuOpen] = useState(false);
  const [stoppedCollapsed, setStoppedCollapsed] = useState(false);
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(() => new Set());
  const [pendingBatchConfirm, setPendingBatchConfirm] = useState<{
    plan: BatchNodeActionPlan;
    source: "selection" | "paused_banner";
  } | null>(null);
  const [pauseBeforeQuit, setPauseBeforeQuit] = useState(false);
  const [submittingBatch, setSubmittingBatch] = useState(false);
  const [batchConfirmError, setBatchConfirmError] = useState("");
  const searchWrapRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const lastSelectedKeyRef = useRef<string | null>(null);

  const canonicalNodes = allNodes ?? nodes;

  useEffect(() => {
    setSelectedKeys((current) => {
      const pruned = pruneSelectedNodeKeys(current, canonicalNodes);
      return pruned === current ? current : new Set(pruned);
    });
  }, [canonicalNodes]);

  useEffect(() => {
    if (!selectionMode) return undefined;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape" || pendingBatchConfirm || proxyMenuOpen) return;
      const target = event.target;
      if (target instanceof HTMLElement && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT")) {
        return;
      }
      setSelectionMode(false);
      setSelectedKeys(new Set());
      lastSelectedKeyRef.current = null;
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [pendingBatchConfirm, proxyMenuOpen, selectionMode]);

  useEffect(() => {
    if (!hasProxyNodes && proxyMenuOpen) {
      setProxyMenuOpen(false);
    }
  }, [hasProxyNodes, proxyMenuOpen]);

  useEffect(() => {
    if (!proxyMenuOpen) return undefined;
    function handlePointerDown(event: PointerEvent) {
      if (searchWrapRef.current && event.target instanceof Node && !searchWrapRef.current.contains(event.target)) {
        setProxyMenuOpen(false);
      }
    }
    function handleFocusIn(event: FocusEvent) {
      if (searchWrapRef.current && event.target instanceof Node && !searchWrapRef.current.contains(event.target)) {
        setProxyMenuOpen(false);
      }
    }
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("focusin", handleFocusIn);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      document.removeEventListener("focusin", handleFocusIn);
    };
  }, [proxyMenuOpen]);

  const previewHealthByNode = useMemo(
    () => new Map<string, NodePreviewHealth>(previewHealth?.nodes.map((item) => [item.node_key, item])),
    [previewHealth?.nodes],
  );
  const activeOperationByNode = useMemo(
    () => new Map<string, NodeOperationRecord>(activeOperations.map((op) => [op.node_key, op])),
    [activeOperations],
  );
  const runStateCounts = useMemo(() => countNodesByRunState(nodes), [nodes]);
  const orderedNodes = useMemo(
    () => filterNodesByStatus(nodes, statusFilter)
      .map((node, order) => ({ node, order }))
      .sort((left, right) => {
        const groupDiff = nodeSortGroup(left.node, sortMode) - nodeSortGroup(right.node, sortMode);
        if (groupDiff !== 0) return groupDiff;
        return left.order - right.order;
      })
      .map((item) => item.node),
    [nodes, sortMode, statusFilter],
  );
  const groupedSections = useMemo(
    () => partitionNodesByRunState(orderedNodes),
    [orderedNodes],
  );
  const showGroupedSections = groupByStatus && (statusFilter === "all" || statusFilter === "abnormal");
  const displayOrderNodes = useMemo(
    () => (showGroupedSections ? [...groupedSections.running, ...groupedSections.stopped] : orderedNodes),
    [groupedSections.running, groupedSections.stopped, orderedNodes, showGroupedSections],
  );
  const allRunningNodes = useMemo(
    () => canonicalNodes.filter((node) => isNodeRunningForDisplay(node)),
    [canonicalNodes],
  );
  const filteredRunningNodes = useMemo(
    () => nodes.filter((node) => isNodeActiveOrOpsForDisplay(node)),
    [nodes],
  );
  const filteredStoppedNodes = useMemo(
    () => nodes.filter((node) => !isNodeActiveOrOpsForDisplay(node)),
    [nodes],
  );
  const filteredAbnormalNodes = useMemo(
    () => nodes.filter((node) => isNodeAbnormalForDisplay(node)),
    [nodes],
  );
  const clearableAnomalyCount = useMemo(
    () => canonicalNodes.filter((node) => Boolean(node.has_clearable_anomaly)).length,
    [canonicalNodes],
  );
  const selectedNodes = useMemo(
    () => canonicalNodes.filter((node) => selectedKeys.has(nodeIdentity(node))),
    [canonicalNodes, selectedKeys],
  );
  const selectedRunningCount = useMemo(
    () => selectedNodes.filter((node) => isNodeActiveOrOpsForDisplay(node)).length,
    [selectedNodes],
  );
  const selectedStoppedCount = selectedNodes.length - selectedRunningCount;
  const visibleKeySet = useMemo(
    () => new Set(orderedNodes.map((node) => nodeIdentity(node))),
    [orderedNodes],
  );
  const hiddenSelectedCount = useMemo(
    () => selectedNodes.reduce((count, node) => count + (visibleKeySet.has(nodeIdentity(node)) ? 0 : 1), 0),
    [selectedNodes, visibleKeySet],
  );
  const allVisibleSelected = orderedNodes.length > 0
    && orderedNodes.every((node) => selectedKeys.has(nodeIdentity(node)));
  const launchPlan = useMemo(
    () => planBatchNodeAction(selectedNodes, "launch", activeOperations, hostExclusiveCores),
    [activeOperations, hostExclusiveCores, selectedNodes],
  );
  const rebootPlan = useMemo(
    () => planBatchNodeAction(selectedNodes, "reboot", activeOperations, hostExclusiveCores),
    [activeOperations, hostExclusiveCores, selectedNodes],
  );
  const quitPlan = useMemo(
    () => planBatchNodeAction(selectedNodes, "quit", activeOperations, hostExclusiveCores),
    [activeOperations, hostExclusiveCores, selectedNodes],
  );
  const pausedQuitPlan = useMemo(
    () => planBatchNodeAction(allRunningNodes, "quit", activeOperations, hostExclusiveCores),
    [activeOperations, allRunningNodes, hostExclusiveCores],
  );
  const runningAbnormalCount = useMemo(
    () => groupedSections.running.filter((node) => isNodeAbnormalForDisplay(node)).length,
    [groupedSections.running],
  );
  const stoppedAbnormalCount = useMemo(
    () => groupedSections.stopped.filter((node) => isNodeAbnormalForDisplay(node)).length,
    [groupedSections.stopped],
  );
  const hasQuery = query.trim().length > 0;
  const hasActiveProxyFilter = hasProxyNodes && proxyFilter !== "all";
  const hasFilter = hasQuery || hasActiveProxyFilter;
  const normalizedEgressOptions = useMemo<NodeProxyEgressOption[]>(
    () => proxyEgressOptions.map((item) => (typeof item === "string" ? { id: item, label: item } : item)),
    [proxyEgressOptions],
  );
  const activeFilterLabel = hasActiveProxyFilter
    ? formatNodeProxyFilterLabel(proxyFilter, privacyMode, normalizedEgressOptions)
    : "";

  const displayOrderRef = useRef<NodeInfo[]>(displayOrderNodes);
  displayOrderRef.current = displayOrderNodes;

  function selectProxyFilter(nextFilter: NodeProxyFilterValue) {
    onProxyFilterChange(nextFilter);
    setProxyMenuOpen(false);
  }

  function toggleSelectionMode() {
    setSelectionMode((current) => {
      if (current) {
        setSelectedKeys(new Set());
        lastSelectedKeyRef.current = null;
      }
      return !current;
    });
  }

  const handleToggleNodeSelect = useCallback((node: NodeInfo, shiftKey: boolean) => {
    const targetKey = nodeIdentity(node);
    setSelectedKeys((current) => toggleNodeSelectionRange(
      current,
      displayOrderRef.current,
      lastSelectedKeyRef.current,
      targetKey,
      shiftKey,
    ));
    lastSelectedKeyRef.current = targetKey;
  }, []);

  function selectQuickPreset(presetNodes: readonly NodeInfo[]) {
    setSelectedKeys(new Set(presetNodes.map((node) => nodeIdentity(node))));
    lastSelectedKeyRef.current = null;
  }

  function openBatchConfirm(plan: BatchNodeActionPlan, source: "selection" | "paused_banner") {
    if (plan.executable.length === 0 || !onSubmitBatchOperation) return;
    setBatchConfirmError("");
    setPauseBeforeQuit(false);
    setPendingBatchConfirm({ plan, source });
  }

  async function confirmBatchOperation() {
    if (!pendingBatchConfirm || !onSubmitBatchOperation || submittingBatch) return;
    const { plan, source } = pendingBatchConfirm;
    setSubmittingBatch(true);
    setBatchConfirmError("");
    try {
      await onSubmitBatchOperation(
        plan.executable,
        { action: plan.action },
        {
          pauseTaskCenterFirst: plan.action === "quit" && taskCenterState === "running" && pauseBeforeQuit,
        },
      );
      setPendingBatchConfirm(null);
      setPauseBeforeQuit(false);
      if (source === "selection") {
        setSelectionMode(false);
        setSelectedKeys(new Set());
        lastSelectedKeyRef.current = null;
      }
    } catch (err) {
      setBatchConfirmError(
        isRequestTimeoutError(err)
          ? NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE
          : formatHttpErrorMessage(err, `批量${formatBatchActionLabel(plan.action)}提交失败`),
      );
    } finally {
      setSubmittingBatch(false);
    }
  }

  function renderNodeCard(node: NodeInfo) {
    const key = nodeIdentity(node);
    return (
      <NodeCard
        key={key}
        node={node}
        previewHealth={previewHealthByNode.get(key) ?? null}
        privacyMode={privacyMode}
        cardPreviewPaused={cardPreviewPaused}
        cardPreviewIntervalSeconds={cardPreviewIntervalSeconds}
        selectionMode={selectionMode}
        selected={selectedKeys.has(key)}
        onToggleSelect={handleToggleNodeSelect}
        activeOperation={activeOperationByNode.get(key) ?? null}
        onOpen={onOpenNode}
      />
    );
  }

  const statusTabs: ReadonlyArray<{
    value: NodeStatusFilter;
    label: string;
    count: number;
    tone: "all" | "running" | "stopped" | "abnormal";
  }> = [
    { value: "all", label: "全部", count: runStateCounts.all, tone: "all" },
    { value: "running", label: "运行中", count: runStateCounts.running, tone: "running" },
    { value: "stopped", label: "未启动", count: runStateCounts.stopped, tone: "stopped" },
    { value: "abnormal", label: "异常", count: runStateCounts.abnormal, tone: "abnormal" },
  ];

  return (
    <div className="nodes-page">
      <div className="nodes-toolbar">
        <div className="nodes-summary">
          <div className="nodes-status-tabs mono tabular-nums" role="group" aria-label="按运行状态筛选节点">
            {statusTabs.map((tab) => {
              const active = statusFilter === tab.value;
              const isAlertCount = tab.tone === "abnormal" && tab.count > 0;
              return (
                <button
                  key={tab.value}
                  type="button"
                  className={`nodes-status-tab tone-${tab.tone} ${active ? "active" : ""} ${isAlertCount ? "has-abnormal" : ""}`.trim()}
                  aria-pressed={active}
                  onClick={() => onStatusFilterChange?.(tab.value)}
                >
                  {tab.tone === "running" && <span className="nodes-tab-dot is-running" aria-hidden="true" />}
                  {tab.tone === "stopped" && <span className="nodes-tab-dot is-stopped" aria-hidden="true" />}
                  <span>{tab.label}</span>
                  <span className="nodes-tab-count">{tab.count}</span>
                </button>
              );
            })}
          </div>
          {clearableAnomalyCount > 0 && onAcknowledgeAlerts && (
            <button
              type="button"
              className="inline-link-button"
              disabled={acknowledgingAlerts}
              title="清除已处理的历史异常告警（保留实时故障与历史日志）"
              onClick={() => void onAcknowledgeAlerts()}
            >
              {acknowledgingAlerts ? "清除中…" : `清除历史异常 (${clearableAnomalyCount})`}
            </button>
          )}
        </div>
        <div className="nodes-toolbar-controls">
          <div className="nodes-sort-toggle" role="group" aria-label="节点排序与视图">
            <button
              className={sortMode === "attention" ? "active" : ""}
              type="button"
              aria-pressed={sortMode === "attention"}
              onClick={() => onSortModeChange("attention")}
            >
              异常优先
            </button>
            <button
              className={sortMode === "running" ? "active" : ""}
              type="button"
              aria-pressed={sortMode === "running"}
              onClick={() => onSortModeChange("running")}
            >
              运行优先
            </button>
            <span className="nodes-controls-sep" aria-hidden="true" />
            <button
              className={`nodes-group-toggle ${groupByStatus ? "active" : ""}`.trim()}
              type="button"
              aria-pressed={groupByStatus}
              title="按运行中与未启动分区展示"
              onClick={() => onGroupByStatusChange?.(!groupByStatus)}
            >
              <Layers size={13} aria-hidden="true" />
              <span>分区</span>
            </button>
          </div>
          <div
            ref={searchWrapRef}
            className={`nodes-search-wrap ${hasProxyNodes ? "has-proxy" : ""} ${proxyMenuOpen ? "is-open" : ""}`.trim()}
            onKeyDown={(event) => {
              if (event.key === "Escape" && proxyMenuOpen) {
                event.stopPropagation();
                setProxyMenuOpen(false);
              }
            }}
          >
            <div
              className={`search-box ${hasActiveProxyFilter ? "has-active-filter" : ""}`.trim()}
              onClick={() => {
                searchInputRef.current?.focus();
                if (hasProxyNodes) setProxyMenuOpen(true);
              }}
            >
              <Search size={15} aria-hidden="true" />
              {hasActiveProxyFilter && (
                <span className="nodes-proxy-chip" title={activeFilterLabel}>
                  <span className="nodes-proxy-chip-label mono">{activeFilterLabel}</span>
                  <button
                    type="button"
                    className="nodes-proxy-chip-clear"
                    aria-label="清除代理筛选"
                    title="清除代理筛选"
                    onClick={(event) => {
                      event.stopPropagation();
                      setProxyMenuOpen(false);
                      onProxyFilterChange("all");
                    }}
                  >
                    <X size={12} aria-hidden="true" />
                  </button>
                </span>
              )}
              <input
                ref={searchInputRef}
                aria-label="搜索节点"
                placeholder={hasProxyNodes ? "搜索节点或点击按代理筛选" : "搜索节点编号、名称或运行计划"}
                value={query}
                onFocus={() => {
                  if (hasProxyNodes) setProxyMenuOpen(true);
                }}
                onClick={(event) => {
                  event.stopPropagation();
                  if (hasProxyNodes) setProxyMenuOpen(true);
                }}
                onChange={(event) => onQuery(event.target.value)}
              />
              {hasProxyNodes && (
                <button
                  type="button"
                  className={`nodes-proxy-trigger ${proxyMenuOpen ? "is-open" : ""}`.trim()}
                  aria-label="按代理筛选"
                  title="按代理筛选"
                  aria-expanded={proxyMenuOpen}
                  aria-haspopup="listbox"
                  onClick={(event) => {
                    event.stopPropagation();
                    setProxyMenuOpen((open) => !open);
                  }}
                >
                  <ChevronDown size={14} aria-hidden="true" />
                </button>
              )}
            </div>
            {hasProxyNodes && proxyMenuOpen && (
              <div className="nodes-proxy-menu" role="listbox" aria-label="按代理筛选">
                <div className="nodes-proxy-menu-group">
                  {PROXY_STATUS_FILTER_OPTIONS.map((option) => {
                    const selected = proxyFilter === option.value;
                    return (
                      <button
                        key={option.value}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        className={`nodes-proxy-option ${selected ? "is-selected" : ""}`.trim()}
                        onClick={() => selectProxyFilter(option.value)}
                      >
                        <span className="nodes-proxy-option-dot" aria-hidden="true" />
                        <span className="nodes-proxy-option-text">{option.label}</span>
                        {selected && <Check size={13} className="nodes-proxy-option-check" aria-hidden="true" />}
                      </button>
                    );
                  })}
                </div>
                {normalizedEgressOptions.length > 0 && (
                  <div className="nodes-proxy-menu-group has-divider">
                    <div className="nodes-proxy-menu-heading mono">出口线路</div>
                    {normalizedEgressOptions.map((option) => {
                      const value: NodeProxyFilterValue = `egress-id:${option.id}`;
                      const selected = proxyFilter === value || proxyFilter === `egress:${option.label}`;
                      const displayLabel = formatNodeProxyEgressOptionLabel(option, normalizedEgressOptions, privacyMode);
                      return (
                        <button
                          key={option.id}
                          type="button"
                          role="option"
                          aria-selected={selected}
                          title={displayLabel}
                          className={`nodes-proxy-option ${selected ? "is-selected" : ""}`.trim()}
                          onClick={() => selectProxyFilter(value)}
                        >
                          <span className="nodes-proxy-option-dot" aria-hidden="true" />
                          <span className="nodes-proxy-option-text mono">{displayLabel}</span>
                          {selected && <Check size={13} className="nodes-proxy-option-check" aria-hidden="true" />}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </div>
          <div className="nodes-toolbar-actions">
            {onSubmitBatchOperation && (
              <button
                className={`${selectionMode ? "dark-button is-active" : "secondary-button"} nodes-batch-mode-button`.trim()}
                type="button"
                aria-pressed={selectionMode}
                disabled={canonicalNodes.length === 0 && !selectionMode}
                onClick={toggleSelectionMode}
              >
                {selectionMode ? <X size={14} aria-hidden="true" /> : <CheckSquare size={14} aria-hidden="true" />}
                <span>{selectionMode ? "退出批量" : "批量操作"}</span>
              </button>
            )}
            <button className="secondary-button nodes-batch-button" type="button" onClick={onBatch}>
              <Settings size={14} aria-hidden="true" /> 批量额外限制
            </button>
          </div>
        </div>
      </div>

      {!selectionMode && taskCenterState === "paused" && allRunningNodes.length > 0 && onSubmitBatchOperation && (
        <div className="nodes-paused-banner" role="region" aria-label="任务中心暂停快捷操作">
          <div className="nodes-paused-banner-info">
            <span className="sq yellow" aria-hidden="true" />
            <strong>任务中心已暂停</strong>
            <span className="nodes-paused-banner-sep" aria-hidden="true">·</span>
            <span className="nodes-paused-banner-count mono tabular-nums">
              {allRunningNodes.length} 台节点运行中（退出后保留断点进度）
            </span>
          </div>
          <button
            type="button"
            className="danger-button nodes-paused-quit-btn"
            disabled={pausedQuitPlan.executable.length === 0}
            title={formatBatchActionDisabledReason(pausedQuitPlan)}
            onClick={() => openBatchConfirm(pausedQuitPlan, "paused_banner")}
          >
            <Power size={13} aria-hidden="true" />
            <span>
              退出全部运行中{pausedQuitPlan.executable.length > 0 ? ` (${pausedQuitPlan.executable.length})` : ""}
            </span>
          </button>
        </div>
      )}

      {selectionMode && (
        <div className="nodes-batch-bar" role="region" aria-label="批量节点操作栏">
          <div className="nodes-batch-selection">
            <div className="nodes-batch-count mono tabular-nums" role="status" aria-live="polite">
              <span className={`sq ${selectedNodes.length > 0 ? "orange" : "gray"}`} aria-hidden="true" />
              <strong>已选 {selectedNodes.length}</strong>
              {selectedNodes.length > 0 && (
                <span className="nodes-batch-count-detail">
                  运行 {selectedRunningCount} · 未启动 {selectedStoppedCount}
                  {hiddenSelectedCount > 0 ? ` · 筛选外 ${hiddenSelectedCount}` : ""}
                </span>
              )}
            </div>
            <div className="nodes-batch-quick" role="group" aria-label="快捷勾选节点">
              <button
                type="button"
                className={`nodes-batch-quick-btn ${allVisibleSelected ? "active" : ""}`.trim()}
                disabled={orderedNodes.length === 0}
                onClick={() => {
                  setSelectedKeys((current) => toggleSelectAllVisibleNodes(current, orderedNodes));
                  lastSelectedKeyRef.current = null;
                }}
              >
                {allVisibleSelected ? "取消当前全选" : `全选当前 (${orderedNodes.length})`}
              </button>
              <button
                type="button"
                className="nodes-batch-quick-btn"
                disabled={filteredRunningNodes.length === 0}
                onClick={() => selectQuickPreset(filteredRunningNodes)}
              >
                选运行中 ({filteredRunningNodes.length})
              </button>
              <button
                type="button"
                className="nodes-batch-quick-btn"
                disabled={filteredStoppedNodes.length === 0}
                onClick={() => selectQuickPreset(filteredStoppedNodes)}
              >
                选未启动 ({filteredStoppedNodes.length})
              </button>
              {filteredAbnormalNodes.length > 0 && (
                <button
                  type="button"
                  className="nodes-batch-quick-btn is-alert"
                  onClick={() => selectQuickPreset(filteredAbnormalNodes)}
                >
                  选异常 ({filteredAbnormalNodes.length})
                </button>
              )}
              {selectedNodes.length > 0 && (
                <button
                  type="button"
                  className="nodes-batch-quick-btn is-clear"
                  onClick={() => {
                    setSelectedKeys(new Set());
                    lastSelectedKeyRef.current = null;
                  }}
                >
                  清空
                </button>
              )}
            </div>
          </div>
          <div className="nodes-batch-actions" role="group" aria-label="执行批量操作">
            <button
              type="button"
              className="secondary-button nodes-batch-exec-btn"
              disabled={launchPlan.executable.length === 0}
              title={formatBatchActionDisabledReason(launchPlan)}
              onClick={() => openBatchConfirm(launchPlan, "selection")}
            >
              <Play size={13} aria-hidden="true" />
              <span>启动{launchPlan.executable.length > 0 ? ` ${launchPlan.executable.length}` : ""}</span>
            </button>
            <button
              type="button"
              className="secondary-button nodes-batch-exec-btn"
              disabled={rebootPlan.executable.length === 0}
              title={formatBatchActionDisabledReason(rebootPlan)}
              onClick={() => openBatchConfirm(rebootPlan, "selection")}
            >
              <RotateCw size={13} aria-hidden="true" />
              <span>重启{rebootPlan.executable.length > 0 ? ` ${rebootPlan.executable.length}` : ""}</span>
            </button>
            <button
              type="button"
              className="danger-button nodes-batch-exec-btn"
              disabled={quitPlan.executable.length === 0}
              title={formatBatchActionDisabledReason(quitPlan)}
              onClick={() => openBatchConfirm(quitPlan, "selection")}
            >
              <Power size={13} aria-hidden="true" />
              <span>退出{quitPlan.executable.length > 0 ? ` ${quitPlan.executable.length}` : ""}</span>
            </button>
            <button
              type="button"
              className="secondary-button nodes-batch-exec-btn"
              disabled={selectedNodes.length === 0}
              title={selectedNodes.length === 0 ? "请先选择节点" : "为已选节点批量设置额外时间段限制"}
              onClick={() => {
                if (onBatchWithSelection) onBatchWithSelection(selectedNodes);
                else onBatch();
              }}
            >
              <Settings size={13} aria-hidden="true" />
              <span>额外限制</span>
            </button>
          </div>
        </div>
      )}
      {orderedNodes.length > 0 ? (
        showGroupedSections ? (
          <div className="nodes-sections">
            {groupedSections.running.length > 0 && (
              <section className="nodes-section" aria-label="运行中节点">
                <div className="nodes-section-header">
                  <div className="nodes-section-title mono tabular-nums">
                    <span className="nodes-tab-dot is-running" aria-hidden="true" />
                    <strong>运行中</strong>
                    <span className="nodes-section-count">{groupedSections.running.length}</span>
                    {runningAbnormalCount > 0 && (
                      <span className="nodes-section-abnormal">异常 {runningAbnormalCount}</span>
                    )}
                  </div>
                </div>
                <div className="nodes-grid">{groupedSections.running.map(renderNodeCard)}</div>
              </section>
            )}
            {groupedSections.stopped.length > 0 && (
              <section className={`nodes-section is-stopped-section ${stoppedCollapsed ? "is-collapsed" : ""}`.trim()} aria-label="未启动节点">
                <div className="nodes-section-header">
                  <div className="nodes-section-title mono tabular-nums">
                    <span className="nodes-tab-dot is-stopped" aria-hidden="true" />
                    <strong>未启动</strong>
                    <span className="nodes-section-count">{groupedSections.stopped.length}</span>
                    {stoppedAbnormalCount > 0 && (
                      <span className="nodes-section-abnormal">历史异常 {stoppedAbnormalCount}</span>
                    )}
                  </div>
                  <button
                    type="button"
                    className={`nodes-section-collapse ${stoppedCollapsed ? "is-collapsed" : ""}`.trim()}
                    aria-expanded={!stoppedCollapsed}
                    onClick={() => setStoppedCollapsed((collapsed) => !collapsed)}
                  >
                    <span>{stoppedCollapsed ? "展开" : "收起"}</span>
                    <ChevronDown size={13} aria-hidden="true" />
                  </button>
                </div>
                {!stoppedCollapsed && (
                  <div className="nodes-grid">{groupedSections.stopped.map(renderNodeCard)}</div>
                )}
              </section>
            )}
          </div>
        ) : (
          <div className="nodes-grid">{orderedNodes.map(renderNodeCard)}</div>
        )
      ) : (
        <div className="empty-panel nodes-empty">
          <span>
            {hasFilter
              ? "没有匹配的节点"
              : loadError && nodes.length === 0
                ? `节点列表加载失败：${loadError}`
                : EMPTY_STATUS_MESSAGES[statusFilter]}
          </span>
          {(hasFilter || statusFilter !== "all") && (
            <button
              className="secondary-button"
              type="button"
              onClick={() => {
                onQuery("");
                onProxyFilterChange("all");
                onStatusFilterChange?.("all");
              }}
            >
              清空筛选
            </button>
          )}
        </div>
      )}
      {pendingBatchConfirm && (() => {
        const { plan } = pendingBatchConfirm;
        const actionLabel = formatBatchActionLabel(plan.action);
        const skippedParts = formatBatchSkippedSummary(plan);
        const taskCenterNotice = formatBatchTaskCenterNotice(plan.action, taskCenterState);
        const previewNodes = plan.executable.slice(0, CONFIRM_PREVIEW_NODE_LIMIT);
        const remainingCount = Math.max(0, plan.executable.length - previewNodes.length);
        const showPauseOption = plan.action === "quit" && taskCenterState === "running";
        const modal = (
          <ConfirmModal
            title={formatBatchActionConfirmTitle(plan.action, plan.executable.length)}
            confirmText={showPauseOption && pauseBeforeQuit ? `暂停并${actionLabel}` : `确认批量${actionLabel}`}
            tone={plan.action === "quit" ? "danger" : "warning"}
            busy={submittingBatch}
            error={batchConfirmError}
            privacyMode={privacyMode}
            onCancel={() => {
              if (!submittingBatch) {
                setBatchConfirmError("");
                setPendingBatchConfirm(null);
              }
            }}
            onConfirm={() => void confirmBatchOperation()}
            body={(
              <div className="batch-confirm-body">
                <div className="batch-confirm-targets">
                  <div className="batch-confirm-meta mono tabular-nums">
                    <span>执行目标：{plan.executable.length} 台</span>
                    {plan.coreBreakdown.length > 1 && (
                      <span>
                        （{plan.coreBreakdown.map((item) => `${item.coreId} ${item.count} 台`).join(" · ")}）
                      </span>
                    )}
                  </div>
                  <div className="batch-confirm-node-list">
                    {previewNodes.map((node) => (
                      <span key={nodeIdentity(node)} className="batch-confirm-node-chip">
                        <span className="mono">ID {node.index}</span>
                        {node.name && node.name !== String(node.index) && (
                          <span className={privacyMode ? "privacy-node-name" : ""}>{node.name}</span>
                        )}
                      </span>
                    ))}
                    {remainingCount > 0 && (
                      <span className="batch-confirm-node-more mono tabular-nums">等其余 {remainingCount} 台</span>
                    )}
                  </div>
                </div>
                {skippedParts.length > 0 && (
                  <p className="batch-confirm-line">自动跳过：{skippedParts.join("，")}。</p>
                )}
                {plan.action === "reboot" && plan.stoppedForRebootCount > 0 && (
                  <p className="batch-confirm-line">
                    其中 {plan.stoppedForRebootCount} 台当前未启动，重启将直接启动这些节点。
                  </p>
                )}
                <p className={`batch-confirm-line ${taskCenterNotice.tone === "warning" ? "is-strong" : ""}`.trim()}>
                  {taskCenterNotice.text}
                </p>
                {plan.executable.length > 4 && (
                  <p className="batch-confirm-line is-muted">
                    每核心最多同时执行 4 台，其余自动排队，可在右下角“节点操作”查看进度或取消排队。
                  </p>
                )}
                {showPauseOption && (
                  <label className="batch-confirm-checkbox">
                    <input
                      type="checkbox"
                      checked={pauseBeforeQuit}
                      disabled={submittingBatch}
                      onChange={(event) => setPauseBeforeQuit(event.target.checked)}
                    />
                    <span>先暂停任务中心（保留断点进度），再退出所选节点</span>
                  </label>
                )}
              </div>
            )}
          />
        );
        return typeof document !== "undefined" ? createPortal(modal, document.body) : modal;
      })()}
    </div>
  );
}
