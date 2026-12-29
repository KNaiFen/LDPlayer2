from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, time
from enum import Enum
import hashlib
import os
from pathlib import Path
import re
import stat
from typing import Any

from .config_recovery import load_json_config, write_json_with_last_good
from .identity import node_key, validate_core_id
from .proxy_config import ProxySettings, parse_proxy_settings


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"

EMULATOR_PATH_FIELDS = (
    "dnconsole",
    "ldconsole",
    "ldexe",
    "adb",
    "temp_folder",
    "output_folder",
    "temp_screenshots",
)
GLOBAL_SETTING_FIELDS = ("fps", "audio", "fastplay", "cleanmode")
RUNTIME_MINIMUMS = {
    "max_running_nodes": 1,
    "screenshot_interval_seconds": 1,
    "loop_interval_seconds": 1,
    "idle_reset_sleep_seconds": 0,
    "adb_restart_sleep_seconds": 0,
    "patch_death_extra_minutes": 0,
    "cooldown_minutes": 0,
    "random_sleep_base_seconds": 0,
    "random_sleep_extra_seconds": 0,
    "min_screenshot_bytes": 0,
}
CORE_TOKEN_MIN_RANDOM_BYTES = 32
CORE_TOKEN_MIN_URLSAFE_LENGTH = 43
CORE_TOKEN_MAX_LENGTH = 256
CORE_TOKEN_PATTERN = re.compile(
    rf"[A-Za-z0-9_-]{{{CORE_TOKEN_MIN_URLSAFE_LENGTH},{CORE_TOKEN_MAX_LENGTH}}}"
)


@dataclass(frozen=True)
class EmulatorPaths:
    dnconsole: str
    ldconsole: str
    ldexe: str
    adb: str
    temp_folder: str
    output_folder: str
    temp_screenshots: str


@dataclass(frozen=True)
class ConsoleSettings:
    metrics_db: str = "data/ldplayer2_metrics.sqlite3"
    frontend_dist: str = "frontend/dist"
    poll_interval_seconds: int = 5
    screenshot_cache_seconds: int = 2
    cors_origins: tuple[str, ...] = ("http://127.0.0.1:5173", "http://localhost:5173")
    auth_username: str = "admin"
    auth_password: str = ""
    preview_jpeg_quality: int = 80
    preview_large_max_edge: int = 0
    preview_thumbnail_max_edge: int = 142
    preview_thumbnail_jpeg_quality: int = 52
    preview_live_max_edge: int = 480
    preview_live_jpeg_quality: int = 65
    preview_compression_mode: str = "core"
    preview_active_interval_seconds: int = 30
    preview_inactive_interval_seconds: int = 3600
    preview_request_spacing_seconds: int = 1
    preview_history_limit: int = 360
    preview_event_retention_days: int = 7
    timeline_event_retention_days: int = 7
    script_trace_abnormal_enabled: bool = True
    script_trace_abnormal_retention_days: int = 7
    script_trace_abnormal_max_mb: int = 200
    script_trace_completed_enabled: bool = True
    script_trace_completed_retention_days: int = 3
    script_trace_completed_max_mb: int = 100
    script_trace_capture_max_kb: int = 1024
    script_trace_live_max_kb: int = 1024
    backend_auto_restart_enabled: bool = False
    core_auto_restart_enabled: bool = False
    auto_restart_debounce_seconds: int = 5
    task_center_auto_run_on_backend_startup: bool = False

    def __post_init__(self) -> None:
        booleans = {
            "backend_auto_restart_enabled": self.backend_auto_restart_enabled,
            "core_auto_restart_enabled": self.core_auto_restart_enabled,
            "task_center_auto_run_on_backend_startup": self.task_center_auto_run_on_backend_startup,
        }
        for field_name, value in booleans.items():
            if not isinstance(value, bool):
                raise ValueError(f"console.{field_name} must be boolean")
        qualities = {
            "preview_jpeg_quality": self.preview_jpeg_quality,
            "preview_thumbnail_jpeg_quality": self.preview_thumbnail_jpeg_quality,
            "preview_live_jpeg_quality": self.preview_live_jpeg_quality,
        }
        for field_name, value in qualities.items():
            if not 1 <= int(value) <= 100:
                raise ValueError(f"console.{field_name} must be between 1 and 100")
        large_max_edge = int(self.preview_large_max_edge)
        thumbnail_max_edge = int(self.preview_thumbnail_max_edge)
        live_max_edge = int(self.preview_live_max_edge)
        if large_max_edge < 0:
            raise ValueError("console.preview_large_max_edge must be at least 0")
        if thumbnail_max_edge < 1:
            raise ValueError("console.preview_thumbnail_max_edge must be at least 1")
        if live_max_edge < 1:
            raise ValueError("console.preview_live_max_edge must be at least 1")
        if large_max_edge and thumbnail_max_edge > large_max_edge:
            raise ValueError("console.preview_thumbnail_max_edge must not exceed preview_large_max_edge")
        if int(self.timeline_event_retention_days) < 1:
            raise ValueError("console.timeline_event_retention_days must be at least 1")
        for field_name in (
            "script_trace_abnormal_retention_days",
            "script_trace_abnormal_max_mb",
            "script_trace_completed_retention_days",
            "script_trace_completed_max_mb",
        ):
            if type(getattr(self, field_name)) is not int or getattr(self, field_name) < 1:
                raise ValueError(f"console.{field_name} must be an integer at least 1")
        for field_name in ("script_trace_abnormal_enabled", "script_trace_completed_enabled"):
            if not isinstance(getattr(self, field_name), bool):
                raise ValueError(f"console.{field_name} must be boolean")
        for field_name in ("script_trace_capture_max_kb", "script_trace_live_max_kb"):
            value = getattr(self, field_name)
            if type(value) is not int or not 64 <= value <= 4096:
                raise ValueError(f"console.{field_name} must be an integer between 64 and 4096")


@dataclass(frozen=True)
class RuntimeSettings:
    max_running_nodes: int
    screenshot_interval_seconds: int
    loop_interval_seconds: int
    idle_reset_sleep_seconds: int
    adb_restart_sleep_seconds: int
    patch_death_extra_minutes: int
    cooldown_minutes: int
    random_sleep_base_seconds: int
    random_sleep_extra_seconds: int
    min_screenshot_bytes: int
    max_auto_reboots_per_run: int = 2
    host_memory_guard_min_avail_mib: int = 3584
    host_memory_guard_resume_hysteresis_mib: int = 1024
    host_memory_guard_per_vm_reserve_mib: int = 1331
    max_total_running_nodes: int | None = None

    @property
    def effective_max_total_running_nodes(self) -> int:
        return self.max_running_nodes if self.max_total_running_nodes is None else self.max_total_running_nodes


@dataclass(frozen=True)
class GlobalSettings:
    fps: int
    audio: int
    fastplay: int
    cleanmode: int


@dataclass(frozen=True)
class PerformanceModeConfig:
    enabled: bool = False
    etc_to_bc: bool = False
    downsample_format: str = "16f"
    skip_minimized_present: bool = False
    tune_running: bool = False
    allow_third_party_layers: bool = False
    hidden_active_fps: int = 0
    hidden_idle_fps: int = 0
    hidden_idle_delay_ms: int = 3000
    affinity_mode: str = "none"


@dataclass(frozen=True)
class BootFlowTapStep:
    x: int
    y: int
    delay_ms: int = 1000


@dataclass(frozen=True)
class BootFlowConfig:
    mode: str = "record"
    guest_memory_trim_enabled: bool = False
    proxy_enabled: bool = True
    proxy_package: str = "com.github.shadowsocks"
    proxy_connect_mode: str = "quick_toggle"
    proxy_tap_x: int = 0
    proxy_tap_y: int = 0
    proxy_verify_vpn: bool = True
    proxy_timeout_seconds: int = 20
    executor_enabled: bool = True
    executor_package: str = "com.xxexecutor.app"
    executor_ready_delay_seconds: int = 3
    game_package: str = "com.tanyu.cjhwy"
    game_activity: str = ""
    game_wait_mode: str = "delay"
    game_wait_seconds: int = 15
    game_ready_region: str = ""
    game_ready_hashes: tuple[str, ...] = ()
    game_ready_max_distance: int = 10
    game_ready_timeout_seconds: int = 45
    game_ready_fallback_start: bool = True
    script_trigger_mode: str = "executor_intent"
    script_auto_confirm_ui: bool = True
    script_tap_steps: tuple[BootFlowTapStep, ...] = ()


@dataclass(frozen=True)
class DiskCompactScheduleConfig:
    enabled: bool = False
    interval_days: int = 30
    window_start: str = "05:00"
    window_end: str = "07:00"
    drain_timeout_minutes: int = 45
    target_node_ids: tuple[int, ...] | None = None
    min_savings_mib: int = 64
    repair_duplicate_gte: bool = True
    repair_ext4: bool = True
    keep_backup: bool = True
    compress_system: bool = False


@dataclass(frozen=True)
class CoreOpsConfig:
    toolkit_dir: str = ""
    runtime_detection_mode: str = "screenshot_only"
    hide_window_enabled: bool = False
    launch_mode: str = "standard"
    graceful_shutdown_enabled: bool = False
    maintenance_concurrency: int = 4
    performance_mode: PerformanceModeConfig = field(default_factory=PerformanceModeConfig)
    boot_flow: BootFlowConfig = field(default_factory=BootFlowConfig)
    disk_compact_schedule: DiskCompactScheduleConfig = field(default_factory=DiskCompactScheduleConfig)
    vm_config_guard_enabled: bool = False
    memory_pressure_patrol_enabled: bool = False
    headless_shared_system_vmdk_enabled: bool = False


@dataclass(frozen=True)
class CoreConfig:
    id: str
    name: str
    token: str
    paths: EmulatorPaths
    global_settings: GlobalSettings
    cpu_affinity_enabled: bool = False
    ops: CoreOpsConfig = field(default_factory=CoreOpsConfig)


ClickTargets = dict[str, tuple[int, int]]


class Mode(Enum):
    Run = "Run"
    Run_Chicken = "Run_Chicken"
    Run_World = "Run_World"
    Run_PIG = "Run_PIG"
    Run_Patch = "Run_Patch"
    Quit = "Quit"
    Quit_Good = "Quit_Good"
    Quit_Patch = "Quit_Patch"
    ReBoot = "ReBoot"
    ReBoot_Patch = "ReBoot_Patch"
    Click = "Click"


@dataclass(frozen=True)
class RuntimeWindow:
    start_hour: int
    start_minute: int
    end_hour: int
    end_minute: int
    date: str | None = None

    def contains(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        if self.date and now.date().isoformat() != self.date:
            return False
        start_time = datetime.combine(now.date(), time(self.start_hour, self.start_minute))
        end_time = datetime.combine(now.date(), time(self.end_hour, self.end_minute))
        return start_time <= now < end_time

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.start_hour, self.start_minute, self.end_hour, self.end_minute)


