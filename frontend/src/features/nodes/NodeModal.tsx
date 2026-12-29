import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  Camera,
  FileCode2,
  GitBranch,
  HardDrive,
  KeyRound,
  PackagePlus,
  Play,
  Power,
  Radio,
  RotateCw,
  Scissors,
  SlidersHorizontal,
  Video,
  X,
} from "lucide-react";
import {
  acknowledgeDashboardAlerts,
  fetchDetectionEvents,
  fetchNode,
  fetchNodeActionImpact,
  fetchNodeEvents,
  fetchPreviewHealth,
  fetchProxyCoreDetail,
  fetchProxyOverview,
  fetchRuntimeMetrics,
  formatHttpErrorMessage,
  isAbortError,
  previewProxyBindings,
  setNodeWindows,
  updateProxyBindingRoutes,
} from "../../api";
import { runtimeMetricsRequestParams } from "../../runtimeMetrics";
import type {
  DetectionEvent,
  NodeActionImpact,
  NodeInfo,
  NodeOperationAction,
  NodeOperationRecord,
  NodePreviewHealth,
  ProxyAllocationStrategy,
  ProxyBindingPreviewResponse,
  ProxySlotBindingConfig,
  RuntimeMetricsRange,
  RuntimeMetricsResponse,
} from "../../types";
import {
  attentionText,
  formatDateTime,
  formatDuration,
  healthText,
  outcomeText,
  parseWindows,
  stateText,
} from "../../utils";
import { mergeDetectionEvents } from "../events/formatters";
import { runtimeMetricsMatchesRange } from "../dashboard/logic";
import { previewHealthText } from "../shared/previewHealth";
import { maskIpsInText } from "../shared/privacy";
import { ConfirmModal, ModalShell } from "../shared/ui";
import { ScriptTracePanel, type ScriptTraceAnchorRequest } from "../shared/ScriptTracePanel";
import {
  canOpenNodeLivePreview,
  DETAIL_NODE_REFRESH_MS,
  DETECTION_EVENTS_PAGE_SIZE,
  EMPTY_NODE_EVENT_FEED,
  formatAutoRebootBackoff,
  formatNodeActiveOpsLabel,
  formatNodeProxyDetailHealth,
  formatPlan,
  isNodeOpsActive,
  isNodeOpsRecoveryRequired,
  isNodeOpsRunning,
  isNodeRunningForDisplay,
  nodeRuntimeMetricGroupsForNode,
  NODE_ACTION_CONFIRMATION,
  NODE_EVENTS_PAGE_SIZE,
  SCREENSHOT_HISTORY_REFRESH_MS,
  updateNodeEventFeed,
  type NodeAction,
} from "./logic";
import {
  filterSelectableSlotsForRoutes,
  formatBindingConflict,
  formatBindingErrorMessage,
  formatRouteUpdateNotice,
  nodeSyncStateMeta,
  proxyAllocationStrategyLabel,
} from "../proxy/logic";
import { NodeActionImpactBody, DetectionLogPanel, NodeEventsPanel } from "./NodeLogPanels";
import { NodeRuntimeMetricsSection } from "./NodeRuntimeMetricsSection";
import { ScreenshotHistoryPanel } from "./ScreenshotHistoryPanel";
import { LivePreviewLightbox } from "./LivePreviewLightbox";
import { NodeScriptConfigModal } from "./NodeScriptConfigModal";
import { NodeLoginVaultSection } from "./NodeLoginVaultSection";
import { AccountLoginModal } from "../ops/AccountLoginModal";
import { LoginActionRecorderModal } from "../ops/LoginActionRecorderModal";
import { OpsJobCreatorModal } from "../ops/OpsJobCreatorModal";
import { fetchConfigGuard, mutateConfigGuard } from "../ops/api";
import {
  ConfigGuardConfirmModal,
  ConfigGuardDiffTable,
  ConfigGuardEditModal,
  ConfigGuardStatusChip,
  type ConfigGuardConfirmState,
} from "../ops/ConfigGuardShared";
import {
  canAdoptConfigGuardItem,
  canEditConfigGuardItem,
  canEnrollConfigGuardItem,
  canResetCircuitConfigGuardItem,
  canRestoreConfigGuardItem,
  canUnenrollConfigGuardItem,
  formatConfigGuardError,
  formatConfigGuardFlags,
  formatConfigGuardSpec,
  isConfigGuardEditBlockedByRunning,
  isConfigGuardRestoreBlockedByRunning,
  resolveConfigGuardBannerMeta,
  resolveConfigGuardReasonLabel,
  summarizeConfigGuardActionResult,
} from "../ops/logic";
import type {
  OpsCreatorMode,
  VmConfigGuardAction,
  VmConfigGuardInspectResponse,
  VmConfigGuardPatch,
} from "../ops/types";
import { nodeIdentity, syncWindowsFromNode } from "./utils";
import {
  formatNodeOperationError,
  formatOperationElapsed,
  isNodeOperationActive,
  isRequestTimeoutError,
  NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE,
  nodeOperationActionLabel,
  nodeOperationPhaseLabel,
  nodeOperationSquareTone,
} from "./nodeOperationsLogic";
import type { SubmitNodeOperationPayload, SubmitNodeOperationResult } from "./useNodeOperations";

type NodeDetailTab = "overview" | "runtime" | "logs";
type NodeLogSubTab = "events" | "detection" | "trace";
const DETAIL_RUNTIME_METRICS_REFRESH_MS = 30000;

