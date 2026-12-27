import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Copy,
  Download,
  FileJson,
  Globe,
  Plus,
  RefreshCw,
  Save,
  Search,
  Send,
  Trash2,
  Upload,
} from "lucide-react";
import { fetchNodes } from "../../api";
import type { NodeInfo } from "../../types";
import {
  downloadStandaloneScriptConfigurator,
  fetchNodeScriptConfig,
  fetchScriptConfigSchema,
} from "./api";
import { OpsPreviewConfirmModal } from "./OpsJobCreatorModal";
import { ScriptConfigEditor } from "./ScriptConfigEditor";
import {
  buildScriptProfileBundle,
  countModifiedControls,
  createScriptProfile,
  formatPullNodeKey,
  loadLocalScriptPresets,
  normalizeValuesForSchema,
  parseImportedProfileBundle,
  partitionNodesForConfigPull,
  resolveNodeConfigPullResult,
  saveLocalScriptPresets,
  type ScriptConfigPreset,
  type ScriptProfileEntry,
  type ScriptUiSchema,
} from "./scriptConfigLogic";
import type { OpsHealthResponse, OpsRequest } from "./types";

function nodeTargetKey(node: NodeInfo): string {
  return formatPullNodeKey(node);
}

export function ScriptConfigTab({
  health,
  onOpenQueue,
  onOpsChanged,
  onCloneProfiles,
}: {
  health: OpsHealthResponse | null;
  onOpenQueue?: () => void;
  onOpsChanged?: () => void;
  onCloneProfiles?: (profiles: ScriptProfileEntry[], schema: ScriptUiSchema) => void;
}) {
  const [schema, setSchema] = useState<ScriptUiSchema | null>(null);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string>("");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [downloadingHtml, setDownloadingHtml] = useState(false);

  const [profiles, setProfiles] = useState<ScriptProfileEntry[]>([]);
  const [activeProfileIdx, setActiveProfileIdx] = useState(0);
  const [presets, setPresets] = useState<ScriptConfigPreset[]>(() => loadLocalScriptPresets());
  const [presetNameInput, setPresetNameInput] = useState("");

  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [pullNodeKey, setPullNodeKey] = useState("");
  const [pullingNode, setPullingNode] = useState(false);
  const [coreFilter, setCoreFilter] = useState("");
  const [nodeQuery, setNodeQuery] = useState("");
  const [selectedNodeKeys, setSelectedNodeKeys] = useState<string[]>([]);
  const [pushMode, setPushMode] = useState<"replace" | "merge">("replace");
  const [selectedPageKeys, setSelectedPageKeys] = useState<Set<string>>(() => new Set());
  const [concurrency, setConcurrency] = useState(4);
  const [previewRequest, setPreviewRequest] = useState<{
    title: string;
    description: string;
    confirmText: string;
    payload: OpsRequest;
  } | null>(null);

  const [notice, setNotice] = useState<{ tone: "info" | "success" | "warning" | "error"; text: string } | null>(null);
  const importInputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);
  const pullReqSeqRef = useRef(0);
  const schemaShaRef = useRef("");
  schemaShaRef.current = schema?.ui_sha256 ?? "";

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const loadSchema = useCallback(async (artifactId?: string) => {
    setLoading(true);
    setLoadError("");
    try {
      const next = await fetchScriptConfigSchema(artifactId || undefined);
      if (!mountedRef.current) return;
      setSchema(next);
      setProfiles((prev) => {
        if (prev.length === 0) return [createScriptProfile(next, 1)];
        return prev.map((entry) => ({
          ...entry,
          script_ui: normalizeValuesForSchema(next, entry.script_ui),
        }));
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setLoadError(err instanceof Error ? err.message : "加载脚本配置 Schema 失败");
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, []);

  const loadNodes = useCallback(async () => {
    try {
      const response = await fetchNodes();
      if (!mountedRef.current) return;
      const sorted = [...response.nodes].sort((a, b) => {
        const cmp = (a.core_id ?? "default").localeCompare(b.core_id ?? "default");
        return cmp !== 0 ? cmp : (a.node_id ?? a.index) - (b.node_id ?? b.index);
      });
      setNodes(sorted);
    } catch {
      // Keep node selector optional when node list fails temporarily.
    }
  }, []);

  useEffect(() => {
    void loadSchema(selectedArtifactId || undefined);
  }, [loadSchema, selectedArtifactId]);

  useEffect(() => {
    void loadNodes();
  }, [loadNodes]);

  const activeProfile = profiles[activeProfileIdx] ?? profiles[0] ?? null;

  const coreOptions = useMemo(() => {
    const names = new Set<string>(Object.keys(health?.cores ?? {}));
    for (const node of nodes) names.add(node.core_id ?? "default");
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [health?.cores, nodes]);

  const pullGroups = useMemo(() => partitionNodesForConfigPull(nodes), [nodes]);
  const multiCore = coreOptions.length > 1;

  useEffect(() => {
    if (nodes.length === 0) {
      if (pullNodeKey) setPullNodeKey("");
      return;
    }
    const exists = nodes.some((node) => nodeTargetKey(node) === pullNodeKey);
    if (!exists) {
      setPullNodeKey(pullGroups.defaultKey);
    }
  }, [nodes, pullGroups.defaultKey, pullNodeKey]);

  const filteredNodes = useMemo(() => {
    const q = nodeQuery.trim().toLowerCase();
    return nodes.filter((node) => {
      const coreId = node.core_id ?? "default";
      if (coreFilter && coreId !== coreFilter) return false;
      if (!q) return true;
      const nodeId = String(node.node_id ?? node.index);
      return coreId.toLowerCase().includes(q)
        || nodeId.includes(q)
        || (node.name ?? "").toLowerCase().includes(q);
    });
  }, [coreFilter, nodeQuery, nodes]);

  const selectedNodeSet = useMemo(() => new Set(selectedNodeKeys), [selectedNodeKeys]);

  function updateActiveProfile(patch: Partial<ScriptProfileEntry>) {
    setProfiles((prev) => prev.map((entry, idx) => (
      idx === activeProfileIdx ? { ...entry, ...patch } : entry
    )));
  }

  function handleSavePreset() {
    if (!activeProfile) return;
    const name = (presetNameInput.trim() || activeProfile.node_name.trim() || `预设 ${presets.length + 1}`).slice(0, 48);
    const next: ScriptConfigPreset[] = [
      { name, values: { ...activeProfile.script_ui }, updated_at: new Date().toISOString() },
      ...presets.filter((item) => item.name !== name),
    ];
    setPresets(next);
    saveLocalScriptPresets(next);
    setPresetNameInput("");
    setNotice({ tone: "success", text: `已保存预设「${name}」` });
  }

  function handleApplyPreset(preset: ScriptConfigPreset) {
    if (!schema || !activeProfile) return;
    updateActiveProfile({ script_ui: normalizeValuesForSchema(schema, preset.values) });
    setNotice({ tone: "info", text: `已套用预设「${preset.name}」` });
  }

  function handleDeletePreset(name: string) {
    const next = presets.filter((item) => item.name !== name);
    setPresets(next);
    saveLocalScriptPresets(next);
  }

  function handleExportJson() {
    if (!schema || profiles.length === 0) return;
    const bundle = buildScriptProfileBundle(schema, profiles);
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement("a");
      link.href = url;
      const stem = profiles.length === 1
        ? (bundle.profiles[0].node_name || "node")
        : `batch_${profiles.length}_nodes`;
      link.download = `ldp_profile_${stem.replace(/[\\/:*?"<>|]+/g, "_")}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    setNotice({ tone: "success", text: `已导出 ${profiles.length} 份配置 JSON` });
  }

  async function handleImportJsonFile(file: File) {
    if (!schema) return;
    try {
      const { profiles: imported, warnings } = parseImportedProfileBundle(await file.text(), schema);
      setProfiles(imported);
      setActiveProfileIdx(0);
      setNotice({
        tone: warnings.length > 0 ? "warning" : "success",
        text: warnings.length > 0
          ? `已导入 ${imported.length} 份配置（${warnings.join("；")}）`
          : `已导入 ${imported.length} 份配置`,
      });
    } catch (err) {
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "导入 JSON 失败" });
    }
  }

  async function handlePullFromNode() {
    if (!schema || !activeProfile || !pullNodeKey || pullingNode) return;
    const sourceNode = nodes.find((node) => nodeTargetKey(node) === pullNodeKey);
    if (!sourceNode) {
      setNotice({ tone: "warning", text: "请先选择要读取配置的节点" });
      return;
    }
    const coreId = sourceNode.core_id ?? "default";
    const nodeId = sourceNode.node_id ?? sourceNode.index;
    const nodeLabel = sourceNode.name && sourceNode.name !== String(nodeId)
      ? `节点 ${nodeId}（${sourceNode.name}）`
      : `节点 ${nodeId}`;
    const targetProfileId = activeProfile.id;
    const targetProfileName = activeProfile.node_name || `节点 ${activeProfileIdx + 1}`;
    const expectedUiSha = schema.ui_sha256;
    const reqSeq = ++pullReqSeqRef.current;
    setPullingNode(true);
    setNotice(null);
    try {
      const response = await fetchNodeScriptConfig(coreId, nodeId, selectedArtifactId || undefined);
      if (!mountedRef.current || reqSeq !== pullReqSeqRef.current) return;
      if (schemaShaRef.current !== expectedUiSha) {
        setNotice({ tone: "warning", text: "读取期间脚本版本已切换，已放弃应用旧版本读档结果" });
        return;
      }
      const outcome = resolveNodeConfigPullResult(response, schema, targetProfileName, nodeLabel);
      if (outcome.ok) {
        setProfiles((prev) => prev.map((entry) => (
          entry.id === targetProfileId ? { ...entry, script_ui: outcome.values } : entry
        )));
      }
      setNotice({ tone: outcome.tone, text: outcome.message });
      if (Boolean(sourceNode.status) !== Boolean(response.node_running)) {
        void loadNodes();
      }
    } catch (err) {
      if (!mountedRef.current || reqSeq !== pullReqSeqRef.current) return;
      setNotice({
        tone: "error",
        text: err instanceof Error ? `读取 ${nodeLabel} 失败：${err.message}` : `读取 ${nodeLabel} 脚本配置失败`,
      });
    } finally {
      if (mountedRef.current && reqSeq === pullReqSeqRef.current) setPullingNode(false);
    }
  }

  async function handleDownloadOfflineHtml() {
    setDownloadingHtml(true);
    try {
      const { filename } = await downloadStandaloneScriptConfigurator(selectedArtifactId || undefined);
      setNotice({ tone: "success", text: `已下载离线单文件配置器：${filename}` });
    } catch (err) {
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "下载离线配置器失败" });
    } finally {
      if (mountedRef.current) setDownloadingHtml(false);
    }
  }

  function togglePageKey(pageKey: string) {
    setSelectedPageKeys((prev) => {
      const next = new Set(prev);
      if (next.has(pageKey)) next.delete(pageKey);
      else next.add(pageKey);
      return next;
    });
  }

  function openBatchPushPreview() {
    if (!schema || !activeProfile) return;
    const targets = selectedNodeKeys.map((key) => {
      const sep = key.lastIndexOf(":");
      return { core_id: key.slice(0, sep), node_id: Number(key.slice(sep + 1)) };
    });
    if (targets.length === 0) {
      setNotice({ tone: "warning", text: "请先选择至少一个目标节点" });
      return;
    }
    let mergeIds: string[] | undefined;
    if (pushMode === "merge") {
      const ids = schema.pages
        .filter((page) => selectedPageKeys.has(page.key))
        .flatMap((page) => page.control_ids);
      if (ids.length === 0) {
        setNotice({ tone: "warning", text: "局部覆盖模式请先在上方页签左侧勾选至少一个页签" });
        return;
      }
      mergeIds = ids;
    }
    const payload: OpsRequest = {
      kind: "executor_config_push",
      targets,
      params: {
        config_file: schema.config_file,
        values: activeProfile.script_ui,
        mode: pushMode,
        ...(mergeIds ? { merge_ids: mergeIds } : {}),
        ...(schema.source.artifact_id ? { artifact_id: schema.source.artifact_id } : {}),
        ui_sha256: schema.ui_sha256,
        concurrency: Math.max(1, Math.min(12, concurrency)),
      },
    };
    const modeLabel = pushMode === "merge"
      ? `局部合并（仅覆盖已勾选的 ${selectedPageKeys.size} 个页签，保留其余配置）`
      : "全量覆盖该节点存档";
    setPreviewRequest({
      title: `推送脚本配置到 ${targets.length} 个节点`,
      description: `目标存档：${schema.config_file} · 写入方式：${modeLabel}`,
      confirmText: "确认提交写入队列",
      payload,
    });
  }

  if (loading && !schema) {
    return <div className="ops-empty-state">正在同步脚本 UI Schema…</div>;
  }

  if (loadError || !schema) {
    return (
      <div className="ops-empty-state is-error">
        <span>{loadError || "无法加载脚本配置 Schema"}</span>
        <button type="button" className="secondary-button" onClick={() => void loadSchema(selectedArtifactId || undefined)}>
          重试
        </button>
      </div>
    );
  }

  const xspSources = (schema.available_sources ?? []).filter((src) => src.kind === "xsp_artifact" && src.artifact_id);

  return (
    <div className="sc-tab">
      <div className="sc-topbar">
        <div className="sc-topbar-meta">
          <strong className="sc-topbar-title">脚本配置中心</strong>
          <span className="sc-meta-pill mono">
            {schema.version ? `v${schema.version}` : "已同步"} · {schema.controls.length} 项 · {schema.source.label}
          </span>
          {xspSources.length > 0 && (
            <select
              className="sc-source-select"
              aria-label="选择脚本物料版本"
              value={selectedArtifactId}
              onChange={(event) => setSelectedArtifactId(event.target.value)}
            >
              <option value="">自动（最新脚本源）</option>
              {xspSources.map((src) => (
                <option key={src.artifact_id!} value={src.artifact_id!}>{src.label}</option>
              ))}
            </select>
          )}
        </div>
        <div className="sc-topbar-actions">
          {nodes.length > 0 && (
            <div className="sc-pull-group">
              <select
                className="sc-pull-select"
                aria-label="选择要读取脚本配置的节点"
                value={pullNodeKey}
                disabled={pullingNode}
                onChange={(event) => setPullNodeKey(event.target.value)}
              >
                {pullGroups.running.length > 0 && (
                  <optgroup label={`运行中（${pullGroups.running.length}）`}>
                    {pullGroups.running.map((node) => {
                      const id = node.node_id ?? node.index;
                      const label = multiCore
                        ? `${node.core_id} #${id} ${node.name || `节点 ${id}`}`
                        : `#${id} ${node.name || `节点 ${id}`}`;
                      return <option key={nodeTargetKey(node)} value={nodeTargetKey(node)}>{label}</option>;
                    })}
                  </optgroup>
                )}
                {pullGroups.stopped.length > 0 && (
                  <optgroup label={`未运行（${pullGroups.stopped.length}）`}>
                    {pullGroups.stopped.map((node) => {
                      const id = node.node_id ?? node.index;
                      const label = multiCore
                        ? `${node.core_id} #${id} ${node.name || `节点 ${id}`}`
                        : `#${id} ${node.name || `节点 ${id}`}`;
                      return <option key={nodeTargetKey(node)} value={nodeTargetKey(node)}>{label}</option>;
                    })}
                  </optgroup>
                )}
              </select>
              <button
                type="button"
                className="secondary-button"
                disabled={!pullNodeKey || !activeProfile || pullingNode}
                onClick={() => void handlePullFromNode()}
              >
                <Download size={14} aria-hidden="true" />
                <span>{pullingNode ? "读取中…" : "从节点读取"}</span>
              </button>
            </div>
          )}
          <input
            ref={importInputRef}
            type="file"
            accept=".json,application/json"
            hidden
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) void handleImportJsonFile(file);
            }}
          />
          <button
            type="button"
            className="secondary-button"
            onClick={() => importInputRef.current?.click()}
          >
            <Upload size={14} aria-hidden="true" />
            <span>导入 JSON</span>
          </button>
          <button
            type="button"
            className="secondary-button"
            onClick={handleExportJson}
          >
            <FileJson size={14} aria-hidden="true" />
            <span>导出 JSON</span>
          </button>
          {onCloneProfiles && (
            <button
              type="button"
              className="secondary-button"
              disabled={profiles.length === 0}
              title="将当前配置方案带入「虚拟机管理」复制现有虚拟机"
              onClick={() => onCloneProfiles(profiles, schema)}
            >
              <Copy size={14} aria-hidden="true" />
              <span>去虚拟机管理克隆</span>
            </button>
          )}
          <button
            type="button"
            className="dark-button"
            disabled={downloadingHtml}
            onClick={() => void handleDownloadOfflineHtml()}
          >
            <Globe size={14} aria-hidden="true" />
            <span>{downloadingHtml ? "生成中…" : "下载离线单文件 HTML"}</span>
          </button>
          <button
            type="button"
            className="icon-button"
            title="重新同步脚本 Schema 与节点列表"
            aria-label="重新同步脚本 Schema 与节点列表"
            onClick={() => {
              void loadSchema(selectedArtifactId || undefined);
              void loadNodes();
            }}
          >
            <RefreshCw size={15} aria-hidden="true" />
          </button>
        </div>
      </div>

      {notice && (
        <div className={`sc-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
          <span>{notice.text}</span>
          {notice.tone === "success" && onOpenQueue && notice.text.includes("任务") && (
            <button type="button" className="inline-link-button" onClick={onOpenQueue}>查看任务队列 →</button>
          )}
        </div>
      )}

      <div className="sc-workspace">
        <aside className="sc-sidebar" aria-label="账号方案与本地预设">
          <div className="sc-side-block">
            <div className="sc-subhead">
              <span>账号 / 配置方案（<span className="mono">{profiles.length}</span>）</span>
              <button
                type="button"
                className="ghost-button sc-mini-btn"
                onClick={() => {
                  const next = [...profiles, createScriptProfile(schema, profiles.length + 1)];
                  setProfiles(next);
                  setActiveProfileIdx(next.length - 1);
                }}
              >
                <Plus size={12} aria-hidden="true" />
                <span>新增</span>
              </button>
            </div>
            <div className="sc-profile-list">
              {profiles.map((profile, idx) => {
                const modified = countModifiedControls(schema, profile.script_ui);
                const active = idx === activeProfileIdx;
                const displayName = profile.node_name || `节点 ${idx + 1}`;
                const accountTag = profile.account.username.trim();
                const badgeText = accountTag
                  ? `${accountTag}${modified > 0 ? ` · 改${modified}` : ""}`
                  : modified > 0
                    ? `改 ${modified}`
                    : "默认";
                return (
                  <button
                    key={profile.id}
                    type="button"
                    className={`sc-profile-item${active ? " is-active" : ""}`}
                    title={`${displayName} · ${accountTag ? `账号 ${accountTag}` : "仅挂机配置"} · 改 ${modified} 项`}
                    onClick={() => setActiveProfileIdx(idx)}
                  >
                    <span className="sc-profile-lead">
                      <span className="sc-profile-idx mono">#{idx + 1}</span>
                      <span className="sc-profile-name">{displayName}</span>
                    </span>
                    <span className={`sc-profile-sub mono${modified > 0 ? " is-modified" : ""}`}>
                      {badgeText}
                    </span>
                  </button>
                );
              })}
            </div>
            <div className="sc-side-row">
              <button
                type="button"
                className="secondary-button sc-mini-btn"
                disabled={!activeProfile}
                onClick={() => {
                  if (!activeProfile) return;
                  const next = [
                    ...profiles,
                    createScriptProfile(schema, profiles.length + 1, { script_ui: { ...activeProfile.script_ui } }),
                  ];
                  setProfiles(next);
                  setActiveProfileIdx(next.length - 1);
                }}
              >
                <Copy size={12} aria-hidden="true" />
                <span>复制方案</span>
              </button>
              <button
                type="button"
                className="ghost-button sc-mini-btn"
                disabled={profiles.length <= 1}
                onClick={() => {
                  if (profiles.length <= 1) return;
                  const next = profiles.filter((_, i) => i !== activeProfileIdx);
                  setProfiles(next);
                  setActiveProfileIdx(Math.min(activeProfileIdx, next.length - 1));
                }}
              >
                <Trash2 size={12} aria-hidden="true" />
                <span>删除</span>
              </button>
            </div>
          </div>

          <div className="sc-side-block">
            <div className="sc-subhead">
              <span>本地预设模板</span>
            </div>
            <div className="sc-side-row">
              <input
                type="text"
                value={presetNameInput}
                placeholder="输入预设名"
                aria-label="新预设名称"
                onChange={(event) => setPresetNameInput(event.target.value)}
              />
              <button type="button" className="secondary-button sc-mini-btn" onClick={handleSavePreset}>
                <Save size={12} aria-hidden="true" />
                <span>存预设</span>
              </button>
            </div>
            {presets.length === 0 ? (
              <div className="sc-empty-hint">暂无预设，配好一套后可一键存为模板复用。</div>
            ) : (
              <div className="sc-preset-list">
                {presets.map((preset) => (
                  <div key={preset.name} className="sc-preset-row">
                    <button
                      type="button"
                      className="secondary-button sc-mini-btn sc-preset-apply"
                      onClick={() => handleApplyPreset(preset)}
                    >
                      {preset.name}
                    </button>
                    <button
                      type="button"
                      className="icon-button sc-icon-mini"
                      title={`删除预设 ${preset.name}`}
                      aria-label={`删除预设 ${preset.name}`}
                      onClick={() => handleDeletePreset(preset.name)}
                    >
                      <Trash2 size={12} aria-hidden="true" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </aside>

        <div className="sc-main">
          {activeProfile && (
            <>
              <section className="sc-account-strip" aria-label="账号与节点基础信息">
                <label className="sc-field-row">
                  <span className="sc-field-label">节点名称 / 备注</span>
                  <input
                    type="text"
                    value={activeProfile.node_name}
                    placeholder="例如：大号 1"
                    onChange={(event) => updateActiveProfile({ node_name: event.target.value })}
                  />
                </label>
                <label className="sc-field-row">
                  <span className="sc-field-label">游戏账号（仅改配置可留空）</span>
                  <input
                    type="text"
                    autoComplete="off"
                    value={activeProfile.account.username}
                    placeholder="导出或建号登号用"
                    onChange={(event) => updateActiveProfile({
                      account: { ...activeProfile.account, username: event.target.value },
                    })}
                  />
                </label>
                <label className="sc-field-row">
                  <span className="sc-field-label">游戏密码（仅导本地 JSON，不入库）</span>
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={activeProfile.account.password}
                    placeholder="留空则不自动登号"
                    onChange={(event) => updateActiveProfile({
                      account: { ...activeProfile.account, password: event.target.value },
                    })}
                  />
                </label>
                <label className="sc-field-row">
                  <span className="sc-field-label">期望运行计划 ID（可选）</span>
                  <input
                    type="text"
                    value={activeProfile.plan_id}
                    placeholder="例如：main"
                    onChange={(event) => updateActiveProfile({ plan_id: event.target.value })}
                  />
                </label>
              </section>

              <ScriptConfigEditor
                schema={schema}
                values={activeProfile.script_ui}
                onChange={(nextValues) => updateActiveProfile({ script_ui: nextValues })}
                partialMode={pushMode === "merge"}
                selectedPageKeys={selectedPageKeys}
                onTogglePageKey={togglePageKey}
              />

              <section className="sc-push-panel" aria-label="批量推送到已有节点">
                <div className="sc-push-head">
                  <div>
                    <strong className="sc-topbar-title">批量推送到已有节点</strong>
                    <span className="sc-push-sub">将当前选中方案写入目标节点的 {schema.config_file}</span>
                  </div>
                  <div className="sc-push-controls">
                    <div className="sc-seg" role="group" aria-label="写入模式">
                      <button
                        type="button"
                        className={pushMode === "replace" ? "is-active" : ""}
                        aria-pressed={pushMode === "replace"}
                        onClick={() => setPushMode("replace")}
                      >
                        全量覆盖
                      </button>
                      <button
                        type="button"
                        className={pushMode === "merge" ? "is-active" : ""}
                        aria-pressed={pushMode === "merge"}
                        onClick={() => setPushMode("merge")}
                      >
                        仅覆盖勾选页签
                      </button>
                    </div>
                    <label className="sc-inline-num">
                      <span>并发</span>
                      <input
                        type="number"
                        min={1}
                        max={12}
                        value={concurrency}
                        onChange={(event) => setConcurrency(Math.max(1, Math.min(12, Number(event.target.value) || 1)))}
                      />
                    </label>
                    <button
                      type="button"
                      className="primary-button"
                      disabled={selectedNodeKeys.length === 0}
                      onClick={openBatchPushPreview}
                    >
                      <Send size={14} aria-hidden="true" />
                      <span>推送至 {selectedNodeKeys.length} 台节点</span>
                    </button>
                  </div>
                </div>

                <div className="sc-node-filter-bar">
                  <select
                    aria-label="按核心筛选节点"
                    value={coreFilter}
                    onChange={(event) => setCoreFilter(event.target.value)}
                  >
                    <option value="">全部核心</option>
                    {coreOptions.map((coreId) => (
                      <option key={coreId} value={coreId}>{coreId}</option>
                    ))}
                  </select>
                  <div className="sc-search-wrap">
                    <Search size={13} aria-hidden="true" />
                    <input
                      type="text"
                      value={nodeQuery}
                      placeholder="按编号或名称筛选节点"
                      aria-label="筛选节点"
                      onChange={(event) => setNodeQuery(event.target.value)}
                    />
                  </div>
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn"
                    onClick={() => setSelectedNodeKeys(Array.from(new Set([...selectedNodeKeys, ...filteredNodes.map(nodeTargetKey)])))}
                  >
                    全选当前 ({filteredNodes.length})
                  </button>
                  <button
                    type="button"
                    className="ghost-button sc-mini-btn"
                    onClick={() => setSelectedNodeKeys([])}
                  >
                    清空选择
                  </button>
                </div>

                <div className="sc-node-grid">
                  {filteredNodes.map((node) => {
                    const key = nodeTargetKey(node);
                    const checked = selectedNodeSet.has(key);
                    return (
                      <button
                        key={key}
                        type="button"
                        className={`sc-node-chip${checked ? " is-selected" : ""}`}
                        aria-pressed={checked}
                        onClick={() => setSelectedNodeKeys((prev) => (
                          prev.includes(key) ? prev.filter((item) => item !== key) : [...prev, key]
                        ))}
                      >
                        <span className="mono">{node.node_id ?? node.index}</span>
                        <span className="sc-node-chip-name">{node.name || `节点 ${node.node_id ?? node.index}`}</span>
                      </button>
                    );
                  })}
                </div>
              </section>
            </>
          )}
        </div>
      </div>

      {previewRequest && (
        <OpsPreviewConfirmModal
          title={previewRequest.title}
          description={previewRequest.description}
          confirmText={previewRequest.confirmText}
          payload={previewRequest.payload}
          onClose={() => setPreviewRequest(null)}
          onSubmitted={(jobIds) => {
            setPreviewRequest(null);
            const count = jobIds.length || 1;
            setNotice({ tone: "success", text: `已提交 ${count} 个脚本配置推送任务` });
            onOpsChanged?.();
          }}
        />
      )}
    </div>
  );
}