@dataclass(frozen=True, init=False)
class ScheduleWindow:
    start: str
    end: str
    mode_id: str

    def __init__(self, start: str, end: str, mode_id: str | None = None, mode: str | None = None) -> None:
        resolved_mode_id = mode_id if mode_id is not None else mode
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "mode_id", str(resolved_mode_id or ""))

    @property
    def mode(self) -> str:
        return self.mode_id

    def contains(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        start_hour, start_minute = parse_hhmm(self.start)
        end_hour, end_minute = parse_hhmm(self.end)
        start_time = datetime.combine(now.date(), time(start_hour, start_minute))
        end_time = datetime.combine(now.date(), time(end_hour, end_minute))
        return start_time <= now < end_time

    def as_tuple(self) -> tuple[int, int, int, int]:
        start_hour, start_minute = parse_hhmm(self.start)
        end_hour, end_minute = parse_hhmm(self.end)
        return (start_hour, start_minute, end_hour, end_minute)

    def key(self, plan_id: str) -> str:
        return f"{plan_id}:{self.start}-{self.end}:{self.mode_id}"


@dataclass(frozen=True)
class ActiveTaskStep:
    type: str
    package_name: str | None = None
    activity: str | None = None
    x: int | None = None
    y: int | None = None
    seconds: int | None = None
    target: str | None = None


@dataclass(frozen=True)
class ActiveTask:
    id: str
    name: str
    enabled: bool
    start_after_seconds: int
    steps: tuple[ActiveTaskStep, ...]


@dataclass(frozen=True)
class NodeConfig:
    core_id: str
    node_id: int
    id: int
    name: str
    plan_id: str | None = None
    automation_enabled: bool = True
    runtime_windows: tuple[RuntimeWindow, ...] | None = None

    @property
    def key(self) -> str:
        return node_key(self.core_id, self.node_id)


@dataclass(frozen=True)
class ModeSequenceStep:
    cycle: int
    priority: str
    require_success: bool
    death_minutes: int
    active_tasks: tuple[ActiveTask, ...] = ()


@dataclass(frozen=True)
class SchedulerMode:
    id: str
    name: str = ""
    repeat_last_cycle: bool = False
    sequence: tuple[ModeSequenceStep, ...] = ()


@dataclass(frozen=True)
class SchedulePlan:
    id: str
    name: str
    schedule: tuple[ScheduleWindow, ...]


@dataclass(frozen=True)
class SchedulerConfig:
    modes: dict[str, SchedulerMode]
    plans: tuple[SchedulePlan, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotificationEmailConfig:
    enabled: bool = False
    host: str = ""
    port: int = 465
    username: str = ""
    password: str = ""
    security: str = "ssl"
    from_name: str = "LDPlayer2"
    from_email: str = ""
    timeout_seconds: int = 10


@dataclass(frozen=True)
class NotificationDefaults:
    recipients: tuple[str, ...] = ()
    subject_prefix: str = ""


@dataclass(frozen=True)
class NotificationScope:
    type: str
    core_id: str | None = None
    node_id: int | None = None


@dataclass(frozen=True)
class NotificationTrigger:
    type: str
    window_minutes: int | None = None
    threshold: int | None = None
    severities: tuple[str, ...] = ()
    send_time: str | None = None
    range: str | None = None
    conditions: tuple[str, ...] = ()


PROXY_ANOMALY_CONDITIONS = (
    "gateway_offline", "gateway_error", "egress_auto_disabled", "egress_unhealthy",
    "ddns_failed", "monitor_degraded",
)


@dataclass(frozen=True)
class NotificationPolicy:
    id: str
    name: str
    enabled: bool
    kind: str
    channel: str
    scope: NotificationScope
    recipients: tuple[str, ...] | None = None
    cooldown_minutes: int = 0
    trigger: NotificationTrigger = field(default_factory=lambda: NotificationTrigger(type=""))


@dataclass(frozen=True)
class NotificationSettings:
    email: NotificationEmailConfig = field(default_factory=NotificationEmailConfig)
    defaults: NotificationDefaults = field(default_factory=NotificationDefaults)
    policies: tuple[NotificationPolicy, ...] = ()
    enabled: bool = True


@dataclass(frozen=True)
class ScreenshotDetectionCondition:
    type: str
    region: str
    image: str | None = None
    hashes: tuple[str, ...] = ()
    max_distance: int | None = None
    min_distance: int | None = None


@dataclass(frozen=True)
class ScreenshotDetectionAction:
    type: str
    target: str | None = None
    amount: int | None = None


@dataclass(frozen=True)
class ScreenshotDetectionRule:
    id: str
    enabled: bool
    conditions: tuple[ScreenshotDetectionCondition, ...]
    action: ScreenshotDetectionAction
    stop_on_match: bool = True


@dataclass(frozen=True)
class ScreenshotDetectionConfig:
    regions: dict[str, tuple[int, int, int, int]]
    rules: tuple[ScreenshotDetectionRule, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    paths: EmulatorPaths
    console: ConsoleSettings
    global_settings: GlobalSettings
    cores: tuple[CoreConfig, ...]
    runtime: RuntimeSettings
    click_targets: ClickTargets
    nodes: tuple[NodeConfig, ...]
    scheduler: SchedulerConfig
    hash_list: dict[str, str]
    screenshot_detection: ScreenshotDetectionConfig
    notifications: NotificationSettings = field(default_factory=NotificationSettings)
    proxy: ProxySettings = field(default_factory=ProxySettings)

    @property
    def indexes(self) -> tuple[int, ...]:
        return tuple(node.id for node in self.nodes)

    @property
    def node_keys(self) -> tuple[str, ...]:
        return tuple(node.key for node in self.nodes)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    return load_json_config(path, parse_config).value


def parse_config(raw: dict[str, Any]) -> AppConfig:
    if not isinstance(raw, dict):
        raise ValueError("configuration root must be an object")
    legacy_top_level = sorted({"schedule", "no_need_lot_indexes", "indexes", "paths", "global_settings"} & set(raw))
    if legacy_top_level:
        raise ValueError(f"legacy top-level config fields are no longer supported: {legacy_top_level}")
    console_raw = raw.get("console", {})
    if not isinstance(console_raw, dict):
        raise ValueError("console must be an object")
    console_raw = migrate_console_preview_settings(console_raw)
    if "core_tokens" in console_raw or "core_tokens_text" in console_raw:
        raise ValueError("console.core_tokens is no longer supported; configure cores[].token")
    console = _parse_console_settings(console_raw)
    cores = parse_cores(raw.get("cores"))
    default_core = next((core for core in cores if core.id == "default"), cores[0])
    runtime = _parse_runtime_settings(raw.get("runtime"))
    nodes = parse_nodes(raw.get("nodes"))
    core_ids = {core.id for core in cores}
    missing_core_ids = sorted({node.core_id for node in nodes} - core_ids)
    if missing_core_ids:
        raise ValueError(f"nodes reference unknown core ids: {missing_core_ids}")
    hash_list = parse_hash_list(raw.get("hash_list"))
    click_targets = parse_click_targets(raw.get("click_targets"))
    scheduler = parse_scheduler_config(raw, nodes=nodes, runtime=runtime)
    screenshot_detection = parse_screenshot_detection(
        raw.get("screenshot_detection"),
        hash_list=hash_list,
        click_targets=click_targets,
    )
    notifications = parse_notifications(raw.get("notifications"))
    _validate_notification_scope_references(notifications, cores=cores, nodes=nodes)
    return AppConfig(
        paths=default_core.paths,
        console=console,
        global_settings=default_core.global_settings,
        cores=cores,
        runtime=runtime,
        click_targets=click_targets,
        nodes=nodes,
        scheduler=scheduler,
        hash_list=hash_list,
        screenshot_detection=screenshot_detection,
        notifications=notifications,
        proxy=parse_proxy_settings(raw.get("proxy", {}), core_ids),
    )


def migrate_console_preview_settings(raw: Any) -> dict[str, Any]:
    console_raw = dict(raw) if isinstance(raw, dict) else {}
    if "preview_thumbnail_max_edge" not in console_raw:
        console_raw["preview_thumbnail_max_edge"] = console_raw.get("preview_timeline_max_edge", 142)
    if "preview_thumbnail_jpeg_quality" not in console_raw:
        console_raw["preview_thumbnail_jpeg_quality"] = console_raw.get("preview_timeline_jpeg_quality", 52)
    console_raw.setdefault("preview_live_max_edge", 480)
    console_raw.setdefault("preview_live_jpeg_quality", 65)
    for legacy_key in (
        "preview_small_max_edge",
        "preview_small_jpeg_quality",
        "preview_timeline_max_edge",
        "preview_timeline_jpeg_quality",
    ):
        console_raw.pop(legacy_key, None)
    return console_raw


def _required_config_object(value: Any, label: str, expected_fields: tuple[str, ...], *,
                            optional_fields: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    missing = [field for field in expected_fields if field not in value]
    if missing:
        raise ValueError(f"{label} is missing required fields: {', '.join(missing)}")
    unknown = sorted(set(value) - set(expected_fields) - set(optional_fields))
    if unknown:
        raise ValueError(f"{label} contains unknown fields: {', '.join(unknown)}")
    return value


def _required_config_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{label} cannot be empty")
    return text


def _required_config_secret(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if not value.strip():
        raise ValueError(f"{label} cannot be empty")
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


def _parse_emulator_paths(value: Any, label: str) -> EmulatorPaths:
    raw = _required_config_object(value, label, EMULATOR_PATH_FIELDS)
    return EmulatorPaths(**{
        field: _required_config_text(raw[field], f"{label}.{field}")
        for field in EMULATOR_PATH_FIELDS
    })


def _parse_global_settings(value: Any, label: str) -> GlobalSettings:
    raw = _required_config_object(value, label, GLOBAL_SETTING_FIELDS)
    return GlobalSettings(
        fps=_config_int_at_least(raw["fps"], f"{label}.fps", 1),
        audio=_config_int_between(raw["audio"], f"{label}.audio", 0, 1),
        fastplay=_config_int_between(raw["fastplay"], f"{label}.fastplay", 0, 1),
        cleanmode=_config_int_between(raw["cleanmode"], f"{label}.cleanmode", 0, 1),
    )


def _parse_runtime_settings(value: Any) -> RuntimeSettings:
    memory_fields = ("host_memory_guard_min_avail_mib", "host_memory_guard_resume_hysteresis_mib",
                     "host_memory_guard_per_vm_reserve_mib")
    limit_field = "max_auto_reboots_per_run"
    total_limit_field = "max_total_running_nodes"
    raw = _required_config_object(value, "runtime", tuple(RUNTIME_MINIMUMS),
                                  optional_fields=(limit_field, total_limit_field, *memory_fields))
    settings = {
        field: _config_int_at_least(raw[field], f"runtime.{field}", minimum)
        for field, minimum in RUNTIME_MINIMUMS.items()
    }
    for field in memory_fields:
        if field in raw:
            settings[field] = _config_int_at_least(raw[field], f"runtime.{field}", 0)
    if limit_field in raw:
        settings[limit_field] = _config_int_between(raw[limit_field], f"runtime.{limit_field}", 1, 10)
    if total_limit_field in raw and raw[total_limit_field] is not None:
        total_limit = _config_int_at_least(raw[total_limit_field], f"runtime.{total_limit_field}", settings["max_running_nodes"])
        settings[total_limit_field] = total_limit
    else:
        settings[total_limit_field] = None
    return RuntimeSettings(**settings)


def _parse_console_settings(raw: dict[str, Any]) -> ConsoleSettings:
    _ensure_known_keys(raw, {item.name for item in fields(ConsoleSettings)}, "console")
    if "cors_origins" in raw:
        origins = raw["cors_origins"]
        if not isinstance(origins, list) or any(not isinstance(origin, str) or not origin.strip() for origin in origins):
            raise ValueError("console.cors_origins must be a list of non-empty strings")
        raw["cors_origins"] = tuple(origins)
    if raw.get("preview_compression_mode", "core") not in ("core", "backend"):
        raise ValueError("console.preview_compression_mode must be 'core' or 'backend'")

    minimums = {
        "poll_interval_seconds": 1,
        "screenshot_cache_seconds": 0,
        "preview_large_max_edge": 0,
        "preview_thumbnail_max_edge": 1,
        "preview_live_max_edge": 1,
        "preview_active_interval_seconds": 1,
        "preview_inactive_interval_seconds": 1,
        "preview_request_spacing_seconds": 0,
        "preview_history_limit": 1,
        "preview_event_retention_days": 1,
        "timeline_event_retention_days": 1,
        "script_trace_abnormal_retention_days": 1,
        "script_trace_abnormal_max_mb": 1,
        "script_trace_completed_retention_days": 1,
        "script_trace_completed_max_mb": 1,
        "auto_restart_debounce_seconds": 1,
    }
    quality_fields = (
        "preview_jpeg_quality",
        "preview_thumbnail_jpeg_quality",
        "preview_live_jpeg_quality",
    )
    for field, minimum in minimums.items():
        if field in raw:
            raw[field] = _config_int_at_least(raw[field], f"console.{field}", minimum)
    for field in quality_fields:
        if field in raw:
            raw[field] = _config_int_between(raw[field], f"console.{field}", 1, 100)
    for field in ("script_trace_capture_max_kb", "script_trace_live_max_kb"):
        if field in raw:
            raw[field] = _config_int_between(raw[field], f"console.{field}", 64, 4096)
    for field in (
        "backend_auto_restart_enabled",
        "core_auto_restart_enabled",
        "task_center_auto_run_on_backend_startup",
        "script_trace_abnormal_enabled",
        "script_trace_completed_enabled",
    ):
        if field in raw and not isinstance(raw[field], bool):
            raise ValueError(f"console.{field} must be boolean")
    raw["metrics_db"] = _resolve_console_path(
        raw.get("metrics_db", "data/ldplayer2_metrics.sqlite3"),
        "console.metrics_db",
        ("data",),
        allow_root=False,
    )
    raw["frontend_dist"] = _resolve_console_path(
        raw.get("frontend_dist", "frontend/dist"),
        "console.frontend_dist",
        ("frontend", "dist"),
        allow_root=True,
    )
    raw["auth_username"] = _required_config_text(raw.get("auth_username"), "console.auth_username")
    raw["auth_password"] = _required_config_secret(raw.get("auth_password"), "console.auth_password")
    return ConsoleSettings(**raw)


def _resolve_console_path(
    value: Any,
    label: str,
    allowed_parts: tuple[str, ...],
    *,
    allow_root: bool,
) -> str:
    text = _required_config_text(value, label)
    if "\x00" in text:
        raise ValueError(f"{label} contains an invalid character")
    configured = Path(text)
    if ".." in configured.parts:
        raise ValueError(f"{label} must not contain parent traversal")

    project_root = PROJECT_ROOT.resolve(strict=False)
    allowed_root = project_root.joinpath(*allowed_parts)
    candidate = configured if configured.is_absolute() else project_root / configured
    lexical_candidate = Path(os.path.abspath(candidate))
    if not lexical_candidate.is_relative_to(project_root):
        raise ValueError(f"{label} must stay inside the project directory")
    if _path_has_link(project_root, allowed_root) or _path_has_link(project_root, lexical_candidate):
        raise ValueError(f"{label} must not use symbolic links or junctions")

    resolved_allowed_root = allowed_root.resolve(strict=False)
    resolved_candidate = lexical_candidate.resolve(strict=False)
    if not resolved_candidate.is_relative_to(resolved_allowed_root):
        raise ValueError(f"{label} is outside its allowed directory")
    if not allow_root and resolved_candidate == resolved_allowed_root:
        raise ValueError(f"{label} must name a file inside its allowed directory")
    return str(resolved_candidate)


def _path_has_link(project_root: Path, candidate: Path) -> bool:
    try:
        relative = candidate.relative_to(project_root)
    except ValueError:
        return True
    current = project_root
    for part in relative.parts:
        current /= part
        try:
            current_stat = os.lstat(current)
        except FileNotFoundError:
            break
        except OSError as error:
            raise ValueError("console path cannot be inspected safely") from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        file_attributes = getattr(current_stat, "st_file_attributes", 0)
        if stat.S_ISLNK(current_stat.st_mode) or bool(reparse_flag and file_attributes & reparse_flag):
            return True
        is_junction = getattr(current, "is_junction", None)
        if callable(is_junction):
            try:
                if is_junction():
                    return True
            except OSError as error:
                raise ValueError("console path cannot be inspected safely") from error
    return False


def parse_cores(raw: Any) -> tuple[CoreConfig, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("cores must be a non-empty list")
    cores: list[CoreConfig] = []
    seen: set[str] = set()
    for item in raw:
        core = _parse_core_config(item)
        if core.id in seen:
            raise ValueError(f"cores contains duplicate core id: {core.id}")
        seen.add(core.id)
        cores.append(core)
    return tuple(cores)


def cores_to_raw(cores: tuple[CoreConfig, ...]) -> list[dict[str, Any]]:
    return [
        {
            "id": core.id,
            "name": core.name,
            "token": core.token,
            "paths": _paths_to_raw(core.paths),
            "global_settings": _global_settings_to_raw(core.global_settings),
            "cpu_affinity_enabled": core.cpu_affinity_enabled,
            "ops": core_ops_to_raw(core.ops),
        }
        for core in cores
    ]


def core_token_fingerprint(token: str) -> str:
    digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    return f"sha256:{digest[:16]}"


def validate_core_token_candidate(token: Any, field_name: str) -> str:
    normalized = str(token or "").strip()
    if CORE_TOKEN_PATTERN.fullmatch(normalized) is None:
        raise ValueError(
            f"{field_name} must be {CORE_TOKEN_MIN_URLSAFE_LENGTH}-{CORE_TOKEN_MAX_LENGTH} "
            f"URL-safe characters generated from at least {CORE_TOKEN_MIN_RANDOM_BYTES} bytes of random data"
        )
    return normalized


def cores_to_public_raw(cores: tuple[CoreConfig, ...]) -> list[dict[str, Any]]:
    return [
        {
            "id": core.id,
            "name": core.name,
            "token_configured": bool(core.token),
            "token_fingerprint": core_token_fingerprint(core.token),
            "paths": _paths_to_raw(core.paths),
            "global_settings": _global_settings_to_raw(core.global_settings),
            "cpu_affinity_enabled": core.cpu_affinity_enabled,
            "ops": core_ops_to_raw(core.ops),
        }
        for core in cores
    ]


def _parse_core_config(raw: Any) -> CoreConfig:
    if not isinstance(raw, dict):
        raise ValueError("cores item must be an object")
    _ensure_known_keys(
        raw,
        {"id", "name", "token", "paths", "global_settings", "cpu_affinity_enabled", "ops"},
        "cores item",
    )
    core_id = validate_core_id(str(raw.get("id", "")))
    name = str(raw.get("name") or core_id).strip()
    if not name:
        raise ValueError(f"core {core_id} name cannot be empty")
    token = str(raw.get("token") or "").strip()
    if not token:
        raise ValueError(f"core {core_id} token cannot be empty")
    cpu_affinity_enabled = raw.get("cpu_affinity_enabled", False)
    if not isinstance(cpu_affinity_enabled, bool):
        raise ValueError(f"core {core_id} cpu_affinity_enabled must be boolean")
    return CoreConfig(
        id=core_id,
        name=name,
        token=token,
        paths=_parse_emulator_paths(raw.get("paths"), f"core {core_id} paths"),
        global_settings=_parse_global_settings(raw.get("global_settings"), f"core {core_id} global_settings"),
        cpu_affinity_enabled=cpu_affinity_enabled,
        ops=parse_core_ops(raw.get("ops", {})),
    )


def _parse_ops_fields(raw, defaults, label, *, exclude=()):
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    _ensure_known_keys(raw, {item.name for item in fields(defaults)} - set(exclude), label)
    for key, value in raw.items():
        default = getattr(defaults, key)
        if type(default) in (bool, int, str) and type(value) is not type(default):
            raise ValueError(f"{label}.{key} must be {type(default).__name__}")
    return replace(defaults, **raw)


def parse_performance_mode(raw: Any) -> PerformanceModeConfig:
    value = _parse_ops_fields(raw, PerformanceModeConfig(), "ops.performance_mode")
    if value.downsample_format not in ("32f", "16f", "r11g11b10f", "8", "singlepass"):
        raise ValueError("ops.performance_mode.downsample_format is invalid")
    if not 0 <= value.hidden_active_fps <= 60 or not 0 <= value.hidden_idle_fps <= 60:
        raise ValueError("ops.performance_mode hidden FPS must be between 0 and 60")
    if value.hidden_active_fps > 0 and value.hidden_idle_fps > value.hidden_active_fps:
        raise ValueError("ops.performance_mode.hidden_idle_fps cannot exceed hidden_active_fps")
    if not 0 <= value.hidden_idle_delay_ms <= 60000:
        raise ValueError("ops.performance_mode.hidden_idle_delay_ms must be between 0 and 60000")
    if value.affinity_mode not in ("none", "ccd", "pcore"):
        raise ValueError("ops.performance_mode.affinity_mode is invalid")
    return value


def parse_core_ops(raw: Any, *, agent: bool = False) -> CoreOpsConfig:
    if not isinstance(raw, dict):
        raise ValueError("ops must be an object")
    normalized = dict(raw)
    if normalized.get("runtime_detection_mode") == "":
        normalized["runtime_detection_mode"] = "screenshot_only"
    if "launch_mode" not in normalized:
        hide = normalized.get("hide_window_enabled", False)
        if type(hide) is not bool:
            raise ValueError("ops.hide_window_enabled must be boolean")
        normalized["launch_mode"] = "hidden" if hide else "standard"
    value = _parse_ops_fields(normalized, CoreOpsConfig(), "ops", exclude=("disk_compact_schedule",) if agent else ())
    if value.launch_mode not in ("standard", "hidden", "headless"):
        raise ValueError("ops.launch_mode must be standard, hidden, or headless")
    if value.runtime_detection_mode not in ("screenshot_only", "script_assisted"):
        raise ValueError("ops.runtime_detection_mode must be screenshot_only or script_assisted")
    if not 1 <= value.maintenance_concurrency <= 12:
        raise ValueError("ops.maintenance_concurrency must be between 1 and 12")
    disk = _parse_ops_fields(raw.get("disk_compact_schedule", {}), DiskCompactScheduleConfig(),
                             "ops.disk_compact_schedule")
    if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in (disk.window_start, disk.window_end)):
        raise ValueError("ops.disk_compact_schedule windows must use HH:MM")
    if disk.window_end <= disk.window_start:
        raise ValueError("ops.disk_compact_schedule.window_end must be later than window_start")
    if min(disk.interval_days, disk.drain_timeout_minutes, disk.min_savings_mib) < 1:
        raise ValueError("ops.disk_compact_schedule intervals and savings must be positive")
    ids = disk.target_node_ids
    if ids is not None:
        if (not isinstance(ids, (list, tuple)) or len(ids) > 1000 or
                any(type(i) is not int or not 0 <= i <= 29990 for i in ids) or len(ids) != len(set(ids))):
            raise ValueError("ops.disk_compact_schedule.target_node_ids must contain distinct node IDs from 0 to 29990")
    if disk.min_savings_mib > 1048576 or disk.drain_timeout_minutes > 1440:
        raise ValueError("ops.disk_compact_schedule thresholds exceed supported limits")
    if ids is not None:
        disk = replace(disk, target_node_ids=tuple(ids))
    return replace(
        value,
        toolkit_dir=value.toolkit_dir.strip(),
        hide_window_enabled=value.launch_mode == "hidden",
        disk_compact_schedule=disk,
        performance_mode=parse_performance_mode(raw.get("performance_mode", {})),
        boot_flow=parse_boot_flow(raw.get("boot_flow", {})),
    )


_ANDROID_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
_ANDROID_PACKAGE_WILDCARD_RE = re.compile(r"^[A-Za-z0-9_.*]+$")
_GAME_PACKAGE_SPLIT_RE = re.compile(r"[,，\r\n]+")
_ANDROID_ACTIVITY_RE = re.compile(r"^[A-Za-z0-9_./$]{1,192}$")
BOOT_FLOW_MAX_GAME_PACKAGES = 16


def parse_game_package_patterns(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if not text:
        return ()
    patterns: list[str] = []
    seen: set[str] = set()
    for part in _GAME_PACKAGE_SPLIT_RE.split(text):
        token = part.strip()
        if not token:
            continue
        if len(token) > 128:
            raise ValueError("ops.boot_flow.game_package is not a valid Android package name")
        if "*" in token:
            if (
                not _ANDROID_PACKAGE_WILDCARD_RE.fullmatch(token)
                or ".." in token
                or "**" in token
                or token.startswith(".")
                or token.endswith(".")
                or sum(ch.isalnum() and ch.isascii() for ch in token) < 3
            ):
                raise ValueError("ops.boot_flow.game_package is not a valid Android package name")
        elif not _ANDROID_PACKAGE_RE.fullmatch(token):
            raise ValueError("ops.boot_flow.game_package is not a valid Android package name")
        if token not in seen:
            seen.add(token)
            patterns.append(token)
    if not patterns:
        raise ValueError("ops.boot_flow.game_package is not a valid Android package name")
    if len(patterns) > BOOT_FLOW_MAX_GAME_PACKAGES:
        raise ValueError(f"ops.boot_flow.game_package must contain at most {BOOT_FLOW_MAX_GAME_PACKAGES} entries")
    return tuple(patterns)


def parse_boot_flow(raw: Any) -> BootFlowConfig:
    defaults = BootFlowConfig()
    value = _parse_ops_fields(raw, defaults, "ops.boot_flow")
    value = replace(
        value,
        proxy_package=value.proxy_package.strip(),
        executor_package=value.executor_package.strip(),
        game_package=value.game_package.strip(),
        game_activity=value.game_activity.strip(),
        game_ready_region=value.game_ready_region.strip(),
    )
    if value.mode not in ("record", "managed"):
        raise ValueError("ops.boot_flow.mode must be record or managed")
    if value.proxy_connect_mode not in ("quick_toggle", "tap"):
        raise ValueError("ops.boot_flow.proxy_connect_mode is invalid")
    if value.game_wait_mode not in ("delay", "screen_match"):
        raise ValueError("ops.boot_flow.game_wait_mode is invalid")
    if value.script_trigger_mode not in ("executor_intent", "tap_sequence"):
        raise ValueError("ops.boot_flow.script_trigger_mode is invalid")

    ranges = {
        "proxy_tap_x": (0, 4096), "proxy_tap_y": (0, 4096),
        "proxy_timeout_seconds": (3, 120), "executor_ready_delay_seconds": (0, 60),
        "game_wait_seconds": (0, 180), "game_ready_max_distance": (0, 64),
        "game_ready_timeout_seconds": (5, 300),
    }
    for name, (minimum, maximum) in ranges.items():
        item = getattr(value, name)
        if type(item) is not int or not minimum <= item <= maximum:
            raise ValueError(f"ops.boot_flow.{name} must be between {minimum} and {maximum}")

    for name in ("proxy_package", "executor_package"):
        package = getattr(value, name)
        if package and (len(package) > 128 or not _ANDROID_PACKAGE_RE.fullmatch(package)):
            raise ValueError(f"ops.boot_flow.{name} is not a valid Android package name")
    game_patterns = parse_game_package_patterns(value.game_package)
    value = replace(value, game_package=", ".join(game_patterns))
    if value.game_activity and not _ANDROID_ACTIVITY_RE.fullmatch(value.game_activity):
        raise ValueError("ops.boot_flow.game_activity is invalid")

    hashes = raw.get("game_ready_hashes", ())
    if not isinstance(hashes, (list, tuple)) or len(hashes) > 16:
        raise ValueError("ops.boot_flow.game_ready_hashes must contain at most 16 hashes")
    if any(type(item) is not str or not item.strip() for item in hashes):
        raise ValueError("ops.boot_flow.game_ready_hashes must contain non-empty strings")
    hashes = tuple(dict.fromkeys(item.strip() for item in hashes))

    steps_raw = raw.get("script_tap_steps", ())
    if not isinstance(steps_raw, (list, tuple)) or len(steps_raw) > 8:
        raise ValueError("ops.boot_flow.script_tap_steps must contain at most 8 steps")
    steps = []
    for index, item in enumerate(steps_raw):
        step = _parse_ops_fields(item, BootFlowTapStep(0, 0), f"ops.boot_flow.script_tap_steps[{index}]")
        if any(type(number) is not int for number in (step.x, step.y, step.delay_ms)):
            raise ValueError(f"ops.boot_flow.script_tap_steps[{index}] coordinates and delay must be integers")
        if not 0 <= step.x <= 4096 or not 0 <= step.y <= 4096 or not 0 <= step.delay_ms <= 30000:
            raise ValueError(f"ops.boot_flow.script_tap_steps[{index}] values are out of range")
        steps.append(step)

    if value.mode == "managed":
        if value.proxy_enabled and not value.proxy_package:
            raise ValueError("托管启动启用代理时必须填写 proxy_package")
        if (value.executor_enabled or value.script_trigger_mode == "executor_intent") and not value.executor_package:
            raise ValueError("托管启动需要执行器包名 executor_package")
        if value.game_wait_mode == "screen_match" and not (value.game_package and value.game_ready_region and hashes):
            raise ValueError("托管启动 screen_match 必须填写游戏包名、就绪区域与至少一个哈希")
        if value.script_trigger_mode == "tap_sequence" and not steps:
            raise ValueError("托管启动 tap_sequence 至少需要一个点击步骤")
    return replace(value, game_ready_hashes=hashes, script_tap_steps=tuple(steps))


def core_ops_to_raw(ops: CoreOpsConfig, *, agent: bool = False, include_vm_config_guard: bool = True) -> dict[str, Any]:
    result = asdict(ops)
    result["hide_window_enabled"] = ops.launch_mode == "hidden"
    result["boot_flow"]["game_ready_hashes"] = list(ops.boot_flow.game_ready_hashes)
    result["boot_flow"]["script_tap_steps"] = [asdict(step) for step in ops.boot_flow.script_tap_steps]
    if agent:
        result.pop("disk_compact_schedule")
        if not include_vm_config_guard:
            result.pop("vm_config_guard_enabled")
    elif ops.disk_compact_schedule.target_node_ids is not None:
        result["disk_compact_schedule"]["target_node_ids"] = list(ops.disk_compact_schedule.target_node_ids)
    return result


def _paths_to_raw(paths: EmulatorPaths) -> dict[str, str]:
    return {
        "dnconsole": paths.dnconsole,
        "ldconsole": paths.ldconsole,
        "ldexe": paths.ldexe,
        "adb": paths.adb,
        "temp_folder": paths.temp_folder,
        "output_folder": paths.output_folder,
        "temp_screenshots": paths.temp_screenshots,
    }


def _global_settings_to_raw(settings: GlobalSettings) -> dict[str, int]:
    return {
        "fps": settings.fps,
        "audio": settings.audio,
        "fastplay": settings.fastplay,
        "cleanmode": settings.cleanmode,
    }


def load_raw_config(config_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8-sig") as file:
        return json.load(file)


def write_raw_config(raw: dict[str, Any], config_path: str | Path | None = None) -> None:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    write_json_with_last_good(raw, path)


def parse_nodes(raw: Any) -> tuple[NodeConfig, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("nodes must be a non-empty list")
    nodes: list[NodeConfig] = []
    seen_keys: set[str] = set()
    for item in raw:
        node = _parse_node_config(item)
        if node.key in seen_keys:
            raise ValueError(f"nodes contains duplicate node key: {node.key}")
        seen_keys.add(node.key)
        nodes.append(node)
    return tuple(nodes)


def nodes_to_raw(nodes: tuple[NodeConfig, ...]) -> list[dict[str, Any]]:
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


def _parse_node_config(raw: Any) -> NodeConfig:
    if not isinstance(raw, dict):
        raise ValueError("nodes item must be an object")
    _ensure_known_keys(raw, {"core_id", "node_id", "id", "name", "plan_id", "automation_enabled", "runtime_windows"}, "nodes item")
    core_id = validate_core_id(str(raw.get("core_id", "default")))
    raw_node_id = raw.get("node_id")
    if raw_node_id is None:
        raw_node_id = raw.get("id")
    node_id = _required_nonnegative_int(raw_node_id, "nodes.node_id")
    legacy_id = _required_nonnegative_int(raw.get("id", node_id), "nodes.id")
    if legacy_id != node_id:
        raise ValueError(f"nodes.id must match nodes.node_id for {core_id}:{node_id}")
    raw_name = raw.get("name")
    name = str(node_id if raw_name in (None, "") else raw_name).strip()
    if not name:
        raise ValueError(f"node {core_id}:{node_id} name cannot be empty")
    plan_id_raw = raw.get("plan_id")
    plan_id = None if plan_id_raw is None or str(plan_id_raw).strip() == "" else str(plan_id_raw).strip()
    automation_enabled = raw.get("automation_enabled", True)
    if not isinstance(automation_enabled, bool):
        raise ValueError(f"node {core_id}:{node_id} automation_enabled must be boolean")
    runtime_windows = _parse_runtime_windows(raw.get("runtime_windows"), f"node {core_id}:{node_id} runtime_windows")
    return NodeConfig(
        core_id=core_id,
        node_id=node_id,
        id=node_id,
        name=name,
        plan_id=plan_id,
        automation_enabled=automation_enabled,
        runtime_windows=runtime_windows,
    )


def _parse_runtime_windows(raw: Any, label: str) -> tuple[RuntimeWindow, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list or null")
    return tuple(_parse_runtime_window(item, f"{label} item") for item in raw)


def _parse_runtime_window(raw: Any, label: str) -> RuntimeWindow:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    _ensure_known_keys(raw, {"start_hour", "start_minute", "end_hour", "end_minute", "date"}, label)
    start_hour = _int_between(raw.get("start_hour"), f"{label}.start_hour", 0, 23)
    start_minute = _int_between(raw.get("start_minute"), f"{label}.start_minute", 0, 59)
    end_hour = _int_between(raw.get("end_hour"), f"{label}.end_hour", 0, 23)
    end_minute = _int_between(raw.get("end_minute"), f"{label}.end_minute", 0, 59)
    date = _parse_runtime_window_date(raw.get("date"), f"{label}.date")
    if (end_hour, end_minute) <= (start_hour, start_minute):
        raise ValueError(f"{label} end must be after start")
    return RuntimeWindow(
        start_hour=start_hour,
        start_minute=start_minute,
        end_hour=end_hour,
        end_minute=end_minute,
        date=date,
    )


def _parse_runtime_window_date(raw: Any, label: str) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"{label} must be YYYY-MM-DD")
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError(f"{label} must be a valid date") from error
    if parsed.isoformat() != text:
        raise ValueError(f"{label} must be YYYY-MM-DD")
    return text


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


def parse_hash_list(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("hash_list must be a non-empty object")
    result: dict[str, str] = {}
    for key, value in raw.items():
        key_text = str(key)
        _validate_identifier(key_text, "hash key")
        hash_text = str(value)
        if not re.fullmatch(r"[01]{64}", hash_text):
            raise ValueError(f"hash_list.{key_text} must be a 64-bit binary hash")
        result[key_text] = hash_text
    return result


def parse_click_targets(raw: Any) -> ClickTargets:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("click_targets must be a non-empty object")
    targets: ClickTargets = {}
    for key, coords in raw.items():
        key_text = str(key)
        _validate_identifier(key_text, "click target key")
        if not isinstance(coords, (list, tuple)) or len(coords) != 2:
            raise ValueError(f"click_targets.{key_text} must be [x, y]")
        targets[key_text] = (
            _required_nonnegative_int(coords[0], f"click_targets.{key_text}[0]"),
            _required_nonnegative_int(coords[1], f"click_targets.{key_text}[1]"),
        )
    if "tili_gift" not in targets:
        raise ValueError("click_targets.tili_gift is required")
    return targets


EMAIL_ADDRESS_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_notifications(raw: Any) -> NotificationSettings:
    if raw in (None, ""):
        return NotificationSettings()
    if not isinstance(raw, dict):
        raise ValueError("notifications must be an object")
    _ensure_known_keys(raw, {"email", "defaults", "policies", "enabled"}, "notifications")
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("notifications.enabled must be bool")
    return NotificationSettings(
        email=_parse_notification_email(raw.get("email")),
        defaults=_parse_notification_defaults(raw.get("defaults")),
        policies=_parse_notification_policies(raw.get("policies")),
        enabled=enabled,
    )


def _validate_notification_scope_references(
    settings: NotificationSettings,
    *,
    cores: tuple[CoreConfig, ...],
    nodes: tuple[NodeConfig, ...],
) -> None:
    core_ids = {core.id for core in cores}
    node_keys = {(node.core_id, node.node_id) for node in nodes}
    for policy in settings.policies:
        scope = policy.scope
        if scope.type == "global":
            continue
        core_id = scope.core_id
        if core_id not in core_ids:
            raise ValueError(f"notification policy {policy.id!r} scope references unknown core {core_id!r}")
        if scope.type == "node" and (core_id, scope.node_id) not in node_keys:
            raise ValueError(
                f"notification policy {policy.id!r} scope references unknown node {core_id}:{scope.node_id}"
            )


def notification_settings_to_raw(settings: NotificationSettings) -> dict[str, Any]:
    return {
        "enabled": settings.enabled,
        "email": {
            "enabled": settings.email.enabled,
            "host": settings.email.host,
            "port": settings.email.port,
            "username": settings.email.username,
            "password": settings.email.password,
            "security": settings.email.security,
            "from_name": settings.email.from_name,
            "from_email": settings.email.from_email,
            "timeout_seconds": settings.email.timeout_seconds,
        },
        "defaults": {
            "recipients": list(settings.defaults.recipients),
            "subject_prefix": settings.defaults.subject_prefix,
        },
        "policies": [_notification_policy_to_raw(policy) for policy in settings.policies],
    }


def _parse_notification_email(raw: Any) -> NotificationEmailConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("notifications.email must be an object")
    _ensure_known_keys(
        raw,
        {"enabled", "host", "port", "username", "password", "security", "from_name", "from_email", "timeout_seconds"},
        "notifications.email",
    )
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("notifications.email.enabled must be boolean")
    host = str(raw.get("host", "")).strip()
    username = str(raw.get("username", "")).strip()
    password = str(raw.get("password", "") or "")
    security = str(raw.get("security", "ssl") or "ssl").strip().lower()
    from_name = str(raw.get("from_name", "LDPlayer2") or "LDPlayer2").strip()
    from_email = str(raw.get("from_email", "")).strip()
    if security not in {"ssl", "starttls", "none"}:
        raise ValueError("notifications.email.security must be ssl, starttls or none")
    port = _required_positive_int(raw.get("port", 465), "notifications.email.port")
    timeout_seconds = _required_positive_int(raw.get("timeout_seconds", 10), "notifications.email.timeout_seconds")
    if enabled:
        if not host:
            raise ValueError("notifications.email.host must not be empty when email is enabled")
        if not username:
            raise ValueError("notifications.email.username must not be empty when email is enabled")
        if not from_email:
            raise ValueError("notifications.email.from_email must not be empty when email is enabled")
    if from_email and not EMAIL_ADDRESS_RE.fullmatch(from_email):
        raise ValueError("notifications.email.from_email is invalid")
    return NotificationEmailConfig(
        enabled=enabled,
        host=host,
        port=port,
        username=username,
        password=password,
        security=security,
        from_name=from_name or "LDPlayer2",
        from_email=from_email,
        timeout_seconds=timeout_seconds,
    )


def _parse_notification_defaults(raw: Any) -> NotificationDefaults:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("notifications.defaults must be an object")
    _ensure_known_keys(raw, {"recipients", "subject_prefix"}, "notifications.defaults")
    return NotificationDefaults(
        recipients=_parse_notification_recipients(raw.get("recipients")),
        subject_prefix=str(raw.get("subject_prefix", "") or "").strip(),
    )


def _parse_notification_policies(raw: Any) -> tuple[NotificationPolicy, ...]:
    if raw in (None, ""):
        return ()
    if not isinstance(raw, list):
        raise ValueError("notifications.policies must be a list")
    policies: list[NotificationPolicy] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for item in raw:
        policy = _parse_notification_policy(item)
        if policy.id in seen_ids:
            raise ValueError(f"duplicate notification policy id: {policy.id}")
        if policy.name in seen_names:
            raise ValueError(f"duplicate notification policy name: {policy.name}")
        seen_ids.add(policy.id)
        seen_names.add(policy.name)
        policies.append(policy)
    return tuple(policies)


def _parse_notification_policy(raw: Any) -> NotificationPolicy:
    if not isinstance(raw, dict):
        raise ValueError("notifications policy must be an object")
    _ensure_known_keys(
        raw,
        {"id", "name", "enabled", "kind", "channel", "scope", "recipients", "cooldown_minutes", "trigger"},
        "notifications policy",
    )
    policy_id = str(raw.get("id", "")).strip()
    _validate_identifier(policy_id, "notification policy id")
    name = str(raw.get("name") or policy_id).strip()
    if not name:
        raise ValueError(f"notification policy {policy_id!r} name must not be empty")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"notification policy {policy_id!r} enabled must be boolean")
    kind = str(raw.get("kind", "")).strip()
    if kind not in {"alert", "report"}:
        raise ValueError(f"notification policy {policy_id!r} kind is invalid: {kind!r}")
    channel = str(raw.get("channel", "")).strip()
    if channel != "email":
        raise ValueError(f"notification policy {policy_id!r} channel is invalid: {channel!r}")
    scope = _parse_notification_scope(raw.get("scope"), policy_id, kind)
    recipients = _parse_notification_recipients(raw.get("recipients"))
    cooldown_minutes = 0 if kind == "report" else _required_nonnegative_int(raw.get("cooldown_minutes", 0), f"notification policy {policy_id}.cooldown_minutes")
    trigger = _parse_notification_trigger(raw.get("trigger"), policy_id, kind, scope)
    return NotificationPolicy(
        id=policy_id,
        name=name,
        enabled=enabled,
        kind=kind,
        channel=channel,
        scope=scope,
        recipients=recipients if recipients else None,
        cooldown_minutes=cooldown_minutes,
        trigger=trigger,
    )


def _parse_notification_scope(raw: Any, policy_id: str, kind: str) -> NotificationScope:
    if not isinstance(raw, dict):
        raise ValueError(f"notification policy {policy_id!r} scope must be an object")
    _ensure_known_keys(raw, {"type", "core_id", "node_id"}, f"notification policy {policy_id!r} scope")
    scope_type = str(raw.get("type", "")).strip()
    if scope_type == "global":
        return NotificationScope(type=scope_type)
    if scope_type == "core":
        core_id = validate_core_id(str(raw.get("core_id", "")).strip())
        return NotificationScope(type=scope_type, core_id=core_id)
    if scope_type == "node":
        if kind == "report":
            raise ValueError(f"notification policy {policy_id!r} report scope cannot target a single node")
        core_id = validate_core_id(str(raw.get("core_id", "")).strip())
        node_id = _required_nonnegative_int(raw.get("node_id"), f"notification policy {policy_id}.scope.node_id")
        return NotificationScope(type=scope_type, core_id=core_id, node_id=node_id)
    raise ValueError(f"notification policy {policy_id!r} scope.type is invalid: {scope_type!r}")


def _parse_notification_trigger(raw: Any, policy_id: str, kind: str, scope: NotificationScope) -> NotificationTrigger:
    if not isinstance(raw, dict):
        raise ValueError(f"notification policy {policy_id!r} trigger must be an object")
    trigger_type = str(raw.get("type", "")).strip()
    if kind == "alert":
        if trigger_type == "proxy_anomaly":
            _ensure_known_keys(raw, {"type", "conditions"}, f"notification policy {policy_id!r} trigger")
            if scope.type not in {"global", "core"}:
                raise ValueError(f"notification policy {policy_id!r} proxy_anomaly only supports global/core scope")
            conditions = raw.get("conditions")
            if (
                not isinstance(conditions, list) or not conditions
                or any(item not in PROXY_ANOMALY_CONDITIONS for item in conditions)
            ):
                raise ValueError(f"notification policy {policy_id!r} trigger.conditions must be a non-empty list of proxy anomalies")
            return NotificationTrigger(type=trigger_type, conditions=tuple(dict.fromkeys(conditions)))
        allowed = {"type", "window_minutes", "threshold", "severities"}
        _ensure_known_keys(raw, allowed, f"notification policy {policy_id!r} trigger")
        window_minutes = _required_positive_int(raw.get("window_minutes"), f"notification policy {policy_id}.trigger.window_minutes")
        threshold = _required_positive_int(raw.get("threshold"), f"notification policy {policy_id}.trigger.threshold")
        if trigger_type == "rolling_total_reboots":
            if scope.type not in {"global", "core"}:
                raise ValueError(f"notification policy {policy_id!r} rolling_total_reboots only supports global/core scope")
            return NotificationTrigger(type=trigger_type, window_minutes=window_minutes, threshold=threshold)
        if trigger_type == "rolling_node_reboots":
            if scope.type != "node":
                raise ValueError(f"notification policy {policy_id!r} rolling_node_reboots requires node scope")
            return NotificationTrigger(type=trigger_type, window_minutes=window_minutes, threshold=threshold)
        if trigger_type == "rolling_abnormal_nodes":
            if scope.type not in {"global", "core"}:
                raise ValueError(f"notification policy {policy_id!r} rolling_abnormal_nodes only supports global/core scope")
            severities_raw = raw.get("severities", ["warning", "critical"])
            if not isinstance(severities_raw, list) or not severities_raw:
                raise ValueError(f"notification policy {policy_id!r} trigger.severities must be a non-empty list")
            severities = tuple(str(item).strip() for item in severities_raw if str(item).strip())
            if any(level not in {"warning", "critical"} for level in severities):
                raise ValueError(f"notification policy {policy_id!r} trigger.severities only supports warning/critical")
            return NotificationTrigger(
                type=trigger_type,
                window_minutes=window_minutes,
                threshold=threshold,
                severities=severities,
            )
        raise ValueError(f"notification policy {policy_id!r} trigger.type is invalid: {trigger_type!r}")
    allowed = {"type", "send_time", "range"}
    _ensure_known_keys(raw, allowed, f"notification policy {policy_id!r} trigger")
    if trigger_type != "daily_report":
        raise ValueError(f"notification policy {policy_id!r} report trigger.type is invalid: {trigger_type!r}")
    send_time = str(raw.get("send_time", "")).strip()
    parse_hhmm(send_time)
    report_range = str(raw.get("range", "")).strip()
    if report_range != "previous_day":
        raise ValueError(f"notification policy {policy_id!r} report range is invalid: {report_range!r}")
    if scope.type not in {"global", "core"}:
        raise ValueError(f"notification policy {policy_id!r} daily_report only supports global/core scope")
    return NotificationTrigger(type=trigger_type, send_time=send_time, range=report_range)


def _parse_notification_recipients(raw: Any) -> tuple[str, ...]:
    if raw in (None, ""):
        return ()
    if not isinstance(raw, list):
        raise ValueError("notification recipients must be a list")
    recipients: list[str] = []
    for item in raw:
        address = str(item).strip()
        if not address:
            continue
        if not EMAIL_ADDRESS_RE.fullmatch(address):
            raise ValueError(f"notification recipient email is invalid: {address!r}")
        recipients.append(address)
    return tuple(recipients)


def _notification_policy_to_raw(policy: NotificationPolicy) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": policy.id,
        "name": policy.name,
        "enabled": policy.enabled,
        "kind": policy.kind,
        "channel": policy.channel,
        "scope": _notification_scope_to_raw(policy.scope),
        "trigger": _notification_trigger_to_raw(policy.trigger),
    }
    if policy.recipients is not None:
        raw["recipients"] = list(policy.recipients)
    if policy.kind == "alert":
        raw["cooldown_minutes"] = policy.cooldown_minutes
    return raw


def _notification_scope_to_raw(scope: NotificationScope) -> dict[str, Any]:
    raw: dict[str, Any] = {"type": scope.type}
    if scope.core_id is not None:
        raw["core_id"] = scope.core_id
    if scope.node_id is not None:
        raw["node_id"] = scope.node_id
    return raw


def _notification_trigger_to_raw(trigger: NotificationTrigger) -> dict[str, Any]:
    raw: dict[str, Any] = {"type": trigger.type}
    if trigger.window_minutes is not None:
        raw["window_minutes"] = trigger.window_minutes
    if trigger.threshold is not None:
        raw["threshold"] = trigger.threshold
    if trigger.severities:
        raw["severities"] = list(trigger.severities)
    if trigger.send_time is not None:
        raw["send_time"] = trigger.send_time
    if trigger.range is not None:
        raw["range"] = trigger.range
    if trigger.conditions:
        raw["conditions"] = list(trigger.conditions)
    return raw


def default_screenshot_detection_raw() -> dict[str, Any]:
    return {
        "regions": {
            "full": [0, 0, 1279, 719],
            "bottom_battle": [458, 674, 1010, 719],
            "tili_gift": [420, 97, 1089, 649],
            "zhu_ui": [0, 545, 1279, 719],
            "xuanmen": [0, 495, 1279, 580],
            "baozou": [1051, 493, 1279, 719],
            "wangluo": [432, 183, 848, 537],
        },
        "rules": [
            {
                "id": "battle_finished",
                "enabled": True,
                "conditions": [
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "bottom_battle",
                        "hashes": ["GuaJi_PT2", "GuaJi_PT3", "GuaJi_PQ2", "GuaJi_PQ3", "GuaJi_PC2", "GuaJi_PC3"],
                        "max_distance": 2,
                    }
                ],
                "action": {"type": "quit_success"},
                "stop_on_match": True,
            },
            {
                "id": "tili_gift",
                "enabled": True,
                "conditions": [
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "tili_gift",
                        "hashes": ["TiLiGIFT_P"],
                        "max_distance": 2,
                    }
                ],
                "action": {"type": "click", "target": "tili_gift"},
                "stop_on_match": True,
            },
            {
                "id": "zhu_ui_stuck",
                "enabled": True,
                "conditions": [
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "zhu_ui",
                        "hashes": ["ZhuUI_P"],
                        "max_distance": 8,
                    },
                    {
                        "type": "hash_match",
                        "image": "before",
                        "region": "zhu_ui",
                        "hashes": ["ZhuUI_P"],
                        "max_distance": 8,
                    },
                ],
                "action": {"type": "warn", "amount": 2},
                "stop_on_match": True,
            },
            {
                "id": "longmian",
                "enabled": True,
                "conditions": [
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "full",
                        "hashes": ["LongMian"],
                        "max_distance": 9,
                    }
                ],
                "action": {"type": "reboot"},
                "stop_on_match": True,
            },
            {
                "id": "stable_battle_finished",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "max_distance": 6},
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "full",
                        "hashes": ["GuaJi_A_1", "GuaJi_A_2"],
                        "max_distance": 6,
                    },
                ],
                "action": {"type": "quit_success"},
                "stop_on_match": True,
            },
            {
                "id": "stable_qiyuan",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "min_distance": 3, "max_distance": 6},
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "full",
                        "hashes": ["QiYuan"],
                        "max_distance": 6,
                    },
                ],
                "action": {"type": "ignore"},
                "stop_on_match": True,
            },
            {
                "id": "stable_xuanmen",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "min_distance": 2, "max_distance": 6},
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "xuanmen",
                        "hashes": ["XuanMen_P"],
                        "max_distance": 2,
                    },
                ],
                "action": {"type": "ignore"},
                "stop_on_match": True,
            },
            {
                "id": "stable_baozou",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "min_distance": 2, "max_distance": 6},
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "baozou",
                        "hashes": ["BaoZou_P"],
                        "max_distance": 2,
                    },
                ],
                "action": {"type": "ignore"},
                "stop_on_match": True,
            },
            {
                "id": "stable_wangluo",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "max_distance": 6},
                    {
                        "type": "hash_match",
                        "image": "now",
                        "region": "wangluo",
                        "hashes": ["WangLuo_P"],
                        "max_distance": 2,
                    },
                ],
                "action": {"type": "reboot"},
                "stop_on_match": True,
            },
            {
                "id": "stable_unknown",
                "enabled": True,
                "conditions": [
                    {"type": "image_distance", "region": "full", "max_distance": 6},
                ],
                "action": {"type": "warn", "amount": 2},
                "stop_on_match": True,
            },
        ],
    }


