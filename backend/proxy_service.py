from __future__ import annotations

from collections.abc import Callable, Iterable
import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import math
import json
import re
import time
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

from ldplayer2_core.config import AppConfig
from ldplayer2_core.proxy_config import (
    CoreProxyConfig, ProxyReceiverConfig, build_core_gateway_payload, gateway_config_version, proxy_config_to_public_raw,
)
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry
from ss2socks5.config import DDNS_SOURCE_ID_RE, ReceiverEndpointConfig
from ss2socks5.ddns_sender import ddns_auth_headers, ddns_endpoint, ddns_v2_request_body, parse_ddns_v2_response
from ss2socks5 import ddns_tcp
from ss2socks5.runtime_stats import summarize_tcp_traffic


class RestartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_instance_id: str = Field(min_length=1, max_length=128)
    target_config_version: str = Field(min_length=1, max_length=128)


class DisableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_seconds: float | None = Field(default=None, gt=0, le=1e15)
    reason: str = Field(default="", max_length=1024)


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["manual", "auto", "all"] = "all"
    reason: str = Field(default="", max_length=1024)


class RevokeSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(pattern=f"^{DDNS_SOURCE_ID_RE.pattern}$")


_WINDOWS = ("10m", "1h", "24h", "7d")
_EMPTY_WINDOW = {
    "samples": 0, "ok_samples": 0, "health_rate": None, "failure_rate": None, "avg_latency_ms": None,
    "p50_latency_ms": None, "p95_latency_ms": None, "tcp_health_rate": None,
    "udp_health_rate": None, "udp_avg_latency_ms": None,
}
_RUNTIME_FIELDS = (
    "instance_id", "pid", "started_at", "active_config_version", "desired_config_version",
    "restart_required_fields", "last_error", "last_apply_error", "control_error", "config_error",
    "monitor_degraded", "monitor_error", "stats", "routing_summary",
    "monitor_probe_round", "monitor_last_completed_at",
)
_EGRESS_HEALTH_STATES = ("healthy", "degraded", "unhealthy", "unknown", "unmonitored", "disabled")
_GATEWAY_STATES = ("starting", "disabled", "running", "offline", "error")
_GATEWAY_ERROR_FIELDS = ("last_apply_error", "config_error")
_ROUTE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _status(core_id: str, registry: RemoteCoreRegistry) -> tuple[dict, bool, bool, bool]:
    connection = registry.connections.get(core_id)
    online = connection is not None and registry.is_current_connection(connection)
    status = connection.proxy_status if online else None
    previous = registry.last_proxy_status_by_core.get(core_id, {})
    support = (
        connection.capabilities.get("proxy_gateway") is True and not connection.capabilities.get("test_mode")
        if online else bool(previous)
    )
    return status or previous, online, support, status is None


def live_proxy_status(core_id: str, registry: RemoteCoreRegistry) -> tuple[str, dict, bool]:
    status, online, _, stale = _status(core_id, registry)
    if not online or stale:
        return "offline", {}, True
    state = status.get("state")
    return (state if state in _GATEWAY_STATES else "offline"), status, False


def gateway_has_error(state: str, status: dict) -> bool:
    return state == "error" or any(status.get(key) for key in _GATEWAY_ERROR_FIELDS)


def proxy_ddns_state(core: CoreProxyConfig, snapshot) -> str:
    if not core.ddns.enabled:
        return "disabled"
    ddns = _object(snapshot)
    if ddns.get("last_error"):
        return "error"
    return "synced" if ddns.get("current_public_ip") else "pending"


def proxy_egress_statuses(status: dict) -> dict[str, dict]:
    entries = status.get("egresses")
    return {
        item["egress_id"]: item
        for item in entries
        if isinstance(item, dict) and isinstance(item.get("egress_id"), str)
    } if isinstance(entries, list) else {}


def bound_egress_names(config: AppConfig, core: CoreProxyConfig) -> dict[str, str]:
    bound = {slot.egress_id for slot in core.slots}
    return {item.id: item.name for item in (*config.proxy.egresses, *core.direct_egresses) if item.id in bound}


def _egress_monitored(egress: dict, core: CoreProxyConfig | None) -> bool:
    if type(monitored := egress.get("monitored")) is bool:
        return monitored
    return bool(core and core.enabled and core.monitor.enabled and any(
        slot.egress_id == egress.get("egress_id") and slot.enabled and slot.monitor_enabled
        and (slot.egress_type == "socks5" or core.monitor.probe_mode == "tcp_connect")
        for slot in core.slots
    ))


