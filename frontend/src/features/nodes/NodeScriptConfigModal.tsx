import React, { useCallback, useEffect, useRef, useState } from "react";
import { FileJson, RefreshCw, Save, Send, Upload, X } from "lucide-react";
import { createPortal } from "react-dom";
import type { NodeInfo } from "../../types";
import { ModalShell } from "../shared/ui";
import {
  fetchNodeScriptConfig,
  writeNodeScriptConfig,
} from "../ops/api";
import { OpsPreviewConfirmModal } from "../ops/OpsJobCreatorModal";
import { ScriptConfigEditor } from "../ops/ScriptConfigEditor";
import {
  buildScriptProfileBundle,
  createScriptProfile,
  parseImportedProfileBundle,
  type NodeScriptConfigReadResponse,
} from "../ops/scriptConfigLogic";
import type { OpsRequest } from "../ops/types";

export function NodeScriptConfigModal({
  node,
  onClose,
  onOpsSubmitted,
}: {
  node: NodeInfo;
  onClose: () => void;
  onOpsSubmitted?: () => void;
}) {
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const [data, setData] = useState<NodeScriptConfigReadResponse | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [restartScript, setRestartScript] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<{ tone: "success" | "info" | "warning" | "error"; text: string } | null>(null);
  const [queuePreview, setQueuePreview] = useState<OpsRequest | null>(null);
  const importRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const loadConfig = useCallback(async () => {
    setLoading(true);
    setError("");
    setNotice(null);
    try {
      const response = await fetchNodeScriptConfig(coreId, nodeId);
      if (!mountedRef.current) return;
      setData(response);
      setValues(response.values);
      if (response.warnings.length > 0) {
        setNotice({ tone: "info", text: response.warnings.join("；") });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : "读取节点脚本配置失败");
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, [coreId, nodeId]);

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  async function handleDirectWrite() {
    if (!data || saving) return;
    setSaving(true);
    setNotice(null);
    try {
      const res = await writeNodeScriptConfig(coreId, nodeId, {
        values,
        mode: "replace",
        config_file: data.schema.config_file,
        artifact_id: data.schema.source.artifact_id,
        restart_script: restartScript,
      });
      if (!mountedRef.current) return;
      setNotice({
        tone: "success",
        text: res.restarted_script
          ? `已写入并重启脚本（${res.updated_keys ?? 0} 项，SHA256 核验通过）`
          : `已写入客机存档（${res.updated_keys ?? 0} 项，SHA256 核验通过）`,
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "写入脚本配置失败" });
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }

  function handleQueueWrite() {
    if (!data) return;
    setQueuePreview({
      kind: "executor_config_push",
      targets: [{ core_id: coreId, node_id: nodeId }],
      params: {
        config_file: data.schema.config_file,
        values,
        mode: "replace",
        ...(data.schema.source.artifact_id ? { artifact_id: data.schema.source.artifact_id } : {}),
        ui_sha256: data.schema.ui_sha256,
        concurrency: 1,
      },
    });
  }

  async function handleImportJson(file: File) {
    if (!data) return;
    try {
      const { profiles, warnings } = parseImportedProfileBundle(await file.text(), data.schema);
      setValues(profiles[0].script_ui);
      setNotice({
        tone: warnings.length > 0 ? "warning" : "success",
        text: warnings.length > 0 ? `已导入配置（${warnings.join("；")}）` : "已载入 JSON 配置",
      });
    } catch (err) {
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "导入失败" });
    }
  }

  function handleExportJson() {
    if (!data) return;
    const profile = createScriptProfile(data.schema, nodeId, {
      node_name: node.name || `节点 ${nodeId}`,
      script_ui: values,
    });
    const bundle = buildScriptProfileBundle(data.schema, [profile]);
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement("a");
      link.href = url;
      link.download = `ldp_node_${nodeId}_script_config.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  }

  return createPortal(
    <ModalShell className="sc-node-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>节点 {nodeId} 脚本配置</h2>
          <span className="modal-subtitle mono">
            {coreId}:{nodeId}
            {data?.node_running ? (data.exists ? " · 已读取客机存档" : " · 客机尚无存档（显示默认）") : " · 节点未运行"}
          </span>
        </div>
        <div className="sc-modal-head-actions">
          <input
            ref={importRef}
            type="file"
            accept=".json,application/json"
            hidden
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) void handleImportJson(file);
            }}
          />
          <button
            type="button"
            className="secondary-button sc-mini-btn"
            disabled={!data}
            onClick={() => importRef.current?.click()}
          >
            <Upload size={13} aria-hidden="true" />
            <span>导入</span>
          </button>
          <button
            type="button"
            className="secondary-button sc-mini-btn"
            disabled={!data}
            onClick={handleExportJson}
          >
            <FileJson size={13} aria-hidden="true" />
            <span>导出</span>
          </button>
          <button
            type="button"
            className="icon-button"
            title="重新读取节点脚本配置"
            aria-label="重新读取节点脚本配置"
            disabled={loading}
            onClick={() => void loadConfig()}
          >
            <RefreshCw size={15} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="icon-button"
            title="关闭脚本配置"
            aria-label="关闭脚本配置"
            onClick={onClose}
          >
            <X size={18} aria-hidden="true" />
          </button>
        </div>
      </div>

      {notice && (
        <div className={`sc-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
          {notice.text}
        </div>
      )}

      {error ? (
        <div className="sc-notice is-error" role="alert">{error}</div>
      ) : loading || !data ? (
        <div className="ops-empty-state">正在读取节点脚本配置…</div>
      ) : (
        <div className="sc-node-modal-body">
          <ScriptConfigEditor
            schema={data.schema}
            values={values}
            onChange={setValues}
          />
        </div>
      )}

      <div className="modal-footer sc-node-modal-footer">
        {data?.node_running && (
          <label className="switch-row">
            <input
              type="checkbox"
              checked={restartScript}
              onChange={(event) => setRestartScript(event.target.checked)}
            />
            <span>写入后立即重启脚本生效</span>
          </label>
        )}
        <div className="button-row">
          <button type="button" className="secondary-button" onClick={onClose}>关闭</button>
          {data?.node_running ? (
            <button
              type="button"
              className="primary-button"
              disabled={saving || loading}
              onClick={() => void handleDirectWrite()}
            >
              <Save size={14} aria-hidden="true" />
              <span>{saving ? "写入中…" : "立即写入节点"}</span>
            </button>
          ) : (
            <button
              type="button"
              className="primary-button"
              disabled={!data || loading}
              onClick={handleQueueWrite}
            >
              <Send size={14} aria-hidden="true" />
              <span>提交写入队列</span>
            </button>
          )}
        </div>
      </div>

      {queuePreview && (
        <OpsPreviewConfirmModal
          title={`写入节点 ${nodeId} 脚本配置`}
          description={`目标存档：${data?.schema.config_file ?? "save_超进化物语.dat"}，将由运维队列启动写入后优雅退场`}
          confirmText="确认提交写入"
          payload={queuePreview}
          onClose={() => setQueuePreview(null)}
          onSubmitted={() => {
            setQueuePreview(null);
            setNotice({ tone: "success", text: "已提交脚本配置写入任务至运维队列" });
            onOpsSubmitted?.();
          }}
        />
      )}
    </ModalShell>,
    document.body,
  );
}
