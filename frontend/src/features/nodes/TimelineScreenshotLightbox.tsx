import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, Crosshair, X } from "lucide-react";
import { fetchScreenshotHistoryContext, fetchScreenshotHistoryImageObjectUrl } from "../../api";
import type { NodeInfo, NodeTimelineEvent, ScreenshotHistoryContextResponse, ScreenshotHistoryItem } from "../../types";
import { formatDateTime } from "../../utils";
import { maskIpsInText } from "../shared/privacy";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";
import { historyEventClass, resolveScreenshotEventInfo } from "./logic";
import { nodeIdentity } from "./utils";

export type LargeItemNavigation =
  | { kind: "local"; items: ScreenshotHistoryItem[] }
  | { kind: "remote"; startMs: number; endMs: number; eventPreview?: boolean }
  | { kind: "single" };

export function TimelineScreenshotLightbox({
  node,
  item,
  navigation,
  associatedEvent = null,
  fallbackEvents = [],
  privacyMode = false,
  onLocateScriptTrace,
  onSelect,
  onClose,
}: {
  node: NodeInfo;
  item: ScreenshotHistoryItem;
  navigation: LargeItemNavigation;
  associatedEvent?: NodeTimelineEvent | null;
  fallbackEvents?: readonly NodeTimelineEvent[];
  privacyMode?: boolean;
  onLocateScriptTrace?: (target: { targetTs: string; screenshotName?: string | null; label: string }) => void;
  onSelect: (item: ScreenshotHistoryItem) => void;
  onClose: () => void;
}) {
  const { dialog, closeButton } = useLightboxCloseButton(onClose);
  const nodeKey = nodeIdentity(node);
  const nodeRef = useRef(node);
  nodeRef.current = node;
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [context, setContext] = useState<ScreenshotHistoryContextResponse | null>(null);
  const [contextError, setContextError] = useState("");
  const [boundEvent, setBoundEvent] = useState<{ itemId: string; event: NodeTimelineEvent } | null>(
    associatedEvent ? { itemId: item.id, event: associatedEvent } : null,
  );

  useEffect(() => {
    setBoundEvent(associatedEvent ? { itemId: item.id, event: associatedEvent } : null);
  }, [associatedEvent]);

  const currentAssociatedEvent = boundEvent && boundEvent.itemId === item.id ? boundEvent.event : null;
  const displayItem: ScreenshotHistoryItem = context?.item && context.item.id === item.id
    ? {
        ...item,
        ...context.item,
        event: context.item.event !== undefined ? context.item.event : item.event,
      }
    : item;
  const eventInfo = resolveScreenshotEventInfo(displayItem, fallbackEvents, currentAssociatedEvent);
  const eventSummaryText = eventInfo.summary
    ? maskIpsInText(eventInfo.summary, privacyMode)
    : "";
  const dialogLabel = eventInfo.isEventPreview
    ? eventInfo.label ? `事件截图 · ${eventInfo.label}` : "事件截图"
    : "时间线截图";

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

  const handleSelectItem = (target: ScreenshotHistoryItem) => {
    setBoundEvent(null);
    onSelect(target);
  };

  const handleLocate = () => {
    if (!onLocateScriptTrace) return;
    onLocateScriptTrace({
      targetTs: eventInfo.createdAt ?? displayItem.captured_at,
      screenshotName: eventInfo.screenshotName || displayItem.id,
      label: eventInfo.isEventPreview
        ? eventInfo.label || "事件截图"
        : "时间线截图",
    });
  };

  const showDistinctEventTime = Boolean(
    eventInfo.isEventPreview
    && eventInfo.createdAt
    && eventInfo.createdAt !== displayItem.captured_at,
  );

  return createPortal(
    <div
      className="history-lightbox-backdrop"
      onMouseDown={(event) => {
        if (event.target !== event.currentTarget) return;
        event.stopPropagation();
        onClose();
      }}
    >
      <section
        ref={dialog}
        className={`history-lightbox timeline-screenshot-lightbox ${eventInfo.isEventPreview ? "is-event-preview" : ""}`.trim()}
        role="dialog"
        aria-modal="true"
        aria-label={dialogLabel}
        tabIndex={-1}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="history-lightbox-header">
          <div className="history-lightbox-title-group">
            <div className="history-lightbox-title-row">
              <strong>{eventInfo.isEventPreview ? "事件截图" : "时间线截图"}</strong>
              {eventInfo.isEventPreview && (
                <span className="history-lightbox-event-badge">
                  <i className={`history-event-dot ${historyEventClass(eventInfo.timelineKind)}`} aria-hidden="true" />
                  <span>{eventInfo.label || "关联事件"}</span>
                </span>
              )}
            </div>
            {(eventInfo.ruleId || eventSummaryText) && (
              <span
                className="history-lightbox-event-summary"
                title={[eventInfo.ruleId, eventSummaryText].filter(Boolean).join(" · ")}
              >
                {eventInfo.ruleId && <em className="mono">{eventInfo.ruleId}</em>}
                {eventInfo.ruleId && eventSummaryText && <span aria-hidden="true"> · </span>}
                {eventSummaryText}
              </span>
            )}
          </div>
          <div className="history-lightbox-header-actions">
            <div className="history-lightbox-time-meta tabular-nums">
              <time className="mono history-lightbox-capture-time">{formatDateTime(displayItem.captured_at)}</time>
              {showDistinctEventTime && eventInfo.createdAt && (
                <span className="history-lightbox-event-time mono">事件 {formatDateTime(eventInfo.createdAt)}</span>
              )}
            </div>
            {onLocateScriptTrace && (
              <button
                className="secondary-button history-lightbox-trace-btn"
                type="button"
                onClick={handleLocate}
              >
                <Crosshair size={14} aria-hidden="true" />
                <span>定位脚本日志</span>
              </button>
            )}
            <button ref={closeButton} className="icon-button" type="button" title="关闭大图" aria-label="关闭大图" onClick={onClose}><X size={18} /></button>
          </div>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl && !error ? (
            <img src={imageUrl} alt={`${dialogLabel} ${formatDateTime(displayItem.captured_at)}`} onError={() => setError("时间线截图已损坏")} />
          ) : (
            <div className={`history-lightbox-empty ${error ? "error" : ""}`}>{error || "加载中"}</div>
          )}
        </div>
        <div className="history-lightbox-actions">
          <button type="button" disabled={!previousItem} onClick={() => previousItem && handleSelectItem(previousItem)}>
            <ChevronLeft size={16} />上一张
          </button>
          <span>{contextError ? "导航加载失败" : total > 0 && currentIndex >= 0 ? `${currentIndex + 1}/${total}` : navigation.kind === "remote" ? "..." : "仅显示关联截图"}</span>
          <button type="button" disabled={!nextItem} onClick={() => nextItem && handleSelectItem(nextItem)}>
            下一张<ChevronRight size={16} />
          </button>
        </div>
      </section>
    </div>,
    document.body,
  );
}
