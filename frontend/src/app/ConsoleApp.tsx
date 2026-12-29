import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Eye, EyeOff, LogOut, MoonStar, RefreshCw, Sun, X } from "lucide-react";
import {
  acknowledgeDashboardAlerts,
  fetchNode,
  formatHttpErrorMessage,
  pauseTaskCenter,
  resumeTaskCenter,
  startTaskCenter,
  stopTaskCenter,
} from "../api";
import { DashboardPage } from "../features/dashboard/DashboardPage";
import {
  collectNodeProxyEgressOptions,
  filterNodes,
  filterNodesByStatus,
  resolveNodeProxyFilter,
  type NodeProxyFilterValue,
} from "../features/nodes/logic";
import {
  formatBatchSubmitNotice,
  type BatchNodeAction,
} from "../features/nodes/batchOperationsLogic";
import { NodeOperationsDock } from "../features/nodes/NodeOperationsDock";
import { useNodeOperations } from "../features/nodes/useNodeOperations";
import { nodeIdentity } from "../features/nodes/utils";
import { BrandMark, ConfirmModal, ModalShell } from "../features/shared/ui";
import { OpsErrorBoundary } from "../features/ops/OpsErrorBoundary";
import { OpsHealthBadge, useOpsHealthBadge } from "../features/ops/OpsHealthBadge";
import type { HostResourceRangeHint, OpsSubTab } from "../features/ops/types";
import { TASK_CENTER_CONFIRMATION, UNSAVED_SETTINGS_CONFIRMATION, STALE_SYNC_MS } from "./constants";
import { Sidebar } from "./Sidebar";
import { useConsoleData } from "./useConsoleData";
import type { Page, SettingsDiscardAction, TaskCenterLifecycleAction, Theme } from "./types";
import type { NodeSortMode, NodeStatusFilter } from "../features/nodes/NodesPage";
import type { SettingsTab } from "../features/settings/constants";
import type { NodeInfo } from "../types";

const LazyNodesPage = lazy(async () => ({ default: (await import("../features/nodes/NodesPage")).NodesPage }));
const LazyProxyPage = lazy(async () => ({ default: (await import("../features/proxy/ProxyPage")).ProxyPage }));
const LazyOpsPage = lazy(async () => ({ default: (await import("../features/ops/OpsPage")).OpsPage }));
const LazySettingsPage = lazy(async () => ({ default: (await import("../features/settings/SettingsPage")).SettingsPage }));
const LazyNodeModal = lazy(async () => ({ default: (await import("../features/nodes/NodeModal")).NodeModal }));
const LazyBatchModal = lazy(async () => ({ default: (await import("../features/nodes/BatchModal")).BatchModal }));

