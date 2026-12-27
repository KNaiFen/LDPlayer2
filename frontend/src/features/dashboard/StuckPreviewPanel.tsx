import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FileText, X } from "lucide-react";
import {
  fetchStuckPreviewImageObjectUrl,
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
import { ScriptTracePanel } from "../shared/ScriptTracePanel";
import { formatSnapshotCategoryLabel } from "../shared/scriptTraceLogic";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";
import { useStuckPreviewThumbnails } from "../stuckPreviews/useStuckPreviewThumbnails";
import { useDashboardHistoryPages } from "./useDashboardHistoryPages";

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
  const hasData = stuckPreviews !== null;
  const total = hasData ? stuckPreviews.total_events : "—";
  const previewCount = hasData ? stuckPreviews.preview_count : "—";
  const nodeCount = hasData ? (stuckPreviews.node_count ?? stuckPreviews.nodes.length) : "—";
  const previewCountText = hasData && stuckPreviews.summary_only ? "打开后加载" : previewCount;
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
  const today = toDateInputValue(new Date());
  const initialStartDay = stuckPreviews?.start_day ?? today;
  const initialEndDay = stuckPreviews?.end_day ?? initialStartDay;
  const [rangePreset, setRangePreset] = useState<StuckPreviewRangePreset>("today");
  const [customStartDay, setCustomStartDay] = useState(initialStartDay);
  const [customEndDay, setCustomEndDay] = useState(initialEndDay);
  const [{ startDay, endDay }, setRange] = useState({ startDay: initialStartDay, endDay: initialEndDay });
  const [rangeError, setRangeError] = useState("");
  const [nodeKey, setNodeKey] = useState("");
  const [eventTypes, setEventTypes] = useState(() => new Set(DEFAULT_STUCK_PREVIEW_EVENT_TYPES));
  const [largeEvent, setLargeEvent] = useState<StuckPreviewEvent | null>(null);
  const [traceContext, setTraceContext] = useState<{ event: StuckPreviewEvent; nodeName: string } | null>(null);
  const [thumbnailRoot, setThumbnailRoot] = useState<HTMLDivElement | null>(null);
  const observeThumbnail = useStuckPreviewThumbnails(thumbnailRoot);
  const { data, loading, error, canLoadMore, start, loadMore } = useDashboardHistoryPages(mergeStuckPreviewResponses);
  const [stats, setStats] = useState<{
    startDay: string;
    endDay: string;
    nodeKey: string;
    nodes: StuckPreviewResponse["available_nodes"];
    counts: StuckPreviewResponse["event_type_counts"];
  } | null>(null);

  useLayoutEffect(() => {
    start(eventTypes.size ? async (cursor, limit, signal) => {
      const page = await fetchStuckPreviews({ startDay, endDay, nodeKey, eventTypes: [...eventTypes], cursor, limit }, signal);
      if (!cursor && !signal.aborted) {
        setStats({ startDay, endDay, nodeKey, nodes: page.available_nodes, counts: page.event_type_counts });
      }
      return page;
    } : null);
  }, [endDay, eventTypes, nodeKey, start, startDay]);

  const currentStats = stats?.startDay === startDay && stats.endDay === endDay ? stats : null;
  const availableNodes = currentStats?.nodes ?? [];
  const eventTypeCounts = useMemo(() => {
    if (currentStats?.nodeKey === nodeKey && currentStats.counts) return currentStats.counts;
    const counts = { stuck: 0, timeout: 0, stop_success: 0, policy_stop: 0, other: 0 };
    for (const node of data?.nodes ?? []) {
      for (const event of node.events) counts[stuckPreviewEventType(event)]++;
    }
    return counts;
  }, [currentStats, data, nodeKey]);
  const loaded = data?.nodes.reduce((total, node) => total + node.event_count, 0) ?? 0;
  const rangeText = stuckPreviewRangeText(startDay, endDay);
  const countText = `已加载 ${loaded.toLocaleString()} / 共 ${data?.total_events.toLocaleString() ?? (eventTypes.size ? "—" : "0")} 例`;
  const status = error || (loading ? "补全中…" : canLoadMore ? "已暂停自动补全，可筛选或继续加载。" : "");

  function loadRange(nextStart: string, nextEnd: string) {
    if (!isDateInputValue(nextStart) || !isDateInputValue(nextEnd)) {
      setRangeError("请选择有效日期。");
      return;
    }
    if (nextStart > nextEnd) {
      setRangeError("开始日期不能晚于结束日期。");
      return;
    }
    setRangeError("");
    setRange({ startDay: nextStart, endDay: nextEnd });
  }

  function selectPreset(preset: StuckPreviewRangePreset) {
    setRangePreset(preset);
    setRangeError("");
    if (preset === "custom") {
      setCustomStartDay(startDay);
      setCustomEndDay(endDay);
      return;
    }
    const range = stuckPreviewDateRangeForPreset(preset);
    loadRange(range.startDay, range.endDay);
  }

  function toggleEventType(eventType: StuckPreviewEventType) {
    setEventTypes((current) => {
      const next = new Set(current);
      if (next.has(eventType)) next.delete(eventType);
      else next.add(eventType);
      return next;
    });
  }

  return (
    <>
      <ModalShell className="stuck-preview-modal" onClose={onClose}>
        <div className="modal-header">
          <div>
            <h2>卡死截图预览</h2>
            <p className="mono">{rangeText} · {countText} · {data?.preview_count ?? 0} 张事件截图</p>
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
              <button className="secondary-button compact-button" type="button" onClick={() => loadRange(customStartDay, customEndDay)}>
                应用
              </button>
            </div>
          )}
          <span className={`stuck-preview-range-status ${rangeError || error ? "error" : ""}`} role="status">
            {rangeError || (status && `${countText} · ${status}`)}
          </span>
        </div>
        <div className="stuck-preview-event-filter" role="group" aria-label="卡死预览事件类型">
          {STUCK_PREVIEW_EVENT_TYPE_FILTERS.map((filter) => (
            <button
              className={eventTypes.has(filter.value) ? "active" : ""}
              aria-pressed={eventTypes.has(filter.value)}
              type="button"
              key={filter.value}
              onClick={() => toggleEventType(filter.value)}
            >
              <span>{filter.label}</span>
              <em>{eventTypeCounts[filter.value].toLocaleString()}</em>
            </button>
          ))}
          <select aria-label="按节点筛选" value={nodeKey} onChange={(event) => setNodeKey(event.target.value)}>
            <option value="">全部节点</option>
            {nodeKey && !availableNodes.some((node) => node.node_key === nodeKey) && <option value={nodeKey}>{nodeKey}</option>}
            {availableNodes.map((node) => (
              <option key={node.node_key} value={node.node_key}>
                {node.name} ({node.node_key}) · {node.event_count.toLocaleString()} 例
              </option>
            ))}
          </select>
        </div>
        <div className="stuck-preview-content">
          <div className="stuck-preview-node-list" ref={setThumbnailRoot}>
            {loading && !data && <div className="stuck-preview-loading">正在加载事件列表…</div>}
            {data?.nodes.map((node) => (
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
                      onOpenTrace={(target) => setTraceContext({ event: target, nodeName: node.name || node.node_key })}
                      observeThumbnail={observeThumbnail}
                    />
                  ))}
                </div>
              </article>
            ))}
            {!loading && !error && loaded === 0 && <div className="runtime-dashboard-empty">{rangeText} 暂无符合筛选条件的事件。</div>}
            {canLoadMore && !loading && (
              <div className="stuck-preview-load-more">
                <button className="secondary-button" type="button" onClick={loadMore}>
                  {error ? "重试加载更多" : "继续加载下一批（+1,000）"}
                </button>
              </div>
            )}
          </div>
        </div>
      </ModalShell>
      {largeEvent && (
        <StuckPreviewLightbox
          event={largeEvent}
          onClose={() => setLargeEvent(null)}
          onOpenTrace={(target) => {
            const matchedNode = data?.nodes.find((node) => node.node_key === target.node_key);
            setTraceContext({ event: target, nodeName: matchedNode?.name || target.node_key });
          }}
        />
      )}
      {traceContext && traceContext.event.trace_snapshot_id && (
        <StuckPreviewTraceModal
          event={traceContext.event}
          nodeName={traceContext.nodeName}
          onClose={() => setTraceContext(null)}
        />
      )}
    </>
  );
}

