import React from "react";
import {
  historyEventClass,
  nodeTimelineEventTitle,
  screenshotHistoryPosition,
  type TimelineEventVisualBucket,
  type TimelineScreenshotVisualBucket,
} from "./logic";

export const TimelineBucketLayer = React.memo(function TimelineBucketLayer({
  screenshotBuckets,
  eventBuckets,
  bucketCount,
  windowStartMs,
  windowEndMs,
  precision = false,
}: {
  screenshotBuckets: TimelineScreenshotVisualBucket[];
  eventBuckets: TimelineEventVisualBucket[];
  bucketCount: number;
  windowStartMs?: number;
  windowEndMs?: number;
  precision?: boolean;
}) {
  const visibleScreenshotBuckets = screenshotBuckets.filter((bucket) => bucket.regularCount + bucket.eventPreviewCount > 0);
  const visibleEventBuckets = eventBuckets.filter((bucket) => bucket.count > 0 && bucket.event);
  const maxScreenshotCount = Math.max(1, ...visibleScreenshotBuckets.map((bucket) => bucket.regularCount + bucket.eventPreviewCount));
  const maxEventCount = Math.max(1, ...visibleEventBuckets.map((bucket) => bucket.count));
  const safeBucketCount = Math.max(1, bucketCount);
  const bucketWidth = `${100 / safeBucketCount}%`;
  const hasWindowBounds = windowStartMs !== undefined && windowEndMs !== undefined && windowEndMs > windowStartMs;

  return (
    <div className={precision ? "history-precision-buckets" : "history-timeline-buckets"} aria-hidden="true">
      {visibleScreenshotBuckets.map((bucket) => {
        const total = bucket.regularCount + bucket.eventPreviewCount;
        const density = Math.log1p(total) / Math.log1p(maxScreenshotCount);
        const eventOnly = bucket.regularCount === 0 && bucket.eventPreviewCount > 0;
        const mixed = bucket.regularCount > 0 && bucket.eventPreviewCount > 0;
        const bucketCenterPct = ((bucket.index + 0.5) / safeBucketCount) * 100;
        const eventShotLeftPct = hasWindowBounds && bucket.eventItem
          ? screenshotHistoryPosition(bucket.eventItem, windowStartMs, windowEndMs)
          : bucketCenterPct;
        return (
          <React.Fragment key={`screenshot:${bucket.index}`}>
            <span
              className={`history-density-bucket ${total === 1 ? "single" : "dense"} ${eventOnly ? "event-only" : ""} ${mixed ? "mixed" : ""}`}
              data-history-bucket-kind="regular"
              data-history-count={total}
              style={{
                "--history-bucket-left": `${bucketCenterPct}%`,
                "--history-bucket-width": bucketWidth,
                "--history-bucket-density": density,
              } as React.CSSProperties}
            />
            {bucket.eventPreviewCount > 0 && (
              <span
                className="history-event-screenshot-mark"
                data-history-bucket-kind="event-screenshot"
                data-history-count={bucket.eventPreviewCount}
                style={{
                  "--history-event-shot-left": `${eventShotLeftPct}%`,
                } as React.CSSProperties}
              />
            )}
          </React.Fragment>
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
            "--history-event-left": `${((bucket.index + 0.5) / safeBucketCount) * 100}%`,
            "--history-bucket-width": bucketWidth,
            "--history-event-density": Math.log1p(bucket.count) / Math.log1p(maxEventCount),
          } as React.CSSProperties}
        />
      ))}
    </div>
  );
});
