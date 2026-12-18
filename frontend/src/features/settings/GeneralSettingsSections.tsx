import React from "react";
import { KeyRound, Plus, Trash2 } from "lucide-react";
import type { AppSettingsConfig, CoreConfig } from "../../types";
import {
  NumberField,
  SettingCard,
  TextAreaField,
  TextField,
} from "../shared/ui";
import { cascadeCoreIdToNodes } from "./nodeConfigUtils";
import { PATH_FIELDS } from "./constants";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import { generateCoreToken, RUNTIME_FIELDS } from "./logic";

export function CommonSettingsSection({
  draft,
  onPatch,
}: {
  draft: AppSettingsConfig;
  onPatch: (patch: Partial<AppSettingsConfig>) => void;
}) {
  const cores = draft.cores ?? [];

  function updateCore(index: number, patch: Partial<CoreConfig>) {
    const currentCore = cores[index];
    if (!currentCore) {
      return;
    }
    const nextPatch: Partial<AppSettingsConfig> = {
      cores: cores.map((core, currentIndex) => currentIndex === index ? keepDraftRowKey(core, { ...core, ...patch }) : core),
    };
    if ("id" in patch && patch.id !== currentCore.id) {
      nextPatch.nodes = cascadeCoreIdToNodes(draft.nodes, currentCore.id, patch.id ?? "");
      if (draft.proxy?.cores && Object.prototype.hasOwnProperty.call(draft.proxy.cores, currentCore.id)) {
        const nextId = (patch.id ?? "").trim();
        const nextProxyCores = { ...draft.proxy.cores };
        const moved = nextProxyCores[currentCore.id];
        delete nextProxyCores[currentCore.id];
        if (nextId && !Object.prototype.hasOwnProperty.call(nextProxyCores, nextId)) {
          nextProxyCores[nextId] = moved;
        }
        nextPatch.proxy = { ...draft.proxy, cores: nextProxyCores };
      }
    }
    onPatch(nextPatch);
  }

  function removeCore(index: number) {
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
        paths: { ...draft.paths },
        global_settings: { ...draft.global_settings },
        cpu_affinity_enabled: false,
      }],
    });
  }

  return (
    <div className="settings-grid compact">
      <div className="settings-card-grid">
        <SettingCard title="并发与截图">
          <NumberField
            label="最大同时运行节点"
            value={draft.runtime.max_running_nodes}
            min={1}
            onChange={(value) => onPatch({ runtime: { ...draft.runtime, max_running_nodes: value } })}
          />
          <NumberField
            label="截图间隔（秒）"
            value={draft.runtime.screenshot_interval_seconds}
            min={1}
            onChange={(value) => onPatch({ runtime: { ...draft.runtime, screenshot_interval_seconds: value } })}
          />
          <NumberField
            label="最小截图大小（字节）"
            value={draft.runtime.min_screenshot_bytes}
            min={0}
            onChange={(value) => onPatch({ runtime: { ...draft.runtime, min_screenshot_bytes: value } })}
          />
        </SettingCard>
        <SettingCard title="完成与冷却">
          <NumberField
            label="成功冷却（分钟）"
            value={draft.runtime.cooldown_minutes}
            min={0}
            onChange={(value) => onPatch({ runtime: { ...draft.runtime, cooldown_minutes: value } })}
          />
        </SettingCard>
      </div>
      <SettingCard title="控制台登录">
        <TextField
          label="用户名"
          value={draft.console.auth_username}
          onChange={(value) => onPatch({ console: { ...draft.console, auth_username: value } })}
        />
        <TextField
          label="新密码"
          type="password"
          value={draft.console.auth_password ?? ""}
          placeholder="留空表示不修改"
          onChange={(value) => onPatch({ console: { ...draft.console, auth_password: value } })}
        />
      </SettingCard>
      <SettingCard title="远程核心">
        <div className="settings-toolbar">
          <button className="secondary-button" type="button" onClick={addCore}>
            <Plus size={16} />新增核心
          </button>
        </div>
        <div className="settings-grid compact">
          {cores.length > 0 ? cores.map((core, index) => (
            <article className="config-card" key={draftRowKey(core)}>
              <div className="config-card-header">
                <div>
                  <strong>{core.id || "未命名 core"}</strong>
                  <span>{core.name || "未填写名称"}</span>
                </div>
                <button className="icon-button danger" type="button" title="删除核心" onClick={() => removeCore(index)}>
                  <Trash2 size={16} />
                </button>
              </div>
              <div className="settings-form-grid three">
                <TextField label="Core ID" value={core.id} onChange={(value) => updateCore(index, { id: value.trim() })} />
                <TextField label="名称" value={core.name} onChange={(value) => updateCore(index, { name: value })} />
                <div className="core-token-control">
                  <TextField
                    label={core.token_configured ? "新 Token" : "Token"}
                    type="password"
                    value={core.token ?? ""}
                    placeholder={core.token_configured ? "留空表示不轮换" : undefined}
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
              <CorePathsAndGlobalsFields core={core} onChange={(patch) => updateCore(index, patch)} />
            </article>
          )) : <div className="empty-inline">当前没有远程核心配置</div>}
        </div>
      </SettingCard>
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
      <div className={`settings-form-grid four${emulator ? " emulator-runtime-grid" : ""}`}>
        <NumberField label="FPS" value={core.global_settings.fps} min={1} onChange={(value) => onChange({ global_settings: { ...core.global_settings, fps: value } })} />
        <NumberField label="静音 0/1" value={core.global_settings.audio} min={0} max={1} onChange={(value) => onChange({ global_settings: { ...core.global_settings, audio: value } })} />
        <NumberField label="Fastplay 0/1" value={core.global_settings.fastplay} min={0} max={1} onChange={(value) => onChange({ global_settings: { ...core.global_settings, fastplay: value } })} />
        <NumberField label="Cleanmode 0/1" value={core.global_settings.cleanmode} min={0} max={1} onChange={(value) => onChange({ global_settings: { ...core.global_settings, cleanmode: value } })} />
      </div>
    </>
  );
}

