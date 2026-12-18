from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import random
import secrets
import sqlite3
import threading
import time
from typing import Literal

from .config import GatewayRuntimeConfig, UpstreamSocks5Config
from .ddns_receiver import (
    MONITOR_PROBE_RESPONSE_KIND, monitor_probe_body,
    monitor_udp_probe_request, verify_monitor_udp_probe_response,
)
from .ddns_sender import ddns_auth_headers
from .shadowsocks import encode_target_address, parse_target_from_bytes
from .socks5_client import (
    connect_via_socks5, udp_associate_via_socks5, unwrap_socks5_udp_payload,
    wrap_socks5_udp_payload,
)


LOG = logging.getLogger(__name__)
WINDOWS = {"10m": 600, "1h": 3600, "24h": 86400, "7d": 604800}
DisableTarget = Literal["manual", "auto", "all"]


@dataclass(frozen=True)
class ProbeSample:
    timestamp: float
    ok: bool
    latency_ms: float | None = None
    error: str | None = None


async def probe_upstream(
    config: GatewayRuntimeConfig,
    upstream: UpstreamSocks5Config,
) -> ProbeSample:
    if config.monitor.probe_mode == "receiver_tcp":
        return await probe_receiver(config, upstream, include_udp=False)
    if config.monitor.probe_mode == "receiver_tcp_udp":
        return await probe_receiver(config, upstream, include_udp=True)
    return await probe_tcp_connect(
        upstream,
        config.monitor.target_host,
        config.monitor.target_port,
        config.monitor.timeout_seconds,
    )


