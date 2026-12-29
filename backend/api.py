from __future__ import annotations

import asyncio
import base64
import binascii
from collections import deque
from concurrent.futures import Future as ConcurrentFuture
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import gzip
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
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Literal, TypeVar
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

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
    _parse_runtime_settings,
    core_ops_to_raw,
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
from ldplayer2_core.diagnostics import DiagnosticStore, Redactor, committed
from ldplayer2_core.identity import node_key, validate_core_id
from ldplayer2_core.ld5_runtime import validated_host_memory
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.live_capture import LIVE_INPUT_KEYCODES, validate_png_ihdr_dimensions
from ldplayer2_core.metrics import NodeDailyMetrics
from ldplayer2_core.logger import diagnostic_logging, log
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.proxy_config import (
    ProxyReferenceConflict, merge_proxy_secrets, protect_proxy_deletions,
    proxy_config_to_public_raw, proxy_config_to_raw, proxy_references,
)
from ldplayer2_core.remote_commands import (
    CoreConnection,
    CoreCredentialInvalidation,
    RemoteCommandAPI,
    RemoteCoreError,
    RemoteCoreRegistry,
)
from ldplayer2_core.screenshot_paths import resolve_screenshot_path, validate_screenshot_name
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes, get_sqlite_background_writer
from ldplayer2_core.supervision import Progress, SubsystemSupervisor
from ldplayer2_core.script_traces import ScriptTraceStore
from ldplayer2_core.admission import UnifiedAdmission
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.task_center import MaintenanceConflict, NodeAlreadyRunningError, TaskCenterStoppingError
from ldplayer2_core.vm_config_guard import CONFIG_GUARD_ACTIONS, CONFIG_GUARD_ALERT_ACTIONS
from backend import live_stream, timeline_queries
from backend.live_stream import (
    live_input_identity as _live_input_identity,
    live_jpeg_dimensions as _live_jpeg_dimensions,
    queue_live_input_ack as _queue_live_input_ack,
    sanitize_live_stream_stats as _sanitize_live_stream_stats,
)
from backend.notifications import NotificationService
from backend.artifacts import CORE_DOWNLOAD_PATH
from backend.boot_relogin_api import (
    ACQUIRE_GUARD_SECONDS,
    CORE_BOOT_RELOGIN_PATH,
    is_loopback_client_host,
    make_boot_relogin_router,
)
from backend.login_vault import LoginVaultError
from backend.ops_api import (
    OpsRuntime, _validated_cpu_percent, make_artifact_download_router, make_ops_router,
)
from backend.ops_service import OpsRequest, OpsService
from backend.native_crash import NativeCrashCollector, build_recent_mass_drops
from ldplayer2_core.android_sdk import ArtifactError
from backend.ops_store import OpsStore
from backend.process_lock import BackendProcessLock
from backend.proxy_binding import BindingState, ProxyBindingService, make_binding_router
from backend.proxy_service import (
    ProxyStatusObserver,
    attach_nodes_proxy_info,
    build_dashboard_proxy_summary,
    build_node_proxy_info,
    make_proxy_router,
)
from backend.timeline_queries import (
    _next_before_from_events,
    _parse_iso_datetime,
    _stuck_preview_encode_cursor,
)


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
ops_runtime: OpsRuntime | None = None
native_crash_collector: NativeCrashCollector | None = None
script_trace_store: ScriptTraceStore | None = None
preview_history_index_task: asyncio.Task | None = None
preview_wakeup_event: asyncio.Event | None = None
live_preview_task: asyncio.Task | None = None
live_lease_task: asyncio.Task | None = None
live_session: dict[str, Any] | None = None
ended_live_sessions: dict[str, datetime] = {}
pending_preview_captures: dict[str, dict[str, Any]] = {}
card_preview_tasks: dict[str, asyncio.Task[bytes]] = {}
card_preview_core_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
runtime_windows_reconcile_task: asyncio.Task | None = None
runtime_windows_reconcile_requested = False
core_connect_tasks: set[asyncio.Task[None]] = set()
last_host_resource_sample: dict[str, float] = {}
host_resource_writes: dict[str, asyncio.Task[None]] = {}
config_guard_alert_tasks: set[asyncio.Task[None]] = set()
tombstone_reconcile_tasks: set[asyncio.Task[None]] = set()
proxy_receiver_revocations: dict[str, dict] = {}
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
PREVIEW_STARTUP_GRACE_SECONDS = 45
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
LIVE_KEYFRAME_WAIT_SECONDS = 8.0
LIVE_PREVIEW_ENDED_RETENTION_SECONDS = 60
CARD_PREVIEW_COMMAND_TIMEOUT_SECONDS = 15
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


@dataclass(frozen=True)
class PreviewContext:
    center: TaskCenter
    generation: int
    stop_epoch: int
    node: EmulatorNode
    start_times: float | None
    last_reboot_time: datetime | None
    connection: CoreConnection | None

    @classmethod
    def snapshot(cls, node: EmulatorNode) -> PreviewContext:
        return cls(task_center, task_center._lifecycle_generation, task_center._stop_epoch, node,
                   node.start_times, node.last_reboot_time, core_registry.connections.get(node.core_id))

    def run(self) -> tuple:
        return id(self.center), self.generation, self.stop_epoch, id(self.node), self.start_times, self.last_reboot_time

    def current(self) -> bool:
        node = self.node
        return (task_center is self.center and task_center._lifecycle_generation == self.generation
                and task_center._stop_epoch == self.stop_epoch and not task_center._hard_stop_in_progress()
                and task_center.nodes.get(node.key) is node and node.status
                and node.start_times == self.start_times and node.last_reboot_time == self.last_reboot_time
                and not _node_is_config_tombstone(node.key) and not task_center.is_maintenance_target(node.key)
                and core_registry.connections.get(node.core_id) is self.connection
                and (core_registry.is_current_connection(self.connection) if self.connection is not None
                     else node.core_id in _connected_non_test_core_ids()))


active_preview_requests: dict[str, tuple[PreviewContext, float]] = {}
card_preview_contexts: dict[str, PreviewContext] = {}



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
        self._entries: dict[str | tuple[str, str | None, str | None], tuple[float, Any]] = {}
        self._pending: dict[str, asyncio.Task] = {}

    def invalidate(self) -> None:
        self._generation += 1
        self._entries.clear()
        self._pending.clear()

    async def shared(self, key: str, builder: Callable[[], Awaitable[Snapshot]]) -> Snapshot:
        """读者自行隔离返回值；同代并发构建只执行一次。"""
        now = time.monotonic()
        entry = self._entries.get(key)
        if entry is not None and now < entry[0]:
            return entry[1]
        generation = self._generation

        async def build():
            try:
                value = await builder()
                if generation == self._generation:
                    self._entries[key] = (now + self.ttl_seconds, value)
                return value
            finally:
                if generation == self._generation:
                    self._pending.pop(key, None)

        if key not in self._pending:
            self._pending[key] = asyncio.create_task(build())
        return await asyncio.shield(self._pending[key])

    async def get(
        self, key: str | tuple[str, str | None, str | None], builder: Callable[[], Awaitable[Snapshot]],
    ) -> Snapshot:
        now = time.monotonic()
        entry = self._entries.get(key)
        if entry is not None and now < entry[0]:
            return deepcopy(entry[1])
        self._entries = {key: value for key, value in self._entries.items() if now < value[0]}
        generation = self._generation
        value = await builder()
        if generation == self._generation:
            self._entries[key] = (now + self.ttl_seconds, deepcopy(value))
        return value


read_aggregation_limiter = EndpointLimiter(2, acquire_timeout_seconds=2.5)
preview_history_limiter = EndpointLimiter(2)
config_limiter = EndpointLimiter(1)
config_apply_lock = AsyncThreadLock()
live_session_lock = AsyncThreadLock()
read_snapshot_cache = ReadSnapshotCache(READ_SNAPSHOT_TTL_SECONDS)
runtime_metrics_cache = ReadSnapshotCache(5.0)
stuck_preview_summary_cache = ReadSnapshotCache(3.0)


def _invalidate_read_snapshot_cache() -> None:
    read_snapshot_cache.invalidate()
    runtime_metrics_cache.invalidate()
    stuck_preview_summary_cache.invalidate()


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
    return live_stream.build_live_session_status(
        current, monotonic=time.monotonic, refresh_interval=LIVE_PREVIEW_REFRESH_SECONDS, iso_or_none=_iso_or_none,
    )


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


def _discard_preview_capture(
    capture_id: str, reason: str | None = None, *, expected: dict[str, Any] | None = None,
) -> None:
    with preview_capture_lock:
        if expected is not None and pending_preview_captures.get(capture_id) is not expected:
            return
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


def _allows_manual_login_live_preview(core_id: str, node_id: int) -> bool:
    jobs = ops_runtime.jobs if ops_runtime is not None else None
    return bool(jobs is not None and jobs.has_waiting_manual_login(core_id, node_id))


def _allows_active_login_live_preview(core_id: str, node_id: int) -> bool:
    jobs = ops_runtime.jobs if ops_runtime is not None else None
    return bool(jobs is not None and jobs.has_active_account_login(core_id, node_id))


async def _capture_transient_preview(
    *,
    kind: str,
    core_id: str,
    node_id: int,
    session_id: str | None = None,
    deadline_monotonic: float | None = None,
    live_settings: tuple[str, int, int] | None = None,
    expected_connection: CoreConnection | None = None,
) -> bytes:
    if not (kind == "live" and _allows_active_login_live_preview(core_id, node_id)):
        task_center.require_no_maintenance(node_key=node_key(core_id, node_id))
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
                expected_connection=expected_connection,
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
            card_preview_contexts.pop(node_key_value, None)


def _cancel_card_preview_tasks(
    *, core_id: str | None = None, tasks: list[asyncio.Task[bytes]] | None = None,
) -> None:
    if tasks is None:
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


async def _run_card_preview_capture(core_id: str, node_id: int, deadline: float,
                                    context: PreviewContext | None = None) -> bytes:
    context = context or PreviewContext.snapshot(task_center.nodes[node_key(core_id, node_id)])
    core_lock = _card_preview_core_lock(core_id)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError
    await asyncio.wait_for(core_lock.acquire(), timeout=remaining)
    try:
        if _live_session_is_active():
            raise CardPreviewConflict("live preview is active")
        if not context.current():
            raise CardPreviewConflict("node state changed")
        data = await _capture_transient_preview(
            kind="card",
            core_id=core_id,
            node_id=node_id,
            deadline_monotonic=deadline, expected_connection=context.connection,
        )
        if _live_session_is_active():
            raise CardPreviewConflict("live preview is active")
        if not context.current():
            raise CardPreviewConflict("node is not running")
        return data
    finally:
        core_lock.release()


async def _get_card_preview(core_id: str, node_id: int) -> bytes:
    node_key_value = node_key(core_id, node_id)
    context = PreviewContext.snapshot(task_center.nodes[node_key_value])
    loop = asyncio.get_running_loop()
    with card_preview_tasks_lock:
        task = card_preview_tasks.get(node_key_value)
        if task is None or task.done() or task.get_loop() is not loop or not card_preview_contexts[node_key_value].current():
            interval = max(1, int(config.console.preview_active_interval_seconds))
            deadline = time.monotonic() + min(interval, CARD_PREVIEW_COMMAND_TIMEOUT_SECONDS)
            task = loop.create_task(_run_card_preview_capture(core_id, node_id, deadline, context))
            card_preview_contexts[node_key_value] = context
            card_preview_tasks[node_key_value] = task
            task.add_done_callback(lambda completed, key=node_key_value: _remove_card_preview_task(key, completed))
    try:
        data = await asyncio.shield(task)
    except asyncio.CancelledError as error:
        if task.cancelled() and not context.current():
            raise CardPreviewConflict("node state changed") from error
        raise
    except Exception as error:
        if not context.current() or getattr(error, "error_code", None) in {"node_not_running", "capture_expired", "capture_cancelled"}:
            raise CardPreviewConflict("node state changed") from error
        raise
    if not context.current():
        raise CardPreviewConflict("node state changed")
    return data


def preview_worker_status() -> dict[str, Any]:
    return {
        "running": ops_runtime is not None and ops_runtime.supervisor.progress("preview").state == "healthy",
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


class SelectiveGZipMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_headers = {key.lower(): value for key, value in scope.get("headers", ())}
        accepts_gzip = False
        for token in request_headers.get(b"accept-encoding", b"").decode("latin1").split(","):
            encoding, *parameters = token.split(";")
            if encoding.strip().lower() != "gzip":
                continue
            quality = next((parameter.strip()[2:] for parameter in parameters
                            if parameter.strip().lower().startswith("q=")), "1")
            try:
                enabled = float(quality) > 0
            except ValueError:
                enabled = False
            if enabled:
                accepts_gzip = True
                break
        response_start = None
        body_messages: list[dict[str, Any]] = []
        passthrough = False

        async def collect(message: dict[str, Any]) -> None:
            nonlocal response_start, passthrough
            if message["type"] == "http.response.start":
                response_start = message
                headers = {key.lower(): value for key, value in message.get("headers", ())}
                content_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
                text_response = content_type == b"application/json" or content_type.startswith(b"text/")
                path = scope.get("path", "")
                passthrough = (
                    not text_response or path == "/ops/artifacts" or path.startswith("/ops/artifacts/")
                    or b"content-disposition" in headers or b"content-encoding" in headers
                    or b"content-range" in headers
                    or not 200 <= int(message["status"]) < 300 or int(message["status"]) in (204, 206, 304)
                    or bool(message.get("trailers"))
                )
                if passthrough:
                    await send(message)
            elif message["type"] == "http.response.body":
                if passthrough:
                    await send(message)
                elif message.get("more_body", False):
                    passthrough = True
                    await send(response_start)
                    await send(message)
                else:
                    body_messages.append(message)
            else:
                passthrough = True
                if response_start is not None and not body_messages:
                    await send(response_start)
                await send(message)

        await self.app(scope, receive, collect)
        if response_start is None or passthrough:
            return
        headers = list(response_start.get("headers", ()))
        header_map = {key.lower(): value for key, value in headers}
        content_type = header_map.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        text_response = content_type == b"application/json" or content_type.startswith(b"text/")
        vary_values = [value for key, value in headers if key.lower() == b"vary"]
        vary_tokens = {part.strip().lower() for value in vary_values for part in value.split(b",")}
        if text_response and b"accept-encoding" not in vary_tokens:
            existing = b", ".join(vary_values)
            headers = [(key, value) for key, value in headers if key.lower() != b"vary"]
            headers.append((b"vary", (existing + b", " if existing else b"") + b"Accept-Encoding"))
        body = b"".join(item.get("body", b"") for item in body_messages)
        status = int(response_start["status"])
        no_content_encoding = b"content-encoding" not in header_map
        compress = (
            accepts_gzip and text_response and len(body_messages) == 1 and len(body) >= 1024
            and 200 <= status < 300 and status not in (204, 206, 304) and no_content_encoding
            and b"content-range" not in header_map
            and scope.get("path", "") != "/ops/artifacts"
            and not scope.get("path", "").startswith("/ops/artifacts/")
            and not any(key.lower() == b"content-disposition" for key, _ in headers)
        )
        if compress:
            body = gzip.compress(body, mtime=0)
            headers = [(key, value) for key, value in headers if key.lower() != b"content-length"]
            headers.extend(((b"content-encoding", b"gzip"), (b"content-length", str(len(body)).encode("ascii"))))
        response_start["headers"] = headers
        await send(response_start)
        await send({"type": "http.response.body", "body": body})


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
        and re.fullmatch(r"/cores/[^/]+/nodes/[^/]+/(?:live-)?preview", path) is not None
    )


