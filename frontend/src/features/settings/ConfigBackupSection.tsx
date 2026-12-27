import React, { useState } from "react";
import { X } from "lucide-react";
import type { ConfigBackup, ConfigDiffResponse } from "../../types";
import { formatDateTime } from "../../utils";
import { ModalShell } from "../shared/ui";
import { formatSettingsDiffEntries } from "./logic";

export function ConfigBackupSection({
  backups,
  totalCount,
  hasMore,
  loading = false,
  loadingMore,
  backupError,
  busy,
  onRetry,
  onLoadMore,
  onDiff,
  onRequestRestore,
}: {
  backups: ConfigBackup[];
  totalCount: number;
  hasMore: boolean;
  loading?: boolean;
  loadingMore: boolean;
  backupError: string;
  busy: boolean;
  onRetry?: () => void;
  onLoadMore: () => void;
  onDiff: (backup: ConfigBackup) => void;
  onRequestRestore: (backup: ConfigBackup) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const visibleBackups = expanded ? backups : backups.slice(0, 5);
  return (
    <section className="config-backup-panel">
      <div className="config-backup-inner">
        <div className="section-heading compact">
          <div>
            <h2>配置备份</h2>
          </div>
        </div>
        {backupError && (
          <div className="backup-error" role="alert">
            <span>{backupError}</span>
            {onRetry && (
              <button className="secondary-button backup-retry-btn" type="button" disabled={busy || loading} onClick={onRetry}>
                重试
              </button>
            )}
          </div>
        )}
        {loading && backups.length === 0 ? (
          <div className="empty-inline">加载配置备份…</div>
        ) : backups.length === 0 ? (
          !backupError && <div className="empty-inline">暂无配置备份</div>
        ) : (
          <div className="backup-list">
            {visibleBackups.map((backup) => (
              <div className="backup-row" key={backup.id}>
                <div>
                  <strong>{formatDateTime(backup.created_at)}</strong>
                  <span>{backup.reason} · {backup.changed_fields.length} 项变化</span>
                </div>
                <div className="button-row">
                  <button className="secondary-button" type="button" disabled={busy} onClick={() => onDiff(backup)}>
                    差异
                  </button>
                  <button className="secondary-button danger" type="button" disabled={busy} onClick={() => onRequestRestore(backup)}>
                    回滚
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
        {(backups.length > 5 || hasMore) && (
          <div className="button-row backup-list-actions">
            <button className="secondary-button" type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
              {expanded ? "收起" : `展开全部已加载（当前 ${visibleBackups.length} / 已加载 ${backups.length} 条）`}
            </button>
            {expanded && hasMore && (
              <button className="secondary-button" type="button" disabled={busy || loadingMore} onClick={onLoadMore}>
                {loadingMore ? "加载中…" : `加载更多备份（已加载 ${backups.length} / 共 ${totalCount} 条）`}
              </button>
            )}
          </div>
        )}
      </div>
    </section>
  );
}

export function RestoreBackupConfirmBody({
  backup,
  diff,
}: {
  backup: ConfigBackup;
  diff: ConfigDiffResponse | null;
}) {
  const impacts = diff ? [
    `${diff.changed_fields.length} 项变化`,
    diff.replan_required ? "需要重排调度" : "不需要重排调度",
    diff.restart_required ? "部分需要重启" : "无需重启",
  ] : ["正在读取差异"];

  return (
    <div className="action-impact-body">
      <p>回滚会先自动备份当前配置，再写回所选备份。</p>
      <div className="action-impact-panel">
        <strong>{backup.reason} · {formatDateTime(backup.created_at)}</strong>
        {impacts.map((item) => <span key={item}>{item}</span>)}
        {diff?.warnings.slice(0, 3).map((warning) => (
          <span className="impact-warning warning" key={warning}>{warning}</span>
        ))}
      </div>
    </div>
  );
}

export function SettingsDiffModal({
  diff,
  onClose,
}: {
  diff: ConfigDiffResponse;
  onClose: () => void;
}) {
  const entries = formatSettingsDiffEntries(diff.changes);
  return (
    <ModalShell className="settings-diff-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>配置变更摘要</h2>
          <p>
            {diff.changed_fields.length} 项变化 · {diff.replan_required ? "需要重排调度" : "不需要重排调度"} · {diff.restart_required ? "部分需要重启" : "无需重启"}
          </p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}>
          <X size={18} />
        </button>
      </div>
      {diff.warnings.length > 0 && <div className="config-impact">{diff.warnings.join("；")}</div>}
      <div className="diff-list">
        {entries.length > 0 ? (
          <>
            {entries.slice(0, 80).map((entry) => (
              <div className="diff-row" key={entry.key}>
                <strong>{entry.label}</strong>
                <span>{entry.before} → {entry.after}</span>
              </div>
            ))}
            {entries.length > 80 && (
              <div className="diff-truncated-note tabular-nums" role="status">
                另有 {entries.length - 80} 项未展开
              </div>
            )}
          </>
        ) : <div className="empty-inline">没有配置变化</div>}
      </div>
    </ModalShell>
  );
}
