from __future__ import annotations

import asyncio
import sqlite3
import threading
import json
import math
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple, TypeVar
from uuid import uuid4

from .config import PROJECT_ROOT
from .identity import NodeKey
from .logger import log
from .node_stability import STABILITY_EVENT_TYPES
from .sqlite_helpers import SQLiteAccess, get_sqlite_background_writer


T = TypeVar("T")


TIMELINE_DETECTION_RESULTS = ("threshold_reboot", "reboot", "quit_success")
DETECTION_EVENT_RETENTION_PER_NODE = 500


class ProxyRouteSnapshot(NamedTuple):
    primary_egress_id: str = ""
    active_egress_id: str = ""
    egress_name: str = "未确认/未绑定"


@dataclass(frozen=True)
class NodeDailyMetrics:
    day: str
    index: str
    run_seconds: int = 0
    reboot_count: int = 0
    launch_count: int = 0
    quit_count: int = 0
    screenshot_count: int = 0
    success_count: int = 0
    timeout_count: int = 0
    last_screenshot_name: str | None = None
    last_event: str | None = None
    last_event_time: str | None = None
    last_outcome: str | None = None
    last_outcome_time: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "index": self.index,
            "run_seconds": self.run_seconds,
            "reboot_count": self.reboot_count,
            "launch_count": self.launch_count,
            "quit_count": self.quit_count,
            "screenshot_count": self.screenshot_count,
            "success_count": self.success_count,
            "timeout_count": self.timeout_count,
            "last_screenshot_name": self.last_screenshot_name,
            "last_event": self.last_event,
            "last_event_time": self.last_event_time,
            "last_outcome": self.last_outcome,
            "last_outcome_time": self.last_outcome_time,
        }


