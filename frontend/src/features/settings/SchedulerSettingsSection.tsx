import React from "react";
import { Plus, Trash2 } from "lucide-react";
import type {
  ActiveTaskConfig,
  SchedulePlanConfig,
  SchedulerConfig,
  SchedulerModeConfig,
} from "../../types";
import {
  NumberField,
  NumberFieldWithUnit,
  TextField,
} from "../shared/ui";
import { uniqueId } from "./logic";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import type { SchedulerSettingsTab } from "./constants";

export function SchedulerSettingsSection({
  config,
  busy,
  activeTab,
  onTabChange,
  onChange,
  onError,
}: {
  config: SchedulerConfig;
  busy: boolean;
  activeTab: SchedulerSettingsTab;
  onTabChange: (tab: SchedulerSettingsTab) => void;
  onChange: (config: Pick<SchedulerConfig, "modes" | "plans">) => void;
  onError: (message: string) => void;
}) {
  return (
    <div className="settings-grid">
      <div className="settings-subtabs">
        <button className={activeTab === "modes" ? "active" : ""} type="button" onClick={() => onTabChange("modes")}>运行模式</button>
        <button className={activeTab === "plans" ? "active" : ""} type="button" onClick={() => onTabChange("plans")}>运行计划</button>
      </div>
      {activeTab === "modes" ? (
        <ModesEditor config={config} busy={busy} onChange={onChange} onError={onError} />
      ) : (
        <PlansEditor config={config} busy={busy} onChange={onChange} onError={onError} />
      )}
    </div>
  );
}

function ModesEditor({
  config,
  busy,
  onChange,
  onError,
}: {
  config: SchedulerConfig;
  busy: boolean;
  onChange: (config: Pick<SchedulerConfig, "modes" | "plans">) => void;
  onError: (message: string) => void;
}) {
  function updateMode(id: string, patch: Partial<SchedulerModeConfig>) {
    const modes = config.modes.map((mode) => mode.id === id ? { ...mode, ...patch } : mode);
    onChange({ modes, plans: config.plans });
  }

  function addMode() {
    const id = uniqueId("Custom_Mode", config.modes.map((mode) => mode.id));
    const modes = [...config.modes, {
      id,
      name: "自定义模式",
      repeat_last_cycle: false,
      sequence: [{ cycle: 1, priority: "normal", require_success: true, death_minutes: 110, active_tasks: [] }],
    } satisfies SchedulerModeConfig];
    onChange({ modes, plans: config.plans });
  }

  function deleteMode(id: string) {
    const refs = config.references.modes[id] ?? [];
    if (refs.length > 0) {
      onError(`模式 ${id} 正在被 ${refs.map((item) => `${item.plan_name ?? item.group_name} ${item.start}-${item.end}`).join("、")} 使用，不能删除。`);
      return;
    }
    onChange({ modes: config.modes.filter((mode) => mode.id !== id), plans: config.plans });
  }

  return (
    <div className="settings-grid">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" disabled={busy} onClick={addMode}><Plus size={16} />新增模式</button>
      </div>
      {config.modes.map((mode) => (
        <article className="config-card mode-card" key={mode.id}>
          <div className="config-card-header">
            <div>
              <strong>{mode.name}</strong>
              <span>{mode.id} · {mode.repeat_last_cycle ? "循环运行" : "单次完成"} · {mode.sequence.length} 个 cycle · 引用 {(config.references.modes[mode.id] ?? []).length} 处</span>
            </div>
            <button
              className="icon-button"
              type="button"
              title={(config.references.modes[mode.id] ?? []).length > 0 ? "该模式正在被时间段引用，不能删除" : "删除模式"}
              disabled={busy || (config.references.modes[mode.id] ?? []).length > 0}
              onClick={() => deleteMode(mode.id)}
            >
              <Trash2 size={17} />
            </button>
          </div>
          {(config.references.modes[mode.id] ?? []).length > 0 && (
            <div className="config-ref-line mono">
              引用：{(config.references.modes[mode.id] ?? []).map((item) => `${item.plan_name ?? item.group_name} ${item.start}-${item.end}`).join("、")}
            </div>
          )}
          <div className="settings-form-grid two compact-identity-grid">
            <TextField label="名称" value={mode.name} onChange={(value) => updateMode(mode.id, { name: value })} />
            <TextField label="ID" value={mode.id} readOnly onChange={() => undefined} />
          </div>
          <label className="sequence-toggle">
            <input type="checkbox" checked={mode.repeat_last_cycle} onChange={(event) => updateMode(mode.id, { repeat_last_cycle: event.target.checked })} />
            <span>循环运行最后一轮</span>
          </label>
          <SequenceEditor
            mode={mode}
            priorities={config.available_priorities}
            onChange={(sequence) => updateMode(mode.id, { sequence })}
          />
        </article>
      ))}
    </div>
  );
}

