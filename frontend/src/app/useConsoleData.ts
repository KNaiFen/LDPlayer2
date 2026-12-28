import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchDashboard,
  fetchDashboardEvents,
  fetchNodes,
  fetchPreviewHealth,
  fetchRuntimeMetrics,
  fetchSchedulerPreview,
  fetchStuckPreviews,
  isAbortError,
  pingViewer,
} from "../api";
import type {
  DashboardStatus,
  NodeInfo,
  OperationalEvent,
  PreviewHealthResponse,
  RuntimeMetricsRange,
  RuntimeMetricsResponse,
  SchedulerPreview,
  StuckPreviewResponse,
} from "../types";
import type { Page, RefreshOptions, UseConsoleDataOptions } from "./types";
import { runtimeMetricsRequestParams } from "../runtimeMetrics";
import {
  consoleRefreshDelayMs,
  DEFAULT_CONSOLE_POLL_INTERVAL_SECONDS,
  normalizeConsolePollIntervalSeconds,
} from "./refreshTiming";

const VIEWER_PING_MS = 10000;

export function useConsoleData(page: Page, options: UseConsoleDataOptions = {}) {
  const { autoRefreshPaused = false, viewerPingPaused = false } = options;
  const [dashboard, setDashboard] = useState<DashboardStatus | null>(null);
  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [nodesLoaded, setNodesLoaded] = useState(false);
  const [dashboardError, setDashboardError] = useState("");
  const [nodesError, setNodesError] = useState("");
  const [schedulerPreview, setSchedulerPreview] = useState<SchedulerPreview | null>(null);
  const [previewHealth, setPreviewHealth] = useState<PreviewHealthResponse | null>(null);
  const [stuckPreviews, setStuckPreviews] = useState<StuckPreviewResponse | null>(null);
  const [stuckPreviewsLoading, setStuckPreviewsLoading] = useState(false);
  const [stuckPreviewsError, setStuckPreviewsError] = useState("");
  const [runtimeMetrics, setRuntimeMetrics] = useState<RuntimeMetricsResponse | null>(null);
  const [runtimeMetricsRange, setRuntimeMetricsRange] = useState<RuntimeMetricsRange>("day");
  const [operationalEvents, setOperationalEvents] = useState<OperationalEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [operationsError, setOperationsError] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null);
  const [consecutiveFailures, setConsecutiveFailures] = useState(0);
  const [pollIntervalSeconds, setPollIntervalSeconds] = useState(DEFAULT_CONSOLE_POLL_INTERVAL_SECONDS);

  const refreshInFlightRef = useRef(false);
  const refreshQueuedRef = useRef(false);
  const stuckPreviewSummaryInFlightRef = useRef(false);
  const pageRef = useRef<Page>(page);
  const runtimeMetricsRangeRef = useRef<RuntimeMetricsRange>(runtimeMetricsRange);
  const runtimeMetricsRequestIdRef = useRef(0);
  const runtimeMetricsControllerRef = useRef<AbortController | null>(null);
  const autoRefreshPausedRef = useRef(autoRefreshPaused);
  const viewerPingInFlightRef = useRef(false);
  const pollingControllerRef = useRef<AbortController | null>(null);
  const viewerControllerRef = useRef<AbortController | null>(null);
  const lastAutoRefreshAtRef = useRef(0);

  autoRefreshPausedRef.current = autoRefreshPaused;

  useEffect(() => {
    pageRef.current = page;
  }, [page]);

  useEffect(() => {
    runtimeMetricsRangeRef.current = runtimeMetricsRange;
  }, [runtimeMetricsRange]);

  useEffect(() => {
    const controller = new AbortController();
    pollingControllerRef.current = controller;
    return () => {
      pollingControllerRef.current = null;
      runtimeMetricsControllerRef.current?.abort();
      runtimeMetricsControllerRef.current = null;
      controller.abort();
      refreshInFlightRef.current = false;
      refreshQueuedRef.current = false;
      stuckPreviewSummaryInFlightRef.current = false;
    };
  }, []);

  const refreshDashboardAuxiliary = useCallback(async (signal: AbortSignal) => {
    const range = runtimeMetricsRangeRef.current;
    const requestId = ++runtimeMetricsRequestIdRef.current;
    runtimeMetricsControllerRef.current?.abort();
    const runtimeController = new AbortController();
    runtimeMetricsControllerRef.current = runtimeController;
    const onParentAbort = () => runtimeController.abort(signal.reason);
    if (signal.aborted) runtimeController.abort(signal.reason);
    else signal.addEventListener("abort", onParentAbort, { once: true });

    let results;
    try {
      results = await Promise.allSettled([
        fetchSchedulerPreview(signal),
        fetchPreviewHealth(signal),
        fetchDashboardEvents({ limit: 20, excludeRoutinePreview: true }, signal),
        fetchRuntimeMetrics(runtimeMetricsRequestParams(range), runtimeController.signal),
      ]);
    } finally {
      signal.removeEventListener("abort", onParentAbort);
      if (runtimeMetricsControllerRef.current === runtimeController) {
        runtimeMetricsControllerRef.current = null;
      }
    }
    if (signal.aborted) return;
    const [schedulerPreviewResult, previewHealthResult, eventsResult, runtimeMetricsResult] = results;
    const auxiliaryErrors: string[] = [];
    if (schedulerPreviewResult.status === "fulfilled") {
      setSchedulerPreview(schedulerPreviewResult.value);
    } else {
      auxiliaryErrors.push("调度预演加载失败");
    }
    if (previewHealthResult.status === "fulfilled") {
      setPreviewHealth(previewHealthResult.value);
    } else {
      auxiliaryErrors.push("预览健康加载失败");
    }
    if (eventsResult.status === "fulfilled") {
      setOperationalEvents(eventsResult.value.events);
    } else {
      auxiliaryErrors.push("最近事件加载失败");
    }
    if (requestId === runtimeMetricsRequestIdRef.current) {
      if (runtimeMetricsResult.status === "fulfilled") {
        setRuntimeMetrics(runtimeMetricsResult.value);
      } else if (!runtimeController.signal.aborted && !isAbortError(runtimeMetricsResult.reason)) {
        auxiliaryErrors.push("平均运行时长加载失败");
      }
    }
    if (requestId === runtimeMetricsRequestIdRef.current) {
      setOperationsError(auxiliaryErrors.join("；"));
    }
  }, []);

  const refreshStuckPreviewSummary = useCallback(async (signal: AbortSignal) => {
    if (stuckPreviewSummaryInFlightRef.current) return;
    stuckPreviewSummaryInFlightRef.current = true;
    setStuckPreviewsLoading(true);
    try {
      const response = await fetchStuckPreviews({ summary: true }, signal);
      if (signal.aborted) return;
      setStuckPreviews(response);
      setStuckPreviewsError("");
    } catch (err) {
      if (!signal.aborted) setStuckPreviewsError(err instanceof Error ? err.message : "卡死截图预览加载失败");
    } finally {
      if (!signal.aborted) {
        stuckPreviewSummaryInFlightRef.current = false;
        setStuckPreviewsLoading(false);
      }
    }
  }, []);

  const refreshAuxiliaryForPage = useCallback(async (currentPage: Page, signal: AbortSignal) => {
    if (currentPage === "dashboard") {
      void refreshStuckPreviewSummary(signal);
      await refreshDashboardAuxiliary(signal);
      return;
    }
    if (currentPage === "nodes") {
      try {
        const health = await fetchPreviewHealth(signal);
        if (signal.aborted) return;
        setPreviewHealth(health);
        setOperationsError("");
      } catch {
        if (!signal.aborted) setOperationsError("预览健康加载失败");
      }
      return;
    }
    setOperationsError("");
  }, [refreshDashboardAuxiliary, refreshStuckPreviewSummary]);

  const refresh = useCallback(async (options: RefreshOptions = {}, currentPage: Page = pageRef.current) => {
    const signal = pollingControllerRef.current?.signal;
    if (!signal) return;
    if (refreshInFlightRef.current) {
      if (options.force) {
        refreshQueuedRef.current = true;
      }
      return;
    }
    refreshInFlightRef.current = true;
    lastAutoRefreshAtRef.current = Date.now();
    setRefreshing(true);
    try {
      const includeNodes = currentPage === "dashboard";
      const loadCanonicalNodes = currentPage === "nodes" || currentPage === "proxy";
      const [dashboardResult, nodesResult] = await Promise.allSettled([
        fetchDashboard(signal, includeNodes),
        loadCanonicalNodes ? fetchNodes(signal) : Promise.resolve(null),
      ]);
      if (signal.aborted) return;

      const coreErrors: string[] = [];
      let dashboardSucceeded = false;
      let nodesSucceeded = !loadCanonicalNodes;

      if (dashboardResult.status === "fulfilled") {
        dashboardSucceeded = true;
        const dashboardData = dashboardResult.value;
        setDashboard(dashboardData);
        setPollIntervalSeconds(normalizeConsolePollIntervalSeconds(dashboardData.poll_interval_seconds));
        setDashboardError("");
      } else if (!isAbortError(dashboardResult.reason)) {
        const message = dashboardResult.reason instanceof Error ? dashboardResult.reason.message : "总览状态加载失败";
        setDashboardError(message);
        coreErrors.push(message);
      }

      if (nodesResult.status === "fulfilled" && nodesResult.value !== null) {
        nodesSucceeded = true;
        setNodes(nodesResult.value.nodes);
        setNodesLoaded(true);
        setNodesError("");
      } else if (nodesResult.status === "rejected" && !isAbortError(nodesResult.reason)) {
        const message = nodesResult.reason instanceof Error ? nodesResult.reason.message : "节点列表加载失败";
        setNodesError(message);
        coreErrors.push(message);
      }

      if (coreErrors.length > 0) {
        setConsecutiveFailures((count) => count + 1);
        setError(coreErrors.join("；"));
      } else if (dashboardSucceeded && nodesSucceeded) {
        setError("");
        setLastSyncedAt(new Date());
        setConsecutiveFailures(0);
      }

      if (dashboardSucceeded || nodesSucceeded) {
        await refreshAuxiliaryForPage(currentPage, signal);
      }
    } catch (err) {
      if (!signal.aborted) {
        setConsecutiveFailures((count) => count + 1);
        setError(err instanceof Error ? err.message : "接口请求失败");
      }
    } finally {
      if (!signal.aborted) {
        refreshInFlightRef.current = false;
        setRefreshing(false);
        setLoading(false);
        if (refreshQueuedRef.current) {
          refreshQueuedRef.current = false;
          if (!autoRefreshPausedRef.current) {
            void refresh({ force: true });
          }
        }
      }
    }
  }, [refreshAuxiliaryForPage]);

  const changeRuntimeMetricsRange = useCallback((range: RuntimeMetricsRange) => {
    const signal = pollingControllerRef.current?.signal;
    runtimeMetricsControllerRef.current?.abort();
    runtimeMetricsControllerRef.current = null;
    runtimeMetricsRangeRef.current = range;
    const requestId = ++runtimeMetricsRequestIdRef.current;
    setRuntimeMetricsRange(range);
    if (!signal || signal.aborted || pageRef.current !== "dashboard") return;
    const runtimeController = new AbortController();
    runtimeMetricsControllerRef.current = runtimeController;
    const onParentAbort = () => runtimeController.abort(signal.reason);
    signal.addEventListener("abort", onParentAbort, { once: true });
    void fetchRuntimeMetrics(runtimeMetricsRequestParams(range), runtimeController.signal)
      .then((metrics) => {
        if (!signal.aborted && !runtimeController.signal.aborted && requestId === runtimeMetricsRequestIdRef.current) {
          setRuntimeMetrics(metrics);
        }
      })
      .catch((err) => {
        if (signal.aborted || runtimeController.signal.aborted || isAbortError(err)) return;
        if (requestId === runtimeMetricsRequestIdRef.current) setOperationsError("平均运行时长加载失败");
      })
      .finally(() => {
        signal.removeEventListener("abort", onParentAbort);
        if (runtimeMetricsControllerRef.current === runtimeController) {
          runtimeMetricsControllerRef.current = null;
        }
      });
  }, []);

  const pingViewerIfVisible = useCallback(async () => {
    const signal = viewerControllerRef.current?.signal;
    if (!signal || document.visibilityState !== "visible" || viewerPingInFlightRef.current) return;
    viewerPingInFlightRef.current = true;
    try {
      await pingViewer(signal);
    } catch {
      // Viewer heartbeats are best effort and should not surface as console errors.
    } finally {
      if (!signal.aborted) viewerPingInFlightRef.current = false;
    }
  }, []);

  useEffect(() => {
    if (autoRefreshPaused) return;
    lastAutoRefreshAtRef.current = Date.now();
    void refresh({ force: true });
  }, [autoRefreshPaused, refresh]);

  useEffect(() => {
    if (autoRefreshPaused) return undefined;
    let timer: number | null = null;

    const scheduleNextRefresh = () => {
      const interval = consoleRefreshDelayMs(pollIntervalSeconds, document.visibilityState);
      const elapsed = Math.max(0, Date.now() - lastAutoRefreshAtRef.current);
      timer = window.setTimeout(() => {
        const now = Date.now();
        const currentInterval = consoleRefreshDelayMs(pollIntervalSeconds, document.visibilityState);
        if (now - lastAutoRefreshAtRef.current >= currentInterval) {
          lastAutoRefreshAtRef.current = now;
          void refresh();
        }
        scheduleNextRefresh();
      }, Math.max(1, interval - elapsed));
    };

    scheduleNextRefresh();
    const handleVisibilityChange = () => {
      if (document.visibilityState !== "visible") return;
      if (timer !== null) window.clearTimeout(timer);
      lastAutoRefreshAtRef.current = Date.now();
      void refresh({ force: true });
      scheduleNextRefresh();
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      if (timer !== null) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [autoRefreshPaused, pollIntervalSeconds, refresh]);

  useEffect(() => {
    if (page !== "nodes" || viewerPingPaused) return undefined;
    const controller = new AbortController();
    viewerControllerRef.current = controller;
    void pingViewerIfVisible();
    const viewerTimer = window.setInterval(() => void pingViewerIfVisible(), VIEWER_PING_MS);
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") void pingViewerIfVisible();
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      viewerControllerRef.current = null;
      controller.abort();
      viewerPingInFlightRef.current = false;
      window.clearInterval(viewerTimer);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [page, pingViewerIfVisible, viewerPingPaused]);

  return {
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
    setError,
    refresh,
    changeRuntimeMetricsRange,
  };
}
