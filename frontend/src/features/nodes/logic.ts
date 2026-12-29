import type { UIEvent } from "react";
import type {
  NodeActiveOps,
  NodeInfo,
  NodeEventsResponse,
  NodePreviewHealth,
  NodeProxyInfo,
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
import { maskIpsInText } from "../shared/privacy";
import {
  mergeNodeTimelineEvents,
  nodeEventScreenshotText,
  nodeTimelineEventDisplayText,
  payloadBoolean,
  payloadString,
} from "../events/formatters";
import { isActiveNode, nodeIdentity } from "./utils";

export type NodeAction = "launch" | "quit" | "reboot";
export type NodeSortMode = "attention" | "running";
export type NodeStatusFilter = "all" | "running" | "stopped" | "abnormal";
export type NodeRunStateCounts = {
  all: number;
  running: number;
  stopped: number;
  abnormal: number;
};
export type NodeProxyEgressOption = {
  id: string;
  label: string;
};
export type NodeProxyFilterValue =
  | "all"
  | "fallback"
  | "unavailable"
  | "unbound"
  | `egress:${string}`
  | `egress-id:${string}`;
export type BatchWindowScope = "daily" | "today" | "tomorrow" | "custom";
export type NodeRuntimeMetricGroup = RuntimeMetricsGroup & { nodeMetric: RuntimeMetricsGroup["nodes"][number] };

export const SCREENSHOT_HISTORY_REFRESH_MS = 15000;
export const NODE_EVENTS_PAGE_SIZE = 100;
const NODE_EVENTS_POLL_LIMIT = 500;

type NodeEventContinuation = { cursor: string } | { before: string };
type NodeEventFeed = {
  events: NodeTimelineEvent[];
  boundaries: ReadonlyMap<string, NodeEventContinuation>;
  next: NodeEventContinuation | null;
};

export const EMPTY_NODE_EVENT_FEED: NodeEventFeed = { events: [], boundaries: new Map(), next: null };

export function updateNodeEventFeed(
  current: NodeEventFeed, page: NodeEventsResponse, mode: "poll" | "older",
): { feed: NodeEventFeed; invalidateOlder: boolean } {
  const tail = page.events.at(-1);
  const next = page.has_more
    ? page.next_cursor ? { cursor: page.next_cursor } : page.next_before ? { before: page.next_before } : null
    : null;
  const currentIds = new Set(current.events.map((event) => event.id));
  const replace = mode === "poll" && (!page.has_more || !page.events.some((event) => currentIds.has(event.id)));
  const boundaries = new Map(replace ? [] : current.boundaries);
  if (tail && next) boundaries.set(tail.id, next);
  if (replace) return { feed: { events: page.events, boundaries, next }, invalidateOlder: true };
  if (mode === "older") {
    return { feed: { events: mergeNodeTimelineEvents(current.events, page.events), boundaries, next }, invalidateOlder: false };
  }

  let events = mergeNodeTimelineEvents(page.events, current.events);
  if (events.length > NODE_EVENTS_POLL_LIMIT && events.length > current.events.length) {
    // Only cut where the API gave us a cursor for the exact tail, including ties by timestamp.
    let end = NODE_EVENTS_POLL_LIMIT;
    while (end > 0 && !boundaries.has(events[end - 1].id)) end -= 1;
    events = events.slice(0, end);
    const retainedIds = new Set(events.map((event) => event.id));
    for (const id of boundaries.keys()) if (!retainedIds.has(id)) boundaries.delete(id);
    const retainedTail = events.at(-1);
    return {
      feed: { events, boundaries, next: retainedTail ? boundaries.get(retainedTail.id) ?? null : null },
      invalidateOlder: true,
    };
  }
  return { feed: { events, boundaries, next: current.next }, invalidateOlder: false };
}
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
export const EVENT_SCREENSHOT_MAGNET_RADIUS_PX = 7;
export const UPPER_TIMELINE_HIT_RADIUS_PX = 18;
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
  const running = isNodeActiveOrOpsForDisplay(node);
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

export function isNodeRunningForDisplay(node: Pick<NodeInfo, "status" | "state">): boolean {
  return node.status === true || isActiveNode(node);
}

export function isNodeOpsRecoveryRequired(node: Pick<NodeInfo, "active_ops">): boolean {
  return node.active_ops?.state === "recovery_required";
}

export function isNodeOpsActive(node: Pick<NodeInfo, "active_ops">): boolean {
  const state = node.active_ops?.state;
  return state === "running" || state === "queued" || state === "recovery_required";
}

export function isNodeOpsRunning(node: Pick<NodeInfo, "active_ops">): boolean {
  const ops = node.active_ops;
  if (!ops || ops.state !== "running") return false;
  const phase = (ops.phase ?? "").trim();
  return phase !== "queued" && phase !== "awaiting_slot";
}

export function isNodeOpsOccupying(node: Pick<NodeInfo, "active_ops">): boolean {
  return isNodeOpsRunning(node) || isNodeOpsRecoveryRequired(node);
}

export function isNodeActiveOrOpsForDisplay(
  node: Pick<NodeInfo, "status" | "state" | "active_ops">,
): boolean {
  return isNodeRunningForDisplay(node) || isNodeOpsRunning(node);
}

const NODE_ACTIVE_OPS_SHORT_KIND_LABELS: Record<string, string> = {
  executor_script_push: "推送脚本",
  executor_config_push: "推送配置",
  apk_install: "APK 安装",
  proxy_bind: "代理绑定",
  guest_trim: "客机裁剪",
  disk_compact: "硬盘瘦身",
  disk_audit: "磁盘审计",
  vm_clone_batch: "复制实例",
  vm_remove: "删除实例",
};

export function formatNodeActiveOpsLabel(ops: NodeActiveOps | null | undefined): string | null {
  if (!ops) return null;
  const kind = ops.kind.trim();
  const state = ops.state.trim();
  const phase = ops.phase.trim();
  if (!kind || (state !== "queued" && state !== "running" && state !== "recovery_required")) return null;
  if (state === "recovery_required") {
    if (kind === "account_login") return "自动登号 · 待恢复";
    const shortKind = NODE_ACTIVE_OPS_SHORT_KIND_LABELS[kind];
    return shortKind ? `${shortKind} · 待恢复` : "运维维护 · 待恢复";
  }
  const isQueued = state === "queued" || phase === "queued" || phase === "awaiting_slot";
  if (kind === "account_login") {
    if (isQueued) return "自动登号排队中";
    if (phase === "launching_game") return "自动登号 · 启动游戏";
    if (phase === "detecting_login_state") return "自动登号 · 检测登录态";
    if (phase === "running_step" || phase.startsWith("step:")) return "自动登号 · 执行步骤";
    if (phase === "waiting_challenge") return "自动登号 · 等验证码";
    if (phase === "waiting_manual") return "自动登号 · 待人工接管";
    if (phase === "resumed_after_manual") return "自动登号 · 继续执行";
    if (phase === "manual_confirmed") return "自动登号 · 确认成功";
    if (phase === "settling") return "自动登号 · 登录落盘";
    return "自动登号中";
  }
  const shortKind = NODE_ACTIVE_OPS_SHORT_KIND_LABELS[kind];
  if (shortKind) {
    return isQueued ? `${shortKind}排队中` : `${shortKind}中`;
  }
  return isQueued ? "运维排队中" : "运维维护中";
}

export function canOpenNodeLivePreview(
  node: Pick<NodeInfo, "status" | "state" | "active_ops">,
): boolean {
  return isNodeRunningForDisplay(node) || Boolean(node.active_ops?.live_preview_available);
}

export function isNodeAbnormalForDisplay(node: Pick<NodeInfo, "attention_level">): boolean {
  return node.attention_level === "critical" || node.attention_level === "warning";
}

export function countNodesByRunState(nodes: readonly NodeInfo[]): NodeRunStateCounts {
  let running = 0;
  let abnormal = 0;
  for (const node of nodes) {
    if (isNodeActiveOrOpsForDisplay(node)) running += 1;
    if (isNodeAbnormalForDisplay(node)) abnormal += 1;
  }
  return {
    all: nodes.length,
    running,
    stopped: nodes.length - running,
    abnormal,
  };
}

export function filterNodesByStatus(nodes: readonly NodeInfo[], statusFilter: NodeStatusFilter): NodeInfo[] {
  if (statusFilter === "all") return [...nodes];
  if (statusFilter === "running") return nodes.filter((node) => isNodeActiveOrOpsForDisplay(node));
  if (statusFilter === "stopped") return nodes.filter((node) => !isNodeActiveOrOpsForDisplay(node));
  return nodes.filter((node) => isNodeAbnormalForDisplay(node));
}

export function partitionNodesByRunState(nodes: readonly NodeInfo[]): { running: NodeInfo[]; stopped: NodeInfo[] } {
  const running: NodeInfo[] = [];
  const stopped: NodeInfo[] = [];
  for (const node of nodes) {
    if (isNodeActiveOrOpsForDisplay(node)) running.push(node);
    else stopped.push(node);
  }
  return { running, stopped };
}

export function formatNodeCardRibbonText(activeNode: boolean, attentionLevel: NodeInfo["attention_level"]): string {
  if (activeNode) {
    if (attentionLevel === "critical") return "重点处理";
    if (attentionLevel === "warning") return "需要留意";
    return "运行中";
  }
  if (attentionLevel === "critical") return "未启动 · 重点处理";
  if (attentionLevel === "warning") return "未启动 · 需要留意";
  return "未启动";
}

export async function decodeCurrentPreview(url: string, isCurrent: () => boolean, commit: () => void) {
  let committed = false;
  try {
    if (!isCurrent()) return;
    const image = new Image();
    image.src = url;
    await image.decode();
    if (!isCurrent()) return;
    commit();
    committed = true;
  } finally {
    if (!committed) URL.revokeObjectURL(url);
  }
}


export function isCurrentRunPreviewAvailable(
  node: Pick<NodeInfo, "state" | "current_run_started_at">,
  previewHealth: Pick<NodePreviewHealth, "running" | "state" | "latest_file_mtime" | "current_run_started_at" | "is_current_run_preview"> | null | undefined,
): boolean {
  if (!isActiveNode(node)) return true;
  if (previewHealth?.running === false || previewHealth?.state === "not_running") return false;
  if (node.current_run_started_at && node.current_run_started_at !== previewHealth?.current_run_started_at) return false;
  if (typeof previewHealth?.is_current_run_preview === "boolean") {
    return previewHealth.is_current_run_preview;
  }
  const latestMtime = previewHealth?.latest_file_mtime;
  const runStartedAt = node.current_run_started_at ?? previewHealth?.current_run_started_at;
  if (!latestMtime || !runStartedAt) return false;
  const latestMs = Date.parse(latestMtime);
  const startedMs = Date.parse(runStartedAt);
  if (!Number.isFinite(latestMs) || !Number.isFinite(startedMs)) return false;
  return latestMs >= startedMs;
}

export function formatAutoRebootBackoff(
  node: Pick<NodeInfo, "core_auto_reboot_backoff_until" | "core_auto_reboot_fuse_count">,
  nowMs = Date.now(),
): string | null {
  const raw = node.core_auto_reboot_backoff_until;
  if (!raw) return null;
  const untilMs = Date.parse(raw);
  if (!Number.isFinite(untilMs) || untilMs <= nowMs) return null;
  const formatted = formatDateTime(raw);
  const count = node.core_auto_reboot_fuse_count;
  if (typeof count === "number" && Number.isFinite(count) && count > 0) {
    return `${formatted}（已熔断 ${Math.floor(count)} 次）`;
  }
  return formatted;
}

export function isNodeProxyUnavailableOrOffline(proxy: NodeProxyInfo): boolean {
  return (
    proxy.health_state === "offline"
    || proxy.health_state === "unavailable"
    || proxy.health_state === "unhealthy"
    || proxy.health_state === "degraded"
    || proxy.health_state === "disabled"
    || proxy.gateway_state === "offline"
    || proxy.gateway_state === "error"
    || Boolean(proxy.unavailable_reason)
  );
}

function nodeProxyEgressSlots(
  proxy: NodeProxyInfo,
): Array<{ id: string; label: string }> {
  const slots: Array<{ id: string; label: string }> = [];
  const pairs: ReadonlyArray<[string | null | undefined, string | null | undefined]> = [
    [proxy.pinned_egress_id, proxy.pinned_egress_name],
    [proxy.primary_egress_id, proxy.primary_egress_name],
    [proxy.active_egress_id, proxy.active_egress_name],
  ];
  for (const [rawId, rawName] of pairs) {
    const trimmedId = (rawId ?? "").trim();
    const trimmedName = (rawName ?? "").trim();
    const id = trimmedId || trimmedName;
    const label = trimmedName || trimmedId;
    if (id) {
      slots.push({ id, label });
    }
  }
  return slots;
}

export function nodeProxyMatchesEgressId(proxy: NodeProxyInfo, targetId: string): boolean {
  const target = targetId.trim();
  if (!target) return false;
  return nodeProxyEgressSlots(proxy).some((slot) => slot.id === target);
}

export function nodeProxyMatchesEgressName(proxy: NodeProxyInfo, targetName: string): boolean {
  const target = targetName.trim();
  if (!target) return false;
  return nodeProxyEgressSlots(proxy).some((slot) => slot.label === target);
}

export function nodeProxyMatchesSearchQuery(proxy: NodeProxyInfo, normalizedQuery: string): boolean {
  return String(proxy.port).includes(normalizedQuery)
    || (proxy.pinned_egress_name ?? "").toLowerCase().includes(normalizedQuery)
    || (proxy.pinned_egress_id ?? "").toLowerCase().includes(normalizedQuery)
    || (proxy.active_egress_name ?? "").toLowerCase().includes(normalizedQuery)
    || (proxy.primary_egress_name ?? "").toLowerCase().includes(normalizedQuery)
    || (proxy.active_egress_id ?? "").toLowerCase().includes(normalizedQuery)
    || (proxy.primary_egress_id ?? "").toLowerCase().includes(normalizedQuery);
}

export function collectNodeProxyEgressOptions(nodes: readonly NodeInfo[]): NodeProxyEgressOption[] {
  const byId = new Map<string, string>();
  for (const node of nodes) {
    const proxy = node.proxy;
    if (!proxy) continue;
    for (const slot of nodeProxyEgressSlots(proxy)) {
      const existing = byId.get(slot.id);
      if (existing === undefined || (existing === slot.id && slot.label !== slot.id)) {
        byId.set(slot.id, slot.label);
      }
    }
  }
  return Array.from(byId.entries())
    .map(([id, label]) => ({ id, label }))
    .sort((left, right) => left.label.localeCompare(right.label, "zh-CN") || left.id.localeCompare(right.id));
}

export function formatNodeProxyEgressOptionLabel(
  option: NodeProxyEgressOption,
  allOptions: readonly NodeProxyEgressOption[],
  privacyMode: boolean,
): string {
  const maskedLabel = maskIpsInText(option.label, privacyMode);
  const hasDuplicateLabel = allOptions.some((item) => item.id !== option.id && item.label === option.label);
  return hasDuplicateLabel ? `${maskedLabel} (${option.id})` : maskedLabel;
}

export function collectNodeProxyEgressNames(nodes: readonly NodeInfo[]): string[] {
  const names = new Set<string>();
  for (const node of nodes) {
    const proxy = node.proxy;
    if (!proxy) continue;
    for (const slot of nodeProxyEgressSlots(proxy)) {
      if (slot.label) names.add(slot.label);
    }
  }
  return Array.from(names).sort((left, right) => left.localeCompare(right, "zh-CN"));
}

export function resolveNodeProxyFilter(
  filter: NodeProxyFilterValue,
  egressOptions: readonly (NodeProxyEgressOption | string)[],
): NodeProxyFilterValue {
  if (filter.startsWith("egress-id:")) {
    const target = filter.slice("egress-id:".length);
    const matched = egressOptions.some((item) => (typeof item === "string" ? item === target : item.id === target));
    if (!matched) return "all";
  } else if (filter.startsWith("egress:")) {
    const target = filter.slice("egress:".length);
    const matched = egressOptions.some((item) => (
      typeof item === "string" ? item === target : item.label === target || item.id === target
    ));
    if (!matched) return "all";
  }
  return filter;
}

export function nodeMatchesProxyFilter(node: NodeInfo, filter: NodeProxyFilterValue): boolean {
  if (filter === "all") return true;
  if (filter === "unbound") return node.proxy == null;
  const proxy = node.proxy;
  if (!proxy) return false;
  if (filter === "fallback") return proxy.is_fallback;
  if (filter === "unavailable") return isNodeProxyUnavailableOrOffline(proxy);
  if (filter.startsWith("egress-id:")) {
    return nodeProxyMatchesEgressId(proxy, filter.slice("egress-id:".length));
  }
  return nodeProxyMatchesEgressName(proxy, filter.slice("egress:".length));
}

export function formatNodeProxyFilterLabel(
  filter: NodeProxyFilterValue,
  privacyMode: boolean,
  egressOptions: readonly NodeProxyEgressOption[] = [],
): string {
  if (filter === "all") return "全部代理";
  if (filter === "fallback") return "仅回退中";
  if (filter === "unavailable") return "不可用/离线";
  if (filter === "unbound") return "未绑定";
  if (filter.startsWith("egress-id:")) {
    const targetId = filter.slice("egress-id:".length);
    if (!targetId) return "全部代理";
    const matched = egressOptions.find((item) => item.id === targetId);
    if (matched) {
      return formatNodeProxyEgressOptionLabel(matched, egressOptions, privacyMode);
    }
    return maskIpsInText(targetId, privacyMode);
  }
  if (filter.startsWith("egress:")) {
    const egressName = filter.slice("egress:".length);
    return egressName ? maskIpsInText(egressName, privacyMode) : "全部代理";
  }
  return "全部代理";
}

export function nodeMatchesSearchQuery(node: NodeInfo, query: string): boolean {
  const text = query.trim();
  if (!text) return true;
  const normalizedText = text.toLowerCase();
  if (/^:\d+$/.test(normalizedText)) {
    const portPart = normalizedText.slice(1);
    return node.proxy != null && String(node.proxy.port).includes(portPart);
  }
  const identity = nodeIdentity(node).toLowerCase();
  const proxy = node.proxy;
  const proxyMatches = proxy != null && nodeProxyMatchesSearchQuery(proxy, normalizedText);
  if (/^[a-z0-9_-]+:\d+$/.test(normalizedText)) {
    return identity === normalizedText || proxyMatches;
  }
  return node.index.toString().includes(normalizedText)
    || identity.includes(normalizedText)
    || node.name.toLowerCase().includes(normalizedText)
    || (node.plan_name ?? node.group_name ?? "").toLowerCase().includes(normalizedText)
    || (node.plan_id ?? node.group_id ?? "").toLowerCase().includes(normalizedText)
    || proxyMatches;
}

export function filterNodes(
  nodes: readonly NodeInfo[],
  query: string,
  proxyFilter: NodeProxyFilterValue = "all",
): NodeInfo[] {
  return nodes.filter((node) => nodeMatchesProxyFilter(node, proxyFilter) && nodeMatchesSearchQuery(node, query));
}

function formatCompactProxyLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "";
  const formatted = ms < 10 ? ms.toFixed(1) : String(Math.round(ms));
  return `${formatted}ms`;
}

function formatDetailProxyLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "";
  const formatted = ms < 10 ? ms.toFixed(1) : String(Math.round(ms));
  return `${formatted} ms`;
}

export function formatProxyHealthReason(
  reason: string | null | undefined,
  options: { consecutiveFailures?: number | null; privacyMode?: boolean } = {},
): string | null {
  const trimmed = typeof reason === "string" ? reason.trim() : "";
  if (!trimmed) return null;
  if (trimmed === "consecutive_tcp_failures") {
    const count = options.consecutiveFailures;
    return typeof count === "number" && Number.isFinite(count) && count > 0
      ? `连续 ${count} 次 TCP 失败`
      : "连续 TCP 失败";
  }
  if (trimmed === "recovering_from_failures") {
    return "恢复确认中";
  }
  if (trimmed === "udp_probe_failing") {
    return "UDP 探测异常";
  }
  if (trimmed === "sample_stale") {
    return "探测样本已过期";
  }
  if (trimmed === "probe_config_incomplete") {
    return "探针配置不完整";
  }
  if (trimmed === "no_samples") {
    return "暂无探测样本";
  }
  return maskIpsInText(trimmed, Boolean(options.privacyMode));
}

export function nodeProxyHealthLabel(proxy: NodeProxyInfo): string {
  if (!proxy.gateway_enabled || proxy.gateway_state === "disabled") return "网关已停用";
  if (proxy.gateway_state === "offline" || proxy.health_state === "offline") return "网关离线";
  if (proxy.gateway_state === "error") return "网关异常";
  if (proxy.gateway_state === "starting") return "网关启动中";
  switch (proxy.health_state) {
    case "healthy":
      return "健康";
    case "degraded":
      return "退化";
    case "unhealthy":
      return "探测异常";
    case "disabled":
      return "出口已禁用";
    case "unavailable":
      return "无可用出口";
    case "direct":
      return "本机直连";
    case "unknown":
      if (proxy.sample_stale) return "探测过期";
      if (proxy.health_reason === "probe_config_incomplete") return "配置缺失";
      return "待同步";
    default:
      return "待同步";
  }
}

