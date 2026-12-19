from __future__ import annotations

import asyncio
from collections import Counter
import ctypes
from dataclasses import dataclass, field
import ipaddress
import logging
import math
import os
import socket
import sys
import time
from typing import cast

from .config import GatewayRuntimeConfig
from .routing import PortRouteSnapshot, build_port_route_snapshot, diff_changed_ports, egress_signature
from .config import DirectEgressConfig
from .config import EgressConfig
from .config import ProxyDefaults
from .config import RequestFilterConfig
from .config import UpstreamSocks5Config
from .config import endpoint_fingerprint
from .dns_resolver import AsyncDNSResolver, open_resolved_connection
from .shadowsocks import ShadowsocksError
from .shadowsocks import ShadowsocksStreamReader
from .shadowsocks import ShadowsocksStreamWriter
from .shadowsocks import TAG_SIZE
from .shadowsocks import MAX_CHUNK_SIZE
from .shadowsocks import derive_shadowsocks_key
from .shadowsocks import decrypt_udp_packet
from .shadowsocks import encode_target_address
from .shadowsocks import encrypt_udp_packet
from .shadowsocks import parse_target_from_bytes
from .shadowsocks import read_target
from .runtime_stats import RateLimitedLogger as RateLimitedLogger, RuntimeStats
from .socks5_client import Socks5UpstreamError
from .socks5_client import connect_via_socks5
from .socks5_client import udp_associate_via_socks5_until
from .socks5_client import unwrap_socks5_udp_payload
from .socks5_client import wrap_socks5_udp_payload
from .stream import wait_closed as wait_closed


LOG = logging.getLogger(__name__)
_UDP_RELAY_LOG = RateLimitedLogger(interval_seconds=5.0, logger=LOG)
if sys.platform == "win32":
    _ws2_32 = ctypes.WinDLL("ws2_32")
    _ws2_32.WSAIoctl.argtypes = (
        ctypes.c_size_t, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p, ctypes.c_void_p,
    )
    _ws2_32.WSAIoctl.restype = ctypes.c_int
RELAY_BUFFER_SIZE = 4 * MAX_CHUNK_SIZE
TCP_FAIR_YIELD_FRAMES = 32
TCP_FAIR_YIELD_BYTES = 256 * 1024
UDP_CLEANUP_INTERVAL_SECONDS = 30
UDP_SESSION_FAILURE_BACKOFF_SECONDS = 5
UDP_MAX_IN_FLIGHT = 4096
UDP_UPSTREAM_ERRORS = (OSError, Socks5UpstreamError, asyncio.IncompleteReadError)
PIPE_DISCONNECT_ERRORS = (
    asyncio.IncompleteReadError,
    OSError,
)


UDPKey = tuple[int, tuple[str, int], tuple]


@dataclass(frozen=True)
class _UDPPacket:
    plaintext: bytes
    host: str
    port: int
    offset: int


@dataclass
class _UDPCreation:
    egress: str
    task: asyncio.Task = field(init=False)
    packets: list[_UDPPacket] = field(default_factory=list)
    size: int = 0


