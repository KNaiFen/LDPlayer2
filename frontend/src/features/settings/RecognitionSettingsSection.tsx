import React from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import type {
  AppSettingsConfig,
  CoreConfig,
  ScreenshotDetectionAction,
  ScreenshotDetectionCondition,
  ScreenshotDetectionRule,
} from "../../types";
import {
  NumberField,
  OptionalNumberField,
  SettingCard,
  TextField,
} from "../shared/ui";
import {
  collectRecognitionReferences,
  DETECTION_ACTIONS,
  uniqueId,
} from "./logic";
import type { RecognitionSettingsTab } from "./constants";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import { TokenListField } from "./TokenListField";

export function RecognitionSettingsSection({
  hashList,
  clickTargets,
  detection,
  cores = [],
  activeTab,
  onTabChange,
  onHashChange,
  onTargetsChange,
  onDetectionChange,
  onError,
}: {
  hashList: Record<string, string>;
  clickTargets: Record<string, number[]>;
  detection: AppSettingsConfig["screenshot_detection"];
  cores?: CoreConfig[];
  activeTab: RecognitionSettingsTab;
  onTabChange: (tab: RecognitionSettingsTab) => void;
  onHashChange: (hashList: Record<string, string>) => void;
  onTargetsChange: (clickTargets: Record<string, number[]>) => void;
  onDetectionChange: (detection: AppSettingsConfig["screenshot_detection"]) => void;
  onError: (message: string) => void;
}) {
  const references = collectRecognitionReferences(detection, cores);

  return (
    <div className="settings-grid">
      <div className="settings-subtabs">
        <button className={activeTab === "rules" ? "active" : ""} type="button" onClick={() => onTabChange("rules")}>规则</button>
        <button className={activeTab === "regions" ? "active" : ""} type="button" onClick={() => onTabChange("regions")}>区域</button>
        <button className={activeTab === "hashes" ? "active" : ""} type="button" onClick={() => onTabChange("hashes")}>Hash</button>
        <button className={activeTab === "targets" ? "active" : ""} type="button" onClick={() => onTabChange("targets")}>点击坐标</button>
      </div>
      {activeTab === "rules" && (
        <DetectionRulesEditor
          detection={detection}
          hashList={hashList}
          clickTargets={clickTargets}
          onChange={onDetectionChange}
        />
      )}
      {activeTab === "regions" && (
        <DetectionRegionsEditor
          detection={detection}
          references={references.regions}
          onChange={onDetectionChange}
          onError={onError}
        />
      )}
      {activeTab === "hashes" && (
        <DetectionHashEditor
          hashList={hashList}
          references={references.hashes}
          onChange={onHashChange}
          onError={onError}
        />
      )}
      {activeTab === "targets" && (
        <DetectionTargetsEditor
          clickTargets={clickTargets}
          references={references.click_targets}
          onChange={onTargetsChange}
          onError={onError}
        />
      )}
    </div>
  );
}

