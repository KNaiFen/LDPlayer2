import asyncio
from contextlib import closing
from dataclasses import replace
import ipaddress
import json
import logging
import os
from pathlib import Path
import random
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from run_proxy_gateway import setup_async_logging
from ss2socks5.config import (
    DirectEgressConfig, GatewayRuntimeConfig, MonitorConfig, ProxyDefaults,
    ReceiverEndpointConfig, RequestFilterConfig, ShadowsocksConfig, SlotBindingConfig, UpstreamSocks5Config,
    atomic_write_json, endpoint_fingerprint, load_gateway_config, parse_gateway_config,
)
from ss2socks5.ddns_receiver import MONITOR_PROBE_RESPONSE_KIND, MonitorUDPProbeProtocol
from ss2socks5.dns_resolver import AsyncDNSResolver
from ss2socks5.gateway import ProxyGateway, RESTART_EXIT_CODE, send_gateway_control_request
from ss2socks5.monitor import (
    ProbeSample, ProbeTarget, ProxyMonitorService, SQLiteHealthStore, _probe_udp, close_writer, probe_upstream,
    read_http_response_body,
)
from ss2socks5.routing import build_port_route_snapshot
from ss2socks5.runtime_stats import RuntimeStats, summarize_tcp_traffic
from ss2socks5.server import (
    RateLimitedLogger, SS2Socks5Server, _PipeState, _RelayActivity, blocked_target_reason, pipe, relay, wait_closed,
)
from ss2socks5.shadowsocks import (
    MAX_CHUNK_SIZE, SUPPORTED_METHODS, ShadowsocksAEAD, ShadowsocksStreamReader, ShadowsocksStreamWriter,
    decrypt_udp_packet, derive_shadowsocks_key, encode_target_address, encrypt_udp_packet, parse_target_from_bytes,
)
from ss2socks5.socks5_client import Socks5UpstreamError, udp_associate_via_socks5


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


def loopback_dns(host, port, family, socktype):
    protocol = socket.IPPROTO_TCP if socktype == socket.SOCK_STREAM else socket.IPPROTO_UDP
    return [(socket.AF_INET, socktype, protocol, "", (HOST, port))]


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
        self.connects = 0
        self.auth_delay = 0.0
        self.relay_reply_host = None
        self.relay_reply_port = None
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
                host, port = relay.get_extra_info("sockname")
                address = encode_target_address(
                    self.relay_reply_host or host, port if self.relay_reply_port is None else self.relay_reply_port,
                )
            else:
                assert command == 1
                host, port, _ = parse_target_from_bytes(b"\x01" + address)
                assert host == HOST
                remote, upstream = await asyncio.open_connection(host, port)
                self.connects += 1
            writer.write(b"\x05\0\0" + (address if command == 3 else b"\x01" + address))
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


class ShadowsocksFrameTests(unittest.IsolatedAsyncioTestCase):
    async def test_combined_writes_keep_wire_bytes_and_read_remainders_for_all_ciphers(self):
        for method in sorted(SUPPORTED_METHODS):
            with self.subTest(method=method):
                key = derive_shadowsocks_key(method, PASSWORD)
                salt = bytes(range(key.spec.salt_size))
                frames = (b"a" * MAX_CHUNK_SIZE, b"b" * MAX_CHUNK_SIZE, b"end")
                raw_writer = Mock()
                writer = ShadowsocksStreamWriter(raw_writer, key)
                writer.write(b"")
                raw_writer.write.assert_not_called()
                with patch("ss2socks5.shadowsocks.os.urandom", return_value=salt) as urandom:
                    writer.write(b"".join(frames))
                    writer.write(b"!")
                urandom.assert_called_once_with(key.spec.salt_size)

                legacy = ShadowsocksAEAD(method, PASSWORD, salt)
                first = salt + b"".join(
                    legacy.encrypt(len(frame).to_bytes(2, "big")) + legacy.encrypt(frame) for frame in frames
                )
                second = legacy.encrypt(b"\0\1") + legacy.encrypt(b"!")
                self.assertEqual([call.args[0] for call in raw_writer.write.call_args_list], [first, second])

                raw_reader = asyncio.StreamReader()
                raw_reader.feed_data(first + second)
                raw_reader.feed_eof()
                reader = ShadowsocksStreamReader(raw_reader, method, PASSWORD)
                self.assertEqual(await reader.read(MAX_CHUNK_SIZE), frames[0])
                self.assertEqual(await reader.read(1), b"b")
                self.assertEqual(await reader.readexactly(MAX_CHUNK_SIZE), frames[1][1:] + b"e")
                self.assertEqual(await reader.read(32), b"nd")
                self.assertEqual(await reader.read(1), b"!")
                self.assertEqual(await reader.read(1), b"")

    async def test_reader_returns_full_decrypted_chunk_without_copying(self):
        reader = ShadowsocksStreamReader(asyncio.StreamReader(), METHOD, PASSWORD)
        chunk = bytes(range(64))
        with patch.object(reader, "_read_chunk", return_value=chunk):
            self.assertIs(await reader.read(len(chunk)), chunk)


class RequestFilterTests(unittest.TestCase):
    def test_empty_bypass_and_domain_label_boundaries(self):
        with patch("ss2socks5.server.ipaddress.ip_address") as parse_ip:
            self.assertIsNone(blocked_target_reason(RequestFilterConfig(), "blocked.test"))
        parse_ip.assert_not_called()
        request_filter = RequestFilterConfig(blocked_domains=("blocked.test", "xn--bcher-kva.test"))
        self.assertEqual(blocked_target_reason(request_filter, " X.Blocked.TEST. "), "domain:blocked.test")
        self.assertEqual(blocked_target_reason(request_filter, "bücher.test"), "domain:xn--bcher-kva.test")
        self.assertIsNone(blocked_target_reason(request_filter, "notblocked.test"))
        self.assertIsNone(blocked_target_reason(request_filter, "blocked.test.other"))

    def test_mapped_address_rules_and_persisted_filter_fields(self):
        ipv4 = ipaddress.ip_network("127.0.0.0/8")
        ipv6 = ipaddress.ip_network("::ffff:0:0/96")
        request_filter = RequestFilterConfig(("blocked.test",), (ipv4,))
        self.assertEqual(blocked_target_reason(request_filter, "::ffff:127.0.0.1"), "ip_cidr:127.0.0.0/8")
        self.assertIsNone(blocked_target_reason(request_filter, "::ffff:192.0.2.1"))
        request_filter = replace(request_filter, blocked_ip_cidrs=(ipv4, ipv6))
        self.assertEqual(blocked_target_reason(request_filter, "::ffff:127.0.0.1"), f"ip_cidr:{ipv6}")
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "active_config.json"
        atomic_write_json(path, replace(gateway_config(14000), request_filter=request_filter))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["request_filter"], {
            "blocked_domains": ["blocked.test"], "blocked_ip_cidrs": [str(ipv4), str(ipv6)],
        })


class TcpLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_pipe_yields_for_bursts_and_resets_budget_after_io_suspension(self):
        loop = asyncio.get_running_loop()
        next_turn = asyncio.sleep
        for frames, options, suspend_in, first_turn_frames in (
            (1024, {}, None, 32),
            (8, {"yield_bytes": 128}, None, 2),
            (3, {}, None, 3),
            (70, {}, "read", 0),
            (70, {}, "drain", 0),
        ):
            with self.subTest(frames=frames, options=options, suspend_in=suspend_in):
                remaining = iter([b"x" * 64] * frames)
                state = _PipeState()
                reader, writer = Mock(), Mock()

                async def read(_):
                    if suspend_in == "read":
                        await next_turn(0)
                    return next(remaining, b"")

                async def drain():
                    if suspend_in == "drain":
                        await next_turn(0)

                reader.read, writer.drain = read, drain
                progressed = []
                loop.call_soon(lambda: progressed.append(state.bytes_copied // 64))
                with patch("ss2socks5.server.asyncio.sleep", wraps=next_turn) as fair_yield:
                    self.assertEqual(await pipe(reader, writer, _RelayActivity(loop.time()), 10, state, **options), "eof")
                await next_turn(0)
                self.assertEqual(state.bytes_copied, 64 * frames)
                self.assertEqual(progressed, [first_turn_frames])
                if suspend_in is None and frames > first_turn_frames:
                    self.assertEqual(fair_yield.await_count, frames // first_turn_frames)
                else:
                    fair_yield.assert_not_awaited()

    async def start_target(self):
        accepted = asyncio.Queue()

        def accept(reader, writer):
            self.addAsyncCleanup(wait_closed, writer)
            accepted.put_nowait((reader, writer))

        listener = await asyncio.start_server(accept, HOST, 0)
        self.addAsyncCleanup(listener.wait_closed)
        self.addCleanup(listener.close)
        return listener.sockets[0].getsockname()[1], accepted

    async def start_proxy(self, config, *, idle=2):
        proxy = SS2Socks5Server(replace(config, proxy_defaults=ProxyDefaults(3, idle, 32)))
        self.addAsyncCleanup(proxy.close)
        await proxy.start()
        return proxy

    async def open_client(self, port):
        reader, writer = await asyncio.open_connection(HOST, port)
        self.addAsyncCleanup(wait_closed, writer)
        return reader, writer

    async def open_tunnel(self, port, target):
        reader, writer = await self.open_client(port)
        ss_writer = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
        ss_writer.write(encode_target_address(HOST, target))
        await ss_writer.drain()
        return ShadowsocksStreamReader(reader, METHOD, PASSWORD), writer, ss_writer

    async def assert_finished(self, proxy, result, counters=None):
        await until(lambda: not proxy._tcp_tasks, timeout=2)
        if counters is None:
            proxy.stats.report(loop_lag_ms=0)
        stats = proxy.stats.snapshot()
        if counters is None:
            counters = stats["counters"]
        self.assertEqual(stats["tcp_active"], 0)
        self.assertEqual(counters[f"tcp.finished.{result}.egress_direct"], 1)
        self.assertEqual((proxy._tcp_active_by_port, proxy._tcp_connecting, proxy._tcp_connecting_by_port), ({}, 0, {}))
        self.assertFalse(any(task.get_coro().__qualname__ in {"pipe", "_watch_tcp_idle"} for task in asyncio.all_tasks()))
        return counters

    async def test_half_close_preserves_delayed_upstream_response(self):
        target, accepted = await self.start_target()
        port = free_port()
        proxy = await self.start_proxy(gateway_config(port))
        response, client, send = await self.open_tunnel(port, target)
        send.write(b"request")
        await send.drain()
        client.write_eof()
        request, upstream = await asyncio.wait_for(accepted.get(), 2)
        self.assertEqual(await asyncio.wait_for(request.read(), 2), b"request")
        await asyncio.sleep(0.1)
        upstream.write(b"delayed response")
        await upstream.drain()
        upstream.write_eof()
        self.assertEqual(await asyncio.wait_for(response.read(), 2), b"delayed response")
        await self.assert_finished(proxy, "ok")

    async def test_one_way_push_refreshes_shared_idle_deadline(self):
        target, accepted = await self.start_target()
        port = free_port()
        proxy = await self.start_proxy(gateway_config(port), idle=0.25)
        response, client, _ = await self.open_tunnel(port, target)
        request, upstream = await asyncio.wait_for(accepted.get(), 2)
        for n in range(16):
            upstream.write(bytes([n]))
            await upstream.drain()
            self.assertEqual(await asyncio.wait_for(response.readexactly(1), 2), bytes([n]))
            await asyncio.sleep(0.05)
        self.assertFalse(request.at_eof(), "the silent client must not be half-closed")
        client.write_eof()
        upstream.write_eof()
        self.assertEqual(await asyncio.wait_for(response.read(1), 2), b"")
        await self.assert_finished(proxy, "ok")

    async def test_fully_idle_tunnel_expires_and_cancels_both_pipes(self):
        target, accepted = await self.start_target()
        port = free_port()
        proxy = await self.start_proxy(gateway_config(port), idle=0.2)
        reader, writer = await self.open_client(port)
        ShadowsocksStreamWriter(writer, METHOD, PASSWORD).write(encode_target_address(HOST, target))
        await asyncio.wait_for(accepted.get(), 2)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
        await self.assert_finished(proxy, "idle_timeout")

    async def test_empty_chunk_is_invalid_and_truncated_chunk_is_peer_reset(self):
        target, accepted = await self.start_target()
        for trailer, result in (("empty", "invalid"), ("truncated", "peer_reset")):
            with self.subTest(trailer=trailer):
                port = free_port()
                proxy = await self.start_proxy(gateway_config(port))
                response, writer = await self.open_client(port)
                salt = os.urandom(32)
                cipher = ShadowsocksAEAD(METHOD, PASSWORD, salt)
                request = encode_target_address(HOST, target) + b"sent"
                writer.write(salt + cipher.encrypt(len(request).to_bytes(2, "big")) + cipher.encrypt(request))
                upstream, _ = await asyncio.wait_for(accepted.get(), 2)
                self.assertEqual(await asyncio.wait_for(upstream.readexactly(4), 2), b"sent")
                writer.write(cipher.encrypt(b"\x00\x00") + cipher.encrypt(b"") if trailer == "empty" else b"\x00")
                writer.write_eof()
                self.assertEqual(await asyncio.wait_for(response.read(), 2), b"")
                counters = await self.assert_finished(proxy, result)
                self.assertEqual(counters["tcp.client_to_upstream_bytes.egress_direct"], 4)

    async def test_stalled_tcp_receiver_times_out_despite_reverse_traffic(self):
        target, accepted = await self.start_target()
        port = free_port()
        proxy = await self.start_proxy(gateway_config(port), idle=1)
        proxy._tcp_write_timeout_seconds = 0.25
        response, client, send = await self.open_tunnel(port, target)
        request, upstream = await asyncio.wait_for(accepted.get(), 2)
        send.write(b"first")
        await send.drain()
        self.assertEqual(await asyncio.wait_for(request.readexactly(5), 2), b"first")
        upstream.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        upstream.transport.pause_reading()

        async def flood():
            payload = bytes(65536)
            while True:
                send.write(payload)
                await send.drain()

        async def push():
            while True:
                upstream.write(b"keepalive")
                await upstream.drain()
                await asyncio.sleep(0.03)

        tasks = [asyncio.create_task(flood()), asyncio.create_task(push())]
        try:
            self.assertEqual(await asyncio.wait_for(response.readexactly(9), 2), b"keepalive")
            counters = await self.assert_finished(proxy, "write_timeout")
            self.assertGreaterEqual(counters["tcp.client_to_upstream_bytes.egress_direct"], 5)
            self.assertGreater(counters["tcp.upstream_to_client_bytes.egress_direct"], 9)
            await asyncio.wait_for(proxy.close(), 0.5)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            client.transport.abort()
            upstream.transport.abort()

    async def test_server_close_cancels_live_relay_and_releases_admission(self):
        target, accepted = await self.start_target()
        port = free_port()
        proxy = await self.start_proxy(gateway_config(port))
        response, _, _ = await self.open_tunnel(port, target)
        _, upstream = await asyncio.wait_for(accepted.get(), 2)
        upstream.write(b"ready")
        await upstream.drain()
        self.assertEqual(await asyncio.wait_for(response.readexactly(5), 2), b"ready")
        with self.assertLogs("ss2socks5.metrics", level="INFO") as logs:
            await asyncio.wait_for(proxy.close(), 2)
        counters = json.loads(logs.records[-1].getMessage().removeprefix("METRICS "))["counters"]
        await self.assert_finished(proxy, "cancelled", counters)

    async def test_write_deadline_counts_only_drained_bytes_and_sends_no_fin(self):
        source, reverse = asyncio.StreamReader(), asyncio.StreamReader()
        upstream, downstream = Mock(), Mock()
        to_upstream, to_client = _PipeState(), _PipeState()
        source.feed_data(b"first")

        async def drain():
            if upstream.write.call_count == 1:
                source.feed_data(b"blocked")
            else:
                await asyncio.Future()

        upstream.drain = drain
        result = await asyncio.wait_for(
            relay(source, downstream, reverse, upstream, 0.1, 0.1, to_upstream, to_client), 1,
        )
        self.assertEqual(result, "write_timeout")
        self.assertEqual([call.args[0] for call in upstream.write.call_args_list], [b"first", b"blocked"])
        self.assertEqual((to_upstream.bytes_copied, to_client.bytes_copied), (5, 0))
        upstream.write_eof.assert_not_called()
        downstream.write_eof.assert_not_called()

    async def test_bounded_close_aborts_on_timeout_and_can_opt_out(self):
        for abort_on_timeout in (True, False):
            with self.subTest(abort_on_timeout=abort_on_timeout):
                writer = Mock()
                writer.is_closing.return_value = False
                writer.wait_closed = AsyncMock(side_effect=asyncio.Event().wait)
                ss_writer = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
                await asyncio.wait_for(ss_writer.wait_closed(0.05, abort_on_timeout=abort_on_timeout), 1)
                writer.close.assert_called_once()
                writer.wait_closed.assert_awaited_once()
                self.assertEqual(writer.transport.abort.call_count, int(abort_on_timeout))

    async def test_connecting_limits_cover_handshake_and_socks_connect_without_blocking_other_port(self):
        socks_port, socks_accepted = await self.start_target()
        target, accepted = await self.start_target()
        port = free_port(count=2)
        config = replace(
            gateway_config(port, count=2), allocation_strategy="explicit_only",
            socks5_egresses={"fake": UpstreamSocks5Config("fake", "Fake", HOST, socks_port)},
            slots=(SlotBindingConfig("socks", "socks5", "fake"), SlotBindingConfig("direct", "direct", "direct")),
            slot_overrides={port: "socks", port + 1: "direct"},
        )
        proxy = await self.start_proxy(config)
        proxy._tcp_max_connecting_per_port = 1
        _, pending = await self.open_client(port)
        await until(lambda: proxy._tcp_connecting == 1)
        rejected, _ = await self.open_client(port)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")

        ShadowsocksStreamWriter(pending, METHOD, PASSWORD).write(encode_target_address(HOST, target))
        socks_reader, socks_writer = await asyncio.wait_for(socks_accepted.get(), 2)
        self.assertEqual(await asyncio.wait_for(socks_reader.readexactly(3), 2), b"\x05\x01\x00")
        rejected, _ = await self.open_client(port)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")
        socks_writer.write(b"\x05\x00")
        await asyncio.wait_for(socks_reader.readexactly(10), 2)  # Do not reply to CONNECT.
        rejected, _ = await self.open_client(port)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")

        healthy, _, _ = await self.open_tunnel(port + 1, target)
        _, upstream = await asyncio.wait_for(accepted.get(), 2)
        upstream.write(b"ready")
        self.assertEqual(await asyncio.wait_for(healthy.readexactly(5), 2), b"ready")
        self.assertEqual(proxy._tcp_connecting_by_port, {port: 1})
        proxy._tcp_max_connecting = 1
        rejected, _ = await self.open_client(port + 1)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")
        upstream.write(b"still alive")
        self.assertEqual(await asyncio.wait_for(healthy.readexactly(11), 2), b"still alive")

        proxy.stats.report(loop_lag_ms=0)
        counters = proxy.stats.snapshot()["counters"]
        self.assertEqual((counters["tcp.rejected.connecting_port"], counters["tcp.rejected.connecting_global"]), (3, 1))
        await asyncio.wait_for(proxy.close(), 2)
        self.assertEqual((proxy._tcp_tasks, proxy._tcp_active_by_port, proxy._tcp_connecting, proxy._tcp_connecting_by_port),
                         (set(), {}, 0, {}))

    async def test_active_limits_isolate_ports_and_reuse_released_slots(self):
        target, accepted = await self.start_target()
        port = free_port(count=2)
        proxy = await self.start_proxy(gateway_config(port, count=2))
        proxy._tcp_max_connections = 2
        proxy._tcp_max_connections_per_port = 1
        _, first, _ = await self.open_tunnel(port, target)
        _, first_upstream = await asyncio.wait_for(accepted.get(), 2)
        rejected, _ = await self.open_client(port)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")
        healthy, _, _ = await self.open_tunnel(port + 1, target)
        _, upstream = await asyncio.wait_for(accepted.get(), 2)
        rejected, _ = await self.open_client(port + 1)
        self.assertEqual(await asyncio.wait_for(rejected.read(), 2), b"")
        upstream.write(b"alive")
        self.assertEqual(await asyncio.wait_for(healthy.readexactly(5), 2), b"alive")

        await wait_closed(first)
        first_upstream.write_eof()
        await until(lambda: port not in proxy._tcp_active_by_port)
        await self.open_tunnel(port, target)
        await asyncio.wait_for(accepted.get(), 2)
        proxy.stats.report(loop_lag_ms=0)
        counters = proxy.stats.snapshot()["counters"]
        self.assertEqual((counters["tcp.rejected.limit_port"], counters["tcp.rejected.limit_global"]), (1, 1))
        await asyncio.wait_for(proxy.close(), 2)
        self.assertEqual((proxy._tcp_tasks, proxy._tcp_active_by_port), (set(), {}))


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

    def send_udp(self, port, *, target=HOST, target_port=None, content=b"echo", method=METHOD, client=None):
        plaintext = encode_target_address(target, target_port if target_port is not None else self.echo_port) + content
        (client if client is not None else self.udp).sendto(encrypt_udp_packet(plaintext, method, PASSWORD), (HOST, port))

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

    async def test_existing_udp_session_uses_updated_key_material(self):
        port = free_port()
        config = gateway_config(port)
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        session, = proxy._udp_sessions.values()
        method = "aes-128-gcm"
        updated = replace(config, shadowsocks=replace(config.shadowsocks, method=method))
        await proxy.update_runtime_state(updated, build_port_route_snapshot(updated, set()))
        await self.assert_udp_echo(port, method=method)
        self.assertIs(next(iter(proxy._udp_sessions.values())), session)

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

        async def late_failure(*args, **kwargs):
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

    async def test_manual_disable_and_release_preempt_long_windows_and_switch_new_tcp_connections(self):
        port = free_port()
        first, second, third = await self.new_socks(), await self.new_socks(), await self.new_socks()
        base = self.use_socks(gateway_config(port), first, second, third)
        config = replace(
            base, slots=tuple(replace(slot, monitor_enabled=True) for slot in base.slots),
            monitor=MonitorConfig(enabled=True, target_host=HOST, target_port=80),
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        atomic_write_json(root / "desired_config.json", config)
        gateway = ProxyGateway(config.core_id, root)
        self.addAsyncCleanup(gateway.close)
        started = [asyncio.Event(), asyncio.Event()]
        gates = [threading.Event(), threading.Event()]
        batches = []
        store = gateway.monitor.store
        long_windows = store.long_windows
        egress = config.socks5_egresses["0"]
        store.add_batch(config.core_id, [(egress.id, endpoint_fingerprint(egress), ProbeSample(
            time.time(), True, probe_profile=f"v1:tcp_connect:{HOST}:80", tcp_ok=True,
        ))])

        def blocked_slice(current, ids):
            self.assertTrue(threading.current_thread().name.startswith("proxy-sqlite"))
            index = len(batches)
            batches.append(ids)
            self.loop.call_soon_threadsafe(started[index].set)
            if not gates[index].wait(4):
                raise AssertionError("test did not release SQLite slice")
            return long_windows(current, ids)

        async def echo(_reader, writer):
            writer.write(b"ok")
            await close_writer(writer)

        async def connect(target):
            reader, writer = await asyncio.open_connection(HOST, port)
            try:
                tunnel = ShadowsocksStreamWriter(writer, METHOD, PASSWORD)
                tunnel.write(encode_target_address(HOST, target))
                await tunnel.drain()
                response = ShadowsocksStreamReader(reader, METHOD, PASSWORD)
                self.assertEqual(await asyncio.wait_for(response.readexactly(2), 1), b"ok")
            finally:
                await close_writer(writer)

        async def hold_probe(*args, **kwargs):
            await asyncio.Future()

        pending = []
        with (
            patch.object(store, "long_windows", side_effect=blocked_slice),
            patch("ss2socks5.monitor.probe_upstream", side_effect=hold_probe),
        ):
            await gateway.start()
            try:
                async with asyncio.timeout(5), await asyncio.start_server(echo, HOST, 0) as listener:
                    target = listener.sockets[0].getsockname()[1]
                    await started[0].wait()
                    await connect(target)
                    pending.append(asyncio.create_task(send_gateway_control_request(
                        root, "op.set_egress_disable", {"egress_id": "0"}, timeout=2,
                    )))
                    await until(lambda: gateway.monitor._high_waiters > 0)
                    gates[0].set()
                    await started[1].wait()
                    self.assertTrue((await pending[-1])["ok"])
                    await connect(target)
                    self.assertEqual((first.connects, second.connects, third.connects), (1, 1, 0))
                    row = next(row for row in gateway.monitor.egresses if row["egress_id"] == "0")
                    self.assertEqual((row["disabled"], row["health_state"]), (True, "disabled"))
                    self.assertEqual([row["windows"][name]["samples"] for name in ("10m", "24h", "7d")], [1, 1, 1])

                    pending.append(asyncio.create_task(send_gateway_control_request(
                        root, "op.release_egress_disable", {"egress_id": "0", "target": "manual"}, timeout=2,
                    )))
                    await until(lambda: gateway.monitor._high_waiters > 0)
                    gates[1].set()
                    self.assertTrue((await pending[-1])["ok"])
                    await connect(target)
                    self.assertEqual((first.connects, second.connects, third.connects), (2, 1, 0))
                    self.assertEqual(batches, [["0", "1"], ["2"]])
            finally:
                for gate in gates:
                    gate.set()
                await asyncio.gather(*pending, return_exceptions=True)
                await gateway.close()
        self.assertIsNone(gateway.monitor._executor)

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

    async def test_slow_udp_creation_and_pending_limits_preserve_both_healthy_egresses(self):
        port = free_port(3)
        a, b = await self.new_socks(), await self.new_socks()
        config = replace(
            self.use_socks(gateway_config(port, count=3), a, b),
            allocation_strategy="explicit_only", slot_overrides={port: "0", port + 1: "0", port + 2: "1"},
            proxy_defaults=ProxyDefaults(4, 5, 32),
        )
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port + 1)
        await self.assert_udp_echo(port + 2)
        healthy = dict(proxy._udp_sessions)
        proxy._udp_max_creations = 1
        proxy._udp_max_in_flight = proxy._udp_max_in_flight_per_egress = 2
        proxy._udp_pending_max_packets = 2
        a.association_gate.clear()
        self.send_udp(port, content=b"first")
        await until(lambda: a.associations == 2)
        creation = next(iter(proxy._udp_session_creations.values()))
        proxy._udp_pending_max_bytes = creation.size * 2
        self.send_udp(port, content=b"too large" * 10)
        self.send_udp(port, content=b"next")
        self.send_udp(port, content=b"overflow")
        client, _ = await self.loop.create_datagram_endpoint(UDPQueue, local_addr=(HOST, 0))
        self.addCleanup(client.close)
        self.send_udp(port, client=client)
        await until(lambda: proxy.stats._counters["udp.dropped.busy_creation_global.egress_0"] == 1)
        self.assertEqual(proxy.stats._counters["udp.dropped.busy_pending_bytes.egress_0"], 1)
        self.assertEqual(proxy.stats._counters["udp.dropped.busy_pending_packets.egress_0"], 1)
        self.assertEqual((proxy._udp_in_flight, a.associations), (2, 2))
        for index in range(4):
            await self.assert_udp_echo(port + 1, content=f"same {index}".encode())
            await self.assert_udp_echo(port + 2, content=f"other {index}".encode())
        self.assertEqual(proxy._udp_sessions, healthy)
        a.association_gate.set()
        for content in (b"FIRST", b"NEXT"):
            data, addr = await asyncio.wait_for(self.responses.received.get(), 2)
            self.assertEqual(addr, (HOST, port))
            self.assertEqual(decrypt_udp_packet(data, METHOD, PASSWORD), encode_target_address(HOST, self.echo_port) + content)
        self.assertEqual(proxy._udp_in_flight, 0)

    async def test_udp_client_budget_is_independent_for_each_listen_port(self):
        port = free_port(2)
        a, b = await self.new_socks(), await self.new_socks()
        proxy = await self.new_proxy(self.use_socks(gateway_config(port, count=2), a, b))
        proxy._udp_max_in_flight_per_client = 1
        a.association_gate.clear()
        self.send_udp(port)
        await until(lambda: a.associations == 1)
        await self.assert_udp_echo(port + 1)
        self.assertEqual(proxy._udp_in_flight_by_client, {(port, self.udp.get_extra_info("sockname")): 1})
        self.assertEqual(proxy.stats._counters["udp.dropped.busy_client.egress_0"], 0)

    async def test_udp_session_capacity_rejects_new_sessions_without_evicting_live_ones(self):
        port = free_port(2)
        proxy = await self.new_proxy(gateway_config(port, count=2))
        await self.assert_udp_echo(port)
        session = next(iter(proxy._udp_sessions.values()))
        client, _ = await self.loop.create_datagram_endpoint(UDPQueue, local_addr=(HOST, 0))
        self.addCleanup(client.close)
        for reason, limit, target in (
            ("port", "_udp_max_sessions_per_port", port),
            ("egress", "_udp_max_sessions_per_egress", port + 1),
            ("global", "_udp_max_sessions", port + 1),
        ):
            with patch.object(proxy, limit, 1):
                self.send_udp(target, client=client)
                await until(lambda: proxy.stats._counters[f"udp.dropped.session_limit_{reason}.egress_direct"] == 1)
                await self.assert_udp_echo(port)
                self.assertEqual(list(proxy._udp_sessions.values()), [session])

    async def test_udp_send_watermarks_drop_requests_and_replies_with_separate_counters(self):
        port = free_port()
        proxy = await self.new_proxy(gateway_config(port))
        await self.assert_udp_echo(port)
        session = next(iter(proxy._udp_sessions.values()))
        with patch.object(session.transport, "get_write_buffer_size", return_value=proxy._udp_session_send_buffer_limit):
            self.send_udp(port)
            await until(lambda: proxy.stats._counters["udp.dropped.send_buffer_upstream.egress_direct"] == 1)
        with patch.object(proxy._udp_transports[port], "get_write_buffer_size", return_value=proxy._udp_server_send_buffer_limit):
            self.send_udp(port)
            await until(lambda: proxy.stats._counters["udp.dropped.send_buffer_client.egress_direct"] == 1)
        self.assertTrue(self.responses.received.empty())
        self.assertEqual(proxy.stats._counters["udp.forwarded.egress_direct"], 2)
        await self.assert_udp_echo(port)

    async def test_socks_udp_wildcard_uses_connected_peer_and_zero_port_is_rejected(self):
        port = free_port()
        socks = await self.new_socks()
        socks.relay_reply_host = "0.0.0.0"
        config = self.use_socks(gateway_config(port), socks)
        upstream = replace(config.socks5_egresses["0"], host="upstream.test")
        proxy = await self.new_proxy(replace(config, socks5_egresses={"0": upstream}))
        with patch("socket.getaddrinfo", side_effect=loopback_dns) as dns:
            await self.assert_udp_echo(port)
            self.assertEqual([call.args[0] for call in dns.call_args_list], ["upstream.test"])
        session = next(iter(proxy._udp_sessions.values()))
        self.assertEqual(session.relay_addr[0], HOST)
        self.assertEqual(session.control_writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 1)
        last_used = session.last_used
        for packet in (b"bad", b"\0\0\0\x03\x01\xff\0\1"):
            session.handle_response(packet)
        self.assertEqual(session.last_used, last_used)
        self.assertTrue(self.responses.received.empty())
        socks.relay_reply_port = 0
        with self.assertRaisesRegex(Socks5UpstreamError, "UDP relay port is invalid"):
            await udp_associate_via_socks5(config.socks5_egresses["0"], 1)

    async def test_socks_udp_incomplete_association_counts_as_upstream_failure(self):
        port = free_port()
        socks = await self.new_socks()
        socks.association_gate.clear()
        proxy = await self.new_proxy(self.use_socks(gateway_config(port), socks))
        self.send_udp(port)
        await until(lambda: socks.associations == 1)
        await socks.drop_controls()
        socks.association_gate.set()
        await until(lambda: proxy.stats._counters["udp.failed.upstream_failure.egress_0"] == 1)
        self.assertEqual((proxy._udp_in_flight, proxy._udp_sessions, proxy._udp_session_creations), (0, {}, {}))
        self.assertEqual(proxy.stats._counters["udp.failed.unexpected_error.egress_0"], 0)

    async def test_existing_direct_udp_uses_hot_dns_timeout_and_cache_across_destination_ports(self):
        port = free_port()
        config = gateway_config(port)
        proxy = await self.new_proxy(config)
        await self.assert_udp_echo(port)
        session = next(iter(proxy._udp_sessions.values()))
        hot = replace(config, proxy_defaults=replace(config.proxy_defaults, connect_timeout_seconds=0.05))
        await proxy.update_runtime_state(hot, build_port_route_snapshot(hot, set()))
        release = threading.Event()

        def slow_dns(*args):
            if not release.wait(5):
                raise RuntimeError("test did not release DNS worker")
            return loopback_dns(*args)

        with (
            patch("socket.getaddrinfo", side_effect=slow_dns) as dns,
            patch.object(proxy.resolver, "resolve_udp_ipv4", wraps=proxy.resolver.resolve_udp_ipv4) as resolve,
        ):
            try:
                self.send_udp(port, target="target.test")
                await until(lambda: proxy.stats._counters["udp.failed.upstream_failure.egress_direct"] == 1)
                resolve.assert_awaited_once_with("target.test", self.echo_port, timeout=0.05, scope=port)
                self.assertIs(next(iter(proxy._udp_sessions.values())), session)
                self.assertEqual(dns.call_count, 1)
            finally:
                release.set()
            await until(lambda: proxy.resolver.cached_udp_ipv4("target.test", self.echo_port) is not None)
            with patch.object(proxy, "_udp_max_in_flight", 0):
                self.send_udp(port, target="TARGET.test", content=b"cache")
                data, _ = await asyncio.wait_for(self.responses.received.get(), 2)
                self.assertTrue(decrypt_udp_packet(data, METHOD, PASSWORD).endswith(b"CACHE"))
            self.assertEqual(proxy.resolver.cached_udp_ipv4("target.test", 99), (HOST, 99))
            self.assertEqual(dns.call_count, 1)

    async def test_udp_cleanup_keeps_running_after_one_close_raises(self):
        port = free_port(2)
        with patch("ss2socks5.server.UDP_CLEANUP_INTERVAL_SECONDS", 0.02):
            proxy = await self.new_proxy(gateway_config(port, count=2))
            await self.assert_udp_echo(port)
            await self.assert_udp_echo(port + 1)
            first, second = proxy._udp_sessions.values()

            async def fail_close():
                first.transport.close()
                raise OSError("close from fixture")

            first._last_used = self.loop.time() - 10
            with patch.object(first, "close", side_effect=fail_close), self.assertLogs("ss2socks5.server", "ERROR") as logs:
                await until(lambda: bool(logs.records))
            self.assertIn("close from fixture", logs.output[0])
            self.assertEqual(list(proxy._udp_sessions.values()), [second])
            second._last_used = self.loop.time() - 10
            await until(lambda: not proxy._udp_sessions)
            self.assertFalse(proxy._udp_cleanup_task.done())

    @unittest.skipUnless(sys.platform == "win32", "Windows Proactor UDP regression")
    async def test_windows_proactor_survives_twenty_icmp_resets_on_relay_and_listener(self):
        self.assertIsInstance(self.loop, asyncio.ProactorEventLoop)
        print(f"Windows Proactor UDP loopback: Python {sys.version.split()[0]}", flush=True)
        port = free_port(2)
        dead_port = port + 1
        proxy = await self.new_proxy(gateway_config(port))
        await self.assert_udp_echo(port)
        healthy = next(iter(proxy._udp_sessions.values()))
        for n in range(20):
            self.send_udp(port, target_port=dead_port)
            await until(lambda: proxy.stats._counters["udp.forwarded.egress_direct"] == n + 2)
        await self.assert_udp_echo(port, content=b"relay alive")
        self.assertIs(next(iter(proxy._udp_sessions.values())), healthy)

        with socket.socket(type=socket.SOCK_DGRAM) as client:
            client.bind((HOST, 0))
            client_addr = client.getsockname()
            plaintext = encode_target_address(HOST, dead_port) + b"depart"
            client.sendto(encrypt_udp_packet(plaintext, METHOD, PASSWORD), (HOST, port))
        await until(lambda: len(proxy._udp_sessions) == 2)
        departed = next(session for key, session in proxy._udp_sessions.items() if key[1] == client_addr)
        for _ in range(20):
            before = departed.last_used
            self.echo.sendto(b"late reply", (HOST, departed.transport.get_extra_info("sockname")[1]))
            await until(lambda: departed.last_used > before)
        await self.assert_udp_echo(port, content=b"listener alive")
        self.assertIn(healthy, proxy._udp_sessions.values())


class DNSResolverTests(unittest.IsolatedAsyncioTestCase):
    def new_resolver(self):
        with patch.dict(os.environ, {
            "SS2SOCKS5_DNS_WORKERS": "16", "SS2SOCKS5_DNS_MAX_IN_FLIGHT": "32",
            "SS2SOCKS5_DNS_MONITOR_RESERVED": "8", "SS2SOCKS5_DNS_MAX_IN_FLIGHT_PER_PORT": "8",
        }):
            resolver = AsyncDNSResolver()
        self.addCleanup(resolver.close)
        return resolver

    async def test_snapshot_distinguishes_dns_admission_and_results(self):
        resolver = self.new_resolver()
        resolver._max_per_scope = 1
        release = threading.Event()

        def lookup(host, *args):
            if host == "missing.test":
                raise socket.gaierror("missing fixture")
            if not release.wait(5):
                raise RuntimeError("test did not release DNS worker")
            return loopback_dns(host, *args)

        with patch("socket.getaddrinfo", side_effect=lookup) as dns:
            self.assertIsNone(resolver.cached_udp_ipv4("shared.test", 53))
            first = asyncio.create_task(resolver.resolve_udp_ipv4("shared.test", 53, timeout=3, scope=1))
            try:
                await until(lambda: resolver.snapshot()["in_flight"] == 1)
                with self.assertRaises(TimeoutError):
                    await resolver.resolve_udp_ipv4("SHARED.test", 54, timeout=0.02, scope=1)
                with self.assertRaisesRegex(OSError, "DNS resolver busy"):
                    await resolver.resolve_tcp("blocked.test", 443, timeout=1, scope=1)
                self.assertEqual(resolver.snapshot(), {
                    "queries": 3, "cache_hits": 0, "coalesced_hits": 1, "system_lookups": 1,
                    "busy_rejects": 1, "timeouts": 1, "errors": 0, "in_flight": 1, "cache_size": 0,
                })
            finally:
                release.set()
                await first
            self.assertEqual(resolver.cached_udp_ipv4(HOST, 55), (HOST, 55))
            self.assertEqual(resolver.cached_udp_ipv4("shared.test", 55), (HOST, 55))
            self.assertEqual(await resolver.resolve_udp_ipv4("shared.test", 56, timeout=0), (HOST, 56))
            with self.assertRaises(TimeoutError):
                await resolver.resolve_tcp("expired.test", 443, timeout=0)
            with self.assertRaises(socket.gaierror):
                await resolver.resolve_tcp("missing.test", 443, timeout=1)
            self.assertEqual(dns.call_count, 2)

        await until(lambda: resolver.snapshot()["in_flight"] == 0)
        self.assertEqual(resolver.snapshot(), {
            "queries": 7, "cache_hits": 2, "coalesced_hits": 1, "system_lookups": 2,
            "busy_rejects": 1, "timeouts": 2, "errors": 1, "in_flight": 0, "cache_size": 1,
        })

    async def test_sixty_same_name_waiters_share_one_dns_call_after_first_timeout(self):
        resolver = self.new_resolver()
        release = threading.Event()
        started = threading.Event()

        def slow_dns(*args):
            self.assertTrue(threading.current_thread().name.startswith("proxy-dns"))
            started.set()
            if not release.wait(5):
                raise RuntimeError("test did not release DNS worker")
            return loopback_dns(*args)

        with patch("socket.getaddrinfo", side_effect=slow_dns) as getaddrinfo:
            first = asyncio.create_task(resolver.resolve_tcp("Shared.test", 1000, timeout=0.08, scope=1))
            others = [
                asyncio.create_task(resolver.resolve_tcp("shared.test", port, timeout=3, scope=port))
                for port in range(1001, 1060)
            ]
            try:
                await until(started.is_set, 2)
                with self.assertRaises(TimeoutError):
                    await first
                self.assertEqual(getaddrinfo.call_count, 1)
                self.assertTrue(all(not task.done() for task in others))
            finally:
                release.set()
                results = await asyncio.gather(first, *others, return_exceptions=True)
            self.assertEqual([infos[0][4] for infos in results[1:]], [(HOST, port) for port in range(1001, 1060)])
            self.assertEqual((await resolver.resolve_tcp("SHARED.test", 443, timeout=1, scope=9))[0][4], (HOST, 443))
            self.assertEqual(getaddrinfo.call_count, 1)

    async def test_timed_out_dns_keeps_slots_and_leaves_another_port_and_monitor_workers_free(self):
        resolver = self.new_resolver()
        release = threading.Event()
        entered = []

        def slow_dns(host, *args):
            if host.startswith("slow"):
                entered.append(host)
                if not release.wait(5):
                    raise RuntimeError("test did not release DNS worker")
            return loopback_dns(host, *args)

        async def lookup(host, scope, timeout=0.8):
            return (await resolver.resolve_tcp(host, 443, timeout=timeout, scope=scope))[0][4]

        with patch("socket.getaddrinfo", side_effect=slow_dns) as getaddrinfo:
            tasks = [asyncio.create_task(lookup(f"slow{i}.test", 1, 0.15)) for i in range(8)]
            try:
                await until(lambda: len(entered) == 8)
                self.assertTrue(all(isinstance(exc, TimeoutError) for exc in await asyncio.gather(*tasks, return_exceptions=True)))
                with self.assertRaisesRegex(OSError, "DNS resolver busy"):
                    await lookup("blocked.test", 1)
                self.assertEqual(await lookup("cold.test", 2), (HOST, 443))
                tasks.extend(asyncio.create_task(lookup(f"slow{i}.test", 2)) for i in range(8, 12))
                await until(lambda: len(entered) == 12)
                with self.assertRaisesRegex(OSError, "DNS resolver busy"):
                    await lookup("business-full.test", 3)
                # An admitted monitor query must run while the business workers are still blocked.
                self.assertEqual(await lookup("monitor.test", "monitor"), (HOST, 443))
                self.assertEqual(await asyncio.to_thread(lambda: "default executor free"), "default executor free")
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            await until(lambda: not resolver._in_flight)
            self.assertEqual(await lookup("blocked.test", 1), (HOST, 443))
            self.assertEqual(getaddrinfo.call_count, 15)

    async def test_monitor_uses_only_dedicated_dns_for_upstream_and_connected_udp_relay(self):
        loop = asyncio.get_running_loop()
        receiver = ReceiverEndpointConfig("r", "Fixture", HOST, token="test-probe-token")
        transport, _ = await loop.create_datagram_endpoint(lambda: MonitorUDPProbeProtocol(receiver), local_addr=(HOST, 0))
        self.addCleanup(transport.close)
        socks = await FakeSocks().start()
        self.addAsyncCleanup(socks.close)
        socks.relay_reply_host = "relay.test"
        upstream = UpstreamSocks5Config("a", "A", "socks.test", socks.port)
        target = ProbeTarget(HOST, transport.get_extra_info("sockname")[1], "fixture", receiver)
        resolver = self.new_resolver()
        with (
            patch.object(loop, "getaddrinfo", side_effect=AssertionError("default DNS executor used")),
            patch("socket.getaddrinfo", side_effect=loopback_dns) as dns,
        ):
            result = await _probe_udp(upstream, target, loop.time() + 2, resolver)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([(call.args[0], call.args[3]) for call in dns.call_args_list], [
            ("socks.test", socket.SOCK_STREAM), ("relay.test", socket.SOCK_DGRAM),
        ])

    async def test_open_resolved_connection_prefers_ipv4_and_fails_over_on_attempt_timeout(self):
        from ss2socks5.dns_resolver import open_resolved_connection

        resolver = self.new_resolver()
        attempted: list[tuple[str, int]] = []

        async def fake_resolve_tcp(host, port, *, timeout, scope=None):
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("240e::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("198.51.100.1", port)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("198.51.100.2", port)),
            ]

        async def fake_open_connection(host=None, port=None, **kwargs):
            attempted.append((host, port))
            if host == "198.51.100.1":
                raise TimeoutError("simulated blackholed first IP")
            return ("reader", "writer")

        resolver.resolve_tcp = fake_resolve_tcp
        loop = asyncio.get_running_loop()
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            reader, writer = await open_resolved_connection(
                "dualstack.example", 443, deadline=loop.time() + 10.0, local_addr=None, resolver=resolver,
            )
        self.assertEqual((reader, writer), ("reader", "writer"))
        # IPv4 candidates are tried before IPv6 when local_addr is None, and timeout fails over cleanly.
        self.assertEqual(attempted, [("198.51.100.1", 443), ("198.51.100.2", 443)])


class GatewayLoggingTests(unittest.TestCase):
    def test_full_queue_does_not_block_producers_or_shutdown(self):
        entered, release = threading.Event(), threading.Event()
        messages = []

        class BlockedHandler(logging.Handler):
            def emit(self, record):
                entered.set()
                release.wait(timeout=10)
                messages.append(record.getMessage())

        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        with patch("run_proxy_gateway.logging.StreamHandler", return_value=BlockedHandler()):
            logs = setup_async_logging(None, "INFO")
        worker = logs._thread
        logger = logging.getLogger("gateway-queue-test")
        try:
            logger.info("blocking record")
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            for i in range(5000):
                logger.info("record %s", i)
            logger.error("priority error")
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(logs.queue.qsize(), 4096)
            started = time.monotonic()
            self.assertFalse(logs.close())
            self.assertLess(time.monotonic() - started, 2.5)
        finally:
            release.set()
            if logs.producer in root.handlers:
                logs.close()
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertIn("priority error", messages)
        self.assertIn("Dropped 906 gateway log records (queue full)", messages)
        self.assertNotIn("record 0", messages)
        self.assertNotIn("record 4096", messages)

    def test_slow_logs_limit_by_operation_and_egress_and_report_suppressed(self):
        with patch("ss2socks5.runtime_stats.time.monotonic", return_value=10) as clock:
            stats = RuntimeStats(slow_log_ms=1, slow_log_interval_seconds=2)
            with self.assertLogs("ss2socks5.metrics", "WARNING") as captured:
                for _ in range(3):
                    stats.log_slow("connect", 2, egress="a")
                stats.log_slow("connect", 2, egress="b")
                stats.log_slow("handshake", 2, egress="a")
                clock.return_value = 12
                stats.log_slow("connect", 3, egress="a")
        self.assertEqual(len(captured.records), 4)
        self.assertIn("SLOW ", captured.records[-1].getMessage())
        self.assertIn("(suppressed 2 similar events)", captured.records[-1].getMessage())

    def test_rate_limiter_prunes_expired_keys_then_evicts_oldest(self):
        limiter = RateLimitedLogger(5, max_keys=2)
        with patch("ss2socks5.runtime_stats.time.monotonic", return_value=10) as clock:
            with self.assertLogs("ss2socks5.server", "INFO") as captured:
                limiter.info("a", "a")
                clock.return_value = 13
                limiter.info("b", "b")
                clock.return_value = 15
                limiter.info("c", "c")
                limiter.info("b", "b still limited")
                limiter.info("d", "d")
                limiter.info("b", "b was evicted")
        self.assertEqual([record.getMessage() for record in captured.records], ["a", "b", "c", "d", "b was evicted"])
        self.assertEqual(len(limiter._entries), 2)


class MonitorAndStatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_loop_lag_report_captures_brief_block_and_drains_sampler(self):
        stats = RuntimeStats(enabled=True, interval_seconds=0.1, loop_lag_sample_interval_seconds=0.004)
        self.assertIsNone(stats.snapshot()["loop_lag_summary_ms"])
        with self.assertLogs("ss2socks5.metrics", "INFO") as logs:
            stats.start()
            sample_task = stats._loop_lag_task
            try:
                # Let the sampler arm its first timer, then block well before the report is due.
                await asyncio.sleep(0)
                time.sleep(0.03)
                await until(lambda: stats.snapshot()["loop_lag_summary_ms"] is not None)
                payload = json.loads(logs.records[0].getMessage().removeprefix("METRICS "))
                summary = payload["loop_lag_summary_ms"]
                self.assertEqual(set(summary), {"count", "p50", "p95", "p99", "max"})
                self.assertGreaterEqual(summary["count"], 1)
                self.assertGreaterEqual(summary["max"], 25)
                self.assertLessEqual(summary["p50"], summary["p95"])
                self.assertLessEqual(summary["p95"], summary["p99"])
                self.assertLessEqual(summary["p99"], summary["max"])
                self.assertEqual(stats.snapshot()["loop_lag_summary_ms"], summary)
            finally:
                await stats.stop()
        self.assertTrue(sample_task.cancelled())
        self.assertIsNone(stats._loop_lag_task)
        stats.report(loop_lag_ms=1.23456)
        self.assertEqual(stats.snapshot()["loop_lag_ms"], 1.235)
        self.assertIsNone(stats.snapshot()["loop_lag_summary_ms"])

    async def test_disabled_stats_start_no_sampling_or_report_tasks(self):
        with patch.dict(os.environ, {"SS2SOCKS5_LOOP_LAG_SAMPLE_INTERVAL_SECONDS": "0.02"}):
            stats = RuntimeStats(enabled=False)
        self.assertEqual(stats.loop_lag_sample_interval_seconds, 0.02)
        stats.start()
        self.assertIsNone(stats._report_task)
        self.assertIsNone(stats._loop_lag_task)
        await stats.stop()

    def test_prune_index_and_long_windows_keep_full_streak_and_scope(self):
        store = SQLiteHealthStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3")
        base = gateway_config(14000)
        config = replace(
            base, slots=(replace(base.slots[0], monitor_enabled=True),), monitor=MonitorConfig(enabled=True),
        )
        now = time.time()
        profile = "v1:direct_tcp:0.0.0.0:1.1.1.1:443"
        good = ProbeSample(now, True, probe_profile=profile, tcp_ok=True, tcp_rtt_ms=12)
        failed = replace(good, ok=False, tcp_ok=None, tcp_rtt_ms=None)
        samples = [replace(good, timestamp=now - 36 * 3600), good, *[failed] * 75]
        _, [row] = store.add_batch(config.core_id, [
            ("direct", "direct:0.0.0.0", sample) for sample in samples
        ], config=config, include_long_windows=False)
        self.assertEqual((row["health_state"], row["consecutive_failures"]), ("unhealthy", 75))
        self.assertEqual([row["windows"][name]["samples"] for name in ("10m", "1h", "24h", "7d")], [76, 76, 0, 0])
        windows = store.long_windows(config, ["direct"])["direct"]
        self.assertEqual([(v["samples"], v["ok_samples"]) for v in windows.values()], [(76, 1), (77, 2)])
        self.assertEqual(store.summary(config)[1][0]["windows"], {**row["windows"], **windows})
        with closing(sqlite3.connect(store.path)) as db:
            plan = db.execute(
                "EXPLAIN QUERY PLAN DELETE FROM probe_samples WHERE core_id = ? AND timestamp < ?",
                (config.core_id, now),
            ).fetchall()
            self.assertIn("probe_sample_prune (core_id=? AND timestamp<?)", plan[0][3])
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))

    async def test_http_probe_validates_content_length_before_reading_body(self):
        for length in ("-1", "65537", "1_0", "invalid", "0", "65536"):
            with self.subTest(length=length):
                reader = asyncio.StreamReader()
                reader.feed_data(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode())
                if length in ("0", "65536"):
                    body = b"x" * int(length)
                    reader.feed_data(body)
                    self.assertEqual(await read_http_response_body(reader), body)
                else:
                    with self.assertRaises(ValueError):
                        await asyncio.wait_for(read_http_response_body(reader), 0.5)

    async def test_db_retry_ignores_expired_disable_and_preserves_routes_until_recovery(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3"
        on_change = AsyncMock()
        monitor = ProxyMonitorService(path, on_change)
        self.addAsyncCleanup(monitor.close)
        config = replace(gateway_config(14000), monitor=MonitorConfig(interval_seconds=0.04))
        now = time.time()
        with patch("ss2socks5.monitor.time.time", return_value=now) as clock:
            monitor.store.set_manual_disable(config.core_id, "direct", 1, "operator")
            await monitor.configure(config)
            self.assertEqual(monitor.disabled_egress_ids, {"direct"})
            clock.return_value = now + 2
            with (
                patch.object(monitor.store, "summary", side_effect=sqlite3.OperationalError("busy")) as summary,
                self.assertLogs("ss2socks5.monitor", "ERROR") as logs,
            ):
                await until(lambda: monitor.error is not None)
                await asyncio.sleep(0.12)
                self.assertEqual(summary.call_count, 1)
                self.assertEqual(len(logs.records), 1)
                self.assertEqual(monitor.disabled_egress_ids, {"direct"})
                on_change.assert_not_awaited()
            await until(lambda: monitor.error is None and not monitor.disabled_egress_ids, timeout=1)
        on_change.assert_awaited_once()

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

    def test_traffic_snapshot_cache_is_per_egress_and_invalidates_on_record_rollover_and_reset(self):
        with (
            patch("ss2socks5.runtime_stats.time.monotonic", return_value=1200) as clock,
            patch("ss2socks5.runtime_stats.summarize_tcp_traffic", wraps=summarize_tcp_traffic) as summarize,
        ):
            stats = RuntimeStats(enabled=True)
            stats.record_tcp_connect("a", "ok", 2)
            clock.return_value = 1230
            stats.record_tcp_connect("a", "ok", 4)
            stats.record_tcp_connect("b", "timeout")
            first = stats.snapshot()["egress_traffic"]
            self.assertEqual(first["a"]["tcp_connect_p50_ms"], 3)
            first["a"]["tcp_connect_ok"] = 999
            self.assertEqual(stats.snapshot()["egress_traffic"]["a"]["tcp_connect_ok"], 2)
            self.assertEqual(summarize.call_count, 2)

            stats.record_tcp_connect("a", "ok", 6)
            self.assertEqual(stats.snapshot()["egress_traffic"]["a"]["tcp_connect_ok"], 3)
            self.assertEqual(summarize.call_count, 3)
            clock.return_value = 1800
            remaining = stats.snapshot()["egress_traffic"]["a"]
            self.assertEqual((remaining["tcp_connect_ok"], remaining["tcp_connect_p50_ms"]), (2, 5))
            self.assertEqual(summarize.call_count, 5)

            stats.reset_egress_traffic("a")
            self.assertNotIn("a", stats.snapshot()["egress_traffic"])
            stats.record_tcp_connect("a", "ok", 99)
            self.assertEqual(stats.snapshot()["egress_traffic"]["a"]["tcp_connect_p50_ms"], 99)
            clock.return_value = 2400
            self.assertEqual(stats.snapshot()["egress_traffic"], {})
            self.assertFalse(stats._egress_traffic)

    def test_period_latency_reservoir_is_bounded_and_preserves_aggregates(self):
        stats = RuntimeStats(enabled=True)
        for value in (5, 1, 3, 4, 2):
            stats.observe("small", value)
        for value in range(50_000):
            stats.observe("large", value)
        self.assertEqual(len(stats._samples["large"].samples), 2048)
        stats.report(loop_lag_ms=0)
        self.assertFalse(stats._samples)
        latency = stats.snapshot()["latency_ms"]
        self.assertEqual(latency["small"], {"count": 5, "avg": 3, "p95": 5, "max": 5})
        self.assertEqual(
            (latency["large"]["count"], latency["large"]["avg"], latency["large"]["max"]),
            (50_000, 24_999.5, 49_999),
        )
        latency["large"]["max"] = -1
        self.assertEqual(stats.snapshot()["latency_ms"]["large"]["max"], 49_999)

    async def test_monitor_caps_concurrent_probes_and_commits_the_complete_round(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "monitor.sqlite3"
        with patch.dict(os.environ, {"SS2SOCKS5_MONITOR_MAX_CONCURRENCY": "4"}):
            monitor = ProxyMonitorService(path, AsyncMock())
        self.addAsyncCleanup(monitor.close)
        egresses = {str(i): UpstreamSocks5Config(str(i), str(i), HOST, 1080) for i in range(32)}
        config = replace(
            gateway_config(14000), direct_egresses={}, socks5_egresses=egresses,
            slots=tuple(SlotBindingConfig(id_, "socks5", id_, monitor_enabled=True) for id_ in egresses),
            monitor=MonitorConfig(enabled=True, interval_seconds=3600),
        )
        active = peak = 0
        release = asyncio.Event()

        async def probe(config, upstream, *, resolver):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
                await asyncio.sleep(0)
                return ProbeSample(time.time(), True, 1, probe_profile=TCP_PROFILE, tcp_ok=True, tcp_rtt_ms=1)
            finally:
                active -= 1

        with patch("ss2socks5.monitor.probe_upstream", side_effect=probe) as probe_mock:
            try:
                await monitor.configure(config)
                await until(lambda: active >= 4)
                self.assertEqual(peak, 4)
                self.assertEqual(monitor.trigger_probe_now(), {"accepted": True, "probe_round": 1})
                self.assertEqual(monitor.completed_probe_round, 0)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM probe_samples").fetchone(), (0,))
                release.set()
                await until(lambda: monitor.completed_probe_round == 1)
                self.assertEqual(peak, 4)
                self.assertEqual(probe_mock.await_count, 32)
                with closing(sqlite3.connect(path)) as db:
                    rows = db.execute("SELECT egress_id FROM probe_samples WHERE core_id = ?", (config.core_id,)).fetchall()
                self.assertCountEqual(rows, [(id_,) for id_ in egresses])
            finally:
                await monitor.close()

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
        self.addAsyncCleanup(monitor.close)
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
            try:
                config = replace(gateway_config(14000), enabled=False)
                await monitor.configure(config)
                await monitor.set_manual_disable("direct", None, "operator")
                with patch.object(monitor.store, "summary", side_effect=sqlite3.OperationalError("busy")):
                    await monitor.configure(config)
                    self.assertEqual(monitor.disabled_egress_ids, {"direct"})
                    self.assertIn("busy", monitor.error)
                await monitor.configure(config)
                self.assertIsNone(monitor.error)
            finally:
                await monitor.close()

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

    async def test_status_exposes_live_quota_and_dns_diagnostics_with_existing_stats(self):
        port = free_port()
        config = replace(gateway_config(port), proxy_defaults=ProxyDefaults(5, 5, 32))
        atomic_write_json(self.desired, config)
        gateway = await self.new_gateway()
        with patch("socket.getaddrinfo", side_effect=loopback_dns):
            await gateway.resolver.resolve_tcp("status.test", 443, timeout=1)

        _, writer = await asyncio.open_connection(HOST, port)
        try:
            await until(lambda: gateway.status()["stats"]["tcp_connecting"] == 1)
            stats = (await self.request("status.get"))["stats"]
            self.assertTrue({"uptime_s", "counters", "latency_ms", "egress_traffic"} <= stats.keys())
            self.assertEqual((stats["tcp_active"], stats["tcp_connecting"]), (1, 1))
            self.assertEqual(
                (stats["udp_sessions_active"], stats["udp_in_flight"], stats["udp_creations_active"]), (0, 0, 0),
            )
            self.assertEqual(stats["dns"]["system_lookups"], 1)
            self.assertEqual((stats["dns"]["in_flight"], stats["dns"]["cache_size"]), (0, 1))
        finally:
            await close_writer(writer)
        await until(lambda: gateway.status()["stats"]["tcp_connecting"] == 0)
    async def test_close_before_start_preserves_another_instances_control_file(self):
        path = self.path / "control.json"
        atomic_write_json(path, {"instance_id": "another-instance"})
        gateway = ProxyGateway("test-core", self.path)
        await gateway.close()
        self.assertIsNone(gateway._io_executor)
        self.assertEqual(json.loads(path.read_bytes()), {"instance_id": "another-instance"})

    async def test_invalid_restart_marker_is_removed_and_recorded(self):
        atomic_write_json(self.active, replace(gateway_config(14000), enabled=False))
        marker = self.path / "apply_desired_restart.json"
        marker.write_bytes(b"invalid json")
        await self.new_gateway()
        status = await self.request("status.get")
        self.assertEqual(status["active_config_version"], "v1")
        self.assertIn("restart marker:", status["last_error"])
        self.assertFalse(marker.exists())

    async def test_hot_config_slow_fsync_keeps_other_tcp_connection_responsive(self):
        config = replace(gateway_config(14000), enabled=False)
        atomic_write_json(self.desired, config)
        await self.new_gateway()
        atomic_write_json(self.desired, replace(config, config_version="v2"))
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        sync_times = []
        fsync = os.fsync

        def slow_fsync(fd):
            if not sync_times:
                sync_times.append(time.perf_counter())
                loop.call_soon_threadsafe(started.set)
            time.sleep(0.08)
            fsync(fd)

        async def echo(reader, writer):
            try:
                writer.write(await reader.readexactly(4))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(echo, HOST, 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            with patch("ss2socks5.config.os.fsync", slow_fsync):
                notify = asyncio.create_task(self.request("config.notify"))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    reader, writer = await asyncio.open_connection(HOST, port)
                    try:
                        writer.write(b"ping")
                        await writer.drain()
                        self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), b"ping")
                        self.assertLess(time.perf_counter() - sync_times[0], 0.15)
                    finally:
                        writer.close()
                        await writer.wait_closed()
                finally:
                    status = await notify
        self.assertEqual(status["active_config_version"], "v2")

    async def test_cancelled_config_write_drains_before_releasing_apply_lock(self):
        config = replace(gateway_config(14000), enabled=False)
        atomic_write_json(self.desired, config)
        gateway = await self.new_gateway()
        atomic_write_json(self.desired, replace(config, config_version="v2"))
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()
        fsync = os.fsync

        def gated_fsync(fd):
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=2)
            fsync(fd)

        with patch("ss2socks5.config.os.fsync", gated_fsync):
            notify = asyncio.create_task(gateway._dispatch("config.notify", {}))
            try:
                await asyncio.wait_for(started.wait(), 1)
                for _ in range(2):
                    notify.cancel()
                    await asyncio.sleep(0)
                    self.assertTrue(gateway._apply_lock.locked())
                    self.assertFalse(notify.done())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await notify
        self.assertEqual(load_gateway_config(self.active).config_version, "v2")
        atomic_write_json(self.desired, replace(config, config_version="v3"))
        self.assertEqual((await self.request("config.notify"))["active_config_version"], "v3")
        self.assertEqual(load_gateway_config(self.active).config_version, "v3")

    async def test_close_cancels_idle_control_client_and_removes_control_file(self):
        gateway = await self.new_gateway()
        reader, writer = await asyncio.open_connection(HOST, gateway._control.sockets[0].getsockname()[1])
        try:
            await until(lambda: gateway._clients)
            async with asyncio.timeout(2):
                await gateway.close()
                self.assertEqual(await reader.read(), b"")
            self.assertFalse((self.path / "control.json").exists())
            self.assertFalse(gateway._clients)
        finally:
            writer.close()
            await writer.wait_closed()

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

    async def test_hot_config_discards_inflight_windows_for_old_version_endpoint_or_profile(self):
        upstream = UpstreamSocks5Config("a", "A", HOST, 1080)
        for change in ("version", "endpoint", "profile"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = replace(
                    gateway_config(free_port()), socks5_egresses={"a": upstream},
                    slots=(SlotBindingConfig("a", "socks5", "a", monitor_enabled=True),),
                    monitor=MonitorConfig(enabled=True),
                )
                updated = {
                    "version": replace(base, config_version="v2"),
                    "endpoint": replace(base, socks5_egresses={"a": replace(upstream, port=1081)}),
                    "profile": replace(base, monitor=replace(base.monitor, target_port=80)),
                }[change]
                desired = root / "desired_config.json"
                atomic_write_json(desired, base)
                gateway = ProxyGateway(base.core_id, root)
                monitor = gateway.monitor
                store = monitor.store
                store.add_batch(base.core_id, [("a", endpoint_fingerprint(upstream), ProbeSample(
                    time.time(), True, probe_profile=TCP_PROFILE, tcp_ok=True,
                ))])
                original = store.long_windows
                loop = asyncio.get_running_loop()
                gates = [threading.Event(), threading.Event()]
                started = [asyncio.Event(), asyncio.Event()]
                calls = []

                def query(config, ids):
                    result = original(config, ids)
                    index = len(calls)
                    calls.append(config)
                    loop.call_soon_threadsafe(started[index].set)
                    if not gates[index].wait(4):
                        raise AssertionError("test did not release SQLite slice")
                    return result

                async def hold_probe(*args, **kwargs):
                    await asyncio.Future()

                with (
                    patch.object(store, "long_windows", side_effect=query),
                    patch("ss2socks5.monitor.probe_upstream", side_effect=hold_probe),
                ):
                    notify = closing_gateway = None
                    try:
                        await gateway.start()
                        await asyncio.wait_for(started[0].wait(), 2)
                        atomic_write_json(desired, updated)
                        notify = asyncio.create_task(send_gateway_control_request(root, "config.notify", timeout=2))
                        await until(lambda: monitor._high_waiters > 0)
                        gates[0].set()
                        self.assertTrue((await notify)["ok"])
                        await asyncio.wait_for(started[1].wait(), 2)
                        row = next(row for row in monitor.egresses if row["egress_id"] == "a")
                        self.assertEqual([row["windows"][name]["samples"] for name in ("24h", "7d")], [0, 0])
                        self.assertEqual(row["windows"]["10m"]["samples"], int(change == "version"))
                        self.assertEqual(calls, [base, updated])
                        closing_gateway = asyncio.create_task(gateway.close())
                        await until(lambda: monitor._long_task.cancelling())
                        self.assertFalse(closing_gateway.done())
                    finally:
                        for gate in gates:
                            gate.set()
                        if notify is not None:
                            await asyncio.gather(notify, return_exceptions=True)
                        if closing_gateway is not None:
                            await closing_gateway
                        else:
                            await gateway.close()
                self.assertIsNone(monitor._executor)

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
            gateway = await self.new_gateway()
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
            error = status["last_apply_error"]
            edited = replace(new, proxy_defaults=replace(new.proxy_defaults, idle_timeout_seconds=8))
            atomic_write_json(self.desired, edited)
            merged = await self.request("config.notify")
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["last_apply_error"], error)
            self.assertTrue(merged["restart_required"])
            self.assertEqual(merged["active_config_version"], "v1")
            self.assertEqual(merged["desired_config_version"], "v2")
            self.assertEqual(gateway.active.proxy_defaults.idle_timeout_seconds, 8)
            atomic_write_json(self.desired, replace(edited, config_version="v3"))
            updated = await self.request("config.notify")
            self.assertTrue(updated["restart_required"])
            self.assertIsNone(updated["last_apply_error"])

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
        idle_writer = None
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
            ipc = json.loads(control.read_bytes())
            idle_reader, idle_writer = await asyncio.open_connection(HOST, ipc["port"])
            idle_writer.write(json.dumps({"token": ipc["token"], "action": "status.get"}).encode() + b"\n")
            await idle_writer.drain()
            self.assertTrue(json.loads(await asyncio.wait_for(idle_reader.readline(), 2))["ok"])
            async with asyncio.timeout(2):
                accepted = await self.request("gateway.restart", {
                    "expected_instance_id": status["instance_id"], "target_config_version": "v2",
                })
                self.assertTrue(accepted["accepted"])
                await process.wait()
                self.assertEqual(await idle_reader.read(), b"")
            _, stderr = await process.communicate()
            self.assertEqual(process.returncode, RESTART_EXIT_CODE, stderr.decode(errors="replace"))
            self.assertFalse(control.exists())
            self.assertEqual(json.loads(marker.read_bytes())["target_config_version"], "v2")
        finally:
            if idle_writer is not None:
                idle_writer.close()
                await idle_writer.wait_closed()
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