class SS2Socks5Server:
    def __init__(
        self, config: GatewayRuntimeConfig, snapshot: PortRouteSnapshot | None = None, *,
        resolver: AsyncDNSResolver | None = None,
    ):
        self.config = config
        self._shadowsocks_key = derive_shadowsocks_key(config.shadowsocks.method, config.shadowsocks.password)
        self.resolver = resolver if resolver is not None else AsyncDNSResolver()
        self._owns_resolver = resolver is None
        self.snapshot = snapshot if snapshot is not None else build_port_route_snapshot(config, set())
        self._accepting = False
        self._tcp_tasks: set[asyncio.Task] = set()
        self._tcp_active_by_port: Counter[int] = Counter()
        self._tcp_connecting = 0
        self._tcp_connecting_by_port: Counter[int] = Counter()
        self._tcp_max_connections = _env_int("SS2SOCKS5_TCP_MAX_CONNECTIONS", 4096)
        self._tcp_max_connections_per_port = _env_int("SS2SOCKS5_TCP_MAX_CONNECTIONS_PER_PORT", 512)
        self._tcp_max_connecting = _env_int("SS2SOCKS5_TCP_MAX_CONNECTING", 512)
        self._tcp_max_connecting_per_port = _env_int("SS2SOCKS5_TCP_MAX_CONNECTING_PER_PORT", 64)
        self._tcp_write_timeout_seconds = _tcp_write_timeout_from_env()
        self._tcp_fair_yield_frames = _env_int("SS2SOCKS5_TCP_FAIR_YIELD_FRAMES", TCP_FAIR_YIELD_FRAMES)
        self._tcp_fair_yield_bytes = _env_int("SS2SOCKS5_TCP_FAIR_YIELD_BYTES", TCP_FAIR_YIELD_BYTES)
        self._udp_tasks: set[asyncio.Task] = set()
        self._servers: list[asyncio.AbstractServer] = []
        self._udp_transports: dict[int, asyncio.DatagramTransport] = {}
        self._udp_sessions: dict[UDPKey, UDPRelaySession] = {}
        self._udp_sessions_by_egress: Counter[str] = Counter()
        self._udp_sessions_by_port: Counter[int] = Counter()
        self._udp_session_creations: dict[UDPKey, _UDPCreation] = {}
        self._udp_creations_by_egress: Counter[str] = Counter()
        self._udp_creations_by_port: Counter[int] = Counter()
        self._udp_session_failures: dict[UDPKey, tuple[float, str]] = {}
        self._udp_max_sessions = _env_int("SS2SOCKS5_UDP_MAX_SESSIONS", 2048)
        self._udp_max_sessions_per_egress = _env_int("SS2SOCKS5_UDP_MAX_SESSIONS_PER_EGRESS", 512)
        self._udp_max_sessions_per_port = _env_int("SS2SOCKS5_UDP_MAX_SESSIONS_PER_PORT", 128)
        self._udp_max_creations = _env_int("SS2SOCKS5_UDP_MAX_CREATIONS", 256)
        self._udp_max_creations_per_egress = _env_int("SS2SOCKS5_UDP_MAX_CREATIONS_PER_EGRESS", 64)
        self._udp_max_creations_per_port = _env_int("SS2SOCKS5_UDP_MAX_CREATIONS_PER_PORT", 16)
        self._udp_pending_max_packets = _env_int("SS2SOCKS5_UDP_PENDING_MAX_PACKETS", 8)
        self._udp_pending_max_bytes = _env_int("SS2SOCKS5_UDP_PENDING_MAX_BYTES", 65536)
        self._udp_session_send_buffer_limit = _env_int("SS2SOCKS5_UDP_SESSION_SEND_BUFFER_LIMIT", 262144)
        self._udp_server_send_buffer_limit = _env_int("SS2SOCKS5_UDP_SERVER_SEND_BUFFER_LIMIT", 1048576)
        self._udp_cleanup_task: asyncio.Task | None = None
        self._udp_in_flight = 0
        self._udp_max_in_flight = _env_int(
            "SS2SOCKS5_UDP_MAX_IN_FLIGHT",
            UDP_MAX_IN_FLIGHT,
        )
        self._udp_in_flight_by_egress: Counter[str] = Counter()
        self._udp_max_in_flight_per_egress = min(
            _env_int(
                "SS2SOCKS5_UDP_MAX_IN_FLIGHT_PER_EGRESS",
                max(1, self._udp_max_in_flight // 4),
            ),
            self._udp_max_in_flight,
        )
        self._udp_in_flight_by_port: Counter[int] = Counter()
        self._udp_max_in_flight_per_port = _env_int(
            "SS2SOCKS5_UDP_MAX_IN_FLIGHT_PER_PORT", max(1, self._udp_max_in_flight // 8),
        )
        self._udp_in_flight_by_client: Counter[tuple[int, tuple[str, int]]] = Counter()
        self._udp_max_in_flight_per_client = min(
            _env_int(
                "SS2SOCKS5_UDP_MAX_IN_FLIGHT_PER_CLIENT",
                max(1, self._udp_max_in_flight // 16),
            ),
            self._udp_max_in_flight,
        )
        self._limited_log = RateLimitedLogger(interval_seconds=5.0, logger=LOG)
        self._log_successful_tcp = _env_bool(
            "SS2SOCKS5_LOG_SUCCESSFUL_TCP",
            False,
        )
        self.stats = RuntimeStats()
        self._traffic_epochs = {id_: object() for id_ in config.direct_egresses | config.socks5_egresses}

    def runtime_gauges(self) -> dict[str, int | dict[str, int]]:
        return {
            "tcp_connecting": self._tcp_connecting,
            "udp_in_flight": self._udp_in_flight,
            "udp_creations_active": len(self._udp_session_creations),
            "dns": self.resolver.snapshot(),
        }

    async def start(self) -> None:
        ss = self.config.shadowsocks
        defaults = self.config.proxy_defaults
        loop = asyncio.get_running_loop()
        try:
            udp_host, _ = await self.resolver.resolve_udp_ipv4(
                ss.listen_host, 0, timeout=defaults.connect_timeout_seconds, scope="monitor",
            )
            tcp_addrs = await self.resolver.resolve(
                ss.listen_host, 0, socket.SOCK_STREAM, family=socket.AF_INET,
                timeout=defaults.connect_timeout_seconds, scope="monitor",
            )
            tcp_hosts = list(dict.fromkeys(addr[0] for _, _, _, _, addr in tcp_addrs))
            for listen_port in ss.listen_ports:
                server = await asyncio.start_server(
                    lambda reader, writer, port=listen_port: self._schedule_client(
                        reader,
                        writer,
                        port,
                    ),
                    host=tcp_hosts,
                    port=listen_port,
                    family=socket.AF_INET,
                    backlog=defaults.listen_backlog,
                )
                self._servers.append(server)
                udp_transport, _protocol = await create_udp_datagram_endpoint(
                    loop,
                    lambda port=listen_port: ShadowsocksUDPServerProtocol(self, port),
                    (udp_host, listen_port),
                )
                self._udp_transports[listen_port] = udp_transport
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise
        self._accepting = True
        self._udp_cleanup_task = asyncio.create_task(self._cleanup_udp_sessions())
        self.stats.start()

        LOG.info(
            "Shadowsocks TCP/UDP listening on %s:%s",
            ss.listen_host,
            port_range_label(ss.listen_port_start, ss.listen_port_end),
        )

    async def close(self) -> None:
        self._accepting = False
        for transport in self._udp_transports.values():
            transport.close()
        self._udp_transports.clear()
        for server in self._servers:
            server.close()
        tasks = self._tcp_tasks | self._udp_tasks
        if self._udp_cleanup_task is not None:
            tasks.add(self._udp_cleanup_task)
            self._udp_cleanup_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_udp_sessions()
        for server in self._servers:
            await server.wait_closed()
        self._servers.clear()
        await self.stats.stop()
        if self._owns_resolver:
            self.resolver.close()

    async def update_runtime_state(
        self, new_config: GatewayRuntimeConfig, new_snapshot: PortRouteSnapshot,
    ) -> None:
        old_ss, new_ss = self.config.shadowsocks, new_config.shadowsocks
        if (old_ss.method, old_ss.password) != (new_ss.method, new_ss.password):
            self._shadowsocks_key = derive_shadowsocks_key(new_ss.method, new_ss.password)
            for session in self._udp_sessions.values():
                session._shadowsocks_key = self._shadowsocks_key
        changed_ports = diff_changed_ports(self.snapshot, new_snapshot)
        before = self.config.direct_egresses | self.config.socks5_egresses
        after = new_config.direct_egresses | new_config.socks5_egresses
        for id_, egress in before.items():
            if id_ not in after or endpoint_fingerprint(egress) != endpoint_fingerprint(after[id_]):
                self.stats.reset_egress_traffic(id_)
                del self._traffic_epochs[id_]
        for id_ in after.keys() - self._traffic_epochs.keys():
            self._traffic_epochs[id_] = object()
        self.config = new_config
        self.snapshot = new_snapshot
        if changed_ports:
            await self._close_udp_sessions(changed_ports)

    def _schedule_client(self, reader, writer, listen_port: int) -> None:
        if not self._accepting:
            writer.transport.abort()
            return
        if len(self._tcp_tasks) >= self._tcp_max_connections:
            self._reject_tcp(writer, listen_port, "limit_global")
            return
        if self._tcp_active_by_port[listen_port] >= self._tcp_max_connections_per_port:
            self._reject_tcp(writer, listen_port, "limit_port")
            return
        self._tcp_active_by_port[listen_port] += 1
        task = asyncio.create_task(self._handle_client(reader, writer, listen_port))
        self._tcp_tasks.add(task)

        def release(done: asyncio.Task) -> None:
            self._tcp_tasks.discard(done)
            decrement_counter(self._tcp_active_by_port, listen_port)
            # Cancellation can happen before the handler enters its try block.
            if not writer.is_closing():
                writer.transport.abort()

        task.add_done_callback(release)

    def _reject_tcp(self, writer: asyncio.StreamWriter, listen_port: int, reason: str) -> None:
        # No application data was written. Abort schedules transport cleanup without another task.
        writer.transport.abort()
        self.stats.increment(f"tcp.rejected.{reason}")
        self._limited_log.info(
            ("tcp_rejected", reason, listen_port),
            "rejecting Shadowsocks client on SS port %s: %s", listen_port, reason,
        )

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        listen_port: int,
    ) -> None:
        peer = writer.get_extra_info("peername")
        upstream_writer: asyncio.StreamWriter | None = None
        defaults = self.config.proxy_defaults
        egress = self._egress_for_port(listen_port)
        if egress is None:
            self.stats.increment("tcp.rejected.no_egress")
            self._limited_log.info(
                "tcp_no_egress",
                "rejecting Shadowsocks client %s on SS port %s: no enabled egress",
                peer,
                listen_port,
            )
            await wait_closed(writer)
            return
        if self._tcp_connecting >= self._tcp_max_connecting:
            self._reject_tcp(writer, listen_port, "connecting_global")
            return
        if self._tcp_connecting_by_port[listen_port] >= self._tcp_max_connecting_per_port:
            self._reject_tcp(writer, listen_port, "connecting_port")
            return
        egress_index = egress.id
        traffic_epoch = self._traffic_epochs[egress_index]
        configure_tcp_writer(writer)
        ss_reader = ShadowsocksStreamReader(reader, self._shadowsocks_key)
        ss_writer = ShadowsocksStreamWriter(writer, self._shadowsocks_key)
        loop = asyncio.get_running_loop()
        self.stats.tcp_started(egress_index)
        result = "closed"
        target_host = ""
        target_port = 0
        connecting = True
        self._tcp_connecting += 1
        self._tcp_connecting_by_port[listen_port] += 1

        try:
            handshake_started_at = loop.time()
            try:
                target_host, target_port = await asyncio.wait_for(
                    read_target(ss_reader),
                    timeout=defaults.connect_timeout_seconds,
                )
            except asyncio.TimeoutError:
                result = "handshake_timeout"
                self._limited_log.info(
                    f"tcp_handshake_timeout:{listen_port}:{egress.id}",
                    "tcp handshake timeout client=%s listen_port=%s egress=%s "
                    "timeout_seconds=%s",
                    peer,
                    listen_port,
                    egress_label(egress),
                    defaults.connect_timeout_seconds,
                )
                return
            handshake_ms = (loop.time() - handshake_started_at) * 1000
            self.stats.observe(
                "tcp.handshake_ms",
                handshake_ms,
                egress_index=egress_index,
            )
            self.stats.log_slow(
                "tcp_handshake",
                handshake_ms,
                peer=str(peer),
                listen_port=listen_port,
                egress=egress_label(egress),
            )
            blocked_reason = blocked_target_reason(
                self.config.request_filter,
                target_host,
            )
            if blocked_reason is not None:
                result = "blocked"
                LOG.debug(
                    "tcp target blocked client=%s listen_port=%s target=%s "
                    "egress=%s reason=%s",
                    peer,
                    listen_port,
                    target_label(target_host, target_port),
                    egress_label(egress),
                    blocked_reason,
                )
                return
            upstream_reader, upstream_writer, connect_ms = await self._connect_tcp(
                egress, target_host, target_port, defaults.connect_timeout_seconds, traffic_epoch, listen_port,
            )
            self.stats.observe("tcp.connect_ms", connect_ms, egress_index=egress_index)
            self.stats.log_slow(
                "tcp_connect",
                connect_ms,
                peer=str(peer),
                listen_port=listen_port,
                target=target_label(target_host, target_port),
                egress=egress_label(egress),
            )
            self.stats.tcp_connected(egress_index)
            configure_tcp_writer(upstream_writer)
            if self._log_successful_tcp:
                LOG.debug(
                    "client %s on SS port %s connected to %s via %s",
                    peer,
                    listen_port,
                    target_label(target_host, target_port),
                    egress_label(egress),
                )
            self._release_tcp_connecting(listen_port)
            connecting = False
            relay_started_at = loop.time()
            to_upstream, to_client = _PipeState(), _PipeState()
            try:
                result = await relay(
                    ss_reader, ss_writer, upstream_reader, upstream_writer,
                    defaults.idle_timeout_seconds, self._tcp_write_timeout_seconds,
                    to_upstream, to_client, yield_frames=self._tcp_fair_yield_frames,
                    yield_bytes=self._tcp_fair_yield_bytes,
                )
            finally:
                self.stats.observe("tcp.relay_duration_ms", (loop.time() - relay_started_at) * 1000,
                                   egress_index=egress_index)
                self.stats.add_bytes("tcp.client_to_upstream_bytes", to_upstream.bytes_copied,
                                     egress_index=egress_index)
                self.stats.add_bytes("tcp.upstream_to_client_bytes", to_client.bytes_copied,
                                     egress_index=egress_index)
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except (asyncio.IncompleteReadError, ShadowsocksError) as exc:
            result = "invalid"
            self._limited_log.info(
                f"tcp_invalid:{listen_port}:{egress.id}",
                "invalid Shadowsocks TCP client=%s listen_port=%s target=%s "
                "egress=%s error=%s",
                peer,
                listen_port,
                target_label_or_unknown(target_host, target_port),
                egress_label(egress),
                format_exception(exc),
            )
        except (OSError, TimeoutError, Socks5UpstreamError) as exc:
            result = "upstream_failure"
            self._limited_log.info(
                f"tcp_upstream_failure:{listen_port}:{egress.id}",
                "tcp upstream failure client=%s listen_port=%s target=%s "
                "egress=%s connect_timeout_seconds=%s idle_timeout_seconds=%s "
                "error=%s",
                peer,
                listen_port,
                target_label_or_unknown(target_host, target_port),
                egress_label(egress),
                defaults.connect_timeout_seconds,
                defaults.idle_timeout_seconds,
                format_exception(exc),
            )
        except Exception:
            result = "unexpected_error"
            LOG.exception(
                "unexpected ss2socks5 error client=%s listen_port=%s target=%s "
                "egress=%s",
                peer,
                listen_port,
                target_label_or_unknown(target_host, target_port),
                egress_label(egress),
            )
        finally:
            if connecting:
                self._release_tcp_connecting(listen_port)
            self.stats.tcp_finished(egress_index, result)
            if upstream_writer is None:
                await ss_writer.wait_closed()
            else:
                await asyncio.gather(wait_closed(upstream_writer), ss_writer.wait_closed())

    def _release_tcp_connecting(self, listen_port: int) -> None:
        self._tcp_connecting -= 1
        decrement_counter(self._tcp_connecting_by_port, listen_port)

    async def _connect_tcp(
        self, egress: EgressConfig, host: str, port: int, timeout: float, traffic_epoch: object, listen_port: int,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, float]:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        result = connect_ms = None
        try:
            reader, writer = await connect_via_egress(
                egress, host, port, timeout, resolver=self.resolver, scope=listen_port,
            )
        except TimeoutError:
            result = "timeout"
            raise
        except asyncio.IncompleteReadError as exc:
            result = "error"
            raise Socks5UpstreamError("incomplete SOCKS5 upstream reply") from exc
        except (OSError, Socks5UpstreamError):
            result = "error"
            raise
        else:
            result = "ok"
            connect_ms = (loop.time() - started_at) * 1000
            return reader, writer, connect_ms
        finally:
            if result is not None and traffic_epoch is self._traffic_epochs.get(egress.id):
                self.stats.record_tcp_connect(egress.id, result, connect_ms)

    def _egress_for_port(self, listen_port: int) -> EgressConfig | None:
        route = self.snapshot.route_for_port(listen_port)
        return route.active_egress if route else None

    def schedule_udp_datagram(
        self,
        data: bytes,
        client_addr: tuple[str, int],
        listen_port: int,
        server_transport: asyncio.DatagramTransport,
    ) -> None:
        if not self._accepting:
            return
        egress = self._egress_for_port(listen_port)
        if egress is None:
            self.stats.increment("udp.failed.no_egress")
            self._limited_log.info(
                "udp_no_egress",
                "dropping UDP packet from %s on SS port %s: no enabled egress",
                client_addr,
                listen_port,
            )
            return
        egress_index = egress.id
        self.stats.udp_received(egress_index)
        key_material = self._shadowsocks_key
        min_packet_size = key_material.spec.salt_size + TAG_SIZE
        if len(data) < min_packet_size:
            self.stats.udp_failed(egress_index, "invalid_short")
            return
        try:
            plaintext = decrypt_udp_packet(data, key_material)
            packet = _UDPPacket(plaintext, *parse_target_from_bytes(plaintext))
        except (ShadowsocksError, UnicodeError) as exc:
            self.stats.udp_failed(egress_index, "invalid")
            self._limited_log.info(
                ("udp_invalid", listen_port, egress_index),
                "invalid Shadowsocks UDP client=%s listen_port=%s egress=%s packet_bytes=%s error=%s",
                client_addr, listen_port, egress_label(egress), len(data), format_exception(exc),
            )
            return
        if blocked_target_reason(self.config.request_filter, packet.host) is not None:
            self.stats.udp_failed(egress_index, "blocked")
            return
        key = (listen_port, client_addr, egress_signature(egress))
        if not self._current_udp_route(key, server_transport):
            return
        session = self._udp_sessions.get(key)
        if session is not None:
            if not self._send_udp_if_ready(key, session, packet) and self._acquire_udp_packet(key, session.egress_index):
                task = asyncio.create_task(self._handle_udp_datagram(key, session, packet))
                self._udp_tasks.add(task)

                def done(task: asyncio.Task) -> None:
                    self._udp_tasks.remove(task)
                    self._release_udp_packet(key, session.egress_index)
                    self._log_udp_task_error(task)

                task.add_done_callback(done)
            return

        failure = self._udp_session_failures.get(key)
        if failure is not None and asyncio.get_running_loop().time() < failure[0]:
            self._udp_upstream_failure(key, egress_index, f"recent UDP session creation failed: {failure[1]}")
            return
        creation = self._udp_session_creations.get(key)
        if creation is not None:
            egress_index = creation.egress
        if creation is not None and len(creation.packets) >= self._udp_pending_max_packets:
            self._drop_udp_busy(key, egress_index, "pending_packets")
            return
        if len(data) + (creation.size if creation is not None else 0) > self._udp_pending_max_bytes:
            self._drop_udp_busy(key, egress_index, "pending_bytes")
            return
        if creation is None:
            # Reserve a resident slot before opening sockets so concurrent
            # creations cannot overcommit the session limits on completion.
            for reason, sessions, creations, session_limit, creation_limit in (
                ("global", len(self._udp_sessions), len(self._udp_session_creations),
                 self._udp_max_sessions, self._udp_max_creations),
                ("egress", self._udp_sessions_by_egress[egress_index], self._udp_creations_by_egress[egress_index],
                 self._udp_max_sessions_per_egress, self._udp_max_creations_per_egress),
                ("port", self._udp_sessions_by_port[listen_port], self._udp_creations_by_port[listen_port],
                 self._udp_max_sessions_per_port, self._udp_max_creations_per_port),
            ):
                if sessions + creations >= session_limit:
                    self._drop_udp(key, egress_index, f"session_limit_{reason}")
                    return
                if creations >= creation_limit:
                    self._drop_udp_busy(key, egress_index, f"creation_{reason}")
                    return
        if not self._acquire_udp_packet(key, egress_index):
            return
        if creation is None:
            creation = _UDPCreation(egress_index)
            creation.task = asyncio.create_task(self._publish_udp_session(key, server_transport, egress, creation))
            self._udp_session_creations[key] = creation
            self._udp_creations_by_port[listen_port] += 1
            self._udp_creations_by_egress[egress_index] += 1
            # A task cancelled before it starts still owns pending packets.
            creation.task.add_done_callback(
                lambda done: self._finish_udp_creation(key, creation, done),
            )
        creation.packets.append(packet)
        creation.size += len(data)

    def _current_udp_route(self, key: UDPKey, transport: asyncio.DatagramTransport) -> bool:
        return (
            self._accepting and self._udp_transports.get(key[0]) is transport
            and not transport.is_closing() and egress_signature(self._egress_for_port(key[0])) == key[2]
        )

    def _acquire_udp_packet(self, key: UDPKey, egress: str) -> bool:
        listen_port, client_addr, _ = key
        client = (listen_port, client_addr)
        for reason, count, limit in (
            ("global", self._udp_in_flight, self._udp_max_in_flight),
            ("egress", self._udp_in_flight_by_egress[egress], self._udp_max_in_flight_per_egress),
            ("port", self._udp_in_flight_by_port[listen_port], self._udp_max_in_flight_per_port),
            ("client", self._udp_in_flight_by_client[client], self._udp_max_in_flight_per_client),
        ):
            if count >= limit:
                self._drop_udp_busy(key, egress, reason)
                return False
        self._udp_in_flight += 1
        self._udp_in_flight_by_egress[egress] += 1
        self._udp_in_flight_by_port[listen_port] += 1
        self._udp_in_flight_by_client[client] += 1
        return True

    def _release_udp_packet(self, key: UDPKey, egress: str) -> None:
        self._udp_in_flight -= 1
        decrement_counter(self._udp_in_flight_by_egress, egress)
        decrement_counter(self._udp_in_flight_by_port, key[0])
        decrement_counter(self._udp_in_flight_by_client, key[:2])

    def _drop_udp_busy(self, key: UDPKey, egress: str, reason: str) -> None:
        self.stats.udp_failed(egress, "busy")
        self.stats.increment("udp.dropped.busy", egress_index=egress)
        self._drop_udp(key, egress, f"busy_{reason}")

    def _drop_udp(self, key: UDPKey, egress: str, reason: str) -> None:
        self.stats.increment(f"udp.dropped.{reason}", egress_index=egress)
        self._limited_log.info(
            ("udp_drop", reason, egress, key[0]), "dropping UDP packet client=%s listen_port=%s egress=%s: %s",
            key[1], key[0], egress, reason,
        )

    def _udp_upstream_failure(self, key: UDPKey, egress: str, error: str) -> None:
        self.stats.udp_failed(egress, "upstream_failure")
        self._limited_log.info(
            ("udp_upstream_failure", key[0], egress), "UDP upstream failure client=%s listen_port=%s egress=%s: %s",
            key[1], key[0], egress, error,
        )

    def _send_udp_if_ready(self, key: UDPKey, session: UDPRelaySession, packet: _UDPPacket) -> bool:
        if self._udp_sessions.get(key) is not session or not self._current_udp_route(key, session.server_transport):
            return True
        try:
            address = session.relay_addr if isinstance(session, Socks5UDPRelaySession) else (
                self.resolver.cached_udp_ipv4(packet.host, packet.port)
            )
            if address is None:
                return False
            session.send_ready(packet, address)
        except UDP_UPSTREAM_ERRORS as exc:
            self._udp_upstream_failure(key, session.egress_index, format_exception(exc))
        return True

    async def _handle_udp_datagram(self, key: UDPKey, session: UDPRelaySession, packet: _UDPPacket) -> None:
        try:
            address = await self.resolver.resolve_udp_ipv4(
                packet.host, packet.port, timeout=self.config.proxy_defaults.connect_timeout_seconds, scope=key[0],
            )
            if self._udp_sessions.get(key) is session and self._current_udp_route(key, session.server_transport):
                session.send_ready(packet, address)
        except UDP_UPSTREAM_ERRORS as exc:
            self._udp_upstream_failure(key, session.egress_index, format_exception(exc))

    async def _publish_udp_session(self, key, server_transport, egress, creation) -> None:
        try:
            session = await self._create_udp_session(key, server_transport, egress)
        except UDP_UPSTREAM_ERRORS as exc:
            if self._current_udp_route(key, server_transport):
                reason = format_exception(exc)
                retry_at = asyncio.get_running_loop().time() + UDP_SESSION_FAILURE_BACKOFF_SECONDS
                self._udp_session_failures[key] = (retry_at, reason)
                for _ in creation.packets:
                    self._udp_upstream_failure(key, egress.id, reason)
            return
        if not self._current_udp_route(key, server_transport):
            await session.close()
            return
        self._udp_sessions[key] = session
        self._udp_sessions_by_port[key[0]] += 1
        self._udp_sessions_by_egress[egress.id] += 1
        self._udp_session_failures.pop(key, None)
        self.stats.udp_session_opened(egress.id)
        if isinstance(session, Socks5UDPRelaySession):
            session.watch_control(lambda: self._remove_udp_session(key, session))
        self._release_udp_creation(key, creation)
        self._udp_tasks.add(creation.task)
        for packet in creation.packets:
            if not self._send_udp_if_ready(key, session, packet):
                await self._handle_udp_datagram(key, session, packet)

    def _release_udp_creation(self, key: UDPKey, creation: _UDPCreation) -> None:
        if self._udp_session_creations.get(key) is creation:
            del self._udp_session_creations[key]
            decrement_counter(self._udp_creations_by_port, key[0])
            decrement_counter(self._udp_creations_by_egress, creation.egress)

    def _finish_udp_creation(self, key: UDPKey, creation: _UDPCreation, task: asyncio.Task) -> None:
        self._udp_tasks.discard(task)
        self._release_udp_creation(key, creation)
        for _ in creation.packets:
            self._release_udp_packet(key, creation.egress)
        self._log_udp_task_error(task)

    @staticmethod
    def _log_udp_task_error(task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            LOG.error("unexpected error in UDP task", exc_info=error)

    def _remove_udp_session(self, key: UDPKey, session: UDPRelaySession) -> None:
        if self._udp_sessions.get(key) is session:
            del self._udp_sessions[key]
            decrement_counter(self._udp_sessions_by_port, key[0])
            decrement_counter(self._udp_sessions_by_egress, session.egress_index)
            self.stats.udp_session_closed(session.egress_index)

    async def _create_udp_session(
        self,
        key: UDPKey,
        server_transport: asyncio.DatagramTransport,
        egress: EgressConfig,
    ) -> UDPRelaySession:
        started_at = asyncio.get_running_loop().time()
        timeout = self.config.proxy_defaults.connect_timeout_seconds
        async with asyncio.timeout(timeout):
            if isinstance(egress, DirectEgressConfig):
                session = await DirectUDPRelaySession.create(self, key, server_transport, egress, timeout)
            else:
                session = await Socks5UDPRelaySession.create(self, key, server_transport, egress, started_at + timeout)
        create_ms = (asyncio.get_running_loop().time() - started_at) * 1000
        self._record_udp_session_create(egress, create_ms, key[1])
        return session

    def _record_udp_session_create(
        self,
        egress: EgressConfig,
        create_ms: float,
        client_addr: tuple[str, int],
    ) -> None:
        self.stats.observe(
            "udp.session_create_ms",
            create_ms,
            egress_index=egress.id,
        )
        self.stats.log_slow(
            "udp_session_create",
            create_ms,
            client=str(client_addr),
            egress=egress_label(egress),
        )

    async def _cleanup_udp_sessions(self) -> None:
        while True:
            await asyncio.sleep(UDP_CLEANUP_INTERVAL_SECONDS)
            try:
                now = asyncio.get_running_loop().time()
                expired = [
                    (key, session) for key, session in self._udp_sessions.items()
                    if now - session.last_used > self.config.proxy_defaults.idle_timeout_seconds
                ]
                for key, session in expired:
                    self._remove_udp_session(key, session)
                for key, (retry_at, _) in tuple(self._udp_session_failures.items()):
                    if now >= retry_at:
                        del self._udp_session_failures[key]
                await self._close_udp_relays(session for _, session in expired)
            except Exception:
                LOG.exception("UDP session cleanup failed")

    async def _close_udp_sessions(self, ports: set[int] | None = None) -> None:
        sessions = []
        creations = []
        for key, session in tuple(self._udp_sessions.items()):
            if ports is None or key[0] in ports:
                self._remove_udp_session(key, session)
                sessions.append(session)
        for key, creation in tuple(self._udp_session_creations.items()):
            if ports is None or key[0] in ports:
                creation.task.cancel()
                creations.append(creation.task)
        for key in tuple(self._udp_session_failures):
            if ports is None or key[0] in ports:
                del self._udp_session_failures[key]
        try:
            await self._close_udp_relays(sessions)
        finally:
            await asyncio.gather(*creations, return_exceptions=True)

    async def _close_udp_relays(self, sessions) -> None:
        outcomes = await asyncio.gather(*(session.close() for session in sessions), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                LOG.error("failed to close UDP session", exc_info=outcome)


class ShadowsocksUDPServerProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: SS2Socks5Server, listen_port: int):
        self.server = server
        self.listen_port = listen_port
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr) -> None:
        if self.transport is None:
            return
        client_addr = normalize_udp_addr(addr)
        if client_addr is None:
            return
        self.server.schedule_udp_datagram(
            data,
            client_addr,
            self.listen_port,
            self.transport,
        )

    def error_received(self, exc: Exception) -> None:
        self.server._limited_log.info(
            ("udp_socket_error", self.listen_port), "Shadowsocks UDP socket error on port %s: %s", self.listen_port, exc,
        )


class UDPRelaySession:
    def __init__(
        self, server: SS2Socks5Server, key: UDPKey, transport: asyncio.DatagramTransport,
        server_transport: asyncio.DatagramTransport, egress_index: str,
    ) -> None:
        self.server = server
        self.key = key
        self.transport = transport
        self.server_transport = server_transport
        self._shadowsocks_key = server._shadowsocks_key
        self._egress_index = egress_index
        self._last_used = asyncio.get_running_loop().time()

    @property
    def egress_index(self) -> str:
        return self._egress_index

    @property
    def last_used(self) -> float:
        return self._last_used

    def send_ready(self, packet: _UDPPacket, addr: tuple[str, int]) -> None:
        raise NotImplementedError

    def _send_upstream(self, payload: bytes, addr: tuple[str, int]) -> None:
        if not self._can_send(self.transport, self.server._udp_session_send_buffer_limit, "send_buffer_upstream"):
            return
        self.transport.sendto(payload, addr)
        self.server.stats.udp_forwarded(self.egress_index)

    def _send_client(self, plaintext: bytes) -> None:
        transport = self.server_transport
        if self._can_send(transport, self.server._udp_server_send_buffer_limit, "send_buffer_client"):
            transport.sendto(encrypt_udp_packet(plaintext, self._shadowsocks_key), self.key[1])

    def _can_send(self, transport: asyncio.DatagramTransport, limit: int, drop_reason: str) -> bool:
        self._last_used = asyncio.get_running_loop().time()
        if transport.is_closing() or transport.get_write_buffer_size() >= limit:
            self.server._drop_udp(self.key, self.egress_index, drop_reason)
            return False
        return True

    async def close(self) -> None:
        self.transport.close()


class DirectUDPRelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, session: DirectUDPRelaySession | None = None):
        self.session = session

    def datagram_received(self, data: bytes, addr) -> None:
        if self.session is None:
            return
        upstream_addr = normalize_udp_addr(addr)
        if upstream_addr is None:
            return
        self.session.handle_response(data, upstream_addr)

    def error_received(self, exc: Exception) -> None:
        egress = self.session.egress_index if self.session is not None else None
        _UDP_RELAY_LOG.info(("direct_udp_socket_error", egress), "direct UDP relay socket error: %s", exc)


class DirectUDPRelaySession(UDPRelaySession):
    @classmethod
    async def create(
        cls, server: SS2Socks5Server, key: UDPKey, server_transport: asyncio.DatagramTransport,
        egress: DirectEgressConfig, timeout: float,
    ) -> DirectUDPRelaySession:
        bind_addr = await server.resolver.resolve_udp_ipv4(egress.local_host, 0, timeout=timeout, scope=key[0])
        protocol = DirectUDPRelayProtocol()
        transport, _ = await create_udp_datagram_endpoint(asyncio.get_running_loop(), lambda: protocol, bind_addr)
        session = cls(server, key, transport, server_transport, egress.id)
        protocol.session = session
        return session

    def send_ready(self, packet: _UDPPacket, addr: tuple[str, int]) -> None:
        if payload := packet.plaintext[packet.offset:]:
            self._send_upstream(payload, addr)

    def handle_response(self, data: bytes, upstream_addr: tuple[str, int]) -> None:
        self._send_client(encode_target_address(*upstream_addr) + data)


class Socks5UDPRelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, session: Socks5UDPRelaySession | None = None):
        self.session = session

    def datagram_received(self, data: bytes, addr) -> None:
        if self.session is None:
            return
        relay_addr = normalize_udp_addr(addr)
        if relay_addr != self.session.relay_addr:
            return
        self.session.handle_response(data)

    def error_received(self, exc: Exception) -> None:
        egress = self.session.egress_index if self.session is not None else None
        _UDP_RELAY_LOG.info(("socks5_udp_socket_error", egress), "SOCKS5 UDP relay socket error: %s", exc)


