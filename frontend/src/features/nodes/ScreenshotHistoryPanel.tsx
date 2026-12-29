import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Crosshair, Maximize2, X } from "lucide-react";
import {
  fetchNearestScreenshotHistory,
  fetchNodeTimelineEventSummary,
  fetchScreenshotHistoryContext,
  fetchScreenshotHistorySummary,
  fetchScreenshotHistoryThumbnailObjectUrl,
  type ScreenshotHistorySummaryQuery,
} from "../../api";
import type {
  NodeInfo,
  NodeTimelineEvent,
  NodeTimelineEventSummaryResponse,
  ScreenshotHistoryItem,
  ScreenshotHistorySummaryResponse,
} from "../../types";
import { formatDateTime } from "../../utils";
import { nodeTimelineEventDisplayText, payloadString } from "../events/formatters";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { useModalLayer } from "../shared/modalStack";
import {
  createTimelineSelectionIndex,
  defaultTimelineFilters,
  EVENT_SCREENSHOT_MAGNET_RADIUS_PX,
  filterScreenshotHistoryItems,
  filterScreenshotHistorySummaryBuckets,
  filterTimelineEvents,
  formatTimelineEventDailyOccurrence,
  formatTimelineTick,
  historyEventClass,
  hitTimelineEventBucket,
  isDefaultTimelineFilters,
  isTimelineEventExcludedFromScreenshotAssociation,
  nearestTimelineSelectionTargetFromIndex,
  nodeTimelinePointLabel,
  ObjectUrlLruCache,
  pointIsInsideRect,
  precisionSelectionTargets,
  precisionTimelineWindow,
  previewItemForTimelineEvent,
  resolveScreenshotEventInfo,
  SCREENSHOT_HISTORY_RANGE_OPTIONS,
  SCREENSHOT_HISTORY_REFRESH_MS,
  screenshotHistoryPosition,
  selectUpperTimelineScreenshot,
  timelineBucketCountForWidth,
  timelineEventScreenshotId,
  timelineEventSummaryCountForFilters,
  timelineEventVisualBucketsFromSummary,
  timelineNaturalDayRange,
  timelineTimeFromClientX,
  timelineWindowIncludingLatestTimestamp,
  type TimelineEventFilterKey,
  type TimelineFilters,
  type TimelineFixedRange,
  type TimelineNaturalRange,
  type TimelineRelativePreset,
  type TimelineScreenshotVisualBucket,
  type TimelineSelectionIndex,
  type TimelineSelectionTarget,
} from "./logic";
import { nodeIdentity } from "./utils";
import { PrecisionTimelineOverlay, type PrecisionTimelineOverlayState } from "./PrecisionTimelineOverlay";
import { TimelineBucketLayer } from "./TimelineBucketLayer";
import { TimelineScreenshotLightbox, type LargeItemNavigation } from "./TimelineScreenshotLightbox";
import { loadPrecisionHistorySnapshot } from "./precisionTimelineFetch";

const PRECISION_ACTIVATION_DISTANCE_PX = 24;
const PRECISION_CLICK_TOLERANCE_PX = 8;
const PRECISION_OVERLAY_MAX_WIDTH_PX = 560;
const PRECISION_OVERLAY_VIEWPORT_GAP_PX = 12;
const PRECISION_OVERLAY_PADDING_X_PX = 14;
const PRECISION_OVERLAY_ESTIMATED_HEIGHT_PX = 224;
const PRECISION_THUMBNAIL_DEBOUNCE_MS = 80;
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

