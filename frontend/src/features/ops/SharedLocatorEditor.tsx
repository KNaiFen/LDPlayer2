import React, { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, BookmarkCheck, Camera, Scan } from "lucide-react";
import {
  clampOffsetValue,
  clearImageLocatorRegion,
  cloneRegion,
  createDefaultLocatorForUsage,
  getAllowedLocatorTypes,
  isLocatorTypeAllowed,
  isValidRegion,
  regionsEqual,
  updateImageLocatorAsset,
  type LocatorUsage,
} from "./loginRecorderLogic";
import type { LoginLocator, LoginLocatorType, LoginTemplateAsset } from "./types";

function getLocatorTypeLabel(type: LoginLocatorType, usage: LocatorUsage): string {
  if (type === "none") {
    return usage === "assert_success" ? "未设置（草稿占位，未完成）" : "直接输入（不先点击）";
  }
  if (type === "coords") return "等比坐标 (X, Y)";
  if (type === "ui") return "原生控件";
  if (type === "image") return "参考图匹配";
  return "当前界面 (Activity)";
}

export interface SharedLocatorEditorProps {
  locator: LoginLocator;
  usage: LocatorUsage;
  assets: readonly LoginTemplateAsset[];
  baseWidth?: number;
  baseHeight?: number;
  onChange: (next: LoginLocator) => void;
  onOpenSnapshot?: () => void;
  onPickRegion?: () => void;
  resolveAssetRegion?: (assetId: string) => [number, number, number, number] | undefined;
  onSaveAssetDefaultRegion?: (
    assetId: string,
    region: [number, number, number, number] | null,
  ) => Promise<void> | void;
  snapshotButtonLabel?: string;
  compact?: boolean;
  disabled?: boolean;
}

