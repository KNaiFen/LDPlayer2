import React, { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, X } from "lucide-react";
import { ConfirmModal, ModalShell } from "../shared/ui";
import {
  buildVmConfigPatch,
  canEditConfigGuardItem,
  CONFIG_GUARD_DIFF_CHANGE_META,
  formatConfigGuardDiffValue,
  getConfigGuardEditBlockReason,
  resolveConfigGuardStatusMeta,
  summarizeSelectedVmConfigValues,
  VM_CONFIG_CPU_PRESETS,
  VM_CONFIG_DPI_PRESETS,
  VM_CONFIG_MEMORY_PRESETS,
  VM_CONFIG_RESOLUTION_PRESETS,
  type VmConfigAdbChoice,
  type VmConfigEditDraft,
  type VmConfigTriBool,
} from "./logic";
import type {
  VmConfigGuardDiffItem,
  VmConfigGuardItem,
  VmConfigGuardPatch,
  VmConfigGuardStatus,
} from "./types";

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

export type ConfigGuardEditModalItem = Pick<
  VmConfigGuardItem,
  "node_id" | "running" | "enrolled" | "status" | "ldp_name" | "current_summary" | "current_config" | "summary"
>;

const TRI_BOOL_OPTIONS: ReadonlyArray<{ value: VmConfigTriBool; label: string }> = [
  { value: "keep", label: "保持不变" },
  { value: "on", label: "开启" },
  { value: "off", label: "关闭" },
];

const ADB_DEBUG_OPTIONS: ReadonlyArray<{ value: VmConfigAdbChoice; label: string }> = [
  { value: "keep", label: "保持不变" },
  { value: "1", label: "本地 (1)" },
  { value: "2", label: "远程 (2)" },
];