function DetectionRulesEditor({
  detection,
  hashList,
  clickTargets,
  onChange,
}: {
  detection: AppSettingsConfig["screenshot_detection"];
  hashList: Record<string, string>;
  clickTargets: Record<string, number[]>;
  onChange: (detection: AppSettingsConfig["screenshot_detection"]) => void;
}) {
  const regionIds = Object.keys(detection.regions);
  const hashIds = Object.keys(hashList);
  const targetIds = Object.keys(clickTargets);

  function updateRule(index: number, patch: Partial<ScreenshotDetectionRule>) {
    onChange({
      ...detection,
      rules: detection.rules.map((rule, itemIndex) => itemIndex === index ? keepDraftRowKey(rule, { ...rule, ...patch }) : rule),
    });
  }

  function addRule() {
    const id = uniqueId("custom_rule", detection.rules.map((rule) => rule.id));
    const defaultCondition: ScreenshotDetectionCondition = {
      type: "hash_match",
      image: "now",
      region: regionIds[0] ?? "",
      hashes: hashIds.slice(0, 1),
      max_distance: 2,
    };
    onChange({
      ...detection,
      rules: [
        ...detection.rules,
        {
          id,
          enabled: true,
          conditions: [defaultCondition],
          action: { type: "ignore" },
          stop_on_match: true,
        },
      ],
    });
  }

  function deleteRule(index: number) {
    onChange({ ...detection, rules: detection.rules.filter((_, itemIndex) => itemIndex !== index) });
  }

  function moveRule(index: number, direction: -1 | 1) {
    const nextIndex = index + direction;
    if (nextIndex < 0 || nextIndex >= detection.rules.length) {
      return;
    }
    const rules = [...detection.rules];
    [rules[index], rules[nextIndex]] = [rules[nextIndex], rules[index]];
    onChange({ ...detection, rules });
  }

  return (
    <div className="settings-grid">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" onClick={addRule}><Plus size={16} />新增规则</button>
      </div>
      {detection.rules.map((rule, index) => (
        <article className="config-card detection-rule-card" key={draftRowKey(rule)}>
          <div className="config-card-header">
            <div>
              <strong>{rule.id}</strong>
              <span>{rule.enabled ? "启用" : "停用"} · {rule.conditions.length} 条条件 · {detectionActionText(rule.action)}</span>
            </div>
            <div className="rule-button-row">
              <button className="icon-button" type="button" title="上移" disabled={index === 0} onClick={() => moveRule(index, -1)}><ArrowUp size={16} /></button>
              <button className="icon-button" type="button" title="下移" disabled={index === detection.rules.length - 1} onClick={() => moveRule(index, 1)}><ArrowDown size={16} /></button>
              <button className="icon-button" type="button" title="删除规则" onClick={() => deleteRule(index)}><Trash2 size={16} /></button>
            </div>
          </div>
          <div className="settings-form-grid two">
            <TextField label="规则 id" value={rule.id} onChange={(value) => updateRule(index, { id: value.trim() })} />
            <label className="field-line compact-field">
              动作
              <select value={rule.action.type} onChange={(event) => updateRule(index, { action: defaultDetectionAction(event.target.value, targetIds) })}>
                {DETECTION_ACTIONS.map((action) => <option key={action} value={action}>{detectionActionLabel(action)}</option>)}
              </select>
            </label>
            {rule.action.type === "click" && (
              <label className="field-line compact-field">
                点击目标
                <select value={rule.action.target ?? ""} onChange={(event) => updateRule(index, { action: { ...rule.action, target: event.target.value } })}>
                  <option value="">请选择</option>
                  {targetIds.map((target) => <option key={target} value={target}>{target}</option>)}
                </select>
              </label>
            )}
            {rule.action.type === "warn" && (
              <NumberField label="警告次数" value={rule.action.amount ?? 2} min={1} onChange={(value) => updateRule(index, { action: { ...rule.action, amount: value } })} />
            )}
            <label className="sequence-toggle">
              <input type="checkbox" checked={rule.enabled} onChange={(event) => updateRule(index, { enabled: event.target.checked })} />
              <span>启用规则</span>
            </label>
            <label className="sequence-toggle">
              <input type="checkbox" checked={rule.stop_on_match} onChange={(event) => updateRule(index, { stop_on_match: event.target.checked })} />
              <span>命中后停止</span>
            </label>
          </div>
          <DetectionConditionsEditor rule={rule} regionIds={regionIds} hashIds={hashIds} onChange={(conditions) => updateRule(index, { conditions })} />
        </article>
      ))}
    </div>
  );
}