def _requires_auth(path: str, method: str) -> bool:
    if method.upper() == "OPTIONS":
        return False
    if path in {"/health", "/auth/login", "/auth/session", "/auth/logout"}:
        return False
    if path in {"/docs", "/redoc", "/openapi.json"} or path.startswith("/docs/"):
        return True
    if _is_core_preview_upload(path, method) or (method.upper() == "GET" and CORE_DOWNLOAD_PATH.fullmatch(path)):
        return False
    if method.upper() == "POST" and CORE_BOOT_RELOGIN_PATH.fullmatch(path):
        return False
    protected_prefixes = (
        "/commands",
        "/cores",
        "/dashboard",
        "/emulators",
        "/metrics",
        "/notifications",
        "/nodes",
        "/ops",
        "/proxy",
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


def _event_store_write_succeeded() -> None:
    _mark_event_store_healthy()
    _invalidate_read_snapshot_cache()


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
    if severity.lower() in {"warning", "error", "critical"}:
        code = f"preview:{node_id}:{payload['reason_code']}" if category == "preview" and payload and "reason_code" in payload else action
        log.bind(subsystem=category, core_id=core_id or "", node_id=node_id, error_code=code).log(severity.upper(), message)
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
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
                    on_recorded=(native_crash_collector.on_recorded(action, core_id)
                                 if native_crash_collector is not None else None),
                    on_success=lambda: (
                        running_loop.call_soon_threadsafe(_event_store_write_succeeded)
                        if not running_loop.is_closed() else None
                    ),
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
        _event_store_write_succeeded()
    except Exception as error:
        _mark_event_store_unhealthy(error)


def _handle_config_guard_event(core_id: str, event: dict[str, Any]) -> None:
    action, node_id, message = event.get("action"), event.get("node_id"), event.get("message")
    if (not isinstance(action, str) or action not in CONFIG_GUARD_ACTIONS or type(node_id) is not int
            or node_id < 0 or not isinstance(message, str) or not message.strip()):
        return
    detail = event.get("detail")
    payload = {"source": "core"}
    if isinstance(detail, dict):
        if isinstance(detail.get("reason"), str):
            payload["reason"] = detail["reason"][:80]
        if isinstance(detail.get("changed_keys"), list):
            payload["changed_keys"] = [key[:200] for key in detail["changed_keys"][:50] if isinstance(key, str)]
    critical = action in CONFIG_GUARD_ALERT_ACTIONS
    message = message[:500]
    _record_event(category="node", action=action, message=message, severity="critical" if critical else "warning",
                  core_id=core_id, node_id=node_id, node_key_value=node_key(core_id, node_id), payload=payload)
    if critical:
        async def alert():
            try:
                await notification_service.notify_config_guard_alert(
                    core_id=core_id, node_id=node_id, action=action, message=message, detail=payload,
                )
            except Exception as error:
                log.bind(subsystem="notification", core_id=core_id, node_id=node_id).opt(exception=error).error(
                    "配置守护告警处理失败",
                )

        task = asyncio.create_task(alert())
        config_guard_alert_tasks.add(task)
        task.add_done_callback(config_guard_alert_tasks.discard)


def _boot_relogin_enabled_nodes(core_id: str) -> list[int]:
    jobs = ops_runtime.jobs if ops_runtime is not None else None
    if jobs is None or jobs.login_vault.vault_error:
        return []
    try:
        rows = jobs.login_vault.list_nodes(core_id)
    except LoginVaultError:
        return []
    return sorted(
        int(row["node_id"])
        for row in rows
        if row.get("auto_relogin_enabled")
        and row.get("has_credential")
        and row.get("login_template_id")
        and not row.get("circuit_open")
        and not row.get("pending_attempt")
    )


def _broadcast_boot_relogin_hint(core_id: str | None = None) -> None:
    targets = [core_id] if core_id is not None else list(core_registry.connections.keys())
    for cid in targets:
        conn = core_registry.connections.get(cid)
        if (conn is None or not core_registry.is_current_connection(conn)
                or conn.capabilities.get("boot_relogin") is not True
                or conn.capabilities.get("test_mode")):
            continue
        enabled_nodes = _boot_relogin_enabled_nodes(cid)

        async def _push(target_conn=conn, nodes=enabled_nodes) -> None:
            try:
                async with asyncio.timeout(3.0), target_conn.send_lock:
                    if not core_registry.is_current_connection(target_conn):
                        return
                    await target_conn.websocket.send_json({
                        "type": "core.boot_relogin.hint",
                        "payload": {"enabled_node_ids": nodes},
                    })
            except Exception:
                pass

        try:
            task = asyncio.create_task(_push(), name=f"boot-relogin-hint-{cid}")
            core_connect_tasks.add(task)
            task.add_done_callback(core_connect_tasks.discard)
        except RuntimeError:
            pass


def _finish_boot_relogin_abort(core_id: str, node_id: int, reason: str, opened: bool, epoch: str, *,
                               pending_attempt_id: str | None = None) -> None:
    service, center = ops_runtime.jobs, task_center

    async def finish() -> None:
        if pending_attempt_id is not None:
            await asyncio.sleep(ACQUIRE_GUARD_SECONDS)
            try:
                node = service.login_vault.get_node_summary(core_id, node_id)
            except LoginVaultError:
                return
            if (node is None or not node["auto_relogin_enabled"]
                    or (node["pending_attempt"] or {}).get("attempt_id") != pending_attempt_id):
                return
            _record_event(category="ops", action="boot_relogin_pending_unconfirmed", severity="critical",
                          core_id=core_id, node_id=node_id, message="自动重登已发密，结果未确认；暂停该节点的自动重登")
        for attempt in range(3):
            try:
                await center.handle_boot_relogin_abort(
                    core_id, node_id, reason=reason, circuit_opened=opened, run_epoch=epoch,
                )
                break
            except (OSError, RuntimeError, ValueError) as error:
                log.bind(subsystem="task_center", core_id=core_id, node_id=node_id).warning(
                    "自动重登中止后的停机未确认（第 {} 次）：{}", attempt + 1, type(error).__name__,
                )
                if attempt < 2:
                    await asyncio.sleep(5)
        if opened:
            await notification_service.notify_boot_relogin_alert(core_id=core_id, node_id=node_id, reason=reason)

    task = asyncio.create_task(finish(), name=f"boot-relogin-abort-{core_id}-{node_id}")
    core_connect_tasks.add(task)
    task.add_done_callback(core_connect_tasks.discard)


def _record_config_guard_action(
    core_id: str,
    action: str,
    succeeded: list[int],
    failed_count: int,
    *,
    updated_fields: list[str] | None = None,
) -> None:
    if succeeded and action in ("enroll", "adopt", "restore", "reset_circuit"):
        task_center.clear_config_guard_backoff(core_id, succeeded)
    payload: dict[str, Any] = {"succeeded_node_ids": succeeded, "failed_count": failed_count}
    if updated_fields:
        payload["changed_keys"] = updated_fields
    _record_event(category="ops", action=f"config_guard_{action}", core_id=core_id,
                  message=f"配置守护 {action}：成功 {len(succeeded)} 项，失败 {failed_count} 项",
                  payload=payload)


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


def _resolve_proxy_route(core_id: str, node_id: int) -> dict[str, str] | None:
    info = build_node_proxy_info(config, core_registry, core_id, node_id)
    if not info or not info["gateway_applied"]:
        return None
    active = info["active_egress_id"] if info["active_egress_type"] else None
    return {
        "primary_egress_id": info["primary_egress_id"] or "",
        "primary_egress_name": info["primary_egress_name"] or "",
        "active_egress_id": active or "",
        "active_egress_name": info["active_egress_name"] if active else "",
    }


def _new_proxy_binding_service(state: BindingState) -> ProxyBindingService:
    jobs = OpsService(OpsStore(state.path.parent / "ldplayer2_ops.sqlite3"), core_registry, task_center,
                      _record_event, commit_runtime_mode=_commit_verified_performance_mode,
                      register_cloned_nodes=_register_cloned_nodes,
                      unregister_removed_nodes=_unregister_removed_nodes)
    jobs.proxy = ProxyBindingService(
        state, lambda: config, lambda: core_registry, lambda: task_center,
        config_apply_lock, _apply_proxy_binding_config, _broadcast_core_config_updates, jobs,
    )
    return jobs.proxy


def _initialize_backend_runtime() -> None:
    global _backend_runtime_initialized
    global backend_config_load_result, config, config_backups
    global core_registry, notification_service, operational_events
    global remote_commands, task_center, proxy_bindings, script_trace_store

    if _backend_runtime_initialized:
        return
    with _backend_runtime_lock:
        if _backend_runtime_initialized:
            return

        next_load_result = _load_backend_startup_config()
        next_config = next_load_result.value
        next_core_registry = RemoteCoreRegistry(config=next_config)
        next_remote_commands = RemoteCommandAPI(next_core_registry)
        next_script_trace_store = ScriptTraceStore(Path(next_config.console.metrics_db).parent)
        next_task_center = TaskCenter(
            commands=next_remote_commands, config=next_config, proxy_route_resolver=_resolve_proxy_route,
            admission=UnifiedAdmission(),
        )
        next_task_center.metrics.on_detection_event_written = _invalidate_read_snapshot_cache
        next_task_center.script_trace_store = next_script_trace_store
        next_operational_events = OperationalEventStore(
            legacy_db_path=next_config.console.metrics_db,
            timeline_event_retention_days=next_config.console.timeline_event_retention_days,
        )
        next_notification_service = NotificationService(
            config=next_config,
            task_center=next_task_center,
            operational_events=next_operational_events,
            core_registry=next_core_registry,
        )
        next_core_registry.proxy_status_listener = ProxyStatusObserver(
            _record_event, next_notification_service.request_evaluate,
        )
        next_core_registry.node_reboot_request_listener = next_task_center.handle_core_node_reboot_request
        next_core_registry.node_script_signal_listener = next_task_center.handle_core_node_script_signal
        next_core_registry.node_memory_run_listener = lambda core_id, payload: asyncio.to_thread(
            next_task_center.record_core_memory_run, core_id, payload,
        )
        next_core_registry.config_guard_event_listener = _handle_config_guard_event
        next_config_backups = ConfigBackupStore(PROJECT_ROOT / "data" / "config_backups")
        binding_state = BindingState(PROJECT_ROOT / "data" / "proxy_bindings_state.json")
        binding_state.retain_nodes(next_config.node_keys)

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
        proxy_receiver_revocations.clear()
        remote_commands = next_remote_commands
        task_center = next_task_center
        script_trace_store = next_script_trace_store
        proxy_bindings = _new_proxy_binding_service(binding_state)
        task_center.is_node_relogin_blocked = proxy_bindings.ops.login_vault.is_node_relogin_blocked
        task_center.pending_relogin_run_epoch = proxy_bindings.ops.login_vault.pending_relogin_run_epoch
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
TIMELINE_EVENT_CURSOR_VERSION = 4
TIMELINE_EVENT_PAGE_LIMIT_DEFAULT = 2000
TIMELINE_EVENT_PAGE_LIMIT_MAX = 5000
TIMELINE_EVENT_QUERY_CHUNK_SIZE = 256


def _timeline_queries() -> timeline_queries.TimelineQueries:
    return timeline_queries.TimelineQueries(
        task_center=task_center,
        operational_events=operational_events,
        core_registry=core_registry,
        node_event_limit_max=NODE_EVENT_LIMIT_MAX,
        significant_detection_results=SIGNIFICANT_DETECTION_RESULTS,
        significant_detection_skips=SIGNIFICANT_DETECTION_SKIPS,
        stuck_detection_types=STUCK_PREVIEW_DETECTION_TYPES,
        stuck_operational_types=STUCK_PREVIEW_OPERATIONAL_TYPES,
        stuck_event_types=STUCK_PREVIEW_EVENT_TYPES,
        nearby_detection_seconds=NEARBY_DETECTION_EVENT_SECONDS,
        stuck_page_limit_max=STUCK_PREVIEW_PAGE_LIMIT_MAX,
        stuck_source_order=STUCK_PREVIEW_SOURCE_ORDER,
        timeline_event_kinds=TIMELINE_EVENT_KINDS,
        timeline_source_order=TIMELINE_EVENT_SOURCE_ORDER,
        timeline_cursor_version=TIMELINE_EVENT_CURSOR_VERSION,
        timeline_page_limit_max=TIMELINE_EVENT_PAGE_LIMIT_MAX,
        query_chunk_size=TIMELINE_EVENT_QUERY_CHUNK_SIZE,
        script_trace_store=script_trace_store,
    )


def _event_decode_cursor(cursor: str | None) -> dict[str, Any] | None:
    return timeline_queries.decode_event_cursor(cursor, source_order=STUCK_PREVIEW_SOURCE_ORDER)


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
    return _timeline_queries().stuck_preview_dashboard_response(
        day, start_day, end_day, summary, limit, cursor, event_types, node_key,
    )


def _node_events_response(
    core_id: str, node_id: int, limit: int, before: datetime | None, cursor: dict[str, Any] | None,
) -> dict[str, Any]:
    return _timeline_queries().node_events_response(core_id, node_id, limit, before, cursor)


def _timeline_events_page_response(
    core_id: str,
    node_id: int,
    *,
    start_ms: int,
    end_ms: int,
    limit: int,
    cursor: str | None,
) -> dict[str, Any]:
    return _timeline_queries().timeline_events_page_response(
        core_id, node_id, start_ms=start_ms, end_ms=end_ms, limit=limit, cursor=cursor,
    )


def _timeline_events_summary_response(
    core_id: str,
    node_id: int,
    *,
    start_ms: int,
    end_ms: int,
    bucket_count: int,
) -> dict[str, Any]:
    return _timeline_queries().timeline_events_summary_response(
        core_id, node_id, start_ms=start_ms, end_ms=end_ms, bucket_count=bucket_count,
    )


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
    if any(part in lowered for part in SENSITIVE_CONFIG_PATH_PARTS) or (
        lowered.startswith("proxy.egresses.") and lowered.endswith(".username")
    ):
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
        from_backup=backup_id is not None,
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
        auth_session_invalidated=auth_session_invalidated,
    )
    await _broadcast_core_config_updates()
    _invalidate_read_snapshot_cache()
    notification_service.request_evaluate("settings_updated")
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
    path = request.url.path
    locator_test = re.fullmatch(r"/ops/cores/[^/]+/nodes/[^/]+/login-templates/test-locator", path) is not None
    if _requires_auth(path, request.method):
        try:
            _validate_auth_headers(request.headers)
        except HTTPException as error:
            return JSONResponse(status_code=error.status_code, content={"detail": error.detail},
                                headers={"Cache-Control": "no-store"} if locator_test else None)
    response = await call_next(request)
    if locator_test or CORE_BOOT_RELOGIN_PATH.fullmatch(path) or path.startswith("/ops/login-vault/"):
        response.headers["Cache-Control"] = "no-store"
    return response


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


class NodeOperationRequest(BaseModel):
    action: Literal["launch", "quit", "reboot", "screenshot"]
    mode: Mode | None = None
    screenshot_name: str | None = None


class BatchNodeOperationTarget(BaseModel):
    core_id: str = "default"
    node_id: int = Field(ge=0)

    class Config:
        extra = "forbid"


class BatchNodeOperationsRequest(BaseModel):
    action: Literal["launch", "quit", "reboot", "screenshot"]
    targets: list[BatchNodeOperationTarget] = Field(min_length=1, max_length=256)
    mode: Mode | None = None

    class Config:
        extra = "forbid"


class CancelQueuedNodeOperationsRequest(BaseModel):
    op_ids: list[str] | None = Field(default=None, max_length=512)

    class Config:
        extra = "forbid"


MAX_CONCURRENT_BATCH_OPS_PER_CORE = 4