class Socks5UDPRelaySession(UDPRelaySession):
    def __init__(
        self,
        server: SS2Socks5Server,
        key: UDPKey,
        transport: asyncio.DatagramTransport,
        server_transport: asyncio.DatagramTransport,
        egress_index: str,
        relay_addr: tuple[str, int],
        control_reader: asyncio.StreamReader,
        control_writer: asyncio.StreamWriter,
    ):
        super().__init__(server, key, transport, server_transport, egress_index)
        self.relay_addr = relay_addr
        self.control_reader = control_reader
        self.control_writer = control_writer
        self._control_task: asyncio.Task | None = None

    @classmethod
    async def create(
        cls, server: SS2Socks5Server, key: UDPKey, server_transport: asyncio.DatagramTransport,
        egress: UpstreamSocks5Config, deadline: float,
    ) -> Socks5UDPRelaySession:
        loop = asyncio.get_running_loop()
        association = None
        transport = None
        try:
            association = await udp_associate_via_socks5_until(
                egress, deadline, resolver=server.resolver, scope=key[0],
            )
            configure_tcp_writer(association.writer)
            relay_addr = await server.resolver.resolve_udp_ipv4(
                association.relay_host, association.relay_port, timeout=deadline - loop.time(), scope=key[0],
            )
            protocol = Socks5UDPRelayProtocol()
            transport, _ = await create_udp_datagram_endpoint(loop, lambda: protocol, ("0.0.0.0", 0))
            session = cls(
                server, key, transport, server_transport, egress.id, relay_addr, association.reader, association.writer,
            )
            protocol.session = session
            association = None
            transport = None
            return session
        finally:
            if transport is not None:
                transport.close()
            if association is not None:
                association.writer.close()
                await wait_closed(association.writer)

    def send_ready(self, packet: _UDPPacket, addr: tuple[str, int]) -> None:
        self._send_upstream(wrap_socks5_udp_payload(packet.plaintext), addr)

    def handle_response(self, data: bytes) -> None:
        try:
            shadowsocks_plaintext = unwrap_socks5_udp_payload(data)
            parse_target_from_bytes(shadowsocks_plaintext)
        except (ShadowsocksError, Socks5UpstreamError, UnicodeError) as exc:
            _UDP_RELAY_LOG.info(("socks5_udp_invalid_response", self.egress_index), "invalid SOCKS5 UDP response: %s", exc)
            return
        self._send_client(shadowsocks_plaintext)

    def watch_control(self, on_disconnect) -> None:
        self._control_task = asyncio.create_task(self._watch_control(on_disconnect))

    async def _watch_control(self, on_disconnect) -> None:
        try:
            while await self.control_reader.read(4096):
                pass
        except OSError as exc:
            LOG.debug("SOCKS5 UDP control connection lost: %s", exc)
        on_disconnect()
        await self.close()

    async def close(self) -> None:
        task = self._control_task
        self.transport.close()
        self.control_writer.close()
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await wait_closed(self.control_writer)


