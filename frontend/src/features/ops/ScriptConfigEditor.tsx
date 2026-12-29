import React, { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Check, ChevronDown, Plus, RotateCcw, Search, Trash2, X } from "lucide-react";
import {
  applyTaskSequence,
  countModifiedControls,
  extractPrimarySearchHint,
  extractTaskSequence,
  filterSearchableOptions,
  formatReinforceSlotLabel,
  groupReinforcementControls,
  isLegacyPositionReinforcementControl,
  parseCheckBoxGroupSelection,
  partitionScriptPageControls,
  resolveBinaryPositiveIndex,
  toggleCheckBoxGroupOption,
  type ScriptUiControl,
  type ScriptUiSchema,
} from "./scriptConfigLogic";

function SearchableSelect({
  id,
  control,
  value,
  changed,
  onSelect,
}: {
  id: string;
  control: ScriptUiControl;
  value: string;
  changed: boolean;
  onSelect: (nextValue: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [openUpward, setOpenUpward] = useState(false);
  const [query, setQuery] = useState("");
  const [activePos, setActivePos] = useState(0);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  const selectedIdx = Number(value);
  const selectedLabel = control.options[selectedIdx] ?? value;
  const isAuto = selectedIdx === 0 && (control.options[0] ?? "").startsWith("自动");

  const filtered = useMemo(
    () => filterSearchableOptions(control.options, control.search_keys, query),
    [control.options, control.search_keys, query],
  );

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    return () => document.removeEventListener("pointerdown", onPointerDown, true);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const raf = requestAnimationFrame(() => {
      inputRef.current?.focus();
      const target = listRef.current?.children[activePos] as HTMLElement | undefined;
      target?.scrollIntoView({ block: "nearest" });
    });
    return () => cancelAnimationFrame(raf);
  }, [open]);

  function toggleOpen() {
    if (open) {
      setOpen(false);
      return;
    }
    const rect = rootRef.current?.getBoundingClientRect();
    if (rect) {
      setOpenUpward(window.innerHeight - rect.bottom < 290 && rect.top > 290);
    }
    setQuery("");
    const basePos = Math.max(0, control.options.findIndex((_, idx) => idx === selectedIdx));
    setActivePos(basePos);
    setOpen(true);
  }

  function handleQueryChange(nextQuery: string) {
    setQuery(nextQuery);
    setActivePos(0);
  }

  function commitIndex(optIdx: number) {
    setOpen(false);
    setQuery("");
    onSelect(String(optIdx));
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (filtered.length === 0) return;
      const next = (activePos + 1) % filtered.length;
      setActivePos(next);
      (listRef.current?.children[next] as HTMLElement | undefined)?.scrollIntoView({ block: "nearest" });
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (filtered.length === 0) return;
      const next = (activePos - 1 + filtered.length) % filtered.length;
      setActivePos(next);
      (listRef.current?.children[next] as HTMLElement | undefined)?.scrollIntoView({ block: "nearest" });
    } else if (event.key === "Enter") {
      event.preventDefault();
      const targetIdx = filtered[activePos];
      if (targetIdx !== undefined) commitIndex(targetIdx);
    } else if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false);
    }
  }

  return (
    <div ref={rootRef} className={`sc-sselect${open ? " is-open" : ""}`}>
      <button
        id={id}
        type="button"
        className={`sc-sselect-trigger${changed ? " is-changed" : ""}${open ? " is-open" : ""}`}
        aria-haspopup="listbox"
        aria-expanded={open}
        title={`${control.label}：${selectedLabel}`}
        onClick={toggleOpen}
      >
        <span className={`sc-sselect-val${isAuto ? " is-auto" : ""}`}>{selectedLabel}</span>
        <ChevronDown size={13} className="sc-sselect-caret" aria-hidden="true" />
      </button>

      {open && (
        <div className={`sc-sselect-pop${openUpward ? " is-up" : ""}`} role="dialog" aria-label={`选择${control.label}`}>
          <div className="sc-sselect-search-bar">
            <Search size={12} className="sc-sselect-search-ico" aria-hidden="true" />
            <input
              ref={inputRef}
              type="text"
              className="sc-sselect-search"
              value={query}
              placeholder="搜怪名或拼音首字母，如 gq / yk"
              aria-label={`搜索${control.label}`}
              onChange={(event) => handleQueryChange(event.target.value)}
              onKeyDown={handleKeyDown}
            />
            {query && (
              <button
                type="button"
                className="sc-sselect-clear"
                title="清空搜索"
                aria-label="清空搜索"
                onClick={() => {
                  handleQueryChange("");
                  inputRef.current?.focus();
                }}
              >
                <X size={12} aria-hidden="true" />
              </button>
            )}
            <span className="sc-sselect-count mono">{filtered.length}/{control.options.length}</span>
          </div>

          <div ref={listRef} className="sc-sselect-list" role="listbox" aria-label={control.label}>
            {filtered.length === 0 ? (
              <div className="sc-sselect-empty">无匹配怪兽</div>
            ) : (
              filtered.map((optIdx, pos) => {
                const isSelected = optIdx === selectedIdx;
                const isActive = pos === activePos;
                const hint = extractPrimarySearchHint(control.search_keys?.[optIdx]);
                return (
                  <button
                    key={`${control.id}-${optIdx}`}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`sc-sselect-opt${isSelected ? " is-selected" : ""}${isActive ? " is-active" : ""}`}
                    onMouseEnter={() => setActivePos(pos)}
                    onClick={() => commitIndex(optIdx)}
                  >
                    <span className="sc-sselect-opt-name">{control.options[optIdx]}</span>
                    <span className="sc-sselect-opt-meta">
                      {hint && <span className="sc-sselect-opt-hint mono">{hint}</span>}
                      {isSelected && <Check size={12} className="sc-sselect-opt-check" aria-hidden="true" />}
                    </span>
                  </button>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}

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

  const {
    taskControls,
    isTaskPage,
    formations,
    reinforces,
    spirits,
    switchControls,
    otherControls,
  } = useMemo(() => partitionScriptPageControls(pageControls), [pageControls]);

  const taskState = useMemo(
    () => (isTaskPage ? extractTaskSequence(taskControls, values) : null),
    [isTaskPage, taskControls, values],
  );

  function renderOtherControls() {
    if (otherControls.length === 0) return null;
    return (
      <div className="sc-generic-grid">
        {otherControls.map((control) => {
          const currentVal = String(values[control.id] ?? control.default_value);
          const changed = currentVal !== String(control.default_value);
          if (control.type === "CheckBoxGroup") {
            const selectedIndices = new Set(parseCheckBoxGroupSelection(currentVal, control.options.length));
            return (
              <div key={control.id} className={`sc-field-row sc-field-row-wide${changed ? " is-changed" : ""}`}>
                <span className="sc-field-label">{control.label}</span>
                <div className="sc-checkbox-group" role="group" aria-label={control.label}>
                  {control.options.map((opt, idx) => {
                    const checked = selectedIndices.has(idx);
                    return (
                      <label key={`${control.id}-${idx}`} className={`sc-checkbox-chip${checked ? " is-checked" : ""}`}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => setField(control.id, toggleCheckBoxGroupOption(currentVal, idx, control.options.length))}
                        />
                        <span>{opt}</span>
                      </label>
                    );
                  })}
                </div>
              </div>
            );
          }
          return (
            <div key={control.id} className={`sc-field-row${changed ? " is-changed" : ""}`}>
              <label className="sc-field-label" htmlFor={`sc-field-${control.id}`}>{control.label}</label>
              {(control.type === "ComboBox" || control.type === "RadioGroup") ? (
                control.options.length <= 5 ? (
                  <div className="sc-seg" role="group" aria-label={control.label}>
                    {control.options.map((opt, idx) => (
                      <button
                        key={`${control.id}-${idx}`}
                        type="button"
                        className={currentVal === String(idx) ? "is-active" : ""}
                        aria-pressed={currentVal === String(idx)}
                        onClick={() => setField(control.id, String(idx))}
                      >
                        {opt}
                      </button>
                    ))}
                  </div>
                ) : (control.searchable || control.options.length >= 25) ? (
                  <SearchableSelect
                    id={`sc-field-${control.id}`}
                    control={control}
                    value={currentVal}
                    changed={changed}
                    onSelect={(nextValue) => setField(control.id, nextValue)}
                  />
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
    );
  }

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
              {renderOtherControls()}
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
                reinforces.every(isLegacyPositionReinforcementControl) ? (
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
                ) : (
                  <div className="sc-reinforce-groups">
                    {groupReinforcementControls(reinforces).map((group) => (
                      <section key={group.key} className="sc-reinforce-group" aria-label={group.title}>
                        <div className="sc-reinforce-group-head">
                          <strong>{group.title}</strong>
                          <span className="mono">{group.controls.length} 槽</span>
                        </div>
                        <div className="sc-reinforce-slots">
                          {group.controls.map((control, idx) => {
                            const currentVal = String(values[control.id] ?? control.default_value);
                            const changed = currentVal !== String(control.default_value);
                            return (
                              <div key={control.id} className="sc-reinforce-slot">
                                <label className="sc-field-label" htmlFor={`sc-field-${control.id}`}>
                                  {formatReinforceSlotLabel(control, idx)}
                                </label>
                                <SearchableSelect
                                  id={`sc-field-${control.id}`}
                                  control={control}
                                  value={currentVal}
                                  changed={changed}
                                  onSelect={(nextValue) => setField(control.id, nextValue)}
                                />
                              </div>
                            );
                          })}
                        </div>
                      </section>
                    ))}
                  </div>
                )
              )}

              {switchControls.length > 0 && (
                <div className="sc-switch-grid">
                  {switchControls.map(renderBinaryCard)}
                </div>
              )}

              {renderOtherControls()}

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
