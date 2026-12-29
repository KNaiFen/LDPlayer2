import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  Copy,
  Eye,
  EyeOff,
  FileJson,
  KeyRound,
  Layers,
  RefreshCw,
  Search,
  SlidersHorizontal,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { fetchSettingsConfig } from "../../api";
import type { SchedulePlanConfig } from "../../types";
import { ModalShell } from "../shared/ui";
import { AccountLoginModal, type AccountLoginTargetNode } from "./AccountLoginModal";
import {
  createLoginCredentialSession,
  createOpsJobs,
  fetchConfigGuard,
  fetchLoginTemplates,
  fetchScriptConfigSchema,
  mutateConfigGuard,
  previewOpsJobs,
  revokeLoginCredentialSession,
} from "./api";
import {
  ConfigGuardEditModal,
  ConfigGuardStatusChip,
  type ConfigGuardEditModalItem,
} from "./ConfigGuardShared";
import { OpsPreviewConfirmModal, OpsPreviewSummary } from "./OpsJobCreatorModal";
import {
  attachVmCloneVaultAndLoginParams,
  buildVmRemovePayload,
  canEditConfigGuardItem,
  canRemoveVmItem,
  formatConfigGuardError,
  formatConfigGuardFlags,
  formatConfigGuardSpec,
  formatOpsQueueError,
  getConfigGuardEditBlockReason,
  getVmRemoveBlockReason,
  isConfigGuardEditBlockedByRunning,
  isLatestRequest,
  isTemplateUnattendedReady,
  matchesVmManagerFilter,
  summarizeConfigGuardActionResult,
  type VmManagerFilter,
} from "./logic";
import {
  DEFAULT_VM_CLONE_NAME_TEMPLATE,
  VM_CLONE_BATCH_MAX,
  buildBatchVmCloneEntries,
  buildQuickBatchVmClonePayload,
  buildVmCloneBatchPayload,
  countModifiedControls,
  createScriptProfile,
  hasBatchVmCloneIdPlaceholder,
  hasBatchVmCloneNumberPlaceholder,
  loadLocalScriptPresets,
  normalizeValuesForSchema,
  parseImportedProfileBundle,
  predictNextVmCloneIds,
  resolveCloneSourceNodeId,
  resolveEffectiveVmCloneAutoRelogin,
  type ScriptConfigPreset,
  type ScriptProfileEntry,
  type ScriptUiSchema,
} from "./scriptConfigLogic";
import type {
  LoginTemplate,
  OpsHealthResponse,
  OpsPreviewResponse,
  OpsRequest,
  VmConfigGuardInspectResponse,
  VmConfigGuardItem,
  VmConfigGuardPatch,
} from "./types";

type VmNotice = {
  tone: "info" | "success" | "warning" | "error";
  text: string;
  failures?: Array<{ node_id: number; reason: string }>;
  showQueueLink?: boolean;
};

type VmCloneDraftRow = {
  id: string;
  name: string;
  plan_id: string;
  automation_enabled: boolean;
  account_username: string;
  account_password: string;
  has_password: boolean;
  preset_label: string;
  script_ui: Record<string, string> | null;
};

const VM_FILTER_TABS: ReadonlyArray<{ id: VmManagerFilter; label: string }> = [
  { id: "all", label: "全部" },
  { id: "ldp", label: "已登记 LDP" },
  { id: "unregistered", label: "未登记" },
  { id: "running", label: "运行中" },
  { id: "stopped", label: "已停机" },
];

export type VmManagerCloneHandoff = {
  profiles: ScriptProfileEntry[];
  schema: ScriptUiSchema;
  preferredCoreId?: string;
  nonce: number;
};

type VmCloneMode = "single" | "batch" | "bundle";

const BATCH_COUNT_PRESETS = [3, 5, 10, 20] as const;

function formatBatchPreviewSeries(names: readonly string[], hasDynamicToken: boolean): string {
  if (names.length === 0) return "";
  if (names.length > 1 && !hasDynamicToken) {
    return `全部命名为「${names[0]}」（未含 {id}/{number}，不会自动编号）`;
  }
  if (names.length <= 5) return names.join("、");
  return `${names.slice(0, 3).join("、")} … ${names[names.length - 1]}`;
}

function suggestNextVmName(items: ReadonlyArray<VmConfigGuardItem>): string {
  const nextId = predictNextVmCloneIds(items.map((item) => item.node_id), 1)[0] ?? 1;
  return `节点 ${nextId}`;
}

