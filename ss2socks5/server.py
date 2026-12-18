from __future__ import annotations

import asyncio
from collections import Counter
import ipaddress
import logging
import os
import socket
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
from .shadowsocks import ShadowsocksError
from .shadowsocks import ShadowsocksStreamReader
from .shadowsocks import ShadowsocksStreamWriter
from .shadowsocks import TAG_SIZE
from .shadowsocks import cipher_spec
from .shadowsocks import decrypt_udp_packet
from .shadowsocks import encode_target_address
from .shadowsocks import encrypt_udp_packet
from .shadowsocks import parse_target_from_bytes
from .shadowsocks import read_target
from .runtime_stats import RuntimeStats
from .socks5_client import Socks5UpstreamError
from .socks5_client import connect_via_socks5
from .socks5_client import udp_associate_via_socks5
from .socks5_client import unwrap_socks5_udp_payload
from .socks5_client import wrap_socks5_udp_payload


LOG = logging.getLogger(__name__)
RELAY_BUFFER_SIZE = 65536
UDP_CLEANUP_INTERVAL_SECONDS = 30
UDP_SESSION_FAILURE_BACKOFF_SECONDS = 5
UDP_MAX_IN_FLIGHT = 4096
PIPE_DISCONNECT_ERRORS = (
    asyncio.IncompleteReadError,
    BrokenPipeError,
    ConnectionError,
    OSError,
    TimeoutError,
)


