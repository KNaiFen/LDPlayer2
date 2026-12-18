import asyncio
from contextlib import closing
from dataclasses import replace
import ipaddress
import json
from pathlib import Path
import random
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ss2socks5.config import (
    DirectEgressConfig, GatewayRuntimeConfig, MonitorConfig, ProxyDefaults,
    ReceiverEndpointConfig, RequestFilterConfig, ShadowsocksConfig, SlotBindingConfig, UpstreamSocks5Config,
    atomic_write_json, load_gateway_config, parse_gateway_config,
)
from ss2socks5.ddns_receiver import MONITOR_PROBE_RESPONSE_KIND, MonitorUDPProbeProtocol
from ss2socks5.gateway import ProxyGateway, RESTART_EXIT_CODE, send_gateway_control_request
from ss2socks5.monitor import ProbeSample, ProxyMonitorService, SQLiteHealthStore, close_writer, probe_upstream
from ss2socks5.routing import build_port_route_snapshot
from ss2socks5.runtime_stats import RuntimeStats
from ss2socks5.server import SS2Socks5Server
from ss2socks5.shadowsocks import (
    SUPPORTED_METHODS, ShadowsocksStreamReader, ShadowsocksStreamWriter, decrypt_udp_packet,
    encode_target_address, encrypt_udp_packet, parse_target_from_bytes,
)


HOST = "127.0.0.1"
PASSWORD = "test-only"
METHOD = "aes-256-gcm"
TCP_PROFILE = "v1:tcp_connect:1.1.1.1:443"


def free_port(count=1):
    for _ in range(50):
        sockets = []
        try:
            # Windows allocates ephemeral ports sequentially. Keep this
            # reserved range away from the sockets allocated by the fixtures.
            start = random.randrange(18000, 44000)
            for port in range(start, start + count):
                tcp = socket.socket()
                sockets.append(tcp)
                tcp.bind((HOST, port))
                udp = socket.socket(type=socket.SOCK_DGRAM)
                sockets.append(udp)
                udp.bind((HOST, port))
            return start
        except OSError:
            continue
        finally:
            for sock in sockets:
                sock.close()
    raise RuntimeError("cannot reserve local loopback ports")


