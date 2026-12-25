import React from "react";
import { AlertTriangle } from "lucide-react";
import { ConfirmModal } from "../shared/ui";
import {
  CONFIG_GUARD_DIFF_CHANGE_META,
  formatConfigGuardDiffValue,
  resolveConfigGuardStatusMeta,
} from "./logic";
import type { VmConfigGuardDiffItem, VmConfigGuardItem, VmConfigGuardStatus } from "./types";

export function ConfigGuardStatusChip({ status }: { status: VmConfigGuardStatus }) {
  const meta = resolveConfigGuardStatusMeta(status);
  return (
    <span className={`ops-state-chip ops-cg-status-chip ${meta.className}`}>
      <span className={`sq ${meta.squareTone}`} aria-hidden="true" />
      <span>{meta.label}</span>
    </span>
  );
}

export function ConfigGuardDiffTable({
  diff,
  diffCount,
  loading = false,
  error = "",
  onRetry,
  compact = false,
}: {
  diff: VmConfigGuardDiffItem[] | null;
  diffCount?: number | null;
  loading?: boolean;
  error?: string;
  onRetry?: () => void;
  compact?: boolean;
}) {
  if (loading) {
    return (
      <div className={`ops-cg-diff-panel ${compact ? "is-compact" : ""}`.trim()} aria-label="正在加载配置差异">
        <div className="ops-skeleton-rows ops-cg-diff-skeleton">
          <div className="ops-skeleton-line" />
          <div className="ops-skeleton-line" />
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className={`ops-cg-diff-panel is-error ${compact ? "is-compact" : ""}`.trim()} role="alert">
        <AlertTriangle size={14} aria-hidden="true" />
        <span>差异加载失败：{error}</span>
        {onRetry && (
          <button className="secondary-button ops-inline-retry" type="button" onClick={onRetry}>
            重试
          </button>
        )}
      </div>
    );
  }

  if (!diff || diff.length === 0) {
    return (
      <div className={`ops-cg-diff-panel is-empty ${compact ? "is-compact" : ""}`.trim()}>
        <span>未检测到语义配置差异（已忽略窗口几何键）。</span>
      </div>
    );
  }

  const totalCount = typeof diffCount === "number" && diffCount > diff.length ? diffCount : diff.length;

  return (
    <div className={`ops-cg-diff-panel ${compact ? "is-compact" : ""}`.trim()}>
      <div className="ops-cg-diff-table" role="table" aria-label="配置键级差异对比">
        <div className="ops-cg-diff-head" role="row">
          <span role="columnheader">键名</span>
          <span role="columnheader">黄金基线</span>
          <span role="columnheader">当前现场</span>
          <span role="columnheader">变更</span>
        </div>
        {diff.map((row) => {
          const changeMeta = CONFIG_GUARD_DIFF_CHANGE_META[row.change];
          return (
            <div className={`ops-cg-diff-row ${changeMeta.className}`} key={row.key} role="row">
              <span className="ops-cg-diff-cell mono ops-cg-diff-key" role="cell" data-label="键名">
                {row.key}
              </span>
              <span className="ops-cg-diff-cell mono ops-cg-diff-val" role="cell" data-label="黄金基线">
                {formatConfigGuardDiffValue(row.baseline, row.change === "added")}
              </span>
              <span className="ops-cg-diff-cell mono ops-cg-diff-val" role="cell" data-label="当前现场">
                {formatConfigGuardDiffValue(row.current, row.change === "removed")}
              </span>
              <span className="ops-cg-diff-cell" role="cell" data-label="变更">
                <span className={`ops-cg-change-tag ${changeMeta.className}`}>{changeMeta.label}</span>
              </span>
            </div>
          );
        })}
      </div>
      {totalCount > diff.length && (
        <div className="ops-cg-diff-footnote tabular-nums">
          仅展示前 {diff.length} 项，共 {totalCount} 项语义差异。
        </div>
      )}
    </div>
  );
}

export type ConfigGuardConfirmState = {
  action: "restore" | "unenroll";
  items: Pick<VmConfigGuardItem, "node_id" | "running" | "ldp_name" | "current_summary" | "summary" | "status">[];
};

export function ConfigGuardConfirmModal({
  state,
  coreId,
  busy,
  onCancel,
  onConfirm,
}: {
  state: ConfigGuardConfirmState;
  coreId: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const isRestore = state.action === "restore";
  const runningIds = state.items.filter((item) => item.running === true).map((item) => item.node_id);
  const nonHealthyUnenrollItems = !isRestore
    ? state.items.filter((item) => item.status !== undefined && item.status !== "healthy")
    : [];
  const effectiveItems = isRestore
    ? state.items.filter((item) => item.running !== true)
    : state.items;
  const nodeIds = effectiveItems.map((item) => item.node_id);
  const previewIds = nodeIds.slice(0, 18).map((id) => `#${id}`).join("、");
  const idSummary = nodeIds.length > 0
    ? (nodeIds.length > 18 ? `${previewIds} 等 ${nodeIds.length} 台` : previewIds)
    : "无停机可恢复实例";

  return (
    <ConfirmModal
      title={isRestore ? `确认恢复 ${nodeIds.length} 台实例的黄金基线？` : `确认将 ${nodeIds.length} 台实例移出配置守护？`}
      description={<span className="mono">{coreId} · {idSummary}</span>}
      body={(
        <div className="action-impact-body">
          <p>
            {isRestore
              ? "将把现场 leidian<N>.config 原子还原为黄金基线并归档当前损坏/漂移文件，仅停机节点可安全恢复。"
              : "移出后将不再校验或自动恢复其配置文件；若已开启严格模式，后续启动将被配置守护阻止。"}
          </p>
          {isRestore && runningIds.length > 0 && (
            <div className="action-impact-panel">
              <span className="impact-warning warning">
                已排除以下运行中实例（需先停机后再恢复）：{runningIds.map((id) => `#${id}`).join("、")}
              </span>
            </div>
          )}
          {!isRestore && (nonHealthyUnenrollItems.length > 0 || runningIds.length > 0) && (
            <div className="action-impact-panel">
              {nonHealthyUnenrollItems.length > 0 && (
                <span className="impact-warning warning">
                  包含 {nonHealthyUnenrollItems.length} 台非健康实例（移出后不再告警或自动恢复）：
                  {nonHealthyUnenrollItems
                    .slice(0, 12)
                    .map((item) => `#${item.node_id}(${resolveConfigGuardStatusMeta(item.status!).label})`)
                    .join("、")}
                  {nonHealthyUnenrollItems.length > 12 ? " 等" : ""}
                </span>
              )}
              {runningIds.length > 0 && (
                <span className="impact-warning warning">
                  包含 {runningIds.length} 台运行中实例：{runningIds.slice(0, 12).map((id) => `#${id}`).join("、")}
                  {runningIds.length > 12 ? " 等" : ""}
                </span>
              )}
            </div>
          )}
        </div>
      )}
      confirmText={isRestore ? "确认恢复基线" : "确认移出监管"}
      busy={busy}
      onCancel={onCancel}
      onConfirm={() => {
        if (isRestore && nodeIds.length === 0) {
          onCancel();
          return;
        }
        onConfirm();
      }}
    />
  );
}