export function NodeModal({
  node,
  previewHealth,
  runtimeMetrics,
  runtimeMetricsRange,
  privacyMode,
  activeOperation = null,
  latestOperation = null,
  hostExclusiveMaintenance = false,
  onSubmitOperation,
  onDismissOperation,
  onLivePreviewActiveChange,
  onClose,
  onChanged,
  onOpenProxyCore,
  onOpenOpsQueue,
  onOpenOpsLoginTemplates,
}: {
  node: NodeInfo;
  previewHealth: NodePreviewHealth | null;
  runtimeMetrics: RuntimeMetricsResponse | null;
  runtimeMetricsRange: RuntimeMetricsRange;
  privacyMode: boolean;
  activeOperation?: NodeOperationRecord | null;
  latestOperation?: NodeOperationRecord | null;
  hostExclusiveMaintenance?: boolean;
  onSubmitOperation: (node: NodeInfo, payload: SubmitNodeOperationPayload) => Promise<SubmitNodeOperationResult>;
  onDismissOperation: (opId: string) => void;
  onLivePreviewActiveChange: (active: boolean) => void;
  onClose: () => void;
  onChanged: () => void;
  onOpenProxyCore?: (coreId: string) => void;
  onOpenOpsQueue?: () => void;
  onOpenOpsLoginTemplates?: () => void;
}) {
  const [nodeState, setNodeState] = useState(node);
  const [previewHealthState, setPreviewHealthState] = useState<NodePreviewHealth | null>(previewHealth);
  const [nodeRuntimeMetricsRange, setNodeRuntimeMetricsRange] = useState<RuntimeMetricsRange>(runtimeMetricsRange);
  const [nodeRuntimeMetricsData, setNodeRuntimeMetricsData] = useState<RuntimeMetricsResponse | null>(runtimeMetrics);
  const [nodeRuntimeMetricsLoading, setNodeRuntimeMetricsLoading] = useState(runtimeMetrics == null);
  const [nodeRuntimeMetricsError, setNodeRuntimeMetricsError] = useState("");
  const [windows, setWindows] = useState(syncWindowsFromNode(node));
  const windowsBaseRef = useRef(syncWindowsFromNode(node));
  const windowsRef = useRef(windows);
  windowsRef.current = windows;
  const windowsDirty = windows.trim() !== windowsBaseRef.current.trim();
  const [pendingLeaveAction, setPendingLeaveAction] = useState<{ run: () => void } | null>(null);
  const [loginVaultRefreshNonce, setLoginVaultRefreshNonce] = useState(0);
  const [busy, setBusy] = useState("");
  const [submittingAction, setSubmittingAction] = useState<NodeOperationAction | "">("");
  const [operationNowMs, setOperationNowMs] = useState(() => Date.now());
  const [error, setError] = useState("");
  const [conflictNotice, setConflictNotice] = useState("");
  const [screenshotRefreshNonce, setScreenshotRefreshNonce] = useState(0);
  const [pendingAction, setPendingAction] = useState<NodeAction | null>(null);
  const [actionImpact, setActionImpact] = useState<NodeActionImpact | null>(null);
  const [actionImpactError, setActionImpactError] = useState("");
  const [detectionEvents, setDetectionEvents] = useState<DetectionEvent[]>([]);
  const [detectionEventsError, setDetectionEventsError] = useState("");
  const [detectionEventsHasMore, setDetectionEventsHasMore] = useState(false);
  const [detectionEventsNextBefore, setDetectionEventsNextBefore] = useState<string | null>(null);
  const [detectionEventsLoadingMore, setDetectionEventsLoadingMore] = useState(false);
  const [nodeEventFeed, setNodeEventFeed] = useState(EMPTY_NODE_EVENT_FEED);
  const nodeEventFeedRef = useRef(nodeEventFeed);
  const [nodeEventsError, setNodeEventsError] = useState("");
  const [nodeEventsLoadingMore, setNodeEventsLoadingMore] = useState(false);
  const olderNodeEventsRequest = useRef<AbortController | null>(null);
  const historyEscapeRef = useRef<(() => boolean) | null>(null);
  const [livePreviewOpen, setLivePreviewOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<NodeDetailTab>("overview");
  const [activeLogTab, setActiveLogTab] = useState<NodeLogSubTab>("events");
  const [traceAnchorRequest, setTraceAnchorRequest] = useState<ScriptTraceAnchorRequest | null>(null);
  const traceAnchorNonceRef = useRef(0);
  const [pageVisible, setPageVisible] = useState(() => (
    typeof document === "undefined" ? true : document.visibilityState === "visible"
  ));
  const [coreProxyEnabled, setCoreProxyEnabled] = useState(false);
  const [coreAvailableSlots, setCoreAvailableSlots] = useState<ProxySlotBindingConfig[]>([]);
  const [routeSwitchOpen, setRouteSwitchOpen] = useState(false);
  const [scriptConfigOpen, setScriptConfigOpen] = useState(false);
  const [accountLoginOpen, setAccountLoginOpen] = useState(false);
  const [recorderOpen, setRecorderOpen] = useState(false);
  const [recorderHint, setRecorderHint] = useState("");
  const [opsCreatorMode, setOpsCreatorMode] = useState<OpsCreatorMode | null>(null);
  const [proxyNotice, setProxyNotice] = useState("");
  const nodeStateRef = useRef(nodeState);
  nodeStateRef.current = nodeState;
  const nodeRuntimeMetricsRangeRef = useRef(nodeRuntimeMetricsRange);
  const runtimeMetricsRequestIdRef = useRef(0);
  const runtimeMetricsControllerRef = useRef<AbortController | null>(null);
  const nodeEventsLoadedAtRef = useRef(0);
  const detailRequestGenerationRef = useRef(0);
  const windowsEditVersionRef = useRef(0);
  const trackedActiveOpIdRef = useRef<string | null>(null);
  const previousOpRef = useRef<{ opId: string; status: NodeOperationRecord["status"] } | null>(null);
  const busyFlag = Boolean(busy);
  const statusBarOp = activeOperation ?? latestOperation;
  const statusBarOpActive = Boolean(statusBarOp && isNodeOperationActive(statusBarOp));
  const nodeActionDisabled = busyFlag || Boolean(submittingAction) || Boolean(activeOperation);
  const nodeActionDisabledTitle = activeOperation
    ? `${nodeOperationPhaseLabel(activeOperation)}，完成后可再次操作`
    : submittingAction
      ? "正在提交操作…"
      : undefined;
  const nodeLabel = nodeIdentity(nodeState);
  const nodeRunning = isNodeRunningForDisplay(nodeState);
  const activeOpsLabel = formatNodeActiveOpsLabel(nodeState.active_ops);
  const isOpsRunning = isNodeOpsRunning(nodeState) && Boolean(activeOpsLabel);
  const isOpsRecovery = isNodeOpsRecoveryRequired(nodeState) && Boolean(activeOpsLabel);
  const isOpsActive = isNodeOpsActive(nodeState);
  const isOpsLivePreviewAvailable = Boolean(nodeState.active_ops?.live_preview_available);
  const canLivePreview = canOpenNodeLivePreview(nodeState);
  const launchRebootOpsReason = isOpsRecovery
    ? `该节点存在待恢复运维占位（${activeOpsLabel}），请先到运维队列处理`
    : isOpsRunning
      ? `该节点正在执行${activeOpsLabel}，完成后可再次操作`
      : isOpsActive
        ? `该节点已排入${activeOpsLabel || "运维维护"}，暂不允许启动或重启（仍可退出让槽或前往运维队列取消）`
        : hostExclusiveMaintenance
          ? "所属 Core 正处于宿主机独占维护中，暂不允许启动或重启"
          : undefined;
  const quitScreenshotOpsReason = isOpsRecovery
    ? `该节点存在待恢复运维占位（${activeOpsLabel}），请先到运维队列处理`
    : isOpsRunning
      ? `该节点正在执行${activeOpsLabel}，完成后可再次操作`
      : undefined;
  const launchRebootDisabled = nodeActionDisabled || Boolean(launchRebootOpsReason);
  const launchRebootDisabledTitle = nodeActionDisabledTitle ?? launchRebootOpsReason;
  const quitScreenshotDisabled = nodeActionDisabled || Boolean(quitScreenshotOpsReason);
  const quitScreenshotDisabledTitle = nodeActionDisabledTitle ?? quitScreenshotOpsReason;
  const autoRebootBackoffText = formatAutoRebootBackoff(nodeState);
  const matchedNodeRuntimeMetrics = runtimeMetricsMatchesRange(nodeRuntimeMetricsData, nodeRuntimeMetricsRange)
    ? nodeRuntimeMetricsData
    : null;
  const nodeRuntimeMetricGroups = nodeRuntimeMetricGroupsForNode(matchedNodeRuntimeMetrics, nodeState);
  const pendingActionCopy = pendingAction ? NODE_ACTION_CONFIRMATION[pendingAction] : null;
  const subtitleParts = [
    nodeState.plan_name ?? "未分配计划",
    nodeState.automation_enabled ? "自动化已启用" : "自动化停用",
    `状态：${stateText(nodeState.state)}`,
    activeOpsLabel
      ? (isOpsRunning ? `运维中：${activeOpsLabel}` : isOpsRecovery ? `运维待恢复：${activeOpsLabel}` : `运维排队：${activeOpsLabel}`)
      : "",
    nodeState.health !== "idle" ? `健康：${healthText(nodeState.health)}` : "",
  ].filter(Boolean);
  const subtitleText = subtitleParts.join(" · ");
  const attentionToneClass = nodeState.attention_level === "critical" ? "critical" : "";
  const nodeEvents = nodeEventFeed.events;
  const totalLogCount = nodeEvents.length + detectionEvents.length;

  const handleLocateScriptTrace = useCallback((target: {
    targetTs: string;
    screenshotName?: string | null;
    label?: string;
  }) => {
    const nonce = ++traceAnchorNonceRef.current;
    setTraceAnchorRequest({
      targetTs: target.targetTs,
      screenshotName: target.screenshotName ?? null,
      label: target.label,
      nonce,
    });
    setActiveTab("logs");
    setActiveLogTab("trace");
  }, []);

  const handleClearTraceAnchor = useCallback(() => {
    setTraceAnchorRequest(null);
  }, []);

  const handleSelectLogTab = useCallback((nextTab: NodeLogSubTab) => {
    if (nextTab !== "trace") {
      setTraceAnchorRequest(null);
    }
    setActiveLogTab(nextTab);
  }, []);

  useEffect(() => {
    setTraceAnchorRequest(null);
  }, [nodeState.node_key]);

  useEffect(() => {
    setPreviewHealthState(previewHealth);
  }, [previewHealth]);

  useEffect(() => {
    const nextSynced = syncWindowsFromNode(nodeState);
    if (windowsRef.current.trim() === windowsBaseRef.current.trim()) {
      windowsBaseRef.current = nextSynced;
      setWindows(nextSynced);
    }
  }, [nodeState.runtime_windows]);

  useEffect(() => {
    if (!statusBarOpActive) return undefined;
    setOperationNowMs(Date.now());
    const timer = window.setInterval(() => setOperationNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [statusBarOpActive]);

  useEffect(() => {
    if (activeOperation?.op_id) {
      trackedActiveOpIdRef.current = activeOperation.op_id;
    }
    const previous = previousOpRef.current;
    const candidate = activeOperation ?? latestOperation;
    const settledHere = Boolean(
      candidate
      && !isNodeOperationActive(candidate)
      && (
        (previous && previous.opId === candidate.op_id && (previous.status === "queued" || previous.status === "running"))
        || trackedActiveOpIdRef.current === candidate.op_id
      ),
    );
    previousOpRef.current = candidate ? { opId: candidate.op_id, status: candidate.status } : null;
    if (!settledHere) return undefined;
    trackedActiveOpIdRef.current = null;
    if (candidate?.action === "screenshot") {
      setScreenshotRefreshNonce((nonce) => nonce + 1);
    }
    let cancelled = false;
    const detailGeneration = detailRequestGenerationRef.current;
    void fetchNode(node)
      .then((refreshed) => {
        if (!cancelled && detailGeneration === detailRequestGenerationRef.current) {
          setNodeState(refreshed);
        }
      })
      .catch(() => {
        // Parent onOperationSettled refreshes the node list as well.
      });
    return () => {
      cancelled = true;
    };
  }, [activeOperation, latestOperation, node]);

  useEffect(() => {
    const handleVisibilityChange = () => setPageVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      runtimeMetricsControllerRef.current?.abort();
      runtimeMetricsControllerRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!pageVisible) return undefined;
    let cancelled = false;
    let detailRequestInFlight = false;
    let activeController: AbortController | null = null;

    async function loadNodeSilently() {
      if (detailRequestInFlight) return;
      detailRequestInFlight = true;
      const controller = new AbortController();
      activeController = controller;
      const detailGeneration = detailRequestGenerationRef.current;
      try {
        const [nodeResult, previewHealthResult] = await Promise.allSettled([
          fetchNode(node, controller.signal),
          fetchPreviewHealth(controller.signal),
        ]);
        if (cancelled || controller.signal.aborted) return;
        const nextNode = nodeResult.status === "fulfilled" ? nodeResult.value : null;
        if (nextNode && detailGeneration === detailRequestGenerationRef.current) setNodeState(nextNode);
        if (previewHealthResult.status === "fulfilled") {
          const targetNodeKey = nextNode?.node_key ?? node.node_key;
          setPreviewHealthState(previewHealthResult.value.nodes.find((item) => item.node_key === targetNodeKey) ?? null);
        }
      } finally {
        if (activeController === controller) activeController = null;
        detailRequestInFlight = false;
      }
    }

    void loadNodeSilently();
    const timer = window.setInterval(() => void loadNodeSilently(), DETAIL_NODE_REFRESH_MS);
    return () => {
      cancelled = true;
      activeController?.abort();
      window.clearInterval(timer);
    };
  }, [node, pageVisible]);

  useEffect(() => {
    if (activeTab !== "runtime" || !pageVisible) {
      runtimeMetricsControllerRef.current?.abort();
      runtimeMetricsControllerRef.current = null;
      return undefined;
    }
    let cancelled = false;

    async function loadRuntimeMetricsSilently() {
      runtimeMetricsControllerRef.current?.abort();
      const controller = new AbortController();
      runtimeMetricsControllerRef.current = controller;
      const range = nodeRuntimeMetricsRangeRef.current;
      const requestId = ++runtimeMetricsRequestIdRef.current;
      try {
        const metrics = await fetchRuntimeMetrics(runtimeMetricsRequestParams(range), controller.signal);
        if (!cancelled && !controller.signal.aborted && requestId === runtimeMetricsRequestIdRef.current) {
          setNodeRuntimeMetricsData(metrics);
          setNodeRuntimeMetricsError("");
        }
      } catch (err) {
        if (cancelled || controller.signal.aborted || isAbortError(err)) return;
        if (requestId === runtimeMetricsRequestIdRef.current) {
          setNodeRuntimeMetricsError("平均运行时长加载失败");
        }
      } finally {
        if (runtimeMetricsControllerRef.current === controller) {
          runtimeMetricsControllerRef.current = null;
        }
        if (!cancelled && requestId === runtimeMetricsRequestIdRef.current) {
          setNodeRuntimeMetricsLoading(false);
        }
      }
    }

    void loadRuntimeMetricsSilently();
    const timer = window.setInterval(() => void loadRuntimeMetricsSilently(), DETAIL_RUNTIME_METRICS_REFRESH_MS);
    return () => {
      cancelled = true;
      runtimeMetricsControllerRef.current?.abort();
      runtimeMetricsControllerRef.current = null;
      window.clearInterval(timer);
    };
  }, [activeTab, pageVisible]);

  const nodeCoreId = nodeState.core_id ?? "default";
  const targetNodeId = nodeState.node_id ?? nodeState.index;
  const hasMappedProxy = nodeState.proxy != null;

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;

    if (hasMappedProxy) {
      setCoreProxyEnabled(true);
      void fetchProxyCoreDetail(nodeCoreId, controller.signal)
        .then((detail) => {
          if (cancelled) return;
          const slots = detail.config_summary?.slots ?? [];
          setCoreAvailableSlots(filterSelectableSlotsForRoutes(slots, true));
        })
        .catch(() => {
          if (!cancelled) setCoreAvailableSlots([]);
        });
    } else {
      setCoreAvailableSlots([]);
      void fetchProxyOverview(controller.signal)
        .then((overview) => {
          if (cancelled) return;
          const core = overview.cores.find((item) => item.core_id === nodeCoreId);
          setCoreProxyEnabled(Boolean(core?.configured && core?.enabled));
        })
        .catch(() => {
          if (!cancelled) setCoreProxyEnabled(false);
        });
    }

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [hasMappedProxy, nodeCoreId]);

  async function changeNodeRuntimeMetricsRange(range: RuntimeMetricsRange) {
    runtimeMetricsControllerRef.current?.abort();
    const controller = new AbortController();
    runtimeMetricsControllerRef.current = controller;
    nodeRuntimeMetricsRangeRef.current = range;
    const requestId = ++runtimeMetricsRequestIdRef.current;
    setNodeRuntimeMetricsRange(range);
    setNodeRuntimeMetricsLoading(true);
    setNodeRuntimeMetricsError("");
    try {
      const nextRuntimeMetrics = await fetchRuntimeMetrics(runtimeMetricsRequestParams(range), controller.signal);
      if (!controller.signal.aborted && requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsData(nextRuntimeMetrics);
      }
    } catch (err) {
      if (controller.signal.aborted || isAbortError(err)) return;
      if (requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsError(err instanceof Error ? err.message : "平均运行时长加载失败");
      }
    } finally {
      if (runtimeMetricsControllerRef.current === controller) {
        runtimeMetricsControllerRef.current = null;
      }
      if (requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsLoading(false);
      }
    }
  }

  useEffect(() => {
    if (!pendingAction) {
      setActionImpact(null);
      setActionImpactError("");
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    setActionImpact(null);
    setActionImpactError("");
    fetchNodeActionImpact(nodeStateRef.current, pendingAction, controller.signal)
      .then((impact) => {
        if (!cancelled && !controller.signal.aborted) setActionImpact(impact);
      })
      .catch((err) => {
        if (!cancelled && !controller.signal.aborted && !isAbortError(err)) {
          setActionImpactError(err instanceof Error ? err.message : "影响预览加载失败");
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [nodeState.node_key, nodeState.state, pendingAction]);

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    setDetectionEvents([]);
    setDetectionEventsError("");
    setDetectionEventsHasMore(false);
    setDetectionEventsNextBefore(null);
    setDetectionEventsLoadingMore(false);
    fetchDetectionEvents(nodeStateRef.current, { limit: DETECTION_EVENTS_PAGE_SIZE }, controller.signal)
      .then((response) => {
        if (!cancelled && !controller.signal.aborted) {
          setDetectionEvents(response.events);
          setDetectionEventsHasMore(response.has_more);
          setDetectionEventsNextBefore(response.next_before);
        }
      })
      .catch((err) => {
        if (!cancelled && !controller.signal.aborted && !isAbortError(err)) {
          setDetectionEvents([]);
          setDetectionEventsHasMore(false);
          setDetectionEventsNextBefore(null);
          setDetectionEventsError(err instanceof Error ? err.message : "卡死检测日志加载失败");
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [nodeState.node_key]);

  useEffect(() => {
    const controller = new AbortController();
    nodeEventsLoadedAtRef.current = 0;
    nodeEventFeedRef.current = EMPTY_NODE_EVENT_FEED;
    setNodeEventFeed(EMPTY_NODE_EVENT_FEED);
    setNodeEventsLoadingMore(false);
    setNodeEventsError("");

    fetchNodeEvents(nodeStateRef.current, { limit: NODE_EVENTS_PAGE_SIZE }, controller.signal)
      .then((response) => {
        if (controller.signal.aborted) return;
        nodeEventsLoadedAtRef.current = Date.now();
        const { feed } = updateNodeEventFeed(nodeEventFeedRef.current, response, "poll");
        nodeEventFeedRef.current = feed;
        setNodeEventFeed(feed);
        setNodeEventsError("");
      })
      .catch((err) => {
        if (!controller.signal.aborted && !isAbortError(err)) {
          setNodeEventsError(err instanceof Error ? err.message : "最近事件加载失败");
        }
      });

    return () => {
      controller.abort();
      olderNodeEventsRequest.current?.abort();
      olderNodeEventsRequest.current = null;
    };
  }, [nodeState.node_key]);

  useEffect(() => {
    if (activeTab !== "logs" || !pageVisible) return undefined;
    const controller = new AbortController();
    let eventsRequestInFlight = false;
    async function loadEvents() {
      if (eventsRequestInFlight) return;
      eventsRequestInFlight = true;
      try {
        const response = await fetchNodeEvents(nodeStateRef.current, { limit: NODE_EVENTS_PAGE_SIZE }, controller.signal);
        if (controller.signal.aborted) return;
        nodeEventsLoadedAtRef.current = Date.now();
        const { feed, invalidateOlder } = updateNodeEventFeed(nodeEventFeedRef.current, response, "poll");
        if (invalidateOlder && olderNodeEventsRequest.current) {
          olderNodeEventsRequest.current.abort();
          olderNodeEventsRequest.current = null;
          setNodeEventsLoadingMore(false);
        }
        nodeEventFeedRef.current = feed;
        setNodeEventFeed(feed);
        setNodeEventsError("");
      } catch (err) {
        if (!controller.signal.aborted && !isAbortError(err) && nodeEventFeedRef.current.events.length === 0) {
          setNodeEventsError(err instanceof Error ? err.message : "最近事件加载失败");
        }
      } finally {
        eventsRequestInFlight = false;
      }
    }
    const elapsedSinceLoad = Date.now() - nodeEventsLoadedAtRef.current;
    if (elapsedSinceLoad > 2000) {
      void loadEvents();
    }
    const timer = window.setInterval(() => void loadEvents(), SCREENSHOT_HISTORY_REFRESH_MS);
    return () => {
      controller.abort();
      olderNodeEventsRequest.current?.abort();
      olderNodeEventsRequest.current = null;
      window.clearInterval(timer);
    };
  }, [activeTab, nodeState.node_key, pageVisible]);

  async function loadOlderNodeEvents() {
    const next = nodeEventFeedRef.current.next;
    if (!next || olderNodeEventsRequest.current) return;
    const controller = new AbortController();
    olderNodeEventsRequest.current = controller;
    setNodeEventsLoadingMore(true);
    setNodeEventsError("");
    try {
      const response = await fetchNodeEvents(nodeState, {
        limit: NODE_EVENTS_PAGE_SIZE,
        ...next,
      }, controller.signal);
      if (controller.signal.aborted) return;
      const { feed } = updateNodeEventFeed(nodeEventFeedRef.current, response, "older");
      nodeEventFeedRef.current = feed;
      setNodeEventFeed(feed);
    } catch (err) {
      if (!controller.signal.aborted) setNodeEventsError(err instanceof Error ? err.message : "更早事件加载失败");
    } finally {
      if (olderNodeEventsRequest.current === controller) {
        olderNodeEventsRequest.current = null;
        setNodeEventsLoadingMore(false);
      }
    }
  }

  async function loadOlderDetectionEvents() {
    if (!detectionEventsHasMore || !detectionEventsNextBefore || detectionEventsLoadingMore) return;
    setDetectionEventsLoadingMore(true);
    setDetectionEventsError("");
    try {
      const response = await fetchDetectionEvents(nodeState, {
        limit: DETECTION_EVENTS_PAGE_SIZE,
        before: detectionEventsNextBefore,
      });
      setDetectionEvents((current) => mergeDetectionEvents(current, response.events));
      setDetectionEventsHasMore(response.has_more);
      setDetectionEventsNextBefore(response.next_before);
    } catch (err) {
      setDetectionEventsError(err instanceof Error ? err.message : "更早卡死检测日志加载失败");
    } finally {
      setDetectionEventsLoadingMore(false);
    }
  }

  useEffect(() => {
    if (nodeRunning && recorderHint) {
      setRecorderHint("");
    }
  }, [nodeRunning, recorderHint]);

  function requestLeave(action: () => void) {
    if (windowsDirty) {
      setPendingLeaveAction({ run: action });
      return;
    }
    action();
  }

  function closeNodeModal() {
    if (livePreviewOpen) {
      setLivePreviewOpen(false);
      return;
    }
    if (recorderOpen) {
      return;
    }
    if (opsCreatorMode !== null) {
      setOpsCreatorMode(null);
      return;
    }
    if (routeSwitchOpen) {
      setRouteSwitchOpen(false);
      return;
    }
    if (pendingLeaveAction) {
      setPendingLeaveAction(null);
      return;
    }
    if (!pendingAction && !busyFlag) requestLeave(onClose);
  }

  async function runAction(label: string, action: () => Promise<unknown>) {
    try {
      setBusy(label);
      setError("");
      await action();
      onChanged();
    } catch (err) {
      setError(formatHttpErrorMessage(err, "操作失败"));
    } finally {
      setBusy("");
    }
  }

  async function executePendingAction() {
    if (!pendingAction || submittingAction) return;
    const action = pendingAction;
    setSubmittingAction(action);
    setError("");
    setConflictNotice("");
    try {
      const result = await onSubmitOperation(nodeState, { action });
      if (result.alreadyInProgress) {
        setConflictNotice("该节点已有操作正在执行，已接管显示");
      }
    } catch (err) {
      setError(
        isRequestTimeoutError(err)
          ? NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE
          : formatHttpErrorMessage(err, "操作提交失败"),
      );
    } finally {
      setSubmittingAction("");
      setPendingAction(null);
    }
  }

  async function triggerScreenshotOperation() {
    if (quitScreenshotDisabled) return;
    setSubmittingAction("screenshot");
    setError("");
    setConflictNotice("");
    try {
      const result = await onSubmitOperation(nodeState, { action: "screenshot" });
      if (result.alreadyInProgress) {
        setConflictNotice("该节点已有操作正在执行，已接管显示");
      }
    } catch (err) {
      setError(
        isRequestTimeoutError(err)
          ? NODE_OPERATION_SUBMIT_TIMEOUT_MESSAGE
          : formatHttpErrorMessage(err, "截图提交失败"),
      );
    } finally {
      setSubmittingAction("");
    }
  }

  async function handleClearHistoricalAnomaly() {
    if (busyFlag || !nodeState.has_clearable_anomaly) return;
    await runAction("清除历史异常", async () => {
      const result = await acknowledgeDashboardAlerts({
        scope: "node",
        core_id: nodeCoreId,
        node_id: targetNodeId,
      });
      detailRequestGenerationRef.current += 1;
      const refreshed = await fetchNode(nodeStateRef.current);
      setNodeState(refreshed);
      setConflictNotice(
        result.remaining_realtime_abnormal > 0
          ? "已清除历史异常，该节点仍有实时故障未恢复"
          : "已清除该节点历史异常",
      );
    });
  }

  async function saveRuntimeWindows() {
    const editVersion = windowsEditVersionRef.current;
    await runAction("windows", async () => {
      const savedNode = await setNodeWindows(nodeState, parseWindows(windows));
      // Invalidate reads started before the PUT completed, including reads started during the PUT.
      detailRequestGenerationRef.current += 1;
      const nextSynced = syncWindowsFromNode(savedNode);
      windowsBaseRef.current = nextSynced;
      setNodeState(savedNode);
      if (editVersion === windowsEditVersionRef.current) {
        setWindows(nextSynced);
      }
    });
  }

  return (
    <ModalShell className="node-detail-modal" backdropClassName="node-drawer-backdrop" onClose={closeNodeModal} onEscape={() => {
      if (!historyEscapeRef.current?.()) closeNodeModal();
    }}>
      <div className="node-modal-chrome">
        <div className="node-modal-header-top">
          <div className="node-modal-heading">
            <h2 className="node-modal-title" data-modal-focus tabIndex={-1}>
              <span className={`status-dot ${nodeState.health} ${isOpsRunning ? "is-ops-running" : ""}`.trim()} aria-hidden="true" />
              <span className="node-modal-id mono">ID {nodeState.index}</span>
              <span className={`node-modal-name ${privacyMode ? "privacy-node-name" : ""}`}>{nodeState.name || `节点 ${nodeState.index}`}</span>
            </h2>
            <p className="node-modal-subtitle" title={subtitleText}>{subtitleText}</p>
          </div>
          <button
            className="icon-button node-modal-close"
            type="button"
            title="关闭"
            aria-label="关闭"
            disabled={busyFlag || Boolean(pendingAction)}
            onClick={closeNodeModal}
          >
            <X size={18} />
          </button>
        </div>

        <div className="node-action-bar" role="group" aria-label="节点操作">
          <button
            className="primary-button node-action-button node-live-preview-button"
            type="button"
            disabled={busyFlag || livePreviewOpen}
            title={isOpsLivePreviewAvailable ? "打开实时直播围观自动登号" : canLivePreview ? "打开实时直播" : "打开实时直播预览"}
            onClick={() => setLivePreviewOpen(true)}
          >
            <Radio size={14} aria-hidden="true" /><span>直播</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={launchRebootDisabled} title={launchRebootDisabledTitle} onClick={() => setPendingAction("launch")}>
            <Play size={14} aria-hidden="true" /><span>启动</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={launchRebootDisabled} title={launchRebootDisabledTitle} onClick={() => setPendingAction("reboot")}>
            <RotateCw size={14} aria-hidden="true" /><span>重启</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={quitScreenshotDisabled} title={quitScreenshotDisabledTitle} onClick={() => void triggerScreenshotOperation()}>
            <Camera size={14} aria-hidden="true" /><span>截图</span>
          </button>
          <button className="danger-button node-action-button node-action-quit" type="button" disabled={quitScreenshotDisabled} title={quitScreenshotDisabledTitle} onClick={() => setPendingAction("quit")}>
            <Power size={14} aria-hidden="true" /><span>退出</span>
          </button>
        </div>

        {statusBarOp && (() => {
          const opActive = isNodeOperationActive(statusBarOp);
          const opTone = nodeOperationSquareTone(statusBarOp);
          const opActionText = nodeOperationActionLabel(statusBarOp.action);
          const opPhaseText = nodeOperationPhaseLabel(statusBarOp);
          const opElapsed = formatOperationElapsed(statusBarOp, operationNowMs);
          const rawOpError = formatNodeOperationError(statusBarOp);
          const opErrorText = rawOpError ? maskIpsInText(rawOpError, privacyMode) : "";
          return (
            <div
              className={`node-op-bar is-${statusBarOp.status}`.trim()}
              role={statusBarOp.status === "failed" ? "alert" : "status"}
              aria-live="polite"
            >
              <div className="node-op-bar-main">
                <span className={`sq ${opTone} ${opActive ? "is-pulsing" : ""}`.trim()} aria-hidden="true" />
                <span className="node-op-bar-text">
                  {opActive ? (
                    <>
                      <strong>{opPhaseText}</strong>
                      <span className="node-op-bar-sep" aria-hidden="true">·</span>
                      <span className="mono tabular-nums">已耗时 {opElapsed}</span>
                    </>
                  ) : (
                    <>
                      <strong>{opActionText} · {opPhaseText}</strong>
                      <span className="node-op-bar-sep" aria-hidden="true">·</span>
                      <span className="mono tabular-nums">{opElapsed}</span>
                    </>
                  )}
                </span>
                {!opActive && (
                  <button
                    className="node-op-bar-close"
                    type="button"
                    title="关闭状态提示"
                    aria-label="关闭状态提示"
                    onClick={() => onDismissOperation(statusBarOp.op_id)}
                  >
                    <X size={13} aria-hidden="true" />
                  </button>
                )}
              </div>
              {statusBarOp.status === "failed" && opErrorText && (
                <div className="node-op-bar-error">{opErrorText}</div>
              )}
            </div>
          );
        })()}

        <div className="node-kpi-strip tabular-nums">
          <div className="node-kpi-cell">
            <span>当前运行</span>
            <strong className="mono">{formatDuration(nodeState.current_run_seconds)}</strong>
          </div>
          <div className="node-kpi-cell">
            <span>今日成功</span>
            <strong className="mono">{nodeState.daily_metrics.success_count} 次</strong>
          </div>
          <div className="node-kpi-cell">
            <span>今日超时</span>
            <strong className="mono">{nodeState.daily_metrics.timeout_count} 次</strong>
          </div>
          <div className={`node-kpi-cell ${attentionToneClass}`.trim()}>
            <span>关注级别</span>
            <strong>{attentionText(nodeState.attention_level)}</strong>
          </div>
        </div>

        <div className="node-modal-tabs" role="tablist" aria-label="节点详情分页">
          <button
            className={activeTab === "overview" ? "active" : ""}
            type="button"
            role="tab"
            aria-selected={activeTab === "overview"}
            onClick={() => setActiveTab("overview")}
          >
            概览与时间线
          </button>
          <button
            className={activeTab === "runtime" ? "active" : ""}
            type="button"
            role="tab"
            aria-selected={activeTab === "runtime"}
            onClick={() => setActiveTab("runtime")}
          >
            运行时长
          </button>
          <button
            className={activeTab === "logs" ? "active" : ""}
            type="button"
            role="tab"
            aria-selected={activeTab === "logs"}
            onClick={() => setActiveTab("logs")}
          >
            <span>事件与日志</span>
            <em className="node-tab-badge tabular-nums">{totalLogCount}</em>
          </button>
        </div>

        {(busy || error || conflictNotice || launchRebootOpsReason || nodeState.has_clearable_anomaly) && (
          <div className="node-modal-feedback" aria-live="polite">
            {busy && <div className="node-modal-busy">正在执行：{busy}</div>}
            {nodeState.has_clearable_anomaly && (
              <div className="node-modal-info-notice" role="status">
                <span>存在历史异常告警（已处理可一键清除，不影响实时故障与日志）</span>
                <button
                  className="secondary-button"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => void handleClearHistoricalAnomaly()}
                >
                  清除历史异常
                </button>
              </div>
            )}
            {launchRebootOpsReason && (
              <div className="node-modal-info-notice" role="status">
                <span>{launchRebootOpsReason}</span>
                {onOpenOpsQueue && (
                  <button
                    className="secondary-button"
                    type="button"
                    onClick={onOpenOpsQueue}
                  >
                    查看运维队列
                  </button>
                )}
              </div>
            )}
            {conflictNotice && (
              <div className="node-modal-info-notice" role="status">
                <span>{conflictNotice}</span>
                <button
                  className="node-op-bar-close"
                  type="button"
                  title="关闭提示"
                  aria-label="关闭提示"
                  onClick={() => setConflictNotice("")}
                >
                  <X size={13} aria-hidden="true" />
                </button>
              </div>
            )}
            {error && <div className="form-error">{error}</div>}
          </div>
        )}
      </div>

      <div className={`node-modal-body ${activeTab === "logs" ? "is-logs-active" : ""}`.trim()}>
        <div className="node-modal-tab-panel" hidden={activeTab !== "overview"}>
            <div className="node-runtime-window-inline">
              <label>
                <span className="node-runtime-window-head">
                  <span>额外运行时间段限制</span>
                  {windowsDirty && <span className="node-runtime-dirty-tag">未保存</span>}
                </span>
                <input
                  value={windows}
                  placeholder="留空表示不额外限制，例如 14:03-18:03"
                  onChange={(event) => {
                    windowsEditVersionRef.current += 1;
                    setWindows(event.target.value);
                  }}
                />
              </label>
              <button className="dark-button" type="button" disabled={busyFlag || !windowsDirty} onClick={() => void saveRuntimeWindows()}>
                保存
              </button>
            </div>
            <ScreenshotHistoryPanel
              node={nodeState}
              escapeRef={historyEscapeRef}
              active={activeTab === "overview"}
              refreshNonce={screenshotRefreshNonce}
              privacyMode={privacyMode}
              onLocateScriptTrace={handleLocateScriptTrace}
            />
            <div className="detail-kv-groups tabular-nums">
              <section className="detail-kv-group">
                <h3>调度与计划</h3>
                <DetailKvRow label="当前计划" value={formatPlan(nodeState)} />
                <DetailKvRow label="计划结束" value={formatDateTime(nodeState.death_time)} />
                <DetailKvRow label="冷却结束" value={formatDateTime(nodeState.cooldown_until)} />
                <DetailKvRow label="本轮重启" value={`${nodeState.current_reboot_count} 次`} />
                {autoRebootBackoffText && (
                  <DetailKvRow label="熔断退避至" value={autoRebootBackoffText} isError />
                )}
              </section>
              <section className="detail-kv-group">
                <h3>今日统计</h3>
                <DetailKvRow label="今日运行" value={formatDuration(nodeState.daily_metrics.run_seconds)} />
                <DetailKvRow label="今日启动/退出" value={`${nodeState.daily_metrics.launch_count}/${nodeState.daily_metrics.quit_count}`} />
                <DetailKvRow label="今日截图" value={`${nodeState.daily_metrics.screenshot_count} 次`} />
                <DetailKvRow label="最近结果" value={`${outcomeText(nodeState.daily_metrics.last_outcome)} · ${formatDateTime(nodeState.daily_metrics.last_outcome_time)}`} />
              </section>
              <section className="detail-kv-group">
                <h3>预览与检测</h3>
                <DetailKvRow label="预览健康" value={previewHealthState ? `${previewHealthText(previewHealthState.state)} · ${previewHealthState.reason}` : "暂无预览健康数据"} />
                <DetailKvRow label="卡死警告分" value={String(nodeState.screenshot_warn ?? 0)} />
                <DetailKvRow label="最近巡检" value={formatDateTime(nodeState.last_inspection_attempt_at ?? null)} />
                <DetailKvRow label="最近有效画面" value={formatDateTime(nodeState.last_valid_inspection_at ?? null)} />
                <DetailKvRow label="连续采集失败" value={(nodeState.inspection_failures ?? 0) >= 3
                  ? "连续 3 次以上，卡死检测不可用" : String(nodeState.inspection_failures ?? 0)} />
                {nodeState.blind_recovery_attempted && <DetailKvRow label="空图自愈" value="本轮已尝试" />}
                <DetailKvRow label="最近截图" value={nodeState.screenshot_now ?? nodeState.daily_metrics.last_screenshot_name ?? "无"} />
                <DetailKvRow label="最后截图时间" value={formatDateTime(nodeState.last_screen_time)} />
                <DetailKvRow label="下次截图" value={nodeState.screenshot_detection_paused_reason ? "已暂停" : formatDateTime(nodeState.next_screenshot_at)} />
                {nodeState.screenshot_detection_paused_reason && (
                  <DetailKvRow label="卡死检测暂停" value={nodeState.screenshot_detection_paused_reason} />
                )}
              </section>
              <section className="detail-kv-group">
                <h3>结果与排障</h3>
                <DetailKvRow label="关注原因" value={nodeState.attention_reasons.length > 0 ? nodeState.attention_reasons.join("、") : "暂无异常"} />
                <DetailKvRow label="最近 Actor 事件" value={nodeState.last_actor_event ?? "无"} />
                <DetailKvRow label="最后错误" value={nodeState.last_error ?? "无"} isError={Boolean(nodeState.last_error)} />
              </section>
            </div>
            {nodeState.proxy ? (
              <NodeProxyDetailSection
                proxy={nodeState.proxy}
                coreId={nodeCoreId}
                privacyMode={privacyMode}
                canChangeRoute={coreAvailableSlots.length > 0}
                notice={proxyNotice}
                onOpenChangeRoute={() => {
                  setProxyNotice("");
                  setRouteSwitchOpen(true);
                }}
                onOpenProxyCore={onOpenProxyCore ? (coreId) => requestLeave(() => onOpenProxyCore(coreId)) : undefined}
              />
            ) : coreProxyEnabled ? (
              <section className="detail-kv-group detail-kv-group-full" aria-label="代理端口状态">
                <div className="node-proxy-unbound-row">
                  <span className="detail-kv-label">未绑定代理端口</span>
                  {onOpenProxyCore && (
                    <button
                      className="inline-link-button"
                      type="button"
                      onClick={() => requestLeave(() => onOpenProxyCore(nodeCoreId))}
                    >
                      前往代理页绑定 →
                    </button>
                  )}
                </div>
              </section>
            ) : null}

            <NodeConfigGuardSection
              coreId={nodeCoreId}
              nodeId={targetNodeId}
              nodeRunning={nodeRunning}
              busy={busyFlag}
              onChanged={onChanged}
            />

            <NodeLoginVaultSection
              coreId={nodeCoreId}
              nodeId={targetNodeId}
              busy={busyFlag}
              refreshNonce={loginVaultRefreshNonce}
              onChanged={onChanged}
              onOpenOpsLoginTemplates={onOpenOpsLoginTemplates ? () => requestLeave(onOpenOpsLoginTemplates) : undefined}
            />

            <section className="detail-kv-group detail-kv-group-full" aria-label="快捷维护">
              <div className="detail-kv-group-header">
                <h3>快捷维护</h3>
                <span className="node-quick-ops-target mono">{nodeCoreId}:{targetNodeId}</span>
              </div>
              <div className="node-quick-ops-grid">
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setScriptConfigOpen(true)}
                >
                  <SlidersHorizontal size={14} aria-hidden="true" />
                  <span>脚本配置</span>
                </button>
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setAccountLoginOpen(true)}
                >
                  <KeyRound size={14} aria-hidden="true" />
                  <span>自动登号</span>
                </button>
                <button
                  className={`secondary-button node-quick-ops-btn${!nodeRunning ? " is-muted-action" : ""}`}
                  type="button"
                  disabled={busyFlag}
                  aria-disabled={!nodeRunning}
                  title={nodeRunning ? "打开直播录制登号动作工作台" : "需先启动节点"}
                  onClick={() => {
                    if (!nodeRunning) {
                      setRecorderHint("需先启动节点后再录制登号动作");
                      return;
                    }
                    setRecorderHint("");
                    setRecorderOpen(true);
                  }}
                >
                  <Video size={14} aria-hidden="true" />
                  <span>录制登号</span>
                </button>
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setOpsCreatorMode("apk")}
                >
                  <PackagePlus size={14} aria-hidden="true" />
                  <span>装 APK</span>
                </button>
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setOpsCreatorMode("script")}
                >
                  <FileCode2 size={14} aria-hidden="true" />
                  <span>推脚本</span>
                </button>
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setOpsCreatorMode("guest_trim")}
                >
                  <Scissors size={14} aria-hidden="true" />
                  <span>客机裁剪 / 还原</span>
                </button>
                <button
                  className="secondary-button node-quick-ops-btn"
                  type="button"
                  disabled={busyFlag}
                  onClick={() => setOpsCreatorMode("disk_compact")}
                >
                  <HardDrive size={14} aria-hidden="true" />
                  <span>硬盘瘦身</span>
                </button>
              </div>
              {recorderHint && (
                <p className="node-quick-ops-hint" role="status">{recorderHint}</p>
              )}
            </section>
          </div>

        {activeTab === "runtime" && (
          <div className="node-modal-tab-panel">
            <NodeRuntimeMetricsSection
              key={`${nodeIdentity(node)}:${nodeRuntimeMetricsRange}`}
              groups={nodeRuntimeMetricGroups}
              range={nodeRuntimeMetricsRange}
              rangeLabel={matchedNodeRuntimeMetrics ? `${matchedNodeRuntimeMetrics.start_day ?? "开始"} / ${matchedNodeRuntimeMetrics.end_day ?? "当前"}` : "—"}
              loading={nodeRuntimeMetricsLoading}
              error={nodeRuntimeMetricsError}
              onRangeChange={(range) => void changeNodeRuntimeMetricsRange(range)}
            />
          </div>
        )}

        {activeTab === "logs" && (
          <div className="node-modal-tab-panel node-logs-tab-panel">
            <div className="node-log-subtabs" role="tablist" aria-label="日志分类">
              <button
                className={activeLogTab === "events" ? "active" : ""}
                type="button"
                role="tab"
                aria-selected={activeLogTab === "events"}
                onClick={() => handleSelectLogTab("events")}
              >
                <span>最近事件</span>
                <em className="node-tab-badge tabular-nums">{nodeEvents.length}</em>
              </button>
              <button
                className={activeLogTab === "detection" ? "active" : ""}
                type="button"
                role="tab"
                aria-selected={activeLogTab === "detection"}
                onClick={() => handleSelectLogTab("detection")}
              >
                <span>卡死检测日志</span>
                <em className="node-tab-badge tabular-nums">{detectionEvents.length}</em>
              </button>
              <button
                className={activeLogTab === "trace" ? "active" : ""}
                type="button"
                role="tab"
                aria-selected={activeLogTab === "trace"}
                onClick={() => handleSelectLogTab("trace")}
              >
                <span>脚本日志</span>
              </button>
            </div>
            {activeLogTab === "events" ? (
              <NodeEventsPanel
                events={nodeEvents}
                error={nodeEventsError}
                hasMore={nodeEventFeed.next !== null}
                loadingMore={nodeEventsLoadingMore}
                liveUpdates
                privacyMode={privacyMode}
                onLoadMore={() => void loadOlderNodeEvents()}
                onLocateScriptTrace={handleLocateScriptTrace}
              />
            ) : activeLogTab === "detection" ? (
              <DetectionLogPanel
                events={detectionEvents}
                error={detectionEventsError}
                hasMore={detectionEventsHasMore}
                loadingMore={detectionEventsLoadingMore}
                onLoadMore={() => void loadOlderDetectionEvents()}
                onLocateScriptTrace={handleLocateScriptTrace}
              />
            ) : (
              <ScriptTracePanel
                key={`${nodeCoreId}:${targetNodeId}`}
                coreId={nodeCoreId}
                nodeId={targetNodeId}
                variant="drawer"
                anchorRequest={traceAnchorRequest}
                onClearAnchor={handleClearTraceAnchor}
              />
            )}
          </div>
        )}
      </div>

      {livePreviewOpen && (
        <LivePreviewLightbox
          node={nodeState}
          onClose={() => setLivePreviewOpen(false)}
          onActiveChange={onLivePreviewActiveChange}
        />
      )}
      {routeSwitchOpen && nodeState.proxy && createPortal(
        <NodeRouteSwitchModal
          node={nodeState}
          coreId={nodeCoreId}
          currentProxy={nodeState.proxy}
          privacyMode={privacyMode}
          onApplied={async (noticeText) => {
            setRouteSwitchOpen(false);
            setProxyNotice(noticeText);
            try {
              const refreshed = await fetchNode(nodeState);
              detailRequestGenerationRef.current += 1;
              setNodeState(refreshed);
            } catch {
              // Refresh callback below still updates list state.
            }
            onChanged();
          }}
          onOpenProxyCore={onOpenProxyCore ? (coreId) => requestLeave(() => onOpenProxyCore(coreId)) : undefined}
          onClose={() => setRouteSwitchOpen(false)}
        />,
        document.body,
      )}
      {scriptConfigOpen && (
        <NodeScriptConfigModal
          node={nodeState}
          onClose={() => setScriptConfigOpen(false)}
          onOpsSubmitted={() => onChanged()}
        />
      )}
      {accountLoginOpen && (
        <AccountLoginModal
          target={{ core_id: nodeCoreId, node_id: targetNodeId, name: nodeState.name }}
          onClose={() => setAccountLoginOpen(false)}
          onSubmitted={() => {
            onChanged();
            if (onOpenOpsQueue) requestLeave(onOpenOpsQueue);
          }}
        />
      )}
      {recorderOpen && (
        <LoginActionRecorderModal
          initialNode={{
            core_id: nodeCoreId,
            node_id: targetNodeId,
            name: nodeState.name,
            status: nodeRunning,
          }}
          onLivePreviewActiveChange={onLivePreviewActiveChange}
          onSaved={() => {
            setLoginVaultRefreshNonce((nonce) => nonce + 1);
            onChanged();
          }}
          onClose={() => setRecorderOpen(false)}
        />
      )}
      {opsCreatorMode !== null && createPortal(
        <OpsJobCreatorModal
          initialMode={opsCreatorMode}
          lockedTarget={{ core_id: nodeCoreId, node_id: targetNodeId }}
          nodeName={nodeState.name || `节点 ${targetNodeId}`}
          onClose={() => setOpsCreatorMode(null)}
          onSubmitted={() => onChanged()}
          onOpenQueue={onOpenOpsQueue ? () => {
            setOpsCreatorMode(null);
            requestLeave(onOpenOpsQueue);
          } : undefined}
        />,
        document.body,
      )}
      {pendingActionCopy && createPortal(
        <ConfirmModal
          title={pendingActionCopy.title}
          description={`节点 ${nodeLabel}`}
          body={<NodeActionImpactBody body={pendingActionCopy.body} impact={actionImpact} error={actionImpactError} />}
          confirmText={pendingActionCopy.confirmText}
          tone={pendingAction === "quit" ? "danger" : pendingAction === "reboot" ? "warning" : "default"}
          busy={Boolean(submittingAction)}
          onCancel={() => {
            if (!submittingAction) setPendingAction(null);
          }}
          onConfirm={() => void executePendingAction()}
        />,
        document.body,
      )}
      {pendingLeaveAction && createPortal(
        <ConfirmModal
          title="放弃未保存的运行时间段修改？"
          description={`节点 ${nodeLabel}`}
          body={<p className="ops-modal-copy">当前额外运行时间段限制尚未保存，继续将丢弃修改。</p>}
          confirmText="放弃修改"
          tone="warning"
          onCancel={() => setPendingLeaveAction(null)}
          onConfirm={() => {
            const action = pendingLeaveAction;
            setPendingLeaveAction(null);
            action.run();
          }}
        />,
        document.body,
      )}
    </ModalShell>
  );
}

function NodeConfigGuardSection({
  coreId,
  nodeId,
  nodeRunning,
  busy,
  onChanged,
}: {
  coreId: string;
  nodeId: number;
  nodeRunning: boolean;
  busy: boolean;
  onChanged: () => void;
}) {
  const [inspect, setInspect] = useState<VmConfigGuardInspectResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [mutating, setMutating] = useState(false);
  const [actionNotice, setActionNotice] = useState<{ tone: "success" | "warning" | "error"; text: string } | null>(null);
  const [diffExpanded, setDiffExpanded] = useState(false);
  const [confirmState, setConfirmState] = useState<ConfigGuardConfirmState | null>(null);
  const [editOpen, setEditOpen] = useState(false);
  const mountedRef = useRef(true);
  const requestRef = useRef<AbortController | null>(null);
  const prevNodeRunningRef = useRef<{ key: string; running: boolean }>({ key: `${coreId}:${nodeId}`, running: nodeRunning });

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      requestRef.current?.abort();
    };
  }, []);

  async function loadSingle() {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setLoading(true);
    setError("");
    try {
      const response = await fetchConfigGuard(coreId, nodeId, controller.signal);
      if (!mountedRef.current || controller.signal.aborted) return;
      setInspect(response);
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted) return;
      setError(formatConfigGuardError(err, "inspect"));
    } finally {
      if (mountedRef.current && requestRef.current === controller) {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    prevNodeRunningRef.current = { key: `${coreId}:${nodeId}`, running: nodeRunning };
    setInspect(null);
    setError("");
    setDiffExpanded(false);
    setActionNotice(null);
    setConfirmState(null);
    setEditOpen(false);
    void loadSingle();
  }, [coreId, nodeId]);

  useEffect(() => {
    const key = `${coreId}:${nodeId}`;
    const prev = prevNodeRunningRef.current;
    if (prev.key !== key) {
      prevNodeRunningRef.current = { key, running: nodeRunning };
      return;
    }
    if (prev.running !== nodeRunning) {
      prevNodeRunningRef.current = { key, running: nodeRunning };
      void loadSingle();
    }
  }, [coreId, nodeId, nodeRunning]);

  async function runGuardAction(action: VmConfigGuardAction, configPatch?: VmConfigGuardPatch) {
    if (mutating) return;
    setMutating(true);
    setActionNotice(null);
    try {
      const result = await mutateConfigGuard(coreId, {
        action,
        node_ids: [nodeId],
        ...(configPatch ? { config_patch: configPatch } : {}),
      });
      if (!mountedRef.current) return;
      const summary = summarizeConfigGuardActionResult(result);
      setActionNotice({
        tone: summary.tone,
        text: summary.failures.length > 0
          ? `${summary.text} ${summary.failures[0].reason}`
          : summary.text,
      });
      setConfirmState(null);
      setEditOpen(false);
      setDiffExpanded(false);
      await loadSingle();
      onChanged();
    } catch (err) {
      if (!mountedRef.current) return;
      setConfirmState(null);
      setEditOpen(false);
      setActionNotice({ tone: "error", text: formatConfigGuardError(err, "action") });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  const item = inspect?.items.find((entry) => entry.node_id === nodeId) ?? null;
  const bannerMeta = inspect ? resolveConfigGuardBannerMeta(inspect) : null;
  const summary = item?.current_summary ?? item?.summary ?? null;
  const specFlags = formatConfigGuardFlags(summary);
  const canOperate = Boolean(inspect?.online && inspect?.supported && !busy && !mutating);
  const editSupported = Boolean(inspect?.online && inspect?.supported && inspect?.edit_supported === true);
  const showEnroll = item ? canEnrollConfigGuardItem(item) : false;
  const showAdopt = item ? canAdoptConfigGuardItem(item) : false;
  const showEdit = item ? canEditConfigGuardItem(item) : false;
  const editBlockedByRunning = item ? isConfigGuardEditBlockedByRunning(item) : false;
  const showRestore = item ? canRestoreConfigGuardItem(item) : false;
  const restoreBlockedByRunning = item ? isConfigGuardRestoreBlockedByRunning(item) : false;
  const showReset = item ? canResetCircuitConfigGuardItem(item) : false;
  const showUnenroll = item ? canUnenrollConfigGuardItem(item) : false;
  const hasDiff = Boolean(item && item.diff && item.diff.length > 0);
  const restoreCount = item?.restore_count ?? 0;

  return (
    <section className="detail-kv-group detail-kv-group-full tabular-nums" aria-label="配置守护">
      <div className="detail-kv-group-header">
        <h3>配置守护</h3>
        <div className="node-cg-header-right">
          {bannerMeta && (
            <span className="node-cg-banner-label">
              <span className={`sq ${bannerMeta.squareTone}`} aria-hidden="true" />
              <span>{bannerMeta.label}</span>
            </span>
          )}
          <button
            className="inline-link-button"
            type="button"
            disabled={loading || mutating}
            onClick={() => void loadSingle()}
          >
            {loading ? "扫描中…" : "刷新"}
          </button>
        </div>
      </div>

      {actionNotice && (
        <div className={`node-cg-notice is-${actionNotice.tone}`} role={actionNotice.tone === "error" ? "alert" : "status"}>
          {actionNotice.text}
        </div>
      )}

      {error ? (
        <div className="node-cg-inline-note is-error" role="alert">{error}</div>
      ) : loading && !inspect ? (
        <div className="node-cg-inline-note">正在检查实例配置基线…</div>
      ) : inspect && !inspect.online ? (
        <div className="node-cg-inline-note">Core 当前离线，暂无法校验配置基线。</div>
      ) : inspect && !inspect.supported ? (
        <div className="node-cg-inline-note">当前 Core 版本不支持实例配置守护。</div>
      ) : !item ? (
        <div className="node-cg-inline-note">未读取到该实例的配置守护状态。</div>
      ) : (
        <div className="node-cg-body">
          <div className="node-cg-summary-row">
            <ConfigGuardStatusChip status={item.status} />
            <span className="mono node-cg-spec">
              {formatConfigGuardSpec(summary)}
              {specFlags.length > 0 ? ` · ${specFlags.join(" / ")}` : ""}
            </span>
            {restoreCount > 0 && (
              <span className="node-cg-meta">
                已恢复 {restoreCount} 次
                {item.last_restore_reason ? ` · ${resolveConfigGuardReasonLabel(item.last_restore_reason)}` : ""}
              </span>
            )}
            {item.status === "drifted" && typeof item.diff_count === "number" && (
              <span className="node-cg-meta is-warn">{item.diff_count} 项语义差异</span>
            )}
          </div>

          {item.error && (
            <div className="node-cg-inline-note is-error">{item.error}</div>
          )}
          {item.warnings.length > 0 && (
            <div className="node-cg-inline-note">{item.warnings.join("；")}</div>
          )}

          {(hasDiff || showEnroll || showAdopt || (editSupported && (showEdit || editBlockedByRunning)) || showRestore || restoreBlockedByRunning || showReset || showUnenroll) && (
            <div className="node-cg-actions">
              {editSupported && (showEdit || editBlockedByRunning) && (
                <button
                  className="secondary-button ops-row-btn"
                  type="button"
                  disabled={!canOperate || editBlockedByRunning}
                  title={editBlockedByRunning ? "需先停机后再修改配置" : "修改该实例的运行配置"}
                  aria-label={editBlockedByRunning ? "修改配置（需先停机后再修改）" : "修改运行配置"}
                  onClick={() => {
                    if (!editBlockedByRunning) setEditOpen(true);
                  }}
                >
                  修改配置
                </button>
              )}
              {hasDiff && (
                <button
                  className="ghost-button ops-row-btn"
                  type="button"
                  aria-expanded={diffExpanded}
                  onClick={() => setDiffExpanded((open) => !open)}
                >
                  {diffExpanded ? "收起差异" : "查看差异"}
                </button>
              )}
              {showEnroll && (
                <button
                  className="primary-button ops-row-btn"
                  type="button"
                  disabled={!canOperate}
                  onClick={() => void runGuardAction("enroll")}
                >
                  {item.status === "vm_uuid_mismatch" ? "重新纳管" : "纳入监管"}
                </button>
              )}
              {showAdopt && (
                <button
                  className="dark-button ops-row-btn"
                  type="button"
                  disabled={!canOperate}
                  onClick={() => void runGuardAction("adopt")}
                >
                  接纳为新基线
                </button>
              )}
              {(showRestore || restoreBlockedByRunning) && (
                <button
                  className="secondary-button ops-row-btn"
                  type="button"
                  disabled={!canOperate || restoreBlockedByRunning}
                  title={restoreBlockedByRunning ? "需先停机后再恢复" : undefined}
                  aria-label={restoreBlockedByRunning ? "恢复基线（需先停机后再恢复）" : undefined}
                  onClick={() => {
                    if (!restoreBlockedByRunning) {
                      setConfirmState({ action: "restore", items: [item] });
                    }
                  }}
                >
                  恢复基线
                </button>
              )}
              {restoreBlockedByRunning && (
                <span className="node-cg-meta">需先停机后再恢复</span>
              )}
              {showReset && (
                <button
                  className="secondary-button ops-row-btn"
                  type="button"
                  disabled={!canOperate}
                  onClick={() => void runGuardAction("reset_circuit")}
                >
                  解除熔断
                </button>
              )}
              {showUnenroll && (
                <button
                  className="ghost-button ops-row-btn"
                  type="button"
                  disabled={!canOperate}
                  onClick={() => setConfirmState({ action: "unenroll", items: [item] })}
                >
                  移出监管
                </button>
              )}
            </div>
          )}

          {diffExpanded && (
            <div className="node-cg-diff-wrap">
              <ConfigGuardDiffTable
                diff={item.diff}
                diffCount={item.diff_count}
                compact
              />
            </div>
          )}
        </div>
      )}

      {confirmState && createPortal(
        <ConfigGuardConfirmModal
          state={confirmState}
          coreId={coreId}
          busy={mutating}
          onCancel={() => {
            if (!mutating) setConfirmState(null);
          }}
          onConfirm={() => void runGuardAction(confirmState.action)}
        />,
        document.body,
      )}

      {editOpen && item && createPortal(
        <ConfigGuardEditModal
          coreId={coreId}
          items={[item]}
          busy={mutating}
          renameSupported={Boolean(inspect?.rename_supported)}
          onCancel={() => {
            if (!mutating) setEditOpen(false);
          }}
          onSubmit={(_ids, patch) => void runGuardAction("update_config", patch)}
        />,
        document.body,
      )}
    </section>
  );
}

function DetailKvRow({
  label,
  value,
  isError = false,
}: {
  label: string;
  value: string;
  isError?: boolean;
}) {
  return (
    <div className="detail-kv-row">
      <span className="detail-kv-label">{label}</span>
      <span className={`detail-kv-value ${isError ? "is-error" : ""}`.trim()}>{value}</span>
    </div>
  );
}

function NodeProxyDetailSection({
  proxy,
  coreId,
  privacyMode,
  canChangeRoute = false,
  notice = "",
  onOpenChangeRoute,
  onOpenProxyCore,
}: {
  proxy: NonNullable<NodeInfo["proxy"]>;
  coreId: string;
  privacyMode: boolean;
  canChangeRoute?: boolean;
  notice?: string;
  onOpenChangeRoute?: () => void;
  onOpenProxyCore?: (coreId: string) => void;
}) {
  const primaryName = maskIpsInText(proxy.primary_egress_name || proxy.primary_egress_id || "未分配", privacyMode);
  const primaryValue = proxy.primary_slot_id ? `${primaryName} (${proxy.primary_slot_id})` : primaryName;
  const activeName = maskIpsInText(proxy.active_egress_name || proxy.active_egress_id || "", privacyMode);
  const activeTypeLabel = proxy.active_egress_type === "direct"
    ? "直连"
    : proxy.active_egress_type === "socks5"
      ? "SOCKS5"
      : "";
  const activeValue = proxy.unavailable_reason === "no_available_egress"
    ? "无可用出口"
    : proxy.active_egress_id
      ? [
          activeName || proxy.active_egress_id,
          activeTypeLabel,
          proxy.is_fallback ? "已回退" : "",
        ].filter(Boolean).join(" · ")
      : !proxy.gateway_enabled
        ? "网关已停用"
        : proxy.gateway_state !== "running"
          ? "未运行"
          : "未分配";
  const detailHealth = formatNodeProxyDetailHealth(proxy, privacyMode);

  const syncMeta = nodeSyncStateMeta(proxy.sync_state);
  const syncValue = proxy.verified_at
    ? `${syncMeta.label} · ${formatDateTime(proxy.verified_at)}`
    : syncMeta.label;
  const pinnedName = maskIpsInText(
    proxy.pinned_egress_name || proxy.pinned_egress_id || "",
    privacyMode,
  );
  const pinnedValue = proxy.pinned_slot_id
    ? `${pinnedName || proxy.pinned_slot_id} (${proxy.pinned_slot_id})`
    : "未固定";
  const strategyValue = proxyAllocationStrategyLabel(proxy.allocation_strategy);
  const appliedValue = proxy.gateway_applied === undefined
    ? "—"
    : proxy.gateway_applied
      ? "已下发生效"
      : proxy.gateway_enabled
        ? "待生效 / 陈旧"
        : "网关已停用";

  return (
    <section className="detail-kv-group detail-kv-group-full tabular-nums" aria-label="代理路由">
      <div className="detail-kv-group-header">
        <h3>代理路由</h3>
        <div className="node-proxy-header-actions">
          {canChangeRoute && onOpenChangeRoute && (
            <button
              className="secondary-button node-proxy-switch-btn"
              type="button"
              onClick={onOpenChangeRoute}
            >
              <GitBranch size={13} aria-hidden="true" /> 修改线路
            </button>
          )}
          {onOpenProxyCore && (
            <button
              className="inline-link-button"
              type="button"
              onClick={() => onOpenProxyCore(coreId)}
            >
              查看代理 →
            </button>
          )}
        </div>
      </div>
      {notice && <div className="form-success node-proxy-notice">{maskIpsInText(notice, privacyMode)}</div>}
      <div className="detail-kv-subgrid">
        <DetailKvRow label="监听端口" value={`:${proxy.port}`} />
        <DetailKvRow label="主槽位出口" value={primaryValue} />
        <DetailKvRow
          label="当前实际出口"
          value={activeValue}
          isError={proxy.is_fallback || proxy.health_state === "unavailable"}
        />
        <DetailKvRow
          label="健康与延迟"
          value={detailHealth.text}
          isError={detailHealth.isIssue}
        />
        <DetailKvRow
          label="客户端同步"
          value={syncValue}
          isError={proxy.sync_state === "needs_sync"}
        />
        <DetailKvRow label="固定线路" value={pinnedValue} />
        <DetailKvRow label="策略模式" value={strategyValue} />
        <DetailKvRow
          label="网关配置"
          value={appliedValue}
          isError={proxy.gateway_enabled && proxy.gateway_applied === false}
        />
      </div>
    </section>
  );
}

function NodeRouteSwitchModal({
  node,
  coreId,
  currentProxy,
  privacyMode,
  onApplied,
  onOpenProxyCore,
  onClose,
}: {
  node: NodeInfo;
  coreId: string;
  currentProxy: NonNullable<NodeInfo["proxy"]>;
  privacyMode: boolean;
  onApplied: (notice: string) => Promise<void> | void;
  onOpenProxyCore?: (coreId: string) => void;
  onClose: () => void;
}) {
  const targetNodeId = node.node_id ?? node.index;
  const [slots, setSlots] = useState<ProxySlotBindingConfig[]>([]);
  const [detailStrategy, setDetailStrategy] = useState<ProxyAllocationStrategy>(currentProxy.allocation_strategy ?? "");
  const [detailLoaded, setDetailLoaded] = useState(false);
  const [selectedSlotId, setSelectedSlotId] = useState(currentProxy.pinned_slot_id ?? "");
  const [switchToExplicitOnly, setSwitchToExplicitOnly] = useState(false);
  const [previewState, setPreviewState] = useState<{
    preview: ProxyBindingPreviewResponse;
    slotId: string;
    switchToExplicitOnly: boolean;
  } | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(true);
  const [previewing, setPreviewing] = useState(false);
  const [previewRefreshNonce, setPreviewRefreshNonce] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const previewRequestIdRef = useRef(0);
  const privacyModeRef = useRef(privacyMode);
  privacyModeRef.current = privacyMode;
  const initialPolicyRef = useRef<{ strategy: ProxyAllocationStrategy; pinnedSlotId: string }>({
    strategy: currentProxy.allocation_strategy ?? "",
    pinnedSlotId: currentProxy.pinned_slot_id ?? "",
  });
  const loadedPolicyRef = useRef<{ strategy: ProxyAllocationStrategy; pinnedSlotId: string } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    const initialStrategy = initialPolicyRef.current.strategy;
    const initialPinned = initialPolicyRef.current.pinnedSlotId;
    setLoadingDetail(true);
    setDetailLoaded(false);
    setPreviewState(null);
    setError("");
    loadedPolicyRef.current = null;
    void fetchProxyCoreDetail(coreId, controller.signal)
      .then((detail) => {
        if (cancelled) return;
        const enabledSlots = filterSelectableSlotsForRoutes(detail.config_summary?.slots ?? [], true);
        const resolvedStrategy = detail.config_summary?.allocation_strategy ?? initialStrategy;
        setSlots(enabledSlots);
        setDetailStrategy(resolvedStrategy);
        if (initialPinned && enabledSlots.some((slot) => slot.slot_id === initialPinned)) {
          setSelectedSlotId(initialPinned);
        } else {
          setSelectedSlotId(enabledSlots[0]?.slot_id ?? "");
        }
        loadedPolicyRef.current = { strategy: resolvedStrategy, pinnedSlotId: initialPinned };
        setDetailLoaded(true);
      })
      .catch((err) => {
        if (!cancelled) setError(formatBindingErrorMessage(err, privacyModeRef.current));
      })
      .finally(() => {
        if (!cancelled) setLoadingDetail(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [coreId]);

  const remotePolicyChanged = Boolean(
    detailLoaded
    && loadedPolicyRef.current
    && (
      (currentProxy.allocation_strategy ?? "") !== loadedPolicyRef.current.strategy
      || (currentProxy.pinned_slot_id ?? "") !== loadedPolicyRef.current.pinnedSlotId
    ),
  );

  useEffect(() => {
    if (!detailLoaded || !selectedSlotId) {
      setPreviewing(false);
      return undefined;
    }
    const controller = new AbortController();
    const requestId = ++previewRequestIdRef.current;
    setPreviewing(true);
    setError("");
    void previewProxyBindings(
      coreId,
      {
        mode: "routes_only",
        node_ids: [targetNodeId],
        switch_to_explicit_only: switchToExplicitOnly,
        route_overrides: { [String(targetNodeId)]: selectedSlotId },
      },
      controller.signal,
    )
      .then((nextPreview) => {
        if (controller.signal.aborted || requestId !== previewRequestIdRef.current) return;
        setPreviewState({
          preview: nextPreview,
          slotId: selectedSlotId,
          switchToExplicitOnly,
        });
      })
      .catch((err) => {
        if (controller.signal.aborted || requestId !== previewRequestIdRef.current) return;
        setError(formatBindingErrorMessage(err, privacyModeRef.current));
      })
      .finally(() => {
        if (!controller.signal.aborted && requestId === previewRequestIdRef.current) {
          setPreviewing(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [coreId, detailLoaded, previewRefreshNonce, selectedSlotId, switchToExplicitOnly, targetNodeId]);

  const preview = previewState?.preview ?? null;
  const previewMatchesCurrent = Boolean(
    previewState
    && previewState.slotId === selectedSlotId
    && previewState.switchToExplicitOnly === switchToExplicitOnly,
  );
  const previewConflicts = previewMatchesCurrent ? (preview?.conflicts ?? []) : [];
  const currentStrategy: ProxyAllocationStrategy = detailStrategy || currentProxy.allocation_strategy || "";
  const selectedDist = preview?.slot_distribution.find((item) => item.slot_id === selectedSlotId);
  const selectedSlot = slots.find((slot) => slot.slot_id === selectedSlotId);
  const selectedSlotLabel = selectedDist
    ? maskIpsInText(selectedDist.egress_name || selectedDist.egress_id || selectedDist.slot_id, privacyMode)
    : selectedSlot
      ? maskIpsInText(selectedSlot.egress_id || selectedSlot.slot_id, privacyMode)
      : selectedSlotId;
  const currentPinnedLabel = currentProxy.pinned_slot_id
    ? `${maskIpsInText(currentProxy.pinned_egress_name || currentProxy.pinned_egress_id || currentProxy.pinned_slot_id, privacyMode)} (${currentProxy.pinned_slot_id})`
    : "未固定";

  const isSameAsCurrent = Boolean(
    selectedSlotId
    && selectedSlotId === currentProxy.pinned_slot_id
    && !(switchToExplicitOnly && currentStrategy !== "explicit_only"),
  );
  const isLegacyModuloWarning = currentStrategy === "legacy_modulo" && !switchToExplicitOnly;
  const canSubmit = Boolean(
    previewMatchesCurrent
    && selectedSlotId
    && slots.length > 0
    && !loadingDetail
    && !previewing
    && !busy
    && !error
    && previewConflicts.length === 0
    && !isSameAsCurrent,
  );

  async function confirmSwitch() {
    if (!previewState || !previewMatchesCurrent || !selectedSlotId || busy) return;
    try {
      setBusy(true);
      setError("");
      const res = await updateProxyBindingRoutes(coreId, {
        mode: "routes_only",
        node_ids: [targetNodeId],
        plan_revision: previewState.preview.plan_revision,
        switch_to_explicit_only: switchToExplicitOnly,
        route_overrides: { [String(targetNodeId)]: selectedSlotId },
      });
      setConfirmOpen(false);
      await onApplied(formatRouteUpdateNotice(res, `节点 #${targetNodeId}（${selectedSlotLabel}）`));
    } catch (err) {
      setConfirmOpen(false);
      setError(formatBindingErrorMessage(err, privacyModeRef.current));
      setPreviewRefreshNonce((n) => n + 1);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <ModalShell
        className="small"
        backdropClassName={`node-route-switch-backdrop ${privacyMode ? "privacy-mode" : ""}`.trim()}
        onClose={() => { if (!busy && !confirmOpen) onClose(); }}
      >
        <div className="modal-header">
          <div>
            <h2>修改节点线路</h2>
            <p className="mono">
              <span className="privacy-node-name">{node.name || `节点 ${targetNodeId}`}</span> · {nodeIdentity(node)} · 端口 :{currentProxy.port}
            </p>
          </div>
          <button
            className="icon-button"
            type="button"
            title="关闭"
            aria-label="关闭"
            disabled={busy}
            onClick={onClose}
          >
            <X size={18} />
          </button>
        </div>

        {loadingDetail ? (
          <div className="loading-state">正在读取可用线路...</div>
        ) : (
          <div className="proxy-modal-form">
            <div className="node-route-switch-current mono">
              <span>当前固定线路：{currentPinnedLabel}</span>
            </div>

            {remotePolicyChanged && (
              <div className="node-modal-info-notice" role="status">
                <span>远端配置已变化，请重新预检</span>
                <button
                  className="inline-link-button"
                  type="button"
                  disabled={busy || previewing}
                  onClick={() => {
                    const nextStrategy = currentProxy.allocation_strategy ?? detailStrategy;
                    loadedPolicyRef.current = {
                      strategy: currentProxy.allocation_strategy ?? "",
                      pinnedSlotId: currentProxy.pinned_slot_id ?? "",
                    };
                    setDetailStrategy(nextStrategy);
                    if (nextStrategy === "explicit_only") {
                      setSwitchToExplicitOnly(false);
                    }
                    setPreviewRefreshNonce((n) => n + 1);
                  }}
                >
                  重新预检
                </button>
              </div>
            )}

            {isLegacyModuloWarning && (
              <div className="proxy-modal-signal-alert" role="status">
                <AlertTriangle size={15} aria-hidden="true" />
                <div className="proxy-modal-signal-body">
                  <span>
                    当前为旧版取模策略，单独保存固定线路不会改变实际出口；建议前往代理页「线路均摊分配」批量切换为仅显式绑定
                  </span>
                  {onOpenProxyCore && (
                    <button
                      className="inline-link-button"
                      type="button"
                      disabled={busy}
                      onClick={() => {
                        onClose();
                        onOpenProxyCore(coreId);
                      }}
                    >
                      前往代理页「线路分配」→
                    </button>
                  )}
                </div>
              </div>
            )}

            {slots.length === 0 ? (
              <div className="form-error">该 Core 暂无可用的已启用线路槽位。</div>
            ) : (
              <label className="field-line compact-field">
                目标线路槽位
                <select
                  value={selectedSlotId}
                  disabled={busy}
                  onChange={(event) => setSelectedSlotId(event.target.value)}
                >
                  {slots.map((slot) => {
                    const dist = preview?.slot_distribution.find((item) => item.slot_id === slot.slot_id);
                    const name = maskIpsInText(dist?.egress_name || slot.egress_id || slot.slot_id, privacyMode);
                    const countText = dist ? ` · 当前 ${dist.before_count} 台` : "";
                    const typeTag = slot.egress_type === "direct" ? " [直连]" : "";
                    return (
                      <option key={slot.slot_id} value={slot.slot_id}>
                        {name} ({slot.slot_id}){typeTag}{countText}
                      </option>
                    );
                  })}
                </select>
              </label>
            )}

            {currentStrategy !== "explicit_only" && (
              <label className="inline-check">
                <input
                  type="checkbox"
                  checked={switchToExplicitOnly}
                  disabled={busy}
                  onChange={(event) => setSwitchToExplicitOnly(event.target.checked)}
                />
                同时将 Core 切换为仅显式绑定 (explicit_only)
              </label>
            )}

            {previewConflicts.length > 0 && (
              <div className="form-error" role="alert">
                <div className="proxy-route-conflict-list">
                  {previewConflicts.map((conflict, idx) => (
                    <div key={`${conflict.type}-${idx}`}>{formatBindingConflict(conflict)}</div>
                  ))}
                  <div>
                    请前往代理页「线路均摊分配」批量迁移全量固定线路，或取消勾选切换策略。
                    {onOpenProxyCore && (
                      <>
                        {" "}
                        <button
                          className="inline-link-button"
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            onClose();
                            onOpenProxyCore(coreId);
                          }}
                        >
                          前往代理页 →
                        </button>
                      </>
                    )}
                  </div>
                </div>
              </div>
            )}

            <div className="proxy-release-summary mono">
              {isLegacyModuloWarning
                ? "当前为旧版取模策略，保存后仅写入固定线路配置；需切换为仅显式绑定后生效。"
                : "已有 TCP 连接沿用原线路，新连接立即使用新线路；不启动模拟器、不走 ADB。"}
            </div>

            {error && <div className="form-error" role="alert">{error}</div>}

            <div className="button-row confirm-actions">
              <button className="secondary-button" type="button" data-modal-focus onClick={onClose} disabled={busy}>
                取消
              </button>
              <button
                className="primary-button"
                type="button"
                disabled={!canSubmit}
                onClick={() => setConfirmOpen(true)}
              >
                {previewing ? "校验方案中..." : "确认切换线路"}
              </button>
            </div>
          </div>
        )}
      </ModalShell>

      {confirmOpen && previewState && previewMatchesCurrent && createPortal(
        <ConfirmModal
          title={`确认切换节点 #${targetNodeId} 线路？`}
          description={<span className="privacy-node-name">{node.name || nodeIdentity(node)}</span>}
          privacyMode={privacyMode}
          body={(
            <div className="action-impact-body">
              <p>
                {isLegacyModuloWarning
                  ? "当前为旧版取模策略，本次仅保存固定线路配置，不会改变实际出口。"
                  : "已有 TCP 连接沿用原线路，新连接立即使用新线路（纯热更新，无需重启模拟器）。"}
              </p>
              <div className="action-impact-panel mono">
                <span>目标线路：{selectedSlotLabel} ({selectedSlotId})</span>
                <span>映射端口：:{currentProxy.port}</span>
              </div>
            </div>
          )}
          confirmText={isLegacyModuloWarning ? "保存线路配置" : "热切换生效"}
          tone={isLegacyModuloWarning ? "warning" : "default"}
          busy={busy}
          onCancel={() => { if (!busy) setConfirmOpen(false); }}
          onConfirm={() => void confirmSwitch()}
        />,
        document.body,
      )}
    </>
  );
}
