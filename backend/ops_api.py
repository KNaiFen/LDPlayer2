from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import math
import re
import sqlite3
from typing import Annotated, Any, Callable, Literal

import cv2
import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator
from starlette.websockets import WebSocketDisconnect

from ldplayer2_core.android_sdk import AndroidSDK, ArtifactError
from ldplayer2_core.diagnostics import BATCH_LIMIT, DiagnosticStore, committed, diagnostic_event, utc_text
from ldplayer2_core.identity import validate_core_id
from ldplayer2_core.ld5_runtime import validated_host_memory
from ldplayer2_core.ld5_shared_system import REASON_CODES
from ldplayer2_core.logger import log
from ldplayer2_core.login_templates import (
    MAX_DISPATCH_ASSETS_B64_BYTES,
    LoginTemplateError,
    build_official_starter_template,
    normalize_locator,
    validate_asset_id,
    validate_template_for_unattended_relogin,
    validate_template_id,
)
from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreError, RemoteCoreRegistry
from ldplayer2_core.script_config import (
    ScriptConfigError,
    render_standalone_configurator_html,
    resolve_script_ui_schema,
    saved_dat_to_values,
    validate_config_filename,
)
from ldplayer2_core.supervision import FAULT_STATES, SubsystemSupervisor
from ldplayer2_core.script_traces import (
    ScriptTraceStore,
    format_trace_text,
    parse_timestamp_epoch,
    parse_trace_lines,
    query_trace_page,
    summarize_lines_time_range,
    trace_epoch_iso,
)
from ldplayer2_core.vm_config_guard import CONFIG_GUARD_COUNTS
from .artifacts import CORE_DOWNLOAD_ROUTE
from .login_vault import LoginVaultError
from .ops_service import JobStatus, OpsRequest, OpsService, RecoverRequest
from .native_crash import add_resource_history_mass_drops


CORE_PROCESS_RESTART_ENABLED = True
PROCESS_RESTART_DISABLED = "Core 进程重启尚未开放：实验机 VM 与 Vulkan SVC 脱离监督 Job 的存活验收未通过"
CoreState = Literal["healthy", "degraded", "restarting", "failed", "stopped"]


def _validated_cpu_percent(value: Any) -> float | None:
    if type(value) not in (int, float) or not 0.0 <= value <= 100.0 or not math.isfinite(value):
        return None
    return round(float(value), 1)


class SubsystemHealth(BaseModel):
    name: str = Field(max_length=80, pattern=r"^[a-z][a-z0-9_]*$")
    generation: int = Field(ge=0)
    state: CoreState
    last_progress_utc: str | None = Field(max_length=40)
    expected_wake_at: str | None = Field(max_length=40)
    restart_count: int = Field(ge=0)
    last_error: str | None = Field(max_length=16384)
    queue_depth: int = Field(ge=0)
    detail: str = Field(max_length=4096)

    @field_validator("last_progress_utc", "expected_wake_at")
    @classmethod
    def require_zoned_time(cls, value: str | None) -> str | None:
        if value is not None and datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("health timestamp must include an offset")
        return value


class RestartRequest(BaseModel):
    confirm: Literal[True]
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("confirm", mode="before")
    @classmethod
    def require_true(cls, value: Any) -> bool:
        if value is not True:
            raise ValueError("confirm must be true")
        return True


class ExportRequest(BaseModel):
    hours: int = Field(default=24, ge=1, le=168)
    core_ids: list[str] | None = Field(default=None, max_length=200)
    include_logs: bool = True


class MemoryProbeRequest(BaseModel):
    node_ids: list[Annotated[int, Field(strict=True, ge=0)]] | None = None
    duration_seconds: Annotated[int, Field(strict=True, ge=3, le=30)] = 10

    class Config:
        extra = "forbid"


class LoginTemplateAssetUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    png_base64: str = Field(min_length=16, max_length=8_000_000)
    asset_id: str | None = Field(default=None, max_length=48)
    label: str | None = Field(default=None, max_length=64)
    crop: list[int] | None = Field(default=None, min_length=4, max_length=4)
    default_region: list[Annotated[int, Field(strict=True)]] | None = Field(default=None, min_length=4, max_length=4)


class LoginTemplateAssetPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, max_length=64)
    default_region: list[Annotated[int, Field(strict=True)]] | None = Field(default=None, min_length=4, max_length=4)


class LoginTemplateDuplicateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=80)
    id: str | None = Field(default=None, max_length=48)


class LoginTemplateImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle: dict[str, Any]
    overwrite: bool = False


class LoginLocatorTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locator: dict[str, Any]
    template_id: str | None = Field(default=None, max_length=48)
    base_width: int | None = Field(default=None, strict=True, ge=320, le=4096)
    base_height: int | None = Field(default=None, strict=True, ge=320, le=4096)
    image_png_base64: str | None = Field(default=None, max_length=4_000_000, repr=False)
    crop: list[int] | None = Field(default=None, min_length=4, max_length=4)


class LoginCredentialEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    core_id: str | None = Field(default=None, max_length=64)
    node_id: int | None = Field(default=None, ge=0, le=29990)
    profile_index: int | None = Field(default=None, ge=0, le=99)
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=256)


class LoginCredentialSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[LoginCredentialEntryRequest] = Field(min_length=1, max_length=64)
    ttl_seconds: int = Field(default=1800, ge=60, le=7200)


class ManualDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["resume", "mark_succeeded", "cancel"]


class ChallengeInputRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: StrictStr = Field(min_length=1, max_length=64, repr=False)
    code: StrictStr = Field(min_length=1, max_length=32, repr=False)


class UiSnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_screenshot: bool = True
    include_ui_tree: bool = True


class OpsRuntime:
    def __init__(self, store: DiagnosticStore, supervisor: SubsystemSupervisor, jobs: OpsService | None = None) -> None:
        self.store = store
        self.supervisor = supervisor
        self.jobs = jobs
        self.dropped: dict[str, tuple[str, int, int]] = {}

    def core_health(self, registry: RemoteCoreRegistry) -> dict:
        cores = {}
        for core in registry.config.cores:
            connection = registry.connections.get(core.id)
            online = connection is not None and registry.is_current_connection(connection)
            heartbeat = connection.capabilities.get("heartbeat") if online else None
            heartbeat = heartbeat if isinstance(heartbeat, dict) else {}
            host_memory = validated_host_memory(heartbeat.get("host_memory"))
            checks = heartbeat.get("job_breakaway_verified")
            checks = checks if isinstance(checks, dict) else {}
            probe = checks.get("core_vm_launch")
            if probe not in ("verified", "not_required", "blocked"):
                probe = "blocked"
            svc = checks.get("start_runtime_svc", "not_configured")
            if svc not in ("verified", "not_required", "blocked", "not_configured"):
                svc = "blocked"
            aggregate = "blocked" if core.ops.performance_mode.enabled and svc not in (
                "verified", "not_required") else probe
            subsystems = []
            raw = heartbeat.get("subsystems")
            if isinstance(raw, list):
                for item in raw[:32]:
                    try:
                        health = SubsystemHealth.model_validate(item).model_dump()
                    except ValidationError:
                        continue
                    for key in ("last_error", "detail", "last_progress_utc", "expected_wake_at"):
                        if health[key]:
                            health[key] = self.store.redact.text(health[key])
                    subsystems.append(health)
            cores[core.id] = {"online": online, "subsystems": subsystems,
                              "host_memory": host_memory,
                              "host_cpu_percent": _validated_cpu_percent(heartbeat.get("host_cpu_percent")),
                              "unknown_running_vms": heartbeat.get("unknown_running_vms"),
                              "last_boot_flow": heartbeat.get("last_boot_flow"),
                              "performance_mode_enabled": core.ops.performance_mode.enabled,
                              "job_breakaway_verified": {
                "status": aggregate, "core_vm_launch": probe, "start_runtime_svc": svc,
            }}
        return cores

    async def health(self, registry: RemoteCoreRegistry, since_id: int | None = None) -> dict:
        backend, cores = self.supervisor.snapshots(), self.core_health(registry)
        for item in backend:
            if item["name"] == "diagnostics":
                item.update(state="healthy" if self.store.healthy else "degraded", queue_depth=self.store.queue_depth(),
                            generation=1, last_progress_utc=self.store.last_progress_utc, last_error=self.store.last_error,
                            detail=f"write_errors={self.store.write_errors}")
        statuses = [item["state"] for item in backend]
        for core in cores.values():
            statuses.extend(item["state"] for item in core["subsystems"])
        faults = sum(state in FAULT_STATES for state in statuses)
        try:
            latest, errors = await asyncio.to_thread(self.store.health_counts, since_id)
        except (OSError, sqlite3.Error):
            latest, errors = 0, 0
        status = "failed" if "failed" in statuses else "degraded" if faults or any(
            not core["online"] or core["job_breakaway_verified"]["status"] == "blocked" for core in cores.values()
        ) else "healthy"
        job_counts = await asyncio.to_thread(self.jobs.store.counts) if self.jobs else {}
        result = {"status": status, "unread_baseline_latest_id": latest, "faulted_subsystems": faults,
                  "recovery_required_jobs": job_counts.get("recovery_required_jobs", 0),
                  "core_process_restart_enabled": CORE_PROCESS_RESTART_ENABLED, "backend": backend, "cores": cores}
        if since_id is not None:
            result["error_count_since"] = errors
        return result

    async def receive_batch(self, registry: RemoteCoreRegistry, connection: CoreConnection, payload: Any) -> None:
        if not registry.is_current_connection(connection) or not isinstance(payload, dict):
            return
        core_id = connection.core_id
        raw = payload.get("events")
        dropped_count = payload.get("dropped_count")
        if (payload.get("core_id") != core_id or not isinstance(raw, list) or not 1 <= len(raw) <= BATCH_LIMIT
                or type(dropped_count) is not int or not 0 <= dropped_count <= 2**63 - 1):
            return
        try:
            window = payload.get("dropped_window")
            if dropped_count:
                if not isinstance(window, dict):
                    return
                first = datetime.fromisoformat(window["first_utc"])
                last = datetime.fromisoformat(window["last_utc"])
                if first.utcoffset() is None or last.utcoffset() is None or first > last:
                    return
            elif window is not None:
                return
            if any(not isinstance(event, dict) for event in raw):
                return
            events = [diagnostic_event(event, self.store.redact, origin="core", core_id=core_id) for event in raw]
        except (TypeError, KeyError, ValueError, OverflowError):
            return
        last_event_id = raw[-1]["event_id"]
        for event in events:
            if self.store.redact.text(event["event_id"]) != event["event_id"]:
                event["event_id"] = sha256(event["event_id"].encode()).hexdigest()
        session = last_event_id.partition(":")[0]
        if not await committed(self.store.enqueue(events)):
            return
        try:
            async with asyncio.timeout(5), connection.send_lock:
                if not registry.is_current_connection(connection):
                    return
                previous_session, previous_count, total = self.dropped.get(core_id, (session, 0, 0))
                if previous_session != session:
                    previous_count = 0
                current_count = max(previous_count, dropped_count)
                self.dropped[core_id] = (session, current_count, total + current_count - previous_count)
                await connection.websocket.send_json({"type": "core.diagnostics.ack", "payload": {"last_event_id": last_event_id}})
        except (OSError, RuntimeError, WebSocketDisconnect) as error:
            log.bind(subsystem="diagnostics", core_id=core_id, local_only=True).warning(
                "could not ACK Core diagnostic batch: {}", type(error).__name__,
            )