def parse_screenshot_detection(
    raw: Any,
    *,
    hash_list: dict[str, str],
    click_targets: ClickTargets,
) -> ScreenshotDetectionConfig:
    if raw is None:
        raw = default_screenshot_detection_raw()
    if not isinstance(raw, dict):
        raise ValueError("screenshot_detection must be an object")
    regions = _parse_detection_regions(raw.get("regions", {}))
    rules_raw = raw.get("rules", [])
    if not isinstance(rules_raw, list):
        raise ValueError("screenshot_detection.rules must be a list")
    rules: list[ScreenshotDetectionRule] = []
    rule_ids: set[str] = set()
    for rule_raw in rules_raw:
        rule = _parse_detection_rule(rule_raw, regions, hash_list, click_targets)
        if rule.id in rule_ids:
            raise ValueError(f"duplicate screenshot detection rule id: {rule.id}")
        rule_ids.add(rule.id)
        rules.append(rule)
    return ScreenshotDetectionConfig(regions=regions, rules=tuple(rules))


def screenshot_detection_to_raw(detection: ScreenshotDetectionConfig) -> dict[str, Any]:
    return {
        "regions": {
            region_id: list(coords)
            for region_id, coords in detection.regions.items()
        },
        "rules": [
            {
                "id": rule.id,
                "enabled": rule.enabled,
                "conditions": [_detection_condition_to_raw(condition) for condition in rule.conditions],
                "action": _detection_action_to_raw(rule.action),
                "stop_on_match": rule.stop_on_match,
            }
            for rule in detection.rules
        ],
    }


