import { fetchNodeTimelineEventsPage, fetchScreenshotHistory, isHttpStatusError } from "../../api";
import type {
  NodeInfo,
  NodeTimelineEvent,
  NodeTimelineEventsPageResponse,
  ScreenshotHistoryItem,
  ScreenshotHistoryPageResponse,
} from "../../types";
import { mergeScreenshotHistoryPages, mergeTimelineEventPages } from "./logic";

const PRECISION_PAGE_SIZE = 2000;
const PRECISION_CURSOR_RETRY_LIMIT = 1;

class PrecisionCursorInvalidError extends Error {
  constructor(error: unknown) {
    super(error instanceof Error ? error.message : "精细时间线分页游标已失效");
    this.name = "PrecisionCursorInvalidError";
  }
}

type PrecisionHistoryRange = { startMs: number; endMs: number };

async function loadPrecisionScreenshotPages(
  getNode: () => NodeInfo,
  range: PrecisionHistoryRange,
  signal: AbortSignal,
  requestIsCurrent: () => boolean,
): Promise<ScreenshotHistoryItem[]> {
  let cursor: string | null = null;
  let items: ScreenshotHistoryItem[] = [];
  const seenCursors = new Set<string>();
  while (true) {
    if (!requestIsCurrent()) throw new DOMException("Aborted", "AbortError");
    let response: ScreenshotHistoryPageResponse;
    try {
      response = await fetchScreenshotHistory(getNode(), {
        startMs: range.startMs,
        endMs: range.endMs,
        cursor,
        limit: PRECISION_PAGE_SIZE,
      }, signal);
    } catch (error) {
      if (cursor && isHttpStatusError(error, 422)) throw new PrecisionCursorInvalidError(error);
      throw error;
    }
    if (!requestIsCurrent()) throw new DOMException("Aborted", "AbortError");
    items = mergeScreenshotHistoryPages(items, response.items);
    if (!response.has_more) return items;
    const nextCursor = response.next_cursor;
    if (!nextCursor) throw new Error("截图分页缺少下一页游标");
    if (seenCursors.has(nextCursor)) throw new Error("截图分页游标重复");
    seenCursors.add(nextCursor);
    cursor = nextCursor;
  }
}

async function loadPrecisionEventPages(
  getNode: () => NodeInfo,
  range: PrecisionHistoryRange,
  signal: AbortSignal,
  requestIsCurrent: () => boolean,
): Promise<NodeTimelineEvent[]> {
  let cursor: string | null = null;
  let events: NodeTimelineEvent[] = [];
  const seenCursors = new Set<string>();
  while (true) {
    if (!requestIsCurrent()) throw new DOMException("Aborted", "AbortError");
    let response: NodeTimelineEventsPageResponse;
    try {
      response = await fetchNodeTimelineEventsPage(getNode(), {
        startMs: range.startMs,
        endMs: range.endMs,
        cursor,
        limit: PRECISION_PAGE_SIZE,
      }, signal);
    } catch (error) {
      if (cursor && isHttpStatusError(error, 422)) throw new PrecisionCursorInvalidError(error);
      throw error;
    }
    if (!requestIsCurrent()) throw new DOMException("Aborted", "AbortError");
    events = mergeTimelineEventPages(events, response.events);
    if (!response.has_more) return events;
    const nextCursor = response.next_cursor;
    if (!nextCursor) throw new Error("事件分页缺少下一页游标");
    if (seenCursors.has(nextCursor)) throw new Error("事件分页游标重复");
    seenCursors.add(nextCursor);
    cursor = nextCursor;
  }
}

export async function loadPrecisionHistorySnapshot(
  getNode: () => NodeInfo,
  range: PrecisionHistoryRange,
  signal: AbortSignal,
  requestIsCurrent: () => boolean,
): Promise<{ items: ScreenshotHistoryItem[]; events: NodeTimelineEvent[] }> {
  for (let attempt = 0; attempt <= PRECISION_CURSOR_RETRY_LIMIT; attempt += 1) {
    const [screenshotResult, eventResult] = await Promise.allSettled([
      loadPrecisionScreenshotPages(getNode, range, signal, requestIsCurrent),
      loadPrecisionEventPages(getNode, range, signal, requestIsCurrent),
    ]);
    if (screenshotResult.status === "fulfilled" && eventResult.status === "fulfilled") {
      return { items: screenshotResult.value, events: eventResult.value };
    }
    const errors = [screenshotResult, eventResult]
      .filter((result): result is PromiseRejectedResult => result.status === "rejected")
      .map((result) => result.reason);
    const nonRetryableError = errors.find((error) => !(error instanceof PrecisionCursorInvalidError));
    if (nonRetryableError !== undefined) throw nonRetryableError;
    if (attempt >= PRECISION_CURSOR_RETRY_LIMIT) throw errors[0];
    if (!requestIsCurrent()) throw new DOMException("Aborted", "AbortError");
  }
  throw new Error("精细时间线分页重试失败");
}
