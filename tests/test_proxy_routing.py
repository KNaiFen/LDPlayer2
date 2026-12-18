from dataclasses import replace
import unittest

from ss2socks5.config import (
    DirectEgressConfig, GatewayRuntimeConfig, ShadowsocksConfig,
    SlotBindingConfig, UpstreamSocks5Config,
)
from ss2socks5.routing import build_port_route_snapshot, diff_changed_ports


class PortRoutingTests(unittest.TestCase):
    def setUp(self):
        self.start = 14000
        self.config = GatewayRuntimeConfig(
            "core", "source", "v1", True, ShadowsocksConfig("127.0.0.1", self.start, self.start + 5, "aes-256-gcm", "fixture"),
            tuple(SlotBindingConfig(key, "socks5", key, allow_fallback=True) for key in ("a", "b", "c")),
            socks5_egresses={key: UpstreamSocks5Config(key, key, "127.0.0.1", port) for key, port in zip("abc", range(1080, 1083))},
        )

    def test_fixed_slot_failover_stays_sticky_and_returns_to_primary(self):
        original = build_port_route_snapshot(self.config, set())
        lost_a = build_port_route_snapshot(self.config, {"a"}, original)
        self.assertEqual(diff_changed_ports(original, lost_a), {self.start, self.start + 3})
        self.assertEqual(lost_a.route_for_port(self.start).primary_slot_id, "a")
        self.assertEqual(lost_a.route_for_port(self.start).active_egress.id, "b")
        self.assertEqual(lost_a.route_for_port(self.start + 3).active_egress.id, "c")
        lost_ab = build_port_route_snapshot(self.config, {"a", "b"}, lost_a)
        self.assertEqual(lost_ab.route_for_port(self.start).active_egress.id, "c")
        recovered_b = build_port_route_snapshot(self.config, {"a"}, lost_ab)
        self.assertEqual(recovered_b.route_for_port(self.start).active_egress.id, "c")
        self.assertTrue(recovered_b.route_for_port(self.start).is_fallback)
        recovered_a = build_port_route_snapshot(self.config, set(), recovered_b)
        self.assertEqual(recovered_a.route_for_port(self.start).active_egress.id, "a")
        self.assertFalse(recovered_a.route_for_port(self.start).is_fallback)

    def test_direct_requires_explicit_fallback_and_empty_pool_rejects(self):
        direct = DirectEgressConfig("d", "direct")
        config = replace(self.config, slots=(
            self.config.slots[0], SlotBindingConfig("d", "direct", "d", allow_fallback=True),
        ), direct_egresses={"d": direct})
        unavailable = build_port_route_snapshot(config, {"a"})
        self.assertIsNone(unavailable.route_for_port(self.start).active_egress)
        self.assertEqual(unavailable.route_for_port(self.start).unavailable_reason, "no_available_egress")
        self.assertEqual(unavailable.route_for_port(self.start + 1).active_egress.id, "d")
        allowed = replace(config, direct_egresses={"d": replace(direct, allow_fallback=True)})
        fallback = build_port_route_snapshot(allowed, {"a"})
        self.assertTrue(fallback.route_for_port(self.start).is_fallback)
        self.assertEqual(fallback.route_for_port(self.start).active_egress.id, "d")
        self.assertFalse(any(r.active_egress for r in build_port_route_snapshot(allowed, {"a", "d"}).routes.values()))

    def test_legacy_modulo_compacts_healthy_slots(self):
        legacy = replace(self.config, allocation_strategy="legacy_modulo")
        routes = build_port_route_snapshot(legacy, {"a"})
        self.assertEqual([r.active_egress.id for r in routes.routes.values()], list("bcbcbc"))
        self.assertFalse(any(r.is_fallback for r in routes.routes.values()))
        self.assertFalse(any(r.active_egress for r in build_port_route_snapshot(legacy, set("abc")).routes.values()))

    def test_explicit_only_never_assigns_or_falls_back(self):
        config = replace(self.config, allocation_strategy="explicit_only", slot_overrides={self.start: "b"})
        routes = build_port_route_snapshot(config, set())
        self.assertEqual(routes.route_for_port(self.start).active_egress.id, "b")
        routes = build_port_route_snapshot(config, {"b"}, routes)
        self.assertEqual(routes.route_for_port(self.start).primary_slot_id, "b")
        self.assertIsNone(routes.route_for_port(self.start + 1).primary_slot_id)
        for route in routes.routes.values():
            self.assertIsNone(route.active_egress)
            self.assertFalse(route.is_fallback)
            self.assertEqual(route.unavailable_reason, "no_available_egress")

    def test_actual_target_diff_ignores_metadata_and_only_marks_remapped_ports(self):
        old = build_port_route_snapshot(self.config, set())
        upstreams = {k: replace(self.config.socks5_egresses[k], name="Renamed") for k in "cba"}
        renamed = replace(self.config, socks5_egresses=upstreams)
        self.assertEqual(diff_changed_ports(old, build_port_route_snapshot(renamed, set())), set())
        a, b, c = self.config.slots
        reordered = replace(renamed, slots=(b, a, c), slot_overrides={self.start: "a"})
        new = build_port_route_snapshot(reordered, set())
        self.assertEqual(diff_changed_ports(old, new), {self.start + 1, self.start + 3, self.start + 4})
        credentials_changed = replace(renamed, socks5_egresses=upstreams | {"c": replace(upstreams["c"], password="new")})
        self.assertEqual(diff_changed_ports(old, build_port_route_snapshot(credentials_changed, set())), {self.start + 2, self.start + 5})