export function formatNodeProxyBadge(
  proxy: NodeProxyInfo,
  privacyMode = false,
): {
  label: string;
  title: string;
  tone: "normal" | "warn" | "error" | "muted";
  squareTone: "green" | "yellow" | "orange" | "red" | "gray";
} {
  const portText = `:${proxy.port}`;
  const activeName = maskIpsInText(proxy.active_egress_name || proxy.active_egress_id || "", privacyMode);
  const primaryName = maskIpsInText(proxy.primary_egress_name || proxy.primary_egress_id || "", privacyMode);
  const effectiveLatencyMs = proxy.last_tcp_rtt_ms ?? proxy.last_latency_ms;
  const latencyText = proxy.health_state === "direct" ? "" : formatCompactProxyLatency(effectiveLatencyMs);
  const parts = [portText];
  let tone: "normal" | "warn" | "error" | "muted" = "normal";
  let squareTone: "green" | "yellow" | "orange" | "red" | "gray" = "green";

  if (!proxy.gateway_enabled || proxy.gateway_state === "disabled") {
    parts.push("已停用");
    tone = "muted";
    squareTone = "gray";
  } else if (proxy.gateway_state === "offline" || proxy.health_state === "offline") {
    parts.push("网关离线");
    tone = "error";
    squareTone = "red";
  } else if (proxy.gateway_state === "error") {
    parts.push("网关异常");
    tone = "error";
    squareTone = "red";
  } else if (proxy.gateway_state === "starting") {
    parts.push("网关启动中");
    tone = "warn";
    squareTone = "yellow";
  } else if (proxy.health_state === "unavailable" || proxy.unavailable_reason) {
    parts.push("无可用出口");
    tone = "error";
    squareTone = "red";
  } else if (proxy.health_state === "disabled") {
    parts.push(activeName ? `${activeName} · 已禁用` : "已禁用");
    tone = "muted";
    squareTone = "gray";
  } else if (proxy.is_fallback) {
    const target = proxy.active_egress_type === "direct" ? "直连" : (activeName || "备用");
    parts.push(`回退→${target}`);
    if (proxy.health_state === "unhealthy") {
      parts.push(latencyText || "异常");
      tone = "error";
      squareTone = "orange";
    } else if (proxy.health_state === "degraded") {
      parts.push(latencyText ? `${latencyText} 退化` : "退化");
      tone = "warn";
      squareTone = "yellow";
    } else {
      if (latencyText) parts.push(latencyText);
      tone = "warn";
      squareTone = "yellow";
    }
  } else if (proxy.active_egress_type === "direct" || proxy.health_state === "direct") {
    parts.push("直连");
    if (proxy.health_state === "direct") {
      tone = "normal";
      squareTone = "green";
    } else if (proxy.health_state === "healthy") {
      if (latencyText) parts.push(latencyText);
      tone = "normal";
      squareTone = "green";
    } else if (proxy.health_state === "degraded") {
      parts.push(latencyText ? `${latencyText} 退化` : "退化");
      tone = "warn";
      squareTone = "yellow";
    } else if (proxy.health_state === "unhealthy") {
      parts.push(latencyText ? `${latencyText} 异常` : "异常");
      tone = "warn";
      squareTone = "orange";
    } else {
      parts.push(proxy.sample_stale ? "探测过期" : proxy.health_reason === "probe_config_incomplete" ? "配置缺失" : "待探测");
      tone = "muted";
      squareTone = "gray";
    }
  } else if (proxy.health_state === "degraded") {
    parts.push(activeName || primaryName || "SOCKS5");
    parts.push(latencyText ? `${latencyText} 退化` : "退化");
    tone = "warn";
    squareTone = "yellow";
  } else if (proxy.health_state === "unhealthy") {
    parts.push(activeName || primaryName || "SOCKS5");
    parts.push(latencyText ? `${latencyText} 异常` : "异常");
    tone = "warn";
    squareTone = "orange";
  } else if (proxy.health_state === "unknown") {
    parts.push(activeName || primaryName || "待同步");
    if (proxy.sample_stale) {
      parts.push("探测过期");
    } else if (proxy.health_reason === "probe_config_incomplete") {
      parts.push("配置缺失");
    } else if (latencyText) {
      parts.push(latencyText);
    }
    tone = "muted";
    squareTone = "gray";
  } else {
    parts.push(activeName || primaryName || "SOCKS5");
    if (latencyText) parts.push(latencyText);
    tone = "normal";
    squareTone = "green";
  }

  const titleParts = [
    `端口 ${portText}`,
    `主出口 ${primaryName || "未分配"}`,
    `当前 ${proxy.active_egress_type === "direct" ? (activeName ? `直连 (${activeName})` : "直连") : (activeName || "无")}`,
    `状态 ${nodeProxyHealthLabel(proxy)}`,
  ];
  const reasonText = proxy.health_reason === "recovering_from_failures"
    ? "恢复确认中（首次 TCP 已成功，待第 2 次确认退出异常）"
    : formatProxyHealthReason(proxy.health_reason, { privacyMode });
  if (reasonText && !(proxy.health_state === "unknown" && (proxy.sample_stale || proxy.health_reason === "probe_config_incomplete"))) {
    titleParts.push(reasonText);
  }
  if (proxy.is_fallback) titleParts.push("回退中");
  if (proxy.status_stale) titleParts.push("快照陈旧");
  if (latencyText) titleParts.push(`延迟 ${latencyText}`);
  if (proxy.last_udp_ok != null || proxy.last_udp_rtt_ms != null) {
    titleParts.push(
      proxy.last_udp_ok === false
        ? "UDP 异常"
        : `UDP ${formatCompactProxyLatency(proxy.last_udp_rtt_ms) || "正常"}`,
    );
  }

  return {
    label: parts.join(" · "),
    title: maskIpsInText(titleParts.join(" · "), privacyMode),
    tone,
    squareTone,
  };
}

