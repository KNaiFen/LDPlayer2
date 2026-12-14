import React, { useMemo } from "react";
import { Search, Settings } from "lucide-react";
import type { NodeInfo, NodePreviewHealth, PreviewHealthResponse } from "../../types";
import { isActiveNode, nodeIdentity } from "./utils";
import { NodeCard } from "./NodeCard";
import { nodeSortGroup, type NodeSortMode } from "./logic";

export type { NodeSortMode } from "./logic";

export function NodesPage({
  nodes,
  previewHealth,
  query,
  sortMode,
  privacyMode,
  cardPreviewPaused,
  cardPreviewIntervalSeconds,
  onQuery,
  onSortModeChange,
  onOpenNode,
  onBatch,
}: {
  nodes: NodeInfo[];
  previewHealth: PreviewHealthResponse | null;
  query: string;
  sortMode: NodeSortMode;
  privacyMode: boolean;
  cardPreviewPaused: boolean;
  cardPreviewIntervalSeconds: number;
  onQuery: (value: string) => void;
  onSortModeChange: (value: NodeSortMode) => void;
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
  const runningCount = orderedNodes.filter((node) => isActiveNode(node)).length;
  const abnormalCount = orderedNodes.filter((node) => node.attention_level === "critical" || node.attention_level === "warning").length;
  const hasQuery = query.trim().length > 0;
  const summaryTitle = orderedNodes.length === 0 && hasQuery ? "0 个匹配" : `${orderedNodes.length} 个节点`;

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
          <label className="search-box">
            <Search size={15} aria-hidden="true" />
            <input
              aria-label="搜索节点"
              placeholder="搜索节点编号、名称或运行计划"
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
        <div className="empty-panel nodes-empty">{hasQuery ? "没有匹配的节点" : "暂无节点"}</div>
      )}
    </div>
  );
}
