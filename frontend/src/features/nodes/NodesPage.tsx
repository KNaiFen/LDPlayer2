import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, Layers, Search, Settings, X } from "lucide-react";
import type { NodeInfo, NodePreviewHealth, PreviewHealthResponse } from "../../types";
import { nodeIdentity } from "./utils";
import { NodeCard } from "./NodeCard";
import {
  countNodesByRunState,
  filterNodesByStatus,
  formatNodeProxyEgressOptionLabel,
  formatNodeProxyFilterLabel,
  isNodeAbnormalForDisplay,
  nodeSortGroup,
  partitionNodesByRunState,
  type NodeProxyEgressOption,
  type NodeProxyFilterValue,
  type NodeSortMode,
  type NodeStatusFilter,
} from "./logic";

export type { NodeProxyFilterValue, NodeSortMode, NodeStatusFilter } from "./logic";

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
  loadError = "",
  onQuery,
  onSortModeChange,
  onStatusFilterChange,
  onGroupByStatusChange,
  onProxyFilterChange,
  onOpenNode,
  onBatch,
}: {
  nodes: NodeInfo[];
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
  loadError?: string;
  onQuery: (value: string) => void;
  onSortModeChange: (value: NodeSortMode) => void;
  onStatusFilterChange?: (value: NodeStatusFilter) => void;
  onGroupByStatusChange?: (value: boolean) => void;
  onProxyFilterChange: (value: NodeProxyFilterValue) => void;
  onOpenNode: (node: NodeInfo) => void;
  onBatch: () => void;
}) {
  const [proxyMenuOpen, setProxyMenuOpen] = useState(false);
  const [stoppedCollapsed, setStoppedCollapsed] = useState(false);
  const searchWrapRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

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

  function selectProxyFilter(nextFilter: NodeProxyFilterValue) {
    onProxyFilterChange(nextFilter);
    setProxyMenuOpen(false);
  }

  function renderNodeCard(node: NodeInfo) {
    return (
      <NodeCard
        key={nodeIdentity(node)}
        node={node}
        previewHealth={previewHealthByNode.get(nodeIdentity(node)) ?? null}
        privacyMode={privacyMode}
        cardPreviewPaused={cardPreviewPaused}
        cardPreviewIntervalSeconds={cardPreviewIntervalSeconds}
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
          <button className="secondary-button nodes-batch-button" type="button" onClick={onBatch}>
            <Settings size={14} aria-hidden="true" /> 批量额外限制
          </button>
        </div>
      </div>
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
    </div>
  );
}
