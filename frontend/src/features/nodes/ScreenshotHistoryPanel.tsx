import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, Maximize2, X } from "lucide-react";
import {
  fetchNearestScreenshotHistory,
  fetchNodeTimelineEventsPage,
  fetchNodeTimelineEventSummary,
  fetchScreenshotHistory,
  fetchScreenshotHistoryContext,
  fetchScreenshotHistoryImageObjectUrl,
  fetchScreenshotHistorySummary,
  fetchScreenshotHistoryThumbnailObjectUrl,
  isHttpStatusError,
  type ScreenshotHistorySummaryQuery,
} from "../../api";
import type {
  NodeInfo,
  NodeTimelineEventsPageResponse,
  NodeTimelineEvent,
  NodeTimelineEventSummaryResponse,
  ScreenshotHistoryContextResponse,
  ScreenshotHistoryItem,
  ScreenshotHistoryPageResponse,
  ScreenshotHistorySummaryResponse,
} from "../../types";
import { formatDateTime } from "../../utils";
import { nodeTimelineEventDisplayText, payloadBoolean, payloadString } from "../events/formatters";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";
import {
  aggregateScreenshotHistoryItems,
  aggregateTimelineEvents,
  createTimelineSelectionIndex,
  defaultTimelineFilters,
  filterScreenshotHistoryItems,
  filterScreenshotHistorySummaryBuckets,
  filterTimelineEvents,
  formatTimelineEventDailyOccurrence,
  formatTimelineTick,
  historyEventClass,
  hitTimelineEventBucket,
  isDefaultTimelineFilters,
  mergeTimelineEventPages,
  mergeScreenshotHistoryPages,
  nearestTimelineSelectionTargetFromIndex,
  nodeTimelineEventTitle,
  nodeTimelinePointLabel,
  ObjectUrlLruCache,
  pointIsInsideRect,
  precisionSelectionTargets,
  precisionTimelineWindow,
  previewItemForTimelineEvent,
  SCREENSHOT_HISTORY_RANGE_OPTIONS,
  SCREENSHOT_HISTORY_REFRESH_MS,
  screenshotHistoryPosition,
  timelineBucketCountForWidth,
  timelineEventSummaryCountForFilters,
  timelineEventVisualBucketsFromSummary,
  timelineNaturalDayRange,
  timelineTimeFromClientX,
  timelineWindowIncludingLatestTimestamp,
  type TimelineEventFilterKey,
  type TimelineEventVisualBucket,
  type TimelineFilters,
  type TimelineFixedRange,
  type TimelineNaturalRange,
  type TimelineRelativePreset,
  type TimelineScreenshotVisualBucket,
  type TimelineSelectionIndex,
  type TimelineSelectionTarget,
} from "./logic";
import { nodeIdentity } from "./utils";

const PRECISION_ACTIVATION_DISTANCE_PX = 24;
const PRECISION_CLICK_TOLERANCE_PX = 8;
const PRECISION_OVERLAY_MAX_WIDTH_PX = 560;
const PRECISION_OVERLAY_VIEWPORT_GAP_PX = 12;
const PRECISION_OVERLAY_PADDING_X_PX = 14;
const PRECISION_OVERLAY_ESTIMATED_HEIGHT_PX = 224;
const PRECISION_THUMBNAIL_DEBOUNCE_MS = 80;
const PRECISION_PAGE_SIZE = 2000;
const PRECISION_CURSOR_RETRY_LIMIT = 1;
const MAIN_EVENT_ROW_TOP_PX = 30;
const CUSTOM_POPOVER_SHORTCUTS = [
  { kind: "relative_12h", label: "12h" },
  { kind: "3d", label: "近三天" },
  { kind: "7d", label: "近七天" },
] as const;
const TIMELINE_LEGEND_ITEMS = [
  { swatchClass: "tick-regular", label: "普通图" },
  { swatchClass: "tick-event", label: "事件图" },
  { swatchClass: "event-launch", label: "启动" },
  { swatchClass: "event-stop-success", label: "停止" },
  { swatchClass: "event-timeout-stop", label: "超时" },
  { swatchClass: "event-reboot", label: "卡死重启" },
] as const;

class PrecisionCursorInvalidError extends Error {
  constructor(error: unknown) {
    super(error instanceof Error ? error.message : "精细时间线分页游标已失效");
    this.name = "PrecisionCursorInvalidError";
  }
}

type PrecisionScrubSession = {
  pointerId: number;
  captureElement: HTMLElement;
  requestToken: number;
  originX: number;
  originY: number;
  activated: boolean;
  movedBeyondClickTolerance: boolean;
  released: boolean;
  loading: boolean;
  loadError: string;
  startMs: number;
  endMs: number;
  overlayLeft: number;
  overlayTop: number;
  overlayWidth: number;
  overlayTrackLeft: number;
  overlayTrackWidth: number;
  visibleItems: ScreenshotHistoryItem[];
  visibleEvents: NodeTimelineEvent[];
  navigationItems: ScreenshotHistoryItem[];
  targetIndex: TimelineSelectionIndex;
  cursorMs: number;
  preferredKind: TimelineSelectionTarget["kind"] | undefined;
  selectedTarget: TimelineSelectionTarget | null;
  filterSnapshot: TimelineFilters;
};

type PendingTimelineMouseClick = {
  clientX: number;
  clientY: number;
};

type PendingPointerMove = {
  pointerId: number;
  pointerType: string;
  buttons: number;
  clientX: number;
  clientY: number;
};

type LargeItemNavigation =
  | { kind: "local"; items: ScreenshotHistoryItem[] }
  | { kind: "remote"; startMs: number; endMs: number; eventPreview?: boolean }
  | { kind: "single" };