export function ConsoleApp({
  theme,
  onToggleTheme,
  onLogout,
}: {
  theme: Theme;
  onToggleTheme: () => void;
  onLogout: () => void;
}) {
  const [page, setPage] = useState<Page>("dashboard");
  const [selectedNodeKey, setSelectedNodeKey] = useState<string | null>(null);
  const [selectedNodeSnapshot, setSelectedNodeSnapshot] = useState<NodeInfo | null>(null);
  const [batchOpen, setBatchOpen] = useState(false);
  const [batchInitialNodes, setBatchInitialNodes] = useState<NodeInfo[] | undefined>(undefined);
  const [cancellingQueuedOps, setCancellingQueuedOps] = useState(false);
  const [query, setQuery] = useState("");
  const [nodeSortMode, setNodeSortMode] = useState<NodeSortMode>("attention");
  const [nodeStatusFilter, setNodeStatusFilter] = useState<NodeStatusFilter>("all");
  const [nodeGroupByStatus, setNodeGroupByStatus] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem("ldplayer2.nodes.groupByStatus") === "true";
    } catch {
      return false;
    }
  });
  const handleNodeGroupByStatusChange = useCallback((next: boolean) => {
    setNodeGroupByStatus(next);
    try {
      window.localStorage.setItem("ldplayer2.nodes.groupByStatus", next ? "true" : "false");
    } catch {
      // ignore storage errors
    }
  }, []);
  const [nodeProxyFilter, setNodeProxyFilter] = useState<NodeProxyFilterValue>("all");
  const [privacyMode, setPrivacyMode] = useState(false);
  const [settingsDirty, setSettingsDirty] = useState(false);
  const [requestedSettingsTab, setRequestedSettingsTab] = useState<{
    tab: SettingsTab;
    proxyTab?: "egresses" | "receivers" | "cores";
    coreId?: string;
    nonce: number;
  } | null>(null);
  const [requestedOpsTab, setRequestedOpsTab] = useState<{
    tab: OpsSubTab;
    coreId?: string;
    rangeHint?: HostResourceRangeHint;
    nonce: number;
  } | null>(null);
  const [requestedProxyCore, setRequestedProxyCore] = useState<{ coreId: string; nonce: number } | null>(null);
  const [pendingLifecycleAction, setPendingLifecycleAction] = useState<TaskCenterLifecycleAction | null>(null);
  const [pendingSettingsDiscard, setPendingSettingsDiscard] = useState<SettingsDiscardAction | null>(null);
  const [lifecycleBusy, setLifecycleBusy] = useState(false);
  const [acknowledgingAlerts, setAcknowledgingAlerts] = useState(false);
  const [lifecycleError, setLifecycleError] = useState("");
  const [actionError, setActionError] = useState("");
  const [livePreviewActive, setLivePreviewActive] = useState(false);
  const [dockNotice, setDockNotice] = useState("");
  const lifecycleRequestInFlightRef = useRef(false);
  const dockNoticeTimerRef = useRef<number | null>(null);
  const nodesRef = useRef<NodeInfo[]>([]);
  const requestedOpsTabNonceRef = useRef(0);

  const autoRefreshPaused = selectedNodeKey !== null;
  const {
    dashboard,
    nodes,
    nodesLoaded,
    dashboardError,
    nodesError,
    schedulerPreview,
    previewHealth,
    stuckPreviews,
    stuckPreviewsLoading,
    stuckPreviewsError,
    runtimeMetrics,
    runtimeMetricsRange,
    operationalEvents,
    loading,
    error,
    operationsError,
    refreshing,
    lastSyncedAt,
    consecutiveFailures,
    pollIntervalSeconds,
    refresh,
    changeRuntimeMetricsRange,
  } = useConsoleData(page, { autoRefreshPaused, viewerPingPaused: livePreviewActive });

  const opsHealth = useOpsHealthBadge();
  const handleRefresh = useCallback(() => {
    void refresh({ force: true });
  }, [refresh]);
  const handleRefreshOpsHealth = useCallback(() => opsHealth.refreshHealth(), [opsHealth.refreshHealth]);
  const handleConsumeRequestedTab = useCallback(() => setRequestedSettingsTab(null), []);
  const handleConsumeRequestedCore = useCallback(() => setRequestedProxyCore(null), []);
  const handleConsumeRequestedOpsTab = useCallback((nonce?: number) => {
    setRequestedOpsTab((current) => (
      current && (nonce === undefined || current.nonce === nonce) ? null : current
    ));
  }, []);
  const nodeOperations = useNodeOperations({
    onOperationSettled: handleRefresh,
  });

  nodesRef.current = nodes;

  useEffect(() => () => {
    if (dockNoticeTimerRef.current !== null) window.clearTimeout(dockNoticeTimerRef.current);
  }, []);

  function applyPageChange(nextPage: Page) {
    if (page === "settings") setSettingsDirty(false);
    if (nextPage !== "ops") setRequestedOpsTab(null);
    setPage(nextPage);
    window.scrollTo({ top: 0, left: 0 });
    void opsHealth.refreshHealth();
    void refresh({ force: true }, nextPage);
  }

  function applyPageIntent(intent?: {
    proxyCoreId?: string;
    opsTab?: OpsSubTab;
    opsCoreId?: string;
    opsRangeHint?: HostResourceRangeHint;
    settingsTab?: SettingsTab;
    settingsProxyTab?: "egresses" | "receivers" | "cores";
    settingsCoreId?: string;
  }) {
    if (!intent) return;
    const {
      settingsTab,
      settingsProxyTab,
      settingsCoreId,
      proxyCoreId,
      opsTab,
      opsCoreId,
      opsRangeHint,
    } = intent;
    if (settingsTab !== undefined) {
      setRequestedSettingsTab((current) => ({
        tab: settingsTab,
        ...(settingsProxyTab ? { proxyTab: settingsProxyTab } : {}),
        ...(settingsCoreId ? { coreId: settingsCoreId } : {}),
        nonce: (current?.nonce ?? 0) + 1,
      }));
    }
    if (proxyCoreId !== undefined) {
      setRequestedProxyCore((current) => ({ coreId: proxyCoreId, nonce: (current?.nonce ?? 0) + 1 }));
    }
    if (opsTab !== undefined) {
      const nextNonce = ++requestedOpsTabNonceRef.current;
      setRequestedOpsTab({
        tab: opsTab,
        ...(opsCoreId ? { coreId: opsCoreId } : {}),
        ...(opsRangeHint ? { rangeHint: opsRangeHint } : {}),
        nonce: nextNonce,
      });
    }
  }

  function changePage(
    nextPage: Page,
    intent?: {
      proxyCoreId?: string;
      opsTab?: OpsSubTab;
      opsCoreId?: string;
      opsRangeHint?: HostResourceRangeHint;
      settingsTab?: SettingsTab;
      settingsProxyTab?: "egresses" | "receivers" | "cores";
      settingsCoreId?: string;
    },
  ): boolean {
    if (nextPage === page) {
      applyPageIntent(intent);
      return true;
    }
    if (page === "settings" && settingsDirty) {
      setPendingSettingsDiscard({ type: "page", page: nextPage, ...intent });
      return false;
    }
    applyPageIntent(intent);
    applyPageChange(nextPage);
    return true;
  }

  const changePageRef = useRef(changePage);
  changePageRef.current = changePage;

  function openSettingsTab(tab: SettingsTab): boolean {
    return changePage("settings", { settingsTab: tab });
  }

  const handleOpenProxySettings = useCallback((target?: {
    coreId?: string;
    tab?: SettingsTab;
    proxyTab?: "egresses" | "receivers" | "cores";
  }) => {
    changePageRef.current("settings", {
      settingsTab: target?.tab ?? "proxy",
      settingsProxyTab: target?.proxyTab,
      settingsCoreId: target?.coreId,
    });
  }, []);

  function openProxyCore(coreId: string): boolean {
    return changePage("proxy", { proxyCoreId: coreId });
  }

  function openOpsTab(tab: OpsSubTab): boolean {
    if (page === "ops") {
      applyPageIntent({ opsTab: tab });
      window.scrollTo({ top: 0, left: 0 });
      void opsHealth.refreshHealth();
      return true;
    }
    return changePage("ops", { opsTab: tab });
  }

  function openOpsHealth() {
    openOpsTab("health");
  }

  function openOpsResource(coreId: string, options?: { latestAtUtc?: string }): boolean {
    const trimmed = coreId.trim();
    const anchorUtc = options?.latestAtUtc?.trim() || undefined;
    const opsRangeHint: HostResourceRangeHint = {
      kind: "last24h",
      ...(anchorUtc ? { anchorUtc } : {}),
    };
    const intent = {
      opsTab: "health" as const,
      ...(trimmed ? { opsCoreId: trimmed } : {}),
      opsRangeHint,
    };
    if (page === "ops") {
      applyPageIntent(intent);
      window.scrollTo({ top: 0, left: 0 });
      void opsHealth.refreshHealth();
      return true;
    }
    return changePage("ops", intent);
  }

  function handleLogout() {
    if (page === "settings" && settingsDirty) {
      setPendingSettingsDiscard({ type: "logout" });
      return;
    }
    onLogout();
  }

  function confirmSettingsDiscard() {
    if (!pendingSettingsDiscard) return;
    const action = pendingSettingsDiscard;
    setPendingSettingsDiscard(null);
    setSettingsDirty(false);
    if (action.type === "page") {
      applyPageIntent(action);
      closeNodeModal();
      applyPageChange(action.page);
    } else {
      onLogout();
    }
  }

  async function runLifecycleRequest(action: TaskCenterLifecycleAction | "pause" | "resume") {
    if (lifecycleRequestInFlightRef.current) return false;
    lifecycleRequestInFlightRef.current = true;
    const isModalAction = action === "start" || action === "stop";
    try {
      setLifecycleBusy(true);
      if (isModalAction) setLifecycleError("");
      else setActionError("");
      if (action === "start") {
        await startTaskCenter();
      } else if (action === "stop") {
        await stopTaskCenter();
      } else if (action === "pause") {
        await pauseTaskCenter();
      } else {
        await resumeTaskCenter();
      }
      await refresh({ force: true });
      return true;
    } catch (err) {
      const message = formatHttpErrorMessage(err, "任务中心状态切换失败");
      if (isModalAction) setLifecycleError(message);
      else setActionError(message);
      return false;
    } finally {
      lifecycleRequestInFlightRef.current = false;
      setLifecycleBusy(false);
    }
  }

  async function runTaskCenterLifecycleAction(action: TaskCenterLifecycleAction) {
    if (await runLifecycleRequest(action)) {
      setLifecycleError("");
      setPendingLifecycleAction(null);
    }
  }

  async function runImmediateTaskCenterLifecycleAction(action: "pause" | "resume") {
    await runLifecycleRequest(action);
  }

  const hasProxyNodes = useMemo(
    () => nodes.some((node) => node.proxy != null),
    [nodes],
  );
  const proxyEgressOptions = useMemo(
    () => collectNodeProxyEgressOptions(nodes),
    [nodes],
  );
  const effectiveNodeProxyFilter = useMemo(
    () => (hasProxyNodes ? resolveNodeProxyFilter(nodeProxyFilter, proxyEgressOptions) : "all"),
    [hasProxyNodes, nodeProxyFilter, proxyEgressOptions],
  );
  const filteredNodes = useMemo(
    () => filterNodes(nodes, query, effectiveNodeProxyFilter),
    [effectiveNodeProxyFilter, nodes, query],
  );
  const visibleNodes = useMemo(
    () => filterNodesByStatus(filteredNodes, nodeStatusFilter),
    [filteredNodes, nodeStatusFilter],
  );

  const selectedNode = useMemo(
    () => selectedNodeSnapshot && selectedNodeKey ? selectedNodeSnapshot : null,
    [selectedNodeKey, selectedNodeSnapshot],
  );

  const openNodeModal = useCallback((node: NodeInfo) => {
    setSelectedNodeKey(nodeIdentity(node));
    setSelectedNodeSnapshot(node);
  }, []);

  const openBatchModal = useCallback(() => {
    setBatchInitialNodes(undefined);
    setBatchOpen(true);
  }, []);

  const openBatchModalWithSelection = useCallback((selected: NodeInfo[]) => {
    setBatchInitialNodes(selected);
    setBatchOpen(true);
  }, []);

  const closeBatchModal = useCallback(() => {
    setBatchOpen(false);
    setBatchInitialNodes(undefined);
  }, []);

  const showDockNotice = useCallback((message: string, durationMs = 4500) => {
    setDockNotice(message);
    if (dockNoticeTimerRef.current !== null) {
      window.clearTimeout(dockNoticeTimerRef.current);
      dockNoticeTimerRef.current = null;
    }
    if (message) {
      dockNoticeTimerRef.current = window.setTimeout(() => {
        dockNoticeTimerRef.current = null;
        setDockNotice("");
      }, durationMs);
    }
  }, []);

  const handleSubmitBatchNodeOperation = useCallback(async (
    targets: NodeInfo[],
    payload: { action: BatchNodeAction },
    options?: { pauseTaskCenterFirst?: boolean },
  ) => {
    if (options?.pauseTaskCenterFirst) {
      await pauseTaskCenter();
    }
    const result = await nodeOperations.submitBatchNodeOperations(targets, payload);
    const notice = formatBatchSubmitNotice(result);
    if (notice) showDockNotice(notice, 6000);
    if (options?.pauseTaskCenterFirst) {
      void refresh({ force: true });
    }
    return result;
  }, [nodeOperations.submitBatchNodeOperations, refresh, showDockNotice]);

  const handleAcknowledgeAllAlerts = useCallback(async () => {
    if (acknowledgingAlerts) return;
    setAcknowledgingAlerts(true);
    setActionError("");
    try {
      const result = await acknowledgeDashboardAlerts({ scope: "all" });
      await refresh({ force: true });
      const clearedParts: string[] = [];
      if (result.cleared_nodes > 0) clearedParts.push(`${result.cleared_nodes} 台节点`);
      if (result.cleared_burst_alerts > 0) clearedParts.push(`${result.cleared_burst_alerts} 条爆发提示`);
      if (result.cleared_mass_drops > 0) clearedParts.push(`${result.cleared_mass_drops} 条掉线摘要`);
      const base = clearedParts.length > 0
        ? `已清除历史异常（${clearedParts.join("、")}）`
        : "当前没有可清除的历史异常";
      const suffix = result.remaining_realtime_abnormal > 0
        ? `，另有 ${result.remaining_realtime_abnormal} 台实时故障未恢复`
        : "";
      showDockNotice(`${base}${suffix}`, 5500);
    } catch (err) {
      setActionError(formatHttpErrorMessage(err, "清除历史异常失败"));
    } finally {
      setAcknowledgingAlerts(false);
    }
  }, [acknowledgingAlerts, refresh, showDockNotice]);

  const handleCancelQueuedOperations = useCallback(async () => {
    if (cancellingQueuedOps) return;
    setCancellingQueuedOps(true);
    try {
      const result = await nodeOperations.cancelQueuedOperations();
      if (result.cancelled_count > 0) {
        showDockNotice(`已取消 ${result.cancelled_count} 项排队操作`);
      }
    } catch (err) {
      showDockNotice(err instanceof Error ? `取消排队失败：${err.message}` : "取消排队失败", 5000);
    } finally {
      setCancellingQueuedOps(false);
    }
  }, [cancellingQueuedOps, nodeOperations.cancelQueuedOperations, showDockNotice]);

  const openNodeByKey = useCallback(async (nodeKey: string) => {
    const matched = nodesRef.current.find((item) => nodeIdentity(item) === nodeKey)
      ?? dashboard?.nodes.find((item) => nodeIdentity(item) === nodeKey);
    if (matched) {
      setDockNotice("");
      if (dockNoticeTimerRef.current !== null) {
        window.clearTimeout(dockNoticeTimerRef.current);
        dockNoticeTimerRef.current = null;
      }
      openNodeModal(matched);
      return;
    }
    const [coreId, rawNodeId] = nodeKey.split(":");
    const nodeId = Number(rawNodeId);
    if (coreId && Number.isInteger(nodeId) && nodeId >= 0) {
      try {
        openNodeModal(await fetchNode({ core_id: coreId, node_id: nodeId, index: nodeId }));
        return;
      } catch {
        // The node may be a deleted tombstone or no longer available.
      }
    }
    setDockNotice("节点已移除或无法读取详情");
    if (dockNoticeTimerRef.current !== null) window.clearTimeout(dockNoticeTimerRef.current);
    dockNoticeTimerRef.current = window.setTimeout(() => {
      dockNoticeTimerRef.current = null;
      setDockNotice("");
    }, 3500);
  }, [dashboard?.nodes, openNodeModal]);

  const closeNodeModal = useCallback(() => {
    setSelectedNodeKey(null);
    setSelectedNodeSnapshot(null);
  }, []);

  const staleSyncThresholdMs = Math.max(STALE_SYNC_MS, pollIntervalSeconds * 3000);
  const syncStale = !autoRefreshPaused && (
    consecutiveFailures > 0 || (lastSyncedAt ? Date.now() - lastSyncedAt.getTime() > staleSyncThresholdMs : false)
  );
  const formattedSyncTime = lastSyncedAt ? formatSyncTime(lastSyncedAt) : "";
  const syncStatusClass = refreshing
    ? "syncing"
    : autoRefreshPaused
      ? "paused"
      : syncStale
        ? "stale"
        : "fresh";
  const syncSquareTone = refreshing
    ? "orange"
    : autoRefreshPaused
      ? "gray"
      : syncStale
        ? "red"
        : "green";
  const syncStatusText = refreshing
    ? "正在同步"
    : autoRefreshPaused
      ? "详情查看中，同步已暂停"
      : lastSyncedAt
        ? syncStale
          ? `过期 ${formattedSyncTime}`
          : `已同步 ${formattedSyncTime}`
        : "等待同步";
  const syncCompactText = refreshing
    ? "同步中"
    : autoRefreshPaused
      ? "已暂停"
      : lastSyncedAt
        ? formattedSyncTime
        : "等待";
  const cardPreviewPaused = selectedNodeKey !== null || livePreviewActive || Boolean(previewHealth?.worker.paused);
  const cardPreviewIntervalSeconds = previewHealth?.worker.active_interval_seconds ?? 30;
  const taskCenterState = dashboard?.task_center.state
    ?? dashboard?.task_center.scheduler.lifecycle_state
    ?? (dashboard?.task_center.running ? "running" : "stopped");

  return (
    <div className={`app-shell ${privacyMode ? "privacy-mode" : ""}`.trim()}>
      <section className="main-panel">
        <header className="topbar">
          <div className="topbar-inner">
            <div className="topbar-leading">
              <span className="brand-wordmark mono" title="LDPLAYER2 // SYS">
                <BrandMark />
                <span>LDPLAYER2 // SYS</span>
              </span>
              <Sidebar
                page={page}
                onPageChange={changePage}
                onLogout={handleLogout}
              />
            </div>
            <div className="topbar-actions">
              <OpsHealthBadge
                health={opsHealth.health}
                error={opsHealth.error}
                active={page === "ops"}
                onClick={openOpsHealth}
              />
              <span
                className={`sync-status mono ${syncStatusClass}`}
                role="status"
                aria-live="polite"
                aria-label={syncStatusText}
                title={syncStatusText}
              >
                <span className={`sq ${syncSquareTone}`} aria-hidden="true" />
                <span className="sync-status-full">{syncStatusText}</span>
                <span className="sync-status-compact">{syncCompactText}</span>
              </span>
              <button
                className={`icon-button ${refreshing ? "is-refreshing" : ""}`.trim()}
                type="button"
                title="刷新"
                aria-label="刷新"
                onClick={handleRefresh}
              >
                <RefreshCw size={16} aria-hidden="true" />
              </button>
              <button
                className={`icon-button ${privacyMode ? "active" : ""}`.trim()}
                type="button"
                title={privacyMode ? "关闭隐私模式" : "开启隐私模式"}
                aria-label={privacyMode ? "关闭隐私模式" : "开启隐私模式"}
                aria-pressed={privacyMode}
                onClick={() => setPrivacyMode((current) => !current)}
              >
                {privacyMode ? <EyeOff size={16} aria-hidden="true" /> : <Eye size={16} aria-hidden="true" />}
              </button>
              <button
                className="icon-button"
                type="button"
                title={theme === "dark" ? "切换浅色模式" : "切换深色模式"}
                aria-label={theme === "dark" ? "切换浅色模式" : "切换深色模式"}
                onClick={onToggleTheme}
              >
                {theme === "dark" ? <Sun size={16} aria-hidden="true" /> : <MoonStar size={16} aria-hidden="true" />}
              </button>
              <button
                className="icon-button topbar-logout"
                type="button"
                title="退出登录"
                aria-label="退出登录"
                onClick={handleLogout}
              >
                <LogOut size={16} aria-hidden="true" />
              </button>
            </div>
          </div>
        </header>
        <div className="main-container">
          {error && page !== "ops" && <div className="banner-error" role="alert">{error}</div>}
          {actionError && page !== "ops" && (
            <div className="banner-error banner-error-dismissible" role="alert">
              <span>{actionError}</span>
              <button
                className="banner-error-close"
                type="button"
                title="关闭提示"
                aria-label="关闭操作错误提示"
                onClick={() => setActionError("")}
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
          )}
          {page === "ops" ? (
            <OpsErrorBoundary resetKey={requestedOpsTab?.nonce ?? 0}>
              <Suspense fallback={<div className="loading-state">加载运维页面...</div>}>
                <LazyOpsPage
                  requestedTab={requestedOpsTab}
                  onConsumeRequestedTab={handleConsumeRequestedOpsTab}
                  health={opsHealth.health}
                  healthLoading={opsHealth.loading}
                  healthRefreshing={opsHealth.refreshing}
                  healthError={opsHealth.error}
                  healthUpdatedAt={opsHealth.lastUpdatedAt}
                  readCursorId={opsHealth.readCursorId}
                  onRefreshHealth={handleRefreshOpsHealth}
                  onMarkAllRead={opsHealth.markAllRead}
                />
              </Suspense>
            </OpsErrorBoundary>
          ) : loading ? (
            <div className="loading-state">加载控制台数据...</div>
          ) : page === "dashboard" ? (
            <DashboardPage
              dashboard={dashboard}
              nodes={dashboard?.nodes ?? []}
              schedulerPreview={schedulerPreview}
              previewHealth={previewHealth}
              stuckPreviews={stuckPreviews}
              stuckPreviewsLoading={stuckPreviewsLoading}
              stuckPreviewsError={stuckPreviewsError}
              runtimeMetrics={runtimeMetrics}
              runtimeMetricsRange={runtimeMetricsRange}
              operationalEvents={operationalEvents}
              operationsError={operationsError}
              error={dashboardError || error}
              onRetry={handleRefresh}
              onRuntimeMetricsRangeChange={changeRuntimeMetricsRange}
              onStart={() => {
                setLifecycleError("");
                setPendingLifecycleAction("start");
              }}
              onStop={() => {
                setLifecycleError("");
                setPendingLifecycleAction("stop");
              }}
              onPause={() => void runImmediateTaskCenterLifecycleAction("pause")}
              onResume={() => void runImmediateTaskCenterLifecycleAction("resume")}
              lifecycleBusy={lifecycleBusy}
              privacyMode={privacyMode}
              onOpenNode={openNodeModal}
              onOpenProxy={() => changePage("proxy")}
              onOpenOpsResource={openOpsResource}
              onOpenOpsQueue={() => openOpsTab("jobs")}
              onAcknowledgeAlerts={handleAcknowledgeAllAlerts}
              acknowledgingAlerts={acknowledgingAlerts}
            />
          ) : page === "nodes" ? (
            <Suspense fallback={<div className="loading-state">加载节点...</div>}>
              <LazyNodesPage
                nodes={filteredNodes}
                allNodes={nodes}
                previewHealth={previewHealth}
                query={query}
                sortMode={nodeSortMode}
                statusFilter={nodeStatusFilter}
                groupByStatus={nodeGroupByStatus}
                hasProxyNodes={hasProxyNodes}
                proxyFilter={effectiveNodeProxyFilter}
                proxyEgressOptions={proxyEgressOptions}
                privacyMode={privacyMode}
                cardPreviewPaused={cardPreviewPaused}
                cardPreviewIntervalSeconds={cardPreviewIntervalSeconds}
                taskCenterState={taskCenterState}
                activeOperations={nodeOperations.activeOperations}
                hostExclusiveCores={dashboard?.ops_maintenance?.host_exclusive_cores}
                loadError={!nodesLoaded ? nodesError : ""}
                onQuery={setQuery}
                onSortModeChange={setNodeSortMode}
                onStatusFilterChange={setNodeStatusFilter}
                onGroupByStatusChange={handleNodeGroupByStatusChange}
                onProxyFilterChange={setNodeProxyFilter}
                onOpenNode={openNodeModal}
                onBatch={openBatchModal}
                onBatchWithSelection={openBatchModalWithSelection}
                onSubmitBatchOperation={handleSubmitBatchNodeOperation}
                onAcknowledgeAlerts={handleAcknowledgeAllAlerts}
                acknowledgingAlerts={acknowledgingAlerts}
              />
            </Suspense>
          ) : page === "proxy" ? (
            <Suspense fallback={<div className="loading-state">加载代理状态...</div>}>
              <LazyProxyPage
                privacyMode={privacyMode}
                syncKey={lastSyncedAt?.getTime() ?? 0}
                requestedCore={requestedProxyCore}
                onConsumeRequestedCore={handleConsumeRequestedCore}
                nodes={nodes}
                onOpenNode={openNodeModal}
                onNodesChanged={handleRefresh}
                onOpenProxySettings={handleOpenProxySettings}
              />
            </Suspense>
          ) : (
            <Suspense fallback={<div className="loading-state">加载设置...</div>}>
              <LazySettingsPage
                requestedTab={requestedSettingsTab}
                onConsumeRequestedTab={handleConsumeRequestedTab}
                opsHealth={opsHealth.health}
                onChanged={handleRefresh}
                onDirtyChange={setSettingsDirty}
                onOpenProxyCore={openProxyCore}
                onOpenOpsTab={openOpsTab}
              />
            </Suspense>
          )}
        </div>
      </section>
      {pendingLifecycleAction && (
        <TaskCenterConfirmModal
          action={pendingLifecycleAction}
          busy={lifecycleBusy}
          error={lifecycleError}
          onCancel={() => {
            if (!lifecycleBusy) {
              setLifecycleError("");
              setPendingLifecycleAction(null);
            }
          }}
          onConfirm={() => void runTaskCenterLifecycleAction(pendingLifecycleAction)}
        />
      )}
      {pendingSettingsDiscard && (
        <ConfirmModal
          title={UNSAVED_SETTINGS_CONFIRMATION.title}
          body={UNSAVED_SETTINGS_CONFIRMATION.body}
          confirmText={UNSAVED_SETTINGS_CONFIRMATION.confirmText}
          tone="warning"
          onCancel={() => setPendingSettingsDiscard(null)}
          onConfirm={confirmSettingsDiscard}
        />
      )}
      <NodeOperationsDock
        operations={nodeOperations.visibleOperations}
        syncError={nodeOperations.syncError}
        notice={dockNotice}
        privacyMode={privacyMode}
        cancellingQueued={cancellingQueuedOps}
        onOpenNodeByKey={openNodeByKey}
        onCancelQueued={handleCancelQueuedOperations}
        onDismissOperation={nodeOperations.dismissOperation}
        onClearFinished={nodeOperations.clearFinishedOperations}
      />
      {selectedNode && (
        <Suspense fallback={<LoadingModal title="加载节点详情..." onCancel={closeNodeModal} />}>
          <LazyNodeModal
            key={nodeIdentity(selectedNode)}
            node={selectedNode}
            previewHealth={previewHealth?.nodes.find((item) => item.node_key === selectedNodeKey) ?? null}
            runtimeMetrics={runtimeMetrics}
            runtimeMetricsRange={runtimeMetricsRange}
            privacyMode={privacyMode}
            activeOperation={selectedNodeKey ? nodeOperations.getActiveOperationForNode(selectedNodeKey) : null}
            latestOperation={selectedNodeKey ? nodeOperations.getLatestOperationForNode(selectedNodeKey) : null}
            hostExclusiveMaintenance={Boolean(
              dashboard?.ops_maintenance?.host_exclusive_cores?.includes(selectedNode.core_id ?? "default"),
            )}
            onSubmitOperation={nodeOperations.submitNodeOperation}
            onDismissOperation={nodeOperations.dismissOperation}
            onLivePreviewActiveChange={setLivePreviewActive}
            onClose={closeNodeModal}
            onChanged={handleRefresh}
            onOpenProxyCore={(coreId) => {
              if (openProxyCore(coreId)) closeNodeModal();
            }}
            onOpenOpsQueue={() => {
              if (openOpsTab("jobs")) closeNodeModal();
            }}
            onOpenOpsLoginTemplates={() => {
              if (openOpsTab("login_templates")) closeNodeModal();
            }}
          />
        </Suspense>
      )}
      {batchOpen && (
        <Suspense fallback={<LoadingModal title="加载批量设置..." onCancel={closeBatchModal} />}>
          <LazyBatchModal
            nodes={nodes}
            visibleNodes={visibleNodes}
            initialSelectionNodes={batchInitialNodes}
            onClose={closeBatchModal}
            onChanged={handleRefresh}
          />
        </Suspense>
      )}
    </div>
  );
}

function LoadingModal({ title, onCancel }: { title: string; onCancel: () => void }) {
  return (
    <ModalShell className="small" onClose={onCancel}>
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
        </div>
      </div>
      <div className="loading-state">请稍候...</div>
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={onCancel}>
          取消
        </button>
      </div>
    </ModalShell>
  );
}

function TaskCenterConfirmModal({
  action,
  busy,
  error,
  onCancel,
  onConfirm,
}: {
  action: TaskCenterLifecycleAction;
  busy: boolean;
  error?: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const copy = TASK_CENTER_CONFIRMATION[action];
  return (
    <ConfirmModal
      title={copy.title}
      body={copy.body}
      confirmText={copy.confirmText}
      tone={action === "stop" ? "danger" : "warning"}
      error={error}
      busy={busy}
      onCancel={onCancel}
      onConfirm={onConfirm}
    />
  );
}

function formatSyncTime(value: Date): string {
  return value.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}