export function formatNodeProxyIssueSuffix(
  proxy: NodeProxyInfo | null | undefined,
  privacyMode = false,
): { label: string; title: string; tone: "warn" | "error" } | null {
  if (!proxy || !proxy.gateway_enabled || proxy.gateway_state === "disabled") {
    return null;
  }
  let label = "";
  let tone: "warn" | "error" | null = null;
  if (proxy.gateway_state === "offline" || proxy.health_state === "offline") {
    label = "代理离线";
    tone = "error";
  } else if (proxy.gateway_state === "error") {
    label = "代理异常";
    tone = "error";
  } else if (proxy.health_state === "unavailable" || proxy.unavailable_reason) {
    label = "无可用代理";
    tone = "error";
  } else if (proxy.is_fallback) {
    label = proxy.health_state === "unhealthy"
      ? "代理回退异常"
      : proxy.health_state === "degraded"
        ? "代理回退退化"
        : "代理回退";
    tone = proxy.health_state === "unhealthy" ? "error" : "warn";
  } else if (proxy.health_state === "unhealthy") {
    label = proxy.active_egress_type === "direct" ? "直连异常" : "代理异常";
    tone = "warn";
  } else if (proxy.health_state === "degraded") {
    label = proxy.active_egress_type === "direct" ? "直连退化" : "代理退化";
    tone = "warn";
  } else if (proxy.health_state === "unknown" && proxy.sample_stale) {
    label = proxy.active_egress_type === "direct" ? "直连过期" : "探测过期";
    tone = "warn";
  }
  if (!tone) return null;
  return {
    label,
    title: formatNodeProxyBadge(proxy, privacyMode).title,
    tone,
  };
}

