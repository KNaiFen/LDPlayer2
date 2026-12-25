from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import takewhile
import json
import logging
from pathlib import Path
import random
import secrets
import socket
import sqlite3
from statistics import median
import threading
import time
from typing import Literal

from .config import (
    DirectEgressConfig, EgressConfig, GatewayRuntimeConfig, ReceiverEndpointConfig,
    UpstreamSocks5Config, endpoint_fingerprint,
)
from .ddns_receiver import (
    MONITOR_PROBE_RESPONSE_KIND, monitor_probe_body,
    monitor_udp_probe_request, verify_monitor_udp_probe_response,
)
from .ddns_sender import ddns_auth_headers
from . import ddns_tcp
from .dns_resolver import AsyncDNSResolver, open_resolved_connection
from .runtime_stats import percentile
from .server import _env_int, direct_tcp_local_addr
from .shadowsocks import ShadowsocksError, encode_target_address, parse_target_from_bytes
from .socks5_client import (
    Socks5AuthError, Socks5UpstreamError, connect_via_socks5_timed,
    udp_associate_via_socks5_until, unwrap_socks5_udp_payload, wrap_socks5_udp_payload,
)


LOG = logging.getLogger(__name__)
WINDOWS = {"10m": 600, "1h": 3600, "24h": 86400, "7d": 604800}
_SHORT_WINDOWS = ("10m", "1h")
_LONG_WINDOWS = ("24h", "7d")
_LONG_REFRESH_SECONDS = 300.0
_PRUNE_INTERVAL_SECONDS = 60.0
_LONG_WINDOW_BATCH_SIZE = 2
DisableTarget = Literal["manual", "auto", "all"]
PROBE_ERRORS = (OSError, asyncio.IncompleteReadError, Socks5UpstreamError, ValueError, ShadowsocksError, TimeoutError)
_SAMPLE_SCOPE = "core_id = ? AND egress_id = ? AND endpoint_fingerprint = ? AND probe_profile = ?"
_HEALTH_PAGE_SIZE = 64


@dataclass(frozen=True)
class ProbeSample:
    timestamp: float
    ok: bool
    latency_ms: float | None = None
    error: str | None = None
    probe_profile: str = ""
    tcp_ok: bool | None = None
    tcp_rtt_ms: float | None = None
    udp_ok: bool | None = None
    udp_rtt_ms: float | None = None
    error_stage: str | None = None


@dataclass(frozen=True)
class ProbeTarget:
    host: str
    port: int
    profile: str
    receiver: ReceiverEndpointConfig | None = None


def _monitor_candidates(config: GatewayRuntimeConfig) -> dict[str, EgressConfig]:
    if not config.enabled or not config.monitor.enabled:
        return {}
    pools = config.socks5_egresses
    if config.monitor.probe_mode == "tcp_connect":
        pools = pools | config.direct_egresses
    return {
        slot.egress_id: pools[slot.egress_id]
        for slot in config.slots if slot.enabled and slot.monitor_enabled and slot.egress_id in pools
    }


def _probe_target(config: GatewayRuntimeConfig, egress: EgressConfig) -> ProbeTarget:
    settings = config.monitor
    mode = settings.probe_mode
    if mode == "tcp_connect":
        host, port = settings.target_host, settings.target_port
        prefix = f"direct_tcp:{egress.local_host}" if isinstance(egress, DirectEgressConfig) else mode
        return ProbeTarget(host, port, f"v1:{prefix}:{host}:{port}")
    if isinstance(egress, DirectEgressConfig):
        raise ValueError("direct egress requires tcp_connect monitoring")
    receiver = config.receivers.get(egress.receiver_id)
    if receiver is None:
        raise ValueError("receiver monitor requires a receiver_id")
    if not receiver.token:
        raise ValueError("receiver token is required for monitor")
    host = egress.monitor_probe_host or "127.0.0.1"
    port = egress.monitor_probe_port or receiver.ddns_api_port_lan or egress.ddns_api_port_lan
    if port is None:
        raise ValueError("receiver monitor requires ddns_api_port_lan or monitor_probe_port")
    profile = (f"v1:{mode}:tcp:{host}:{port}" if receiver.transport == "tcp"
               else f"v1:{mode}:{host}:{port}:{receiver.monitor_probe_path}")
    return ProbeTarget(host, port, profile, receiver)


@dataclass(frozen=True)
class _ProbeResult:
    rtt_ms: float | None = None
    error: str | None = None
    stage: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _probe_error(stage: str, exc: Exception) -> _ProbeResult:
    if isinstance(exc, Socks5AuthError):
        stage = "socks5_auth"
    elif isinstance(exc, TimeoutError):
        stage = "udp_timeout" if stage == "udp_probe" else "timeout"
    return _ProbeResult(error=f"{type(exc).__name__}: {exc}", stage=stage)


