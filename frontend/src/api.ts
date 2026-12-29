import { resolveLiveWebSocketUrl } from "./features/nodes/livePreviewLogic";
import type {
  AcknowledgeAlertsResponse,
  AppSettingsConfig,
  BatchNodeOperationsResponse,
  CancelQueuedNodeOperationsResponse,
  ConfigBackupsResponse,
  ConfigDiffResponse,
  DashboardStatus,
  DetectionEventsResponse,
  LivePreviewStatus,
  NodeActionImpact,
  NodeEventsResponse,
  NodeInfo,
  NodeOperationAction,
  NodeOperationResponse,
  NodeOperationsResponse,
  NodesResponse,
  OperationalEventsResponse,
  NotificationEmailConfig,
  PreviewHealthResponse,
  ProxyBindingCommit,
  ProxyBindingJobResponse,
  ProxyBindingPreflightResponse,
  ProxyBindingPreviewResponse,
  ProxyBindingRecoverResponse,
  ProxyBindingRequest,
  ProxyBindingRoutesResponse,
  ProxyBindingSyncResponse,
  ProxyCoreDetailResponse,
  ProxyDisableEgressPayload,
  ProxyLineMetricsResponse,
  ProxyOperationResponse,
  ProxyOverviewResponse,
  ProxyProbeResponse,
  ProxyReleaseEgressPayload,
  ProxyRestartPayload,
  ProxyRevokeSourceResponse,
  RuntimeMetricsRange,
  RuntimeMetricsRequestParams,
  RuntimeMetricsResponse,
  RuntimeWindow,
  ScreenshotHistoryContextResponse,
  ScreenshotHistoryNearestResponse,
  ScreenshotHistoryPageResponse,
  SchedulerPreview,
  ScreenshotHistorySummaryResponse,
  ScriptTraceResponse,
  SettingsConfigResponse,
  SettingsSaveResult,
  StuckPreviewEvent,
  StuckPreviewResponse,
  NodeTimelineEventsPageResponse,
  NodeTimelineEventSummaryResponse,
} from "./types";

export const API_BASE = import.meta.env.VITE_API_BASE ?? "";
export const AUTH_KEY = "ldplayer2.console.auth";
export const LEGACY_AUTH_KEY = "ldp-auth-token";
export const AUTH_EXPIRED_EVENT = "ldplayer2-auth-expired";
export const READ_TIMEOUT_MS = 15000;
export const CARD_PREVIEW_TIMEOUT_MS = 18000;
const VIEWER_TIMEOUT_MS = 8000;
const LIVE_START_TIMEOUT_MS = 15000;

function parseHttpErrorDetail(text: string): unknown {
  if (!text) return undefined;
  try {
    const parsed = JSON.parse(text) as { detail?: unknown };
    return parsed && typeof parsed === "object" && "detail" in parsed ? parsed.detail : parsed;
  } catch {
    return undefined;
  }
}

export class HttpStatusError extends Error {
  readonly detail?: unknown;
  constructor(readonly status: number, message: string) {
    super(message);
    this.name = "HttpStatusError";
    this.detail = parseHttpErrorDetail(message);
  }
}

export function isHttpStatusError(error: unknown, status: number): boolean {
  return error instanceof HttpStatusError && error.status === status;
}

export function isAbortError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  return (error as { name?: unknown }).name === "AbortError";
}

function throwIfRequestAborted(signal: AbortSignal): void {
  if (!signal.aborted) return;
  const reason: unknown = signal.reason;
  if (reason instanceof DOMException || reason instanceof Error) throw reason;
  throw new DOMException("The operation was aborted", "AbortError");
}

export function localizeKnownBackendError(raw: string): string {
  const trimmed = raw.trim();
  const lower = trimmed.toLowerCase();
  if (lower === "maintenance is active") {
    return "当前存在进行中或排队中的运维维护任务，请等待完成或前往运维队列取消后再操作";
  }
  if (lower === "maintenance") {
    return "当前节点正处于运维维护排队或宿主维护中，暂不允许启动或重启";
  }
  if (lower === "core is busy") {
    return "目标 Core 当前正忙，请稍后重试";
  }
  if (lower === "taskcenter is changing lifecycle state") {
    return "任务中心正在切换运行状态，请稍后重试";
  }
  return trimmed;
}

export function formatHttpErrorMessage(error: unknown, fallback = "请求失败"): string {
  if (error instanceof HttpStatusError) {
    const detail = error.detail;
    if (typeof detail === "string" && detail.trim()) return localizeKnownBackendError(detail);
    if (detail && typeof detail === "object" && "message" in detail) {
      const message = (detail as { message: unknown }).message;
      if (typeof message === "string" && message.trim()) return localizeKnownBackendError(message);
    }
    if (error.message && !error.message.trim().startsWith("{")) return localizeKnownBackendError(error.message);
    return `${fallback}（HTTP ${error.status}）`;
  }
  if (error instanceof Error && error.message.trim()) return localizeKnownBackendError(error.message);
  return fallback;
}

function currentAuthToken(): string {
  return localStorage.getItem(AUTH_KEY) ?? localStorage.getItem(LEGACY_AUTH_KEY) ?? "";
}

function clearAuthToken() {
  localStorage.removeItem(AUTH_KEY);
  localStorage.removeItem(LEGACY_AUTH_KEY);
}

