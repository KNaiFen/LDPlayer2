import React from "react";
import { AlertTriangle, Camera } from "lucide-react";
import {
  clampOffsetValue,
  clearImageLocatorRegion,
  createDefaultLocatorForUsage,
  getAllowedLocatorTypes,
  isLocatorTypeAllowed,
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
  snapshotButtonLabel = "抓屏取点 / 选控件",
  compact = false,
  disabled = false,
}: SharedLocatorEditorProps) {
  const allowedTypes = getAllowedLocatorTypes(usage);
  const currentTypeAllowed = isLocatorTypeAllowed(usage, locator.type);

  function handleTypeChange(nextType: LoginLocatorType) {
    onChange(createDefaultLocatorForUsage(usage, nextType, baseWidth, baseHeight, assets));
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
    const current: [number, number, number, number] =
      Array.isArray(locator.region) && locator.region.length === 4
        ? [...locator.region] as [number, number, number, number]
        : [0, 0, Math.max(1, baseWidth), Math.max(1, baseHeight)];
    const parsed = Math.round(Number(raw));
    current[partIdx] = Number.isFinite(parsed)
      ? Math.max(partIdx >= 2 ? 1 : 0, Math.min(8192, parsed))
      : current[partIdx];
    onChange({ ...locator, region: current });
  }

  const hasRegion = Array.isArray(locator.region) && locator.region.length === 4;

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
              onChange={(e) => onChange(updateImageLocatorAsset(locator, e.target.value))}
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
              </div>
              <button
                type="button"
                className="secondary-button sc-mini-btn"
                disabled={disabled}
                onClick={() => onChange(clearImageLocatorRegion(locator))}
              >
                清除（改全屏）
              </button>
            </div>
          ) : (
            <div className="lt-locator-region-add">
              <span>当前为全屏匹配</span>
              <button
                type="button"
                className="ghost-button sc-mini-btn"
                disabled={disabled}
                onClick={() => onChange({ ...locator, region: [0, 0, Math.max(1, baseWidth), Math.max(1, baseHeight)] })}
              >
                限定搜索区
              </button>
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