def _parse_detection_regions(raw: Any) -> dict[str, tuple[int, int, int, int]]:
    if not isinstance(raw, dict):
        raise ValueError("screenshot_detection.regions must be an object")
    regions: dict[str, tuple[int, int, int, int]] = {}
    for region_id, coords in raw.items():
        region_text = str(region_id)
        _validate_identifier(region_text, "screenshot region id")
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            raise ValueError(f"screenshot_detection.regions.{region_text} must be [x0, y0, x1, y1]")
        parsed = tuple(_required_nonnegative_int(value, f"screenshot_detection.regions.{region_text}") for value in coords)
        x0, y0, x1, y1 = parsed
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"screenshot_detection.regions.{region_text} must have x1>x0 and y1>y0")
        regions[region_text] = (x0, y0, x1, y1)
    return regions


def _parse_detection_rule(
    raw: Any,
    regions: dict[str, tuple[int, int, int, int]],
    hash_list: dict[str, str],
    click_targets: ClickTargets,
) -> ScreenshotDetectionRule:
    if not isinstance(raw, dict):
        raise ValueError("screenshot_detection rule must be an object")
    _ensure_known_keys(raw, {"id", "enabled", "conditions", "action", "stop_on_match"}, "screenshot_detection rule")
    rule_id = str(raw.get("id", ""))
    _validate_identifier(rule_id, "screenshot detection rule id")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"screenshot_detection.rules.{rule_id}.enabled must be boolean")
    stop_on_match = raw.get("stop_on_match", True)
    if not isinstance(stop_on_match, bool):
        raise ValueError(f"screenshot_detection.rules.{rule_id}.stop_on_match must be boolean")
    conditions_raw = raw.get("conditions")
    if not isinstance(conditions_raw, list) or not conditions_raw:
        raise ValueError(f"screenshot_detection.rules.{rule_id}.conditions must be a non-empty list")
    conditions = tuple(
        _parse_detection_condition(condition_raw, rule_id, regions, hash_list)
        for condition_raw in conditions_raw
    )
    action = _parse_detection_action(raw.get("action"), rule_id, click_targets)
    return ScreenshotDetectionRule(
        id=rule_id,
        enabled=enabled,
        conditions=conditions,
        action=action,
        stop_on_match=stop_on_match,
    )