async def probe_tcp_connect(
    upstream: UpstreamSocks5Config,
    target_host: str,
    target_port: int,
    timeout_seconds: float,
) -> ProbeSample:
    started_at = time.perf_counter()
    timestamp = time.time()
    writer = None
    try:
        _reader, writer = await connect_via_socks5(
            upstream,
            target_host,
            target_port,
            timeout_seconds,
        )
        latency_ms = (time.perf_counter() - started_at) * 1000
        return ProbeSample(timestamp=timestamp, ok=True, latency_ms=latency_ms)
    except Exception as exc:
        return ProbeSample(
            timestamp=timestamp,
            ok=False,
            latency_ms=None,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def probe_receiver(
    config: GatewayRuntimeConfig,
    upstream: UpstreamSocks5Config,
    *,
    include_udp: bool,
) -> ProbeSample:
    started_at = time.perf_counter()
    timestamp = time.time()
    nonce = secrets.token_urlsafe(24)
    try:
        target_host, target_port = receiver_probe_target(config, upstream)
        probe_calls = [
            probe_receiver_tcp(config, upstream, target_host, target_port, nonce)
        ]
        protocols = ["tcp"]
        if include_udp:
            probe_calls.append(
                probe_receiver_udp(config, upstream, target_host, target_port, nonce)
            )
            protocols.append("udp")
        results = await asyncio.gather(
            *probe_calls,
            return_exceptions=True,
        )
        errors = [
            f"{protocol}: {type(result).__name__}: {result}"
            for protocol, result in zip(protocols, results, strict=True)
            if isinstance(result, Exception)
        ]
        if errors:
            return ProbeSample(
                timestamp=timestamp,
                ok=False,
                latency_ms=None,
                error="; ".join(errors),
            )
        latency_ms = (time.perf_counter() - started_at) * 1000
        return ProbeSample(timestamp=timestamp, ok=True, latency_ms=latency_ms)
    except Exception as exc:
        return ProbeSample(
            timestamp=timestamp,
            ok=False,
            latency_ms=None,
            error=f"{type(exc).__name__}: {exc}",
        )


def receiver_probe_target(
    config: GatewayRuntimeConfig,
    upstream: UpstreamSocks5Config,
) -> tuple[str, int]:
    host = upstream.monitor_probe_host or "127.0.0.1"
    receiver = config.receivers[upstream.receiver_id]
    port = upstream.monitor_probe_port or receiver.ddns_api_port_lan or upstream.ddns_api_port_lan
    if port is None:
        raise ValueError(
            f"{upstream.name} receiver monitor requires "
            "ddns_api_port_lan or monitor_probe_port"
        )
    return host, port


async def probe_receiver_tcp(
    config: GatewayRuntimeConfig,
    upstream: UpstreamSocks5Config,
    target_host: str,
    target_port: int,
    nonce: str,
) -> None:
    receiver = config.receivers[upstream.receiver_id]
    if not receiver.token:
        raise ValueError("receiver token is required for monitor")
    writer = None
    try:
        reader, writer = await connect_via_socks5(
            upstream,
            target_host,
            target_port,
            config.monitor.timeout_seconds,
        )
        body = monitor_probe_body(nonce, protocol="tcp")
        headers = {
            "Host": f"{target_host}:{target_port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "User-Agent": "ss2socks5-monitor",
            **ddns_auth_headers(receiver, body),
        }
        request_head = (
            f"POST {receiver.monitor_probe_path} HTTP/1.1\r\n"
            + "\r\n".join(f"{name}: {value}" for name, value in headers.items())
            + "\r\n\r\n"
        )
        writer.write(request_head.encode("ascii") + body)
        await asyncio.wait_for(writer.drain(), timeout=config.monitor.timeout_seconds)
        response_body = await read_http_response_body(
            reader,
            config.monitor.timeout_seconds,
        )
        payload = json.loads(response_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("monitor TCP response body must be an object")
        if payload.get("kind") != MONITOR_PROBE_RESPONSE_KIND:
            raise ValueError("monitor TCP response kind mismatch")
        if payload.get("protocol") != "tcp":
            raise ValueError("monitor TCP response protocol mismatch")
        if payload.get("nonce") != nonce:
            raise ValueError("monitor TCP response nonce mismatch")
        if payload.get("ok") is not True:
            raise ValueError("monitor TCP response is not ok")
    finally:
        if writer is not None:
            await close_writer(writer)


async def read_http_response_body(
    reader: asyncio.StreamReader,
    timeout_seconds: float,
) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=timeout_seconds)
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
    content_length = int(content_length_text)
    if len(body) < content_length:
        body += await asyncio.wait_for(
            reader.readexactly(content_length - len(body)),
            timeout=timeout_seconds,
        )
    return body[:content_length]


class UDPProbeClientProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.queue.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        self.queue.put_nowait(exc)  # type: ignore[arg-type]


async def probe_receiver_udp(
    config: GatewayRuntimeConfig,
    upstream: UpstreamSocks5Config,
    target_host: str,
    target_port: int,
    nonce: str,
) -> None:
    receiver = config.receivers[upstream.receiver_id]
    if not receiver.token:
        raise ValueError("receiver token is required for monitor")
    association = None
    transport: asyncio.DatagramTransport | None = None
    try:
        association = await udp_associate_via_socks5(
            upstream,
            config.monitor.timeout_seconds,
        )
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.create_datagram_endpoint(
            UDPProbeClientProtocol,
            remote_addr=(association.relay_host, association.relay_port),
        )
        request = encode_target_address(
            target_host,
            target_port,
        ) + monitor_udp_probe_request(receiver, nonce)
        transport.sendto(wrap_socks5_udp_payload(request))
        response_packet = await asyncio.wait_for(
            protocol.queue.get(),
            timeout=config.monitor.timeout_seconds,
        )
        if isinstance(response_packet, Exception):
            raise response_packet
        plaintext = unwrap_socks5_udp_payload(response_packet)
        _source_host, _source_port, payload_offset = parse_target_from_bytes(plaintext)
        response_body = plaintext[payload_offset:]
        if not verify_monitor_udp_probe_response(receiver, response_body, nonce):
            raise ValueError("monitor UDP response authentication failed")
    finally:
        if transport is not None:
            transport.close()
        if association is not None:
            await close_writer(association.writer)


async def close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass



class SQLiteHealthStore:
    """The monitor owns this store. One lock covers every SQLite transaction."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._initialized = False

    @contextmanager
    def _transaction(self):
        with self._lock, closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if not self._initialized:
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
                self._initialized = True
            yield db

    def add_batch(
        self, core_id: str, items: list[tuple[str, str, ProbeSample]],
        *, config: GatewayRuntimeConfig | None = None,
    ) -> tuple[set[str], list[dict]] | None:
        now = time.time()
        with self._transaction() as db:
            db.executemany(
                """INSERT INTO probe_samples
                (timestamp, core_id, egress_id, endpoint_fingerprint, ok, latency_ms, error)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [(s.timestamp, core_id, id_, fingerprint, s.ok, s.latency_ms, s.error) for id_, fingerprint, s in items],
            )
            retention = max(
                *WINDOWS.values(),
                config.monitor.auto_disable_window_seconds if config else 0,
                config.monitor.auto_disable_recovery_window_seconds if config else 0,
            )
            self.prune(db, core_id, now - retention)
            if config is not None:
                return self._summarize(db, config, now, evaluate=True)
        return None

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
        return self.summary(config)[0]

    def summary(self, config: GatewayRuntimeConfig) -> tuple[set[str], list[dict]]:
        with self._transaction() as db:
            return self._summarize(db, config, time.time(), evaluate=False)

    def _summarize(self, db, config, now, *, evaluate) -> tuple[set[str], list[dict]]:
        disabled = set()
        summaries = []
        settings = config.monitor
        monitored = {s.egress_id for s in config.slots if s.enabled and s.monitor_enabled}
        rows = {
            row["egress_id"]: row for row in db.execute(
                "SELECT * FROM egress_disables WHERE core_id = ?", (config.core_id,),
            )
        }
        for id_, egress in (config.direct_egresses | config.socks5_egresses).items():
            state = dict(rows[id_]) if id_ in rows else {}
            manual_until = state.get("manual_disabled_until")
            manual = bool(state.get("manual_disabled")) and (manual_until is None or now < manual_until)
            windows = {name: _window(None) for name in WINDOWS}
            recent = None
            auto_until = auto_reason = auto_released = None
            auto = False
            if isinstance(egress, UpstreamSocks5Config):
                fingerprint = f"{egress.host}:{egress.port}"
                params = (config.core_id, id_, fingerprint)
                windows = {name: self._stats(db, params, now - seconds, now) for name, seconds in WINDOWS.items()}
                recent = db.execute("""
                    SELECT timestamp, ok, latency_ms, error FROM probe_samples
                    WHERE core_id = ? AND egress_id = ? AND endpoint_fingerprint = ?
                    ORDER BY timestamp DESC, id DESC LIMIT 1
                """, params).fetchone()
                if state.get("auto_endpoint_fingerprint") == fingerprint:
                    auto_until = state.get("auto_disabled_until")
                    auto_reason = state.get("auto_reason")
                    auto_released = state.get("auto_released_at")
                if settings.auto_disable_enabled:
                    if auto_until is not None:
                        recovery_start = max(now - settings.auto_disable_recovery_window_seconds, state["auto_created_at"])
                        healthy = self._stats(db, params, recovery_start, now)
                        recovered = (
                            now >= auto_until
                            and healthy["samples"] >= settings.auto_disable_recovery_min_samples
                            and healthy["health_rate"] >= settings.auto_disable_health_threshold
                        )
                        auto = not recovered
                        if recovered and evaluate:
                            auto_until = None
                            auto_released = now
                            auto_reason = "health recovered"
                            db.execute("""
                                UPDATE egress_disables SET auto_disabled_until = NULL,
                                auto_released_at = ?, auto_reason = ? WHERE core_id = ? AND egress_id = ?
                            """, (now, auto_reason, config.core_id, id_))
                    elif evaluate and id_ in monitored and (
                        auto_released is None or now - auto_released >= settings.auto_disable_window_seconds
                    ):
                        health = self._stats(db, params, now - settings.auto_disable_window_seconds, now)
                        if (
                            health["samples"] >= settings.auto_disable_min_samples
                            and health["health_rate"] < settings.auto_disable_health_threshold
                        ):
                            auto = True
                            auto_until = now + settings.auto_disable_duration_seconds
                            auto_reason = f"health {health['health_rate']:.1f}% below {settings.auto_disable_health_threshold:.1f}%"
                            db.execute("""
                                INSERT INTO egress_disables
                                (core_id, egress_id, auto_endpoint_fingerprint, auto_disabled_until, auto_reason, auto_created_at)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(core_id, egress_id) DO UPDATE SET
                                    auto_endpoint_fingerprint = excluded.auto_endpoint_fingerprint,
                                    auto_disabled_until = excluded.auto_disabled_until,
                                    auto_reason = excluded.auto_reason, auto_created_at = excluded.auto_created_at,
                                    auto_released_at = NULL
                            """, (*params, auto_until, auto_reason, now))
            if manual or auto:
                disabled.add(id_)
            summaries.append({
                "egress_id": id_, "name": egress.name, "disabled": manual or auto,
                "windows": windows,
                "last_ok": bool(recent["ok"]) if recent else None,
                "last_latency_ms": recent["latency_ms"] if recent else None,
                "last_probe_at": recent["timestamp"] if recent else None,
                "last_error": recent["error"] if recent else None,
                "manual_disabled": manual, "manual_disabled_until": manual_until,
                "manual_reason": state.get("manual_reason"),
                "auto_disabled": auto, "auto_disabled_until": auto_until, "auto_reason": auto_reason,
            })
        return disabled, summaries

    def _stats(self, db, params, since, now) -> dict:
        return _window(db.execute("""
            SELECT count(*), sum(ok), avg(latency_ms) FROM probe_samples
            WHERE core_id = ? AND egress_id = ? AND endpoint_fingerprint = ?
                AND timestamp BETWEEN ? AND ?
        """, (*params, since, now)).fetchone())