def make_artifact_download_router(runtime, registry):
    router = APIRouter()

    @router.get(CORE_DOWNLOAD_ROUTE)
    async def core_download(core_id: str, artifact_id: str, request: Request) -> Response:
        token = request.headers.get("X-Core-Token", "")
        if not token or not token.isascii() or not registry().authenticate(core_id, token):
            raise ArtifactError("invalid_core_token", "Core Token 无效", 401)
        service = runtime()
        if service is None or service.jobs is None:
            raise HTTPException(503, "maintenance service unavailable")
        return service.jobs.artifacts.download(core_id, artifact_id)

    return router


class VmConfigResolutionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    width: Annotated[int, Field(strict=True, ge=320, le=3840)]
    height: Annotated[int, Field(strict=True, ge=320, le=3840)]


class VmConfigPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    player_name: Annotated[str, Field(min_length=1, max_length=60)] | None = None
    cpu_count: Annotated[int, Field(strict=True, ge=1, le=16)] | None = None
    memory_size: Annotated[int, Field(strict=True, ge=512, le=16384)] | None = None
    resolution: VmConfigResolutionPatch | None = None
    resolution_dpi: Annotated[int, Field(strict=True, ge=120, le=640)] | None = None
    root_mode: Annotated[bool, Field(strict=True)] | None = None
    force_landscape: Annotated[bool, Field(strict=True)] | None = None
    auto_rotate: Annotated[bool, Field(strict=True)] | None = None
    lock_window: Annotated[bool, Field(strict=True)] | None = None
    adb_debug: Annotated[int, Field(strict=True, ge=1, le=2)] | None = None

    @field_validator("player_name")
    @classmethod
    def validate_player_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 60:
            raise ValueError("虚拟机名称必须为 1–60 个非空字符")
        if re.search(r'[\x00-\x1f\x7f"\\<>|*?/:]', cleaned):
            raise ValueError("虚拟机名称不能包含非法字符或控制字符")
        return cleaned

    @model_validator(mode="after")
    def require_any_field(self) -> "VmConfigPatchRequest":
        if not self.model_dump(exclude_none=True):
            raise ValueError("至少需要修改一项运行配置")
        return self


class ConfigGuardActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["enroll", "adopt", "restore", "unenroll", "reset_circuit", "update_config"]
    node_ids: list[Annotated[int, Field(strict=True, ge=0)]] = Field(min_length=1, max_length=200)
    config_patch: VmConfigPatchRequest | None = None

    @field_validator("node_ids")
    @classmethod
    def distinct_ids(cls, ids: list[int]) -> list[int]:
        return list(dict.fromkeys(ids))

    @model_validator(mode="after")
    def validate_patch_for_action(self) -> "ConfigGuardActionRequest":
        if self.action == "update_config" and self.config_patch is None:
            raise ValueError("update_config 必须提供 config_patch")
        if self.action != "update_config" and self.config_patch is not None:
            raise ValueError(f"{self.action} 不支持携带 config_patch")
        if self.action == "update_config" and self.config_patch is not None and self.config_patch.player_name is not None and len(self.node_ids) > 1:
            raise ValueError("虚拟机改名仅支持单台操作，请勿批量重命名")
        return self


class NodeScriptConfigWriteRequest(BaseModel):
    values: dict[str, str | int] = Field(min_length=1, max_length=500)
    mode: Literal["replace", "merge"] = "replace"
    merge_ids: list[str] | None = Field(default=None, max_length=500)
    artifact_id: str | None = Field(default=None, max_length=128)
    ui_sha256: str | None = Field(default=None, max_length=128)
    config_file: str | None = Field(default=None, max_length=160)
    restart_script: bool = False


class LoginVaultNodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str | None = Field(None, min_length=1, max_length=128, repr=False)
    password: str | None = Field(None, min_length=1, max_length=256, repr=False)
    login_template_id: str | None = Field(None, max_length=48)
    auto_relogin_enabled: bool = Field(False, strict=True)
    reset_circuit: bool = Field(False, strict=True)


class LoginVaultExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passphrase: str = Field(min_length=8, repr=False)


class LoginVaultImportRequest(LoginVaultExportRequest):
    bundle: dict[str, Any] = Field(repr=False)
    overwrite: bool = Field(False, strict=True)


class LoginVaultResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]


