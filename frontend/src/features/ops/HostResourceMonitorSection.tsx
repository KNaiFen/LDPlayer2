import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, RefreshCw, X } from "lucide-react";
import { isAbortError } from "../../api";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { fetchCoreResourceHistory } from "./api";
import {
  buildHostResourceSvgGeometry,
  buildMassDropDrilldownRange,
  computeHostResourceTooltipAlign,
  findMassDropBucketTelemetry,
  findMassDropMarkerClusterAtX,
  findNearestHostResourcePointIndex,
  formatHostResourceBucket,
  formatHostResourceError,
  formatHostResourceFullTime,
  formatHostResourcePercent,
  formatHostResourceRangeLabel,
  formatHostResourceTooltipVmText,
  formatHostResourceVmCount,
  formatHostResourceVmKpiSub,
  formatMassDropCrashTooltipParts,
  formatMibToGib,
  hasHostResourceMemDrop,
  hasHostResourceVmDrop,
  HOST_RESOURCE_DEFAULT_MAX_POINTS,
  HOST_RESOURCE_DEFAULT_PRESET,
  HOST_RESOURCE_MAIN_PRESETS,
  HOST_RESOURCE_MORE_PRESETS,
  HOST_RESOURCE_REFRESH_MS,
  isLatestRequest,
  resolveHostResourceCoreSelection,
  resolveHostResourceMassDropCount,
  shouldAutoRefreshHostResource,
  type HostResourceRangeSelection,
  type HostResourceRequestedCoreResolution,
  type MassDropBucketTelemetry,
} from "./logic";
import type {
  HostResourceHistoryResponse,
  HostResourcePreset,
  MassDropEvent,
  OpsHealthResponse,
  RequestedHostResourceCore,
} from "./types";

type SeriesVisibility = "all" | "cpu" | "mem" | "vms";

const SERIES_OPTIONS: ReadonlyArray<{ id: SeriesVisibility; label: string }> = [
  { id: "all", label: "全部" },
  { id: "cpu", label: "仅 CPU" },
  { id: "mem", label: "仅内存" },
  { id: "vms", label: "仅节点数" },
];

const DEFAULT_RANGE: HostResourceRangeSelection = {
  kind: "preset",
  preset: HOST_RESOURCE_DEFAULT_PRESET,
};