async def probe_upstream(
    config: GatewayRuntimeConfig, upstream: EgressConfig, *, resolver: AsyncDNSResolver | None = None,
) -> ProbeSample:
    deadline = asyncio.get_running_loop().time() + config.monitor.timeout_seconds
    timestamp = time.time()
    try:
        target = _probe_target(config, upstream)
    except ValueError as exc:
        return ProbeSample(timestamp, False, error=str(exc), error_stage="config_missing")
    dns = resolver if resolver is not None else AsyncDNSResolver()
    try:
        tcp_probe = _probe_tcp(upstream, target, deadline, dns)
        udp = None
        if config.monitor.probe_mode == "receiver_tcp_udp":
            tcp, udp = await asyncio.gather(tcp_probe, _probe_udp(upstream, target, deadline, dns))
        else:
            tcp = await tcp_probe
    finally:
        if resolver is None:
            dns.close()
    errors = [f"tcp: {tcp.error}"] if not tcp.ok else []
    if udp is not None and not udp.ok:
        errors.append(f"udp: {udp.error}")
    return ProbeSample(
        timestamp, tcp.ok and (udp is None or udp.ok),
        tcp.rtt_ms if tcp.ok else udp.rtt_ms if udp else None,
        "; ".join(errors) or None, target.profile,
        tcp_ok=tcp.ok, tcp_rtt_ms=tcp.rtt_ms,
        udp_ok=udp.ok if udp else None, udp_rtt_ms=udp.rtt_ms if udp else None,
        error_stage=tcp.stage or (udp.stage if udp else None),
    )


async def _probe_tcp(
    egress: EgressConfig, target: ProbeTarget, deadline: float, resolver: AsyncDNSResolver,
) -> _ProbeResult:
    loop = asyncio.get_running_loop()
    stage = "connect"
    writer = None
    try:
        if isinstance(egress, DirectEgressConfig):
            started_at = loop.time()
            _reader, writer = await open_resolved_connection(
                target.host, target.port, local_addr=direct_tcp_local_addr(egress.local_host),
                deadline=deadline, resolver=resolver, scope="monitor",
            )
            return _ProbeResult((loop.time() - started_at) * 1000)
        reader, writer, connect_ms = await connect_via_socks5_timed(
            egress, target.host, target.port, deadline=deadline,
            resolver=resolver, scope="monitor",
        )
        if target.receiver is None:
            return _ProbeResult(connect_ms)

        stage = "tcp_probe"
        nonce = secrets.token_urlsafe(24)
        if target.receiver.transport == "tcp":
            started_at = loop.time()
            response = await ddns_tcp.exchange_on_stream(
                reader, writer, token=target.receiver.token, op="monitor_probe",
                body=json.loads(monitor_probe_body(nonce, protocol="tcp")), deadline=deadline,
            )
            payload = response.get("body")
            if response.get("status") != 200 or not isinstance(payload, dict) or (
                payload.get("kind") != MONITOR_PROBE_RESPONSE_KIND
                or payload.get("protocol") != "tcp" or payload.get("nonce") != nonce
                or payload.get("ok") is not True
            ):
                raise ValueError("invalid monitor TCP response")
            return _ProbeResult((loop.time() - started_at) * 1000)
        body = monitor_probe_body(nonce, protocol="tcp")
        headers = {
            "Host": f"{target.host}:{target.port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "User-Agent": "ss2socks5-monitor",
            **ddns_auth_headers(target.receiver, body),
        }
        request = (
            f"POST {target.receiver.monitor_probe_path} HTTP/1.1\r\n"
            + "\r\n".join(f"{name}: {value}" for name, value in headers.items())
            + "\r\n\r\n"
        ).encode("ascii") + body
        async with asyncio.timeout_at(deadline):
            started_at = loop.time()
            writer.write(request)
            await writer.drain()
            payload = json.loads((await read_http_response_body(reader)).decode("utf-8"))
            if not isinstance(payload, dict) or (
                payload.get("kind") != MONITOR_PROBE_RESPONSE_KIND
                or payload.get("protocol") != "tcp"
                or payload.get("nonce") != nonce
                or payload.get("ok") is not True
            ):
                raise ValueError("invalid monitor TCP response")
            return _ProbeResult((loop.time() - started_at) * 1000)
    except PROBE_ERRORS as exc:
        return _probe_error(stage, exc)
    finally:
        if writer is not None:
            await close_writer(writer)


async def read_http_response_body(reader: asyncio.StreamReader) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(4096)
        if not chunk:
            break
        data += chunk
        if len(data) > 65536:
            raise ValueError("monitor TCP response header is too large")
    if b"\r\n\r\n" not in data:
        raise ValueError("monitor TCP response header is incomplete")
    header_bytes, body = data.split(b"\r\n\r\n", 1)
    header_lines = header_bytes.decode("iso-8859-1").split("\r\n")
    status_parts = header_lines[0].split(" ", 2)
    if len(status_parts) < 2 or not status_parts[1].isdigit():
        raise ValueError("monitor TCP response status line is invalid")
    status_code = int(status_parts[1])
    if status_code < 200 or status_code >= 300:
        raise ValueError(f"monitor TCP response HTTP {status_code}")
    headers: dict[str, str] = {}
    for line in header_lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    content_length_text = headers.get("content-length")
    if content_length_text is None:
        return body
    if not content_length_text.isascii() or not content_length_text.isdecimal():
        raise ValueError("monitor TCP response Content-Length is invalid")
    content_length = int(content_length_text)
    if not 0 <= content_length <= 65536:
        raise ValueError("monitor TCP response body is too large")
    if len(body) < content_length:
        body += await reader.readexactly(content_length - len(body))
    return body[:content_length]


class UDPProbeClientProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes | OSError] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.queue.put_nowait(data)

    def error_received(self, exc: OSError) -> None:
        self.queue.put_nowait(exc)


async def _probe_udp(
    upstream: UpstreamSocks5Config, target: ProbeTarget, deadline: float, resolver: AsyncDNSResolver,
) -> _ProbeResult:
    loop = asyncio.get_running_loop()
    stage = "udp_associate"
    association = None
    transport = None
    try:
        association = await udp_associate_via_socks5_until(upstream, deadline, resolver=resolver, scope="monitor")
        nonce = secrets.token_urlsafe(24)
        async with asyncio.timeout_at(deadline):
            addrs = await resolver.resolve(
                association.relay_host, association.relay_port, socket.SOCK_DGRAM,
                timeout=deadline - loop.time(), scope="monitor",
            )
            for index, (family, _, _, _, addr) in enumerate(addrs):
                try:
                    transport, protocol = await loop.create_datagram_endpoint(
                        UDPProbeClientProtocol, remote_addr=addr[:2], family=family,
                    )
                    break
                except OSError:
                    if index == len(addrs) - 1:
                        raise
            request = wrap_socks5_udp_payload(
                encode_target_address(target.host, target.port) + monitor_udp_probe_request(target.receiver, nonce)
            )
            stage = "udp_probe"
            started_at = loop.time()
            transport.sendto(request)
            packet = await protocol.queue.get()
            if isinstance(packet, OSError):
                raise packet
            plaintext = unwrap_socks5_udp_payload(packet)
            _host, _port, offset = parse_target_from_bytes(plaintext)
            if not verify_monitor_udp_probe_response(target.receiver, plaintext[offset:], nonce):
                raise ValueError("monitor UDP response authentication failed")
            return _ProbeResult((loop.time() - started_at) * 1000)
    except PROBE_ERRORS as exc:
        return _probe_error(stage, exc)
    finally:
        if transport is not None:
            transport.close()
        if association is not None:
            await close_writer(association.writer)


async def close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1.0)
    except (OSError, TimeoutError):
        pass


