import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, Search, Settings, X } from "lucide-react";
import type { NodeInfo, NodePreviewHealth, PreviewHealthResponse } from "../../types";
import { isActiveNode, nodeIdentity } from "./utils";
import { NodeCard } from "./NodeCard";
import {
  formatNodeProxyEgressOptionLabel,
  formatNodeProxyFilterLabel,
  nodeSortGroup,
  type NodeProxyEgressOption,
  type NodeProxyFilterValue,
  type NodeSortMode,
} from "./logic";

export type { NodeProxyFilterValue, NodeSortMode } from "./logic";

const PROXY_STATUS_FILTER_OPTIONS: ReadonlyArray<{ value: NodeProxyFilterValue; label: string }> = [
  { value: "all", label: "全部代理" },
  { value: "fallback", label: "仅回退中" },
  { value: "unavailable", label: "代理不可用或离线" },
  { value: "unbound", label: "未绑定代理" },
];

export function NodesPage({
  nodes,
  previewHealth,
  query,
  sortMode,
  hasProxyNodes,
  proxyFilter,
  proxyEgressOptions,
  privacyMode,
  cardPreviewPaused,
  cardPreviewIntervalSeconds,
  onQuery,
  onSortModeChange,
  onProxyFilterChange,
  onOpenNode,
  onBatch,
}: {
  nodes: NodeInfo[];
  previewHealth: PreviewHealthResponse | null;
  query: string;
  sortMode: NodeSortMode;
  hasProxyNodes: boolean;
  proxyFilter: NodeProxyFilterValue;
  proxyEgressOptions: Array<NodeProxyEgressOption | string>;
  privacyMode: boolean;
  cardPreviewPaused: boolean;
  cardPreviewIntervalSeconds: number;
  onQuery: (value: string) => void;
  onSortModeChange: (value: NodeSortMode) => void;
  onProxyFilterChange: (value: NodeProxyFilterValue) => void;
  onOpenNode: (node: NodeInfo) => void;
  onBatch: () => void;
}) {
  const [proxyMenuOpen, setProxyMenuOpen] = useState(false);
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
  const orderedNodes = useMemo(
    () => nodes
      .map((node, order) => ({ node, order }))
      .sort((left, right) => {
        const groupDiff = nodeSortGroup(left.node, sortMode) - nodeSortGroup(right.node, sortMode);
        if (groupDiff !== 0) return groupDiff;
        return left.order - right.order;
      })
      .map((item) => item.node),
    [nodes, sortMode],
  );
  const runningCount = useMemo(
    () => orderedNodes.filter((node) => node.status === true || isActiveNode(node)).length,
    [orderedNodes],
  );
  const abnormalCount = useMemo(
    () => orderedNodes.filter((node) => node.attention_level === "critical" || node.attention_level === "warning").length,
    [orderedNodes],
  );
  const hasQuery = query.trim().length > 0;
  const hasActiveProxyFilter = hasProxyNodes && proxyFilter !== "all";
  const hasFilter = hasQuery || hasActiveProxyFilter;
  const summaryTitle = orderedNodes.length === 0 && hasFilter ? "0 个匹配" : `${orderedNodes.length} 个节点`;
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

  return (
    <div className="nodes-page">
      <div className="nodes-toolbar">
        <div className="nodes-summary">
          <strong className="mono">{summaryTitle}</strong>
          <div className="nodes-summary-meta mono tabular-nums">
            <span>运行中 {runningCount}</span>
            <span className="summary-sep" aria-hidden="true">·</span>
            <span className={abnormalCount > 0 ? "is-abnormal" : ""}>异常 {abnormalCount}</span>
          </div>
        </div>
        <div className="nodes-toolbar-controls">
          <div className="nodes-sort-toggle" role="group" aria-label="节点排序方式">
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
        <div className="nodes-grid">
          {orderedNodes.map((node) => (
            <NodeCard
              key={nodeIdentity(node)}
              node={node}
              previewHealth={previewHealthByNode.get(nodeIdentity(node)) ?? null}
              privacyMode={privacyMode}
              cardPreviewPaused={cardPreviewPaused}
              cardPreviewIntervalSeconds={cardPreviewIntervalSeconds}
              onOpen={onOpenNode}
            />
          ))}
        </div>
      ) : (
        <div className="empty-panel nodes-empty">{hasFilter ? "没有匹配的节点" : "暂无节点"}</div>
      )}
    </div>
  );
}
