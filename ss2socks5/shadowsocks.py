from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import ipaddress
import os
import struct
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.hashes import SHA1
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .stream import wait_closed


MAX_CHUNK_SIZE = 0x3FFF
TAG_SIZE = 16
NONCE_SIZE = 12
SUBKEY_INFO = b"ss-subkey"


@dataclass(frozen=True)
class CipherSpec:
    key_size: int
    salt_size: int
    aead: type[AESGCM] | type[ChaCha20Poly1305]


CIPHER_SPECS: dict[str, CipherSpec] = {
    "aes-128-gcm": CipherSpec(key_size=16, salt_size=16, aead=AESGCM),
    "aes-192-gcm": CipherSpec(key_size=24, salt_size=24, aead=AESGCM),
    "aes-256-gcm": CipherSpec(key_size=32, salt_size=32, aead=AESGCM),
    "chacha20-ietf-poly1305": CipherSpec(
        key_size=32,
        salt_size=32,
        aead=ChaCha20Poly1305,
    ),
}


SUPPORTED_METHODS = frozenset(CIPHER_SPECS)


class DrainableWriter(Protocol):
    def write(self, data: bytes) -> None:
        ...

    async def drain(self) -> None:
        ...

    def close(self) -> None:
        ...


class ShadowsocksError(Exception):
    pass


@dataclass(frozen=True)
class ShadowsocksKey:
    method: str
    spec: CipherSpec
    master_key: bytes = field(repr=False)


def derive_shadowsocks_key(method: str, password: str) -> ShadowsocksKey:
    spec = cipher_spec(method)
    return ShadowsocksKey(method, spec, cached_evp_bytes_to_key(password.encode("utf-8"), spec.key_size))


def _resolve_key(method: str | ShadowsocksKey, password: str | None) -> ShadowsocksKey:
    if isinstance(method, ShadowsocksKey):
        return method
    if password is None:
        raise TypeError("password is required with a Shadowsocks method name")
    return derive_shadowsocks_key(method, password)


class ShadowsocksAEAD:
    def __init__(self, method: str | ShadowsocksKey, password: str | None = None, salt: bytes = b""):
        key = _resolve_key(method, password)
        self.spec = key.spec
        if len(salt) != self.spec.salt_size:
            raise ShadowsocksError(
                f"invalid salt length for {key.method}: {len(salt)} != {self.spec.salt_size}"
            )

        subkey = HKDF(
            algorithm=SHA1(),
            length=self.spec.key_size,
            salt=salt,
            info=SUBKEY_INFO,
        ).derive(key.master_key)
        self._aead = self.spec.aead(subkey)
        self._nonce = 0

    def encrypt(self, data: bytes | memoryview) -> bytes:
        encrypted = self._aead.encrypt(self._next_nonce(), data, None)
        return encrypted

    def decrypt(self, data: bytes) -> bytes:
        try:
            return self._aead.decrypt(self._next_nonce(), data, None)
        except InvalidTag as exc:
            raise ShadowsocksError("failed to decrypt Shadowsocks TCP chunk") from exc

    def _next_nonce(self) -> bytes:
        nonce = self._nonce.to_bytes(NONCE_SIZE, "little")
        self._nonce += 1
        return nonce


class ShadowsocksStreamReader:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        method: str | ShadowsocksKey,
        password: str | None = None,
    ):
        self._reader = reader
        self._key = _resolve_key(method, password)
        self._decryptor: ShadowsocksAEAD | None = None
        self._buffer = bytearray()

    async def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        if n < 0:
            chunks = [bytes(self._buffer)]
            self._buffer.clear()
            while True:
                chunk = await self._read_chunk()
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)

        if not self._buffer:
            chunk = await self._read_chunk()
            if len(chunk) <= n:
                return chunk
            self._buffer.extend(chunk[n:])
            return chunk[:n]

        data = bytes(self._buffer[:n])
        del self._buffer[:n]
        return data

    async def readexactly(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = await self._read_chunk()
            if not chunk:
                raise asyncio.IncompleteReadError(bytes(self._buffer), n)
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:n])
        del self._buffer[:n]
        return data

    async def _read_chunk(self) -> bytes:
        decryptor = await self._ensure_decryptor()
        try:
            encrypted_length = await self._reader.readexactly(2 + TAG_SIZE)
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                return b""
            raise
        length_bytes = decryptor.decrypt(encrypted_length)
        if len(length_bytes) != 2:
            raise ShadowsocksError("invalid encrypted Shadowsocks chunk length")
        length = int.from_bytes(length_bytes, "big")
        if length == 0:
            raise ShadowsocksError("invalid empty Shadowsocks chunk")
        if length > MAX_CHUNK_SIZE:
            raise ShadowsocksError(f"Shadowsocks chunk too large: {length}")
        encrypted_payload = await self._reader.readexactly(length + TAG_SIZE)
        return decryptor.decrypt(encrypted_payload)

    async def _ensure_decryptor(self) -> ShadowsocksAEAD:
        if self._decryptor is not None:
            return self._decryptor
        salt = await self._reader.readexactly(self._key.spec.salt_size)
        self._decryptor = ShadowsocksAEAD(self._key, salt=salt)
        return self._decryptor


