import type { UIEvent } from "react";
import type {
  NodeInfo,
  NodeTimelineEvent,
  RuntimeMetricsGroup,
  RuntimeMetricsResponse,
  RuntimeWindow,
  ScreenshotHistoryItem,
  ScreenshotHistorySummaryBucket,
  NodeTimelineEventSummaryBucket,
  NodeTimelineEventSummaryResponse,
} from "../../types";
import { formatDateTime, priorityText } from "../../utils";
import { isDateInputValue, toDateInputValue } from "../shared/date";
import {
  nodeEventScreenshotText,
  nodeTimelineEventDisplayText,
  payloadBoolean,
  payloadString,
} from "../events/formatters";
import { isActiveNode, nodeIdentity } from "./utils";

export type NodeAction = "launch" | "quit" | "reboot";
export type NodeSortMode = "attention" | "running";
export type BatchWindowScope = "daily" | "today" | "tomorrow" | "custom";
export type NodeRuntimeMetricGroup = RuntimeMetricsGroup & { nodeMetric: RuntimeMetricsGroup["nodes"][number] };

export const SCREENSHOT_HISTORY_REFRESH_MS = 15000;
export const NODE_EVENTS_PAGE_SIZE = 100;
export const DETECTION_EVENTS_PAGE_SIZE = 50;
export const NODE_LOG_SCROLL_THRESHOLD_PX = 48;
export const DETAIL_NODE_REFRESH_MS = 5000;
export type TimelineRelativePreset = "1h" | "6h" | "12h";
export type TimelineNaturalRange = "today" | "yesterday" | "3d" | "7d";
export type TimelineFixedRange = { startMs: number; endMs: number; kind: TimelineNaturalRange | "custom" };

export const SCREENSHOT_HISTORY_RANGE_OPTIONS = [
  { label: "1h", value: "1h" },
  { label: "6h", value: "6h" },
  { label: "今天", value: "today" },
  { label: "昨天", value: "yesterday" },
] as const;
export type TimelineEventFilterKey = "launch" | "stop_success" | "timeout_stop" | "reboot" | "other";
export type TimelineFilters = {
  preview: {
    regular: boolean;
    event: boolean;
  };
  events: Record<TimelineEventFilterKey, boolean>;
};
export type TimelineSelectionTarget =
  | {
    kind: "screenshot";
    key: string;
    timeMs: number;
    item: ScreenshotHistoryItem;
    event: null;
    previewItem: ScreenshotHistoryItem;
  }
  | {
    kind: "event";
    key: string;
    timeMs: number;
    item: null;
    event: NodeTimelineEvent;
    previewItem: ScreenshotHistoryItem | null;
  };

export type TimelineSelectionIndex = {
  all: TimelineSelectionTarget[];
  screenshots: Array<Extract<TimelineSelectionTarget, { kind: "screenshot" }>>;
  events: Array<Extract<TimelineSelectionTarget, { kind: "event" }>>;
};

export type TimelineScreenshotVisualBucket = {
  index: number;
  startMs: number;
  endMs: number;
  regularCount: number;
  eventPreviewCount: number;
  regularItem: ScreenshotHistoryItem | null;
  eventItem: ScreenshotHistoryItem | null;
};

export type TimelineEventVisualBucket = {
  index: number;
  startMs: number;
  endMs: number;
  count: number;
  event: NodeTimelineEvent | null;
};

const PRECISION_TIMELINE_SHORT_HALF_WINDOW_MS = 5 * 60 * 1000;
const PRECISION_TIMELINE_MEDIUM_HALF_WINDOW_MS = 15 * 60 * 1000;
const PRECISION_TIMELINE_LONG_HALF_WINDOW_MS = 30 * 60 * 1000;
export const TIMELINE_BUCKET_MIN_COUNT = 64;
export const TIMELINE_BUCKET_MAX_COUNT = 1024;
export const TIMELINE_BUCKET_TARGET_WIDTH_PX = 3;
export const SCREENSHOT_THUMBNAIL_CACHE_LIMIT = 64;
export const NODE_ACTION_CONFIRMATION: Record<NodeAction, { title: string; body: string; confirmText: string }> = {
  launch: {
    title: "确认启动节点？",
    body: "启动会向该节点发送真实 LDPlayer 启动命令，可能打开模拟器实例。",
    confirmText: "确认启动",
  },
  quit: {
    title: "确认退出节点？",
    body: "退出会向该节点发送真实 LDPlayer 退出命令，可能中断当前模拟器运行。",
    confirmText: "确认退出",
  },
  reboot: {
    title: "确认重启节点？",
    body: "重启会向该节点发送真实 LDPlayer 重启命令，当前运行状态可能被打断。",
    confirmText: "确认重启",
  },
};

