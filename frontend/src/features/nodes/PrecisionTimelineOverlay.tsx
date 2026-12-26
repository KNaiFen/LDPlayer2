import React, { useMemo } from "react";
import { createPortal } from "react-dom";
import type { NodeTimelineEvent, ScreenshotHistoryItem } from "../../types";
import { formatDateTime } from "../../utils";
import {
  aggregateScreenshotHistoryItems,
  aggregateTimelineEvents,
  formatTimelineEventDailyOccurrence,
  formatTimelineTick,
  historyEventClass,
  nodeTimelinePointLabel,
  resolveScreenshotEventInfo,
  timelineBucketCountForWidth,
  type TimelineSelectionTarget,
} from "./logic";
import { TimelineBucketLayer } from "./TimelineBucketLayer";

export type PrecisionTimelineOverlayState = {
  loading: boolean;
  loadError: string;
  startMs: number;
  endMs: number;
  overlayLeft: number;
  overlayTop: number;
  overlayWidth: number;
  overlayTrackWidth: number;
  visibleItems: ScreenshotHistoryItem[];
  visibleEvents: NodeTimelineEvent[];
  cursorMs: number;
  selectedTarget: TimelineSelectionTarget | null;
};

export function PrecisionTimelineOverlay({
  session,
  overlayRef,
  trackRef,
  thumbnailUrl,
  onThumbnailError,
}: {
  session: PrecisionTimelineOverlayState;
  overlayRef: React.RefObject<HTMLDivElement | null>;
  trackRef: React.RefObject<HTMLDivElement | null>;
  thumbnailUrl: string | null | undefined;
  onThumbnailError: (item: ScreenshotHistoryItem, url: string) => void;
}) {
  const { loading, selectedTarget: precisionSelection } = session;
  const precisionSelectionItem = precisionSelection?.previewItem ?? null;
  const { overlayTrackWidth, startMs, endMs, visibleItems, visibleEvents } = session;
  const precisionBucketCount = timelineBucketCountForWidth(overlayTrackWidth);
  const precisionScreenshotBuckets = useMemo(
    () => aggregateScreenshotHistoryItems(visibleItems, startMs, endMs, precisionBucketCount),
    [visibleItems, startMs, endMs, precisionBucketCount],
  );
  const precisionEventBuckets = useMemo(
    () => aggregateTimelineEvents(visibleEvents, startMs, endMs, precisionBucketCount),
    [visibleEvents, startMs, endMs, precisionBucketCount],
  );
  const selectedScreenshotEventInfo = useMemo(
    () => precisionSelection?.kind === "screenshot"
      ? resolveScreenshotEventInfo(precisionSelection.item, visibleEvents)
      : null,
    [precisionSelection, visibleEvents],
  );

  function positionAtTime(timeMs: number) {
    return Math.min(100, Math.max(0, ((timeMs - startMs) / Math.max(1, endMs - startMs)) * 100));
  }

  return createPortal(
    <div
      ref={overlayRef}
      className="history-precision-overlay"
      aria-hidden="true"
      data-loading={loading ? "true" : "false"}
      style={{
        left: `${session.overlayLeft}px`,
        top: `${session.overlayTop}px`,
        width: `${session.overlayWidth}px`,
      }}
    >
      <div className="history-precision-header">
        <strong>精细时间线</strong>
        <span className="history-precision-range">
          {formatTimelineTick(session.startMs)} 至 {formatTimelineTick(session.endMs)}
        </span>
      </div>
      {loading ? (
        <div className="history-precision-loading">正在加载精确节点...</div>
      ) : session.loadError ? (
        <div className="history-precision-loading error">精细时间线加载失败</div>
      ) : precisionSelection ? (
        <div className="history-precision-preview">
          {precisionSelectionItem ? (
            thumbnailUrl ? (
              <img src={thumbnailUrl} alt="" onError={() => onThumbnailError(precisionSelectionItem, thumbnailUrl)} />
            ) : (
              <div className="history-precision-preview-loading">{thumbnailUrl === null ? "缩略图不可用" : "加载中"}</div>
            )
          ) : (
            <div className="history-precision-preview-loading">无关联截图</div>
          )}
          <div className="history-precision-preview-copy">
            <strong>
              {precisionSelection.kind === "screenshot" ? (
                selectedScreenshotEventInfo?.isEventPreview ? (
                  <span className="history-precision-event-heading">
                    <i className={`history-event-dot ${historyEventClass(selectedScreenshotEventInfo.timelineKind)}`} aria-hidden="true" />
                    <span>{selectedScreenshotEventInfo.label ? `事件截图 · ${selectedScreenshotEventInfo.label}` : "事件截图"}</span>
                  </span>
                ) : (
                  "时间线截图"
                )
              ) : (
                nodeTimelinePointLabel(precisionSelection.event)
              )}
            </strong>
            <span>
              {formatDateTime(
                precisionSelection.kind === "screenshot"
                  ? precisionSelection.item.captured_at
                  : precisionSelection.event.created_at,
              )}
            </span>
            {precisionSelection.kind === "screenshot" && selectedScreenshotEventInfo?.summary && (
              <span className="history-precision-event-summary">{selectedScreenshotEventInfo.summary}</span>
            )}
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
      <div className="history-precision-track" ref={trackRef}>
        <div className="history-precision-rail" />
        <TimelineBucketLayer
          screenshotBuckets={precisionScreenshotBuckets}
          eventBuckets={precisionEventBuckets}
          bucketCount={precisionBucketCount}
          windowStartMs={startMs}
          windowEndMs={endMs}
          precision
        />
        {precisionSelection && (
          <span
            className={`history-active-marker ${precisionSelection.kind === "event" ? "event" : ""}`}
            style={{
              "--history-active-left": `${positionAtTime(precisionSelection.timeMs)}%`,
            } as React.CSSProperties}
          />
        )}
        <div
          className="history-precision-cursor"
          style={{ "--history-precision-cursor-left": `${positionAtTime(session.cursorMs)}%` } as React.CSSProperties}
        />
      </div>
      <div className="history-precision-status">
        <span>
          {loading
            ? "加载精确节点"
            : session.visibleItems.length === 0
              ? "此时段无截图"
              : `截图 ${session.visibleItems.length} · 事件 ${session.visibleEvents.length}`}
        </span>
        <span>{formatDateTime(new Date(session.cursorMs).toISOString())}</span>
      </div>
    </div>,
    document.body,
  );
}
