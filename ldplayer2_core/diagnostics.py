from __future__ import annotations

import asyncio
import base64
from concurrent.futures import Future
from contextlib import closing, suppress
from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import logging
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sqlite3
import sys
from threading import Lock, Thread, current_thread
from traceback import format_exception
from typing import Any, Callable
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile


LEVELS = ("WARNING", "ERROR", "CRITICAL")
BATCH_LIMIT = 100
DB_QUEUE_LIMIT = 2048
CORE_BUFFER_LIMIT = 500
TRACEBACK_LIMIT = 16384
MESSAGE_LIMIT = 4096
_SECRET_KEY = r"[\w.-]*(?:token|password|passwd|secret|authorization|user[_-]?name)[\w.-]*"
_SECRET_FIELD = re.compile(
    rf"(?i)(\b{_SECRET_KEY}['\"]?\s*[:=]\s*)(?:Bearer\s+[^\s,}}]+|(?P<double>\")(?:\\.|[^\"\\])*\"|(?P<single>')(?:\\.|[^'\\])*'|[^\s,;}}\]]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;\]'\"}]+")
_URL_USERINFO = re.compile(r"(\b\w+://)[^\s/]+@")
_BODY = re.compile(
    r"(?i)(?:\b(?:config(?:\.json|_body|_raw|_text)?|core_agent\.json|script(?:_body|_text)?)"
    r"['\"]?\s*[:=]\s*(?=[{\[\"'])|\{\s*['\"](?:console|cores|runtime|scheduler|notifications|proxy|backend_ws_url)['\"]\s*:)"
)
_CONFIG_KEYS = re.compile(r"['\"](?:console|cores|runtime|scheduler|notifications|proxy|backend_ws_url)['\"]\s*:", re.I)


def utc_text(value: datetime | None = None) -> str:
    return (value or datetime.now(timezone.utc)).isoformat(timespec="microseconds")


def is_sensitive_key(key: str) -> bool:
    return re.fullmatch(_SECRET_KEY, key, re.IGNORECASE) is not None