export function nodeSortGroup(node: NodeInfo, mode: NodeSortMode): number {
  const needsAttention = node.attention_level === "critical" || node.attention_level === "warning";
  const running = isActiveNode(node);
  if (mode === "running") {
    if (running) return 0;
    if (needsAttention) return 1;
  } else {
    if (needsAttention) return 0;
    if (running) return 1;
  }
  if (node.automation_enabled) return 2;
  return 3;
}

export function formatPlan(node: NodeInfo): string {
  const plan = node.current_plan;
  if (!plan || !plan.cycle) return node.current_action ?? "未运行";
  const mode = plan.mode_id ?? "手动";
  return `${mode} · 第 ${plan.cycle} 轮 · ${priorityText(plan.priority)}`;
}

export function nodeRuntimeMetricGroupsForNode(
  metrics: RuntimeMetricsResponse | null,
  node: NodeInfo,
): NodeRuntimeMetricGroup[] {
  const identity = nodeIdentity(node);
  return (metrics?.groups ?? [])
    .filter((group) => group.require_success)
    .map((group) => {
      const nodeMetric = group.nodes.find((item) => item.node_key === identity);
      return nodeMetric ? { ...group, nodeMetric } : null;
    })
    .filter((item): item is NodeRuntimeMetricGroup => Boolean(item))
    .sort((left, right) => (
      (right.nodeMetric.avg_daily_error_count + right.nodeMetric.avg_daily_timeout_count)
        - (left.nodeMetric.avg_daily_error_count + left.nodeMetric.avg_daily_timeout_count)
      || (right.nodeMetric.avg_success_seconds ?? 0) - (left.nodeMetric.avg_success_seconds ?? 0)
      || right.nodeMetric.success_count - left.nodeMetric.success_count
    ));
}