def make_ops_router(runtime: Callable[[], OpsRuntime | None], registry: Callable[[], RemoteCoreRegistry], auth: Callable,
                    *, config_guard_action_recorded: Callable[..., None] | None = None,
                    metrics: Callable[[], Any] | None = None,
                    script_trace_store: Callable[[], ScriptTraceStore | None] | None = None,
                    operational_events: Callable[[], Any] | None = None,
                    on_vault_changed: Callable[[str | None], None] | None = None):
    router = APIRouter(prefix="/ops", dependencies=[Depends(auth)])

    def active() -> OpsRuntime:
        if (service := runtime()) is None:
            raise HTTPException(503, "diagnostics unavailable")
        return service

    def jobs() -> OpsService:
        if (service := active().jobs) is None:
            raise HTTPException(503, "maintenance service unavailable")
        return service

    def trace_store() -> ScriptTraceStore:
        store = script_trace_store() if script_trace_store else None
        if store is None:
            raise HTTPException(503, "script trace storage unavailable")
        return store

    @router.get("/cores/{core_id}/shared-system-vmdk")
    async def shared_system_vmdk_status(core_id: str) -> dict[str, Any]:
        current = registry()
        core = next((item for item in current.config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "找不到 Core")
        connection = current.connections.get(core_id)
        online = bool(connection is not None and current.is_current_connection(connection))
        supported = bool(online and not connection.capabilities.get("test_mode")
                         and connection.capabilities.get("headless_shared_system_vmdk") is True)
        applied_enabled = None
        shared = None
        preparation_error = None
        runtime_state = {"shared_readonly": 0, "own_normal": 0, "unknown": 0, "instances": []}
        cache_state = {"cached": 0, "compatible": 0, "incompatible": 0, "entries": []}
        if not online:
            status = "offline"
        elif not supported:
            status = "unsupported"
        else:
            applied_config = connection.capabilities.get("config")
            applied = (applied_config.get("headless_shared_system_vmdk_enabled")
                       if isinstance(applied_config, dict) else None)
            applied_enabled = applied if type(applied) is bool else None
            result = await jobs().inspect(core_id, "shared_system_vmdk")
            shared = result["shared"]
            reported_error = result["preparation_error"]
            preparation_error = reported_error if isinstance(reported_error, str) and reported_error in REASON_CODES else None
            runtime_state = result["runtime"]
            cache_state = result["cache"]
            if not core.ops.toolkit_dir.strip():
                status = "not_configured"
            elif not core.ops.headless_shared_system_vmdk_enabled:
                status = "disabled"
            elif core.ops.launch_mode != "headless":
                status = "not_headless"
            elif preparation_error:
                status = "preparation_failed"
            elif shared is None:
                status = "not_prepared"
            else:
                status = "ready"
        enabled = core.ops.headless_shared_system_vmdk_enabled
        launch_mode = core.ops.launch_mode
        effective = bool(enabled and applied_enabled is True and launch_mode == "headless"
                         and supported and status == "ready")
        return {"schema_version": 1, "core_id": core_id, "online": online, "supported": supported,
                "enabled": enabled, "launch_mode": launch_mode,
                "applied_enabled": applied_enabled, "effective": effective, "status": status,
                "reason": preparation_error if status == "preparation_failed" else None,
                "shared": shared, "runtime": runtime_state, "cache": cache_state}

    trace_cache: dict[tuple[int, int, str, int, int], tuple[float, dict[str, Any]]] = {}

    @router.get("/cores/{core_id}/nodes/{node_id}/script-trace")
    async def read_script_trace(core_id: str, node_id: int,
            source: Literal["auto", "live", "snapshot"] = "auto",
            snapshot_id: str | None = Query(None, max_length=128), order: Literal["desc", "asc"] = "desc",
            limit: int | None = Query(None, ge=1, le=2000), tail_lines: int | None = Query(None, ge=1, le=2000),
            before_seq: int | None = Query(None, ge=0), after_seq: int | None = Query(None, ge=0),
            before_cursor: str | None = Query(None, max_length=64), after_cursor: str | None = Query(None, max_length=64),
            anchor_ts: str | None = Query(None, max_length=64), screenshot_name: str | None = Query(None, max_length=160),
            max_bytes: int | None = Query(None, ge=1024, le=4194304), task: str | None = Query(None, max_length=64),
            kind: str | None = Query(None, max_length=128), q: str | None = Query(None, max_length=128),
            refresh: bool = False, use_cache: bool = False, format: Literal["json", "text"] = "json"):
        if (before_seq is not None or before_cursor is not None) and (after_seq is not None or after_cursor is not None):
            raise HTTPException(422, "before 与 after 不能同时使用")
        target_epoch = parse_timestamp_epoch(anchor_ts) if anchor_ts is not None else None
        if anchor_ts is not None and target_epoch is None:
            raise HTTPException(422, "anchor_ts 无法解析")
        page_limit = limit if limit is not None else (tail_lines if tail_lines is not None else 500)
        paged = any(item is not None for item in (before_seq, before_cursor, after_seq, after_cursor))
        anchor_lookup = target_epoch is not None and not paged
        current = registry()
        if not any(item.id == core_id for item in current.config.cores):
            raise HTTPException(404, "找不到 Core")
        if node_id < 0:
            raise HTTPException(422, "node_id 必须为非负整数")
        store = trace_store()
        snapshots = await asyncio.to_thread(store.list_snapshots, core_id=core_id, node_id=node_id, limit=20)
        connection = current.connections.get(core_id)
        online = bool(connection and current.is_current_connection(connection))
        supported = bool(online and connection.capabilities.get("script_trace") is True)
        node_running = None
        warnings: list[str] = []
        chosen_source, snapshot, lines = "none", None, []
        live_truncated = False
        anchor_source_reason: str | None = None
        anchor_not_covered = False

        async def fetch_live() -> tuple[str, list[str], bool]:
            nonlocal node_running
            if not supported:
                warnings.append("Core 离线或不支持实时脚本日志" if not online else "Core 不支持实时脚本日志")
                return "none", [], False
            core = next(item for item in current.config.cores if item.id == core_id)
            effective_max_bytes = (
                max_bytes
                if max_bytes is not None
                else max(64, min(4096, int(getattr(current.config.console, "script_trace_live_max_kb", 1024)))) * 1024
            )
            try:
                cache_key = (id(current), id(connection), core_id, node_id, effective_max_bytes)
                cached = trace_cache.get(cache_key)
                if not refresh and (use_cache or paged) and cached and asyncio.get_running_loop().time() - cached[0] < 15:
                    result = cached[1]
                else:
                    result = await current.request(core_id, "script_trace_read", {
                        "node_id": node_id, "executor_package": core.ops.boot_flow.executor_package,
                        "max_bytes": effective_max_bytes, "timeout_seconds": 15,
                    }, timeout=15)
                    if isinstance(result, dict) and result.get("ok") and result.get("node_running"):
                        trace_cache.pop(cache_key, None)
                        trace_cache[cache_key] = (asyncio.get_running_loop().time(), result)
                        if len(trace_cache) > 8:
                            trace_cache.pop(next(iter(trace_cache)))
                if isinstance(result, dict):
                    node_running = result.get("node_running")
                    if result.get("ok") and node_running:
                        live_lines = result.get("lines", [])
                        if not live_lines:
                            warnings.append("客机没有可用脚本日志")
                        return "live", live_lines, bool(result.get("truncated"))
                    warnings.append(str(result.get("error") or "实时日志不可用"))
                else:
                    warnings.append("Core 未返回脚本日志")
            except Exception as error:
                warnings.append(f"实时日志读取失败：{type(error).__name__}")
            return "none", [], False

        def range_distance(span: tuple[float, float], target: float) -> float:
            if span[0] <= target <= span[1]:
                return 0.0
            return min(abs(target - span[0]), abs(target - span[1]))

        if snapshot_id is not None or source == "snapshot":
            selected = snapshot_id or (snapshots[0]["snapshot_id"] if snapshots else None)
            try:
                saved = await asyncio.to_thread(store.get_snapshot, core_id, node_id, selected) if selected else None
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            if snapshot_id and saved is None:
                raise HTTPException(404, "找不到脚本日志快照")
            if saved:
                chosen_source, snapshot, lines = "snapshot", saved["meta"], saved["lines"]
            if anchor_lookup:
                anchor_source_reason = "explicit_source"
        elif source == "live":
            chosen_source, lines, live_truncated = await fetch_live()
            if anchor_lookup:
                anchor_source_reason = "explicit_source"
        elif anchor_lookup and target_epoch is not None:
            candidates = await asyncio.to_thread(
                store.find_candidate_snapshots_for_anchor, core_id, node_id, target_epoch,
                screenshot_name=screenshot_name, limit=20,
            )
            if screenshot_name:
                for cand in candidates:
                    if cand.get("screenshot_name") != screenshot_name:
                        continue
                    saved = await asyncio.to_thread(store.get_snapshot, core_id, node_id, cand["snapshot_id"])
                    if saved:
                        chosen_source, snapshot, lines = "snapshot", saved["meta"], saved["lines"]
                        anchor_source_reason = "screenshot_match"
                        break
            live_source, live_lines, live_trunc = "none", [], False
            live_span: tuple[float, float] | None = None
            if chosen_source == "none":
                live_source, live_lines, live_trunc = await fetch_live()
                if live_source == "live" and live_lines:
                    live_span = await asyncio.to_thread(summarize_lines_time_range, live_lines)
                    if live_span is not None and (live_span[0] - 15 <= target_epoch <= live_span[1] + 60):
                        chosen_source, lines, live_truncated = "live", live_lines, live_trunc
                        anchor_source_reason = "live_range"
            if chosen_source == "none":
                covering: list[tuple[int, float, dict[str, Any]]] = []
                nearby_snaps: list[tuple[float, dict[str, Any]]] = []
                for cand in candidates:
                    saved = await asyncio.to_thread(store.get_snapshot, core_id, node_id, cand["snapshot_id"])
                    if not saved:
                        continue
                    span = await asyncio.to_thread(summarize_lines_time_range, saved["lines"])
                    if span is None:
                        continue
                    if span[0] - 15 <= target_epoch <= span[1] + 60:
                        cap_epoch = parse_timestamp_epoch(saved["meta"].get("captured_at"))
                        prefer_after = 0 if (cap_epoch is not None and cap_epoch >= target_epoch) else 1
                        dist = abs((cap_epoch if cap_epoch is not None else target_epoch) - target_epoch)
                        covering.append((prefer_after, dist, saved))
                    else:
                        dist = range_distance(span, target_epoch)
                        if dist <= 300:
                            nearby_snaps.append((dist, saved))
                if covering:
                    covering.sort(key=lambda item: (item[0], item[1]))
                    best_saved = covering[0][2]
                    chosen_source, snapshot, lines = "snapshot", best_saved["meta"], best_saved["lines"]
                    anchor_source_reason = "snapshot_range"
                else:
                    live_dist = range_distance(live_span, target_epoch) if live_span is not None else None
                    best_nearby = min(nearby_snaps, key=lambda item: item[0], default=None)
                    if live_dist is not None and live_dist <= 300 and (best_nearby is None or live_dist <= best_nearby[0]):
                        chosen_source, lines, live_truncated = "live", live_lines, live_trunc
                        anchor_source_reason = "live_nearby"
                    elif best_nearby is not None:
                        chosen_source, snapshot, lines = "snapshot", best_nearby[1]["meta"], best_nearby[1]["lines"]
                        anchor_source_reason = "snapshot_nearby"
                    else:
                        anchor_not_covered = True
                        if live_source == "live" and live_lines:
                            chosen_source, lines, live_truncated = "live", live_lines, live_trunc
                        elif snapshots:
                            saved = await asyncio.to_thread(store.get_snapshot, core_id, node_id, snapshots[0]["snapshot_id"])
                            if saved:
                                chosen_source, snapshot, lines = "snapshot", saved["meta"], saved["lines"]
                                live_truncated = False
                                warnings.append("已回退到最近留档")
        else:
            chosen_source, lines, live_truncated = await fetch_live()
            if source == "auto" and (chosen_source == "none" or not lines) and snapshots:
                saved = await asyncio.to_thread(store.get_snapshot, core_id, node_id, snapshots[0]["snapshot_id"])
                if saved:
                    chosen_source, snapshot, lines = "snapshot", saved["meta"], saved["lines"]
                    live_truncated = False
                    warnings.append("已回退到最近留档")

        if snapshot is not None and all(item["snapshot_id"] != snapshot["snapshot_id"] for item in snapshots):
            snapshots = [*snapshots, snapshot]

        try:
            queried = await asyncio.to_thread(
                query_trace_page,
                lines,
                task=task,
                kind=kind,
                q=q,
                order=order,
                limit=page_limit,
                before_seq=before_seq,
                after_seq=after_seq,
                before_cursor=before_cursor,
                after_cursor=after_cursor,
                anchor_epoch=None if (paged or anchor_not_covered) else target_epoch,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

        anchor_payload = queried["anchor"]
        if anchor_not_covered and target_epoch is not None:
            anchor_payload = {
                "target_ts": trace_epoch_iso(target_epoch),
                "matched": False,
                "match_mode": "not_covered",
                "matched_seq": None,
                "matched_index": None,
                "matched_ts": None,
                "delta_sec": None,
                "source_reason": "no_source_covers_target",
            }
        elif anchor_payload is not None:
            anchor_payload = {**anchor_payload, "source_reason": anchor_source_reason or "explicit_source"}

        entries = queried["entries"]
        if format == "text":
            return PlainTextResponse(format_trace_text({"core_id": core_id, "node_id": node_id, "source": chosen_source,
                "online": online, "node_running": node_running, "capability_supported": supported,
                "snapshot_id": snapshot.get("snapshot_id") if snapshot else None,
                "category": snapshot.get("category") if snapshot else None,
                "reason": snapshot.get("reason") if snapshot else None}, entries),
                media_type="text/plain; charset=utf-8")
        return {"core_id": core_id, "node_id": node_id, "source": chosen_source, "online": online,
                "node_running": node_running, "capability_supported": supported, "snapshot": snapshot,
                "entries": entries, "page": queried["page"], "anchor": anchor_payload, "stats": {"total_lines": len(lines),
                **queried["stats"],
                "truncated": bool(snapshot.get("truncated")) if snapshot else live_truncated,
                "bytes": sum(len(line.encode("utf-8")) for line in lines)},
                "snapshots": snapshots,
                "warnings": warnings}

    @router.get("/cores/{core_id}/script-traces/snapshots")
    async def list_script_trace_snapshots(core_id: str,
            node_id: int | None = Query(None, ge=0), category: Literal["abnormal", "completed"] | None = None,
            reason: str | None = Query(None, max_length=64), hours: int = Query(24, ge=1, le=720),
            limit: int = Query(50, ge=1, le=200)) -> dict:
        current = registry()
        if not any(item.id == core_id for item in current.config.cores):
            raise HTTPException(404, "找不到 Core")
        store = trace_store()
        items = await asyncio.to_thread(
            store.list_snapshots, core_id=core_id, node_id=node_id, category=category, reason=reason,
            since=datetime.now().astimezone() - timedelta(hours=hours), limit=limit,
        )
        return {"core_id": core_id, "items": [{key: value for key, value in item.items() if key != "filename"} for item in items],
                "storage": await asyncio.to_thread(store.storage_summary, current.config.console)}

    @router.get("/artifacts")
    async def list_artifacts() -> dict:
        return {"items": jobs().store.list_artifacts(), "apk_tools": AndroidSDK.discover().status}

    @router.post("/artifacts", status_code=201)
    async def upload_artifact(
        request: Request, filename: str = Query(min_length=1, max_length=180),
        kind: Literal["apk", "xsp", "lua"] = Query(),
        note: str = Query("", max_length=500),
        display_name: str | None = Query(None, min_length=1, max_length=120),
    ) -> dict:
        return await jobs().artifacts.upload(request, filename=filename, kind=kind, note=note, display_name=display_name)

    @router.delete("/artifacts/{artifact_id}", status_code=204)
    async def delete_artifact(artifact_id: str) -> Response:
        jobs().artifacts.delete(artifact_id)
        return Response(status_code=204)

    @router.get("/summary")
    async def summary() -> dict:
        return jobs().summary()

    @router.post("/cores/{core_id}/probe")
    async def probe_core(core_id: str) -> dict:
        return await jobs().inspect(core_id, "probe")

    @router.get("/cores/{core_id}/adblock")
    async def audit_adblock(core_id: str) -> dict:
        return await jobs().inspect(core_id, "adblock")

    def config_guard_core(core_id: str):
        current = registry()
        core = next((item for item in current.config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "找不到 Core")
        connection = current.connections.get(core_id)
        if connection is not None and not current.is_current_connection(connection):
            connection = None
        supported = bool(connection and connection.capabilities.get("vm_config_guard") is True
                         and not connection.capabilities.get("test_mode"))
        return current, core, connection, supported

    @router.get("/cores/{core_id}/config-guard")
    async def inspect_config_guard(core_id: str, node_id: int | None = Query(None, ge=0)) -> dict:
        current, core, connection, supported = config_guard_core(core_id)
        applied = (connection.capabilities.get("config") or {}).get("vm_config_guard_enabled") if supported else None
        edit_supported = bool(supported and connection is not None
                              and connection.capabilities.get("vm_config_guard_edit") is True)
        rename_supported = bool(edit_supported and connection is not None
                                and connection.capabilities.get("vm_config_guard_rename") is True)
        response = {"core_id": core_id, "online": connection is not None, "supported": supported,
                    "edit_supported": edit_supported,
                    "rename_supported": rename_supported,
                    "guard_enabled": core.ops.vm_config_guard_enabled,
                    "applied_guard_enabled": applied if type(applied) is bool else None,
                    "items": [], "counts": dict.fromkeys(CONFIG_GUARD_COUNTS, 0), "global_config": None}
        if supported:
            configured = {item.node_id: item for item in current.config.nodes if item.core_id == core_id}
            inspect_payload: dict[str, Any] = {"node_id": node_id}
            if node_id is None:
                inspect_payload["known_ids"] = sorted(configured)
            try:
                inspection = await current.request(core_id, "config_guard_inspect", inspect_payload,
                                                   expected_connection=connection)
            except RemoteCoreError as error:
                raise HTTPException(503, str(error)) from error
            for item in inspection["items"]:
                node = configured.get(item["node_id"])
                item.update(configured_in_ldp=node is not None,
                            ldp_name=node.name if node else None,
                            automation_enabled=node.automation_enabled if node else None)
            response.update(inspection)
        return response

    @router.get("/cores/{core_id}/resource-history")
    async def resource_history(
        core_id: str,
        preset: Literal["1h", "6h", "12h", "today", "yesterday", "3d", "7d"] | None = None,
        start: str | None = None,
        end: str | None = None,
        max_points: int = Query(180, ge=30, le=400),
    ) -> dict:
        try:
            core_id = validate_core_id(core_id)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if not any(item.id == core_id for item in registry().config.cores):
            raise HTTPException(404, "找不到 Core")
        if (start is None) != (end is None):
            raise HTTPException(400, "起止时间必须同时提供")
        if start is not None and end is not None:
            try:
                start_at, end_at = (datetime.fromisoformat(value).astimezone(timezone.utc) for value in (start, end))
            except (ValueError, OverflowError, OSError) as error:
                raise HTTPException(400, "起止时间必须是有效的 ISO8601 时间") from error
            if not timedelta(0) < end_at - start_at <= timedelta(days=14):
                raise HTTPException(400, "开始时间必须早于结束时间，且跨度不得超过 14 天")
            preset = None
        else:
            preset = preset or "6h"
            now = datetime.now()
            today = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end_at = now.astimezone(timezone.utc)
            if preset.endswith("h"):
                start_at = end_at - timedelta(hours=int(preset[:-1]))
            elif preset == "yesterday":
                start_at = (today - timedelta(days=1)).astimezone(timezone.utc)
                end_at = (today - timedelta(seconds=1)).astimezone(timezone.utc)
            else:
                days_before_today = {"today": 0, "3d": 2, "7d": 6}[preset]
                start_at = (today - timedelta(days=days_before_today)).astimezone(timezone.utc)
        if metrics is None:
            raise HTTPException(503, "宿主机资源指标不可用")
        result = await asyncio.to_thread(
            metrics().query_host_resource_history, core_id,
            start_ts=math.floor(start_at.timestamp()), end_ts=math.floor(end_at.timestamp()), max_points=max_points,
        )
        result = await asyncio.to_thread(
            add_resource_history_mass_drops, result, core_id, start_at, end_at, operational_events,
        )
        return {"core_id": core_id, "preset": preset, "start_at": start_at.isoformat(),
                "end_at": end_at.isoformat(), **result}

    @router.get("/cores/{core_id}/memory-runs")
    async def memory_runs(core_id: str, days: int = Query(7, ge=1, le=30)) -> dict:
        current = registry()
        if not any(item.id == core_id for item in current.config.cores):
            raise HTTPException(404, "找不到 Core")
        if metrics is None:
            raise HTTPException(503, "memory metrics unavailable")
        return await asyncio.to_thread(metrics().get_vm_memory_runs_summary, core_id, days=days)

    @router.post("/cores/{core_id}/memory-probe")
    async def memory_probe(core_id: str, request: MemoryProbeRequest) -> dict:
        current = registry()
        if not any(item.id == core_id for item in current.config.cores):
            raise HTTPException(404, "找不到 Core")
        connection = current.connections.get(core_id)
        if connection is None or not current.is_current_connection(connection):
            raise HTTPException(503, "Core 未连接")
        if connection.capabilities.get("guest_memory_monitor") is not True or connection.capabilities.get("test_mode"):
            raise HTTPException(503, "该 Core 不支持内存体检")
        try:
            return await current.request(
                core_id,
                "memory_probe",
                request.model_dump(),
                timeout=max(45, request.duration_seconds + 30),
                expected_connection=connection,
            )
        except RemoteCoreError as error:
            raise HTTPException(503, str(error)) from error

    @router.post("/cores/{core_id}/config-guard/actions")
    async def mutate_config_guard(core_id: str, request: ConfigGuardActionRequest) -> dict:
        current, _, connection, supported = config_guard_core(core_id)
        if not supported:
            code, message = ("core_offline", "Core 未连接") if connection is None else (
                "config_guard_unsupported", "该 Core 不支持实例配置守护",
            )
            raise HTTPException(409, {"code": code, "message": message})
        if request.action == "update_config" and connection.capabilities.get("vm_config_guard_edit") is not True:
            raise HTTPException(409, {
                "code": "config_guard_edit_unsupported",
                "message": "当前 Core 版本不支持在线修改实例配置，请升级 Core",
            })
        if (request.action == "update_config" and request.config_patch is not None
                and request.config_patch.player_name is not None
                and connection.capabilities.get("vm_config_guard_rename") is not True):
            raise HTTPException(409, {
                "code": "config_guard_rename_unsupported",
                "message": "当前 Core 版本不支持在线修改虚拟机名称，请升级 Core",
            })
        wire_payload: dict[str, Any] = {"action": request.action, "node_ids": request.node_ids}
        patch_dict: dict[str, Any] | None = None
        if request.config_patch is not None:
            patch_dict = request.config_patch.model_dump(exclude_none=True)
            wire_payload["config_patch"] = patch_dict
        try:
            result = await current.request(core_id, "config_guard_mutate", wire_payload,
                                           expected_connection=connection)
        except RemoteCoreError as error:
            raise HTTPException(503, str(error)) from error
        rows = result["results"]
        succeeded = [item["node_id"] for item in rows if item["ok"]]
        failed_count = len(rows) - len(succeeded)
        if config_guard_action_recorded is not None:
            if patch_dict is not None:
                config_guard_action_recorded(core_id, request.action, succeeded, failed_count,
                                             updated_fields=sorted(patch_dict))
            else:
                config_guard_action_recorded(core_id, request.action, succeeded, failed_count)
        return {"core_id": core_id, "action": request.action, "ok": failed_count == 0,
                "succeeded_count": len(succeeded), "failed_count": failed_count, "results": rows}

    @router.get("/cores/{core_id}/disks")
    async def core_disks(core_id: str) -> dict:
        return await jobs().disks(core_id)

    @router.get("/script-config/schema")
    async def get_script_config_schema(artifact_id: str | None = Query(None, max_length=128)) -> dict:
        service = runtime()
        artifact_lib = service.jobs.artifacts if service is not None and service.jobs is not None else None
        try:
            return await asyncio.to_thread(resolve_script_ui_schema, artifact_lib, artifact_id=artifact_id)
        except ScriptConfigError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.get("/script-config/standalone.html")
    async def download_standalone_script_configurator(artifact_id: str | None = Query(None, max_length=128)) -> Response:
        service = runtime()
        artifact_lib = service.jobs.artifacts if service is not None and service.jobs is not None else None
        try:
            schema = await asyncio.to_thread(resolve_script_ui_schema, artifact_lib, artifact_id=artifact_id)
        except ScriptConfigError as error:
            raise HTTPException(error.status_code, error.message) from error
        html = render_standalone_configurator_html(schema)
        version_slug = re.sub(r"[^0-9A-Za-z._-]+", "_", str(schema.get("version") or "synced")).strip("_") or "synced"
        filename = f"cjhwy-script-configurator-{version_slug}.html"
        return Response(
            html.encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/cores/{core_id}/nodes/{node_id}/script-config")
    async def read_node_script_config(
        core_id: str,
        node_id: int,
        artifact_id: str | None = Query(None, max_length=128),
    ) -> dict:
        service = jobs()
        current = registry()
        core = next((item for item in current.config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "找不到 Core")
        try:
            schema = await asyncio.to_thread(resolve_script_ui_schema, service.artifacts, artifact_id=artifact_id)
        except ScriptConfigError as error:
            raise HTTPException(error.status_code, error.message) from error
        connection = current.connections.get(core_id)
        if connection is not None and not current.is_current_connection(connection):
            connection = None
        if connection is None or connection.capabilities.get("test_mode"):
            return {
                "core_id": core_id,
                "node_id": node_id,
                "online": False,
                "node_running": False,
                "exists": False,
                "values": dict(schema["defaults"]),
                "warnings": ["Core 未在线，显示默认配置"],
                "schema": schema,
            }
        if connection.capabilities.get("script_config") is not True:
            raise HTTPException(409, "当前 Core 版本不支持在线读取脚本配置")
        executor_pkg = (core.ops.boot_flow.executor_package or "com.xxexecutor.app").strip() or "com.xxexecutor.app"
        try:
            reply = await current.request(
                core_id,
                "script_config_read",
                {
                    "node_id": node_id,
                    "config_file": schema["config_file"],
                    "executor_package": executor_pkg,
                },
                timeout=20,
                expected_connection=connection,
            )
        except RemoteCoreError as error:
            raise HTTPException(503, str(error)) from error
        if not reply.get("node_running", True):
            return {
                "core_id": core_id,
                "node_id": node_id,
                "online": True,
                "node_running": False,
                "exists": False,
                "values": dict(schema["defaults"]),
                "warnings": ["节点未运行，无法直读客机存档；可直接编辑后提交运维队列写入"],
                "schema": schema,
            }
        if not reply.get("ok"):
            raise HTTPException(409, reply.get("error") or "读取客机脚本配置失败")
        exists = bool(reply.get("exists"))
        values, warnings, parse_ok = dict(schema["defaults"]), [], True
        try:
            if exists:
                values, warnings = saved_dat_to_values(schema, reply.get("raw_text") or "")
        except ScriptConfigError as error:
            warnings = [f"{error.message}；当前显示默认值"]
            parse_ok = False
        return {
            "core_id": core_id,
            "node_id": node_id,
            "online": True,
            "node_running": True,
            "exists": exists,
            "parse_ok": parse_ok,
            "selected_script": reply.get("selected_script"),
            "config_path": reply.get("config_path"),
            "values": values,
            "warnings": warnings,
            "schema": schema,
        }

    @router.put("/cores/{core_id}/nodes/{node_id}/script-config")
    async def write_node_script_config(
        core_id: str,
        node_id: int,
        payload: NodeScriptConfigWriteRequest,
    ) -> dict:
        service = jobs()
        current = registry()
        core = next((item for item in current.config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "找不到 Core")
        if payload.mode == "merge" and not payload.merge_ids:
            raise HTTPException(422, "局部合并模式必须提供 merge_ids")
        try:
            schema = await asyncio.to_thread(resolve_script_ui_schema, service.artifacts, artifact_id=payload.artifact_id)
            config_file = validate_config_filename(payload.config_file or schema["config_file"])
        except ScriptConfigError as error:
            raise HTTPException(error.status_code, error.message) from error
        expected_sha = str(payload.ui_sha256 or "").strip().lower()
        actual_sha = str(schema.get("ui_sha256") or "").strip().lower()
        if expected_sha and actual_sha and expected_sha != actual_sha:
            raise HTTPException(409, "脚本界面版本已变化（ui_sha256 不一致），请重新读取配置后再写入")
        connection = current.connections.get(core_id)
        if connection is not None and not current.is_current_connection(connection):
            connection = None
        if connection is None or connection.capabilities.get("test_mode"):
            raise HTTPException(409, "Core 未在线")
        if connection.capabilities.get("script_config") is not True:
            raise HTTPException(409, "当前 Core 版本不支持在线写入脚本配置")
        executor_pkg = (core.ops.boot_flow.executor_package or "com.xxexecutor.app").strip() or "com.xxexecutor.app"
        minimal_controls = [
            {
                "id": item["id"],
                "type": item["type"],
                "options": item["options"],
                "default_value": item["default_value"],
            }
            for item in schema["controls"]
        ]
        try:
            reply = await current.request(
                core_id,
                "script_config_write",
                {
                    "node_id": node_id,
                    "config_file": config_file,
                    "executor_package": executor_pkg,
                    "mode": payload.mode,
                    "merge_ids": payload.merge_ids if payload.mode == "merge" else None,
                    "values": {str(k): str(v) for k, v in payload.values.items()},
                    "controls": minimal_controls,
                    "restart_script": payload.restart_script,
                },
                timeout=35,
                expected_connection=connection,
            )
        except RemoteCoreError as error:
            raise HTTPException(503, str(error)) from error
        if not reply.get("ok"):
            status_code = 409 if reply.get("error_code") in {"node_not_running", "executor_not_installed", "executor_script_missing"} else 400
            raise HTTPException(status_code, reply.get("error") or "写入客机脚本配置失败")
        return reply

    @router.post("/jobs/preview")
    async def preview(payload: OpsRequest) -> dict:
        return await jobs().preview(payload)

    @router.post("/jobs", status_code=202)
    async def submit(payload: OpsRequest) -> dict:
        return await jobs().submit(payload)

    @router.get("/jobs")
    async def list_jobs(core_id: str | None = None, kind: str | None = None, status: JobStatus | None = None,
                        limit: int = Query(50, ge=1, le=200),
                        cursor: int | None = Query(None, ge=1, le=2**63 - 1)) -> dict:
        return jobs().store.list(core_id=core_id, kind=kind, status=status, limit=limit, cursor=cursor)

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict:
        return jobs().get(job_id)

    @router.post("/jobs/{job_id}/cancel", status_code=202)
    async def cancel_job(job_id: str) -> dict:
        return jobs().cancel(job_id)

    @router.post("/jobs/{job_id}/recover")
    async def recover_job(job_id: str, payload: RecoverRequest = RecoverRequest()) -> dict:
        return await jobs().recover(job_id, payload.scope)

    @router.post("/jobs/{job_id}/retry", status_code=202)
    async def retry_job(job_id: str) -> dict:
        return await jobs().retry(job_id)

    @router.post("/jobs/{job_id}/items/{item_id}/manual-decision")
    async def manual_decision(job_id: str, item_id: str, payload: ManualDecisionRequest) -> dict:
        return await jobs().send_manual_decision(job_id, item_id, payload.action)

    @router.post("/jobs/{job_id}/items/{item_id}/challenge-input")
    async def challenge_input(job_id: str, item_id: str, payload: ChallengeInputRequest,
                              response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return await jobs().send_challenge_input(job_id, item_id, payload.challenge_id, payload.code)

    @router.get("/login-templates")
    async def list_login_templates() -> dict:
        items = await asyncio.to_thread(jobs().login_templates.list_templates)
        return {"items": items}

    @router.post("/login-templates/starter", status_code=201)
    async def create_starter_login_template() -> dict:
        store = jobs().login_templates
        def _create():
            existing = {item["id"] for item in store.list_templates()}
            tid = "cjhwy_official"
            if tid in existing:
                tid = f"cjhwy_official_{len(existing) + 1}"
            return store.create_template(build_official_starter_template(tid))
        try:
            return await asyncio.to_thread(_create)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.post("/login-templates/import", status_code=201)
    async def import_login_template(payload: LoginTemplateImportRequest) -> dict:
        try:
            return await asyncio.to_thread(
                jobs().login_templates.import_template_bundle,
                payload.bundle,
                overwrite=payload.overwrite,
            )
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.get("/login-templates/{template_id}")
    async def get_login_template(template_id: str) -> dict:
        try:
            tid = validate_template_id(template_id)
            tpl = await asyncio.to_thread(jobs().login_templates.get_template, tid)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error
        if tpl is None:
            raise HTTPException(404, "找不到登号模板")
        return tpl

    @router.post("/login-templates", status_code=201)
    async def create_login_template(payload: dict[str, Any]) -> dict:
        try:
            return await asyncio.to_thread(jobs().login_templates.create_template, payload)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.put("/login-templates/{template_id}")
    async def update_login_template(template_id: str, payload: dict[str, Any]) -> dict:
        try:
            return await asyncio.to_thread(jobs().login_templates.update_template, template_id, payload)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.delete("/login-templates/{template_id}", status_code=204)
    async def delete_login_template(template_id: str) -> Response:
        try:
            deleted = await asyncio.to_thread(jobs().login_templates.delete_template, template_id)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error
        if not deleted:
            raise HTTPException(404, "找不到登号模板")
        return Response(status_code=204)

    @router.post("/login-templates/{template_id}/duplicate", status_code=201)
    async def duplicate_login_template(template_id: str, payload: LoginTemplateDuplicateRequest = LoginTemplateDuplicateRequest()) -> dict:
        try:
            return await asyncio.to_thread(
                jobs().login_templates.duplicate_template,
                template_id,
                new_name=payload.name,
                new_id=payload.id,
            )
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.get("/login-templates/{template_id}/export")
    async def export_login_template(template_id: str) -> dict:
        try:
            return await asyncio.to_thread(jobs().login_templates.export_template_bundle, template_id)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.post("/login-templates/{template_id}/assets", status_code=201)
    async def upload_login_template_asset(template_id: str, payload: LoginTemplateAssetUploadRequest) -> dict:
        raw_b64 = payload.png_base64.strip()
        if raw_b64.startswith("data:image/png;base64,"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except (ValueError, TypeError) as error:
            raise HTTPException(422, "PNG Base64 数据无效") from error

        def _crop_and_save() -> dict:
            store = jobs().login_templates
            tpl = store.get_template(template_id)
            if tpl is None:
                raise LoginTemplateError("template_not_found", f"找不到登号模板：{template_id}", 404)
            png_bytes = raw_bytes
            if payload.crop is not None:
                arr = np.frombuffer(raw_bytes, dtype=np.uint8)
                decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if decoded is None:
                    raise LoginTemplateError("invalid_asset", "无法解码待裁剪的 PNG 图片", 422)
                h, w = decoded.shape[:2]
                x1, y1, x2, y2 = payload.crop
                x1 = max(0, min(w - 1, int(x1)))
                y1 = max(0, min(h - 1, int(y1)))
                x2 = max(x1 + 1, min(w, int(x2)))
                y2 = max(y1 + 1, min(h, int(y2)))
                if x2 - x1 < 4 or y2 - y1 < 4:
                    raise LoginTemplateError("invalid_asset", "框选裁剪区域过小（至少 4×4 像素）", 422)
                patch = decoded[y1:y2, x1:x2]
                base_w = int(tpl.get("base_width") or w)
                base_h = int(tpl.get("base_height") or h)
                if w > 0 and h > 0 and (w != base_w or h != base_h):
                    rw = max(4, int(round((x2 - x1) * (base_w / w))))
                    rh = max(4, int(round((y2 - y1) * (base_h / h))))
                    interp = cv2.INTER_AREA if rw < patch.shape[1] else cv2.INTER_LINEAR
                    patch = cv2.resize(patch, (rw, rh), interpolation=interp)
                ok, encoded = cv2.imencode(".png", patch)
                if not ok:
                    raise LoginTemplateError("invalid_asset", "裁剪参考图编码失败", 500)
                png_bytes = encoded.tobytes()
            return store.save_asset(
                template_id,
                png_bytes,
                asset_id=payload.asset_id,
                label=payload.label,
                default_region=payload.default_region,
            )

        try:
            return await asyncio.to_thread(_crop_and_save)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.get("/login-templates/{template_id}/assets/{asset_id}")
    async def get_login_template_asset(template_id: str, asset_id: str) -> Response:
        try:
            tid = validate_template_id(template_id)
            aid = validate_asset_id(asset_id)
            raw = await asyncio.to_thread(jobs().login_templates.read_asset_bytes, tid, aid)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error
        if raw is None:
            raise HTTPException(404, "找不到参考图素材")
        return Response(raw, media_type="image/png", headers={"Cache-Control": "no-store"})

    @router.patch("/login-templates/{template_id}/assets/{asset_id}")
    async def patch_login_template_asset(
        template_id: str,
        asset_id: str,
        payload: LoginTemplateAssetPatchRequest,
    ) -> dict:
        patch_fields = {
            key: getattr(payload, key)
            for key in ("label", "default_region")
            if key in payload.model_fields_set
        }
        try:
            return await asyncio.to_thread(
                jobs().login_templates.update_asset_metadata,
                template_id,
                asset_id,
                **patch_fields,
            )
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

    @router.delete("/login-templates/{template_id}/assets/{asset_id}", status_code=204)
    async def delete_login_template_asset(template_id: str, asset_id: str) -> Response:
        try:
            deleted = await asyncio.to_thread(jobs().login_templates.delete_asset, template_id, asset_id)
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error
        if not deleted:
            raise HTTPException(404, "找不到参考图素材")
        return Response(status_code=204)

    @router.post("/cores/{core_id}/nodes/{node_id}/login-templates/test-locator")
    async def test_node_login_locator(
        core_id: str,
        node_id: Annotated[int, Path(ge=0, le=29990)],
        payload: LoginLocatorTestRequest,
    ) -> dict[str, Any]:
        try:
            core_id = validate_core_id(core_id)
        except ValueError as error:
            raise HTTPException(422, "Core ID 无效") from error
        raw_loc = payload.locator
        allowed_keys_by_type: dict[str, set[str]] = {
            "coords": {"type", "x", "y"},
            "ui": {"type", "resource_id", "text", "text_contains", "content_desc", "class_name", "index", "offset_x", "offset_y"},
            "image": {"type", "asset_id", "threshold", "region", "offset_x", "offset_y"},
            "activity": {"type", "activity_contains"},
        }
        loc_type = str(raw_loc.get("type") or "").strip() if isinstance(raw_loc, dict) else ""
        allowed_keys = allowed_keys_by_type.get(loc_type)
        if allowed_keys is None:
            raise HTTPException(422, "实测定位器 type 必须是 coords / ui / image / activity")
        extra_keys = sorted(set(raw_loc.keys()) - allowed_keys)
        if extra_keys:
            raise HTTPException(422, f"定位器包含未定义字段：{', '.join(extra_keys)}")
        if loc_type == "coords" and (type(raw_loc.get("x")) is not int or type(raw_loc.get("y")) is not int):
            raise HTTPException(422, "坐标定位的 x / y 必须是整数")
        try:
            locator = normalize_locator(raw_loc, allow_none=False)
            template_id = validate_template_id(payload.template_id) if payload.template_id is not None else None
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error
        except OverflowError as error:
            raise HTTPException(422, "定位器数值超出范围") from error

        current = registry()
        if not any(core.id == core_id for core in current.config.cores):
            raise HTTPException(404, "找不到 Core")
        connection = current.connections.get(core_id)
        if connection is None or not current.is_current_connection(connection):
            raise HTTPException(503, "Core 未在线")
        if connection.capabilities.get("test_mode"):
            raise HTTPException(409, "测试 Core 不支持实测登号定位器")
        if connection.capabilities.get("login_locator_test") is not True:
            raise HTTPException(409, "当前 Core 版本不支持实测登号定位器")

        template = {"base_width": 1280, "base_height": 720}
        assets_b64: dict[str, str] = {}
        try:
            if template_id is not None:
                store = jobs().login_templates
                template = await asyncio.to_thread(store.get_template, template_id)
                if template is None:
                    raise HTTPException(404, "找不到登号模板")
            eff_w = payload.base_width or template["base_width"]
            eff_h = payload.base_height or template["base_height"]
            if locator["type"] == "image":
                asset_id = locator["asset_id"]
                if payload.image_png_base64 is not None:
                    raw_b64 = payload.image_png_base64.strip()
                    if raw_b64.startswith("data:image/png;base64,"):
                        raw_b64 = raw_b64.split(",", 1)[1]
                    try:
                        raw_png = base64.b64decode(raw_b64, validate=True)
                    except (ValueError, TypeError) as error:
                        raise HTTPException(422, "待实测参考图 Base64 数据无效") from error
                    def _prepare_inline_patch() -> bytes:
                        from ldplayer2_core.login_templates import _validate_png_bytes
                        patch_bytes = raw_png
                        if payload.crop is not None:
                            arr = np.frombuffer(raw_png, dtype=np.uint8)
                            decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                            if decoded is None:
                                raise LoginTemplateError("invalid_asset", "无法解码待实测 PNG 图片", 422)
                            h, w = decoded.shape[:2]
                            x1, y1, x2, y2 = payload.crop
                            x1 = max(0, min(w - 1, int(x1)))
                            y1 = max(0, min(h - 1, int(y1)))
                            x2 = max(x1 + 1, min(w, int(x2)))
                            y2 = max(y1 + 1, min(h, int(y2)))
                            if x2 - x1 < 4 or y2 - y1 < 4:
                                raise LoginTemplateError("invalid_asset", "框选裁剪区域过小（至少 4×4 像素）", 422)
                            patch = decoded[y1:y2, x1:x2]
                            if w > 0 and h > 0 and (w != eff_w or h != eff_h):
                                rw = max(4, int(round((x2 - x1) * (eff_w / w))))
                                rh = max(4, int(round((y2 - y1) * (eff_h / h))))
                                interp = cv2.INTER_AREA if rw < patch.shape[1] else cv2.INTER_LINEAR
                                patch = cv2.resize(patch, (rw, rh), interpolation=interp)
                            ok, encoded = cv2.imencode(".png", patch)
                            if not ok:
                                raise LoginTemplateError("invalid_asset", "裁剪参考图编码失败", 500)
                            patch_bytes = encoded.tobytes()
                        _validate_png_bytes(patch_bytes)
                        return patch_bytes
                    raw = await asyncio.to_thread(_prepare_inline_patch)
                else:
                    if template_id is None:
                        raise HTTPException(409, "参考图定位需要指定登号模板或内联参考图数据")
                    raw = await asyncio.to_thread(store.read_asset_bytes, template_id, asset_id)
                    if raw is None:
                        raise HTTPException(404, "找不到参考图素材")
                if 4 * ((len(raw) + 2) // 3) > MAX_DISPATCH_ASSETS_B64_BYTES:
                    raise HTTPException(409, "参考图编码体积超过派发上限，请裁剪后重试")
                assets_b64[asset_id] = base64.b64encode(raw).decode("ascii")
        except LoginTemplateError as error:
            raise HTTPException(error.status_code, error.message) from error

        try:
            reply = await current.request(
                core_id, "login_locator_test",
                {
                    "node_id": node_id,
                    "locator": locator,
                    "base_width": eff_w,
                    "base_height": eff_h,
                    "assets_b64": assets_b64,
                },
                timeout=18, expected_connection=connection,
            )
        except (RuntimeError, OSError, WebSocketDisconnect) as error:
            raise HTTPException(503, "Core 未能完成登号定位器实测，请检查连接后重试") from error
        if (error_code := reply.get("error_code")) is not None:
            status = 409 if error_code in ("node_not_running", "template_assets_missing") else 503
            raise HTTPException(status, reply["error"])
        return reply

    @router.post("/cores/{core_id}/nodes/{node_id}/ui-snapshot")
    async def capture_node_ui_snapshot(
        core_id: str,
        node_id: int,
        payload: UiSnapshotRequest = UiSnapshotRequest(),
    ) -> dict:
        current = registry()
        core = next((item for item in current.config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "找不到 Core")
        connection = current.connections.get(core_id)
        if connection is not None and not current.is_current_connection(connection):
            connection = None
        if connection is None or connection.capabilities.get("test_mode"):
            raise HTTPException(409, "Core 未在线")
        if connection.capabilities.get("ui_snapshot") is not True:
            raise HTTPException(409, "当前 Core 版本不支持在线抓屏与控件树采集")
        try:
            reply = await current.request(
                core_id,
                "ui_snapshot_capture",
                {
                    "node_id": node_id,
                    "include_screenshot": payload.include_screenshot,
                    "include_ui_tree": payload.include_ui_tree,
                },
                timeout=25,
                expected_connection=connection,
            )
        except RemoteCoreError as error:
            raise HTTPException(503, str(error)) from error
        if not reply.get("node_running", True):
            raise HTTPException(409, "目标节点未运行，请先启动该节点并打开游戏画面后再抓取")
        if not reply.get("ok"):
            raise HTTPException(409, reply.get("error") or "抓取节点画面与控件树失败")
        return reply

    @router.post("/login/sessions", status_code=201)
    async def create_login_credential_session(payload: LoginCredentialSessionRequest) -> dict:
        entries = []
        for entry in payload.entries:
            if entry.core_id is not None:
                validate_core_id(entry.core_id)
            entries.append(entry.model_dump())
        try:
            return jobs().login_credentials.create_session(entries, ttl_seconds=payload.ttl_seconds)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.delete("/login/sessions/{session_id}", status_code=204)
    async def revoke_login_credential_session(session_id: str) -> Response:
        jobs().login_credentials.revoke_session(session_id)
        return Response(status_code=204)

    @router.get("/login-vault/nodes")
    async def list_vault_nodes(core_id: str | None = None) -> dict:
        return {"nodes": jobs().login_vault.list_nodes(core_id), "vault_healthy": True}

    @router.get("/login-vault/nodes/{core_id}/{node_id}")
    async def get_vault_node(core_id: str, node_id: int) -> dict:
        node = jobs().login_vault.get_node_summary(core_id, node_id)
        if node is None:
            raise LoginVaultError("login_vault_node_not_found", "找不到节点凭据记录", 404)
        return node

    @router.put("/login-vault/nodes/{core_id}/{node_id}")
    async def update_vault_node(core_id: str, node_id: int, payload: LoginVaultNodeRequest) -> dict:
        service = jobs()
        current = service.login_vault.get_node_summary(core_id, node_id)
        values = payload.model_dump(exclude_unset=True)
        template_id = values.get("login_template_id", current["login_template_id"] if current else None)
        enabled = values.get("auto_relogin_enabled", current["auto_relogin_enabled"] if current else False)
        if template_id and ("login_template_id" in values or enabled):
            try:
                template = service.login_templates.get_template(template_id)
                if template is None:
                    raise LoginTemplateError("template_not_found", "找不到登号模板", 404)
                if enabled:
                    validate_template_for_unattended_relogin(template)
                    service.login_templates.build_execution_bundle(template_id)
            except LoginTemplateError as error:
                raise LoginVaultError(error.code, error.message, error.status_code) from error
        if ("username" in values or "password" in values) and not (payload.username and payload.password):
            raise LoginVaultError("invalid_login_vault_credential", "须同时提供有效账号和密码")
        node = service.login_vault.upsert_node(core_id, node_id, **values)
        if not node["auto_relogin_enabled"] or payload.reset_circuit or payload.username is not None:
            service.task_center.clear_boot_relogin_backoff(core_id, node_id)
        service.task_center.request_replan("login vault node updated")
        if on_vault_changed is not None:
            on_vault_changed(core_id)
        return node

    @router.delete("/login-vault/nodes/{core_id}/{node_id}", status_code=204)
    async def delete_vault_node(core_id: str, node_id: int) -> Response:
        service = jobs()
        if not service.login_vault.delete_node(core_id, node_id):
            raise LoginVaultError("login_vault_node_not_found", "找不到节点凭据记录", 404)
        service.task_center.clear_boot_relogin_backoff(core_id, node_id)
        service.task_center.request_replan("login vault node deleted")
        if on_vault_changed is not None:
            on_vault_changed(core_id)
        return Response(status_code=204)

    @router.post("/login-vault/nodes/{core_id}/{node_id}/reset-circuit")
    async def reset_vault_circuit(core_id: str, node_id: int) -> dict:
        service = jobs()
        node = service.login_vault.reset_circuit(core_id, node_id)
        if node is None:
            raise LoginVaultError("login_vault_node_not_found", "找不到节点凭据记录", 404)
        service.task_center.clear_boot_relogin_backoff(core_id, node_id)
        service.task_center.request_replan("boot relogin circuit reset")
        if on_vault_changed is not None:
            on_vault_changed(core_id)
        return node

    @router.post("/login-vault/export")
    async def export_vault(payload: LoginVaultExportRequest) -> dict:
        return await asyncio.to_thread(jobs().login_vault.export_encrypted_bundle, payload.passphrase)

    @router.post("/login-vault/import")
    async def import_vault(payload: LoginVaultImportRequest) -> dict:
        service = jobs()
        result = await asyncio.to_thread(service.login_vault.import_encrypted_bundle,
                                         payload.bundle, payload.passphrase, overwrite=payload.overwrite)
        service.task_center.request_replan("login vault imported")
        if on_vault_changed is not None:
            on_vault_changed(None)
        return result

    @router.post("/login-vault/reset", status_code=204)
    async def reset_vault(payload: LoginVaultResetRequest) -> Response:
        service = jobs()
        service.login_vault.reset()
        service.task_center.request_replan("login vault reset")
        if on_vault_changed is not None:
            on_vault_changed(None)
        return Response(status_code=204)

    @router.get("/health")
    async def health(since_id: int | None = Query(None, ge=0, le=2**63 - 1)) -> dict:
        return await active().health(registry(), since_id)

    @router.post("/health/{scope}/{component}/restart", status_code=202)
    async def restart(scope: str, component: str, payload: RestartRequest) -> dict:
        if component == "process" and not CORE_PROCESS_RESTART_ENABLED:
            raise HTTPException(409, PROCESS_RESTART_DISABLED)
        service = active()
        if scope == "backend":
            if not service.supervisor.restartable(component):
                raise HTTPException(404, "unknown or non-restartable subsystem")
            accepted = service.supervisor.restart(component)
        else:
            cores = registry()
            entry = service.core_health(cores).get(scope)
            if entry is None:
                raise HTTPException(404, "unknown core")
            if not entry["online"]:
                raise HTTPException(409, "core is offline")
            if component == "process":
                probe = entry["job_breakaway_verified"]
                eligible = ("verified", "not_required")
                if probe["core_vm_launch"] not in eligible:
                    raise HTTPException(409, "Core 虚拟机启动路径未通过 Breakaway 核验")
                if entry["performance_mode_enabled"] and probe["start_runtime_svc"] not in eligible:
                    raise HTTPException(409, "Vulkan SVC 启动路径未通过 Breakaway 核验")
                unknown = entry["unknown_running_vms"]
                if unknown is not False:
                    raise HTTPException(409, "存在归属不明的运行中实例，拒绝重启" if unknown is True else
                                        "尚未确认运行中实例归属状态，拒绝重启")
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", component):
                raise HTTPException(404, "unknown or non-restartable subsystem")
            try:
                result = await cores.request(scope, "ops_restart_subsystem", {"component": component},
                                             timeout=60 if component == "process" else 10,
                                             allow_test_mode=True)
            except RemoteCoreError as error:
                raise HTTPException(503, "core did not accept subsystem restart") from error
            if not isinstance(result, dict) or "accepted" not in result:
                raise HTTPException(503, "core did not accept subsystem restart")
            if result.get("unknown"):
                raise HTTPException(404, "unknown or non-restartable subsystem")
            if component == "process" and result.get("reason"):
                raise HTTPException(409, result["reason"])
            accepted = result.get("accepted") is True
        if not accepted:
            raise HTTPException(409, "subsystem replacement already in progress or previous generation still running")
        service.store.emit({"level": "WARNING", "timestamp_utc": utc_text(), "subsystem": component,
                            "core_id": "" if scope == "backend" else scope,
                            "message": f"manual subsystem restart accepted: {payload.reason or '(no reason)'}"})
        return {"accepted": True, "scope": scope, "component": component}

    @router.get("/logs")
    async def logs(origin: Literal["backend", "core"] | None = None, core_id: str | None = None,
                   level: Literal["WARNING", "ERROR", "CRITICAL"] | None = None,
                   subsystem: str | None = None, node_id: int | None = Query(None, ge=0, le=2**63 - 1),
                   job_id: str | None = None, q: str | None = Query(None, max_length=500),
                   aggregate: bool = False, limit: int = Query(50, ge=1, le=200), cursor: str | None = None) -> dict:
        service = active()
        filters = dict(origin=origin, core_id=core_id, level=level, subsystem=subsystem, node_id=node_id, job_id=job_id, q=q)
        try:
            result = await asyncio.to_thread(service.store.query, filters=filters, limit=limit, cursor=cursor, aggregate=aggregate)
        except ValueError as error:
            raise HTTPException(422, "invalid diagnostic cursor") from error
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "diagnostic log storage unavailable") from error
        result["total_dropped_core_events"] = sum(total for _, _, total in service.dropped.values())
        return result

    @router.post("/diagnostics/export")
    async def export(payload: ExportRequest = ExportRequest()) -> Response:
        service = active()
        try:
            core_ids = None if payload.core_ids is None else [validate_core_id(item) for item in payload.core_ids]
        except ValueError as error:
            raise HTTPException(422, "invalid core_id") from error
        snapshot = await service.health(registry())
        if core_ids is not None:
            snapshot["cores"] = {key: value for key, value in snapshot["cores"].items() if key in core_ids}
        try:
            data = await asyncio.to_thread(
                service.store.export, snapshot, hours=payload.hours, core_ids=core_ids, include_logs=payload.include_logs,
                recent_jobs=service.jobs.recent(payload.hours, core_ids) if service.jobs else None,
                toolkit_probes={key: value for key, value in service.jobs.toolkit_probes.items()
                                if core_ids is None or key in core_ids} if service.jobs else None,
            )
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "diagnostic log storage unavailable") from error
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="ldplayer2-diagnostics.zip"', "Cache-Control": "no-store",
        })

    return router
