import React, { useState } from "react";
import { X } from "lucide-react";
import type { NodePreviewHealth, PreviewHealthResponse } from "../../types";
import { formatDateTime } from "../../utils";
import { previewHealthNeedsAttention, previewHealthText, previewHealthTone } from "../shared/previewHealth";
import { ModalShell } from "../shared/ui";

export function PreviewHealthPanel({ health }: { health: PreviewHealthResponse | null }) {
  const nodes = health?.nodes ?? [];
  const worker = health?.worker ?? null;
  const [expandedPreviewHealthOpen, setExpandedPreviewHealthOpen] = useState(false);
  const freshCount = nodes.filter((item) => item.state === "fresh").length;
  const unhealthy = nodes.filter((item) => previewHealthNeedsAttention(item.state));
  const healthSqClass = worker?.last_error ? "orange" : worker?.running ? "green" : "gray";
  const workerStatusText = worker?.paused
    ? "直播中暂停"
    : worker?.running
      ? "运行中"
      : worker
        ? "未运行"
        : "等待状态";
  const workerStatusClass = worker?.last_error
    ? "critical"
    : worker?.running && !worker?.paused
      ? "running"
      : "idle";

  return (
    <>
      <div className="pulse-preview-section">
        <div className="section-header">
          <div className="section-title-row">
            <span className={`sq ${healthSqClass}`} aria-hidden="true" />
            <h2>预览链路</h2>
            <span className={`pulse-worker-status mono ${workerStatusClass}`}>
              {workerStatusText}
            </span>
          </div>
          {health && (
            <button className="inline-link-button" type="button" onClick={() => setExpandedPreviewHealthOpen(true)}>
              预览详情
            </button>
          )}
        </div>

        <p className="pulse-preview-metrics mono">
          {nodes.length > 0 || worker
            ? `刷新正常 ${freshCount} · 需关注 ${unhealthy.length} · 总计 ${nodes.length}`
            : "暂无预览数据"}
        </p>

        {worker?.last_error && (
          <p className="pulse-worker-error mono" title={worker.last_error}>
            {worker.last_error}
          </p>
        )}
      </div>

      {expandedPreviewHealthOpen && health && (
        <PreviewHealthModal health={health} onClose={() => setExpandedPreviewHealthOpen(false)} />
      )}
    </>
  );
}

function PreviewHealthRow({ item, detailed = false }: { item: NodePreviewHealth; detailed?: boolean }) {
  const tone = previewHealthTone(item.state);
  const activityTime = item.last_success_at ?? item.last_request_at ?? item.last_error_at ?? item.latest_file_mtime;

  return (
    <div className={`preview-health-row ${tone}`}>
      <div className="preview-health-row-head">
        <strong className="mono">{item.node_key}</strong>
        <span className={`preview-health-state mono ${tone}`}>{previewHealthText(item.state)}</span>
      </div>
      <p className="preview-health-reason">{item.reason}</p>
      {detailed && (
        <div className="preview-health-row-meta mono">
          <span><em>节点</em><strong>{item.name}</strong></span>
          <span><em>最近活动</em><strong>{formatDateTime(activityTime)}</strong></span>
          <span><em>文件大小</em><strong>{item.last_size ? `${Math.round(item.last_size / 1024)} KB` : "无"}</strong></span>
          <span><em>最近有效图</em><strong>{formatDateTime(item.latest_captured_at ?? item.latest_file_mtime)}</strong></span>
          <span><em>连续失败</em><strong>{item.consecutive_failures ?? 0}</strong></span>
          {item.last_error_code && <span><em>原因</em><strong>{item.last_error_code}</strong></span>}
          {item.next_retry_at && <span><em>最早重试</em><strong>{formatDateTime(item.next_retry_at)}</strong></span>}
        </div>
      )}
    </div>
  );
}

function PreviewHealthModal({ health, onClose }: { health: PreviewHealthResponse; onClose: () => void }) {
  const nodes = health.nodes;
  const freshCount = nodes.filter((item) => item.state === "fresh").length;
  const unhealthyCount = nodes.filter((item) => previewHealthNeedsAttention(item.state)).length;
  const worker = health.worker;
  const skippedCount = worker.last_round_skipped_offline + worker.last_round_skipped_startup + worker.last_round_skipped_not_running;

  return (
    <ModalShell className="preview-health-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>预览健康详情</h2>
          <p className="mono">{formatDateTime(health.generated_at)} · 过期阈值 {health.stale_after_seconds} 秒</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}><X size={16} /></button>
      </div>
      <div className="preview-health-stats">
        <span className="preview-health-stat healthy">
          <em>刷新正常</em>
          <strong className="mono">{freshCount}</strong>
        </span>
        <span className={unhealthyCount > 0 ? "preview-health-stat warning" : "preview-health-stat"}>
          <em>需关注</em>
          <strong className="mono">{unhealthyCount}</strong>
        </span>
        <span className="preview-health-stat">
          <em>总节点</em>
          <strong className="mono">{nodes.length}</strong>
        </span>
      </div>
      <div className="preview-health-worker modal-worker">
        <div className="preview-health-row-head">
          <strong>预览 worker</strong>
          <span className="mono">{worker.paused ? "直播中/普通预览已暂停" : worker.running ? "运行中" : "未运行"}</span>
        </div>
        <div className="preview-health-worker-grid mono">
          <span><em>实际请求</em><strong>{worker.last_round_requested}/{worker.last_round_running_nodes}</strong></span>
          <span><em>离线</em><strong>{worker.last_round_skipped_offline}</strong></span>
          <span><em>启动保护</em><strong>{worker.last_round_skipped_startup}</strong></span>
          <span><em>核心已停</em><strong>{worker.last_round_skipped_not_running}</strong></span>
          <span><em>跳过合计</em><strong>{skippedCount}</strong></span>
          <span><em>下轮</em><strong>{formatDateTime(worker.next_round_after)}</strong></span>
        </div>
        <div className="preview-health-worker-detail mono">
          <span>最近一轮：{formatDateTime(worker.last_round_started_at)} - {formatDateTime(worker.last_round_finished_at)}</span>
          <span>最近唤醒：{worker.last_wakeup_reason ?? "无"} · {formatDateTime(worker.last_wakeup_at)}</span>
          {worker.last_error && <span className="critical">worker 错误：{worker.last_error}</span>}
        </div>
      </div>
      <div className="preview-health-modal-list">
        {nodes.map((item) => (
          <PreviewHealthRow item={item} detailed key={item.node_key} />
        ))}
        {nodes.length === 0 && <span className="runtime-dashboard-empty">暂无预览数据</span>}
      </div>
    </ModalShell>
  );
}
