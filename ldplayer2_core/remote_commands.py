from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
from itertools import count
import json
import math
import os
import re
import sqlite3
from stat import S_ISREG
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from secrets import compare_digest
from typing import Any, Callable, Iterable, Iterator, Protocol, TypeVar

from fastapi import WebSocket
import cv2
import numpy as np

from .config import AppConfig, PROJECT_ROOT, core_ops_to_raw, load_config
from .events import LaunchDeferred
from .identity import validate_core_id
from .ld5_runtime import validated_host_memory
from .live_capture import validate_png_ihdr_dimensions
from .logger import log
from .sqlite_helpers import SQLiteAccess


T = TypeVar("T")

PREVIEW_HISTORY_THUMBNAIL_MAX_EDGE = 142
PREVIEW_HISTORY_THUMBNAIL_JPEG_QUALITY = 52
MAX_PENDING_COMMANDS_PER_CORE = 128
MAX_REMOTE_COMMAND_TIMEOUT_SECONDS = 300.0
COMMAND_CANCEL_SEND_TIMEOUT_SECONDS = 1.0
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
CORE_CREDENTIALS_CHANGED_REASON = "core credentials changed; update token and reconnect"
_core_connection_generations = count()


def _as_local_naive_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone().replace(tzinfo=None)


def _local_timestamp(value: datetime) -> float:
    if value.tzinfo is not None:
        return value.timestamp()
    try:
        return value.timestamp()
    except (OSError, OverflowError, ValueError):
        local_tz = datetime.now().astimezone().tzinfo
        return value.replace(tzinfo=local_tz).timestamp()


def _validated_preview_file_size(path: Path) -> int | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
        if not data:
            return None
        if path.suffix == ".png":
            validate_png_ihdr_dimensions(data)
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    except (OSError, ValueError, cv2.error):
        return None
    return len(data) if image is not None else None


PREVIEW_RETRY_SECONDS = (30, 60, 120, 300)


class RemoteCoreError(RuntimeError):
    def __init__(self, message: str, *, error_code: str | None = None, vm_touched: bool = False) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.vm_touched = vm_touched