function clearAuthTokenIfCurrent(expectedToken: string): boolean {
  if (!expectedToken || currentAuthToken() !== expectedToken) return false;
  clearAuthToken();
  return true;
}

export async function withRequestTimeout<T>(
  timeoutMs: number,
  signal: AbortSignal | null | undefined,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort(signal?.reason);
  if (signal?.aborted) abort();
  else signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(() => controller.abort(new DOMException("请求超时", "TimeoutError")), timeoutMs);
  try {
    return await run(controller.signal);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

export function request<T>(path: string, init?: RequestInit, timeoutMs = init?.method ? 0 : READ_TIMEOUT_MS): Promise<T> {
  async function read(requestInit?: RequestInit): Promise<T> {
    const response = await authedFetch(path, requestInit);
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    if (response.status === 204 || response.status === 205) {
      return undefined as T;
    }
    if (typeof response.text === "function") {
      const text = await response.text();
      if (!text.trim()) {
        return undefined as T;
      }
      return JSON.parse(text) as T;
    }
    return response.json() as Promise<T>;
  }
  return timeoutMs ? withRequestTimeout(timeoutMs, init?.signal, (signal) => read({ ...init, signal })) : read(init);
}

export async function authedFetch(path: string, init?: RequestInit): Promise<Response> {
  const token = currentAuthToken();
  const headers: HeadersInit = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(init?.headers ?? {}),
  };
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers,
  });
  if (response.status === 401 && clearAuthTokenIfCurrent(token)) {
    window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
  }
  return response;
}

export function fetchDashboard(signal?: AbortSignal, includeNodes = true): Promise<DashboardStatus> {
  return request<DashboardStatus>(`/dashboard/status?include_nodes=${includeNodes}`, { signal });
}

export function acknowledgeDashboardAlerts(
  payload: { scope?: "all" | "node"; core_id?: string; node_id?: number } = { scope: "all" },
): Promise<AcknowledgeAlertsResponse> {
  return request<AcknowledgeAlertsResponse>("/dashboard/alerts/acknowledge", {
    method: "POST",
    body: JSON.stringify(payload),
  }, READ_TIMEOUT_MS);
}

export function fetchNodes(signal?: AbortSignal): Promise<NodesResponse> {
  return request<NodesResponse>("/nodes", { signal });
}

export function fetchSettingsConfig(): Promise<SettingsConfigResponse> {
  return request<SettingsConfigResponse>("/settings/config");
}

export function saveSettingsConfig(config: AppSettingsConfig): Promise<SettingsSaveResult> {
  return request<SettingsSaveResult>("/settings/config", {
    method: "PUT",
    body: JSON.stringify({ config }),
  });
}

export function diffSettingsConfig(config: AppSettingsConfig): Promise<ConfigDiffResponse> {
  return request<ConfigDiffResponse>("/settings/config/diff", {
    method: "POST",
    body: JSON.stringify({ config }),
  });
}

export function fetchConfigBackups(params: { limit?: number; cursor?: string } = {}, signal?: AbortSignal): Promise<ConfigBackupsResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.cursor !== undefined) query.set("cursor", params.cursor);
  const encoded = query.toString();
  return request<ConfigBackupsResponse>(`/settings/config/backups${encoded ? `?${encoded}` : ""}`, { signal });
}

export function diffConfigBackup(backupId: string): Promise<ConfigDiffResponse> {
  return request<ConfigDiffResponse>(`/settings/config/backups/${encodeURIComponent(backupId)}/diff`);
}

export function restoreConfigBackup(backupId: string): Promise<SettingsConfigResponse> {
  return request<SettingsConfigResponse>(`/settings/config/backups/${encodeURIComponent(backupId)}/restore`, {
    method: "POST",
    body: JSON.stringify({ confirm: true }),
  });
}

export function sendTestNotificationEmail(payload: {
  email: NotificationEmailConfig;
  recipients: string[];
}): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>("/notifications/test-email", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchSchedulerPreview(signal?: AbortSignal): Promise<SchedulerPreview> {
  return request<SchedulerPreview>("/dashboard/scheduler-preview", { signal });
}

export function fetchPreviewHealth(signal?: AbortSignal): Promise<PreviewHealthResponse> {
  return request<PreviewHealthResponse>("/dashboard/preview-health", { signal });
}

type StuckPreviewsQuery = {
  day?: string;
  startDay?: string;
  endDay?: string;
  summary?: boolean;
  limit?: number;
  cursor?: string | null;
  eventTypes?: readonly string[];
  nodeKey?: string;
};

export function fetchStuckPreviews(query: StuckPreviewsQuery = {}, signal?: AbortSignal): Promise<StuckPreviewResponse> {
  const params = new URLSearchParams();
  if (query.day) params.set("day", query.day);
  if (query.startDay) params.set("start_day", query.startDay);
  if (query.endDay) params.set("end_day", query.endDay);
  if (query.summary) params.set("summary", "true");
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.cursor) params.set("cursor", query.cursor);
  if (query.eventTypes?.length) params.set("event_types", query.eventTypes.join(","));
  if (query.nodeKey) params.set("node_key", query.nodeKey);
  const suffix = params.toString();
  return request<StuckPreviewResponse>(`/dashboard/stuck-previews${suffix ? `?${suffix}` : ""}`, { signal });
}

