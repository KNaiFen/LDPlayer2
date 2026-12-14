import React, { useState } from "react";
import { X } from "lucide-react";
import { setNodesWindows } from "../../api";
import type { NodeInfo } from "../../types";
import { parseWindows, resolveNodeSelectionTokens } from "../../utils";
import { toDateInputValue } from "../shared/date";
import { ModalShell } from "../shared/ui";
import { applyBatchWindowDate, type BatchWindowScope } from "./logic";

export function BatchModal({
  nodes,
  onClose,
  onChanged,
}: {
  nodes: NodeInfo[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const [indexes, setIndexes] = useState(
    nodes.slice(0, 5).map((node) => node.node_key ?? `${node.core_id ?? "default"}:${node.node_id ?? node.index}`).join(","),
  );
  const [windows, setWindows] = useState("");
  const [batchWindowScope, setBatchWindowScope] = useState<BatchWindowScope>("daily");
  const [customDate, setCustomDate] = useState(toDateInputValue(new Date()));
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false);

  function changeScope(scope: BatchWindowScope) {
    setBatchWindowScope(scope);
    setNotice("");
    setError("");
  }

  async function save() {
    if (saving) return;
    try {
      const selected = resolveNodeSelectionTokens(nodes, indexes);
      if (selected.length === 0) {
        setError("没有匹配到任何节点，请检查节点选择，例如 Core_1:*。");
        setNotice("");
        return;
      }
      const parsedWindows = windows.trim() ? parseWindows(windows) : null;
      const datedWindows = applyBatchWindowDate(parsedWindows, batchWindowScope, customDate);
      setSaving(true);
      setError("");
      setNotice("");
      await setNodesWindows(selected, datedWindows);
      onChanged();
      setNotice(`保存成功：已更新 ${selected.length} 个节点`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
      setNotice("");
    } finally {
      setSaving(false);
    }
  }

  return (
    <ModalShell className="small batch-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>批量设置额外运行时间段限制</h2>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}><X size={18} /></button>
      </div>
      <div className="batch-modal-fields">
        <label className="field-line">
          节点
          <input value={indexes} onChange={(event) => { setIndexes(event.target.value); setNotice(""); }} placeholder="default:1,Core_1:* 或 *" />
        </label>
        <label className="field-line">
          限制时间段
          <input value={windows} onChange={(event) => { setWindows(event.target.value); setNotice(""); }} placeholder="留空表示清空额外限制" />
        </label>
      </div>
      <div className="batch-window-scope">
        <span className="batch-scope-label">生效日期</span>
        <div className="batch-scope-toggle" role="group" aria-label="批量时间段生效日期">
          {[
            ["daily", "每天"],
            ["today", "今天"],
            ["tomorrow", "明天"],
            ["custom", "指定日期"],
          ].map(([scope, label]) => (
            <button
              key={scope}
              className={batchWindowScope === scope ? "active" : ""}
              type="button"
              aria-pressed={batchWindowScope === scope}
              onClick={() => changeScope(scope as BatchWindowScope)}
            >
              {label}
            </button>
          ))}
        </div>
        {batchWindowScope === "custom" && (
          <label className="field-line compact-field">
            日期
            <input type="date" value={customDate} onChange={(event) => { setCustomDate(event.target.value); setNotice(""); }} />
          </label>
        )}
      </div>
      <button className="dark-button full-width" type="button" disabled={saving} onClick={() => void save()}>
        {saving ? "保存中..." : "保存批量设置"}
      </button>
      {error && <div className="form-error">{error}</div>}
      {notice && <div className="form-success">{notice}</div>}
    </ModalShell>
  );
}