def _parse_detection_condition(
    raw: Any,
    rule_id: str,
    regions: dict[str, tuple[int, int, int, int]],
    hash_list: dict[str, str],
) -> ScreenshotDetectionCondition:
    if not isinstance(raw, dict):
        raise ValueError(f"screenshot_detection.rules.{rule_id}.condition must be an object")
    condition_type = str(raw.get("type", ""))
    if condition_type == "hash_match":
        _ensure_known_keys(raw, {"type", "image", "region", "hashes", "max_distance", "min_distance"}, f"screenshot_detection.rules.{rule_id}.hash_match")
        image = str(raw.get("image", ""))
        if image not in {"before", "now"}:
            raise ValueError(f"screenshot_detection.rules.{rule_id}.hash_match.image must be before or now")
        region = _parse_detection_region_reference(raw.get("region"), regions, rule_id)
        hashes_raw = raw.get("hashes")
        if isinstance(hashes_raw, str):
            hashes_raw = [hashes_raw]
        if not isinstance(hashes_raw, list) or not hashes_raw:
            raise ValueError(f"screenshot_detection.rules.{rule_id}.hash_match.hashes must be a non-empty list")
        hashes = tuple(str(item) for item in hashes_raw)
        missing_hashes = [item for item in hashes if item not in hash_list]
        if missing_hashes:
            raise ValueError(f"screenshot_detection.rules.{rule_id} references unknown hash keys: {missing_hashes}")
        min_distance, max_distance = _parse_distance_bounds(raw, f"screenshot_detection.rules.{rule_id}.hash_match")
        return ScreenshotDetectionCondition(
            type=condition_type,
            image=image,
            region=region,
            hashes=hashes,
            min_distance=min_distance,
            max_distance=max_distance,
        )
    if condition_type == "image_distance":
        _ensure_known_keys(raw, {"type", "region", "max_distance", "min_distance"}, f"screenshot_detection.rules.{rule_id}.image_distance")
        region = _parse_detection_region_reference(raw.get("region"), regions, rule_id)
        min_distance, max_distance = _parse_distance_bounds(raw, f"screenshot_detection.rules.{rule_id}.image_distance")
        return ScreenshotDetectionCondition(
            type=condition_type,
            region=region,
            min_distance=min_distance,
            max_distance=max_distance,
        )
    raise ValueError(f"screenshot_detection.rules.{rule_id}.condition.type is invalid: {condition_type!r}")


