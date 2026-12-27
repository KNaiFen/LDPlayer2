import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Lock, Package, ShieldAlert, X } from "lucide-react";
import { isAbortError } from "../../api";
import { ModalShell } from "../shared/ui";
import { createOpsJobs, fetchCoreDisks, fetchOpsArtifacts, previewOpsJobs } from "./api";
import {
  buildApkInstallPayload,
  buildDiskMaintenancePayload,
  buildExecutorScriptPushPayload,
  buildGuestTrimPayload,
  DEFAULT_DISK_COMPACT_OPTIONS,
  EXECUTOR_SCRIPT_DEPLOY_NOTICE,
  filterArtifactsByCreatorMode,
  formatArtifactError,
  formatArtifactSize,
  formatDiskBytes,
  formatOpsQueueError,
  formatShortJobId,
  formatShortSha256,
  getApkMetadata,
  getScriptExt,
  isApkArtifact,
  isDiskTxProtocolSupported,
  resolveDiskBackupKindLabel,
  resolveGuestTrimActionLabel,
  resolveOpsErrorCodeLabel,
  resolveOpsModeMeta,
  resolveOpsWarningLabel,
  ROOT_FOUR_STATE_GUIDE,
  type DiskCompactOptions,
} from "./logic";
import type {
  ApkToolsStatus,
  DiskActionMode,
  DiskShutdownMode,
  GuestTrimAction,
  GuestTrimTier,
  OpsArtifact,
  OpsCreatorMode,
  OpsPreviewConflict,
  OpsPreviewResponse,
  OpsRequest,
  OpsTarget,
} from "./types";

export type DiskOptionsValue = {
  action: DiskActionMode;
  shutdownMode: DiskShutdownMode;
  drainTimeoutMinutes: number;
  gracefulConfirmed: boolean;
  compactOptions: DiskCompactOptions;
};

export const DEFAULT_DISK_OPTIONS_VALUE: DiskOptionsValue = {
  action: "disk_audit",
  shutdownMode: "soft_drain",
  drainTimeoutMinutes: 45,
  gracefulConfirmed: false,
  compactOptions: { ...DEFAULT_DISK_COMPACT_OPTIONS },
};

export type ApkDistributionOptions = {
  grantBasicPermissions: boolean;
  checkOrEnableRoot: boolean;
  confirmEnableInstanceRoot: boolean;
  autoGrantRootDialog: boolean;
};

export type ScriptDistributionOptions = {
  setAsSelected: boolean;
  cleanupDuplicateCopies: boolean;
};

export const DEFAULT_APK_DISTRIBUTION_OPTIONS: ApkDistributionOptions = {
  grantBasicPermissions: false,
  checkOrEnableRoot: false,
  confirmEnableInstanceRoot: false,
  autoGrantRootDialog: false,
};

export const DEFAULT_SCRIPT_DISTRIBUTION_OPTIONS: ScriptDistributionOptions = {
  setAsSelected: false,
  cleanupDuplicateCopies: false,
};

function formatConflictDetail(conflict: OpsPreviewConflict): string {
  const parts: string[] = [];
  if (typeof conflict.node_id === "number") parts.push(`节点 #${conflict.node_id}`);
  if (typeof conflict.disk_type === "string" && conflict.disk_type) parts.push(conflict.disk_type);
  if (typeof conflict.backup_id === "string" && conflict.backup_id) parts.push(`备份 ${formatShortJobId(conflict.backup_id)}`);
  if (typeof conflict.required === "number") {
    parts.push(`需要协议 v${conflict.required}，当前 ${conflict.actual == null ? "未知" : `v${conflict.actual}`}`);
  }
  if (conflict.detail) {
    if (typeof conflict.detail === "string") {
      parts.push(conflict.detail);
    } else if (typeof conflict.detail === "object" && !Array.isArray(conflict.detail)) {
      const rec = conflict.detail as { missing?: unknown; detail?: unknown; message?: unknown };
      if (Array.isArray(rec.missing) && rec.missing.length > 0) {
        parts.push(`缺失工具：${rec.missing.map(String).join("、")}`);
      } else if (typeof rec.message === "string" && rec.message.trim()) {
        parts.push(rec.message.trim());
      } else if (typeof rec.detail === "string" && rec.detail.trim()) {
        parts.push(rec.detail.trim());
      } else {
        try {
          parts.push(JSON.stringify(conflict.detail));
        } catch {
          parts.push(String(conflict.detail));
        }
      }
    } else {
      parts.push(String(conflict.detail));
    }
  }
  return parts.join(" · ");
}

