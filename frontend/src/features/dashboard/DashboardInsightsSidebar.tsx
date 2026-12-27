import React, { useState } from "react";
import { X } from "lucide-react";
import type { DashboardBurstAlert, DashboardStatus, NodeInfo } from "../../types";
import { attentionText } from "../../utils";
import { findNodeForRanking, rankingIdentity } from "../nodes/utils";
import { ModalShell } from "../shared/ui";
import { formatBurstAlertSummary } from "./logic";

export function DashboardInsightsSidebar({
  ranking,
  burstAlerts = [],
  nodes,
  privacyMode,
  unavailable = false,
  error,
  onRetry,
  onOpenNode,
}: {
  ranking: DashboardStatus["anomaly_ranking"];
  burstAlerts?: DashboardBurstAlert[];
  nodes: NodeInfo[];
  privacyMode: boolean;
  unavailable?: boolean;
  error?: string;
  onRetry?: () => void;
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
              <span className="section-count mono">{unavailable ? "—" : ranking.length}</span>
            </div>
          </div>
          {!unavailable && ranking.length > 0 && (
            <button className="inline-link-button" type="button" onClick={() => setExpandedOpen(true)}>
              全部 →
            </button>
          )}
        </div>

        {!unavailable && burstAlerts.length > 0 && (
          <div className="burst-alert-panel" role="status" aria-label="集体异常聚合提示">
            <div className="burst-alert-header">
              <span className="burst-alert-kicker">
                <span className="sq orange" aria-hidden="true" />
                <span>疑似集体爆发 · 同规则高频重启</span>
              </span>
              <span className="burst-alert-count mono">{burstAlerts.length}</span>
            </div>
            <div className="burst-alert-list">
              {burstAlerts.map((alert) => {
                const summary = formatBurstAlertSummary(alert);
                return (
                  <div
                    className="burst-alert-row"
                    key={`${alert.core_id}:${alert.rule_id}`}
                    title={summary.tooltip}
                  >
                    <div className="burst-alert-main">
                      <strong className="burst-alert-rule mono">{summary.headline}</strong>
                      <span className="burst-alert-meta">{summary.meta}</span>
                    </div>
                    <span className="burst-alert-stat mono">
                      <strong>{alert.affected_nodes}</strong> 节点 · {alert.event_count} 次
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        )}

        <div className="anomaly-list">
          {unavailable ? (
            <div className="anomaly-empty" role="status">
              <span className="anomaly-empty-lead">
                <span className={`sq ${error ? "red" : "gray"}`} aria-hidden="true" />
                <span>{error ? "状态未知 · 异常排行加载失败" : "状态未知 · 暂未获取异常排行"}</span>
              </span>
              {onRetry && (
                <button className="inline-link-button" type="button" onClick={onRetry}>
                  重试
                </button>
              )}
            </div>
          ) : ranking.length > 0 ? ranking.slice(0, 6).map((item, index) => (
            <AnomalyRankingRow
              item={item}
              index={index}
              nodes={nodes}
              privacyMode={privacyMode}
              onOpen={openRankingNode}
              key={rankingIdentity(item)}
            />
          )) : burstAlerts.length === 0 && (
            <div className="anomaly-empty">
              <span className="anomaly-empty-lead">
                <span className="sq green" aria-hidden="true" />
                <span>当前没有异常节点</span>
              </span>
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