export type DashboardEventsQuery = {
  excludeRoutinePreview?: boolean;
  limit?: number;
  startAt?: string;
  endAt?: string;
  category?: string;
  actions?: readonly string[] | string;
  severity?: readonly string[] | string;
  coreId?: string;
  nodeId?: number;
  cursor?: string | null;
};

function joinCommaSeparatedParam(value: readonly string[] | string | undefined): string {
  if (Array.isArray(value)) {
    return value.map((item) => item.trim()).filter(Boolean).join(",");
  }
  return typeof value === "string"
    ? value.split(",").map((item) => item.trim()).filter(Boolean).join(",")
    : "";
}

export function buildDashboardEventsSearchParams(query: DashboardEventsQuery = {}): URLSearchParams {
  const params = new URLSearchParams();
  if (query.excludeRoutinePreview) params.set("exclude_routine_preview", "true");
  params.set("limit", String(query.limit ?? 20));
  if (query.startAt) params.set("start_at", query.startAt);
  if (query.endAt) params.set("end_at", query.endAt);
  if (query.category) params.set("category", query.category);
  const actionsParam = joinCommaSeparatedParam(query.actions);
  if (actionsParam) params.set("actions", actionsParam);
  const severityParam = joinCommaSeparatedParam(query.severity);
  if (severityParam) params.set("severity", severityParam);
  if (query.coreId) params.set("core_id", query.coreId);
  if (query.nodeId !== undefined) params.set("node_id", String(query.nodeId));
  if (query.cursor) params.set("cursor", query.cursor);
  return params;
}

export function fetchDashboardEvents(query: DashboardEventsQuery = {}, signal?: AbortSignal): Promise<OperationalEventsResponse> {
  const params = buildDashboardEventsSearchParams(query);
  return request<OperationalEventsResponse>(`/dashboard/events?${params.toString()}`, { signal });
}

export type NodeEventsQuery = {
  limit?: number;
  cursor?: string | null;
  before?: string | null;
};

export function fetchNodeEvents(node: NodeInfo, query: NodeEventsQuery = {}, signal?: AbortSignal): Promise<NodeEventsResponse> {
  const params = new URLSearchParams();
  params.set("limit", String(query.limit ?? 100));
  if (query.cursor) params.set("cursor", query.cursor);
  if (query.before) params.set("before", query.before);
  return request<NodeEventsResponse>(nodePath(node, `/events?${params.toString()}`), { signal });
}

export type NodeTimelineEventSummaryQuery = {
  startMs: number;
  endMs: number;
  bucketCount: number;
};

export type NodeTimelineEventsPageQuery = {
  startMs: number;
  endMs: number;
  cursor?: string | null;
  limit?: number;
};

export function fetchNodeTimelineEventSummary(
  node: NodeInfo,
  query: NodeTimelineEventSummaryQuery,
  signal?: AbortSignal,
): Promise<NodeTimelineEventSummaryResponse> {
  const params = new URLSearchParams();
  params.set("start_ms", millisecondsQueryValue(query.startMs));
  params.set("end_ms", millisecondsQueryValue(query.endMs));
  params.set("bucket_count", String(Math.round(query.bucketCount)));
  return request<NodeTimelineEventSummaryResponse>(nodePath(node, `/timeline/events/summary?${params.toString()}`), { signal });
}

export function fetchNodeTimelineEventsPage(
  node: NodeInfo,
  query: NodeTimelineEventsPageQuery,
  signal?: AbortSignal,
): Promise<NodeTimelineEventsPageResponse> {
  const params = new URLSearchParams();
  params.set("start_ms", millisecondsQueryValue(query.startMs));
  params.set("end_ms", millisecondsQueryValue(query.endMs));
  params.set("limit", String(query.limit ?? 2000));
  if (query.cursor) params.set("cursor", query.cursor);
  return request<NodeTimelineEventsPageResponse>(nodePath(node, `/timeline/events?${params.toString()}`), { signal });
}

export function fetchRuntimeMetrics(
  rangeOrQuery: RuntimeMetricsRange | RuntimeMetricsRequestParams = "day",
  signal?: AbortSignal,
): Promise<RuntimeMetricsResponse> {
  const query: RuntimeMetricsRequestParams = typeof rangeOrQuery === "string"
    ? { range: rangeOrQuery === "yesterday" ? "day" : rangeOrQuery }
    : rangeOrQuery;
  const params = new URLSearchParams();
  params.set("range", query.range);
  if (query.day) params.set("day", query.day);
  if (query.month) params.set("month", query.month);
  return request<RuntimeMetricsResponse>(`/metrics/runtime?${params.toString()}`, { signal });
}

export function login(username: string, password: string): Promise<{ ok: boolean; token: string }> {
  return request("/auth/login", {
    method: "POST",
    body: JSON.stringify({ username, password }),
  });
}

export function verifySession(token: string, signal?: AbortSignal): Promise<{ ok: boolean }> {
  return request("/auth/session", {
    method: "POST",
    body: JSON.stringify({ token }),
    signal,
  }, READ_TIMEOUT_MS);
}