def resolve_egress_health_state(
    egress: dict, core: CoreProxyConfig | None, *, now: float | None = None,
) -> tuple[str, bool]:
    if any(egress.get(key) is True for key in ("disabled", "manual_disabled", "auto_disabled")):
        return "disabled", False
    state = egress.get("health_state")
    if state not in _EGRESS_HEALTH_STATES:
        is_direct = egress.get("egress_type") == "direct" or (core is not None and any(
            entry.id == egress.get("egress_id") for entry in core.direct_egresses
        ))
        if egress.get("last_ok") is True:
            state = "healthy"
        elif egress.get("last_ok") is False:
            state = "unhealthy"
        elif not _egress_monitored(egress, core):
            state = "unmonitored"
        else:
            state = "unknown"
    last_probe_at = egress.get("last_probe_at")
    stale_after = core.monitor.stale_after if core else 90.0
    if (
        state in ("healthy", "degraded", "unhealthy")
        and type(last_probe_at) in (int, float)
        and (time.time() if now is None else now) - last_probe_at > stale_after
    ):
        return "unknown", True
    return state, state == "unknown" and egress.get("sample_stale") is True


def _gateway_applied(core, state, status, stale, expected_version) -> bool:
    seen_at = status.get("last_seen_at")
    return (
        core.enabled and state == "running" and not stale and not status.get("restart_required")
        and not gateway_has_error(state, status) and status.get("active_config_version") == expected_version
        and isinstance(seen_at, str) and (datetime.now() - datetime.fromisoformat(seen_at)).total_seconds() <= 15
    )


def build_node_proxy_info(
    config: AppConfig, registry: RemoteCoreRegistry, core_id: str, node_id: int,
    verified: dict | None = None, expected_version: str | None = None,
    egress_statuses: dict[str, dict] | None = None, names: dict[str, str] | None = None,
    gateway: tuple[str, dict, bool, bool] | None = None,
) -> dict | None:
    core = config.proxy.cores.get(core_id)
    if core is None or (port := core.node_ports.get(str(node_id))) is None:
        return None

    if gateway is None:
        state, status, stale = live_proxy_status(core_id, registry)
        expected_version = expected_version or gateway_config_version(build_core_gateway_payload(config, core_id, "pending"))
        applied = _gateway_applied(core, state, status, stale, expected_version)
    else:
        state, status, stale, applied = gateway
    route = _object(_object(status.get("port_routes")).get(str(port))) if core.enabled and state == "running" else {}
    ids = {
        key: value if isinstance(value := route.get(key), str) and _ROUTE_ID.fullmatch(value) else None
        for key in ("primary_slot_id", "primary_egress_id", "active_egress_id")
    }
    active_id = ids["active_egress_id"]
    active_type = route.get("active_egress_type")
    if active_id is None or active_type not in ("direct", "socks5"):
        active_type = None
    egress = (egress_statuses if egress_statuses is not None else proxy_egress_statuses(status)).get(active_id, {})
    health, sample_stale = resolve_egress_health_state(
        {**egress, "egress_id": active_id, "egress_type": active_type}, core,
    )
    last_ok = egress.get("last_ok")
    last_tcp_ok = egress.get("last_tcp_ok")
    latency = egress.get("last_latency_ms")
    names = names if names is not None else bound_egress_names(config, core)
    pinned_id = core.slot_overrides.get(str(port))
    pinned = next((slot for slot in core.slots if slot.slot_id == pinned_id), None)
    from .proxy_binding import node_binding_state

    if not core.enabled:
        health = "disabled"
    elif state != "running":
        health = "offline"
    elif not route:
        health = "unknown"
    elif active_id is None:
        health = "unavailable"
    elif health == "unmonitored":
        health = "direct" if active_type == "direct" else "unknown"
    return {
        "port": port, "gateway_enabled": core.enabled, "gateway_state": state, "status_stale": stale,
        **ids,
        "primary_egress_name": names.get(ids["primary_egress_id"]),
        "active_egress_name": names.get(active_id),
        "active_egress_type": active_type,
        "is_fallback": active_id is not None and route.get("is_fallback") is True,
        "unavailable_reason": "no_available_egress" if route.get("unavailable_reason") == "no_available_egress" else None,
        "health_state": health,
        "health_reason": "sample_stale" if sample_stale else egress.get("health_reason"),
        "sample_stale": sample_stale,
        "last_ok": last_ok if type(last_ok) is bool else None,
        "last_tcp_ok": last_tcp_ok if type(last_tcp_ok) is bool else None,
        "last_latency_ms": latency if type(latency) in (int, float) else None,
        **{key: egress.get(key) for key in ("last_tcp_rtt_ms", "last_udp_ok", "last_udp_rtt_ms")},
        **node_binding_state(verified or {}, core, core_id, node_id, port),
        "pinned_slot_id": pinned_id, "pinned_egress_id": pinned.egress_id if pinned else None,
        "pinned_egress_name": names.get(pinned.egress_id) if pinned else None,
        "allocation_strategy": core.allocation_strategy, "gateway_applied": applied,
    }