class SS2Socks5Server:
    def __init__(self, config: GatewayRuntimeConfig, snapshot: PortRouteSnapshot | None = None):
        self.config = config
        self.snapshot = snapshot if snapshot is not None else build_port_route_snapshot(config, set())
        self._accepting = False
        self._tcp_tasks: set[asyncio.Task] = set()
        self._udp_tasks: set[asyncio.Task] = set()
        self._servers: list[asyncio.AbstractServer] = []
        self._udp_transports: list[asyncio.DatagramTransport] = []
        self._udp_sessions: dict[
            tuple[int, tuple[str, int], tuple], UDPRelaySession
        ] = {}
        self._udp_session_creations: dict[
            tuple[int, tuple[str, int], tuple], asyncio.Task[UDPRelaySession]
        ] = {}
        self._udp_session_failures: dict[
            tuple[int, tuple[str, int], tuple], tuple[float, str]
        ] = {}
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
        self._udp_in_flight_by_client: Counter[tuple[str, int]] = Counter()
        self._udp_max_in_flight_per_client = min(
            _env_int(
                "SS2SOCKS5_UDP_MAX_IN_FLIGHT_PER_CLIENT",
                max(1, self._udp_max_in_flight // 16),
            ),
            self._udp_max_in_flight,
        )
        self._limited_log = RateLimitedLogger(interval_seconds=5.0)
        self._log_successful_tcp = _env_bool(
            "SS2SOCKS5_LOG_SUCCESSFUL_TCP",
            False,
        )
        self.stats = RuntimeStats()
        self._traffic_epochs = {id_: object() for id_ in config.direct_egresses | config.socks5_egresses}

    async def start(self) -> None:
        ss = self.config.shadowsocks
        defaults = self.config.proxy_defaults
        loop = asyncio.get_running_loop()
        try:
            for listen_port in ss.listen_ports:
                server = await asyncio.start_server(
                    lambda reader, writer, port=listen_port: self._schedule_client(
                        reader,
                        writer,
                        port,
                    ),
                    host=ss.listen_host,
                    port=listen_port,
                    family=socket.AF_INET,
                    backlog=defaults.listen_backlog,
                )
                self._servers.append(server)
                udp_transport, _protocol = await loop.create_datagram_endpoint(
                    lambda port=listen_port: ShadowsocksUDPServerProtocol(self, port),
                    local_addr=(ss.listen_host, listen_port),
                    family=socket.AF_INET,
                )
                self._udp_transports.append(
                    cast(asyncio.DatagramTransport, udp_transport)
                )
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
        for transport in self._udp_transports:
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

    async def update_runtime_state(
        self, new_config: GatewayRuntimeConfig, new_snapshot: PortRouteSnapshot,
    ) -> None:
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
            writer.close()
            return
        task = asyncio.create_task(self._handle_client(reader, writer, listen_port))
        self._tcp_tasks.add(task)
        task.add_done_callback(self._tcp_tasks.discard)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        listen_port: int,
    ) -> None:
        peer = writer.get_extra_info("peername")
        upstream_writer: asyncio.StreamWriter | None = None
        ss = self.config.shadowsocks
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
            writer.close()
            await wait_closed(writer)
            return
        egress_index = egress.id
        traffic_epoch = self._traffic_epochs[egress_index]
        configure_tcp_writer(writer)
        ss_reader = ShadowsocksStreamReader(reader, ss.method, ss.password)
        ss_writer = ShadowsocksStreamWriter(writer, ss.method, ss.password)
        loop = asyncio.get_running_loop()
        self.stats.tcp_started(egress_index)
        result = "closed"
        target_host = ""
        target_port = 0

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
            connect_started_at = loop.time()
            connect_result = connect_ms = None
            try:
                upstream_reader, upstream_writer = await connect_via_egress(
                    egress, target_host, target_port, defaults.connect_timeout_seconds,
                )
            except TimeoutError:
                connect_result = "timeout"
                raise
            except asyncio.IncompleteReadError as exc:
                connect_result = "error"
                raise Socks5UpstreamError("incomplete SOCKS5 upstream reply") from exc
            except (OSError, Socks5UpstreamError):
                connect_result = "error"
                raise
            else:
                connect_result = "ok"
                connect_ms = (loop.time() - connect_started_at) * 1000
            finally:
                if connect_result is not None and traffic_epoch is self._traffic_epochs.get(egress_index):
                    if connect_result == "ok":
                        self.stats.record_tcp_connect(egress_index, connect_result, connect_ms)
                    else:
                        self.stats.record_tcp_connect(egress_index, connect_result)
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
            relay_started_at = loop.time()
            client_to_upstream_bytes, upstream_to_client_bytes = await relay(
                ss_reader,
                ss_writer,
                upstream_reader,
                upstream_writer,
                defaults.idle_timeout_seconds,
            )
            result = "ok"
            self.stats.observe(
                "tcp.relay_duration_ms",
                (loop.time() - relay_started_at) * 1000,
                egress_index=egress_index,
            )
            self.stats.add_bytes(
                "tcp.client_to_upstream_bytes",
                client_to_upstream_bytes,
                egress_index=egress_index,
            )
            self.stats.add_bytes(
                "tcp.upstream_to_client_bytes",
                upstream_to_client_bytes,
                egress_index=egress_index,
            )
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
            self.stats.tcp_finished(egress_index, result)
            if upstream_writer is not None:
                upstream_writer.close()
                await wait_closed(upstream_writer)
            ss_writer.close()
            await ss_writer.wait_closed()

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
        min_packet_size = (
            cipher_spec(self.config.shadowsocks.method).salt_size + TAG_SIZE
        )
        if len(data) < min_packet_size:
            self.stats.udp_failed(egress_index, "invalid_short")
            return
        if self._udp_in_flight >= self._udp_max_in_flight:
            self._drop_udp_busy(
                egress_index,
                client_addr,
                listen_port,
                "global",
                self._udp_max_in_flight,
            )
            return
        if (
            self._udp_in_flight_by_egress[egress_index]
            >= self._udp_max_in_flight_per_egress
        ):
            self._drop_udp_busy(
                egress_index,
                client_addr,
                listen_port,
                "egress",
                self._udp_max_in_flight_per_egress,
            )
            return
        if (
            self._udp_in_flight_by_client[client_addr]
            >= self._udp_max_in_flight_per_client
        ):
            self._drop_udp_busy(
                egress_index,
                client_addr,
                listen_port,
                "client",
                self._udp_max_in_flight_per_client,
            )
            return

        self._udp_in_flight += 1
        self._udp_in_flight_by_egress[egress_index] += 1
        self._udp_in_flight_by_client[client_addr] += 1
        task = asyncio.create_task(
            self._handle_udp_datagram(
                data,
                client_addr,
                listen_port,
                server_transport,
                egress,
            )
        )
        self._udp_tasks.add(task)
        task.add_done_callback(self._udp_tasks.discard)
        task.add_done_callback(
            lambda task: self._udp_datagram_done(task, egress_index, client_addr)
        )

    def _drop_udp_busy(
        self,
        egress_index: str,
        client_addr: tuple[str, int],
        listen_port: int,
        reason: str,
        limit: int,
    ) -> None:
        self.stats.udp_failed(egress_index, "busy")
        self.stats.increment("udp.dropped.busy", egress_index=egress_index)
        self.stats.increment(
            f"udp.dropped.busy_{reason}",
            egress_index=egress_index,
        )
        self._limited_log.info(
            f"udp_busy:{reason}:{egress_index}",
            "dropping UDP packet from %s on SS port %s: %s in-flight "
            "limit %s reached",
            client_addr,
            listen_port,
            reason,
            limit,
        )

    def _udp_datagram_done(
        self,
        task: asyncio.Task,
        egress_index: str,
        client_addr: tuple[str, int],
    ) -> None:
        self._udp_in_flight = max(0, self._udp_in_flight - 1)
        decrement_counter(self._udp_in_flight_by_egress, egress_index)
        decrement_counter(self._udp_in_flight_by_client, client_addr)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            LOG.exception("unexpected error escaped UDP datagram task")

    async def _handle_udp_datagram(
        self,
        data: bytes,
        client_addr: tuple[str, int],
        listen_port: int,
        server_transport: asyncio.DatagramTransport,
        egress: EgressConfig,
    ) -> None:
        ss = self.config.shadowsocks
        egress_index = egress.id
        target_host = ""
        target_port = 0
        try:
            plaintext = decrypt_udp_packet(data, ss.method, ss.password)
            target_host, target_port, _payload_offset = parse_target_from_bytes(
                plaintext
            )
            blocked_reason = blocked_target_reason(
                self.config.request_filter,
                target_host,
            )
            if blocked_reason is not None:
                self.stats.udp_failed(egress_index, "blocked")
                LOG.debug(
                    "udp target blocked client=%s listen_port=%s target=%s "
                    "egress=%s reason=%s",
                    client_addr,
                    listen_port,
                    target_label(target_host, target_port),
                    egress_label(egress),
                    blocked_reason,
                )
                return
            session = await self._udp_session_for(
                listen_port,
                client_addr,
                server_transport,
                egress,
            )
            await session.send(plaintext)
            self.stats.udp_forwarded(egress_index)
        except ShadowsocksError as exc:
            self.stats.udp_failed(egress_index, "invalid")
            self._limited_log.info(
                f"udp_invalid:{listen_port}:{egress.id}",
                "invalid Shadowsocks UDP client=%s listen_port=%s egress=%s "
                "packet_bytes=%s error=%s",
                client_addr,
                listen_port,
                egress_label(egress),
                len(data),
                format_exception(exc),
            )
        except (OSError, TimeoutError, Socks5UpstreamError) as exc:
            self.stats.udp_failed(egress_index, "upstream_failure")
            self._limited_log.info(
                f"udp_upstream_failure:{listen_port}:{egress.id}",
                "udp upstream failure client=%s listen_port=%s target=%s "
                "egress=%s connect_timeout_seconds=%s error=%s",
                client_addr,
                listen_port,
                target_label_or_unknown(target_host, target_port),
                egress_label(egress),
                self.config.proxy_defaults.connect_timeout_seconds,
                format_exception(exc),
            )
        except Exception:
            self.stats.udp_failed(egress_index, "unexpected_error")
            LOG.exception(
                "unexpected ss2socks5 UDP error client=%s listen_port=%s target=%s "
                "egress=%s",
                client_addr,
                listen_port,
                target_label_or_unknown(target_host, target_port),
                egress_label(egress),
            )

    async def _udp_session_for(
        self,
        listen_port: int,
        client_addr: tuple[str, int],
        server_transport: asyncio.DatagramTransport,
        egress: EgressConfig,
    ) -> UDPRelaySession:
        key = (listen_port, client_addr, egress_signature(egress))
        if not self._accepting or egress_signature(self._egress_for_port(listen_port)) != key[2]:
            raise Socks5UpstreamError("UDP route changed")
        session = self._udp_sessions.get(key)
        if session is not None:
            return session
        now = asyncio.get_running_loop().time()
        failure = self._udp_session_failures.get(key)
        if failure is not None and now < failure[0]:
            raise Socks5UpstreamError(f"recent UDP session creation failed: {failure[1]}")

        creation = self._udp_session_creations.get(key)
        if creation is None:
            creation = asyncio.create_task(self._publish_udp_session(key, server_transport, egress))
            self._udp_session_creations[key] = creation
        return await asyncio.shield(creation)

    async def _publish_udp_session(self, key, server_transport, egress) -> UDPRelaySession:
        task = asyncio.current_task()
        try:
            session = await self._create_udp_session(server_transport, key[1], egress)
            if (
                self._udp_session_creations.get(key) is not task
                or not self._accepting
                or egress_signature(self._egress_for_port(key[0])) != key[2]
            ):
                await session.close()
                raise Socks5UpstreamError("UDP route changed during association")
            self._udp_sessions[key] = session
            self._udp_session_failures.pop(key, None)
            self.stats.udp_session_opened(egress.id)
            if isinstance(session, Socks5UDPRelaySession):
                session.watch_control(lambda: self._remove_udp_session(key, session))
            return session
        except (OSError, TimeoutError, Socks5UpstreamError, asyncio.IncompleteReadError) as exc:
            if self._udp_session_creations.get(key) is task:
                retry_at = asyncio.get_running_loop().time() + UDP_SESSION_FAILURE_BACKOFF_SECONDS
                self._udp_session_failures[key] = (retry_at, format_exception(exc))
            raise
        finally:
            if self._udp_session_creations.get(key) is task:
                del self._udp_session_creations[key]

    def _remove_udp_session(self, key, session) -> None:
        if self._udp_sessions.get(key) is session:
            del self._udp_sessions[key]
            self.stats.udp_session_closed(session.egress_index)

    async def _create_udp_session(
        self,
        server_transport: asyncio.DatagramTransport,
        client_addr: tuple[str, int],
        egress: EgressConfig,
    ) -> UDPRelaySession:
        started_at = asyncio.get_running_loop().time()
        ss = self.config.shadowsocks
        timeout = self.config.proxy_defaults.connect_timeout_seconds
        async with asyncio.timeout(timeout):
            if isinstance(egress, DirectEgressConfig):
                session = await DirectUDPRelaySession.create(
                    server_transport,
                    client_addr,
                    ss.method,
                    ss.password,
                    egress.id,
                    egress.local_host,
                    timeout,
                )
            else:
                session = await Socks5UDPRelaySession.create(
                    server_transport, client_addr, ss.method, ss.password, egress, timeout,
                )
        create_ms = (asyncio.get_running_loop().time() - started_at) * 1000
        self._record_udp_session_create(egress, create_ms, client_addr)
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
            await asyncio.gather(*(session.close() for _, session in expired))

    async def _close_udp_sessions(self, ports: set[int] | None = None) -> None:
        sessions = []
        creations = []
        for key, session in tuple(self._udp_sessions.items()):
            if ports is None or key[0] in ports:
                self._remove_udp_session(key, session)
                sessions.append(session)
        for key, task in tuple(self._udp_session_creations.items()):
            if ports is None or key[0] in ports:
                del self._udp_session_creations[key]
                task.cancel()
                creations.append(task)
        for key in tuple(self._udp_session_failures):
            if ports is None or key[0] in ports:
                del self._udp_session_failures[key]
        try:
            await asyncio.gather(*(session.close() for session in sessions))
        finally:
            await asyncio.gather(*creations, return_exceptions=True)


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
        LOG.info("Shadowsocks UDP socket error on port %s: %s", self.listen_port, exc)


