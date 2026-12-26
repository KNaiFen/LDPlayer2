import React, { useMemo, useState } from "react";
import { ArrowDown, ArrowUp, Check, Plus, RotateCcw, Trash2 } from "lucide-react";
import {
  applyTaskSequence,
  countModifiedControls,
  extractTaskSequence,
  isFormationControl,
  isReinforcementControl,
  isSpiritSlotControl,
  isTaskSlotControl,
  resolveBinaryPositiveIndex,
  type ScriptUiControl,
  type ScriptUiSchema,
} from "./scriptConfigLogic";

export function ScriptConfigEditor({
  schema,
  values,
  onChange,
  partialMode = false,
  selectedPageKeys,
  onTogglePageKey,
}: {
  schema: ScriptUiSchema;
  values: Record<string, string>;
  onChange: (nextValues: Record<string, string>) => void;
  partialMode?: boolean;
  selectedPageKeys?: ReadonlySet<string>;
  onTogglePageKey?: (pageKey: string) => void;
}) {
  const [activePageKey, setActivePageKey] = useState<string>(() => schema.pages[0]?.key ?? "");

  const effectivePageKey = useMemo(() => {
    if (schema.pages.some((p) => p.key === activePageKey)) return activePageKey;
    return schema.pages[0]?.key ?? "";
  }, [activePageKey, schema.pages]);

  const controlById = useMemo(
    () => new Map(schema.controls.map((control) => [control.id, control])),
    [schema.controls],
  );

  const activePage = useMemo(
    () => schema.pages.find((page) => page.key === effectivePageKey) ?? schema.pages[0] ?? null,
    [effectivePageKey, schema.pages],
  );

  const pageControls = useMemo<ScriptUiControl[]>(
    () => (activePage ? activePage.control_ids.map((id) => controlById.get(id)).filter((c): c is ScriptUiControl => Boolean(c)) : []),
    [activePage, controlById],
  );

  function setField(id: string, nextValue: string) {
    onChange({ ...values, [id]: nextValue });
  }

  function resetPageDefaults() {
    const next = { ...values };
    for (const control of pageControls) {
      next[control.id] = control.default_value;
    }
    onChange(next);
  }

  const binaryPageControls = useMemo(
    () => pageControls.filter((c) => resolveBinaryPositiveIndex(c.options) !== null),
    [pageControls],
  );

  function setPageBinaryAll(enabled: boolean) {
    const next = { ...values };
    for (const control of binaryPageControls) {
      const posIdx = resolveBinaryPositiveIndex(control.options);
      if (posIdx === null) continue;
      next[control.id] = enabled ? String(posIdx) : String(1 - posIdx);
    }
    onChange(next);
  }

  const taskControls = useMemo(
    () => pageControls.filter(isTaskSlotControl),
    [pageControls],
  );
  const isTaskPage = taskControls.length >= 10;

  const taskState = useMemo(
    () => (isTaskPage ? extractTaskSequence(taskControls, values) : null),
    [isTaskPage, taskControls, values],
  );

  const formations = useMemo(
    () => (isTaskPage ? [] : pageControls.filter(isFormationControl)),
    [isTaskPage, pageControls],
  );
  const reinforces = useMemo(
    () => (isTaskPage ? [] : pageControls.filter(isReinforcementControl)),
    [isTaskPage, pageControls],
  );
  const spirits = useMemo(
    () => (isTaskPage ? [] : pageControls.filter(isSpiritSlotControl)),
    [isTaskPage, pageControls],
  );

  const restControls = useMemo(() => {
    const specialIds = new Set<string>([
      ...taskControls.map((c) => c.id),
      ...formations.map((c) => c.id),
      ...reinforces.map((c) => c.id),
      ...spirits.map((c) => c.id),
    ]);
    return pageControls.filter((c) => !specialIds.has(c.id));
  }, [formations, pageControls, reinforces, spirits, taskControls]);

  const switchControls = useMemo(
    () => restControls.filter((c) => resolveBinaryPositiveIndex(c.options) !== null),
    [restControls],
  );
  const otherControls = useMemo(
    () => restControls.filter((c) => resolveBinaryPositiveIndex(c.options) === null),
    [restControls],
  );

  function renderBinaryCard(control: ScriptUiControl) {
    const posIdx = resolveBinaryPositiveIndex(control.options);
    if (posIdx === null) return null;
    const val = String(values[control.id] ?? control.default_value);
    const isOn = val === String(posIdx);
    const changed = val !== String(control.default_value);
    const labelText = control.options[Number(val)] ?? val;
    return (
      <button
        key={control.id}
        type="button"
        className={`sc-switch-card${isOn ? " is-on" : ""}${changed ? " is-changed" : ""}`}
        aria-pressed={isOn}
        onClick={() => setField(control.id, isOn ? String(1 - posIdx) : String(posIdx))}
      >
        <span className="sc-switch-title">{control.label}</span>
        <span className="sc-switch-state">{labelText}</span>
      </button>
    );
  }

  return (
    <div className="sc-editor">
      <div className="sc-page-tabs" role="tablist" aria-label="脚本配置页签">
        {schema.pages.map((page) => {
          const active = page.key === effectivePageKey;
          const modified = countModifiedControls(schema, values, page.control_ids);
          const checked = Boolean(selectedPageKeys?.has(page.key));
          return (
            <div key={page.key} className={`sc-page-tab-wrap${active ? " is-active" : ""}`}>
              {partialMode && onTogglePageKey && (
                <button
                  type="button"
                  className={`sc-page-check${checked ? " is-checked" : ""}`}
                  title={checked ? `取消勾选「${page.title}」` : `勾选「${page.title}」参与局部推送`}
                  aria-label={checked ? `取消勾选${page.title}` : `勾选${page.title}`}
                  aria-pressed={checked}
                  onClick={() => onTogglePageKey(page.key)}
                >
                  {checked && <Check size={11} aria-hidden="true" />}
                </button>
              )}
              <button
                type="button"
                role="tab"
                aria-selected={active}
                className={`sc-page-tab${active ? " is-active" : ""}`}
                onClick={() => setActivePageKey(page.key)}
              >
                <span>{page.title}</span>
                {modified > 0 && (
                  <span className="sc-page-diff-dot mono" title={`已改动 ${modified} 项`}>{modified}</span>
                )}
              </button>
            </div>
          );
        })}
      </div>

      {activePage && (
        <div className="sc-page-body">
          <div className="sc-page-toolbar">
            <div className="sc-page-toolbar-title">
              <strong>{activePage.title}</strong>
              <span className="mono">{pageControls.length} 项</span>
            </div>
            <div className="sc-page-toolbar-actions">
              {binaryPageControls.length >= 3 && (
                <>
                  <button type="button" className="secondary-button sc-mini-btn" onClick={() => setPageBinaryAll(true)}>
                    本页全开
                  </button>
                  <button type="button" className="secondary-button sc-mini-btn" onClick={() => setPageBinaryAll(false)}>
                    本页全关
                  </button>
                </>
              )}
              <button type="button" className="ghost-button sc-mini-btn" onClick={resetPageDefaults}>
                <RotateCcw size={12} aria-hidden="true" />
                <span>恢复本页默认</span>
              </button>
            </div>
          </div>

          {isTaskPage && taskState ? (
            <div className="sc-task-section">
              {switchControls.length > 0 && (
                <div className="sc-switch-grid">
                  {switchControls.map(renderBinaryCard)}
                </div>
              )}
              <div className="sc-task-board">
                <div className="sc-task-column">
                  <div className="sc-subhead">
                    <span>执行顺序（<span className="mono">{taskState.sequence.length}/{taskControls.length}</span>）</span>
                    <button
                      type="button"
                      className="ghost-button sc-mini-btn"
                      disabled={taskState.sequence.length === 0}
                      onClick={() => onChange(applyTaskSequence(taskControls, values, []))}
                    >
                      清空顺序
                    </button>
                  </div>
                  {taskState.sequence.length === 0 ? (
                    <div className="sc-empty-hint">点击右侧任务即可按顺序加入执行队列。</div>
                  ) : (
                    <div className="sc-task-list">
                      {taskState.sequence.map((taskVal, idx) => (
                        <div key={`${taskVal}-${idx}`} className="sc-task-row">
                          <span className="sc-task-idx mono">{idx + 1}</span>
                          <span className="sc-task-name">{taskState.options[Number(taskVal)] ?? taskVal}</span>
                          <div className="sc-task-row-actions">
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="上移任务"
                              aria-label="上移任务"
                              disabled={idx === 0}
                              onClick={() => {
                                const next = [...taskState.sequence];
                                [next[idx - 1], next[idx]] = [next[idx], next[idx - 1]];
                                onChange(applyTaskSequence(taskControls, values, next));
                              }}
                            >
                              <ArrowUp size={13} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="下移任务"
                              aria-label="下移任务"
                              disabled={idx === taskState.sequence.length - 1}
                              onClick={() => {
                                const next = [...taskState.sequence];
                                [next[idx + 1], next[idx]] = [next[idx], next[idx + 1]];
                                onChange(applyTaskSequence(taskControls, values, next));
                              }}
                            >
                              <ArrowDown size={13} aria-hidden="true" />
                            </button>
                            <button
                              type="button"
                              className="icon-button sc-icon-mini"
                              title="移除该任务"
                              aria-label="移除该任务"
                              onClick={() => {
                                const next = taskState.sequence.filter((_, i) => i !== idx);
                                onChange(applyTaskSequence(taskControls, values, next));
                              }}
                            >
                              <Trash2 size={13} aria-hidden="true" />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
                <div className="sc-task-column">
                  <div className="sc-subhead">
                    <span>点击添加任务</span>
                  </div>
                  <div className="sc-task-palette">
                    {taskState.options.map((opt, idx) => {
                      if (String(idx) === taskState.noopIndex) return null;
                      const full = taskState.sequence.length >= taskControls.length;
                      return (
                        <button
                          key={opt}
                          type="button"
                          className="sc-palette-chip"
                          title={`添加任务：${opt}`}
                          disabled={full}
                          onClick={() => onChange(applyTaskSequence(taskControls, values, [...taskState.sequence, String(idx)]))}
                        >
                          <Plus size={12} aria-hidden="true" />
                          <span>{opt}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            </div>
          ) : (
            <div className="sc-sections-stack">
              {formations.length > 0 && (
                <div className="sc-formation-grid">
                  {formations.map((control) => {
                    const currentVal = String(values[control.id] ?? control.default_value);
                    const changed = currentVal !== String(control.default_value);
                    return (
                      <div key={control.id} className={`sc-formation-row${changed ? " is-changed" : ""}`}>
                        <span className="sc-formation-label">{control.label}</span>
                        <div className="sc-seg" role="group" aria-label={control.label}>
                          {control.options.map((opt, idx) => (
                            <button
                              key={opt}
                              type="button"
                              className={currentVal === String(idx) ? "is-active" : ""}
                              title={opt}
                              aria-pressed={currentVal === String(idx)}
                              onClick={() => setField(control.id, String(idx))}
                            >
                              {idx + 1}阵
                            </button>
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              {reinforces.length > 0 && (
                <div className="sc-reinforce-grid">
                  {reinforces.map((control) => {
                    const currentIdx = Number(values[control.id] ?? control.default_value);
                    return (
                      <div key={control.id} className="sc-reinforce-card">
                        <div className="sc-reinforce-head">
                          <strong>{control.label}</strong>
                          <span className="mono">{control.options[currentIdx] ?? currentIdx}</span>
                        </div>
                        <div className="sc-rgrid">
                          {control.options.map((opt, idx) => (
                            <button
                              key={`${control.id}-${idx}`}
                              type="button"
                              className={`sc-rcell mono${currentIdx === idx ? " is-active" : ""}`}
                              title={opt}
                              aria-pressed={currentIdx === idx}
                              onClick={() => setField(control.id, String(idx))}
                            >
                              {Math.floor(idx / 7) + 1}-{(idx % 7) + 1}
                            </button>
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              {switchControls.length > 0 && (
                <div className="sc-switch-grid">
                  {switchControls.map(renderBinaryCard)}
                </div>
              )}

              {otherControls.length > 0 && (
                <div className="sc-generic-grid">
                  {otherControls.map((control) => {
                    const currentVal = String(values[control.id] ?? control.default_value);
                    const changed = currentVal !== String(control.default_value);
                    return (
                      <div key={control.id} className={`sc-field-row${changed ? " is-changed" : ""}`}>
                        <label className="sc-field-label" htmlFor={`sc-field-${control.id}`}>{control.label}</label>
                        {(control.type === "ComboBox" || control.type === "RadioGroup") ? (
                          control.options.length <= 5 ? (
                            <div className="sc-seg" role="group" aria-label={control.label}>
                              {control.options.map((opt, idx) => (
                                <button
                                  key={opt}
                                  type="button"
                                  className={currentVal === String(idx) ? "is-active" : ""}
                                  aria-pressed={currentVal === String(idx)}
                                  onClick={() => setField(control.id, String(idx))}
                                >
                                  {opt}
                                </button>
                              ))}
                            </div>
                          ) : (
                            <select
                              id={`sc-field-${control.id}`}
                              value={currentVal}
                              onChange={(event) => setField(control.id, event.target.value)}
                            >
                              {control.options.map((opt, idx) => (
                                <option key={`${control.id}-${idx}`} value={String(idx)}>{opt}</option>
                              ))}
                            </select>
                          )
                        ) : (
                          <input
                            id={`sc-field-${control.id}`}
                            type="text"
                            value={currentVal}
                            placeholder={control.prompt ?? ""}
                            onChange={(event) => setField(control.id, event.target.value)}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              )}

              {spirits.length > 0 && (
                <div className="sc-spirit-grid">
                  {spirits.map((control, idx) => {
                    const currentVal = String(values[control.id] ?? control.default_value);
                    return (
                      <div key={control.id} className="sc-spirit-slot">
                        <div className="sc-spirit-head">
                          <span className="mono">#{idx + 1}</span>
                          <strong>{control.label}</strong>
                        </div>
                        <div className="sc-seg" role="group" aria-label={control.label}>
                          {control.options.map((opt, oi) => (
                            <button
                              key={opt}
                              type="button"
                              className={currentVal === String(oi) ? "is-active" : ""}
                              aria-pressed={currentVal === String(oi)}
                              onClick={() => setField(control.id, String(oi))}
                            >
                              {opt}
                            </button>
                          ))}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