function DetectionConditionsEditor({
  rule,
  regionIds,
  hashIds,
  onChange,
}: {
  rule: ScreenshotDetectionRule;
  regionIds: string[];
  hashIds: string[];
  onChange: (conditions: ScreenshotDetectionCondition[]) => void;
}) {
  function updateCondition(index: number, patch: Partial<ScreenshotDetectionCondition>) {
    onChange(rule.conditions.map((condition, itemIndex) => itemIndex === index ? keepDraftRowKey(condition, { ...condition, ...patch }) : condition));
  }

  function setConditionType(index: number, type: string) {
    if (type === "image_distance") {
      updateCondition(index, { type, image: undefined, hashes: undefined, max_distance: 6, min_distance: undefined, region: regionIds[0] ?? "" });
      return;
    }
    updateCondition(index, { type: "hash_match", image: "now", hashes: hashIds.slice(0, 1), max_distance: 2, min_distance: undefined, region: regionIds[0] ?? "" });
  }

  function addHashCondition() {
    onChange([...rule.conditions, { type: "hash_match", image: "now", region: regionIds[0] ?? "", hashes: hashIds.slice(0, 1), max_distance: 2 }]);
  }

  function addDistanceCondition() {
    onChange([...rule.conditions, { type: "image_distance", region: regionIds[0] ?? "", max_distance: 6 }]);
  }

  return (
    <div className="condition-list">
      <div className="config-card-header compact">
        <span>命中条件</span>
        <div className="rule-button-row">
          <button className="secondary-button" type="button" onClick={addHashCondition}><Plus size={16} />Hash</button>
          <button className="secondary-button" type="button" onClick={addDistanceCondition}><Plus size={16} />距离</button>
        </div>
      </div>
      {rule.conditions.map((condition, index) => (
        <div
          className={`condition-row ${condition.type === "hash_match" ? "is-hash-match" : "is-image-distance"}`}
          key={draftRowKey(condition)}
        >
          <label className="field-line compact-field">
            类型
            <select value={condition.type} onChange={(event) => setConditionType(index, event.target.value)}>
              <option value="hash_match">hash_match</option>
              <option value="image_distance">image_distance</option>
            </select>
          </label>
          {condition.type === "hash_match" && (
            <label className="field-line compact-field">
              图片
              <select value={condition.image ?? "now"} onChange={(event) => updateCondition(index, { image: event.target.value })}>
                <option value="now">now</option>
                <option value="before">before</option>
              </select>
            </label>
          )}
          <label className="field-line compact-field">
            区域
            <select value={condition.region} onChange={(event) => updateCondition(index, { region: event.target.value })}>
              <option value="">请选择</option>
              {regionIds.map((region) => <option key={region} value={region}>{region}</option>)}
            </select>
          </label>
          {condition.type === "hash_match" && (
            <TokenListField
              label="Hash key"
              values={condition.hashes ?? []}
              separator=","
              rows={1}
              placeholder={hashIds.slice(0, 3).join(",")}
              onChange={(hashes) => updateCondition(index, { hashes })}
            />
          )}
          <OptionalNumberField label="最小距离" value={condition.min_distance} min={0} onChange={(value) => updateCondition(index, { min_distance: value })} />
          <OptionalNumberField label="最大距离" value={condition.max_distance} min={0} onChange={(value) => updateCondition(index, { max_distance: value })} />
          <button className="icon-button" type="button" title="删除条件" onClick={() => onChange(rule.conditions.filter((_, itemIndex) => itemIndex !== index))}><Trash2 size={16} /></button>
        </div>
      ))}
    </div>
  );
}