class UDPRelaySession:
    @property
    def egress_index(self) -> int:
        raise NotImplementedError

    @property
    def last_used(self) -> float:
        raise NotImplementedError

    async def send(self, shadowsocks_plaintext: bytes) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError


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
        LOG.info("direct UDP relay socket error: %s", exc)


class DirectUDPRelaySession(UDPRelaySession):
    def __init__(
        self,
        transport: asyncio.DatagramTransport,
        server_transport: asyncio.DatagramTransport,
        client_addr: tuple[str, int],
        method: str,
        password: str,
        egress_index: str,
        timeout_seconds: float,
    ):
        self._egress_index = egress_index
        self.transport = transport
        self.server_transport = server_transport
        self.client_addr = client_addr
        self.method = method
        self.password = password
        self.timeout_seconds = timeout_seconds
        self._last_used = asyncio.get_running_loop().time()

    @classmethod
    async def create(
        cls,
        server_transport: asyncio.DatagramTransport,
        client_addr: tuple[str, int],
        method: str,
        password: str,
        egress_index: str,
        local_host: str,
        timeout_seconds: float,
    ) -> DirectUDPRelaySession:
        protocol = DirectUDPRelayProtocol()
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: protocol,
            local_addr=(local_host, 0),
            family=socket.AF_INET,
        )
        session = cls(
            cast(asyncio.DatagramTransport, transport),
            server_transport,
            client_addr,
            method,
            password,
            egress_index,
            timeout_seconds,
        )
        protocol.session = session
        return session

    @property
    def egress_index(self) -> int:
        return self._egress_index

    @property
    def last_used(self) -> float:
        return self._last_used

    async def send(self, shadowsocks_plaintext: bytes) -> None:
        self._last_used = asyncio.get_running_loop().time()
        target_host, target_port, payload_offset = parse_target_from_bytes(
            shadowsocks_plaintext
        )
        payload = shadowsocks_plaintext[payload_offset:]
        if not payload:
            return
        target_addr = await asyncio.wait_for(
            resolve_udp_addr(target_host, target_port),
            timeout=self.timeout_seconds,
        )
        self.transport.sendto(payload, target_addr)

    def handle_response(self, data: bytes, upstream_addr: tuple[str, int]) -> None:
        self._last_used = asyncio.get_running_loop().time()
        plaintext = encode_target_address(upstream_addr[0], upstream_addr[1]) + data
        packet = encrypt_udp_packet(plaintext, self.method, self.password)
        self.server_transport.sendto(packet, self.client_addr)

    async def close(self) -> None:
        self.transport.close()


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
        LOG.info("SOCKS5 UDP relay socket error: %s", exc)