export function logout(token: string): Promise<{ ok: boolean }> {
  return request("/auth/logout", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export type TaskCenterLifecycleResponse = { running: boolean; state?: string; resume_available?: boolean };

export function startTaskCenter(): Promise<TaskCenterLifecycleResponse> {
  return request("/task-center/start", { method: "POST" });
}

export function stopTaskCenter(): Promise<TaskCenterLifecycleResponse> {
  return request("/task-center/stop", { method: "POST" });
}

export function pauseTaskCenter(): Promise<TaskCenterLifecycleResponse> {
  return request("/task-center/pause", { method: "POST" });
}

export function resumeTaskCenter(): Promise<TaskCenterLifecycleResponse> {
  return request("/task-center/resume", { method: "POST" });
}

type NodeTarget = NodeInfo | { core_id?: string; node_id?: number; index: number };

function nodePath(node: NodeTarget, suffix = ""): string {
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  return `/cores/${encodeURIComponent(coreId)}/nodes/${nodeId}${suffix}`;
}

function nodeTarget(node: NodeTarget): { core_id: string; node_id: number } {
  return {
    core_id: node.core_id ?? "default",
    node_id: node.node_id ?? node.index,
  };
}

export function pingViewer(signal?: AbortSignal): Promise<{ last_seen_at: string }> {
  return request("/viewer/ping", { method: "POST", signal }, VIEWER_TIMEOUT_MS);
}

export function getAuthToken(): string {
  return currentAuthToken();
}

export function livePreviewWebSocketUrl(sessionId: string, streamPath?: string | null): string {
  const path = streamPath && streamPath.startsWith("/")
    ? streamPath
    : `/viewer/live/${encodeURIComponent(sessionId)}/ws`;
  return resolveLiveWebSocketUrl(path, API_BASE, window.location);
}

export async function startLivePreview(
  node: NodeTarget,
  options?: { max_edge?: number; quality?: number; preferred_codec?: "jpeg" | "h264" },
): Promise<LivePreviewStatus> {
  const payload: Record<string, unknown> = { ...nodeTarget(node) };
  if (typeof options?.max_edge === "number" && Number.isFinite(options.max_edge)) {
    payload.max_edge = Math.round(options.max_edge);
  }
  if (typeof options?.quality === "number" && Number.isFinite(options.quality)) {
    payload.quality = Math.round(options.quality);
  }
  if (options?.preferred_codec === "h264") {
    payload.preferred_codec = "h264";
  }
  return withRequestTimeout(LIVE_START_TIMEOUT_MS, undefined, async (signal) => {
    const post = () => request<LivePreviewStatus>("/viewer/live", {
      method: "POST",
      body: JSON.stringify(payload),
      signal,
    });
    try {
      return await post();
    } catch (error) {
      // Older backends reject the preferred_codec field.
      if (
        payload.preferred_codec !== "h264"
        || !isHttpStatusError(error, 422)
        || !(error instanceof Error)
        || !error.message.includes("preferred_codec")
      ) throw error;
      delete payload.preferred_codec;
      return post();
    }
  });
}

export function pingLivePreview(sessionId: string, signal?: AbortSignal): Promise<LivePreviewStatus> {
  return request<LivePreviewStatus>(`/viewer/live/${encodeURIComponent(sessionId)}/ping`, {
    method: "POST",
    signal,
  }, VIEWER_TIMEOUT_MS);
}

export function stopLivePreview(sessionId: string): Promise<LivePreviewStatus> {
  return request<LivePreviewStatus>(`/viewer/live/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  }, VIEWER_TIMEOUT_MS);
}

export function fetchLivePreviewFrameBlob(sessionId: string, signal?: AbortSignal): Promise<Blob | null> {
  return withRequestTimeout(VIEWER_TIMEOUT_MS, signal, async (signal) => {
    const response = await authedFetch(`/viewer/live/${encodeURIComponent(sessionId)}/frame`, {
      headers: { Accept: "image/jpeg" },
      cache: "no-store",
      signal,
    });
    if (response.status === 404) return null;
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    return response.blob();
  });
}

export async function fetchLivePreviewFrameObjectUrl(sessionId: string, signal?: AbortSignal): Promise<string | null> {
  const blob = await fetchLivePreviewFrameBlob(sessionId, signal);
  return blob ? URL.createObjectURL(blob) : null;
}

export async function fetchCardPreviewObjectUrl(node: NodeTarget, signal?: AbortSignal): Promise<string> {
  return withRequestTimeout(CARD_PREVIEW_TIMEOUT_MS, signal, async (requestSignal) => {
    const response = await authedFetch("/viewer/card-preview", {
      method: "POST",
      body: JSON.stringify(nodeTarget(node)),
      headers: { Accept: "image/jpeg" },
      cache: "no-store",
      signal: requestSignal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    const blob = await response.blob();
    throwIfRequestAborted(requestSignal);
    return URL.createObjectURL(blob);
  });
}

export function startNodeOperation(
  node: NodeTarget,
  payload: { action: NodeOperationAction; mode?: string; screenshot_name?: string },
): Promise<NodeOperationResponse> {
  return request<NodeOperationResponse>(nodePath(node, "/operations"), {
    method: "POST",
    body: JSON.stringify(payload),
  }, READ_TIMEOUT_MS);
}

export function startBatchNodeOperations(
  nodes: readonly NodeTarget[],
  payload: { action: NodeOperationAction; mode?: string },
): Promise<BatchNodeOperationsResponse> {
  return request<BatchNodeOperationsResponse>("/nodes/operations/batch", {
    method: "POST",
    body: JSON.stringify({
      action: payload.action,
      ...(payload.mode !== undefined ? { mode: payload.mode } : {}),
      targets: nodes.map(nodeTarget),
    }),
  }, READ_TIMEOUT_MS);
}

export function cancelQueuedNodeOperations(
  opIds?: readonly string[],
): Promise<CancelQueuedNodeOperationsResponse> {
  return request<CancelQueuedNodeOperationsResponse>("/nodes/operations/cancel-queued", {
    method: "POST",
    body: JSON.stringify(opIds ? { op_ids: [...opIds] } : {}),
  }, READ_TIMEOUT_MS);
}

export function fetchNodeOperations(
  filter: { coreId?: string; nodeId?: number } = {},
  signal?: AbortSignal,
): Promise<NodeOperationsResponse> {
  const params = new URLSearchParams();
  if (filter.coreId !== undefined) params.set("core_id", filter.coreId);
  if (filter.nodeId !== undefined) params.set("node_id", String(filter.nodeId));
  const query = params.size ? `?${params.toString()}` : "";
  return request<NodeOperationsResponse>(`/nodes/operations${query}`, { signal });
}

export function launchNode(node: NodeInfo): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/launch"), { method: "POST", body: "{}" });
}

export function fetchNode(node: NodeTarget, signal?: AbortSignal): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node), { signal });
}

export function quitNode(node: NodeTarget): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/quit"), { method: "POST", body: "{}" });
}

export function rebootNode(node: NodeInfo): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/reboot"), { method: "POST", body: "{}" });
}

export function fetchNodeActionImpact(
  node: NodeTarget,
  action: "launch" | "quit" | "reboot",
  signal?: AbortSignal,
): Promise<NodeActionImpact> {
  return request<NodeActionImpact>(nodePath(node, `/action-impact?action=${encodeURIComponent(action)}`), { signal });
}

export type DetectionEventsQuery = {
  limit?: number;
  before?: string | null;
};

export function fetchDetectionEvents(
  node: NodeInfo,
  query: DetectionEventsQuery = {},
  signal?: AbortSignal,
): Promise<DetectionEventsResponse> {
  const params = new URLSearchParams();
  params.set("limit", String(query.limit ?? 20));
  if (query.before) params.set("before", query.before);
  return request<DetectionEventsResponse>(nodePath(node, `/detection-events?${params.toString()}`), { signal });
}

export type ScriptTraceQuery = {
  source?: "auto" | "live" | "snapshot";
  snapshot_id?: string | null;
  order?: "desc" | "asc";
  limit?: number;
  tail_lines?: number;
  before_seq?: number | null;
  after_seq?: number | null;
  before_cursor?: string | null;
  after_cursor?: string | null;
  anchor_ts?: string | null;
  screenshot_name?: string | null;
  task?: string | null;
  kind?: string | null;
  q?: string | null;
  max_bytes?: number;
  refresh?: boolean;
  use_cache?: boolean;
};

export function buildScriptTraceSearchParams(query: ScriptTraceQuery, format: "json" | "text"): URLSearchParams {
  const params = new URLSearchParams();
  if (query.source) params.set("source", query.source);
  if (query.snapshot_id) params.set("snapshot_id", query.snapshot_id);
  if (query.order === "desc" || query.order === "asc") params.set("order", query.order);
  if (typeof query.limit === "number" && Number.isFinite(query.limit)) {
    params.set("limit", String(Math.min(2000, Math.max(1, Math.round(query.limit)))));
  }
  if (typeof query.tail_lines === "number" && Number.isFinite(query.tail_lines)) {
    params.set("tail_lines", String(Math.min(2000, Math.max(1, Math.round(query.tail_lines)))));
  }
  if (typeof query.before_seq === "number" && Number.isFinite(query.before_seq)) {
    params.set("before_seq", String(Math.round(query.before_seq)));
  }
  if (typeof query.after_seq === "number" && Number.isFinite(query.after_seq)) {
    params.set("after_seq", String(Math.round(query.after_seq)));
  }
  if (query.before_cursor) params.set("before_cursor", query.before_cursor);
  if (query.after_cursor) params.set("after_cursor", query.after_cursor);
  if (query.anchor_ts) params.set("anchor_ts", query.anchor_ts);
  if (query.screenshot_name) params.set("screenshot_name", query.screenshot_name);
  if (query.task) params.set("task", query.task);
  if (query.kind) params.set("kind", query.kind);
  const trimmedQuery = typeof query.q === "string" ? query.q.trim() : "";
  if (trimmedQuery) params.set("q", trimmedQuery);
  if (typeof query.max_bytes === "number" && Number.isFinite(query.max_bytes)) {
    params.set("max_bytes", String(Math.min(4194304, Math.max(1024, Math.round(query.max_bytes)))));
  }
  if (typeof query.refresh === "boolean") params.set("refresh", String(query.refresh));
  if (typeof query.use_cache === "boolean") params.set("use_cache", String(query.use_cache));
  params.set("format", format);
  return params;
}

export function fetchScriptTrace(
  target: { core_id: string; node_id: number },
  query: ScriptTraceQuery = {},
  signal?: AbortSignal,
): Promise<ScriptTraceResponse> {
  const params = buildScriptTraceSearchParams(query, "json");
  const coreId = encodeURIComponent(target.core_id);
  return request<ScriptTraceResponse>(
    `/ops/cores/${coreId}/nodes/${target.node_id}/script-trace?${params.toString()}`,
    { signal },
    READ_TIMEOUT_MS,
  );
}

export function fetchScriptTraceText(
  target: { core_id: string; node_id: number },
  query: ScriptTraceQuery = {},
  signal?: AbortSignal,
): Promise<string> {
  const params = buildScriptTraceSearchParams(query, "text");
  const coreId = encodeURIComponent(target.core_id);
  return withRequestTimeout(READ_TIMEOUT_MS, signal, async (requestSignal) => {
    const response = await authedFetch(
      `/ops/cores/${coreId}/nodes/${target.node_id}/script-trace?${params.toString()}`,
      { headers: { Accept: "text/plain" }, cache: "no-store", signal: requestSignal },
    );
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    return response.text();
  });
}

export function screenshotNode(node: NodeInfo): Promise<{ path: string; screenshot_name: string }> {
  return request(nodePath(node, "/screenshot"), { method: "POST" });
}

export function setNodeWindows(node: NodeTarget, runtime_windows: RuntimeWindow[] | null): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/runtime-windows"), {
    method: "PUT",
    body: JSON.stringify({ runtime_windows }),
  });
}

export function setNodesWindows(nodes: NodeTarget[], runtime_windows: RuntimeWindow[] | null): Promise<{ nodes: NodeInfo[] }> {
  return request<{ nodes: NodeInfo[] }>("/nodes/runtime-windows", {
    method: "PUT",
    body: JSON.stringify({
      nodes: nodes.map(nodeTarget),
      runtime_windows,
    }),
  });
}

export function latestScreenshotPath(node: NodeTarget, version?: string | null): string {
  const coreId = encodeURIComponent(node.core_id ?? "default");
  const nodeId = node.node_id ?? node.index;
  const trimmedVersion = typeof version === "string" ? version.trim() : "";
  const base = `/cores/${coreId}/nodes/${nodeId}/preview/latest`;
  return trimmedVersion ? `${base}?v=${encodeURIComponent(trimmedVersion)}` : base;
}

export function fetchLatestScreenshotObjectUrl(
  node: NodeTarget,
  signal?: AbortSignal,
  version?: string | null,
): Promise<string | null> {
  return withRequestTimeout(READ_TIMEOUT_MS, signal, async (requestSignal) => {
    const response = await authedFetch(latestScreenshotPath(node, version), {
      headers: { Accept: "image/jpeg" },
      signal: requestSignal,
    });
    if (response.status === 404) {
      return null;
    }
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || `HTTP ${response.status}`);
    }
    const blob = await response.blob();
    throwIfRequestAborted(requestSignal);
    return URL.createObjectURL(blob);
  });
}

export type ScreenshotHistoryPageQuery = {
  startMs?: number;
  endMs?: number;
  cursor?: string | null;
  limit?: number;
  eventPreview?: boolean;
};

export type ScreenshotHistorySummaryQuery = {
  startMs?: number;
  endMs?: number;
  preset?: "1h" | "6h" | "12h" | "24h" | "3d" | "7d" | "30d" | "all";
  bucketCount: number;
};

export type ScreenshotHistoryNearestQuery = {
  targetMs: number;
  startMs?: number;
  endMs?: number;
  eventPreview?: boolean;
};

export type ScreenshotHistoryContextQuery = {
  startMs: number;
  endMs: number;
  eventPreview?: boolean;
};

export function fetchScreenshotHistory(
  node: NodeInfo,
  query: ScreenshotHistoryPageQuery,
  signal?: AbortSignal,
): Promise<ScreenshotHistoryPageResponse> {
  const params = screenshotHistoryQueryParams(query);
  return request<ScreenshotHistoryPageResponse>(nodePath(node, `/preview/history?${params.toString()}`), { signal });
}

export function fetchScreenshotHistorySummary(
  node: NodeInfo,
  query: ScreenshotHistorySummaryQuery,
  signal?: AbortSignal,
): Promise<ScreenshotHistorySummaryResponse> {
  const params = new URLSearchParams();
  if (query.startMs !== undefined) params.set("start_ms", millisecondsQueryValue(query.startMs));
  if (query.endMs !== undefined) params.set("end_ms", millisecondsQueryValue(query.endMs));
  if (query.preset) params.set("preset", query.preset);
  params.set("bucket_count", String(Math.round(query.bucketCount)));
  return request<ScreenshotHistorySummaryResponse>(nodePath(node, `/preview/history/summary?${params.toString()}`), { signal });
}

export function fetchNearestScreenshotHistory(
  node: NodeInfo,
  query: ScreenshotHistoryNearestQuery,
): Promise<ScreenshotHistoryNearestResponse> {
  const params = new URLSearchParams();
  params.set("target_ms", millisecondsQueryValue(query.targetMs));
  if (query.startMs !== undefined) params.set("start_ms", millisecondsQueryValue(query.startMs));
  if (query.endMs !== undefined) params.set("end_ms", millisecondsQueryValue(query.endMs));
  if (query.eventPreview !== undefined) params.set("event_preview", String(query.eventPreview));
  return request<ScreenshotHistoryNearestResponse>(nodePath(node, `/preview/history/nearest?${params.toString()}`));
}

export function fetchScreenshotHistoryContext(
  node: NodeInfo,
  imageId: string,
  query: ScreenshotHistoryContextQuery,
): Promise<ScreenshotHistoryContextResponse> {
  const params = new URLSearchParams();
  params.set("start_ms", millisecondsQueryValue(query.startMs));
  params.set("end_ms", millisecondsQueryValue(query.endMs));
  if (query.eventPreview !== undefined) params.set("event_preview", String(query.eventPreview));
  const path = screenshotHistoryPath(node, imageId, `/context?${params.toString()}`);
  return request<ScreenshotHistoryContextResponse>(path);
}

function screenshotHistoryQueryParams(query: ScreenshotHistoryPageQuery): URLSearchParams {
  const params = new URLSearchParams();
  if (query.startMs !== undefined) params.set("start_ms", millisecondsQueryValue(query.startMs));
  if (query.endMs !== undefined) params.set("end_ms", millisecondsQueryValue(query.endMs));
  if (query.cursor) params.set("cursor", query.cursor);
  params.set("limit", String(query.limit ?? 2000));
  if (query.eventPreview !== undefined) params.set("event_preview", String(query.eventPreview));
  return params;
}

function millisecondsQueryValue(value: number): string {
  return String(Math.round(value));
}

function screenshotHistoryPath(node: NodeInfo, imageId: string, suffix = ""): string {
  return coreNodePreviewHistoryPath(node.core_id ?? "default", node.node_id ?? node.index, imageId, suffix);
}

function coreNodePreviewHistoryPath(coreId: string, nodeId: number, imageId: string, suffix = ""): string {
  const encodedCoreId = encodeURIComponent(coreId);
  const encodedImageId = encodeURIComponent(imageId);
  return `/cores/${encodedCoreId}/nodes/${nodeId}/preview/history/${encodedImageId}${suffix}`;
}

export async function fetchScreenshotHistoryImageObjectUrl(node: NodeInfo, imageId: string): Promise<string | null> {
  return fetchScreenshotHistoryObjectUrl(screenshotHistoryPath(node, imageId));
}

export async function fetchScreenshotHistoryThumbnailObjectUrl(node: NodeInfo, imageId: string): Promise<string | null> {
  return fetchScreenshotHistoryObjectUrl(screenshotHistoryPath(node, imageId, "/thumbnail"));
}

export async function fetchStuckPreviewImageObjectUrl(event: StuckPreviewEvent): Promise<string | null> {
  if (!event.image_id) return null;
  return fetchScreenshotHistoryObjectUrl(coreNodePreviewHistoryPath(event.core_id, event.node_id, event.image_id));
}

export async function fetchStuckPreviewThumbnailObjectUrl(event: StuckPreviewEvent, signal?: AbortSignal): Promise<string | null> {
  if (!event.image_id) return null;
  return fetchScreenshotHistoryObjectUrl(coreNodePreviewHistoryPath(event.core_id, event.node_id, event.image_id, "/thumbnail"), signal);
}

function fetchScreenshotHistoryObjectUrl(path: string, requestSignal?: AbortSignal): Promise<string | null> {
  return withRequestTimeout(READ_TIMEOUT_MS, requestSignal, async (signal) => {
    const response = await authedFetch(path, { headers: { Accept: "image/png, image/jpeg, image/*" }, signal });
    if (response.status === 404) return null;
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || `HTTP ${response.status}`);
    }
    const blob = await response.blob();
    throwIfRequestAborted(signal);
    return URL.createObjectURL(blob);
  });
}

export function parseContentDispositionFilename(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const utf8Match = header.match(/filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ""));
      const base = decoded.split(/[/\\]/).pop()?.trim();
      if (base) return base;
    } catch {
      // Fall through to plain filename parsing.
    }
  }
  const plainMatch = header.match(/filename\s*=\s*(?:"([^"]+)"|'([^']+)'|([^;\r\n]+))/i);
  const raw = plainMatch?.[1] ?? plainMatch?.[2] ?? plainMatch?.[3];
  const base = raw?.trim().split(/[/\\]/).pop()?.trim();
  return base || fallback;
}

export function fetchProxyOverview(signal?: AbortSignal): Promise<ProxyOverviewResponse> {
  return request<ProxyOverviewResponse>("/proxy/overview", { signal });
}

export function fetchProxyCoreDetail(coreId: string, signal?: AbortSignal): Promise<ProxyCoreDetailResponse> {
  return request<ProxyCoreDetailResponse>(`/proxy/cores/${encodeURIComponent(coreId)}`, { signal });
}

export function fetchProxyBindingPreflight(
  coreId: string,
  signal?: AbortSignal,
): Promise<ProxyBindingPreflightResponse> {
  return request<ProxyBindingPreflightResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/preflight`,
    { signal },
  );
}

export function previewProxyBindings(
  coreId: string,
  payload: ProxyBindingRequest = {},
  signal?: AbortSignal,
): Promise<ProxyBindingPreviewResponse> {
  return request<ProxyBindingPreviewResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/preview`,
    {
      method: "POST",
      body: JSON.stringify(payload),
      signal,
    },
  );
}

export function startProxyBindingSync(
  coreId: string,
  payload: ProxyBindingCommit,
): Promise<ProxyBindingSyncResponse> {
  return request<ProxyBindingSyncResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/sync`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export function updateProxyBindingRoutes(
  coreId: string,
  payload: ProxyBindingCommit,
): Promise<ProxyBindingRoutesResponse> {
  const { ss_client_host: _ignored, ...rest } = payload;
  return request<ProxyBindingRoutesResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/routes`,
    {
      method: "PUT",
      body: JSON.stringify({ ...rest, mode: "routes_only" }),
    },
  );
}

export function fetchProxyBindingJob(
  coreId: string,
  signal?: AbortSignal,
): Promise<ProxyBindingJobResponse> {
  return request<ProxyBindingJobResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/job`,
    { signal },
  );
}

export function resumeProxyBindingJob(coreId: string): Promise<ProxyBindingSyncResponse> {
  return request<ProxyBindingSyncResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/resume`,
    { method: "POST" },
  );
}

export function cancelProxyBindingJob(coreId: string): Promise<ProxyBindingJobResponse> {
  return request<ProxyBindingJobResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/cancel`,
    { method: "POST" },
  );
}

export function recoverProxyBindingJob(coreId: string): Promise<ProxyBindingRecoverResponse> {
  return request<ProxyBindingRecoverResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/bindings/recover`,
    { method: "POST" },
  );
}

export function fetchProxyLineMetrics(
  coreId: string,
  days = 7,
  signal?: AbortSignal,
): Promise<ProxyLineMetricsResponse> {
  const query = new URLSearchParams({ days: String(days) });
  return request<ProxyLineMetricsResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/line-metrics?${query.toString()}`,
    { signal },
  );
}

