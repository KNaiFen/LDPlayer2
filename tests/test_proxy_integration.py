from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import websockets

from backend import api
from backend.proxy_service import _status, attach_nodes_proxy_info
from ldplayer2_core.auto_restart import ProcessSupervisor
from ldplayer2_core.config import load_raw_config, parse_config, write_raw_config
from ldplayer2_core.proxy_bridge import ProxyBridge
from ldplayer2_core.proxy_config import ProxySettings, build_core_gateway_payload, gateway_config_version, parse_proxy_settings
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from run_core_agent import CoreAgent
from scripts.import_ss2socks5_config import _sqlite_ro_uri, migrate_history
from ss2socks5.config import MonitorConfig, atomic_write_json, load_json_object, parse_gateway_config
from ss2socks5.ddns_receiver import verify_ddns_request_auth
from ss2socks5.gateway import ProxyGateway, send_gateway_control_request
from ss2socks5.monitor import close_writer, probe_upstream
from ss2socks5.shadowsocks import ShadowsocksStreamReader, ShadowsocksStreamWriter, encode_target_address
from tests.helpers import auth_headers
from tests.test_core_agent_test_mode import test_config as core_agent_fixture
from tests.test_proxy_gateway import HOST, METHOD, PASSWORD, free_port, gateway_config, until
from tests.testdata.harness import seeded_backend_client


ROOT = Path(__file__).resolve().parents[1]
SOCKS_PASSWORD = "synthetic-socks-password--729"
SOCKS_USERNAME = "synthetic-socks-user--729"
SS_PASSWORD = "synthetic-shadowsocks-password--173"
RECEIVER_TOKEN = "synthetic-receiver-token--913"
OTHER_TOKEN = "synthetic-other-receiver--397"


def proxy_config(core_id: str) -> dict:
    return {
        "egresses": [
            {"id": "exitA", "host": HOST, "port": 1080, "username": SOCKS_USERNAME,
             "password": SOCKS_PASSWORD, "receiver_id": "receiverA"},
            {"id": "exitB", "host": HOST, "port": 1081, "receiver_id": "receiverB"},
        ],
        "receivers": [
            {"id": "receiverA", "host": HOST, "ddns_api_port_lan": 8080, "token": RECEIVER_TOKEN},
            {"id": "receiverB", "host": HOST, "token": OTHER_TOKEN},
        ],
        "cores": {
            core_id: {
                "enabled": True, "shadowsocks": {"password": SS_PASSWORD, "listen_port_start": 8388},
                "slots": [{"slot_id": "slotA", "egress_type": "socks5", "egress_id": "exitA",
                           "monitor_enabled": True, "ddns_enabled": True}],
            }
        },
    }


