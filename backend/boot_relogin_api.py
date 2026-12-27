"""Core 当前连接专用的托管重登协议。"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from hashlib import sha256
import ipaddress
import json
import re
from secrets import compare_digest
from time import monotonic
from typing import Annotated, Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ldplayer2_core.config import _ANDROID_PACKAGE_RE
from ldplayer2_core.identity import node_key
from ldplayer2_core.login_templates import LoginTemplateError, STEP_ID_RE, validate_template_for_unattended_relogin
from ldplayer2_core.remote_commands import CoreConnection

from .login_vault import DETECT_OUTCOMES, ERROR_CODES, LoginVaultError


CORE_BOOT_RELOGIN_PATH = re.compile(r"/cores/[^/]+/nodes/[0-9]+/boot-relogin/(?:detect-plan|acquire|report)")
_ROUTE = "/cores/{core_id}/nodes/{node_id:int}/boot-relogin"
_Id = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
ACQUIRE_GUARD_SECONDS = 110


class DetectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resolved_game_package: str | None = Field(default=None, max_length=160)


class AcquireRequest(DetectRequest):
    plan_id: _Id


class ReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: _Id
    attempt_id: _Id | None = None
    outcome: Literal["logged_in", "detect_timeout", "succeeded", "guard_triggered", "manual_required", "failed"]
    matched_guard: str | None = Field(default=None, pattern=STEP_ID_RE.pattern)
    error_code: str | None = Field(default=None, max_length=48)


@dataclass
class _Plan:
    plan_id: str
    run_epoch: str
    package: str | None
    template_id: str
    updated_at: str
    credential_version: int
    detector_digest: bytes
    expires_at: float
    attempt_id: str | None = None
    guard_names: dict[str, str] = field(default_factory=dict)
    reported_detection: bool = False


def _detector_digest(detector: dict) -> bytes:
    return sha256(json.dumps(detector, sort_keys=True).encode()).digest()


def is_loopback_client_host(host: str | None) -> bool:
    if not host:
        return True
    cleaned = str(host).strip().lower()
    if cleaned in {"localhost", "testclient"}:
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def make_boot_relogin_router(runtime, registry, record_event, finish_abort,
                             *, on_vault_changed: Callable[[str], None] | None = None):
    router = APIRouter()

    async def authorized_core(core_id: str, request: Request) -> CoreConnection:
        current = registry()
        token = request.headers.get("X-Core-Token", "")
        if not token or not token.isascii() or not current.authenticate(core_id, token):
            raise LoginVaultError("invalid_core_token", "Core Token 无效", 401)
        connection = current.connections.get(core_id)
        session = request.headers.get("X-Core-Connection-Token", "")
        if (connection is None or not current.is_current_connection(connection)
                or not connection.boot_relogin_token or not session.isascii()
                or not compare_digest(session, connection.boot_relogin_token)
                or connection.capabilities.get("test_mode")
                or connection.capabilities.get("boot_relogin") is not True
                or not current.is_production_core(core_id)):
            raise LoginVaultError("boot_relogin_core_forbidden", "当前 Core 连接不可使用自动重登", 403)
        return connection

    def service():
        active = runtime()
        if active is None or active.jobs is None:
            raise LoginVaultError("login_vault_unavailable", "节点凭据库不可用", 503)
        return active.jobs

    def ready(jobs, core_id: str, node_id: int, package: str | None):
        if package is not None and not _ANDROID_PACKAGE_RE.fullmatch(package):
            raise LoginVaultError("invalid_boot_relogin_package", "游戏包名无效")
        key = node_key(core_id, node_id)
        core = next((row for row in registry().config.cores if row.id == core_id), None)
        config = jobs.task_center.node_configs.get(key)
        epoch = jobs.task_center.boot_relogin_run_epoch(core_id, node_id)
        if core is None or core.ops.boot_flow.mode != "managed" or config is None or not config.automation_enabled or epoch is None:
            return None
        node = jobs.login_vault.get_node_summary(core_id, node_id)
        if (not node or not node["auto_relogin_enabled"] or not node["has_credential"]
                or not node["login_template_id"] or node["circuit_open"] or node["pending_attempt"]):
            return None
        template_id = node["login_template_id"]
        execution = jobs.login_templates.build_execution_bundle(template_id)
        template = execution["template"]
        validate_template_for_unattended_relogin(template)
        if package is not None and not any(fnmatchcase(package, pattern) for pattern in template["game_packages"]):
            return None
        detector = jobs.login_templates.build_detect_bundle(template_id)
        return epoch, node, execution, detector

    @router.post(f"{_ROUTE}/detect-plan")
    async def detect_plan(core_id: str, node_id: int, payload: DetectRequest,
                          connection: CoreConnection = Depends(authorized_core)) -> dict:
        jobs = service()
        previous = connection.boot_relogin_plans.get(node_id)
        try:
            result = ready(jobs, core_id, node_id, payload.resolved_game_package)
        except LoginTemplateError as error:
            return {"eligible": False, "reason": error.code}
        except LoginVaultError as error:
            if error.status == 503:
                return {"eligible": False, "reason": error.code}
            raise
        if result is None:
            return {"eligible": False, "reason": "boot_relogin_not_eligible"}
        epoch, node, _, detector = result
        if previous is not None and previous.run_epoch == epoch and previous.attempt_id is not None:
            return {"eligible": False, "reason": "boot_relogin_already_attempted"}
        ttl = detector["relogin_detection"]["detect_timeout_seconds"] + 20
        plan = _Plan(uuid4().hex, epoch, payload.resolved_game_package, detector["template_id"],
                     detector["updated_at"], node["credential_version"], _detector_digest(detector), monotonic() + ttl)
        connection.boot_relogin_plans[node_id] = plan
        jobs.task_center.set_boot_relogin_guard(core_id, node_id, ttl)
        return {"eligible": True, "plan_id": plan.plan_id, **detector}

    @router.post(f"{_ROUTE}/acquire")
    async def acquire(core_id: str, node_id: int, payload: AcquireRequest, request: Request,
                      connection: CoreConnection = Depends(authorized_core)) -> dict:
        jobs = service()
        plan = connection.boot_relogin_plans.get(node_id)

        def reject_pre_issue(code: str, message: str, status: int = 409) -> None:
            if plan is not None:
                jobs.task_center.clear_boot_relogin_guard(core_id, node_id, run_epoch=plan.run_epoch)
            raise LoginVaultError(code, message, status)

        client_host = request.client.host if request.client else None
        http_secure_or_local = request.url.scheme == "https" or is_loopback_client_host(client_host)
        if not http_secure_or_local or getattr(connection, "is_secure_or_loopback", True) is False:
            reject_pre_issue("core_transport_insecure", "非本机回环 Core 必须使用 HTTPS/WSS 才能领取登录凭据", 403)
        if (plan is None or plan.plan_id != payload.plan_id or plan.expires_at <= monotonic()
                or plan.attempt_id is not None or plan.reported_detection
                or not payload.resolved_game_package or plan.package != payload.resolved_game_package):
            reject_pre_issue("boot_relogin_plan_stale", "自动重登检测计划已失效", 409)
        try:
            result = ready(jobs, core_id, node_id, payload.resolved_game_package)
        except LoginTemplateError as error:
            if plan is not None:
                jobs.task_center.clear_boot_relogin_guard(core_id, node_id, run_epoch=plan.run_epoch)
            raise LoginVaultError("boot_relogin_plan_stale", "自动重登模板已不可用", 409) from error
        if result is None:
            reject_pre_issue("boot_relogin_not_eligible", "节点当前不能领取自动重登凭据", 409)
        epoch, node, execution, detector = result
        if (epoch != plan.run_epoch or node["credential_version"] != plan.credential_version
                or _detector_digest(detector) != plan.detector_digest):
            reject_pre_issue("boot_relogin_plan_stale", "节点、模板或凭据已变更", 409)
        credential, attempt = jobs.login_vault.begin_boot_attempt(
            core_id, node_id, run_epoch=epoch, template_updated_at=plan.updated_at,
            expected_template_id=plan.template_id, expected_credential_version=plan.credential_version,
        )
        plan.attempt_id = attempt["attempt_id"]
        plan.guard_names = {guard["id"]: guard["name"] for guard in execution["template"]["manual_guards"] if guard["enabled"]}
        jobs.task_center.set_boot_relogin_guard(core_id, node_id, ACQUIRE_GUARD_SECONDS)
        if on_vault_changed is not None:
            on_vault_changed(core_id)
        finish_abort(core_id, node_id, "pending_unconfirmed", True, epoch, pending_attempt_id=plan.attempt_id)
        return {"attempt_id": plan.attempt_id, **execution, "credentials": credential}

    @router.post(f"{_ROUTE}/report")
    async def report(core_id: str, node_id: int, payload: ReportRequest,
                     connection: CoreConnection = Depends(authorized_core)) -> dict:
        jobs = service()
        detection = payload.outcome in DETECT_OUTCOMES
        if ((payload.attempt_id is None) != detection
                or payload.error_code is not None and payload.error_code not in ERROR_CODES
                or payload.matched_guard is not None and payload.outcome != "guard_triggered"):
            raise LoginVaultError("invalid_boot_relogin_report", "自动重登报告字段无效")
        plan = connection.boot_relogin_plans.get(node_id)
        epoch = jobs.task_center.boot_relogin_run_epoch(core_id, node_id)
        if plan is None or plan.plan_id != payload.plan_id:
            return {"stale": True}
        if detection:
            if plan.attempt_id is not None or plan.run_epoch != epoch or plan.expires_at <= monotonic():
                return {"stale": True}
            if plan.reported_detection:
                return {"duplicate": True}
        elif payload.attempt_id != plan.attempt_id:
            return {"stale": True}
        if payload.matched_guard is not None and payload.matched_guard not in plan.guard_names:
            raise LoginVaultError("invalid_boot_relogin_report", "守卫编号未在派发模板中启用")
        result = jobs.login_vault.record_boot_report(
            core_id, node_id, attempt_id=payload.attempt_id, outcome=payload.outcome,
            error_code=payload.error_code, matched_guard=plan.guard_names.get(payload.matched_guard),
            current_run_epoch=epoch,
        )
        if result.get("stale") or result.get("duplicate"):
            return result
        if detection:
            plan.reported_detection = True
        if detection or payload.outcome == "succeeded":
            jobs.task_center.clear_boot_relogin_guard(core_id, node_id, run_epoch=plan.run_epoch)
        if not detection:
            opened = result["circuit_opened"]
            message = "节点托管自动重登成功" if payload.outcome == "succeeded" else "节点托管自动重登中止"
            record_event(category="ops", action=f"boot_relogin_{payload.outcome}", message=message,
                         core_id=core_id, node_id=node_id, severity=(
                             "critical" if opened else "info" if payload.outcome == "succeeded" else "warning"),
                         payload={"error_code": payload.error_code, "guard_id": payload.matched_guard})
            if payload.outcome != "succeeded":
                finish_abort(core_id, node_id, payload.error_code or payload.outcome, opened, result["run_epoch"])
            if on_vault_changed is not None:
                on_vault_changed(core_id)
        return {"ok": True}

    return router