def attach_nodes_proxy_info(
    nodes: list[dict], config: AppConfig, registry: RemoteCoreRegistry, verified: dict | None = None,
) -> list[dict]:
    cached = {}
    for core_id, core in config.proxy.cores.items():
        if not core.node_ports:
            continue
        version = gateway_config_version(build_core_gateway_payload(config, core_id, "pending"))
        state, status, stale = live_proxy_status(core_id, registry)
        applied = _gateway_applied(core, state, status, stale, version)
        cached[core_id] = dict(egress_statuses=proxy_egress_statuses(status), names=bound_egress_names(config, core),
                               gateway=(state, status, stale, applied))
    return [
        {**node, "proxy": build_node_proxy_info(
            config, registry, node["core_id"], node["node_id"], verified, **cached.get(node["core_id"], {}),
        )}
        for node in nodes
    ]


def build_dashboard_proxy_summary(config: AppConfig, registry: RemoteCoreRegistry) -> dict:
    summary = dict.fromkeys((
        "configured_cores", "enabled_cores", "running_cores", "offline_or_error_cores",
        "restart_required_cores", "active_connections", "egress_total", "egress_monitored_total", "egress_healthy",
        "egress_unhealthy", "egress_disabled", "egress_degraded", "egress_unmonitored", "ddns_error_cores",
    ), 0)
    summary["configured_cores"] = len(config.proxy.cores)
    for core_id, core in config.proxy.cores.items():
        if not core.enabled:
            continue
        summary["enabled_cores"] += 1
        state, status, stale = live_proxy_status(core_id, registry)
        error = gateway_has_error(state, status)
        summary["running_cores"] += state == "running" and not error
        summary["offline_or_error_cores"] += state == "offline" or error
        if stale:
            continue
        summary["restart_required_cores"] += bool(status.get("restart_required") or status.get("code_update_pending"))
        summary["ddns_error_cores"] += proxy_ddns_state(core, status.get("ddns")) == "error"
        stats = _object(status.get("stats"))
        for key in ("tcp_active", "udp_sessions_active"):
            count = stats.get(key)
            if type(count) is int and count >= 0:
                summary["active_connections"] += count
        for egress in proxy_egress_statuses(status).values():
            summary["egress_total"] += 1
            health, _ = resolve_egress_health_state(egress, core)
            summary["egress_monitored_total"] += health != "disabled" and _egress_monitored(egress, core)
            if health != "unknown":
                summary[f"egress_{health}"] += 1
    return summary


@dataclass
class _ProxyBaseline:
    state: str | None = None
    errors: dict[str, bool] = field(default_factory=dict)
    gateway_failed: bool = False
    monitor_degraded: bool | None = None
    ddns_state: str | None = None
    egresses: dict[str, dict[str, bool | str]] = field(default_factory=dict)


