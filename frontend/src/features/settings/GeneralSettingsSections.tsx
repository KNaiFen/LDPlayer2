import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, KeyRound, Plus, ShieldCheck, Trash2 } from "lucide-react";
import type {
  AffinityMode,
  AppSettingsConfig,
  BootFlowConfig,
  CoreConfig,
  CoreOpsConfig,
  DownsampleFormat,
  PerformanceModeConfig,
} from "../../types";
import { probeOpsCore } from "../ops/api";
import {
  formatMibToGib,
  formatOpsInspectError,
  formatProbeCheckNote,
  PROBE_CHECK_LABELS,
  PROBE_FEATURE_LABELS,
  resolveProbeCheckTone,
  resolveProbeSummaryTone,
  resolveVerifiedRuntimeModeMeta,
} from "../ops/logic";
import type { OpsCoreProbeResponse, OpsHealthResponse } from "../ops/types";
import {
  NumberField,
  SettingCard,
  TextAreaField,
  TextField,
} from "../shared/ui";
import { renameCoreIdInDraft } from "./nodeConfigUtils";
import { PATH_FIELDS } from "./constants";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import { BootFlowEditor, LaunchModeSelector, RuntimeDetectionModeSelector } from "./BootFlowEditor";
import {
  AFFINITY_MODE_LIVE_SAVE_HINT,
  AFFINITY_MODE_OPTIONS,
  applyHiddenFpsPreset,
  boolToGlobalFlag,
  CPU_AFFINITY_HIGH_FPS_WARNING,
  defaultCoreOpsConfig,
  DOWNSAMPLE_FORMAT_OPTIONS,
  findBootFlowWarnings,
  findHostMemoryConcurrencyWarnings,
  generateCoreToken,
  globalFlagToBool,
  HEADLESS_SHARED_SYSTEM_VMDK_HINT,
  HEADLESS_SHARED_SYSTEM_VMDK_REQUIRES_HEADLESS_WARNING,
  HIDDEN_FPS_PRESET_OPTIONS,
  HIDDEN_FPS_REQUIRES_HIDE_WARNING,
  type HiddenFpsPresetId,
  normalizeCoreOps,
  normalizeRuntimeSettings,
  resolveHiddenFpsPreset,
  RUNTIME_DEFAULTS,
  RUNTIME_FIELDS,
  type RuntimeFieldMeta,
  shouldShowAffinityWarning,
  shouldShowHiddenFpsRequiresHideWarning,
  shouldShowSharedSystemVmdkRequiresHeadlessWarning,
  validateHiddenFpsConfig,
  VM_CONFIG_GUARD_STRICT_HINT,
} from "./logic";

function HostMemoryConcurrencyWarningNote({
  opsHealth,
  maxRunningNodes,
}: {
  opsHealth?: OpsHealthResponse | null;
  maxRunningNodes: number;
}) {
  const warnings = findHostMemoryConcurrencyWarnings(opsHealth, maxRunningNodes);
  if (warnings.length === 0) return null;
  const summary = warnings
    .map((item) => `Core ${item.coreId} 所在宿主可用 ${formatMibToGib(item.physAvailMib)} GiB，估算上限 ${item.estimatedSafeMaxVms} 台`)
    .join("；");
  return (
    <div className="settings-memory-warning tabular-nums" role="status">
      <AlertTriangle size={14} aria-hidden="true" />
      <span>{summary}，低于当前并发设置 {maxRunningNodes}（仅预警，不拦截保存）</span>
    </div>
  );
}

function CoreIdRenameField({
  coreId,
  onCommit,
}: {
  coreId: string;
  onCommit: (nextRawId: string) => { ok: true; unchanged: boolean } | { ok: false; error: string };
}) {
  const [inputValue, setInputValue] = useState(coreId);
  const [inlineError, setInlineError] = useState("");

  useEffect(() => {
    setInputValue(coreId);
    setInlineError("");
  }, [coreId]);

  const dirty = inputValue.trim() !== coreId;

  function handleCommit() {
    const result = onCommit(inputValue);
    if (result.ok) {
      setInlineError("");
      if (result.unchanged) setInputValue(coreId);
    } else {
      setInlineError(result.error);
    }
  }

  function handleReset() {
    setInputValue(coreId);
    setInlineError("");
  }

  return (
    <div className="core-id-rename-control">
      <label className="field-line compact-field">
        Core ID
        <input
          type="text"
          value={inputValue}
          aria-invalid={inlineError ? true : undefined}
          onChange={(event) => {
            setInputValue(event.target.value);
            if (inlineError) setInlineError("");
          }}
          onBlur={() => {
            if (!dirty) {
              handleReset();
              return;
            }
            handleCommit();
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              handleCommit();
            } else if (event.key === "Escape") {
              event.preventDefault();
              handleReset();
            }
          }}
        />
      </label>
      {(dirty || inlineError) && (
        <div className="core-id-rename-footer">
          {inlineError ? (
            <span className="core-id-rename-error" role="alert">
              {inlineError}
            </span>
          ) : (
            <span className="core-id-rename-pending">失焦或点击确认生效</span>
          )}
          <span className="core-id-rename-actions">
            <button
              className="secondary-button core-id-rename-btn"
              type="button"
              onMouseDown={(event) => event.preventDefault()}
              onClick={handleCommit}
            >
              确认
            </button>
            <button
              className="ghost-button core-id-rename-btn"
              type="button"
              onMouseDown={(event) => event.preventDefault()}
              onClick={handleReset}
            >
              还原
            </button>
          </span>
        </div>
      )}
    </div>
  );
}