class Socks5UDPRelaySession(UDPRelaySession):
    def __init__(
        self,
        transport: asyncio.DatagramTransport,
        relay_addr: tuple[str, int],
        control_reader: asyncio.StreamReader,
        control_writer: asyncio.StreamWriter,
        server_transport: asyncio.DatagramTransport,
        client_addr: tuple[str, int],
        method: str,
        password: str,
        egress_index: str,
    ):
        self._egress_index = egress_index
        self.transport = transport
        self.relay_addr = relay_addr
        self.control_reader = control_reader
        self.control_writer = control_writer
        self._control_task: asyncio.Task | None = None
        self.server_transport = server_transport
        self.client_addr = client_addr
        self.method = method
        self.password = password
        self._last_used = asyncio.get_running_loop().time()

    @classmethod
    async def create(
        cls,
        server_transport: asyncio.DatagramTransport,
        client_addr: tuple[str, int],
        method: str,
        password: str,
        egress: UpstreamSocks5Config,
        timeout_seconds: float,
    ) -> Socks5UDPRelaySession:
        association = None
        transport: asyncio.BaseTransport | None = None
        try:
            association = await udp_associate_via_socks5(egress, timeout_seconds)
            relay_addr = await asyncio.wait_for(
                resolve_udp_addr(
                    association.relay_host,
                    association.relay_port,
                ),
                timeout=timeout_seconds,
            )
            protocol = Socks5UDPRelayProtocol()
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: protocol,
                local_addr=("0.0.0.0", 0),
                family=socket.AF_INET,
            )
            session = cls(
                cast(asyncio.DatagramTransport, transport),
                relay_addr,
                association.reader,
                association.writer,
                server_transport,
                client_addr,
                method,
                password,
                egress.id,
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

    @property
    def egress_index(self) -> int:
        return self._egress_index

    @property
    def last_used(self) -> float:
        return self._last_used

    async def send(self, shadowsocks_plaintext: bytes) -> None:
        self._last_used = asyncio.get_running_loop().time()
        parse_target_from_bytes(shadowsocks_plaintext)
        self.transport.sendto(
            wrap_socks5_udp_payload(shadowsocks_plaintext),
            self.relay_addr,
        )

    def handle_response(self, data: bytes) -> None:
        self._last_used = asyncio.get_running_loop().time()
        try:
            shadowsocks_plaintext = unwrap_socks5_udp_payload(data)
            parse_target_from_bytes(shadowsocks_plaintext)
        except (ShadowsocksError, Socks5UpstreamError) as exc:
            LOG.info("invalid SOCKS5 UDP response: %s", exc)
            return
        packet = encrypt_udp_packet(shadowsocks_plaintext, self.method, self.password)
        self.server_transport.sendto(packet, self.client_addr)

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


async def relay(
    client_reader: ShadowsocksStreamReader,
    client_writer: ShadowsocksStreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
    idle_timeout_seconds: float,
) -> tuple[int, int]:
    client_to_upstream = asyncio.create_task(
        pipe(client_reader, upstream_writer, idle_timeout_seconds)
    )
    upstream_to_client = asyncio.create_task(
        pipe(upstream_reader, client_writer, idle_timeout_seconds)
    )
    done, pending = await asyncio.wait(
        {client_to_upstream, upstream_to_client},
        return_when=asyncio.FIRST_EXCEPTION,
    )
    if any(task_failed(task) for task in done):
        for task in pending:
            task.cancel()
    results = await asyncio.gather(
        client_to_upstream,
        upstream_to_client,
        return_exceptions=True,
    )
    byte_counts: list[int] = []
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            byte_counts.append(0)
            continue
        if isinstance(result, PIPE_DISCONNECT_ERRORS):
            byte_counts.append(0)
            continue
        if isinstance(result, Exception):
            raise result
        byte_counts.append(int(result))
    while len(byte_counts) < 2:
        byte_counts.append(0)
    return byte_counts[0], byte_counts[1]


def task_failed(task: asyncio.Task) -> bool:
    try:
        return task.exception() is not None
    except asyncio.CancelledError:
        return False


async def pipe(reader, writer, idle_timeout_seconds: float) -> int:
    loop = asyncio.get_running_loop()
    bytes_copied = 0
    try:
        async with asyncio.timeout(None) as idle_timeout:
            while True:
                idle_timeout.reschedule(loop.time() + idle_timeout_seconds)
                data = await reader.read(RELAY_BUFFER_SIZE)
                if not data:
                    break
                bytes_copied += len(data)
                writer.write(data)
                await writer.drain()
    except PIPE_DISCONNECT_ERRORS:
        pass
    finally:
        await finish_pipe_writer(writer)
    return bytes_copied


async def finish_pipe_writer(writer) -> None:
    can_write_eof = getattr(writer, "can_write_eof", None)
    write_eof = getattr(writer, "write_eof", None)
    if callable(write_eof):
        try:
            if can_write_eof is None or can_write_eof():
                write_eof()
                await writer.drain()
                return
        except (AttributeError, OSError, RuntimeError):
            pass
    writer.close()


async def wait_closed(writer: asyncio.StreamWriter) -> None:
    try:
        await writer.wait_closed()
    except OSError:
        pass


def normalize_udp_addr(addr) -> tuple[str, int] | None:
    if not isinstance(addr, tuple) or len(addr) < 2:
        return None
    host, port = addr[0], addr[1]
    if not isinstance(host, str) or not isinstance(port, int):
        return None
    return host, port


async def resolve_udp_addr(host: str, port: int) -> tuple[str, int]:
    try:
        socket.inet_aton(host)
        return host, port
    except OSError:
        pass
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host,
        port,
        family=socket.AF_INET,
        type=socket.SOCK_DGRAM,
    )
    if not infos:
        raise OSError(f"failed to resolve UDP target {target_label(host, port)}")
    sockaddr = infos[0][4]
    return sockaddr[0], sockaddr[1]


