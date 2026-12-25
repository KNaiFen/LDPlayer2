import asyncio
import hashlib
import hmac
import json
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ss2socks5 import ddns_tcp
from ss2socks5.config import parse_gateway_config
from ss2socks5.ddns_export_receiver_configs import build_receiver_export_payload
from ss2socks5.receiver_config import _parse_ddns


class DDNSConfigTransportTests(unittest.TestCase):
    def test_default_null_invalid_and_http_field_round_trip(self):
        self.assertEqual(_parse_ddns({}).transport, "http")
        self.assertEqual(_parse_ddns({"transport": None}).transport, "http")
        for invalid in (True, False, 1, 1.0, [], {}, "udp"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _parse_ddns({"transport": invalid})

        def parse(transport):
            return parse_gateway_config({
                "core_id": "core", "source_id": "source", "config_version": "v1", "enabled": False,
                "shadowsocks": {"listen_port_start": 8388},
                "receivers": {"rx": {
                    "host": "receiver.example", "transport": transport,
                    "api_path": "/legacy-ddns", "monitor_probe_path": "/legacy-probe",
                    "header_name": "X-Legacy-Signature", "timestamp_header_name": "X-Legacy-Time",
                }},
            }).receivers["rx"]

        http = parse("http")
        tcp = parse("tcp")
        for endpoint in (http, tcp):
            self.assertEqual((endpoint.api_path, endpoint.monitor_probe_path),
                             ("/legacy-ddns", "/legacy-probe"))
            self.assertEqual((endpoint.header_name, endpoint.timestamp_header_name),
                             ("X-Legacy-Signature", "X-Legacy-Time"))
        self.assertEqual((http.transport, tcp.transport), ("http", "tcp"))
        from dataclasses import asdict
        from ss2socks5.config import diff_restart_required_fields
        before = parse_gateway_config({
            "core_id": "core", "source_id": "source", "config_version": "v1", "enabled": False,
            "shadowsocks": {"listen_port_start": 8388}, "receivers": {"rx": {"host": "receiver.example", "transport": "http"}},
        })
        after = parse_gateway_config({
            "core_id": "core", "source_id": "source", "config_version": "v2", "enabled": False,
            "shadowsocks": {"listen_port_start": 8388}, "receivers": {"rx": {"host": "receiver.example", "transport": "tcp"}},
        })
        self.assertEqual(diff_restart_required_fields(before, after), [])
        from ldplayer2_core.proxy_config import gateway_config_version
        self.assertNotEqual(
            gateway_config_version({"receivers": [asdict(before.receivers["rx"])]}),
            gateway_config_version({"receivers": [asdict(after.receivers["rx"])]}),
        )

    def test_receiver_export_contains_transport_and_retains_http_settings(self):
        from ss2socks5.config import ReceiverEndpointConfig

        receiver = ReceiverEndpointConfig(
            "rx", "Receiver", "receiver.example", ddns_api_port_lan=8080, transport="tcp",
            api_path="/legacy-ddns", monitor_probe_path="/legacy-probe",
            header_name="X-Legacy-Signature", timestamp_header_name="X-Legacy-Time", token="secret",
        )
        payload = build_receiver_export_payload(receiver)
        self.assertEqual(payload["ddns"]["transport"], "tcp")
        self.assertEqual(payload["ddns"]["api_path"], "/legacy-ddns")
        self.assertEqual(payload["ddns"]["monitor_probe_path"], "/legacy-probe")
        self.assertEqual(payload["ddns"]["header_name"], "X-Legacy-Signature")
        self.assertEqual(payload["ddns"]["timestamp_header_name"], "X-Legacy-Time")

    def test_removing_last_ddns_target_clears_receiver_error_state(self):
        from ss2socks5.config import ReceiverEndpointConfig
        from ss2socks5.ddns_sender import ProxyDDNSService

        service = ProxyDDNSService()
        target = ReceiverEndpointConfig("old", "Old receiver", "receiver.example", token="token")
        service._settings = object()
        service._targets = {"old": target}
        service._source_id = "source"
        service._state["receivers"] = {"old": {"status": "error", "last_error": "connection failed"}}
        service._state["last_error"] = "one or more receiver updates failed"
        asyncio.run(service.configure(None))
        self.assertEqual(service.snapshot()["receivers"], {})
        self.assertIsNone(service.snapshot()["last_error"])

    def test_same_endpoint_different_egress_has_distinct_udp_route_signature(self):
        from ss2socks5.config import UpstreamSocks5Config
        from ss2socks5.routing import egress_signature

        one = UpstreamSocks5Config("one", "One", "192.0.2.7", 1080)
        two = UpstreamSocks5Config("two", "Two", "192.0.2.7", 1080)
        self.assertNotEqual(egress_signature(one), egress_signature(two))

    def test_unmonitored_socks5_without_samples_is_unmonitored(self):
        from backend.proxy_service import resolve_egress_health_state

        self.assertEqual(
            resolve_egress_health_state({"egress_id": "s", "egress_type": "socks5"}, None)[0],
            "unmonitored",
        )


class DDNSPlaintextTCPTests(unittest.IsolatedAsyncioTestCase):
    TOKEN = "fixture-token"

    def test_signature_vector_and_cross_operation_replay_rejection(self):
        body = {"ip": "192.0.2.7"}
        timestamp = 1_700_000_000
        canonical = b'{"ip":"192.0.2.7"}'
        expected = hmac.new(
            self.TOKEN.encode(), str(timestamp).encode() + b".ddns_v1." + canonical, hashlib.sha256,
        ).hexdigest()
        self.assertEqual(ddns_tcp.signature(self.TOKEN, timestamp, "ddns_v1", body), expected)
        envelope = {"timestamp": timestamp, "op": "ddns_v1", "body": body, "signature": expected}
        self.assertEqual(ddns_tcp.verify_request(envelope, self.TOKEN, 120, now=timestamp), ("ddns_v1", body))
        envelope["op"] = "ddns_v2"
        with self.assertRaises(ValueError):
            ddns_tcp.verify_request(envelope, self.TOKEN, 120, now=timestamp)
        for timestamp_value in (True, 1.0, "1700000000"):
            envelope.update(timestamp=timestamp_value, op="ddns_v1", signature=expected)
            with self.subTest(timestamp=timestamp_value), self.assertRaises(ValueError):
                ddns_tcp.verify_request(envelope, self.TOKEN, 120, now=timestamp)

    async def asyncSetUp(self):
        async def dispatch(op, body):
            if op == "monitor_probe":
                return 200, {"ok": True, "nonce": body["nonce"]}
            return 200, {"ok": True, "op": op, **body}

        self.server = await asyncio.start_server(
            lambda reader, writer: ddns_tcp.serve_connection(
                reader, writer, token=self.TOKEN, max_clock_skew_seconds=120, dispatch=dispatch,
            ), "127.0.0.1", 0,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def test_wire_is_utf8_json_newline_and_exchange_on_stream_keeps_writer_open(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        timestamp = 1_700_000_000
        body = {"ip": "192.0.2.7"}
        request = {
            "body": body, "op": "ddns_v1",
            "signature": ddns_tcp.signature(self.TOKEN, timestamp, "ddns_v1", body),
            "timestamp": timestamp,
        }
        # Use the current clock for server skew validation while inspecting the actual wire bytes.
        request["timestamp"] = int(time.time())
        request["signature"] = ddns_tcp.signature(self.TOKEN, request["timestamp"], "ddns_v1", body)
        wire = json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
        self.assertEqual(wire[0:1], b"{")
        self.assertNotIn(b"\r\n", wire)
        self.assertTrue(wire.endswith(b"\n"))
        writer.write(wire)
        await writer.drain()
        response = await ddns_tcp.read_limited_line(reader)
        self.assertEqual(response[0:1], b"{")
        self.assertEqual(json.loads(response), {"body": {"ok": True, "op": "ddns_v1", "ip": "192.0.2.7"}, "status": 200})
        await ddns_tcp.wait_closed(writer)

        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        envelope = await ddns_tcp.exchange_on_stream(
            reader, writer, token=self.TOKEN, op="monitor_probe", body={"nonce": "n"},
        )
        self.assertEqual(envelope["body"]["nonce"], "n")
        self.assertFalse(writer.is_closing())
        await ddns_tcp.wait_closed(writer)

    async def test_bad_auth_http_frame_and_over_limit_lines_close_without_response(self):
        bad = json.dumps({"timestamp": int(time.time()), "op": "ddns_v1", "body": {},
                          "signature": "0" * 64}, separators=(",", ":")).encode() + b"\n"
        for wire in (bad, b"GET / HTTP/1.1\r\nHost: receiver\r\n\r\n", b"{" + b"x" * 65536):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(wire)
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b"")
            await ddns_tcp.wait_closed(writer)

    async def test_deeply_nested_request_closes_and_response_becomes_protocol_error(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(b"{}\n")
        await writer.drain()
        with patch.object(ddns_tcp.json, "loads", side_effect=RecursionError):
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b"")
        await ddns_tcp.wait_closed(writer)

        class Reader:
            async def read(self, _size):
                return b"{}\n"

        class Writer:
            def write(self, _data):
                pass

            async def drain(self):
                pass

        with patch.object(ddns_tcp.json, "loads", side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, "invalid DDNS TCP response JSON"):
                await ddns_tcp._exchange(
                    Reader(), Writer(), token=self.TOKEN, op="ddns_v1", body={}, timeout=1, deadline=None,
                )

    async def test_response_line_is_capped(self):
        response = ddns_tcp._response_bytes(200, body={"large": "x" * 70000})
        self.assertLessEqual(len(response), ddns_tcp.MAX_LINE_BYTES)
        self.assertEqual(json.loads(response)["status"], 500)

    async def test_receiver_tcp_runs_without_optional_web_and_crypto_imports(self):
        with tempfile.TemporaryDirectory() as folder:
            danted = Path(folder) / "danted.conf"
            danted.write_text(
                "client pass\n{\n  from: 192.0.2.8/32 port 1-65535 to: 0.0.0.0/0\n"
                "  socksmethod: username\n}\n", encoding="utf-8",
            )
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            script = r'''
import asyncio, sys
class BlockOptional:
    blocked = {"fastapi", "uvicorn", "httpx", "pydantic", "cryptography"}
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self.blocked:
            raise ImportError("blocked optional dependency: " + fullname)
sys.meta_path.insert(0, BlockOptional())
from ss2socks5.receiver_config import DDNSReceiverConfig, ReceiverDDNSConfig
from ss2socks5.ddns_receiver import run_api_async
config = DDNSReceiverConfig((), ReceiverDDNSConfig(
    token="fixture-token", transport="tcp", protocol_version=2,
    danted_config_path=sys.argv[2], danted_restart_command=(sys.executable, "-c", "pass"),
))
asyncio.run(run_api_async(config, int(sys.argv[1]), "ERROR"))
'''
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", script, str(port), str(danted),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(8):
                    while True:
                        try:
                            reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        except OSError:
                            await asyncio.sleep(0.03)
                            continue
                        writer.close()
                        await writer.wait_closed()
                        break
                held = await asyncio.gather(*(
                    asyncio.open_connection("127.0.0.1", port) for _ in range(65)
                ))
                await asyncio.sleep(0.05)
                reads = [asyncio.create_task(reader.read(1)) for reader, _writer in held]
                done, pending = await asyncio.wait(reads, timeout=0.1)
                closed = sum(task.result() == b"" for task in done)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                self.assertGreaterEqual(closed, 1)
                await asyncio.gather(*(ddns_tcp.wait_closed(writer) for _reader, writer in held))
                result = await ddns_tcp.exchange_tcp(
                    "127.0.0.1", port, token=self.TOKEN, op="ddns_v1", body={"ip": "192.0.2.9"},
                )
                self.assertEqual(result["status"], 200)
                result = await ddns_tcp.exchange_tcp(
                    "127.0.0.1", port, token=self.TOKEN, op="ddns_v2",
                    body={"protocol_version": 2, "source_id": "Core_A", "action": "upsert", "ip": "192.0.2.10"},
                )
                self.assertEqual(result["body"]["sources"], {"Core_A": "192.0.2.10"})
                result = await ddns_tcp.exchange_tcp(
                    "127.0.0.1", port, token=self.TOKEN, op="monitor_probe",
                    body={"kind": "ss2socks5-monitor-request-v1", "protocol": "tcp", "nonce": "child-check"},
                )
                self.assertEqual(result["body"]["nonce"], "child-check")
            finally:
                process.terminate()
                await process.wait()

    async def test_monitor_socks_reuses_tcp_stream_for_both_receiver_modes(self):
        from ss2socks5.config import parse_gateway_config
        from ss2socks5.ddns_receiver import MonitorUDPProbeProtocol, MONITOR_PROBE_RESPONSE_KIND
        from ss2socks5.monitor import probe_upstream
        from tests.test_proxy_gateway import FakeSocks, HOST

        async def dispatch(op, body):
            return 200, {"ok": True, "kind": MONITOR_PROBE_RESPONSE_KIND,
                         "protocol": "tcp", "nonce": body["nonce"]}

        tcp = await asyncio.start_server(
            lambda reader, writer: ddns_tcp.serve_connection(
                reader, writer, token=self.TOKEN, max_clock_skew_seconds=120, dispatch=dispatch,
            ), HOST, 0,
        )
        port = tcp.sockets[0].getsockname()[1]
        from ss2socks5.config import ReceiverEndpointConfig
        receiver = ReceiverEndpointConfig("r", "Receiver", HOST, ddns_api_port_lan=port,
                                          token=self.TOKEN, transport="tcp")
        udp_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: MonitorUDPProbeProtocol(receiver), local_addr=(HOST, port),
        )
        socks = await FakeSocks().start()
        try:
            samples = []
            for mode in ("receiver_tcp", "receiver_tcp_udp"):
                config = parse_gateway_config({
                    "core_id": "core", "source_id": "source", "config_version": "v1", "enabled": True,
                    "shadowsocks": {"listen_port_start": 8388, "password": "fixture-password"},
                    "monitor": {"enabled": True, "probe_mode": mode, "timeout_seconds": 2},
                    "socks5_egresses": {"s": {
                        "host": HOST, "port": socks.port, "receiver_id": "r",
                        "ddns_api_port_lan": port,
                    }},
                    "receivers": {"r": {"host": HOST, "transport": "tcp", "token": self.TOKEN,
                                          "ddns_api_port_lan": port}},
                    "slots": [{"slot_id": "s", "egress_type": "socks5", "egress_id": "s",
                               "monitor_enabled": True}],
                })
                samples.append(await probe_upstream(config, config.socks5_egresses["s"]))
            self.assertTrue(all(sample.tcp_ok for sample in samples))
            self.assertTrue(samples[0].probe_profile.startswith(f"v1:receiver_tcp:tcp:{HOST}:{port}"))
            self.assertNotEqual(samples[0].probe_profile, samples[1].probe_profile)
            self.assertTrue(samples[1].udp_ok)
            async with asyncio.timeout(2):
                while socks.controls:
                    await asyncio.sleep(0.01)

            async def stalled(reader, writer):
                await reader.readline()
                try:
                    await reader.read()
                finally:
                    writer.close()
                    await writer.wait_closed()

            slow = await asyncio.start_server(stalled, HOST, 0)
            slow_port = slow.sockets[0].getsockname()[1]
            config = parse_gateway_config({
                "core_id": "core", "source_id": "source", "config_version": "v1", "enabled": True,
                "shadowsocks": {"listen_port_start": 8388, "password": "fixture-password"},
                "monitor": {"enabled": True, "probe_mode": "receiver_tcp", "timeout_seconds": 0.1},
                "socks5_egresses": {"s": {"host": HOST, "port": socks.port, "receiver_id": "slow",
                                              "ddns_api_port_lan": slow_port}},
                "receivers": {"slow": {"host": HOST, "transport": "tcp", "token": self.TOKEN,
                                          "ddns_api_port_lan": slow_port}},
                "slots": [{"slot_id": "s", "egress_type": "socks5", "egress_id": "s",
                           "monitor_enabled": True}],
            })
            failed = await probe_upstream(config, config.socks5_egresses["s"])
            self.assertFalse(failed.tcp_ok)
            async with asyncio.timeout(2):
                while socks.controls:
                    await asyncio.sleep(0.01)
            slow.close()
            await slow.wait_closed()
        finally:
            udp_transport.close()
            tcp.close()
            await tcp.wait_closed()
            await socks.close()


class GatewayUpgradeCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    def test_gateway_payload_omits_default_http_transport_for_rolling_upgrade(self):
        from dataclasses import replace
        from ldplayer2_core.proxy_config import (
            ProxyEgressConfig, ProxyReceiverConfig, ProxySettings, ProxySlotBindingConfig,
            CoreProxyConfig, build_core_gateway_payload, gateway_config_version,
        )
        from ss2socks5.config import DDNSConfig, MonitorConfig, ProxyDefaults, RequestFilterConfig, ShadowsocksConfig
        from tests.helpers import make_config

        with tempfile.TemporaryDirectory() as td:
            base = make_config(str(Path(td) / "metrics.sqlite3"))
            core_id = base.cores[0].id
            egress = ProxyEgressConfig(id="eg1", name="E1", host="198.51.100.10", port=1080, receiver_id="rx1")
            core_proxy = CoreProxyConfig(
                enabled=True, source_id="src1", allocation_strategy="fixed_slot_with_fallback",
                shadowsocks=ShadowsocksConfig(
                    listen_host="127.0.0.1", listen_port_start=8388, listen_port_end=8388,
                    method="chacha20-ietf-poly1305", password="pw",
                ),
                direct_egresses=(),
                slots=(ProxySlotBindingConfig(slot_id="s1", egress_type="socks5", egress_id="eg1"),),
                slot_overrides={}, proxy_defaults=ProxyDefaults(), request_filter=RequestFilterConfig(),
                monitor=MonitorConfig(), ddns=DDNSConfig(), node_ports={},
            )
            http_cfg = replace(base, proxy=ProxySettings(
                egresses=(egress,),
                receivers=(ProxyReceiverConfig(id="rx1", name="R1", host="198.51.100.10", transport="http"),),
                cores={core_id: core_proxy},
            ))
            tcp_cfg = replace(base, proxy=ProxySettings(
                egresses=(egress,),
                receivers=(ProxyReceiverConfig(id="rx1", name="R1", host="198.51.100.10", transport="tcp"),),
                cores={core_id: core_proxy},
            ))
            http_payload = build_core_gateway_payload(http_cfg, core_id, "v-http")
            tcp_payload = build_core_gateway_payload(tcp_cfg, core_id, "v-tcp")
            self.assertNotIn("transport", http_payload["receivers"]["rx1"])
            self.assertEqual(tcp_payload["receivers"]["rx1"]["transport"], "tcp")
            self.assertEqual(parse_gateway_config(http_payload).receivers["rx1"].transport, "http")
            self.assertEqual(parse_gateway_config(tcp_payload).receivers["rx1"].transport, "tcp")
            self.assertNotEqual(gateway_config_version(http_payload), gateway_config_version(tcp_payload))

    async def test_gateway_restart_accepts_newer_schema_desired_config_when_code_update_pending(self):
        from ss2socks5.gateway import ProxyGateway, RESTART_EXIT_CODE

        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            desired_raw = {
                "schema_version": 1, "core_id": "core", "source_id": "src", "config_version": "v-future",
                "enabled": False, "shadowsocks": {"listen_port_start": 8388},
                "receivers": {"rx": {"host": "receiver.example", "future_field": "v2"}},
            }
            (data_dir / "desired_config.json").write_text(json.dumps(desired_raw), encoding="utf-8")
            (data_dir / "desired_config.json.last-good").write_text(json.dumps(desired_raw), encoding="utf-8")

            gateway = ProxyGateway("core", data_dir)
            try:
                with self.assertRaises(ValueError):
                    await gateway._dispatch("gateway.restart", {
                        "expected_instance_id": gateway.instance_id, "target_config_version": "v-future",
                    })
                # Restore desired_config.json after strict rejection and mark code_update_pending.json
                (data_dir / "desired_config.json").write_text(json.dumps(desired_raw), encoding="utf-8")
                (data_dir / "code_update_pending.json").write_text('{"changed_at": 1.0}', encoding="utf-8")
                response = await gateway._dispatch("gateway.restart", {
                    "expected_instance_id": gateway.instance_id, "target_config_version": "v-future",
                })
                self.assertEqual(response, {"ok": True, "accepted": True})
                self.assertEqual(gateway.exit_code, RESTART_EXIT_CODE)
                marker = json.loads((data_dir / "apply_desired_restart.json").read_text(encoding="utf-8"))
                self.assertEqual(marker["target_config_version"], "v-future")
            finally:
                await gateway.close()


if __name__ == "__main__":
    unittest.main()
