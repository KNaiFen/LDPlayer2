import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, RefreshCw, X } from "lucide-react";
import { isAbortError } from "../../api";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { fetchCoreResourceHistory } from "./api";
import {
  buildHostResourceSvgGeometry,
  computeHostResourceTooltipAlign,
  findNearestHostResourcePointIndex,
  formatHostResourceBucket,
  formatHostResourceError,
  formatHostResourceFullTime,
  formatHostResourcePercent,
  formatHostResourceRangeLabel,
  formatHostResourceVmCount,
  formatMibToGib,
  HOST_RESOURCE_DEFAULT_MAX_POINTS,
  HOST_RESOURCE_DEFAULT_PRESET,
  HOST_RESOURCE_MAIN_PRESETS,
  HOST_RESOURCE_MORE_PRESETS,
  HOST_RESOURCE_REFRESH_MS,
  isLatestRequest,
  shouldAutoRefreshHostResource,
  type HostResourceRangeSelection,
} from "./logic";
import type {
  HostResourceHistoryResponse,
  HostResourcePreset,
  OpsHealthResponse,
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
}: {
  health: OpsHealthResponse | null;
}) {
  const coreEntries = useMemo(
    () => Object.entries(health?.cores ?? {}).sort(([a], [b]) => a.localeCompare(b)),
    [health?.cores],
  );
  const coreIds = useMemo(() => coreEntries.map(([id]) => id), [coreEntries]);
  const [selectedCoreId, setSelectedCoreId] = useState<string>(() => coreIds[0] ?? "");

  useEffect(() => {
    if (coreIds.length === 0) {
      if (selectedCoreId) setSelectedCoreId("");
      return;
    }
    if (!selectedCoreId || !coreIds.includes(selectedCoreId)) {
      setSelectedCoreId(coreIds[0]);
    }
  }, [coreIds, selectedCoreId]);

  const selectedCore = selectedCoreId ? health?.cores?.[selectedCoreId] ?? null : null;
  const coreOnline = Boolean(selectedCore?.online);

  const [range, setRange] = useState<HostResourceRangeSelection>(DEFAULT_RANGE);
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
  const [chartWidth, setChartWidth] = useState(960);
  const [pageVisible, setPageVisible] = useState(() => (
    typeof document === "undefined" ? true : document.visibilityState === "visible"
  ));

  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);
  const reqIdRef = useRef(0);
  const moreWrapRef = useRef<HTMLDivElement | null>(null);
  const chartBoxRef = useRef<HTMLDivElement | null>(null);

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
  const chartHeight = chartWidth < 460 ? 200 : 232;
  const geometry = useMemo(() => {
    if (!activeData) return null;
    return buildHostResourceSvgGeometry(
      activeData.points,
      activeData.start_at,
      activeData.end_at,
      activeData.bucket_seconds,
      { width: chartWidth, height: chartHeight },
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
    setRange({ kind: "preset", preset });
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
    setRange({
      kind: "custom",
      startIso: new Date(startMs).toISOString(),
      endIso: new Date(endMs).toISOString(),
      startMs,
      endMs,
    });
  }

  function handlePointerUpdate(event: React.PointerEvent<SVGSVGElement>) {
    if (!geometry || geometry.sortedPoints.length === 0) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((event.clientX - rect.left) / rect.width) * geometry.width;
    const ratio = (svgX - geometry.margin.left) / geometry.plotWidth;
    const clampedRatio = Math.max(0, Math.min(1, ratio));
    const targetTs = geometry.domainStartTs + clampedRatio * geometry.spanSeconds;
    const nearest = findNearestHostResourcePointIndex(geometry.sortedPoints, targetTs);
    if (nearest !== null) {
      setHoveredIndex((current) => (current === nearest ? current : nearest));
    }
  }

  const activePoint = hoveredIndex !== null && geometry && hoveredIndex < geometry.sortedPoints.length
    ? geometry.sortedPoints[hoveredIndex]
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
                    setHoveredIndex(null);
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
          <span className="ops-res-kpi-sub mono">
            峰值 {formatHostResourceVmCount(summary?.peak_running_vms)}
          </span>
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
          </div>
        ) : geometry && hasPoints ? (
          <div className={`ops-res-svg-stage ${refreshing ? "is-refreshing" : ""}`.trim()}>
            <svg
              className="ops-res-svg"
              viewBox={`0 0 ${geometry.width} ${geometry.height}`}
              width="100%"
              height={geometry.height}
              role="img"
              aria-label={`${selectedCoreId} ${rangeLabel} 宿主机 CPU、内存占用与启动节点数趋势图`}
              onPointerMove={handlePointerUpdate}
              onPointerDown={handlePointerUpdate}
              onPointerLeave={() => setHoveredIndex(null)}
              onPointerCancel={() => setHoveredIndex(null)}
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

              {/* Running Nodes Line (Right Count Axis, No Area Wash) */}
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
                </g>
              )}
            </svg>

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
                      {formatHostResourceVmCount(activePoint.core_running_vms)}
                    </span>
                  </div>
                )}
                {showMem && activePoint.mem_max_percent > activePoint.mem_percent && (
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
                    <span className="ops-res-tooltip-val mono">{formatHostResourceVmCount(activePoint.core_running_vms)}</span>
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
