import React, { useState } from "react";
import { X } from "lucide-react";
import type { RuntimeMetricsGroup, RuntimeMetricsRange, RuntimeMetricsResponse } from "../../types";
import { formatDuration } from "../../utils";
import { ModalShell } from "../shared/ui";
import { runtimeMetricsMatchesRange } from "./logic";

const RUNTIME_METRICS_RANGES: Array<{ value: RuntimeMetricsRange; label: string }> = [
  { value: "day", label: "今天" },
  { value: "yesterday", label: "昨天" },
  { value: "7d", label: "七天" },
  { value: "month", label: "本月" },
  { value: "all", label: "全量" },
];

export function RuntimeMetricsPanel({
  metrics,
  range,
  onRangeChange,
}: {
  metrics: RuntimeMetricsResponse | null;
  range: RuntimeMetricsRange;
  onRangeChange: (range: RuntimeMetricsRange) => void;
}) {
  const matchedMetrics = runtimeMetricsMatchesRange(metrics, range) ? metrics : null;
  const isRangeSwitching = Boolean(metrics && !matchedMetrics);
  const groups = matchedMetrics?.groups ?? [];
  const ranked = groups.filter((group) => group.require_success).sort((left, right) => (
    (right.avg_daily_error_count + right.avg_daily_timeout_count) - (left.avg_daily_error_count + left.avg_daily_timeout_count)
      || (right.avg_success_seconds ?? 0) - (left.avg_success_seconds ?? 0)
      || right.success_count - left.success_count
  ));
  const top = ranked[0] ?? null;
  const summary = matchedMetrics?.summary ?? null;
  const hasAnySamples = Boolean(
    summary && (summary.success_count > 0 || summary.timeout_count > 0 || summary.error_count > 0 || ranked.length > 0),
  );
  const [expandedRuntimeMetricsOpen, setExpandedRuntimeMetricsOpen] = useState(false);
  const rangeLabel = matchedMetrics
    ? `${matchedMetrics.start_day ?? "开始"} / ${matchedMetrics.end_day ?? "当前"}`
    : isRangeSwitching
      ? "加载中…"
      : "暂无数据";

  return (
    <>
      <section className="runtime-metrics-section">
        <div className="section-header">
          <div className="section-heading-stack">
            <span className="section-kicker mono">RUNTIME METRICS</span>
            <div className="section-title-row">
              <h2>平均运行时长</h2>
              <span className="section-subtle-date mono">{rangeLabel}</span>
            </div>
          </div>

          <div className="runtime-header-actions">
            <div className="runtime-range-tabs" role="group" aria-label="平均运行时长范围">
              {RUNTIME_METRICS_RANGES.map((item) => (
                <button
                  className={range === item.value ? "active" : ""}
                  type="button"
                  key={item.value}
                  onClick={() => onRangeChange(item.value)}
                >
                  {item.label}
                </button>
              ))}
            </div>
            {matchedMetrics && (
              <button className="inline-link-button" type="button" onClick={() => setExpandedRuntimeMetricsOpen(true)}>
                详情 →
              </button>
            )}
          </div>
        </div>

        {hasAnySamples && summary ? (
          <>
            <div className="runtime-hero-summary">
              <div className="runtime-hero-lead">
                <span className="mono">成功平均</span>
                <strong className="mono">{top?.avg_success_seconds != null ? formatDuration(top.avg_success_seconds) : "—"}</strong>
                <em>{top ? `${top.plan_name} · ${top.mode_id} 第 ${top.cycle} 轮` : "暂无成功时长样本"}</em>
              </div>
              <div className="runtime-hero-stats mono">
                <div className="runtime-stat-col">
                  <em>日均成功</em>
                  <strong>{formatMetricCount(summary.avg_daily_success_count)}</strong>
                </div>
                <div className="runtime-stat-col">
                  <em>日均超时</em>
                  <strong>{formatMetricCount(summary.avg_daily_timeout_count)}</strong>
                </div>
                <div className="runtime-stat-col">
                  <em>日均错误</em>
                  <strong>{formatMetricCount(summary.avg_daily_error_count)}</strong>
                </div>
              </div>
            </div>

            <div className="runtime-cycle-list">
              {ranked.slice(0, 4).map((group) => (
                <RuntimeCycleRow group={group} key={`${group.plan_id}:${group.mode_id}:${group.cycle}`} />
              ))}
            </div>
          </>
        ) : (
          <div className="section-empty-inline">
            {isRangeSwitching ? "正在加载该区间运行样本…" : "当前区间暂无成功运行样本"}
          </div>
        )}

        <small className="runtime-panel-footer mono">
          {summary
            ? `总计 成功 ${summary.success_count} · 超时 ${summary.timeout_count} · 错误 ${summary.error_count} · 样本 ${summary.sample_days} 日`
            : (isRangeSwitching ? "切换统计区间中…" : "暂无统计汇总")}
        </small>
      </section>

      {expandedRuntimeMetricsOpen && matchedMetrics && (
        <RuntimeMetricsModal metrics={matchedMetrics} groups={ranked} onClose={() => setExpandedRuntimeMetricsOpen(false)} />
      )}
    </>
  );
}

