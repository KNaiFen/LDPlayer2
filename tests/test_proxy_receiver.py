import asyncio
from dataclasses import replace
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
import uvicorn

from ss2socks5.config import (
    DDNSConfig, MonitorConfig, ReceiverEndpointConfig, SlotBindingConfig,
    UpstreamSocks5Config, atomic_write_bytes, atomic_write_json, ddns_v2_api_path, load_ddns_receiver_config,
)
from ss2socks5.ddns_export_receiver_configs import build_receiver_export_payload
from ss2socks5.ddns_receiver import (
    MANAGED_BEGIN, MANAGED_END, MonitorUDPProbeProtocol, create_app, monitor_probe_body,
    monitor_udp_probe_request, select_receiver_api_port, verify_ddns_request_auth, verify_monitor_udp_probe_response,
)
from ss2socks5.ddns_sender import (
    ProxyDDNSService, ddns_auth_headers, ddns_request_body, ddns_v2_request_body, parse_ddns_v2_response,
)
from ss2socks5.monitor import ProxyMonitorService, probe_upstream
from tests.test_proxy_gateway import FakeSocks, HOST, UDPQueue, free_port, gateway_config, until


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.danted = self.path / "danted.conf"
        self.original = b"client pass\r\n{\r\n  from: 192.0.2.8/32 port 1-65535 to: 0.0.0.0/0\r\n  socksmethod: username\r\n}\r\n"
        self.danted.write_bytes(self.original)
        self.receiver = ReceiverEndpointConfig(
            "r1", "Receiver A", HOST, ddns_api_port_lan=free_port(), ddns_api_port_wan=14999,
            token="fixture-receiver-signing-key", header_name="X-Test-Signature", timestamp_header_name="X-Test-Time",
        )

    def config(self, **overrides):
        content = build_receiver_export_payload(self.receiver)
        content["ddns"].update(overrides)
        path = self.path / "Socks5_fixture.json"
        atomic_write_json(path, content)
        return load_ddns_receiver_config(path)

    def test_legacy_imports_still_expose_receiver_config_and_danted_helpers(self):
        from ss2socks5 import danted_config
        from ss2socks5.config import DDNSReceiverConfig, DDNSReceiverTargetConfig, ReceiverDDNSConfig
        from ss2socks5.ddns_receiver import (
            CLIENT_PASS_LINE_RE, ManagedSourcesConflict, find_client_pass_blocks, update_danted_client_pass_source,
        )

        config = self.config()
        self.assertIsInstance(config, DDNSReceiverConfig)
        self.assertIsInstance(config.ddns, ReceiverDDNSConfig)
        self.assertIsInstance(config.upstream_socks5[0], DDNSReceiverTargetConfig)
        self.assertIs(CLIENT_PASS_LINE_RE, danted_config.CLIENT_PASS_LINE_RE)
        self.assertIs(ManagedSourcesConflict, danted_config.ManagedSourcesConflict)
        self.assertEqual(find_client_pass_blocks(self.original.decode("utf-8").splitlines()), [(0, 5)])
        candidate, changed = update_danted_client_pass_source(self.original.decode("utf-8"), "192.0.2.9")
        self.assertTrue(changed)
        self.assertEqual(candidate.encode("utf-8"), self.original.replace(b"192.0.2.8", b"192.0.2.9"))

    async def test_all_post_routes_stop_oversized_streams_before_authentication(self):
        config = self.config()
        paths = (config.ddns.api_path, config.ddns.monitor_probe_path, ddns_v2_api_path(config.ddns.api_path))
        seen = []

        async def chunks(oversized):
            for chunk in (b"x" * 32768, b"y" * 32768, *([b"z", b"unread"] if oversized else [])):
                seen.append(len(chunk))
                yield chunk

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(config)), base_url="http://receiver",
        ) as client:
            with patch("ss2socks5.ddns_receiver.verify_ddns_request_auth", return_value=False) as auth:
                for path in paths:
                    with self.subTest(path=path):
                        seen.clear()
                        response = await client.post(path, content=chunks(True), headers={"Content-Length": "65537"})
                        self.assertEqual(response.status_code, 413)
                        self.assertEqual(seen, [])
                        response = await client.post(path, content=chunks(True))
                        self.assertEqual(response.status_code, 413)
                        self.assertEqual(seen, [32768, 32768, 1])
                        auth.assert_not_called()
                response = await client.post(paths[0], content=chunks(False))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(len(auth.call_args.args[2]), 65536)

    async def test_export_minimal_legacy_config_preserves_protocol_and_safe_defaults(self):
        exported = build_receiver_export_payload(self.receiver)
        self.assertEqual(exported["ddns"]["receiver_listen_host"], "0.0.0.0")
        self.assertEqual(exported["ddns"]["danted_config_path"], "/etc/danted.conf")
        self.assertEqual(exported["ddns"]["danted_restart_command"], ["systemctl", "restart", "danted"])
        self.assertEqual(exported["ddns"]["token"], self.receiver.token)
        self.assertEqual(exported["ddns"]["protocol_version"], 1)
        self.assertEqual(exported["upstream_socks5"], [{
            "type": "socks5", "enabled": True, "name": self.receiver.name,
            "ddns_api_port_lan": self.receiver.ddns_api_port_lan,
        }])
        legacy = self.config(danted_config_path=str(self.danted))
        self.assertEqual(select_receiver_api_port(legacy), self.receiver.ddns_api_port_lan)
        self.assertEqual(build_receiver_export_payload(legacy), exported)
        legacy_input = {"upstream_socks5": {"name": "legacy", "api_port": "13991"},
                        "ddns": {k: v for k, v in exported["ddns"].items() if k != "protocol_version"}}
        atomic_write_json(self.path / "legacy.json", legacy_input)
        loaded = load_ddns_receiver_config(self.path / "legacy.json")
        self.assertEqual(select_receiver_api_port(loaded), 13991)
        self.assertEqual(loaded.ddns.protocol_version, 1)
        self.assertEqual(build_receiver_export_payload(self.config(protocol_version="1")), exported)
        self.assertEqual(self.config(protocol_version=2).ddns.protocol_version, 2)
        for invalid in (True, False, 0, 3, 2.0, "3", "v1"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "protocol_version"):
                self.config(protocol_version=invalid)
        self.assertEqual(ddns_v2_api_path("/"), "/v2")
        self.assertEqual(ddns_v2_api_path("//sync//ip/"), "/sync/ip/v2")

    async def test_signed_http_and_udp_echo_reject_tampering_skew_and_unknown_paths(self):
        config = self.config()
        app = create_app(config)
        nonce = "probe-test-nonce"
        body = monitor_probe_body(nonce, protocol="tcp")
        headers = ddns_auth_headers(self.receiver, body)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            success = await client.post(self.receiver.monitor_probe_path, content=body, headers=headers)
            self.assertEqual(success.status_code, 200)
            self.assertEqual(success.json()["nonce"], nonce)
            self.assertEqual(success.json()["protocol"], "tcp")
            for path, data, auth in (
                (self.receiver.monitor_probe_path, body, {}),
                (self.receiver.monitor_probe_path, body + b" ", headers),
                (self.receiver.monitor_probe_path, body, ddns_auth_headers(self.receiver, body, timestamp=int(time.time()) - 600)),
                ("/unknown", body, headers),
                (self.receiver.api_path, ddns_request_body("192.0.2.8"), headers),
            ):
                self.assertEqual((await client.post(path, content=data, headers=auth)).status_code, 404)

        loop = asyncio.get_running_loop()
        receiver, _ = await loop.create_datagram_endpoint(lambda: MonitorUDPProbeProtocol(config), local_addr=(HOST, 0))
        address = receiver.get_extra_info("sockname")
        sender, replies = await loop.create_datagram_endpoint(UDPQueue, local_addr=(HOST, 0))
        try:
            packet = monitor_udp_probe_request(self.receiver, nonce)
            sender.sendto(packet, address)
            data, source = await asyncio.wait_for(replies.received.get(), 1)
            self.assertEqual(source, address)
            self.assertTrue(verify_monitor_udp_probe_response(self.receiver, data, nonce))
            corrupt = json.loads(packet)
            corrupt["signature"] = "0" * 64
            for payload in (
                json.dumps(corrupt).encode(),
                monitor_udp_probe_request(self.receiver, nonce, timestamp=int(time.time()) - 600),
            ):
                sender.sendto(payload, address)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(replies.received.get(), 0.1)
        finally:
            sender.close()
            receiver.close()

    async def test_restart_failure_restores_old_config_restarts_old_service_and_retries_same_ip(self):
        trace = self.path / "restart-trace.jsonl"
        command = [
            sys.executable, "-c",
            "from pathlib import Path; import json,sys;"
            "config,trace=map(Path,sys.argv[1:]);"
            "failed=not trace.exists();"
            "trace.open('a').write(json.dumps(config.read_bytes().hex())+chr(10));"
            "sys.exit(7 if failed else 0)",
            str(self.danted), str(trace),
        ]
        app = create_app(self.config(danted_config_path=str(self.danted), danted_restart_command=command))
        ip = "192.0.2.42"
        candidate = self.original.replace(b"192.0.2.8", ip.encode())
        body = ddns_request_body(ip)
        headers = ddns_auth_headers(self.receiver, body)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                first = await client.post(self.receiver.api_path, content=body, headers=headers)
            self.assertEqual(first.status_code, 500)
            self.assertIn("old config restored", first.json()["detail"])
            self.assertIsNone(app.state.last_applied_active_ips)
            self.assertIsNone(app.state.last_applied_content_hash)
            self.assertEqual(self.danted.read_bytes(), self.original)
            self.assertEqual(self.danted.with_suffix(".conf.bak").read_bytes(), self.original)
            self.assertEqual([bytes.fromhex(json.loads(row)) for row in trace.read_text().splitlines()], [candidate, self.original])
            second = await client.post(self.receiver.api_path, content=body, headers=headers)
            self.assertEqual(second.json(), {"ok": True, "ip": ip, "changed": True})
            self.assertEqual(app.state.last_applied_active_ips, (ip,))
            self.assertEqual(self.danted.read_bytes(), candidate)
            third = await client.post(self.receiver.api_path, content=body, headers=headers)
            self.assertFalse(third.json()["changed"])
            self.assertEqual([bytes.fromhex(json.loads(row)) for row in trace.read_text().splitlines()], [candidate, self.original, candidate])

    async def test_unchanged_ip_retries_after_timeout_and_reports_failed_service_recovery(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        body = ddns_request_body("192.0.2.8")
        headers = ddns_auth_headers(self.receiver, body)
        restart_calls = []

        def restart(command):
            restart_calls.append(self.danted.read_bytes())
            if len(restart_calls) == 1:
                raise subprocess.TimeoutExpired(command, 30)
            if len(restart_calls) == 2:
                raise subprocess.CalledProcessError(7, command)

        with patch("ss2socks5.ddns_receiver.restart_danted", side_effect=restart):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
                with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                    failed = await client.post(self.receiver.api_path, content=body, headers=headers)
                self.assertEqual(failed.status_code, 500)
                self.assertIn("timed out", failed.json()["detail"])
                self.assertIn("restarting with old config failed", failed.json()["detail"])
                self.assertIsNone(app.state.last_applied_active_ips)
                self.assertIsNone(app.state.last_applied_content_hash)
                result = await client.post(self.receiver.api_path, content=body, headers=headers)
                self.assertEqual(result.json(), {"ok": True, "ip": "192.0.2.8", "changed": False})
                self.assertEqual(app.state.last_applied_active_ips, ("192.0.2.8",))
        self.assertEqual(restart_calls, [self.original] * 3)

    async def test_invalid_danted_candidate_does_not_touch_disk_or_restart(self):
        self.danted.write_bytes(b"no client rule\n")
        app = create_app(self.config(danted_config_path=str(self.danted), danted_restart_command=["unused-command"]))
        body = ddns_request_body("192.0.2.42")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                response = await client.post(self.receiver.api_path, content=body, headers=ddns_auth_headers(self.receiver, body))
        self.assertEqual(response.status_code, 500)
        self.assertIn("client pass block not found", response.json()["detail"])
        self.assertEqual(self.danted.read_bytes(), b"no client rule\n")
        self.assertFalse(self.danted.with_suffix(".conf.bak").exists())

    async def signed_post(self, client, body, *, legacy=False):
        path = self.receiver.api_path if legacy else ddns_v2_api_path(self.receiver.api_path)
        return await client.post(path, content=body, headers=ddns_auth_headers(self.receiver, body))

    async def test_v2_validates_signed_requests_before_touching_disk(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        valid = {"protocol_version": 2, "source_id": "Core_A", "action": "upsert", "ip": "192.0.2.11"}
        path = ddns_v2_api_path(self.receiver.api_path)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            self.assertEqual((await client.post(path, json=valid)).status_code, 404)
            for invalid in (
                [], {**valid, "protocol_version": True}, {**valid, "protocol_version": 2.0},
                {**valid, "protocol_version": 1}, {**valid, "source_id": "Core A"},
                {**valid, "action": "replace"}, {**valid, "ip": None}, {**valid, "ip": "::1"},
            ):
                with self.subTest(invalid=invalid):
                    response = await self.signed_post(client, json.dumps(invalid).encode())
                    self.assertEqual(response.status_code, 400)
        self.assertEqual(self.danted.read_bytes(), self.original)
        self.assertFalse(list(self.path.glob("*.bak")))

    async def test_v2_migration_locks_out_v1_and_preserves_template_and_permanent_backup(self):
        unrelated = self.original.replace(b"  socksmethod: username\r\n", b"").replace(b"192.0.2.8", b"198.51.100.9")
        selected = self.original.replace(b"/32 port 1-65535", b" port 1000-2000").replace(
            b"  socksmethod: username", b"\tsocksmethod: username\r\n\tlog: connect disconnect",
        )
        self.danted.write_bytes(unrelated + selected)
        app = create_app(self.config(danted_config_path=str(self.danted)))
        ip = "203.0.113.44"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with patch("ss2socks5.ddns_receiver.restart_danted") as restart:
                no_source = await self.signed_post(client, ddns_v2_request_body("missing"))
                self.assertFalse(no_source.json()["changed"])
                self.assertEqual(self.danted.read_bytes(), unrelated + selected)
                self.assertFalse(list(self.path.glob("*.bak")))
                v2 = await self.signed_post(client, ddns_v2_request_body("CoreA", ip=ip))
                self.assertEqual(v2.json(), {
                    "ok": True, "protocol_version": 2, "action": "upsert", "source_id": "CoreA",
                    "ip": ip, "changed": True, "sources": {"CoreA": ip},
                })
                self.assertTrue(self.danted.read_bytes().startswith(unrelated))
                self.assertIn(b"  from: 203.0.113.44/32 port 1000-2000 to: 0.0.0.0/0\r\n"
                              b"\tsocksmethod: username\r\n\tlog: connect disconnect\r\n", self.danted.read_bytes())
                for empty in (False, True):
                    if empty:
                        removed = await self.signed_post(client, ddns_v2_request_body("CoreA"))
                        self.assertEqual(removed.json()["sources"], {})
                        self.assertNotIn(ip.encode(), self.danted.read_bytes())
                    before = self.danted.read_bytes(), self.danted.with_suffix(".conf.bak").read_bytes()
                    calls = restart.call_count
                    rejected = await self.signed_post(client, ddns_request_body(ip), legacy=True)
                    self.assertEqual(rejected.status_code, 409)
                    self.assertEqual((self.danted.read_bytes(), self.danted.with_suffix(".conf.bak").read_bytes()), before)
                    self.assertEqual(restart.call_count, calls)
        self.assertEqual(self.danted.with_suffix(".conf.pre-v2.bak").read_bytes(), unrelated + selected)
        self.assertEqual(restart.call_count, 2)

    async def test_v2_rejects_ambiguous_or_damaged_files_without_backups(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        body = ddns_v2_request_body("CoreA", ip="203.0.113.44")
        plain = self.original.replace(b"  socksmethod: username\r\n", b"")
        managed = (MANAGED_BEGIN + '\n# ss2socks5-state: %s\n# ss2socks5-template: %s\n' + MANAGED_END + '\n')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with patch("ss2socks5.ddns_receiver.restart_danted") as restart:
                for invalid in (
                    self.original * 2, plain * 2, plain.replace(b"from:", b"# from:"),
                    self.original + MANAGED_BEGIN.encode(), (MANAGED_END + "\n" + MANAGED_BEGIN).encode(),
                    (MANAGED_BEGIN + "\n" + MANAGED_BEGIN + "\n" + MANAGED_END).encode(),
                    (managed % ('{"CoreA":"::1"}', "[]")).encode(),
                    (managed % ('{"bad id":"192.0.2.1"}', "[]")).encode(),
                    (managed % ('{"CoreA":"192.0.2.1","CoreA":"192.0.2.2"}', "[]")).encode(),
                    (managed % ("{}", '["damaged template"]')).encode(),
                ):
                    self.danted.write_bytes(invalid)
                    with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                        self.assertEqual((await self.signed_post(client, body)).status_code, 500)
                    self.assertEqual(self.danted.read_bytes(), invalid)
                    self.assertFalse(list(self.path.glob("*.bak")))
                restart.assert_not_called()

    async def test_v2_concurrent_sources_dedup_and_reload_from_disk(self):
        self.danted.write_bytes(b"client pass {\n from: 192.0.2.8\n log: connect\n}\n")
        config = self.config(danted_config_path=str(self.danted))
        ip, other = "192.0.2.10", "198.51.100.20"
        with patch("ss2socks5.ddns_receiver.restart_danted") as restart:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(config)), base_url="http://receiver") as client:
                responses = await asyncio.gather(*(self.signed_post(client, ddns_v2_request_body(key, ip=value))
                                                   for key, value in (("A", ip), ("B", ip), ("C", other))))
                self.assertEqual([r.status_code for r in responses], [200] * 3)
                self.assertEqual(restart.call_count, 2)
                self.assertIn(b" from: 192.0.2.10/32 port 1-65535 to: 0.0.0.0/0\n log: connect", self.danted.read_bytes())
                first = await self.signed_post(client, ddns_v2_request_body("A"))
                self.assertEqual(first.json()["sources"], {"B": ip, "C": other})
                self.assertEqual(self.danted.read_bytes().count(b"from: 192.0.2.10/32"), 1)
                self.assertEqual(restart.call_count, 2)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(config)), base_url="http://receiver") as client:
                same = await self.signed_post(client, ddns_v2_request_body("missing"))
                self.assertFalse(same.json()["changed"])
                self.assertEqual(same.json()["sources"], {"B": ip, "C": other})
                self.assertEqual(restart.call_count, 3)
                await self.signed_post(client, ddns_v2_request_body("B"))
                self.assertNotIn(ip.encode(), self.danted.read_bytes())
                empty = await self.signed_post(client, ddns_v2_request_body("C"))
                self.assertEqual(empty.json()["sources"], {})
                begin, sources, template, end = self.danted.read_bytes().splitlines()
                self.assertEqual((begin, sources, end), (MANAGED_BEGIN.encode(), b"# ss2socks5-state: {}", MANAGED_END.encode()))
                self.assertTrue(template.startswith(b"# ss2socks5-template: "))
                self.assertEqual(restart.call_count, 5)

    async def test_v2_rolls_back_and_reapplies_confirmed_content_after_both_restarts_fail(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        initial = ddns_v2_request_body("A", ip="192.0.2.10")
        candidate = ddns_v2_request_body("A", ip="192.0.2.20")
        restarted = []
        failures = iter([False, True, False, True, True, False])

        def restart(command):
            restarted.append(self.danted.read_bytes())
            if next(failures):
                raise subprocess.CalledProcessError(7, command)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with patch("ss2socks5.ddns_receiver.restart_danted", side_effect=restart):
                self.assertEqual((await self.signed_post(client, initial)).status_code, 200)
                previous = self.danted.read_bytes()
                confirmed = app.state.last_applied_content_hash
                with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                    self.assertEqual((await self.signed_post(client, candidate)).status_code, 500)
                self.assertEqual(self.danted.with_suffix(".conf.bak").read_bytes(), previous)
                self.assertEqual(self.danted.read_bytes(), previous)
                self.assertEqual(app.state.last_applied_content_hash, confirmed)
                with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                    self.assertEqual((await self.signed_post(client, candidate)).status_code, 500)
                self.assertIsNone(app.state.last_applied_active_ips)
                self.assertIsNone(app.state.last_applied_content_hash)
                self.assertFalse((await self.signed_post(client, initial)).json()["changed"])
                self.assertEqual(app.state.last_applied_content_hash, confirmed)
        self.assertIn(b"from: 192.0.2.20/32", restarted[1])
        self.assertEqual(restarted, [previous, restarted[1], previous, restarted[1], previous, previous])

    async def test_v2_clears_confirmation_when_restore_write_fails(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://receiver") as client:
            with patch("ss2socks5.ddns_receiver.restart_danted") as restart:
                self.assertEqual((await self.signed_post(client, ddns_v2_request_body("A", ip="192.0.2.10"))).status_code, 200)
                previous = self.danted.read_bytes()

                def write(path, data, *, mode):
                    if path == self.danted and data == previous:
                        raise OSError("fixture restore failure")
                    atomic_write_bytes(path, data, mode=mode)

                update = ddns_v2_request_body("A", ip="192.0.2.20")
                restart.side_effect = [RuntimeError("fixture restart failure"), None]
                with patch("ss2socks5.ddns_receiver.atomic_write_bytes", side_effect=write):
                    with self.assertLogs("ss2socks5.ddns_receiver", "ERROR"):
                        failed = await self.signed_post(client, update)
                self.assertEqual(failed.status_code, 500)
                self.assertIn("restoring old config failed", failed.json()["detail"])
                self.assertIsNone(app.state.last_applied_active_ips)
                self.assertIsNone(app.state.last_applied_content_hash)
                self.assertFalse((await self.signed_post(client, update)).json()["changed"])
                self.assertEqual(restart.call_count, 3)

    async def test_monitor_all_three_modes_use_real_socks_and_signed_receiver(self):
        config = self.config(receiver_listen_host=HOST)
        app = create_app(config)
        with socket.socket() as sock:
            sock.bind((HOST, self.receiver.ddns_api_port_lan))
            sock.listen()
            uv = uvicorn.Server(uvicorn.Config(app, log_level="critical", ws="none"))
            http_task = asyncio.create_task(uv.serve(sockets=[sock]))
            udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: MonitorUDPProbeProtocol(config), local_addr=(HOST, self.receiver.ddns_api_port_lan),
            )
            socks = await FakeSocks().start()
            monitor = None
            try:
                await until(lambda: uv.started)
                upstream = UpstreamSocks5Config("egress", "VPS", HOST, socks.port, receiver_id=self.receiver.id)
                settings = MonitorConfig(enabled=True, timeout_seconds=1, target_host=HOST, target_port=self.receiver.ddns_api_port_lan)
                gateway = replace(
                    gateway_config(14000), receivers={self.receiver.id: self.receiver},
                    socks5_egresses={upstream.id: upstream},
                    slots=(SlotBindingConfig("slot", "socks5", upstream.id, monitor_enabled=True),),
                )
                for mode in ("tcp_connect", "receiver_tcp", "receiver_tcp_udp"):
                    current = replace(gateway, monitor=replace(settings, probe_mode=mode))
                    sample = await probe_upstream(current, upstream)
                    self.assertTrue(sample.ok, (mode, sample.error))
                self.assertEqual(socks.associations, 1)

                async def on_change():
                    pass
                monitor = ProxyMonitorService(self.path / "monitor.sqlite3", on_change)
                await monitor.configure(current)
                await until(lambda: bool(monitor.egresses) and monitor.egresses[-1]["last_ok"])
                await until(lambda: not monitor._probing)
                for _ in range(5):
                    monitor.trigger_probe_now()
                await until(lambda: monitor.egresses[-1]["windows"]["10m"]["samples"] == 2)
                self.assertEqual(socks.associations, 3)
            finally:
                if monitor is not None:
                    await monitor.close()
                await socks.close()
                udp.close()
                uv.should_exit = True
                await asyncio.wait_for(http_task, 3)

    async def test_ddns_sender_deduplicates_by_receiver_and_signs_each_endpoint(self):
        from fastapi import FastAPI, Request

        app = FastAPI()
        hits = []
        gate = asyncio.Event()

        @app.get("/ip")
        async def public_ip():
            from fastapi.responses import PlainTextResponse
            await gate.wait()
            return PlainTextResponse("8.8.4.4")

        @app.post("/{receiver_id}/sync")
        async def sync(receiver_id: str, request: Request):
            from ss2socks5.ddns_receiver import verify_ddns_request_auth
            body = await request.body()
            target = targets[receiver_id]
            hits.append((receiver_id, verify_ddns_request_auth(target, request.headers, body), json.loads(body)["ip"]))
            return {"ok": True}

        with socket.socket() as sock:
            sock.bind((HOST, 0))
            sock.listen()
            port = sock.getsockname()[1]
            targets = {
                key: replace(self.receiver, id=key, name=key, token=f"fixture-{key}", api_path=f"/{key}/sync",
                             header_name=f"X-Receiver-{key}", ddns_api_port_wan=port)
                for key in ("one", "two", "off")
            }
            upstreams = {
                key: UpstreamSocks5Config(key, key, HOST, 1080, receiver_id=receiver_id)
                for key, receiver_id in (("a", "one"), ("b", "one"), ("c", "two"), ("d", "off"))
            }
            config = replace(
                gateway_config(14000), receivers=targets, socks5_egresses=upstreams,
                slots=tuple(SlotBindingConfig(key, "socks5", key, ddns_enabled=key != "d") for key in upstreams),
                ddns=DDNSConfig(enabled=True, public_ip_urls=(f"http://{HOST}:{port}/ip",)),
            )
            server = uvicorn.Server(uvicorn.Config(app, log_level="critical", ws="none"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            service = ProxyDDNSService()
            try:
                await until(lambda: server.started)
                await service.configure(config)
                await until(lambda: service._busy)
                for _ in range(5):
                    service.trigger_sync_now()
                gate.set()
                await until(lambda: not service._busy)
                self.assertCountEqual(hits, [("one", True, "8.8.4.4"), ("two", True, "8.8.4.4")])
                snapshot = service.snapshot()
                self.assertEqual(snapshot["current_public_ip"], "8.8.4.4")
                self.assertEqual(set(snapshot["receivers"]), {"one", "two"})
                self.assertTrue(all(row["status"] == "synced" for row in snapshot["receivers"].values()))
                self.assertTrue(all(row["protocol_version"] == 1 and row["active_sources"] is None
                                    for row in snapshot["receivers"].values()))
                service.trigger_sync_now()
                service.trigger_sync_now()
                await until(lambda: len(hits) == 4)
            finally:
                gate.set()
                await service.configure(None)
                server.should_exit = True
                await asyncio.wait_for(task, 3)

    def v2_gateway(self):
        target = replace(self.receiver, protocol_version=2)
        upstream = UpstreamSocks5Config("exit", "VPS", HOST, 1080, receiver_id=target.id)
        return replace(
            gateway_config(14000), source_id="CoreA", receivers={target.id: target},
            socks5_egresses={upstream.id: upstream}, slots=(SlotBindingConfig("vps", "socks5", upstream.id, ddns_enabled=True),),
            ddns=DDNSConfig(enabled=True, public_ip_urls=("http://ip.test/ip",)),
        )

    async def test_v2_sender_to_legacy_v1_route_returns_404_without_writes(self):
        app = create_app(self.config(danted_config_path=str(self.danted)))
        app.router.routes[:] = [route for route in app.router.routes if route.path == self.receiver.api_path]
        asgi = httpx.ASGITransport(app=app)
        requests = []

        async def handle(request):
            if request.url.host == "ip.test":
                return httpx.Response(200, text="8.8.4.4")
            requests.append(request.url.path)
            return await asgi.handle_async_request(request)

        service = ProxyDDNSService()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("ss2socks5.ddns_sender.httpx.AsyncClient", return_value=client):
            with patch("ss2socks5.ddns_receiver.restart_danted") as restart:
                try:
                    await service.configure(self.v2_gateway())
                    await until(lambda: service.snapshot()["receivers"][self.receiver.id]["status"] == "error")
                    self.assertEqual(service.snapshot()["receivers"][self.receiver.id]["last_error"], "HTTP 404")
                    self.assertEqual(requests, [ddns_v2_api_path(self.receiver.api_path)])
                    self.assertEqual(self.danted.read_bytes(), self.original)
                    self.assertFalse(list(self.path.glob("*.bak")))
                    restart.assert_not_called()
                finally:
                    await service.configure(None)

    async def test_v2_sender_resyncs_on_source_id_change_and_validates_remote_response(self):
        gateway = self.v2_gateway()
        calls = []
        valid = {"ok": True, "protocol_version": 2, "action": "upsert", "source_id": "CoreB",
                 "changed": True, "sources": {"CoreB": "8.8.4.4"}}
        first_sources = {"username": "192.0.2.8", "CoreA": "8.8.4.4"}
        invalid = {
            "non-IPv4 source": {**valid, "sources": {"CoreB": "8.8.4.4", "other": "::1"}},
            "wrong protocol version": {**valid, "protocol_version": 1},
            "missing source_id": {key: value for key, value in valid.items() if key != "source_id"},
            "wrong source_id": {**valid, "source_id": "CoreA"},
            "missing source entry": {**valid, "sources": {}},
            "wrong source IP": {**valid, "sources": {"CoreB": "8.8.8.8"}},
            "non-boolean changed": {**valid, "changed": 1},
            "wrong action": {**valid, "action": "remove"},
        }
        bodies = iter([{**valid, "source_id": "CoreA", "sources": first_sources}, *invalid.values(), valid])

        def handle(request):
            if request.url.host == "ip.test":
                return httpx.Response(200, text="8.8.4.4")
            self.assertEqual(request.url.path, ddns_v2_api_path(self.receiver.api_path))
            self.assertTrue(verify_ddns_request_auth(self.receiver, request.headers, request.content))
            calls.append(json.loads(request.content))
            return httpx.Response(200, json=next(bodies))

        service = ProxyDDNSService()
        client_class = httpx.AsyncClient
        with patch("ss2socks5.ddns_sender.httpx.AsyncClient",
                   side_effect=lambda **kwargs: client_class(transport=httpx.MockTransport(handle), **kwargs)):
            try:
                await service.configure(gateway)
                await until(lambda: len(calls) == 1 and not service._busy)
                self.assertEqual(service.snapshot()["receivers"][self.receiver.id]["active_sources"], first_sources)
                await service.configure(replace(gateway, source_id="CoreB"))
                for count, reason in enumerate(invalid, start=2):
                    with self.subTest(reason=reason):
                        await until(lambda: len(calls) == count and not service._busy)
                        state = service.snapshot()["receivers"][self.receiver.id]
                        self.assertEqual((state["status"], state["last_error"]), ("error", "invalid v2 receiver response"))
                    service.trigger_sync_now()
                await until(lambda: len(calls) == len(invalid) + 2 and not service._busy)
                state = service.snapshot()["receivers"][self.receiver.id]
                self.assertEqual((state["status"], state["active_sources"]), ("synced", valid["sources"]))
                self.assertEqual(calls, [
                    {"protocol_version": 2, "source_id": source, "action": "upsert", "ip": "8.8.4.4"}
                    for source in ["CoreA"] + ["CoreB"] * (len(invalid) + 1)
                ])
            finally:
                await service.configure(None)

    async def test_ddns_retry_keeps_last_completed_state_until_receiver_replies(self):
        started, release = asyncio.Event(), asyncio.Event()
        ips = iter(["8.8.4.4", "8.8.8.8"])

        async def handle(request):
            if request.url.host == "ip.test":
                return httpx.Response(200, text=next(ips))
            ip = json.loads(request.content)["ip"]
            if ip == "8.8.4.4":
                return httpx.Response(503)
            started.set()
            await release.wait()
            return httpx.Response(200, json={
                "ok": True, "protocol_version": 2, "action": "upsert", "source_id": "CoreA",
                "changed": True, "sources": {"CoreA": ip},
            })

        service = ProxyDDNSService()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("ss2socks5.ddns_sender.httpx.AsyncClient", return_value=client):
            try:
                await service.configure(self.v2_gateway())
                await until(lambda: service.snapshot()["last_error"] is not None)
                failed = service.snapshot()
                self.assertEqual(failed["last_error"], "one or more receiver updates failed")

                service.trigger_sync_now()
                await asyncio.wait_for(started.wait(), timeout=4)
                self.assertEqual(service.snapshot(), failed)

                release.set()
                await until(lambda: not service._busy)
                recovered = service.snapshot()
                self.assertIsNone(recovered["last_error"])
                self.assertEqual(recovered["current_public_ip"], "8.8.8.8")
                self.assertEqual(recovered["receivers"][self.receiver.id]["status"], "synced")
            finally:
                await service.configure(None)

    async def test_ddns_caches_verified_tls_context_across_concurrent_clients_and_reconfiguration(self):
        create_context = httpx.create_ssl_context
        client_class = httpx.AsyncClient
        loop_thread = threading.get_ident()
        creation_threads = []

        def create(**kwargs):
            creation_threads.append(threading.get_ident())
            return create_context(**kwargs)

        def handle(request):
            if request.method == "GET":
                return httpx.Response(200, text="8.8.4.4")
            source = json.loads(request.content)["source_id"]
            return httpx.Response(200, json={
                "ok": True, "protocol_version": 2, "action": "upsert", "source_id": source,
                "changed": True, "sources": {source: "8.8.4.4"},
            })

        def client(**kwargs):
            return client_class(transport=httpx.MockTransport(handle), **kwargs)

        one, two = ProxyDDNSService(), ProxyDDNSService()
        config = self.v2_gateway()
        with (
            patch("ss2socks5.ddns_sender._ssl_context", None),
            patch("ss2socks5.ddns_sender.httpx.create_ssl_context", side_effect=create) as build,
            patch("ss2socks5.ddns_sender.httpx.AsyncClient", side_effect=client) as clients,
        ):
            try:
                await asyncio.gather(one.configure(config), two.configure(config))
                await until(lambda: one.snapshot()["last_checked_at"] and two.snapshot()["last_checked_at"])
                await one.configure(replace(config, source_id="CoreB"))
                await until(lambda: one.snapshot()["receivers"][self.receiver.id]["status"] == "synced")
            finally:
                await asyncio.gather(one.configure(None), two.configure(None))
        build.assert_called_once_with(verify=True, trust_env=False)
        self.assertNotEqual(creation_threads[0], loop_thread)
        contexts = [call.kwargs["verify"] for call in clients.call_args_list]
        self.assertEqual(len(contexts), 3)
        self.assertTrue(all(context is contexts[0] for context in contexts))
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(contexts[0].check_hostname)

    async def test_ddns_public_ip_timeout_falls_back_and_slow_receiver_recovers_next_round(self):
        config = self.v2_gateway()
        config = replace(config, ddns=replace(
            config.ddns, request_timeout_seconds=0.15,
            public_ip_urls=("http://ip.test/slow", "http://ip.test/ok"),
        ))
        valid = {
            "ok": True, "protocol_version": 2, "action": "upsert", "source_id": "CoreA",
            "changed": True, "sources": {"CoreA": "8.8.4.4"},
        }
        paths, closed = [], []

        class SlowStream(httpx.AsyncByteStream):
            def __init__(self, path):
                self.path = path

            async def __aiter__(self):
                for _ in range(12):
                    await asyncio.sleep(0.03)
                    yield b" "
                yield json.dumps(valid).encode()

            async def aclose(self):
                closed.append(self.path)

        def handle(request):
            path = request.url.path
            paths.append(path)
            if path == "/slow" or (request.method == "POST" and paths.count(path) == 1):
                return httpx.Response(200, stream=SlowStream(path))
            return httpx.Response(200, text="8.8.4.4") if request.method == "GET" else httpx.Response(200, json=valid)

        service = ProxyDDNSService()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(service.configure, None)
        with patch("ss2socks5.ddns_sender.httpx.AsyncClient", return_value=client):
            await service.configure(config)
            await until(lambda: service.snapshot()["last_error"] is not None)
            endpoint = ddns_v2_api_path(self.receiver.api_path)
            failed = service.snapshot()
            self.assertEqual(paths, ["/slow", "/ok", endpoint])
            self.assertEqual(closed, ["/slow", endpoint])
            self.assertEqual(failed["last_error"], "one or more receiver updates failed")
            receiver = failed["receivers"][self.receiver.id]
            self.assertEqual((receiver["status"], receiver["last_error"]), ("error", "TimeoutError"))
            service.trigger_sync_now()
            await until(lambda: service.snapshot()["receivers"][self.receiver.id]["status"] == "synced")
        self.assertIsNone(service.snapshot()["last_error"])

    async def test_ddns_v2_stream_accepts_64_kib_and_stops_reading_above_the_limit(self):
        response_body = json.dumps({
            "ok": True, "protocol_version": 2, "action": "upsert", "source_id": "CoreA",
            "changed": True, "sources": {"CoreA": "8.8.4.4"},
        }).encode().ljust(65536)
        sent, attempts = [], 0

        class ReceiverStream(httpx.AsyncByteStream):
            def __init__(self, oversized):
                self.oversized = oversized

            async def __aiter__(self):
                yield response_body[:32768]
                yield response_body[32768:]
                if self.oversized:
                    sent.append("over limit")
                    yield b" "
                    sent.append("unread")
                    yield b" "

        def handle(request):
            nonlocal attempts
            if request.method == "GET":
                return httpx.Response(200, text="8.8.4.4")
            attempts += 1
            return httpx.Response(200, stream=ReceiverStream(attempts == 2))

        service = ProxyDDNSService()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(service.configure, None)
        with patch("ss2socks5.ddns_sender.httpx.AsyncClient", return_value=client):
            await service.configure(self.v2_gateway())
            await until(lambda: service.snapshot()["receivers"][self.receiver.id]["status"] == "synced")
            service.trigger_sync_now()
            await until(lambda: service.snapshot()["receivers"][self.receiver.id]["status"] == "error")
            self.assertEqual(service.snapshot()["receivers"][self.receiver.id]["last_error"], "invalid v2 receiver response")
        self.assertEqual(sent, ["over limit"])
        kwargs = {"expected_action": "upsert", "expected_source_id": "CoreA", "expected_ip": "8.8.4.4"}
        self.assertEqual(parse_ddns_v2_response(httpx.Response(200, content=response_body), **kwargs),
                         (True, {"CoreA": "8.8.4.4"}))
        with self.assertRaisesRegex(ValueError, "invalid v2 receiver response"):
            parse_ddns_v2_response(httpx.Response(200, content=response_body + b" "), **kwargs)