export function ScreenshotHistoryPanel({ node }: { node: NodeInfo }) {
  const nodeKey = nodeIdentity(node);
  const nodeRef = useRef(node);
  nodeRef.current = node;

  const [summary, setSummary] = useState<ScreenshotHistorySummaryResponse | null>(null);
  const [displayedRangeKey, setDisplayedRangeKey] = useState("");
  const [eventSummary, setEventSummary] = useState<NodeTimelineEventSummaryResponse | null>(null);
  const [bucketCount, setBucketCount] = useState(() => timelineBucketCountForWidth(0));
  const [relativePreset, setRelativePreset] = useState<TimelineRelativePreset>("6h");
  const [fixedRange, setFixedRange] = useState<TimelineFixedRange | null>(null);
  const [customRangeOpen, setCustomRangeOpen] = useState(false);
  const [customRangeStart, setCustomRangeStart] = useState("");
  const [customRangeEnd, setCustomRangeEnd] = useState("");
  const [customRangeError, setCustomRangeError] = useState("");
  const [timelineFilters, setTimelineFilters] = useState<TimelineFilters>(() => defaultTimelineFilters());
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [followLatest, setFollowLatest] = useState(false);
  const [anchoredWindow, setAnchoredWindow] = useState<{ startMs: number; endMs: number } | null>(null);
  const [previewItem, setPreviewItem] = useState<ScreenshotHistoryItem | null>(null);
  const [hoveredEventIndex, setHoveredEventIndex] = useState<number | null>(null);
  const [keyboardTargetKey, setKeyboardTargetKey] = useState<string | null>(null);
  const [largeItem, setLargeItem] = useState<ScreenshotHistoryItem | null>(null);
  const [largeItemNavigation, setLargeItemNavigation] = useState<LargeItemNavigation | null>(null);
  const [precisionSession, setPrecisionSession] = useState<PrecisionScrubSession | null>(null);
  const [, setThumbnailVersion] = useState(0);
  const [retryableThumbnail, setRetryableThumbnail] = useState<{ rangeKey: string; item: ScreenshotHistoryItem } | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [eventSummaryError, setEventSummaryError] = useState("");
  const [expanded, setExpanded] = useState(false);

  const timelineRef = useRef<HTMLDivElement | null>(null);
  const expandButtonRef = useRef<HTMLButtonElement | null>(null);
  const expandedDialogRef = useRef<HTMLElement | null>(null);
  const expandedCloseButtonRef = useRef<HTMLButtonElement | null>(null);
  const shouldRestoreExpandFocusRef = useRef(false);
  const largeItemRef = useRef<ScreenshotHistoryItem | null>(largeItem);
  largeItemRef.current = largeItem;
  const filtersOpenRef = useRef(filtersOpen);
  filtersOpenRef.current = filtersOpen;
  const customRangeOpenRef = useRef(customRangeOpen);
  customRangeOpenRef.current = customRangeOpen;
  const precisionOverlayRef = useRef<HTMLDivElement | null>(null);
  const precisionTrackRef = useRef<HTMLDivElement | null>(null);
  const timelineRectRef = useRef<DOMRect | null>(null);
  const precisionTrackRectRef = useRef<DOMRect | null>(null);
  const summaryRef = useRef<ScreenshotHistorySummaryResponse | null>(null);
  const timelineFiltersRef = useRef<TimelineFilters>(timelineFilters);
  const thumbnailNodeKeyRef = useRef(nodeKey);
  const thumbnailCacheRef = useRef(new ObjectUrlLruCache());
  const pendingThumbnailIds = useRef<Set<string>>(new Set());
  const thumbnailTimerRef = useRef<number | null>(null);
  const precisionSessionRef = useRef<PrecisionScrubSession | null>(null);
  const precisionRequestTokenRef = useRef(0);
  const precisionAbortControllerRef = useRef<AbortController | null>(null);
  const mainOpenRequestTokenRef = useRef(0);
  const pointerMoveFrameRef = useRef<number | null>(null);
  const pendingPointerMoveRef = useRef<PendingPointerMove | null>(null);
  const suppressTimelineClickRef = useRef(false);
  const suppressTimelineClickTimerRef = useRef<number | null>(null);
  const pendingTimelineMouseClickRef = useRef<PendingTimelineMouseClick | null>(null);
  const pendingTimelineMouseClickTimerRef = useRef<number | null>(null);
  const cancelledPrecisionPointerIdRef = useRef<number | null>(null);

  useEffect(() => {
    timelineFiltersRef.current = timelineFilters;
  }, [timelineFilters]);

  useLayoutEffect(() => {
    thumbnailNodeKeyRef.current = nodeKey;
    summaryRef.current = null;
    setSummary(null);
    setDisplayedRangeKey("");
    setEventSummary(null);
    setLoading(true);
    setError("");
    setEventSummaryError("");
    setPreviewItem(null);
    setHoveredEventIndex(null);
    setRetryableThumbnail(null);
    setKeyboardTargetKey(null);
    setLargeItem(null);
    setLargeItemNavigation(null);
    mainOpenRequestTokenRef.current += 1;
    setPrecisionSession(null);
    setTimelineFilters(defaultTimelineFilters());
    setFiltersOpen(false);
    setCustomRangeOpen(false);
    setCustomRangeError("");
    shouldRestoreExpandFocusRef.current = false;
    setExpanded(false);
    setFollowLatest(false);
    setAnchoredWindow(null);
    pendingThumbnailIds.current.clear();
    thumbnailCacheRef.current.clear();
    setThumbnailVersion((version) => version + 1);
    cancelPrecisionScrub(false);
    clearPendingTimelineMouseClick();
    clearTimelineClickSuppression();
    cancelPointerMoveFrame();
    return () => {
      if (thumbnailNodeKeyRef.current === nodeKey) thumbnailNodeKeyRef.current = "";
      thumbnailCacheRef.current.clear();
      pendingThumbnailIds.current.clear();
    };
  }, [nodeKey]);

  const summaryQuery = useMemo<ScreenshotHistorySummaryQuery>(() => {
    if (fixedRange) {
      return {
        startMs: fixedRange.startMs,
        endMs: fixedRange.endMs,
        bucketCount,
      };
    }
    if (!followLatest && anchoredWindow) {
      return {
        startMs: anchoredWindow.startMs,
        endMs: anchoredWindow.endMs,
        bucketCount,
      };
    }
    return {
      preset: relativePreset,
      bucketCount,
    };
  }, [anchoredWindow, bucketCount, fixedRange, followLatest, relativePreset]);
  const summaryQueryKey = useMemo(() => JSON.stringify(summaryQuery), [summaryQuery]);
  const requestedRangeKey = timelineRangeKey(nodeKey, summaryQuery);
  const rangeReady = displayedRangeKey === requestedRangeKey;
  const displayedRangeKeyRef = useRef(displayedRangeKey);
  displayedRangeKeyRef.current = displayedRangeKey;

  useLayoutEffect(() => {
    let cancelled = false;
    let pendingRequest: AbortController | null = null;

    function commitScreenshotSummary(response: ScreenshotHistorySummaryResponse) {
      summaryRef.current = response;
      setSummary((current) => sameSummarySnapshot(current, response) ? current : response);
    }

    function commitEventSummary(response: NodeTimelineEventSummaryResponse) {
      setEventSummary((current) => sameEventSummarySnapshot(current, response) ? current : response);
    }

    async function loadSummaries() {
      if (pendingRequest) return;
      const controller = new AbortController();
      pendingRequest = controller;
      let requestStage: "screenshot" | "event" | "aligned" = "screenshot";
      try {
        let screenshotResponse = await fetchScreenshotHistorySummary(nodeRef.current, summaryQuery, controller.signal);
        if (cancelled) return;
        requestStage = "event";
        let timelineEventResponse = await fetchNodeTimelineEventSummary(nodeRef.current, {
          startMs: screenshotResponse.window_start_ms,
          endMs: screenshotResponse.window_end_ms,
          bucketCount: screenshotResponse.bucket_count,
        }, controller.signal);
        if (cancelled) return;

        const tracksLatest = !fixedRange && (followLatest || !anchoredWindow);
        const latestHistoryMs = latestFiniteTimestamp(
          screenshotResponse.history_end_ms,
          timelineEventResponse.history_end_ms,
        );
        const shiftedWindow = tracksLatest
          ? timelineWindowIncludingLatestTimestamp({
            startMs: screenshotResponse.window_start_ms,
            endMs: screenshotResponse.window_end_ms,
          }, latestHistoryMs)
          : { startMs: screenshotResponse.window_start_ms, endMs: screenshotResponse.window_end_ms };
        if (shiftedWindow.endMs !== screenshotResponse.window_end_ms) {
          requestStage = "aligned";
          [screenshotResponse, timelineEventResponse] = await Promise.all([
            fetchScreenshotHistorySummary(nodeRef.current, {
              startMs: shiftedWindow.startMs,
              endMs: shiftedWindow.endMs,
              bucketCount: summaryQuery.bucketCount,
            }, controller.signal),
            fetchNodeTimelineEventSummary(nodeRef.current, {
              startMs: shiftedWindow.startMs,
              endMs: shiftedWindow.endMs,
              bucketCount: summaryQuery.bucketCount,
            }, controller.signal),
          ]);
          if (cancelled) return;
        }

        if (!timelineSummariesAreAligned(screenshotResponse, timelineEventResponse)) {
          throw new Error("事件时间线响应窗口与截图时间线不一致");
        }
        commitScreenshotSummary(screenshotResponse);
        commitEventSummary(timelineEventResponse);
        setError("");
        setEventSummaryError("");
        if (tracksLatest && !followLatest) {
          const window = {
            startMs: screenshotResponse.window_start_ms,
            endMs: screenshotResponse.window_end_ms,
          };
          setDisplayedRangeKey(timelineRangeKey(nodeKey, window));
          setAnchoredWindow(window);
        } else {
          setDisplayedRangeKey(requestedRangeKey);
        }
      } catch (err) {
        if (!cancelled && !isAbortError(err)) {
          const message = err instanceof Error ? err.message : "时间线加载失败";
          if (requestStage === "screenshot") {
            setError(message);
          } else {
            setEventSummaryError(message);
          }
        }
      } finally {
        controller.abort();
        pendingRequest = null;
        if (!cancelled) setLoading(false);
      }
    }

    if (displayedRangeKeyRef.current !== requestedRangeKey) {
      setLoading(true);
      setError("");
      setEventSummaryError("");
      cancelPrecisionScrub();
      cancelPointerMoveFrame();
      setHoveredEventIndex(null);
      setRetryableThumbnail(null);
    }
    void loadSummaries();
    const timer = window.setInterval(() => void loadSummaries(), SCREENSHOT_HISTORY_REFRESH_MS);
    return () => {
      cancelled = true;
      pendingRequest?.abort();
      window.clearInterval(timer);
    };
  }, [anchoredWindow, fixedRange, followLatest, nodeKey, requestedRangeKey, summaryQueryKey]);

  useEffect(() => {
    function handleWindowBlur() {
      cancelPrecisionScrub();
    }

    function handleWindowResize() {
      if (precisionSessionRef.current) cancelPrecisionScrub();
    }

    function handleWindowScroll() {
      if (precisionSessionRef.current?.activated) cancelPrecisionScrub();
    }

    function handleWindowKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape" || !precisionSessionRef.current) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      cancelPrecisionScrub();
    }

    function handleWindowPointerUp(event: PointerEvent) {
      if (event.pointerId !== cancelledPrecisionPointerIdRef.current) return;
      cancelledPrecisionPointerIdRef.current = null;
      suppressNextTimelineClick();
    }

    window.addEventListener("blur", handleWindowBlur);
    window.addEventListener("resize", handleWindowResize);
    window.addEventListener("scroll", handleWindowScroll, true);
    window.addEventListener("keydown", handleWindowKeyDown, true);
    window.addEventListener("pointerup", handleWindowPointerUp, true);
    return () => {
      window.removeEventListener("blur", handleWindowBlur);
      window.removeEventListener("resize", handleWindowResize);
      window.removeEventListener("scroll", handleWindowScroll, true);
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      window.removeEventListener("pointerup", handleWindowPointerUp, true);
      cancelPrecisionScrub(false);
      cancelledPrecisionPointerIdRef.current = null;
      clearThumbnailTimer();
      clearPendingTimelineMouseClick();
      clearTimelineClickSuppression();
      cancelPointerMoveFrame();
    };
  }, [nodeKey]);

  useLayoutEffect(() => {
    if (expanded) {
      (expandedCloseButtonRef.current ?? expandedDialogRef.current)?.focus({ preventScroll: true });
      return;
    }
    if (shouldRestoreExpandFocusRef.current) {
      shouldRestoreExpandFocusRef.current = false;
      expandButtonRef.current?.focus({ preventScroll: true });
    }
  }, [expanded]);

  useEffect(() => {
    if (!expanded) return undefined;

    function handleExpandedKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        if (precisionSessionRef.current || largeItemRef.current) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (filtersOpenRef.current || customRangeOpenRef.current) {
          setFiltersOpen(false);
          setCustomRangeOpen(false);
          setCustomRangeError("");
          return;
        }
        setTimelineExpanded(false);
        return;
      }
      if (event.key !== "Tab" || largeItemRef.current) return;
      const dialog = expandedDialogRef.current;
      if (!dialog) return;
      const focusables = getFocusableElements(dialog);
      if (focusables.length === 0) {
        event.preventDefault();
        dialog.focus({ preventScroll: true });
        return;
      }
      const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const currentIndex = active ? focusables.indexOf(active) : -1;
      if (event.shiftKey) {
        if (currentIndex <= 0) {
          event.preventDefault();
          focusables[focusables.length - 1].focus({ preventScroll: true });
        }
      } else if (currentIndex === -1 || currentIndex >= focusables.length - 1) {
        event.preventDefault();
        focusables[0].focus({ preventScroll: true });
      }
    }

    window.addEventListener("keydown", handleExpandedKeyDown, true);
    return () => window.removeEventListener("keydown", handleExpandedKeyDown, true);
  }, [expanded]);

  const windowStartMs = summary?.window_start_ms ?? anchoredWindow?.startMs ?? Date.now() - 6 * 60 * 60 * 1000;
  const windowEndMs = summary?.window_end_ms ?? anchoredWindow?.endMs ?? Date.now();
  const mainBucketCount = summary?.bucket_count ?? bucketCount;
  const alignedEventSummary = eventSummary
    && eventSummary.window_start_ms === windowStartMs
    && eventSummary.window_end_ms === windowEndMs
    && eventSummary.bucket_count === mainBucketCount
    ? eventSummary
    : null;
  const filteredSummaryBuckets = useMemo(
    () => filterScreenshotHistorySummaryBuckets(summary?.buckets ?? [], timelineFilters),
    [summary?.buckets, timelineFilters],
  );
  const mainScreenshotBuckets = useMemo<TimelineScreenshotVisualBucket[]>(
    () => filteredSummaryBuckets
      .filter((bucket) => bucket.regular_count + bucket.event_preview_count > 0)
      .map((bucket) => ({
        index: bucket.index,
        startMs: bucket.start_ms,
        endMs: bucket.end_ms,
        regularCount: bucket.regular_count,
        eventPreviewCount: bucket.event_preview_count,
        regularItem: bucket.regular_item,
        eventItem: bucket.event_item,
      })),
    [filteredSummaryBuckets],
  );
  const mainEventBuckets = useMemo(
    () => timelineEventVisualBucketsFromSummary(alignedEventSummary?.buckets ?? [], timelineFilters),
    [alignedEventSummary?.buckets, timelineFilters],
  );
  const hoveredEventBucket = hoveredEventIndex === null ? null : mainEventBuckets.find((bucket) => bucket.index === hoveredEventIndex);
  const hoveredEvent = hoveredEventBucket?.event;
  const hoveredEventPosition = hoveredEventBucket ? ((hoveredEventBucket.index + 0.5) / mainBucketCount) * 100 : 0;
  const representativeEvents = useMemo(
    () => mainEventBuckets
      .map((bucket) => bucket.event)
      .filter((event): event is NodeTimelineEvent => event !== null),
    [mainEventBuckets],
  );
  const representativeItems = useMemo(
    () => representativeItemsFromBuckets(mainScreenshotBuckets),
    [mainScreenshotBuckets],
  );
  const mainTimelineTargets = useMemo(
    () => precisionSelectionTargets(representativeItems, representativeEvents, representativeItems),
    [representativeEvents, representativeItems],
  );
  const mainTimelineIndex = useMemo(
    () => createTimelineSelectionIndex(mainTimelineTargets),
    [mainTimelineTargets],
  );
  const mainTargetsByKey = useMemo(
    () => new Map(mainTimelineIndex.all.map((target) => [target.key, target])),
    [mainTimelineIndex],
  );
  const keyboardTarget = keyboardTargetKey ? mainTargetsByKey.get(keyboardTargetKey) ?? null : null;
  const activePreviewItem = rangeReady && previewItem
    && previewItem.captured_at_ms >= windowStartMs
    && previewItem.captured_at_ms <= windowEndMs
    && (previewItem.event_preview ? timelineFilters.preview.event : timelineFilters.preview.regular)
    ? previewItem
    : null;
  const previewPosition = activePreviewItem
    ? screenshotHistoryPosition(activePreviewItem, windowStartMs, windowEndMs)
    : 0;
  const filtersDefault = isDefaultTimelineFilters(timelineFilters);
  const totalPreviewCount = summary?.total_count ?? 0;
  const filteredPreviewCount = (timelineFilters.preview.regular ? summary?.regular_count ?? 0 : 0)
    + (timelineFilters.preview.event ? summary?.event_preview_count ?? 0 : 0);
  const totalEventCount = alignedEventSummary?.total_count ?? 0;
  const filteredEventCount = timelineEventSummaryCountForFilters(alignedEventSummary, timelineFilters);
  const eventTimelineStatus = alignedEventSummary
    ? `事件 ${filteredEventCount}/${totalEventCount}${eventSummaryError ? " · 事件时间线刷新失败" : ""}`
    : eventSummaryError
      ? eventSummary ? "事件时间线刷新失败" : "事件时间线加载失败"
      : "事件加载中";
  const filteredOutAllContent = !filtersDefault
    && totalPreviewCount + totalEventCount > 0
    && filteredPreviewCount + filteredEventCount === 0;
  const timelineHasVisibleContent = filteredPreviewCount + filteredEventCount > 0;

  useLayoutEffect(() => {
    const track = timelineRef.current;
    if (!track) return undefined;
    const updateTrackMetrics = () => {
      const rect = track.getBoundingClientRect();
      timelineRectRef.current = rect;
      setBucketCount((current) => {
        const next = timelineBucketCountForWidth(rect.width);
        return next === current ? current : next;
      });
    };
    updateTrackMetrics();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(updateTrackMetrics);
    observer.observe(track);
    return () => observer.disconnect();
  }, [expanded, rangeReady, timelineHasVisibleContent]);

  useLayoutEffect(() => {
    if (!precisionSession?.activated) {
      precisionTrackRectRef.current = null;
      return;
    }
    precisionTrackRectRef.current = precisionTrackRef.current?.getBoundingClientRect() ?? null;
  }, [precisionSession?.activated, precisionSession?.loading, precisionSession?.loadError]);

  const activePrecisionSession = rangeReady && precisionSession?.activated ? precisionSession : null;
  const precisionSelection = activePrecisionSession?.selectedTarget ?? null;
  const precisionSelectionItem = precisionSelection?.previewItem ?? null;
  const precisionBucketCount = activePrecisionSession
    ? timelineBucketCountForWidth(activePrecisionSession.overlayTrackWidth)
    : timelineBucketCountForWidth(0);
  const precisionScreenshotBuckets = useMemo(
    () => activePrecisionSession
      ? aggregateScreenshotHistoryItems(
        activePrecisionSession.visibleItems,
        activePrecisionSession.startMs,
        activePrecisionSession.endMs,
        precisionBucketCount,
      )
      : [],
    [
      activePrecisionSession?.endMs,
      activePrecisionSession?.startMs,
      activePrecisionSession?.visibleItems,
      precisionBucketCount,
    ],
  );
  const precisionEventBuckets = useMemo(
    () => activePrecisionSession
      ? aggregateTimelineEvents(
        activePrecisionSession.visibleEvents,
        activePrecisionSession.startMs,
        activePrecisionSession.endMs,
        precisionBucketCount,
      )
      : [],
    [
      activePrecisionSession?.endMs,
      activePrecisionSession?.startMs,
      activePrecisionSession?.visibleEvents,
      precisionBucketCount,
    ],
  );
  const precisionCursorPosition = activePrecisionSession
    ? clamp(
      ((activePrecisionSession.cursorMs - activePrecisionSession.startMs)
        / Math.max(1, activePrecisionSession.endMs - activePrecisionSession.startMs)) * 100,
      0,
      100,
    )
    : 0;

  useEffect(() => {
    clearThumbnailTimer();
    const candidate = activePrecisionSession?.selectedTarget?.previewItem ?? activePreviewItem;
    if (!candidate) return undefined;
    thumbnailTimerRef.current = window.setTimeout(() => {
      thumbnailTimerRef.current = null;
      ensureThumbnail(candidate);
    }, PRECISION_THUMBNAIL_DEBOUNCE_MS);
    return clearThumbnailTimer;
  }, [activePreviewItem?.id, activePrecisionSession?.selectedTarget?.key, nodeKey]);

  function ensureThumbnail(item: ScreenshotHistoryItem, retry = false) {
    const requestNodeKey = nodeKey;
    const cacheKey = thumbnailCacheKey(requestNodeKey, item.id);
    if (retry && thumbnailCacheRef.current.get(cacheKey) === null) {
      thumbnailCacheRef.current.delete(cacheKey);
      setThumbnailVersion((version) => version + 1);
    }
    if (thumbnailCacheRef.current.has(cacheKey) || pendingThumbnailIds.current.has(cacheKey)) return;
    pendingThumbnailIds.current.add(cacheKey);
    void fetchScreenshotHistoryThumbnailObjectUrl(nodeRef.current, item.id)
      .then((url) => {
        pendingThumbnailIds.current.delete(cacheKey);
        if (thumbnailNodeKeyRef.current !== requestNodeKey) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        thumbnailCacheRef.current.set(cacheKey, url);
        if (!url && !retry) setRetryableThumbnail({ rangeKey: requestedRangeKey, item });
        setThumbnailVersion((version) => version + 1);
      })
      .catch(() => {
        pendingThumbnailIds.current.delete(cacheKey);
        if (thumbnailNodeKeyRef.current !== requestNodeKey) return;
        thumbnailCacheRef.current.set(cacheKey, null);
        if (!retry) setRetryableThumbnail({ rangeKey: requestedRangeKey, item });
        setThumbnailVersion((version) => version + 1);
      });
  }

  function clearThumbnailTimer() {
    if (thumbnailTimerRef.current === null) return;
    window.clearTimeout(thumbnailTimerRef.current);
    thumbnailTimerRef.current = null;
  }

  function clearTimelineClickSuppression() {
    suppressTimelineClickRef.current = false;
    if (suppressTimelineClickTimerRef.current === null) return;
    window.clearTimeout(suppressTimelineClickTimerRef.current);
    suppressTimelineClickTimerRef.current = null;
  }

  function clearPendingTimelineMouseClick() {
    pendingTimelineMouseClickRef.current = null;
    if (pendingTimelineMouseClickTimerRef.current === null) return;
    window.clearTimeout(pendingTimelineMouseClickTimerRef.current);
    pendingTimelineMouseClickTimerRef.current = null;
  }

  function queuePendingTimelineMouseClick(clientX: number, clientY: number) {
    clearPendingTimelineMouseClick();
    pendingTimelineMouseClickRef.current = { clientX, clientY };
    pendingTimelineMouseClickTimerRef.current = window.setTimeout(() => {
      pendingTimelineMouseClickRef.current = null;
      pendingTimelineMouseClickTimerRef.current = null;
    }, 0);
  }

  function consumePendingTimelineMouseClick(): PendingTimelineMouseClick | null {
    const pendingClick = pendingTimelineMouseClickRef.current;
    clearPendingTimelineMouseClick();
    return pendingClick;
  }

  function suppressNextTimelineClick() {
    clearPendingTimelineMouseClick();
    clearTimelineClickSuppression();
    suppressTimelineClickRef.current = true;
    suppressTimelineClickTimerRef.current = window.setTimeout(() => {
      suppressTimelineClickRef.current = false;
      suppressTimelineClickTimerRef.current = null;
    }, 0);
  }

  function cancelPointerMoveFrame() {
    pendingPointerMoveRef.current = null;
    if (pointerMoveFrameRef.current === null) return;
    window.cancelAnimationFrame(pointerMoveFrameRef.current);
    pointerMoveFrameRef.current = null;
  }

  function releasePrecisionPointerCapture(session: PrecisionScrubSession) {
    if (!session.captureElement.hasPointerCapture(session.pointerId)) return;
    try {
      session.captureElement.releasePointerCapture(session.pointerId);
    } catch {
      // Pointer capture may already have been released by the browser.
    }
  }

  function precisionOverlayContainsPoint(session: PrecisionScrubSession, clientX: number, clientY: number): boolean {
    const rect = precisionOverlayRef.current?.getBoundingClientRect() ?? {
      left: session.overlayLeft,
      right: session.overlayLeft + session.overlayWidth,
      top: session.overlayTop,
      bottom: session.overlayTop + PRECISION_OVERLAY_ESTIMATED_HEIGHT_PX,
    };
    return pointIsInsideRect(clientX, clientY, rect);
  }

  function finishPrecisionScrubWithoutOpening(session: PrecisionScrubSession) {
    abortPrecisionHistoryRequest();
    precisionSessionRef.current = null;
    precisionTrackRectRef.current = null;
    clearThumbnailTimer();
    setPrecisionSession(null);
    releasePrecisionPointerCapture(session);
  }

  function cancelPrecisionScrub(updateState = true) {
    clearPendingTimelineMouseClick();
    const session = precisionSessionRef.current;
    abortPrecisionHistoryRequest();
    precisionSessionRef.current = null;
    precisionTrackRectRef.current = null;
    clearThumbnailTimer();
    cancelPointerMoveFrame();
    if (!session) {
      if (updateState) setPrecisionSession(null);
      return;
    }
    if (updateState && !session.released) cancelledPrecisionPointerIdRef.current = session.pointerId;
    releasePrecisionPointerCapture(session);
    if (updateState) setPrecisionSession(null);
  }

  function abortPrecisionHistoryRequest() {
    precisionRequestTokenRef.current += 1;
    precisionAbortControllerRef.current?.abort();
    precisionAbortControllerRef.current = null;
  }

  function openLargeItem(item: ScreenshotHistoryItem, navigation: LargeItemNavigation) {
    setLargeItemNavigation(navigation);
    setLargeItem(item);
  }

  function closeLargeItem() {
    setLargeItem(null);
    setLargeItemNavigation(null);
  }

  function cancelPendingMainOpen() {
    mainOpenRequestTokenRef.current += 1;
  }

  function currentTimelineRect(): DOMRect | null {
    if (timelineRectRef.current) return timelineRectRef.current;
    const rect = timelineRef.current?.getBoundingClientRect() ?? null;
    timelineRectRef.current = rect;
    return rect;
  }

  function timelineTimeAtClientX(clientX: number): number | null {
    const rect = currentTimelineRect();
    const currentSummary = summaryRef.current;
    if (!rect || !currentSummary) return null;
    return timelineTimeFromClientX(
      clientX,
      rect.left,
      rect.width,
      currentSummary.window_start_ms,
      currentSummary.window_end_ms,
    );
  }

  function setTimelineExpanded(nextExpanded: boolean) {
    cancelPendingMainOpen();
    cancelPrecisionScrub();
    cancelPointerMoveFrame();
    setPreviewItem(null);
    setHoveredEventIndex(null);
    setFiltersOpen(false);
    setCustomRangeOpen(false);
    setCustomRangeError("");
    if (nextExpanded === expanded) return;
    if (!nextExpanded) shouldRestoreExpandFocusRef.current = true;
    setExpanded(nextExpanded);
  }

  function hoverMainTimelineAt(clientX: number, clientY: number) {
    const rect = timelineRef.current?.getBoundingClientRect() ?? null;
    timelineRectRef.current = rect;
    if (!rect) return;
    if (clientY - rect.top >= MAIN_EVENT_ROW_TOP_PX) {
      setPreviewItem(null);
      setHoveredEventIndex(hitTimelineEventBucket(clientX, rect, mainEventBuckets, mainBucketCount)?.index ?? null);
      return;
    }
    setHoveredEventIndex(null);
    const targetMs = timelineTimeAtClientX(clientX);
    if (targetMs === null) return;
    const target = mainTimelineIndex.screenshots.length > 0
      ? nearestTimelineSelectionTargetFromIndex(mainTimelineIndex, targetMs, "screenshot")
      : null;
    const item = target?.kind === "screenshot" ? target.item : null;
    setPreviewItem((current) => current?.id === item?.id ? current : item);
  }

  async function openNearestMainScreenshot(clientX: number) {
    const currentSummary = summaryRef.current;
    const targetMs = timelineTimeAtClientX(clientX);
    const eventPreview = selectedEventPreviewFilter(timelineFiltersRef.current);
    if (!currentSummary || targetMs === null || eventPreview === null) return;
    const requestToken = ++mainOpenRequestTokenRef.current;
    const requestNodeKey = nodeKey;
    try {
      const response = await fetchNearestScreenshotHistory(nodeRef.current, {
        targetMs,
        startMs: currentSummary.window_start_ms,
        endMs: currentSummary.window_end_ms,
        eventPreview,
      });
      if (requestToken !== mainOpenRequestTokenRef.current || requestNodeKey !== thumbnailNodeKeyRef.current) return;
      if (!response.item) return;
      setPreviewItem(response.item);
      openLargeItem(response.item, {
        kind: "remote",
        startMs: currentSummary.window_start_ms,
        endMs: currentSummary.window_end_ms,
        eventPreview,
      });
    } catch {
      // A transient lookup failure should not replace the already rendered timeline.
    }
  }

  async function openMainTimelineEvent(timelineEvent: NodeTimelineEvent) {
    const currentSummary = summaryRef.current;
    if (!currentSummary || payloadBoolean(timelineEvent.payload, "preview_uploaded") === false) return;
    const targetMs = timelineEventPreviewTargetMs(timelineEvent);
    if (targetMs === null) return;
    const requestToken = ++mainOpenRequestTokenRef.current;
    const requestNodeKey = nodeKey;
    const eventPreview = selectedEventPreviewFilter(timelineFiltersRef.current);
    try {
      const response = await fetchNearestScreenshotHistory(nodeRef.current, {
        targetMs,
        startMs: currentSummary.window_start_ms,
        endMs: currentSummary.window_end_ms,
      });
      if (requestToken !== mainOpenRequestTokenRef.current || requestNodeKey !== thumbnailNodeKeyRef.current) return;
      const item = response.item ? previewItemForTimelineEvent(timelineEvent, [response.item]) : null;
      if (!item) return;
      setPreviewItem(item);
      const included = eventPreview === undefined || eventPreview === Boolean(item.event_preview);
      openLargeItem(item, included ? {
        kind: "remote",
        startMs: currentSummary.window_start_ms,
        endMs: currentSummary.window_end_ms,
        eventPreview: eventPreview ?? undefined,
      } : { kind: "single" });
    } catch {
      // Events without a resolvable image remain selectable information only.
    }
  }

  function precisionTargetFromPointer(
    session: PrecisionScrubSession,
    clientX: number,
    clientY: number,
  ): { cursorMs: number; preferredKind: TimelineSelectionTarget["kind"] | undefined; target: TimelineSelectionTarget | null } {
    const precisionRect = precisionTrackRectRef.current;
    const left = precisionRect?.left ?? session.overlayTrackLeft;
    const width = precisionRect?.width ?? session.overlayTrackWidth;
    const cursorMs = timelineTimeFromClientX(clientX, left, width, session.startMs, session.endMs);
    const pointerInsideTrack = precisionRect
      ? clientY >= precisionRect.top && clientY <= precisionRect.bottom
      : false;
    const preferredKind = pointerInsideTrack && precisionRect
      ? clientY >= precisionRect.top + precisionRect.height / 2 ? "event" : "screenshot"
      : undefined;
    return {
      cursorMs,
      preferredKind,
      target: nearestTimelineSelectionTargetFromIndex(session.targetIndex, cursorMs, preferredKind),
    };
  }

  function sessionForPointer(
    session: PrecisionScrubSession,
    clientX: number,
    clientY: number,
  ): PrecisionScrubSession {
    const movedBeyondClickTolerance = session.movedBeyondClickTolerance
      || Math.hypot(clientX - session.originX, clientY - session.originY) > PRECISION_CLICK_TOLERANCE_PX;
    const activated = session.activated || session.originY - clientY >= PRECISION_ACTIVATION_DISTANCE_PX;
    if (!activated) return { ...session, movedBeyondClickTolerance };
    const selection = precisionTargetFromPointer(session, clientX, clientY);
    return {
      ...session,
      activated: true,
      movedBeyondClickTolerance: true,
      cursorMs: selection.cursorMs,
      preferredKind: selection.preferredKind,
      selectedTarget: selection.target,
    };
  }

  async function loadPrecisionScreenshotPages(
    initialSession: PrecisionScrubSession,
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
        response = await fetchScreenshotHistory(nodeRef.current, {
          startMs: initialSession.startMs,
          endMs: initialSession.endMs,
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
    initialSession: PrecisionScrubSession,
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
        response = await fetchNodeTimelineEventsPage(nodeRef.current, {
          startMs: initialSession.startMs,
          endMs: initialSession.endMs,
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

  async function loadPrecisionHistorySnapshot(
    initialSession: PrecisionScrubSession,
    signal: AbortSignal,
    requestIsCurrent: () => boolean,
  ): Promise<{ items: ScreenshotHistoryItem[]; events: NodeTimelineEvent[] }> {
    for (let attempt = 0; attempt <= PRECISION_CURSOR_RETRY_LIMIT; attempt += 1) {
      const [screenshotResult, eventResult] = await Promise.allSettled([
        loadPrecisionScreenshotPages(initialSession, signal, requestIsCurrent),
        loadPrecisionEventPages(initialSession, signal, requestIsCurrent),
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

  async function loadPrecisionHistory(initialSession: PrecisionScrubSession, controller: AbortController) {
    const requestIsCurrent = () => (
      !controller.signal.aborted
      && precisionRequestTokenRef.current === initialSession.requestToken
      && precisionSessionRef.current?.requestToken === initialSession.requestToken
    );
    try {
      const { items, events } = await loadPrecisionHistorySnapshot(
        initialSession,
        controller.signal,
        requestIsCurrent,
      );
      const current = precisionSessionRef.current;
      if (!current || current.requestToken !== initialSession.requestToken) return;
      const visibleItems = filterScreenshotHistoryItems(items, initialSession.filterSnapshot);
      const visibleEvents = filterTimelineEvents(events, initialSession.filterSnapshot);
      const targets = precisionSelectionTargets(visibleItems, visibleEvents, items);
      const targetIndex = createTimelineSelectionIndex(targets);
      const selectedTarget = nearestTimelineSelectionTargetFromIndex(
        targetIndex,
        current.cursorMs,
        current.preferredKind,
      );
      const nextSession: PrecisionScrubSession = {
        ...current,
        loading: false,
        loadError: "",
        visibleItems,
        visibleEvents,
        navigationItems: visibleItems,
        targetIndex,
        selectedTarget,
      };
      precisionSessionRef.current = nextSession;
      if (nextSession.released) {
        finishReleasedPrecisionScrub(nextSession);
      } else if (nextSession.activated) {
        setPrecisionSession(nextSession);
      }
    } catch (err) {
      controller.abort();
      if (isAbortError(err)) return;
      const current = precisionSessionRef.current;
      if (!current || current.requestToken !== initialSession.requestToken) return;
      const nextSession = {
        ...current,
        loading: false,
        loadError: err instanceof Error ? err.message : "精细时间线加载失败",
        selectedTarget: null,
      };
      precisionSessionRef.current = nextSession;
      if (nextSession.released) {
        precisionSessionRef.current = null;
        setPrecisionSession(null);
      } else if (nextSession.activated) {
        setPrecisionSession(nextSession);
      }
    } finally {
      if (precisionAbortControllerRef.current === controller) precisionAbortControllerRef.current = null;
    }
  }

  function finishReleasedPrecisionScrub(session: PrecisionScrubSession) {
    precisionSessionRef.current = null;
    precisionTrackRectRef.current = null;
    setPrecisionSession(null);
    const selectedItem = session.selectedTarget?.previewItem ?? null;
    if (!selectedItem) return;
    setPreviewItem(selectedItem);
    openLargeItem(selectedItem, { kind: "local", items: session.navigationItems });
  }

  function handleTimelinePointerDown(event: React.PointerEvent<HTMLDivElement>) {
    timelineRectRef.current = event.currentTarget.getBoundingClientRect();
    if (event.pointerType !== "mouse" || event.button !== 0 || !event.isPrimary || precisionSessionRef.current) return;
    cancelPendingMainOpen();
    clearPendingTimelineMouseClick();
    clearTimelineClickSuppression();
    cancelledPrecisionPointerIdRef.current = null;
    const rect = timelineRectRef.current;
    const currentSummary = summaryRef.current;
    if (!currentSummary) return;
    const captureElement = event.currentTarget;
    try {
      captureElement.setPointerCapture(event.pointerId);
    } catch {
      return;
    }

    const centerMs = timelineTimeFromClientX(
      event.clientX,
      rect.left,
      rect.width,
      currentSummary.window_start_ms,
      currentSummary.window_end_ms,
    );
    const precisionWindow = precisionTimelineWindow(
      centerMs,
      currentSummary.window_end_ms - currentSummary.window_start_ms,
    );
    const filterSnapshot = cloneTimelineFilters(timelineFiltersRef.current);
    const overlayWidth = Math.min(
      PRECISION_OVERLAY_MAX_WIDTH_PX,
      Math.max(1, window.innerWidth - PRECISION_OVERLAY_VIEWPORT_GAP_PX * 2),
    );
    const overlayLeft = clamp(
      event.clientX - overlayWidth / 2,
      PRECISION_OVERLAY_VIEWPORT_GAP_PX,
      Math.max(PRECISION_OVERLAY_VIEWPORT_GAP_PX, window.innerWidth - overlayWidth - PRECISION_OVERLAY_VIEWPORT_GAP_PX),
    );
    const overlayTop = clamp(
      rect.top - PRECISION_OVERLAY_ESTIMATED_HEIGHT_PX - PRECISION_OVERLAY_VIEWPORT_GAP_PX,
      PRECISION_OVERLAY_VIEWPORT_GAP_PX,
      Math.max(
        PRECISION_OVERLAY_VIEWPORT_GAP_PX,
        window.innerHeight - PRECISION_OVERLAY_ESTIMATED_HEIGHT_PX - PRECISION_OVERLAY_VIEWPORT_GAP_PX,
      ),
    );
    const requestToken = ++precisionRequestTokenRef.current;
    const session: PrecisionScrubSession = {
      pointerId: event.pointerId,
      captureElement,
      requestToken,
      originX: event.clientX,
      originY: event.clientY,
      activated: false,
      movedBeyondClickTolerance: false,
      released: false,
      loading: true,
      loadError: "",
      startMs: precisionWindow.startMs,
      endMs: precisionWindow.endMs,
      overlayLeft,
      overlayTop,
      overlayWidth,
      overlayTrackLeft: overlayLeft + PRECISION_OVERLAY_PADDING_X_PX,
      overlayTrackWidth: Math.max(1, overlayWidth - PRECISION_OVERLAY_PADDING_X_PX * 2),
      visibleItems: [],
      visibleEvents: [],
      navigationItems: [],
      targetIndex: createTimelineSelectionIndex([]),
      cursorMs: centerMs,
      preferredKind: undefined,
      selectedTarget: null,
      filterSnapshot,
    };
    precisionSessionRef.current = session;
  }

  function startPrecisionHistory(session: PrecisionScrubSession) {
    const controller = new AbortController();
    precisionAbortControllerRef.current = controller;
    void loadPrecisionHistory(session, controller);
  }

  function processPointerMove(move: PendingPointerMove) {
    const session = precisionSessionRef.current;
    if (!session) {
      if (move.pointerType === "mouse") hoverMainTimelineAt(move.clientX, move.clientY);
      return;
    }
    if (move.pointerId !== session.pointerId) return;
    if ((move.buttons & 1) === 0) {
      cancelPrecisionScrub();
      return;
    }
    const nextSession = sessionForPointer(session, move.clientX, move.clientY);
    precisionSessionRef.current = nextSession;
    if (!nextSession.activated) return;
    if (!session.activated) startPrecisionHistory(nextSession);
    setPrecisionSession(nextSession);
    setHoveredEventIndex(null);
    setPreviewItem(null);
  }

  function handleTimelinePointerMove(event: React.PointerEvent<HTMLDivElement>) {
    const session = precisionSessionRef.current;
    if (session && event.pointerId === session.pointerId
      && (session.activated || session.originY - event.clientY >= PRECISION_ACTIVATION_DISTANCE_PX)) {
      event.preventDefault();
    }
    pendingPointerMoveRef.current = {
      pointerId: event.pointerId,
      pointerType: event.pointerType,
      buttons: event.buttons,
      clientX: event.clientX,
      clientY: event.clientY,
    };
    if (pointerMoveFrameRef.current !== null) return;
    pointerMoveFrameRef.current = window.requestAnimationFrame(() => {
      pointerMoveFrameRef.current = null;
      const move = pendingPointerMoveRef.current;
      pendingPointerMoveRef.current = null;
      if (move) processPointerMove(move);
    });
  }

  function handleTimelinePointerUp(event: React.PointerEvent<HTMLDivElement>) {
    const session = precisionSessionRef.current;
    if (!session || event.pointerId !== session.pointerId) return;
    const pendingMove = pendingPointerMoveRef.current;
    cancelPointerMoveFrame();
    const movedSession = pendingMove?.pointerId === session.pointerId
      ? sessionForPointer(session, pendingMove.clientX, pendingMove.clientY)
      : session;
    const nextSession = sessionForPointer(movedSession, event.clientX, event.clientY);
    const movedBeyondClickTolerance = nextSession.movedBeyondClickTolerance;
    const releasedInsidePrecisionOverlay = nextSession.activated
      && precisionOverlayContainsPoint(nextSession, event.clientX, event.clientY);
    if (nextSession.activated) {
      event.preventDefault();
      setHoveredEventIndex(null);
    }
    if (nextSession.activated || movedBeyondClickTolerance) {
      suppressNextTimelineClick();
    } else {
      queuePendingTimelineMouseClick(session.originX, session.originY);
    }

    if (nextSession.activated && !releasedInsidePrecisionOverlay) {
      finishPrecisionScrubWithoutOpening(nextSession);
      return;
    }

    if (nextSession.activated && nextSession.loading) {
      const releasedSession = { ...nextSession, released: true };
      precisionSessionRef.current = releasedSession;
      setPrecisionSession(releasedSession);
      if (!session.activated) startPrecisionHistory(releasedSession);
      releasePrecisionPointerCapture(releasedSession);
      return;
    }

    precisionSessionRef.current = null;
    precisionTrackRectRef.current = null;
    clearThumbnailTimer();
    setPrecisionSession(null);
    releasePrecisionPointerCapture(nextSession);
    if (!nextSession.activated || nextSession.loadError) return;
    const selectedItem = nextSession.selectedTarget?.previewItem ?? null;
    if (!selectedItem) return;
    setPreviewItem(selectedItem);
    openLargeItem(selectedItem, { kind: "local", items: nextSession.navigationItems });
  }

  function handleTimelinePointerCancel(event: React.PointerEvent<HTMLDivElement>) {
    if (event.pointerId !== precisionSessionRef.current?.pointerId) return;
    cancelPrecisionScrub();
  }

  function handleTimelineLostPointerCapture(event: React.PointerEvent<HTMLDivElement>) {
    const session = precisionSessionRef.current;
    if (!session || session.released || event.pointerId !== session.pointerId) return;
    cancelPrecisionScrub();
  }

  function handleTimelineClickCapture(event: React.MouseEvent<HTMLDivElement>) {
    if (!suppressTimelineClickRef.current) return;
    event.preventDefault();
    event.stopPropagation();
    clearPendingTimelineMouseClick();
    clearTimelineClickSuppression();
  }

  function handleTimelineClick(event: React.MouseEvent<HTMLDivElement>) {
    timelineRectRef.current = event.currentTarget.getBoundingClientRect();
    const pendingClick = consumePendingTimelineMouseClick();
    const clientX = pendingClick?.clientX ?? event.clientX;
    const clientY = pendingClick?.clientY ?? event.clientY;
    const rect = currentTimelineRect();
    if (rect && clientY - rect.top >= MAIN_EVENT_ROW_TOP_PX) {
      const bucket = hitTimelineEventBucket(clientX, rect, mainEventBuckets, mainBucketCount);
      if (bucket?.event) void openMainTimelineEvent(bucket.event);
      return;
    }
    void openNearestMainScreenshot(clientX);
  }

  function selectKeyboardTarget(target: TimelineSelectionTarget) {
    setHoveredEventIndex(null);
    setKeyboardTargetKey(target.key);
    setPreviewItem(target.previewItem);
  }

  function handleTimelineKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (mainTimelineIndex.all.length === 0) return;
    const currentIndex = Math.max(
      0,
      keyboardTargetKey
        ? mainTimelineIndex.all.findIndex((target) => target.key === keyboardTargetKey)
        : mainTimelineIndex.all.length - 1,
    );
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      const delta = event.key === "ArrowLeft" ? -1 : 1;
      selectKeyboardTarget(mainTimelineIndex.all[clamp(currentIndex + delta, 0, mainTimelineIndex.all.length - 1)]);
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      selectKeyboardTarget(event.key === "Home" ? mainTimelineIndex.all[0] : mainTimelineIndex.all[mainTimelineIndex.all.length - 1]);
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      const target = mainTimelineIndex.all[currentIndex];
      if (target.kind === "event") {
        void openMainTimelineEvent(target.event);
      } else if (summary) {
        openLargeItem(target.item, {
          kind: "remote",
          startMs: summary.window_start_ms,
          endMs: summary.window_end_ms,
          eventPreview: selectedEventPreviewFilter(timelineFiltersRef.current) ?? undefined,
        });
      }
    }
  }

  function toggleCustomRange() {
    const nextOpen = !customRangeOpen;
    setFiltersOpen(false);
    setCustomRangeOpen(nextOpen);
    setCustomRangeError("");
    if (nextOpen) {
      setCustomRangeStart(toDatetimeLocalInputValue(fixedRange?.startMs ?? windowStartMs));
      setCustomRangeEnd(toDatetimeLocalInputValue(fixedRange?.endMs ?? windowEndMs));
    }
  }

  function applyCustomRange() {
    const startMs = fixedRange && customRangeStart === toDatetimeLocalInputValue(fixedRange.startMs)
      ? fixedRange.startMs : datetimeLocalInputToMs(customRangeStart);
    const endMs = fixedRange && customRangeEnd === toDatetimeLocalInputValue(fixedRange.endMs)
      ? fixedRange.endMs : datetimeLocalInputToMs(customRangeEnd);
    if (startMs === null || endMs === null) {
      setCustomRangeError("请选择开始和结束时间");
      return;
    }
    if (endMs <= startMs) {
      setCustomRangeError("结束时间必须晚于开始时间");
      return;
    }
    applyFixedRange({ startMs, endMs, kind: "custom" });
  }

  function selectNaturalRange(kind: TimelineNaturalRange) {
    applyFixedRange(timelineNaturalDayRange(kind, Date.now(), latestCapturedAt));
  }

  function applyFixedRange(range: TimelineFixedRange | null) {
    cancelPendingMainOpen();
    cancelPointerMoveFrame();
    setFixedRange(range);
    setAnchoredWindow(null);
    setFollowLatest(false);
    setPreviewItem(null);
    setHoveredEventIndex(null);
    setKeyboardTargetKey(null);
    setCustomRangeOpen(false);
    setCustomRangeError("");
    if (range) {
      setCustomRangeStart(toDatetimeLocalInputValue(range.startMs));
      setCustomRangeEnd(toDatetimeLocalInputValue(range.endMs));
    }
  }

  function toggleFollowLatest() {
    cancelPendingMainOpen();
    if (followLatest && rangeReady && summary && !fixedRange) {
      const window = { startMs: summary.window_start_ms, endMs: summary.window_end_ms };
      setAnchoredWindow(window);
      setDisplayedRangeKey(timelineRangeKey(nodeKey, window));
    }
    setFollowLatest(!followLatest);
  }

  function toggleFilters() {
    const nextOpen = !filtersOpen;
    if (nextOpen) {
      setCustomRangeOpen(false);
      setCustomRangeError("");
    }
    setFiltersOpen(nextOpen);
  }

  function togglePreviewFilter(bucket: "regular" | "event") {
    cancelPendingMainOpen();
    cancelPointerMoveFrame();
    setHoveredEventIndex(null);
    setTimelineFilters((current) => ({
      ...current,
      preview: { ...current.preview, [bucket]: !current.preview[bucket] },
    }));
  }

  function toggleEventFilter(bucket: TimelineEventFilterKey) {
    cancelPendingMainOpen();
    cancelPointerMoveFrame();
    setHoveredEventIndex(null);
    setTimelineFilters((current) => ({
      ...current,
      events: { ...current.events, [bucket]: !current.events[bucket] },
    }));
  }

  function resetFilters() {
    cancelPendingMainOpen();
    cancelPointerMoveFrame();
    setHoveredEventIndex(null);
    setTimelineFilters(defaultTimelineFilters());
  }

  const latestCapturedAt = latestFiniteTimestamp(
    summary?.history_end_ms,
    eventSummary?.history_end_ms,
  ) ?? 0;
  const activeThumbnailUrl = activePreviewItem
    ? thumbnailCacheRef.current.get(thumbnailCacheKey(nodeKey, activePreviewItem.id))
    : undefined;
  const precisionThumbnailUrl = precisionSelectionItem
    ? thumbnailCacheRef.current.get(thumbnailCacheKey(nodeKey, precisionSelectionItem.id))
    : undefined;
  const activeOptionIndex = keyboardTarget
    ? mainTimelineIndex.all.findIndex((target) => target.key === keyboardTarget.key)
    : -1;
  const activeOptionId = keyboardTarget ? `history-active-option-${safeDomId(keyboardTarget.key)}` : undefined;
  const customRangeActive = (fixedRange !== null && fixedRange.kind !== "today" && fixedRange.kind !== "yesterday")
    || (fixedRange === null && relativePreset === "12h");
  const summaryStatusText = rangeReady ? `图片 ${filteredPreviewCount}/${totalPreviewCount} · ${eventTimelineStatus}` : "尚未显示此范围";
  const expandedNodeLabel = node.name ? `${node.name} · ${nodeKey}` : nodeKey;

  const rangeControlsElement = (
    <div className="history-range-controls">
      <div className="history-live-controls">
        <button
          className="secondary-button history-jump-button"
          type="button"
          onClick={() => applyFixedRange(null)}
        >
          回到最新
        </button>
        <button
          className={`history-follow-toggle ${followLatest && fixedRange === null ? "active" : ""}`.trim()}
          type="button"
          aria-pressed={followLatest && fixedRange === null}
          disabled={fixedRange !== null}
          onClick={toggleFollowLatest}
        >
          实时跟随
        </button>
      </div>
      <div className="history-filters">
        <button
          className={`history-filter-button ${filtersDefault ? "" : "active"}`.trim()}
          type="button"
          aria-expanded={filtersOpen}
          onClick={toggleFilters}
        >
          过滤
        </button>
        {filtersOpen && (
          <div className="history-filter-popover">
            <div className="history-filter-section">
              <span>图片</span>
              <div className="history-filter-chips">
                <button
                  className={timelineFilters.preview.regular ? "active" : ""}
                  type="button"
                  aria-pressed={timelineFilters.preview.regular}
                  onClick={() => togglePreviewFilter("regular")}
                >
                  普通图
                </button>
                <button
                  className={timelineFilters.preview.event ? "active" : ""}
                  type="button"
                  aria-pressed={timelineFilters.preview.event}
                  onClick={() => togglePreviewFilter("event")}
                >
                  事件图
                </button>
              </div>
            </div>
            <div className="history-filter-section">
              <span>事件</span>
              <div className="history-filter-chips">
                {([
                  ["launch", "启动"],
                  ["stop_success", "停止"],
                  ["timeout_stop", "超时"],
                  ["reboot", "重启"],
                  ["other", "其它"],
                ] as Array<[TimelineEventFilterKey, string]>).map(([bucket, label]) => (
                  <button
                    key={bucket}
                    className={timelineFilters.events[bucket] ? "active" : ""}
                    type="button"
                    aria-pressed={timelineFilters.events[bucket]}
                    onClick={() => toggleEventFilter(bucket)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
            <div className="history-filter-actions">
              <button className="secondary-button history-reset-filters-button" type="button" onClick={resetFilters}>
                全部显示
              </button>
            </div>
          </div>
        )}
      </div>
      <div className="history-custom-range">
        <button
          className={`history-custom-range-button ${customRangeActive ? "active" : ""}`.trim()}
          type="button"
          aria-expanded={customRangeOpen}
          onClick={toggleCustomRange}
        >
          自定义
        </button>
        {customRangeOpen && (
          <div className="history-custom-popover">
            <div className="history-filter-chips" role="group" aria-label="快捷范围">
              {CUSTOM_POPOVER_SHORTCUTS.map(({ kind, label }) => {
                const active = kind === "relative_12h"
                  ? fixedRange === null && relativePreset === "12h"
                  : fixedRange?.kind === kind;
                return (
                  <button
                    key={kind}
                    type="button"
                    className={active ? "active" : ""}
                    aria-pressed={active}
                    onClick={() => {
                      if (kind === "relative_12h") {
                        setRelativePreset("12h");
                        applyFixedRange(null);
                      } else {
                        selectNaturalRange(kind);
                      }
                    }}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
            <label>
              <span>开始时间</span>
              <input type="datetime-local" value={customRangeStart} onChange={(event) => setCustomRangeStart(event.target.value)} />
            </label>
            <label>
              <span>结束时间</span>
              <input type="datetime-local" value={customRangeEnd} onChange={(event) => setCustomRangeEnd(event.target.value)} />
            </label>
            {customRangeError && <div className="form-error">{customRangeError}</div>}
            <div className="history-custom-actions">
              <button
                className="secondary-button history-clear-button"
                type="button"
                onClick={() => {
                  if (relativePreset === "12h") setRelativePreset("6h");
                  applyFixedRange(null);
                }}
              >
                清空
              </button>
              <button className="dark-button" type="button" onClick={applyCustomRange}>应用</button>
            </div>
          </div>
        )}
      </div>
      <div className="history-range-tabs" aria-label="时间线范围">
        {SCREENSHOT_HISTORY_RANGE_OPTIONS.map(({ value, label }) => {
          const active = value === "today" || value === "yesterday"
            ? fixedRange?.kind === value
            : fixedRange === null && relativePreset === value;
          return (
            <button
              key={value}
              className={active ? "active" : ""}
              aria-pressed={active}
              type="button"
              onClick={() => {
                if (value === "today" || value === "yesterday") selectNaturalRange(value);
                else {
                  setRelativePreset(value);
                  applyFixedRange(null);
                }
              }}
            >
              {label}
            </button>
          );
        })}
      </div>
    </div>
  );

  const timelineBodyElement = (
    <>
      {rangeReady && error && <div className="history-empty error" role="status">时间线刷新失败：{error}</div>}
      {!rangeReady && loading ? (
        <div className="history-empty">加载时间线...</div>
      ) : !rangeReady ? (
        <div className="history-empty error" role="status">时间线加载失败：{error || eventSummaryError}</div>
      ) : filteredOutAllContent ? (
        <div className="history-empty">
          <div className="history-empty-stack">
            <span>当前过滤条件下暂无内容</span>
            <button className="secondary-button history-reset-filters-button" type="button" onClick={resetFilters}>
              全部显示
            </button>
          </div>
        </div>
      ) : !timelineHasVisibleContent ? (
        <div className="history-empty">暂无时间线截图和节点事件</div>
      ) : (
        <div className="history-timeline">
          <div className="history-timeline-axis">
            <span>{formatTimelineTick(windowStartMs)}</span>
            <span>{formatTimelineTick(windowEndMs)}</span>
          </div>
          <div
            className="history-timeline-track"
            ref={timelineRef}
            role="listbox"
            tabIndex={0}
            aria-label="截图与事件时间线"
            aria-activedescendant={activeOptionId}
            onPointerEnter={(event) => {
              timelineRectRef.current = event.currentTarget.getBoundingClientRect();
            }}
            onPointerDown={handleTimelinePointerDown}
            onPointerMove={handleTimelinePointerMove}
            onPointerUp={handleTimelinePointerUp}
            onPointerCancel={handleTimelinePointerCancel}
            onLostPointerCapture={handleTimelineLostPointerCapture}
            onDragStart={(event) => event.preventDefault()}
            onMouseLeave={() => {
              setHoveredEventIndex(null);
              if (!precisionSessionRef.current?.activated) {
                cancelPointerMoveFrame();
                setPreviewItem(keyboardTarget?.previewItem ?? null);
              }
            }}
            onClickCapture={handleTimelineClickCapture}
            onClick={handleTimelineClick}
            onKeyDown={handleTimelineKeyDown}
          >
            <div className="history-timeline-rail" />
            <TimelineBucketLayer
              screenshotBuckets={mainScreenshotBuckets}
              eventBuckets={mainEventBuckets}
              bucketCount={mainBucketCount}
            />
            {hoveredEventBucket && hoveredEvent && !activePrecisionSession && (
              <>
                <span className="history-active-marker event" aria-hidden="true"
                  style={{ "--history-active-left": `${hoveredEventPosition}%` } as React.CSSProperties} />
                <div className="history-event-bubble"
                  style={{ "--history-event-left": `${hoveredEventPosition}%` } as React.CSSProperties}>
                  <div className="history-event-bubble-heading">
                    <i className={`history-event-dot ${historyEventClass(hoveredEvent.timeline_kind)}`} aria-hidden="true" />
                    <strong>{nodeTimelinePointLabel(hoveredEvent)}</strong>
                    <span>{formatTimelineEventDailyOccurrence(hoveredEvent)}</span>
                  </div>
                  <time className="mono">{formatDateTime(hoveredEvent.created_at)}</time>
                  <span className="history-event-bubble-summary">{nodeTimelineEventDisplayText(hoveredEvent)}</span>
                  {hoveredEventBucket.count > 1 && (
                    <small>该处共 {hoveredEventBucket.count} 个事件 · 按住上滑精细查看</small>
                  )}
                  {payloadBoolean(hoveredEvent.payload, "preview_uploaded") !== false && <small>点击尝试查看截图</small>}
                </div>
              </>
            )}
            {activePreviewItem && !activePrecisionSession && (
              <>
                <span
                  className="history-active-marker"
                  aria-hidden="true"
                  style={{ "--history-active-left": `${previewPosition}%` } as React.CSSProperties}
                />
                <div
                  className="history-preview-bubble"
                  style={{ "--history-preview-left": `${previewPosition}%` } as React.CSSProperties}
                >
                  {activeThumbnailUrl ? (
                    <img
                      src={activeThumbnailUrl}
                      alt={`时间线截图 ${formatDateTime(activePreviewItem.captured_at)}`}
                      draggable={false}
                    />
                  ) : (
                    <div className="history-preview-loading">{activeThumbnailUrl === null ? "缩略图不可用" : "加载中"}</div>
                  )}
                  <span>{formatDateTime(activePreviewItem.captured_at)}</span>
                </div>
              </>
            )}
            {keyboardTarget && activeOptionId && (
              <span
                id={activeOptionId}
                className="history-a11y-option"
                role="option"
                aria-selected="true"
                aria-posinset={activeOptionIndex + 1}
                aria-setsize={mainTimelineIndex.all.length}
              >
                {targetAccessibleLabel(keyboardTarget)}
              </span>
            )}
          </div>
        </div>
      )}
      {rangeReady && retryableThumbnail?.rangeKey === displayedRangeKey && (
        <button className="secondary-button compact-button" type="button" onClick={() => {
          setRetryableThumbnail(null);
          ensureThumbnail(retryableThumbnail.item, true);
        }}>
          重试缩略图 · {formatDateTime(retryableThumbnail.item.captured_at)}
        </button>
      )}
    </>
  );

  return (
    <section className={`history-panel ${expanded ? "is-expanded" : ""}`.trim()}>
      {expanded ? (
        <div className="history-expanded-placeholder">
          <div className="history-expanded-placeholder-copy">
            <strong>时间线</strong>
            <span title={eventSummaryError || undefined}>正在大窗口浏览时间线 · {summaryStatusText}</span>
          </div>
          <button
            className="secondary-button compact-button"
            type="button"
            onClick={() => setTimelineExpanded(false)}
          >
            回到抽屉
          </button>
        </div>
      ) : (
        <>
          <div className="history-header">
            <div className="history-header-top">
              <div className="history-header-title">
                <strong>时间线</strong>
                <span title={eventSummaryError || undefined}>{summaryStatusText}</span>
              </div>
              <button
                ref={expandButtonRef}
                className="icon-button history-expand-button"
                type="button"
                title="放大查看时间线"
                aria-label="放大查看时间线"
                onClick={() => setTimelineExpanded(true)}
              >
                <Maximize2 size={15} aria-hidden="true" />
              </button>
            </div>
            {rangeControlsElement}
          </div>
          {timelineBodyElement}
        </>
      )}
      {expanded && createPortal(
        <div
          className="history-expanded-backdrop"
          onMouseDown={(event) => {
            if (event.target !== event.currentTarget) return;
            event.stopPropagation();
            setTimelineExpanded(false);
          }}
        >
          <section
            ref={expandedDialogRef}
            className="history-expanded-dialog"
            role="dialog"
            aria-modal="true"
            aria-label={`节点 ${node.index} 时间线`}
            tabIndex={-1}
            onMouseDown={(event) => event.stopPropagation()}
          >
            <div className="history-expanded-header">
              <div className="history-expanded-identity">
                <strong>节点 {node.index} 时间线</strong>
                <div className="history-expanded-meta">
                  <span className="history-expanded-node-label">{expandedNodeLabel}</span>
                  <span className="history-expanded-stats tabular-nums" title={eventSummaryError || undefined}>
                    {summaryStatusText}
                  </span>
                </div>
              </div>
              <button
                ref={expandedCloseButtonRef}
                className="icon-button history-expanded-close"
                type="button"
                title="关闭放大时间线"
                aria-label="关闭放大时间线"
                onClick={() => setTimelineExpanded(false)}
              >
                <X size={18} />
              </button>
            </div>
            <div className="history-expanded-controls">
              {rangeControlsElement}
            </div>
            <div className="history-expanded-body">
              {timelineBodyElement}
            </div>
            <div className="history-expanded-footer">
              <div className="history-expanded-legend" aria-label="时间线图例">
                {TIMELINE_LEGEND_ITEMS.map(({ swatchClass, label }) => (
                  <span key={label} className="history-legend-item">
                    <i className={`history-legend-swatch ${swatchClass}`} aria-hidden="true" />
                    {label}
                  </span>
                ))}
              </div>
              <span className="history-expanded-hint mono">悬停预览 · 点击大图 · 按住上滑精细查看</span>
            </div>
          </section>
        </div>,
        document.body,
      )}
      {activePrecisionSession && createPortal(
        <div
          ref={precisionOverlayRef}
          className="history-precision-overlay"
          aria-hidden="true"
          data-loading={activePrecisionSession.loading}
          style={{
            left: `${activePrecisionSession.overlayLeft}px`,
            top: `${activePrecisionSession.overlayTop}px`,
            width: `${activePrecisionSession.overlayWidth}px`,
          }}
        >
          <div className="history-precision-header">
            <strong>精细时间线</strong>
            <span className="history-precision-range">
              {formatTimelineTick(activePrecisionSession.startMs)} 至 {formatTimelineTick(activePrecisionSession.endMs)}
            </span>
          </div>
          {activePrecisionSession.loading ? (
            <div className="history-precision-loading">正在加载精确节点...</div>
          ) : activePrecisionSession.loadError ? (
            <div className="history-precision-loading error">精细时间线加载失败</div>
          ) : precisionSelection ? (
            <div className="history-precision-preview">
              {precisionSelectionItem ? (
                precisionThumbnailUrl ? (
                  <img src={precisionThumbnailUrl} alt="" />
                ) : (
                  <div className="history-precision-preview-loading">{precisionThumbnailUrl === null ? "缩略图不可用" : "加载中"}</div>
                )
              ) : (
                <div className="history-precision-preview-loading">无关联截图</div>
              )}
              <div className="history-precision-preview-copy">
                <strong>
                  {precisionSelection.kind === "screenshot"
                    ? precisionSelection.item.event_preview ? "事件截图" : "时间线截图"
                    : nodeTimelinePointLabel(precisionSelection.event)}
                </strong>
                <span>
                  {formatDateTime(
                    precisionSelection.kind === "screenshot"
                      ? precisionSelection.item.captured_at
                      : precisionSelection.event.created_at,
                  )}
                </span>
                {precisionSelection.kind === "event" && (
                  <>
                    <span>{formatTimelineEventDailyOccurrence(precisionSelection.event)}</span>
                    <span>
                      {precisionSelection.previewItem
                        ? `关联截图 ${formatDateTime(precisionSelection.previewItem.captured_at)}`
                        : "无关联截图"}
                    </span>
                  </>
                )}
              </div>
            </div>
          ) : (
            <div className="history-precision-empty">此时段无截图</div>
          )}
          <div className="history-precision-track" ref={precisionTrackRef}>
            <div className="history-precision-rail" />
            <TimelineBucketLayer
              screenshotBuckets={precisionScreenshotBuckets}
              eventBuckets={precisionEventBuckets}
              bucketCount={precisionBucketCount}
              precision
            />
            {precisionSelection && (
              <span
                className={`history-active-marker ${precisionSelection.kind === "event" ? "event" : ""}`}
                style={{
                  "--history-active-left": `${clamp(
                    ((precisionSelection.timeMs - activePrecisionSession.startMs)
                      / Math.max(1, activePrecisionSession.endMs - activePrecisionSession.startMs)) * 100,
                    0,
                    100,
                  )}%`,
                } as React.CSSProperties}
              />
            )}
            <div
              className="history-precision-cursor"
              style={{ "--history-precision-cursor-left": `${precisionCursorPosition}%` } as React.CSSProperties}
            />
          </div>
          <div className="history-precision-status">
            <span>
              {activePrecisionSession.loading
                ? "加载精确节点"
                : activePrecisionSession.visibleItems.length === 0
                  ? "此时段无截图"
                  : `截图 ${activePrecisionSession.visibleItems.length} · 事件 ${activePrecisionSession.visibleEvents.length}`}
            </span>
            <span>{formatDateTime(new Date(activePrecisionSession.cursorMs).toISOString())}</span>
          </div>
        </div>,
        document.body,
      )}
      {largeItem && largeItemNavigation && (
        <ScreenshotHistoryLightbox
          node={node}
          item={largeItem}
          navigation={largeItemNavigation}
          onSelect={setLargeItem}
          onClose={closeLargeItem}
        />
      )}
    </section>
  );
}

const TimelineBucketLayer = React.memo(function TimelineBucketLayer({
  screenshotBuckets,
  eventBuckets,
  bucketCount,
  precision = false,
}: {
  screenshotBuckets: TimelineScreenshotVisualBucket[];
  eventBuckets: TimelineEventVisualBucket[];
  bucketCount: number;
  precision?: boolean;
}) {
  const visibleScreenshotBuckets = screenshotBuckets.filter((bucket) => bucket.regularCount + bucket.eventPreviewCount > 0);
  const visibleEventBuckets = eventBuckets.filter((bucket) => bucket.count > 0 && bucket.event);
  const maxScreenshotCount = Math.max(1, ...visibleScreenshotBuckets.map((bucket) => bucket.regularCount + bucket.eventPreviewCount));
  const maxEventCount = Math.max(1, ...visibleEventBuckets.map((bucket) => bucket.count));
  const bucketWidth = `${100 / Math.max(1, bucketCount)}%`;
  return (
    <div className={precision ? "history-precision-buckets" : "history-timeline-buckets"} aria-hidden="true">
      {visibleScreenshotBuckets.map((bucket) => {
        const total = bucket.regularCount + bucket.eventPreviewCount;
        const density = Math.log1p(total) / Math.log1p(maxScreenshotCount);
        const eventOnly = bucket.regularCount === 0 && bucket.eventPreviewCount > 0;
        const mixed = bucket.regularCount > 0 && bucket.eventPreviewCount > 0;
        return (
          <span
            key={`screenshot:${bucket.index}`}
            className={`history-density-bucket ${total === 1 ? "single" : "dense"} ${eventOnly ? "event-only" : ""} ${mixed ? "mixed" : ""}`}
            data-history-bucket-kind="regular"
            data-history-count={total}
            style={{
              "--history-bucket-left": `${((bucket.index + 0.5) / Math.max(1, bucketCount)) * 100}%`,
              "--history-bucket-width": bucketWidth,
              "--history-bucket-density": density,
            } as React.CSSProperties}
          />
        );
      })}
      {visibleEventBuckets.map((bucket) => (
        <span
          key={`event:${bucket.index}`}
          className={`history-event-bucket ${bucket.count > 1 ? "dense" : ""} ${historyEventClass(bucket.event?.timeline_kind ?? null)}`}
          data-history-bucket-kind="event"
          data-history-count={bucket.count}
          title={bucket.event ? nodeTimelineEventTitle(bucket.event) : undefined}
          style={{
            "--history-event-left": `${((bucket.index + 0.5) / Math.max(1, bucketCount)) * 100}%`,
            "--history-bucket-width": bucketWidth,
            "--history-event-density": Math.log1p(bucket.count) / Math.log1p(maxEventCount),
          } as React.CSSProperties}
        />
      ))}
    </div>
  );
});

function ScreenshotHistoryLightbox({
  node,
  item,
  navigation,
  onSelect,
  onClose,
}: {
  node: NodeInfo;
  item: ScreenshotHistoryItem;
  navigation: LargeItemNavigation;
  onSelect: (item: ScreenshotHistoryItem) => void;
  onClose: () => void;
}) {
  const closeButton = useLightboxCloseButton();
  const nodeKey = nodeIdentity(node);
  const nodeRef = useRef(node);
  nodeRef.current = node;
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [context, setContext] = useState<ScreenshotHistoryContextResponse | null>(null);
  const [contextError, setContextError] = useState("");

  const localItems = navigation.kind === "local" ? navigation.items : null;
  const matchedIndex = localItems?.findIndex((candidate) => candidate.id === item.id) ?? -1;
  const previousItem = navigation.kind === "local"
    ? matchedIndex > 0 ? navigation.items[matchedIndex - 1] : null
    : context?.previous ?? null;
  const nextItem = navigation.kind === "local"
    ? matchedIndex >= 0 && matchedIndex < navigation.items.length - 1 ? navigation.items[matchedIndex + 1] : null
    : context?.next ?? null;
  const currentIndex = navigation.kind === "local" ? matchedIndex : context?.index ?? -1;
  const total = navigation.kind === "local" ? navigation.items.length : context?.total ?? 0;

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setImageUrl(null);
    setError("");
    void fetchScreenshotHistoryImageObjectUrl(nodeRef.current, item.id)
      .then((url) => {
        if (cancelled) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setImageUrl(url);
        if (!url) setError("时间线截图不存在");
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "时间线截图加载失败");
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [nodeKey, item.id]);

  useEffect(() => {
    if (navigation.kind !== "remote") {
      setContext(null);
      setContextError("");
      return undefined;
    }
    let cancelled = false;
    setContext(null);
    setContextError("");
    void fetchScreenshotHistoryContext(nodeRef.current, item.id, {
      startMs: navigation.startMs,
      endMs: navigation.endMs,
      eventPreview: navigation.eventPreview,
    })
      .then((response) => {
        if (!cancelled) setContext(response);
      })
      .catch((err) => {
        if (!cancelled) setContextError(err instanceof Error ? err.message : "导航上下文加载失败");
      });
    return () => {
      cancelled = true;
    };
  }, [item.id, navigation, nodeKey]);

  return createPortal(
    <div
      className="history-lightbox-backdrop"
      onMouseDown={(event) => {
        if (event.target !== event.currentTarget) return;
        event.stopPropagation();
        onClose();
      }}
    >
      <section className="history-lightbox" role="dialog" aria-modal="true" aria-label="时间线截图" onMouseDown={(event) => event.stopPropagation()}>
        <div className="history-lightbox-header">
          <div>
            <strong>时间线截图</strong>
            <span>{formatDateTime(item.captured_at)}</span>
          </div>
          <button ref={closeButton} className="icon-button" type="button" title="关闭大图" aria-label="关闭大图" onClick={onClose}><X size={18} /></button>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl ? (
            <img src={imageUrl} alt={`时间线截图 ${formatDateTime(item.captured_at)}`} />
          ) : (
            <div className={`history-lightbox-empty ${error ? "error" : ""}`}>{error || "加载中"}</div>
          )}
        </div>
        <div className="history-lightbox-actions">
          <button type="button" disabled={!previousItem} onClick={() => previousItem && onSelect(previousItem)}>
            <ChevronLeft size={16} />上一张
          </button>
          <span>{contextError ? "导航加载失败" : total > 0 && currentIndex >= 0 ? `${currentIndex + 1}/${total}` : navigation.kind === "remote" ? "..." : "仅显示关联截图"}</span>
          <button type="button" disabled={!nextItem} onClick={() => nextItem && onSelect(nextItem)}>
            下一张<ChevronRight size={16} />
          </button>
        </div>
      </section>
    </div>,
    document.body,
  );
}

function timelineRangeKey(nodeKey: string, query: Omit<ScreenshotHistorySummaryQuery, "bucketCount">): string {
  return JSON.stringify([nodeKey, query.startMs, query.endMs, query.preset]);
}

function representativeItemsFromBuckets(buckets: TimelineScreenshotVisualBucket[]): ScreenshotHistoryItem[] {
  const items = new Map<string, ScreenshotHistoryItem>();
  for (const bucket of buckets) {
    if (bucket.regularItem) items.set(bucket.regularItem.id, bucket.regularItem);
    if (bucket.eventItem) items.set(bucket.eventItem.id, bucket.eventItem);
  }
  return [...items.values()].sort((left, right) => left.captured_at_ms - right.captured_at_ms || left.id.localeCompare(right.id));
}

function selectedEventPreviewFilter(filters: TimelineFilters): boolean | undefined | null {
  if (filters.preview.regular && filters.preview.event) return undefined;
  if (filters.preview.regular) return false;
  if (filters.preview.event) return true;
  return null;
}

function timelineEventPreviewTargetMs(event: NodeTimelineEvent): number | null {
  const capturedAt = payloadString(event.payload, "screenshot_captured_at");
  const value = new Date(capturedAt || event.created_at).getTime();
  return Number.isFinite(value) ? value : null;
}

function targetAccessibleLabel(target: TimelineSelectionTarget): string {
  return target.kind === "screenshot"
    ? `${target.item.event_preview ? "事件截图" : "时间线截图"} ${formatDateTime(target.item.captured_at)}`
    : [nodeTimelinePointLabel(target.event), formatTimelineEventDailyOccurrence(target.event), formatDateTime(target.event.created_at)].filter(Boolean).join(" ");
}

function sameSummarySnapshot(
  current: ScreenshotHistorySummaryResponse | null,
  next: ScreenshotHistorySummaryResponse,
): boolean {
  return Boolean(
    current
      && current.revision === next.revision
      && current.bucket_count === next.bucket_count
      && current.window_start_ms === next.window_start_ms
      && current.window_end_ms === next.window_end_ms
      && current.history_start_ms === next.history_start_ms
      && current.history_end_ms === next.history_end_ms,
  );
}

function timelineSummariesAreAligned(
  screenshotSummary: ScreenshotHistorySummaryResponse,
  eventSummary: NodeTimelineEventSummaryResponse,
): boolean {
  return screenshotSummary.window_start_ms === eventSummary.window_start_ms
    && screenshotSummary.window_end_ms === eventSummary.window_end_ms
    && screenshotSummary.bucket_count === eventSummary.bucket_count;
}

function sameEventSummarySnapshot(
  current: NodeTimelineEventSummaryResponse | null,
  next: NodeTimelineEventSummaryResponse,
): boolean {
  return Boolean(
    current
      && current.revision === next.revision
      && current.bucket_count === next.bucket_count
      && current.window_start_ms === next.window_start_ms
      && current.window_end_ms === next.window_end_ms
      && current.history_start_ms === next.history_start_ms
      && current.history_end_ms === next.history_end_ms,
  );
}

function latestFiniteTimestamp(...values: Array<number | null | undefined>): number | null {
  const finiteValues = values.filter((value): value is number => typeof value === "number" && Number.isFinite(value));
  return finiteValues.length > 0 ? Math.max(...finiteValues) : null;
}

function cloneTimelineFilters(filters: TimelineFilters): TimelineFilters {
  return {
    preview: { ...filters.preview },
    events: { ...filters.events },
  };
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException
    ? error.name === "AbortError"
    : error instanceof Error && error.name === "AbortError";
}

function safeDomId(value: string): string {
  return value.replace(/[^a-zA-Z0-9_-]/g, "-");
}

function thumbnailCacheKey(nodeKey: string, imageId: string): string {
  return `${nodeKey}:${imageId}`;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function getFocusableElements(container: HTMLElement): HTMLElement[] {
  const selector = 'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
  return Array.from(container.querySelectorAll<HTMLElement>(selector)).filter((element) => (
    element !== container
    && element.getAttribute("aria-hidden") !== "true"
    && getComputedStyle(element).visibility !== "hidden"
    && element.getClientRects().length > 0
  ));
}
