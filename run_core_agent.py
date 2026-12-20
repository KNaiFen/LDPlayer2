from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing, suppress
import hashlib
import json
import logging
import math
import re
import signal
import ssl
import sys
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import count
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from time import perf_counter, time as unix_time
from typing import Any, Awaitable, Callable, TextIO, TypeVar
from urllib.parse import urlsplit

import cv2
import httpx
import numpy as np
import websockets
from websockets.exceptions import ConnectionClosedOK, WebSocketException

from ldplayer2_core import safe_command_api
from ldplayer2_core.config import EmulatorPaths, GlobalSettings, parse_screenshot_detection
from ldplayer2_core.cpu_affinity import CPUAffinityController
from ldplayer2_core.config_recovery import (
    ConfigLoadResult,
    load_json_config,
    preserve_corrupt_primary,
    summarize_config_error,
    write_json_with_last_good,
)
from ldplayer2_core.detection import inspect_screenshot_images_detailed
from ldplayer2_core.h264_fmp4 import LDMP_DELTA, LDMP_INIT, LDMP_KEYFRAME, Fmp4Muxer, pack_ldmp_packet
from ldplayer2_core.identity import validate_core_id
from ldplayer2_core.image_hash import read_screenshot_image
from ldplayer2_core.live_capture import (
    AdbH264CaptureError,
    AdbH264StreamCapturer,
    AdbRawCaptureError,
    AdbRawScreencapCapturer,
    AdbServerCoordinator,
    compute_h264_dimensions,
    compute_motion_thumb,
    decode_raw_screencap_view,
    encode_bgr_frame,
    h264_target_bitrate,
    is_frame_static,
    normalized_to_pixel,
    raw_view_to_bgr,
    resolve_live_input_dimensions,
    resize_image_to_max_edge,
)
from ldplayer2_core.proxy_bridge import PROXY_COMMANDS, ProxyBridge
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.screenshot_paths import resolve_screenshot_path, validate_screenshot_name
from ldplayer2_core.shadowsocks_provision import PROVISION_COMMANDS, ShadowsocksProvision
from ldplayer2_core.utils import CommandExecutionError


READ_ONLY_TEST_COMMANDS = ("get_running_list",)
SKIPPED_TEST_COMMANDS = {
    *PROXY_COMMANDS,
    *PROVISION_COMMANDS,
    "globalsetting",
    "launch",
    "quit",
    "quitall",
    "reboot",
    "sort_window",
    "tap",
    "start_app",
    "screenshot",
    "screenshot_inspect",
    "capture_preview",
    "capture_live_preview",
    "publish_screenshot_preview",
    "adb_restart",
    "delete_all_temp_files",
    "delete_number_temp_files",
}
LIVE_STATS_INTERVAL_SECONDS = 5.0
LIVE_INPUT_TEXT_MAX_BYTES = 4096
CORE_AGENT_LOGGER_NAME = "ldplayer2.core_agent"
SENSITIVE_LOG_KEY_PARTS = ("token", "password", "secret", "authorization", "x-core-token")
UNVALIDATED_SCREENSHOT_LOG_KEYS = {"screenshot_name", "previous_screenshot_name"}
LOG_PREVIEW_LIMIT = 200
DEFAULT_LOG_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 10
HIGH_FREQUENCY_SUCCESS_COMMANDS = {"capture_preview", "capture_live_preview", "publish_screenshot_preview"}
COMMAND_PRIORITY_INSPECTION = 0
COMMAND_PRIORITY_NORMAL = 1
COMMAND_PRIORITY_LIVE = 2
CORE_COMMAND_QUEUE_LIMIT = 128
PROXY_COMMAND_QUEUE_LIMIT = 32
IDEMPOTENCY_RESULT_CACHE_LIMIT = 256
MAX_COMMAND_DEADLINE_SECONDS = 300.0
COMMAND_DEADLINE_CLOCK_SKEW_SECONDS = 30.0
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
INSPECT_FRAME_CACHE_MIN_LIMIT = 32
INSPECT_FRAME_CACHE_MAX_LIMIT = 256
INSPECT_FRAME_CACHE_LIMIT = INSPECT_FRAME_CACHE_MIN_LIMIT
LIVE_STREAM_STOP_TIMEOUT_SECONDS = 0.5
T = TypeVar("T")
COMMAND_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
CONTROL_WS_LOGGER = logging.getLogger("ldplayer2.core_agent.control_transport")
CONTROL_WS_LOGGER.setLevel(logging.INFO)  # DEBUG transport frames can contain Core and gateway credentials.


class CoreAgentLogFilter(logging.Filter):
    def __init__(self, core_id: str) -> None:
        super().__init__()
        self.core_id = core_id

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "core_id"):
            record.core_id = self.core_id
        return True


class CoreAgentConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        exc_info = record.exc_info
        exc_text = record.exc_text
        record.exc_info = None
        record.exc_text = None
        try:
            return super().format(record)
        finally:
            record.exc_info = exc_info
            record.exc_text = exc_text