class NodeManualOperationManager:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.active_by_node: dict[str, str] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._core_semaphores: dict[str, asyncio.Semaphore] = {}
        self._cancel_reasons: dict[str, str] = {}

    def core_semaphore(self, core_id: str) -> asyncio.Semaphore:
        semaphore = self._core_semaphores.get(core_id)
        if semaphore is None:
            semaphore = asyncio.Semaphore(MAX_CONCURRENT_BATCH_OPS_PER_CORE)
            self._core_semaphores[core_id] = semaphore
        return semaphore

    def cancel_reason(self, op_id: str) -> str | None:
        return self._cancel_reasons.pop(op_id, None)

    def active(self, key: str) -> dict[str, Any] | None:
        op_id = self.active_by_node.get(key)
        return deepcopy(self.records[op_id]) if op_id in self.records else None

    def add(self, record: dict[str, Any], task: asyncio.Task[None]) -> None:
        self.records[record["op_id"]] = record
        self.active_by_node[record["node_key"]] = record["op_id"]
        self.tasks[record["op_id"]] = task
        task.add_done_callback(lambda _task, op_id=record["op_id"]: self.tasks.pop(op_id, None))
        self._prune()

    def finish(self, record: dict[str, Any]) -> None:
        if self.active_by_node.get(record["node_key"]) == record["op_id"]:
            self.active_by_node.pop(record["node_key"], None)
        self._prune()

    def cancel_queued(
        self,
        op_ids: Iterable[str] | None = None,
        *,
        reason: str = "已取消排队",
    ) -> list[dict[str, Any]]:
        target_ids = set(op_ids) if op_ids is not None else None
        cancelled: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).isoformat()
        for op_id, record in list(self.records.items()):
            if target_ids is not None and op_id not in target_ids:
                continue
            if record.get("status") != "queued" or record.get("finished_at") is not None:
                continue
            task = self.tasks.get(op_id)
            self._cancel_reasons[op_id] = reason
            record.update(
                status="failed",
                phase="已取消",
                error=reason,
                error_code="operation_cancelled",
                finished_at=now,
            )
            if self.active_by_node.get(record["node_key"]) == op_id:
                self.active_by_node.pop(record["node_key"], None)
            if task is not None and not task.done():
                task.cancel()
            cancelled.append(deepcopy(record))
        self._prune()
        return cancelled

    def list(self, *, core_id: str | None = None, node_id: int | None = None) -> list[dict[str, Any]]:
        self._prune()
        rows = [record for record in self.records.values()
                if (core_id is None or record["core_id"] == core_id)
                and (node_id is None or record["node_id"] == node_id)]
        return deepcopy(sorted(rows, key=lambda record: record["created_at"], reverse=True))

    def get(self, op_id: str) -> dict[str, Any] | None:
        self._prune()
        record = self.records.get(op_id)
        return deepcopy(record) if record is not None else None

    def _prune(self) -> None:
        now = datetime.now(timezone.utc)
        active_ids = {op_id for op_id, record in self.records.items() if record["finished_at"] is None}
        finished = []
        for op_id, record in self.records.items():
            if op_id in active_ids:
                continue
            finished_at = datetime.fromisoformat(record["finished_at"])
            if finished_at.utcoffset() is None:
                finished_at = finished_at.replace(tzinfo=timezone.utc)
            if (now - finished_at).total_seconds() <= 300:
                finished.append(record)
        finished_limit = 50 - len(active_ids) if len(active_ids) <= 25 else 50
        if len(finished) > finished_limit:
            finished.sort(key=lambda record: record["created_at"], reverse=True)
            finished = finished[:max(0, finished_limit)]
        keep = active_ids | {record["op_id"] for record in finished}
        for op_id in self.records.keys() - keep:
            record = self.records.pop(op_id)
            self._cancel_reasons.pop(op_id, None)
            if self.active_by_node.get(record["node_key"]) == op_id:
                del self.active_by_node[record["node_key"]]

    async def close(self) -> None:
        tasks = tuple(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._core_semaphores.clear()
        self._cancel_reasons.clear()


node_manual_operations = NodeManualOperationManager()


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


class PersistentNodeConfigPatch(BaseModel):
    name: StrictStr | None = Field(default=None, min_length=1, max_length=60)
    plan_id: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    automation_enabled: StrictBool | None = None

    class Config:
        extra = "forbid"


class NodeAutomationStateRequest(BaseModel):
    enabled: StrictBool
    stop_running: StrictBool = False

    class Config:
        extra = "forbid"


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
        key = str(session["node_key"])
        node = task_center.nodes.get(key)
        active_login = _allows_active_login_live_preview(str(session["core_id"]), int(session["node_id"]))
        if active_login:
            return node is None or _node_is_config_tombstone(key)
        return node is None or _node_is_config_tombstone(key) or task_center.is_maintenance_target(key) or not node.status
    if reason == "frame_timeout":
        now = datetime.now()
        waited = (now - session["started_at"]).total_seconds()
        if (session.get("stream_mode") == "ws" and not session["core_ws_connected"]
                and waited > LIVE_STREAM_CONNECT_TIMEOUT_SECONDS):
            return True
        if session["frame_version"] == 0:
            return waited > LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS
        activity = session["last_activity_at"]
        return activity is not None and (now - activity).total_seconds() > LIVE_PREVIEW_COMMAND_TIMEOUT_SECONDS
    return True


async def _send_live_control(connection: CoreConnection, message_type: str, payload: dict[str, Any]) -> None:
    async with asyncio.timeout(1.0):
        async with connection.send_lock:
            if message_type == "live.start" and not _allows_active_login_live_preview(connection.core_id, int(payload["node_id"])):
                task_center.require_no_maintenance(node_key=node_key(connection.core_id, payload["node_id"]))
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


def _mark_live_frame(session: dict[str, Any]) -> None:
    live_stream.mark_live_frame(session, now=datetime.now, monotonic=time.monotonic)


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
        except MaintenanceConflict:
            await _stop_live_session(session_id, "node_stopped")
            return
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
        elif _live_stop_condition_still_applies("frame_timeout", session):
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
    intended_action: str | None = None

    try:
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
                intended_action = "auto_resume_on_backend_startup"
                changed = await task_center.resume()
                if changed is False:
                    task_center._backend_startup_automation_consumed = True
                    return
                action = intended_action
                wake_reason = "backend_startup_auto_resume"
            else:
                intended_action = "auto_start_on_backend_startup"
                changed = await task_center.start()
                if changed is False:
                    task_center._backend_startup_automation_consumed = True
                    return
                action = intended_action
                wake_reason = "backend_startup_auto_start"
        elif marker is not None and restored_status == "running" and resume_available:
            intended_action = "auto_resume_after_backend_restart"
            changed = await task_center.resume()
            if changed is False:
                task_center._backend_startup_automation_consumed = True
                return
            action = intended_action
            wake_reason = "backend_auto_restart_resume"
    except MaintenanceConflict as error:
        task_center._backend_startup_automation_consumed = True
        log.warning(
            "task center startup automation skipped due to active maintenance (intended_action={}): {}",
            intended_action,
            error,
        )
        _record_event(
            category="task_center",
            action="auto_run_skipped_due_to_maintenance",
            severity="warning",
            message=f"task center startup automation skipped due to active maintenance: {error}",
            payload={
                "auto_run_enabled": auto_run_enabled,
                "marker_present": marker is not None,
                "restored_snapshot_status": restored_status,
                "intended_action": intended_action,
                "error": str(error),
            },
        )
        _invalidate_read_snapshot_cache()
        return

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


async def _runtime_window_cleanup_loop(progress: Progress | None = None) -> None:
    while True:
        try:
            if progress is not None:
                progress.advance(wait=RUNTIME_WINDOW_CLEANUP_INTERVAL_SECONDS)
            await asyncio.sleep(RUNTIME_WINDOW_CLEANUP_INTERVAL_SECONDS)
            if progress is not None:
                progress.advance(budget=180, detail="cleaning runtime windows and retired nodes")
            if task_center.lifecycle_state in {"stopped", "paused"} and task_center.node_tombstones:
                await task_center.reconcile_node_tombstones()
            await _cleanup_expired_runtime_windows()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.bind(subsystem="runtime_window_cleanup").opt(exception=error).warning("runtime window cleanup failed")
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
    if task_center.lifecycle_state in {"paused", "stopped"}:
        return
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
    _validate_backend_startup_security()
    ops_runtime.jobs.restore()
    await _cleanup_expired_runtime_windows()
    if task_center.node_tombstones:
        await task_center.reconcile_node_tombstones()
    _schedule_preview_history_index_rebuild()
    ops_runtime.supervisor.start()
    if _backend_startup_automation_enabled:
        await _maybe_resume_after_backend_auto_restart()


async def _shutdown_backend_runtime() -> None:
    await node_manual_operations.close()
    await asyncio.gather(*host_resource_writes.values())
    last_host_resource_sample.clear()
    await ops_runtime.supervisor.close()
    await ops_runtime.jobs.close()
    await core_registry.close_connection_cleanup_tasks()
    connect_tasks = (*core_connect_tasks, *config_guard_alert_tasks, *tombstone_reconcile_tasks)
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
    diagnostic_task = None
    reconcile_task = None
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
        capabilities = payload.get("capabilities")
        ws_host = websocket.client.host if websocket.client else None
        connection = CoreConnection(
            core_id,
            websocket,
            capabilities=capabilities if isinstance(capabilities, dict) else {},
            is_secure_or_loopback=(websocket.url.scheme == "wss" or is_loopback_client_host(ws_host)),
        )
        if connection.capabilities.get("boot_relogin") is True and not connection.capabilities.get("test_mode"):
            connection.boot_relogin_token = token_urlsafe(32)
        async with connection.send_lock:
            await websocket.send_json({
                "type": "core.hello.ok",
                "payload": {
                    "core_id": core_id,
                    "preview_jpeg_quality": config.console.preview_jpeg_quality,
                    "config": core_registry.core_config_payload(core_id, capabilities=connection.capabilities),
                    **(
                        {
                            "boot_relogin_token": connection.boot_relogin_token,
                            "boot_relogin_enabled_nodes": _boot_relogin_enabled_nodes(core_id),
                        }
                        if connection.boot_relogin_token
                        else {}
                    ),
                },
            })
        previous_connection = core_registry.connections.get(core_id)
        try:
            await core_registry.register(core_id, websocket, token=token, connection=connection)
        except RemoteCoreError as error:
            await websocket.close(code=1008, reason=str(error))
            return
        if previous_connection is not None and previous_connection.boot_relogin_token:
            task_center.clear_boot_relogin_guard(core_id)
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
        if ops_runtime is not None:
            reconcile_task = asyncio.create_task(ops_runtime.jobs.reconcile(connection))
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict):
                if not core_registry.is_current_connection(connection):
                    break
                if message.get("type") == "core.diagnostics.batch":
                    if ops_runtime is not None and (diagnostic_task is None or diagnostic_task.done()):
                        if diagnostic_task is not None:
                            diagnostic_task.result()
                        diagnostic_task = asyncio.create_task(
                            ops_runtime.receive_batch(core_registry, connection, message.get("payload")),
                        )
                    continue
                if ops_runtime is not None and message.get("type") == "core.ops.event":
                    await ops_runtime.jobs.receive_event(connection, message.get("payload"))
                    continue
                if message.get("type") == "core.heartbeat" and isinstance(payload := message.get("payload"), dict):
                    if ops_runtime is not None:
                        ops_runtime.jobs.observe_gate(connection, payload)
                    if not (connection.capabilities.get("test_mode") or payload.get("test_mode")):
                        if (memory := validated_host_memory(payload.get("host_memory"))) is not None:
                            seq = payload.get("host_memory_sample_seq")
                            task_center.admission.record_host_memory(
                                connection.core_id, connection, memory,
                                sample_seq=seq if type(seq) is int and seq >= 0 else None,
                            )
                        _schedule_host_resource_sample(connection.core_id, payload)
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
        if reconcile_task is not None:
            reconcile_task.cancel()
            await asyncio.gather(reconcile_task, return_exceptions=True)
        if diagnostic_task is not None:
            diagnostic_task.cancel()
            await asyncio.gather(diagnostic_task, return_exceptions=True)
        if core_id and connection is not None:
            await _handle_core_disconnect(core_id, connection)


def _schedule_host_resource_sample(core_id: str, payload: dict[str, Any]) -> None:
    now = time.monotonic()
    last_sample = last_host_resource_sample.get(core_id)
    if core_id in host_resource_writes or (last_sample is not None and now - last_sample < 20):
        return
    memory = validated_host_memory(payload.get("host_memory"))
    if memory is None:
        return
    recorded_at = datetime.now(timezone.utc)
    cpu = _validated_cpu_percent(payload.get("host_cpu_percent"))
    metrics = task_center.metrics

    async def record() -> None:
        try:
            await asyncio.to_thread(
                metrics.record_host_resource_sample, core_id, host_memory=memory, cpu_percent=cpu, recorded_at=recorded_at,
            )
        except Exception as error:
            log.bind(core_id=core_id).warning(f"failed to record host resource sample: {error}")
        finally:
            host_resource_writes.pop(core_id, None)

    last_host_resource_sample[core_id] = now
    host_resource_writes[core_id] = asyncio.create_task(record(), name=f"host-resource-sample-{core_id}")


async def _after_production_core_connect(connection: CoreConnection) -> None:
    if core_registry.connections.get(connection.core_id) is not connection:
        return
    _wake_preview_worker("core_connect")
    await core_registry.send_proxy_config_update(connection)
    try:
        await task_center.reconcile_node_tombstones()
    except Exception as error:
        log.warning(f"node tombstone cleanup after core {connection.core_id} connected failed: {error}")


async def _handle_core_disconnect(core_id: str, connection: Any) -> bool:
    disconnected = await core_registry.unregister(core_id, connection)
    if not disconnected:
        return False
    if getattr(connection, "boot_relogin_token", None):
        task_center.clear_boot_relogin_guard(core_id)
        task_center.request_replan("Core disconnected during boot relogin")
    if ops_runtime is not None:
        ops_runtime.jobs.disconnected(connection)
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
    task_center.require_no_maintenance(node_key=node.key)
    if _live_session_is_active():
        raise HTTPException(status_code=409, detail="live preview is active")
    if not bool(node.status):
        raise HTTPException(status_code=409, detail="node is not running")
    if core_id not in _connected_non_test_core_ids():
        raise HTTPException(status_code=409, detail="core is not connected")
    try:
        data = await _get_card_preview(core_id, node_id)
    except MaintenanceConflict:
        raise
    except CardPreviewConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except asyncio.TimeoutError as error:
        raise HTTPException(status_code=504, detail="card preview request expired") from error
    except asyncio.CancelledError as error:
        if _live_session_is_active():
            raise HTTPException(status_code=409, detail="live preview is active") from error
        raise
    except Exception as error:
        reason = getattr(error, "error_code", None) or "capture_failed"
        log.bind(subsystem="preview", core_id=core_id, node_id=node_id,
                 error_code=f"card:{node_id}:{reason}").debug("card preview failed: {}", error)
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
    active_login = _allows_active_login_live_preview(core_id, node_id)
    if not active_login:
        task_center.require_no_maintenance(node_key=node_key_value)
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
        node = task_center.nodes.get(node_key_value)
        connection = core_registry.connections.get(core_id)
        if (node is None or _node_is_config_tombstone(node_key_value)
                or not core_registry.has_configured_node(core_id, node_id)):
            raise HTTPException(status_code=404, detail="node not found")
        active_login = _allows_active_login_live_preview(core_id, node_id)
        if not active_login and not bool(node.status):
            raise HTTPException(status_code=409, detail="node is not running")
        if (connection is None or connection.revoked_reason is not None or connection.capabilities.get("test_mode")
                or core_id not in _connected_non_test_core_ids()):
            raise HTTPException(status_code=409, detail="core is not connected")
        if not active_login:
            task_center.require_no_maintenance(node_key=node_key_value)
        if live_session is not None:
            raise HTTPException(status_code=409, detail="another live preview session is active")
        capabilities = connection.capabilities
        stream_mode = "ws" if not capabilities.get("test_mode") and capabilities.get("live_stream") == "ws" else "poll"
        input_supported = stream_mode == "ws" and capabilities.get("live_input") is True
        input_text_supported = input_supported and capabilities.get("live_input_text") is True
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
            "input_text_supported": input_text_supported,
            "codec": codec,
            "codec_mime": None,
            "fmp4_init": None,
            "fmp4_init_gen": 0,
            "fmp4_gen_ready": False,
            "fmp4_init_at": None,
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
        except MaintenanceConflict:
            await _stop_live_session(session_id, "node_stopped")
            raise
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
    return live_stream.live_ws_json(message, max_bytes=LIVE_STREAM_TEXT_MAX_BYTES)


async def _live_ws_hello(websocket: WebSocket) -> dict[str, Any]:
    try:
        async with asyncio.timeout(CORE_WS_HELLO_TIMEOUT_SECONDS):
            return _live_ws_json(await websocket.receive()) or {}
    except (TimeoutError, WebSocketDisconnect):
        return {}


def _sanitize_live_input(payload: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any] | None:
    return live_stream.sanitize_live_input(payload, identity, keycodes=LIVE_INPUT_KEYCODES)


def _sanitize_live_input_ack(payload: dict[str, Any]) -> dict[str, Any] | None:
    return live_stream.sanitize_live_input_ack(payload, _live_input_identity(payload), keycodes=LIVE_INPUT_KEYCODES)