@dataclass
class _PipeState:
    bytes_copied: int = 0
    write_deadline: float | None = None


@dataclass
class _RelayActivity:
    last_active: float
    next_check: float = math.inf
    wake: asyncio.Event = field(default_factory=asyncio.Event)


async def relay(
    client_reader: ShadowsocksStreamReader,
    client_writer: ShadowsocksStreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
    idle_timeout_seconds: float,
    write_timeout_seconds: float,
    to_upstream: _PipeState,
    to_client: _PipeState,
    *,
    yield_frames: int = TCP_FAIR_YIELD_FRAMES,
    yield_bytes: int = TCP_FAIR_YIELD_BYTES,
) -> str:
    activity = _RelayActivity(asyncio.get_running_loop().time())
    write_timeout = min(idle_timeout_seconds, write_timeout_seconds)
    pipes = (
        asyncio.create_task(pipe(
            client_reader, upstream_writer, activity, write_timeout, to_upstream,
            yield_frames=yield_frames, yield_bytes=yield_bytes,
        )),
        asyncio.create_task(pipe(
            upstream_reader, client_writer, activity, write_timeout, to_client,
            yield_frames=yield_frames, yield_bytes=yield_bytes,
        )),
    )
    watchdog = asyncio.create_task(_watch_tcp_idle(activity, idle_timeout_seconds, to_upstream, to_client))
    pending = {*pipes, watchdog}
    try:
        while True:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            results = ["cancelled" if task.cancelled() else task.result() for task in pipes if task in done]
            for result in results:
                if result != "eof":
                    return result
            if pending <= {watchdog}:
                return "ok"
            if watchdog in done:
                return watchdog.result()
    finally:
        for task in (*pipes, watchdog):
            if not task.done():
                task.cancel()
        await asyncio.gather(*pipes, watchdog, return_exceptions=True)


