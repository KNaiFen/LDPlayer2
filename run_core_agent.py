from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing, asynccontextmanager, suppress
from contextvars import ContextVar
import hashlib
import inspect
import json
import logging
import math
import os
import re
import shlex
import signal
import ssl
import sys
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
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
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK, WebSocketException

from ldplayer2_core import safe_command_api
from ldplayer2_core.auto_restart import CORE_RESTART_EXIT_CODE
from ldplayer2_core.config import (
    CoreOpsConfig, EmulatorPaths, GlobalSettings, core_ops_to_raw, parse_core_ops,
    parse_screenshot_detection,
)
from ldplayer2_core.cpu_affinity import CPUAffinityController, is_non_idle
from ldplayer2_core.boot_flow import (
    DEFAULT_EXECUTOR_PACKAGE, BootFlowRunner, script_signal_remote_path, script_state_remote_path,
)
from ldplayer2_core.config_recovery import (
    ConfigLoadResult,
    load_json_config,
    preserve_corrupt_primary,
    summarize_config_error,
    write_json_with_last_good,
)
from ldplayer2_core.diagnostics import CoreDiagnosticsForwarder, Redactor, TRACEBACK_LIMIT, is_sensitive_key
from ldplayer2_core.detection import inspect_screenshot_images_detailed
from ldplayer2_core.h264_fmp4 import LDMP_DELTA, LDMP_INIT, LDMP_KEYFRAME, Fmp4Muxer, pack_ldmp_packet
from ldplayer2_core.identity import validate_core_id
from ldplayer2_core.image_hash import phash_image
from ldplayer2_core.guest_maintenance import validate_core_transport
from ldplayer2_core.logger import diagnostic_logging
from ldplayer2_core.live_capture import (
    AdbH264CaptureError,
    AdbH264StreamCapturer,
    AdbRawCaptureError,
    AdbRawScreencapCapturer,
    AdbServerCoordinator,
    HostShmCaptureError,
    HostShmFrameCapturer,
    VBoxPidSnapshot,
    compute_h264_dimensions,
    compute_motion_thumb,
    decode_raw_screencap_view,
    HOST_SHM_WAIT_TIMEOUT_SECONDS,
    validate_png_ihdr_dimensions,
    encode_bgr_frame,
    h264_target_bitrate,
    is_frame_static,
    is_valid_live_input_text,
    normalized_to_pixel,
    raw_view_to_bgr,
    resolve_live_input_dimensions,
    resize_image_to_max_edge,
)
from ldplayer2_core.proxy_bridge import PROXY_COMMANDS, ProxyBridge
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.screenshot_paths import resolve_screenshot_path, validate_screenshot_name
from ldplayer2_core.ops_executor import DONE, OPS_COMMANDS, OpsExecutor
from ldplayer2_core.ops_kit import OpsKit
from ldplayer2_core.ld5_headless import load_state
from ldplayer2_core.ld5_runtime import HostCpuSampler, LD5Runtime, call_fresh_list2, host_memory_snapshot
from ldplayer2_core.guest_memory import (
    _lmk_signature,
    GUEST_MEMORY_SAMPLE_CMD,
    inspect_vbox_crash_logs,
    MemoryPressureTracker,
    diff_guest_memory_samples,
    find_best_vbox_log_summary,
    find_vbox_log_path,
    parse_guest_memory_sample,
    parse_vbox_log_memory_summary,
    read_host_process_memory_cpu,
)
from ldplayer2_core.supervision import Progress, SubsystemSupervisor
from ldplayer2_core.supervisor_job import probe_job_breakaway
from ldplayer2_core.utils import CommandExecutionError, async_run_exec
from ldplayer2_core.vm_config_guard import ConfigGuardError, VMConfigGuard, normalize_vm_config_patch


READ_ONLY_TEST_COMMANDS = ("get_running_list",)
CONFIG_GUARD_COMMANDS = frozenset({"config_guard_inspect", "config_guard_mutate"})
SCRIPT_CONFIG_COMMANDS = frozenset({"script_config_read", "script_config_write"})
UI_QUERY_COMMANDS = frozenset({"ui_snapshot_capture", "login_locator_test"})
QUERY_COMMANDS = frozenset({
    "get_running_list", "config_guard_inspect", "diagnostic_ping", "script_config_read", "script_trace_read",
    "inspect_vbox_crash_logs", *UI_QUERY_COMMANDS,
})
SKIPPED_TEST_COMMANDS = {
    *PROXY_COMMANDS,
    *OPS_COMMANDS,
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
    "memory_probe",
}
LIVE_STATS_INTERVAL_SECONDS = 5.0
LIVE_INPUT_TEXT_MAX_BYTES = 4096
CORE_AGENT_LOGGER_NAME = "ldplayer2.core_agent"
UNVALIDATED_SCREENSHOT_LOG_KEYS = {"screenshot_name", "previous_screenshot_name"}
LOG_PREVIEW_LIMIT = 200
DEFAULT_LOG_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 10
PREVIEW_COMMANDS = {"capture_preview", "capture_live_preview", "publish_screenshot_preview"}
CAPTURE_COMMANDS = PREVIEW_COMMANDS | {"screenshot_inspect"}
HIGH_FREQUENCY_SUCCESS_COMMANDS = CAPTURE_COMMANDS
CAPTURE_IO_ERRORS = (HostShmCaptureError, AdbRawCaptureError, CommandExecutionError, OSError, TimeoutError, ValueError, cv2.error)
SINGLE_FRAME_WAIT_SECONDS = 1.2
EVIDENCE_TIMEOUT_SECONDS = 1.2
EVIDENCE_COMMAND = (
    "echo sf=$(pidof surfaceflinger) display=$(dumpsys display | grep -m1 mScreenState | cut -c1-80); "
    "dmesg | grep -Ei 'lowmemorykiller|oom-killer|out of memory|killed process' | tail -n 3"
)


def _capture_reason(error: Exception) -> str:
    if isinstance(error, CommandCancelledError):
        return "capture_cancelled"
    if isinstance(error, CommandDeadlineExceededError):
        return "capture_expired"
    if isinstance(error, PreviewCommandError):
        return error.status["reason_code"]
    if isinstance(error, CommandExecutionError) and re.fullmatch(r"headless instance \d+ is not running", str(error)):
        return "node_not_running"
    return "capture_internal_error"


def _decode_png(data: bytes) -> np.ndarray:
    validate_png_ihdr_dimensions(data)
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or not image.size:
        raise ValueError("invalid PNG")
    return image


COMMAND_PRIORITY_INSPECTION = 0
COMMAND_PRIORITY_NORMAL = 1
COMMAND_PRIORITY_LIVE = 2
CORE_COMMAND_QUEUE_LIMIT = 128
CONTROL_COMMAND_CONCURRENCY = 4
CONTROL_COMMAND_DEFERRED_LIMIT = 8
CAPTURE_INSPECT_CONCURRENCY = 3
CAPTURE_DEFERRED_LIMIT = 8
PROXY_COMMAND_QUEUE_LIMIT = 32
IDEMPOTENCY_RESULT_CACHE_LIMIT = 256
MAX_COMMAND_DEADLINE_SECONDS = 300.0
COMMAND_DEADLINE_CLOCK_SKEW_SECONDS = 30.0
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
INSPECT_FRAME_CACHE_MIN_LIMIT = 32
INSPECT_FRAME_CACHE_MAX_LIMIT = 256
INSPECT_FRAME_CACHE_LIMIT = INSPECT_FRAME_CACHE_MIN_LIMIT
INSPECT_FRAME_CACHE_TTL_SECONDS = 60.0
INSPECT_FRAME_CACHE_MAX_BYTES = 160 * 1024 * 1024
LIVE_STREAM_STOP_TIMEOUT_SECONDS = 0.5
HEARTBEAT_INTERVAL_SECONDS = 30
T = TypeVar("T")
COMMAND_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
CONTROL_WS_LOGGER = logging.getLogger("ldplayer2.core_agent.control_transport")
CONTROL_WS_LOGGER.setLevel(logging.INFO)  # DEBUG transport frames can contain credentials and keyboard input.


class _AsyncSharedExclusiveGate:
    def __init__(self) -> None:
        self._changed = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @asynccontextmanager
    async def shared(self):
        async with self._changed:
            await self._changed.wait_for(lambda: not self._writer and not self._waiting_writers)
            self._readers += 1
        try:
            yield
        finally:
            async with self._changed:
                self._readers -= 1
                if self._readers == 0:
                    self._changed.notify_all()

    @asynccontextmanager
    async def exclusive(self):
        async with self._changed:
            self._waiting_writers += 1
            try:
                await self._changed.wait_for(lambda: not self._writer and not self._readers)
                self._writer = True
            finally:
                self._waiting_writers -= 1
                self._changed.notify_all()
        try:
            yield
        finally:
            async with self._changed:
                self._writer = False
                self._changed.notify_all()


class _CaptureCommandQueue(asyncio.PriorityQueue):
    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self.changed = asyncio.Event()

    def _put(self, item) -> None:
        super()._put(item)
        self.changed.set()

    def peek(self) -> tuple[int, int, dict[str, Any] | None] | None:
        return self._queue[0] if self._queue else None


class CoreAgentLogFilter(logging.Filter):
    def __init__(self, core_id: str) -> None:
        super().__init__()
        self.core_id = core_id

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "core_id"):
            record.core_id = self.core_id
        return True


class CoreAgentFormatter(logging.Formatter):
    def __init__(self, *args, redact: Redactor, show_trace: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self.redact, self.show_trace = redact, show_trace

    def format(self, record: logging.LogRecord) -> str:
        exc_info = record.exc_info
        exc_text = record.exc_text
        if not self.show_trace:
            record.exc_info = record.exc_text = None
        try:
            return self.redact.text(super().format(record))
        finally:
            record.exc_info = exc_info
            record.exc_text = exc_text

    def formatException(self, exc_info) -> str:
        text = self.redact.text(super().formatException(exc_info))
        return text.encode("utf-8", errors="replace")[:TRACEBACK_LIMIT].decode("utf-8", errors="ignore")


def configure_core_agent_logging(
    core_id: str,
    *,
    log_dir: str | Path = "data/logs",
    log_file: str | Path | None = None,
    file_log_level: str | int = "WARNING",
    console_log_level: str | int = "WARNING",
    console_stream: TextIO | None = None,
    redact: Redactor | None = None,
) -> logging.Logger:
    redact = redact or Redactor()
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
    file_handler.setFormatter(CoreAgentFormatter(
        "%(asctime)s | core=%(core_id)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S", redact=redact,
    ))
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(console_stream)
    console_handler.setLevel(console_level)
    console_handler.setFormatter(CoreAgentFormatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S", redact=redact, show_trace=False,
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


def _safe_log_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): ("***" if is_sensitive_key(str(key)) else _safe_log_value(item)) for key, item in value.items()}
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
        if is_sensitive_key(key_text) or key_text == "code" or key_text in UNVALIDATED_SCREENSHOT_LOG_KEYS:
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
    ops: CoreOpsConfig = field(default_factory=CoreOpsConfig)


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
        ops=parse_core_ops(raw.get("ops", {}), agent=True),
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
        "ops": core_ops_to_raw(config.ops, agent=True),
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
    channel: str | bool
    cancellation: asyncio.Event
    count: int = 1
    fingerprint: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.channel, bool):
            self.channel = "proxy" if self.channel else "command"


class BootReloginRejectedError(ValueError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class BootReloginClient:
    def __init__(self, agent: CoreAgent) -> None:
        self.agent = agent
        self.connection_token: str | None = None
        self.enabled_node_ids: set[int] | None = None
        self.active_nodes: set[int] = set()
        self._plan: ContextVar[tuple[str, str] | None] = ContextVar("boot_relogin_plan", default=None)

    def set_enabled_nodes(self, raw: Any) -> None:
        if isinstance(raw, list):
            self.enabled_node_ids = {int(item) for item in raw if type(item) is int and item >= 0}

    def finish_node(self, node_id: int) -> None:
        self.active_nodes.discard(int(node_id))

    async def _post(
        self, node_id: int, action: str, body: dict[str, Any], *, connection_token: str, retries: int = 0,
    ) -> dict[str, Any]:
        config = self.agent.config
        validate_core_transport(config.backend_http_url, secure="https", local="http")
        validate_core_transport(config.backend_ws_url, secure="wss", local="ws")
        url = f"{config.backend_http_url.rstrip('/')}/cores/{config.core_id}/nodes/{node_id}/boot-relogin/{action}"
        async with httpx.AsyncClient(trust_env=False, verify=self.agent._ssl_context("http") or True, timeout=4) as client:
            for attempt in range(retries + 1):
                if self.connection_token != connection_token:
                    raise OSError("Core 控制连接已变更")
                try:
                    async with asyncio.timeout(4):
                        response = await client.post(url, json=body, headers={
                            "X-Core-Token": config.token, "X-Core-Connection-Token": connection_token,
                        })
                    if response.is_success:
                        result = response.json()
                        if not isinstance(result, dict):
                            raise ValueError("自动重登响应格式无效")
                        return result
                    if response.status_code not in {502, 503, 504}:
                        raise BootReloginRejectedError(
                            response.status_code,
                            f"自动重登 {action} 被拒绝（HTTP {response.status_code}）",
                        )
                except (httpx.TransportError, TimeoutError):
                    pass
                if attempt < retries:
                    await asyncio.sleep(0.25 * (attempt + 1))
        raise OSError(f"自动重登 {action} 请求未确认")

    async def fetch_detect_plan(self, node_id: int, resolved_game_package: str) -> dict[str, Any]:
        self._plan.set(None)
        connection_token = self.connection_token
        if connection_token is None:
            return {"eligible": False}
        if self.enabled_node_ids is not None and int(node_id) not in self.enabled_node_ids:
            return {"eligible": False}
        result = await self._post(node_id, "detect-plan", {"resolved_game_package": resolved_game_package},
                                  connection_token=connection_token)
        if type(result.get("eligible")) is not bool:
            raise ValueError("自动重登检测计划响应无效")
        if result["eligible"]:
            if (not isinstance(result.get("plan_id"), str) or not isinstance(result.get("relogin_detection"), dict)
                    or not isinstance(result.get("assets_b64"), dict)):
                raise ValueError("自动重登检测计划不完整")
            self._plan.set((connection_token, result["plan_id"]))
            self.active_nodes.add(int(node_id))
        return result

    async def acquire(self, node_id: int, resolved_game_package: str) -> dict[str, Any]:
        connection_token, plan_id = self._plan.get()
        result = await self._post(node_id, "acquire", {"plan_id": plan_id, "resolved_game_package": resolved_game_package},
                                  connection_token=connection_token)
        credential = result.get("credentials")
        if (not isinstance(credential, dict) or not all(isinstance(credential.get(key), str) for key in ("username", "password"))
                or not isinstance(result.get("attempt_id"), str) or not isinstance(result.get("template"), dict)
                or not isinstance(result.get("assets_b64"), dict)):
            if isinstance(credential, dict):
                credential.clear()
            raise ValueError("自动重登领密响应无效")
        return result

    async def report(self, node_id: int, *, outcome: str, **details: Any) -> dict[str, Any]:
        connection_token, plan_id = self._plan.get()
        return await self._post(node_id, "report", {"plan_id": plan_id, "outcome": outcome, **details},
                                connection_token=connection_token, retries=2)


@dataclass
class _LiveInputs:
    viewer_gen: int = 0
    input_seq: int = 0
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)