export function ConfigGuardEditModal({
  coreId,
  items,
  busy,
  renameSupported = true,
  onCancel,
  onSubmit,
}: {
  coreId: string;
  items: ConfigGuardEditModalItem[];
  busy: boolean;
  renameSupported?: boolean;
  onCancel: () => void;
  onSubmit: (nodeIds: number[], patch: VmConfigGuardPatch) => void;
}) {
  const editableItems = useMemo(() => items.filter(canEditConfigGuardItem), [items]);
  const excludedItems = useMemo(() => items.filter((item) => !canEditConfigGuardItem(item)), [items]);
  const hints = useMemo(() => summarizeSelectedVmConfigValues(editableItems), [editableItems]);
  const [draft, setDraft] = useState<VmConfigEditDraft>(() => hints.initialDraft);
  const selectionSig = useMemo(
    () => `${coreId}:${editableItems.map((item) => item.node_id).join(",")}`,
    [coreId, editableItems],
  );
  const lastSigRef = useRef(selectionSig);

  useEffect(() => {
    if (lastSigRef.current !== selectionSig) {
      lastSigRef.current = selectionSig;
      setDraft(hints.initialDraft);
    }
  }, [selectionSig, hints.initialDraft]);

  const canRenameSingle = editableItems.length === 1 && renameSupported;
  const effectiveDraft = useMemo(
    () => (canRenameSingle ? draft : { ...draft, playerNameEnabled: false }),
    [canRenameSingle, draft],
  );
  const { patch, errors, summaryLines } = useMemo(() => buildVmConfigPatch(effectiveDraft), [effectiveDraft]);
  const nodeIds = useMemo(() => editableItems.map((item) => item.node_id), [editableItems]);
  const enrolledCount = useMemo(() => editableItems.filter((item) => item.enrolled).length, [editableItems]);
  const previewIds = nodeIds.slice(0, 14).map((id) => `#${id}`).join("、");
  const idSummary = nodeIds.length > 0
    ? (nodeIds.length > 14 ? `${previewIds} 等 ${nodeIds.length} 台` : previewIds)
    : "无可修改虚拟机";

  const canSubmit = !busy && nodeIds.length > 0 && summaryLines.length > 0 && errors.length === 0;

  return (
    <ModalShell
      className="ops-cg-edit-modal"
      backdropClassName="ops-creator-backdrop"
      onClose={() => {
        if (!busy) onCancel();
      }}
    >
      <div className="modal-header">
        <div>
          <h2>修改虚拟机配置</h2>
          <p className="mono tabular-nums">{coreId} · 可修改 {nodeIds.length} 台（{idSummary}）</p>
        </div>
        <button
          className="ghost-button icon-button"
          type="button"
          title="关闭"
          aria-label="关闭修改虚拟机配置弹窗"
          disabled={busy}
          onClick={onCancel}
        >
          <X size={16} aria-hidden="true" />
        </button>
      </div>

      {excludedItems.length > 0 && (
        <div className="ops-cg-edit-excluded" role="status">
          <AlertTriangle size={14} aria-hidden="true" />
          <div className="ops-cg-edit-excluded-text tabular-nums">
            <span>已自动排除 {excludedItems.length} 台不可直接修改的实例：</span>
            <span className="mono">
              {excludedItems.slice(0, 8).map((item) => `#${item.node_id}（${getConfigGuardEditBlockReason(item)}）`).join("、")}
              {excludedItems.length > 8 ? " 等" : ""}
            </span>
          </div>
        </div>
      )}

      <div className="ops-cg-edit-body tabular-nums">
        <div className="ops-cg-edit-group">
          {canRenameSingle && (
            <div className="ops-cg-edit-field">
              <div className="ops-cg-edit-field-head">
                <label className="ops-cg-edit-check">
                  <input
                    type="checkbox"
                    checked={Boolean(draft.playerNameEnabled)}
                    disabled={busy}
                    onChange={(event) => setDraft((prev) => ({ ...prev, playerNameEnabled: event.target.checked }))}
                  />
                  <span>虚拟机名称</span>
                </label>
                <span className="ops-cg-edit-current">当前：{hints.playerNameText}</span>
              </div>
              <div className="ops-cg-edit-controls">
                <input
                  className="ops-cg-text-input"
                  type="text"
                  maxLength={60}
                  aria-label="新虚拟机名称"
                  placeholder="输入新的雷电虚拟机名称"
                  disabled={busy}
                  value={draft.playerName ?? ""}
                  onChange={(event) => setDraft((prev) => ({
                    ...prev,
                    playerNameEnabled: true,
                    playerName: event.target.value,
                  }))}
                />
              </div>
            </div>
          )}

          <div className="ops-cg-edit-field">
            <div className="ops-cg-edit-field-head">
              <label className="ops-cg-edit-check">
                <input
                  type="checkbox"
                  checked={draft.cpuEnabled}
                  disabled={busy}
                  onChange={(event) => setDraft((prev) => ({ ...prev, cpuEnabled: event.target.checked }))}
                />
                <span>核心数</span>
              </label>
              <span className="ops-cg-edit-current">当前：{hints.cpuText}</span>
            </div>
            <div className="ops-cg-edit-controls">
              <div className="ops-cg-preset-row" role="group" aria-label="核心数预设">
                {VM_CONFIG_CPU_PRESETS.map((cores) => {
                  const active = draft.cpuEnabled && draft.cpuCount.trim() === String(cores);
                  return (
                    <button
                      key={cores}
                      type="button"
                      disabled={busy}
                      className={`ops-cg-preset-btn ${active ? "is-active" : ""}`.trim()}
                      onClick={() => setDraft((prev) => ({ ...prev, cpuEnabled: true, cpuCount: String(cores) }))}
                    >
                      {cores}C
                    </button>
                  );
                })}
              </div>
              <label className="ops-cg-num-input">
                <input
                  type="number"
                  min={1}
                  max={16}
                  step={1}
                  aria-label="自定义核心数"
                  disabled={busy}
                  value={draft.cpuCount}
                  onChange={(event) => setDraft((prev) => ({
                    ...prev,
                    cpuEnabled: true,
                    cpuCount: event.target.value,
                  }))}
                />
                <span>核</span>
              </label>
            </div>
          </div>

          <div className="ops-cg-edit-field">
            <div className="ops-cg-edit-field-head">
              <label className="ops-cg-edit-check">
                <input
                  type="checkbox"
                  checked={draft.memoryEnabled}
                  disabled={busy}
                  onChange={(event) => setDraft((prev) => ({ ...prev, memoryEnabled: event.target.checked }))}
                />
                <span>内存上限</span>
              </label>
              <span className="ops-cg-edit-current">当前：{hints.memoryText}</span>
            </div>
            <div className="ops-cg-edit-controls">
              <div className="ops-cg-preset-row" role="group" aria-label="内存上限预设">
                {VM_CONFIG_MEMORY_PRESETS.map((mb) => {
                  const active = draft.memoryEnabled && draft.memorySize.trim() === String(mb);
                  return (
                    <button
                      key={mb}
                      type="button"
                      disabled={busy}
                      className={`ops-cg-preset-btn ${active ? "is-active" : ""}`.trim()}
                      onClick={() => setDraft((prev) => ({ ...prev, memoryEnabled: true, memorySize: String(mb) }))}
                    >
                      {mb}M
                    </button>
                  );
                })}
              </div>
              <label className="ops-cg-num-input">
                <input
                  type="number"
                  min={512}
                  max={16384}
                  step={128}
                  aria-label="自定义内存上限（MB）"
                  disabled={busy}
                  value={draft.memorySize}
                  onChange={(event) => setDraft((prev) => ({
                    ...prev,
                    memoryEnabled: true,
                    memorySize: event.target.value,
                  }))}
                />
                <span>MB</span>
              </label>
            </div>
          </div>

          <div className="ops-cg-edit-field">
            <div className="ops-cg-edit-field-head">
              <label className="ops-cg-edit-check">
                <input
                  type="checkbox"
                  checked={draft.resolutionEnabled}
                  disabled={busy}
                  onChange={(event) => setDraft((prev) => ({ ...prev, resolutionEnabled: event.target.checked }))}
                />
                <span>分辨率</span>
              </label>
              <span className="ops-cg-edit-current">当前：{hints.resolutionText}</span>
            </div>
            <div className="ops-cg-edit-controls">
              <div className="ops-cg-preset-row" role="group" aria-label="分辨率预设">
                {VM_CONFIG_RESOLUTION_PRESETS.map((preset) => {
                  const active = draft.resolutionEnabled
                    && draft.resolutionWidth.trim() === String(preset.width)
                    && draft.resolutionHeight.trim() === String(preset.height);
                  return (
                    <button
                      key={preset.label}
                      type="button"
                      disabled={busy}
                      className={`ops-cg-preset-btn ${active ? "is-active" : ""}`.trim()}
                      onClick={() => setDraft((prev) => ({
                        ...prev,
                        resolutionEnabled: true,
                        resolutionWidth: String(preset.width),
                        resolutionHeight: String(preset.height),
                        dpiEnabled: true,
                        resolutionDpi: String(preset.dpi),
                      }))}
                    >
                      {preset.label} @{preset.dpi}
                    </button>
                  );
                })}
              </div>
              <div className="ops-cg-res-inputs">
                <label className="ops-cg-num-input">
                  <input
                    type="number"
                    min={320}
                    max={3840}
                    step={1}
                    aria-label="分辨率宽度"
                    disabled={busy}
                    value={draft.resolutionWidth}
                    onChange={(event) => setDraft((prev) => ({
                      ...prev,
                      resolutionEnabled: true,
                      resolutionWidth: event.target.value,
                    }))}
                  />
                  <span>宽</span>
                </label>
                <span className="ops-cg-res-sep" aria-hidden="true">×</span>
                <label className="ops-cg-num-input">
                  <input
                    type="number"
                    min={320}
                    max={3840}
                    step={1}
                    aria-label="分辨率高度"
                    disabled={busy}
                    value={draft.resolutionHeight}
                    onChange={(event) => setDraft((prev) => ({
                      ...prev,
                      resolutionEnabled: true,
                      resolutionHeight: event.target.value,
                    }))}
                  />
                  <span>高</span>
                </label>
              </div>
            </div>
          </div>

          <div className="ops-cg-edit-field">
            <div className="ops-cg-edit-field-head">
              <label className="ops-cg-edit-check">
                <input
                  type="checkbox"
                  checked={draft.dpiEnabled}
                  disabled={busy}
                  onChange={(event) => setDraft((prev) => ({ ...prev, dpiEnabled: event.target.checked }))}
                />
                <span>DPI</span>
              </label>
              <span className="ops-cg-edit-current">当前：{hints.dpiText}</span>
            </div>
            <div className="ops-cg-edit-controls">
              <div className="ops-cg-preset-row" role="group" aria-label="DPI 预设">
                {VM_CONFIG_DPI_PRESETS.map((dpi) => {
                  const active = draft.dpiEnabled && draft.resolutionDpi.trim() === String(dpi);
                  return (
                    <button
                      key={dpi}
                      type="button"
                      disabled={busy}
                      className={`ops-cg-preset-btn ${active ? "is-active" : ""}`.trim()}
                      onClick={() => setDraft((prev) => ({ ...prev, dpiEnabled: true, resolutionDpi: String(dpi) }))}
                    >
                      {dpi}
                    </button>
                  );
                })}
              </div>
              <label className="ops-cg-num-input">
                <input
                  type="number"
                  min={120}
                  max={640}
                  step={10}
                  aria-label="自定义 DPI"
                  disabled={busy}
                  value={draft.resolutionDpi}
                  onChange={(event) => setDraft((prev) => ({
                    ...prev,
                    dpiEnabled: true,
                    resolutionDpi: event.target.value,
                  }))}
                />
                <span>DPI</span>
              </label>
            </div>
          </div>
        </div>

        <div className="ops-cg-edit-switches">
          {([
            ["rootMode", "ROOT 权限", hints.rootText],
            ["forceLandscape", "强制横屏", hints.forceLandscapeText],
            ["autoRotate", "自动旋转", hints.autoRotateText],
            ["lockWindow", "锁定窗口", hints.lockWindowText],
          ] as const).map(([fieldKey, label, currentText]) => (
            <div className="ops-cg-edit-switch-row" key={fieldKey}>
              <div className="ops-cg-edit-switch-label">
                <span>{label}</span>
                <span className="ops-cg-edit-current">当前：{currentText}</span>
              </div>
              <div className="ops-cg-seg-group" role="radiogroup" aria-label={label}>
                {TRI_BOOL_OPTIONS.map((opt) => {
                  const selected = draft[fieldKey] === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      disabled={busy}
                      className={`ops-cg-seg-btn ${selected ? "is-active" : ""}`.trim()}
                      onClick={() => setDraft((prev) => ({ ...prev, [fieldKey]: opt.value }))}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
            </div>
          ))}

          <div className="ops-cg-edit-switch-row">
            <div className="ops-cg-edit-switch-label">
              <span>ADB 调试</span>
              <span className="ops-cg-edit-current">当前：{hints.adbDebugText}</span>
            </div>
            <div className="ops-cg-seg-group" role="radiogroup" aria-label="ADB 调试模式">
              {ADB_DEBUG_OPTIONS.map((opt) => {
                const selected = draft.adbDebug === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    disabled={busy}
                    className={`ops-cg-seg-btn ${selected ? "is-active" : ""}`.trim()}
                    onClick={() => setDraft((prev) => ({ ...prev, adbDebug: opt.value }))}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {errors.length > 0 ? (
          <div className="ops-cg-edit-summary is-error" role="alert">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{errors.join("；")}</span>
          </div>
        ) : summaryLines.length > 0 ? (
          <div className="ops-cg-edit-summary is-ready">
            <div className="ops-cg-edit-summary-changes">
              <strong>本次变更：</strong>
              <span className="mono">{summaryLines.join(" · ")}</span>
            </div>
            <div className="ops-cg-edit-summary-meta">
              写入停机实例 <span className="mono">leidian&lt;N&gt;.config</span>
              {enrolledCount > 0 ? `，其中 ${enrolledCount} 台已纳管实例同步更新黄金基线` : ""}
              ，下次启动生效（无头模式启动时同步核心数、内存与分辨率）。
            </div>
          </div>
        ) : (
          <div className="ops-cg-edit-summary is-empty">
            勾选或选择需要修改的参数，未选定项保持各节点原值不变。
          </div>
        )}
      </div>

      <div className="button-row confirm-actions">
        <button
          className="secondary-button"
          type="button"
          data-modal-focus
          disabled={busy}
          onClick={onCancel}
        >
          取消
        </button>
        <button
          className="primary-button"
          type="button"
          disabled={!canSubmit}
          onClick={() => {
            if (canSubmit) onSubmit(nodeIds, patch);
          }}
        >
          {busy ? "写入中..." : `应用修改 (${nodeIds.length} 台)`}
        </button>
      </div>
    </ModalShell>
  );
}
