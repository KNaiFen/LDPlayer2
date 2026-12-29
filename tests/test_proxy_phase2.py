from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import time
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from backend import api
from backend.notifications import NotificationService, NotificationStateStore
from backend.proxy_service import ProxyStatusObserver
from ldplayer2_core.config import PROXY_ANOMALY_CONDITIONS, load_raw_config, parse_notifications
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from tests.helpers import auth_headers
from tests.test_notifications import sample_notifications
from tests.test_proxy_integration import SOCKS_PASSWORD, SOCKS_USERNAME, proxy_config
from tests.testdata.harness import seeded_backend_client


ROUTE = {
    "primary_slot_id": "slotA", "primary_egress_id": "exitA",
    "active_egress_id": "exitA", "active_egress_type": "socks5",
    "is_fallback": False, "unavailable_reason": None,
}


def proxy_policy(policy_id, *, core_id=None, enabled=True, conditions=PROXY_ANOMALY_CONDITIONS):
    return {
        "id": policy_id, "name": policy_id, "enabled": enabled, "kind": "alert", "channel": "email",
        "scope": {"type": "global"} if core_id is None else {"type": "core", "core_id": core_id},
        "trigger": {"type": "proxy_anomaly", "conditions": list(conditions)}, "cooldown_minutes": 60,
    }


