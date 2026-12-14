from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from queue import Full, Queue
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, TypeVar

from .logger import log


SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_MAX_RETRIES = 2
SQLITE_RETRY_SLEEP_SECONDS = 0.05
SQLITE_WARNING_INTERVAL_SECONDS = 60.0
SQLITE_BACKGROUND_QUEUE_SIZE = 2048

_WAL_DATABASES: dict[Path, tuple[int, int]] = {}
_WAL_INIT_LOCK = threading.Lock()

T = TypeVar("T")


class SQLiteBackgroundQueueError(RuntimeError):
    pass


@dataclass(frozen=True)
class _SQLiteWriteJob:
    sequence: int
    action: str
    operation: Callable[[], None]
    on_success: Callable[[], None]
    on_error: Callable[[Exception], None]


class SQLiteBackgroundWriter:
    """A lazily started bounded FIFO shared by non-blocking telemetry writes."""

    def __init__(
        self,
        *,
        max_queue_size: int = SQLITE_BACKGROUND_QUEUE_SIZE,
        thread_name: str = "ldplayer2-sqlite-writer",
    ) -> None:
        self.max_queue_size = max(1, int(max_queue_size))
        self.thread_name = str(thread_name)
        self._queue: Queue[_SQLiteWriteJob | object] = Queue(maxsize=self.max_queue_size)
        self._stop_marker = object()
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None
        self._submitted = 0
        self._completed = 0
        self._closed = False

    def submit(
        self,
        operation: Callable[[], None],
        *,
        action: str,
        on_success: Callable[[], None],
        on_error: Callable[[Exception], None],
    ) -> bool:
        error: Exception | None = None
        with self._condition:
            if self._closed:
                error = SQLiteBackgroundQueueError(
                    f"SQLite background writer is closed; action={action}"
                )
            else:
                self._ensure_thread_locked()
                sequence = self._submitted + 1
                job = _SQLiteWriteJob(
                    sequence=sequence,
                    action=str(action),
                    operation=operation,
                    on_success=on_success,
                    on_error=on_error,
                )
                try:
                    self._queue.put_nowait(job)
                except Full:
                    error = SQLiteBackgroundQueueError(
                        f"SQLite background writer queue is full; action={action}"
                    )
                else:
                    self._submitted = sequence
                    return True
        if error is not None:
            self._notify_error(on_error, error, action=str(action))
        return False

    def flush(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            target = self._submitted
            return self._wait_for_sequence_locked(target, deadline)

    def close(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            self._closed = True
            target = self._submitted
            if not self._wait_for_sequence_locked(target, deadline):
                return False
            thread = self._thread
            if thread is None:
                return True
            self._queue.put_nowait(self._stop_marker)
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        thread.join(remaining)
        return not thread.is_alive()

    def pending_count(self) -> int:
        with self._condition:
            return max(0, self._submitted - self._completed)

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=self.thread_name,
            daemon=True,
        )
        self._thread.start()

    def _wait_for_sequence_locked(self, target: int, deadline: float | None) -> bool:
        while self._completed < target:
            if deadline is None:
                self._condition.wait()
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._condition.wait(remaining)
        return True

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is self._stop_marker:
                self._queue.task_done()
                return
            if not isinstance(item, _SQLiteWriteJob):  # pragma: no cover - internal invariant
                self._queue.task_done()
                continue
            try:
                item.operation()
            except Exception as error:
                self._notify_error(item.on_error, error, action=item.action)
            else:
                try:
                    item.on_success()
                except Exception as callback_error:  # pragma: no cover - defensive callback isolation
                    log.warning(
                        "SQLite background write success callback failed "
                        f"action={item.action} error={callback_error}"
                    )
            finally:
                with self._condition:
                    self._completed = item.sequence
                    self._condition.notify_all()
                self._queue.task_done()

    @staticmethod
    def _notify_error(
        callback: Callable[[Exception], None],
        error: Exception,
        *,
        action: str,
    ) -> None:
        try:
            callback(error)
        except Exception as callback_error:  # pragma: no cover - defensive callback isolation
            log.warning(
                "SQLite background write error callback failed "
                f"action={action} error={callback_error}"
            )


_SQLITE_BACKGROUND_WRITER = SQLiteBackgroundWriter()


def get_sqlite_background_writer() -> SQLiteBackgroundWriter:
    return _SQLITE_BACKGROUND_WRITER


def flush_sqlite_background_writes(timeout: float | None = None) -> bool:
    return _SQLITE_BACKGROUND_WRITER.flush(timeout=timeout)


class SQLiteAccess:
    def __init__(
        self,
        path: str | Path,
        *,
        label: str,
        row_factory: Any = sqlite3.Row,
        journal_mode: str | None = "WAL",
        synchronous: str | None = "NORMAL",
        busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS,
        max_retries: int = SQLITE_MAX_RETRIES,
        retry_sleep_seconds: float = SQLITE_RETRY_SLEEP_SECONDS,
        warning_interval_seconds: float = SQLITE_WARNING_INTERVAL_SECONDS,
    ) -> None:
        self.path = Path(path)
        self._resolved_path = self.path.resolve()
        self.label = str(label)
        self.row_factory = row_factory
        self.journal_mode = str(journal_mode).upper() if journal_mode else None
        self.synchronous = str(synchronous) if synchronous else None
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self.max_retries = max(0, int(max_retries))
        self.retry_sleep_seconds = max(0.0, float(retry_sleep_seconds))
        self.warning_interval_seconds = max(0.0, float(warning_interval_seconds))
        self._lock = threading.Lock()
        self._stats: dict[str, Any] = {
            "busy_retries": 0,
            "write_failures": 0,
            "read_failures": 0,
            "last_error": None,
            "last_error_at": None,
            "last_busy_at": None,
            "last_success_at": None,
            "last_busy_warning_at": None,
            "last_failure_warning_at": None,
        }
        self._warning_monotonic: dict[str, float] = {}

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect_once()
        try:
            yield conn
        except Exception:
            conn.rollback()
            raise
        else:
            try:
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def run(
        self,
        operation: Callable[[sqlite3.Connection], T],
        *,
        action: str,
        write: bool,
    ) -> T:
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                with self.connect() as conn:
                    result = operation(conn)
                self._mark_success()
                return result
            except sqlite3.OperationalError as error:
                if not self._is_busy_error(error):
                    self._mark_failure(error, write=write)
                    self._warn_failure(action=action, attempt=attempt + 1, error=error, write=write)
                    raise
                if attempt >= attempts - 1:
                    self._mark_failure(error, write=write)
                    self._warn_failure(action=action, attempt=attempt + 1, error=error, write=write)
                    raise
                self._mark_busy_retry()
                self._warn_busy_retry(action=action, attempt=attempt + 1, total_attempts=attempts, error=error, write=write)
                if self.retry_sleep_seconds > 0:
                    time.sleep(self.retry_sleep_seconds * (attempt + 1))
        raise AssertionError("sqlite retry loop terminated unexpectedly")

    def stats_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "label": self.label,
                "path": str(self.path),
                "busy_timeout_ms": self.busy_timeout_ms,
                "max_retries": self.max_retries,
                "busy_retries": int(self._stats["busy_retries"]),
                "write_failures": int(self._stats["write_failures"]),
                "read_failures": int(self._stats["read_failures"]),
                "last_error": self._stats["last_error"],
                "last_error_at": self._stats["last_error_at"],
                "last_busy_at": self._stats["last_busy_at"],
                "last_success_at": self._stats["last_success_at"],
                "last_busy_warning_at": self._stats["last_busy_warning_at"],
                "last_failure_warning_at": self._stats["last_failure_warning_at"],
            }

    def _connect_once(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout_ms / 1000.0)
        try:
            if self.journal_mode == "WAL":
                db_stat = self._resolved_path.stat()
                identity = (db_stat.st_dev, db_stat.st_ino)
                if db_stat.st_size == 0 or _WAL_DATABASES.get(self._resolved_path) != identity:
                    with _WAL_INIT_LOCK:
                        # A different connection may have initialized this file while we waited.
                        db_stat = self._resolved_path.stat()
                        identity = (db_stat.st_dev, db_stat.st_ino)
                        if db_stat.st_size == 0 or _WAL_DATABASES.get(self._resolved_path) != identity:
                            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                            if mode == "wal":
                                _WAL_DATABASES[self._resolved_path] = identity
            elif self.journal_mode:
                with _WAL_INIT_LOCK:
                    mode = conn.execute(f"PRAGMA journal_mode = {self.journal_mode}").fetchone()[0]
                    if mode != "wal":
                        _WAL_DATABASES.pop(self._resolved_path, None)
            if self.synchronous:
                conn.execute(f"PRAGMA synchronous = {self.synchronous}")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            conn.row_factory = self.row_factory
        except BaseException:
            conn.close()
            raise
        return conn

    @staticmethod
    def _is_busy_error(error: sqlite3.OperationalError) -> bool:
        message = str(error).lower()
        return "locked" in message or "busy" in message

    def _mark_busy_retry(self) -> None:
        with self._lock:
            self._stats["busy_retries"] = int(self._stats["busy_retries"]) + 1
            self._stats["last_busy_at"] = datetime.now().isoformat()

    def _mark_failure(self, error: Exception, *, write: bool) -> None:
        with self._lock:
            key = "write_failures" if write else "read_failures"
            self._stats[key] = int(self._stats[key]) + 1
            self._stats["last_error"] = str(error) or error.__class__.__name__
            self._stats["last_error_at"] = datetime.now().isoformat()

    def _mark_success(self) -> None:
        with self._lock:
            self._stats["last_success_at"] = datetime.now().isoformat()

    def _warn_busy_retry(
        self,
        *,
        action: str,
        attempt: int,
        total_attempts: int,
        error: Exception,
        write: bool,
    ) -> None:
        if not self._should_warn("busy_retry"):
            return
        with self._lock:
            self._stats["last_busy_warning_at"] = datetime.now().isoformat()
        log.warning(
            "sqlite busy; retrying {} action={} mode={} attempt={}/{} path={} error={}",
            self.label,
            action,
            "write" if write else "read",
            attempt,
            total_attempts,
            self.path,
            error,
        )

    def _warn_failure(
        self,
        *,
        action: str,
        attempt: int,
        error: Exception,
        write: bool,
    ) -> None:
        if not self._should_warn("operation_failure"):
            return
        with self._lock:
            self._stats["last_failure_warning_at"] = datetime.now().isoformat()
        log.warning(
            "sqlite operation failed {} action={} mode={} attempt={} path={} error={}",
            self.label,
            action,
            "write" if write else "read",
            attempt,
            self.path,
            error,
        )

    def _should_warn(self, kind: str) -> bool:
        now = time.monotonic()
        with self._lock:
            last = self._warning_monotonic.get(kind)
            if last is not None and now - last < self.warning_interval_seconds:
                return False
            self._warning_monotonic[kind] = now
            return True
