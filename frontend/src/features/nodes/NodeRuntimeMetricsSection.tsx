import React, { useState } from "react";
import { formatDuration } from "../../utils";
import type { RuntimeMetricsRange } from "../../types";
import { formatMetricCount, type NodeRuntimeMetricGroup } from "./logic";

const NODE_RUNTIME_METRICS_RANGES: Array<{ value: RuntimeMetricsRange; label: string }> = [
  { value: "day", label: "今天" },
  { value: "yesterday", label: "昨天" },
  { value: "7d", label: "七天" },
  { value: "month", label: "本月" },
  { value: "all", label: "全量" },
];

export function NodeRuntimeMetricsSection({
  groups,
  range,
  rangeLabel,
  loading,
  error,
  onRangeChange,
}: {
  groups: NodeRuntimeMetricGroup[];
  range: RuntimeMetricsRange;
  rangeLabel: string;
  loading: boolean;
  error: string;
  onRangeChange: (range: RuntimeMetricsRange) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <section className="node-runtime-metrics">
      <div className="node-runtime-toolbar">
        <div className="node-runtime-heading">
          <h3>平均运行时长</h3>
          <p className="tabular-nums mono">{rangeLabel || "—"}</p>
        </div>
        <div className="runtime-range-tabs node-runtime-range-tabs" role="group" aria-label="节点平均运行时长范围">
          {NODE_RUNTIME_METRICS_RANGES.map((item) => (
            <button
              className={range === item.value ? "active" : ""}
              type="button"
              key={item.value}
              aria-pressed={range === item.value}
              onClick={() => onRangeChange(item.value)}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>
      <div className="node-runtime-list structured tabular-nums">
        {loading && groups.length === 0 && <span className="node-runtime-empty">加载平均运行时长...</span>}
        {error && !loading && <span className="node-runtime-empty error">{error}</span>}
        {(expanded ? groups : groups.slice(0, 6)).map((group) => (
          <article className="node-runtime-row" key={`${group.plan_id}:${group.mode_id}:${group.cycle}:${group.nodeMetric.node_key}`}>
            <div className="node-runtime-row-header">
              <div className="node-runtime-row-title">
                <strong>{group.plan_name}</strong>
                <span>{group.mode_id} · 第 {group.cycle} 轮</span>
                <div className="runtime-tags">
                  <span>{group.priority}</span>
                  <span>{group.require_success ? "要求成功" : "不等成功"}</span>
                  <span>{group.death_minutes} 分钟</span>
                </div>
              </div>
              <div className="runtime-average">
                <span>成功均值</span>
                <strong>{group.nodeMetric.avg_success_seconds != null ? formatDuration(group.nodeMetric.avg_success_seconds) : "无"}</strong>
              </div>
            </div>
            <div className="runtime-stat-grid">
              <MetricChip label="日均成功" value={formatMetricCount(group.nodeMetric.avg_daily_success_count)} tone="success" />
              <MetricChip label="日均超时" value={formatMetricCount(group.nodeMetric.avg_daily_timeout_count)} tone="warning" />
              <MetricChip label="日均错误" value={formatMetricCount(group.nodeMetric.avg_daily_error_count)} tone="critical" />
              <MetricChip label="总成功" value={String(group.nodeMetric.success_count)} tone="success" />
              <MetricChip label="总超时" value={String(group.nodeMetric.timeout_count)} tone="warning" />
              <MetricChip label="总错误" value={String(group.nodeMetric.error_count)} tone="critical" />
            </div>
          </article>
        ))}
        {!loading && !error && groups.length === 0 && <span className="node-runtime-empty">暂无该节点的自动调度运行样本</span>}
      </div>
      {groups.length > 6 && (
        <div className="button-row">
          <button className="secondary-button compact-button" type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
            {expanded ? "收起" : `展开全部（共 ${groups.length} 组）`}
          </button>
        </div>
      )}
    </section>
  );
}

function MetricChip({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone: "success" | "warning" | "critical";
}) {
  const toneClass = {
    success: "runtime-stat success",
    warning: "runtime-stat warning",
    critical: "runtime-stat critical",
  }[tone];

  return (
    <span className={toneClass}>
      <em>{label}</em>
      <strong className="runtime-stat-value">{value}</strong>
    </span>
  );
}
