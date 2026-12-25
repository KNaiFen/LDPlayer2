import React, { useEffect, useState } from "react";
import { ChevronDown, ChevronUp, X } from "lucide-react";
import type { NodeOperationRecord } from "../../types";
import { maskIpsInText } from "../shared/privacy";
import {
  dockSummarySquareTone,
  formatOperationElapsed,
  isNodeOperationActive,
  nodeOperationActionLabel,
  nodeOperationPhaseLabel,
  nodeOperationSquareTone,
} from "./nodeOperationsLogic";

export function NodeOperationsDock({
  operations,
  syncError = "",
  notice = "",
  privacyMode,
  onOpenNodeByKey,
  onDismissOperation,
  onClearFinished,
}: {
  operations: readonly NodeOperationRecord[];
  syncError?: string;
  notice?: string;
  privacyMode: boolean;
  onOpenNodeByKey: (nodeKey: string) => void;
  onDismissOperation: (opId: string) => void;
  onClearFinished: () => void;
}) {
  const [expanded, setExpanded] = useState(true);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const activeCount = operations.filter(isNodeOperationActive).length;
  const finishedCount = operations.length - activeCount;

  useEffect(() => {
    if (activeCount === 0) return undefined;
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [activeCount]);

  if (operations.length === 0 && !syncError && !notice) return null;

  const summaryTone = syncError && activeCount === 0 && operations.length === 0
    ? "yellow"
    : dockSummarySquareTone(operations);
  const summaryCountText = `${activeCount}/${operations.length}`;

  return (
    <aside
      className={`node-ops-dock ${expanded ? "is-expanded" : "is-collapsed"}`.trim()}
      aria-label="节点操作状态"
    >
      <div className="node-ops-dock-head">
        <button
          type="button"
          className="node-ops-dock-summary"
          aria-expanded={expanded}
          onClick={() => setExpanded((current) => !current)}
        >
          <span
            className={`sq ${summaryTone} ${activeCount > 0 ? "is-pulsing" : ""}`.trim()}
            aria-hidden="true"
          />
          <span className="node-ops-dock-title">节点操作</span>
          <span className="node-ops-dock-count mono tabular-nums">{summaryCountText}</span>
        </button>
        <div className="node-ops-dock-head-actions">
          {finishedCount > 0 && (
            <button
              type="button"
              className="node-ops-dock-clear"
              onClick={onClearFinished}
            >
              清除已完成
            </button>
          )}
          <button
            type="button"
            className="node-ops-dock-toggle"
            title={expanded ? "折叠节点操作" : "展开节点操作"}
            aria-label={expanded ? "折叠节点操作" : "展开节点操作"}
            aria-expanded={expanded}
            onClick={() => setExpanded((current) => !current)}
          >
            {expanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronUp size={14} aria-hidden="true" />}
          </button>
        </div>
      </div>

      {syncError && (
        <div className="node-ops-dock-sync" role="status" aria-live="polite">
          <span className="sq yellow" aria-hidden="true" />
          <span>{syncError}</span>
        </div>
      )}

      {notice && (
        <div className="node-ops-dock-notice" role="status" aria-live="polite">
          <span>{notice}</span>
        </div>
      )}

      {expanded && operations.length > 0 && (
        <ul className="node-ops-dock-list" aria-live="polite">
          {operations.map((op) => {
            const active = isNodeOperationActive(op);
            const tone = nodeOperationSquareTone(op);
            const actionText = nodeOperationActionLabel(op.action);
            const phaseText = nodeOperationPhaseLabel(op);
            const elapsedText = formatOperationElapsed(op, nowMs);
            const maskedError = op.error ? maskIpsInText(op.error, privacyMode) : "";
            const nodeDisplayName = op.node_name || `节点 ${op.node_id}`;

            return (
              <li
                key={op.op_id}
                className={`node-ops-dock-item is-${op.status}`.trim()}
              >
                <button
                  type="button"
                  className="node-ops-dock-item-main"
                  onClick={() => onOpenNodeByKey(op.node_key)}
                >
                  <span className="node-ops-dock-item-top">
                    <span
                      className={`sq ${tone} ${active ? "is-pulsing" : ""}`.trim()}
                      aria-hidden="true"
                    />
                    <span className="node-ops-dock-item-node">
                      <span className="mono">ID {op.node_id}</span>
                      <span className="node-ops-dock-sep" aria-hidden="true">·</span>
                      <span className={`node-ops-dock-item-name ${privacyMode ? "privacy-node-name" : ""}`.trim()}>
                        {nodeDisplayName}
                      </span>
                    </span>
                    <span className="node-ops-dock-item-time mono tabular-nums">{elapsedText}</span>
                  </span>
                  <span className="node-ops-dock-item-meta">
                    <span>{actionText}</span>
                    <span className="node-ops-dock-sep" aria-hidden="true">·</span>
                    <span className={`node-ops-dock-item-phase is-${op.status}`.trim()}>{phaseText}</span>
                  </span>
                  {op.status === "failed" && maskedError && (
                    <span className="node-ops-dock-item-error" title={maskedError}>
                      {maskedError}
                    </span>
                  )}
                </button>
                {!active && (
                  <button
                    type="button"
                    className="node-ops-dock-item-close"
                    title="关闭记录"
                    aria-label="关闭记录"
                    onClick={() => onDismissOperation(op.op_id)}
                  >
                    <X size={13} aria-hidden="true" />
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </aside>
  );
}