class DailyMetricsStore:
    """Small SQLite-backed daily counters for the control console."""

    def __init__(self, db_path: str | Path, *, timeline_event_retention_days: int = 7) -> None:
        path = Path(db_path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        self.db_path = path
        self.timeline_event_retention_days = max(1, int(timeline_event_retention_days))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._health_state: dict[str, Any] = {
            "healthy": True,
            "consecutive_failures": 0,
            "last_error": None,
            "last_failure_action": None,
            "last_failure_at": None,
            "last_success_at": None,
            "corruption_recoveries": 0,
            "last_recovery_at": None,
            "last_quarantined_file": None,
        }
        self._last_health_warning_at: datetime | None = None
        self._detection_event_writes_since_prune = 0
        self._detection_event_prune_nodes: set[str] = set()
        self.on_detection_event_written: Callable[[], None] | None = None
        self._last_vm_memory_prune_at = 0.0
        self._last_host_resource_prune_at = float("-inf")
        self._sqlite = SQLiteAccess(self.db_path, label="daily_metrics")
        self._background_writer = get_sqlite_background_writer()
        self._initialize_schema()

    def set_timeline_event_retention_days(self, days: int) -> None:
        self.timeline_event_retention_days = max(1, int(days))

    def prune_timeline_events(self) -> None:
        self._write_telemetry("apply detection timeline event retention", self._prune_all_detection_events)

    def record_launch(self, index: str, when: datetime | None = None) -> None:
        self._increment(index, "launch_count", 1, "launch", when=when)

    def record_quit(
        self,
        index: str,
        run_seconds: int = 0,
        outcome: str | None = None,
        when: datetime | None = None,
        *,
        proxy_route: ProxyRouteSnapshot | None = None,
    ) -> None:
        self._increment(
            index,
            "quit_count",
            1,
            "quit",
            run_seconds=max(run_seconds, 0),
            outcome=outcome,
            when=when,
            proxy_route=proxy_route,
        )

    def record_quit_with_runtime_outcome(
        self,
        *,
        index: str,
        run_seconds: int,
        daily_outcome: str | None,
        runtime_context: Mapping[str, Any],
        runtime_outcome: str,
        when: datetime | None = None,
        proxy_route: ProxyRouteSnapshot | None = None,
    ) -> None:
        self._validate_runtime_outcome(runtime_outcome)
        if not self._has_runtime_context(runtime_context):
            self.record_quit(index, run_seconds=run_seconds, outcome=daily_outcome, when=when, proxy_route=proxy_route)
            return
        runtime_context = dict(runtime_context)
        event_time = self._event_time(when)
        day = self._day(when)

        def _record(conn: sqlite3.Connection) -> None:
            self._increment_row(
                conn,
                day=day,
                index=index,
                counter="quit_count",
                amount=1,
                event="quit",
                event_time=event_time,
                run_seconds=max(int(run_seconds), 0),
                outcome=daily_outcome,
            )
            self._record_runtime_outcome_row(
                conn,
                context=runtime_context,
                outcome=runtime_outcome,
                run_seconds=run_seconds,
                day=day,
                event_time=event_time,
            )
            if daily_outcome == "timeout" and proxy_route is not None:
                self._increment_proxy_line(conn, day, index, proxy_route, "timeout_count")

        self._write_telemetry("record quit and runtime outcome metrics", _record)

    def record_reboot(
        self, index: str, when: datetime | None = None, *, proxy_route: ProxyRouteSnapshot | None = None,
    ) -> None:
        self._increment(index, "reboot_count", 1, "reboot", when=when, proxy_route=proxy_route)

    @staticmethod
    def _increment_proxy_line(
        conn: sqlite3.Connection, day: str, index: str, route: ProxyRouteSnapshot, counter: str,
    ) -> None:
        node = NodeKey.parse(index)
        conn.execute(
            f"""INSERT INTO daily_proxy_line_metrics
                    (day, core_id, node_id, primary_egress_id, active_egress_id, egress_name, {counter})
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(day, core_id, node_id, primary_egress_id, active_egress_id) DO UPDATE SET
                    {counter} = {counter} + 1, egress_name = excluded.egress_name""",
            (day, node.core_id, node.node_id, *route),
        )

    def get_proxy_line_metrics(
        self, core_id: str, days: int, bound_counts_by_egress: Mapping[str, int],
        current_egress_names: Mapping[str, str],
    ) -> list[dict]:
        since = (date.today() - timedelta(days=days - 1)).isoformat()
        unknown_name = ProxyRouteSnapshot().egress_name

        def _query(conn: sqlite3.Connection) -> dict:
            return {row["active_egress_id"]: row for row in conn.execute(
                """WITH attributed AS (
                       SELECT *, COALESCE(NULLIF(active_egress_id, ''), primary_egress_id) AS egress_id,
                              NULLIF(egress_name, ?) AS known_name
                       FROM daily_proxy_line_metrics WHERE core_id = ? AND day >= ?
                   ), incidents AS (
                       SELECT *, FIRST_VALUE(known_name) OVER (
                           PARTITION BY egress_id
                           ORDER BY known_name IS NULL, day DESC, node_id, primary_egress_id
                       ) AS latest_name
                       FROM attributed
                   )
                   SELECT egress_id AS active_egress_id, MAX(latest_name) AS egress_name,
                          SUM(timeout_count) AS timeout_count, SUM(stuck_reboot_count) AS stuck_reboot_count,
                          SUM(CASE WHEN active_egress_id = '' AND primary_egress_id != ''
                                   THEN timeout_count + stuck_reboot_count ELSE 0 END) AS unavailable_incident_count,
                          COUNT(DISTINCT node_id) AS affected_node_count
                   FROM incidents GROUP BY egress_id""", (unknown_name, core_id, since),
            )}

        incidents = self._read("read daily proxy line metrics", _query)
        results = []
        for egress_id in current_egress_names.keys() | incidents.keys():
            row = incidents.get(egress_id)
            timeouts = row["timeout_count"] if row else 0
            reboots = row["stuck_reboot_count"] if row else 0
            total = timeouts + reboots
            bound = bound_counts_by_egress.get(egress_id, 0)
            results.append({
                "active_egress_id": egress_id, "is_unknown": not egress_id,
                "egress_name": (current_egress_names.get(egress_id) or (row and row["egress_name"]) or egress_id)
                              if egress_id else unknown_name,
                "timeout_count": timeouts, "stuck_reboot_count": reboots, "total_incidents": total,
                "unavailable_incident_count": row["unavailable_incident_count"] if row else 0,
                "affected_node_count": row["affected_node_count"] if row else 0, "bound_node_count": bound,
                "incidents_per_bound_node": total / bound if bound else None,
            })
        return sorted(results, key=lambda item: (-item["total_incidents"], item["active_egress_id"]))

    def record_stability_event(
        self, node_key: str, event_type: str, *, current_reboot_count: int = 0, when: datetime | None = None
    ) -> None:
        if event_type not in STABILITY_EVENT_TYPES:
            raise ValueError(f"unsupported stability event: {event_type}")
        when = when or datetime.now()
        created_at = when.isoformat()
        cutoff = (when - timedelta(hours=48)).isoformat()

        def _record(conn: sqlite3.Connection) -> None:
            cursor = conn.execute(
                """
                INSERT INTO node_stability_events (created_at, node_key, event_type, current_reboot_count)
                VALUES (?, ?, ?, ?)
                """,
                (created_at, node_key, event_type, current_reboot_count),
            )
            if cursor.lastrowid % 100 == 1:
                conn.execute("DELETE FROM node_stability_events WHERE created_at < ?", (cutoff,))

        self._write_telemetry("record node stability event", _record)

    def record_stability_resets(self, node_keys: Iterable[str], *, when: datetime | None = None) -> None:
        keys = [str(key) for key in dict.fromkeys(node_keys) if str(key)]
        if not keys:
            return
        when = when or datetime.now()
        created_at = when.isoformat()
        cutoff = (when - timedelta(hours=48)).isoformat()

        def _record_batch(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT INTO node_stability_events (created_at, node_key, event_type, current_reboot_count)
                VALUES (?, ?, 'reset', 0)
                """,
                [(created_at, key) for key in keys],
            )
            conn.execute("DELETE FROM node_stability_events WHERE created_at < ?", (cutoff,))

        self._write("record node stability resets", _record_batch)

    def get_alert_ack_state(self) -> dict[str, Any]:
        def _read(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT value_json FROM alert_ack_state WHERE key = 'dashboard'",
            ).fetchone()
            if row is None:
                return {"burst_ack_before": None, "mass_drop_ack_event_id": 0}
            try:
                payload = json.loads(row["value_json"])
            except Exception:
                return {"burst_ack_before": None, "mass_drop_ack_event_id": 0}
            if not isinstance(payload, dict):
                return {"burst_ack_before": None, "mass_drop_ack_event_id": 0}
            burst = payload.get("burst_ack_before")
            try:
                mass_drop_id = max(0, int(payload.get("mass_drop_ack_event_id") or 0))
            except (TypeError, ValueError):
                mass_drop_id = 0
            return {
                "burst_ack_before": burst if isinstance(burst, str) and burst.strip() else None,
                "mass_drop_ack_event_id": mass_drop_id,
            }

        return self._read("get alert ack state", _read)

    def save_alert_ack_state(
        self,
        *,
        burst_ack_before: str | None = None,
        mass_drop_ack_event_id: int | None = None,
    ) -> dict[str, Any]:
        updated_at = datetime.now().isoformat()

        def _save(conn: sqlite3.Connection) -> dict[str, Any]:
            existing = {"burst_ack_before": None, "mass_drop_ack_event_id": 0}
            row = conn.execute(
                "SELECT value_json FROM alert_ack_state WHERE key = 'dashboard'",
            ).fetchone()
            if row is not None:
                try:
                    loaded = json.loads(row["value_json"])
                    if isinstance(loaded, dict):
                        if isinstance(loaded.get("burst_ack_before"), str) and loaded["burst_ack_before"].strip():
                            existing["burst_ack_before"] = loaded["burst_ack_before"].strip()
                        existing["mass_drop_ack_event_id"] = max(0, int(loaded.get("mass_drop_ack_event_id") or 0))
                except Exception:
                    pass
            if burst_ack_before:
                prev = existing["burst_ack_before"]
                if prev is None or burst_ack_before > prev:
                    existing["burst_ack_before"] = burst_ack_before
            if mass_drop_ack_event_id is not None:
                existing["mass_drop_ack_event_id"] = max(existing["mass_drop_ack_event_id"], max(0, int(mass_drop_ack_event_id)))
            conn.execute(
                """
                INSERT INTO alert_ack_state (key, value_json, updated_at)
                VALUES ('dashboard', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (json.dumps(existing, ensure_ascii=False), updated_at),
            )
            return existing

        return self._write("save alert ack state", _save)

    def list_recent_stability_events(self, *, since: datetime, limit: int = 20000) -> list[dict[str, Any]]:
        def _list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT id, created_at, node_key, event_type, current_reboot_count
                FROM (
                    SELECT id, created_at, node_key, event_type, current_reboot_count
                    FROM node_stability_events
                    WHERE created_at >= ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                )
                ORDER BY created_at ASC, id ASC
                """,
                (since.isoformat(), max(0, limit)),
            )
            return [dict(row) for row in rows]

        return self._read("list recent node stability events", _list)

    def record_screenshot(self, index: str, screenshot_name: str, when: datetime | None = None) -> None:
        event_time = self._event_time(when)
        day = self._day(when)
        def _record(conn: sqlite3.Connection) -> None:
            self._ensure_row(conn, day, index)
            conn.execute(
                """
                UPDATE daily_node_metrics
                SET screenshot_count = screenshot_count + 1,
                    last_screenshot_name = ?,
                    last_event = ?,
                    last_event_time = ?
                WHERE day = ? AND node_index = ?
                """,
                (screenshot_name, "screenshot", event_time, day, index),
            )
        self._write_telemetry("record screenshot metrics", _record)

    def record_reset(self, index: str, when: datetime | None = None) -> None:
        self._touch(index, "reset", when=when)

    def record_runtime_outcome(
        self,
        *,
        node_key: str,
        plan_id: str | None,
        plan_name: str | None,
        mode_id: str | None,
        cycle: int | None,
        priority: str | None,
        require_success: bool | None,
        death_minutes: int | None,
        outcome: str,
        run_seconds: int = 0,
        when: datetime | None = None,
    ) -> None:
        context = {
            "node_key": node_key,
            "plan_id": plan_id,
            "plan_name": plan_name,
            "mode_id": mode_id,
            "cycle": cycle,
            "priority": priority,
            "require_success": require_success,
            "death_minutes": death_minutes,
        }
        if not self._has_runtime_context(context):
            return
        self._validate_runtime_outcome(outcome)
        event_time = self._event_time(when)
        day = self._day(when)

        def _record(conn: sqlite3.Connection) -> None:
            self._record_runtime_outcome_row(
                conn,
                context=context,
                outcome=outcome,
                run_seconds=run_seconds,
                day=day,
                event_time=event_time,
            )

        self._write_telemetry("record runtime outcome metrics", _record)

    def get_runtime_metrics(
        self,
        *,
        range_name: str = "day",
        day: str | date | None = None,
        month: str | None = None,
    ) -> dict[str, Any]:
        start_day, end_day = self._runtime_range(range_name, day=day, month=month)
        def _load(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], list[sqlite3.Row], sqlite3.Row | None]:
            return (
                self._runtime_metric_rows(conn, start_day, end_day),
                self._runtime_metric_group_rows(conn, start_day, end_day),
                self._runtime_metric_summary_row(conn, start_day, end_day),
            )
        node_rows, group_rows, summary_row = self._read("load runtime metrics", _load)
        groups, summary = self._aggregate_runtime_metrics(group_rows, node_rows, summary_row)
        response_start_day, response_end_day = self._runtime_response_range(summary_row, start_day, end_day)
        return {
            "range": range_name,
            "start_day": response_start_day,
            "end_day": response_end_day,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "summary": summary,
            "groups": groups,
        }

    def has_runtime_outcome(
        self,
        *,
        node_key: str,
        plan_id: str,
        mode_id: str,
        cycle: int,
        day: str | date | None = None,
    ) -> bool:
        params = (str(node_key), str(plan_id), str(mode_id), int(cycle))
        day_filter = ""
        if day is not None:
            day_filter = "AND day = ?"
            params = (*params, self._normalize_day(day))

        def _has(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                f"""
                SELECT 1
                FROM runtime_mode_metrics
                WHERE node_key = ?
                  AND plan_id = ?
                  AND mode_id = ?
                  AND cycle = ?
                  {day_filter}
                  AND (success_count > 0 OR timeout_count > 0 OR error_count > 0)
                LIMIT 1
                """,
                params,
            ).fetchone()
        row = self._read("check runtime outcome existence", _has)
        return row is not None

    def has_completed_runtime_cycle(
        self,
        *,
        node_key: str,
        plan_id: str,
        mode_id: str,
        cycle: int,
        require_success: bool,
        window_start_dt: datetime,
        window_end_dt: datetime,
    ) -> bool:
        def _completed(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                """
                SELECT 1
                FROM runtime_mode_metrics
                WHERE day = ?
                  AND node_key = ?
                  AND plan_id = ?
                  AND mode_id = ?
                  AND cycle = ?
                  AND require_success = ?
                  AND last_outcome = ?
                  AND last_outcome_time >= ? AND last_outcome_time < ?
                """,
                (
                    self._day(window_start_dt), node_key, plan_id, mode_id, int(cycle), int(require_success),
                    "success" if require_success else "timeout",
                    self._event_time(window_start_dt), self._event_time(window_end_dt),
                ),
            ).fetchone()
        return self._read("check completed runtime cycle", _completed) is not None

    def record_detection_event(
        self,
        *,
        core_id: str,
        node_id: int,
        node_key: str,
        screenshot_name: str | None,
        previous_screenshot_name: str | None,
        result: str,
        matched_rule_id: str | None,
        matched_action: str | None,
        warning_before: int | None,
        warning_after: int | None,
        need_quit: bool,
        need_reboot: bool,
        need_click: list[int] | None,
        skipped_reason: str | None,
        details: dict[str, Any] | None = None,
        when: datetime | None = None,
    ) -> None:
        created_at = (when or datetime.now()).isoformat()
        need_click_json = json.dumps(need_click, ensure_ascii=False) if need_click is not None else None
        details_json = json.dumps(details or {}, ensure_ascii=False, default=str)
        def _record(conn: sqlite3.Connection) -> None:
            cursor = conn.execute(
                """
                INSERT INTO node_detection_events (
                    created_at, core_id, node_id, node_key, screenshot_name,
                    previous_screenshot_name, result, matched_rule_id, matched_action,
                    warning_before, warning_after, need_quit, need_reboot, need_click,
                    skipped_reason, details
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    str(core_id),
                    int(node_id),
                    str(node_key),
                    screenshot_name,
                    previous_screenshot_name,
                    str(result),
                    matched_rule_id,
                    matched_action,
                    warning_before,
                    warning_after,
                    1 if need_quit else 0,
                    1 if need_reboot else 0,
                    need_click_json,
                    skipped_reason,
                    details_json,
                ),
            )
            self._detection_event_writes_since_prune += 1
            self._detection_event_prune_nodes.add(str(node_key))
            if self._detection_event_writes_since_prune == 100:
                for prune_node_key in self._detection_event_prune_nodes:
                    self._prune_detection_events(conn, prune_node_key)
                self._detection_event_writes_since_prune = 0
                self._detection_event_prune_nodes.clear()
        self._write_telemetry("record detection event", _record, on_success=self.on_detection_event_written)

    def list_recent_detection_events(
        self,
        *,
        since: datetime,
        results: Iterable[str] | None = None,
        limit: int = 4096,
    ) -> list[dict[str, Any]]:
        clauses = ["created_at >= ?"]
        params: list[Any] = [since.isoformat()]
        if results is not None:
            selected = tuple(results)
            if not selected:
                return []
            clauses.append(f"result IN ({', '.join('?' for _ in selected)})")
            params.extend(selected)
        params.append(max(0, limit))

        def _list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                f"""
                SELECT created_at, core_id, node_key, result, matched_rule_id
                FROM (
                    SELECT id, created_at, core_id, node_key, result, matched_rule_id
                    FROM node_detection_events
                    WHERE {' AND '.join(clauses)}
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                )
                ORDER BY created_at ASC, id ASC
                """,
                params,
            )
            return [dict(row) for row in rows]

        return self._read("list recent detection events", _list)

    def list_detection_events(
        self, node_key: str, *, limit: int = 20, before: datetime | str | None = None,
        before_id: int | None = None, include_equal_created_at: bool = False,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, int(limit))
        # Keep the per-node read limit between physical pruning passes.
        result_placeholders = ", ".join("?" for _ in TIMELINE_DETECTION_RESULTS)
        clauses = [
            "node_key = ?",
            f"""(result IN ({result_placeholders}) OR id >= COALESCE((
                SELECT id FROM node_detection_events WHERE node_key = ?
                ORDER BY id DESC LIMIT 1 OFFSET ?
            ), 0))""",
        ]
        params: list[Any] = [
            str(node_key), *TIMELINE_DETECTION_RESULTS, str(node_key), DETECTION_EVENT_RETENTION_PER_NODE - 1,
        ]
        if before is not None:
            before_text = before.isoformat() if isinstance(before, datetime) else before
            if before_id is not None:
                clauses.append("(created_at, id) < (?, ?)")
                params.extend((before_text, before_id))
            else:
                clauses.append("created_at <= ?" if include_equal_created_at else "created_at < ?")
                params.append(before_text)
        def _list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT id, created_at, core_id, node_id, node_key, screenshot_name,
                       previous_screenshot_name, result, matched_rule_id, matched_action,
                       warning_before, warning_after, need_quit, need_reboot, need_click,
                       skipped_reason, details
                FROM node_detection_events
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (*params, bounded_limit),
            ).fetchall()
        rows = self._read("list detection events", _list)
        return [self._detection_event_row_to_dict(row) for row in rows]

    def list_detection_events_for_day(
        self,
        day: str | date | None = None,
        *,
        results: Iterable[str] | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        day_text = self._normalize_day(day)
        return self.list_detection_events_for_range(day_text, day_text, results=results, limit=limit)

    def list_detection_events_for_range(
        self,
        start_day: str | date,
        end_day: str | date,
        *,
        results: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        limit: int = 1000,
        before: datetime | str | None = None,
        before_id: int | None = None,
        include_equal_created_at: bool = False,
    ) -> list[dict[str, Any]]:
        start_day_text = self._normalize_day(start_day)
        end_day_text = self._normalize_day(end_day)
        if date.fromisoformat(start_day_text) > date.fromisoformat(end_day_text):
            raise ValueError("start_day must be before end_day")
        start_at = datetime.fromisoformat(start_day_text)
        end_at = datetime.fromisoformat(end_day_text) + timedelta(days=1)
        return self._list_detection_events_between(
            start_at,
            end_at,
            results=results,
            node_keys=node_keys,
            limit=limit,
            before=before,
            before_id=before_id,
            include_equal_created_at=include_equal_created_at,
        )

    def list_detection_events_between(
        self,
        start_at: datetime,
        end_at: datetime,
        *,
        results: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        return self._list_detection_events_between(
            start_at,
            end_at,
            results=results,
            node_keys=node_keys,
            limit=limit,
        )

    def list_timeline_detection_events(
        self,
        node_key: str,
        *,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        max_id: int | None = None,
        after_created_at: datetime | str | None = None,
        after_id: int | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        clauses = [
            "node_key = ?",
            f"result IN ({', '.join('?' for _ in TIMELINE_DETECTION_RESULTS)})",
        ]
        params: list[Any] = [str(node_key), *TIMELINE_DETECTION_RESULTS]
        if start_at is not None:
            clauses.append("created_at >= ?")
            params.append(start_at.isoformat() if isinstance(start_at, datetime) else str(start_at))
        if end_at is not None:
            clauses.append("created_at <= ?")
            params.append(end_at.isoformat() if isinstance(end_at, datetime) else str(end_at))
        if max_id is not None:
            clauses.append("id <= ?")
            params.append(max(0, int(max_id)))
        if after_created_at is not None:
            after_text = (
                after_created_at.isoformat()
                if isinstance(after_created_at, datetime)
                else str(after_created_at)
            )
            if after_id is None:
                clauses.append("created_at > ?")
                params.append(after_text)
            else:
                clauses.append("(created_at > ? OR (created_at = ? AND id > ?))")
                params.extend((after_text, after_text, int(after_id)))
        params.append(max(1, int(limit)))

        def _list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT id, created_at, core_id, node_id, node_key, screenshot_name,
                       previous_screenshot_name, result, matched_rule_id, matched_action,
                       warning_before, warning_after, need_quit, need_reboot, need_click,
                       skipped_reason, details
                FROM node_detection_events
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

        rows = self._read("list detection timeline events", _list)
        return [self._detection_event_row_to_dict(row) for row in rows]

    def timeline_detection_event_metadata(self, node_key: str) -> dict[str, Any]:
        result_placeholders = ", ".join("?" for _ in TIMELINE_DETECTION_RESULTS)

        def _metadata(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                f"""
                SELECT MIN(created_at) AS start_at,
                       MAX(created_at) AS end_at,
                       COUNT(*) AS event_count,
                       MAX(id) AS max_id
                FROM node_detection_events
                WHERE node_key = ?
                  AND result IN ({result_placeholders})
                """,
                (str(node_key), *TIMELINE_DETECTION_RESULTS),
            ).fetchone()

        row = self._read("load detection timeline event metadata", _metadata)
        return {
            "start_at": str(row["start_at"]) if row is not None and row["start_at"] else None,
            "end_at": str(row["end_at"]) if row is not None and row["end_at"] else None,
            "event_count": int(row["event_count"] or 0) if row is not None else 0,
            "max_id": int(row["max_id"] or 0) if row is not None else 0,
        }

    def count_detection_events_for_range(
        self,
        start_day: str | date,
        end_day: str | date,
        *,
        results: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
    ) -> int:
        rows = self._count_detection_events_for_range(start_day, end_day, results=results, node_keys=node_keys)
        return int(rows[0]["count"])

    def count_detection_events_by_node_and_result(
        self, start_day: date, end_day: date, *, results: Iterable[str],
    ) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self._count_detection_events_for_range(start_day, end_day, results=results, grouped=True)
        ]

    def _count_detection_events_for_range(
        self,
        start_day: str | date,
        end_day: str | date,
        *,
        results: Iterable[str] | None,
        node_keys: Iterable[str] | None = None,
        grouped: bool = False,
    ) -> list[sqlite3.Row]:
        start_day_text = self._normalize_day(start_day)
        end_day_text = self._normalize_day(end_day)
        if date.fromisoformat(start_day_text) > date.fromisoformat(end_day_text):
            raise ValueError("start_day must be before end_day")
        start_at = datetime.fromisoformat(start_day_text)
        end_at = datetime.fromisoformat(end_day_text) + timedelta(days=1)
        clauses = ["created_at >= ?", "created_at < ?"]
        params: list[Any] = [start_at.isoformat(), end_at.isoformat()]
        result_values = [str(result) for result in (results or []) if str(result)]
        if result_values:
            clauses.append(f"result IN ({', '.join('?' for _ in result_values)})")
            params.extend(result_values)
        node_key_values = [str(key) for key in (node_keys or []) if str(key)]
        if node_key_values:
            clauses.append(f"node_key IN ({', '.join('?' for _ in node_key_values)})")
            params.extend(node_key_values)
        columns = "node_key, result, COUNT(*) AS count" if grouped else "COUNT(*) AS count"
        group_by = "GROUP BY node_key, result" if grouped else ""
        def _count(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT {columns}
                FROM node_detection_events
                WHERE {' AND '.join(clauses)}
                {group_by}
                """,
                params,
            ).fetchall()
        return self._read("count detection events for range", _count)

    def list_detection_event_node_refs_for_range(
        self,
        start_day: str | date,
        end_day: str | date,
        *,
        results: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        start_day_text = self._normalize_day(start_day)
        end_day_text = self._normalize_day(end_day)
        if date.fromisoformat(start_day_text) > date.fromisoformat(end_day_text):
            raise ValueError("start_day must be before end_day")
        start_at = datetime.fromisoformat(start_day_text)
        end_at = datetime.fromisoformat(end_day_text) + timedelta(days=1)
        clauses = ["created_at >= ?", "created_at < ?"]
        params: list[Any] = [start_at.isoformat(), end_at.isoformat()]
        result_values = [str(result) for result in (results or []) if str(result)]
        if result_values:
            clauses.append(f"result IN ({', '.join('?' for _ in result_values)})")
            params.extend(result_values)
        def _list_refs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT DISTINCT core_id, node_id, node_key
                FROM node_detection_events
                WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
        rows = self._read("list detection event node refs for range", _list_refs)
        return [
            {
                "core_id": str(row["core_id"]),
                "node_id": int(row["node_id"]),
                "node_key": str(row["node_key"]),
            }
            for row in rows
        ]

    def _list_detection_events_between(
        self,
        start_at: datetime,
        end_at: datetime,
        *,
        results: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        limit: int = 1000,
        before: datetime | str | None = None,
        before_id: int | None = None,
        include_equal_created_at: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["created_at >= ?", "created_at < ?"]
        params: list[Any] = [start_at.isoformat(), end_at.isoformat()]
        result_values = [str(result) for result in (results or []) if str(result)]
        if result_values:
            clauses.append(f"result IN ({', '.join('?' for _ in result_values)})")
            params.extend(result_values)
        node_key_values = [str(key) for key in (node_keys or []) if str(key)]
        if node_key_values:
            clauses.append(f"node_key IN ({', '.join('?' for _ in node_key_values)})")
            params.extend(node_key_values)
        if before is not None:
            before_text = before.isoformat() if isinstance(before, datetime) else str(before)
            if before_id is not None:
                clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
                params.extend([before_text, before_text, int(before_id)])
            elif include_equal_created_at:
                clauses.append("created_at <= ?")
                params.append(before_text)
            else:
                clauses.append("created_at < ?")
                params.append(before_text)
        bounded_limit = max(1, int(limit))
        def _list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT id, created_at, core_id, node_id, node_key, screenshot_name,
                       previous_screenshot_name, result, matched_rule_id, matched_action,
                       warning_before, warning_after, need_quit, need_reboot, need_click,
                       skipped_reason, details
                FROM node_detection_events
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (*params, bounded_limit),
            ).fetchall()
        rows = self._read("list detection events between timestamps", _list)
        return [self._detection_event_row_to_dict(row) for row in rows]

    def get_daily(self, day: str | date | None = None) -> dict[str, NodeDailyMetrics]:
        day_text = self._normalize_day(day)
        def _daily(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                """
                SELECT day, node_index, run_seconds, reboot_count, launch_count, quit_count,
                       screenshot_count, success_count, timeout_count, last_screenshot_name,
                       last_event, last_event_time, last_outcome, last_outcome_time
                FROM daily_node_metrics
                WHERE day = ?
                ORDER BY node_index
                """,
                (day_text,),
            ).fetchall()
        rows = self._read("load daily node metrics", _daily)
        return {str(row["node_index"]): self._row_to_metrics(row) for row in rows}

    def get_node_daily(self, index: str, day: str | date | None = None) -> NodeDailyMetrics:
        day_text = self._normalize_day(day)

        def _node_daily(conn: sqlite3.Connection) -> NodeDailyMetrics:
            row = conn.execute(
                """
                SELECT day, node_index, run_seconds, reboot_count, launch_count, quit_count,
                       screenshot_count, success_count, timeout_count, last_screenshot_name,
                       last_event, last_event_time, last_outcome, last_outcome_time
                FROM daily_node_metrics
                WHERE day = ? AND node_index = ?
                """,
                (day_text, index),
            ).fetchone()
            if row is None:
                return NodeDailyMetrics(day=day_text, index=index)
            return self._row_to_metrics(row)
        return self._read("load single daily node metrics", _node_daily)

    def _init_schema(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_proxy_line_metrics (
                    day TEXT NOT NULL,
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    primary_egress_id TEXT NOT NULL DEFAULT '',
                    active_egress_id TEXT NOT NULL DEFAULT '',
                    egress_name TEXT NOT NULL DEFAULT '',
                    timeout_count INTEGER NOT NULL DEFAULT 0,
                    stuck_reboot_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, core_id, node_id, primary_egress_id, active_egress_id)
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_daily_proxy_line_metrics_core_day "
                "ON daily_proxy_line_metrics(core_id, day)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_node_metrics (
                    day TEXT NOT NULL,
                    node_index TEXT NOT NULL,
                    run_seconds INTEGER NOT NULL DEFAULT 0,
                    reboot_count INTEGER NOT NULL DEFAULT 0,
                    launch_count INTEGER NOT NULL DEFAULT 0,
                    quit_count INTEGER NOT NULL DEFAULT 0,
                    screenshot_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    timeout_count INTEGER NOT NULL DEFAULT 0,
                    last_screenshot_name TEXT,
                    last_event TEXT,
                    last_event_time TEXT,
                    last_outcome TEXT,
                    last_outcome_time TEXT,
                    PRIMARY KEY (day, node_index)
                )
                """
            )
            self._ensure_column(conn, "success_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "timeout_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "last_outcome", "TEXT")
            self._ensure_column(conn, "last_outcome_time", "TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_stability_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    node_key TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    current_reboot_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_ack_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_node_stability_events_created_id
                ON node_stability_events(created_at ASC, id ASC)
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            primary_key = {row["name"] for row in conn.execute("PRAGMA table_info(runtime_mode_metrics)") if row["pk"]}
            migrate = bool(primary_key and "require_success" not in primary_key)
            if migrate:
                conn.execute("ALTER TABLE runtime_mode_metrics RENAME TO runtime_mode_metrics_legacy")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_mode_metrics (
                    day TEXT NOT NULL,
                    node_key TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    plan_name TEXT NOT NULL,
                    mode_id TEXT NOT NULL,
                    cycle INTEGER NOT NULL,
                    priority TEXT NOT NULL,
                    require_success INTEGER NOT NULL DEFAULT 1,
                    death_minutes INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    success_run_seconds INTEGER NOT NULL DEFAULT 0,
                    timeout_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    last_outcome TEXT,
                    last_outcome_time TEXT,
                    PRIMARY KEY (day, node_key, plan_id, mode_id, cycle, require_success)
                )
                """
            )
            if migrate:
                conn.execute("INSERT INTO runtime_mode_metrics SELECT * FROM runtime_mode_metrics_legacy")
                conn.execute("DROP TABLE runtime_mode_metrics_legacy")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_mode_metrics_success_day_group
                ON runtime_mode_metrics(require_success, day, plan_id, mode_id, cycle, node_key)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_runtime_mode_metrics_node_cycle_day
                ON runtime_mode_metrics(node_key, plan_id, mode_id, cycle, day)
                """
            )
            conn.commit()
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_detection_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    node_key TEXT NOT NULL,
                    screenshot_name TEXT,
                    previous_screenshot_name TEXT,
                    result TEXT NOT NULL,
                    matched_rule_id TEXT,
                    matched_action TEXT,
                    warning_before INTEGER,
                    warning_after INTEGER,
                    need_quit INTEGER NOT NULL DEFAULT 0,
                    need_reboot INTEGER NOT NULL DEFAULT 0,
                    need_click TEXT,
                    skipped_reason TEXT,
                    details TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vm_memory_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    log_mtime_ns INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    ram_size_mb INTEGER,
                    guest_phys_peak_mib REAL,
                    vbox_duration_sec REAL,
                    outcome TEXT NOT NULL DEFAULT 'unknown',
                    plan_id TEXT,
                    memory_trim_applied INTEGER,
                    peak_host_ws_mib REAL,
                    pressure_warn_count INTEGER,
                    lmk_kill_total INTEGER,
                    parse_quality TEXT NOT NULL DEFAULT 'complete',
                    UNIQUE(core_id, node_id, log_mtime_ns)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS host_resource_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    core_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ts INTEGER NOT NULL,
                    cpu_percent REAL,
                    phys_total_mib INTEGER NOT NULL,
                    phys_used_mib INTEGER NOT NULL,
                    phys_avail_mib INTEGER NOT NULL,
                    mem_percent REAL NOT NULL,
                    commit_total_mib INTEGER,
                    commit_limit_mib INTEGER,
                    core_running_vms INTEGER
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_host_resource_samples_core_ts "
                "ON host_resource_samples(core_id, recorded_ts DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vm_memory_runs_core_recorded "
                "ON vm_memory_runs(core_id, recorded_at DESC)"
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_node_detection_events_node_key_id
                ON node_detection_events(node_key, id DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_node_detection_events_created_id_result
                ON node_detection_events(created_at DESC, id DESC, result)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_node_detection_events_created_result_node
                ON node_detection_events(created_at DESC, result, node_key)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_node_detection_events_node_created_id_result
                ON node_detection_events(node_key, created_at DESC, id DESC, result)
                """
            )
        self._write("init daily metrics schema", _init)

    def record_vm_memory_run(self, record: dict[str, Any]) -> bool:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat(timespec="seconds")
        values = (
            str(record["core_id"]), int(record["node_id"]), int(record["log_mtime_ns"]),
            str(record.get("recorded_at") or now_text), record.get("ram_size_mb"),
            record.get("guest_phys_peak_mib"), record.get("vbox_duration_sec"),
            str(record.get("outcome", "unknown")), record.get("plan_id"),
            None if record.get("memory_trim_applied") is None else int(bool(record["memory_trim_applied"])),
            record.get("peak_host_ws_mib"), record.get("pressure_warn_count"),
            record.get("lmk_kill_total"), str(record.get("parse_quality", "complete")),
        )
        should_prune = monotonic() - self._last_vm_memory_prune_at >= 3600

        def _record(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                """
                INSERT INTO vm_memory_runs(
                    core_id,node_id,log_mtime_ns,recorded_at,ram_size_mb,guest_phys_peak_mib,
                    vbox_duration_sec,outcome,plan_id,memory_trim_applied,peak_host_ws_mib,
                    pressure_warn_count,lmk_kill_total,parse_quality
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(core_id,node_id,log_mtime_ns) DO UPDATE SET
                    recorded_at=excluded.recorded_at,
                    ram_size_mb=COALESCE(excluded.ram_size_mb, vm_memory_runs.ram_size_mb),
                    guest_phys_peak_mib=COALESCE(excluded.guest_phys_peak_mib, vm_memory_runs.guest_phys_peak_mib),
                    vbox_duration_sec=COALESCE(excluded.vbox_duration_sec, vm_memory_runs.vbox_duration_sec),
                    outcome=CASE WHEN vm_memory_runs.outcome='unknown' THEN excluded.outcome ELSE vm_memory_runs.outcome END,
                    plan_id=COALESCE(vm_memory_runs.plan_id, excluded.plan_id),
                    memory_trim_applied=COALESCE(excluded.memory_trim_applied, vm_memory_runs.memory_trim_applied),
                    peak_host_ws_mib=COALESCE(excluded.peak_host_ws_mib, vm_memory_runs.peak_host_ws_mib),
                    pressure_warn_count=COALESCE(excluded.pressure_warn_count, vm_memory_runs.pressure_warn_count),
                    lmk_kill_total=COALESCE(excluded.lmk_kill_total, vm_memory_runs.lmk_kill_total),
                    parse_quality=excluded.parse_quality
                WHERE vm_memory_runs.parse_quality != 'complete' AND excluded.parse_quality = 'complete'
                """,
                values,
            )
            if should_prune:
                cutoff = (now - timedelta(days=30)).isoformat(timespec="seconds")
                conn.execute("DELETE FROM vm_memory_runs WHERE recorded_at < ?", (cutoff,))
            return cursor.rowcount == 1

        inserted = self._write("record VM memory run", _record)
        if should_prune:
            self._last_vm_memory_prune_at = monotonic()
        return inserted

    def record_host_resource_sample(
        self, core_id: str, *, host_memory: dict, cpu_percent: float | None = None,
        recorded_at: datetime | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc)
        recorded = (recorded_at or now).astimezone(timezone.utc)
        total = host_memory["phys_total_mib"]
        used = host_memory["phys_used_mib"]
        mem_percent = round(used / total * 100.0, 1) if total > 0 else 0.0
        did_prune = False

        def _record(conn: sqlite3.Connection) -> bool:
            nonlocal did_prune
            cursor = conn.execute(
                """
                INSERT INTO host_resource_samples(
                    core_id, recorded_at, recorded_ts, cpu_percent, phys_total_mib, phys_used_mib,
                    phys_avail_mib, mem_percent, commit_total_mib, commit_limit_mib, core_running_vms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (core_id, recorded.isoformat(timespec="seconds"), math.floor(recorded.timestamp()), cpu_percent,
                 total, used, host_memory["phys_avail_mib"], mem_percent, host_memory.get("commit_total_mib"),
                 host_memory.get("commit_limit_mib"), host_memory.get("core_running_vms")),
            )
            did_prune = monotonic() - self._last_host_resource_prune_at >= 3600
            if did_prune:
                cutoff = math.floor((now - timedelta(days=14)).timestamp())
                conn.execute("DELETE FROM host_resource_samples WHERE recorded_ts < ?", (cutoff,))
            return cursor.rowcount == 1

        inserted = self._write("record host resource sample", _record)
        if did_prune:
            self._last_host_resource_prune_at = monotonic()
        return inserted

    def query_host_resource_history(
        self, core_id: str, *, start_ts: int, end_ts: int, max_points: int,
    ) -> dict[str, Any]:
        rows = self._read("query host resource history", lambda conn: conn.execute(
            """
            SELECT recorded_ts, recorded_at, cpu_percent, mem_percent, phys_used_mib, phys_total_mib,
                   commit_total_mib, commit_limit_mib, core_running_vms
            FROM host_resource_samples
            WHERE core_id = ? AND recorded_ts BETWEEN ? AND ?
            ORDER BY recorded_ts ASC, id ASC
            """,
            (core_id, start_ts, end_ts),
        ).fetchall())

        def values(samples: list[sqlite3.Row], key: str) -> list:
            return [row[key] for row in samples if row[key] is not None]

        def mean(numbers: list, digits: int | None = 1) -> float | int | None:
            return round(sum(numbers) / len(numbers), digits) if numbers else None

        def point(samples: list[sqlite3.Row]) -> dict[str, Any]:
            latest = samples[-1]
            cpu = values(samples, "cpu_percent")
            mem = values(samples, "mem_percent")
            running = values(samples, "core_running_vms")
            return {
                "ts": latest["recorded_ts"], "recorded_at": latest["recorded_at"],
                "cpu_percent": mean(cpu), "cpu_max_percent": max(cpu, default=None),
                "mem_percent": mean(mem), "mem_max_percent": max(mem),
                "phys_used_mib": mean(values(samples, "phys_used_mib"), None),
                "phys_total_mib": latest["phys_total_mib"],
                "commit_total_mib": mean(values(samples, "commit_total_mib"), None),
                "commit_limit_mib": latest["commit_limit_mib"],
                "core_running_vms": max(running, default=None),
                "core_running_vms_min": min(running, default=None),
                "core_running_vms_avg": mean(running),
                "mem_min_percent": min(mem, default=None),
                "sample_count": len(samples),
            }

        cpu = values(rows, "cpu_percent")
        mem = values(rows, "mem_percent")
        running = values(rows, "core_running_vms")
        latest = point(rows[-1:]) if rows else None
        summary = {
            "latest": latest,
            "cpu_avg_percent": mean(cpu), "cpu_max_percent": max(cpu, default=None),
            "mem_avg_percent": mean(mem), "mem_max_percent": max(mem, default=None),
            "phys_total_mib": latest["phys_total_mib"] if latest else None,
            "peak_running_vms": max(running, default=None),
            "min_running_vms": min(running, default=None),
        }
        bucket_seconds = 30
        if len(rows) <= max_points:
            points = [point([row]) for row in rows]
        else:
            bucket_seconds = max(30, math.ceil((end_ts - start_ts) / max_points))
            buckets: dict[int, list[sqlite3.Row]] = {}
            for row in rows:
                index = min(max_points - 1, (row["recorded_ts"] - start_ts) // bucket_seconds)
                buckets.setdefault(index, []).append(row)
            points = [point(bucket) for bucket in buckets.values()]
        return {"bucket_seconds": bucket_seconds, "raw_count": len(rows), "summary": summary, "points": points}

    def get_vm_memory_runs_summary(self, core_id: str, *, days: int = 7) -> dict[str, Any]:
        days = int(days)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self._read(
            "read VM memory run summary",
            lambda conn: [dict(row) for row in conn.execute(
                "SELECT * FROM vm_memory_runs WHERE core_id=? AND recorded_at>=? "
                "ORDER BY recorded_at DESC, id DESC", (str(core_id), since)
            )],
        )
        grouped: dict[tuple[Any, Any, Any], list[dict[str, Any]]] = {}
        for row in rows:
            key = (row["ram_size_mb"], row["memory_trim_applied"], row["plan_id"])
            grouped.setdefault(key, []).append(row)

        def average(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 2) if values else None

        groups = []
        for (ram_size_mb, memory_trim_applied, plan_id), samples in sorted(
            grouped.items(), key=lambda item: (str(item[0][0]), str(item[0][1]), str(item[0][2]))
        ):
            peaks = sorted(float(row["guest_phys_peak_mib"]) for row in samples
                           if row["guest_phys_peak_mib"] is not None)
            durations = [float(row["vbox_duration_sec"]) for row in samples if row["vbox_duration_sec"] is not None]
            host_peaks = [float(row["peak_host_ws_mib"]) for row in samples if row["peak_host_ws_mib"] is not None]
            pressure_counts = [float(row["pressure_warn_count"]) for row in samples if row["pressure_warn_count"] is not None]
            success_count = sum(row["outcome"] in {"success", "succeeded", "clean_success"} for row in samples)
            timeout_count = sum(row["outcome"] in {"timeout", "timed_out"} for row in samples)
            nearest_rank = peaks[max(0, (95 * len(peaks) + 99) // 100 - 1)] if peaks else None
            groups.append({
                "ram_size_mb": ram_size_mb,
                "memory_trim_applied": None if memory_trim_applied is None else bool(memory_trim_applied),
                "plan_id": plan_id,
                "sample_count": len(samples),
                "avg_guest_phys_peak_mib": average(peaks),
                "p95_guest_phys_peak_mib": nearest_rank,
                "max_guest_phys_peak_mib": max(peaks) if peaks else None,
                "avg_vbox_duration_sec": average(durations),
                "success_rate": success_count / len(samples),
                "timeout_rate": timeout_count / len(samples),
                "avg_pressure_warn_count": average(pressure_counts),
                "lmk_kill_total": sum(int(row["lmk_kill_total"] or 0) for row in samples),
                "avg_peak_host_ws_mib": average(host_peaks),
            })
        recent_runs = [{
            "node_id": row["node_id"],
            "recorded_at": row["recorded_at"],
            "ram_size_mb": row["ram_size_mb"],
            "guest_phys_peak_mib": row["guest_phys_peak_mib"],
            "vbox_duration_sec": row["vbox_duration_sec"],
            "outcome": row["outcome"],
            "plan_id": row["plan_id"],
            "memory_trim_applied": None if row["memory_trim_applied"] is None else bool(row["memory_trim_applied"]),
            "peak_host_ws_mib": row["peak_host_ws_mib"],
            "pressure_warn_count": row["pressure_warn_count"],
            "lmk_kill_total": row["lmk_kill_total"],
            "parse_quality": row["parse_quality"],
        } for row in rows[:50]]
        return {"core_id": str(core_id), "days": days, "total_runs": len(rows),
                "groups": groups, "recent_runs": recent_runs}

    def _initialize_schema(self) -> None:
        try:
            self._init_schema()
        except sqlite3.DatabaseError as error:
            if not self._is_corrupt_database_error(error):
                raise
            quarantined_path = self._quarantine_corrupt_database()
            self._sqlite = SQLiteAccess(self.db_path, label="daily_metrics")
            self._init_schema()
            self._mark_corruption_recovered(quarantined_path)
        self._mark_telemetry_success()

    def _quarantine_corrupt_database(self) -> Path:
        suffix = f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}-{uuid4().hex[:8]}"
        sources = [Path(f"{self.db_path}-wal"), Path(f"{self.db_path}-shm"), self.db_path]
        existing_sources = [source for source in sources if source.exists()]
        if self.db_path not in existing_sources:
            raise FileNotFoundError(f"corrupt metrics database is missing: {self.db_path}")
        targets = {
            source: source.with_name(f"{source.name}.corrupt-{suffix}")
            for source in existing_sources
        }
        moved: list[tuple[Path, Path]] = []
        try:
            for source in existing_sources:
                target = targets[source]
                source.replace(target)
                moved.append((source, target))
        except Exception:
            for source, target in reversed(moved):
                try:
                    target.replace(source)
                except Exception as restore_error:  # pragma: no cover - best effort after filesystem failure
                    log.error(f"failed to restore metrics database artifact {source.name}: {restore_error}")
            raise
        return targets[self.db_path]

    @staticmethod
    def _is_corrupt_database_error(error: sqlite3.DatabaseError) -> bool:
        error_code = getattr(error, "sqlite_errorcode", None)
        if not isinstance(error_code, int):
            return False
        primary_code = error_code & 0xFF
        return primary_code in {
            getattr(sqlite3, "SQLITE_CORRUPT", 11),
            getattr(sqlite3, "SQLITE_NOTADB", 26),
        }

    def _prune_all_detection_events(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute("SELECT DISTINCT node_key FROM node_detection_events").fetchall()
        for row in rows:
            self._prune_detection_events(conn, str(row["node_key"]))

    def _prune_detection_events(self, conn: sqlite3.Connection, node_key: str) -> None:
        timeline_cutoff = (datetime.now() - timedelta(days=self.timeline_event_retention_days)).isoformat()
        result_placeholders = ", ".join("?" for _ in TIMELINE_DETECTION_RESULTS)
        conn.execute(
            f"""
            DELETE FROM node_detection_events
            WHERE node_key = ?
              AND id NOT IN (
                  SELECT id
                  FROM node_detection_events
                  WHERE node_key = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
              AND NOT (
                  created_at >= ?
                  AND result IN ({result_placeholders})
              )
            """,
            (
                str(node_key),
                str(node_key),
                DETECTION_EVENT_RETENTION_PER_NODE,
                timeline_cutoff,
                *TIMELINE_DETECTION_RESULTS,
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._sqlite.connect() as conn:
            yield conn

    def _increment(
        self,
        index: str,
        counter: str,
        amount: int,
        event: str,
        run_seconds: int = 0,
        outcome: str | None = None,
        when: datetime | None = None,
        proxy_route: ProxyRouteSnapshot | None = None,
    ) -> None:
        event_time = self._event_time(when)
        day = self._day(when)

        def _increment(conn: sqlite3.Connection) -> None:
            self._increment_row(
                conn,
                day=day,
                index=index,
                counter=counter,
                amount=amount,
                event=event,
                event_time=event_time,
                run_seconds=run_seconds,
                outcome=outcome,
            )
            if proxy_route is not None:
                if event == "reboot":
                    self._increment_proxy_line(conn, day, index, proxy_route, "stuck_reboot_count")
                elif outcome == "timeout":
                    self._increment_proxy_line(conn, day, index, proxy_route, "timeout_count")
        self._write_telemetry(f"increment daily metrics {counter}", _increment)

    def _increment_row(
        self,
        conn: sqlite3.Connection,
        *,
        day: str,
        index: str,
        counter: str,
        amount: int,
        event: str,
        event_time: str,
        run_seconds: int,
        outcome: str | None,
    ) -> None:
        success_delta = 1 if outcome == "success" else 0
        timeout_delta = 1 if outcome == "timeout" else 0
        self._ensure_row(conn, day, index)
        conn.execute(
            f"""
            UPDATE daily_node_metrics
            SET {counter} = {counter} + ?,
                success_count = success_count + ?,
                timeout_count = timeout_count + ?,
                run_seconds = run_seconds + ?,
                last_event = ?,
                last_event_time = ?,
                last_outcome = COALESCE(?, last_outcome),
                last_outcome_time = CASE WHEN ? IS NULL THEN last_outcome_time ELSE ? END
            WHERE day = ? AND node_index = ?
            """,
            (
                amount,
                success_delta,
                timeout_delta,
                max(int(run_seconds), 0),
                event,
                event_time,
                outcome,
                outcome,
                event_time,
                day,
                index,
            ),
        )

    def _touch(self, index: str, event: str, when: datetime | None = None) -> None:
        event_time = self._event_time(when)
        day = self._day(when)
        def _touch(conn: sqlite3.Connection) -> None:
            self._ensure_row(conn, day, index)
            conn.execute(
                """
                UPDATE daily_node_metrics
                SET last_event = ?,
                    last_event_time = ?
                WHERE day = ? AND node_index = ?
                """,
                (event, event_time, day, index),
            )
        self._write_telemetry(f"touch daily metrics {event}", _touch)

    def _ensure_row(self, conn: sqlite3.Connection, day: str, index: str) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO daily_node_metrics (day, node_index)
            VALUES (?, ?)
            """,
            (day, index),
        )

    def _ensure_column(self, conn: sqlite3.Connection, column: str, declaration: str) -> None:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(daily_node_metrics)").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE daily_node_metrics ADD COLUMN {column} {declaration}")

    def _row_to_metrics(self, row: sqlite3.Row) -> NodeDailyMetrics:
        return NodeDailyMetrics(
            day=row["day"],
            index=str(row["node_index"]),
            run_seconds=row["run_seconds"],
            reboot_count=row["reboot_count"],
            launch_count=row["launch_count"],
            quit_count=row["quit_count"],
            screenshot_count=row["screenshot_count"],
            success_count=row["success_count"],
            timeout_count=row["timeout_count"],
            last_screenshot_name=row["last_screenshot_name"],
            last_event=row["last_event"],
            last_event_time=row["last_event_time"],
            last_outcome=row["last_outcome"],
            last_outcome_time=row["last_outcome_time"],
        )

    def _record_runtime_outcome_row(
        self,
        conn: sqlite3.Connection,
        *,
        context: Mapping[str, Any],
        outcome: str,
        run_seconds: int,
        day: str,
        event_time: str,
    ) -> None:
        success_delta = 1 if outcome == "success" else 0
        timeout_delta = 1 if outcome == "timeout" else 0
        error_delta = 1 if outcome == "error" else 0
        success_seconds = max(int(run_seconds), 0) if outcome == "success" else 0
        plan_id = str(context["plan_id"])
        conn.execute(
            """
            INSERT INTO runtime_mode_metrics (
                day, node_key, plan_id, plan_name, mode_id, cycle, priority,
                require_success, death_minutes, success_count, success_run_seconds,
                timeout_count, error_count, last_outcome, last_outcome_time
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, node_key, plan_id, mode_id, cycle, require_success) DO UPDATE SET
                plan_name = excluded.plan_name,
                priority = excluded.priority,
                death_minutes = excluded.death_minutes,
                success_count = success_count + excluded.success_count,
                success_run_seconds = success_run_seconds + excluded.success_run_seconds,
                timeout_count = timeout_count + excluded.timeout_count,
                error_count = error_count + excluded.error_count,
                last_outcome = excluded.last_outcome,
                last_outcome_time = excluded.last_outcome_time
            """,
            (
                day,
                str(context["node_key"]),
                plan_id,
                str(context.get("plan_name") or plan_id),
                str(context["mode_id"]),
                int(context["cycle"]),
                str(context.get("priority") or ""),
                1 if context.get("require_success") else 0,
                int(context.get("death_minutes") or 0),
                success_delta,
                success_seconds,
                timeout_delta,
                error_delta,
                outcome,
                event_time,
            ),
        )

    @staticmethod
    def _has_runtime_context(context: Mapping[str, Any]) -> bool:
        has_identity = bool(context.get("node_key") and context.get("plan_id") and context.get("mode_id"))
        return has_identity and context.get("cycle") is not None

    @staticmethod
    def _validate_runtime_outcome(outcome: str) -> None:
        if outcome not in {"success", "timeout", "error"}:
            raise ValueError(f"unsupported runtime outcome: {outcome}")

    def _read(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        self._flush_before_access()
        with self._lock:
            return self._sqlite.run(operation, action=action, write=False)

    def _write(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        self._flush_before_access()
        return self._write_now(action, operation)

    def _write_now(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            return self._sqlite.run(operation, action=action, write=True)

    def _write_telemetry(
        self,
        action: str,
        operation: Callable[[sqlite3.Connection], None],
        *,
        on_success: Callable[[], None] | None = None,
    ) -> bool:
        try:
            event_loop = asyncio.get_running_loop()
        except RuntimeError:
            event_loop = None
        if event_loop is not None:
            def succeeded() -> None:
                self._mark_telemetry_success()
                if on_success is not None and not event_loop.is_closed():
                    with suppress(RuntimeError):
                        event_loop.call_soon_threadsafe(on_success)

            return self._background_writer.submit(
                lambda: self._write_now(action, operation),
                action=action,
                on_success=succeeded,
                on_error=lambda error: self._mark_telemetry_failure(action, error),
            )
        try:
            self._write(action, operation)
        except Exception as error:
            self._mark_telemetry_failure(action, error)
            return False
        self._mark_telemetry_success()
        if on_success is not None:
            on_success()
        return True

    def flush_pending_writes(self, timeout: float | None = None) -> bool:
        return self._background_writer.flush(timeout=timeout)

    def _flush_before_access(self) -> None:
        if not self.flush_pending_writes():  # pragma: no cover - no timeout means completion
            raise TimeoutError("timed out waiting for pending daily metrics writes")

    @staticmethod
    def _has_running_event_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def health_snapshot(self) -> dict[str, Any]:
        with self._health_lock:
            return dict(self._health_state)

    def _mark_telemetry_success(self) -> None:
        with self._health_lock:
            self._health_state["healthy"] = True
            self._health_state["consecutive_failures"] = 0
            self._health_state["last_success_at"] = datetime.now().isoformat()

    def _mark_telemetry_failure(self, action: str, error: Exception) -> None:
        now = datetime.now()
        with self._health_lock:
            self._health_state["healthy"] = False
            self._health_state["consecutive_failures"] = int(self._health_state["consecutive_failures"]) + 1
            self._health_state["last_error"] = f"{error.__class__.__name__}: {error}"
            self._health_state["last_failure_action"] = action
            self._health_state["last_failure_at"] = now.isoformat()
            should_warn = self._last_health_warning_at is None or now - self._last_health_warning_at >= timedelta(minutes=1)
            if should_warn:
                self._last_health_warning_at = now
        if should_warn:
            log.warning(f"daily metrics degraded action={action} error={error}")

    def _mark_corruption_recovered(self, quarantined_path: Path) -> None:
        with self._health_lock:
            self._health_state["corruption_recoveries"] = int(self._health_state["corruption_recoveries"]) + 1
            self._health_state["last_recovery_at"] = datetime.now().isoformat()
            self._health_state["last_quarantined_file"] = quarantined_path.name

    def _detection_event_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": row["created_at"],
            "core_id": row["core_id"],
            "node_id": int(row["node_id"]),
            "node_key": row["node_key"],
            "screenshot_name": row["screenshot_name"],
            "previous_screenshot_name": row["previous_screenshot_name"],
            "result": row["result"],
            "matched_rule_id": row["matched_rule_id"],
            "matched_action": row["matched_action"],
            "warning_before": row["warning_before"],
            "warning_after": row["warning_after"],
            "need_quit": bool(row["need_quit"]),
            "need_reboot": bool(row["need_reboot"]),
            "need_click": self._json_or_none(row["need_click"]),
            "skipped_reason": row["skipped_reason"],
            "details": self._json_or_empty_dict(row["details"]),
        }

    @staticmethod
    def _json_or_none(value: str | None) -> Any:
        if not value:
            return None
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _json_or_empty_dict(value: str | None) -> dict[str, Any]:
        if not value:
            return {}
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _normalize_day(self, value: str | date | None) -> str:
        if value is None:
            return self._day()
        if isinstance(value, date):
            return value.isoformat()
        return value

    def _runtime_range(
        self,
        range_name: str,
        *,
        day: str | date | None,
        month: str | None,
    ) -> tuple[str | None, str | None]:
        normalized_range = str(range_name or "day")
        if normalized_range == "day":
            day_text = self._normalize_day(day)
            return day_text, day_text
        if normalized_range == "7d":
            end = date.fromisoformat(self._normalize_day(day))
            start = end - timedelta(days=6)
            return start.isoformat(), end.isoformat()
        if normalized_range == "month":
            if month is None:
                today = date.today()
                year, month_number = today.year, today.month
            else:
                year_text, month_text = str(month).split("-", 1)
                year, month_number = int(year_text), int(month_text)
            start = date(year, month_number, 1)
            if month_number == 12:
                next_month = date(year + 1, 1, 1)
            else:
                next_month = date(year, month_number + 1, 1)
            end = next_month - timedelta(days=1)
            return start.isoformat(), end.isoformat()
        if normalized_range == "all":
            return None, None
        raise ValueError(f"unsupported runtime metrics range: {range_name}")

    def _runtime_metric_rows(
        self,
        conn: sqlite3.Connection,
        start_day: str | None,
        end_day: str | None,
    ) -> list[sqlite3.Row]:
        where, params = self._runtime_metric_where(start_day, end_day)
        return conn.execute(
            f"""
            WITH ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY node_key, plan_id, mode_id, cycle
                    ORDER BY last_outcome_time IS NULL, last_outcome_time DESC, day DESC
                ) AS latest_rank
                FROM runtime_mode_metrics
                WHERE {where}
            )
            SELECT node_key, plan_id, MIN(plan_name) AS plan_name, mode_id, cycle,
                   MIN(priority) AS priority, MAX(require_success) AS require_success,
                   MAX(death_minutes) AS death_minutes,
                   COALESCE(SUM(success_count), 0) AS success_count,
                   COALESCE(SUM(success_run_seconds), 0) AS success_run_seconds,
                   COALESCE(SUM(timeout_count), 0) AS timeout_count,
                   COALESCE(SUM(error_count), 0) AS error_count,
                   COUNT(DISTINCT day) AS sample_days,
                   MAX(CASE WHEN latest_rank = 1 AND last_outcome_time IS NOT NULL
                            THEN last_outcome END) AS last_outcome,
                   MAX(CASE WHEN latest_rank = 1 AND last_outcome_time IS NOT NULL
                            THEN last_outcome_time END) AS last_outcome_time
            FROM ranked
            GROUP BY node_key, plan_id, mode_id, cycle
            ORDER BY plan_id, mode_id, cycle, node_key
            """,
            params,
        ).fetchall()

    def _runtime_metric_group_rows(
        self,
        conn: sqlite3.Connection,
        start_day: str | None,
        end_day: str | None,
    ) -> list[sqlite3.Row]:
        where, params = self._runtime_metric_where(start_day, end_day)
        return conn.execute(
            f"""
            SELECT plan_id, MIN(plan_name) AS plan_name, mode_id, cycle,
                   MIN(priority) AS priority, MAX(require_success) AS require_success,
                   MAX(death_minutes) AS death_minutes,
                   COALESCE(SUM(success_count), 0) AS success_count,
                   COALESCE(SUM(success_run_seconds), 0) AS success_run_seconds,
                   COALESCE(SUM(timeout_count), 0) AS timeout_count,
                   COALESCE(SUM(error_count), 0) AS error_count,
                   COUNT(DISTINCT day) AS sample_days
            FROM runtime_mode_metrics
            WHERE {where}
            GROUP BY plan_id, mode_id, cycle
            ORDER BY plan_id, mode_id, cycle
            """,
            params,
        ).fetchall()

    def _runtime_metric_summary_row(
        self,
        conn: sqlite3.Connection,
        start_day: str | None,
        end_day: str | None,
    ) -> sqlite3.Row | None:
        where, params = self._runtime_metric_where(start_day, end_day)
        return conn.execute(
            f"""
            SELECT MIN(day) AS start_day, MAX(day) AS end_day,
                   COUNT(DISTINCT day) AS sample_days,
                   COALESCE(SUM(success_count), 0) AS success_count,
                   COALESCE(SUM(timeout_count), 0) AS timeout_count,
                   COALESCE(SUM(error_count), 0) AS error_count
            FROM runtime_mode_metrics
            WHERE {where}
            """,
            params,
        ).fetchone()

    @staticmethod
    def _runtime_metric_where(start_day: str | None, end_day: str | None) -> tuple[str, tuple[Any, ...]]:
        clauses = ["require_success = 1"]
        params: list[Any] = []
        if start_day is not None and end_day is not None:
            clauses.append("day >= ?")
            clauses.append("day <= ?")
            params.extend([start_day, end_day])
        return " AND ".join(clauses), tuple(params)

    def _runtime_response_range(
        self,
        summary_row: sqlite3.Row | None,
        start_day: str | None,
        end_day: str | None,
    ) -> tuple[str | None, str | None]:
        if start_day is not None and end_day is not None:
            return start_day, end_day
        if summary_row is None or summary_row["start_day"] is None or summary_row["end_day"] is None:
            return None, None
        return str(summary_row["start_day"]), str(summary_row["end_day"])

    def _aggregate_runtime_metrics(
        self,
        group_rows: list[sqlite3.Row],
        node_rows: list[sqlite3.Row],
        summary_row: sqlite3.Row | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        groups: dict[tuple[str, str, int], dict[str, Any]] = {}
        summary: dict[str, Any] = {
            "sample_days": int(summary_row["sample_days"] or 0) if summary_row is not None else 0,
            "success_count": int(summary_row["success_count"] or 0) if summary_row is not None else 0,
            "timeout_count": int(summary_row["timeout_count"] or 0) if summary_row is not None else 0,
            "error_count": int(summary_row["error_count"] or 0) if summary_row is not None else 0,
        }
        for row in group_rows:
            key = (str(row["plan_id"]), str(row["mode_id"]), int(row["cycle"]))
            group = groups.setdefault(
                key,
                {
                    "plan_id": str(row["plan_id"]),
                    "plan_name": str(row["plan_name"]),
                    "mode_id": str(row["mode_id"]),
                    "cycle": int(row["cycle"]),
                    "priority": str(row["priority"]),
                    "require_success": bool(row["require_success"]),
                    "death_minutes": int(row["death_minutes"]),
                    "success_count": 0,
                    "success_run_seconds": 0,
                    "avg_success_seconds": None,
                    "timeout_count": 0,
                    "error_count": 0,
                    "sample_days": int(row["sample_days"] or 0),
                    "nodes": {},
                },
            )
            self._add_runtime_counts(group, row)
        for row in node_rows:
            key = (str(row["plan_id"]), str(row["mode_id"]), int(row["cycle"]))
            group = groups.setdefault(
                key,
                {
                    "plan_id": str(row["plan_id"]),
                    "plan_name": str(row["plan_name"]),
                    "mode_id": str(row["mode_id"]),
                    "cycle": int(row["cycle"]),
                    "priority": str(row["priority"]),
                    "require_success": bool(row["require_success"]),
                    "death_minutes": int(row["death_minutes"]),
                    "success_count": 0,
                    "success_run_seconds": 0,
                    "avg_success_seconds": None,
                    "timeout_count": 0,
                    "error_count": 0,
                    "sample_days": int(row["sample_days"] or 0),
                    "nodes": {},
                },
            )
            node_key = str(row["node_key"])
            node = group["nodes"].setdefault(
                node_key,
                {
                    "node_key": node_key,
                    "success_count": 0,
                    "success_run_seconds": 0,
                    "avg_success_seconds": None,
                    "timeout_count": 0,
                    "error_count": 0,
                    "sample_days": int(row["sample_days"] or 0),
                    "last_outcome": None,
                    "last_outcome_time": None,
                },
            )
            self._add_runtime_counts(node, row)
            if row["last_outcome_time"] and (
                node["last_outcome_time"] is None or str(row["last_outcome_time"]) >= str(node["last_outcome_time"])
            ):
                node["last_outcome"] = row["last_outcome"]
                node["last_outcome_time"] = row["last_outcome_time"]

        result = []
        for group in groups.values():
            self._finalize_runtime_metrics(group, include_duration=True)
            node_values = list(group["nodes"].values())
            for node in node_values:
                self._finalize_runtime_metrics(node, include_duration=True)
            node_values.sort(key=self._runtime_sort_key, reverse=True)
            group["nodes"] = node_values
            result.append(group)
        result.sort(key=self._runtime_sort_key, reverse=True)
        self._finalize_runtime_metrics(summary, include_duration=False)
        return result, summary

    @staticmethod
    def _add_runtime_counts(target: dict[str, Any], row: sqlite3.Row) -> None:
        target["success_count"] += int(row["success_count"])
        target["success_run_seconds"] += int(row["success_run_seconds"])
        target["timeout_count"] += int(row["timeout_count"])
        target["error_count"] += int(row["error_count"])

    @staticmethod
    def _finalize_runtime_metrics(target: dict[str, Any], *, include_duration: bool) -> None:
        sample_days_value = target.pop("sample_days", 0)
        if isinstance(sample_days_value, set):
            sample_days = len(sample_days_value)
        else:
            sample_days = int(sample_days_value or 0)
        target["sample_days"] = sample_days
        target["avg_daily_success_count"] = DailyMetricsStore._daily_average_count(target["success_count"], sample_days)
        target["avg_daily_timeout_count"] = DailyMetricsStore._daily_average_count(target["timeout_count"], sample_days)
        target["avg_daily_error_count"] = DailyMetricsStore._daily_average_count(target["error_count"], sample_days)
        if include_duration:
            success_count = int(target["success_count"])
            target["avg_success_seconds"] = (
                int(round(int(target["success_run_seconds"]) / success_count))
                if success_count > 0
                else None
            )

    @staticmethod
    def _daily_average_count(value: int, sample_days: int) -> float:
        if sample_days <= 0:
            return 0.0
        return round(int(value) / sample_days, 2)

    @staticmethod
    def _runtime_sort_key(item: dict[str, Any]) -> tuple[float, int, int]:
        return (
            float(item["avg_daily_error_count"]) + float(item["avg_daily_timeout_count"]),
            int(item["avg_success_seconds"] or 0),
            int(item["success_count"]),
        )

    def _day(self, when: datetime | None = None) -> str:
        return (when or datetime.now()).date().isoformat()

    def _event_time(self, when: datetime | None = None) -> str:
        return (when or datetime.now()).isoformat(timespec="seconds")