def configure_core_agent_logging(
    core_id: str,
    *,
    log_dir: str | Path = "data/logs",
    log_file: str | Path | None = None,
    file_log_level: str | int = "WARNING",
    console_log_level: str | int = "WARNING",
    console_stream: TextIO | None = None,
) -> logging.Logger:
    resolved_file = Path(log_file) if log_file is not None else Path(log_dir) / f"core_agent_{core_id}.log"
    resolved_file.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(f"{CORE_AGENT_LOGGER_NAME}.{core_id}")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    for existing_filter in list(logger.filters):
        logger.removeFilter(existing_filter)
    logger.propagate = False
    file_level = _parse_log_level(file_log_level)
    console_level = _parse_log_level(console_log_level)
    logger.setLevel(min(file_level, console_level, logging.DEBUG))
    logger.addFilter(CoreAgentLogFilter(core_id))

    file_handler = RotatingFileHandler(
        resolved_file,
        maxBytes=DEFAULT_LOG_MAX_BYTES,
        backupCount=DEFAULT_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(file_level)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s | core=%(core_id)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(console_stream)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(CoreAgentConsoleFormatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(console_handler)

    logger.info(
        "core logger initialized log_file=%s file_level=%s console_level=%s",
        resolved_file,
        logging.getLevelName(file_level),
        logging.getLevelName(console_level),
    )
    return logger


def _parse_log_level(level: str | int) -> int:
    if isinstance(level, int):
        return level
    parsed = logging.getLevelName(str(level).upper())
    if not isinstance(parsed, int):
        raise ValueError(f"invalid log level: {level}")
    return parsed


def _is_sensitive_log_key(key: str) -> bool:
    normalized = key.lower().replace("_", "-")
    return any(part in normalized for part in SENSITIVE_LOG_KEY_PARTS)


def _safe_log_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): ("***" if _is_sensitive_log_key(str(key)) else _safe_log_value(item)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) > 8:
            return f"<{type(value).__name__} len={len(value)}>"
        return [_safe_log_value(item) for item in value]
    if isinstance(value, (str, bytes)):
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
        if len(text) > LOG_PREVIEW_LIMIT:
            return f"{text[:LOG_PREVIEW_LIMIT]}...<truncated len={len(text)}>"
        return text
    return value


def _summarize_command_payload(payload: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key, value in payload.items():
        key_text = str(key)
        if _is_sensitive_log_key(key_text) or key_text in UNVALIDATED_SCREENSHOT_LOG_KEYS:
            summary[key_text] = "***"
        elif key_text == "detection":
            rules = value.get("rules") if isinstance(value, dict) else None
            summary["detection_rules"] = len(rules) if isinstance(rules, list) else "provided"
        elif key_text == "hash_list":
            summary["hash_count"] = len(value) if isinstance(value, dict) else "provided"
        elif key_text == "click_targets":
            summary["click_target_count"] = len(value) if isinstance(value, dict) else "provided"
        else:
            summary[key_text] = _safe_log_value(value)
    return summary


@dataclass(frozen=True)
class CoreAgentConfig:
    core_id: str
    backend_ws_url: str
    backend_http_url: str
    token: str
    ca_cert: str | None
    paths: EmulatorPaths
    global_settings: GlobalSettings
    cpu_affinity_enabled: bool = False
    core_auto_restart_enabled: bool = False
    auto_restart_debounce_seconds: int = 5


class PreviewCommandError(RuntimeError):
    def __init__(self, message: str, status: dict[str, Any]) -> None:
        super().__init__(message)
        self.status = status


class CommandResultSendError(RuntimeError):
    pass


class CommandCancelledError(RuntimeError):
    pass


class CommandDeadlineExceededError(RuntimeError):
    pass


class IdempotencyConflictError(RuntimeError):
    pass


CORE_AGENT_PATH_FIELDS = (
    "dnconsole",
    "ldconsole",
    "ldexe",
    "adb",
    "temp_folder",
    "output_folder",
    "temp_screenshots",
)
CORE_AGENT_GLOBAL_SETTING_FIELDS = ("fps", "audio", "fastplay", "cleanmode")


def parse_core_agent_config(raw: dict[str, Any]) -> CoreAgentConfig:
    if not isinstance(raw, dict):
        raise ValueError("core agent configuration root must be an object")

    core_id = validate_core_id(_required_config_text(raw.get("core_id"), "core_id"))
    backend_ws_url = _validated_backend_url(
        raw.get("backend_ws_url"),
        "backend_ws_url",
        allowed_schemes={"ws", "wss"},
    )
    backend_http_url = _validated_backend_url(
        raw.get("backend_http_url"),
        "backend_http_url",
        allowed_schemes={"http", "https"},
    )
    token = _required_config_text(raw.get("token"), "token")
    ca_cert = _optional_config_text(raw.get("ca_cert"), "ca_cert")
    paths = _parse_core_agent_paths(raw.get("paths"))
    global_settings = _parse_core_agent_global_settings(raw.get("global_settings"))
    cpu_affinity_enabled = raw.get("cpu_affinity_enabled", False)
    if not isinstance(cpu_affinity_enabled, bool):
        raise ValueError("cpu_affinity_enabled must be boolean")
    auto_restart_enabled, auto_restart_debounce_seconds = _parse_core_agent_auto_restart(raw)

    return CoreAgentConfig(
        core_id=core_id,
        backend_ws_url=backend_ws_url,
        backend_http_url=backend_http_url,
        token=token,
        ca_cert=ca_cert,
        paths=paths,
        global_settings=global_settings,
        cpu_affinity_enabled=cpu_affinity_enabled,
        core_auto_restart_enabled=auto_restart_enabled,
        auto_restart_debounce_seconds=auto_restart_debounce_seconds,
    )


def _required_config_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    return text


def _optional_config_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be null or a string")
    return value.strip() or None


def _validated_backend_url(value: Any, label: str, *, allowed_schemes: set[str]) -> str:
    text = _required_config_text(value, label).rstrip("/")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc:
        schemes = "/".join(sorted(allowed_schemes))
        raise ValueError(f"{label} must be an absolute {schemes} URL")
    return text


def _required_config_object(value: Any, label: str, expected_fields: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    missing = [field for field in expected_fields if field not in value]
    if missing:
        raise ValueError(f"{label} is missing required fields: {', '.join(missing)}")
    unknown = sorted(set(value) - set(expected_fields))
    if unknown:
        raise ValueError(f"{label} contains unknown fields: {', '.join(unknown)}")
    return value


def _required_config_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    return value


def _config_int_at_least(value: Any, label: str, minimum: int) -> int:
    number = _required_config_int(value, label)
    if number < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    return number


def _config_int_between(value: Any, label: str, minimum: int, maximum: int) -> int:
    number = _config_int_at_least(value, label, minimum)
    if number > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return number


def _parse_core_agent_paths(value: Any) -> EmulatorPaths:
    raw = _required_config_object(value, "paths", CORE_AGENT_PATH_FIELDS)
    return EmulatorPaths(**{
        field: _required_config_text(raw[field], f"paths.{field}")
        for field in CORE_AGENT_PATH_FIELDS
    })


def _parse_core_agent_global_settings(value: Any) -> GlobalSettings:
    raw = _required_config_object(value, "global_settings", CORE_AGENT_GLOBAL_SETTING_FIELDS)
    return GlobalSettings(
        fps=_config_int_at_least(raw["fps"], "global_settings.fps", 1),
        audio=_config_int_between(raw["audio"], "global_settings.audio", 0, 1),
        fastplay=_config_int_between(raw["fastplay"], "global_settings.fastplay", 0, 1),
        cleanmode=_config_int_between(raw["cleanmode"], "global_settings.cleanmode", 0, 1),
    )


def _parse_core_agent_auto_restart(raw: dict[str, Any]) -> tuple[bool, int]:
    enabled = raw.get("core_auto_restart_enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("core_auto_restart_enabled must be boolean")
    debounce_seconds = raw.get("auto_restart_debounce_seconds", 5)
    debounce_seconds = _config_int_at_least(
        debounce_seconds,
        "auto_restart_debounce_seconds",
        1,
    )

    if "auto_restart" not in raw:
        return enabled, debounce_seconds
    auto_restart = raw["auto_restart"]
    if not isinstance(auto_restart, dict):
        raise ValueError("auto_restart must be an object")
    unknown = sorted(set(auto_restart) - {"enabled", "debounce_seconds"})
    if unknown:
        raise ValueError(f"auto_restart contains unknown fields: {', '.join(unknown)}")
    if "enabled" in auto_restart:
        enabled = auto_restart["enabled"]
        if not isinstance(enabled, bool):
            raise ValueError("auto_restart.enabled must be boolean")
    if "debounce_seconds" in auto_restart:
        debounce_seconds = _config_int_at_least(
            auto_restart["debounce_seconds"],
            "auto_restart.debounce_seconds",
            1,
        )
    return enabled, debounce_seconds


def core_agent_config_to_raw(config: CoreAgentConfig) -> dict[str, Any]:
    return {
        "core_id": config.core_id,
        "backend_ws_url": config.backend_ws_url,
        "backend_http_url": config.backend_http_url,
        "token": config.token,
        "ca_cert": config.ca_cert,
        "paths": asdict(config.paths),
        "global_settings": asdict(config.global_settings),
        "cpu_affinity_enabled": config.cpu_affinity_enabled,
        "auto_restart": {
            "enabled": config.core_auto_restart_enabled,
            "debounce_seconds": config.auto_restart_debounce_seconds,
        },
    }


def load_core_agent_config_result(path: str | Path) -> ConfigLoadResult[CoreAgentConfig]:
    return load_json_config(path, parse_core_agent_config)


def load_core_agent_config(path: str | Path) -> CoreAgentConfig:
    return load_core_agent_config_result(path).value


@dataclass
class PendingCommand:
    proxy: bool
    cancellation: asyncio.Event
    count: int = 1


class CoreAgent:
    def __init__(
        self,
        config: CoreAgentConfig,
        config_path: str | Path = "core_agent.json",
        test_mode: bool = False,
        logger: logging.Logger | None = None,
        status_stream: TextIO | None = None,
        raw_live_capturer: Any | None = None,
        h264_live_capturer: AdbH264StreamCapturer | None = None,
    ) -> None:
        self.config = config
        self.config_path = Path(config_path)
        self.test_mode = test_mode
        self.proxy_bridge = None if test_mode or not ProxyBridge.available() else ProxyBridge(
            self.config_path.parent / "data" / "proxy" / config.core_id, config.core_id,
        )
        self.logger = logger or logging.getLogger(f"{CORE_AGENT_LOGGER_NAME}.{config.core_id}")
        if not self.logger.handlers:
            self.logger.addHandler(logging.NullHandler())
        self.commands = LDPlayerCommandAPI(paths=config.paths, global_settings=config.global_settings)
        self._adb_coordinator = AdbServerCoordinator()
        self._raw_live_commands = None
        self.raw_live_capturer = raw_live_capturer
        self.h264_live_capturer = h264_live_capturer
        # A mock with an LDPlayerCommandAPI spec passes isinstance without using real commands.
        if raw_live_capturer is None and not self.test_mode and issubclass(type(self.commands), safe_command_api.LDPlayerCommandAPI):
            server_coordinator = self._adb_coordinator
            self.raw_live_capturer = AdbRawScreencapCapturer(
                adb_executable=lambda: getattr(self.commands.paths, "adb", None),
                server_coordinator=server_coordinator,
            )
            if h264_live_capturer is None:
                self.h264_live_capturer = AdbH264StreamCapturer(
                    adb_executable=lambda: getattr(self.commands.paths, "adb", None),
                    server_coordinator=server_coordinator,
                )
            self._raw_live_commands = self.commands
        self._live_stream_task: asyncio.Task | None = None
        self._live_stream_session_id: str | None = None
        self._live_stream_keyframe_event: asyncio.Event | None = None
        self._retiring_live_tasks: set[asyncio.Task] = set()
        self.cpu_affinity = CPUAffinityController()
        self._cpu_affinity_tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self.config_applied = True
        self.config_updated_at: str | None = None
        self.last_config_error: str | None = None
        self.last_command_status: dict[str, Any] | None = None
        self.last_cpu_affinity_status: dict[str, Any] | None = None
        self.last_screenshot_status: dict[str, Any] | None = None
        self.last_preview_status: dict[str, Any] | None = None
        self._send_lock: asyncio.Lock | None = None
        self._command_sequence = count()
        self._pending_commands: dict[str, PendingCommand] = {}
        self._idempotency_results: OrderedDict[str, tuple[str, dict[str, Any]]] = OrderedDict()
        self._inspect_frame_cache: OrderedDict[int, tuple[str, np.ndarray, int, str]] = OrderedDict()
        self._online_node_count = 0
        self._preview_http_client: httpx.Client | None = None
        self._preview_http_lock = Lock()
        self._closed = False
        self.status_stream = status_stream if status_stream is not None else sys.stdout
        self._exit_status_printed = False

    async def run_forever(self) -> None:
        try:
            if self.proxy_bridge is not None:
                result = await ShadowsocksProvision(self.commands, self.proxy_bridge).recover()
                if not result["ok"]:
                    self.logger.warning("Shadowsocks binding recovery pending: %s", result["error"])
            while True:
                try:
                    await self._run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.logger.warning("core agent disconnected; retrying in 5s error=%s", error, exc_info=True)
                    await asyncio.sleep(5)
        finally:
            try:
                try:
                    await self._stop_live_stream()
                    if self._retiring_live_tasks:
                        _, pending = await asyncio.wait(self._retiring_live_tasks, timeout=LIVE_STREAM_STOP_TIMEOUT_SECONDS)
                        if pending:
                            self.logger.warning("%s live capture tasks still cleaning up at shutdown", len(pending))
                finally:
                    await self._stop_cpu_affinity_tasks()
            finally:
                self.close()
                self._status("核心已退出")

    def close(self) -> None:
        self._cancel_all_cpu_affinity_tasks()
        with self._preview_http_lock:
            self._closed = True
            if self._preview_http_client is not None:
                self._preview_http_client.close()
                self._preview_http_client = None

    async def _run_once(self) -> None:
        self.logger.info(
            "connecting to backend ws_url=%s test_mode=%s",
            self.config.backend_ws_url,
            self.test_mode,
        )
        async with websockets.connect(
            self.config.backend_ws_url, ssl=self._ssl_context("ws"), logger=CONTROL_WS_LOGGER,
        ) as websocket:
            self._send_lock = asyncio.Lock()
            await websocket.send(json.dumps({
                "type": "core.hello",
                "payload": {
                    "core_id": self.config.core_id,
                    "token": self.config.token,
                    "capabilities": self._capabilities(),
                },
            }, ensure_ascii=False))
            hello = json.loads(await websocket.recv())
            if hello.get("type") != "core.hello.ok":
                raise RuntimeError("unexpected backend hello")
            self.logger.info("backend hello accepted")
            await self._apply_config_message(websocket, hello)
            self.logger.info("core connected to backend")
            self._status("核心已连接后端，正在等待后端命令")
            self._command_sequence = count()
            command_queue: asyncio.PriorityQueue[tuple[int, int, dict[str, Any] | None]] = asyncio.PriorityQueue(
                maxsize=CORE_COMMAND_QUEUE_LIMIT
            )
            proxy_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=PROXY_COMMAND_QUEUE_LIMIT)
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(websocket))
            worker_task = asyncio.create_task(self._command_worker(websocket, command_queue))
            proxy_worker_task = asyncio.create_task(self._command_worker(websocket, proxy_queue))
            reader_task = asyncio.create_task(self._websocket_reader(websocket, command_queue, proxy_queue))
            tasks = {reader_task, heartbeat_task, worker_task, proxy_worker_task}
            if self.proxy_bridge is not None:
                tasks.add(asyncio.create_task(self._proxy_status_loop(websocket, self.proxy_bridge)))
            try:
                done, _ = await asyncio.wait(
                    tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    exception = task.exception()
                    if exception is not None:
                        raise exception
                if worker_task in done:
                    raise RuntimeError("core command worker exited unexpectedly")
                if proxy_worker_task in done:
                    raise RuntimeError("core proxy command worker exited unexpectedly")
                if heartbeat_task in done:
                    raise RuntimeError("core heartbeat loop exited unexpectedly")
            finally:
                self.logger.info("core websocket loop ending")
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self._inspect_frame_cache.clear()
                await self._stop_live_stream()
                self._pending_commands.clear()
                self._send_lock = None

    async def _websocket_reader(
        self,
        websocket: Any,
        command_queue: Any,
        proxy_queue: asyncio.Queue[dict[str, Any]] | None = None,
    ) -> None:
        async for raw_message in websocket:
            message = json.loads(raw_message)
            if not isinstance(message, dict):
                raise ValueError("core protocol message must be an object")
            message_type = message.get("type")
            if message_type == "command.request":
                try:
                    self._validate_command_request(message)
                    queue = proxy_queue if proxy_queue is not None and message["command"] in PROXY_COMMANDS else command_queue
                    await self._enqueue_command(queue, message)
                except asyncio.QueueFull:
                    await self._send_json(websocket, self._rejected_command_result(message, "command queue is full"))
                except (TypeError, ValueError, IdempotencyConflictError) as error:
                    await self._send_json(websocket, self._rejected_command_result(message, str(error)))
            elif message_type == "command.cancel":
                self._cancel_command(message)
            elif message_type == "core.config.update":
                self.logger.info("core config update message received")
                await self._apply_config_message(websocket, message)
            elif message_type == "core.proxy.config.update" and self.proxy_bridge is not None:
                await self.proxy_bridge.save_desired(message.get("payload"))
            elif message_type == "live.start" and not self.test_mode:
                payload = message.get("payload")
                if isinstance(payload, dict):
                    await self._start_live_stream(payload)
            elif message_type == "live.stop":
                payload = message.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
                    await self._stop_live_stream(payload["session_id"])
            elif message_type == "live.keyframe":
                payload = message.get("payload")
                if (
                    isinstance(payload, dict) and isinstance(payload.get("session_id"), str)
                    and payload["session_id"] == self._live_stream_session_id
                    and self._live_stream_keyframe_event is not None
                ):
                    self._live_stream_keyframe_event.set()

    async def _start_live_stream(self, payload: dict[str, Any]) -> None:
        session_id = payload.get("session_id")
        node_id = payload.get("node_id")
        max_edge = payload.get("max_edge")
        quality = payload.get("quality")
        compression_mode = payload.get("compression_mode")
        max_fps = payload.get("max_fps")
        codec = payload.get("codec", "jpeg")
        if not (
            isinstance(session_id, str) and session_id
            and type(node_id) is int and node_id >= 0
            and type(max_edge) is int and max_edge >= 1
            and type(quality) is int and 1 <= quality <= 100
            and compression_mode in ("core", "backend")
            and codec in ("jpeg", "h264")
            and (max_fps is None or (type(max_fps) in (int, float) and 0 <= max_fps < math.inf))
        ):
            self.logger.warning("invalid live.start payload")
            return
        await self._stop_live_stream()
        fps_limit = 8.0 if compression_mode == "core" else 3.0
        self._live_stream_session_id = session_id
        keyframe_event = self._live_stream_keyframe_event = asyncio.Event()
        self._live_stream_task = asyncio.create_task(self._run_live_stream(
            session_id, node_id, max_edge, quality, compression_mode, min(fps_limit, max_fps or fps_limit),
            codec=codec, keyframe_event=keyframe_event,
        ))

    async def _stop_live_stream(self, session_id: str | None = None) -> None:
        task = self._live_stream_task
        if task is None or (session_id is not None and session_id != self._live_stream_session_id):
            return
        self._live_stream_task = self._live_stream_session_id = self._live_stream_keyframe_event = None
        self._retiring_live_tasks.add(task)
        task.add_done_callback(self._retire_live_stream)
        if not task.cancelling():
            task.cancel()
        await asyncio.wait((task,), timeout=LIVE_STREAM_STOP_TIMEOUT_SECONDS)

    def _retire_live_stream(self, task: asyncio.Task) -> None:
        self._retiring_live_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.warning("live stream cleanup failed: %s", error, exc_info=error)

    async def _run_live_stream(
        self, session_id: str, node_id: int, max_edge: int, quality: int, compression_mode: str, fps: float,
        *, codec: str = "jpeg", keyframe_event: asyncio.Event,
    ) -> None:
        backend_url = urlsplit(self.config.backend_ws_url)
        stream_url = backend_url._replace(
            path=f"/cores/{self.config.core_id}/nodes/{node_id}/live-stream", query="", fragment="",
        ).geturl()
        try:
            async with websockets.connect(
                stream_url,
                ssl=self._ssl_context("ws"),
                max_size=1024 * 1024,
                close_timeout=1.0,
                compression=None,
            ) as websocket:
                await websocket.send(json.dumps({
                    "type": "live.hello",
                    "core_id": self.config.core_id,
                    "token": self.config.token,
                    "session_id": session_id,
                }))
                hello = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5.0))
                if not isinstance(hello, dict) or hello.get("type") != "live.hello.ok":
                    raise ValueError("backend did not accept live.hello")

                send_lock = asyncio.Lock()
                inputs: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
                display_state: dict[str, tuple[int, int] | None] = {"display": None, "sent_frame": None}
                force_next_frame = asyncio.Event()

                async def send(data: str | bytes) -> None:
                    async with send_lock:
                        await websocket.send(data)

                async def send_ack(ack: dict[str, Any]) -> None:
                    try:
                        async with asyncio.timeout(1.0):
                            await send(json.dumps(ack, ensure_ascii=False))
                    except Exception as error:
                        self.logger.warning("live input ack failed node_id=%s: %s", node_id, error)

                async def receive_until_closed() -> None:
                    async for message in websocket:
                        if not isinstance(message, str) or len(message) > LIVE_INPUT_TEXT_MAX_BYTES:
                            continue
                        try:
                            if len(message.encode("utf-8")) > LIVE_INPUT_TEXT_MAX_BYTES:
                                continue
                            payload = json.loads(message)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(payload, dict) or payload.get("type") != "live.input":
                            continue
                        try:
                            inputs.put_nowait(payload)
                        except asyncio.QueueFull:
                            await send_ack(self._live_input_ack(payload, ok=False, error="操作队列繁忙，请稍候"))

                async def process_inputs() -> None:
                    while True:
                        payload = await inputs.get()
                        try:
                            ack = await self._execute_live_input(node_id, payload, display_state)
                            if ack["ok"]:
                                force_next_frame.set()
                        except Exception as error:
                            self.logger.warning("live input failed node_id=%s: %s", node_id, error)
                            ack = self._live_input_ack(payload, ok=False, error=str(error)[:256])
                        await send_ack(ack)

                async def send_frames() -> None:
                    if codec == "h264":
                        capturer = self._active_h264_capturer()
                        if capturer is not None:
                            if await self._send_live_h264_frames(send, capturer, node_id, max_edge, display_state, keyframe_event):
                                return
                        else:
                            self.logger.warning("live H.264 unavailable node_id=%s, switching to JPEG", node_id)
                    await self._send_live_frames(
                        send, node_id, max_edge, quality, compression_mode, fps, display_state, session_id=session_id,
                        force_codec_meta="jpeg" if codec == "h264" else None,
                        force_next_frame=force_next_frame,
                    )

                recv_task = asyncio.create_task(receive_until_closed())
                frame_task = asyncio.create_task(send_frames())
                input_task = asyncio.create_task(process_inputs())
                try:
                    done, _ = await asyncio.wait((recv_task, frame_task), return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in (recv_task, input_task, frame_task):
                        task.cancel()
                    await asyncio.gather(recv_task, input_task, frame_task, return_exceptions=True)
        except ConnectionClosedOK:
            pass
        except (OSError, TimeoutError, ValueError, WebSocketException) as error:
            self.logger.warning("live stream ended node_id=%s error=%s", node_id, error)
        finally:
            if self._live_stream_task is asyncio.current_task():
                self._live_stream_task = self._live_stream_session_id = self._live_stream_keyframe_event = None

    @staticmethod
    def _live_input_ack(payload: dict[str, Any], **result: Any) -> dict[str, Any]:
        return {
            "type": "live.input.ack", "action": payload.get("action"), "viewer_gen": payload.get("viewer_gen"),
            **({"id": payload["id"]} if "id" in payload else {}), **result,
        }

    async def _execute_live_input(
        self, node_id: int, payload: dict[str, Any], display_state: dict[str, tuple[int, int] | None],
    ) -> dict[str, Any]:
        action = payload.get("action")
        if action not in ("tap", "swipe", "key"):
            return self._live_input_ack(payload, ok=False, error="invalid input payload")
        if self.test_mode:
            return self._live_input_ack(payload, ok=False, error="当前连接不支持实时操控")
        capturer = self._active_h264_capturer() or self._active_raw_capturer()
        method = getattr(capturer, {"tap": "input_tap", "swipe": "input_swipe", "key": "input_keyevent"}[action], None)
        if not callable(method):
            return self._live_input_ack(payload, ok=False, error="当前连接不支持实时操控")
        try:
            if action == "key":
                key = payload["key"]
                await method(node_id, key)
                return self._live_input_ack(payload, ok=True, key=key)

            if display_state["sent_frame"] is None:
                return self._live_input_ack(payload, ok=False, error="画面切换中，请稍候")
            if display_state["display"] is None:
                probe = getattr(capturer, "probe_display_size", None)
                if callable(probe):
                    probed = await probe(node_id)
                    # A full-resolution JPEG frame may have supplied dimensions during the probe.
                    if display_state["display"] is None:
                        display_state["display"] = probed
            sent_frame = display_state["sent_frame"]
            if sent_frame is None:
                return self._live_input_ack(payload, ok=False, error="画面切换中，请稍候")
            if "frame_width" in payload or "frame_height" in payload:
                fw, fh = payload.get("frame_width"), payload.get("frame_height")
                sw, sh = sent_frame
                if not (
                    type(fw) is int and 1 <= fw <= 4096 and type(fh) is int and 1 <= fh <= 4096
                    and (fw > fh) == (sw > sh) and (fw == fh) == (sw == sh)
                    and abs(fw / fh - sw / sh) <= 0.03
                ):
                    return self._live_input_ack(payload, ok=False, error="画面方向或分辨率已变化，请重试")
            dimensions = resolve_live_input_dimensions(display_state["display"], sent_frame)
            if dimensions is None:
                return self._live_input_ack(payload, ok=False, error="无法确认模拟器分辨率")
            if action == "tap":
                x, y = normalized_to_pixel(payload["x"], payload["y"], *dimensions)
                await method(node_id, x, y)
            else:
                x1, y1 = normalized_to_pixel(payload["x1"], payload["y1"], *dimensions)
                x, y = normalized_to_pixel(payload["x2"], payload["y2"], *dimensions)
                await method(node_id, x1, y1, x, y, payload.get("duration_ms", 200))
            return self._live_input_ack(payload, ok=True, x=x, y=y)
        except (AdbRawCaptureError, OSError, ValueError, KeyError, TypeError) as error:
            self.logger.warning("live input failed node_id=%s: %s", node_id, error)
            return self._live_input_ack(payload, ok=False, error=str(error)[:256])

    def _active_raw_capturer(self) -> Any | None:
        if self._raw_live_commands is not None and self.commands is not self._raw_live_commands:
            return None
        return self.raw_live_capturer

    def _clear_adb_serial_caches(
        self, node_id: int | None = None, *, reset_server_cooldown: bool = False,
    ) -> None:
        for capturer in (self.raw_live_capturer, self.h264_live_capturer):
            clear = getattr(capturer, "clear_serial_cache", None)
            if callable(clear):
                clear(node_id, reset_server_cooldown=reset_server_cooldown)

    def _active_h264_capturer(self) -> AdbH264StreamCapturer | None:
        if (
            self.test_mode or not issubclass(type(self.commands), safe_command_api.LDPlayerCommandAPI)
            or (self._raw_live_commands is not None and self.commands is not self._raw_live_commands)
        ):
            return None
        return self.h264_live_capturer

    async def _send_live_h264_frames(
        self, send: Callable[[str | bytes], Awaitable[None]], capturer: AdbH264StreamCapturer, node_id: int,
        max_edge: int, display_state: dict[str, tuple[int, int] | None], keyframe_event: asyncio.Event,
    ) -> bool:
        """Return False only when JPEG should take over before the first media packet."""
        bitrate = h264_target_bitrate(max_edge)
        muxer = Fmp4Muxer()
        sent_media = False
        failures = 0
        stats_started = perf_counter()
        stat_frames = stat_bytes = 0
        stat_send_ms = 0.0
        while True:
            keyframe_event.clear()
            display_state["sent_frame"] = None
            segment_sent = False
            try:
                probed = await capturer.probe_display_size(node_id)
                display_state["display"] = probed
                width, height = compute_h264_dimensions(*(probed or (1280, 720)), max_edge)
                async with aclosing(capturer.stream_segment(
                    node_id, width, height, bitrate, cancel_event=keyframe_event,
                )) as stream:
                    async for au in stream:
                        if keyframe_event.is_set():
                            break
                        if au is None:
                            if not segment_sent:
                                continue
                            await send(json.dumps({
                                "type": "live.heartbeat", "capture_mode": "h264",
                                "width": display_width, "height": display_height, "skipped_static": True,
                            }))
                        else:
                            if not au.sps or not au.pps or (
                                not au.is_keyframe and (not segment_sent or (au.sps, au.pps) != muxer.parameter_sets)
                            ):
                                continue
                            if (init := muxer.update_init(au.sps, au.pps)) is not None:
                                generation, mime, display_width, display_height, init_bytes = init
                                display_state["sent_frame"] = None
                                await send(json.dumps({
                                    "type": "live.meta", "capture_mode": "h264", "codec": "h264",
                                    "codec_mime": mime, "width": display_width, "height": display_height,
                                }))
                                init_packet = pack_ldmp_packet(LDMP_INIT, generation, 0, init_bytes)
                                await send(init_packet)
                            media = muxer.mux_access_unit(au)
                            packet = pack_ldmp_packet(
                                LDMP_KEYFRAME if au.is_keyframe else LDMP_DELTA,
                                muxer.init_gen, muxer.sequence_number, media,
                            )
                            sending = perf_counter()
                            await send(packet)
                            if au.is_keyframe:
                                display_state["sent_frame"] = (display_width, display_height)
                            stat_send_ms += (perf_counter() - sending) * 1000.0
                            stat_frames += 1
                            stat_bytes += len(packet)
                            sent_media = segment_sent = True
                            failures = 0

                        now = perf_counter()
                        elapsed = now - stats_started
                        if elapsed >= LIVE_STATS_INTERVAL_SECONDS and elapsed > 0:
                            await send(json.dumps({
                                "type": "live.stats", "capture_ms": 0.0, "encode_ms": 0.0,
                                "send_ms": round(stat_send_ms / stat_frames, 1) if stat_frames else 0.0,
                                "captured": stat_frames, "sent": stat_frames, "skipped_static": 0,
                                "avg_kb": round(stat_bytes / stat_frames / 1024, 1) if stat_frames else 0.0,
                                "bitrate_kb_s": round(stat_bytes / elapsed / 1000, 1),
                            }))
                            stats_started = now
                            stat_frames = stat_bytes = 0
                            stat_send_ms = 0.0
                if not segment_sent and not keyframe_event.is_set():
                    raise AdbH264CaptureError("recording ended without a usable H.264 keyframe")
            except (AdbH264CaptureError, ValueError) as error:
                if not sent_media:
                    self.logger.warning("live H.264 failed to start node_id=%s, switching to JPEG: %s", node_id, error)
                    return False
                failures += 1
                if failures >= 2:
                    self.logger.warning("live H.264 failed to resume node_id=%s: %s", node_id, error)
                    await send(json.dumps({"type": "live.error", "error": str(error)[:512]}))
                    return True

    async def _send_live_frames(
        self, send: Callable[[str | bytes], Awaitable[None]], node_id: int, max_edge: int, quality: int,
        compression_mode: str, fps: float, display_state: dict[str, tuple[int, int] | None],
        *, session_id: str | None = None, force_codec_meta: str | None = None,
        force_next_frame: asyncio.Event | None = None,
    ) -> None:
        capturer = self._active_raw_capturer()
        previous_thumb = None
        previous_size = None
        width = height = 0
        static_since = None
        last_sent_at = 0.0
        last_frame_sent_at = 0.0
        if force_next_frame is None:
            force_next_frame = asyncio.Event()
        reported_capture_mode: str | None = None
        first_raw_succeeded = False
        failures = 0
        stats_window_started = perf_counter()
        stat_captured = 0
        stat_sent = 0
        stat_skipped = 0
        stat_capture_ms = 0.0
        stat_encode_ms = 0.0
        stat_send_ms = 0.0
        stat_bytes = 0

        async def process_and_send(
            frame_view: np.ndarray,
            frame_pixel_format: int | None,
            frame_order: str,
            frame_capture_mode: str,
            frame_capture_ms: float,
            frame_tick: float,
        ) -> None:
            nonlocal previous_thumb, previous_size, width, height
            nonlocal static_since, last_sent_at, reported_capture_mode
            nonlocal last_frame_sent_at, failures
            nonlocal stats_window_started, stat_captured, stat_sent, stat_skipped
            nonlocal stat_capture_ms, stat_encode_ms, stat_send_ms, stat_bytes

            forced = force_next_frame.is_set() or frame_tick - last_frame_sent_at >= 10.0
            force_next_frame.clear()

            def _prepare_frame() -> tuple[bool, np.ndarray, tuple[int, int], bytes | None, int, int]:
                thumb = compute_motion_thumb(frame_view, channels_order=frame_order)
                source_size = frame_view.shape[:2]
                if not forced and source_size == previous_size and is_frame_static(previous_thumb, thumb):
                    return True, thumb, source_size, None, 0, 0
                if frame_pixel_format is not None:
                    resized = resize_image_to_max_edge(frame_view, max_edge)
                    bgr = raw_view_to_bgr(resized, frame_pixel_format)
                else:
                    bgr = frame_view
                encoded, out_w, out_h = encode_bgr_frame(
                    bgr, compression_mode=compression_mode, quality=quality, max_edge=max_edge,
                )
                return False, thumb, source_size, encoded, out_w, out_h

            t_enc0 = perf_counter()
            is_static, thumb, source_size, data, out_w, out_h = await asyncio.to_thread(_prepare_frame)
            encode_ms = (perf_counter() - t_enc0) * 1000.0
            stat_captured += 1
            stat_capture_ms += frame_capture_ms

            if is_static:
                stat_skipped += 1
                if static_since is None:
                    static_since = frame_tick
                if perf_counter() - last_sent_at >= 2.0:
                    await send(json.dumps({
                        "type": "live.heartbeat", "capture_mode": frame_capture_mode,
                        "width": width, "height": height, "skipped_static": True,
                    }))
                    reported_capture_mode = frame_capture_mode
                    last_sent_at = perf_counter()
            else:
                static_since = None
                width, height = out_w, out_h
                if frame_capture_mode != reported_capture_mode:
                    meta = {"type": "live.meta", "capture_mode": frame_capture_mode}
                    if force_codec_meta is not None:
                        meta["codec"] = force_codec_meta
                    await send(json.dumps(meta))
                    reported_capture_mode = frame_capture_mode
                t_send0 = perf_counter()
                assert data is not None
                await send(data)
                raw_h, raw_w = source_size
                display_state["display"] = (raw_w, raw_h)
                display_state["sent_frame"] = (out_w, out_h)
                failures = 0
                send_ms = (perf_counter() - t_send0) * 1000.0
                previous_thumb, previous_size = thumb, source_size
                last_sent_at = last_frame_sent_at = perf_counter()
                stat_sent += 1
                stat_encode_ms += encode_ms
                stat_send_ms += send_ms
                stat_bytes += len(data)

            now_stats = perf_counter()
            if stat_captured > 0 and now_stats - stats_window_started >= LIVE_STATS_INTERVAL_SECONDS:
                payload_stats = {
                    "type": "live.stats",
                    "capture_ms": round(stat_capture_ms / stat_captured, 1),
                    "encode_ms": round(stat_encode_ms / stat_sent, 1) if stat_sent else 0.0,
                    "send_ms": round(stat_send_ms / stat_sent, 1) if stat_sent else 0.0,
                    "captured": stat_captured,
                    "sent": stat_sent,
                    "skipped_static": stat_skipped,
                    "avg_kb": round((stat_bytes / stat_sent) / 1024.0, 1) if stat_sent else 0.0,
                }
                await send(json.dumps(payload_stats))
                self.logger.info(
                    "live stats node_id=%s mode=%s capture_ms=%.1f encode_ms=%.1f send_ms=%.1f sent=%s/%s skipped=%s avg_kb=%.1f",
                    node_id, frame_capture_mode, payload_stats["capture_ms"], payload_stats["encode_ms"],
                    payload_stats["send_ms"], stat_sent, stat_captured, stat_skipped, payload_stats["avg_kb"],
                )
                stats_window_started = now_stats
                stat_captured = stat_sent = stat_skipped = stat_bytes = 0
                stat_capture_ms = stat_encode_ms = stat_send_ms = 0.0

        in_flight: asyncio.Task[None] | None = None
        try:
            while True:
                tick = perf_counter()
                capture_mode = "raw" if capturer is not None else "fallback_png"
                interval = 1.0 / (min(fps, 2.0) if capturer is None else fps)
                if static_since is not None and tick - static_since >= 1.5:
                    interval = max(interval, 0.5)
                try:
                    t_cap0 = perf_counter()
                    view: np.ndarray | None = None
                    pixel_format: int | None = None
                    order = "bgr"
                    if capturer is not None:
                        try:
                            # First frame allows extra time for cold `adb start-server` bootstrap on Windows.
                            raw_timeout = 12.0 if not first_raw_succeeded else 4.5
                            async with asyncio.timeout(raw_timeout):
                                raw = await capturer.capture_raw(node_id)
                            view, _, _, pixel_format = decode_raw_screencap_view(raw)
                            first_raw_succeeded = True
                            order = "rgb" if pixel_format == 3 else "rgba"
                        except (NotImplementedError, OSError, TimeoutError, ValueError, RuntimeError) as raw_error:
                            self.logger.warning(
                                "live raw capture unavailable node_id=%s, switching to fallback_png: %s",
                                node_id,
                                raw_error,
                            )
                            capturer = None
                            capture_mode = "fallback_png"
                            interval = 1.0 / min(fps, 2.0)
                    if view is None:
                        view = await self._capture_live_fallback(node_id, session_id=session_id)
                        pixel_format = None
                        order = "bgr"
                    capture_ms = (perf_counter() - t_cap0) * 1000.0
                    if in_flight is not None:
                        await in_flight
                        in_flight = None
                    if static_since is not None:
                        await process_and_send(view, pixel_format, order, capture_mode, capture_ms, tick)
                    else:
                        in_flight = asyncio.create_task(
                            process_and_send(view, pixel_format, order, capture_mode, capture_ms, tick)
                        )
                except (CommandExecutionError, OSError, TimeoutError, ValueError, RuntimeError, cv2.error) as error:
                    if in_flight is not None:
                        in_flight.cancel()
                        await asyncio.gather(in_flight, return_exceptions=True)
                        in_flight = None
                    failures += 1
                    static_since = None
                    await send(json.dumps({"type": "live.error", "error": str(error)[:512]}, ensure_ascii=False))
                    if failures >= 5:
                        return
                if static_since is not None and perf_counter() - static_since >= 1.5:
                    interval = max(interval, 0.5)
                await asyncio.sleep(max(0.0, tick + interval - perf_counter()))
        finally:
            if in_flight is not None:
                in_flight.cancel()
                await asyncio.gather(in_flight, return_exceptions=True)

    async def _capture_live_fallback(self, node_id: int, *, session_id: str | None = None) -> np.ndarray:
        suffix = ""
        if session_id:
            clean = "".join(ch for ch in session_id if ch.isalnum())[:6]
            if clean:
                suffix = f"_{clean}"
        screenshot_name, _ = self._resolve_screenshot_target(f"{self.config.core_id}_{node_id}_livestream{suffix}")
        png_bytes = await self._capture_temporary_png(node_id, screenshot_name)
        if png_bytes is None:
            raise ValueError("live screenshot was not moved to temp")
        image = await asyncio.to_thread(cv2.imdecode, np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("live screenshot could not be decoded")
        return image

    async def _capture_temporary_png(
        self, node_id: int, screenshot_name: str, *, status: dict[str, Any] | None = None,
    ) -> bytes | None:
        paths = self.commands.paths

        async def move_and_read() -> bytes | None:
            if not await self.commands.move_shared_screenshot_to_temp(screenshot_name):
                return None
            if status is not None:
                status["moved_to_host"] = True
            png_path = resolve_screenshot_path(paths.temp_folder, screenshot_name)
            return await asyncio.to_thread(png_path.read_bytes)

        try:
            await self.commands.screencap_to_shared_pictures(node_id, screenshot_name)
            read = asyncio.create_task(move_and_read())
            try:
                return await asyncio.shield(read)
            except asyncio.CancelledError:
                try:
                    await read
                except (OSError, ValueError, RuntimeError) as error:
                    self.logger.warning("cancelled preview file operation failed screenshot_name=%s: %s", screenshot_name, error)
                raise
        finally:
            await asyncio.to_thread(self._remove_capture_pngs, paths, screenshot_name)

    async def _enqueue_command(self, command_queue: Any, message: dict[str, Any] | None) -> None:
        operation_key = self._command_operation_key(message) if message is not None else None
        pending = self._pending_commands.get(operation_key) if operation_key is not None else None
        proxy = message is not None and str(message.get("command") or "") in PROXY_COMMANDS
        if pending is not None and pending.proxy != proxy:
            raise IdempotencyConflictError("idempotency key reused with different command or payload")
        if isinstance(command_queue, asyncio.PriorityQueue):
            if message is not None and str(message.get("command") or "") == "capture_live_preview":
                payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
                max_queue_age_ms = max(0, int(payload.get("max_queue_age_ms") or 0))
                if max_queue_age_ms:
                    message = {
                        **message,
                        "payload": {
                            **payload,
                            "_capture_deadline_monotonic": perf_counter() + max_queue_age_ms / 1000,
                        },
                    }
            priority = self._command_priority(message) if message is not None else COMMAND_PRIORITY_LIVE + 1
            command_queue.put_nowait((priority, next(self._command_sequence), message))
        else:
            command_queue.put_nowait(message)
        if operation_key is not None:
            if pending is None:
                self._pending_commands[operation_key] = PendingCommand(proxy, asyncio.Event())
            else:
                pending.count += 1

    @staticmethod
    def _rejected_command_result(message: dict[str, Any], error: str) -> dict[str, Any]:
        raw_request_id = str(message.get("request_id") or "")
        result: dict[str, Any] = {
            "type": "command.result",
            "request_id": raw_request_id if IDEMPOTENCY_KEY_PATTERN.fullmatch(raw_request_id) is not None else "",
            "ok": False,
            "error": error,
        }
        idempotency_key = message.get("idempotency_key")
        if idempotency_key is not None and IDEMPOTENCY_KEY_PATTERN.fullmatch(str(idempotency_key)) is not None:
            result["idempotency_key"] = str(idempotency_key)
        return result

    @classmethod
    def _validate_command_request(cls, message: dict[str, Any]) -> None:
        request_id = str(message.get("request_id") or "")
        if not request_id:
            raise ValueError("request_id is required")
        if IDEMPOTENCY_KEY_PATTERN.fullmatch(request_id) is None:
            raise ValueError("request_id is invalid")
        if message.get("idempotency_key") is None:
            raise ValueError("idempotency key is required")
        cls._command_operation_key(message)
        command = str(message.get("command") or "")
        if not command:
            raise ValueError("command is required")
        if COMMAND_NAME_PATTERN.fullmatch(command) is None:
            raise ValueError("command is invalid")
        if not isinstance(message.get("payload"), dict):
            raise ValueError("command payload must be an object")
        if message.get("deadline_unix_ms") is None:
            raise ValueError("command deadline is required")
        remaining_seconds = cls._deadline_remaining_seconds(message)
        if remaining_seconds is not None and remaining_seconds > (
            MAX_COMMAND_DEADLINE_SECONDS + COMMAND_DEADLINE_CLOCK_SKEW_SECONDS
        ):
            raise ValueError("command deadline exceeds maximum")

    @staticmethod
    def _command_operation_key(message: dict[str, Any]) -> str:
        idempotency_key = message.get("idempotency_key")
        if idempotency_key is not None:
            normalized = str(idempotency_key)
            if IDEMPOTENCY_KEY_PATTERN.fullmatch(normalized) is None:
                raise ValueError("idempotency key is invalid")
            return f"idempotency:{normalized}"
        request_id = str(message.get("request_id") or "")
        if not request_id:
            raise ValueError("request_id is required")
        return f"request:{request_id}"

    def _cancel_command(self, message: dict[str, Any]) -> None:
        try:
            operation_key = self._command_operation_key(message)
        except ValueError as error:
            self.logger.warning("ignored invalid command cancellation error=%s", error)
            return
        pending = self._pending_commands.get(operation_key)
        if pending is not None:
            pending.cancellation.set()

    @staticmethod
    def _command_priority(message: dict[str, Any]) -> int:
        command = str(message.get("command") or "")
        if command == "screenshot_inspect":
            return COMMAND_PRIORITY_INSPECTION
        if command == "capture_live_preview":
            return COMMAND_PRIORITY_LIVE
        return COMMAND_PRIORITY_NORMAL

    async def _command_worker(self, websocket: Any, command_queue: Any) -> None:
        while True:
            queued_item = await command_queue.get()
            message = queued_item[2] if isinstance(queued_item, tuple) and len(queued_item) == 3 else queued_item
            if message is None:
                return
            await self._process_command_message(websocket, message)

    async def _process_command_message(self, websocket: Any, message: dict[str, Any]) -> None:
        request_id = str(message.get("request_id") or "")
        command = str(message.get("command") or "")
        payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
        started_at = self._timestamp()
        started_monotonic = perf_counter()
        success_log = self.logger.debug if command in HIGH_FREQUENCY_SUCCESS_COMMANDS else self.logger.info
        command_status = {
            "request_id": request_id,
            "command": command,
            "started_at": started_at,
            "finished_at": None,
            "ok": None,
            "error": None,
        }
        self.last_command_status = command_status
        success_log(
            "command received request_id=%s command=%s payload=%s",
            request_id,
            command,
            "[proxy operation]" if command in PROXY_COMMANDS or command in PROVISION_COMMANDS
            else _summarize_command_payload(payload),
        )

        operation_key: str | None = None
        fingerprint: str | None = None
        result_message: dict[str, Any]
        execution_error: Exception | None = None
        replayed = False
        dispatched = False

        async def dispatch() -> dict[str, Any]:
            nonlocal dispatched
            dispatched = True
            return await self._handle_command(command, payload)

        try:
            operation_key = self._command_operation_key(message)
            fingerprint = self._command_fingerprint(command, payload)
            cached = self._cached_command_result(message, fingerprint)
            if cached is not None:
                replayed = True
                result_message = {**cached, "request_id": request_id}
                success_log(
                    "command replayed request_id=%s command=%s ok=%s",
                    request_id,
                    command,
                    bool(result_message.get("ok")),
                )
            else:
                success_log("command started request_id=%s command=%s", request_id, command)
                result = await self._run_command_with_contract(message, operation_key, dispatch)
                result_message = {
                    "type": "command.result",
                    "request_id": request_id,
                    "ok": True,
                    "payload": result,
                }
                idempotency_key = message.get("idempotency_key")
                if idempotency_key is not None:
                    result_message["idempotency_key"] = str(idempotency_key)
                self._cache_command_result(message, fingerprint, result_message)
                duration_ms = round((perf_counter() - started_monotonic) * 1000, 2)
                success_log(
                    "command finished request_id=%s command=%s ok=True duration_ms=%s result=%s",
                    request_id,
                    command,
                    duration_ms,
                    _safe_log_value(result),
                )
        except Exception as error:
            execution_error = error
            duration_ms = round((perf_counter() - started_monotonic) * 1000, 2)
            self.logger.error(
                "command failed request_id=%s command=%s duration_ms=%s error=%s",
                request_id,
                command,
                duration_ms,
                error,
                exc_info=True,
            )
            result_message = {
                "type": "command.result",
                "request_id": request_id,
                "ok": False,
                "error": str(error),
            }
            if (
                command == "quit"
                and isinstance(error, CommandExecutionError)
                and error.signed_return_code == -1001
                and "player don't exist" in error.stdout.lower()
            ):
                result_message["error_code"] = "emulator_not_found"
            idempotency_key = message.get("idempotency_key")
            if idempotency_key is not None:
                result_message["idempotency_key"] = str(idempotency_key)
            if (
                fingerprint is not None
                and not isinstance(error, IdempotencyConflictError)
                and (dispatched or not isinstance(error, (CommandCancelledError, CommandDeadlineExceededError)))
            ):
                self._cache_command_result(message, fingerprint, result_message)
        finally:
            if operation_key is not None and (pending := self._pending_commands.get(operation_key)) is not None:
                pending.count -= 1
                if pending.count == 0:
                    del self._pending_commands[operation_key]

        command_status.update({
            "finished_at": self._timestamp(),
            "ok": bool(result_message.get("ok")),
            "error": None if result_message.get("ok") else str(result_message.get("error") or "command failed"),
        })
        result_payload = result_message.get("payload")
        if (
            isinstance(result_payload, dict)
            and isinstance(result_payload.get("cpu_affinity"), dict)
            and "cpu_affinity" not in command_status
        ):
            command_status["cpu_affinity"] = dict(result_payload["cpu_affinity"])
        try:
            await self._send_json(websocket, result_message)
        except Exception as send_error:
            error = CommandResultSendError(f"command.result send failed: {send_error}")
            command_status.update({
                "finished_at": self._timestamp(),
                "ok": False,
                "error": str(error),
            })
            self.logger.error(
                "command result send failed request_id=%s command=%s error=%s",
                request_id,
                command,
                error,
                exc_info=True,
            )
            raise error from send_error

        if result_message.get("ok"):
            success_log("command.result sent request_id=%s command=%s ok=True", request_id, command)
        else:
            self.logger.warning(
                "command.result sent request_id=%s command=%s ok=False error=%s replayed=%s",
                request_id,
                command,
                execution_error or result_message.get("error"),
                replayed,
            )

    async def _run_command_with_contract(
        self,
        message: dict[str, Any],
        operation_key: str,
        dispatch: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        pending = self._pending_commands.get(operation_key)
        cancellation = pending.cancellation if pending is not None else asyncio.Event()
        if cancellation.is_set():
            raise CommandCancelledError("command cancelled by backend")
        remaining_seconds = self._deadline_remaining_seconds(message)
        if remaining_seconds is not None and remaining_seconds <= 0:
            raise CommandDeadlineExceededError("command deadline exceeded")

        async def execute() -> dict[str, Any]:
            if cancellation.is_set():
                raise CommandCancelledError("command cancelled by backend")
            remaining = self._deadline_remaining_seconds(message)
            if remaining is not None and remaining <= 0:
                raise CommandDeadlineExceededError("command deadline exceeded")
            return await dispatch()

        execution_task = asyncio.create_task(execute())
        cancellation_task = asyncio.create_task(cancellation.wait())
        try:
            done, _ = await asyncio.wait(
                {execution_task, cancellation_task},
                timeout=remaining_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if execution_task in done:
                return await execution_task
            if cancellation_task in done:
                raise CommandCancelledError("command cancelled by backend")
            raise CommandDeadlineExceededError("command deadline exceeded")
        finally:
            cancellation_task.cancel()
            if not execution_task.done():
                execution_task.cancel()
            await asyncio.gather(execution_task, cancellation_task, return_exceptions=True)

    @staticmethod
    def _deadline_remaining_seconds(message: dict[str, Any]) -> float | None:
        raw_deadline = message.get("deadline_unix_ms")
        if raw_deadline is None:
            return None
        if isinstance(raw_deadline, bool):
            raise ValueError("command deadline is invalid")
        try:
            deadline_unix_ms = int(raw_deadline)
        except (TypeError, ValueError) as error:
            raise ValueError("command deadline is invalid") from error
        return (deadline_unix_ms / 1000) - unix_time()

    @staticmethod
    def _command_fingerprint(command: str, payload: dict[str, Any]) -> str:
        public_payload = {
            str(key): value
            for key, value in payload.items()
            if str(key) != "_capture_deadline_monotonic"
        }
        encoded = json.dumps(
            {"command": command, "payload": public_payload},
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _cached_command_result(self, message: dict[str, Any], fingerprint: str) -> dict[str, Any] | None:
        idempotency_key = message.get("idempotency_key")
        if idempotency_key is None:
            return None
        normalized = str(idempotency_key)
        cached = self._idempotency_results.get(normalized)
        if cached is None:
            return None
        cached_fingerprint, result = cached
        if cached_fingerprint != fingerprint:
            raise IdempotencyConflictError("idempotency key reused with different command or payload")
        self._idempotency_results.move_to_end(normalized)
        return dict(result)

    def _cache_command_result(
        self,
        message: dict[str, Any],
        fingerprint: str,
        result_message: dict[str, Any],
    ) -> None:
        idempotency_key = message.get("idempotency_key")
        if idempotency_key is None:
            return
        normalized = str(idempotency_key)
        result_template = {
            key: value
            for key, value in result_message.items()
            if key != "request_id"
        }
        self._idempotency_results[normalized] = (fingerprint, result_template)
        self._idempotency_results.move_to_end(normalized)
        while len(self._idempotency_results) > IDEMPOTENCY_RESULT_CACHE_LIMIT:
            self._idempotency_results.popitem(last=False)

    async def _heartbeat_loop(self, websocket: Any) -> None:
        while True:
            try:
                await self._send_heartbeat(websocket)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.logger.warning("heartbeat send failed error=%s", error, exc_info=True)
                raise
            await asyncio.sleep(30)

    async def _proxy_status_loop(self, websocket: Any, bridge: ProxyBridge) -> None:
        while True:
            bridge.updated.clear()
            await self._send_json(websocket, {"type": "core.proxy.status", "payload": await bridge.status()})
            try:
                await asyncio.wait_for(bridge.updated.wait(), timeout=5)
            except TimeoutError:
                continue

    async def _send_heartbeat(self, websocket: Any) -> None:
        await self._send_json(websocket, {
            "type": "core.heartbeat",
            "payload": {
                "core_id": self.config.core_id,
                "timestamp": self._timestamp(),
                "config_applied": self.config_applied,
                "config_updated_at": self.config_updated_at,
                "last_config_error": self.last_config_error,
                "last_command": self.last_command_status,
                "last_cpu_affinity": self.last_cpu_affinity_status,
                "last_screenshot": self.last_screenshot_status,
                "last_preview": self.last_preview_status,
                "test_mode": self.test_mode,
            },
        })
        self.logger.debug("heartbeat sent")

    def _capabilities(self) -> dict[str, Any]:
        if self.test_mode:
            return {
                "test_mode": True,
                "read_only_commands": list(READ_ONLY_TEST_COMMANDS),
                "skipped_commands": sorted(SKIPPED_TEST_COMMANDS),
            }
        return {
            **({"proxy_gateway": True, "ss_provision_v1": True} if self.proxy_bridge is not None else {}),
            "preview_upload": "http",
            "local_detection": True,
            "live_stream": "ws",
            "live_input": True,
            "live_stream_codecs": ["h264", "jpeg"] if (
                self.raw_live_capturer is not None and self._active_h264_capturer() is not None
            ) else ["jpeg"],
        }

    async def _send_json(self, websocket: Any, message: dict[str, Any]) -> None:
        lock = self._send_lock
        data = json.dumps(message, ensure_ascii=False)
        if lock is None:
            await websocket.send(data)
            return
        async with lock:
            await websocket.send(data)

    async def _apply_config_message(self, websocket: Any, message: dict[str, Any]) -> None:
        applied = self._handle_config_message(message)
        if applied is None:
            return
        if applied:
            await self._send_json(websocket, {
                "type": "core.config.applied",
                "payload": {
                    "core_id": self.config.core_id,
                    "config_updated_at": self.config_updated_at,
                },
            })
        else:
            await self._send_json(websocket, {
                "type": "core.config.error",
                "error": self.last_config_error or "core config apply failed",
            })

    def _handle_config_message(self, message: dict[str, Any]) -> bool | None:
        payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
        if isinstance(payload.get("config"), dict):
            payload = payload["config"]
        if (
            "paths" not in payload
            and "global_settings" not in payload
            and "cpu_affinity_enabled" not in payload
            and "auto_restart" not in payload
        ):
            return None
        try:
            self.logger.info(
                "core config apply started has_paths=%s has_global_settings=%s "
                "has_cpu_affinity_enabled=%s has_auto_restart=%s test_mode=%s",
                "paths" in payload,
                "global_settings" in payload,
                "cpu_affinity_enabled" in payload,
                "auto_restart" in payload,
                self.test_mode,
            )
            next_raw = core_agent_config_to_raw(self.config)
            for key in ("paths", "global_settings", "cpu_affinity_enabled", "auto_restart"):
                if key in payload:
                    next_raw[key] = payload[key]
            next_config = parse_core_agent_config(next_raw)
            if not self.test_mode:
                self._persist_config_cache(next_config)
            else:
                self.logger.info("test-mode config update applied in memory only")
            self.config = next_config
            self.commands.paths = next_config.paths
            self.commands.global_settings = next_config.global_settings
            if not next_config.cpu_affinity_enabled:
                self._cancel_all_cpu_affinity_tasks()
            self.config_applied = True
            self.config_updated_at = self._timestamp()
            self.last_config_error = None
            self.logger.info("core config applied config_updated_at=%s", self.config_updated_at)
            return True
        except Exception as error:
            self.config_applied = False
            self.last_config_error = str(error)
            self.logger.error("core config update failed error=%s", error, exc_info=True)
            return False

    def _persist_config_cache(
        self,
        next_config: CoreAgentConfig,
    ) -> None:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("core agent configuration root must be an object")
            parse_core_agent_config(raw)
        except Exception as error:
            primary_error = summarize_config_error(error)
            corrupt_warning = preserve_corrupt_primary(self.config_path)
            self.logger.warning(
                "core config cache rebuilt from memory error_type=%s error_summary=%s corrupt_backup_warning=%s",
                primary_error.error_type,
                primary_error.summary,
                corrupt_warning.as_dict() if corrupt_warning else None,
            )
            raw = core_agent_config_to_raw(next_config)
        next_raw = core_agent_config_to_raw(next_config)
        for key in ("paths", "global_settings", "cpu_affinity_enabled", "auto_restart"):
            raw[key] = next_raw[key]
        parse_core_agent_config(raw)
        write_json_with_last_good(raw, self.config_path)

    def _status(self, message: str) -> None:
        if message == "核心已退出":
            if self._exit_status_printed:
                return
            self._exit_status_printed = True
        print(message, file=self.status_stream, flush=True)

    def _resolve_screenshot_target(self, value: object) -> tuple[str, Path]:
        screenshot_name = validate_screenshot_name(value)
        resolve_screenshot_path(self.commands.paths.temp_screenshots, screenshot_name)
        return screenshot_name, resolve_screenshot_path(self.commands.paths.temp_folder, screenshot_name)

    def _resolve_existing_screenshot(self, value: object) -> tuple[str, Path]:
        screenshot_name = validate_screenshot_name(value)
        return screenshot_name, resolve_screenshot_path(self.commands.paths.temp_folder, screenshot_name)

    def _prepare_screenshot_payload(
        self,
        command: str,
        payload: dict[str, Any],
        node_id: int,
    ) -> dict[str, Any]:
        if command not in {
            "screenshot",
            "screenshot_inspect",
            "capture_preview",
            "capture_live_preview",
            "publish_screenshot_preview",
        }:
            return payload
        normalized = dict(payload)
        if command in {"capture_preview", "capture_live_preview"} and normalized.get("screenshot_name") is None:
            screenshot_kind = "live" if command == "capture_live_preview" else "preview"
            capture_id = str(normalized.get("capture_id") or "")
            if command == "capture_live_preview" and not capture_id:
                raise ValueError("live preview capture id is required")
            suffix = f"live_{capture_id[:12]}" if capture_id else screenshot_kind
            normalized["screenshot_name"] = f"{self.config.core_id}_{node_id}_{suffix}"
        resolver = (
            self._resolve_existing_screenshot
            if command == "publish_screenshot_preview"
            else self._resolve_screenshot_target
        )
        screenshot_name, _ = resolver(normalized.get("screenshot_name"))
        normalized["screenshot_name"] = screenshot_name
        if command == "screenshot_inspect" and normalized.get("previous_screenshot_name") is not None:
            previous_name, _ = self._resolve_existing_screenshot(normalized["previous_screenshot_name"])
            normalized["previous_screenshot_name"] = previous_name
        return normalized

    def _cancel_cpu_affinity_task(self, node_id: int) -> None:
        task = self._cpu_affinity_tasks.pop(int(node_id), None)
        if task is not None and not task.done():
            task.cancel()

    def _cancel_all_cpu_affinity_tasks(self) -> None:
        tasks = list(self._cpu_affinity_tasks.values())
        self._cpu_affinity_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()

    async def _stop_cpu_affinity_tasks(self) -> None:
        tasks = list(self._cpu_affinity_tasks.values())
        self._cpu_affinity_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule_cpu_affinity(
        self,
        node_id: int,
        command: str,
        *,
        previous_pid: int | None = None,
    ) -> dict[str, Any]:
        node_key = int(node_id)
        self._cancel_cpu_affinity_task(node_key)
        if not self.config.cpu_affinity_enabled:
            return CPUAffinityController.disabled_result(node_key)
        target_command_status = (
            self.last_command_status
            if isinstance(self.last_command_status, dict)
            and self.last_command_status.get("command") == command
            else None
        )
        scheduled = CPUAffinityController.scheduled_result(node_key)

        async def run_affinity() -> dict[str, Any]:
            current = asyncio.current_task()
            try:
                result = await self._apply_cpu_affinity(
                    node_key,
                    command,
                    previous_pid=previous_pid,
                )
                if current is None or self._cpu_affinity_tasks.get(node_key) is current:
                    self.last_cpu_affinity_status = {
                        **result,
                        "command": command,
                        "timestamp": self._timestamp(),
                    }
                    if target_command_status is not None and target_command_status is self.last_command_status:
                        target_command_status["cpu_affinity"] = dict(result)
                return result
            except asyncio.CancelledError:
                self.logger.debug(
                    "cpu affinity background task cancelled command=%s node_id=%s",
                    command,
                    node_key,
                )
                raise
            finally:
                if current is not None and self._cpu_affinity_tasks.get(node_key) is current:
                    self._cpu_affinity_tasks.pop(node_key, None)

        self._cpu_affinity_tasks[node_key] = asyncio.create_task(run_affinity())
        self.logger.info(
            "cpu affinity scheduled in background command=%s node_id=%s previous_pid=%s",
            command,
            node_key,
            previous_pid,
        )
        return scheduled

    async def _apply_cpu_affinity(
        self,
        node_id: int,
        command: str,
        *,
        previous_pid: int | None = None,
    ) -> dict[str, Any]:
        if not self.config.cpu_affinity_enabled:
            return CPUAffinityController.disabled_result(node_id)
        try:
            result = await self.cpu_affinity.apply_after_start(
                node_id,
                self.commands.paths.ldconsole,
                previous_pid=previous_pid,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.error(
                "cpu affinity unexpected failure command=%s node_id=%s error_type=%s",
                command,
                node_id,
                type(error).__name__,
                exc_info=True,
            )
            result = {
                "status": "warning",
                "node_id": node_id,
                "pid": None,
                "cpu_index": None,
                "mask": None,
                "logical_processor_count": None,
                "available_processor_count": None,
                "warning_code": "unexpected_error",
                "message": f"CPU affinity failed with {type(error).__name__}",
            }

        if result.get("status") == "warning":
            self.logger.warning(
                "cpu affinity warning command=%s node_id=%s pid=%s warning_code=%s message=%s",
                command,
                node_id,
                result.get("pid"),
                result.get("warning_code"),
                _safe_log_value(result.get("message")),
            )
        else:
            self.logger.info(
                "cpu affinity finished command=%s node_id=%s status=%s pid=%s cpu_index=%s mask=%s",
                command,
                node_id,
                result.get("status"),
                result.get("pid"),
                result.get("cpu_index"),
                result.get("mask"),
            )
        return result

    async def _handle_command(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.test_mode:
            return await self._handle_test_command(command, payload)
        if command in PROVISION_COMMANDS:
            if self.proxy_bridge is None:
                return {"ok": False, "error": "Shadowsocks provisioning is unsupported"}
            provision = ShadowsocksProvision(self.commands, self.proxy_bridge, coordinator=self._adb_coordinator)
            if command == "ss_provision_preflight":
                return await provision.preflight()
            if command == "ss_provision_recover":
                return await provision.recover()
            return await provision.provision(payload)
        if command in PROXY_COMMANDS:
            if self.proxy_bridge is None:
                return {"ok": False, "error": "proxy gateway is unsupported", "error_code": "gateway_unavailable"}
            return await self.proxy_bridge.command(command, payload)
        node_id = int(payload.get("node_id", 0) or 0)
        payload = self._prepare_screenshot_payload(command, payload, node_id)
        if command in {"launch", "quit", "reboot"}:
            self._inspect_frame_cache.pop(node_id, None)
            self._clear_adb_serial_caches(node_id)
            self._cancel_cpu_affinity_task(node_id)
        elif command == "quitall":
            self._inspect_frame_cache.clear()
            self._clear_adb_serial_caches()
            self._cancel_all_cpu_affinity_tasks()
        if command == "globalsetting":
            self.logger.info("executing command globalsetting")
            return {"output": await self.commands.globalsetting()}
        if command == "launch":
            self.logger.info("executing command launch node_id=%s", node_id)
            output = await self.commands.launch(node_id)
            return {
                "output": output,
                "cpu_affinity": self._schedule_cpu_affinity(node_id, command),
            }
        if command == "quit":
            self.logger.info("executing command quit node_id=%s", node_id)
            return {"output": await self.commands.quit(node_id)}
        if command == "quitall":
            self.logger.info("executing command quitall")
            return {"output": await self.commands.quitall()}
        if command == "reboot":
            self.logger.info("executing command reboot node_id=%s", node_id)
            previous_pid: int | None = None
            if self.config.cpu_affinity_enabled:
                try:
                    previous_pid = await self.cpu_affinity.current_vbox_pid(
                        node_id,
                        self.commands.paths.ldconsole,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.logger.warning(
                        "cpu affinity pre-reboot PID lookup failed node_id=%s error_type=%s",
                        node_id,
                        type(error).__name__,
                    )
            output = await self.commands.reboot(node_id)
            return {
                "output": output,
                "cpu_affinity": self._schedule_cpu_affinity(
                    node_id,
                    command,
                    previous_pid=previous_pid,
                ),
            }
        if command == "sort_window":
            self.logger.info("executing command sort_window")
            return {"output": await self.commands.sort_window()}
        if command == "tap":
            self.logger.info("executing command tap node_id=%s x=%s y=%s", node_id, payload.get("x"), payload.get("y"))
            return {"output": await self.commands.tap(node_id, int(payload["x"]), int(payload["y"]))}
        if command == "start_app":
            self.logger.info("executing command start_app node_id=%s package=%s", node_id, payload.get("package_name"))
            return {
                "output": await self.commands.start_app(
                    node_id,
                    str(payload["package_name"]),
                    str(payload["activity"]) if payload.get("activity") else None,
                )
            }
        if command == "screenshot":
            screenshot_name = str(payload["screenshot_name"])
            self.logger.info("screenshot request received node_id=%s screenshot_name=%s", node_id, screenshot_name)
            try:
                output = await self.commands.screencap_to_shared_pictures(node_id, screenshot_name)
                self.logger.info("screenshot command finished node_id=%s screenshot_name=%s output=%s", node_id, screenshot_name, _safe_log_value(output))
                moved = await self.commands.move_shared_screenshot_to_temp(screenshot_name)
            except Exception as error:
                self._record_screenshot_status(command, node_id, screenshot_name, False, 0, str(error))
                self.logger.error(
                    "screenshot failed node_id=%s screenshot_name=%s error=%s",
                    node_id,
                    screenshot_name,
                    error,
                    exc_info=True,
                )
                raise
            result = {"output": output, "moved_to_host": moved, "screenshot_name": screenshot_name}
            self._record_screenshot_status(command, node_id, screenshot_name, bool(moved), 0, None)
            log_method = self.logger.info if moved else self.logger.warning
            log_method("screenshot moved node_id=%s screenshot_name=%s moved_to_host=%s", node_id, screenshot_name, bool(moved))
            return result
        if command == "screenshot_inspect":
            screenshot_name = str(payload["screenshot_name"])
            self.logger.info(
                "screenshot_inspect request received node_id=%s screenshot_name=%s previous_screenshot_name=%s",
                node_id,
                screenshot_name,
                payload.get("previous_screenshot_name"),
            )
            try:
                result = await self._screenshot_inspect(node_id, payload)
            except Exception as error:
                self._record_screenshot_status(command, node_id, screenshot_name, False, 0, str(error))
                self.logger.error(
                    "screenshot_inspect failed node_id=%s screenshot_name=%s error=%s",
                    node_id,
                    screenshot_name,
                    error,
                    exc_info=True,
                )
                raise
            actions = result.get("actions") if isinstance(result.get("actions"), list) else []
            self._record_screenshot_status(
                command,
                node_id,
                str(result.get("screenshot_name") or screenshot_name),
                bool(result.get("moved_to_host") or result.get("moved")),
                len(actions),
                None,
            )
            self.logger.info(
                "screenshot_inspect finished node_id=%s screenshot_name=%s moved_to_host=%s actions_count=%s",
                node_id,
                result.get("screenshot_name") or screenshot_name,
                bool(result.get("moved_to_host") or result.get("moved")),
                len(actions),
            )
            return result
        if command in {"capture_preview", "capture_live_preview"}:
            capture_id = str(payload.get("capture_id") or "") if command == "capture_live_preview" else None
            live_session_id = (str(payload.get("session_id") or "") or None) if command == "capture_live_preview" else None
            if command == "capture_live_preview" and not capture_id:
                raise ValueError("live preview capture id is required")
            self.logger.debug("%s request received node_id=%s payload=%s", command, node_id, _summarize_command_payload(payload))
            try:
                result = await self._capture_preview(
                    node_id,
                    payload,
                    capture_id=capture_id,
                    live_session_id=live_session_id,
                )
            except Exception as error:
                status = getattr(error, "status", {})
                self.last_preview_status = {
                    **(status if isinstance(status, dict) else {}),
                    "uploaded": False,
                    "node_id": node_id,
                    "timestamp": self._timestamp(),
                    "error": str(error),
                }
                self.logger.error("%s command failed node_id=%s error=%s", command, node_id, error, exc_info=True)
                raise
            else:
                self.last_preview_status = {
                    **result,
                    "node_id": node_id,
                    "timestamp": self._timestamp(),
                    "error": None,
                }
                log_method = self.logger.debug if result.get("uploaded") else self.logger.warning
                log_method("%s command finished node_id=%s status=%s", command, node_id, _safe_log_value(result))
                return result
        if command == "publish_screenshot_preview":
            self.logger.debug("publish preview request received node_id=%s payload=%s", node_id, _summarize_command_payload(payload))
            try:
                result = await self._publish_screenshot_preview(node_id, payload)
            except Exception as error:
                status = getattr(error, "status", {})
                self.last_preview_status = {
                    **(status if isinstance(status, dict) else {}),
                    "uploaded": False,
                    "node_id": node_id,
                    "timestamp": self._timestamp(),
                    "error": str(error),
                }
                self.logger.error("publish preview command failed node_id=%s error=%s", node_id, error, exc_info=True)
                raise
            self.last_preview_status = {
                **result,
                "node_id": node_id,
                "timestamp": self._timestamp(),
                "error": None,
            }
            log_method = self.logger.debug if result.get("uploaded") else self.logger.warning
            log_method("publish preview command finished node_id=%s status=%s", node_id, _safe_log_value(result))
            return result
        if command == "adb_restart":
            self.logger.info("executing command adb_restart")
            try:
                await self.commands.adb_restart()
            finally:
                self._clear_adb_serial_caches(reset_server_cooldown=True)
            return {"ok": True}
        if command == "get_running_list":
            self.logger.info("executing read-only command get_running_list")
            running = await self.commands.get_running_list()
            if isinstance(running, list) and all(type(node_id) is int and node_id >= 0 for node_id in running):
                self._online_node_count = len(running)
                self._trim_inspect_frame_cache()
            return {"running": running}
        if command == "delete_all_temp_files":
            self.logger.info("executing command delete_all_temp_files")
            await self.commands.delete_all_temp_files()
            self._inspect_frame_cache.clear()
            return {"ok": True}
        if command == "delete_number_temp_files":
            self.logger.info("executing command delete_number_temp_files target_number=%s", payload.get("target_number"))
            await self.commands.delete_number_temp_files(str(payload["target_number"]))
            self._inspect_frame_cache.pop(int(payload["target_number"]), None)
            return {"ok": True}
        raise ValueError(f"unknown command: {command}")

    async def _handle_test_command(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        if command == "diagnostic_ping":
            self.logger.info("test-mode diagnostic_ping received")
            return {
                "core_id": self.config.core_id,
                "timestamp": self._timestamp(),
                "test_mode": True,
                "executed": False,
                "skipped_execution": False,
            }
        if command == "get_running_list":
            self.logger.info("test-mode executing read-only command get_running_list")
            return {
                "running": await self.commands.get_running_list(),
                "test_mode": True,
                "executed": True,
                "read_only": True,
                "skipped_execution": False,
            }
        if command in SKIPPED_TEST_COMMANDS:
            self.logger.info("test-mode skipped command command=%s payload=%s", command,
                             "[proxy operation]" if command in PROXY_COMMANDS or command in PROVISION_COMMANDS
                             else _summarize_command_payload(payload))
            return {
                "command": command,
                "payload": {} if command in PROVISION_COMMANDS else payload,
                "test_mode": True,
                "executed": False,
                "skipped_execution": True,
                "reason": "core agent is running in test mode",
            }
        raise ValueError(f"unknown command: {command}")

    async def _try_capture_raw(
        self, node_id: int, timeout: float, convert: Callable[[bytes], T],
    ) -> T | None:
        capturer = self._active_raw_capturer()
        if capturer is None:
            return None
        try:
            async with asyncio.timeout(timeout):
                raw = await capturer.capture_raw(node_id)
                return await asyncio.to_thread(convert, raw)
        except (OSError, ValueError, RuntimeError, cv2.error) as error:
            clear = getattr(capturer, "clear_serial_cache", None)
            if callable(clear):
                clear(node_id)
            self.logger.warning("raw screenshot failed; using shared PNG node_id=%s error=%s", node_id, error)
            return None

    async def _screenshot_inspect(self, node_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        screenshot_name, _ = self._resolve_screenshot_target(payload["screenshot_name"])
        previous_name = payload.get("previous_screenshot_name")
        if previous_name is not None:
            previous_name, _ = self._resolve_existing_screenshot(previous_name)

        def decode_frame(raw: bytes) -> tuple[np.ndarray, int]:
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            return raw_view_to_bgr(view, pixel_format), len(raw)

        frame = await self._try_capture_raw(node_id, 8.0, decode_frame)
        if frame is not None:
            now_image, now_size = frame
            capture_mode, output, moved = "raw", None, True
        else:
            now_image, now_size = None, 0
            capture_mode = "fallback_png"
            output = await self.commands.screencap_to_shared_pictures(node_id, screenshot_name)
            self.logger.info("screenshot_inspect capture finished node_id=%s screenshot_name=%s output=%s", node_id, screenshot_name, _safe_log_value(output))
            moved = await self.commands.move_shared_screenshot_to_temp(screenshot_name)
        captured_at = self._timestamp() if moved else None
        log_method = self.logger.info if moved else self.logger.warning
        log_method("screenshot_inspect moved node_id=%s screenshot_name=%s moved_to_host=%s", node_id, screenshot_name, bool(moved))
        result: dict[str, Any] = {
            "output": output,
            "moved_to_host": moved,
            "screenshot_name": screenshot_name,
            "captured_at": captured_at,
            "capture_mode": capture_mode,
            "actions": [],
            "inspection": {
                "status": "skipped",
                "actions": [],
                "matches": [],
                "matched_rule_id": None,
                "matched_action": None,
                "skipped_reason": None,
                "details": {"capture_mode": capture_mode},
            },
        }
        try:
            if not moved or not previous_name:
                reason = "not_moved" if not moved else "missing_previous_screenshot"
                result["inspection"]["skipped_reason"] = reason
                self.logger.info(
                    "screenshot_inspect skipped node_id=%s screenshot_name=%s reason=%s", node_id, screenshot_name, reason,
                )
                return result
            previous_frame = self._inspect_frame_cache.get(node_id)
            previous_is_raw = previous_frame is not None and previous_frame[0] == previous_name
            if previous_is_raw:
                _, before, previous_size, _ = previous_frame
                previous_exists = True
            else:
                _, previous_path = self._resolve_existing_screenshot(previous_name)
                previous_exists = previous_path.exists()
                previous_size = previous_path.stat().st_size if previous_exists else 0
                before = (lambda: read_screenshot_image(str(previous_path))) if previous_exists else None
            if now_image is None:
                _, now_path = self._resolve_existing_screenshot(screenshot_name)
                now_exists = now_path.exists()
                now_size = now_path.stat().st_size if now_exists else 0
                now = lambda: read_screenshot_image(str(now_path))
            else:
                now_exists = True
                now = now_image
            min_bytes = int(payload.get("min_screenshot_bytes") or 0)
            details = result["inspection"]["details"]
            details.update(
                previous_exists=previous_exists, now_exists=now_exists, previous_size=previous_size,
                now_size=now_size, min_screenshot_bytes=min_bytes,
            )
            valid_sizes = (
                now_exists and (now_image is not None or now_size > min_bytes)
                and (not previous_exists or previous_is_raw or previous_size > min_bytes)
            )
            if not valid_sizes or (not previous_exists and payload.get("detection") is None):
                result["inspection"]["skipped_reason"] = "invalid_screenshot"
                self.logger.warning(
                    "screenshot_inspect invalid screenshot node_id=%s screenshot_name=%s previous_name=%s details=%s",
                    node_id, screenshot_name, previous_name, details,
                )
                return result
            hash_list = payload.get("hash_list") if isinstance(payload.get("hash_list"), dict) else {}
            hash_list = {str(key): str(value) for key, value in hash_list.items()}
            click_targets = payload.get("click_targets") if isinstance(payload.get("click_targets"), dict) else {}
            detection = parse_screenshot_detection(
                payload.get("detection"),
                hash_list=hash_list,
                click_targets={str(key): tuple(value) for key, value in click_targets.items()},
            )
            if not previous_exists and not any(
                rule.enabled and all(c.type == "hash_match" and c.image != "before" for c in rule.conditions)
                for rule in detection.rules
            ):
                result["inspection"]["skipped_reason"] = "invalid_screenshot"
                self.logger.warning("screenshot_inspect missing baseline node_id=%s previous_name=%s", node_id, previous_name)
                return result
            inspection = await asyncio.to_thread(
                inspect_screenshot_images_detailed, before, now, detection, hash_list, click_targets,
            )
            result["inspection"] = {**inspection, "details": details}
            result["actions"] = inspection["actions"]
            self.logger.info(
                "screenshot_inspect actions evaluated node_id=%s screenshot_name=%s status=%s matched_rule=%s matched_action=%s actions_count=%s",
                node_id, screenshot_name, inspection["status"], inspection["matched_rule_id"],
                inspection["matched_action"], len(result["actions"]),
            )
            return result
        finally:
            if captured_at is not None:
                if now_image is None:
                    self._inspect_frame_cache.pop(node_id, None)
                else:
                    self._inspect_frame_cache[node_id] = (screenshot_name, now_image, now_size, captured_at)
                    self._inspect_frame_cache.move_to_end(node_id)
                    self._trim_inspect_frame_cache()

    def _trim_inspect_frame_cache(self) -> None:
        limit = min(INSPECT_FRAME_CACHE_MAX_LIMIT, max(INSPECT_FRAME_CACHE_MIN_LIMIT, self._online_node_count))
        while len(self._inspect_frame_cache) > limit:
            self._inspect_frame_cache.popitem(last=False)

    def _record_screenshot_status(
        self,
        command: str,
        node_id: int,
        screenshot_name: str,
        moved_to_host: bool,
        actions_count: int,
        error: str | None,
    ) -> None:
        self.last_screenshot_status = {
            "command": command,
            "node_id": node_id,
            "screenshot_name": screenshot_name,
            "moved_to_host": moved_to_host,
            "actions_count": actions_count,
            "timestamp": self._timestamp(),
            "error": error,
        }

    async def _capture_preview(
        self,
        node_id: int,
        payload: dict[str, Any],
        *,
        capture_id: str | None = None,
        live_session_id: str | None = None,
    ) -> dict[str, Any]:
        quality = max(1, min(100, int(payload.get("quality") or 80)))
        max_edge = max(0, int(payload.get("max_edge") or 0))
        compression_mode = str(payload.get("compression_mode") or "core").strip().lower()
        if compression_mode not in {"core", "backend"}:
            compression_mode = "core"
        screenshot_kind = "live" if capture_id else "preview"
        screenshot_name_value = payload.get("screenshot_name")
        if screenshot_name_value is None:
            screenshot_name_value = f"{self.config.core_id}_{node_id}_{screenshot_kind}"
        screenshot_name, _ = self._resolve_screenshot_target(screenshot_name_value)
        capture_deadline = float(payload.get("_capture_deadline_monotonic") or 0)
        remaining = capture_deadline - perf_counter() if capture_id and capture_deadline else None
        if remaining is not None and remaining <= 0:
            return {
                "uploaded": False,
                "expired": True,
                "moved_to_host": False,
                "encoded": False,
                "compression_mode": compression_mode,
                "screenshot_name": screenshot_name,
                "error": "preview capture expired before execution",
            }
        self.logger.debug(
            "preview capture started node_id=%s screenshot_name=%s quality=%s max_edge=%s compression_mode=%s live=%s",
            node_id,
            screenshot_name,
            quality,
            max_edge,
            compression_mode,
            bool(capture_id),
        )
        status = {
            "uploaded": False,
            "moved_to_host": False,
            "compression_mode": compression_mode,
            "screenshot_name": screenshot_name,
            "capture_mode": "fallback_png",
        }
        encoded = compression_mode == "core"

        def encode_raw(raw: bytes) -> bytes:
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            if encoded:
                view = resize_image_to_max_edge(view, max_edge)
            bgr = raw_view_to_bgr(view, pixel_format)
            return encode_bgr_frame(bgr, compression_mode=compression_mode, quality=quality, max_edge=0)[0]

        image_bytes = None
        if remaining is None or remaining >= 2.5:
            raw_timeout = 8.0 if remaining is None else min(3.0, remaining * 0.5)
            image_bytes = await self._try_capture_raw(node_id, raw_timeout, encode_raw)

        if image_bytes is not None:
            status.update(moved_to_host=True, capture_mode="raw")
        else:
            try:
                png_bytes = await self._capture_temporary_png(node_id, screenshot_name, status=status)
            except OSError as error:
                if not status["moved_to_host"]:
                    raise
                return {**status, "encoded": False, "error": str(error)}

            if png_bytes is None:
                return {**status, "error": "screenshot was not moved from shared pictures to temp"}
            image_bytes = png_bytes
            if encoded:
                try:
                    image_bytes = await asyncio.to_thread(self._encode_preview_jpeg, png_bytes, quality, max_edge)
                except ValueError as error:
                    return {**status, "encoded": False, "error": str(error)}
        if encoded:
            self.logger.debug("preview jpg encoded node_id=%s screenshot_name=%s quality=%s bytes=%s", node_id, screenshot_name, quality, len(image_bytes))
        content_type = "image/jpeg" if encoded else "image/png"
        status.update(encoded=encoded, quality=quality, max_edge=max_edge, uploaded_format=content_type)
        try:
            self.logger.debug(
                "preview upload starting node_id=%s screenshot_name=%s bytes=%s content_type=%s",
                node_id,
                screenshot_name,
                len(image_bytes),
                content_type,
            )
            if capture_id:
                await asyncio.to_thread(
                    self._upload_live_preview,
                    node_id,
                    image_bytes,
                    capture_id,
                    live_session_id,
                    content_type,
                )
            elif encoded:
                await asyncio.to_thread(self._upload_preview, node_id, image_bytes)
            else:
                await asyncio.to_thread(self._upload_preview, node_id, image_bytes, content_type)
        except Exception as error:
            self.logger.error("preview upload failed node_id=%s screenshot_name=%s error=%s", node_id, screenshot_name, error, exc_info=True)
            raise PreviewCommandError(str(error), {**status, "error": str(error)}) from error
        self.logger.debug("preview upload succeeded node_id=%s screenshot_name=%s", node_id, screenshot_name)
        return {**status, "uploaded": True}

    def _remove_capture_pngs(self, paths: EmulatorPaths, screenshot_name: str) -> None:
        for directory in (paths.temp_screenshots, paths.temp_folder):
            try:
                path = resolve_screenshot_path(directory, screenshot_name)
                if path == Path(directory).resolve() / f"{screenshot_name}.png":
                    path.unlink(missing_ok=True)
            except (ValueError, OSError) as error:
                self.logger.warning("preview cleanup failed screenshot_name=%s directory=%s: %s", screenshot_name, directory, error)

    async def _publish_screenshot_preview(self, node_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        quality = max(1, min(100, int(payload.get("quality") or 80)))
        compression_mode = str(payload.get("compression_mode") or "core").strip().lower()
        if compression_mode not in {"core", "backend"}:
            compression_mode = "core"
        screenshot_name, png_path = self._resolve_existing_screenshot(payload.get("screenshot_name"))
        frame = self._inspect_frame_cache.get(node_id)
        if frame is not None and frame[0] != screenshot_name:
            frame = None
        captured_at = str(payload.get("captured_at") or "") or None
        if frame is not None:
            self._inspect_frame_cache.move_to_end(node_id)
            captured_at = captured_at or frame[3]
        event_preview = bool(payload.get("event_preview", False))
        status = {
            "uploaded": False,
            "moved_to_host": frame is not None or png_path.is_file(),
            "compression_mode": compression_mode,
            "screenshot_name": screenshot_name,
            "quality": quality,
            "captured_at": captured_at,
            "event_preview": event_preview,
            "source": "screenshot_inspect",
        }
        self.logger.debug(
            "publish preview started node_id=%s screenshot_name=%s path=%s quality=%s compression_mode=%s captured_at=%s",
            node_id,
            screenshot_name,
            png_path,
            quality,
            compression_mode,
            captured_at,
        )
        if not status["moved_to_host"]:
            self.logger.warning("publish preview source missing node_id=%s screenshot_name=%s path=%s", node_id, screenshot_name, png_path)
            return {**status, "error": "source screenshot png not found"}
        encoded = not event_preview and compression_mode == "core"
        content_type = "image/jpeg" if encoded else "image/png"
        max_edge = max(0, int(payload.get("max_edge") or 0)) if encoded else 0
        try:
            if frame is not None:
                if encoded:
                    image_bytes = await asyncio.to_thread(self._encode_preview_bgr_jpeg, frame[1], quality, max_edge)
                else:
                    png, _, _ = await asyncio.to_thread(
                        encode_bgr_frame, frame[1], compression_mode="backend", quality=quality, max_edge=0,
                    )
                    image_bytes = png
            else:
                image_bytes = await asyncio.to_thread(png_path.read_bytes)
                if encoded:
                    image_bytes = await asyncio.to_thread(self._encode_preview_jpeg, image_bytes, quality, max_edge)
        except (OSError, ValueError, cv2.error) as error:
            self.logger.warning("publish preview encoding failed node_id=%s screenshot_name=%s: %s", node_id, screenshot_name, error)
            return {**status, "encoded": False, "error": str(error)}
        status.update(encoded=encoded, uploaded_format=content_type)
        try:
            self.logger.debug("publish preview upload starting node_id=%s screenshot_name=%s bytes=%s content_type=%s", node_id, screenshot_name, len(image_bytes), content_type)
            await asyncio.to_thread(self._upload_preview, node_id, image_bytes, content_type, captured_at, event_preview)
        except Exception as error:
            self.logger.error("publish preview upload failed node_id=%s screenshot_name=%s error=%s", node_id, screenshot_name, error, exc_info=True)
            raise PreviewCommandError(str(error), {**status, "error": str(error)}) from error
        self.logger.debug("publish preview upload succeeded node_id=%s screenshot_name=%s content_type=%s", node_id, screenshot_name, content_type)
        return {**status, "uploaded": True}

    def _upload_preview(
        self,
        node_id: int,
        data: bytes,
        content_type: str = "image/jpeg",
        captured_at: str | None = None,
        event_preview: bool = False,
    ) -> None:
        url = f"{self.config.backend_http_url}/cores/{self.config.core_id}/nodes/{node_id}/preview"
        self.logger.debug(
            "preview upload request node_id=%s url=%s bytes=%s content_type=%s captured_at=%s",
            node_id,
            url,
            len(data),
            content_type,
            captured_at,
        )
        headers = {
            "Content-Type": content_type,
            "X-Core-Token": self.config.token,
        }
        if captured_at:
            headers["X-Preview-Captured-At"] = captured_at
        if event_preview:
            headers["X-Preview-Kind"] = "event"
        self._post_preview(url, data, headers, error_prefix="preview upload failed")

    def _upload_live_preview(
        self,
        node_id: int,
        data: bytes,
        capture_id: str,
        session_id: str | None = None,
        content_type: str = "image/jpeg",
    ) -> None:
        url = f"{self.config.backend_http_url}/cores/{self.config.core_id}/nodes/{node_id}/live-preview"
        headers = {
            "Content-Type": content_type,
            "X-Core-Token": self.config.token,
            "X-Preview-Capture-Id": capture_id,
        }
        if session_id:
            headers["X-Live-Session-Id"] = session_id
        self._post_preview(url, data, headers, error_prefix="live preview upload failed")

    def _post_preview(self, url: str, data: bytes, headers: dict[str, str], *, error_prefix: str) -> None:
        try:
            with self._preview_http_lock:
                if self._closed:
                    raise RuntimeError("Core Agent is closed")
                if self._preview_http_client is None:
                    self._preview_http_client = httpx.Client(
                        trust_env=False,
                        verify=self._ssl_context("http") or True,
                        timeout=30.0,
                        limits=httpx.Limits(max_keepalive_connections=4, max_connections=8, keepalive_expiry=60.0),
                    )
                client = self._preview_http_client
            response = client.post(url, content=data, headers=headers)
            if not response.is_success:
                raise RuntimeError(f"HTTP {response.status_code}")
        except (httpx.HTTPError, OSError, RuntimeError) as error:
            raise RuntimeError(f"{error_prefix}: {error}") from error

    def _encode_preview_jpeg(self, data: bytes, quality: int, max_edge: int) -> bytes:
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR) if data else None
        if image is None:
            raise ValueError("preview png could not be read")
        return self._encode_preview_bgr_jpeg(image, quality, max_edge)

    def _encode_preview_bgr_jpeg(self, image: np.ndarray, quality: int, max_edge: int) -> bytes:
        image = self._resize_preview_image(image, max_edge)
        ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            raise ValueError("preview jpg encoding failed")
        return encoded.tobytes()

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

    def _ssl_context(self, transport: str) -> ssl.SSLContext | None:
        url = self.config.backend_ws_url if transport == "ws" else self.config.backend_http_url
        if url.startswith("ws://") or url.startswith("http://"):
            return None
        context = ssl.create_default_context(cafile=self.config.ca_cert)
        return context

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()


def main() -> None:
    parser = argparse.ArgumentParser(description="LDPlayer2 remote core agent")
    parser.add_argument("--config", default="core_agent.json")
    parser.add_argument("--test-mode", action="store_true", help="Connect for backend diagnostics without executing dangerous LDPlayer commands.")
    parser.add_argument("--log-dir", default="data/logs", help="Directory for core agent log files. Default: data/logs.")
    parser.add_argument("--log-file", default=None, help="Explicit core agent log file path. Overrides --log-dir.")
    parser.add_argument("--file-log-level", default="WARNING", help="Core agent file log level. Default: WARNING.")
    parser.add_argument("--console-log-level", default="WARNING", help="Core agent console log level. Default: WARNING.")
    args = parser.parse_args()
    config_load_result = load_core_agent_config_result(args.config)
    config = config_load_result.value
    log_path = Path(args.log_file) if args.log_file else Path(args.log_dir) / f"core_agent_{config.core_id}.log"
    print(
        f"核心启动中 core_id={config.core_id} backend={config.backend_ws_url} log={log_path}",
        flush=True,
    )
    logger = configure_core_agent_logging(
        config.core_id,
        log_dir=args.log_dir,
        log_file=args.log_file,
        file_log_level=args.file_log_level,
        console_log_level=args.console_log_level,
    )
    if config_load_result.source != "primary" or config_load_result.warnings:
        logger.warning(
            "core config startup result source=%s primary_error_type=%s primary_error_summary=%s warnings=%s",
            config_load_result.source,
            config_load_result.primary_error.error_type if config_load_result.primary_error else None,
            config_load_result.primary_error.summary if config_load_result.primary_error else None,
            [warning.as_dict() for warning in config_load_result.warnings],
        )
    logger.info(
        "core agent starting config_path=%s backend_ws_url=%s backend_http_url=%s test_mode=%s",
        args.config,
        config.backend_ws_url,
        config.backend_http_url,
        args.test_mode,
    )
    agent = CoreAgent(config, config_path=args.config, test_mode=args.test_mode, logger=logger)

    async def serve() -> None:
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(agent.run_forever())
        stopping = False

        def request_stop() -> None:
            nonlocal stopping
            if not stopping:
                stopping = True
                task.cancel()

        signals = (signal.SIGTERM, signal.SIGBREAK) if sys.platform == "win32" else (signal.SIGTERM,)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        for sig in signals:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(request_stop))
        try:
            await task
        except asyncio.CancelledError:
            if not stopping:
                raise
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        agent._status("收到 Ctrl+C，正在退出")
        agent._status("核心已退出")


if __name__ == "__main__":
    main()