def _window(row) -> dict:
    samples, success, latency = row if row is not None else (0, None, None)
    health = 100 * success / samples if samples else None
    return {
        "samples": samples, "health_rate": health,
        "failure_rate": 100 - health if health is not None else None,
        "avg_latency_ms": latency,
    }


class ProxyMonitorService:
    def __init__(self, path: Path, on_state_change) -> None:
        self.store = SQLiteHealthStore(path)
        self.on_state_change = on_state_change
        self.config: GatewayRuntimeConfig | None = None
        self.disabled_egress_ids: set[str] = set()
        self.egresses: list[dict] = []
        self.error: str | None = None
        self._lock = asyncio.Lock()
        self._probe_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._probing = False

    async def configure(self, config: GatewayRuntimeConfig) -> None:
        if not config.enabled:
            await self.stop()
        async with self._lock:
            previous = self.config
            self.config = config
            await self._refresh(notify=False)
        if config.enabled:
            if self._task is None:
                self._task = asyncio.create_task(self._run())
            elif previous and self._probe_plan(previous) != self._probe_plan(config):
                self._probe_event.set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._probe_event.clear()

    def trigger_probe_now(self) -> None:
        if self._task is not None and self.config.monitor.enabled and not self._probing:
            self._probe_event.set()

    async def set_manual_disable(self, egress_id: str, duration_seconds: float | None, reason: str) -> None:
        async with self._lock:
            await self._modify(self.store.set_manual_disable, egress_id, duration_seconds, reason)

    async def release_disable(self, egress_id: str, target: DisableTarget, reason: str) -> None:
        async with self._lock:
            await self._modify(self.store.release_disable, egress_id, target, reason)

    async def _modify(self, operation, egress_id, *args) -> None:
        try:
            await asyncio.to_thread(operation, self.config.core_id, egress_id, *args)
        except sqlite3.Error as exc:
            self._degrade(exc)
            raise
        await self._refresh(raise_on_error=True)
        self._probe_event.set()

    async def _refresh(self, *, notify=True, raise_on_error=False, samples=None) -> None:
        try:
            if samples is None:
                result = await asyncio.to_thread(self.store.summary, self.config)
            else:
                result = await asyncio.to_thread(
                    self.store.add_batch, self.config.core_id, samples, config=self.config,
                )
        except sqlite3.Error as exc:
            self._degrade(exc)
            if raise_on_error:
                raise
            return
        disabled, self.egresses = result
        changed = disabled != self.disabled_egress_ids
        self.disabled_egress_ids = disabled
        self.error = None
        if notify and changed:
            await self.on_state_change()

    def _degrade(self, exc: sqlite3.Error) -> None:
        self.error = f"{type(exc).__name__}: {exc}"
        LOG.error("proxy monitor database degraded: %s", self.error)

    @staticmethod
    def _probe_plan(config: GatewayRuntimeConfig) -> tuple:
        targets = {
            slot.egress_id: config.socks5_egresses[slot.egress_id]
            for slot in config.slots if slot.enabled and slot.monitor_enabled and slot.egress_type == "socks5"
        }
        return config.monitor, targets, config.receivers

    async def _run(self) -> None:
        while True:
            self._probe_event.clear()
            config = self.config
            settings, targets, receivers = self._probe_plan(config)
            if settings.enabled and targets:
                self._probing = True
                try:
                    results = await asyncio.gather(*(probe_upstream(config, upstream) for upstream in targets.values()))
                    items = [
                        (upstream.id, f"{upstream.host}:{upstream.port}", sample)
                        for upstream, sample in zip(targets.values(), results, strict=True)
                    ]
                    async with self._lock:
                        if (settings, targets, receivers) == self._probe_plan(self.config):
                            await self._refresh(samples=items)
                finally:
                    self._probing = False
            else:
                async with self._lock:
                    await self._refresh()
            now = time.time()
            expires = [
                end - now for egress in self.egresses
                if egress["manual_disabled"] and (end := egress["manual_disabled_until"]) is not None
            ]
            delay = random.uniform(0.8, 1.2) * self.config.monitor.interval_seconds
            if expires:
                delay = max(0.01, min(delay, min(expires)))
            try:
                await asyncio.wait_for(self._probe_event.wait(), timeout=delay)
            except TimeoutError:
                continue
