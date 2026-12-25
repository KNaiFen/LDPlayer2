from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .config import DirectEgressConfig, EgressConfig, GatewayRuntimeConfig


@dataclass(frozen=True)
class ResolvedPortRoute:
    port: int
    primary_slot_id: str | None
    primary_egress_id: str | None
    active_egress: EgressConfig | None
    is_fallback: bool = False
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class PortRouteSnapshot:
    routes: Mapping[int, ResolvedPortRoute]

    def __post_init__(self) -> None:
        object.__setattr__(self, "routes", MappingProxyType(dict(self.routes)))

    def route_for_port(self, listen_port: int) -> ResolvedPortRoute | None:
        return self.routes.get(listen_port)


def build_port_route_snapshot(
    config: GatewayRuntimeConfig,
    disabled_egress_ids: set[str],
    previous_snapshot: PortRouteSnapshot | None = None,
) -> PortRouteSnapshot:
    slots = config.slots
    egresses = config.direct_egresses | config.socks5_egresses
    healthy = tuple(s for s in slots if s.enabled and s.egress_id not in disabled_egress_ids)
    healthy_ids = {s.slot_id for s in healthy}
    fallback_pool = {
        s.egress_id: egresses[s.egress_id] for s in healthy
        if (egresses[s.egress_id].allow_fallback if s.egress_type == "direct" else s.allow_fallback)
    }
    fallback_order = tuple(fallback_pool.values())
    slot_by_id = {s.slot_id: s for s in slots}

    routes = {}
    for offset, port in enumerate(config.shadowsocks.listen_ports):
        if config.allocation_strategy == "legacy_modulo":
            primary = healthy[offset % len(healthy)] if healthy else None
        elif port in config.slot_overrides:
            primary = slot_by_id[config.slot_overrides[port]]
        elif config.allocation_strategy == "explicit_only":
            primary = None
        else:
            primary = slots[offset % len(slots)] if slots else None
        active = None
        is_fallback = False
        if primary is not None and primary.slot_id in healthy_ids:
            active = egresses[primary.egress_id]
        elif fallback_order and config.allocation_strategy == "fixed_slot_with_fallback":
            old = previous_snapshot.route_for_port(port) if previous_snapshot else None
            if old and old.is_fallback and old.active_egress is not None:
                active = fallback_pool.get(old.active_egress.id)
            if active is None:
                active = fallback_order[offset % len(fallback_order)]
            is_fallback = True
        routes[port] = ResolvedPortRoute(
            port, primary.slot_id if primary else None, primary.egress_id if primary else None,
            active, is_fallback, None if active else "no_available_egress",
        )
    return PortRouteSnapshot(routes)


def egress_signature(egress: EgressConfig | None) -> tuple | None:
    if egress is None:
        return None
    if isinstance(egress, DirectEgressConfig):
        return ("direct", egress.id, egress.local_host)
    return ("socks5", egress.id, egress.host, egress.port, egress.username, egress.password)


def diff_changed_ports(old: PortRouteSnapshot | None, new: PortRouteSnapshot) -> set[int]:
    before = old.routes if old else {}
    return {
        port for port in before.keys() | new.routes.keys()
        if egress_signature(before[port].active_egress if port in before else None)
        != egress_signature(new.routes[port].active_egress if port in new.routes else None)
    }
