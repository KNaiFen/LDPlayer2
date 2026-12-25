import argparse
import asyncio
import hashlib
import hmac
import json
import logging
from pathlib import Path
import subprocess
import time
from typing import Any
from typing import Mapping
from typing import TYPE_CHECKING
from types import SimpleNamespace

from . import danted_config
from .config import (
    DDNS_SOURCE_ID_RE, DDNSReceiverConfig, DDNSReceiverTargetConfig, ReceiverEndpointConfig,
    atomic_write_bytes, ddns_v2_api_path, load_ddns_receiver_config,
)
from .danted_config import (
    CLIENT_PASS_LINE_RE, FROM_LINE_RE, MANAGED_BEGIN, MANAGED_END, MANAGED_STATE, MANAGED_TEMPLATE,
    SOCKSMETHOD_USERNAME_RE, ManagedSourcesConflict, _canonical_json_bytes, find_client_pass_blocks,
    managed_source_line, migrate_client_pass_template, normalize_ipv4, read_managed_sources,
    update_danted_client_pass_source,
)
from .shutdown import StopSignalHandlers

if TYPE_CHECKING:
    from fastapi import Request

LOG = logging.getLogger(__name__)
DANTED_RESTART_TIMEOUT_SECONDS = 30
MAX_MONITOR_UDP_PACKET_BYTES = 2048
MONITOR_PROBE_REQUEST_KIND = "ss2socks5-monitor-request-v1"
MONITOR_PROBE_RESPONSE_KIND = "ss2socks5-monitor-response-v1"


def cli() -> None:
    parser = argparse.ArgumentParser(
        prog="ss2socks5-ddns-receiver",
        description="Receive source IPv4 updates and update danted allowlist.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.json",
        help="path to JSON config file, default: config.json",
    )
    parser.add_argument(
        "--egress-name",
        help="SOCKS5 egress name whose ddns_api_port_lan should be used",
    )
    parser.add_argument(
        "--egress-index",
        type=int,
        help="SOCKS5 egress index whose ddns_api_port_lan should be used",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    try:
        config = load_ddns_receiver_config(args.config)
        ensure_receiver_config(config)
        port = select_receiver_api_port(
            config,
            egress_name=args.egress_name,
            egress_index=args.egress_index,
        )
        run_api(config, port, args.log_level)
    except (RuntimeError, ValueError, OSError) as exc:
        LOG.error("%s", exc)
        raise SystemExit(1) from exc


def run_api(config: DDNSReceiverConfig, port: int, log_level: str) -> None:
    asyncio.run(run_api_async(config, port, log_level))


async def run_api_async(
    config: DDNSReceiverConfig,
    port: int,
    log_level: str,
) -> None:
    if config.ddns.transport == "tcp":
        await _run_tcp_receiver(config, port)
        return
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError("uvicorn is required; install project dependencies") from exc

    app = create_app(config)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.ddns.receiver_listen_host,
            port=port,
            log_level=log_level.lower(),
        )
    )
    transport, _protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: MonitorUDPProbeProtocol(config),
        local_addr=(config.ddns.receiver_listen_host, port),
    )
    LOG.info(
        "DDNS receiver listening on %s:%s for TCP API and UDP monitor probes",
        config.ddns.receiver_listen_host,
        port,
    )
    try:
        await server.serve()
    finally:
        transport.close()