class ProxyStatusObserver:
    def __init__(self, record_event: Callable[..., None], request_evaluate: Callable[[str], None]) -> None:
        self._record_event = record_event
        self._request_evaluate = request_evaluate
        self._baselines: dict[str, _ProxyBaseline] = {}

    def prune(self, config: AppConfig) -> None:
        for core_id, baseline in list(self._baselines.items()):
            core = config.proxy.cores.get(core_id)
            if core is None or not core.enabled:
                del self._baselines[core_id]
            else:
                if not core.ddns.enabled:
                    baseline.ddns_state = None
                bound = {slot.egress_id for slot in core.slots}
                for egress_id in baseline.egresses.keys() - bound:
                    del baseline.egresses[egress_id]

    def observe(self, config: AppConfig, core_id: str, status: dict | None) -> None:
        core = config.proxy.cores.get(core_id)
        if core is None or not core.enabled:
            self._baselines.pop(core_id, None)
            return
        if status is None and core_id not in self._baselines:
            return
        baseline = self._baselines.get(core_id)
        first = baseline is None
        if baseline is None:
            baseline = self._baselines[core_id] = _ProxyBaseline()
        status = {"state": "offline"} if status is None else status
        state = status.get("state")
        if state not in _GATEWAY_STATES:
            state = None
        wake = False

        def emit(action: str, severity: str = "info", **payload) -> None:
            nonlocal wake
            if not first:
                self._record_event(
                    category="proxy", action=action, severity=severity, core_id=core_id,
                    message=f"proxy {action} on Core {core_id}", payload={"core_id": core_id, **payload},
                )
                wake |= severity != "info"

        had_gateway_failure = baseline.gateway_failed
        errors = {key: bool(status[key]) for key in _GATEWAY_ERROR_FIELDS if key in status}
        if (state == "error" and baseline.state != "error") or any(
            value and not baseline.errors.get(key) for key, value in errors.items()
        ):
            emit("gateway_error", "critical", gateway_state=state or baseline.state or "offline")
            baseline.gateway_failed = True
        baseline.errors.update(errors)
        if state == "running" and had_gateway_failure and not any(baseline.errors.values()):
            emit("gateway_recovered", gateway_state=state)
            baseline.gateway_failed = False
        if state == "offline" and baseline.state not in (None, "offline"):
            if baseline.state == "running":
                emit("gateway_offline", "warning", gateway_state=state)
            wake = True
        elif state == "running" and baseline.state == "offline":
            emit("gateway_online", gateway_state=state)
        if state is not None:
            baseline.state = state

        degraded = status.get("monitor_degraded")
        if type(degraded) is bool:
            if baseline.monitor_degraded is not None and degraded != baseline.monitor_degraded:
                if degraded:
                    emit("monitor_degraded", "warning")
                else:
                    emit("monitor_recovered")
            baseline.monitor_degraded = degraded

        ddns = _object(status.get("ddns"))
        if core.ddns.enabled and "last_error" in ddns:
            ddns_state = proxy_ddns_state(core, ddns)
            if ddns_state == "error" and baseline.ddns_state not in (None, "error"):
                emit("ddns_failed", "warning")
            elif ddns_state == "synced" and baseline.ddns_state == "error":
                emit("ddns_recovered")
            if ddns_state != "pending" or baseline.ddns_state != "error":
                baseline.ddns_state = ddns_state

        names = bound_egress_names(config, core)
        for egress_id, egress in proxy_egress_statuses(status).items():
            if egress_id not in names:
                continue
            known = baseline.egresses.setdefault(egress_id, {})
            payload = {"egress_id": egress_id, "egress_name": names[egress_id]}
            for key, disabled, recovered, severity in (
                ("auto_disabled", "egress_auto_disabled", "egress_auto_recovered", "warning"),
                ("manual_disabled", "egress_manual_disabled", "egress_manual_released", "info"),
            ):
                value = egress.get(key)
                if type(value) is bool:
                    if key in known and value != known[key]:
                        if value:
                            emit(disabled, severity, **payload)
                        else:
                            emit(recovered, **payload)
                    known[key] = value
            health, _ = resolve_egress_health_state(egress, core)
            wake |= health == "unhealthy" and known.get("health_state") != "unhealthy"
            known["health_state"] = health
        if wake:
            self._request_evaluate("proxy_status")


