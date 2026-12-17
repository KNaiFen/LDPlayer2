from __future__ import annotations

import asyncio
import base64
import binascii
from collections import deque
from concurrent.futures import Future as ConcurrentFuture
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import heapq
import ipaddress
import inspect
import json
import math
import os
from pathlib import Path
import re
from secrets import compare_digest, token_urlsafe
from threading import Lock
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Literal, TypeVar

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ldplayer2_core import Mode, TaskCenter
from ldplayer2_core.auto_restart import consume_backend_restart_marker, peek_backend_restart_marker
from ldplayer2_core.config import (
    AppConfig,
    DEFAULT_CONFIG_PATH,
    EmulatorPaths,
    NodeConfig,
    NotificationEmailConfig,
    PROJECT_ROOT,
    RuntimeSettings,
    RuntimeWindow,
    cores_to_public_raw,
    cores_to_raw,
    load_raw_config,
    migrate_console_preview_settings,
    notification_settings_to_raw,
    parse_config,
    parse_notifications,
    parse_cores,
    parse_nodes,
    parse_screenshot_detection,
    scheduler_config_to_raw,
    screenshot_detection_to_raw,
    validate_scheduler_raw,
    validate_core_token_candidate,
    write_raw_config,
)
from ldplayer2_core.config_recovery import ConfigLoadResult, load_json_config
from ldplayer2_core.h264_fmp4 import LDMP_INIT, LDMP_KEYFRAME, parse_ldmp_packet
from ldplayer2_core.identity import node_key, validate_core_id
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.live_capture import LIVE_INPUT_KEYCODES, validate_png_ihdr_dimensions
from ldplayer2_core.logger import log
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import (
    CoreConnection,
    CoreCredentialInvalidation,
    RemoteCommandAPI,
    RemoteCoreError,
    RemoteCoreRegistry,
)
from ldplayer2_core.screenshot_paths import resolve_screenshot_path, validate_screenshot_name
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenterStoppingError
from backend.notifications import NotificationService
from backend.process_lock import BackendProcessLock


router = APIRouter()
_backend_startup_automation_enabled = True
_backend_runtime_lock = Lock()
_backend_runtime_initialized = False


def _load_backend_startup_config(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    *,
    history_directory: str | Path | None = None,
) -> ConfigLoadResult[AppConfig]:
    primary = Path(config_path)
    history = Path(history_directory) if history_directory is not None else primary.parent / "data" / "config_backups"
    return load_json_config(primary, parse_config, history_directory=history)


backend_config_load_result: ConfigLoadResult[AppConfig]
config: AppConfig
core_registry: RemoteCoreRegistry
remote_commands: RemoteCommandAPI
task_center: TaskCenter
operational_events: OperationalEventStore
notification_service: NotificationService
config_backups: ConfigBackupStore
active_auth_tokens: set[str] = set()
LOGIN_FAILURE_THRESHOLD = 3
LOGIN_BACKOFF_BASE_SECONDS = 1.0
LOGIN_BACKOFF_MAX_SECONDS = 60.0
LOGIN_ATTEMPT_TTL_SECONDS = 15 * 60.0
LOGIN_ATTEMPT_MAX_CLIENTS = 1024
MANAGEMENT_PASSWORD_MIN_LENGTH = 12
BACKEND_BIND_HOST_ENV = "LDP_BACKEND_BIND_HOST"


@dataclass
class _LoginAttemptState:
    failures: int
    blocked_until: float
    last_seen: float


login_attempts: dict[str, _LoginAttemptState] = {}
login_attempts_lock = Lock()
last_viewer_seen: datetime | None = None
preview_worker_task: asyncio.Task | None = None
preview_history_index_task: asyncio.Task | None = None
preview_wakeup_event: asyncio.Event | None = None
live_preview_task: asyncio.Task | None = None
live_lease_task: asyncio.Task | None = None
live_session: dict[str, Any] | None = None
ended_live_sessions: dict[str, datetime] = {}
pending_preview_captures: dict[str, dict[str, Any]] = {}
card_preview_tasks: dict[str, asyncio.Task[bytes]] = {}
card_preview_core_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
runtime_window_cleanup_task: asyncio.Task | None = None
runtime_windows_reconcile_task: asyncio.Task | None = None
runtime_windows_reconcile_requested = False
core_connect_tasks: set[asyncio.Task[None]] = set()
preview_round_cursors: dict[str, int] = {}
preview_worker_state: dict[str, Any] = {
    "last_round_started_at": None,
    "last_round_finished_at": None,
    "next_round_after": None,
    "last_wakeup_at": None,
    "last_wakeup_reason": None,
    "last_error": None,
    "last_round_running_nodes": 0,
    "last_round_requested": 0,
    "last_round_skipped_offline": 0,
    "last_round_skipped_startup": 0,
    "last_round_skipped_not_running": 0,
    "last_round_skipped_stale": 0,
}
EVENT_STORE_WARNING_INTERVAL_SECONDS = 60.0

READ_SNAPSHOT_TTL_SECONDS = 1.0
PREVIEW_STARTUP_GRACE_SECONDS = 120
PREVIEW_REFRESH_PENDING_MIN_SECONDS = 120
PREVIEW_HISTORY_REBUILD_BATCH_SIZE = 200
PREVIEW_HISTORY_REBUILD_PAUSE_SECONDS = 0.2
PREVIEW_RUNNING_LIST_TIMEOUT_SECONDS = 15
PREVIEW_COMMAND_TIMEOUT_SECONDS = 20
PREVIEW_REQUEST_QUEUE_STALE_SECONDS = 20
PREVIEW_CORE_MAX_CONCURRENCY = 2
RUNTIME_WINDOW_CLEANUP_INTERVAL_SECONDS = 60
CORE_WS_HELLO_TIMEOUT_SECONDS = 5.0
PREVIEW_UPLOAD_MAX_BYTES = 8 * 1024 * 1024
LIVE_PREVIEW_REFRESH_SECONDS = 1.0
LIVE_PREVIEW_LEASE_SECONDS = 5.0
LIVE_PREVIEW_WATCHDOG_SECONDS = 0.25
LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS = 20
LIVE_STREAM_CONNECT_TIMEOUT_SECONDS = 10
LIVE_STREAM_TEXT_MAX_BYTES = 4096
LIVE_INPUT_MAX_PER_SECOND = 12
LIVE_FMP4_MAX_CHUNKS = 120
LIVE_FMP4_MAX_BYTES = 4 * 1024 * 1024
LIVE_KEYFRAME_COOLDOWN_SECONDS = 3.0
LIVE_KEYFRAME_WAIT_SECONDS = 5.0
LIVE_PREVIEW_ENDED_RETENTION_SECONDS = 60
CARD_PREVIEW_COMMAND_TIMEOUT_SECONDS = 20
PREVIEW_HISTORY_PRESET_SPANS: dict[str, timedelta | None] = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "12h": timedelta(hours=12),
    "24h": timedelta(hours=24),
    "3d": timedelta(days=3),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "all": None,
}


def _new_event_store_health_state() -> dict[str, Any]:
    return {
        "healthy": True,
        "last_error": None,
        "last_failure_at": None,
        "last_success_at": None,
        "last_warning_at": None,
        "last_warning_monotonic": None,
        "consecutive_failures": 0,
    }


event_store_health_lock = Lock()
event_store_health_state = _new_event_store_health_state()
preview_capture_lock = Lock()
card_preview_tasks_lock = Lock()


class TransientPreviewError(RuntimeError):
    pass


class CardPreviewConflict(TransientPreviewError):
    pass


class EndpointLimiter:
    def __init__(self, limit: int, acquire_timeout_seconds: float = 0.5) -> None:
        self._limit = limit
        self._loop: asyncio.AbstractEventLoop | None = None
        self._semaphore = asyncio.BoundedSemaphore(limit)
        self._in_flight: set[asyncio.Future[Any]] = set()
        self.acquire_timeout_seconds = acquire_timeout_seconds

    async def run(self, label: str, func: Callable[[], Any]) -> Any:
        _ = label
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._semaphore = asyncio.BoundedSemaphore(self._limit)
        semaphore = self._semaphore
        try:
            async with asyncio.timeout(self.acquire_timeout_seconds):
                await semaphore.acquire()
        except TimeoutError as error:
            raise HTTPException(status_code=503, detail="backend busy; retry later") from error
        try:
            result = func()
            if inspect.isawaitable(result):
                work = asyncio.ensure_future(result)
            else:
                semaphore.release()
                return result
        except BaseException:
            semaphore.release()
            raise

        def release(completed: asyncio.Future[Any]) -> None:
            self._in_flight.discard(completed)
            semaphore.release()
            if not completed.cancelled():
                completed.exception()

        self._in_flight.add(work)
        work.add_done_callback(release)
        return await asyncio.shield(work)


class AsyncThreadLock:
    def __init__(self, poll_interval_seconds: float = 0.01) -> None:
        self._lock = Lock()
        self._poll_interval_seconds = poll_interval_seconds

    async def __aenter__(self) -> "AsyncThreadLock":
        while not self._lock.acquire(blocking=False):
            await asyncio.sleep(self._poll_interval_seconds)
        return self

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        _ = exc_type
        _ = exc
        _ = traceback
        self._lock.release()


Snapshot = TypeVar("Snapshot")


class ReadSnapshotCache:
    def __init__(self, ttl_seconds: float) -> None:
        self.ttl_seconds = ttl_seconds
        self._generation = 0
        self._entries: dict[str, tuple[float, Any]] = {}

    def invalidate(self) -> None:
        self._generation += 1
        self._entries.clear()

    async def get(self, key: str, builder: Callable[[], Awaitable[Snapshot]]) -> Snapshot:
        now = time.monotonic()
        entry = self._entries.get(key)
        if entry is not None and now < entry[0]:
            return deepcopy(entry[1])
        generation = self._generation
        value = await builder()
        if generation == self._generation:
            self._entries[key] = (now + self.ttl_seconds, deepcopy(value))
        return value


read_aggregation_limiter = EndpointLimiter(2)
preview_history_limiter = EndpointLimiter(2)
config_limiter = EndpointLimiter(1)
config_apply_lock = AsyncThreadLock()
live_session_lock = AsyncThreadLock()
read_snapshot_cache = ReadSnapshotCache(READ_SNAPSHOT_TTL_SECONDS)


def _invalidate_read_snapshot_cache() -> None:
    read_snapshot_cache.invalidate()


def _preview_event() -> asyncio.Event:
    global preview_wakeup_event
    loop = asyncio.get_running_loop()
    event_loop = getattr(preview_wakeup_event, "_loop", None) if preview_wakeup_event is not None else None
    if preview_wakeup_event is None or (event_loop is not None and event_loop is not loop):
        preview_wakeup_event = asyncio.Event()
    return preview_wakeup_event


def _wake_preview_worker(reason: str) -> None:
    global preview_wakeup_event
    preview_worker_state["last_wakeup_at"] = datetime.now()
    preview_worker_state["last_wakeup_reason"] = reason
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    event_loop = getattr(preview_wakeup_event, "_loop", None) if preview_wakeup_event is not None else None
    if loop is not None and event_loop is not None and event_loop is not loop:
        preview_wakeup_event = None
    if preview_wakeup_event is not None:
        preview_wakeup_event.set()


def _viewer_is_active(now: datetime | None = None) -> bool:
    if last_viewer_seen is None:
        return False
    active_for = timedelta(seconds=max(15, config.console.poll_interval_seconds * 3))
    return (now or datetime.now()) - last_viewer_seen <= active_for


def _iso_or_none(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, str) else None


def _live_session_is_active(now: datetime | None = None) -> bool:
    session = live_session
    if session is None:
        return False
    lease_expires_at = session.get("lease_expires_at")
    return isinstance(lease_expires_at, datetime) and lease_expires_at > (now or datetime.now())


def _live_session_status(session: dict[str, Any] | None = None) -> dict[str, Any] | None:
    current = session if session is not None else live_session
    if current is None:
        return None
    cutoff = time.monotonic() - 2.0
    fps = sum(timestamp > cutoff for timestamp in current.get("frame_timestamps", ())) / 2.0
    return {
        "session_id": str(current["session_id"]),
        "core_id": str(current["core_id"]),
        "node_id": int(current["node_id"]),
        "node_key": str(current["node_key"]),
        "state": str(current.get("state") or "waiting"),
        "frame_version": int(current.get("frame_version") or 0),
        "last_frame_at": _iso_or_none(current.get("last_frame_at")),
        "last_error": current.get("last_error"),
        "refresh_interval_ms": int(LIVE_PREVIEW_REFRESH_SECONDS * 1000),
        "lease_expires_at": _iso_or_none(current.get("lease_expires_at")),
        "transport": current.get("stream_mode", "poll"),
        "input_supported": bool(current.get("input_supported", False)),
        "codec": current.get("codec", "jpeg"),
        "codec_mime": current.get("codec_mime"),
        "capture_mode": current.get("capture_mode"),
        "width": current.get("frame_width"),
        "height": current.get("frame_height"),
        "fps": fps,
        "stream_url": f"/viewer/live/{current['session_id']}/ws",
        "stream_stats": current.get("stream_stats"),
    }


def _live_session_matches(session_id: str, *, core_id: str | None = None, node_id: int | None = None) -> bool:
    session = live_session
    if session is None or not session_id.isascii() or not compare_digest(str(session.get("session_id")), session_id):
        return False
    if core_id is not None and str(session.get("core_id")) != str(core_id):
        return False
    if node_id is not None and int(session.get("node_id") or 0) != int(node_id):
        return False
    return True


def _live_session_missing_error(session_id: str) -> HTTPException:
    ended_at = ended_live_sessions.get(str(session_id))
    if ended_at is not None and (datetime.now() - ended_at).total_seconds() <= LIVE_PREVIEW_ENDED_RETENTION_SECONDS:
        return HTTPException(status_code=410, detail="live preview session has ended")
    return HTTPException(status_code=404, detail="live preview session not found")


def _register_preview_capture(
    *,
    kind: str,
    core_id: str,
    node_id: int,
    session_id: str | None,
    deadline_monotonic: float,
    compression_mode: str,
    preview_live_max_edge: int,
    preview_live_jpeg_quality: int,
) -> tuple[str, ConcurrentFuture[bytes]]:
    capture_id = token_urlsafe(24)
    future: ConcurrentFuture[bytes] = ConcurrentFuture()
    with preview_capture_lock:
        pending_preview_captures[capture_id] = {
            "capture_id": capture_id,
            "kind": kind,
            "core_id": core_id,
            "node_id": int(node_id),
            "session_id": session_id,
            "deadline_monotonic": deadline_monotonic,
            "compression_mode": compression_mode,
            "preview_live_max_edge": int(preview_live_max_edge),
            "preview_live_jpeg_quality": int(preview_live_jpeg_quality),
            "future": future,
        }
    return capture_id, future


def _discard_preview_capture(capture_id: str, reason: str | None = None) -> None:
    with preview_capture_lock:
        capture = pending_preview_captures.pop(capture_id, None)
    if capture is None or not reason:
        return
    future = capture.get("future")
    if isinstance(future, ConcurrentFuture) and not future.done():
        future.set_exception(TransientPreviewError(reason))


def _cancel_preview_captures(
    reason: str,
    *,
    kind: str | None = None,
    core_id: str | None = None,
    session_id: str | None = None,
) -> None:
    cancelled: list[dict[str, Any]] = []
    with preview_capture_lock:
        for capture_id, capture in list(pending_preview_captures.items()):
            if kind is not None and capture.get("kind") != kind:
                continue
            if core_id is not None and capture.get("core_id") != core_id:
                continue
            if session_id is not None and capture.get("session_id") != session_id:
                continue
            cancelled.append(pending_preview_captures.pop(capture_id))
    for capture in cancelled:
        future = capture.get("future")
        if isinstance(future, ConcurrentFuture) and not future.done():
            future.set_exception(TransientPreviewError(reason))


async def _capture_transient_preview(
    *,
    kind: str,
    core_id: str,
    node_id: int,
    session_id: str | None = None,
    deadline_monotonic: float | None = None,
    live_settings: tuple[str, int, int] | None = None,
) -> bytes:
    now = time.monotonic()
    timeout_seconds = LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS if kind == "live" else CARD_PREVIEW_COMMAND_TIMEOUT_SECONDS
    deadline = deadline_monotonic if deadline_monotonic is not None else now + timeout_seconds
    if deadline <= now:
        raise asyncio.TimeoutError
    compression_mode, preview_live_max_edge, preview_live_jpeg_quality = live_settings or (
        config.console.preview_compression_mode,
        config.console.preview_live_max_edge,
        config.console.preview_live_jpeg_quality,
    )
    capture_id, upload_future = _register_preview_capture(
        kind=kind,
        core_id=core_id,
        node_id=node_id,
        session_id=session_id,
        deadline_monotonic=deadline,
        compression_mode=compression_mode,
        preview_live_max_edge=preview_live_max_edge,
        preview_live_jpeg_quality=preview_live_jpeg_quality,
    )
    try:
        remaining = max(0.001, deadline - time.monotonic())
        result = await asyncio.wait_for(
            remote_commands.capture_live_preview(
                node_id,
                capture_id,
                session_id=session_id,
                core_id=core_id,
                compression_mode=compression_mode,
                quality=preview_live_jpeg_quality,
                max_edge=preview_live_max_edge,
                max_queue_age_ms=max(1, int(remaining * 1000)),
                timeout_seconds=max(1, int(remaining + 0.999)),
            ),
            timeout=remaining,
        )
        if isinstance(result, dict) and result.get("expired"):
            raise asyncio.TimeoutError
        failure = _preview_upload_failure_message(result)
        if failure:
            raise TransientPreviewError(failure)
        remaining = max(0.001, deadline - time.monotonic())
        return await asyncio.wait_for(asyncio.wrap_future(upload_future), timeout=remaining)
    finally:
        _discard_preview_capture(capture_id, "preview capture ended before upload completed")