function traceCategorySquareTone(category?: "abnormal" | "completed" | null): "orange" | "green" | "gray" {
  if (category === "completed") return "green";
  if (category === "abnormal") return "orange";
  return "gray";
}

function StuckPreviewTile({
  event, onOpen, onOpenTrace, observeThumbnail,
}: {
  event: StuckPreviewEvent;
  onOpen: () => void;
  onOpenTrace: (event: StuckPreviewEvent) => void;
  observeThumbnail: ReturnType<typeof useStuckPreviewThumbnails>;
}) {
  const tileRef = useRef<HTMLButtonElement>(null);
  const [thumbnail, setThumbnail] = useState<{ url: string | null; error?: string } | null>(null);

  useLayoutEffect(() => {
    const element = tileRef.current;
    if (element && event.image_id && observeThumbnail) {
      return observeThumbnail(element, event, setThumbnail);
    }
  }, [event, observeThumbnail]);

  return (
    <article className={`stuck-preview-tile ${!event.image_id ? "is-disabled" : ""}`.trim()}>
      <button ref={tileRef} className="stuck-preview-tile-open" type="button" onClick={onOpen} disabled={!event.image_id}>
        <div className="stuck-preview-thumb">
          {thumbnail?.url ? (
            <img src={thumbnail.url} alt={`${event.node_key} 卡死截图 ${formatDateTime(event.created_at)}`} onError={() => {
              setThumbnail({ url: null, error: "事件缩略图已损坏" });
            }} />
          ) : (
            <span>{thumbnail?.error ?? (thumbnail ? "加载中" : event.image_id ? "等待加载" : "暂无事件截图")}</span>
          )}
        </div>
        <div className="stuck-preview-caption">
          <strong className="mono">{event.node_key} · {formatDateTime(event.created_at)}</strong>
          <span>{stuckPreviewContextText(event)}</span>
        </div>
      </button>
      {event.trace_snapshot_id && (
        <div className="stuck-preview-tile-footer">
          <span className="stuck-preview-trace-tag">
            <span className={`sq ${traceCategorySquareTone(event.trace_category)}`} aria-hidden="true" />
            <span>{event.trace_category ? formatSnapshotCategoryLabel(event.trace_category) : "脚本留档"}</span>
          </span>
          <button
            className="ghost-button stuck-preview-trace-btn"
            type="button"
            onClick={(clickEvent) => {
              clickEvent.stopPropagation();
              onOpenTrace(event);
            }}
          >
            <FileText size={13} aria-hidden="true" />
            <span>查看日志</span>
          </button>
        </div>
      )}
    </article>
  );
}