class Redactor:
    def __init__(self, *configs: Any) -> None:
        self._secrets: tuple[str, ...] = ()
        self._lock = Lock()
        for config in configs:
            self.add_config(config)

    def add_config(self, config: Any) -> None:
        def secrets(value: Any):
            if is_dataclass(value):
                value = {field.name: getattr(value, field.name) for field in fields(value)}
            if isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(item, str) and item and is_sensitive_key(str(key)):
                        yield item
                        yield repr(item)[1:-1]
                        yield json.dumps(item, ensure_ascii=False)[1:-1]
                        yield json.dumps(item, ensure_ascii=True)[1:-1]
                    else:
                        yield from secrets(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    yield from secrets(item)

        discovered = set(secrets(config))
        if discovered:
            with self._lock:
                self._secrets = tuple(sorted(set(self._secrets).union(discovered), key=len, reverse=True))

    def text(self, value: str) -> str:
        if body := _BODY.search(value):
            value = value[:body.start()] + "[redacted body]"
        if len(set(_CONFIG_KEYS.findall(value))) >= 2:
            value = value.split("{", 1)[0] + "[redacted body]"
        value = _URL_USERINFO.sub(r"\1***@", value)
        def redact_field(match: re.Match[str]) -> str:
            quote = match["double"] or match["single"] or ""
            return f"{match[1]}{quote}***{quote}"

        value = _SECRET_FIELD.sub(redact_field, value)
        value = _BEARER.sub("Bearer ***", value)
        for secret in self._secrets:
            if len(secret) < 4:
                value = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", "***", value)
            else:
                value = value.replace(secret, "***")
        return value


def _text(value: Any, redact: Redactor, limit: int = TRACEBACK_LIMIT) -> str:
    return redact.text(str(value)).encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")


_FIELDS = (
    "event_id", "timestamp_utc", "origin", "core_id", "node_id", "job_id", "item_id", "subsystem", "level",
    "error_code", "message", "exception_type", "traceback", "request_id", "dedup_key",
)
_DDL = """
CREATE TABLE IF NOT EXISTS diagnostic_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('backend','core')),
    core_id TEXT NOT NULL DEFAULT '',
    node_id INTEGER,
    job_id TEXT,
    item_id TEXT,
    subsystem TEXT NOT NULL,
    level TEXT NOT NULL CHECK(level IN ('WARNING','ERROR','CRITICAL')),
    error_code TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    exception_type TEXT,
    traceback TEXT,
    request_id TEXT,
    dedup_key TEXT NOT NULL,
    UNIQUE(origin, core_id, event_id)
);
CREATE INDEX IF NOT EXISTS diagnostic_time ON diagnostic_logs(timestamp_utc DESC, id DESC);
CREATE INDEX IF NOT EXISTS diagnostic_level ON diagnostic_logs(level, timestamp_utc DESC);
CREATE INDEX IF NOT EXISTS idx_diagnostic_logs_level_id ON diagnostic_logs(level, id);
CREATE INDEX IF NOT EXISTS diagnostic_source ON diagnostic_logs(origin, core_id, subsystem, timestamp_utc DESC);
CREATE INDEX IF NOT EXISTS diagnostic_dedup ON diagnostic_logs(dedup_key, timestamp_utc DESC);
CREATE INDEX IF NOT EXISTS diagnostic_job ON diagnostic_logs(job_id);
"""
_INSERT = (
    f"INSERT INTO diagnostic_logs ({', '.join(_FIELDS)}) VALUES ({', '.join('?' for _ in _FIELDS)}) "
    "ON CONFLICT(origin, core_id, event_id) DO NOTHING"
)


def diagnostic_event(data: dict, redact: Redactor, *, origin: str, core_id: str = "") -> dict:
    level = data["level"]
    if level not in LEVELS:
        raise ValueError("invalid diagnostic level")
    event_id = data["event_id"]
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", event_id):
        raise ValueError("invalid diagnostic event_id")
    timestamp = datetime.fromisoformat(data["timestamp_utc"])
    if timestamp.utcoffset() is None:
        raise ValueError("diagnostic timestamp must include an offset")
    node_id = data.get("node_id")
    if node_id is not None and (type(node_id) is not int or not 0 <= node_id <= 2**63 - 1):
        raise ValueError("invalid diagnostic node_id")
    event = {"event_id": event_id, "timestamp_utc": utc_text(timestamp.astimezone(timezone.utc)),
             "origin": origin, "core_id": core_id, "node_id": node_id, "level": level}
    for key in ("message", "subsystem", "error_code", "job_id", "item_id", "exception_type", "traceback", "request_id"):
        value = data.get(key, "" if key == "error_code" else None)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"invalid diagnostic {key}")
        limit = TRACEBACK_LIMIT if key == "traceback" else MESSAGE_LIMIT if key == "message" else 256
        event[key] = None if value is None else _text(value, redact, limit)
    if not event["subsystem"] or event["message"] is None:
        raise ValueError("diagnostic subsystem and message are required")
    fingerprint = event["error_code"] or event["message"]
    fingerprint_json = json.dumps(
        (event["subsystem"], level, event["exception_type"], fingerprint), ensure_ascii=False, separators=(",", ":"),
    )
    event["dedup_key"] = sha256(fingerprint_json.encode()).hexdigest()
    return event