class ProxySettingsIntegrationTests(unittest.TestCase):
    def test_monitor_target_host_accepts_only_dns_names_and_usable_ip_addresses(self):
        proxy = proxy_config("CoreA")
        monitor = proxy["cores"]["CoreA"]["monitor"] = {"enabled": True, "auto_disable_enabled": True}
        longest_name = ".".join(["a" * 63] * 3 + ["b" * 61])
        for host in ("223.5.5.5", " 127.0.0.1 ", "2001:db8::2", "::1", "localhost",
                     "connectivitycheck.platform.hicloud.com", "a-1.example.", longest_name + "."):
            with self.subTest(host=host):
                monitor["target_host"] = host
                self.assertEqual(parse_proxy_settings(proxy, {"CoreA"}).cores["CoreA"].monitor.target_host, host.strip())
        for host in ("https://www.baidu.com/", "example.org/path", "223.5.5.5:443", "[::1]:443",
                     "0.0.0.0", "::", "::ffff:0.0.0.0", "fe80::1%5", "999.999.999.999",
                     "not a host", "a\tb", "a_b", "-a.example", "a-.example", "a..b", "a..", ".",
                     "a" * 64, longest_name + "b"):
            with self.subTest(host=host), self.assertRaisesRegex(
                ValueError, r"^monitor\.target_host must be a valid hostname or IP address$",
            ):
                monitor["target_host"] = host
                parse_proxy_settings(proxy, {"CoreA"})

    def test_shared_v2_receiver_requires_distinct_enabled_sources(self):
        proxy = proxy_config("CoreA")
        proxy["cores"]["CoreA"].update(ddns={"enabled": True}, source_id="token")
        proxy["cores"]["CoreB"] = deepcopy(proxy["cores"]["CoreA"])
        receivers = proxy["receivers"][0]
        core_ids = set(proxy["cores"])
        receivers["protocol_version"] = "1"
        proxy["cores"]["CoreB"]["enabled"] = False
        self.assertEqual(parse_proxy_settings(proxy, core_ids).receivers[0].protocol_version, 1)
        proxy["cores"]["CoreB"]["enabled"] = True
        for invalid in (True, False, 2.0, "3", 0, 3):
            receivers["protocol_version"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "protocol_version"):
                parse_proxy_settings(proxy, core_ids)
        receivers["protocol_version"] = "2"
        with self.assertRaisesRegex(ValueError, "unique DDNS source_id.*CoreA.*CoreB.*token"):
            parse_proxy_settings(proxy, core_ids)
        duplicate = deepcopy(proxy["cores"]["CoreB"]["slots"][0])
        proxy["cores"]["CoreA"]["slots"].append({**duplicate, "slot_id": "secondSlot"})
        proxy["cores"]["CoreB"]["slots"][0]["enabled"] = False
        self.assertEqual(len(parse_proxy_settings(proxy, core_ids).cores), 2)
        proxy["cores"]["CoreB"]["slots"][0]["enabled"] = True
        proxy["cores"]["CoreB"]["source_id"] = "bad id"
        with self.assertRaisesRegex(ValueError, "v2 DDNS source_id"):
            parse_proxy_settings(proxy, core_ids)
        proxy["cores"]["CoreB"]["source_id"] = "username"
        self.assertEqual(parse_proxy_settings(proxy, core_ids).receivers[0].protocol_version, 2)

    def test_config_defaults_references_and_single_core_receiver_ddns(self):
        with seeded_backend_client(multi_core=True) as client:
            raw = load_raw_config()
            self.assertEqual(parse_config(raw).proxy, ProxySettings())
            second = raw["cores"][0]["id"]
            first = "ProxyOnlyCore"
            raw["cores"].append({**raw["cores"][0], "id": first, "token": token_urlsafe(32)})
            write_raw_config(raw)
            proxy = proxy_config(first)
            proxy["cores"][first]["ddns"] = {"enabled": True}
            proxy["cores"][second] = deepcopy(proxy["cores"][first])
            with self.assertRaisesRegex(ValueError, "only one Core"):
                parse_config({**raw, "proxy": proxy})
            proxy["cores"][second]["slots"][0]["ddns_enabled"] = False
            self.assertTrue(parse_config({**raw, "proxy": proxy}).proxy.cores[second].enabled)
            proxy["cores"].pop(second)
            headers = auth_headers(client)
            settings = client.put("/settings/config", headers=headers, json={"config": {"proxy": proxy}})
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertEqual(settings.json()["proxy_references"]["egresses"]["exitA"], [
                {"core_id": first, "slot_id": "slotA"},
            ])
            for key in ("egresses", "receivers"):
                edited = deepcopy(settings.json()["config"]["proxy"])
                edited[key].pop(0)
                response = client.put("/settings/config", headers=headers, json={"config": {"proxy": edited}})
                self.assertEqual(response.status_code, 409, response.text)
            edited = deepcopy(settings.json()["config"]["proxy"])
            edited["receivers"][0]["danted_restart_command"] = ["ignored"]
            invalid = client.put("/settings/config", headers=headers, json={"config": {"proxy": edited}})
            self.assertEqual(invalid.status_code, 422, invalid.text)
            other_cores = [core for core in raw["cores"] if core["id"] != first]
            deleting = {"cores": other_cores}
            conflict = client.put("/settings/config", headers=headers, json={"config": deleting})
            self.assertEqual(conflict.status_code, 409, conflict.text)
            proxy["cores"][first]["enabled"] = False
            disabled = client.put("/settings/config", headers=headers, json={"config": {"proxy": proxy}})
            self.assertEqual(disabled.status_code, 200, disabled.text)
            removed = client.put("/settings/config", headers=headers, json={"config": deleting})
            self.assertEqual(removed.status_code, 200, removed.text)
            self.assertNotIn(first, removed.json()["config"]["proxy"]["cores"])

    def test_settings_projection_backup_diff_secret_merge_and_receiver_download(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core = api.config.cores[0].id
            incoming = proxy_config(core)
            saved = client.put("/settings/config", json={"config": {"proxy": incoming}}, headers=headers)
            self.assertEqual(saved.status_code, 200, saved.text)
            get = client.get("/settings/config", headers=headers)
            overview = client.get("/proxy/overview", headers=headers)
            detail = client.get(f"/proxy/cores/{core}", headers=headers)
            for response in (saved, get, overview, detail):
                self.assertEqual(response.status_code, 200, response.text)
                for secret in (SOCKS_PASSWORD, SS_PASSWORD, RECEIVER_TOKEN, OTHER_TOKEN):
                    self.assertNotIn(secret, response.text)
            self.assertEqual(detail.json()["egresses"][0]["windows"]["7d"]["samples"], 0)
            self.assertEqual([item["id"] for item in detail.json()["receivers"]], ["receiverA"])
            self.assertTrue(get.json()["config"]["proxy"]["egresses"][0]["password_configured"])
            downloaded = client.post("/proxy/receivers/receiverA/export-config", headers=headers)
            self.assertEqual(downloaded.status_code, 200, downloaded.text)
            self.assertEqual(downloaded.headers["cache-control"], "no-store")
            self.assertEqual(downloaded.headers["pragma"], "no-cache")
            self.assertEqual(downloaded.headers["content-disposition"], 'attachment; filename="receiver-receiverA.json"')
            self.assertEqual(downloaded.json()["ddns"]["token"], RECEIVER_TOKEN)
            self.assertNotIn(SOCKS_PASSWORD, downloaded.text)
            self.assertNotIn(OTHER_TOKEN, downloaded.text)
            self.assertEqual(client.post("/proxy/receivers/receiverB/export-config", headers=headers).status_code, 422)

            raw = get.json()["config"]["proxy"]
            raw["egresses"].reverse()
            socks = next(item for item in raw["egresses"] if item["id"] == "exitA")
            socks["password"] = ""
            raw["cores"][core]["shadowsocks"]["password"] = ""
            unchanged = client.put("/settings/config", json={"config": {"proxy": raw}}, headers=headers)
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            self.assertEqual(api.config.proxy.egresses[-1].password, SOCKS_PASSWORD)
            self.assertEqual(api.config.proxy.cores[core].shadowsocks.password, SS_PASSWORD)
            self.assertEqual(api.config.proxy.receivers[0].token, RECEIVER_TOKEN)

            old_id = api.config_backups.create(load_raw_config(), reason="proxy_test", changed_fields=[])["id"]
            socks["password"] = "new-synthetic-socks-password--912"
            raw["receivers"][0]["token"] = "new-synthetic-token--281"
            changed = client.put("/settings/config", json={"config": {"proxy": raw}}, headers=headers)
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual(api.config.proxy.egresses[-1].password, socks["password"])
            diff = client.get(f"/settings/config/backups/{old_id}/diff", headers=headers)
            self.assertEqual(diff.status_code, 200, diff.text)
            for secret in (SOCKS_USERNAME, SOCKS_PASSWORD, socks["password"], RECEIVER_TOKEN, raw["receivers"][0]["token"]):
                self.assertNotIn(secret, diff.text)
            self.assertIn("***", diff.text)
            self.assertEqual(client.get(f"/settings/backups/{old_id}/diff", headers=headers).json(), diff.json())
            socks.update(clear_password=True, password="")
            cleared = client.put("/settings/config", json={"config": {"proxy": raw}}, headers=headers)
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertFalse(cleared.json()["config"]["proxy"]["egresses"][-1]["password_configured"])
            self.assertIsNone(api.config.proxy.egresses[-1].username)
            self.assertNotIn("clear_password", load_raw_config()["proxy"]["egresses"][-1])

    def test_all_proxy_routes_require_management_bearer(self):
        with seeded_backend_client() as client:
            for method, path in (
                ("GET", "/overview"), ("GET", "/cores/default"), ("POST", "/cores/default/probe"),
                ("POST", "/cores/default/ddns/sync"), ("POST", "/cores/default/restart"),
                ("POST", "/cores/default/egresses/exitA/disable"), ("POST", "/cores/default/egresses/exitA/release"),
                ("POST", "/receivers/receiverA/export-config"),
                ("POST", "/receivers/receiverA/revoke-source"),
            ):
                with self.subTest(path=path):
                    self.assertEqual(client.request(method, "/proxy" + path).status_code, 401)

    def test_v2_overview_and_detail_preserve_source_ids_and_latest_snapshot(self):
        with seeded_backend_client(multi_core=True) as client:
            headers = auth_headers(client)
            first, second = api.config.cores[:2]
            proxy = proxy_config(first.id)
            proxy["cores"][first.id].update(ddns={"enabled": True}, source_id="token")
            proxy["cores"][second.id] = deepcopy(proxy["cores"][first.id])
            proxy["cores"][second.id].update(source_id="username", enabled=False)
            proxy["receivers"][0].update(protocol_version=2, ddns_api_port_wan=8081)
            self.assertEqual(client.put("/settings/config", json={"config": {"proxy": proxy}}, headers=headers).status_code, 200)
            sources = {"token": "192.0.2.10", "username": "192.0.2.20"}
            endpoint = f"http://{HOST}:8081/sync-source-ip/v2"

            async def report():
                old = await api.core_registry.register(first.id, AsyncMock(), {"proxy_gateway": True})
                await api.core_registry.handle_message(old, {"type": "core.proxy.status", "payload": {
                    "state": "running", "ddns": {"receivers": {"receiverA": {
                        "endpoint": endpoint, "protocol_version": 2, "last_synced_at": 200.0, "active_sources": sources,
                        "token": RECEIVER_TOKEN, "nested": {"username": SOCKS_USERNAME},
                    }}},
                }})
                await api.core_registry.unregister(first.id, old)
                online = await api.core_registry.register(second.id, AsyncMock(), {"proxy_gateway": True})
                await api.core_registry.handle_message(online, {"type": "core.proxy.status", "payload": {
                    "state": "running", "ddns": {"receivers": {"receiverA": {
                        "endpoint": endpoint, "protocol_version": 2, "last_synced_at": 100.0,
                        "active_sources": {"token": sources["token"]},
                    }}},
                }})

            asyncio.run(report())
            detail = client.get(f"/proxy/cores/{first.id}", headers=headers).json()
            runtime = detail["ddns"]["receivers"]["receiverA"]
            self.assertEqual((runtime["protocol_version"], runtime["active_sources"]), (2, sources))
            self.assertNotIn(RECEIVER_TOKEN, json.dumps(detail))
            self.assertNotIn(SOCKS_USERNAME, json.dumps(detail))
            overview = client.get("/proxy/overview", headers=headers).json()
            self.assertEqual(overview["receivers"][0], {
                "id": "receiverA", "name": "receiverA", "protocol_version": 2, "host": HOST,
                "ddns_api_port_lan": 8080, "ddns_api_port_wan": 8081, "api_path": "/sync-source-ip",
                "transport": "http",
                "token_configured": True, "bound_ddns_cores": [
                    {"core_id": first.id, "name": first.name, "source_id": "token", "enabled": True},
                    {"core_id": second.id, "name": second.name, "source_id": "username", "enabled": False},
                ],
                "last_synced_sources": sources, "last_synced_at": 200.0,
                "last_revoked_sources": None, "last_revoked_at": None,
            })
            exported = client.post("/proxy/receivers/receiverA/export-config", headers=headers)
            self.assertEqual(exported.json()["ddns"]["protocol_version"], 2)

    def test_tcp_receiver_revoke_maps_errors_and_validates_v2_envelope(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            proxy = {"receivers": [{
                "id": "tcp", "host": HOST, "protocol_version": 2, "transport": "tcp",
                "ddns_api_port_wan": 8081, "token": RECEIVER_TOKEN,
            }]}
            saved = client.put("/settings/config", json={"config": {"proxy": proxy}}, headers=headers)
            self.assertEqual(saved.status_code, 200, saved.text)
            valid_body = {
                "ok": True, "protocol_version": 2, "action": "remove", "source_id": "token",
                "changed": True, "sources": {},
            }
            exchange = AsyncMock(side_effect=[
                {"status": 500, "detail": "failed"}, TimeoutError(), OSError("offline"),
                {"status": 200, "body": {}}, {"status": 200, "body": valid_body},
            ])
            with patch("backend.proxy_service.ddns_tcp.exchange_tcp", exchange):
                results = [client.post("/proxy/receivers/tcp/revoke-source", json={"source_id": "token"}, headers=headers)
                           for _ in range(5)]
            self.assertEqual([result.status_code for result in results], [502, 503, 503, 502, 200])
            self.assertEqual(exchange.await_args.kwargs["op"], "ddns_v2")

    def test_node_proxy_attachment_builds_status_and_name_maps_once_per_core(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core = api.config.cores[0]
            nodes = [node for node in api.config.nodes if node.core_id == core.id]
            proxy = proxy_config(core.id)
            proxy["cores"][core.id]["node_ports"] = {str(node.node_id): 8388 for node in nodes}
            saved = client.put("/settings/config", json={"config": {"proxy": proxy}}, headers=headers)
            self.assertEqual(saved.status_code, 200, saved.text)
            import backend.proxy_service as service
            with (
                patch.object(service, "proxy_egress_statuses", wraps=service.proxy_egress_statuses) as status_maps,
                patch.object(service, "bound_egress_names", wraps=service.bound_egress_names) as name_maps,
            ):
                attached = attach_nodes_proxy_info(
                    [{"core_id": core.id, "node_id": nodes[index % len(nodes)].node_id} for index in range(72)],
                    api.config, api.core_registry,
                )
            self.assertEqual(len(attached), 72)
            self.assertEqual(status_maps.call_count, 1)
            self.assertEqual(name_maps.call_count, 1)

    def test_v2_revoke_unbound_receiver_checks_protocol_records_event_and_prunes_on_deletion(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            proxy = {"receivers": [
                {"id": "shared", "host": HOST, "protocol_version": 2, "ddns_api_port_wan": 8081, "token": RECEIVER_TOKEN},
                {"id": "legacy", "host": HOST},
                {"id": "incomplete", "host": HOST, "protocol_version": 2, "token": RECEIVER_TOKEN},
            ]}

            def save():
                result = client.put("/settings/config", json={"config": {"proxy": proxy}}, headers=headers)
                self.assertEqual(result.status_code, 200, result.text)

            save()
            path = "/proxy/receivers/shared/revoke-source"
            overview = client.get("/proxy/overview", headers=headers).json()
            self.assertEqual(overview["receivers"][0]["bound_ddns_cores"], [])
            self.assertIsNone(overview["receivers"][0]["last_revoked_at"])
            body = {"source_id": "token"}
            for receiver_id, expected in (("unknown", 404), ("legacy", 409), ("incomplete", 422)):
                response = client.post(f"/proxy/receivers/{receiver_id}/revoke-source", json=body, headers=headers)
                self.assertEqual(response.status_code, expected, response.text)
            for invalid in ({"source_id": "bad id"}, {"source_id": "token\n"}, {"source_id": True}, {**body, "ip": "192.0.2.4"}):
                self.assertEqual(client.post(path, json=invalid, headers=headers).status_code, 422)

            expected_sources = {"username": "192.0.2.20"}
            valid = {"ok": True, "protocol_version": 2, "action": "remove", **body,
                     "changed": True, "sources": expected_sources}
            cases = [
                ("timeout", 503), ("connect", 503), (404, 502),
                ({**valid, "protocol_version": 1}, 502),
                ({**valid, "sources": {**expected_sources, "token": "192.0.2.10"}}, 502),
                ({**valid, "action": "upsert"}, 502),
                ({**valid, "changed": "true"}, 502),
                ({**valid, "source_id": "username"}, 502),
                (valid, 200), ({**valid, "changed": False}, 200),
            ]
            responses = iter(result for result, _ in cases)
            endpoint = api.config.proxy.receivers[0]

            def handle(request):
                self.assertEqual(str(request.url), f"http://{HOST}:8081/sync-source-ip/v2")
                self.assertEqual(json.loads(request.content), {"protocol_version": 2, "source_id": "token", "action": "remove"})
                self.assertTrue(verify_ddns_request_auth(endpoint, request.headers, request.content))
                result = next(responses)
                if result == "timeout":
                    raise httpx.ReadTimeout("fixture timeout")
                if result == "connect":
                    raise httpx.ConnectError("fixture connection refusal")
                if type(result) is int:
                    return httpx.Response(result)
                return httpx.Response(200, json=result)

            client_class = httpx.AsyncClient
            with patch("backend.proxy_service.httpx.AsyncClient",
                       side_effect=lambda **kwargs: client_class(transport=httpx.MockTransport(handle), **kwargs)) as factory:
                for receipt, expected in cases:
                    result = client.post(path, json=body, headers=headers)
                    self.assertEqual(result.status_code, expected, result.text)
                    if expected == 200:
                        self.assertEqual(result.json(), {
                            "ok": True, "receiver_id": "shared", "source_id": "token",
                            "changed": receipt["changed"], "sources": expected_sources,
                        })
                    else:
                        self.assertNotIn("shared", api.proxy_receiver_revocations)
                        if receipt == "timeout":
                            self.assertIn("idempotent", result.json()["detail"])
                factory.assert_called_with(timeout=10.0, trust_env=False)

            overview = client.get("/proxy/overview", headers=headers).json()["receivers"][0]
            self.assertEqual(overview["last_revoked_sources"], expected_sources)
            self.assertTrue(overview["last_revoked_at"].endswith("+00:00"))
            self.assertTrue(flush_sqlite_background_writes(timeout=5))
            events = client.get("/dashboard/events?category=proxy", headers=headers).json()["events"]
            self.assertEqual(len(events), 2)
            for event in events:
                self.assertEqual(event["action"], "ddns_source_revoked")
                self.assertEqual(event["severity"], "info")
                self.assertEqual(event["payload"], {"receiver_id": "shared", "receiver_name": "shared", "source_id": "token"})
            removed = proxy["receivers"].pop(0)
            save()
            proxy["receivers"].insert(0, removed)
            save()
            self.assertIsNone(client.get("/proxy/overview", headers=headers).json()["receivers"][0]["last_revoked_at"])

    def test_receiver_endpoint_change_isolates_old_sync_and_clears_revocation(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core_id = api.config.cores[0].id
            proxy = proxy_config(core_id)
            receiver = {**proxy["receivers"][0], "protocol_version": 2, "ddns_api_port_wan": 8081}
            proxy["receivers"][0] = receiver

            def save():
                result = client.put("/settings/config", json={"config": {"proxy": proxy}}, headers=headers)
                self.assertEqual(result.status_code, 200, result.text)

            save()
            source_id = api.config.proxy.cores[core_id].source_id
            synced = {source_id: "192.0.2.10"}

            async def report():
                conn = await api.core_registry.register(core_id, AsyncMock(), {"proxy_gateway": True})
                await api.core_registry.handle_message(conn, {"type": "core.proxy.status", "payload": {
                    "state": "running", "ddns": {"receivers": {"receiverA": {
                        "endpoint": f"http://{HOST}:8081/sync-source-ip/v2", "protocol_version": 2,
                        "last_synced_at": 100.0, "active_sources": synced,
                    }}},
                }})
                await api.core_registry.unregister(core_id, conn)

            asyncio.run(report())
            receipt = {"ok": True, "protocol_version": 2, "action": "remove", "source_id": source_id,
                       "changed": True, "sources": {}}
            client_class = httpx.AsyncClient
            transport = httpx.MockTransport(lambda request: httpx.Response(200, json=receipt))
            with patch("backend.proxy_service.httpx.AsyncClient",
                       side_effect=lambda **kwargs: client_class(transport=transport, **kwargs)):
                for change in ({"host": "192.0.2.55"}, {"ddns_api_port_wan": 8082}, {"ddns_api_port_wan": None},
                               {"api_path": "/new-sync"}, {"protocol_version": 1}):
                    with self.subTest(change=change):
                        proxy["receivers"][0] = receiver
                        save()
                        revoke = client.post("/proxy/receivers/receiverA/revoke-source",
                                             json={"source_id": source_id}, headers=headers)
                        self.assertEqual(revoke.status_code, 200, revoke.text)
                        before = client.get("/proxy/overview", headers=headers).json()["receivers"][0]
                        self.assertEqual((before["last_synced_sources"], before["last_revoked_sources"]), (synced, {}))

                        proxy["receivers"][0] = {**receiver, **change}
                        save()
                        after = client.get("/proxy/overview", headers=headers).json()["receivers"][0]
                        for field in ("last_synced_sources", "last_synced_at", "last_revoked_sources", "last_revoked_at"):
                            self.assertIsNone(after[field], field)
                        detail = client.get(f"/proxy/cores/{core_id}", headers=headers).json()
                        runtime = detail["ddns"]["receivers"]["receiverA"]
                        self.assertIsNone(runtime["active_sources"])
                        self.assertNotIn("last_revoked_sources", runtime)
                        self.assertNotIn("receiverA", api.proxy_receiver_revocations)

    def test_authenticated_operations_forward_only_typed_commands(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core = api.config.cores[0]
            prefix = f"/proxy/cores/{core.id}"
            configured = client.put("/settings/config", json={"config": {"proxy": proxy_config(core.id)}}, headers=headers)
            self.assertEqual(configured.status_code, 200, configured.text)
            self.assertEqual(client.post(f"{prefix}/probe", headers=headers).status_code, 503)
            connection = asyncio.run(api.core_registry.register(core.id, AsyncMock(), {"proxy_gateway": True}))
            with patch.object(api.core_registry, "request", AsyncMock(return_value={"ok": True, "accepted": True, "op_id": "op"})) as remote:
                restart_body = {"expected_instance_id": "instance", "target_config_version": "v1"}
                for path, body, command, payload in (
                    ("/probe", None, "proxy_probe_now", {}),
                    ("/ddns/sync", None, "proxy_ddns_sync_now", {}),
                    ("/restart", restart_body, "proxy_restart", restart_body),
                    ("/egresses/exitA/disable", {"duration_seconds": 60}, "proxy_set_egress_disable",
                     {"egress_id": "exitA", "duration_seconds": 60.0, "reason": ""}),
                    ("/egresses/exitA/release", None, "proxy_release_egress_disable",
                     {"egress_id": "exitA", "target": "all", "reason": ""}),
                ):
                    response = client.post(prefix + path, json=body, headers=headers)
                    expected = {"ok": True, "accepted": True, "op_id": "op"}
                    if path == "/probe":
                        expected.update(probe_round=None, instance_id=None)
                    self.assertEqual(response.json(), expected)
                    remote.assert_awaited_with(core.id, command, payload, timeout=5)
                for probe_response in (
                    {"ok": True, "accepted": True, "op_id": "op", "probe_round": 6, "instance_id": "gateway-instance"},
                    {"ok": True, "accepted": True, "op_id": "op", "probe_round": None,
                     "reason": "no_monitored_egresses"},
                ):
                    remote.return_value = probe_response
                    response = client.post(f"{prefix}/probe", headers=headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), {"instance_id": None, **probe_response})
                self.assertEqual(client.post(f"{prefix}/egresses/exitB/release", headers=headers).status_code, 404)
                self.assertEqual(client.post(f"{prefix}/egresses/exitA/disable", json={"duration_seconds": 0}, headers=headers).status_code, 422)
            asyncio.run(api.core_registry.unregister(core.id, connection))

    def test_proxy_restart_api_requires_both_versions(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            path = f"/proxy/cores/{api.config.cores[0].id}/restart"
            with patch.object(api.core_registry, "request", AsyncMock()) as remote:
                self.assertEqual(client.post(path, headers=headers).status_code, 422)
                for body, field in (
                    ({}, "expected_instance_id"),
                    ({"target_config_version": "v1"}, "expected_instance_id"),
                    ({"expected_instance_id": "instance"}, "target_config_version"),
                    ({"expected_instance_id": "", "target_config_version": "v1"}, "expected_instance_id"),
                    ({"expected_instance_id": "instance", "target_config_version": ""}, "target_config_version"),
                ):
                    with self.subTest(body=body):
                        result = client.post(path, json=body, headers=headers)
                        self.assertEqual(result.status_code, 422)
                        self.assertIn(["body", field], [error["loc"] for error in result.json()["detail"]])
                remote.assert_not_awaited()

    def test_ws_hello_excludes_secrets_then_sends_only_bound_proxy_config(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core = api.config.cores[0]
            response = client.put("/settings/config", headers=headers, json={"config": {"proxy": proxy_config(core.id)}})
            self.assertEqual(response.status_code, 200, response.text)
            with client.websocket_connect("/core/ws") as ws:
                ws.send_json({"type": "core.hello", "payload": {
                    "core_id": core.id, "token": core.token, "capabilities": {"proxy_gateway": True},
                }})
                hello = ws.receive_json()
                self.assertEqual(hello["type"], "core.hello.ok")
                for secret in (SOCKS_PASSWORD, SS_PASSWORD, RECEIVER_TOKEN, OTHER_TOKEN):
                    self.assertNotIn(secret, json.dumps(hello))
                update = ws.receive_json()
                self.assertEqual(update["type"], "core.proxy.config.update")
                parsed = parse_gateway_config(update["payload"])
                self.assertEqual(list(parsed.socks5_egresses), ["exitA"])
                self.assertEqual(list(parsed.receivers), ["receiverA"])
                self.assertEqual(parsed.socks5_egresses["exitA"].password, SOCKS_PASSWORD)
                self.assertEqual(parsed.receivers["receiverA"].token, RECEIVER_TOKEN)


class ProxyWSIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_retries_hot_persist_failure_and_new_version_bypasses_backoff(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = gateway_config(free_port())
        desired = root / "desired_config.json"
        atomic_write_json(desired, config)
        gateway = ProxyGateway(config.core_id, root)
        self.addAsyncCleanup(gateway.close)
        await gateway.start()
        bridge = ProxyBridge(root, config.core_id)
        bridge.notify_retry_delays = (0.1, 0.3, 0.6)
        attempts = []

        def flaky_write(path, payload, **kwargs):
            if path.name == "active_config.json":
                version = payload.config_version
                attempts.append(version)
                if attempts.count(version) == 1 and version in ("v2", "v3"):
                    raise OSError("temporary active write failure")
            return atomic_write_json(path, payload, **kwargs)

        with (
            patch("ss2socks5.gateway.atomic_write_json", side_effect=flaky_write),
            patch("ldplayer2_core.proxy_bridge.monotonic", return_value=100) as clock,
        ):
            atomic_write_json(desired, replace(config, config_version="v2"))
            failed = await bridge.status()
            self.assertEqual((failed["state"], failed["active_config_version"], failed["desired_config_version"]),
                             ("running", "v1", "v2"))
            self.assertIn("temporary active write failure", failed["last_apply_error"])
            self.assertIsNone(bridge.notified)
            self.assertEqual((await bridge.status())["active_config_version"], "v1")
            self.assertEqual(attempts, ["v2"])
            clock.return_value = 100.11
            recovered = await bridge.status()
            self.assertEqual(recovered["active_config_version"], "v2")
            self.assertIsNone(recovered["last_apply_error"])
            self.assertEqual(bridge.notified, (gateway.instance_id, "v2"))
            atomic_write_json(desired, replace(config, config_version="v3"))
            self.assertEqual((await bridge.status())["active_config_version"], "v2")
            atomic_write_json(desired, replace(config, config_version="v4"))
            self.assertEqual((await bridge.status())["active_config_version"], "v4")
            self.assertEqual(attempts, ["v2", "v2", "v3", "v4"])
            atomic_write_json(desired, replace(
                config, config_version="v5", shadowsocks=replace(config.shadowsocks, password="pending"),
                proxy_defaults=replace(config.proxy_defaults, idle_timeout_seconds=8),
            ))
            pending = await bridge.status()
            self.assertTrue(pending["restart_required"])
            self.assertEqual(bridge.notified, (gateway.instance_id, "v5"))
            self.assertEqual(gateway.active.proxy_defaults.idle_timeout_seconds, 8)
            await bridge.status()
            self.assertEqual(attempts, ["v2", "v2", "v3", "v4", "v4"])
            atomic_write_json(desired, replace(config, config_version="v4"))
            rolled_back = await bridge.status()
            self.assertFalse(rolled_back["restart_required"])
            self.assertEqual(gateway.active.proxy_defaults, config.proxy_defaults)

    async def test_bridge_keeps_live_status_on_notify_timeout_and_confirms_late_apply(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = gateway_config(free_port())
        desired = root / "desired_config.json"
        atomic_write_json(desired, config)
        gateway = ProxyGateway(config.core_id, root)
        self.addAsyncCleanup(gateway.close)
        await gateway.start()
        atomic_write_json(desired, replace(config, config_version="v2"))
        bridge = ProxyBridge(root, config.core_id)
        calls = []
        release = asyncio.Event()
        apply = gateway._apply

        async def delayed_apply(*args, **kwargs):
            await release.wait()
            await apply(*args, **kwargs)

        async def control(path, action, **kwargs):
            if action == "config.notify":
                calls.append(action)
                kwargs["timeout"] = 0.2
            return await send_gateway_control_request(path, action, **kwargs)

        with (
            patch.object(gateway, "_apply", side_effect=delayed_apply),
            patch("ss2socks5.gateway.send_gateway_control_request", side_effect=control),
        ):
            try:
                timed_out = await bridge.status()
                self.assertEqual((timed_out["state"], timed_out["active_config_version"], timed_out["control_error"]),
                                 ("running", "v1", "TimeoutError"))
                self.assertIsNone(bridge.notified)
                self.assertEqual((await bridge.status())["active_config_version"], "v1")
            finally:
                release.set()
            await until(lambda: gateway.active.config_version == "v2")
            confirmed = await bridge.status()
            self.assertEqual((confirmed["state"], confirmed["active_config_version"]), ("running", "v2"))
            self.assertNotIn("control_error", confirmed)
            self.assertEqual(calls, ["config.notify"])

    async def test_rotation_reconnect_rejects_waiting_sends_and_late_status(self):
        core = api.config.cores[0]
        raw = {**load_raw_config(), "proxy": proxy_config(core.id)}
        config = parse_config(raw)
        registry = RemoteCoreRegistry(config)
        socket = AsyncMock()
        caps = {"proxy_gateway": True}
        for mode in ({}, {"proxy_gateway": True, "test_mode": True}):
            inactive = await registry.register(core.id, socket, mode, token=core.token)
            await registry.send_proxy_config_update(inactive)
        socket.send_text.assert_not_awaited()
        old = await registry.register(core.id, socket, caps, token=core.token)
        await registry.handle_message(old, {"type": "core.proxy.status", "payload": {"state": "running"}})
        async with old.send_lock:
            sending = [asyncio.create_task(fn(old)) for fn in (registry.send_config_update, registry.send_proxy_config_update)]
            await asyncio.sleep(0)
            token = token_urlsafe(32)
            raw["cores"][0]["token"] = token
            raw["proxy"]["egresses"][0]["password"] = "only-new-connection-can-read"
            invalidated = registry.update_config(parse_config(raw))
        await asyncio.gather(*sending)
        socket.send_text.assert_not_awaited()
        new_socket = AsyncMock()
        new = await registry.register(core.id, new_socket, caps, token=token)
        await registry.disconnect_invalidated_credentials(invalidated)
        await registry.send_proxy_config_update(new)
        new_payload = json.loads(new_socket.send_text.await_args.args[0])["payload"]
        old_payload = build_core_gateway_payload(config, core.id, "old")
        self.assertNotEqual(gateway_config_version(old_payload), new_payload["config_version"])
        self.assertEqual(new_payload["socks5_egresses"]["exitA"]["password"], "only-new-connection-can-read")
        await registry.handle_message(new, {"type": "core.proxy.status", "payload": {"state": "disabled"}})
        await registry.handle_message(old, {"type": "core.proxy.status", "payload": {"state": "error"}})
        await registry.unregister(core.id, new)
        status, online, supported, stale = _status(core.id, registry)
        self.assertEqual(status["state"], "disabled")
        self.assertFalse(online)
        self.assertTrue(supported and stale)
        self.assertIsNotNone(status["last_seen_at"])

    async def test_agent_persists_desired_notifies_new_instance_and_returns_probe_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            core = replace(core_agent_fixture(), core_id="test-core")
            agent = CoreAgent(core, config_path=Path(temp) / "core_agent.json")
            bridge = agent.proxy_bridge
            self.assertTrue(agent._capabilities()["proxy_gateway"])
            directory = bridge.data_dir
            config = replace(gateway_config(free_port()), enabled=False)
            await bridge.save_desired({
                "core_id": config.core_id, "source_id": config.source_id, "config_version": "first",
                "shadowsocks": asdict(config.shadowsocks), "proxy_defaults": asdict(config.proxy_defaults),
                "enabled": False,
            })
            self.assertEqual((await bridge.status())["state"], "offline")
            self.assertTrue((directory / "desired_config.json.last-good").exists())
            first = ProxyGateway(core.core_id, directory)
            await first.start()
            try:
                self.assertEqual((await bridge.status())["instance_id"], first.instance_id)
            finally:
                await first.close()
            second = ProxyGateway(core.core_id, directory)
            await second.start()
            try:
                raw = load_json_object(directory / "desired_config.json")
                raw["config_version"] = "second"
                atomic_write_json(directory / "desired_config.json", raw, last_good=True)
                updated = await bridge.status()
                self.assertNotEqual(updated["instance_id"], first.instance_id)
                self.assertEqual(updated["desired_config_version"], "second")
                no_target = await agent._handle_command("proxy_probe_now", {})
                self.assertIsInstance(no_target.pop("op_id"), str)
                self.assertEqual(no_target, {
                    "ok": True, "accepted": True, "probe_round": None, "instance_id": second.instance_id,
                    "reason": "no_monitored_egresses",
                })

                received_peer = asyncio.Queue()

                async def target(_reader, writer):
                    received_peer.put_nowait(writer.get_extra_info("peername")[0])
                    await close_writer(writer)

                listener = await asyncio.start_server(target, HOST, 0)
                async with listener:
                    started, release = asyncio.Event(), asyncio.Event()

                    async def gated_probe(*args, **kwargs):
                        started.set()
                        await release.wait()
                        return await probe_upstream(*args, **kwargs)

                    active = replace(
                        config, enabled=True, config_version="third",
                        direct_egresses={"direct": replace(config.direct_egresses["direct"], local_host=HOST)},
                        slots=(replace(config.slots[0], monitor_enabled=True),),
                        monitor=MonitorConfig(enabled=True, target_host=HOST,
                                              target_port=listener.sockets[0].getsockname()[1]),
                    )
                    with patch("ss2socks5.monitor.probe_upstream", side_effect=gated_probe):
                        atomic_write_json(directory / "desired_config.json", active)
                        applied = await bridge.status()
                        self.assertEqual(applied["state"], "running", applied)
                        await asyncio.wait_for(started.wait(), 2)
                        result = await asyncio.wait_for(agent._handle_command("proxy_probe_now", {}), 1)
                        self.assertTrue(result["accepted"])
                        self.assertEqual(result["probe_round"], 1)
                        self.assertEqual(result["instance_id"], second.instance_id)
                        repeated = await agent._handle_command("proxy_probe_now", {})
                        self.assertEqual(repeated["probe_round"], result["probe_round"])
                        pending = await bridge.status()
                        self.assertEqual(pending["monitor_probe_round"], 0)
                        self.assertIsNone(pending["monitor_last_completed_at"])
                        release.set()
                        await until(lambda: second.monitor.completed_probe_round == result["probe_round"])
                    self.assertEqual(await asyncio.wait_for(received_peer.get(), 2), HOST)
                    completed = await bridge.status()
                    self.assertEqual(completed["monitor_probe_round"], 1)
                    self.assertIsInstance(completed["monitor_last_completed_at"], float)
                    row = completed["egresses"][0]
                    self.assertEqual((row["health_state"], row["last_tcp_ok"]), ("healthy", True))
                    self.assertEqual(row["windows"]["10m"]["samples"], 1)
                    self.assertIn(f"v1:direct_tcp:{HOST}:{HOST}:", row["probe_profile"])
                    self.assertEqual((await agent._handle_command("proxy_probe_now", {}))["probe_round"], 2)
                    await until(lambda: second.monitor.completed_probe_round == 2)

                    receiver_mode = replace(active, config_version="fourth",
                                            monitor=replace(active.monitor, probe_mode="receiver_tcp_udp"))
                    atomic_write_json(directory / "desired_config.json", receiver_mode)
                    inactive = await bridge.status()
                    self.assertEqual(inactive["egresses"][0]["health_state"], "unmonitored")
                    no_target = await agent._handle_command("proxy_probe_now", {})
                    self.assertTrue(no_target["accepted"])
                    self.assertIsNone(no_target["probe_round"])
                    self.assertEqual(no_target["reason"], "no_monitored_egresses")
            finally:
                await second.close()
            test_mode = CoreAgent(core, config_path=Path(temp) / "core_agent.json", test_mode=True)
            self.assertIsNone(test_mode.proxy_bridge)
            self.assertIn("proxy_restart", test_mode._capabilities()["skipped_commands"])

    async def test_slow_proxy_ipc_does_not_block_ldplayer_websocket_commands(self):
        connected = asyncio.Future()

        async def backend(websocket):
            connected.set_result(websocket)
            await websocket.wait_closed()

        def request(request_id, command, key):
            return {
                "type": "command.request", "request_id": request_id, "command": command,
                "idempotency_key": key, "payload": {}, "deadline_unix_ms": int((time.time() + 5) * 1000),
            }

        async def receive_result(websocket):
            while True:
                message = json.loads(await websocket.recv())
                if message["type"] == "command.result":
                    return message

        with tempfile.TemporaryDirectory() as temp:
            async with websockets.serve(backend, HOST, 0) as server:
                port = server.sockets[0].getsockname()[1]
                core = replace(core_agent_fixture(), core_id="test-core", backend_ws_url=f"ws://{HOST}:{port}/core/ws")
                agent = CoreAgent(core, config_path=Path(temp) / "core_agent.json")
                self.addCleanup(agent.close)
                agent.commands.get_running_list = AsyncMock(return_value=[2])
                gateway = ProxyGateway(core.core_id, agent.proxy_bridge.data_dir)
                await gateway.start()
                slow_started, slow_finished = asyncio.Event(), asyncio.Event()
                dispatch = gateway._dispatch
                probe_calls = 0

                async def slow_dispatch(action, payload):
                    nonlocal probe_calls
                    if action == "op.probe_now":
                        probe_calls += 1
                        slow_started.set()
                        await asyncio.sleep(1.2)
                        slow_finished.set()
                    return await dispatch(action, payload)

                with patch.object(gateway, "_dispatch", side_effect=slow_dispatch):
                    running = asyncio.create_task(agent._run_once())
                    try:
                        async with asyncio.timeout(6):
                            websocket = await connected
                            self.assertEqual(json.loads(await websocket.recv())["type"], "core.hello")
                            await websocket.send(json.dumps({"type": "core.hello.ok"}))
                            await websocket.send(json.dumps(request("slow", "proxy_probe_now", "probe")))
                            await slow_started.wait()
                            await websocket.send(json.dumps(request("conflict", "get_running_list", "probe")))
                            conflict = await receive_result(websocket)
                            self.assertEqual(conflict["request_id"], "conflict")
                            self.assertFalse(conflict["ok"])
                            self.assertIn("idempotency key reused", conflict["error"])
                            await websocket.send(json.dumps(request("fast", "get_running_list", "running-list")))
                            fast = await asyncio.wait_for(receive_result(websocket), .5)
                            self.assertEqual(fast["request_id"], "fast")
                            self.assertEqual(fast["payload"], {"running": [2]})
                            self.assertFalse(slow_finished.is_set())
                            fast_status = agent.last_command_status.copy()
                            slow = await receive_result(websocket)
                            self.assertEqual(slow["request_id"], "slow")
                            self.assertTrue(slow["payload"]["accepted"])
                            self.assertIsNone(slow["payload"]["probe_round"])
                            self.assertEqual(slow["payload"]["instance_id"], gateway.instance_id)
                            self.assertEqual(slow["payload"]["reason"], "no_monitored_egresses")
                            self.assertEqual(agent.last_command_status, fast_status)
                            await websocket.send(json.dumps(request("retry", "proxy_probe_now", "probe")))
                            self.assertEqual(await receive_result(websocket), {**slow, "request_id": "retry"})
                            self.assertEqual(probe_calls, 1)
                            await websocket.close()
                            await running
                    finally:
                        if not running.done():
                            running.cancel()
                            await asyncio.gather(running, return_exceptions=True)
                        await gateway.close()


class ProxyMigrationTests(unittest.TestCase):
    def test_migrate_legacy_config_and_monitor_database_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            source, target = path / "legacy.json", path / "target.json"
            legacy_db, target_dir = path / "legacy.sqlite3", path / "migrated"
            raw = load_raw_config()
            core_id = raw["cores"][0]["id"]
            write_raw_config(raw, target)
            atomic_write_json(source, {
                "shadowsocks": {
                    "listen_port_range": {"start": 26000, "end": 26002},
                    "password": SS_PASSWORD,
                    "supported_methods": ["chacha20-ietf-poly1305", "aes-256-gcm"],
                },
                "upstream_socks5": [
                    {"type": "direct", "name": "local", "loccalhost": HOST},
                    {"name": "legacy", "host": HOST, "port": 1080, "api_port": 9051,
                     "username": SOCKS_USERNAME, "password": SOCKS_PASSWORD},
                ],
                "monitor": {"auto_disable_enabled": True, "database_path": "ignored.sqlite3"},
                "ddns": {"token": RECEIVER_TOKEN, "danted_config_path": "/unexported/path"},
            })
            now = time.time()
            with closing(sqlite3.connect(legacy_db)) as db, db:
                db.executescript("""
                    CREATE TABLE probe_samples (id INTEGER PRIMARY KEY, timestamp REAL, upstream_index INTEGER,
                        upstream_name TEXT, upstream_host TEXT, upstream_port INTEGER, ok INTEGER, latency_ms REAL, error TEXT);
                    CREATE TABLE egress_disables (upstream_name TEXT, upstream_host TEXT, upstream_port INTEGER,
                        disabled_until REAL, reason TEXT, created_at REAL, released_at REAL);
                """)
                db.execute("INSERT INTO probe_samples VALUES (1, ?, 2, 'legacy', ?, 1080, 1, 8, NULL)", (now, HOST))
                db.execute("INSERT INTO egress_disables VALUES ('legacy', ?, 1080, ?, 'weak', ?, NULL)", (HOST, now + 600, now))
            command = [sys.executable, str(ROOT / "scripts/import_ss2socks5_config.py"), "--source-config", str(source),
                       "--target-config", str(target), "--core-id", core_id, "--source-monitor-db", str(legacy_db),
                       "--target-data-dir", str(target_dir)]
            for extra in (["--dry-run"], [], []):
                result = subprocess.run(command + extra, cwd=path, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(RECEIVER_TOKEN, result.stdout)
                self.assertEqual(json.loads(result.stdout)["probe_samples"], 1)
                if extra:
                    self.assertEqual(load_raw_config(target), raw)
                    self.assertFalse(target_dir.exists())
            updated = load_raw_config(target)
            self.assertEqual({key: value for key, value in updated.items() if key != "proxy"}, raw)
            parsed = parse_config(updated)
            egress = parsed.proxy.egresses[0]
            self.assertEqual(parsed.proxy.cores[core_id].allocation_strategy, "legacy_modulo")
            self.assertEqual(parsed.proxy.receivers[0].ddns_api_port_wan, 9051)
            self.assertNotIn("danted_config_path", json.dumps(updated["proxy"]))
            self.assertEqual(load_raw_config(str(target) + ".last-good"), updated)
            with closing(sqlite3.connect(target_dir / "monitor.sqlite3")) as db:
                self.assertEqual(db.execute(
                    "SELECT core_id, egress_id, endpoint_fingerprint, latency_ms FROM probe_samples"
                ).fetchall(), [(core_id, egress.id, f"{HOST}:1080", 8)])
                self.assertEqual(db.execute(
                    "SELECT auto_disabled_until, auto_reason FROM egress_disables"
                ).fetchone(), (now + 600, "weak"))

    def test_migrate_history_skips_released_disables_and_accepts_pre_release_schema(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "monitor.sqlite3"
            target = Path(temp) / "migrated.sqlite3"
            now = time.time()
            with closing(sqlite3.connect(source)) as db, db:
                db.executescript("""
                    CREATE TABLE probe_samples (upstream_name TEXT, upstream_host TEXT, upstream_port INTEGER,
                        timestamp REAL, ok INTEGER, latency_ms REAL, error TEXT);
                    CREATE TABLE egress_disables (upstream_name TEXT, upstream_host TEXT, upstream_port INTEGER,
                        disabled_until REAL, reason TEXT, created_at REAL, released_at REAL);
                """)
                db.execute("INSERT INTO egress_disables VALUES ('released', ?, 1080, ?, 'weak', ?, ?)",
                           (HOST, now + 600, now - 2, now - 1))
            mapping = {("released", HOST, 1080): "exitA"}
            report = migrate_history(source, target, "test-core", mapping, dry_run=False)
            self.assertEqual(report["egress_disables"], 0)
            with closing(sqlite3.connect(target)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM egress_disables").fetchone(), (0,))
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("ALTER TABLE egress_disables DROP COLUMN released_at")
            report = migrate_history(source, target, "test-core", mapping, dry_run=False)
            self.assertEqual(report["egress_disables"], 1)
            with closing(sqlite3.connect(target)) as db:
                self.assertEqual(db.execute("SELECT auto_disabled_until FROM egress_disables").fetchone(), (now + 600,))

    def test_sqlite_ro_uri_rewrites_unc_authority_for_sqlite(self):
        class _FakeUncPath:
            def resolve(self):
                return self

            def as_uri(self):
                return "file://ITX7940HS/d/Program/ShadowsocksToSocks5/monitor.sqlite3"

        self.assertEqual(
            _sqlite_ro_uri(_FakeUncPath()),
            "file:////ITX7940HS/d/Program/ShadowsocksToSocks5/monitor.sqlite3?mode=ro",
        )


class ProxySupervisorIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _setup_host(self, root: Path) -> tuple[Path, Path, int]:
        settings = root / "core_agent.json"
        atomic_write_json(settings, {"core_id": "test-core", "auto_restart": {"enabled": True, "debounce_seconds": 1}})
        data_dir = root / "data" / "proxy" / "test-core"
        port = free_port()
        atomic_write_json(data_dir / "desired_config.json", gateway_config(port), last_good=True)
        (root / "run_core_agent.py").write_text(
            "import os, pathlib, signal, time\n"
            "for sig in (signal.SIGTERM, getattr(signal, 'SIGBREAK', signal.SIGINT)):\n"
            "    signal.signal(sig, lambda *_: exit(0))\n"
            "with pathlib.Path('core-pids.txt').open('a') as handle:\n"
            "    handle.write(f'{os.getpid()}\\n')\n"
            "while True:\n"
            "    time.sleep(.05)\n",
            encoding="utf-8",
        )
        (root / "run_proxy_gateway.py").write_text(
            f"import asyncio, os, pathlib, sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            "from ss2socks5.gateway import ProxyGateway\n"
            "directory = pathlib.Path(sys.argv[sys.argv.index('--data-dir') + 1])\n"
            "async def crash_when_requested():\n"
            "    marker = directory / 'crash-test-only'\n"
            "    while not marker.exists():\n"
            "        await asyncio.sleep(.02)\n"
            "    marker.unlink()\n"
            "    os._exit(12)\n"
            "async def main():\n"
            "    asyncio.create_task(crash_when_requested())\n"
            "    return await ProxyGateway('test-core', directory).run()\n"
            "raise SystemExit(asyncio.run(main()))\n",
            encoding="utf-8",
        )
        return settings, data_dir, port

    async def test_real_gateway_survives_failed_core_reload_and_recovers_restart_and_crash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings, data, port = self._setup_host(root)
            core_source = root / "run_core_agent.py"
            gateway_source = root / "run_proxy_gateway.py"
            control = data / "control.json"
            pending = data / "code_update_pending.json"
            core_pids = root / "core-pids.txt"
            children, gateway_start = [], []
            def spawn(command, **kwargs):
                process = subprocess.Popen(command, **kwargs)
                children.append(process)
                if command[1].endswith("run_proxy_gateway.py"):
                    gateway_start.append(time.monotonic())
                return process

            async def echo(reader, writer):
                try:
                    while payload := await reader.read(4096):
                        writer.write(payload)
                        await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(echo, HOST, 0)
            supervisor = ProcessSupervisor(
                role="core", command=[sys.executable, str(core_source)],
                root=root, settings_path=settings, poll_interval_seconds=.2, popen_factory=spawn,
            )
            running = asyncio.create_task(asyncio.to_thread(supervisor.run))
            writer = None
            try:
                await until(lambda: (control.exists() and core_pids.exists()
                                     and (data / "active_config.json").exists()) or running.done(), timeout=12)
                if running.done():
                    self.fail(f"supervisor quit during startup: {running.result()}")
                before = await send_gateway_control_request(data, "status.get")
                reader, writer = await asyncio.open_connection(HOST, port)
                ss_in = ShadowsocksStreamReader(reader, METHOD, PASSWORD)
                ss_out = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
                ss_out.write(encode_target_address(HOST, server.sockets[0].getsockname()[1]) + b"before")
                await ss_out.drain()
                self.assertEqual(await asyncio.wait_for(ss_in.readexactly(6), 3), b"before")

                # A second supervisor for the same ID cannot start a child.
                other = ProcessSupervisor(role="core", command=[sys.executable, str(core_source)], root=root,
                                          settings_path=settings, popen_factory=spawn)
                with self.assertRaisesRegex(RuntimeError, "Core supervisor lock"):
                    await asyncio.to_thread(other.run)
                self.assertEqual(len(children), 2)
                with core_source.open("a", encoding="utf-8") as file:
                    file.write("# updated\n")
                with gateway_source.open("a", encoding="utf-8") as file:
                    file.write("# pending update\n")
                await until(lambda: pending.exists() and len(core_pids.read_text().splitlines()) == 2, timeout=12)
                during = await send_gateway_control_request(data, "status.get")
                self.assertEqual(during["pid"], before["pid"])
                self.assertEqual(during["instance_id"], before["instance_id"])
                ss_out.write(b"after")
                await ss_out.drain()
                self.assertEqual(await asyncio.wait_for(ss_in.readexactly(5), 3), b"after")

                healthy_source = core_source.read_text(encoding="utf-8")
                core_source.write_text("raise SystemExit(7)\n", encoding="utf-8")
                for attempt in (3, 4, 5):
                    await until(lambda: running.done() or
                                (len(children) > attempt and children[attempt].poll() == 7), timeout=8)
                    self.assertFalse(running.done(), f"supervisor quit with {running.result() if running.done() else None}")
                    ss_out.write(b"retry")
                    await ss_out.drain()
                    self.assertEqual(await asyncio.wait_for(ss_in.readexactly(5), 3), b"retry")
                    self.assertEqual(len(gateway_start), 1)

                # The third failed start has a 5s retry delay; a source fix bypasses it.
                core_source.write_text(healthy_source + "# repaired\n", encoding="utf-8")
                await until(lambda: len(core_pids.read_text().splitlines()) == 3, timeout=4)
                self.assertIsNone(children[6].poll())
                recovered = await send_gateway_control_request(data, "status.get")
                self.assertEqual(recovered["pid"], before["pid"])
                self.assertEqual(recovered["instance_id"], before["instance_id"])
                ss_out.write(b"recovered")
                await ss_out.drain()
                self.assertEqual(await asyncio.wait_for(ss_in.readexactly(9), 3), b"recovered")

                ack = await send_gateway_control_request(data, "gateway.restart", {
                    "expected_instance_id": before["instance_id"], "target_config_version": "v1",
                })
                self.assertTrue(ack["accepted"])
                await until(lambda: len(gateway_start) == 2 and control.exists() and not pending.exists(), timeout=12)
                after = await send_gateway_control_request(data, "status.get")
                self.assertNotEqual(after["instance_id"], before["instance_id"])
                self.assertEqual(children[1].returncode, 75)
                crash_at = time.monotonic()
                (data / "crash-test-only").touch()
                await until(lambda: len(gateway_start) == 3 and
                            load_json_object(control)["instance_id"] != after["instance_id"], timeout=12)
                self.assertGreaterEqual(gateway_start[2] - crash_at, 1)
                self.assertEqual(len(core_pids.read_text().splitlines()), 3)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                server.close()
                await server.wait_closed()
                supervisor._stopping = True
                await asyncio.wait_for(running, 22)
                for process in children:
                    self.assertIsNotNone(process.poll())
            with self.assertRaises(OSError):
                await asyncio.open_connection(HOST, port)

    async def test_supervisor_test_mode_does_not_start_or_watch_gateway(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings, data, _ = self._setup_host(root)
            for flag in ("--test-mode", "--test", "--test-m"):
                with self.subTest(flag=flag):
                    supervisor = ProcessSupervisor(
                        role="core", command=[sys.executable, "-c", "raise SystemExit(7)", flag],
                        root=root, settings_path=settings, poll_interval_seconds=.2,
                    )
                    self.assertEqual(await asyncio.to_thread(supervisor.run), 7)
                    self.assertIsNone(supervisor.proxy_process)
                    self.assertIsNone(supervisor._proxy_snapshot)
                    self.assertFalse((data / "control.json").exists())

    async def test_host_shutdown_reclaims_both_actual_children(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings, data, port = self._setup_host(root)
            launcher = root / "test-supervisor.py"
            launcher.write_text(
                f"import os, pathlib, sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                "from ldplayer2_core.auto_restart import main\n"
                "pathlib.Path('supervisor-pid.txt').write_text(str(os.getpid()))\n"
                "raise SystemExit(main())\n",
                encoding="utf-8",
            )
            process = subprocess.Popen([
                sys.executable, str(launcher), "--role", "core", "--root", str(root), "--settings", str(settings),
                "--poll-interval", "0.2", "--", sys.executable, str(root / "run_core_agent.py"),
            ], cwd=root)
            seen = []
            try:
                await until(lambda: ((data / "active_config.json").exists() and (root / "core-pids.txt").exists())
                            or process.poll() is not None, timeout=12)
                self.assertIsNone(process.poll())
                if sys.platform == "win32":
                    import _winapi

                    for pid in (
                        int((root / "supervisor-pid.txt").read_text()),
                        int((root / "core-pids.txt").read_text().splitlines()[0]),
                        load_json_object(data / "control.json")["pid"],
                    ):
                        seen.append(_winapi.OpenProcess(0x00100001, False, pid))
                    _winapi.TerminateProcess(seen[0], 42)
                    for handle in seen[1:]:
                        self.assertEqual(await asyncio.to_thread(_winapi.WaitForSingleObject, handle, 5000), 0)
                    self.assertEqual(await asyncio.to_thread(process.wait, 5), 42)
                else:
                    process.terminate()
                    self.assertEqual(await asyncio.to_thread(process.wait, 20), 143)
                    self.assertFalse((data / "control.json").exists())
                with self.assertRaises(OSError):
                    await asyncio.open_connection(HOST, port)
            finally:
                for handle in seen:
                    if _winapi.WaitForSingleObject(handle, 0) != 0:
                        _winapi.TerminateProcess(handle, 43)
                    _winapi.CloseHandle(handle)
                if process.poll() is None:
                    process.kill()
                    await asyncio.to_thread(process.wait, 5)
