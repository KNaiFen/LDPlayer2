import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { chromium } from "playwright";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const PORT = Number(process.env.TIMELINE_PERF_PORT ?? 5193);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const API_PREFIX = "/__timeline_mock_api__";
const HISTORY_END_MS = Date.UTC(2026, 6, 10, 4, 0, 0);
const HISTORY_START_MS = HISTORY_END_MS - 7 * 24 * 60 * 60 * 1000;
const INITIAL_LATE_EVENT_MS = HISTORY_END_MS + 10 * 60 * 1000;
const POLLED_LATE_EVENT_MS = HISTORY_END_MS + 20 * 60 * 1000;
const HISTORY_TOTAL = 50_000;
const PRECISION_TOTAL = 2_405;
const MAX_BUCKETS = 1_024;
const POINTER_P95_LIMIT_MS = 32;
const LONG_TASK_LIMIT_MS = 100;
const SUMMARY_RENDER_LIMIT_MS = 1_000;
const IMAGE_BYTES = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
  "base64",
);

const flags = new Set(process.argv.slice(2));
const runInteractionOnly = flags.has("--interaction-only");
const runDesktop = !flags.has("--mobile-only") && !runInteractionOnly;
const runMobile = !flags.has("--desktop-only") && !runInteractionOnly;

const nodeFixture = {
  core_id: "default",
  node_id: 1,
  node_key: "default:1",
  index: 1,
  state: "idle",
  health: "idle",
  current_action: null,
  last_error: null,
  next_screenshot_at: null,
  screenshot_detection_paused_reason: null,
  cooldown_until: null,
  pending_events: 0,
  last_actor_event: null,
  last_actor_event_time: null,
  death_time: null,
  start_times: 0,
  last_screen_time: new Date(HISTORY_END_MS).toISOString(),
  screenshot_before: null,
  screenshot_now: null,
  screenshot_warn: 0,
  times: 0,
  last_end_time: "",
  group_id: "perf",
  group_name: "性能场景",
  plan_id: "perf-plan",
  plan_name: "七天五万节点",
  name: "时间轴性能节点",
  automation_enabled: false,
  runtime_windows: null,
  current_reboot_count: 0,
  last_reboot_time: null,
  current_run_seconds: 0,
  daily_metrics: {
    day: "2026-07-10",
    index: "1",
    run_seconds: 0,
    reboot_count: 0,
    launch_count: 0,
    quit_count: 0,
    screenshot_count: HISTORY_TOTAL,
    success_count: 0,
    timeout_count: 0,
    last_screenshot_name: null,
    last_event: null,
    last_event_time: null,
    last_outcome: null,
    last_outcome_time: null,
  },
  current_plan: null,
  attention_level: "normal",
  attention_score: 0,
  attention_reasons: [],
  core_online: true,
};

const dashboardFixture = {
  task_center: {
    running: false,
    state: "stopped",
    resume_available: false,
    stop_requested: false,
    scheduler: {
      lifecycle_state: "stopped",
      resume_available: false,
      resume_loaded_at: null,
      current_times: 0,
      current_times_by_group: {},
      current_times_by_plan: {},
      current_window: null,
      current_windows: [],
      launch_queue: [],
      launch_queue_indexes: [],
      running_indexes: [],
      running_node_keys: [],
      window_completed_indexes: {},
      window_completed_node_keys: {},
      actor_states: {},
      last_replan_reason: null,
      last_replan_time: null,
    },
  },
  summary: {
    day: "2026-07-10",
    total_run_seconds: 0,
    total_reboots: 0,
    total_launches: 0,
    total_quits: 0,
    total_screenshots: HISTORY_TOTAL,
    total_successes: 0,
    total_timeouts: 0,
    total_nodes: 1,
    running_nodes: 0,
    launch_queue_size: 0,
  },
  health_counts: { idle: 1 },
  attention_summary: { normal: 1 },
  window_progress: [],
  anomaly_ranking: [],
  reboot_ranking: [],
  nodes: [nodeFixture],
};

function createMockLog() {
  return {
    requests: [],
    dangerousRequests: [],
    unexpectedRequests: [],
    summaryRequests: [],
    eventSummaryRequests: [],
    eventSummaryResponses: [],
    eventSummaryRequestCount: 0,
    eventPageRequests: [],
    historyRequests: [],
    nearestRequests: [],
    nearestGate: null,
    contextRequests: [],
    thumbnailRequests: [],
    precisionPagesStarted: 0,
    precisionPagesCompleted: 0,
    precisionEventPagesStarted: 0,
    precisionEventPagesCompleted: 0,
    precisionGate: null,
    precisionAbortGate: null,
    precisionEventPageSizeOverride: null,
    precisionEventCursorFailuresRemaining: 0,
    nodeEventRequests: [],
    nodeEventResponses: [],
    eventSummaryScenario: null,
    timelineEventsOverride: null,
    itemsById: new Map(),
    precisionCache: new Map(),
    precisionEventCache: new Map(),
  };
}

function historyItem(id, capturedAtMs, eventPreview = false) {
  return {
    id,
    captured_at: new Date(capturedAtMs).toISOString(),
    captured_at_ms: capturedAtMs,
    size: 48_000,
    event_preview: eventPreview,
  };
}

function rememberItem(log, item) {
  if (item) log.itemsById.set(item.id, item);
  return item;
}

function allocateCount(total, bucketCount, index) {
  return Math.floor(total / bucketCount) + (index < total % bucketCount ? 1 : 0);
}

function makeSummary(url, log) {
  const requestedBucketCount = Number(url.searchParams.get("bucket_count") ?? 256);
  const bucketCount = Math.max(1, Math.min(MAX_BUCKETS, Math.floor(requestedBucketCount)));
  const preset = url.searchParams.get("preset");
  const presetHours = { "1h": 1, "6h": 6, "12h": 12, "24h": 24, "3d": 72, "7d": 168, "30d": 720 }[preset];
  const fallbackStart = Number.isFinite(presetHours)
    ? HISTORY_END_MS - presetHours * 60 * 60 * 1000
    : HISTORY_START_MS;
  const requestedStart = Number(url.searchParams.get("start_ms") ?? fallbackStart);
  const requestedEnd = Number(url.searchParams.get("end_ms") ?? HISTORY_END_MS);
  const windowStart = Number.isFinite(requestedStart) ? requestedStart : HISTORY_START_MS;
  const windowEnd = Number.isFinite(requestedEnd) && requestedEnd > windowStart
    ? requestedEnd
    : windowStart + 1;
  const overlapStart = Math.max(windowStart, HISTORY_START_MS);
  const overlapEnd = Math.min(windowEnd, HISTORY_END_MS);
  const visibleFraction = Math.max(0, overlapEnd - overlapStart)
    / Math.max(1, HISTORY_END_MS - HISTORY_START_MS);
  const totalCount = Math.max(0, Math.min(HISTORY_TOTAL, Math.round(HISTORY_TOTAL * visibleFraction)));
  const eventPreviewCount = Math.round(totalCount * 0.08);
  const regularCount = totalCount - eventPreviewCount;
  const bucketWidth = (windowEnd - windowStart) / bucketCount;
  const buckets = Array.from({ length: bucketCount }, (_, index) => {
    const startMs = Math.round(windowStart + bucketWidth * index);
    const endMs = index === bucketCount - 1
      ? windowEnd
      : Math.round(windowStart + bucketWidth * (index + 1));
    const regularBucketCount = allocateCount(regularCount, bucketCount, index);
    const eventBucketCount = allocateCount(eventPreviewCount, bucketCount, index);
    const representativeMs = Math.round((startMs + endMs) / 2);
    const regularItem = regularBucketCount > 0
      ? rememberItem(log, historyItem(`summary-r-${startMs}-${index}`, representativeMs, false))
      : null;
    const eventItem = eventBucketCount > 0
      ? rememberItem(log, historyItem(`summary-e-${startMs}-${index}`, representativeMs + 1, true))
      : null;
    return {
      index,
      start_ms: startMs,
      end_ms: endMs,
      regular_count: regularBucketCount,
      event_preview_count: eventBucketCount,
      regular_item: regularItem,
      event_item: eventItem,
    };
  });
  const response = {
    history_start_ms: HISTORY_START_MS,
    history_end_ms: HISTORY_END_MS,
    window_start_ms: windowStart,
    window_end_ms: windowEnd,
    total_count: totalCount,
    regular_count: regularCount,
    event_preview_count: eventPreviewCount,
    bucket_count: bucketCount,
    revision: "timeline-perf-r1",
    buckets,
  };
  log.summaryRequests.push({
    requestedBucketCount,
    bucketCount,
    startMs: windowStart,
    endMs: windowEnd,
    totalCount,
  });
  return response;
}

function precisionItems(startMs, endMs, eventPreview) {
  const span = Math.max(1, endMs - startMs);
  const allItems = Array.from({ length: PRECISION_TOTAL }, (_, index) => {
    const capturedAtMs = Math.round(startMs + (span * index) / Math.max(1, PRECISION_TOTAL - 1));
    return historyItem(`precision-${startMs}-${index}`, capturedAtMs, index % 11 === 0);
  });
  if (eventPreview === null) return allItems;
  return allItems.filter((item) => item.event_preview === eventPreview);
}

function getPrecisionItems(url, log) {
  const startMs = Number(url.searchParams.get("start_ms") ?? HISTORY_START_MS);
  const endMs = Number(url.searchParams.get("end_ms") ?? HISTORY_END_MS);
  const rawEventPreview = url.searchParams.get("event_preview");
  const eventPreview = rawEventPreview === null ? null : rawEventPreview === "true" || rawEventPreview === "1";
  const cacheKey = `${startMs}:${endMs}:${rawEventPreview ?? "all"}`;
  if (!log.precisionCache.has(cacheKey)) {
    const items = precisionItems(startMs, endMs, eventPreview);
    for (const item of items) rememberItem(log, item);
    log.precisionCache.set(cacheKey, items);
  }
  return log.precisionCache.get(cacheKey);
}

function makeTimelineEvents() {
  const kinds = ["launch", "stop_success", "timeout_stop", "reboot"];
  return Array.from({ length: 100 }, (_, index) => {
    const createdAtMs = HISTORY_START_MS + Math.round(((index + 1) / 101) * (HISTORY_END_MS - HISTORY_START_MS));
    const createdAt = new Date(createdAtMs).toISOString();
    const timelineKind = kinds[index % kinds.length];
    return {
      id: `event-${index}`,
      created_at: createdAt,
      source: "scheduler",
      kind: timelineKind,
      category: "node",
      severity: "info",
      node_key: "default:1",
      action: timelineKind,
      label: `事件 ${index}`,
      message: "性能场景事件",
      timeline_kind: timelineKind,
      payload: {
        preview_uploaded: true,
        screenshot_captured_at: createdAt,
        screenshot_name: `event-${index}.jpg`,
      },
    };
  });
}

function makeRecentNodeEvents() {
  const recentStartMs = HISTORY_END_MS - 3 * 24 * 60 * 60 * 1000;
  return makeTimelineEvents().map((event, index, events) => {
    const createdAtMs = recentStartMs
      + Math.round(((index + 1) / (events.length + 1)) * (HISTORY_END_MS - recentStartMs));
    const createdAt = new Date(createdAtMs).toISOString();
    return {
      ...event,
      created_at: createdAt,
      payload: {
        ...event.payload,
        screenshot_captured_at: createdAt,
      },
    };
  });
}

function emptyTimelineEventCounts() {
  return { launch: 0, stop_success: 0, timeout_stop: 0, reboot: 0, other: 0 };
}

function emptyTimelineEventRepresentatives() {
  return { launch: null, stop_success: null, timeout_stop: null, reboot: null, other: null };
}

function timelineEventGroup(event) {
  return ["launch", "stop_success", "timeout_stop", "reboot"].includes(event.timeline_kind)
    ? event.timeline_kind
    : "other";
}

