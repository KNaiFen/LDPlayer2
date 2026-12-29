import React from "react";
import { AlertTriangle, Plus, Trash2 } from "lucide-react";
import type {
  BootFlowConfig,
  BootFlowGameWaitMode,
  BootFlowMode,
  BootFlowProxyConnectMode,
  BootFlowScriptTriggerMode,
  BootFlowTapStep,
  LaunchMode,
  RuntimeDetectionMode,
} from "../../types";
import { NumberField, TextField } from "../shared/ui";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import {
  BOOT_FLOW_GAME_WAIT_OPTIONS,
  BOOT_FLOW_MAX_TAP_STEPS,
  BOOT_FLOW_MODE_OPTIONS,
  BOOT_FLOW_PROXY_CONNECT_OPTIONS,
  BOOT_FLOW_SCRIPT_TRIGGER_OPTIONS,
  type BootFlowWarning,
  LAUNCH_MODE_OPTIONS,
  RUNTIME_DETECTION_MODE_OPTIONS,
  validateBootFlowConfig,
} from "./logic";

function InlineWarning({ message }: { message: string }) {
  return (
    <div className="emulator-affinity-warning" role="status">
      <AlertTriangle size={15} aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}

export function LaunchModeSelector({
  nameKey,
  value,
  warning,
  onChange,
}: {
  nameKey: string;
  value: LaunchMode;
  warning?: BootFlowWarning | null;
  onChange: (mode: LaunchMode) => void;
}) {
  const activeOption = LAUNCH_MODE_OPTIONS.find((item) => item.value === value) ?? LAUNCH_MODE_OPTIONS[0];
  return (
    <div className="emulator-launch-mode-block">
      <div className="emulator-control-label-row">
        <span className="emulator-control-label">启动形态</span>
        <span className="emulator-control-desc">{activeOption.description}</span>
      </div>
      <div className="emulator-seg-group three" role="radiogroup" aria-label="启动形态">
        {LAUNCH_MODE_OPTIONS.map((option) => {
          const active = value === option.value;
          return (
            <label className={`emulator-seg-option${active ? " is-active" : ""}`} key={option.value}>
              <input
                type="radio"
                name={`launch-mode-${nameKey}`}
                value={option.value}
                checked={active}
                onChange={() => onChange(option.value)}
              />
              <span className="emulator-seg-label">{option.label}</span>
              {option.badge && (
                <span className="emulator-seg-badge">{option.badge}</span>
              )}
            </label>
          );
        })}
      </div>
      {warning && <InlineWarning message={warning.message} />}
    </div>
  );
}

export function RuntimeDetectionModeSelector({
  nameKey,
  value,
  bootFlowMode,
  executorPackage,
  onChangeMode,
  onChangeExecutorPackage,
}: {
  nameKey: string;
  value: RuntimeDetectionMode;
  bootFlowMode: BootFlowMode;
  executorPackage: string;
  onChangeMode: (mode: RuntimeDetectionMode) => void;
  onChangeExecutorPackage: (pkg: string) => void;
}) {
  const activeOption = RUNTIME_DETECTION_MODE_OPTIONS.find((item) => item.value === value)
    ?? RUNTIME_DETECTION_MODE_OPTIONS[0];
  return (
    <div className="boot-flow-section">
      <div className="emulator-control-label-row">
        <span className="emulator-control-label">运行协同模式</span>
        <span className="emulator-control-desc">{activeOption.description}</span>
      </div>
      <div className="emulator-seg-group two" role="radiogroup" aria-label="运行协同模式">
        {RUNTIME_DETECTION_MODE_OPTIONS.map((option) => {
          const active = value === option.value;
          return (
            <label className={`emulator-seg-option${active ? " is-active" : ""}`} key={option.value}>
              <input
                type="radio"
                name={`runtime-detection-mode-${nameKey}`}
                value={option.value}
                checked={active}
                onChange={() => onChangeMode(option.value)}
              />
              <span className="emulator-seg-label">{option.label}</span>
            </label>
          );
        })}
      </div>
      {value === "script_assisted" && bootFlowMode === "record" && (
        <div className="boot-flow-pipeline" aria-label="脚本主动协同信号定位配置">
          <div className="boot-flow-grid">
            <TextField
              label="执行器包名（用于定位脚本信号文件）"
              value={executorPackage}
              placeholder="com.xxexecutor.app"
              onChange={onChangeExecutorPackage}
            />
          </div>
        </div>
      )}
    </div>
  );
}

export function BootFlowEditor({
  nameKey,
  bootFlow,
  warnings,
  regionKeys,
  hashKeys,
  onChange,
  onOpenRecognitionSubTab,
}: {
  nameKey: string;
  bootFlow: BootFlowConfig;
  warnings: BootFlowWarning[];
  regionKeys: string[];
  hashKeys: string[];
  onChange: (patch: Partial<BootFlowConfig>) => void;
  onOpenRecognitionSubTab?: (subTab: "regions" | "hashes") => void;
}) {
  const regionKeySet = new Set(regionKeys);
  const hashKeySet = new Set(hashKeys);
  const hasStaleRegion = Boolean(bootFlow.game_ready_region) && !regionKeySet.has(bootFlow.game_ready_region);
  const staleHashes = bootFlow.game_ready_hashes.filter((key) => !hashKeySet.has(key));
  const validationErrors = bootFlow.mode === "managed"
    ? validateBootFlowConfig(bootFlow, { regions: regionKeySet, hashList: hashKeySet })
    : [];

  function toggleHash(hashKey: string) {
    const exists = bootFlow.game_ready_hashes.includes(hashKey);
    const nextHashes = exists
      ? bootFlow.game_ready_hashes.filter((item) => item !== hashKey)
      : [...bootFlow.game_ready_hashes, hashKey];
    onChange({ game_ready_hashes: nextHashes });
  }

  function updateTapStep(index: number, patch: Partial<BootFlowTapStep>) {
    onChange({
      script_tap_steps: bootFlow.script_tap_steps.map((step, currentIndex) => (
        currentIndex === index ? keepDraftRowKey(step, { ...step, ...patch }) : step
      )),
    });
  }

  function addTapStep() {
    if (bootFlow.script_tap_steps.length >= BOOT_FLOW_MAX_TAP_STEPS) return;
    onChange({
      script_tap_steps: [
        ...bootFlow.script_tap_steps,
        { x: 0, y: 0, delay_ms: 1000 },
      ],
    });
  }

  function removeTapStep(index: number) {
    onChange({
      script_tap_steps: bootFlow.script_tap_steps.filter((_, currentIndex) => currentIndex !== index),
    });
  }

  return (
    <div className="boot-flow-section">
      <div className="emulator-control-label-row">
        <span className="emulator-control-label">开机启动流程</span>
      </div>
      <div className="emulator-seg-group two" role="radiogroup" aria-label="开机启动流程">
        {BOOT_FLOW_MODE_OPTIONS.map((option) => {
          const active = bootFlow.mode === option.value;
          return (
            <label className={`emulator-seg-option${active ? " is-active" : ""}`} key={option.value}>
              <input
                type="radio"
                name={`boot-flow-mode-${nameKey}`}
                value={option.value}
                checked={active}
                onChange={() => onChange({ mode: option.value as BootFlowMode })}
              />
              <span className="emulator-seg-label">{option.label}</span>
            </label>
          );
        })}
      </div>

      {warnings.map((item) => (
        <InlineWarning key={item.code} message={item.message} />
      ))}

      {bootFlow.mode === "managed" && (
        <div className="boot-flow-pipeline" aria-label="自研托管启动流程配置">
          {/* Step 1: Proxy */}
          <div className="boot-flow-step">
            <div className="boot-flow-step-header">
              <div className="boot-flow-step-title">
                <span className="boot-flow-step-index tabular-nums" aria-hidden="true">1</span>
                <strong>代理</strong>
              </div>
              <label className="sequence-toggle boot-flow-step-toggle">
                <input
                  type="checkbox"
                  checked={bootFlow.proxy_enabled}
                  onChange={(event) => onChange({ proxy_enabled: event.target.checked })}
                />
                <span>启用代理</span>
              </label>
            </div>
            <fieldset className="boot-flow-step-fields" disabled={!bootFlow.proxy_enabled}>
              <div className="boot-flow-grid">
                <TextField
                  label="代理包名"
                  value={bootFlow.proxy_package}
                  placeholder="com.github.shadowsocks"
                  onChange={(value) => onChange({ proxy_package: value })}
                />
                <label className="field-line compact-field">
                  连接方式
                  <select
                    value={bootFlow.proxy_connect_mode}
                    onChange={(event) => onChange({
                      proxy_connect_mode: event.target.value as BootFlowProxyConnectMode,
                    })}
                  >
                    {BOOT_FLOW_PROXY_CONNECT_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                </label>
                <NumberField
                  label="超时秒数（3–120）"
                  value={bootFlow.proxy_timeout_seconds}
                  min={3}
                  max={120}
                  onChange={(value) => onChange({ proxy_timeout_seconds: value })}
                />
              </div>
              {bootFlow.proxy_connect_mode === "tap" && (
                <div className="boot-flow-grid compact-pair">
                  <NumberField
                    label="点击 X 坐标"
                    value={bootFlow.proxy_tap_x}
                    min={0}
                    max={4096}
                    onChange={(value) => onChange({ proxy_tap_x: value })}
                  />
                  <NumberField
                    label="点击 Y 坐标"
                    value={bootFlow.proxy_tap_y}
                    min={0}
                    max={4096}
                    onChange={(value) => onChange({ proxy_tap_y: value })}
                  />
                </div>
              )}
              <div className="boot-flow-inline-toggles">
                <label className="sequence-toggle">
                  <input
                    type="checkbox"
                    checked={bootFlow.proxy_verify_vpn}
                    onChange={(event) => onChange({ proxy_verify_vpn: event.target.checked })}
                  />
                  <span>校验 tun0 在线</span>
                </label>
              </div>
            </fieldset>
          </div>

          {/* Step 2: Script Executor */}
          <div className="boot-flow-step">
            <div className="boot-flow-step-header">
              <div className="boot-flow-step-title">
                <span className="boot-flow-step-index tabular-nums" aria-hidden="true">2</span>
                <strong>脚本执行器</strong>
              </div>
              <label className="sequence-toggle boot-flow-step-toggle">
                <input
                  type="checkbox"
                  checked={bootFlow.executor_enabled}
                  onChange={(event) => onChange({ executor_enabled: event.target.checked })}
                />
                <span>启用脚本执行器</span>
              </label>
            </div>
            <div className="boot-flow-step-fields">
              <div className="boot-flow-grid compact-pair">
                <fieldset
                  className="boot-flow-step-fields"
                  disabled={!bootFlow.executor_enabled && bootFlow.script_trigger_mode !== "executor_intent"}
                >
                  <TextField
                    label="执行器包名"
                    value={bootFlow.executor_package}
                    placeholder="com.xxexecutor.app"
                    onChange={(value) => onChange({ executor_package: value })}
                  />
                </fieldset>
                <fieldset className="boot-flow-step-fields" disabled={!bootFlow.executor_enabled}>
                  <NumberField
                    label="预热等待秒数（0–60）"
                    value={bootFlow.executor_ready_delay_seconds}
                    min={0}
                    max={60}
                    onChange={(value) => onChange({ executor_ready_delay_seconds: value })}
                  />
                </fieldset>
              </div>
            </div>
          </div>

          {/* Step 3: Game Launch & Ready */}
          <div className="boot-flow-step">
            <div className="boot-flow-step-header">
              <div className="boot-flow-step-title">
                <span className="boot-flow-step-index tabular-nums" aria-hidden="true">3</span>
                <strong>游戏启动与就绪</strong>
              </div>
            </div>
            <div className="boot-flow-step-fields">
              <div className="boot-flow-grid">
                <TextField
                  label="游戏包名（多渠道逗号分隔）"
                  value={bootFlow.game_package}
                  placeholder="com.tanyu.cjhwy, com.tanyu.cjhwy.*"
                  onChange={(value) => onChange({ game_package: value })}
                />
                <TextField
                  label="启动 Activity（可选）"
                  value={bootFlow.game_activity}
                  placeholder="留空自动解析（多渠道建议留空）"
                  onChange={(value) => onChange({ game_activity: value })}
                />
                <label className="field-line compact-field">
                  就绪判定
                  <select
                    value={bootFlow.game_wait_mode}
                    onChange={(event) => onChange({
                      game_wait_mode: event.target.value as BootFlowGameWaitMode,
                    })}
                  >
                    {BOOT_FLOW_GAME_WAIT_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                </label>
              </div>

              {bootFlow.game_wait_mode === "delay" ? (
                <div className="boot-flow-grid single-narrow">
                  <NumberField
                    label="等待秒数（0–180）"
                    value={bootFlow.game_wait_seconds}
                    min={0}
                    max={180}
                    onChange={(value) => onChange({ game_wait_seconds: value })}
                  />
                </div>
              ) : (
                <div className="boot-flow-screen-match">
                  <div className="boot-flow-grid">
                    {regionKeys.length === 0 && !hasStaleRegion ? (
                      <div className="boot-flow-empty-field">
                        <span className="boot-flow-sub-label">识别区域</span>
                        <div className="boot-flow-empty-hint">
                          <span>草稿暂无识别区域，请先前往「卡死检测与点击 → 区域」添加</span>
                          {onOpenRecognitionSubTab && (
                            <button
                              className="secondary-button boot-flow-jump-btn"
                              type="button"
                              onClick={() => onOpenRecognitionSubTab("regions")}
                            >
                              前往添加区域
                            </button>
                          )}
                        </div>
                      </div>
                    ) : (
                      <label className="field-line compact-field">
                        识别区域
                        <select
                          value={bootFlow.game_ready_region}
                          onChange={(event) => onChange({ game_ready_region: event.target.value })}
                        >
                          <option value="">请选择识别区域</option>
                          {hasStaleRegion && (
                            <option value={bootFlow.game_ready_region}>
                              {bootFlow.game_ready_region}（已删除，请重选）
                            </option>
                          )}
                          {regionKeys.map((regionKey) => (
                            <option key={regionKey} value={regionKey}>{regionKey}</option>
                          ))}
                        </select>
                      </label>
                    )}
                    <NumberField
                      label="汉明距离阈值（0–64）"
                      value={bootFlow.game_ready_max_distance}
                      min={0}
                      max={64}
                      onChange={(value) => onChange({ game_ready_max_distance: value })}
                    />
                    <NumberField
                      label="识别超时秒数（5–300）"
                      value={bootFlow.game_ready_timeout_seconds}
                      min={5}
                      max={300}
                      onChange={(value) => onChange({ game_ready_timeout_seconds: value })}
                    />
                  </div>

                  <div className="boot-flow-hashes-block">
                    <span className="boot-flow-sub-label">目标 Hash（至少勾选 1 项）</span>
                    {hashKeys.length === 0 && staleHashes.length === 0 ? (
                      <div className="boot-flow-empty-hint">
                        <span>草稿暂无 Hash，请先前往「卡死检测与点击 → Hash」添加</span>
                        {onOpenRecognitionSubTab && (
                          <button
                            className="secondary-button boot-flow-jump-btn"
                            type="button"
                            onClick={() => onOpenRecognitionSubTab("hashes")}
                          >
                            前往添加 Hash
                          </button>
                        )}
                      </div>
                    ) : (
                      <div className="boot-flow-hash-pills" role="group" aria-label="目标 Hash">
                        {staleHashes.map((hashKey) => (
                          <label className="boot-flow-hash-pill is-checked is-stale" key={`stale-${hashKey}`}>
                            <input
                              type="checkbox"
                              checked
                              onChange={() => toggleHash(hashKey)}
                            />
                            <span className="mono">{hashKey}</span>
                            <em>已删除</em>
                          </label>
                        ))}
                        {hashKeys.map((hashKey) => {
                          const checked = bootFlow.game_ready_hashes.includes(hashKey);
                          return (
                            <label
                              className={`boot-flow-hash-pill${checked ? " is-checked" : ""}`}
                              key={hashKey}
                            >
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => toggleHash(hashKey)}
                              />
                              <span className="mono">{hashKey}</span>
                            </label>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  <div className="boot-flow-inline-toggles">
                    <label className="sequence-toggle">
                      <input
                        type="checkbox"
                        checked={bootFlow.game_ready_fallback_start}
                        onChange={(event) => onChange({ game_ready_fallback_start: event.target.checked })}
                      />
                      <span>超时后仍继续启动脚本</span>
                    </label>
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Step 4: Trigger Script */}
          <div className="boot-flow-step">
            <div className="boot-flow-step-header">
              <div className="boot-flow-step-title">
                <span className="boot-flow-step-index tabular-nums" aria-hidden="true">4</span>
                <strong>触发脚本</strong>
              </div>
            </div>
            <div className="boot-flow-step-fields">
              <div className={`boot-flow-trigger-row${bootFlow.script_trigger_mode === "tap_sequence" ? " is-single" : ""}`}>
                <label className="field-line compact-field boot-flow-trigger-select">
                  触发方式
                  <select
                    value={bootFlow.script_trigger_mode}
                    onChange={(event) => onChange({
                      script_trigger_mode: event.target.value as BootFlowScriptTriggerMode,
                    })}
                  >
                    {BOOT_FLOW_SCRIPT_TRIGGER_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                </label>
                {bootFlow.script_trigger_mode === "executor_intent" && (
                  <label className="sequence-toggle boot-flow-trigger-toggle">
                    <input
                      type="checkbox"
                      checked={bootFlow.script_auto_confirm_ui}
                      onChange={(event) => onChange({ script_auto_confirm_ui: event.target.checked })}
                    />
                    <span>自动确认脚本弹窗（跳过 showUI 等待）</span>
                  </label>
                )}
              </div>

              {bootFlow.script_trigger_mode === "tap_sequence" && (
                <div className="boot-flow-tap-editor">
                  {bootFlow.script_tap_steps.length === 0 ? (
                    <div className="boot-flow-empty-hint">
                      <span>尚未添加点击步骤，至少添加 1 步（最多 {BOOT_FLOW_MAX_TAP_STEPS} 步）</span>
                    </div>
                  ) : (
                    <div className="boot-flow-tap-list">
                      {bootFlow.script_tap_steps.map((step, stepIndex) => (
                        <div className="boot-flow-tap-row" key={draftRowKey(step)}>
                          <span className="boot-flow-tap-label tabular-nums">步骤 {stepIndex + 1}</span>
                          <NumberField
                            label="X 坐标"
                            value={step.x}
                            min={0}
                            max={4096}
                            onChange={(value) => updateTapStep(stepIndex, { x: value })}
                          />
                          <NumberField
                            label="Y 坐标"
                            value={step.y}
                            min={0}
                            max={4096}
                            onChange={(value) => updateTapStep(stepIndex, { y: value })}
                          />
                          <NumberField
                            label="点击后延迟（ms）"
                            value={step.delay_ms}
                            min={0}
                            max={30000}
                            onChange={(value) => updateTapStep(stepIndex, { delay_ms: value })}
                          />
                          <button
                            className="icon-button danger boot-flow-tap-remove"
                            type="button"
                            title="删除步骤"
                            aria-label={`删除第 ${stepIndex + 1} 个点击步骤`}
                            onClick={() => removeTapStep(stepIndex)}
                          >
                            <Trash2 size={15} aria-hidden="true" />
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                  <div className="boot-flow-tap-actions">
                    <button
                      className="secondary-button boot-flow-add-step-btn"
                      type="button"
                      disabled={bootFlow.script_tap_steps.length >= BOOT_FLOW_MAX_TAP_STEPS}
                      onClick={addTapStep}
                    >
                      <Plus size={14} aria-hidden="true" />
                      <span>添加点击步骤</span>
                    </button>
                    <span className="boot-flow-step-count mono">
                      {bootFlow.script_tap_steps.length}/{BOOT_FLOW_MAX_TAP_STEPS}
                    </span>
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Step 5: Guest Memory Trim */}
          <div className="boot-flow-step">
            <div className="boot-flow-step-header">
              <div className="boot-flow-step-title">
                <span className="boot-flow-step-index tabular-nums" aria-hidden="true">5</span>
                <strong>开机 ROOT 内存轻量化</strong>
              </div>
              <label className="sequence-toggle boot-flow-step-toggle">
                <input
                  type="checkbox"
                  checked={Boolean(bootFlow.guest_memory_trim_enabled)}
                  onChange={(event) => onChange({ guest_memory_trim_enabled: event.target.checked })}
                />
                <span>启用轻量化</span>
              </label>
            </div>
            <p className="boot-flow-field-note">
              托管开机且开启 ROOT 时生效：停用 cameraserver/drm/mediadrm、限制日志环并调低预读。
            </p>
          </div>

          {validationErrors.length > 0 && (
            <div className="emulator-inline-validation boot-flow-validation" role="alert">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>{validationErrors[0]}</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
