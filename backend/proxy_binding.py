"""Plan proxy bindings and project maintenance jobs into the existing proxy UI."""

from __future__ import annotations

import asyncio
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from ldplayer2_core.config import AppConfig
from ldplayer2_core.config_recovery import last_good_config_path, load_json_config, write_json_with_last_good
from ldplayer2_core.identity import NodeKey
from ldplayer2_core.proxy_config import (
    CoreProxyConfig, build_core_gateway_payload, gateway_config_version, parse_ss_client_host,
    proxy_config_to_public_raw,
)

from .proxy_service import bound_egress_names, live_proxy_status


class BindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["ports_and_routes", "ports_only", "routes_only"] = "ports_and_routes"
    ss_client_host: str | None = None
    switch_to_explicit_only: bool = False
    include_direct: bool = True
    rebalance_node_ids: list[NonNegativeInt] = Field(default_factory=list)
    route_overrides: dict[NonNegativeInt, str] = Field(default_factory=dict)
    node_ids: list[NonNegativeInt] | None = None


class BindingCommit(BindingRequest):
    plan_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


def _digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def password_fingerprint(core: CoreProxyConfig) -> str:
    return sha256(core.shadowsocks.password.encode()).hexdigest()[:12]


def target_fingerprint(core_id: str, node_id: int, core: CoreProxyConfig, host: str, port: int) -> str:
    return _digest([core_id, node_id, host, port, core.shadowsocks.method, password_fingerprint(core)])


def node_binding_state(verified: dict, core: CoreProxyConfig, core_id: str, node_id: int, port: int) -> dict:
    saved = verified.get(f"{core_id}:{node_id}")
    matches = saved and saved["port"] == port and saved["target_fingerprint"] == target_fingerprint(
        core_id, node_id, core, core.ss_client_host, port,
    )
    return {
        "sync_state": "synced" if matches else ("needs_sync" if saved else "unsynced"),
        "verified_at": saved["verified_at"] if saved else None,
    }