async def connect_via_egress(
    egress: EgressConfig,
    target_host: str,
    target_port: int,
    timeout_seconds: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if isinstance(egress, DirectEgressConfig):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                target_host,
                target_port,
                local_addr=direct_tcp_local_addr(egress.local_host),
            ),
            timeout=timeout_seconds,
        )
        configure_tcp_writer(writer)
        return reader, writer
    return await connect_via_socks5(
        egress,
        target_host,
        target_port,
        timeout_seconds,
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
    domain = target_domain(host)
    if domain is not None:
        for blocked_domain in request_filter.blocked_domains:
            if domain == blocked_domain or domain.endswith(f".{blocked_domain}"):
                return f"domain:{blocked_domain}"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    for network in request_filter.blocked_ip_cidrs:
        if ip in network:
            return f"ip_cidr:{network}"
    return None


def target_domain(host: str) -> str | None:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None
    domain = host.strip().lower().rstrip(".")
    if not domain:
        return None
    try:
        return domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return domain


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


class RateLimitedLogger:
    def __init__(self, interval_seconds: float):
        self.interval_seconds = interval_seconds
        self._next_log_at: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def info(self, key: str, message: str, *args) -> None:
        now = time.monotonic()
        next_log_at = self._next_log_at.get(key, 0.0)
        if now < next_log_at:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return
        suppressed = self._suppressed.pop(key, 0)
        self._next_log_at[key] = now + self.interval_seconds
        if suppressed:
            message += " (suppressed %s similar events)"
            args = (*args, suppressed)
        LOG.info(message, *args)


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "off"}