def _parse_detection_action(raw: Any, rule_id: str, click_targets: ClickTargets) -> ScreenshotDetectionAction:
    if isinstance(raw, str):
        raw = {"type": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"screenshot_detection.rules.{rule_id}.action must be an object")
    action_type = str(raw.get("type", ""))
    if action_type not in {"quit_success", "reboot", "click", "warn", "ignore"}:
        raise ValueError(f"screenshot_detection.rules.{rule_id}.action.type is invalid: {action_type!r}")
    if action_type == "click":
        _ensure_known_keys(raw, {"type", "target"}, f"screenshot_detection.rules.{rule_id}.action")
        target = str(raw.get("target", ""))
        if target not in click_targets:
            raise ValueError(f"screenshot_detection.rules.{rule_id} references unknown click target: {target!r}")
        return ScreenshotDetectionAction(type=action_type, target=target)
    if action_type == "warn":
        _ensure_known_keys(raw, {"type", "amount"}, f"screenshot_detection.rules.{rule_id}.action")
        return ScreenshotDetectionAction(
            type=action_type,
            amount=_required_positive_int(raw.get("amount", 1), f"screenshot_detection.rules.{rule_id}.action.amount"),
        )
    _ensure_known_keys(raw, {"type"}, f"screenshot_detection.rules.{rule_id}.action")
    return ScreenshotDetectionAction(type=action_type)