class SQLiteHealthStore:
    """The monitor owns this store. One lock covers every SQLite transaction."""

    def __init__(self, path: Path, *, persistent: bool = False) -> None:
        self.path = Path(path)
        self._persistent = persistent
        self._lock = threading.Lock()
        self._initialized = False
        self._connection: sqlite3.Connection | None = None
        self._prune_after: dict[str, float] = {}

    @contextmanager
    def _transaction(self):
        with self._lock:
            if self._persistent and self._connection is None:
                self._connection = sqlite3.connect(self.path, check_same_thread=False)
            db = self._connection if self._persistent else sqlite3.connect(self.path)
            try:
                with db:
                    self._initialize(db)
                    yield db
            finally:
                if not self._persistent:
                    db.close()

    def _initialize(self, db: sqlite3.Connection) -> None:
        db.row_factory = sqlite3.Row
        if self._initialized:
            return
        db.executescript("""
            CREATE TABLE IF NOT EXISTS probe_samples (
                id INTEGER PRIMARY KEY, timestamp REAL NOT NULL,
                core_id TEXT NOT NULL, egress_id TEXT NOT NULL,
                endpoint_fingerprint TEXT NOT NULL, ok INTEGER NOT NULL,
                latency_ms REAL, error TEXT
            );
            CREATE INDEX IF NOT EXISTS probe_sample_window
            ON probe_samples (core_id, egress_id, timestamp);
            CREATE TABLE IF NOT EXISTS egress_disables (
                core_id TEXT NOT NULL, egress_id TEXT NOT NULL,
                auto_endpoint_fingerprint TEXT, auto_disabled_until REAL,
                auto_reason TEXT, auto_created_at REAL, auto_released_at REAL,
                manual_disabled INTEGER NOT NULL DEFAULT 0,
                manual_disabled_until REAL, manual_reason TEXT,
                manual_created_at REAL, manual_released_at REAL,
                PRIMARY KEY (core_id, egress_id)
            );
        """)
        db.execute("BEGIN IMMEDIATE")
        columns = {column["name"] for column in db.execute("PRAGMA table_info(probe_samples)")}
        for name, type_ in (
            ("probe_profile", "TEXT"), ("tcp_ok", "INTEGER"), ("tcp_rtt_ms", "REAL"),
            ("udp_ok", "INTEGER"), ("udp_rtt_ms", "REAL"), ("error_stage", "TEXT"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE probe_samples ADD COLUMN {name} {type_}")
        db.execute("""
            CREATE INDEX IF NOT EXISTS probe_sample_profile
            ON probe_samples (core_id, egress_id, endpoint_fingerprint, probe_profile, timestamp)
        """)
        db.execute("CREATE INDEX IF NOT EXISTS probe_sample_prune ON probe_samples (core_id, timestamp)")
        db.commit()
        self._initialized = True

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
                self._initialized = False

    def add_batch(
        self, core_id: str, items: list[tuple[str, str, ProbeSample]],
        *, config: GatewayRuntimeConfig | None = None, include_long_windows: bool = True,
    ) -> tuple[set[str], list[dict]] | None:
        now = time.time()
        prune_at = time.monotonic()
        with self._transaction() as db:
            db.executemany(
                """INSERT INTO probe_samples
                (timestamp, core_id, egress_id, endpoint_fingerprint, ok, latency_ms, error,
                 probe_profile, tcp_ok, tcp_rtt_ms, udp_ok, udp_rtt_ms, error_stage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (s.timestamp, core_id, id_, fingerprint, s.ok, s.latency_ms, s.error,
                     s.probe_profile or None, s.tcp_ok, s.tcp_rtt_ms, s.udp_ok, s.udp_rtt_ms, s.error_stage)
                    for id_, fingerprint, s in items if s.error_stage != "config_missing"
                ],
            )
            retention = max(
                *WINDOWS.values(),
                config.monitor.auto_disable_window_seconds if config else 0,
                config.monitor.auto_disable_recovery_window_seconds if config else 0,
            )
            pruned = prune_at >= self._prune_after.get(core_id, 0.0)
            if pruned:
                self.prune(db, core_id, now - retention)
            result = self._summarize(db, config, now, evaluate=True, include_long_windows=include_long_windows) if config else None
            if pruned:
                db.commit()
                self._prune_after[core_id] = prune_at + _PRUNE_INTERVAL_SECONDS
            return result

    def prune(self, db: sqlite3.Connection, core_id: str, before: float) -> None:
        db.execute("DELETE FROM probe_samples WHERE core_id = ? AND timestamp < ?", (core_id, before))

    def set_manual_disable(
        self, core_id: str, egress_id: str, duration_seconds: float | None, reason: str,
    ) -> None:
        now = time.time()
        until = None if duration_seconds is None else now + duration_seconds
        with self._transaction() as db:
            db.execute("""
                INSERT INTO egress_disables
                (core_id, egress_id, manual_disabled, manual_disabled_until, manual_reason, manual_created_at)
                VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(core_id, egress_id) DO UPDATE SET
                    manual_disabled = 1, manual_disabled_until = excluded.manual_disabled_until,
                    manual_reason = excluded.manual_reason, manual_created_at = excluded.manual_created_at,
                    manual_released_at = NULL
            """, (core_id, egress_id, until, reason, now))

    def release_disable(self, core_id: str, egress_id: str, target: DisableTarget, reason: str) -> None:
        now = time.time()
        with self._transaction() as db:
            if target in ("manual", "all"):
                db.execute("""
                    UPDATE egress_disables SET manual_disabled = 0, manual_disabled_until = NULL,
                    manual_released_at = ?, manual_reason = ? WHERE core_id = ? AND egress_id = ?
                """, (now, reason, core_id, egress_id))
            if target in ("auto", "all"):
                db.execute("""
                    UPDATE egress_disables SET auto_disabled_until = NULL,
                    auto_released_at = ?, auto_reason = ? WHERE core_id = ? AND egress_id = ?
                """, (now, reason, core_id, egress_id))

    def effective_disabled_egress_ids(self, config: GatewayRuntimeConfig) -> set[str]:
        return self.summary(config, include_long_windows=False)[0]

    def summary(
        self, config: GatewayRuntimeConfig, *, include_long_windows: bool = True,
    ) -> tuple[set[str], list[dict]]:
        with self._transaction() as db:
            return self._summarize(db, config, time.time(), evaluate=False, include_long_windows=include_long_windows)

    def long_windows(self, config: GatewayRuntimeConfig, egress_ids: list[str]) -> dict[str, dict]:
        now = time.time()
        candidates = _monitor_candidates(config)
        include_udp = config.monitor.probe_mode == "receiver_tcp_udp"
        windows = {}
        with self._transaction() as db:
            for id_ in egress_ids:
                egress = candidates[id_]
                profile = _probe_target(config, egress).profile
                params = (config.core_id, id_, endpoint_fingerprint(egress), profile)
                windows[id_] = self._long_stats(db, params, now, include_udp)
        return windows

    def _summarize(self, db, config, now, *, evaluate, include_long_windows) -> tuple[set[str], list[dict]]:
        disabled = set()
        summaries = []
        settings = config.monitor
        candidates = _monitor_candidates(config)
        rows = {
            row["egress_id"]: row for row in db.execute(
                "SELECT * FROM egress_disables WHERE core_id = ?", (config.core_id,),
            )
        }
        for id_, egress in (config.direct_egresses | config.socks5_egresses).items():
            state = dict(rows[id_]) if id_ in rows else {}
            manual_until = state.get("manual_disabled_until")
            manual = bool(state.get("manual_disabled")) and (manual_until is None or now < manual_until)
            fingerprint = endpoint_fingerprint(egress)
            windows = {name: _window() for name in WINDOWS}
            recent = None
            profile = config_error = reason = None
            health_state, stale, failures = "unmonitored", False, 0
            if id_ in candidates:
                try:
                    profile = _probe_target(config, egress).profile
                except ValueError as exc:
                    config_error = str(exc)
                    health_state, reason = "unknown", "probe_config_incomplete"
            params = (config.core_id, id_, fingerprint, profile)
            if profile is not None:
                include_udp = settings.probe_mode == "receiver_tcp_udp"
                for name in _SHORT_WINDOWS:
                    windows[name] = self._stats(db, params, now - WINDOWS[name], now, name, include_udp)
                if include_long_windows:
                    windows.update(self._long_stats(db, params, now, include_udp))
                latest = db.execute(f"""
                    SELECT *, coalesce(tcp_ok, ok) AS critical_ok
                    FROM probe_samples WHERE {_SAMPLE_SCOPE} AND timestamp <= ?
                    ORDER BY timestamp DESC, id DESC LIMIT ?
                """, (*params, now, _HEALTH_PAGE_SIZE)).fetchall()
                if latest:
                    recent = latest[0]
                    stale = now - recent["timestamp"] > settings.stale_after
                    health_state, reason, failures = _stable_health(db, params, latest, include_udp)
                    if stale:
                        health_state, reason = "unknown", "sample_stale"
                else:
                    health_state, reason = "unknown", "no_samples"

            auto_until = auto_reason = auto_released = None
            auto = False
            if isinstance(egress, UpstreamSocks5Config) and state.get("auto_endpoint_fingerprint") == fingerprint:
                auto_until = state.get("auto_disabled_until")
                auto_reason = state.get("auto_reason")
                auto_released = state.get("auto_released_at")
            if isinstance(egress, UpstreamSocks5Config) and settings.auto_disable_enabled:
                if auto_until is not None:
                    auto = True
                    if profile is not None and now >= auto_until:
                        recovery_start = max(now - settings.auto_disable_recovery_window_seconds, state["auto_created_at"])
                        count, rate = self._tcp_health(db, params, recovery_start, now)
                        auto = count < settings.auto_disable_recovery_min_samples or rate < settings.auto_disable_health_threshold
                    if not auto and evaluate:
                        auto_until = None
                        auto_reason = "health recovered"
                        db.execute("""
                            UPDATE egress_disables SET auto_disabled_until = NULL,
                            auto_released_at = ?, auto_reason = ? WHERE core_id = ? AND egress_id = ?
                        """, (now, auto_reason, config.core_id, id_))
                elif evaluate and not manual and health_state == "unhealthy" and (
                    auto_released is None or now - auto_released >= settings.auto_disable_window_seconds
                ):
                    count, rate = self._tcp_health(db, params, now - settings.auto_disable_window_seconds, now)
                    if count >= settings.auto_disable_min_samples and rate < settings.auto_disable_health_threshold:
                        auto = True
                        auto_until = now + settings.auto_disable_duration_seconds
                        auto_reason = f"health {rate:.1f}% below {settings.auto_disable_health_threshold:.1f}%"
                        db.execute("""
                            INSERT INTO egress_disables
                            (core_id, egress_id, auto_endpoint_fingerprint, auto_disabled_until, auto_reason, auto_created_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(core_id, egress_id) DO UPDATE SET
                                auto_endpoint_fingerprint = excluded.auto_endpoint_fingerprint,
                                auto_disabled_until = excluded.auto_disabled_until,
                                auto_reason = excluded.auto_reason, auto_created_at = excluded.auto_created_at,
                                auto_released_at = NULL
                        """, (config.core_id, id_, fingerprint, auto_until, auto_reason, now))
            if manual or auto:
                disabled.add(id_)
                health_state, reason, stale = "disabled", None, False
            sample = dict(recent) if recent else {}
            summaries.append({
                "egress_id": id_, "name": egress.name, "disabled": manual or auto,
                "windows": windows,
                "last_ok": _bool_or_none(sample.get("ok")),
                "last_latency_ms": sample.get("latency_ms"),
                "last_probe_at": sample.get("timestamp"),
                "last_error": config_error or sample.get("error"),
                "manual_disabled": manual, "manual_disabled_until": manual_until,
                "manual_reason": state.get("manual_reason"),
                "auto_disabled": auto, "auto_disabled_until": auto_until, "auto_reason": auto_reason,
                "monitored": id_ in candidates, "probe_profile": profile,
                "health_state": health_state, "health_reason": reason, "sample_stale": stale,
                "last_tcp_ok": _bool_or_none(sample.get("tcp_ok")), "last_tcp_rtt_ms": sample.get("tcp_rtt_ms"),
                "last_udp_ok": _bool_or_none(sample.get("udp_ok")), "last_udp_rtt_ms": sample.get("udp_rtt_ms"),
                "last_error_stage": "config_missing" if config_error else sample.get("error_stage"),
                "consecutive_failures": failures,
            })
        return disabled, summaries

    def _stats(self, db, params, since, now, window, include_udp) -> dict:
        scope = f"WHERE {_SAMPLE_SCOPE} AND timestamp BETWEEN ? AND ?"
        args = (*params, since, now)
        count, success, latency, tcp_rate, udp_rate, udp_latency = db.execute(f"""
            SELECT count(*), sum(ok), avg(tcp_rtt_ms), 100 * avg(tcp_ok), 100 * avg(udp_ok), avg(udp_rtt_ms)
            FROM probe_samples {scope}
        """, args).fetchone()
        result = _window(
            count, success or 0, latency, tcp_rate, udp_rate if include_udp else None,
            udp_latency if include_udp else None,
        )
        condition = "AND tcp_ok = 1" if window == "1h" else ""
        ordered = [
            row[0] for row in db.execute(f"""
                SELECT tcp_rtt_ms FROM probe_samples {scope}
                AND tcp_rtt_ms IS NOT NULL {condition} ORDER BY tcp_rtt_ms
            """, args)
        ]
        if window == "10m" and ordered:
            result["p50_latency_ms"] = median(ordered)
        elif window == "1h" and len(ordered) >= 5:
            result["p95_latency_ms"] = percentile(ordered, 0.95)
        return result

    def _long_stats(self, db, params, now, include_udp) -> dict:
        row = db.execute(f"""
            SELECT count(CASE WHEN in_day THEN 1 END), sum(CASE WHEN in_day THEN ok END),
                   avg(CASE WHEN in_day THEN tcp_rtt_ms END), 100 * avg(CASE WHEN in_day THEN tcp_ok END),
                   100 * avg(CASE WHEN in_day THEN udp_ok END), avg(CASE WHEN in_day THEN udp_rtt_ms END),
                   count(*), sum(ok), avg(tcp_rtt_ms), 100 * avg(tcp_ok), 100 * avg(udp_ok), avg(udp_rtt_ms)
            FROM (
                SELECT timestamp >= ? AS in_day, ok, tcp_rtt_ms, tcp_ok, udp_ok, udp_rtt_ms
                FROM probe_samples WHERE {_SAMPLE_SCOPE} AND timestamp BETWEEN ? AND ?
            )
        """, (now - WINDOWS["24h"], *params, now - WINDOWS["7d"], now)).fetchone()
        result = {}
        for name, values in (("24h", row[:6]), ("7d", row[6:])):
            count, success, latency, tcp_rate, udp_rate, udp_latency = values
            result[name] = _window(
                count, success or 0, latency, tcp_rate, udp_rate if include_udp else None,
                udp_latency if include_udp else None,
            )
        return result

    def _tcp_health(self, db, params, since, now) -> tuple[int, float]:
        return db.execute(f"""
            SELECT count(tcp_ok), coalesce(100 * avg(tcp_ok), 0) FROM probe_samples
            WHERE {_SAMPLE_SCOPE} AND timestamp BETWEEN ? AND ?
        """, (*params, since, now)).fetchone()


def _bool_or_none(value) -> bool | None:
    return bool(value) if value is not None else None


def _stable_health(db, params, latest: list[sqlite3.Row], include_udp: bool) -> tuple[str, str | None, int]:
    fail_streak = sum(1 for _ in takewhile(lambda sample: not sample["critical_ok"], latest))
    if fail_streak == _HEALTH_PAGE_SIZE:
        oldest = latest[-1]["timestamp"], latest[-1]["id"]
        previous_success = db.execute(f"""
            SELECT timestamp, id FROM probe_samples WHERE {_SAMPLE_SCOPE}
            AND (timestamp, id) < (?, ?) AND coalesce(tcp_ok, ok) = 1
            ORDER BY timestamp DESC, id DESC LIMIT 1
        """, (*params, *oldest)).fetchone()
        lower_bound = "AND (timestamp, id) > (?, ?)" if previous_success else ""
        fail_streak += db.execute(f"""
            SELECT count(*) FROM probe_samples WHERE {_SAMPLE_SCOPE}
            AND (timestamp, id) < (?, ?) {lower_bound}
        """, (*params, *oldest, *(previous_success or ()))).fetchone()[0]
    udp_failing = include_udp and len(latest) >= 2 and all(sample["udp_ok"] == 0 for sample in latest[:2])
    # The newest decisive TCP streak determines whether the egress is still unhealthy.
    streak = 0
    while latest:
        for sample in latest:
            if sample["critical_ok"]:
                streak = max(streak, 0) + 1
                if streak == 2:
                    break
            else:
                streak = min(streak, 0) - 1
                if streak == -3:
                    reason = "consecutive_tcp_failures" if fail_streak else "recovering_from_failures"
                    return "unhealthy", reason, fail_streak
        if streak == 2 or len(latest) < _HEALTH_PAGE_SIZE:
            break
        oldest = latest[-1]
        latest = db.execute(f"""
            SELECT id, timestamp, coalesce(tcp_ok, ok) AS critical_ok
            FROM probe_samples WHERE {_SAMPLE_SCOPE} AND (timestamp, id) < (?, ?)
            ORDER BY timestamp DESC, id DESC LIMIT ?
        """, (*params, oldest["timestamp"], oldest["id"], _HEALTH_PAGE_SIZE)).fetchall()
    if fail_streak == 2:
        return "degraded", "consecutive_tcp_failures", fail_streak
    if udp_failing:
        return "degraded", "udp_probe_failing", fail_streak
    return "healthy", None, fail_streak


def _window(samples=0, success=0, latency=None, tcp_rate=None, udp_rate=None, udp_latency=None) -> dict:
    health = 100 * success / samples if samples else None
    return {
        "samples": samples, "ok_samples": success, "health_rate": health,
        "failure_rate": 100 - health if health is not None else None,
        "avg_latency_ms": latency, "p50_latency_ms": None, "p95_latency_ms": None,
        "tcp_health_rate": tcp_rate, "udp_health_rate": udp_rate, "udp_avg_latency_ms": udp_latency,
    }


class ProxyMonitorService:
    def __init__(self, path: Path, on_state_change, *, resolver: AsyncDNSResolver | None = None) -> None:
        self.store = SQLiteHealthStore(path, persistent=True)
        self.resolver = resolver if resolver is not None else AsyncDNSResolver()
        self._owns_resolver = resolver is None
        self.on_state_change = on_state_change
        self.config: GatewayRuntimeConfig | None = None
        self.disabled_egress_ids: set[str] = set()
        self.egresses: list[dict] = []
        self.error: str | None = None
        self._lock = asyncio.Lock()
        self._high_waiters = 0
        self._high_idle = asyncio.Event()
        self._high_idle.set()
        self._executor: ThreadPoolExecutor | None = None
        self._window_scopes: dict[str, tuple[str, str, str]] = {}
        self._long_pending = False
        self._long_task: asyncio.Task | None = None
        self._long_refreshed_at: float | None = None
        self._db_retry_step = 0
        self._probe_event = asyncio.Event()
        self._probe_concurrency = _env_int("SS2SOCKS5_MONITOR_MAX_CONCURRENCY", 16)
        self._task: asyncio.Task | None = None
        self._probing = False
        self._force_long_after_probe = False
        self.probe_round = 0
        self.completed_probe_round = 0
        self.last_probe_completed_at: float | None = None

    async def configure(self, config: GatewayRuntimeConfig) -> None:
        if not config.enabled:
            await self.stop()
        async with self._high_priority():
            previous = self.config
            self.config = config
            await self._refresh(notify=False, refresh_long=True)
        if config.enabled:
            if self._task is None:
                self._task = asyncio.create_task(self._run())
            elif previous and self._probe_plan(previous) != self._probe_plan(config):
                self._probe_event.set()

    async def stop(self) -> None:
        tasks = [task for task in (self._task, self._long_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with self._lock:
            self._task = self._long_task = None
            self._long_pending = False
            self._probe_event.clear()
            self._force_long_after_probe = False
        if self._owns_resolver:
            self.resolver.close()

    async def close(self) -> None:
        try:
            await self.stop()
        finally:
            if self._executor is None:
                self.store.close()
            else:
                try:
                    await self._sqlite(self.store.close)
                finally:
                    self._executor.shutdown()
                    self._executor = None

    @asynccontextmanager
    async def _high_priority(self):
        self._high_waiters += 1
        self._high_idle.clear()
        try:
            async with self._lock:
                yield
        finally:
            self._high_waiters -= 1
            if not self._high_waiters:
                self._high_idle.set()

    async def _sqlite(self, operation, *args, **kwargs):
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="proxy-sqlite")
        result = asyncio.get_running_loop().run_in_executor(self._executor, partial(operation, *args, **kwargs))
        try:
            return await asyncio.shield(result)
        except asyncio.CancelledError:
            # A running SQLite transaction still owns the worker after cancellation.
            drained = asyncio.gather(result, return_exceptions=True)
            while not drained.done():
                try:
                    await asyncio.shield(drained)
                except asyncio.CancelledError:
                    continue
            raise

    def trigger_probe_now(self) -> dict:
        if self._task is None or not self._probe_plan(self.config)[1]:
            return {"accepted": False, "probe_round": None, "reason": "no_monitored_egresses"}
        if not self._probing:
            self.probe_round = self.completed_probe_round + 1
            self._probe_event.set()
        self._force_long_after_probe = True
        return {"accepted": True, "probe_round": self.probe_round}

    async def set_manual_disable(self, egress_id: str, duration_seconds: float | None, reason: str) -> None:
        async with self._high_priority():
            await self._modify(self.store.set_manual_disable, egress_id, duration_seconds, reason)

    async def release_disable(self, egress_id: str, target: DisableTarget, reason: str) -> None:
        async with self._high_priority():
            await self._modify(self.store.release_disable, egress_id, target, reason)

    async def _modify(self, operation, egress_id, *args) -> None:
        try:
            await self._sqlite(operation, self.config.core_id, egress_id, *args)
        except sqlite3.Error as exc:
            self._degrade(exc)
            raise
        await self._refresh(raise_on_error=True)
        self._probe_event.set()

    async def _refresh(self, *, notify=True, raise_on_error=False, samples=None, refresh_long=False) -> None:
        config = self.config
        previous_scopes = self._window_scopes
        try:
            if samples is None:
                result = await self._sqlite(self.store.summary, config, include_long_windows=False)
            else:
                result = await self._sqlite(
                    self.store.add_batch, config.core_id, samples, config=config, include_long_windows=False,
                )
        except sqlite3.Error as exc:
            self._degrade(exc)
            if raise_on_error:
                raise
            return
        disabled, rows = result
        cached = {row["egress_id"]: row["windows"] for row in self.egresses}
        egresses = config.direct_egresses | config.socks5_egresses
        scopes = {}
        for row in rows:
            id_, profile = row["egress_id"], row["probe_profile"]
            if profile is not None:
                scope = scopes[id_] = (config.core_id, endpoint_fingerprint(egresses[id_]), profile)
                if self._window_scopes.get(id_) == scope:
                    row["windows"].update({name: cached[id_][name] for name in _LONG_WINDOWS})
        self._window_scopes, self.egresses = scopes, rows
        changed = disabled != self.disabled_egress_ids
        self.disabled_egress_ids = disabled
        self.error = None
        self._db_retry_step = 0
        if notify and (changed or samples is not None):
            await self.on_state_change()
        if samples is not None:
            refresh_long = refresh_long or self._force_long_after_probe
            self._force_long_after_probe = False
        long_running = self._long_task is not None and not self._long_task.done()
        long_due = self._long_refreshed_at is None or time.monotonic() - self._long_refreshed_at >= _LONG_REFRESH_SECONDS
        if scopes and (refresh_long or scopes != previous_scopes or (samples is not None and long_due and not long_running)):
            self._long_pending = True
            if self._long_task is None or self._long_task.done():
                self._long_task = asyncio.create_task(self._refresh_long())

    async def _refresh_long(self) -> None:
        while self._long_pending:
            while self._high_waiters:
                await self._high_idle.wait()
            self._long_pending = False
            config, scopes = self.config, self._window_scopes
            ids = list(scopes)
            completed = True
            for start in range(0, len(ids), _LONG_WINDOW_BATCH_SIZE):
                # Submit only one slice at a time, after all queued control work.
                while self._high_waiters:
                    await self._high_idle.wait()
                if self.config is not config or self.error is not None:
                    completed = False
                    break
                try:
                    result = await self._sqlite(self.store.long_windows, config, ids[start:start + _LONG_WINDOW_BATCH_SIZE])
                except sqlite3.Error as exc:
                    self._degrade(exc)
                    completed = False
                    break
                while self._high_waiters:
                    await self._high_idle.wait()
                if self.config.config_version != config.config_version or self.error is not None:
                    completed = False
                    break
                for row in self.egresses:
                    id_ = row["egress_id"]
                    if id_ in result and scopes[id_] == self._window_scopes.get(id_):
                        row["windows"].update({name: result[id_][name] for name in _LONG_WINDOWS})
            if completed:
                self._long_refreshed_at = time.monotonic()

    def _degrade(self, exc: sqlite3.Error) -> None:
        self.error = f"{type(exc).__name__}: {exc}"
        LOG.error("proxy monitor database degraded: %s", self.error)

    @staticmethod
    def _probe_plan(config: GatewayRuntimeConfig) -> tuple:
        targets = {}
        for id_, egress in _monitor_candidates(config).items():
            try:
                _probe_target(config, egress)
            except ValueError:
                continue  # The summary carries the configuration error.
            targets[id_] = egress
        return config.monitor, targets, config.receivers

    async def _run(self) -> None:
        semaphore = asyncio.Semaphore(self._probe_concurrency)

        async def probe(config: GatewayRuntimeConfig, upstream: EgressConfig) -> ProbeSample:
            async with semaphore:
                return await probe_upstream(config, upstream, resolver=self.resolver)

        while True:
            self._probe_event.clear()
            config = self.config
            settings, targets, receivers = self._probe_plan(config)
            if settings.enabled and targets:
                current_round = self.probe_round = self.completed_probe_round + 1
                self._probing = True
                try:
                    results = await asyncio.gather(*(probe(config, upstream) for upstream in targets.values()))
                    items = [
                        (upstream.id, endpoint_fingerprint(upstream), sample)
                        for upstream, sample in zip(targets.values(), results, strict=True)
                    ]
                    async with self._high_priority():
                        if (settings, targets, receivers) == self._probe_plan(self.config):
                            await self._refresh(samples=items)
                            if self.error is None:
                                self.completed_probe_round = current_round
                                self.last_probe_completed_at = time.time()
                finally:
                    self._probing = False
            else:
                async with self._high_priority():
                    await self._refresh()
            interval = self.config.monitor.interval_seconds
            if self.error is not None:
                cap = min(30.0, max(0.25, interval))
                delay = min(cap, 5.0 * 2 ** self._db_retry_step)
                self._db_retry_step = min(3, self._db_retry_step + 1)
                await asyncio.sleep(delay)
                continue
            now = time.time()
            expires = [
                end - now for egress in self.egresses
                if egress["manual_disabled"] and (end := egress["manual_disabled_until"]) is not None
            ]
            delay = random.uniform(0.8, 1.2) * interval
            if expires:
                delay = max(0.01, min(delay, min(expires)))
            try:
                await asyncio.wait_for(self._probe_event.wait(), timeout=delay)
            except TimeoutError:
                continue