export function VmManagerTab({
  health,
  cloneHandoff = null,
  onConsumeCloneHandoff,
  onOpenQueue,
  onOpsChanged,
}: {
  health: OpsHealthResponse | null;
  cloneHandoff?: VmManagerCloneHandoff | null;
  onConsumeCloneHandoff?: () => void;
  onOpenQueue?: () => void;
  onOpsChanged?: () => void;
}) {
  const coreIds = useMemo(
    () => Object.keys(health?.cores ?? {}).sort((a, b) => a.localeCompare(b)),
    [health?.cores],
  );
  const [selectedCoreId, setSelectedCoreId] = useState<string>(() => coreIds[0] ?? "");
  const [inspect, setInspect] = useState<VmConfigGuardInspectResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<VmManagerFilter>("all");
  const [query, setQuery] = useState("");
  const [selectedIds, setSelectedIds] = useState<number[]>([]);
  const [mutating, setMutating] = useState(false);
  const [notice, setNotice] = useState<VmNotice | null>(null);

  const [editItems, setEditItems] = useState<ConfigGuardEditModalItem[] | null>(null);
  const [cloneModalState, setCloneModalState] = useState<{
    preferredSourceNodeId: number | null;
    initialMode?: VmCloneMode;
    fromHandoff?: boolean;
    initialProfiles?: ScriptProfileEntry[] | null;
    initialSchema?: ScriptUiSchema | null;
  } | null>(null);
  const [removeModalItems, setRemoveModalItems] = useState<VmConfigGuardItem[] | null>(null);
  const [loginModalTarget, setLoginModalTarget] = useState<AccountLoginTargetNode | null>(null);
  const [previewRequest, setPreviewRequest] = useState<{
    title: string;
    description: string;
    confirmText: string;
    payload: OpsRequest;
    kindLabel: string;
    ephemeralCredentialSessionId?: string | null;
  } | null>(null);

  const [plans, setPlans] = useState<SchedulePlanConfig[]>([]);
  const [schema, setSchema] = useState<ScriptUiSchema | null>(null);

  const mountedRef = useRef(true);
  const scanControllerRef = useRef<AbortController | null>(null);
  const scanReqIdRef = useRef(0);
  const handledHandoffNonceRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      scanControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (coreIds.length === 0) return;
    if (!selectedCoreId || !coreIds.includes(selectedCoreId)) {
      setSelectedCoreId(coreIds[0]);
    }
  }, [coreIds, selectedCoreId]);

  const loadInspect = useCallback(async (targetCoreId: string) => {
    scanControllerRef.current?.abort();
    if (!targetCoreId) {
      setInspect(null);
      setError("");
      return;
    }
    const controller = new AbortController();
    scanControllerRef.current = controller;
    const reqId = ++scanReqIdRef.current;
    setLoading(true);
    setError("");
    try {
      const response = await fetchConfigGuard(targetCoreId, null, controller.signal);
      if (!mountedRef.current || !isLatestRequest(reqId, scanReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setInspect(response);
      setError("");
      const availableIds = new Set(response.items.map((item) => item.node_id));
      setSelectedIds((current) => current.filter((id) => availableIds.has(id)));
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(reqId, scanReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setError(formatConfigGuardError(err, "inspect"));
    } finally {
      if (mountedRef.current && reqId === scanReqIdRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    setSelectedIds([]);
    setFilter("all");
    setQuery("");
    setNotice(null);
    setEditItems(null);
    setRemoveModalItems(null);
    setInspect(null);
    if (selectedCoreId) {
      void loadInspect(selectedCoreId);
    }
  }, [loadInspect, selectedCoreId]);

  useEffect(() => {
    let active = true;
    void fetchSettingsConfig()
      .then((res) => {
        if (active) setPlans(res.config.scheduler.plans ?? []);
      })
      .catch(() => {
        // Keep plan selection optional if settings fetch fails.
      });
    void fetchScriptConfigSchema()
      .then((res) => {
        if (active) setSchema(res);
      })
      .catch(() => {
        // Keep script schema lazy-loadable inside clone modal.
      });
    return () => { active = false; };
  }, []);

  const inspectForCurrentCore = inspect && inspect.core_id === selectedCoreId ? inspect : null;
  const isCurrentCoreScanning = Boolean(selectedCoreId) && (loading || (!inspectForCurrentCore && !error));
  const allItems = inspectForCurrentCore?.items ?? [];
  const cloneableItems = useMemo(
    () => allItems.filter((item) => item.config_exists !== false && item.status !== "missing"),
    [allItems],
  );
  const defaultSourceNodeId = useMemo(
    () => resolveCloneSourceNodeId(allItems, null),
    [allItems],
  );

  const appliedHandoffCoreNonceRef = useRef(0);
  useEffect(() => {
    if (!cloneHandoff) {
      appliedHandoffCoreNonceRef.current = 0;
      handledHandoffNonceRef.current = 0;
      return;
    }
    if (cloneHandoff.nonce !== appliedHandoffCoreNonceRef.current) {
      appliedHandoffCoreNonceRef.current = cloneHandoff.nonce;
      if (cloneHandoff.preferredCoreId && coreIds.includes(cloneHandoff.preferredCoreId)) {
        setSelectedCoreId(cloneHandoff.preferredCoreId);
        if (cloneHandoff.preferredCoreId !== selectedCoreId) {
          return;
        }
      }
    }
    if (cloneHandoff.nonce === handledHandoffNonceRef.current) return;
    if (!selectedCoreId || isCurrentCoreScanning || !inspectForCurrentCore) return;
    if (!inspectForCurrentCore.online || !inspectForCurrentCore.supported || cloneableItems.length === 0) {
      return;
    }
    handledHandoffNonceRef.current = cloneHandoff.nonce;
    setCloneModalState({
      preferredSourceNodeId: defaultSourceNodeId,
      fromHandoff: true,
      initialProfiles: cloneHandoff.profiles,
      initialSchema: cloneHandoff.schema,
    });
  }, [
    cloneHandoff,
    cloneableItems.length,
    coreIds,
    defaultSourceNodeId,
    inspectForCurrentCore,
    isCurrentCoreScanning,
    selectedCoreId,
  ]);

  const handoffWaiting = Boolean(cloneHandoff && !cloneModalState);
  const coreHealth = selectedCoreId ? health?.cores?.[selectedCoreId] ?? null : null;
  const coreOnline = Boolean(coreHealth?.online);
  const canOperate = Boolean(inspectForCurrentCore?.online && inspectForCurrentCore?.supported && !mutating);
  const editSupported = Boolean(inspectForCurrentCore?.online && inspectForCurrentCore?.supported && inspectForCurrentCore?.edit_supported === true);
  const renameSupported = Boolean(editSupported && inspectForCurrentCore?.rename_supported === true);

  const counts = useMemo(() => ({
    all: allItems.length,
    ldp: allItems.filter((item) => item.configured_in_ldp).length,
    unregistered: allItems.filter((item) => !item.configured_in_ldp).length,
    running: allItems.filter((item) => item.running === true).length,
    stopped: allItems.filter((item) => item.running !== true).length,
  }), [allItems]);

  const filteredItems = useMemo(
    () => allItems.filter((item) => matchesVmManagerFilter(item, filter, query)),
    [allItems, filter, query],
  );

  const itemById = useMemo(
    () => new Map(allItems.map((item) => [item.node_id, item])),
    [allItems],
  );

  const selectedItems = useMemo(
    () => selectedIds.map((id) => itemById.get(id)).filter((item): item is VmConfigGuardItem => Boolean(item)),
    [itemById, selectedIds],
  );

  const selectedEditableItems = useMemo(
    () => selectedItems.filter(canEditConfigGuardItem),
    [selectedItems],
  );
  const selectedEditBlockedRunningItems = useMemo(
    () => selectedItems.filter(isConfigGuardEditBlockedByRunning),
    [selectedItems],
  );
  const selectedRemovableItems = useMemo(
    () => selectedItems.filter(canRemoveVmItem),
    [selectedItems],
  );

  const visibleAllSelected = filteredItems.length > 0
    && filteredItems.every((item) => selectedIds.includes(item.node_id));

  function toggleRowSelection(nodeId: number) {
    setSelectedIds((current) =>
      current.includes(nodeId) ? current.filter((id) => id !== nodeId) : [...current, nodeId].sort((a, b) => a - b),
    );
  }

  function toggleVisibleSelection() {
    if (visibleAllSelected) {
      const visibleSet = new Set(filteredItems.map((item) => item.node_id));
      setSelectedIds((current) => current.filter((id) => !visibleSet.has(id)));
      return;
    }
    const merged = new Set([...selectedIds, ...filteredItems.map((item) => item.node_id)]);
    setSelectedIds([...merged].sort((a, b) => a - b));
  }

  async function executeUpdateConfig(nodeIds: number[], configPatch: VmConfigGuardPatch) {
    if (!selectedCoreId || nodeIds.length === 0 || mutating) return;
    setMutating(true);
    setNotice(null);
    try {
      const result = await mutateConfigGuard(selectedCoreId, {
        action: "update_config",
        node_ids: nodeIds,
        config_patch: configPatch,
      });
      if (!mountedRef.current) return;
      const summary = summarizeConfigGuardActionResult(result);
      setNotice({
        tone: summary.tone,
        text: summary.text,
        failures: summary.failures,
      });
      setSelectedIds([]);
      setEditItems(null);
      await loadInspect(selectedCoreId);
      onOpsChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setEditItems(null);
      setNotice({
        tone: "error",
        text: formatConfigGuardError(err, "action"),
      });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  if (coreIds.length === 0) {
    return (
      <section className="ops-section">
        <div className="ops-empty-state">
          <p>暂无已配置的 Core 节点，请先在设置中配置并连接 Core。</p>
        </div>
      </section>
    );
  }

  return (
    <div className="ops-optimizer">
      <div className="ops-summary-strip ops-optimizer-toolbar">
        <div className="ops-summary-lead">
          <h2 className="ops-section-title">虚拟机管理</h2>
          <label className="ops-inline-core-select">
            <span>目标 Core</span>
            <select
              className="ops-select"
              value={selectedCoreId}
              onChange={(event) => setSelectedCoreId(event.target.value)}
            >
              {coreIds.map((id) => (
                <option key={id} value={id}>{id}</option>
              ))}
            </select>
          </label>
          <span className={`ops-online-chip ${coreOnline ? "is-online" : "is-offline"}`}>
            <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
            <span>{coreOnline ? "在线" : "离线"}</span>
          </span>
        </div>
        <div className="ops-opt-actions">
          <button
            className="primary-button ops-compact-btn"
            type="button"
            disabled={!canOperate || cloneableItems.length === 0}
            onClick={() => setCloneModalState({ preferredSourceNodeId: defaultSourceNodeId, initialMode: "single" })}
          >
            <Copy size={13} aria-hidden="true" />
            <span>复制虚拟机</span>
          </button>
          <button
            className="secondary-button ops-compact-btn"
            type="button"
            disabled={!canOperate || cloneableItems.length === 0}
            onClick={() => setCloneModalState({ preferredSourceNodeId: defaultSourceNodeId, initialMode: "batch" })}
          >
            <Layers size={13} aria-hidden="true" />
            <span>批量复制</span>
          </button>
          <button
            className={`secondary-button ops-compact-btn ${loading ? "is-refreshing" : ""}`.trim()}
            type="button"
            disabled={loading || mutating}
            onClick={() => void loadInspect(selectedCoreId)}
          >
            <RefreshCw size={13} aria-hidden="true" />
            <span>扫描虚拟机</span>
          </button>
        </div>
      </div>

      <section className="ops-section ops-opt-section ops-vm-section" aria-labelledby="ops-vm-list-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-vm-list-heading" className="ops-opt-heading">宿主机雷电虚拟机</h3>
            <span className="ops-vm-count-hint mono tabular-nums">
              共 {counts.all} 台 · 已登记 LDP {counts.ldp} · 未登记 {counts.unregistered} · 运行中 {counts.running}
            </span>
          </div>
        </div>

        {handoffWaiting && cloneHandoff && (
          <div className="ops-notice ops-vm-handoff-banner is-info" role="status">
            <div className="ops-notice-content ops-cg-notice-content">
              <div className="ops-vm-notice-row">
                <strong>待克隆方案已保留（{cloneHandoff.profiles.length} 份）</strong>
                <span>
                  {isCurrentCoreScanning
                    ? `正在扫描 ${selectedCoreId} 的可克隆源机，确认后自动打开克隆向导…`
                    : error
                      ? `${selectedCoreId} 扫描失败，请切换目标 Core 或重试扫描。`
                      : inspectForCurrentCore && !inspectForCurrentCore.online
                        ? `${selectedCoreId} 当前离线，请切换在线 Core 或等待上线。`
                        : inspectForCurrentCore && !inspectForCurrentCore.supported
                          ? `${selectedCoreId} 版本不支持克隆，请切换其他 Core。`
                          : `${selectedCoreId} 暂无可克隆源机，请切换其他 Core 或重试扫描。`}
                </span>
              </div>
            </div>
            <div className="ops-vm-handoff-actions">
              <label className="ops-inline-core-select">
                <span>目标 Core</span>
                <select
                  className="ops-select"
                  value={selectedCoreId}
                  onChange={(event) => setSelectedCoreId(event.target.value)}
                >
                  {coreIds.map((id) => (
                    <option key={id} value={id}>{id}</option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="secondary-button ops-compact-btn"
                disabled={isCurrentCoreScanning}
                onClick={() => void loadInspect(selectedCoreId)}
              >
                重试扫描
              </button>
              <button
                type="button"
                className="ghost-button ops-compact-btn"
                onClick={() => onConsumeCloneHandoff?.()}
              >
                取消交接
              </button>
            </div>
          </div>
        )}

        {notice && (
          <div className={`ops-notice ops-cg-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
            <div className="ops-notice-content ops-cg-notice-content">
              <div className="ops-vm-notice-row">
                <span>{notice.text}</span>
                {notice.showQueueLink && onOpenQueue && (
                  <button type="button" className="inline-link-button" onClick={onOpenQueue}>
                    查看任务队列 →
                  </button>
                )}
              </div>
              {notice.failures && notice.failures.length > 0 && (
                <div className="ops-cg-failure-list mono">
                  {notice.failures.slice(0, 10).map((failure) => (
                    <span key={failure.node_id}>#{failure.node_id}：{failure.reason}</span>
                  ))}
                  {notice.failures.length > 10 && <span>…其余 {notice.failures.length - 10} 台失败</span>}
                </div>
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

        {error && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{error}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadInspect(selectedCoreId)}
            >
              重试
            </button>
          </div>
        )}

        {loading && !inspect ? (
          <div className="ops-skeleton-rows ops-cg-skeleton" aria-label="正在扫描宿主机虚拟机">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : inspect && !inspect.online ? (
          <div className="ops-cg-empty-state">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{coreOnline ? "Core 连接尚未就绪，暂无法扫描宿主机虚拟机。" : "Core 当前离线，上线后可管理宿主机虚拟机。"}</span>
          </div>
        ) : inspect && !inspect.supported ? (
          <div className="ops-cg-empty-state">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>当前连接的 Core 版本不支持虚拟机扫描与管理（需升级 Core）。</span>
          </div>
        ) : inspect && allItems.length === 0 ? (
          <div className="ops-group-empty">未扫描到任何雷电虚拟机实例。</div>
        ) : inspect ? (
          <>
            <div className="ops-cg-filter-bar">
              <div className="ops-cg-filter-tabs" role="tablist" aria-label="虚拟机筛选">
                {VM_FILTER_TABS.map((tab) => {
                  const isActive = filter === tab.id;
                  return (
                    <button
                      key={tab.id}
                      type="button"
                      role="tab"
                      aria-selected={isActive}
                      className={`ops-cg-filter-tab ${isActive ? "active" : ""}`.trim()}
                      onClick={() => setFilter(tab.id)}
                    >
                      <span>{tab.label}</span>
                      <em className="tabular-nums">{counts[tab.id]}</em>
                    </button>
                  );
                })}
              </div>
              <div className="sc-search-wrap ops-vm-search">
                <Search size={13} aria-hidden="true" />
                <input
                  type="text"
                  value={query}
                  placeholder="按编号或名称筛选虚拟机"
                  aria-label="筛选虚拟机"
                  onChange={(event) => setQuery(event.target.value)}
                />
              </div>
            </div>

            <div className="ops-cg-batch-bar">
              <div className="ops-cg-batch-lead">
                <span className="ops-cursor-hint tabular-nums">已选 {selectedIds.length} 台</span>
                {selectedIds.length > 0 && (
                  <button
                    className="ghost-button ops-compact-btn"
                    type="button"
                    disabled={mutating}
                    onClick={() => setSelectedIds([])}
                  >
                    清空
                  </button>
                )}
              </div>
              <div className="ops-cg-batch-actions">
                <button
                  className="dark-button ops-compact-btn"
                  type="button"
                  disabled={!canOperate || !editSupported || selectedEditableItems.length === 0}
                  title={!editSupported
                    ? "当前 Core 版本不支持在线修改虚拟机配置，请升级 Core"
                    : selectedEditBlockedRunningItems.length > 0 && selectedEditableItems.length === 0
                      ? `所选 ${selectedEditBlockedRunningItems.length} 台虚拟机正在运行（需先停机后再修改）`
                      : "修改所选停机虚拟机的配置（单台可改名，多台可批量改 CPU/内存/分辨率等）"}
                  onClick={() => setEditItems(selectedItems)}
                >
                  <SlidersHorizontal size={13} aria-hidden="true" />
                  <span>修改配置{selectedEditableItems.length > 0 ? ` (${selectedEditableItems.length})` : ""}</span>
                </button>
                <button
                  className="danger-button ops-compact-btn"
                  type="button"
                  disabled={!canOperate || selectedRemovableItems.length === 0 || selectedRemovableItems.length > 20}
                  title={selectedRemovableItems.length > 20
                    ? `单批最多删除 20 台虚拟机（当前已选 ${selectedRemovableItems.length} 台），请分批操作`
                    : selectedItems.length > 0 && selectedRemovableItems.length === 0
                      ? "所选虚拟机均不可删除（0 号基础机不可删除，运行中需先停机）"
                      : "永久删除所选停机虚拟机（自动排除 0 号基础机与运行中虚拟机）"}
                  onClick={() => setRemoveModalItems(selectedRemovableItems)}
                >
                  <Trash2 size={13} aria-hidden="true" />
                  <span>删除虚拟机{selectedRemovableItems.length > 0 ? ` (${selectedRemovableItems.length})` : ""}</span>
                </button>
              </div>
            </div>

            {filteredItems.length === 0 ? (
              <div className="ops-group-empty">当前筛选条件下无匹配虚拟机。</div>
            ) : (
              <div className="ops-cg-table ops-vm-table" role="table" aria-label="宿主机虚拟机列表">
                <div className="ops-cg-head ops-vm-head" role="row">
                  <span className="ops-cg-check-col" role="columnheader">
                    <input
                      type="checkbox"
                      aria-label="全选当前筛选虚拟机"
                      checked={visibleAllSelected}
                      onChange={toggleVisibleSelection}
                    />
                  </span>
                  <span role="columnheader">虚拟机</span>
                  <span role="columnheader">LDP 登记</span>
                  <span role="columnheader">运行与守护</span>
                  <span role="columnheader">硬件规格</span>
                  <span className="ops-cg-action-col" role="columnheader">操作</span>
                </div>
                {filteredItems.map((item) => {
                  const checked = selectedIds.includes(item.node_id);
                  const summary = item.current_summary ?? item.summary ?? null;
                  const vmName = summary?.player_name || `leidian${item.node_id}`;
                  const specText = formatConfigGuardSpec(summary);
                  const specFlags = formatConfigGuardFlags(summary);
                  const missingOnHost = item.config_exists === false || item.status === "missing";
                  const editable = canEditConfigGuardItem(item);
                  const editBlockedReason = editable ? "" : getConfigGuardEditBlockReason(item);
                  const removable = canRemoveVmItem(item);
                  const removeBlockedReason = removable ? "" : getVmRemoveBlockReason(item);

                  return (
                    <div className={`ops-cg-item ${checked ? "is-selected" : ""}`.trim()} key={item.node_id} role="rowgroup">
                      <div className="ops-cg-row ops-vm-row" role="row">
                        <span className="ops-cg-cell ops-cg-check-col" role="cell">
                          <input
                            type="checkbox"
                            aria-label={`选择虚拟机 #${item.node_id} ${vmName}`}
                            checked={checked}
                            onChange={() => toggleRowSelection(item.node_id)}
                          />
                        </span>
                        <span className="ops-cg-cell ops-cg-node-cell" role="cell" data-label="虚拟机">
                          <span className="ops-cg-node-main">
                            <strong className="mono">#{String(item.node_id).padStart(2, "0")}</strong>
                            <span className="ops-cg-node-name" title={vmName}>{vmName}</span>
                            {item.node_id === 0 && <span className="ops-vm-tag is-template">模板基线</span>}
                          </span>
                        </span>
                        <span className="ops-cg-cell ops-vm-ldp-cell" role="cell" data-label="LDP 登记">
                          {item.configured_in_ldp ? (
                            <span className="ops-vm-ldp-info">
                              <span className="ops-vm-tag is-registered">已登记</span>
                              {item.ldp_name && item.ldp_name !== vmName && (
                                <span className="ops-cg-node-sub" title={item.ldp_name}>节点名：{item.ldp_name}</span>
                              )}
                            </span>
                          ) : (
                            <span className="ops-vm-tag is-unregistered">未登记</span>
                          )}
                        </span>
                        <span className="ops-cg-cell ops-vm-state-cell" role="cell" data-label="运行与守护">
                          {missingOnHost ? (
                            <span className="ops-vm-run-pill is-stopped">
                              <span className="sq gray" aria-hidden="true" />
                              <span>实机缺失</span>
                            </span>
                          ) : (
                            <span className={`ops-vm-run-pill ${item.running === true ? "is-running" : "is-stopped"}`}>
                              <span className={`sq ${item.running === true ? "green" : "gray"}`} aria-hidden="true" />
                              <span>{item.running === true ? "运行中" : "已停机"}</span>
                            </span>
                          )}
                          <ConfigGuardStatusChip status={item.status} />
                        </span>
                        <span className="ops-cg-cell ops-cg-spec-cell" role="cell" data-label="硬件规格">
                          <span className="mono">{specText}</span>
                          {specFlags.length > 0 && (
                            <span className="ops-cg-spec-flags">{specFlags.join(" · ")}</span>
                          )}
                        </span>
                        <span className="ops-cg-cell ops-cg-action-col" role="cell" data-label="操作">
                          <button
                            className="secondary-button ops-row-btn ops-cg-row-btn"
                            type="button"
                            disabled={!canOperate || missingOnHost}
                            title={missingOnHost ? "宿主机配置文件缺失，不可作为复制源" : `基于虚拟机 #${item.node_id} 复制新虚拟机`}
                            onClick={() => setCloneModalState({ preferredSourceNodeId: item.node_id })}
                          >
                            复制
                          </button>
                          {item.configured_in_ldp && !missingOnHost && (
                            <button
                              className="secondary-button ops-row-btn ops-cg-row-btn"
                              type="button"
                              disabled={!canOperate}
                              title="使用登号动作模板对该节点执行自动登号"
                              onClick={() => setLoginModalTarget({
                                core_id: selectedCoreId,
                                node_id: item.node_id,
                                name: item.ldp_name || vmName,
                              })}
                            >
                              <KeyRound size={12} aria-hidden="true" />
                              <span>登号</span>
                            </button>
                          )}
                          {editSupported && (
                            <button
                              className="secondary-button ops-row-btn ops-cg-row-btn"
                              type="button"
                              disabled={!canOperate || !editable}
                              title={editable ? "修改虚拟机名称与硬件配置" : editBlockedReason}
                              aria-label={editable ? `修改虚拟机 #${item.node_id} 配置` : `修改虚拟机 #${item.node_id}（${editBlockedReason}）`}
                              onClick={() => {
                                if (editable) setEditItems([item]);
                              }}
                            >
                              修改
                            </button>
                          )}
                          <button
                            className="danger-button ops-row-btn ops-cg-row-btn"
                            type="button"
                            disabled={!canOperate || !removable}
                            title={removable ? "删除该雷电虚拟机" : removeBlockedReason}
                            aria-label={removable ? `删除虚拟机 #${item.node_id}` : `删除虚拟机 #${item.node_id}（${removeBlockedReason}）`}
                            onClick={() => {
                              if (removable) setRemoveModalItems([item]);
                            }}
                          >
                            删除
                          </button>
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </>
        ) : null}
      </section>

      {editItems && selectedCoreId && createPortal(
        <ConfigGuardEditModal
          coreId={selectedCoreId}
          items={editItems}
          busy={mutating}
          renameSupported={renameSupported}
          onCancel={() => {
            if (!mutating) setEditItems(null);
          }}
          onSubmit={(nodeIds, patch) => void executeUpdateConfig(nodeIds, patch)}
        />,
        document.body,
      )}

      {cloneModalState && selectedCoreId && createPortal(
        <VmCloneModal
          coreId={selectedCoreId}
          coreIds={coreIds}
          onSelectCore={(nextCoreId) => setSelectedCoreId(nextCoreId)}
          inspect={inspectForCurrentCore}
          scanning={isCurrentCoreScanning}
          scanError={error}
          onRetryScan={() => void loadInspect(selectedCoreId)}
          preferredSourceNodeId={cloneModalState.preferredSourceNodeId}
          initialMode={cloneModalState.initialMode}
          initialProfiles={cloneModalState.initialProfiles ?? null}
          initialSchema={cloneModalState.initialSchema ?? null}
          plans={plans}
          schema={schema}
          onSchemaLoaded={setSchema}
          onClose={() => {
            const wasHandoff = Boolean(cloneModalState.fromHandoff);
            setCloneModalState(null);
            if (wasHandoff) onConsumeCloneHandoff?.();
          }}
          onSubmitted={(jobIds) => {
            const wasHandoff = Boolean(cloneModalState.fromHandoff);
            const count = jobIds.length || 1;
            setCloneModalState(null);
            if (wasHandoff) onConsumeCloneHandoff?.();
            setSelectedIds([]);
            setNotice({
              tone: "success",
              text: `已提交 ${count} 个复制虚拟机任务`,
              showQueueLink: true,
            });
            onOpsChanged?.();
          }}
        />,
        document.body,
      )}

      {removeModalItems && selectedCoreId && createPortal(
        <VmRemoveModal
          coreId={selectedCoreId}
          items={removeModalItems}
          onClose={() => setRemoveModalItems(null)}
          onConfirm={(autoUnregisterNodes) => {
            const ids = removeModalItems.map((item) => item.node_id);
            const payload = buildVmRemovePayload({
              coreId: selectedCoreId,
              nodeIds: ids,
              autoUnregisterNodes,
            });
            const idList = ids.slice(0, 12).map((id) => `#${id}`).join("、");
            setRemoveModalItems(null);
            setPreviewRequest({
              title: `永久删除 ${ids.length} 台雷电虚拟机`,
              description: [
                `目标核心：${selectedCoreId}`,
                `待删除：${idList}${ids.length > 12 ? ` 等 ${ids.length} 台` : ""}`,
                autoUnregisterNodes ? "同步注销 LDP 节点登记与代理映射" : "仅删除底层虚拟机（保留 LDP 登记）",
              ].join(" · "),
              confirmText: "确认提交删除任务",
              payload,
              kindLabel: "删除虚拟机",
            });
          }}
        />,
        document.body,
      )}

      {loginModalTarget && (
        <AccountLoginModal
          target={loginModalTarget}
          onClose={() => setLoginModalTarget(null)}
          onSubmitted={() => {
            setNotice({
              tone: "success",
              text: `已提交节点 #${loginModalTarget.node_id} 的自动登号任务`,
              showQueueLink: true,
            });
            onOpsChanged?.();
          }}
        />
      )}

      {previewRequest && (
        <OpsPreviewConfirmModal
          title={previewRequest.title}
          description={previewRequest.description}
          confirmText={previewRequest.confirmText}
          payload={previewRequest.payload}
          onClose={() => {
            if (previewRequest.ephemeralCredentialSessionId) {
              void revokeLoginCredentialSession(previewRequest.ephemeralCredentialSessionId).catch(() => {});
            }
            setPreviewRequest(null);
          }}
          onSubmitted={(jobIds) => {
            const count = jobIds.length || 1;
            const kindLabel = previewRequest.kindLabel;
            setPreviewRequest(null);
            setSelectedIds([]);
            setNotice({
              tone: "success",
              text: `已提交 ${count} 个${kindLabel}任务`,
              showQueueLink: true,
            });
            onOpsChanged?.();
          }}
        />
      )}
    </div>
  );
}

function VmCloneModal({
  coreId,
  coreIds,
  onSelectCore,
  inspect,
  scanning,
  scanError,
  onRetryScan,
  preferredSourceNodeId,
  initialMode,
  initialProfiles,
  initialSchema,
  plans,
  schema,
  onSchemaLoaded,
  onClose,
  onSubmitted,
}: {
  coreId: string;
  coreIds: string[];
  onSelectCore: (nextCoreId: string) => void;
  inspect: VmConfigGuardInspectResponse | null;
  scanning: boolean;
  scanError: string;
  onRetryScan: () => void;
  preferredSourceNodeId: number | null;
  initialMode?: VmCloneMode;
  initialProfiles: ScriptProfileEntry[] | null;
  initialSchema: ScriptUiSchema | null;
  plans: SchedulePlanConfig[];
  schema: ScriptUiSchema | null;
  onSchemaLoaded: (next: ScriptUiSchema) => void;
  onClose: () => void;
  onSubmitted: (jobIds: string[], batchGroupId: string) => void;
}) {
  const presets = useMemo<ScriptConfigPreset[]>(() => loadLocalScriptPresets(), []);
  const items = inspect?.items ?? [];
  const cloneableItems = useMemo(
    () => items.filter((item) => item.config_exists !== false && item.status !== "missing"),
    [items],
  );
  const canUseSource = Boolean(!scanning && inspect?.online && inspect?.supported && cloneableItems.length > 0);
  const [sourceNodeId, setSourceNodeId] = useState<number | null>(() => (
    canUseSource ? resolveCloneSourceNodeId(items, preferredSourceNodeId) : null
  ));
  const [mode, setMode] = useState<VmCloneMode>(() => (
    initialProfiles && initialProfiles.length > 0
      ? "bundle"
      : initialMode ?? "single"
  ));

  // Sync sourceNodeId whenever target Core scan completes or cloneable list changes.
  useEffect(() => {
    if (!canUseSource) {
      setSourceNodeId(null);
      return;
    }
    setSourceNodeId((current) => resolveCloneSourceNodeId(items, current ?? preferredSourceNodeId));
  }, [canUseSource, coreId, items, preferredSourceNodeId]);

  // Single-copy state
  const [singleName, setSingleName] = useState<string>(() => suggestNextVmName(items));
  const [singleNodeName, setSingleNodeName] = useState<string>("");
  const [singlePlanId, setSinglePlanId] = useState<string>("");
  const [singlePresetName, setSinglePresetName] = useState<string>("");
  const [singleAccount, setSingleAccount] = useState<string>("");
  const [singlePassword, setSinglePassword] = useState<string>("");
  const [showSinglePassword, setShowSinglePassword] = useState(false);

  // Batch-copy state
  const [batchCountText, setBatchCountText] = useState<string>("5");
  const [batchVmTemplate, setBatchVmTemplate] = useState<string>(DEFAULT_VM_CLONE_NAME_TEMPLATE);
  const [batchNodeTemplate, setBatchNodeTemplate] = useState<string>("");
  const [batchNumberStartText, setBatchNumberStartText] = useState<string>("1");
  const [batchPlanId, setBatchPlanId] = useState<string>("");
  const [batchPresetName, setBatchPresetName] = useState<string>("");
  const [batchAutomationEnabled, setBatchAutomationEnabled] = useState<boolean>(false);

  // Imported / handoff bundle rows
  const [bundleRows, setBundleRows] = useState<VmCloneDraftRow[]>(() => (
    initialProfiles && initialProfiles.length > 0
      ? initialProfiles.map((profile, idx) => ({
          id: profile.id || `handoff_${idx}`,
          name: profile.node_name || `节点 ${idx + 1}`,
          plan_id: profile.plan_id || "",
          automation_enabled: Boolean(profile.automation_enabled),
          account_username: profile.account.username.trim(),
          account_password: profile.account.password || "",
          has_password: Boolean(profile.account.password),
          preset_label: "脚本配置方案",
          script_ui: { ...profile.script_ui },
        }))
      : []
  ));
  const [addPresetName, setAddPresetName] = useState<string>(() => presets[0]?.name ?? "");

  // Shared clone options
  const [autoEnrollGuard, setAutoEnrollGuard] = useState(true);
  const [autoRegisterNodes, setAutoRegisterNodes] = useState(true);
  const [autoPushScriptConfig, setAutoPushScriptConfig] = useState(true);
  const [pushConcurrency, setPushConcurrency] = useState(4);
  const [loginTemplates, setLoginTemplates] = useState<LoginTemplate[]>([]);
  const [saveToVaultEnabled, setSaveToVaultEnabled] = useState(false);
  const [vaultTemplateId, setVaultTemplateId] = useState("");
  const [vaultAutoReloginEnabled, setVaultAutoReloginEnabled] = useState(false);
  const [autoLoginEnabled, setAutoLoginEnabled] = useState(false);
  const [autoLoginTemplateId, setAutoLoginTemplateId] = useState("");
  const [autoLoginConcurrency, setAutoLoginConcurrency] = useState(1);
  const [localSchema, setLocalSchema] = useState<ScriptUiSchema | null>(() => initialSchema ?? schema);
  const [loadingSchema, setLoadingSchema] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "info" | "warning" | "error"; text: string } | null>(null);

  // Two-step flow (form <-> preview) keeps non-sensitive draft mounted on cancel/error.
  const [step, setStep] = useState<"form" | "preview">("form");
  const [preparingPreview, setPreparingPreview] = useState(false);
  const [previewState, setPreviewState] = useState<{
    title: string;
    description: string;
    payload: OpsRequest;
    ephemeralSessionId: string | null;
    hadCredentials: boolean;
  } | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<OpsPreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState("");

  const importInputRef = useRef<HTMLInputElement | null>(null);
  const batchVmTemplateInputRef = useRef<HTMLInputElement | null>(null);
  const batchNodeTemplateInputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);
  const submitLockRef = useRef(false);
  const activeSessionRef = useRef<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (activeSessionRef.current) {
        const sid = activeSessionRef.current;
        activeSessionRef.current = null;
        void revokeLoginCredentialSession(sid).catch(() => {});
      }
    };
  }, []);

  const clearPasswords = useCallback(() => {
    setSinglePassword("");
    setShowSinglePassword(false);
    setBundleRows((prev) => prev.map((row) => ({ ...row, account_password: "", has_password: false })));
  }, []);

  const revokeActiveSession = useCallback(() => {
    if (activeSessionRef.current) {
      const sid = activeSessionRef.current;
      activeSessionRef.current = null;
      void revokeLoginCredentialSession(sid).catch(() => {});
    }
  }, []);

  const modalBusy = preparingPreview || submitBusy;

  const handleClose = useCallback(() => {
    if (modalBusy || submitLockRef.current) return;
    revokeActiveSession();
    clearPasswords();
    onClose();
  }, [clearPasswords, modalBusy, onClose, revokeActiveSession]);

  const handleBackToForm = useCallback(() => {
    if (submitBusy || submitLockRef.current) return;
    const hadCredentials = Boolean(previewState?.hadCredentials);
    revokeActiveSession();
    setPreviewState(null);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    setStep("form");
    if (hadCredentials) {
      setFeedback({
        tone: "info",
        text: "已返回修改并保留全部非敏感草稿；出于安全考虑，如需保存凭据或立即登号请重新填写密码。",
      });
    }
  }, [previewState?.hadCredentials, revokeActiveSession, submitBusy]);

  useEffect(() => {
    if (step !== "preview" || !previewState) return;
    const controller = new AbortController();
    setPreviewLoading(true);
    setPreviewData(null);
    setPreviewError("");
    setSubmitError("");
    void previewOpsJobs(previewState.payload, controller.signal)
      .then((result) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setPreviewData(result);
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted) return;
        setPreviewError(formatOpsQueueError(err, "preview"));
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted) {
          setPreviewLoading(false);
        }
      });
    return () => controller.abort();
  }, [previewState, step]);

  useEffect(() => {
    let active = true;
    void fetchLoginTemplates()
      .then((res) => {
        if (!active) return;
        setLoginTemplates(res.items);
        if (res.items.length > 0) {
          setAutoLoginTemplateId((cur) => cur || res.items[0].id);
          setVaultTemplateId((cur) => cur || res.items[0].id);
        }
      })
      .catch(() => {
        // Optional when user does not enable auto login or vault save.
      });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (initialSchema) {
      setLocalSchema(initialSchema);
      return;
    }
    if (schema) {
      setLocalSchema(schema);
      return;
    }
    let active = true;
    setLoadingSchema(true);
    void fetchScriptConfigSchema()
      .then((loaded) => {
        if (!active) return;
        setLocalSchema(loaded);
        onSchemaLoaded(loaded);
      })
      .catch(() => {
        // Optional when only cloning without script config push.
      })
      .finally(() => {
        if (active) setLoadingSchema(false);
      });
    return () => { active = false; };
  }, [initialSchema, onSchemaLoaded, schema]);

  async function ensureSchema(): Promise<ScriptUiSchema> {
    if (localSchema) return localSchema;
    const loaded = await fetchScriptConfigSchema();
    setLocalSchema(loaded);
    onSchemaLoaded(loaded);
    return loaded;
  }

  async function handleImportJsonFile(file: File) {
    if (modalBusy) return;
    setFeedback(null);
    try {
      const resolvedSchema = await ensureSchema();
      const { profiles: imported, warnings, summary } = parseImportedProfileBundle(await file.text(), resolvedSchema);
      const nextRows: VmCloneDraftRow[] = imported.map((profile, idx) => ({
        id: profile.id || `import_${Date.now()}_${idx}`,
        name: profile.node_name || `节点 ${idx + 1}`,
        plan_id: profile.plan_id || "",
        automation_enabled: Boolean(profile.automation_enabled),
        account_username: profile.account.username.trim(),
        account_password: profile.account.password || "",
        has_password: Boolean(profile.account.password),
        preset_label: "JSON 导入",
        script_ui: { ...profile.script_ui },
      }));
      setBundleRows(nextRows);
      setMode("bundle");
      const sourceText = sourceNodeId !== null ? `，将从 #${sourceNodeId} 克隆` : "，等待确认可克隆源机";
      const countText = `已载入 ${nextRows.length} 份配置（含脚本 ${summary.with_script_count} / 仅账号 ${summary.account_only_count}）`;
      setFeedback({
        tone: warnings.length > 0 ? "warning" : "info",
        text: warnings.length > 0
          ? `${countText}（${warnings.join("；")}）`
          : `${countText}${sourceText}`,
      });
    } catch (err) {
      setFeedback({
        tone: "error",
        text: err instanceof Error ? err.message : "导入脚本配置 JSON 失败",
      });
    }
  }

  async function handleAddPresetRow() {
    if (modalBusy) return;
    const preset = presets.find((p) => p.name === addPresetName);
    if (!preset) return;
    setFeedback(null);
    try {
      const resolvedSchema = await ensureSchema();
      const nextIdx = bundleRows.length + 1;
      const normalized = normalizeValuesForSchema(resolvedSchema, preset.values);
      setBundleRows((prev) => [
        ...prev,
        {
          id: `preset_${Date.now()}_${nextIdx}`,
          name: `${preset.name}_${nextIdx}`,
          plan_id: "",
          automation_enabled: false,
          account_username: "",
          account_password: "",
          has_password: false,
          preset_label: `预设：${preset.name}`,
          script_ui: normalized,
        },
      ]);
    } catch (err) {
      setFeedback({
        tone: "error",
        text: err instanceof Error ? err.message : "加载脚本 Schema 失败",
      });
    }
  }

  const hasAnyScriptConfig = useMemo(() => {
    if (mode === "single") return Boolean(singlePresetName);
    if (mode === "batch") return Boolean(batchPresetName);
    return bundleRows.some((row) => Boolean(row.script_ui));
  }, [batchPresetName, bundleRows, mode, singlePresetName]);

  const parsedBatchCount = /^\d+$/.test(batchCountText.trim()) ? Number(batchCountText.trim()) : Number.NaN;
  const parsedBatchNumberStart = /^\d+$/.test(batchNumberStartText.trim()) ? Number(batchNumberStartText.trim()) : Number.NaN;
  const batchVmHasId = hasBatchVmCloneIdPlaceholder(batchVmTemplate);
  const batchVmHasNumber = hasBatchVmCloneNumberPlaceholder(batchVmTemplate);
  const batchNodeHasId = autoRegisterNodes && hasBatchVmCloneIdPlaceholder(batchNodeTemplate);
  const batchNodeHasNumber = autoRegisterNodes && hasBatchVmCloneNumberPlaceholder(batchNodeTemplate);
  const batchNeedsNumberStart = batchVmHasNumber || batchNodeHasNumber;
  const batchUsesIdPlaceholder = batchVmHasId || batchNodeHasId;
  const isBatchInputValid = Boolean(
    batchVmTemplate.trim()
    && Number.isInteger(parsedBatchCount)
    && parsedBatchCount >= 1
    && parsedBatchCount <= VM_CLONE_BATCH_MAX
    && (!batchNeedsNumberStart || (Number.isInteger(parsedBatchNumberStart) && parsedBatchNumberStart >= 0 && parsedBatchNumberStart <= 9999)),
  );
  const canProceedNext = !modalBusy
    && canUseSource
    && sourceNodeId !== null
    && (
      mode === "single"
        ? Boolean(singleName.trim())
        : mode === "batch"
          ? isBatchInputValid
          : bundleRows.length > 0
    );
  const predictedBatchIds = useMemo(
    () => predictNextVmCloneIds(
      items.map((item) => item.node_id),
      Number.isInteger(parsedBatchCount) ? parsedBatchCount : 1,
    ),
    [items, parsedBatchCount],
  );
  const batchPreviewEntries = useMemo(
    () => (batchVmTemplate.trim()
      ? buildBatchVmCloneEntries({
          vmNameTemplate: batchVmTemplate,
          nodeNameTemplate: batchNodeTemplate,
          predictedIds: predictedBatchIds,
          numberStart: Number.isInteger(parsedBatchNumberStart) ? parsedBatchNumberStart : 1,
          count: Number.isInteger(parsedBatchCount) ? parsedBatchCount : 1,
          includeNodeName: autoRegisterNodes,
        })
      : []),
    [autoRegisterNodes, batchNodeTemplate, batchVmTemplate, parsedBatchCount, parsedBatchNumberStart, predictedBatchIds],
  );

  function handleInsertBatchToken(target: "vm" | "node", token: string) {
    if (modalBusy) return;
    if (target === "node" && !autoRegisterNodes) return;
    const input = target === "vm" ? batchVmTemplateInputRef.current : batchNodeTemplateInputRef.current;
    const current = target === "vm" ? batchVmTemplate : batchNodeTemplate;
    const setter = target === "vm" ? setBatchVmTemplate : setBatchNodeTemplate;
    const start = input?.selectionStart ?? current.length;
    const end = input?.selectionEnd ?? current.length;
    const nextValue = `${current.slice(0, start)}${token}${current.slice(end)}`.slice(0, 60);
    setter(nextValue);
    const nextCaret = Math.min(start + token.length, nextValue.length);
    requestAnimationFrame(() => {
      const el = target === "vm" ? batchVmTemplateInputRef.current : batchNodeTemplateInputRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(nextCaret, nextCaret);
    });
  }
  const allowCredentials = mode !== "batch";
  const effectiveSaveToVault = allowCredentials && saveToVaultEnabled;
  const effectiveAutoLogin = allowCredentials && autoLoginEnabled;

  const effectiveVaultTemplateId = vaultTemplateId || (effectiveAutoLogin ? autoLoginTemplateId : "");
  const effectiveVaultTemplate = useMemo(
    () => loginTemplates.find((tpl) => tpl.id === effectiveVaultTemplateId) ?? null,
    [effectiveVaultTemplateId, loginTemplates],
  );
  const canVaultAutoRelogin = effectiveSaveToVault && isTemplateUnattendedReady(effectiveVaultTemplate);
  const effectiveAutoReloginEnabled = resolveEffectiveVmCloneAutoRelogin({
    saveToVaultEnabled: effectiveSaveToVault,
    canVaultAutoRelogin,
    vaultAutoReloginEnabled,
  });

  useEffect(() => {
    if (!canVaultAutoRelogin && vaultAutoReloginEnabled) {
      setVaultAutoReloginEnabled(false);
    }
  }, [canVaultAutoRelogin, vaultAutoReloginEnabled]);

  const bundleCompleteCredCount = useMemo(
    () => bundleRows.filter((row) => row.account_username.trim() && row.account_password).length,
    [bundleRows],
  );
  const bundleAutomationCount = useMemo(
    () => bundleRows.filter((row) => row.automation_enabled).length,
    [bundleRows],
  );

  async function handleNextPreview() {
    if (modalBusy || submitLockRef.current) return;
    setFeedback(null);
    if (!canUseSource || sourceNodeId === null) {
      setFeedback({
        tone: "warning",
        text: scanning
          ? `正在扫描 ${coreId} 可克隆源机，请稍候…`
          : `当前 Core（${coreId}）暂无可克隆源机，请切换目标 Core 或重新扫描`,
      });
      return;
    }

    const activeSourceNodeId = sourceNodeId;
    submitLockRef.current = true;
    setPreparingPreview(true);
    let ephemeralSessionId: string | null = null;
    try {
      const shouldPush = autoPushScriptConfig && hasAnyScriptConfig;
      let resolvedSchema = localSchema;
      if (shouldPush && !resolvedSchema) {
        try {
          resolvedSchema = await ensureSchema();
        } catch (err) {
          setFeedback({
            tone: "error",
            text: err instanceof Error ? `无法同步脚本 Schema：${err.message}` : "无法同步脚本 Schema",
          });
          return;
        }
      }

      if (mode === "single") {
        const cleanedName = singleName.trim();
        if (!cleanedName) {
          setFeedback({ tone: "warning", text: "请输入新虚拟机名称" });
          return;
        }
        const willRegister = autoRegisterNodes || effectiveAutoLogin;
        const cleanedNodeName = willRegister ? singleNodeName.trim().slice(0, 60) : "";
        const preset = singlePresetName ? presets.find((p) => p.name === singlePresetName) ?? null : null;
        const payload: OpsRequest = resolvedSchema && shouldPush && preset
          ? buildVmCloneBatchPayload({
              coreId,
              templateNodeId: activeSourceNodeId,
              profiles: [
                createScriptProfile(resolvedSchema, 1, {
                  node_name: cleanedName,
                  plan_id: singlePlanId,
                  automation_enabled: false,
                  account: { username: singleAccount.trim(), password: "" },
                  script_ui: preset.values,
                }),
              ],
              nodeNames: [cleanedNodeName || null],
              schema: resolvedSchema,
              autoEnrollConfigGuard: autoEnrollGuard,
              autoRegisterNodes: willRegister,
              autoPushScriptConfig: true,
              pushConcurrency,
            })
          : {
              kind: "vm_clone_batch",
              core_ids: [coreId],
              params: {
                template_node_id: activeSourceNodeId,
                nodes: [
                  {
                    name: cleanedName.slice(0, 60),
                    ...(cleanedNodeName ? { node_name: cleanedNodeName } : {}),
                    plan_id: singlePlanId || null,
                    automation_enabled: false,
                  },
                ],
                auto_enroll_config_guard: autoEnrollGuard,
                auto_register_nodes: willRegister,
                auto_push_script_config: false,
              },
            };

        const needCredentials = autoLoginEnabled || saveToVaultEnabled;
        if (needCredentials) {
          if (autoLoginEnabled && !autoLoginTemplateId) {
            setFeedback({ tone: "warning", text: "请选择立即自动登号动作模板（或先在「登号模板」新建）" });
            return;
          }
          if (!singleAccount.trim() || !singlePassword) {
            setFeedback({ tone: "warning", text: "保存凭据或立即自动登号需填写完整的游戏账号与密码" });
            return;
          }
          const sess = await createLoginCredentialSession(
            [{ profile_index: 0, username: singleAccount.trim(), password: singlePassword }],
            3600,
          );
          if (!mountedRef.current) {
            void revokeLoginCredentialSession(sess.session_id).catch(() => {});
            return;
          }
          ephemeralSessionId = sess.session_id;
          activeSessionRef.current = sess.session_id;
          payload.params = attachVmCloneVaultAndLoginParams(payload.params ?? {}, {
            saveToVault: saveToVaultEnabled,
            autoLogin: autoLoginEnabled,
            credentialSessionId: sess.session_id,
            autoLoginTemplateId: autoLoginEnabled ? autoLoginTemplateId : null,
            autoLoginConcurrency: 1,
            vaultTemplateId: saveToVaultEnabled ? (vaultTemplateId || null) : null,
            autoReloginEnabled: effectiveAutoReloginEnabled,
          });
        }

        const descParts = [
          `目标核心：${coreId}`,
          `源虚拟机：#${activeSourceNodeId}`,
          `新虚拟机：${cleanedName}`,
          ...(cleanedNodeName ? [`LDP 节点：${cleanedNodeName}`] : []),
          shouldPush && preset ? `克隆后自动写入预设「${preset.name}」` : "仅复制虚拟机（保持源机脚本存档原样）",
        ];
        if (saveToVaultEnabled && autoLoginEnabled && ephemeralSessionId) {
          descParts.push("建机后加密入库并立即排队登号（复用一次性内存会话）");
        } else if (saveToVaultEnabled && ephemeralSessionId) {
          descParts.push("建机后加密保存至节点凭据库（不立即登号）");
        } else if (autoLoginEnabled && ephemeralSessionId) {
          descParts.push("建机后立即自动登号（密码仅存一次性内存会话）");
        } else if (singleAccount.trim()) {
          descParts.push(`备注账号 ${singleAccount.trim()}（密码不入任务库）`);
        }

        if (needCredentials) {
          clearPasswords();
        }
        setPreviewState({
          title: `从 #${activeSourceNodeId} 复制新虚拟机「${cleanedName}」`,
          description: descParts.join(" · "),
          payload,
          ephemeralSessionId,
          hadCredentials: needCredentials,
        });
        setStep("preview");
        return;
      }

      if (mode === "batch") {
        const cleanedVmTemplate = batchVmTemplate.trim();
        const cleanedNodeTemplate = autoRegisterNodes ? batchNodeTemplate.trim() : "";
        if (!cleanedVmTemplate) {
          setFeedback({ tone: "warning", text: "请输入虚拟机名称模板（可用 {id} 与 {number} 占位符）" });
          return;
        }
        if (!Number.isInteger(parsedBatchCount) || parsedBatchCount < 1 || parsedBatchCount > VM_CLONE_BATCH_MAX) {
          setFeedback({ tone: "warning", text: `复制数量须为 1–${VM_CLONE_BATCH_MAX} 的整数` });
          return;
        }
        const safeNumberStart = Number.isInteger(parsedBatchNumberStart) ? parsedBatchNumberStart : 1;
        if (batchNeedsNumberStart && (!Number.isInteger(parsedBatchNumberStart) || parsedBatchNumberStart < 0 || parsedBatchNumberStart > 9999)) {
          setFeedback({ tone: "warning", text: "编号起点须为 0–9999 的整数" });
          return;
        }
        const preset = batchPresetName ? presets.find((p) => p.name === batchPresetName) ?? null : null;
        if (shouldPush && preset && !resolvedSchema) {
          setFeedback({ tone: "error", text: "脚本 Schema 未就绪，无法附带写入脚本配置" });
          return;
        }
        const entries = buildBatchVmCloneEntries({
          vmNameTemplate: cleanedVmTemplate,
          nodeNameTemplate: cleanedNodeTemplate,
          predictedIds: predictedBatchIds,
          numberStart: safeNumberStart,
          count: parsedBatchCount,
          includeNodeName: autoRegisterNodes,
        });
        const payload: OpsRequest = buildQuickBatchVmClonePayload({
          coreId,
          templateNodeId: activeSourceNodeId,
          vmNameTemplate: cleanedVmTemplate,
          nodeNameTemplate: cleanedNodeTemplate,
          numberStart: safeNumberStart,
          count: parsedBatchCount,
          planId: batchPlanId,
          automationEnabled: batchAutomationEnabled,
          autoEnrollConfigGuard: autoEnrollGuard,
          autoRegisterNodes,
          autoPushScriptConfig: Boolean(shouldPush && preset),
          presetValues: preset?.values ?? null,
          schema: resolvedSchema,
          pushConcurrency,
        });
        const vmPreviews = entries.map((e) => e.vmPreviewName);
        const vmRangeLabel = vmPreviews.length <= 1
          ? vmPreviews[0]
          : vmPreviews[0] === vmPreviews[vmPreviews.length - 1]
            ? `${vmPreviews[0]}（共 ${vmPreviews.length} 台同名）`
            : `${vmPreviews[0]} ~ ${vmPreviews[vmPreviews.length - 1]}（共 ${vmPreviews.length} 台）`;
        const nodePreviews = entries.map((e) => e.nodePreviewName);
        const nodeRangeLabel = nodePreviews.length <= 1
          ? nodePreviews[0]
          : nodePreviews[0] === nodePreviews[nodePreviews.length - 1]
            ? `${nodePreviews[0]}（同名）`
            : `${nodePreviews[0]} ~ ${nodePreviews[nodePreviews.length - 1]}`;
        const descParts = [
          `目标核心：${coreId}`,
          `源虚拟机：#${activeSourceNodeId}`,
          `虚拟机名称：${vmRangeLabel}`,
          ...(autoRegisterNodes && cleanedNodeTemplate ? [`LDP 节点名称：${nodeRangeLabel}`] : []),
          `自动调度：${batchAutomationEnabled ? "开启" : "关闭"}`,
          shouldPush && preset ? `克隆后自动写入预设「${preset.name}」` : "仅复制虚拟机（保持源机脚本存档原样）",
        ];
        setPreviewState({
          title: `从 #${activeSourceNodeId} 批量复制 ${entries.length} 台虚拟机`,
          description: descParts.join(" · "),
          payload,
          ephemeralSessionId: null,
          hadCredentials: false,
        });
        setStep("preview");
        return;
      }

      // Bundle mode
      if (bundleRows.length === 0) {
        setFeedback({ tone: "warning", text: "请先导入脚本配置 JSON 或从预设模板添加至少一条记录" });
        return;
      }
      if (bundleRows.length > 20) {
        setFeedback({ tone: "warning", text: "单批最多同时克隆 20 台虚拟机，请精简列表后提交" });
        return;
      }
      if (shouldPush && !resolvedSchema) {
        setFeedback({ tone: "error", text: "脚本 Schema 未就绪，无法附带写入脚本配置" });
        return;
      }

      const payload: OpsRequest = resolvedSchema && shouldPush
        ? buildVmCloneBatchPayload({
            coreId,
            templateNodeId: activeSourceNodeId,
            profiles: bundleRows.map((row, idx) => createScriptProfile(resolvedSchema!, idx + 1, {
              id: row.id,
              node_name: row.name.trim() || `节点 ${idx + 1}`,
              plan_id: row.plan_id,
              automation_enabled: row.automation_enabled,
              account: { username: row.account_username, password: "" },
              script_ui: row.script_ui ?? resolvedSchema!.defaults,
            })),
            schema: resolvedSchema,
            autoEnrollConfigGuard: autoEnrollGuard,
            autoRegisterNodes,
            autoPushScriptConfig: true,
            pushConcurrency,
          })
        : {
            kind: "vm_clone_batch",
            core_ids: [coreId],
            params: {
              template_node_id: activeSourceNodeId,
              nodes: bundleRows.map((row, idx) => ({
                name: (row.name.trim() || `节点 ${idx + 1}`).slice(0, 60),
                plan_id: row.plan_id || null,
                automation_enabled: row.automation_enabled,
              })),
              auto_enroll_config_guard: autoEnrollGuard,
              auto_register_nodes: autoRegisterNodes,
              auto_push_script_config: false,
            },
          };

      const credEntries = bundleRows
        .map((row, idx) => ({
          profile_index: idx,
          username: row.account_username.trim(),
          password: row.account_password,
        }))
        .filter((entry) => entry.username && entry.password);

      const needCredentials = autoLoginEnabled || saveToVaultEnabled;
      if (needCredentials) {
        if (autoLoginEnabled && !autoLoginTemplateId) {
          setFeedback({ tone: "warning", text: "请选择立即自动登号动作模板（或先在「登号模板」新建）" });
          return;
        }
        if (credEntries.length === 0) {
          setFeedback({ tone: "warning", text: "当前导入的配置包里没有完整的账号和密码，无法保存凭据或自动登号" });
          return;
        }
        const sess = await createLoginCredentialSession(credEntries, 3600);
        if (!mountedRef.current) {
          void revokeLoginCredentialSession(sess.session_id).catch(() => {});
          return;
        }
        ephemeralSessionId = sess.session_id;
        activeSessionRef.current = sess.session_id;
        payload.params = attachVmCloneVaultAndLoginParams(payload.params ?? {}, {
          saveToVault: saveToVaultEnabled,
          autoLogin: autoLoginEnabled,
          credentialSessionId: sess.session_id,
          autoLoginTemplateId: autoLoginEnabled ? autoLoginTemplateId : null,
          autoLoginConcurrency: Math.max(1, Math.min(4, autoLoginConcurrency)),
          vaultTemplateId: saveToVaultEnabled ? (vaultTemplateId || null) : null,
          autoReloginEnabled: effectiveAutoReloginEnabled,
        });
      }

      const withAccounts = bundleRows.filter((row) => row.account_username || row.has_password).length;
      const enabledCount = bundleRows.filter((row) => row.automation_enabled).length;
      const descParts = [
        `目标核心：${coreId}`,
        `源虚拟机：#${activeSourceNodeId}`,
        `克隆数量：${bundleRows.length} 台`,
        `自动调度开启：${enabledCount}/${bundleRows.length} 台`,
        shouldPush ? "克隆后自动排队写入各自脚本配置" : "仅复制虚拟机",
      ];
      if (saveToVaultEnabled && autoLoginEnabled && ephemeralSessionId) {
        descParts.push(`含 ${credEntries.length} 台加密入库并立即登号（复用一次性内存会话）`);
      } else if (saveToVaultEnabled && ephemeralSessionId) {
        descParts.push(`含 ${credEntries.length} 台加密保存至节点凭据库（不立即登号）`);
      } else if (autoLoginEnabled && ephemeralSessionId) {
        descParts.push(`含 ${credEntries.length} 台立即自动登号（密码仅存一次性内存会话）`);
      } else if (withAccounts > 0) {
        descParts.push(`含 ${withAccounts} 份账号信息（密码不入任务库，建机完成后可于直播登录）`);
      }

      if (needCredentials) {
        clearPasswords();
      }
      setPreviewState({
        title: `从 #${activeSourceNodeId} 按配置包复制 ${bundleRows.length} 台虚拟机`,
        description: descParts.join(" · "),
        payload,
        ephemeralSessionId,
        hadCredentials: needCredentials,
      });
      setStep("preview");
    } catch (err) {
      if (ephemeralSessionId) {
        activeSessionRef.current = null;
        void revokeLoginCredentialSession(ephemeralSessionId).catch(() => {});
      }
      if (!mountedRef.current) return;
      setFeedback({ tone: "error", text: err instanceof Error ? err.message : "准备预检数据失败" });
    } finally {
      submitLockRef.current = false;
      if (mountedRef.current) setPreparingPreview(false);
    }
  }

  async function handleConfirmPreviewSubmit() {
    if (!previewState || submitBusy || submitLockRef.current || previewLoading || !previewData?.ok) return;
    submitLockRef.current = true;
    setSubmitBusy(true);
    setSubmitError("");
    try {
      const created = await createOpsJobs(previewState.payload);
      activeSessionRef.current = null;
      if (!mountedRef.current) return;
      clearPasswords();
      onSubmitted(created.jobs.map((job) => job.id), created.batch_group_id);
    } catch (err) {
      if (mountedRef.current) {
        setSubmitError(formatOpsQueueError(err, "create"));
      }
    } finally {
      submitLockRef.current = false;
      if (mountedRef.current) setSubmitBusy(false);
    }
  }

  return (
    <ModalShell className="ops-vm-clone-modal" onClose={handleClose}>
      <div className="modal-header">
        <div>
          <h2>{step === "preview" && previewState ? previewState.title : "复制现有虚拟机"}</h2>
          <p className="mono">
            {step === "preview" && previewState
              ? previewState.description
              : `${coreId} · 基于已有虚拟机受控克隆，自动刷新设备指纹`}
          </p>
        </div>
        <button
          className="ghost-button icon-button"
          type="button"
          title="关闭"
          aria-label="关闭复制虚拟机弹窗"
          disabled={modalBusy}
          onClick={handleClose}
        >
          <X size={16} aria-hidden="true" />
        </button>
      </div>

      {step === "preview" ? (
        <>
          <div className="ops-vm-clone-body">
            <OpsPreviewSummary preview={previewData} loading={previewLoading} error={previewError} />
            {submitError && (
              <div className="ops-inline-error ops-modal-error" role="alert">
                <AlertTriangle size={15} aria-hidden="true" />
                <span>{submitError}</span>
              </div>
            )}
          </div>
          <div className="button-row confirm-actions">
            <button
              type="button"
              className="secondary-button"
              disabled={submitBusy}
              onClick={handleBackToForm}
            >
              返回修改
            </button>
            <button
              type="button"
              className="primary-button"
              disabled={submitBusy || previewLoading || !previewData?.ok}
              onClick={() => void handleConfirmPreviewSubmit()}
            >
              {submitBusy ? "提交中…" : "确认提交复制任务"}
            </button>
          </div>
        </>
      ) : (
        <>
          {feedback && (
            <div className={`sc-notice is-${feedback.tone}`} role={feedback.tone === "error" ? "alert" : "status"}>
              <span>{feedback.text}</span>
            </div>
          )}

          {!canUseSource && (
            <div className={`sc-notice ${scanning ? "is-info" : "is-warning"}`} role="status">
              <span>
                {scanning
                  ? `正在扫描 ${coreId} 的可克隆源机…`
                  : scanError
                    ? `扫描 ${coreId} 失败：${scanError}`
                    : `${coreId} 当前无可用源机，请切换目标 Core 或重新扫描。`}
              </span>
              {!scanning && (
                <button type="button" className="secondary-button sc-mini-btn" onClick={onRetryScan}>
                  重新扫描
                </button>
              )}
            </div>
          )}

          <div className="ops-vm-clone-body">
            <div className="ops-vm-clone-top-row">
              {coreIds.length > 0 && (
                <label className="sc-field-row ops-vm-core-field">
                  <span className="sc-field-label">目标 Core</span>
                  <select
                    aria-label="选择克隆目标 Core"
                    disabled={modalBusy}
                    value={coreId}
                    onChange={(event) => onSelectCore(event.target.value)}
                  >
                    {coreIds.map((id) => (
                      <option key={id} value={id}>{id}</option>
                    ))}
                  </select>
                </label>
              )}
              <label className="sc-field-row ops-vm-source-field">
                <span className="sc-field-label">源虚拟机（复制母本）</span>
                <select
                  aria-label="选择源虚拟机"
                  disabled={!canUseSource || modalBusy}
                  value={sourceNodeId ?? ""}
                  onChange={(event) => {
                    const nextVal = event.target.value;
                    setSourceNodeId(nextVal === "" ? null : Number(nextVal));
                  }}
                >
                  {!canUseSource && (
                    <option value="">
                      {scanning ? "正在扫描可克隆源机…" : "暂无可克隆源机"}
                    </option>
                  )}
                  {cloneableItems.map((item) => {
                    const name = item.current_summary?.player_name ?? item.summary?.player_name ?? `leidian${item.node_id}`;
                    return (
                      <option key={item.node_id} value={item.node_id}>
                        #{String(item.node_id).padStart(2, "0")} {name}{item.node_id === 0 ? "（0 号模板机）" : ""}
                      </option>
                    );
                  })}
                </select>
              </label>

              <div className="sc-field-row">
                <span className="sc-field-label">配置来源</span>
                <div className="sc-seg" role="tablist" aria-label="复制方式">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={mode === "single"}
                    disabled={modalBusy}
                    className={mode === "single" ? "is-active" : ""}
                    onClick={() => setMode("single")}
                  >
                    单台复制
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={mode === "batch"}
                    disabled={modalBusy}
                    className={mode === "batch" ? "is-active" : ""}
                    onClick={() => setMode("batch")}
                  >
                    批量复制
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={mode === "bundle"}
                    disabled={modalBusy}
                    className={mode === "bundle" ? "is-active" : ""}
                    onClick={() => setMode("bundle")}
                  >
                    导入配置 / 预设（{bundleRows.length}）
                  </button>
                </div>
              </div>
            </div>

        {mode === "single" ? (
          <div className="ops-vm-single-grid">
            <label className="sc-field-row">
              <span className="sc-field-label">新虚拟机名称（支持 {"{id:03}"}）</span>
              <input
                type="text"
                maxLength={60}
                disabled={modalBusy}
                value={singleName}
                placeholder="例如：082模板_官服 或 {id:03}模板_官服"
                onChange={(event) => setSingleName(event.target.value)}
              />
            </label>
            {(autoRegisterNodes || effectiveAutoLogin) && (
              <label className="sc-field-row">
                <span className="sc-field-label">LDP 节点名称（留空同虚拟机名）</span>
                <input
                  type="text"
                  maxLength={60}
                  disabled={modalBusy}
                  value={singleNodeName}
                  placeholder="例如：模板_官服"
                  onChange={(event) => setSingleNodeName(event.target.value)}
                />
              </label>
            )}
            <label className="sc-field-row">
              <span className="sc-field-label">运行计划（登记后生效，可选）</span>
              <select
                aria-label="选择运行计划"
                disabled={modalBusy}
                value={singlePlanId}
                onChange={(event) => setSinglePlanId(event.target.value)}
              >
                <option value="">不分配计划</option>
                {plans.map((plan) => (
                  <option key={plan.id} value={plan.id}>{plan.name} ({plan.id})</option>
                ))}
              </select>
            </label>
            <label className="sc-field-row">
              <span className="sc-field-label">套用脚本配置预设（来自「脚本配置」）</span>
              <select
                aria-label="选择脚本配置预设"
                disabled={modalBusy}
                value={singlePresetName}
                onChange={(event) => setSinglePresetName(event.target.value)}
              >
                <option value="">不写入（保留源虚拟机原样）</option>
                {presets.map((preset) => (
                  <option key={preset.name} value={preset.name}>{preset.name}</option>
                ))}
              </select>
            </label>
            <label className="sc-field-row">
              <span className="sc-field-label">游戏账号（保存凭据或自动登号时必填）</span>
              <input
                type="text"
                autoComplete="off"
                disabled={modalBusy}
                value={singleAccount}
                placeholder="输入登录账号"
                onChange={(event) => setSingleAccount(event.target.value)}
              />
            </label>
            {(autoLoginEnabled || saveToVaultEnabled) && (
              <label className="sc-field-row">
                <span className="sc-field-label">游戏密码（仅内存会话传递，绝不入任务库）</span>
                <div className="node-vault-pw-wrap">
                  <input
                    type={showSinglePassword ? "text" : "password"}
                    autoComplete="new-password"
                    disabled={modalBusy}
                    value={singlePassword}
                    placeholder="输入登录密码"
                    onChange={(event) => setSinglePassword(event.target.value)}
                  />
                  <button
                    type="button"
                    className="icon-button sc-icon-mini node-vault-pw-toggle"
                    title={showSinglePassword ? "隐藏密码" : "显示密码"}
                    aria-label={showSinglePassword ? "隐藏密码" : "显示密码"}
                    disabled={modalBusy}
                    onClick={() => setShowSinglePassword((prev) => !prev)}
                  >
                    {showSinglePassword ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                  </button>
                </div>
              </label>
            )}
          </div>
        ) : mode === "batch" ? (
          <div className="ops-vm-batch-box">
            <div className="ops-vm-batch-templates-grid">
              <div className="sc-field-row">
                <span className="sc-field-label">虚拟机名称模板（支持 {"{id:03}"}、{"{number:02}"}）</span>
                <div className="ops-vm-batch-template-row">
                  <input
                    ref={batchVmTemplateInputRef}
                    type="text"
                    aria-label="批量复制虚拟机名称模板"
                    maxLength={60}
                    disabled={modalBusy}
                    value={batchVmTemplate}
                    placeholder="例如：{id:03}对外_官服_{number:02}"
                    onChange={(event) => setBatchVmTemplate(event.target.value)}
                  />
                  <button
                    type="button"
                    className="ops-vm-batch-chip mono"
                    title="插入实际虚拟机号 {id}（可写 {id:03} 补零）"
                    disabled={modalBusy}
                    onClick={() => handleInsertBatchToken("vm", "{id}")}
                  >
                    +{"{id}"}
                  </button>
                  <button
                    type="button"
                    className="ops-vm-batch-chip mono"
                    title="插入顺序编号 {number}（可写 {number:02} 补零）"
                    disabled={modalBusy}
                    onClick={() => handleInsertBatchToken("vm", "{number}")}
                  >
                    +{"{number}"}
                  </button>
                </div>
              </div>
              <div className="sc-field-row">
                <span className="sc-field-label">
                  LDP 节点名称模板（{autoRegisterNodes ? "留空同虚拟机名" : "勾选自动登记后生效"}）
                </span>
                <div className="ops-vm-batch-template-row">
                  <input
                    ref={batchNodeTemplateInputRef}
                    type="text"
                    aria-label="批量复制 LDP 节点名称模板"
                    maxLength={60}
                    disabled={modalBusy || !autoRegisterNodes}
                    value={batchNodeTemplate}
                    placeholder={autoRegisterNodes ? "留空同虚拟机名，如：对外_官服_{number:02}" : "勾选下方「自动登记到 LDP 节点列表」后可填写"}
                    onChange={(event) => setBatchNodeTemplate(event.target.value)}
                  />
                  <button
                    type="button"
                    className="ops-vm-batch-chip mono"
                    title="插入实际虚拟机号 {id}（可写 {id:03} 补零）"
                    disabled={modalBusy || !autoRegisterNodes}
                    onClick={() => handleInsertBatchToken("node", "{id}")}
                  >
                    +{"{id}"}
                  </button>
                  <button
                    type="button"
                    className="ops-vm-batch-chip mono"
                    title="插入顺序编号 {number}（可写 {number:02} 补零）"
                    disabled={modalBusy || !autoRegisterNodes}
                    onClick={() => handleInsertBatchToken("node", "{number}")}
                  >
                    +{"{number}"}
                  </button>
                </div>
              </div>
            </div>
            <div className="ops-vm-single-grid">
              <div className="sc-field-row">
                <span className="sc-field-label">复制数量（1–{VM_CLONE_BATCH_MAX} 台）</span>
                <div className="ops-vm-batch-count-row">
                  <input
                    type="number"
                    aria-label="批量复制数量"
                    className="tabular-nums"
                    min={1}
                    max={VM_CLONE_BATCH_MAX}
                    disabled={modalBusy}
                    value={batchCountText}
                    onChange={(event) => setBatchCountText(event.target.value)}
                    onBlur={() => {
                      const trimmed = batchCountText.trim();
                      if (!/^\d+$/.test(trimmed)) return;
                      const clamped = Math.max(1, Math.min(VM_CLONE_BATCH_MAX, Number(trimmed)));
                      setBatchCountText(String(clamped));
                    }}
                  />
                  <div className="ops-vm-batch-presets" role="group" aria-label="快捷数量">
                    {BATCH_COUNT_PRESETS.map((n) => (
                      <button
                        key={n}
                        type="button"
                        disabled={modalBusy}
                        aria-pressed={parsedBatchCount === n}
                        className={`ops-vm-batch-chip mono tabular-nums${parsedBatchCount === n ? " is-active" : ""}`}
                        onClick={() => setBatchCountText(String(n))}
                      >
                        {n}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
              <label className="sc-field-row">
                <span className="sc-field-label">编号起点（{"{number}"} 从此递增）</span>
                <input
                  type="number"
                  aria-label="批量复制编号起点"
                  className="tabular-nums"
                  min={0}
                  max={9999}
                  disabled={modalBusy}
                  value={batchNumberStartText}
                  onChange={(event) => setBatchNumberStartText(event.target.value)}
                  onBlur={() => {
                    const trimmed = batchNumberStartText.trim();
                    if (!/^\d+$/.test(trimmed)) return;
                    const clamped = Math.max(0, Math.min(9999, Number(trimmed)));
                    setBatchNumberStartText(String(clamped));
                  }}
                />
              </label>
              <label className="sc-field-row">
                <span className="sc-field-label">运行计划（登记后生效，可选）</span>
                <select
                  aria-label="选择批量运行计划"
                  disabled={modalBusy}
                  value={batchPlanId}
                  onChange={(event) => setBatchPlanId(event.target.value)}
                >
                  <option value="">不分配计划</option>
                  {plans.map((plan) => (
                    <option key={plan.id} value={plan.id}>{plan.name} ({plan.id})</option>
                  ))}
                </select>
              </label>
              <label className="sc-field-row">
                <span className="sc-field-label">套用脚本配置预设（可选）</span>
                <select
                  aria-label="选择批量脚本配置预设"
                  disabled={modalBusy}
                  value={batchPresetName}
                  onChange={(event) => setBatchPresetName(event.target.value)}
                >
                  <option value="">不写入（保留源虚拟机原样）</option>
                  {presets.map((preset) => (
                    <option key={preset.name} value={preset.name}>{preset.name}</option>
                  ))}
                </select>
              </label>
              <div className="sc-field-row ops-vm-batch-auto-cell">
                <span className="sc-field-label">登记后调度状态</span>
                <label className="switch-row">
                  <input
                    type="checkbox"
                    checked={batchAutomationEnabled}
                    disabled={modalBusy}
                    onChange={(event) => setBatchAutomationEnabled(event.target.checked)}
                  />
                  <span>默认开启自动调度</span>
                </label>
              </div>
            </div>
            <div className="ops-vm-batch-preview mono tabular-nums">
              {batchPreviewEntries.length === 0 ? (
                <span className="ops-vm-batch-preview-names">
                  请输入虚拟机名称模板（例如：{"{id:03}"}对外_官服_{"{number:02}"}）
                </span>
              ) : (
                <>
                  <div className="ops-vm-batch-preview-head">
                    <span className="ops-vm-batch-preview-count">共 {batchPreviewEntries.length} 台</span>
                    {batchUsesIdPlaceholder && (
                      <span className="ops-vm-batch-preview-hint">
                        {"{id}"} 按实际分配虚拟机号填入（预计从 #{predictedBatchIds[0]} 起）
                      </span>
                    )}
                  </div>
                  <div className="ops-vm-batch-preview-line">
                    <span className="ops-vm-batch-preview-tag">虚拟机</span>
                    <span className="ops-vm-batch-preview-names">
                      {formatBatchPreviewSeries(
                        batchPreviewEntries.map((entry) => entry.vmPreviewName),
                        batchVmHasId || batchVmHasNumber,
                      )}
                    </span>
                  </div>
                  {autoRegisterNodes && (
                    <div className="ops-vm-batch-preview-line">
                      <span className="ops-vm-batch-preview-tag">LDP 节点</span>
                      <span className="ops-vm-batch-preview-names">
                        {batchNodeTemplate.trim()
                          ? formatBatchPreviewSeries(
                              batchPreviewEntries.map((entry) => entry.nodePreviewName),
                              batchNodeHasId || batchNodeHasNumber,
                            )
                          : "同虚拟机名称"}
                      </span>
                    </div>
                  )}
                </>
              )}
            </div>
          </div>
        ) : (
          <div className="ops-vm-bundle-box">
            <div className="ops-vm-bundle-bar">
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
                className="secondary-button sc-mini-btn"
                disabled={modalBusy}
                onClick={() => importInputRef.current?.click()}
              >
                <Upload size={13} aria-hidden="true" />
                <span>导入脚本配置 JSON</span>
              </button>
              {presets.length > 0 && (
                <div className="ops-vm-preset-adder">
                  <select
                    aria-label="选择本地脚本配置预设"
                    disabled={modalBusy}
                    value={addPresetName}
                    onChange={(event) => setAddPresetName(event.target.value)}
                  >
                    {presets.map((preset) => (
                      <option key={preset.name} value={preset.name}>{preset.name}</option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="secondary-button sc-mini-btn"
                    disabled={!addPresetName || loadingSchema || modalBusy}
                    onClick={() => void handleAddPresetRow()}
                  >
                    <FileJson size={13} aria-hidden="true" />
                    <span>按预设加 1 台</span>
                  </button>
                </div>
              )}
              {bundleRows.length > 0 && (
                <button
                  type="button"
                  className="ghost-button sc-mini-btn"
                  disabled={modalBusy}
                  onClick={() => setBundleRows([])}
                >
                  清空列表
                </button>
              )}
            </div>

            {bundleRows.length === 0 ? (
              <div className="sc-empty-hint">
                点击「导入脚本配置 JSON」（支持「脚本配置」或离线单文件 HTML 导出的多账号配置包）或从已存本地预设添加条目；导入几份就从源虚拟机克隆几台。
              </div>
            ) : (
              <div className="ops-vm-bundle-list">
                {bundleRows.map((row, idx) => {
                  const modCount = localSchema && row.script_ui
                    ? countModifiedControls(localSchema, row.script_ui)
                    : null;
                  return (
                    <div key={row.id} className="ops-vm-bundle-row">
                      <span className="mono ops-vm-bundle-idx">#{idx + 1}</span>
                      <input
                        type="text"
                        aria-label={`第 ${idx + 1} 台虚拟机名称`}
                        disabled={modalBusy}
                        value={row.name}
                        maxLength={60}
                        onChange={(event) => setBundleRows((prev) => prev.map((item, i) => (
                          i === idx ? { ...item, name: event.target.value } : item
                        )))}
                      />
                      <select
                        aria-label={`第 ${idx + 1} 台运行计划`}
                        value={row.plan_id}
                        disabled={modalBusy}
                        onChange={(event) => setBundleRows((prev) => prev.map((item, i) => (
                          i === idx ? { ...item, plan_id: event.target.value } : item
                        )))}
                      >
                        <option value="">不分配计划</option>
                        {plans.map((plan) => (
                          <option key={plan.id} value={plan.id}>{plan.name}</option>
                        ))}
                      </select>
                      <label className="ops-vm-bundle-auto-toggle" title="登记后是否默认启用自动调度">
                        <input
                          type="checkbox"
                          checked={row.automation_enabled}
                          disabled={modalBusy}
                          aria-label={`第 ${idx + 1} 台启用自动调度`}
                          onChange={(event) => setBundleRows((prev) => prev.map((item, i) => (
                            i === idx ? { ...item, automation_enabled: event.target.checked } : item
                          )))}
                        />
                        <span>自动调度</span>
                      </label>
                      <span className="ops-vm-bundle-meta mono">
                        {row.account_username
                          ? `账号 ${row.account_username}${row.has_password ? "（含密）" : "（无密）"}`
                          : "无账号"}
                        {modCount !== null ? ` · 改${modCount}项` : ` · ${row.preset_label}`}
                      </span>
                      <button
                        type="button"
                        className="icon-button sc-icon-mini"
                        title="移除该条目"
                        aria-label={`移除第 ${idx + 1} 条克隆配置`}
                        disabled={modalBusy}
                        onClick={() => setBundleRows((prev) => prev.filter((_, i) => i !== idx))}
                      >
                        <Trash2 size={12} aria-hidden="true" />
                      </button>
                    </div>
                  );
                })}
                <div className="ops-vm-bundle-summary mono">
                  共 {bundleRows.length} 台 · 自动调度开启 {bundleAutomationCount} 台
                  {bundleCompleteCredCount > 0 ? ` · 含完整账密 ${bundleCompleteCredCount} 台` : ""}
                </div>
              </div>
            )}
          </div>
        )}

        <div className="ops-vm-clone-options">
          <div className="sc-clone-checks">
            <label className="switch-row">
              <input
                type="checkbox"
                checked={autoEnrollGuard}
                disabled={modalBusy}
                onChange={(event) => setAutoEnrollGuard(event.target.checked)}
              />
              <span>自动刷新唯一设备指纹并纳管配置守护</span>
            </label>
            <label className="switch-row">
              <input
                type="checkbox"
                checked={autoRegisterNodes || effectiveAutoLogin}
                disabled={effectiveAutoLogin || modalBusy}
                onChange={(event) => setAutoRegisterNodes(event.target.checked)}
              />
              <span>
                自动登记到 LDP 节点列表
                {effectiveAutoLogin ? "（自动登号与直播接管必需）" : ""}
              </span>
            </label>
            <label className="switch-row">
              <input
                type="checkbox"
                checked={autoPushScriptConfig && hasAnyScriptConfig}
                disabled={!hasAnyScriptConfig || modalBusy}
                onChange={(event) => setAutoPushScriptConfig(event.target.checked)}
              />
              <span>克隆后自动排队写入各自脚本配置</span>
            </label>
            {allowCredentials && (
              <>
                <label className="switch-row">
                  <input
                    type="checkbox"
                    checked={saveToVaultEnabled}
                    disabled={modalBusy}
                    onChange={(event) => {
                      const next = event.target.checked;
                      setSaveToVaultEnabled(next);
                      if (!next) setVaultAutoReloginEnabled(false);
                    }}
                  />
                  <span>
                    加密保存账号密码到新节点安全凭据库
                    {mode === "bundle" && bundleRows.length > 0 ? `（当前 ${bundleCompleteCredCount} 条含完整账密）` : ""}
                  </span>
                </label>
                <label className="switch-row">
                  <input
                    type="checkbox"
                    checked={autoLoginEnabled}
                    disabled={loginTemplates.length === 0 || modalBusy}
                    onChange={(event) => {
                      const next = event.target.checked;
                      setAutoLoginEnabled(next);
                      if (next) setAutoRegisterNodes(true);
                    }}
                  />
                  <span>
                    克隆与配置完成后立即自动登号
                    {loginTemplates.length === 0 ? "（请先在「登号模板」创建模板）" : ""}
                  </span>
                </label>
              </>
            )}
          </div>
          {effectiveSaveToVault && (
            <div className="lt-clone-login-row">
              <label className="sc-field-row">
                <span className="sc-field-label">凭据库绑定模板（可选）</span>
                <select
                  aria-label="选择凭据库绑定登号模板"
                  disabled={modalBusy}
                  value={vaultTemplateId}
                  onChange={(event) => {
                    const nextId = event.target.value;
                    setVaultTemplateId(nextId);
                    const nextTpl = loginTemplates.find((tpl) => tpl.id === nextId) ?? null;
                    if (!isTemplateUnattendedReady(nextTpl) && !(effectiveAutoLogin && !nextId)) {
                      setVaultAutoReloginEnabled(false);
                    }
                  }}
                >
                  <option value="">{effectiveAutoLogin ? "跟随立即登号模板" : "暂不绑定模板"}</option>
                  {loginTemplates.map((tpl) => (
                    <option key={tpl.id} value={tpl.id}>
                      {tpl.name}{isTemplateUnattendedReady(tpl) ? "（已开检测）" : "（未开检测）"}
                    </option>
                  ))}
                </select>
              </label>
              <label className="switch-row lt-clone-relogin-check">
                <input
                  type="checkbox"
                  checked={effectiveAutoReloginEnabled}
                  disabled={!canVaultAutoRelogin || modalBusy}
                  onChange={(event) => setVaultAutoReloginEnabled(event.target.checked)}
                />
                <span>
                  默认开启开机掉登录自动重登
                  {!canVaultAutoRelogin ? "（需选已开检测模板）" : ""}
                </span>
              </label>
            </div>
          )}
          {effectiveAutoLogin && loginTemplates.length > 0 && (
            <div className="lt-clone-login-row">
              <label className="sc-field-row">
                <span className="sc-field-label">立即登号动作模板</span>
                <select
                  aria-label="选择克隆后自动登号模板"
                  disabled={modalBusy}
                  value={autoLoginTemplateId}
                  onChange={(event) => setAutoLoginTemplateId(event.target.value)}
                >
                  {loginTemplates.map((tpl) => (
                    <option key={tpl.id} value={tpl.id}>{tpl.name}</option>
                  ))}
                </select>
              </label>
              {mode === "bundle" && (
                <label className="sc-inline-num">
                  <span>登号并发</span>
                  <input
                    type="number"
                    min={1}
                    max={4}
                    disabled={modalBusy}
                    value={autoLoginConcurrency}
                    onChange={(event) => setAutoLoginConcurrency(Math.max(1, Math.min(4, Number(event.target.value) || 1)))}
                  />
                </label>
              )}
            </div>
          )}
          {autoPushScriptConfig && hasAnyScriptConfig && (
            <label className="sc-inline-num">
              <span>配置写入并发</span>
              <input
                type="number"
                min={1}
                max={12}
                disabled={modalBusy}
                value={pushConcurrency}
                onChange={(event) => setPushConcurrency(Math.max(1, Math.min(12, Number(event.target.value) || 1)))}
              />
            </label>
          )}
        </div>
      </div>

      <div className="button-row confirm-actions">
        <button type="button" className="secondary-button" disabled={modalBusy} onClick={handleClose}>取消</button>
        <button
          type="button"
          className="primary-button"
          disabled={!canProceedNext}
          onClick={() => void handleNextPreview()}
        >
          <Copy size={14} aria-hidden="true" />
          <span>{preparingPreview ? "准备预检…" : "下一步：预检并提交"}</span>
        </button>
      </div>
        </>
      )}
    </ModalShell>
  );
}

function VmRemoveModal({
  coreId,
  items,
  onClose,
  onConfirm,
}: {
  coreId: string;
  items: VmConfigGuardItem[];
  onClose: () => void;
  onConfirm: (autoUnregisterNodes: boolean) => void;
}) {
  const [autoUnregister, setAutoUnregister] = useState(true);
  const registeredCount = items.filter((item) => item.configured_in_ldp).length;

  return (
    <ModalShell className="ops-vm-remove-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>确认删除 {items.length} 台雷电虚拟机</h2>
          <p className="mono">{coreId} · 删除底层磁盘与配置文件，操作不可撤销</p>
        </div>
        <button
          className="ghost-button icon-button"
          type="button"
          title="关闭"
          aria-label="关闭删除虚拟机确认弹窗"
          onClick={onClose}
        >
          <X size={16} aria-hidden="true" />
        </button>
      </div>

      <div className="ops-vm-remove-body">
        <div className="ops-vm-remove-warning" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            将按宿主机独占维护流程暂退隔离 Vulkan（如已开启）、执行 <span className="mono">ldconsole remove</span> 并自动移出配置守护基线。
          </span>
        </div>

        <div className="ops-vm-remove-list mono">
          {items.map((item) => {
            const name = item.current_summary?.player_name ?? item.summary?.player_name ?? `leidian${item.node_id}`;
            return (
              <div key={item.node_id} className="ops-vm-remove-row">
                <strong>#{String(item.node_id).padStart(2, "0")}</strong>
                <span>{name}</span>
                <span className="ops-vm-remove-tag">
                  {item.configured_in_ldp ? `已登记 LDP（${item.ldp_name || item.node_id}）` : "未登记 LDP"}
                </span>
              </div>
            );
          })}
        </div>

        {registeredCount > 0 && (
          <label className="switch-row ops-vm-remove-check">
            <input
              type="checkbox"
              checked={autoUnregister}
              onChange={(event) => setAutoUnregister(event.target.checked)}
            />
            <span>删除成功后同步从 LDP 节点列表与代理端口映射中注销（涉及 {registeredCount} 台）</span>
          </label>
        )}
      </div>

      <div className="button-row confirm-actions">
        <button type="button" className="secondary-button" data-modal-focus onClick={onClose}>取消</button>
        <button
          type="button"
          className="danger-button"
          disabled={items.length === 0 || items.length > 20}
          onClick={() => onConfirm(autoUnregister)}
        >
          <Trash2 size={14} aria-hidden="true" />
          <span>{items.length > 20 ? "单批最多删除 20 台" : "下一步：预检并删除"}</span>
        </button>
      </div>
    </ModalShell>
  );
}