export function SharedLocatorEditor({
  locator,
  usage,
  assets,
  baseWidth = 1280,
  baseHeight = 720,
  onChange,
  onOpenSnapshot,
  onPickRegion,
  resolveAssetRegion,
  onSaveAssetDefaultRegion,
  snapshotButtonLabel = "抓屏取点 / 选控件",
  compact = false,
  disabled = false,
}: SharedLocatorEditorProps) {
  const allowedTypes = getAllowedLocatorTypes(usage);
  const currentTypeAllowed = isLocatorTypeAllowed(usage, locator.type);
  const [inheritedHintAssetId, setInheritedHintAssetId] = useState<string | null>(null);
  const [savingDefault, setSavingDefault] = useState(false);
  const [justSavedDefault, setJustSavedDefault] = useState(false);
  const savedTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (savedTimerRef.current !== null) {
        window.clearTimeout(savedTimerRef.current);
      }
    };
  }, []);

  const currentAsset = useMemo(
    () => (locator.asset_id ? assets.find((item) => item.asset_id === locator.asset_id) ?? null : null),
    [assets, locator.asset_id],
  );

  function handleTypeChange(nextType: LoginLocatorType) {
    setInheritedHintAssetId(null);
    setJustSavedDefault(false);
    onChange(createDefaultLocatorForUsage(usage, nextType, baseWidth, baseHeight, assets));
  }

  function handleAssetSelect(nextAssetId: string) {
    setJustSavedDefault(false);
    const inherited = nextAssetId ? resolveAssetRegion?.(nextAssetId) : undefined;
    const nextLoc = updateImageLocatorAsset(locator, nextAssetId, inherited);
    setInheritedHintAssetId(inherited && nextAssetId ? nextAssetId : null);
    onChange(nextLoc);
  }

  function updateOffset(axis: "offset_x" | "offset_y", raw: string) {
    const nextVal = clampOffsetValue(raw);
    const next: LoginLocator = { ...locator };
    if (nextVal === undefined) {
      delete next[axis];
    } else {
      next[axis] = nextVal;
    }
    onChange(next);
  }

  function updateRegionPart(partIdx: 0 | 1 | 2 | 3, raw: string) {
    setInheritedHintAssetId(null);
    setJustSavedDefault(false);
    const current: [number, number, number, number] =
      Array.isArray(locator.region) && locator.region.length === 4
        ? [...locator.region] as [number, number, number, number]
        : [0, 0, Math.max(1, baseWidth), Math.max(1, baseHeight)];
    const parsed = Math.round(Number(raw));
    if (!Number.isFinite(parsed)) {
      return;
    }
    const clamped = Math.max(partIdx >= 2 ? 1 : 0, Math.min(8192, parsed));
    if (partIdx === 0) {
      current[0] = Math.min(clamped, 8191);
      if (current[2] <= current[0]) current[2] = Math.min(8192, current[0] + 1);
    } else if (partIdx === 1) {
      current[1] = Math.min(clamped, 8191);
      if (current[3] <= current[1]) current[3] = Math.min(8192, current[1] + 1);
    } else if (partIdx === 2) {
      current[2] = Math.max(1, clamped);
      if (current[0] >= current[2]) current[0] = Math.max(0, current[2] - 1);
    } else {
      current[3] = Math.max(1, clamped);
      if (current[1] >= current[3]) current[1] = Math.max(0, current[3] - 1);
    }
    onChange({ ...locator, region: current });
  }

  async function handleSaveDefaultRegion(assetId: string, region: [number, number, number, number] | null) {
    if (!onSaveAssetDefaultRegion || savingDefault) return;
    setSavingDefault(true);
    setJustSavedDefault(false);
    try {
      await onSaveAssetDefaultRegion(assetId, region);
      if (!mountedRef.current) return;
      if (region !== null) {
        setJustSavedDefault(true);
        if (savedTimerRef.current !== null) window.clearTimeout(savedTimerRef.current);
        savedTimerRef.current = window.setTimeout(() => {
          savedTimerRef.current = null;
          if (mountedRef.current) setJustSavedDefault(false);
        }, 2400);
      }
    } catch {
      // Parent handler displays the error notice; keep button retryable.
    } finally {
      if (mountedRef.current) setSavingDefault(false);
    }
  }

  const hasRegion = Array.isArray(locator.region) && locator.region.length === 4;
  const assetHasDefaultRegion = isValidRegion(currentAsset?.default_region);
  const matchesAssetDefault = Boolean(
    hasRegion
    && assetHasDefaultRegion
    && regionsEqual(currentAsset?.default_region, locator.region),
  );
  const showInheritedHint = Boolean(
    hasRegion
    && locator.asset_id
    && inheritedHintAssetId === locator.asset_id,
  );
  const canSaveDefault = Boolean(
    onSaveAssetDefaultRegion
    && locator.asset_id
    && isValidRegion(locator.region),
  );

  return (
    <div className={`lt-locator-box${compact ? " is-compact" : ""}`}>
      <div className="lt-locator-top">
        <select
          aria-label="定位方式"
          value={locator.type}
          disabled={disabled}
          onChange={(e) => handleTypeChange(e.target.value as LoginLocatorType)}
        >
          {!currentTypeAllowed && (
            <option value={locator.type}>
              非法类型（{locator.type}，请切换）
            </option>
          )}
          {allowedTypes.map((type) => (
            <option key={type} value={type}>{getLocatorTypeLabel(type, usage)}</option>
          ))}
        </select>
        {onOpenSnapshot && (
          <button
            type="button"
            className="secondary-button sc-mini-btn"
            disabled={disabled}
            aria-label={snapshotButtonLabel}
            onClick={onOpenSnapshot}
          >
            <Camera size={12} aria-hidden="true" />
            <span>{snapshotButtonLabel}</span>
          </button>
        )}
      </div>

      {!currentTypeAllowed && (
        <div className="lt-locator-warning" role="alert">
          <AlertTriangle size={12} aria-hidden="true" />
          <span>当前定位类型不适用于此用途，请改选允许的类型。</span>
        </div>
      )}

      {usage === "assert_success" && locator.type === "none" && (
        <div className="lt-locator-hint is-warning">
          草稿占位：可执行与自动重登前需改选原生控件、参考图或界面名称。
        </div>
      )}

      {locator.type === "coords" && (
        <div className="lt-locator-fields">
          <label className="lt-mini-field is-short">
            <span>X</span>
            <input
              type="number"
              className="tabular-nums"
              min={0}
              max={8192}
              disabled={disabled}
              value={locator.x ?? 0}
              onChange={(e) => onChange({ ...locator, x: Math.max(0, Math.min(8192, Math.round(Number(e.target.value) || 0))) })}
            />
          </label>
          <label className="lt-mini-field is-short">
            <span>Y</span>
            <input
              type="number"
              className="tabular-nums"
              min={0}
              max={8192}
              disabled={disabled}
              value={locator.y ?? 0}
              onChange={(e) => onChange({ ...locator, y: Math.max(0, Math.min(8192, Math.round(Number(e.target.value) || 0))) })}
            />
          </label>
        </div>
      )}

      {locator.type === "ui" && (
        <>
          <div className="lt-locator-fields">
            <label className="lt-mini-field is-wide">
              <span>文本包含</span>
              <input
                type="text"
                disabled={disabled}
                value={locator.text_contains ?? ""}
                placeholder="如：登录 / 同意 / 验证码"
                onChange={(e) => onChange({ ...locator, text_contains: e.target.value || undefined })}
              />
            </label>
            <label className="lt-mini-field">
              <span>精确文本</span>
              <input
                type="text"
                disabled={disabled}
                value={locator.text ?? ""}
                placeholder="完全一致时填"
                onChange={(e) => onChange({ ...locator, text: e.target.value || undefined })}
              />
            </label>
            <label className="lt-mini-field is-wide">
              <span>控件 ID</span>
              <input
                type="text"
                className="mono"
                disabled={disabled}
                value={locator.resource_id ?? ""}
                placeholder="如：com.xxx:id/btn_login"
                onChange={(e) => onChange({ ...locator, resource_id: e.target.value || undefined })}
              />
            </label>
            <label className="lt-mini-field is-wide">
              <span>无障碍描述</span>
              <input
                type="text"
                disabled={disabled}
                value={locator.content_desc ?? ""}
                placeholder="描述文本片段"
                onChange={(e) => onChange({ ...locator, content_desc: e.target.value || undefined })}
              />
            </label>
            <label className="lt-mini-field">
              <span>控件类名</span>
              <input
                type="text"
                className="mono"
                disabled={disabled}
                value={locator.class_name ?? ""}
                placeholder="如：EditText"
                onChange={(e) => onChange({ ...locator, class_name: e.target.value || undefined })}
              />
            </label>
            <label className="lt-mini-field is-short">
              <span>序号</span>
              <input
                type="number"
                className="tabular-nums"
                min={0}
                max={50}
                disabled={disabled}
                value={locator.index ?? 0}
                onChange={(e) => onChange({
                  ...locator,
                  index: Math.max(0, Math.min(50, Math.round(Number(e.target.value) || 0))),
                })}
              />
            </label>
            <label className="lt-mini-field is-short">
              <span>偏移 X (px)</span>
              <input
                type="number"
                className="tabular-nums"
                min={-2000}
                max={2000}
                placeholder="0"
                disabled={disabled}
                value={locator.offset_x ?? ""}
                onChange={(e) => updateOffset("offset_x", e.target.value)}
              />
            </label>
            <label className="lt-mini-field is-short">
              <span>偏移 Y (px)</span>
              <input
                type="number"
                className="tabular-nums"
                min={-2000}
                max={2000}
                placeholder="0"
                disabled={disabled}
                value={locator.offset_y ?? ""}
                onChange={(e) => updateOffset("offset_y", e.target.value)}
              />
            </label>
          </div>
          <div className="lt-locator-hint">多个填写条件需同时满足（AND）；偏移填 0 或留空表示点中心。</div>
        </>
      )}

      {locator.type === "image" && (
        <div className="lt-locator-fields">
          <label className="lt-mini-field is-wide">
            <span>参考图素材</span>
            <select
              disabled={disabled}
              value={locator.asset_id ?? ""}
              onChange={(e) => handleAssetSelect(e.target.value)}
            >
              <option value="">-- 选择已截取的参考图 --</option>
              {assets.map((item) => (
                <option key={item.asset_id} value={item.asset_id}>
                  {item.label} ({item.asset_id})
                </option>
              ))}
            </select>
          </label>
          <label className="lt-mini-field is-short">
            <span>相似度阈值</span>
            <input
              type="number"
              className="tabular-nums"
              min={0.5}
              max={0.99}
              step={0.01}
              disabled={disabled}
              value={locator.threshold ?? 0.82}
              onChange={(e) => onChange({
                ...locator,
                threshold: Math.min(0.99, Math.max(0.5, Number(e.target.value) || 0.82)),
              })}
            />
          </label>
          <label className="lt-mini-field is-short">
            <span>偏移 X (px)</span>
            <input
              type="number"
              className="tabular-nums"
              min={-2000}
              max={2000}
              placeholder="0"
              disabled={disabled}
              value={locator.offset_x ?? ""}
              onChange={(e) => updateOffset("offset_x", e.target.value)}
            />
          </label>
          <label className="lt-mini-field is-short">
            <span>偏移 Y (px)</span>
            <input
              type="number"
              className="tabular-nums"
              min={-2000}
              max={2000}
              placeholder="0"
              disabled={disabled}
              value={locator.offset_y ?? ""}
              onChange={(e) => updateOffset("offset_y", e.target.value)}
            />
          </label>

          {hasRegion ? (
            <div className="lt-locator-region-chip">
              <div className="lt-region-inputs">
                <span className="lt-region-label">搜索区</span>
                {(["x1", "y1", "x2", "y2"] as const).map((label, idx) => (
                  <label key={label} className="lt-region-num">
                    <span>{label}</span>
                    <input
                      type="number"
                      className="tabular-nums"
                      min={idx >= 2 ? 1 : 0}
                      max={8192}
                      disabled={disabled}
                      value={locator.region?.[idx] ?? 0}
                      onChange={(e) => updateRegionPart(idx as 0 | 1 | 2 | 3, e.target.value)}
                    />
                  </label>
                ))}
                {showInheritedHint && (
                  <span className="lt-region-inherited-hint">已带入该图搜索区</span>
                )}
              </div>
              <div className="lt-region-actions">
                {onPickRegion && (
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn lt-nowrap-btn"
                    disabled={disabled}
                    onClick={() => {
                      setInheritedHintAssetId(null);
                      onPickRegion();
                    }}
                  >
                    <Scan size={12} aria-hidden="true" />
                    <span>框选搜索区</span>
                  </button>
                )}
                {canSaveDefault && locator.asset_id && (
                  <button
                    type="button"
                    className={`ghost-button sc-mini-btn lt-nowrap-btn${matchesAssetDefault || justSavedDefault ? " is-synced" : ""}`}
                    disabled={disabled || savingDefault || matchesAssetDefault}
                    title={matchesAssetDefault ? "当前搜索区已是该图默认搜索区" : "将当前搜索区设为该参考图的默认搜索区，后续选图自动继承"}
                    onClick={() => {
                      const regionCopy = cloneRegion(locator.region);
                      if (regionCopy && locator.asset_id) {
                        void handleSaveDefaultRegion(locator.asset_id, regionCopy);
                      }
                    }}
                  >
                    <BookmarkCheck size={12} aria-hidden="true" />
                    <span>
                      {savingDefault
                        ? "保存中…"
                        : matchesAssetDefault || justSavedDefault
                          ? "已设为默认"
                          : "设为该图默认区"}
                    </span>
                  </button>
                )}
                <button
                  type="button"
                  className="ghost-button sc-mini-btn lt-nowrap-btn"
                  disabled={disabled}
                  onClick={() => {
                    setInheritedHintAssetId(null);
                    setJustSavedDefault(false);
                    onChange(clearImageLocatorRegion(locator));
                  }}
                >
                  改全屏
                </button>
              </div>
            </div>
          ) : (
            <div className="lt-locator-region-add">
              <span>当前为全屏匹配</span>
              <div className="lt-region-actions">
                {onPickRegion && (
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn lt-nowrap-btn"
                    disabled={disabled}
                    onClick={() => {
                      setInheritedHintAssetId(null);
                      onPickRegion();
                    }}
                  >
                    <Scan size={12} aria-hidden="true" />
                    <span>框选搜索区</span>
                  </button>
                )}
                <button
                  type="button"
                  className="ghost-button sc-mini-btn lt-nowrap-btn"
                  disabled={disabled}
                  onClick={() => {
                    setInheritedHintAssetId(null);
                    setJustSavedDefault(false);
                    onChange({ ...locator, region: [0, 0, Math.max(1, baseWidth), Math.max(1, baseHeight)] });
                  }}
                >
                  限定搜索区
                </button>
                {onSaveAssetDefaultRegion && locator.asset_id && assetHasDefaultRegion && (
                  <button
                    type="button"
                    className="ghost-button sc-mini-btn lt-nowrap-btn"
                    disabled={disabled || savingDefault}
                    title="清除该参考图保存的默认搜索区"
                    onClick={() => void handleSaveDefaultRegion(locator.asset_id!, null)}
                  >
                    {savingDefault ? "清除中…" : "清除默认区"}
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      {locator.type === "activity" && (
        <div className="lt-locator-fields">
          <label className="lt-mini-field is-wide">
            <span>界面名称包含</span>
            <input
              type="text"
              className="mono"
              disabled={disabled}
              value={locator.activity_contains ?? ""}
              placeholder="例如：LoginActivity 或 UnityPlayerActivity"
              onChange={(e) => onChange({ ...locator, activity_contains: e.target.value })}
            />
          </label>
        </div>
      )}
    </div>
  );
}
