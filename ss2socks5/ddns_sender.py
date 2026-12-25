from __future__ import annotations

import asyncio
from copy import deepcopy
import ipaddress
import json
import logging
import ssl
from threading import Lock
import time
from typing import Literal

import httpx

from .config import GatewayRuntimeConfig, ReceiverEndpointConfig, ddns_v2_api_path
from .ddns_receiver import ddns_signature, normalize_ipv4
from . import ddns_tcp


LOG = logging.getLogger(__name__)
_V2_RESPONSE_LIMIT = 65536
_ssl_context_lock = Lock()
_ssl_context: ssl.SSLContext | None = None


def _get_ssl_context() -> ssl.SSLContext:
    global _ssl_context
    with _ssl_context_lock:
        if _ssl_context is None:
            _ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
        return _ssl_context


def ddns_auth_headers(receiver: ReceiverEndpointConfig, body: bytes, *, timestamp: int | None = None) -> dict[str, str]:
    value = str(int(time.time()) if timestamp is None else timestamp)
    return {
        receiver.timestamp_header_name: value,
        receiver.header_name: ddns_signature(receiver.token, value, body),
    }


def ddns_request_body(ip: str) -> bytes:
    return json.dumps({"ip": ip}, separators=(",", ":")).encode("utf-8")


def ddns_v2_request_body(source_id: str, *, ip: str | None = None) -> bytes:
    payload = {"protocol_version": 2, "source_id": source_id, "action": "remove" if ip is None else "upsert"}
    if ip is not None:
        payload["ip"] = ip
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def parse_ddns_v2_response(
    response: httpx.Response | bytes | bytearray, *, expected_action: Literal["upsert", "remove"],
    expected_source_id: str, expected_ip: str | None = None,
) -> tuple[bool, dict[str, str]]:
    data = response.content if isinstance(response, httpx.Response) else response
    if len(data) > _V2_RESPONSE_LIMIT:
        raise ValueError("invalid v2 receiver response")
    try:
        body = json.loads(data)
        if (
            isinstance(body, dict) and type(body.get("protocol_version")) is int
            and body["protocol_version"] == 2 and body.get("ok") is True
            and body.get("action") == expected_action and body.get("source_id") == expected_source_id
            and type(body.get("changed")) is bool
            and isinstance(sources := body.get("sources"), dict)
            and all(isinstance(ip, str) and normalize_ipv4(ip) == ip for ip in sources.values())
            and (
                expected_source_id not in sources if expected_action == "remove"
                else expected_ip is not None and sources.get(expected_source_id) == expected_ip
            )
        ):
            return body["changed"], dict(sorted(sources.items()))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid v2 receiver response") from exc
    raise ValueError("invalid v2 receiver response")


def normalize_public_ipv4(text: str) -> str:
    values = text.strip().split()
    if not values:
        raise ValueError("empty public IPv4 response")
    ip = ipaddress.IPv4Address(values[0])
    if not ip.is_global:
        raise ValueError("not a public IPv4 address")
    return str(ip)


async def get_public_ipv4(urls: tuple[str, ...], client: httpx.AsyncClient, *, timeout: float | None = None) -> str:
    errors = []
    for url in urls:
        try:
            async with asyncio.timeout(timeout), client.stream("GET", url) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk[:129 - len(data)])
                    if len(data) > 128:
                        raise ValueError("public IP response is too large")
                return normalize_public_ipv4(data.decode("ascii"))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError) as exc:
            errors.append(type(exc).__name__)
    raise RuntimeError("public IPv4 lookup failed: " + ", ".join(errors))


def ddns_endpoint(receiver: ReceiverEndpointConfig) -> str:
    host = f"[{receiver.host}]" if ":" in receiver.host else receiver.host
    if receiver.transport == "tcp":
        suffix = "/v2" if receiver.protocol_version == 2 else ""
        return f"tcp://{host}:{receiver.ddns_api_port_wan}{suffix}"
    path = ddns_v2_api_path(receiver.api_path) if receiver.protocol_version == 2 else receiver.api_path
    return f"http://{host}:{receiver.ddns_api_port_wan}{path}"


