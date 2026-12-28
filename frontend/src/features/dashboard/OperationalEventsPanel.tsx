import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { fetchDashboardEvents } from "../../api";
import type { OperationalEvent, OperationalEventsResponse } from "../../types";
import { formatDateTime } from "../../utils";
import { operationalEventDisplayText } from "../events/formatters";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { ModalShell } from "../shared/ui";
import { useDashboardHistoryPages } from "./useDashboardHistoryPages";

function mergeEventPages(current: OperationalEventsResponse, page: OperationalEventsResponse): OperationalEventsResponse {
  return { ...page, events: [...current.events, ...page.events] };
}

export function OperationalEventsPanel({
  events,
  privacyMode = false,
}: {
  events: OperationalEvent[];
  privacyMode?: boolean;
}) {
  const [expandedEventsOpen, setExpandedEventsOpen] = useState(false);
  const visible = events.filter((event) =>
    event.category !== "preview" || !["error", "recovered"].includes(event.action));
  const recentEvents = visible.slice(0, 6);

  return (
    <>
      <div className="pulse-events-section">
        <div className="section-header">
          <div className="section-title-row">
            <h2>最近事件</h2>
            <span className="section-count mono">{visible.length}</span>
          </div>
          <button className="inline-link-button" type="button" onClick={() => setExpandedEventsOpen(true)}>
            历史 →
          </button>
        </div>

        <div className="pulse-events-list">
          {recentEvents.length > 0 ? recentEvents.map((event) => {
            const squareTone = event.severity === "critical"
              ? "orange"
              : event.severity === "warning"
                ? "yellow"
                : "gray";
            return (
              <div className={`pulse-event-item ${event.severity}`.trim()} key={event.id}>
                <span className={`sq ${squareTone}`} aria-hidden="true" />
                <div className="pulse-event-copy">
                  <em className="mono">{formatDateTime(event.created_at)}</em>
                  <span>{operationalEventDisplayText(event, { privacyMode })}</span>
                </div>
              </div>
            );
          }) : (
            <span className="section-empty-caption">暂无运维事件</span>
          )}
        </div>
      </div>

      {expandedEventsOpen && (
        <OperationalEventsModal
          privacyMode={privacyMode}
          onClose={() => setExpandedEventsOpen(false)}
        />
      )}
    </>
  );
}

function OperationalEventsModal({
  privacyMode = false,
  onClose,
}: {
  privacyMode?: boolean;
  onClose: () => void;
}) {
  const [eventRangeStart, setEventRangeStart] = useState("");
  const [eventRangeEnd, setEventRangeEnd] = useState("");
  const [eventRangeError, setEventRangeError] = useState("");
  const { data, loading, error, canLoadMore, start, loadMore } = useDashboardHistoryPages(mergeEventPages);
  const modalEvents = data?.events ?? [];

  function loadEventHistory(startValue = eventRangeStart, endValue = eventRangeEnd) {
    const startMs = datetimeLocalInputToMs(startValue);
    const endMs = datetimeLocalInputToMs(endValue);
    if (startValue && startMs === null) {
      setEventRangeError("开始时间格式不正确。");
      return;
    }
    if (endValue && endMs === null) {
      setEventRangeError("结束时间格式不正确。");
      return;
    }
    if (startMs !== null && endMs !== null && startMs > endMs) {
      setEventRangeError("开始时间不能晚于结束时间。");
      return;
    }
    setEventRangeError("");
    const startAt = startMs === null ? undefined : new Date(startMs).toISOString();
    const endAt = endMs === null ? undefined : new Date(endMs).toISOString();
    start((cursor, limit, signal) => fetchDashboardEvents({ cursor, limit, startAt, endAt }, signal));
  }

  function resetToRecentWeek() {
    const nextStart = toDatetimeLocalInputValue(Date.now() - 7 * 24 * 60 * 60 * 1000);
    setEventRangeStart(nextStart);
    setEventRangeEnd("");
    void loadEventHistory(nextStart, "");
  }

  useEffect(() => {
    void loadEventHistory();
  }, []);

  return (
    <ModalShell className="small operations-events-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>最近事件历史</h2>
          <p className="mono" role="status">
            已加载 {modalEvents.length.toLocaleString()} / 共 {data?.total_count.toLocaleString() ?? "—"} 条
            {loading && " · 补全中…"}
          </p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onClose}><X size={16} /></button>
      </div>
      <form
        className="event-filter-bar"
        onSubmit={(event) => {
          event.preventDefault();
          void loadEventHistory();
        }}
      >
        <div className="event-filter-grid">
          <label>
            <span>开始时间</span>
            <input
              type="datetime-local"
              value={eventRangeStart}
              onChange={(event) => setEventRangeStart(event.target.value)}
            />
          </label>
          <label>
            <span>结束时间</span>
            <input
              type="datetime-local"
              value={eventRangeEnd}
              onChange={(event) => setEventRangeEnd(event.target.value)}
            />
          </label>
        </div>
        <div className="event-filter-actions">
          <button className="secondary-button" type="button" onClick={resetToRecentWeek}>
            近 7 天
          </button>
          <button className="dark-button" type="submit">
            查询
          </button>
        </div>
      </form>
      {(eventRangeError || error) && <div className="form-error">{eventRangeError || error}</div>}
      <div className="operations-list events modal-events-list">
        {loading && !data && <div className="runtime-dashboard-empty">正在加载最近事件...</div>}
        {modalEvents.map((event) => (
          <span className={`event-line ${event.severity}`} key={event.id}>
            <em className="mono">{formatDateTime(event.created_at)}</em>
            {operationalEventDisplayText(event, { privacyMode })}
          </span>
        ))}
        {!loading && !error && modalEvents.length === 0 && <div className="runtime-dashboard-empty">当前时间范围内暂无运维事件</div>}
        {canLoadMore && !loading && (
          <button className="secondary-button" type="button" onClick={loadMore}>
            {error ? "重试加载更多" : "继续加载更多（+1,000）"}
          </button>
        )}
      </div>
    </ModalShell>
  );
}