def _parse_detection_region_reference(raw: Any, regions: dict[str, tuple[int, int, int, int]], rule_id: str) -> str:
    region = str(raw or "")
    if region not in regions:
        raise ValueError(f"screenshot_detection.rules.{rule_id} references unknown region: {region!r}")
    return region


def _parse_distance_bounds(raw: dict[str, Any], label: str) -> tuple[int | None, int | None]:
    min_distance = _optional_nonnegative_int(raw.get("min_distance"), f"{label}.min_distance")
    max_distance = _optional_nonnegative_int(raw.get("max_distance"), f"{label}.max_distance")
    if min_distance is None and max_distance is None:
        raise ValueError(f"{label} requires min_distance or max_distance")
    if min_distance is not None and max_distance is not None and min_distance > max_distance:
        raise ValueError(f"{label}.min_distance must be <= max_distance")
    return min_distance, max_distance


def _detection_condition_to_raw(condition: ScreenshotDetectionCondition) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "type": condition.type,
        "region": condition.region,
    }
    if condition.type == "hash_match":
        raw["image"] = condition.image
        raw["hashes"] = list(condition.hashes)
    if condition.min_distance is not None:
        raw["min_distance"] = condition.min_distance
    if condition.max_distance is not None:
        raw["max_distance"] = condition.max_distance
    return raw


def _detection_action_to_raw(action: ScreenshotDetectionAction) -> dict[str, Any]:
    raw: dict[str, Any] = {"type": action.type}
    if action.target is not None:
        raw["target"] = action.target
    if action.amount is not None:
        raw["amount"] = action.amount
    return raw


def parse_scheduler_config(raw: dict[str, Any], nodes: tuple[NodeConfig, ...], runtime: RuntimeSettings) -> SchedulerConfig:
    scheduler_raw = raw.get("scheduler")
    if scheduler_raw is None:
        raise ValueError("scheduler is required; legacy schedule/no_need_lot_indexes config is no longer supported")
    return _parse_scheduler_raw(scheduler_raw, nodes, runtime)


def scheduler_config_to_raw(scheduler: SchedulerConfig) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "modes": [
            {
                "id": mode.id,
                "name": mode.name or mode.id,
                "repeat_last_cycle": mode.repeat_last_cycle,
                "sequence": [
                    {
                        "cycle": step.cycle,
                        "priority": step.priority,
                        "require_success": step.require_success,
                        "death_minutes": step.death_minutes,
                        "active_tasks": [_active_task_to_raw(task) for task in step.active_tasks],
                    }
                    for step in mode.sequence
                ],
            }
            for mode in scheduler.modes.values()
        ],
        "plans": [
            {
                "id": plan.id,
                "name": plan.name,
                "schedule": [
                    {"start": window.start, "end": window.end, "mode_id": window.mode_id}
                    for window in plan.schedule
                ],
            }
            for plan in scheduler.plans
        ],
    }


def _active_task_to_raw(task: ActiveTask) -> dict[str, Any]:
    return {
        "id": task.id,
        "name": task.name,
        "enabled": task.enabled,
        "start_after_seconds": task.start_after_seconds,
        "steps": [_active_task_step_to_raw(step) for step in task.steps],
    }


def _active_task_step_to_raw(step: ActiveTaskStep) -> dict[str, Any]:
    raw: dict[str, Any] = {"type": step.type}
    if step.type == "launch_app":
        raw["package_name"] = step.package_name
        if step.activity:
            raw["activity"] = step.activity
    elif step.type == "tap":
        if step.target:
            raw["target"] = step.target
        else:
            raw["x"] = step.x
            raw["y"] = step.y
    elif step.type == "wait":
        raw["seconds"] = step.seconds
    return raw


def validate_scheduler_raw(
    scheduler_raw: dict[str, Any],
    nodes: tuple[NodeConfig, ...],
    runtime: RuntimeSettings,
) -> tuple[SchedulerConfig, tuple[str, ...]]:
    scheduler = _parse_scheduler_raw(scheduler_raw, nodes, runtime)
    return scheduler, scheduler.warnings