export function RuntimeSettingsSection({
  runtime,
  onChange,
}: {
  runtime: AppSettingsConfig["runtime"];
  onChange: (runtime: AppSettingsConfig["runtime"]) => void;
}) {
  const fieldByKey = Object.fromEntries(RUNTIME_FIELDS.map((field) => [field.key, field])) as Record<
    keyof AppSettingsConfig["runtime"],
    { key: keyof AppSettingsConfig["runtime"]; label: string; min: number }
  >;
  const loopFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "max_running_nodes",
    "screenshot_interval_seconds",
    "loop_interval_seconds",
    "idle_reset_sleep_seconds",
    "adb_restart_sleep_seconds",
  ];
  const patchFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "patch_death_extra_minutes",
    "cooldown_minutes",
  ];
  const randomFields: Array<keyof AppSettingsConfig["runtime"]> = [
    "random_sleep_base_seconds",
    "random_sleep_extra_seconds",
    "min_screenshot_bytes",
  ];

  function renderField(key: keyof AppSettingsConfig["runtime"]) {
    const field = fieldByKey[key];
    return (
      <NumberField
        key={field.key}
        label={field.label}
        value={runtime[field.key]}
        min={field.min}
        onChange={(value) => onChange({ ...runtime, [field.key]: value })}
      />
    );
  }

  return (
    <div className="settings-grid">
      <SettingCard title="循环与调度频率">
        <div className="settings-form-grid">
          {loopFields.map(renderField)}
        </div>
      </SettingCard>
      <SettingCard title="补丁与冷却">
        <div className="settings-form-grid">
          {patchFields.map(renderField)}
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

export function EmulatorSettingsSection({
  paths,
  globalSettings,
  cores,
  onPathsChange,
  onGlobalChange,
  onCoresChange,
}: {
  paths: AppSettingsConfig["paths"];
  globalSettings: AppSettingsConfig["global_settings"];
  cores: AppSettingsConfig["cores"];
  onPathsChange: (paths: AppSettingsConfig["paths"]) => void;
  onGlobalChange: (settings: AppSettingsConfig["global_settings"]) => void;
  onCoresChange: (cores: AppSettingsConfig["cores"]) => void;
}) {
  function updateCore(index: number, patch: Partial<CoreConfig>) {
    onCoresChange(cores.map((core, currentIndex) => currentIndex === index ? keepDraftRowKey(core, { ...core, ...patch }) : core));
  }

  return (
    <div className="settings-grid">
      <SettingCard title="核心运行命令路径">
        <div className="settings-grid compact emulator-core-list">
          {cores.length > 0 ? cores.map((core, index) => (
            <article className="emulator-core-config" key={draftRowKey(core)}>
              <header className="emulator-core-header">
                <div>
                  <strong>{core.name || core.id || "未命名 core"}</strong>
                  <span>{core.id || "未填写 Core ID"}</span>
                </div>
              </header>
              <CorePathsAndGlobalsFields emulator core={core} onChange={(patch) => updateCore(index, patch)} />
              <div className="emulator-affinity-row">
                <label className="sequence-toggle emulator-affinity-toggle">
                  <input
                    type="checkbox"
                    checked={Boolean(core.cpu_affinity_enabled)}
                    onChange={(event) => updateCore(index, { cpu_affinity_enabled: event.target.checked })}
                  />
                  <span>CPU 单核亲和性</span>
                </label>
              </div>
            </article>
          )) : <div className="empty-inline">当前没有远程核心配置</div>}
        </div>
      </SettingCard>
      <SettingCard title="默认路径模板">
        <div className="settings-form-grid two emulator-template-path-grid">
          {PATH_FIELDS.map((field) => (
            <div
              className={`emulator-path-field${field.key === "temp_screenshots" ? " wide" : ""}`}
              key={field.key}
            >
              <TextField label={field.label} value={paths[field.key]} onChange={(value) => onPathsChange({ ...paths, [field.key]: value })} />
            </div>
          ))}
        </div>
      </SettingCard>
      <SettingCard title="默认全局模拟器设置">
        <div className="settings-form-grid four emulator-runtime-grid emulator-default-runtime-grid">
          <NumberField label="FPS" value={globalSettings.fps} min={1} onChange={(value) => onGlobalChange({ ...globalSettings, fps: value })} />
          <NumberField label="静音 0/1" value={globalSettings.audio} min={0} max={1} onChange={(value) => onGlobalChange({ ...globalSettings, audio: value })} />
          <NumberField label="Fastplay 0/1" value={globalSettings.fastplay} min={0} max={1} onChange={(value) => onGlobalChange({ ...globalSettings, fastplay: value })} />
          <NumberField label="Cleanmode 0/1" value={globalSettings.cleanmode} min={0} max={1} onChange={(value) => onGlobalChange({ ...globalSettings, cleanmode: value })} />
        </div>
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
          <label className="field-line compact-field">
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
        <div className="settings-form-grid two">
          <label className="sequence-toggle">
            <input type="checkbox" checked={Boolean(consoleSettings.backend_auto_restart_enabled)} onChange={(event) => onChange({ ...consoleSettings, backend_auto_restart_enabled: event.target.checked })} />
            后端自动重启
          </label>
          <label className="sequence-toggle">
            <input type="checkbox" checked={Boolean(consoleSettings.core_auto_restart_enabled)} onChange={(event) => onChange({ ...consoleSettings, core_auto_restart_enabled: event.target.checked })} />
            核心自动重启
          </label>
          <label className="sequence-toggle">
            <input
              type="checkbox"
              checked={Boolean(consoleSettings.task_center_auto_run_on_backend_startup)}
              onChange={(event) => onChange({ ...consoleSettings, task_center_auto_run_on_backend_startup: event.target.checked })}
            />
            后端启动时自动运行任务中心
          </label>
          <NumberField label="防抖秒数" value={consoleSettings.auto_restart_debounce_seconds ?? 5} min={1} onChange={(value) => onChange({ ...consoleSettings, auto_restart_debounce_seconds: value })} />
        </div>
      </SettingCard>
    </div>
  );
}