async def _watch_tcp_idle(
    activity: _RelayActivity, idle_timeout: float, to_upstream: _PipeState, to_client: _PipeState,
) -> str:
    loop = asyncio.get_running_loop()
    while True:
        now = loop.time()
        idle_deadline = activity.last_active + idle_timeout
        write_deadline = min(
            to_upstream.write_deadline or math.inf, to_client.write_deadline or math.inf,
        )
        if write_deadline <= now:
            return "write_timeout"
        if idle_deadline <= now and write_deadline == math.inf:
            return "idle_timeout"
        # A pending write has its own bound, including when both deadlines coincide.
        activity.next_check = min(idle_deadline, write_deadline) if idle_deadline > now else write_deadline
        try:
            async with asyncio.timeout_at(activity.next_check):
                await activity.wake.wait()
        except TimeoutError:
            pass  # Recheck the live deadlines after the timer expires.
        activity.wake.clear()


async def pipe(
    reader, writer, activity: _RelayActivity, write_timeout: float, state: _PipeState, *,
    yield_frames: int = TCP_FAIR_YIELD_FRAMES, yield_bytes: int = TCP_FAIR_YIELD_BYTES,
) -> str:
    loop = asyncio.get_running_loop()
    burst_frames = burst_bytes = 0
    new_turn = True

    def mark_next_turn() -> None:
        nonlocal new_turn
        new_turn = True

    while True:
        try:
            data = await reader.read(RELAY_BUFFER_SIZE)
            if not data:
                return await finish_pipe_writer(writer, timeout=min(write_timeout, 2.0))
            activity.last_active = loop.time()
            writer.write(data)
            state.write_deadline = loop.time() + write_timeout
            # Only an earlier deadline needs to wake the watchdog. The hot path
            # sets no timer, even when reads and drains complete synchronously.
            if state.write_deadline < activity.next_check:
                activity.wake.set()
            try:
                await writer.drain()
            finally:
                state.write_deadline = None
        except PIPE_DISCONNECT_ERRORS:
            return "peer_reset"
        activity.last_active = loop.time()
        size = len(data)
        state.bytes_copied += size
        if new_turn:
            burst_frames = burst_bytes = 0
            new_turn = False
            # If read or drain suspends, this runs before the next frame finishes.
            loop.call_soon(mark_next_turn)
        burst_frames += 1
        burst_bytes += size
        if burst_frames >= yield_frames or burst_bytes >= yield_bytes:
            await asyncio.sleep(0)


