from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Iterator, TypeVar

from .logger import log
from .sqlite_helpers import SQLiteAccess
from .sqlite_helpers import get_sqlite_background_writer


RUNTIME_STATE_VERSION = 3
T = TypeVar("T")


@dataclass(frozen=True)
class RuntimeWindowOccurrence:
    occurrence_date: date
    plan_id: str
    mode_id: str
    window_key: str
    window_start: str
    window_end: str


@dataclass(frozen=True)
class TaskCenterRuntimeSnapshot:
    fingerprint: str
    status: str
    current_window_keys: tuple[str, ...]
    window_occurrences: tuple[RuntimeWindowOccurrence, ...]
    group_current_times: dict[str, int]
    window_node_attempts: dict[str, dict[str, int]]
    window_node_next_cycles: dict[str, dict[str, int]]
    window_node_retry_positions: dict[str, dict[str, int]]
    window_node_success_cycles: dict[str, dict[str, set[int]]]
    window_node_completed: dict[str, set[str]]
    retry_sequence: int
    current_times: int
    launch_queue: list[str]
    nodes: dict[str, dict[str, Any]]
    saved_at: datetime
    pending_window_exit_stops: set[str] = field(default_factory=set)
    window_metric_recovery_blocked: set[str] = field(default_factory=set)
    fingerprint_matched: bool = True


class TaskCenterRuntimeStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._sqlite = SQLiteAccess(
            self.db_path,
            label="task_center_runtime_state",
            synchronous="FULL",
        )
        self._background_writer = get_sqlite_background_writer()
        self._pending_lock = threading.Lock()
        self._generation = 0
        self._pending_snapshot: tuple[int, TaskCenterRuntimeSnapshot] | None = None
        self._drain_queued = False
        self._pending_success_callbacks: dict[int, list[Callable[[], None]]] = {}
        self._pending_error_callbacks: dict[int, list[Callable[[Exception], None]]] = {}
        self._init_schema()

    def save(self, snapshot: TaskCenterRuntimeSnapshot) -> None:
        with self._pending_lock:
            self._generation += 1
            self._pending_snapshot = None
            self._pending_success_callbacks.clear()
            self._pending_error_callbacks.clear()
        if not self._background_writer.flush():
            raise RuntimeError("unable to flush pending task center runtime snapshots")
        self._save_now(snapshot)

    def _save_now(self, snapshot: TaskCenterRuntimeSnapshot) -> None:
        payload = _snapshot_to_payload(snapshot)
        def _save(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO task_center_runtime_state (id, version, fingerprint, status, saved_at, payload)
                VALUES ('task_center', ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    version = excluded.version,
                    fingerprint = excluded.fingerprint,
                    status = excluded.status,
                    saved_at = excluded.saved_at,
                    payload = excluded.payload
                """,
                (
                    RUNTIME_STATE_VERSION,
                    snapshot.fingerprint,
                    snapshot.status,
                    snapshot.saved_at.isoformat(),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                ),
            )
        self._write("save runtime snapshot", _save)

    def save_async(
        self,
        snapshot: TaskCenterRuntimeSnapshot,
        *,
        on_success: Callable[[], None] = lambda: None,
        on_error: Callable[[Exception], None] = lambda _error: None,
    ) -> bool:
        submitted_generation = 0
        with self._pending_lock:
            self._generation += 1
            submitted_generation = self._generation
            self._pending_snapshot = (self._generation, snapshot)
            self._pending_success_callbacks.setdefault(self._generation, []).append(on_success)
            self._pending_error_callbacks.setdefault(self._generation, []).append(on_error)
            if self._drain_queued:
                return True
            self._drain_queued = True

        generation_state = {"outcomes": {}}

        def drain() -> None:
            while True:
                with self._pending_lock:
                    pending = self._pending_snapshot
                    self._pending_snapshot = None
                    if pending is None:
                        self._drain_queued = False
                        return
                try:
                    self._save_now(pending[1])
                except Exception as error:
                    outcome = error
                else:
                    outcome = None
                with self._pending_lock:
                    for generation in self._pending_success_callbacks:
                        if generation <= pending[0]:
                            generation_state["outcomes"].setdefault(generation, outcome)

        def notify_success() -> None:
            with self._pending_lock:
                outcomes = generation_state["outcomes"]
                callbacks = [(callback, outcomes[generation])
                             for generation in outcomes
                             for callback in self._pending_success_callbacks.pop(generation, [])]
                errors = [(callback, outcomes[generation])
                          for generation in outcomes
                          for callback in self._pending_error_callbacks.pop(generation, [])]
            for callback, error in callbacks:
                if error is None:
                    callback()
            for callback, error in errors:
                if error is not None:
                    callback(error)

        def notify_error(error: Exception) -> None:
            with self._pending_lock:
                callbacks = self._pending_error_callbacks.pop(submitted_generation, [])
                self._pending_success_callbacks.pop(submitted_generation, None)
            for callback in callbacks:
                callback(error)

        submitted = self._background_writer.submit(
            drain, action="save task center runtime snapshot", on_success=notify_success, on_error=notify_error,
        )
        if not submitted:
            with self._pending_lock:
                if self._pending_snapshot is not None and self._pending_snapshot[0] == submitted_generation:
                    self._pending_snapshot = None
                self._pending_success_callbacks.pop(submitted_generation, None)
                self._pending_error_callbacks.pop(submitted_generation, None)
                self._drain_queued = False
        return submitted

    def load(self, fingerprint: str) -> TaskCenterRuntimeSnapshot | None:
        def _load(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                """
                SELECT version, fingerprint, payload
                FROM task_center_runtime_state
                WHERE id = 'task_center'
                """
            ).fetchone()
        row = self._read("load runtime snapshot", _load)
        if row is None:
            return None
        version = int(row["version"])
        if version != RUNTIME_STATE_VERSION:
            self._discard_invalid_snapshot(f"unsupported version {version}")
            return None
        try:
            payload = json.loads(str(row["payload"]))
            if not isinstance(payload, dict):
                raise ValueError("runtime snapshot payload must be an object")
            snapshot = _snapshot_from_payload(payload)
            if snapshot.fingerprint != row["fingerprint"]:
                raise ValueError("runtime snapshot payload fingerprint mismatch")
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
            self._discard_invalid_snapshot(f"invalid payload: {error}")
            return None
        return replace(snapshot, fingerprint_matched=snapshot.fingerprint == fingerprint)

    def clear(self) -> None:
        with self._pending_lock:
            self._generation += 1
            self._pending_snapshot = None
            self._pending_success_callbacks.clear()
            self._pending_error_callbacks.clear()
        if not self._background_writer.flush():
            raise RuntimeError("unable to flush pending task center runtime snapshots")
        def _clear(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM task_center_runtime_state WHERE id = 'task_center'")
        self._write("clear runtime snapshot", _clear)

    def _discard_invalid_snapshot(self, reason: str) -> None:
        try:
            self.clear()
        except Exception as error:
            log.warning(
                f"invalid task center runtime snapshot could not be cleared: {reason}; error={error}"
            )
            return
        log.warning(f"invalid task center runtime snapshot discarded: {reason}")

    def _init_schema(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_center_runtime_state (
                    id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL,
                    saved_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
        self._write("init runtime state schema", _init)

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


def _snapshot_to_payload(snapshot: TaskCenterRuntimeSnapshot) -> dict[str, Any]:
    return {
        "fingerprint": snapshot.fingerprint,
        "status": snapshot.status,
        "current_window_keys": list(snapshot.current_window_keys),
        "window_occurrences": [
            {
                "occurrence_date": occurrence.occurrence_date.isoformat(),
                "plan_id": occurrence.plan_id,
                "mode_id": occurrence.mode_id,
                "window_key": occurrence.window_key,
                "window_start": occurrence.window_start,
                "window_end": occurrence.window_end,
            }
            for occurrence in snapshot.window_occurrences
        ],
        "group_current_times": snapshot.group_current_times,
        "window_node_attempts": snapshot.window_node_attempts,
        "window_node_next_cycles": snapshot.window_node_next_cycles,
        "window_node_retry_positions": snapshot.window_node_retry_positions,
        "window_node_success_cycles": {
            window_key: {node_key: sorted(cycles) for node_key, cycles in nodes.items()}
            for window_key, nodes in snapshot.window_node_success_cycles.items()
        },
        "window_node_completed": {
            window_key: sorted(node_keys)
            for window_key, node_keys in snapshot.window_node_completed.items()
        },
        "retry_sequence": snapshot.retry_sequence,
        "current_times": snapshot.current_times,
        "launch_queue": snapshot.launch_queue,
        "nodes": snapshot.nodes,
        "saved_at": snapshot.saved_at.isoformat(),
        "pending_window_exit_stops": sorted(snapshot.pending_window_exit_stops),
        "window_metric_recovery_blocked": sorted(snapshot.window_metric_recovery_blocked),
    }


def _snapshot_from_payload(payload: dict[str, Any]) -> TaskCenterRuntimeSnapshot:
    status = str(payload["status"])
    if status not in {"starting", "running", "paused", "stopped"}:
        raise ValueError(f"invalid runtime snapshot status: {status}")
    raw_occurrences = payload["window_occurrences"]
    if not isinstance(raw_occurrences, list):
        raise ValueError("runtime snapshot window_occurrences must be a list")
    window_occurrences: list[RuntimeWindowOccurrence] = []
    for raw_occurrence in raw_occurrences:
        if not isinstance(raw_occurrence, dict):
            raise ValueError("runtime snapshot window occurrence must be an object")
        occurrence = RuntimeWindowOccurrence(
            occurrence_date=date.fromisoformat(str(raw_occurrence["occurrence_date"])),
            plan_id=str(raw_occurrence["plan_id"]),
            mode_id=str(raw_occurrence["mode_id"]),
            window_key=str(raw_occurrence["window_key"]),
            window_start=str(raw_occurrence["window_start"]),
            window_end=str(raw_occurrence["window_end"]),
        )
        if not all(
            (
                occurrence.plan_id,
                occurrence.mode_id,
                occurrence.window_key,
                occurrence.window_start,
                occurrence.window_end,
            )
        ):
            raise ValueError("runtime snapshot window occurrence fields must be non-empty")
        window_occurrences.append(occurrence)
    if len({(item.occurrence_date, item.window_key) for item in window_occurrences}) != len(window_occurrences):
        raise ValueError("runtime snapshot window occurrences must be unique")
    raw_nodes = payload.get("nodes", {})
    if not isinstance(raw_nodes, dict):
        raise ValueError("runtime snapshot nodes must be an object")
    if any(not isinstance(node_state, dict) for node_state in raw_nodes.values()):
        raise ValueError("runtime snapshot node state must be an object")
    nodes = {str(node_key): dict(node_state) for node_key, node_state in raw_nodes.items()}
    pending_window_exit_stops = payload.get("pending_window_exit_stops", [])
    if not isinstance(pending_window_exit_stops, list) or not all(
        isinstance(key, str) for key in pending_window_exit_stops
    ):
        raise ValueError("runtime snapshot pending_window_exit_stops must be a list of node keys")
    blocked_windows = payload.get("window_metric_recovery_blocked", [])
    if not isinstance(blocked_windows, list) or not all(isinstance(key, str) for key in blocked_windows):
        raise ValueError("runtime snapshot window_metric_recovery_blocked must be a list of window keys")
    for node_key, node_state in nodes.items():
        window_key = node_state.get("run_window_key")
        if window_key is not None and not isinstance(window_key, str):
            raise ValueError(f"runtime snapshot node {node_key} run_window_key must be a string")
        occurrence_date = node_state.get("run_occurrence_date")
        if occurrence_date is not None:
            date.fromisoformat(occurrence_date)
        for field in (
            "death_time",
            "last_screen_time",
            "last_inspection_attempt_at", "last_valid_inspection_at", "blind_empty_since",
            "last_end_time",
            "last_reboot_time",
            "run_action_epoch_started_at",
            "need_quit_detected_at",
            "relaunch_backoff_until",
            "initial_death_time",
        ):
            value = node_state.get(field)
            if value in ("", None):
                continue
            if not isinstance(value, str):
                raise ValueError(f"runtime snapshot node {node_key} {field} must be an ISO datetime")
            datetime.fromisoformat(value)
    return TaskCenterRuntimeSnapshot(
        fingerprint=str(payload["fingerprint"]),
        status=status,
        current_window_keys=tuple(str(item) for item in payload.get("current_window_keys", [])),
        window_occurrences=tuple(window_occurrences),
        group_current_times={str(key): int(value) for key, value in payload.get("group_current_times", {}).items()},
        window_node_attempts={
            str(window_key): {str(node_key): int(cycle) for node_key, cycle in nodes.items()}
            for window_key, nodes in payload.get("window_node_attempts", {}).items()
        },
        window_node_next_cycles={
            str(window_key): {str(node_key): int(cycle) for node_key, cycle in nodes.items()}
            for window_key, nodes in payload.get("window_node_next_cycles", {}).items()
        },
        window_node_retry_positions={
            str(window_key): {str(node_key): int(position) for node_key, position in nodes.items()}
            for window_key, nodes in payload.get("window_node_retry_positions", {}).items()
        },
        window_node_success_cycles={
            str(window_key): {str(node_key): {int(cycle) for cycle in cycles} for node_key, cycles in nodes.items()}
            for window_key, nodes in payload.get("window_node_success_cycles", {}).items()
        },
        window_node_completed={
            str(window_key): {str(node_key) for node_key in node_keys}
            for window_key, node_keys in payload.get("window_node_completed", {}).items()
        },
        retry_sequence=int(payload.get("retry_sequence", 0)),
        current_times=int(payload.get("current_times", 0)),
        launch_queue=[str(item) for item in payload.get("launch_queue", [])],
        nodes=nodes,
        saved_at=datetime.fromisoformat(str(payload["saved_at"])),
        pending_window_exit_stops=set(pending_window_exit_stops),
        window_metric_recovery_blocked=set(blocked_windows),
    )
