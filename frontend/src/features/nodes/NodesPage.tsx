import React, { useMemo } from "react";
import { Search, Settings } from "lucide-react";
import type { NodeInfo, NodePreviewHealth, PreviewHealthResponse } from "../../types";
import { maskIpsInText } from "../shared/privacy";
import { isActiveNode, nodeIdentity } from "./utils";
import { NodeCard } from "./NodeCard";
import { nodeSortGroup, type NodeProxyFilterValue, type NodeSortMode } from "./logic";

export type { NodeProxyFilterValue, NodeSortMode } from "./logic";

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
  proxyEgressOptions: string[];
  privacyMode: boolean;
  cardPreviewPaused: boolean;
  cardPreviewIntervalSeconds: number;
  onQuery: (value: string) => void;
  onSortModeChange: (value: NodeSortMode) => void;
  onProxyFilterChange: (value: NodeProxyFilterValue) => void;
  onOpenNode: (node: NodeInfo) => void;
  onBatch: () => void;
}) {
  const previewHealthByNode = useMemo(
    () => new Map<string, NodePreviewHealth>(previewHealth?.nodes.map((item) => [item.node_key, item])),
    [previewHealth?.nodes],
  );
  const orderedNodes = nodes
    .map((node, order) => ({ node, order }))
    .sort((left, right) => {
      const groupDiff = nodeSortGroup(left.node, sortMode) - nodeSortGroup(right.node, sortMode);
      if (groupDiff !== 0) return groupDiff;
      return left.order - right.order;
    })
    .map((item) => item.node);
  const runningCount = orderedNodes.filter((node) => node.status === true || isActiveNode(node)).length;
  const abnormalCount = orderedNodes.filter((node) => node.attention_level === "critical" || node.attention_level === "warning").length;
  const hasQuery = query.trim().length > 0;
  const hasFilter = hasQuery || (hasProxyNodes && proxyFilter !== "all");
  const summaryTitle = orderedNodes.length === 0 && hasFilter ? "0 个匹配" : `${orderedNodes.length} 个节点`;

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
          {hasProxyNodes && (
            <select
              className="nodes-proxy-filter"
              aria-label="按代理出口筛选"
              value={proxyFilter}
              onChange={(event) => onProxyFilterChange(event.target.value as NodeProxyFilterValue)}
            >
              <option value="all">全部代理</option>
              <option value="fallback">仅回退中</option>
              <option value="unavailable">代理不可用或离线</option>
              <option value="unbound">未绑定代理</option>
              {proxyEgressOptions.map((name) => (
                <option key={name} value={`egress:${name}`}>
                  {maskIpsInText(name, privacyMode)}
                </option>
              ))}
            </select>
          )}
          <label className="search-box">
            <Search size={15} aria-hidden="true" />
            <input
              aria-label="搜索节点"
              placeholder={hasProxyNodes ? "搜索节点、计划或代理端口/出口" : "搜索节点编号、名称或运行计划"}
              value={query}
              onChange={(event) => onQuery(event.target.value)}
            />
          </label>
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