def parse_hhmm(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise ValueError(f"time must use HH:MM format: {value!r}")
    hour, minute = (int(part) for part in value.split(":", 1))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError(f"time is out of range: {value!r}")
    return hour, minute


def _parse_scheduler_raw(
    scheduler_raw: dict[str, Any],
    nodes: tuple[NodeConfig, ...],
    runtime: RuntimeSettings,
) -> SchedulerConfig:
    _ = runtime
    if not isinstance(scheduler_raw, dict):
        raise ValueError("scheduler must be an object")
    _ensure_known_keys(scheduler_raw, {"schema_version", "modes", "plans", "warnings"}, "scheduler")
    modes_raw = scheduler_raw.get("modes")
    plans_raw = scheduler_raw.get("plans")
    if not isinstance(modes_raw, (dict, list)) or not modes_raw:
        raise ValueError("scheduler.modes must be a non-empty object or list")
    if not isinstance(plans_raw, list):
        raise ValueError("scheduler.plans must be a list")

    modes = _parse_modes(modes_raw)
    plans: list[SchedulePlan] = []
    warnings = list(scheduler_raw.get("warnings", []))
    plan_ids: set[str] = set()
    plan_names: set[str] = set()
    for plan_raw in plans_raw:
        plan = _parse_plan(plan_raw, modes)
        if plan.id in plan_ids:
            raise ValueError(f"duplicate scheduler plan id: {plan.id}")
        if plan.name in plan_names:
            raise ValueError(f"duplicate scheduler plan name: {plan.name}")
        plan_ids.add(plan.id)
        plan_names.add(plan.name)
        plans.append(plan)
    missing_plan_nodes = [node.key for node in nodes if node.automation_enabled and not node.plan_id]
    if missing_plan_nodes:
        warnings.append(f"automation enabled nodes without plan will not be scheduled: {missing_plan_nodes}")
    unknown_plan_nodes = [
        {"core_id": node.core_id, "node_id": node.node_id, "plan_id": node.plan_id}
        for node in nodes
        if node.plan_id and node.plan_id not in plan_ids
    ]
    if unknown_plan_nodes:
        raise ValueError(f"nodes reference unknown scheduler plans: {unknown_plan_nodes}")
    return SchedulerConfig(modes=modes, plans=tuple(plans), warnings=tuple(warnings))


def _parse_modes(modes_raw: dict[str, Any] | list[Any]) -> dict[str, SchedulerMode]:
    modes: dict[str, SchedulerMode] = {}
    mode_entries: list[tuple[str | None, Any]]
    if isinstance(modes_raw, dict):
        mode_entries = [(str(mode_id), mode_raw) for mode_id, mode_raw in modes_raw.items()]
    else:
        mode_entries = [(None, mode_raw) for mode_raw in modes_raw]
    mode_names: set[str] = set()
    for mode_id_from_key, mode_raw in mode_entries:
        if not isinstance(mode_raw, dict):
            raise ValueError("scheduler mode must be an object")
        allowed_keys = {"id", "name", "repeat_last_cycle", "sequence"}
        _ensure_known_keys(mode_raw, allowed_keys, f"mode {mode_id_from_key or mode_raw.get('id')!r}")
        mode_id = str(mode_raw.get("id") or mode_id_from_key or "")
        _validate_identifier(mode_id, "mode id")
        mode_name = str(mode_raw.get("name") or mode_id).strip()
        if not mode_name:
            raise ValueError(f"mode {mode_id!r} name must not be empty")
        if mode_id in modes:
            raise ValueError(f"duplicate scheduler mode id: {mode_id}")
        if mode_name in mode_names:
            raise ValueError(f"duplicate scheduler mode name: {mode_name}")
        mode_names.add(mode_name)
        sequence_raw = mode_raw.get("sequence", [])
        if not isinstance(sequence_raw, list) or not sequence_raw:
            raise ValueError(f"mode {mode_id!r} sequence must be a non-empty list")
        sequence = tuple(_parse_sequence_step(item, mode_id) for item in sequence_raw)
        cycles = [step.cycle for step in sequence]
        if len(cycles) != len(set(cycles)):
            raise ValueError(f"mode {mode_id!r} sequence contains duplicate cycles")
        repeat_last_cycle = mode_raw.get("repeat_last_cycle", False)
        if not isinstance(repeat_last_cycle, bool):
            raise ValueError(f"mode {mode_id!r} repeat_last_cycle must be boolean")
        modes[mode_id] = SchedulerMode(
            id=mode_id,
            name=mode_name,
            repeat_last_cycle=repeat_last_cycle,
            sequence=sequence,
        )
    return modes


def _parse_sequence_step(raw: dict[str, Any], mode_id: str) -> ModeSequenceStep:
    if not isinstance(raw, dict):
        raise ValueError(f"mode {mode_id!r} sequence step must be an object")
    _ensure_known_keys(raw, {"cycle", "priority", "require_success", "death_minutes", "active_tasks"}, f"mode {mode_id!r} sequence step")
    cycle = _required_positive_int(raw.get("cycle"), "cycle")
    priority = str(raw.get("priority", ""))
    if priority not in {"quick", "normal"}:
        raise ValueError(f"mode {mode_id!r} sequence priority must be quick or normal")
    require_success = raw.get("require_success", True)
    if not isinstance(require_success, bool):
        raise ValueError(f"mode {mode_id!r} sequence require_success must be boolean")
    death_minutes = _required_positive_int(raw.get("death_minutes"), "death_minutes")
    return ModeSequenceStep(
        cycle=cycle,
        priority=priority,
        require_success=require_success,
        death_minutes=death_minutes,
        active_tasks=_parse_active_tasks(raw.get("active_tasks", []), mode_id, cycle, death_minutes),
    )


def _parse_active_tasks(raw: Any, mode_id: str, cycle: int, death_minutes: int) -> tuple[ActiveTask, ...]:
    if raw in (None, ""):
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"mode {mode_id!r} cycle {cycle} active_tasks must be a list")
    tasks: list[ActiveTask] = []
    seen_ids: set[str] = set()
    for item in raw:
        task = _parse_active_task(item, mode_id, cycle, death_minutes)
        if task.id in seen_ids:
            raise ValueError(f"mode {mode_id!r} cycle {cycle} duplicate active task id: {task.id}")
        seen_ids.add(task.id)
        tasks.append(task)
    return tuple(tasks)


def _parse_active_task(raw: Any, mode_id: str, cycle: int, death_minutes: int) -> ActiveTask:
    if not isinstance(raw, dict):
        raise ValueError(f"mode {mode_id!r} cycle {cycle} active task must be an object")
    _ensure_known_keys(raw, {"id", "name", "enabled", "start_after_seconds", "steps"}, f"mode {mode_id!r} cycle {cycle} active task")
    task_id = str(raw.get("id") or "").strip()
    _validate_identifier(task_id, "active task id")
    name = str(raw.get("name") or task_id).strip()
    if not name:
        raise ValueError(f"active task {task_id!r} name must not be empty")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"active task {task_id!r} enabled must be boolean")
    start_after_seconds = _required_nonnegative_int(raw.get("start_after_seconds", 0), f"active task {task_id}.start_after_seconds")
    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise ValueError(f"active task {task_id!r} steps must be a non-empty list")
    steps = tuple(_parse_active_task_step(step_raw, task_id) for step_raw in steps_raw)
    if all(step.type == "wait" for step in steps):
        raise ValueError(f"active task {task_id!r} must contain launch_app or tap step")
    elapsed_seconds = start_after_seconds + sum(step.seconds or 0 for step in steps if step.type == "wait")
    if elapsed_seconds >= death_minutes * 60:
        raise ValueError(f"active task {task_id!r} must finish before death_minutes for cycle {cycle}")
    return ActiveTask(
        id=task_id,
        name=name,
        enabled=enabled,
        start_after_seconds=start_after_seconds,
        steps=steps,
    )


def _parse_active_task_step(raw: Any, task_id: str) -> ActiveTaskStep:
    if not isinstance(raw, dict):
        raise ValueError(f"active task {task_id!r} step must be an object")
    step_type = str(raw.get("type") or "").strip()
    if step_type == "launch_app":
        _ensure_known_keys(raw, {"type", "package_name", "activity"}, f"active task {task_id!r} launch_app step")
        package_name = _required_safe_android_text(raw.get("package_name"), f"active task {task_id}.package_name")
        activity = _optional_safe_android_text(raw.get("activity"), f"active task {task_id}.activity")
        return ActiveTaskStep(type=step_type, package_name=package_name, activity=activity)
    if step_type == "tap":
        _ensure_known_keys(raw, {"type", "x", "y", "target"}, f"active task {task_id!r} tap step")
        target = str(raw.get("target") or "").strip()
        if target:
            _validate_identifier(target, f"active task {task_id}.target")
            return ActiveTaskStep(type=step_type, target=target)
        return ActiveTaskStep(
            type=step_type,
            x=_required_nonnegative_int(raw.get("x"), f"active task {task_id}.x"),
            y=_required_nonnegative_int(raw.get("y"), f"active task {task_id}.y"),
        )
    if step_type == "wait":
        _ensure_known_keys(raw, {"type", "seconds"}, f"active task {task_id!r} wait step")
        return ActiveTaskStep(type=step_type, seconds=_required_positive_int(raw.get("seconds"), f"active task {task_id}.seconds"))
    raise ValueError(f"active task {task_id!r} step type is invalid: {step_type!r}")


def _parse_plan(raw: dict[str, Any], modes: dict[str, SchedulerMode]) -> SchedulePlan:
    if not isinstance(raw, dict):
        raise ValueError("scheduler plan must be an object")
    _ensure_known_keys(raw, {"id", "name", "schedule"}, "scheduler plan")
    plan_id = str(raw.get("id", ""))
    _validate_identifier(plan_id, "plan id")
    plan_name = str(raw.get("name") or plan_id).strip()
    if not plan_name:
        raise ValueError(f"plan {plan_id!r} name must not be empty")
    schedule_raw = raw.get("schedule", [])
    if not isinstance(schedule_raw, list):
        raise ValueError(f"plan {plan_id!r} schedule must be a list")
    return SchedulePlan(
        id=plan_id,
        name=plan_name,
        schedule=tuple(_parse_schedule_window(item, modes, plan_id) for item in schedule_raw),
    )


def _parse_schedule_window(raw: dict[str, Any], modes: dict[str, SchedulerMode], plan_id: str) -> ScheduleWindow:
    if not isinstance(raw, dict):
        raise ValueError(f"plan {plan_id!r} schedule item must be an object")
    _ensure_known_keys(raw, {"start", "end", "mode", "mode_id"}, f"plan {plan_id!r} schedule item")
    start = str(raw.get("start", ""))
    end = str(raw.get("end", ""))
    start_hour, start_minute = parse_hhmm(start)
    end_hour, end_minute = parse_hhmm(end)
    if (end_hour, end_minute) <= (start_hour, start_minute):
        raise ValueError(f"plan {plan_id!r} schedule end must be after start: {start}-{end}")
    mode_id = str(raw.get("mode_id") or raw.get("mode") or "")
    if mode_id not in modes:
        raise ValueError(f"plan {plan_id!r} references unknown mode: {mode_id!r}")
    return ScheduleWindow(start=start, end=end, mode_id=mode_id)


def _validate_identifier(value: str, label: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value):
        raise ValueError(f"{label} must match [A-Za-z][A-Za-z0-9_]*: {value!r}")


def _ensure_known_keys(raw: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"{label} has unknown fields: {unknown}")


def _required_nonnegative_int(value: Any, label: str) -> int:
    return _config_int_at_least(value, label, 0)


def _required_safe_android_text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    if re.search(r"[\s\"']", text):
        raise ValueError(f"{label} must not contain whitespace or quotes")
    return text


def _optional_safe_android_text(value: Any, label: str) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    return _required_safe_android_text(value, label)


def _optional_nonnegative_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _required_nonnegative_int(value, label)


def _int_between(value: Any, label: str, minimum: int, maximum: int) -> int:
    return _config_int_between(value, label, minimum, maximum)


def _required_positive_int(value: Any, label: str) -> int:
    return _config_int_at_least(value, label, 1)
