"""Plan proxy bindings and coordinate one maintenance job across the console."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from ldplayer2_core.config import AppConfig
from ldplayer2_core.config_recovery import last_good_config_path, load_json_config, write_json_with_last_good
from ldplayer2_core.identity import NodeKey
from ldplayer2_core.logger import log
from ldplayer2_core.proxy_config import (
    CoreProxyConfig, build_core_gateway_payload, gateway_config_version, parse_ss_client_host,
    proxy_config_to_public_raw,
)
from ldplayer2_core.remote_commands import RemoteCoreError

from .proxy_service import bound_egress_names, live_proxy_status


class BindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["ports_and_routes", "ports_only", "routes_only"] = "ports_and_routes"
    ss_client_host: str | None = None
    switch_to_explicit_only: bool = False
    include_direct: bool = True
    rebalance_node_ids: list[PositiveInt] = Field(default_factory=list)
    route_overrides: dict[PositiveInt, str] = Field(default_factory=dict)
    node_ids: list[PositiveInt] | None = None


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
    def __init__(self, state: BindingState, get_config, get_registry, get_task_center, config_lock, apply, broadcast):
        self.state = state
        self.get_config = get_config
        self.get_registry = get_registry
        self.get_task_center = get_task_center
        self.config_lock = config_lock
        self.apply = apply
        self.broadcast = broadcast
        self.worker: asyncio.Task | None = None
        self.wake = asyncio.Event()
        self.cancel_requested = False

    def restore_guard(self) -> bool:
        job = self.state.job
        if not job or job["state"] in _TERMINAL:
            return False
        self._guard(job["core_id"], job.get("target_node_id"))
        if job["state"] != "recovery_required":
            self._update(state="recovery_required", recovery_required=True,
                         error="backend restarted before maintenance completed")
        return True

    async def shutdown(self) -> None:
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        if self.state.job and self.state.job["state"] not in _TERMINAL | {"recovery_required"}:
            self._update(state="recovery_required", error="backend shut down before maintenance completed")

    def _update(self, **changes) -> dict:
        if self.state.job and all(self.state.job.get(key) == value for key, value in changes.items()):
            return self.state.job
        job = {**(self.state.job or {}), **changes, "updated_at": datetime.now().isoformat()}
        self.state.save(active_job=job)
        return job

    def _guard(self, core_id: str, node_id: int | None = None) -> None:
        self.get_task_center().set_maintenance_guard(
            True, core_id=core_id, target_node_key=f"{core_id}:{node_id}" if node_id is not None else None,
        )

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
        if conn.capabilities.get("test_mode") or conn.capabilities.get("ss_provision_v1") is not True:
            raise HTTPException(409, "Core does not support Shadowsocks provisioning")
        return conn

    async def _preflight(self, core_id: str) -> dict | None:
        try:
            connection = self._connection(core_id)
            result = await self.get_registry().request(core_id, "ss_provision_preflight", timeout=10)
        except (HTTPException, RemoteCoreError):
            return None
        if self.get_registry().connections.get(core_id) is not connection:
            return None
        return result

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

    async def _finish(self, state: str, **changes) -> dict:
        job = self._update(state=state, recovery_required=False, **changes)
        tc = self.get_task_center()
        tc.set_maintenance_guard(False)
        if job["prior_task_center_state"] == "running":
            await tc.resume()
        return job

    async def sync(self, core_id: str, body: BindingCommit) -> dict:
        self._core(core_id)
        self._connection(core_id)
        if body.mode == "routes_only":
            raise HTTPException(422, "use bindings/routes for a route-only update")
        tc = self.get_task_center()
        tc.check_maintenance_admission()
        sample = await self._preflight(core_id)
        if sample is None:
            raise HTTPException(503, "Core did not acknowledge the binding preflight")
        if sample["recovery_state"]["pending"]:
            raise HTTPException(409, "Core has unfinished binding recovery")
        if not sample["records_status"]["ok"]:
            raise HTTPException(409, {"message": "boot script records cannot be protected",
                                      "errors": sample["records_status"]["errors"]})
        async with self.config_lock:
            tc.check_maintenance_admission()
            self._connection(core_id)
            core = self._core(core_id)
            plan = self._commit_plan(core_id, body, sample)
            if not plan["ss_client_host"] or not core.shadowsocks.password:
                raise HTTPException(422, "ss_client_host and a Shadowsocks password are required")
            if not core.enabled:
                raise HTTPException(409, "proxy gateway is disabled")
            self._guard(core_id)
            try:
                self._update(
                    job_id=uuid4().hex, core_id=core_id, state="preparing", prior_task_center_state=tc.lifecycle_state,
                    sync_target_node_ids=plan["sync_target_node_ids"], target_node_id=None, results=[],
                    recovery_required=False, error=None, running_business_nodes=[], occupied_count=0,
                    unavailable_core_ids=[], created_at=datetime.now().isoformat(),
                )
                await self.apply(core_id, {
                    key: plan[key] for key in ("node_ports", "slot_overrides", "ss_client_host", "allocation_strategy")
                })
            except BaseException:
                if self.state.job and self.state.job["state"] == "preparing":
                    self._update(state="failed", error="could not commit binding configuration")
                tc.set_maintenance_guard(False)
                raise
        try:
            await self.broadcast()
            async with asyncio.timeout(60):
                await tc.settle_for_maintenance()
        except asyncio.CancelledError:
            self._update(state="recovery_required", recovery_required=True, error="maintenance admission was interrupted")
            raise
        except Exception as error:
            self._update(state="recovery_required", recovery_required=True, error=f"admission failed ({type(error).__name__})")
            raise HTTPException(409, "maintenance admission did not settle") from error
        self.cancel_requested = False
        job = self._update(state="running")
        self.worker = asyncio.create_task(self._run(core_id, plan))
        return {"ok": True, "job": job}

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
        gateway_applied = await self._gateway_ready(core_id, version, timeout=1.5, maintenance=False)
        return {"ok": True, "updated_ports": updated, "route_change_count": len(updated),
                "allocation_strategy": plan["allocation_strategy"], "gateway_applied": gateway_applied,
                "route_overrides_effective": plan["allocation_strategy"] != "legacy_modulo",
                "tcp_notice": "已有 TCP 连接沿用原线路，新连接使用新线路。"}

    async def _gateway_ready(
        self, core_id: str, version: str, *, timeout: float = 10, maintenance: bool = True,
    ) -> bool:
        loop = asyncio.get_running_loop()
        until = loop.time() + timeout
        while True:
            registry = self.get_registry()
            if not maintenance:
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
            if (self.cancel_requested if maintenance else state == "disabled") or remaining <= 0:
                return False
            await asyncio.sleep(min(0.5, remaining))

    async def _occupancy(self, target_core_id: str) -> tuple[set[str], list[str], dict | None]:
        tc, registry = self.get_task_center(), self.get_registry()
        cores = {target_core_id, *(node.core_id for node in self.get_config().nodes), *registry.connections}
        cores.update(NodeKey.parse(key).core_id for key in tc.node_tombstones)
        connections = dict(registry.connections)
        core_ids = sorted(core_id for core_id in cores if not (
            core_id != target_core_id and core_id in connections and connections[core_id].capabilities.get("test_mode")
        ))
        samples = await asyncio.gather(*(self._preflight(core_id) for core_id in core_ids))
        occupied = {key for key, node in tc.nodes.items() if node.status}
        occupied.update(key for key, tombstone in tc.node_tombstones.items() if tombstone.requires_quit)
        occupied.update(key for key, actor in tc.actors.items() if actor.launch_in_flight or actor.state.value == "rebooting")
        unknown = set(registry.connections) - connections.keys()
        for core_id, sample in zip(core_ids, samples):
            if (sample is None or not sample["list2_ok"]
                    or registry.connections.get(core_id) is not connections.get(core_id)):
                unknown.add(core_id)
                continue
            occupied.update(f"{core_id}:{entry['node_id']}" for entry in sample["running_instances"])
        return occupied, sorted(unknown), samples[core_ids.index(target_core_id)]

    async def _run(self, core_id: str, plan: dict) -> None:
        try:
            core = self._core(core_id)
            tc = self.get_task_center()
            version = gateway_config_version(build_core_gateway_payload(self.get_config(), core_id, "pending"))
            for node_id in plan["sync_target_node_ids"]:
                key = f"{core_id}:{node_id}"
                while not self.cancel_requested:
                    if not await self._gateway_ready(core_id, version):
                        if self.cancel_requested:
                            break
                        await self._finish("failed", error="gateway is not running with the required configuration")
                        return
                    occupied, unknown, sample = await self._occupancy(core_id)
                    if sample and sample["recovery_state"]["pending"]:
                        self._guard(core_id, sample["recovery_state"]["node_id"])
                        self._update(state="recovery_required", recovery_required=True,
                                     target_node_id=sample["recovery_state"]["node_id"], error="Core requires binding recovery")
                        return
                    if not unknown and key not in occupied and len(occupied) < tc.runtime.max_running_nodes:
                        break
                    running = []
                    for identity in sorted(occupied):
                        node = tc.nodes.get(identity)
                        parsed = NodeKey.parse(identity)
                        running.append({"node_key": identity, "core_id": parsed.core_id, "node_id": parsed.node_id,
                                        "managed": node is not None,
                                        "death_time": node.death_time.isoformat() if node and node.death_time else None})
                    self._update(state="waiting_for_slot", occupied_count=len(occupied), unavailable_core_ids=unknown,
                                 running_business_nodes=running)
                    try:
                        await asyncio.wait_for(self.wake.wait(), 5)
                    except TimeoutError:
                        pass
                    self.wake.clear()
                if self.cancel_requested:
                    break
                self._guard(core_id, node_id)
                job = self._update(state="provisioning", target_node_id=node_id, running_business_nodes=[],
                                   unavailable_core_ids=[], occupied_count=len(occupied))
                port = plan["node_ports"][str(node_id)]
                result = await self.get_registry().request(core_id, "ss_provision_node", {
                    "job_id": job["job_id"], "node_id": node_id, "port": port,
                    "ss_client_host": core.ss_client_host, "expected_method": core.shadowsocks.method,
                    "expected_password_fingerprint": password_fingerprint(core), "expected_gateway_version": version,
                }, timeout=180)
                item = {"node_id": node_id, "port": port, "ok": result["ok"], "error": result.get("error")}
                results = [*job["results"], item]
                if result["ok"] or result.get("database_verified"):
                    verified = {**self.state.verified, key: {
                        "port": port, "target_fingerprint": target_fingerprint(core_id, node_id, core, core.ss_client_host, port),
                        "verified_at": datetime.now().isoformat(),
                    }}
                    self.state.save(verified_nodes=verified, active_job={**self.state.job, "results": results})
                elif (result.get("recovery_required") or result.get("database_replacement_failed")) and key in self.state.verified:
                    verified = self.state.verified.copy()
                    del verified[key]
                    self.state.save(verified_nodes=verified)
                if result.get("recovery_required"):
                    self._update(state="recovery_required", recovery_required=True, results=results, error=item["error"])
                    return
                self._guard(core_id)
                self._update(state="running", target_node_id=None, results=results)
            failed = any(not item["ok"] for item in self.state.job["results"])
            await self._finish("cancelled" if self.cancel_requested else "failed" if failed else "completed")
        except asyncio.CancelledError:
            self._update(state="recovery_required", recovery_required=True, error="binding worker was cancelled")
            raise
        except Exception as error:
            if self.get_task_center().maintenance_active:
                self._update(state="recovery_required", recovery_required=True,
                             error=f"binding maintenance interrupted ({type(error).__name__})")
            else:
                log.error(f"TaskCenter could not resume after binding ({type(error).__name__})")

    async def recover(self, core_id: str) -> dict:
        self._core(core_id, configured=False)
        self._connection(core_id)
        tc = self.get_task_center()
        async with self.config_lock:
            job = self.state.job
            if ((self.worker and not self.worker.done()) or (
                tc.maintenance_active and (not job or job["core_id"] != core_id or job["state"] != "recovery_required")
            )):
                raise HTTPException(409, "another binding operation is active")
            if not tc.maintenance_active:
                tc.check_maintenance_admission()
                self._guard(core_id)
                self._update(job_id=uuid4().hex, core_id=core_id, state="recovering", target_node_id=None,
                             prior_task_center_state=tc.lifecycle_state, results=[], sync_target_node_ids=[],
                             running_business_nodes=[], unavailable_core_ids=[], occupied_count=0, error=None,
                             recovery_required=True, created_at=datetime.now().isoformat())
            else:
                self._update(state="recovering")
        try:
            async with asyncio.timeout(60):
                await tc.settle_for_maintenance()
            sample = await self._preflight(core_id)
            if sample is None:
                raise RemoteCoreError("Core recovery preflight could not be confirmed")
            if sample["recovery_state"]["node_id"] is not None:
                self._guard(core_id, sample["recovery_state"]["node_id"])
                self._update(target_node_id=sample["recovery_state"]["node_id"])
            result = await self.get_registry().request(core_id, "ss_provision_recover", timeout=60)
        except asyncio.CancelledError:
            self._update(state="recovery_required", recovery_required=True, error="recovery was interrupted")
            raise
        except Exception as error:
            self._update(state="recovery_required", recovery_required=True, error="Core recovery could not be confirmed")
            raise HTTPException(503, "Core recovery could not be confirmed") from error
        if not result["ok"]:
            self._update(state="recovery_required", recovery_required=True, error=result.get("error"))
            raise HTTPException(409, result.get("error") or "binding recovery is still required")
        job = await self._finish("cancelled", error=None, target_node_id=None)
        return {**result, "job": job}

    def job(self, core_id: str) -> dict | None:
        self._core(core_id, configured=False)
        job = self.state.job
        return job if job and job["core_id"] == core_id else None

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
        service.wake.set()
        return {"ok": True, "job": job}

    @router.post("/bindings/cancel")
    async def cancel(core_id: str) -> dict:
        service = get_service()
        job = service.job(core_id)
        if not job or job["state"] not in {"running", "provisioning", "waiting_for_slot"}:
            raise HTTPException(409, "no cancellable binding job")
        service.cancel_requested = True
        if job["state"] == "provisioning":
            service._update(state="recovery_required", recovery_required=True, error="provisioning was cancelled")
            service.worker.cancel()
        else:
            service.wake.set()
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