def _summary(core_id: str, name: str, config: AppConfig, snapshot: tuple[dict, bool, bool, bool]) -> dict:
    status, online, support, stale = snapshot
    core = config.proxy.cores.get(core_id)
    stats = _object(status.get("stats"))
    egresses = proxy_egress_statuses(status)
    health_counts = dict.fromkeys(_EGRESS_HEALTH_STATES, 0)
    monitored_total = 0
    for egress in egresses.values():
        health, _ = resolve_egress_health_state(egress, core)
        health_counts[health] += 1
        monitored_total += health != "disabled" and _egress_monitored(egress, core)
    ddns = status.get("ddns", {})
    tcp, udp = stats.get("tcp_active", 0), stats.get("udp_sessions_active", 0)
    tcp = tcp if type(tcp) is int and tcp >= 0 else 0
    udp = udp if type(udp) is int and udp >= 0 else 0
    pending = bool(status.get("code_update_pending"))
    return {
        "core_id": core_id, "name": name, "core_online": online, "proxy_gateway_supported": support,
        "configured": core is not None, "enabled": core.enabled if core else False,
        "gateway_state": status.get("state", "offline" if core else "not_configured"),
        "status_stale": stale, "last_seen_at": status.get("last_seen_at"),
        "tcp_active": tcp, "udp_sessions_active": udp, "active_connections": tcp + udp,
        "egress_health": {"total": len(egresses), "monitored_total": monitored_total, **health_counts},
        "restart_required": bool(status.get("restart_required")) or pending,
        "code_update_pending": pending,
        "ddns": {
            "enabled": core.ddns.enabled if core else False,
            "current_public_ip": ddns.get("current_public_ip"), "last_checked_at": ddns.get("last_checked_at"),
            "last_error": ddns.get("last_error"),
            "state": proxy_ddns_state(core, ddns) if core else "disabled",
        },
    }


def _public_runtime(value):
    # The IPC protocol has no credentials in its status. Filter fields on the WS boundary
    # too, so a Core that reports extra runtime fields cannot publish raw config objects.
    if isinstance(value, dict):
        return {
            key: _public_runtime(item) for key, item in value.items()
            if key.lower() not in {"password", "username", "token", "secret", "authorization"}
        }
    if isinstance(value, list):
        return [_public_runtime(item) for item in value]
    return value


def _ddns_receivers(status: dict) -> dict:
    return _object(_object(status.get("ddns")).get("receivers"))


def _public_sources(value) -> dict[str, str] | None:
    if isinstance(value, dict):
        return {str(key): ip for key, ip in value.items() if isinstance(ip, str)}
    return None


def _receiver_v2_endpoints(receivers: Iterable[ProxyReceiverConfig]) -> dict[str, str]:
    return {
        receiver.id: ddns_endpoint(ReceiverEndpointConfig(**asdict(receiver)))
        for receiver in receivers
        if receiver.protocol_version == 2 and receiver.host.strip() and receiver.ddns_api_port_wan is not None
    }


def _matching_revocation(revocations: dict, receiver_id: str, endpoint: str | None) -> dict:
    receipt = revocations.get(receiver_id, {})
    if endpoint is not None and receipt.get("endpoint") == endpoint:
        return {key: receipt[key] for key in ("last_revoked_sources", "last_revoked_at")}
    return {}


def _receiver_overview(config: AppConfig, snapshots: Iterable[dict], revocations: dict) -> list[dict]:
    by_egress = {item.id: item.receiver_id for item in config.proxy.egresses}
    bound = {}
    for core in config.cores:
        settings = config.proxy.cores.get(core.id)
        if settings is None:
            continue
        core_receivers = {}
        for slot in settings.slots:
            if slot.egress_type == "socks5" and slot.ddns_enabled and (rid := by_egress[slot.egress_id]):
                core_receivers[rid] = core_receivers.get(rid, False) or slot.enabled
        for rid, slot_enabled in core_receivers.items():
            bound.setdefault(rid, []).append({
                "core_id": core.id, "name": core.name, "source_id": settings.source_id,
                "enabled": settings.enabled and settings.ddns.enabled and slot_enabled,
            })
    endpoints = _receiver_v2_endpoints(config.proxy.receivers)
    latest = {}
    for snapshot in snapshots:
        for rid, value in _ddns_receivers(snapshot).items():
            entry = _object(value)
            stamp = entry.get("last_synced_at")
            if (rid in endpoints and entry.get("endpoint") == endpoints[rid] and entry.get("protocol_version") == 2
                    and type(stamp) in (int, float) and -math.inf < stamp < math.inf
                    and isinstance(entry.get("active_sources"), dict)
                    and (rid not in latest or stamp > latest[rid]["last_synced_at"])):
                latest[rid] = entry
    return [
        {
            "id": receiver.id, "name": receiver.name, "protocol_version": receiver.protocol_version,
            "transport": receiver.transport,
            "host": receiver.host, "ddns_api_port_lan": receiver.ddns_api_port_lan,
            "ddns_api_port_wan": receiver.ddns_api_port_wan, "api_path": receiver.api_path,
            "token_configured": bool(receiver.token), "bound_ddns_cores": bound.get(receiver.id, []),
            "last_synced_sources": _public_sources(latest.get(receiver.id, {}).get("active_sources")),
            "last_synced_at": latest.get(receiver.id, {}).get("last_synced_at"),
            "last_revoked_sources": None, "last_revoked_at": None,
            **_matching_revocation(revocations, receiver.id, endpoints.get(receiver.id)),
        }
        for receiver in config.proxy.receivers
    ]