def _card_preview_core_lock(core_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with card_preview_tasks_lock:
        entry = card_preview_core_locks.get(core_id)
        if entry is None or entry[0] is not loop:
            entry = (loop, asyncio.Lock())
            card_preview_core_locks[core_id] = entry
        return entry[1]


def _remove_card_preview_task(node_key_value: str, task: asyncio.Task[bytes]) -> None:
    with card_preview_tasks_lock:
        if card_preview_tasks.get(node_key_value) is task:
            card_preview_tasks.pop(node_key_value, None)


def _cancel_card_preview_tasks(*, core_id: str | None = None) -> None:
    with card_preview_tasks_lock:
        tasks = [
            task
            for node_key_value, task in card_preview_tasks.items()
            if core_id is None or node_key_value.startswith(f"{core_id}:")
        ]
    for task in tasks:
        if task.done():
            continue
        try:
            task.get_loop().call_soon_threadsafe(task.cancel)
        except RuntimeError:
            task.cancel()


async def _run_card_preview_capture(core_id: str, node_id: int, deadline: float) -> bytes:
    core_lock = _card_preview_core_lock(core_id)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError
    await asyncio.wait_for(core_lock.acquire(), timeout=remaining)
    try:
        if _live_session_is_active():
            raise CardPreviewConflict("live preview is active")
        node = task_center.nodes.get(node_key(core_id, node_id))
        if node is None or _node_is_config_tombstone(node.key) or not bool(node.status):
            raise CardPreviewConflict("node is not running")
        if core_id not in _connected_non_test_core_ids():
            raise CardPreviewConflict("core is not connected")
        data = await _capture_transient_preview(
            kind="card",
            core_id=core_id,
            node_id=node_id,
            deadline_monotonic=deadline,
        )
        node = task_center.nodes.get(node_key(core_id, node_id))
        if _live_session_is_active():
            raise CardPreviewConflict("live preview is active")
        if node is None or _node_is_config_tombstone(node.key) or not bool(node.status):
            raise CardPreviewConflict("node is not running")
        return data
    finally:
        core_lock.release()


async def _get_card_preview(core_id: str, node_id: int) -> bytes:
    node_key_value = node_key(core_id, node_id)
    loop = asyncio.get_running_loop()
    with card_preview_tasks_lock:
        task = card_preview_tasks.get(node_key_value)
        if task is None or task.done() or task.get_loop() is not loop:
            interval = max(1, int(config.console.preview_active_interval_seconds))
            deadline = time.monotonic() + interval
            task = loop.create_task(_run_card_preview_capture(core_id, node_id, deadline))
            card_preview_tasks[node_key_value] = task
            task.add_done_callback(lambda completed, key=node_key_value: _remove_card_preview_task(key, completed))
    return await asyncio.shield(task)


def preview_worker_status() -> dict[str, Any]:
    return {
        "running": bool(preview_worker_task and not preview_worker_task.done()),
        "paused": _live_session_is_active(),
        "pause_reason": "live_preview" if _live_session_is_active() else None,
        "active_interval_seconds": max(1, int(config.console.preview_active_interval_seconds)),
        "last_round_started_at": _iso_or_none(preview_worker_state.get("last_round_started_at")),
        "last_round_finished_at": _iso_or_none(preview_worker_state.get("last_round_finished_at")),
        "next_round_after": _iso_or_none(preview_worker_state.get("next_round_after")),
        "last_wakeup_at": _iso_or_none(preview_worker_state.get("last_wakeup_at")),
        "last_wakeup_reason": preview_worker_state.get("last_wakeup_reason"),
        "last_error": preview_worker_state.get("last_error"),
        "last_round_running_nodes": int(preview_worker_state.get("last_round_running_nodes") or 0),
        "last_round_requested": int(preview_worker_state.get("last_round_requested") or 0),
        "last_round_skipped_offline": int(preview_worker_state.get("last_round_skipped_offline") or 0),
        "last_round_skipped_startup": int(preview_worker_state.get("last_round_skipped_startup") or 0),
        "last_round_skipped_not_running": int(preview_worker_state.get("last_round_skipped_not_running") or 0),
        "last_round_skipped_stale": int(preview_worker_state.get("last_round_skipped_stale") or 0),
    }


def preview_history_index_status() -> dict[str, Any]:
    status = core_registry.preview_history_index_status()
    return {
        "running": bool(preview_history_index_task and not preview_history_index_task.done()),
        "state": str(status.get("state") or "pending"),
        "indexed_items": int(status.get("indexed_items") or 0),
        "scanned_nodes": int(status.get("scanned_nodes") or 0),
        "total_nodes": int(status.get("total_nodes") or 0),
        "cursor_core_id": status.get("cursor_core_id"),
        "cursor_node_id": status.get("cursor_node_id"),
        "cursor_image_id": status.get("cursor_image_id"),
        "started_at": _iso_or_none(status.get("started_at")),
        "updated_at": _iso_or_none(status.get("updated_at")),
        "completed_at": _iso_or_none(status.get("completed_at")),
        "last_error": status.get("last_error"),
    }

DEFAULT_CORE_DIAGNOSTIC_COMMANDS = [
    "diagnostic_ping",
    "get_running_list",
    "globalsetting",
    "launch",
    "quit",
    "quitall",
    "reboot",
    "sort_window",
    "tap",
    "screenshot",
    "screenshot_inspect",
    "capture_preview",
    "capture_live_preview",
    "publish_screenshot_preview",
    "adb_restart",
    "delete_all_temp_files",
    "delete_number_temp_files",
]
NODE_CORE_DIAGNOSTIC_COMMANDS = {
    "launch",
    "quit",
    "reboot",
    "tap",
    "screenshot",
    "screenshot_inspect",
    "capture_preview",
    "capture_live_preview",
    "publish_screenshot_preview",
    "delete_number_temp_files",
}


class RuntimeCORSMiddleware(CORSMiddleware):
    def __init__(self, app: Any, origins_provider: Callable[[], tuple[str, ...]]) -> None:
        self.origins_provider = origins_provider
        super().__init__(
            app,
            allow_origins=[],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    def is_allowed_origin(self, origin: str) -> bool:
        configured_origins = self.origins_provider()
        return "*" in configured_origins or origin in configured_origins


def _runtime_cors_origins() -> tuple[str, ...]:
    runtime_config = globals().get("config")
    if not isinstance(runtime_config, AppConfig):
        return ()
    return tuple(runtime_config.console.cors_origins)


def _auth_token_from_headers(headers: Any) -> str:
    authorization = str(headers.get("authorization") or "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return str(headers.get("x-auth-token") or "").strip()


def _login_client_key(request: Request) -> str:
    client = request.client
    host = str(client.host).strip() if client is not None else ""
    return (host or "unknown")[:255]


def _prune_login_attempts_locked(now: float) -> None:
    expired = [
        key
        for key, state in login_attempts.items()
        if now - state.last_seen >= LOGIN_ATTEMPT_TTL_SECONDS and now >= state.blocked_until
    ]
    for key in expired:
        login_attempts.pop(key, None)


def _record_login_failure_locked(client_key: str, current: float) -> int:
    state = login_attempts.get(client_key)
    if state is None:
        limit = max(1, int(LOGIN_ATTEMPT_MAX_CLIENTS))
        while len(login_attempts) >= limit:
            oldest_key = min(login_attempts, key=lambda key: login_attempts[key].last_seen)
            login_attempts.pop(oldest_key, None)
        failures = 1
    else:
        failures = state.failures + 1
    delay = 0.0
    if failures >= LOGIN_FAILURE_THRESHOLD:
        exponent = min(failures - LOGIN_FAILURE_THRESHOLD, 16)
        delay = min(LOGIN_BACKOFF_BASE_SECONDS * (2**exponent), LOGIN_BACKOFF_MAX_SECONDS)
    login_attempts[client_key] = _LoginAttemptState(
        failures=failures,
        blocked_until=current + delay,
        last_seen=current,
    )
    return math.ceil(delay)


def _record_login_failure(client_key: str, *, now: float | None = None) -> int:
    current = time.monotonic() if now is None else now
    with login_attempts_lock:
        _prune_login_attempts_locked(current)
        return _record_login_failure_locked(client_key, current)


def _evaluate_login_attempt(client_key: str, username: str, password: str) -> tuple[bool, int]:
    current = time.monotonic()
    with login_attempts_lock:
        _prune_login_attempts_locked(current)
        state = login_attempts.get(client_key)
        if state is not None and state.blocked_until > current:
            state.last_seen = current
            return False, max(1, math.ceil(state.blocked_until - current))
        if _credentials_match(username, password):
            login_attempts.pop(client_key, None)
            return True, 0
        return False, _record_login_failure_locked(client_key, current)


def _login_throttled_error(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="too many login attempts",
        headers={"Retry-After": str(max(1, retry_after))},
    )


def _is_core_preview_upload(path: str, method: str) -> bool:
    return (
        method.upper() == "POST"
        and path.startswith("/cores/")
        and (path.endswith("/preview") or path.endswith("/live-preview"))
    )


def _requires_auth(path: str, method: str) -> bool:
    if method.upper() == "OPTIONS":
        return False
    if path in {"/health", "/auth/login", "/auth/session", "/auth/logout"}:
        return False
    if path in {"/docs", "/redoc", "/openapi.json"} or path.startswith("/docs/"):
        return True
    if _is_core_preview_upload(path, method):
        return False
    protected_prefixes = (
        "/commands",
        "/cores",
        "/dashboard",
        "/emulators",
        "/metrics",
        "/notifications",
        "/nodes",
        "/scheduler",
        "/settings",
        "/task-center",
        "/viewer",
    )
    return path.startswith(protected_prefixes)


def _validate_auth_headers(headers: Any) -> None:
    token = _auth_token_from_headers(headers)
    if not token or token not in active_auth_tokens:
        raise HTTPException(status_code=401, detail="invalid session")


def _validate_core_id_for_http(value: str) -> str:
    try:
        return validate_core_id(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _configured_core_paths(core_id: str) -> EmulatorPaths | None:
    core = next((item for item in config.cores if item.id == core_id), None)
    return core.paths if core is not None else None


def _validate_screenshot_name_for_http(
    value: object,
    paths: EmulatorPaths | None,
) -> tuple[str, Path | None]:
    try:
        screenshot_name = validate_screenshot_name(value)
        if paths is None:
            return screenshot_name, None
        resolve_screenshot_path(paths.temp_screenshots, screenshot_name)
        return screenshot_name, resolve_screenshot_path(paths.temp_folder, screenshot_name)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="screenshot name is invalid") from error


async def _require_auth(request: Request) -> None:
    _validate_auth_headers(request.headers)


def _reset_event_store_health() -> None:
    with event_store_health_lock:
        event_store_health_state.clear()
        event_store_health_state.update(_new_event_store_health_state())


def _event_store_health_snapshot() -> dict[str, Any]:
    with event_store_health_lock:
        return dict(event_store_health_state)


def _mark_event_store_healthy() -> None:
    with event_store_health_lock:
        event_store_health_state["healthy"] = True
        event_store_health_state["last_error"] = None
        event_store_health_state["last_success_at"] = datetime.now()
        event_store_health_state["consecutive_failures"] = 0


def _mark_event_store_unhealthy(error: Exception) -> None:
    now = datetime.now()
    error_message = str(error) or error.__class__.__name__
    warning_count = 0
    should_warn = False
    with event_store_health_lock:
        event_store_health_state["healthy"] = False
        event_store_health_state["last_error"] = error_message
        event_store_health_state["last_failure_at"] = now
        event_store_health_state["consecutive_failures"] = int(event_store_health_state["consecutive_failures"]) + 1
        warning_count = int(event_store_health_state["consecutive_failures"])
        now_monotonic = time.monotonic()
        last_warning_monotonic = event_store_health_state["last_warning_monotonic"]
        if (
            last_warning_monotonic is None
            or now_monotonic - float(last_warning_monotonic) >= EVENT_STORE_WARNING_INTERVAL_SECONDS
        ):
            event_store_health_state["last_warning_monotonic"] = now_monotonic
            event_store_health_state["last_warning_at"] = now
            should_warn = True
    if should_warn:
        log.warning(
            "operational event store unavailable after {} consecutive failures: {}",
            warning_count,
            error_message,
        )


def _record_event(
    *,
    category: str,
    action: str,
    message: str,
    severity: str = "info",
    core_id: str | None = None,
    node_id: int | None = None,
    node_key_value: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        record_background = getattr(operational_events, "record_background", None)
        if callable(record_background):
            try:
                record_background(
                    category=category,
                    action=action,
                    message=message,
                    severity=severity,
                    core_id=core_id,
                    node_id=node_id,
                    node_key=node_key_value,
                    payload=payload,
                    on_success=_mark_event_store_healthy,
                    on_error=_mark_event_store_unhealthy,
                )
            except Exception as error:
                _mark_event_store_unhealthy(error)
            return
    try:
        operational_events.record(
            category=category,
            action=action,
            message=message,
            severity=severity,
            core_id=core_id,
            node_id=node_id,
            node_key=node_key_value,
            payload=payload,
        )
        _mark_event_store_healthy()
    except Exception as error:
        _mark_event_store_unhealthy(error)


def _record_backend_config_load_result(result: ConfigLoadResult[AppConfig]) -> None:
    if result.source == "primary" and not result.warnings:
        return
    action = "config_recovered_on_startup" if result.source != "primary" else "config_last_good_refresh_warning"
    message = "backend configuration recovered during startup" if result.source != "primary" else "backend configuration loaded with a backup warning"
    _record_event(
        category="config",
        action=action,
        message=message,
        severity="warning",
        payload=result.event_payload(),
    )
    log.warning(
        "backend config startup result source={} primary_error_type={} primary_error_summary={} warnings={}",
        result.source,
        result.primary_error.error_type if result.primary_error else None,
        result.primary_error.summary if result.primary_error else None,
        [warning.as_dict() for warning in result.warnings],
    )


def _initialize_backend_runtime() -> None:
    global _backend_runtime_initialized
    global backend_config_load_result, config, config_backups
    global core_registry, notification_service, operational_events
    global remote_commands, task_center

    if _backend_runtime_initialized:
        return
    with _backend_runtime_lock:
        if _backend_runtime_initialized:
            return

        next_load_result = _load_backend_startup_config()
        next_config = next_load_result.value
        next_core_registry = RemoteCoreRegistry(config=next_config)
        next_remote_commands = RemoteCommandAPI(next_core_registry)
        next_task_center = TaskCenter(commands=next_remote_commands, config=next_config)
        next_operational_events = OperationalEventStore(
            legacy_db_path=next_config.console.metrics_db,
            timeline_event_retention_days=next_config.console.timeline_event_retention_days,
        )
        next_notification_service = NotificationService(
            config=next_config,
            task_center=next_task_center,
            operational_events=next_operational_events,
        )
        next_config_backups = ConfigBackupStore(PROJECT_ROOT / "data" / "config_backups")

        next_task_center.set_operational_event_recorder(_record_event)
        next_notification_service.update_context(
            config=next_config,
            task_center=next_task_center,
            operational_events=next_operational_events,
            event_recorder=_record_event,
        )

        backend_config_load_result = next_load_result
        config = next_config
        core_registry = next_core_registry
        remote_commands = next_remote_commands
        task_center = next_task_center
        operational_events = next_operational_events
        notification_service = next_notification_service
        config_backups = next_config_backups
        _backend_runtime_initialized = True

    _record_backend_config_load_result(backend_config_load_result)


NODE_EVENT_LIMIT_MAX = 200
SIGNIFICANT_DETECTION_RESULTS = {"warned", "threshold_reboot", "reboot", "quit_success", "click"}
SIGNIFICANT_DETECTION_SKIPS = {"not_moved", "invalid_screenshot"}
STUCK_PREVIEW_DETECTION_TYPES = {"threshold_reboot": "stuck", "reboot": "stuck", "quit_success": "stop_success"}
STUCK_PREVIEW_OPERATIONAL_TYPES = {"scheduler_timeout_stop": "timeout", "scheduler_policy_stop": "policy_stop"}
STUCK_PREVIEW_EVENT_TYPES = ("stuck", "timeout", "stop_success", "policy_stop", "other")
NEARBY_DETECTION_EVENT_SECONDS = 180
STUCK_PREVIEW_PAGE_LIMIT_DEFAULT = 100
STUCK_PREVIEW_PAGE_LIMIT_MAX = 200
STUCK_PREVIEW_SOURCE_ORDER = {"operational": 0, "detection": 1}
TIMELINE_EVENT_KINDS = ("launch", "stop_success", "timeout_stop", "reboot", "other")
TIMELINE_EVENT_SOURCE_ORDER = {"operational": 0, "detection": 1}
TIMELINE_EVENT_CURSOR_VERSION = 3
TIMELINE_EVENT_PAGE_LIMIT_DEFAULT = 2000
TIMELINE_EVENT_PAGE_LIMIT_MAX = 5000
TIMELINE_EVENT_QUERY_CHUNK_SIZE = 256


def _node_events_limit(limit: int) -> int:
    return max(1, min(NODE_EVENT_LIMIT_MAX, int(limit)))


def _stuck_preview_page_limit(limit: int) -> int:
    return max(1, min(STUCK_PREVIEW_PAGE_LIMIT_MAX, int(limit)))


def _stuck_preview_node_key_from_event(event: dict[str, Any]) -> str:
    event_node_key = event.get("node_key")
    if event_node_key:
        return str(event_node_key)
    return node_key(str(event.get("core_id") or ""), int(event.get("node_id") or 0))


def _stuck_preview_node_ref(event: dict[str, Any]) -> tuple[str, int] | None:
    core_id = str(event.get("core_id") or "")
    if not core_id:
        return None
    try:
        node_id = int(event.get("node_id") or 0)
    except (TypeError, ValueError):
        return None
    if node_id <= 0:
        return None
    return core_id, node_id


def _stuck_preview_event_id(event: dict[str, Any]) -> int:
    return int(event.get("id") or 0)


def _payload_str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    return str(value)


def _payload_int(payload: dict[str, Any], key: str) -> int | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_event_plan_summary(payload: dict[str, Any]) -> str:
    plan = _payload_str(payload, "plan_name") or _payload_str(payload, "plan_id")
    mode = _payload_str(payload, "mode_id")
    cycle = _payload_int(payload, "cycle")
    parts = [item for item in (plan, mode, f"第 {cycle} 轮" if cycle is not None else None) if item]
    return " · ".join(parts)


def _detection_timeline_kind(result: str) -> str | None:
    if result in {"threshold_reboot", "reboot"}:
        return "reboot"
    if result == "quit_success":
        return "stop_success"
    return None


def _detection_screenshot_payload(event: dict[str, Any]) -> dict[str, Any]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    preview_publish = details.get("preview_publish") if isinstance(details.get("preview_publish"), dict) else {}
    captured_at = (
        preview_publish.get("captured_at")
        or details.get("captured_at")
        or event.get("created_at")
    )
    payload: dict[str, Any] = {
        "screenshot_name": event.get("screenshot_name"),
        "previous_screenshot_name": event.get("previous_screenshot_name"),
        "screenshot_captured_at": captured_at,
    }
    if "uploaded" in preview_publish:
        payload["preview_uploaded"] = bool(preview_publish.get("uploaded"))
    if preview_publish.get("error"):
        payload["preview_publish_error"] = preview_publish.get("error")
    return {key: value for key, value in payload.items() if value is not None}


def _detection_preview_target_times(event: dict[str, Any]) -> list[datetime]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    preview_publish = details.get("preview_publish") if isinstance(details.get("preview_publish"), dict) else {}
    values = [
        preview_publish.get("captured_at"),
        details.get("captured_at"),
        payload.get("screenshot_captured_at"),
        payload.get("image_captured_at"),
        payload.get("captured_at"),
        event.get("created_at"),
    ]
    times: list[datetime] = []
    for value in values:
        parsed = _parse_iso_datetime(value)
        if parsed is not None and parsed not in times:
            times.append(parsed)
    return times


def _nearest_preview_history_item(
    candidates: list[dict[str, Any]],
    target_times: list[datetime],
) -> dict[str, Any] | None:
    best_item: dict[str, Any] | None = None
    best_delta: float | None = None
    for target_time in target_times:
        for item in candidates:
            captured_at = _parse_iso_datetime(str(item.get("captured_at") or ""))
            if captured_at is None:
                continue
            delta = abs((captured_at - target_time).total_seconds())
            if delta > NEARBY_DETECTION_EVENT_SECONDS:
                continue
            if best_delta is None or delta < best_delta:
                best_delta = delta
                best_item = item
    return best_item


def _batch_event_preview_history_items(
    keyed_events: list[tuple[tuple[str, int], dict[str, Any]]],
) -> dict[tuple[str, int], dict[str, Any] | None]:
    refs: set[tuple[str, int]] = set()
    event_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    targets_by_key: dict[tuple[str, int], list[datetime]] = {}
    all_targets: list[datetime] = []
    for key, event in keyed_events:
        event_by_key[key] = event
        ref = _stuck_preview_node_ref(event)
        target_times = _detection_preview_target_times(event)
        if ref is None or not target_times:
            continue
        refs.add(ref)
        targets_by_key[key] = target_times
        all_targets.extend(target_times)
    if not refs or not all_targets:
        return {}
    start_at = min(all_targets) - timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS)
    end_at = max(all_targets) + timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS)
    try:
        grouped = core_registry.list_event_preview_history_for_nodes_between(refs, start_at, end_at)
    except Exception:
        return {}
    results: dict[tuple[str, int], dict[str, Any] | None] = {}
    for key, target_times in targets_by_key.items():
        event = event_by_key[key]
        ref = _stuck_preview_node_ref(event)
        if ref is None:
            continue
        results[key] = _nearest_preview_history_item(grouped.get(ref, []), target_times)
    return results


def _embedded_detection_run_context(event: dict[str, Any]) -> dict[str, Any]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    run_context = details.get("run_context") if isinstance(details.get("run_context"), dict) else {}
    return dict(run_context) if run_context else {}


def _group_events_by_node_key(events: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        grouped.setdefault(_stuck_preview_node_key_from_event(event), []).append(event)
    return grouped


def _select_nearby_run_context(event: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    event_time = _parse_iso_datetime(str(event.get("created_at") or ""))
    if event_time is None:
        return {}
    start_at = event_time - timedelta(seconds=60)
    end_at = event_time + timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS)
    for row in rows:
        row_time = _parse_iso_datetime(str(row.get("created_at") or ""))
        if row_time is None or row_time < start_at or row_time > end_at:
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if payload.get("cycle") is not None or payload.get("plan_id") or payload.get("mode_id"):
            return dict(payload)
    return {}


def _batch_detection_run_contexts(events: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    contexts: dict[int, dict[str, Any]] = {}
    missing_events: list[dict[str, Any]] = []
    for event in events:
        event_id = _stuck_preview_event_id(event)
        embedded = _embedded_detection_run_context(event)
        if embedded:
            contexts[event_id] = embedded
        else:
            missing_events.append(event)
    if not missing_events:
        return contexts
    event_times = [
        parsed
        for parsed in (_parse_iso_datetime(str(event.get("created_at") or "")) for event in missing_events)
        if parsed is not None
    ]
    node_keys = sorted({_stuck_preview_node_key_from_event(event) for event in missing_events if event.get("core_id") is not None})
    if not event_times or not node_keys:
        return contexts
    query_limit = max(1, len(missing_events) * 20)
    rows = operational_events.list(
        category="node",
        node_keys=node_keys,
        start_at=min(event_times) - timedelta(seconds=60),
        end_at=max(event_times) + timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS),
        limit=query_limit,
        max_limit=query_limit,
    )
    rows_by_node = _group_events_by_node_key(rows)
    for event in missing_events:
        contexts[_stuck_preview_event_id(event)] = _select_nearby_run_context(
            event,
            rows_by_node.get(_stuck_preview_node_key_from_event(event), []),
        )
    return contexts


def _stuck_detection_label(result: str) -> str:
    return {
        "threshold_reboot": "警告阈值重启",
        "reboot": "卡死重启",
        "quit_success": "正常停止",
    }.get(result, "卡死事件")


def _stuck_operational_label(kind: str, fallback: str) -> str:
    return {
        "timeout_stop": "超时停止",
        "stop_policy": "策略停止",
    }.get(kind, fallback or "节点事件")


def _stuck_preview_event_item(
    event: dict[str, Any],
    *,
    run_context: dict[str, Any],
    preview_item: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": f"detection:{event['id']}",
        "created_at": event["created_at"],
        "core_id": event["core_id"],
        "node_id": int(event["node_id"]),
        "node_key": event["node_key"],
        "result": event["result"],
        "event_type": STUCK_PREVIEW_DETECTION_TYPES.get(event["result"], "other"),
        "label": _stuck_detection_label(str(event.get("result") or "")),
        "matched_rule_id": event.get("matched_rule_id"),
        "matched_action": event.get("matched_action"),
        "screenshot_name": event.get("screenshot_name"),
        "previous_screenshot_name": event.get("previous_screenshot_name"),
        "image_id": preview_item.get("id") if preview_item else None,
        "image_captured_at": preview_item.get("captured_at") if preview_item else None,
        "image_captured_at_ms": preview_item.get("captured_at_ms") if preview_item else None,
        "image_size": preview_item.get("size") if preview_item else None,
        "execution_state": run_context.get("state"),
        "current_action": run_context.get("current_action"),
        "plan_id": run_context.get("plan_id"),
        "plan_name": run_context.get("plan_name"),
        "mode_id": run_context.get("mode_id"),
        "mode_name": run_context.get("mode_name"),
        "cycle": run_context.get("cycle"),
        "priority": run_context.get("priority"),
        "death_minutes": run_context.get("death_minutes"),
    }


def _stuck_preview_operational_item(
    event: dict[str, Any],
    detection_events_for_node: list[dict[str, Any]],
    *,
    preview_item: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if event.get("core_id") is None or event.get("node_id") is None:
        return None
    normalized = _normalize_operational_node_event(event, detection_events_for_node)
    payload = dict(normalized.get("payload") if isinstance(normalized.get("payload"), dict) else {})
    kind = str(normalized.get("kind") or event.get("action") or "")
    return {
        "id": normalized["id"],
        "created_at": normalized["created_at"],
        "core_id": str(event["core_id"]),
        "node_id": int(event["node_id"]),
        "node_key": str(event.get("node_key") or node_key(str(event["core_id"]), int(event["node_id"]))),
        "result": kind,
        "event_type": STUCK_PREVIEW_OPERATIONAL_TYPES.get(event["action"], "other"),
        "label": _stuck_operational_label(kind, str(normalized.get("label") or "")),
        "matched_rule_id": None,
        "matched_action": None,
        "screenshot_name": payload.get("screenshot_name"),
        "previous_screenshot_name": payload.get("previous_screenshot_name"),
        "image_id": preview_item.get("id") if preview_item else None,
        "image_captured_at": preview_item.get("captured_at") if preview_item else None,
        "image_captured_at_ms": preview_item.get("captured_at_ms") if preview_item else None,
        "image_size": preview_item.get("size") if preview_item else None,
        "execution_state": payload.get("state"),
        "current_action": payload.get("current_action"),
        "plan_id": payload.get("plan_id"),
        "plan_name": payload.get("plan_name"),
        "mode_id": payload.get("mode_id"),
        "mode_name": payload.get("mode_name"),
        "cycle": payload.get("cycle"),
        "priority": payload.get("priority"),
        "death_minutes": payload.get("death_minutes"),
    }


def _parse_dashboard_day(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"invalid {field_name}") from error


def _stuck_preview_decode_cursor(cursor: str | None) -> dict[str, Any] | None:
    if not cursor:
        return None
    try:
        raw = cursor.encode("ascii")
        raw += b"=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("cursor payload must be an object")
        source = str(payload.get("source") or "")
        if source not in STUCK_PREVIEW_SOURCE_ORDER:
            raise ValueError("invalid cursor source")
        created_at = str(payload.get("created_at") or "")
        if _parse_iso_datetime(created_at) is None:
            raise ValueError("invalid cursor created_at")
        event_id = int(payload.get("id"))
    except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="invalid cursor") from error
    return {"created_at": created_at, "source": source, "id": event_id}


def _stuck_preview_encode_cursor(source: str, event: dict[str, Any]) -> str:
    payload = {
        "created_at": str(event.get("created_at") or ""),
        "source": source,
        "id": _stuck_preview_event_id(event),
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(data).decode("ascii")


def _stuck_preview_cursor_filter(source: str, cursor: dict[str, Any] | None) -> dict[str, Any]:
    if cursor is None:
        return {}
    source_rank = STUCK_PREVIEW_SOURCE_ORDER[source]
    cursor_rank = STUCK_PREVIEW_SOURCE_ORDER[str(cursor["source"])]
    if source_rank == cursor_rank:
        return {"before": str(cursor["created_at"]), "before_id": int(cursor["id"])}
    if source_rank < cursor_rank:
        return {"before": str(cursor["created_at"]), "include_equal_created_at": True}
    return {"before": str(cursor["created_at"])}


def _stuck_preview_sort_key(source: str, event: dict[str, Any]) -> tuple[datetime, int, int]:
    created_at = _parse_iso_datetime(str(event.get("created_at") or "")) or datetime.min
    return created_at, STUCK_PREVIEW_SOURCE_ORDER[source], _stuck_preview_event_id(event)


def _operational_detection_events_by_node(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    if not rows:
        return {}
    event_times = [
        parsed
        for parsed in (_parse_iso_datetime(str(row.get("created_at") or "")) for row in rows)
        if parsed is not None
    ]
    node_keys = sorted({_stuck_preview_node_key_from_event(row) for row in rows if row.get("core_id") is not None})
    if not event_times or not node_keys:
        return {}
    query_limit = max(1, len(rows) * 20)
    detection_rows = task_center.metrics.list_detection_events_between(
        min(event_times) - timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS),
        max(event_times) + timedelta(microseconds=1),
        results=STUCK_PREVIEW_DETECTION_TYPES,
        node_keys=node_keys,
        limit=query_limit,
    )
    return _group_events_by_node_key(detection_rows)


def _stuck_preview_grouped_nodes(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for item in items:
        node_key_value = str(item.get("node_key") or node_key(str(item.get("core_id") or ""), int(item.get("node_id") or 0)))
        node_config = task_center.node_configs.get(node_key_value)
        group = grouped.setdefault(
            node_key_value,
            {
                "core_id": item["core_id"],
                "node_id": item["node_id"],
                "node_key": node_key_value,
                "name": node_config.name if node_config else str(item["node_id"]),
                "event_count": 0,
                "preview_count": 0,
                "events": [],
            },
        )
        group["event_count"] += 1
        if item.get("image_id"):
            group["preview_count"] += 1
        group["events"].append(item)
    node_order = {key: index for index, key in enumerate(task_center.indexes)}
    nodes = sorted(
        grouped.values(),
        key=lambda item: (
            node_order.get(str(item["node_key"]), len(node_order)),
            str(item["core_id"]),
            int(item["node_id"]),
        ),
    )
    for group in nodes:
        group["events"].sort(key=lambda item: str(item["created_at"]), reverse=True)
    return nodes


def _stuck_preview_range_response_base(
    start_date: date,
    end_date: date,
    *,
    total_events: int,
    preview_count: int,
    node_count: int,
    summary_only: bool,
    nodes: list[dict[str, Any]],
    limit: int,
    cursor: str | None,
    has_more: bool,
    next_cursor: str | None,
) -> dict[str, Any]:
    return {
        "day": start_date.isoformat(),
        "start_day": start_date.isoformat(),
        "end_day": end_date.isoformat(),
        "total_events": total_events,
        "preview_count": preview_count,
        "node_count": node_count,
        "summary_only": summary_only,
        "limit": limit,
        "cursor": cursor,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "nodes": nodes,
    }


def _stuck_preview_dashboard_response(
    day: str | None = None,
    start_day: str | None = None,
    end_day: str | None = None,
    summary: bool = False,
    limit: int = STUCK_PREVIEW_PAGE_LIMIT_DEFAULT,
    cursor: str | None = None,
    event_types: str | None = None,
    node_key: str | None = None,
) -> dict[str, Any]:
    if start_day or end_day:
        start_day_text = start_day or day or date.today().isoformat()
        end_day_text = end_day or start_day_text
    else:
        start_day_text = day or date.today().isoformat()
        end_day_text = start_day_text
    start_date = _parse_dashboard_day(start_day_text, "start_day")
    end_date = _parse_dashboard_day(end_day_text, "end_day")
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="start_day must be before end_day")
    start_at = datetime.fromisoformat(start_date.isoformat())
    end_at = datetime.combine(end_date, datetime.max.time())
    page_limit = _stuck_preview_page_limit(limit)
    decoded_cursor = _stuck_preview_decode_cursor(cursor)
    requested_types = {part.strip() for part in event_types.split(",")} if event_types and event_types.strip() else set(STUCK_PREVIEW_EVENT_TYPES)
    if requested_types.difference(STUCK_PREVIEW_EVENT_TYPES):
        raise HTTPException(status_code=422, detail="invalid event_types")
    configured_node_keys = list(task_center.nodes)
    operational_range = {"category": "node", "start_at": start_at, "end_at": end_at}
    if summary:
        detection_total = task_center.metrics.count_detection_events_for_range(
            start_date, end_date, results=STUCK_PREVIEW_DETECTION_TYPES,
        )
        operational_total = operational_events.count(
            **operational_range, actions=STUCK_PREVIEW_OPERATIONAL_TYPES, node_keys=configured_node_keys,
        ) if configured_node_keys else 0
        summary_node_keys = {
            _stuck_preview_node_key_from_event(ref)
            for ref in task_center.metrics.list_detection_event_node_refs_for_range(
                start_date,
                end_date,
                results=STUCK_PREVIEW_DETECTION_TYPES,
            )
        }
        if configured_node_keys:
            for ref in operational_events.list_node_refs(
                **operational_range,
                actions=STUCK_PREVIEW_OPERATIONAL_TYPES,
                node_keys=configured_node_keys,
            ):
                ref_node_key = _stuck_preview_node_key_from_event(ref)
                if ref_node_key in task_center.nodes:
                    summary_node_keys.add(ref_node_key)
        return _stuck_preview_range_response_base(
            start_date,
            end_date,
            total_events=detection_total + operational_total,
            preview_count=0,
            node_count=len(summary_node_keys),
            summary_only=True,
            nodes=[],
            limit=page_limit,
            cursor=cursor,
            has_more=False,
            next_cursor=None,
        )
    results = [result for result, kind in STUCK_PREVIEW_DETECTION_TYPES.items() if kind in requested_types]
    actions = [action for action, kind in STUCK_PREVIEW_OPERATIONAL_TYPES.items() if kind in requested_types]
    detection_node_keys = [node_key] if node_key else None
    operational_node_keys = [key for key in configured_node_keys if not node_key or key == node_key]
    stats: dict[str, Any] = {}
    if decoded_cursor is None:
        detection_counts = task_center.metrics.count_detection_events_by_node_and_result(
            start_date, end_date, results=STUCK_PREVIEW_DETECTION_TYPES,
        )
        operational_counts = operational_events.count_by_node_and_action(
            **operational_range, actions=STUCK_PREVIEW_OPERATIONAL_TYPES, node_keys=configured_node_keys,
        ) if configured_node_keys else []
        node_counts: dict[str, int] = {}
        event_type_counts = dict.fromkeys(STUCK_PREVIEW_EVENT_TYPES, 0)
        for row, kind in (
            [(row, STUCK_PREVIEW_DETECTION_TYPES[row["result"]]) for row in detection_counts]
            + [(row, STUCK_PREVIEW_OPERATIONAL_TYPES[row["action"]]) for row in operational_counts]
        ):
            key = row["node_key"]
            count = row["count"]
            node_counts[key] = node_counts.get(key, 0) + count
            if not node_key or key == node_key:
                event_type_counts[kind] += count
        node_order = {key: index for index, key in enumerate(task_center.indexes)}
        stats["available_nodes"] = [
            {
                "node_key": key,
                "name": task_center.node_configs[key].name if key in task_center.node_configs else key.rsplit(":", 1)[-1],
                "event_count": node_counts[key],
            }
            for key in sorted(node_counts, key=lambda key: (node_order.get(key, len(node_order)), key))
        ]
        stats["event_type_counts"] = event_type_counts
        total_events = sum(event_type_counts[kind] for kind in requested_types)
    else:
        total_events = task_center.metrics.count_detection_events_for_range(
            start_date, end_date, results=results, node_keys=detection_node_keys,
        ) if results else 0
        if actions and operational_node_keys:
            total_events += operational_events.count(
                **operational_range, actions=actions, node_keys=operational_node_keys,
            )
    detection_events = task_center.metrics.list_detection_events_for_range(
        start_date,
        end_date,
        results=results,
        node_keys=detection_node_keys,
        limit=page_limit + 1,
        **_stuck_preview_cursor_filter("detection", decoded_cursor),
    ) if results else []
    operational_rows: list[dict[str, Any]] = []
    if actions and operational_node_keys:
        operational_rows = operational_events.list(
            **operational_range,
            actions=actions,
            node_keys=operational_node_keys,
            limit=page_limit + 1,
            max_limit=page_limit + 1,
            **_stuck_preview_cursor_filter("operational", decoded_cursor),
        )
    candidates = [
        ("detection", event)
        for event in detection_events
    ] + [
        ("operational", event)
        for event in operational_rows
    ]
    candidates.sort(key=lambda item: _stuck_preview_sort_key(item[0], item[1]), reverse=True)
    page_candidates = candidates[:page_limit]
    has_more = len(candidates) > page_limit
    next_cursor = _stuck_preview_encode_cursor(page_candidates[-1][0], page_candidates[-1][1]) if has_more and page_candidates else None
    page_detection_events = [event for source, event in page_candidates if source == "detection"]
    page_operational_rows = [event for source, event in page_candidates if source == "operational"]
    detection_contexts = _batch_detection_run_contexts(page_detection_events)
    operational_detection_events = _operational_detection_events_by_node(page_operational_rows)
    preview_sources: list[tuple[tuple[str, int], dict[str, Any]]] = []
    for event in page_detection_events:
        preview_sources.append((("detection", _stuck_preview_event_id(event)), event))
    for event in page_operational_rows:
        event_node_key = _stuck_preview_node_key_from_event(event)
        normalized = _normalize_operational_node_event(event, operational_detection_events.get(event_node_key, []))
        payload = dict(normalized.get("payload") if isinstance(normalized.get("payload"), dict) else {})
        preview_sources.append((("operational", _stuck_preview_event_id(event)), {**event, "payload": payload}))
    preview_items = _batch_event_preview_history_items(preview_sources)
    items: list[dict[str, Any]] = []
    for source, event in page_candidates:
        key = (source, _stuck_preview_event_id(event))
        if source == "detection":
            items.append(
                _stuck_preview_event_item(
                    event,
                    run_context=detection_contexts.get(_stuck_preview_event_id(event), {}),
                    preview_item=preview_items.get(key),
                )
            )
            continue
        event_node_key = _stuck_preview_node_key_from_event(event)
        item = _stuck_preview_operational_item(
            event,
            operational_detection_events.get(event_node_key, []),
            preview_item=preview_items.get(key),
        )
        if item is not None:
            items.append(item)
    nodes = _stuck_preview_grouped_nodes(items)
    response = _stuck_preview_range_response_base(
        start_date,
        end_date,
        total_events=total_events,
        preview_count=sum(group["preview_count"] for group in nodes),
        node_count=len(nodes),
        summary_only=False,
        nodes=nodes,
        limit=page_limit,
        cursor=cursor,
        has_more=has_more,
        next_cursor=next_cursor,
    )
    return {**response, **stats}


def _nearby_detection_screenshot_payload(
    created_at: str,
    timeline_kind: str | None,
    detection_events_for_node: list[dict[str, Any]],
) -> dict[str, Any]:
    if not timeline_kind:
        return {}
    event_time = _parse_iso_datetime(created_at)
    if event_time is None:
        return {}
    for event in detection_events_for_node:
        if _detection_timeline_kind(str(event.get("result") or "")) != timeline_kind:
            continue
        other_time = _parse_iso_datetime(str(event.get("created_at") or ""))
        if other_time is None:
            continue
        delta = (event_time - other_time).total_seconds()
        if 0 <= delta <= NEARBY_DETECTION_EVENT_SECONDS:
            return _detection_screenshot_payload(event)
    return {}


def _normalize_operational_node_event(
    event: dict[str, Any],
    detection_events_for_node: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    action = str(event.get("action") or "")
    payload = dict(event.get("payload") if isinstance(event.get("payload"), dict) else {})
    source = _payload_str(payload, "source") or ("scheduler" if action.startswith("scheduler_") else "manual")
    severity = str(event.get("severity") or "info")
    kind = action
    label = action
    timeline_kind: str | None = None

    if action in {"launch", "scheduler_launch", "scheduler_relaunch"}:
        kind = "launch"
        label = "启动"
        timeline_kind = "launch"
    elif action in {"quit", "scheduler_stop_success"}:
        kind = "stop_success"
        label = "停止"
        timeline_kind = "stop_success"
    elif action in {"scheduler_timeout_stop"}:
        kind = "timeout_stop"
        label = "超时"
        timeline_kind = "timeout_stop"
    elif action in {"scheduler_policy_stop", "scheduler_patch_stop", "scheduler_unexpected_running_quit"}:
        kind = "stop_policy"
        label = "停止"
        timeline_kind = "timeout_stop"
    elif action in {"reboot", "scheduler_reboot"}:
        kind = "reboot"
        label = "重启"
        timeline_kind = "reboot"
    elif action in {"scheduler_click"}:
        kind = "click"
        label = "点击"
    elif action in {"scheduler_active_task", "scheduler_active_task_succeeded"}:
        kind = "active_task"
        label = "主动任务"
    elif action in {"scheduler_active_task_failed"}:
        kind = "active_task_failed"
        label = "主动任务失败"
        severity = "warning"
    elif action.endswith("_failed"):
        kind = "error"
        label = "失败"
        severity = "warning"

    summary = _node_event_plan_summary(payload)
    message = str(event.get("message") or "")
    if summary and summary not in message:
        message = f"{message} · {summary}"
    screenshot_payload = _nearby_detection_screenshot_payload(
        str(event.get("created_at") or ""),
        timeline_kind,
        detection_events_for_node or [],
    )
    if screenshot_payload:
        payload.update(screenshot_payload)
    return {
        "id": f"operational:{event['id']}",
        "created_at": event["created_at"],
        "source": source,
        "kind": kind,
        "severity": severity,
        "label": label,
        "message": message,
        "timeline_kind": timeline_kind,
        "payload": payload,
    }


def _is_significant_detection_event(event: dict[str, Any]) -> bool:
    result = str(event.get("result") or "")
    skipped_reason = event.get("skipped_reason")
    if result in SIGNIFICANT_DETECTION_RESULTS:
        return True
    if skipped_reason in SIGNIFICANT_DETECTION_SKIPS:
        return True
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    status = str(details.get("inspection_status") or "")
    return "error" in status.lower()


def _normalize_detection_node_event(event: dict[str, Any], operational_events_for_node: list[dict[str, Any]]) -> dict[str, Any]:
    result = str(event.get("result") or "")
    matched_rule_id = event.get("matched_rule_id")
    matched_action = event.get("matched_action")
    payload = {
        "source": "detection",
        "result": result,
        "matched_rule_id": matched_rule_id,
        "matched_action": matched_action,
        "screenshot_name": event.get("screenshot_name"),
        "previous_screenshot_name": event.get("previous_screenshot_name"),
        "warning_before": event.get("warning_before"),
        "warning_after": event.get("warning_after"),
        "need_quit": event.get("need_quit"),
        "need_reboot": event.get("need_reboot"),
        "need_click": event.get("need_click"),
        "skipped_reason": event.get("skipped_reason"),
    }
    payload.update(_detection_screenshot_payload(event))
    kind = {
        "threshold_reboot": "detection_reboot",
        "reboot": "detection_reboot",
        "quit_success": "detection_quit_success",
        "warned": "detection_warned",
        "click": "detection_click",
        "skipped": "detection_error",
    }.get(result, f"detection_{result}")
    label = {
        "warned": "警告",
        "threshold_reboot": "重启",
        "reboot": "重启",
        "quit_success": "停止",
        "click": "点击",
        "skipped": "检测失败",
    }.get(result, "检测")
    severity = "warning" if result in {"warned", "threshold_reboot", "reboot", "skipped"} else "info"
    timeline_kind = _detection_timeline_kind(result)
    if timeline_kind and _has_nearby_operational_timeline_event(event["created_at"], timeline_kind, operational_events_for_node):
        timeline_kind = None
    rule_text = f"规则 {matched_rule_id}" if matched_rule_id else "未命中具体规则"
    action_text = f"动作 {matched_action}" if matched_action else "无动作"
    message = f"卡死检测：{label} · {rule_text} · {action_text}"
    if event.get("skipped_reason"):
        message = f"卡死检测：{label} · {event['skipped_reason']}"
    return {
        "id": f"detection:{event['id']}",
        "created_at": event["created_at"],
        "source": "detection",
        "kind": kind,
        "severity": severity,
        "label": label,
        "message": message,
        "timeline_kind": timeline_kind,
        "payload": payload,
    }


def _has_nearby_operational_timeline_event(created_at: str, timeline_kind: str, operational_events_for_node: list[dict[str, Any]]) -> bool:
    event_time = _parse_iso_datetime(created_at)
    if event_time is None:
        return False
    for event in operational_events_for_node:
        normalized = _normalize_operational_node_event(event)
        if normalized.get("timeline_kind") != timeline_kind:
            continue
        other_time = _parse_iso_datetime(str(event.get("created_at") or ""))
        if other_time is None:
            continue
        delta = (other_time - event_time).total_seconds()
        if 0 <= delta <= NEARBY_DETECTION_EVENT_SECONDS:
            return True
    return False


def _event_created_at_values(events: list[dict[str, Any]]) -> list[str]:
    return [str(event.get("created_at") or "") for event in events if event.get("created_at")]


def _next_before_from_events(events: list[dict[str, Any]]) -> str | None:
    values = _event_created_at_values(events)
    return min(values) if values else None


def _node_events_response(core_id: str, node_id: int, limit: int, before: datetime | None = None) -> dict[str, Any]:
    bounded_limit = _node_events_limit(limit)
    probe_limit = bounded_limit + 1
    key = node_key(core_id, node_id)
    operational_probe = operational_events.list(
        core_id=core_id,
        node_id=node_id,
        limit=probe_limit,
        before=before,
        max_limit=probe_limit,
    )
    detection_probe = task_center.metrics.list_detection_events(key, limit=probe_limit, before=before)
    operational = operational_probe[:bounded_limit]
    detection = detection_probe[:bounded_limit]
    events = [_normalize_operational_node_event(event, detection) for event in operational]
    events.extend(
        _normalize_detection_node_event(event, operational)
        for event in detection
        if _is_significant_detection_event(event)
    )
    events.sort(key=lambda item: str(item["created_at"]), reverse=True)
    page_events = events[:bounded_limit]
    raw_has_more = len(operational_probe) > bounded_limit or len(detection_probe) > bounded_limit
    next_before = _next_before_from_events(page_events) or _next_before_from_events(operational + detection)
    return {
        "core_id": core_id,
        "node_id": int(node_id),
        "node_key": key,
        "limit": bounded_limit,
        "before": before.isoformat() if before else None,
        "has_more": raw_has_more or len(events) > bounded_limit,
        "next_before": next_before,
        "events": page_events,
    }


def _timeline_event_storage_ref(event: dict[str, Any]) -> tuple[str, int]:
    source, separator, event_id = str(event.get("id") or "").partition(":")
    if separator != ":" or source not in TIMELINE_EVENT_SOURCE_ORDER:
        raise ValueError("invalid normalized timeline event id")
    return source, int(event_id)


def _timeline_event_sort_key(event: dict[str, Any]) -> tuple[datetime, int, int]:
    created_at = _parse_iso_datetime(str(event.get("created_at") or ""))
    if created_at is None:
        raise ValueError("invalid normalized timeline event time")
    source, event_id = _timeline_event_storage_ref(event)
    return created_at, TIMELINE_EVENT_SOURCE_ORDER[source], event_id


def _timeline_event_group(event: dict[str, Any]) -> str | None:
    timeline_kind = event.get("timeline_kind")
    if not timeline_kind:
        return None
    kind = str(timeline_kind)
    return kind if kind in TIMELINE_EVENT_KINDS[:-1] else "other"


def _safe_local_timestamp_ms(value: datetime) -> int:
    if value.tzinfo is not None:
        return int(value.timestamp() * 1000)
    try:
        return int(value.timestamp() * 1000)
    except (OSError, OverflowError, ValueError):
        local_tz = datetime.now().astimezone().tzinfo
        return int(value.replace(tzinfo=local_tz).timestamp() * 1000)


def _timeline_event_time_ms(event: dict[str, Any]) -> int:
    return _safe_local_timestamp_ms(_timeline_event_sort_key(event)[0])


@dataclass
class _PendingTimelineDetection:
    row: dict[str, Any]
    event: dict[str, Any]
    created_at: datetime
    timeline_kind: str
    suppressed: bool = False


def _iter_operational_timeline_rows(
    core_id: str,
    node_id: int,
    *,
    start_at: datetime,
    end_at: datetime,
    max_id: int | None,
) -> Iterator[dict[str, Any]]:
    after_created_at: str | None = None
    after_id: int | None = None
    while True:
        rows = operational_events.list_timeline_events(
            core_id=core_id,
            node_id=node_id,
            start_at=start_at,
            end_at=end_at,
            max_id=max_id,
            after_created_at=after_created_at,
            after_id=after_id,
            limit=TIMELINE_EVENT_QUERY_CHUNK_SIZE,
        )
        if not rows:
            return
        for row in rows:
            yield row
        last = rows[-1]
        after_created_at = str(last.get("created_at") or "")
        after_id = int(last["id"])
        if len(rows) < TIMELINE_EVENT_QUERY_CHUNK_SIZE:
            return


def _iter_detection_timeline_rows(
    node_key_value: str,
    *,
    start_at: datetime,
    end_at: datetime,
    max_id: int | None,
) -> Iterator[dict[str, Any]]:
    after_created_at: str | None = None
    after_id: int | None = None
    while True:
        rows = task_center.metrics.list_timeline_detection_events(
            node_key_value,
            start_at=start_at,
            end_at=end_at,
            max_id=max_id,
            after_created_at=after_created_at,
            after_id=after_id,
            limit=TIMELINE_EVENT_QUERY_CHUNK_SIZE,
        )
        if not rows:
            return
        for row in rows:
            yield row
        last = rows[-1]
        after_created_at = str(last.get("created_at") or "")
        after_id = int(last["id"])
        if len(rows) < TIMELINE_EVENT_QUERY_CHUNK_SIZE:
            return


def _next_valid_timeline_row(
    rows: Iterator[dict[str, Any]],
) -> tuple[datetime, int, dict[str, Any]] | None:
    for row in rows:
        created_at = _parse_iso_datetime(str(row.get("created_at") or ""))
        if created_at is not None:
            return created_at, int(row["id"]), row
    return None


def _merge_timeline_rows(
    operational_rows: Iterator[dict[str, Any]],
    detection_rows: Iterator[dict[str, Any]],
) -> Iterator[tuple[str, datetime, dict[str, Any]]]:
    operational = _next_valid_timeline_row(operational_rows)
    detection = _next_valid_timeline_row(detection_rows)
    while operational is not None or detection is not None:
        if detection is None:
            use_operational = True
        elif operational is None:
            use_operational = False
        else:
            operational_key = (operational[0], TIMELINE_EVENT_SOURCE_ORDER["operational"], operational[1])
            detection_key = (detection[0], TIMELINE_EVENT_SOURCE_ORDER["detection"], detection[1])
            use_operational = operational_key <= detection_key
        if use_operational:
            assert operational is not None
            created_at, _event_id, row = operational
            yield "operational", created_at, row
            operational = _next_valid_timeline_row(operational_rows)
        else:
            assert detection is not None
            created_at, _event_id, row = detection
            yield "detection", created_at, row
            detection = _next_valid_timeline_row(detection_rows)


def _iter_timeline_events_for_node(
    core_id: str,
    node_id: int,
    *,
    start_at: datetime,
    end_at: datetime,
    operational_max_id: int | None,
    detection_max_id: int | None,
) -> Iterator[dict[str, Any]]:
    key = node_key(core_id, node_id)
    operational_rows = _iter_operational_timeline_rows(
        core_id,
        node_id,
        start_at=start_at,
        end_at=end_at + timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS),
        max_id=operational_max_id,
    )
    detection_rows = _iter_detection_timeline_rows(
        key,
        start_at=start_at - timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS),
        end_at=end_at,
        max_id=detection_max_id,
    )
    merged_rows = _merge_timeline_rows(operational_rows, detection_rows)

    # Hold detections for 180 seconds so a later operational event can absorb and suppress them.
    pending_detections: deque[_PendingTimelineDetection] = deque()
    recent_by_kind: dict[str, deque[_PendingTimelineDetection]] = {}
    unmatched_by_kind: dict[str, deque[_PendingTimelineDetection]] = {}
    ready: list[tuple[tuple[datetime, int, int], int, dict[str, Any]]] = []
    ready_sequence = 0

    def push_ready(event: dict[str, Any]) -> None:
        nonlocal ready_sequence
        event_time = _timeline_event_sort_key(event)[0]
        if not start_at <= event_time <= end_at:
            return
        ready_sequence += 1
        heapq.heappush(ready, (_timeline_event_sort_key(event), ready_sequence, event))

    def finalize_detection(item: _PendingTimelineDetection) -> None:
        recent = recent_by_kind[item.timeline_kind]
        if not recent or recent[0] is not item:  # pragma: no cover - internal ordering invariant
            raise RuntimeError("timeline detection ordering is inconsistent")
        recent.popleft()
        if not recent:
            recent_by_kind.pop(item.timeline_kind, None)
        if item.suppressed:
            return
        unmatched = unmatched_by_kind[item.timeline_kind]
        if not unmatched or unmatched[0] is not item:  # pragma: no cover - internal ordering invariant
            raise RuntimeError("timeline unmatched detection ordering is inconsistent")
        unmatched.popleft()
        if not unmatched:
            unmatched_by_kind.pop(item.timeline_kind, None)
        push_ready(item.event)

    def finalize_before(cutoff: datetime, *, inclusive: bool) -> None:
        while pending_detections:
            created_at = pending_detections[0].created_at
            if created_at > cutoff or (created_at == cutoff and not inclusive):
                return
            finalize_detection(pending_detections.popleft())

    def drain_ready(cutoff: datetime | None, *, inclusive: bool = True) -> Iterator[dict[str, Any]]:
        while ready:
            created_at = ready[0][0][0]
            if cutoff is not None and (created_at > cutoff or (created_at == cutoff and not inclusive)):
                return
            yield heapq.heappop(ready)[2]

    group_time: datetime | None = None
    group_rows: list[tuple[str, dict[str, Any]]] = []

    def process_group(created_at: datetime, rows: list[tuple[str, dict[str, Any]]]) -> Iterator[dict[str, Any]]:
        cutoff = created_at - timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS)
        finalize_before(cutoff, inclusive=False)
        yield from drain_ready(cutoff, inclusive=False)

        for source, row in rows:
            if source != "detection":
                continue
            event = _normalize_detection_node_event(row, [])
            timeline_kind = _timeline_event_group(event)
            if timeline_kind is None:
                continue
            item = _PendingTimelineDetection(
                row=row,
                event=event,
                created_at=created_at,
                timeline_kind=timeline_kind,
            )
            pending_detections.append(item)
            recent_by_kind.setdefault(timeline_kind, deque()).append(item)
            unmatched_by_kind.setdefault(timeline_kind, deque()).append(item)

        for source, row in rows:
            if source != "operational":
                continue
            event = _normalize_operational_node_event(row)
            timeline_kind = _timeline_event_group(event)
            if timeline_kind is None:
                continue
            recent = recent_by_kind.get(timeline_kind)
            if recent:
                event = _normalize_operational_node_event(row, [recent[-1].row])
            unmatched = unmatched_by_kind.get(timeline_kind)
            if unmatched:
                while unmatched:
                    item = unmatched.popleft()
                    item.suppressed = True
                unmatched_by_kind.pop(timeline_kind, None)
            push_ready(event)

        finalize_before(cutoff, inclusive=True)
        yield from drain_ready(cutoff, inclusive=True)

    for source, created_at, row in merged_rows:
        if group_time is None:
            group_time = created_at
        if created_at != group_time:
            yield from process_group(group_time, group_rows)
            group_rows = []
            group_time = created_at
        group_rows.append((source, row))
    if group_time is not None:
        yield from process_group(group_time, group_rows)
    while pending_detections:
        finalize_detection(pending_detections.popleft())
    yield from drain_ready(None)


def _timeline_events_for_node(
    core_id: str,
    node_id: int,
    *,
    start_at: datetime,
    end_at: datetime,
    operational_max_id: int | None = None,
    detection_max_id: int | None = None,
) -> list[dict[str, Any]]:
    return list(
        _iter_timeline_events_for_node(
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at,
            operational_max_id=operational_max_id,
            detection_max_id=detection_max_id,
        )
    )


def _iter_numbered_timeline_events(
    core_id: str,
    node_id: int,
    *,
    start_at: datetime,
    end_at: datetime,
    snapshot: dict[str, int],
    cursor_key: tuple[datetime, int, int] | None = None,
) -> Iterator[dict[str, Any]]:
    scan_start = (cursor_key[0] if cursor_key else start_at).replace(hour=0, minute=0, second=0, microsecond=0)
    day = None
    counts: dict[str, int] = {}
    for event in _iter_timeline_events_for_node(core_id, node_id, start_at=scan_start, end_at=end_at, **snapshot):
        key = _timeline_event_sort_key(event)
        event_day = key[0].date()
        if event_day != day:
            day = event_day
            counts.clear()
        group = _timeline_event_group(event)
        if group is not None:
            counts[group] = counts.get(group, 0) + 1
            event["daily_occurrence_index"] = counts[group]
        if key[0] >= start_at and (cursor_key is None or key > cursor_key):
            yield event


def _timeline_event_metadata(core_id: str, node_id: int) -> dict[str, Any]:
    key = node_key(core_id, node_id)
    operational = operational_events.timeline_event_metadata(core_id=core_id, node_id=node_id)
    detection = task_center.metrics.timeline_detection_event_metadata(key)
    start_values = [
        parsed
        for value in (operational.get("start_at"), detection.get("start_at"))
        if (parsed := _parse_iso_datetime(value)) is not None
    ]
    end_values = [
        parsed
        for value in (operational.get("end_at"), detection.get("end_at"))
        if (parsed := _parse_iso_datetime(value)) is not None
    ]
    history_start = min(start_values) if start_values else None
    history_end = max(end_values) if end_values else None
    operational_start = _parse_iso_datetime(operational.get("start_at"))
    detection_start = _parse_iso_datetime(detection.get("start_at"))
    if detection_start is not None and (operational_start is None or detection_start < operational_start):
        boundary_events = _timeline_events_for_node(
            core_id,
            node_id,
            start_at=detection_start,
            end_at=detection_start + timedelta(seconds=NEARBY_DETECTION_EVENT_SECONDS),
        )
        if boundary_events:
            history_start = min(_timeline_event_sort_key(event)[0] for event in boundary_events)
    return {
        "history_start_ms": _safe_local_timestamp_ms(history_start) if history_start is not None else None,
        "history_end_ms": _safe_local_timestamp_ms(history_end) if history_end is not None else None,
        "version": {
            "operational": operational,
            "detection": detection,
        },
    }


def _timeline_datetime_from_ms(value: int, field_name: str) -> datetime:
    try:
        return datetime.fromtimestamp(int(value) / 1000)
    except (OverflowError, OSError, ValueError) as error:
        raise HTTPException(status_code=422, detail=f"invalid {field_name}") from error


def _validate_timeline_window(start_ms: int, end_ms: int) -> tuple[datetime, datetime]:
    start_at = _timeline_datetime_from_ms(start_ms, "start_ms")
    end_at = (
        _timeline_datetime_from_ms(end_ms, "end_ms")
        + timedelta(milliseconds=1)
        - timedelta(microseconds=1)
    )
    if int(end_ms) <= int(start_ms):
        raise HTTPException(status_code=422, detail="end_ms must be greater than start_ms")
    return start_at, end_at


def _timeline_counts(events: list[dict[str, Any]]) -> dict[str, int]:
    counts = {kind: 0 for kind in TIMELINE_EVENT_KINDS}
    for event in events:
        kind = _timeline_event_group(event)
        if kind is not None:
            counts[kind] += 1
    return counts


def _timeline_revision(
    events: list[dict[str, Any]],
    *,
    start_ms: int,
    end_ms: int,
    global_version: dict[str, Any],
    bucket_count: int | None = None,
) -> str:
    source = {
        "version": TIMELINE_EVENT_CURSOR_VERSION,
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "bucket_count": bucket_count,
        "global_version": global_version,
        "events": [
            [event.get("id"), event.get("created_at"), event.get("timeline_kind"), event.get("daily_occurrence_index")]
            for event in events
        ],
    }
    encoded = json.dumps(source, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def _timeline_page_snapshot(core_id: str, node_id: int) -> dict[str, int]:
    operational = operational_events.timeline_event_metadata(core_id=core_id, node_id=node_id)
    detection = task_center.metrics.timeline_detection_event_metadata(node_key(core_id, node_id))
    return {
        "operational_max_id": max(0, int(operational.get("max_id") or 0)),
        "detection_max_id": max(0, int(detection.get("max_id") or 0)),
    }


def _timeline_page_revision(
    *,
    core_id: str,
    node_id: int,
    start_ms: int,
    end_ms: int,
    snapshot: dict[str, int],
    total_count: int,
) -> str:
    source = {
        "version": TIMELINE_EVENT_CURSOR_VERSION,
        "core_id": str(core_id),
        "node_id": int(node_id),
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "snapshot": snapshot,
        "total_count": max(0, int(total_count)),
    }
    encoded = json.dumps(source, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def _timeline_encode_cursor(
    *,
    core_id: str,
    node_id: int,
    start_ms: int,
    end_ms: int,
    revision: str,
    snapshot: dict[str, int],
    total_count: int,
    event: dict[str, Any],
) -> str:
    source, event_id = _timeline_event_storage_ref(event)
    payload = {
        "v": TIMELINE_EVENT_CURSOR_VERSION,
        "core_id": str(core_id),
        "node_id": int(node_id),
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "revision": str(revision),
        "snapshot": {
            "operational_max_id": int(snapshot["operational_max_id"]),
            "detection_max_id": int(snapshot["detection_max_id"]),
        },
        "total_count": max(0, int(total_count)),
        "created_at": str(event.get("created_at") or ""),
        "source": source,
        "id": event_id,
    }
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")


def _timeline_decode_cursor(
    cursor: str,
    *,
    core_id: str,
    node_id: int,
    start_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    try:
        raw = cursor.encode("ascii")
        raw += b"=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("cursor payload must be an object")
        if int(payload.get("v")) != TIMELINE_EVENT_CURSOR_VERSION:
            raise ValueError("cursor version mismatch")
        if str(payload.get("core_id")) != str(core_id) or int(payload.get("node_id")) != int(node_id):
            raise ValueError("cursor node mismatch")
        if int(payload.get("start_ms")) != int(start_ms) or int(payload.get("end_ms")) != int(end_ms):
            raise ValueError("cursor range mismatch")
        snapshot_payload = payload.get("snapshot")
        if not isinstance(snapshot_payload, dict):
            raise ValueError("cursor snapshot is invalid")
        snapshot = {
            "operational_max_id": int(snapshot_payload.get("operational_max_id")),
            "detection_max_id": int(snapshot_payload.get("detection_max_id")),
        }
        if any(value < 0 for value in snapshot.values()):
            raise ValueError("cursor snapshot is invalid")
        total_count = int(payload.get("total_count"))
        if total_count < 0:
            raise ValueError("cursor total count is invalid")
        revision = _timeline_page_revision(
            core_id=core_id,
            node_id=node_id,
            start_ms=start_ms,
            end_ms=end_ms,
            snapshot=snapshot,
            total_count=total_count,
        )
        if str(payload.get("revision") or "") != revision:
            raise ValueError("cursor revision mismatch")
        source = str(payload.get("source") or "")
        if source not in TIMELINE_EVENT_SOURCE_ORDER:
            raise ValueError("cursor source is invalid")
        created_at = _parse_iso_datetime(str(payload.get("created_at") or ""))
        if created_at is None:
            raise ValueError("cursor time is invalid")
        event_id = int(payload.get("id"))
        if event_id <= 0:
            raise ValueError("cursor id is invalid")
        if event_id > snapshot[f"{source}_max_id"]:
            raise ValueError("cursor id exceeds snapshot")
    except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="invalid timeline cursor") from error
    return {
        "key": (created_at, TIMELINE_EVENT_SOURCE_ORDER[source], event_id),
        "snapshot": snapshot,
        "revision": revision,
        "total_count": total_count,
    }


def _timeline_events_page_response(
    core_id: str,
    node_id: int,
    *,
    start_ms: int,
    end_ms: int,
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    start_at, end_at = _validate_timeline_window(start_ms, end_ms)
    page_limit = max(1, min(TIMELINE_EVENT_PAGE_LIMIT_MAX, int(limit)))
    probe_limit = page_limit + 1
    if cursor:
        decoded_cursor = _timeline_decode_cursor(
            cursor,
            core_id=core_id,
            node_id=node_id,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        snapshot = decoded_cursor["snapshot"]
        revision = str(decoded_cursor["revision"])
        cursor_key = decoded_cursor["key"]
        total_count = int(decoded_cursor["total_count"])
        events_probe: list[dict[str, Any]] = []
        for event in _iter_numbered_timeline_events(
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at,
            snapshot=snapshot,
            cursor_key=cursor_key,
        ):
            events_probe.append(event)
            if len(events_probe) >= probe_limit:
                break
    else:
        snapshot = _timeline_page_snapshot(core_id, node_id)
        cursor_key = None
        events_probe = []
        total_count = 0
        for event in _iter_numbered_timeline_events(
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at,
            snapshot=snapshot,
        ):
            total_count += 1
            if len(events_probe) < probe_limit:
                events_probe.append(event)
        revision = _timeline_page_revision(
            core_id=core_id,
            node_id=node_id,
            start_ms=start_ms,
            end_ms=end_ms,
            snapshot=snapshot,
            total_count=total_count,
        )
    page_events = events_probe[:page_limit]
    has_more = len(events_probe) > page_limit
    next_cursor = None
    if has_more and page_events:
        next_cursor = _timeline_encode_cursor(
            core_id=core_id,
            node_id=node_id,
            start_ms=start_ms,
            end_ms=end_ms,
            revision=revision,
            snapshot=snapshot,
            total_count=total_count,
            event=page_events[-1],
        )
    return {
        "core_id": core_id,
        "node_id": int(node_id),
        "node_key": node_key(core_id, node_id),
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "limit": page_limit,
        "revision": revision,
        "total_count": total_count,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "events": page_events,
    }


def _timeline_events_summary_response(
    core_id: str,
    node_id: int,
    *,
    start_ms: int,
    end_ms: int,
    bucket_count: int,
) -> dict[str, Any]:
    start_at, end_at = _validate_timeline_window(start_ms, end_ms)
    metadata = _timeline_event_metadata(core_id, node_id)
    window_start_ms = int(start_ms)
    window_end_ms = int(end_ms)
    window_events = list(_iter_numbered_timeline_events(
        core_id,
        node_id,
        start_at=start_at,
        end_at=end_at,
        snapshot={
            "operational_max_id": int(metadata["version"]["operational"].get("max_id") or 0),
            "detection_max_id": int(metadata["version"]["detection"].get("max_id") or 0),
        },
    ))
    safe_bucket_count = max(1, min(1024, int(bucket_count)))
    duration_ms = max(1, window_end_ms - window_start_ms)
    buckets_by_index: dict[int, dict[str, Any]] = {}
    representative_distances: dict[int, dict[str, int]] = {}
    for event in window_events:
        kind = _timeline_event_group(event)
        if kind is None:
            continue
        event_ms = _timeline_event_time_ms(event)
        bucket_index = min(
            safe_bucket_count - 1,
            max(0, ((event_ms - window_start_ms) * safe_bucket_count) // duration_ms),
        )
        bucket = buckets_by_index.setdefault(
            bucket_index,
            {
                "index": bucket_index,
                "start_ms": window_start_ms + (duration_ms * bucket_index) // safe_bucket_count,
                "end_ms": window_start_ms + (duration_ms * (bucket_index + 1)) // safe_bucket_count,
                "counts": {event_kind: 0 for event_kind in TIMELINE_EVENT_KINDS},
                "representatives": {event_kind: None for event_kind in TIMELINE_EVENT_KINDS},
            },
        )
        bucket["counts"][kind] += 1
        midpoint_ms = (int(bucket["start_ms"]) + int(bucket["end_ms"])) // 2
        distance = abs(event_ms - midpoint_ms)
        kind_distances = representative_distances.setdefault(bucket_index, {})
        current = bucket["representatives"][kind]
        if (
            current is None
            or distance < kind_distances[kind]
            or (distance == kind_distances[kind] and _timeline_event_sort_key(event) < _timeline_event_sort_key(current))
        ):
            bucket["representatives"][kind] = event
            kind_distances[kind] = distance

    return {
        "core_id": core_id,
        "node_id": int(node_id),
        "node_key": node_key(core_id, node_id),
        "history_start_ms": metadata["history_start_ms"],
        "history_end_ms": metadata["history_end_ms"],
        "global_start_ms": metadata["history_start_ms"],
        "global_end_ms": metadata["history_end_ms"],
        "window_start_ms": window_start_ms,
        "window_end_ms": window_end_ms,
        "total_count": len(window_events),
        "counts": _timeline_counts(window_events),
        "bucket_count": safe_bucket_count,
        "revision": _timeline_revision(
            window_events,
            start_ms=window_start_ms,
            end_ms=window_end_ms,
            global_version=metadata["version"],
            bucket_count=safe_bucket_count,
        ),
        "buckets": [buckets_by_index[index] for index in sorted(buckets_by_index)],
    }


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def _preview_history_datetime_range(
    start_ms: int | None,
    end_ms: int | None,
) -> tuple[datetime | None, datetime | None]:
    if (start_ms is None) != (end_ms is None):
        raise HTTPException(status_code=422, detail="start_ms and end_ms must be provided together")
    if start_ms is None or end_ms is None:
        return None, None
    if int(end_ms) <= int(start_ms):
        raise HTTPException(status_code=422, detail="end_ms must be greater than start_ms")
    try:
        start_at = datetime.fromtimestamp(int(start_ms) / 1000)
        end_at = (
            datetime.fromtimestamp(int(end_ms) / 1000)
            + timedelta(milliseconds=1)
            - timedelta(microseconds=1)
        )
    except (OverflowError, OSError, ValueError) as error:
        raise HTTPException(status_code=422, detail="preview history time range is invalid") from error
    return start_at, end_at


def _preview_history_preset_span(preset: str | None) -> timedelta | None:
    if preset is None:
        return None
    normalized = str(preset).strip().lower()
    if normalized not in PREVIEW_HISTORY_PRESET_SPANS:
        allowed = ", ".join(PREVIEW_HISTORY_PRESET_SPANS)
        raise HTTPException(status_code=422, detail=f"preview history preset must be one of: {allowed}")
    return PREVIEW_HISTORY_PRESET_SPANS[normalized]


SENSITIVE_CONFIG_PATH_PARTS = ("token", "password", "secret")


def _redact_config_value(path: str, value: Any) -> Any:
    lowered = path.lower()
    if any(part in lowered for part in SENSITIVE_CONFIG_PATH_PARTS):
        return "***"
    if isinstance(value, dict):
        return {
            key: _redact_config_value(f"{path}.{key}" if path else str(key), item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_config_value(f"{path}.{index}" if path else str(index), item)
            for index, item in enumerate(value)
        ]
    return value


def _value_at_path(raw: dict[str, Any], path: str) -> Any:
    current: Any = raw
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _config_diff_response(current_raw: dict[str, Any], next_raw: dict[str, Any], *, backup_id: str | None = None) -> dict[str, Any]:
    if backup_id is None:
        current_scheduler_raw = current_raw.get("scheduler")
        if not isinstance(current_scheduler_raw, dict):
            raise HTTPException(status_code=422, detail="scheduler is required")
        next_scheduler_raw = next_raw.get("scheduler", current_scheduler_raw)
        if isinstance(next_scheduler_raw, dict):
            next_nodes_raw = next_raw.get("nodes", current_raw.get("nodes", []))
            _ensure_scheduler_deletions_allowed(current_scheduler_raw, next_scheduler_raw, next_nodes_raw)
    next_config, normalized_raw, warnings, restart_required, replan_required, changed_fields = _validate_settings_raw(
        next_raw,
        current_raw,
    )
    _ = next_config
    changes = [
        {
            "path": field,
            "group": field.split(".", 1)[0],
            "before": _redact_config_value(field, _value_at_path(current_raw, field)),
            "after": _redact_config_value(field, _value_at_path(normalized_raw, field)),
        }
        for field in changed_fields
    ]
    response = {
        "ok": True,
        "changed_fields": changed_fields,
        "changes": changes,
        "restart_required": restart_required,
        "replan_required": replan_required,
        "warnings": list(warnings),
    }
    if backup_id is not None:
        response["backup_id"] = backup_id
    return response


async def _apply_normalized_settings_config(
    normalized_raw: dict[str, Any],
    next_config: AppConfig,
    *,
    warnings: list[str],
    restart_required: bool,
    replan_required: bool,
    changed_fields: list[str],
    auth_session_invalidated: bool = False,
) -> dict[str, Any]:
    async with config_apply_lock:
        return await _apply_normalized_settings_config_locked(
            normalized_raw,
            next_config,
            warnings=warnings,
            restart_required=restart_required,
            replan_required=replan_required,
            changed_fields=changed_fields,
            auth_session_invalidated=auth_session_invalidated,
        )


async def _apply_normalized_settings_config_locked(
    normalized_raw: dict[str, Any],
    next_config: AppConfig,
    *,
    warnings: list[str],
    restart_required: bool,
    replan_required: bool,
    changed_fields: list[str],
    auth_session_invalidated: bool = False,
) -> dict[str, Any]:
    await _apply_staged_config_update_locked(
        normalized_raw,
        next_config,
        request_replan=replan_required,
    )
    await _broadcast_core_config_updates()
    _invalidate_read_snapshot_cache()
    notification_service.request_evaluate("settings_updated")
    if auth_session_invalidated:
        active_auth_tokens.clear()
    return _settings_config_response(
        normalized_raw,
        next_config,
        warnings=warnings,
        restart_required=restart_required,
        replan_required=replan_required,
        changed_fields=changed_fields,
        auth_session_invalidated=auth_session_invalidated,
    )


async def require_management_auth(request: Request, call_next: Any) -> Any:
    if _requires_auth(request.url.path, request.method):
        try:
            _validate_auth_headers(request.headers)
        except HTTPException as error:
            return JSONResponse(status_code=error.status_code, content={"detail": error.detail})
    return await call_next(request)


class LoginRequest(BaseModel):
    username: str
    password: str


class SessionRequest(BaseModel):
    token: str


class CardPreviewRequest(BaseModel):
    core_id: str
    node_id: int

    class Config:
        extra = "forbid"


class LivePreviewRequest(CardPreviewRequest):
    max_edge: int | None = Field(default=None, ge=1, le=4096, strict=True)
    quality: int | None = Field(default=None, ge=1, le=100, strict=True)
    preferred_codec: Literal["jpeg", "h264"] = "jpeg"


class CoreDiagnosticsRequest(BaseModel):
    node_id: int | None = None
    commands: list[str] | None = None


class TapRequest(BaseModel):
    x: int
    y: int


class ModeRequest(BaseModel):
    mode: Mode | None = None


class SchedulerConfigRequest(BaseModel):
    modes: Any
    plans: list[dict[str, Any]]
    schema_version: int | None = None

    class Config:
        extra = "forbid"


class SettingsConfigRequest(BaseModel):
    config: dict[str, Any]

    class Config:
        extra = "forbid"


class NotificationTestEmailRequest(BaseModel):
    email: dict[str, Any]
    recipients: list[str]

    class Config:
        extra = "forbid"


class ConfigRestoreRequest(BaseModel):
    confirm: bool = False


class RuntimeWindowPayload(BaseModel):
    start_hour: int
    start_minute: int
    end_hour: int
    end_minute: int
    date: str | None = None

    def to_runtime_window(self) -> RuntimeWindow:
        return RuntimeWindow(
            start_hour=self.start_hour,
            start_minute=self.start_minute,
            end_hour=self.end_hour,
            end_minute=self.end_minute,
            date=self.date,
        )


class AddNodeRequest(BaseModel):
    index: int
    runtime_windows: list[RuntimeWindowPayload] | None = None

    class Config:
        extra = "forbid"


class RemoveNodeRequest(BaseModel):
    quit_running: bool = False


class RuntimeWindowsRequest(BaseModel):
    runtime_windows: list[RuntimeWindowPayload] | None = None


class RuntimeWindowsTarget(BaseModel):
    core_id: str = "default"
    node_id: int


class BulkRuntimeWindowsRequest(BaseModel):
    nodes: list[RuntimeWindowsTarget]
    runtime_windows: list[RuntimeWindowPayload] | None = None


class NodeConfigPatch(BaseModel):
    runtime_windows: list[RuntimeWindowPayload] | None = None

    class Config:
        extra = "forbid"

    def as_patch(self) -> dict[str, Any]:
        patch = self.dict(exclude_unset=True)
        if "runtime_windows" in patch and patch["runtime_windows"] is not None:
            patch["runtime_windows"] = [
                RuntimeWindow(**window) for window in patch["runtime_windows"]
            ]
        return patch


class BatchNodeStatePatch(BaseModel):
    indexes: list[int]
    state: NodeConfigPatch


def _live_stop_condition_still_applies(reason: str, session: dict[str, Any]) -> bool:
    if reason == "lease_expired":
        return not _live_session_is_active()
    if reason == "core_offline":
        core_id = session["core_id"]
        connection = session.get("core_connection")
        return (
            core_id not in _connected_non_test_core_ids()
            or (connection is not None and core_registry.connections.get(core_id) is not connection)
        )
    if reason == "node_stopped":
        node = task_center.nodes.get(str(session["node_key"]))
        return node is None or _node_is_config_tombstone(str(session["node_key"])) or not bool(node.status)
    if reason == "frame_timeout" and session.get("stream_mode") == "ws":
        now = datetime.now()
        waited = (now - session["started_at"]).total_seconds()
        if not session["core_ws_connected"] and waited > LIVE_STREAM_CONNECT_TIMEOUT_SECONDS:
            return True
        if session["frame_version"] == 0:
            return waited > LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS
        activity = session["last_activity_at"]
        return activity is not None and (now - activity).total_seconds() > LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS
    return True


async def _send_live_control(connection: CoreConnection, message_type: str, payload: dict[str, Any]) -> None:
    async with asyncio.timeout(1.0):
        async with connection.send_lock:
            await connection.websocket.send_json({"type": message_type, "payload": payload})


async def _close_live_ws(websocket: WebSocket, code: int = 1000) -> None:
    try:
        async with asyncio.timeout(1.0):
            await websocket.close(code=code)
    except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
        pass


async def _stop_live_session(
    session_id: str,
    reason: str,
    *,
    only_if_invalid: bool = False,
    requesting_viewer: tuple[WebSocket, str] | None = None,
) -> dict[str, Any] | None:
    global live_session, live_preview_task, live_lease_task
    async with live_session_lock:
        current = live_session
        if current is None or not _live_session_matches(session_id):
            return None
        if only_if_invalid and not _live_stop_condition_still_applies(reason, current):
            return None
        if requesting_viewer is not None:
            viewer, token = requesting_viewer
            if current.get("viewer_ws") is not viewer or token not in active_auth_tokens or not _live_session_is_active():
                return None
        current["state"] = "stopped"
        current["ended_reason"] = reason
        if reason not in {"closed", "shutdown"}:
            current["last_error"] = reason
        stopped_status = _live_session_status(current)
        current["frame_data"] = None
        current["core_ws_ready"] = False
        preview_task, lease_task = live_preview_task, live_lease_task
        core_ws = current.get("core_ws")
        viewer_task = current.get("viewer_ws_task")
        connection = current.get("core_connection")
        stream_mode = current.get("stream_mode")
        if (frame_event := current.get("frame_event")) is not None:
            frame_event.set()
        live_session = None
        live_preview_task = None
        live_lease_task = None
        now = datetime.now()
        ended_live_sessions[str(session_id)] = now
        stale_ids = [
            ended_id
            for ended_id, ended_at in ended_live_sessions.items()
            if (now - ended_at).total_seconds() > LIVE_PREVIEW_ENDED_RETENTION_SECONDS
        ]
        for ended_id in stale_ids:
            ended_live_sessions.pop(ended_id, None)
    _wake_preview_worker(f"live_preview_{reason}")
    _cancel_preview_captures("live preview session ended", session_id=session_id)
    current_task = asyncio.current_task()
    tasks_to_cancel = {task for task in (preview_task, lease_task) if task is not None and task is not current_task}
    for task in tasks_to_cancel:
        task.cancel()
    tasks_to_wait = tasks_to_cancel.copy()
    if viewer_task is not None and viewer_task is not current_task:
        tasks_to_wait.add(viewer_task)
    cleanup = []
    if stream_mode == "ws" and connection is not None:
        cleanup.append(_send_live_control(connection, "live.stop", {"session_id": session_id}))
    if core_ws is not None:
        cleanup.append(_close_live_ws(core_ws))
    if tasks_to_wait:
        cleanup.append(asyncio.wait(tasks_to_wait, timeout=1.0))
    if cleanup:
        # Each teardown operation has its own deadline and runs independently.
        await asyncio.gather(*cleanup, return_exceptions=True)
    if viewer_task is not None and viewer_task is not current_task and not viewer_task.done():
        viewer_task.cancel()
    return stopped_status


async def _set_live_session_error(session_id: str, error: Exception | str) -> None:
    async with live_session_lock:
        if not _live_session_matches(session_id) or live_session is None:
            return
        live_session["state"] = "streaming" if int(live_session.get("frame_version") or 0) > 0 else "waiting"
        live_session["last_error"] = str(error)
        if (frame_event := live_session.get("frame_event")) is not None:
            frame_event.set()


def _update_live_fps(session: dict[str, Any]) -> None:
    timestamps = session["frame_timestamps"]
    cutoff = time.monotonic() - 2.0
    while timestamps and timestamps[0] <= cutoff:
        timestamps.popleft()
    session["fps"] = len(timestamps) / 2.0


def _mark_live_frame(session: dict[str, Any]) -> None:
    session["frame_version"] = int(session.get("frame_version") or 0) + 1
    session["last_frame_at"] = session["last_activity_at"] = datetime.now()
    session["last_error"] = None
    session["state"] = "streaming"
    if (frame_event := session.get("frame_event")) is not None:
        session["frame_timestamps"].append(time.monotonic())
        _update_live_fps(session)
        frame_event.set()


async def _set_live_session_frame(
    session_id: str, data: bytes, *,
    websocket: WebSocket | None = None, size: tuple[int, int] | None = None,
) -> bool:
    async with live_session_lock:
        session = live_session
        if session is None or not _live_session_matches(session_id) or not _live_session_is_active():
            return False
        connection = session.get("core_connection")
        if connection is not None and core_registry.connections.get(session["core_id"]) is not connection:
            return False
        if websocket is not None and not _live_core_ws_is_current(session, websocket):
            return False
        session["frame_data"] = data
        if size is not None:
            session["frame_width"], session["frame_height"] = size
        _mark_live_frame(session)
        return True


async def _live_preview_loop(session_id: str) -> None:
    next_tick = time.monotonic()
    while True:
        session = live_session
        if session is None or str(session.get("session_id")) != session_id:
            return
        now_monotonic = time.monotonic()
        if next_tick > now_monotonic:
            await asyncio.sleep(next_tick - now_monotonic)
        session = live_session
        if session is None or str(session.get("session_id")) != session_id:
            return
        next_tick += LIVE_PREVIEW_REFRESH_SECONDS
        try:
            data = await _capture_transient_preview(
                kind="live",
                core_id=str(session["core_id"]),
                node_id=int(session["node_id"]),
                session_id=session_id,
                live_settings=(session["compression_mode"], session["max_edge"], session["quality"]),
            )
            await _set_live_session_frame(session_id, data, size=_live_jpeg_dimensions(data))
        except asyncio.TimeoutError:
            await _stop_live_session(session_id, "frame_timeout")
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await _set_live_session_error(session_id, error)
        now_monotonic = time.monotonic()
        while next_tick <= now_monotonic:
            next_tick += LIVE_PREVIEW_REFRESH_SECONDS


async def _live_preview_watchdog(session_id: str) -> None:
    while True:
        await asyncio.sleep(LIVE_PREVIEW_WATCHDOG_SECONDS)
        session = live_session
        if session is None or str(session.get("session_id")) != session_id:
            return
        reason: str | None = None
        now = datetime.now()
        if not _live_session_is_active(now):
            reason = "lease_expired"
        elif _live_stop_condition_still_applies("core_offline", session):
            reason = "core_offline"
        elif _live_stop_condition_still_applies("node_stopped", session):
            reason = "node_stopped"
        elif session.get("stream_mode") == "ws" and _live_stop_condition_still_applies("frame_timeout", session):
            reason = "frame_timeout"
        if reason is not None:
            stopped = await _stop_live_session(session_id, reason, only_if_invalid=True)
            if stopped is not None:
                return


async def _maybe_resume_after_backend_auto_restart() -> None:
    marker = consume_backend_restart_marker(PROJECT_ROOT)
    if task_center._backend_startup_automation_consumed:
        return
    worker = getattr(task_center, "worker_task", None)
    if worker is not None and (not callable(getattr(worker, "done", None)) or not worker.done()):
        task_center._backend_startup_automation_consumed = True
        return
    restored_status = getattr(task_center, "restored_snapshot_status", None)
    resume_available = bool(getattr(task_center, "resume_available", False))
    auto_run_enabled = bool(config.console.task_center_auto_run_on_backend_startup)
    action: str | None = None
    wake_reason: str | None = None

    if auto_run_enabled:
        if restored_status == "paused":
            task_center._backend_startup_automation_consumed = True
            _record_event(
                category="task_center",
                action="auto_run_preserved_paused_on_backend_startup",
                message="task center remains paused by operator intent",
                payload={
                    "auto_run_enabled": True,
                    "marker_present": marker is not None,
                    "restored_snapshot_status": restored_status,
                },
            )
            return
        if restored_status == "running" and resume_available:
            changed = await task_center.resume()
            if changed is False:
                task_center._backend_startup_automation_consumed = True
                return
            action = "auto_resume_on_backend_startup"
            wake_reason = "backend_startup_auto_resume"
        else:
            changed = await task_center.start()
            if changed is False:
                task_center._backend_startup_automation_consumed = True
                return
            action = "auto_start_on_backend_startup"
            wake_reason = "backend_startup_auto_start"
    elif marker is not None and restored_status == "running" and resume_available:
        changed = await task_center.resume()
        if changed is False:
            task_center._backend_startup_automation_consumed = True
            return
        action = "auto_resume_after_backend_restart"
        wake_reason = "backend_auto_restart_resume"

    if action is None or wake_reason is None:
        task_center._backend_startup_automation_consumed = True
        return
    task_center._backend_startup_automation_consumed = True
    _record_event(
        category="task_center",
        action=action,
        message="task center startup automation applied",
        payload={
            "auto_run_enabled": auto_run_enabled,
            "marker_present": marker is not None,
            "restored_snapshot_status": restored_status,
        },
    )
    _invalidate_read_snapshot_cache()
    _wake_preview_worker(wake_reason)


async def _prepare_task_center_for_backend_shutdown() -> None:
    if peek_backend_restart_marker(PROJECT_ROOT) is None:
        return
    prepare = getattr(task_center, "prepare_for_backend_restart", None)
    if prepare is not None:
        await prepare()


def _prune_expired_runtime_windows_raw(
    raw: dict[str, Any],
    today: date,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    next_raw = deepcopy(raw)
    removed: list[dict[str, Any]] = []
    nodes_raw = next_raw.get("nodes")
    if not isinstance(nodes_raw, list):
        return next_raw, removed

    for node_raw in nodes_raw:
        if not isinstance(node_raw, dict):
            continue
        windows = node_raw.get("runtime_windows")
        if not isinstance(windows, list) or not windows:
            continue
        kept: list[Any] = []
        removed_count = 0
        for window in windows:
            if _runtime_window_is_expired(window, today):
                removed_count += 1
                continue
            kept.append(window)
        if not removed_count:
            continue
        node_raw["runtime_windows"] = kept or None
        removed.append({
            "node_key": f"{node_raw.get('core_id', 'default')}:{node_raw.get('node_id', node_raw.get('id'))}",
            "removed": removed_count,
        })
    return next_raw, removed


def _runtime_window_is_expired(window: Any, today: date) -> bool:
    if not isinstance(window, dict):
        return False
    raw_date = window.get("date")
    if not raw_date:
        return False
    return date.fromisoformat(str(raw_date)) < today


async def _cleanup_expired_runtime_windows(now: datetime | None = None) -> int:
    async with config_apply_lock:
        raw = load_raw_config()
        next_raw, removed = _prune_expired_runtime_windows_raw(raw, (now or datetime.now()).date())
        if not removed:
            return 0

        next_config = parse_config(next_raw)
        changed_fields = _changed_fields(raw, next_raw)
        config_backups.create(raw, reason="runtime_windows_expired", changed_fields=changed_fields)
        await _apply_staged_config_update_locked(next_raw, next_config)
    await _broadcast_core_config_updates()
    _invalidate_read_snapshot_cache()
    removed_count = sum(int(item["removed"]) for item in removed)
    for item in removed:
        node_key_value = str(item["node_key"])
        parsed = node_key_value.rsplit(":", 1)
        core_id = parsed[0] if len(parsed) == 2 else None
        node_id = int(parsed[1]) if len(parsed) == 2 and parsed[1].isdigit() else None
        _record_event(
            category="node",
            action="runtime_windows_expired",
            message=f"节点 {node_key_value} 的过期额外运行时间段已自动清除",
            core_id=core_id,
            node_id=node_id,
            node_key_value=node_key_value,
            payload={"removed": item["removed"], "changed_fields": changed_fields},
        )
    return removed_count


async def _runtime_window_cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(RUNTIME_WINDOW_CLEANUP_INTERVAL_SECONDS)
            await _cleanup_expired_runtime_windows()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _record_event(
                category="config",
                action="runtime_windows_cleanup_failed",
                message=f"额外运行时间段过期清理失败：{error}",
                severity="warning",
            )


async def _rebuild_preview_history_index_once() -> None:
    try:
        while True:
            status = await asyncio.to_thread(
                core_registry.rebuild_preview_history_index_batch,
                PREVIEW_HISTORY_REBUILD_BATCH_SIZE,
            )
            if str(status.get("state") or "") == "completed":
                _record_event(
                    category="preview",
                    action="preview_history_index_rebuilt",
                    message=f"历史预览索引已重建：{int(status.get('indexed_items') or 0)} 张",
                    payload={
                        "count": int(status.get("indexed_items") or 0),
                        "total_nodes": int(status.get("total_nodes") or 0),
                        "db": str(core_registry.preview_history_store.db_path),
                    },
                )
                return
            await asyncio.sleep(PREVIEW_HISTORY_REBUILD_PAUSE_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        try:
            await asyncio.to_thread(core_registry.mark_preview_history_index_rebuild_failed, error)
        except Exception:
            pass
        _record_event(
            category="preview",
            action="preview_history_index_failed",
            message=f"历史预览索引重建失败：{error}",
            severity="warning",
            payload={"db": str(core_registry.preview_history_store.db_path)},
        )


def _schedule_preview_history_index_rebuild() -> None:
    global preview_history_index_task
    if preview_history_index_task is not None and not preview_history_index_task.done():
        return
    try:
        if not core_registry.preview_history_index_needs_rebuild():
            return
    except Exception:
        pass
    preview_history_index_task = asyncio.create_task(_rebuild_preview_history_index_once())


def _schedule_runtime_windows_reconcile(reason: str) -> None:
    global runtime_windows_reconcile_task, runtime_windows_reconcile_requested
    runtime_windows_reconcile_requested = True
    task_center.request_replan(reason)
    if runtime_windows_reconcile_task is None or runtime_windows_reconcile_task.done():
        runtime_windows_reconcile_task = asyncio.create_task(_runtime_windows_reconcile_loop(reason))


async def _runtime_windows_reconcile_loop(reason: str) -> None:
    global runtime_windows_reconcile_requested
    while True:
        runtime_windows_reconcile_requested = False
        try:
            await task_center.reconcile_now(reason)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _record_event(
                category="node",
                action="runtime_windows_reconcile_failed",
                message=f"额外运行时间段后台同步失败：{error}",
                severity="warning",
            )
        if not runtime_windows_reconcile_requested:
            return


async def _startup_backend_runtime() -> None:
    global preview_worker_task, runtime_window_cleanup_task
    _validate_backend_startup_security()
    await _cleanup_expired_runtime_windows()
    if task_center.node_tombstones:
        await task_center.reconcile_node_tombstones()
    _schedule_preview_history_index_rebuild()
    if preview_worker_task is None or preview_worker_task.done():
        preview_worker_task = asyncio.create_task(_preview_loop())
    if runtime_window_cleanup_task is None or runtime_window_cleanup_task.done():
        runtime_window_cleanup_task = asyncio.create_task(_runtime_window_cleanup_loop())
    await notification_service.start()
    if _backend_startup_automation_enabled:
        await _maybe_resume_after_backend_auto_restart()


async def _shutdown_backend_runtime() -> None:
    await notification_service.stop()
    connect_tasks = tuple(core_connect_tasks)
    for task in connect_tasks:
        task.cancel()
    await asyncio.gather(*connect_tasks, return_exceptions=True)
    _cancel_card_preview_tasks()
    _cancel_preview_captures("backend shutdown")
    current_live_session = live_session
    if current_live_session is not None:
        await _stop_live_session(str(current_live_session["session_id"]), "shutdown")
    if preview_history_index_task:
        preview_history_index_task.cancel()
        try:
            await preview_history_index_task
        except asyncio.CancelledError:
            pass
    if runtime_windows_reconcile_task:
        runtime_windows_reconcile_task.cancel()
        try:
            await runtime_windows_reconcile_task
        except asyncio.CancelledError:
            pass
    if runtime_window_cleanup_task:
        runtime_window_cleanup_task.cancel()
        try:
            await runtime_window_cleanup_task
        except asyncio.CancelledError:
            pass
    if preview_worker_task:
        preview_worker_task.cancel()
        try:
            await preview_worker_task
        except asyncio.CancelledError:
            pass
    await _prepare_task_center_for_backend_shutdown()
    flushed = await asyncio.to_thread(flush_sqlite_background_writes, 30.0)
    if not flushed:
        log.warning("timed out flushing SQLite background writes during backend shutdown")


@router.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


async def _read_limited_request_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(status_code=413, detail="preview body is too large")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="preview body is too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.websocket("/core/ws")
async def core_ws(websocket: WebSocket) -> None:
    await websocket.accept()
    connection = None
    core_id = ""
    try:
        try:
            hello = await asyncio.wait_for(websocket.receive_json(), timeout=CORE_WS_HELLO_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            await websocket.close(code=1008, reason="core.hello timeout")
            return
        if not isinstance(hello, dict) or hello.get("type") != "core.hello":
            await websocket.close(code=1008, reason="core.hello required")
            return
        payload = hello.get("payload") if isinstance(hello.get("payload"), dict) else hello
        try:
            core_id = validate_core_id(str(payload.get("core_id", "")))
        except ValueError:
            await websocket.close(code=1008, reason="invalid core_id")
            return
        token = str(payload.get("token", ""))
        if not core_registry.authenticate(core_id, token):
            await websocket.close(code=1008, reason="invalid core token")
            return
        connection = CoreConnection(core_id, websocket, capabilities=payload.get("capabilities") or {})
        async with connection.send_lock:
            await websocket.send_json({
                "type": "core.hello.ok",
                "payload": {
                    "core_id": core_id,
                    "preview_jpeg_quality": config.console.preview_jpeg_quality,
                    "config": core_registry.core_config_payload(core_id),
                },
            })
        try:
            await core_registry.register(core_id, websocket, token=token, connection=connection)
        except RemoteCoreError as error:
            await websocket.close(code=1008, reason=str(error))
            return
        _invalidate_read_snapshot_cache()
        _record_event(
            category="core",
            action="connect",
            message=f"core {core_id} connected",
            core_id=core_id,
            payload={"capabilities": payload.get("capabilities") or {}},
        )
        if core_registry.connections.get(core_id) is connection and core_registry.is_production_core(core_id):
            task = asyncio.create_task(_after_production_core_connect(connection))
            core_connect_tasks.add(task)
            task.add_done_callback(core_connect_tasks.discard)
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict):
                await core_registry.handle_message(connection, message)
    except WebSocketDisconnect:
        pass
    except Exception as error:
        if core_id:
            try:
                await websocket.close(code=1011, reason=str(error)[:120])
            except Exception as close_error:
                log.warning(f"failed to close core connection {core_id}: {close_error}")
    finally:
        if core_id and connection is not None:
            await _handle_core_disconnect(core_id, connection)


async def _after_production_core_connect(connection: CoreConnection) -> None:
    if core_registry.connections.get(connection.core_id) is not connection:
        return
    _wake_preview_worker("core_connect")
    try:
        await task_center.reconcile_node_tombstones()
    except Exception as error:
        log.warning(f"node tombstone cleanup after core {connection.core_id} connected failed: {error}")


async def _handle_core_disconnect(core_id: str, connection: Any) -> bool:
    disconnected = await core_registry.unregister(core_id, connection)
    if not disconnected:
        return False
    _cancel_card_preview_tasks(core_id=core_id)
    _cancel_preview_captures("core disconnected", core_id=core_id)
    current_live_session = live_session
    if (
        current_live_session is not None
        and str(current_live_session.get("core_id")) == core_id
        and (current_live_session.get("core_connection") is None or current_live_session["core_connection"] is connection)
    ):
        await _stop_live_session(
            str(current_live_session["session_id"]),
            "core_offline",
            only_if_invalid=True,
        )
    _invalidate_read_snapshot_cache()
    _record_event(
        category="core",
        action="disconnect",
        message=f"core {core_id} disconnected",
        severity="warning",
        core_id=core_id,
    )
    return True


def _diagnostic_node_id(core_id: str, requested_node_id: int | None) -> int | None:
    if requested_node_id is not None:
        return requested_node_id
    node = next((item for item in config.nodes if item.core_id == core_id), None)
    return node.node_id if node else None


def _diagnostic_command_payload(command: str, node_id: int | None) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if node_id is not None:
        payload["node_id"] = node_id
    if command == "tap":
        payload.update({"x": 0, "y": 0})
    elif command in {"screenshot", "screenshot_inspect"}:
        payload["screenshot_name"] = f"diagnostic_{node_id or 0}"
    elif command in {"capture_preview", "publish_screenshot_preview"}:
        payload.update({
            "screenshot_name": f"diagnostic_{node_id or 0}_preview",
            "quality": config.console.preview_jpeg_quality,
            "compression_mode": config.console.preview_compression_mode,
        })
    elif command == "delete_number_temp_files":
        payload["target_number"] = str(node_id or 0)
    return payload


@router.get("/cores")
async def list_cores(_: None = Depends(_require_auth)) -> dict[str, Any]:
    return {"cores": core_registry.core_statuses()}


@router.get("/cores/{core_id}/nodes/{node_id}/action-impact")
async def node_action_impact(core_id: str, node_id: int, action: str, _: None = Depends(_require_auth)) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    try:
        return task_center.describe_node_action_impact(node_id, action, core_id=core_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/cores/{core_id}/diagnostics/commands")
async def run_core_diagnostics(
    core_id: str,
    payload: CoreDiagnosticsRequest | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    connection = core_registry.connections.get(core_id)
    if connection is None:
        raise HTTPException(status_code=503, detail=f"core is not connected: {core_id}")
    if not core_registry.is_test_mode(core_id):
        raise HTTPException(status_code=409, detail=f"core is not in test mode: {core_id}")

    request_payload = payload or CoreDiagnosticsRequest()
    commands = [str(command).strip() for command in (request_payload.commands or DEFAULT_CORE_DIAGNOSTIC_COMMANDS)]
    commands = [command for command in commands if command]
    node_id = _diagnostic_node_id(core_id, request_payload.node_id)
    if node_id is None and request_payload.commands is None:
        commands = [command for command in commands if command not in NODE_CORE_DIAGNOSTIC_COMMANDS]

    results = []
    for command in commands:
        command_payload = _diagnostic_command_payload(command, node_id)
        if command in NODE_CORE_DIAGNOSTIC_COMMANDS and node_id is None:
            results.append({
                "command": command,
                "ok": False,
                "latency_ms": 0,
                "error": f"node_id is required for {command}",
            })
            continue
        started = time.perf_counter()
        try:
            result = await core_registry.request_diagnostic(core_id, command, command_payload, timeout=30)
            latency_ms = int((time.perf_counter() - started) * 1000)
            result_payload = result if isinstance(result, dict) else {"result": result}
            results.append({
                "command": command,
                "ok": True,
                "latency_ms": latency_ms,
                "executed": bool(result_payload.get("executed", False)),
                "skipped_execution": bool(result_payload.get("skipped_execution", False)),
                "payload": result_payload,
            })
        except Exception as error:
            latency_ms = int((time.perf_counter() - started) * 1000)
            results.append({
                "command": command,
                "ok": False,
                "latency_ms": latency_ms,
                "error": str(error),
            })
    response = {
        "core_id": core_id,
        "test_mode": True,
        "ok": all(item["ok"] for item in results),
        "results": results,
    }
    _record_event(
        category="diagnostics",
        action="commands",
        message=f"core {core_id} diagnostics {'passed' if response['ok'] else 'failed'}",
        severity="info" if response["ok"] else "warning",
        core_id=core_id,
        payload={"commands": commands, "ok": response["ok"]},
    )
    return response


@router.post("/viewer/ping")
async def viewer_ping(_: None = Depends(_require_auth)) -> dict[str, str]:
    global last_viewer_seen
    now = datetime.now()
    viewer_was_active = _viewer_is_active(now)
    last_viewer_seen = now
    if not viewer_was_active:
        _wake_preview_worker("viewer_ping")
    return {"last_seen_at": last_viewer_seen.isoformat()}


@router.post("/viewer/card-preview")
async def card_preview(
    payload: CardPreviewRequest,
    _: None = Depends(_require_auth),
) -> Response:
    core_id = _validate_core_id_for_http(payload.core_id)
    node_id = int(payload.node_id)
    node = task_center.nodes.get(node_key(core_id, node_id))
    if (
        node is None
        or _node_is_config_tombstone(node.key)
        or not core_registry.has_configured_node(core_id, node_id)
    ):
        raise HTTPException(status_code=404, detail="node not found")
    if _live_session_is_active():
        raise HTTPException(status_code=409, detail="live preview is active")
    if not bool(node.status):
        raise HTTPException(status_code=409, detail="node is not running")
    if core_id not in _connected_non_test_core_ids():
        raise HTTPException(status_code=409, detail="core is not connected")
    try:
        data = await _get_card_preview(core_id, node_id)
    except CardPreviewConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except asyncio.TimeoutError as error:
        raise HTTPException(status_code=504, detail="card preview request expired") from error
    except asyncio.CancelledError as error:
        if _live_session_is_active():
            raise HTTPException(status_code=409, detail="live preview is active") from error
        raise
    except Exception as error:
        log.warning(f"card preview failed for {core_id}:{node_id}: {error}")
        raise HTTPException(status_code=502, detail="card preview failed") from error
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/viewer/live")
async def start_live_preview(
    payload: LivePreviewRequest,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    global live_session, live_preview_task, live_lease_task
    core_id = _validate_core_id_for_http(payload.core_id)
    node_id = int(payload.node_id)
    node_key_value = node_key(core_id, node_id)
    node = task_center.nodes.get(node_key_value)
    if (
        node is None
        or _node_is_config_tombstone(node_key_value)
        or not core_registry.has_configured_node(core_id, node_id)
    ):
        raise HTTPException(status_code=404, detail="node not found")
    if not bool(node.status):
        raise HTTPException(status_code=409, detail="node is not running")
    if core_id not in _connected_non_test_core_ids():
        raise HTTPException(status_code=409, detail="core is not connected")
    stale_session = live_session
    if stale_session is not None and not _live_session_is_active():
        await _stop_live_session(
            str(stale_session["session_id"]),
            "lease_expired",
            only_if_invalid=True,
        )
    now = datetime.now()
    async with live_session_lock:
        if live_session is not None:
            raise HTTPException(status_code=409, detail="another live preview session is active")
        connection = core_registry.connections.get(core_id)
        capabilities = connection.capabilities if connection is not None else {}
        stream_mode = "ws" if not capabilities.get("test_mode") and capabilities.get("live_stream") == "ws" else "poll"
        input_supported = stream_mode == "ws" and bool(capabilities.get("live_input"))
        codecs = capabilities.get("live_stream_codecs")
        codec = "h264" if (
            stream_mode == "ws" and payload.preferred_codec == "h264" and isinstance(codecs, list) and "h264" in codecs
        ) else "jpeg"
        compression_mode = config.console.preview_compression_mode
        max_edge = payload.max_edge or config.console.preview_live_max_edge
        quality = payload.quality or config.console.preview_live_jpeg_quality
        session_id = token_urlsafe(24)
        session = live_session = {
            "session_id": session_id,
            "core_id": core_id,
            "node_id": node_id,
            "node_key": node_key_value,
            "state": "waiting",
            "frame_version": 0,
            "frame_data": None,
            "last_frame_at": None,
            "last_error": None,
            "lease_expires_at": now + timedelta(seconds=LIVE_PREVIEW_LEASE_SECONDS),
            "compression_mode": compression_mode,
            "max_edge": max_edge,
            "quality": quality,
            "stream_mode": stream_mode,
            "input_supported": input_supported,
            "codec": codec,
            "codec_mime": None,
            "fmp4_init": None,
            "fmp4_init_gen": 0,
            "fmp4_chunks": deque(),
            "fmp4_bytes": 0,
            "fmp4_last_seq": 0,
            "fmp4_keyframe_requested_at": None,
            "core_connection": connection,
            "started_at": now,
            "last_activity_at": None,
            "core_ws_connected": False,
            "core_ws": None,
            "core_ws_ready": False,
            "core_ws_send_lock": asyncio.Lock(),
            "viewer_ws": None,
            "viewer_ws_token": None,
            "viewer_ws_task": None,
            "viewer_ws_gen": 0,
            "viewer_input_acks": deque(maxlen=32),
            "input_rate_timestamps": deque(),
            "frame_event": asyncio.Event(),
            "capture_mode": None,
            "frame_width": None,
            "frame_height": None,
            "fps": 0.0,
            "frame_timestamps": deque(),
            "stream_stats": None,
        }
        if stream_mode == "poll":
            live_preview_task = asyncio.create_task(_live_preview_loop(session_id))
        live_lease_task = asyncio.create_task(_live_preview_watchdog(session_id))
        response = _live_session_status(session)
    _cancel_card_preview_tasks()
    _cancel_preview_captures("live preview started", kind="card")
    _wake_preview_worker("live_preview_started")
    if stream_mode == "ws":
        try:
            start = {
                "session_id": session_id,
                "node_id": node_id,
                "max_edge": max_edge,
                "quality": quality,
                "compression_mode": compression_mode,
                "max_fps": 8.0,
            }
            if codec == "h264":
                start["codec"] = codec
            await _send_live_control(connection, "live.start", start)
        except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect) as error:
            await _stop_live_session(session_id, "core_offline")
            raise HTTPException(status_code=502, detail="failed to start core live stream") from error
        if live_session is not session or core_registry.connections.get(core_id) is not connection:
            await _stop_live_session(session_id, "core_offline")
            raise HTTPException(status_code=409, detail="core live stream is no longer active")
    return response or {}


@router.post("/viewer/live/{session_id}/ping")
async def ping_live_preview(
    session_id: str,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    expired = False
    response: dict[str, Any] | None = None
    async with live_session_lock:
        if not _live_session_matches(session_id) or live_session is None:
            raise _live_session_missing_error(session_id)
        now = datetime.now()
        lease_expires_at = live_session.get("lease_expires_at")
        if not isinstance(lease_expires_at, datetime) or lease_expires_at <= now:
            expired = True
        else:
            live_session["lease_expires_at"] = now + timedelta(seconds=LIVE_PREVIEW_LEASE_SECONDS)
            response = _live_session_status(live_session)
    if expired:
        stopped = await _stop_live_session(session_id, "lease_expired", only_if_invalid=True)
        if stopped is not None:
            raise HTTPException(status_code=410, detail="live preview session has expired")
        current_status = _live_session_status()
        if current_status is not None and current_status["session_id"] == session_id:
            return current_status
        raise _live_session_missing_error(session_id)
    return response or {}


@router.get("/viewer/live/{session_id}/frame")
async def get_live_preview_frame(
    session_id: str,
    _: None = Depends(_require_auth),
) -> Response:
    if not _live_session_matches(session_id) or live_session is None:
        raise _live_session_missing_error(session_id)
    if not _live_session_is_active():
        stopped = await _stop_live_session(session_id, "lease_expired", only_if_invalid=True)
        if stopped is not None:
            raise HTTPException(status_code=410, detail="live preview session has expired")
        if not _live_session_matches(session_id):
            raise _live_session_missing_error(session_id)
    session = live_session
    if session is not None and session.get("codec") == "h264":
        raise HTTPException(status_code=409, detail="live session uses h264 stream")
    data = session.get("frame_data") if session is not None else None
    if not isinstance(data, bytes) or not data:
        raise HTTPException(status_code=404, detail="live preview frame is not available")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.delete("/viewer/live/{session_id}")
async def stop_live_preview(
    session_id: str,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    status = await _stop_live_session(session_id, "closed")
    if status is None:
        raise _live_session_missing_error(session_id)
    return status


def _live_ws_json(message: dict[str, Any]) -> dict[str, Any] | None:
    text = message.get("text")
    try:
        if (
            not isinstance(text, str) or len(text) > LIVE_STREAM_TEXT_MAX_BYTES
            or len(text.encode("utf-8")) > LIVE_STREAM_TEXT_MAX_BYTES
        ):
            return None
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


async def _live_ws_hello(websocket: WebSocket) -> dict[str, Any]:
    try:
        async with asyncio.timeout(CORE_WS_HELLO_TIMEOUT_SECONDS):
            return _live_ws_json(await websocket.receive()) or {}
    except (TimeoutError, WebSocketDisconnect):
        return {}


def _live_input_identity(payload: dict[str, Any]) -> dict[str, Any]:
    identity = {}
    if type(input_id := payload.get("id")) is int and 1 <= input_id <= 2_147_483_647:
        identity["id"] = input_id
    if (action := payload.get("action")) in ("tap", "swipe", "key"):
        identity["action"] = action
    return identity


def _sanitize_live_input(payload: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any] | None:
    if (action := identity.get("action")) is None or ("id" in payload and "id" not in identity):
        return None
    if action == "key":
        key = payload.get("key")
        return {**identity, "key": key} if isinstance(key, str) and key in LIVE_INPUT_KEYCODES else None

    fields = ("x", "y") if action == "tap" else ("x1", "y1", "x2", "y2")
    coordinates = {field: payload.get(field) for field in fields}
    # Both comparisons reject NaN and infinity without converting oversized integers to float.
    if not all(type(value) in (int, float) and 0.0 <= value <= 1.0 for value in coordinates.values()):
        return None
    if action == "swipe":
        duration = payload.get("duration_ms", 200)
        if type(duration) is not int or not 50 <= duration <= 2000:
            return None
        coordinates["duration_ms"] = duration
    return {**identity, **coordinates}


def _sanitize_live_input_ack(payload: dict[str, Any]) -> dict[str, Any] | None:
    identity = _live_input_identity(payload)
    if (action := identity.get("action")) is None or type(ok := payload.get("ok")) is not bool:
        return None
    ack = {**identity, "ok": ok}
    if ok and action == "key":
        if isinstance(key := payload.get("key"), str) and key in LIVE_INPUT_KEYCODES:
            ack["key"] = key
    elif ok:
        for field in ("x", "y"):
            if type(value := payload.get(field)) is int and 0 <= value <= 4096:
                ack[field] = value
    elif isinstance(error := payload.get("error"), str):
        ack["error"] = error[:256]
    return ack


def _queue_live_input_ack(session: dict[str, Any], viewer_gen: int, ack: dict[str, Any]) -> None:
    session["viewer_input_acks"].append((viewer_gen, {"type": "input.ack", **ack}))
    session["frame_event"].set()


def _live_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    # Read SOF before scan data; JPEG dimensions do not require decoding the image.
    offset = 2
    while offset + 3 < len(data) and data[offset] == 0xFF:
        offset += 1
        if data[offset] == 0xFF:
            continue
        marker = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 3], "big")
        if marker in (0xDA, 0xD9) or length < 2 or offset + 1 + length > len(data):
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and length >= 8:
            height = int.from_bytes(data[offset + 4:offset + 6], "big")
            width = int.from_bytes(data[offset + 6:offset + 8], "big")
            return (width, height) if 1 <= width <= 4096 and 1 <= height <= 4096 else None
        offset += 1 + length
    return None


def _sanitize_live_stream_stats(payload: dict[str, Any]) -> dict[str, Any] | None:
    def _non_neg_float(key: str, limit: float = 60_000.0) -> float | None:
        val = payload.get(key)
        if type(val) not in (int, float) or not (0.0 <= val <= limit):
            return None
        return round(float(val), 1)

    def _non_neg_int(key: str, limit: int = 100_000) -> int | None:
        val = payload.get(key)
        if type(val) is not int or not (0 <= val <= limit):
            return None
        return val

    capture_ms = _non_neg_float("capture_ms")
    encode_ms = _non_neg_float("encode_ms")
    send_ms = _non_neg_float("send_ms")
    avg_kb = _non_neg_float("avg_kb", limit=32_768.0)
    captured = _non_neg_int("captured")
    sent = _non_neg_int("sent")
    skipped_static = _non_neg_int("skipped_static")
    bitrate_kb_s = _non_neg_float("bitrate_kb_s", limit=100_000.0)
    if None in (capture_ms, encode_ms, send_ms, avg_kb, captured, sent, skipped_static):
        return None
    if "bitrate_kb_s" in payload and bitrate_kb_s is None:
        return None
    return {
        "capture_ms": capture_ms,
        "encode_ms": encode_ms,
        "send_ms": send_ms,
        "captured": captured,
        "sent": sent,
        "skipped_static": skipped_static,
        "avg_kb": avg_kb,
        "bitrate_kb_s": bitrate_kb_s,
    }


def _set_live_fmp4_init(session: dict[str, Any], data: bytes | None, init_gen: int = 0) -> None:
    session["fmp4_init"] = data
    session["fmp4_init_gen"] = init_gen
    session["fmp4_chunks"].clear()
    session["fmp4_bytes"] = 0


def _accept_live_fmp4(session: dict[str, Any], data: bytes) -> None:
    packet = parse_ldmp_packet(data, max_bytes=PREVIEW_UPLOAD_MAX_BYTES)
    if packet.kind == LDMP_INIT:
        _set_live_fmp4_init(session, data, packet.init_gen)
        session["frame_event"].set()
        return
    if session["fmp4_init"] is None or packet.init_gen != session["fmp4_init_gen"]:
        raise ValueError("LDMP media does not match the current init segment")
    if packet.seq <= session["fmp4_last_seq"]:
        raise ValueError("LDMP media sequence is out of order")
    chunks = session["fmp4_chunks"]
    chunks.append((packet.seq, packet.kind == LDMP_KEYFRAME, packet.init_gen, data))
    session["fmp4_last_seq"] = packet.seq
    total = session["fmp4_bytes"] + len(data)
    while len(chunks) > LIVE_FMP4_MAX_CHUNKS or total > LIVE_FMP4_MAX_BYTES:
        total -= len(chunks.popleft()[3])
    session["fmp4_bytes"] = total
    _mark_live_frame(session)


def _accept_live_meta(session: dict[str, Any], payload: dict[str, Any]) -> None:
    capture_mode, codec, mime = (payload.get(key) for key in ("capture_mode", "codec", "codec_mime"))
    width, height = payload.get("width"), payload.get("height")
    if capture_mode not in ("raw", "fallback_png", "h264"):
        return
    if "codec" in payload and codec not in ("jpeg", "h264"):
        return
    if "codec_mime" in payload and not (
        isinstance(mime, str) and len(mime) <= 64 and mime.isprintable() and mime.isascii()
        and re.fullmatch(r'video/mp4;\s*codecs="avc1\.[0-9a-fA-F]{6}"', mime)
    ):
        return
    for field, value in (("width", width), ("height", height)):
        if field in payload and not (type(value) is int and 1 <= value <= 4096):
            return
    current_codec = session["codec"]
    if current_codec == "jpeg" and (codec == "h264" or capture_mode == "h264"):
        return
    if current_codec == "h264":
        if codec == "jpeg":
            _set_live_fmp4_init(session, None)
            session["codec"] = "jpeg"
            session["codec_mime"] = None
        elif capture_mode == "h264" and mime is not None:
            # New metadata precedes its init; old fragments must not follow the new status.
            _set_live_fmp4_init(session, None)
            session["codec_mime"] = mime
    session["capture_mode"] = capture_mode
    if width is not None:
        session["frame_width"] = width
    if height is not None:
        session["frame_height"] = height
    session["frame_event"].set()


def _live_core_ws_is_current(session: dict[str, Any], websocket: WebSocket) -> bool:
    connection = session["core_connection"]
    return (
        live_session is session
        and session["core_ws"] is websocket
        and core_registry.connections.get(session["core_id"]) is connection
        and connection.revoked_reason is None
        and _live_session_is_active()
        and not _live_stop_condition_still_applies("node_stopped", session)
    )


@router.websocket("/cores/{core_id}/nodes/{node_id}/live-stream")
async def core_live_stream(websocket: WebSocket, core_id: str, node_id: int) -> None:
    await websocket.accept()
    hello = await _live_ws_hello(websocket)
    session_id, token = hello.get("session_id"), hello.get("token")
    if not (
        hello.get("type") == "live.hello" and hello.get("core_id") == core_id
        and isinstance(session_id, str) and isinstance(token, str) and token.isascii()
    ):
        await _close_live_ws(websocket, 1008)
        return

    async with live_session_lock:
        current = live_session
        session = None
        if (
            current is not None and _live_session_matches(session_id, core_id=core_id, node_id=node_id)
            and _live_session_is_active() and current["stream_mode"] == "ws" and current["core_ws"] is None
            and core_registry.connections.get(core_id) is current["core_connection"]
            and current["core_connection"].revoked_reason is None
            and not _live_stop_condition_still_applies("node_stopped", current)
            and core_registry.has_configured_node(core_id, node_id)
            and core_registry.authenticate(core_id, token)
        ):
            session = current
            session["core_ws"] = websocket
            session["core_ws_connected"] = True
    if session is None:
        await _close_live_ws(websocket, 1008)
        return

    disconnected = False
    try:
        async with session["core_ws_send_lock"]:
            async with asyncio.timeout(1.0):
                await websocket.send_json({"type": "live.hello.ok"})
        async with live_session_lock:
            if live_session is session and session["core_ws"] is websocket:
                session["core_ws_ready"] = True
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                disconnected = True
                break
            if not _live_core_ws_is_current(session, websocket):
                break
            data = message.get("bytes")
            if data is not None:
                try:
                    if not 0 < len(data) <= PREVIEW_UPLOAD_MAX_BYTES:
                        raise ValueError("live frame length is invalid")
                    if session["codec"] == "h264":
                        _accept_live_fmp4(session, data)
                        continue
                    if session["compression_mode"] == "backend":
                        validate_png_ihdr_dimensions(data)
                        data = await asyncio.to_thread(
                            core_registry._normalize_preview_jpeg, data, "image/png",
                            quality=session["quality"], max_edge=session["max_edge"],
                        )
                    size = _live_jpeg_dimensions(data)
                    if size is None:
                        raise ValueError("live frame must be a JPEG with valid dimensions")
                except ValueError as error:
                    async with live_session_lock:
                        if not _live_core_ws_is_current(session, websocket):
                            break
                        session["last_error"] = str(error)
                        session["frame_event"].set()
                    continue
                if not await _set_live_session_frame(session_id, data, websocket=websocket, size=size):
                    break
            elif (payload := _live_ws_json(message)) is not None:
                width, height = payload.get("width"), payload.get("height")
                capture_mode = payload.get("capture_mode")
                async with live_session_lock:
                    if not _live_core_ws_is_current(session, websocket):
                        break
                    valid_size = type(width) is int and 1 <= width <= 4096 and type(height) is int and 1 <= height <= 4096
                    if (
                        payload.get("type") == "live.heartbeat" and session["frame_version"] > 0
                        and (
                            (session["codec"] == "h264" and capture_mode == "h264")
                            or (session["codec"] == "jpeg" and capture_mode in ("raw", "fallback_png")
                                and payload.get("skipped_static") is True and valid_size)
                        )
                    ):
                        session["last_activity_at"] = datetime.now()
                        session["capture_mode"] = capture_mode
                        if valid_size:
                            session["frame_width"], session["frame_height"] = width, height
                        session["frame_event"].set()
                    elif payload.get("type") == "live.meta":
                        _accept_live_meta(session, payload)
                    elif payload.get("type") == "live.stats":
                        stats = _sanitize_live_stream_stats(payload)
                        if stats is not None:
                            session["stream_stats"] = stats
                            session["frame_event"].set()
                    elif payload.get("type") == "live.input.ack":
                        viewer_gen = payload.get("viewer_gen")
                        if (
                            session["input_supported"] and session["viewer_ws"] is not None
                            and session["viewer_ws_token"] in active_auth_tokens
                            and type(viewer_gen) is int and viewer_gen == session["viewer_ws_gen"]
                            and (ack := _sanitize_live_input_ack(payload)) is not None
                        ):
                            _queue_live_input_ack(session, viewer_gen, ack)
                    elif payload.get("type") == "live.error" and isinstance(error := payload.get("error"), str):
                        session["last_error"] = error
                        session["frame_event"].set()
    except (TimeoutError, WebSocketDisconnect, OSError, RuntimeError):
        pass
    finally:
        async with live_session_lock:
            owns_stream = live_session is session and session["core_ws"] is websocket
            if owns_stream:
                session["core_ws"] = None
                session["core_ws_connected"] = False
                session["core_ws_ready"] = False
        if owns_stream:
            reason = "core_offline" if _live_stop_condition_still_applies("core_offline", session) else "core_stream_closed"
            await _stop_live_session(session_id, reason)
        if not disconnected:
            await _close_live_ws(websocket)


async def _request_live_keyframe(session: dict[str, Any]) -> None:
    connection = session["core_connection"]
    if live_session is not session or core_registry.connections.get(session["core_id"]) is not connection:
        return
    try:
        await _send_live_control(connection, "live.keyframe", {"session_id": session["session_id"]})
    except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
        # The viewer can still recover on the next natural IDR, or reconnect on timeout.
        pass


async def _send_live_viewer(websocket: WebSocket, session: dict[str, Any], token: str) -> None:
    event = session["frame_event"]
    viewer_gen = session["viewer_ws_gen"]
    last_status = None
    frame_version = 0
    sent_init_gen = 0
    next_seq: int | None = None
    keyframe_requested_at: float | None = None

    def still_current() -> bool:
        return (
            live_session is session and _live_session_is_active()
            and session["viewer_ws"] is websocket and session["viewer_ws_gen"] == viewer_gen
            and token in active_auth_tokens
        )

    try:
        while True:
            if token not in active_auth_tokens or session["viewer_ws"] is not websocket:
                return
            if live_session is not session or not _live_session_is_active():
                async with asyncio.timeout(2.0):
                    await websocket.send_json({"type": "ended", "reason": session.get("ended_reason", "lease_expired")})
                return
            event.clear()
            status = _live_session_status(session)
            codec = status["codec"]
            is_h264 = codec == "h264"
            data = session["frame_data"]
            if is_h264:
                init = session["fmp4_init"]
                init_gen = session["fmp4_init_gen"]
                chunks = tuple(session["fmp4_chunks"])
            if status != last_status and (is_h264 or last_status is None or codec != last_status["codec"]):
                async with asyncio.timeout(2.0):
                    await websocket.send_json({"type": "status", "payload": status})
                last_status = status
            if not still_current() or session.get("codec", "jpeg") != codec:
                continue

            acks = tuple(session["viewer_input_acks"])
            session["viewer_input_acks"].clear()
            for generation, ack in acks:
                if not still_current():
                    break
                if generation == viewer_gen:
                    async with asyncio.timeout(2.0):
                        await websocket.send_json(ack)
            if not still_current() or session.get("codec", "jpeg") != codec:
                continue

            if is_h264:
                if session["fmp4_init"] is not init:
                    continue
                if init is not None and chunks:
                    pending = ()
                    if sent_init_gen == init_gen and next_seq is not None:
                        pending = tuple(chunk for chunk in chunks if chunk[0] >= next_seq)
                        if pending and pending[0][0] != next_seq:
                            sent_init_gen = 0
                    if sent_init_gen != init_gen:
                        # A usable IDR starts a contiguous suffix of this generation.
                        head = len(chunks) - 1
                        for index in range(head, -1, -1):
                            seq, is_keyframe, generation, _ = chunks[index]
                            if generation != init_gen or (index < head and chunks[index + 1][0] != seq + 1):
                                break
                            if is_keyframe:
                                async with asyncio.timeout(2.0):
                                    await websocket.send_bytes(init)
                                sent_init_gen = init_gen
                                next_seq = seq
                                pending = chunks[index:]
                                keyframe_requested_at = None
                                break
                        if sent_init_gen != init_gen and keyframe_requested_at is None:
                            now = time.monotonic()
                            last_request = session["fmp4_keyframe_requested_at"]
                            if last_request is None or now - last_request >= LIVE_KEYFRAME_COOLDOWN_SECONDS:
                                last_request = session["fmp4_keyframe_requested_at"] = now
                                asyncio.create_task(_request_live_keyframe(session))
                            keyframe_requested_at = last_request
                    if sent_init_gen == init_gen:
                        for seq, _, _, packet in pending:
                            if not still_current() or session["fmp4_init"] is not init:
                                break
                            current_chunks = session["fmp4_chunks"]
                            if seq != next_seq or not current_chunks or current_chunks[0][0] > seq:
                                sent_init_gen = 0
                                break
                            async with asyncio.timeout(2.0):
                                await websocket.send_bytes(packet)
                            next_seq = seq + 1
                        if sent_init_gen == 0:
                            continue
                if keyframe_requested_at is not None and time.monotonic() - keyframe_requested_at >= LIVE_KEYFRAME_WAIT_SECONDS:
                    return
            else:
                if data is not None and status["frame_version"] != frame_version:
                    async with asyncio.timeout(2.0):
                        await websocket.send_bytes(data)
                    frame_version = status["frame_version"]
                if status != last_status and still_current():
                    async with asyncio.timeout(2.0):
                        await websocket.send_json({"type": "status", "payload": status})
                    last_status = status
            wait_seconds = 1.0
            if keyframe_requested_at is not None and is_h264:
                wait_seconds = min(wait_seconds, keyframe_requested_at + LIVE_KEYFRAME_WAIT_SECONDS - time.monotonic())
            try:
                async with asyncio.timeout(wait_seconds):
                    await event.wait()
            except TimeoutError:
                pass
    except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect):
        pass
    finally:
        await _close_live_ws(websocket, 1008 if token not in active_auth_tokens else 1000)


async def _receive_live_viewer(websocket: WebSocket, session: dict[str, Any], token: str) -> bool:
    while True:
        try:
            message = await websocket.receive()
        except (OSError, WebSocketDisconnect):
            return False
        if message["type"] == "websocket.disconnect":
            return False
        payload = _live_ws_json(message)
        kind = payload.get("type") if payload is not None else None
        async with live_session_lock:
            if (
                live_session is not session or session["viewer_ws"] is not websocket
                or token not in active_auth_tokens or not _live_session_is_active()
            ):
                return False
            if kind == "ping":
                session["lease_expires_at"] = datetime.now() + timedelta(seconds=LIVE_PREVIEW_LEASE_SECONDS)
                session["frame_event"].set()
            if kind == "stop":
                return True
            if kind != "input":
                continue

            viewer_gen = session["viewer_ws_gen"]
            identity = _live_input_identity(payload)
            command = _sanitize_live_input(payload, identity)
            core_ws = session["core_ws"]
            send_lock = session["core_ws_send_lock"]
            if command is None:
                error = "invalid input payload"
            else:
                timestamps = session["input_rate_timestamps"]
                now = time.monotonic()
                while timestamps and timestamps[0] <= now - 1.0:
                    timestamps.popleft()
                if len(timestamps) >= LIVE_INPUT_MAX_PER_SECOND:
                    error = "操作过于频繁"
                else:
                    timestamps.append(now)
                    if not session["input_supported"]:
                        error = "当前连接不支持实时操控"
                    elif core_ws is None or not session["core_ws_ready"] or not _live_core_ws_is_current(session, core_ws):
                        error = "发送操控指令失败"
                    else:
                        error = None
            if error is not None:
                _queue_live_input_ack(session, viewer_gen, {**identity, "ok": False, "error": error})
                continue

        try:
            async with send_lock:
                if (
                    live_session is not session or session["viewer_ws"] is not websocket
                    or session["viewer_ws_gen"] != viewer_gen or token not in active_auth_tokens
                ):
                    return False
                if session["core_ws_ready"] and _live_core_ws_is_current(session, core_ws):
                    async with asyncio.timeout(1.0):
                        await core_ws.send_json({"type": "live.input", "viewer_gen": viewer_gen, **command})
                    continue
        except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect) as error:
            log.warning(f"live input forwarding failed for {session['node_key']}: {error}")
        async with live_session_lock:
            if (
                live_session is session and session["viewer_ws"] is websocket and session["viewer_ws_gen"] == viewer_gen
                and token in active_auth_tokens and _live_session_is_active()
            ):
                _queue_live_input_ack(session, viewer_gen, {**identity, "ok": False, "error": "发送操控指令失败"})


@router.websocket("/viewer/live/{session_id}/ws")
async def viewer_live_stream(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    hello = await _live_ws_hello(websocket)
    token = hello.get("token")
    if hello.get("type") != "auth" or not isinstance(token, str) or not token:
        await _close_live_ws(websocket, 1008)
        return
    async with live_session_lock:
        current = live_session
        session = None
        if (
            current is not None and _live_session_matches(session_id) and _live_session_is_active()
            and token in active_auth_tokens
        ):
            session = current
            session["viewer_ws"] = websocket
            session["viewer_ws_token"] = token
            session["viewer_ws_gen"] += 1
            session["viewer_input_acks"].clear()
            session["frame_event"].set()  # Wake the previous sender so it can close its own socket.
            sender = asyncio.create_task(_send_live_viewer(websocket, session, token))
            session["viewer_ws_task"] = sender
    if session is None:
        await _close_live_ws(websocket, 1008)
        return

    receiver = asyncio.create_task(_receive_live_viewer(websocket, session, token))
    try:
        done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
        if receiver in done and receiver.result():
            await _stop_live_session(session_id, "closed", requesting_viewer=(websocket, token))
    finally:
        for task in (sender, receiver):
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(sender, receiver, return_exceptions=True)
        finally:
            async with live_session_lock:
                if session["viewer_ws"] is websocket:
                    session["viewer_ws"] = None
                    session["viewer_ws_token"] = None
                    session["viewer_ws_task"] = None
                    session["viewer_input_acks"].clear()


@router.post("/auth/login")
async def login(payload: LoginRequest, request: Request) -> dict[str, bool | str]:
    client_key = _login_client_key(request)
    authenticated, retry_after = _evaluate_login_attempt(client_key, payload.username, payload.password)
    if authenticated:
        token = token_urlsafe(32)
        active_auth_tokens.add(token)
        return {"ok": True, "token": token}
    if retry_after:
        raise _login_throttled_error(retry_after)
    raise HTTPException(status_code=401, detail="invalid credentials")


@router.post("/auth/session")
async def auth_session(payload: SessionRequest) -> dict[str, bool]:
    if payload.token in active_auth_tokens:
        return {"ok": True}
    raise HTTPException(status_code=401, detail="invalid session")


@router.post("/auth/logout")
async def logout(payload: SessionRequest) -> dict[str, bool]:
    active_auth_tokens.discard(payload.token)
    return {"ok": True}


@router.get("/dashboard/status")
async def dashboard_status(_: None = Depends(_require_auth)) -> dict[str, Any]:
    async def build_snapshot() -> dict[str, Any]:
        daily = await asyncio.to_thread(task_center.metrics.get_daily)
        return task_center.get_dashboard_status(daily=daily)

    status = await read_aggregation_limiter.run(
        "dashboard_status",
        lambda: read_snapshot_cache.get("dashboard", build_snapshot),
    )
    status["event_store_healthy"] = bool(_event_store_health_snapshot()["healthy"])
    status["poll_interval_seconds"] = config.console.poll_interval_seconds
    return status


@router.get("/dashboard/scheduler-preview")
async def dashboard_scheduler_preview(_: None = Depends(_require_auth)) -> dict[str, Any]:
    return task_center.preview_scheduler()


@router.get("/dashboard/preview-health")
async def dashboard_preview_health(_: None = Depends(_require_auth)) -> dict[str, Any]:
    return {
        "generated_at": datetime.now().isoformat(),
        "stale_after_seconds": _preview_stale_after_seconds(),
        "worker": preview_worker_status(),
        "preview_history_index": preview_history_index_status(),
        "nodes": [_preview_health_for_node(node) for node in _configured_preview_nodes()],
    }


@router.get("/dashboard/stuck-previews")
async def dashboard_stuck_previews(
    day: str | None = None,
    start_day: str | None = None,
    end_day: str | None = None,
    summary: bool = False,
    limit: int = STUCK_PREVIEW_PAGE_LIMIT_DEFAULT,
    cursor: str | None = None,
    event_types: str | None = None,
    node_key: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    return await read_aggregation_limiter.run(
        "stuck_previews_summary" if summary else "stuck_previews",
        lambda: asyncio.to_thread(
            _stuck_preview_dashboard_response,
            day,
            start_day,
            end_day,
            summary,
            limit,
            cursor,
            event_types,
            node_key,
        ),
    )


@router.get("/dashboard/events")
async def dashboard_events(
    limit: int = 100,
    category: str | None = None,
    severity: str | None = None,
    core_id: str | None = None,
    node_id: int | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    cursor: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    parsed_start_at = _parse_iso_datetime(start_at) if start_at else None
    parsed_end_at = _parse_iso_datetime(end_at) if end_at else None
    if start_at and parsed_start_at is None:
        raise HTTPException(status_code=400, detail="invalid start_at")
    if end_at and parsed_end_at is None:
        raise HTTPException(status_code=400, detail="invalid end_at")
    if parsed_start_at is not None and parsed_end_at is not None and parsed_start_at > parsed_end_at:
        raise HTTPException(status_code=400, detail="start_at must be before end_at")
    bounded_limit = max(1, min(1000, int(limit)))
    probe_limit = bounded_limit + 1
    before: str | None = None
    before_id: int | None = None
    if cursor is not None:
        try:
            raw = cursor.encode("ascii")
            if b"+" in raw or b"/" in raw:
                raise ValueError("cursor must be URL safe")
            payload = json.loads(base64.b64decode(raw + b"=" * (-len(raw) % 4), altchars=b"-_", validate=True))
            if not isinstance(payload, dict) or set(payload) != {"created_at", "id"}:
                raise ValueError("invalid cursor payload")
            before, before_id = payload["created_at"], payload["id"]
            if _parse_iso_datetime(before) is None or type(before_id) is not int or not 0 < before_id <= 2**63 - 1:
                raise ValueError("invalid cursor position")
        except (ValueError, UnicodeError, binascii.Error) as error:
            raise HTTPException(status_code=422, detail="invalid cursor") from error
    filters = dict(
        category=category, severity=severity, core_id=core_id, node_id=node_id,
        start_at=parsed_start_at, end_at=parsed_end_at,
    )

    def load_page() -> tuple[list[dict[str, Any]], int]:
        return (
            operational_events.list(limit=probe_limit, max_limit=probe_limit, before=before, before_id=before_id, **filters),
            operational_events.count(**filters),
        )

    rows, total_count = await read_aggregation_limiter.run(
        "dashboard_events", lambda: asyncio.to_thread(load_page),
    )
    events = rows[:bounded_limit]
    has_more = len(rows) > bounded_limit
    next_cursor = None
    if has_more:
        last = events[-1]
        payload = json.dumps({"created_at": last["created_at"], "id": last["id"]}, separators=(",", ":"))
        next_cursor = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    return {
        "events": events,
        "limit": bounded_limit,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "total_count": total_count,
        "start_at": parsed_start_at.isoformat() if parsed_start_at else None,
        "end_at": parsed_end_at.isoformat() if parsed_end_at else None,
    }


@router.get("/metrics/daily")
async def daily_metrics(day: str | None = None, _: None = Depends(_require_auth)) -> dict[str, Any]:
    return await read_aggregation_limiter.run(
        "daily_metrics",
        lambda: asyncio.to_thread(task_center.get_daily_metrics, day),
    )


@router.get("/metrics/runtime")
async def runtime_metrics(
    range_name: str = Query("day", alias="range"),
    day: str | None = None,
    month: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    try:
        return await read_aggregation_limiter.run(
            "runtime_metrics",
            lambda: asyncio.to_thread(task_center.get_runtime_metrics, range_name=range_name, day=day, month=month),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


async def _run_node_action(
    core_id: str,
    node_id: int,
    action: str,
    operation: Callable[[], Any],
    *,
    invalidate_cache: bool,
    wake_preview: bool = False,
) -> dict[str, Any]:
    try:
        result = operation()
        if inspect.isawaitable(result):
            result = await result
    except TaskCenterStoppingError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except KeyError as error:
        _record_event(
            category="node",
            action=f"{action}_failed",
            message=f"node {core_id}:{node_id} {action} failed: {error}",
            severity="warning",
            core_id=core_id,
            node_id=node_id,
            node_key_value=node_key(core_id, node_id),
        )
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RemoteCoreError as error:
        _record_event(
            category="node",
            action=f"{action}_failed",
            message=f"node {core_id}:{node_id} {action} failed: {error}",
            severity="warning",
            core_id=core_id,
            node_id=node_id,
            node_key_value=node_key(core_id, node_id),
        )
        raise HTTPException(status_code=503, detail=str(error)) from error

    if invalidate_cache:
        _invalidate_read_snapshot_cache()
    action_messages = {
        "launch": "manually launched",
        "quit": "manually quit",
        "reboot": "manually rebooted",
        "tap": "manually tapped",
        "screenshot": "screenshot requested",
    }
    _record_event(
        category="node",
        action=action,
        message=f"node {core_id}:{node_id} {action_messages[action]}",
        core_id=core_id,
        node_id=node_id,
        node_key_value=node_key(core_id, node_id),
    )
    if wake_preview:
        _wake_preview_worker(f"manual_{action}")
    return result


async def _launch_node_action(
    core_id: str,
    node_id: int,
    payload: ModeRequest | None,
) -> dict[str, Any]:
    mode = payload.mode if payload and payload.mode else Mode.Run
    return await _run_node_action(
        core_id,
        node_id,
        "launch",
        lambda: task_center.launch_node(node_id, mode=mode, core_id=core_id),
        invalidate_cache=True,
        wake_preview=True,
    )


async def _quit_node_action(
    core_id: str,
    node_id: int,
    payload: ModeRequest | None,
) -> dict[str, Any]:
    mode = payload.mode if payload and payload.mode else Mode.Quit_Good
    return await _run_node_action(
        core_id,
        node_id,
        "quit",
        lambda: task_center.quit_node(node_id, mode=mode, core_id=core_id),
        invalidate_cache=True,
    )


async def _reboot_node_action(
    core_id: str,
    node_id: int,
    payload: ModeRequest | None,
) -> dict[str, Any]:
    mode = payload.mode if payload and payload.mode else Mode.ReBoot
    return await _run_node_action(
        core_id,
        node_id,
        "reboot",
        lambda: task_center.reboot_node(node_id, mode=mode, core_id=core_id),
        invalidate_cache=True,
    )


async def _tap_node_action(core_id: str, node_id: int, payload: TapRequest) -> dict[str, Any]:
    return await _run_node_action(
        core_id,
        node_id,
        "tap",
        lambda: task_center.click_node(node_id, payload.x, payload.y, core_id=core_id),
        invalidate_cache=False,
    )


async def _screenshot_node_action(
    core_id: str,
    node_id: int,
    screenshot_name: str | None,
) -> dict[str, Any]:
    if screenshot_name is not None:
        paths = _configured_core_paths(core_id)
        if paths is None and core_id == "default":
            paths = config.paths
        screenshot_name, _ = _validate_screenshot_name_for_http(screenshot_name, paths)
    return await _run_node_action(
        core_id,
        node_id,
        "screenshot",
        lambda: task_center.screenshot_node(node_id, screenshot_name, core_id=core_id),
        invalidate_cache=True,
    )


async def _remote_command_output(operation: Callable[[], Any]) -> Any:
    try:
        result = operation()
        if inspect.isawaitable(result):
            result = await result
        return result
    except RemoteCoreError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.post("/commands/globalsetting")
async def apply_globalsetting(_: None = Depends(_require_auth)) -> dict[str, str | None]:
    output = await _remote_command_output(remote_commands.globalsetting)
    return {"output": output}


@router.post("/commands/sort-window")
async def sort_window(_: None = Depends(_require_auth)) -> dict[str, str | None]:
    output = await _remote_command_output(remote_commands.sort_window)
    return {"output": output}


@router.post("/emulators/{index}/launch")
async def launch_emulator(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _launch_node_action("default", index, payload)


@router.post("/emulators/{index}/quit")
async def quit_emulator(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _quit_node_action("default", index, payload)


@router.post("/emulators/{index}/reboot")
async def reboot_emulator(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _reboot_node_action("default", index, payload)


@router.post("/emulators/{index}/tap")
async def tap_emulator(index: int, payload: TapRequest) -> dict[str, Any]:
    return await _tap_node_action("default", index, payload)


@router.post("/emulators/{index}/screenshot")
async def screenshot_emulator(index: int, screenshot_name: str | None = None) -> dict[str, Any]:
    return await _screenshot_node_action("default", index, screenshot_name)


@router.post("/emulators/quitall")
async def quit_all_emulators() -> dict[str, str | None]:
    output = await _remote_command_output(lambda: remote_commands.quitall("default"))
    return {"output": output}


@router.get("/emulators/running")
async def get_running_emulators() -> dict[str, list[int] | bool]:
    running_list = await _remote_command_output(lambda: remote_commands.get_running_list("default"))
    return {"running": running_list}


@router.get("/nodes")
async def list_nodes() -> dict[str, list[dict[str, Any]]]:
    async def build_snapshot() -> list[dict[str, Any]]:
        daily = await asyncio.to_thread(task_center.metrics.get_daily)
        return task_center.list_nodes(daily=daily)

    nodes = await read_aggregation_limiter.run(
        "nodes",
        lambda: read_snapshot_cache.get("nodes", build_snapshot),
    )
    return {"nodes": nodes}


@router.post("/nodes")
async def add_node(payload: AddNodeRequest) -> dict[str, Any]:
    try:
        windows = (
            [window.to_runtime_window() for window in payload.runtime_windows]
            if payload.runtime_windows is not None
            else None
        )
        result = await task_center.add_node(payload.index, runtime_windows=windows)
        _invalidate_read_snapshot_cache()
        return result
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/cores/{core_id}/nodes/{node_id}/preview")
async def upload_node_preview(
    core_id: str,
    node_id: int,
    request: Request,
    x_core_token: str | None = Header(default=None),
    x_preview_captured_at: str | None = Header(default=None),
    x_preview_kind: str | None = Header(default=None),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)

    def validate_upload() -> None:
        if not core_registry.authenticate(core_id, x_core_token or ""):
            raise HTTPException(status_code=401, detail="invalid core token")
        if (
            _node_is_config_tombstone(node_key(core_id, node_id))
            or not core_registry.has_configured_node(core_id, node_id)
        ):
            raise HTTPException(status_code=404, detail="node not found")

    validate_upload()
    data = await _read_limited_request_body(request, PREVIEW_UPLOAD_MAX_BYTES)
    if not data:
        raise HTTPException(status_code=422, detail="preview body is empty")
    content_type = request.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip().lower()
    captured_at = _parse_iso_datetime(x_preview_captured_at) if x_preview_captured_at else None
    if x_preview_captured_at and captured_at is None:
        raise HTTPException(status_code=422, detail="invalid preview captured time")
    event_preview = (x_preview_kind or "").strip().lower() == "event"
    try:
        path = await core_registry.save_preview(
            core_id,
            node_id,
            data,
            content_type=content_type,
            captured_at=captured_at,
            event_preview=event_preview,
            validate_upload=validate_upload,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"ok": True, "path": str(path)}


@router.post("/cores/{core_id}/nodes/{node_id}/live-preview")
async def upload_live_node_preview(
    core_id: str,
    node_id: int,
    request: Request,
    x_core_token: str | None = Header(default=None),
    x_preview_capture_id: str | None = Header(default=None),
    x_live_session_id: str | None = Header(default=None),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    capture_id = str(x_preview_capture_id or "")
    session_id = str(x_live_session_id or "")
    if not core_registry.authenticate(core_id, x_core_token or ""):
        raise HTTPException(status_code=401, detail="invalid core token")
    if (
        _node_is_config_tombstone(node_key(core_id, node_id))
        or not core_registry.has_configured_node(core_id, node_id)
    ):
        raise HTTPException(status_code=404, detail="node not found")
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", capture_id):
        raise HTTPException(status_code=422, detail="preview capture id is invalid")
    with preview_capture_lock:
        capture = pending_preview_captures.get(capture_id)
    if capture is None:
        raise HTTPException(status_code=410, detail="preview capture has expired")
    if capture.get("core_id") != core_id or int(capture.get("node_id") or 0) != int(node_id):
        raise HTTPException(status_code=409, detail="preview capture target does not match")
    capture_kind = str(capture.get("kind") or "")
    expected_session_id = str(capture.get("session_id") or "")
    if capture_kind == "live":
        if not expected_session_id:
            raise HTTPException(status_code=409, detail="live preview capture is missing its session binding")
        if not session_id or not compare_digest(expected_session_id, session_id):
            raise HTTPException(status_code=409, detail="live preview session does not match")
        if not _live_session_matches(session_id, core_id=core_id, node_id=node_id) or not _live_session_is_active():
            raise HTTPException(status_code=410, detail="live preview session has expired")
    elif capture_kind == "card":
        if expected_session_id or session_id:
            raise HTTPException(status_code=409, detail="card preview must not include a live session")
    else:
        raise HTTPException(status_code=409, detail="preview capture type does not match")
    if time.monotonic() >= float(capture.get("deadline_monotonic") or 0):
        _discard_preview_capture(capture_id, "preview capture expired")
        raise HTTPException(status_code=410, detail="preview capture has expired")
    data = await _read_limited_request_body(request, PREVIEW_UPLOAD_MAX_BYTES)
    if not data:
        raise HTTPException(status_code=422, detail="live preview body is empty")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    compression_mode = str(capture.get("compression_mode") or "")
    if compression_mode == "core":
        if (
            content_type not in {"image/jpeg", "image/jpg"}
            or not data.startswith(b"\xff\xd8")
            or not data.endswith(b"\xff\xd9")
        ):
            raise HTTPException(status_code=422, detail="core-compressed live preview must be a jpeg image")
        preview_data = data
    elif compression_mode == "backend":
        if content_type != "image/png" or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status_code=422, detail="backend-compressed live preview must be a png image")
        try:
            validate_png_ihdr_dimensions(data)
            preview_data = await asyncio.to_thread(
                core_registry._normalize_preview_jpeg,
                data,
                "image/png",
                quality=int(capture.get("preview_live_jpeg_quality") or 65),
                max_edge=int(capture.get("preview_live_max_edge") or 480),
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if not preview_data.startswith(b"\xff\xd8") or not preview_data.endswith(b"\xff\xd9"):
            raise HTTPException(status_code=422, detail="backend live preview compression did not produce jpeg")
    else:
        raise HTTPException(status_code=409, detail="preview capture compression mode does not match")
    with preview_capture_lock:
        current = pending_preview_captures.get(capture_id)
        if current is not capture or time.monotonic() >= float(capture.get("deadline_monotonic") or 0):
            raise HTTPException(status_code=410, detail="preview capture has expired")
        future = capture.get("future")
        if not isinstance(future, ConcurrentFuture) or future.done():
            raise HTTPException(status_code=409, detail="preview capture was already uploaded")
        pending_preview_captures.pop(capture_id, None)
        future.set_result(preview_data)
    return {"ok": True, "capture_id": capture_id}


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history")
async def list_core_node_preview_history(
    core_id: str,
    node_id: int,
    request: Request,
    start_ms: int | None = None,
    end_ms: int | None = None,
    limit: int = Query(2000, ge=1, le=5000),
    cursor: str | None = None,
    event_preview: bool | None = None,
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    if not request.query_params:
        items = await preview_history_limiter.run(
            "preview_history",
            lambda: asyncio.to_thread(core_registry.list_preview_history, core_id, node_id),
        )
        return {"items": items}
    start_at, end_at = _preview_history_datetime_range(start_ms, end_ms)
    try:
        return await preview_history_limiter.run(
            "preview_history_page",
            lambda: asyncio.to_thread(
                core_registry.list_preview_history_page,
                core_id,
                node_id,
                start_at=start_at,
                end_at=end_at,
                limit=limit,
                cursor=cursor,
                event_preview=event_preview,
            ),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history/summary")
async def summarize_core_node_preview_history(
    core_id: str,
    node_id: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    preset: str | None = None,
    bucket_count: int = Query(256, ge=1, le=1024),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    if preset is not None and (start_ms is not None or end_ms is not None):
        raise HTTPException(status_code=422, detail="preset cannot be combined with start_ms or end_ms")
    start_at, end_at = _preview_history_datetime_range(start_ms, end_ms)
    span = _preview_history_preset_span(preset)
    return await preview_history_limiter.run(
        "preview_history_summary",
        lambda: asyncio.to_thread(
            core_registry.preview_history_summary,
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at,
            bucket_count=bucket_count,
            span=span,
        ),
    )


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history/nearest")
async def get_nearest_core_node_preview_history(
    core_id: str,
    node_id: int,
    target_ms: int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    event_preview: bool | None = None,
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    start_at, end_at = _preview_history_datetime_range(start_ms, end_ms)
    try:
        target_at = datetime.fromtimestamp(int(target_ms) / 1000)
    except (OverflowError, OSError, ValueError) as error:
        raise HTTPException(status_code=422, detail="preview history target time is invalid") from error
    item = await preview_history_limiter.run(
        "preview_history_nearest",
        lambda: asyncio.to_thread(
            core_registry.nearest_preview_history,
            core_id,
            node_id,
            target_at,
            start_at=start_at,
            end_at=end_at,
            event_preview=event_preview,
        ),
    )
    return {"item": item}


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history/{image_id}/context")
async def get_core_node_preview_history_context(
    core_id: str,
    node_id: int,
    image_id: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
    event_preview: bool | None = None,
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    start_at, end_at = _preview_history_datetime_range(start_ms, end_ms)
    try:
        result = await preview_history_limiter.run(
            "preview_history_context",
            lambda: asyncio.to_thread(
                core_registry.preview_history_context,
                core_id,
                node_id,
                image_id,
                start_at=start_at,
                end_at=end_at,
                event_preview=event_preview,
            ),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if result is None:
        raise HTTPException(status_code=404, detail="preview history not found")
    return result


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history/{image_id}")
async def get_core_node_preview_history_image(core_id: str, node_id: int, image_id: str) -> FileResponse:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    try:
        path = await asyncio.to_thread(core_registry.preview_history_path, core_id, node_id, image_id)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if path.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="preview history not found")
    return FileResponse(
        path,
        media_type="image/png" if path.suffix.lower() == ".png" else "image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get("/cores/{core_id}/nodes/{node_id}/preview/history/{image_id}/thumbnail")
async def get_core_node_preview_history_thumbnail(core_id: str, node_id: int, image_id: str) -> FileResponse:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview history not found")
    try:
        legacy_timeline_path = core_registry.preview_history_timeline_thumbnail_path(core_id, node_id, image_id)
        thumbnail_path = core_registry.preview_history_thumbnail_path(core_id, node_id, image_id)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    path = legacy_timeline_path if legacy_timeline_path.exists() and legacy_timeline_path.is_file() else thumbnail_path
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="preview history not found")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )

@router.get("/cores/{core_id}/nodes/{node_id}/preview/latest")
async def latest_core_node_preview(core_id: str, node_id: int) -> FileResponse:
    core_id = _validate_core_id_for_http(core_id)
    if not core_registry.has_configured_node(core_id, node_id):
        raise HTTPException(status_code=404, detail="preview not found")
    path = core_registry.preview_path(core_id, node_id)
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="preview not found")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": f"public, max-age={config.console.screenshot_cache_seconds}"},
    )

@router.get("/cores/{core_id}/nodes/{node_id}")
async def get_core_node(core_id: str, node_id: int) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    node = task_center.get_node(node_id, core_id=core_id)
    if node is None:
        raise HTTPException(status_code=404, detail="node not found")
    return node


@router.get("/cores/{core_id}/nodes/{node_id}/detection-events")
async def get_core_node_detection_events(
    core_id: str,
    node_id: int,
    limit: int = Query(20, ge=1),
    before: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    bounded_limit = min(100, max(1, int(limit)))
    parsed_before = _parse_iso_datetime(before) if before else None
    if before and parsed_before is None:
        raise HTTPException(status_code=400, detail="invalid before")
    key = node_key(core_id, node_id)
    probe_events = task_center.metrics.list_detection_events(key, limit=bounded_limit + 1, before=parsed_before)
    events = probe_events[:bounded_limit]
    return {
        "core_id": core_id,
        "node_id": int(node_id),
        "node_key": key,
        "limit": bounded_limit,
        "before": parsed_before.isoformat() if parsed_before else None,
        "has_more": len(probe_events) > bounded_limit,
        "next_before": _next_before_from_events(events),
        "events": events,
    }


@router.get("/cores/{core_id}/nodes/{node_id}/events")
async def get_core_node_events(
    core_id: str,
    node_id: int,
    limit: int = Query(100, ge=1),
    before: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    parsed_before = _parse_iso_datetime(before) if before else None
    if before and parsed_before is None:
        raise HTTPException(status_code=400, detail="invalid before")
    return await read_aggregation_limiter.run(
        "node_events",
        lambda: asyncio.to_thread(_node_events_response, core_id, node_id, limit, parsed_before),
    )


@router.get("/cores/{core_id}/nodes/{node_id}/timeline/events/summary")
async def summarize_core_node_timeline_events(
    core_id: str,
    node_id: int,
    start_ms: int,
    end_ms: int,
    bucket_count: int = Query(256, ge=1, le=1024),
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    return await read_aggregation_limiter.run(
        "node_timeline_events_summary",
        lambda: asyncio.to_thread(
            _timeline_events_summary_response,
            core_id,
            node_id,
            start_ms=start_ms,
            end_ms=end_ms,
            bucket_count=bucket_count,
        ),
    )


@router.get("/cores/{core_id}/nodes/{node_id}/timeline/events")
async def get_core_node_timeline_events(
    core_id: str,
    node_id: int,
    start_ms: int,
    end_ms: int,
    limit: int = Query(TIMELINE_EVENT_PAGE_LIMIT_DEFAULT, ge=1, le=TIMELINE_EVENT_PAGE_LIMIT_MAX),
    cursor: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    return await read_aggregation_limiter.run(
        "node_timeline_events_page",
        lambda: asyncio.to_thread(
            _timeline_events_page_response,
            core_id,
            node_id,
            start_ms=start_ms,
            end_ms=end_ms,
            limit=limit,
            cursor=cursor,
        ),
    )


@router.put("/cores/{core_id}/nodes/{node_id}/runtime-windows")
async def set_core_node_runtime_windows(core_id: str, node_id: int, payload: RuntimeWindowsRequest) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _set_node_runtime_windows(core_id, node_id, payload)


@router.post("/cores/{core_id}/nodes/{node_id}/launch")
async def launch_core_node(core_id: str, node_id: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _launch_node_action(core_id, node_id, payload)


@router.post("/cores/{core_id}/nodes/{node_id}/quit")
async def quit_core_node(core_id: str, node_id: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _quit_node_action(core_id, node_id, payload)


@router.post("/cores/{core_id}/nodes/{node_id}/reboot")
async def reboot_core_node(core_id: str, node_id: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _reboot_node_action(core_id, node_id, payload)


@router.post("/cores/{core_id}/nodes/{node_id}/tap")
async def tap_core_node(core_id: str, node_id: int, payload: TapRequest) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _tap_node_action(core_id, node_id, payload)


@router.post("/cores/{core_id}/nodes/{node_id}/screenshot")
async def screenshot_core_node(core_id: str, node_id: int, screenshot_name: str | None = None) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    return await _screenshot_node_action(core_id, node_id, screenshot_name)


@router.patch("/nodes")
async def patch_nodes(payload: BatchNodeStatePatch) -> dict[str, list[dict[str, Any]]]:
    try:
        nodes = await task_center.set_nodes_state(payload.indexes, **payload.state.as_patch())
        _invalidate_read_snapshot_cache()
        return {"nodes": nodes}
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.put("/nodes/runtime-windows")
async def set_nodes_runtime_windows(payload: BulkRuntimeWindowsRequest) -> dict[str, list[dict[str, Any]]]:
    global config
    try:
        windows = (
            [window.to_runtime_window() for window in payload.runtime_windows]
            if payload.runtime_windows is not None
            else None
        )
        updates = [(target.core_id, int(target.node_id), windows) for target in payload.nodes]
        if not updates:
            raise ValueError("nodes must not be empty")
        async with config_apply_lock:
            for core_id, index, _windows in updates:
                key = node_key(core_id, index)
                if _node_is_config_tombstone(key):
                    raise KeyError(f"unknown emulator node: {key}")
            raw = load_raw_config()
            previous_raw = deepcopy(raw)
            raw["nodes"] = _update_nodes_runtime_windows_raw(raw.get("nodes"), updates)
            next_config = parse_config(raw)
            changed_fields = _changed_fields(previous_raw, raw)
            config_backups.create(previous_raw, reason="runtime_windows_saved", changed_fields=changed_fields)
            await _apply_staged_config_update_locked(
                raw,
                next_config,
                replan_reason="batch node runtime windows changed",
            )
            nodes = [
                node
                for core_id, index, _windows in updates
                if (node := task_center.get_node(index, core_id=core_id)) is not None
            ]
        _schedule_runtime_windows_reconcile("batch node runtime windows changed")
        for core_id, index, _windows in updates:
            _record_event(
                category="node",
                action="runtime_windows_saved",
                message=f"node {core_id}:{index} runtime windows saved",
                core_id=core_id,
                node_id=index,
                node_key_value=node_key(core_id, index),
                payload={"changed_fields": changed_fields, "batch": True},
            )
        _invalidate_read_snapshot_cache()
        return {"nodes": nodes}
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/nodes/{index}")
async def get_node(index: int) -> dict[str, Any]:
    node = task_center.get_node(index)
    if node is None:
        raise HTTPException(status_code=404, detail="node not found")
    return node


@router.patch("/nodes/{index}")
async def patch_node(index: int, payload: NodeConfigPatch) -> dict[str, Any]:
    try:
        result = await task_center.set_node_state(index, **payload.as_patch())
        _invalidate_read_snapshot_cache()
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.delete("/nodes/{index}")
async def remove_node(index: int, payload: RemoveNodeRequest | None = None) -> dict[str, Any]:
    try:
        quit_running = payload.quit_running if payload else False
        result = await task_center.remove_node(index, quit_running=quit_running)
        _invalidate_read_snapshot_cache()
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.put("/nodes/{index}/runtime-windows")
async def set_node_runtime_windows(index: int, payload: RuntimeWindowsRequest) -> dict[str, Any]:
    return await _set_node_runtime_windows("default", index, payload)


async def _set_node_runtime_windows(core_id: str, index: int, payload: RuntimeWindowsRequest) -> dict[str, Any]:
    global config
    try:
        windows = (
            [window.to_runtime_window() for window in payload.runtime_windows]
            if payload.runtime_windows is not None
            else None
        )
        async with config_apply_lock:
            key = node_key(core_id, index)
            if _node_is_config_tombstone(key):
                raise KeyError(f"unknown emulator node: {key}")
            raw = load_raw_config()
            nodes_raw = _update_node_runtime_windows_raw(raw.get("nodes"), core_id, index, windows)
            previous_raw = deepcopy(raw)
            raw["nodes"] = nodes_raw
            next_config = parse_config(raw)
            changed_fields = _changed_fields(previous_raw, raw)
            config_backups.create(previous_raw, reason="runtime_windows_saved", changed_fields=changed_fields)
            await _apply_staged_config_update_locked(
                raw,
                next_config,
                replan_reason=f"node {core_id}:{index} runtime windows changed",
            )
            node = task_center.get_node(index, core_id=core_id)
            if node is None:
                raise KeyError(f"unknown emulator node: {core_id}:{index}")
        _schedule_runtime_windows_reconcile(f"node {core_id}:{index} runtime windows changed")
        _record_event(
            category="node",
            action="runtime_windows_saved",
            message=f"node {core_id}:{index} runtime windows saved",
            core_id=core_id,
            node_id=index,
            node_key_value=node_key(core_id, index),
            payload={"changed_fields": changed_fields},
        )
        _invalidate_read_snapshot_cache()
        return node
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/nodes/{index}/launch")
async def launch_node(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _launch_node_action("default", index, payload)


@router.post("/nodes/{index}/quit")
async def quit_node(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _quit_node_action("default", index, payload)


@router.post("/nodes/{index}/reboot")
async def reboot_node(index: int, payload: ModeRequest | None = None) -> dict[str, Any]:
    return await _reboot_node_action("default", index, payload)


@router.post("/nodes/{index}/tap")
async def tap_node(index: int, payload: TapRequest) -> dict[str, Any]:
    return await _tap_node_action("default", index, payload)


@router.post("/nodes/{index}/screenshot")
async def screenshot_node(index: int, screenshot_name: str | None = None) -> dict[str, Any]:
    return await _screenshot_node_action("default", index, screenshot_name)


@router.get("/nodes/{index}/screenshot/latest")
async def latest_node_screenshot(index: int) -> FileResponse:
    return await latest_core_node_preview("default", index)


@router.get("/scheduler/config")
async def get_scheduler_config() -> dict[str, Any]:
    scheduler_raw = scheduler_config_to_raw(config.scheduler)
    return {
        **scheduler_raw,
        "available_priorities": _available_priorities(),
        "references": _scheduler_references(scheduler_raw, config.nodes),
        "warnings": list(config.scheduler.warnings),
    }


@router.put("/scheduler/config")
async def put_scheduler_config(payload: SchedulerConfigRequest) -> dict[str, Any]:
    scheduler_raw = payload.model_dump(exclude_none=True)
    async with config_apply_lock:
        current_raw = load_raw_config()
        current_scheduler_raw = current_raw.get("scheduler")
        if not isinstance(current_scheduler_raw, dict):
            raise HTTPException(status_code=422, detail="scheduler is required")
        _ensure_scheduler_deletions_allowed(current_scheduler_raw, scheduler_raw, current_raw.get("nodes", []))
        try:
            scheduler, warnings = validate_scheduler_raw(scheduler_raw, config.nodes, config.runtime)
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        raw = deepcopy(current_raw)
        raw["scheduler"] = scheduler_config_to_raw(scheduler)
        changed_fields = _changed_fields(current_raw, raw)
        config_backups.create(current_raw, reason="scheduler_saved", changed_fields=changed_fields)
        next_config = parse_config(raw)
        await _apply_staged_config_update_locked(raw, next_config)
    _record_event(
        category="config",
        action="scheduler_saved",
        message="scheduler config saved",
        payload={"changed_fields": changed_fields},
    )
    _invalidate_read_snapshot_cache()
    return {
        **raw["scheduler"],
        "available_priorities": _available_priorities(),
        "references": _scheduler_references(raw["scheduler"], next_config.nodes),
        "warnings": list(warnings),
    }


@router.get("/settings/config")
async def get_settings_config() -> dict[str, Any]:
    raw = load_raw_config()
    return _settings_config_response(
        raw,
        config,
        warnings=list(config.scheduler.warnings),
        restart_required=False,
        replan_required=False,
        changed_fields=[],
    )


@router.post("/settings/config/diff")
async def diff_settings_config(payload: SettingsConfigRequest, _: None = Depends(_require_auth)) -> dict[str, Any]:
    try:
        return await config_limiter.run(
            "settings_config_diff",
            lambda: asyncio.to_thread(lambda: _config_diff_response(load_raw_config(), payload.config)),
        )
    except HTTPException:
        raise
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/settings/config/backups")
async def list_settings_config_backups(
    limit: int = Query(default=50, ge=1, le=ConfigBackupStore.MAX_PAGE_LIMIT),
    cursor: str | None = Query(default=None, min_length=1, max_length=512),
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    try:
        page = await config_limiter.run(
            "settings_config_backups",
            lambda: asyncio.to_thread(config_backups.list_page, limit=limit, cursor=cursor),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {**page, "retention": config_backups.retention_policy()}


@router.get("/settings/config/backups/{backup_id}/diff")
async def diff_settings_config_backup(backup_id: str, _: None = Depends(_require_auth)) -> dict[str, Any]:
    try:
        return await config_limiter.run(
            "settings_config_backup_diff",
            lambda: asyncio.to_thread(
                lambda: _config_diff_response(
                    load_raw_config(),
                    config_backups.load(backup_id)["config"],
                    backup_id=backup_id,
                )
            ),
        )
    except HTTPException:
        raise
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/settings/config/backups/{backup_id}/restore")
async def restore_settings_config_backup(
    backup_id: str,
    payload: ConfigRestoreRequest | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    if payload is None or not payload.confirm:
        raise HTTPException(status_code=422, detail="confirm=true is required to restore a config backup")
    async with config_apply_lock:
        current_raw = load_raw_config()
        try:
            backup = config_backups.load(backup_id)
            next_config, normalized_raw, warnings, restart_required, replan_required, changed_fields = _validate_settings_raw(
                backup["config"],
                current_raw,
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        config_backups.create(current_raw, reason="before_restore", changed_fields=changed_fields)
        response = await _apply_normalized_settings_config_locked(
            normalized_raw,
            next_config,
            warnings=list(warnings),
            restart_required=restart_required,
            replan_required=replan_required,
            changed_fields=changed_fields,
            auth_session_invalidated=_auth_fields_changed(current_raw, normalized_raw),
        )
    _record_event(
        category="config",
        action="backup_restored",
        message=f"config backup restored: {backup_id}",
        payload={"backup_id": backup_id, "changed_fields": changed_fields},
    )
    return response


@router.put("/settings/config")
async def put_settings_config(payload: SettingsConfigRequest) -> dict[str, Any]:
    global config
    async with config_apply_lock:
        current_raw = load_raw_config()
        current_scheduler_raw = current_raw.get("scheduler")
        if not isinstance(current_scheduler_raw, dict):
            raise HTTPException(status_code=422, detail="scheduler is required")
        try:
            next_scheduler_raw = payload.config.get("scheduler", current_scheduler_raw)
            if isinstance(next_scheduler_raw, dict):
                next_nodes_raw = payload.config.get("nodes", current_raw.get("nodes", []))
                _ensure_scheduler_deletions_allowed(current_scheduler_raw, next_scheduler_raw, next_nodes_raw)
            next_config, normalized_raw, warnings, restart_required, replan_required, changed_fields = _validate_settings_raw(
                payload.config,
                current_raw,
            )
        except HTTPException:
            raise
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        config_backups.create(current_raw, reason="settings_saved", changed_fields=changed_fields)
        response = await _apply_normalized_settings_config_locked(
            normalized_raw,
            next_config,
            warnings=list(warnings),
            restart_required=restart_required,
            replan_required=replan_required,
            changed_fields=changed_fields,
            auth_session_invalidated=_auth_fields_changed(current_raw, normalized_raw),
        )
    _record_event(
        category="config",
        action="settings_saved",
        message="settings config saved",
        payload={"changed_fields": changed_fields},
    )
    return response


@router.post("/notifications/test-email")
async def post_notification_test_email(
    payload: NotificationTestEmailRequest,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    try:
        email_config, recipients = _validate_notification_test_email_request(payload.email, payload.recipients)
        return await notification_service.send_test_email(
            email_config=email_config,
            recipients=recipients,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _apply_config_to_runtime(next_config: AppConfig) -> tuple[CoreCredentialInvalidation, ...]:
    invalidated_credentials = core_registry.update_config(next_config)
    remote_commands.config = next_config
    remote_commands.paths = next_config.paths
    task_center.config = next_config
    task_center.runtime = next_config.runtime
    task_center.hash_list = next_config.hash_list
    task_center.click_targets = next_config.click_targets
    task_center.screenshot_detection = next_config.screenshot_detection
    for actor in task_center.actors.values():
        actor.runtime = next_config.runtime
    task_center.metrics.set_timeline_event_retention_days(next_config.console.timeline_event_retention_days)
    notification_service.update_context(
        config=next_config,
        task_center=task_center,
        operational_events=operational_events,
        event_recorder=_record_event,
    )
    # Apply retention last so a failed runtime update leaves the shared store unchanged.
    operational_events.set_timeline_event_retention_days(next_config.console.timeline_event_retention_days)
    return invalidated_credentials


async def _disconnect_invalidated_core_credentials(
    invalidations: tuple[CoreCredentialInvalidation, ...],
) -> None:
    if not invalidations:
        return
    try:
        await core_registry.disconnect_invalidated_credentials(invalidations)
    except Exception as error:
        log.warning(f"failed to disconnect invalidated core credentials: {error}")
    core_ids = tuple(dict.fromkeys(invalidation.core_id for invalidation in invalidations))
    for core_id in core_ids:
        _cancel_card_preview_tasks(core_id=core_id)
        _cancel_preview_captures("core credentials changed", core_id=core_id)
        current_live_session = live_session
        if current_live_session is None or str(current_live_session.get("core_id")) != core_id:
            continue
        connection = current_live_session.get("core_connection")
        if connection is not None and not any(item.connection is connection for item in invalidations):
            continue
        try:
            await _stop_live_session(
                str(current_live_session["session_id"]),
                "core_credentials_changed",
            )
        except Exception as error:
            log.warning(f"failed to stop invalidated core live session {core_id}: {error}")
    _invalidate_read_snapshot_cache()
    _wake_preview_worker("core_credentials_changed")


def _prune_timeline_events_after_config_commit() -> None:
    stores = (
        ("detection", task_center.metrics),
        ("operational", operational_events),
    )
    for label, store in stores:
        try:
            store.prune_timeline_events()
        except Exception as error:
            log.warning(f"failed to prune {label} timeline events after config commit: {error}")


async def _apply_staged_config_update_locked(
    normalized_raw: dict[str, Any],
    next_config: AppConfig,
    *,
    replan_reason: str = "scheduler config changed",
    request_replan: bool = True,
) -> None:
    global config, operational_events
    previous_raw = load_raw_config()
    previous_config = config
    previous_operational_events = operational_events
    prepared = task_center.prepare_config_update(next_config)
    runtime_apply_attempted = False
    invalidated_credentials: tuple[CoreCredentialInvalidation, ...] = ()
    try:
        write_raw_config(normalized_raw)
        task_center.commit_config_update(prepared)
        runtime_apply_attempted = True
        invalidated_credentials = tuple(_apply_config_to_runtime(next_config) or ())
        config = next_config
    except Exception:
        try:
            await task_center.abort_config_update(prepared)
        except Exception as abort_error:
            log.warning(f"failed to abort task center config update: {abort_error}")
        config = previous_config
        if runtime_apply_attempted:
            try:
                _apply_config_to_runtime(previous_config)
            except Exception as runtime_restore_error:
                log.warning(f"failed to restore runtime config after staged config failure: {runtime_restore_error}")
            operational_events = previous_operational_events
            try:
                notification_service.update_context(
                    config=previous_config,
                    task_center=task_center,
                    operational_events=previous_operational_events,
                    event_recorder=_record_event,
                )
            except Exception as notification_restore_error:
                log.warning(
                    "failed to restore notification context after staged config failure: "
                    f"{notification_restore_error}"
                )
        try:
            write_raw_config(previous_raw)
        except Exception as rollback_error:
            log.warning(f"failed to restore config file after staged config failure: {rollback_error}")
        raise
    await _disconnect_invalidated_core_credentials(invalidated_credentials)
    try:
        await task_center.finalize_config_update(prepared, reconcile=False)
    except Exception as finalize_error:
        log.warning(f"failed to finalize committed task center config update: {finalize_error}")
    _prune_timeline_events_after_config_commit()
    if request_replan:
        try:
            task_center.request_replan(replan_reason)
        except Exception as replan_error:
            log.warning(f"failed to request scheduler replan after config commit: {replan_error}")


async def _broadcast_core_config_updates() -> None:
    try:
        await core_registry.broadcast_core_configs()
    except Exception:
        pass


def _auth_fields_changed(current_raw: dict[str, Any], next_raw: dict[str, Any]) -> bool:
    current_console = current_raw.get("console") if isinstance(current_raw.get("console"), dict) else {}
    next_console = next_raw.get("console") if isinstance(next_raw.get("console"), dict) else {}
    current_username = str(current_console.get("auth_username", config.console.auth_username))
    next_username = str(next_console.get("auth_username", config.console.auth_username))
    current_password = str(current_console.get("auth_password", config.console.auth_password))
    next_password = str(next_console.get("auth_password", config.console.auth_password))
    return current_username != next_username or current_password != next_password


def _credentials_match(username: str, password: str) -> bool:
    expected_username = config.console.auth_username.encode("utf-8")
    expected_password = config.console.auth_password.encode("utf-8")
    username_matches = compare_digest(username.encode("utf-8"), expected_username)
    password_matches = compare_digest(password.encode("utf-8"), expected_password)
    return username_matches and password_matches


def _is_loopback_bind_host(bind_host: str) -> bool:
    normalized = bind_host.strip().removeprefix("[").removesuffix("]").casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _validate_management_credentials_for_bind(bind_host: str, username: str, password: str) -> None:
    if not bind_host.strip():
        raise ValueError("backend bind host must be propagated to the application")
    if _is_loopback_bind_host(bind_host):
        return
    weak_password = (
        len(password) < MANAGEMENT_PASSWORD_MIN_LENGTH
        or not password.strip()
        or password.isdecimal()
        or compare_digest(password.casefold().encode("utf-8"), username.casefold().encode("utf-8"))
    )
    if weak_password:
        raise ValueError(
            "non-loopback backend binding requires strong management credentials "
            f"with a password of at least {MANAGEMENT_PASSWORD_MIN_LENGTH} characters "
            "that is not numeric-only or equal to the username"
        )


def _validate_backend_startup_security() -> None:
    bind_host = os.environ.get(BACKEND_BIND_HOST_ENV, "127.0.0.1")
    try:
        _validate_management_credentials_for_bind(
            bind_host,
            config.console.auth_username,
            config.console.auth_password,
        )
    except ValueError as error:
        raise RuntimeError(str(error)) from None


def _settings_config_response(
    raw: dict[str, Any],
    app_config: AppConfig,
    *,
    warnings: list[str],
    restart_required: bool,
    replan_required: bool,
    changed_fields: list[str],
    auth_session_invalidated: bool = False,
) -> dict[str, Any]:
    editable = deepcopy(raw)
    console_raw = dict(editable.get("console", {}))
    password_configured = bool(console_raw.pop("auth_password", app_config.console.auth_password))
    notifications_raw = notification_settings_to_raw(app_config.notifications)
    notification_email_raw = dict(notifications_raw.get("email", {}))
    smtp_password_configured = bool(notification_email_raw.pop("password", app_config.notifications.email.password))
    notifications_raw["email"] = notification_email_raw
    console_raw.pop("password_configured", None)
    console_raw.pop("core_tokens", None)
    console_raw.pop("core_tokens_text", None)
    console_raw.setdefault("preview_history_limit", app_config.console.preview_history_limit)
    console_raw.setdefault("preview_event_retention_days", app_config.console.preview_event_retention_days)
    console_raw.setdefault("timeline_event_retention_days", app_config.console.timeline_event_retention_days)
    console_raw.setdefault("preview_compression_mode", app_config.console.preview_compression_mode)
    console_raw.setdefault("preview_large_max_edge", app_config.console.preview_large_max_edge)
    for legacy_key in (
        "preview_small_max_edge",
        "preview_small_jpeg_quality",
        "preview_timeline_max_edge",
        "preview_timeline_jpeg_quality",
    ):
        console_raw.pop(legacy_key, None)
    console_raw.setdefault("preview_thumbnail_max_edge", app_config.console.preview_thumbnail_max_edge)
    console_raw.setdefault("preview_thumbnail_jpeg_quality", app_config.console.preview_thumbnail_jpeg_quality)
    console_raw.setdefault("preview_live_max_edge", app_config.console.preview_live_max_edge)
    console_raw.setdefault("preview_live_jpeg_quality", app_config.console.preview_live_jpeg_quality)
    console_raw.setdefault("backend_auto_restart_enabled", app_config.console.backend_auto_restart_enabled)
    console_raw.setdefault("core_auto_restart_enabled", app_config.console.core_auto_restart_enabled)
    console_raw.setdefault("auto_restart_debounce_seconds", app_config.console.auto_restart_debounce_seconds)
    console_raw.setdefault(
        "task_center_auto_run_on_backend_startup",
        app_config.console.task_center_auto_run_on_backend_startup,
    )
    editable["console"] = console_raw
    editable["paths"] = asdict(app_config.paths)
    editable["global_settings"] = asdict(app_config.global_settings)
    editable["cores"] = cores_to_public_raw(app_config.cores)
    editable["scheduler"] = scheduler_config_to_raw(app_config.scheduler)
    editable["click_targets"] = {
        key: list(coords)
        for key, coords in app_config.click_targets.items()
    }
    editable["hash_list"] = dict(app_config.hash_list)
    editable["screenshot_detection"] = screenshot_detection_to_raw(app_config.screenshot_detection)
    editable["notifications"] = notifications_raw
    return {
        "config": editable,
        "password_configured": password_configured,
        "smtp_password_configured": smtp_password_configured,
        "available_priorities": _available_priorities(),
        "references": _scheduler_references(editable["scheduler"], app_config.nodes),
        "recognition_references": _screenshot_detection_references(editable["screenshot_detection"]),
        "warnings": warnings,
        "field_groups": _settings_field_groups(),
        "restart_required": restart_required,
        "replan_required": replan_required,
        "changed_fields": changed_fields,
        "auth_session_invalidated": auth_session_invalidated,
    }


def _validate_settings_raw(
    incoming_raw: dict[str, Any],
    current_raw: dict[str, Any],
) -> tuple[AppConfig, dict[str, Any], tuple[str, ...], bool, bool, list[str]]:
    if not isinstance(incoming_raw, dict):
        raise ValueError("settings config must be an object")
    allowed_top_level = {
        "paths",
        "console",
        "global_settings",
        "cores",
        "runtime",
        "click_targets",
        "hash_list",
        "scheduler",
        "screenshot_detection",
        "nodes",
        "notifications",
    }
    unknown_top_level = sorted(set(incoming_raw) - allowed_top_level)
    if unknown_top_level:
        raise ValueError(f"settings config has unknown top-level fields: {unknown_top_level}")
    raw = deepcopy(current_raw)
    for key in ("paths", "console", "global_settings", "cores", "runtime", "click_targets", "hash_list", "scheduler", "screenshot_detection", "nodes", "notifications"):
        if key in incoming_raw:
            raw[key] = deepcopy(incoming_raw[key])

    current_detection_raw = current_raw.get("screenshot_detection") or screenshot_detection_to_raw(config.screenshot_detection)
    next_detection_raw = raw.get("screenshot_detection") or current_detection_raw
    if (
        isinstance(next_detection_raw, dict)
        and isinstance(raw.get("hash_list"), dict)
        and isinstance(raw.get("click_targets"), dict)
    ):
        _ensure_screenshot_detection_deletions_allowed(
            current_detection_raw,
            next_detection_raw,
            current_raw.get("hash_list", {}),
            raw.get("hash_list", {}),
            current_raw.get("click_targets", {}),
            raw.get("click_targets", {}),
        )

    current_paths = current_raw.get("paths", asdict(config.paths))
    current_global_settings = current_raw.get("global_settings", asdict(config.global_settings))
    raw["paths"] = _validate_paths(raw.get("paths"), current_paths)
    raw["console"] = _validate_console(raw.get("console"), current_raw.get("console", {}))
    raw["global_settings"] = _validate_global_settings(raw.get("global_settings"), current_global_settings)
    raw["cores"] = _validate_cores(raw.get("cores"), current_raw.get("cores"))
    legacy_core_values_changed = raw["paths"] != current_paths or raw["global_settings"] != current_global_settings
    raw["runtime"] = _validate_runtime(raw.get("runtime"), current_raw.get("runtime", {}))
    raw["click_targets"] = _validate_click_targets(raw.get("click_targets"), current_raw.get("click_targets", {}))
    raw["hash_list"] = _validate_hash_list(raw.get("hash_list"), current_raw.get("hash_list", {}))
    if "notifications" in incoming_raw or "notifications" in current_raw:
        raw["notifications"] = _validate_notifications(raw.get("notifications"), current_raw.get("notifications", {}))
    else:
        raw.pop("notifications", None)
    nodes = parse_nodes(raw.get("nodes"))
    raw["nodes"] = _validate_nodes(raw.get("nodes"))
    next_detection_raw = raw.get("screenshot_detection") or current_detection_raw
    _ensure_screenshot_detection_deletions_allowed(
        current_detection_raw,
        next_detection_raw,
        current_raw.get("hash_list", {}),
        raw["hash_list"],
        current_raw.get("click_targets", {}),
        raw["click_targets"],
    )
    detection = parse_screenshot_detection(
        next_detection_raw,
        hash_list=raw["hash_list"],
        click_targets={key: tuple(value) for key, value in raw["click_targets"].items()},
    )
    raw["screenshot_detection"] = screenshot_detection_to_raw(detection)
    if legacy_core_values_changed:
        raw["cores"] = _apply_legacy_top_level_core_values(raw["cores"], raw["paths"], raw["global_settings"])
    raw.pop("paths", None)
    raw.pop("global_settings", None)

    runtime = RuntimeSettings(**raw["runtime"])
    scheduler_raw = raw.get("scheduler")
    scheduler, warnings = validate_scheduler_raw(scheduler_raw, nodes, runtime)
    raw["scheduler"] = scheduler_config_to_raw(scheduler)

    app_config = parse_config(raw)
    _validate_management_credentials_for_bind(
        os.environ.get(BACKEND_BIND_HOST_ENV, "127.0.0.1"),
        app_config.console.auth_username,
        app_config.console.auth_password,
    )
    changed_fields = _changed_fields(current_raw, raw)
    restart_required = any(
        field in changed_fields
        for field in (
            "console.metrics_db",
            "console.frontend_dist",
            "console.cors_origins",
            "console.task_center_auto_run_on_backend_startup",
        )
    )
    replan_required = any(
        field == "nodes" or field.startswith("nodes.") or field == "scheduler" or field.startswith("scheduler.") or field.startswith("runtime.")
        for field in changed_fields
    )
    return app_config, raw, warnings, restart_required, replan_required, changed_fields


def _validate_paths(value: Any, current: dict[str, Any]) -> dict[str, str]:
    expected = ("dnconsole", "ldconsole", "ldexe", "adb", "temp_folder", "output_folder", "temp_screenshots")
    raw = _merge_object(value, current, "paths")
    return {key: _required_text(raw.get(key), f"paths.{key}") for key in expected}


def _validate_console(value: Any, current: dict[str, Any]) -> dict[str, Any]:
    raw = migrate_console_preview_settings(_merge_object(value, current, "console"))
    raw.pop("password_configured", None)
    if "core_tokens" in raw or "core_tokens_text" in raw:
        raise ValueError("console.core_tokens is no longer supported; configure cores[].token")
    password = raw.get("auth_password")
    if password is None or str(password) == "":
        password = current.get("auth_password", "")
    compression_mode = str(raw.get("preview_compression_mode", "core") or "core").strip().lower()
    if compression_mode not in {"core", "backend"}:
        raise ValueError("console.preview_compression_mode must be core or backend")
    large_max_edge = _int_at_least(raw.get("preview_large_max_edge", 0), "console.preview_large_max_edge", 0)
    thumbnail_max_edge = _int_at_least(raw.get("preview_thumbnail_max_edge", 142), "console.preview_thumbnail_max_edge", 1)
    live_max_edge = _int_at_least(raw.get("preview_live_max_edge", 480), "console.preview_live_max_edge", 1)
    if large_max_edge and thumbnail_max_edge > large_max_edge:
        raise ValueError("console.preview_thumbnail_max_edge must not exceed preview_large_max_edge")
    return {
        "metrics_db": _required_text(raw.get("metrics_db"), "console.metrics_db"),
        "frontend_dist": _required_text(raw.get("frontend_dist"), "console.frontend_dist"),
        "poll_interval_seconds": _int_at_least(raw.get("poll_interval_seconds"), "console.poll_interval_seconds", 1),
        "screenshot_cache_seconds": _int_at_least(raw.get("screenshot_cache_seconds"), "console.screenshot_cache_seconds", 0),
        "auth_username": _required_text(raw.get("auth_username"), "console.auth_username"),
        "auth_password": str(password),
        "preview_jpeg_quality": _int_between(raw.get("preview_jpeg_quality", 80), "console.preview_jpeg_quality", 1, 100),
        "preview_large_max_edge": large_max_edge,
        "preview_thumbnail_max_edge": thumbnail_max_edge,
        "preview_thumbnail_jpeg_quality": _int_between(raw.get("preview_thumbnail_jpeg_quality", 52), "console.preview_thumbnail_jpeg_quality", 1, 100),
        "preview_live_max_edge": live_max_edge,
        "preview_live_jpeg_quality": _int_between(raw.get("preview_live_jpeg_quality", 65), "console.preview_live_jpeg_quality", 1, 100),
        "preview_compression_mode": compression_mode,
        "preview_active_interval_seconds": _int_at_least(raw.get("preview_active_interval_seconds", 30), "console.preview_active_interval_seconds", 1),
        "preview_inactive_interval_seconds": _int_at_least(raw.get("preview_inactive_interval_seconds", 3600), "console.preview_inactive_interval_seconds", 1),
        "preview_request_spacing_seconds": _int_at_least(raw.get("preview_request_spacing_seconds", 1), "console.preview_request_spacing_seconds", 0),
        "preview_history_limit": _int_at_least(raw.get("preview_history_limit", 360), "console.preview_history_limit", 1),
        "preview_event_retention_days": _int_at_least(raw.get("preview_event_retention_days", 7), "console.preview_event_retention_days", 1),
        "timeline_event_retention_days": _int_at_least(raw.get("timeline_event_retention_days", 7), "console.timeline_event_retention_days", 1),
        "backend_auto_restart_enabled": _required_boolean(
            raw.get("backend_auto_restart_enabled", False),
            "console.backend_auto_restart_enabled",
        ),
        "core_auto_restart_enabled": _required_boolean(
            raw.get("core_auto_restart_enabled", False),
            "console.core_auto_restart_enabled",
        ),
        "auto_restart_debounce_seconds": _int_at_least(raw.get("auto_restart_debounce_seconds", 5), "console.auto_restart_debounce_seconds", 1),
        "task_center_auto_run_on_backend_startup": _required_boolean(
            raw.get("task_center_auto_run_on_backend_startup", False),
            "console.task_center_auto_run_on_backend_startup",
        ),
        "cors_origins": _string_list(raw.get("cors_origins"), "console.cors_origins"),
    }


def _validate_global_settings(value: Any, current: dict[str, Any]) -> dict[str, int]:
    raw = _merge_object(value, current, "global_settings")
    return {
        "fps": _int_at_least(raw.get("fps"), "global_settings.fps", 1),
        "audio": _int_between(raw.get("audio"), "global_settings.audio", 0, 1),
        "fastplay": _int_between(raw.get("fastplay"), "global_settings.fastplay", 0, 1),
        "cleanmode": _int_between(raw.get("cleanmode"), "global_settings.cleanmode", 0, 1),
    }


def _validate_cores(value: Any, current_value: Any) -> list[dict[str, Any]]:
    current_cores = {core.id: core for core in parse_cores(current_value)}
    if not isinstance(value, list) or not value:
        raise ValueError("cores must be a non-empty list")
    normalized: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("cores item must be an object")
        core_id = validate_core_id(str(item.get("id", "")))
        current_core = current_cores.get(core_id)
        token = str(item.get("token") or "").strip()
        if not token:
            if current_core is None:
                raise ValueError(f"core {core_id} token cannot be empty")
            token = current_core.token
        elif current_core is None or not compare_digest(token, current_core.token):
            token = validate_core_token_candidate(token, f"core {core_id} token")
        normalized_item = deepcopy(item)
        normalized_item.pop("token_configured", None)
        normalized_item.pop("token_fingerprint", None)
        normalized_item["token"] = token
        normalized.append(normalized_item)
    cores = parse_cores(normalized)
    return cores_to_raw(cores)


def _apply_legacy_top_level_core_values(
    cores: list[dict[str, Any]],
    paths: dict[str, str],
    global_settings: dict[str, int],
) -> list[dict[str, Any]]:
    if not cores:
        return cores
    target_index = next((index for index, core in enumerate(cores) if core.get("id") == "default"), 0)
    result = deepcopy(cores)
    result[target_index] = {
        **result[target_index],
        "paths": deepcopy(paths),
        "global_settings": deepcopy(global_settings),
    }
    return result


def _validate_runtime(value: Any, current: dict[str, Any]) -> dict[str, int]:
    raw = _merge_object(value, current, "runtime")
    minimums = {
        "max_running_nodes": 1,
        "screenshot_interval_seconds": 1,
        "loop_interval_seconds": 1,
        "idle_reset_sleep_seconds": 0,
        "adb_restart_sleep_seconds": 0,
        "patch_death_extra_minutes": 1,
        "cooldown_minutes": 0,
        "random_sleep_base_seconds": 0,
        "random_sleep_extra_seconds": 0,
        "min_screenshot_bytes": 0,
    }
    return {key: _int_at_least(raw.get(key), f"runtime.{key}", minimum) for key, minimum in minimums.items()}


def _validate_click_targets(value: Any, current: dict[str, Any]) -> dict[str, list[int]]:
    _ = current
    if not isinstance(value, dict) or not value:
        raise ValueError("click_targets must be a non-empty object")
    raw = value
    targets: dict[str, list[int]] = {}
    for key, coords in raw.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", str(key)):
            raise ValueError(f"click_targets key is invalid: {key!r}")
        if not isinstance(coords, list) or len(coords) != 2:
            raise ValueError(f"click_targets.{key} must be [x, y]")
        targets[str(key)] = [
            _int_at_least(coords[0], f"click_targets.{key}[0]", 0),
            _int_at_least(coords[1], f"click_targets.{key}[1]", 0),
        ]
    if "tili_gift" not in targets:
        raise ValueError("click_targets.tili_gift is required")
    return targets


def _validate_hash_list(value: Any, current: dict[str, Any]) -> dict[str, str]:
    _ = current
    if not isinstance(value, dict) or not value:
        raise ValueError("hash_list must be a non-empty object")
    raw = value
    result: dict[str, str] = {}
    for key, hash_value in raw.items():
        key_text = str(key)
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key_text):
            raise ValueError(f"hash_list key is invalid: {key!r}")
        hash_text = str(hash_value)
        if not re.fullmatch(r"[01]{64}", hash_text):
            raise ValueError(f"hash_list.{key_text} must be a 64-bit binary hash")
        result[key_text] = hash_text
    return result


def _validate_notifications(value: Any, current: dict[str, Any]) -> dict[str, Any]:
    current_raw = current if isinstance(current, dict) else {}
    if value is None:
        value = current_raw
    if value in ({}, None) and not current_raw:
        return notification_settings_to_raw(parse_notifications({}))
    merged = _merge_object(value, current_raw, "notifications")
    email_raw = merged.get("email")
    if email_raw is None:
        email_raw = {}
    if not isinstance(email_raw, dict):
        raise ValueError("notifications.email must be an object")
    email_copy = dict(email_raw)
    current_email = current_raw.get("email") if isinstance(current_raw.get("email"), dict) else {}
    password = email_copy.get("password")
    if password is None or str(password) == "":
        current_password = str(current_email.get("password") or "")
        if current_password:
            email_copy["password"] = current_password
        else:
            email_copy.pop("password", None)
    merged["email"] = email_copy
    return notification_settings_to_raw(parse_notifications(merged))


def _validate_nodes(value: Any) -> list[dict[str, Any]]:
    nodes = parse_nodes(value)
    return [
        {
            "core_id": node.core_id,
            "node_id": node.node_id,
            "id": node.id,
            "name": node.name,
            "plan_id": node.plan_id,
            "automation_enabled": node.automation_enabled,
            "runtime_windows": _runtime_windows_to_raw(node.runtime_windows),
        }
        for node in nodes
    ]


def _runtime_windows_to_raw(windows: tuple[RuntimeWindow, ...] | list[RuntimeWindow] | None) -> list[dict[str, Any]] | None:
    if windows is None:
        return None
    result: list[dict[str, Any]] = []
    for window in windows:
        item: dict[str, Any] = {
            "start_hour": window.start_hour,
            "start_minute": window.start_minute,
            "end_hour": window.end_hour,
            "end_minute": window.end_minute,
        }
        if window.date:
            item["date"] = window.date
        result.append(item)
    return result


def _update_node_runtime_windows_raw(
    nodes_raw: Any,
    core_id: str,
    index: int,
    windows: list[RuntimeWindow] | None,
) -> list[dict[str, Any]]:
    return _update_nodes_runtime_windows_raw(nodes_raw, [(core_id, index, windows)])


def _update_nodes_runtime_windows_raw(
    nodes_raw: Any,
    updates: Iterable[tuple[str, int, list[RuntimeWindow] | None]],
) -> list[dict[str, Any]]:
    update_by_key: dict[str, list[RuntimeWindow] | None] = {}
    for core_id, index, windows in updates:
        update_by_key[node_key(core_id, index)] = windows
    if not update_by_key:
        raise ValueError("nodes must not be empty")
    nodes = parse_nodes(nodes_raw)
    missing = set(update_by_key) - {node.key for node in nodes}
    if missing:
        raise KeyError(f"unknown emulator node: {sorted(missing)[0]}")
    result: list[dict[str, Any]] = []
    for node in nodes:
        windows = update_by_key.get(node.key)
        result.append(
            {
                "core_id": node.core_id,
                "node_id": node.node_id,
                "id": node.id,
                "name": node.name,
                "plan_id": node.plan_id,
                "automation_enabled": node.automation_enabled,
                "runtime_windows": _runtime_windows_to_raw(tuple(windows) if windows is not None else None)
                if node.key in update_by_key
                else _runtime_windows_to_raw(node.runtime_windows),
            }
        )
    return result


def _merge_object(value: Any, current: dict[str, Any], label: str) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    merged = dict(current)
    merged.update(value)
    return merged


def _required_text(value: Any, label: str) -> str:
    if value is None:
        raise ValueError(f"{label} is required")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    return text


def _required_boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be boolean")
    return value


def _string_list(value: Any, label: str) -> list[str]:
    if isinstance(value, str):
        items = [item.strip() for item in value.replace("\n", ",").split(",")]
    elif isinstance(value, list):
        items = [str(item).strip() for item in value]
    else:
        raise ValueError(f"{label} must be a list")
    return [item for item in items if item]


def _int_at_least(value: Any, label: str, minimum: int) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} must be an integer")
    number = int(value)
    if number < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    return number


def _int_between(value: Any, label: str, minimum: int, maximum: int) -> int:
    number = _int_at_least(value, label, minimum)
    if number > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return number


def _changed_fields(current_raw: dict[str, Any], next_raw: dict[str, Any]) -> list[str]:
    fields: list[str] = []
    for top_key, next_value in next_raw.items():
        current_value = current_raw.get(top_key)
        if isinstance(next_value, dict) and isinstance(current_value, dict):
            for key, value in next_value.items():
                if current_value.get(key) != value:
                    fields.append(f"{top_key}.{key}")
        elif current_value != next_value:
            fields.append(top_key)
    return fields


def _settings_field_groups() -> list[dict[str, Any]]:
    return [
        {"id": "common", "title": "常用设置", "risk": "safe"},
        {"id": "scheduler", "title": "调度设置", "risk": "medium"},
        {"id": "runtime", "title": "运行参数", "risk": "medium"},
        {"id": "emulator", "title": "模拟器与路径", "risk": "high"},
        {"id": "console", "title": "控制台与安全", "risk": "high"},
        {"id": "notifications", "title": "通知与邮件", "risk": "high"},
        {"id": "recognition", "title": "卡死检测与点击", "risk": "high"},
        {"id": "nodes", "title": "节点配置", "risk": "high"},
    ]


def _validate_notification_test_email_request(
    email_raw: dict[str, Any],
    recipients_raw: list[str],
) -> tuple[NotificationEmailConfig, tuple[str, ...]]:
    if not isinstance(email_raw, dict):
        raise ValueError("email 必须是对象")
    payload = {
        "email": deepcopy(email_raw),
        "defaults": {"recipients": list(recipients_raw)},
        "policies": [],
    }
    email_payload = payload["email"]
    email_payload["enabled"] = True
    current_email = notification_settings_to_raw(config.notifications).get("email", {})
    password = email_payload.get("password")
    if password is None or str(password) == "":
        current_password = str(current_email.get("password") or "")
        if current_password:
            email_payload["password"] = current_password
        else:
            email_payload.pop("password", None)
    settings = parse_notifications(payload)
    return settings.email, settings.defaults.recipients


def _connected_non_test_core_ids() -> set[str]:
    return {
        str(core["core_id"])
        for core in core_registry.connected_cores()
        if not core_registry.is_test_mode(str(core["core_id"]))
    }


def _node_is_config_tombstone(node_key_value: str) -> bool:
    return node_key_value in getattr(task_center, "node_tombstones", {})


def _configured_preview_nodes() -> list[Any]:
    return [
        node
        for node in task_center.nodes.values()
        if not _node_is_config_tombstone(node.key)
    ]


def _preview_stale_after_seconds() -> int:
    return max(60, _preview_interval_seconds() * 2 + max(0, config.console.preview_request_spacing_seconds))


def _preview_refresh_pending_grace_seconds() -> int:
    running_nodes = sum(1 for node in _configured_preview_nodes() if getattr(node, "status", False))
    active_interval = max(1, config.console.preview_active_interval_seconds)
    spacing = max(0, config.console.preview_request_spacing_seconds)
    return max(
        PREVIEW_REFRESH_PENDING_MIN_SECONDS,
        active_interval * 2 + spacing,
        active_interval + spacing * max(1, running_nodes),
    )


def _recent_preview_wakeup(now: datetime) -> datetime | None:
    last_wakeup_at = preview_worker_state.get("last_wakeup_at")
    if isinstance(last_wakeup_at, str):
        last_wakeup_at = _parse_iso_datetime(last_wakeup_at)
    if not isinstance(last_wakeup_at, datetime):
        return None
    try:
        elapsed = (now - last_wakeup_at).total_seconds()
    except TypeError:
        return None
    if elapsed < 0 or elapsed > _preview_refresh_pending_grace_seconds():
        return None
    return last_wakeup_at


def _preview_refresh_is_pending(
    *,
    latest_exists: bool,
    age_seconds: int | None,
    stale_after: int,
    last_success_at: datetime | None,
    last_error_at: datetime | None,
    now: datetime,
) -> bool:
    if latest_exists and (age_seconds is None or age_seconds <= stale_after):
        return False
    last_wakeup_at = _recent_preview_wakeup(now)
    if last_wakeup_at is None:
        return False
    if last_error_at and last_error_at >= last_wakeup_at and (last_success_at is None or last_error_at > last_success_at):
        return False
    if last_success_at and last_success_at >= last_wakeup_at and age_seconds is not None and age_seconds > stale_after:
        return False
    return True


def _preview_startup_remaining_seconds(node: Any, now: datetime | None = None) -> int:
    start_times = getattr(node, "start_times", None)
    if start_times is None:
        return 0
    try:
        elapsed = (now or datetime.now()).timestamp() - float(start_times)
    except (TypeError, ValueError):
        return 0
    if elapsed >= PREVIEW_STARTUP_GRACE_SECONDS:
        return 0
    return max(1, int(PREVIEW_STARTUP_GRACE_SECONDS - elapsed))


def _preview_health_for_node(node: Any) -> dict[str, Any]:
    now = datetime.now()
    key = f"{node.core_id}:{node.node_id}"
    status = core_registry.get_preview_status(node.core_id, node.node_id)
    latest_metadata = core_registry.latest_preview_metadata(node.core_id, node.node_id)
    latest_exists = bool(latest_metadata.get("exists"))
    last_request_at = _parse_iso_datetime(status.get("last_request_at"))
    last_success_at = _parse_iso_datetime(status.get("last_success_at"))
    last_error_at = _parse_iso_datetime(status.get("last_error_at"))
    last_skipped_at = _parse_iso_datetime(status.get("last_skipped_at"))
    latest_file_mtime = _parse_iso_datetime(latest_metadata.get("mtime"))
    reference_time = last_success_at or latest_file_mtime
    age_seconds = int((now - reference_time).total_seconds()) if reference_time else None
    stale_after = _preview_stale_after_seconds()
    connected_core_ids = _connected_non_test_core_ids()
    startup_remaining = _preview_startup_remaining_seconds(node, now)
    latest_preview_status_at = max(
        (
            value
            for value in (last_request_at, last_success_at, last_error_at)
            if value is not None
        ),
        default=None,
    )

    if not node.status:
        state = "not_running"
        reason = "节点未运行，不需要持续预览。"
    elif _live_session_is_active():
        current_live = live_session or {}
        if str(current_live.get("node_key")) == key:
            state = "live"
            reason = "节点正在直播，普通预览已暂停。"
        else:
            state = "live_paused"
            reason = "系统正在直播，普通预览已暂停。"
    elif node.core_id not in connected_core_ids:
        state = "core_offline"
        reason = "核心离线，后端无法请求预览。"
    elif startup_remaining > 0:
        state = "startup_warmup"
        reason = f"节点刚启动，{startup_remaining} 秒后再请求预览。"
    elif (
        status.get("last_skip_reason") == "not_running_on_core"
        and last_skipped_at is not None
        and (latest_preview_status_at is None or last_skipped_at >= latest_preview_status_at)
    ):
        state = "not_running_on_core"
        reason = "核心已停止该节点，已跳过预览请求，等待后端状态同步。"
    elif _preview_refresh_is_pending(
        latest_exists=latest_exists,
        age_seconds=age_seconds,
        stale_after=stale_after,
        last_success_at=last_success_at,
        last_error_at=last_error_at,
        now=now,
    ):
        state = "refresh_pending"
        reason = "前端已唤醒预览 worker，等待本轮预览刷新。"
    elif last_error_at and (last_success_at is None or last_error_at > last_success_at):
        state = "error"
        reason = str(status.get("last_error") or "预览请求失败")
    elif not latest_exists and last_success_at is None:
        state = "missing"
        if last_request_at is None:
            reason = "后端尚未向核心请求预览。"
        else:
            reason = "后端已请求预览，等待核心上传或返回结果。"
    elif age_seconds is not None and age_seconds > stale_after:
        state = "stale"
        reason = "预览已超过当前刷新阈值。"
    else:
        state = "fresh"
        reason = "预览刷新正常。"

    return {
        "core_id": node.core_id,
        "node_id": node.node_id,
        "node_key": key,
        "name": task_center.node_configs.get(key).name if task_center.node_configs.get(key) else str(node.index),
        "running": bool(node.status),
        "state": state,
        "reason": reason,
        "last_request_at": status.get("last_request_at"),
        "last_success_at": status.get("last_success_at"),
        "last_error_at": status.get("last_error_at"),
        "last_error": status.get("last_error"),
        "last_skipped_at": status.get("last_skipped_at"),
        "last_skip_reason": status.get("last_skip_reason"),
        "last_size": status.get("last_size") or latest_metadata.get("size"),
        "latest_file_mtime": latest_file_mtime.isoformat() if latest_file_mtime else None,
        "age_seconds": age_seconds,
        "stale_after_seconds": stale_after,
    }


def _preview_upload_failure_message(result: Any) -> str | None:
    if not isinstance(result, dict) or result.get("uploaded") is not False:
        return None
    detail_keys = ("moved_to_host", "encoded", "screenshot_name", "error")
    details = [f"{key}={result[key]}" for key in detail_keys if key in result]
    if not details:
        details.append("uploaded=False")
    return "core did not upload preview: " + ", ".join(details)


async def _preview_loop() -> None:
    while True:
        try:
            await _request_preview_round()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            preview_worker_state["last_error"] = str(error)
        interval = _preview_interval_seconds()
        preview_worker_state["next_round_after"] = datetime.now() + timedelta(seconds=interval)
        try:
            await asyncio.wait_for(_preview_event().wait(), timeout=interval)
            _preview_event().clear()
        except asyncio.TimeoutError:
            pass


async def _request_preview_round() -> None:
    if _live_session_is_active():
        now = datetime.now()
        preview_worker_state.update({
            "last_round_started_at": now,
            "last_round_finished_at": now,
            "last_round_running_nodes": len([node for node in _configured_preview_nodes() if node.status]),
            "last_round_requested": 0,
            "last_round_skipped_offline": 0,
            "last_round_skipped_startup": 0,
            "last_round_skipped_not_running": 0,
            "last_round_skipped_stale": 0,
            "last_error": None,
        })
        return
    running_nodes = [node for node in _configured_preview_nodes() if node.status]
    spacing = max(0, config.console.preview_request_spacing_seconds)
    quality = max(1, min(100, config.console.preview_jpeg_quality))
    compression_mode = getattr(config.console, "preview_compression_mode", "core")
    connected_core_ids = _connected_non_test_core_ids()
    runnable_by_core: dict[str, list[Any]] = {}
    requested = 0
    skipped_offline = 0
    skipped_startup = 0
    skipped_not_running = 0
    skipped_stale = 0
    last_error: str | None = None
    preview_worker_state.update({
        "last_round_started_at": datetime.now(),
        "last_round_finished_at": None,
        "last_round_running_nodes": len(running_nodes),
        "last_round_requested": 0,
        "last_round_skipped_offline": 0,
        "last_round_skipped_startup": 0,
        "last_round_skipped_not_running": 0,
        "last_round_skipped_stale": 0,
        "last_error": None,
    })
    for node in running_nodes:
        if _live_session_is_active():
            break
        if node.core_id not in connected_core_ids:
            skipped_offline += 1
            continue
        if _preview_startup_remaining_seconds(node) > 0:
            skipped_startup += 1
            continue
        runnable_by_core.setdefault(node.core_id, []).append(node)
    running_by_core, running_errors = await _preview_running_lists_by_core(runnable_by_core.keys())
    for error_message in running_errors:
        last_error = error_message
    ready_by_core: dict[str, list[Any]] = {}
    for core_id, nodes in runnable_by_core.items():
        if _live_session_is_active():
            break
        core_running_nodes = running_by_core.get(core_id)
        if core_running_nodes is None:
            continue
        for node in nodes:
            if node.node_id not in core_running_nodes:
                skipped_not_running += 1
                core_registry.record_preview_skip(node.core_id, node.node_id, "not_running_on_core")
                continue
            ready_by_core.setdefault(core_id, []).append(node)
    core_results = await asyncio.gather(
        *[
            _request_preview_round_for_core(
                core_id,
                nodes,
                quality=quality,
                compression_mode=compression_mode,
                spacing=spacing,
            )
            for core_id, nodes in ready_by_core.items()
        ]
    ) if ready_by_core else []
    for result in core_results:
        requested += int(result["requested"])
        skipped_stale += int(result["skipped_stale"])
        if result.get("last_error"):
            last_error = str(result["last_error"])
    preview_worker_state.update({
        "last_round_finished_at": datetime.now(),
        "last_round_requested": requested,
        "last_round_skipped_offline": skipped_offline,
        "last_round_skipped_startup": skipped_startup,
        "last_round_skipped_not_running": skipped_not_running,
        "last_round_skipped_stale": skipped_stale,
        "last_error": last_error,
    })


async def _preview_running_lists_by_core(core_ids: Any) -> tuple[dict[str, set[int] | None], list[str]]:
    async def load_running_list(core_id: str) -> tuple[str, set[int] | None, str | None]:
        try:
            running_list = await remote_commands.get_running_list(
                core_id=core_id,
                timeout_seconds=PREVIEW_RUNNING_LIST_TIMEOUT_SECONDS,
            )
        except Exception as error:
            return core_id, None, str(error)
        return core_id, set(running_list) if running_list is not False else None, None

    running_by_core: dict[str, set[int] | None] = {}
    errors: list[str] = []
    results = await asyncio.gather(*(load_running_list(str(core_id)) for core_id in sorted(set(core_ids))))
    for core_id, running_nodes, error_message in results:
        running_by_core[core_id] = running_nodes
        if error_message:
            errors.append(error_message)
    return running_by_core, errors


async def _request_preview_round_for_core(
    core_id: str,
    nodes: list[Any],
    *,
    quality: int,
    compression_mode: str,
    spacing: int,
) -> dict[str, Any]:
    nodes = sorted(nodes, key=lambda node: node.node_id)
    cursor = preview_round_cursors.get(core_id, -1)
    start = next((index for index, node in enumerate(nodes) if node.node_id > cursor), 0)
    nodes = nodes[start:] + nodes[:start]
    concurrency = max(1, min(PREVIEW_CORE_MAX_CONCURRENCY, len(nodes)))
    semaphore = asyncio.Semaphore(concurrency)
    spacing_lock = asyncio.Lock()
    next_request_at = 0.0
    requested = 0
    skipped_stale = 0
    last_error: str | None = None

    async def request_node_preview(node: Any) -> None:
        nonlocal next_request_at, requested, skipped_stale, last_error
        queued_at = time.monotonic()
        stale_deadline = queued_at + PREVIEW_REQUEST_QUEUE_STALE_SECONDS
        async with semaphore:
            if _live_session_is_active():
                core_registry.record_preview_skip(node.core_id, node.node_id, "live_paused")
                return
            if time.monotonic() >= stale_deadline:
                skipped_stale += 1
                core_registry.record_preview_skip(node.core_id, node.node_id, "request_queue_stale")
                return
            if spacing:
                async with spacing_lock:
                    now = time.monotonic()
                    if next_request_at > now:
                        await asyncio.sleep(next_request_at - now)
                        now = time.monotonic()
                    if now >= stale_deadline:
                        skipped_stale += 1
                        core_registry.record_preview_skip(node.core_id, node.node_id, "request_queue_stale")
                        return
                    next_request_at = now + spacing
            if _live_session_is_active():
                core_registry.record_preview_skip(node.core_id, node.node_id, "live_paused")
                return
            previous_status = core_registry.get_preview_status(node.core_id, node.node_id)
            try:
                core_registry.record_preview_request(node.core_id, node.node_id)
                requested += 1
                preview_round_cursors[core_id] = node.node_id
                result = await remote_commands.capture_preview(
                    node.node_id,
                    quality=quality,
                    core_id=core_id,
                    compression_mode=compression_mode,
                    timeout_seconds=PREVIEW_COMMAND_TIMEOUT_SECONDS,
                )
                failure = _preview_upload_failure_message(result)
                if failure:
                    raise RuntimeError(failure)
                if previous_status.get("last_error"):
                    _record_event(
                        category="preview",
                        action="recovered",
                        message=f"preview recovered for {node.key}",
                        core_id=node.core_id,
                        node_id=node.node_id,
                        node_key_value=node.key,
                    )
            except Exception as error:
                last_error = str(error)
                core_registry.record_preview_error(node.core_id, node.node_id, error)
                if previous_status.get("last_error") != str(error):
                    _record_event(
                        category="preview",
                        action="error",
                        message=f"preview failed for {node.key}: {error}",
                        severity="warning",
                        core_id=node.core_id,
                        node_id=node.node_id,
                        node_key_value=node.key,
                    )

    await asyncio.gather(*(request_node_preview(node) for node in nodes))
    return {
        "requested": requested,
        "skipped_stale": skipped_stale,
        "last_error": last_error,
    }


def _preview_interval_seconds() -> int:
    if _viewer_is_active():
        return max(1, config.console.preview_active_interval_seconds)
    return max(1, config.console.preview_inactive_interval_seconds)


def _available_priorities() -> list[str]:
    return ["quick", "normal"]


def _scheduler_mode_ids(raw_modes: Any) -> set[str]:
    if isinstance(raw_modes, dict):
        return {str(mode_id) for mode_id in raw_modes}
    if isinstance(raw_modes, list):
        return {
            str(mode.get("id"))
            for mode in raw_modes
            if isinstance(mode, dict) and mode.get("id")
        }
    return set()


def _scheduler_mode_names(raw_modes: Any) -> dict[str, str]:
    names: dict[str, str] = {}
    if isinstance(raw_modes, dict):
        for mode_id, mode in raw_modes.items():
            if isinstance(mode, dict):
                names[str(mode_id)] = str(mode.get("name") or mode_id)
            else:
                names[str(mode_id)] = str(mode_id)
    elif isinstance(raw_modes, list):
        for mode in raw_modes:
            if isinstance(mode, dict) and mode.get("id"):
                mode_id = str(mode["id"])
                names[mode_id] = str(mode.get("name") or mode_id)
    return names


def _scheduler_mode_references(scheduler_raw: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    mode_refs: dict[str, list[dict[str, Any]]] = {}
    mode_names = _scheduler_mode_names(scheduler_raw.get("modes"))
    for plan in scheduler_raw.get("plans", []):
        plan_id = plan.get("id")
        for window in plan.get("schedule", []):
            mode_id = str(window.get("mode_id") or window.get("mode"))
            mode_refs.setdefault(mode_id, []).append(
                {
                    "group_id": plan_id,
                    "group_name": plan.get("name"),
                    "plan_id": plan_id,
                    "plan_name": plan.get("name"),
                    "mode_id": mode_id,
                    "mode_name": mode_names.get(mode_id, mode_id),
                    "start": window.get("start"),
                    "end": window.get("end"),
                }
            )
    return mode_refs


def _scheduler_references(
    scheduler_raw: dict[str, Any], nodes: tuple[NodeConfig, ...],
) -> dict[str, Any]:
    plan_refs: dict[str, list[str]] = {}
    for node in nodes:
        if node.automation_enabled and node.plan_id:
            plan_refs.setdefault(node.plan_id, []).append(node.key)
    for plan in scheduler_raw.get("plans", []):
        plan_refs.setdefault(str(plan.get("id")), [])
    return {"modes": _scheduler_mode_references(scheduler_raw), "groups": plan_refs, "plans": plan_refs}


def _screenshot_detection_references(detection_raw: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    references: dict[str, dict[str, list[str]]] = {
        "hashes": {},
        "regions": {},
        "click_targets": {},
    }
    if not isinstance(detection_raw, dict):
        return references
    for rule in detection_raw.get("rules", []):
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id", ""))
        for condition in rule.get("conditions", []):
            if not isinstance(condition, dict):
                continue
            region = condition.get("region")
            if region:
                references["regions"].setdefault(str(region), []).append(rule_id)
            if condition.get("type") == "hash_match":
                hashes = condition.get("hashes", [])
                if isinstance(hashes, str):
                    hashes = [hashes]
                if isinstance(hashes, list):
                    for hash_key in hashes:
                        references["hashes"].setdefault(str(hash_key), []).append(rule_id)
        action = rule.get("action", {})
        if isinstance(action, str):
            action = {"type": action}
        if isinstance(action, dict) and action.get("type") == "click" and action.get("target"):
            references["click_targets"].setdefault(str(action["target"]), []).append(rule_id)
    return references


def _ensure_screenshot_detection_deletions_allowed(
    current_detection_raw: dict[str, Any],
    next_detection_raw: dict[str, Any],
    current_hash_list: dict[str, Any],
    next_hash_list: dict[str, Any],
    current_click_targets: dict[str, Any],
    next_click_targets: dict[str, Any],
) -> None:
    references = _screenshot_detection_references(next_detection_raw)
    removed_regions = set((current_detection_raw.get("regions") or {}).keys()) - set((next_detection_raw.get("regions") or {}).keys())
    removed_hashes = set(current_hash_list.keys()) - set(next_hash_list.keys())
    removed_click_targets = set(current_click_targets.keys()) - set(next_click_targets.keys())
    conflicts: dict[str, dict[str, list[str]]] = {
        "regions": {
            item: references["regions"][item]
            for item in sorted(removed_regions)
            if item in references["regions"]
        },
        "hashes": {
            item: references["hashes"][item]
            for item in sorted(removed_hashes)
            if item in references["hashes"]
        },
        "click_targets": {
            item: references["click_targets"][item]
            for item in sorted(removed_click_targets)
            if item in references["click_targets"]
        },
    }
    conflicts = {key: value for key, value in conflicts.items() if value}
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "screenshot detection items are still referenced",
                "references": conflicts,
            },
        )


def _ensure_scheduler_deletions_allowed(
    current_raw: dict[str, Any],
    next_raw: dict[str, Any],
    next_nodes_raw: Any,
) -> None:
    current_modes = _scheduler_mode_ids(current_raw.get("modes"))
    next_modes = _scheduler_mode_ids(next_raw.get("modes"))
    refs = _scheduler_mode_references(current_raw)
    for mode_id in sorted(current_modes - next_modes):
        mode_refs = refs.get(mode_id, [])
        if mode_refs:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"mode {mode_id} is still referenced",
                    "mode": mode_id,
                    "references": mode_refs,
                },
            )

    current_plans = {str(plan.get("id")): plan for plan in current_raw.get("plans", [])}
    next_plans = {str(plan.get("id")) for plan in next_raw.get("plans", [])}
    node_refs: dict[str, list[str]] = {}
    for node in parse_nodes(next_nodes_raw):
        if node.automation_enabled and node.plan_id:
            node_refs.setdefault(node.plan_id, []).append(node.key)
    for plan_id in current_plans:
        if plan_id in next_plans:
            continue
        indexes = node_refs.get(plan_id, [])
        if indexes:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"plan {plan_id} is still referenced by nodes",
                    "group_id": plan_id,
                    "plan_id": plan_id,
                    "indexes": indexes,
                },
            )


@router.post("/task-center/start")
async def start_task_center() -> dict[str, bool]:
    changed = await task_center.start()
    worker_running = task_center.worker_task is not None and not task_center.worker_task.done()
    if changed is not False:
        _record_event(category="task_center", action="start", message="task center started")
        _wake_preview_worker("task_center_start")
    _invalidate_read_snapshot_cache()
    return {"running": worker_running}


@router.post("/task-center/stop")
async def stop_task_center() -> dict[str, bool]:
    changed = await task_center.stop()
    if changed is not False:
        _record_event(category="task_center", action="stop", message="task center stopped", severity="warning")
    _invalidate_read_snapshot_cache()
    return {"running": False}


@router.post("/task-center/pause")
async def pause_task_center() -> dict[str, Any]:
    changed = await task_center.pause()
    worker_running = task_center.worker_task is not None and not task_center.worker_task.done()
    if changed is not False:
        _record_event(category="task_center", action="pause", message="task center paused")
    _invalidate_read_snapshot_cache()
    return {
        "running": worker_running,
        "state": task_center.lifecycle_state,
        "resume_available": task_center.resume_available,
    }


@router.post("/task-center/resume")
async def resume_task_center() -> dict[str, Any]:
    changed = await task_center.resume()
    worker_running = task_center.worker_task is not None and not task_center.worker_task.done()
    if changed is not False:
        _record_event(category="task_center", action="resume", message="task center resumed")
        _wake_preview_worker("task_center_resume")
    _invalidate_read_snapshot_cache()
    return {
        "running": worker_running,
        "state": task_center.lifecycle_state,
        "resume_available": task_center.resume_available,
    }


@router.get("/task-center/status")
async def task_center_status() -> dict[str, Any]:
    worker_running = task_center.worker_task is not None and not task_center.worker_task.done()
    return {
        "running": worker_running,
        "state": task_center.lifecycle_state,
        "resume_available": task_center.resume_available,
        "stop_requested": task_center.stop_requested,
        "scheduler": task_center.get_scheduler_state(),
    }


def _backend_process_lock_path() -> Path:
    return PROJECT_ROOT / "data" / "backend.lock"


def _mount_frontend(application: FastAPI) -> None:
    if any(route.name == "frontend" for route in application.routes):
        return
    frontend_dist = PROJECT_ROOT / config.console.frontend_dist
    if frontend_dist.exists():
        application.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")


@asynccontextmanager
async def _backend_lifespan(application: FastAPI) -> AsyncIterator[None]:
    process_lock = BackendProcessLock(_backend_process_lock_path())
    process_lock.acquire()
    startup_entered = False
    try:
        application.state.backend_process_lock = process_lock
        _initialize_backend_runtime()
        _mount_frontend(application)
        startup_entered = True
        try:
            await _startup_backend_runtime()
            yield
        finally:
            if startup_entered:
                await _shutdown_backend_runtime()
    finally:
        process_lock.release()


def create_app() -> FastAPI:
    application = FastAPI(
        title="LDPlayer2 Control API",
        version="0.1.0",
        lifespan=_backend_lifespan,
    )
    application.middleware("http")(require_management_auth)
    application.add_middleware(RuntimeCORSMiddleware, origins_provider=_runtime_cors_origins)
    application.include_router(router)
    return application


app = create_app()
