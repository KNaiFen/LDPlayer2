"""Authenticated, plaintext NDJSON transport for DDNS Receiver operations."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Awaitable, Callable, Mapping

from .danted_config import _canonical_json_bytes
from .stream import wait_closed

LOG = logging.getLogger(__name__)
MAX_LINE_BYTES = 65536
READ_WRITE_TIMEOUT_SECONDS = 10.0
OPERATIONS = frozenset({"ddns_v1", "ddns_v2", "monitor_probe"})


def signature(token: str, timestamp: int, op: str, body: Mapping[str, Any]) -> str:
    canonical = _canonical_json_bytes(dict(body))
    message = str(timestamp).encode("ascii") + b"." + op.encode("ascii") + b"." + canonical
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _line(envelope: Mapping[str, Any]) -> bytes:
    data = _canonical_json_bytes(dict(envelope)) + b"\n"
    if len(data) > MAX_LINE_BYTES:
        raise ValueError("DDNS TCP line is too large")
    return data


async def read_limited_line(reader: asyncio.StreamReader, *, timeout: float = READ_WRITE_TIMEOUT_SECONDS) -> bytes:
    data = bytearray()
    async with asyncio.timeout(timeout):
        while len(data) < MAX_LINE_BYTES:
            chunk = await reader.read(min(4096, MAX_LINE_BYTES - len(data)))
            if not chunk:
                raise ValueError("incomplete DDNS TCP line")
            end = chunk.find(b"\n")
            if end >= 0:
                data.extend(chunk[:end + 1])
                return bytes(data)
            data.extend(chunk)
        raise ValueError("DDNS TCP line is too large")


def verify_request(envelope: Any, token: str, max_clock_skew_seconds: float, *, now: float | None = None) -> tuple[str, dict[str, Any]]:
    if not isinstance(envelope, dict):
        raise ValueError("request must be an object")
    timestamp = envelope.get("timestamp")
    op, body, supplied = envelope.get("op"), envelope.get("body"), envelope.get("signature")
    if type(timestamp) is not int:
        raise ValueError("invalid timestamp")
    if not isinstance(op, str) or op not in OPERATIONS or not isinstance(body, dict) or not isinstance(supplied, str):
        raise ValueError("invalid request envelope")
    if abs((time.time() if now is None else now) - timestamp) > max_clock_skew_seconds:
        raise ValueError("timestamp outside allowed clock skew")
    if not hmac.compare_digest(supplied, signature(token, timestamp, op, body)):
        raise ValueError("signature mismatch")
    return op, body


def _response_bytes(status: int, *, body: Mapping[str, Any] | None = None, detail: str | None = None) -> bytes:
    if status == 200:
        envelope = {"body": dict(body or {}), "status": status}
    else:
        envelope = {"detail": (detail or "request failed")[:1024], "status": status}
    try:
        return _line(envelope)
    except ValueError:
        return _line({"detail": "response too large", "status": 500})


async def serve_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    token: str,
    max_clock_skew_seconds: float,
    dispatch: Callable[[str, dict[str, Any]], Awaitable[tuple[int, Mapping[str, Any] | str]]],
) -> None:
    peer = writer.get_extra_info("peername")
    op = "unknown"
    status = 0
    try:
        raw = await read_limited_line(reader)
        if not raw.endswith(b"\n"):
            raise ValueError("missing newline")
        try:
            envelope = json.loads(raw[:-1].decode("utf-8"))
        except RecursionError as error:
            raise ValueError("invalid DDNS TCP request JSON") from error
        if isinstance(envelope, dict) and isinstance(envelope.get("op"), str):
            op = envelope["op"]
        op, body = verify_request(envelope, token, max_clock_skew_seconds)
        status, result = await dispatch(op, body)
        response = _response_bytes(status, body=result if status == 200 else None,
                                   detail=result if isinstance(result, str) else None)
        writer.write(response)
        async with asyncio.timeout(READ_WRITE_TIMEOUT_SECONDS):
            await writer.drain()
        LOG.info("DDNS TCP peer=%s op=%s status=%d", peer, op, status)
    except (ValueError, TypeError, RecursionError, UnicodeError, TimeoutError,
            asyncio.IncompleteReadError, OSError) as exc:
        LOG.info("DDNS TCP peer=%s op=%s closed reason=%s", peer, op, type(exc).__name__)
    finally:
        await wait_closed(writer)


async def _exchange(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, token: str,
                    op: str, body: Mapping[str, Any], timeout: float, deadline: float | None) -> dict[str, Any]:
    if op not in OPERATIONS:
        raise ValueError("unsupported DDNS TCP operation")
    timestamp = int(time.time())
    request = _line({"body": dict(body), "op": op, "signature": signature(token, timestamp, op, body),
                     "timestamp": timestamp})
    limit = timeout if deadline is None else min(timeout, max(0.0, deadline - asyncio.get_running_loop().time()))
    async with asyncio.timeout(limit):
        writer.write(request)
        await writer.drain()
        raw = await read_limited_line(reader, timeout=limit)
    if not raw.endswith(b"\n"):
        raise ValueError("invalid DDNS TCP response")
    try:
        envelope = json.loads(raw[:-1].decode("utf-8"))
    except RecursionError as error:
        raise ValueError("invalid DDNS TCP response JSON") from error
    if (not isinstance(envelope, dict) or type(envelope.get("status")) is not int
            or envelope["status"] not in (200, 400, 409, 500)):
        raise ValueError("invalid DDNS TCP response")
    if envelope["status"] == 200:
        if not isinstance(envelope.get("body"), dict) or "detail" in envelope:
            raise ValueError("invalid DDNS TCP response")
    elif not isinstance(envelope.get("detail"), str) or "body" in envelope:
        raise ValueError("invalid DDNS TCP response")
    return envelope


async def exchange_on_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, token: str,
                             op: str, body: Mapping[str, Any], deadline: float | None = None,
                             timeout: float = READ_WRITE_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Exchange on an existing stream without closing the caller-owned writer."""
    return await _exchange(reader, writer, token=token, op=op, body=body, timeout=timeout, deadline=deadline)


async def exchange_tcp(host: str, port: int, *, token: str, op: str, body: Mapping[str, Any],
                       timeout: float = READ_WRITE_TIMEOUT_SECONDS) -> dict[str, Any]:
    reader = writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(host, port)
            return await _exchange(reader, writer, token=token, op=op, body=body, timeout=timeout, deadline=None)
    finally:
        if writer is not None:
            await wait_closed(writer)