async def finish_pipe_writer(writer, timeout: float) -> str:
    try:
        if not writer.can_write_eof():
            return "peer_reset"
        writer.write_eof()
        async with asyncio.timeout(timeout):
            await writer.drain()
    except TimeoutError:
        return "write_timeout"
    except (OSError, RuntimeError):
        return "peer_reset"
    return "eof"


def normalize_udp_addr(addr) -> tuple[str, int] | None:
    if not isinstance(addr, tuple) or len(addr) < 2:
        return None
    host, port = addr[0], addr[1]
    if not isinstance(host, str) or not isinstance(port, int):
        return None
    return host, port


async def create_udp_datagram_endpoint(loop, protocol_factory, local_addr, *, family=socket.AF_INET):
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        if sys.platform == "win32":
            # Unconnected Proactor reads may stop permanently on an ICMP reset.
            disable = ctypes.c_uint32(0)
            returned = ctypes.c_uint32()
            if _ws2_32.WSAIoctl(
                sock.fileno(), 0x9800000C, ctypes.byref(disable), ctypes.sizeof(disable),
                None, 0, ctypes.byref(returned), None, None,
            ) != 0:
                LOG.warning("could not disable SIO_UDP_CONNRESET: WSA error %s", _ws2_32.WSAGetLastError())
        sock.bind(local_addr)
        transport, protocol = await loop.create_datagram_endpoint(protocol_factory, sock=sock)
        return cast(asyncio.DatagramTransport, transport), protocol
    except (Exception, asyncio.CancelledError):
        sock.close()
        raise