def plan_bindings(
    config: AppConfig, core_id: str, request: BindingRequest, verified: dict,
    *, running: set[int] | None = None, tombstone_ids: frozenset[int] = frozenset(),
) -> dict:
    core = config.proxy.cores[core_id]
    nodes = [node for node in config.nodes if node.core_id == core_id]
    node_ids = [node.node_id for node in nodes]
    selected = set(request.node_ids if request.node_ids is not None else node_ids)
    if not (selected | set(request.rebalance_node_ids) | request.route_overrides.keys()) <= set(node_ids):
        raise ValueError("binding plan references an unknown node")
    if not (set(request.rebalance_node_ids) | request.route_overrides.keys()) <= selected:
        raise ValueError("route changes must reference selected nodes")
    if request.mode == "ports_only" and (request.route_overrides or request.rebalance_node_ids):
        raise ValueError("ports_only does not accept route changes")
    strategy = "explicit_only" if request.switch_to_explicit_only else core.allocation_strategy
    switching = strategy != core.allocation_strategy
    if request.mode == "ports_only" and switching:
        raise ValueError("ports_only cannot switch allocation_strategy to explicit_only")
    host = parse_ss_client_host(request.ss_client_host) if request.ss_client_host is not None else core.ss_client_host
    prefix = f"{core_id}:"
    public = proxy_config_to_public_raw(config.proxy)
    names = bound_egress_names(config, core)

    ports = {int(key): port for key, port in core.node_ports.items()}
    overrides = {int(key): slot for key, slot in core.slot_overrides.items()}
    conflicts = [
        {"type": "duplicate_node_port", "port": port, "node_ids": [node for node, value in ports.items() if value == port]}
        for port, count in sorted(Counter(ports.values()).items()) if count > 1
    ]
    preserved = {}
    reclaimed = {}
    duplicates = {entry["port"] for entry in conflicts}
    for orphan in ports.keys() - set(node_ids):
        port = ports[orphan]
        if request.mode == "routes_only" or running is None or orphan in running or orphan in tombstone_ids or port in duplicates:
            preserved[orphan] = port
        else:
            reclaimed[orphan] = ports.pop(orphan)
            if request.mode == "ports_and_routes":
                overrides.pop(port, None)

    available_ports = core.shadowsocks.listen_ports
    reserved_overrides = overrides.keys() - ports.values()
    reserved = set(ports.values()) | reserved_overrides
    free = iter(port for port in available_ports if port not in reserved)
    missing = []
    if request.mode != "routes_only":
        for node_id in node_ids:
            if node_id in selected and node_id not in ports:
                port = next(free, None)
                if port is None:
                    missing.append(node_id)
                else:
                    ports[node_id] = port
        if missing and reserved_overrides:
            conflicts.extend({"type": "manual_override", "port": port} for port in sorted(reserved_overrides))

    slots = {slot.slot_id: slot for slot in core.slots}
    candidates = {}
    for slot in core.slots:
        if slot.enabled and (slot.egress_type == "socks5" or request.include_direct):
            candidates.setdefault(slot.egress_id, slot.slot_id)
    ordered_slots = list(candidates.values())
    route_overrides = sorted(request.route_overrides.items())
    for node_id, slot_id in route_overrides:
        if slot_id not in slots or not slots[slot_id].enabled:
            raise ValueError("line override must reference an enabled slot")
        if node_id not in ports:
            conflicts.append({"type": "route_without_port", "node_id": node_id})

    before = {node_id: core.slot_overrides.get(str(core.node_ports.get(str(node_id)))) for node_id in node_ids}
    after = before.copy()
    movable = selected & ports.keys()
    if request.mode != "ports_only":
        rebalanced = set(request.rebalance_node_ids)
        after.update((node_id, None) for node_id in movable & rebalanced)
        after.update((node_id, slot_id) for node_id, slot_id in route_overrides if node_id in movable)
        counts = Counter(slots[slot_id].egress_id for slot_id in after.values() if slot_id is not None)
        first_assignment = not any(before.values()) and not request.route_overrides
        cursor = 0
        for position, node_id in enumerate(node_ids):
            if node_id not in movable or after[node_id] is not None or not ordered_slots:
                continue
            rotated = ordered_slots[cursor:] + ordered_slots[:cursor]
            neighbors = {
                slots[slot_id].egress_id for neighbor in (node_ids[position - 1:position] + node_ids[position + 1:position + 2])
                if (slot_id := after[neighbor]) is not None
            }
            picked = rotated[0] if first_assignment else min(
                rotated, key=lambda slot_id: (counts[slots[slot_id].egress_id], slots[slot_id].egress_id in neighbors),
            )
            after[node_id] = picked
            counts[slots[picked].egress_id] += 1
            cursor = (ordered_slots.index(picked) + 1) % len(ordered_slots)
        for node_id in movable:
            if after[node_id] is not None:
                overrides[ports[node_id]] = after[node_id]
            elif node_id in rebalanced:
                overrides.pop(ports[node_id], None)

    if switching:
        # Remaining mappings are for managed nodes or preserved orphans.
        uncovered = {node_id: port for node_id, port in ports.items() if port not in overrides}
        if uncovered:
            conflicts.append({
                "type": "unpinned_ports_on_explicit_switch",
                "ports": sorted(set(uncovered.values())), "node_ids": sorted(uncovered),
            })

    distribution = {
        slot.slot_id: {"slot_id": slot.slot_id, "egress_id": slot.egress_id, "egress_name": names.get(slot.egress_id),
                       "before_count": 0, "after_count": 0, "before_node_ids": [], "after_node_ids": []}
        for slot in core.slots
    }
    summaries, sync_targets = [], []
    for node in nodes:
        node_id = node.node_id
        port = ports.get(node_id)
        old, new = before[node_id], after[node_id]
        old_id, new_id = slots[old].egress_id if old else None, slots[new].egress_id if new else None
        for key, slot_id in (("before", old), ("after", new)):
            if slot_id is not None:
                distribution[slot_id][f"{key}_count"] += 1
                distribution[slot_id][f"{key}_node_ids"].append(node_id)
        action = ("unassigned" if new is None else "keep" if new == old else "assign" if old is None else "change")
        saved = verified.get(node.key)
        requires_sync = port is not None and not (
            saved and saved["port"] == port and saved["target_fingerprint"] == target_fingerprint(
                core_id, node_id, core, host, port,
            )
        )
        if requires_sync and node_id in selected and request.mode != "routes_only":
            sync_targets.append(node_id)
        summaries.append({
            "node_id": node_id, "node_key": node.key, "name": node.name, "port": port,
            "current_port": core.node_ports.get(str(node_id)), "requires_sync": requires_sync,
            "current_slot_id": old, "planned_slot_id": new,
            "current_egress_id": old_id, "planned_egress_id": new_id,
            "current_egress_name": names.get(old_id), "planned_egress_name": names.get(new_id),
            "route_action": action,
        })
    suggested_end = core.shadowsocks.listen_port_end + len(missing)
    plan = {
        "core_id": core_id, "mode": request.mode, "ss_client_host": host,
        "allocation_strategy": strategy,
        "nodes": summaries, "slot_distribution": list(distribution.values()), "conflicts": conflicts,
        "node_ports": {str(id): port for id, port in sorted(ports.items())},
        "slot_overrides": {str(port): slot for port, slot in sorted(overrides.items())},
        "preserved_orphan_ports": {str(id): port for id, port in sorted(preserved.items())},
        "reclaimed_orphan_ports": {str(id): port for id, port in sorted(reclaimed.items())},
        "port_shortage": len(missing), "unallocated_node_ids": missing,
        "suggested_port_end": suggested_end if missing and suggested_end <= 65535 else None,
        "sync_target_node_ids": sync_targets,
    }
    plan["plan_revision"] = _digest([
        [(node.node_id, node.name) for node in nodes], public["cores"][core_id], names,
        {key: value for key, value in verified.items() if key.startswith(prefix)},
        sorted(selected), request.switch_to_explicit_only, request.include_direct,
        sorted(set(request.rebalance_node_ids)), route_overrides,
        plan,
    ])
    return plan