class DiagnosticStore:
    def __init__(self, path: Path, redact: Redactor, *, retention_days: int = 14, max_rows: int = 50_000,
                 report_failure: Callable[[str], None] | None = None) -> None:
        self.path = path
        self.redact = redact
        self.retention_days = retention_days
        self.max_rows = max_rows
        self.report_failure = report_failure
        self.queue: Queue[tuple[list[dict], Future[bool]]] = Queue(DB_QUEUE_LIMIT)
        self.write_errors = 0
        self.last_progress_utc: str | None = None
        self.last_error: str | None = None
        self.healthy = False
        self._lock = Lock()
        self._queued_events = 0
        self._stopping = False
        self._thread = Thread(target=self._write, name="diagnostic-sqlite", daemon=True)
        self._thread.start()

    def _connect(self) -> sqlite3.Connection:
        return self._open_db(self.path)

    def _reader(self) -> sqlite3.Connection:
        return self._open_db(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)

    @staticmethod
    def _open_db(path: str | Path, *, uri: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(path, uri=uri, timeout=1)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def enqueue(self, events: list[dict]) -> Future[bool]:
        result: Future[bool] = Future()
        try:
            with self._lock:
                if self._stopping or self._queued_events + len(events) > DB_QUEUE_LIMIT:
                    raise Full
                self.queue.put_nowait((events, result))
                self._queued_events += len(events)
        except Full:
            self._write_failed("queue full")
            result.set_result(False)
        return result

    def emit(self, event: dict) -> None:
        self.enqueue([diagnostic_event({**event, "event_id": uuid4().hex}, self.redact, origin="backend",
                                       core_id=str(event.get("core_id") or ""))])

    def flush(self) -> Future[bool]:
        return self.enqueue([])

    def queue_depth(self) -> int:
        with self._lock:
            return self._queued_events

    def _write_failed(self, reason: str) -> None:
        with self._lock:
            self.write_errors += 1
            self.healthy = False
            self.last_error = reason
            if self.write_errors & (self.write_errors - 1):
                return
            count = self.write_errors
        # This message stays local and bypasses diagnostic handlers.
        with suppress(OSError, ValueError):
            message = f"diagnostic writer: {reason}; write_errors={count}"
            if self.report_failure is None or self._thread is not current_thread():
                print(message, file=sys.stderr)
            else:
                self.report_failure(message)

    def _prune(self, connection: sqlite3.Connection) -> None:
        cutoff = utc_text(datetime.now(timezone.utc) - timedelta(days=self.retention_days))
        connection.execute("DELETE FROM diagnostic_logs WHERE timestamp_utc < ?", (cutoff,))
        connection.execute(
            "DELETE FROM diagnostic_logs WHERE id IN (SELECT id FROM diagnostic_logs "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT -1 OFFSET ?)", (self.max_rows,),
        )

    def _write(self) -> None:
        connection = None
        prune_at = datetime.min.replace(tzinfo=timezone.utc)
        try:
            while not self._stopping or not self.queue.empty():
                try:
                    events, result = self.queue.get(timeout=0.25 if connection is None else 1)
                except Empty:
                    if self._stopping or (connection is not None and datetime.now(timezone.utc) < prune_at):
                        continue
                    events, result = [], Future()
                requests = [(events, result)]
                while len(requests) < 64:
                    try:
                        requests.append(self.queue.get_nowait())
                    except Empty:
                        break
                all_events = [event for events, _ in requests for event in events]
                try:
                    if connection is None:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        connection = self._connect()
                        connection.execute("PRAGMA journal_mode = WAL")
                        connection.executescript(_DDL)
                    with connection:
                        connection.executemany(_INSERT, (tuple(event[key] for key in _FIELDS) for event in all_events))
                        now = datetime.now(timezone.utc)
                        # Clip the number retained on every write, and expire time-based rows on idle turns too.
                        if all_events or now >= prune_at:
                            self._prune(connection)
                            prune_at = now + timedelta(minutes=5)
                except (OSError, sqlite3.Error) as error:
                    self._write_failed(type(error).__name__)
                    if connection is not None:
                        connection.close()
                        connection = None
                    ok = False
                else:
                    ok = True
                    self.healthy = True
                    self.last_error = None
                    self.last_progress_utc = utc_text()
                with self._lock:
                    self._queued_events -= len(all_events)
                for _, result in requests:
                    result.set_result(ok)
        finally:
            if connection is not None:
                connection.close()

    def close(self) -> None:
        with self._lock:
            self._stopping = True
        self._thread.join(timeout=3)

    def health_counts(self, since_id: int | None) -> tuple[int, int]:
        with closing(self._reader()) as connection:
            connection.execute("BEGIN")
            latest = connection.execute("SELECT MAX(id) FROM diagnostic_logs").fetchone()[0]
            errors = 0 if since_id is None else connection.execute(
                "SELECT COUNT(*) FROM diagnostic_logs WHERE id > ? AND level IN ('ERROR', 'CRITICAL')", (since_id,),
            ).fetchone()[0]
        return latest or 0, errors

    def query(self, *, filters: dict, limit: int, cursor: str | None, aggregate: bool) -> dict:
        anchor = None if cursor is None else _decode_cursor(cursor)
        terms, values = [], []
        for key in ("origin", "core_id", "level", "subsystem", "node_id", "job_id"):
            if (value := filters.get(key)) is not None:
                terms.append(f"{key} = ?")
                values.append(value)
        if filters.get("q"):
            terms.append("(instr(lower(message), lower(?)) OR instr(lower(traceback), lower(?)))")
            values.extend([filters["q"]] * 2)
        where = " AND ".join(terms) or "1"
        page_where = where if anchor is None else where + " AND (timestamp_utc, id) < (?, ?)"
        page_values = values if anchor is None else [*values, *anchor]
        with closing(self._reader()) as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                f"SELECT * FROM diagnostic_logs WHERE {page_where} ORDER BY timestamp_utc DESC, id DESC LIMIT ?",
                (*page_values, limit + 1),
            ).fetchall()
            items = [dict(row) for row in rows[:limit]]
            result = {"items": items, "next_cursor": _encode_cursor(items[-1]) if len(rows) > limit else None}
            if aggregate:
                sample_columns = ", ".join(f"ranked.{field} AS sample_{field}" for field in ("id", *_FIELDS))
                rows = connection.execute(
                    f"""WITH groups AS (
                            SELECT dedup_key, COUNT(*) AS count, MIN(timestamp_utc) AS first_utc,
                                   MAX(timestamp_utc) AS last_utc
                            FROM diagnostic_logs WHERE {where} GROUP BY dedup_key
                            ORDER BY count DESC, last_utc DESC, dedup_key LIMIT ?
                        ), ranked AS (
                            SELECT diagnostic_logs.*,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY dedup_key ORDER BY timestamp_utc DESC, id DESC
                                   ) AS sample_rank
                            FROM diagnostic_logs
                            WHERE {where} AND dedup_key IN (SELECT dedup_key FROM groups)
                        )
                        SELECT groups.dedup_key, groups.count, groups.first_utc, groups.last_utc,
                               {sample_columns}
                        FROM groups JOIN ranked ON ranked.dedup_key=groups.dedup_key AND ranked.sample_rank=1
                        ORDER BY groups.count DESC, groups.last_utc DESC, groups.dedup_key""",
                    (*values, limit, *values),
                ).fetchall()
                result["aggregated"] = [
                    {
                        "dedup_key": row["dedup_key"], "count": row["count"],
                        "first_utc": row["first_utc"], "last_utc": row["last_utc"],
                        "sample": {key: row[f"sample_{key}"] for key in ("id", *_FIELDS)},
                    }
                    for row in rows
                ]
        return result

    def export(self, health: dict, *, hours: int, core_ids: list[str] | None, include_logs: bool,
               recent_jobs: list[dict] | None = None, toolkit_probes: dict | None = None) -> bytes:
        def redact_values(value):
            if isinstance(value, dict):
                return {key: "***" if is_sensitive_key(key) else redact_values(item) for key, item in value.items()}
            if isinstance(value, list):
                return [redact_values(item) for item in value]
            return self.redact.text(value) if isinstance(value, str) else value

        output = io.BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            archive.writestr("health.json", json.dumps(health, ensure_ascii=False))
            archive.writestr("recent_jobs.json", json.dumps(recent_jobs or [], ensure_ascii=False))
            archive.writestr("toolkit_probes.json", json.dumps(redact_values(toolkit_probes or {}), ensure_ascii=False))
            if include_logs:
                cutoff = utc_text(datetime.now(timezone.utc) - timedelta(hours=hours))
                where, params = "timestamp_utc >= ?", [cutoff]
                if core_ids is not None:
                    placeholders = ", ".join("?" for _ in core_ids)
                    where += f" AND (origin = 'backend' OR core_id IN ({placeholders}))"
                    params.extend(core_ids)
                with closing(self._reader()) as connection, archive.open("diagnostic_logs.jsonl", "w") as logs:
                    for row in connection.execute(
                        f"SELECT * FROM diagnostic_logs WHERE {where} ORDER BY timestamp_utc DESC, id DESC", params,
                    ):
                        item = {key: self.redact.text(value) if isinstance(value, str) and key in _EXPORT_TEXT_FIELDS
                                else value for key, value in dict(row).items()}
                        logs.write((json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8"))
        return output.getvalue()


_EXPORT_TEXT_FIELDS = set(_FIELDS) - {"timestamp_utc", "origin", "core_id", "node_id", "level"}


def _encode_cursor(item: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps([item["timestamp_utc"], item["id"]]).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, int]:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cursor):
            raise ValueError
        timestamp, row_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if type(row_id) is not int or not 0 < row_id <= 2**63 - 1:
            raise ValueError
        if not isinstance(timestamp, str) or utc_text(datetime.fromisoformat(timestamp).astimezone(timezone.utc)) != timestamp:
            raise ValueError
        if _encode_cursor({"timestamp_utc": timestamp, "id": row_id}) != cursor:
            raise ValueError
    except (ValueError, TypeError) as error:
        raise ValueError("invalid diagnostic cursor") from error
    return timestamp, row_id


class CoreDiagnosticsForwarder:
    def __init__(self, core_id: str, redact: Redactor, *, capacity: int = CORE_BUFFER_LIMIT) -> None:
        self.core_id = core_id
        self.redact = redact
        self.capacity = capacity
        self._events: list[dict] = []
        self._session = uuid4().hex
        self._sequence = 0
        self._sent_through = 0
        self._dropped_count = 0
        self._dropped_window: dict[str, str] | None = None
        self._lock = Lock()

    def emit(self, data: dict) -> None:
        with self._lock:
            self._sequence += 1
            event = diagnostic_event({**data, "event_id": f"{self._session}:{self._sequence}"}, self.redact,
                                     origin="core", core_id=self.core_id)
            if len(self._events) == self.capacity:
                index = next((i for i, item in enumerate(self._events) if item["level"] == "WARNING"), None)
                if index is None and event["level"] == "WARNING":
                    self._record_drop(event)
                    return
                self._record_drop(self._events.pop(0 if index is None else index))
            self._events.append(event)

    def _record_drop(self, event: dict) -> None:
        timestamp = event["timestamp_utc"]
        previous = self._dropped_window or {"first_utc": timestamp, "last_utc": timestamp}
        self._dropped_count += 1
        self._dropped_window = {"first_utc": min(previous["first_utc"], timestamp),
                                "last_utc": max(previous["last_utc"], timestamp)}

    def depth(self) -> int:
        with self._lock:
            return len(self._events)

    def batch(self) -> dict | None:
        with self._lock:
            if not self._events:
                return None
            events = []
            size = 0
            for event in self._events[:BATCH_LIMIT]:
                # Stay below the default 1 MiB WS limit after JSON escaping.
                size += len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
                if events and size > 768 * 1024:
                    break
                events.append(event)
            self._sent_through = int(events[-1]["event_id"].split(":")[1])
            return {"core_id": self.core_id, "dropped_count": self._dropped_count,
                    "dropped_window": self._dropped_window, "events": events}

    def ack(self, event_id: str) -> None:
        if not isinstance(event_id, str) or not re.fullmatch(rf"{self._session}:[0-9]{{1,20}}", event_id):
            return
        through = int(event_id.split(":")[1])
        with self._lock:
            if through <= self._sent_through:
                self._events[:] = [item for item in self._events if int(item["event_id"].split(":")[1]) > through]


class DiagnosticLogHandler(logging.Handler):
    def __init__(self, emit: Callable[[dict], None]) -> None:
        super().__init__(logging.WARNING)
        self._emit = emit

    def emit(self, record: logging.LogRecord) -> None:
        try:
            trace = record.exc_info
            self._emit({
                "level": "CRITICAL" if record.levelno >= logging.CRITICAL else
                         "ERROR" if record.levelno >= logging.ERROR else "WARNING",
                "timestamp_utc": utc_text(datetime.fromtimestamp(record.created, timezone.utc)),
                "subsystem": getattr(record, "subsystem", record.name), "message": record.getMessage(),
                **{key: getattr(record, key) for key in ("core_id", "node_id", "request_id", "error_code") if hasattr(record, key)},
                "exception_type": trace[0].__name__ if trace and trace[0] else None,
                "traceback": "".join(format_exception(*trace)) if trace else None,
            })
        except Exception:
            # Telemetry cannot interrupt logging callers, including during shutdown.
            with suppress(OSError, ValueError):
                print("diagnostic logging adapter failed", file=sys.stderr)


async def committed(result: Future[bool]) -> bool:
    # Cancellation of a WebSocket must not cancel the writer's receipt.
    return await asyncio.shield(asyncio.wrap_future(result))