function RuntimeCycleRow({ group }: { group: RuntimeMetricsGroup }) {
  return (
    <div className="runtime-cycle-row">
      <strong className="runtime-cycle-name" title={`${group.plan_name} · ${group.mode_id} 第 ${group.cycle} 轮`}>
        {group.plan_name} · {group.mode_id} 第 {group.cycle} 轮
      </strong>
      <span className="runtime-cycle-avg mono">
        {group.avg_success_seconds != null ? formatDuration(group.avg_success_seconds) : "无均值"}
      </span>
      <div className="runtime-cycle-counts mono">
        <span>成功 {formatMetricCount(group.avg_daily_success_count)}</span>
        <span>超时 {formatMetricCount(group.avg_daily_timeout_count)}</span>
        <span>错误 {formatMetricCount(group.avg_daily_error_count)}</span>
        <span className="total">总 {group.success_count}/{group.timeout_count}/{group.error_count}</span>
      </div>
    </div>
  );
}

function RuntimeMetricsModal({
  metrics,
  groups,
  onClose,
}: {
  metrics: RuntimeMetricsResponse;
  groups: RuntimeMetricsGroup[];
  onClose: () => void;
}) {
  return (
    <ModalShell className="runtime-metrics-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>平均运行时长详情</h2>
          <p className="mono">{metrics.start_day ?? "开始"} / {metrics.end_day ?? "当前"} · 样本 {metrics.summary.sample_days} 日</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}><X size={16} /></button>
      </div>
      <div className="dashboard-runtime-stats modal-runtime-stats">
        <span className="dashboard-runtime-stat success">
          <em>日均成功</em>
          <strong className="mono">{formatMetricCount(metrics.summary.avg_daily_success_count)}</strong>
        </span>
        <span className="dashboard-runtime-stat warning">
          <em>日均超时</em>
          <strong className="mono">{formatMetricCount(metrics.summary.avg_daily_timeout_count)}</strong>
        </span>
        <span className="dashboard-runtime-stat critical">
          <em>日均错误</em>
          <strong className="mono">{formatMetricCount(metrics.summary.avg_daily_error_count)}</strong>
        </span>
      </div>
      <div className="runtime-dashboard-modal-list">
        {groups.map((group) => (
          <div className="dashboard-runtime-row" key={`${group.plan_id}:${group.mode_id}:${group.cycle}`}>
            <div className="dashboard-runtime-row-head">
              <strong>{group.plan_name} · {group.mode_id} 第 {group.cycle} 轮</strong>
              <span className="mono">{group.avg_success_seconds != null ? formatDuration(group.avg_success_seconds) : "无均值"}</span>
            </div>
            <div className="dashboard-runtime-row-stats mono">
              <span><em>成功</em><strong>{formatMetricCount(group.avg_daily_success_count)}</strong></span>
              <span className="warning"><em>超时</em><strong>{formatMetricCount(group.avg_daily_timeout_count)}</strong></span>
              <span className="critical"><em>错误</em><strong>{formatMetricCount(group.avg_daily_error_count)}</strong></span>
              <span><em>总计</em><strong>{group.success_count}/{group.timeout_count}/{group.error_count}</strong></span>
            </div>
          </div>
        ))}
        {groups.length === 0 && <span className="runtime-dashboard-empty">暂无要求成功的自动调度运行样本</span>}
      </div>
    </ModalShell>
  );
}

function formatMetricCount(value: number): string {
  if (!Number.isFinite(value)) return "0";
  const rounded = Math.round(value * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return rounded.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}