function makeTimelineEventSummary(url, log, events = makeTimelineEvents()) {
  const requestedBucketCount = Number(url.searchParams.get("bucket_count") ?? 256);
  const bucketCount = Math.max(1, Math.min(MAX_BUCKETS, Math.floor(requestedBucketCount)));
  const windowStartMs = Number(url.searchParams.get("start_ms") ?? HISTORY_START_MS);
  const windowEndMs = Number(url.searchParams.get("end_ms") ?? HISTORY_END_MS);
  const sortedEvents = [...events].sort((left, right) => (
    new Date(left.created_at).getTime() - new Date(right.created_at).getTime()
      || left.id.localeCompare(right.id)
  ));
  const visibleEvents = sortedEvents.filter((event) => {
    const timeMs = new Date(event.created_at).getTime();
    return timeMs >= windowStartMs && timeMs <= windowEndMs;
  });
  const counts = emptyTimelineEventCounts();
  for (const event of visibleEvents) counts[timelineEventGroup(event)] += 1;
  const bucketWidth = Math.max(1, windowEndMs - windowStartMs) / bucketCount;
  const bucketsByIndex = new Map();
  for (const event of visibleEvents) {
    const timeMs = new Date(event.created_at).getTime();
    const index = Math.max(0, Math.min(
      bucketCount - 1,
      Math.floor(((timeMs - windowStartMs) / Math.max(1, windowEndMs - windowStartMs)) * bucketCount),
    ));
    const startMs = Math.round(windowStartMs + bucketWidth * index);
    const endMs = index === bucketCount - 1
      ? windowEndMs
      : Math.round(windowStartMs + bucketWidth * (index + 1));
    const bucket = bucketsByIndex.get(index) ?? {
      index,
      start_ms: startMs,
      end_ms: endMs,
      counts: emptyTimelineEventCounts(),
      representatives: emptyTimelineEventRepresentatives(),
    };
    const group = timelineEventGroup(event);
    bucket.counts[group] += 1;
    const current = bucket.representatives[group];
    const midpointMs = (startMs + endMs) / 2;
    const currentDelta = current
      ? Math.abs(new Date(current.created_at).getTime() - midpointMs)
      : Number.POSITIVE_INFINITY;
    const nextDelta = Math.abs(timeMs - midpointMs);
    if (nextDelta < currentDelta || (
      nextDelta === currentDelta
      && (!current || timeMs < new Date(current.created_at).getTime() || event.id < current.id)
    )) {
      bucket.representatives[group] = event;
    }
    bucketsByIndex.set(index, bucket);
  }
  const historyTimes = sortedEvents.map((event) => new Date(event.created_at).getTime());
  const response = {
    core_id: "default",
    node_id: 1,
    node_key: "default:1",
    history_start_ms: historyTimes.length ? Math.min(...historyTimes) : null,
    history_end_ms: historyTimes.length ? Math.max(...historyTimes) : null,
    window_start_ms: windowStartMs,
    window_end_ms: windowEndMs,
    total_count: visibleEvents.length,
    counts,
    bucket_count: bucketCount,
    revision: `timeline-events-${sortedEvents.length}-${historyTimes.at(-1) ?? "empty"}`,
    buckets: [...bucketsByIndex.values()].sort((left, right) => left.index - right.index),
  };
  log.eventSummaryRequests.push({
    requestedBucketCount,
    bucketCount,
    startMs: windowStartMs,
    endMs: windowEndMs,
    totalCount: visibleEvents.length,
  });
  return response;
}

function precisionTimelineEvents(startMs, endMs) {
  const span = Math.max(1, endMs - startMs);
  return Array.from({ length: Math.max(12, Math.floor(PRECISION_TOTAL / 8)) }, (_, index) => {
    const createdAtMs = Math.round(startMs + (span * index) / Math.max(1, Math.floor(PRECISION_TOTAL / 8) - 1));
    return makeLateTimelineEvent(`precision-event-${startMs}-${index}`, createdAtMs, `精细事件 ${index}`);
  });
}

function makeLateTimelineEvent(id, createdAtMs, label) {
  const createdAt = new Date(createdAtMs).toISOString();
  return {
    id,
    created_at: createdAt,
    source: "scheduler",
    kind: "launch",
    category: "node",
    severity: "info",
    node_key: "default:1",
    action: "launch",
    label,
    message: label,
    timeline_kind: "launch",
    payload: { preview_uploaded: false },
  };
}

function safeAuxiliaryResponse(pathname) {
  if (pathname === "/dashboard/scheduler-preview") {
    return {
      ok: true,
      generated_at: new Date(HISTORY_END_MS).toISOString(),
      scenario: "current",
      active_windows: [],
      capacity: { max_running_nodes: 1, running_nodes: 0, available_slots: 1 },
      running_nodes: [],
      launch_queue: [],
      eligible_nodes: [],
      blocked_nodes: [],
      notes: [],
    };
  }
  if (pathname === "/dashboard/preview-health") {
    return {
      generated_at: new Date(HISTORY_END_MS).toISOString(),
      stale_after_seconds: 300,
      worker: {
        running: false,
        last_round_started_at: null,
        last_round_finished_at: null,
        next_round_after: null,
        last_wakeup_at: null,
        last_wakeup_reason: null,
        last_error: null,
        last_round_running_nodes: 0,
        last_round_requested: 0,
        last_round_skipped_offline: 0,
        last_round_skipped_startup: 0,
        last_round_skipped_not_running: 0,
      },
      nodes: [],
    };
  }
  if (pathname === "/metrics/runtime") {
    return {
      range: "day",
      start_day: "2026-07-10",
      end_day: "2026-07-10",
      generated_at: new Date(HISTORY_END_MS).toISOString(),
      summary: {
        sample_days: 1,
        avg_daily_success_count: 0,
        avg_daily_timeout_count: 0,
        avg_daily_error_count: 0,
        success_count: 0,
        timeout_count: 0,
        error_count: 0,
      },
      groups: [],
    };
  }
  if (pathname === "/dashboard/events") return { events: [] };
  if (pathname === "/dashboard/stuck-previews") {
    return {
      day: "2026-07-10",
      start_day: "2026-07-10",
      end_day: "2026-07-10",
      total_events: 0,
      preview_count: 0,
      node_count: 0,
      summary_only: true,
      limit: 0,
      cursor: null,
      has_more: false,
      next_cursor: null,
      nodes: [],
    };
  }
  return null;
}

function isDangerousRequest(method, pathname) {
  return method === "DELETE"
    || method === "PATCH"
    || method === "PUT"
    || /\/(?:task-center\/(?:start|stop|pause|resume)|commands(?:\/|$)|emulators(?:\/|$))/.test(pathname)
    || /\/nodes\/\d+\/(?:launch|quit|reboot|screenshot|runtime-windows)$/.test(pathname);
}

function isViteDocumentOrAssetRequest(method, pathname) {
  if (method !== "GET" && method !== "HEAD") return false;
  return pathname === "/"
    || pathname === "/index.html"
    || pathname === "/favicon.svg"
    || pathname === "/favicon.ico"
    || pathname === "/apple-touch-icon.png"
    || pathname.startsWith("/@")
    || pathname.startsWith("/src/")
    || pathname.startsWith("/node_modules/")
    || pathname.startsWith("/assets/");
}