class PreviewHistoryStore:
    _REBUILD_JOB_NAME = "preview_history"
    _UPSERT_SQL = """
        INSERT INTO preview_history (
            core_id, node_id, image_id, captured_at, size,
            event_preview, filename, thumbnail_filename, indexed_at,
            rebuild_generation
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(core_id, node_id, image_id) DO UPDATE SET
            captured_at = excluded.captured_at,
            size = excluded.size,
            event_preview = excluded.event_preview,
            filename = excluded.filename,
            thumbnail_filename = excluded.thumbnail_filename,
            indexed_at = excluded.indexed_at,
            rebuild_generation = excluded.rebuild_generation
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        path = Path(db_path) if db_path is not None else PROJECT_ROOT / "data" / "ldplayer2_preview_history.sqlite3"
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        self.db_path = path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._sqlite = SQLiteAccess(self.db_path, label="preview_history")
        self._init_schema()

    def upsert(
        self,
        *,
        core_id: str,
        node_id: int,
        image_id: str,
        captured_at: datetime,
        size: int,
        event_preview: bool,
        filename: str,
        thumbnail_filename: str,
    ) -> None:
        captured_at_text = _as_local_naive_datetime(captured_at).isoformat()
        def _upsert(conn: sqlite3.Connection) -> None:
            rebuild_generation = self._current_rebuild_generation(conn)
            conn.execute(
                self._UPSERT_SQL,
                (
                    str(core_id),
                    int(node_id),
                    str(image_id),
                    captured_at_text,
                    int(size),
                    1 if event_preview else 0,
                    str(filename),
                    str(thumbnail_filename),
                    datetime.now().isoformat(),
                    rebuild_generation,
                ),
            )
        self._write("upsert preview history row", _upsert)

    def list(self, core_id: str, node_id: int, *, event_preview: bool | None = None) -> list[dict[str, Any]]:
        clauses = ["core_id = ?", "node_id = ?"]
        params: list[Any] = [str(core_id), int(node_id)]
        if event_preview is not None:
            clauses.append("event_preview = ?")
            params.append(1 if event_preview else 0)
        def _list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                       filename, thumbnail_filename
                FROM preview_history
                WHERE {' AND '.join(clauses)}
                ORDER BY captured_at ASC, image_id ASC
                """,
                params,
            ).fetchall()
        rows = self._read("list preview history rows", _list)
        return [self._row_to_item(row) for row in rows]

    def list_page(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        limit: int,
        cursor: str | None = None,
        event_preview: bool | None = None,
    ) -> dict[str, Any]:
        safe_limit = max(1, int(limit))
        cursor_value = self._decode_cursor(cursor) if cursor else None
        clauses = ["core_id = ?", "node_id = ?"]
        params: list[Any] = [str(core_id), int(node_id)]
        if start_at is not None:
            clauses.append("captured_at >= ?")
            params.append(_as_local_naive_datetime(start_at).isoformat())
        if end_at is not None:
            clauses.append("captured_at <= ?")
            params.append(_as_local_naive_datetime(end_at).isoformat())
        if event_preview is not None:
            clauses.append("event_preview = ?")
            params.append(1 if event_preview else 0)
        count_clauses = list(clauses)
        count_params = list(params)
        if cursor_value is not None:
            cursor_captured_at, cursor_image_id = cursor_value
            clauses.append("(captured_at > ? OR (captured_at = ? AND image_id > ?))")
            params.extend([cursor_captured_at, cursor_captured_at, cursor_image_id])

        def _list_page(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], sqlite3.Row | None]:
            rows = conn.execute(
                f"""
                SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                       filename, thumbnail_filename
                FROM preview_history
                WHERE {' AND '.join(clauses)}
                ORDER BY captured_at ASC, image_id ASC
                LIMIT ?
                """,
                [*params, safe_limit + 1],
            ).fetchall()
            count_row = conn.execute(
                f"SELECT COUNT(*) AS count FROM preview_history WHERE {' AND '.join(count_clauses)}",
                count_params,
            ).fetchone()
            return rows, count_row

        rows, count_row = self._read("list preview history page", _list_page)
        has_more = len(rows) > safe_limit
        visible_rows = rows[:safe_limit]
        items = [self._row_to_item(row) for row in visible_rows]
        next_cursor = None
        if has_more and visible_rows:
            last_row = visible_rows[-1]
            next_cursor = self._encode_cursor(str(last_row["captured_at"]), str(last_row["image_id"]))
        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "total_count": int(count_row["count"]) if count_row is not None else 0,
        }

    def summary(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        bucket_count: int,
        span: timedelta | None = None,
    ) -> dict[str, Any]:
        safe_bucket_count = max(1, min(1024, int(bucket_count)))

        def _summary(
            conn: sqlite3.Connection,
        ) -> tuple[sqlite3.Row | None, sqlite3.Row | None, list[sqlite3.Row], str | None, str | None]:
            history_row = conn.execute(
                """
                SELECT MIN(captured_at) AS history_start, MAX(captured_at) AS history_end,
                       COUNT(*) AS total_count, MAX(indexed_at) AS last_indexed_at
                FROM preview_history
                WHERE core_id = ? AND node_id = ?
                """,
                (str(core_id), int(node_id)),
            ).fetchone()
            history_start = str(history_row["history_start"]) if history_row and history_row["history_start"] else None
            history_end = str(history_row["history_end"]) if history_row and history_row["history_end"] else None
            resolved_start = _as_local_naive_datetime(start_at).isoformat() if start_at is not None else history_start
            resolved_end = _as_local_naive_datetime(end_at).isoformat() if end_at is not None else history_end
            if start_at is None and span is not None and history_end is not None:
                resolved_start = (datetime.fromisoformat(history_end) - span).isoformat()
            if resolved_end is None:
                resolved_end = datetime.now().isoformat()
            if resolved_start is None:
                end_value = datetime.fromisoformat(resolved_end)
                resolved_start = (end_value - (span or timedelta(milliseconds=1))).isoformat()
            start_value = datetime.fromisoformat(resolved_start)
            end_value = datetime.fromisoformat(resolved_end)
            if end_value <= start_value:
                end_value = start_value + timedelta(milliseconds=1)
                resolved_end = end_value.isoformat()
            # API ranges expand the inclusive SQL end bound within its millisecond;
            # bucket geometry still follows the serialized whole-millisecond window.
            window_start_ms = self._datetime_to_ms(start_value)
            window_end_ms = self._datetime_to_ms(end_value)
            window_duration_ms = max(1, window_end_ms - window_start_ms)
            window_start_second = start_value.replace(microsecond=0).isoformat()
            window_start_fraction_ms = start_value.microsecond // 1000
            window_row = conn.execute(
                """
                SELECT COUNT(*) AS total_count,
                       SUM(CASE WHEN event_preview = 0 THEN 1 ELSE 0 END) AS regular_count,
                       SUM(CASE WHEN event_preview = 1 THEN 1 ELSE 0 END) AS event_preview_count,
                       MAX(indexed_at) AS last_indexed_at
                FROM preview_history
                WHERE core_id = ? AND node_id = ? AND captured_at >= ? AND captured_at <= ?
                """,
                (str(core_id), int(node_id), resolved_start, resolved_end),
            ).fetchone()
            rows = conn.execute(
                """
                WITH bucketed AS (
                    SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                           filename, thumbnail_filename,
                           MIN(?, MAX(0, CAST(
                               (((
                                   CAST(strftime('%s', substr(captured_at, 1, 19)) AS INTEGER)
                                   - CAST(strftime('%s', ?) AS INTEGER)
                               ) * 1000
                               + CAST(substr(substr(captured_at, 21) || '000', 1, 3) AS INTEGER)
                               - ?) * ?) / ?
                               AS INTEGER
                           ))) AS bucket_index
                    FROM preview_history
                    WHERE core_id = ? AND node_id = ? AND captured_at >= ? AND captured_at <= ?
                ), ranked AS (
                    SELECT *,
                           COUNT(*) OVER (PARTITION BY bucket_index, event_preview) AS category_count,
                           ROW_NUMBER() OVER (
                               PARTITION BY bucket_index, event_preview
                               ORDER BY captured_at ASC, image_id ASC
                           ) AS category_rank
                    FROM bucketed
                )
                SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                       filename, thumbnail_filename, bucket_index, category_count
                FROM ranked
                WHERE category_rank = 1
                ORDER BY bucket_index ASC, event_preview ASC
                """,
                (
                    safe_bucket_count - 1,
                    window_start_second,
                    window_start_fraction_ms,
                    safe_bucket_count,
                    window_duration_ms,
                    str(core_id),
                    int(node_id),
                    resolved_start,
                    resolved_end,
                ),
            ).fetchall()
            return history_row, window_row, rows, resolved_start, resolved_end

        history_row, window_row, rows, resolved_start_text, resolved_end_text = self._read(
            "summarize preview history",
            _summary,
        )
        history_start_text = str(history_row["history_start"]) if history_row and history_row["history_start"] else None
        history_end_text = str(history_row["history_end"]) if history_row and history_row["history_end"] else None
        resolved_start = datetime.fromisoformat(resolved_start_text) if resolved_start_text else None
        resolved_end = datetime.fromisoformat(resolved_end_text) if resolved_end_text else None
        history_start_ms = self._datetime_to_ms(datetime.fromisoformat(history_start_text)) if history_start_text else None
        history_end_ms = self._datetime_to_ms(datetime.fromisoformat(history_end_text)) if history_end_text else None
        window_start_ms = self._datetime_to_ms(resolved_start) if resolved_start is not None else None
        window_end_ms = self._datetime_to_ms(resolved_end) if resolved_end is not None else None
        buckets = [
            {
                "index": index,
                "start_ms": (
                    window_start_ms + ((window_end_ms - window_start_ms) * index) // safe_bucket_count
                    if window_start_ms is not None and window_end_ms is not None
                    else None
                ),
                "end_ms": (
                    window_start_ms + ((window_end_ms - window_start_ms) * (index + 1)) // safe_bucket_count
                    if window_start_ms is not None and window_end_ms is not None
                    else None
                ),
                "regular_count": 0,
                "event_preview_count": 0,
                "regular_item": None,
                "event_item": None,
            }
            for index in range(safe_bucket_count)
        ]
        for row in rows:
            bucket = buckets[int(row["bucket_index"])]
            item = self._row_to_item(row)
            if bool(row["event_preview"]):
                bucket["event_preview_count"] = int(row["category_count"])
                bucket["event_item"] = item
            else:
                bucket["regular_count"] = int(row["category_count"])
                bucket["regular_item"] = item
        total_count = int(window_row["total_count"] or 0) if window_row is not None else 0
        regular_count = int(window_row["regular_count"] or 0) if window_row is not None else 0
        event_count = int(window_row["event_preview_count"] or 0) if window_row is not None else 0
        revision_source = ":".join(
            [
                str(history_row["total_count"] or 0) if history_row is not None else "0",
                str(history_row["last_indexed_at"] or "") if history_row is not None else "",
                history_start_text or "",
                history_end_text or "",
                resolved_start_text or "",
                resolved_end_text or "",
                str(safe_bucket_count),
                str(total_count),
                str(regular_count),
                str(event_count),
                str(window_row["last_indexed_at"] or "") if window_row is not None else "",
            ]
        )
        return {
            "history_start_ms": history_start_ms,
            "history_end_ms": history_end_ms,
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "total_count": total_count,
            "regular_count": regular_count,
            "event_preview_count": event_count,
            "bucket_count": safe_bucket_count,
            "revision": hashlib.sha256(revision_source.encode("utf-8")).hexdigest()[:20],
            "buckets": buckets,
        }

    def nearest(
        self,
        core_id: str,
        node_id: int,
        target_at: datetime,
        *,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        event_preview: bool | None = None,
    ) -> dict[str, Any] | None:
        safe_target_at = _as_local_naive_datetime(target_at)
        target_text = safe_target_at.isoformat()
        clauses = ["core_id = ?", "node_id = ?"]
        params: list[Any] = [str(core_id), int(node_id)]
        if start_at is not None:
            clauses.append("captured_at >= ?")
            params.append(_as_local_naive_datetime(start_at).isoformat())
        if end_at is not None:
            clauses.append("captured_at <= ?")
            params.append(_as_local_naive_datetime(end_at).isoformat())
        if event_preview is not None:
            clauses.append("event_preview = ?")
            params.append(1 if event_preview else 0)
        where_clause = " AND ".join(clauses)

        def _nearest(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
            columns = "core_id, node_id, image_id, captured_at, size, event_preview, filename, thumbnail_filename"
            before = conn.execute(
                f"""
                SELECT {columns} FROM preview_history
                WHERE {where_clause} AND captured_at <= ?
                ORDER BY captured_at DESC, image_id DESC LIMIT 1
                """,
                [*params, target_text],
            ).fetchone()
            after = conn.execute(
                f"""
                SELECT {columns} FROM preview_history
                WHERE {where_clause} AND captured_at > ?
                ORDER BY captured_at ASC, image_id ASC LIMIT 1
                """,
                [*params, target_text],
            ).fetchone()
            return before, after

        before, after = self._read("find nearest preview history row", _nearest)
        if before is None:
            return self._row_to_item(after) if after is not None else None
        if after is None:
            return self._row_to_item(before)
        before_delta = abs((datetime.fromisoformat(str(before["captured_at"])) - safe_target_at).total_seconds())
        after_delta = abs((datetime.fromisoformat(str(after["captured_at"])) - safe_target_at).total_seconds())
        return self._row_to_item(before if before_delta <= after_delta else after)

    def context(
        self,
        core_id: str,
        node_id: int,
        image_id: str,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        event_preview: bool | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["core_id = ?", "node_id = ?"]
        params: list[Any] = [str(core_id), int(node_id)]
        if start_at is not None:
            clauses.append("captured_at >= ?")
            params.append(_as_local_naive_datetime(start_at).isoformat())
        if end_at is not None:
            clauses.append("captured_at <= ?")
            params.append(_as_local_naive_datetime(end_at).isoformat())
        if event_preview is not None:
            clauses.append("event_preview = ?")
            params.append(1 if event_preview else 0)
        where_clause = " AND ".join(clauses)

        def _context(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None, sqlite3.Row | None]:
            columns = "core_id, node_id, image_id, captured_at, size, event_preview, filename, thumbnail_filename"
            current = conn.execute(
                f"SELECT {columns} FROM preview_history WHERE {where_clause} AND image_id = ? LIMIT 1",
                [*params, str(image_id)],
            ).fetchone()
            if current is None:
                return None, None, None, None, None
            captured_at = str(current["captured_at"])
            current_id = str(current["image_id"])
            index_row = conn.execute(
                f"""
                SELECT COUNT(*) AS count FROM preview_history
                WHERE {where_clause}
                  AND (captured_at < ? OR (captured_at = ? AND image_id < ?))
                """,
                [*params, captured_at, captured_at, current_id],
            ).fetchone()
            total_row = conn.execute(
                f"SELECT COUNT(*) AS count FROM preview_history WHERE {where_clause}",
                params,
            ).fetchone()
            previous = conn.execute(
                f"""
                SELECT {columns} FROM preview_history
                WHERE {where_clause}
                  AND (captured_at < ? OR (captured_at = ? AND image_id < ?))
                ORDER BY captured_at DESC, image_id DESC LIMIT 1
                """,
                [*params, captured_at, captured_at, current_id],
            ).fetchone()
            following = conn.execute(
                f"""
                SELECT {columns} FROM preview_history
                WHERE {where_clause}
                  AND (captured_at > ? OR (captured_at = ? AND image_id > ?))
                ORDER BY captured_at ASC, image_id ASC LIMIT 1
                """,
                [*params, captured_at, captured_at, current_id],
            ).fetchone()
            return current, index_row, total_row, previous, following

        current, index_row, total_row, previous, following = self._read("load preview history context", _context)
        if current is None:
            return None
        return {
            "item": self._row_to_item(current),
            "index": int(index_row["count"] or 0) if index_row is not None else 0,
            "total": int(total_row["count"] or 0) if total_row is not None else 0,
            "previous": self._row_to_item(previous) if previous is not None else None,
            "next": self._row_to_item(following) if following is not None else None,
        }

    def latest(self, core_id: str, node_id: int, *, event_preview: bool | None = None) -> dict[str, Any] | None:
        return self._read("load latest preview history row",
                          lambda conn: self._latest(conn, core_id, node_id, event_preview))

    def latest_many(self, pairs: Iterable[tuple[str, int]]) -> dict[str, dict[str, Any] | None]:
        pairs = tuple(dict.fromkeys(pairs))
        return self._read("load latest preview history rows", lambda conn: {
            f"{core}:{node}": self._latest(conn, core, node) for core, node in pairs
        }) if pairs else {}

    def _latest(self, conn: sqlite3.Connection, core_id: str, node_id: int,
                event_preview: bool | None = None) -> dict[str, Any] | None:
        clauses = ["core_id = ?", "node_id = ?"]
        params: list[Any] = [str(core_id), int(node_id)]
        if event_preview is not None:
            clauses.append("event_preview = ?")
            params.append(1 if event_preview else 0)
        row = conn.execute(
            f"""
            SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                   filename, thumbnail_filename
            FROM preview_history
            WHERE {' AND '.join(clauses)}
            ORDER BY captured_at DESC, image_id DESC
            LIMIT 1
            """, params,
        ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def count(self) -> int:
        row = self._read(
            "count preview history rows",
            lambda conn: conn.execute("SELECT count FROM preview_history_size WHERE id = 1").fetchone(),
        )
        return int(row["count"]) if row is not None else 0

    def filename(self, core_id: str, node_id: int, image_id: str) -> str | None:
        row = self._read(
            "load preview history filename",
            lambda conn: conn.execute(
                "SELECT filename FROM preview_history WHERE core_id = ? AND node_id = ? AND image_id = ?",
                (core_id, node_id, image_id),
            ).fetchone(),
        )
        return str(row["filename"]) if row is not None else None

    def bulk_upsert(
        self,
        rows: Iterable[tuple[Any, ...]],
        *,
        rebuild_generation: int | None = None,
    ) -> int:
        materialized = list(rows)
        if not materialized:
            return 0
        def _bulk_upsert(conn: sqlite3.Connection) -> None:
            generation = (
                self._current_rebuild_generation(conn)
                if rebuild_generation is None
                else max(0, int(rebuild_generation))
            )
            conn.executemany(
                self._UPSERT_SQL,
                [(*row, generation) for row in materialized],
            )
        self._write("bulk upsert preview history rows", _bulk_upsert)
        return len(materialized)

    def preview_history_rebuild_status(self) -> dict[str, Any]:
        def _status(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
            row = conn.execute(
                """
                SELECT state, cursor_core_id, cursor_node_id, cursor_image_id,
                       scanned_nodes, total_nodes, started_at, updated_at,
                       completed_at, last_error, rebuild_generation
                FROM preview_history_rebuild_state
                WHERE job_name = ?
                """,
                (self._REBUILD_JOB_NAME,),
            ).fetchone()
            count_row = conn.execute("SELECT count FROM preview_history_size WHERE id = 1").fetchone()
            return row, count_row
        row, count_row = self._read("load preview history rebuild status", _status)
        indexed_items = int(count_row["count"]) if count_row is not None else 0
        if row is None:
            return {
                "state": "pending",
                "cursor_core_id": None,
                "cursor_node_id": None,
                "cursor_image_id": None,
                "scanned_nodes": 0,
                "total_nodes": 0,
                "started_at": None,
                "updated_at": None,
                "completed_at": None,
                "last_error": None,
                "indexed_items": indexed_items,
                "rebuild_generation": 0,
            }
        return {
            "state": str(row["state"]),
            "cursor_core_id": str(row["cursor_core_id"]) if row["cursor_core_id"] is not None else None,
            "cursor_node_id": int(row["cursor_node_id"]) if row["cursor_node_id"] is not None else None,
            "cursor_image_id": str(row["cursor_image_id"]) if row["cursor_image_id"] is not None else None,
            "scanned_nodes": int(row["scanned_nodes"] or 0),
            "total_nodes": int(row["total_nodes"] or 0),
            "started_at": str(row["started_at"]) if row["started_at"] is not None else None,
            "updated_at": str(row["updated_at"]) if row["updated_at"] is not None else None,
            "completed_at": str(row["completed_at"]) if row["completed_at"] is not None else None,
            "last_error": str(row["last_error"]) if row["last_error"] is not None else None,
            "indexed_items": indexed_items,
            "rebuild_generation": int(row["rebuild_generation"] or 0),
        }

    def begin_preview_history_rebuild(self) -> dict[str, Any]:
        now = datetime.now().isoformat()

        def _begin(conn: sqlite3.Connection) -> tuple[dict[str, Any], int]:
            row = conn.execute(
                """
                SELECT state, cursor_core_id, cursor_node_id, cursor_image_id,
                       scanned_nodes, total_nodes, started_at, rebuild_generation
                FROM preview_history_rebuild_state
                WHERE job_name = ?
                """,
                (self._REBUILD_JOB_NAME,),
            ).fetchone()
            stored_generation = int(row["rebuild_generation"] or 0) if row is not None else 0
            resume = (
                row is not None
                and str(row["state"]) in {"running", "failed"}
                and stored_generation > 0
            )
            if resume:
                generation = stored_generation
                cursor_core_id = str(row["cursor_core_id"]) if row["cursor_core_id"] is not None else None
                cursor_node_id = int(row["cursor_node_id"]) if row["cursor_node_id"] is not None else None
                cursor_image_id = str(row["cursor_image_id"]) if row["cursor_image_id"] is not None else None
                scanned_nodes = int(row["scanned_nodes"] or 0)
                total_nodes = int(row["total_nodes"] or 0)
                started_at = str(row["started_at"] or now)
            else:
                generation = max(0, stored_generation) + 1
                cursor_core_id = None
                cursor_node_id = None
                cursor_image_id = None
                scanned_nodes = 0
                total_nodes = 0
                started_at = now
            self._set_rebuild_state_row(
                conn,
                state="running",
                generation=generation,
                cursor_core_id=cursor_core_id,
                cursor_node_id=cursor_node_id,
                cursor_image_id=cursor_image_id,
                scanned_nodes=scanned_nodes,
                total_nodes=total_nodes,
                started_at=started_at,
                updated_at=now,
                completed_at=None,
                last_error=None,
            )
            count_row = conn.execute("SELECT count FROM preview_history_size WHERE id = 1").fetchone()
            return (
                {
                    "state": "running",
                    "cursor_core_id": cursor_core_id,
                    "cursor_node_id": cursor_node_id,
                    "cursor_image_id": cursor_image_id,
                    "scanned_nodes": scanned_nodes,
                    "total_nodes": total_nodes,
                    "started_at": started_at,
                    "updated_at": now,
                    "completed_at": None,
                    "last_error": None,
                    "rebuild_generation": generation,
                },
                int(count_row["count"]) if count_row is not None else 0,
            )

        result, indexed_items = self._write("begin preview history rebuild", _begin)
        return {**result, "indexed_items": indexed_items}

    def set_preview_history_rebuild_status(
        self,
        *,
        state: str,
        cursor_core_id: str | None,
        cursor_node_id: int | None,
        cursor_image_id: str | None,
        scanned_nodes: int,
        total_nodes: int,
        started_at: str | None,
        completed_at: str | None,
        last_error: str | None,
        rebuild_generation: int | None = None,
    ) -> dict[str, Any]:
        updated_at = datetime.now().isoformat()
        def _set_status(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, int]:
            generation = (
                self._current_rebuild_generation(conn)
                if rebuild_generation is None
                else max(0, int(rebuild_generation))
            )
            self._set_rebuild_state_row(
                conn,
                state=state,
                generation=generation,
                cursor_core_id=cursor_core_id,
                cursor_node_id=cursor_node_id,
                cursor_image_id=cursor_image_id,
                scanned_nodes=scanned_nodes,
                total_nodes=total_nodes,
                started_at=started_at,
                updated_at=updated_at,
                completed_at=completed_at,
                last_error=last_error,
            )
            count_row = conn.execute("SELECT count FROM preview_history_size WHERE id = 1").fetchone()
            return count_row, generation
        count_row, generation = self._write("set preview history rebuild status", _set_status)
        indexed_items = int(count_row["count"]) if count_row is not None else 0
        return {
            "state": str(state),
            "cursor_core_id": str(cursor_core_id) if cursor_core_id is not None else None,
            "cursor_node_id": int(cursor_node_id) if cursor_node_id is not None else None,
            "cursor_image_id": str(cursor_image_id) if cursor_image_id is not None else None,
            "scanned_nodes": int(scanned_nodes),
            "total_nodes": int(total_nodes),
            "started_at": str(started_at) if started_at is not None else None,
            "updated_at": updated_at,
            "completed_at": str(completed_at) if completed_at is not None else None,
            "last_error": str(last_error) if last_error is not None else None,
            "indexed_items": indexed_items,
            "rebuild_generation": generation,
        }

    def complete_preview_history_rebuild(
        self,
        *,
        rebuild_generation: int,
        scanned_nodes: int,
        total_nodes: int,
        started_at: str,
        stale_rows: Iterable[tuple[str, int, str, str]] = (),
    ) -> dict[str, Any]:
        generation = max(1, int(rebuild_generation))
        materialized_stale_rows = [
            (str(core_id), int(node_id), str(image_id), str(indexed_at), generation)
            for core_id, node_id, image_id, indexed_at in stale_rows
        ]
        completed_at = datetime.now().isoformat()

        def _complete(conn: sqlite3.Connection) -> sqlite3.Row | None:
            conn.execute(
                "DELETE FROM preview_history WHERE rebuild_generation != ?",
                (generation,),
            )
            if materialized_stale_rows:
                conn.executemany(
                    """
                    DELETE FROM preview_history
                    WHERE core_id = ? AND node_id = ? AND image_id = ?
                      AND indexed_at = ? AND rebuild_generation = ?
                    """,
                    materialized_stale_rows,
                )
            self._set_rebuild_state_row(
                conn,
                state="completed",
                generation=generation,
                cursor_core_id=None,
                cursor_node_id=None,
                cursor_image_id=None,
                scanned_nodes=scanned_nodes,
                total_nodes=total_nodes,
                started_at=started_at,
                updated_at=completed_at,
                completed_at=completed_at,
                last_error=None,
            )
            return conn.execute("SELECT count FROM preview_history_size WHERE id = 1").fetchone()

        count_row = self._write("sweep and complete preview history rebuild", _complete)
        return {
            "state": "completed",
            "cursor_core_id": None,
            "cursor_node_id": None,
            "cursor_image_id": None,
            "scanned_nodes": int(scanned_nodes),
            "total_nodes": int(total_nodes),
            "started_at": str(started_at),
            "updated_at": completed_at,
            "completed_at": completed_at,
            "last_error": None,
            "indexed_items": int(count_row["count"]) if count_row is not None else 0,
            "rebuild_generation": generation,
        }

    def preview_history_rebuild_rows(
        self,
        rebuild_generation: int,
    ) -> list[tuple[str, int, str, str, str]]:
        generation = max(1, int(rebuild_generation))

        def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                """
                SELECT core_id, node_id, image_id, indexed_at, filename
                FROM preview_history
                WHERE rebuild_generation = ?
                ORDER BY core_id ASC, node_id ASC, image_id ASC
                """,
                (generation,),
            ).fetchall()

        rows = self._read("list marked preview history rebuild rows", _rows)
        return [
            (
                str(row["core_id"]),
                int(row["node_id"]),
                str(row["image_id"]),
                str(row["indexed_at"]),
                str(row["filename"]),
            )
            for row in rows
        ]

    def prune_candidates(
        self,
        core_id: str,
        node_id: int,
        *,
        normal_limit: int,
        event_cutoff: datetime | None = None,
    ) -> list[str]:
        def _prune_candidates(conn: sqlite3.Connection) -> list[str]:
            normal_rows = conn.execute(
                """
                SELECT image_id
                FROM preview_history
                WHERE core_id = ? AND node_id = ? AND event_preview = 0
                ORDER BY captured_at DESC, image_id DESC
                LIMIT -1 OFFSET ?
                """,
                (str(core_id), int(node_id), max(1, int(normal_limit))),
            ).fetchall()
            event_rows = []
            if event_cutoff is not None:
                event_rows = conn.execute(
                    """
                    SELECT image_id
                    FROM preview_history
                    WHERE core_id = ? AND node_id = ? AND event_preview = 1 AND captured_at < ?
                    """,
                    (str(core_id), int(node_id), _as_local_naive_datetime(event_cutoff).isoformat()),
                ).fetchall()
            return [str(row[0]) for row in normal_rows + event_rows]
        return self._read("list preview prune candidates", _prune_candidates)

    def expired_event_previews(
        self, cutoff: datetime, limit: int, after: tuple[str, str, int, str] | None,
    ) -> list[tuple[str, str, int, str]]:
        where = "event_preview = 1 AND captured_at < ?"
        params: list[Any] = [_as_local_naive_datetime(cutoff).isoformat()]
        if after is not None:
            where += " AND (captured_at, core_id, node_id, image_id) > (?, ?, ?, ?)"
            params.extend(after)

        def select(conn: sqlite3.Connection) -> list[tuple[str, str, int, str]]:
            return [tuple(row) for row in conn.execute(
                f"""
                SELECT captured_at, core_id, node_id, image_id
                FROM preview_history
                WHERE {where}
                ORDER BY captured_at, core_id, node_id, image_id
                LIMIT ?
                """,
                (*params, limit),
            )]

        return self._read("list expired event previews", select)

    def delete(self, core_id: str, node_id: int, image_ids: list[str]) -> None:
        if not image_ids:
            return
        def _delete(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "DELETE FROM preview_history WHERE core_id = ? AND node_id = ? AND image_id = ?",
                [(str(core_id), int(node_id), str(image_id)) for image_id in image_ids],
            )
        self._write("delete preview history rows", _delete)

    def find_nearest_event_preview(
        self,
        core_id: str,
        node_id: int,
        target_times: list[datetime],
        *,
        max_seconds: int,
    ) -> dict[str, Any] | None:
        best_item: dict[str, Any] | None = None
        best_delta: float | None = None
        for target_time in target_times:
            target = _as_local_naive_datetime(target_time)
            start_at = (target - timedelta(seconds=max_seconds)).isoformat()
            end_at = (target + timedelta(seconds=max_seconds)).isoformat()
            rows = self._list_event_previews_between(core_id, node_id, start_at, end_at)
            for row in rows:
                item = self._row_to_item(row)
                item_time = datetime.fromisoformat(str(item["captured_at"]))
                delta = abs((item_time - target).total_seconds())
                if best_delta is None or delta < best_delta:
                    best_delta = delta
                    best_item = item
        return best_item

    def list_event_previews_for_nodes_between(
        self,
        node_refs: Iterable[tuple[str, int]],
        start_at: datetime,
        end_at: datetime,
    ) -> dict[tuple[str, int], list[dict[str, Any]]]:
        pairs = sorted({(str(core_id), int(node_id)) for core_id, node_id in node_refs if str(core_id)})
        if not pairs:
            return {}
        pair_clauses = []
        params: list[Any] = [start_at.isoformat(), end_at.isoformat()]
        for core_id, node_id in pairs:
            pair_clauses.append("(core_id = ? AND node_id = ?)")
            params.extend([core_id, node_id])
        def _list_between(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                       filename, thumbnail_filename
                FROM preview_history
                WHERE event_preview = 1
                  AND captured_at >= ? AND captured_at <= ?
                  AND ({' OR '.join(pair_clauses)})
                ORDER BY core_id ASC, node_id ASC, captured_at ASC, image_id ASC
                """,
                params,
            ).fetchall()
        rows = self._read("list preview history rows between node ranges", _list_between)
        grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for row in rows:
            key = (str(row["core_id"]), int(row["node_id"]))
            grouped.setdefault(key, []).append(self._row_to_item(row))
        return grouped

    def delete_node(self, core_id: str, node_id: int) -> None:
        def _delete_node(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM preview_history WHERE core_id = ? AND node_id = ?",
                (str(core_id), int(node_id)),
            )
        self._write("delete preview history node", _delete_node)

    def _list_event_previews_between(self, core_id: str, node_id: int, start_at: str, end_at: str) -> list[sqlite3.Row]:
        return self._read(
            "list event preview rows between timestamps",
            lambda conn: conn.execute(
                """
                SELECT core_id, node_id, image_id, captured_at, size, event_preview,
                       filename, thumbnail_filename
                FROM preview_history
                WHERE core_id = ? AND node_id = ? AND event_preview = 1
                  AND captured_at >= ? AND captured_at <= ?
                ORDER BY captured_at ASC, image_id ASC
                """,
                (str(core_id), int(node_id), start_at, end_at),
            ).fetchall(),
        )

    def _init_schema(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS preview_history (
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    image_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    event_preview INTEGER NOT NULL DEFAULT 0,
                    filename TEXT NOT NULL,
                    thumbnail_filename TEXT NOT NULL,
                    indexed_at TEXT NOT NULL,
                    rebuild_generation INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (core_id, node_id, image_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_preview_history_node_time
                ON preview_history(core_id, node_id, captured_at, image_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_preview_history_event_time
                ON preview_history(core_id, node_id, event_preview, captured_at, image_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_preview_history_event_expiry
                ON preview_history(captured_at, core_id, node_id, image_id) WHERE event_preview = 1
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS preview_history_rebuild_state (
                    job_name TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    cursor_core_id TEXT,
                    cursor_node_id INTEGER,
                    cursor_image_id TEXT,
                    scanned_nodes INTEGER NOT NULL DEFAULT 0,
                    total_nodes INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    last_error TEXT,
                    rebuild_generation INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            history_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(preview_history)").fetchall()
            }
            if "rebuild_generation" not in history_columns:
                conn.execute(
                    "ALTER TABLE preview_history ADD COLUMN rebuild_generation INTEGER NOT NULL DEFAULT 0"
                )
            rebuild_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(preview_history_rebuild_state)").fetchall()
            }
            if "rebuild_generation" not in rebuild_columns:
                conn.execute(
                    """
                    ALTER TABLE preview_history_rebuild_state
                    ADD COLUMN rebuild_generation INTEGER NOT NULL DEFAULT 0
                    """
                )
            conn.execute("CREATE TABLE IF NOT EXISTS preview_history_size (id INTEGER PRIMARY KEY, count INTEGER NOT NULL)")
            conn.execute("""
                INSERT INTO preview_history_size
                SELECT 1, (SELECT COUNT(*) FROM preview_history)
                WHERE NOT EXISTS (SELECT 1 FROM preview_history_size WHERE id = 1)
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS preview_history_size_insert BEFORE INSERT ON preview_history
                WHEN NOT EXISTS (SELECT 1 FROM preview_history
                    WHERE core_id = NEW.core_id AND node_id = NEW.node_id AND image_id = NEW.image_id)
                BEGIN UPDATE preview_history_size SET count = count + 1 WHERE id = 1; END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS preview_history_size_delete AFTER DELETE ON preview_history
                BEGIN UPDATE preview_history_size SET count = count - 1 WHERE id = 1; END
            """)
        self._write("init preview history schema", _init)

    def _current_rebuild_generation(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            """
            SELECT rebuild_generation
            FROM preview_history_rebuild_state
            WHERE job_name = ?
            """,
            (self._REBUILD_JOB_NAME,),
        ).fetchone()
        return max(0, int(row["rebuild_generation"] or 0)) if row is not None else 0

    def _set_rebuild_state_row(
        self,
        conn: sqlite3.Connection,
        *,
        state: str,
        generation: int,
        cursor_core_id: str | None,
        cursor_node_id: int | None,
        cursor_image_id: str | None,
        scanned_nodes: int,
        total_nodes: int,
        started_at: str | None,
        updated_at: str,
        completed_at: str | None,
        last_error: str | None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO preview_history_rebuild_state (
                job_name, state, cursor_core_id, cursor_node_id, cursor_image_id,
                scanned_nodes, total_nodes, started_at, updated_at, completed_at,
                last_error, rebuild_generation
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_name) DO UPDATE SET
                state = excluded.state,
                cursor_core_id = excluded.cursor_core_id,
                cursor_node_id = excluded.cursor_node_id,
                cursor_image_id = excluded.cursor_image_id,
                scanned_nodes = excluded.scanned_nodes,
                total_nodes = excluded.total_nodes,
                started_at = excluded.started_at,
                updated_at = excluded.updated_at,
                completed_at = excluded.completed_at,
                last_error = excluded.last_error,
                rebuild_generation = excluded.rebuild_generation
            """,
            (
                self._REBUILD_JOB_NAME,
                str(state),
                str(cursor_core_id) if cursor_core_id is not None else None,
                int(cursor_node_id) if cursor_node_id is not None else None,
                str(cursor_image_id) if cursor_image_id is not None else None,
                int(scanned_nodes),
                int(total_nodes),
                str(started_at) if started_at is not None else None,
                str(updated_at),
                str(completed_at) if completed_at is not None else None,
                str(last_error) if last_error is not None else None,
                max(0, int(generation)),
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._sqlite.connect() as conn:
            yield conn

    def _read(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            return self._sqlite.run(operation, action=action, write=False)

    def _write(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            return self._sqlite.run(operation, action=action, write=True)

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        captured_at = datetime.fromisoformat(str(row["captured_at"]))
        return {
            "id": str(row["image_id"]),
            "captured_at": captured_at.isoformat(),
            "captured_at_ms": int(_local_timestamp(captured_at) * 1000),
            "size": int(row["size"]),
            "event_preview": bool(row["event_preview"]),
            "filename": str(row["filename"]),
            "thumbnail_filename": str(row["thumbnail_filename"]),
        }

    @staticmethod
    def _datetime_to_ms(value: datetime) -> int:
        return int(_local_timestamp(_as_local_naive_datetime(value)) * 1000)

    @staticmethod
    def _encode_cursor(captured_at: str, image_id: str) -> str:
        payload = json.dumps([str(captured_at), str(image_id)], ensure_ascii=True, separators=(",", ":"))
        return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[str, str]:
        try:
            raw = str(cursor)
            padding = "=" * (-len(raw) % 4)
            decoded = base64.urlsafe_b64decode((raw + padding).encode("ascii")).decode("utf-8")
            payload = json.loads(decoded)
            if not isinstance(payload, list) or len(payload) != 2:
                raise ValueError
            captured_at = str(payload[0])
            image_id = str(payload[1])
            datetime.fromisoformat(captured_at)
            if not image_id:
                raise ValueError
            return captured_at, image_id
        except (ValueError, TypeError, UnicodeError, json.JSONDecodeError, binascii.Error) as error:
            raise ValueError("preview history cursor is invalid") from error

    @staticmethod
    def _captured_at_from_image_id(image_id: str, path: Path) -> datetime:
        timestamp = image_id.split("-", 1)[0]
        try:
            return datetime.strptime(timestamp, "%Y%m%dT%H%M%S%f")
        except ValueError:
            return datetime.fromtimestamp(path.stat().st_mtime)


@dataclass
class CoreConnection:
    core_id: str
    websocket: WebSocket
    generation: int = field(default_factory=lambda: next(_core_connection_generations), init=False)
    connected_at: datetime = field(default_factory=datetime.now)
    last_seen_at: datetime = field(default_factory=datetime.now)
    capabilities: dict[str, Any] = field(default_factory=dict)
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    command_timeout_seconds: int = 60
    config_status: str = "pending"
    last_error: str | None = None
    revoked_reason: str | None = None
    authenticated_token: str | None = field(default=None, repr=False)
    is_secure_or_loopback: bool = True
    boot_relogin_token: str | None = field(default=None, repr=False)
    boot_relogin_plans: dict[int, Any] = field(default_factory=dict, repr=False)
    proxy_status: dict[str, Any] | None = None
    proxy_config_version: str | None = None


@dataclass(frozen=True)
class CoreCredentialInvalidation:
    core_id: str
    connection: CoreConnection | None


class ProxyStatusListener(Protocol):
    def observe(self, config: AppConfig, core_id: str, status: dict | None) -> None: ...
    def prune(self, config: AppConfig) -> None: ...


class RemoteCoreRegistry:
    def __init__(self, config: AppConfig | None = None) -> None:
        self.config = config or load_config()
        self.connections: dict[str, CoreConnection] = {}
        self.last_proxy_status_by_core: dict[str, dict[str, Any]] = {}
        self.proxy_status_listener: ProxyStatusListener | None = None
        self.node_reboot_request_listener: Callable[[str, int, str, str], Any] | None = None
        self._node_reboot_tasks: set[asyncio.Task[Any]] = set()
        self.node_script_signal_listener: Callable[[str, dict[str, Any]], Any] | None = None
        self._node_script_signal_tasks: set[asyncio.Task[Any]] = set()
        self.node_memory_run_listener: Callable[[str, dict[str, Any]], Any] | None = None
        self._node_memory_run_tasks: set[asyncio.Task[Any]] = set()
        self._connection_cleanup_tasks: set[asyncio.Task[Any]] = set()
        self.config_guard_event_listener: Callable[[str, dict[str, Any]], None] | None = None
        self._published_generations: dict[str, int] = {}
        self.preview_dir = PROJECT_ROOT / "data" / "previews"
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        self.preview_history_store = PreviewHistoryStore()
        self.preview_status: dict[str, dict[str, Any]] = {}
        self._preview_save_locks: dict[str, asyncio.Lock] = {}
        self._preview_saves: set[asyncio.Task[Path]] = set()
        self._preview_history_rebuild_nodes: list[tuple[str, int, Path]] | None = None
        self._preview_history_rebuild_total_nodes = 0
        self._preview_history_rebuild_scanned_nodes = 0
        self._preview_history_rebuild_node_index = 0
        self._preview_history_rebuild_paths: list[list[Path]] = []
        self._preview_history_rebuild_file_index = 0
        self._preview_history_rebuild_cursor: tuple[str | None, int | None, str | None] | None = None
        self._preview_history_index_verified = False
        self._lock = asyncio.Lock()

    def update_config(self, config: AppConfig) -> tuple[CoreCredentialInvalidation, ...]:
        previous_tokens = {core.id: core.token for core in self.config.cores}
        next_tokens = {core.id: core.token for core in config.cores}
        invalidated_ids = tuple(sorted(
            core_id
            for core_id, previous_token in previous_tokens.items()
            if core_id not in next_tokens
            or not compare_digest(previous_token, next_tokens[core_id])
        ))
        invalidated = tuple(
            CoreCredentialInvalidation(
                core_id=core_id,
                connection=self.connections.get(core_id),
            )
            for core_id in invalidated_ids
        )
        self.config = config
        return invalidated

    async def disconnect_invalidated_credentials(
        self,
        invalidations: Iterable[CoreCredentialInvalidation],
    ) -> tuple[str, ...]:
        invalidated = tuple(invalidations)
        connections_to_close: list[CoreConnection] = []
        async with self._lock:
            for invalidation in invalidated:
                core_id = validate_core_id(invalidation.core_id)
                connection = invalidation.connection
                if connection is None:
                    continue
                if self.connections.get(core_id) is connection:
                    self.connections.pop(core_id, None)
                    if self.proxy_status_listener is not None:
                        self.proxy_status_listener.observe(self.config, core_id, None)
                connection.revoked_reason = CORE_CREDENTIALS_CHANGED_REASON
                await self._fail_pending(
                    connection,
                    RemoteCoreError(CORE_CREDENTIALS_CHANGED_REASON),
                )
                connections_to_close.append(connection)

        async def close(connection: CoreConnection) -> None:
            try:
                async with asyncio.timeout(2.0):
                    await connection.websocket.close(code=1008, reason=CORE_CREDENTIALS_CHANGED_REASON)
            except TimeoutError:
                log.warning(f"timed out closing invalidated core connection {connection.core_id}")
            except Exception as error:
                log.warning(
                    f"failed to close invalidated core connection {connection.core_id}: {error}"
                )
        await asyncio.gather(*(close(connection) for connection in connections_to_close))
        return tuple(connection.core_id for connection in connections_to_close)

    def core_config_payload(self, core_id: str, *, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
        core_id = validate_core_id(core_id)
        core = next((item for item in self.config.cores if item.id == core_id), None)
        if core is None:
            raise RemoteCoreError(f"unknown core id: {core_id}")
        match_context = None
        flow = core.ops.boot_flow
        if flow.mode == "managed" and flow.game_wait_mode == "screen_match":
            region_rect = self.config.screenshot_detection.regions.get(flow.game_ready_region)
            if region_rect is not None and all(key in self.config.hash_list for key in flow.game_ready_hashes):
                match_context = {"region_rect": list(region_rect),
                                 "hashes": {key: self.config.hash_list[key] for key in flow.game_ready_hashes}}
        ops_payload = core_ops_to_raw(
            core.ops, agent=True, include_vm_config_guard=(capabilities or {}).get("vm_config_guard") is True,
        )
        if (capabilities or {}).get("headless_shared_system_vmdk") is not True:
            ops_payload.pop("headless_shared_system_vmdk_enabled", None)
        if (capabilities or {}).get("guest_memory_monitor") is not True:
            ops_payload.pop("memory_pressure_patrol_enabled", None)
            if isinstance(ops_payload.get("boot_flow"), dict):
                ops_payload["boot_flow"].pop("guest_memory_trim_enabled", None)
        if (capabilities or {}).get("script_runtime_signals") is not True:
            ops_payload.pop("runtime_detection_mode", None)
        return {
            "id": core.id,
            "name": core.name,
            "paths": asdict(core.paths),
            "global_settings": asdict(core.global_settings),
            "cpu_affinity_enabled": core.cpu_affinity_enabled,
            "ops": ops_payload,
            "boot_flow_match_context": match_context,
            "auto_restart": {
                "enabled": bool(getattr(self.config.console, "core_auto_restart_enabled", False)),
                "debounce_seconds": int(getattr(self.config.console, "auto_restart_debounce_seconds", 5)),
            },
        }

    async def send_config_update(self, connection: CoreConnection) -> None:
        try:
            connection.config_status = "sending"
            connection.last_error = None
            async with asyncio.timeout(5.0), connection.send_lock:
                if not self.is_current_connection(connection):
                    return
                await connection.websocket.send_text(json.dumps({
                    "type": "core.config.update",
                    "payload": self.core_config_payload(connection.core_id, capabilities=connection.capabilities),
                }, ensure_ascii=False))
        except Exception as error:
            connection.config_status = "error"
            connection.last_error = "core config update timed out" if isinstance(error, TimeoutError) else str(error)
            log.warning(f"failed to send config update to core {connection.core_id}: {connection.last_error}")

    def is_current_connection(self, connection: CoreConnection) -> bool:
        return (
            connection.revoked_reason is None
            and self.connections.get(connection.core_id) is connection
            and (connection.authenticated_token is None
                 or self.authenticate(connection.core_id, connection.authenticated_token))
        )

    async def send_proxy_config_update(self, connection: CoreConnection) -> None:
        if connection.capabilities.get("test_mode") or connection.capabilities.get("proxy_gateway") is not True:
            return
        from .proxy_config import build_core_gateway_payload, gateway_config_version

        try:
            async with asyncio.timeout(5.0), connection.send_lock:
                if not self.is_current_connection(connection) or connection.core_id not in self.config.proxy.cores:
                    return
                payload = build_core_gateway_payload(self.config, connection.core_id, "pending")
                version = gateway_config_version(payload)
                if version == connection.proxy_config_version:
                    return
                payload["config_version"] = version
                await connection.websocket.send_text(json.dumps({
                    "type": "core.proxy.config.update", "payload": payload,
                }, ensure_ascii=False))
                connection.proxy_config_version = version
        except Exception as error:
            log.warning(f"failed to send proxy config update to core {connection.core_id}: {type(error).__name__}")

    def authenticate(self, core_id: str, token: str) -> bool:
        core = next((item for item in self.config.cores if item.id == core_id), None)
        expected = core.token if core is not None else None
        return bool(expected) and compare_digest(str(token), str(expected))

    async def register(
        self,
        core_id: str,
        websocket: WebSocket,
        capabilities: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        connection: CoreConnection | None = None,
    ) -> CoreConnection:
        core_id = validate_core_id(core_id)
        if connection is None:
            connection = CoreConnection(core_id=core_id, websocket=websocket, capabilities=capabilities or {})
        async with self._lock:
            if token is not None and not self.authenticate(core_id, token):
                raise RemoteCoreError("invalid core token")
            if connection.generation <= self._published_generations.get(core_id, -1):
                raise RemoteCoreError("core connection superseded")
            old = self.connections.get(core_id)
            if old is not None:
                old.revoked_reason = "core reconnected"
                await self._fail_pending(old, RemoteCoreError("core reconnected"))
            self._published_generations[core_id] = connection.generation
            connection.authenticated_token = token if token is not None else next(
                (core.token for core in self.config.cores if core.id == core_id), None,
            )
            self.connections[core_id] = connection
            log.info(f"core {core_id} connected")
        if old is not None:
            async def close_replaced() -> None:
                try:
                    async with asyncio.timeout(2.0), old.send_lock:
                        await old.websocket.close(code=1008, reason="core reconnected")
                except TimeoutError:
                    log.warning(f"timed out closing replaced core connection {core_id}")
                except Exception as error:
                    log.warning(f"failed to close replaced core connection {core_id}: {error}")

            task = asyncio.create_task(close_replaced(), name=f"close-replaced-core-{core_id}")
            self._connection_cleanup_tasks.add(task)
            task.add_done_callback(self._connection_cleanup_tasks.discard)
        return connection

    async def close_connection_cleanup_tasks(self) -> None:
        tasks = tuple(self._connection_cleanup_tasks | self._node_memory_run_tasks |
                      self._node_reboot_tasks | self._node_script_signal_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def unregister(self, core_id: str, connection: CoreConnection | None = None) -> bool:
        async with self._lock:
            current = self.connections.get(core_id)
            if current is None or (connection is not None and current is not connection):
                return False
            self.connections.pop(core_id, None)
            if self.proxy_status_listener is not None:
                self.proxy_status_listener.observe(self.config, core_id, None)
            current.revoked_reason = "core disconnected"
            await self._fail_pending(current, RemoteCoreError("core disconnected"))
            log.warning(f"core {core_id} disconnected")
            return True

    async def handle_message(self, connection: CoreConnection, message: dict[str, Any]) -> None:
        if connection.revoked_reason is not None:
            return
        connection.last_seen_at = datetime.now()
        message_type = message.get("type")
        if message_type == "core.proxy.status":
            status = message.get("payload")
            if (self.is_current_connection(connection) and isinstance(status, dict)
                    and connection.capabilities.get("proxy_gateway") is True
                    and not connection.capabilities.get("test_mode")):
                connection.proxy_status = {**status, "last_seen_at": connection.last_seen_at.isoformat()}
                self.last_proxy_status_by_core[connection.core_id] = connection.proxy_status
                if status.get("config_error"):
                    connection.proxy_config_version = None
                if self.proxy_status_listener is not None:
                    self.proxy_status_listener.observe(self.config, connection.core_id, connection.proxy_status)
            return
        if message_type == "command.result":
            request_id = str(message.get("request_id", ""))
            future = connection.pending.pop(request_id, None)
            if future is None or future.done():
                return
            if message.get("ok"):
                future.set_result(message.get("payload"))
            else:
                future.set_exception(RemoteCoreError(
                    str(message.get("error") or "remote command failed"),
                    error_code=str(message["error_code"]) if message.get("error_code") else None,
                    vm_touched=message.get("vm_touched") is True,
                ))
            return
        if message_type == "core.heartbeat":
            connection.capabilities["heartbeat"] = message.get("payload", {})
            return
        if message_type == "core.config.applied":
            connection.config_status = "applied"
            connection.last_error = None
            connection.capabilities["config"] = message.get("payload", {})
            return
        if message_type == "core.config.error":
            connection.config_status = "error"
            connection.last_error = str(message.get("error") or "core config apply failed")
            return
        if message_type == "core.config_guard.event":
            payload = message.get("payload")
            if (self.is_current_connection(connection) and connection.capabilities.get("vm_config_guard") is True
                    and not connection.capabilities.get("test_mode") and isinstance(payload, dict)
                    and self.config_guard_event_listener is not None):
                self.config_guard_event_listener(connection.core_id, payload)
            return
        if message_type == "core.node.reboot_request":
            payload = message.get("payload")
            if (
                self.is_current_connection(connection)
                and not connection.capabilities.get("test_mode")
                and isinstance(payload, dict)
                and self.node_reboot_request_listener is not None
            ):
                raw_node_id = payload.get("node_id")
                if isinstance(raw_node_id, int) and not isinstance(raw_node_id, bool) and raw_node_id >= 0:
                    reason = str(payload.get("reason") or "core_reboot_request").strip() or "core_reboot_request"
                    detail = str(payload.get("detail") or "").strip()[:500]
                    listener = self.node_reboot_request_listener
                    metadata = {
                        key: payload[key]
                        for key in ("run_id", "stage", "task", "signal_ts")
                        if (type(payload.get(key)) is int if key == "signal_ts" else isinstance(payload.get(key), str))
                    }

                    async def _dispatch() -> None:
                        try:
                            parameters = inspect.signature(listener).parameters.values()
                            accepts_metadata = any(
                                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
                            ) or all(key in inspect.signature(listener).parameters for key in metadata)
                            outcome = (listener(connection.core_id, raw_node_id, reason, detail, **metadata)
                                       if metadata and accepts_metadata
                                       else listener(connection.core_id, raw_node_id, reason, detail))
                            if asyncio.iscoroutine(outcome):
                                await outcome
                        except Exception as error:
                            log.warning(
                                f"failed to handle core node reboot request "
                                f"{connection.core_id}:{raw_node_id} ({reason}): {error}"
                            )

                    task = asyncio.create_task(_dispatch())
                    self._node_reboot_tasks.add(task)
                    task.add_done_callback(self._node_reboot_tasks.discard)
            return
        if message_type == "core.node.script_signal":
            payload = message.get("payload")
            listener = self.node_script_signal_listener
            if (self.is_current_connection(connection) and not connection.capabilities.get("test_mode")
                    and connection.capabilities.get("script_runtime_signals") is True
                    and isinstance(payload, dict) and type(payload.get("node_id")) is int
                    and payload["node_id"] >= 0 and payload.get("signal") in {"waiting_idle", "completed"}
                    and listener is not None):
                async def _dispatch_script_signal() -> None:
                    try:
                        outcome = listener(connection.core_id, payload)
                        if asyncio.iscoroutine(outcome):
                            await outcome
                    except Exception as error:
                        log.warning(
                            f"failed to handle core node script signal {connection.core_id}:"
                            f"{payload.get('node_id')} ({type(error).__name__})"
                        )

                task = asyncio.create_task(_dispatch_script_signal())
                self._node_script_signal_tasks.add(task)
                task.add_done_callback(self._node_script_signal_tasks.discard)
            return
        if message_type == "core.node.memory_run":
            payload = message.get("payload")
            listener = self.node_memory_run_listener
            if (self.is_current_connection(connection) and not connection.capabilities.get("test_mode")
                    and connection.capabilities.get("guest_memory_monitor") is True
                    and isinstance(payload, dict) and type(payload.get("node_id")) is int
                    and payload["node_id"] >= 0 and listener is not None):
                async def _dispatch_memory_run() -> None:
                    try:
                        outcome = listener(connection.core_id, payload)
                        if asyncio.iscoroutine(outcome):
                            await outcome
                    except Exception as error:
                        log.warning(
                            f"failed to handle core node memory run {connection.core_id}:"
                            f"{payload.get('node_id')} ({type(error).__name__})"
                        )

                task = asyncio.create_task(_dispatch_memory_run())
                self._node_memory_run_tasks.add(task)
                task.add_done_callback(self._node_memory_run_tasks.discard)
            return

    def is_test_mode(self, core_id: str) -> bool:
        connection = self.connections.get(validate_core_id(core_id))
        return bool(connection and connection.capabilities.get("test_mode"))

    def is_production_core(self, core_id: str) -> bool:
        connection = self.connections.get(validate_core_id(core_id))
        return bool(connection and not connection.capabilities.get("test_mode"))

    def production_connected_cores(self) -> list[dict[str, Any]]:
        return [
            core
            for core in self.connected_cores()
            if not bool(core.get("capabilities", {}).get("test_mode"))
        ]

    async def request(
        self,
        core_id: str,
        command: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        *,
        allow_test_mode: bool = False,
        idempotency_key: str | None = None,
        expected_connection: CoreConnection | None = None,
        request_id: str | None = None,
    ) -> Any:
        connection = self.connections.get(core_id)
        if expected_connection is not None and connection is not expected_connection:
            raise RemoteCoreError(f"core connection changed: {core_id}")
        if connection is None:
            raise RemoteCoreError(f"core is not connected: {core_id}")
        if connection.revoked_reason is not None:
            raise RemoteCoreError(connection.revoked_reason)
        if connection.capabilities.get("test_mode") and not allow_test_mode:
            raise RemoteCoreError(f"core is in test mode: {core_id}")
        try:
            timeout_seconds = float(timeout if timeout is not None else connection.command_timeout_seconds)
        except (TypeError, ValueError) as error:
            raise RemoteCoreError("remote command timeout must be a finite number") from error
        if not math.isfinite(timeout_seconds):
            raise RemoteCoreError("remote command timeout must be a finite number")
        if timeout_seconds <= 0:
            raise RemoteCoreError("remote command timeout must be positive")
        if timeout_seconds > MAX_REMOTE_COMMAND_TIMEOUT_SECONDS:
            raise RemoteCoreError("remote command timeout must not exceed 300 seconds")
        operation_key = self._normalize_idempotency_key(idempotency_key)
        if len(connection.pending) >= MAX_PENDING_COMMANDS_PER_CORE:
            raise RemoteCoreError(f"too many pending remote commands for core: {core_id}")

        request_id = request_id or uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        connection.pending[request_id] = future
        request_message = {
            "type": "command.request",
            "request_id": request_id,
            "idempotency_key": operation_key,
            "deadline_unix_ms": int((time.time() + timeout_seconds) * 1000),
            "command": command,
            "payload": payload or {},
        }

        async def send_and_wait() -> Any:
            async with connection.send_lock:
                if expected_connection is not None and not self.is_current_connection(connection):
                    raise RemoteCoreError(f"core connection changed: {core_id}")
                if connection.revoked_reason is not None:
                    raise RemoteCoreError(connection.revoked_reason)
                await connection.websocket.send_text(json.dumps(request_message, ensure_ascii=False))
            return await future

        try:
            return await asyncio.wait_for(send_and_wait(), timeout_seconds)
        except asyncio.TimeoutError as error:
            await self._send_command_cancel(
                connection,
                request_id=request_id,
                idempotency_key=operation_key,
                reason="deadline_exceeded",
            )
            raise RemoteCoreError(f"remote command timed out: {core_id}/{command}") from error
        except asyncio.CancelledError:
            await self._send_command_cancel(
                connection,
                request_id=request_id,
                idempotency_key=operation_key,
                reason="caller_cancelled",
            )
            raise
        finally:
            connection.pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    @staticmethod
    def _normalize_idempotency_key(idempotency_key: str | None) -> str:
        if idempotency_key is None:
            return uuid.uuid4().hex
        normalized = str(idempotency_key)
        if IDEMPOTENCY_KEY_PATTERN.fullmatch(normalized) is None:
            raise RemoteCoreError("idempotency key must be 1-128 ASCII letters, digits, '.', '_', ':', or '-'")
        return normalized

    async def _send_command_cancel(
        self,
        connection: CoreConnection,
        *,
        request_id: str,
        idempotency_key: str,
        reason: str,
    ) -> None:
        message = {
            "type": "command.cancel",
            "request_id": request_id,
            "idempotency_key": idempotency_key,
            "reason": reason,
        }

        async def send() -> None:
            async with connection.send_lock:
                await connection.websocket.send_text(json.dumps(message, ensure_ascii=False))

        try:
            await asyncio.wait_for(send(), COMMAND_CANCEL_SEND_TIMEOUT_SECONDS)
        except Exception as error:
            log.warning(
                f"failed to send command cancellation core={connection.core_id} "
                f"request_id={request_id} reason={reason} error={error}"
            )

    async def request_diagnostic(self, core_id: str, command: str, payload: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        return await self.request(core_id, command, payload, timeout, allow_test_mode=True)

    def connected_cores(self) -> list[dict[str, Any]]:
        return [
            {
                "core_id": connection.core_id,
                "connected_at": connection.connected_at.isoformat(),
                "last_seen_at": connection.last_seen_at.isoformat(),
                "capabilities": connection.capabilities,
                "config_status": connection.config_status,
                "last_error": connection.last_error,
            }
            for connection in self.connections.values()
        ]

    def core_statuses(self) -> list[dict[str, Any]]:
        connected = {core["core_id"]: core for core in self.connected_cores()}
        result: list[dict[str, Any]] = []
        for core in self.config.cores:
            current = connected.get(core.id)
            result.append(
                {
                    "core_id": core.id,
                    "name": core.name,
                    "connected": current is not None,
                    "connected_at": current.get("connected_at") if current else None,
                    "last_seen_at": current.get("last_seen_at") if current else None,
                    "capabilities": current.get("capabilities", {}) if current else {},
                    "config_status": current.get("config_status", "offline") if current else "offline",
                    "last_error": current.get("last_error") if current else None,
                }
            )
        return result

    def preview_path(self, core_id: str, node_id: int) -> Path:
        safe_core = validate_core_id(core_id)
        return self.preview_dir / safe_core / f"{int(node_id)}.jpg"

    def preview_thumbnail_path(self, core_id: str, node_id: int) -> Path:
        safe_core = validate_core_id(core_id)
        return self.preview_dir / safe_core / f"{int(node_id)}.thumb.jpg"

    def preview_history_dir(self, core_id: str, node_id: int) -> Path:
        safe_core = validate_core_id(core_id)
        return self.preview_dir / safe_core / "history" / str(int(node_id))

    def preview_history_path(self, core_id: str, node_id: int, image_id: str) -> Path:
        safe_id = self._validate_preview_history_id(image_id)
        filename = self.preview_history_store.filename(validate_core_id(core_id), int(node_id), safe_id)
        existing = self.resolve_existing_preview_history_path(core_id, node_id, safe_id, preferred_filename=filename)
        if existing is not None:
            return existing
        return self.preview_history_dir(core_id, node_id) / f"{safe_id}.jpg"

    @staticmethod
    def _preview_history_extensions(image_id: str) -> tuple[str, str]:
        return (".png", ".jpg") if image_id.endswith(".event") else (".jpg", ".png")

    def resolve_existing_preview_history_path(
        self, core_id: str, node_id: int, image_id: str, *, preferred_filename: str | None = None,
    ) -> Path | None:
        safe_id = self._validate_preview_history_id(image_id)
        history_dir = self.preview_history_dir(core_id, node_id)
        filenames = [f"{safe_id}{extension}" for extension in self._preview_history_extensions(safe_id)]
        if preferred_filename == filenames[1]:
            filenames.reverse()
        for filename in filenames:
            path = history_dir / filename
            if not path.is_symlink() and path.is_file():
                return path
        return None

    def preview_history_thumbnail_path(self, core_id: str, node_id: int, image_id: str) -> Path:
        safe_id = self._validate_preview_history_id(image_id)
        return self.preview_history_dir(core_id, node_id) / f"{safe_id}.thumb.jpg"

    def preview_history_timeline_thumbnail_path(self, core_id: str, node_id: int, image_id: str) -> Path:
        safe_id = self._validate_preview_history_id(image_id)
        return self.preview_history_dir(core_id, node_id) / f"{safe_id}.timeline.thumb.jpg"

    def has_configured_node(self, core_id: str, node_id: int) -> bool:
        safe_core = validate_core_id(core_id)
        safe_node_id = int(node_id)
        return any(node.core_id == safe_core and node.node_id == safe_node_id for node in self.config.nodes)

    async def save_preview(
        self,
        core_id: str,
        node_id: int,
        data: bytes,
        content_type: str = "image/jpeg",
        captured_at: datetime | None = None,
        event_preview: bool = False,
        *,
        validate_upload: Callable[[], None] | None = None,
        on_recovered: Callable[[], None] | None = None,
        validate_before_write: Callable[[], None] | None = None,
    ) -> Path:
        safe_core = validate_core_id(core_id)
        safe_node_id = int(node_id)
        received_at = datetime.now()
        preview_captured_at = _as_local_naive_datetime(captured_at or received_at)
        lock = self._preview_save_lock(safe_core, safe_node_id)
        await lock.acquire()

        async def persist() -> Path:
            try:
                if validate_upload is not None:
                    validate_upload()
                key = f"{safe_core}:{safe_node_id}"
                latest_at = self.preview_status.get(key, {}).get("latest_captured_at")
                if latest_at is None:
                    latest = await asyncio.to_thread(self.preview_history_store.latest, safe_core, safe_node_id)
                    if validate_upload is not None:
                        validate_upload()
                    latest_at = latest.get("captured_at") if latest is not None else None
                previous_at = _as_local_naive_datetime(datetime.fromisoformat(str(latest_at))) if latest_at else None
                if previous_at == preview_captured_at and not event_preview:
                    return self.preview_path(safe_core, safe_node_id)
                update_latest = previous_at is None or preview_captured_at > previous_at
                save_method = self._save_preview_sync if update_latest else self._save_preview_history_only_sync
                path = await asyncio.to_thread(
                    save_method, safe_core, safe_node_id, data, content_type, preview_captured_at, event_preview,
                    **({"validate_before_write": validate_before_write} if validate_before_write else {}),
                )
                if validate_before_write:
                    validate_before_write()
                status = dict(self.preview_status.get(key, {}))
                if update_latest:
                    file_stat = path.stat()
                    status.update(last_size=file_stat.st_size,
                                  latest_captured_at=preview_captured_at.isoformat(),
                                  latest_file_mtime=datetime.fromtimestamp(file_stat.st_mtime).isoformat())
                elif latest_at is not None:
                    latest_file = self.preview_path(safe_core, safe_node_id)
                    if latest_file.is_file():
                        file_stat = latest_file.stat()
                        status.update(last_size=file_stat.st_size,
                                      latest_captured_at=_as_local_naive_datetime(
                                          datetime.fromisoformat(str(latest_at))
                                      ).isoformat(),
                                      latest_file_mtime=datetime.fromtimestamp(file_stat.st_mtime).isoformat())
                self.preview_status[key] = status
                if update_latest and not event_preview:
                    recovered = bool(status.get("consecutive_failures"))
                    status.update(last_success_at=received_at.isoformat(), last_error=None, last_error_code=None,
                                  consecutive_failures=0, next_retry_at=None, _retry_after=0,
                                  last_skip_reason=None, last_skipped_at=None)
                    if recovered and on_recovered is not None:
                        on_recovered()
                return path
            finally:
                lock.release()

        def discard(completed: asyncio.Task[Path]) -> None:
            self._preview_saves.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task = asyncio.create_task(persist())
        self._preview_saves.add(task)
        task.add_done_callback(discard)
        return await asyncio.shield(task)

    def _preview_save_lock(self, core_id: str, node_id: int) -> asyncio.Lock:
        key = f"{validate_core_id(core_id)}:{int(node_id)}"
        lock = self._preview_save_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._preview_save_locks[key] = lock
        return lock

    def _save_preview_sync(
        self,
        core_id: str,
        node_id: int,
        data: bytes,
        content_type: str,
        captured_at: datetime,
        event_preview: bool,
        validate_before_write: Callable[[], None] | None = None,
    ) -> Path:
        normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
        event_png = event_preview and normalized_type == "image/png"
        preview_data, image = self._prepare_preview_jpeg(data, normalized_type, preserve_original=event_png)
        if validate_before_write:
            validate_before_write()
        path = self.preview_path(core_id, node_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_bytes_atomically(path, preview_data)
        self.preview_thumbnail_path(core_id, node_id).unlink(missing_ok=True)
        self._save_preview_history(
            core_id, node_id, data if event_png else preview_data, captured_at,
            event_preview=event_preview, image=image, extension=".png" if event_png else ".jpg",
        )
        self._prune_preview_history(core_id, node_id, prune_expired_events=event_preview)
        return path

    def _save_preview_history_only_sync(
        self,
        core_id: str,
        node_id: int,
        data: bytes,
        content_type: str,
        captured_at: datetime,
        event_preview: bool,
        validate_before_write: Callable[[], None] | None = None,
    ) -> Path:
        normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
        event_png = event_preview and normalized_type == "image/png"
        preview_data, image = self._prepare_preview_jpeg(data, normalized_type, preserve_original=event_png)
        if validate_before_write:
            validate_before_write()
        self._save_preview_history(
            core_id, node_id, data if event_png else preview_data, captured_at,
            event_preview=event_preview, image=image, extension=".png" if event_png else ".jpg",
        )
        self._prune_preview_history(core_id, node_id, prune_expired_events=event_preview)
        return self.preview_path(core_id, node_id)

    def _normalize_preview_jpeg(
        self,
        data: bytes,
        content_type: str,
        *,
        quality: int | None = None,
        max_edge: int | None = None,
    ) -> bytes:
        return self._prepare_preview_jpeg(data, content_type, quality=quality, max_edge=max_edge)[0]

    def _prepare_preview_jpeg(
        self,
        data: bytes,
        content_type: str,
        *,
        quality: int | None = None,
        max_edge: int | None = None,
        preserve_original: bool = False,
    ) -> tuple[bytes, np.ndarray]:
        normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
        if normalized_type == "image/png" or data.startswith(b"\x89PNG\r\n\x1a\n"):
            validate_png_ihdr_dimensions(data)
        encoded = np.frombuffer(data, dtype=np.uint8)
        try:
            image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        except cv2.error as error:
            raise ValueError("preview image could not be decoded") from error
        if image is None:
            raise ValueError("preview image could not be decoded")
        configured_quality = (
            getattr(self.config.console, "preview_jpeg_quality", 80)
            if quality is None
            else quality
        )
        configured_max_edge = (
            getattr(self.config.console, "preview_large_max_edge", 0)
            if max_edge is None
            else max_edge
        )
        jpeg_quality = max(1, min(100, int(configured_quality)))
        jpeg_max_edge = max(0, int(configured_max_edge))
        height, width = image.shape[:2]
        needs_resize = bool(jpeg_max_edge and max(height, width) > jpeg_max_edge)
        if (
            normalized_type in {"image/jpeg", "image/jpg", ""}
            and data.startswith(b"\xff\xd8\xff")
            and not needs_resize
        ):
            return data, image
        resized = self._resize_preview_image(image, jpeg_max_edge)
        ok, jpeg = cv2.imencode(".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality])
        if not ok:
            raise ValueError("preview image could not be encoded as jpeg")
        return jpeg.tobytes(), image if preserve_original else resized

    def list_preview_history(self, core_id: str, node_id: int) -> list[dict[str, Any]]:
        self._prune_preview_history(core_id, node_id)
        items = self.preview_history_store.list(validate_core_id(core_id), int(node_id))
        return self._filter_existing_preview_history_items(validate_core_id(core_id), int(node_id), items)

    def list_preview_history_page(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        limit: int,
        cursor: str | None,
        event_preview: bool | None,
    ) -> dict[str, Any]:
        safe_core_id = validate_core_id(core_id)
        safe_node_id = int(node_id)
        while True:
            result = self.preview_history_store.list_page(
                safe_core_id,
                safe_node_id,
                start_at=start_at,
                end_at=end_at,
                limit=limit,
                cursor=cursor,
                event_preview=event_preview,
            )
            items = list(result.get("items") or [])
            kept = self._filter_existing_preview_history_items(safe_core_id, safe_node_id, items)
            if len(kept) == len(items):
                return result

    def preview_history_summary(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        bucket_count: int,
        span: timedelta | None = None,
    ) -> dict[str, Any]:
        safe_core_id = validate_core_id(core_id)
        safe_node_id = int(node_id)
        while True:
            result = self.preview_history_store.summary(
                safe_core_id,
                safe_node_id,
                start_at=start_at,
                end_at=end_at,
                bucket_count=bucket_count,
                span=span,
            )
            representatives = [
                item
                for bucket in result.get("buckets") or []
                for item in (bucket.get("regular_item"), bucket.get("event_item"))
                if isinstance(item, dict)
            ]
            kept = self._filter_existing_preview_history_items(safe_core_id, safe_node_id, representatives)
            if len(kept) == len(representatives):
                return result

    def nearest_preview_history(
        self,
        core_id: str,
        node_id: int,
        target_at: datetime,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        event_preview: bool | None,
    ) -> dict[str, Any] | None:
        safe_core_id = validate_core_id(core_id)
        safe_node_id = int(node_id)
        while True:
            item = self.preview_history_store.nearest(
                safe_core_id,
                safe_node_id,
                target_at,
                start_at=start_at,
                end_at=end_at,
                event_preview=event_preview,
            )
            if item is None:
                return None
            kept = self._filter_existing_preview_history_items(safe_core_id, safe_node_id, [item])
            if kept:
                return kept[0]

    def preview_history_context(
        self,
        core_id: str,
        node_id: int,
        image_id: str,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        event_preview: bool | None,
    ) -> dict[str, Any] | None:
        safe_core_id = validate_core_id(core_id)
        safe_node_id = int(node_id)
        safe_image_id = self._validate_preview_history_id(image_id)
        while True:
            result = self.preview_history_store.context(
                safe_core_id,
                safe_node_id,
                safe_image_id,
                start_at=start_at,
                end_at=end_at,
                event_preview=event_preview,
            )
            if result is None:
                return None
            items = [
                item
                for item in (result.get("item"), result.get("previous"), result.get("next"))
                if isinstance(item, dict)
            ]
            kept = self._filter_existing_preview_history_items(safe_core_id, safe_node_id, items)
            if len(kept) == len(items):
                return result
            if not any(str(item.get("id")) == safe_image_id for item in kept):
                return None

    def list_event_preview_history(self, core_id: str, node_id: int) -> list[dict[str, Any]]:
        self._prune_preview_history(core_id, node_id)
        items = self.preview_history_store.list(validate_core_id(core_id), int(node_id), event_preview=True)
        return self._filter_existing_preview_history_items(validate_core_id(core_id), int(node_id), items)

    def find_event_preview_history_item(
        self,
        core_id: str,
        node_id: int,
        target_times: list[datetime],
        *,
        max_seconds: int,
    ) -> dict[str, Any] | None:
        item = self.preview_history_store.find_nearest_event_preview(
            validate_core_id(core_id),
            int(node_id),
            target_times,
            max_seconds=max_seconds,
        )
        if item is None:
            return None
        filtered = self._filter_existing_preview_history_items(validate_core_id(core_id), int(node_id), [item])
        return filtered[0] if filtered else None

    def list_event_preview_history_for_nodes_between(
        self,
        node_refs: Iterable[tuple[str, int]],
        start_at: datetime,
        end_at: datetime,
        *,
        include_missing: bool = False,
    ) -> dict[tuple[str, int], list[dict[str, Any]]]:
        safe_refs = sorted({(validate_core_id(core_id), int(node_id)) for core_id, node_id in node_refs})
        grouped = self.preview_history_store.list_event_previews_for_nodes_between(safe_refs, start_at, end_at)
        filtered: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for core_id, node_id in safe_refs:
            items = grouped.get((core_id, node_id), [])
            if not items:
                continue
            kept = (
                [{**item, "_disk_unverified": True} for item in items]
                if include_missing else self._filter_existing_preview_history_items(core_id, node_id, items)
            )
            if kept:
                filtered[(core_id, node_id)] = kept
        return filtered

    def find_existing_event_preview_history_item(
        self, core_id: str, node_id: int, candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        stale_ids = []
        for item in candidates:
            image_id = str(item.get("id") or "")
            try:
                path = self.resolve_existing_preview_history_path(
                    core_id, node_id, image_id, preferred_filename=item.get("filename"),
                )
            except ValueError:
                stale_ids.append(image_id)
                continue
            if path is not None:
                if stale_ids:
                    self.preview_history_store.delete(core_id, node_id, stale_ids)
                return {key: value for key, value in item.items() if key != "_disk_unverified"}
            stale_ids.append(image_id)
        if stale_ids:
            self.preview_history_store.delete(core_id, node_id, stale_ids)
        return None

    def _save_preview_history(
        self,
        core_id: str,
        node_id: int,
        data: bytes,
        captured_at: datetime,
        *,
        event_preview: bool = False,
        image: np.ndarray | None = None,
        extension: str = ".jpg",
    ) -> Path:
        if extension not in {".jpg", ".png"}:
            raise ValueError("invalid preview history extension")
        base_image_id = self._preview_history_id(captured_at, data)
        image_id = f"{base_image_id}.event" if event_preview else base_image_id
        history_dir = self.preview_history_dir(core_id, node_id)
        history_dir.mkdir(parents=True, exist_ok=True)
        if any((history_dir / f"{image_id}{suffix}").exists() for suffix in (".jpg", ".png")):
            suffix = uuid.uuid4().hex[:6]
            image_id = f"{base_image_id}-{suffix}.event" if event_preview else f"{base_image_id}-{suffix}"
        path = history_dir / f"{image_id}{extension}"
        thumbnail_path = history_dir / f"{image_id}.thumb.jpg"
        thumbnail_data = self._preview_thumbnail_bytes(
            data,
            int(getattr(self.config.console, "preview_thumbnail_max_edge", PREVIEW_HISTORY_THUMBNAIL_MAX_EDGE)),
            quality=int(getattr(self.config.console, "preview_thumbnail_jpeg_quality", PREVIEW_HISTORY_THUMBNAIL_JPEG_QUALITY)),
            image=image,
        )
        try:
            self._write_bytes_atomically(path, data)
            self._write_bytes_atomically(thumbnail_path, thumbnail_data)
            self.preview_history_store.upsert(
                core_id=core_id,
                node_id=node_id,
                image_id=image_id,
                captured_at=captured_at,
                size=len(data),
                event_preview=event_preview,
                filename=path.name,
                thumbnail_filename=thumbnail_path.name,
            )
        except BaseException:
            try:
                self.preview_history_store.delete(core_id, node_id, [image_id])
            except Exception:
                pass
            for candidate in (path, thumbnail_path):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return path

    def _prune_preview_history(self, core_id: str, node_id: int, *, prune_expired_events: bool = True) -> None:
        limit = max(1, int(getattr(self.config.console, "preview_history_limit", 360)))
        event_cutoff = None
        if prune_expired_events:
            event_retention_days = max(1, int(getattr(self.config.console, "preview_event_retention_days", 7)))
            event_cutoff = datetime.now() - timedelta(days=event_retention_days)
        expired_image_ids = self.preview_history_store.prune_candidates(
            validate_core_id(core_id),
            int(node_id),
            normal_limit=limit,
            event_cutoff=event_cutoff,
        )
        self._delete_preview_history_files(core_id, node_id, expired_image_ids)

    def _delete_preview_history_files(self, core_id: str, node_id: int, image_ids: list[str]) -> None:
        expired_ids: list[str] = []
        history_dir = self.preview_history_dir(core_id, node_id)
        for image_id in image_ids:
            try:
                safe_id = self._validate_preview_history_id(image_id)
            except ValueError:
                expired_ids.append(image_id)
                continue
            try:
                for suffix in (".thumb.jpg", ".timeline.thumb.jpg", ".jpg", ".png"):
                    (history_dir / f"{safe_id}{suffix}").unlink(missing_ok=True)
            except OSError as error:
                log.warning(f"failed to delete expired preview {core_id}:{node_id}/{safe_id}: {error}")
                continue
            expired_ids.append(image_id)
        self.preview_history_store.delete(validate_core_id(core_id), int(node_id), expired_ids)

    async def prune_expired_event_previews(
        self, after: tuple[str, str, int, str] | None = None, *, limit: int = 200,
    ) -> tuple[str, str, int, str] | None:
        retention = self.config.console.preview_event_retention_days
        cutoff = datetime.now() - timedelta(days=retention)
        rows = await asyncio.to_thread(self.preview_history_store.expired_event_previews, cutoff, limit, after)
        by_node: dict[tuple[str, int], list[str]] = {}
        for _, core_id, node_id, image_id in rows:
            by_node.setdefault((core_id, node_id), []).append(image_id)
        for (core_id, node_id), image_ids in by_node.items():
            async with self._preview_save_lock(core_id, node_id):
                await asyncio.to_thread(self._delete_preview_history_files, core_id, node_id, image_ids)
        return rows[-1] if len(rows) == limit else None

    def _filter_existing_preview_history_items(self, core_id: str, node_id: int, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        stale_ids: list[str] = []
        kept: list[dict[str, Any]] = []
        for item in items:
            image_id = str(item.get("id") or "")
            try:
                path = self.resolve_existing_preview_history_path(
                    core_id, node_id, image_id, preferred_filename=item.get("filename"),
                )
            except ValueError:
                stale_ids.append(image_id)
                continue
            if path is not None:
                kept.append(item)
            else:
                stale_ids.append(image_id)
        self.preview_history_store.delete(core_id, node_id, stale_ids)
        return kept

    def rebuild_preview_history_index_from_disk(self) -> int:
        self._preview_history_index_verified = False
        self._reset_preview_history_rebuild_session()
        while True:
            status = self.rebuild_preview_history_index_batch(batch_size=1_000)
            if str(status.get("state") or "") == "completed":
                return int(status.get("indexed_items") or 0)

    def preview_history_index_status(self) -> dict[str, Any]:
        return self.preview_history_store.preview_history_rebuild_status()

    def preview_history_index_needs_rebuild(self) -> bool:
        status = self.preview_history_index_status()
        if status["state"] != "completed":
            return True
        if int(status.get("indexed_items") or 0) == 0 and any(
            next(self._preview_history_large_paths(history_dir), None) is not None
            for _, _, history_dir in self._preview_history_node_dirs()
        ):
            self._preview_history_index_verified = False
            return True
        self._preview_history_index_verified = True
        return False

    def rebuild_preview_history_index_batch(self, batch_size: int = 200) -> dict[str, Any]:
        try:
            return self._rebuild_preview_history_index_batch(batch_size)
        except BaseException:
            self._reset_preview_history_rebuild_session()
            raise

    def _rebuild_preview_history_index_batch(self, batch_size: int) -> dict[str, Any]:
        status = self.preview_history_index_status()
        if self._preview_history_index_verified and str(status.get("state") or "") == "completed":
            return status
        if self._preview_history_rebuild_nodes is None:
            status = self.preview_history_store.begin_preview_history_rebuild()
        safe_batch_size = max(1, int(batch_size))
        cursor = (
            status.get("cursor_core_id"),
            status.get("cursor_node_id"),
            status.get("cursor_image_id"),
        )
        self._ensure_preview_history_rebuild_session(cursor)
        started_at = str(status.get("started_at") or datetime.now().isoformat())
        rebuild_generation = max(1, int(status.get("rebuild_generation") or 0))
        if self._preview_history_rebuild_total_nodes <= 0 or not self._preview_history_rebuild_has_pending_work():
            total_nodes = self._preview_history_rebuild_total_nodes
            completed = self.preview_history_store.complete_preview_history_rebuild(
                rebuild_generation=rebuild_generation,
                scanned_nodes=0 if total_nodes <= 0 else total_nodes,
                total_nodes=total_nodes,
                started_at=started_at,
                stale_rows=self._stale_preview_history_rebuild_rows(rebuild_generation),
            )
            self._reset_preview_history_rebuild_session()
            self._preview_history_index_verified = True
            return completed
        indexed_at = datetime.now().isoformat()
        rows: list[tuple[Any, ...]] = []
        last_cursor_core_id: str | None = None
        last_cursor_node_id: int | None = None
        last_cursor_image_id: str | None = None
        while len(rows) < safe_batch_size and self._preview_history_rebuild_has_pending_work():
            if self._preview_history_rebuild_file_index >= len(self._preview_history_rebuild_paths):
                self._preview_history_rebuild_advance_to_next_node()
                continue
            core_id, node_id, _ = self._preview_history_rebuild_nodes[self._preview_history_rebuild_node_index]
            candidates = self._preview_history_rebuild_paths[self._preview_history_rebuild_file_index]
            self._preview_history_rebuild_file_index += 1
            last_cursor_core_id = core_id
            last_cursor_node_id = node_id
            last_cursor_image_id = candidates[0].stem
            for path in candidates:
                row = self._preview_history_row_from_path(core_id, node_id, path, indexed_at=indexed_at)
                if row is not None:
                    rows.append(row)
                    break
        self.preview_history_store.bulk_upsert(rows, rebuild_generation=rebuild_generation)
        self._preview_history_rebuild_advance_to_next_node()
        if not self._preview_history_rebuild_has_pending_work():
            total_nodes = self._preview_history_rebuild_total_nodes
            completed = self.preview_history_store.complete_preview_history_rebuild(
                rebuild_generation=rebuild_generation,
                scanned_nodes=total_nodes,
                total_nodes=total_nodes,
                started_at=started_at,
                stale_rows=self._stale_preview_history_rebuild_rows(rebuild_generation),
            )
            self._reset_preview_history_rebuild_session()
            self._preview_history_index_verified = True
            return completed
        running_status = self.preview_history_store.set_preview_history_rebuild_status(
            state="running",
            cursor_core_id=last_cursor_core_id,
            cursor_node_id=last_cursor_node_id,
            cursor_image_id=last_cursor_image_id,
            scanned_nodes=self._preview_history_rebuild_scanned_nodes,
            total_nodes=self._preview_history_rebuild_total_nodes,
            started_at=started_at,
            completed_at=None,
            last_error=None,
            rebuild_generation=rebuild_generation,
        )
        self._preview_history_rebuild_cursor = (
            running_status.get("cursor_core_id"),
            running_status.get("cursor_node_id"),
            running_status.get("cursor_image_id"),
        )
        return running_status

    def _stale_preview_history_rebuild_rows(
        self,
        rebuild_generation: int,
    ) -> list[tuple[str, int, str, str]]:
        stale_rows: list[tuple[str, int, str, str]] = []
        for core_id, node_id, image_id, indexed_at, filename in (
            self.preview_history_store.preview_history_rebuild_rows(rebuild_generation)
        ):
            try:
                path = self.resolve_existing_preview_history_path(core_id, node_id, image_id, preferred_filename=filename)
                file_stat = path.lstat() if path is not None else None
            except (TypeError, ValueError, FileNotFoundError):
                file_stat = None
            if file_stat is None or not S_ISREG(file_stat.st_mode) or file_stat.st_size <= 0:
                stale_rows.append((core_id, node_id, image_id, indexed_at))
        return stale_rows

    def mark_preview_history_index_rebuild_failed(self, error: Exception | str) -> dict[str, Any]:
        status = self.preview_history_index_status()
        return self.preview_history_store.set_preview_history_rebuild_status(
            state="failed",
            cursor_core_id=status.get("cursor_core_id"),
            cursor_node_id=status.get("cursor_node_id"),
            cursor_image_id=status.get("cursor_image_id"),
            scanned_nodes=int(status.get("scanned_nodes") or 0),
            total_nodes=int(status.get("total_nodes") or 0),
            started_at=str(status.get("started_at")) if status.get("started_at") is not None else None,
            completed_at=None,
            last_error=str(error),
            rebuild_generation=int(status.get("rebuild_generation") or 0),
        )

    def _preview_history_image_paths(self, core_id: str, node_id: int) -> list[Path]:
        history_dir = self.preview_history_dir(core_id, node_id)
        return sorted(self._preview_history_large_paths(history_dir), key=lambda path: (self._preview_history_captured_at(path), path.name))

    @staticmethod
    def _preview_history_large_paths(history_dir: Path) -> Iterator[Path]:
        if history_dir.is_dir():
            for path in history_dir.iterdir():
                if (
                    path.suffix in {".jpg", ".png"} and not path.stem.endswith(".thumb")
                    and not path.is_symlink() and path.is_file()
                ):
                    yield path

    @staticmethod
    def _preview_history_id(captured_at: datetime, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()[:8]
        return f"{captured_at.strftime('%Y%m%dT%H%M%S%f')}-{digest}"

    def _preview_history_rebuild_has_pending_work(self) -> bool:
        return (
            self._preview_history_rebuild_nodes is not None
            and self._preview_history_rebuild_node_index < self._preview_history_rebuild_total_nodes
            and self._preview_history_rebuild_file_index < len(self._preview_history_rebuild_paths)
        )

    def _reset_preview_history_rebuild_session(self) -> None:
        self._preview_history_rebuild_nodes = None
        self._preview_history_rebuild_total_nodes = 0
        self._preview_history_rebuild_scanned_nodes = 0
        self._preview_history_rebuild_node_index = 0
        self._preview_history_rebuild_paths = []
        self._preview_history_rebuild_file_index = 0
        self._preview_history_rebuild_cursor = None

    def _ensure_preview_history_rebuild_session(
        self,
        cursor: tuple[str | None, int | None, str | None],
    ) -> None:
        if self._preview_history_rebuild_nodes is not None and self._preview_history_rebuild_cursor == cursor:
            return
        self._reset_preview_history_rebuild_session()
        nodes = self._preview_history_rebuild_node_dirs()
        self._preview_history_rebuild_nodes = nodes
        self._preview_history_rebuild_total_nodes = len(nodes)
        cursor_core_id, cursor_node_id, cursor_image_id = cursor
        if cursor_core_id is None or cursor_node_id is None:
            self._preview_history_rebuild_cursor = cursor
            self._preview_history_rebuild_load_node(start_index=0, after_image_id=None)
            return
        target_pair = (str(cursor_core_id), int(cursor_node_id))
        start_index = len(nodes)
        for index, (core_id, node_id, _history_dir) in enumerate(nodes):
            pair = (core_id, node_id)
            if pair < target_pair:
                self._preview_history_rebuild_scanned_nodes = index + 1
                continue
            start_index = index
            break
        after_image_id = None
        if start_index < len(nodes):
            current_core_id, current_node_id, _history_dir = nodes[start_index]
            if (current_core_id, current_node_id) == target_pair:
                after_image_id = str(cursor_image_id) if cursor_image_id is not None else None
        self._preview_history_rebuild_cursor = cursor
        self._preview_history_rebuild_load_node(start_index=start_index, after_image_id=after_image_id)

    def _preview_history_rebuild_node_dirs(self) -> list[tuple[str, int, Path]]:
        return sorted(self._preview_history_node_dirs(), key=lambda row: (row[0], row[1], row[2].name))

    def _preview_history_node_dirs(self) -> Iterator[tuple[str, int, Path]]:
        if not self.preview_dir.exists() or not self.preview_dir.is_dir():
            return
        for core_dir in self.preview_dir.iterdir():
            if not core_dir.is_dir():
                continue
            history_root = core_dir / "history"
            if not history_root.exists() or not history_root.is_dir():
                continue
            try:
                core_id = validate_core_id(core_dir.name)
            except ValueError:
                continue
            for node_dir in history_root.iterdir():
                if not node_dir.is_dir():
                    continue
                try:
                    node_id = int(node_dir.name)
                except (TypeError, ValueError):
                    continue
                yield core_id, node_id, node_dir

    def _preview_history_rebuild_load_node(self, *, start_index: int, after_image_id: str | None) -> None:
        if self._preview_history_rebuild_nodes is None:
            self._preview_history_rebuild_node_index = 0
            self._preview_history_rebuild_paths = []
            self._preview_history_rebuild_file_index = 0
            return
        index = max(0, int(start_index))
        current_after_image_id = after_image_id
        while index < self._preview_history_rebuild_total_nodes:
            _core_id, _node_id, history_dir = self._preview_history_rebuild_nodes[index]
            paths = self._preview_history_rebuild_paths_for_node(history_dir, after_image_id=current_after_image_id)
            if paths:
                self._preview_history_rebuild_node_index = index
                self._preview_history_rebuild_paths = paths
                self._preview_history_rebuild_file_index = 0
                return
            self._preview_history_rebuild_scanned_nodes = max(self._preview_history_rebuild_scanned_nodes, index + 1)
            index += 1
            current_after_image_id = None
        self._preview_history_rebuild_node_index = self._preview_history_rebuild_total_nodes
        self._preview_history_rebuild_paths = []
        self._preview_history_rebuild_file_index = 0

    def _preview_history_rebuild_advance_to_next_node(self) -> None:
        if self._preview_history_rebuild_nodes is None:
            return
        while self._preview_history_rebuild_node_index < self._preview_history_rebuild_total_nodes:
            if self._preview_history_rebuild_file_index < len(self._preview_history_rebuild_paths):
                return
            self._preview_history_rebuild_scanned_nodes = max(
                self._preview_history_rebuild_scanned_nodes,
                self._preview_history_rebuild_node_index + 1,
            )
            self._preview_history_rebuild_load_node(
                start_index=self._preview_history_rebuild_node_index + 1,
                after_image_id=None,
            )
        self._preview_history_rebuild_paths = []
        self._preview_history_rebuild_file_index = 0

    def _preview_history_rebuild_paths_for_node(
        self, history_dir: Path, *, after_image_id: str | None,
    ) -> list[list[Path]]:
        groups: dict[str, list[Path]] = {}
        for path in self._preview_history_large_paths(history_dir):
            if after_image_id is None or path.stem > after_image_id:
                groups.setdefault(path.stem, []).append(path)
        return [
            sorted(groups[image_id], key=lambda path: path.suffix != self._preview_history_extensions(image_id)[0])
            for image_id in sorted(groups)
        ]

    def _preview_history_row_from_path(
        self,
        core_id: str,
        node_id: int,
        path: Path,
        *,
        indexed_at: str,
    ) -> tuple[Any, ...] | None:
        image_id = path.stem
        try:
            self._validate_preview_history_id(image_id)
            size = _validated_preview_file_size(path)
            if size is None:
                return None
            captured_at = self.preview_history_store._captured_at_from_image_id(image_id, path)
        except (OSError, ValueError):
            return None
        return (
            str(core_id),
            int(node_id),
            image_id,
            captured_at.isoformat(),
            size,
            1 if image_id.endswith(".event") else 0,
            path.name,
            f"{image_id}.thumb.jpg",
            indexed_at,
        )

    @staticmethod
    def _preview_history_captured_at(path: Path) -> datetime:
        timestamp = path.stem.split("-", 1)[0]
        try:
            return datetime.strptime(timestamp, "%Y%m%dT%H%M%S%f")
        except ValueError:
            return datetime.fromtimestamp(path.stat().st_mtime)

    @staticmethod
    def _validate_preview_history_id(image_id: str) -> str:
        if not image_id or image_id in {".", ".."}:
            raise ValueError("preview history id is invalid")
        if image_id.endswith(".thumb") or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_" for char in image_id):
            raise ValueError("preview history id is invalid")
        return image_id

    def _write_preview_thumbnails(
        self,
        data: bytes,
        variants: tuple[tuple[Path, int], ...],
        *,
        quality: int | None = None,
        qualities: tuple[int, ...] | None = None,
    ) -> None:
        for index, (path, max_edge) in enumerate(variants):
            variant_quality = (
                qualities[index]
                if qualities is not None and index < len(qualities)
                else quality if quality is not None else PREVIEW_HISTORY_THUMBNAIL_JPEG_QUALITY
            )
            self._write_bytes_atomically(
                path,
                self._preview_thumbnail_bytes(data, max_edge, quality=variant_quality),
            )

    def _preview_thumbnail_bytes(
        self, data: bytes, max_edge: int, *, quality: int, image: np.ndarray | None = None,
    ) -> bytes:
        if image is None:
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return data
        thumbnail_image = self._resize_preview_image(image, max(1, int(max_edge)))
        ok, thumbnail = cv2.imencode(
            ".jpg",
            thumbnail_image,
            [int(cv2.IMWRITE_JPEG_QUALITY), max(1, min(100, int(quality)))],
        )
        return thumbnail.tobytes() if ok else data

    @staticmethod
    def _resize_preview_image(image: Any, max_edge: int) -> Any:
        if max_edge <= 0:
            return image
        height, width = image.shape[:2]
        scale = min(1.0, max_edge / max(height, width))
        if scale >= 1.0:
            return image
        return cv2.resize(
            image,
            (max(1, int(width * scale)), max(1, int(height * scale))),
            interpolation=cv2.INTER_AREA,
        )

    @staticmethod
    def _write_bytes_atomically(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as file:
                file.write(data)
                file.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def record_preview_request(self, core_id: str, node_id: int) -> None:
        key = f"{validate_core_id(core_id)}:{int(node_id)}"
        self.preview_status[key] = {
            **self.preview_status.get(key, {}),
            "last_request_at": datetime.now().isoformat(),
        }

    def preview_in_backoff(self, key: str, run: tuple) -> bool:
        status = self.preview_status.setdefault(key, {})
        if status.get("_run", run) != run:
            for field in ("last_error", "last_error_code", "last_error_at", "last_skip_reason", "last_skipped_at",
                          "last_request_at", "next_retry_at", "_retry_after", "consecutive_failures"):
                status.pop(field, None)
        status["_run"] = run
        return time.monotonic() < status.get("_retry_after", 0)

    def record_preview_error(self, core_id: str, node_id: int, error: Exception | str,
                             reason: str = "capture_failed") -> bool:
        key = f"{validate_core_id(core_id)}:{int(node_id)}"
        status = self.preview_status.setdefault(key, {})
        failures = status.get("consecutive_failures", 0) + 1
        delay = PREVIEW_RETRY_SECONDS[min(failures, len(PREVIEW_RETRY_SECONDS)) - 1]
        now = datetime.now()
        status.update(last_error_at=now.isoformat(), last_error=str(error)[:512], last_error_code=reason,
                      consecutive_failures=failures, next_retry_at=(now + timedelta(seconds=delay)).isoformat(),
                      _retry_after=time.monotonic() + delay)
        return failures == 1

    def record_preview_skip(self, core_id: str, node_id: int, reason: str) -> None:
        key = f"{validate_core_id(core_id)}:{int(node_id)}"
        self.preview_status[key] = {
            **self.preview_status.get(key, {}),
            "last_skipped_at": datetime.now().isoformat(),
            "last_skip_reason": str(reason),
        }

    def get_preview_status(self, core_id: str, node_id: int) -> dict[str, Any]:
        status = self.preview_status.get(f"{validate_core_id(core_id)}:{int(node_id)}", {})
        return {name: value for name, value in status.items() if not name.startswith("_")}

    def latest_preview_metadata_many(self, pairs: list[tuple[str, int]]) -> dict[str, dict[str, Any]]:
        latest = self.preview_history_store.latest_many(pairs)
        return {f"{core}:{node}": self.latest_preview_metadata(core, node, history=latest)
                for core, node in pairs}

    def latest_preview_metadata(self, core_id: str, node_id: int, *, history: dict | None = None) -> dict[str, Any]:
        safe_core = validate_core_id(core_id)
        safe_node_id = int(node_id)
        status = self.get_preview_status(safe_core, safe_node_id)
        last_success_at = status.get("last_success_at")
        if last_success_at or status.get("latest_file_mtime"):
            return {
                "exists": True,
                "captured_at": status.get("latest_captured_at"),
                "mtime": str(status.get("latest_file_mtime") or last_success_at),
                "size": status.get("last_size"),
            }
        try:
            file_stat = self.preview_path(safe_core, safe_node_id).stat()
        except FileNotFoundError:
            return {"exists": False}
        if not S_ISREG(file_stat.st_mode):
            return {"exists": False}
        latest = (self.preview_history_store.latest(safe_core, safe_node_id) if history is None
                  else history[f"{safe_core}:{safe_node_id}"])
        mtime = datetime.fromtimestamp(file_stat.st_mtime).isoformat()
        return {
            "exists": True,
            "captured_at": latest["captured_at"] if latest else None,
            "mtime": mtime,
            "size": file_stat.st_size,
        }

    async def send_core_config(self, core_id: str) -> None:
        connection = self.connections.get(core_id)
        if connection is None:
            return
        await self.send_config_update(connection)

    async def broadcast_core_configs(self) -> None:
        connections = tuple(self.connections.values())
        results = await asyncio.gather(
            *(self.send_config_update(connection) for connection in connections),
            return_exceptions=True,
        )
        for connection, result in zip(connections, results):
            if isinstance(result, BaseException):
                log.warning(f"core config update ended unexpectedly for {connection.core_id}: {result}")
        await asyncio.gather(*(self.send_proxy_config_update(connection) for connection in connections))

    async def _fail_pending(self, connection: CoreConnection, error: Exception) -> None:
        for future in connection.pending.values():
            if not future.done():
                future.set_exception(error)
        connection.pending.clear()


class RemoteCommandAPI:
    def __init__(self, registry: RemoteCoreRegistry) -> None:
        self.registry = registry
        self.config = registry.config
        self.paths = self.config.paths
        self._screenshot_results: dict[tuple[str, str], dict[str, Any]] = {}
        self._admission_host_memory: dict[str, tuple[CoreConnection, dict, int | None]] = {}

    async def run_raw(self, command: str, timeout: int = 10, encoding: str = "utf-8") -> str | None:
        raise RemoteCoreError("raw commands require a core_id in remote mode")

    async def globalsetting(self, core_id: str | None = None) -> str | None:
        if core_id is None:
            outputs: list[str] = []
            for connected_core in self.registry.production_connected_cores():
                output = await self._request_output(connected_core["core_id"], "globalsetting")
                if output:
                    outputs.append(output)
            return "\n".join(outputs) if outputs else None
        return await self._request_output(core_id, "globalsetting")

    async def launch(self, index: int, core_id: str | None = None) -> str | LaunchDeferred | None:
        return await self._request_output(core_id, "launch", {"node_id": index})

    async def quit(self, index: int, core_id: str | None = None) -> str | None:
        return await self._request_output(core_id, "quit", {"node_id": index})

    async def quitall(self, core_id: str | None = None) -> str | None:
        if core_id is not None:
            return await self._request_output(core_id, "quitall")
        outputs: list[str] = []
        for connected_core in self.registry.production_connected_cores():
            output = await self._request_output(connected_core["core_id"], "quitall")
            if output:
                outputs.append(output)
        return "\n".join(outputs) if outputs else None

    async def reboot(self, index: int, core_id: str | None = None) -> str | LaunchDeferred | None:
        return await self._request_output(core_id, "reboot", {"node_id": index})

    async def sort_window(self, core_id: str | None = None) -> str | None:
        targets = [core_id] if core_id is not None else [
            row["core_id"] for row in self.registry.production_connected_cores()]
        hidden = {
            core.id for core in self.registry.config.cores
            if core.ops.hide_window_enabled or core.ops.launch_mode in ("hidden", "headless")
        }
        outputs: list[str] = []
        for target in targets:
            connection = self.registry.connections.get(target)
            if target in hidden or (connection is not None and
                    (connection.capabilities.get("heartbeat") or {}).get("hide_window_active") is True):
                continue
            output = await self._request_output(target, "sort_window")
            if output:
                outputs.append(output)
        return "\n".join(outputs) if outputs else None

    async def tap(self, index: int, x: int, y: int, core_id: str | None = None) -> str | None:
        return await self._request_output(core_id, "tap", {"node_id": index, "x": x, "y": y})

    async def start_app(self, index: int, package_name: str, activity: str | None = None, core_id: str | None = None) -> str | None:
        payload: dict[str, Any] = {"node_id": index, "package_name": package_name, "activity": activity or ""}
        return await self._request_output(core_id, "start_app", payload)

    async def screencap_to_shared_pictures(self, index: int, screenshot_name: str, core_id: str | None = None) -> str | None:
        safe_core_id = self._required_core_id(core_id, "screenshot")
        result = await self.registry.request(safe_core_id, "screenshot", {"node_id": index, "screenshot_name": screenshot_name})
        if isinstance(result, dict):
            self._screenshot_results[(safe_core_id, screenshot_name)] = result
            output = result.get("output")
            return str(output) if output is not None else None
        self._screenshot_results[(safe_core_id, screenshot_name)] = {"moved_to_host": False}
        return str(result) if result is not None else None

    async def adb_restart(self, core_id: str | None = None) -> None:
        if core_id is None:
            for connected_core in self.registry.production_connected_cores():
                await self._request_output(connected_core["core_id"], "adb_restart")
            return
        await self._request_output(core_id, "adb_restart")

    async def get_running_list(self, core_id: str | None = None, timeout_seconds: int | None = None, *,
                               expected_connection: CoreConnection | None = None) -> list[int] | bool:
        if core_id is None:
            return False
        result = await self.registry.request(core_id, "get_running_list", timeout=timeout_seconds,
                                             expected_connection=expected_connection)
        if isinstance(result, dict):
            return result.get("running", False)
        return False

    async def read_script_trace(self, index: int, *, executor_package: str, max_bytes: int = 1048576,
                                core_id: str | None = None, timeout_seconds: float = 5.0) -> dict[str, Any] | None:
        if core_id is None:
            return None
        connection = self.registry.connections.get(core_id)
        if (connection is None or not self.registry.is_current_connection(connection)
                or connection.capabilities.get("script_trace") is not True):
            return None
        result = await self.registry.request(core_id, "script_trace_read", {
            "node_id": index, "executor_package": executor_package, "max_bytes": max_bytes,
            "timeout_seconds": timeout_seconds,
        }, timeout=timeout_seconds)
        return result if isinstance(result, dict) else None

    async def get_admission_sample(self, core_id: str) -> tuple[list[int] | None, list[int] | None]:
        connection = self.registry.connections.get(core_id)
        result = await self.registry.request(core_id, "get_running_list", {"admission_sample": True}, timeout=10)
        self._admission_host_memory.pop(core_id, None)
        if isinstance(result, dict):
            if (connection is not None and self.registry.connections.get(core_id) is connection
                    and (memory := validated_host_memory(result.get("host_memory"))) is not None):
                seq = result.get("host_memory_sample_seq")
                self._admission_host_memory[core_id] = (connection, memory, seq if type(seq) is int and seq >= 0 else None)
            return result.get("running"), result.get("non_idle")
        return None, None

    def consume_admission_host_memory(self, core_id: str) -> tuple[CoreConnection, dict, int | None] | None:
        return self._admission_host_memory.pop(core_id, None)

    async def move_shared_screenshot_to_temp(self, screenshot_name: str, core_id: str | None = None) -> bool:
        safe_core_id = self._required_core_id(core_id, "screenshot")
        result = self._screenshot_results.pop((safe_core_id, screenshot_name), None)
        if result is None:
            return False
        return bool(result.get("moved_to_host") or result.get("moved"))

    async def screenshot_inspect(
        self,
        index: int,
        screenshot_name: str,
        previous_screenshot_name: str | None = None,
        detection: dict[str, Any] | None = None,
        hash_list: dict[str, str] | None = None,
        click_targets: dict[str, Any] | None = None,
        min_screenshot_bytes: int = 0,
        core_id: str | None = None,
        *, collect_evidence_on_invalid: bool = False,
    ) -> dict[str, Any]:
        result = await self.registry.request(
            self._required_core_id(core_id, "screenshot_inspect"),
            "screenshot_inspect",
            {
                "node_id": index,
                "screenshot_name": screenshot_name,
                "previous_screenshot_name": previous_screenshot_name,
                "detection": detection,
                "hash_list": hash_list,
                "click_targets": click_targets,
                "min_screenshot_bytes": min_screenshot_bytes,
                **({"collect_evidence_on_invalid": True} if collect_evidence_on_invalid else {}),
            },
            timeout=120,
        )
        return result if isinstance(result, dict) else {"moved_to_host": False, "actions": []}

    async def capture_preview(
        self,
        index: int,
        quality: int = 80,
        screenshot_name: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
        timeout_seconds: int | None = None,
        *, expected_connection: CoreConnection | None = None, request_id: str | None = None,
        reuse_inspect_max_age_seconds: int | None = None, latest_captured_at: str | None = None,
        event_preview: bool = False,
    ) -> dict[str, Any]:
        core_id = self._required_core_id(core_id, "capture_preview")
        result = await self.registry.request(
            core_id,
            "capture_preview",
            {
                "node_id": index,
                "quality": quality,
                "max_edge": max(0, int(getattr(self.config.console, "preview_large_max_edge", 0))),
                "screenshot_name": screenshot_name,
                "compression_mode": compression_mode,
                **({"event_preview": True} if event_preview else {}),
                **({"request_id": request_id} if request_id else {}),
                **({"reuse_inspect_max_age_seconds": reuse_inspect_max_age_seconds,
                    "latest_captured_at": latest_captured_at} if reuse_inspect_max_age_seconds else {}),
            },
            timeout=timeout_seconds or 120, expected_connection=expected_connection, request_id=request_id,
        )
        return result if isinstance(result, dict) else {"uploaded": False}

    async def capture_live_preview(
        self,
        index: int,
        capture_id: str,
        *,
        compression_mode: str,
        quality: int,
        max_edge: int,
        session_id: str | None = None,
        core_id: str | None = None,
        max_queue_age_ms: int | None = None,
        timeout_seconds: int | None = None,
        expected_connection: CoreConnection | None = None,
    ) -> dict[str, Any]:
        core_id = self._required_core_id(core_id, "capture_live_preview")
        normalized_mode = str(compression_mode or "").strip().lower()
        if normalized_mode not in {"core", "backend"}:
            raise ValueError("compression_mode must be core or backend")
        result = await self.registry.request(
            core_id,
            "capture_live_preview",
            {
                "node_id": index,
                "capture_id": str(capture_id),
                "session_id": str(session_id or ""),
                "max_queue_age_ms": int(max_queue_age_ms) if max_queue_age_ms is not None else None,
                "quality": max(1, min(100, int(quality))),
                "max_edge": max(1, int(max_edge)),
                "compression_mode": normalized_mode,
            },
            timeout=timeout_seconds or 20, expected_connection=expected_connection,
        )
        return result if isinstance(result, dict) else {"uploaded": False}

    async def publish_screenshot_preview(
        self,
        index: int,
        screenshot_name: str,
        quality: int = 80,
        captured_at: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
        event_preview: bool = False,
    ) -> dict[str, Any]:
        core_id = self._required_core_id(core_id, "publish_screenshot_preview")
        result = await self.registry.request(
            core_id,
            "publish_screenshot_preview",
            {
                "node_id": index,
                "quality": quality,
                "max_edge": max(0, int(getattr(self.config.console, "preview_large_max_edge", 0))),
                "screenshot_name": screenshot_name,
                "captured_at": captured_at,
                "compression_mode": compression_mode,
                "event_preview": bool(event_preview),
            },
            timeout=120,
        )
        return result if isinstance(result, dict) else {"uploaded": False}

    async def delete_all_temp_files(self, core_id: str | None = None) -> None:
        if core_id is None:
            for connected_core in self.registry.production_connected_cores():
                await self._request_output(connected_core["core_id"], "delete_all_temp_files")
            return
        await self._request_output(core_id, "delete_all_temp_files")

    async def delete_number_temp_files(self, target_number: str, core_id: str | None = None) -> None:
        await self._request_output(core_id, "delete_number_temp_files", {"target_number": target_number})

    async def _request_output(self, core_id: str | None, command: str, payload: dict[str, Any] | None = None) -> str | LaunchDeferred | None:
        result = await self.registry.request(self._required_core_id(core_id, command), command, payload)
        if isinstance(result, dict):
            if command in {"launch", "reboot"} and result.get("error_code") == "launch_gate_busy":
                return LaunchDeferred()
            output = result.get("output")
            return str(output) if output is not None else None
        return str(result) if result is not None else None

    def _required_core_id(self, core_id: str | None, command: str) -> str:
        if core_id is None:
            raise RemoteCoreError(f"core_id is required for {command}")
        return core_id
