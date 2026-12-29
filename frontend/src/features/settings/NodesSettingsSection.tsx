import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, GripVertical, Plus, Trash2, X } from "lucide-react";
import type { CoreConfig, NodeConfig, SchedulePlanConfig } from "../../types";
import { parseWindows } from "../../utils";
import { clampNumber } from "../shared/number";
import {
  defaultNewNodeForCore,
  nextNodeIdForCore,
  nodeCoreId,
} from "./nodeConfigUtils";
import {
  ModalShell,
  NumberField,
  SettingCard,
  TextField,
} from "../shared/ui";
import { moveArrayItem } from "./logic";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";

export function NodesSettingsSection({
  nodes,
  cores,
  plans,
  onChange,
}: {
  nodes: NodeConfig[];
  cores: CoreConfig[];
  plans: SchedulePlanConfig[];
  onChange: (nodes: NodeConfig[]) => void;
}) {
  const enabled = nodes.filter((node) => node.automation_enabled);
  const planIds = plans.map((plan) => plan.id);
  const coreOptions = cores.map((core) => core.id.trim()).filter(Boolean);
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [dropIndex, setDropIndex] = useState<number | null>(null);
  const [orderInputs, setOrderInputs] = useState<Record<string, string>>({});
  const [addDraft, setAddDraft] = useState<NodeConfig | null>(null);
  const [addWindowsText, setAddWindowsText] = useState("");
  const [addError, setAddError] = useState("");
  const [recentlyAddedIndex, setRecentlyAddedIndex] = useState<number | null>(null);
  const dragSourceRef = useRef<number | null>(null);
  const nodeItemRefs = useRef<Array<HTMLElement | null>>([]);

  function updateNode(position: number, patch: Partial<NodeConfig>) {
    onChange(nodes.map((node, index) => index === position ? keepDraftRowKey(node, { ...node, ...patch }) : node));
  }

  function moveNode(from: number, to: number) {
    const target = clampNumber(to, 0, Math.max(0, nodes.length - 1));
    if (from === target) {
      return;
    }
    onChange(moveArrayItem(nodes, from, target));
  }

  function moveNodeByInput(from: number, value: number) {
    moveNode(from, clampNumber(value, 1, nodes.length) - 1);
  }

  function commitOrderInput(nodeId: number, from: number, rawValue: string) {
    const raw = rawValue.trim();
    if (!raw) {
      setOrderInputs((current) => {
        const next = { ...current };
        delete next[nodeId];
        return next;
      });
      return;
    }
    const currentIndex = nodes.findIndex((item) => draftRowKey(item) === nodeId);
    const sourceIndex = currentIndex >= 0 ? currentIndex : from;
    moveNodeByInput(sourceIndex, Number(raw) || sourceIndex + 1);
    setOrderInputs((current) => {
      const next = { ...current };
      delete next[nodeId];
      return next;
    });
  }

  function targetIndexFromPointer(clientY: number): number {
    const rows = nodeItemRefs.current;
    let target = nodes.length - 1;
    for (let index = 0; index < rows.length; index += 1) {
      const row = rows[index];
      if (!row) {
        continue;
      }
      const rect = row.getBoundingClientRect();
      if (clientY < rect.top + rect.height / 2) {
        target = index;
        break;
      }
    }
    return clampNumber(target, 0, Math.max(0, nodes.length - 1));
  }

  function autoScrollDuringDrag(clientY: number) {
    const edge = 88;
    const speed = 18;
    if (clientY < edge) {
      window.scrollBy({ top: -speed, behavior: "auto" });
      return;
    }
    if (window.innerHeight - clientY < edge) {
      window.scrollBy({ top: speed, behavior: "auto" });
    }
  }

  function startDrag(event: React.PointerEvent<HTMLButtonElement>, index: number) {
    if (!event.isPrimary || event.button !== 0 || dragSourceRef.current !== null) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragSourceRef.current = index;
    setDragIndex(index);
    setDropIndex(index);
  }

  function updateDrag(event: React.PointerEvent<HTMLButtonElement>) {
    if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
    autoScrollDuringDrag(event.clientY);
    setDropIndex(targetIndexFromPointer(event.clientY));
  }

  function clearDrag() {
    dragSourceRef.current = null;
    setDragIndex(null);
    setDropIndex(null);
  }

  function finishDrag(event: React.PointerEvent<HTMLButtonElement>) {
    const source = dragSourceRef.current;
    if (source === null || !event.currentTarget.hasPointerCapture(event.pointerId)) return;
    clearDrag();
    moveNode(source, targetIndexFromPointer(event.clientY));
  }

  useEffect(() => {
    if (recentlyAddedIndex === null) {
      return undefined;
    }
    const element = nodeItemRefs.current[recentlyAddedIndex];
    element?.scrollIntoView({ behavior: "smooth", block: "center" });
    const timer = window.setTimeout(() => setRecentlyAddedIndex(null), 1800);
    return () => window.clearTimeout(timer);
  }, [recentlyAddedIndex, nodes.length]);

  function openAddNode() {
    const coreId = coreOptions[0] ?? "default";
    setAddDraft(defaultNewNodeForCore(nodes, coreId));
    setAddWindowsText("");
    setAddError("");
  }

  function confirmAddNode() {
    if (!addDraft) {
      return;
    }
    const coreId = addDraft.core_id.trim();
    const nodeId = addDraft.node_id;
    if (!coreId || !coreOptions.includes(coreId)) {
      setAddError("请选择有效核心");
      return;
    }
    if (!Number.isInteger(nodeId) || nodeId < 0) {
      setAddError("节点 ID 必须是非负整数");
      return;
    }
    if (nodes.some((node) => nodeCoreId(node) === coreId && (node.node_id ?? node.id) === nodeId)) {
      setAddError(`节点 ${coreId}:${nodeId} 已存在`);
      return;
    }
    const name = addDraft.name.trim();
    if (!name) {
      setAddError("节点名称不能为空");
      return;
    }
    if (addDraft.plan_id && !planIds.includes(addDraft.plan_id)) {
      setAddError("请选择有效运行计划");
      return;
    }
    let runtimeWindows: NodeConfig["runtime_windows"] = null;
    try {
      runtimeWindows = parseWindows(addWindowsText);
    } catch (err) {
      setAddError(err instanceof Error ? err.message : "额外运行时间段格式不合法");
      return;
    }
    const nextNode: NodeConfig = {
      ...addDraft,
      core_id: coreId,
      node_id: nodeId,
      id: nodeId,
      name,
      plan_id: addDraft.plan_id || null,
      automation_enabled: Boolean(addDraft.automation_enabled),
      runtime_windows: runtimeWindows,
    };
    onChange([...nodes, nextNode]);
    setAddDraft(null);
    setAddWindowsText("");
    setAddError("");
    setRecentlyAddedIndex(nodes.length);
  }

  function deleteNode(position: number) {
    onChange(nodes.filter((_, index) => index !== position));
  }

  return (
    <div className="settings-grid">
      <div className="settings-toolbar">
        <button className="dark-button" type="button" disabled={coreOptions.length === 0} onClick={openAddNode}><Plus size={16} />新增节点</button>
      </div>
      <SettingCard title="运行计划占用">
        <div className="group-chip-list">
          {plans.map((plan) => (
            <span key={plan.id}>{plan.name}: {enabled.filter((node) => node.plan_id === plan.id).length}</span>
          ))}
        </div>
      </SettingCard>
      {nodes.map((node, index) => {
        const currentCoreId = node.core_id?.trim() || "";
        const coreMissing = Boolean(currentCoreId) && !coreOptions.includes(currentCoreId);
        return (
          <article
            className={`config-card node-config-card ${dragIndex === index ? "dragging" : ""} ${dropIndex === index && dragIndex !== null ? "drop-target" : ""} ${recentlyAddedIndex === index ? "newly-added" : ""}`}
            key={draftRowKey(node)}
            ref={(element) => {
              nodeItemRefs.current[index] = element;
            }}
          >
            <div className="node-order-control">
              <button
                className="node-order-handle"
                type="button"
                title="拖动调整顺序"
                aria-label={`拖动调整节点 ${node.core_id ?? "default"}:${node.node_id ?? node.id} 顺序`}
                onPointerDown={(event) => startDrag(event, index)}
                onPointerMove={updateDrag}
                onPointerUp={finishDrag}
                onLostPointerCapture={clearDrag}
              >
                <GripVertical size={16} aria-hidden="true" />
              </button>
              <input
                aria-label={`节点 ${node.core_id ?? "default"}:${node.node_id ?? node.id} 当前顺序`}
                type="text"
                inputMode="numeric"
                value={orderInputs[draftRowKey(node)] ?? String(index + 1)}
                onFocus={(event) => event.currentTarget.select()}
                onChange={(event) => setOrderInputs((current) => ({ ...current, [draftRowKey(node)]: event.target.value.replace(/\D/g, "") }))}
                onBlur={(event) => commitOrderInput(draftRowKey(node), index, event.currentTarget.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    commitOrderInput(draftRowKey(node), index, event.currentTarget.value);
                  }
                }}
              />
            </div>
            <div className="node-config-body">
              <div className="config-card-header">
                <div>
                  <strong>{node.core_id}:{node.node_id}</strong>
                  <span>
                    {node.name || "未命名"} · {node.automation_enabled ? (plans.find((plan) => plan.id === node.plan_id)?.name ?? "未选择计划") : "未启用自动化"}
                    {coreMissing ? ` · 核心「${currentCoreId}」已失效` : ""}
                  </span>
                </div>
                <button className="icon-button danger" type="button" title="删除节点" aria-label="删除节点" onClick={() => deleteNode(index)}>
                  <Trash2 size={17} aria-hidden="true" />
                </button>
              </div>
              <div className="settings-form-grid node-config-fields-grid">
                <label className="field-line compact-field">
                  所属核心
                  <select
                    value={currentCoreId}
                    aria-invalid={coreMissing || !currentCoreId ? true : undefined}
                    onChange={(event) => updateNode(index, { core_id: event.target.value })}
                  >
                    {!currentCoreId && <option value="">请选择核心</option>}
                    {coreMissing && (
                      <option value={currentCoreId}>{currentCoreId}（已失效）</option>
                    )}
                    {coreOptions.map((coreId) => (
                      <option key={coreId} value={coreId}>{coreId}</option>
                    ))}
                  </select>
                </label>
                <NumberField label="节点 ID" value={node.node_id ?? node.id} min={0} onChange={(value) => updateNode(index, { node_id: value, id: value, name: node.name || String(value) })} />
                <TextField label="名称" value={node.name} onChange={(value) => updateNode(index, { name: value })} />
                <label className="field-line compact-field">
                  运行计划
                  <select value={node.plan_id ?? ""} onChange={(event) => updateNode(index, { plan_id: event.target.value || null })}>
                    <option value="">不分配计划</option>
                    {planIds.map((planId) => <option key={planId} value={planId}>{plans.find((plan) => plan.id === planId)?.name ?? planId}</option>)}
                  </select>
                </label>
                <label className="sequence-toggle node-automation-switch">
                  <input type="checkbox" checked={node.automation_enabled} onChange={(event) => updateNode(index, { automation_enabled: event.target.checked })} />
                  <span>启用自动化</span>
                </label>
              </div>
            </div>
          </article>
        );
      })}
      {addDraft && (
        <AddNodeModal
          draft={addDraft}
          nodes={nodes}
          cores={coreOptions}
          plans={plans}
          windowsText={addWindowsText}
          error={addError}
          onDraftChange={(nextDraft) => {
            setAddDraft(nextDraft);
            setAddError("");
          }}
          onWindowsTextChange={(value) => {
            setAddWindowsText(value);
            setAddError("");
          }}
          onCancel={() => {
            setAddDraft(null);
            setAddError("");
          }}
          onConfirm={confirmAddNode}
        />
      )}
    </div>
  );
}