async def resolve_udp_addr(
    host: str, port: int, *, resolver: AsyncDNSResolver | None = None, scope: object = None,
    timeout: float = math.inf,
) -> tuple[str, int]:
    dns = resolver if resolver is not None else AsyncDNSResolver()
    try:
        return await dns.resolve_udp_ipv4(host, port, timeout=timeout, scope=scope)
    finally:
        if resolver is None:
            dns.close()


async def connect_via_egress(
    egress: EgressConfig,
    target_host: str,
    target_port: int,
    timeout_seconds: float,
    *,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if isinstance(egress, DirectEgressConfig):
        return await open_resolved_connection(
            target_host, target_port, local_addr=direct_tcp_local_addr(egress.local_host),
            deadline=asyncio.get_running_loop().time() + timeout_seconds, resolver=resolver, scope=scope,
        )
    return await connect_via_socks5(
        egress,
        target_host,
        target_port,
        timeout_seconds,
        resolver=resolver, scope=scope,
    )


def configure_tcp_writer(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


def egress_label(egress: EgressConfig) -> str:
    if isinstance(egress, DirectEgressConfig):
        return f"#{egress.id} direct {egress.name} local={egress.local_host}"
    return f"#{egress.id} SOCKS5 {egress.name} {egress.host}:{egress.port}"


def direct_tcp_local_addr(local_host: str) -> tuple[str, int] | None:
    if local_host in {"", "0.0.0.0", "::"}:
        return None
    return local_host, 0


def port_range_label(start: int, end: int) -> str:
    return str(start) if start == end else f"{start}-{end}"


def blocked_target_reason(
    request_filter: RequestFilterConfig,
    host: str,
) -> str | None:
    if not request_filter.blocked_domains and not request_filter.blocked_ip_cidrs:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not request_filter.blocked_domain_set:
            return None
        domain = host.strip().lower().rstrip(".")
        try:
            domain = domain.encode("idna").decode("ascii").lower()
        except UnicodeError:
            # Preserve the existing comparison for domains IDNA cannot encode.
            pass
        while domain:
            if domain in request_filter.blocked_domain_set:
                return f"domain:{domain}"
            domain = domain.partition(".")[2]
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        for network in request_filter.blocked_ipv6_cidrs:
            if ip in network:
                return f"ip_cidr:{network}"
        ip = ip.ipv4_mapped
    if ip is not None:
        for network in request_filter.blocked_ipv4_cidrs:
            if ip in network:
                return f"ip_cidr:{network}"
    return None


def target_label_or_unknown(host: str, port: int) -> str:
    if not host or port <= 0:
        return "<unknown>"
    return target_label(host, port)


def target_label(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def format_exception(exc: BaseException) -> str:
    message = str(exc)
    if not message:
        return type(exc).__name__
    return f"{type(exc).__name__}: {message}"


def decrement_counter(counter: Counter, key) -> None:
    value = counter.get(key, 0)
    if value <= 1:
        counter.pop(key, None)
        return
    counter[key] = value - 1


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _tcp_write_timeout_from_env() -> float:
    try:
        seconds = float(os.environ.get("SS2SOCKS5_TCP_WRITE_TIMEOUT_SECONDS", "30.0"))
    except ValueError:
        return 30.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 30.0


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "off"}