export function HostResourceMonitorSection({
  health,
  requestedCore,
  onConsumeRequestedCore,
}: {
  health: OpsHealthResponse | null;
  requestedCore?: RequestedHostResourceCore | null;
  onConsumeRequestedCore?: (nonce?: number) => void;
}) {
  const coreEntries = useMemo(
    () => Object.entries(health?.cores ?? {}).sort(([a], [b]) => a.localeCompare(b)),
    [health?.cores],
  );
  const coreIds = useMemo(() => coreEntries.map(([id]) => id), [coreEntries]);
  const [initialSelection] = useState<HostResourceRequestedCoreResolution>(() => resolveHostResourceCoreSelection({
    coreIds,
    currentCoreId: "",
    pendingRequest: requestedCore?.coreId ? requestedCore : null,
  }));
  const [selectedCoreId, setSelectedCoreId] = useState<string>(initialSelection.selectedCoreId);
  const [range, setRange] = useState<HostResourceRangeSelection>(initialSelection.nextRange ?? DEFAULT_RANGE);
  const pendingRequestedCoreRef = useRef<RequestedHostResourceCore | null>(initialSelection.pendingRequest);
  const lastRequestedCoreNonceRef = useRef<number | null>(requestedCore?.nonce ?? null);
  const initialAppliedNonceRef = useRef<number | null>(initialSelection.appliedRequestNonce);

  useEffect(() => {
    if (initialAppliedNonceRef.current !== null) {
      const nonce = initialAppliedNonceRef.current;
      initialAppliedNonceRef.current = null;
      onConsumeRequestedCore?.(nonce);
    }
  }, [onConsumeRequestedCore]);

  useEffect(() => {
    let pending = pendingRequestedCoreRef.current;
    if (requestedCore?.coreId && lastRequestedCoreNonceRef.current !== requestedCore.nonce) {
      lastRequestedCoreNonceRef.current = requestedCore.nonce;
      pending = requestedCore;
    }
    const resolved = resolveHostResourceCoreSelection({
      coreIds,
      currentCoreId: selectedCoreId,
      pendingRequest: pending,
    });
    pendingRequestedCoreRef.current = resolved.pendingRequest;
    if (resolved.appliedRequestNonce !== null) {
      setHoveredIndex(null);
      setHoveredClusterId(null);
      setPinnedClusterId(null);
      setMoreOpen(false);
      setCustomError("");
      setSelectedCoreId(resolved.selectedCoreId);
      if (resolved.nextRange) {
        setRange(resolved.nextRange);
      }
      onConsumeRequestedCore?.(resolved.appliedRequestNonce);
      return;
    }
    if (resolved.selectedCoreId !== selectedCoreId) {
      setSelectedCoreId(resolved.selectedCoreId);
    }
  }, [coreIds, onConsumeRequestedCore, requestedCore, selectedCoreId]);

  const selectedCore = selectedCoreId ? health?.cores?.[selectedCoreId] ?? null : null;
  const coreOnline = Boolean(selectedCore?.online);

  const [moreOpen, setMoreOpen] = useState(false);
  const [customStart, setCustomStart] = useState("");
  const [customEnd, setCustomEnd] = useState("");
  const [customError, setCustomError] = useState("");
  const [seriesMode, setSeriesMode] = useState<SeriesVisibility>("all");

  const [data, setData] = useState<HostResourceHistoryResponse | null>(null);
  const [dataScopeKey, setDataScopeKey] = useState("");
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [hoveredIndex, setHoveredIndex] = useState<number | null>(null);
  const [hoveredClusterId, setHoveredClusterId] = useState<string | null>(null);
  const [pinnedClusterId, setPinnedClusterId] = useState<string | null>(null);
  const [chartWidth, setChartWidth] = useState(960);
  const [pageVisible, setPageVisible] = useState(() => (
    typeof document === "undefined" ? true : document.visibilityState === "visible"
  ));

  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);
  const reqIdRef = useRef(0);
  const moreWrapRef = useRef<HTMLDivElement | null>(null);
  const chartBoxRef = useRef<HTMLDivElement | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const markerLayerRef = useRef<HTMLDivElement | null>(null);
  const clusterPopoverRef = useRef<HTMLDivElement | null>(null);
  const firstClusterOptionRef = useRef<HTMLButtonElement | null>(null);
  const clusterButtonRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

  const rangeKey = range.kind === "preset"
    ? `preset:${range.preset}`
    : `custom:${range.startIso}:${range.endIso}`;
  const currentScopeKey = selectedCoreId ? `${selectedCoreId}|${rangeKey}` : "";
  const isCurrentData = Boolean(data && dataScopeKey === currentScopeKey);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    const handleVisibility = () => setPageVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", handleVisibility);
    return () => document.removeEventListener("visibilitychange", handleVisibility);
  }, []);

  useEffect(() => {
    if (!moreOpen) return undefined;
    function handlePointerDown(event: PointerEvent) {
      if (moreWrapRef.current && event.target instanceof Node && !moreWrapRef.current.contains(event.target)) {
        setMoreOpen(false);
        setCustomError("");
      }
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.stopPropagation();
        setMoreOpen(false);
        setCustomError("");
      }
    }
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [moreOpen]);

  useEffect(() => {
    const el = chartBoxRef.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const updateWidth = (nextWidth: number) => {
      const clamped = Math.max(280, Math.round(nextWidth));
      setChartWidth((current) => (Math.abs(current - clamped) < 6 ? current : clamped));
    };
    updateWidth(el.getBoundingClientRect().width);
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry && entry.contentRect.width > 0) {
        updateWidth(entry.contentRect.width);
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [isCurrentData, selectedCoreId]);

  const loadHistory = useCallback(async (
    targetCoreId: string,
    targetRange: HostResourceRangeSelection,
    options: { silent?: boolean } = {},
  ) => {
    controllerRef.current?.abort();
    if (!targetCoreId) {
      setData(null);
      setDataScopeKey("");
      setError("");
      setLoading(false);
      setRefreshing(false);
      return;
    }
    const controller = new AbortController();
    controllerRef.current = controller;
    const reqId = ++reqIdRef.current;
    const scopeKey = `${targetCoreId}|${targetRange.kind === "preset" ? `preset:${targetRange.preset}` : `custom:${targetRange.startIso}:${targetRange.endIso}`}`;

    if (options.silent) {
      setRefreshing(true);
    } else {
      setLoading(true);
      setError("");
      setHoveredIndex(null);
      setHoveredClusterId(null);
      setPinnedClusterId(null);
    }

    try {
      const query = targetRange.kind === "custom"
        ? { start: targetRange.startIso, end: targetRange.endIso, max_points: HOST_RESOURCE_DEFAULT_MAX_POINTS }
        : { preset: targetRange.preset, max_points: HOST_RESOURCE_DEFAULT_MAX_POINTS };
      const response = await fetchCoreResourceHistory(targetCoreId, query, controller.signal);
      if (!mountedRef.current || !isLatestRequest(reqId, reqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setData(response);
      setDataScopeKey(scopeKey);
      setError("");
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(reqId, reqIdRef.current, controller.signal.aborted)) {
        return;
      }
      if (isAbortError(err)) return;
      setError(formatHostResourceError(err));
    } finally {
      if (mountedRef.current && reqId === reqIdRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!selectedCoreId) return undefined;
    void loadHistory(selectedCoreId, range, { silent: false });
    return () => {
      controllerRef.current?.abort();
    };
  }, [loadHistory, range, selectedCoreId]);

  const autoRefreshEnabled = shouldAutoRefreshHostResource(range);

  useEffect(() => {
    if (!selectedCoreId || !pageVisible || !autoRefreshEnabled) return undefined;
    const timer = window.setInterval(() => {
      void loadHistory(selectedCoreId, range, { silent: true });
    }, HOST_RESOURCE_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [autoRefreshEnabled, loadHistory, pageVisible, range, selectedCoreId]);

  const activeData = isCurrentData ? data : null;
  const massDropEvents = activeData?.mass_drop_events ?? [];
  const chartHeight = chartWidth < 460 ? 200 : 232;
  const geometry = useMemo(() => {
    if (!activeData) return null;
    return buildHostResourceSvgGeometry(
      activeData.points,
      activeData.start_at,
      activeData.end_at,
      activeData.bucket_seconds,
      { width: chartWidth, height: chartHeight, massDropEvents: activeData.mass_drop_events },
    );
  }, [activeData, chartHeight, chartWidth]);

  const hasPoints = Boolean(geometry && geometry.sortedPoints.length > 0);
  const showCpu = seriesMode === "all" || seriesMode === "cpu";
  const showMem = seriesMode === "all" || seriesMode === "mem";
  const showVms = seriesMode === "all" || seriesMode === "vms";
  const showPercentAxis = showCpu || showMem;
  const rangeLabel = formatHostResourceRangeLabel(range);

  const isMoreRangeActive = range.kind === "custom"
    || (range.kind === "preset" && HOST_RESOURCE_MORE_PRESETS.some((item) => item.value === range.preset));

  function selectPreset(preset: HostResourcePreset) {
    setMoreOpen(false);
    setCustomError("");
    setHoveredIndex(null);
    setHoveredClusterId(null);
    setPinnedClusterId(null);
    setRange({ kind: "preset", preset });
  }

  function drillDownMassDrop(event: MassDropEvent) {
    const nextRange = buildMassDropDrilldownRange(event.ts, 30);
    setMoreOpen(false);
    setCustomError("");
    setHoveredIndex(null);
    setHoveredClusterId(null);
    setPinnedClusterId(null);
    setCustomStart(toDatetimeLocalInputValue(nextRange.startMs));
    setCustomEnd(toDatetimeLocalInputValue(nextRange.endMs));
    setRange(nextRange);
  }

  function toggleMorePopover() {
    const nextOpen = !moreOpen;
    setMoreOpen(nextOpen);
    setCustomError("");
    if (nextOpen) {
      const nowMs = Date.now();
      const defaultStartMs = range.kind === "custom"
        ? range.startMs
        : activeData
          ? Date.parse(activeData.start_at)
          : nowMs - 6 * 3600_000;
      const defaultEndMs = range.kind === "custom"
        ? range.endMs
        : activeData
          ? Date.parse(activeData.end_at)
          : nowMs;
      setCustomStart(toDatetimeLocalInputValue(Number.isFinite(defaultStartMs) ? defaultStartMs : nowMs - 6 * 3600_000));
      setCustomEnd(toDatetimeLocalInputValue(Number.isFinite(defaultEndMs) ? defaultEndMs : nowMs));
    }
  }

  function applyCustomRange() {
    const startMs = datetimeLocalInputToMs(customStart);
    const endMs = datetimeLocalInputToMs(customEnd);
    if (startMs === null || endMs === null) {
      setCustomError("请选择开始和结束时间");
      return;
    }
    if (endMs <= startMs) {
      setCustomError("结束时间必须晚于开始时间");
      return;
    }
    setMoreOpen(false);
    setCustomError("");
    setHoveredIndex(null);
    setHoveredClusterId(null);
    setPinnedClusterId(null);
    setRange({
      kind: "custom",
      startIso: new Date(startMs).toISOString(),
      endIso: new Date(endMs).toISOString(),
      startMs,
      endMs,
    });
  }

  const pinnedCluster = pinnedClusterId && geometry
    ? geometry.massDropMarkerClusters.find((item) => item.id === pinnedClusterId) ?? null
    : null;
  const hoveredCluster = !pinnedCluster && hoveredClusterId && geometry
    ? geometry.massDropMarkerClusters.find((item) => item.id === hoveredClusterId) ?? null
    : null;
  const activeCluster = pinnedCluster ?? hoveredCluster;
  const isClusterPinned = Boolean(pinnedCluster);
  const activeClusterAlign = activeCluster ? computeHostResourceTooltipAlign(activeCluster.xRatio) : "left";
  const activeEventIds = useMemo(() => {
    if (!activeCluster) return null;
    return new Set(activeCluster.markers.map((item) => item.event.event_id));
  }, [activeCluster]);

  const closePinnedCluster = useCallback((restoreFocus = false) => {
    const prevId = pinnedClusterId;
    setPinnedClusterId(null);
    setHoveredClusterId(null);
    if (restoreFocus && prevId) {
      const triggerBtn = clusterButtonRefs.current.get(prevId);
      if (triggerBtn && typeof triggerBtn.focus === "function") {
        triggerBtn.focus({ preventScroll: true });
      }
    }
  }, [pinnedClusterId]);

  const activePinnedClusterId = pinnedCluster?.id ?? null;

  useEffect(() => {
    if (pinnedClusterId && geometry && !geometry.massDropMarkerClusters.some((item) => item.id === pinnedClusterId)) {
      setPinnedClusterId(null);
    }
  }, [geometry, pinnedClusterId]);

  useEffect(() => {
    if (!activePinnedClusterId) return;
    const firstBtn = firstClusterOptionRef.current;
    if (firstBtn && typeof firstBtn.focus === "function") {
      firstBtn.focus({ preventScroll: true });
    }
  }, [activePinnedClusterId]);

  useEffect(() => {
    if (!activePinnedClusterId) return undefined;
    function handleOutsidePointerDown(event: PointerEvent) {
      const target = event.target;
      if (typeof Node !== "undefined" && !(target instanceof Node)) return;
      const targetNode = target as Node;
      const insidePopover = Boolean(clusterPopoverRef.current?.contains(targetNode));
      const insideMarkerLayer = Boolean(markerLayerRef.current?.contains(targetNode));
      const insideSvg = Boolean(svgRef.current?.contains(targetNode));
      if (!insidePopover && !insideMarkerLayer && !insideSvg) {
        setPinnedClusterId(null);
        setHoveredClusterId(null);
      }
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.stopPropagation();
        closePinnedCluster(true);
      }
    }
    document.addEventListener("pointerdown", handleOutsidePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handleOutsidePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [activePinnedClusterId, closePinnedCluster]);

  function getSvgXFromPointer(event: { clientX: number; currentTarget: SVGSVGElement }): number | null {
    if (!geometry) return null;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return null;
    return ((event.clientX - rect.left) / rect.width) * geometry.width;
  }

  function handlePointerUpdate(event: React.PointerEvent<SVGSVGElement>) {
    if (!geometry || pinnedCluster) return;
    const svgX = getSvgXFromPointer(event);
    if (svgX === null) return;

    const hitCluster = findMassDropMarkerClusterAtX(geometry.massDropMarkers, svgX);
    if (hitCluster) {
      setHoveredIndex(null);
      setHoveredClusterId((current) => (current === hitCluster.id ? current : hitCluster.id));
      return;
    }

    setHoveredClusterId(null);
    if (geometry.sortedPoints.length === 0) return;
    const ratio = (svgX - geometry.margin.left) / geometry.plotWidth;
    const clampedRatio = Math.max(0, Math.min(1, ratio));
    const targetTs = geometry.domainStartTs + clampedRatio * geometry.spanSeconds;
    const nearest = findNearestHostResourcePointIndex(geometry.sortedPoints, targetTs);
    if (nearest !== null) {
      setHoveredIndex((current) => (current === nearest ? current : nearest));
    }
  }

  function handleSvgClick(event: React.MouseEvent<SVGSVGElement>) {
    if (!geometry) return;
    const svgX = getSvgXFromPointer(event);
    if (svgX === null) return;

    const hitCluster = findMassDropMarkerClusterAtX(geometry.massDropMarkers, svgX);
    if (!hitCluster) {
      if (pinnedClusterId !== null) {
        setPinnedClusterId(null);
        setHoveredClusterId(null);
      }
      return;
    }

    if (hitCluster.markers.length === 1) {
      drillDownMassDrop(hitCluster.markers[0].event);
      return;
    }

    setHoveredIndex(null);
    setHoveredClusterId(hitCluster.id);
    setPinnedClusterId((current) => (current === hitCluster.id ? null : hitCluster.id));
  }

  function handleClusterPopoverKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (event.key === "Escape") {
      event.stopPropagation();
      closePinnedCluster(true);
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "Home" && event.key !== "End") {
      return;
    }
    const container = clusterPopoverRef.current;
    if (!container || typeof container.querySelectorAll !== "function") return;
    const items = Array.from(
      container.querySelectorAll<HTMLButtonElement>("button.ops-res-cluster-item.is-interactive"),
    );
    if (items.length === 0) return;
    event.preventDefault();
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    const currentIdx = activeEl ? items.indexOf(activeEl as HTMLButtonElement) : -1;
    let nextIdx = 0;
    if (event.key === "Home") {
      nextIdx = 0;
    } else if (event.key === "End") {
      nextIdx = items.length - 1;
    } else if (event.key === "ArrowDown") {
      nextIdx = currentIdx < 0 ? 0 : (currentIdx + 1) % items.length;
    } else {
      nextIdx = currentIdx <= 0 ? items.length - 1 : currentIdx - 1;
    }
    items[nextIdx]?.focus({ preventScroll: true });
  }

  const activePoint = !activeCluster && hoveredIndex !== null && geometry && hoveredIndex < geometry.sortedPoints.length
    ? geometry.sortedPoints[hoveredIndex]
    : null;
  const activePointVmMin = activePoint && hasHostResourceVmDrop(activePoint, activeData?.bucket_seconds)
    && typeof activePoint.core_running_vms_min === "number"
    ? activePoint.core_running_vms_min
    : null;
  const activePointX = activePoint && geometry
    ? geometry.margin.left + Math.max(0, Math.min(1, (activePoint.ts - geometry.domainStartTs) / geometry.spanSeconds)) * geometry.plotWidth
    : 0;
  const activePointXRatio = geometry ? (activePointX - geometry.margin.left) / geometry.plotWidth : 0.5;
  const activePointPercentLeft = geometry ? (activePointX / geometry.width) * 100 : 50;
  const tooltipAlign = computeHostResourceTooltipAlign(activePointXRatio);

  // KPI metrics with heartbeat fallback when no historical points exist yet
  const liveCpuPct = typeof selectedCore?.host_cpu_percent === "number" && Number.isFinite(selectedCore.host_cpu_percent)
    ? selectedCore.host_cpu_percent
    : null;
  const liveMem = selectedCore?.host_memory ?? null;
  const liveMemPct = liveMem && liveMem.phys_total_mib > 0
    ? (liveMem.phys_used_mib / liveMem.phys_total_mib) * 100
    : null;

  const summary = activeData?.summary ?? null;
  const latestPoint = summary?.latest ?? null;
  const currentCpuPct = latestPoint?.cpu_percent ?? liveCpuPct;
  const currentMemPct = latestPoint?.mem_percent ?? liveMemPct;
  const currentMemUsedMib = latestPoint?.phys_used_mib ?? liveMem?.phys_used_mib ?? null;
  const currentMemTotalMib = latestPoint?.phys_total_mib ?? summary?.phys_total_mib ?? liveMem?.phys_total_mib ?? null;
  const currentVms = latestPoint?.core_running_vms ?? liveMem?.core_running_vms ?? null;
  const massDropCount = resolveHostResourceMassDropCount(summary, massDropEvents);

  if (coreIds.length === 0) {
    return null;
  }

  return (
    <section className="ops-section ops-res-section" aria-labelledby="ops-res-heading">
      <div className="ops-res-header">
        <div className="ops-res-title-group">
          <h2 id="ops-res-heading" className="ops-section-title">宿主机资源与节点趋势</h2>
          <div className="ops-res-core-meta">
            {coreIds.length > 1 ? (
              <label className="ops-inline-core-select">
                <span>Core</span>
                <select
                  className="ops-select"
                  aria-label="选择趋势图目标 Core"
                  value={selectedCoreId}
                  onChange={(event) => {
                    pendingRequestedCoreRef.current = null;
                    setHoveredIndex(null);
                    setHoveredClusterId(null);
                    setPinnedClusterId(null);
                    setSelectedCoreId(event.target.value);
                  }}
                >
                  {coreIds.map((id) => (
                    <option key={id} value={id}>{id}</option>
                  ))}
                </select>
              </label>
            ) : (
              <span className="ops-online-chip ops-res-core-chip">
                <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
                <span className="mono">{selectedCoreId}</span>
              </span>
            )}
            {coreIds.length > 1 && (
              <span className={`ops-online-chip ${coreOnline ? "is-online" : "is-offline"}`}>
                <span className={`sq ${coreOnline ? "green" : "red"}`} aria-hidden="true" />
                <span>{coreOnline ? "在线" : "离线"}</span>
              </span>
            )}
          </div>
          {isMoreRangeActive && (
            <span className="ops-res-active-span mono tabular-nums">
              <span>{rangeLabel}</span>
              <button
                className="ops-res-span-clear"
                type="button"
                title="切回近 6 小时"
                aria-label="切回近 6 小时"
                onClick={() => selectPreset(HOST_RESOURCE_DEFAULT_PRESET)}
              >
                <X size={11} aria-hidden="true" />
              </button>
            </span>
          )}
        </div>

        <div className="ops-res-controls">
          <div className="ops-res-range-group" role="group" aria-label="性能趋势时间跨度">
            <div className="ops-res-range-tabs">
              {HOST_RESOURCE_MAIN_PRESETS.map((preset) => {
                const active = range.kind === "preset" && range.preset === preset.value;
                return (
                  <button
                    key={preset.value}
                    type="button"
                    aria-pressed={active}
                    className={`ops-res-range-btn ${active ? "active" : ""}`.trim()}
                    onClick={() => selectPreset(preset.value)}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>

            <div className="ops-res-more-wrap" ref={moreWrapRef}>
              <button
                className={`ops-res-more-btn ${isMoreRangeActive ? "active" : ""}`.trim()}
                type="button"
                aria-expanded={moreOpen}
                onClick={toggleMorePopover}
              >
                <span>更多</span>
                <ChevronDown size={13} aria-hidden="true" />
              </button>
              {moreOpen && (
                <div className="ops-res-popover" role="dialog" aria-label="更多时间跨度与自定义时间段">
                  <div className="ops-res-popover-shortcuts" role="group" aria-label="扩展快捷跨度">
                    {HOST_RESOURCE_MORE_PRESETS.map((item) => {
                      const active = range.kind === "preset" && range.preset === item.value;
                      return (
                        <button
                          key={item.value}
                          type="button"
                          aria-pressed={active}
                          className={`ops-res-shortcut-btn ${active ? "active" : ""}`.trim()}
                          onClick={() => selectPreset(item.value)}
                        >
                          {item.label}
                        </button>
                      );
                    })}
                  </div>
                  <div className="ops-res-popover-fields">
                    <label>
                      <span>开始时间</span>
                      <input
                        type="datetime-local"
                        value={customStart}
                        onChange={(event) => setCustomStart(event.target.value)}
                      />
                    </label>
                    <label>
                      <span>结束时间</span>
                      <input
                        type="datetime-local"
                        value={customEnd}
                        onChange={(event) => setCustomEnd(event.target.value)}
                      />
                    </label>
                  </div>
                  {customError && <div className="ops-res-popover-error" role="alert">{customError}</div>}
                  <div className="ops-res-popover-actions">
                    <button
                      className="secondary-button ops-row-btn"
                      type="button"
                      onClick={() => selectPreset(HOST_RESOURCE_DEFAULT_PRESET)}
                    >
                      重置 6h
                    </button>
                    <button
                      className="dark-button ops-row-btn"
                      type="button"
                      onClick={applyCustomRange}
                    >
                      应用
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>

          <button
            className={`secondary-button ops-compact-btn ${loading || refreshing ? "is-refreshing" : ""}`.trim()}
            type="button"
            disabled={loading || refreshing || !selectedCoreId}
            onClick={() => void loadHistory(selectedCoreId, range, { silent: Boolean(isCurrentData) })}
          >
            <RefreshCw size={13} aria-hidden="true" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      {/* Compact 4-Cell KPI Telemetry Strip */}
      <div className="ops-res-kpis tabular-nums">
        <div className="ops-res-kpi-cell">
          <span className="ops-res-kpi-label">
            <span className="ops-res-swatch is-cpu" aria-hidden="true" />
            <span>CPU 占用</span>
          </span>
          <strong className="ops-res-kpi-value mono">{formatHostResourcePercent(currentCpuPct)}</strong>
          <span className="ops-res-kpi-sub mono">
            均值 {formatHostResourcePercent(summary?.cpu_avg_percent)} · 峰值 {formatHostResourcePercent(summary?.cpu_max_percent)}
          </span>
        </div>

        <div className="ops-res-kpi-cell">
          <span className="ops-res-kpi-label">
            <span className="ops-res-swatch is-mem" aria-hidden="true" />
            <span>物理内存</span>
          </span>
          <strong className="ops-res-kpi-value mono">{formatHostResourcePercent(currentMemPct)}</strong>
          <span className="ops-res-kpi-sub mono">
            {currentMemUsedMib !== null && currentMemTotalMib !== null
              ? `${formatMibToGib(currentMemUsedMib)} / ${formatMibToGib(currentMemTotalMib)} GiB`
              : "—"}
            {" · 峰值 "}
            {formatHostResourcePercent(summary?.mem_max_percent)}
          </span>
        </div>

        <div className="ops-res-kpi-cell">
          <span className="ops-res-kpi-label">
            <span className="ops-res-swatch is-vms" aria-hidden="true" />
            <span>启动节点数</span>
          </span>
          <strong className="ops-res-kpi-value mono">{formatHostResourceVmCount(currentVms)}</strong>
          <div className="ops-res-kpi-sub-row">
            <span className="ops-res-kpi-sub mono">
              {formatHostResourceVmKpiSub(summary)}
            </span>
            {massDropCount > 0 && (
              <span className="ops-res-kpi-drop-tag tabular-nums">
                集中掉线 {massDropCount} 次
              </span>
            )}
          </div>
        </div>

        <div className="ops-res-kpi-cell">
          <span className="ops-res-kpi-label">样本概况</span>
          <strong className="ops-res-kpi-value">{rangeLabel}</strong>
          <span className="ops-res-kpi-sub mono">
            {activeData
              ? `${activeData.points.length} 点 · ${formatHostResourceBucket(activeData.bucket_seconds)}${autoRefreshEnabled ? " · 30s 刷新" : ""}`
              : loading ? "加载中…" : "—"}
          </span>
        </div>
      </div>

      {error && (
        <div className="ops-inline-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{error}</span>
          <button
            className="secondary-button ops-inline-retry"
            type="button"
            onClick={() => void loadHistory(selectedCoreId, range, { silent: false })}
          >
            重试
          </button>
        </div>
      )}

      {/* Series Filter + Minimal Legend Bar */}
      <div className="ops-res-chart-toolbar">
        <div className="ops-res-series-toggle" role="group" aria-label="图表指标显示切换">
          {SERIES_OPTIONS.map((option) => (
            <button
              key={option.id}
              type="button"
              aria-pressed={seriesMode === option.id}
              className={`ops-res-series-btn ${seriesMode === option.id ? "active" : ""}`.trim()}
              onClick={() => setSeriesMode(option.id)}
            >
              {option.label}
            </button>
          ))}
        </div>
        <div className="ops-res-legend">
          <span className={`ops-res-legend-item ${showCpu ? "" : "is-muted"}`.trim()}>
            <span className="ops-res-legend-line is-cpu" aria-hidden="true" />
            <span>CPU</span>
          </span>
          <span className={`ops-res-legend-item ${showMem ? "" : "is-muted"}`.trim()}>
            <span className="ops-res-legend-line is-mem" aria-hidden="true" />
            <span>内存</span>
          </span>
          <span className={`ops-res-legend-item ${showVms ? "" : "is-muted"}`.trim()}>
            <span className="ops-res-legend-line is-vms" aria-hidden="true" />
            <span>启动节点</span>
          </span>
          {massDropEvents.length > 0 && (
            <span className="ops-res-legend-item is-drop">
              <span className="ops-res-legend-line is-drop" aria-hidden="true" />
              <span>集中掉线</span>
            </span>
          )}
        </div>
      </div>

      {/* Chart Canvas */}
      <div className="ops-res-chart-wrap" ref={chartBoxRef}>
        {loading && !isCurrentData ? (
          <div className="ops-res-skeleton" aria-label="正在加载 CPU 与内存趋势数据">
            <div className="ops-skeleton-line" />
            <div className="ops-res-skeleton-area" />
            <div className="ops-skeleton-line" />
          </div>
        ) : !hasPoints && !error ? (
          <div className="ops-res-empty" role="status">
            <p>暂无该时段采样，Core 每 30 秒心跳自动写入。</p>
            {(liveCpuPct !== null || liveMemPct !== null || currentVms !== null) && (
              <span className="ops-res-empty-live mono tabular-nums">
                当前心跳瞬时：
                {liveCpuPct !== null ? `CPU ${formatHostResourcePercent(liveCpuPct)}` : "CPU —"}
                {" · "}
                {liveMemPct !== null && liveMem
                  ? `内存 ${formatHostResourcePercent(liveMemPct)}（${formatMibToGib(liveMem.phys_used_mib)} / ${formatMibToGib(liveMem.phys_total_mib)} GiB）`
                  : "内存 —"}
                {currentVms !== null ? ` · 启动节点 ${formatHostResourceVmCount(currentVms)}` : ""}
              </span>
            )}
            {massDropEvents.length > 0 && (
              <div className="ops-res-empty-drops" role="group" aria-label="该时段集中掉线记录">
                {massDropEvents.map((ev) => {
                  const timeText = formatHostResourceFullTime(ev.ts, ev.created_at);
                  const crashParts = ev.crash_summary ? formatMassDropCrashTooltipParts(ev.crash_summary) : null;
                  const hasCrashDetail = Boolean(crashParts && !crashParts.isEmpty);
                  return (
                    <button
                      key={ev.event_id}
                      type="button"
                      className="ops-res-empty-drop-btn tabular-nums"
                      title={`点击下钻 ${timeText} 前后 30 分钟`}
                      onClick={() => drillDownMassDrop(ev)}
                    >
                      <span className="sq red" aria-hidden="true" />
                      <span className="mono">{timeText}</span>
                      <strong>集中掉线 {ev.suddenly_missing} / {ev.logical_running} 台</strong>
                      {hasCrashDetail && crashParts && (
                        crashParts.modulesText || crashParts.codesText ? (
                          <span className="ops-res-empty-drop-crash ops-res-crash-parts mono">
                            {crashParts.modulesText && (
                              <span className="ops-res-crash-modules">{crashParts.modulesText}</span>
                            )}
                            {crashParts.codesText && (
                              <span className="ops-res-crash-code">{crashParts.codesText}</span>
                            )}
                          </span>
                        ) : (
                          <span className="ops-res-empty-drop-crash mono">{crashParts.fallbackText}</span>
                        )
                      )}
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        ) : geometry && hasPoints ? (
          <div className={`ops-res-svg-stage ${refreshing ? "is-refreshing" : ""}`.trim()}>
            <svg
              ref={svgRef}
              className={`ops-res-svg ${hoveredCluster ? "is-marker-hit" : ""} ${isClusterPinned ? "is-cluster-pinned" : ""}`.trim()}
              viewBox={`0 0 ${geometry.width} ${geometry.height}`}
              width="100%"
              height={geometry.height}
              role="img"
              aria-label={`${selectedCoreId} ${rangeLabel} 宿主机 CPU、内存占用与启动节点数趋势图`}
              onPointerMove={handlePointerUpdate}
              onPointerDown={handlePointerUpdate}
              onClick={handleSvgClick}
              onPointerLeave={() => {
                setHoveredIndex(null);
                setHoveredClusterId(null);
              }}
              onPointerCancel={() => {
                setHoveredIndex(null);
                setHoveredClusterId(null);
              }}
            >
              {/* Horizontal Gridlines & Left Percentage Ticks */}
              {geometry.yTicks.map((tick) => (
                <g key={tick.value}>
                  <line
                    x1={geometry.margin.left}
                    y1={tick.y}
                    x2={geometry.margin.left + geometry.plotWidth}
                    y2={tick.y}
                    className={tick.value === 0 ? "ops-res-axis-line" : "ops-res-grid-line"}
                  />
                  <text
                    x={geometry.margin.left - 8}
                    y={tick.y + 3.5}
                    textAnchor="end"
                    className={`ops-res-tick-label ${showPercentAxis ? "" : "is-muted"}`.trim()}
                  >
                    {tick.label}
                  </text>
                </g>
              ))}

              {/* Right Running Node Count Axis Ticks */}
              {geometry.vmTicks.map((tick) => (
                <text
                  key={`vm-tick-${tick.value}`}
                  x={geometry.margin.left + geometry.plotWidth + (geometry.width < 440 ? 6 : 8)}
                  y={tick.y + 3.5}
                  textAnchor="start"
                  className={`ops-res-tick-label ops-res-tick-right ${showVms ? "" : "is-muted"}`.trim()}
                >
                  {tick.label}
                </text>
              ))}

              {/* X Axis Time Ticks */}
              {geometry.xTicks.map((tick, idx) => (
                <text
                  key={`${tick.ts}-${idx}`}
                  x={tick.x}
                  y={geometry.height - 8}
                  textAnchor={idx === 0 ? "start" : idx === geometry.xTicks.length - 1 ? "end" : "middle"}
                  className="ops-res-tick-label"
                >
                  {tick.label}
                </text>
              ))}

              {/* Memory Area & Line */}
              {showMem && geometry.mem.areaPath && (
                <path d={geometry.mem.areaPath} className="ops-res-area is-mem" />
              )}
              {showMem && geometry.mem.linePath && (
                <path d={geometry.mem.linePath} className="ops-res-line is-mem" />
              )}
              {showMem && geometry.mem.singlePoints.map((pt) => (
                <circle
                  key={`mem-pt-${pt.ts}`}
                  cx={pt.x}
                  cy={pt.y}
                  r={3.2}
                  className="ops-res-single-dot is-mem"
                />
              ))}

              {/* CPU Area & Line */}
              {showCpu && geometry.cpu.areaPath && (
                <path d={geometry.cpu.areaPath} className="ops-res-area is-cpu" />
              )}
              {showCpu && geometry.cpu.linePath && (
                <path d={geometry.cpu.linePath} className="ops-res-line is-cpu" />
              )}
              {showCpu && geometry.cpu.singlePoints.map((pt) => (
                <circle
                  key={`cpu-pt-${pt.ts}`}
                  cx={pt.x}
                  cy={pt.y}
                  r={3.2}
                  className="ops-res-single-dot is-cpu"
                />
              ))}

              {/* Running Nodes Bucketed Drop Range Bands, Stems & Min Anchors */}
              {showVms && geometry.vmDropRanges.map((drop) => (
                <g key={`vms-drop-${drop.ts}-${drop.index}`} className="ops-res-vms-drop-group" pointerEvents="none">
                  <rect
                    x={drop.bandX}
                    y={drop.yTop}
                    width={drop.bandWidth}
                    height={Math.max(1, drop.yBottom - drop.yTop)}
                    rx={1}
                    className="ops-res-vms-drop-band"
                  />
                  <line
                    x1={drop.x}
                    y1={drop.yTop}
                    x2={drop.x}
                    y2={drop.yBottom}
                    className="ops-res-vms-drop-stem"
                  />
                </g>
              ))}

              {/* Running Nodes Line (Right Count Axis, Max Value — No Area Wash) */}
              {showVms && geometry.vms.linePath && (
                <path d={geometry.vms.linePath} className="ops-res-line is-vms" />
              )}
              {showVms && geometry.vms.singlePoints.map((pt) => (
                <circle
                  key={`vms-pt-${pt.ts}`}
                  cx={pt.x}
                  cy={pt.y}
                  r={3.0}
                  className="ops-res-single-dot is-vms"
                />
              ))}
              {showVms && geometry.vmDropRanges.map((drop) => (
                <circle
                  key={`vms-min-${drop.ts}-${drop.index}`}
                  cx={drop.x}
                  cy={drop.yBottom}
                  r={2.6}
                  className="ops-res-vms-drop-min-dot"
                  pointerEvents="none"
                />
              ))}

              {/* Mass Drop Vertical Marker Lines */}
              {geometry.massDropMarkers.map((marker) => {
                const isActive = activeEventIds ? activeEventIds.has(marker.event.event_id) : false;
                return (
                  <line
                    key={`drop-line-${marker.event.event_id}`}
                    x1={marker.x}
                    y1={geometry.margin.top}
                    x2={marker.x}
                    y2={geometry.margin.top + geometry.plotHeight}
                    className={`ops-res-drop-line ${isActive ? "is-active" : ""}`.trim()}
                    pointerEvents="none"
                  />
                );
              })}

              {/* Interactive Crosshair & Active Point Rings */}
              {activePoint && (
                <g pointerEvents="none">
                  <line
                    x1={activePointX}
                    y1={geometry.margin.top}
                    x2={activePointX}
                    y2={geometry.margin.top + geometry.plotHeight}
                    className="ops-res-crosshair"
                  />
                  {showMem && (
                    <circle
                      cx={activePointX}
                      cy={geometry.margin.top + (1 - Math.max(0, Math.min(100, activePoint.mem_percent)) / 100) * geometry.plotHeight}
                      r={4.2}
                      className="ops-res-active-dot is-mem"
                    />
                  )}
                  {showCpu && typeof activePoint.cpu_percent === "number" && Number.isFinite(activePoint.cpu_percent) && (
                    <circle
                      cx={activePointX}
                      cy={geometry.margin.top + (1 - Math.max(0, Math.min(100, activePoint.cpu_percent)) / 100) * geometry.plotHeight}
                      r={4.2}
                      className="ops-res-active-dot is-cpu"
                    />
                  )}
                  {showVms && typeof activePoint.core_running_vms === "number" && Number.isFinite(activePoint.core_running_vms) && (
                    <circle
                      cx={activePointX}
                      cy={geometry.margin.top + (1 - Math.max(0, Math.min(geometry.vmAxisMax, activePoint.core_running_vms)) / geometry.vmAxisMax) * geometry.plotHeight}
                      r={4.0}
                      className="ops-res-active-dot is-vms"
                    />
                  )}
                  {showVms && activePointVmMin !== null && (
                    <circle
                      cx={activePointX}
                      cy={geometry.margin.top + (1 - Math.max(0, Math.min(geometry.vmAxisMax, activePointVmMin)) / geometry.vmAxisMax) * geometry.plotHeight}
                      r={3.6}
                      className="ops-res-active-dot is-vms-min"
                    />
                  )}
                </g>
              )}
            </svg>

            {geometry.massDropMarkerClusters.length > 0 && (
              <div
                ref={markerLayerRef}
                className="ops-res-marker-layer"
                style={{ top: `${geometry.margin.top}px` }}
                role="group"
                aria-label="集中掉线事件标记"
              >
                {geometry.massDropMarkerClusters.map((cluster) => {
                  const isActive = activeCluster?.id === cluster.id;
                  const isPinned = pinnedCluster?.id === cluster.id;
                  const count = cluster.markers.length;
                  if (count === 1) {
                    const ev = cluster.markers[0].event;
                    const timeText = formatHostResourceFullTime(ev.ts, ev.created_at);
                    const markerLabel = `集中掉线事件 ${timeText}，掉线 ${ev.suddenly_missing} / ${ev.logical_running} 台，点击下钻前后 30 分钟`;
                    return (
                      <button
                        key={cluster.id}
                        ref={(el) => {
                          if (el) clusterButtonRefs.current.set(cluster.id, el);
                          else clusterButtonRefs.current.delete(cluster.id);
                        }}
                        type="button"
                        className={`ops-res-drop-marker ${isActive ? "is-active" : ""}`.trim()}
                        style={{ left: `${cluster.percentLeft.toFixed(3)}%` }}
                        aria-label={markerLabel}
                        title={markerLabel}
                        onPointerEnter={() => {
                          if (pinnedCluster) return;
                          setHoveredIndex(null);
                          setHoveredClusterId(cluster.id);
                        }}
                        onPointerLeave={() => {
                          setHoveredClusterId((current) => (current === cluster.id ? null : current));
                        }}
                        onFocus={() => {
                          if (pinnedCluster) return;
                          setHoveredIndex(null);
                          setHoveredClusterId(cluster.id);
                        }}
                        onBlur={() => {
                          setHoveredClusterId((current) => (current === cluster.id ? null : current));
                        }}
                        onKeyDown={(keyEvent) => {
                          if (keyEvent.key === "Escape") {
                            keyEvent.stopPropagation();
                            setHoveredClusterId(null);
                            keyEvent.currentTarget.blur();
                          }
                        }}
                        onClick={(clickEvent) => {
                          clickEvent.stopPropagation();
                          drillDownMassDrop(ev);
                        }}
                      >
                        <span className="ops-res-drop-marker-pin" aria-hidden="true" />
                      </button>
                    );
                  }

                  const firstEv = cluster.markers[0].event;
                  const lastEv = cluster.markers[count - 1].event;
                  const firstTime = formatHostResourceFullTime(firstEv.ts, firstEv.created_at);
                  const lastTime = formatHostResourceFullTime(lastEv.ts, lastEv.created_at);
                  const clusterLabel = `重叠集中掉线事件 ${count} 波（${firstTime} 至 ${lastTime}），点击展开选择下钻`;
                  return (
                    <button
                      key={cluster.id}
                      ref={(el) => {
                        if (el) clusterButtonRefs.current.set(cluster.id, el);
                        else clusterButtonRefs.current.delete(cluster.id);
                      }}
                      type="button"
                      className={`ops-res-drop-marker is-cluster ${isActive ? "is-active" : ""} ${isPinned ? "is-pinned" : ""}`.trim()}
                      style={{ left: `${cluster.percentLeft.toFixed(3)}%` }}
                      aria-label={clusterLabel}
                      title={clusterLabel}
                      aria-expanded={isPinned}
                      onPointerEnter={() => {
                        if (pinnedCluster) return;
                        setHoveredIndex(null);
                        setHoveredClusterId(cluster.id);
                      }}
                      onPointerLeave={() => {
                        setHoveredClusterId((current) => (current === cluster.id ? null : current));
                      }}
                      onFocus={() => {
                        if (pinnedCluster) return;
                        setHoveredIndex(null);
                        setHoveredClusterId(cluster.id);
                      }}
                      onBlur={() => {
                        setHoveredClusterId((current) => (current === cluster.id ? null : current));
                      }}
                      onKeyDown={(keyEvent) => {
                        if (keyEvent.key === "Escape") {
                          keyEvent.stopPropagation();
                          if (isPinned) {
                            closePinnedCluster(false);
                          } else {
                            setHoveredClusterId(null);
                            keyEvent.currentTarget.blur();
                          }
                        } else if (keyEvent.key === "ArrowDown" && isPinned) {
                          keyEvent.preventDefault();
                          firstClusterOptionRef.current?.focus({ preventScroll: true });
                        }
                      }}
                      onClick={(clickEvent) => {
                        clickEvent.stopPropagation();
                        setHoveredIndex(null);
                        setHoveredClusterId(cluster.id);
                        setPinnedClusterId((current) => (current === cluster.id ? null : cluster.id));
                      }}
                    >
                      <span className="ops-res-drop-marker-badge mono tabular-nums" aria-hidden="true">
                        {count}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}

            {activeCluster && activeCluster.markers.length === 1 && (() => {
              const singleEv = activeCluster.markers[0].event;
              const crashParts = formatMassDropCrashTooltipParts(singleEv.crash_summary);
              const bucketTelemetry = findMassDropBucketTelemetry(
                geometry.sortedPoints,
                singleEv.ts,
                activeData?.bucket_seconds,
              );
              return (
                <div
                  className={`ops-res-tooltip ops-res-marker-tooltip align-${activeClusterAlign} tabular-nums`}
                  style={{ left: `${activeCluster.percentLeft.toFixed(2)}%` }}
                  role="status"
                  aria-live="off"
                >
                  <div className="ops-res-tooltip-time ops-res-marker-tooltip-head mono">
                    <span className="ops-res-marker-tooltip-title">
                      <span className="sq red" aria-hidden="true" />
                      <span>集中掉线</span>
                    </span>
                    <span>{formatHostResourceFullTime(singleEv.ts, singleEv.created_at)}</span>
                  </div>
                  <div className="ops-res-tooltip-row">
                    <span className="ops-res-tooltip-label">掉线规模</span>
                    <span className="ops-res-tooltip-val ops-res-tooltip-alert mono">
                      {singleEv.suddenly_missing} / {singleEv.logical_running} 台
                    </span>
                  </div>
                  {bucketTelemetry?.hasVmDrop && bucketTelemetry.vmText && (
                    <div className="ops-res-tooltip-row">
                      <span className="ops-res-tooltip-label">
                        <span className="ops-res-swatch is-vms" aria-hidden="true" />
                        <span>桶内节点</span>
                      </span>
                      <span className="ops-res-tooltip-val mono">
                        {bucketTelemetry.vmText}
                      </span>
                    </div>
                  )}
                  {bucketTelemetry?.hasMemDrop && bucketTelemetry.memMinValueText && (
                    <div className="ops-res-tooltip-row">
                      <span className="ops-res-tooltip-label">
                        <span className="ops-res-swatch is-mem" aria-hidden="true" />
                        <span>内存谷值</span>
                      </span>
                      <span className="ops-res-tooltip-val mono">
                        <span>{bucketTelemetry.memMinValueText}</span>
                        {bucketTelemetry.memAvgText && (
                          <span className="ops-res-tooltip-val-sub"> (均 {bucketTelemetry.memAvgText})</span>
                        )}
                      </span>
                    </div>
                  )}
                  <div className="ops-res-tooltip-crash">
                    <span className="ops-res-tooltip-label">崩溃指纹</span>
                    {crashParts.modulesText || crashParts.codesText ? (
                      <span className="ops-res-tooltip-crash-val ops-res-crash-parts mono">
                        {crashParts.modulesText && (
                          <span className="ops-res-crash-modules">{crashParts.modulesText}</span>
                        )}
                        {crashParts.codesText && (
                          <span className="ops-res-crash-code">{crashParts.codesText}</span>
                        )}
                      </span>
                    ) : (
                      <span className={`ops-res-tooltip-crash-val mono ${crashParts.isEmpty ? "is-muted" : ""}`.trim()}>
                        {crashParts.fallbackText}
                      </span>
                    )}
                  </div>
                  <div className="ops-res-tooltip-hint">点击下钻 ±30 分钟（30s 原始粒度）</div>
                </div>
              );
            })()}

            {activeCluster && activeCluster.markers.length >= 2 && (() => {
              const markerTelemetries = activeCluster.markers.map((item) => (
                findMassDropBucketTelemetry(geometry.sortedPoints, item.event.ts, activeData?.bucket_seconds)
              ));
              const dropTelemetries = markerTelemetries.filter(
                (item): item is MassDropBucketTelemetry => Boolean(item && item.hasDrop),
              );
              const uniqueDropPointTs = new Set(dropTelemetries.map((item) => item.point.ts));
              const sharedClusterTelemetry = dropTelemetries.length > 0
                && dropTelemetries.length === markerTelemetries.length
                && uniqueDropPointTs.size === 1
                ? dropTelemetries[0]
                : null;

              const renderBucketMetrics = (telemetry: MassDropBucketTelemetry, extraClassName = "") => (
                <span className={`ops-res-bucket-metrics mono tabular-nums ${extraClassName}`.trim()}>
                  {telemetry.hasVmDrop && telemetry.vmText && (
                    <span className="ops-res-bucket-metric">
                      <span className="ops-res-swatch is-vms" aria-hidden="true" />
                      <span className="ops-res-bucket-metric-label">桶内节点</span>
                      <span className="ops-res-bucket-metric-val">{telemetry.vmText}</span>
                    </span>
                  )}
                  {telemetry.hasMemDrop && telemetry.memMinValueText && (
                    <span className="ops-res-bucket-metric">
                      <span className="ops-res-swatch is-mem" aria-hidden="true" />
                      <span className="ops-res-bucket-metric-label">内存谷值</span>
                      <span className="ops-res-bucket-metric-val">{telemetry.memMinValueText}</span>
                    </span>
                  )}
                </span>
              );

              return (
                <div
                  ref={isClusterPinned ? clusterPopoverRef : undefined}
                  className={`ops-res-tooltip ops-res-marker-tooltip ops-res-cluster-tooltip align-${activeClusterAlign} ${isClusterPinned ? "is-pinned" : ""} tabular-nums`.trim()}
                  style={{ left: `${activeCluster.percentLeft.toFixed(2)}%` }}
                  role={isClusterPinned ? "dialog" : "status"}
                  aria-label={isClusterPinned ? `重叠集中掉线事件列表（共 ${activeCluster.markers.length} 波）` : undefined}
                  aria-live={isClusterPinned ? undefined : "off"}
                  onKeyDown={isClusterPinned ? handleClusterPopoverKeyDown : undefined}
                >
                  <div className="ops-res-tooltip-time ops-res-marker-tooltip-head mono">
                    <span className="ops-res-marker-tooltip-title">
                      <span className="sq red" aria-hidden="true" />
                      <span>集中掉线</span>
                      <span className="ops-res-cluster-count">{activeCluster.markers.length} 波重叠</span>
                    </span>
                    {isClusterPinned && (
                      <button
                        type="button"
                        className="ops-res-cluster-close"
                        aria-label="关闭重叠事件列表"
                        title="关闭重叠事件列表"
                        onClick={(clickEvent) => {
                          clickEvent.stopPropagation();
                          closePinnedCluster(true);
                        }}
                      >
                        <X size={12} aria-hidden="true" />
                      </button>
                    )}
                  </div>

                  {sharedClusterTelemetry && (
                    <div className="ops-res-cluster-telemetry">
                      {renderBucketMetrics(sharedClusterTelemetry)}
                    </div>
                  )}

                  <div
                    className="ops-res-cluster-list"
                    role={isClusterPinned ? "group" : undefined}
                    aria-label={isClusterPinned ? "按时间顺序选择一波下钻" : undefined}
                  >
                    {activeCluster.markers.map((item, idx) => {
                      const ev = item.event;
                      const timeText = formatHostResourceFullTime(ev.ts, ev.created_at);
                      const crashParts = formatMassDropCrashTooltipParts(ev.crash_summary);
                      const itemTelemetry = !sharedClusterTelemetry ? markerTelemetries[idx] : null;
                      const content = (
                        <>
                          <span className="ops-res-cluster-item-top">
                            <span className="ops-res-cluster-item-time mono">{timeText}</span>
                            <span className="ops-res-tooltip-alert mono">
                              {ev.suddenly_missing} / {ev.logical_running} 台
                            </span>
                          </span>
                          {itemTelemetry?.hasDrop && renderBucketMetrics(itemTelemetry, "ops-res-cluster-item-telemetry")}
                          {crashParts.modulesText || crashParts.codesText ? (
                            <span className="ops-res-cluster-item-crash ops-res-crash-parts mono">
                              {crashParts.modulesText && (
                                <span className="ops-res-crash-modules">{crashParts.modulesText}</span>
                              )}
                              {crashParts.codesText && (
                                <span className="ops-res-crash-code">{crashParts.codesText}</span>
                              )}
                            </span>
                          ) : (
                            <span className={`ops-res-cluster-item-crash mono ${crashParts.isEmpty ? "is-muted" : ""}`.trim()}>
                              {crashParts.fallbackText}
                            </span>
                          )}
                        </>
                      );
                      return isClusterPinned ? (
                        <button
                          key={ev.event_id}
                          ref={idx === 0 ? firstClusterOptionRef : undefined}
                          type="button"
                          className="ops-res-cluster-item is-interactive"
                          title={`点击下钻 ${timeText} 前后 30 分钟`}
                          onClick={(clickEvent) => {
                            clickEvent.stopPropagation();
                            drillDownMassDrop(ev);
                          }}
                        >
                          {content}
                        </button>
                      ) : (
                        <div key={ev.event_id} className="ops-res-cluster-item">
                          {content}
                        </div>
                      );
                    })}
                  </div>

                  <div className={`ops-res-tooltip-hint ${isClusterPinned ? "is-split" : ""}`.trim()}>
                    {isClusterPinned ? (
                      <>
                        <span className="ops-res-tooltip-hint-primary">点击或回车下钻 ±30 分钟（30s 原始粒度）</span>
                        <span className="ops-res-tooltip-hint-kbd">
                          <kbd>Esc</kbd>
                          <span>关闭</span>
                        </span>
                      </>
                    ) : (
                      <span>点击标线或角标固定列表，按波选择下钻</span>
                    )}
                  </div>
                </div>
              );
            })()}

            {activePoint && (
              <div
                className={`ops-res-tooltip align-${tooltipAlign} tabular-nums`}
                style={{ left: `${activePointPercentLeft.toFixed(2)}%` }}
                role="status"
                aria-live="off"
              >
                <div className="ops-res-tooltip-time mono">
                  {formatHostResourceFullTime(activePoint.ts, activePoint.recorded_at)}
                </div>
                {showCpu && (
                  <div className="ops-res-tooltip-row">
                    <span className="ops-res-tooltip-label">
                      <span className="ops-res-swatch is-cpu" aria-hidden="true" />
                      <span>CPU</span>
                    </span>
                    <span className="ops-res-tooltip-val mono">
                      {formatHostResourcePercent(activePoint.cpu_percent)}
                      {activePoint.cpu_max_percent !== null && activePoint.cpu_max_percent !== activePoint.cpu_percent
                        ? ` (峰 ${formatHostResourcePercent(activePoint.cpu_max_percent)})`
                        : ""}
                    </span>
                  </div>
                )}
                {showMem && (
                  <div className="ops-res-tooltip-row">
                    <span className="ops-res-tooltip-label">
                      <span className="ops-res-swatch is-mem" aria-hidden="true" />
                      <span>物理内存</span>
                    </span>
                    <span className="ops-res-tooltip-val mono">
                      {formatHostResourcePercent(activePoint.mem_percent)}
                      {` (${formatMibToGib(activePoint.phys_used_mib)}/${formatMibToGib(activePoint.phys_total_mib)} GiB)`}
                    </span>
                  </div>
                )}
                {showVms && (
                  <div className="ops-res-tooltip-row">
                    <span className="ops-res-tooltip-label">
                      <span className="ops-res-swatch is-vms" aria-hidden="true" />
                      <span>启动节点</span>
                    </span>
                    <span className="ops-res-tooltip-val mono">
                      {formatHostResourceTooltipVmText(activePoint, activeData?.bucket_seconds)}
                    </span>
                  </div>
                )}
                {showMem && hasHostResourceMemDrop(activePoint) ? (
                  <div className="ops-res-tooltip-row is-subtle">
                    <span className="ops-res-tooltip-label">
                      {activePoint.mem_max_percent > activePoint.mem_percent ? "内存范围" : "内存谷值"}
                    </span>
                    <span className="ops-res-tooltip-val mono">
                      谷值 {formatHostResourcePercent(activePoint.mem_min_percent)}
                      {activePoint.mem_max_percent > activePoint.mem_percent
                        ? ` · 峰值 ${formatHostResourcePercent(activePoint.mem_max_percent)}`
                        : ""}
                    </span>
                  </div>
                ) : showMem && activePoint.mem_max_percent > activePoint.mem_percent && (
                  <div className="ops-res-tooltip-row is-subtle">
                    <span className="ops-res-tooltip-label">内存峰值</span>
                    <span className="ops-res-tooltip-val mono">{formatHostResourcePercent(activePoint.mem_max_percent)}</span>
                  </div>
                )}
                {activePoint.commit_total_mib !== null && activePoint.commit_limit_mib !== null && (
                  <div className="ops-res-tooltip-row is-subtle">
                    <span className="ops-res-tooltip-label">提交内存</span>
                    <span className="ops-res-tooltip-val mono">
                      {formatMibToGib(activePoint.commit_total_mib)} / {formatMibToGib(activePoint.commit_limit_mib)} GiB
                    </span>
                  </div>
                )}
                {!showVms && activePoint.core_running_vms !== null && (
                  <div className="ops-res-tooltip-row is-subtle">
                    <span className="ops-res-tooltip-label">启动节点</span>
                    <span className="ops-res-tooltip-val mono">
                      {formatHostResourceTooltipVmText(activePoint, activeData?.bucket_seconds)}
                    </span>
                  </div>
                )}
                <div className="ops-res-tooltip-row is-subtle">
                  <span className="ops-res-tooltip-label">桶内样本</span>
                  <span className="ops-res-tooltip-val mono">{activePoint.sample_count} 次</span>
                </div>
              </div>
            )}
          </div>
        ) : null}
      </div>
    </section>
  );
}