function SequenceEditor({
  mode,
  priorities,
  onChange,
}: {
  mode: SchedulerModeConfig;
  priorities: string[];
  onChange: (sequence: SchedulerModeConfig["sequence"]) => void;
}) {
  return (
    <div className="sequence-list">
      <div className="config-card-header compact">
        <span>运行 cycle</span>
        <button className="secondary-button" type="button" onClick={() => onChange([...mode.sequence, { cycle: mode.sequence.length + 1, priority: "normal", require_success: true, death_minutes: 110, active_tasks: [] }])}>
          <Plus size={16} />添加Cycle
        </button>
      </div>
      {mode.sequence.length === 0 ? <p className="muted-text">至少需要一个 cycle。</p> : mode.sequence.map((step, index) => (
        <div className="sequence-row" key={draftRowKey(step)}>
          <NumberField label="cycle" value={step.cycle} min={1} onChange={(value) => updateSequence(mode.sequence, index, { cycle: value }, onChange)} />
          <label className="field-line compact-field">
            优先级
            <select value={step.priority} onChange={(event) => updateSequence(mode.sequence, index, { priority: event.target.value }, onChange)}>
              {priorities.map((priority) => <option key={priority} value={priority}>{priority === "quick" ? "quick 特殊优先" : "normal 普通"}</option>)}
            </select>
          </label>
          <label className="sequence-toggle">
            <input type="checkbox" checked={step.require_success} onChange={(event) => updateSequence(mode.sequence, index, { require_success: event.target.checked }, onChange)} />
            <span>需要成功</span>
          </label>
          <NumberField label="分钟" value={step.death_minutes} min={1} onChange={(value) => updateSequence(mode.sequence, index, { death_minutes: value }, onChange)} />
          <button className="icon-button" type="button" title="删除 cycle" aria-label="删除 cycle" onClick={() => onChange(mode.sequence.filter((_, itemIndex) => itemIndex !== index))}>
            <Trash2 size={16} />
          </button>
          <ActiveTasksEditor
            cycle={step.cycle}
            tasks={step.active_tasks ?? []}
            onChange={(active_tasks) => updateSequence(mode.sequence, index, { active_tasks }, onChange)}
          />
        </div>
      ))}
    </div>
  );
}