type PrecisionScrubSession = PrecisionTimelineOverlayState & {
  pointerId: number;
  captureElement: HTMLElement;
  requestToken: number;
  originX: number;
  originY: number;
  activated: boolean;
  movedBeyondClickTolerance: boolean;
  released: boolean;
  overlayTrackLeft: number;
  navigationItems: ScreenshotHistoryItem[];
  targetIndex: TimelineSelectionIndex;
  preferredKind: TimelineSelectionTarget["kind"] | undefined;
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

function estimateInitialTimelineWidth(): number {
  if (typeof window === "undefined") return 632;
  const drawerWidth = Math.min(680, window.innerWidth);
  const horizontalPadding = window.innerWidth <= 768 ? 32 : 48;
  return Math.max(0, drawerWidth - horizontalPadding);
}

export function ScreenshotHistoryPanel({
  node,
  escapeRef,
  active = true,
  refreshNonce = 0,
  privacyMode = false,
  onLocateScriptTrace,
}: {
  node: NodeInfo;
  escapeRef: React.RefObject<(() => boolean) | null>;
  active?: boolean;
  refreshNonce?: number;
  privacyMode?: boolean;
  onLocateScriptTrace?: (target: { targetTs: string; screenshotName?: string | null; label: string }) => void;
}) {
  const nodeKey = nodeIdentity(node);
  const nodeRef = useRef(node);
  nodeRef.current = node;

  const [pageVisible, setPageVisible] = useState(() => (
    typeof document === "undefined" ? true : document.visibilityState === "visible"
  ));
  const panelActive = active && pageVisible;

  const [summary, setSummary] = useState<ScreenshotHistorySummaryResponse | null>(null);
  const [displayedRangeKey, setDisplayedRangeKey] = useState("");
  const [eventSummary, setEventSummary] = useState<NodeTimelineEventSummaryResponse | null>(null);
  const [bucketCount, setBucketCount] = useState(() => timelineBucketCountForWidth(estimateInitialTimelineWidth()));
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
  const [largeItemEvent, setLargeItemEvent] = useState<NodeTimelineEvent | null>(null);
  const [selectedTimelineEvent, setSelectedTimelineEvent] = useState<NodeTimelineEvent | null>(null);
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
  const skipNextImmediateLoadKeyRef = useRef("");
  const lastSummaryLoadedAtRef = useRef(0);
  const lastRefreshNonceRef = useRef(refreshNonce);

  useEffect(() => {
    const handleVisibilityChange = () => setPageVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => document.removeEventListener("visibilitychange", handleVisibilityChange);
  }, []);

  useEffect(() => {
    if (panelActive) return;
    cancelPendingMainOpen();
    cancelPrecisionScrub();
    clearThumbnailTimer();
    cancelPointerMoveFrame();
    setHoveredEventIndex(null);
    setPreviewItem(null);
    if (!active) {
      setFiltersOpen(false);
      setCustomRangeOpen(false);
      setCustomRangeError("");
      setExpanded(false);
      setLargeItem(null);
      setLargeItemNavigation(null);
      setLargeItemEvent(null);
      setSelectedTimelineEvent(null);
    }
  }, [active, panelActive]);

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
    setLargeItemEvent(null);
    setSelectedTimelineEvent(null);
    mainOpenRequestTokenRef.current += 1;
    setPrecisionSession(null);
    setTimelineFilters(defaultTimelineFilters());
    setFiltersOpen(false);
    setCustomRangeOpen(false);
    setCustomRangeError("");
    setExpanded(false);
    setFollowLatest(false);
    setAnchoredWindow(null);
    skipNextImmediateLoadKeyRef.current = "";
    lastSummaryLoadedAtRef.current = 0;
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
    if (!panelActive) return undefined;
    let cancelled = false;
    let pendingRequest: AbortController | null = null;
    let timer: number | null = null;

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
        lastSummaryLoadedAtRef.current = Date.now();
        setError("");
        setEventSummaryError("");
        if (tracksLatest && !followLatest) {
          const window = {
            startMs: screenshotResponse.window_start_ms,
            endMs: screenshotResponse.window_end_ms,
          };
          skipNextImmediateLoadKeyRef.current = exactTimelineWindowKey(
            nodeKey,
            window.startMs,
            window.endMs,
            summaryQuery.bucketCount,
          );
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

    const exactWindowKey = summaryQuery.startMs !== undefined && summaryQuery.endMs !== undefined
      ? exactTimelineWindowKey(nodeKey, summaryQuery.startMs, summaryQuery.endMs, summaryQuery.bucketCount)
      : "";
    const skipForAnchoredCommit = Boolean(exactWindowKey && exactWindowKey === skipNextImmediateLoadKeyRef.current);
    if (skipForAnchoredCommit) {
      skipNextImmediateLoadKeyRef.current = "";
    }
    const refreshForced = refreshNonce !== lastRefreshNonceRef.current;
    if (refreshForced) {
      lastRefreshNonceRef.current = refreshNonce;
      lastSummaryLoadedAtRef.current = 0;
    }
    const elapsedSinceLastLoad = lastSummaryLoadedAtRef.current > 0
      ? Date.now() - lastSummaryLoadedAtRef.current
      : Number.POSITIVE_INFINITY;
    const reuseWarmSummary = !refreshForced
      && displayedRangeKeyRef.current === requestedRangeKey
      && elapsedSinceLastLoad < SCREENSHOT_HISTORY_REFRESH_MS;

    let initialDelayMs = SCREENSHOT_HISTORY_REFRESH_MS;
    if (!refreshForced && (skipForAnchoredCommit || reuseWarmSummary)) {
      initialDelayMs = Math.max(250, SCREENSHOT_HISTORY_REFRESH_MS - Math.max(0, elapsedSinceLastLoad));
    } else {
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
    }

    const scheduleRefresh = (delayMs: number) => {
      timer = window.setTimeout(() => {
        if (cancelled) return;
        void loadSummaries();
        scheduleRefresh(SCREENSHOT_HISTORY_REFRESH_MS);
      }, delayMs);
    };
    scheduleRefresh(initialDelayMs);
    return () => {
      cancelled = true;
      pendingRequest?.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [anchoredWindow, fixedRange, followLatest, nodeKey, panelActive, refreshNonce, requestedRangeKey, summaryQueryKey]);

  useEffect(() => {
    function handleWindowBlur() {
      cancelPrecisionScrub();
    }

    function handleWindowResize() {
      if (precisionSessionRef.current) cancelPrecisionScrub();
    }

    function handleWindowScroll(event: Event) {
      if (!precisionSessionRef.current?.activated) return;
      const track = timelineRef.current;
      const target = event.target;
      if (!track) return;
      if (target === window || (target instanceof Node && target.contains(track))) {
        cancelPrecisionScrub();
      }
    }

    function handleWindowPointerUp(event: PointerEvent) {
      if (event.pointerId !== cancelledPrecisionPointerIdRef.current) return;
      cancelledPrecisionPointerIdRef.current = null;
      suppressNextTimelineClick();
    }

    window.addEventListener("blur", handleWindowBlur);
    window.addEventListener("resize", handleWindowResize);
    window.addEventListener("scroll", handleWindowScroll, true);
    window.addEventListener("pointerup", handleWindowPointerUp, true);
    return () => {
      window.removeEventListener("blur", handleWindowBlur);
      window.removeEventListener("resize", handleWindowResize);
      window.removeEventListener("scroll", handleWindowScroll, true);
      window.removeEventListener("pointerup", handleWindowPointerUp, true);
      cancelPrecisionScrub(false);
      cancelledPrecisionPointerIdRef.current = null;
      clearThumbnailTimer();
      clearPendingTimelineMouseClick();
      clearTimelineClickSuppression();
      cancelPointerMoveFrame();
    };
  }, [nodeKey]);

  function dismissTimelineInteraction() {
    if (!active) return false;
    if (precisionSessionRef.current) {
      cancelPrecisionScrub();
      return true;
    }
    if (filtersOpen || customRangeOpen) {
      setFiltersOpen(false);
      setCustomRangeOpen(false);
      setCustomRangeError("");
      return true;
    }
    if (selectedTimelineEvent) {
      setSelectedTimelineEvent(null);
      return true;
    }
    return false;
  }

  useLayoutEffect(() => {
    escapeRef.current = dismissTimelineInteraction;
    return () => { escapeRef.current = null; };
  });
  useModalLayer(expandedDialogRef, () => {
    if (!dismissTimelineInteraction()) setTimelineExpanded(false);
  }, {
    open: expanded,
    initialFocus: () => expandedCloseButtonRef.current,
    restoreFocus: () => expandButtonRef.current,
  });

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
  const activePreviewEventInfo = activePreviewItem
    ? resolveScreenshotEventInfo(activePreviewItem, representativeEvents)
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
    if (!track || !panelActive) return undefined;
    let resizeTimer: number | null = null;
    const measureTrackRect = () => {
      const rect = track.getBoundingClientRect();
      timelineRectRef.current = rect;
      return rect;
    };
    const commitBucketCount = (rect: DOMRect) => {
      if (rect.width <= 0) return;
      const next = timelineBucketCountForWidth(rect.width);
      setBucketCount((current) => (Math.abs(next - current) < 4 ? current : next));
    };
    commitBucketCount(measureTrackRect());
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(() => {
      const rect = measureTrackRect();
      if (resizeTimer !== null) window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        resizeTimer = null;
        commitBucketCount(rect);
      }, 150);
    });
    observer.observe(track);
    return () => {
      if (resizeTimer !== null) window.clearTimeout(resizeTimer);
      observer.disconnect();
    };
  }, [expanded, panelActive, rangeReady, timelineHasVisibleContent]);

  useLayoutEffect(() => {
    if (!precisionSession?.activated) {
      precisionTrackRectRef.current = null;
      return;
    }
    precisionTrackRectRef.current = precisionTrackRef.current?.getBoundingClientRect() ?? null;
  }, [precisionSession?.activated, precisionSession?.loading, precisionSession?.loadError]);

  const activePrecisionSession = rangeReady && precisionSession?.activated ? precisionSession : null;
  const precisionSelectionItem = activePrecisionSession?.selectedTarget?.previewItem ?? null;

  useEffect(() => {
    clearThumbnailTimer();
    if (!panelActive) return undefined;
    const candidate = activePrecisionSession?.selectedTarget?.previewItem ?? activePreviewItem;
    if (!candidate) return undefined;
    thumbnailTimerRef.current = window.setTimeout(() => {
      thumbnailTimerRef.current = null;
      ensureThumbnail(candidate);
    }, PRECISION_THUMBNAIL_DEBOUNCE_MS);
    return clearThumbnailTimer;
  }, [activePreviewItem?.id, activePrecisionSession?.selectedTarget?.key, nodeKey, panelActive]);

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

  function markThumbnailBroken(item: ScreenshotHistoryItem, url: string) {
    const key = thumbnailCacheKey(nodeKey, item.id);
    if (thumbnailCacheRef.current.get(key) !== url) return;
    thumbnailCacheRef.current.set(key, null);
    setRetryableThumbnail({ rangeKey: requestedRangeKey, item });
    setThumbnailVersion((version) => version + 1);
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

  function openLargeItem(
    item: ScreenshotHistoryItem,
    navigation: LargeItemNavigation,
    associatedEvent: NodeTimelineEvent | null = null,
  ) {
    setSelectedTimelineEvent(null);
    setLargeItemEvent(associatedEvent);
    setLargeItemNavigation(navigation);
    setLargeItem(item);
  }

  function closeLargeItem() {
    setLargeItem(null);
    setLargeItemNavigation(null);
    setLargeItemEvent(null);
  }

  function handleLocateFromTimeline(target: {
    targetTs: string;
    screenshotName?: string | null;
    label: string;
  }) {
    cancelPendingMainOpen();
    cancelPrecisionScrub();
    cancelPointerMoveFrame();
    setHoveredEventIndex(null);
    setPreviewItem(null);
    setSelectedTimelineEvent(null);
    closeLargeItem();
    setTimelineExpanded(false);
    onLocateScriptTrace?.(target);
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
    setExpanded(nextExpanded);
  }

  function hoverMainTimelineAt(clientX: number, clientY: number) {
    const rect = timelineRef.current?.getBoundingClientRect() ?? null;
    timelineRectRef.current = rect;
    if (!rect) return;
    if (clientY - rect.top >= MAIN_EVENT_ROW_TOP_PX) {
      setPreviewItem(null);
      const clampedEventX = clamp(clientX, rect.left, rect.left + rect.width);
      setHoveredEventIndex(hitTimelineEventBucket(clampedEventX, rect, mainEventBuckets, mainBucketCount)?.index ?? null);
      return;
    }
    setHoveredEventIndex(null);
    const currentSummary = summaryRef.current;
    if (!currentSummary) return;
    const item = selectUpperTimelineScreenshot({
      clientX,
      trackRect: rect,
      windowStartMs: currentSummary.window_start_ms,
      windowEndMs: currentSummary.window_end_ms,
      buckets: mainScreenshotBuckets,
      targetIndex: mainTimelineIndex,
      magnetRadiusPx: EVENT_SCREENSHOT_MAGNET_RADIUS_PX,
    });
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
    if (!currentSummary || isTimelineEventExcludedFromScreenshotAssociation(timelineEvent)) {
      setSelectedTimelineEvent(timelineEvent);
      return;
    }
    const targetMs = timelineEventPreviewTargetMs(timelineEvent);
    const screenshotId = timelineEventScreenshotId(timelineEvent);
    const requestToken = ++mainOpenRequestTokenRef.current;
    const requestNodeKey = nodeKey;
    const eventPreview = selectedEventPreviewFilter(timelineFiltersRef.current);
    const window = { startMs: currentSummary.window_start_ms, endMs: currentSummary.window_end_ms };
    try {
      const response = screenshotId
        ? await fetchScreenshotHistoryContext(nodeRef.current, screenshotId, window)
        : targetMs === null ? null : await fetchNearestScreenshotHistory(nodeRef.current, { ...window, targetMs, eventPreview: true });
      if (requestToken !== mainOpenRequestTokenRef.current || requestNodeKey !== thumbnailNodeKeyRef.current) return;
      const item = previewItemForTimelineEvent(timelineEvent, response?.item
        ? [...representativeItems, response.item]
        : representativeItems);
      if (!item) {
        setSelectedTimelineEvent(timelineEvent);
        return;
      }
      setPreviewItem(item);
      const included = eventPreview === undefined || eventPreview === Boolean(item.event_preview);
      openLargeItem(item, included ? {
        kind: "remote",
        ...window,
        eventPreview: eventPreview ?? undefined,
      } : { kind: "single" }, timelineEvent);
    } catch {
      if (requestToken === mainOpenRequestTokenRef.current && requestNodeKey === thumbnailNodeKeyRef.current) {
        setSelectedTimelineEvent(timelineEvent);
      }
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

  async function loadPrecisionHistory(initialSession: PrecisionScrubSession, controller: AbortController) {
    const requestIsCurrent = () => (
      !controller.signal.aborted
      && precisionRequestTokenRef.current === initialSession.requestToken
      && precisionSessionRef.current?.requestToken === initialSession.requestToken
    );
    try {
      const { items, events } = await loadPrecisionHistorySnapshot(
        () => nodeRef.current,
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
    const target = session.selectedTarget;
    const selectedItem = target?.previewItem ?? null;
    if (!selectedItem) {
      if (target?.kind === "event") {
        setSelectedTimelineEvent(target.event);
      }
      return;
    }
    setPreviewItem(selectedItem);
    openLargeItem(
      selectedItem,
      session.navigationItems.some((item) => item.id === selectedItem.id)
        ? { kind: "local", items: session.navigationItems }
        : { kind: "single" },
      target?.kind === "event" ? target.event : null,
    );
  }

  function handleTimelinePointerDown(event: React.PointerEvent<HTMLDivElement>) {
    const trackRect = timelineRef.current?.getBoundingClientRect() ?? null;
    timelineRectRef.current = trackRect;
    if (event.pointerType !== "mouse" || event.button !== 0 || !event.isPrimary || precisionSessionRef.current) return;
    cancelPendingMainOpen();
    clearPendingTimelineMouseClick();
    clearTimelineClickSuppression();
    cancelledPrecisionPointerIdRef.current = null;
    const currentSummary = summaryRef.current;
    if (!currentSummary || !trackRect) return;
    const rect = trackRect;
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
    const precisionWindow = precisionTimelineWindow(centerMs, {
      startMs: currentSummary.window_start_ms,
      endMs: currentSummary.window_end_ms,
    });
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
    const target = nextSession.selectedTarget;
    const selectedItem = target?.previewItem ?? null;
    if (!selectedItem) {
      if (target?.kind === "event") {
        setSelectedTimelineEvent(target.event);
      }
      return;
    }
    setPreviewItem(selectedItem);
    openLargeItem(
      selectedItem,
      nextSession.navigationItems.some((item) => item.id === selectedItem.id)
        ? { kind: "local", items: nextSession.navigationItems }
        : { kind: "single" },
      target?.kind === "event" ? target.event : null,
    );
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
    const rect = timelineRef.current?.getBoundingClientRect() ?? null;
    timelineRectRef.current = rect;
    const pendingClick = consumePendingTimelineMouseClick();
    const clientX = pendingClick?.clientX ?? event.clientX;
    const clientY = pendingClick?.clientY ?? event.clientY;
    if (rect && clientY - rect.top >= MAIN_EVENT_ROW_TOP_PX) {
      const clampedEventX = clamp(clientX, rect.left, rect.left + rect.width);
      const bucket = hitTimelineEventBucket(clampedEventX, rect, mainEventBuckets, mainBucketCount);
      if (bucket?.event) void openMainTimelineEvent(bucket.event);
      return;
    }
    const currentSummary = summaryRef.current;
    const eventPreview = selectedEventPreviewFilter(timelineFiltersRef.current);
    if (rect && currentSummary && eventPreview !== null) {
      const snappedItem = selectUpperTimelineScreenshot({
        clientX,
        trackRect: rect,
        windowStartMs: currentSummary.window_start_ms,
        windowEndMs: currentSummary.window_end_ms,
        buckets: mainScreenshotBuckets,
        targetIndex: mainTimelineIndex,
        magnetRadiusPx: EVENT_SCREENSHOT_MAGNET_RADIUS_PX,
      });
      if (snappedItem) {
        setPreviewItem(snappedItem);
        openLargeItem(snappedItem, {
          kind: "remote",
          startMs: currentSummary.window_start_ms,
          endMs: currentSummary.window_end_ms,
          eventPreview,
        });
      }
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
    setSelectedTimelineEvent(null);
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
    setSelectedTimelineEvent(null);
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
  const tracksLatest = !fixedRange && (followLatest || !anchoredWindow);
  const hasNewerHistoryRight = Boolean(
    rangeReady
    && !tracksLatest
    && summary
    && summary.history_end_ms != null
    && windowEndMs != null
    && summary.history_end_ms > windowEndMs,
  );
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
      {hasNewerHistoryRight && (
        <div className="history-newer-banner" role="status">
          <button
            className="history-newer-button"
            type="button"
            onClick={() => applyFixedRange(null)}
          >
            右侧有新记录 · 回到最新
          </button>
        </div>
      )}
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
        <div
          className="history-timeline"
          onPointerEnter={() => {
            timelineRectRef.current = timelineRef.current?.getBoundingClientRect() ?? null;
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
        >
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
            onKeyDown={handleTimelineKeyDown}
          >
            <div className="history-timeline-rail" />
            <TimelineBucketLayer
              screenshotBuckets={mainScreenshotBuckets}
              eventBuckets={mainEventBuckets}
              bucketCount={mainBucketCount}
              windowStartMs={windowStartMs}
              windowEndMs={windowEndMs}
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
                  <span className="history-event-bubble-summary">{nodeTimelineEventDisplayText(hoveredEvent, { privacyMode })}</span>
                  {hoveredEventBucket.count > 1 && (
                    <small>该处共 {hoveredEventBucket.count} 个事件 · 按住上滑精细查看</small>
                  )}
                  {!isTimelineEventExcludedFromScreenshotAssociation(hoveredEvent)
                    ? <small>点击查看截图 / 定位脚本日志</small>
                    : <small>点击查看事件 / 定位脚本日志</small>}
                </div>
              </>
            )}
            {activePreviewItem && !activePrecisionSession && (
              <>
                <span
                  className={`history-active-marker ${activePreviewEventInfo?.isEventPreview ? "is-event-preview" : ""}`.trim()}
                  aria-hidden="true"
                  style={{ "--history-active-left": `${previewPosition}%` } as React.CSSProperties}
                />
                <div
                  className={`history-preview-bubble ${activePreviewEventInfo?.isEventPreview ? "is-event-preview" : ""}`.trim()}
                  style={{ "--history-preview-left": `${previewPosition}%` } as React.CSSProperties}
                >
                  {activeThumbnailUrl ? (
                    <img
                      src={activeThumbnailUrl}
                      alt={`${activePreviewEventInfo?.isEventPreview ? (activePreviewEventInfo.label ? `事件截图 · ${activePreviewEventInfo.label}` : "事件截图") : "时间线截图"} ${formatDateTime(activePreviewItem.captured_at)}`}
                      draggable={false}
                      onError={() => markThumbnailBroken(activePreviewItem, activeThumbnailUrl)}
                    />
                  ) : (
                    <div className="history-preview-loading">{activeThumbnailUrl === null ? "缩略图不可用" : "加载中"}</div>
                  )}
                  {activePreviewEventInfo?.isEventPreview && (
                    <div className="history-preview-event-line">
                      <i className={`history-event-dot ${historyEventClass(activePreviewEventInfo.timelineKind)}`} aria-hidden="true" />
                      <span>{activePreviewEventInfo.label ? `事件截图 · ${activePreviewEventInfo.label}` : "事件截图"}</span>
                    </div>
                  )}
                  <span className="history-preview-time">{formatDateTime(activePreviewItem.captured_at)}</span>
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
                {targetAccessibleLabel(keyboardTarget, representativeEvents)}
              </span>
            )}
          </div>
        </div>
      )}
      {selectedTimelineEvent && (
        <div className="history-event-detail-strip" role="region" aria-label="时间线事件详情">
          <div className="history-event-detail-main">
            <div className="history-event-detail-head tabular-nums">
              <i className={`history-event-dot ${historyEventClass(selectedTimelineEvent.timeline_kind)}`} aria-hidden="true" />
              <strong>{nodeTimelinePointLabel(selectedTimelineEvent)}</strong>
              {formatTimelineEventDailyOccurrence(selectedTimelineEvent) && (
                <span className="history-event-detail-occ">{formatTimelineEventDailyOccurrence(selectedTimelineEvent)}</span>
              )}
              <time className="mono">{formatDateTime(selectedTimelineEvent.created_at)}</time>
            </div>
            <p className="history-event-detail-summary">
              {nodeTimelineEventDisplayText(selectedTimelineEvent, { privacyMode })}
            </p>
          </div>
          <div className="history-event-detail-actions">
            {onLocateScriptTrace && (
              <button
                className="secondary-button history-event-detail-locate-btn"
                type="button"
                onClick={() => handleLocateFromTimeline({
                  targetTs: selectedTimelineEvent.created_at,
                  screenshotName: payloadString(selectedTimelineEvent.payload, "screenshot_name") || null,
                  label: nodeTimelinePointLabel(selectedTimelineEvent),
                })}
              >
                <Crosshair size={13} aria-hidden="true" />
                <span>定位脚本日志</span>
              </button>
            )}
            <button
              className="icon-button history-event-detail-close"
              type="button"
              title="关闭事件详情"
              aria-label="关闭事件详情"
              onClick={() => setSelectedTimelineEvent(null)}
            >
              <X size={15} aria-hidden="true" />
            </button>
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
    <section className="history-panel">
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
      {activePrecisionSession && (
        <PrecisionTimelineOverlay
          session={activePrecisionSession}
          overlayRef={precisionOverlayRef}
          trackRef={precisionTrackRef}
          thumbnailUrl={precisionThumbnailUrl}
          onThumbnailError={markThumbnailBroken}
        />
      )}
      {largeItem && largeItemNavigation && (
        <TimelineScreenshotLightbox
          node={node}
          item={largeItem}
          navigation={largeItemNavigation}
          associatedEvent={largeItemEvent}
          fallbackEvents={representativeEvents}
          privacyMode={privacyMode}
          onLocateScriptTrace={onLocateScriptTrace ? handleLocateFromTimeline : undefined}
          onSelect={(nextItem) => {
            setLargeItemEvent(null);
            setLargeItem(nextItem);
          }}
          onClose={closeLargeItem}
        />
      )}
    </section>
  );
}

function timelineRangeKey(nodeKey: string, query: Omit<ScreenshotHistorySummaryQuery, "bucketCount">): string {
  return JSON.stringify([nodeKey, query.startMs, query.endMs, query.preset]);
}

function exactTimelineWindowKey(nodeKey: string, startMs: number, endMs: number, bucketCount: number): string {
  return JSON.stringify([nodeKey, startMs, endMs, bucketCount]);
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

function targetAccessibleLabel(target: TimelineSelectionTarget, fallbackEvents: readonly NodeTimelineEvent[] = []): string {
  if (target.kind === "screenshot") {
    const info = resolveScreenshotEventInfo(target.item, fallbackEvents);
    const title = info.isEventPreview
      ? info.label ? `事件截图 ${info.label}` : "事件截图"
      : "时间线截图";
    return `${title} ${formatDateTime(target.item.captured_at)}`;
  }
  return [nodeTimelinePointLabel(target.event), formatTimelineEventDailyOccurrence(target.event), formatDateTime(target.event.created_at)].filter(Boolean).join(" ");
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
