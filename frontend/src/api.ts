import { resolveLiveWebSocketUrl } from "./features/nodes/livePreviewLogic";
import type {
  AppSettingsConfig,
  ConfigBackupsResponse,
  ConfigDiffResponse,
  DashboardStatus,
  DetectionEventsResponse,
  LivePreviewStatus,
  NodeActionImpact,
  NodeEventsResponse,
  NodeInfo,
  NodesResponse,
  OperationalEventsResponse,
  NotificationEmailConfig,
  PreviewHealthResponse,
  RuntimeMetricsRange,
  RuntimeMetricsRequestParams,
  RuntimeMetricsResponse,
  RuntimeWindow,
  ScreenshotHistoryContextResponse,
  ScreenshotHistoryNearestResponse,
  ScreenshotHistoryPageResponse,
  SchedulerPreview,
  ScreenshotHistorySummaryResponse,
  SettingsConfigResponse,
  StuckPreviewEvent,
  StuckPreviewResponse,
  NodeTimelineEventsPageResponse,
  NodeTimelineEventSummaryResponse,
} from "./types";

export const API_BASE = import.meta.env.VITE_API_BASE ?? "";
export const AUTH_KEY = "ldplayer2.console.auth";
export const LEGACY_AUTH_KEY = "ldp-auth-token";
export const AUTH_EXPIRED_EVENT = "ldplayer2-auth-expired";
const READ_TIMEOUT_MS = 15000;
const VIEWER_TIMEOUT_MS = 8000;

class HttpStatusError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
    this.name = "HttpStatusError";
  }
}

export function isHttpStatusError(error: unknown, status: number): boolean {
  return error instanceof HttpStatusError && error.status === status;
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

async function withRequestTimeout<T>(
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

function request<T>(path: string, init?: RequestInit, timeoutMs = init?.method ? 0 : READ_TIMEOUT_MS): Promise<T> {
  async function read(requestInit?: RequestInit): Promise<T> {
    const response = await authedFetch(path, requestInit);
    if (!response.ok) {
      const text = await response.text();
      throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
    }
    return response.json() as Promise<T>;
  }
  return timeoutMs ? withRequestTimeout(timeoutMs, init?.signal, (signal) => read({ ...init, signal })) : read(init);
}

async function authedFetch(path: string, init?: RequestInit): Promise<Response> {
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

export function fetchDashboard(signal?: AbortSignal): Promise<DashboardStatus> {
  return request<DashboardStatus>("/dashboard/status", { signal });
}

export function fetchNodes(signal?: AbortSignal): Promise<NodesResponse> {
  return request<NodesResponse>("/nodes", { signal });
}

export function fetchSettingsConfig(): Promise<SettingsConfigResponse> {
  return request<SettingsConfigResponse>("/settings/config");
}

export function saveSettingsConfig(config: AppSettingsConfig): Promise<SettingsConfigResponse> {
  return request<SettingsConfigResponse>("/settings/config", {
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

type DashboardEventsQuery = {
  limit?: number;
  startAt?: string;
  endAt?: string;
  category?: string;
  severity?: string;
  coreId?: string;
  nodeId?: number;
  cursor?: string | null;
};

export function fetchDashboardEvents(query: DashboardEventsQuery = {}, signal?: AbortSignal): Promise<OperationalEventsResponse> {
  const params = new URLSearchParams();
  params.set("limit", String(query.limit ?? 20));
  if (query.startAt) params.set("start_at", query.startAt);
  if (query.endAt) params.set("end_at", query.endAt);
  if (query.category) params.set("category", query.category);
  if (query.severity) params.set("severity", query.severity);
  if (query.coreId) params.set("core_id", query.coreId);
  if (query.nodeId !== undefined) params.set("node_id", String(query.nodeId));
  if (query.cursor) params.set("cursor", query.cursor);
  return request<OperationalEventsResponse>(`/dashboard/events?${params.toString()}`, { signal });
}

export type NodeEventsQuery = {
  limit?: number;
  before?: string | null;
};

export function fetchNodeEvents(node: NodeInfo, query: NodeEventsQuery = {}): Promise<NodeEventsResponse> {
  const params = new URLSearchParams();
  params.set("limit", String(query.limit ?? 100));
  if (query.before) params.set("before", query.before);
  return request<NodeEventsResponse>(nodePath(node, `/events?${params.toString()}`));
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

export function verifySession(token: string): Promise<{ ok: boolean }> {
  return request("/auth/session", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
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
  try {
    return await request<LivePreviewStatus>("/viewer/live", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  } catch (error) {
    // Rolling-upgrade compatibility: older backends enforce extra="forbid" on LivePreviewRequest.
    if (
      payload.preferred_codec === "h264"
      && isHttpStatusError(error, 422)
      && error instanceof Error
      && error.message.includes("preferred_codec")
    ) {
      const legacyPayload = { ...payload };
      delete legacyPayload.preferred_codec;
      return request<LivePreviewStatus>("/viewer/live", {
        method: "POST",
        body: JSON.stringify(legacyPayload),
      });
    }
    throw error;
  }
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
  });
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
  const response = await authedFetch("/viewer/card-preview", {
    method: "POST",
    body: JSON.stringify(nodeTarget(node)),
    headers: { Accept: "image/jpeg" },
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    const text = await response.text();
    throw new HttpStatusError(response.status, text || `HTTP ${response.status}`);
  }
  return URL.createObjectURL(await response.blob());
}

export function launchNode(node: NodeInfo): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/launch"), { method: "POST", body: "{}" });
}

export function fetchNode(node: NodeTarget): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node));
}

export function quitNode(node: NodeInfo): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/quit"), { method: "POST", body: "{}" });
}

export function rebootNode(node: NodeInfo): Promise<NodeInfo> {
  return request<NodeInfo>(nodePath(node, "/reboot"), { method: "POST", body: "{}" });
}

export function fetchNodeActionImpact(node: NodeInfo, action: "launch" | "quit" | "reboot"): Promise<NodeActionImpact> {
  return request<NodeActionImpact>(nodePath(node, `/action-impact?action=${encodeURIComponent(action)}`));
}

export type DetectionEventsQuery = {
  limit?: number;
  before?: string | null;
};

export function fetchDetectionEvents(node: NodeInfo, query: DetectionEventsQuery = {}): Promise<DetectionEventsResponse> {
  const params = new URLSearchParams();
  params.set("limit", String(query.limit ?? 20));
  if (query.before) params.set("before", query.before);
  return request<DetectionEventsResponse>(nodePath(node, `/detection-events?${params.toString()}`));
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

function latestScreenshotPath(node: NodeTarget): string {
  const coreId = encodeURIComponent(node.core_id ?? "default");
  const nodeId = node.node_id ?? node.index;
  return `/cores/${coreId}/nodes/${nodeId}/preview/latest?t=${Date.now()}`;
}

export async function fetchLatestScreenshotObjectUrl(node: NodeTarget, signal?: AbortSignal): Promise<string | null> {
  const response = await authedFetch(latestScreenshotPath(node), {
    headers: { Accept: "image/jpeg" },
    signal,
  });
  if (response.status === 404) {
    return null;
  }
  if (!response.ok) {
    const text = await response.text();
    throw new Error(text || `HTTP ${response.status}`);
  }
  const blob = await response.blob();
  return URL.createObjectURL(blob);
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
    return URL.createObjectURL(await response.blob());
  });
}