export function OpsDiskOptionsPanel({
  value,
  protocolSupported,
  protocolVersion,
  allowActionSwitch = true,
  disabled = false,
  onChange,
}: {
  value: DiskOptionsValue;
  protocolSupported: boolean;
  protocolVersion?: number | null;
  allowActionSwitch?: boolean;
  disabled?: boolean;
  onChange: (next: DiskOptionsValue) => void;
}) {
  const isCompact = value.action === "disk_compact";
  const compactBlocked = !protocolSupported;

  return (
    <div className="ops-dist-options ops-disk-options" role="group" aria-label="磁盘维护选项">
      {allowActionSwitch && (
        <div className="ops-disk-action-switch" role="radiogroup" aria-label="执行动作">
          <label className={`ops-disk-radio-card ${value.action === "disk_audit" ? "is-active" : ""}`.trim()}>
            <input
              type="radio"
              name="ops-disk-action"
              checked={value.action === "disk_audit"}
              disabled={disabled}
              onChange={() => onChange({ ...value, action: "disk_audit" })}
            />
            <span>
              <strong>离线审计（只读）</strong>
              <span>停机扫描 ext4 与重复 GTE，不写入原盘。</span>
            </span>
          </label>
          <label
            className={`ops-disk-radio-card ${isCompact ? "is-active" : ""} ${compactBlocked ? "is-disabled" : ""}`.trim()}
          >
            <input
              type="radio"
              name="ops-disk-action"
              checked={isCompact}
              disabled={disabled || compactBlocked}
              onChange={() => onChange({ ...value, action: "disk_compact" })}
            />
            <span>
              <strong>手动瘦身（写盘）</strong>
              <span>
                {compactBlocked
                  ? `协议版本不足（当前 ${protocolVersion ?? "未知"}，需 ≥ v2）`
                  : "候选副本修复瘦身，单次发布并保留原盘备份。"}
              </span>
            </span>
          </label>
        </div>
      )}

      {isCompact && compactBlocked && (
        <div className="ops-inline-error ops-modal-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            当前工具包磁盘事务协议为 {protocolVersion ?? "未知"}，需升级至 Stage 7 v2 工具包才可执行写盘瘦身。
          </span>
        </div>
      )}

      <div className="ops-disk-option-block">
        <div className="ops-dist-options-title">停机排空模式</div>
        <div className="ops-disk-action-switch" role="radiogroup" aria-label="停机排空模式">
          <label className={`ops-disk-radio-card ${value.shutdownMode === "soft_drain" ? "is-active" : ""}`.trim()}>
            <input
              type="radio"
              name="ops-disk-shutdown-mode"
              checked={value.shutdownMode === "soft_drain"}
              disabled={disabled}
              onChange={() => onChange({ ...value, shutdownMode: "soft_drain", gracefulConfirmed: false })}
            />
            <span>
              <strong>软等待自然完成（soft_drain）</strong>
              <span>拦截新启动，等待在跑实例结算；超时后逐台优雅停机。</span>
            </span>
          </label>
          <label className={`ops-disk-radio-card ${value.shutdownMode === "graceful_now" ? "is-active is-danger" : ""}`.trim()}>
            <input
              type="radio"
              name="ops-disk-shutdown-mode"
              checked={value.shutdownMode === "graceful_now"}
              disabled={disabled}
              onChange={() => onChange({ ...value, shutdownMode: "graceful_now", gracefulConfirmed: false })}
            />
            <span>
              <strong>立即优雅停机（graceful_now）</strong>
              <span>立刻拦截新启动并逐台通知在跑实例优雅退场（须二次确认）。</span>
            </span>
          </label>
        </div>

        {value.shutdownMode === "soft_drain" ? (
          <label className="field-line compact-field ops-disk-number-field">
            <span>软排空超时（分钟，0–1440）</span>
            <input
              className="ops-input tabular-nums"
              type="number"
              min={0}
              max={1440}
              disabled={disabled}
              value={value.drainTimeoutMinutes}
              onChange={(event) => {
                const parsed = Math.floor(Number(event.target.value));
                onChange({
                  ...value,
                  drainTimeoutMinutes: Number.isFinite(parsed) ? Math.min(1440, Math.max(0, parsed)) : 0,
                });
              }}
            />
          </label>
        ) : (
          <label className="ops-dist-check ops-disk-graceful-confirm">
            <input
              type="checkbox"
              checked={value.gracefulConfirmed}
              disabled={disabled}
              onChange={(event) => onChange({ ...value, gracefulConfirmed: event.target.checked })}
            />
            <span className="ops-dist-check-body">
              <strong>二次确认：我已了解将立即对受影响在跑实例执行优雅停机</strong>
              <span>仍不会强杀外部多开器或非纳管实例；遇外部占用会保持排空并上报。</span>
            </span>
          </label>
        )}
      </div>

      {isCompact && (
        <div className="ops-disk-option-block">
          <div className="ops-dist-options-title">瘦身参数（写前双身份事务保护）</div>

          <label className="field-line compact-field ops-disk-number-field">
            <span>最低节省阈值（MiB，0–1048576）</span>
            <input
              className="ops-input tabular-nums"
              type="number"
              min={0}
              max={1048576}
              disabled={disabled}
              value={value.compactOptions.minSavingsMib}
              onChange={(event) => {
                const parsed = Math.floor(Number(event.target.value));
                onChange({
                  ...value,
                  compactOptions: {
                    ...value.compactOptions,
                    minSavingsMib: Number.isFinite(parsed) ? Math.min(1048576, Math.max(0, parsed)) : 0,
                  },
                });
              }}
            />
          </label>

          <div className="ops-disk-check-grid">
            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={value.compactOptions.repairDuplicateGte}
                disabled={disabled}
                onChange={(event) => onChange({
                  ...value,
                  compactOptions: { ...value.compactOptions, repairDuplicateGte: event.target.checked },
                })}
              />
              <span className="ops-dist-check-body">
                <strong>修复单活重复 GTE</strong>
                <span>仅在证明唯一有效引用时修复，双活或脏盘叠加硬拒绝。</span>
              </span>
            </label>

            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={value.compactOptions.repairExt4}
                disabled={disabled}
                onChange={(event) => onChange({
                  ...value,
                  compactOptions: { ...value.compactOptions, repairExt4: event.target.checked },
                })}
              />
              <span className="ops-dist-check-body">
                <strong>候选副本修复 ext4 脏盘</strong>
                <span>修复与瘦身均在候选副本完成，单次发布。</span>
              </span>
            </label>

            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={value.compactOptions.keepBackup}
                disabled={disabled}
                onChange={(event) => onChange({
                  ...value,
                  compactOptions: { ...value.compactOptions, keepBackup: event.target.checked },
                })}
              />
              <span className="ops-dist-check-body">
                <strong>保留本次发布原盘备份</strong>
                <span>建议开启；验活启动并关机后再受控清理。</span>
              </span>
            </label>

            <label className="ops-dist-check">
              <input
                type="checkbox"
                checked={value.compactOptions.compressSystem}
                disabled={disabled}
                onChange={(event) => onChange({
                  ...value,
                  compactOptions: { ...value.compactOptions, compressSystem: event.target.checked },
                })}
              />
              <span className="ops-dist-check-body">
                <strong>NTFS 压缩 system.vmdk</strong>
                <span>独立记录系统盘分配变化，不改写内容。</span>
              </span>
            </label>
          </div>

          {!value.compactOptions.keepBackup && (
            <div className="ops-inline-warning ops-modal-banner" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>已关闭保留原盘备份；发布校验通过后将自动删除本次新备份。</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function OpsApkOptionsPanel({
  value,
  disabled = false,
  onChange,
}: {
  value: ApkDistributionOptions;
  disabled?: boolean;
  onChange: (next: ApkDistributionOptions) => void;
}) {
  return (
    <div className="ops-dist-options" role="group" aria-label="APK 安装可选项">
      <div className="ops-dist-options-title">APK 安装选项（不含无障碍服务授权）</div>

      <label className="ops-dist-check">
        <input
          type="checkbox"
          checked={value.grantBasicPermissions}
          disabled={disabled}
          onChange={(event) => onChange({ ...value, grantBasicPermissions: event.target.checked })}
        />
        <span className="ops-dist-check-body">
          <strong>授予已声明的基础权限（grant_basic_permissions）</strong>
          <span>仅按 Manifest 实际声明过滤授权，悬浮窗通过 appops 读回核验。</span>
        </span>
      </label>

      <label className="ops-dist-check">
        <input
          type="checkbox"
          checked={value.checkOrEnableRoot}
          disabled={disabled}
          onChange={(event) => {
            const checked = event.target.checked;
            onChange({
              ...value,
              checkOrEnableRoot: checked,
              confirmEnableInstanceRoot: checked ? value.confirmEnableInstanceRoot : false,
              autoGrantRootDialog: checked ? value.autoGrantRootDialog : false,
            });
          }}
        />
        <span className="ops-dist-check-body">
          <strong>检查 / 申请 ROOT 权限（check_or_enable_root）</strong>
          <span>诚实回报四态状态，不伪造单应用 SU 授权成功。</span>
        </span>
      </label>

      {value.checkOrEnableRoot && (
        <div className="ops-root-honesty-box">
          <div className="ops-root-honesty-grid">
            {ROOT_FOUR_STATE_GUIDE.map((item) => (
              <div className="ops-root-honesty-item" key={item.title}>
                <strong>{item.title}</strong>
                <span>{item.detail}</span>
              </div>
            ))}
          </div>
          <label className="ops-dist-check ops-dist-check-nested">
            <input
              type="checkbox"
              checked={value.confirmEnableInstanceRoot}
              disabled={disabled}
              onChange={(event) => onChange({ ...value, confirmEnableInstanceRoot: event.target.checked })}
            />
            <span className="ops-dist-check-body">
              <strong>确认停机启用实例级 Root（confirm_enable_instance_root）</strong>
              <span>仅在实例停机态写入 leidian&lt;N&gt;.config 的 basicSettings.rootMode=true 后再拉起。</span>
            </span>
          </label>
          <label className="ops-dist-check ops-dist-check-nested">
            <input
              type="checkbox"
              checked={value.autoGrantRootDialog}
              disabled={disabled}
              onChange={(event) => onChange({ ...value, autoGrantRootDialog: event.target.checked })}
            />
            <span className="ops-dist-check-body">
              <strong>自动点击“超级用户请求”授权弹窗（推荐新机批量初始化）</strong>
              <span>
                安装后通过 ADB 控件树识别雷电 5 弹窗，自动勾选“永久记住选择”并点“允许”（支持 XX_Executor
                主动触发探测并复核，通用 APK 监听启动弹窗；未弹窗或超时不影响安装结果）。
              </span>
            </span>
          </label>
        </div>
      )}
    </div>
  );
}

export function OpsScriptOptionsPanel({
  value,
  disabled = false,
  onChange,
}: {
  value: ScriptDistributionOptions;
  disabled?: boolean;
  onChange: (next: ScriptDistributionOptions) => void;
}) {
  return (
    <div className="ops-dist-options" role="group" aria-label="XX_Executor 脚本推送选项">
      <div className="ops-dist-options-title">脚本推送选项（XX_Executor 原位替换）</div>

      <div className="ops-dist-note">
        <p>
          默认仅原位替换已选中或唯一同名脚本以完整保留业务配置，其他同名副本仅汇报不删除，且维护期不自动拉起运行脚本。
        </p>
        <p className="ops-dist-note-strong">{EXECUTOR_SCRIPT_DEPLOY_NOTICE}</p>
      </div>

      <label className="ops-dist-check">
        <input
          type="checkbox"
          checked={value.setAsSelected}
          disabled={disabled}
          onChange={(event) => onChange({ ...value, setAsSelected: event.target.checked })}
        />
        <span className="ops-dist-check-body">
          <strong>同时设为当前选中脚本（set_as_selected）</strong>
          <span>默认关闭；勾选后以原子方式更新 executor.xml 并保留其余配置键。</span>
        </span>
      </label>

      <label className="ops-dist-check">
        <input
          type="checkbox"
          checked={value.cleanupDuplicateCopies}
          disabled={disabled}
          onChange={(event) => onChange({ ...value, cleanupDuplicateCopies: event.target.checked })}
        />
        <span className="ops-dist-check-body">
          <strong>清理未选中的冗余同名副本（cleanup_duplicate_copies）</strong>
          <span>默认关闭；勾选后仅在目标复核通过才删除多余同名副本及已变空的 UUID 子目录。</span>
        </span>
      </label>
    </div>
  );
}

export function OpsPreviewSummary({
  preview,
  loading,
  error,
}: {
  preview: OpsPreviewResponse | null;
  loading: boolean;
  error: string;
}) {
  if (loading) {
    return (
      <div className="ops-skeleton-rows ops-modal-skeleton" aria-label="正在执行任务预检">
        <div className="ops-skeleton-line" />
        <div className="ops-skeleton-line" />
      </div>
    );
  }
  if (error) {
    return (
      <div className="ops-inline-error ops-modal-error" role="alert">
        <AlertTriangle size={15} aria-hidden="true" />
        <span>{error}</span>
      </div>
    );
  }
  if (!preview) return null;

  const modeMeta = preview.mode ? resolveOpsModeMeta(preview.mode) : null;
  const apkMeta = preview.artifact ? getApkMetadata(preview.artifact) : null;

  return (
    <div className="ops-preview-summary">
      {(modeMeta || preview.artifact || preview.split_cores.length > 0 || (preview.prefetch_cores && preview.prefetch_cores.length > 0)) && (
        <div className="ops-preview-kv">
          {modeMeta && (
            <div className="ops-preview-kv-row">
              <span>调度模式</span>
              <span className={`ops-mode-chip ${modeMeta.className}`}>{modeMeta.label}</span>
            </div>
          )}
          {preview.artifact && (
            <div className="ops-preview-kv-row">
              <span>目标物料</span>
              <span className="mono">
                {preview.artifact.display_name}
                {apkMeta ? ` (${apkMeta.package_name} ${apkMeta.version_name})` : ` (${getScriptExt(preview.artifact)})`}
                {" · "}
                {formatShortSha256(preview.artifact.sha256, 8)}
              </span>
            </div>
          )}
          <div className="ops-preview-kv-row">
            <span>分发 Core</span>
            <span className="mono">{preview.split_cores.length > 0 ? preview.split_cores.join("、") : "—"}</span>
          </div>
          {preview.prefetch_cores && preview.prefetch_cores.length > 0 && (
            <div className="ops-preview-kv-row">
              <span>预拉缓存 Core</span>
              <span className="mono">
                {preview.prefetch_cores.join("、")}（先预拉不占 VM 槽）
              </span>
            </div>
          )}
        </div>
      )}

      {preview.affected_running_nodes.length > 0 && (
        <div className="ops-preview-block is-warn">
          <div className="ops-preview-title">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>受影响的在跑节点（{preview.affected_running_nodes.length} 台）</span>
          </div>
          <span className="mono">
            {preview.affected_running_nodes.map((node) => node.node_key).join("、")}
          </span>
        </div>
      )}

      {preview.disks && preview.disks.length > 0 && (
        <div className="ops-preview-block is-ok">
          <div className="ops-preview-title">
            <span>精确目标磁盘（{preview.disks.length} 张）</span>
          </div>
          <ul className="mono tabular-nums">
            {preview.disks.map((disk) => (
              <li key={`${disk.node_id}:${disk.vm_uuid}:${disk.disk_type}`}>
                #{disk.node_id} · {disk.disk_type} · {formatDiskBytes(disk.size_bytes)} · {disk.vm_uuid.slice(0, 8)}…
              </li>
            ))}
          </ul>
        </div>
      )}

      {preview.backups && preview.backups.length > 0 && (
        <div className="ops-preview-block is-warn">
          <div className="ops-preview-title">
            <span>待清理受管备份（{preview.backups.length} 项）</span>
          </div>
          <ul className="mono tabular-nums">
            {preview.backups.map((backup) => (
              <li key={backup.id}>
                #{backup.node_id} · {backup.disk_type} · {resolveDiskBackupKindLabel(backup.backup_kind)} · 分配 {formatDiskBytes(backup.allocated_bytes)}
              </li>
            ))}
          </ul>
        </div>
      )}

      {preview.warnings.length > 0 && (
        <div className="ops-preview-block is-warn">
          <div className="ops-preview-title">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>操作提示（{preview.warnings.length} 项）</span>
          </div>
          <ul>
            {preview.warnings.map((warning, idx) => (
              <li key={`${warning}:${idx}`}>
                <span>{resolveOpsWarningLabel(warning)}</span>
                <span className="ops-preview-code mono"> ({warning})</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {preview.conflicts.length > 0 && (
        <div className="ops-preview-block is-error" role="alert">
          <div className="ops-preview-title">
            <ShieldAlert size={14} aria-hidden="true" />
            <span>预检阻塞冲突（{preview.conflicts.length} 项）</span>
          </div>
          <ul>
            {preview.conflicts.map((conflict, idx) => {
              const detailText = formatConflictDetail(conflict);
              return (
                <li key={`${conflict.core_id}:${conflict.code}:${conflict.target_key ?? ""}:${idx}`}>
                  <span className="mono">{conflict.target_key || conflict.core_id}</span>
                  {" — "}
                  <strong>{resolveOpsErrorCodeLabel(conflict.code)}</strong>
                  <span className="ops-preview-code mono"> ({conflict.code})</span>
                  {detailText ? `：${detailText}` : ""}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {preview.ok && preview.conflicts.length === 0 && preview.affected_running_nodes.length === 0 && preview.warnings.length === 0 && (!preview.disks || preview.disks.length === 0) && (!preview.backups || preview.backups.length === 0) && (
        <div className="ops-preview-block is-ok">
          <span>预检通过，无阻塞冲突或警告。</span>
        </div>
      )}
    </div>
  );
}

export function OpsPreviewConfirmModal({
  title,
  description,
  confirmText,
  payload,
  onClose,
  onSubmitted,
}: {
  title: string;
  description: string;
  confirmText: string;
  payload: OpsRequest;
  onClose: () => void;
  onSubmitted: (jobIds: string[], batchGroupId: string) => void;
}) {
  const [previewLoading, setPreviewLoading] = useState(true);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    const controller = new AbortController();
    setPreviewLoading(true);
    setPreviewError("");
    setPreviewData(null);

    void previewOpsJobs(payload, controller.signal)
      .then((result) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setPreviewData(result);
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setPreviewError(formatOpsQueueError(err, "preview"));
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted) {
          setPreviewLoading(false);
        }
      });

    return () => {
      mountedRef.current = false;
      controller.abort();
    };
  }, [payload]);

  async function handleConfirm() {
    if (submitBusy || previewLoading || !previewData?.ok) return;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(payload);
      if (!mountedRef.current) return;
      onSubmitted(created.jobs.map((job) => job.id), created.batch_group_id);
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  return (
    <ModalShell
      className="ops-creator-modal"
      backdropClassName="confirm-modal-backdrop"
      onClose={() => { if (!submitBusy) onClose(); }}
    >
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
          <p className="mono">{description}</p>
        </div>
        <button
          className="icon-button"
          type="button"
          title="关闭"
          aria-label="关闭"
          disabled={submitBusy}
          onClick={onClose}
        >
          <X size={18} />
        </button>
      </div>

      <OpsPreviewSummary preview={previewData} loading={previewLoading} error={previewError} />

      {submitError && (
        <div className="ops-inline-error ops-modal-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{submitError}</span>
        </div>
      )}

      <div className="button-row confirm-actions">
        <button
          className="secondary-button"
          type="button"
          data-modal-focus
          disabled={submitBusy}
          onClick={onClose}
        >
          取消
        </button>
        <button
          className="primary-button"
          type="button"
          disabled={submitBusy || previewLoading || !previewData?.ok}
          onClick={() => void handleConfirm()}
        >
          {submitBusy ? "提交中..." : confirmText}
        </button>
      </div>
    </ModalShell>
  );
}

export function OpsJobCreatorModal({
  initialMode,
  lockedTarget,
  nodeName,
  initialArtifactId,
  initialArtifacts,
  initialApkTools,
  allowModeSwitch = true,
  onClose,
  onSubmitted,
  onOpenQueue,
}: {
  initialMode: OpsCreatorMode;
  lockedTarget: OpsTarget;
  nodeName?: string;
  initialArtifactId?: string;
  initialArtifacts?: OpsArtifact[];
  initialApkTools?: ApkToolsStatus;
  allowModeSwitch?: boolean;
  onClose: () => void;
  onSubmitted?: (jobIds: string[], batchGroupId: string) => void;
  onOpenQueue?: () => void;
}) {
  const [mode, setMode] = useState<OpsCreatorMode>(initialMode);
  const [artifacts, setArtifacts] = useState<OpsArtifact[]>(initialArtifacts ?? []);
  const [apkTools, setApkTools] = useState<ApkToolsStatus>(initialApkTools ?? { available: true, missing: [] });
  const [artifactsLoading, setArtifactsLoading] = useState(!initialArtifacts);
  const [artifactsError, setArtifactsError] = useState("");

  const [selectedArtifactId, setSelectedArtifactId] = useState<string>(initialArtifactId ?? "");
  const [concurrency, setConcurrency] = useState(1);
  const [apkOptions, setApkOptions] = useState<ApkDistributionOptions>(DEFAULT_APK_DISTRIBUTION_OPTIONS);
  const [scriptOptions, setScriptOptions] = useState<ScriptDistributionOptions>(DEFAULT_SCRIPT_DISTRIBUTION_OPTIONS);

  const [trimAction, setTrimAction] = useState<GuestTrimAction>("audit");
  const [trimTier, setTrimTier] = useState<GuestTrimTier>(3);
  const [stopUnusedDaemons, setStopUnusedDaemons] = useState(false);

  const [diskOptions, setDiskOptions] = useState<DiskOptionsValue>(DEFAULT_DISK_OPTIONS_VALUE);
  const [diskProtocolVersion, setDiskProtocolVersion] = useState<number | null>(null);
  const [diskMetaLoading, setDiskMetaLoading] = useState(false);
  const [diskMetaError, setDiskMetaError] = useState("");

  const [step, setStep] = useState<"configure" | "preview" | "done">("configure");
  const [pendingPayload, setPendingPayload] = useState<OpsRequest | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [createdResult, setCreatedResult] = useState<{ batchGroupId: string; jobIds: string[] } | null>(null);

  const mountedRef = useRef(true);
  const previewAbortRef = useRef<AbortController | null>(null);
  const artifactsAbortRef = useRef<AbortController | null>(null);
  const artifactsRequestIdRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      previewAbortRef.current?.abort();
      artifactsAbortRef.current?.abort();
    };
  }, []);

  const loadArtifacts = useCallback(async () => {
    artifactsAbortRef.current?.abort();
    const controller = new AbortController();
    artifactsAbortRef.current = controller;
    const requestId = ++artifactsRequestIdRef.current;
    setArtifactsLoading(true);
    setArtifactsError("");
    try {
      const response = await fetchOpsArtifacts(controller.signal);
      if (!mountedRef.current || controller.signal.aborted || requestId !== artifactsRequestIdRef.current) return;
      setArtifacts(response.items);
      setApkTools(response.apk_tools);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted || requestId !== artifactsRequestIdRef.current) return;
      if (isAbortError(err)) return;
      setArtifactsError(formatArtifactError(err, "list"));
    } finally {
      if (mountedRef.current && requestId === artifactsRequestIdRef.current) {
        setArtifactsLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (initialArtifacts) {
      setArtifacts(initialArtifacts);
      if (initialApkTools) setApkTools(initialApkTools);
      setArtifactsLoading(false);
      return;
    }
    void loadArtifacts();
  }, [initialApkTools, initialArtifacts, loadArtifacts]);

  useEffect(() => {
    if (mode !== "disk_compact") return;
    const controller = new AbortController();
    setDiskMetaLoading(true);
    setDiskMetaError("");
    void fetchCoreDisks(lockedTarget.core_id, controller.signal)
      .then((res) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setDiskProtocolVersion(res.toolkit_disk_tx_protocol_version);
        if (!isDiskTxProtocolSupported(res.toolkit_disk_tx_protocol_version)) {
          setDiskOptions((current) => ({ ...current, action: "disk_audit" }));
        }
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setDiskMetaError(err instanceof Error && err.message ? err.message : "读取工具包磁盘协议版本失败");
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted) {
          setDiskMetaLoading(false);
        }
      });
    return () => controller.abort();
  }, [lockedTarget.core_id, mode]);

  const modeArtifacts = useMemo(
    () => filterArtifactsByCreatorMode(artifacts, mode),
    [artifacts, mode],
  );

  useEffect(() => {
    if (mode === "guest_trim" || mode === "disk_compact") return;
    if (selectedArtifactId && modeArtifacts.some((item) => item.id === selectedArtifactId)) return;
    setSelectedArtifactId(modeArtifacts[0]?.id ?? "");
  }, [mode, modeArtifacts, selectedArtifactId]);

  const selectedArtifact = useMemo(
    () => modeArtifacts.find((item) => item.id === selectedArtifactId) ?? null,
    [modeArtifacts, selectedArtifactId],
  );

  const targetKey = `${lockedTarget.core_id}:${lockedTarget.node_id}`;
  const apkDisabled = mode === "apk" && !apkTools.available;
  const diskProtocolSupported = isDiskTxProtocolSupported(diskProtocolVersion);
  const canPreview = mode === "guest_trim"
    ? true
    : mode === "disk_compact"
      ? !diskMetaLoading
        && (diskOptions.action === "disk_audit" || diskProtocolSupported)
        && (diskOptions.shutdownMode !== "graceful_now" || diskOptions.gracefulConfirmed)
      : Boolean(selectedArtifact) && !apkDisabled && !artifactsLoading;

  function buildPayload(): OpsRequest | null {
    if (mode === "disk_compact") {
      return buildDiskMaintenancePayload({
        action: diskOptions.action,
        coreId: lockedTarget.core_id,
        nodeIds: [lockedTarget.node_id],
        shutdownMode: diskOptions.shutdownMode,
        drainTimeoutMinutes: diskOptions.drainTimeoutMinutes,
        options: diskOptions.compactOptions,
      });
    }
    if (mode === "guest_trim") {
      return buildGuestTrimPayload({
        targets: [lockedTarget],
        action: trimAction,
        tier: trimAction === "restore" ? undefined : trimTier,
        stopUnusedDaemons: trimAction === "apply" || trimAction === "reenforce" ? stopUnusedDaemons : undefined,
        maintenanceConcurrency: concurrency,
      });
    }
    if (!selectedArtifact) return null;
    if (mode === "apk") {
      return buildApkInstallPayload({
        artifact: selectedArtifact,
        targets: [lockedTarget],
        grantBasicPermissions: apkOptions.grantBasicPermissions,
        checkOrEnableRoot: apkOptions.checkOrEnableRoot,
        confirmEnableInstanceRoot: apkOptions.confirmEnableInstanceRoot,
        autoGrantRootDialog: apkOptions.autoGrantRootDialog,
        concurrency,
      });
    }
    return buildExecutorScriptPushPayload({
      artifact: selectedArtifact,
      targets: [lockedTarget],
      setAsSelected: scriptOptions.setAsSelected,
      cleanupDuplicateCopies: scriptOptions.cleanupDuplicateCopies,
      concurrency,
    });
  }

  async function handleStartPreview() {
    const payload = buildPayload();
    if (!payload) return;
    previewAbortRef.current?.abort();
    const controller = new AbortController();
    previewAbortRef.current = controller;
    setPendingPayload(payload);
    setStep("preview");
    setPreviewLoading(true);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    try {
      const result = await previewOpsJobs(payload, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewData(result);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setPreviewError(formatOpsQueueError(err, "preview"));
    } finally {
      if (mountedRef.current && previewAbortRef.current === controller) {
        setPreviewLoading(false);
      }
    }
  }

  async function handleConfirmSubmit() {
    if (!pendingPayload || submitBusy || previewLoading || !previewData?.ok) return;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(pendingPayload);
      if (!mountedRef.current) return;
      const jobIds = created.jobs.map((job) => job.id);
      setCreatedResult({ batchGroupId: created.batch_group_id, jobIds });
      setStep("done");
      onSubmitted?.(jobIds, created.batch_group_id);
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  function handleClose() {
    if (submitBusy) return;
    previewAbortRef.current?.abort();
    onClose();
  }

  const modeTitle = mode === "apk"
    ? "单节点安装 / 更新 APK"
    : mode === "script"
      ? "单节点推送 XX_Executor 脚本"
      : mode === "disk_compact"
        ? diskOptions.action === "disk_compact"
          ? "单节点硬盘瘦身"
          : "单节点磁盘离线审计"
        : `单节点客机裁剪 · ${resolveGuestTrimActionLabel(trimAction)}`;

  return (
    <ModalShell
      className="ops-creator-modal"
      backdropClassName="ops-creator-backdrop"
      onClose={handleClose}
    >
      <div className="modal-header">
        <div>
          <h2 data-modal-focus tabIndex={-1}>{step === "done" ? "维护任务已提交" : step === "preview" ? "预检确认" : modeTitle}</h2>
          <p className="ops-creator-target mono">
            <Lock size={12} aria-hidden="true" />
            <span>锁定目标：{targetKey}</span>
            {nodeName ? <span>（{nodeName}）</span> : null}
          </p>
        </div>
        <button
          className="icon-button"
          type="button"
          title="关闭"
          aria-label="关闭"
          disabled={submitBusy}
          onClick={handleClose}
        >
          <X size={18} />
        </button>
      </div>

      {step === "configure" && (
        <div className="ops-creator-body">
          {allowModeSwitch && (
            <div className="ops-creator-tabs" role="tablist" aria-label="快捷维护类型">
              <button
                type="button"
                role="tab"
                aria-selected={mode === "apk"}
                className={mode === "apk" ? "active" : ""}
                onClick={() => setMode("apk")}
              >
                装 APK
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "script"}
                className={mode === "script" ? "active" : ""}
                onClick={() => setMode("script")}
              >
                推脚本
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "guest_trim"}
                className={mode === "guest_trim" ? "active" : ""}
                onClick={() => setMode("guest_trim")}
              >
                客机裁剪
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "disk_compact"}
                className={mode === "disk_compact" ? "active" : ""}
                onClick={() => setMode("disk_compact")}
              >
                硬盘瘦身
              </button>
            </div>
          )}

          {mode === "disk_compact" ? (
            <>
              {diskMetaError && (
                <div className="ops-inline-warning ops-modal-banner" role="alert">
                  <AlertTriangle size={15} aria-hidden="true" />
                  <span>{diskMetaError}（已仅保留只读离线审计）</span>
                </div>
              )}
              {diskMetaLoading ? (
                <div className="ops-skeleton-rows" aria-label="正在检测磁盘协议版本">
                  <div className="ops-skeleton-line" />
                  <div className="ops-skeleton-line" />
                </div>
              ) : (
                <OpsDiskOptionsPanel
                  value={diskOptions}
                  protocolSupported={diskProtocolSupported}
                  protocolVersion={diskProtocolVersion}
                  onChange={setDiskOptions}
                />
              )}
            </>
          ) : mode !== "guest_trim" ? (
            <>
              {apkDisabled && (
                <div className="ops-inline-warning ops-modal-banner" role="alert">
                  <AlertTriangle size={15} aria-hidden="true" />
                  <span>
                    后端缺少 Android SDK 工具
                    {apkTools.missing.length > 0 ? `（${apkTools.missing.join("、")}）` : ""}
                    ，当前已禁用 APK 安装；脚本推送与客机裁剪照常可用。
                  </span>
                </div>
              )}

              {artifactsError && (
                <div className="ops-inline-error ops-modal-error" role="alert">
                  <AlertTriangle size={15} aria-hidden="true" />
                  <span>{artifactsError}</span>
                  <button
                    className="secondary-button ops-inline-retry"
                    type="button"
                    onClick={() => void loadArtifacts()}
                  >
                    重试
                  </button>
                </div>
              )}

              <label className="field-line compact-field">
                <span>{mode === "apk" ? "选择 APK 物料" : "选择脚本物料（.xsp / .lua）"}</span>
                {artifactsLoading ? (
                  <div className="ops-skeleton-line" />
                ) : modeArtifacts.length === 0 ? (
                  <div className="ops-creator-empty">
                    <Package size={15} aria-hidden="true" />
                    <span>
                      {mode === "apk"
                        ? "物料库暂无 APK 版本，请先在「运维 → 物料与分发」上传。"
                        : "物料库暂无 .xsp / .lua 脚本，请先在「运维 → 物料与分发」上传。"}
                    </span>
                  </div>
                ) : (
                  <select
                    className="ops-select"
                    value={selectedArtifactId}
                    disabled={apkDisabled}
                    onChange={(event) => setSelectedArtifactId(event.target.value)}
                  >
                    {modeArtifacts.map((item) => {
                      const apkMeta = getApkMetadata(item);
                      const detail = apkMeta
                        ? `${apkMeta.package_name} · ${apkMeta.version_name} (${apkMeta.version_code})`
                        : getScriptExt(item);
                      return (
                        <option key={item.id} value={item.id}>
                          {item.display_name} — {detail} · {formatArtifactSize(item.size_bytes)}
                        </option>
                      );
                    })}
                  </select>
                )}
              </label>

              {selectedArtifact && (
                <div className="ops-creator-artifact-meta mono">
                  <span>{selectedArtifact.filename}</span>
                  <span>SHA-256 {formatShortSha256(selectedArtifact.sha256, 12)}</span>
                  <span>{formatArtifactSize(selectedArtifact.size_bytes)}</span>
                  {isApkArtifact(selectedArtifact) && (() => {
                    const meta = getApkMetadata(selectedArtifact);
                    if (!meta) return null;
                    return (
                      <>
                        <span>ABI {meta.supported_abis.join("/") || "noarch"}</span>
                        <span>minSdk {meta.min_sdk}</span>
                        <span>API {meta.verified_for_api} 验签</span>
                      </>
                    );
                  })()}
                </div>
              )}

              {mode === "apk" ? (
                <OpsApkOptionsPanel
                  value={apkOptions}
                  disabled={apkDisabled}
                  onChange={setApkOptions}
                />
              ) : (
                <OpsScriptOptionsPanel
                  value={scriptOptions}
                  onChange={setScriptOptions}
                />
              )}
            </>
          ) : (
            <div className="ops-creator-trim-grid">
              <label className="field-line compact-field">
                <span>裁剪动作</span>
                <select
                  className="ops-select"
                  value={trimAction}
                  onChange={(event) => setTrimAction(event.target.value as GuestTrimAction)}
                >
                  <option value="audit">只读审计（Audit）</option>
                  <option value="apply">应用裁剪（Apply）</option>
                  <option value="restore">按账本还原（Restore）</option>
                  <option value="reenforce">重新加固（Reenforce）</option>
                </select>
              </label>

              {trimAction !== "restore" && (
                <label className="field-line compact-field">
                  <span>裁剪层级</span>
                  <select
                    className="ops-select"
                    value={trimTier}
                    onChange={(event) => setTrimTier(Number(event.target.value) as GuestTrimTier)}
                  >
                    <option value={1}>Tier 1</option>
                    <option value={2}>Tier 2</option>
                    <option value={3}>Tier 3</option>
                  </select>
                </label>
              )}

              {(trimAction === "apply" || trimAction === "reenforce") && (
                <label className="ops-dist-check ops-creator-trim-span">
                  <input
                    type="checkbox"
                    checked={stopUnusedDaemons}
                    onChange={(event) => setStopUnusedDaemons(event.target.checked)}
                  />
                  <span className="ops-dist-check-body">
                    <strong>停用闲置守护进程（stop_unused_daemons）</strong>
                    <span>仅在应用裁剪或重新加固时生效。</span>
                  </span>
                </label>
              )}
            </div>
          )}

          {mode !== "disk_compact" && (
            <label className="field-line compact-field ops-creator-concurrency">
              <span>维护并发上限（1–12）</span>
              <input
                className="ops-input tabular-nums"
                type="number"
                min={1}
                max={12}
                value={concurrency}
                onChange={(event) => {
                  const parsed = Math.floor(Number(event.target.value));
                  if (Number.isFinite(parsed)) {
                    setConcurrency(Math.min(12, Math.max(1, parsed)));
                  }
                }}
              />
            </label>
          )}

          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>
              取消
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={!canPreview}
              onClick={() => void handleStartPreview()}
            >
              {mode === "disk_compact" ? "预检目标磁盘" : mode === "guest_trim" ? "预检裁剪方案" : "预检分发方案"}
            </button>
          </div>
        </div>
      )}

      {step === "preview" && (
        <div className="ops-creator-body">
          <OpsPreviewSummary preview={previewData} loading={previewLoading} error={previewError} />

          {submitError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{submitError}</span>
            </div>
          )}

          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              disabled={submitBusy}
              onClick={() => {
                previewAbortRef.current?.abort();
                setPreviewLoading(false);
                setStep("configure");
              }}
            >
              返回修改
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={submitBusy || previewLoading || !previewData?.ok}
              onClick={() => void handleConfirmSubmit()}
            >
              {submitBusy ? "提交中..." : "确认提交任务"}
            </button>
          </div>
        </div>
      )}

      {step === "done" && createdResult && (
        <div className="ops-creator-body">
          <div className="ops-preview-block is-ok">
            <div className="ops-preview-title">
              <CheckCircle2 size={15} aria-hidden="true" />
              <span>任务已入队</span>
            </div>
            <div className="ops-creator-done-meta mono">
              <span>批次 {formatShortJobId(createdResult.batchGroupId)}</span>
              <span>任务 {createdResult.jobIds.map(formatShortJobId).join("、")}</span>
            </div>
          </div>

          <div className="button-row confirm-actions">
            <button className="secondary-button" type="button" onClick={handleClose}>
              关闭
            </button>
            {onOpenQueue && (
              <button
                className="primary-button"
                type="button"
                onClick={() => {
                  handleClose();
                  onOpenQueue();
                }}
              >
                前往任务队列
              </button>
            )}
          </div>
        </div>
      )}
    </ModalShell>
  );
}
