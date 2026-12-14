import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Camera, Play, Power, Radio, RotateCw, X } from "lucide-react";
import {
  fetchDetectionEvents,
  fetchNode,
  fetchNodeActionImpact,
  fetchNodeEvents,
  fetchPreviewHealth,
  fetchRuntimeMetrics,
  launchNode,
  quitNode,
  rebootNode,
  screenshotNode,
  setNodeWindows,
} from "../../api";
import { runtimeMetricsRequestParams } from "../../runtimeMetrics";
import type {
  DetectionEvent,
  NodeActionImpact,
  NodeInfo,
  NodePreviewHealth,
  NodeTimelineEvent,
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
import {
  mergeDetectionEvents,
  mergeNodeTimelineEvents,
} from "../events/formatters";
import { previewHealthText } from "../shared/previewHealth";
import { ConfirmModal, ModalShell } from "../shared/ui";
import {
  DETAIL_NODE_REFRESH_MS,
  DETECTION_EVENTS_PAGE_SIZE,
  formatPlan,
  nodeRuntimeMetricGroupsForNode,
  NODE_ACTION_CONFIRMATION,
  NODE_EVENTS_PAGE_SIZE,
  SCREENSHOT_HISTORY_REFRESH_MS,
  type NodeAction,
} from "./logic";
import { NodeActionImpactBody, DetectionLogPanel, NodeEventsPanel } from "./NodeLogPanels";
import { NodeRuntimeMetricsSection } from "./NodeRuntimeMetricsSection";
import { ScreenshotHistoryPanel } from "./ScreenshotHistoryPanel";
import { LivePreviewLightbox } from "./LivePreviewLightbox";
import { nodeIdentity, syncWindowsFromNode } from "./utils";

type NodeDetailTab = "overview" | "runtime" | "logs";
type NodeLogSubTab = "events" | "detection";

export function NodeModal({
  node,
  previewHealth,
  runtimeMetrics,
  runtimeMetricsRange,
  privacyMode,
  onLivePreviewActiveChange,
  onClose,
  onChanged,
}: {
  node: NodeInfo;
  previewHealth: NodePreviewHealth | null;
  runtimeMetrics: RuntimeMetricsResponse | null;
  runtimeMetricsRange: RuntimeMetricsRange;
  privacyMode: boolean;
  onLivePreviewActiveChange: (active: boolean) => void;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [nodeState, setNodeState] = useState(node);
  const [previewHealthState, setPreviewHealthState] = useState<NodePreviewHealth | null>(previewHealth);
  const [nodeRuntimeMetricsRange, setNodeRuntimeMetricsRange] = useState<RuntimeMetricsRange>(runtimeMetricsRange);
  const [nodeRuntimeMetricsData, setNodeRuntimeMetricsData] = useState<RuntimeMetricsResponse | null>(runtimeMetrics);
  const [nodeRuntimeMetricsLoading, setNodeRuntimeMetricsLoading] = useState(runtimeMetrics == null);
  const [nodeRuntimeMetricsError, setNodeRuntimeMetricsError] = useState("");
  const [windows, setWindows] = useState(syncWindowsFromNode(node));
  const [windowsDirty, setWindowsDirty] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [pendingAction, setPendingAction] = useState<NodeAction | null>(null);
  const [actionImpact, setActionImpact] = useState<NodeActionImpact | null>(null);
  const [actionImpactError, setActionImpactError] = useState("");
  const [detectionEvents, setDetectionEvents] = useState<DetectionEvent[]>([]);
  const [detectionEventsError, setDetectionEventsError] = useState("");
  const [detectionEventsHasMore, setDetectionEventsHasMore] = useState(false);
  const [detectionEventsNextBefore, setDetectionEventsNextBefore] = useState<string | null>(null);
  const [detectionEventsLoadingMore, setDetectionEventsLoadingMore] = useState(false);
  const [nodeEvents, setNodeEvents] = useState<NodeTimelineEvent[]>([]);
  const [nodeEventsError, setNodeEventsError] = useState("");
  const [nodeEventsHasMore, setNodeEventsHasMore] = useState(false);
  const [nodeEventsNextBefore, setNodeEventsNextBefore] = useState<string | null>(null);
  const [nodeEventsLoadingMore, setNodeEventsLoadingMore] = useState(false);
  const [livePreviewOpen, setLivePreviewOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<NodeDetailTab>("overview");
  const [activeLogTab, setActiveLogTab] = useState<NodeLogSubTab>("events");
  const nodeRuntimeMetricsRangeRef = useRef(nodeRuntimeMetricsRange);
  const runtimeMetricsRequestIdRef = useRef(0);
  const detailRequestGenerationRef = useRef(0);
  const windowsEditVersionRef = useRef(0);
  const busyFlag = Boolean(busy);
  const nodeLabel = nodeIdentity(nodeState);
  const nodeRuntimeMetricGroups = nodeRuntimeMetricGroupsForNode(nodeRuntimeMetricsData, nodeState);
  const pendingActionCopy = pendingAction ? NODE_ACTION_CONFIRMATION[pendingAction] : null;
  const subtitleParts = [
    nodeState.plan_name ?? "未分配计划",
    nodeState.automation_enabled ? "自动化已启用" : "自动化停用",
    `状态：${stateText(nodeState.state)}`,
    nodeState.health !== "idle" ? `健康：${healthText(nodeState.health)}` : "",
  ].filter(Boolean);
  const attentionToneClass = nodeState.attention_level === "critical" ? "critical" : "";
  const totalLogCount = nodeEvents.length + detectionEvents.length;

  useEffect(() => {
    setPreviewHealthState(previewHealth);
  }, [previewHealth]);

  useEffect(() => {
    if (!windowsDirty) setWindows(syncWindowsFromNode(nodeState));
  }, [nodeState.runtime_windows, windowsDirty]);

  useEffect(() => {
    let cancelled = false;
    let detailRequestInFlight = false;

    async function loadNodeSilently() {
      if (detailRequestInFlight) return;
      detailRequestInFlight = true;
      const detailGeneration = detailRequestGenerationRef.current;
      const range = nodeRuntimeMetricsRangeRef.current;
      const requestId = ++runtimeMetricsRequestIdRef.current;
      try {
        const [nodeResult, previewHealthResult, runtimeMetricsResult] = await Promise.allSettled([
          fetchNode(node),
          fetchPreviewHealth(),
          fetchRuntimeMetrics(runtimeMetricsRequestParams(range)),
        ]);
        if (cancelled) return;
        const nextNode = nodeResult.status === "fulfilled" ? nodeResult.value : null;
        if (nextNode && detailGeneration === detailRequestGenerationRef.current) setNodeState(nextNode);
        if (previewHealthResult.status === "fulfilled") {
          const targetNodeKey = nextNode?.node_key ?? node.node_key;
          setPreviewHealthState(previewHealthResult.value.nodes.find((item) => item.node_key === targetNodeKey) ?? null);
        }
        if (requestId === runtimeMetricsRequestIdRef.current) {
          if (runtimeMetricsResult.status === "fulfilled") {
            setNodeRuntimeMetricsData(runtimeMetricsResult.value);
            setNodeRuntimeMetricsError("");
          } else {
            setNodeRuntimeMetricsError("平均运行时长加载失败");
          }
          setNodeRuntimeMetricsLoading(false);
        }
      } finally {
        detailRequestInFlight = false;
      }
    }

    void loadNodeSilently();
    const timer = window.setInterval(() => void loadNodeSilently(), DETAIL_NODE_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [node]);

  async function changeNodeRuntimeMetricsRange(range: RuntimeMetricsRange) {
    nodeRuntimeMetricsRangeRef.current = range;
    const requestId = ++runtimeMetricsRequestIdRef.current;
    setNodeRuntimeMetricsRange(range);
    setNodeRuntimeMetricsLoading(true);
    setNodeRuntimeMetricsError("");
    try {
      const nextRuntimeMetrics = await fetchRuntimeMetrics(runtimeMetricsRequestParams(range));
      if (requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsData(nextRuntimeMetrics);
      }
    } catch (err) {
      if (requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsError(err instanceof Error ? err.message : "平均运行时长加载失败");
      }
    } finally {
      if (requestId === runtimeMetricsRequestIdRef.current) {
        setNodeRuntimeMetricsLoading(false);
      }
    }
  }

  useEffect(() => {
    if (!pendingAction) {
      setActionImpact(null);
      setActionImpactError("");
      return;
    }
    let cancelled = false;
    setActionImpact(null);
    setActionImpactError("");
    fetchNodeActionImpact(nodeState, pendingAction)
      .then((impact) => {
        if (!cancelled) setActionImpact(impact);
      })
      .catch((err) => {
        if (!cancelled) setActionImpactError(err instanceof Error ? err.message : "影响预览加载失败");
      });
    return () => {
      cancelled = true;
    };
  }, [nodeState, pendingAction]);

  useEffect(() => {
    let cancelled = false;
    setDetectionEvents([]);
    setDetectionEventsError("");
    setDetectionEventsHasMore(false);
    setDetectionEventsNextBefore(null);
    setDetectionEventsLoadingMore(false);
    fetchDetectionEvents(nodeState, { limit: DETECTION_EVENTS_PAGE_SIZE })
      .then((response) => {
        if (!cancelled) {
          setDetectionEvents(response.events);
          setDetectionEventsHasMore(response.has_more);
          setDetectionEventsNextBefore(response.next_before);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setDetectionEvents([]);
          setDetectionEventsHasMore(false);
          setDetectionEventsNextBefore(null);
          setDetectionEventsError(err instanceof Error ? err.message : "卡死检测日志加载失败");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [nodeState.node_key]);

  useEffect(() => {
    let cancelled = false;
    let receivedInitialEvents = false;
    let eventsRequestInFlight = false;
    setNodeEvents([]);
    setNodeEventsHasMore(false);
    setNodeEventsNextBefore(null);
    async function loadEvents() {
      if (eventsRequestInFlight) return;
      eventsRequestInFlight = true;
      try {
        const response = await fetchNodeEvents(nodeState, { limit: NODE_EVENTS_PAGE_SIZE });
        if (!cancelled) {
          const shouldReplace = !receivedInitialEvents;
          receivedInitialEvents = true;
          setNodeEvents((current) => shouldReplace ? response.events : mergeNodeTimelineEvents(response.events, current));
          if (shouldReplace) {
            setNodeEventsHasMore(response.has_more);
            setNodeEventsNextBefore(response.next_before);
          }
          setNodeEventsError("");
        }
      } catch (err) {
        if (!cancelled && !receivedInitialEvents) {
          setNodeEvents([]);
          setNodeEventsHasMore(false);
          setNodeEventsNextBefore(null);
          setNodeEventsError(err instanceof Error ? err.message : "最近事件加载失败");
        }
      } finally {
        eventsRequestInFlight = false;
      }
    }
    void loadEvents();
    const timer = window.setInterval(() => void loadEvents(), SCREENSHOT_HISTORY_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [nodeState.node_key]);

  async function loadOlderNodeEvents() {
    if (!nodeEventsHasMore || !nodeEventsNextBefore || nodeEventsLoadingMore) return;
    setNodeEventsLoadingMore(true);
    setNodeEventsError("");
    try {
      const response = await fetchNodeEvents(nodeState, {
        limit: NODE_EVENTS_PAGE_SIZE,
        before: nodeEventsNextBefore,
      });
      setNodeEvents((current) => mergeNodeTimelineEvents(current, response.events));
      setNodeEventsHasMore(response.has_more);
      setNodeEventsNextBefore(response.next_before);
    } catch (err) {
      setNodeEventsError(err instanceof Error ? err.message : "更早事件加载失败");
    } finally {
      setNodeEventsLoadingMore(false);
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

  function closeNodeModal() {
    if (livePreviewOpen) {
      setLivePreviewOpen(false);
      return;
    }
    if (!pendingAction && !busyFlag) onClose();
  }

  async function runAction(label: string, action: () => Promise<unknown>) {
    try {
      setBusy(label);
      setError("");
      await action();
      onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : "操作失败");
    } finally {
      setBusy("");
    }
  }

  async function executePendingAction() {
    if (!pendingAction) return;
    const action = pendingAction;
    const runners: Record<NodeAction, () => Promise<unknown>> = {
      launch: () => launchNode(nodeState),
      quit: () => quitNode(nodeState),
      reboot: () => rebootNode(nodeState),
    };
    await runAction(action, runners[action]);
    setPendingAction(null);
  }

  async function saveRuntimeWindows() {
    const editVersion = windowsEditVersionRef.current;
    await runAction("windows", async () => {
      const savedNode = await setNodeWindows(nodeState, parseWindows(windows));
      // Invalidate reads started before the PUT completed, including reads started during the PUT.
      detailRequestGenerationRef.current += 1;
      setNodeState(savedNode);
      if (editVersion === windowsEditVersionRef.current) setWindowsDirty(false);
    });
  }

  return (
    <ModalShell className="node-detail-modal" backdropClassName="node-drawer-backdrop" onClose={closeNodeModal}>
      <div className="node-modal-chrome">
        <div className="node-modal-header-top">
          <div className="node-modal-heading">
            <h2 className="node-modal-title">
              <span className={`status-dot ${nodeState.health}`} aria-hidden="true" />
              <span className="node-modal-id mono">ID {nodeState.index}</span>
              <span className={`node-modal-name ${privacyMode ? "privacy-node-name" : ""}`}>{nodeState.name || `节点 ${nodeState.index}`}</span>
            </h2>
            <p className="node-modal-subtitle">{subtitleParts.join(" · ")}</p>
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
          <button className="primary-button node-action-button node-live-preview-button" type="button" disabled={busyFlag || livePreviewOpen} onClick={() => setLivePreviewOpen(true)}>
            <Radio size={14} aria-hidden="true" /><span>直播</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={busyFlag} onClick={() => setPendingAction("launch")}>
            <Play size={14} aria-hidden="true" /><span>启动</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={busyFlag} onClick={() => setPendingAction("reboot")}>
            <RotateCw size={14} aria-hidden="true" /><span>重启</span>
          </button>
          <button className="secondary-button node-action-button" type="button" disabled={busyFlag} onClick={() => runAction("screenshot", () => screenshotNode(nodeState))}>
            <Camera size={14} aria-hidden="true" /><span>截图</span>
          </button>
          <button className="danger-button node-action-button node-action-quit" type="button" disabled={busyFlag} onClick={() => setPendingAction("quit")}>
            <Power size={14} aria-hidden="true" /><span>退出</span>
          </button>
        </div>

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

        {(busy || error) && (
          <div className="node-modal-feedback" aria-live="polite">
            {busy && <div className="node-modal-busy">正在执行：{busy}</div>}
            {error && <div className="form-error">{error}</div>}
          </div>
        )}
      </div>

      <div className="node-modal-body">
        {activeTab === "overview" && (
          <div className="node-modal-tab-panel">
            <div className="node-runtime-window-inline">
              <label>
                <span>额外运行时间段限制</span>
                <input
                  value={windows}
                  placeholder="留空表示不额外限制，例如 14:03-18:03"
                  onChange={(event) => {
                    windowsEditVersionRef.current += 1;
                    setWindowsDirty(true);
                    setWindows(event.target.value);
                  }}
                />
              </label>
              <button className="dark-button" type="button" disabled={busyFlag || !windowsDirty} onClick={() => void saveRuntimeWindows()}>
                保存
              </button>
            </div>
            <ScreenshotHistoryPanel node={nodeState} />
            <div className="detail-kv-groups tabular-nums">
              <section className="detail-kv-group">
                <h3>调度与计划</h3>
                <DetailKvRow label="当前计划" value={formatPlan(nodeState)} />
                <DetailKvRow label="计划结束" value={formatDateTime(nodeState.death_time)} />
                <DetailKvRow label="冷却结束" value={formatDateTime(nodeState.cooldown_until)} />
                <DetailKvRow label="本轮重启" value={`${nodeState.current_reboot_count} 次`} />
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
          </div>
        )}

        {activeTab === "runtime" && (
          <div className="node-modal-tab-panel">
            <NodeRuntimeMetricsSection
              key={`${nodeIdentity(node)}:${nodeRuntimeMetricsRange}`}
              groups={nodeRuntimeMetricGroups}
              range={nodeRuntimeMetricsRange}
              rangeLabel={nodeRuntimeMetricsData ? `${nodeRuntimeMetricsData.start_day ?? "开始"} / ${nodeRuntimeMetricsData.end_day ?? "当前"}` : "—"}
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
                onClick={() => setActiveLogTab("events")}
              >
                <span>节点事件</span>
                <em className="node-tab-badge tabular-nums">{nodeEvents.length}</em>
              </button>
              <button
                className={activeLogTab === "detection" ? "active" : ""}
                type="button"
                role="tab"
                aria-selected={activeLogTab === "detection"}
                onClick={() => setActiveLogTab("detection")}
              >
                <span>卡死检测日志</span>
                <em className="node-tab-badge tabular-nums">{detectionEvents.length}</em>
              </button>
            </div>
            {activeLogTab === "events" ? (
              <NodeEventsPanel
                events={nodeEvents}
                error={nodeEventsError}
                hasMore={nodeEventsHasMore}
                loadingMore={nodeEventsLoadingMore}
                liveUpdates
                onLoadMore={() => void loadOlderNodeEvents()}
              />
            ) : (
              <DetectionLogPanel
                events={detectionEvents}
                error={detectionEventsError}
                hasMore={detectionEventsHasMore}
                loadingMore={detectionEventsLoadingMore}
                onLoadMore={() => void loadOlderDetectionEvents()}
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
      {pendingActionCopy && createPortal(
        <ConfirmModal
          title={pendingActionCopy.title}
          description={`节点 ${nodeLabel}`}
          body={<NodeActionImpactBody body={pendingActionCopy.body} impact={actionImpact} error={actionImpactError} />}
          confirmText={pendingActionCopy.confirmText}
          busy={busyFlag}
          onCancel={() => {
            if (!busyFlag) setPendingAction(null);
          }}
          onConfirm={() => void executePendingAction()}
        />,
        document.body,
      )}
    </ModalShell>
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
