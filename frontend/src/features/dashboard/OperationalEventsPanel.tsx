import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import { fetchDashboardEvents } from "../../api";
import type { OperationalEvent } from "../../types";
import { formatDateTime } from "../../utils";
import { operationalEventDisplayText } from "../events/formatters";
import { datetimeLocalInputToMs, toDatetimeLocalInputValue } from "../shared/date";
import { ModalShell } from "../shared/ui";

export function OperationalEventsPanel({ events }: { events: OperationalEvent[] }) {
  const [expandedEventsOpen, setExpandedEventsOpen] = useState(false);
  const recentEvents = events.slice(0, 6);

  return (
    <>
      <div className="pulse-events-section">
        <div className="section-header">
          <div className="section-title-row">
            <h2>最近事件</h2>
            <span className="section-count mono">{events.length}</span>
          </div>
          {events.length > 0 && (
            <button className="inline-link-button" type="button" onClick={() => setExpandedEventsOpen(true)}>
              历史 →
            </button>
          )}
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
                  <span>{operationalEventDisplayText(event)}</span>
                </div>
              </div>
            );
          }) : (
            <span className="section-empty-caption">暂无运维事件</span>
          )}
        </div>
      </div>

      {expandedEventsOpen && <OperationalEventsModal events={events} onClose={() => setExpandedEventsOpen(false)} />}
    </>
  );
}

function OperationalEventsModal({ events, onClose }: { events: OperationalEvent[]; onClose: () => void }) {
  const [modalEvents, setModalEvents] = useState<OperationalEvent[]>(events);
  const [eventRangeStart, setEventRangeStart] = useState("");
  const [eventRangeEnd, setEventRangeEnd] = useState("");
  const [eventRangeLoading, setEventRangeLoading] = useState(false);
  const [eventRangeError, setEventRangeError] = useState("");

  async function loadEventHistory(startValue = eventRangeStart, endValue = eventRangeEnd) {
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
    setEventRangeLoading(true);
    try {
      const response = await fetchDashboardEvents({
        limit: 500,
        startAt: startMs === null ? undefined : new Date(startMs).toISOString(),
        endAt: endMs === null ? undefined : new Date(endMs).toISOString(),
      });
      setModalEvents(response.events);
    } catch (loadError) {
      setEventRangeError(loadError instanceof Error ? loadError.message : "最近事件加载失败。");
    } finally {
      setEventRangeLoading(false);
    }
  }

  function resetToRecentWeek() {
    const nextStart = toDatetimeLocalInputValue(Date.now() - 7 * 24 * 60 * 60 * 1000);
    const nextEnd = toDatetimeLocalInputValue(Date.now());
    setEventRangeStart(nextStart);
    setEventRangeEnd(nextEnd);
    void loadEventHistory(nextStart, nextEnd);
  }

  useEffect(() => {
    void loadEventHistory();
  }, []);

  return (
    <ModalShell className="small operations-events-modal" onClose={onClose}>
      <div className="modal-header">
        <div>
          <h2>最近事件历史</h2>
          <p className="mono">最多 500 条 · 当前 {modalEvents.length} 条</p>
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
          <button className="secondary-button" type="button" onClick={resetToRecentWeek} disabled={eventRangeLoading}>
            近 7 天
          </button>
          <button className="dark-button" type="submit" disabled={eventRangeLoading}>
            查询
          </button>
        </div>
      </form>
      {eventRangeError && <div className="form-error">{eventRangeError}</div>}
      <div className="operations-list events modal-events-list">
        {eventRangeLoading && <span>正在加载最近事件...</span>}
        {!eventRangeLoading && modalEvents.map((event) => (
          <span className={`event-line ${event.severity}`} key={event.id}>
            <em className="mono">{formatDateTime(event.created_at)}</em>
            {operationalEventDisplayText(event)}
          </span>
        ))}
        {!eventRangeLoading && modalEvents.length === 0 && <span>当前时间范围内暂无运维事件</span>}
      </div>
    </ModalShell>
  );
}