export function formatNodeProxyDetailHealth(
  proxy: NodeProxyInfo,
  privacyMode = false,
): { text: string; isIssue: boolean } {
  const statusLabel = nodeProxyHealthLabel(proxy);
  const parts: string[] = [statusLabel];
  const reasonText = formatProxyHealthReason(proxy.health_reason, { privacyMode });
  if (
    reasonText
    && !(proxy.health_state === "unknown" && (proxy.sample_stale || proxy.health_reason === "probe_config_incomplete"))
    && !(proxy.health_state === "unknown" && proxy.health_reason === "no_samples")
  ) {
    parts.push(reasonText);
  }
  if (
    proxy.gateway_enabled
    && proxy.gateway_state === "running"
    && proxy.health_state !== "direct"
    && proxy.health_state !== "disabled"
    && proxy.health_state !== "unavailable"
  ) {
    const hasUdp = proxy.last_udp_ok != null || proxy.last_udp_rtt_ms != null;
    const tcpMs = proxy.last_tcp_rtt_ms ?? proxy.last_latency_ms;
    if (hasUdp) {
      if (proxy.last_tcp_ok === false) {
        parts.push("TCP 失败");
      } else if (proxy.last_tcp_rtt_ms != null) {
        parts.push(`TCP ${formatDetailProxyLatency(proxy.last_tcp_rtt_ms)}`);
      } else if (proxy.last_tcp_ok == null && proxy.last_ok === false && proxy.last_udp_ok !== false) {
        parts.push("TCP 失败");
      }
      if (proxy.last_udp_ok === false) {
        parts.push("UDP 失败");
      } else if (proxy.last_udp_rtt_ms != null) {
        parts.push(`UDP ${formatDetailProxyLatency(proxy.last_udp_rtt_ms)}`);
      } else if (proxy.last_udp_ok === true) {
        parts.push("UDP 正常");
      }
    } else if (proxy.last_tcp_ok === false || (tcpMs == null && proxy.last_ok === false)) {
      parts.push("TCP 失败");
    } else if (tcpMs != null) {
      parts.push(`TCP ${formatDetailProxyLatency(tcpMs)}`);
    }
  }
  if (proxy.sample_stale && proxy.health_state !== "unknown") {
    parts.push("样本过期");
  }
  if (proxy.status_stale) {
    parts.push("快照陈旧");
  }
  const isIssue = proxy.health_state === "offline"
    || proxy.health_state === "unavailable"
    || proxy.health_state === "unhealthy"
    || proxy.health_state === "degraded"
    || proxy.gateway_state === "error"
    || proxy.gateway_state === "offline"
    || proxy.is_fallback
    || Boolean(proxy.sample_stale);
  return {
    text: parts.filter(Boolean).join(" · "),
    isIssue,
  };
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

export { formatMetricCount } from "../../runtimeMetrics";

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

export type ResolvedScreenshotEventInfo = {
  isEventPreview: boolean;
  label: string;
  timelineKind: string | null;
  createdAt: string | null;
  summary: string;
  screenshotName: string | null;
  ruleId: string | null;
};

function timelineKindLabel(timelineKind: string | null, fallbackLabel: string): string {
  if (timelineKind === "launch") return "启动";
  if (timelineKind === "stop_success") return "停止";
  if (timelineKind === "timeout_stop") return "超时";
  if (timelineKind === "reboot") return "卡死重启";
  return fallbackLabel;
}

export function nodeTimelinePointLabel(event: NodeTimelineEvent): string {
  return timelineKindLabel(event.timeline_kind, event.label);
}

export function resolveScreenshotEventInfo(
  item: ScreenshotHistoryItem,
  fallbackEvents: readonly NodeTimelineEvent[] = [],
  explicitEvent: NodeTimelineEvent | null = null,
): ResolvedScreenshotEventInfo {
  if (explicitEvent) {
    return {
      isEventPreview: true,
      label: nodeTimelinePointLabel(explicitEvent) || explicitEvent.label || "",
      timelineKind: explicitEvent.timeline_kind ?? null,
      createdAt: explicitEvent.created_at || null,
      summary: nodeTimelineEventDisplayText(explicitEvent),
      screenshotName: payloadString(explicitEvent.payload, "screenshot_name") || null,
      ruleId: payloadString(explicitEvent.payload, "rule_id") || payloadString(explicitEvent.payload, "matched_rule_id") || null,
    };
  }
  if (item.event) {
    const label = timelineKindLabel(item.event.timeline_kind ?? null, item.event.label?.trim() || "");
    return {
      isEventPreview: true,
      label,
      timelineKind: item.event.timeline_kind ?? null,
      createdAt: item.event.created_at || null,
      summary: item.event.summary?.trim() || "",
      screenshotName: item.event.screenshot_name ?? null,
      ruleId: item.event.rule_id ?? null,
    };
  }
  if (item.event_preview === true) {
    const matched = matchFallbackTimelineEventForItem(item, fallbackEvents);
    if (matched) {
      return {
        isEventPreview: true,
        label: nodeTimelinePointLabel(matched) || matched.label || "",
        timelineKind: matched.timeline_kind ?? null,
        createdAt: matched.created_at || null,
        summary: nodeTimelineEventDisplayText(matched),
        screenshotName: payloadString(matched.payload, "screenshot_name") || null,
        ruleId: payloadString(matched.payload, "rule_id") || payloadString(matched.payload, "matched_rule_id") || null,
      };
    }
    return {
      isEventPreview: true,
      label: "",
      timelineKind: null,
      createdAt: null,
      summary: "",
      screenshotName: null,
      ruleId: null,
    };
  }
  return {
    isEventPreview: false,
    label: "",
    timelineKind: null,
    createdAt: null,
    summary: "",
    screenshotName: null,
    ruleId: null,
  };
}

export function isTimelineEventExcludedFromScreenshotAssociation(event: NodeTimelineEvent): boolean {
  const payload = event.payload ?? {};
  if (payloadBoolean(payload, "preview_uploaded") === false) return true;
  if (event.kind === "core_mass_drop_detected") return true;
  if (payloadString(payload, "association") === "core_mass_drop_detected") return true;
  return false;
}

function matchFallbackTimelineEventForItem(
  item: ScreenshotHistoryItem,
  events: readonly NodeTimelineEvent[],
): NodeTimelineEvent | null {
  if (events.length === 0) return null;
  const normalizedItemId = item.id.replace(/\.(?:jpg|png)$/i, "");
  for (const event of events) {
    if (isTimelineEventExcludedFromScreenshotAssociation(event)) continue;
    const screenshotId = timelineEventScreenshotId(event);
    if (screenshotId && (screenshotId === item.id || screenshotId === normalizedItemId)) return event;
    const screenshotName = payloadString(event.payload, "screenshot_name");
    if (screenshotName) {
      const normalizedName = screenshotName.replace(/\.(?:jpg|png)$/i, "");
      if (screenshotName === item.id || normalizedName === normalizedItemId) return event;
    }
  }
  const toleranceMs = 5 * 60 * 1000;
  let exactMatch: NodeTimelineEvent | null = null;
  let nearest: NodeTimelineEvent | null = null;
  let bestDistance = Infinity;
  for (const event of events) {
    if (isTimelineEventExcludedFromScreenshotAssociation(event)) continue;
    const capturedAt = payloadString(event.payload, "screenshot_captured_at");
    if (capturedAt) {
      const capturedMs = new Date(capturedAt).getTime();
      if (Number.isFinite(capturedMs) && capturedMs === item.captured_at_ms) {
        exactMatch = event;
        break;
      }
    }
    const targetMs = new Date(capturedAt || event.created_at).getTime();
    if (!Number.isFinite(targetMs)) continue;
    const distance = Math.abs(targetMs - item.captured_at_ms);
    if (distance <= toleranceMs && distance < bestDistance) {
      bestDistance = distance;
      nearest = event;
    }
  }
  return exactMatch ?? nearest;
}

export function selectUpperTimelineScreenshot(options: {
  clientX: number;
  trackRect: Pick<DOMRect, "left" | "width">;
  windowStartMs: number;
  windowEndMs: number;
  buckets: readonly TimelineScreenshotVisualBucket[];
  targetIndex: TimelineSelectionIndex;
  magnetRadiusPx?: number;
  maxDistancePx?: number;
}): ScreenshotHistoryItem | null {
  const {
    clientX,
    trackRect,
    windowStartMs,
    windowEndMs,
    buckets,
    targetIndex,
    magnetRadiusPx = EVENT_SCREENSHOT_MAGNET_RADIUS_PX,
    maxDistancePx = UPPER_TIMELINE_HIT_RADIUS_PX,
  } = options;
  if (trackRect.width <= 0 || windowEndMs <= windowStartMs) return null;
  const targetMs = timelineTimeFromClientX(clientX, trackRect.left, trackRect.width, windowStartMs, windowEndMs);
  const clampedX = clamp(clientX, trackRect.left, trackRect.left + trackRect.width);

  let bestEventItem: ScreenshotHistoryItem | null = null;
  let bestPixelDistance = Infinity;
  let bestTimeDistance = Infinity;
  for (const bucket of buckets) {
    if (bucket.eventPreviewCount <= 0 || !bucket.eventItem) continue;
    const eventItem = bucket.eventItem;
    const eventRatio = screenshotHistoryPosition(eventItem, windowStartMs, windowEndMs) / 100;
    const eventX = trackRect.left + eventRatio * trackRect.width;
    const pixelDistance = Math.abs(eventX - clampedX);
    if (pixelDistance > magnetRadiusPx) continue;
    const timeDistance = Math.abs(eventItem.captured_at_ms - targetMs);
    if (
      pixelDistance < bestPixelDistance
      || (pixelDistance === bestPixelDistance && timeDistance < bestTimeDistance)
      || (
        pixelDistance === bestPixelDistance
        && timeDistance === bestTimeDistance
        && bestEventItem !== null
        && eventItem.id.localeCompare(bestEventItem.id) < 0
      )
    ) {
      bestPixelDistance = pixelDistance;
      bestTimeDistance = timeDistance;
      bestEventItem = eventItem;
    }
  }
  if (bestEventItem) return bestEventItem;

  const target = targetIndex.screenshots.length > 0
    ? nearestTimelineSelectionTargetFromIndex(targetIndex, targetMs, "screenshot")
    : null;
  if (target?.kind !== "screenshot") return null;
  const itemRatio = screenshotHistoryPosition(target.item, windowStartMs, windowEndMs) / 100;
  const itemX = trackRect.left + itemRatio * trackRect.width;
  if (Math.abs(itemX - clampedX) > maxDistancePx) return null;
  return target.item;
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
  mainWindow: { startMs: number; endMs: number },
): { startMs: number; endMs: number } {
  const halfWindowMs = precisionTimelineHalfWindowMs(mainWindow.endMs - mainWindow.startMs);
  const center = Math.round(centerMs);
  return {
    startMs: Math.max(mainWindow.startMs, center - halfWindowMs),
    endMs: Math.min(mainWindow.endMs, center + halfWindowMs),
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
  const findPreviewItem = timelineEventPreviewLookup(associationItems);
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
        previewItem: findPreviewItem(event),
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
  return timelineEventPreviewLookup(items)(event);
}

export function timelineEventScreenshotId(event: NodeTimelineEvent): string {
  return payloadString(event.payload, "screenshot_id") || payloadString(event.payload, "image_id");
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

function timelineEventPreviewLookup(items: ScreenshotHistoryItem[]) {
  const sorted = sortScreenshotHistoryItems(items);
  const eventImages = sorted.filter((item) => item.event_preview === true);
  const byId = new Map(items.map((item) => [item.id, item]));
  return (event: NodeTimelineEvent): ScreenshotHistoryItem | null => {
    if (isTimelineEventExcludedFromScreenshotAssociation(event)) return null;
    const screenshotId = timelineEventScreenshotId(event);
    const screenshotName = payloadString(event.payload, "screenshot_name");
    const identified = byId.get(screenshotId) ?? byId.get(screenshotName)
      ?? byId.get(screenshotName.replace(/\.(?:jpg|png)$/i, ""));
    if (identified) return identified;
    const capturedAt = payloadString(event.payload, "screenshot_captured_at");
    const targetMs = new Date(capturedAt || event.created_at).getTime();
    if (!Number.isFinite(targetMs)) return null;
    if (capturedAt) {
      const exact = nearestSortedScreenshotHistoryItem(sorted, targetMs);
      if (exact?.captured_at_ms === targetMs) return exact;
    }
    const candidate = nearestSortedScreenshotHistoryItem(eventImages, targetMs);
    const hasScreenshotHint = Boolean(screenshotId || screenshotName || capturedAt || payloadBoolean(event.payload, "preview_uploaded") === true);
    const toleranceMs = hasScreenshotHint ? 5 * 60 * 1000 : 60 * 1000;
    return candidate && Math.abs(candidate.captured_at_ms - targetMs) <= toleranceMs ? candidate : null;
  };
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
