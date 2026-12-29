import React, { useEffect, useMemo, useState } from "react";
import { X } from "lucide-react";
import { setNodesWindows } from "../../api";
import type { NodeInfo } from "../../types";
import { analyzeNodeSelectionTokens, parseWindows } from "../../utils";
import { toDateInputValue } from "../shared/date";
import { ModalShell } from "../shared/ui";
import { applyBatchWindowDate, type BatchWindowScope } from "./logic";
import { nodeIdentity } from "./utils";

export function BatchModal({
  nodes,
  visibleNodes = nodes,
  initialSelectionNodes,
  onClose,
  onChanged,
}: {
  nodes: NodeInfo[];
  visibleNodes?: NodeInfo[];
  initialSelectionNodes?: NodeInfo[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const [indexes, setIndexes] = useState("");
  const [windows, setWindows] = useState("");
  const [batchWindowScope, setBatchWindowScope] = useState<BatchWindowScope>("daily");
  const [customDate, setCustomDate] = useState(toDateInputValue(new Date()));
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (initialSelectionNodes && initialSelectionNodes.length > 0) {
      setIndexes(initialSelectionNodes.map((node) => nodeIdentity(node)).join(","));
      setNotice("");
      setError("");
    }
  }, [initialSelectionNodes]);

  const selectionAnalysis = useMemo(
    () => analyzeNodeSelectionTokens(nodes, indexes),
    [indexes, nodes],
  );
  const isClearingWindows = windows.trim() === "";
  const windowsValidation = useMemo(() => {
    if (isClearingWindows) {
      return { parsed: null, error: "", hasExplicitDate: false };
    }
    try {
      const parsed = parseWindows(windows);
      const hasExplicitDate = Boolean(parsed?.some((item) => Boolean(item.date)));
      if (hasExplicitDate) {
        return {
          parsed: null,
          error: "时间段输入框请仅填写无日期范围（例如 14:03-18:03），日期请使用下方“生效日期”选择器指定。",
          hasExplicitDate: true,
        };
      }
      return { parsed, error: "", hasExplicitDate: false };
    } catch (err) {
      return {
        parsed: null,
        error: err instanceof Error ? err.message : "时间段格式不正确",
        hasExplicitDate: false,
      };
    }
  }, [isClearingWindows, windows]);

  function changeScope(scope: BatchWindowScope) {
    if (saving || isClearingWindows) return;
    setBatchWindowScope(scope);
    setNotice("");
    setError("");
  }

  function fillVisibleNodes() {
    if (saving || visibleNodes.length === 0) return;
    setIndexes(visibleNodes.map((node) => nodeIdentity(node)).join(","));
    setNotice("");
    setError("");
  }

  function handleDismiss() {
    if (!saving) onClose();
  }

  async function save() {
    if (saving) return;
    try {
      if (selectionAnalysis.matched.length === 0) {
        setError("没有匹配到任何节点，请检查节点选择（例如 default:1,Core_1:* 或点击填入当前筛选结果）。");
        setNotice("");
        return;
      }
      if (!isClearingWindows && windowsValidation.error) {
        setError(windowsValidation.error);
        setNotice("");
        return;
      }
      const parsedWindows = isClearingWindows ? null : windowsValidation.parsed;
      const datedWindows = applyBatchWindowDate(parsedWindows, batchWindowScope, customDate);
      setSaving(true);
      setError("");
      setNotice("");
      await setNodesWindows(selectionAnalysis.matched, datedWindows);
      onChanged();
      setNotice(`保存成功：已更新 ${selectionAnalysis.matched.length} 个节点`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
      setNotice("");
    } finally {
      setSaving(false);
    }
  }

  return (
    <ModalShell className="small batch-modal" onClose={handleDismiss}>
      <div className="modal-header">
        <div>
          <h2>批量设置额外运行时间段限制</h2>
        </div>
        <button
          className="icon-button"
          type="button"
          title="关闭"
          aria-label="关闭"
          disabled={saving}
          onClick={handleDismiss}
        >
          <X size={18} />
        </button>
      </div>
      <div className="batch-modal-fields">
        <div className="field-line">
          <div className="batch-field-head">
            <label htmlFor="batch-node-input">节点</label>
            <button
              className="secondary-button batch-quick-fill"
              type="button"
              disabled={saving || visibleNodes.length === 0}
              onClick={fillVisibleNodes}
            >
              填入当前筛选结果（{visibleNodes.length}）
            </button>
          </div>
          <input
            id="batch-node-input"
            value={indexes}
            disabled={saving}
            onChange={(event) => {
              setIndexes(event.target.value);
              setNotice("");
              setError("");
            }}
            placeholder="default:1,Core_1:* 或 *"
          />
        </div>
        {(indexes.trim().length > 0) && (
          <div className="batch-selection-meta tabular-nums" role="status" aria-live="polite">
            <span>已匹配 {selectionAnalysis.matched.length} 个节点</span>
            {selectionAnalysis.unmatched.length > 0 && (
              <span className="is-error">未匹配：{selectionAnalysis.unmatched.join("、")}</span>
            )}
            {selectionAnalysis.ambiguous.length > 0 && (
              <span className="is-warn">注意：{selectionAnalysis.ambiguous.join("；")}</span>
            )}
          </div>
        )}
        <label className="field-line">
          限制时间段
          <input
            value={windows}
            disabled={saving}
            onChange={(event) => {
              setWindows(event.target.value);
              setNotice("");
              setError("");
            }}
            placeholder="留空清空限制，例如 14:03-18:03"
          />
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
              disabled={saving || isClearingWindows}
              onClick={() => changeScope(scope as BatchWindowScope)}
            >
              {label}
            </button>
          ))}
        </div>
        {isClearingWindows ? (
          <p className="batch-window-hint">将清空所选节点的全部额外时间段限制。</p>
        ) : windowsValidation.hasExplicitDate ? (
          <p className="batch-window-hint is-error" role="alert">{windowsValidation.error}</p>
        ) : null}
        {batchWindowScope === "custom" && (
          <label className="field-line">
            日期
            <input
              type="date"
              value={customDate}
              disabled={saving || isClearingWindows}
              onChange={(event) => {
                setCustomDate(event.target.value);
                setNotice("");
                setError("");
              }}
            />
          </label>
        )}
      </div>
      {error && <div className="form-error" role="alert">{error}</div>}
      {notice && <div className="form-success" role="status">{notice}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" disabled={saving} onClick={handleDismiss}>
          取消
        </button>
        <button
          className="dark-button"
          type="button"
          disabled={saving || selectionAnalysis.matched.length === 0 || windowsValidation.hasExplicitDate}
          onClick={() => void save()}
        >
          {saving ? "保存中..." : "保存"}
        </button>
      </div>
    </ModalShell>
  );
}