async def until(predicate, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def gateway_config(port, *, count=1, version="v1"):
    return GatewayRuntimeConfig(
        "test-core", "test-source", version, True,
        ShadowsocksConfig(HOST, port, port + count - 1, METHOD, PASSWORD),
        (SlotBindingConfig("direct-slot", "direct", "direct"),),
        direct_egresses={"direct": DirectEgressConfig("direct", "Direct")},
        proxy_defaults=ProxyDefaults(0.5, 5, 32),
    )


class UDPQueue(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.received.put_nowait((data, addr))


class UDPEcho(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.transport.sendto(data.upper(), addr)


class FakeSocksRelay(UDPEcho):
    def __init__(self):
        self.clients = {}

    def datagram_received(self, data, addr):
        if addr in self.clients:
            self.transport.sendto(b"\0\0\0" + encode_target_address(*addr) + data, self.clients[addr])
        else:
            assert data[:3] == b"\0\0\0"
            host, port, offset = parse_target_from_bytes(data[3:])
            assert host == HOST
            self.clients[(host, port)] = addr
            self.transport.sendto(data[3 + offset:], (host, port))


class FakeSocks:
    def __init__(self):
        self.controls = set()
        self.tasks = set()
        self.associations = 0
        self.auth_delay = 0.0
        self.association_gate = asyncio.Event()
        self.association_gate.set()

    async def start(self):
        self.server = await asyncio.start_server(self._handle, HOST, 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def _handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        self.controls.add(writer)
        relay = upstream = None
        try:
            version, count = await reader.readexactly(2)
            assert version == 5 and 0 in await reader.readexactly(count)
            if self.auth_delay:
                await asyncio.sleep(self.auth_delay)
            writer.write(b"\x05\0")
            await writer.drain()
            version, command, reserved, address_kind = await reader.readexactly(4)
            assert (version, reserved, address_kind) == (5, 0, 1)
            address = await reader.readexactly(6)
            if command == 3:
                self.associations += 1
                await self.association_gate.wait()
                relay, _ = await asyncio.get_running_loop().create_datagram_endpoint(FakeSocksRelay, local_addr=(HOST, 0))
                address = encode_target_address(*relay.get_extra_info("sockname"))[1:]
            else:
                assert command == 1
                host, port, _ = parse_target_from_bytes(b"\x01" + address)
                assert host == HOST
                remote, upstream = await asyncio.open_connection(host, port)
            writer.write(b"\x05\0\0\x01" + address)
            await writer.drain()
            if command == 3:
                await reader.read()
            else:
                async def pipe(source, destination):
                    while chunk := await source.read(4096):
                        destination.write(chunk)
                        await destination.drain()
                    destination.write_eof()

                async with asyncio.TaskGroup() as group:
                    group.create_task(pipe(reader, upstream))
                    group.create_task(pipe(remote, writer))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if relay is not None:
                relay.close()
            if upstream is not None:
                upstream.close()
                await upstream.wait_closed()
            writer.close()
            await writer.wait_closed()
            self.controls.discard(writer)
            self.tasks.discard(task)

    async def drop_controls(self):
        writers = tuple(self.controls)
        for writer in writers:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in writers))

    async def close(self):
        self.association_gate.set()
        self.server.close()
        await self.server.wait_closed()
        await self.drop_controls()
        await asyncio.gather(*self.tasks)


class ProxyTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.echo, _ = await self.loop.create_datagram_endpoint(UDPEcho, local_addr=(HOST, 0))
        self.addCleanup(self.echo.close)
        self.echo_port = self.echo.get_extra_info("sockname")[1]
        self.udp, self.responses = await self.loop.create_datagram_endpoint(UDPQueue, local_addr=(HOST, 0))
        self.addCleanup(self.udp.close)

    async def new_socks(self):
        socks = await FakeSocks().start()
        self.addAsyncCleanup(socks.close)
        return socks

    async def new_proxy(self, config):
        proxy = SS2Socks5Server(config)
        self.addAsyncCleanup(proxy.close)
        await proxy.start()
        return proxy

    def send_udp(self, port, *, target=HOST, content=b"echo", method=METHOD):
        plaintext = encode_target_address(target, self.echo_port) + content
        self.udp.sendto(encrypt_udp_packet(plaintext, method, PASSWORD), (HOST, port))

    async def assert_udp_echo(self, port, *, content=b"echo", method=METHOD):
        self.send_udp(port, content=content, method=method)
        data, addr = await asyncio.wait_for(self.responses.received.get(), 2)
        self.assertEqual(addr, (HOST, port))
        self.assertEqual(decrypt_udp_packet(data, method, PASSWORD), encode_target_address(HOST, self.echo_port) + content.upper())

    def use_socks(self, config, *socks):
        return replace(
            config,
            socks5_egresses={str(i): UpstreamSocks5Config(str(i), str(i), HOST, server.port) for i, server in enumerate(socks)},
            slots=tuple(SlotBindingConfig(str(i), "socks5", str(i), allow_fallback=True) for i, _ in enumerate(socks)),
        )

    async def test_shadowsocks_tcp_and_udp_roundtrip_all_four_ciphers(self):
        async def echo(reader, writer):
            try:
                while chunk := await reader.read(4096):
                    writer.write(chunk.upper())
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        tcp_echo = await asyncio.start_server(echo, HOST, 0)
        self.addAsyncCleanup(tcp_echo.wait_closed)
        self.addCleanup(tcp_echo.close)
        target_port = tcp_echo.sockets[0].getsockname()[1]
        socks = await self.new_socks()
        self.assertEqual(len(SUPPORTED_METHODS), 4)
        for method in sorted(SUPPORTED_METHODS):
            with self.subTest(method=method):
                port = free_port()
                config = self.use_socks(gateway_config(port), socks)
                config = replace(config, shadowsocks=replace(config.shadowsocks, method=method))
                proxy = await self.new_proxy(config)
                reader, writer = await asyncio.open_connection(HOST, port)
                ss_reader = ShadowsocksStreamReader(reader, method, PASSWORD)
                ss_writer = ShadowsocksStreamWriter(writer, method, PASSWORD)
                try:
                    ss_writer.write(encode_target_address(HOST, target_port) + b"hello")
                    await ss_writer.drain()
                    self.assertEqual(await asyncio.wait_for(ss_reader.readexactly(5), 2), b"HELLO")
                    await self.assert_udp_echo(port, method=method)
                finally:
                    writer.close()
                    await writer.wait_closed()
                await proxy.close()

    async def test_explicit_only_forwards_bound_port_and_rejects_unbound_or_disabled_primary(self):
        port = free_port(count=2)
        config = self.use_socks(gateway_config(port, count=2), await self.new_socks(), await self.new_socks())
        config = replace(config, allocation_strategy="explicit_only", slot_overrides={port: "0"})
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        self.send_udp(port + 1)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.responses.received.get(), 0.25)
        await proxy.update_runtime_state(config, build_port_route_snapshot(config, {"0"}))
        self.send_udp(port)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.responses.received.get(), 0.25)

    async def test_tcp_traffic_counts_only_outbound_attempts_and_resets_on_endpoint_change(self):
        port = free_port()
        config = replace(gateway_config(port), request_filter=RequestFilterConfig(blocked_domains=("blocked.test",)))
        proxy = await self.new_proxy(config)
        stats = proxy.stats

        async def send_request(host=None, target_port=80):
            reader, writer = await asyncio.open_connection(HOST, port)
            try:
                if host is None:
                    writer.write(b"truncated")
                    await writer.drain()
                else:
                    client = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
                    client.write(encode_target_address(host, target_port))
                    await client.drain()
                writer.write_eof()
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            finally:
                writer.close()
                await writer.wait_closed()

        with patch("ss2socks5.server.connect_via_egress", new_callable=AsyncMock) as connect:
            await send_request()
            await send_request("blocked.test")
            connect.assert_not_awaited()
            for failure in (asyncio.IncompleteReadError(b"", 4), OSError("fixture"), TimeoutError()):
                connect.side_effect = failure
                await send_request(HOST)
            self.assertEqual(connect.await_count, 3)
        stats.report(loop_lag_ms=0)
        snapshot = stats.snapshot()
        self.assertEqual(snapshot["counters"]["tcp.finished.invalid.egress_direct"], 1)
        self.assertEqual(snapshot["counters"]["tcp.finished.blocked.egress_direct"], 1)
        self.assertEqual(snapshot["counters"]["tcp.finished.upstream_failure.egress_direct"], 3)
        self.assertEqual(snapshot["egress_traffic"]["direct"], {
            "window_seconds": 600, "tcp_connect_ok": 0, "tcp_connect_timeout": 1,
            "tcp_connect_error": 2, "tcp_connect_total": 3, "tcp_connect_fail_rate": 100,
            "tcp_connect_avg_ms": None, "tcp_connect_p50_ms": None, "tcp_connect_p95_ms": None,
        })
        listener = await asyncio.start_server(lambda _reader, writer: writer.close(), HOST, 0)
        async with listener:
            await send_request(HOST, listener.sockets[0].getsockname()[1])
        self.assertEqual(stats.snapshot()["egress_traffic"]["direct"]["tcp_connect_ok"], 1)

        started = asyncio.Event()
        release = asyncio.Event()

        async def late_failure(*args):
            started.set()
            await release.wait()
            raise OSError("old endpoint")

        changed_egress = replace(config.direct_egresses["direct"], local_host=HOST)
        changed = replace(config, direct_egresses={"direct": changed_egress})
        with patch("ss2socks5.server.connect_via_egress", side_effect=late_failure):
            pending = asyncio.create_task(send_request(HOST))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await proxy.update_runtime_state(changed, build_port_route_snapshot(changed, set()))
                self.assertEqual(stats.snapshot()["egress_traffic"], {})
                await proxy.update_runtime_state(config, build_port_route_snapshot(config, set()))
            finally:
                release.set()
                await pending
        self.assertEqual(stats.snapshot()["egress_traffic"], {})

    async def test_gateway_hot_switch_honors_explicit_overrides_for_new_traffic(self):
        port = free_port(count=2)
        first, second = await self.new_socks(), await self.new_socks()
        legacy = replace(
            self.use_socks(gateway_config(port, count=2), first, second),
            allocation_strategy="legacy_modulo", slot_overrides={port: "1", port + 1: "0"},
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        desired = root / "desired_config.json"
        atomic_write_json(desired, legacy)
        gateway = ProxyGateway(legacy.core_id, root)
        self.addAsyncCleanup(gateway.close)
        await gateway.start()

        await self.assert_udp_echo(port)
        self.assertEqual((first.associations, second.associations), (1, 0))

        explicit = replace(legacy, allocation_strategy="explicit_only", config_version="v2")
        atomic_write_json(desired, explicit)
        status = await send_gateway_control_request(root, "config.notify")
        self.assertEqual(status["active_config_version"], "v2")
        await self.assert_udp_echo(port)
        await self.assert_udp_echo(port + 1)
        self.assertEqual((first.associations, second.associations), (2, 1))

        atomic_write_json(desired, replace(explicit, slot_overrides={port: "0", port + 1: "0"}, config_version="v3"))
        status = await send_gateway_control_request(root, "config.notify")
        self.assertEqual(status["active_config_version"], "v3")
        self.assertEqual(status["port_routes"][str(port)]["active_egress_id"], "0")
        self.assertEqual(status["port_routes"][str(port + 1)], {
            "primary_slot_id": "0", "primary_egress_id": "0", "active_egress_id": "0",
            "active_egress_type": "socks5", "is_fallback": False, "unavailable_reason": None,
        })
        await self.assert_udp_echo(port)
        await self.assert_udp_echo(port + 1)
        self.assertEqual((first.associations, second.associations), (3, 1))

    async def test_direct_udp_and_tcp_filter_and_handshake_timeout(self):
        port = free_port()
        config = replace(gateway_config(port), proxy_defaults=ProxyDefaults(0.12, 5, 32))
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        config = replace(config, request_filter=RequestFilterConfig(
            ("blocked.test",), (ipaddress.ip_network("127.0.0.0/8"),),
        ))
        await proxy.update_runtime_state(config, build_port_route_snapshot(config, set()))
        for address in ("sub.blocked.test", None):
            reader, writer = await asyncio.open_connection(HOST, port)
            try:
                if address is not None:
                    encrypted = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
                    encrypted.write(encode_target_address(address, 443))
                    await encrypted.drain()
                self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
            finally:
                writer.close()
                await writer.wait_closed()
        self.send_udp(port)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.responses.received.get(), 0.15)
        proxy.stats.report(loop_lag_ms=0)
        counters = proxy.stats.snapshot()["counters"]
        self.assertEqual(counters["tcp.finished.blocked.egress_direct"], 1)
        self.assertEqual(counters["tcp.finished.handshake_timeout.egress_direct"], 1)
        self.assertEqual(counters["udp.failed.blocked.egress_direct"], 1)

    async def test_hot_disable_preserves_healthy_udp_session_and_continued_io(self):
        port = free_port(2)
        a, b = await self.new_socks(), await self.new_socks()
        config = self.use_socks(gateway_config(port, count=2), a, b)
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        await self.assert_udp_echo(port + 1)
        healthy = next(s for key, s in proxy._udp_sessions.items() if key[0] == port + 1)
        snapshot = build_port_route_snapshot(config, {"0"}, proxy.snapshot)
        await proxy.update_runtime_state(config, snapshot)
        self.assertEqual(list(proxy._udp_sessions.values()), [healthy])
        await self.assert_udp_echo(port + 1)
        self.assertIs(next(iter(proxy._udp_sessions.values())), healthy)
        self.assertEqual(b.associations, 1)
        await self.assert_udp_echo(port)
        self.assertEqual((a.associations, b.associations), (1, 2))

    async def test_control_tcp_eof_evicts_only_dead_udp_session_and_reassociates(self):
        port = free_port(2)
        a, b = await self.new_socks(), await self.new_socks()
        config = self.use_socks(gateway_config(port, count=2), a, b)
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        await self.assert_udp_echo(port + 1)
        previous = dict(proxy._udp_sessions)
        await a.drop_controls()
        await until(lambda: len(proxy._udp_sessions) == 1)
        self.assertIs(next(iter(proxy._udp_sessions.values())), next(s for k, s in previous.items() if k[0] == port + 1))
        self.assertEqual(proxy.stats.snapshot()["udp_sessions_active"], 1)
        self.assertEqual(proxy._udp_session_failures, {})
        await self.assert_udp_echo(port)
        self.assertEqual(a.associations, 2)
        self.assertEqual(proxy.stats.snapshot()["udp_sessions_active"], 2)

    async def test_inflight_limit_and_route_change_cancel_real_association(self):
        port = free_port()
        a, b = await self.new_socks(), await self.new_socks()
        a.association_gate.clear()
        config = self.use_socks(gateway_config(port), a, b)
        proxy = await self.new_proxy(config)
        proxy._udp_max_in_flight = 1
        self.send_udp(port)
        await until(lambda: a.associations == 1)
        self.send_udp(port)
        await until(lambda: proxy.stats._counters["udp.dropped.busy.egress_0"] == 1)
        await proxy.update_runtime_state(config, build_port_route_snapshot(config, {"0"}, proxy.snapshot))
        a.association_gate.set()
        await until(lambda: proxy._udp_in_flight == 0)
        self.assertEqual(proxy._udp_sessions, {})
        self.assertEqual(proxy._udp_session_creations, {})
        self.assertEqual(proxy._udp_session_failures, {})
        await self.assert_udp_echo(port)
        self.assertEqual(b.associations, 1)