class ShadowsocksStreamWriter:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        method: str | ShadowsocksKey,
        password: str | None = None,
    ):
        self._writer = writer
        self._key = _resolve_key(method, password)
        self._encryptor: ShadowsocksAEAD | None = None

    def write(self, data: bytes) -> None:
        if not data:
            return
        parts = []
        encryptor = self._encryptor
        if encryptor is None:
            salt = os.urandom(self._key.spec.salt_size)
            self._encryptor = encryptor = ShadowsocksAEAD(self._key, salt=salt)
            parts.append(salt)
        view = memoryview(data)
        for offset in range(0, len(view), MAX_CHUNK_SIZE):
            chunk = view[offset : offset + MAX_CHUNK_SIZE]
            parts.append(encryptor.encrypt(len(chunk).to_bytes(2, "big")))
            parts.append(encryptor.encrypt(chunk))
        self._writer.write(b"".join(parts))

    async def drain(self) -> None:
        await self._writer.drain()

    def can_write_eof(self) -> bool:
        return self._writer.can_write_eof()

    def write_eof(self) -> None:
        self._writer.write_eof()

    def close(self) -> None:
        self._writer.close()

    async def wait_closed(self, timeout: float = 1.0, *, abort_on_timeout: bool = True) -> None:
        await wait_closed(self._writer, timeout, abort_on_timeout=abort_on_timeout)


def cipher_spec(method: str) -> CipherSpec:
    try:
        return CIPHER_SPECS[method]
    except KeyError as exc:
        supported = ", ".join(sorted(CIPHER_SPECS))
        raise ShadowsocksError(f"unsupported Shadowsocks method: {method}; supported: {supported}") from exc


def evp_bytes_to_key(password: bytes, key_size: int) -> bytes:
    generated = b""
    block = b""
    while len(generated) < key_size:
        block = hashlib.md5(block + password).digest()
        generated += block
    return generated[:key_size]


@lru_cache(maxsize=64)
def cached_evp_bytes_to_key(password: bytes, key_size: int) -> bytes:
    return evp_bytes_to_key(password, key_size)


def encrypt_udp_packet(plaintext: bytes, method: str | ShadowsocksKey, password: str | None = None) -> bytes:
    key = _resolve_key(method, password)
    salt = os.urandom(key.spec.salt_size)
    encryptor = ShadowsocksAEAD(key, salt=salt)
    return salt + encryptor.encrypt(plaintext)


def decrypt_udp_packet(packet: bytes, method: str | ShadowsocksKey, password: str | None = None) -> bytes:
    key = _resolve_key(method, password)
    salt_size = key.spec.salt_size
    if len(packet) < salt_size + TAG_SIZE:
        raise ShadowsocksError("Shadowsocks UDP packet is too short")
    salt = packet[:salt_size]
    encrypted_payload = packet[salt_size:]
    decryptor = ShadowsocksAEAD(key, salt=salt)
    return decryptor.decrypt(encrypted_payload)


def parse_target_from_bytes(data: bytes) -> tuple[str, int, int]:
    if not data:
        raise ShadowsocksError("empty Shadowsocks target address")
    address_type = data[0]
    offset = 1
    if address_type == 0x01:
        end = offset + 4
        if len(data) < end + 2:
            raise ShadowsocksError("truncated Shadowsocks IPv4 target")
        host = str(ipaddress.IPv4Address(data[offset:end]))
        offset = end
    elif address_type == 0x03:
        if len(data) < offset + 1:
            raise ShadowsocksError("truncated Shadowsocks domain target")
        length = data[offset]
        offset += 1
        if length == 0:
            raise ShadowsocksError("empty target domain")
        end = offset + length
        if len(data) < end + 2:
            raise ShadowsocksError("truncated Shadowsocks domain target")
        host = data[offset:end].decode("idna")
        offset = end
    elif address_type == 0x04:
        end = offset + 16
        if len(data) < end + 2:
            raise ShadowsocksError("truncated Shadowsocks IPv6 target")
        host = str(ipaddress.IPv6Address(data[offset:end]))
        offset = end
    else:
        raise ShadowsocksError(f"unsupported Shadowsocks address type: {address_type}")

    port = struct.unpack("!H", data[offset : offset + 2])[0]
    return host, port, offset + 2


def encode_target_address(host: str, port: int) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        host_bytes = host.encode("idna")
        if len(host_bytes) > 255:
            raise ShadowsocksError("target domain is longer than 255 bytes")
        return bytes([0x03, len(host_bytes)]) + host_bytes + struct.pack("!H", port)

    if ip.version == 4:
        return b"\x01" + ip.packed + struct.pack("!H", port)
    return b"\x04" + ip.packed + struct.pack("!H", port)


async def read_target(reader: ShadowsocksStreamReader) -> tuple[str, int]:
    address_type = (await reader.readexactly(1))[0]
    if address_type == 0x01:
        host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
    elif address_type == 0x03:
        length = (await reader.readexactly(1))[0]
        if length == 0:
            raise ShadowsocksError("empty target domain")
        host = (await reader.readexactly(length)).decode("idna")
    elif address_type == 0x04:
        host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
    else:
        raise ShadowsocksError(f"unsupported Shadowsocks address type: {address_type}")
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    return host, port