function StuckPreviewLightbox({
  event,
  onClose,
  onOpenTrace,
}: {
  event: StuckPreviewEvent;
  onClose: () => void;
  onOpenTrace?: (event: StuckPreviewEvent) => void;
}) {
  const { dialog, closeButton } = useLightboxCloseButton(onClose);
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
      <section ref={dialog} className="history-lightbox stuck-preview-lightbox" role="dialog" aria-modal="true" aria-label="卡死截图" tabIndex={-1} onMouseDown={(event) => event.stopPropagation()}>
        <div className="history-lightbox-header">
          <div>
            <strong>{event.node_key} 卡死截图</strong>
            <span className="mono">{formatDateTime(event.created_at)} · {stuckPreviewContextText(event)}</span>
          </div>
          <div className="history-lightbox-header-actions">
            {event.trace_snapshot_id && onOpenTrace && (
              <button
                className="secondary-button stuck-preview-lightbox-trace-btn"
                type="button"
                onClick={() => onOpenTrace(event)}
              >
                <FileText size={14} aria-hidden="true" />
                <span>查看日志</span>
              </button>
            )}
            <button ref={closeButton} className="icon-button" type="button" title="关闭大图" aria-label="关闭大图" onClick={onClose}><X size={16} /></button>
          </div>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl && !error ? (
            <img src={imageUrl} alt={`${event.node_key} 卡死事件完整截图`} onError={() => setError("事件截图已损坏")} />
          ) : (
            <div className={`history-lightbox-empty ${error ? "error" : ""}`}>{error || "加载中"}</div>
          )}
        </div>
      </section>
    </div>,
    document.body,
  );
}

function StuckPreviewTraceModal({
  event,
  nodeName,
  onClose,
}: {
  event: StuckPreviewEvent;
  nodeName: string;
  onClose: () => void;
}) {
  const anchorNonceRef = useRef<{ eventId: string; nonce: number }>({ eventId: "", nonce: 0 });
  const anchorRequest = useMemo(() => {
    if (anchorNonceRef.current.eventId !== event.id) {
      anchorNonceRef.current = { eventId: event.id, nonce: anchorNonceRef.current.nonce + 1 };
    }
    return {
      targetTs: event.created_at,
      screenshotName: event.screenshot_name ?? null,
      label: event.matched_rule_id || event.label,
      nonce: anchorNonceRef.current.nonce,
    };
  }, [event.created_at, event.id, event.label, event.matched_rule_id, event.screenshot_name]);

  if (!event.trace_snapshot_id) return null;
  return createPortal(
    <ModalShell
      className="script-trace-modal"
      backdropClassName="script-trace-modal-backdrop"
      onClose={onClose}
    >
      <div className="modal-header script-trace-modal-header">
        <div>
          <h2 data-modal-focus tabIndex={-1}>{nodeName || event.node_key} · 脚本执行日志</h2>
          <p className="script-trace-modal-meta mono tabular-nums">
            <span>{formatDateTime(event.created_at)}</span>
            <span aria-hidden="true">·</span>
            <span>{event.matched_rule_id || event.label}</span>
            {event.trace_category && (
              <>
                <span aria-hidden="true">·</span>
                <span className="script-trace-cat-tag">
                  <span className={`sq ${traceCategorySquareTone(event.trace_category)}`} aria-hidden="true" />
                  <span>{formatSnapshotCategoryLabel(event.trace_category)}</span>
                </span>
              </>
            )}
          </p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}>
          <X size={16} />
        </button>
      </div>
      <ScriptTracePanel
        coreId={event.core_id}
        nodeId={event.node_id}
        lockedSnapshotId={event.trace_snapshot_id}
        hideLockedMeta
        variant="modal"
        anchorRequest={anchorRequest}
      />
    </ModalShell>,
    document.body,
  );
}