class ProxyDDNSService:
    def __init__(self) -> None:
        self._settings = None
        self._targets: dict[str, ReceiverEndpointConfig] = {}
        self._source_id = ""
        self._task: asyncio.Task | None = None
        self._trigger = asyncio.Event()
        self._busy = False
        self._state = {
            "enabled": False, "current_public_ip": None, "last_checked_at": None,
            "last_error": None, "receivers": {},
        }

    def snapshot(self) -> dict:
        return deepcopy(self._state)

    async def configure(self, config: GatewayRuntimeConfig | None) -> None:
        settings = config.ddns if config and config.enabled and config.ddns.enabled else None
        source_id = config.source_id if config else ""
        targets = {}
        if settings is not None:
            for slot in config.slots:
                if slot.enabled and slot.ddns_enabled and slot.egress_type == "socks5":
                    receiver_id = config.socks5_egresses[slot.egress_id].receiver_id
                    if receiver_id is not None:
                        targets[receiver_id] = config.receivers[receiver_id]
        if (settings, targets, source_id) == (self._settings, self._targets, self._source_id):
            return
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._trigger.clear()
        self._settings, self._targets, self._source_id = settings, targets, source_id
        self._state["enabled"] = settings is not None
        self._state["receivers"] = {
            id_: {
                "name": target.name, "endpoint": ddns_endpoint(target), "status": "pending",
                "synced_ip": None, "last_synced_at": None, "last_error": None,
                "protocol_version": target.protocol_version, "active_sources": None,
            }
            for id_, target in targets.items()
        }
        self._state["last_error"] = None
        if targets:
            self._task = asyncio.create_task(self._run())

    def trigger_sync_now(self) -> None:
        if self._task is not None and not self._busy:
            self._trigger.set()

    async def _run(self) -> None:
        settings = self._settings
        ssl_ctx = await asyncio.to_thread(_get_ssl_context)
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds, trust_env=False, verify=ssl_ctx) as client:
            while True:
                self._trigger.clear()
                self._busy = True
                try:
                    await self._sync(client, settings.public_ip_urls)
                finally:
                    self._busy = False
                try:
                    await asyncio.wait_for(self._trigger.wait(), timeout=settings.interval_seconds)
                except TimeoutError:
                    continue

    async def _sync(self, client: httpx.AsyncClient, urls: tuple[str, ...]) -> None:
        timeout = self._settings.request_timeout_seconds
        try:
            ip = await get_public_ipv4(urls, client, timeout=timeout)
        except RuntimeError as exc:
            self._state.update(last_checked_at=time.time(), last_error=str(exc))
            LOG.warning("%s", exc)
            return
        slots = asyncio.Semaphore(8)

        async def send(target):
            async with slots:
                await self._send(client, target, ip)

        await asyncio.gather(*(send(target) for target in self._targets.values()))
        failed = any(item["status"] == "error" for item in self._state["receivers"].values())
        self._state.update(
            current_public_ip=ip, last_checked_at=time.time(),
            last_error="one or more receiver updates failed" if failed else None,
        )

    async def _send(self, client: httpx.AsyncClient, target: ReceiverEndpointConfig, ip: str) -> None:
        state = self._state["receivers"][target.id]
        v2 = target.protocol_version == 2
        body = ddns_v2_request_body(self._source_id, ip=ip) if v2 else ddns_request_body(ip)
        sources = None
        try:
            if target.ddns_api_port_wan is None or not target.token:
                raise ValueError("receiver WAN port and token are required")
            if target.transport == "tcp":
                envelope = await ddns_tcp.exchange_tcp(
                    target.host, target.ddns_api_port_wan, token=target.token,
                    op="ddns_v2" if v2 else "ddns_v1", body=json.loads(body),
                    timeout=self._settings.request_timeout_seconds,
                )
                if envelope["status"] != 200:
                    raise ValueError(f"TCP {envelope['status']}: {envelope.get('detail', 'receiver error')}")
                result = envelope["body"]
                if v2:
                    _, sources = parse_ddns_v2_response(
                        json.dumps(result, separators=(",", ":")).encode("utf-8"),
                        expected_action="upsert", expected_source_id=self._source_id, expected_ip=ip,
                    )
                elif result.get("ok") is not True or result.get("ip") != ip:
                    raise ValueError("invalid v1 receiver response")
                else:
                    state.update(status="synced", synced_ip=ip, last_synced_at=time.time(),
                                 last_error=None, active_sources=None)
                    return
                state.update(
                    status="synced", synced_ip=ip, last_synced_at=time.time(), last_error=None,
                    active_sources=sources,
                )
                return
            headers = {"Content-Type": "application/json", **ddns_auth_headers(target, body)}
            if v2:
                headers["Accept-Encoding"] = "identity"
            async with (
                asyncio.timeout(self._settings.request_timeout_seconds),
                client.stream("POST", state["endpoint"], content=body, headers=headers) as response,
            ):
                response.raise_for_status()
                if v2:
                    if response.status_code != 200:
                        raise ValueError(f"HTTP {response.status_code}")
                    data = bytearray()
                    # Read raw JSON so a compressed chunk cannot expand before the limit is checked.
                    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                        raise ValueError("invalid v2 receiver response")
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > _V2_RESPONSE_LIMIT:
                            raise ValueError("invalid v2 receiver response")
                        data.extend(chunk)
                    _, sources = parse_ddns_v2_response(
                        data, expected_action="upsert", expected_source_id=self._source_id, expected_ip=ip,
                    )
        except (httpx.HTTPStatusError, httpx.RequestError, httpx.InvalidURL, OSError, ValueError, TimeoutError) as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                error = f"HTTP {exc.response.status_code}"
            else:
                error = str(exc) if v2 and isinstance(exc, ValueError) else type(exc).__name__
            state.update(status="error", last_error=error)
            LOG.warning("DDNS receiver %s: %s", target.id, error)
        else:
            state.update(
                status="synced", synced_ip=ip, last_synced_at=time.time(), last_error=None, active_sources=sources,
            )