function GlobalEmulatorFields({
  settings,
  onChange,
  className,
}: {
  settings: AppSettingsConfig["global_settings"];
  onChange: (next: AppSettingsConfig["global_settings"]) => void;
  className: string;
}) {
  const isLegacyFps = settings.fps < 1 || settings.fps > 60;
  return (
    <div className={className}>
      <div className="emulator-fps-field">
        <NumberField
          label="FPS"
          value={settings.fps}
          min={1}
          max={60}
          onChange={(value) => onChange({ ...settings, fps: value })}
        />
        {isLegacyFps && (
          <span className="emulator-legacy-hint tabular-nums">
            历史值 {settings.fps}，编辑后限定 1–60
          </span>
        )}
      </div>
      <label className="sequence-toggle emulator-bool-toggle">
        <input
          type="checkbox"
          checked={globalFlagToBool(settings.audio)}
          onChange={(event) => onChange({ ...settings, audio: boolToGlobalFlag(event.target.checked) })}
        />
        <span>减少音频（静音优化）</span>
      </label>
      <label className="sequence-toggle emulator-bool-toggle">
        <input
          type="checkbox"
          checked={globalFlagToBool(settings.fastplay)}
          onChange={(event) => onChange({ ...settings, fastplay: boolToGlobalFlag(event.target.checked) })}
        />
        <span>快速显示（fastplay）</span>
      </label>
      <label className="sequence-toggle emulator-bool-toggle">
        <input
          type="checkbox"
          checked={globalFlagToBool(settings.cleanmode)}
          onChange={(event) => onChange({ ...settings, cleanmode: boolToGlobalFlag(event.target.checked) })}
        />
        <span>清理模式（cleanmode）</span>
      </label>
    </div>
  );
}

function CorePathsAndGlobalsFields({ core, onChange, emulator = false }: {
  core: CoreConfig;
  onChange: (patch: Partial<CoreConfig>) => void;
  emulator?: boolean;
}) {
  return (
    <>
      <div className={`settings-form-grid two${emulator ? " emulator-path-grid" : ""}`}>
        {PATH_FIELDS.map((field) => (
          <div className={emulator ? `emulator-path-field${field.key === "temp_screenshots" ? " wide" : ""}` : undefined} key={field.key}>
            <TextField
              label={field.label}
              value={core.paths[field.key]}
              onChange={(value) => onChange({ paths: { ...core.paths, [field.key]: value } })}
            />
          </div>
        ))}
      </div>
      <GlobalEmulatorFields
        className={`settings-form-grid four emulator-bool-grid${emulator ? " emulator-runtime-grid" : ""}`}
        settings={core.global_settings}
        onChange={(global_settings) => onChange({ global_settings })}
      />
    </>
  );
}

export function RuntimeSettingsSection({
  runtime,
  opsHealth,
  onChange,
}: {
  runtime: AppSettingsConfig["runtime"];
  opsHealth?: OpsHealthResponse | null;
  onChange: (runtime: AppSettingsConfig["runtime"]) => void;
}) {
  const normalizedRuntime = normalizeRuntimeSettings(runtime);
  const fieldByKey = Object.fromEntries(RUNTIME_FIELDS.map((field) => [field.key, field])) as Record<
    keyof AppSettingsConfig["runtime"],
    RuntimeFieldMeta
  >;
  const loopFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "max_running_nodes",
    "max_total_running_nodes",
    "screenshot_interval_seconds",
    "loop_interval_seconds",
    "idle_reset_sleep_seconds",
    "adb_restart_sleep_seconds",
  ];
  const patchFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "patch_death_extra_minutes",
    "cooldown_minutes",
  ];
  const guardFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "max_auto_reboots_per_run",
    "host_memory_guard_min_avail_mib",
    "host_memory_guard_resume_hysteresis_mib",
    "host_memory_guard_per_vm_reserve_mib",
  ];
  const randomFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "random_sleep_base_seconds",
    "random_sleep_extra_seconds",
    "min_screenshot_bytes",
  ];

  const minAvailMib = normalizedRuntime.host_memory_guard_min_avail_mib ?? RUNTIME_DEFAULTS.host_memory_guard_min_avail_mib;
  const resumeHysteresisMib = normalizedRuntime.host_memory_guard_resume_hysteresis_mib
    ?? RUNTIME_DEFAULTS.host_memory_guard_resume_hysteresis_mib;
  const perVmReserveMib = normalizedRuntime.host_memory_guard_per_vm_reserve_mib
    ?? RUNTIME_DEFAULTS.host_memory_guard_per_vm_reserve_mib;
  const resumeTargetMib = Math.max(0, minAvailMib) + Math.max(0, resumeHysteresisMib);
  const reserveFloorMib = Math.max(0, minAvailMib) + Math.max(0, perVmReserveMib);
  const dailyLimit = normalizedRuntime.max_running_nodes;
  const totalLimit = normalizedRuntime.max_total_running_nodes ?? dailyLimit;
  const maintenanceReserved = Math.max(0, totalLimit - dailyLimit);

  function renderFieldHint(key: keyof AppSettingsConfig["runtime"]): string | null {
    if (key === "patch_death_extra_minutes") {
      return "0 = 重启不延寿；> 0 时单轮总延寿封顶 1×";
    }
    if (key === "max_total_running_nodes") {
      return maintenanceReserved > 0 ? `维护预留 ${maintenanceReserved} 位` : "不预留维护位";
    }
    if (key === "host_memory_guard_min_avail_mib") {
      if (minAvailMib <= 0) {
        return "0 = 关闭内存护栏";
      }
      if (reserveFloorMib > resumeTargetMib) {
        return `0 = 关闭；迟滞恢复 ${resumeTargetMib} MiB · 放行需 ≥ ${reserveFloorMib} MiB（含预扣）`;
      }
      return `0 = 关闭；恢复阈值 ${resumeTargetMib} MiB（触发 + 迟滞）`;
    }
    if (key === "host_memory_guard_per_vm_reserve_mib") {
      return `约 ${formatMibToGib(perVmReserveMib)} GiB/台（默认 1331 MiB ≈ 1.3 GiB）`;
    }
    return null;
  }

  function renderField(key: keyof AppSettingsConfig["runtime"]) {
    const field = fieldByKey[key];
    const hint = renderFieldHint(key);
    const value = normalizedRuntime[field.key] ?? field.min;
    const control = (
      <NumberField
        key={hint ? undefined : field.key}
        label={field.label}
        value={value}
        min={field.min}
        max={field.max}
        onChange={(nextValue) => {
          if (field.key === "max_running_nodes") {
            onChange({
              ...normalizedRuntime,
              max_running_nodes: nextValue,
              max_total_running_nodes: Math.max(nextValue, totalLimit),
            });
            return;
          }
          if (field.key === "max_total_running_nodes") {
            onChange({
              ...normalizedRuntime,
              max_total_running_nodes: Math.max(dailyLimit, nextValue),
            });
            return;
          }
          onChange({ ...normalizedRuntime, [field.key]: nextValue });
        }}
      />
    );
    if (!hint) return control;
    return (
      <div className="emulator-field-with-hint" key={field.key}>
        {control}
        <span className="emulator-field-hint tabular-nums">{hint}</span>
      </div>
    );
  }

  return (
    <div className="settings-grid">
      <SettingCard title="循环与调度频率">
        <div className="settings-form-grid">
          {loopFields.map(renderField)}
        </div>
        <HostMemoryConcurrencyWarningNote opsHealth={opsHealth} maxRunningNodes={totalLimit} />
      </SettingCard>
      <SettingCard title="补丁与冷却">
        <div className="settings-form-grid">
          {patchFields.map(renderField)}
        </div>
      </SettingCard>
      <SettingCard title="重启与内存护栏">
        <div className="settings-form-grid">
          {guardFields.map(renderField)}
        </div>
      </SettingCard>
      <SettingCard title="随机等待与截图">
        <div className="settings-form-grid">
          {randomFields.map(renderField)}
        </div>
      </SettingCard>
    </div>
  );
}

