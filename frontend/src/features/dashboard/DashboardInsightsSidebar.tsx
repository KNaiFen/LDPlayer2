import React, { useState } from "react";
import { X } from "lucide-react";
import type { DashboardStatus, NodeInfo } from "../../types";
import { attentionText } from "../../utils";
import { findNodeForRanking, rankingIdentity } from "../nodes/utils";
import { ModalShell } from "../shared/ui";

export function DashboardInsightsSidebar({
  ranking,
  nodes,
  privacyMode,
  onOpenNode,
}: {
  ranking: DashboardStatus["anomaly_ranking"];
  nodes: NodeInfo[];
  privacyMode: boolean;
  onOpenNode: (node: NodeInfo) => void;
}) {
  const [expandedOpen, setExpandedOpen] = useState(false);

  function openRankingNode(item: DashboardStatus["anomaly_ranking"][number]) {
    const node = findNodeForRanking(nodes, item);
    if (!node) {
      return;
    }
    setExpandedOpen(false);
    onOpenNode(node);
  }

  return (
    <>
      <section className="anomaly-ranking-section">
        <div className="section-header">
          <div className="section-heading-stack">
            <span className="section-kicker mono">ANOMALY RANKING</span>
            <div className="section-title-row">
              <h2>异常排行</h2>
              <span className="section-count mono">{ranking.length}</span>
            </div>
          </div>
          {ranking.length > 0 && (
            <button className="inline-link-button" type="button" onClick={() => setExpandedOpen(true)}>
              全部 →
            </button>
          )}
        </div>

        <div className="anomaly-list">
          {ranking.length > 0 ? ranking.slice(0, 6).map((item, index) => (
            <AnomalyRankingRow
              item={item}
              index={index}
              nodes={nodes}
              privacyMode={privacyMode}
              onOpen={openRankingNode}
              key={rankingIdentity(item)}
            />
          )) : (
            <div className="anomaly-empty">
              <span className="sq green" aria-hidden="true" />
              <span>当前没有值得注意的异常</span>
            </div>
          )}
        </div>
      </section>

      {expandedOpen && (
        <AnomalyRankingModal
          ranking={ranking}
          nodes={nodes}
          privacyMode={privacyMode}
          onOpenNode={openRankingNode}
          onClose={() => setExpandedOpen(false)}
        />
      )}
    </>
  );
}

function AnomalyRankingRow({
  item,
  index,
  nodes,
  privacyMode,
  onOpen,
}: {
  item: DashboardStatus["anomaly_ranking"][number];
  index: number;
  nodes: NodeInfo[];
  privacyMode: boolean;
  onOpen: (item: DashboardStatus["anomaly_ranking"][number]) => void;
}) {
  const node = findNodeForRanking(nodes, item);
  const identity = rankingIdentity(item);
  const rawName = (item.name ?? node?.name ?? "").trim();
  const showName = rawName && rawName !== identity && rawName !== String(item.node_id ?? item.index);
  const reason = item.attention_reasons[0] ?? attentionText(item.attention_level);
  const squareTone = item.attention_level === "critical"
    ? "orange"
    : item.attention_level === "warning"
      ? "yellow"
      : "gray";

  return (
    <button
      className={`anomaly-row ${item.attention_level}`.trim()}
      type="button"
      disabled={!node}
      title={node ? `打开节点 ${identity} 详情` : `未找到节点 ${identity} 配置`}
      onClick={() => onOpen(item)}
    >
      <span className="anomaly-rank-index mono">{String(index + 1).padStart(2, "0")}</span>
      <span className={`sq ${squareTone}`} aria-hidden="true" />
      <span className="anomaly-node-label">
        <strong className="anomaly-node-id mono">节点 {identity}</strong>
        {showName && (
          <span className={privacyMode ? "anomaly-node-name privacy-node-name" : "anomaly-node-name"}>
            {rawName}
          </span>
        )}
      </span>
      <em className="anomaly-reason" title={reason}>{reason}</em>
    </button>
  );
}

function AnomalyRankingModal({
  ranking,
  nodes,
  privacyMode,
  onOpenNode,
  onClose,
}: {
  ranking: DashboardStatus["anomaly_ranking"];
  nodes: NodeInfo[];
  privacyMode: boolean;
  onOpenNode: (item: DashboardStatus["anomaly_ranking"][number]) => void;
  onClose: () => void;
}) {
  return (
    <ModalShell className="small anomaly-ranking-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>异常排行</h2>
          <p className="mono">{ranking.length} 个节点</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}>
          <X size={16} />
        </button>
      </div>
      <div className="anomaly-ranking-modal-list">
        {ranking.map((item, index) => (
          <AnomalyRankingRow
            item={item}
            index={index}
            nodes={nodes}
            privacyMode={privacyMode}
            onOpen={onOpenNode}
            key={rankingIdentity(item)}
          />
        ))}
        {ranking.length === 0 && <p className="muted-text">当前没有值得注意的异常</p>}
      </div>
    </ModalShell>
  );
}
