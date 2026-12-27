import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { fetchProxyLineMetrics } from "../../api";
import type { ProxyLineMetricsResponse } from "../../types";
import {
  clampLineMetricsDays,
  formatBindingErrorMessage,
  formatIncidentsPerNode,
  formatLineMetricName,
  PROXY_LINE_METRICS_DAY_PRESETS,
  sortProxyLineMetrics,
  type ProxyLineMetricsSortKey,
} from "./logic";

const SORT_OPTIONS: ReadonlyArray<{ key: ProxyLineMetricsSortKey; label: string }> = [
  { key: "total", label: "合计异常" },
  { key: "timeout", label: "超时次数" },
  { key: "stuck_reboot", label: "卡死重启" },
  { key: "per_node", label: "单节点均摊" },
];

export function ProxyLineMetricsSection({
  coreId,
  privacyMode,
  syncKey,
}: {
  coreId: string;
  privacyMode: boolean;
  syncKey: number;
}) {
  const [days, setDays] = useState(7);
  const [customDaysInput, setCustomDaysInput] = useState("7");
  const [customDaysError, setCustomDaysError] = useState("");
  const [sortKey, setSortKey] = useState<ProxyLineMetricsSortKey>("total");
  const [metrics, setMetrics] = useState<ProxyLineMetricsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorObj, setErrorObj] = useState<unknown>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const requestIdRef = useRef(0);
  const inFlightRef = useRef<{ coreId: string; days: number; controller: AbortController } | null>(null);
  const prevTargetRef = useRef<{ coreId: string; days: number; reloadNonce: number } | null>(null);

  useEffect(() => () => {
    inFlightRef.current?.controller.abort();
    inFlightRef.current = null;
  }, []);

  useEffect(() => {
    const prevTarget = prevTargetRef.current;
    const targetChanged = !prevTarget
      || prevTarget.coreId !== coreId
      || prevTarget.days !== days
      || prevTarget.reloadNonce !== reloadNonce;
    prevTargetRef.current = { coreId, days, reloadNonce };

    if (!targetChanged && inFlightRef.current && inFlightRef.current.coreId === coreId && inFlightRef.current.days === days) {
      return;
    }

    if (prevTarget && prevTarget.coreId !== coreId) {
      setMetrics(null);
    }

    inFlightRef.current?.controller.abort();
    const controller = new AbortController();
    inFlightRef.current = { coreId, days, controller };
    const requestId = ++requestIdRef.current;
    setLoading(true);
    setErrorObj(null);

    void fetchProxyLineMetrics(coreId, days, controller.signal)
      .then((res) => {
        if (controller.signal.aborted || requestId !== requestIdRef.current) return;
        setMetrics(res);
      })
      .catch((err) => {
        if (controller.signal.aborted || requestId !== requestIdRef.current) return;
        setErrorObj(err);
      })
      .finally(() => {
        if (inFlightRef.current?.controller === controller) {
          inFlightRef.current = null;
        }
        if (!controller.signal.aborted && requestId === requestIdRef.current) {
          setLoading(false);
        }
      });
  }, [coreId, days, reloadNonce, syncKey]);

  function selectDays(nextDays: number) {
    const bounded = clampLineMetricsDays(nextDays);
    setCustomDaysError("");
    setCustomDaysInput(String(bounded));
    if (bounded === days) {
      setReloadNonce((n) => n + 1);
    } else {
      setDays(bounded);
    }
  }

  function applyCustomDays(event: React.FormEvent) {
    event.preventDefault();
    const parsed = Number(customDaysInput.trim());
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > 90) {
      setCustomDaysError("请输入 1–90 之间的整数天数");
      return;
    }
    selectDays(parsed);
  }

  const matchedMetrics = metrics && metrics.core_id === coreId && metrics.days === days ? metrics : null;
  const error = errorObj ? formatBindingErrorMessage(errorObj, privacyMode) : "";
  const sortedLines = matchedMetrics ? sortProxyLineMetrics(matchedMetrics.lines, sortKey) : [];

  return (
    <section className="proxy-section" aria-label="线路稳定性统计">
      <div className="proxy-section-header">
        <div className="proxy-section-title">
          <h2>线路稳定性统计</h2>
          <span className="mono tabular-nums">
            近 {days} 日{matchedMetrics ? ` · ${sortedLines.length} 条记录` : ""}
          </span>
        </div>
        <div className="proxy-line-metrics-controls">
          <div className="proxy-day-presets" role="group" aria-label="统计天数窗口">
            {PROXY_LINE_METRICS_DAY_PRESETS.map((preset) => (
              <button
                key={preset}
                type="button"
                className={days === preset ? "active" : ""}
                aria-pressed={days === preset}
                onClick={() => selectDays(preset)}
              >
                {preset}日
              </button>
            ))}
          </div>
          <form className="proxy-day-custom-form" onSubmit={applyCustomDays}>
            <label className="proxy-day-custom-label">
              <span className="mono">自定义</span>
              <input
                type="number"
                min={1}
                max={90}
                step={1}
                aria-label="自定义统计天数（1-90天）"
                value={customDaysInput}
                onChange={(event) => {
                  setCustomDaysInput(event.target.value);
                  if (customDaysError) setCustomDaysError("");
                }}
              />
              <span className="mono">天</span>
            </label>
            <button className="secondary-button proxy-day-apply-btn" type="submit">
              应用
            </button>
          </form>
        </div>
      </div>

      {customDaysError && (
        <div className="proxy-v2-inline-error" role="alert">{customDaysError}</div>
      )}

      <div className="proxy-line-sort-bar" role="tablist" aria-label="线路稳定性排序">
        {SORT_OPTIONS.map((option) => (
          <button
            key={option.key}
            type="button"
            role="tab"
            aria-selected={sortKey === option.key}
            className={sortKey === option.key ? "active" : ""}
            onClick={() => setSortKey(option.key)}
          >
            {option.label}
          </button>
        ))}
      </div>

      {loading && !matchedMetrics ? (
        <div className="loading-state" role="status">正在加载近 {days} 日线路稳定性统计...</div>
      ) : error && !matchedMetrics ? (
        <div className="proxy-line-metrics-error" role="alert">
          <div className="proxy-line-metrics-error-msg">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{error}</span>
          </div>
          <button
            className="secondary-button"
            type="button"
            onClick={() => setReloadNonce((n) => n + 1)}
          >
            <RefreshCw size={14} aria-hidden="true" /> 重试
          </button>
        </div>
      ) : sortedLines.length === 0 ? (
        <div className="proxy-section-empty">
          最近 {days} 日内暂无已确认超时或卡死检测重启记录。
        </div>
      ) : (
        <div className="proxy-line-metrics-table">
          <div className="proxy-line-metrics-head mono" aria-hidden="true">
            <span>线路</span>
            <span>超时次数</span>
            <span>卡死重启</span>
            <span>合计异常</span>
            <span>受影响 / 绑定节点</span>
            <span>单节点均摊</span>
          </div>
          {sortedLines.map((line) => {
            const label = formatLineMetricName(line, privacyMode);
            const hasIncidents = line.total_incidents > 0;
            const unavailableCount = line.unavailable_incident_count ?? 0;
            return (
              <article
                className={`proxy-line-metric-row ${hasIncidents ? "has-incidents" : ""}`.trim()}
                key={line.active_egress_id || "__unknown__"}
              >
                <div className="proxy-line-metric-cell proxy-line-metric-name">
                  <div className="proxy-line-name-wrap">
                    <strong>{label}</strong>
                    {line.is_unknown && <span className="proxy-type-tag mono">未确认</span>}
                  </div>
                  {(!line.is_unknown || unavailableCount > 0) && (
                    <div className="proxy-line-subline mono tabular-nums">
                      {!line.is_unknown && (
                        <span className="proxy-egress-sub">{line.active_egress_id}</span>
                      )}
                      {unavailableCount > 0 && (
                        <span className="proxy-line-unavailable-note">
                          含主线不可用 {unavailableCount} 次
                        </span>
                      )}
                    </div>
                  )}
                </div>

                <div className="proxy-line-metric-cell tabular-nums">
                  <span className="proxy-mobile-label">超时次数</span>
                  <span className="mono">{line.timeout_count}</span>
                </div>

                <div className="proxy-line-metric-cell tabular-nums">
                  <span className="proxy-mobile-label">卡死重启</span>
                  <span className="mono">{line.stuck_reboot_count}</span>
                </div>

                <div className="proxy-line-metric-cell tabular-nums">
                  <span className="proxy-mobile-label">合计异常</span>
                  <strong className={`mono ${hasIncidents ? "is-accent" : ""}`.trim()}>
                    {line.total_incidents}
                  </strong>
                </div>

                <div className="proxy-line-metric-cell tabular-nums">
                  <span className="proxy-mobile-label">受影响 / 绑定节点</span>
                  <span className="mono">{line.affected_node_count} / {line.bound_node_count}</span>
                </div>

                <div className="proxy-line-metric-cell tabular-nums">
                  <span className="proxy-mobile-label">单节点均摊</span>
                  <span className="mono">{formatIncidentsPerNode(line.incidents_per_bound_node)}</span>
                </div>
              </article>
            );
          })}
        </div>
      )}

      <div className="proxy-line-metrics-footnote mono">
        仅计已确认真实超时与卡死检测重启；固定主线不可用期间归因至对应主线{loading && matchedMetrics ? " · 更新中" : ""}
      </div>
    </section>
  );
}