function ActiveTasksEditor({
  cycle,
  tasks,
  onChange,
}: {
  cycle: number;
  tasks: ActiveTaskConfig[];
  onChange: (tasks: ActiveTaskConfig[]) => void;
}) {
  function addTask() {
    const id = nextActiveTaskId(tasks);
    const taskNumber = id.replace("ActiveTask_", "");
    onChange([...tasks, {
      id,
      name: `主动任务 ${taskNumber}`,
      enabled: true,
      start_after_seconds: 30,
      steps: [{ type: "launch_app", package_name: "", activity: "" }],
    }]);
  }

  function updateTask(index: number, patch: Partial<ActiveTaskConfig>) {
    onChange(tasks.map((task, itemIndex) => itemIndex === index ? keepDraftRowKey(task, { ...task, ...patch }) : task));
  }

  function updateTaskStep(taskIndex: number, stepIndex: number, patch: Partial<ActiveTaskConfig["steps"][number]>) {
    const task = tasks[taskIndex];
    if (!task) {
      return;
    }
    const steps = task.steps.map((step, itemIndex) => itemIndex === stepIndex ? keepDraftRowKey(step, { ...step, ...patch }) : step);
    updateTask(taskIndex, { steps });
  }

  function replaceTaskStep(taskIndex: number, stepIndex: number, nextStep: ActiveTaskConfig["steps"][number]) {
    const task = tasks[taskIndex];
    if (!task) {
      return;
    }
    updateTask(taskIndex, { steps: task.steps.map((step, itemIndex) => itemIndex === stepIndex ? keepDraftRowKey(step, nextStep) : step) });
  }

  function addStep(taskIndex: number) {
    const task = tasks[taskIndex];
    if (!task) {
      return;
    }
    updateTask(taskIndex, { steps: [...task.steps, { type: "tap", x: 0, y: 0 }] });
  }

  return (
    <div className={`active-tasks-editor ${tasks.length === 0 ? "empty" : ""}`}>
      <div className="active-tasks-header">
        <div className="active-tasks-title">
          <span>第 {cycle} 轮主动任务</span>
          {tasks.length === 0 && <span className="active-tasks-empty">暂无主动任务</span>}
        </div>
        <button className="secondary-button active-task-add-button" type="button" onClick={addTask}><Plus size={14} />添加主动任务</button>
      </div>
      {tasks.length > 0 && tasks.map((task, taskIndex) => (
        <div className="active-task-card" key={draftRowKey(task)}>
          <div className="settings-form-grid four">
            <TextField label="ID" value={task.id} onChange={(value) => updateTask(taskIndex, { id: value.trim() })} />
            <TextField label="名称" value={task.name} onChange={(value) => updateTask(taskIndex, { name: value })} />
            <NumberFieldWithUnit label="启动后等待时长" unit="秒" value={task.start_after_seconds} min={0} onChange={(value) => updateTask(taskIndex, { start_after_seconds: value })} />
            <label className="sequence-toggle">
              <input type="checkbox" checked={task.enabled} onChange={(event) => updateTask(taskIndex, { enabled: event.target.checked })} />
              <span>启用</span>
            </label>
          </div>
          <div className="active-task-steps">
            {task.steps.map((step, stepIndex) => (
              <div className="active-task-step" key={draftRowKey(step)}>
                <label className="field-line compact-field">
                  类型
                  <select value={step.type} onChange={(event) => replaceTaskStep(taskIndex, stepIndex, defaultActiveTaskStep(event.target.value))}>
                    <option value="launch_app">启动APP</option>
                    <option value="wait">等待</option>
                    <option value="tap">点击</option>
                  </select>
                </label>
                {step.type === "launch_app" && (
                  <>
                    <TextField label="包名" value={step.package_name ?? ""} placeholder="com.example.app" onChange={(value) => updateTaskStep(taskIndex, stepIndex, { package_name: value.trim() })} />
                    <TextField label="Activity" value={step.activity ?? ""} placeholder=".MainActivity 可空" onChange={(value) => updateTaskStep(taskIndex, stepIndex, { activity: value.trim() })} />
                  </>
                )}
                {step.type === "wait" && (
                  <NumberField label="等待秒" value={step.seconds ?? 1} min={1} onChange={(value) => updateTaskStep(taskIndex, stepIndex, { seconds: value })} />
                )}
                {step.type === "tap" && (
                  <>
                    <NumberField label="X" value={step.x ?? 0} min={0} onChange={(value) => updateTaskStep(taskIndex, stepIndex, { x: value })} />
                    <NumberField label="Y" value={step.y ?? 0} min={0} onChange={(value) => updateTaskStep(taskIndex, stepIndex, { y: value })} />
                  </>
                )}
                <button className="icon-button" type="button" title="删除步骤" aria-label="删除步骤" onClick={() => updateTask(taskIndex, { steps: task.steps.filter((_, itemIndex) => itemIndex !== stepIndex) })}>
                  <Trash2 size={16} />
                </button>
              </div>
            ))}
            <button className="secondary-button" type="button" onClick={() => addStep(taskIndex)}><Plus size={16} />添加步骤</button>
          </div>
          <button className="secondary-button danger" type="button" onClick={() => onChange(tasks.filter((_, itemIndex) => itemIndex !== taskIndex))}>
            删除主动任务
          </button>
        </div>
      ))}
    </div>
  );
}

function PlansEditor({
  config,
  busy,
  onChange,
  onError,
}: {
  config: SchedulerConfig;
  busy: boolean;
  onChange: (config: Pick<SchedulerConfig, "modes" | "plans">) => void;
  onError: (message: string) => void;
}) {
  function updatePlan(id: string, patch: Partial<SchedulePlanConfig>) {
    const plans = config.plans.map((plan) => plan.id === id ? { ...plan, ...patch } : plan);
    onChange({ modes: config.modes, plans });
  }

  function addPlan() {
    const id = uniqueId("custom_plan", config.plans.map((plan) => plan.id));
    onChange({ modes: config.modes, plans: [...config.plans, { id, name: "自定义运行计划", schedule: [] }] });
  }

  function deletePlan(plan: SchedulePlanConfig) {
    const refs = config.references.plans?.[plan.id] ?? config.references.groups?.[plan.id] ?? [];
    if (refs.length > 0) {
      onError(`运行计划 ${plan.name} 仍被 ${refs.length} 个节点引用（含未启用自动化节点），请先在节点配置中解除引用。`);
      return;
    }
    onChange({ modes: config.modes, plans: config.plans.filter((item) => item.id !== plan.id) });
  }

  return (
    <div className="settings-grid">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" disabled={busy} onClick={addPlan}><Plus size={16} />新增运行计划</button>
      </div>
      {config.plans.map((plan) => {
        const refs = config.references.plans?.[plan.id] ?? config.references.groups?.[plan.id] ?? [];
        return (
          <article className="config-card plan-card" key={plan.id}>
            <div className="config-card-header">
              <div>
                <strong>{plan.name}</strong>
                <span>{plan.id} · {planImpactText(plan, refs.length)}</span>
              </div>
              <button
                className="icon-button"
                type="button"
                title={refs.length > 0 ? "运行计划仍被节点引用，不能删除" : "删除运行计划"}
                disabled={busy || refs.length > 0}
                onClick={() => deletePlan(plan)}
              >
                <Trash2 size={17} />
              </button>
            </div>
            <div className="settings-form-grid two compact-identity-grid">
              <TextField label="名称" value={plan.name} onChange={(value) => updatePlan(plan.id, { name: value })} />
              <TextField label="ID" value={plan.id} readOnly onChange={() => undefined} />
            </div>
            <ScheduleEditor plan={plan} modes={config.modes} onChange={(schedule) => updatePlan(plan.id, { schedule })} />
          </article>
        );
      })}
    </div>
  );
}

