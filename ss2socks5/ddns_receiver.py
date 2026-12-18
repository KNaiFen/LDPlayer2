import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
from pathlib import Path
import re
import subprocess
import time
from typing import Any
from typing import Mapping

from .config import (
    DDNS_SOURCE_ID_RE, DDNSReceiverConfig, DDNSReceiverTargetConfig, ReceiverEndpointConfig,
    atomic_write_bytes, ddns_v2_api_path, load_ddns_receiver_config,
)


LOG = logging.getLogger(__name__)
CLIENT_PASS_LINE_RE = re.compile(r"^\s*client\s+pass\b", re.I)
FROM_LINE_RE = re.compile(r"^(\s*)from\s*:.*$")
SOCKSMETHOD_USERNAME_RE = re.compile(r"^\s*socksmethod\s*:\s*username\b", re.I)
MANAGED_BEGIN = "# BEGIN SS2SOCKS5 MANAGED SOURCES"
MANAGED_END = "# END SS2SOCKS5 MANAGED SOURCES"
MANAGED_STATE = "# ss2socks5-state: "
MANAGED_TEMPLATE = "# ss2socks5-template: "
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

    async def apply_update(update_config, *args):
        try:
            async with update_lock:
                update = asyncio.create_task(asyncio.to_thread(update_config, config, app.state, *args))
                try:
                    return await asyncio.shield(update)
                except asyncio.CancelledError:
                    await update
                    raise
        except ManagedSourcesConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (OSError, RuntimeError, ValueError) as exc:
            LOG.exception("failed to update danted allowlist")
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post(config.ddns.api_path, response_model=None)
    async def sync_source_ip(request: Request) -> dict[str, Any] | Response:
        body = await request.body()
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("expected object")
            ip = normalize_ipv4(str(payload.get("ip", "")))
        except (UnicodeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid IPv4") from None

        changed = await apply_update(update_danted_allowlist, ip)
        return {"ok": True, "ip": ip, "changed": changed}

    @app.post(config.ddns.monitor_probe_path, response_model=None)
    async def monitor_probe(request: Request) -> dict[str, Any] | Response:
        body = await request.body()
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            nonce = parse_monitor_probe_body(
                body,
                expected_kind=MONITOR_PROBE_REQUEST_KIND,
                expected_protocol="tcp",
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid monitor probe") from None
        return {
            "ok": True,
            "kind": MONITOR_PROBE_RESPONSE_KIND,
            "protocol": "tcp",
            "nonce": nonce,
        }

    @app.post(ddns_v2_api_path(config.ddns.api_path), response_model=None)
    async def sync_managed_source(request: Request) -> dict[str, Any] | Response:
        body = await request.body()
        if not verify_ddns_request_auth(config, request.headers, body):
            return Response(status_code=404)
        try:
            payload = json.loads(body.decode("utf-8"))
            if (not isinstance(payload, dict) or type(payload.get("protocol_version")) is not int
                    or payload["protocol_version"] != 2):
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
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        changed, sources = await apply_update(update_danted_managed_sources, source_id, ip)
        return {
            "ok": True, "protocol_version": 2, "action": action, "source_id": source_id,
            "ip": ip, "changed": changed, "sources": sources,
        }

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


def _canonical_json_bytes(payload: dict[str, Any] | list[str]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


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


class ManagedSourcesConflict(RuntimeError):
    pass


def update_danted_allowlist(config: DDNSReceiverConfig, state: Any, ip: str) -> bool:
    path = Path(config.ddns.danted_config_path)
    original = path.read_bytes()
    if MANAGED_BEGIN.encode() in original or MANAGED_END.encode() in original:
        raise ManagedSourcesConflict("danted uses v2 managed sources; v1 updates are forbidden")
    candidate, _ = update_danted_client_pass_source(original.decode("utf-8"), ip)
    return apply_danted_config(config, state, path, original, candidate.encode("utf-8"), (ip,))


def read_managed_sources(state_line: str, template_line: str) -> tuple[dict[str, str], Any]:
    if not state_line.startswith(MANAGED_STATE) or not template_line.startswith(MANAGED_TEMPLATE):
        raise ValueError("missing danted managed state or template")
    entries = json.loads(state_line[len(MANAGED_STATE):], object_pairs_hook=tuple)
    if not isinstance(entries, tuple):
        raise ValueError("danted managed state must be a JSON object")
    sources = {}
    for source_id, ip in entries:
        if (not DDNS_SOURCE_ID_RE.fullmatch(source_id) or source_id in sources
                or not isinstance(ip, str) or normalize_ipv4(ip) != ip):
            raise ValueError("invalid danted managed source")
        sources[source_id] = ip
    return sources, json.loads(template_line[len(MANAGED_TEMPLATE):])


def managed_source_line(template: Any) -> int:
    if (not isinstance(template, list) or not template
            or any(not isinstance(line, str) or "\r" in line or "\n" in line for line in template)
            or any(line.startswith((MANAGED_STATE, MANAGED_TEMPLATE)) or MANAGED_BEGIN in line or MANAGED_END in line
                   for line in template)
            or find_client_pass_blocks(template) != [(0, len(template))]):
        raise ValueError("invalid danted managed template")
    from_lines = [index for index, line in enumerate(template) if FROM_LINE_RE.match(line)]
    if len(from_lines) != 1 or not re.match(r"^\s*from\s*:\s*\{IP\}/32\s+\S", template[from_lines[0]]):
        raise ValueError("invalid danted managed template from line")
    return from_lines[0]


def migrate_client_pass_template(lines: list[str]) -> tuple[int, int, list[str]]:
    blocks = find_client_pass_blocks(lines)
    username_blocks = [
        (start, end) for start, end in blocks
        if any(SOCKSMETHOD_USERNAME_RE.match(line) for line in lines[start:end])
    ]
    selected = username_blocks or blocks
    if len(selected) != 1:
        raise ValueError("v2 migration requires one unambiguous danted client pass block")
    start, end = selected[0]
    template = [line.rstrip("\r\n") for line in lines[start:end]]
    for index, line in enumerate(template):
        if match := FROM_LINE_RE.fullmatch(line):
            source = re.fullmatch(r"(\s*from\s*:\s*)\S+(\s+\S.*)", line)
            template[index] = (
                f"{source[1]}{{IP}}/32{source[2]}" if source else
                f"{match[1]}from: {{IP}}/32 port 1-65535 to: 0.0.0.0/0"
            )
            return start, end, template
    raise ValueError("danted client pass from line not found")


def update_danted_managed_sources(
    config: DDNSReceiverConfig, state: Any, source_id: str, ip: str | None,
) -> tuple[bool, dict[str, str]]:
    path = Path(config.ddns.danted_config_path)
    original = path.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    markers = [index for index, line in enumerate(lines) if MANAGED_BEGIN in line or MANAGED_END in line]
    if markers:
        if len(markers) != 2:
            raise ValueError("invalid danted managed sources markers")
        start, last = markers
        if last < start + 3 or lines[start].strip() != MANAGED_BEGIN or lines[last].strip() != MANAGED_END:
            raise ValueError("invalid danted managed sources markers")
        end = last + 1
        sources, template = read_managed_sources(lines[start + 1], lines[start + 2])
        if any(line.startswith((MANAGED_STATE, MANAGED_TEMPLATE)) for line in lines[start + 3:last]):
            raise ValueError("duplicate danted managed state or template")
    else:
        if ip is None:
            return False, {}
        start, end, template = migrate_client_pass_template(lines)
        sources = {}
    from_index = managed_source_line(template)

    removed = sources.pop(source_id, None) if ip is None else None
    if ip is not None:
        sources[source_id] = ip
    sources = dict(sorted(sources.items()))
    active_ips = tuple(sorted(set(sources.values())))
    if ip is None and removed is None:
        apply_danted_config(config, state, path, original, original, active_ips)
        return False, sources
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    managed = [
        MANAGED_BEGIN,
        MANAGED_STATE + _canonical_json_bytes(sources).decode("utf-8"),
        MANAGED_TEMPLATE + _canonical_json_bytes(template).decode("utf-8"),
        *(line.replace("{IP}/32", f"{active_ip}/32", 1) if index == from_index else line
          for active_ip in active_ips for index, line in enumerate(template)),
        MANAGED_END,
    ]
    if lines[end - 1].endswith("\n"):
        managed.append("")
    managed_text = newline.join(managed)
    managed_lines = managed_text.splitlines(keepends=True)
    candidate = ("".join(lines[:start]) + managed_text + "".join(lines[end:])).encode("utf-8")
    state_only = bool(markers) and (
        lines[start] == managed_lines[0] and lines[start + 2:end] == managed_lines[2:]
    )
    if not markers:
        backup = path.with_name(path.name + ".pre-v2.bak")
        if not backup.exists():
            atomic_write_bytes(backup, original, mode=path.stat().st_mode)
    changed = apply_danted_config(config, state, path, original, candidate, active_ips, state_only=state_only)
    return changed, sources


def apply_danted_config(
    config: DDNSReceiverConfig, state: Any, path: Path, original: bytes, candidate: bytes,
    active_ips: tuple[str, ...], *, state_only: bool = False,
) -> bool:
    candidate_hash = hashlib.sha256(candidate).hexdigest()
    changed = original != candidate
    if not changed and state.last_applied_content_hash == candidate_hash:
        return False

    skip_restart = (
        state_only and state.last_applied_active_ips == active_ips
        and state.last_applied_content_hash == hashlib.sha256(original).hexdigest()
    )
    mode = path.stat().st_mode
    backup = path.with_name(path.name + ".bak")
    atomic_write_bytes(backup, original, mode=mode)
    atomic_write_bytes(path, candidate, mode=mode)
    command = config.ddns.danted_restart_command
    try:
        if not skip_restart:
            restart_danted(command)
    except (OSError, RuntimeError, subprocess.SubprocessError) as apply_error:
        step = "restoring old config"
        try:
            atomic_write_bytes(path, backup.read_bytes(), mode=mode)
            step = "restarting with old config"
            restart_danted(command)
        except (OSError, RuntimeError, subprocess.SubprocessError) as restore_error:
            state.last_applied_active_ips = state.last_applied_content_hash = None
            raise RuntimeError(
                f"danted restart failed: {apply_error}; {step} failed: {restore_error}"
            ) from apply_error
        raise RuntimeError(f"danted restart failed: {apply_error}; old config restored") from apply_error
    state.last_applied_active_ips = active_ips
    state.last_applied_content_hash = candidate_hash
    return changed


def update_danted_client_pass_source(content: str, ip: str) -> tuple[str, bool]:
    source_ip = normalize_ipv4(ip)
    lines = content.splitlines(keepends=True)
    block_ranges = find_client_pass_blocks(lines)
    if not block_ranges:
        raise ValueError("danted client pass block not found")

    selected_range = block_ranges[0]
    for block_range in block_ranges:
        block_lines = lines[block_range[0] : block_range[1]]
        if any(SOCKSMETHOD_USERNAME_RE.match(line) for line in block_lines):
            selected_range = block_range
            break

    for index in range(selected_range[0], selected_range[1]):
        line = lines[index]
        match = FROM_LINE_RE.match(line)
        if match is None:
            continue
        newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        replacement = (
            f"{match.group(1)}from: {source_ip}/32 "
            f"port 1-65535 to: 0.0.0.0/0{newline}"
        )
        changed = replacement != line
        lines[index] = replacement
        return "".join(lines), changed

    raise ValueError("danted client pass from line not found")


def find_client_pass_blocks(lines: list[str]) -> list[tuple[int, int]]:
    block_ranges: list[tuple[int, int]] = []
    in_client_pass = False
    saw_open_brace = False
    brace_depth = 0
    start_index = 0
    for index, line in enumerate(lines):
        if not in_client_pass and CLIENT_PASS_LINE_RE.match(line):
            in_client_pass = True
            saw_open_brace = "{" in line
            start_index = index
            brace_depth = line.count("{") - line.count("}")
            if saw_open_brace and brace_depth <= 0:
                block_ranges.append((start_index, index + 1))
                in_client_pass = False
            continue

        if not in_client_pass:
            continue

        if "{" in line:
            saw_open_brace = True
        brace_depth += line.count("{") - line.count("}")
        if saw_open_brace and brace_depth <= 0:
            block_ranges.append((start_index, index + 1))
            in_client_pass = False
    return block_ranges


def normalize_ipv4(value: str) -> str:
    ip = ipaddress.ip_address(value.strip())
    if ip.version != 4:
        raise ValueError(f"expected IPv4 address, got {value}")
    return str(ip)


def restart_danted(command: tuple[str, ...]) -> None:
    subprocess.run(
        list(command),
        check=True,
        timeout=DANTED_RESTART_TIMEOUT_SECONDS,
    )


if __name__ == "__main__":
    cli()