def _set_live_fmp4_init(session: dict[str, Any], data: bytes | None, init_gen: int = 0) -> None:
    live_stream.set_live_fmp4_init(session, data, init_gen, monotonic=time.monotonic)


def _accept_live_fmp4(session: dict[str, Any], data: bytes) -> None:
    live_stream.accept_live_fmp4(
        session,
        data,
        upload_max_bytes=PREVIEW_UPLOAD_MAX_BYTES,
        max_bytes=LIVE_FMP4_MAX_BYTES,
        max_chunks=LIVE_FMP4_MAX_CHUNKS,
        set_init=_set_live_fmp4_init,
        mark_frame=_mark_live_frame,
    )


def _accept_live_meta(session: dict[str, Any], payload: dict[str, Any]) -> None:
    live_stream.accept_live_meta(session, payload, clear_init=_set_live_fmp4_init)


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
                            (session["codec"] == "h264" and capture_mode == "h264" and session["fmp4_gen_ready"])
                            or (session["codec"] == "jpeg" and capture_mode in ("raw", "fallback_png", "host_shm")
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
    waiting_init: bytes | None = None
    keyframe_wait_started_at: float | None = None
    last_status_sent_at = 0.0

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
            now = time.monotonic()
            structural = {key: value for key, value in status.items() if key not in {
                "fps", "last_frame_at", "frame_version", "lease_expires_at",
            }}
            prior_structural = None if last_status is None else {key: value for key, value in last_status.items() if key not in {
                "fps", "last_frame_at", "frame_version", "lease_expires_at",
            }}
            status_changed = status != last_status
            if last_status is None or structural != prior_structural or (status_changed and now - last_status_sent_at >= 0.5):
                async with asyncio.timeout(2.0):
                    await websocket.send_json({"type": "status", "payload": status})
                last_status = status
                last_status_sent_at = now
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

            wait_seconds = 1.0
            if is_h264:
                if session["fmp4_init"] is not init:
                    continue
                if waiting_init is not init:
                    waiting_init = init
                    sent_init_gen = 0
                    next_seq = None
                    keyframe_requested_at = None
                    keyframe_wait_started_at = None
                if init is not None:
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
                                keyframe_wait_started_at = None
                                break
                        if sent_init_gen != init_gen:
                            now = time.monotonic()
                            if keyframe_wait_started_at is None:
                                keyframe_wait_started_at = now
                            grace_remaining = session["fmp4_init_at"] + 0.5 - now
                            if grace_remaining > 0 and not session["fmp4_gen_ready"]:
                                wait_seconds = min(wait_seconds, grace_remaining)
                            else:
                                last_request = session["fmp4_keyframe_requested_at"]
                                if last_request is None or now - last_request >= LIVE_KEYFRAME_COOLDOWN_SECONDS:
                                    last_request = session["fmp4_keyframe_requested_at"] = now
                                    asyncio.create_task(_request_live_keyframe(session))
                                keyframe_requested_at = keyframe_wait_started_at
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
                if keyframe_wait_started_at is not None and time.monotonic() - keyframe_wait_started_at >= LIVE_KEYFRAME_WAIT_SECONDS:
                    return
            else:
                if data is not None and status["frame_version"] != frame_version:
                    async with asyncio.timeout(2.0):
                        await websocket.send_bytes(data)
                    frame_version = status["frame_version"]
            if keyframe_requested_at is not None and is_h264:
                wait_seconds = min(wait_seconds, keyframe_wait_started_at + LIVE_KEYFRAME_WAIT_SECONDS - time.monotonic())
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
                    elif command["action"] == "text" and not session["input_text_supported"]:
                        error = "当前连接不支持键盘文本输入"
                    elif (_allows_active_login_live_preview(str(session["core_id"]), int(session["node_id"]))
                          and not _allows_manual_login_live_preview(str(session["core_id"]), int(session["node_id"]))):
                        error = "自动登号执行中，当前仅支持只读直播围观（进入人工接管后自动解锁操控）"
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
                if (session["core_ws_ready"] and _live_core_ws_is_current(session, core_ws)
                        and (not task_center.is_maintenance_target(session["node_key"])
                             or _allows_manual_login_live_preview(str(session["core_id"]), int(session["node_id"])))):
                    async with asyncio.timeout(1.0):
                        await core_ws.send_json({"type": "live.input", "viewer_gen": viewer_gen, **command})
                    continue
        except (TimeoutError, OSError, RuntimeError, WebSocketDisconnect) as error:
            if command["action"] == "text":
                log.warning(f"live keyboard input forwarding failed for {session['node_key']}")
            else:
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
        viewer_gen = None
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
            viewer_gen = session["viewer_ws_gen"]
    if session is None:
        await _close_live_ws(websocket, 1008)
        return

    core_ws = session.get("core_ws")
    if session["viewer_ws_gen"] > 1 and core_ws is not None and session.get("core_ws_ready"):
        try:
            async with session["core_ws_send_lock"]:
                async with asyncio.timeout(1.0):
                    await core_ws.send_json({
                        "type": "live.viewer_gen", "session_id": session["session_id"],
                        "viewer_gen": viewer_gen,
                    })
        except BaseException:
            async with live_session_lock:
                if live_session is session and session["viewer_ws"] is websocket and session["viewer_ws_gen"] == viewer_gen:
                    session["viewer_ws"] = None
                    session["viewer_ws_token"] = None
            await _close_live_ws(websocket)
            raise

    async with live_session_lock:
        if (live_session is not session or session["viewer_ws"] is not websocket
                or session["viewer_ws_gen"] != viewer_gen):
            sender = None
        else:
            sender = asyncio.create_task(_send_live_viewer(websocket, session, token))
            session["viewer_ws_task"] = sender
    if sender is None:
        await _close_live_ws(websocket)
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


async def _poll_daily():
    return await read_snapshot_cache.shared("daily", lambda: asyncio.to_thread(task_center.metrics.get_daily))


def _copy_node_card(node: dict) -> dict:
    card = node.copy()
    for key in ("daily_metrics", "current_plan", "attention_reasons"):
        if card.get(key) is not None:
            card[key] = card[key].copy()
    for key in ("runtime_windows", "run_active_tasks", "run_active_task_results"):
        if card.get(key) is not None:
            card[key] = deepcopy(card[key]) if card[key] else card[key].copy()
    return card


def _attach_active_ops(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        jobs = ops_runtime.jobs if ops_runtime is not None else None
        active_map = jobs.active_node_ops_map() if jobs is not None else {}
    except Exception:
        active_map = {}
    for card in cards:
        card["active_ops"] = active_map.get(card.get("node_key"))
    return cards


def _build_dashboard_ops_maintenance() -> dict[str, Any]:
    admission_obj = getattr(task_center, "admission", None)
    admission = admission_obj.snapshot() if admission_obj is not None else {}
    active_jobs = 0
    recovery_jobs = 0
    try:
        jobs = ops_runtime.jobs if ops_runtime is not None else None
        if jobs is not None:
            summary = jobs.summary()
            active_jobs = int(summary.get("active_jobs") or 0)
            recovery_jobs = int(summary.get("recovery_required_jobs") or 0)
    except Exception:
        pass
    host_exclusive_cores = [str(core_id) for core_id in (admission.get("host_exclusive_cores") or ())]
    blocking = bool(admission_obj.maintenance_conflicts()) if admission_obj is not None else False
    return {
        "blocking_task_center": blocking,
        "active_jobs": active_jobs,
        "recovery_required_jobs": recovery_jobs,
        "host_exclusive_cores": host_exclusive_cores,
        "maintenance_occupied": int(admission.get("maintenance_occupied") or 0),
    }


class AcknowledgeAlertsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all", "node"] = "all"
    core_id: str | None = None
    node_id: int | None = Field(default=None, ge=0, le=29990)


@router.post("/dashboard/alerts/acknowledge")
async def acknowledge_dashboard_alerts(
    payload: AcknowledgeAlertsRequest | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    req = payload or AcknowledgeAlertsRequest()
    core_id: str | None = None
    node_id: int | None = None
    if req.scope == "node":
        if req.node_id is None:
            raise HTTPException(status_code=422, detail="单节点清除必须指定 node_id")
        core_id = _validate_core_id_for_http(req.core_id or "default")
        node_id = int(req.node_id)
        if not task_center.has_node(node_id, core_id=core_id):
            raise HTTPException(status_code=404, detail="node not found")

    cleared_mass_drops = 0
    mass_drop_latest_event_id = 0
    if req.scope == "all":
        mass_drops = await asyncio.to_thread(
            build_recent_mass_drops,
            operational_events,
            after_event_id=int(getattr(task_center, "mass_drop_ack_event_id", 0) or 0),
        )
        cleared_mass_drops = int(mass_drops.get("total_count") or 0)
        for core_entry in mass_drops.get("cores") or ():
            event_id = int(core_entry.get("latest_event_id") or 0)
            if event_id > mass_drop_latest_event_id:
                mass_drop_latest_event_id = event_id

    result = task_center.acknowledge_alerts(
        scope=req.scope,
        core_id=core_id,
        node_id=node_id,
        mass_drop_latest_event_id=mass_drop_latest_event_id,
    )
    result["cleared_mass_drops"] = cleared_mass_drops
    read_snapshot_cache.invalidate()
    operational_events.record(
        category="system",
        action="alerts_acknowledged",
        severity="info",
        core_id=core_id,
        node_id=node_id,
        node_key=node_key(core_id, node_id) if core_id is not None and node_id is not None else None,
        message=(
            f"已清除节点 {core_id}:{node_id} 历史异常告警"
            if req.scope == "node"
            else f"已一键清除历史异常告警（节点 {result['cleared_nodes']}、爆发 {result['cleared_burst_alerts']}、集中掉线 {cleared_mass_drops}）"
        ),
        payload=result,
    )
    return result


@router.get("/dashboard/status")
async def dashboard_status(
    include_nodes: bool = True,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    async def build_snapshot() -> dict[str, Any]:
        mass_drop_ack_id = int(getattr(task_center, "mass_drop_ack_event_id", 0) or 0)
        daily, drops = await asyncio.gather(
            _poll_daily(),
            asyncio.to_thread(build_recent_mass_drops, operational_events, after_event_id=mass_drop_ack_id),
        )
        return {**task_center.get_dashboard_status(daily=daily), "recent_mass_drops": drops}

    status = await read_aggregation_limiter.run(
        "dashboard_status",
        lambda: read_snapshot_cache.shared("dashboard", build_snapshot),
    )
    response = {
        key: ([_copy_node_card(node) for node in value] if include_nodes else [])
        if key == "nodes" else deepcopy(value)
                for key, value in status.items()}
    if not include_nodes and "nodes" not in response:
        response["nodes"] = []
    if include_nodes and isinstance(response.get("nodes"), list):
        response["nodes"] = _attach_active_ops(response["nodes"])
    response["event_store_healthy"] = bool(_event_store_health_snapshot()["healthy"])
    response["poll_interval_seconds"] = config.console.poll_interval_seconds
    response["proxy_summary"] = build_dashboard_proxy_summary(config, core_registry)
    response["ops_maintenance"] = _build_dashboard_ops_maintenance()
    return response


@router.get("/dashboard/scheduler-preview")
async def dashboard_scheduler_preview(_: None = Depends(_require_auth)) -> dict[str, Any]:
    return task_center.preview_scheduler()


@router.get("/dashboard/preview-health")
async def dashboard_preview_health(_: None = Depends(_require_auth)) -> dict[str, Any]:
    nodes = _configured_preview_nodes()
    hits = []
    misses = []
    for node in nodes:
        core_registry.preview_in_backoff(node.key, PreviewContext.snapshot(node).run())
        status = core_registry.get_preview_status(node.core_id, node.node_id)
        (hits if status.get("last_success_at") or status.get("latest_file_mtime") else misses).append(node)
    metadata = {
        node.key: core_registry.latest_preview_metadata(node.core_id, node.node_id) for node in hits
    }
    if misses:
        metadata.update(await asyncio.to_thread(
            core_registry.latest_preview_metadata_many, [(node.core_id, node.node_id) for node in misses],
        ))
    return {
        "generated_at": datetime.now().isoformat(),
        "stale_after_seconds": _preview_stale_after_seconds(),
        "worker": preview_worker_status(),
        "preview_history_index": await asyncio.to_thread(preview_history_index_status),
        "nodes": [_preview_health_for_node(node, metadata[node.key]) for node in nodes],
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
    if summary:
        cache_key = json.dumps(
            [day, start_day, end_day, event_types, node_key], ensure_ascii=False, separators=(",", ":"),
        )
        result = await read_aggregation_limiter.run(
            "stuck_previews_summary",
            lambda: stuck_preview_summary_cache.shared(
                cache_key,
                lambda: asyncio.to_thread(
                    _stuck_preview_dashboard_response,
                    day, start_day, end_day, summary, limit, cursor, event_types, node_key,
                ),
            ),
        )
        return deepcopy(result)
    return await read_aggregation_limiter.run(
        "stuck_previews",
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
    actions: str | None = None,
    core_id: str | None = None,
    node_id: int | None = None,
    start_at: str | None = None,
    end_at: str | None = None,
    cursor: str | None = None,
    exclude_routine_preview: bool = False,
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
    action_values = tuple(dict.fromkeys(item.strip() for item in (actions or "").split(",") if item.strip()))
    severity_values = tuple(dict.fromkeys(item.strip() for item in (severity or "").split(",") if item.strip()))
    if any(item not in {"info", "warning", "critical"} for item in severity_values):
        raise HTTPException(status_code=400, detail="invalid severity")
    filters = dict(
        category=category, severity=severity_values or None, actions=action_values or None,
        core_id=core_id, node_id=node_id,
        start_at=parsed_start_at, end_at=parsed_end_at,
        exclude_routine_preview=exclude_routine_preview,
    )

    rows, total_count = await read_aggregation_limiter.run(
        "dashboard_events", lambda: asyncio.to_thread(
            operational_events.list_and_count, limit=probe_limit, max_limit=probe_limit,
            before=before, before_id=before_id, **filters,
        ),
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
            lambda: runtime_metrics_cache.get(
                (range_name, day, month),
                lambda: asyncio.to_thread(
                    task_center.get_runtime_metrics, range_name=range_name, day=day, month=month,
                ),
            ),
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
    except NodeAlreadyRunningError as error:
        raise HTTPException(status_code=409, detail={"code": "node_already_running", "message": str(error)}) from error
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
            payload={"error_code": error.error_code} if error.error_code else None,
        )
        if action in ("launch", "reboot") and (error.error_code or "").startswith("config_guard_"):
            raise HTTPException(status_code=409, detail={"code": error.error_code, "message": str(error)}) from error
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
    mode = payload.mode if payload and payload.mode else Mode.Quit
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
        wake_preview=True,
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
    output = await _remote_command_output(lambda: task_center.sort_windows(remote_commands.sort_window))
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
    async with config_apply_lock:
        with task_center.core_quitall("default") as allowed:
            if not allowed:
                raise MaintenanceConflict("Core is busy")
            output = await _remote_command_output(lambda: remote_commands.quitall("default"))
    return {"output": output}


@router.get("/emulators/running")
async def get_running_emulators() -> dict[str, list[int] | bool]:
    running_list = await _remote_command_output(lambda: remote_commands.get_running_list("default"))
    return {"running": running_list}


@router.get("/nodes")
async def list_nodes() -> dict[str, list[dict[str, Any]]]:
    async def build_snapshot() -> list[dict[str, Any]]:
        daily = await _poll_daily()
        return task_center.list_nodes(daily=daily)

    nodes = await read_aggregation_limiter.run(
        "nodes",
        lambda: read_snapshot_cache.shared("nodes", build_snapshot),
    )
    cards = attach_nodes_proxy_info([_copy_node_card(node) for node in nodes], config, core_registry,
                                    proxy_bindings.state.verified)
    return {"nodes": _attach_active_ops(cards)}


@router.post("/nodes")
async def add_node(payload: AddNodeRequest) -> dict[str, Any]:
    try:
        windows = (
            [window.to_runtime_window() for window in payload.runtime_windows]
            if payload.runtime_windows is not None
            else None
        )
        async with config_apply_lock:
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
    request_id = request.headers.get("X-Preview-Request-Id")

    def validate_upload() -> None:
        if not core_registry.authenticate(core_id, x_core_token or ""):
            raise HTTPException(status_code=401, detail="invalid core token")
        if request_id is not None:
            active = active_preview_requests.get(request_id)
            if (active is None or time.monotonic() >= active[1] or active[0].node.key != node_key(core_id, node_id)
                    or not active[0].current()):
                raise HTTPException(status_code=410, detail="preview request expired")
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
    node = task_center.nodes.get(node_key(core_id, node_id))
    if node is not None and not event_preview:
        core_registry.preview_in_backoff(node.key, PreviewContext.snapshot(node).run())
    try:
        path = await core_registry.save_preview(
            core_id,
            node_id,
            data,
            content_type=content_type,
            captured_at=captured_at,
            event_preview=event_preview,
            validate_upload=validate_upload,
            validate_before_write=validate_upload if request_id is not None else None,
            on_recovered=lambda: _record_event(
                category="preview", action="recovered", message=f"preview recovered for {core_id}:{node_id}",
                core_id=core_id, node_id=node_id, node_key_value=node_key(core_id, node_id),
            ),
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
        await asyncio.to_thread(_timeline_queries().attach_events_to_preview_items, core_id, node_id, items)
        return {"items": items}
    start_at, end_at = _preview_history_datetime_range(start_ms, end_ms)
    try:
        result = await preview_history_limiter.run(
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
        await asyncio.to_thread(_timeline_queries().attach_events_to_preview_items, core_id, node_id, result.get("items", []))
        return result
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
    result = await preview_history_limiter.run(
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
    event_items = [
        item
        for bucket in result.get("buckets", [])
        if isinstance(item := bucket.get("event_item"), dict)
    ]
    await asyncio.to_thread(_timeline_queries().attach_events_to_preview_items, core_id, node_id, event_items)
    return result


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
    if item is not None:
        await asyncio.to_thread(_timeline_queries().attach_events_to_preview_items, core_id, node_id, [item])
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
    await asyncio.to_thread(
        _timeline_queries().attach_events_to_preview_items,
        core_id,
        node_id,
        [item for item in (result.get("item"), result.get("previous"), result.get("next")) if isinstance(item, dict)],
    )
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
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    daily = await asyncio.to_thread(task_center.metrics.get_node_daily, node_key(core_id, node_id))
    node = task_center.get_node(node_id, core_id=core_id, daily=daily)
    if node is None:
        raise HTTPException(status_code=404, detail="node not found")
    return {**node, "proxy": build_node_proxy_info(config, core_registry, core_id, node_id, proxy_bindings.state.verified)}


@router.get("/cores/{core_id}/nodes/{node_id}/detection-events")
async def get_core_node_detection_events(
    core_id: str,
    node_id: int,
    limit: int = Query(20, ge=1),
    before: str | None = None,
    before_id: int | None = Query(None, ge=1, le=2**63 - 1),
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
    probe_events = await asyncio.to_thread(
        task_center.metrics.list_detection_events, key, limit=bounded_limit + 1, before=parsed_before,
        before_id=before_id,
    )
    events = probe_events[:bounded_limit]
    return {
        "core_id": core_id,
        "node_id": int(node_id),
        "node_key": key,
        "limit": bounded_limit,
        "before": parsed_before.isoformat() if parsed_before else None,
        "before_id": before_id,
        "has_more": len(probe_events) > bounded_limit,
        "next_before": _next_before_from_events(events),
        "next_before_id": events[-1]["id"] if len(probe_events) > bounded_limit and events else None,
        "events": events,
    }


@router.get("/nodes/{index}/detection-events")
async def get_legacy_node_detection_events(
    index: int,
    limit: int = Query(20, ge=1),
    before: str | None = None,
    before_id: int | None = Query(None, ge=1, le=2**63 - 1),
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    return await get_core_node_detection_events("default", index, limit, before, before_id, _)


@router.get("/cores/{core_id}/nodes/{node_id}/events")
async def get_core_node_events(
    core_id: str,
    node_id: int,
    limit: int = Query(100, ge=1),
    before: str | None = None,
    cursor: str | None = None,
    _: None = Depends(_require_auth),
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    parsed_before = _parse_iso_datetime(before) if before else None
    if before and parsed_before is None:
        raise HTTPException(status_code=400, detail="invalid before")
    decoded_cursor = _event_decode_cursor(cursor)
    return await read_aggregation_limiter.run(
        "node_events",
        lambda: asyncio.to_thread(_node_events_response, core_id, node_id, limit, parsed_before, decoded_cursor),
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


NODE_OPERATION_RUNNING_PHASE = {
    "launch": "正在启动",
    "quit": "正在退出",
    "reboot": "正在重启",
    "screenshot": "正在截图",
}


def _schedule_node_manual_operation(
    core_id: str,
    node_id: int,
    *,
    action: Literal["launch", "quit", "reboot", "screenshot"],
    mode: Mode | None = None,
    screenshot_name: str | None = None,
    queued: bool = False,
) -> dict[str, Any]:
    key = node_key(core_id, node_id)
    node_config = task_center.node_configs.get(key)
    node_name = str((node_config.name if node_config is not None else "") or node_id)
    running_phase = NODE_OPERATION_RUNNING_PHASE[action]
    now = datetime.now(timezone.utc).isoformat()
    submit_stop_epoch = getattr(task_center, "_stop_epoch", 0)
    record: dict[str, Any] = {
        "op_id": token_urlsafe(18), "core_id": core_id, "node_id": node_id, "node_key": key,
        "node_name": node_name, "action": action,
        "status": "queued" if queued else "running",
        "phase": "排队中" if queued else running_phase,
        "created_at": now,
        "started_at": None if queued else now,
        "finished_at": None, "error": None, "error_code": None,
    }

    async def run_action() -> None:
        mode_request = ModeRequest(mode=mode) if mode is not None else None
        if action == "launch":
            await _launch_node_action(core_id, node_id, mode_request)
        elif action == "quit":
            await _quit_node_action(core_id, node_id, mode_request)
        elif action == "reboot":
            await _reboot_node_action(core_id, node_id, mode_request)
        else:
            await _screenshot_node_action(core_id, node_id, screenshot_name)

    async def execute() -> None:
        try:
            if queued:
                semaphore = node_manual_operations.core_semaphore(core_id)
                async with semaphore:
                    if record["finished_at"] is not None:
                        return
                    if task_center._hard_stop_in_progress() or getattr(task_center, "_stop_epoch", 0) != submit_stop_epoch:
                        record.update(
                            status="failed",
                            phase="已取消",
                            error="任务中心已停止，排队操作已取消",
                            error_code="task_center_stopping",
                        )
                        return
                    record.update(
                        status="running",
                        phase=running_phase,
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )
                    await run_action()
            else:
                await run_action()
            record.update(status="succeeded", phase="已完成")
        except asyncio.CancelledError:
            if record["finished_at"] is None:
                reason = node_manual_operations.cancel_reason(record["op_id"]) or "操作已取消（任务中心停止或服务关闭）"
                record.update(
                    status="failed",
                    phase="已取消",
                    error=reason,
                    error_code="operation_cancelled",
                )
            raise
        except HTTPException as error:
            detail = error.detail
            if isinstance(detail, dict):
                record.update(status="failed", phase="执行失败", error=str(detail.get("message") or detail),
                              error_code=str(detail["code"]) if detail.get("code") else None)
            else:
                record.update(status="failed", phase="执行失败", error=str(detail))
        except MaintenanceConflict as error:
            record.update(
                status="failed",
                phase="执行失败",
                error=_format_manual_op_maintenance_error(error, action=action),
                error_code="maintenance_active",
            )
        except TaskCenterStoppingError as error:
            record.update(status="failed", phase="执行失败", error=str(error), error_code="task_center_stopping")
        except RemoteCoreError as error:
            record.update(status="failed", phase="执行失败", error=str(error), error_code=error.error_code)
        except Exception as error:
            record.update(status="failed", phase="执行失败", error=str(error) or type(error).__name__)
        finally:
            node_manual_operations.cancel_reason(record["op_id"])
            if record["finished_at"] is None:
                record["finished_at"] = datetime.now(timezone.utc).isoformat()
            node_manual_operations.finish(record)

    task = asyncio.create_task(execute(), name=f"node-operation-{record['op_id']}")
    node_manual_operations.add(record, task)
    return deepcopy(record)


def _format_manual_op_maintenance_error(error: Any, *, action: str | None = None) -> str:
    raw = str(error or "").strip()
    lower = raw.lower()
    if lower in {"", "maintenance is active"}:
        return "该节点正处于运维维护占位中，完成后可再次操作"
    if lower == "maintenance":
        if action in {"launch", "reboot"}:
            return "该节点正处于运维维护排队或宿主维护中，暂不允许启动或重启"
        return "该节点正处于运维维护中，完成后可再次操作"
    if lower == "core is busy":
        return "目标 Core 当前正忙，请稍后重试"
    return raw


def _manual_node_op_maintenance_conflict_message(action: str, key: str) -> str | None:
    try:
        task_center.require_no_maintenance(node_key=key)
    except MaintenanceConflict as error:
        return _format_manual_op_maintenance_error(error, action=action)
    if action in {"launch", "reboot"}:
        admission_obj = getattr(task_center, "admission", None)
        blocked = admission_obj.launch_block(key) if admission_obj is not None else None
        if blocked is not None and blocked.reason == "maintenance":
            return _format_manual_op_maintenance_error(blocked.reason, action=action)
    return None


@router.post("/cores/{core_id}/nodes/{node_id}/operations", status_code=202)
async def start_core_node_operation(
    core_id: str, node_id: int, payload: NodeOperationRequest,
) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if payload.action == "screenshot" and payload.screenshot_name is not None:
        paths = _configured_core_paths(core_id)
        if paths is None and core_id == "default":
            paths = config.paths
        screenshot_name, _ = _validate_screenshot_name_for_http(payload.screenshot_name, paths)
    else:
        screenshot_name = payload.screenshot_name
    if not task_center.has_node(node_id, core_id=core_id):
        raise HTTPException(status_code=404, detail="node not found")
    if task_center._hard_stop_in_progress():
        raise HTTPException(status_code=409, detail={"code": "task_center_stopping", "message": "任务中心正在停止"})
    key = node_key(core_id, node_id)
    if maintenance_error := _manual_node_op_maintenance_conflict_message(payload.action, key):
        raise HTTPException(
            status_code=409,
            detail={"code": "maintenance_active", "message": maintenance_error},
        )
    if core_id not in _connected_non_test_core_ids():
        raise HTTPException(status_code=409, detail={
            "code": "core_offline", "message": f"核心 {core_id} 当前离线，无法执行节点操作",
        })
    active = node_manual_operations.active(key)
    if active is not None:
        raise HTTPException(status_code=409, detail={
            "code": "node_operation_in_progress", "message": "该节点已有手动操作正在执行", "operation": active,
        })
    record = _schedule_node_manual_operation(
        core_id,
        node_id,
        action=payload.action,
        mode=payload.mode,
        screenshot_name=screenshot_name,
        queued=False,
    )
    return {"operation": record}


@router.post("/nodes/operations/batch", status_code=202)
async def start_batch_node_operations(payload: BatchNodeOperationsRequest) -> dict[str, Any]:
    normalized_targets: list[tuple[str, int, str]] = []
    seen_keys: set[str] = set()
    for target in payload.targets:
        core_id = _validate_core_id_for_http(target.core_id)
        key = node_key(core_id, target.node_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        normalized_targets.append((core_id, target.node_id, key))

    if task_center._hard_stop_in_progress():
        raise HTTPException(status_code=409, detail={"code": "task_center_stopping", "message": "任务中心正在停止"})

    connected_cores = _connected_non_test_core_ids()
    accepted: list[dict[str, Any]] = []
    already_in_progress: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for core_id, node_id, key in normalized_targets:
        node_config = task_center.node_configs.get(key)
        node_name = str((node_config.name if node_config is not None else "") or node_id)
        if not task_center.has_node(node_id, core_id=core_id):
            skipped.append({
                "core_id": core_id,
                "node_id": node_id,
                "node_key": key,
                "node_name": node_name,
                "code": "node_not_found",
                "message": "节点不存在或已移除",
            })
            continue
        if maintenance_error := _manual_node_op_maintenance_conflict_message(payload.action, key):
            skipped.append({
                "core_id": core_id,
                "node_id": node_id,
                "node_key": key,
                "node_name": node_name,
                "code": "maintenance_active",
                "message": maintenance_error,
            })
            continue
        if core_id not in connected_cores:
            skipped.append({
                "core_id": core_id,
                "node_id": node_id,
                "node_key": key,
                "node_name": node_name,
                "code": "core_offline",
                "message": f"核心 {core_id} 当前离线，无法执行节点操作",
            })
            continue
        active = node_manual_operations.active(key)
        if active is not None:
            already_in_progress.append(active)
            continue
        record = _schedule_node_manual_operation(
            core_id,
            node_id,
            action=payload.action,
            mode=payload.mode,
            queued=True,
        )
        accepted.append(record)

    return {
        "action": payload.action,
        "accepted": accepted,
        "already_in_progress": already_in_progress,
        "skipped": skipped,
    }


@router.post("/nodes/operations/cancel-queued")
async def cancel_queued_node_operations(
    payload: CancelQueuedNodeOperationsRequest | None = None,
) -> dict[str, Any]:
    cancelled = node_manual_operations.cancel_queued(payload.op_ids if payload is not None else None)
    return {
        "cancelled_count": len(cancelled),
        "cancelled": cancelled,
        "operations": node_manual_operations.list(),
    }


@router.get("/nodes/operations")
async def list_node_operations(core_id: str | None = None, node_id: int | None = None) -> dict[str, Any]:
    if core_id is not None:
        core_id = _validate_core_id_for_http(core_id)
    return {"operations": node_manual_operations.list(core_id=core_id, node_id=node_id)}


@router.get("/nodes/operations/{op_id}")
async def get_node_operation(op_id: str) -> dict[str, Any]:
    operation = node_manual_operations.get(op_id)
    if operation is None:
        raise HTTPException(status_code=404, detail="node operation not found")
    return {"operation": operation}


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
            daily = await asyncio.to_thread(task_center.metrics.get_daily)
            metric_day = datetime.now().date().isoformat()
            nodes = []
            for core_id, index, _ in updates:
                key = node_key(core_id, index)
                node = task_center.get_node(
                    index, core_id=core_id, daily=daily.get(key) or NodeDailyMetrics(day=metric_day, index=key),
                )
                if node is not None:
                    nodes.append(node)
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
    if not task_center.has_node(index, core_id="default"):
        raise HTTPException(status_code=404, detail="node not found")
    daily = await asyncio.to_thread(task_center.metrics.get_node_daily, node_key("default", index))
    node = task_center.get_node(index, daily=daily)
    if node is None:
        raise HTTPException(status_code=404, detail="node not found")
    return {**node, "proxy": build_node_proxy_info(config, core_registry, "default", index, proxy_bindings.state.verified)}


@router.get("/nodes/{index}/events")
async def get_node_events(
    index: int, limit: int = Query(100, ge=1), before: str | None = None,
    cursor: str | None = None, _: None = Depends(_require_auth),
) -> dict[str, Any]:
    return await get_core_node_events("default", index, limit=limit, before=before, cursor=cursor)


@router.patch("/nodes/{index}")
async def patch_node(index: int, payload: NodeConfigPatch) -> dict[str, Any]:
    try:
        result = await task_center.set_node_state(index, **payload.as_patch())
        _invalidate_read_snapshot_cache()
        return result
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


async def _persist_node_config_fields(core_id: str, node_id: int, changes: dict[str, Any], reason: str):
    global config
    key = node_key(core_id, node_id)
    async with config_apply_lock:
        if _node_is_config_tombstone(key):
            raise KeyError(f"unknown emulator node: {key}")
        if "plan_id" in changes and changes["plan_id"] not in {plan.id for plan in config.scheduler.plans}:
            raise ValueError(f"unknown scheduler plan: {changes['plan_id']}")
        previous_raw = load_raw_config()
        raw = deepcopy(previous_raw)
        raw_nodes = raw.get("nodes")
        target = next((item for item in raw_nodes if isinstance(item, dict)
                       and str(item.get("core_id", "default")) == core_id
                       and item.get("node_id", item.get("id")) == node_id), None) if isinstance(raw_nodes, list) else None
        if target is None:
            raise KeyError(f"unknown emulator node: {key}")
        target.update(changes)
        next_config = parse_config(raw)
        changed_fields = _changed_fields(previous_raw, raw)
        config_backups.create(previous_raw, reason=reason, changed_fields=changed_fields)
        await _apply_staged_config_update_locked(
            raw, next_config, replan_reason=f"node {key} persistent configuration changed",
        )
        node = task_center.get_node(node_id, core_id=core_id)
        if node is None:
            raise KeyError(f"unknown emulator node: {key}")
    _invalidate_read_snapshot_cache()
    return node, changed_fields, target.get("plan_id")


@router.patch("/cores/{core_id}/nodes/{node_id}/config", dependencies=[Depends(_require_auth)])
async def patch_core_node_config(core_id: str, node_id: int, payload: PersistentNodeConfigPatch) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not 0 <= node_id <= 29990:
        raise HTTPException(422, "node_id 必须为 0–29990 的整数")
    patch = {key: value for key, value in payload.model_dump(exclude_unset=True).items() if value is not None}
    if not patch:
        raise HTTPException(422, "至少提供一个非空配置字段")
    if "name" in patch:
        patch["name"] = patch["name"].strip()
        if not patch["name"]:
            raise HTTPException(422, "节点名称不能为空")
    if "plan_id" in patch and not patch["plan_id"].strip():
        raise HTTPException(422, "plan_id 不能为空")
    try:
        node, _, persisted_plan_id = await _persist_node_config_fields(core_id, node_id, patch, "node_config_saved")
    except KeyError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error
    return {"ok": True, "core_id": core_id, "node_id": node_id, "name": node["name"],
            "plan_id": persisted_plan_id, "automation_enabled": node["automation_enabled"]}


@router.put("/cores/{core_id}/nodes/{node_id}/automation-state", dependencies=[Depends(_require_auth)])
async def put_core_node_automation_state(core_id: str, node_id: int,
                                         payload: NodeAutomationStateRequest) -> dict[str, Any]:
    core_id = _validate_core_id_for_http(core_id)
    if not 0 <= node_id <= 29990:
        raise HTTPException(422, "node_id 必须为 0–29990 的整数")
    try:
        node, _, _ = await _persist_node_config_fields(
            core_id, node_id, {"automation_enabled": payload.enabled}, "node_automation_state_saved",
        )
    except KeyError as error:
        raise HTTPException(404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error

    stop_requested = payload.enabled is False and payload.stop_running is True
    stop_outcome = "not_requested"
    if stop_requested:
        key = node_key(core_id, node_id)
        connection = core_registry.connections.get(core_id)
        if (connection is None or not core_registry.is_current_connection(connection)
                or not core_registry.is_production_core(core_id)):
            stop_outcome = "core_offline"
        else:
            try:
                running = task_center.nodes[key].status
                if not running:
                    indexes = (await task_center._running_indexes_by_core()).get(core_id)
                    if not core_registry.is_current_connection(connection):
                        stop_outcome = "core_offline"
                    elif indexes is None or core_id in task_center.admission.unavailable_cores():
                        stop_outcome = "stop_failed"
                    elif node_id in indexes:
                        running = True
                    elif task_center.admission.confirm_sampled_idle(key):
                        stop_outcome = "already_stopped"
                    else:
                        stop_outcome = "stop_failed"
                if running:
                    await task_center.quit_node(node_id, mode=Mode.Quit, core_id=core_id)
                    stop_outcome = "stopped"
            except Exception as error:
                log.warning("node automation disable could not stop {}:{} ({})", core_id, node_id, type(error).__name__)
                stop_outcome = "stop_failed"
    return {"ok": True, "core_id": core_id, "node_id": node_id, "automation_enabled": node["automation_enabled"],
            "stop_requested": stop_requested, "stop_outcome": stop_outcome}


@router.delete("/nodes/{index}")
async def remove_node(index: int, payload: RemoveNodeRequest | None = None) -> dict[str, Any]:
    try:
        quit_running = payload.quit_running if payload else False
        async with config_apply_lock:
            result = await task_center.remove_node(index, quit_running=quit_running)
            proxy_bindings.state.retain_nodes(task_center.node_configs)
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
        task_center.require_no_maintenance()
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
@router.get("/settings/backups/{backup_id}/diff", include_in_schema=False)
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
        task_center.require_no_maintenance()
        current_raw = load_raw_config()
        try:
            backup = config_backups.load(backup_id)
            next_config, normalized_raw, warnings, restart_required, replan_required, changed_fields = _validate_settings_raw(
                backup["config"],
                current_raw,
                from_backup=True,
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        if _performance_mode_changes(next_config):
            raise HTTPException(409, "请先确认应用备份中的性能模式，再还原其余设置")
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


class CoreNotificationReferenceConflict(ValueError):
    pass


def _performance_mode_changes(next_config):
    current = {core.id: core for core in config.cores}
    changes = {}
    for core in next_config.cores:
        previous = current.get(core.id)
        mode = core.ops.performance_mode
        if previous is None and mode.enabled:
            raise HTTPException(409, "请先保存并连接 Core，再启用性能模式")
        if previous is None:
            continue
        previous_mode = asdict(previous.ops.performance_mode)
        next_mode = asdict(mode)
        for key in ("tune_running", "affinity_mode"):
            previous_mode.pop(key)
            next_mode.pop(key)
        if previous_mode == next_mode:
            continue
        if core.paths != previous.paths or core.ops.toolkit_dir != previous.ops.toolkit_dir or core.token != previous.token:
            raise HTTPException(409, "请先保存并确认路径、工具包或凭据更改，再切换性能模式")
        options = asdict(mode)
        target_enabled = options.pop("enabled")
        change = {"target_enabled": target_enabled, "options": options}
        if not target_enabled and previous.ops.launch_mode == "headless":
            if core.ops.launch_mode not in {"standard", "hidden"}:
                raise HTTPException(422, "关闭 headless 性能模式必须同时切换为 standard 或 hidden")
            change["target_launch_mode"] = core.ops.launch_mode
        changes[core.id] = change
    return changes


async def _register_cloned_nodes(core_id: str, created_nodes: list[dict[str, Any]]) -> list[int]:
    registered: list[int] = []
    async with config_apply_lock:
        current = load_raw_config()
        raw = deepcopy(current)
        if not any(core.get("id") == core_id for core in raw.get("cores", [])):
            raise ValueError(f"登记克隆节点时找不到 Core {core_id}")
        valid_plan_ids = {
            str(plan.get("id"))
            for plan in (raw.get("scheduler") or {}).get("plans", [])
            if isinstance(plan, dict) and plan.get("id")
        }
        existing_keys = {
            (str(node.get("core_id") or "default"), int(node.get("node_id", node.get("id"))))
            for node in raw.get("nodes", [])
            if isinstance(node, dict) and (node.get("node_id") is not None or node.get("id") is not None)
        }
        nodes_list = list(raw.get("nodes") or [])
        for entry in created_nodes:
            node_id = entry.get("node_id")
            if type(node_id) is not int or node_id < 1:
                continue
            if (core_id, node_id) in existing_keys:
                continue
            plan_id = entry.get("plan_id")
            if not isinstance(plan_id, str) or plan_id not in valid_plan_ids:
                plan_id = None
            registered_name = str(entry.get("node_name") or entry.get("name") or f"LDPlayer {node_id}").strip()[:60]
            if not registered_name:
                registered_name = f"LDPlayer {node_id}"
            nodes_list.append({
                "core_id": core_id,
                "node_id": node_id,
                "id": node_id,
                "name": registered_name,
                "plan_id": plan_id,
                "automation_enabled": bool(entry.get("automation_enabled", False)),
                "runtime_windows": None,
            })
            existing_keys.add((core_id, node_id))
            registered.append(node_id)
        if registered:
            raw["nodes"] = nodes_list
            config_backups.create(current, reason="vm_clone_provision", changed_fields=["nodes"])
            await _apply_staged_config_update_locked(
                raw, parse_config(raw), request_replan=False, reconcile_tombstones=False,
            )
            _invalidate_read_snapshot_cache()
            notification_service.request_evaluate("settings_updated")
    if registered:
        async def _broadcast_later() -> None:
            try:
                await _broadcast_core_config_updates()
            except Exception as error:
                log.warning(f"broadcast config after vm clone registration failed: {error}")

        task = asyncio.create_task(_broadcast_later())
        tombstone_reconcile_tasks.add(task)
        task.add_done_callback(tombstone_reconcile_tasks.discard)
    return registered


async def _unregister_removed_nodes(core_id: str, removed_node_ids: list[int]) -> list[int]:
    target_ids = {int(nid) for nid in removed_node_ids if type(nid) is int and nid >= 1}
    if not target_ids:
        return []
    unregistered: list[int] = []
    proxy_changed = False
    schedule_changed = False
    async with config_apply_lock:
        current = load_raw_config()
        raw = deepcopy(current)
        next_nodes: list[dict[str, Any]] = []
        for node in raw.get("nodes") or []:
            if isinstance(node, dict):
                n_core = str(node.get("core_id") or "default")
                raw_id = node.get("node_id", node.get("id"))
                if n_core == core_id and type(raw_id) is int and raw_id in target_ids:
                    unregistered.append(raw_id)
                    continue
            next_nodes.append(node)
        proxy_cores = (raw.get("proxy") or {}).get("cores")
        if isinstance(proxy_cores, dict) and isinstance(proxy_cores.get(core_id), dict):
            node_ports = proxy_cores[core_id].get("node_ports")
            if isinstance(node_ports, dict):
                for nid in target_ids:
                    if str(nid) in node_ports:
                        node_ports.pop(str(nid), None)
                        proxy_changed = True
        for core_entry in raw.get("cores") or []:
            if isinstance(core_entry, dict) and core_entry.get("id") == core_id:
                ops_raw = core_entry.get("ops")
                sched_raw = ops_raw.get("disk_compact_schedule") if isinstance(ops_raw, dict) else None
                if isinstance(sched_raw, dict) and isinstance(sched_raw.get("target_node_ids"), list):
                    old_targets = sched_raw["target_node_ids"]
                    new_targets = [nid for nid in old_targets if not (type(nid) is int and nid in target_ids)]
                    if len(new_targets) != len(old_targets):
                        sched_raw["target_node_ids"] = new_targets if new_targets else None
                        schedule_changed = True
        if unregistered or proxy_changed or schedule_changed:
            changed_fields: list[str] = []
            if unregistered:
                raw["nodes"] = next_nodes
                changed_fields.append("nodes")
            if proxy_changed:
                changed_fields.append("proxy")
            if schedule_changed:
                changed_fields.append("cores")
            config_backups.create(current, reason="vm_remove", changed_fields=changed_fields)
            await _apply_staged_config_update_locked(
                raw, parse_config(raw), request_replan=False, reconcile_tombstones=False,
            )
            _invalidate_read_snapshot_cache()
            notification_service.request_evaluate("settings_updated")
    if unregistered or proxy_changed or schedule_changed:
        async def _broadcast_later() -> None:
            try:
                await _broadcast_core_config_updates()
            except Exception as error:
                log.warning(f"broadcast config after vm remove cleanup failed: {error}")

        task = asyncio.create_task(_broadcast_later())
        tombstone_reconcile_tasks.add(task)
        task.add_done_callback(tombstone_reconcile_tasks.discard)
    return unregistered


async def _commit_verified_performance_mode(core_id, mode, target_launch_mode=None):
    async with config_apply_lock:
        current = load_raw_config()
        raw = deepcopy(current)
        raw["cores"] = cores_to_raw(parse_cores(current["cores"]))
        target = next((core for core in raw["cores"] if core["id"] == core_id), None)
        if target is None:
            raise ValueError("切换完成时 Core 已不存在")
        if target_launch_mode is not None and target_launch_mode not in {"standard", "hidden", "headless"}:
            raise ValueError("target_launch_mode 无效")
        if (not mode.enabled and target["ops"].get("launch_mode") == "headless"
                and target_launch_mode not in {"standard", "hidden"}):
            raise ValueError("关闭 headless 性能模式必须同时切换为 standard 或 hidden")
        launch_mode_changed = target_launch_mode is not None and target["ops"].get("launch_mode") != target_launch_mode
        performance_mode_changed = target["ops"]["performance_mode"] != asdict(mode)
        if performance_mode_changed:
            target["ops"]["performance_mode"] = asdict(mode)
        if launch_mode_changed:
            target["ops"]["launch_mode"] = target_launch_mode
            target["ops"]["hide_window_enabled"] = target_launch_mode == "hidden"
        if performance_mode_changed or launch_mode_changed:
            config_backups.create(current, reason="performance_mode_switch", changed_fields=["cores"])
            await _apply_staged_config_update_locked(
                raw, parse_config(raw), request_replan=False, reconcile_tombstones=False,
            )
            _invalidate_read_snapshot_cache()
            notification_service.request_evaluate("settings_updated")
        await _broadcast_core_config_updates()
    if task_center.node_tombstones:
        async def reconcile() -> None:
            try:
                await task_center.reconcile_node_tombstones()
            except Exception as error:
                log.warning(f"node tombstone cleanup after performance mode switch failed: {error}")

        task = asyncio.create_task(reconcile())
        tombstone_reconcile_tasks.add(task)
        task.add_done_callback(tombstone_reconcile_tasks.discard)


async def _apply_idle_runtime_switches(changes, current_raw, incoming):
    if ops_runtime is None or (jobs := ops_runtime.jobs) is None:
        raise HTTPException(503, "维护服务不可用")
    observed = await asyncio.gather(*(jobs.inspect(core_id) for core_id in changes))
    if any(row["running_instances"] for row in observed):
        return {"pending_runtime_switch": [
            {"core_id": core_id, "running_instances": row["running_instances"], **changes[core_id]}
            for core_id, row in zip(changes, observed)
        ]}
    prepared = await asyncio.gather(*(
        jobs.preview(OpsRequest(kind="performance_mode_switch", core_ids=[core_id], params=params))
        for core_id, params in changes.items()))
    if conflicts := [p["conflicts"] for p in prepared if not p["ok"]]:
        raise HTTPException(409, {"conflicts": [entry for group in conflicts for entry in group]})
    if any(p["affected_running_nodes"] for p in prepared):
        return {"pending_runtime_switch": [
            {"core_id": core_id, "running_instances": p["affected_running_nodes"], **changes[core_id]}
            for core_id, p in zip(changes, prepared)
        ]}
    async with config_apply_lock:
        if load_raw_config() != current_raw:
            raise HTTPException(409, "校验期间配置已修改，请重新保存")
        task_center.require_no_maintenance()
        job_ids = [
            jobs.enqueue("performance_mode_switch", {core_id: [core_id]}, {**params, "_allow_drain": False})["jobs"][0]["id"]
            for core_id, params in changes.items()
        ]
    try:
        async with asyncio.timeout(100):
            while True:
                states = [jobs.get(job_id)["status"] for job_id in job_ids]
                if any(state in ("failed", "cancelled", "recovery_required") for state in states):
                    raise HTTPException(409, {"runtime_switch_job_ids": job_ids, "states": states})
                if all(state == "succeeded" for state in states):
                    break
                await asyncio.sleep(0.25)
    except TimeoutError:
        return {"runtime_switch_jobs": job_ids}
    # The verified mode is already durable. Only apply the rest of the submitted
    # form if unrelated settings have not changed since the first validation.
    expected = deepcopy(current_raw)
    expected["cores"] = cores_to_raw(parse_cores(expected["cores"]))
    for core in expected["cores"]:
        if params := changes.get(core["id"]):
            core["ops"]["performance_mode"] = {"enabled": params["target_enabled"], **params["options"]}
            if launch_mode := params.get("target_launch_mode"):
                core["ops"]["launch_mode"] = launch_mode
                core["ops"]["hide_window_enabled"] = launch_mode == "hidden"
    if load_raw_config() != expected:
        raise HTTPException(409, {"runtime_switch_job_ids": job_ids, "detail": "切换期间其他配置已修改，请重新编辑"})
    return await _put_settings_config(incoming, _expected_raw=expected)


@router.put("/settings/config")
async def put_settings_config(payload: SettingsConfigRequest) -> dict[str, Any]:
    return await _put_settings_config(payload)


async def _put_settings_config(payload: SettingsConfigRequest, *, _expected_raw=None) -> dict[str, Any]:
    global config
    async with config_apply_lock:
        current_raw = load_raw_config()
        if _expected_raw is not None and current_raw != _expected_raw:
            raise HTTPException(409, "配置已修改，请重新编辑")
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
        except CoreNotificationReferenceConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

        capacity_only = bool(changed_fields) and all(
            field in {"runtime.max_running_nodes", "runtime.max_total_running_nodes"}
            for field in changed_fields
        )
        if not (capacity_only and not task_center.admission.snapshot()["host_exclusive_cores"]):
            task_center.require_no_maintenance()

        changes = _performance_mode_changes(next_config)
        if not changes:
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
    if changes:
        response = await _apply_idle_runtime_switches(changes, current_raw, payload)
    if (script_trace_store is not None and any("script_trace_" in field for field in changed_fields)):
        try:
            await asyncio.to_thread(script_trace_store.prune, config.console)
        except Exception as error:
            log.warning(f"failed to prune script trace snapshots after config update: {error}")
    if changes:
        return response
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
        core_registry=core_registry,
    )
    # Apply retention last so a failed runtime update leaves the shared store unchanged.
    operational_events.set_timeline_event_retention_days(next_config.console.timeline_event_retention_days)
    return invalidated_credentials


async def _disconnect_invalidated_core_credentials(
    invalidations: tuple[CoreCredentialInvalidation, ...],
) -> None:
    if not invalidations:
        return
    core_ids = {invalidation.core_id for invalidation in invalidations}
    with card_preview_tasks_lock:
        cards = [task for key, task in card_preview_tasks.items() if key.rsplit(":", 1)[0] in core_ids]
    with preview_capture_lock:
        captures = [(key, capture) for key, capture in pending_preview_captures.items() if capture["core_id"] in core_ids]
    previous_live_session = live_session
    try:
        await core_registry.disconnect_invalidated_credentials(invalidations)
    except Exception as error:
        log.warning(f"failed to disconnect invalidated core credentials: {error}")
    _cancel_card_preview_tasks(tasks=cards)
    for key, capture in captures:
        _discard_preview_capture(key, "core credentials changed", expected=capture)
    if previous_live_session is not None and previous_live_session["core_id"] in core_ids:
        connection = previous_live_session.get("core_connection")
        if connection is None or any(item.connection is connection for item in invalidations):
            try:
                await _stop_live_session(str(previous_live_session["session_id"]), "core_credentials_changed")
            except Exception as error:
                log.warning(f"failed to stop invalidated core live session {previous_live_session['core_id']}: {error}")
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
    auth_session_invalidated: bool = False,
    reconcile_tombstones: bool = True,
) -> None:
    global config, operational_events
    _validate_core_removals({core.id for core in next_config.cores}, next_config.nodes)
    previous_raw = load_raw_config()
    if ops_runtime is not None:
        ops_runtime.store.redact.add_config(next_config)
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
        proxy_bindings.state.retain_nodes(next_config.node_keys)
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
                    core_registry=core_registry,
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
    if core_registry.proxy_status_listener is not None:
        core_registry.proxy_status_listener.prune(next_config)
    previously_guarded = {core.id for core in previous_config.cores if core.ops.vm_config_guard_enabled}
    still_guarded = {core.id for core in next_config.cores if core.ops.vm_config_guard_enabled}
    for core_id in previously_guarded - still_guarded:
        task_center.clear_config_guard_backoff(core_id)
    previous_endpoints, next_endpoints = (
        {entry.id: (entry.protocol_version, entry.transport, entry.host, entry.ddns_api_port_wan, entry.api_path)
         for entry in current.proxy.receivers}
        for current in (previous_config, next_config)
    )
    for receiver_id in list(proxy_receiver_revocations):
        if previous_endpoints.get(receiver_id) != next_endpoints.get(receiver_id):
            del proxy_receiver_revocations[receiver_id]
    if auth_session_invalidated:
        active_auth_tokens.clear()
        if live_session is not None:
            live_session["frame_event"].set()
    await _disconnect_invalidated_core_credentials(invalidated_credentials)
    try:
        finalize_options = {} if reconcile_tombstones else {"reconcile_tombstones": False}
        await task_center.finalize_config_update(prepared, reconcile=False, **finalize_options)
    except Exception as finalize_error:
        log.warning(f"failed to finalize committed task center config update: {finalize_error}")
    await asyncio.to_thread(_prune_timeline_events_after_config_commit)
    if request_replan:
        try:
            task_center.request_replan(replan_reason)
        except Exception as replan_error:
            log.warning(f"failed to request scheduler replan after config commit: {replan_error}")


async def _apply_proxy_binding_config(core_id: str, changes: dict) -> None:
    raw = load_raw_config()
    raw["proxy"] = proxy_config_to_raw(config.proxy)
    current = raw["proxy"]["cores"][core_id]
    if all(current[key] == value for key, value in changes.items()):
        return
    current.update(changes)
    await _apply_staged_config_update_locked(
        raw, parse_config(raw), request_replan=False, reconcile_tombstones=False,
    )
    _invalidate_read_snapshot_cache()


async def _broadcast_core_config_updates() -> None:
    try:
        await core_registry.broadcast_core_configs()
    except Exception as error:
        log.warning(f"failed to broadcast core configuration: {error}")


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
    console_raw.setdefault("script_trace_abnormal_enabled", app_config.console.script_trace_abnormal_enabled)
    console_raw.setdefault("script_trace_abnormal_retention_days", app_config.console.script_trace_abnormal_retention_days)
    console_raw.setdefault("script_trace_abnormal_max_mb", app_config.console.script_trace_abnormal_max_mb)
    console_raw.setdefault("script_trace_completed_enabled", app_config.console.script_trace_completed_enabled)
    console_raw.setdefault("script_trace_completed_retention_days", app_config.console.script_trace_completed_retention_days)
    console_raw.setdefault("script_trace_completed_max_mb", app_config.console.script_trace_completed_max_mb)
    console_raw.setdefault("script_trace_capture_max_kb", app_config.console.script_trace_capture_max_kb)
    console_raw.setdefault("script_trace_live_max_kb", app_config.console.script_trace_live_max_kb)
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
    editable["runtime"] = asdict(app_config.runtime)
    editable["cores"] = cores_to_public_raw(app_config.cores)
    editable["scheduler"] = scheduler_config_to_raw(app_config.scheduler)
    editable["click_targets"] = {
        key: list(coords)
        for key, coords in app_config.click_targets.items()
    }
    editable["hash_list"] = dict(app_config.hash_list)
    editable["screenshot_detection"] = screenshot_detection_to_raw(app_config.screenshot_detection)
    editable["notifications"] = notifications_raw
    editable["proxy"] = proxy_config_to_public_raw(app_config.proxy)
    return {
        "config": editable,
        "password_configured": password_configured,
        "smtp_password_configured": smtp_password_configured,
        "available_priorities": _available_priorities(),
        "references": _scheduler_references(editable["scheduler"], app_config.nodes),
        "recognition_references": _screenshot_detection_references(editable["screenshot_detection"]),
        "proxy_references": proxy_references(app_config.proxy),
        "warnings": warnings,
        "field_groups": _settings_field_groups(),
        "restart_required": restart_required,
        "replan_required": replan_required,
        "changed_fields": changed_fields,
        "auth_session_invalidated": auth_session_invalidated,
    }


def _validate_core_removals(next_core_ids: set[str], next_nodes: tuple[NodeConfig, ...]) -> None:
    removed = {core.id for core in config.cores} - next_core_ids
    if not removed:
        return
    referenced = {node.core_id for node in (*config.nodes, *next_nodes)}
    referenced.update(
        tombstone.key.rsplit(":", 1)[0] for tombstone in tuple(task_center.node_tombstones.values())
        if tombstone.requires_quit
    )
    if blocked := removed & referenced:
        raise HTTPException(409, f"无法删除 Core {', '.join(sorted(blocked))}：请先移除所属节点并等待停机确认")


def _validate_settings_raw(
    incoming_raw: dict[str, Any],
    current_raw: dict[str, Any],
    *,
    from_backup: bool = False,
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
        "proxy",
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
            raw.get("cores", current_raw.get("cores", [])),
        )

    current_paths = current_raw.get("paths", asdict(config.paths))
    current_global_settings = current_raw.get("global_settings", asdict(config.global_settings))
    raw["paths"] = _validate_paths(raw.get("paths"), current_paths)
    raw["console"] = _validate_console(raw.get("console"), current_raw.get("console", {}))
    raw["global_settings"] = _validate_global_settings(raw.get("global_settings"), current_global_settings)
    raw["cores"] = _validate_cores(raw.get("cores"), current_raw.get("cores"))
    if "proxy" in incoming_raw or "proxy" in current_raw:
        previous_proxy = current_raw.get("proxy", {})
        if from_backup:
            raw["proxy"] = deepcopy(incoming_raw.get("proxy", {}))
        else:
            raw["proxy"] = merge_proxy_secrets(incoming_raw.get("proxy", previous_proxy), previous_proxy)
        try:
            protect_proxy_deletions(raw["proxy"], previous_proxy, {core["id"] for core in raw["cores"]})
        except ProxyReferenceConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
    legacy_core_values_changed = raw["paths"] != current_paths or raw["global_settings"] != current_global_settings
    raw["runtime"] = _validate_runtime(raw.get("runtime"), current_raw.get("runtime", {}))
    raw["click_targets"] = _validate_click_targets(raw.get("click_targets"), current_raw.get("click_targets", {}))
    raw["hash_list"] = _validate_hash_list(raw.get("hash_list"), current_raw.get("hash_list", {}))
    if "notifications" in incoming_raw or "notifications" in current_raw:
        raw["notifications"] = _validate_notifications(raw.get("notifications"), current_raw.get("notifications", {}))
        if "cores" in incoming_raw:
            removed_cores = {core.id for core in parse_cores(current_raw.get("cores"))} - {
                core["id"] for core in raw["cores"]
            }
            for policy in raw["notifications"]["policies"]:
                core_id = policy["scope"].get("core_id")
                if core_id in removed_cores:
                    raise CoreNotificationReferenceConflict(
                        f"notification policy {policy['id']!r} scope references unknown core {core_id!r}"
                    )
    else:
        raw.pop("notifications", None)
    nodes = parse_nodes(raw.get("nodes"))
    _validate_core_removals({core["id"] for core in raw["cores"]}, nodes)
    raw["nodes"] = _validate_nodes(raw.get("nodes"))
    next_detection_raw = raw.get("screenshot_detection") or current_detection_raw
    _ensure_screenshot_detection_deletions_allowed(
        current_detection_raw,
        next_detection_raw,
        current_raw.get("hash_list", {}),
        raw["hash_list"],
        current_raw.get("click_targets", {}),
        raw["click_targets"],
        raw["cores"],
    )
    detection = parse_screenshot_detection(
        next_detection_raw,
        hash_list=raw["hash_list"],
        click_targets={key: tuple(value) for key, value in raw["click_targets"].items()},
    )
    raw["screenshot_detection"] = screenshot_detection_to_raw(detection)
    regions = raw["screenshot_detection"].get("regions", {})
    hash_keys = set(raw["hash_list"])
    for core in raw["cores"]:
        flow = core.get("ops", {}).get("boot_flow", {})
        if flow.get("mode") != "managed" or flow.get("game_wait_mode") != "screen_match":
            continue
        if flow.get("game_ready_region") not in regions:
            raise ValueError(f"Core {core['id']} 托管启动引用的就绪区域不存在：{flow.get('game_ready_region')!r}")
        missing = [key for key in flow.get("game_ready_hashes", []) if key not in hash_keys]
        if missing:
            raise ValueError(f"Core {core['id']} 托管启动引用的哈希不存在：{missing}")
    if legacy_core_values_changed:
        current_cores = cores_to_raw(parse_cores(current_raw.get("cores", [])))
        next_target = next((core for core in raw["cores"] if core.get("id") == "default"),
                           raw["cores"][0] if raw["cores"] else None)
        current_target = next((core for core in current_cores if core.get("id") == "default"),
                              current_cores[0] if current_cores else None)
        matching_current = next((core for core in current_cores
                                 if next_target is not None and core.get("id") == next_target.get("id")), None)
        explicit_target = next_target is not None and current_target is not None and matching_current is not None
        explicit_core_paths = ("cores" in incoming_raw and explicit_target
                               and next_target.get("paths") != matching_current.get("paths"))
        explicit_core_settings = ("cores" in incoming_raw and explicit_target
                                  and next_target.get("global_settings") != matching_current.get("global_settings"))
        raw["cores"] = _apply_legacy_top_level_core_values(
            raw["cores"], raw["paths"], raw["global_settings"],
            apply_paths=not explicit_core_paths, apply_global_settings=not explicit_core_settings,
        )
    raw.pop("paths", None)
    raw.pop("global_settings", None)

    runtime = RuntimeSettings(**raw["runtime"])
    scheduler_raw = raw.get("scheduler")
    scheduler, warnings = validate_scheduler_raw(scheduler_raw, nodes, runtime)
    warnings = list(warnings)
    for core in raw["cores"]:
        ops = core["ops"]
        flow = ops["boot_flow"]
        if ops["launch_mode"] == "headless" and flow["mode"] == "record":
            warnings.append(f"Core {core['id']} 已启用纯无头模式，但开机流程仍为 record；实例启动后不会自动执行托管流程。")
        elif ops["launch_mode"] in ("standard", "hidden") and flow["mode"] == "managed":
            warnings.append(f"Core {core['id']} 已启用托管开机流程，但启动模式不是 headless；托管流程仍会在 Android 就绪后执行。")
    raw["scheduler"] = scheduler_config_to_raw(scheduler)

    app_config = parse_config(raw)
    if "proxy" in raw:
        raw["proxy"] = proxy_config_to_raw(app_config.proxy)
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
        "script_trace_abnormal_enabled": _required_boolean(raw.get("script_trace_abnormal_enabled", True), "console.script_trace_abnormal_enabled"),
        "script_trace_abnormal_retention_days": _int_at_least(raw.get("script_trace_abnormal_retention_days", 7), "console.script_trace_abnormal_retention_days", 1),
        "script_trace_abnormal_max_mb": _int_at_least(raw.get("script_trace_abnormal_max_mb", 200), "console.script_trace_abnormal_max_mb", 1),
        "script_trace_completed_enabled": _required_boolean(raw.get("script_trace_completed_enabled", True), "console.script_trace_completed_enabled"),
        "script_trace_completed_retention_days": _int_at_least(raw.get("script_trace_completed_retention_days", 3), "console.script_trace_completed_retention_days", 1),
        "script_trace_completed_max_mb": _int_at_least(raw.get("script_trace_completed_max_mb", 100), "console.script_trace_completed_max_mb", 1),
        "script_trace_capture_max_kb": _int_between(raw.get("script_trace_capture_max_kb", 1024), "console.script_trace_capture_max_kb", 64, 4096),
        "script_trace_live_max_kb": _int_between(raw.get("script_trace_live_max_kb", 1024), "console.script_trace_live_max_kb", 64, 4096),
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
        if "ops" not in normalized_item and current_core is not None:
            normalized_item["ops"] = core_ops_to_raw(current_core.ops)
        normalized.append(normalized_item)
    cores = parse_cores(normalized)
    return cores_to_raw(cores)


def _apply_legacy_top_level_core_values(
    cores: list[dict[str, Any]],
    paths: dict[str, str],
    global_settings: dict[str, int],
    *,
    apply_paths: bool = True,
    apply_global_settings: bool = True,
) -> list[dict[str, Any]]:
    if not cores:
        return cores
    target_index = next((index for index, core in enumerate(cores) if core.get("id") == "default"), 0)
    result = deepcopy(cores)
    if apply_paths:
        result[target_index]["paths"] = deepcopy(paths)
    if apply_global_settings:
        result[target_index]["global_settings"] = deepcopy(global_settings)
    return result


def _validate_runtime(value: Any, current: dict[str, Any]) -> dict[str, Any]:
    return asdict(_parse_runtime_settings(_merge_object(value, current, "runtime")))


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
    if isinstance(value, (bool, float)) or value is None:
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
        {"id": "proxy", "title": "代理网关", "risk": "high"},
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
    started_at = node.current_run_started_at()
    if started_at is None:
        return 0
    elapsed = ((now or datetime.now()) - started_at).total_seconds()
    if elapsed >= PREVIEW_STARTUP_GRACE_SECONDS:
        return 0
    return max(1, int(PREVIEW_STARTUP_GRACE_SECONDS - elapsed))


def _preview_health_for_node(node: EmulatorNode, latest_metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    now = datetime.now()
    key = f"{node.core_id}:{node.node_id}"
    status = core_registry.get_preview_status(node.core_id, node.node_id)
    latest_metadata = latest_metadata or core_registry.latest_preview_metadata(node.core_id, node.node_id)
    latest_exists = bool(latest_metadata.get("exists"))
    last_request_at = _parse_iso_datetime(status.get("last_request_at"))
    last_success_at = _parse_iso_datetime(status.get("last_success_at"))
    last_error_at = _parse_iso_datetime(status.get("last_error_at"))
    last_skipped_at = _parse_iso_datetime(status.get("last_skipped_at"))
    latest_file_mtime = _parse_iso_datetime(latest_metadata.get("mtime"))
    run_started_at = node.current_run_started_at()
    is_current_run_preview = not node.status or (
        latest_exists and latest_file_mtime is not None
        and (run_started_at is None or latest_file_mtime >= run_started_at)
    )
    if run_started_at is not None:
        if last_request_at is not None and last_request_at < run_started_at:
            last_request_at = None
        if last_success_at is not None and last_success_at < run_started_at:
            last_success_at = None
        if last_error_at is not None and last_error_at < run_started_at:
            last_error_at = None
        if last_skipped_at is not None and last_skipped_at < run_started_at:
            last_skipped_at = None
    reference_time = (last_success_at or latest_file_mtime) if is_current_run_preview else None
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
        latest_exists=latest_exists and is_current_run_preview,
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
    elif not is_current_run_preview:
        state = "missing"
        if run_started_at is not None:
            reason = "节点已启动，等待本次运行首张预览图。"
        elif last_request_at is None:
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
        "last_request_at": last_request_at.isoformat() if last_request_at else None,
        "last_success_at": last_success_at.isoformat() if last_success_at else None,
        "last_error_at": last_error_at.isoformat() if last_error_at else None,
        "last_error": status.get("last_error") if last_error_at else None,
        "last_error_code": status.get("last_error_code") if last_error_at else None,
        "consecutive_failures": status.get("consecutive_failures", 0) if last_error_at else 0,
        "next_retry_at": status.get("next_retry_at") if last_error_at else None,
        "last_skipped_at": last_skipped_at.isoformat() if last_skipped_at else None,
        "last_skip_reason": status.get("last_skip_reason") if last_skipped_at else None,
        "latest_captured_at": latest_metadata.get("captured_at") if is_current_run_preview else None,
        "last_size": status.get("last_size") or latest_metadata.get("size"),
        "latest_file_mtime": latest_file_mtime.isoformat() if latest_file_mtime else None,
        "current_run_started_at": run_started_at.isoformat() if run_started_at is not None else None,
        "is_current_run_preview": is_current_run_preview,
        "age_seconds": age_seconds,
        "stale_after_seconds": stale_after,
    }


def _preview_upload_failure_message(result: Any) -> str | None:
    if not isinstance(result, dict) or result.get("uploaded") is not False:
        return None
    detail_keys = ("reason_code", "moved_to_host", "encoded", "screenshot_name", "error")
    details = [f"{key}={str(result[key])[:256]}" for key in detail_keys if key in result]
    if not details:
        details.append("uploaded=False")
    return ("core did not upload preview: " + ", ".join(details))[:512]


async def _preview_loop(progress: Progress) -> None:
    next_prune = time.monotonic()
    prune_cursor = None
    while True:
        progress.advance(budget=90, detail="sampling nodes and capturing previews")
        if time.monotonic() >= next_prune:
            next_prune = time.monotonic() + 3600
            try:
                prune_cursor = await core_registry.prune_expired_event_previews(prune_cursor)
            except Exception as error:
                log.warning(f"failed to prune expired event previews: {error}")
            if script_trace_store is not None:
                try:
                    await asyncio.to_thread(script_trace_store.prune, config.console)
                except Exception as error:
                    log.warning(f"failed to prune script trace snapshots: {error}")
        try:
            await _request_preview_round()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            preview_worker_state["last_error"] = str(error)
            log.bind(subsystem="preview").opt(exception=error).warning("preview round failed")
        interval = _preview_interval_seconds()
        progress.advance(wait=interval, detail="waiting for next preview round")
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
    runnable_by_core: dict[str, list[PreviewContext]] = {}
    requested = 0
    skipped_offline = 0
    skipped_startup = 0
    skipped_not_running = 0
    skipped_stale = 0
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
        context = PreviewContext.snapshot(node)
        if core_registry.preview_in_backoff(node.key, context.run()):
            skipped_stale += 1
            continue
        if _preview_startup_remaining_seconds(node) > 0:
            skipped_startup += 1
            continue
        if context.current():
            runnable_by_core.setdefault(node.core_id, []).append(context)
        else:
            skipped_stale += 1
    running_by_core, _ = await _preview_running_lists_by_core(runnable_by_core) if runnable_by_core else ({}, [])
    ready_by_core: dict[str, list[PreviewContext]] = {}
    for core_id, nodes in runnable_by_core.items():
        if _live_session_is_active():
            break
        core_running_nodes = running_by_core.get(core_id)
        for context in nodes:
            if not context.current() or core_running_nodes is None:
                skipped_stale += 1
                continue
            node = context.node
            if node.node_id not in core_running_nodes:
                skipped_not_running += 1
                core_registry.record_preview_skip(node.core_id, node.node_id, "not_running_on_core")
                continue
            ready_by_core.setdefault(core_id, []).append(context)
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
    preview_worker_state.update({
        "last_round_finished_at": datetime.now(),
        "last_round_requested": requested,
        "last_round_skipped_offline": skipped_offline,
        "last_round_skipped_startup": skipped_startup,
        "last_round_skipped_not_running": skipped_not_running,
        "last_round_skipped_stale": skipped_stale,
        "last_error": None,
    })


async def _preview_running_lists_by_core(contexts: dict[str, list[PreviewContext]]) -> tuple[dict[str, set[int] | None], list[str]]:
    async def load_running_list(core_id: str) -> tuple[str, set[int] | None, str | None]:
        try:
            running_list = await remote_commands.get_running_list(
                core_id=core_id,
                timeout_seconds=PREVIEW_RUNNING_LIST_TIMEOUT_SECONDS,
                **({"expected_connection": connection} if (connection := contexts[core_id][0].connection) else {}),
            )
        except Exception as error:
            if any(ctx.current() for ctx in contexts[core_id]):
                log.bind(subsystem="preview", core_id=core_id, error_code="preview_running_list").debug(
                    "preview running list unavailable: {}", error,
                )
            return core_id, None, str(error)
        return core_id, set(running_list) if running_list is not False else None, None

    running_by_core: dict[str, set[int] | None] = {}
    errors: list[str] = []
    results = await asyncio.gather(*(load_running_list(core_id) for core_id in sorted(contexts)))
    for core_id, running_nodes, error_message in results:
        running_by_core[core_id] = running_nodes
        if error_message:
            errors.append(error_message)
    return running_by_core, errors


async def _request_preview_round_for_core(
    core_id: str,
    nodes: list[PreviewContext],
    *,
    quality: int,
    compression_mode: str,
    spacing: int,
) -> dict[str, Any]:
    nodes = sorted(nodes, key=lambda context: context.node.node_id)
    cursor = preview_round_cursors.get(core_id, -1)
    start = next((index for index, ctx in enumerate(nodes) if ctx.node.node_id > cursor), 0)
    nodes = nodes[start:] + nodes[:start]
    concurrency = max(1, min(PREVIEW_CORE_MAX_CONCURRENCY, len(nodes)))
    semaphore = asyncio.Semaphore(concurrency)
    spacing_lock = asyncio.Lock()
    next_request_at = 0.0
    requested = 0
    skipped_stale = 0

    async def request_node_preview(context: PreviewContext) -> None:
        nonlocal next_request_at, requested, skipped_stale
        node = context.node
        queued_at = time.monotonic()
        stale_deadline = queued_at + PREVIEW_REQUEST_QUEUE_STALE_SECONDS

        def stale() -> bool:
            nonlocal skipped_stale
            if context.current():
                return False
            core_registry.record_preview_skip(core_id, node.node_id, "node_state_changed")
            skipped_stale += 1
            return True

        async with semaphore:
            if stale():
                return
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
                    if stale():
                        return
                    if now >= stale_deadline:
                        skipped_stale += 1
                        core_registry.record_preview_skip(node.core_id, node.node_id, "request_queue_stale")
                        return
                    next_request_at = now + spacing
            if _live_session_is_active():
                core_registry.record_preview_skip(node.core_id, node.node_id, "live_paused")
                return
            latest = core_registry.get_preview_status(core_id, node.node_id).get("latest_captured_at")
            if latest and (captured_at := datetime.fromisoformat(latest)).tzinfo is None:
                latest = captured_at.astimezone().isoformat()
            interval = _preview_interval_seconds()
            reuse_age = min(interval, 30) if _viewer_is_active() else min(115, max(30, interval - 10))
            request_id = uuid4().hex
            active_preview_requests[request_id] = (context, time.monotonic() + PREVIEW_COMMAND_TIMEOUT_SECONDS)
            try:
                core_registry.record_preview_request(core_id, node.node_id)
                requested += 1
                preview_round_cursors[core_id] = node.node_id
                result = await remote_commands.capture_preview(
                    node.node_id, quality=quality, core_id=core_id, compression_mode=compression_mode,
                    timeout_seconds=PREVIEW_COMMAND_TIMEOUT_SECONDS, expected_connection=context.connection,
                    request_id=request_id, reuse_inspect_max_age_seconds=reuse_age,
                    latest_captured_at=latest,
                )
                reason = result.get("reason_code") if isinstance(result, dict) else None
                failure = _preview_upload_failure_message(result)
            except Exception as error:
                reason = getattr(error, "error_code", None)
                failure = str(error) or type(error).__name__
            finally:
                active_preview_requests.pop(request_id, None)
            if stale():
                return
            if reason in {"capture_cancelled", "capture_expired", "node_not_running"}:
                core_registry.record_preview_skip(core_id, node.node_id, reason)
                skipped_stale += 1
                return
            if failure:
                reason = reason or "capture_failed"
                if core_registry.record_preview_error(core_id, node.node_id, failure, reason):
                    _record_event(
                        category="preview", action="error", message=f"preview failed for {node.key}: {failure[:512]}",
                        severity="warning", core_id=core_id, node_id=node.node_id, node_key_value=node.key,
                        payload={"reason_code": reason},
                    )

    await asyncio.gather(*(request_node_preview(node) for node in nodes))
    return {
        "requested": requested,
        "skipped_stale": skipped_stale,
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
    cores_raw: Any = None,
) -> None:
    references = _screenshot_detection_references(next_detection_raw)
    if isinstance(cores_raw, list):
        for core in cores_raw:
            if not isinstance(core, dict):
                continue
            flow = core.get("ops", {}).get("boot_flow", {}) if isinstance(core.get("ops"), dict) else {}
            if flow.get("mode") != "managed" or flow.get("game_wait_mode") != "screen_match":
                continue
            core_label = f"{core.get('id', 'unknown')} boot_flow"
            region = flow.get("game_ready_region")
            if isinstance(region, str) and region:
                references["regions"].setdefault(region, []).append(core_label)
            hashes = flow.get("game_ready_hashes", [])
            if isinstance(hashes, (list, tuple)):
                for key in hashes:
                    if isinstance(key, str):
                        references["hashes"].setdefault(key, []).append(core_label)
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
    node_manual_operations.cancel_queued(reason="任务中心正在停止，排队操作已取消")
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
        "admission": task_center.admission.snapshot(),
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
    global ops_runtime, native_crash_collector
    process_lock = BackendProcessLock(_backend_process_lock_path())
    process_lock.acquire()
    try:
        application.state.backend_process_lock = process_lock
        _initialize_backend_runtime()
        _mount_frontend(application)
        redact = Redactor(config)
        store = DiagnosticStore(PROJECT_ROOT / "data" / "ldplayer2_diagnostics.sqlite3", redact,
                                report_failure=log.bind(local_only=True).warning)
        native_crash_collector = NativeCrashCollector(core_registry, lambda: operational_events, store)
        supervisor = SubsystemSupervisor(redact)
        ops_runtime = OpsRuntime(store, supervisor, proxy_bindings.ops)
        try:
            supervisor.register("preview", _preview_loop)
            supervisor.register("runtime_window_cleanup", _runtime_window_cleanup_loop)
            supervisor.register("notifications", notification_service.run_supervised)
            supervisor.register("operational_events", _watch_operational_events)
            supervisor.register("ops_service", ops_runtime.jobs.run)
            supervisor.register("disk_compact_schedule", ops_runtime.jobs.run_disk_schedule)
            supervisor.register("diagnostics")
            task_center.supervise_progress(supervisor.register("task_center"), supervisor.register("reconciler"))
            with diagnostic_logging(store.emit, redact, backend_log=PROJECT_ROOT / "data" / "logs" / "backend.log"):
                try:
                    await committed(store.flush())
                    await _startup_backend_runtime()
                    yield
                finally:
                    await _shutdown_backend_runtime()
        finally:
            await native_crash_collector.close()
            task_center.supervise_progress(None, None)
            ops_runtime = None
            native_crash_collector = None
            await asyncio.to_thread(store.close)
    finally:
        process_lock.release()


async def _watch_operational_events(progress: Progress) -> None:
    observed = None
    writer = get_sqlite_background_writer()
    while True:
        health = _event_store_health_snapshot()
        progress.state = "healthy" if health["healthy"] else "degraded"
        progress.last_error = health["last_error"]
        latest = health["last_success_at"]
        progress.idle(detail=f"consecutive_failures={health['consecutive_failures']}", progressed=latest != observed)
        progress.queue_depth = writer.pending_count()
        if (progress.queue_depth and latest is not None and
                (datetime.now() - latest).total_seconds() > 120):
            progress.state = "degraded"
            progress.last_error = "event writes have not advanced while work is pending"
        observed = latest
        await asyncio.sleep(5)


def create_app() -> FastAPI:
    application = FastAPI(
        title="LDPlayer2 Control API",
        version="0.1.0",
        lifespan=_backend_lifespan,
    )
    application.add_middleware(SelectiveGZipMiddleware)
    application.middleware("http")(require_management_auth)
    application.add_middleware(RuntimeCORSMiddleware, origins_provider=_runtime_cors_origins)

    @application.exception_handler(MaintenanceConflict)
    async def maintenance_conflict(_request: Request, error: MaintenanceConflict) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @application.exception_handler(ArtifactError)
    async def artifact_error(_request: Request, error: ArtifactError) -> JSONResponse:
        return JSONResponse(status_code=error.status, content={"detail": error.detail})

    @application.exception_handler(LoginVaultError)
    async def login_vault_error(_request: Request, error: LoginVaultError) -> JSONResponse:
        return JSONResponse(status_code=error.status, content={"detail": {"code": error.code, "message": str(error)}})

    @application.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
        # Model-level errors can retain the entire nested request as input.
        safe = [{key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()]
        return JSONResponse(status_code=422, content={"detail": safe})

    application.include_router(router)
    application.include_router(make_ops_router(lambda: ops_runtime, lambda: core_registry, _require_auth,
                                               config_guard_action_recorded=_record_config_guard_action,
                                               metrics=lambda: task_center.metrics,
                                               script_trace_store=lambda: script_trace_store,
                                               operational_events=lambda: operational_events,
                                               on_vault_changed=_broadcast_boot_relogin_hint))
    application.include_router(make_artifact_download_router(lambda: ops_runtime, lambda: core_registry))
    application.include_router(make_boot_relogin_router(
        lambda: ops_runtime, lambda: core_registry, lambda **kw: _record_event(**kw), _finish_boot_relogin_abort,
        on_vault_changed=_broadcast_boot_relogin_hint,
    ))
    application.include_router(make_proxy_router(
        lambda: config, lambda: core_registry, _record_event, revocations=proxy_receiver_revocations,
        binding_summary=lambda core_id: proxy_bindings.summary(core_id),
    ))
    application.include_router(make_binding_router(lambda: proxy_bindings))
    return application


app = create_app()
