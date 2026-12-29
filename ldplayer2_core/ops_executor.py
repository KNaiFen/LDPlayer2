"""Core maintenance ownership survives command deadlines and WS reconnects."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import xml.etree.ElementTree as ET
from uuid import uuid4

from .android_sdk import AndroidSDK, ArtifactError
from .config import parse_game_package_patterns, parse_performance_mode
from .config_recovery import atomic_write_bytes, serialize_json
from .cpu_affinity import is_non_idle, read_list2
from .disk_maintenance import DISK_JOBS, DISK_OPTIONS, UNSAFE_DISK, DiskMaintenance, inventory
from .guest_maintenance import ArtifactCache, GuestMaintenance
from .ld5_runtime import call_fresh_list2
from .ld5_headless import load_states
from .ld5_shared_system import inspect_shared_system_vmdk
from .logger import log
from .login_automation import LoginAutomationError, LoginAutomationRunner, ManualGate
from .operation_records import GateBudget, LaunchGate, OperationRecords, RecordError
from .ops_kit import ADBLOCK, GUEST, supports_disk_transactions
from .script_config import ScriptConfigError, saved_dat_to_values, serialize_saved_dat
from .utils import CommandExecutionError, async_run_exec
from .vm_clone import clone_instances_from_template, remove_instances
from .vm_config_guard import ConfigGuardError


OPS_COMMANDS = frozenset({"ops_inspect", "ops_begin", "ops_snapshot", "ops_cancel", "ops_recover",
                         "ops_manual_decision", "ops_challenge_input"})
KIND_MODES = {"proxy_bind": "node_online", "noop": "slotless", "noop_host": "host_exclusive",
              "noop_node": "node_online", "guest_trim": "node_online",
              "performance_mode_switch": "host_exclusive", "host_adblock": "host_exclusive",
              "vm_clone_batch": "host_exclusive", "vm_remove": "host_exclusive",
              "artifact_prefetch": "slotless", "apk_install": "node_online", "executor_script_push": "node_online",
              "executor_config_push": "node_online", "account_login": "node_online",
              "disk_audit": "host_exclusive", "disk_compact": "host_exclusive", "disk_backup_cleanup": "slotless"}
DONE = frozenset({"succeeded", "failed", "cancelled"})


@dataclass
class ChallengeGate:
    job_id: str
    item_id: str
    attempt: int
    challenge_id: str
    expires_at: float
    max_length: int
    digits_only: bool
    max_attempts: int
    attempts_used: int
    event: asyncio.Event
    code: str | None = field(default=None, repr=False)


class OpsExecutor:
    def __init__(self, core_id, data_dir: Path, commands, *, bridge=None, coordinator=None,
                 budget=GateBudget(), run=async_run_exec, paths=None, runtime=None, artifact_connection=None,
                 config_guard=None):
        self.core_id, self.data_dir, self.commands = core_id, data_dir, commands
        self.bridge, self.coordinator, self.budget, self.run = bridge, coordinator, budget, run
        self.paths = paths or (lambda: self.commands.paths)
        self.runtime = runtime
        self.config_guard = config_guard
        self.toolkit_probe = None
        self._gates = {}
        self._active = set()
        self._transient_credentials: dict[str, dict[str, str]] = {}
        self._manual_gates: dict[str, ManualGate] = {}
        self._challenge_gates: dict[str, ChallengeGate] = {}
        self.changed = asyncio.Event()
        self.handlers = {kind: self._noop for kind in ("noop", "noop_host", "noop_node")}
        if bridge is not None:
            self.handlers["proxy_bind"] = self._proxy
        if runtime is not None:
            self.disks = DiskMaintenance(self)
            self.handlers.update(disk_audit=self.disks.execute, disk_compact=self.disks.execute,
                                 disk_backup_cleanup=self.disks.cleanup)
            self.handlers.update(performance_mode_switch=self._performance_switch,
                                 guest_trim=self._guest_trim, host_adblock=self._host_adblock,
                                 vm_clone_batch=self._vm_clone_batch, vm_remove=self._vm_remove,
                                 executor_config_push=self._executor_config_push,
                                 account_login=self._account_login)
            if artifact_connection is not None:
                self.artifact_cache = ArtifactCache(data_dir / "artifact_cache", artifact_connection)
                self.handlers.update(artifact_prefetch=self._artifact_prefetch, apk_install=self._guest_artifact,
                                     executor_script_push=self._guest_artifact)
        self.path = data_dir / "accepted.json"
        try:
            self.entries = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            self.entries = {}
        for entry in tuple(self.entries.values()):
            if entry["state"] == "running":
                self._event(entry, "recovery_required", "recovery", error_code="core_restarted",
                            error_message="Core restarted before safe completion was confirmed")

    @property
    def gate(self):
        paths = self.paths()
        install = Path(paths.ldconsole.strip('"')).resolve().parent
        if install not in self._gates:
            async def list2():
                if self.runtime is not None:
                    return await call_fresh_list2(self.runtime)
                return await read_list2([paths.ldconsole.strip('"'), "list2"], self.run, timeout=5)

            async def poll_list2():
                if self.runtime is not None:
                    return await self.runtime.list2()
                return await list2()

            async def quit_node(node):
                if self.runtime is not None and (self.runtime.ops().launch_mode == "headless"
                                                  or await self.runtime.is_headless_instance(node)):
                    return await self.runtime.shutdown(node)
                return await self.run([paths.ldconsole.strip('"'), "quit", "--index", str(node)], timeout=10,
                                      log_output=False)

            async def booted(node):
                if self.runtime is not None and (self.runtime.ops().launch_mode == "headless"
                                                  or await self.runtime.is_headless_instance(node)):
                    ready = await self.runtime.is_booted(node)
                else:
                    result = await self.run([paths.ldexe.strip('"'), "-s", str(node), "getprop sys.boot_completed"],
                                            timeout=5, log_output=False)
                    ready = result.strip() == "1"
                if ready and self.runtime:
                    self.disks.record_boot(node)
                return ready

            # The record journal is stable across process restarts and isolated by installation.
            folder = self.data_dir / sha256(str(install).casefold().encode()).hexdigest()[:24]
            legacy = self.bridge.data_dir / "binding_recovery.json" if self.bridge is not None and not self._gates else None
            gate = LaunchGate(
                self.core_id, OperationRecords(paths.ldconsole, folder / "record_recovery.json"),
                folder / "maintenance_instances.json", list2, quit_node, booted,
                legacy_path=legacy, budget=self.budget, on_change=self.changed.set,
                retire=self.runtime.shutdown if self.runtime else None,
                poll_list2=poll_list2,
            )
            self._gates[install] = gate, paths
        return self._gates[install][0]

    def _save(self):
        atomic_write_bytes(self.path, serialize_json(self.entries))
        self.changed.set()

    def _event(self, entry, state, phase, *, result=None, error_code=None, error_message=None, wait_reason=None):
        self._set_event(entry, state, phase, result, error_code, error_message)
        entry["event"]["wait_reason"] = wait_reason
        self._save()

    @staticmethod
    def _set_event(entry, state, phase, result=None, error_code=None, error_message=None):
        prior = entry.get("event")
        entry["state"] = state
        entry["event"] = {
            **{key: entry[key] for key in ("job_id", "item_id", "attempt")},
            "seq": (prior["seq"] if prior else 0) + 1, "state": state, "phase": phase, "wait_reason": None,
            "result": result, "error_code": error_code, "error_message": error_message,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

    def events(self):
        return [entry["event"] for entry in self.entries.values() if entry.get("event") is not None]

    def ack(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("item_id"), str):
            return
        entry = self.entries.get(payload["item_id"])
        if entry and (event := entry.get("event")) and entry["state"] in DONE:
            if (type(payload.get("attempt")) is int and payload["attempt"] == entry["attempt"]
                    and type(payload.get("seq")) is int and payload["seq"] == event["seq"]):
                if (entry["kind"] == "disk_backup_cleanup" and event["result"] and event["result"]["ok"]):
                    key = entry["disk_params"]["_backup"]["host_rel_key"]
                    if key in self.disks.published:
                        del self.disks.published[key]
                        atomic_write_bytes(self.disks.path, serialize_json(self.disks.published))
                # Keep an acceptance receipt so a repeated begin stays idempotent after ACK/restart.
                self.entries[payload["item_id"]] = {k: entry[k] for k in ("job_id", "attempt", "state")}
                self._save()

    def capabilities(self):
        probe = self.toolkit_probe or {}
        features = set(self.handlers)
        if not supports_disk_transactions(probe.get("disk_tx_protocol_version")):
            features -= {"disk_compact", "disk_backup_cleanup"}
        if "executor_script_push" in features:
            features.add("executor_push")
        return {"ops_v1": True, "ops_features": sorted(features),
                "ops_kit_version": probe.get("bundle_version"),
                "disk_tx_protocol_version": probe.get("disk_tx_protocol_version"),
                "pending_recovery": self.gate.state == "conflict" or any(
                    entry["state"] == "recovery_required" for entry in self.entries.values())}

    @property
    def host_locked(self):
        return any(entry.get("mode") == "host_exclusive" and entry.get("state") not in DONE
                   for entry in self.entries.values())

    @property
    def maintenance_hidden(self):
        return bool(self.gate.launched or self.gate.retirement_path.exists())

    def _installation(self):
        return str(self.gate.records.directory.resolve())

    def _legacy_status(self, gate):
        if not gate.legacy or not gate.legacy.recovery_path.exists():
            return {"legacy_binding_recovery": False}
        try:
            manifest = gate.legacy.load(self.core_id)
        except (OSError, RecordError):
            return {"legacy_binding_recovery": True}
        return {"legacy_binding_recovery": True, "legacy_node_id": manifest["node_id"]}

    async def command(self, command, payload):
        gate = self.gate
        if command == "ops_inspect":
            scope = payload.get("scope")
            if scope == "probe" and self.runtime:
                self.toolkit_probe = await self.runtime.kit().probe()
                return self.toolkit_probe
            if scope == "adblock" and self.runtime:
                return await self._adblock_audit()
            if scope == "shared_system_vmdk" and self.runtime:
                kit = self.runtime.kit()
                states = load_states(kit.work)
                processes = await self.runtime.processes()
                active_nodes = {node_id for node_id, state in states.items()
                                if self.runtime._matching_headless_process(node_id, state, processes, kit=kit) is not None}
                return inspect_shared_system_vmdk(kit, active_nodes)
            if scope not in (None, "probe", "adblock", "disks", "shared_system_vmdk") or (
                    scope in ("disks", "shared_system_vmdk") and not self.runtime):
                raise ValueError("不支持的运维审计范围")
            sample = await gate.list2()
            return {**self.capabilities(), "launch_gate": gate.state, "node_ids": sorted(sample),
                    **({"apk_tools": AndroidSDK.discover().status} if "apk_install" in self.handlers else {}),
                    "records_status": gate.records.status(),
                    **(await asyncio.to_thread(inventory, self.runtime.kit().install, sample) if scope == "disks" else {}),
                    **self._legacy_status(gate),
                    "running_instances": [{"node_id": row.index, "android_started": row.android_started,
                                           "dnplayer_pid": row.dnplayer_pid, "vbox_pid": row.vbox_pid}
                                          for row in sample.values() if is_non_idle(row)]}
        if command == "ops_snapshot":
            return {"items": self.events(), "launch_gate": gate.state, **self.capabilities(), **self._legacy_status(gate),
                    "record_recovery": gate.records.recovery_path.exists(),
                    "maintenance_instances": gate.retirement_path.exists()}
        if command == "ops_begin":
            return self.begin(payload, gate)
        if command == "ops_cancel":
            job_id, item_id = payload["job_id"], payload.get("item_id")
            entries = [entry for key, entry in self.entries.items()
                       if entry["job_id"] == job_id and (item_id is None or item_id == key)]
            for entry in entries:
                if entry["state"] not in DONE:
                    entry["cancel_requested"] = True
                    manual_gate = self._manual_gates.get(entry["item_id"])
                    if manual_gate is not None:
                        manual_gate.action = "cancel"
                        manual_gate.event.set()
                    challenge_gate = self._challenge_gates.get(entry["item_id"])
                    if challenge_gate is not None:
                        challenge_gate.event.set()
            if entries:
                self._save()
            return {"accepted": bool(entries), "deferred_critical_section": any(
                entry["state"] == "running" and (entry.get("kind") not in DISK_JOBS
                                                  or entry["event"]["phase"] == "disk_cli") for entry in entries)}
        if command == "ops_manual_decision":
            job_id = str(payload.get("job_id") or "")
            item_id = str(payload.get("item_id") or "")
            action = str(payload.get("action") or "")
            if action not in {"resume", "mark_succeeded", "cancel"}:
                raise ValueError("invalid manual decision action")
            entry = self.entries.get(item_id)
            if entry is None or entry.get("job_id") != job_id:
                return {"accepted": False, "error": "找不到对应的登号任务项"}
            if entry.get("state") != "running" or (entry.get("event") or {}).get("phase") != "waiting_manual":
                return {"accepted": False, "error": "该任务项当前未处于等待人工接管状态"}
            manual_gate = self._manual_gates.get(item_id)
            if manual_gate is None:
                return {"accepted": False, "error": "人工接管句柄已失效"}
            if action == "cancel":
                entry["cancel_requested"] = True
                self._save()
            manual_gate.action = action
            manual_gate.event.set()
            return {"accepted": True, "action": action}
        if command == "ops_challenge_input":
            item_id = payload.get("item_id")
            challenge_gate = self._challenge_gates.get(item_id) if isinstance(item_id, str) else None
            entry = self.entries.get(item_id) if isinstance(item_id, str) else None
            if (challenge_gate is None or payload.get("job_id") != challenge_gate.job_id
                    or type(payload.get("attempt")) is not int or payload["attempt"] != challenge_gate.attempt
                    or payload.get("challenge_id") != challenge_gate.challenge_id
                    or entry is None or entry.get("state") != "running"
                    or (entry.get("event") or {}).get("phase") != "waiting_challenge" or entry.get("cancel_requested")):
                return {"accepted": False, "error": "远程挑战已过期或不匹配"}
            if asyncio.get_running_loop().time() >= challenge_gate.expires_at:
                return {"accepted": False, "error": "远程挑战已过期"}
            code = payload.get("code")
            if (not isinstance(code, str) or not code.isascii() or not 1 <= len(code) <= challenge_gate.max_length
                    or challenge_gate.digits_only and not code.isdigit()):
                return {"accepted": False, "error": "验证码格式无效"}
            if challenge_gate.attempts_used >= challenge_gate.max_attempts or challenge_gate.code is not None:
                return {"accepted": False, "error": "远程挑战尝试次数已用尽或已受理"}
            challenge_gate.code = code
            challenge_gate.attempts_used += 1
            challenge_gate.event.set()
            return {"accepted": True}
        scope = payload["scope"]
        if scope not in ("records", "instances", "all"):
            raise ValueError("invalid recovery scope")
        if self._active:
            return {"ok": False, "error": "maintenance execution is active"}
        disk_missing = payload.get("disk_missing_items", [])
        if not isinstance(disk_missing, list):
            raise ValueError("disk_missing_items must be a list")
        if any(not isinstance(item, dict) for item in disk_missing):
            raise ValueError("disk_missing_items entries must be objects")
        for item in disk_missing:
            if any(entry.get("job_id") == payload.get("job_id") and entry.get("item_id") == item.get("item_id")
                   for entry in self.entries.values()):
                return {"ok": False, "error": "disk item is already present in the accepted record"}
        if payload.get("job_id") and any(
                entry["job_id"] == payload["job_id"] and entry["state"] == "recovery_required"
                and entry["installation"] != self._installation() for entry in self.entries.values()):
            return {"ok": False, "error": "select the installation that owns the maintenance item before recovery"}
        if self.runtime and any(entry.get("kind") in {"performance_mode_switch", "vm_clone_batch", "vm_remove"}
                                and entry["state"] == "recovery_required"
                                and entry["installation"] == self._installation()
                                and (not payload.get("job_id") or entry["job_id"] == payload["job_id"])
                                for entry in self.entries.values()):
            repair = await self.runtime.switch(self.runtime.ops().performance_mode, allow_drain=False)
            if not repair["ok"]:
                return repair
        result = await gate.recover(scope)
        if result["ok"] and not result["recovery_required"]:
            for entry in tuple(self.entries.values()):
                if (entry["state"] == "recovery_required"
                        and entry["installation"] == self._installation()
                        and (not payload.get("job_id") or entry["job_id"] == payload["job_id"])):
                    previous = entry["event"]
                    detail = previous["result"]
                    if entry["kind"] in DISK_JOBS:
                        if scope == "instances":
                            result["recovery_required"] = True
                            continue
                        action = "Recover" if entry["kind"] == "disk_compact" else "Audit"
                        detail = await self.disks.transaction(action, entry, entry["disk_params"])
                        if not detail["ok"]:
                            result["recovery_required"] = True
                            result["error"] = detail.get("error") or detail.get("error_code")
                            continue
                        row = detail["disks"][0]
                        published = row.get("decision_point") == "publish_verified"
                        if action == "Recover" and not published:
                            # Pre-write read-only refusal (no_transaction) never modified the disk;
                            # running Audit again would re-trigger the same pre-existing dirty_ext4 refusal
                            # and deadlock the host queue before the VM can even boot to replay its journal.
                            if row.get("recovery_status") != "no_transaction":
                                audit = await self.disks.transaction("Audit", entry, entry["disk_params"])
                                if not audit["ok"]:
                                    result["recovery_required"] = True
                                    result["error"] = audit.get("error") or audit.get("error_code")
                                    continue
                        resolved = ("succeeded" if published or action == "Audit" else
                                    "cancelled" if entry["cancel_requested"] else "failed")
                        err_code = None if resolved == "succeeded" else previous["error_code"]
                        err_msg = None if resolved == "succeeded" else previous["error_message"]
                        self._event(entry, resolved, "recovered", result=detail,
                                    error_code=err_code, error_message=err_msg)
                        result["recovered"] = True
                        continue
                    if previous["error_code"] == "database_rollback_failed":
                        # Exiting the VM and restoring boot scripts cannot verify the guest database.
                        detail = {**(detail or {}), "database_replacement_failed": True}
                    resolved = "cancelled" if entry["cancel_requested"] else (
                        "succeeded" if detail and detail.get("database_verified") else "failed")
                    self._event(entry, resolved, "recovered",
                                result=detail, error_code=previous["error_code"],
                                error_message=previous["error_message"])
            if disk_missing:
                result["confirmed_missing_items"] = await self._recover_missing_disk_items(
                    payload["job_id"], disk_missing, gate,
                )
                if len(result["confirmed_missing_items"]) != len(disk_missing):
                    result["recovery_required"] = True
            try:
                sample = await gate.list2()
            except (CommandExecutionError, OSError, RecordError, ValueError) as error:
                log.warning("maintenance recovery list2 failed for {}: {}", self.core_id, type(error).__name__)
                result["host_idle"] = False
            else:
                result["host_idle"] = not any(is_non_idle(row) for row in sample.values())
                if payload.get("targets"):
                    result["idle_targets"] = [node for node in payload["targets"]
                                              if node in sample and not is_non_idle(sample[node])]
        return result

    async def _recover_missing_disk_items(self, job_id, items, gate):
        if self.disks is None or self.runtime is None:
            return []
        sample = await gate.list2()
        host_idle = not any(is_non_idle(row) for row in sample.values())
        if not host_idle or await self.runtime.unknown_vms(sample=sample):
            return []
        confirmed = []
        kit = self.runtime.kit()
        for item in items:
            target = item.get("target")
            item_id = item.get("item_id")
            if not isinstance(item_id, str) or not isinstance(target, dict):
                continue
            disk = {key: target[key] for key in (
                "node_id", "vm_uuid", "disk_type", "disk_path", "tx_id", "size_bytes",
            ) if key in target}
            if not all(key in disk for key in ("node_id", "vm_uuid", "disk_type", "disk_path", "tx_id")):
                continue
            try:
                path = await asyncio.to_thread(self.disks.address, disk, kit)
                if disk.get("size_bytes") is not None and path.stat().st_size != disk["size_bytes"]:
                    continue
                entry = {"kind": "disk_compact", "job_id": job_id, "item_id": item_id,
                         "state": "running", "cancel_requested": False}
                reply = await self.disks.transaction(
                    "Recover", entry, {**DISK_OPTIONS, "_disk": disk},
                )
            except (CommandExecutionError, OSError, RecordError, TimeoutError, ValueError, KeyError, ET.ParseError):
                continue
            rows = reply.get("disks") if isinstance(reply, dict) else None
            if (isinstance(reply, dict) and reply.get("ok") is True
                    and reply.get("recovery_required") is False
                    and isinstance(rows, list) and len(rows) == 1
                    and rows[0].get("recovery_status") == "no_transaction"):
                confirmed.append(item_id)
        final_sample = await gate.list2()
        if (any(is_non_idle(row) for row in final_sample.values())
                or await self.runtime.unknown_vms(sample=final_sample)):
            return []
        return confirmed

    def begin(self, payload, gate):
        job_id, item_id, attempt = (payload[key] for key in ("job_id", "item_id", "attempt"))
        if item_id in self.entries:
            prior = self.entries[item_id]
            if (prior["job_id"], prior["attempt"]) != (job_id, attempt):
                raise ValueError("maintenance attempt conflicts with local receipt")
            return {"accepted": True, "state": prior["state"]}
        kind, mode, target = (payload[key] for key in ("kind", "mode", "target"))
        if kind not in self.handlers or KIND_MODES[kind] != mode:
            raise ValueError("unsupported maintenance kind or mode")
        params = payload["params"].copy()
        transient_credentials = params.pop("_transient_credentials", None)
        if kind in DISK_JOBS | {"disk_backup_cleanup"}:
            disk = params["_backup" if kind == "disk_backup_cleanup" else "_disk"]
            for other in self.entries.values():
                if other["state"] in DONE or other.get("kind") not in DISK_JOBS | {"disk_backup_cleanup"}:
                    continue
                other_params = other["disk_params"]
                other_disk = other_params.get("_backup") or other_params["_disk"]
                same_disk = (disk["node_id"], disk["disk_type"]) == (other_disk["node_id"], other_disk["disk_type"])
                same_batch_refusal = (job_id == other["job_id"] and other["state"] == "recovery_required"
                                      and other["event"]["error_code"] in UNSAFE_DISK and not same_disk)
                if same_batch_refusal:
                    continue
                if ((mode == "host_exclusive" and other["mode"] == "host_exclusive") or
                        (same_disk and (other["state"] == "recovery_required"
                                        or "disk_audit" not in {kind, other["kind"]}))):
                    raise ValueError("目标磁盘已有未结束的维护或恢复")
        group = [{"item_id": item_id, "attempt": attempt, "target": target}, *params.pop("_group", [])]
        if (not 1 <= len(group) <= (12 if mode == "node_online" else 1)
                or len({item["item_id"] for item in group}) != len(group)
                or any(not isinstance(item["item_id"], str) or item["item_id"] in self.entries
                       or type(item["attempt"]) is not int or item["attempt"] < 1 for item in group)):
            raise ValueError("invalid frozen maintenance group")
        if mode == "node_online" and (any(type(item["target"]) is not int or item["target"] < 0 for item in group)
                                      or len({item["target"] for item in group}) != len(group)):
            raise ValueError("invalid maintenance node group")
        installation = self._installation()
        accepted = {}
        for item in group:
            entry = {**item, "job_id": job_id, "kind": kind, "mode": mode, "cancel_requested": False,
                     "installation": installation}
            if kind in DISK_JOBS | {"disk_backup_cleanup"}:
                entry["disk_params"] = params
            self._set_event(entry, "running", "accepted")
            accepted[item["item_id"]] = entry
        atomic_write_bytes(self.path, serialize_json({**self.entries, **accepted}))
        self.entries.update(accepted)
        if isinstance(transient_credentials, dict):
            for item in group:
                cred = transient_credentials.get(item["item_id"])
                if isinstance(cred, dict):
                    self._transient_credentials[item["item_id"]] = {
                        "username": str(cred.get("username") or ""),
                        "password": str(cred.get("password") or ""),
                    }
        self.changed.set()
        task = asyncio.create_task(self._execute(kind, mode, params, group, gate))
        self._active.add(task)
        task.add_done_callback(self._finish_task)
        return {"accepted": True, "state": "running"}

    def _finish_task(self, task):
        self._active.discard(task)
        if not task.cancelled() and (error := task.exception()):
            log.error("maintenance executor failed: {}", type(error).__name__)

    async def _execute(self, kind, mode, params, group, gate):
        entries = [self.entries[item["item_id"]] for item in group]
        entered = False
        cleanup = None
        try:
            if mode == "node_online":
                group_budget = None
                if kind == "account_login":
                    tpl = params.get("template") if isinstance(params.get("template"), dict) else {}
                    manual_timeout = float(tpl.get("manual_timeout_seconds") or 900)
                    relogin = tpl.get("relogin_detection") if isinstance(tpl.get("relogin_detection"), dict) else {}
                    detect_timeout = float(relogin.get("detect_timeout_seconds") or 0) if relogin.get("enabled") else 0.0
                    group_budget = min(
                        4200.0,
                        gate.budget.boot + gate.budget.operation + detect_timeout + manual_timeout + gate.budget.quit + 60.0,
                    )
                await gate.enter(entries[0]["job_id"], tuple(entry["target"] for entry in entries), group_budget=group_budget)
                entered = True
            elif mode == "host_exclusive" and self.runtime and kind in {"performance_mode_switch", "host_adblock", "vm_clone_batch", "vm_remove"}:
                async with asyncio.timeout(gate.budget.drain):
                    while gate._regular:
                        gate._regular_changed.clear()
                        await gate._regular_changed.wait()
            gathered = await asyncio.gather(*(self._run_item(entry, params, gate, index)
                                               for index, entry in enumerate(entries)), return_exceptions=True)
            results = [
                result if isinstance(result, dict) else {
                    "ok": False,
                    "error": str(result) or type(result).__name__,
                    "recovery_required": entry["kind"] in DISK_JOBS or gate.state == "conflict",
                }
                for entry, result in zip(entries, gathered)
            ]
        except Exception as error:
            results = [{"ok": False, "error": str(error) or type(error).__name__,
                        "recovery_required": gate.state == "conflict" or entry["kind"] in DISK_JOBS}
                       for entry in entries]
        finally:
            transient_creds = getattr(self, "_transient_credentials", None)
            manual_gates = getattr(self, "_manual_gates", None)
            for entry in entries:
                if transient_creds is not None:
                    transient_creds.pop(entry["item_id"], None)
                if manual_gates is not None:
                    manual_gate = manual_gates.pop(entry["item_id"], None)
                    if manual_gate is not None:
                        manual_gate.action = manual_gate.action or "cancel"
                        manual_gate.event.set()
                challenge_gates = getattr(self, "_challenge_gates", None)
                if challenge_gates is not None:
                    challenge_gate = challenge_gates.pop(entry["item_id"], None)
                    if challenge_gate is not None:
                        challenge_gate.code = None
                        challenge_gate.event.set()
            if entered:
                task = asyncio.create_task(gate.recover(finishing=True))
                try:
                    cleanup = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
                except Exception as error:
                    cleanup = {"ok": False, "error": str(error) or type(error).__name__}
        for entry, result in zip(entries, results):
            if entry["kind"] == "account_login":
                verification_mode = params.get("verification_mode", "standard")
                if result.get("cancelled") or entry["cancel_requested"]:
                    outcome = "cancelled"
                elif result.get("marked_manual_success"):
                    outcome = "verified_manual"
                elif result.get("outcome") == "guard_triggered":
                    outcome = "guard_triggered"
                elif result.get("outcome") in {"challenge_timeout", "challenge_max_attempts"}:
                    outcome = result["outcome"]
                elif result.get("ok") is True and result.get("success_verified") is True:
                    outcome = "verified_auto"
                else:
                    outcome = "failed"
                if verification_mode == "auto":
                    if result.get("ok") is True and outcome not in {
                        "verified_auto", "cancelled", "guard_triggered", "challenge_timeout", "challenge_max_attempts",
                    }:
                        outcome = "failed"
                        result["ok"] = False
                        result["error_code"] = result.get("error_code") or "unattended_missing_success_evidence"
                elif result.get("ok") is True and not (
                    result.get("marked_manual_success") or result.get("success_verified")
                ):
                    outcome = "unverified"
                result["verification_outcome"] = outcome
            cleanup_failed = cleanup is not None and not cleanup["ok"]
            if cleanup_failed:
                error = "; ".join(filter(None, (result.get("error"), "instance or recording cleanup: " + cleanup["error"])))
                result = {**result, "ok": False, "recovery_required": True, "error": error}
            committed_switch = kind == "performance_mode_switch" and result["ok"]
            state = ("recovery_required" if result.get("recovery_required") else
                     "cancelled" if entry["cancel_requested"] and not committed_switch else
                     "succeeded" if result["ok"] else "failed")
            code = result.get("error_code") or ("database_rollback_failed" if result.get("database_rollback_failed") else
                    "retirement_unconfirmed" if cleanup_failed else "operation_failed" if not result["ok"] else None)
            self._event(entry, state, "recovery" if state == "recovery_required" else state, result=result,
                        error_code=code, error_message=result.get("error"))

    async def _run_item(self, entry, params, gate, index):
        if entry["mode"] == "node_online" and index:
            await asyncio.sleep(index * gate.budget.stagger)
        if entry["cancel_requested"]:
            return {"ok": False}
        if entry["mode"] == "node_online" and asyncio.get_running_loop().time() >= gate.deadline - gate.budget.quit:
            return {"ok": False, "error": "maintenance group budget expired"}
        self._event(entry, "running", "executing")
        try:
            if entry["mode"] == "node_online":
                async with asyncio.timeout_at(gate.deadline - gate.budget.quit):
                    return await self.handlers[entry["kind"]](entry, params, gate)
            if entry["kind"] in DISK_JOBS | {"vm_clone_batch", "vm_remove"}:
                return await self.handlers[entry["kind"]](entry, params, gate)
            async with asyncio.timeout(gate.budget.operation):
                return await self.handlers[entry["kind"]](entry, params, gate)
        except (LoginAutomationError, ScriptConfigError) as error:
            return {"ok": False, "error_code": error.code, "error": error.message}
        except ConfigGuardError as error:
            return {"ok": False, "error_code": error.error_code, "error": error.message}
        except ArtifactError as error:
            return {"ok": False, "error_code": error.code, "error": str(error)}
        except (RecordError, CommandExecutionError, OSError, TimeoutError, ValueError, KeyError, ET.ParseError) as error:
            return {"ok": False, "error": str(error) or type(error).__name__}

    async def _noop(self, entry, params, gate):
        return {"ok": True}

    async def _artifact_prefetch(self, entry, params, gate):
        hit = await self.artifact_cache.prefetch(self.core_id, params["artifact_id"], params["sha256"], params["size_bytes"])
        return {"ok": True, **params, "cache_hit": hit}

    async def _guest_artifact(self, entry, params, gate):
        node = entry["target"]
        apk = entry["kind"] == "apk_install"
        if apk:
            AndroidSDK.discover().require()
        paths = next(paths for candidate, paths in self._gates.values() if candidate is gate)
        guest = GuestMaintenance(paths.adb, node, self.run)
        with self.artifact_cache.use(params["sha256"], params["size_bytes"]) as local:
            root = None
            config_guard_prechecked = False
            if apk and params["check_or_enable_root"]:
                confirm = params["confirm_enable_instance_root"]
                if self.config_guard is not None and self.runtime.ops().vm_config_guard_enabled:
                    async with self.runtime.launch_lock:
                        sample = await gate.list2()
                        if (gate.state != "holding_maintenance" or node not in gate.members or node not in sample
                                or is_non_idle(sample[node])):
                            raise ArtifactError("instance_root_not_idle", "只有门禁已确认停机的实例可以检查 ROOT")
                        self.config_guard.ensure_ready_for_launch(
                            node, is_node_running=False, host_idle=not any(is_non_idle(row) for row in sample.values()),
                        )
                        config_guard_prechecked = True
                        root, changed = await guest.enable_instance_root_with_change(gate, node, confirm, sample=sample)
                        if changed:
                            self.config_guard.update_baseline_key(node, "basicSettings.rootMode", True)
                else:
                    root = await guest.instance_root(gate, node, confirm)
            gate.mark_launch(node)
            async with asyncio.timeout(gate.budget.boot):
                await self.runtime.launch(node, hidden=True, skip_config_guard=config_guard_prechecked)
                sample_list2 = self.runtime.list2 if self.runtime is not None else gate.list2
                while not (row := (await sample_list2()).get(node)) or not row.android_started:
                    await asyncio.sleep(1)
                await guest.connect()
                while await guest.shell("getprop", "sys.boot_completed") != "1":
                    await asyncio.sleep(1)
                self.disks.record_boot(node)
            if entry["cancel_requested"]:
                return {"ok": False}
            deadline = asyncio.get_running_loop().time() + gate.budget.operation
            async with asyncio.timeout_at(deadline):
                result = await (guest.install(local, params, root) if apk else guest.push_script(local, params))
            if apk and params["check_or_enable_root"] and params.get("auto_grant_root_dialog"):
                await guest.auto_grant_root(result["package_name"], result["root"],
                                            cancelled=lambda: entry["cancel_requested"],
                                            deadline=min(deadline, gate.deadline - gate.budget.quit - 1))
            return result

    async def _account_login(self, entry, params, gate):
        node = entry["target"]
        item_id = entry["item_id"]
        ephemeral_data = bool(params.get("ephemeral_data", False))
        try:
            creds = self._transient_credentials.get(item_id)
            if not creds or not creds.get("username") or not creds.get("password"):
                raise LoginAutomationError("credential_session_expired", "一次性内存登录凭据缺失或已过期，请重新提交登号任务")
            template = params.get("template")
            if not isinstance(template, dict):
                raise LoginAutomationError("template_missing", "登号模板数据缺失")
            assets_b64 = params.get("assets_b64") if isinstance(params.get("assets_b64"), dict) else {}
            paths = next(paths for candidate, paths in self._gates.values() if candidate is gate)
            guest = GuestMaintenance(paths.adb, node, self.run)
            gate.mark_launch(node)
            if ephemeral_data and (
                self.runtime is None
                or self.runtime.ops().launch_mode != "headless"
                or not self.runtime.ops().performance_mode.enabled
            ):
                raise LoginAutomationError("ephemeral_data_requires_headless", "无痕验号要求 Core 启用纯无头性能模式")
            async with asyncio.timeout(gate.budget.boot):
                await self.runtime.launch(node, hidden=True, ephemeral_data=ephemeral_data)
                sample_list2 = self.runtime.list2 if self.runtime is not None else gate.list2
                while not (row := (await sample_list2()).get(node)) or not row.android_started:
                    await asyncio.sleep(1)
                await guest.connect()
                while await guest.shell("getprop", "sys.boot_completed") != "1":
                    await asyncio.sleep(1)
                self.disks.record_boot(node)
            if entry["cancel_requested"]:
                return {"ok": False}

            game_pkg_override = str(params.get("game_package_override") or "").strip() or None
            game_pkg_raw = str(
                (self.runtime.ops().boot_flow.game_package if self.runtime is not None else "") or ""
            ).strip()
            try:
                fallback_packages = parse_game_package_patterns(game_pkg_raw) if game_pkg_raw else ()
            except ValueError:
                fallback_packages = ()

            manual_timeout = float(template.get("manual_timeout_seconds") or 900.0)

            def on_progress(phase: str, detail: dict):
                if entry["state"] == "running" and not entry["cancel_requested"]:
                    self._event(entry, "running", phase, result=detail)

            async def on_waiting_manual(info: dict) -> str:
                if entry["cancel_requested"]:
                    return "cancel"
                manual_gate = ManualGate(asyncio.Event())
                self._manual_gates[item_id] = manual_gate
                self._event(
                    entry,
                    "running",
                    "waiting_manual",
                    result=info,
                    wait_reason="manual_intervention_required",
                )
                deadline = asyncio.get_running_loop().time() + manual_timeout
                try:
                    while not manual_gate.event.is_set():
                        if entry["cancel_requested"]:
                            return "cancel"
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise LoginAutomationError(
                                "manual_intervention_timeout",
                                f"等待人工直播接管超时（{int(manual_timeout)} 秒），已优雅关机退出",
                            )
                        try:
                            await asyncio.wait_for(manual_gate.event.wait(), timeout=min(1.0, remaining))
                        except TimeoutError:
                            continue
                    decision = manual_gate.action or "cancel"
                    if decision == "resume":
                        self._event(entry, "running", "resumed_after_manual", result={**info, "decision": "resume"})
                    elif decision == "mark_succeeded":
                        self._event(entry, "running", "manual_confirmed", result={**info, "decision": "mark_succeeded"})
                    return decision
                finally:
                    self._manual_gates.pop(item_id, None)

            async def on_remote_challenge(info: dict) -> str:
                if entry["cancel_requested"]:
                    raise LoginAutomationError("cancelled", "登号任务已取消")
                attempts_used = int(info["attempts_used"])
                max_attempts = int(info["max_attempts"])
                if attempts_used >= max_attempts:
                    raise LoginAutomationError("challenge_max_attempts", "验证码输入次数已用尽")
                timeout_seconds = int(info["timeout_seconds"])
                challenge_id = uuid4().hex
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
                challenge_gate = ChallengeGate(
                    job_id=entry["job_id"], item_id=item_id, attempt=entry["attempt"],
                    challenge_id=challenge_id,
                    expires_at=asyncio.get_running_loop().time() + timeout_seconds,
                    max_length=int(info["max_length"]), digits_only=bool(info["digits_only"]),
                    max_attempts=max_attempts, attempts_used=attempts_used, event=asyncio.Event(),
                )
                self._challenge_gates[item_id] = challenge_gate
                public_info = {
                    "challenge_id": challenge_id,
                    "challenge_type": info["challenge_type"],
                    "rule_id": info["rule_id"],
                    "rule_name": info["rule_name"],
                    "prompt": info["prompt"],
                    "max_length": challenge_gate.max_length,
                    "digits_only": challenge_gate.digits_only,
                    "expires_at": expires_at.isoformat(),
                    "attempts_used": attempts_used,
                    "max_attempts": max_attempts,
                }
                self._event(entry, "running", "waiting_challenge", result=public_info,
                            wait_reason="remote_challenge_required")
                try:
                    while not challenge_gate.event.is_set():
                        if entry["cancel_requested"]:
                            raise LoginAutomationError("cancelled", "登号任务已取消")
                        remaining = challenge_gate.expires_at - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise LoginAutomationError("challenge_timeout", "等待远程验证码超时")
                        try:
                            await asyncio.wait_for(challenge_gate.event.wait(), timeout=min(1.0, remaining))
                        except TimeoutError:
                            continue
                    if entry["cancel_requested"]:
                        raise LoginAutomationError("cancelled", "登号任务已取消")
                    code = challenge_gate.code
                    if code is None:
                        raise LoginAutomationError("challenge_timeout", "远程验证码等待已结束")
                    challenge_gate.code = None
                    return code
                finally:
                    if self._challenge_gates.get(item_id) is challenge_gate:
                        self._challenge_gates.pop(item_id, None)
                    challenge_gate.code = None

            runner = LoginAutomationRunner(
                paths.adb,
                node,
                template,
                assets_b64,
                creds,
                game_packages=fallback_packages,
                game_package_override=game_pkg_override,
                run=self.run,
                cancelled=lambda: entry["cancel_requested"],
                on_progress=on_progress,
                on_waiting_manual=on_waiting_manual,
                allow_remote_challenge=bool(params.get("allow_remote_challenge", False)),
                on_remote_challenge=on_remote_challenge,
            )
            verification_mode = params.get("verification_mode", "standard")
            result = await runner.run_flow(
                unattended=verification_mode == "auto",
                allow_remote_challenge=bool(params.get("allow_remote_challenge", False)),
            )
            return result
        finally:
            self._transient_credentials.pop(item_id, None)

    async def _executor_config_push(self, entry, params, gate):
        node = entry["target"]
        paths = next(paths for candidate, paths in self._gates.values() if candidate is gate)
        guest = GuestMaintenance(paths.adb, node, self.run)
        gate.mark_launch(node)
        async with asyncio.timeout(gate.budget.boot):
            await self.runtime.launch(node, hidden=True)
            sample_list2 = self.runtime.list2 if self.runtime is not None else gate.list2
            while not (row := (await sample_list2()).get(node)) or not row.android_started:
                await asyncio.sleep(1)
            await guest.connect()
            while await guest.shell("getprop", "sys.boot_completed") != "1":
                await asyncio.sleep(1)
            self.disks.record_boot(node)
        if entry["cancel_requested"]:
            return {"ok": False}
        controls = params["controls"]
        config_file = params["config_file"]
        mode = params.get("mode", "replace")
        merge_ids = params.get("merge_ids")
        executor_package = params.get("executor_package") or "com.xxexecutor.app"
        deadline = asyncio.get_running_loop().time() + gate.budget.operation
        async with asyncio.timeout_at(deadline):
            base_values = None
            if mode == "merge":
                current = await guest.read_script_config(config_file, executor_package=executor_package)
                if current["exists"]:
                    base_values, _ = saved_dat_to_values({"controls": controls}, current["raw_text"])
            dat_bytes, _, updated_count = serialize_saved_dat(
                controls,
                params["values"],
                base_values=base_values,
                merge_ids=merge_ids if mode == "merge" else None,
            )
            digest = sha256(dat_bytes).hexdigest()
            written = await guest.write_script_config(
                config_file,
                dat_bytes,
                expected_sha256=digest,
                executor_package=executor_package,
            )
            return {
                **written,
                "config_file": config_file,
                "mode": mode,
                "updated_keys": updated_count,
            }

    async def _performance_switch(self, entry, params, gate):
        mode = parse_performance_mode({**params["options"], "enabled": params["target_enabled"]})
        return await self.runtime.switch(mode, allow_drain=params.get("_allow_drain", True))

    async def _adblock_audit(self):
        kit = self.runtime.kit()
        reply = await kit.invoke(ADBLOCK, "Audit")
        if not reply["ok"]:
            return reply
        probe = await kit.probe()
        data = reply["data"]
        return {"config_applied": data["ConfigApplied"], "ledger_present": data["LedgerPresent"],
                "keys": [{key.lower(): value for key, value in row.items()} for row in data["Keys"]],
                "firewall": {"supported": bool(data["ApplyFirewallCommand"]), "rules": data["FirewallRules"],
                             "apply_uac_command": data["ApplyFirewallCommand"],
                             "remove_uac_command": data["RemoveFirewallCommand"]},
                "boundary_note": "配置仅覆盖 8 键；出站规则由管理员单独应用或移除。",
                "verified_runtime_mode": probe["verified_runtime_mode"]}

    async def _host_adblock(self, entry, params, gate):
        if any(is_non_idle(row) for row in (await gate.list2()).values()) or await self.runtime.unknown_vms():
            return {"ok": False, "error": "未确认宿主机实例全部停止"}
        return await self.runtime.kit().invoke(ADBLOCK, {"apply": "ApplyConfig", "restore": "RestoreConfig"}[params["action"]])

    async def _vm_clone_batch(self, entry, params, gate):
        return await clone_instances_from_template(
            self.runtime,
            template_node_id=int(params.get("template_node_id", 0)),
            nodes_spec=list(params["nodes"]),
            config_guard=self.config_guard,
            auto_enroll_config_guard=bool(params.get("auto_enroll_config_guard", True)),
            cancelled=lambda: entry["cancel_requested"],
            run=self.run,
        )

    async def _vm_remove(self, entry, params, gate):
        return await remove_instances(
            self.runtime,
            node_ids=[int(nid) for nid in params["node_ids"]],
            config_guard=self.config_guard,
            cancelled=lambda: entry["cancel_requested"],
            run=self.run,
        )

    async def _guest_trim(self, entry, params, gate):
        node = entry["target"]
        kit = self.runtime.kit()
        paths = self.paths()
        machine = ET.parse(kit.install / "vms" / f"leidian{node}" / "leidian.vbox").getroot()
        uuid = next((e.attrib["uuid"] for e in machine.iter() if e.tag.rsplit("}", 1)[-1] == "Machine"), None)
        if uuid is None:
            raise ValueError("未找到维护实例的 VM UUID")
        gate.mark_launch(node)
        async with asyncio.timeout(gate.budget.boot):
            # guest_safe_trim.ps1 verifies a windowed dnplayer.exe + original leidian.vbox UUID.
            await self.runtime.launch(node, hidden=True, allow_headless=False)
            sample_list2 = self.runtime.list2 if self.runtime is not None else gate.list2
            while not (row := (await sample_list2()).get(node)) or not row.android_started:
                await asyncio.sleep(1)
            while True:
                try:
                    if await gate.booted(node):
                        break
                except CommandExecutionError:
                    pass
                await asyncio.sleep(1)
            # Audit leaves ADB connections alone; explicitly register the ready guest.
            executable = paths.adb.strip('"')
            await self.run([executable, "start-server"], timeout=10, log_output=False,
                           detach_stdio=True, inherit_job=True)
            adb = [executable, "-H", "127.0.0.1", "-P", "5037"]
            serial = f"127.0.0.1:{5555 + 2 * node}"
            quiet = {"log_error": False} if self.run is async_run_exec else {}
            while True:
                try:
                    await self.run([*adb, "connect", serial], timeout=10, log_output=False, **quiet)
                    devices = await self.run([*adb, "devices"], timeout=5, log_output=False)
                    peers = [line.split()[:2] for line in devices.splitlines()]
                    if [serial, "device"] in peers:
                        break
                    if [serial, "offline"] in peers:
                        await self.run([*adb, "disconnect", serial], timeout=5, log_output=False, **quiet)
                except CommandExecutionError:
                    pass
                await asyncio.sleep(0.5)
        args = ["-FleetIndex", str(node), "-ExpectedVmUuid", uuid,
                "-AdbPath", paths.adb.strip('"'), "-AdbSocket", "tcp:5037"]
        return await self._trim_action(kit, node, args, params)

    async def _trim_action(self, kit, node, args, params):
        action = params["action"]
        tier = params.get("tier")
        if action == "audit":
            return await kit.invoke(GUEST, "Audit", *args, "-Tier", str(tier or 3))
        key = sha256(str(kit.install).upper().encode("utf-8")).hexdigest()[:16]
        fleet = kit.work / f"fleet-guest-{node}.json"
        legacy = kit.work / f"batch-guest-{key}-{node}.json"
        if legacy.exists() and fleet.exists():
            raise ValueError("存在多个客机裁剪账本，须先核对归属")
        journal = fleet if fleet.exists() else legacy
        args = [*args, "-Journal", journal]
        if action == "apply" and journal.exists():
            data = json.loads(journal.read_bytes())
            saved_tier = data.get("tier") or data.get("batch_tier")
            raw_residual = data.get("residual")
            residual_valid = raw_residual is None or isinstance(raw_residual, dict)
            saved_residual = raw_residual if isinstance(raw_residual, dict) else {}
            unmanaged_residual = not residual_valid or bool(saved_residual.keys() - {"audio", "policy_control"})
            want_audio = bool(params.get("disable_audio_hal"))
            want_immersive = bool(params.get("immersive_status_bar"))
            audio_ok = (isinstance(saved_residual.get("audio"), dict)
                        and saved_residual["audio"].get("keep_audio_server") is True) if want_audio else (
                            "audio" not in saved_residual)
            immersive_ok = (isinstance(saved_residual.get("policy_control"), dict)
                            and "original" in saved_residual["policy_control"]) if want_immersive else (
                                "policy_control" not in saved_residual)
            if saved_tier != tier or unmanaged_residual or not audio_ok or not immersive_ok:
                restored = await kit.invoke(GUEST, "Restore", *args, timeout=60)
                if not restored["ok"]:
                    return {**restored, "recovery_required": True}
                if journal.exists():
                    return {"ok": False, "recovery_required": True, "error": "还原后原始账本仍存在"}
            else:
                action = "reenforce"
        if tier is not None and action in ("apply", "reenforce"):
            args += ["-Tier", str(tier)]
        if params.get("stop_unused_daemons") and action in ("apply", "reenforce"):
            args.append("-StopUnusedDaemons")
        if action == "apply":
            args.append("-IncludeSysTune")
            if params.get("disable_audio_hal"):
                args += ["-DisableAudioHal", "-KeepAudioServer"]
            if params.get("immersive_status_bar"):
                args.append("-ImmersiveStatusBar")
        reply = await kit.invoke(GUEST, action.capitalize(), *args, timeout=60)
        return {**reply, "recovery_required": not reply["ok"] and journal.exists()}

    async def _proxy(self, entry, params, gate):
        from .shadowsocks_provision import ShadowsocksProvision

        paths = next(paths for candidate, paths in self._gates.values() if candidate is gate)
        headless = bool(self.runtime and self.runtime.ops().launch_mode == "headless")
        provision = ShadowsocksProvision(paths, self.bridge, coordinator=self.coordinator, run=self.run, gate=gate,
                                         launch=self.runtime.launch if self.runtime else None, headless=headless)
        node = entry["target"]
        return await provision.provision({"job_id": entry["job_id"], "node_id": node, **params["bindings"][str(node)]})

    async def forward(self, send, send_gate):
        gate_state = None
        while True:
            self.changed.clear()
            if gate_state != self.gate.state:
                gate_state = self.gate.state
                await send_gate()
            for event in self.events():
                async with asyncio.timeout(5):
                    await send({"type": "core.ops.event", "payload": event})
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=5)
            except TimeoutError:
                pass