function ScheduleEditor({
  plan,
  modes,
  onChange,
}: {
  plan: SchedulePlanConfig;
  modes: SchedulerModeConfig[];
  onChange: (schedule: SchedulePlanConfig["schedule"]) => void;
}) {
  const fallbackModeId = modes[0]?.id ?? "Run";

  return (
    <div className="sequence-list">
      <div className="config-card-header compact">
        <span>运行时间段</span>
        <button className="secondary-button" type="button" onClick={() => onChange([...plan.schedule, { start: "00:00", end: "23:59", mode_id: fallbackModeId }])}>
          <Plus size={16} />添加
        </button>
      </div>
      {plan.schedule.length === 0 ? <p className="muted-text">该计划当前没有运行时间段。</p> : plan.schedule.map((window, index) => (
        <div className="schedule-row" key={draftRowKey(window)}>
          <TextField type="time" label="开始" value={window.start} onChange={(value) => updateSchedule(plan.schedule, index, { start: value }, onChange)} />
          <TextField type="time" label="结束" value={window.end} onChange={(value) => updateSchedule(plan.schedule, index, { end: value }, onChange)} />
          <label className="field-line compact-field">
            模式
            <select value={window.mode_id} onChange={(event) => updateSchedule(plan.schedule, index, { mode_id: event.target.value }, onChange)}>
              {modes.map((mode) => <option key={mode.id} value={mode.id}>{mode.name}</option>)}
            </select>
          </label>
          <button className="icon-button schedule-delete-button" type="button" title="删除时间段" aria-label="删除时间段" onClick={() => onChange(plan.schedule.filter((_, itemIndex) => itemIndex !== index))}>
            <Trash2 size={16} />
          </button>
        </div>
      ))}
    </div>
  );
}

function defaultActiveTaskStep(type: string): ActiveTaskConfig["steps"][number] {
  if (type === "launch_app") return { type, package_name: "", activity: "" };
  if (type === "wait") return { type, seconds: 1 };
  return { type: "tap", x: 0, y: 0 };
}

function nextActiveTaskId(tasks: ActiveTaskConfig[]): string {
  const existing = new Set(tasks.map((task) => task.id));
  let index = 1;
  for (const task of tasks) {
    const match = /^ActiveTask_(\d+)$/.exec(task.id);
    if (match) {
      index = Math.max(index, Number(match[1]) + 1);
    }
  }
  while (existing.has(`ActiveTask_${index}`)) {
    index += 1;
  }
  return `ActiveTask_${index}`;
}

function updateSequence(
  sequence: SchedulerModeConfig["sequence"],
  index: number,
  patch: Partial<SchedulerModeConfig["sequence"][number]>,
  onChange: (sequence: SchedulerModeConfig["sequence"]) => void,
) {
  onChange(sequence.map((step, itemIndex) => itemIndex === index ? keepDraftRowKey(step, { ...step, ...patch }) : step));
}

function updateSchedule(
  schedule: SchedulePlanConfig["schedule"],
  index: number,
  patch: Partial<SchedulePlanConfig["schedule"][number]>,
  onChange: (schedule: SchedulePlanConfig["schedule"]) => void,
) {
  onChange(schedule.map((window, itemIndex) => itemIndex === index ? keepDraftRowKey(window, { ...window, ...patch }) : window));
}

function planImpactText(plan: SchedulePlanConfig, nodeCount: number): string {
  return `${nodeCount} 个节点 · ${plan.schedule.length} 个时间段`;
}