function DetectionRegionsEditor({
  detection,
  references,
  onChange,
  onError,
}: {
  detection: AppSettingsConfig["screenshot_detection"];
  references: Record<string, string[]>;
  onChange: (detection: AppSettingsConfig["screenshot_detection"]) => void;
  onError: (message: string) => void;
}) {
  function addRegion() {
    const id = uniqueId("custom_region", Object.keys(detection.regions));
    onChange({ ...detection, regions: { ...detection.regions, [id]: [0, 0, 1279, 719] } });
  }

  function deleteRegion(id: string) {
    if ((references[id] ?? []).length > 0) {
      onError(`区域 ${id} 正在被 ${references[id].join("、")} 引用，不能删除。`);
      return;
    }
    const regions = { ...detection.regions };
    delete regions[id];
    onChange({ ...detection, regions });
  }

  function updateRegion(id: string, coordIndex: number, value: number) {
    const current = detection.regions[id] ?? [0, 0, 1, 1];
    const next = [...current];
    next[coordIndex] = value;
    onChange({ ...detection, regions: { ...detection.regions, [id]: next } });
  }

  const regionEntries = Object.entries(detection.regions);
  const coordLabels = ["X1", "Y1", "X2", "Y2"];

  return (
    <SettingCard
      title="截图区域"
      action={(
        <button className="secondary-button" type="button" onClick={addRegion}>
          <Plus size={16} aria-hidden="true" />新增区域
        </button>
      )}
    >
      {regionEntries.length > 0 && (
        <div className="region-row recognition-col-head" aria-hidden="true">
          <span>区域 ID</span>
          {coordLabels.map((label) => <span key={label}>{label}</span>)}
          <span />
        </div>
      )}
      {regionEntries.map(([id, coords]) => {
        const refs = references[id] ?? [];
        return (
          <div className="region-row" key={id}>
            <input value={id} readOnly aria-label={`区域 ID ${id}`} title={refs.length > 0 ? `被 ${refs.join("、")} 引用` : undefined} />
            {[0, 1, 2, 3].map((coordIndex) => (
              <input
                key={coordIndex}
                type="number"
                min={0}
                aria-label={`${id} ${coordLabels[coordIndex]}`}
                value={coords[coordIndex] ?? 0}
                onChange={(event) => updateRegion(id, coordIndex, Number(event.target.value) || 0)}
              />
            ))}
            <button className="icon-button danger" type="button" disabled={refs.length > 0} aria-label={refs.length > 0 ? `被 ${refs.join("、")} 引用` : `删除区域 ${id}`} title={refs.length > 0 ? `被 ${refs.join("、")} 引用` : "删除区域"} onClick={() => deleteRegion(id)}>
              <Trash2 size={16} aria-hidden="true" />
            </button>
          </div>
        );
      })}
    </SettingCard>
  );
}

function DetectionHashEditor({
  hashList,
  references,
  onChange,
  onError,
}: {
  hashList: Record<string, string>;
  references: Record<string, string[]>;
  onChange: (hashList: Record<string, string>) => void;
  onError: (message: string) => void;
}) {
  function addHash() {
    const key = uniqueId("CustomHash", Object.keys(hashList));
    onChange({ ...hashList, [key]: "0".repeat(64) });
  }

  function deleteHash(id: string) {
    if ((references[id] ?? []).length > 0) {
      onError(`Hash ${id} 正在被 ${references[id].join("、")} 引用，不能删除。`);
      return;
    }
    const next = { ...hashList };
    delete next[id];
    onChange(next);
  }

  const hashEntries = Object.entries(hashList);

  return (
    <SettingCard
      title="图像识别 Hash"
      action={(
        <button className="secondary-button" type="button" onClick={addHash}>
          <Plus size={16} aria-hidden="true" />新增 Hash
        </button>
      )}
    >
      <div className="hash-list">
        {hashEntries.length > 0 && (
          <div className="hash-row with-action recognition-col-head" aria-hidden="true">
            <span>Hash ID</span>
            <span>64 位二进制指纹</span>
            <span />
          </div>
        )}
        {hashEntries.map(([key, value]) => {
          const refs = references[key] ?? [];
          return (
            <div className="hash-row with-action" key={key}>
              <input value={key} readOnly aria-label={`Hash ID ${key}`} title={refs.length > 0 ? `被 ${refs.join("、")} 引用` : ""} />
              <input className="mono" value={value} aria-label={`${key} 指纹值`} spellCheck={false} onChange={(event) => onChange({ ...hashList, [key]: event.target.value.trim() })} />
              <button className="icon-button danger" type="button" disabled={refs.length > 0} aria-label={refs.length > 0 ? `被 ${refs.join("、")} 引用` : `删除 Hash ${key}`} title={refs.length > 0 ? `被 ${refs.join("、")} 引用` : "删除 Hash"} onClick={() => deleteHash(key)}>
                <Trash2 size={16} aria-hidden="true" />
              </button>
            </div>
          );
        })}
      </div>
    </SettingCard>
  );
}

