import React, { Suspense, lazy, useMemo, useRef, useState } from "react";
import { Eye, EyeOff, LogOut, MoonStar, RefreshCw, Sun } from "lucide-react";
import { pauseTaskCenter, resumeTaskCenter, startTaskCenter, stopTaskCenter } from "../api";
import { DashboardPage } from "../features/dashboard/DashboardPage";
import {
  collectNodeProxyEgressNames,
  filterNodes,
  resolveNodeProxyFilter,
  type NodeProxyFilterValue,
} from "../features/nodes/logic";
import { NodeOperationsDock } from "../features/nodes/NodeOperationsDock";
import { useNodeOperations } from "../features/nodes/useNodeOperations";
import { nodeIdentity } from "../features/nodes/utils";
import { BrandMark, ConfirmModal, ModalShell } from "../features/shared/ui";
import { OpsErrorBoundary } from "../features/ops/OpsErrorBoundary";
import { OpsHealthBadge, useOpsHealthBadge } from "../features/ops/OpsHealthBadge";
import type { OpsSubTab } from "../features/ops/types";
import { TASK_CENTER_CONFIRMATION, UNSAVED_SETTINGS_CONFIRMATION, STALE_SYNC_MS } from "./constants";
import { Sidebar } from "./Sidebar";
import { useConsoleData } from "./useConsoleData";
import type { Page, SettingsDiscardAction, TaskCenterLifecycleAction, Theme } from "./types";
import type { NodeSortMode } from "../features/nodes/NodesPage";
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
  const [query, setQuery] = useState("");
  const [nodeSortMode, setNodeSortMode] = useState<NodeSortMode>("attention");
  const [nodeProxyFilter, setNodeProxyFilter] = useState<NodeProxyFilterValue>("all");
  const [privacyMode, setPrivacyMode] = useState(false);
  const [settingsDirty, setSettingsDirty] = useState(false);
  const [requestedSettingsTab, setRequestedSettingsTab] = useState<{ tab: SettingsTab; nonce: number } | null>(null);
  const [requestedOpsTab, setRequestedOpsTab] = useState<{ tab: OpsSubTab; nonce: number } | null>(null);
  const [requestedProxyCore, setRequestedProxyCore] = useState<{ coreId: string; nonce: number } | null>(null);
  const [pendingLifecycleAction, setPendingLifecycleAction] = useState<TaskCenterLifecycleAction | null>(null);
  const [pendingSettingsDiscard, setPendingSettingsDiscard] = useState<SettingsDiscardAction | null>(null);
  const [lifecycleBusy, setLifecycleBusy] = useState(false);
  const [livePreviewActive, setLivePreviewActive] = useState(false);
  const lifecycleRequestInFlightRef = useRef(false);

  const autoRefreshPaused = selectedNodeKey !== null;
  const {
    dashboard,
    nodes,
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
    setError,
    refresh,
    changeRuntimeMetricsRange,
  } = useConsoleData(page, { autoRefreshPaused, viewerPingPaused: livePreviewActive });

  const opsHealth = useOpsHealthBadge();
  const nodeOperations = useNodeOperations({
    onOperationSettled: () => {
      void refresh({ force: true });
    },
  });

  function applyPageChange(nextPage: Page) {
    if (page === "settings") setSettingsDirty(false);
    setPage(nextPage);
    window.scrollTo({ top: 0, left: 0 });
    void opsHealth.refreshHealth();
    if (nextPage !== "ops") {
      void refresh({ force: true }, nextPage);
    }
  }

  function changePage(nextPage: Page) {
    if (nextPage === page) return;
    if (page === "settings" && settingsDirty) {
      setPendingSettingsDiscard({ type: "page", page: nextPage });
      return;
    }
    applyPageChange(nextPage);
  }

  function openSettingsTab(tab: SettingsTab) {
    setRequestedSettingsTab((current) => ({ tab, nonce: (current?.nonce ?? 0) + 1 }));
    changePage("settings");
  }

  function openProxyCore(coreId: string) {
    setRequestedProxyCore((current) => ({ coreId, nonce: (current?.nonce ?? 0) + 1 }));
    changePage("proxy");
  }

  function openOpsTab(tab: OpsSubTab) {
    setRequestedOpsTab((current) => ({ tab, nonce: (current?.nonce ?? 0) + 1 }));
    if (page === "ops") {
      window.scrollTo({ top: 0, left: 0 });
      void opsHealth.refreshHealth();
      return;
    }
    changePage("ops");
  }

  function openOpsHealth() {
    openOpsTab("health");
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
      applyPageChange(action.page);
    } else {
      onLogout();
    }
  }

  async function runLifecycleRequest(action: TaskCenterLifecycleAction | "pause" | "resume") {
    if (lifecycleRequestInFlightRef.current) return false;
    lifecycleRequestInFlightRef.current = true;
    try {
      setLifecycleBusy(true);
      setError("");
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
      setError(err instanceof Error ? err.message : "任务中心状态切换失败");
      return false;
    } finally {
      lifecycleRequestInFlightRef.current = false;
      setLifecycleBusy(false);
    }
  }

  async function runTaskCenterLifecycleAction(action: TaskCenterLifecycleAction) {
    if (await runLifecycleRequest(action)) setPendingLifecycleAction(null);
  }

  async function runImmediateTaskCenterLifecycleAction(action: "pause" | "resume") {
    await runLifecycleRequest(action);
  }

  const hasProxyNodes = useMemo(
    () => nodes.some((node) => node.proxy != null),
    [nodes],
  );
  const proxyEgressOptions = useMemo(
    () => collectNodeProxyEgressNames(nodes),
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

  const selectedNode = useMemo(
    () => selectedNodeSnapshot && selectedNodeKey ? selectedNodeSnapshot : null,
    [selectedNodeKey, selectedNodeSnapshot],
  );

  function openNodeModal(node: NodeInfo) {
    setSelectedNodeKey(nodeIdentity(node));
    setSelectedNodeSnapshot(node);
  }

  function openNodeByKey(nodeKey: string) {
    const matched = nodes.find((item) => nodeIdentity(item) === nodeKey);
    if (matched) openNodeModal(matched);
  }

  function closeNodeModal() {
    setSelectedNodeKey(null);
    setSelectedNodeSnapshot(null);
  }

  const syncStale = consecutiveFailures > 0 || (lastSyncedAt ? Date.now() - lastSyncedAt.getTime() > STALE_SYNC_MS : false);
  const formattedSyncTime = lastSyncedAt ? formatSyncTime(lastSyncedAt) : "";
  const syncStatusClass = refreshing ? "syncing" : syncStale ? "stale" : "fresh";
  const syncSquareTone = refreshing ? "orange" : syncStale ? "red" : "green";
  const syncStatusText = refreshing
    ? "正在同步"
    : lastSyncedAt
      ? syncStale
        ? `过期 ${formattedSyncTime}`
        : `已同步 ${formattedSyncTime}`
      : "等待同步";
  const syncCompactText = refreshing
    ? "同步中"
    : lastSyncedAt
      ? formattedSyncTime
      : "等待";
  const cardPreviewPaused = livePreviewActive || Boolean(previewHealth?.worker.paused);
  const cardPreviewIntervalSeconds = previewHealth?.worker.active_interval_seconds ?? 30;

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
              <span className={`sync-status mono ${syncStatusClass}`} title={syncStatusText}>
                <span className={`sq ${syncSquareTone}`} aria-hidden="true" />
                <span className="sync-status-full">{syncStatusText}</span>
                <span className="sync-status-compact">{syncCompactText}</span>
              </span>
              <button
                className={`icon-button ${refreshing ? "is-refreshing" : ""}`.trim()}
                type="button"
                title="刷新"
                aria-label="刷新"
                onClick={() => void refresh({ force: true })}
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
          {error && page !== "ops" && <div className="banner-error">{error}</div>}
          {page === "ops" ? (
            <OpsErrorBoundary resetKey={requestedOpsTab?.nonce ?? 0}>
              <Suspense fallback={<div className="loading-state">加载运维页面...</div>}>
                <LazyOpsPage
                  requestedTab={requestedOpsTab}
                  health={opsHealth.health}
                  healthLoading={opsHealth.loading}
                  healthRefreshing={opsHealth.refreshing}
                  healthError={opsHealth.error}
                  healthUpdatedAt={opsHealth.lastUpdatedAt}
                  readCursorId={opsHealth.readCursorId}
                  onRefreshHealth={() => opsHealth.refreshHealth()}
                  onMarkAllRead={opsHealth.markAllRead}
                />
              </Suspense>
            </OpsErrorBoundary>
          ) : loading ? (
            <div className="loading-state">加载控制台数据...</div>
          ) : page === "dashboard" ? (
            <DashboardPage
              dashboard={dashboard}
              nodes={nodes}
              schedulerPreview={schedulerPreview}
              previewHealth={previewHealth}
              stuckPreviews={stuckPreviews}
              stuckPreviewsLoading={stuckPreviewsLoading}
              stuckPreviewsError={stuckPreviewsError}
              runtimeMetrics={runtimeMetrics}
              runtimeMetricsRange={runtimeMetricsRange}
              operationalEvents={operationalEvents}
              operationsError={operationsError}
              onRuntimeMetricsRangeChange={changeRuntimeMetricsRange}
              onStart={() => setPendingLifecycleAction("start")}
              onStop={() => setPendingLifecycleAction("stop")}
              onPause={() => void runImmediateTaskCenterLifecycleAction("pause")}
              onResume={() => void runImmediateTaskCenterLifecycleAction("resume")}
              lifecycleBusy={lifecycleBusy}
              privacyMode={privacyMode}
              onOpenNode={openNodeModal}
              onOpenProxy={() => changePage("proxy")}
            />
          ) : page === "nodes" ? (
            <Suspense fallback={<div className="loading-state">加载节点...</div>}>
              <LazyNodesPage
                nodes={filteredNodes}
                previewHealth={previewHealth}
                query={query}
                sortMode={nodeSortMode}
                hasProxyNodes={hasProxyNodes}
                proxyFilter={effectiveNodeProxyFilter}
                proxyEgressOptions={proxyEgressOptions}
                privacyMode={privacyMode}
                cardPreviewPaused={cardPreviewPaused}
                cardPreviewIntervalSeconds={cardPreviewIntervalSeconds}
                onQuery={setQuery}
                onSortModeChange={setNodeSortMode}
                onProxyFilterChange={setNodeProxyFilter}
                onOpenNode={openNodeModal}
                onBatch={() => setBatchOpen(true)}
              />
            </Suspense>
          ) : page === "proxy" ? (
            <Suspense fallback={<div className="loading-state">加载代理状态...</div>}>
              <LazyProxyPage
                privacyMode={privacyMode}
                syncKey={lastSyncedAt?.getTime() ?? 0}
                requestedCore={requestedProxyCore}
                nodes={nodes}
                onOpenNode={openNodeModal}
                onNodesChanged={() => void refresh({ force: true })}
                onOpenProxySettings={() => openSettingsTab("proxy")}
              />
            </Suspense>
          ) : (
            <Suspense fallback={<div className="loading-state">加载设置...</div>}>
              <LazySettingsPage
                requestedTab={requestedSettingsTab}
                opsHealth={opsHealth.health}
                onChanged={() => void refresh({ force: true })}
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
          onCancel={() => {
            if (!lifecycleBusy) setPendingLifecycleAction(null);
          }}
          onConfirm={() => void runTaskCenterLifecycleAction(pendingLifecycleAction)}
        />
      )}
      {pendingSettingsDiscard && (
        <ConfirmModal
          title={UNSAVED_SETTINGS_CONFIRMATION.title}
          body={UNSAVED_SETTINGS_CONFIRMATION.body}
          confirmText={UNSAVED_SETTINGS_CONFIRMATION.confirmText}
          onCancel={() => setPendingSettingsDiscard(null)}
          onConfirm={confirmSettingsDiscard}
        />
      )}
      <NodeOperationsDock
        operations={nodeOperations.visibleOperations}
        privacyMode={privacyMode}
        onOpenNodeByKey={openNodeByKey}
        onDismissOperation={nodeOperations.dismissOperation}
        onClearFinished={nodeOperations.clearFinishedOperations}
      />
      {selectedNode && (
        <Suspense fallback={<LoadingModal title="加载节点详情..." />}>
          <LazyNodeModal
            key={nodeIdentity(selectedNode)}
            node={selectedNode}
            previewHealth={previewHealth?.nodes.find((item) => item.node_key === selectedNodeKey) ?? null}
            runtimeMetrics={runtimeMetrics}
            runtimeMetricsRange={runtimeMetricsRange}
            privacyMode={privacyMode}
            activeOperation={selectedNodeKey ? nodeOperations.getActiveOperationForNode(selectedNodeKey) : null}
            latestOperation={selectedNodeKey ? nodeOperations.getLatestOperationForNode(selectedNodeKey) : null}
            onSubmitOperation={nodeOperations.submitNodeOperation}
            onDismissOperation={nodeOperations.dismissOperation}
            onLivePreviewActiveChange={setLivePreviewActive}
            onClose={closeNodeModal}
            onChanged={() => void refresh({ force: true })}
            onOpenProxyCore={(coreId) => {
              closeNodeModal();
              openProxyCore(coreId);
            }}
            onOpenOpsQueue={() => {
              closeNodeModal();
              openOpsTab("jobs");
            }}
          />
        </Suspense>
      )}
      {batchOpen && (
        <Suspense fallback={<LoadingModal title="加载批量设置..." />}>
          <LazyBatchModal nodes={nodes} onClose={() => setBatchOpen(false)} onChanged={() => void refresh({ force: true })} />
        </Suspense>
      )}
    </div>
  );
}

function LoadingModal({ title }: { title: string }) {
  return (
    <ModalShell className="small" onClose={() => undefined}>
      <div className="modal-header">
        <div>
          <h2>{title}</h2>
        </div>
      </div>
      <div className="loading-state">请稍候...</div>
    </ModalShell>
  );
}

function TaskCenterConfirmModal({
  action,
  busy,
  onCancel,
  onConfirm,
}: {
  action: TaskCenterLifecycleAction;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const copy = TASK_CENTER_CONFIRMATION[action];
  return (
    <ConfirmModal
      title={copy.title}
      body={copy.body}
      confirmText={copy.confirmText}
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