async function attachApiMocks(page, log) {
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if ((url.protocol === "http:" || url.protocol === "https:") && url.origin !== BASE_URL) {
      log.unexpectedRequests.push({
        method: request.method(),
        pathname: url.pathname,
        search: url.search,
        externalOrigin: url.origin,
      });
      await route.abort("blockedbyclient");
      return;
    }
    if (!isViteDocumentOrAssetRequest(request.method(), url.pathname)) {
      const entry = { method: request.method(), pathname: url.pathname, search: url.search };
      if (request.method() !== "GET" && request.method() !== "HEAD") {
        log.dangerousRequests.push(entry);
      } else {
        log.unexpectedRequests.push(entry);
      }
      await route.abort("blockedbyclient");
      return;
    }
    await route.continue();
  });
  await page.route(`**${API_PREFIX}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const prefixIndex = url.pathname.indexOf(API_PREFIX);
    const pathname = url.pathname.slice(prefixIndex + API_PREFIX.length) || "/";
    const method = request.method();
    log.requests.push({ method, pathname, search: url.search });

    if (isDangerousRequest(method, pathname)) {
      log.dangerousRequests.push({ method, pathname });
      await route.abort("blockedbyclient");
      return;
    }

    const json = async (body, status = 200) => route.fulfill({
      status,
      contentType: "application/json",
      body: JSON.stringify(body),
    });

    if (pathname === "/auth/session" && method === "POST") return json({ ok: true });
    if (pathname === "/viewer/ping" && method === "POST") {
      return json({ last_seen_at: new Date(HISTORY_END_MS).toISOString() });
    }
    if (pathname === "/dashboard/status" && method === "GET") return json(dashboardFixture);
    if (pathname === "/nodes" && method === "GET") return json({ nodes: [nodeFixture] });

    const auxiliary = safeAuxiliaryResponse(pathname);
    if (auxiliary !== null && method === "GET") return json(auxiliary);

    if (pathname === "/cores/default/nodes/1" && method === "GET") return json(nodeFixture);
    if (pathname === "/cores/default/nodes/1/detection-events" && method === "GET") {
      return json({
        core_id: "default",
        node_id: 1,
        node_key: "default:1",
        limit: 20,
        before: null,
        has_more: false,
        next_before: null,
        events: [],
      });
    }
    if (pathname === "/cores/default/nodes/1/events" && method === "GET") {
      const requestNumber = log.nodeEventRequests.length + 1;
      log.nodeEventRequests.push({ requestNumber, started: true, completed: false });
      const events = makeRecentNodeEvents();
      log.nodeEventRequests[requestNumber - 1].completed = true;
      log.nodeEventResponses.push({ requestNumber, status: 200, events: events.map((event) => event.id) });
      return json({
        core_id: "default",
        node_id: 1,
        node_key: "default:1",
        limit: 100,
        before: null,
        has_more: false,
        next_before: null,
        events,
      });
    }
    if (pathname === "/cores/default/nodes/1/timeline/events/summary" && method === "GET") {
      const requestNumber = ++log.eventSummaryRequestCount;
      let events = log.timelineEventsOverride ?? makeTimelineEvents();
      const scenario = log.eventSummaryScenario;
      if (scenario) {
        const requestedEndMs = Number(url.searchParams.get("end_ms"));
        const isFirstAlignedRequest = scenario.alignedEndMs === requestedEndMs
          && !scenario.alignedResponseServed;
        if (isFirstAlignedRequest) {
          scenario.alignedResponseServed = true;
          events = scenario.firstResponseEvents;
        } else if (scenario.failFirst && !scenario.failedOnce) {
          scenario.failedOnce = true;
          events = scenario.firstResponseEvents;
        } else if (scenario.alignedResponseServed || scenario.failFirst) {
          scenario.pollGate.claimed = true;
          await scenario.pollGate.promise;
          events = scenario.pollResponseEvents;
        } else {
          events = scenario.firstResponseEvents;
        }
      }
      const response = makeTimelineEventSummary(url, log, events);
      if (scenario?.failFirst && scenario.failedOnce && !scenario.failureReturned) {
        scenario.failureReturned = true;
        log.eventSummaryResponses.push({ requestNumber, status: 503, events: [] });
        return json({ detail: "mock first timeline event summary failure" }, 503);
      }
      log.eventSummaryResponses.push({
        requestNumber,
        status: 200,
        events: events.map((event) => event.id),
      });
      return json(response);
    }
    if (pathname === "/cores/default/nodes/1/timeline/events" && method === "GET") {
      const startMs = Number(url.searchParams.get("start_ms") ?? HISTORY_START_MS);
      const endMs = Number(url.searchParams.get("end_ms") ?? HISTORY_END_MS);
      const cacheKey = `${startMs}:${endMs}`;
      if (!log.precisionEventCache.has(cacheKey)) {
        const events = (log.timelineEventsOverride ?? precisionTimelineEvents(startMs, endMs))
          .filter((event) => {
            const timeMs = new Date(event.created_at).getTime();
            return timeMs >= startMs && timeMs <= endMs;
          });
        log.precisionEventCache.set(cacheKey, events);
      }
      const events = log.precisionEventCache.get(cacheKey);
      const requestedLimit = Math.max(1, Number(url.searchParams.get("limit") ?? 2_000));
      const limit = Math.min(5_000, requestedLimit, log.precisionEventPageSizeOverride ?? 5_000);
      const offset = Math.max(0, Number(url.searchParams.get("cursor") ?? 0));
      const pageEvents = events.slice(offset, offset + limit);
      const nextOffset = offset + pageEvents.length;
      const nextCursor = nextOffset < events.length ? String(nextOffset) : null;
      const requestRecord = {
        startMs,
        endMs,
        cursor: url.searchParams.get("cursor"),
        completed: false,
      };
      log.eventPageRequests.push(requestRecord);
      log.precisionEventPagesStarted += 1;
      const abortGate = log.precisionAbortGate;
      if (offset === 0 && abortGate) {
        abortGate.claimed = true;
        abortGate.claimCount = (abortGate.claimCount ?? 0) + 1;
        await abortGate.promise;
      }
      const gate = log.precisionGate;
      if (offset === 0 && gate && !gate.claimed) {
        gate.claimed = true;
        await gate.promise;
      }
      if (offset > 0 && log.precisionEventCursorFailuresRemaining > 0) {
        log.precisionEventCursorFailuresRemaining -= 1;
        log.precisionEventPagesCompleted += 1;
        requestRecord.completed = true;
        requestRecord.status = 422;
        return json({ detail: "invalid timeline cursor" }, 422);
      }
      log.precisionEventPagesCompleted += 1;
      requestRecord.completed = true;
      requestRecord.status = 200;
      requestRecord.eventCount = pageEvents.length;
      requestRecord.nextCursor = nextCursor;
      return json({
        core_id: "default",
        node_id: 1,
        node_key: "default:1",
        start_ms: startMs,
        end_ms: endMs,
        limit,
        revision: `precision-events-${startMs}-${endMs}`,
        total_count: events.length,
        events: pageEvents,
        next_cursor: nextCursor,
        has_more: nextCursor !== null,
      });
    }
    if (pathname === "/cores/default/nodes/1/preview/latest" && method === "GET") {
      return route.fulfill({ status: 404, body: "" });
    }
    if (pathname === "/cores/default/nodes/1/preview/history/summary" && method === "GET") {
      return json(makeSummary(url, log));
    }
    if (pathname === "/cores/default/nodes/1/preview/history/nearest" && method === "GET") {
      const targetMs = Math.max(
        HISTORY_START_MS,
        Math.min(HISTORY_END_MS, Number(url.searchParams.get("target_ms") ?? HISTORY_END_MS)),
      );
      const rawEventPreview = url.searchParams.get("event_preview");
      const eventPreview = ["true", "1"].includes(rawEventPreview ?? "");
      const gate = log.nearestGate;
      if (gate && !gate.claimed) {
        gate.claimed = true;
        await gate.promise;
      }
      const item = rememberItem(log, historyItem(`nearest-${targetMs}-${eventPreview ? "e" : "r"}`, targetMs, eventPreview));
      log.nearestRequests.push({ targetMs, eventPreview: rawEventPreview === null ? null : eventPreview });
      return json({ item });
    }

    const contextMatch = pathname.match(/^\/cores\/default\/nodes\/1\/preview\/history\/([^/]+)\/context$/);
    if (contextMatch && method === "GET") {
      const imageId = decodeURIComponent(contextMatch[1]);
      const item = log.itemsById.get(imageId) ?? historyItem(imageId, HISTORY_END_MS, false);
      const startMs = Number(url.searchParams.get("start_ms") ?? HISTORY_START_MS);
      const endMs = Number(url.searchParams.get("end_ms") ?? HISTORY_END_MS);
      const fraction = (item.captured_at_ms - startMs) / Math.max(1, endMs - startMs);
      const index = Math.max(0, Math.min(HISTORY_TOTAL - 1, Math.round(fraction * (HISTORY_TOTAL - 1))));
      const step = Math.max(1, Math.round((endMs - startMs) / HISTORY_TOTAL));
      const previous = index > 0
        ? rememberItem(log, historyItem(`context-prev-${item.captured_at_ms}`, item.captured_at_ms - step, item.event_preview))
        : null;
      const next = index < HISTORY_TOTAL - 1
        ? rememberItem(log, historyItem(`context-next-${item.captured_at_ms}`, item.captured_at_ms + step, item.event_preview))
        : null;
      log.contextRequests.push({ imageId, startMs, endMs });
      return json({ item, index, total: HISTORY_TOTAL, previous, next });
    }

    if (pathname === "/cores/default/nodes/1/preview/history" && method === "GET") {
      const bounded = url.searchParams.has("start_ms") && url.searchParams.has("end_ms");
      log.historyRequests.push({
        bounded,
        startMs: Number(url.searchParams.get("start_ms")),
        endMs: Number(url.searchParams.get("end_ms")),
        cursor: url.searchParams.get("cursor"),
        eventPreview: url.searchParams.get("event_preview"),
        completed: false,
        search: url.search,
      });
      if (!bounded) return json({ error: "unbounded history is forbidden in this benchmark" }, 409);
      log.precisionPagesStarted += 1;
      const items = getPrecisionItems(url, log);
      const requestedLimit = Math.max(1, Number(url.searchParams.get("limit") ?? 2_000));
      const limit = Math.min(2_000, requestedLimit);
      const offset = Math.max(0, Number(url.searchParams.get("cursor") ?? 0));
      const pageItems = items.slice(offset, offset + limit);
      const nextOffset = offset + pageItems.length;
      const requestRecord = log.historyRequests.at(-1);
      const abortGate = log.precisionAbortGate;
      if (offset === 0 && abortGate) {
        abortGate.claimed = true;
        abortGate.claimCount = (abortGate.claimCount ?? 0) + 1;
        await abortGate.promise;
      }
      const gate = log.precisionGate;
      if (offset === 0 && gate && !gate.claimed) {
        gate.claimed = true;
        await gate.promise;
      }
      const nextCursor = nextOffset < items.length ? String(nextOffset) : null;
      log.precisionPagesCompleted += 1;
      if (requestRecord) {
        requestRecord.completed = true;
        requestRecord.itemCount = pageItems.length;
        requestRecord.nextCursor = nextCursor;
      }
      return json({
        items: pageItems,
        next_cursor: nextCursor,
        has_more: nextCursor !== null,
        total_count: items.length,
      });
    }

    const imageMatch = pathname.match(/^\/cores\/default\/nodes\/1\/preview\/history\/([^/]+)(\/thumbnail)?$/);
    if (imageMatch && method === "GET") {
      if (imageMatch[2]) log.thumbnailRequests.push(decodeURIComponent(imageMatch[1]));
      return route.fulfill({ status: 200, contentType: "image/png", body: IMAGE_BYTES });
    }

    log.unexpectedRequests.push({ method, pathname, search: url.search });
    await route.abort("blockedbyclient");
  });
}

async function installPerformanceProbe(context) {
  await context.addInitScript(() => {
    const state = {
      pointerLatencies: [],
      longTasks: [],
      resetAt: 0,
    };
    globalThis.__timelinePerf = {
      probeReady: true,
      longTaskSupported: false,
      pointerLatencies: state.pointerLatencies,
      longTasks: state.longTasks,
      reset() {
        state.resetAt = performance.now();
        state.pointerLatencies.length = 0;
        state.longTasks.length = 0;
      },
    };
    document.addEventListener("pointermove", () => {
      const startedAt = performance.now();
      requestAnimationFrame(() => {
        if (startedAt >= state.resetAt) state.pointerLatencies.push(performance.now() - startedAt);
      });
    }, { capture: true, passive: true });
    try {
      const observer = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (entry.startTime >= state.resetAt) state.longTasks.push(entry.duration);
        }
      });
      observer.observe({ type: "longtask", buffered: true });
      globalThis.__timelinePerf.longTaskSupported = true;
    } catch {
      globalThis.__timelinePerf.longTaskSupported = false;
    }
  });
}

async function openNodeDetailPanel(page, log) {
  await attachApiMocks(page, log);
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  await page.addInitScript(() => {
    localStorage.setItem("ldplayer2.console.auth", "timeline-perf-token");
    const nativeFetch = window.fetch.bind(window);
    globalThis.__timelineAbortProbe = [];
    window.fetch = async (...args) => {
      const input = args[0];
      const requestUrl = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      try {
        return await nativeFetch(...args);
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
          globalThis.__timelineAbortProbe.push(new URL(requestUrl, window.location.href).pathname);
        }
        throw error;
      }
    };
  });
  await page.goto(BASE_URL, { waitUntil: "domcontentloaded" });
  await page.getByTitle("节点", { exact: true }).waitFor({ state: "attached" });
  await page.getByTitle("节点", { exact: true }).click();
  await page.getByTitle("节点详情").waitFor({ state: "visible" });
  await page.getByTitle("节点详情").click();
  const panel = page.locator(".history-panel");
  await panel.waitFor({ state: "visible" });
  return { panel, pageErrors };
}

async function openTimeline(page, log) {
  const { panel, pageErrors } = await openNodeDetailPanel(page, log);
  const track = panel.locator(".history-timeline-track");
  try {
    await track.waitFor({ state: "visible", timeout: 10_000 });
  } catch (error) {
    const panelText = await panel.innerText().catch(() => "<面板不可读>");
    throw new Error([
      `时间轴轨道未渲染: ${error instanceof Error ? error.message : String(error)}`,
      `面板内容: ${panelText}`,
      `历史请求: ${JSON.stringify(log.historyRequests)}`,
      `未识别接口: ${JSON.stringify(log.unexpectedRequests)}`,
    ].join("\n"));
  }
  await track.scrollIntoViewIfNeeded();
  const customWindowInputs = await page.evaluate(([startMs, endMs]) => {
    const toLocal = (value) => {
      const date = new Date(value);
      const localDate = new Date(value - date.getTimezoneOffset() * 60_000);
      return localDate.toISOString().slice(0, 16);
    };
    return [toLocal(startMs), toLocal(endMs)];
  }, [HISTORY_START_MS, HISTORY_END_MS]);
  await panel.getByRole("button", { name: "自定义", exact: true }).click();
  const customInputs = panel.locator(".history-custom-popover input");
  await customInputs.nth(0).fill(customWindowInputs[0]);
  await customInputs.nth(1).fill(customWindowInputs[1]);
  const summaryStartedAt = await page.evaluate(() => {
    const probe = globalThis.__timelinePerf;
    if (!probe?.probeReady) return null;
    probe.reset();
    return performance.now();
  });
  await panel.locator(".history-custom-popover").getByRole("button", { name: "应用" }).click();
  await waitUntil(() => log.summaryRequests.some((request) => (
    request.totalCount === HISTORY_TOTAL && request.endMs - request.startMs >= 6.9 * 24 * 60 * 60 * 1000
  )), 5_000, "七天摘要请求");
  await waitUntil(() => log.eventSummaryRequests.some((request) => (
    request.endMs - request.startMs >= 6.9 * 24 * 60 * 60 * 1000
  )), 5_000, "七天事件摘要请求");
  await page.waitForTimeout(80);
  assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
  return { panel, track, pageErrors, summaryStartedAt };
}

function bucketMarkerSelector() {
  return [
    "[data-history-bucket-kind]",
    ".history-timeline-bucket",
    ".history-density-bucket",
    ".history-density-segment",
    ".history-screenshot-bucket",
    ".history-event-bucket",
  ].join(",");
}

async function assertMainTimelineBudget(page, track, log) {
  const box = await track.boundingBox();
  assert.ok(box && box.width > 0, "主时间轴没有可测量宽度");
  const expectedBuckets = Math.max(64, Math.min(MAX_BUCKETS, Math.ceil(box.width / 3)));
  await waitUntil(() => log.summaryRequests.some((request) => (
    request.totalCount === HISTORY_TOTAL
      && Math.abs(request.requestedBucketCount - expectedBuckets) <= 20
  )), 3_000, "ResizeObserver 更新摘要桶数");
  const summary = [...log.summaryRequests].reverse().find((request) => (
    request.totalCount === HISTORY_TOTAL
      && Math.abs(request.requestedBucketCount - expectedBuckets) <= 20
  ));
  assert.ok(summary, "未捕获七天摘要请求");
  assert.ok(summary.requestedBucketCount >= 64, `桶数低于最小值: ${summary.requestedBucketCount}`);
  assert.ok(summary.requestedBucketCount <= MAX_BUCKETS, `桶数超过上限: ${summary.requestedBucketCount}`);
  assert.ok(
    Math.abs(summary.requestedBucketCount - expectedBuckets) <= 20,
    `桶数 ${summary.requestedBucketCount} 与轨道宽度预算 ${expectedBuckets} 偏差过大`,
  );
  const markerCount = await track.locator(bucketMarkerSelector()).count();
  assert.ok(markerCount > 0, "未找到主轨道聚合标记，请为聚合层保留稳定类名或 data-history-bucket-kind");
  const screenshotMarkers = track.locator('[data-history-bucket-kind="regular"]');
  const screenshotMarkerCount = await screenshotMarkers.count();
  const screenshotCountSum = await screenshotMarkers.evaluateAll((elements) => elements.reduce(
    (total, element) => total + Number(element.getAttribute("data-history-count") ?? 0),
    0,
  ));
  assert.equal(screenshotMarkerCount, summary.bucketCount, "七天摘要的非空截图桶没有全部渲染");
  assert.equal(screenshotCountSum, HISTORY_TOTAL, "主轨道聚合标记计数未守恒到 5 万节点");
  const eventMarkerCount = await track.locator('[data-history-bucket-kind="event"]').count();
  const latestEventSummary = log.eventSummaryRequests.at(-1);
  assert.ok(latestEventSummary, "未捕获七天事件摘要请求");
  assert.ok(eventMarkerCount <= latestEventSummary.bucketCount, "主事件标记超过事件摘要桶预算");
  const markerBudget = summary.bucketCount * 2 + 12;
  assert.ok(markerCount <= markerBudget, `主轨道标记 DOM ${markerCount} 超过预算 ${markerBudget}`);
  const descendantCount = await track.locator("*").count();
  const descendantBudget = markerBudget + 20;
  assert.ok(descendantCount <= descendantBudget, `主轨道全部 DOM ${descendantCount} 超过预算 ${descendantBudget}`);
  assert.equal(
    log.historyRequests.filter((request) => !request.bounded).length,
    0,
    "主轨道加载阶段调用了无范围全量历史接口",
  );
  assert.equal(log.eventPageRequests.length, 0, "主轨道加载阶段调用了精细事件分页接口");
  return {
    trackWidth: box.width,
    bucketCount: summary.bucketCount,
    markerCount,
    markerBudget,
    screenshotMarkerCount,
    screenshotCountSum,
    descendantCount,
    descendantBudget,
  };
}

async function exerciseHoverDebounce(page, track, log) {
  const box = await track.boundingBox();
  assert.ok(box, "无法定位主时间轴");
  log.thumbnailRequests.length = 0;
  await track.evaluate((element, bounds) => {
    for (let step = 0; step <= 32; step += 1) {
      element.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        pointerType: "mouse",
        isPrimary: true,
        buttons: 0,
        clientX: bounds.x + bounds.width * (0.08 + (0.84 * step) / 32),
        clientY: bounds.y + bounds.height * 0.25,
      }));
    }
  }, box);
  await page.waitForTimeout(45);
  assert.equal(log.thumbnailRequests.length, 0, "快速滑动期间提前请求了缩略图");
  await page.waitForTimeout(100);
  assert.equal(log.thumbnailRequests.length, 1, `稳定停留后缩略图请求数应为 1，实际 ${log.thumbnailRequests.length}`);
  return log.thumbnailRequests.length;
}

async function exerciseRegularClickAbortsPrecisionPrefetch(page, track, log) {
  const box = await track.boundingBox();
  assert.ok(box, "无法定位普通点击时间轴");
  await waitUntil(
    () => log.precisionPagesStarted === log.precisionPagesCompleted
      && log.precisionEventPagesStarted === log.precisionEventPagesCompleted,
    5_000,
    "普通点击取消前的精细预取完成",
  );
  const gate = createDeferredGate();
  gate.claimCount = 0;
  log.precisionAbortGate = gate;
  const abortCountBefore = await page.evaluate(() => globalThis.__timelineAbortProbe.length);
  try {
    await page.mouse.click(box.x + box.width * 0.32, box.y + box.height * 0.25);
    await page.locator(".history-lightbox").waitFor({ state: "visible", timeout: 2_000 });
    await waitUntil(() => gate.claimCount >= 2, 2_000, "普通点击启动截图与事件预取");
    await waitUntil(async () => (
      await page.evaluate(() => globalThis.__timelineAbortProbe.length)
    ) >= abortCountBefore + 2, 2_000, "普通点击中止精细双分页");
    const abortedPaths = await page.evaluate((start) => globalThis.__timelineAbortProbe.slice(start), abortCountBefore);
    assert.ok(
      abortedPaths.some((path) => path.endsWith("/preview/history")),
      `普通点击未中止截图分页: ${JSON.stringify(abortedPaths)}`,
    );
    assert.ok(
      abortedPaths.some((path) => path.endsWith("/timeline/events")),
      `普通点击未中止事件分页: ${JSON.stringify(abortedPaths)}`,
    );
    assert.equal(await page.locator(".history-precision-overlay").count(), 0, "普通点击错误打开精细浮层");
    await page.getByTitle("关闭大图").click();
  } finally {
    if (log.precisionAbortGate === gate) log.precisionAbortGate = null;
    gate.release();
    await page.getByTitle("关闭大图").click().catch(() => undefined);
  }
  return 2;
}

async function exercisePrecisionCursorRetry(page, track, log) {
  const box = await track.boundingBox();
  assert.ok(box, "无法定位游标重试时间轴");
  await waitUntil(
    () => log.precisionPagesStarted === log.precisionPagesCompleted
      && log.precisionEventPagesStarted === log.precisionEventPagesCompleted,
    5_000,
    "游标重试前的精细预取完成",
  );
  const historyRequestStart = log.historyRequests.length;
  const eventRequestStart = log.eventPageRequests.length;
  log.precisionEventPageSizeOverride = 100;
  log.precisionEventCursorFailuresRemaining = 1;
  let pointerPressed = false;
  try {
    await page.mouse.move(box.x + box.width * 0.48, box.y + box.height * 0.45);
    await page.mouse.down({ button: "left" });
    pointerPressed = true;
    await page.mouse.move(box.x + box.width * 0.57, box.y - 32, { steps: 4 });
    await page.mouse.up({ button: "left" });
    pointerPressed = false;
    const lightbox = page.locator(".history-lightbox");
    await lightbox.waitFor({ state: "visible", timeout: 5_000 });
    const screenshotRequests = log.historyRequests.slice(historyRequestStart).filter((request) => request.bounded);
    const eventRequests = log.eventPageRequests.slice(eventRequestStart);
    assert.deepEqual(
      screenshotRequests.map((request) => request.cursor),
      [null, "2000", null, "2000"],
      "事件 cursor 失效后未整体重试截图分页",
    );
    assert.deepEqual(
      eventRequests.map((request) => request.cursor),
      [null, "100", null, "100", "200"],
      "事件 cursor 失效后未从第一页有界重试",
    );
    assert.equal(eventRequests.filter((request) => request.status === 422).length, 1, "游标失效场景应仅失败一次");
    assert.equal(log.precisionEventCursorFailuresRemaining, 0, "游标失效注入未被消费");
    await page.getByTitle("关闭大图").click();
  } finally {
    if (pointerPressed) await page.mouse.up({ button: "left" }).catch(() => undefined);
    log.precisionEventPageSizeOverride = null;
    log.precisionEventCursorFailuresRemaining = 0;
    await page.getByTitle("关闭大图").click().catch(() => undefined);
  }
  return 1;
}

async function exercisePrecisionWhileLoading(page, track, log) {
  const box = await track.boundingBox();
  assert.ok(box, "无法定位主时间轴");
  await waitUntil(
    () => log.precisionPagesStarted === log.precisionPagesCompleted
      && log.precisionEventPagesStarted === log.precisionEventPagesCompleted,
    5_000,
    "先前精细窗口预取完成",
  );
  const startedBefore = log.precisionPagesStarted;
  const completedBefore = log.precisionPagesCompleted;
  const eventStartedBefore = log.precisionEventPagesStarted;
  const eventCompletedBefore = log.precisionEventPagesCompleted;
  const historyRequestStart = log.historyRequests.length;
  const eventRequestStart = log.eventPageRequests.length;
  const gate = holdNextPrecisionRequest(log);
  let pointerPressed = false;
  try {
    await page.mouse.move(box.x + box.width * 0.45, box.y + box.height * 0.45);
    await page.mouse.down({ button: "left" });
    pointerPressed = true;
    await page.mouse.move(box.x + box.width * 0.68, box.y - 32, { steps: 4 });
    const overlay = page.locator(".history-precision-overlay");
    await overlay.waitFor({ state: "visible", timeout: 1_000 });
    assert.ok(gate.claimed, "精细窗口请求没有进入可控加载闸门");
    assert.ok(log.precisionPagesStarted > startedBefore, "pointerdown 未立即预取精细截图窗口");
    assert.ok(log.precisionEventPagesStarted > eventStartedBefore, "pointerdown 未并发预取精细事件窗口");
    assert.ok(
      (log.precisionPagesCompleted - completedBefore) + (log.precisionEventPagesCompleted - eventCompletedBefore)
        < (log.precisionPagesStarted - startedBefore) + (log.precisionEventPagesStarted - eventStartedBefore),
      "精细请求全部完成后才观察到加载态窗口",
    );
    assert.equal(await overlay.getAttribute("data-loading"), "true", "精细浮层没有暴露加载状态");
    await overlay.locator(".history-precision-loading").getByText("正在加载精确节点...").waitFor();
    const firstPrecisionRequest = log.historyRequests.slice(historyRequestStart).find((request) => request.bounded);
    assert.ok(firstPrecisionRequest, "没有捕获精细窗口范围请求");
    assert.equal(firstPrecisionRequest.endMs - firstPrecisionRequest.startMs, 60 * 60 * 1000, "精细窗口不是严格的前后各 30 分钟");
    const firstPrecisionEventRequest = log.eventPageRequests.slice(eventRequestStart)[0];
    assert.ok(firstPrecisionEventRequest, "没有捕获精细事件范围请求");
    assert.equal(
      firstPrecisionEventRequest.endMs - firstPrecisionEventRequest.startMs,
      60 * 60 * 1000,
      "精细事件窗口不是严格的前后各 30 分钟",
    );
    await page.mouse.up({ button: "left" });
    pointerPressed = false;
  } finally {
    if (pointerPressed) await page.mouse.up({ button: "left" }).catch(() => undefined);
    gate.release();
  }
  const lightbox = page.locator(".history-lightbox");
  await lightbox.waitFor({ state: "visible", timeout: 5_000 });
  await waitUntil(() => {
    const requests = log.historyRequests.slice(historyRequestStart).filter((request) => request.bounded);
    const eventRequests = log.eventPageRequests.slice(eventRequestStart);
    return requests.length >= 2
      && requests.every((request) => request.completed)
      && eventRequests.length >= 1
      && eventRequests.every((request) => request.completed);
  }, 5_000, "精细窗口分页完成");
  const precisionRequests = log.historyRequests.slice(historyRequestStart).filter((request) => request.bounded);
  assert.equal(precisionRequests.length, 2, `精细窗口分页请求数应为 2，实际 ${precisionRequests.length}`);
  assert.deepEqual(precisionRequests.map((request) => request.cursor), [null, "2000"], "精细窗口分页 cursor 序列错误");
  assert.ok(precisionRequests.every((request) => (
    request.startMs === precisionRequests[0].startMs && request.endMs === precisionRequests[0].endMs
  )), "精细窗口分页范围不一致");
  assert.equal(
    precisionRequests.reduce((total, request) => total + request.itemCount, 0),
    PRECISION_TOTAL,
    "精细窗口分页没有合并全部 2405 条记录",
  );
  const precisionEventRequests = log.eventPageRequests.slice(eventRequestStart);
  assert.ok(precisionEventRequests.every((request) => (
    request.startMs === precisionRequests[0].startMs && request.endMs === precisionRequests[0].endMs
  )), "精细截图与事件分页范围不一致");
  const navigationText = await lightbox.locator(".history-lightbox-actions span").innerText();
  assert.match(navigationText, new RegExp(`/\\s*${PRECISION_TOTAL}$`), "大图本地导航没有保留全部精细分页记录");
  await page.getByTitle("关闭大图").click();
  await lightbox.waitFor({ state: "hidden" });
}

async function exercisePrecisionBoundary(page, track, log, side) {
  await waitUntil(
    () => log.precisionPagesStarted === log.precisionPagesCompleted
      && log.precisionEventPagesStarted === log.precisionEventPagesCompleted,
    5_000,
    "边界拖动前的精细预取完成",
  );
  const box = await track.boundingBox();
  assert.ok(box, "无法定位边界拖动时间轴");
  const viewport = page.viewportSize();
  assert.ok(viewport, "无法读取边界拖动视口");
  const contentRight = await page.evaluate(() => Math.max(1, document.documentElement.clientWidth - 1));
  const targetX = side === "left" ? 0 : Math.min(viewport.width - 1, contentRight);
  let pointerPressed = false;
  try {
    await page.mouse.move(box.x + box.width * 0.5, box.y + box.height * 0.45);
    await page.mouse.down({ button: "left" });
    pointerPressed = true;
    await page.mouse.move(box.x + box.width * 0.5, box.y - 32, { steps: 3 });
    await page.mouse.move(targetX, box.y - 32, { steps: 5 });
    const overlay = page.locator(".history-precision-overlay");
    await overlay.waitFor({ state: "visible" });
    await page.locator('.history-precision-overlay[data-loading="false"]').waitFor({ timeout: 5_000 });
    const overlayBox = await overlay.boundingBox();
    assert.ok(overlayBox, "无法定位精细时间轴浮层");
    const releaseX = side === "left"
      ? overlayBox.x + 1
      : overlayBox.x + overlayBox.width - 1;
    const releaseY = overlayBox.y + overlayBox.height * 0.5;
    await page.mouse.move(releaseX, releaseY);
    await page.mouse.up({ button: "left" });
    pointerPressed = false;
  } finally {
    if (pointerPressed) await page.mouse.up({ button: "left" }).catch(() => undefined);
  }
  const lightbox = page.locator(".history-lightbox");
  await lightbox.waitFor({ state: "visible" });
  const navigationText = await lightbox.locator(".history-lightbox-actions span").innerText();
  assert.equal(
    navigationText,
    side === "left" ? `1/${PRECISION_TOTAL}` : `${PRECISION_TOTAL}/${PRECISION_TOTAL}`,
    `精细时间轴${side === "left" ? "左" : "右"}端越界没有吸附到边界`,
  );
  await page.getByTitle("关闭大图").click();
  await lightbox.waitFor({ state: "hidden" });
}

async function readPerformanceMetrics(page) {
  await page.waitForTimeout(60);
  return page.evaluate(() => ({
    probeReady: globalThis.__timelinePerf.probeReady,
    longTaskSupported: globalThis.__timelinePerf.longTaskSupported,
    pointerLatencies: [...globalThis.__timelinePerf.pointerLatencies],
    longTasks: [...globalThis.__timelinePerf.longTasks],
  }));
}

function p95(values) {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((left, right) => left - right);
  return sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * 0.95) - 1)];
}

async function runLargeDesktopScenario(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await installPerformanceProbe(context);
  const page = await context.newPage();
  const log = createMockLog();
  try {
    const { track, pageErrors, summaryStartedAt } = await openTimeline(page, log);
    const dom = await assertMainTimelineBudget(page, track, log);
    assert.notEqual(summaryStartedAt, null, "七天摘要性能采集未启动");
    const summaryRenderMs = await page.evaluate((startedAt) => performance.now() - startedAt, summaryStartedAt);
    const summaryMetrics = await readPerformanceMetrics(page);
    const summaryMaxLongTask = Math.max(0, ...summaryMetrics.longTasks);
    assert.equal(summaryMetrics.probeReady, true, "性能探针未就绪");
    assert.equal(summaryMetrics.longTaskSupported, true, "当前 Chromium 不支持 Long Task 采集");
    assert.ok(
      summaryRenderMs <= SUMMARY_RENDER_LIMIT_MS,
      `七天摘要渲染 ${summaryRenderMs.toFixed(1)}ms 超过 ${SUMMARY_RENDER_LIMIT_MS}ms`,
    );
    assert.ok(
      summaryMaxLongTask <= LONG_TASK_LIMIT_MS,
      `七天摘要 Long Task ${summaryMaxLongTask.toFixed(1)}ms 超过 ${LONG_TASK_LIMIT_MS}ms`,
    );
    await page.evaluate(() => globalThis.__timelinePerf.reset());
    const hoverThumbnailRequests = await exerciseHoverDebounce(page, track, log);
    await exercisePrecisionWhileLoading(page, track, log);
    const performanceMetrics = await readPerformanceMetrics(page);
    const pointerP95 = p95(performanceMetrics.pointerLatencies);
    const maxLongTask = Math.max(0, ...performanceMetrics.longTasks);
    assert.equal(performanceMetrics.probeReady, true, "交互性能探针未就绪");
    assert.equal(performanceMetrics.longTaskSupported, true, "交互阶段缺少 Long Task 支持");
    assert.ok(performanceMetrics.pointerLatencies.length >= 20, "pointer 延迟样本不足，不能判定性能达标");
    assert.ok(pointerP95 <= POINTER_P95_LIMIT_MS, `pointer p95 ${pointerP95.toFixed(1)}ms 超过 ${POINTER_P95_LIMIT_MS}ms`);
    assert.ok(maxLongTask <= LONG_TASK_LIMIT_MS, `Long Task ${maxLongTask.toFixed(1)}ms 超过 ${LONG_TASK_LIMIT_MS}ms`);
    assert.deepEqual(log.dangerousRequests, [], "性能脚本触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "1440x900",
      ...dom,
      hoverThumbnailRequests,
      precisionPages: log.precisionPagesCompleted,
      summaryRenderMs: round(summaryRenderMs),
      summaryLongTaskCount: summaryMetrics.longTasks.length,
      summaryMaxLongTaskMs: round(summaryMaxLongTask),
      pointerSamples: performanceMetrics.pointerLatencies.length,
      pointerP95Ms: round(pointerP95),
      longTaskCount: performanceMetrics.longTasks.length,
      maxLongTaskMs: round(maxLongTask),
    };
  } finally {
    await context.close();
  }
}

async function runCompactDesktopScenario(browser) {
  const context = await browser.newContext({ viewport: { width: 1024, height: 768 } });
  const page = await context.newPage();
  const log = createMockLog();
  try {
    const { track, pageErrors } = await openTimeline(page, log);
    const dom = await assertMainTimelineBudget(page, track, log);
    const box = await track.boundingBox();
    assert.ok(box, "无法定位紧凑桌面时间轴");

    const abortedPrecisionRequests = await exerciseRegularClickAbortsPrecisionPrefetch(page, track, log);
    const cursorRetries = await exercisePrecisionCursorRetry(page, track, log);

    const nearestBeforeRegular = log.nearestRequests.length;
    await page.mouse.click(box.x + box.width * 0.38, box.y + box.height * 0.25);
    await page.locator(".history-lightbox").waitFor({ state: "visible" });
    assert.ok(log.nearestRequests.length > nearestBeforeRegular, "普通点击未通过最近截图接口精确查询");
    await page.getByTitle("关闭大图").click();

    const nearestBeforeEvent = log.nearestRequests.length;
    await page.mouse.click(box.x + box.width * 0.63, box.y + box.height * 0.78);
    await waitUntil(() => log.nearestRequests.length > nearestBeforeEvent, 2_000, "事件最近截图查询");
    const eventAssociationRequests = log.nearestRequests
      .slice(nearestBeforeEvent)
      .filter((request) => isTimelineEventTarget(request.targetMs));
    assert.ok(eventAssociationRequests.length > 0, "事件轨道点击没有按事件截图时间查询关联图");
    await page.locator(".history-lightbox").waitFor({ state: "visible" });
    await page.getByTitle("关闭大图").click();

    await exercisePrecisionWhileLoading(page, track, log);
    assert.deepEqual(log.dangerousRequests, [], "紧凑桌面场景触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "1024x768",
      ...dom,
      nearestQueries: log.nearestRequests.length,
      eventAssociationQueries: log.nearestRequests.filter((request) => isTimelineEventTarget(request.targetMs)).length,
      precisionPages: log.precisionPagesCompleted,
      abortedPrecisionRequests,
      cursorRetries,
    };
  } finally {
    await context.close();
  }
}

async function runDelayedEventsWindowScenario(browser) {
  const context = await browser.newContext({ viewport: { width: 1180, height: 800 } });
  const page = await context.newPage();
  const log = createMockLog();
  const pollGate = createDeferredGate();
  const initialEvent = makeLateTimelineEvent("delayed-initial-event", INITIAL_LATE_EVENT_MS, "延迟首批事件");
  const polledEvent = makeLateTimelineEvent("delayed-polled-event", POLLED_LATE_EVENT_MS, "后续轮询事件");
  log.eventSummaryScenario = {
    pollGate,
    failFirst: false,
    alignedEndMs: INITIAL_LATE_EVENT_MS,
    firstResponseEvents: [initialEvent],
    pollResponseEvents: [polledEvent, initialEvent],
  };
  await page.addInitScript(() => {
    const nativeSetInterval = window.setInterval.bind(window);
    window.setInterval = (handler, timeout, ...args) => nativeSetInterval(
      handler,
      timeout === 15_000 ? 600 : timeout,
      ...args,
    );
  });
  try {
    const { panel, pageErrors } = await openNodeDetailPanel(page, log);
    const track = panel.locator(".history-timeline-track");
    await track.waitFor({ state: "visible" });
    await waitUntil(() => log.summaryRequests.length > 0, 3_000, "事件摘要前的截图摘要");
    const summaryBeforeEvents = [...log.summaryRequests].reverse().find((request) => request.endMs === HISTORY_END_MS);
    assert.ok(summaryBeforeEvents, "事件摘要前未显示以最后截图结尾的默认窗口");

    await waitUntil(() => log.eventSummaryResponses.some((response) => response.requestNumber === 1), 3_000, "首批事件摘要响应");
    await waitUntil(() => log.nodeEventResponses.length > 0, 3_000, "最近事件日志响应");
    assert.equal(log.nodeEventResponses[0].events.length, 100, "最近事件日志应继续保持首屏 100 条");
    assert.equal(
      log.nodeEventResponses[0].events.includes(initialEvent.id),
      false,
      "主时间轴事件不应来自最近事件日志首屏",
    );
    await waitUntil(() => log.summaryRequests.some((request) => request.endMs === INITIAL_LATE_EVENT_MS), 3_000, "默认窗口纳入延迟事件");
    await panel.getByText(/事件 1\/1/).waitFor({ timeout: 3_000 });
    const eventMarkers = track.locator('[data-history-bucket-kind="event"]');
    await eventMarkers.first().waitFor({ state: "attached", timeout: 3_000 });
    const eventMarkerTitles = await eventMarkers.evaluateAll((elements) => elements.map((element) => element.getAttribute("title") ?? ""));
    assert.deepEqual(eventMarkerTitles.length, 1, `首批延迟事件标记数量错误: ${JSON.stringify(eventMarkerTitles)}`);
    assert.ok(eventMarkerTitles[0], "首批延迟事件标记缺少精确时间标题");
    const frozenAxisEnd = await panel.locator(".history-timeline-axis span").nth(1).innerText();
    const frozenRequest = [...log.summaryRequests].reverse().find((request) => request.endMs === INITIAL_LATE_EVENT_MS);
    assert.ok(frozenRequest, "首批事件到达后没有形成冻结窗口");
    const summariesAtFreeze = log.summaryRequests.length;

    pollGate.release();
    await waitUntil(() => log.eventSummaryResponses.some((response) => response.requestNumber >= 3), 3_000, "后续事件摘要轮询响应");
    await page.waitForTimeout(250);
    assert.equal(
      log.summaryRequests.slice(summariesAtFreeze).some((request) => request.endMs === POLLED_LATE_EVENT_MS),
      false,
      "未开启实时跟随时，后续事件推动了冻结窗口",
    );
    assert.equal(await panel.locator(".history-timeline-axis span").nth(1).innerText(), frozenAxisEnd, "后续轮询改变了冻结时间轴右端");
    const titlesAfterPoll = await eventMarkers.evaluateAll((elements) => elements.map((element) => element.getAttribute("title") ?? ""));
    assert.deepEqual(titlesAfterPoll, eventMarkerTitles, "后续轮询改变了冻结窗口内的事件标记");
    assert.deepEqual(log.dangerousRequests, [], "延迟事件场景触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "1180x800",
      summaryCompletedBeforeEvents: true,
      initialWindowEndMs: frozenRequest.endMs,
      polledEventMs: POLLED_LATE_EVENT_MS,
      frozenAfterPoll: true,
      recentNodeEventRequests: log.nodeEventRequests.length,
      timelineEventSummaryRequests: log.eventSummaryRequests.length,
    };
  } finally {
    pollGate.release();
    await context.close();
  }
}

async function runEventsRetryWindowScenario(browser) {
  const context = await browser.newContext({ viewport: { width: 1180, height: 800 } });
  const page = await context.newPage();
  const log = createMockLog();
  const pollGate = createDeferredGate();
  const recoveredEvent = makeLateTimelineEvent("retry-recovered-event", INITIAL_LATE_EVENT_MS, "轮询恢复事件");
  log.eventSummaryScenario = {
    pollGate,
    failFirst: true,
    firstResponseEvents: [],
    pollResponseEvents: [recoveredEvent],
  };
  await page.addInitScript(() => {
    const nativeSetInterval = window.setInterval.bind(window);
    window.setInterval = (handler, timeout, ...args) => nativeSetInterval(
      handler,
      timeout === 15_000 ? 600 : timeout,
      ...args,
    );
  });
  try {
    const { panel, pageErrors } = await openNodeDetailPanel(page, log);
    const track = panel.locator(".history-timeline-track");
    await track.waitFor({ state: "visible" });
    await waitUntil(() => log.summaryRequests.length > 0, 3_000, "事件失败前的截图摘要");
    await waitUntil(
      () => log.eventSummaryResponses.some((response) => response.requestNumber === 1 && response.status === 503),
      3_000,
      "首次事件摘要请求失败",
    );
    assert.equal(
      log.summaryRequests.some((request) => request.endMs === INITIAL_LATE_EVENT_MS),
      false,
      "事件请求失败时错误扩展了默认窗口",
    );

    pollGate.release();
    await waitUntil(
      () => log.eventSummaryResponses.some((response) => response.requestNumber >= 2 && response.status === 200),
      3_000,
      "事件摘要轮询恢复",
    );
    await waitUntil(() => log.summaryRequests.some((request) => request.endMs === INITIAL_LATE_EVENT_MS), 3_000, "恢复事件纳入默认窗口");
    await panel.getByText(/事件 1\/1/).waitFor({ timeout: 3_000 });
    const eventMarkers = track.locator('[data-history-bucket-kind="event"]');
    await eventMarkers.first().waitFor({ state: "attached", timeout: 3_000 });
    const frozenAxisEnd = await panel.locator(".history-timeline-axis span").nth(1).innerText();
    const summariesAtFreeze = log.summaryRequests.length;
    await waitUntil(
      () => log.eventSummaryResponses.some((response) => response.requestNumber >= 3 && response.status === 200),
      3_000,
      "恢复后的下一轮事件摘要",
    );
    await page.waitForTimeout(200);
    assert.equal(await panel.locator(".history-timeline-axis span").nth(1).innerText(), frozenAxisEnd, "恢复后的轮询推动了冻结窗口");
    assert.equal(
      log.summaryRequests.slice(summariesAtFreeze).every((request) => request.endMs === INITIAL_LATE_EVENT_MS),
      true,
      "恢复后的摘要轮询改变了冻结范围",
    );
    assert.equal(await eventMarkers.count(), 1, "恢复后的轮询重复或丢失了事件标记");
    assert.deepEqual(log.dangerousRequests, [], "事件恢复场景触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "1180x800-retry",
      firstEventsStatus: 503,
      recoveredWindowEndMs: INITIAL_LATE_EVENT_MS,
      frozenAfterRecovery: true,
      timelineEventSummaryRequests: log.eventSummaryRequests.length,
    };
  } finally {
    pollGate.release();
    await context.close();
  }
}

async function runInteractionRegressionScenario(browser) {
  const context = await browser.newContext({ viewport: { width: 1100, height: 800 } });
  const page = await context.newPage();
  const log = createMockLog();
  const unassociatedEvent = makeLateTimelineEvent(
    "unassociated-event",
    HISTORY_END_MS - 3 * 60 * 60 * 1000,
    "无关联截图事件",
  );
  unassociatedEvent.daily_occurrence_index = 3;
  log.timelineEventsOverride = [unassociatedEvent];
  try {
    const { panel, track, pageErrors } = await openTimeline(page, log);
    await assertMainTimelineBudget(page, track, log);

    await panel.getByRole("button", { name: "过滤", exact: true }).click();
    for (const label of ["普通图", "事件图", "启动", "停止", "超时", "重启", "其它"]) {
      await panel.getByRole("button", { name: label, exact: true }).click();
    }
    const filteredEmpty = panel.locator(".history-empty-stack");
    await filteredEmpty.waitFor({ state: "visible" });
    await filteredEmpty.getByText("当前过滤条件下暂无内容").waitFor();
    await panel.locator(".history-filter-popover").getByRole("button", { name: "全部显示" }).click();
    await track.waitFor({ state: "visible" });
    await panel.getByRole("button", { name: "过滤", exact: true }).click();

    const eventMarker = track.locator('[data-history-bucket-kind="event"]');
    assert.equal(await eventMarker.count(), 1, "无关联事件场景应只有一个事件标记");
    const eventMarkerBox = await eventMarker.boundingBox();
    const trackBox = await track.boundingBox();
    assert.ok(eventMarkerBox && trackBox, "无法定位无关联事件标记");
    const eventX = eventMarkerBox.x + eventMarkerBox.width / 2;
    const eventY = eventMarkerBox.y + eventMarkerBox.height / 2;
    const bubble = track.locator(".history-event-bubble");
    await page.mouse.move(eventX, eventY);
    await bubble.getByText("当日第 3 次").waitFor({ state: "visible" });
    assert.equal(await track.locator(".history-preview-bubble").count(), 0, "悬停事件错误吸附到截图");

    const nearestBeforeEvent = log.nearestRequests.length;
    await page.mouse.click(eventX, eventY);
    await page.waitForTimeout(100);
    assert.equal(log.nearestRequests.length, nearestBeforeEvent, "无关联事件不应查询或打开截图");
    assert.equal(await page.locator(".history-lightbox").count(), 0, "无关联事件错误打开了大图");
    const emptyX = trackBox.x + 20;
    await page.mouse.move(emptyX, eventY);
    await bubble.waitFor({ state: "hidden" });
    await page.mouse.click(emptyX, eventY);
    await page.waitForTimeout(100);
    assert.equal(log.nearestRequests.length, nearestBeforeEvent, "点击空白事件轨错误查询了截图");

    await track.focus();
    await track.press("Home");
    const homeTarget = await track.getAttribute("aria-activedescendant");
    assert.ok(homeTarget, "键盘 Home 没有选择首个聚合目标");
    await track.press("ArrowRight");
    const rightTarget = await track.getAttribute("aria-activedescendant");
    assert.notEqual(rightTarget, homeTarget, "键盘 ArrowRight 没有移动聚合目标");
    await track.press("End");
    const endTarget = await track.getAttribute("aria-activedescendant");
    assert.ok(endTarget && endTarget !== rightTarget, "键盘 End 没有选择末尾聚合目标");
    const contextBeforeKeyboardOpen = log.contextRequests.length;
    await track.press("Enter");
    const lightbox = page.locator(".history-lightbox");
    await lightbox.waitFor({ state: "visible" });
    await waitUntil(() => log.contextRequests.length > contextBeforeKeyboardOpen, 2_000, "键盘打开大图上下文");
    const contextCounter = lightbox.locator(".history-lightbox-actions span");
    await waitUntil(async () => (await contextCounter.innerText()).endsWith("/50000"), 2_000, "remote context 总数");
    const nextButton = lightbox.getByRole("button", { name: "下一张" });
    await waitUntil(() => nextButton.isEnabled(), 2_000, "remote context 下一张可用");
    const contextBeforeNext = log.contextRequests.length;
    await nextButton.click();
    await waitUntil(() => log.contextRequests.length > contextBeforeNext, 2_000, "remote context 下一张");
    const previousButton = lightbox.getByRole("button", { name: "上一张" });
    await waitUntil(() => previousButton.isEnabled(), 2_000, "remote context 上一张可用");
    const contextBeforePrevious = log.contextRequests.length;
    await previousButton.click();
    await waitUntil(() => log.contextRequests.length > contextBeforePrevious, 2_000, "remote context 上一张");
    await page.getByTitle("关闭大图").click();
    await lightbox.waitFor({ state: "hidden" });

    await exercisePrecisionBoundary(page, track, log, "left");
    await exercisePrecisionBoundary(page, track, log, "right");

    await panel.getByRole("button", { name: "自定义", exact: true }).click();
    const customInputs = panel.locator(".history-custom-popover input");
    await customInputs.nth(0).fill("2026-07-11T00:00");
    await customInputs.nth(1).fill("2026-07-11T01:00");
    await panel.locator(".history-custom-popover").getByRole("button", { name: "应用" }).click();
    await waitUntil(() => log.summaryRequests.some((request) => (
      request.startMs > HISTORY_END_MS && request.totalCount === 0
    )), 3_000, "未来空窗口摘要");
    await panel.getByText("暂无时间线截图和节点事件", { exact: true }).waitFor();

    const yesterday = await page.evaluate(() => {
      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const start = new Date(today);
      start.setDate(start.getDate() - 1);
      return { startMs: start.getTime(), endMs: today.getTime() - 1 };
    });
    await panel.getByRole("button", { name: "昨天", exact: true }).click();
    await waitUntil(() => log.summaryRequests.some((request) => (
      request.startMs === yesterday.startMs && request.endMs === yesterday.endMs
    )), 3_000, "昨天范围保留最后一毫秒");
    assert.equal(await panel.getByRole("button", { name: "实时跟随" }).isDisabled(), true);
    await panel.getByRole("button", { name: "回到最新" }).click();
    assert.equal(await panel.getByRole("button", { name: "实时跟随" }).isEnabled(), true);

    const rangeShortcutCheck = await verifyRangeTabsAndCustomPopover(page, panel, log);
    const expandedCheck = await verifyExpandedTimelineWorkbench(page, panel, track, log);
    const layoutCheck = await verifyResponsiveTimelineLayouts(page, panel);

    assert.deepEqual(log.dangerousRequests, [], "交互回归场景触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "1100x800",
      filterCombination: true,
      unassociatedEventStayedClosed: true,
      eventHoverAndEmptyTrack: true,
      yesterdayRange: true,
      keyboardNavigation: true,
      remoteContextRequests: log.contextRequests.length,
      precisionEdges: ["1/2405", "2405/2405"],
      emptyWindow: true,
      ...rangeShortcutCheck,
      ...expandedCheck,
      layoutViewports: layoutCheck,
    };
  } finally {
    log.nearestGate?.release();
    log.nearestGate = null;
    await context.close();
  }
}

async function applyFullCustomRange(page, panel, log) {
  const customWindowInputs = await page.evaluate(([startMs, endMs]) => {
    const toLocal = (value) => {
      const date = new Date(value);
      const localDate = new Date(value - date.getTimezoneOffset() * 60_000);
      return localDate.toISOString().slice(0, 16);
    };
    return [toLocal(startMs), toLocal(endMs)];
  }, [HISTORY_START_MS, HISTORY_END_MS]);
  const summaryBefore = log.summaryRequests.length;
  await panel.getByRole("button", { name: "自定义", exact: true }).click();
  const customInputs = panel.locator(".history-custom-popover input");
  await customInputs.nth(0).fill(customWindowInputs[0]);
  await customInputs.nth(1).fill(customWindowInputs[1]);
  await panel.locator(".history-custom-popover").getByRole("button", { name: "应用" }).click();
  await waitUntil(() => log.summaryRequests.slice(summaryBefore).some((request) => (
    request.totalCount === HISTORY_TOTAL && request.endMs - request.startMs >= 6.9 * 24 * 60 * 60 * 1000
  )), 3_000, "恢复 168h 窗口");
  await panel.locator(".history-timeline-track").waitFor({ state: "visible" });
}

async function verifyRangeTabsAndCustomPopover(page, panel, log) {
  const tabButtons = panel.locator(".history-range-tabs button");
  assert.deepEqual(await tabButtons.allInnerTexts(), ["1h", "6h", "今天", "昨天"], "主栏快捷 Tab 应严格为 4 项");

  const localDayBounds = await page.evaluate(() => {
    const now = new Date();
    const y = now.getFullYear();
    const m = now.getMonth();
    const d = now.getDate();
    return {
      todayStart: new Date(y, m, d).getTime(),
      yesterdayStart: new Date(y, m, d - 1).getTime(),
      yesterdayEnd: new Date(y, m, d).getTime() - 1,
      threeDaysStart: new Date(y, m, d - 2).getTime(),
      sevenDaysStart: new Date(y, m, d - 6).getTime(),
    };
  });

  const customBtn = panel.getByRole("button", { name: "自定义", exact: true });
  const followBtn = panel.getByRole("button", { name: "实时跟随", exact: true });

  await panel.getByRole("button", { name: "今天", exact: true }).click();
  await waitUntil(() => log.summaryRequests.some((r) => r.startMs === localDayBounds.todayStart), 3_000, "今天范围");
  assert.match(await panel.getByRole("button", { name: "今天", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  assert.doesNotMatch(await customBtn.getAttribute("class") ?? "", /\bactive\b/);
  assert.equal(await followBtn.isDisabled(), true, "自然日今天应禁用实时跟随");

  await panel.getByRole("button", { name: "昨天", exact: true }).click();
  await waitUntil(() => log.summaryRequests.some((r) => r.startMs === localDayBounds.yesterdayStart && r.endMs === localDayBounds.yesterdayEnd), 3_000, "昨天范围");
  assert.match(await panel.getByRole("button", { name: "昨天", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  assert.doesNotMatch(await customBtn.getAttribute("class") ?? "", /\bactive\b/);
  assert.equal(await followBtn.isDisabled(), true, "自然日昨天应禁用实时跟随");

  await panel.getByRole("button", { name: "1h", exact: true }).click();
  await waitUntil(() => log.summaryRequests.at(-1)?.endMs - log.summaryRequests.at(-1)?.startMs <= 3_600_000 + 1000, 3_000, "1h 范围");
  assert.match(await panel.getByRole("button", { name: "1h", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  assert.doesNotMatch(await customBtn.getAttribute("class") ?? "", /\bactive\b/);
  assert.equal(await followBtn.isEnabled(), true, "1h 相对范围应允许实时跟随");

  await customBtn.click();
  const popover = panel.locator(".history-custom-popover");
  await popover.waitFor({ state: "visible" });
  assert.deepEqual(await popover.locator(".history-filter-chips button").allInnerTexts(), ["12h", "近三天", "近七天"], "自定义弹层快捷项应严格为 3 项");

  await popover.getByRole("button", { name: "12h", exact: true }).click();
  await popover.waitFor({ state: "hidden" });
  assert.match(await customBtn.getAttribute("class") ?? "", /\bactive\b/, "12h 时自定义按钮应高亮");
  for (const label of ["1h", "6h", "今天", "昨天"]) {
    assert.doesNotMatch(await panel.getByRole("button", { name: label, exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  }
  assert.equal(await followBtn.isEnabled(), true, "12h 相对预设应允许实时跟随");
  await followBtn.click();
  assert.equal(await followBtn.getAttribute("aria-pressed"), "true");
  await followBtn.click();
  assert.equal(await followBtn.getAttribute("aria-pressed"), "false");

  await customBtn.click();
  assert.match(await popover.getByRole("button", { name: "12h", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  await popover.getByRole("button", { name: "近三天", exact: true }).click();
  await popover.waitFor({ state: "hidden" });
  await waitUntil(() => log.summaryRequests.some((r) => r.startMs === localDayBounds.threeDaysStart), 3_000, "近三天范围");
  assert.match(await customBtn.getAttribute("class") ?? "", /\bactive\b/);
  assert.equal(await followBtn.isDisabled(), true, "近三天应禁用实时跟随");

  await customBtn.click();
  assert.match(await popover.getByRole("button", { name: "近三天", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  await popover.getByRole("button", { name: "近七天", exact: true }).click();
  await popover.waitFor({ state: "hidden" });
  await waitUntil(() => log.summaryRequests.some((r) => r.startMs === localDayBounds.sevenDaysStart), 3_000, "近七天范围");
  assert.match(await customBtn.getAttribute("class") ?? "", /\bactive\b/);
  assert.equal(await followBtn.isDisabled(), true, "近七天应禁用实时跟随");

  await customBtn.click();
  assert.match(await popover.getByRole("button", { name: "近七天", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  await customBtn.click();
  await popover.waitFor({ state: "hidden" });

  await panel.getByRole("button", { name: "回到最新", exact: true }).click();
  assert.equal(await followBtn.isEnabled(), true, "回到最新后应恢复实时跟随可用");
  assert.match(await customBtn.getAttribute("class") ?? "", /\bactive\b/, "之前为 12h 时回到最新应保持 12h 激活");

  await panel.getByRole("button", { name: "6h", exact: true }).click();
  assert.match(await panel.getByRole("button", { name: "6h", exact: true }).getAttribute("class") ?? "", /\bactive\b/);
  assert.doesNotMatch(await customBtn.getAttribute("class") ?? "", /\bactive\b/);

  await applyFullCustomRange(page, panel, log);
  return { rangeTabsAndCustomShortcuts: true };
}

async function verifyExpandedTimelineWorkbench(page, panel, track, log) {
  await panel.getByRole("button", { name: "过滤", exact: true }).click();
  await panel.locator(".history-filter-popover").getByRole("button", { name: "其它", exact: true }).click();
  await panel.getByRole("button", { name: "过滤", exact: true }).click();

  const drawerTrackBox = await track.boundingBox();
  assert.ok(drawerTrackBox && drawerTrackBox.width > 0, "无法读取抽屉内轨道宽度");
  const drawerBucketCount = log.summaryRequests.at(-1)?.bucketCount ?? 0;
  const summaryCountBeforeExpand = log.summaryRequests.length;

  await panel.getByTitle("放大查看时间线").click();
  const dialog = page.locator(".history-expanded-dialog");
  await dialog.waitFor({ state: "visible" });
  await panel.locator(".history-expanded-placeholder").getByText("正在大窗口浏览时间线").waitFor({ state: "visible" });
  assert.equal(await page.locator(".history-timeline-track").count(), 1, "时间线轨道应保持单实例");

  const focusInsideExpanded = await page.evaluate(() => Boolean(document.activeElement?.closest(".history-expanded-dialog")));
  assert.equal(focusInsideExpanded, true, "打开大悬浮窗后焦点应移入大窗内");
  for (let step = 0; step < 12; step += 1) {
    await page.keyboard.press("Tab");
    const stillInside = await page.evaluate(() => Boolean(document.activeElement?.closest(".history-expanded-dialog")));
    assert.equal(stillInside, true, `Tab 第 ${step + 1} 次跑出了大悬浮窗`);
  }
  for (let step = 0; step < 4; step += 1) {
    await page.keyboard.press("Shift+Tab");
    const stillInside = await page.evaluate(() => Boolean(document.activeElement?.closest(".history-expanded-dialog")));
    assert.equal(stillInside, true, `Shift+Tab 第 ${step + 1} 次跑出了大悬浮窗`);
  }

  const expandedTrack = dialog.locator(".history-timeline-track");
  await expandedTrack.waitFor({ state: "visible" });
  const expandedTrackBox = await expandedTrack.boundingBox();
  assert.ok(expandedTrackBox && expandedTrackBox.width > drawerTrackBox.width * 1.3, `大窗轨道未拉长: ${drawerTrackBox.width} -> ${expandedTrackBox?.width}`);
  await waitUntil(() => log.summaryRequests.slice(summaryCountBeforeExpand).some((r) => r.bucketCount > drawerBucketCount), 3_000, "大窗自动增大 bucketCount");
  const expandedBucketCount = log.summaryRequests.at(-1)?.bucketCount ?? 0;
  assert.ok(expandedBucketCount > drawerBucketCount, `大窗桶数应大于抽屉 (${drawerBucketCount} -> ${expandedBucketCount})`);

  assert.match(await dialog.getByRole("button", { name: "过滤", exact: true }).getAttribute("class") ?? "", /\bactive\b/, "大窗未保留过滤激活态");
  await dialog.getByRole("button", { name: "过滤", exact: true }).click();
  const otherChipClass = await dialog.locator(".history-filter-popover").getByRole("button", { name: "其它", exact: true }).getAttribute("class") ?? "";
  assert.doesNotMatch(otherChipClass, /\bactive\b/, "大窗未保留过滤子项状态");
  await page.keyboard.press("Escape");
  await dialog.locator(".history-filter-popover").waitFor({ state: "hidden" });
  assert.equal(await dialog.isVisible(), true, "Escape 应先关闭过滤弹层而非关闭大窗");

  const legendTexts = await dialog.locator(".history-legend-item").allInnerTexts();
  assert.deepEqual(legendTexts, ["普通图", "事件图", "启动", "停止", "超时", "卡死重启"]);

  const eventMarker = expandedTrack.locator('[data-history-bucket-kind="event"]');
  const eventBox = await eventMarker.boundingBox();
  assert.ok(eventBox, "大窗内未找到事件标记");
  await page.mouse.move(eventBox.x + eventBox.width / 2, eventBox.y + eventBox.height / 2);
  await expandedTrack.locator(".history-event-bubble").getByText("当日第 3 次").waitFor({ state: "visible" });
  await page.mouse.move(expandedTrackBox.x + 20, eventBox.y + eventBox.height / 2);
  await expandedTrack.locator(".history-event-bubble").waitFor({ state: "hidden" });

  // Short-viewport scroll + hover coordinate freshness
  await page.setViewportSize({ width: 1100, height: 420 });
  await page.waitForTimeout(80);
  await dialog.evaluate((el) => {
    el.scrollTop = Math.max(40, el.scrollHeight - el.clientHeight);
  });
  await page.waitForTimeout(40);
  const scrolledTrackBox = await expandedTrack.boundingBox();
  const scrolledEventBox = await eventMarker.boundingBox();
  assert.ok(scrolledTrackBox && scrolledEventBox, "短视口滚动后无法定位大窗轨道");
  await page.mouse.move(scrolledEventBox.x + scrolledEventBox.width / 2, scrolledEventBox.y + scrolledEventBox.height / 2);
  await expandedTrack.locator(".history-event-bubble").waitFor({ state: "visible" });
  await page.mouse.move(scrolledTrackBox.x + scrolledTrackBox.width * 0.25, scrolledTrackBox.y + 18);
  await expandedTrack.locator(".history-event-bubble").waitFor({ state: "hidden" });
  await expandedTrack.locator(".history-preview-bubble").waitFor({ state: "visible" });

  await page.setViewportSize({ width: 1100, height: 800 });
  await page.waitForTimeout(80);

  // Escape stack: precision -> lightbox -> expanded (drawer stays open)
  const refreshedBox = await expandedTrack.boundingBox();
  assert.ok(refreshedBox, "恢复视口后无法定位大窗轨道");
  await page.mouse.move(refreshedBox.x + refreshedBox.width * 0.5, refreshedBox.y + refreshedBox.height * 0.45);
  await page.mouse.down({ button: "left" });
  await page.mouse.move(refreshedBox.x + refreshedBox.width * 0.5, refreshedBox.y - 32, { steps: 3 });
  await page.locator(".history-precision-overlay").waitFor({ state: "visible" });
  await page.keyboard.press("Escape");
  await page.locator(".history-precision-overlay").waitFor({ state: "hidden" });
  await page.mouse.up({ button: "left" });
  assert.equal(await dialog.isVisible(), true, "Escape 关闭精细拖拽后大悬浮窗应保持打开");

  await page.mouse.click(refreshedBox.x + refreshedBox.width * 0.4, refreshedBox.y + 18);
  const lightbox = page.locator(".history-lightbox");
  await lightbox.waitFor({ state: "visible" });
  await page.keyboard.press("Escape");
  await lightbox.waitFor({ state: "hidden" });
  assert.equal(await dialog.isVisible(), true, "Escape 关闭大图后大悬浮窗应保持打开");

  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await page.locator(".node-detail-modal").isVisible(), true, "Escape 关闭大悬浮窗不应穿透关闭底层抽屉");
  const focusRestored = await page.evaluate(() => document.activeElement?.getAttribute("title") === "放大查看时间线");
  assert.equal(focusRestored, true, "关闭大悬浮窗后焦点应回到放大按钮");

  // Late nearest lookup must not open lightbox after collapse
  await panel.getByTitle("放大查看时间线").click();
  await dialog.waitFor({ state: "visible" });
  const expandedBoxForLate = await expandedTrack.boundingBox();
  assert.ok(expandedBoxForLate, "无法定位延迟测试的大窗轨道");
  const gate = createDeferredGate();
  log.nearestGate = gate;
  await page.mouse.click(expandedBoxForLate.x + expandedBoxForLate.width * 0.45, expandedBoxForLate.y + 18);
  await waitUntil(() => gate.claimed, 2_000, "延迟 nearest 请求发出");
  await dialog.getByTitle("关闭放大时间线").click();
  await dialog.waitFor({ state: "hidden" });
  gate.release();
  log.nearestGate = null;
  await page.waitForTimeout(150);
  assert.equal(await page.locator(".history-lightbox").count(), 0, "收起后迟到的 nearest 响应不应误弹大图");

  // Restore default filters cleanly
  await panel.getByRole("button", { name: "过滤", exact: true }).click();
  await panel.locator(".history-filter-popover").getByRole("button", { name: "全部显示" }).click();
  await panel.getByRole("button", { name: "过滤", exact: true }).click();

  return {
    drawerTrackWidth: Math.round(drawerTrackBox.width),
    expandedTrackWidth: Math.round(expandedTrackBox.width),
    drawerBucketCount,
    expandedBucketCount,
    escapeStackUnwoundCleanly: true,
    lateNearestGuarded: true,
  };
}

async function assertContainerLayoutHealthy(page, rootSelector, viewport) {
  const result = await page.evaluate(({ selector, vp }) => {
    const root = document.querySelector(selector);
    if (!root) return { ok: false, reason: `未找到容器 ${selector}` };
    const rootRect = root.getBoundingClientRect();
    const docOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
    const rootOverflow = root.scrollWidth - root.clientWidth;
    if (docOverflow > 1) return { ok: false, reason: `页面横向溢出 ${docOverflow}px` };
    if (rootOverflow > 1) return { ok: false, reason: `${selector} 横向溢出 ${rootOverflow}px` };
    if (rootRect.left < -1 || rootRect.right > vp.width + 1) {
      return { ok: false, reason: `${selector} 超出视口左右边界: [${rootRect.left}, ${rootRect.right}] vs ${vp.width}` };
    }
    const buttons = root.querySelectorAll(".history-range-controls button, .history-header-top button, .history-expanded-header button");
    for (const btn of buttons) {
      const rect = btn.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      if (rect.height > 44) return { ok: false, reason: `按钮过高(${rect.height}px): ${btn.textContent?.trim()}` };
      if (btn.scrollWidth - btn.clientWidth > 2) return { ok: false, reason: `按钮横向截断: ${btn.textContent?.trim()}` };
      const range = document.createRange();
      range.selectNodeContents(btn);
      const text = (btn.textContent ?? "").trim();
      if (text.length > 0 && range.getClientRects().length > 1) {
        // Ensure wrapped icon/text nodes do not wrap text lines inside single-line buttons
        const textRects = [];
        const walker = document.createTreeWalker(btn, NodeFilter.SHOW_TEXT);
        let node;
        while ((node = walker.nextNode())) {
          if (!node.textContent?.trim()) continue;
          const r = document.createRange();
          r.selectNodeContents(node);
          textRects.push(...r.getClientRects());
        }
        const tops = new Set(textRects.map((r) => Math.round(r.top)));
        if (tops.size > 1) return { ok: false, reason: `按钮文字折行: ${text}` };
      }
    }
    const legendItems = root.querySelectorAll(".history-legend-item");
    for (const item of legendItems) {
      const rect = item.getBoundingClientRect();
      if (rect.height > 32) return { ok: false, reason: `图例项折行: ${item.textContent?.trim()}` };
    }
    return { ok: true, rootWidth: Math.round(rootRect.width) };
  }, { selector: rootSelector, vp: viewport });
  assert.equal(result.ok, true, `${viewport.width}x${viewport.height} ${rootSelector}: ${result.reason ?? ""}`);

  const root = page.locator(rootSelector);
  for (const label of ["过滤", "自定义"]) {
    const trigger = root.getByRole("button", { name: label, exact: true });
    await trigger.click();
    const popSelector = label === "过滤" ? ".history-filter-popover" : ".history-custom-popover";
    const popover = root.locator(popSelector);
    await popover.waitFor({ state: "visible" });
    const popCheck = await popover.evaluate((el, vpWidth) => {
      const rect = el.getBoundingClientRect();
      return {
        leftOk: rect.left >= -1,
        rightOk: rect.right <= vpWidth + 1,
        overflowX: el.scrollWidth - el.clientWidth,
      };
    }, viewport.width);
    assert.equal(popCheck.leftOk && popCheck.rightOk && popCheck.overflowX <= 1, true, `${viewport.width}x${viewport.height} ${popSelector} 越界或溢出: ${JSON.stringify(popCheck)}`);
    await trigger.click();
    await popover.waitFor({ state: "hidden" });
  }
  return result.rootWidth;
}

async function verifyResponsiveTimelineLayouts(page, panel) {
  const viewports = [
    { width: 1920, height: 1080 },
    { width: 1440, height: 900 },
    { width: 1280, height: 800 },
    { width: 1024, height: 768 },
    { width: 860, height: 760 },
    { width: 768, height: 900 },
    { width: 560, height: 800 },
    { width: 390, height: 844 },
    { width: 360, height: 780 },
  ];
  const checked = [];
  for (const vp of viewports) {
    await page.setViewportSize(vp);
    await page.waitForTimeout(80);
    const drawerWidth = await assertContainerLayoutHealthy(page, ".history-panel", vp);
    await panel.getByTitle("放大查看时间线").click();
    const dialog = page.locator(".history-expanded-dialog");
    await dialog.waitFor({ state: "visible" });
    const dialogWidth = await assertContainerLayoutHealthy(page, ".history-expanded-dialog", vp);
    await dialog.getByTitle("关闭放大时间线").click();
    await dialog.waitFor({ state: "hidden" });
    checked.push({ viewport: `${vp.width}x${vp.height}`, drawerWidth, dialogWidth });
  }
  await page.setViewportSize({ width: 1100, height: 800 });
  return checked;
}

async function dispatchTouchScroll(page, x, startY, endY) {
  const session = await page.context().newCDPSession(page);
  const point = (y) => [{ x, y, radiusX: 2, radiusY: 2, force: 1, id: 0 }];
  try {
    await session.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: point(startY) });
    for (let step = 1; step <= 8; step += 1) {
      const y = startY + ((endY - startY) * step) / 8;
      await session.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: point(y) });
      await delay(12);
    }
    await session.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  } finally {
    await session.detach();
  }
}

async function runMobileScenario(browser) {
  const context = await browser.newContext({
    viewport: { width: 390, height: 844 },
    hasTouch: true,
    isMobile: true,
  });
  const page = await context.newPage();
  const log = createMockLog();
  try {
    const { panel, track, pageErrors } = await openTimeline(page, log);
    await panel.getByRole("button", { name: "6h", exact: true }).click();
    await track.waitFor({ state: "visible" });
    const tabStyle = await panel.locator(".history-range-tabs").evaluate((tabs) => {
      const active = tabs.querySelector("button.active");
      return {
        verticalOverflow: tabs.scrollHeight - tabs.clientHeight,
        scrollbarWidth: getComputedStyle(tabs).scrollbarWidth,
        underlineHeight: getComputedStyle(active).borderBottomWidth,
      };
    });
    assert.deepEqual(tabStyle, { verticalOverflow: 0, scrollbarWidth: "none", underlineHeight: "2px" });
    const box = await track.boundingBox();
    assert.ok(box, "无法定位移动端时间轴");
    await page.touchscreen.tap(box.x + box.width * 0.52, box.y + box.height * 0.3);
    await page.waitForTimeout(300);
    assert.equal(await page.locator(".history-precision-overlay").count(), 0, "移动端 tap 不应打开精细浮层");
    assert.ok(log.nearestRequests.length > 0, "移动端 tap 未查询最近截图");
    assert.equal(log.historyRequests.length, 0, "移动端 tap 不应预取桌面精细窗口分页数据");
    assert.equal(log.eventPageRequests.length, 0, "移动端 tap 不应预取桌面精细事件分页数据");
    if (await page.locator(".history-lightbox").isVisible()) await page.getByTitle("关闭大图").click();

    const scroller = page.locator(".node-detail-modal .node-modal-body");
    await scroller.evaluate((element) => {
      const trackElement = element.querySelector(".history-timeline-track");
      if (!(trackElement instanceof HTMLElement)) return;
      const modalRect = element.getBoundingClientRect();
      const trackRect = trackElement.getBoundingClientRect();
      const desiredTop = modalRect.top + (element.clientHeight - trackRect.height) / 2;
      const maxScrollTop = Math.max(0, element.scrollHeight - element.clientHeight);
      element.scrollTop = Math.max(0, Math.min(
        maxScrollTop,
        element.scrollTop + trackRect.top - desiredTop,
      ));
    });
    await page.waitForTimeout(50);
    const beforeScroll = await scroller.evaluate((element) => element.scrollTop);
    const preScrollTrackBox = await track.boundingBox();
    assert.ok(preScrollTrackBox, "无法定位滚动前的移动端时间轴");
    const scrollMetrics = await scroller.evaluate((element) => ({
      maxScrollTop: Math.max(0, element.scrollHeight - element.clientHeight),
    }));
    const touchX = preScrollTrackBox.x + preScrollTrackBox.width / 2;
    const touchStartY = Math.min(800, Math.max(80, preScrollTrackBox.y + preScrollTrackBox.height / 2));
    const scrollDown = beforeScroll + 40 <= scrollMetrics.maxScrollTop;
    await dispatchTouchScroll(page, touchX, touchStartY, touchStartY + (scrollDown ? -40 : 40));
    await page.waitForTimeout(100);
    const afterScroll = await scroller.evaluate((element) => element.scrollTop);
    assert.ok(Math.abs(afterScroll - beforeScroll) > 20, `移动端真实触控滚动未生效: ${beforeScroll} -> ${afterScroll}`);
    assert.equal(await page.locator(".history-precision-overlay").count(), 0, "移动端滚动不应打开精细浮层");
    const postScrollTrackBox = await track.boundingBox();
    assert.ok(
      postScrollTrackBox
        && postScrollTrackBox.y >= 0
        && postScrollTrackBox.y + postScrollTrackBox.height <= 844,
      "真实滚动后时间轴不在移动端视口内，无法验证 rect 刷新",
    );
    const nearestBeforePostScrollTap = log.nearestRequests.length;
    await page.touchscreen.tap(
      postScrollTrackBox.x + postScrollTrackBox.width * 0.48,
      postScrollTrackBox.y + postScrollTrackBox.height * 0.3,
    );
    await waitUntil(() => log.nearestRequests.length > nearestBeforePostScrollTap, 2_000, "滚动后的移动端 tap 最近截图查询");
    assert.equal(log.historyRequests.length, 0, "滚动后的移动端 tap 不应预取桌面精细窗口分页数据");
    assert.equal(log.eventPageRequests.length, 0, "滚动后的移动端 tap 不应预取桌面精细事件分页数据");
    assert.equal(await page.locator(".history-precision-overlay").count(), 0, "滚动后的移动端 tap 不应打开精细浮层");
    if (await page.locator(".history-lightbox").isVisible()) await page.getByTitle("关闭大图").click();
    assert.deepEqual(log.dangerousRequests, [], "移动端场景触发了危险接口");
    assert.deepEqual(log.unexpectedRequests, [], `存在未 mock 接口: ${JSON.stringify(log.unexpectedRequests)}`);
    assert.deepEqual(pageErrors, [], `页面运行异常: ${pageErrors.join("; ")}`);
    return {
      viewport: "390x844",
      tabsWithoutScrollbar: true,
      nearestQueries: log.nearestRequests.length,
      postScrollNearestQueries: log.nearestRequests.length - nearestBeforePostScrollTap,
      scrollDelta: afterScroll - beforeScroll,
      precisionOverlayCount: await page.locator(".history-precision-overlay").count(),
    };
  } finally {
    await context.close();
  }
}

function resolveChromiumExecutable() {
  const candidates = [process.env.TIMELINE_CHROME_PATH];
  if (process.platform === "darwin") {
    if (process.env.HOME) {
      candidates.push(
        resolve(
          process.env.HOME,
          ".local/share/playwright-shared/chromium.app/Contents/MacOS/Google Chrome for Testing",
        ),
      );
    }
    candidates.push("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome");
  } else if (process.platform === "win32") {
    candidates.push(
      resolve(process.env.ProgramFiles ?? "C:\\Program Files", "Google/Chrome/Application/chrome.exe"),
      resolve(process.env["ProgramFiles(x86)"] ?? "C:\\Program Files (x86)", "Google/Chrome/Application/chrome.exe"),
      process.env.LOCALAPPDATA
        ? resolve(process.env.LOCALAPPDATA, "Google/Chrome/Application/chrome.exe")
        : null,
      resolve(process.env["ProgramFiles(x86)"] ?? "C:\\Program Files (x86)", "Microsoft/Edge/Application/msedge.exe"),
      resolve(process.env.ProgramFiles ?? "C:\\Program Files", "Microsoft/Edge/Application/msedge.exe"),
    );
  }
  return candidates.filter(Boolean).find((candidate) => existsSync(candidate));
}

async function startVite() {
  const viteBin = resolve(ROOT, "frontend/node_modules/vite/bin/vite.js");
  assert.ok(existsSync(viteBin), "缺少 frontend/node_modules，请先安装前端依赖");
  const output = [];
  const child = spawn(process.execPath, [viteBin, "--host", "127.0.0.1", "--port", String(PORT), "--strictPort"], {
    cwd: resolve(ROOT, "frontend"),
    env: { ...process.env, VITE_API_BASE: API_PREFIX },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const collect = (chunk) => {
    output.push(String(chunk));
    if (output.length > 30) output.shift();
  };
  child.stdout.on("data", collect);
  child.stderr.on("data", collect);
  child.once("exit", (code) => {
    if (code && code !== 0) collect(`Vite exited with ${code}`);
  });
  try {
    await waitForHttp(BASE_URL, child, output);
    return child;
  } catch (error) {
    await stopProcess(child);
    throw error;
  }
}

async function waitForHttp(url, child, output) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`Vite 启动失败\n${output.join("")}`);
    }
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch {
      // Server is still starting.
    }
    await delay(100);
  }
  throw new Error(`等待 Vite 超时\n${output.join("")}`);
}

async function stopProcess(child) {
  if (!child || child.exitCode !== null) return;
  const exitPromise = new Promise((resolveExit) => child.once("exit", resolveExit));
  child.kill("SIGTERM");
  const exitedGracefully = await Promise.race([
    exitPromise.then(() => true),
    delay(3_000).then(() => false),
  ]);
  if (exitedGracefully || child.exitCode !== null) return;
  child.kill("SIGKILL");
  const exitedAfterKill = await Promise.race([
    exitPromise.then(() => true),
    delay(2_000).then(() => false),
  ]);
  if (!exitedAfterKill && child.exitCode === null) {
    throw new Error(`Vite 进程 ${child.pid ?? "unknown"} 未能退出`);
  }
}

async function waitUntil(predicate, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await delay(20);
  }
  throw new Error(`等待${label}超时`);
}

function round(value) {
  return Math.round(value * 10) / 10;
}

function isTimelineEventTarget(targetMs) {
  return makeTimelineEvents().some((event) => Math.abs(new Date(event.created_at).getTime() - targetMs) <= 1);
}

function createDeferredGate() {
  let resolveGate;
  let released = false;
  const promise = new Promise((resolveRequest) => {
    resolveGate = resolveRequest;
  });
  return {
    claimed: false,
    promise,
    release() {
      if (released) return;
      released = true;
      resolveGate();
    },
  };
}

function holdNextPrecisionRequest(log) {
  let resolveGate;
  let released = false;
  const promise = new Promise((resolveRequest) => {
    resolveGate = resolveRequest;
  });
  const gate = {
    claimed: false,
    promise,
    release() {
      if (released) return;
      released = true;
      if (log.precisionGate === gate) log.precisionGate = null;
      resolveGate();
    },
  };
  log.precisionGate = gate;
  return gate;
}

function delay(ms) {
  return new Promise((resolveDelay) => setTimeout(resolveDelay, ms));
}

async function main() {
  let server = null;
  let browser = null;
  const results = [];
  try {
    server = await startVite();
    const executablePath = resolveChromiumExecutable();
    browser = await chromium.launch({ headless: true, ...(executablePath ? { executablePath } : {}) });
    if (runDesktop) {
      results.push(await runLargeDesktopScenario(browser));
      results.push(await runCompactDesktopScenario(browser));
      results.push(await runDelayedEventsWindowScenario(browser));
      results.push(await runEventsRetryWindowScenario(browser));
      results.push(await runInteractionRegressionScenario(browser));
    }
    if (runInteractionOnly) results.push(await runInteractionRegressionScenario(browser));
    if (runMobile) results.push(await runMobileScenario(browser));
    process.stdout.write(`${JSON.stringify({
      ok: true,
      capacity: HISTORY_TOTAL,
      precisionRecords: PRECISION_TOTAL,
      thresholds: {
        maxBuckets: MAX_BUCKETS,
        summaryRenderMs: SUMMARY_RENDER_LIMIT_MS,
        pointerP95Ms: POINTER_P95_LIMIT_MS,
        longTaskMs: LONG_TASK_LIMIT_MS,
      },
      results,
    }, null, 2)}\n`);
  } finally {
    await browser?.close();
    await stopProcess(server);
  }
}

main().catch((error) => {
  process.stderr.write(`${error instanceof Error ? error.stack : String(error)}\n`);
  process.exitCode = 1;
});