class CoreAgent:
    MEMORY_RUN_RETRY_WAIT_SECONDS = 4.0
    MEMORY_RUN_RETRY_POLL_INTERVAL_SECONDS = 0.4

    def __init__(
        self,
        config: CoreAgentConfig,
        config_path: str | Path = "core_agent.json",
        test_mode: bool = False,
        logger: logging.Logger | None = None,
        status_stream: TextIO | None = None,
        raw_live_capturer: Any | None = None,
        h264_live_capturer: AdbH264StreamCapturer | None = None,
        redact: Redactor | None = None,
        supervised: bool = False,
    ) -> None:
        self.config = config
        self.config_path = Path(config_path)
        self.test_mode = test_mode
        self.supervised = supervised
        self.process_restart_requested = False
        self._stopped = asyncio.Event()
        self.proxy_bridge = None if test_mode or not ProxyBridge.available() else ProxyBridge(
            self.config_path.parent / "data" / "proxy" / config.core_id, config.core_id,
        )
        self.logger = logger or logging.getLogger(f"{CORE_AGENT_LOGGER_NAME}.{config.core_id}")
        self._redact = redact or Redactor(config)
        self._diagnostics = CoreDiagnosticsForwarder(config.core_id, self._redact)
        self.memory_pressure_tracker = MemoryPressureTracker()
        self._memory_trim_by_node: dict[int, bool | None] = {}
        self._memory_run_send_tasks: set[asyncio.Task] = set()
        self._memory_run_retry_tasks: dict[int, asyncio.Task] = {}
        self._memory_run_retry_include_rotated: set[int] = set()
        self._memory_run_log_mtimes: dict[int, int] = {}
        self._pending_memory_run_logs: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
        self._memory_run_flush_lock = asyncio.Lock()
        self._memory_probe_active = False
        self._memory_probe_tasks: set[asyncio.Task] = set()
        self._memory_patrol_tasks: dict[int, asyncio.Task] = {}
        self._memory_patrol_slots = asyncio.Semaphore(2)
        self._breakaway_status = "blocked"
        self._unknown_running_vms: bool | None = False if test_mode else None
        self._host_memory_snapshot: dict | None = None
        self._host_memory_sample_seq = 0
        self._host_cpu_sampler = HostCpuSampler()
        self._host_cpu_percent: float | None = None
        self._next_vm_ownership_probe = 0.0
        self._control_supervisor: SubsystemSupervisor | None = None
        self._connection_supervisor: SubsystemSupervisor | None = None
        self._capture_progress = Progress("frame_capture")
        self._affinity_progress = Progress("startup_tuning")
        self._retiring_affinity_tasks: set[asyncio.Task] = set()
        if not self.logger.handlers:
            self.logger.addHandler(logging.NullHandler())
        self.commands = LDPlayerCommandAPI(paths=config.paths, global_settings=config.global_settings)
        self._adb_coordinator = AdbServerCoordinator()
        self.data_dir = self.config_path.parent / "data"
        ops_dir = self.data_dir / "ops" / config.core_id
        self.config_guard = None if test_mode else VMConfigGuard(
            self.data_dir, Path(config.paths.ldconsole.strip('"')).parent, on_event=self._on_config_guard_event,
        )
        self._config_guard_event_tasks: set[asyncio.Task] = set()

        def toolkit():
            install = Path(self.config.paths.ldconsole.strip('"')).absolute().parent
            install_key = hashlib.sha256(str(install).casefold().encode()).hexdigest()[:24]
            return OpsKit(self.config.ops.toolkit_dir, install, ops_dir / install_key / "kit")

        self.runtime = LD5Runtime(lambda: self.config.paths, lambda: self.config.ops, toolkit,
                                  global_settings=lambda: self.config.global_settings,
                                  hidden=lambda: self.ops.maintenance_hidden,
                                  breakaway=lambda: self._breakaway_status in ("verified", "not_required"),
                                  config_guard=self.config_guard,
                                  on_vm_memory_log=None if test_mode else self._on_vm_memory_log)
        self._vbox_pids = VBoxPidSnapshot(self._read_vbox_pids)
        if not test_mode:
            self.commands.runtime = self.runtime
        self.ops = OpsExecutor(config.core_id, ops_dir,
                               self.commands, bridge=self.proxy_bridge, coordinator=self._adb_coordinator,
                               paths=lambda: self.config.paths, runtime=self.runtime if not test_mode else None,
                               artifact_connection=lambda: (self.config.backend_http_url, self.config.token,
                                                            self._ssl_context("http")),
                               config_guard=self.config_guard)
        if not self.test_mode:
            self.ops.gate  # Bind a legacy recovery journal to the startup installation.
        self._raw_live_commands = None
        self.raw_live_capturer = raw_live_capturer
        self.h264_live_capturer = h264_live_capturer
        self.host_shm_capturer: HostShmFrameCapturer | None = None
        # A mock with an LDPlayerCommandAPI spec passes isinstance without using real commands.
        if raw_live_capturer is None and not self.test_mode and issubclass(type(self.commands), safe_command_api.LDPlayerCommandAPI):
            server_coordinator = self._adb_coordinator
            server_coordinator.on_serial_cleared = self.runtime.forget_adb_connection
            self.raw_live_capturer = AdbRawScreencapCapturer(
                adb_executable=lambda: getattr(self.commands.paths, "adb", None),
                server_coordinator=server_coordinator,
                prefer_network_serial=self._network_adb,
            )
            self.runtime.adb_read = self.raw_live_capturer.run_exec_output
            if h264_live_capturer is None:
                self.h264_live_capturer = AdbH264StreamCapturer(
                    adb_executable=lambda: getattr(self.commands.paths, "adb", None),
                    server_coordinator=server_coordinator,
                    prefer_network_serial=self._network_adb,
                )
            self._raw_live_commands = self.commands
        self._adb_tcp_transport = (
            self.raw_live_capturer
            if not self.test_mode and self.runtime.run is async_run_exec
            and callable(getattr(self.raw_live_capturer, "run_shell_checked", None))
            and callable(getattr(self.raw_live_capturer, "_run_exec_ok", None))
            else None
        )
        self.runtime.adb_raw_capturer = self._adb_tcp_transport
        self._live_stream_task: asyncio.Task | None = None
        self._live_stream_session_id: str | None = None
        self._live_stream_node_id: int | None = None
        self._live_stream_codec: str | None = None
        self._live_stream_keyframe_event: asyncio.Event | None = None
        self._retiring_live_tasks: set[asyncio.Task] = set()
        self._retiring_h264_tasks: dict[int, set[asyncio.Task]] = {}
        self._retiring_h264_task_nodes: dict[asyncio.Task, int] = {}
        self.cpu_affinity = CPUAffinityController(records_provider=lambda _timeout: self.runtime.list2())
        self._cpu_affinity_tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self._boot_flow_tasks: dict[int, asyncio.Task] = {}
        self._signal_watch_tasks: dict[int, asyncio.Task] = {}
        self._signal_watch_refresh_tasks: set[asyncio.Task] = set()
        self._signal_pending_delete: set[int] = set()
        self._signal_run_started_at: dict[int, float] = {}
        self._signal_request_dedup: OrderedDict[tuple[int, str, str, int | None], None] = OrderedDict()
        self._script_state_reported: OrderedDict[tuple[int, str, int, str, str], None] = OrderedDict()
        self._script_state_latest: dict[int, dict[str, Any]] = {}
        self._boot_flow_match_context: dict | None = None
        self.last_boot_flow_status: dict[str, Any] | None = None
        self._active_websocket: Any | None = None
        self._node_reboot_request_tasks: set[asyncio.Task] = set()
        self.boot_relogin = BootReloginClient(self)
        self.boot_flow_runner = BootFlowRunner(lambda: self.config.paths.adb, run=self.runtime.run,
                                               capture_frame=self._capture_boot_flow_frame,
                                               adb_shell=(self._adb_tcp_transport.run_shell_checked
                                                          if self._adb_tcp_transport is not None else None),
                                               adb_transport=self._adb_tcp_transport,
                                               boot_relogin_hook=None if test_mode else self.boot_relogin)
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
        self._inspect_frame_cache: OrderedDict[int, tuple[str, np.ndarray, int, str, float]] = OrderedDict()
        self._inspect_baseline_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._inspect_frame_action_nodes: set[int] = set()
        self.inspect_frame_cache_ttl_seconds = INSPECT_FRAME_CACHE_TTL_SECONDS
        self.inspect_frame_cache_max_bytes = INSPECT_FRAME_CACHE_MAX_BYTES
        self._evidence_lock = asyncio.Lock()
        self._inspect_cache_epochs: dict[int, int] = {}
        self._inspect_cache_global_epoch = 0
        self._capture_gate = _AsyncSharedExclusiveGate()
        self._node_capture_locks: dict[int, asyncio.Lock] = {}
        self._encode_lock = asyncio.Lock()
        self._current_command_status: ContextVar[dict[str, Any] | None] = ContextVar(
            f"core_agent_command_status_{id(self)}", default=None,
        )
        self._disk_capture_lock = asyncio.Lock()
        self._online_node_count = 0
        self._preview_http_client: httpx.Client | None = None
        self._preview_http_lock = Lock()
        self._closed = False
        self.status_stream = status_stream if status_stream is not None else sys.stdout
        self._exit_status_printed = False

    def _node_capture_lock(self, node_id: int) -> asyncio.Lock:
        if (lock := self._node_capture_locks.get(node_id)) is None:
            lock = self._node_capture_locks[node_id] = asyncio.Lock()
        return lock

    async def _encode_capture(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        result, _, _ = await self._encode_capture_timed(func, *args, **kwargs)
        return result

    async def _encode_capture_timed(
        self, func: Callable[..., T], *args: Any, **kwargs: Any,
    ) -> tuple[T, float, float]:
        def timed() -> tuple[T, float]:
            started = perf_counter()
            result = func(*args, **kwargs)
            return result, (perf_counter() - started) * 1000.0

        wait_started = perf_counter()
        async with self._encode_lock:
            lock_wait_ms = (perf_counter() - wait_started) * 1000.0
            task = asyncio.create_task(asyncio.to_thread(timed))
            try:
                result, work_ms = await asyncio.shield(task)
                return result, lock_wait_ms, work_ms
            except asyncio.CancelledError:
                # The thread may still be reading PNGs or using the encoder.
                await asyncio.gather(task, return_exceptions=True)
                raise

    async def run_forever(self) -> None:
        stopped = self._stopped

        async def control(progress: Progress) -> None:
            while True:
                progress.advance(budget=30, detail="connecting to backend")
                try:
                    await self._run_once()
                except asyncio.CancelledError:
                    if not asyncio.current_task().cancelling():
                        stopped.set()
                    raise
                except (OSError, TimeoutError, WebSocketException, CommandResultSendError) as error:
                    self.logger.warning("core agent disconnected; retrying in 5s: %s", error)
                progress.advance(wait=5, detail="waiting to reconnect")
                await asyncio.sleep(5)

        try:
            self._breakaway_status = await asyncio.to_thread(probe_job_breakaway)
            supervisor = self._control_supervisor = SubsystemSupervisor(self._redact)
            supervisor.register("control_connection", control)
            self._capture_progress = supervisor.register("frame_capture", self._own_capture)
            self._affinity_progress = supervisor.register("startup_tuning", self._own_affinity)
            with diagnostic_logging(self._diagnostics.emit, self._redact, stdlib_logger=self.logger):
                supervisor.start()
                try:
                    await stopped.wait()
                    if self.process_restart_requested:
                        return
                    raise asyncio.CancelledError
                finally:
                    await supervisor.close()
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
        for task in self._config_guard_event_tasks:
            task.cancel()
        for task in tuple(self._signal_watch_refresh_tasks):
            task.cancel()
        self._signal_watch_refresh_tasks.clear()
        self._cancel_boot_flows()
        self._cancel_signal_watches()
        self._cancel_memory_patrol()
        self._vbox_pids.invalidate()
        self._cancel_all_cpu_affinity_tasks()
        for task in self._memory_run_retry_tasks.values():
            task.cancel()
        self._memory_run_retry_tasks.clear()
        if self.host_shm_capturer is not None:
            self.host_shm_capturer.close()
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
        if not self.test_mode and self.config.ops.toolkit_dir and self.ops.toolkit_probe is None:
            self.ops.toolkit_probe = await self.runtime.kit().probe()
        async with websockets.connect(
            self.config.backend_ws_url,
            ssl=self._ssl_context("ws"),
            logger=CONTROL_WS_LOGGER,
            max_size=4 * 1024 * 1024,
        ) as websocket:
            self._send_lock = asyncio.Lock()
            self._active_websocket = websocket
            await websocket.send(json.dumps({
                "type": "core.hello",
                "payload": {
                    "core_id": self.config.core_id,
                    "token": self.config.token,
                    "capabilities": self._capabilities(),
                },
            }, ensure_ascii=False))
            hello = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
            if hello.get("type") != "core.hello.ok":
                raise RuntimeError("unexpected backend hello")
            self.logger.info("backend hello accepted")
            await self._apply_config_message(websocket, hello)
            hello_payload = hello.get("payload") if isinstance(hello.get("payload"), dict) else {}
            self.boot_relogin.connection_token = hello_payload.get("boot_relogin_token")
            self.boot_relogin.set_enabled_nodes(hello_payload.get("boot_relogin_enabled_nodes"))
            self._schedule_memory_run_flush(websocket)
            self.logger.info("core connected to backend")
            self._status("核心已连接后端，正在等待后端命令")
            self._command_sequence = count()
            command_queue: asyncio.PriorityQueue[tuple[int, int, dict[str, Any] | None]] = asyncio.PriorityQueue(
                maxsize=CORE_COMMAND_QUEUE_LIMIT
            )
            capture_queue = _CaptureCommandQueue(maxsize=64)
            query_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=64)
            proxy_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=PROXY_COMMAND_QUEUE_LIMIT)
            self._worker_channels = {
                id(command_queue): "command_worker", id(capture_queue): "capture_command_worker",
                id(query_queue): "query_command_worker", id(proxy_queue): "proxy_command_worker",
            }
            reader_task = asyncio.create_task(self._websocket_reader(
                websocket, command_queue, proxy_queue, capture_queue, query_queue,
            ))
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(websocket))
            tasks = {reader_task, heartbeat_task}
            if not self.test_mode:
                tasks.add(asyncio.create_task(self.ops.forward(
                    lambda message: self._send_json(websocket, message), lambda: self._send_heartbeat(websocket))))
            managed = None
            if self._control_supervisor is None:
                # Direct, single-connection callers still own the original fail-fast lifecycle.
                worker_tasks = [asyncio.create_task(self._command_worker(websocket, queue)) for queue in
                                (command_queue, query_queue, proxy_queue)]
                worker_tasks.append(asyncio.create_task(self._capture_command_worker(websocket, capture_queue)))
                tasks.update(worker_tasks)
            else:
                managed = self._connection_supervisor = SubsystemSupervisor(self._redact)
                managed.register("command_worker", lambda _: self._command_worker(websocket, command_queue))
                managed.register("capture_command_worker", lambda _: self._capture_command_worker(websocket, capture_queue))
                managed.register("query_command_worker", lambda _: self._command_worker(websocket, query_queue))
                managed.register("proxy_command_worker", lambda _: self._command_worker(websocket, proxy_queue))
                managed.register("diagnostics_forwarder", lambda progress: self._forward_diagnostics(websocket, progress))
                managed.start()
                self._control_supervisor.progress("control_connection").advance(wait=30, budget=20, detail="control connection established")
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
                if managed is None:
                    for task in worker_tasks:
                        if task in done:
                            task.result()
                            raise RuntimeError("core command worker exited unexpectedly")
                if heartbeat_task in done:
                    raise RuntimeError("core heartbeat loop exited unexpectedly")
            finally:
                self.logger.info("core websocket loop ending")
                self.boot_relogin.connection_token = None
                self.boot_relogin.enabled_node_ids = None
                for active_nid in tuple(self.boot_relogin.active_nodes):
                    boot_task = self._boot_flow_tasks.get(active_nid)
                    if boot_task is not None:
                        boot_task.cancel()
                self.boot_relogin.active_nodes.clear()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                memory_probe_tasks = tuple(self._memory_probe_tasks)
                for task in memory_probe_tasks:
                    task.cancel()
                if memory_probe_tasks:
                    await asyncio.gather(*memory_probe_tasks, return_exceptions=True)
                memory_run_tasks = tuple(self._memory_run_send_tasks)
                for task in memory_run_tasks:
                    task.cancel()
                if memory_run_tasks:
                    await asyncio.gather(*memory_run_tasks, return_exceptions=True)
                if managed is not None:
                    await managed.close(wait_for_exit=True)
                    self._connection_supervisor = None
                boot_tasks = tuple(self._boot_flow_tasks.values())
                for boot_task in boot_tasks:
                    boot_task.cancel()
                await asyncio.gather(*boot_tasks, return_exceptions=True)
                patrol_tasks = self._cancel_memory_patrol()
                if patrol_tasks:
                    await asyncio.gather(*patrol_tasks, return_exceptions=True)
                self._invalidate_all_inspect_cache()
                self._vbox_pids.invalidate()
                self._clear_adb_serial_caches()
                await self._stop_live_stream()
                if self.host_shm_capturer is not None:
                    self.host_shm_capturer.release_all()
                self._pending_commands.clear()
                self._active_websocket = None
                self._send_lock = None

    async def _own_capture(self, progress: Progress) -> None:
        progress.idle(detail="waiting for live capture requests")
        try:
            await asyncio.Future()
        finally:
            await self._stop_live_stream()
            if self._retiring_live_tasks:
                await asyncio.wait(self._retiring_live_tasks)

    async def _own_affinity(self, progress: Progress) -> None:
        progress.idle(detail="waiting for emulator starts")
        try:
            await asyncio.Future()
        finally:
            await self._stop_cpu_affinity_tasks()

    async def _websocket_reader(
        self,
        websocket: Any,
        command_queue: Any,
        proxy_queue: asyncio.Queue[dict[str, Any]] | None = None,
        capture_queue: Any | None = None,
        query_queue: asyncio.Queue[dict[str, Any] | None] | None = None,
    ) -> None:
        async for raw_message in websocket:
            message = json.loads(raw_message)
            if not isinstance(message, dict):
                raise ValueError("core protocol message must be an object")
            message_type = message.get("type")
            if message_type == "command.request":
                try:
                    self._validate_command_request(message)
                    if message["command"] == "ops_restart_subsystem":
                        await self._handle_ops_restart(websocket, message)
                        continue
                    command = str(message["command"])
                    if command == "memory_probe":
                        await self._start_memory_probe_command(websocket, message)
                        continue
                    if command in PROXY_COMMANDS:
                        queue = proxy_queue or command_queue
                    elif command in {"screenshot", "screenshot_inspect", "capture_preview", "capture_live_preview", "publish_screenshot_preview"}:
                        queue = capture_queue or command_queue
                    elif command in QUERY_COMMANDS:
                        queue = query_queue or command_queue
                    else:
                        queue = command_queue
                    await self._enqueue_command(queue, message)
                except asyncio.QueueFull:
                    await self._send_json(websocket, self._rejected_command_result(message, "command queue is full"))
                except (TypeError, ValueError, IdempotencyConflictError) as error:
                    await self._send_json(websocket, self._rejected_command_result(message, str(error)))
            elif message_type == "command.cancel":
                self._cancel_command(message)
            elif message_type == "core.diagnostics.ack":
                payload = message.get("payload")
                if isinstance(payload, dict):
                    self._diagnostics.ack(payload.get("last_event_id"))
            elif message_type == "core.ops.event.ack" and not self.test_mode:
                self.ops.ack(message.get("payload"))
            elif message_type == "core.config.update":
                self.logger.info("core config update message received")
                await self._apply_config_message(websocket, message)
            elif message_type == "core.boot_relogin.hint" and not self.test_mode:
                payload = message.get("payload")
                if isinstance(payload, dict):
                    self.boot_relogin.set_enabled_nodes(payload.get("enabled_node_ids"))
            elif message_type == "core.proxy.config.update" and self.proxy_bridge is not None:
                payload = message.get("payload")
                self._redact.add_config(payload)
                await self.proxy_bridge.save_desired(payload)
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
        if self._control_supervisor is not None and self._capture_progress.state != "healthy":
            self.logger.warning("live capture subsystem is unavailable")
            return
        await self._stop_live_stream()
        if codec == "h264" and (retiring := self._retiring_h264_tasks.get(node_id)):
            await asyncio.gather(*tuple(retiring), return_exceptions=True)
        fps_limit = 8.0 if compression_mode == "core" else 3.0
        self._live_stream_session_id = session_id
        self._live_stream_node_id = node_id
        self._live_stream_codec = codec
        keyframe_event = self._live_stream_keyframe_event = asyncio.Event()
        self._capture_progress.advance(budget=30, detail="starting live capture")
        self._live_stream_task = asyncio.create_task(self._run_live_stream(
            session_id, node_id, max_edge, quality, compression_mode, min(fps_limit, max_fps or fps_limit),
            codec=codec, keyframe_event=keyframe_event,
        ))

    async def _stop_live_stream(self, session_id: str | None = None) -> None:
        task = self._live_stream_task
        if task is None or (session_id is not None and session_id != self._live_stream_session_id):
            return
        node_id, codec = self._live_stream_node_id, self._live_stream_codec
        self._live_stream_task = self._live_stream_session_id = self._live_stream_keyframe_event = None
        self._live_stream_node_id = self._live_stream_codec = None
        self._retiring_live_tasks.add(task)
        if codec == "h264" and node_id is not None:
            self._retiring_h264_tasks.setdefault(node_id, set()).add(task)
            self._retiring_h264_task_nodes[task] = node_id
        task.add_done_callback(self._retire_live_stream)
        if not task.cancelling():
            task.cancel()
        await asyncio.wait((task,), timeout=LIVE_STREAM_STOP_TIMEOUT_SECONDS)
        self._capture_progress.idle(detail="waiting for live capture requests")

    def _retire_live_stream(self, task: asyncio.Task) -> None:
        self._retiring_live_tasks.discard(task)
        if (node_id := self._retiring_h264_task_nodes.pop(task, None)) is not None:
            tasks = self._retiring_h264_tasks.get(node_id)
            if tasks is not None:
                tasks.discard(task)
                if not tasks:
                    self._retiring_h264_tasks.pop(node_id, None)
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
                logger=CONTROL_WS_LOGGER,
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
                live_inputs = _LiveInputs()
                display_state: dict[str, tuple[int, int] | None] = {"display": None, "sent_frame": None}

                async def send(data: str | bytes) -> None:
                    async with send_lock:
                        await websocket.send(data)
                    if self._live_stream_session_id == session_id:
                        self._capture_progress.advance(budget=25, detail="sending live frames")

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
                        if not isinstance(payload, dict):
                            continue
                        if payload.get("type") == "live.viewer_gen":
                            live_inputs.viewer_gen = self._advance_live_viewer_generation(
                                inputs, live_inputs.viewer_gen, payload.get("viewer_gen"),
                            )
                            continue
                        if payload.get("type") != "live.input":
                            continue
                        live_inputs.viewer_gen = self._advance_live_viewer_generation(
                            inputs, live_inputs.viewer_gen, payload.get("viewer_gen"),
                        )
                        viewer_gen = payload.get("viewer_gen")
                        if type(viewer_gen) is int and viewer_gen < live_inputs.viewer_gen:
                            continue
                        try:
                            inputs.put_nowait(payload)
                        except asyncio.QueueFull:
                            await send_ack(self._live_input_ack(payload, ok=False, error="操作队列繁忙，请稍候"))

                async def process_inputs() -> None:
                    while True:
                        payload = await inputs.get()
                        if type(payload.get("viewer_gen")) is int and payload["viewer_gen"] < live_inputs.viewer_gen:
                            continue
                        try:
                            ack = await self._execute_live_input(node_id, payload, display_state, live_inputs)
                            if ack["ok"]:
                                live_inputs.input_seq += 1
                                live_inputs.wake_event.set()
                        except Exception as error:
                            if payload.get("action") == "text":
                                self.logger.warning("live keyboard input failed node_id=%s", node_id)
                                ack = self._live_input_ack(payload, ok=False, error="客机键盘文本输入失败")
                            else:
                                self.logger.warning("live input failed node_id=%s: %s", node_id, error)
                                ack = self._live_input_ack(payload, ok=False, error=str(error)[:256])
                        await send_ack(ack)

                async def send_frames() -> None:
                    if codec == "h264":
                        capturer = self._active_h264_capturer()
                        if capturer is not None:
                            if await self._send_live_h264_frames(
                                send, capturer, node_id, max_edge, display_state, keyframe_event, clock=perf_counter,
                            ):
                                return
                        else:
                            self.logger.warning("live H.264 unavailable node_id=%s, switching to JPEG", node_id)
                    await self._send_live_frames(
                        send, node_id, max_edge, quality, compression_mode, fps, display_state, session_id=session_id,
                        force_codec_meta="jpeg" if codec == "h264" else None,
                        live_inputs=live_inputs,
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
                self._live_stream_node_id = self._live_stream_codec = None
                self._capture_progress.idle(detail="waiting for live capture requests")

    @staticmethod
    def _live_input_ack(payload: dict[str, Any], **result: Any) -> dict[str, Any]:
        return {
            "type": "live.input.ack", "action": payload.get("action"), "viewer_gen": payload.get("viewer_gen"),
            **({"id": payload["id"]} if "id" in payload else {}), **result,
        }

    @staticmethod
    def _advance_live_viewer_generation(
        inputs: asyncio.Queue[dict[str, Any]], current_viewer_gen: int, viewer_gen: int,
    ) -> int:
        if type(viewer_gen) is not int or viewer_gen <= current_viewer_gen:
            return current_viewer_gen
        retained = []
        while not inputs.empty():
            item = inputs.get_nowait()
            if type(item.get("viewer_gen")) is int and item["viewer_gen"] >= viewer_gen:
                retained.append(item)
        for item in retained:
            inputs.put_nowait(item)
        return viewer_gen

    async def _resolve_live_app_target(
        self, node_id: int, target: str, capturer: Any,
    ) -> tuple[str, str | None]:
        from ldplayer2_core.boot_flow import (
            DEFAULT_EXECUTOR_MAIN_ACTIVITY,
            DEFAULT_EXECUTOR_PACKAGE,
            _resolve_game_package,
        )
        from ldplayer2_core.config import parse_game_package_patterns

        boot_flow = self.config.ops.boot_flow
        if target == "executor":
            pkg = (boot_flow.executor_package or DEFAULT_EXECUTOR_PACKAGE).strip() or DEFAULT_EXECUTOR_PACKAGE
            return pkg, (DEFAULT_EXECUTOR_MAIN_ACTIVITY if pkg == DEFAULT_EXECUTOR_PACKAGE else None)
        if target == "proxy":
            pkg = (boot_flow.proxy_package or "com.github.shadowsocks").strip() or "com.github.shadowsocks"
            return pkg, None
        raw_game = (boot_flow.game_package or "com.tanyu.cjhwy").strip() or "com.tanyu.cjhwy"
        patterns = parse_game_package_patterns(raw_game)
        if not patterns:
            raise ValueError("未配置游戏包名")
        if len(patterns) == 1 and "*" not in patterns[0]:
            pkg = patterns[0]
        else:
            lister = getattr(capturer, "list_third_party_packages", None)
            if not callable(lister):
                raise ValueError("当前连接不支持解析多渠道游戏包名")
            installed = await lister(node_id)
            excluded = {p for p in (boot_flow.proxy_package, boot_flow.executor_package) if p}
            pkg, matched = _resolve_game_package(patterns, installed, excluded_for_wildcard=excluded)
            if len(matched) > 1:
                raise ValueError(f"匹配到多个游戏包（{', '.join(matched)}），请先卸载多余包")
            if pkg is None:
                raise ValueError("未在节点上找到匹配的游戏包")
        activity = (boot_flow.game_activity or "").strip() or None
        if activity and "/" in activity and activity.split("/", 1)[0] != pkg:
            activity = None
        return pkg, activity

    async def _execute_live_input(
        self, node_id: int, payload: dict[str, Any], display_state: dict[str, tuple[int, int] | None],
        live_inputs: _LiveInputs | None = None,
    ) -> dict[str, Any]:
        action = payload.get("action")
        if action not in ("tap", "swipe", "key", "switch_app", "script", "text"):
            return self._live_input_ack(payload, ok=False, error="invalid input payload")
        if self.test_mode:
            return self._live_input_ack(payload, ok=False, error="当前连接不支持实时操控")
        capturer = self._active_h264_capturer() or self._active_raw_capturer()
        method_name = {
            "tap": "input_tap",
            "swipe": "input_swipe",
            "key": "input_keyevent",
            "text": "input_text",
            "switch_app": "switch_app",
            "script": "control_script",
        }[action]
        method = getattr(capturer, method_name, None)
        if not callable(method):
            return self._live_input_ack(payload, ok=False, error="当前连接不支持实时操控")
        viewer_gen = live_inputs.viewer_gen if live_inputs else 0
        generation = self._vbox_pids.generation(node_id)

        async def check_target(identity):
            if await self._probe_identity(node_id) != identity:
                raise ValueError("无头实例已更换")
            if generation != self._vbox_pids.generation(node_id) or (live_inputs and live_inputs.viewer_gen != viewer_gen):
                raise ValueError("画面切换中，请稍候")

        try:
            if action == "text":
                if not is_valid_live_input_text(payload.get("text")):
                    return self._live_input_ack(payload, ok=False, error="键盘文本必须为 1–256 个可打印 ASCII 字符")
                await method(node_id, payload["text"])
                return self._live_input_ack(payload, ok=True)
            if action == "key":
                key = payload["key"]
                await method(node_id, key)
                return self._live_input_ack(payload, ok=True, key=key)
            if action == "switch_app":
                target = payload["target"]
                identity = await self._probe_identity(node_id)
                package_name, activity = await self._resolve_live_app_target(node_id, target, capturer)
                await check_target(identity)
                await method(node_id, package_name, activity)
                return self._live_input_ack(payload, ok=True, target=target)
            if action == "script":
                command = payload["command"]
                executor_pkg = (self.config.ops.boot_flow.executor_package or "com.xxexecutor.app").strip() or "com.xxexecutor.app"
                await method(node_id, executor_pkg, command)
                return self._live_input_ack(payload, ok=True, command=command)

            if display_state["sent_frame"] is None:
                return self._live_input_ack(payload, ok=False, error="画面切换中，请稍候")
            if display_state["display"] is None:
                probe = getattr(capturer, "probe_display_size", None)
                if callable(probe):
                    identity = await self._probe_identity(node_id)
                    probed = await probe(node_id)
                    await check_target(identity)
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
            if action == "text":
                self.logger.warning("live keyboard input failed node_id=%s", node_id)
                return self._live_input_ack(payload, ok=False, error="客机键盘文本输入失败")
            self.logger.warning("live input failed node_id=%s: %s", node_id, error)
            return self._live_input_ack(payload, ok=False, error=str(error)[:256])

    def _active_raw_capturer(self) -> Any | None:
        if self._raw_live_commands is not None and self.commands is not self._raw_live_commands:
            return None
        return self.raw_live_capturer

    def _active_host_shm_capturer(self) -> HostShmFrameCapturer | None:
        if os.name != "nt" or self.test_mode or not self.config.ops.performance_mode.enabled:
            return None
        if self.host_shm_capturer is None:
            self.host_shm_capturer = HostShmFrameCapturer(
                self._vbox_pids.get, pids_resolver=self._vbox_pids.get_all,
                pid_cache_ttl_seconds=0.0,
            )
        return self.host_shm_capturer

    async def _read_vbox_pids(self) -> dict[int, int]:
        rows = await self.runtime.list2()
        return {node_id: row.vbox_pid for node_id, row in rows.items() if (row.vbox_pid or 0) > 0 and is_non_idle(row)}

    def _network_adb(self, node_id: int) -> bool:
        return self.config.ops.launch_mode == "headless" or node_id in self.runtime.headless_nodes

    async def _probe_identity(self, node_id: int):
        if not self._network_adb(node_id):
            return None
        identity = await self.runtime.headless_identity(node_id)
        if identity is None:
            raise ValueError("无法确认无头实例身份")
        return identity

    def _clear_adb_serial_caches(
        self, node_id: int | None = None, *, reset_server_cooldown: bool = False,
    ) -> None:
        self.runtime.forget_adb_connection(node_id)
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
        *, clock: Callable[[], float] | None = None,
    ) -> bool:
        """Return False only when JPEG should take over before the first media packet."""
        bitrate = h264_target_bitrate(max_edge)
        muxer = Fmp4Muxer(clock=clock)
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
                generation = self._vbox_pids.generation(node_id)
                identity = await self._probe_identity(node_id)
                probed = await capturer.probe_display_size(node_id)
                if identity != await self._probe_identity(node_id) or generation != self._vbox_pids.generation(node_id):
                    raise AdbH264CaptureError("emulator changed during display probe")
                if probed is None:
                    raise AdbH264CaptureError("unable to determine emulator display size")
                display_state["display"] = probed
                width, height = compute_h264_dimensions(*probed, max_edge)
                async with aclosing(capturer.stream_segment(
                    node_id, width, height, bitrate, cancel_event=keyframe_event,
                )) as stream:
                    while not keyframe_event.is_set():
                        async with self._capture_gate.shared():
                            try:
                                au = await anext(stream)
                            except StopAsyncIteration:
                                break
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
                await asyncio.sleep(0.5)

    async def _send_live_frames(
        self, send: Callable[[str | bytes], Awaitable[None]], node_id: int, max_edge: int, quality: int,
        compression_mode: str, fps: float, display_state: dict[str, tuple[int, int] | None],
        *, session_id: str | None = None, force_codec_meta: str | None = None,
        live_inputs: _LiveInputs | None = None,
    ) -> None:
        capturer = self._active_raw_capturer()
        previous_thumb = None
        previous_size = None
        width = height = 0
        static_since = None
        last_sent_at = 0.0
        last_frame_sent_at = 0.0
        live_inputs = live_inputs or _LiveInputs()
        acked_seq = 0
        reported_capture_mode: str | None = None
        first_raw_succeeded = False
        raw_retry_after = 0.0
        failures = 0
        stats_window_started = perf_counter()
        stat_captured = 0
        stat_sent = 0
        stat_skipped = 0
        stat_capture_ms = 0.0
        stat_encode_ms = 0.0
        stat_encode_lock_wait_ms = 0.0
        stat_send_ms = 0.0
        stat_bytes = 0

        async def process_and_send(
            frame_view: np.ndarray,
            frame_pixel_format: int | None,
            frame_order: str,
            frame_capture_mode: str,
            frame_capture_ms: float,
            frame_tick: float,
            capture_seq: int,
        ) -> None:
            nonlocal previous_thumb, previous_size, width, height
            nonlocal static_since, last_sent_at, reported_capture_mode
            nonlocal last_frame_sent_at, failures, acked_seq
            nonlocal stats_window_started, stat_captured, stat_sent, stat_skipped
            nonlocal stat_capture_ms, stat_encode_ms, stat_encode_lock_wait_ms, stat_send_ms, stat_bytes

            forced = capture_seq > acked_seq or frame_tick - last_frame_sent_at >= 10.0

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

            (is_static, thumb, source_size, data, out_w, out_h), lock_wait_ms, encode_ms = (
                await self._encode_capture_timed(_prepare_frame)
            )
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
                acked_seq = max(acked_seq, capture_seq)
                raw_h, raw_w = source_size
                if frame_capture_mode != "host_shm":
                    display_state["display"] = (raw_w, raw_h)
                display_state["sent_frame"] = (out_w, out_h)
                failures = 0
                send_ms = (perf_counter() - t_send0) * 1000.0
                previous_thumb, previous_size = thumb, source_size
                last_sent_at = last_frame_sent_at = perf_counter()
                stat_sent += 1
                stat_encode_ms += encode_ms
                stat_encode_lock_wait_ms += lock_wait_ms
                stat_send_ms += send_ms
                stat_bytes += len(data)

            now_stats = perf_counter()
            if stat_captured > 0 and now_stats - stats_window_started >= LIVE_STATS_INTERVAL_SECONDS:
                payload_stats = {
                    "type": "live.stats",
                    "capture_ms": round(stat_capture_ms / stat_captured, 1),
                    "encode_ms": round(stat_encode_ms / stat_sent, 1) if stat_sent else 0.0,
                    "encode_lock_wait_ms": round(stat_encode_lock_wait_ms / stat_sent, 1) if stat_sent else 0.0,
                    "send_ms": round(stat_send_ms / stat_sent, 1) if stat_sent else 0.0,
                    "captured": stat_captured,
                    "sent": stat_sent,
                    "skipped_static": stat_skipped,
                    "avg_kb": round((stat_bytes / stat_sent) / 1024.0, 1) if stat_sent else 0.0,
                }
                await send(json.dumps(payload_stats))
                self.logger.info(
                    "live stats node_id=%s mode=%s capture_ms=%.1f encode_ms=%.1f encode_lock_wait_ms=%.1f send_ms=%.1f sent=%s/%s skipped=%s avg_kb=%.1f",
                    node_id, frame_capture_mode, payload_stats["capture_ms"], payload_stats["encode_ms"],
                    payload_stats["encode_lock_wait_ms"], payload_stats["send_ms"], stat_sent, stat_captured,
                    stat_skipped, payload_stats["avg_kb"],
                )
                stats_window_started = now_stats
                stat_captured = stat_sent = stat_skipped = stat_bytes = 0
                stat_capture_ms = stat_encode_ms = stat_encode_lock_wait_ms = stat_send_ms = 0.0

        in_flight: asyncio.Task[None] | None = None
        try:
            while True:
                tick = perf_counter()
                host_capturer = self._active_host_shm_capturer()
                raw_available = capturer is not None and tick >= raw_retry_after
                capture_mode = "host_shm" if host_capturer is not None else ("raw" if raw_available else "fallback_png")
                interval = 1.0 / (min(fps, 2.0) if host_capturer is None and not raw_available else fps)
                capture_seq = live_inputs.input_seq
                try:
                    t_cap0 = perf_counter()
                    view: np.ndarray | None = None
                    pixel_format: int | None = None
                    order = "bgr"
                    if host_capturer is not None:
                        try:
                            async with self._capture_gate.shared(), self._node_capture_lock(node_id):
                                async with asyncio.timeout(max(host_capturer.timeout_seconds + 1.0, 1.5)):
                                    live_capture = getattr(host_capturer, "capture_live_frame", None)
                                    if callable(live_capture):
                                        view = await live_capture(node_id, max_edge)
                                        pixel_format = None
                                        order = "bgr"
                                    else:
                                        raw = await host_capturer.capture_raw(node_id)
                                        view, _, _, pixel_format = decode_raw_screencap_view(raw)
                                        order = "rgb"
                            capture_mode = "host_shm"
                            first_raw_succeeded = True
                        except (HostShmCaptureError, OSError, TimeoutError, ValueError, RuntimeError, cv2.error):
                            pass
                    if view is None and capturer is not None and tick >= raw_retry_after:
                        try:
                            # First frame allows extra time for cold `adb start-server` bootstrap on Windows.
                            raw_timeout = 12.0 if not first_raw_succeeded else 4.5
                            async with self._capture_gate.shared(), self._node_capture_lock(node_id):
                                async with asyncio.timeout(raw_timeout):
                                    raw = await capturer.capture_raw(node_id)
                                view, _, _, pixel_format = decode_raw_screencap_view(raw)
                            first_raw_succeeded = True
                            order = "rgb" if pixel_format == 3 else "rgba"
                            capture_mode = "raw"
                        except (NotImplementedError, OSError, TimeoutError, ValueError, RuntimeError) as raw_error:
                            self.logger.debug(
                                "live raw capture unavailable node_id=%s, switching to fallback_png: %s",
                                node_id,
                                raw_error,
                            )
                            capture_mode = "fallback_png"
                            raw_retry_after = perf_counter() + 5.0
                    if view is None:
                        view = await self._capture_live_fallback(node_id, session_id=session_id)
                        pixel_format = None
                        order = "bgr"
                        capture_mode = "fallback_png"
                        interval = max(interval, 0.5)
                    capture_ms = (perf_counter() - t_cap0) * 1000.0
                    if in_flight is not None:
                        await in_flight
                        in_flight = None
                    if static_since is not None:
                        await process_and_send(view, pixel_format, order, capture_mode, capture_ms, tick, capture_seq)
                    else:
                        in_flight = asyncio.create_task(
                            process_and_send(view, pixel_format, order, capture_mode, capture_ms, tick, capture_seq)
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
                await asyncio.sleep(max(0.0, tick + interval - perf_counter()))
                now = perf_counter()
                if (static_since is not None and now - static_since >= 1.5 and now < tick + 0.5
                        and live_inputs.input_seq == acked_seq):
                    live_inputs.wake_event.clear()
                    try:
                        await asyncio.wait_for(live_inputs.wake_event.wait(), tick + 0.5 - now)
                    except TimeoutError:
                        pass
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
        async with self._capture_gate.shared():
            png_bytes = await self._capture_temporary_png(node_id, screenshot_name)
            if png_bytes is None:
                raise ValueError("live screenshot was not moved to temp")
            image = await self._encode_capture(cv2.imdecode, np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("live screenshot could not be decoded")
        return image

    async def _capture_temporary_png(
        self, node_id: int, screenshot_name: str, *, status: dict[str, Any] | None = None,
    ) -> bytes | None:
        async with self._disk_capture_lock:
            return await self._capture_temporary_png_locked(node_id, screenshot_name, status=status)

    async def _shielded_move_shared_screenshot(self, screenshot_name: str) -> bool:
        move = asyncio.create_task(self.commands.move_shared_screenshot_to_temp(screenshot_name))
        try:
            return await asyncio.shield(move)
        except asyncio.CancelledError:
            try:
                await move
            except (OSError, ValueError, RuntimeError) as error:
                self.logger.warning("cancelled screenshot move failed screenshot_name=%s: %s", screenshot_name, error)
            raise

    async def _capture_temporary_png_locked(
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
            await self._capture_shared_png(node_id, screenshot_name, status["capture_details"] if status is not None else {})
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
        channel = self._command_channel(message)
        if pending is not None and pending.channel != channel:
            raise IdempotencyConflictError("idempotency key reused with different command or payload")
        fingerprint = None
        if message is not None and channel == "command":
            fingerprint = self._command_fingerprint(str(message.get("command") or ""), message["payload"])
            if pending is not None and pending.fingerprint != fingerprint:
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
            priority = (self._command_priority(message, capture=isinstance(command_queue, _CaptureCommandQueue))
                        if message is not None else COMMAND_PRIORITY_LIVE + 1)
            command_queue.put_nowait((priority, next(self._command_sequence), message))
        else:
            command_queue.put_nowait(message)
        if operation_key is not None:
            if pending is None:
                self._pending_commands[operation_key] = PendingCommand(channel, asyncio.Event(), fingerprint=fingerprint)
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
    def _command_priority(message: dict[str, Any], *, capture: bool = False) -> int:
        command = str(message.get("command") or "")
        if command == "screenshot_inspect":
            return COMMAND_PRIORITY_INSPECTION
        if command == "capture_live_preview":
            return COMMAND_PRIORITY_NORMAL if capture else COMMAND_PRIORITY_LIVE
        return COMMAND_PRIORITY_LIVE if capture else COMMAND_PRIORITY_NORMAL

    @staticmethod
    def _command_channel(message: dict[str, Any] | None) -> str:
        command = str(message.get("command") or "") if isinstance(message, dict) else ""
        if command in PROXY_COMMANDS:
            return "proxy"
        if command in {"screenshot", "screenshot_inspect", "capture_preview", "capture_live_preview", "publish_screenshot_preview"}:
            return "capture"
        if command in QUERY_COMMANDS:
            return "query"
        return "command"

    async def _command_worker(self, websocket: Any, command_queue: Any) -> None:
        managed = self._connection_supervisor
        default_name = "command_worker" if isinstance(command_queue, asyncio.PriorityQueue) else "proxy_command_worker"
        worker_name = getattr(self, "_worker_channels", {}).get(id(command_queue), default_name)
        if worker_name == "command_worker" and isinstance(command_queue, asyncio.PriorityQueue):
            await self._control_command_worker(websocket, command_queue)
            return
        progress = None if managed is None else managed.progress(worker_name)
        while True:
            if progress is not None:
                progress.idle()
            queued_item = await command_queue.get()
            message = queued_item[2] if isinstance(queued_item, tuple) and len(queued_item) == 3 else queued_item
            if message is None:
                return
            if progress is not None:
                remaining = self._deadline_remaining_seconds(message)
                progress.advance(budget=max(0, remaining or 0) + 15, queue_depth=command_queue.qsize(),
                                 detail="executing command")
            try:
                await self._process_command_message(websocket, message)
            except asyncio.CancelledError:
                if managed is not None:
                    try:
                        async with asyncio.timeout(2):
                            await self._send_json(websocket, self._rejected_command_result(message, "command worker restarted"))
                    except (OSError, TimeoutError, WebSocketException) as error:
                        self.logger.warning("could not send command cancellation: %s", error)
                raise

    @staticmethod
    def _control_command_node(message: dict[str, Any]) -> int | None:
        command = str(message.get("command") or "")
        payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
        if command in {"globalsetting", "quitall", "delete_all_temp_files", "adb_restart", "sort_window"}:
            return None
        if command in OPS_COMMANDS:
            return None
        if command == "config_guard_mutate":
            node_ids = payload.get("node_ids")
            if isinstance(node_ids, list) and len(node_ids) == 1 and type(node_ids[0]) is int and node_ids[0] >= 0:
                return node_ids[0]
            return None
        node_id = payload.get("node_id")
        return node_id if type(node_id) is int and node_id >= 0 else None

    async def _control_command_worker(self, websocket: Any, command_queue: asyncio.PriorityQueue) -> None:
        managed = self._connection_supervisor
        progress = None if managed is None else managed.progress("command_worker")
        deferred: list[tuple[int, int, dict[str, Any] | None]] = []
        in_flight: dict[asyncio.Task, tuple[dict[str, Any], int | None, str, int]] = {}
        in_flight_nodes: set[int | None] = set()
        in_flight_keys: set[str] = set()
        entered: set[int] = set()
        reader: asyncio.Task | None = None

        async def run(message: dict[str, Any], sequence: int) -> None:
            entered.add(sequence)
            await self._process_command_message(websocket, message)

        try:
            while True:
                for task, (_, node, key, sequence) in tuple(in_flight.items()):
                    if task.done():
                        task.result()
                        del in_flight[task]
                        entered.remove(sequence)
                        in_flight_nodes.remove(node)
                        in_flight_keys.remove(key)
                        command_queue.task_done()
                if reader is not None and reader.done():
                    deferred.append(reader.result())
                    reader = None

                # Stop reading at a barrier or stop marker; drain earlier nodes first.
                while None not in in_flight_nodes and len(in_flight) < CONTROL_COMMAND_CONCURRENCY:
                    for i, (_, sequence, message) in enumerate(deferred):
                        node = self._control_command_node(message) if message is not None else None
                        if node is None:
                            break
                        key = self._command_operation_key(message)
                        if node not in in_flight_nodes and key not in in_flight_keys:
                            break
                    else:
                        if len(deferred) >= CONTROL_COMMAND_DEFERRED_LIMIT or reader is not None:
                            break
                        if command_queue.empty():
                            reader = asyncio.create_task(command_queue.get())
                            break
                        deferred.append(command_queue.get_nowait())
                        continue

                    if node is None and (i or in_flight):
                        break
                    deferred.pop(i)
                    if message is None:
                        command_queue.task_done()
                        return
                    key = self._command_operation_key(message)
                    task = asyncio.create_task(run(message, sequence))
                    in_flight[task] = (message, node, key, sequence)
                    in_flight_nodes.add(node)
                    in_flight_keys.add(key)

                if progress is not None:
                    if in_flight:
                        remaining = max(self._deadline_remaining_seconds(message) or 0
                                        for message, *_ in in_flight.values())
                        progress.advance(budget=max(0, remaining) + 15, queue_depth=command_queue.qsize() + len(deferred),
                                         detail="executing control commands")
                    else:
                        progress.idle()
                waiting = set(in_flight)
                if reader is not None:
                    waiting.add(reader)
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
                if not reader.cancelled():
                    deferred.append(reader.result())
            for task in in_flight:
                task.cancel()
            await asyncio.gather(*in_flight, return_exceptions=True)
            unsent: list[dict[str, Any]] = []
            for task, (message, _, key, sequence) in in_flight.items():
                command_queue.task_done()
                if sequence not in entered:
                    self._finish_pending_command(key)
                if task.cancelled() or task.exception() is not None:
                    unsent.append(message)
            while not command_queue.empty():
                deferred.append(command_queue.get_nowait())
            for _, _, message in deferred:
                command_queue.task_done()
                if message is not None:
                    self._finish_pending_command(self._command_operation_key(message))
                    unsent.append(message)
            if managed is not None and unsent:
                try:
                    async with asyncio.timeout(2):
                        for message in unsent:
                            await self._send_json(websocket, self._rejected_command_result(message, "command worker restarted"))
                except (OSError, TimeoutError, WebSocketException) as error:
                    self.logger.warning("could not send control command cancellation: %s", error)

    def _effective_inspect_concurrency(self) -> int:
        live = self._live_stream_task
        return 1 if live is not None and not live.done() else CAPTURE_INSPECT_CONCURRENCY

    async def _capture_command_worker(self, websocket: Any, capture_queue: _CaptureCommandQueue) -> None:
        managed = self._connection_supervisor
        progress = None if managed is None else managed.progress("capture_command_worker")
        deferred: list[tuple[int, int, dict[str, Any] | None]] = []
        in_flight: dict[asyncio.Task, tuple[dict[str, Any], int | None, str, int]] = {}
        in_flight_inspect: set[asyncio.Task] = set()
        in_flight_other: asyncio.Task | None = None
        in_flight_nodes: set[int] = set()
        in_flight_keys: set[str] = set()
        entered: set[int] = set()

        def target(message: dict[str, Any]) -> int | None:
            try:
                return int(message["payload"].get("node_id") or 0)
            except (ValueError, TypeError, OverflowError):
                return None  # The command handler reports an invalid node ID.

        def dispatchable(item: tuple[int, int, dict[str, Any] | None]) -> bool:
            message = item[2]
            if message is None:
                return not in_flight and not deferred
            if message["command"] == "screenshot_inspect":
                if len(in_flight_inspect) >= self._effective_inspect_concurrency():
                    return False
            elif in_flight_other is not None:
                return False
            return target(message) not in in_flight_nodes and self._command_operation_key(message) not in in_flight_keys

        async def run(message: dict[str, Any], sequence: int) -> None:
            entered.add(sequence)
            await self._process_command_message(websocket, message)

        try:
            while True:
                for task, (_, node_id, key, seq) in tuple(in_flight.items()):
                    if task.done():
                        task.result()
                        del in_flight[task]
                        entered.remove(seq)
                        capture_queue.task_done()
                        in_flight_keys.remove(key)
                        if node_id is not None:
                            in_flight_nodes.remove(node_id)
                        if task is in_flight_other:
                            in_flight_other = None
                        else:
                            in_flight_inspect.remove(task)
                top = capture_queue.peek()
                ready = min((item for item in deferred if dispatchable(item)), default=None)
                # Prefer the queue head to a buffered request only if its priority is higher.
                if top is not None and (ready is None or top < ready):
                    if dispatchable(top):
                        ready = capture_queue.get_nowait()
                    elif (len(deferred) < CAPTURE_DEFERRED_LIMIT and top[2] is not None
                          and (in_flight_other is None or len(in_flight_inspect) < self._effective_inspect_concurrency())):
                        deferred.append(capture_queue.get_nowait())
                        continue
                    elif ready is not None:
                        deferred.remove(ready)
                elif ready is not None:
                    deferred.remove(ready)

                if ready is not None:
                    _, seq, message = ready
                    if message is None:
                        capture_queue.task_done()
                        return
                    task = asyncio.create_task(run(message, seq))
                    node_id, key = target(message), self._command_operation_key(message)
                    in_flight[task] = (message, node_id, key, seq)
                    in_flight_keys.add(key)
                    if node_id is not None:
                        in_flight_nodes.add(node_id)
                    if message["command"] == "screenshot_inspect":
                        in_flight_inspect.add(task)
                    else:
                        in_flight_other = task
                    continue

                if progress is not None:
                    depth = capture_queue.qsize() + len(deferred)
                    if in_flight:
                        remaining = max(self._deadline_remaining_seconds(message) or 0
                                        for message, *_ in in_flight.values())
                        progress.advance(budget=max(0, remaining) + 15, queue_depth=depth, detail="executing capture commands")
                    else:
                        progress.idle()
                waiting = set(in_flight)
                live = self._live_stream_task
                if in_flight_inspect and live is not None and not live.done():
                    waiting.add(live)
                if in_flight_other is None or len(in_flight_inspect) < self._effective_inspect_concurrency():
                    # A new higher-priority item can be dispatchable even with a full deferred buffer.
                    capture_queue.changed.clear()
                    queue_ready = asyncio.create_task(capture_queue.changed.wait())
                    try:
                        await asyncio.wait(waiting | {queue_ready}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        queue_ready.cancel()
                        await asyncio.gather(queue_ready, return_exceptions=True)
                else:
                    await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in in_flight:
                task.cancel()
            await asyncio.gather(*in_flight, return_exceptions=True)
            unsent = []
            for task, (message, _, key, seq) in in_flight.items():
                capture_queue.task_done()
                if seq not in entered:
                    self._finish_pending_command(key)
                if task.cancelled() or task.exception() is not None:
                    unsent.append(message)
            for _, _, message in deferred:
                capture_queue.task_done()
                if message is not None:
                    self._finish_pending_command(self._command_operation_key(message))
                    unsent.append(message)
            if managed is not None and unsent:
                try:
                    async with asyncio.timeout(2):
                        for message in unsent:
                            await self._send_json(websocket, self._rejected_command_result(message, "command worker restarted"))
                except (OSError, TimeoutError, WebSocketException) as error:
                    self.logger.warning("could not send capture command cancellation: %s", error)

    def _finish_pending_command(self, operation_key: str) -> None:
        if (pending := self._pending_commands.get(operation_key)) is not None:
            pending.count -= 1
            if pending.count == 0:
                del self._pending_commands[operation_key]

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
            "[maintenance or proxy operation]" if command in PROXY_COMMANDS or command in OPS_COMMANDS
            else {"node_id": payload.get("node_id")} if command == "login_locator_test"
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
            token = self._current_command_status.set(command_status)
            try:
                return await self._handle_command(command, payload)
            finally:
                self._current_command_status.reset(token)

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
                    "[maintenance result]" if command in OPS_COMMANDS or command in CONFIG_GUARD_COMMANDS or command in UI_QUERY_COMMANDS
                    else _safe_log_value(result),
                )
        except Exception as error:
            execution_error = error
            duration_ms = round((perf_counter() - started_monotonic) * 1000, 2)
            reason = _capture_reason(error) if command in CAPTURE_COMMANDS else None
            severe = reason in (None, "upload_auth_failed", "capture_internal_error")
            node_id = payload.get("node_id")
            self.logger.log(
                logging.ERROR if severe else logging.DEBUG,
                "command failed request_id=%s command=%s duration_ms=%s error=%s",
                request_id, command, duration_ms, error, exc_info=severe,
                extra={"node_id": node_id, "error_code": f"{command}:{node_id}:{reason}"} if reason else {},
            )
            result_message = {
                "type": "command.result",
                "request_id": request_id,
                "ok": False,
                "error": str(error),
            }
            if reason:
                result_message["error_code"] = reason
            if isinstance(error, ConfigGuardError):
                result_message.update(error_code=error.error_code, vm_touched=error.vm_touched)
            elif (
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
            if operation_key is not None:
                self._finish_pending_command(operation_key)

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
            node_id = payload.get("node_id")
            self.logger.error(
                "command result send failed request_id=%s command=%s error=%s",
                request_id,
                command,
                error,
                exc_info=True,
                extra={"error_code": "command_result_send_failed", "node_id": node_id if type(node_id) is int else None},
            )
            raise error from send_error

        if result_message.get("ok"):
            success_log("command.result sent request_id=%s command=%s ok=True", request_id, command)
        else:
            (self.logger.debug if command in CAPTURE_COMMANDS else self.logger.warning)(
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
                self._maintain_inspect_frame_cache()
                async with asyncio.timeout(10):
                    await self._send_heartbeat(websocket)
                if self._control_supervisor is not None:
                    self._control_supervisor.progress("control_connection").advance(
                        wait=30, budget=20, detail="control heartbeat sent",
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.logger.warning("heartbeat send failed error=%s", error, exc_info=True)
                raise
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def _forward_diagnostics(self, websocket: Any, progress: Progress) -> None:
        while True:
            progress.advance(budget=10, queue_depth=self._diagnostics.depth(), detail="sending diagnostic batch")
            if (batch := self._diagnostics.batch()) is not None:
                async with asyncio.timeout(5):
                    await self._send_json(websocket, {"type": "core.diagnostics.batch", "payload": batch})
            progress.advance(wait=1, queue_depth=self._diagnostics.depth(), detail="waiting for diagnostic work or ACK")
            await asyncio.sleep(1)

    async def _handle_ops_restart(self, websocket: Any, message: dict[str, Any]) -> None:
        component = message["payload"].get("component")
        deadline = self._deadline_remaining_seconds(message)
        if deadline is not None and deadline <= 0:
            await self._send_json(websocket, self._rejected_command_result(message, "command deadline exceeded"))
            return
        fingerprint = self._command_fingerprint(message["command"], message["payload"])
        if self._command_operation_key(message) in self._pending_commands:
            raise IdempotencyConflictError("idempotency key already in use by a pending command")
        if (cached := self._cached_command_result(message, fingerprint)) is not None:
            await self._send_json(websocket, {**cached, "request_id": message["request_id"]})
            return
        if component == "process":
            reason = await self._process_restart_refusal()
            result = {"type": "command.result", "request_id": message["request_id"],
                      "idempotency_key": message["idempotency_key"], "ok": True,
                      "payload": {"accepted": reason is None, "reason": reason}}
            await self._send_json(websocket, result)
            self._cache_command_result(message, fingerprint, result)
            if reason is None:
                self.process_restart_requested = True
                self._stopped.set()
            return
        owner = next((supervisor for supervisor in (self._control_supervisor, self._connection_supervisor)
                      if isinstance(component, str) and supervisor is not None and supervisor.restartable(component)), None)
        accepted = owner is not None and owner.can_restart(component)
        result = {
            "type": "command.result", "request_id": message["request_id"],
            "idempotency_key": message["idempotency_key"], "ok": True,
            "payload": {"accepted": accepted, "unknown": owner is None},
        }
        await self._send_json(websocket, result)
        self._cache_command_result(message, fingerprint, result)
        if accepted:
            owner.restart(component)

    async def _process_restart_refusal(self):
        eligible = ("verified", "not_required")
        if self.test_mode or not self.supervised:
            return "目标 Core 未由受控监督器启动"
        if await asyncio.to_thread(probe_job_breakaway) not in eligible:
            return "Core 虚拟机启动路径未通过 Breakaway 核验"
        if self.config.ops.performance_mode.enabled:
            result = await self.runtime.kit().probe()
            if result["job_breakaway_verified"] not in eligible or result["verified_runtime_mode"] not in ("stock", "vulkan"):
                return "Vulkan SVC 启动路径或归属未通过核验"
        try:
            if await self.runtime.unknown_vms():
                return "存在归属不明的运行中 VM"
        except (CommandExecutionError, OSError, ValueError):
            return "无法核对运行中 VM 的进程归属"
        if self.ops._active or self.ops.gate.pending or self.ops.gate._regular or self.ops.host_locked:
            return "Core 正在启动实例或执行维护，请稍后重试"
        return None

    async def _proxy_status_loop(self, websocket: Any, bridge: ProxyBridge) -> None:
        while True:
            bridge.updated.clear()
            await self._send_json(websocket, {"type": "core.proxy.status", "payload": await bridge.status()})
            try:
                await asyncio.wait_for(bridge.updated.wait(), timeout=5)
            except TimeoutError:
                continue

    async def _refresh_host_memory(self, non_idle_count: int) -> None:
        self._host_memory_snapshot = await asyncio.to_thread(host_memory_snapshot, non_idle_count)
        self._host_memory_sample_seq += 1

    async def _send_heartbeat(self, websocket: Any) -> None:
        now = perf_counter()
        disk_boot_reports = []
        if not self.test_mode and now >= self._next_vm_ownership_probe:
            # Gate changes also send heartbeats; share one probe per interval.
            self._next_vm_ownership_probe = now + HEARTBEAT_INTERVAL_SECONDS
            if self.host_shm_capturer is not None:
                await asyncio.to_thread(self.host_shm_capturer.reclaim_idle_sessions)
            self._unknown_running_vms = None
            try:
                async with asyncio.timeout(5):
                    self._unknown_running_vms = await self.ops.runtime.unknown_vms()
            except (CommandExecutionError, OSError, TimeoutError, ValueError) as error:
                self.logger.debug("VM ownership probe failed: %s", error)
            await self._refresh_host_memory(self.ops.runtime.running_vm_count)
            disk_boot_reports = await self.ops.disks.boot_reports()
        if not self.test_mode:
            self._host_cpu_percent = self._host_cpu_sampler.sample()
        subsystems = []
        for supervisor in (self._control_supervisor, self._connection_supervisor):
            if supervisor is not None:
                subsystems.extend(supervisor.snapshots())
        if self._control_supervisor is None:
            subsystems.extend((self._capture_progress.snapshot(), self._affinity_progress.snapshot()))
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
                "last_boot_flow": None if self.test_mode else self.last_boot_flow_status,
                "test_mode": self.test_mode,
                "subsystems": subsystems,
                **({"launch_gate": self.ops.gate.state} if not self.test_mode else {}),
                "hide_window_active": not self.test_mode and self.ops.maintenance_hidden,
                **({"toolkit_probe": self.ops.toolkit_probe} if self.ops.toolkit_probe else {}),
                "job_breakaway_verified": self._job_breakaway(),
                "unknown_running_vms": self._unknown_running_vms,
                "host_memory": None if self.test_mode else self._host_memory_snapshot,
                **({"host_memory_sample_seq": self._host_memory_sample_seq}
                   if not self.test_mode and self._host_memory_snapshot is not None else {}),
                "host_cpu_percent": None if self.test_mode else self._host_cpu_percent,
                "disk_boot_reports": disk_boot_reports,
            },
        })
        self.logger.debug("heartbeat sent")

    def _job_breakaway(self):
        svc = (self.ops.toolkit_probe or {}).get("job_breakaway_verified", "blocked")
        vm = self._breakaway_status
        enabled = self.config.ops.performance_mode.enabled
        return {"status": "blocked" if enabled and svc == "blocked" else vm,
                "core_vm_launch": vm, "start_runtime_svc": svc if self.config.ops.toolkit_dir else "not_configured"}

    def _capabilities(self) -> dict[str, Any]:
        if self.test_mode:
            return {
                "test_mode": True,
                "read_only_commands": list(READ_ONLY_TEST_COMMANDS),
                "skipped_commands": sorted(SKIPPED_TEST_COMMANDS),
            }
        return {
            **({"proxy_gateway": True} if self.proxy_bridge is not None else {}),
            **self.ops.capabilities(),
            "vm_config_guard": True,
            "headless_shared_system_vmdk": True,
            "vm_config_guard_edit": True,
            "vm_config_guard_rename": True,
            "guest_memory_monitor": True,
            "script_config": True,
            "script_trace": True,
            "script_runtime_signals": True,
            "ui_snapshot": True,
            "login_locator_test": True,
            "boot_relogin": True,
            "ops_manual_decision": True,
            "preview_upload": "http",
            "local_detection": True,
            "live_stream": "ws",
            "live_input": True,
            "live_input_text": True,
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
                    "runtime_detection_mode": self.config.ops.runtime_detection_mode,
                    **({"vm_config_guard_enabled": self.config.ops.vm_config_guard_enabled} if not self.test_mode else {}),
                    **({"headless_shared_system_vmdk_enabled": self.config.ops.headless_shared_system_vmdk_enabled}
                       if not self.test_mode else {}),
                },
            })
            if not self.test_mode and self.config.ops.toolkit_dir and self.ops.toolkit_probe is None:
                async def refresh():
                    kit = self.runtime.kit()
                    probe = await kit.probe()
                    current = self.runtime.kit()
                    if (current.root, current.install) == (kit.root, kit.install):
                        self.ops.toolkit_probe = probe

                asyncio.create_task(refresh())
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
            and "ops" not in payload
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
            previous_boot_mode = self.config.ops.boot_flow.mode
            previous_assisted = self._is_script_assisted()
            for key in ("paths", "global_settings", "cpu_affinity_enabled", "auto_restart"):
                if key in payload:
                    next_raw[key] = payload[key]
            if "ops" in payload:
                ops_payload = payload["ops"]
                if isinstance(ops_payload, dict):
                    current_ops = next_raw["ops"]
                    mode = ops_payload.get("performance_mode")
                    if isinstance(mode, dict):
                        ops_payload = {**ops_payload, "performance_mode": {**current_ops["performance_mode"], **mode}}
                    boot_flow = ops_payload.get("boot_flow")
                    if isinstance(boot_flow, dict):
                        ops_payload = {**ops_payload, "boot_flow": {**current_ops.get("boot_flow", {}), **boot_flow}}
                    ops_payload = {**current_ops, **ops_payload}
                next_raw["ops"] = ops_payload
            next_config = parse_core_agent_config(next_raw)
            changed_paths = (next_config.paths != self.config.paths or
                             next_config.ops.toolkit_dir != self.config.ops.toolkit_dir)
            if changed_paths and not self.test_mode and (
                    self.ops._active or self.ops.gate.pending or self.ops.gate._regular or self.ops.host_locked
                    or self.runtime.launch_lock.locked()):
                raise ValueError("维护或启动期间禁止更换模拟器路径和工具包")
            if not self.test_mode:
                self._persist_config_cache(next_config)
            else:
                self.logger.info("test-mode config update applied in memory only")
            if changed_paths or next_config.ops.launch_mode != self.config.ops.launch_mode:
                self._clear_adb_serial_caches(reset_server_cooldown=True)
                self.runtime._boot_cache.clear()
                if changed_paths:
                    self.runtime.headless_nodes.clear()
            self.config = next_config
            if self.host_shm_capturer is not None and (changed_paths or not next_config.ops.performance_mode.enabled):
                self.host_shm_capturer.close()
                self.host_shm_capturer = None
            if changed_paths or not next_config.ops.memory_pressure_patrol_enabled:
                self._cancel_memory_patrol()
            self._boot_flow_match_context = payload.get("boot_flow_match_context")
            if previous_boot_mode == "managed" and next_config.ops.boot_flow.mode != "managed":
                self._cancel_boot_flows()
            assisted = self._is_script_assisted()
            if not self.test_mode and (
                previous_assisted != assisted
                or (previous_boot_mode == "managed" and next_config.ops.boot_flow.mode != "managed" and assisted)
            ):
                if assisted or next_config.ops.boot_flow.mode == "managed":
                    task = asyncio.create_task(self._schedule_signal_watches_for_running_nodes())
                    self._signal_watch_refresh_tasks.add(task)
                    task.add_done_callback(self._signal_watch_refresh_tasks.discard)
                else:
                    self._cancel_signal_watches()
            if changed_paths:
                self._vbox_pids.invalidate()
                self._invalidate_all_inspect_cache()
                self.ops.toolkit_probe = None
                self.ops._gates.clear()
                if self.config_guard is not None:
                    self.config_guard.set_install_dir(Path(next_config.paths.ldconsole.strip('"')).parent)
            self._redact.add_config(next_config)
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
        for key in ("paths", "global_settings", "cpu_affinity_enabled", "auto_restart", "ops"):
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
            self._retiring_affinity_tasks.add(task)
            task.add_done_callback(self._retiring_affinity_tasks.discard)
            task.cancel()
            self._affinity_progress.advance(budget=120, queue_depth=len(self._cpu_affinity_tasks))
            if not self._cpu_affinity_tasks:
                self._affinity_progress.idle(detail="waiting for emulator starts")

    def _cancel_all_cpu_affinity_tasks(self) -> None:
        for node_id in tuple(self._cpu_affinity_tasks):
            self._cancel_cpu_affinity_task(node_id)

    async def _start_memory_probe_command(self, websocket: Any, message: dict[str, Any]) -> None:
        if self._memory_probe_active:
            await self._send_json(websocket, self._rejected_command_result(message, "memory probe is already running"))
            return
        operation_key = self._command_operation_key(message)
        pending = self._pending_commands.get(operation_key)
        if pending is not None:
            error = ("idempotency key reused with different command or payload" if pending.channel != "command"
                     else "memory probe is already running")
            await self._send_json(websocket, self._rejected_command_result(message, error))
            return
        self._pending_commands[operation_key] = PendingCommand("command", asyncio.Event())
        self._memory_probe_active = True

        async def execute() -> None:
            try:
                await self._process_command_message(websocket, message)
            finally:
                self._memory_probe_active = False

        task = asyncio.create_task(execute(), name="memory-probe-command")
        self._memory_probe_tasks.add(task)

        def completed(done: asyncio.Task) -> None:
            self._memory_probe_tasks.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                self.logger.warning("memory_probe command task failed error_type=%s", type(error).__name__)

        task.add_done_callback(completed)

    async def _read_guest_memory_sample(self, node_id: int):
        raw_capturer = self._active_raw_capturer()
        if raw_capturer is not None and self.runtime.run is async_run_exec:
            try:
                output = await raw_capturer.run_exec_output(node_id, GUEST_MEMORY_SAMPLE_CMD, timeout=12.0)
            except AdbRawCaptureError as error:
                self.logger.debug("ADB TCP memory sample failed node_id=%s: %s", node_id, error)
            else:
                return parse_guest_memory_sample(output)
        adb = self.config.paths.adb.strip('"')
        serial = f"127.0.0.1:{5555 + 2 * node_id}"
        quiet = self.runtime._quiet(timeout=5, log_output=False)
        await self.runtime.run([adb, "connect", serial], **quiet)
        output = await self.runtime.run(
            [adb, "-s", serial, "shell", GUEST_MEMORY_SAMPLE_CMD], **self.runtime._quiet(timeout=12, log_output=False),
        )
        return parse_guest_memory_sample(str(output))

    def _read_vm_ram_size(self, node_id: int) -> int | None:
        kit = self.runtime.kit()
        log_path = find_vbox_log_path(
            node_id, headless_root=Path(kit.work) / "headless", install_dir=Path(kit.install),
        )
        summary = parse_vbox_log_memory_summary(log_path) if log_path is not None else None
        return summary.ram_size_mb if summary is not None else None

    async def _read_memory_probe_snapshot(self, node_id: int, semaphore: asyncio.Semaphore) -> dict[str, Any]:
        async with semaphore:
            generation = self._vbox_pids.generation(node_id)
            identity = await self._probe_identity(node_id)
            sample = await self._read_guest_memory_sample(node_id)
            pid = identity[0] if identity else await self.cpu_affinity.current_vbox_pid(node_id, self.commands.paths.ldconsole)
            if pid is None:
                raise RuntimeError("VM host process PID unavailable")
            host_ws_mib, host_cpu_seconds = await asyncio.to_thread(read_host_process_memory_cpu, pid)
            ram_size_mb = await asyncio.to_thread(self._read_vm_ram_size, node_id)
            if identity != await self._probe_identity(node_id) or generation != self._vbox_pids.generation(node_id):
                raise RuntimeError("VM changed during memory probe")
            return {
                "sample": sample,
                "pid": pid,
                "host_ws_mib": host_ws_mib,
                "host_cpu_seconds": host_cpu_seconds,
                "ram_size_mb": ram_size_mb,
            }

    async def _memory_probe(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.test_mode:
            raise ValueError("测试 Core 不支持内存体检")
        duration = payload.get("duration_seconds", 10)
        if type(duration) is not int or not 3 <= duration <= 30:
            raise ValueError("duration_seconds 必须为 3 到 30 的整数")
        raw_node_ids = payload.get("node_ids")
        if raw_node_ids is None or raw_node_ids == []:
            node_ids = await self.commands.get_running_list()
        elif (not isinstance(raw_node_ids, list)
              or any(type(node_id) is not int or node_id < 0 for node_id in raw_node_ids)):
            raise ValueError("node_ids 必须为非负整数列表")
        else:
            node_ids = list(dict.fromkeys(raw_node_ids))
        semaphore = asyncio.Semaphore(8)
        starts = await asyncio.gather(*(
            self._read_memory_probe_snapshot(node_id, semaphore) for node_id in node_ids
        ), return_exceptions=True)
        for node_id, start in zip(node_ids, starts):
            if not isinstance(start, BaseException) and start["pid"] is not None:
                self.memory_pressure_tracker.probe_rating(
                    diff_guest_memory_samples(None, start["sample"]), node_id=node_id, pid=start["pid"],
                    host_cpu_seconds=start["host_cpu_seconds"], now=perf_counter(),
                )
        await asyncio.sleep(duration)
        end_indexes = [index for index, start in enumerate(starts) if not isinstance(start, BaseException)]
        ends = await asyncio.gather(*(
            self._read_memory_probe_snapshot(node_ids[index], semaphore) for index in end_indexes
        ), return_exceptions=True)
        end_by_index = dict(zip(end_indexes, ends))
        items = []
        for index, node_id in enumerate(node_ids):
            start = starts[index]
            end = end_by_index.get(index)
            item = {
                "node_id": node_id, "ram_size_mb": None, "mem_avail_mb": None, "low_free_mb": None,
                "host_cpu_pct": None, "host_ws_mb": None, "d_maj_fault": None, "d_alloc_stall": None,
                "d_direct_scan": None, "d_kswapd_scan": None, "d_refault": None, "lmk_kills": None,
                "dmesg_wrapped": False, "rating": "unknown", "error": None,
            }
            if isinstance(start, BaseException):
                item["error"] = str(start) or type(start).__name__
            elif isinstance(end, BaseException):
                item["ram_size_mb"] = start["ram_size_mb"]
                item["error"] = str(end) or type(end).__name__
            elif (start["pid"] is not None or end["pid"] is not None) and start["pid"] != end["pid"]:
                item["error"] = "探测期间虚拟机重启，样本已失效"
            else:
                sample_delta = diff_guest_memory_samples(start["sample"], end["sample"])
                cpu = self.memory_pressure_tracker.probe_rating(
                    sample_delta, node_id=node_id, pid=end["pid"],
                    host_cpu_seconds=end["host_cpu_seconds"], now=perf_counter(),
                )
                item.update({
                    "ram_size_mb": end["ram_size_mb"],
                    "mem_avail_mb": sample_delta.mem_available_mib,
                    "low_free_mb": sample_delta.low_free_mib,
                    "host_cpu_pct": cpu["host_cpu_pct"],
                    "host_ws_mb": end["host_ws_mib"],
                    "d_maj_fault": sample_delta.d_pgmajfault,
                    "d_alloc_stall": sample_delta.d_alloc_stall,
                    "d_direct_scan": sample_delta.d_direct_scan,
                    "d_kswapd_scan": sample_delta.d_kswapd_scan,
                    "d_refault": sample_delta.d_workingset_refault,
                    "lmk_kills": sample_delta.lmk_kills,
                    "dmesg_wrapped": sample_delta.dmesg_wrapped,
                    "rating": cpu["rating"],
                })
            items.append(item)
        return {
            "core_id": self.config.core_id,
            "duration_seconds": duration,
            "probed_at": datetime.now(timezone.utc).isoformat(),
            "node_count": len(items),
            "items": items,
        }

    async def _sample_memory_pressure(self, node_id: int) -> None:
        if self.test_mode or not self.config.ops.memory_pressure_patrol_enabled:
            return
        generation = self._vbox_pids.generation(node_id)
        try:
            pid = await self._vbox_pids.get(node_id)
        except (CommandExecutionError, OSError, TimeoutError, ValueError) as error:
            self.logger.debug("memory patrol PID lookup failed node_id=%s: %s", node_id, error)
            pid = None
        if generation != self._vbox_pids.generation(node_id):
            return
        if pid is None:
            return
        identity = await self._probe_identity(node_id)
        if identity and identity[0] != pid:
            return
        sample = await self._read_guest_memory_sample(node_id)
        host_ws_mib, _ = await asyncio.to_thread(read_host_process_memory_cpu, pid)
        if identity != await self._probe_identity(node_id) or generation != self._vbox_pids.generation(node_id):
            return
        update = self.memory_pressure_tracker.update(
            node_id, pid, sample,
            memory_trim_applied=self._memory_trim_by_node.get(node_id), host_ws_mib=host_ws_mib,
        )
        if update.should_alert:
            level = "CRITICAL" if update.pressure == "critical" else "WARNING"
            self._diagnostics.emit({
                "node_id": node_id, "level": level, "subsystem": "memory_pressure",
                "error_code": f"guest_memory_{update.pressure}",
                "message": (f"Guest memory pressure {update.pressure}: MemAvailable="
                            f"{update.delta.mem_available_mib} MiB, LowFree={update.delta.low_free_mib} MiB, "
                            f"allocstall={update.delta.d_alloc_stall}, direct_scan={update.delta.d_direct_scan}, "
                            f"lmk_kills={update.delta.lmk_kills}"),
            })

    def _schedule_memory_pressure_sample(self, node_id: int) -> None:
        if (self.test_mode or not self.config.ops.memory_pressure_patrol_enabled
                or node_id in self._memory_patrol_tasks):
            return

        async def sample() -> None:
            try:
                async with self._memory_patrol_slots:
                    await self._sample_memory_pressure(node_id)
            except Exception as error:
                self.logger.debug("memory patrol sample failed node_id=%s error_type=%s", node_id, type(error).__name__)
            finally:
                if self._memory_patrol_tasks.get(node_id) is asyncio.current_task():
                    del self._memory_patrol_tasks[node_id]

        task = asyncio.create_task(sample(), name=f"memory-pressure-{node_id}")
        self._memory_patrol_tasks[node_id] = task

    def _cancel_memory_patrol(self, node_id: int | None = None) -> tuple[asyncio.Task, ...]:
        if node_id is None:
            tasks = tuple(self._memory_patrol_tasks.values())
            self._memory_patrol_tasks.clear()
        else:
            task = self._memory_patrol_tasks.pop(node_id, None)
            tasks = () if task is None else (task,)
        for task in tasks:
            task.cancel()
        return tasks

    def _cancel_memory_run_retry(self, node_id: int) -> None:
        self._memory_run_retry_include_rotated.discard(int(node_id))
        task = self._memory_run_retry_tasks.pop(int(node_id), None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        for key, payload in tuple(self._pending_memory_run_logs.items()):
            if key[0] == int(node_id) and payload["parse_quality"] != "complete":
                self._pending_memory_run_logs.pop(key, None)

    def _queue_memory_run_summary(self, node_id: int, summary: Any) -> None:
        node_id, log_mtime_ns = int(node_id), int(summary.log_mtime_ns)
        complete = summary.parse_quality == "complete"
        if self._memory_run_log_mtimes.get(node_id) == log_mtime_ns:
            return
        key = (node_id, log_mtime_ns)
        pending = self._pending_memory_run_logs.get(key)
        if pending is not None:
            if pending["parse_quality"] == "complete" or not complete:
                return
        payload = {
            "node_id": int(node_id), "log_mtime_ns": int(summary.log_mtime_ns),
            "ram_size_mb": summary.ram_size_mb, "guest_phys_peak_mib": summary.guest_phys_peak_mib,
            "vbox_duration_sec": summary.vbox_duration_sec,
            **self.memory_pressure_tracker.run_summary(int(node_id)),
            "parse_quality": summary.parse_quality,
        }
        if payload["memory_trim_applied"] is None:
            payload["memory_trim_applied"] = self._memory_trim_by_node.get(int(node_id))
        self._pending_memory_run_logs[key] = payload
        if len(self._pending_memory_run_logs) > 64:
            self._pending_memory_run_logs.popitem(last=False)
        websocket = self._active_websocket
        if websocket is not None:
            self._schedule_memory_run_flush(websocket)

    def _on_vm_memory_log(self, node_id: int, summary: Any) -> None:
        if self.test_mode:
            return
        node_id = int(node_id)
        if self._memory_run_log_mtimes.get(node_id) == int(summary.log_mtime_ns):
            return
        if summary.parse_quality == "complete":
            self._cancel_memory_run_retry(node_id)
            self._queue_memory_run_summary(node_id, summary)
            return
        existing = self._memory_run_retry_tasks.get(node_id)
        if existing is not None and not existing.done():
            return
        allow_rotated = node_id in self._memory_run_retry_include_rotated

        async def retry() -> None:
            latest = summary
            deadline = asyncio.get_running_loop().time() + self.MEMORY_RUN_RETRY_WAIT_SECONDS
            try:
                while asyncio.get_running_loop().time() < deadline:
                    remaining = deadline - asyncio.get_running_loop().time()
                    await asyncio.sleep(min(self.MEMORY_RUN_RETRY_POLL_INTERVAL_SECONDS, remaining))
                    kit = self.runtime.kit()
                    exclude_mtime_ns = self._memory_run_log_mtimes.get(node_id)
                    candidate = await asyncio.to_thread(
                        find_best_vbox_log_summary,
                        node_id,
                        headless_root=Path(kit.work) / "headless",
                        install_dir=Path(kit.install),
                        include_rotated=allow_rotated,
                        exclude_mtime_ns=exclude_mtime_ns,
                    )
                    if candidate is not None and candidate.log_mtime_ns != exclude_mtime_ns:
                        latest = candidate
                        if candidate.parse_quality == "complete":
                            break
                self._queue_memory_run_summary(node_id, latest)
            finally:
                self._memory_run_retry_include_rotated.discard(node_id)
                if self._memory_run_retry_tasks.get(node_id) is asyncio.current_task():
                    self._memory_run_retry_tasks.pop(node_id, None)

        self._memory_run_retry_tasks[node_id] = asyncio.create_task(retry(), name=f"memory-run-retry-{node_id}")

    def _schedule_memory_run_flush(self, websocket: Any) -> None:
        async def flush() -> None:
            async with self._memory_run_flush_lock:
                while self._active_websocket is websocket and self._pending_memory_run_logs:
                    key, payload = next(iter(self._pending_memory_run_logs.items()))
                    try:
                        await self._send_json(websocket, {"type": "core.node.memory_run", "payload": payload})
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        self.logger.debug("VM memory run event send failed error_type=%s", type(error).__name__)
                        return
                    if payload["parse_quality"] == "complete":
                        self._memory_run_log_mtimes[key[0]] = key[1]
                    self._pending_memory_run_logs.pop(key, None)

        task = asyncio.create_task(flush(), name="memory-run-flush")
        self._memory_run_send_tasks.add(task)
        task.add_done_callback(self._memory_run_send_tasks.discard)

    async def _stop_cpu_affinity_tasks(self) -> None:
        self._cancel_all_cpu_affinity_tasks()
        if self._retiring_affinity_tasks:
            await asyncio.gather(*self._retiring_affinity_tasks, return_exceptions=True)
        self._affinity_progress.idle(detail="waiting for emulator starts")

    def _schedule_cpu_affinity(
        self,
        node_id: int,
        command: str,
        *,
        previous_pid: int | None = None,
        known_pid: int | None = None,
    ) -> dict[str, Any]:
        node_key = int(node_id)
        self._cancel_cpu_affinity_task(node_key)
        if not self.config.cpu_affinity_enabled:
            return CPUAffinityController.disabled_result(node_key)
        if self._control_supervisor is not None and self._affinity_progress.state != "healthy":
            self.logger.warning("startup tuning subsystem is unavailable node_id=%s", node_key)
            return CPUAffinityController.disabled_result(node_key)
        target_command_status = self._current_command_status.get()
        scheduled = CPUAffinityController.scheduled_result(node_key)
        self._affinity_progress.advance(budget=120, queue_depth=len(self._cpu_affinity_tasks) + 1, detail="applying CPU affinity")

        async def run_affinity() -> dict[str, Any]:
            current = asyncio.current_task()
            try:
                result = await self._apply_cpu_affinity(
                    node_key, command, previous_pid=previous_pid, known_pid=known_pid,
                )
                if current is None or self._cpu_affinity_tasks.get(node_key) is current:
                    self.last_cpu_affinity_status = {
                        **result,
                        "command": command,
                        "timestamp": self._timestamp(),
                    }
                    if target_command_status is not None:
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
                    self._affinity_progress.advance(budget=120, queue_depth=len(self._cpu_affinity_tasks))
                    if not self._cpu_affinity_tasks:
                        self._affinity_progress.idle(detail="waiting for emulator starts")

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
        known_pid: int | None = None,
    ) -> dict[str, Any]:
        if not self.config.cpu_affinity_enabled:
            return CPUAffinityController.disabled_result(node_id)
        try:
            apply_kwargs = {"previous_pid": previous_pid}
            if known_pid is not None:
                apply_kwargs["known_pid"] = known_pid
            result = await self.cpu_affinity.apply_after_start(
                node_id, self.commands.paths.ldconsole, **apply_kwargs,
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
        if command == "inspect_vbox_crash_logs":
            return await inspect_vbox_crash_logs(
                payload, test_mode=self.test_mode, kit=None if self.test_mode else self.runtime.kit(),
            )
        if command in CONFIG_GUARD_COMMANDS:
            if self.test_mode:
                raise ValueError("测试 Core 不允许读写真实雷电实例配置")
            return await self._handle_config_guard_command(command, payload)
        if command in SCRIPT_CONFIG_COMMANDS:
            if self.test_mode:
                raise ValueError("测试 Core 不允许读写客机脚本配置")
            return await self._handle_script_config_command(command, payload)
        if command == "ui_snapshot_capture":
            if self.test_mode:
                raise ValueError("测试 Core 不允许抓取客机界面快照")
            return await self._handle_ui_snapshot_command(payload)
        if command == "login_locator_test":
            if self.test_mode:
                raise ValueError("测试 Core 不允许实测登号定位器")
            return await self._handle_login_locator_test_command(payload)
        if command == "script_trace_read":
            if self.test_mode:
                raise ValueError("测试 Core 不允许读取客机脚本日志")
            return await self._handle_script_trace_command(payload)
        if self.test_mode:
            return await self._handle_test_command(command, payload)
        if command == "memory_probe":
            return await self._memory_probe(payload)
        if command in OPS_COMMANDS:
            return await self.ops.command(command, payload)
        if command in PROXY_COMMANDS:
            if self.proxy_bridge is None:
                return {"ok": False, "error": "proxy gateway is unsupported", "error_code": "gateway_unavailable"}
            return await self.proxy_bridge.command(command, payload)
        node_id = int(payload.get("node_id", 0) or 0)
        if command in {"launch", "reboot"}:
            if self.ops.host_locked:
                return {"error_code": "launch_gate_busy", "error": "宿主机正在维护"}
            return await self.ops.gate.regular(
                node_id, lambda: self._handle_vm_command(command, payload, node_id), reboot=command == "reboot",
            )
        return await self._handle_vm_command(command, payload, node_id)

    async def _handle_script_trace_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        from ldplayer2_core.guest_maintenance import GuestMaintenance
        node_id = payload.get("node_id")
        if type(node_id) is not int or node_id < 0:
            return {"ok": False, "node_running": False, "error_code": "invalid_node_id", "error": "node_id 必须为非负整数"}
        running = await self.runtime.list2()
        if node_id not in running or not is_non_idle(running[node_id]):
            return {"ok": False, "node_running": False, "error_code": "node_not_running", "error": "节点未运行"}
        guest = GuestMaintenance(
            self.config.paths.adb, node_id, async_run_exec, adb_transport=self._adb_tcp_transport,
        )
        package = str(payload.get("executor_package") or self.config.ops.boot_flow.executor_package or "com.xxexecutor.app")
        timeout = min(20.0, max(0.1, float(payload.get("timeout_seconds", 10.0))))
        try:
            async with asyncio.timeout(timeout):
                await guest.connect()
                result = await guest.read_script_trace(executor_package=package,
                    max_bytes=payload.get("max_bytes", 1048576), timeout_seconds=timeout)
            return {**result, "node_running": True}
        except TimeoutError:
            return {"ok": False, "node_running": True, "error_code": "script_trace_timeout", "error": "读取脚本日志超时"}
        except Exception as error:
            return {"ok": False, "node_running": True, "error_code": "script_trace_read_failed", "error": str(error)}

    async def _handle_ui_snapshot_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        from ldplayer2_core.login_automation import LoginAutomationError, capture_ui_snapshot

        node_id = payload.get("node_id")
        if type(node_id) is not int or node_id < 0:
            raise ValueError("node_id 必须为非负整数")
        rows = await self.runtime.list2()
        row = rows.get(node_id)
        if row is None or not is_non_idle(row):
            return {"ok": False, "node_running": False, "error_code": "node_not_running", "error": "节点未运行"}
        try:
            async with asyncio.timeout(22):
                return await capture_ui_snapshot(
                    self.config.paths.adb,
                    node_id,
                    run=async_run_exec,
                    include_screenshot=bool(payload.get("include_screenshot", True)),
                    include_ui_tree=bool(payload.get("include_ui_tree", True)),
                    configured_game_packages=str(self.config.ops.boot_flow.game_package or ""),
                    capture_bgr=(lambda: self._capture_boot_flow_frame(node_id))
                    if self._adb_tcp_transport is not None else None,
                    adb_transport=self._adb_tcp_transport,
                )
        except LoginAutomationError as error:
            return {"ok": False, "node_running": True, "error_code": error.code, "error": error.message}
        except (CommandExecutionError, OSError, TimeoutError, ValueError) as error:
            return {"ok": False, "node_running": True, "error_code": "ui_snapshot_failed", "error": str(error) or type(error).__name__}

    async def _handle_login_locator_test_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        from ldplayer2_core.login_automation import LoginAutomationError, test_locator_on_device
        from ldplayer2_core.login_templates import MAX_DISPATCH_ASSETS_B64_BYTES, normalize_locator

        node_id = payload.get("node_id")
        if type(node_id) is not int or not 0 <= node_id <= 29990:
            raise ValueError("node_id 必须为 0–29990 的整数")
        locator = normalize_locator(payload.get("locator"), allow_none=False)
        width, height = payload.get("base_width", 1280), payload.get("base_height", 720)
        if not all(type(value) is int and 320 <= value <= 4096 for value in (width, height)):
            raise ValueError("模板基准尺寸必须为 320–4096 的整数")
        assets_b64 = payload.get("assets_b64", {})
        expected_assets = {locator["asset_id"]} if locator["type"] == "image" else set()
        if (
            not isinstance(assets_b64, dict) or assets_b64.keys() != expected_assets
            or not all(isinstance(asset, str) and 0 < len(asset) <= MAX_DISPATCH_ASSETS_B64_BYTES
                       for asset in assets_b64.values())
        ):
            raise ValueError("参考图素材参数无效")

        rows = await self.runtime.list2()
        if (row := rows.get(node_id)) is None or not is_non_idle(row):
            return {"error_code": "node_not_running", "error": "目标节点未运行"}
        try:
            return await test_locator_on_device(
                self.config.paths.adb, node_id, locator=locator, base_width=width, base_height=height,
                assets_b64=assets_b64, run=async_run_exec,
                capture_bgr=(lambda: self._capture_boot_flow_frame(node_id))
                if self._adb_tcp_transport is not None else None,
                adb_transport=self._adb_tcp_transport,
            )
        except LoginAutomationError as error:
            if error.code == "template_assets_missing":
                return {"error_code": error.code, "error": "参考图无法读取"}
            return {"error_code": error.code, "error": "无法读取客机画面或尺寸"}
        except (CommandExecutionError, OSError, ValueError, cv2.error):
            return {"error_code": "login_locator_test_failed", "error": "无法在客机上实测登号定位器"}

    async def _handle_script_config_command(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        from hashlib import sha256
        from ldplayer2_core.android_sdk import ArtifactError
        from ldplayer2_core.guest_maintenance import GuestMaintenance
        from ldplayer2_core.script_config import saved_dat_to_values, serialize_saved_dat

        node_id = payload.get("node_id")
        if type(node_id) is not int or node_id < 0:
            raise ValueError("node_id 必须为非负整数")
        rows = await self.runtime.list2()
        row = rows.get(node_id)
        if row is None or not is_non_idle(row):
            return {"ok": False, "node_running": False, "error_code": "node_not_running", "error": "节点未运行"}
        guest = GuestMaintenance(
            self.config.paths.adb, node_id, async_run_exec, adb_transport=self._adb_tcp_transport,
        )
        config_file = str(payload.get("config_file") or "save_超进化物语.dat")
        executor_pkg = str(payload.get("executor_package") or self.config.ops.boot_flow.executor_package or "com.xxexecutor.app")
        try:
            async with asyncio.timeout(15):
                await guest.connect()
                if command == "script_config_read":
                    result = await guest.read_script_config(config_file, executor_package=executor_pkg)
                    return {**result, "node_running": True}
                controls = payload["controls"]
                mode = payload.get("mode", "replace")
                merge_ids = payload.get("merge_ids")
                base_values = None
                if mode == "merge":
                    current = await guest.read_script_config(config_file, executor_package=executor_pkg)
                    if current["exists"]:
                        base_values, _ = saved_dat_to_values({"controls": controls}, current["raw_text"])
                dat_bytes, _, updated_count = serialize_saved_dat(
                    controls,
                    payload["values"],
                    base_values=base_values,
                    merge_ids=merge_ids if mode == "merge" else None,
                )
                digest = sha256(dat_bytes).hexdigest()
                written = await guest.write_script_config(
                    config_file,
                    dat_bytes,
                    expected_sha256=digest,
                    executor_package=executor_pkg,
                    restart_script=bool(payload.get("restart_script")),
                )
                return {**written, "node_running": True, "mode": mode, "updated_keys": updated_count}
        except ArtifactError as error:
            return {"ok": False, "node_running": True, "error_code": error.code, "error": str(error)}
        except (CommandExecutionError, OSError, TimeoutError, ValueError, KeyError) as error:
            return {"ok": False, "node_running": True, "error_code": "script_config_failed", "error": str(error) or type(error).__name__}

    async def _handle_config_guard_command(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        guard = self.config_guard
        if command == "config_guard_inspect":
            node_id = payload.get("node_id")
            if node_id is not None and (type(node_id) is not int or node_id < 0):
                raise ValueError("node_id 必须为非负整数")
            raw_known = payload.get("known_ids")
            if raw_known is not None and (
                not isinstance(raw_known, list) or len(raw_known) > 500
                or any(type(item) is not int or item < 0 for item in raw_known)
            ):
                raise ValueError("known_ids 必须为非负整数列表")
            async with self.runtime.launch_lock:
                rows = await self.runtime.list2()
                known = set(rows) | set(raw_known or ())
                return guard.inspect(node_id, known_ids=known,
                                     running_ids={node for node, row in rows.items() if is_non_idle(row)})
        action, node_ids = payload.get("action"), payload.get("node_ids")
        if (not isinstance(node_ids, list) or not 1 <= len(node_ids) <= 200
                or any(type(node) is not int or node < 0 for node in node_ids) or len(set(node_ids)) != len(node_ids)):
            raise ValueError("node_ids 必须包含 1 到 200 个互不重复的非负整数")
        async with self.runtime.launch_lock:
            if action in ("enroll", "adopt"):
                results = guard.enroll(node_ids, adopt=action == "adopt")
            elif action == "unenroll":
                results = guard.unenroll(node_ids)
            elif action == "reset_circuit":
                results = guard.reset_circuit(node_ids)
            elif action == "restore":
                rows = await call_fresh_list2(self.runtime)
                gate = self.ops.gate
                maintenance_nodes = {entry.get("target") for entry in self.ops.entries.values()
                                     if entry.get("mode") == "node_online"
                                     and entry["state"] not in DONE and entry.get("installation") == self.ops._installation()}
                results = []
                for node in node_ids:
                    if node in gate._regular or node in gate.members or node in maintenance_nodes or self.ops.host_locked:
                        error = "实例有在途启动或维护占位，拒绝恢复"
                    elif node not in rows:
                        error = "运行列表中找不到实例，拒绝恢复"
                    elif is_non_idle(rows[node]):
                        error = "实例尚未停机，拒绝恢复"
                    elif gate.state == "conflict" or gate.pending:
                        error = "安装目录有未完成的维护恢复，拒绝恢复"
                    else:
                        try:
                            guard.restore(node)
                        except ConfigGuardError as exc:
                            results.append({"node_id": node, "ok": False, "error_code": exc.error_code,
                                            "error": exc.message})
                        else:
                            results.append({"node_id": node, "ok": True})
                        continue
                    results.append({"node_id": node, "ok": False, "error": error})
            elif action == "update_config":
                patch = normalize_vm_config_patch(payload.get("config_patch"))
                rows = await call_fresh_list2(self.runtime)
                gate = self.ops.gate
                maintenance_nodes = {entry.get("target") for entry in self.ops.entries.values()
                                     if entry.get("mode") == "node_online"
                                     and entry["state"] not in DONE and entry.get("installation") == self.ops._installation()}
                results = []
                for node in node_ids:
                    if node in gate._regular or node in gate.members or node in maintenance_nodes or self.ops.host_locked:
                        error = "实例有在途启动或维护占位，拒绝修改"
                    elif node not in rows:
                        error = "运行列表中找不到实例，拒绝修改"
                    elif is_non_idle(rows[node]):
                        error = "实例尚未停机，拒绝修改"
                    elif gate.state == "conflict" or gate.pending:
                        error = "安装目录有未完成的维护恢复，拒绝修改"
                    else:
                        try:
                            updated = guard.update_node_config(node, patch)
                        except ConfigGuardError as exc:
                            results.append({"node_id": node, "ok": False, "error_code": exc.error_code,
                                            "error": exc.message})
                        except (OSError, ValueError) as exc:
                            results.append({"node_id": node, "ok": False, "error": str(exc)})
                        else:
                            results.append(updated)
                        continue
                    results.append({"node_id": node, "ok": False, "error": error})
            else:
                raise ValueError("不支持的配置守护操作")
        return {"results": results}

    async def _handle_vm_command(self, command: str, payload: dict[str, Any], node_id: int) -> dict[str, Any]:
        payload = self._prepare_screenshot_payload(command, payload, node_id)
        if command in {"launch", "reboot"}:
            self._cancel_memory_run_retry(node_id)
            if command == "launch":
                self._cancel_signal_watch(node_id)
        if command == "quit":
            self._cancel_boot_flow(node_id)
            self._cancel_memory_patrol(node_id)
        elif command == "quitall":
            self._cancel_boot_flows()
            self._cancel_memory_patrol()
        if command in {"launch", "quit"}:
            self._vbox_pids.invalidate(node_id)
        elif command == "quitall":
            self._vbox_pids.invalidate()
        if command in {"launch", "quit", "reboot"}:
            self._invalidate_inspect_cache_node(node_id)
            self._clear_adb_serial_caches(node_id)
            self._cancel_cpu_affinity_task(node_id)
        elif command == "quitall":
            self._invalidate_all_inspect_cache()
            self._clear_adb_serial_caches()
            self._cancel_all_cpu_affinity_tasks()
        if command == "globalsetting":
            self.logger.info("executing command globalsetting")
            return {"output": await self.commands.globalsetting()}
        if command == "launch":
            self.logger.info("executing command launch node_id=%s", node_id)
            output = await self.commands.launch(node_id)
            self._signal_run_started_at[int(node_id)] = unix_time()
            self._vbox_pids.invalidate(node_id)
            self._cancel_memory_patrol(node_id)
            self._invalidate_inspect_cache_node(node_id)
            if self.host_shm_capturer is not None:
                self.host_shm_capturer.release_node(node_id)
            self._schedule_boot_flow(node_id)
            if self.config.ops.boot_flow.mode == "record" and self._is_script_assisted():
                self._schedule_signal_watch(node_id, initial_delay_seconds=25.0)
            headless_identity = (
                await self.runtime.headless_identity(node_id)
                if self.config.cpu_affinity_enabled and self._network_adb(node_id) else None
            )
            return {
                "output": output,
                "cpu_affinity": self._schedule_cpu_affinity(
                    node_id, command, known_pid=headless_identity[0] if headless_identity else None,
                ),
            }
        if command == "quit":
            self.logger.info("executing command quit node_id=%s", node_id)
            self._memory_run_retry_include_rotated.discard(int(node_id))
            output = await self.commands.quit(node_id)
            self._clear_script_signal_tracking(node_id)
            self._vbox_pids.invalidate(node_id)
            self._cancel_memory_patrol(node_id)
            self._invalidate_inspect_cache_node(node_id)
            try:
                await self.runtime._collect_vm_memory_log(node_id)
            except Exception as error:
                self.logger.debug("post-quit memory log read failed node_id=%s error_type=%s",
                                  node_id, type(error).__name__)
            if self.host_shm_capturer is not None:
                self.host_shm_capturer.release_node(node_id)
            self.ops.gate.notify_regular_stopped(node_id)
            return {"output": output}
        if command == "quitall":
            self.logger.info("executing command quitall")
            self._memory_run_retry_include_rotated.clear()
            try:
                rows = await self.runtime.list2()
                stopped_nodes = [node for node, row in rows.items() if is_non_idle(row)]
            except Exception as error:
                self.logger.debug("could not list nodes for post-quit memory logs error_type=%s", type(error).__name__)
                stopped_nodes = []
            output = await self.commands.quitall()
            self._cancel_signal_watches()
            self._vbox_pids.invalidate()
            self._cancel_memory_patrol()
            self._invalidate_all_inspect_cache()
            for stopped_node in stopped_nodes:
                try:
                    await self.runtime._collect_vm_memory_log(stopped_node)
                except Exception as error:
                    self.logger.debug("post-quitall memory log read failed node_id=%s error_type=%s",
                                      stopped_node, type(error).__name__)
            if self.host_shm_capturer is not None:
                self.host_shm_capturer.release_all()
            self.ops.gate.notify_regular_stopped()
            return {"output": output}
        if command == "reboot":
            self.logger.info("executing command reboot node_id=%s", node_id)
            self._memory_run_retry_include_rotated.add(int(node_id))
            previous_pid: int | None = None
            if self.config.cpu_affinity_enabled:
                try:
                    if self._network_adb(node_id):
                        previous_identity = await self.runtime.headless_identity(node_id)
                        previous_pid = previous_identity[0] if previous_identity else None
                    else:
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
            def before_stop() -> None:
                self._cancel_boot_flow(node_id)
                self._vbox_pids.invalidate(node_id)
                self._cancel_memory_patrol(node_id)
                self._invalidate_inspect_cache_node(node_id)
                if self.host_shm_capturer is not None:
                    self.host_shm_capturer.release_node(node_id)

            reboot_params = inspect.signature(self.commands.reboot).parameters
            supports_before_stop = "before_stop" in reboot_params or any(
                param.kind is inspect.Parameter.VAR_KEYWORD for param in reboot_params.values()
            )
            try:
                if supports_before_stop:
                    output = await self.commands.reboot(node_id, before_stop=before_stop)
                else:
                    before_stop()
                    output = await self.commands.reboot(node_id)
            finally:
                self._vbox_pids.invalidate(node_id)
                if self.host_shm_capturer is not None:
                    self.host_shm_capturer.release_node(node_id)
            self._cancel_memory_patrol(node_id)
            self._invalidate_inspect_cache_node(node_id)
            try:
                await self.runtime._collect_vm_memory_log(node_id, include_rotated=True)
            except Exception as error:
                self.logger.debug("post-reboot memory log read failed node_id=%s error_type=%s",
                                  node_id, type(error).__name__)
            self._schedule_boot_flow(node_id)
            self._signal_run_started_at[int(node_id)] = unix_time()
            if self.config.ops.boot_flow.mode == "record" and self._is_script_assisted():
                self._schedule_signal_watch(node_id, initial_delay_seconds=25.0)
            headless_identity = (
                await self.runtime.headless_identity(node_id)
                if self.config.cpu_affinity_enabled and self._network_adb(node_id) else None
            )
            return {
                "output": output,
                "cpu_affinity": self._schedule_cpu_affinity(
                    node_id,
                    command,
                    previous_pid=previous_pid,
                    known_pid=headless_identity[0] if headless_identity else None,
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
                async with self._capture_gate.shared(), self._disk_capture_lock:
                    output = await self._capture_shared_png(node_id, screenshot_name, {})
                    self.logger.info("screenshot command finished node_id=%s screenshot_name=%s output=%s", node_id, screenshot_name, _safe_log_value(output))
                    moved = await self._shielded_move_shared_screenshot(screenshot_name)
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
            self.logger.debug(
                "screenshot_inspect request received node_id=%s screenshot_name=%s previous_screenshot_name=%s",
                node_id,
                screenshot_name,
                payload.get("previous_screenshot_name"),
            )
            if (
                not self.test_mode
                and (self.config.ops.boot_flow.mode == "managed" or self._is_script_assisted())
                and int(node_id) not in self._signal_watch_tasks
            ):
                await self._poll_script_signal_once(int(node_id))
            try:
                result = await self._screenshot_inspect(node_id, payload)
            except Exception as error:
                self._record_screenshot_status(command, node_id, screenshot_name, False, 0, str(error),
                                               frame_valid=False, reason_code=_capture_reason(error))
                raise
            actions = result.get("actions") if isinstance(result.get("actions"), list) else []
            self._record_screenshot_status(
                command,
                node_id,
                str(result.get("screenshot_name") or screenshot_name),
                bool(result.get("moved_to_host") or result.get("moved")),
                len(actions),
                None, frame_valid=result.get("frame_valid"),
                reason_code=result.get("inspection", {}).get("details", {}).get("reason_code"),
            )
            self.logger.debug(
                "screenshot_inspect finished node_id=%s screenshot_name=%s moved_to_host=%s actions_count=%s",
                node_id,
                result.get("screenshot_name") or screenshot_name,
                bool(result.get("moved_to_host") or result.get("moved")),
                len(actions),
            )
            if result.get("inspection", {}).get("skipped_reason") != "node_state_changed":
                self._schedule_memory_pressure_sample(node_id)
            return result
        if command in PREVIEW_COMMANDS:
            capture_id = str(payload.get("capture_id") or "") if command == "capture_live_preview" else None
            if capture_id == "":
                raise ValueError("live preview capture id is required")
            self.logger.debug("%s request received node_id=%s payload=%s", command, node_id, _summarize_command_payload(payload))
            try:
                if command == "publish_screenshot_preview":
                    result = await self._publish_screenshot_preview(node_id, payload)
                else:
                    result = await self._capture_preview(
                        node_id, payload, capture_id=capture_id, live_session_id=payload.get("session_id") or None,
                    )
            except Exception as error:
                self.last_preview_status = {
                    **getattr(error, "status", {}), "uploaded": False, "node_id": node_id,
                    "timestamp": self._timestamp(), "error": str(error)[:512], "reason_code": _capture_reason(error),
                }
                raise
            self.last_preview_status = {
                **result, "node_id": node_id, "timestamp": self._timestamp(),
                "error": None if result.get("uploaded") else result.get("error"),
            }
            self.logger.debug("%s command finished node_id=%s status=%s", command, node_id, _safe_log_value(result))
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
            non_idle = None
            if payload.get("admission_sample") is True:
                running, non_idle = await self.commands.get_admission_sample()
            else:
                running = await self.commands.get_running_list()
            if isinstance(running, list) and all(type(node_id) is int and node_id >= 0 for node_id in running):
                self._online_node_count = len(running)
                self._trim_inspect_frame_cache()
            result = {"running": running}
            if non_idle is not None:
                result["non_idle"] = non_idle
                if not self.test_mode:
                    await self._refresh_host_memory(len(non_idle))
                    if self._host_memory_snapshot is not None:
                        result.update(host_memory=self._host_memory_snapshot,
                                      host_memory_sample_seq=self._host_memory_sample_seq)
            return result
        if command == "delete_all_temp_files":
            self.logger.info("executing command delete_all_temp_files")
            async with self._capture_gate.exclusive():
                deletion = asyncio.create_task(self.commands.delete_all_temp_files())
                try:
                    await asyncio.shield(deletion)
                except asyncio.CancelledError:
                    await asyncio.shield(deletion)
                    raise
                finally:
                    if deletion.done():
                        self._invalidate_all_inspect_cache()
            return {"ok": True}
        if command == "delete_number_temp_files":
            self.logger.info("executing command delete_number_temp_files target_number=%s", payload.get("target_number"))
            async with self._capture_gate.exclusive():
                deletion = asyncio.create_task(
                    self.commands.delete_number_temp_files(str(payload["target_number"]))
                )
                try:
                    await asyncio.shield(deletion)
                except asyncio.CancelledError:
                    await asyncio.shield(deletion)
                    raise
                finally:
                    if deletion.done():
                        self._invalidate_inspect_cache_node(int(payload["target_number"]))
            return {"ok": True}
        raise ValueError(f"unknown command: {command}")

    def _cancel_boot_flow(self, node_id: int) -> None:
        idx = int(node_id)
        task = self._boot_flow_tasks.pop(idx, None)
        if task is not None and not task.done():
            task.cancel()
        self._cancel_signal_watch(idx)

    def _cancel_boot_flows(self) -> None:
        for node_id in tuple(self._boot_flow_tasks):
            self._cancel_boot_flow(node_id)
        self._cancel_signal_watches()

    def _cancel_signal_watch(self, node_id: int) -> None:
        idx = int(node_id)
        self._signal_pending_delete.discard(idx)
        task = self._signal_watch_tasks.pop(idx, None)
        if task is not None and not task.done():
            task.cancel()
        self._clear_script_signal_tracking(idx)

    def _cancel_signal_watches(self) -> None:
        for node_id in tuple(set(self._signal_watch_tasks) | set(self._signal_run_started_at)):
            self._cancel_signal_watch(node_id)

    async def _schedule_signal_watches_for_running_nodes(self) -> None:
        if self.test_mode:
            return
        try:
            rows = await self.runtime.list2()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.warning("refreshing script signal watches failed: %s", error)
            return
        for node_id, row in rows.items():
            if is_non_idle(row):
                self._signal_run_started_at.setdefault(int(node_id), unix_time())
                self._schedule_signal_watch(int(node_id))

    def _on_config_guard_event(self, action: str, *, node_id: int, severity: str, message: str, detail: dict | None):
        report = self.logger.error if severity == "critical" else self.logger.warning
        report("配置守护 %s node_id=%s：%s", action, node_id, message)
        websocket = self._active_websocket
        if websocket is None:
            return

        async def send():
            if self._active_websocket is websocket:
                try:
                    await self._send_json(websocket, {"type": "core.config_guard.event", "payload": {
                        "action": action, "node_id": node_id, "severity": severity, "message": message,
                        "detail": detail or {},
                    }})
                except (ConnectionClosed, OSError) as error:
                    self.logger.warning("配置守护事件发送失败 node_id=%s：%s", node_id, error)

        task = asyncio.create_task(send())
        self._config_guard_event_tasks.add(task)
        task.add_done_callback(self._config_guard_event_tasks.discard)

    async def _send_node_reboot_request(
        self, node_id: int, *, reason: str, detail: str = "", run_id: str | None = None,
        stage: str | None = None, task: str | None = None, signal_ts: int | None = None,
    ) -> bool:
        if self.test_mode:
            return False
        websocket = self._active_websocket
        if websocket is None:
            self.logger.warning(
                "cannot report node reboot request (backend disconnected) node=%s reason=%s detail=%s",
                node_id, reason, detail,
            )
            return False
        try:
            payload = {
                "core_id": self.config.core_id,
                "node_id": int(node_id),
                "reason": str(reason or "core_reboot_request"),
                "detail": str(detail or "")[:500],
                "timestamp": self._timestamp(),
            }
            payload.update({key: value for key, value in {
                "run_id": run_id, "stage": stage, "task": task, "signal_ts": signal_ts,
            }.items() if value is not None})
            await self._send_json(websocket, {
                "type": "core.node.reboot_request",
                "payload": payload,
            })
            return True
        except Exception as error:
            self.logger.warning(
                "failed to send node reboot request node=%s reason=%s error=%s",
                node_id, reason, error,
            )
            return False

    def _is_script_assisted(self) -> bool:
        return self.config.ops.runtime_detection_mode == "script_assisted"

    def _effective_executor_package(self) -> str:
        return self.config.ops.boot_flow.executor_package or DEFAULT_EXECUTOR_PACKAGE

    @staticmethod
    def _remember_script_dedup(cache: OrderedDict[Any, None], key: Any, *, limit: int = 1024) -> None:
        cache[key] = None
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)

    def _clear_script_signal_tracking(self, node_id: int) -> None:
        idx = int(node_id)
        self._signal_run_started_at.pop(idx, None)
        self._script_state_latest.pop(idx, None)

    async def _send_script_state_signal(self, node_id: int, payload: dict[str, Any]) -> bool:
        if self.test_mode or self._active_websocket is None:
            return False
        try:
            await self._send_json(self._active_websocket, {
                "type": "core.node.script_signal",
                "payload": {
                    "core_id": self.config.core_id,
                    "node_id": int(node_id),
                    **payload,
                    "timestamp": self._timestamp(),
                },
            })
            return True
        except Exception as error:
            self.logger.warning("failed to send script state signal node=%s error=%s", node_id, error)
            return False

    async def _poll_script_signal_once(self, node_id: int) -> bool:
        if not self._is_script_assisted() and not self.config.ops.boot_flow.executor_package:
            return False
        executor_package = self._effective_executor_package()
        serial = f"127.0.0.1:{5555 + 2 * int(node_id)}"
        adb = self.config.paths.adb.strip('"')
        remote_path = script_signal_remote_path(executor_package)
        state_path = script_state_remote_path(executor_package)
        quiet = {"log_error": False} if self.runtime.run is async_run_exec else {}
        adb_tcp_transport = self._adb_tcp_transport if self.runtime.run is async_run_exec else None

        async def adb_shell(command: str, *fallback_args: str) -> str:
            if adb_tcp_transport is not None:
                try:
                    output, returncode = await adb_tcp_transport.run_shell_checked(
                        int(node_id), command, timeout=5.0, max_bytes=4096, prefer_network_serial=True,
                    )
                except Exception as error:
                    if ((getattr(error, "reason", None) != "transport_unavailable"
                         and not isinstance(error, ConnectionError)) or getattr(error, "submitted", False)):
                        raise CommandExecutionError(f"ADB TCP shell failed: {error}") from error
                else:
                    if returncode != 0:
                        raise CommandExecutionError(
                            f"ADB TCP shell exited with {returncode}",
                            signed_return_code=returncode, stdout=output,
                        )
                    return output
            return await self.runtime.run(
                [adb, "-s", serial, "shell", *(fallback_args or (command,))],
                timeout=5, log_output=False, **quiet,
            )

        if int(node_id) in self._signal_pending_delete:
            try:
                await adb_shell(f"rm -f {shlex.quote(remote_path)}", "rm", "-f", remote_path)
            except (CommandExecutionError, OSError, TimeoutError) as error:
                self.logger.warning("delivered script signal could not be removed node=%s error=%s", node_id, error)
                return False
            self._signal_pending_delete.discard(int(node_id))
            return True
        try:
            raw_capturer = self._active_raw_capturer()
            if self._is_script_assisted():
                merged = (
                    f"cat {shlex.quote(remote_path)} 2>/dev/null; "
                    'echo ""; echo __LDP_SCRIPT_STATE__; '
                    f"cat {shlex.quote(state_path)} 2>/dev/null || true"
                )
                if adb_tcp_transport is not None:
                    raw = await adb_shell(merged, "sh", "-c", merged)
                elif raw_capturer is not None and self.runtime.run is async_run_exec:
                    raw = await raw_capturer.run_exec_output(node_id, merged, timeout=5.0)
                else:
                    raw = await adb_shell(merged, "sh", "-c", merged)
                signal_text, _, state_text = str(raw or "").partition("__LDP_SCRIPT_STATE__")
            elif adb_tcp_transport is not None:
                raw = await adb_shell(f"cat {shlex.quote(remote_path)} 2>/dev/null || true", "cat", remote_path)
                signal_text, state_text = str(raw or ""), ""
            elif raw_capturer is not None and self.runtime.run is async_run_exec:
                raw = await raw_capturer.run_exec_output(
                    node_id, f"cat {shlex.quote(remote_path)} 2>/dev/null", timeout=5.0,
                )
                signal_text, state_text = str(raw or ""), ""
            else:
                raw = await self.runtime.run(
                    [adb, "-s", serial, "shell", "cat", remote_path],
                    timeout=5, log_output=False, **quiet,
                )
                signal_text, state_text = str(raw or ""), ""
        except (AdbRawCaptureError, CommandExecutionError, OSError, TimeoutError):
            return False
        if self._is_script_assisted() and state_text.strip():
            try:
                state_data = json.loads(state_text.strip())
            except (TypeError, ValueError):
                state_data = None
            if isinstance(state_data, dict):
                started_at = self._signal_run_started_at.get(int(node_id))
                state_ts = state_data.get("ts")
                if type(state_ts) is int and started_at is not None and state_ts < started_at - 60:
                    try:
                        await adb_shell(f"rm -f {shlex.quote(state_path)}", "rm", "-f", state_path)
                    except (CommandExecutionError, OSError, TimeoutError):
                        pass
                    state_data = None
                if state_data is not None:
                    state = str(state_data.get("state") or "").strip().lower()
                    run_id = str(state_data.get("run_id") or "")
                    seq = state_data.get("seq") if type(state_data.get("seq")) is int else 0
                    reason = str(state_data.get("reason") or "")
                    self._script_state_latest[int(node_id)] = state_data
                    if state in {"waiting_idle", "completed"}:
                        dedup_run_id = run_id or (f"ts:{state_ts}" if type(state_ts) is int else "")
                        dedup = (int(node_id), dedup_run_id, seq, state, reason)
                        if dedup not in self._script_state_reported:
                            message = {
                                "signal": state,
                                "reason": reason,
                                "detail": str(state_data.get("detail") or "")[:500],
                                "task": str(state_data.get("task") or ""),
                                "run_id": run_id,
                                "seq": seq,
                                "signal_ts": state_ts if type(state_ts) is int else int(unix_time()),
                            }
                            if await self._send_script_state_signal(int(node_id), message):
                                self._remember_script_dedup(self._script_state_reported, dedup)
                                if state == "completed":
                                    try:
                                        await adb_shell(f"rm -f {shlex.quote(state_path)}", "rm", "-f", state_path)
                                    except (CommandExecutionError, OSError, TimeoutError):
                                        pass
        text = signal_text.strip()
        if not text:
            return False
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return False
        if not isinstance(data, dict) or str(data.get("action") or "").strip().lower() != "reboot":
            return False
        raw_reason = str(data.get("reason") or "login_network_error").strip() or "login_network_error"
        detail = str(data.get("detail") or f"script signaled reboot ({raw_reason})").strip()
        reason_code = raw_reason if raw_reason.startswith("script_") else f"script_{raw_reason}"
        if not self._is_script_assisted() and reason_code.startswith("script_stuck_"):
            return False
        signal_ts = data.get("ts") if type(data.get("ts")) is int else None
        started_at = self._signal_run_started_at.get(int(node_id))
        if signal_ts is not None and started_at is not None and signal_ts < started_at - 60:
            try:
                await adb_shell(f"rm -f {shlex.quote(remote_path)}", "rm", "-f", remote_path)
            except (CommandExecutionError, OSError, TimeoutError):
                return False
            return False
        run_id = str(data.get("run_id") or "")
        dedup_run_id = run_id or (f"started:{started_at:.6f}" if started_at is not None else "")
        dedup = (int(node_id), dedup_run_id, reason_code, signal_ts)
        if dedup in self._signal_request_dedup:
            try:
                await adb_shell(f"rm -f {shlex.quote(remote_path)}", "rm", "-f", remote_path)
            except (CommandExecutionError, OSError, TimeoutError):
                return False
            return True
        self.logger.warning(
            "script signal requested node reboot node=%s reason=%s detail=%s",
            node_id, reason_code, detail,
        )
        sent = await self._send_node_reboot_request(
            node_id, reason=reason_code, detail=detail, run_id=run_id or None,
            stage=str(data.get("stage") or "") or None, task=str(data.get("task") or "") or None,
            signal_ts=signal_ts,
        )
        if not sent:
            return False
        self._remember_script_dedup(self._signal_request_dedup, dedup)
        self._signal_pending_delete.add(int(node_id))
        try:
            await adb_shell(f"rm -f {shlex.quote(remote_path)}", "rm", "-f", remote_path)
        except (CommandExecutionError, OSError, TimeoutError) as error:
            self.logger.warning("delivered script signal could not be removed node=%s error=%s", node_id, error)
            return False
        self._signal_pending_delete.discard(int(node_id))
        return True

    def _schedule_signal_watch(
        self,
        node_id: int,
        *,
        duration_seconds: float = 240.0,
        interval_seconds: float = 10.0,
        initial_delay_seconds: float = 0.0,
    ) -> None:
        if self.test_mode or (not self.config.ops.boot_flow.executor_package and not self._is_script_assisted()):
            return
        idx = int(node_id)
        run_started_at = self._signal_run_started_at.get(idx, unix_time())
        self._cancel_signal_watch(idx)
        self._signal_run_started_at[idx] = run_started_at
        assisted = self._is_script_assisted()
        if assisted:
            duration = None
            interval = 15.0
        else:
            duration = max(1.0, float(duration_seconds))
            interval = max(0.5, float(interval_seconds))

        async def watch() -> None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + duration if duration is not None else None
            try:
                if initial_delay_seconds > 0:
                    await asyncio.sleep(float(initial_delay_seconds))
                first_poll = initial_delay_seconds > 0 or assisted
                while True:
                    current_interval = interval if deadline is None or loop.time() < deadline else 45.0
                    if not first_poll:
                        await asyncio.sleep(current_interval)
                    first_poll = False
                    if idx in self._signal_pending_delete:
                        if await self._poll_script_signal_once(idx) and not assisted:
                            return
                        continue
                    try:
                        pid = await self._vbox_pids.get(idx)
                        alive = pid is not None
                        if alive and os.name == "nt":
                            alive = await self.runtime.process_by_pid(pid) is not None
                    except (CommandExecutionError, OSError, TimeoutError, ValueError):
                        alive = True  # A failed observation does not prove that the VM exited.
                    if not alive:
                        return
                    if await self._poll_script_signal_once(idx) and not assisted:
                        return
            except asyncio.CancelledError:
                raise
            finally:
                if self._signal_watch_tasks.get(idx) is asyncio.current_task():
                    self._signal_watch_tasks.pop(idx, None)

        self._signal_watch_tasks[idx] = asyncio.create_task(watch(), name=f"script-signal-{idx}")

    async def _boot_timeout_diagnostic(self, node_id: int) -> str:
        def tail(path: Path) -> str:
            try:
                with path.open("rb") as stream:
                    start = max(0, stream.seek(0, 2) - 8192)
                    stream.seek(start)
                    lines = stream.read(8192).decode("utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                return ""
            nonempty = [line.strip()[:72] for line in lines[bool(start):] if line.strip()]
            return " | ".join(nonempty[-3:])

        try:
            async with asyncio.timeout(1.0):
                kit = self.runtime.kit()
                state = await asyncio.to_thread(load_state, kit.work, node_id)
                if state is None:
                    return "headless_state=missing"
                summary = "headless_state=registered"
                if os.name == "nt":
                    processes = await self.runtime.processes()
                    headless = self.runtime._matching_headless_process(node_id, state, processes, kit=kit)
                    broker = self.runtime._matching_broker_process(state, processes, kit=kit)
                    summary += f" headless_alive={headless is not None} broker_alive={broker is not None}"
                log_tail = await asyncio.to_thread(tail, kit.work / "headless" / f"leidian{node_id}" / "Logs" / "VBox.log")
                return (f"{summary} VBox.log={log_tail}" if log_tail else summary)[:300]
        except Exception:
            return "diagnostic=unavailable"

    def _schedule_boot_flow(self, node_id: int) -> None:
        if self.test_mode or self.config.ops.boot_flow.mode != "managed":
            return
        self._cancel_boot_flow(node_id)

        async def run_flow() -> None:
            try:
                status = await self.boot_flow_runner.run_for_node(
                    int(node_id), self.config.ops.boot_flow, match_context=self._boot_flow_match_context,
                    is_headless=await self.runtime.is_headless_instance(node_id),
                )
                trim_applied = status.get("memory_trim_applied")
                self._memory_trim_by_node[int(node_id)] = trim_applied if type(trim_applied) is bool else None
                if status.get("ok") or trim_applied is True:
                    try:
                        pid = await self._vbox_pids.get(int(node_id))
                    except (CommandExecutionError, OSError, TimeoutError, ValueError) as error:
                        self.logger.debug("could not bind boot-flow memory result node_id=%s error_type=%s",
                                          node_id, type(error).__name__)
                    else:
                        if pid is not None:
                            self.memory_pressure_tracker.set_memory_trim_applied(int(node_id), pid, self._memory_trim_by_node[int(node_id)])
                self.last_boot_flow_status = {**status, "updated_at": self._timestamp()}
                if status.get("ok"):
                    self.logger.info(
                        "managed boot_flow succeeded node=%s game_package=%s steps=%s warnings=%s",
                        node_id, status.get("game_package") or "", status.get("steps"), status.get("warnings"),
                    )
                    self._schedule_signal_watch(int(node_id))
                else:
                    error_text = str(status.get("error") or "")
                    if "等待 Android 启动完成超时（90 秒）" in error_text:
                        summary = await self._boot_timeout_diagnostic(int(node_id))
                        error_text_for_log = f"{error_text}; {summary}"
                    else:
                        error_text_for_log = error_text
                    self.logger.warning(
                        "managed boot_flow failed node=%s game_package=%s error=%s steps=%s retryable=%s warnings=%s",
                        node_id, status.get("game_package") or "", error_text_for_log, status.get("steps"),
                        status.get("retryable", True), status.get("warnings"),
                    )
                    if status.get("retryable", True):
                        self.ops.gate.mark_regular_timed_out(int(node_id))
                        await self._send_node_reboot_request(
                            int(node_id), reason="boot_flow_failed", detail=error_text,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                error_text = str(error).strip() or type(error).__name__
                self.last_boot_flow_status = {"ok": False, "node_id": int(node_id), "status": "failed",
                                              "retryable": True, "error": error_text, "updated_at": self._timestamp()}
                self.logger.warning("managed boot_flow crashed node=%s error=%s", node_id, error_text)
                self.ops.gate.mark_regular_timed_out(int(node_id))
                await self._send_node_reboot_request(
                    int(node_id), reason="boot_flow_failed", detail=error_text,
                )
            finally:
                if self._boot_flow_tasks.get(int(node_id)) is asyncio.current_task():
                    self._boot_flow_tasks.pop(int(node_id), None)

        self._boot_flow_tasks[int(node_id)] = asyncio.create_task(run_flow(), name=f"boot-flow-{node_id}")

    async def _capture_boot_flow_frame(self, node_id: int) -> np.ndarray:
        def decode(raw: bytes) -> np.ndarray:
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            return raw_view_to_bgr(view, pixel_format)

        async with self._capture_gate.shared():
            captured = await self._try_capture_raw(node_id, 8.0, decode, from_bgr=lambda pair: pair[0])
        if captured is None:
            raise ValueError("无法取得托管启动就绪检测截图")
        return captured[0]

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
                             "[maintenance or proxy operation]" if command in PROXY_COMMANDS or command in OPS_COMMANDS
                             else _summarize_command_payload(payload))
            return {
                "command": command,
                "payload": {} if command in OPS_COMMANDS else payload,
                "test_mode": True,
                "executed": False,
                "skipped_execution": True,
                "reason": "core agent is running in test mode",
            }
        raise ValueError(f"unknown command: {command}")

    async def _try_capture_raw(
        self, node_id: int, timeout: float, convert: Callable[[bytes], T], *,
        from_bgr: Callable[[tuple[np.ndarray, int]], T] | None = None,
        accept_host_frame: Callable[[T], bool] | None = None,
        capture_details: dict[str, Any] | None = None, frame_timeout_seconds: float = SINGLE_FRAME_WAIT_SECONDS,
    ) -> tuple[T, str] | None:
        details = capture_details if capture_details is not None else {}
        deadline = perf_counter() + timeout
        host = self._active_host_shm_capturer()
        if host is not None:
            started = perf_counter()
            try:
                async with asyncio.timeout(timeout):
                    async with self._node_capture_lock(node_id):
                        remaining = deadline - perf_counter()
                        if remaining <= 0:
                            raise TimeoutError
                        direct = from_bgr is not None and hasattr(host, "capture_bgr")
                        capture = host.capture_bgr if direct else host.capture_raw
                        raw = await capture(node_id, frame_timeout_seconds=min(frame_timeout_seconds, remaining))
                    details["host_shm_wait_ms"] = round((perf_counter() - started) * 1000)
                    converted = await self._encode_capture(from_bgr if direct else convert, raw)
                if accept_host_frame is None or accept_host_frame(converted):
                    return converted, "host_shm"
                details["host_shm_reason"] = "shm_dimensions"
            except CAPTURE_IO_ERRORS as error:
                if _capture_reason(error) == "node_not_running":
                    raise
                details.setdefault("host_shm_wait_ms", round((perf_counter() - started) * 1000))
                details["host_shm_reason"] = getattr(error, "reason", "shm_timeout" if isinstance(error, TimeoutError) else "shm_failed")[:64]
        capturer = self._active_raw_capturer()
        remaining = deadline - perf_counter()
        if capturer is None or remaining <= 0:
            return None
        try:
            async with asyncio.timeout(remaining):
                async with self._node_capture_lock(node_id):
                    raw = await capturer.capture_raw(node_id)
                details["raw_bytes"] = len(raw)
                return await self._encode_capture(convert, raw), "raw"
        except CAPTURE_IO_ERRORS as error:
            if _capture_reason(error) == "node_not_running":
                raise
            details["raw_reason"] = getattr(error, "reason", "raw_timeout" if isinstance(error, TimeoutError) else "raw_failed")[:64]
            details.setdefault("raw_bytes", getattr(error, "received_bytes", None))
            clear = getattr(capturer, "clear_serial_cache", None)
            if callable(clear):
                clear(node_id)
            return None

    async def _capture_shared_png(self, node_id: int, name: str, details: dict[str, Any]) -> str | None:
        output = await self.commands.screencap_to_shared_pictures(node_id, name)
        if isinstance(output, str) and (match := re.search(r"__png_bytes=\s*(\d+)\s*$", output)):
            details["png_guest_bytes"] = int(match[1])
            return output[:match.start()].rstrip()
        return output

    async def _screenshot_inspect(self, node_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        epoch = (self._inspect_cache_global_epoch, self._inspect_cache_epochs.get(node_id, 0))
        async with self._capture_gate.shared():
            result = await self._screenshot_inspect_shared(node_id, payload)
        if (payload.get("collect_evidence_on_invalid") is True and result.get("frame_valid") is False
                and result["inspection"]["skipped_reason"] != "node_state_changed"):
            details = result["inspection"]["details"]
            details["vbox_pid"] = self._vbox_pids.cached_pid(node_id)
            details.update(await self._inspection_evidence(node_id))
            if epoch != (self._inspect_cache_global_epoch, self._inspect_cache_epochs.get(node_id, 0)):
                result["inspection"]["skipped_reason"] = "node_state_changed"
                details["reason_code"] = "capture_expired"
        return result

    async def _inspection_evidence(self, node_id: int) -> dict[str, Any]:
        adb = self._active_raw_capturer()
        if adb is None:
            return {"evidence_status": "unavailable"}
        if self._evidence_lock.locked():
            return {"evidence_status": "busy"}
        async with self._evidence_lock:
            try:
                async with asyncio.timeout(EVIDENCE_TIMEOUT_SECONDS):
                    output = await adb.run_exec_output(
                        node_id, EVIDENCE_COMMAND, timeout=EVIDENCE_TIMEOUT_SECONDS, max_bytes=2048,
                    )
            except TimeoutError:
                return {"evidence_status": "timeout"}
            except CAPTURE_IO_ERRORS:
                return {"evidence_status": "unavailable"}
        lines = output.splitlines()
        if not lines or lines == ["sf= display="]:
            return {"evidence_status": "empty"}
        lmk = [summary for line in lines if (summary := _lmk_signature(line))]
        evidence = {"display": lines[0][:120], "lmk": [line[:160] for line in lmk[-3:]]}
        while len(json.dumps(evidence).encode()) > 1024:
            if evidence["lmk"]:
                evidence["lmk"].pop(0)
            else:
                evidence["display"] = evidence["display"][:64]
        return {"evidence_status": "ok", "evidence": evidence}

    async def _screenshot_inspect_shared(self, node_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        cache_global_epoch = self._inspect_cache_global_epoch
        cache_node_epoch = self._inspect_cache_epochs.get(node_id, 0)

        def cache_is_current() -> bool:
            return (cache_global_epoch == self._inspect_cache_global_epoch
                    and cache_node_epoch == self._inspect_cache_epochs.get(node_id, 0))

        screenshot_name, now_path = self._resolve_screenshot_target(payload["screenshot_name"])
        previous_name = payload.get("previous_screenshot_name")
        if previous_name is not None:
            previous_name, previous_path = self._resolve_existing_screenshot(previous_name)

        def decode_frame(raw: bytes) -> tuple[np.ndarray, int]:
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            return raw_view_to_bgr(view, pixel_format), len(raw)

        hash_list: dict[str, str] = {}
        click_targets: dict[str, tuple[int, int]] = {}
        detection = None
        required_width = required_height = 1
        previous_frame = self._inspect_frame_cache.get(node_id)
        if previous_frame is not None and previous_frame[0] != previous_name:
            previous_frame = None
        previous_baseline = self._inspect_baseline_cache.get(node_id)
        if previous_baseline is not None and previous_baseline["screenshot_name"] != previous_name:
            previous_baseline = None
        previous_exists_for_capture = previous_frame is not None or previous_baseline is not None
        if previous_name and not previous_exists_for_capture:
            previous_exists_for_capture = await asyncio.to_thread(previous_path.exists)
        before_shape = previous_baseline["shape"] if previous_baseline is not None else (
            previous_frame[1].shape[:2] if previous_frame is not None else None
        )
        if payload.get("detection") is not None or previous_exists_for_capture:
            raw_hash_list = payload.get("hash_list") if isinstance(payload.get("hash_list"), dict) else {}
            hash_list = {str(key): str(value) for key, value in raw_hash_list.items()}
            raw_click_targets = payload.get("click_targets") if isinstance(payload.get("click_targets"), dict) else {}
            click_targets = {str(key): tuple(value) for key, value in raw_click_targets.items()}
            detection = parse_screenshot_detection(
                payload.get("detection"), hash_list=hash_list, click_targets=click_targets,
            )
            active_regions = {
                condition.region
                for rule in detection.rules if rule.enabled
                for condition in rule.conditions
            }
            required_width = max((detection.regions[region][2] + 1 for region in active_regions), default=1)
            required_height = max((detection.regions[region][3] + 1 for region in active_regions), default=1)

        def host_frame_is_usable(frame: tuple[np.ndarray, int]) -> bool:
            image, _ = frame
            height, width = image.shape[:2]
            if width < required_width or height < required_height:
                return False
            return before_shape is None or image.shape[:2] == before_shape

        capture = {}
        frame = await self._try_capture_raw(
            node_id, 8.0, decode_frame, from_bgr=lambda pair: pair,
            accept_host_frame=host_frame_is_usable, capture_details=capture,
        )
        output, moved, now_size, now_image = None, False, None, None
        min_bytes = int(payload.get("min_screenshot_bytes") or 0)
        if frame is not None:
            (now_image, now_size), capture_mode = frame
            moved = True
        else:
            capture_mode = "fallback_png"
            try:
                async with self._disk_capture_lock:
                    output = await self._capture_shared_png(node_id, screenshot_name, capture)
                    moved = await self._shielded_move_shared_screenshot(screenshot_name)
                if moved:
                    now_size = capture["png_host_bytes"] = (await asyncio.to_thread(now_path.stat)).st_size
                    if now_size > min_bytes:
                        data = await asyncio.to_thread(now_path.read_bytes)
                        capture["png_decode_ok"] = False
                        now_image = await self._encode_capture(_decode_png, data)
                        capture["png_decode_ok"] = True
                    else:
                        capture["final_reason"] = "png_empty" if not now_size else "png_too_small"
                else:
                    capture["final_reason"] = "not_moved"
            except CAPTURE_IO_ERRORS as error:
                if _capture_reason(error) == "node_not_running":
                    raise
                if moved:
                    capture["final_reason"] = "png_invalid"
                elif isinstance(error, CommandExecutionError):
                    message = f"{error} {getattr(error, 'stderr', '')}".lower()
                    capture["final_reason"] = "adb_offline" if "offline" in message else "screencap_failed"
                else:
                    capture["final_reason"] = "png_capture_failed"
        captured_at, captured_monotonic = self._timestamp(), perf_counter()
        valid = now_image is not None
        details = dict(capture_mode=capture_mode, capture_details=capture, previous_exists=previous_exists_for_capture,
                       now_exists=now_size is not None, now_size=now_size, min_screenshot_bytes=min_bytes)
        inspection = dict(status="skipped", actions=[], matches=[], matched_rule_id=None,
                          matched_action=None, skipped_reason=None)
        now_region_hashes: dict[tuple[str, tuple[int, int, int, int]], str] = {}
        if not valid:
            details["reason_code"] = "invalid_frame" if moved else "capture_failed"
            inspection["skipped_reason"] = "invalid_screenshot" if moved else "not_moved"
        elif not previous_name:
            inspection["skipped_reason"] = "missing_previous_screenshot"
        else:
            before = previous_frame[1] if previous_frame is not None else None
            before_hashes = previous_baseline["region_hashes"] if previous_baseline is not None else {}
            if previous_baseline is not None:
                details["previous_size"] = previous_baseline["size"]
            elif previous_frame is not None:
                details["previous_size"] = previous_frame[2]

            def needs_before_image(condition) -> bool:
                if condition.type == "hash_match" and condition.image != "before":
                    return False
                if condition.type == "image_distance" and before_shape != now_image.shape[:2]:
                    return True
                return (condition.region, tuple(detection.regions[condition.region])) not in before_hashes

            missing_by_rule = [
                any(needs_before_image(c) for c in rule.conditions) for rule in detection.rules if rule.enabled
            ] if detection is not None else []
            if before is None and previous_exists_for_capture and (
                previous_baseline is None or any(missing_by_rule)
            ):
                try:
                    size = (await asyncio.to_thread(previous_path.stat)).st_size
                    if size > min_bytes:
                        before = await self._encode_capture(_decode_png, await asyncio.to_thread(previous_path.read_bytes))
                    details["previous_size"] = size
                except (ValueError, cv2.error, OSError):
                    details["previous_exists"] = previous_baseline is not None
            if before is None and all(missing_by_rule):
                inspection["skipped_reason"] = "baseline_unavailable"
            else:
                def inspect() -> dict[str, Any]:
                    return inspect_screenshot_images_detailed(
                        before, now_image, detection, hash_list, click_targets,
                        before_shape=before_shape, before_region_hashes=before_hashes,
                        now_region_hashes_out=now_region_hashes if capture_mode != "fallback_png" else None,
                    )

                inspection = await self._encode_capture(inspect)
        if valid and capture_mode != "fallback_png" and detection is not None and inspection["status"] == "skipped":
            now_region_hashes = await self._encode_capture(
                lambda: {
                    (region, tuple(coords)): region_hash
                    for region, coords in detection.regions.items()
                    if (region_hash := phash_image(now_image, *coords)) is not None
                },
            )
        if not cache_is_current():
            valid = False
            details["reason_code"] = "capture_expired"
            inspection.update(status="skipped", actions=[], matches=[], matched_rule_id=None,
                              matched_action=None, skipped_reason="node_state_changed")
        elif valid:
            if capture_mode == "fallback_png":
                self._evict_inspect_frame_cache_node(node_id)
                self._inspect_baseline_cache.pop(node_id, None)
            else:
                self._inspect_frame_cache[node_id] = (screenshot_name, now_image, now_size, captured_at, captured_monotonic)
                self._inspect_frame_cache.move_to_end(node_id)
                self._inspect_baseline_cache[node_id] = {
                    "screenshot_name": screenshot_name,
                    "size": now_size,
                    "shape": now_image.shape[:2],
                    "captured_at": captured_at,
                    "captured_monotonic": captured_monotonic,
                    "region_hashes": now_region_hashes,
                }
                self._inspect_baseline_cache.move_to_end(node_id)
                if inspection["actions"]:
                    self._inspect_frame_action_nodes.add(node_id)
                else:
                    self._inspect_frame_action_nodes.discard(node_id)
                self._trim_inspect_frame_cache()
        return {
            "output": output, "moved_to_host": moved, "frame_valid": valid, "screenshot_name": screenshot_name,
            "captured_at": captured_at if moved else None, "capture_mode": capture_mode,
            "actions": inspection["actions"], "inspection": {**inspection, "details": details},
        }

    def _trim_inspect_frame_cache(self) -> None:
        limit = min(INSPECT_FRAME_CACHE_MAX_LIMIT, max(INSPECT_FRAME_CACHE_MIN_LIMIT, self._online_node_count))
        self._maintain_inspect_frame_cache()
        while len(self._inspect_frame_cache) > limit:
            self._evict_inspect_frame_cache_node(self._inspect_frame_cache_eviction_candidate())
        while len(self._inspect_baseline_cache) > limit:
            self._inspect_baseline_cache.popitem(last=False)

    def _inspect_frame_cache_eviction_candidate(self) -> int:
        return next(
            (node for node in self._inspect_frame_cache if node not in self._inspect_frame_action_nodes),
            next(iter(self._inspect_frame_cache)),
        )

    def _evict_inspect_frame_cache_node(self, node_id: int) -> None:
        self._inspect_frame_cache.pop(node_id, None)
        self._inspect_frame_action_nodes.discard(node_id)

    def _maintain_inspect_frame_cache(self) -> None:
        now = perf_counter()
        for node_id, frame in tuple(self._inspect_frame_cache.items()):
            if now - frame[4] > self.inspect_frame_cache_ttl_seconds:
                self._evict_inspect_frame_cache_node(node_id)
        total_bytes = sum(int(frame[1].nbytes) for frame in self._inspect_frame_cache.values())
        while total_bytes > self.inspect_frame_cache_max_bytes:
            node_id = self._inspect_frame_cache_eviction_candidate()
            total_bytes -= int(self._inspect_frame_cache[node_id][1].nbytes)
            self._evict_inspect_frame_cache_node(node_id)

    def _invalidate_inspect_cache_node(self, node_id: int) -> None:
        self._inspect_cache_epochs[node_id] = self._inspect_cache_epochs.get(node_id, 0) + 1
        self._evict_inspect_frame_cache_node(node_id)
        self._inspect_baseline_cache.pop(node_id, None)

    def _invalidate_all_inspect_cache(self) -> None:
        self._inspect_cache_global_epoch += 1
        self._inspect_frame_cache.clear()
        self._inspect_baseline_cache.clear()
        self._inspect_frame_action_nodes.clear()
        self._inspect_cache_epochs.clear()

    def _record_screenshot_status(
        self,
        command: str,
        node_id: int,
        screenshot_name: str,
        moved_to_host: bool,
        actions_count: int,
        error: str | None, *, frame_valid: bool | None = None, reason_code: str | None = None,
    ) -> None:
        self.last_screenshot_status = {
            "command": command,
            "node_id": node_id,
            "screenshot_name": screenshot_name,
            "moved_to_host": moved_to_host,
            "actions_count": actions_count,
            "frame_valid": frame_valid, "reason_code": reason_code,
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
        self._maintain_inspect_frame_cache()
        quality = max(1, min(100, int(payload.get("quality") or 80)))
        event_preview = bool(payload.get("event_preview", False)) and not capture_id
        compression_mode = str(payload.get("compression_mode") or "core").strip().lower()
        if compression_mode not in {"core", "backend"}:
            compression_mode = "core"
        encoded = not event_preview and compression_mode == "core"
        encode_mode = "core" if encoded else "backend"
        max_edge = 0 if event_preview else max(0, int(payload.get("max_edge") or 0))
        screenshot_kind = "live" if capture_id else "preview"
        screenshot_name_value = payload.get("screenshot_name")
        if screenshot_name_value is None:
            screenshot_name_value = f"{self.config.core_id}_{node_id}_{screenshot_kind}"
        screenshot_name, _ = self._resolve_screenshot_target(screenshot_name_value)
        capture_deadline = float(payload.get("_capture_deadline_monotonic") or 0)
        self.logger.debug(
            "preview capture started node_id=%s screenshot_name=%s quality=%s max_edge=%s compression_mode=%s live=%s",
            node_id,
            screenshot_name,
            quality,
            max_edge,
            compression_mode,
            bool(capture_id),
        )
        capture = {}
        status = {
            "capture_details": capture,
            "uploaded": False,
            "moved_to_host": False,
            "compression_mode": compression_mode,
            "screenshot_name": screenshot_name,
            "capture_mode": "fallback_png",
            **({"event_preview": True} if event_preview else {}),
        }

        def encode_raw(raw: bytes) -> bytes:
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            if encoded:
                view = resize_image_to_max_edge(view, max_edge)
            bgr = raw_view_to_bgr(view, pixel_format)
            return encode_bgr_frame(bgr, compression_mode=encode_mode, quality=quality, max_edge=0)[0]

        async with self._capture_gate.shared():
            remaining = capture_deadline - perf_counter() if capture_id and capture_deadline else None
            if remaining is not None and remaining <= 0:
                return {**status, "expired": True, "encoded": False, "reason_code": "capture_expired",
                        "error": "preview capture expired before execution"}
            cached = self._inspect_frame_cache.get(node_id) if not capture_id else None
            max_age = float(payload.get("reuse_inspect_max_age_seconds") or 0)
            latest = payload.get("latest_captured_at")
            captured = None
            if (cached and max_age > 0 and perf_counter() - cached[4] <= max_age
                    and (not latest or datetime.fromisoformat(cached[3])
                         > datetime.fromisoformat(latest).astimezone(timezone.utc))):
                self._inspect_frame_cache.move_to_end(node_id)
                image_bytes, _, _ = await self._encode_capture(
                    encode_bgr_frame, cached[1], compression_mode=encode_mode, quality=quality,
                    max_edge=max_edge if encoded else 0,
                )
                if self._inspect_frame_cache.get(node_id) is not cached:
                    return {**status, "expired": True, "reason_code": "capture_expired", "error": "node state changed"}
                status["captured_at"] = cached[3]
                captured = image_bytes, "inspect_cache"
            elif remaining is None or remaining >= 2.5:
                raw_timeout = 8.0 if remaining is None else min(3.0, remaining * 0.5)
                captured = await self._try_capture_raw(
                    node_id, raw_timeout, encode_raw, capture_details=capture,
                    from_bgr=lambda pair: encode_bgr_frame(
                        pair[0], compression_mode=encode_mode, quality=quality, max_edge=max_edge if encoded else 0,
                    )[0],
                    frame_timeout_seconds=HOST_SHM_WAIT_TIMEOUT_SECONDS if live_session_id else SINGLE_FRAME_WAIT_SECONDS,
                )
            if captured is not None:
                image_bytes, capture_mode = captured
                status.update(moved_to_host=True, capture_mode=capture_mode)
            else:
                try:
                    image_bytes = await self._capture_temporary_png(node_id, screenshot_name, status=status)
                    if image_bytes is None:
                        capture["final_reason"] = "not_moved"
                        return {**status, "reason_code": "capture_failed",
                                "error": "screenshot was not moved from shared pictures to temp"}
                    capture["png_host_bytes"] = len(image_bytes)
                    if encoded:
                        capture["png_decode_ok"] = False
                        image_bytes = await self._encode_capture(self._encode_preview_jpeg, image_bytes, quality, max_edge)
                        capture["png_decode_ok"] = True
                    else:
                        validate_png_ihdr_dimensions(image_bytes)
                except CAPTURE_IO_ERRORS as error:
                    if _capture_reason(error) == "node_not_running":
                        raise
                    code = "invalid_frame" if status["moved_to_host"] else "capture_failed"
                    capture["final_reason"] = code
                    return {**status, "reason_code": code, "encoded": False, "error": str(error)[:512]}
            if capture_id and capture_deadline and perf_counter() >= capture_deadline:
                return {**status, "expired": True, "reason_code": "capture_expired", "error": "preview capture expired"}
            status.setdefault("captured_at", self._timestamp())
        if encoded:
            self.logger.debug("preview jpg encoded node_id=%s screenshot_name=%s quality=%s bytes=%s", node_id, screenshot_name, quality, len(image_bytes))
        content_type = "image/jpeg" if encoded else "image/png"
        status.update(encoded=encoded, quality=quality, max_edge=max_edge, uploaded_format=content_type)
        if capture_id:
            return await self._finish_preview(status, self._upload_live_preview, node_id, image_bytes,
                                              capture_id, live_session_id, content_type)
        return await self._finish_preview(status, self._upload_preview, node_id, image_bytes, content_type,
                                          status["captured_at"], event_preview, payload.get("request_id"))

    def _remove_capture_pngs(self, paths: EmulatorPaths, screenshot_name: str) -> None:
        for directory in (paths.temp_screenshots, paths.temp_folder):
            try:
                path = resolve_screenshot_path(directory, screenshot_name)
                if path == Path(directory).resolve() / f"{screenshot_name}.png":
                    path.unlink(missing_ok=True)
            except (ValueError, OSError) as error:
                self.logger.warning("preview cleanup failed screenshot_name=%s directory=%s: %s", screenshot_name, directory, error)

    async def _publish_screenshot_preview(self, node_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        self._maintain_inspect_frame_cache()
        quality = max(1, min(100, int(payload.get("quality") or 80)))
        compression_mode = str(payload.get("compression_mode") or "core").strip().lower()
        if compression_mode not in {"core", "backend"}:
            compression_mode = "core"
        event_preview = bool(payload.get("event_preview", False))
        encoded = not event_preview and compression_mode == "core"
        content_type = "image/jpeg" if encoded else "image/png"
        max_edge = max(0, int(payload.get("max_edge") or 0)) if encoded else 0
        async with self._capture_gate.shared():
            screenshot_name, png_path = self._resolve_existing_screenshot(payload.get("screenshot_name"))
            frame = self._inspect_frame_cache.get(node_id)
            if frame is not None and frame[0] != screenshot_name:
                frame = None
            captured_at = str(payload.get("captured_at") or "") or None
            if frame is not None:
                self._inspect_frame_cache.move_to_end(node_id)
                captured_at = captured_at or frame[3]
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
                node_id, screenshot_name, png_path, quality, compression_mode, captured_at,
            )
            capture = status["capture_details"] = {}
            if not status["moved_to_host"]:
                capture["final_reason"] = "not_moved"
                return {**status, "reason_code": "capture_failed", "error": "source screenshot png not found"}
            try:
                if frame is not None:
                    if encoded:
                        image_bytes = await self._encode_capture(self._encode_preview_bgr_jpeg, frame[1], quality, max_edge)
                    else:
                        image_bytes, _, _ = await self._encode_capture(
                            encode_bgr_frame, frame[1], compression_mode="backend", quality=quality, max_edge=0,
                        )
                else:
                    image_bytes = await asyncio.to_thread(png_path.read_bytes)
                    capture["png_host_bytes"] = len(image_bytes)
                    validate_png_ihdr_dimensions(image_bytes)
                    if encoded:
                        capture["png_decode_ok"] = False
                        image_bytes = await self._encode_capture(self._encode_preview_jpeg, image_bytes, quality, max_edge)
                        capture["png_decode_ok"] = True
            except (OSError, ValueError, cv2.error) as error:
                capture["final_reason"] = "invalid_frame"
                return {**status, "encoded": False, "reason_code": "invalid_frame", "error": str(error)[:512]}
        status.update(encoded=encoded, uploaded_format=content_type)
        result = await self._finish_preview(status, self._upload_preview, node_id, image_bytes, content_type,
                                            captured_at, event_preview)
        if event_preview and result.get("uploaded") and self._inspect_frame_cache.get(node_id) is frame:
            self._inspect_frame_action_nodes.discard(node_id)
        return result

    async def _finish_preview(self, status: dict[str, Any], upload: Callable, *args: Any) -> dict[str, Any]:
        try:
            await asyncio.to_thread(upload, *args)
        except (RuntimeError, OSError, httpx.HTTPError) as error:
            if isinstance(error, (CommandCancelledError, CommandDeadlineExceededError)):
                raise
            message = str(error)[:512]
            if re.search(r"HTTP (?:Error )?410\b", message):
                status["capture_details"]["final_reason"] = "capture_expired"
                return {**status, "expired": True, "reason_code": "capture_expired", "error": message}
            if re.search(r"HTTP (?:Error )?40[13]\b", message):
                reason = "upload_auth_failed"
            elif isinstance(error, (OSError, httpx.HTTPError)) or "upload failed" in message:
                reason = "upload_failed"
            else:
                reason = "capture_internal_error"
            status["capture_details"]["final_reason"] = reason
            self.logger.debug("preview upload failed: %s", message,
                              extra={"node_id": args[0], "error_code": f"preview:{args[0]}:{reason}"})
            raise PreviewCommandError(message, {**status, "error": message, "reason_code": reason}) from error
        return {**status, "uploaded": True}

    def _upload_preview(
        self,
        node_id: int,
        data: bytes,
        content_type: str = "image/jpeg",
        captured_at: str | None = None,
        event_preview: bool = False,
        request_id: str | None = None,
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
        if request_id:
            headers["X-Preview-Request-Id"] = request_id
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
    parser.add_argument("--supervised", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--log-dir", default="data/logs", help="Directory for core agent log files. Default: data/logs.")
    parser.add_argument("--log-file", default=None, help="Explicit core agent log file path. Overrides --log-dir.")
    parser.add_argument("--file-log-level", default="WARNING", help="Core agent file log level. Default: WARNING.")
    parser.add_argument("--console-log-level", default="WARNING", help="Core agent console log level. Default: WARNING.")
    args = parser.parse_args()
    config_load_result = load_core_agent_config_result(args.config)
    config = config_load_result.value
    redact = Redactor(config)
    log_path = Path(args.log_file) if args.log_file else Path(args.log_dir) / f"core_agent_{config.core_id}.log"
    print(
        redact.text(f"核心启动中 core_id={config.core_id} backend={config.backend_ws_url} log={log_path}"),
        flush=True,
    )
    logger = configure_core_agent_logging(
        config.core_id,
        log_dir=args.log_dir,
        log_file=args.log_file,
        file_log_level=args.file_log_level,
        console_log_level=args.console_log_level,
        redact=redact,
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
    agent = CoreAgent(config, config_path=args.config, test_mode=args.test_mode, logger=logger,
                      redact=redact, supervised=args.supervised)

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
        if agent.process_restart_requested:
            raise SystemExit(CORE_RESTART_EXIT_CODE)
    except KeyboardInterrupt:
        agent._status("收到 Ctrl+C，正在退出")
        agent._status("核心已退出")


if __name__ == "__main__":
    main()
