import React, { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import {
  fetchStuckPreviewImageObjectUrl,
  fetchStuckPreviewThumbnailObjectUrl,
  fetchStuckPreviews,
} from "../../api";
import type { StuckPreviewEvent, StuckPreviewResponse } from "../../types";
import { formatDateTime } from "../../utils";
import {
  DEFAULT_STUCK_PREVIEW_EVENT_TYPES,
  mergeStuckPreviewResponses,
  STUCK_PREVIEW_EVENT_TYPE_FILTERS,
  STUCK_PREVIEW_RANGE_PRESETS,
  stuckPreviewContextText,
  stuckPreviewDateRangeForPreset,
  stuckPreviewEventType,
  stuckPreviewRangeText,
  type StuckPreviewEventType,
  type StuckPreviewRangePreset,
} from "../stuckPreviews/utils";
import { isDateInputValue, toDateInputValue } from "../shared/date";
import { ModalShell } from "../shared/ui";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";

const STUCK_PREVIEW_PAGE_SIZE = 100;
const STUCK_PREVIEW_THUMBNAIL_BATCH_SIZE = 6;
const STUCK_PREVIEW_THUMBNAIL_BATCH_DELAY_MS = 180;

export function StuckPreviewPanel({
  stuckPreviews,
  loading,
  error,
}: {
  stuckPreviews: StuckPreviewResponse | null;
  loading: boolean;
  error: string;
}) {
  const [open, setOpen] = useState(false);
  const total = stuckPreviews?.total_events ?? 0;
  const previewCount = stuckPreviews?.preview_count ?? 0;
  const nodeCount = stuckPreviews?.node_count ?? stuckPreviews?.nodes.length ?? 0;
  const previewCountText = stuckPreviews?.summary_only ? "打开后加载" : previewCount;
  const statusText = error
    ? "卡死截图摘要加载失败"
    : loading && !stuckPreviews
      ? "加载中..."
      : "";

  return (
    <>
      <section className="stuck-preview-section">
        <div className="section-header">
          <div className="section-heading-stack">
            <span className="section-kicker mono">STUCK CAPTURES</span>
            <h2>卡死截图预览</h2>
          </div>
          <button className="inline-link-button" type="button" onClick={() => setOpen(true)}>
            查看画廊 →
          </button>
        </div>
        <div className="stuck-kpi-strip mono">
          <div className="stuck-kpi-cell">
            <em>今日事件</em>
            <strong>{total}</strong>
          </div>
          <div className="stuck-kpi-cell">
            <em>涉及节点</em>
            <strong>{nodeCount}</strong>
          </div>
          <div className="stuck-kpi-cell">
            <em>可查看图片</em>
            <strong className={stuckPreviews?.summary_only ? "is-placeholder" : undefined}>{previewCountText}</strong>
          </div>
        </div>
        {statusText && (
          <p className={`stuck-preview-status mono ${error ? "error-text" : ""}`.trim()}>{statusText}</p>
        )}
      </section>
      {open && <StuckPreviewModal stuckPreviews={stuckPreviews} onClose={() => setOpen(false)} />}
    </>
  );
}

function StuckPreviewModal({ stuckPreviews, onClose }: { stuckPreviews: StuckPreviewResponse | null; onClose: () => void }) {
  const today = useMemo(() => toDateInputValue(new Date()), []);
  const initialStartDay = stuckPreviews?.start_day ?? today;
  const initialEndDay = stuckPreviews?.end_day ?? initialStartDay;
  const [rangePreset, setRangePreset] = useState<StuckPreviewRangePreset>("today");
  const [customStartDay, setCustomStartDay] = useState(initialStartDay);
  const [customEndDay, setCustomEndDay] = useState(initialEndDay);
  const [rangeData, setRangeData] = useState<StuckPreviewResponse | null>(() => (
    stuckPreviews && !stuckPreviews.summary_only ? stuckPreviews : null
  ));
  const [rangeLoading, setRangeLoading] = useState(false);
  const [rangeLoadingMore, setRangeLoadingMore] = useState(false);
  const [rangeError, setRangeError] = useState("");
  const [selectedPreviewEventTypes, setSelectedPreviewEventTypes] = useState<Set<StuckPreviewEventType>>(
    () => new Set(DEFAULT_STUCK_PREVIEW_EVENT_TYPES),
  );
  const [largeEvent, setLargeEvent] = useState<StuckPreviewEvent | null>(null);
  const rangeRequestSeqRef = useRef(0);
  const activeData = rangeData ?? (stuckPreviews && !stuckPreviews.summary_only ? stuckPreviews : null);
  const nodes = activeData?.nodes ?? [];
  const eventTypeCounts = useMemo(() => {
    const counts = new Map<StuckPreviewEventType, number>();
    for (const node of nodes) {
      for (const event of node.events) {
        const eventType = stuckPreviewEventType(event);
        counts.set(eventType, (counts.get(eventType) ?? 0) + 1);
      }
    }
    return counts;
  }, [nodes]);
  const filteredNodes = useMemo(() => nodes
    .map((node) => {
      const events = node.events.filter((event) => selectedPreviewEventTypes.has(stuckPreviewEventType(event)));
      const previewCount = events.filter((event) => event.image_id).length;
      return { ...node, events, event_count: events.length, preview_count: previewCount };
    })
    .filter((node) => node.events.length > 0), [nodes, selectedPreviewEventTypes]);
  const filteredTotalEvents = filteredNodes.reduce((total, node) => total + node.event_count, 0);
  const filteredPreviewCount = filteredNodes.reduce((total, node) => total + node.preview_count, 0);
  const rangeText = stuckPreviewRangeText(activeData?.start_day ?? activeData?.day ?? today, activeData?.end_day ?? activeData?.day ?? today);
  const previewEventIds = useMemo(
    () => filteredNodes.flatMap((node) => node.events.filter((event) => event.image_id).map((event) => event.id)),
    [filteredNodes],
  );
  const thumbnailRangeKey = activeData ? `${activeData.start_day}/${activeData.end_day}` : "";
  const thumbnailBatchRef = useRef({ rangeKey: thumbnailRangeKey, ids: new Set<string>() });
  const [enabledThumbnailIds, setEnabledThumbnailIds] = useState<Set<string>>(() => new Set());

  useEffect(() => {
    let timer: number | undefined;
    let cursor = 0;
    if (thumbnailBatchRef.current.rangeKey !== thumbnailRangeKey) {
      thumbnailBatchRef.current = { rangeKey: thumbnailRangeKey, ids: new Set() };
      setEnabledThumbnailIds(new Set());
    }
    const batch = thumbnailBatchRef.current;
    const pendingIds = previewEventIds.filter((id) => !batch.ids.has(id));
    const loadNextBatch = () => {
      const nextIds = pendingIds.slice(cursor, cursor + STUCK_PREVIEW_THUMBNAIL_BATCH_SIZE);
      cursor += STUCK_PREVIEW_THUMBNAIL_BATCH_SIZE;
      for (const id of nextIds) batch.ids.add(id);
      setEnabledThumbnailIds(new Set(batch.ids));
      if (cursor < pendingIds.length) {
        timer = window.setTimeout(loadNextBatch, STUCK_PREVIEW_THUMBNAIL_BATCH_DELAY_MS);
      }
    };
    if (pendingIds.length > 0) timer = window.setTimeout(loadNextBatch, 0);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [previewEventIds, thumbnailRangeKey]);

  function loadRange(nextPreset: StuckPreviewRangePreset, startDay: string, endDay: string) {
    setRangePreset(nextPreset);
    setRangeError("");
    if (nextPreset !== "custom") {
      setCustomStartDay(startDay);
      setCustomEndDay(endDay);
    }
    if (!isDateInputValue(startDay) || !isDateInputValue(endDay)) {
      setRangeError("请选择有效日期。");
      return;
    }
    if (startDay > endDay) {
      setRangeError("开始日期不能晚于结束日期。");
      return;
    }
    const requestSeq = rangeRequestSeqRef.current + 1;
    rangeRequestSeqRef.current = requestSeq;
    setRangeLoading(true);
    setRangeLoadingMore(false);
    void fetchStuckPreviews({ startDay, endDay, limit: STUCK_PREVIEW_PAGE_SIZE })
      .then((response) => {
        if (rangeRequestSeqRef.current !== requestSeq) return;
        setRangeData(response);
      })
      .catch((loadError) => {
        if (rangeRequestSeqRef.current !== requestSeq) return;
        setRangeError(loadError instanceof Error ? loadError.message : "卡死截图预览加载失败");
      })
      .finally(() => {
        if (rangeRequestSeqRef.current === requestSeq) setRangeLoading(false);
      });
  }

  function loadMoreStuckPreviewEvents() {
    const currentData = activeData;
    if (!currentData?.has_more || !currentData.next_cursor || rangeLoading || rangeLoadingMore) return;
    const requestSeq = rangeRequestSeqRef.current;
    setRangeError("");
    setRangeLoadingMore(true);
    void fetchStuckPreviews({
      startDay: currentData.start_day,
      endDay: currentData.end_day,
      limit: STUCK_PREVIEW_PAGE_SIZE,
      cursor: currentData.next_cursor,
    })
      .then((response) => {
        if (rangeRequestSeqRef.current !== requestSeq) return;
        setRangeData((current) => mergeStuckPreviewResponses(current ?? currentData, response));
      })
      .catch((loadError) => {
        if (rangeRequestSeqRef.current !== requestSeq) return;
        setRangeError(loadError instanceof Error ? loadError.message : "更多卡死截图预览加载失败");
      })
      .finally(() => {
        if (rangeRequestSeqRef.current === requestSeq) setRangeLoadingMore(false);
      });
  }

  function selectPreset(preset: StuckPreviewRangePreset) {
    if (preset === "custom") {
      setRangePreset("custom");
      setRangeError("");
      return;
    }
    const range = stuckPreviewDateRangeForPreset(preset);
    loadRange(preset, range.startDay, range.endDay);
  }

  function toggleEventType(eventType: StuckPreviewEventType) {
    setSelectedPreviewEventTypes((current) => {
      const next = new Set(current);
      if (next.has(eventType)) {
        next.delete(eventType);
      } else {
        next.add(eventType);
      }
      return next;
    });
  }

  useEffect(() => {
    if (!stuckPreviews || stuckPreviews.summary_only) {
      loadRange("today", initialStartDay, initialEndDay);
    }
  }, []);

  return (
    <>
      <ModalShell className="stuck-preview-modal" onClose={onClose}>
        <div className="modal-header">
          <div>
            <h2>卡死截图预览</h2>
            <p className="mono">{rangeText} · {filteredTotalEvents} 例事件 · {filteredPreviewCount} 张事件截图</p>
          </div>
          <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}><X size={16} /></button>
        </div>
        <div className="stuck-preview-range-controls">
          <div className="stuck-preview-range-tabs" role="group" aria-label="卡死截图时间范围">
            {STUCK_PREVIEW_RANGE_PRESETS.map((preset) => (
              <button
                className={rangePreset === preset.value ? "active" : ""}
                type="button"
                key={preset.value}
                onClick={() => selectPreset(preset.value)}
              >
                {preset.label}
              </button>
            ))}
          </div>
          {rangePreset === "custom" && (
            <div className="stuck-preview-custom-range">
              <label>
                <span>开始</span>
                <input type="date" value={customStartDay} onChange={(event) => setCustomStartDay(event.target.value)} />
              </label>
              <label>
                <span>结束</span>
                <input type="date" value={customEndDay} onChange={(event) => setCustomEndDay(event.target.value)} />
              </label>
              <button className="secondary-button compact-button" type="button" onClick={() => loadRange("custom", customStartDay, customEndDay)}>
                应用
              </button>
            </div>
          )}
          <span className={`stuck-preview-range-status ${rangeError ? "error" : ""}`}>{rangeError}</span>
        </div>
        <div className="stuck-preview-event-filter" role="group" aria-label="卡死预览事件类型">
          {STUCK_PREVIEW_EVENT_TYPE_FILTERS.map((filter) => (
            <button
              className={selectedPreviewEventTypes.has(filter.value) ? "active" : ""}
              type="button"
              key={filter.value}
              onClick={() => toggleEventType(filter.value)}
            >
              <span>{filter.label}</span>
              <em>{eventTypeCounts.get(filter.value) ?? 0}</em>
            </button>
          ))}
        </div>
        <div className="stuck-preview-content">
          {rangeLoading ? (
            <div className="stuck-preview-loading" role="status">正在加载事件列表...</div>
          ) : (
            <div className="stuck-preview-node-list">
              {filteredNodes.map((node) => (
                <article className="stuck-preview-node-card" key={node.node_key}>
                  <div className="stuck-preview-node-header">
                    <div>
                      <strong>{node.name || node.node_key}</strong>
                      <span className="mono">{node.node_key}</span>
                    </div>
                    <em className="mono">{node.event_count} 例 · {node.preview_count} 张图</em>
                  </div>
                  <div className="stuck-preview-grid">
                    {node.events.map((event) => (
                      <StuckPreviewTile
                        event={event}
                        key={event.id}
                        onOpen={() => event.image_id && setLargeEvent(event)}
                        shouldLoadThumbnail={thumbnailBatchRef.current.rangeKey === thumbnailRangeKey && enabledThumbnailIds.has(event.id)}
                      />
                    ))}
                  </div>
                </article>
              ))}
              {filteredNodes.length === 0 && <p className="muted-text">{rangeText} 暂无符合筛选条件的事件。</p>}
              {activeData?.has_more && (
                <div className="stuck-preview-load-more">
                  <button className="secondary-button" type="button" onClick={loadMoreStuckPreviewEvents} disabled={rangeLoadingMore}>
                    {rangeLoadingMore ? "正在加载更多..." : "加载更多事件"}
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      </ModalShell>
      {largeEvent && <StuckPreviewLightbox event={largeEvent} onClose={() => setLargeEvent(null)} />}
    </>
  );
}

function StuckPreviewTile({
  event,
  onOpen,
  shouldLoadThumbnail,
}: {
  event: StuckPreviewEvent;
  onOpen: () => void;
  shouldLoadThumbnail: boolean;
}) {
  const [thumbnailUrl, setThumbnailUrl] = useState<string | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setThumbnailUrl(null);
    setError("");
    if (!event.image_id) {
      setError("暂无事件截图");
      return () => {
        cancelled = true;
      };
    }
    if (!shouldLoadThumbnail) {
      return () => {
        cancelled = true;
      };
    }
    void fetchStuckPreviewThumbnailObjectUrl(event)
      .then((url) => {
        if (cancelled) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setThumbnailUrl(url);
        if (!url) setError("事件截图不存在");
      })
      .catch((loadError) => {
        if (!cancelled) setError(loadError instanceof Error ? loadError.message : "事件截图加载失败");
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [event, shouldLoadThumbnail]);

  return (
    <button className="stuck-preview-tile" type="button" onClick={onOpen} disabled={!event.image_id}>
      <div className="stuck-preview-thumb">
        {thumbnailUrl ? (
          <img src={thumbnailUrl} alt={`${event.node_key} 卡死截图 ${formatDateTime(event.created_at)}`} />
        ) : (
          <span>{error || (shouldLoadThumbnail ? "加载中" : "等待加载")}</span>
        )}
      </div>
      <div className="stuck-preview-caption">
        <strong className="mono">{event.node_key} · {formatDateTime(event.created_at)}</strong>
        <span>{stuckPreviewContextText(event)}</span>
      </div>
    </button>
  );
}

function StuckPreviewLightbox({ event, onClose }: { event: StuckPreviewEvent; onClose: () => void }) {
  const closeButton = useLightboxCloseButton();
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setImageUrl(null);
    setError("");
    void fetchStuckPreviewImageObjectUrl(event)
      .then((url) => {
        if (cancelled) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setImageUrl(url);
        if (!url) setError("事件截图不存在");
      })
      .catch((loadError) => {
        if (!cancelled) setError(loadError instanceof Error ? loadError.message : "事件截图加载失败");
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [event]);

  return createPortal(
    <div className="history-lightbox-backdrop" onMouseDown={onClose}>
      <section className="history-lightbox stuck-preview-lightbox" role="dialog" aria-modal="true" aria-label="卡死截图" onMouseDown={(event) => event.stopPropagation()}>
        <div className="history-lightbox-header">
          <div>
            <strong>{event.node_key} 卡死截图</strong>
            <span className="mono">{formatDateTime(event.created_at)} · {stuckPreviewContextText(event)}</span>
          </div>
          <button ref={closeButton} className="icon-button" type="button" title="关闭大图" aria-label="关闭大图" onClick={onClose}><X size={16} /></button>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl ? (
            <img src={imageUrl} alt={`${event.node_key} 卡死事件完整截图`} />
          ) : (
            <div className={`history-lightbox-empty ${error ? "error" : ""}`}>{error || "加载中"}</div>
          )}
        </div>
      </section>
    </div>,
    document.body,
  );
}