def make_proxy_router(
    get_config: Callable[[], AppConfig], get_registry: Callable[[], RemoteCoreRegistry],
    record_event: Callable[..., None],
    *, receiver_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    revocations: dict[str, dict] | None = None,
    binding_summary: Callable[[str], dict] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/proxy")
    if revocations is None:
        revocations = {}

    def configured_core(config: AppConfig, core_id: str):
        core = next((item for item in config.cores if item.id == core_id), None)
        if core is None:
            raise HTTPException(404, "unknown Core")
        return core

    def binding_info(core_id: str, registry: RemoteCoreRegistry) -> dict:
        connection = registry.connections.get(core_id)
        return {
            "ss_provision_supported": bool(connection and registry.is_current_connection(connection)
                                           and not connection.capabilities.get("test_mode")
                                           and connection.capabilities.get("ops_v1") is True
                                           and "proxy_bind" in connection.capabilities.get("ops_features", ())),
            "binding_summary": binding_summary(core_id) if binding_summary else None,
        }

    @router.get("/overview")
    async def overview() -> dict:
        config, registry = get_config(), get_registry()
        snapshots = {core.id: _status(core.id, registry) for core in config.cores}
        return {
            "cores": [{**_summary(core.id, core.name, config, snapshots[core.id]), **binding_info(core.id, registry)}
                      for core in config.cores],
            "receivers": _receiver_overview(config, (
                *(snapshot[0] for snapshot in snapshots.values()),
                *registry.last_proxy_status_by_core.values(),
            ), revocations),
        }

    @router.get("/cores/{core_id}")
    async def detail(core_id: str) -> dict:
        config, registry = get_config(), get_registry()
        core = configured_core(config, core_id)
        snapshot = _status(core_id, registry)
        status = snapshot[0]
        summary = _summary(core_id, core.name, config, snapshot)
        public = proxy_config_to_public_raw(config.proxy)
        settings = public["cores"].get(core_id)
        receivers = set()
        egresses = []
        if settings:
            pools = {entry["id"]: entry for entry in public["egresses"] + settings["direct_egresses"]}
            by_id = proxy_egress_statuses(status)
            active_ports = _object(_object(status.get("routing_summary")).get("active_ports_by_egress"))
            traffic = _object(_object(status.get("stats")).get("egress_traffic"))
            empty_traffic = summarize_tcp_traffic()
            core_settings = config.proxy.cores[core_id]
            slots_by_egress = {}
            for slot in settings["slots"]:
                slots_by_egress.setdefault(slot["egress_id"], []).append(slot)
            for egress_id, slots in slots_by_egress.items():
                entry = pools[egress_id]
                runtime = {**by_id.get(egress_id, {}), "egress_id": egress_id, "egress_type": slots[0]["egress_type"]}
                health, sample_stale = resolve_egress_health_state(runtime, core_settings)
                outbound = _object(traffic.get(egress_id))
                active_port_count = active_ports.get(egress_id, 0)
                if type(active_port_count) is not int or active_port_count < 0:
                    active_port_count = 0
                receiver_id = entry.get("receiver_id")
                if receiver_id:
                    receivers.add(receiver_id)
                runtime_windows = _object(runtime.get("windows"))
                windows = {}
                for name in _WINDOWS:
                    raw_window = _object(runtime_windows.get(name))
                    window = {**_EMPTY_WINDOW, **raw_window}
                    if "ok_samples" not in raw_window and type(samples := window["samples"]) is int and samples > 0:
                        window["ok_samples"] = None
                    windows[name] = window
                egresses.append({
                    **{key: value for key, value in entry.items() if key != "username"},
                    "egress_id": egress_id, "egress_type": slots[0]["egress_type"],
                    "primary_slot_ids": [slot["slot_id"] for slot in slots],
                    "active_port_count": active_port_count,
                    "windows": windows,
                    "traffic": {key: outbound.get(key, default) for key, default in empty_traffic.items()},
                    "monitored": _egress_monitored(runtime, core_settings),
                    "health_state": health,
                    "health_reason": "sample_stale" if sample_stale else runtime.get("health_reason"),
                    "sample_stale": sample_stale,
                    "consecutive_failures": runtime.get("consecutive_failures", 0),
                    **{key: runtime.get(key) for key in (
                        "last_ok", "last_latency_ms", "last_probe_at", "last_error",
                        "probe_profile", "last_tcp_ok", "last_tcp_rtt_ms", "last_udp_ok", "last_udp_rtt_ms", "last_error_stage",
                        "manual_disabled_until", "manual_reason", "auto_disabled_until", "auto_reason",
                    )},
                    **{key: bool(runtime.get(key)) for key in ("disabled", "manual_disabled", "auto_disabled")},
                })
        receiver_versions = {entry["id"]: entry["protocol_version"] for entry in public["receivers"]}
        endpoints = _receiver_v2_endpoints(config.proxy.receivers)
        ddns_receivers = {}
        for rid, value in _ddns_receivers(status).items():
            entry = _object(value)
            endpoint = endpoints.get(rid)
            sources = entry.get("active_sources") if endpoint is not None and entry.get("endpoint") == endpoint else None
            ddns_receivers[rid] = {
                **_public_runtime({key: item for key, item in entry.items()
                                   if key not in {"active_sources", "last_revoked_sources", "last_revoked_at"}}),
                "protocol_version": entry.get("protocol_version", receiver_versions.get(rid, 1)),
                "active_sources": _public_sources(sources),
                **_matching_revocation(revocations, rid, endpoint),
            }
        return {
            **summary, **binding_info(core_id, registry), "config_summary": settings, "egresses": egresses,
            "receivers": [entry for entry in public["receivers"] if entry["id"] in receivers],
            "ddns": {**summary["ddns"], "receivers": ddns_receivers},
            "runtime": _public_runtime({key: status.get(key) for key in _RUNTIME_FIELDS}),
        }

    async def request(core_id: str, command: str, payload: dict | None = None, egress_id: str | None = None) -> dict:
        config, registry = get_config(), get_registry()
        configured_core(config, core_id)
        core = config.proxy.cores.get(core_id)
        if core is None:
            raise HTTPException(409, "proxy gateway is not configured")
        if egress_id is not None and not any(slot.egress_id == egress_id for slot in core.slots):
            raise HTTPException(404, "egress is not bound to this Core")
        _, online, support, _ = _status(core_id, registry)
        if not online:
            raise HTTPException(503, "Core is offline")
        if not support:
            raise HTTPException(409, "Core does not support proxy gateway operations")
        try:
            result = await registry.request(core_id, command, payload or {}, timeout=5)
        except RemoteCoreError as error:
            raise HTTPException(503, "Core did not acknowledge the proxy operation") from error
        if not result.get("ok"):
            code = 503 if result.get("error_code") == "gateway_unavailable" else 409
            raise HTTPException(code, result.get("error", "gateway rejected the operation"))
        response = {"ok": True, "accepted": result["accepted"], "op_id": result.get("op_id")}
        if command == "proxy_probe_now":
            response["probe_round"] = result.get("probe_round")
            response["instance_id"] = result.get("instance_id")
            if "reason" in result:
                response["reason"] = result["reason"]
        return response

    @router.post("/cores/{core_id}/probe")
    async def probe(core_id: str) -> dict:
        return await request(core_id, "proxy_probe_now")

    @router.post("/cores/{core_id}/ddns/sync")
    async def ddns_sync(core_id: str) -> dict:
        return await request(core_id, "proxy_ddns_sync_now")

    @router.post("/cores/{core_id}/restart")
    async def restart(core_id: str, body: RestartRequest) -> dict:
        result = await request(core_id, "proxy_restart", body.model_dump())
        if result["accepted"] is True:
            record_event(
                category="proxy", action="gateway_restart_requested", severity="info", core_id=core_id,
                message=f"proxy restart accepted on Core {core_id}", payload={"core_id": core_id},
            )
        return result

    @router.post("/cores/{core_id}/egresses/{egress_id}/disable")
    async def disable(core_id: str, egress_id: str, body: DisableRequest | None = None) -> dict:
        return await request(core_id, "proxy_set_egress_disable",
                             {"egress_id": egress_id, **(body or DisableRequest()).model_dump()}, egress_id)

    @router.post("/cores/{core_id}/egresses/{egress_id}/release")
    async def release(core_id: str, egress_id: str, body: ReleaseRequest | None = None) -> dict:
        return await request(core_id, "proxy_release_egress_disable",
                             {"egress_id": egress_id, **(body or ReleaseRequest()).model_dump()}, egress_id)

    @router.post("/receivers/{receiver_id}/export-config")
    async def export_config(receiver_id: str) -> JSONResponse:
        from ss2socks5.ddns_export_receiver_configs import build_receiver_export_payload

        receiver = next((entry for entry in get_config().proxy.receivers if entry.id == receiver_id), None)
        if receiver is None:
            raise HTTPException(404, "unknown Receiver")
        if receiver.ddns_api_port_lan is None or not receiver.token:
            raise HTTPException(422, "Receiver requires ddns_api_port_lan and token")
        return JSONResponse(build_receiver_export_payload(receiver), headers={
            "Cache-Control": "no-store", "Pragma": "no-cache",
            "Content-Disposition": f'attachment; filename="receiver-{receiver.id}.json"',
        })

    @router.post("/receivers/{receiver_id}/revoke-source")
    async def revoke_source(receiver_id: str, request_body: RevokeSourceRequest) -> dict:
        receiver = next((entry for entry in get_config().proxy.receivers if entry.id == receiver_id), None)
        if receiver is None:
            raise HTTPException(404, "unknown Receiver")
        if receiver.protocol_version != 2:
            raise HTTPException(409, "v1 Receiver does not support source revocation")
        if not receiver.host.strip() or receiver.ddns_api_port_wan is None or not receiver.token:
            raise HTTPException(422, "Receiver requires host, ddns_api_port_wan and token")
        endpoint = ReceiverEndpointConfig(**asdict(receiver))
        expected_endpoint = ddns_endpoint(endpoint)
        source_id = request_body.source_id
        body = ddns_v2_request_body(source_id)
        if receiver.transport == "tcp":
            try:
                envelope = await ddns_tcp.exchange_tcp(
                    receiver.host, receiver.ddns_api_port_wan, token=receiver.token,
                    op="ddns_v2", body=json.loads(body), timeout=10.0,
                )
            except TimeoutError as exc:
                raise HTTPException(
                    503, "Receiver timed out; it may have applied the change. Retrying is idempotent.",
                ) from exc
            except OSError as exc:
                raise HTTPException(503, "could not reach Receiver") from exc
            except (ValueError, UnicodeError) as exc:
                raise HTTPException(502, "Receiver returned an invalid TCP response") from exc
            if envelope["status"] != 200:
                raise HTTPException(502, f"Receiver returned TCP {envelope['status']} on the v2 operation")
            try:
                changed, sources = parse_ddns_v2_response(
                    json.dumps(envelope["body"], separators=(",", ":")).encode("utf-8"),
                    expected_action="remove", expected_source_id=source_id,
                )
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(502, "Receiver returned an invalid TCP response") from exc
        else:
            try:
                client = receiver_client_factory() if receiver_client_factory else httpx.AsyncClient(timeout=10.0, trust_env=False)
                async with client:
                    response = await client.post(
                        expected_endpoint, content=body,
                        headers={"Content-Type": "application/json", **ddns_auth_headers(endpoint, body)},
                    )
            except httpx.TimeoutException as exc:
                raise HTTPException(503, "Receiver timed out; it may have applied the change. Retrying is idempotent.") from exc
            except (httpx.RequestError, httpx.InvalidURL) as exc:
                raise HTTPException(503, "could not reach Receiver") from exc
            if response.status_code != 200:
                raise HTTPException(502, f"Receiver returned HTTP {response.status_code} on the v2 path")
            try:
                changed, sources = parse_ddns_v2_response(
                    response, expected_action="remove", expected_source_id=source_id,
                )
            except ValueError as exc:
                raise HTTPException(502, str(exc)) from exc
        if receiver in get_config().proxy.receivers:
            revocations[receiver_id] = {
                "endpoint": expected_endpoint,
                "last_revoked_sources": sources, "last_revoked_at": datetime.now(timezone.utc).isoformat(),
            }
        record_event(
            category="proxy", action="ddns_source_revoked", severity="info", message="DDNS source revocation confirmed",
            payload={"receiver_id": receiver_id, "receiver_name": receiver.name, "source_id": source_id},
        )
        return {
            "ok": True, "receiver_id": receiver_id, "source_id": source_id,
            "changed": changed, "sources": sources,
        }

    return router
