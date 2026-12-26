import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, AlertTriangle, ChevronDown, ChevronRight, RefreshCw, Square, X } from "lucide-react";
import { isAbortError } from "../../api";
import { fetchCoreMemoryRuns, runCoreMemoryProbe } from "./api";
import {
  filterMemoryProbeRows,
  formatMemoryDurationSec,
  formatMemoryInspectError,
  formatMemoryNumber,
  formatMemoryQuotaMb,
  formatMemoryRatePct,
  formatMemoryTrimFlag,
  formatOpsCompactTimestamp,
  isLatestRequest,
  MEMORY_PROBE_DURATION_SECONDS,
  MEMORY_RUN_DAY_OPTIONS,
  resolveMemoryProbeRatingMeta,
  summarizeMemoryProbeRatings,
  type MemoryProbeFilter,
} from "./logic";
import type {
  CoreMemoryProbeResponse,
  CoreMemoryRunsResponse,
  MemoryRunDays,
} from "./types";

const PROBE_FILTER_TABS: ReadonlyArray<{ id: MemoryProbeFilter; label: string }> = [
  { id: "all", label: "全部" },
  { id: "abnormal", label: "仅异常" },
  { id: "pilot", label: "仅试点号 (1–8, 12–19)" },
];

export function MemoryMonitorSection({
  coreId,
  coreOnline,
  refreshNonce = 0,
}: {
  coreId: string;
  coreOnline: boolean;
  refreshNonce?: number;
}) {
  const [days, setDays] = useState<MemoryRunDays>(7);
  const [runsData, setRunsData] = useState<CoreMemoryRunsResponse | null>(null);
  const [runsLoading, setRunsLoading] = useState(false);
  const [runsError, setRunsError] = useState("");

  const [probeData, setProbeData] = useState<CoreMemoryProbeResponse | null>(null);
  const [probeRunning, setProbeRunning] = useState(false);
  const [probeElapsedSec, setProbeElapsedSec] = useState(0);
  const [probeError, setProbeError] = useState("");
  const [probeNotice, setProbeNotice] = useState("");
  const [probeFilter, setProbeFilter] = useState<MemoryProbeFilter>("all");
  const [probeDetailsExpanded, setProbeDetailsExpanded] = useState(true);

  const mountedRef = useRef(true);
  const runsControllerRef = useRef<AbortController | null>(null);
  const runsReqIdRef = useRef(0);
  const probeControllerRef = useRef<AbortController | null>(null);
  const probeReqIdRef = useRef(0);
  const probeUserCancelledRef = useRef(false);
  const initialRefreshNonceRef = useRef(refreshNonce);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      runsControllerRef.current?.abort();
      probeControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!probeRunning) {
      setProbeElapsedSec(0);
      return undefined;
    }
    const startedAt = Date.now();
    const timer = window.setInterval(() => {
      if (mountedRef.current) {
        setProbeElapsedSec(Math.floor((Date.now() - startedAt) / 1000));
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [probeRunning]);

  const loadRuns = useCallback(async (targetCoreId: string, targetDays: MemoryRunDays) => {
    runsControllerRef.current?.abort();
    if (!targetCoreId) {
      setRunsData(null);
      setRunsError("");
      setRunsLoading(false);
      return;
    }
    const controller = new AbortController();
    runsControllerRef.current = controller;
    const reqId = ++runsReqIdRef.current;
    setRunsLoading(true);
    setRunsError("");
    try {
      const response = await fetchCoreMemoryRuns(targetCoreId, targetDays, controller.signal);
      if (!mountedRef.current || !isLatestRequest(reqId, runsReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      setRunsData(response);
      setRunsError("");
    } catch (err) {
      if (!mountedRef.current || !isLatestRequest(reqId, runsReqIdRef.current, controller.signal.aborted)) {
        return;
      }
      if (isAbortError(err)) return;
      setRunsError(formatMemoryInspectError(err, "runs"));
    } finally {
      if (mountedRef.current && reqId === runsReqIdRef.current) {
        setRunsLoading(false);
      }
    }
  }, []);

  const prevCoreIdRef = useRef<string>(coreId);

  useEffect(() => {
    if (prevCoreIdRef.current !== coreId) {
      prevCoreIdRef.current = coreId;
      probeControllerRef.current?.abort();
      probeControllerRef.current = null;
      probeReqIdRef.current += 1;
      probeUserCancelledRef.current = false;
      setProbeRunning(false);
      setProbeData(null);
      setProbeError("");
      setProbeNotice("");
      setProbeFilter("all");
      setProbeDetailsExpanded(true);
      setRunsData(null);
    }
    void loadRuns(coreId, days);
  }, [coreId, days, loadRuns]);

  useEffect(() => {
    if (refreshNonce === initialRefreshNonceRef.current) return;
    initialRefreshNonceRef.current = refreshNonce;
    if (coreId) void loadRuns(coreId, days);
  }, [coreId, days, loadRuns, refreshNonce]);

  async function startProbe() {
    if (!coreId || !coreOnline || probeRunning) return;
    probeControllerRef.current?.abort();
    const controller = new AbortController();
    probeControllerRef.current = controller;
    probeUserCancelledRef.current = false;
    const reqId = ++probeReqIdRef.current;
    setProbeRunning(true);
    setProbeError("");
    setProbeNotice("");
    try {
      const result = await runCoreMemoryProbe(
        coreId,
        { duration_seconds: MEMORY_PROBE_DURATION_SECONDS },
        controller.signal,
      );
      if (!mountedRef.current || reqId !== probeReqIdRef.current) return;
      setProbeData(result);
      setProbeDetailsExpanded(true);
      setProbeError("");
    } catch (err) {
      if (!mountedRef.current || reqId !== probeReqIdRef.current) return;
      if (isAbortError(err) || probeUserCancelledRef.current) {
        setProbeNotice("已取消本次实时压力体检。");
      } else {
        setProbeError(formatMemoryInspectError(err, "probe"));
      }
    } finally {
      if (mountedRef.current && reqId === probeReqIdRef.current) {
        probeControllerRef.current = null;
        setProbeRunning(false);
      }
    }
  }

  function cancelProbe() {
    if (!probeRunning) return;
    probeUserCancelledRef.current = true;
    probeControllerRef.current?.abort();
  }

  const groups = runsData?.groups ?? [];
  const probeItems = probeData?.items ?? [];
  const probeCounts = useMemo(() => summarizeMemoryProbeRatings(probeItems), [probeItems]);
  const filteredProbeItems = useMemo(
    () => filterMemoryProbeRows(probeItems, probeFilter),
    [probeFilter, probeItems],
  );

  function filterCount(tabId: MemoryProbeFilter): number {
    if (tabId === "abnormal") return probeCounts.abnormal;
    if (tabId === "pilot") return probeCounts.pilot;
    return probeItems.length;
  }

  return (
    <>
      {/* Upper Section: One-Click 10s Live Memory Pressure Probe */}
      <section className="ops-section ops-opt-section ops-mem-section" aria-labelledby="ops-mem-probe-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-mem-probe-heading" className="ops-opt-heading">实时压力体检</h3>
            {probeData && (
              <span className="ops-cursor-hint mono tabular-nums">
                采集于 {formatOpsCompactTimestamp(probeData.probed_at)} · 窗口 {probeData.duration_seconds}s · 共 {probeData.node_count} 台
                （正常 {probeCounts.healthy} / 偏紧 {probeCounts.warning} / 异常 {probeCounts.critical}）
              </span>
            )}
          </div>
          <div className="ops-opt-actions">
            {probeData && !probeRunning && (
              <button
                className="ops-collapse-toggle-btn"
                type="button"
                aria-expanded={probeDetailsExpanded}
                onClick={() => setProbeDetailsExpanded((open) => !open)}
              >
                {probeDetailsExpanded ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                <span>{probeDetailsExpanded ? `收起体检明细 (${probeItems.length})` : `展开体检明细 (${probeItems.length})`}</span>
              </button>
            )}
            {probeRunning ? (
              <>
                <span className="ops-mem-probing-status mono tabular-nums" role="status">
                  <span className="sq orange is-pulsing" aria-hidden="true" />
                  <span>正在采样增量… {probeElapsedSec}s</span>
                </span>
                <button
                  className="danger-button ops-compact-btn"
                  type="button"
                  onClick={cancelProbe}
                >
                  <Square size={12} aria-hidden="true" />
                  <span>取消体检</span>
                </button>
              </>
            ) : (
              <button
                className="primary-button ops-compact-btn"
                type="button"
                disabled={!coreOnline || !coreId}
                title={!coreOnline ? "Core 离线，无法执行实时压力体检" : "采集 10 秒 /proc 与 dmesg LMK 增量"}
                onClick={() => void startProbe()}
              >
                <Activity size={13} aria-hidden="true" />
                <span>开始 10 秒体检</span>
              </button>
            )}
          </div>
        </div>

        {probeNotice && (
          <div className="ops-notice is-info ops-mem-notice" role="status">
            <span>{probeNotice}</span>
            <button
              className="ops-notice-dismiss"
              type="button"
              title="关闭提示"
              aria-label="关闭提示"
              onClick={() => setProbeNotice("")}
            >
              <X size={14} aria-hidden="true" />
            </button>
          </div>
        )}

        {probeError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{probeError}</span>
          </div>
        )}

        {probeData && probeDetailsExpanded && (
          <div className="ops-mem-filter-bar">
            <div className="ops-cg-filter-tabs" role="tablist" aria-label="体检结果筛选">
              {PROBE_FILTER_TABS.map((tab) => {
                const active = probeFilter === tab.id;
                const count = filterCount(tab.id);
                const hasAlert = tab.id === "abnormal" && count > 0;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={`ops-cg-filter-tab ${active ? "active" : ""} ${hasAlert ? "has-alert" : ""}`.trim()}
                    onClick={() => setProbeFilter(tab.id)}
                  >
                    <span>{tab.label}</span>
                    <em className="tabular-nums">{count}</em>
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {probeRunning && !probeData ? (
          <div className="ops-skeleton-rows" aria-label="正在执行 10 秒实时压力体检">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : !probeData ? (
          <div className="ops-group-empty">
            {coreOnline
              ? "点击「开始 10 秒体检」采集当前在线实例的 /proc 压力增量与 dmesg LMK 杀进程计数。"
              : "Core 当前离线，上线后可执行实时压力体检。"}
          </div>
        ) : !probeDetailsExpanded ? null : filteredProbeItems.length === 0 ? (
          <div className="ops-group-empty">当前筛选条件下无匹配实例。</div>
        ) : (
          <div className="ops-mem-table ops-mem-probe-table tabular-nums" role="table" aria-label="10 秒实时压力体检明细表">
            <div className="ops-mem-head is-probe" role="row">
              <span role="columnheader">节点</span>
              <span role="columnheader" className="is-num">配额</span>
              <span role="columnheader" className="is-num">MemAvail / LowFree</span>
              <span role="columnheader" className="is-num">宿主 CPU% / WS</span>
              <span role="columnheader" className="is-num">dMajFault</span>
              <span role="columnheader" className="is-num">dAllocStall</span>
              <span role="columnheader" className="is-num">dDirectScan</span>
              <span role="columnheader" className="is-num">dKswapdScan</span>
              <span role="columnheader" className="is-num">dRefault</span>
              <span role="columnheader" className="is-num">LMK</span>
              <span role="columnheader" className="is-right">评级</span>
            </div>
            {filteredProbeItems.map((row) => {
              const ratingMeta = resolveMemoryProbeRatingMeta(row.rating);
              const lmkHot = typeof row.lmk_kills === "number" && row.lmk_kills > 0;
              const stallHot = typeof row.d_alloc_stall === "number" && row.d_alloc_stall > 0;
              return (
                <div className={`ops-mem-row is-probe ${row.error ? "has-error" : ""}`.trim()} role="row" key={row.node_id}>
                  <span className="ops-mem-cell ops-mem-primary mono" role="cell" data-label="节点">
                    #{String(row.node_id).padStart(2, "0")}
                  </span>
                  {row.error ? (
                    <span className="ops-mem-cell ops-mem-error-span" role="cell" data-label="错误">
                      {row.error}
                    </span>
                  ) : (
                    <>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="配额">
                        {formatMemoryQuotaMb(row.ram_size_mb)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="MemAvail/LowFree">
                        {formatMemoryNumber(row.mem_avail_mb, 0)} / {formatMemoryNumber(row.low_free_mb, 0)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="CPU%/WS">
                        {formatMemoryNumber(row.host_cpu_pct, 1)}% / {formatMemoryNumber(row.host_ws_mb, 0)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="dMajFault">
                        {formatMemoryNumber(row.d_maj_fault, 0)}
                      </span>
                      <span className={`ops-mem-cell is-num mono ${stallHot ? "is-warn-num" : ""}`.trim()} role="cell" data-label="dAllocStall">
                        {formatMemoryNumber(row.d_alloc_stall, 0)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="dDirectScan">
                        {formatMemoryNumber(row.d_direct_scan, 0)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="dKswapdScan">
                        {formatMemoryNumber(row.d_kswapd_scan, 0)}
                      </span>
                      <span className="ops-mem-cell is-num mono" role="cell" data-label="dRefault">
                        {formatMemoryNumber(row.d_refault, 0)}
                      </span>
                      <span className={`ops-mem-cell is-num mono ops-mem-lmk-cell ${lmkHot ? "is-critical-num" : ""}`.trim()} role="cell" data-label="LMK">
                        {row.dmesg_wrapped && (
                          <span className="ops-mem-wrapped-badge" title="dmesg 日志环已覆盖，LMK 增量可能不完整">
                            环回
                          </span>
                        )}
                        <span>{formatMemoryNumber(row.lmk_kills, 0)}</span>
                      </span>
                    </>
                  )}
                  <span className="ops-mem-cell is-right" role="cell" data-label="评级">
                    <span className={`ops-state-chip ${ratingMeta.className}`}>
                      <span className={`sq ${ratingMeta.squareTone}`} aria-hidden="true" />
                      <span>{ratingMeta.label}</span>
                    </span>
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Lower Section: Historical RAMSize Group Comparison Table */}
      <section className="ops-section ops-opt-section ops-mem-section" aria-labelledby="ops-mem-heading">
        <div className="ops-section-header">
          <div className="ops-logs-title-group">
            <h3 id="ops-mem-heading" className="ops-opt-heading">内存压力与配额对比</h3>
            {runsData && (
              <span className="ops-cursor-hint tabular-nums">
                近 {runsData.days} 天 · {runsData.total_runs} 条运行样本
              </span>
            )}
          </div>
          <div className="ops-opt-actions ops-mem-header-actions">
            <div className="ops-mem-day-tabs" role="group" aria-label="统计天数范围">
              {MEMORY_RUN_DAY_OPTIONS.map((optionDays) => {
                const active = days === optionDays;
                return (
                  <button
                    key={optionDays}
                    type="button"
                    aria-pressed={active}
                    className={`ops-mem-day-btn ${active ? "active" : ""}`.trim()}
                    onClick={() => setDays(optionDays)}
                  >
                    {optionDays} 天
                  </button>
                );
              })}
            </div>
            <button
              className={`secondary-button ops-compact-btn ${runsLoading ? "is-refreshing" : ""}`.trim()}
              type="button"
              disabled={runsLoading || !coreId}
              onClick={() => void loadRuns(coreId, days)}
            >
              <RefreshCw size={13} aria-hidden="true" />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {runsError && (
          <div className="ops-inline-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{runsError}</span>
            <button
              className="secondary-button ops-inline-retry"
              type="button"
              onClick={() => void loadRuns(coreId, days)}
            >
              重试
            </button>
          </div>
        )}

        {runsLoading && !runsData ? (
          <div className="ops-skeleton-rows" aria-label="正在加载内存运行分组统计">
            <div className="ops-skeleton-line" />
            <div className="ops-skeleton-line" />
          </div>
        ) : !runsError && groups.length === 0 ? (
          <div className="ops-group-empty">近 {days} 天暂无按配额分组的内存运行样本。</div>
        ) : groups.length > 0 ? (
          <div className="ops-mem-table ops-mem-groups-table tabular-nums" role="table" aria-label="按 RAM 配额分组的历史内存对照表">
            <div className="ops-mem-head is-groups" role="row">
              <span role="columnheader">RAM 配额</span>
              <span role="columnheader">ROOT 轻量化</span>
              <span role="columnheader">计划</span>
              <span role="columnheader" className="is-num">样本数</span>
              <span role="columnheader" className="is-num">物理页均值 / P95 / 峰值 (MiB)</span>
              <span role="columnheader" className="is-num">均时长</span>
              <span role="columnheader" className="is-num">成功率</span>
              <span role="columnheader" className="is-num">超时率</span>
              <span role="columnheader" className="is-num">均预警</span>
              <span role="columnheader" className="is-num">LMK 次数</span>
            </div>
            {groups.map((group, index) => {
              const hasTimeout = typeof group.timeout_rate === "number" && group.timeout_rate > 0;
              const hasLmk = group.lmk_kill_total > 0;
              const trimClass = group.memory_trim_applied === true
                ? "is-succeeded"
                : group.memory_trim_applied === false
                  ? "is-stopped"
                  : "is-degraded";
              const trimTone = group.memory_trim_applied === true
                ? "green"
                : group.memory_trim_applied === false
                  ? "gray"
                  : "yellow";
              return (
                <div
                  className="ops-mem-row is-groups"
                  role="row"
                  key={`${group.ram_size_mb ?? "na"}:${String(group.memory_trim_applied)}:${group.plan_id ?? "na"}:${index}`}
                >
                  <span className="ops-mem-cell ops-mem-primary mono" role="cell" data-label="RAM 配额">
                    {formatMemoryQuotaMb(group.ram_size_mb)}
                  </span>
                  <span className="ops-mem-cell" role="cell" data-label="ROOT 轻量化">
                    <span className={`ops-state-chip ${trimClass}`}>
                      <span className={`sq ${trimTone}`} aria-hidden="true" />
                      <span>{formatMemoryTrimFlag(group.memory_trim_applied)}</span>
                    </span>
                  </span>
                  <span className="ops-mem-cell mono ops-mem-ellipsis" role="cell" data-label="计划" title={group.plan_id ?? undefined}>
                    {group.plan_id ?? "—"}
                  </span>
                  <span className="ops-mem-cell is-num mono" role="cell" data-label="样本数">
                    {group.sample_count}
                  </span>
                  <span className="ops-mem-cell is-num mono" role="cell" data-label="物理页 (MiB)">
                    {formatMemoryNumber(group.avg_guest_phys_peak_mib, 0)}
                    {" / "}
                    {formatMemoryNumber(group.p95_guest_phys_peak_mib, 0)}
                    {" / "}
                    <strong>{formatMemoryNumber(group.max_guest_phys_peak_mib, 0)}</strong>
                  </span>
                  <span className="ops-mem-cell is-num mono" role="cell" data-label="均时长">
                    {formatMemoryDurationSec(group.avg_vbox_duration_sec)}
                  </span>
                  <span className="ops-mem-cell is-num mono" role="cell" data-label="成功率">
                    {formatMemoryRatePct(group.success_rate)}
                  </span>
                  <span className={`ops-mem-cell is-num mono ${hasTimeout ? "is-warn-num" : ""}`.trim()} role="cell" data-label="超时率">
                    {formatMemoryRatePct(group.timeout_rate)}
                  </span>
                  <span className="ops-mem-cell is-num mono" role="cell" data-label="均预警">
                    {formatMemoryNumber(group.avg_pressure_warn_count, 2)}
                  </span>
                  <span className={`ops-mem-cell is-num mono ${hasLmk ? "is-critical-num" : ""}`.trim()} role="cell" data-label="LMK 次数">
                    {group.lmk_kill_total}
                  </span>
                </div>
              );
            })}
          </div>
        ) : null}
      </section>
    </>
  );
}