class MonitorAndStatsTests(unittest.IsolatedAsyncioTestCase):
    def test_stats_snapshot_keeps_complete_period_and_live_gauges(self):
        stats = RuntimeStats()
        stats.tcp_started("a")
        stats.udp_session_opened("a")
        stats.report(loop_lag_ms=0)
        first = stats.snapshot()
        self.assertEqual(first["counters"]["tcp.started.egress_a"], 1)
        stats.tcp_finished("a", "ok")
        stats.udp_session_closed("a")
        self.assertEqual(stats.snapshot()["tcp_active"], 0)
        self.assertEqual(stats.snapshot()["udp_sessions_active"], 0)
        self.assertEqual(first["counters"], stats.snapshot()["counters"])
        first["counters"].clear()
        self.assertTrue(stats.snapshot()["counters"])
        stats.report(loop_lag_ms=0)
        self.assertEqual(stats.snapshot()["counters"]["tcp.finished.ok.egress_a"], 1)

    def test_traffic_bucket_cap_keeps_full_count_and_mean_and_expires(self):
        with patch("ss2socks5.runtime_stats.time.monotonic", return_value=1200) as clock:
            stats = RuntimeStats()
            for ms in [10] * 256 + [410] * 4:
                stats.record_tcp_connect("a", "ok", ms)
            for result in ("timeout", "error"):
                stats.record_tcp_connect("a", result)
            self.assertEqual(stats.snapshot()["egress_traffic"]["a"], {
                "window_seconds": 600, "tcp_connect_ok": 260, "tcp_connect_timeout": 1,
                "tcp_connect_error": 1, "tcp_connect_total": 262, "tcp_connect_fail_rate": 200 / 262,
                "tcp_connect_avg_ms": 4200 / 260, "tcp_connect_p50_ms": 10, "tcp_connect_p95_ms": 10,
            })
            clock.return_value = 1230
            for ms in (1, 2, 3, 4):
                stats.record_tcp_connect("a", "ok", ms)
            clock.return_value = 1800
            remaining = stats.snapshot()["egress_traffic"]["a"]
            self.assertEqual((remaining["tcp_connect_ok"], remaining["tcp_connect_avg_ms"]), (4, 2.5))
            self.assertIsNone(remaining["tcp_connect_p95_ms"])
            clock.return_value = 1830
            self.assertEqual(stats.snapshot()["egress_traffic"], {})
        off = RuntimeStats(enabled=False)
        off.tcp_started("a")
        off.udp_session_opened("a")
        off.observe("probe", 1)
        off.record_tcp_connect("a", "ok", 20)
        self.assertFalse(off._samples)
        self.assertFalse(off._counters)
        self.assertEqual(off.snapshot()["egress_traffic"], {})
        self.assertEqual((off.snapshot()["tcp_active"], off.snapshot()["udp_sessions_active"]), (1, 1))

    async def test_probe_segment_timing_and_independent_receiver_timeouts(self):
        slow_tcp = False
        request_tasks = set()

        async def receiver_tcp(reader, writer):
            task = asyncio.current_task()
            request_tasks.add(task)
            try:
                header = await reader.readuntil(b"\r\n\r\n")
                size = next(line.split(b":")[1] for line in header.splitlines() if line.startswith(b"Content-Length:"))
                payload = json.loads(await reader.readexactly(int(size)))
                body = json.dumps({
                    "kind": MONITOR_PROBE_RESPONSE_KIND, "nonce": payload["nonce"], "ok": True, "protocol": "tcp",
                }).encode()
                if slow_tcp:
                    await asyncio.sleep(0.19)
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                await close_writer(writer)
                request_tasks.discard(task)

        loop = asyncio.get_running_loop()
        tcp_server = await asyncio.start_server(receiver_tcp, HOST, 0)
        self.addCleanup(tcp_server.close)
        port = tcp_server.sockets[0].getsockname()[1]
        receiver = ReceiverEndpointConfig("r", "Fixture", HOST, ddns_api_port_lan=port, token="test-probe-token")
        udp_transport, udp = await loop.create_datagram_endpoint(
            lambda: MonitorUDPProbeProtocol(receiver), local_addr=(HOST, port),
        )
        self.addCleanup(udp_transport.close)
        socks = await FakeSocks().start()
        self.addAsyncCleanup(socks.close)
        async def drain_requests():
            await asyncio.gather(*request_tasks, return_exceptions=True)

        self.addAsyncCleanup(drain_requests)
        socks.auth_delay = 0.19
        upstream = UpstreamSocks5Config("a", "A", HOST, socks.port, receiver_id=receiver.id)
        config = replace(gateway_config(14000), receivers={"r": receiver},
                         monitor=MonitorConfig(enabled=True, timeout_seconds=0.33, target_host=HOST, target_port=port))

        started = loop.time()
        connected = await probe_upstream(config, upstream)
        self.assertTrue(connected.ok, connected.error)
        self.assertEqual(connected.tcp_rtt_ms, connected.latency_ms)
        self.assertGreater((loop.time() - started) * 1000 - connected.tcp_rtt_ms, 140)

        config = replace(config, monitor=replace(config.monitor, probe_mode="receiver_tcp_udp"))
        with patch.object(udp, "datagram_received"):
            partial = await probe_upstream(config, upstream)
        self.assertEqual((partial.ok, partial.tcp_ok, partial.udp_ok), (False, True, False))
        self.assertEqual(partial.error_stage, "udp_timeout")
        self.assertLess(partial.tcp_rtt_ms, 140)
        self.assertEqual(partial.latency_ms, partial.tcp_rtt_ms)

        slow_tcp = True  # Each sleep fits individually; authentication plus the response does not.
        partial = await probe_upstream(config, upstream)
        self.assertEqual((partial.ok, partial.tcp_ok, partial.udp_ok), (False, False, True))
        self.assertEqual(partial.error_stage, "timeout")
        self.assertIsNone(partial.tcp_rtt_ms)
        self.assertEqual(partial.latency_ms, partial.udp_rtt_ms)

    async def test_probe_writer_close_is_bounded(self):
        writer = AsyncMock()
        writer.close = Mock()
        closed = asyncio.Event()
        writer.wait_closed.side_effect = closed.wait
        await asyncio.wait_for(close_writer(writer), 1.5)
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    def test_tcp_health_debounces_and_stays_unhealthy_through_alternating_samples(self):
        store = SQLiteHealthStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3")
        upstream = UpstreamSocks5Config("a", "A", HOST, 1080)
        config = replace(
            gateway_config(14000), direct_egresses={}, socks5_egresses={"a": upstream},
            slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
            monitor=MonitorConfig(enabled=True, interval_seconds=30, timeout_seconds=5),
        )
        now = time.time()
        with patch("ss2socks5.monitor.time.time", return_value=now) as clock:
            _, [row] = store.summary(config)
            self.assertEqual((row["health_state"], row["health_reason"], row["consecutive_failures"]),
                             ("unknown", "no_samples", 0))
            states = [
                (False, "healthy"), (False, "degraded"), (False, "unhealthy"),
                *[(True, "unhealthy"), (False, "unhealthy")] * 80,
                (True, "unhealthy"), (True, "healthy"),
            ]
            for ok, expected in states:
                latency = 30 if ok else None
                _, [row] = store.add_batch(config.core_id, [
                    ("a", f"{HOST}:1080", ProbeSample(
                        now, ok, latency, probe_profile=TCP_PROFILE, tcp_ok=ok, tcp_rtt_ms=latency,
                    )),
                ], config=config)
                self.assertEqual(row["health_state"], expected)
                self.assertFalse(row["disabled"])
                if expected == "unhealthy":
                    if ok:
                        self.assertEqual((row["health_reason"], row["consecutive_failures"]),
                                         ("recovering_from_failures", 0))
                    else:
                        self.assertEqual(row["health_reason"], "consecutive_tcp_failures")
            self.assertEqual(row["consecutive_failures"], 0)
            clock.return_value = now + 96
            _, [row] = store.summary(config)
            self.assertEqual((row["health_state"], row["health_reason"], row["sample_stale"]),
                             ("unknown", "sample_stale", True))

    def test_tcp_hysteresis_finds_legacy_recovery_across_page_boundary(self):
        store = SQLiteHealthStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3")
        base = gateway_config(14000)
        config = replace(
            base, slots=(replace(base.slots[0], monitor_enabled=True),), monitor=MonitorConfig(enabled=True),
        )
        now = time.time()
        profile = "v1:direct_tcp:0.0.0.0:1.1.1.1:443"
        fail = ProbeSample(now, False, probe_profile=profile, udp_ok=False)
        ok = replace(fail, ok=True)
        # The newer success of the recovery pair is the 64th most recent sample.
        recent = [ok, *[fail, ok] * 31, fail]
        for history in ([], [fail] * 3 + [ok]):
            _, [row] = store.add_batch(config.core_id, [
                ("direct", "direct:0.0.0.0", sample) for sample in history + recent
            ], config=config)
            self.assertEqual((row["health_state"], row["health_reason"], row["consecutive_failures"]),
                             ("healthy", None, 1))

    def test_direct_tcp_failures_never_auto_disable_the_route(self):
        store = SQLiteHealthStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3")
        base = gateway_config(14000)
        config = replace(
            base, slots=(replace(base.slots[0], monitor_enabled=True),),
            monitor=MonitorConfig(enabled=True, auto_disable_enabled=True, auto_disable_min_samples=1),
        )
        sample = ProbeSample(time.time(), False, probe_profile="v1:direct_tcp:0.0.0.0:1.1.1.1:443", tcp_ok=False)
        disabled, [row] = store.add_batch(config.core_id, [("direct", "direct:0.0.0.0", sample)] * 3, config=config)
        self.assertEqual(row["health_state"], "unhealthy")
        self.assertFalse(row["auto_disabled"])
        self.assertFalse(disabled)

    def test_windows_split_protocols_and_udp_degraded_never_disables(self):
        store = SQLiteHealthStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3")
        upstream = UpstreamSocks5Config("a", "A", HOST, 1080, receiver_id="r")
        receiver = ReceiverEndpointConfig("r", "R", HOST, ddns_api_port_lan=8080, token="{{SECRET_d0sl5hxn}}")
        config = replace(
            gateway_config(14000), direct_egresses={}, socks5_egresses={"a": upstream}, receivers={"r": receiver},
            slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
            monitor=MonitorConfig(enabled=True, probe_mode="receiver_tcp_udp", auto_disable_enabled=True,
                                  auto_disable_min_samples=1, auto_disable_health_threshold=100),
        )
        now = time.time()
        profile = "v1:receiver_tcp_udp:127.0.0.1:8080:/monitor-probe"
        ok_samples = [
            ProbeSample(now, True, ms, probe_profile=profile, tcp_ok=True, tcp_rtt_ms=ms, udp_ok=True, udp_rtt_ms=5)
            for ms in (10, 20, 30, 40, 50)
        ]
        only_udp = ProbeSample(now, False, 999, probe_profile=profile, tcp_ok=False, udp_ok=True, udp_rtt_ms=999)
        only_tcp = ProbeSample(now, False, 25, probe_profile=profile, tcp_ok=True, tcp_rtt_ms=25, udp_ok=False)
        _, [row] = store.add_batch(config.core_id, [
            ("a", f"{HOST}:1080", sample) for sample in [only_udp, *ok_samples[:4]]
        ], config=config)
        self.assertEqual(row["windows"]["10m"]["avg_latency_ms"], 25)
        self.assertEqual(row["windows"]["10m"]["p50_latency_ms"], 25)
        self.assertIsNone(row["windows"]["1h"]["p95_latency_ms"])
        disabled, [row] = store.add_batch(config.core_id, [
            ("a", f"{HOST}:1080", sample) for sample in [ok_samples[-1], only_tcp, only_tcp]
        ], config=config)
        self.assertEqual(disabled, set())
        self.assertEqual((row["health_state"], row["health_reason"]), ("degraded", "udp_probe_failing"))
        self.assertEqual(row["windows"]["10m"], {
            "samples": 8, "ok_samples": 5, "health_rate": 62.5, "failure_rate": 37.5,
            "avg_latency_ms": 200 / 7, "p50_latency_ms": 25, "p95_latency_ms": None,
            "tcp_health_rate": 87.5, "udp_health_rate": 75, "udp_avg_latency_ms": 1024 / 6,
        })
        self.assertEqual(row["windows"]["1h"]["p95_latency_ms"], 50)
        self.assertIsNone(row["windows"]["24h"]["p50_latency_ms"])
        tcp_only = replace(config, monitor=replace(config.monitor, probe_mode="receiver_tcp"))
        _, [after] = store.summary(tcp_only)
        self.assertEqual(after["health_reason"], "no_samples")
        self.assertIsNone(after["last_probe_at"])

        both_fail = ProbeSample(now, False, probe_profile=profile, tcp_ok=False, udp_ok=False)
        for expected in (("degraded", "udp_probe_failing", 1), ("degraded", "consecutive_tcp_failures", 2)):
            _, [row] = store.add_batch(config.core_id, [("a", f"{HOST}:1080", both_fail)], config=config)
            self.assertEqual((row["health_state"], row["health_reason"], row["consecutive_failures"]), expected)
        _, [row] = store.add_batch(config.core_id, [
            ("a", f"{HOST}:1080", sample) for sample in [replace(only_tcp, udp_ok=None), only_tcp]
        ], config=config)
        self.assertEqual((row["health_state"], row["health_reason"], row["consecutive_failures"]),
                         ("healthy", None, 0))

    def test_legacy_sqlite_migration_is_idempotent_and_does_not_guess_profiles(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3"
        now = time.time()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE probe_samples (
                    id INTEGER PRIMARY KEY, timestamp REAL NOT NULL,
                    core_id TEXT NOT NULL, egress_id TEXT NOT NULL, endpoint_fingerprint TEXT NOT NULL,
                    ok INTEGER NOT NULL, latency_ms REAL, error TEXT
                )
            """)
            db.execute("INSERT INTO probe_samples VALUES (1, ?, 'test-core', 'a', ?, 1, 80, NULL)",
                       (now, f"{HOST}:1080"))
        upstream = UpstreamSocks5Config("a", "A", HOST, 1080)
        config = replace(
            gateway_config(14000), direct_egresses={}, socks5_egresses={"a": upstream},
            slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
            monitor=MonitorConfig(enabled=True),
        )
        for _ in range(2):
            _, [row] = SQLiteHealthStore(path).summary(config)
            self.assertEqual(row["health_reason"], "no_samples")
            self.assertEqual(row["windows"]["10m"]["samples"], 0)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT latency_ms, probe_profile, tcp_ok FROM probe_samples").fetchall(),
                             [(80, None, None)])

    async def test_incomplete_receiver_config_is_not_sampled_or_accepted(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3"
        monitor = ProxyMonitorService(path, AsyncMock())
        self.addAsyncCleanup(monitor.stop)
        base = gateway_config(14000)
        receiver = ReceiverEndpointConfig("r", "R", HOST)
        config = replace(
            base, receivers={"r": receiver},
            slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True), replace(base.slots[0], monitor_enabled=True)),
            monitor=MonitorConfig(enabled=True, probe_mode="receiver_tcp", auto_disable_enabled=True),
        )
        for receiver_id, token, missing in ((None, "", "receiver_id"), ("r", "", "token"), ("r", "fake", "port")):
            await monitor.configure(replace(
                config, receivers={"r": replace(receiver, token=token)},
                socks5_egresses={"a": UpstreamSocks5Config("a", "A", HOST, 1080, receiver_id=receiver_id)},
            ))
            direct, socks = monitor.egresses
            self.assertEqual(direct["health_state"], "unmonitored")
            self.assertEqual((socks["health_state"], socks["health_reason"], socks["last_error_stage"]),
                             ("unknown", "probe_config_incomplete", "config_missing"))
            self.assertIn(missing, socks["last_error"])
            self.assertEqual(monitor.trigger_probe_now(), {
                "accepted": False, "probe_round": None, "reason": "no_monitored_egresses",
            })
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM probe_samples").fetchone(), (0,))

    async def test_batch_transaction_disable_origins_and_fingerprint_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteHealthStore(Path(tmp) / "monitor.sqlite3")
            egress = UpstreamSocks5Config("a", "A", HOST, 1080)
            config = replace(gateway_config(14000), slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
                             socks5_egresses={"a": egress}, direct_egresses={},
                             monitor=MonitorConfig(enabled=True, auto_disable_enabled=True, auto_disable_min_samples=2))
            now = time.time()
            fp = f"{HOST}:1080"
            fail = ProbeSample(now, False, error="offline", probe_profile=TCP_PROFILE, tcp_ok=False)
            success = ProbeSample(now, True, 10, probe_profile=TCP_PROFILE, tcp_ok=True, tcp_rtt_ms=10)
            samples = [("a", fp, fail)] * 3 + [("a", fp, success)]
            with self.assertRaises(sqlite3.IntegrityError):
                store.add_batch(config.core_id, samples + [("a", None, samples[0][2])], config=config)
            self.assertEqual(store.summary(config)[1][0]["windows"]["10m"]["samples"], 0)
            with patch.object(store, "prune", wraps=store.prune) as prune:
                disabled, rows = await asyncio.to_thread(store.add_batch, config.core_id, samples, config=config)
                self.assertEqual(prune.call_count, 1)
            self.assertEqual(disabled, {"a"})
            self.assertEqual(rows[0]["windows"]["10m"], {
                "samples": 4, "ok_samples": 1, "health_rate": 25, "failure_rate": 75, "avg_latency_ms": 10,
                "p50_latency_ms": 10, "p95_latency_ms": None, "tcp_health_rate": 25,
                "udp_health_rate": None, "udp_avg_latency_ms": None,
            })
            changed = replace(config, socks5_egresses={"a": replace(egress, port=1081)})
            disabled, rows = store.summary(changed)
            self.assertEqual(disabled, set())
            self.assertEqual(rows[0]["windows"]["10m"]["samples"], 0)
            self.assertIsNone(rows[0]["last_probe_at"])
            await asyncio.gather(*(
                asyncio.to_thread(store.set_manual_disable, config.core_id, f"test-{i}", None, "operator")
                for i in range(8)
            ))
            store.set_manual_disable(config.core_id, "a", None, "operator")
            forced_off = replace(config, monitor=replace(config.monitor, auto_disable_enabled=False))
            self.assertEqual(store.effective_disabled_egress_ids(forced_off), {"a"})
            self.assertEqual(store.effective_disabled_egress_ids(changed), {"a"})
            store.release_disable(config.core_id, "a", "manual", "manual only")
            self.assertEqual(store.effective_disabled_egress_ids(config), {"a"})
            self.assertEqual(store.effective_disabled_egress_ids(forced_off), set())
            store.set_manual_disable(config.core_id, "a", None, "keep manual")
            store.release_disable(config.core_id, "a", "auto", "auto only")
            _, rows = store.summary(config)
            self.assertFalse(rows[0]["auto_disabled"])
            self.assertTrue(rows[0]["manual_disabled"])
            store.release_disable(config.core_id, "a", "all", "release")
            self.assertEqual(store.effective_disabled_egress_ids(config), set())

    async def test_sqlite_failure_keeps_last_effective_disable_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            async def state_change():
                pass
            monitor = ProxyMonitorService(Path(tmp) / "monitor.sqlite3", state_change)
            config = replace(gateway_config(14000), enabled=False)
            await monitor.configure(config)
            await monitor.set_manual_disable("direct", None, "operator")
            with patch.object(monitor.store, "summary", side_effect=sqlite3.OperationalError("busy")):
                await monitor.configure(config)
                self.assertEqual(monitor.disabled_egress_ids, {"direct"})
                self.assertIn("busy", monitor.error)
            await monitor.configure(config)
            self.assertIsNone(monitor.error)

    async def test_auto_recovery_requires_current_endpoint_samples_and_manual_expiry_is_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteHealthStore(Path(tmp) / "monitor.sqlite3")
            upstream = UpstreamSocks5Config("a", "A", HOST, 1080)
            config = replace(gateway_config(14000), slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
                             socks5_egresses={"a": upstream}, direct_egresses={},
                             monitor=MonitorConfig(enabled=True, auto_disable_enabled=True, auto_disable_min_samples=1,
                                                   auto_disable_duration_seconds=2, auto_disable_recovery_min_samples=2))
            t = time.time()
            fingerprint = f"{HOST}:1080"
            with patch("ss2socks5.monitor.time.time", return_value=t):
                failures = ProbeSample(t - 0.01, False, probe_profile=TCP_PROFILE, tcp_ok=False)
                store.add_batch(config.core_id, [("a", fingerprint, failures)] * 3, config=config)
                store.set_manual_disable(config.core_id, "a", 6, "operator")
            with patch("ss2socks5.monitor.time.time", return_value=t + 3):
                good = ProbeSample(t + 3, True, 1, probe_profile=TCP_PROFILE, tcp_ok=True, tcp_rtt_ms=1)
                wrong_endpoint = [("a", f"{HOST}:1081", good)] * 2
                _, rows = store.add_batch(config.core_id, wrong_endpoint, config=config)
                self.assertTrue(rows[0]["auto_disabled"])
                self.assertTrue(rows[0]["manual_disabled"])
                changed = replace(config, monitor=replace(config.monitor, target_port=80))
                disabled, changed_rows = store.add_batch(config.core_id, [("a", fingerprint, good)] * 2, config=changed)
                self.assertEqual(disabled, {"a"})
                self.assertEqual(changed_rows[0]["windows"]["10m"]["samples"], 0)
                new_good = replace(good, probe_profile="v1:tcp_connect:1.1.1.1:80")
                _, rows = store.add_batch(config.core_id, [("a", fingerprint, new_good)] * 2, config=changed)
                self.assertFalse(rows[0]["auto_disabled"])
                self.assertTrue(rows[0]["manual_disabled"])
                self.assertEqual(store.effective_disabled_egress_ids(replace(config, core_id="other-core")), set())
            with patch("ss2socks5.monitor.time.time", return_value=t + 6):
                self.assertEqual(store.effective_disabled_egress_ids(config), set())


class GatewayLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.desired = self.path / "desired_config.json"
        self.active = self.path / "active_config.json"

    async def request(self, action, payload=None):
        return await send_gateway_control_request(self.path, action, payload)

    async def new_gateway(self):
        gateway = ProxyGateway("test-core", self.path)
        self.addAsyncCleanup(gateway.close)
        await gateway.start()
        return gateway

    async def test_no_config_ipc_auth_then_enable_manual_disable_and_stop(self):
        await self.new_gateway()
        status = await self.request("status.get")
        self.assertEqual(status["state"], "disabled")
        self.assertEqual(status["port_routes"], {})
        self.assertIsNone(status["active_config_version"])
        control = json.loads((self.path / "control.json").read_bytes())
        reader, writer = await asyncio.open_connection(HOST, control["port"])
        writer.write(b'{"token":"invalid","action":"status.get"}\n')
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b"")
        writer.close()
        await writer.wait_closed()

        config = gateway_config(free_port())
        atomic_write_json(self.desired, config, last_good=True)
        response = await self.request("config.notify")
        self.assertTrue(response["ok"])
        self.assertEqual(response["state"], "running")
        self.assertEqual(response["active_config_version"], "v1")
        self.assertEqual(response["routing_summary"]["available_ports"], 1)
        port = str(config.shadowsocks.listen_port_start)
        route = response["port_routes"][port]
        self.assertEqual(route, {
            "primary_slot_id": config.slots[0].slot_id, "primary_egress_id": "direct",
            "active_egress_id": "direct", "active_egress_type": "direct",
            "is_fallback": False, "unavailable_reason": None,
        })
        self.assertTrue((await self.request("op.set_egress_disable", {"egress_id": "direct", "reason": "operator"}))["accepted"])
        status = await self.request("status.get")
        self.assertEqual(status["routing_summary"]["unavailable_ports"], 1)
        self.assertEqual(status["port_routes"][port], {
            **route, "active_egress_id": None, "active_egress_type": None,
            "unavailable_reason": "no_available_egress",
        })
        self.assertTrue(status["egresses"][0]["manual_disabled"])
        await self.request("op.release_egress_disable", {"egress_id": "direct", "target": "manual", "reason": "done"})
        self.assertEqual((await self.request("status.get"))["routing_summary"]["available_ports"], 1)
        atomic_write_json(self.desired, replace(config, enabled=False, config_version="v2"))
        response = await self.request("config.notify")
        self.assertEqual(response["state"], "disabled")
        self.assertFalse(load_gateway_config(self.active).enabled)
        with self.assertRaises(OSError):
            await asyncio.open_connection(HOST, config.shadowsocks.listen_port_start)

    async def test_cold_config_survives_unmarked_restart_with_hot_fields_merged(self):
        port = free_port()
        config = gateway_config(port)
        atomic_write_json(self.desired, config)
        original = await self.new_gateway()
        new = replace(
            config, config_version="v2", shadowsocks=replace(config.shadowsocks, password="changed"),
            proxy_defaults=replace(config.proxy_defaults, idle_timeout_seconds=8),
        )
        atomic_write_json(self.desired, new)
        status = await self.request("config.notify")
        self.assertEqual(status["restart_required_fields"], ["shadowsocks.password"])
        self.assertEqual(status["active_config_version"], "v1")
        await original.close()
        restored = await self.new_gateway()
        status = await self.request("status.get")
        self.assertTrue(status["restart_required"])
        self.assertEqual(status["desired_config_version"], "v2")
        self.assertEqual(status["active_config_version"], "v1")
        self.assertEqual(restored.server.config.shadowsocks.password, PASSWORD)
        self.assertEqual(restored.server.config.proxy_defaults.idle_timeout_seconds, 8)

    async def test_marked_cold_udp_bind_failure_rolls_back_and_releases_partial_tcp(self):
        port = free_port()
        config = gateway_config(port)
        atomic_write_json(self.active, config, last_good=True)
        new_port = free_port(2)
        with socket.socket(type=socket.SOCK_DGRAM) as conflict:
            conflict.bind((HOST, new_port + 1))
            new = replace(gateway_config(new_port, count=2), config_version="v2")
            atomic_write_json(self.desired, new)
            marker = self.path / "apply_desired_restart.json"
            atomic_write_json(marker, {"target_config_version": "v2", "requested_at": time.time()})
            await self.new_gateway()
            status = await self.request("status.get")
            self.assertEqual(status["state"], "running")
            self.assertEqual(status["active_config_version"], "v1")
            self.assertTrue(status["restart_required"])
            self.assertIn("v2", status["last_apply_error"])
            self.assertFalse(marker.exists())
            self.assertEqual(load_gateway_config(self.active), config)
            for released in (new_port, new_port + 1):
                with self.assertRaises(OSError):
                    await asyncio.open_connection(HOST, released)
            reader, writer = await asyncio.open_connection(HOST, port)
            writer.close()
            await writer.wait_closed()

    async def test_first_bind_failure_leaves_control_available_for_repair(self):
        port = free_port()
        config = gateway_config(port)
        atomic_write_json(self.desired, config)
        with socket.socket(type=socket.SOCK_DGRAM) as conflict:
            conflict.bind((HOST, port))
            await self.new_gateway()
            self.assertEqual((await self.request("status.get"))["state"], "error")
            self.assertFalse(self.active.exists())
        result = await self.request("config.notify")
        self.assertEqual(result["state"], "running")
        self.assertEqual(load_gateway_config(self.active), config)

    async def test_restart_validates_generation_and_version_and_process_exits_75(self):
        control = self.path / "control.json"
        marker = self.path / "apply_desired_restart.json"
        config = gateway_config(free_port())
        atomic_write_json(self.desired, config)
        argv = (sys.executable, "run_proxy_gateway.py", "--core-id", config.core_id, "--data-dir", str(self.path))
        process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await until(control.exists)
            status = await self.request("status.get")
            new = replace(config, config_version="v2", shadowsocks=replace(config.shadowsocks, password="changed"))
            atomic_write_json(self.desired, new)
            for payload, field in (
                ({}, "expected_instance_id"),
                ({"target_config_version": "v2"}, "expected_instance_id"),
                ({"expected_instance_id": status["instance_id"]}, "target_config_version"),
                ({"expected_instance_id": "", "target_config_version": "v2"}, "expected_instance_id"),
                ({"expected_instance_id": status["instance_id"], "target_config_version": 2}, "target_config_version"),
                ({"expected_instance_id": "other", "target_config_version": "v2"}, "expected_instance_id"),
                ({"expected_instance_id": status["instance_id"], "target_config_version": "old"}, "target_config_version"),
            ):
                with self.subTest(payload=payload):
                    rejected = await self.request("gateway.restart", payload)
                    self.assertFalse(rejected["ok"])
                    self.assertIn(field, rejected["error"])
                    self.assertFalse(marker.exists())
            accepted = await self.request("gateway.restart", {
                "expected_instance_id": status["instance_id"], "target_config_version": "v2",
            })
            self.assertTrue(accepted["accepted"])
            _, stderr = await asyncio.wait_for(process.communicate(), 5)
            self.assertEqual(process.returncode, RESTART_EXIT_CODE, stderr.decode(errors="replace"))
            self.assertFalse(control.exists())
            self.assertEqual(json.loads(marker.read_bytes())["target_config_version"], "v2")
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()
        await self.new_gateway()
        self.assertFalse(marker.exists())
        self.assertEqual((await self.request("status.get"))["active_config_version"], "v2")

    async def test_corrupt_primary_is_preserved_and_semantically_validated_before_recovery(self):
        config = gateway_config(free_port())
        atomic_write_json(self.desired, config, last_good=True)
        broken = json.loads(self.desired.read_bytes())
        broken["shadowsocks"]["method"] = "unknown"
        atomic_write_json(self.desired, broken)
        bad_bytes = self.desired.read_bytes()
        self.assertEqual(load_gateway_config(self.desired), config)
        self.assertEqual((self.path / "desired_config.json.corrupt").read_bytes(), bad_bytes)
        self.assertEqual(parse_gateway_config(json.loads(self.desired.read_bytes())), config)

    async def test_fresh_process_import_has_no_application_or_cv_dependencies(self):
        code = (
            "import sys, ss2socks5, ss2socks5.gateway; "
            "assert not {name.split('.')[0] for name in sys.modules} "
            "& {'ldplayer2_core', 'backend', 'cv2', 'numpy'}"
        )
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, stderr=asyncio.subprocess.PIPE)
        _, stderr = await asyncio.wait_for(process.communicate(), 5)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))

    async def test_shutdown_signal_reaches_running_event_loop(self):
        name = "SIGBREAK" if sys.platform == "win32" else "SIGTERM"
        code = """
import asyncio, signal, sys
from ss2socks5.shutdown import StopSignalHandlers

async def main():
    stop = asyncio.Event()
    handlers = StopSignalHandlers(stop)
    handlers.install()
    try:
        signal.raise_signal(getattr(signal, sys.argv[1]))
        await asyncio.wait_for(stop.wait(), 2)
    finally:
        handlers.close()

asyncio.run(main())
"""
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, name, stderr=asyncio.subprocess.PIPE)
        _, stderr = await asyncio.wait_for(process.communicate(), 5)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))