export function formatMetricCount(value: number): string {
  if (!Number.isFinite(value)) return "0";
  const rounded = Math.round(value * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return rounded.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}

export function handleNodeLogScroll(event: UIEvent<HTMLDivElement>, onLoadMore: () => void) {
  const target = event.currentTarget;
  const distanceToBottom = target.scrollHeight - target.scrollTop - target.clientHeight;
  if (distanceToBottom <= NODE_LOG_SCROLL_THRESHOLD_PX) {
    onLoadMore();
  }
}

export function impactText(value: string): string {
  return {
    manual_only: "仅执行手动动作",
    may_be_relaunched: "调度可能重新启动",
    may_be_stopped: "调度可能退出节点",
    kept_running: "预计会保留运行",
    kept_stopped: "预计会保持停止",
  }[value] ?? value;
}

export function applyBatchWindowDate(
  windows: RuntimeWindow[] | null,
  scope: BatchWindowScope,
  customDate: string,
): RuntimeWindow[] | null {
  if (!windows) return null;
  const date = batchWindowDateForScope(scope, customDate);
  return windows.map(({ date: _date, ...window }) => (date ? { ...window, date } : window));
}

export function batchWindowDateForScope(scope: BatchWindowScope, customDate: string): string | null {
  if (scope === "daily") return null;
  if (scope === "today") return toDateInputValue(new Date());
  if (scope === "tomorrow") {
    const date = new Date();
    date.setDate(date.getDate() + 1);
    return toDateInputValue(date);
  }
  const value = customDate.trim();
  if (!isDateInputValue(value)) {
    throw new Error("请选择有效日期");
  }
  return value;
}

export function screenshotHistoryWindow(
  items: ScreenshotHistoryItem[],
  rangeHours: number | null,
  customRange?: { startMs: number; endMs: number } | null,
  events: NodeTimelineEvent[] = [],
  options: {
    followLatest?: boolean;
    anchoredWindow?: { startMs: number; endMs: number } | null;
  } = {},
) {
  const sortedItems = [...items].sort((left, right) => left.captured_at_ms - right.captured_at_ms);
  if (customRange && customRange.endMs > customRange.startMs) {
    const visibleItems = sortedItems.filter((item) => item.captured_at_ms >= customRange.startMs && item.captured_at_ms <= customRange.endMs);
    return { visibleItems, startMs: customRange.startMs, endMs: customRange.endMs };
  }
  if (!options.followLatest && options.anchoredWindow && options.anchoredWindow.endMs > options.anchoredWindow.startMs) {
    const { startMs, endMs } = options.anchoredWindow;
    const visibleItems = sortedItems.filter((item) => item.captured_at_ms >= startMs && item.captured_at_ms <= endMs);
    return { visibleItems, startMs, endMs };
  }
  const eventTimes = timelineEventTimes(events);
  if (sortedItems.length === 0 && eventTimes.length === 0) {
    const endMs = Date.now();
    const startMs = rangeHours ? endMs - rangeHours * 60 * 60 * 1000 : endMs - 60 * 60 * 1000;
    return { visibleItems: [] as ScreenshotHistoryItem[], startMs, endMs };
  }
  const itemMinMs = sortedItems.length ? sortedItems[0].captured_at_ms : null;
  const itemMaxMs = sortedItems.length ? sortedItems[sortedItems.length - 1].captured_at_ms : null;
  const minEventMs = eventTimes.length ? Math.min(...eventTimes) : itemMinMs ?? Date.now();
  const maxEventMs = eventTimes.length ? Math.max(...eventTimes) : itemMaxMs ?? minEventMs;
  const minMs = itemMinMs === null ? minEventMs : Math.min(itemMinMs, minEventMs);
  const maxMs = itemMaxMs === null ? maxEventMs : itemMaxMs;
  const endMs = Math.max(maxMs, maxEventMs);
  const startMs = rangeHours === null ? minMs : endMs - rangeHours * 60 * 60 * 1000;
  const safeEndMs = Math.max(endMs, startMs + 1);
  const visibleItems = sortedItems.filter((item) => item.captured_at_ms >= startMs && item.captured_at_ms <= safeEndMs);
  return { visibleItems, startMs, endMs: safeEndMs };
}

export function latestTimelineTime(items: ScreenshotHistoryItem[], events: NodeTimelineEvent[]): number {
  const eventTimes = timelineEventTimes(events);
  const itemMaxMs = items.length > 0 ? Math.max(...items.map((item) => item.captured_at_ms)) : null;
  const eventMaxMs = eventTimes.length > 0 ? Math.max(...eventTimes) : null;
  if (itemMaxMs === null && eventMaxMs === null) return Date.now();
  return Math.max(itemMaxMs ?? 0, eventMaxMs ?? 0);
}

export function timelineWindowIncludingLatestEvent(
  window: { startMs: number; endMs: number },
  events: NodeTimelineEvent[],
): { startMs: number; endMs: number } {
  const eventTimes = timelineEventTimes(events);
  if (eventTimes.length === 0) return window;
  const latestEventMs = Math.max(...eventTimes);
  if (latestEventMs <= window.endMs) return window;
  const shiftMs = latestEventMs - window.endMs;
  return {
    startMs: window.startMs + shiftMs,
    endMs: latestEventMs,
  };
}

export function timelineWindowIncludingLatestTimestamp(
  window: { startMs: number; endMs: number },
  latestMs: number | null,
): { startMs: number; endMs: number } {
  if (latestMs === null || !Number.isFinite(latestMs) || latestMs <= window.endMs) return window;
  const shiftMs = latestMs - window.endMs;
  return {
    startMs: window.startMs + shiftMs,
    endMs: latestMs,
  };
}

export function resolveTimelineWindow(
  items: ScreenshotHistoryItem[],
  events: NodeTimelineEvent[],
  rangeHours: number | null,
  customRange?: { startMs: number; endMs: number } | null,
  anchoredWindow?: { startMs: number; endMs: number } | null,
) {
  if (customRange && customRange.endMs > customRange.startMs) return customRange;
  if (anchoredWindow && anchoredWindow.endMs > anchoredWindow.startMs) return anchoredWindow;
  const endMs = latestTimelineTime(items, events);
  if (rangeHours === null) {
    const eventTimes = timelineEventTimes(events);
    const itemMinMs = items.length > 0 ? Math.min(...items.map((item) => item.captured_at_ms)) : null;
    const eventMinMs = eventTimes.length > 0 ? Math.min(...eventTimes) : null;
    const startMs = Math.min(itemMinMs ?? endMs, eventMinMs ?? endMs);
    return { startMs, endMs: Math.max(endMs, startMs + 1) };
  }
  return {
    startMs: endMs - rangeHours * 60 * 60 * 1000,
    endMs: Math.max(endMs, endMs - rangeHours * 60 * 60 * 1000 + 1),
  };
}

export function defaultTimelineFilters(): TimelineFilters {
  return {
    preview: {
      regular: true,
      event: true,
    },
    events: {
      launch: true,
      stop_success: true,
      timeout_stop: true,
      reboot: true,
      other: true,
    },
  };
}

export function isDefaultTimelineFilters(filters: TimelineFilters): boolean {
  return filters.preview.regular
    && filters.preview.event
    && filters.events.launch
    && filters.events.stop_success
    && filters.events.timeout_stop
    && filters.events.reboot
    && filters.events.other;
}

export function filterScreenshotHistoryItems(items: ScreenshotHistoryItem[], filters: TimelineFilters): ScreenshotHistoryItem[] {
  return items.filter((item) => {
    const bucket = item.event_preview ? "event" : "regular";
    return filters.preview[bucket];
  });
}

export function timelineEventFilterGroup(event: NodeTimelineEvent): TimelineEventFilterKey | null {
  if (!event.timeline_kind) return null;
  if (event.timeline_kind === "launch") return "launch";
  if (event.timeline_kind === "stop_success") return "stop_success";
  if (event.timeline_kind === "timeout_stop") return "timeout_stop";
  if (event.timeline_kind === "reboot") return "reboot";
  return "other";
}

export function filterTimelineEvents(events: NodeTimelineEvent[], filters: TimelineFilters): NodeTimelineEvent[] {
  return events.filter((event) => {
    const group = timelineEventFilterGroup(event);
    return group ? filters.events[group] : false;
  });
}

export function timelineBucketCountForWidth(
  widthPx: number,
  targetWidthPx = TIMELINE_BUCKET_TARGET_WIDTH_PX,
): number {
  const safeWidth = Number.isFinite(widthPx) ? Math.max(0, widthPx) : 0;
  const safeTargetWidth = Number.isFinite(targetWidthPx) && targetWidthPx > 0
    ? targetWidthPx
    : TIMELINE_BUCKET_TARGET_WIDTH_PX;
  return clamp(
    Math.ceil(safeWidth / safeTargetWidth),
    TIMELINE_BUCKET_MIN_COUNT,
    TIMELINE_BUCKET_MAX_COUNT,
  );
}

export function aggregateScreenshotHistoryItems(
  items: ScreenshotHistoryItem[],
  startMs: number,
  endMs: number,
  bucketCount: number,
): TimelineScreenshotVisualBucket[] {
  const normalized = normalizeTimelineBucketRange(startMs, endMs, bucketCount);
  const buckets: TimelineScreenshotVisualBucket[] = Array.from({ length: normalized.bucketCount }, (_, index) => ({
    index,
    startMs: normalized.startMs + index * normalized.bucketDurationMs,
    endMs: index === normalized.bucketCount - 1
      ? normalized.endMs
      : normalized.startMs + (index + 1) * normalized.bucketDurationMs,
    regularCount: 0,
    eventPreviewCount: 0,
    regularItem: null,
    eventItem: null,
  }));

  for (const item of items) {
    if (!Number.isFinite(item.captured_at_ms)) continue;
    const index = timelineBucketIndex(item.captured_at_ms, normalized);
    if (index === null) continue;
    const bucket = buckets[index];
    const midpointMs = (bucket.startMs + bucket.endMs) / 2;
    if (item.event_preview) {
      bucket.eventPreviewCount += 1;
      if (isCloserScreenshotRepresentative(item, bucket.eventItem, midpointMs)) bucket.eventItem = item;
    } else {
      bucket.regularCount += 1;
      if (isCloserScreenshotRepresentative(item, bucket.regularItem, midpointMs)) bucket.regularItem = item;
    }
  }

  return buckets;
}

export function aggregateTimelineEvents(
  events: NodeTimelineEvent[],
  startMs: number,
  endMs: number,
  bucketCount: number,
): TimelineEventVisualBucket[] {
  const normalized = normalizeTimelineBucketRange(startMs, endMs, bucketCount);
  const buckets: TimelineEventVisualBucket[] = Array.from({ length: normalized.bucketCount }, (_, index) => ({
    index,
    startMs: normalized.startMs + index * normalized.bucketDurationMs,
    endMs: index === normalized.bucketCount - 1
      ? normalized.endMs
      : normalized.startMs + (index + 1) * normalized.bucketDurationMs,
    count: 0,
    event: null,
  }));

  for (const event of events) {
    if (!timelineEventFilterGroup(event)) continue;
    const timeMs = new Date(event.created_at).getTime();
    if (!Number.isFinite(timeMs)) continue;
    const index = timelineBucketIndex(timeMs, normalized);
    if (index === null) continue;
    const bucket = buckets[index];
    bucket.count += 1;
    const midpointMs = (bucket.startMs + bucket.endMs) / 2;
    if (isCloserTimelineEventRepresentative(event, bucket.event, midpointMs)) bucket.event = event;
  }

  return buckets;
}

export function filterScreenshotHistorySummaryBuckets(
  buckets: ScreenshotHistorySummaryBucket[],
  filters: TimelineFilters,
): ScreenshotHistorySummaryBucket[] {
  return buckets.map((bucket) => ({
    ...bucket,
    regular_count: filters.preview.regular ? bucket.regular_count : 0,
    event_preview_count: filters.preview.event ? bucket.event_preview_count : 0,
    regular_item: filters.preview.regular ? bucket.regular_item : null,
    event_item: filters.preview.event ? bucket.event_item : null,
  }));
}

export function timelineEventVisualBucketsFromSummary(
  buckets: NodeTimelineEventSummaryBucket[],
  filters: TimelineFilters,
): TimelineEventVisualBucket[] {
  return buckets.map((bucket) => {
    const candidates: Array<{ count: number; event: NodeTimelineEvent | null }> = [];
    if (filters.events.launch) candidates.push({ count: bucket.counts.launch, event: bucket.representatives.launch });
    if (filters.events.stop_success) candidates.push({ count: bucket.counts.stop_success, event: bucket.representatives.stop_success });
    if (filters.events.timeout_stop) candidates.push({ count: bucket.counts.timeout_stop, event: bucket.representatives.timeout_stop });
    if (filters.events.reboot) candidates.push({ count: bucket.counts.reboot, event: bucket.representatives.reboot });
    if (filters.events.other) candidates.push({ count: bucket.counts.other, event: bucket.representatives.other });
    const midpointMs = (bucket.start_ms + bucket.end_ms) / 2;
    const event = candidates.reduce<NodeTimelineEvent | null>((current, candidate) => (
      candidate.count > 0 && candidate.event && isCloserTimelineEventRepresentative(candidate.event, current, midpointMs)
        ? candidate.event
        : current
    ), null);
    return {
      index: bucket.index,
      startMs: bucket.start_ms,
      endMs: bucket.end_ms,
      count: candidates.reduce((total, candidate) => total + candidate.count, 0),
      event,
    };
  });
}

export function timelineEventSummaryCountForFilters(
  summary: NodeTimelineEventSummaryResponse | null,
  filters: TimelineFilters,
): number {
  if (!summary) return 0;
  return (filters.events.launch ? summary.counts.launch : 0)
    + (filters.events.stop_success ? summary.counts.stop_success : 0)
    + (filters.events.timeout_stop ? summary.counts.timeout_stop : 0)
    + (filters.events.reboot ? summary.counts.reboot : 0)
    + (filters.events.other ? summary.counts.other : 0);
}

export function historyEventClass(kind: string | null): string {
  if (kind === "launch") return "event-launch";
  if (kind === "stop_success") return "event-stop-success";
  if (kind === "timeout_stop") return "event-timeout-stop";
  if (kind === "reboot") return "event-reboot";
  return "event-other";
}

export function nodeTimelinePointLabel(event: NodeTimelineEvent): string {
  if (event.timeline_kind === "launch") return "启动";
  if (event.timeline_kind === "stop_success") return "停止";
  if (event.timeline_kind === "timeout_stop") return "超时";
  if (event.timeline_kind === "reboot") return "卡死重启";
  return event.label;
}

export function formatTimelineEventDailyOccurrence(event: NodeTimelineEvent, now = new Date()): string {
  const index = event.daily_occurrence_index;
  if (index == null || !Number.isInteger(index) || index <= 0) return "";
  const today = toDateInputValue(new Date(event.created_at)) === toDateInputValue(now);
  return `${today ? "今日" : "当日"}第 ${index} 次`;
}

export function nodeTimelineEventTitle(event: NodeTimelineEvent): string {
  const parts = [
    nodeTimelinePointLabel(event),
    formatTimelineEventDailyOccurrence(event),
    formatDateTime(event.created_at),
    nodeTimelineEventDisplayText(event),
  ];
  const screenshotText = nodeEventScreenshotText(event);
  if (screenshotText) parts.push(`截图 ${screenshotText}`);
  return parts.filter(Boolean).join(" · ");
}

export function hitTimelineEventBucket(
  clientX: number,
  trackRect: Pick<DOMRect, "left" | "width">,
  buckets: readonly TimelineEventVisualBucket[],
  bucketCount: number,
): TimelineEventVisualBucket | null {
  const offset = clientX - trackRect.left;
  if (trackRect.width <= 0 || bucketCount <= 0 || offset < 0 || offset > trackRect.width) return null;
  const bucketWidth = trackRect.width / bucketCount;
  const radius = Math.max(14, bucketWidth / 2 + 6);
  let nearest: TimelineEventVisualBucket | null = null;
  let bestDistance = Infinity;
  for (const bucket of buckets) {
    if (!bucket.event || bucket.count <= 0) continue;
    const distance = Math.abs(offset - (bucket.index + 0.5) * bucketWidth);
    if (distance <= radius && distance < bestDistance) {
      bestDistance = distance;
      nearest = bucket;
    }
  }
  return nearest;
}

export function timelineNaturalDayRange(
  kind: TimelineNaturalRange,
  nowMs = Date.now(),
  latestCapturedAt = 0,
): TimelineFixedRange {
  const now = new Date(nowMs);
  const year = now.getFullYear();
  const month = now.getMonth();
  const day = now.getDate();
  const dayOffset = kind === "7d" ? 6 : kind === "3d" ? 2 : kind === "yesterday" ? 1 : 0;
  const startMs = new Date(year, month, day - dayOffset).getTime();
  const endCap = new Date(year, month, day + (kind === "yesterday" ? 0 : 1)).getTime() - 1;
  const endMs = kind === "yesterday" ? endCap : Math.min(endCap, Math.max(nowMs, latestCapturedAt, startMs + 60_000));
  return { kind, startMs, endMs };
}

export function screenshotHistoryPosition(item: ScreenshotHistoryItem, startMs: number, endMs: number): number {
  return clamp(((item.captured_at_ms - startMs) / Math.max(1, endMs - startMs)) * 100, 0, 100);
}

export function precisionTimelineHalfWindowMs(timelineSpanMs: number): number {
  if (!Number.isFinite(timelineSpanMs) || timelineSpanMs <= 0) return PRECISION_TIMELINE_LONG_HALF_WINDOW_MS;
  if (timelineSpanMs <= 60 * 60 * 1000) return PRECISION_TIMELINE_SHORT_HALF_WINDOW_MS;
  if (timelineSpanMs <= 6 * 60 * 60 * 1000) return PRECISION_TIMELINE_MEDIUM_HALF_WINDOW_MS;
  return PRECISION_TIMELINE_LONG_HALF_WINDOW_MS;
}

export function precisionTimelineWindow(
  centerMs: number,
  timelineSpanMs: number,
): { startMs: number; endMs: number } {
  const halfWindowMs = precisionTimelineHalfWindowMs(timelineSpanMs);
  return {
    startMs: centerMs - halfWindowMs,
    endMs: centerMs + halfWindowMs,
  };
}

export function pointIsInsideRect(
  clientX: number,
  clientY: number,
  rect: { left: number; right: number; top: number; bottom: number },
): boolean {
  return clientX >= rect.left && clientX <= rect.right && clientY >= rect.top && clientY <= rect.bottom;
}

export function timelineRatioFromClientX(clientX: number, left: number, width: number): number {
  return clamp((clientX - left) / Math.max(1, width), 0, 1);
}

export function timelineTimeFromClientX(
  clientX: number,
  left: number,
  width: number,
  startMs: number,
  endMs: number,
): number {
  return startMs + timelineRatioFromClientX(clientX, left, width) * (endMs - startMs);
}

export function precisionItemsForWindow(
  items: ScreenshotHistoryItem[],
  startMs: number,
  endMs: number,
): ScreenshotHistoryItem[] {
  return items
    .filter((item) => item.captured_at_ms >= startMs && item.captured_at_ms <= endMs)
    .sort((left, right) => left.captured_at_ms - right.captured_at_ms);
}

export function precisionSelectionTargets(
  items: ScreenshotHistoryItem[],
  events: NodeTimelineEvent[],
  associationItems: ScreenshotHistoryItem[] = items,
): TimelineSelectionTarget[] {
  const sortedAssociationItems = sortScreenshotHistoryItems(associationItems);
  const screenshotTargets: TimelineSelectionTarget[] = items.map((item) => ({
    kind: "screenshot",
    key: `screenshot:${item.id}`,
    timeMs: item.captured_at_ms,
    item,
    event: null,
    previewItem: item,
  }));
  const eventTargets: TimelineSelectionTarget[] = events
    .map((event): TimelineSelectionTarget | null => {
      const timeMs = new Date(event.created_at).getTime();
      if (!Number.isFinite(timeMs)) return null;
      return {
        kind: "event",
        key: `event:${event.id}`,
        timeMs,
        item: null,
        event,
        previewItem: previewItemForTimelineEventFromSortedItems(event, sortedAssociationItems),
      };
    })
    .filter((target): target is TimelineSelectionTarget => target !== null);

  return [...screenshotTargets, ...eventTargets].sort((left, right) => (
    left.timeMs - right.timeMs
      || Number(left.kind === "event") - Number(right.kind === "event")
      || left.key.localeCompare(right.key)
  ));
}

export function createTimelineSelectionIndex(targets: TimelineSelectionTarget[]): TimelineSelectionIndex {
  const all = [...targets].sort(compareTimelineSelectionTargets);
  return {
    all,
    screenshots: all.filter(
      (target): target is Extract<TimelineSelectionTarget, { kind: "screenshot" }> => target.kind === "screenshot",
    ),
    events: all.filter(
      (target): target is Extract<TimelineSelectionTarget, { kind: "event" }> => target.kind === "event",
    ),
  };
}

export function nearestTimelineSelectionTargetFromIndex(
  index: TimelineSelectionIndex,
  targetMs: number,
  preferredKind?: TimelineSelectionTarget["kind"],
): TimelineSelectionTarget | null {
  const preferredTargets = preferredKind === "screenshot" ? index.screenshots : index.events;
  const candidates = preferredKind && preferredTargets.length > 0 ? preferredTargets : index.all;
  return nearestSortedByTime(candidates, targetMs, (target) => target.timeMs);
}

export function nearestTimelineSelectionTarget(
  targets: TimelineSelectionTarget[],
  targetMs: number,
  preferredKind?: TimelineSelectionTarget["kind"],
): TimelineSelectionTarget | null {
  const preferredTargets = preferredKind ? targets.filter((target) => target.kind === preferredKind) : targets;
  const candidates = preferredTargets.length > 0 ? preferredTargets : targets;
  return nearestSortedByTime(candidates, targetMs, (target) => target.timeMs);
}

export function previewItemForTimelineEvent(event: NodeTimelineEvent, items: ScreenshotHistoryItem[]): ScreenshotHistoryItem | null {
  return previewItemForTimelineEventFromSortedItems(event, sortScreenshotHistoryItems(items));
}

export function mergeScreenshotHistoryPages(
  currentItems: ScreenshotHistoryItem[],
  incomingItems: ScreenshotHistoryItem[],
): ScreenshotHistoryItem[] {
  const itemsById = new Map<string, ScreenshotHistoryItem>();
  for (const item of currentItems) itemsById.set(item.id, item);
  for (const item of incomingItems) itemsById.set(item.id, item);
  return [...itemsById.values()].sort(compareScreenshotHistoryItems);
}

export function mergeTimelineEventPages(
  currentEvents: NodeTimelineEvent[],
  incomingEvents: NodeTimelineEvent[],
): NodeTimelineEvent[] {
  const eventsById = new Map<string, NodeTimelineEvent>();
  for (const event of currentEvents) eventsById.set(event.id, event);
  for (const event of incomingEvents) eventsById.set(event.id, event);
  return [...eventsById.values()].sort((left, right) => (
    new Date(left.created_at).getTime() - new Date(right.created_at).getTime()
      || left.id.localeCompare(right.id)
  ));
}

export class ObjectUrlLruCache {
  readonly maxEntries: number;
  private readonly revokeObjectUrl: (url: string) => void;
  private readonly entries = new Map<string, string | null>();

  constructor(
    maxEntries = SCREENSHOT_THUMBNAIL_CACHE_LIMIT,
    revokeObjectUrl: (url: string) => void = defaultRevokeObjectUrl,
  ) {
    this.maxEntries = Number.isFinite(maxEntries) ? Math.max(1, Math.floor(maxEntries)) : SCREENSHOT_THUMBNAIL_CACHE_LIMIT;
    this.revokeObjectUrl = revokeObjectUrl;
  }

  get size(): number {
    return this.entries.size;
  }

  get(key: string): string | null | undefined {
    const value = this.entries.get(key);
    if (value === undefined && !this.entries.has(key)) return undefined;
    this.entries.delete(key);
    this.entries.set(key, value ?? null);
    return value;
  }

  has(key: string): boolean {
    return this.entries.has(key);
  }

  set(key: string, value: string | null): void {
    if (this.entries.has(key)) {
      const previous = this.entries.get(key);
      this.entries.delete(key);
      if (previous && previous !== value) this.revokeObjectUrl(previous);
    }
    this.entries.set(key, value);
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.entries().next().value as [string, string | null] | undefined;
      if (!oldest) break;
      this.entries.delete(oldest[0]);
      if (oldest[1]) this.revokeObjectUrl(oldest[1]);
    }
  }

  delete(key: string): boolean {
    if (!this.entries.has(key)) return false;
    const value = this.entries.get(key);
    this.entries.delete(key);
    if (value) this.revokeObjectUrl(value);
    return true;
  }

  clear(): void {
    for (const value of this.entries.values()) {
      if (value) this.revokeObjectUrl(value);
    }
    this.entries.clear();
  }
}

