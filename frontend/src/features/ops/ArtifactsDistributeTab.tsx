import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Package,
  RefreshCw,
  Search,
  Send,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { fetchNodes, isAbortError } from "../../api";
import type { NodeInfo } from "../../types";
import { ModalShell } from "../shared/ui";
import { deleteOpsArtifact, fetchOpsArtifacts, uploadOpsArtifact } from "./api";
import {
  ARTIFACT_DISPLAY_NAME_MAX_LENGTH,
  ARTIFACT_NOTE_MAX_LENGTH,
  formatArtifactError,
  formatArtifactSize,
  formatOpsCompactTimestamp,
  formatOpsTimestamp,
  formatShortJobId,
  formatShortSha256,
  getApkMetadata,
  getScriptExt,
  isApkArtifact,
  isLatestRequest,
  buildApkInstallPayload,
  buildExecutorScriptPushPayload,
  validateArtifactFile,
} from "./logic";
import {
  DEFAULT_APK_DISTRIBUTION_OPTIONS,
  DEFAULT_SCRIPT_DISTRIBUTION_OPTIONS,
  OpsApkOptionsPanel,
  OpsPreviewConfirmModal,
  OpsScriptOptionsPanel,
  type ApkDistributionOptions,
  type ScriptDistributionOptions,
} from "./OpsJobCreatorModal";
import type {
  ApkToolsStatus,
  OpsArtifact,
  OpsHealthResponse,
  OpsRequest,
} from "./types";

function nodeTargetKey(node: NodeInfo): string {
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  return `${coreId}:${nodeId}`;
}

