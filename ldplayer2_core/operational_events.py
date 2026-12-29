from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Iterable, Iterator, TypeVar

from .config import PROJECT_ROOT
from .identity import node_key
from .sqlite_helpers import SQLiteAccess, get_sqlite_background_writer
from .vm_config_guard import CONFIG_GUARD_ACTIONS


T = TypeVar("T")


TIMELINE_OPERATIONAL_ACTIONS = (
    "launch",
    "scheduler_launch",
    "scheduler_relaunch",
    "quit",
    "scheduler_stop_success",
    "scheduler_timeout_stop",
    "scheduler_policy_stop",
    "scheduler_maintenance_yield_stop",
    "scheduler_patch_stop",
    "scheduler_unexpected_running_quit",
    "reboot",
    "scheduler_reboot",
    *sorted(CONFIG_GUARD_ACTIONS),
)


class OperationalEventStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        retention: int = 5000,
        legacy_db_path: str | Path | None = None,
        prune_interval: int = 100,
        timeline_event_retention_days: int = 7,
    ) -> None:
        path = Path(db_path) if db_path is not None else PROJECT_ROOT / "data" / "ldplayer2_operational_events.sqlite3"
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        self.db_path = path
        self.retention = max(100, int(retention))
        self.prune_interval = max(1, int(prune_interval))
        self.timeline_event_retention_days = max(1, int(timeline_event_retention_days))
        self._records_since_prune = 0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._sqlite = SQLiteAccess(self.db_path, label="operational_events")
        self._background_writer = get_sqlite_background_writer()
        self._init_schema()
        if legacy_db_path is not None:
            self._migrate_from_legacy_db(legacy_db_path)

    def set_timeline_event_retention_days(self, days: int) -> None:
        self.timeline_event_retention_days = max(1, int(days))

    def prune_timeline_events(self) -> None:
        self._write("apply operational timeline event retention", self._prune)

    def record(
        self,
        *,
        category: str,
        action: str,
        message: str,
        severity: str = "info",
        core_id: str | None = None,
        node_id: int | None = None,
        node_key: str | None = None,
        payload: dict[str, Any] | None = None,
        when: datetime | None = None,
    ) -> dict[str, Any]:
        created_at = (when or datetime.now()).isoformat()
        payload_json = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
        return self._record_serialized(
            created_at=created_at,
            category=str(category),
            action=str(action),
            message=str(message),
            severity=str(severity),
            core_id=core_id,
            node_id=int(node_id) if node_id is not None else None,
            node_key=node_key,
            payload_json=payload_json,
            flush_pending=True,
        )

    def record_background(
        self,
        *,
        category: str,
        action: str,
        message: str,
        severity: str = "info",
        core_id: str | None = None,
        node_id: int | None = None,
        node_key: str | None = None,
        payload: dict[str, Any] | None = None,
        when: datetime | None = None,
        on_success: Callable[[], None] | None = None,
        on_recorded: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> bool:
        created_at = (when or datetime.now()).isoformat()
        payload_json = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
        action_text = str(action)
        def write() -> None:
            event = self._record_serialized(
                created_at=created_at,
                category=str(category),
                action=action_text,
                message=str(message),
                severity=str(severity),
                core_id=core_id,
                node_id=int(node_id) if node_id is not None else None,
                node_key=node_key,
                payload_json=payload_json,
                flush_pending=False,
            )
            if on_recorded is not None:
                on_recorded(event)

        return self._background_writer.submit(
            write,
            action=f"record operational event {action_text}",
            on_success=on_success or (lambda: None),
            on_error=on_error or (lambda _error: None),
        )

    def _record_serialized(
        self,
        *,
        created_at: str,
        category: str,
        action: str,
        message: str,
        severity: str,
        core_id: str | None,
        node_id: int | None,
        node_key: str | None,
        payload_json: str,
        flush_pending: bool,
    ) -> dict[str, Any]:
        def _record(conn: sqlite3.Connection) -> sqlite3.Row:
            cursor = conn.execute(
                """
                INSERT INTO operational_events (
                    created_at, category, severity, core_id, node_id, node_key,
                    action, message, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    category,
                    severity,
                    core_id,
                    node_id,
                    node_key,
                    action,
                    message,
                    payload_json,
                ),
            )
            event_id = int(cursor.lastrowid)
            self._records_since_prune += 1
            if self._records_since_prune >= self.prune_interval:
                self._prune(conn)
                self._records_since_prune = 0
            row = conn.execute("SELECT * FROM operational_events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                raise RuntimeError("operational event row missing after insert")
            return row
        write = self._write if flush_pending else self._write_now
        row = write("record operational event", _record)
        return self._row_to_event(row)

    @staticmethod
    def _scope_filters(
        *,
        category: str | None = None,
        severity: str | Iterable[str] | None = None,
        core_id: str | None = None,
        node_id: int | None = None,
        actions: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        exclude_routine_preview: bool = False,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if exclude_routine_preview:
            clauses.append("NOT (category = 'preview' AND action IN ('error','recovered'))")
        if category:
            clauses.append("category = ?")
            params.append(category)
        severity_values = [severity] if isinstance(severity, str) and severity else list(severity or ())
        if severity_values:
            clauses.append(f"severity IN ({', '.join('?' for _ in severity_values)})")
            params.extend(severity_values)
        if core_id:
            clauses.append("core_id = ?")
            params.append(core_id)
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(int(node_id))
        action_values = [str(action) for action in (actions or []) if str(action)]
        if action_values:
            clauses.append(f"action IN ({', '.join('?' for _ in action_values)})")
            params.extend(action_values)
        node_key_values = [str(key) for key in (node_keys or []) if str(key)]
        if node_key_values:
            clauses.append(f"node_key IN ({', '.join('?' for _ in node_key_values)})")
            params.extend(node_key_values)
        if start_at is not None:
            clauses.append("created_at >= ?")
            params.append(start_at.isoformat() if isinstance(start_at, datetime) else str(start_at))
        if end_at is not None:
            clauses.append("created_at <= ?")
            params.append(end_at.isoformat() if isinstance(end_at, datetime) else str(end_at))
        return clauses, params

    def list(
        self,
        *,
        limit: int | None = 100,
        category: str | None = None,
        severity: str | Iterable[str] | None = None,
        core_id: str | None = None,
        node_id: int | None = None,
        actions: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        exclude_routine_preview: bool = False,
        before: datetime | str | None = None,
        before_id: int | None = None,
        include_equal_created_at: bool = False,
        max_limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses, params = self._scope_filters(
            category=category, severity=severity, core_id=core_id, node_id=node_id,
            actions=actions, node_keys=node_keys, start_at=start_at, end_at=end_at,
            exclude_routine_preview=exclude_routine_preview,
        )
        return self._page(clauses, params, limit, max_limit, before, before_id, include_equal_created_at,
                          with_count=False)[0]

    def list_and_count(
        self, *, limit: int = 100, max_limit: int = 200, before: datetime | str | None = None,
        before_id: int | None = None, include_equal_created_at: bool = False, **filters,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses, params = self._scope_filters(**filters)
        return self._page(clauses, params, limit, max_limit, before, before_id, include_equal_created_at,
                          with_count=True)

    def _page(self, clauses, params, limit, max_limit, before, before_id, include_equal_created_at, *, with_count):
        scope = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        scope_params = tuple(params)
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
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = -1 if limit is None else max(1, min(max(1, int(max_limit)), int(limit)))

        def _list(conn: sqlite3.Connection):
            if with_count:
                conn.execute("BEGIN")
            rows = conn.execute(
                f"""
                SELECT *
                FROM operational_events
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (*params, safe_limit),
            ).fetchall()
            total = conn.execute(
                f"SELECT COUNT(*) FROM operational_events {scope}", scope_params,
            ).fetchone()[0] if with_count else 0
            return rows, total

        rows, total = self._read("list operational events", _list)
        return [self._row_to_event(row) for row in rows], total

    def count(
        self,
        *,
        category: str | None = None,
        severity: str | None = None,
        core_id: str | None = None,
        node_id: int | None = None,
        actions: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        exclude_routine_preview: bool = False,
    ) -> int:
        rows = self._count_rows(
            category=category, severity=severity, core_id=core_id, node_id=node_id,
            actions=actions, node_keys=node_keys, start_at=start_at, end_at=end_at,
            exclude_routine_preview=exclude_routine_preview,
        )
        return int(rows[0]["count"])

    def count_by_node_and_action(
        self, *, category: str, actions: Iterable[str], node_keys: Iterable[str], start_at: datetime, end_at: datetime,
    ) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self._count_rows(
                category=category, actions=actions, node_keys=node_keys,
                start_at=start_at, end_at=end_at, grouped=True,
            )
        ]

    def _count_rows(
        self,
        *,
        category: str | None = None,
        severity: str | None = None,
        core_id: str | None = None,
        node_id: int | None = None,
        actions: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        exclude_routine_preview: bool = False,
        grouped: bool = False,
    ) -> list[sqlite3.Row]:
        clauses, params = self._scope_filters(
            category=category, severity=severity, core_id=core_id, node_id=node_id,
            actions=actions, node_keys=node_keys, start_at=start_at, end_at=end_at,
            exclude_routine_preview=exclude_routine_preview,
        )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        columns = "node_key, action, COUNT(*) AS count" if grouped else "COUNT(*) AS count"
        group_by = "GROUP BY node_key, action" if grouped else ""
        def _count(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT {columns}
                FROM operational_events
                {where}
                {group_by}
                """,
                params,
            ).fetchall()
        return self._read("count operational events", _count)

    def list_node_refs(
        self,
        *,
        category: str | None = None,
        actions: Iterable[str] | None = None,
        node_keys: Iterable[str] | None = None,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        clauses, params = self._scope_filters(
            category=category, actions=actions, node_keys=node_keys, start_at=start_at, end_at=end_at,
        )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        def _list_refs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT DISTINCT core_id, node_id, node_key
                FROM operational_events
                {where}
                """,
                params,
            ).fetchall()
        rows = self._read("list operational event node refs", _list_refs)
        return [
            {
                "core_id": row["core_id"],
                "node_id": row["node_id"],
                "node_key": row["node_key"],
            }
            for row in rows
        ]

    def list_timeline_events(
        self,
        *,
        core_id: str,
        node_id: int,
        start_at: datetime | str | None = None,
        end_at: datetime | str | None = None,
        max_id: int | None = None,
        after_created_at: datetime | str | None = None,
        after_id: int | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        clauses = [
            "core_id = ?",
            "node_id = ?",
            f"action IN ({', '.join('?' for _ in TIMELINE_OPERATIONAL_ACTIONS)})",
        ]
        params: list[Any] = [str(core_id), int(node_id), *TIMELINE_OPERATIONAL_ACTIONS]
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
                SELECT *
                FROM operational_events
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

        rows = self._read("list operational timeline events", _list)
        return [self._row_to_event(row) for row in rows]

    def list_core_mass_drop_events(
        self, *, core_id: str, node_id: int, start_at: datetime | None = None, end_at: datetime | None = None,
        max_id: int | None = None, before: datetime | str | None = None, before_id: int | None = None,
        include_equal_created_at: bool = False, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses, params = self._scope_filters(
            core_id=core_id, actions=("core_mass_drop_detected",), start_at=start_at, end_at=end_at,
        )
        if max_id is not None:
            clauses.append("id <= ?")
            params.append(max_id)
        rows, _ = self._page(clauses, params, None, None, before, before_id, include_equal_created_at,
                             with_count=False)
        key = node_key(core_id, node_id)
        matches = [row for row in rows if isinstance(keys := row["payload"].get("node_keys"), list) and key in keys]
        return matches[:limit] if limit is not None else matches[::-1]

    def timeline_event_metadata(self, *, core_id: str, node_id: int) -> dict[str, Any]:
        action_placeholders = ", ".join("?" for _ in TIMELINE_OPERATIONAL_ACTIONS)

        def _metadata(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                f"""
                SELECT MIN(created_at) AS start_at,
                       MAX(created_at) AS end_at,
                       COUNT(*) AS event_count,
                       MAX(id) AS max_id
                FROM operational_events
                WHERE core_id = ?
                  AND node_id = ?
                  AND action IN ({action_placeholders})
                """,
                (str(core_id), int(node_id), *TIMELINE_OPERATIONAL_ACTIONS),
            ).fetchone()

        row = self._read("load operational timeline event metadata", _metadata)
        start_at = str(row["start_at"]) if row is not None and row["start_at"] else None
        end_at = str(row["end_at"]) if row is not None and row["end_at"] else None
        event_count = int(row["event_count"] or 0) if row is not None else 0
        max_id = int(row["max_id"] or 0) if row is not None else 0
        mass_drops = self.list_core_mass_drop_events(core_id=core_id, node_id=node_id)
        if mass_drops:
            first, last = mass_drops[0]["created_at"], mass_drops[-1]["created_at"]
            start_at = min(start_at, first) if start_at else first
            end_at = max(end_at, last) if end_at else last
            event_count += len(mass_drops)
            max_id = max(max_id, *(event["id"] for event in mass_drops))
        return {"start_at": start_at, "end_at": end_at, "event_count": event_count, "max_id": max_id}

    def _init_schema(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operational_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    core_id TEXT,
                    node_id INTEGER,
                    node_key TEXT,
                    action TEXT NOT NULL,
                    message TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operational_events_created_id
                ON operational_events(created_at DESC, id DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operational_events_category_created_id
                ON operational_events(category, created_at DESC, id DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operational_events_node_created_id
                ON operational_events(core_id, node_id, created_at DESC, id DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operational_events_core_action_created_id
                ON operational_events(core_id, action, created_at DESC, id DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_operational_events_category_action_node_created_id
                ON operational_events(category, action, node_key, created_at DESC, id DESC)
                """
            )
        self._write("init operational events schema", _init)

    def _prune(self, conn: sqlite3.Connection) -> None:
        now = datetime.now()
        timeline_cutoff = (now - timedelta(days=self.timeline_event_retention_days)).isoformat()
        crash_cutoff = (now - timedelta(days=max(self.timeline_event_retention_days, 14))).isoformat()
        action_placeholders = ", ".join("?" for _ in TIMELINE_OPERATIONAL_ACTIONS)
        conn.execute(
            f"""
            DELETE FROM operational_events
            WHERE id NOT IN (
                SELECT id FROM operational_events ORDER BY id DESC LIMIT ?
            )
              AND NOT (
                  core_id IS NOT NULL
                  AND node_id IS NOT NULL
                  AND created_at >= ?
                  AND action IN ({action_placeholders})
              )
              AND NOT (
                  core_id IS NOT NULL
                  AND created_at >= ?
                  AND action IN ('core_mass_drop_detected', 'native_crash_diagnosis')
              )
            """,
            (self.retention, timeline_cutoff, *TIMELINE_OPERATIONAL_ACTIONS, crash_cutoff),
        )

    def _migrate_from_legacy_db(self, legacy_db_path: str | Path) -> None:
        legacy_path = Path(legacy_db_path)
        if not legacy_path.is_absolute():
            legacy_path = PROJECT_ROOT / legacy_path
        if legacy_path == self.db_path or not legacy_path.exists() or not legacy_path.is_file():
            return
        row = self._read(
            "count operational events before legacy migration",
            lambda conn: conn.execute("SELECT COUNT(*) AS count FROM operational_events").fetchone(),
        )
        if row is not None and int(row["count"]) > 0:
            return
        with self._connect_to(legacy_path) as legacy_conn:
            legacy_exists = legacy_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'operational_events' LIMIT 1"
            ).fetchone()
            if legacy_exists is None:
                return
            legacy_rows = legacy_conn.execute(
                """
                SELECT id, created_at, category, severity, core_id, node_id, node_key, action, message, payload
                FROM operational_events
                ORDER BY id ASC
                """
            ).fetchall()
        if not legacy_rows:
            return
        def _migrate(conn: sqlite3.Connection) -> None:
            conn.executemany(
                """
                INSERT INTO operational_events (
                    id, created_at, category, severity, core_id, node_id, node_key,
                    action, message, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(row["id"]),
                        str(row["created_at"]),
                        str(row["category"]),
                        str(row["severity"]),
                        row["core_id"],
                        row["node_id"],
                        row["node_key"],
                        str(row["action"]),
                        str(row["message"]),
                        str(row["payload"]),
                    )
                    for row in legacy_rows
                ],
            )
        self._write("migrate operational events from legacy db", _migrate)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._sqlite.connect() as conn:
            yield conn

    @contextmanager
    def _connect_to(self, path: Path) -> Iterator[sqlite3.Connection]:
        helper = SQLiteAccess(path, label="operational_events_legacy")
        with helper.connect() as conn:
            yield conn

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

    def flush_pending_writes(self, timeout: float | None = None) -> bool:
        return self._background_writer.flush(timeout=timeout)

    def _flush_before_access(self) -> None:
        if not self.flush_pending_writes():  # pragma: no cover - no timeout means completion
            raise TimeoutError("timed out waiting for pending operational event writes")

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
        payload: dict[str, Any]
        try:
            parsed = json.loads(str(row["payload"]))
            payload = parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            payload = {}
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "category": str(row["category"]),
            "severity": str(row["severity"]),
            "core_id": row["core_id"],
            "node_id": row["node_id"],
            "node_key": row["node_key"],
            "action": str(row["action"]),
            "message": str(row["message"]),
            "payload": payload,
        }