function DetectionTargetsEditor({
  clickTargets,
  references,
  onChange,
  onError,
}: {
  clickTargets: Record<string, number[]>;
  references: Record<string, string[]>;
  onChange: (clickTargets: Record<string, number[]>) => void;
  onError: (message: string) => void;
}) {
  function addTarget() {
    const key = uniqueId("custom_target", Object.keys(clickTargets));
    onChange({ ...clickTargets, [key]: [0, 0] });
  }

  function deleteTarget(id: string) {
    const refs = references[id] ?? [];
    if (refs.length > 0 || id === "tili_gift") {
      onError(refs.length > 0 ? `点击坐标 ${id} 正在被 ${refs.join("、")} 引用，不能删除。` : "tili_gift 是默认体力礼包点击坐标，必须保留。");
      return;
    }
    const next = { ...clickTargets };
    delete next[id];
    onChange(next);
  }

  const targetEntries = Object.entries(clickTargets);

  return (
    <SettingCard
      title="点击坐标"
      action={(
        <button className="secondary-button" type="button" onClick={addTarget}>
          <Plus size={16} aria-hidden="true" />新增坐标
        </button>
      )}
    >
      {targetEntries.length > 0 && (
        <div className="key-value-row with-action recognition-col-head" aria-hidden="true">
          <span>目标 ID</span>
          <span>X</span>
          <span>Y</span>
          <span />
        </div>
      )}
      {targetEntries.map(([key, coords]) => {
        const refs = references[key] ?? [];
        const locked = refs.length > 0 || key === "tili_gift";
        return (
          <div className="key-value-row with-action" key={key}>
            <input value={key} readOnly aria-label={`目标 ID ${key}`} title={refs.length > 0 ? `被 ${refs.join("、")} 引用` : ""} />
            <input type="number" min={0} aria-label={`${key} X`} value={coords[0] ?? 0} onChange={(event) => onChange({ ...clickTargets, [key]: [Number(event.target.value) || 0, coords[1] ?? 0] })} />
            <input type="number" min={0} aria-label={`${key} Y`} value={coords[1] ?? 0} onChange={(event) => onChange({ ...clickTargets, [key]: [coords[0] ?? 0, Number(event.target.value) || 0] })} />
            <button className="icon-button danger" type="button" disabled={locked} aria-label={locked ? "被规则引用或必须保留" : `删除坐标 ${key}`} title={locked ? (refs.length > 0 ? `被 ${refs.join("、")} 引用` : "默认保留") : "删除坐标"} onClick={() => deleteTarget(key)}>
              <Trash2 size={16} aria-hidden="true" />
            </button>
          </div>
        );
      })}
    </SettingCard>
  );
}

function detectionActionLabel(action: string): string {
  const labels: Record<string, string> = {
    quit_success: "成功退出",
    reboot: "重启",
    click: "点击",
    warn: "警告",
    ignore: "忽略",
  };
  return labels[action] ?? action;
}

function detectionActionText(action: ScreenshotDetectionAction): string {
  if (action.type === "click") return `点击 ${action.target || "未选择"}`;
  if (action.type === "warn") return `警告 +${action.amount ?? 1}`;
  return detectionActionLabel(action.type);
}

function defaultDetectionAction(type: string, targetIds: string[]): ScreenshotDetectionAction {
  if (type === "click") return { type, target: targetIds[0] ?? "" };
  if (type === "warn") return { type, amount: 2 };
  return { type };
}
