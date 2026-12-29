"""Schedule durable maintenance jobs and reconcile them with the current Core connection."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
import json
import re
import sqlite3
from time import monotonic
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator
from starlette.websockets import WebSocketDisconnect

from ldplayer2_core.android_sdk import AndroidSDK, ArtifactError
from ldplayer2_core.identity import NodeKey, node_key, validate_core_id
from ldplayer2_core.config import _ANDROID_PACKAGE_RE, parse_performance_mode
from ldplayer2_core.disk_maintenance import DISK_JOBS, DISK_OPTIONS, DISK_TYPES, UNSAFE_DISK, window_open
from ldplayer2_core.logger import log
from ldplayer2_core.login_templates import (LoginTemplateError, LoginTemplateStore, validate_template_id,
                                            validate_template_for_auto_verification,
                                            validate_template_for_unattended_relogin)
from ldplayer2_core.operation_records import GateBudget
from ldplayer2_core.ops_executor import KIND_MODES
from ldplayer2_core.ops_kit import supports_disk_transactions
from ldplayer2_core.remote_commands import RemoteCoreError
from ldplayer2_core.script_config import ScriptConfigError, resolve_script_ui_schema, validate_config_filename
from ldplayer2_core.task_center import MaintenanceConflict

from .artifacts import ArtifactLibrary
from .login_credentials import LoginCredentialVault, mask_username
from .login_vault import LoginVaultError, LoginVaultStore
from .login_vault import _credential as normalize_vault_credential
from .ops_store import TERMINAL, OpsStore


JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled", "recovery_required"]
Scope = Literal["records", "instances", "all"]
_GATES = {"idle", "draining_regular", "holding_maintenance", "conflict"}
_RPC_ERRORS = (RemoteCoreError, OSError, RuntimeError, WebSocketDisconnect)
_ARTIFACT_KEYS = {"artifact_id", "sha256", "size_bytes"}
_DISTRIBUTION_OPTIONS = {
    "apk_install": {"grant_basic_permissions", "check_or_enable_root", "confirm_enable_instance_root",
                    "auto_grant_root_dialog"},
    "executor_script_push": {"set_as_selected", "cleanup_duplicate_copies"},
}
_DISK_KINDS = DISK_JOBS | {"disk_backup_cleanup"}
_BUSINESS_PARAMS = {"performance_mode_switch": {"target_enabled", "options", "target_launch_mode"},
                    "guest_trim": {"action", "tier", "stop_unused_daemons", "disable_audio_hal",
                                   "immersive_status_bar"},
                    "host_adblock": {"action"}, "artifact_prefetch": _ARTIFACT_KEYS,
                    "vm_clone_batch": {"template_node_id", "nodes", "auto_enroll_config_guard",
                                       "auto_register_nodes", "auto_push_script_config",
                                       "config_file", "artifact_id", "ui_sha256", "push_concurrency",
                                       "auto_login_template_id", "auto_login_credential_session_id",
                                       "auto_login_concurrency", "save_credentials_to_vault",
                                       "auto_relogin_enabled", "vault_template_id"},
                    "vm_remove": {"node_ids", "auto_unregister_nodes"},
                    "executor_config_push": {"config_file", "values", "mode", "merge_ids", "artifact_id",
                                             "ui_sha256", "concurrency"},
                    "account_login": {"template_id", "credential_session_id", "concurrency", "game_package_override",
                                      "use_saved_credential", "save_credentials_to_vault", "verification_mode",
                                      "allow_remote_challenge", "ephemeral_data"},
                    **{kind: {"artifact_id", "sha256"} | options for kind, options in _DISTRIBUTION_OPTIONS.items()}}
_FEATURES = {"guest_trim": "guest_trim", "host_adblock": "host_adblock",
             "performance_mode_switch": "runtime_vulkan"}


class DiskTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: StrictInt = Field(ge=0, le=29990)
    vm_uuid: UUID
    disk_type: Literal["data.vmdk", "sdcard.vmdk"]
    disk_path: str = Field(min_length=1, max_length=1024)


class DiskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    disks: list[DiskTarget] | None = Field(default=None, min_length=1, max_length=2000)
    node_ids: list[Annotated[StrictInt, Field(ge=0, le=29990)]] | None = Field(
        default=None, min_length=1, max_length=1000)
    shutdown_mode: Literal["soft_drain", "graceful_now"]
    drain_timeout_minutes: StrictInt = Field(default=45, ge=0, le=1440)


class CompactRequest(DiskRequest):
    min_savings_mib: StrictInt = Field(default=64, ge=0, le=1048576)
    repair_duplicate_gte: StrictBool = True
    repair_ext4: StrictBool = True
    keep_backup: StrictBool = True
    compress_system: StrictBool = False


class BackupCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]] = Field(min_length=1, max_length=2000)


class OpsTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    core_id: str
    node_id: StrictInt = Field(ge=0, le=29990)


class OpsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["proxy_bind", "noop", "noop_host", "noop_node",
                  "performance_mode_switch", "guest_trim", "host_adblock",
                  "vm_clone_batch", "vm_remove",
                  "artifact_prefetch", "apk_install", "executor_script_push",
                  "executor_config_push", "account_login",
                  "disk_audit", "disk_compact", "disk_backup_cleanup"]
    core_ids: list[str] | None = Field(default=None, min_length=1, max_length=200)
    targets: list[OpsTarget] | None = Field(default=None, min_length=1, max_length=2000)
    params: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_selection(self):
        mode = KIND_MODES[self.kind]
        if mode == "node_online":
            if not self.targets or self.core_ids is not None:
                raise ValueError("node maintenance requires targets")
        elif not self.core_ids or self.targets is not None:
            raise ValueError("Core maintenance requires core_ids")
        for core_id in self.core_ids or [target.core_id for target in self.targets]:
            validate_core_id(core_id)
        params = self.params
        if self.kind in _DISK_KINDS:
            if len(self.core_ids) != 1:
                raise ValueError("磁盘维护每次请求必须指定一个 Core")
            model = {"disk_audit": DiskRequest, "disk_compact": CompactRequest,
                     "disk_backup_cleanup": BackupCleanupRequest}[self.kind]
            validated = model.model_validate(params)
            if self.kind in DISK_JOBS:
                if (validated.disks is None) == (validated.node_ids is None):
                    raise ValueError("请选择精确磁盘列表或节点列表之一")
                keys = ([(d.node_id, d.disk_type) for d in validated.disks]
                        if validated.disks else validated.node_ids)
            else:
                keys = validated.backup_ids
            if len(set(keys)) != len(keys):
                raise ValueError("磁盘维护目标重复")
            self.params = validated.model_dump(mode="json", exclude_none=True)
            return self
        allowed = _BUSINESS_PARAMS.get(self.kind, set()) | ({"maintenance_concurrency"} if mode == "node_online" else set())
        if self.kind == "executor_config_push":
            allowed |= {"script_ui"}
        if self.kind in _DISTRIBUTION_OPTIONS:
            allowed |= {"concurrency"}
            if "concurrency" in params and "maintenance_concurrency" in params:
                raise ValueError("并发参数只接受 concurrency 或 maintenance_concurrency 之一")
        if params.keys() - allowed:
            raise ValueError("unsupported maintenance parameters")
        k = params.get("concurrency", params.get("maintenance_concurrency", 4))
        if type(k) is not int or k < 1:
            raise ValueError("maintenance_concurrency must be a positive integer")
        if self.kind == "performance_mode_switch":
            options = params.get("options")
            if type(params.get("target_enabled")) is not bool or not isinstance(options, dict) or "enabled" in options:
                raise ValueError("性能模式切换要求 target_enabled 布尔值和 options 对象")
            if "target_launch_mode" in params and params["target_launch_mode"] not in {
                "standard", "hidden", "headless",
            }:
                raise ValueError("target_launch_mode 无效")
            parse_performance_mode({"enabled": params["target_enabled"], **options})
        elif self.kind == "guest_trim":
            action = params.get("action")
            if (action not in ("audit", "apply", "restore", "reenforce")
                    or "tier" in params and (type(params["tier"]) is not int or not 1 <= params["tier"] <= 3)
                    or action == "apply" and "tier" not in params
                    or action == "restore" and "tier" in params
                    or "stop_unused_daemons" in params and (
                        type(params["stop_unused_daemons"]) is not bool or action not in ("apply", "reenforce"))
                    or any(type(params[key]) is not bool or action != "apply"
                           for key in ("disable_audio_hal", "immersive_status_bar") if key in params)):
                raise ValueError("客机裁剪动作或参数无效")
            if any(t.node_id > 999 for t in self.targets):
                raise ValueError("客机裁剪仅支持节点编号 0–999")
        elif self.kind == "host_adblock" and params.get("action") not in ("apply", "restore"):
            raise ValueError("去广告动作必须为 apply 或 restore")
        elif self.kind == "vm_clone_batch":
            if len(self.core_ids or ()) != 1:
                raise ValueError("模板机克隆每次请求必须指定一个 Core")
            template_id = params.get("template_node_id", 0)
            if type(template_id) is not int or not 0 <= template_id <= 999:
                raise ValueError("模板机编号必须为 0–999 的整数")
            nodes_spec = params.get("nodes")
            if not isinstance(nodes_spec, list) or not 1 <= len(nodes_spec) <= 20:
                raise ValueError("单批克隆节点数必须在 1–20 之间")
            for idx, item in enumerate(nodes_spec):
                if not isinstance(item, dict):
                    raise ValueError(f"第 {idx + 1} 项节点规格无效")
                if "password" in item or (isinstance(item.get("account"), dict) and item["account"].get("password")):
                    raise ValueError("克隆任务参数禁止携带明文账号密码")
                if item.keys() - {"name", "node_name", "plan_id", "automation_enabled", "script_ui", "profile_index"}:
                    raise ValueError(f"第 {idx + 1} 项包含不支持的字段")
                name = item.get("name")
                if name is not None and (not isinstance(name, str) or len(name.strip()) > 60):
                    raise ValueError(f"第 {idx + 1} 项节点名称无效")
                node_name = item.get("node_name")
                if node_name is not None and (not isinstance(node_name, str) or len(node_name.strip()) > 60):
                    raise ValueError(f"第 {idx + 1} 项 LDP 节点名称无效")
                plan_id = item.get("plan_id")
                if plan_id is not None and (not isinstance(plan_id, str) or len(plan_id) > 128):
                    raise ValueError(f"第 {idx + 1} 项 plan_id 无效")
                if "automation_enabled" in item and type(item["automation_enabled"]) is not bool:
                    raise ValueError(f"第 {idx + 1} 项 automation_enabled 必须为布尔值")
                if "script_ui" in item and item["script_ui"] is not None:
                    sui = item["script_ui"]
                    if (not isinstance(sui, dict) or len(sui) > 500
                            or any(not isinstance(k, str) or not k or isinstance(v, (dict, list, bool)) or v is None
                                   for k, v in sui.items())):
                        raise ValueError(f"第 {idx + 1} 项 script_ui 格式无效")
            for bkey in ("auto_enroll_config_guard", "auto_register_nodes", "auto_push_script_config",
                         "save_credentials_to_vault", "auto_relogin_enabled"):
                if bkey in params and type(params[bkey]) is not bool:
                    raise ValueError(f"{bkey} 必须为布尔值")
            push_conc = params.get("push_concurrency", 4)
            if type(push_conc) is not int or not 1 <= push_conc <= 12:
                raise ValueError("push_concurrency 必须为 1–12 的整数")
            if "config_file" in params and params["config_file"] is not None:
                validate_config_filename(params["config_file"])
            seen_profile_indices: set[int] = set()
            for idx, item in enumerate(nodes_spec):
                if "profile_index" in item and item["profile_index"] is not None:
                    pidx = item["profile_index"]
                    if type(pidx) is not int or not 0 <= pidx <= 999 or pidx in seen_profile_indices:
                        raise ValueError(f"第 {idx + 1} 项 profile_index 无效或重复")
                    seen_profile_indices.add(pidx)
            save_to_vault = params.get("save_credentials_to_vault", False)
            vault_template_id = params.get("vault_template_id")
            if vault_template_id is not None:
                validate_template_id(vault_template_id)
            if params.get("auto_relogin_enabled") and (not save_to_vault
                    or not (vault_template_id or params.get("auto_login_template_id"))):
                raise ValueError("克隆后开启自动重登须保存账号密码并指定登号模板")
            if params.get("auto_login_template_id") is not None:
                validate_template_id(str(params["auto_login_template_id"]))
                if params.get("auto_register_nodes", True) is not True:
                    raise ValueError("启用克隆后自动登号必须同时开启自动登记 LDP 节点")
                login_conc = params.get("auto_login_concurrency", 1)
                if type(login_conc) is not int or not 1 <= login_conc <= 4:
                    raise ValueError("auto_login_concurrency 必须为 1–4 的整数")
            csid = params.get("auto_login_credential_session_id")
            if save_to_vault or params.get("auto_login_template_id") is not None:
                if not isinstance(csid, str) or not re.fullmatch(r"[a-f0-9]{32}", csid):
                    raise ValueError("克隆后自动登号或保存凭据须提供有效的内存凭据会话 ID")
            elif csid is not None or vault_template_id is not None:
                raise ValueError("未开启克隆后自动登号或保存凭据")
        elif self.kind == "account_login":
            if "concurrency" in params and "maintenance_concurrency" in params:
                raise ValueError("并发参数只接受 concurrency 或 maintenance_concurrency 之一")
            if "password" in params:
                raise ValueError("自动登号任务禁止在任务参数中直接传递明文密码")
            validate_template_id(str(params.get("template_id") or ""))
            csid = params.get("credential_session_id")
            saved = params.get("use_saved_credential", False)
            save_to_vault = params.get("save_credentials_to_vault", False)
            if type(saved) is not bool or type(save_to_vault) is not bool:
                raise ValueError("凭据来源和保存开关必须为布尔值")
            if "ephemeral_data" in params and type(params["ephemeral_data"]) is not bool:
                raise ValueError("ephemeral_data 必须为布尔值")
            if params.get("verification_mode", "standard") not in ("standard", "auto"):
                raise ValueError("verification_mode 必须为 standard 或 auto")
            if type(params.get("allow_remote_challenge", False)) is not bool:
                raise ValueError("allow_remote_challenge 必须为布尔值")
            if saved:
                if csid is not None or save_to_vault:
                    raise ValueError("使用已保存凭据时不能同时指定内存会话或重复保存")
            elif not isinstance(csid, str) or not re.fullmatch(r"[a-f0-9]{32}", csid):
                raise ValueError("自动登号任务必须提供有效的内存凭据会话 ID 或使用已保存凭据")
            conc = params.get("concurrency", params.get("maintenance_concurrency", 1))
            if type(conc) is not int or not 1 <= conc <= 4:
                raise ValueError("自动登号并发数必须为 1–4 的整数")
            pkg_override = params.get("game_package_override")
            if pkg_override is not None:
                if not isinstance(pkg_override, str) or not pkg_override.strip() or not _ANDROID_PACKAGE_RE.fullmatch(pkg_override.strip()):
                    raise ValueError("game_package_override 必须是合法的 Android 包名")
        elif self.kind == "vm_remove":
            if len(self.core_ids or ()) != 1:
                raise ValueError("虚拟机删除每次请求必须指定一个 Core")
            raw_ids = params.get("node_ids")
            if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 20:
                raise ValueError("单批删除虚拟机数量必须在 1–20 之间")
            if any(type(nid) is not int or nid < 0 or nid > 999 for nid in raw_ids):
                raise ValueError("虚拟机编号必须为 0–999 的整数")
            if any(nid == 0 for nid in raw_ids):
                raise ValueError("0 号基础虚拟机不可删除")
            if len(set(raw_ids)) != len(raw_ids):
                raise ValueError("待删除虚拟机编号重复")
            if "auto_unregister_nodes" in params and type(params["auto_unregister_nodes"]) is not bool:
                raise ValueError("auto_unregister_nodes 必须为布尔值")
        elif self.kind == "executor_config_push":
            if "concurrency" in params and "maintenance_concurrency" in params:
                raise ValueError("并发参数只接受 concurrency 或 maintenance_concurrency 之一")
            raw_values = params.get("values")
            if not isinstance(raw_values, dict) or not raw_values or len(raw_values) > 500:
                raise ValueError("脚本配置 values 必须为非空对象且不超过 500 项")
            if any(not isinstance(k, str) or not k or isinstance(v, (dict, list, bool)) or v is None
                   for k, v in raw_values.items()):
                raise ValueError("脚本配置键值类型无效")
            mode_val = params.get("mode", "replace")
            if mode_val not in ("replace", "merge"):
                raise ValueError("脚本配置写入模式必须为 replace 或 merge")
            merge_ids = params.get("merge_ids")
            if mode_val == "merge":
                if (not isinstance(merge_ids, list) or not merge_ids or len(merge_ids) > 500
                        or any(not isinstance(item, str) or not item for item in merge_ids)):
                    raise ValueError("局部合并模式必须指定非空 merge_ids 列表")
            elif merge_ids is not None:
                raise ValueError("全量覆盖模式不应传入 merge_ids")
            if "config_file" in params:
                validate_config_filename(params["config_file"])
            if "artifact_id" in params and params["artifact_id"] is not None:
                if not isinstance(params["artifact_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", params["artifact_id"]):
                    raise ValueError("artifact_id 无效")
            if "script_ui" in params and not isinstance(params["script_ui"], dict):
                raise ValueError("script_ui 必须为对象")
        elif self.kind == "artifact_prefetch" or self.kind in _DISTRIBUTION_OPTIONS:
            if any(not isinstance(params.get(key), str) or not re.fullmatch(pattern, params[key])
                   for key, pattern in (("artifact_id", r"[A-Za-z0-9_-]{1,128}"), ("sha256", r"[0-9a-f]{64}"))):
                raise ValueError("物料任务要求 artifact_id 与小写 SHA-256")
            if self.kind == "artifact_prefetch":
                if type(params.get("size_bytes")) is not int or params["size_bytes"] < 1:
                    raise ValueError("预拉任务要求正整数 size_bytes")
            elif any(type(params.get(key, False)) is not bool for key in _DISTRIBUTION_OPTIONS[self.kind]):
                raise ValueError("分发选项必须为布尔值")
            if params.get("confirm_enable_instance_root") and not params.get("check_or_enable_root"):
                raise ValueError("启用实例 ROOT 必须同时请求检查 ROOT")
            if params.get("auto_grant_root_dialog") and not params.get("check_or_enable_root"):
                raise ValueError("自动确认应用 ROOT 必须同时请求检查 ROOT")
        return self


class RecoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Scope = "all"


class OpsService:
    def __init__(self, store: OpsStore, registry, task_center, record_event, *,
                 commit_runtime_mode=None, register_cloned_nodes=None, unregister_removed_nodes=None):
        self.store, self.registry, self.task_center, self.record_event = store, registry, task_center, record_event
        self.artifacts = ArtifactLibrary(store)
        self.login_templates = LoginTemplateStore(store.path.parent / "login_templates")
        self.login_credentials = LoginCredentialVault()
        self.login_vault = LoginVaultStore(store.path.parent / "login_vault.enc")
        self._account_login_evidence: dict[tuple[str, int], tuple[int, frozenset[str]]] = {}
        self.admission = task_center.admission
        self.commit_runtime_mode = commit_runtime_mode
        self.register_cloned_nodes = register_cloned_nodes
        self.unregister_removed_nodes = unregister_removed_nodes
        self.proxy = None
        self._ready = {}
        self._gate_states = {}
        self._hosts = {}
        self._claimed = set()
        self._rpc_tasks = {}
        self._sent_cancel = set()
        self._recoveries = set()
        self._legacy_nodes = {}
        self._intercepts = set()
        self._snapshots = set()
        self._regular_turn = {}
        self.toolkit_probes = {}
        self._disk_snapshots = {}
        self._schedule_blocked = {}
        self._pending_post_config_logins: dict[str, dict] = {}
        self._notified_manual_items: set[tuple[str, int, int]] = set()

    def restore(self):
        self.admission.changed = asyncio.Event()
        for item in self.store.pending():
            if item["state"] != "queued":
                if item["mode"] == "node_online":
                    self._claimed.add(item["id"])
                    self.admission.restore_node_online(item["target_key"])
                elif item["mode"] == "host_exclusive":
                    self._hosts[item["core_id"]] = item["job_id"]
                    self.admission.restore_host_exclusive(item["core_id"])
        self._sync_intercepts(self.store.pending())
        self.store.prune()

    def _connection(self, core_id):
        conn = self.registry.connections.get(core_id)
        if conn is not None and self.registry.is_current_connection(conn) and not conn.capabilities.get("test_mode"):
            return conn
        return None

    def _supports(self, conn, kind):
        return conn.capabilities.get("ops_v1") is True and kind in conn.capabilities.get("ops_features", ())

    @staticmethod
    def _targets(body):
        targets = defaultdict(list)
        for core in body.core_ids or ():
            targets[core] = [core]
        for target in body.targets or ():
            key = node_key(target.core_id, target.node_id)
            if key not in targets[target.core_id]:
                targets[target.core_id].append(key)
        return dict(targets)

    def _distribution_artifact(self, kind, params):
        artifact = self.store.artifact(params["artifact_id"])
        if artifact is None:
            raise ArtifactError("artifact_not_found", "物料不存在", 404)
        if artifact["sha256"] != params["sha256"] or params.get("size_bytes", artifact["size_bytes"]) != artifact["size_bytes"]:
            raise ArtifactError("artifact_identity_mismatch", "物料摘要或长度与登记版本不一致", 409)
        if (kind == "apk_install" and artifact["kind"] != "apk" or
                kind == "executor_script_push" and artifact["kind"] not in ("xsp", "lua")):
            raise ArtifactError("artifact_kind_mismatch", "物料类型与分发任务不匹配")
        if kind == "apk_install":
            AndroidSDK.discover().require()
        return artifact

    async def inspect(self, core_id, scope=None):
        conn = self._connection(core_id)
        if conn is None or conn.capabilities.get("ops_v1") is not True:
            raise HTTPException(409, "Core is offline or does not support maintenance")
        try:
            kwargs = {"timeout": 8, "expected_connection": conn}
            if scope is None:
                result = await self.registry.request(core_id, "ops_inspect", **kwargs)
            else:
                result = await self.registry.request(core_id, "ops_inspect", {"scope": scope},
                                                     timeout=8 if scope in {"disks", "shared_system_vmdk"} else 80,
                                                     expected_connection=conn)
        except _RPC_ERRORS as error:
            raise HTTPException(503, "Core did not acknowledge maintenance inspection") from error
        if not self.registry.is_current_connection(conn):
            raise HTTPException(503, "Core connection changed during maintenance inspection")
        if scope == "probe":
            if not isinstance(result.get("features"), dict):
                raise HTTPException(409, "Core 版本不支持工具包校验")
            self.toolkit_probes[core_id] = result
            conn.capabilities["disk_tx_protocol_version"] = result.get("disk_tx_protocol_version")
        elif scope == "adblock":
            if result.get("ok") is False:
                raise HTTPException(409, result)
            if "config_applied" not in result:
                raise HTTPException(409, "Core 版本不支持去广告审计")
        elif scope == "shared_system_vmdk":
            if not isinstance(result, dict) or not all(
                    key in result for key in ("shared", "preparation_error", "runtime", "cache")):
                raise HTTPException(409, "Core 返回的共享 system.vmdk 审计结构无效")
        else:
            self.observe_gate(conn, result)
            if scope == "disks":
                if "volume" not in result or "nodes" not in result:
                    raise HTTPException(409, "Core 不支持在线磁盘扫描")
                self._disk_snapshots[core_id] = result
        return result

    @staticmethod
    def _disk_key(item):
        if item["kind"] in _DISK_KINDS:
            disk = item["params"]["_disk_targets"][item["target_key"]]
            return disk["node_id"], disk["disk_type"]
        return None

    def _disk_protocol(self, conn):
        return conn.capabilities.get("disk_tx_protocol_version")

    async def _disk_preview(self, body, plans):
        core_id = body.core_ids[0]
        kind, params = body.kind, body.params
        conflicts, warnings, affected = [], [], []
        preview = {"ok": False, "mode": KIND_MODES[kind], "split_cores": [core_id], "conflicts": conflicts,
                   "warnings": warnings, "affected_running_nodes": affected, "disks": [], "backups": []}

        def conflict(code, **detail):
            conflicts.append({"core_id": core_id, "code": code, **detail})

        conn = self._connection(core_id)
        if not any(core.id == core_id for core in self.registry.config.cores):
            conflict("unknown_core")
        elif conn is None:
            conflict("core_offline_or_unsupported")
        elif kind != "disk_audit" and not supports_disk_transactions(self._disk_protocol(conn)):
            conflict("disk_tx_protocol_unsupported", required=2, actual=self._disk_protocol(conn))
        elif not self._supports(conn, kind) and not (
            kind in {"disk_compact", "disk_backup_cleanup"} and self.toolkit_probes.get(core_id)
        ):
            conflict("core_offline_or_unsupported")
        if conflicts:
            return preview
        try:
            observed = await self.inspect(core_id, "disks")
        except HTTPException:
            conflict("inspection_unavailable")
            return preview
        running = {row["node_id"] for row in observed["running_instances"]}
        available = {(d["node_id"], d["disk_type"]): d for row in observed["nodes"] for d in row["disks"]
                     if d["disk_type"] in DISK_TYPES}
        pending = [item for item in self.store.pending() if item["core_id"] == core_id]
        if kind == "disk_backup_cleanup":
            known = {row["id"]: row for row in self.store.disks(core_id)["backups"]}
            for key in params["backup_ids"]:
                row = known.get(key)
                if not row or row["status"] != "retained" or not row["verified"]:
                    conflict("backup_not_retained", backup_id=key)
                elif not row["post_replace_boot_verified"]:
                    conflict("backup_boot_unverified", backup_id=key)
                elif row["node_id"] in running:
                    conflict("backup_target_running", backup_id=key)
                elif ((disk := available.get((row["node_id"], row["disk_type"]))) is None
                      or (disk["vm_uuid"], disk["disk_path"]) != (row["vm_uuid"], row["source_disk_path"])):
                    conflict("backup_disk_changed", backup_id=key)
                else:
                    preview["backups"].append(row)
                    plans[key] = row
        else:
            if observed["pending_recovery"]:
                conflict("recovery_required")
            selected = params.get("disks")
            if selected is None:
                selected = [d for i in params["node_ids"] for disk_type in DISK_TYPES
                            if (d := available.get((i, disk_type)))]
                for i in params["node_ids"]:
                    if not any((i, t) in available for t in DISK_TYPES):
                        conflict("unknown_disk_target", node_id=i)
            system = set()
            for disk in selected:
                node, disk_type = disk["node_id"], disk["disk_type"]
                actual = available.get((node, disk_type))
                if not actual or any(disk[k] != actual[k] for k in ("vm_uuid", "disk_path")):
                    conflict("unknown_disk_target", node_id=node, disk_type=disk_type)
                    continue
                compress = params.get("compress_system", False) and node not in system
                system.add(node)
                tx_id = str(uuid4())
                plans[tx_id] = {**actual, "tx_id": tx_id, "compress_system": compress}
                preview["disks"].append(actual)
            affected.extend({"core_id": core_id, "node_id": i, "node_key": node_key(core_id, i)} for i in sorted(running))
            if affected:
                warnings.append("running_instances_will_drain")
            if params.get("keep_backup") is False:
                warnings.append("backup_deleted_after_publish")
        addressed = {(disk["node_id"], disk["disk_type"]) for disk in plans.values()}
        for item in pending:
            if (kind in DISK_JOBS and item["mode"] != "slotless") or (
                (item["state"] == "recovery_required" or "disk_audit" not in {kind, item["kind"]})
                and self._disk_key(item) in addressed
            ):
                code = "recovery_required" if item["state"] == "recovery_required" or (
                    item["wait_reason"] == "awaiting_reconciliation") else "maintenance_overlap"
                conflict(code, job_id=item["job_id"], target_key=item["target_key"])
        preview["ok"] = not conflicts
        return preview

    async def preview(self, body: OpsRequest) -> dict:
        if body.kind == "account_login" and body.params.get("ephemeral_data"):
            if body.params.get("save_credentials_to_vault"):
                raise HTTPException(422, detail={
                    "code": "ephemeral_data_forbids_vault_save",
                    "message": "无痕验号禁止保存凭据到节点凭据库",
                })
        if body.kind in _DISK_KINDS:
            return await self._disk_preview(body, {})
        targets = self._targets(body)
        mode = KIND_MODES[body.kind]
        conflicts, affected, warnings = [], [], []
        configured = {core.id for core in self.registry.config.cores}
        pending = self.store.pending()
        artifact = (self._distribution_artifact(body.kind, body.params)
                    if body.kind == "artifact_prefetch" or body.kind in _DISTRIBUTION_OPTIONS else None)

        async def check(core_id, keys):
            if core_id not in configured:
                conflicts.append({"core_id": core_id, "code": "unknown_core"})
                return
            conn = self._connection(core_id)
            if (conn is None or not self._supports(conn, body.kind)
                    or artifact is not None and not self._supports(conn, "artifact_prefetch")):
                conflicts.append({"core_id": core_id, "code": "core_offline_or_unsupported"})
                return
            try:
                observed = await self.inspect(core_id)
            except HTTPException:
                conflicts.append({"core_id": core_id, "code": "inspection_unavailable"})
                return
            if observed["pending_recovery"] and mode != "slotless":
                conflicts.append({"core_id": core_id, "code": "recovery_required"})
            if body.kind == "apk_install" and not observed.get("apk_tools", {}).get("available"):
                conflicts.append({"core_id": core_id, "code": "apk_tools_missing", "detail": observed.get("apk_tools")})
            if body.kind in _FEATURES:
                try:
                    kit = await self.inspect(core_id, "probe")
                except HTTPException as error:
                    conflicts.append({"core_id": core_id, "code": "toolkit_unavailable", "detail": error.detail})
                    return
                feature = kit["features"][_FEATURES[body.kind]]
                if body.kind == "performance_mode_switch" and not body.params["target_enabled"]:
                    feature = kit["features"]["host_adblock"]  # rollback requires the bundle and PowerShell
                if not feature["available"]:
                    conflicts.append({"core_id": core_id, "code": "toolkit_unavailable", "detail": feature["reason"]})
            if mode == "node_online":
                existing = set(observed["node_ids"])
                for key in keys:
                    if key not in self.task_center.nodes or int(key.rsplit(":", 1)[1]) not in existing:
                        conflicts.append({"core_id": core_id, "code": "unknown_target", "target_key": key})
            for item in pending:
                if item["core_id"] != core_id or mode == "slotless" or item["mode"] == "slotless":
                    continue
                if mode == "host_exclusive" or item["target_key"] in keys or item["mode"] == "host_exclusive":
                    conflicts.append({"core_id": core_id, "code": "maintenance_overlap",
                                      "job_id": item["job_id"], "target_key": item["target_key"]})
            for row in observed["running_instances"]:
                key = node_key(core_id, row["node_id"])
                if mode == "host_exclusive" or mode == "node_online" and key in keys:
                    affected.append({"core_id": core_id, "node_id": row["node_id"], "node_key": key})
            if body.kind == "vm_clone_batch":
                tpl_id = int(body.params.get("template_node_id", 0))
                if tpl_id not in set(observed["node_ids"]):
                    conflicts.append({"core_id": core_id, "code": "unknown_template_node", "node_id": tpl_id})
                if login_tpl_id := body.params.get("auto_login_template_id"):
                    if not self._supports(conn, "account_login") or conn.capabilities.get("ops_manual_decision") is not True:
                        conflicts.append({"core_id": core_id, "code": "core_offline_or_unsupported"})
                    try:
                        self.login_templates.build_execution_bundle(str(login_tpl_id))
                    except LoginTemplateError as error:
                        conflicts.append({"core_id": core_id, "code": error.code, "detail": error.message})
                if body.params.get("save_credentials_to_vault"):
                    if self.login_vault.vault_error:
                        conflicts.append({"core_id": core_id, "code": "login_vault_unavailable"})
                    vault_template = body.params.get("vault_template_id") or login_tpl_id
                    if vault_template:
                        try:
                            template = self.login_templates.get_template(vault_template)
                            if template is None:
                                raise LoginTemplateError("template_not_found", "找不到登号模板", 404)
                            if body.params.get("auto_relogin_enabled"):
                                validate_template_for_unattended_relogin(template)
                        except LoginTemplateError as error:
                            conflicts.append({"core_id": core_id, "code": error.code, "detail": error.message})
                if login_tpl_id or body.params.get("save_credentials_to_vault"):
                    csid = str(body.params.get("auto_login_credential_session_id") or "")
                    expected_indices = [
                        int(node["profile_index"]) if type(node.get("profile_index")) is int else idx
                        for idx, node in enumerate(body.params.get("nodes") or ())
                    ]
                    if not self.login_credentials.has_any_profile(csid, expected_indices):
                        conflicts.append({"core_id": core_id, "code": "credential_session_missing_or_expired"})
            if body.kind == "account_login":
                if body.params.get("ephemeral_data"):
                    core = next(core for core in self.registry.config.cores if core.id == core_id)
                    if core.ops.launch_mode != "headless" or not core.ops.performance_mode.enabled:
                        conflicts.append({"core_id": core_id, "code": "ephemeral_data_requires_headless"})
                    for key in keys:
                        node_id = int(key.rsplit(":", 1)[1])
                        node_config = next((node for node in self.registry.config.nodes if node.key == key), None)
                        if node_config is not None and node_config.automation_enabled:
                            conflicts.append({"core_id": core_id, "node_id": node_id,
                                              "code": "ephemeral_data_forbids_formal_node"})
                            continue
                        try:
                            summary = self.login_vault.get_node_summary(core_id, node_id)
                        except LoginVaultError as error:
                            conflicts.append({"core_id": core_id, "node_id": node_id,
                                              "code": error.code})
                            continue
                        if summary and summary.get("has_credential") is True:
                            conflicts.append({"core_id": core_id, "node_id": node_id,
                                              "code": "ephemeral_data_forbids_formal_node"})
                if conn.capabilities.get("ops_manual_decision") is not True:
                    conflicts.append({"core_id": core_id, "code": "core_offline_or_unsupported"})
                try:
                    bundle = self.login_templates.build_execution_bundle(str(body.params["template_id"]))
                    if body.params.get("verification_mode", "standard") == "auto":
                        validate_template_for_auto_verification(bundle["template"])
                except LoginTemplateError as error:
                    conflicts.append({"core_id": core_id, "code": error.code, "detail": error.message})
                try:
                    missing_creds = [key for key in keys if self._account_credential(body.params, key) is None]
                    if body.params.get("save_credentials_to_vault") and self.login_vault.vault_error:
                        conflicts.append({"core_id": core_id, "code": "login_vault_unavailable"})
                except LoginVaultError as error:
                    conflicts.append({"core_id": core_id, "code": error.code})
                    missing_creds = []
                if missing_creds:
                    conflicts.append({
                        "core_id": core_id,
                        "code": self._missing_credential_code(body.params),
                        "detail": f"以下节点缺少有效凭据：{', '.join(missing_creds[:5])}",
                    })
            if body.kind == "vm_remove":
                observed_ids = set(observed["node_ids"])
                remove_ids = [int(nid) for nid in body.params.get("node_ids", ())]
                for nid in remove_ids:
                    if nid not in observed_ids:
                        conflicts.append({"core_id": core_id, "code": "unknown_remove_node", "node_id": nid})
                if body.params.get("auto_unregister_nodes", True):
                    configured_nodes = getattr(self.registry.config, "nodes", ()) or ()
                    if configured_nodes:
                        remaining_nodes = [
                            node for node in configured_nodes
                            if not (node.core_id == core_id and node.node_id in remove_ids)
                        ]
                        if not remaining_nodes:
                            conflicts.append({
                                "core_id": core_id,
                                "code": "cannot_remove_last_ldp_node",
                            })
                    notif_cfg = getattr(self.registry.config, "notifications", None)
                    policies = getattr(notif_cfg, "policies", ()) if notif_cfg is not None else ()
                    for policy in policies:
                        scope = getattr(policy, "scope", None)
                        if (scope is not None and getattr(scope, "type", None) == "node"
                                and getattr(scope, "core_id", None) == core_id
                                and getattr(scope, "node_id", None) in remove_ids):
                            conflicts.append({
                                "core_id": core_id,
                                "code": "notification_policy_references_node",
                                "node_id": scope.node_id,
                                "detail": getattr(policy, "id", ""),
                            })
            if body.kind == "proxy_bind":
                if not observed["records_status"]["ok"]:
                    conflicts.append({"core_id": core_id, "code": "records_unavailable"})
                try:
                    self.proxy.parameters(core_id, keys)
                except HTTPException as error:
                    conflicts.append({"core_id": core_id, "code": "proxy_binding_unavailable", "detail": error.detail})

        await asyncio.gather(*(check(core_id, keys) for core_id, keys in targets.items()))
        if affected:
            warnings.append("running_instances_will_drain")
        preview = {"ok": not conflicts, "split_cores": list(targets), "affected_running_nodes": affected,
                   "conflicts": conflicts, "warnings": warnings}
        if artifact is not None:
            preview.update(mode=mode, artifact=artifact, prefetch_cores=list(targets))
            if body.params.get("auto_grant_root_dialog"):
                warnings.append("root_dialog_auto_click_enabled")
            elif body.params.get("check_or_enable_root"):
                warnings.append("app_su_requires_manual_confirmation")
            if body.params.get("confirm_enable_instance_root"):
                warnings.append("instance_root_mode_may_change")
            if body.params.get("cleanup_duplicate_copies"):
                warnings.append("unselected_duplicate_scripts_may_be_deleted")
        return preview

    async def submit(self, body: OpsRequest) -> dict:
        if body.kind in _DISK_KINDS:
            return await self._submit_disk(body)
        if body.kind == "account_login" and body.params.get("ephemeral_data") and body.params.get("save_credentials_to_vault"):
            raise HTTPException(422, detail={
                "code": "ephemeral_data_forbids_vault_save",
                "message": "无痕验号禁止保存凭据到节点凭据库",
            })
        if self.login_vault.vault_error and (body.params.get("use_saved_credential") or body.params.get("save_credentials_to_vault")):
            raise LoginVaultError("login_vault_unavailable", "节点凭据库不可用", 503)
        preview = await self.preview(body)
        if not preview["ok"]:
            raise HTTPException(409, preview)
        targets = self._targets(body)
        params = body.params.copy()
        if body.kind == "proxy_bind":
            params["by_core"] = {core: self.proxy.parameters(core, keys) for core, keys in targets.items()}
        return self.enqueue(body.kind, targets, params)

    async def _submit_disk(self, body, *, cycle=None, window_end=None, now=None):
        plans = {}
        preview = await self._disk_preview(body, plans)
        if not preview["ok"]:
            raise HTTPException(409, preview)
        core = body.core_ids[0]
        params = {**body.params, "_disk_targets": plans}
        if window_end is not None:
            params["_window_end"] = window_end.isoformat()
            if not window_open(params, now):
                raise HTTPException(409, {**preview, "ok": False,
                                          "conflicts": [{"core_id": core, "code": "maintenance_window_ending"}]})
        return self.enqueue(body.kind, {core: list(plans)}, params, cycle=cycle)

    @staticmethod
    def _schedule_window(schedule, last, now):
        anchor = now.date()
        if last:
            previous = date.fromisoformat(last["schedule_cycle_key"].split(":")[1])
            anchor = max(anchor, previous + timedelta(days=schedule.interval_days))
        start = datetime.combine(anchor, time.fromisoformat(schedule.window_start), tzinfo=now.tzinfo)
        end = datetime.combine(anchor, time.fromisoformat(schedule.window_end), tzinfo=now.tzinfo)
        if now >= end:
            return start + timedelta(days=1), end + timedelta(days=1)
        return start, end

    async def run_disk_schedule(self, progress):
        while True:
            progress.advance(budget=max(30, 10 * len(self.registry.config.cores)), detail="检查磁盘维护窗")
            await self.schedule_disks(datetime.now().astimezone())
            progress.advance(wait=15, budget=5, detail="等待下次维护窗检查")
            await asyncio.sleep(15)

    async def schedule_disks(self, now):
        async def schedule_core(core):
            schedule = core.ops.disk_compact_schedule
            self._schedule_blocked.pop(core.id, None)
            if not schedule.enabled:
                return
            last = self.store.last_disk_cycle(core.id)
            start, end = self._schedule_window(schedule, last, now)
            if not start <= now < end:
                return
            if not window_open({"_window_end": end.isoformat()}, now):
                self._schedule_blocked[core.id] = "maintenance_window_ending"
                return
            if self._connection(core.id) is None:
                self._schedule_blocked[core.id] = "core_offline_or_unsupported"
                return
            nodes = schedule.target_node_ids
            if nodes is None:
                nodes = [int(key.rsplit(":", 1)[1]) for key in self.task_center.nodes
                         if key.startswith(f"{core.id}:")]
            if not nodes:
                self._schedule_blocked[core.id] = "unknown_disk_target"
                return
            body = OpsRequest(kind="disk_compact", core_ids=[core.id],
                              params={"node_ids": list(nodes), "shutdown_mode": "soft_drain",
                                      "drain_timeout_minutes": schedule.drain_timeout_minutes,
                                      **{k: getattr(schedule, k) for k in DISK_OPTIONS}})
            try:
                await self._submit_disk(body, cycle=f"{core.id}:{start.date()}:{schedule.window_start}",
                                        window_end=end, now=now)
            except (HTTPException, MaintenanceConflict) as error:
                detail = error.detail if isinstance(error, HTTPException) else str(error)
                self._schedule_blocked[core.id] = detail["conflicts"][0]["code"] if isinstance(
                    detail, dict) and detail.get("conflicts") else "maintenance_overlap"

        await asyncio.gather(*(schedule_core(core) for core in self.registry.config.cores))

    async def disks(self, core_id):
        core = next((core for core in self.registry.config.cores if core.id == core_id), None)
        if core is None:
            raise HTTPException(404, "unknown core")
        online = self._connection(core_id) is not None
        observed = self._disk_snapshots.get(core_id, {})
        scan_error = None
        if online:
            try:
                observed = await self.inspect(core_id, "disks")
            except HTTPException as error:
                log.debug("在线磁盘扫描暂不可用（{}）：{}", core_id, error.detail)
                scan_error = str(error.detail)
        stored = self.store.disks(core_id)
        nodes = [{**node, "running": node["running"] if online else None,
                  "disks": [{**d, "last_audit": stored["audits"].get((node["node_id"], node["vm_uuid"], d["disk_type"]))}
                            for d in node["disks"]]} for node in observed.get("nodes", [])]
        kpi = stored["kpi"]
        kpi["total_disk_bytes"] = sum(d["size_bytes"] for node in nodes for d in node["disks"]) if observed else None
        audits = [audit["projected_savings_bytes"] for audit in stored["audits"].values()
                  if audit["projected_savings_bytes"] is not None]
        kpi["last_projected_savings_bytes"] = sum(audits) if audits else None
        schedule = core.ops.disk_compact_schedule
        last = self.store.last_disk_cycle(core_id)
        next_window = self._schedule_window(schedule, last, datetime.now().astimezone())[0] if schedule.enabled else None
        pending = [item for item in self.store.pending() if item["core_id"] == core_id and item["kind"] in DISK_JOBS]
        active = next((item for item in pending if item["state"] != "queued"), pending[0] if pending else None)
        blocked = ((active["wait_reason"] or (active["error_code"] if active["state"] == "recovery_required" else None))
                   if active is not None else self._schedule_blocked.get(core_id))
        conn = self._connection(core_id)
        return {"core_id": core_id, "online": online, "scan_error": scan_error,
                "toolkit_disk_tx_protocol_version": (self._disk_protocol(conn) if conn else
                                                     observed.get("disk_tx_protocol_version")),
                "volume": observed.get("volume", dict(free_bytes=None, total_bytes=None, fs_type=None)),
                "kpi": kpi, "schedule": asdict(schedule), "nodes": nodes, "backups": stored["backups"],
                "schedule_state": {"next_window": next_window.isoformat() if next_window else None,
                                   "last_cycle_key": last["schedule_cycle_key"] if last else None,
                                   "blocked_reason": blocked, "active_job_id": active["job_id"] if active else None}}

    def enqueue(self, kind, targets, params, *, cycle=None):
        self.task_center.check_maintenance_admission()
        mode = KIND_MODES[kind]
        if kind == "performance_mode_switch" and params.get("target_enabled") is False:
            for core_id in targets:
                core = next((row for row in self.registry.config.cores if row.id == core_id), None)
                if (core is not None and core.ops.launch_mode == "headless"
                        and params.get("target_launch_mode") not in {"standard", "hidden"}):
                    raise HTTPException(422, "关闭 headless 性能模式必须同时切换为 standard 或 hidden")
        if kind == "artifact_prefetch" or kind in _DISTRIBUTION_OPTIONS:
            artifact = self._distribution_artifact(kind, params)
            if kind in _DISTRIBUTION_OPTIONS:
                params = {**params, **{key: artifact[key] for key in ("filename", "size_bytes", "metadata")}}
                params.pop("_prefetch_job_id", None)
                params.update({key: params.get(key, False) for key in _DISTRIBUTION_OPTIONS[kind]})
        elif kind == "vm_clone_batch":
            params = {
                **params,
                "template_node_id": int(params.get("template_node_id", 0)),
                "auto_enroll_config_guard": bool(params.get("auto_enroll_config_guard", True)),
                "auto_register_nodes": bool(params.get("auto_register_nodes", True)),
                "auto_push_script_config": bool(params.get("auto_push_script_config", True)),
                "push_concurrency": int(params.get("push_concurrency", 4)),
                "nodes": [
                    {
                        "name": str(item.get("name") or f"节点 {idx + 1}").strip()[:60],
                        "plan_id": item.get("plan_id") or None,
                        "automation_enabled": bool(item.get("automation_enabled", False)),
                        "profile_index": int(item["profile_index"]) if type(item.get("profile_index")) is int else idx,
                        **({"script_ui": {str(k): str(v) for k, v in item["script_ui"].items()}}
                           if isinstance(item.get("script_ui"), dict) and item["script_ui"] else {}),
                    }
                    for idx, item in enumerate(params["nodes"])
                ],
            }
        elif kind == "vm_remove":
            params = {
                "node_ids": [int(nid) for nid in params["node_ids"]],
                "auto_unregister_nodes": bool(params.get("auto_unregister_nodes", True)),
            }
        elif kind == "account_login":
            try:
                bundle = self.login_templates.build_execution_bundle(str(params["template_id"]))
            except LoginTemplateError as error:
                raise HTTPException(error.status_code, error.message) from error
            tpl = bundle["template"]
            csid = params.get("credential_session_id")
            all_keys = [key for key_list in targets.values() for key in key_list]
            hints = {}
            for key in all_keys:
                hint = self._account_credential(params, key)
                if hint is None:
                    raise HTTPException(409, {"code": self._missing_credential_code(params), "message": "登号凭据不存在或已过期"})
                hints[key] = hint
            params = {
                "template_id": tpl["id"],
                "template_name": tpl["name"],
                **({"credential_session_id": csid} if csid else {"use_saved_credential": True}),
                **({"save_credentials_to_vault": True} if params.get("save_credentials_to_vault") else {}),
                "concurrency": int(params.get("concurrency", params.get("maintenance_concurrency", 1))),
                "verification_mode": params.get("verification_mode", "standard"),
                "allow_remote_challenge": params.get("allow_remote_challenge", False),
                "ephemeral_data": bool(params.get("ephemeral_data", False)),
                "username_hints": hints,
                **({"game_package_override": str(params["game_package_override"]).strip()}
                   if params.get("game_package_override") else {}),
            }
        elif kind == "executor_config_push":
            try:
                schema = resolve_script_ui_schema(self.artifacts, artifact_id=params.get("artifact_id"))
                config_file = validate_config_filename(params.get("config_file") or schema["config_file"])
            except ScriptConfigError as error:
                raise HTTPException(error.status_code, error.message) from error
            requested_digests = (params.get("ui_sha256"), params.get("script_ui", {}).get("ui_sha256"))
            if any(digest is not None and digest != schema["ui_sha256"] for digest in requested_digests):
                raise HTTPException(409, "脚本配置界面校验值（ui_sha256）与所选物料不一致，请重新加载配置后提交")
            minimal_controls = [
                {
                    "id": item["id"],
                    "type": item["type"],
                    "options": item["options"],
                    "default_value": item["default_value"],
                }
                for item in schema["controls"]
            ]
            configured_packages = {core.id: core.ops.boot_flow.executor_package for core in self.registry.config.cores
                                   if core.id in targets}
            packages = {core_id: {"executor_package": (configured_packages.get(core_id) or "").strip() or "com.xxexecutor.app"}
                        for core_id in targets}
            params = {
                **{key: value for key, value in params.items() if key not in {"script_ui", "by_core", "executor_package"}},
                "config_file": config_file,
                "mode": params.get("mode", "replace"),
                "ui_sha256": schema["ui_sha256"],
                "controls": minimal_controls,
                **(next(iter(packages.values())) if len(packages) == 1 else {"by_core": packages}),
                "values": {str(k): str(v) for k, v in params["values"].items()},
            }
        if mode != "slotless" or kind == "disk_backup_cleanup":
            for other in self.store.pending():
                keys = targets.get(other["core_id"])
                if keys is None:
                    continue
                disk_overlap = kind in _DISK_KINDS and (
                    other["state"] == "recovery_required" or "disk_audit" not in {kind, other["kind"]}
                ) and self._disk_key(other) in {
                    (d["node_id"], d["disk_type"]) for d in params["_disk_targets"].values()}
                if disk_overlap or (mode != "slotless" and other["mode"] != "slotless" and (
                        mode == "host_exclusive" or other["mode"] == "host_exclusive" or other["target_key"] in keys)):
                    raise HTTPException(409, "maintenance target overlaps an active job")
        credentials_to_save = []
        if kind == "account_login" and params.get("save_credentials_to_vault"):
            if self.login_vault.vault_error:
                raise LoginVaultError("login_vault_unavailable", "节点凭据库不可用", 503)
            for key in all_keys:
                target = NodeKey.parse(key)
                credential = self.login_credentials.get_for_dispatch(csid, key)
                if credential is None:
                    raise HTTPException(409, "内存登录凭据已过期")
                credentials_to_save.append((target, normalize_vault_credential(**credential)))
            if any((self.login_vault.get_node_summary(target.core_id, target.node_id) or {}).get("auto_relogin_enabled")
                   for target, _ in credentials_to_save):
                try:
                    validate_template_for_unattended_relogin(tpl)
                except LoginTemplateError as error:
                    raise HTTPException(error.status_code, error.message) from error
        try:
            result = self.store.create(kind, mode, targets, params,
                                       source="schedule" if cycle else "manual", schedule_cycle_key=cycle)
        except sqlite3.IntegrityError:
            last = self.store.last_disk_cycle(next(iter(targets))) if cycle else None
            if last and last["schedule_cycle_key"] == cycle:
                return {"batch_group_id": last["batch_group_id"], "jobs": [last]}
            raise
        try:
            for target, credential in credentials_to_save:
                self.login_vault.upsert_node(target.core_id, target.node_id, **credential, login_template_id=tpl["id"])
        except LoginVaultError:
            for created_job in result["jobs"]:
                self.store.request_cancel(created_job["id"])
            self.admission.changed.set()
            raise
        for target, _ in credentials_to_save:
            self._clear_relogin_backoff(target.core_id, target.node_id)
        self._sync_intercepts(self.store.pending())
        self.admission.changed.set()
        if kind == "account_login":
            if isinstance(csid, str):
                self.login_credentials.extend_ttl(csid, int(tpl.get("manual_timeout_seconds") or 900) + 1800)
                for created_job in result.get("jobs", []):
                    self.login_credentials.bind_job(csid, created_job["id"])
        return result

    @staticmethod
    def _missing_credential_code(params: dict) -> str:
        return "saved_credential_missing" if params.get("use_saved_credential") else "credential_session_missing_or_expired"

    def _account_credential(self, params: dict, key: str, *, dispatch: bool = False):
        target = NodeKey.parse(key)
        if params.get("use_saved_credential") and dispatch:
            return self.login_vault.get_plaintext_for_internal(target.core_id, target.node_id)
        summary = None if self.login_vault.vault_error and not params.get("use_saved_credential") else (
            self.login_vault.get_node_summary(target.core_id, target.node_id)
        )
        if params.get("use_saved_credential"):
            return summary["username_hint"] if summary and summary["has_credential"] else None
        credential = self.login_credentials.get_for_dispatch(params["credential_session_id"], key)
        if credential is None:
            return None
        if dispatch:
            return credential, summary["credential_version"] if summary else 0
        return mask_username(credential["username"])

    def _clear_relogin_backoff(self, core_id: str, node_id: int) -> None:
        if clear := getattr(self.task_center, "clear_boot_relogin_backoff", None):
            clear(core_id, node_id)
            self.task_center.request_replan("login vault changed")

    def get(self, job_id):
        result = self.store.get(job_id)
        if result is None:
            raise HTTPException(404, "unknown maintenance job")
        return result

    def cancel(self, job_id):
        self.get(job_id)
        if not self.store.request_cancel(job_id):
            raise HTTPException(409, "maintenance job has ended")
        self.admission.changed.set()
        return self.get(job_id)

    async def retry(self, job_id):
        job = self.get(job_id)
        keys = [item["target_key"] for item in job["items"] if item["state"] in {"failed", "cancelled"}]
        if not keys:
            raise HTTPException(409, "maintenance job has no retryable items")
        params = job["params"].copy()
        if job["kind"] in _DISK_KINDS:
            targets = params["_disk_targets"]
            keys = [key for key in keys if not any(i["target_key"] == key and (i["result"] or {}).get("backups_created")
                                                   for i in job["items"])]
            if not keys:
                raise HTTPException(409, "磁盘已发布，没有可重试的磁盘项")
            if job["kind"] == "disk_backup_cleanup":
                params = {"backup_ids": keys}
            else:
                params = {k: v for k, v in params.items() if not k.startswith("_") and k != "node_ids"}
                params["disks"] = [{k: targets[key][k] for k in ("node_id", "vm_uuid", "disk_type", "disk_path")}
                                   for key in keys]
            return await self._submit_disk(OpsRequest(kind=job["kind"], core_ids=[job["core_id"]], params=params))
        if job["kind"] == "proxy_bind":
            params["by_core"] = {job["core_id"]: self.proxy.parameters(job["core_id"], keys)}
        if job["kind"] == "vm_remove":
            already_removed = {
                int(row["node_id"])
                for item in job["items"]
                for row in ((item.get("result") or {}).get("removed") or [])
                if isinstance(row, dict) and type(row.get("node_id")) is int
            }
            remaining_ids = [int(nid) for nid in params.get("node_ids", ()) if int(nid) not in already_removed]
            if not remaining_ids:
                raise HTTPException(409, "所有目标虚拟机均已删除，无需重试")
            return await self.submit(OpsRequest(
                kind="vm_remove",
                core_ids=[job["core_id"]],
                params={
                    "node_ids": remaining_ids,
                    "auto_unregister_nodes": bool(params.get("auto_unregister_nodes", True)),
                },
            ))
        if job["kind"] == "account_login":
            retry_params = {k: v for k, v in params.items() if k in _BUSINESS_PARAMS["account_login"]}
            return await self.submit(OpsRequest(
                kind="account_login",
                targets=[OpsTarget(core_id=job["core_id"], node_id=int(k.rsplit(":", 1)[1])) for k in keys],
                params=retry_params,
            ))
        if job["kind"] == "vm_clone_batch":
            already_created = {
                int(row["profile_index"])
                for item in job["items"]
                for row in ((item.get("result") or {}).get("created") or [])
                if isinstance(row, dict) and type(row.get("profile_index")) is int
            }
            remaining_nodes = [
                dict(node)
                for idx, node in enumerate(params.get("nodes") or ())
                if (int(node["profile_index"]) if type(node.get("profile_index")) is int else idx) not in already_created
            ]
            if not remaining_nodes:
                raise HTTPException(409, "所有目标虚拟机均已克隆完成，无需重试")
            retry_params = {k: v for k, v in params.items() if k in _BUSINESS_PARAMS["vm_clone_batch"]}
            retry_params["nodes"] = remaining_nodes
            return await self.submit(OpsRequest(
                kind="vm_clone_batch",
                core_ids=[job["core_id"]],
                params=retry_params,
            ))
        return self.enqueue(job["kind"], {job["core_id"]: keys}, params)

    def summary(self):
        level = self.admission.snapshot()
        counts = self.store.counts()
        pending = self.store.pending()
        cores = {}
        for core in self.registry.config.cores:
            conn = self._connection(core.id)
            k = next((self._maintenance_concurrency(item) for item in pending
                      if item["core_id"] == core.id and item["mode"] == "node_online"), level["maintenance_concurrency"])
            b, c, m = level["regular_occupied"], level["capacity"], level["maintenance_occupied"]
            gate = self._gate_states.get(core.id, "idle")
            cores[core.id] = {"online": conn is not None, "B": b, "C": c, "M": m, "K": k,
                              "extra_slot_active": b + m > c, "launch_gate": gate,
                              "sample_trusted": level["sample_trusted"],
                              "total_capacity": level.get("total_capacity", c),
                              "maintenance_reserved_slots": level.get("maintenance_reserved_slots", 0)}
        return {**counts, "cores": cores}

    def recent(self, hours, core_ids):
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="microseconds")
        return self.store.recent(since, core_ids)

    def observe_gate(self, conn, payload):
        if not self.registry.is_current_connection(conn) or not self._supports_event(conn):
            return
        gate = payload.get("launch_gate")
        probe = payload.get("toolkit_probe")
        if isinstance(probe, dict) and isinstance(probe.get("features"), dict):
            self.toolkit_probes[conn.core_id] = probe
            conn.capabilities["disk_tx_protocol_version"] = probe.get("disk_tx_protocol_version")
        elif "disk_tx_protocol_version" in payload:
            conn.capabilities["disk_tx_protocol_version"] = payload["disk_tx_protocol_version"]
        reports = payload.get("disk_boot_reports")
        if isinstance(reports, list) and reports:
            self.store.verify_disk_boots(conn.core_id, reports)
        if isinstance(gate, str) and gate in _GATES:
            previous = self._gate_states.get(conn.core_id)
            self._gate_states[conn.core_id] = gate
            # Draining/holding are enforced locally. Backend must let regular demand reach the gate
            # between groups so the Core can actually give that demand its turn.
            self.admission.set_launch_gate(conn.core_id, allows_regular=gate != "conflict")
            if gate == "idle" and previous != "idle":
                if previous == "holding_maintenance":
                    self._give_regular_turn(conn.core_id)
                    self._sync_intercepts(self.store.pending())
                self.task_center.request_replan("maintenance launch gate released")
        if type(payload.get("legacy_node_id")) is int and payload.get("legacy_binding_recovery"):
            key = node_key(conn.core_id, payload["legacy_node_id"])
            if not self.admission.is_node_owned(key):
                self._legacy_nodes[conn.core_id] = key
                self.admission.restore_node_online(key)

    async def reconcile(self, conn):
        if not self._supports_event(conn) or conn.generation in self._snapshots:
            return
        self._snapshots.add(conn.generation)
        try:
            result = await self.registry.request(conn.core_id, "ops_snapshot", timeout=10, expected_connection=conn)
            if not self.registry.is_current_connection(conn):
                return
            self.observe_gate(conn, result)
            seen = set()
            for event in result["items"]:
                if await self.receive_event(conn, event):
                    seen.add(event["item_id"])
            if not self.registry.is_current_connection(conn):
                return
            self.store.waiting_many([
                item["id"] for item in self.store.pending()
                if item["core_id"] == conn.core_id and item["state"] == "running"
                and item["id"] not in seen and item["wait_reason"] != "awaiting_reconciliation"
            ], "awaiting_reconciliation")
            self._ready[conn.core_id] = conn
            self.admission.changed.set()
            return seen
        except _RPC_ERRORS as error:
            log.warning("maintenance snapshot failed for {}: {}", conn.core_id, type(error).__name__)
        finally:
            self._snapshots.remove(conn.generation)

    def disconnected(self, conn):
        if self._ready.get(conn.core_id) is conn:
            del self._ready[conn.core_id]
        self._sent_cancel = {(generation, item) for generation, item in self._sent_cancel
                             if generation != conn.generation}
        self.admission.changed.set()

    async def receive_event(self, conn, event):
        if (not self.registry.is_current_connection(conn) or not self._supports_event(conn)
                or not self.store.valid_event(event)):
            return False
        if event["state"] == "succeeded":
            pending_job = self.store.get(event["job_id"])
            if pending_job and pending_job["kind"] == "performance_mode_switch" and pending_job["core_id"] == conn.core_id:
                item = next((i for i in pending_job["items"] if i["id"] == event.get("item_id")), None)
                if (item and (item["state"] == "running" or item["error_code"] == "runtime_config_unconfirmed")
                        and item["attempt"] == event["attempt"] and item["last_seq"] < event["seq"]):
                    try:
                        params = pending_job["params"]
                        target = parse_performance_mode({**params["options"], "enabled": params["target_enabled"]})
                        detail = event.get("result")
                        expected = "vulkan" if target.enabled else "stock"
                        if (not isinstance(detail, dict) or detail.get("ok") is not True
                                or detail.get("verified_runtime_mode") != expected
                                or detail.get("performance_mode") != asdict(target) or self.commit_runtime_mode is None):
                            raise ValueError("Core 未确认性能模式与请求一致")
                        launch_mode = pending_job["params"].get("target_launch_mode")
                        if launch_mode is None:
                            await self.commit_runtime_mode(conn.core_id, target)
                        else:
                            await self.commit_runtime_mode(conn.core_id, target, launch_mode)
                    except (OSError, ValueError, RuntimeError, HTTPException, sqlite3.Error) as error:
                        log.error("性能模式已切换，但确认配置失败（{}）：{}", conn.core_id, type(error).__name__)
                        self.store.mark_runtime_config_unconfirmed(conn.core_id, event)
                        return True
        ack, changed = self.store.merge(conn.core_id, event)
        if not ack:
            return False
        job = self.get(event["job_id"])
        item = next(item for item in job["items"] if item["id"] == event["item_id"])
        if (self.proxy is not None and job["kind"] == "proxy_bind" and item["result"] is not None
                and self.store.latest_binding_result(item["target_key"]) == item["id"]):
            self.proxy.record_result(job, item)
        if changed and job["kind"] == "vm_clone_batch" and item["state"] in TERMINAL:
            await self._finalize_vm_clone_batch(conn.core_id, job, item)
        if changed and job["kind"] == "vm_remove" and item["state"] in TERMINAL:
            await self._finalize_vm_remove(conn.core_id, job, item)
        if changed and job["kind"] == "executor_config_push" and job.get("finished_at"):
            await self._maybe_enqueue_post_config_login(job["id"])
        if job["kind"] == "account_login":
            if item["state"] == "running" and item.get("phase") == "waiting_manual":
                marker = (item["id"], item["attempt"], item["last_seq"])
                if marker not in self._notified_manual_items:
                    self._notified_manual_items.add(marker)
                    detail = item.get("result") if isinstance(item.get("result"), dict) else {}
                    prompt = str(detail.get("manual_prompt") or "自动登号需要人工通过直播窗接管处理")
                    self.record_event(
                        category="ops",
                        action="account_login_waiting_manual",
                        core_id=conn.core_id,
                        severity="warning",
                        message=f"节点 {item['target_key']} 自动登号等待人工接管：{prompt}",
                        payload={
                            "job_id": job["id"],
                            "item_id": item["id"],
                            "target_key": item["target_key"],
                            "template_id": detail.get("template_id"),
                            "step_name": detail.get("step_name"),
                            "matched_guard": detail.get("matched_guard"),
                        },
                    )
            elif item["state"] in TERMINAL:
                evidence = self._account_login_evidence.pop((item["id"], item["attempt"]), None)
                detail = item.get("result") or {}
                if (changed and item["state"] == "succeeded" and detail.get("ok") is True
                        and evidence is not None and not self.login_vault.vault_error
                        and (detail.get("marked_manual_success") is True or any(
                            step.get("status") == "done" and step.get("step_id") in evidence[1]
                            for step in detail.get("completed_steps", ()) if isinstance(step, dict)))):
                    target = NodeKey.parse(item["target_key"])
                    try:
                        if self.login_vault.record_manual_login_succeeded(
                            target.core_id, target.node_id, expected_credential_version=evidence[0],
                        ):
                            self._clear_relogin_backoff(target.core_id, target.node_id)
                    except LoginVaultError as error:
                        self._record_vault_job_error(conn.core_id, target.node_id, job["id"], error)
                csid = (job.get("params") or {}).get("credential_session_id")
                if isinstance(csid, str) and csid:
                    self.login_credentials.consume_target(csid, item["target_key"])
        if changed or item["id"] in self._claimed and item["state"] in TERMINAL:
            self._after_item(job, item, audit=changed)
        try:
            async with asyncio.timeout(5), conn.send_lock:
                if self.registry.is_current_connection(conn):
                    await conn.websocket.send_json({"type": "core.ops.event.ack", "payload": {
                        key: event[key] for key in ("item_id", "attempt", "seq")}})
        except _RPC_ERRORS as error:
            log.warning("maintenance event ACK failed for {}: {}", conn.core_id, type(error).__name__)
        if changed and job["finished_at"]:
            self.store.prune()
        return True

    async def _finalize_vm_clone_batch(self, core_id: str, job: dict, item: dict) -> None:
        result = item.get("result")
        if not isinstance(result, dict):
            return
        created = result.get("created")
        if not isinstance(created, list) or not created:
            return
        params = job.get("params") or {}
        session_id = params.get("auto_login_credential_session_id")
        for row in created:
            node_id = row.get("node_id")
            if type(node_id) is not int:
                continue
            profile_index = row.get("profile_index")
            credential = None
            if params.get("save_credentials_to_vault") and type(profile_index) is int:
                credential = self.login_credentials.get_for_profile(session_id, profile_index)
                if credential is None:
                    self.record_event(
                        category="ops",
                        action="vm_clone_vault_credential_missing",
                        core_id=core_id,
                        node_id=node_id,
                        severity="warning",
                        message=f"克隆新节点 {core_id}:{node_id} 时临时凭据会话已过期或缺失，未保存到加密凭据库，请在节点详情手动录入",
                        payload={"job_id": job["id"], "node_id": node_id, "profile_index": profile_index},
                    )
            try:
                self.login_vault.delete_node(core_id, node_id)
                if credential is not None:
                    self.login_vault.upsert_node(
                        core_id, node_id, **credential,
                        login_template_id=params.get("vault_template_id") or params.get("auto_login_template_id"),
                        auto_relogin_enabled=params.get("auto_relogin_enabled", False),
                    )
                self._clear_relogin_backoff(core_id, node_id)
            except LoginVaultError as error:
                self._record_vault_job_error(core_id, node_id, job["id"], error)
        registered_ids: list[int] = []
        if params.get("auto_register_nodes", True) and self.register_cloned_nodes is not None:
            try:
                registered_ids = await self.register_cloned_nodes(core_id, created)
            except Exception as error:
                log.error("克隆后自动登记 LDP 节点失败（{}）：{}", core_id, error)
                self.record_event(
                    category="ops",
                    action="vm_clone_register_failed",
                    core_id=core_id,
                    severity="warning",
                    message=f"克隆成功但登记节点失败：{error}",
                    payload={"job_id": job["id"], "created": [row.get("node_id") for row in created]},
                )
        queued_push_jobs: list[str] = []
        config_push_required_keys: set[str] = set()
        config_push_enqueue_failed_keys: set[str] = set()
        if params.get("auto_push_script_config", True):
            nodes_spec = params.get("nodes") or []
            nodes_by_profile_idx = {
                (int(node["profile_index"]) if type(node.get("profile_index")) is int else idx): node
                for idx, node in enumerate(nodes_spec)
                if isinstance(node, dict)
            }
            grouped: dict[str, tuple[dict[str, str], list[str]]] = {}
            for row in created:
                idx = row.get("profile_index")
                node_id = row.get("node_id")
                spec_entry = nodes_by_profile_idx.get(idx) if type(idx) is int else None
                if type(node_id) is not int or spec_entry is None:
                    continue
                sui = spec_entry.get("script_ui")
                if not isinstance(sui, dict) or not sui:
                    continue
                tkey = node_key(core_id, node_id)
                config_push_required_keys.add(tkey)
                sig = json.dumps(sui, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                bucket = grouped.setdefault(sig, (sui, []))
                bucket[1].append(tkey)
            push_conc = int(params.get("push_concurrency", 4))
            for sui, target_keys in grouped.values():
                try:
                    enqueued = self.enqueue(
                        "executor_config_push",
                        {core_id: target_keys},
                        {
                            "values": {key: value for key, value in sui.items() if key != "ui_sha256"},
                            "mode": "replace",
                            **({"config_file": params["config_file"]} if params.get("config_file") else {}),
                            **({"artifact_id": params["artifact_id"]} if params.get("artifact_id") else {}),
                            **({"ui_sha256": params["ui_sha256"]} if "ui_sha256" in params else {}),
                            **({"script_ui": {"ui_sha256": sui["ui_sha256"]}} if "ui_sha256" in sui else {}),
                            "concurrency": min(push_conc, len(target_keys)),
                        },
                    )
                    for pushed in enqueued.get("jobs", []):
                        if isinstance(pushed, dict) and pushed.get("id"):
                            queued_push_jobs.append(str(pushed["id"]))
                except Exception as error:
                    log.warning("克隆后自动入队脚本配置推送失败（{}）：{}", core_id, error)
                    config_push_enqueue_failed_keys.update(target_keys)
        queued_login_jobs: list[str] = []
        login_tpl_id = params.get("auto_login_template_id")
        login_csid = params.get("auto_login_credential_session_id")
        if isinstance(login_tpl_id, str) and login_tpl_id and isinstance(login_csid, str) and login_csid:
            registered_key_set = {node_key(core_id, int(nid)) for nid in registered_ids}
            rebound_keys = self.login_credentials.rebind_cloned_targets(login_csid, core_id, created)
            eligible_keys: list[str] = []
            for k in rebound_keys:
                if k not in registered_key_set or k in config_push_enqueue_failed_keys:
                    self.login_credentials.consume_target(login_csid, k)
                else:
                    eligible_keys.append(k)
            if eligible_keys:
                login_conc = max(1, min(4, int(params.get("auto_login_concurrency", 1))))
                wait_for_config = [k for k in eligible_keys if k in config_push_required_keys]
                direct_keys = [k for k in eligible_keys if k not in config_push_required_keys]
                if queued_push_jobs and wait_for_config:
                    # Wait for config push jobs to finish to avoid node_online maintenance overlap
                    # and only proceed for nodes whose config push actually succeeded.
                    plan = {
                        "core_id": core_id,
                        "target_keys": eligible_keys,
                        "config_required_keys": set(wait_for_config),
                        "config_succeeded_keys": set(),
                        "template_id": login_tpl_id,
                        "credential_session_id": login_csid,
                        "concurrency": min(login_conc, len(eligible_keys)),
                        "remaining_config_jobs": set(queued_push_jobs),
                    }
                    for push_job_id in queued_push_jobs:
                        self._pending_post_config_logins[push_job_id] = plan
                elif direct_keys:
                    try:
                        enqueued_login = self.enqueue(
                            "account_login",
                            {core_id: direct_keys},
                            {
                                "template_id": login_tpl_id,
                                "credential_session_id": login_csid,
                                "concurrency": min(login_conc, len(direct_keys)),
                            },
                        )
                        for login_job in enqueued_login.get("jobs", []):
                            if isinstance(login_job, dict) and login_job.get("id"):
                                queued_login_jobs.append(str(login_job["id"]))
                    except Exception as error:
                        log.warning("克隆后自动入队登号任务失败（{}）：{}", core_id, error)
                        for k in direct_keys:
                            self.login_credentials.consume_target(login_csid, k)
        self.record_event(
            category="ops",
            action="vm_clone_provisioned",
            core_id=core_id,
            message=(
                f"从模板机克隆 {len(created)} 台实例，自动登记 {len(registered_ids)} 台，"
                f"自动入队配置推送 {len(queued_push_jobs)} 批"
                + (f"，自动入队登号 {len(queued_login_jobs)} 批" if queued_login_jobs else "")
            ),
            payload={
                "job_id": job["id"],
                "created_node_ids": [row.get("node_id") for row in created],
                "registered_node_ids": registered_ids,
                "config_push_job_ids": queued_push_jobs,
                "login_job_ids": queued_login_jobs,
            },
        )

    async def _maybe_enqueue_post_config_login(self, config_job_id: str) -> None:
        plan = self._pending_post_config_logins.pop(config_job_id, None)
        if plan is None:
            return
        cfg_job = self.store.get(config_job_id)
        if cfg_job is not None:
            for item in cfg_job.get("items") or ():
                if item.get("state") == "succeeded":
                    plan["config_succeeded_keys"].add(item["target_key"])
        remaining: set[str] = plan["remaining_config_jobs"]
        remaining.discard(config_job_id)
        if remaining:
            return
        core_id = plan["core_id"]
        csid = plan["credential_session_id"]
        required_cfg: set[str] = plan.get("config_required_keys") or set()
        succeeded_cfg: set[str] = plan.get("config_succeeded_keys") or set()
        target_keys: list[str] = []
        skipped_keys: list[str] = []
        for k in plan["target_keys"]:
            if k in required_cfg and k not in succeeded_cfg:
                skipped_keys.append(k)
                self.login_credentials.consume_target(csid, k)
            elif self.login_credentials.has_target(csid, k):
                target_keys.append(k)
        if skipped_keys:
            self.record_event(
                category="ops",
                action="vm_clone_login_skipped_config_failed",
                core_id=core_id,
                severity="warning",
                message=f"部分节点脚本配置写入未成功，已跳过其自动登号并清理内存凭据（{len(skipped_keys)} 台）",
                payload={"skipped_target_keys": skipped_keys, "template_id": plan["template_id"]},
            )
        if not target_keys:
            return
        try:
            enqueued = self.enqueue(
                "account_login",
                {core_id: target_keys},
                {
                    "template_id": plan["template_id"],
                    "credential_session_id": csid,
                    "concurrency": min(int(plan["concurrency"]), len(target_keys)),
                },
            )
            login_ids = [str(j["id"]) for j in enqueued.get("jobs", []) if isinstance(j, dict) and j.get("id")]
            self.record_event(
                category="ops",
                action="vm_clone_login_enqueued",
                core_id=core_id,
                message=f"脚本配置写入完成，已自动入队 {len(target_keys)} 台节点的自动登号任务",
                payload={"login_job_ids": login_ids, "target_keys": target_keys, "template_id": plan["template_id"]},
            )
        except Exception as error:
            log.warning("配置推送完成后自动续接登号任务失败（{}）：{}", core_id, error)
            for k in target_keys:
                self.login_credentials.consume_target(csid, k)

    def has_waiting_manual_login(self, core_id: str, node_id: int) -> bool:
        target = node_key(core_id, node_id)
        for item in self.store.pending():
            if (
                item["core_id"] == core_id
                and item["kind"] == "account_login"
                and item["target_key"] == target
                and item["state"] == "running"
                and item.get("phase") == "waiting_manual"
            ):
                return True
        return False

    def has_active_account_login(self, core_id: str, node_id: int) -> bool:
        target = node_key(core_id, node_id)
        for item in self.store.pending():
            if (
                item["core_id"] == core_id
                and item["kind"] == "account_login"
                and item["target_key"] == target
                and item["state"] == "running"
            ):
                return True
        return False

    def active_node_ops_map(self) -> dict[str, dict[str, Any]]:
        active: dict[str, dict[str, Any]] = {}
        priority = {"running": 3, "recovery_required": 2, "queued": 1}
        for item in self.store.pending():
            state = item["state"]
            target_key = item["target_key"]
            if state not in priority or not isinstance(target_key, str) or ":" not in target_key:
                continue
            existing = active.get(target_key)
            if existing is not None and priority.get(existing["state"], 0) >= priority[state]:
                continue
            phase = str(item.get("phase") or state)
            active[target_key] = {
                "job_id": str(item["job_id"]),
                "item_id": str(item["id"]),
                "kind": str(item["kind"]),
                "state": str(state),
                "phase": phase,
                "wait_reason": item.get("wait_reason"),
                "live_preview_available": bool(
                    item["kind"] == "account_login"
                    and state == "running"
                    and phase not in {"queued", "awaiting_slot"}
                ),
            }
        return active

    async def send_manual_decision(self, job_id: str, item_id: str, action: str) -> dict:
        if action not in {"resume", "mark_succeeded", "cancel"}:
            raise HTTPException(422, "无效的人工接管指令")
        job = self.get(job_id)
        if job["kind"] != "account_login":
            raise HTTPException(409, "仅自动登号任务支持人工接管指令")
        item = next((i for i in job["items"] if i["id"] == item_id), None)
        if item is None:
            raise HTTPException(404, "找不到对应的任务项")
        if item["state"] != "running" or item.get("phase") != "waiting_manual":
            raise HTTPException(409, "当前任务项未处于等待人工接管状态")
        conn = self._connection(job["core_id"])
        if conn is None or conn.capabilities.get("ops_manual_decision") is not True:
            raise HTTPException(503, "Core 未在线或不支持人工接管指令")
        try:
            result = await self.registry.request(
                job["core_id"],
                "ops_manual_decision",
                {"job_id": job_id, "item_id": item_id, "action": action},
                timeout=10,
                expected_connection=conn,
            )
        except _RPC_ERRORS as error:
            raise HTTPException(503, f"下发人工接管指令失败：{error}") from error
        if not isinstance(result, dict) or result.get("accepted") is not True:
            raise HTTPException(409, (result.get("error") if isinstance(result, dict) else None) or "Core 拒绝了人工接管指令")
        self.record_event(
            category="ops",
            action="account_login_manual_decision",
            core_id=job["core_id"],
            message=f"人工接管指令已下发（{item['target_key']} → {action}）",
            payload={"job_id": job_id, "item_id": item_id, "target_key": item["target_key"], "action": action},
        )
        return {"ok": True, "job_id": job_id, "item_id": item_id, "action": action}

    async def send_challenge_input(self, job_id: str, item_id: str, challenge_id: str, code: str) -> dict:
        job = self.get(job_id)
        if job["kind"] != "account_login":
            raise HTTPException(409, "仅自动登号任务支持远程挑战输入")
        item = next((entry for entry in job["items"] if entry["id"] == item_id), None)
        if item is None:
            raise HTTPException(404, "找不到对应的任务项")
        if item["state"] != "running" or item.get("phase") != "waiting_challenge":
            raise HTTPException(409, "当前任务项未处于等待远程挑战状态")
        metadata = item.get("result") or {}
        max_length = metadata.get("max_length")
        if metadata.get("challenge_id") != challenge_id:
            raise HTTPException(409, "远程挑战已过期或不匹配")
        if (type(max_length) is not int or not isinstance(code, str) or not code.isascii()
                or not 1 <= len(code) <= max_length
                or metadata.get("digits_only") is True and not code.isdigit()):
            raise HTTPException(422, "验证码格式无效")
        conn = self._connection(job["core_id"])
        if conn is None:
            raise HTTPException(409, "目标 Core 已离线")
        try:
            result = await self.registry.request(
                job["core_id"], "ops_challenge_input",
                {"job_id": job_id, "item_id": item_id, "attempt": item["attempt"],
                 "challenge_id": challenge_id, "code": code},
                timeout=10, expected_connection=conn,
            )
        except _RPC_ERRORS as error:
            raise HTTPException(409, "目标 Core 已离线或远程挑战已失效") from error
        if not isinstance(result, dict) or result.get("accepted") is not True:
            raise HTTPException(409, (result.get("error") if isinstance(result, dict) else None) or "Core 拒绝了验证码")
        return {"ok": True, "job_id": job_id, "item_id": item_id, "challenge_id": challenge_id}

    async def _finalize_vm_remove(self, core_id: str, job: dict, item: dict) -> None:
        result = item.get("result")
        if not isinstance(result, dict):
            return
        removed = result.get("removed")
        if not isinstance(removed, list) or not removed:
            return
        removed_ids = [int(row["node_id"]) for row in removed if type(row.get("node_id")) is int]
        if not removed_ids:
            return
        for node_id in removed_ids:
            try:
                self.login_vault.delete_node(core_id, node_id)
                self._clear_relogin_backoff(core_id, node_id)
            except LoginVaultError as error:
                self._record_vault_job_error(core_id, node_id, job["id"], error)
        params = job.get("params") or {}
        unregistered_ids: list[int] = []
        if params.get("auto_unregister_nodes", True) and self.unregister_removed_nodes is not None:
            try:
                unregistered_ids = await self.unregister_removed_nodes(core_id, removed_ids)
            except Exception as error:
                log.error("删除虚拟机后自动注销 LDP 节点失败（{}）：{}", core_id, error)
                self.record_event(
                    category="ops",
                    action="vm_remove_unregister_failed",
                    core_id=core_id,
                    severity="warning",
                    message=f"虚拟机已删除但注销 LDP 节点失败：{error}",
                    payload={"job_id": job["id"], "removed_node_ids": removed_ids},
                )
        self.record_event(
            category="ops",
            action="vm_removed",
            core_id=core_id,
            message=f"已删除 {len(removed_ids)} 台虚拟机，自动注销 LDP 节点 {len(unregistered_ids)} 台",
            payload={
                "job_id": job["id"],
                "removed_node_ids": removed_ids,
                "unregistered_node_ids": unregistered_ids,
            },
        )

    @staticmethod
    def _supports_event(conn):
        return conn.capabilities.get("ops_v1") is True and not conn.capabilities.get("test_mode")

    def _record_vault_job_error(self, core_id: str, node_id: int, job_id: str, error: LoginVaultError) -> None:
        self.record_event(category="ops", action="login_vault_job_update_failed", core_id=core_id,
                          severity="warning", message="运维任务无法更新节点凭据库",
                          payload={"node_id": node_id, "job_id": job_id, "error_code": error.code})

    def _after_item(self, job, item, *, audit=True):
        if item["state"] in TERMINAL and item["id"] in self._claimed:
            self._claimed.remove(item["id"])
            self.admission.release_confirmed_online(item["target_key"])
            pending = self.store.pending()
            if not any(other["core_id"] == job["core_id"] and other["mode"] == "node_online"
                       and other["state"] != "queued" for other in pending):
                self._give_regular_turn(job["core_id"])
            self._sync_intercepts(pending)
            self.task_center.request_replan("maintenance target released")
        if item["state"] == "recovery_required" and item["error_code"] == "retirement_unconfirmed":
            self._gate_states[job["core_id"]] = "conflict"
            self.admission.set_launch_gate(job["core_id"], allows_regular=False)
        if job["finished_at"] == item["finished_at"] and job["finished_at"]:
            if item["state"] in TERMINAL:
                self._release_host(job)
                if audit:
                    self._audit(job, "job_finished")
        self.admission.changed.set()

    def _release_host(self, job):
        if self._hosts.get(job["core_id"]) == job["id"]:
            del self._hosts[job["core_id"]]
            self.admission.release_host_exclusive(job["core_id"])
            if job["kind"] in DISK_JOBS:
                self.task_center.request_replan("disk maintenance released host")

    def _audit(self, job, action):
        self.record_event(category="ops", action=action, core_id=job["core_id"],
                          message=f"maintenance {job['kind']}: {job['status']}",
                          payload={key: job[key] for key in ("id", "kind", "mode", "status")})

    async def recover(self, job_id, scope):
        job = self.get(job_id)
        if job["status"] != "recovery_required" and not any(
                item["state"] == "running" and item["wait_reason"] == "awaiting_reconciliation" for item in job["items"]):
            raise HTTPException(409, "maintenance job has no items requiring recovery")
        return await self.recover_core(job["core_id"], scope, job)

    async def recover_core(self, core_id, scope="all", job=None):
        conn = self._connection(core_id)
        if conn is None or conn.capabilities.get("ops_v1") is not True:
            raise HTTPException(503, "Core is unavailable")
        if core_id in self._recoveries:
            raise HTTPException(409, "Core recovery already in progress")
        compact = (job["kind"] == "disk_compact" if job else any(
            item["core_id"] == core_id and item["kind"] == "disk_compact" for item in self.store.pending()))
        if compact and not supports_disk_transactions(self._disk_protocol(conn)):
            raise HTTPException(409, {"code": "disk_tx_protocol_unsupported", "required": 2})
        self._recoveries.add(core_id)
        try:
            missing = [item for item in job["items"] if item["state"] == "running"
                       and item["wait_reason"] == "awaiting_reconciliation"] if job else []
            targets = {int(item["target_key"].rsplit(":", 1)[1]): item for item in missing
                       if job["mode"] == "node_online"}
            payload = {"scope": scope}
            if job:
                payload["job_id"] = job["id"]
                if job["kind"] == "disk_compact":
                    frozen_targets = job["params"]["_disk_targets"]
                    payload["disk_missing_items"] = [
                        {"item_id": item["id"], "target": frozen_targets[item["target_key"]]}
                        for item in missing
                    ]
            if targets:
                payload["targets"] = list(targets)
            result = await self.registry.request(core_id, "ops_recover", payload, timeout=265 if compact else 60,
                                                 expected_connection=conn)
            if not result["ok"]:
                raise HTTPException(409, result.get("error") or "Core recovery is still required")
            seen = await self.reconcile(conn)
            if seen is None:
                raise HTTPException(409, "Core recovery snapshot could not be confirmed")
            job = self.get(job["id"]) if job else None
            recovered = bool(result.get("recovered"))
            if not result.get("recovery_required"):
                if (key := self._legacy_nodes.pop(core_id, None)) is not None:
                    self.admission.release_confirmed_online(key)
                confirmed = [targets[node] for node in result.get("idle_targets", [])]
                if job and job["kind"] != "disk_compact" and (job["mode"] == "slotless" or
                            (job["mode"] == "host_exclusive" and result.get("host_idle") is True)):
                    confirmed = missing
                if job and job["kind"] == "disk_compact" and result.get("host_idle") is True:
                    confirmed_ids = set(result.get("confirmed_missing_items", []))
                    confirmed = [item for item in missing if item["id"] in confirmed_ids]
                for item in confirmed:
                    if item["id"] not in seen and (updated := self.store.confirm_missing_idle(item["id"])):
                        job = self.get(job["id"])
                        self._after_item(job, updated)
                        recovered = True
            pending = bool(result.get("recovery_required")) or (job is not None and any(
                item["state"] == "recovery_required" or
                (item["state"] == "running" and item["wait_reason"] == "awaiting_reconciliation")
                for item in job["items"]))
            return {"ok": True, "recovered": recovered, "pending_recovery": pending, "job": job}
        except _RPC_ERRORS as error:
            raise HTTPException(503, "Core recovery could not be confirmed") from error
        finally:
            self._recoveries.remove(core_id)
            self.admission.changed.set()

    def _sync_intercepts(self, pending):
        desired = {item["target_key"]: item for item in pending if item["mode"] == "node_online"
                   and item["core_id"] in self.task_center._admission_connections()
                   and ("_prefetch_job_id" not in item["params"] or item["prefetch_status"] == "succeeded")}
        for key in self._intercepts - desired.keys():
            self.admission.set_intercept(key, False)
        for key, item in desired.items():
            conn = self._connection(item["core_id"])
            self.admission.set_intercept(key, ready=item["state"] == "queued" and not item["cancel_requested"]
                                         and conn is not None and self._ready.get(item["core_id"]) is conn
                                         and self._gate_states.get(item["core_id"]) != "conflict"
                                         and not self._yielding(item["core_id"]),
                                         concurrency=self._maintenance_concurrency(item))
        self._intercepts = set(desired)

    def _maintenance_concurrency(self, item):
        config = next((core for core in self.registry.config.cores if core.id == item["core_id"]), None)
        cap = config.ops.maintenance_concurrency if config is not None else 4
        return min(cap, item["params"].get("concurrency", item["params"].get("maintenance_concurrency", cap)))

    def _yielding(self, core_id):
        return monotonic() < self._regular_turn.get(core_id, 0)

    def _give_regular_turn(self, core_id):
        self._regular_turn[core_id] = monotonic() + GateBudget().regular_turn

    async def run(self, progress):
        sampled_at = -float("inf")
        while True:
            self.admission.changed.clear()
            pending = self.store.pending()
            progress.advance(budget=30, detail="advancing maintenance jobs")
            progress.queue_depth = len(pending)
            center = self.task_center
            if pending or (center._any_core_available() and (
                center._admission_resample or self.admission.needs_initial_sample()
                or (center.lifecycle_state != "running" and monotonic() - sampled_at >= 6)
            )):
                await self.task_center._running_indexes_by_core()
                sampled_at = monotonic()
            if pending:
                self._advance()
            progress.advance(wait=2, budget=10, detail="waiting for maintenance work")
            self.admission.changed.clear()
            try:
                await asyncio.wait_for(self.admission.changed.wait(), timeout=2)
            except TimeoutError:
                pass

    def _advance(self):
        self.login_credentials.purge_expired()
        pending = self.store.pending()
        self._sync_intercepts(pending)
        jobs = defaultdict(list)
        distributions = {}
        for item in pending:
            jobs[item["job_id"]].append(item)
            if prefetch_id := item["params"].get("_prefetch_job_id"):
                distributions.setdefault(item["core_id"], prefetch_id)
        for job_id, items in jobs.items():
            first = items[0]
            core, mode = first["core_id"], first["mode"]
            disk_job = first["kind"] in DISK_JOBS
            if disk_job and not window_open(first["params"]):
                if any(item["state"] == "queued" for item in items):
                    self.store.request_cancel(job_id, queued_only=True)
                    items = [{**item, "cancel_requested": True} if item["state"] == "queued" else item for item in items]
            queued = []
            running = []
            for item in items:
                if item["state"] == "queued" and item["cancel_requested"]:
                    job = self.store.cancel_queued(item["id"], error_code=(
                        "maintenance_window_ending" if disk_job and not window_open(first["params"]) else None))
                    if first["kind"] == "account_login":
                        csid = (first.get("params") or {}).get("credential_session_id")
                        if isinstance(csid, str) and csid:
                            self.login_credentials.consume_target(csid, item["target_key"])
                    if job and job["finished_at"]:
                        if job["kind"] == "executor_config_push" and job["id"] in self._pending_post_config_logins:
                            asyncio.create_task(self._maybe_enqueue_post_config_login(job["id"]))
                        self._release_host(job)
                        self._audit(job, "job_finished")
                        self.store.prune()
                elif item["state"] == "queued":
                    queued.append(item)
                elif not (disk_job and item["state"] == "recovery_required" and item["error_code"] in UNSAFE_DISK):
                    running.append(item)
            prefetch_id = first["params"].get("_prefetch_job_id")
            if queued and prefetch_id and first["prefetch_status"] != "succeeded":
                if first["prefetch_status"] in TERMINAL:
                    prefetch = self.get(prefetch_id)["items"][0]
                    finished = self.store.fail_prefetch_dependents(job_id, prefetch)
                    self._audit(finished, "job_finished")
                    self.store.prune()
                else:
                    self.store.waiting_many([item["id"] for item in queued
                                             if item["wait_reason"] != "caching_artifact"], "caching_artifact")
                continue
            conn = self._connection(core)
            if conn is None or self._ready.get(core) is not conn or core in self._recoveries:
                self.store.waiting_many([item["id"] for item in queued if item["wait_reason"] != "awaiting_core"],
                                        "awaiting_core")
                if (conn is not None and core not in self._rpc_tasks and core not in self._recoveries
                        and self._supports_event(conn) and conn.generation not in self._snapshots):
                    self._start_rpc(core, self.reconcile(conn))
                continue
            if core in self._rpc_tasks:
                continue
            if any(item["cancel_requested"] and (conn.generation, item["id"]) not in self._sent_cancel for item in running):
                self._start_rpc(core, self._send_cancel(conn, job_id, running))
                continue
            if not queued or running:
                continue
            if first["kind"] == "artifact_prefetch" and core in distributions and job_id != distributions[core]:
                self.store.waiting_many([item["id"] for item in queued
                                         if item["wait_reason"] != "caching_artifact"], "caching_artifact")
                continue
            if self._gate_states.get(core) == "conflict" and mode != "slotless":
                self.store.waiting_many([item["id"] for item in queued
                                         if item["wait_reason"] != "awaiting_recovery"], "awaiting_recovery")
                continue
            if first["kind"] in {"vm_clone_batch", "vm_remove"} and not self._supports(conn, first["kind"]):
                self.store.waiting_many([item["id"] for item in queued
                                         if item["wait_reason"] != "awaiting_core"], "awaiting_core")
                continue
            if first["kind"] == "account_login" and (
                not self._supports(conn, "account_login") or conn.capabilities.get("ops_manual_decision") is not True
            ):
                self.store.waiting_many([item["id"] for item in queued
                                         if item["wait_reason"] != "awaiting_core"], "awaiting_core")
                continue
            if first["kind"] in {"disk_compact", "disk_backup_cleanup"} and not supports_disk_transactions(
                self._disk_protocol(conn)
            ):
                self.store.waiting_many([item["id"] for item in queued
                                         if item["wait_reason"] != "disk_tx_protocol_unsupported"],
                                        "disk_tx_protocol_unsupported")
                continue
            if mode == "host_exclusive":
                if core not in self._hosts and self.admission.register_host_exclusive(core):
                    self._hosts[core] = job_id
                if first["kind"] == "performance_mode_switch":
                    ready = self.admission.host_exclusive_ready(core, allow_running=True)
                elif disk_job:
                    started = datetime.fromisoformat(self.get(job_id)["created_at"])
                    graceful = first["params"]["shutdown_mode"] == "graceful_now" or (
                        datetime.now(timezone.utc) - started >= timedelta(minutes=first["params"]["drain_timeout_minutes"]))
                    ready = self.admission.host_exclusive_ready(core, allow_running=graceful)
                else:
                    ready = self.admission.host_exclusive_ready(core)
                claims = queued[:1] if self._hosts.get(core) == job_id and ready else []
            elif mode == "node_online":
                if any(item["core_id"] == core and item["mode"] == mode and item["state"] != "queued"
                       for item in pending):
                    continue
                if first["kind"] == "proxy_bind":
                    frozen = first["params"]["by_core"][core]["bindings"]
                    keys = [item["target_key"] for item in queued]
                    try:
                        current = self.proxy.parameters(core, keys)["bindings"]
                    except HTTPException:
                        current = {}
                    node_ids = [key.rsplit(":", 1)[1] for key in keys]
                    frozen_matches = len(current) == len(node_ids) and all(
                        node_id in frozen and all(
                            current[node_id][field] == frozen[node_id][field]
                            for field in ("port", "ss_client_host", "expected_method", "expected_password_fingerprint")
                        ) for node_id in node_ids
                    )
                    versions = {frozen[node_id]["expected_gateway_version"] for node_id in node_ids
                                if node_id in frozen}
                    versions.update(binding["expected_gateway_version"] for binding in current.values())
                    if not frozen_matches or not any(
                        self.proxy.gateway_matches(core, version) for version in versions
                    ):
                        self.store.waiting_many([item["id"] for item in queued
                                                 if item["wait_reason"] != "awaiting_gateway"], "awaiting_gateway")
                        continue
                keys = self.admission.claim_node_group(core, keys=(item["target_key"] for item in queued),
                                                      concurrency=self._maintenance_concurrency(first))
                claims = [item for item in queued if item["target_key"] in keys]
            else:
                claims = queued[:1]
            if not claims:
                reason = "host_draining" if mode == "host_exclusive" else "awaiting_slot"
                self.store.waiting_many([item["id"] for item in queued if item["wait_reason"] != reason], reason)
                continue
            try:
                attempts = self.store.dispatch([item["id"] for item in claims])
            except BaseException:
                if mode == "node_online":
                    for item in claims:
                        self.admission.release_confirmed_online(item["target_key"])
                raise
            if mode == "node_online":
                self._claimed.update(attempts)
            if not any(item["attempt"] for item in self.get(job_id)["items"] if item["id"] not in attempts):
                self._audit(self.get(job_id), "job_started")
            self._start_rpc(core, self._begin(conn, claims, attempts))
        self._sync_intercepts(self.store.pending())

    def _start_rpc(self, core_id, coroutine):
        task = self._rpc_tasks[core_id] = asyncio.create_task(coroutine)

        def done(completed):
            del self._rpc_tasks[core_id]
            if not completed.cancelled() and (error := completed.exception()) is not None:
                log.error("maintenance dispatch failed for {}: {}", core_id, type(error).__name__)
            self.admission.changed.set()

        task.add_done_callback(done)

    async def close(self):
        tasks = tuple(self._rpc_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._ready.clear()
        self._account_login_evidence.clear()

    async def _send_cancel(self, conn, job_id, items):
        try:
            result = await self.registry.request(conn.core_id, "ops_cancel", {"job_id": job_id}, timeout=8,
                                                 expected_connection=conn)
            if result["accepted"]:
                self._sent_cancel.update((conn.generation, item["id"]) for item in items)
        except _RPC_ERRORS as error:
            log.warning("maintenance cancellation not confirmed: {}", type(error).__name__)

    async def _begin(self, conn, items, attempts):
        first = items[0]
        mode = first["mode"]
        params = {key: first["params"][key] for key in _BUSINESS_PARAMS.get(first["kind"], ())
                  if key in first["params"]}
        if first["kind"] in _DISTRIBUTION_OPTIONS:
            params.update({key: first["params"][key] for key in ("filename", "size_bytes", "metadata")})
        if first["kind"] == "executor_config_push":
            for extra_key in ("controls", "executor_package"):
                if extra_key in first["params"]:
                    params[extra_key] = first["params"][extra_key]
        if first["kind"] == "account_login":
            if getattr(conn, "is_secure_or_loopback", True) is False:
                self._fail_dispatched_items(
                    conn.core_id, items, attempts, "core_transport_insecure",
                    "非本机回环 Core 控制连接必须使用 WSS/TLS 才能下发登录凭据",
                )
                return
            tpl_id = str(first["params"]["template_id"])
            try:
                bundle = self.login_templates.build_execution_bundle(tpl_id)
                if first["params"].get("verification_mode", "standard") == "auto":
                    validate_template_for_auto_verification(bundle["template"])
            except LoginTemplateError as error:
                self._fail_dispatched_items(conn.core_id, items, attempts, error.code, error.message)
                return
            transient_creds: dict[str, dict[str, str]] = {}
            verifiers = frozenset(
                step["id"] for step in bundle["template"]["steps"] if step.get("enabled", True)
                and step["action"] == "assert_success" and step["locator"]["type"] in {"ui", "image", "activity"}
            )
            evidence: dict[tuple[str, int], tuple[int, frozenset[str]]] = {}
            try:
                for item in items:
                    resolved = self._account_credential(first["params"], item["target_key"], dispatch=True)
                    if resolved is None:
                        code = "saved_credential_missing" if params.get("use_saved_credential") else "credential_session_expired"
                        raise LoginVaultError(code, "登录凭据不存在或已过期，请重新发起自动登号")
                    credential, version = resolved
                    transient_creds[item["id"]] = credential
                    evidence[(item["id"], attempts[item["id"]])] = (version, verifiers)
            except LoginVaultError as error:
                self._fail_dispatched_items(conn.core_id, items, attempts, error.code, str(error))
                return
            self._account_login_evidence.update(evidence)
            params["template"] = bundle["template"]
            params["assets_b64"] = bundle["assets_b64"]
            params["_transient_credentials"] = transient_creds
        params.update(first["params"].get("by_core", {}).get(conn.core_id, {}))
        if first["kind"] == "performance_mode_switch" and "_allow_drain" in first["params"]:
            params["_allow_drain"] = first["params"]["_allow_drain"]
        if first["kind"] in _DISK_KINDS:
            frozen = first["params"]
            target = frozen["_disk_targets"][first["target_key"]]
            if first["kind"] == "disk_backup_cleanup":
                params["_backup"] = target
            else:
                params = {k: frozen[k] for k in (*DISK_OPTIONS, "_window_end") if k in frozen}
                params.update(_disk=target, _managed_node_ids=[
                    int(key.rsplit(":", 1)[1]) for key in self.task_center.nodes if key.startswith(f"{conn.core_id}:")])
        units = [{"item_id": item["id"], "attempt": attempts[item["id"]],
                  "target": int(item["target_key"].rsplit(":", 1)[1]) if mode == "node_online" else item["target_key"]}
                 for item in items]
        if len(units) > 1:
            params["_group"] = units[1:]
        payload = {"job_id": first["job_id"], "kind": first["kind"], "mode": mode, "params": params, **units[0]}
        try:
            result = await self.registry.request(conn.core_id, "ops_begin", payload, timeout=10,
                                                 expected_connection=conn)
            if result.get("accepted") is True:
                return
        except _RPC_ERRORS as error:
            log.warning("maintenance dispatch not confirmed for {}: {}", conn.core_id, type(error).__name__)
        self.store.waiting_many([item["id"] for item in items], "awaiting_reconciliation", dispatch_unknown=True)
        if self.registry.is_current_connection(conn):
            await self.reconcile(conn)

    def _fail_dispatched_items(self, core_id: str, items: list[dict], attempts: dict[str, int],
                               error_code: str, error_message: str) -> None:
        for item in items:
            if item.get("kind") == "account_login":
                csid = (item.get("params") or {}).get("credential_session_id")
                if isinstance(csid, str) and csid:
                    self.login_credentials.consume_target(csid, item["target_key"])
            event = {
                "job_id": item["job_id"],
                "item_id": item["id"],
                "attempt": attempts[item["id"]],
                "seq": 1,
                "state": "failed",
                "phase": "failed",
                "wait_reason": None,
                "result": {"ok": False, "error_code": error_code, "error": error_message},
                "error_code": error_code,
                "error_message": error_message,
            }
            _, changed = self.store.merge(core_id, event)
            if changed:
                job = self.get(item["job_id"])
                updated = next(i for i in job["items"] if i["id"] == item["id"])
                self._after_item(job, updated, audit=True)
                if job["finished_at"]:
                    self.store.prune()