def _validate_state(raw: dict) -> dict:
    for key, entry in raw["verified_nodes"].items():
        NodeKey.parse(key)
        if (type(entry["port"]) is not int or not 1 <= entry["port"] <= 65535
                or not isinstance(entry["target_fingerprint"], str) or len(entry["target_fingerprint"]) != 64):
            raise ValueError("invalid verified binding")
        datetime.fromisoformat(entry["verified_at"])
    job = raw["active_job"]
    if job is not None and (
        not isinstance(job["job_id"], str) or not isinstance(job["state"], str)
        or not isinstance(job["core_id"], str) or "prior_task_center_state" not in job
    ):
        raise ValueError("invalid binding job")
    return raw


class BindingState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.value = {"verified_nodes": {}, "active_job": None}
        if path.exists() or last_good_config_path(path).exists():
            self.value = load_json_config(path, _validate_state).value

    @property
    def verified(self) -> dict:
        return self.value["verified_nodes"]

    @property
    def job(self) -> dict | None:
        return self.value["active_job"]

    def save(self, **changes) -> None:
        value = {**self.value, **changes}
        write_json_with_last_good(value, self.path)
        self.value = value

    def retain_nodes(self, node_keys) -> None:
        keep = set(node_keys)
        if self.verified.keys() - keep:
            self.save(verified_nodes={key: value for key, value in self.verified.items() if key in keep})


_TERMINAL = {"completed", "failed", "cancelled"}