export function ArtifactsDistributeTab({
  health,
  onOpenQueue,
  onOpsChanged,
}: {
  health: OpsHealthResponse | null;
  onOpenQueue?: () => void;
  onOpsChanged?: () => void;
}) {
  const [artifacts, setArtifacts] = useState<OpsArtifact[]>([]);
  const [apkTools, setApkTools] = useState<ApkToolsStatus>({ available: true, missing: [] });
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState("");

  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [nodesLoading, setNodesLoading] = useState(true);
  const [nodesError, setNodesError] = useState("");

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [displayName, setDisplayName] = useState("");
  const [note, setNote] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadElapsedSec, setUploadElapsedSec] = useState(0);
  const [uploadError, setUploadError] = useState("");

  const [selectedArtifactId, setSelectedArtifactId] = useState<string>("");
  const [coreFilter, setCoreFilter] = useState<string>("");
  const [nodeQuery, setNodeQuery] = useState<string>("");
  const [selectedNodeKeys, setSelectedNodeKeys] = useState<string[]>([]);
  const [concurrency, setConcurrency] = useState<number>(4);
  const [apkOptions, setApkOptions] = useState<ApkDistributionOptions>(DEFAULT_APK_DISTRIBUTION_OPTIONS);
  const [scriptOptions, setScriptOptions] = useState<ScriptDistributionOptions>(DEFAULT_SCRIPT_DISTRIBUTION_OPTIONS);

  const [previewRequest, setPreviewRequest] = useState<{
    title: string;
    description: string;
    confirmText: string;
    payload: OpsRequest;
  } | null>(null);

  const [deleteTarget, setDeleteTarget] = useState<OpsArtifact | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState("");

  const [notice, setNotice] = useState<{
    tone: "success" | "info" | "warning";
    text: string;
    showQueueLink?: boolean;
  } | null>(null);

  const mountedRef = useRef(true);
  const listControllerRef = useRef<AbortController | null>(null);
  const listRequestIdRef = useRef(0);
  const nodesControllerRef = useRef<AbortController | null>(null);
  const uploadControllerRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const distributeSectionRef = useRef<HTMLElement | null>(null);
  const prevSelectedArtifactIdRef = useRef<string>("");

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      listControllerRef.current?.abort();
      nodesControllerRef.current?.abort();
      uploadControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!uploading) {
      setUploadElapsedSec(0);
      return;
    }
    const started = Date.now();
    const timer = window.setInterval(() => {
      if (mountedRef.current) {
        setUploadElapsedSec(Math.floor((Date.now() - started) / 1000));
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [uploading]);

  const loadArtifacts = useCallback(async (options: { silent?: boolean } = {}) => {
    listControllerRef.current?.abort();
    const controller = new AbortController();
    listControllerRef.current = controller;
    const requestId = ++listRequestIdRef.current;

    if (!options.silent && mountedRef.current) {
      setRefreshing(true);
    }

    try {
      const response = await fetchOpsArtifacts(controller.signal);
      if (!mountedRef.current || !isLatestRequest(requestId, listRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      setArtifacts(response.items);
      setApkTools(response.apk_tools);
      setLoadError("");
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(requestId, listRequestIdRef.current, controller.signal.aborted)) {
        return;
      }
      setLoadError(formatArtifactError(err, "list"));
    } finally {
      if (mountedRef.current && requestId === listRequestIdRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, []);

  const loadNodes = useCallback(async () => {
    nodesControllerRef.current?.abort();
    const controller = new AbortController();
    nodesControllerRef.current = controller;
    setNodesLoading(true);
    setNodesError("");
    try {
      const response = await fetchNodes(controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      const sorted = [...response.nodes].sort((left, right) => {
        const coreCmp = (left.core_id ?? "default").localeCompare(right.core_id ?? "default");
        if (coreCmp !== 0) return coreCmp;
        return (left.node_id ?? left.index) - (right.node_id ?? right.index);
      });
      setNodes(sorted);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setNodesError(err instanceof Error ? err.message : "节点列表读取失败");
    } finally {
      if (mountedRef.current && nodesControllerRef.current === controller) {
        setNodesLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadArtifacts();
    void loadNodes();
  }, [loadArtifacts, loadNodes]);

  useEffect(() => {
    if (selectedArtifactId && artifacts.some((item) => item.id === selectedArtifactId)) {
      prevSelectedArtifactIdRef.current = selectedArtifactId;
      return;
    }
    const previousId = prevSelectedArtifactIdRef.current;
    const preferred = apkTools.available
      ? artifacts[0]
      : artifacts.find((item) => !isApkArtifact(item)) ?? artifacts[0];
    const nextId = preferred?.id ?? "";
    if (previousId && previousId !== nextId) {
      setApkOptions((current) => ({
        ...current,
        confirmEnableInstanceRoot: false,
        autoGrantRootDialog: false,
      }));
      setScriptOptions((current) => ({
        ...current,
        cleanupDuplicateCopies: false,
      }));
    }
    prevSelectedArtifactIdRef.current = nextId;
    setSelectedArtifactId(nextId);
  }, [apkTools.available, artifacts, selectedArtifactId]);

  const selectedArtifact = useMemo(
    () => artifacts.find((item) => item.id === selectedArtifactId) ?? null,
    [artifacts, selectedArtifactId],
  );

  const apkCount = useMemo(() => artifacts.filter(isApkArtifact).length, [artifacts]);
  const scriptCount = artifacts.length - apkCount;

  const coreOptions = useMemo(() => {
    const names = new Set<string>(Object.keys(health?.cores ?? {}));
    for (const node of nodes) {
      names.add(node.core_id ?? "default");
    }
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [health?.cores, nodes]);

  const filteredNodes = useMemo(() => {
    const trimmed = nodeQuery.trim().toLowerCase();
    return nodes.filter((node) => {
      const coreId = node.core_id ?? "default";
      if (coreFilter && coreId !== coreFilter) return false;
      if (!trimmed) return true;
      const nodeId = String(node.node_id ?? node.index);
      return coreId.toLowerCase().includes(trimmed)
        || nodeId.includes(trimmed)
        || `${coreId}:${nodeId}`.toLowerCase().includes(trimmed)
        || (node.name ?? "").toLowerCase().includes(trimmed);
    });
  }, [coreFilter, nodeQuery, nodes]);

  const selectedSet = useMemo(() => new Set(selectedNodeKeys), [selectedNodeKeys]);
  const filteredKeys = useMemo(() => filteredNodes.map(nodeTargetKey), [filteredNodes]);

  const fileValidation = useMemo(() => {
    if (!selectedFile) return null;
    return validateArtifactFile(selectedFile, {
      apkToolsAvailable: apkTools.available,
      missingTools: apkTools.missing,
    });
  }, [apkTools.available, apkTools.missing, selectedFile]);

  function pickFile(file: File | null) {
    setUploadError("");
    setSelectedFile(file);
    if (!file) return;
    const validation = validateArtifactFile(file, {
      apkToolsAvailable: apkTools.available,
      missingTools: apkTools.missing,
    });
    if (!validation.ok) {
      setUploadError(validation.message);
    }
  }

  function clearSelectedFile() {
    setSelectedFile(null);
    setUploadError("");
    if (fileInputRef.current) fileInputRef.current.value = "";
  }

  async function handleUpload(event: React.FormEvent) {
    event.preventDefault();
    if (!selectedFile || uploading) return;
    const validation = validateArtifactFile(selectedFile, {
      apkToolsAvailable: apkTools.available,
      missingTools: apkTools.missing,
    });
    if (!validation.ok) {
      setUploadError(validation.message);
      return;
    }

    uploadControllerRef.current?.abort();
    const controller = new AbortController();
    uploadControllerRef.current = controller;
    setUploading(true);
    setUploadError("");

    try {
      const created = await uploadOpsArtifact({
        file: selectedFile,
        filename: validation.filename,
        kind: validation.kind,
        display_name: displayName.trim() || undefined,
        note: note.trim() || undefined,
        signal: controller.signal,
      });
      if (!mountedRef.current) return;
      setSelectedFile(null);
      setDisplayName("");
      setNote("");
      if (fileInputRef.current) fileInputRef.current.value = "";
      setSelectedArtifactId(created.id);
      setNotice({
        tone: "success",
        text: `已入库物料「${created.display_name}」（${formatArtifactSize(created.size_bytes)} · ${formatShortSha256(created.sha256, 8)}）。`,
      });
      await loadArtifacts({ silent: true });
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAbortError(err)) {
        setUploadError("");
        setNotice({ tone: "info", text: "已取消上传。" });
      } else {
        setUploadError(formatArtifactError(err, "upload"));
      }
    } finally {
      if (mountedRef.current && uploadControllerRef.current === controller) {
        uploadControllerRef.current = null;
        setUploading(false);
      }
    }
  }

  function cancelUpload() {
    uploadControllerRef.current?.abort();
  }

  function handleSelectForDistribute(artifact: OpsArtifact) {
    setSelectedArtifactId(artifact.id);
    distributeSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function openDeleteDialog(artifact: OpsArtifact) {
    setDeleteError("");
    setDeleteTarget(artifact);
  }

  async function confirmDelete() {
    if (!deleteTarget || deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError("");
    try {
      await deleteOpsArtifact(deleteTarget.id);
      if (!mountedRef.current) return;
      const removedId = deleteTarget.id;
      const removedName = deleteTarget.display_name;
      setDeleteTarget(null);
      if (removedId === selectedArtifactId) {
        setApkOptions((current) => ({
          ...current,
          confirmEnableInstanceRoot: false,
          autoGrantRootDialog: false,
        }));
        setScriptOptions((current) => ({
          ...current,
          cleanupDuplicateCopies: false,
        }));
      }
      setNotice({ tone: "info", text: `已删除物料「${removedName}」。` });
      await loadArtifacts({ silent: true });
    } catch (err) {
      if (mountedRef.current) {
        setDeleteError(formatArtifactError(err, "delete"));
      }
    } finally {
      if (mountedRef.current) setDeleteBusy(false);
    }
  }

  function toggleNode(key: string) {
    setSelectedNodeKeys((current) =>
      current.includes(key) ? current.filter((item) => item !== key) : [...current, key],
    );
  }

  function selectAllFiltered() {
    setSelectedNodeKeys((current) => [...new Set([...current, ...filteredKeys])]);
  }

  function invertFiltered() {
    const filterSet = new Set(filteredKeys);
    setSelectedNodeKeys((current) => {
      const next = new Set(current);
      for (const key of filterSet) {
        if (next.has(key)) next.delete(key);
        else next.add(key);
      }
      return [...next];
    });
  }

  function clearSelection() {
    setSelectedNodeKeys([]);
  }

  function openPreview() {
    if (!selectedArtifact || selectedNodeKeys.length === 0) return;
    if (isApkArtifact(selectedArtifact) && !apkTools.available) return;

    const targets = selectedNodeKeys
      .map((key) => {
        const splitIdx = key.lastIndexOf(":");
        if (splitIdx <= 0) return null;
        const core_id = key.slice(0, splitIdx);
        const node_id = Number(key.slice(splitIdx + 1));
        if (!Number.isInteger(node_id) || node_id < 0) return null;
        return { core_id, node_id };
      })
      .filter((item): item is { core_id: string; node_id: number } => item !== null);
    if (targets.length === 0) return;

    const isApk = isApkArtifact(selectedArtifact);
    const payload = isApk
      ? buildApkInstallPayload({
          artifact: selectedArtifact,
          targets,
          grantBasicPermissions: apkOptions.grantBasicPermissions,
          checkOrEnableRoot: apkOptions.checkOrEnableRoot,
          confirmEnableInstanceRoot: apkOptions.confirmEnableInstanceRoot,
          autoGrantRootDialog: apkOptions.autoGrantRootDialog,
          concurrency,
        })
      : buildExecutorScriptPushPayload({
          artifact: selectedArtifact,
          targets,
          setAsSelected: scriptOptions.setAsSelected,
          cleanupDuplicateCopies: scriptOptions.cleanupDuplicateCopies,
          concurrency,
        });

    setPreviewRequest({
      title: isApk ? "预检 APK 批量安装 / 更新" : "预检 XX_Executor 脚本批量推送",
      description: `${selectedArtifact.display_name} → ${targets.length} 台节点（并发上限 ${concurrency}）`,
      confirmText: isApk ? "确认下发 APK 任务" : "确认下发脚本任务",
      payload,
    });
  }

  const selectedIsApk = selectedArtifact ? isApkArtifact(selectedArtifact) : false;
  const distributeBlockedBySdk = Boolean(selectedArtifact && selectedIsApk && !apkTools.available);
  const canOpenPreview = Boolean(selectedArtifact && selectedNodeKeys.length > 0 && !distributeBlockedBySdk);

  return (
    <div className="ops-artifacts">
      {notice && (
        <div className={`ops-notice is-${notice.tone}`} role="status">
          <div className="ops-notice-content">
            <span>{notice.text}</span>
            {notice.showQueueLink && onOpenQueue && (
              <button
                className="secondary-button ops-inline-retry"
                type="button"
                onClick={onOpenQueue}
              >
                前往任务队列
              </button>
            )}
          </div>
          <button
            className="ops-notice-dismiss"
            type="button"
            title="关闭提示"
            aria-label="关闭提示"
            onClick={() => setNotice(null)}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Top Summary Strip */}
      <div className="ops-summary-strip">
        <div className="ops-summary-lead">
          <h2 className="ops-section-title">物料与分发</h2>
          <div className="ops-summary-metrics tabular-nums">
            <span>物料总数 <strong>{artifacts.length}</strong></span>
            <span>APK <strong>{apkCount}</strong></span>
            <span>脚本 <strong>{scriptCount}</strong></span>
          </div>
          <span className={`ops-breakaway-chip ${apkTools.available ? "is-verified" : "is-blocked"}`}>
            <span className={`sq ${apkTools.available ? "green" : "red"}`} aria-hidden="true" />
            <span>{apkTools.available ? "APK 工具就绪" : "APK 工具缺失"}</span>
          </span>
        </div>
        <div className="ops-summary-actions">
          <button
            className={`secondary-button ops-compact-btn ${refreshing ? "is-refreshing" : ""}`.trim()}
            type="button"
            disabled={refreshing}
            onClick={() => {
              void loadArtifacts();
              void loadNodes();
            }}
          >
            <RefreshCw size={14} aria-hidden="true" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      {/* SDK Tool Missing Degraded Banner */}
      {!apkTools.available && (
        <div className="ops-inline-warning" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            后端缺少 Android SDK 工具
            {apkTools.missing.length > 0 ? `：${apkTools.missing.join("、")}` : ""}
            。当前仅禁用 <strong>.apk</strong> 上传与安装，<strong>.xsp / .lua</strong> 脚本上传与分发照常可用。
          </span>
        </div>
      )}

      {/* Section 1: Artifact Library & Streaming Binary Upload */}
      <section className="ops-section" aria-labelledby="ops-artifacts-lib-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-artifacts-lib-heading" className="ops-opt-heading">物料版本库</h3>
            <span className="ops-cursor-hint">原始二进制流式上传（APK ≤ 300 MiB · 脚本 ≤ 64 MiB）</span>
          </div>
        </div>

        <form className="ops-upload-bar" onSubmit={(event) => void handleUpload(event)}>
          <div
            className={`ops-upload-dropzone ${dragActive ? "is-drag" : ""} ${selectedFile ? "has-file" : ""}`.trim()}
            onDragOver={(event) => {
              event.preventDefault();
              if (!uploading) setDragActive(true);
            }}
            onDragLeave={() => setDragActive(false)}
            onDrop={(event) => {
              event.preventDefault();
              setDragActive(false);
              if (uploading) return;
              const file = event.dataTransfer.files?.[0] ?? null;
              if (file) pickFile(file);
            }}
          >
            <input
              ref={fileInputRef}
              className="ops-file-input-hidden"
              type="file"
              accept={apkTools.available ? ".apk,.xsp,.lua" : ".xsp,.lua"}
              aria-label="选择物料文件"
              disabled={uploading}
              onChange={(event) => pickFile(event.target.files?.[0] ?? null)}
            />
            <Upload size={16} aria-hidden="true" />
            <div className="ops-upload-drop-copy">
              {selectedFile ? (
                <>
                  <strong className="mono">{selectedFile.name}</strong>
                  <span className="tabular-nums">{formatArtifactSize(selectedFile.size)}</span>
                </>
              ) : (
                <>
                  <strong>拖拽文件至此，或点击选择</strong>
                  <span>
                    {apkTools.available
                      ? "支持 .apk / .xsp / .lua（严格小写后缀）"
                      : "仅支持 .xsp / .lua（APK 工具缺失已禁 .apk）"}
                  </span>
                </>
              )}
            </div>
            <div className="ops-upload-drop-actions">
              <button
                className="secondary-button ops-compact-btn"
                type="button"
                disabled={uploading}
                onClick={() => fileInputRef.current?.click()}
              >
                {selectedFile ? "更换文件" : "选择文件"}
              </button>
              {selectedFile && !uploading && (
                <button
                  className="ghost-button ops-icon-close"
                  type="button"
                  title="清除已选文件"
                  aria-label="清除已选文件"
                  onClick={clearSelectedFile}
                >
                  <X size={14} aria-hidden="true" />
                </button>
              )}
            </div>
          </div>

          <div className="ops-upload-meta-row">
            <label className="ops-filter-field ops-upload-field">
              <span>显示名（可选）</span>
              <input
                className="ops-input"
                type="text"
                maxLength={ARTIFACT_DISPLAY_NAME_MAX_LENGTH}
                placeholder="默认使用文件名"
                value={displayName}
                disabled={uploading}
                onChange={(event) => setDisplayName(event.target.value)}
              />
            </label>
            <label className="ops-filter-field ops-upload-note-field">
              <span>备注（可选）</span>
              <input
                className="ops-input"
                type="text"
                maxLength={ARTIFACT_NOTE_MAX_LENGTH}
                placeholder="版本说明或变更摘要"
                value={note}
                disabled={uploading}
                onChange={(event) => setNote(event.target.value)}
              />
            </label>
            <div className="ops-upload-submit-group">
              {uploading ? (
                <>
                  <span className="ops-upload-progress mono tabular-nums">上传中 {uploadElapsedSec}s</span>
                  <button
                    className="danger-button ops-compact-btn"
                    type="button"
                    onClick={cancelUpload}
                  >
                    取消上传
                  </button>
                </>
              ) : (
                <button
                  className="primary-button ops-compact-btn"
                  type="submit"
                  disabled={!selectedFile || !fileValidation?.ok}
                >
                  上传入库
                </button>
              )}
            </div>
          </div>

          {uploadError && (
            <div className="ops-upload-error" role="alert">
              <AlertTriangle size={14} aria-hidden="true" />
              <span>{uploadError}</span>
            </div>
          )}
        </form>

        {loadError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{loadError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadArtifacts()}
            >
              重试
            </button>
          </div>
        )}

        {loading ? (
          <div className="ops-skeleton-rows" aria-label="正在加载物料库">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : artifacts.length === 0 ? (
          <div className="ops-empty-state ops-empty-compact">
            <Package size={16} aria-hidden="true" />
            <p>物料版本库为空，上传 .apk、.xsp 或 .lua 文件后即可跨 Core 预拉缓存并批量分发。</p>
          </div>
        ) : (
          <div className="ops-artifact-table" role="table" aria-label="物料版本库清单">
            <div className="ops-artifact-head" role="row">
              <span role="columnheader">类型</span>
              <span role="columnheader">名称与备注</span>
              <span role="columnheader">解析摘要</span>
              <span role="columnheader">哈希 / 体积</span>
              <span role="columnheader">最近成功部署</span>
              <span role="columnheader">操作</span>
            </div>
            {artifacts.map((artifact) => {
              const isApk = isApkArtifact(artifact);
              const apkMeta = getApkMetadata(artifact);
              const isSelected = selectedArtifactId === artifact.id;
              const deploy = artifact.latest_deployment;
              const disableDistribute = isApk && !apkTools.available;

              return (
                <div
                  key={artifact.id}
                  role="row"
                  className={`ops-artifact-row ${isSelected ? "is-selected" : ""}`.trim()}
                >
                  <span className="ops-artifact-cell" role="cell" data-label="类型">
                    <span className={`ops-kind-chip mono ${isApk ? "is-apk" : "is-script"}`}>
                      {artifact.kind.toUpperCase()}
                    </span>
                  </span>

                  <span className="ops-artifact-cell ops-artifact-name" role="cell" data-label="名称">
                    <strong>{artifact.display_name}</strong>
                    <span className="mono">{artifact.filename}</span>
                    {artifact.note && <em className="ops-artifact-note">{artifact.note}</em>}
                  </span>

                  <span className="ops-artifact-cell ops-artifact-meta tabular-nums" role="cell" data-label="解析">
                    {apkMeta ? (
                      <>
                        <span className="mono">{apkMeta.package_name}</span>
                        <span className="mono">
                          {apkMeta.version_name} ({apkMeta.version_code}) · API ≥ {apkMeta.min_sdk}
                        </span>
                        <span className="ops-artifact-sub mono">
                          ABI {apkMeta.supported_abis.join("/") || "noarch"} · 已按 API {apkMeta.verified_for_api} 验签
                        </span>
                      </>
                    ) : (
                      <span className="mono">脚本扩展名 {getScriptExt(artifact)}</span>
                    )}
                  </span>

                  <span className="ops-artifact-cell ops-artifact-hash tabular-nums" role="cell" data-label="哈希/体积">
                    <span className="mono" title={artifact.sha256}>
                      {formatShortSha256(artifact.sha256, 12)}
                    </span>
                    <span className="ops-artifact-sub mono">
                      {formatArtifactSize(artifact.size_bytes)} · {formatOpsCompactTimestamp(artifact.uploaded_at)}
                    </span>
                  </span>

                  <span className="ops-artifact-cell ops-artifact-deploy tabular-nums" role="cell" data-label="最近部署">
                    {deploy ? (
                      <>
                        <span className="mono">{deploy.core_id} · {deploy.success_count} 台</span>
                        <span className="ops-artifact-sub mono" title={formatOpsTimestamp(deploy.finished_at)}>
                          {formatShortJobId(deploy.job_id)} · {formatOpsCompactTimestamp(deploy.finished_at)}
                        </span>
                      </>
                    ) : (
                      <span className="ops-readonly-mark">尚未部署</span>
                    )}
                  </span>

                  <span className="ops-artifact-cell ops-artifact-actions" role="cell">
                    <button
                      className={isSelected ? "dark-button ops-row-btn" : "secondary-button ops-row-btn"}
                      type="button"
                      disabled={disableDistribute}
                      title={disableDistribute ? "缺少 Android SDK 工具，暂禁 APK 分发" : "选择此物料进行分发"}
                      onClick={() => handleSelectForDistribute(artifact)}
                    >
                      <Send size={12} aria-hidden="true" />
                      <span>分发</span>
                    </button>
                    <button
                      className="ghost-button ops-row-btn ops-artifact-delete-btn"
                      type="button"
                      title={`删除物料 ${artifact.display_name}`}
                      aria-label={`删除物料 ${artifact.display_name}`}
                      onClick={() => openDeleteDialog(artifact)}
                    >
                      <Trash2 size={13} aria-hidden="true" />
                    </button>
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Section 2: Unified Batch Distribution Composer */}
      <section
        ref={distributeSectionRef}
        className="ops-section ops-queue-section ops-distribute-section"
        aria-labelledby="ops-distribute-heading"
      >
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-distribute-heading" className="ops-opt-heading">统一分发</h3>
            <span className="ops-cursor-hint">先跨 Core 预拉缓存（不占 VM 槽），再按维护并发下发</span>
          </div>
        </div>

        <div className="ops-distribute-body">
          <div className="ops-distribute-controls">
            <label className="ops-filter-field ops-distribute-artifact-field">
              <span>选择物料</span>
              <select
                className="ops-select"
                value={selectedArtifactId}
                disabled={artifacts.length === 0}
                onChange={(event) => setSelectedArtifactId(event.target.value)}
              >
                {artifacts.length === 0 && <option value="">请先上传物料</option>}
                {artifacts.map((artifact) => {
                  const isApk = isApkArtifact(artifact);
                  const apkMeta = getApkMetadata(artifact);
                  const meta = apkMeta
                    ? `${apkMeta.package_name} ${apkMeta.version_name}`
                    : getScriptExt(artifact);
                  return (
                    <option key={artifact.id} value={artifact.id}>
                      [{artifact.kind.toUpperCase()}] {artifact.display_name} — {meta}
                      {isApk && !apkTools.available ? "（SDK 工具缺失不可用）" : ""}
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="ops-filter-field ops-filter-narrow">
              <span>维护并发</span>
              <input
                className="ops-input tabular-nums"
                type="number"
                min={1}
                max={12}
                value={concurrency}
                onChange={(event) => {
                  const parsed = Math.floor(Number(event.target.value));
                  if (Number.isFinite(parsed)) {
                    setConcurrency(Math.min(12, Math.max(1, parsed)));
                  }
                }}
              />
            </label>

            <div className="ops-distribute-submit">
              <button
                className="primary-button ops-compact-btn"
                type="button"
                disabled={!canOpenPreview}
                title={
                  !selectedArtifact
                    ? "请先选择物料"
                    : distributeBlockedBySdk
                      ? "缺少 Android SDK 工具，APK 安装已禁用"
                      : selectedNodeKeys.length === 0
                        ? "请先选择至少一个目标节点"
                        : "调用预检并打开确认弹窗"
                }
                onClick={openPreview}
              >
                <Send size={13} aria-hidden="true" />
                <span>预检并分发（{selectedNodeKeys.length} 台）</span>
              </button>
            </div>
          </div>

          {selectedArtifact && (
            selectedIsApk ? (
              <OpsApkOptionsPanel
                value={apkOptions}
                disabled={distributeBlockedBySdk}
                onChange={setApkOptions}
              />
            ) : (
              <OpsScriptOptionsPanel
                value={scriptOptions}
                onChange={setScriptOptions}
              />
            )
          )}

          {/* Cross-Core Node Selector */}
          <div className="ops-target-picker">
            <div className="ops-target-toolbar">
              <div className="ops-target-filters">
                <label className="ops-filter-field">
                  <span>筛选 Core</span>
                  <select
                    className="ops-select"
                    value={coreFilter}
                    onChange={(event) => setCoreFilter(event.target.value)}
                  >
                    <option value="">全部 Core</option>
                    {coreOptions.map((coreId) => (
                      <option key={coreId} value={coreId}>{coreId}</option>
                    ))}
                  </select>
                </label>
                <label className="ops-filter-field ops-filter-keyword">
                  <span>检索节点</span>
                  <div className="ops-search-input-wrap">
                    <Search size={13} aria-hidden="true" />
                    <input
                      className="ops-input"
                      type="search"
                      placeholder="输入编号、名称或 core:id"
                      value={nodeQuery}
                      onChange={(event) => setNodeQuery(event.target.value)}
                    />
                  </div>
                </label>
              </div>
              <div className="ops-target-actions">
                <span className="ops-cursor-hint tabular-nums">已选 {selectedNodeKeys.length} / {nodes.length} 台</span>
                <button
                  className="ghost-button ops-compact-btn"
                  type="button"
                  disabled={filteredKeys.length === 0}
                  onClick={selectAllFiltered}
                >
                  全选当前
                </button>
                <button
                  className="ghost-button ops-compact-btn"
                  type="button"
                  disabled={filteredKeys.length === 0}
                  onClick={invertFiltered}
                >
                  反选当前
                </button>
                <button
                  className="ghost-button ops-compact-btn"
                  type="button"
                  disabled={selectedNodeKeys.length === 0}
                  onClick={clearSelection}
                >
                  清空
                </button>
              </div>
            </div>

            {nodesError && (
              <div className="ops-inline-error" role="alert">
                <AlertTriangle size={15} aria-hidden="true" />
                <span>节点读取失败：{nodesError}</span>
              </div>
            )}

            {nodesLoading ? (
              <div className="ops-skeleton-rows" aria-label="正在加载节点列表">
                <div className="ops-skeleton-line" />
              </div>
            ) : filteredNodes.length === 0 ? (
              <div className="ops-group-empty">没有匹配当前筛选条件的目标节点。</div>
            ) : (
              <div className="ops-target-grid" role="group" aria-label="选择分发目标节点">
                {filteredNodes.map((node) => {
                  const key = nodeTargetKey(node);
                  const coreId = node.core_id ?? "default";
                  const nodeId = node.node_id ?? node.index;
                  const checked = selectedSet.has(key);
                  const online = health?.cores?.[coreId]?.online;
                  return (
                    <label
                      key={key}
                      className={`ops-target-item ${checked ? "is-selected" : ""}`.trim()}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleNode(key)}
                      />
                      <span className="ops-target-item-body">
                        <strong className="mono">{coreId}:{nodeId}</strong>
                        <span>{node.name || `节点 ${nodeId}`}</span>
                      </span>
                      <span className="ops-target-item-state mono">
                        {online === false ? "Core 离线" : node.state}
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      </section>

      {/* Preview & Confirm Modal for Inline Batch Distribution */}
      {previewRequest && (
        <OpsPreviewConfirmModal
          title={previewRequest.title}
          description={previewRequest.description}
          confirmText={previewRequest.confirmText}
          payload={previewRequest.payload}
          onClose={() => setPreviewRequest(null)}
          onSubmitted={(jobIds, batchGroupId) => {
            setPreviewRequest(null);
            setNotice({
              tone: "success",
              text: `已创建分发批次 ${formatShortJobId(batchGroupId)}（共 ${jobIds.length} 个主任务：${jobIds.map(formatShortJobId).join("、")}）。`,
              showQueueLink: true,
            });
            onOpsChanged?.();
          }}
        />
      )}

      {/* In-app Delete Artifact Confirmation Modal */}
      {deleteTarget && (
        <ModalShell
          className="small"
          onClose={() => {
            if (!deleteBusy) setDeleteTarget(null);
          }}
        >
          <div className="modal-header">
            <div>
              <h2>确认删除物料</h2>
              <p className="mono">{deleteTarget.display_name} · {formatShortSha256(deleteTarget.sha256, 12)}</p>
            </div>
          </div>
          <div className="ops-restart-impact">
            <p>
              仅当无未结束运维任务引用此物料时才允许删除；若存在同摘要的其他版本或在途下载，底层 blob 将被安全保留。
            </p>
          </div>
          {deleteError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{deleteError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              data-modal-focus
              disabled={deleteBusy}
              onClick={() => setDeleteTarget(null)}
            >
              取消
            </button>
            <button
              className="danger-button"
              type="button"
              disabled={deleteBusy}
              onClick={() => void confirmDelete()}
            >
              {deleteBusy ? "删除中..." : "确认删除"}
            </button>
          </div>
        </ModalShell>
      )}
    </div>
  );
}