type CoreProbeState = {
  loading: boolean;
  result: OpsCoreProbeResponse | null;
  error: string;
};

function CoreProbeInlineResult({ state }: { state: CoreProbeState }) {
  if (state.error) {
    return (
      <div className="emulator-probe-error" role="alert">
        <AlertTriangle size={14} aria-hidden="true" />
        <span>{state.error}</span>
      </div>
    );
  }
  const probe = state.result;
  if (!probe) return null;

  const summaryTone = resolveProbeSummaryTone(probe);
  const modeMeta = resolveVerifiedRuntimeModeMeta(probe.verified_runtime_mode);
  const summarySquare = summaryTone === "pass" ? "green" : summaryTone === "warn" ? "yellow" : "red";
  const summaryLabel = summaryTone === "pass" ? "校验通过" : summaryTone === "warn" ? "部分降级" : "校验未通过";
  const comLabel = probe.com_baseline_matched === true
    ? "匹配"
    : probe.com_baseline_matched === false
      ? "不匹配（回退原版）"
      : "未检查";

  return (
    <div className={`emulator-probe-panel is-${summaryTone}`} role="region" aria-label="工具包校验结果">
      <div className="emulator-probe-summary">
        <span className="emulator-probe-verdict">
          <span className={`sq ${summarySquare}`} aria-hidden="true" />
          <strong>{summaryLabel}</strong>
        </span>
        <span className="emulator-probe-chip mono">
          工具包 {probe.bundle_version ?? "—"}
        </span>
        <span className="emulator-probe-chip mono">
          磁盘协议 v{probe.disk_tx_protocol_version ?? "—"}
        </span>
        <span className={`emulator-probe-chip mono ${probe.python_version_ok ? "is-ok" : "is-fail"}`}>
          Python {probe.python_version ?? "缺失"}（要求 ≥3.12）
        </span>
        <span className={`emulator-probe-chip ${probe.com_baseline_matched === false ? "is-warn" : ""}`}>
          COM 基线：{comLabel}
        </span>
        <span className="emulator-probe-chip">
          <span className={`sq ${modeMeta.squareTone}`} aria-hidden="true" />
          <span>{modeMeta.label}</span>
        </span>
        <span className="emulator-probe-chip mono">
          Breakaway：{probe.job_breakaway_verified}
        </span>
      </div>

      {probe.checks.length > 0 && (
        <div className="emulator-probe-checks">
          {probe.checks.map((check) => {
            const tone = resolveProbeCheckTone(check, probe);
            const square = tone === "pass" ? "green" : tone === "warn" ? "yellow" : "red";
            return (
              <div className={`emulator-probe-check is-${tone}`} key={check.name}>
                <span className="emulator-probe-check-name">
                  <span className={`sq ${square}`} aria-hidden="true" />
                  <span>{PROBE_CHECK_LABELS[check.name] ?? check.name}</span>
                </span>
                <span className="emulator-probe-check-note">{formatProbeCheckNote(check)}</span>
              </div>
            );
          })}
        </div>
      )}

      {Object.keys(probe.features).length > 0 && (
        <div className="emulator-probe-features">
          {Object.entries(probe.features).map(([featureKey, feat]) => (
            <span
              key={featureKey}
              className={`emulator-probe-feature ${feat.available ? "is-available" : "is-unavailable"}`}
              title={feat.reason || undefined}
            >
              <span className={`sq ${feat.available ? "green" : "red"}`} aria-hidden="true" />
              <span>{PROBE_FEATURE_LABELS[featureKey] ?? featureKey}</span>
              {!feat.available && feat.reason && (
                <small>{feat.reason}</small>
              )}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export function EmulatorSettingsSection({
  draft,
  regionKeys = [],
  hashKeys = [],
  onPatch,
  onOpenRecognitionSubTab,
}: {
  draft: AppSettingsConfig;
  regionKeys?: string[];
  hashKeys?: string[];
  onPatch: (patch: Partial<AppSettingsConfig>) => void;
  onOpenRecognitionSubTab?: (subTab: "regions" | "hashes") => void;
}) {
  const paths = draft.paths;
  const globalSettings = draft.global_settings;
  const cores = draft.cores ?? [];
  const [renamedCoreKeys, setRenamedCoreKeys] = useState<Record<string, boolean>>({});
  const [probeStates, setProbeStates] = useState<Record<string, CoreProbeState>>({});
  const [expandedAdvanced, setExpandedAdvanced] = useState<Record<string, boolean>>({});
  const [customFpsUnlocked, setCustomFpsUnlocked] = useState<Record<string, boolean>>({});
  const probeControllersRef = useRef<Map<string, AbortController>>(new Map());
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    const controllers = probeControllersRef.current;
    return () => {
      mountedRef.current = false;
      for (const controller of controllers.values()) {
        controller.abort();
      }
      controllers.clear();
    };
  }, []);

  function updateCore(index: number, patch: Partial<CoreConfig>) {
    const currentCore = cores[index];
    if (!currentCore) {
      return;
    }
    const rowKey = String(draftRowKey(currentCore));
    if (typeof patch.token === "string" && patch.token.trim() && renamedCoreKeys[rowKey]) {
      setRenamedCoreKeys((prev) => {
        const next = { ...prev };
        delete next[rowKey];
        return next;
      });
    }
    onPatch({
      cores: cores.map((core, currentIndex) => currentIndex === index ? keepDraftRowKey(core, { ...core, ...patch }) : core),
    });
  }

  function commitCoreRename(index: number, nextRawId: string): { ok: true; unchanged: boolean } | { ok: false; error: string } {
    const currentCore = cores[index];
    if (!currentCore) {
      return { ok: false, error: "目标核心不存在" };
    }
    const result = renameCoreIdInDraft(draft, index, nextRawId);
    if (!result.ok) {
      return { ok: false, error: result.error };
    }
    if (result.unchanged) {
      return { ok: true, unchanged: true };
    }
    const rowKey = String(draftRowKey(currentCore));
    setRenamedCoreKeys((prev) => ({ ...prev, [rowKey]: true }));
    onPatch(result.patch);
    return { ok: true, unchanged: false };
  }

  function removeCore(index: number) {
    const target = cores[index];
    if (target) {
      const rowKey = String(draftRowKey(target));
      setRenamedCoreKeys((prev) => {
        if (!prev[rowKey]) return prev;
        const next = { ...prev };
        delete next[rowKey];
        return next;
      });
    }
    onPatch({ cores: cores.filter((_, currentIndex) => currentIndex !== index) });
  }

  function addCore() {
    const used = new Set(cores.map((core) => core.id));
    let nextId = "remote";
    let suffix = 1;
    while (used.has(nextId)) {
      suffix += 1;
      nextId = `remote${suffix}`;
    }
    onPatch({
      cores: [...cores, {
        id: nextId,
        name: nextId,
        token: generateCoreToken(),
        token_configured: false,
        token_fingerprint: "",
        paths: { ...paths },
        global_settings: { ...globalSettings },
        cpu_affinity_enabled: false,
        ops: defaultCoreOpsConfig(),
      }],
    });
  }

  function updateCoreOps(index: number, core: CoreConfig, opsPatch: Partial<CoreOpsConfig>) {
    const current = normalizeCoreOps(core.ops);
    updateCore(index, {
      ops: {
        ...current,
        ...opsPatch,
      },
    });
  }

  function updateCorePerf(index: number, core: CoreConfig, perfPatch: Partial<PerformanceModeConfig>) {
    const current = normalizeCoreOps(core.ops);
    updateCoreOps(index, core, {
      performance_mode: {
        ...current.performance_mode,
        ...perfPatch,
      },
    });
  }

  function updateCoreBootFlow(index: number, core: CoreConfig, bootFlowPatch: Partial<BootFlowConfig>) {
    const current = normalizeCoreOps(core.ops);
    updateCoreOps(index, core, {
      boot_flow: {
        ...current.boot_flow,
        ...bootFlowPatch,
      },
    });
  }

  async function runCoreProbe(core: CoreConfig) {
    const key = String(draftRowKey(core));
    const coreId = core.id.trim();
    if (!coreId) {
      setProbeStates((prev) => ({
        ...prev,
        [key]: { loading: false, result: null, error: "请先填写 Core ID 再校验工具包。" },
      }));
      return;
    }
    probeControllersRef.current.get(key)?.abort();
    const controller = new AbortController();
    probeControllersRef.current.set(key, controller);
    setProbeStates((prev) => ({
      ...prev,
      [key]: { loading: true, result: null, error: "" },
    }));
    try {
      const result = await probeOpsCore(coreId, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setProbeStates((prev) => ({
        ...prev,
        [key]: { loading: false, result, error: "" },
      }));
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setProbeStates((prev) => ({
        ...prev,
        [key]: { loading: false, result: null, error: formatOpsInspectError(err, "probe") },
      }));
    } finally {
      if (probeControllersRef.current.get(key) === controller) {
        probeControllersRef.current.delete(key);
      }
    }
  }

  return (
    <div className="settings-grid">
      <SettingCard
        title="远程核心与模拟器路径"
        action={(
          <button className="secondary-button" type="button" onClick={addCore}>
            <Plus size={16} aria-hidden="true" />新增核心
          </button>
        )}
      >
        <div className="settings-grid compact emulator-core-list">
          {cores.length > 0 ? cores.map((core, index) => {
            const rowKey = String(draftRowKey(core));
            const needsTokenAfterRename = Boolean(renamedCoreKeys[rowKey] && !core.token_configured && !(core.token ?? "").trim());
            const ops = normalizeCoreOps(core.ops);
            const perf = ops.performance_mode;
            const showAffinityWarning = shouldShowAffinityWarning({ global_settings: core.global_settings, ops });
            const showHiddenFpsHideWarning = shouldShowHiddenFpsRequiresHideWarning({ ops });
            const showSharedVmdkNonHeadlessWarning = shouldShowSharedSystemVmdkRequiresHeadlessWarning({ ops });
            const bootFlowWarnings = findBootFlowWarnings(ops);
            const launchModeWarning = bootFlowWarnings.find((item) => item.code === "headless_requires_perf_and_toolkit") ?? null;
            const flowComboWarnings = bootFlowWarnings.filter((item) => item.code !== "headless_requires_perf_and_toolkit");
            const hiddenFpsPreset: HiddenFpsPresetId = customFpsUnlocked[rowKey] ? "custom" : resolveHiddenFpsPreset(perf);
            const hiddenFpsErrors = validateHiddenFpsConfig(perf);
            const probeState = probeStates[rowKey];
            const advOpen = Boolean(expandedAdvanced[rowKey]);

            return (
              <article className="emulator-core-config" key={rowKey}>
                <header className="emulator-core-header">
                  <div>
                    <strong>{core.name || core.id || "未命名 core"}</strong>
                    <span>{core.id || "未填写 Core ID"}</span>
                  </div>
                  <button
                    className="icon-button danger"
                    type="button"
                    title="删除核心"
                    aria-label="删除核心"
                    onClick={() => removeCore(index)}
                  >
                    <Trash2 size={16} />
                  </button>
                </header>
                {needsTokenAfterRename && (
                  <div className="settings-memory-warning core-rename-token-hint" role="alert">
                    <AlertTriangle size={14} aria-hidden="true" />
                    <span>Core ID 已变更为「{core.id}」，原配置引用已迁移；请重新填写或生成该核心的 Token 后保存。</span>
                  </div>
                )}
                <div className="settings-form-grid three emulator-core-identity-grid">
                  <CoreIdRenameField coreId={core.id} onCommit={(nextRawId) => commitCoreRename(index, nextRawId)} />
                  <TextField label="名称" value={core.name} onChange={(value) => updateCore(index, { name: value })} />
                  <div className="core-token-control">
                    <TextField
                      label={core.token_configured ? "新 Token" : "Token"}
                      type="password"
                      value={core.token ?? ""}
                      placeholder={core.token_configured ? "留空表示不轮换" : "重命名或新建必填"}
                      onChange={(value) => updateCore(index, { token: value })}
                    />
                    <button
                      className="icon-button"
                      type="button"
                      title="生成新 Token"
                      aria-label="生成新 Token"
                      onClick={() => updateCore(index, { token: generateCoreToken() })}
                    >
                      <KeyRound size={16} />
                    </button>
                    {core.token_fingerprint && (
                      <span className="core-token-fingerprint" title="当前 Token 指纹">
                        {core.token_fingerprint}
                      </span>
                    )}
                  </div>
                </div>
                <CorePathsAndGlobalsFields emulator core={core} onChange={(patch) => updateCore(index, patch)} />

                <div className="emulator-toolkit-row">
                  <div className="emulator-toolkit-input">
                    <TextField
                      label="工具包目录（ops.toolkit_dir）"
                      value={ops.toolkit_dir}
                      placeholder="例如 D:\Tools\ld5_multibox_kit"
                      onChange={(value) => updateCoreOps(index, core, { toolkit_dir: value })}
                    />
                  </div>
                  <button
                    className="secondary-button emulator-probe-btn"
                    type="button"
                    disabled={Boolean(probeState?.loading)}
                    onClick={() => void runCoreProbe(core)}
                  >
                    <ShieldCheck size={15} aria-hidden="true" />
                    <span>{probeState?.loading ? "校验中..." : "校验可用性"}</span>
                  </button>
                </div>
                {probeState && (probeState.result || probeState.error) && (
                  <CoreProbeInlineResult state={probeState} />
                )}

                <div className="emulator-ops-block">
                  <LaunchModeSelector
                    nameKey={rowKey}
                    value={ops.launch_mode}
                    warning={launchModeWarning}
                    onChange={(mode) => updateCoreOps(index, core, {
                      launch_mode: mode,
                      hide_window_enabled: mode === "hidden",
                    })}
                  />

                  <div className="emulator-shared-vmdk-block">
                    <label className="sequence-toggle emulator-shared-vmdk-toggle">
                      <input
                        type="checkbox"
                        checked={ops.headless_shared_system_vmdk_enabled}
                        onChange={(event) => updateCoreOps(index, core, {
                          headless_shared_system_vmdk_enabled: event.target.checked,
                        })}
                      />
                      <span>
                        纯无头共享只读系统盘（<code className="mono">system.vmdk</code>）
                      </span>
                    </label>
                    <p className="emulator-memory-patrol-note">{HEADLESS_SHARED_SYSTEM_VMDK_HINT}</p>
                    {showSharedVmdkNonHeadlessWarning && (
                      <div className="emulator-affinity-warning" role="status">
                        <AlertTriangle size={15} aria-hidden="true" />
                        <span>{HEADLESS_SHARED_SYSTEM_VMDK_REQUIRES_HEADLESS_WARNING}</span>
                      </div>
                    )}
                  </div>

                  <div className="emulator-affinity-row">
                    <label className="sequence-toggle emulator-affinity-toggle">
                      <input
                        type="checkbox"
                        checked={Boolean(core.cpu_affinity_enabled)}
                        onChange={(event) => updateCore(index, { cpu_affinity_enabled: event.target.checked })}
                      />
                      <span>CPU 单核亲和性</span>
                    </label>
                    <label className="sequence-toggle emulator-affinity-toggle">
                      <input
                        type="checkbox"
                        checked={ops.graceful_shutdown_enabled}
                        onChange={(event) => updateCoreOps(index, core, { graceful_shutdown_enabled: event.target.checked })}
                      />
                      <span>优雅退场（停机前同步卸载磁盘）</span>
                    </label>
                    <label className="sequence-toggle emulator-affinity-toggle">
                      <input
                        type="checkbox"
                        checked={perf.enabled}
                        onChange={(event) => updateCorePerf(index, core, { enabled: event.target.checked })}
                      />
                      <span>性能优化模式（Vulkan v3 + 运行中调优）</span>
                    </label>
                    <label className="sequence-toggle emulator-affinity-toggle">
                      <input
                        type="checkbox"
                        checked={ops.vm_config_guard_enabled}
                        onChange={(event) => updateCoreOps(index, core, { vm_config_guard_enabled: event.target.checked })}
                      />
                      <span>启动前配置守护（严格模式）</span>
                    </label>
                    <label className="sequence-toggle emulator-affinity-toggle">
                      <input
                        type="checkbox"
                        checked={Boolean(ops.memory_pressure_patrol_enabled)}
                        onChange={(event) => updateCoreOps(index, core, { memory_pressure_patrol_enabled: event.target.checked })}
                      />
                      <span>巡检顺带内存压力预警</span>
                    </label>
                  </div>
                  <p className="emulator-memory-patrol-note">
                    在定时巡检末尾读取 /proc 与 dmesg LMK 增量。
                  </p>

                  {ops.vm_config_guard_enabled && (
                    <div className="emulator-guard-hint" role="note">
                      <ShieldCheck size={14} aria-hidden="true" />
                      <span>{VM_CONFIG_GUARD_STRICT_HINT}</span>
                    </div>
                  )}

                  {showAffinityWarning && (
                    <div className="emulator-affinity-warning" role="status">
                      <AlertTriangle size={15} aria-hidden="true" />
                      <span>{CPU_AFFINITY_HIGH_FPS_WARNING}</span>
                    </div>
                  )}

                  {showHiddenFpsHideWarning && !advOpen && (
                    <div className="emulator-affinity-warning" role="status">
                      <AlertTriangle size={15} aria-hidden="true" />
                      <span>{HIDDEN_FPS_REQUIRES_HIDE_WARNING}</span>
                    </div>
                  )}

                  <div className="emulator-advanced-wrap">
                    <button
                      className="emulator-advanced-toggle"
                      type="button"
                      aria-expanded={advOpen}
                      onClick={() => setExpandedAdvanced((prev) => ({ ...prev, [rowKey]: !prev[rowKey] }))}
                    >
                      {advOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                      <span>高级性能选项</span>
                    </button>
                    {advOpen && (
                      <div className="emulator-advanced-body">
                        <div className="emulator-advanced-grid">
                          <NumberField
                            label="维护并发上限（1–12）"
                            value={ops.maintenance_concurrency}
                            min={1}
                            max={12}
                            onChange={(value) => updateCoreOps(index, core, { maintenance_concurrency: value })}
                          />
                          <label className="field-line compact-field">
                            降采样格式
                            <select
                              value={perf.downsample_format}
                              onChange={(event) => updateCorePerf(index, core, {
                                downsample_format: event.target.value as DownsampleFormat,
                              })}
                            >
                              {DOWNSAMPLE_FORMAT_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>{option.label}</option>
                              ))}
                            </select>
                          </label>
                          <div className="emulator-field-with-hint">
                            <label className="field-line compact-field">
                              运行中亲和模式
                              <select
                                value={perf.affinity_mode}
                                onChange={(event) => updateCorePerf(index, core, {
                                  affinity_mode: event.target.value as AffinityMode,
                                })}
                              >
                                {AFFINITY_MODE_OPTIONS.map((option) => (
                                  <option key={option.value} value={option.value}>{option.label}</option>
                                ))}
                              </select>
                            </label>
                            <span className="emulator-field-hint">{AFFINITY_MODE_LIVE_SAVE_HINT}</span>
                          </div>
                          <label className="field-line compact-field">
                            隐藏态动态降帧
                            <select
                              value={hiddenFpsPreset}
                              onChange={(event) => {
                                const nextPreset = event.target.value as HiddenFpsPresetId;
                                const presetValues = applyHiddenFpsPreset(nextPreset);
                                if (presetValues) {
                                  setCustomFpsUnlocked((prev) => ({ ...prev, [rowKey]: false }));
                                  updateCorePerf(index, core, presetValues);
                                } else {
                                  setCustomFpsUnlocked((prev) => ({ ...prev, [rowKey]: true }));
                                }
                              }}
                            >
                              {HIDDEN_FPS_PRESET_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>{option.label}</option>
                              ))}
                            </select>
                          </label>
                        </div>

                        {hiddenFpsPreset === "custom" && (
                          <div className="emulator-hidden-fps-custom">
                            <div className="emulator-hidden-fps-grid">
                              <NumberField
                                label="活跃帧率（0–60）"
                                value={perf.hidden_active_fps}
                                min={0}
                                max={60}
                                onChange={(value) => updateCorePerf(index, core, { hidden_active_fps: value })}
                              />
                              <NumberField
                                label="静置帧率（0–60）"
                                value={perf.hidden_idle_fps}
                                min={0}
                                max={60}
                                onChange={(value) => updateCorePerf(index, core, { hidden_idle_fps: value })}
                              />
                              <NumberField
                                label="静置延时（0–60000 ms）"
                                value={perf.hidden_idle_delay_ms}
                                min={0}
                                max={60000}
                                onChange={(value) => updateCorePerf(index, core, { hidden_idle_delay_ms: value })}
                              />
                            </div>
                            {hiddenFpsErrors.length > 0 && (
                              <div className="emulator-inline-validation" role="alert">
                                <AlertTriangle size={14} aria-hidden="true" />
                                <span>{hiddenFpsErrors[0]}</span>
                              </div>
                            )}
                          </div>
                        )}

                        {showHiddenFpsHideWarning && (
                          <div className="emulator-affinity-warning" role="status">
                            <AlertTriangle size={15} aria-hidden="true" />
                            <span>{HIDDEN_FPS_REQUIRES_HIDE_WARNING}</span>
                          </div>
                        )}

                        <div className="emulator-advanced-toggles">
                          <label className="sequence-toggle">
                            <input
                              type="checkbox"
                              checked={perf.etc_to_bc}
                              onChange={(event) => updateCorePerf(index, core, { etc_to_bc: event.target.checked })}
                            />
                            <span>ETC 转 BC 纹理</span>
                          </label>
                          <label className="sequence-toggle">
                            <input
                              type="checkbox"
                              checked={perf.skip_minimized_present}
                              onChange={(event) => updateCorePerf(index, core, { skip_minimized_present: event.target.checked })}
                            />
                            <span>最小化跳过 Present</span>
                          </label>
                          <label className="sequence-toggle">
                            <input
                              type="checkbox"
                              checked={perf.tune_running}
                              onChange={(event) => updateCorePerf(index, core, { tune_running: event.target.checked })}
                            />
                            <span>运行中异步调优</span>
                          </label>
                          <label className="sequence-toggle">
                            <input
                              type="checkbox"
                              checked={perf.allow_third_party_layers}
                              onChange={(event) => updateCorePerf(index, core, { allow_third_party_layers: event.target.checked })}
                            />
                            <span>允许第三方 Vulkan 层</span>
                          </label>
                        </div>
                      </div>
                    )}
                  </div>

                  <BootFlowEditor
                    nameKey={rowKey}
                    bootFlow={ops.boot_flow}
                    warnings={flowComboWarnings}
                    regionKeys={regionKeys}
                    hashKeys={hashKeys}
                    onChange={(patch) => updateCoreBootFlow(index, core, patch)}
                    onOpenRecognitionSubTab={onOpenRecognitionSubTab}
                  />

                  <RuntimeDetectionModeSelector
                    nameKey={rowKey}
                    value={ops.runtime_detection_mode}
                    bootFlowMode={ops.boot_flow.mode}
                    executorPackage={ops.boot_flow.executor_package}
                    onChangeMode={(mode) => updateCoreOps(index, core, { runtime_detection_mode: mode })}
                    onChangeExecutorPackage={(pkg) => updateCoreBootFlow(index, core, { executor_package: pkg })}
                  />
                </div>
              </article>
            );
          }) : <div className="empty-inline">当前没有远程核心配置</div>}
        </div>
      </SettingCard>
      <SettingCard title="默认路径模板">
        <p className="emulator-template-note" role="note">
          仅作新增核心默认模板及旧顶层兼容字段，不会覆盖上方各核心已单独保存的路径。
        </p>
        <div className="settings-form-grid two emulator-template-path-grid">
          {PATH_FIELDS.map((field) => (
            <div
              className={`emulator-path-field${field.key === "temp_screenshots" ? " wide" : ""}`}
              key={field.key}
            >
              <TextField label={field.label} value={paths[field.key]} onChange={(value) => onPatch({ paths: { ...paths, [field.key]: value } })} />
            </div>
          ))}
        </div>
      </SettingCard>
      <SettingCard title="默认全局模拟器设置">
        <p className="emulator-template-note" role="note">
          仅作新增核心默认模板及旧顶层兼容字段，不会覆盖上方各核心已单独保存的 FPS 与开关。
        </p>
        <GlobalEmulatorFields
          className="settings-form-grid four emulator-bool-grid emulator-runtime-grid emulator-default-runtime-grid"
          settings={globalSettings}
          onChange={(nextGlobal) => onPatch({ global_settings: nextGlobal })}
        />
      </SettingCard>
    </div>
  );
}

export function ConsoleSettingsSection({
  consoleSettings,
  onChange,
}: {
  consoleSettings: AppSettingsConfig["console"];
  onChange: (settings: AppSettingsConfig["console"]) => void;
}) {
  return (
    <div className="settings-grid">
      <SettingCard title="账号与轮询">
        <div className="settings-form-grid two">
          <TextField label="用户名" value={consoleSettings.auth_username} onChange={(value) => onChange({ ...consoleSettings, auth_username: value })} />
          <TextField label="新密码" type="password" value={consoleSettings.auth_password ?? ""} placeholder="留空表示不修改" onChange={(value) => onChange({ ...consoleSettings, auth_password: value })} />
          <NumberField label="前端轮询间隔（秒）" value={consoleSettings.poll_interval_seconds} min={1} onChange={(value) => onChange({ ...consoleSettings, poll_interval_seconds: value })} />
          <NumberField label="截图缓存（秒）" value={consoleSettings.screenshot_cache_seconds} min={0} onChange={(value) => onChange({ ...consoleSettings, screenshot_cache_seconds: value })} />
        </div>
      </SettingCard>
      <SettingCard title="预览图片档位">
        <div className="settings-form-grid two">
          <NumberField label="大图最长边（0 为原尺寸）" value={consoleSettings.preview_large_max_edge ?? 0} min={0} onChange={(value) => onChange({ ...consoleSettings, preview_large_max_edge: value })} />
          <NumberField label="大图 JPG 质量" value={consoleSettings.preview_jpeg_quality ?? 80} min={1} max={100} onChange={(value) => onChange({ ...consoleSettings, preview_jpeg_quality: value })} />
          <NumberField label="缩略图最长边（像素）" value={consoleSettings.preview_thumbnail_max_edge ?? 142} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_thumbnail_max_edge: value })} />
          <NumberField label="缩略图 JPG 质量" value={consoleSettings.preview_thumbnail_jpeg_quality ?? 52} min={1} max={100} onChange={(value) => onChange({ ...consoleSettings, preview_thumbnail_jpeg_quality: value })} />
          <NumberField label="直播图最长边（像素）" value={consoleSettings.preview_live_max_edge ?? 480} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_live_max_edge: value })} />
          <NumberField label="直播图 JPG 质量" value={consoleSettings.preview_live_jpeg_quality ?? 65} min={1} max={100} onChange={(value) => onChange({ ...consoleSettings, preview_live_jpeg_quality: value })} />
          <label className="field-line compact-field console-compression-field">
            所有预览图压缩位置
            <select value={consoleSettings.preview_compression_mode ?? "core"} onChange={(event) => onChange({ ...consoleSettings, preview_compression_mode: event.target.value })}>
              <option value="core">Core 端压缩 JPG 后上传</option>
              <option value="backend">Core 直传 PNG，后端压缩 JPG</option>
            </select>
          </label>
        </div>
      </SettingCard>
      <SettingCard title="预览调度与保留">
        <div className="settings-form-grid two">
          <NumberField label="有页面预览间隔（秒）" value={consoleSettings.preview_active_interval_seconds ?? 30} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_active_interval_seconds: value })} />
          <NumberField label="无人预览间隔（秒）" value={consoleSettings.preview_inactive_interval_seconds ?? 3600} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_inactive_interval_seconds: value })} />
          <NumberField label="预览请求间隔（秒）" value={consoleSettings.preview_request_spacing_seconds ?? 1} min={0} onChange={(value) => onChange({ ...consoleSettings, preview_request_spacing_seconds: value })} />
          <NumberField label="历史预览保留张数" value={consoleSettings.preview_history_limit ?? 360} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_history_limit: value })} />
          <NumberField label="历史事件预览截图保留天数" value={consoleSettings.preview_event_retention_days ?? 7} min={1} onChange={(value) => onChange({ ...consoleSettings, preview_event_retention_days: value })} />
          <NumberField label="时间线事件保留天数" value={consoleSettings.timeline_event_retention_days ?? 7} min={1} onChange={(value) => onChange({ ...consoleSettings, timeline_event_retention_days: value })} />
        </div>
      </SettingCard>
      <SettingCard title="脚本执行日志留档">
        <div className="script-trace-settings-limits">
          <div className="settings-form-grid two">
            <div className="emulator-field-with-hint">
              <NumberField
                label="单份自动留档上限（KB）"
                value={consoleSettings.script_trace_capture_max_kb ?? 1024}
                min={64}
                max={4096}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_capture_max_kb: value })}
              />
              <span className="emulator-field-hint tabular-nums">
                默认 1024 KB，范围 64–4096 KB
              </span>
            </div>
            <div className="emulator-field-with-hint">
              <NumberField
                label="实时抓取上限（KB）"
                value={consoleSettings.script_trace_live_max_kb ?? 1024}
                min={64}
                max={4096}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_live_max_kb: value })}
              />
              <span className="emulator-field-hint tabular-nums">
                默认 1024 KB，范围 64–4096 KB
              </span>
            </div>
          </div>
        </div>
        <div className="script-trace-settings-groups">
          <div className={`script-trace-settings-group ${(consoleSettings.script_trace_abnormal_enabled ?? true) ? "" : "is-muted"}`.trim()}>
            <div className="script-trace-settings-head">
              <span className="script-trace-group-title">
                <span className="sq orange" aria-hidden="true" />
                <span>异常 / 卡死留档</span>
              </span>
              <label className="sequence-toggle">
                <input
                  type="checkbox"
                  checked={consoleSettings.script_trace_abnormal_enabled ?? true}
                  onChange={(event) => onChange({ ...consoleSettings, script_trace_abnormal_enabled: event.target.checked })}
                />
                <span>启用</span>
              </label>
            </div>
            <div className="settings-form-grid two">
              <NumberField
                label="保留天数"
                value={consoleSettings.script_trace_abnormal_retention_days ?? 7}
                min={1}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_abnormal_retention_days: value })}
              />
              <NumberField
                label="最大占用体积（MB）"
                value={consoleSettings.script_trace_abnormal_max_mb ?? 200}
                min={1}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_abnormal_max_mb: value })}
              />
            </div>
          </div>
          <div className={`script-trace-settings-group ${(consoleSettings.script_trace_completed_enabled ?? true) ? "" : "is-muted"}`.trim()}>
            <div className="script-trace-settings-head">
              <span className="script-trace-group-title">
                <span className="sq green" aria-hidden="true" />
                <span>正常跑完留档</span>
              </span>
              <label className="sequence-toggle">
                <input
                  type="checkbox"
                  checked={consoleSettings.script_trace_completed_enabled ?? true}
                  onChange={(event) => onChange({ ...consoleSettings, script_trace_completed_enabled: event.target.checked })}
                />
                <span>启用</span>
              </label>
            </div>
            <div className="settings-form-grid two">
              <NumberField
                label="滚动保留天数"
                value={consoleSettings.script_trace_completed_retention_days ?? 3}
                min={1}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_completed_retention_days: value })}
              />
              <NumberField
                label="最大占用体积（MB）"
                value={consoleSettings.script_trace_completed_max_mb ?? 100}
                min={1}
                onChange={(value) => onChange({ ...consoleSettings, script_trace_completed_max_mb: value })}
              />
            </div>
          </div>
        </div>
      </SettingCard>
      <SettingCard title="控制台服务">
        <div className="settings-form-grid two">
          <TextField label="metrics_db" value={consoleSettings.metrics_db} onChange={(value) => onChange({ ...consoleSettings, metrics_db: value })} />
          <TextField label="frontend_dist" value={consoleSettings.frontend_dist} onChange={(value) => onChange({ ...consoleSettings, frontend_dist: value })} />
        </div>
        <TextAreaField
          label="CORS 来源"
          value={consoleSettings.cors_origins.join("\n")}
          placeholder="每行一个来源"
          onChange={(value) => onChange({ ...consoleSettings, cors_origins: value.split(/\r?\n|,/).map((item) => item.trim()).filter(Boolean) })}
        />
      </SettingCard>
      <SettingCard title="自动重启">
        <div className="console-auto-restart-toggles">
          <label className="sequence-toggle">
            <input type="checkbox" checked={Boolean(consoleSettings.backend_auto_restart_enabled)} onChange={(event) => onChange({ ...consoleSettings, backend_auto_restart_enabled: event.target.checked })} />
            <span>后端自动重启</span>
          </label>
          <label className="sequence-toggle">
            <input type="checkbox" checked={Boolean(consoleSettings.core_auto_restart_enabled)} onChange={(event) => onChange({ ...consoleSettings, core_auto_restart_enabled: event.target.checked })} />
            <span>核心自动重启</span>
          </label>
          <label className="sequence-toggle">
            <input
              type="checkbox"
              checked={Boolean(consoleSettings.task_center_auto_run_on_backend_startup)}
              onChange={(event) => onChange({ ...consoleSettings, task_center_auto_run_on_backend_startup: event.target.checked })}
            />
            <span>后端启动时自动运行任务中心</span>
          </label>
        </div>
        <div className="console-auto-restart-debounce">
          <NumberField label="防抖秒数" value={consoleSettings.auto_restart_debounce_seconds ?? 5} min={1} onChange={(value) => onChange({ ...consoleSettings, auto_restart_debounce_seconds: value })} />
        </div>
      </SettingCard>
    </div>
  );
}
