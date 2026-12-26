import React from "react";
import { Crosshair } from "lucide-react";
import type { DetectionEvent, NodeActionImpact, NodeTimelineEvent } from "../../types";
import { formatDateTime } from "../../utils";
import {
  detectionFlagsText,
  detectionResultText,
  detectionSkipReasonText,
  nodeEventKindText,
  nodeEventScreenshotText,
  nodeEventSourceText,
  nodeTimelineEventDisplayText,
  nodeTimelineKindText,
  payloadString,
} from "../events/formatters";
import { handleNodeLogScroll, impactText } from "./logic";

export type LocateScriptTraceHandler = (target: {
  targetTs: string;
  screenshotName?: string | null;
  label?: string;
}) => void;

export function NodeEventsPanel({
  events,
  error,
  hasMore,
  loadingMore,
  onLoadMore,
  onLocateScriptTrace,
  liveUpdates = false,
  privacyMode = false,
}: {
  events: NodeTimelineEvent[];
  error: string;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
  onLocateScriptTrace?: LocateScriptTraceHandler;
  liveUpdates?: boolean;
  privacyMode?: boolean;
}) {
  return (
    <section className="node-log-panel node-events-panel">
      <div className="node-log-panel-head">
        <div>
          <h3>最近事件</h3>
          <span className="tabular-nums">{events.length} 条 · {liveUpdates ? "静默更新" : "已冻结"}</span>
        </div>
      </div>
      {error && events.length === 0 ? (
        <div className="form-error">{error}</div>
      ) : (
        <div className="node-log-scroll node-events-list" onScroll={(event) => handleNodeLogScroll(event, onLoadMore)}>
          {events.map((event) => {
            const screenshotText = nodeEventScreenshotText(event);
            const screenshotName = payloadString(event.payload, "screenshot_name");
            return (
              <div className={`node-event-row ${event.severity}`} key={event.id}>
                <div className="node-event-top">
                  <strong className="mono tabular-nums">{formatDateTime(event.created_at)}</strong>
                  <div className="node-event-top-right">
                    <span className="node-event-badge">{nodeEventSourceText(event.source)} · {event.label}</span>
                    {onLocateScriptTrace && (
                      <button
                        className="node-log-locate-btn"
                        type="button"
                        onClick={() => onLocateScriptTrace({
                          targetTs: event.created_at,
                          screenshotName: screenshotName || null,
                          label: `${nodeEventSourceText(event.source)} · ${event.label}`,
                        })}
                      >
                        <Crosshair size={12} aria-hidden="true" />
                        <span>定位脚本日志</span>
                      </button>
                    )}
                  </div>
                </div>
                <div className="node-event-meta">
                  <span>{nodeEventKindText(event.kind)}</span>
                  {event.timeline_kind && <span>{nodeTimelineKindText(event.timeline_kind)}</span>}
                  {screenshotText && <span>截图 {screenshotText}</span>}
                </div>
                <p>{nodeTimelineEventDisplayText(event, { privacyMode })}</p>
              </div>
            );
          })}
          {events.length === 0 && <span className="muted-text">暂无该节点事件</span>}
          {hasMore && <button className="secondary-button compact-button" type="button" onClick={onLoadMore} disabled={loadingMore}>
            {loadingMore ? "正在加载更早事件..." : "加载更早事件"}
          </button>}
          {!loadingMore && !hasMore && events.length > 0 && <span className="muted-text">已加载全部事件</span>}
          {error && <div className="form-error">{error}</div>}
        </div>
      )}
    </section>
  );
}

export function DetectionLogPanel({
  events,
  error,
  hasMore,
  loadingMore,
  onLoadMore,
  onLocateScriptTrace,
}: {
  events: DetectionEvent[];
  error: string;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
  onLocateScriptTrace?: LocateScriptTraceHandler;
}) {
  return (
    <section className="node-log-panel detection-log-panel">
      <div className="node-log-panel-head">
        <div>
          <h3>卡死检测日志</h3>
          <span className="tabular-nums">{events.length} 条</span>
        </div>
      </div>
      {error && events.length === 0 ? (
        <div className="form-error">{error}</div>
      ) : (
        <div className="node-log-scroll detection-log-list tabular-nums" onScroll={(event) => handleNodeLogScroll(event, onLoadMore)}>
          {events.map((event) => (
            <div className="detection-log-row" key={event.id}>
              <div className="detection-log-top">
                <strong className="mono tabular-nums">{formatDateTime(event.created_at)} · {detectionResultText(event.result)}</strong>
                {onLocateScriptTrace && (
                  <button
                    className="node-log-locate-btn"
                    type="button"
                    onClick={() => onLocateScriptTrace({
                      targetTs: event.created_at,
                      screenshotName: event.screenshot_name ?? null,
                      label: event.matched_rule_id || detectionResultText(event.result),
                    })}
                  >
                    <Crosshair size={12} aria-hidden="true" />
                    <span>定位脚本日志</span>
                  </button>
                )}
              </div>
              <span>截图 {event.screenshot_name ?? "无"} · 上一张 {event.previous_screenshot_name ?? "无"}</span>
              <span>规则 {event.matched_rule_id ?? "未命中"} · 动作 {event.matched_action ? impactActionLabel(event.matched_action) : "无"}</span>
              <span>警告分 {event.warning_before ?? 0} → {event.warning_after ?? 0} · {detectionFlagsText(event)}</span>
              {event.skipped_reason && <span>跳过原因：{detectionSkipReasonText(event.skipped_reason)}</span>}
            </div>
          ))}
          {events.length === 0 && <span className="muted-text">暂无卡死检测日志</span>}
          {loadingMore && <span className="muted-text">正在加载更早卡死检测日志...</span>}
          {!loadingMore && hasMore && events.length > 0 && <span className="muted-text">继续向下滚动加载更早日志</span>}
          {!loadingMore && !hasMore && events.length > 0 && <span className="muted-text">已加载全部卡死检测日志</span>}
          {error && <div className="form-error">{error}</div>}
        </div>
      )}
    </section>
  );
}

export function NodeActionImpactBody({
  body,
  impact,
  error,
}: {
  body: string;
  impact: NodeActionImpact | null;
  error: string;
}) {
  return (
    <div className="action-impact-body">
      <p>{body}</p>
      {impact ? (
        <div className="action-impact-panel">
          <strong>{impactText(impact.likely_after_action)}</strong>
          <span>任务中心：{impact.task_center.running ? `运行中 · ${impact.task_center.state}` : "未运行"}</span>
          <span>当前窗口：{impact.active_window ? `${impact.active_window.plan_name ?? impact.active_window.group_name} ${impact.active_window.start}-${impact.active_window.end}` : "无"}</span>
          {impact.warnings.map((warning, index) => (
            <span className={`impact-warning ${warning.level}`} key={`${warning.message}-${index}`}>{warning.message}</span>
          ))}
          {impact.reasons.slice(0, 3).map((reason) => <span key={reason}>{reason}</span>)}
        </div>
      ) : (
        <div className={`action-impact-panel ${error ? "error" : ""}`}>{error || "正在读取调度影响..."}</div>
      )}
    </div>
  );
}

function impactActionLabel(action: string): string {
  return {
    quit_success: "成功退出",
    reboot: "重启",
    click: "点击",
    warn: "警告",
    ignore: "忽略",
  }[action] ?? action;
}