function previewItemForTimelineEventFromSortedItems(
  event: NodeTimelineEvent,
  sortedItems: ScreenshotHistoryItem[],
): ScreenshotHistoryItem | null {
  if (sortedItems.length === 0) return null;
  if (payloadBoolean(event.payload, "preview_uploaded") === false) return null;
  const screenshotCapturedAt = payloadString(event.payload, "screenshot_captured_at");
  const screenshotName = payloadString(event.payload, "screenshot_name");
  const targetMs = new Date(screenshotCapturedAt || event.created_at).getTime();
  if (!Number.isFinite(targetMs)) return null;
  const item = nearestSortedScreenshotHistoryItem(sortedItems, targetMs);
  if (!item) return null;
  const hasExplicitScreenshot = Boolean(screenshotCapturedAt || screenshotName || payloadBoolean(event.payload, "preview_uploaded") === true);
  const toleranceMs = hasExplicitScreenshot ? 5 * 60 * 1000 : 60 * 1000;
  return Math.abs(item.captured_at_ms - targetMs) <= toleranceMs ? item : null;
}

export function formatTimelineTick(value: number): string {
  return new Date(value).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function timelineEventTimes(events: NodeTimelineEvent[]): number[] {
  return events
    .filter((event) => timelineEventFilterGroup(event))
    .map((event) => new Date(event.created_at).getTime())
    .filter((time) => Number.isFinite(time));
}

type NormalizedTimelineBucketRange = {
  startMs: number;
  endMs: number;
  bucketCount: number;
  bucketDurationMs: number;
};

function normalizeTimelineBucketRange(
  startMs: number,
  endMs: number,
  bucketCount: number,
): NormalizedTimelineBucketRange {
  const safeStartMs = Number.isFinite(startMs) ? startMs : 0;
  const safeEndMs = Number.isFinite(endMs) && endMs > safeStartMs ? endMs : safeStartMs + 1;
  const safeBucketCount = Number.isFinite(bucketCount)
    ? clamp(Math.floor(bucketCount), 1, TIMELINE_BUCKET_MAX_COUNT)
    : 1;
  return {
    startMs: safeStartMs,
    endMs: safeEndMs,
    bucketCount: safeBucketCount,
    bucketDurationMs: (safeEndMs - safeStartMs) / safeBucketCount,
  };
}

function timelineBucketIndex(timeMs: number, range: NormalizedTimelineBucketRange): number | null {
  if (timeMs < range.startMs || timeMs > range.endMs) return null;
  if (timeMs === range.endMs) return range.bucketCount - 1;
  return Math.min(
    range.bucketCount - 1,
    Math.floor((timeMs - range.startMs) / range.bucketDurationMs),
  );
}

function isCloserScreenshotRepresentative(
  candidate: ScreenshotHistoryItem,
  current: ScreenshotHistoryItem | null,
  midpointMs: number,
): boolean {
  if (!current) return true;
  const candidateDistance = Math.abs(candidate.captured_at_ms - midpointMs);
  const currentDistance = Math.abs(current.captured_at_ms - midpointMs);
  return candidateDistance < currentDistance
    || (candidateDistance === currentDistance && candidate.captured_at_ms < current.captured_at_ms)
    || (
      candidateDistance === currentDistance
      && candidate.captured_at_ms === current.captured_at_ms
      && candidate.id.localeCompare(current.id) < 0
    );
}

function isCloserTimelineEventRepresentative(
  candidate: NodeTimelineEvent,
  current: NodeTimelineEvent | null,
  midpointMs: number,
): boolean {
  if (!current) return true;
  const candidateTimeMs = new Date(candidate.created_at).getTime();
  const currentTimeMs = new Date(current.created_at).getTime();
  const candidateDistance = Math.abs(candidateTimeMs - midpointMs);
  const currentDistance = Math.abs(currentTimeMs - midpointMs);
  return candidateDistance < currentDistance
    || (candidateDistance === currentDistance && candidateTimeMs < currentTimeMs)
    || (
      candidateDistance === currentDistance
      && candidateTimeMs === currentTimeMs
      && candidate.id.localeCompare(current.id) < 0
    );
}

function compareScreenshotHistoryItems(left: ScreenshotHistoryItem, right: ScreenshotHistoryItem): number {
  return left.captured_at_ms - right.captured_at_ms || left.id.localeCompare(right.id);
}

function sortScreenshotHistoryItems(items: ScreenshotHistoryItem[]): ScreenshotHistoryItem[] {
  return [...items].sort(compareScreenshotHistoryItems);
}

function compareTimelineSelectionTargets(left: TimelineSelectionTarget, right: TimelineSelectionTarget): number {
  return left.timeMs - right.timeMs
    || Number(left.kind === "event") - Number(right.kind === "event")
    || left.key.localeCompare(right.key);
}

function nearestSortedScreenshotHistoryItem(
  sortedItems: ScreenshotHistoryItem[],
  targetMs: number,
): ScreenshotHistoryItem | null {
  return nearestSortedByTime(sortedItems, targetMs, (item) => item.captured_at_ms);
}

function nearestSortedByTime<T>(
  sortedItems: T[],
  targetMs: number,
  timeForItem: (item: T) => number,
): T | null {
  if (sortedItems.length === 0) return null;
  if (!Number.isFinite(targetMs)) return sortedItems[0];
  let low = 0;
  let high = sortedItems.length;
  while (low < high) {
    const middle = low + Math.floor((high - low) / 2);
    if (timeForItem(sortedItems[middle]) < targetMs) low = middle + 1;
    else high = middle;
  }
  if (low === 0) return sortedItems[0];
  if (low === sortedItems.length) return sortedItems[sortedItems.length - 1];
  const before = sortedItems[low - 1];
  const after = sortedItems[low];
  return targetMs - timeForItem(before) <= timeForItem(after) - targetMs ? before : after;
}

function defaultRevokeObjectUrl(url: string): void {
  if (typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(url);
  }
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}
