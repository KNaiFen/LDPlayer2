import React from "react";
import {
  historyEventClass,
  nodeTimelineEventTitle,
  type TimelineEventVisualBucket,
  type TimelineScreenshotVisualBucket,
} from "./logic";

export const TimelineBucketLayer = React.memo(function TimelineBucketLayer({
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