function AddNodeModal({
  draft,
  nodes,
  cores,
  plans,
  windowsText,
  error,
  onDraftChange,
  onWindowsTextChange,
  onCancel,
  onConfirm,
}: {
  draft: NodeConfig;
  nodes: NodeConfig[];
  cores: string[];
  plans: SchedulePlanConfig[];
  windowsText: string;
  error: string;
  onDraftChange: (draft: NodeConfig) => void;
  onWindowsTextChange: (value: string) => void;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  function updateCore(coreId: string) {
    const nextId = nextNodeIdForCore(nodes, coreId);
    const shouldRefreshName = !draft.name.trim() || draft.name === String(draft.node_id);
    onDraftChange({
      ...draft,
      core_id: coreId,
      node_id: nextId,
      id: nextId,
      name: shouldRefreshName ? String(nextId) : draft.name,
    });
  }

  function updateNodeId(nodeId: number) {
    const shouldRefreshName = !draft.name.trim() || draft.name === String(draft.node_id);
    onDraftChange({
      ...draft,
      node_id: nodeId,
      id: nodeId,
      name: shouldRefreshName ? String(nodeId) : draft.name,
    });
  }

  return (
    <ModalShell onClose={onCancel}>
      <div className="modal-header">
        <div>
          <h2>新增节点</h2>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel}><X size={18} /></button>
      </div>
      <div className="settings-form-grid two add-node-form">
        <label className="field-line compact-field">
          所属核心
          <select value={draft.core_id} onChange={(event) => updateCore(event.target.value)}>
            {cores.map((coreId) => <option key={coreId} value={coreId}>{coreId}</option>)}
          </select>
        </label>
        <NumberField label="节点 ID" value={draft.node_id} min={0} onChange={updateNodeId} />
        <TextField label="名称" value={draft.name} onChange={(value) => onDraftChange({ ...draft, name: value })} />
        <label className="field-line compact-field">
          运行计划
          <select value={draft.plan_id ?? ""} onChange={(event) => onDraftChange({ ...draft, plan_id: event.target.value || null })}>
            <option value="">不分配计划</option>
            {plans.map((plan) => <option key={plan.id} value={plan.id}>{plan.name}</option>)}
          </select>
        </label>
        <TextField label="额外运行时间段限制" value={windowsText} placeholder="留空表示不额外限制，例如 14:03-18:03" onChange={onWindowsTextChange} />
        <label className="sequence-toggle add-node-switch">
          <input type="checkbox" checked={draft.automation_enabled} onChange={(event) => onDraftChange({ ...draft, automation_enabled: event.target.checked })} />
          <span>启用自动化运行</span>
        </label>
      </div>
      {error && <div className="form-error"><AlertTriangle size={16} />{error}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" onClick={onCancel}>取消</button>
        <button className="dark-button" type="button" onClick={onConfirm}>确认添加</button>
      </div>
    </ModalShell>
  );
}