export function triggerProxyProbe(coreId: string): Promise<ProxyProbeResponse> {
  return request<ProxyProbeResponse>(`/proxy/cores/${encodeURIComponent(coreId)}/probe`, {
    method: "POST",
  });
}

export function triggerProxyDdnsSync(coreId: string): Promise<ProxyOperationResponse> {
  return request<ProxyOperationResponse>(`/proxy/cores/${encodeURIComponent(coreId)}/ddns/sync`, {
    method: "POST",
  });
}

export function restartProxyGateway(
  coreId: string,
  payload: ProxyRestartPayload,
): Promise<ProxyOperationResponse> {
  const expectedInstanceId = payload?.expected_instance_id?.trim();
  const targetConfigVersion = payload?.target_config_version?.trim();
  if (!expectedInstanceId || !targetConfigVersion) {
    return Promise.reject(new Error("缺少网关实例或配置版本，暂无法安全重启"));
  }
  return request<ProxyOperationResponse>(`/proxy/cores/${encodeURIComponent(coreId)}/restart`, {
    method: "POST",
    body: JSON.stringify({
      expected_instance_id: expectedInstanceId,
      target_config_version: targetConfigVersion,
    }),
  });
}

export function disableProxyEgress(
  coreId: string,
  egressId: string,
  payload?: ProxyDisableEgressPayload,
): Promise<ProxyOperationResponse> {
  return request<ProxyOperationResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/egresses/${encodeURIComponent(egressId)}/disable`,
    {
      method: "POST",
      body: JSON.stringify(payload ?? {}),
    },
  );
}

export function releaseProxyEgress(
  coreId: string,
  egressId: string,
  payload?: ProxyReleaseEgressPayload,
): Promise<ProxyOperationResponse> {
  return request<ProxyOperationResponse>(
    `/proxy/cores/${encodeURIComponent(coreId)}/egresses/${encodeURIComponent(egressId)}/release`,
    {
      method: "POST",
      body: JSON.stringify(payload ?? {}),
    },
  );
}

export function revokeProxyReceiverSource(
  receiverId: string,
  sourceId: string,
): Promise<ProxyRevokeSourceResponse> {
  return request<ProxyRevokeSourceResponse>(
    `/proxy/receivers/${encodeURIComponent(receiverId)}/revoke-source`,
    {
      method: "POST",
      body: JSON.stringify({ source_id: sourceId }),
    },
  );
}

export async function exportProxyReceiverConfig(
  receiverId: string,
  downloadHandler?: (blob: Blob, filename: string) => void,
): Promise<{ filename: string }> {
  const fallback = `receiver-${receiverId}.json`;
  return withRequestTimeout(READ_TIMEOUT_MS, undefined, async (signal) => {
    const response = await authedFetch(`/proxy/receivers/${encodeURIComponent(receiverId)}/export-config`, {
      method: "POST",
      cache: "no-store",
      signal,
    });
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    const filename = parseContentDispositionFilename(response.headers.get("Content-Disposition"), fallback);
    const blob = await response.blob();
    if (downloadHandler) {
      downloadHandler(blob, filename);
    } else {
      const objectUrl = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = filename;
        link.rel = "noopener";
        link.style.display = "none";
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
      }
    }
    return { filename };
  });
}