class ProxyBindingService:
    def __init__(self, state: BindingState, get_config, get_registry, get_task_center, config_lock, apply, broadcast,
                 ops):
        self.state = state
        self.get_config = get_config
        self.get_registry = get_registry
        self.get_task_center = get_task_center
        self.config_lock = config_lock
        self.apply = apply
        self.broadcast = broadcast
        self.ops = ops

    def _core(self, core_id: str, *, configured: bool = True) -> CoreProxyConfig | None:
        config = self.get_config()
        if not any(core.id == core_id for core in config.cores):
            raise HTTPException(404, "unknown Core")
        core = config.proxy.cores.get(core_id)
        if configured and core is None:
            raise HTTPException(409, "proxy gateway is not configured")
        return core

    def _connection(self, core_id: str):
        conn = self.get_registry().connections.get(core_id)
        if conn is None or not self.get_registry().is_current_connection(conn):
            raise HTTPException(503, "Core is offline")
        if conn.capabilities.get("test_mode") or not self.ops._supports(conn, "proxy_bind"):
            raise HTTPException(409, "Core does not support Shadowsocks provisioning")
        return conn

    async def _preflight(self, core_id: str) -> dict | None:
        try:
            self._connection(core_id)
            result = await self.ops.inspect(core_id)
        except HTTPException:
            return None
        state, status, _ = live_proxy_status(core_id, self.get_registry())
        return {
            "ok": result["records_status"]["ok"] and not result["pending_recovery"],
            "list2_ok": True, "list2_error": None, "running_instances": result["running_instances"],
            "records_status": result["records_status"],
            "recovery_state": {"pending": result["pending_recovery"], "conflict": result["launch_gate"] == "conflict",
                               "node_id": result.get("legacy_node_id"), "job_id": None, "error": None},
            "gateway_status": {**{key: status.get(key) for key in
                                  ("active_config_version", "desired_config_version", "restart_required",
                                   "last_apply_error", "config_error")}, "state": state},
        }

    def _plan(self, core_id: str, body: BindingRequest, sample: dict | None = None) -> dict:
        self._core(core_id)
        occupied = None if not sample or not sample["list2_ok"] else {
            entry["node_id"] for entry in sample["running_instances"]
        }
        tombstones = frozenset(
            identity.node_id for key in self.get_task_center().node_tombstones
            if (identity := NodeKey.parse(key)).core_id == core_id
        )
        try:
            return plan_bindings(
                self.get_config(), core_id, body, self.state.verified, running=occupied, tombstone_ids=tombstones,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    def _commit_plan(self, core_id: str, body: BindingCommit, sample: dict | None = None) -> dict:
        plan = self._plan(core_id, body, sample)
        if plan["plan_revision"] != body.plan_revision:
            raise HTTPException(409, "binding plan revision changed")
        if plan["conflicts"] or plan["port_shortage"]:
            raise HTTPException(409, {
                "message": "binding plan cannot be applied", "conflicts": plan["conflicts"],
                "port_shortage": plan["port_shortage"], "suggested_port_end": plan["suggested_port_end"],
            })
        return plan

    async def sync(self, core_id: str, body: BindingCommit) -> dict:
        self._core(core_id)
        self._connection(core_id)
        if body.mode == "routes_only":
            raise HTTPException(422, "use bindings/routes for a route-only update")
        self.get_task_center().check_maintenance_admission()
        sample = await self._preflight(core_id)
        if sample is None:
            raise HTTPException(503, "Core did not acknowledge the binding preflight")
        if sample["recovery_state"]["pending"]:
            raise HTTPException(409, "Core has unfinished binding recovery")
        if not sample["records_status"]["ok"]:
            raise HTTPException(409, {"message": "boot script records cannot be protected",
                                      "errors": sample["records_status"]["errors"]})
        async with self.config_lock:
            self.get_task_center().check_maintenance_admission()
            self._connection(core_id)
            core = self._core(core_id)
            plan = self._commit_plan(core_id, body, sample)
            if not plan["ss_client_host"] or not core.shadowsocks.password:
                raise HTTPException(422, "ss_client_host and a Shadowsocks password are required")
            if not core.enabled:
                raise HTTPException(409, "proxy gateway is disabled")
            self.get_task_center().require_no_maintenance(core_id=core_id)
            changes = {
                key: plan[key] for key in ("node_ports", "slot_overrides", "ss_client_host", "allocation_strategy")
            }
            keys = [f"{core_id}:{node_id}" for node_id in plan["sync_target_node_ids"]]
            binding_parameters = None
            if keys:
                previous_values = {key: deepcopy(getattr(core, key)) for key in changes}
                planned_core = replace(core, **changes)
                current_config = self.get_config()
                planned_config = replace(current_config, proxy=replace(
                    current_config.proxy,
                    cores={**current_config.proxy.cores, core_id: planned_core},
                ))
                binding_parameters = self._parameters_for(core_id, keys, planned_core, planned_config)
            await self.apply(core_id, changes)
            if keys:
                try:
                    self.ops.enqueue("proxy_bind", {core_id: keys},
                                     {"by_core": {core_id: binding_parameters}})
                except BaseException:
                    await self.apply(core_id, previous_values)
                    raise
        await self.broadcast()
        return {"ok": True, "job": self.job(core_id)}

    async def routes(self, core_id: str, body: BindingCommit) -> dict:
        if body.ss_client_host is not None or body.mode == "ports_only":
            raise HTTPException(422, "bindings/routes accepts only route changes")
        async with self.config_lock:
            self.get_task_center().require_no_maintenance()
            core = self._core(core_id)
            if body.mode != "routes_only":
                raise HTTPException(409, "binding plan revision changed")
            plan = self._commit_plan(core_id, body)
            overrides = plan["slot_overrides"]
            updated = sorted(int(port) for port in overrides.keys() | core.slot_overrides.keys()
                             if overrides.get(port) != core.slot_overrides.get(port))
            await self.apply(core_id, {key: plan[key] for key in ("slot_overrides", "allocation_strategy")})
            version = gateway_config_version(build_core_gateway_payload(self.get_config(), core_id, "pending"))
        await self.broadcast()
        gateway_applied = await self._gateway_ready(core_id, version)
        return {"ok": True, "updated_ports": updated, "route_change_count": len(updated),
                "allocation_strategy": plan["allocation_strategy"], "gateway_applied": gateway_applied,
                "route_overrides_effective": plan["allocation_strategy"] != "legacy_modulo",
                "tcp_notice": "已有 TCP 连接沿用原线路，新连接使用新线路。"}

    async def _gateway_ready(self, core_id: str, version: str) -> bool:
        loop = asyncio.get_running_loop()
        until = loop.time() + 1.5
        while True:
            registry = self.get_registry()
            core = self.get_config().proxy.cores.get(core_id)
            conn = registry.connections.get(core_id)
            if (not core or not core.enabled or conn is None or not registry.is_current_connection(conn)
                    or conn.capabilities.get("test_mode") or conn.capabilities.get("proxy_gateway") is not True):
                return False
            state, status, stale = live_proxy_status(core_id, registry)
            if (not stale and state == "running" and not status.get("restart_required")
                    and not status.get("last_apply_error") and not status.get("config_error")
                    and status.get("active_config_version") == version):
                return True
            remaining = until - loop.time()
            if state == "disabled" or remaining <= 0:
                return False
            await asyncio.sleep(min(0.5, remaining))

    def parameters(self, core_id: str, keys: list[str]) -> dict:
        core = self._core(core_id)
        if not core.enabled or not core.ss_client_host or not core.shadowsocks.password:
            raise HTTPException(409, "proxy gateway or Shadowsocks client configuration unavailable")
        return self._parameters_for(core_id, keys, core, self.get_config())

    @staticmethod
    def _parameters_for(core_id: str, keys: list[str], core: CoreProxyConfig, config: AppConfig) -> dict:
        if not core.enabled or not core.ss_client_host or not core.shadowsocks.password:
            raise HTTPException(409, "proxy gateway or Shadowsocks client configuration unavailable")
        version = gateway_config_version(build_core_gateway_payload(config, core_id, "pending"))
        bindings = {}
        for key in keys:
            node_id = str(NodeKey.parse(key).node_id)
            if node_id not in core.node_ports:
                raise HTTPException(409, "target node has no proxy port")
            port = core.node_ports[node_id]
            bindings[node_id] = {"port": port, "ss_client_host": core.ss_client_host,
                                 "expected_method": core.shadowsocks.method,
                                 "expected_password_fingerprint": password_fingerprint(core),
                                 "expected_gateway_version": version}
        return {"bindings": bindings}

    def gateway_matches(self, core_id: str, version: str) -> bool:
        state, status, stale = live_proxy_status(core_id, self.get_registry())
        return (not stale and state == "running" and not status.get("restart_required")
                and not status.get("last_apply_error") and not status.get("config_error")
                and status.get("active_config_version") == version)

    def record_result(self, job: dict, item: dict) -> None:
        result = item["result"]
        key = item["target_key"]
        node = NodeKey.parse(key)
        core = self.get_config().proxy.cores.get(node.core_id)
        binding = job["params"]["by_core"][node.core_id]["bindings"][str(node.node_id)]
        port = binding["port"]
        fingerprint = _digest([node.core_id, node.node_id, binding["ss_client_host"], port,
                               binding["expected_method"], binding["expected_password_fingerprint"]])
        previous = self.state.verified.get(key)
        if result.get("ok") or result.get("database_verified"):
            if core is None or core.node_ports.get(str(node.node_id)) != port or not any(
                    entry.core_id == node.core_id and entry.node_id == node.node_id for entry in self.get_config().nodes):
                return
            if not previous or previous["target_fingerprint"] != fingerprint:
                self.state.save(verified_nodes={**self.state.verified, key: {
                    "port": port, "target_fingerprint": fingerprint, "verified_at": item["updated_at"],
                }})
        elif previous and (result.get("recovery_required") or result.get("database_replacement_failed")):
            self.state.save(verified_nodes={node_key: entry for node_key, entry in self.state.verified.items()
                                            if node_key != key})

    async def recover(self, core_id: str) -> dict:
        self._core(core_id, configured=False)
        job = self.job(core_id)
        if job and job["state"] == "recovery_required" and self.ops.store.get(job["job_id"]):
            result = await self.ops.recover(job["job_id"], "all")
        else:
            result = await self.ops.recover_core(core_id)
            legacy = self.state.job
            if legacy and legacy["core_id"] == core_id and not result["pending_recovery"]:
                self.state.save(active_job={**legacy, "state": "cancelled", "recovery_required": False,
                                            "error": None, "target_node_id": None})
        return {**result, "job": self.job(core_id)}

    def job(self, core_id: str) -> dict | None:
        self._core(core_id, configured=False)
        jobs = self.ops.store.list(core_id=core_id, kind="proxy_bind", limit=1)["items"]
        if not jobs:
            legacy = self.state.job
            if legacy and legacy["core_id"] == core_id:
                return legacy if legacy["state"] in _TERMINAL else {
                    **legacy, "state": "recovery_required", "recovery_required": True,
                }
            return None
        job = self.ops.store.get(jobs[0]["id"])
        items = job["items"]
        current = next((item for item in items if item["state"] == "recovery_required"), None)
        current = current or next((item for item in items if item["state"] == "running"), None)
        status = job["status"]
        if status == "succeeded":
            status = "completed"
        elif status in {"queued", "running"} and any(
                item.get("wait_reason") in {"awaiting_slot", "host_draining"} for item in items):
            status = "waiting_for_slot"
        elif current:
            status = ("recovery_required" if status == "recovery_required" or
                      current["wait_reason"] == "awaiting_reconciliation" else "provisioning")
        elif status in {"queued", "running"}:
            status = "running"
        by_node = job["params"]["by_core"][core_id]["bindings"]
        results = []
        for item in items:
            if item["result"] is None and not item["error_code"]:
                continue
            node = NodeKey.parse(item["target_key"]).node_id
            results.append({"node_id": node, "port": by_node[str(node)]["port"],
                            "ok": item["state"] == "succeeded", "error": item["error_message"]})
        occupancy = self.ops.admission.compute_occupancy()
        running = []
        for key in sorted(occupancy.regular):
            node = self.get_task_center().nodes.get(key)
            identity = NodeKey.parse(key)
            running.append({"node_key": key, "core_id": identity.core_id, "node_id": identity.node_id,
                            "managed": node is not None,
                            "death_time": node.death_time.isoformat() if node and node.death_time else None})
        return {"job_id": job["id"], "core_id": core_id, "state": status,
                "prior_task_center_state": self.get_task_center().lifecycle_state,
                "sync_target_node_ids": [NodeKey.parse(item["target_key"]).node_id for item in items],
                "target_node_id": NodeKey.parse(current["target_key"]).node_id if current else None,
                "results": results, "recovery_required": status == "recovery_required",
                "error": next((item["error_message"] for item in items if item["error_message"]), None),
                "running_business_nodes": running, "occupied_count": len(occupancy.regular),
                "unavailable_core_ids": self.ops.admission.unavailable_cores(),
                "created_at": job["created_at"],
                "updated_at": max(item["updated_at"] for item in items) if items else job["updated_at"]}

    def summary(self, core_id: str) -> dict:
        config = self.get_config()
        core = config.proxy.cores.get(core_id)
        counts = Counter()
        unpinned = 0
        if core:
            for node in config.nodes:
                if node.core_id != core_id:
                    continue
                port = core.node_ports.get(str(node.node_id))
                state = ("unmapped" if port is None else
                         node_binding_state(self.state.verified, core, core_id, node.node_id, port)["sync_state"])
                counts[state] += 1
                if port is not None and str(port) not in core.slot_overrides:
                    unpinned += 1
        job = self.job(core_id)
        return {
            "mapped_node_count": counts["synced"] + counts["unsynced"] + counts["needs_sync"],
            "unmapped_node_count": counts["unmapped"], "synced_node_count": counts["synced"],
            "unsynced_node_count": counts["unsynced"], "needs_sync_node_count": counts["needs_sync"],
            "unpinned_route_count": unpinned,
            "active_job": job if job and job["state"] not in _TERMINAL else None,
        }


def make_binding_router(get_service) -> APIRouter:
    router = APIRouter(prefix="/proxy/cores/{core_id}")

    @router.post("/bindings/preview")
    async def preview(core_id: str, body: BindingRequest) -> dict:
        service = get_service()
        service._core(core_id)
        sample = None if body.mode == "routes_only" else await service._preflight(core_id)
        return service._plan(core_id, body, sample)

    @router.get("/bindings/preflight")
    async def preflight(core_id: str) -> dict:
        service = get_service()
        service._core(core_id, configured=False)
        service._connection(core_id)
        sample = await service._preflight(core_id)
        if sample is None:
            raise HTTPException(503, "Core did not acknowledge the binding preflight")
        return sample

    @router.post("/bindings/sync", status_code=202)
    async def sync(core_id: str, body: BindingCommit) -> dict:
        return await get_service().sync(core_id, body)

    @router.put("/bindings/routes")
    async def routes(core_id: str, body: BindingCommit) -> dict:
        return await get_service().routes(core_id, body)

    @router.get("/bindings/job")
    async def job(core_id: str) -> dict:
        return {"job": get_service().job(core_id)}

    @router.post("/bindings/resume")
    async def resume(core_id: str) -> dict:
        service = get_service()
        job = service.job(core_id)
        if not job or job["state"] != "waiting_for_slot":
            raise HTTPException(409, "binding job is not waiting for a slot")
        service.ops.admission.changed.set()
        return {"ok": True, "job": job}

    @router.post("/bindings/cancel")
    async def cancel(core_id: str) -> dict:
        service = get_service()
        job = service.job(core_id)
        if not job or job["state"] not in {"running", "provisioning", "waiting_for_slot"}:
            raise HTTPException(409, "no cancellable binding job")
        service.ops.cancel(job["job_id"])
        return {"ok": True, "job": service.job(core_id)}

    @router.post("/bindings/recover")
    async def recover(core_id: str) -> dict:
        return await get_service().recover(core_id)

    @router.get("/line-metrics")
    async def line_metrics(core_id: str, days: int = Query(7, ge=1, le=90)) -> dict:
        service = get_service()
        config = service.get_config()
        core = service._core(core_id, configured=False)
        names = bound_egress_names(config, core) if core else {}
        counts = Counter()
        if core:
            slot_egresses = {slot.slot_id: slot.egress_id for slot in core.slots}
            for node in config.nodes:
                if node.core_id == core_id:
                    pinned = core.slot_overrides.get(str(core.node_ports.get(str(node.node_id))))
                    if pinned is not None:
                        counts[slot_egresses[pinned]] += 1
        rows = await asyncio.to_thread(service.get_task_center().metrics.get_proxy_line_metrics, core_id, days, counts, names)
        return {"core_id": core_id, "days": days, "lines": rows}

    return router