class DDNSOperationError(ValueError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


async def _apply_update(config, state, update_lock, update_config, *args):
    try:
        async with update_lock:
            update = asyncio.create_task(asyncio.to_thread(update_config, config, state, *args))
            try:
                return await asyncio.shield(update)
            except asyncio.CancelledError:
                await update
                raise
    except ManagedSourcesConflict as exc:
        raise DDNSOperationError(409, str(exc)) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        LOG.exception("failed to update danted allowlist")
        raise DDNSOperationError(500, str(exc)) from exc


async def dispatch_ddns_operation(config, state, update_lock, op: str, payload: dict[str, Any]):
    if op == "ddns_v1":
        try:
            ip = normalize_ipv4(str(payload.get("ip", "")))
        except ValueError as exc:
            raise DDNSOperationError(400, "invalid IPv4") from exc
        changed = await _apply_update(config, state, update_lock, update_danted_allowlist, ip)
        return {"ok": True, "ip": ip, "changed": changed}
    if op == "monitor_probe":
        try:
            nonce = parse_monitor_probe_body(
                _canonical_json_bytes(payload), expected_kind=MONITOR_PROBE_REQUEST_KIND,
                expected_protocol="tcp",
            )
        except (UnicodeError, ValueError) as exc:
            raise DDNSOperationError(400, "invalid monitor probe") from exc
        return {"ok": True, "kind": MONITOR_PROBE_RESPONSE_KIND, "protocol": "tcp", "nonce": nonce}
    if op == "ddns_v2":
        try:
            if type(payload.get("protocol_version")) is not int or payload["protocol_version"] != 2:
                raise ValueError("protocol_version must be 2")
            source_id, action = payload.get("source_id"), payload.get("action")
            if not isinstance(source_id, str) or not DDNS_SOURCE_ID_RE.fullmatch(source_id):
                raise ValueError("invalid source_id")
            if action not in ("upsert", "remove"):
                raise ValueError("invalid action")
            ip = None
            if action == "upsert":
                if not isinstance(payload.get("ip"), str):
                    raise ValueError("invalid IPv4")
                ip = normalize_ipv4(payload["ip"])
        except ValueError as exc:
            raise DDNSOperationError(400, str(exc)) from exc
        changed, sources = await _apply_update(
            config, state, update_lock, update_danted_managed_sources, source_id, ip,
        )
        return {"ok": True, "protocol_version": 2, "action": action, "source_id": source_id,
                "ip": ip, "changed": changed, "sources": sources}
    raise DDNSOperationError(400, "unsupported operation")


async def _run_tcp_receiver(config: DDNSReceiverConfig, port: int) -> None:
    from . import ddns_tcp

    state = SimpleNamespace(last_applied_active_ips=None, last_applied_content_hash=None)
    update_lock = asyncio.Lock()
    active = 0
    tasks: set[asyncio.Task] = set()

    async def handle(reader, writer):
        nonlocal active
        try:
            async def dispatch(op, body):
                try:
                    result = await dispatch_ddns_operation(config, state, update_lock, op, body)
                    return 200, result
                except DDNSOperationError as exc:
                    return exc.status, str(exc)

            await ddns_tcp.serve_connection(
                reader, writer, token=config.ddns.token,
                max_clock_skew_seconds=config.ddns.max_clock_skew_seconds, dispatch=dispatch,
            )
        finally:
            active -= 1

    def accept(reader, writer):
        nonlocal active
        if active >= 64:
            peer = writer.get_extra_info("peername")
            LOG.info("DDNS TCP peer=%s closed reason=connection_limit", peer)
            writer.close()
            return
        active += 1
        task = asyncio.create_task(handle(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    udp_transport, _protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: MonitorUDPProbeProtocol(config),
        local_addr=(config.ddns.receiver_listen_host, port),
    )
    server = await asyncio.start_server(accept, config.ddns.receiver_listen_host, port)
    LOG.info("DDNS TCP receiver listening on %s:%s", config.ddns.receiver_listen_host, port)
    stop = asyncio.Event()
    signals = StopSignalHandlers(stop)
    signals.install()
    serving = asyncio.create_task(server.serve_forever())
    stopping = asyncio.create_task(stop.wait())
    try:
        await stopping
    finally:
        signals.close()
        serving.cancel()
        stopping.cancel()
        await asyncio.gather(serving, stopping, return_exceptions=True)
        server.close()
        await server.wait_closed()
        udp_transport.close()
        for task in tuple(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _read_limited_body(request: "Request", max_bytes: int = 65536) -> bytes | None:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if not 0 <= int(length) <= max_bytes:
                return None
        except ValueError:
            return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            return None
        body.extend(chunk)
    return bytes(body)


def create_app(config: DDNSReceiverConfig):
    try:
        from fastapi import FastAPI
        from fastapi import HTTPException
        from fastapi import Request
        from fastapi import Response
    except ImportError as exc:
        raise RuntimeError("fastapi is required; install project dependencies") from exc

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    update_lock = asyncio.Lock()
    app.state.last_applied_active_ips = None
    app.state.last_applied_content_hash = None

    async def operation(op: str, payload: dict[str, Any]):
        try:
            return await dispatch_ddns_operation(config, app.state, update_lock, op, payload)
        except DDNSOperationError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.post(config.ddns.api_path, response_model=None)
    async def sync_source_ip(request: Request) -> dict[str, Any] | Response:
        body = await _read_limited_body(request)
        if body is None:
            return Response(status_code=413)
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("expected object")
        except (UnicodeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid IPv4") from None
        return await operation("ddns_v1", payload)

    @app.post(config.ddns.monitor_probe_path, response_model=None)
    async def monitor_probe(request: Request) -> dict[str, Any] | Response:
        body = await _read_limited_body(request)
        if body is None:
            return Response(status_code=413)
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("expected object")
        except (UnicodeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid monitor probe") from None
        return await operation("monitor_probe", payload)

    @app.post(ddns_v2_api_path(config.ddns.api_path), response_model=None)
    async def sync_managed_source(request: Request) -> dict[str, Any] | Response:
        body = await _read_limited_body(request)
        if body is None:
            return Response(status_code=413)
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="protocol_version must be 2")
        except UnicodeError:
            raise HTTPException(status_code=400, detail="invalid v2 request") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await operation("ddns_v2", payload)

    return app


class MonitorUDPProbeProtocol(asyncio.DatagramProtocol):
    def __init__(self, config: DDNSReceiverConfig):
        self.config = config
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.transport is None:
            return
        response = build_monitor_udp_probe_response(self.config, data)
        if response is None:
            return
        self.transport.sendto(response, addr)


def monitor_probe_body(
    nonce: str,
    *,
    kind: str = MONITOR_PROBE_REQUEST_KIND,
    protocol: str,
) -> bytes:
    return _canonical_json_bytes(
        {
            "kind": kind,
            "protocol": protocol,
            "nonce": normalize_monitor_nonce(nonce),
        }
    )


def parse_monitor_probe_body(
    body: bytes,
    *,
    expected_kind: str,
    expected_protocol: str,
) -> str:
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("monitor probe body must be an object")
    if payload.get("kind") != expected_kind:
        raise ValueError("monitor probe kind mismatch")
    if payload.get("protocol") != expected_protocol:
        raise ValueError("monitor probe protocol mismatch")
    return normalize_monitor_nonce(payload.get("nonce"))


def monitor_udp_probe_request(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    nonce: str,
    *,
    timestamp: int | None = None,
) -> bytes:
    return monitor_udp_probe_packet(
        config,
        nonce,
        kind=MONITOR_PROBE_REQUEST_KIND,
        protocol="udp",
        timestamp=timestamp,
    )


def monitor_udp_probe_response(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    nonce: str,
    *,
    timestamp: int | None = None,
) -> bytes:
    return monitor_udp_probe_packet(
        config,
        nonce,
        kind=MONITOR_PROBE_RESPONSE_KIND,
        protocol="udp",
        timestamp=timestamp,
    )


def monitor_udp_probe_packet(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    nonce: str,
    *,
    kind: str,
    protocol: str,
    timestamp: int | None = None,
) -> bytes:
    settings = config.ddns if isinstance(config, DDNSReceiverConfig) else config
    if not settings.token:
        raise ValueError("ddns.token is required for monitor probe authentication")
    timestamp = int(time.time()) if timestamp is None else int(timestamp)
    body = monitor_probe_body(nonce, kind=kind, protocol=protocol)
    envelope = {
        "timestamp": timestamp,
        "signature": ddns_signature(settings.token, str(timestamp), body),
        "body": json.loads(body.decode("utf-8")),
    }
    return _canonical_json_bytes(envelope)


def build_monitor_udp_probe_response(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    data: bytes,
    *,
    now: float | None = None,
) -> bytes | None:
    try:
        nonce = parse_monitor_udp_probe_packet(
            config,
            data,
            expected_kind=MONITOR_PROBE_REQUEST_KIND,
            expected_protocol="udp",
            now=now,
        )
        return monitor_udp_probe_response(config, nonce)
    except ValueError:
        return None


def verify_monitor_udp_probe_response(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    data: bytes,
    nonce: str,
    *,
    now: float | None = None,
) -> bool:
    try:
        response_nonce = parse_monitor_udp_probe_packet(
            config,
            data,
            expected_kind=MONITOR_PROBE_RESPONSE_KIND,
            expected_protocol="udp",
            now=now,
        )
    except ValueError:
        return False
    return hmac.compare_digest(response_nonce, normalize_monitor_nonce(nonce))


def parse_monitor_udp_probe_packet(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    data: bytes,
    *,
    expected_kind: str,
    expected_protocol: str,
    now: float | None = None,
) -> str:
    if len(data) > MAX_MONITOR_UDP_PACKET_BYTES:
        raise ValueError("monitor UDP packet is too large")
    settings = config.ddns if isinstance(config, DDNSReceiverConfig) else config
    if not settings.token:
        raise ValueError("ddns.token is required for monitor probe authentication")
    envelope = json.loads(data.decode("utf-8"))
    if not isinstance(envelope, dict):
        raise ValueError("monitor UDP packet must be an object")
    try:
        timestamp = int(envelope.get("timestamp"))
    except (OverflowError, TypeError, ValueError):
        raise ValueError("monitor UDP timestamp is invalid") from None
    now = time.time() if now is None else now
    if abs(now - timestamp) > settings.max_clock_skew_seconds:
        raise ValueError("monitor UDP timestamp is outside allowed clock skew")
    signature = str(envelope.get("signature", ""))
    body = envelope.get("body")
    if not isinstance(body, dict):
        raise ValueError("monitor UDP body must be an object")
    body_bytes = _canonical_json_bytes(body)
    expected_signature = ddns_signature(settings.token, str(timestamp), body_bytes)
    if not hmac.compare_digest(signature.encode("utf-8", errors="surrogatepass"), expected_signature.encode("ascii")):
        raise ValueError("monitor UDP signature mismatch")
    return parse_monitor_probe_body(
        body_bytes,
        expected_kind=expected_kind,
        expected_protocol=expected_protocol,
    )


def normalize_monitor_nonce(value: Any) -> str:
    nonce = str(value).strip()
    if not nonce or len(nonce) > 128:
        raise ValueError("monitor probe nonce must be 1-128 characters")
    return nonce


def ensure_receiver_config(config: DDNSReceiverConfig) -> None:
    if not config.ddns.token:
        raise ValueError("ddns.token is required for ddns receiver")


def verify_ddns_request_auth(
    config: DDNSReceiverConfig | ReceiverEndpointConfig,
    headers: Mapping[str, str],
    body: bytes,
    *,
    now: float | None = None,
) -> bool:
    settings = config.ddns if isinstance(config, DDNSReceiverConfig) else config
    signature = headers.get(settings.header_name, "")
    timestamp_text = headers.get(settings.timestamp_header_name, "")
    if not settings.token or not signature or not timestamp_text or not timestamp_text.isascii():
        return False
    try:
        timestamp = int(timestamp_text)
    except ValueError:
        return False
    now = time.time() if now is None else now
    if abs(now - timestamp) > settings.max_clock_skew_seconds:
        return False
    expected = ddns_signature(settings.token, timestamp_text, body)
    return hmac.compare_digest(signature.encode("utf-8"), expected.encode("ascii"))


def ddns_signature(token: str, timestamp: str, body: bytes) -> str:
    message = timestamp.encode("ascii") + b"." + body
    return hmac.new(
        token.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def select_receiver_ddns_api_port(
    config: DDNSReceiverConfig,
    *,
    egress_name: str | None = None,
    egress_index: int | None = None,
) -> int:
    if egress_name is not None and egress_index is not None:
        raise ValueError("use only one of --egress-name or --egress-index")

    candidates = [
        upstream
        for upstream in config.upstream_socks5
        if upstream.ddns_api_port_lan
    ]
    if egress_name is not None:
        candidates = [item for item in candidates if item.name == egress_name]
    if egress_index is not None:
        candidates = [item for item in candidates if item.index == egress_index]

    if not candidates:
        raise ValueError("no matching SOCKS5 egress has ddns_api_port_lan configured")
    if len(candidates) > 1:
        labels = ", ".join(egress_label(item) for item in candidates)
        raise ValueError(
            "multiple SOCKS5 egress entries have ddns_api_port_lan configured; "
            f"select one with --egress-name or --egress-index: {labels}"
        )
    ddns_api_port_lan = candidates[0].ddns_api_port_lan
    if ddns_api_port_lan is None:
        raise ValueError(
            "selected SOCKS5 egress does not have ddns_api_port_lan configured"
        )
    return ddns_api_port_lan


def select_receiver_api_port(
    config: DDNSReceiverConfig,
    *,
    egress_name: str | None = None,
    egress_index: int | None = None,
) -> int:
    return select_receiver_ddns_api_port(
        config,
        egress_name=egress_name,
        egress_index=egress_index,
    )


def egress_label(upstream: DDNSReceiverTargetConfig) -> str:
    host = upstream.host or "<receiver>"
    return (
        f"#{upstream.index} {upstream.name} {host} "
        f"lan:{upstream.ddns_api_port_lan} wan:{upstream.ddns_api_port_wan}"
    )


# Keep the Receiver's I/O hooks and existing call signatures at the original import path.
def update_danted_allowlist(config: DDNSReceiverConfig, state: Any, ip: str) -> bool:
    return danted_config.update_danted_allowlist(config, state, ip, apply=apply_danted_config)


def update_danted_managed_sources(
    config: DDNSReceiverConfig, state: Any, source_id: str, ip: str | None,
) -> tuple[bool, dict[str, str]]:
    return danted_config.update_danted_managed_sources(
        config, state, source_id, ip, apply=apply_danted_config, write=atomic_write_bytes,
    )


def apply_danted_config(
    config: DDNSReceiverConfig, state: Any, path: Path, original: bytes, candidate: bytes,
    active_ips: tuple[str, ...], *, state_only: bool = False,
) -> bool:
    return danted_config.apply_danted_config(
        config, state, path, original, candidate, active_ips, state_only=state_only,
        restart=restart_danted, write=atomic_write_bytes,
    )


def restart_danted(command: tuple[str, ...]) -> None:
    subprocess.run(
        list(command),
        check=True,
        timeout=DANTED_RESTART_TIMEOUT_SECONDS,
    )


if __name__ == "__main__":
    cli()