class ProxyPhase2Tests(TestCase):
    def setUp(self):
        self.client = self.enterContext(seeded_backend_client(multi_core=True))
        self.headers = auth_headers(self.client)
        self.core_id = api.config.cores[0].id

    def put_config(self, incoming, expected_status=200):
        result = self.client.put("/settings/config", headers=self.headers, json={"config": incoming})
        self.assertEqual(result.status_code, expected_status, result.text)
        return result

    def snapshot(self, path):
        result = self.client.get(path, headers=self.headers)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def connect(self, core_id, capabilities=None):
        return asyncio.run(api.core_registry.register(
            core_id, AsyncMock(), {"proxy_gateway": True} if capabilities is None else capabilities,
        ))

    def report(self, connection, status):
        asyncio.run(api.core_registry.handle_message(connection, {"type": "core.proxy.status", "payload": status}))

    def test_three_node_endpoints_use_live_routes_and_keep_snapshot_cache_clean(self):
        raw = load_raw_config()
        node = next(node for node in raw["nodes"] if node["core_id"] == self.core_id)
        index = node["node_id"]
        default = {**raw["cores"][0], "id": "default"}
        proxy = proxy_config(self.core_id)
        remote = proxy["cores"][self.core_id]
        remote.update(node_ports={str(index): 8388})
        remote["slots"].append({"slot_id": "slotB", "egress_type": "socks5", "egress_id": "exitB", "allow_fallback": True})
        proxy["cores"]["default"] = {
            **deepcopy(remote), "shadowsocks": {**remote["shadowsocks"], "listen_port_start": 8390},
            "node_ports": {str(index): 8390},
            "direct_egresses": [{"id": "local", "name": "本机直连"}],
            "slots": [{"slot_id": "slotA", "egress_type": "direct", "egress_id": "local"}],
        }
        self.put_config({
            "cores": [*raw["cores"], default],
            "nodes": [*raw["nodes"], {**node, "core_id": "default"}],
            "proxy": proxy,
        })
        default_conn = self.connect("default")
        remote_conn = self.connect(self.core_id)
        self.report(default_conn, {"state": "running", "port_routes": {"8390": {
            **ROUTE, "primary_egress_id": "local", "active_egress_id": "local", "active_egress_type": "direct",
        }}})
        self.report(remote_conn, {"state": "running"})
        remote_path = f"/cores/{self.core_id}/nodes/{index}"
        with (
            patch.object(api, "read_snapshot_cache", api.ReadSnapshotCache(ttl_seconds=60)) as cache,
            patch.object(api.task_center, "list_nodes", wraps=api.task_center.list_nodes) as read_nodes,
        ):
            before = self.snapshot("/nodes")["nodes"]
            by_key = {(item["core_id"], item["node_id"]): item["proxy"] for item in before}
            self.assertEqual(by_key[self.core_id, index]["health_state"], "unknown")
            self.assertIsNone(by_key[self.core_id, index]["active_egress_id"])
            self.assertEqual(by_key["default", index], self.snapshot(f"/nodes/{index}")["proxy"])
            self.assertEqual(by_key["default", index]["port"], 8390)
            self.assertEqual(by_key["default", index]["health_state"], "direct")
            self.assertTrue(any(item["proxy"] is None for item in before))

            self.report(remote_conn, {
                "state": "running", "port_routes": {"8388": {**ROUTE, "active_egress_id": "exitB", "is_fallback": True}},
                "egresses": [{
                    "egress_id": "exitB", "last_ok": True, "last_tcp_ok": True, "last_latency_ms": 12.5,
                    "username": SOCKS_USERNAME, "password": SOCKS_PASSWORD,
                }],
            })
            after = self.snapshot("/nodes")["nodes"]
            active = next(item["proxy"] for item in after if (item["core_id"], item["node_id"]) == (self.core_id, index))
            self.assertEqual(active, self.snapshot(remote_path)["proxy"])
            self.assertEqual(active, {
                **ROUTE, "port": 8388, "gateway_enabled": True, "gateway_state": "running", "status_stale": False,
                "primary_egress_name": "exitA", "active_egress_id": "exitB", "active_egress_name": "exitB", "is_fallback": True,
                "health_state": "healthy", "last_ok": True, "last_latency_ms": 12.5,
                "health_reason": None, "sample_stale": False,
                "last_tcp_ok": True, "last_tcp_rtt_ms": None, "last_udp_ok": None, "last_udp_rtt_ms": None,
                "sync_state": "unsynced", "verified_at": None, "pinned_slot_id": None, "pinned_egress_id": None,
                "pinned_egress_name": None, "allocation_strategy": "fixed_slot_with_fallback", "gateway_applied": False,
            })
            read_nodes.assert_called_once()
            self.assertTrue(all("proxy" not in item for item in cache._entries["nodes"][1]))

            for egress, expected in (({"last_ok": False, "last_tcp_ok": 1}, "unhealthy"), ({"disabled": True}, "disabled")):
                self.report(remote_conn, {
                    "state": "running", "port_routes": {"8388": ROUTE},
                    "egresses": [{"egress_id": "exitA", **egress}],
                })
                current = self.snapshot(remote_path)["proxy"]
                self.assertEqual(current["health_state"], expected)
                self.assertIsNone(current["last_tcp_ok"])
            self.report(remote_conn, {"state": "running", "port_routes": {"8388": {
                **ROUTE, "active_egress_id": None, "active_egress_type": None, "unavailable_reason": "no_available_egress",
            }}})
            self.assertEqual(self.snapshot(remote_path)["proxy"]["health_state"], "unavailable")

            asyncio.run(api.core_registry.unregister(self.core_id, remote_conn))
            offline = self.snapshot(remote_path)["proxy"]
            self.assertEqual((offline["gateway_state"], offline["health_state"]), ("offline", "offline"))
            self.assertTrue(offline["status_stale"])
            self.assertIsNone(offline["active_egress_id"])
            self.assertFalse(offline["is_fallback"])

    def test_dashboard_excludes_disconnected_or_stale_history_and_counts_live_errors(self):
        raw = load_raw_config()
        raw["cores"].extend({**raw["cores"][0], "id": name} for name in ("ErrorCore", "DisabledCore"))
        proxy = proxy_config(self.core_id)
        primary = proxy["cores"][self.core_id]
        primary["ddns"] = {"enabled": True}
        for name, enabled in (("ErrorCore", True), ("DisabledCore", False)):
            extra = proxy["cores"][name] = {**deepcopy(primary), "enabled": enabled}
            extra["slots"][0]["ddns_enabled"] = False
        self.put_config({"cores": raw["cores"], "proxy": proxy})
        self.report(self.connect("DisabledCore"), {"state": "running", "stats": {"tcp_active": 500}})
        self.report(self.connect("ErrorCore"), {
            "state": "running", "last_apply_error": "synthetic apply error", "code_update_pending": True,
            "stats": {"tcp_active": 2}, "ddns": {"last_error": "synthetic DDNS failure"},
            "egresses": [{"egress_id": "exitA", "last_ok": False}],
        })
        active = self.connect(self.core_id)
        self.report(active, {
            "state": "running", "restart_required": True, "stats": {"tcp_active": 4, "udp_sessions_active": 3},
            "egresses": [{"egress_id": "exitA", "last_ok": True}, {"egress_id": "exitB", "disabled": True}],
        })
        with (
            patch.object(api, "read_snapshot_cache", api.ReadSnapshotCache(ttl_seconds=60)),
            patch.object(api.task_center, "get_dashboard_status", wraps=api.task_center.get_dashboard_status) as read_dashboard,
        ):
            current = self.snapshot("/dashboard/status")["proxy_summary"]
            self.assertEqual(current, {
                "configured_cores": 3, "enabled_cores": 2, "running_cores": 1, "offline_or_error_cores": 1,
                "active_connections": 9, "restart_required_cores": 2, "ddns_error_cores": 1,
                "egress_total": 3, "egress_healthy": 1, "egress_unhealthy": 1, "egress_disabled": 1,
                "egress_degraded": 0, "egress_unmonitored": 0, "egress_monitored_total": 0,
            })
            asyncio.run(api.core_registry.unregister(self.core_id, active))
            expected = {
                **current, "running_cores": 0, "offline_or_error_cores": 2, "active_connections": 2,
                "restart_required_cores": 1, "egress_total": 1, "egress_healthy": 0, "egress_disabled": 0,
            }
            self.assertEqual(self.snapshot("/dashboard/status")["proxy_summary"], expected)
            self.assertEqual(self.snapshot(f"/proxy/cores/{self.core_id}")["active_connections"], 7)
            self.connect(self.core_id)
            self.assertEqual(self.snapshot("/dashboard/status")["proxy_summary"], expected)
            read_dashboard.assert_called_once()

    def test_nullable_stats_and_routing_summary_use_safe_overview_defaults(self):
        self.put_config({"proxy": proxy_config(self.core_id)})
        connection = self.connect(self.core_id)
        self.report(connection, {
            "state": "running", "stats": None, "routing_summary": None,
            "egresses": [{"egress_id": "exitA"}],
        })
        detail = self.snapshot(f"/proxy/cores/{self.core_id}")
        self.assertEqual((detail["tcp_active"], detail["udp_sessions_active"], detail["active_connections"]), (0, 0, 0))
        self.assertEqual(detail["egresses"][0]["active_port_count"], 0)
        self.assertEqual(detail["egresses"][0]["health_state"], "unmonitored")

    def test_health_and_traffic_fields_are_consistent_across_live_consumers(self):
        node = next(item for item in load_raw_config()["nodes"] if item["core_id"] == self.core_id)
        node_id = node["node_id"]
        proxy = proxy_config(self.core_id)
        core = proxy["cores"][self.core_id]
        proxy["egresses"].extend({"id": egress_id, "host": "127.0.0.1", "port": port}
                                 for egress_id, port in (("exitC", 1082), ("exitD", 1083)))
        core.update(
            node_ports={str(node_id): 8388}, monitor={"enabled": True, "interval_seconds": 10},
            direct_egresses=[{"id": "local"}, {"id": "idle"}],
        )
        core["slots"].extend([
            {"slot_id": "localSlot", "egress_type": "direct", "egress_id": "local", "monitor_enabled": True},
            {"slot_id": "idleSlot", "egress_type": "direct", "egress_id": "idle"},
        ])
        core["slots"].extend({"slot_id": egress_id, "egress_type": "socks5", "egress_id": egress_id,
                              "monitor_enabled": True} for egress_id in ("exitB", "exitC", "exitD"))
        self.put_config({"proxy": proxy})
        conn = self.connect(self.core_id)
        self.assertTrue(api.config.proxy.cores[self.core_id].slots[1].monitor_enabled)
        now = time.time()
        snapshot = {
            "state": "running", "monitor_probe_round": 8, "monitor_last_completed_at": now,
            "port_routes": {"8388": {**ROUTE, "active_egress_id": "local", "active_egress_type": "direct"}},
            "stats": {"egress_traffic": {"local": {"tcp_connect_ok": 2, "tcp_connect_total": 2}}},
            "egresses": [
                {"egress_id": "exitA", "health_state": "healthy", "last_ok": True, "last_probe_at": now - 180},
                *({"egress_id": egress_id} for egress_id in ("exitB", "exitC", "exitD")),
                {"egress_id": "idle", "health_state": "unmonitored", "monitored": False},
                {"egress_id": "local", "health_state": "degraded", "monitored": True,
                 "health_reason": "consecutive_tcp_failures", "last_ok": False, "last_tcp_ok": False,
                 "consecutive_failures": 2, "last_probe_at": now,
                 "windows": {"10m": {"samples": 3, "ok_samples": 1}, "1h": {"samples": 4}, "24h": {"samples": 0}}},
            ],
        }
        self.report(conn, snapshot)
        detail = self.snapshot(f"/proxy/cores/{self.core_id}")
        by_id = {item["egress_id"]: item for item in detail["egresses"]}
        self.assertEqual(by_id["local"]["traffic"]["tcp_connect_ok"], 2)
        self.assertEqual(by_id["idle"]["traffic"]["tcp_connect_total"], 0)
        self.assertIsNone(by_id["idle"]["traffic"]["tcp_connect_fail_rate"])
        self.assertEqual({name: window["ok_samples"] for name, window in by_id["local"]["windows"].items()},
                         {"10m": 1, "1h": None, "24h": 0, "7d": 0})
        self.assertEqual((by_id["exitA"]["health_state"], by_id["exitA"]["sample_stale"]), ("unknown", True))
        self.assertEqual(detail["runtime"]["monitor_probe_round"], 8)
        self.assertEqual(detail["runtime"]["monitor_last_completed_at"], now)
        counts = {
            "total": 6, "monitored_total": 5, "degraded": 1, "unknown": 4, "unmonitored": 1,
            "healthy": 0, "unhealthy": 0, "disabled": 0,
        }
        self.assertEqual(detail["egress_health"], counts)
        overview = next(row for row in self.snapshot("/proxy/overview")["cores"] if row["core_id"] == self.core_id)
        self.assertEqual(overview["egress_health"], counts)
        dashboard = self.snapshot("/dashboard/status")["proxy_summary"]
        self.assertEqual((dashboard["egress_degraded"], dashboard["egress_unmonitored"]), (1, 1))
        self.assertEqual((dashboard["egress_total"], dashboard["egress_monitored_total"]), (6, 5))
        path = f"/cores/{self.core_id}/nodes/{node_id}"
        node_proxy = self.snapshot(path)["proxy"]
        self.assertEqual((node_proxy["health_state"], node_proxy["health_reason"]),
                         ("degraded", "consecutive_tcp_failures"))
        self.assertIs(node_proxy["last_tcp_ok"], False)
        snapshot["egresses"][-1]["manual_disabled"] = True
        self.report(conn, snapshot)
        self.assertEqual(self.snapshot(path)["proxy"]["health_state"], "disabled")
        self.assertEqual(self.snapshot("/dashboard/status")["proxy_summary"]["egress_monitored_total"], 4)

    def test_observer_deduplicates_events_preserves_omitted_fields_and_wakes_on_disconnect(self):
        core_id = self.core_id
        proxy = proxy_config(core_id)
        proxy["cores"][core_id]["ddns"] = {"enabled": True}
        self.put_config({"proxy": proxy})
        wake = Mock(wraps=api.notification_service.request_evaluate)
        api.core_registry.proxy_status_listener = ProxyStatusObserver(api._record_event, wake)

        def events():
            self.assertTrue(flush_sqlite_background_writes(timeout=5))
            return list(reversed(self.snapshot("/dashboard/events?category=proxy")["events"]))

        conn = self.connect(core_id)
        normal = {
            "state": "running", "last_apply_error": None, "config_error": None, "monitor_degraded": False,
            "egresses": [{"egress_id": "exitA", "last_ok": True, "manual_disabled": False, "auto_disabled": False}],
            "ddns": {"current_public_ip": "192.0.2.12", "last_error": None},
        }
        failed = {
            **normal, "state": "error", "last_apply_error": SOCKS_PASSWORD, "monitor_degraded": True,
            "egresses": [{**normal["egresses"][0], "last_ok": False, "manual_disabled": True,
                          "auto_disabled": True, "manual_reason": SOCKS_USERNAME}],
            "ddns": {"last_error": SOCKS_PASSWORD},
        }
        self.report(conn, failed)
        self.report(conn, failed)
        self.assertEqual(events(), [])
        wake.assert_not_called()
        self.report(conn, normal)
        self.assertEqual([row["action"] for row in events()], [
            "gateway_recovered", "monitor_recovered", "ddns_recovered", "egress_auto_recovered", "egress_manual_released",
        ])
        for state in ("healthy", "degraded", "unknown"):
            partial = {**normal["egresses"][0], "last_ok": False, "health_state": state}
            self.report(conn, {**normal, "egresses": [partial]})
            wake.assert_not_called()
        self.report(conn, {**normal, "egresses": [{**normal["egresses"][0], "last_ok": False}]})
        wake.assert_called_once_with("proxy_status")
        self.report(conn, failed)
        self.report(conn, failed)
        self.report(conn, {"state": "offline", "config_error": None})
        self.report(conn, {"state": "running"})
        after_partial = events()
        self.assertEqual([row["action"] for row in after_partial[5:]], [
            "gateway_error", "monitor_degraded", "ddns_failed", "egress_auto_disabled", "egress_manual_disabled", "gateway_online",
        ])
        self.assertEqual(after_partial[5]["severity"], "critical")
        self.assertEqual(after_partial[8]["payload"], {"core_id": core_id, "egress_id": "exitA", "egress_name": "exitA"})
        self.assertNotIn(SOCKS_PASSWORD, repr(after_partial))
        self.assertNotIn(SOCKS_USERNAME, repr(after_partial))
        self.assertEqual(wake.call_count, 3)

        self.report(conn, normal)
        replacement = self.connect(core_id)
        self.report(conn, failed)
        self.assertFalse(asyncio.run(api.core_registry.unregister(core_id, conn)))
        self.report(replacement, normal)
        self.assertTrue(asyncio.run(api.core_registry.unregister(core_id, replacement)))
        self.assertEqual(events()[-1]["action"], "gateway_offline")
        self.assertEqual(wake.call_count, 4)
        active = self.connect(core_id)
        self.report(active, normal)
        self.assertEqual(events()[-1]["action"], "gateway_online")

        path = f"/proxy/cores/{core_id}/restart"
        restart = {"expected_instance_id": "instance", "target_config_version": "version"}
        with patch.object(api.core_registry, "request", AsyncMock(return_value={"ok": True, "accepted": True})):
            self.assertEqual(self.client.post(path, json=restart, headers=self.headers).status_code, 200)
        with patch.object(api.core_registry, "request", AsyncMock(return_value={"ok": False})):
            self.assertEqual(self.client.post(path, json=restart, headers=self.headers).status_code, 409)
        self.assertEqual([row["action"] for row in events()].count("gateway_restart_requested"), 1)
        self.assertEqual(events()[-1]["payload"], {"core_id": core_id})

        total = len(events())
        proxy["cores"][core_id]["enabled"] = False
        self.put_config({"proxy": proxy})
        self.report(active, failed)
        proxy["cores"][core_id]["enabled"] = True
        self.put_config({"proxy": proxy})
        self.report(active, failed)
        self.assertEqual(len(events()), total)

    def test_running_gateway_with_apply_error_still_reports_offline(self):
        self.put_config({"proxy": proxy_config(self.core_id)})
        api.core_registry.proxy_status_listener = ProxyStatusObserver(api._record_event, Mock())
        conn = self.connect(self.core_id)
        self.report(conn, {"state": "running", "last_apply_error": None})
        self.report(conn, {"state": "running", "last_apply_error": "fixture apply failure"})
        self.report(conn, {"state": "offline"})
        self.report(conn, {"state": "offline"})
        self.assertTrue(flush_sqlite_background_writes(timeout=5))
        events = self.snapshot("/dashboard/events?category=proxy")["events"]
        self.assertEqual([(row["action"], row["severity"]) for row in reversed(events)], [
            ("gateway_error", "critical"), ("gateway_offline", "warning"),
        ])

    def test_proxy_policy_round_trip_diff_and_restore_distinguishes_deleted_and_unknown_cores(self):
        raw = load_raw_config()
        retired = {**raw["cores"][0], "id": "RetiredCore"}
        policy = proxy_policy("proxy_core", core_id=retired["id"], conditions=("ddns_failed", "gateway_error", "ddns_failed"))
        self.put_config({"cores": [*raw["cores"], retired], "notifications": {"policies": [policy]}})
        settings = self.snapshot("/settings/config")["config"]
        saved = settings["notifications"]["policies"][0]["trigger"]
        self.assertEqual(saved, {"type": "proxy_anomaly", "conditions": ["ddns_failed", "gateway_error"]})
        self.put_config(settings)
        self.put_config({"cores": raw["cores"]}, expected_status=409)
        modified = deepcopy(settings["notifications"])
        modified["policies"][0]["scope"]["core_id"] = "NeverConfigured"
        self.put_config({"notifications": modified}, expected_status=422)

        backup_id = api.config_backups.create(load_raw_config(), reason="proxy_policy_test", changed_fields=[])["id"]
        modified["policies"][0]["scope"] = {"type": "global"}
        modified["policies"][0]["trigger"]["conditions"] = ["monitor_degraded"]
        diff = self.client.post("/settings/config/diff", headers=self.headers, json={"config": {"notifications": modified}})
        self.assertEqual(diff.status_code, 200, diff.text)
        entry = next(item for item in diff.json()["changes"] if item["path"] == "notifications.policies")
        self.assertEqual(entry["before"][0]["trigger"], saved)
        self.assertEqual(entry["after"][0]["trigger"]["conditions"], ["monitor_degraded"])
        self.put_config({"notifications": modified})
        restored = self.client.post(f"/settings/config/backups/{backup_id}/restore", headers=self.headers, json={"confirm": True})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(self.snapshot("/settings/config")["config"]["notifications"]["policies"], settings["notifications"]["policies"])

    def test_node_port_keys_are_strict_and_mapping_neither_changes_fingerprint_nor_blocks_deletion(self):
        raw = load_raw_config()
        node = raw["nodes"][0]
        self.put_config({"cores": [*raw["cores"], {**raw["cores"][0], "id": "default"}],
                         "nodes": [*raw["nodes"], {**node, "core_id": "default"}]})
        proxy = proxy_config("default")
        self.put_config({"proxy": proxy})
        before = api.task_center.runtime_fingerprint()
        for key, value in (("01", 8388), ("-1", 8388), ("１", 8388), ("1", True), ("1", 8389)):
            with self.subTest(key=key, value=value):
                proxy["cores"]["default"]["node_ports"] = {key: value}
                self.put_config({"proxy": proxy}, expected_status=422)
        proxy["cores"]["default"]["node_ports"] = {"0": 8388}
        self.put_config({"proxy": proxy})
        self.assertEqual(api.config.proxy.cores["default"].node_ports, {"0": 8388})
        index = node["node_id"]
        proxy["cores"]["default"]["node_ports"] = {str(index): 8388}
        self.put_config({"proxy": proxy})
        self.assertEqual(api.task_center.runtime_fingerprint(), before)
        response = self.client.request("DELETE", f"/nodes/{index}", headers=self.headers, json={"quit_running": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get(f"/nodes/{index}", headers=self.headers).status_code, 404)
        remaining = [node for node in load_raw_config()["nodes"] if node["core_id"] != "default"]
        self.put_config({"nodes": remaining})
        self.assertEqual(api.config.proxy.cores["default"].node_ports, {str(index): 8388})

    def test_fake_smtp_global_and_core_matching_disabled_options_and_persistent_cooldown(self):
        raw = load_raw_config()
        raw["cores"].extend({**raw["cores"][0], "id": name} for name in ("OfflineCore", "DisabledCore"))
        proxy = proxy_config(self.core_id)
        primary = proxy["cores"][self.core_id]
        primary["ddns"] = {"enabled": True}
        primary["slots"].extend({"slot_id": slot, "egress_type": "socks5", "egress_id": exit_id}
                                for slot, exit_id in (("slotB", "exitB"), ("slotC", "exitC")))
        proxy["egresses"].append({"id": "exitC", "host": "192.0.2.31", "port": 1080})
        for name, enabled in (("OfflineCore", True), ("DisabledCore", False)):
            extra = proxy["cores"][name] = {**deepcopy(primary), "enabled": enabled}
            extra["ddns"] = {"enabled": False}
        notifications = sample_notifications()
        notifications["policies"] = [
            proxy_policy("all_proxies"),
            proxy_policy("current_core", core_id=self.core_id),
            proxy_policy("disabled_core", core_id="DisabledCore"),
            proxy_policy("disabled_policy", enabled=False),
            proxy_policy("historical_only", core_id="OfflineCore", conditions=("gateway_error",)),
        ]
        self.put_config({"cores": raw["cores"], "proxy": proxy, "notifications": notifications})
        conn = self.connect(self.core_id)
        hist = self.connect("OfflineCore")
        self.report(hist, {"state": "error"})
        asyncio.run(api.core_registry.unregister("OfflineCore", hist))
        self.report(conn, {
            "state": "running", "config_error": SOCKS_PASSWORD, "monitor_degraded": True,
            "ddns": {"last_error": "failed at 192.0.2.12"},
            "egresses": [
                {"egress_id": "exitA", "name": SOCKS_USERNAME, "auto_disabled": True, "last_ok": False},
                {"egress_id": "exitB", "last_ok": False},
                {"egress_id": "exitC", "manual_disabled": True, "last_ok": False},
                {"egress_id": "Unbound", "auto_disabled": True, "last_ok": False},
            ],
        })
        options = {"config": api.config, "task_center": api.task_center, "operational_events": api.operational_events}
        state_path = api.PROJECT_ROOT / "data" / "proxy_notification_test.sqlite3"
        now = datetime(2026, 7, 5, 12)
        service = NotificationService(**options, state_store=NotificationStateStore(state_path))
        self.assertEqual(asyncio.run(service.evaluate_once(now=now))[0]["status"], "not_triggered")
        service.update_context(config=api.config, core_registry=api.core_registry)

        with patch("backend.notifications.smtplib.SMTP_SSL") as smtp:
            send = smtp.return_value.__enter__.return_value.send_message
            send.return_value = {}
            statuses = [item["status"] for item in asyncio.run(service.evaluate_once(now=now))]
            self.assertEqual(statuses, ["sent", "sent", "not_triggered", "disabled", "not_triggered"])
            global_body, core_body = [call.args[0].get_content() for call in send.call_args_list]
            self.assertIn("OfflineCore", global_body)
            self.assertIn("代理网关离线", global_body)
            self.assertNotIn("OfflineCore", core_body)
            for body in (global_body, core_body):
                for phrase in ("代理网关或配置应用异常", "代理监控降级", "DDNS 同步失败", "出口被自动禁用", "出口健康检查失败"):
                    self.assertIn(phrase, body)
                for forbidden in ("DisabledCore", "Unbound", "exitC", SOCKS_USERNAME, SOCKS_PASSWORD, "192.0.2.12"):
                    self.assertNotIn(forbidden, body)
                self.assertEqual(body.count("出口健康检查失败"), 1)
                self.assertIn("exitB (exitB)：出口健康检查失败", body)
            restarted = NotificationService(
                **options, core_registry=api.core_registry, state_store=NotificationStateStore(state_path),
            )
            statuses = [item["status"] for item in asyncio.run(restarted.evaluate_once(now=now + timedelta(minutes=10)))]
            self.assertEqual(statuses, ["cooldown", "cooldown", "not_triggered", "disabled", "not_triggered"])
            self.assertEqual(send.call_count, 2)

    def test_proxy_trigger_rejects_missing_invalid_and_legacy_fields_and_node_scope(self):
        policy = proxy_policy("proxy")
        for trigger in (
            {"type": "proxy_anomaly"}, {"type": "proxy_anomaly", "conditions": []},
            {"type": "proxy_anomaly", "conditions": "gateway_error"},
            {"type": "proxy_anomaly", "conditions": ["unknown"]},
            {**policy["trigger"], "threshold": 1}, {**policy["trigger"], "window_minutes": 1},
        ):
            with self.subTest(trigger=trigger), self.assertRaises(ValueError):
                parse_notifications({"policies": [{**policy, "trigger": trigger}]})
        with self.assertRaisesRegex(ValueError, "only supports global/core"):
            parse_notifications({"policies": [{**policy, "scope": {"type": "node", "core_id": "default", "node_id": 1}}]})
