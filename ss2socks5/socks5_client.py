from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import struct

from .config import UpstreamSocks5Config
from .dns_resolver import AsyncDNSResolver, open_resolved_connection
from .stream import wait_closed as _wait_closed


SOCKS_VERSION = 5
SOCKS_CMD_CONNECT = 0x01
SOCKS_CMD_UDP_ASSOCIATE = 0x03


class Socks5UpstreamError(Exception):
    pass


class Socks5AuthError(Socks5UpstreamError):
    pass


@dataclass(frozen=True)
class Socks5UDPAssociation:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    relay_host: str
    relay_port: int


async def connect_via_socks5(
    upstream: UpstreamSocks5Config,
    target_host: str,
    target_port: int,
    timeout_seconds: float,
    *,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer, _ = await connect_via_socks5_timed(
        upstream, target_host, target_port, deadline=asyncio.get_running_loop().time() + timeout_seconds,
        resolver=resolver, scope=scope,
    )
    return reader, writer


async def connect_via_socks5_timed(
    upstream: UpstreamSocks5Config,
    target_host: str,
    target_port: int,
    *,
    deadline: float,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, float]:
    """Return the CONNECT request/reply time, excluding transport setup and authentication."""
    loop = asyncio.get_running_loop()
    reader, writer = await _open_authenticated_socks5(upstream, deadline, resolver=resolver, scope=scope)
    try:
        async with asyncio.timeout_at(deadline):
            started_at = loop.time()
            await request_socks5(reader, writer, SOCKS_CMD_CONNECT, target_host, target_port)
    except (Exception, asyncio.CancelledError):
        await _wait_closed(writer)
        raise
    return reader, writer, (loop.time() - started_at) * 1000


async def udp_associate_via_socks5(
    upstream: UpstreamSocks5Config,
    timeout_seconds: float,
    *,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> Socks5UDPAssociation:
    return await udp_associate_via_socks5_until(
        upstream, asyncio.get_running_loop().time() + timeout_seconds,
        resolver=resolver, scope=scope,
    )


async def udp_associate_via_socks5_until(
    upstream: UpstreamSocks5Config, deadline: float, *,
    resolver: AsyncDNSResolver | None = None, scope: object = None,
) -> Socks5UDPAssociation:
    reader, writer = await _open_authenticated_socks5(upstream, deadline, resolver=resolver, scope=scope)
    try:
        async with asyncio.timeout_at(deadline):
            relay_host, relay_port = await request_socks5(
                reader,
                writer,
                SOCKS_CMD_UDP_ASSOCIATE,
                "0.0.0.0",
                0,
            )
        if relay_port <= 0:
            raise Socks5UpstreamError("upstream SOCKS5 UDP relay port is invalid")
    except (Exception, asyncio.CancelledError):
        await _wait_closed(writer)
        raise
    if relay_host in {"0.0.0.0", "::"}:
        peer = writer.get_extra_info("peername")
        relay_host = peer[0] if peer else upstream.host
    return Socks5UDPAssociation(
        reader=reader,
        writer=writer,
        relay_host=relay_host,
        relay_port=relay_port,
    )


async def open_authenticated_socks5(
    upstream: UpstreamSocks5Config,
    timeout_seconds: float,
    *,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await _open_authenticated_socks5(
        upstream, asyncio.get_running_loop().time() + timeout_seconds,
        resolver=resolver, scope=scope,
    )


async def _open_authenticated_socks5(
    upstream: UpstreamSocks5Config,
    deadline: float,
    *,
    resolver: AsyncDNSResolver | None = None,
    scope: object = None,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await open_resolved_connection(
        upstream.host, upstream.port, deadline=deadline, resolver=resolver, scope=scope,
    )
    try:
        async with asyncio.timeout_at(deadline):
            try:
                await negotiate_socks5_auth(reader, writer, upstream)
            except (OSError, asyncio.IncompleteReadError, Socks5UpstreamError) as exc:
                raise Socks5AuthError(str(exc)) from exc
    except (Exception, asyncio.CancelledError):
        await _wait_closed(writer)
        raise
    return reader, writer


async def negotiate_socks5_auth(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream: UpstreamSocks5Config,
) -> None:
    methods = [0x00]
    if upstream.username is not None:
        methods.append(0x02)
    writer.write(bytes([SOCKS_VERSION, len(methods), *methods]))
    await writer.drain()

    version, method = await reader.readexactly(2)
    if version != SOCKS_VERSION:
        raise Socks5UpstreamError("upstream SOCKS5 server returned invalid version")
    if method == 0xFF:
        raise Socks5UpstreamError("upstream SOCKS5 server rejected all auth methods")
    if method == 0x02:
        await _username_password_auth(reader, writer, upstream)
    elif method != 0x00:
        raise Socks5UpstreamError(f"upstream SOCKS5 selected unsupported auth method {method}")


async def request_socks5(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    command: int,
    target_host: str,
    target_port: int,
) -> tuple[str, int]:
    writer.write(
        bytes([SOCKS_VERSION, command, 0x00])
        + encode_socks5_address(target_host)
        + struct.pack("!H", target_port)
    )
    await writer.drain()

    header = await reader.readexactly(4)
    version, reply, _reserved, address_type = header
    if version != SOCKS_VERSION:
        raise Socks5UpstreamError("upstream SOCKS5 connect reply has invalid version")
    bound_host = await _read_address(reader, address_type)
    bound_port = struct.unpack("!H", await reader.readexactly(2))[0]
    if reply != 0x00:
        raise Socks5UpstreamError(f"upstream SOCKS5 request failed with reply {reply}")
    return bound_host, bound_port


async def _username_password_auth(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream: UpstreamSocks5Config,
) -> None:
    if upstream.username is None or upstream.password is None:
        raise Socks5UpstreamError("upstream SOCKS5 requested username/password auth")
    username = upstream.username.encode("utf-8")
    password = upstream.password.encode("utf-8")
    if len(username) > 255 or len(password) > 255:
        raise Socks5UpstreamError("upstream SOCKS5 username/password must be <= 255 bytes")
    writer.write(bytes([0x01, len(username)]) + username + bytes([len(password)]) + password)
    await writer.drain()
    version, status = await reader.readexactly(2)
    if version != 0x01 or status != 0x00:
        raise Socks5UpstreamError("upstream SOCKS5 username/password auth failed")


async def _read_address(reader: asyncio.StreamReader, address_type: int) -> str:
    if address_type == 0x01:
        return str(ipaddress.IPv4Address(await reader.readexactly(4)))
    elif address_type == 0x03:
        length = (await reader.readexactly(1))[0]
        return (await reader.readexactly(length)).decode("idna")
    elif address_type == 0x04:
        return str(ipaddress.IPv6Address(await reader.readexactly(16)))
    raise Socks5UpstreamError(f"upstream SOCKS5 returned invalid address type {address_type}")


def encode_socks5_address(host: str) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host_bytes = host.encode("idna")
        if len(host_bytes) > 255:
            raise Socks5UpstreamError("target domain is longer than 255 bytes")
        return bytes([0x03, len(host_bytes)]) + host_bytes

    if ip.version == 4:
        return b"\x01" + ip.packed
    return b"\x04" + ip.packed


def wrap_socks5_udp_payload(shadowsocks_plaintext: bytes) -> bytes:
    return b"\x00\x00\x00" + shadowsocks_plaintext


def unwrap_socks5_udp_payload(packet: bytes) -> bytes:
    if len(packet) < 4:
        raise Socks5UpstreamError("upstream SOCKS5 UDP packet is too short")
    if packet[:2] != b"\x00\x00":
        raise Socks5UpstreamError("upstream SOCKS5 UDP packet has invalid reserved bytes")
    if packet[2] != 0x00:
        raise Socks5UpstreamError("upstream SOCKS5 UDP fragmentation is not supported")
    return packet[3:]
