from __future__ import annotations

import asyncio
from dataclasses import dataclass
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


class ShadowsocksAEAD:
    def __init__(self, method: str, password: str, salt: bytes):
        try:
            self.spec = CIPHER_SPECS[method]
        except KeyError as exc:
            supported = ", ".join(sorted(CIPHER_SPECS))
            raise ShadowsocksError(f"unsupported Shadowsocks method: {method}; supported: {supported}") from exc
        if len(salt) != self.spec.salt_size:
            raise ShadowsocksError(
                f"invalid salt length for {method}: {len(salt)} != {self.spec.salt_size}"
            )

        master_key = cached_evp_bytes_to_key(password.encode("utf-8"), self.spec.key_size)
        subkey = HKDF(
            algorithm=SHA1(),
            length=self.spec.key_size,
            salt=salt,
            info=SUBKEY_INFO,
        ).derive(master_key)
        self._aead = self.spec.aead(subkey)
        self._nonce = 0

    def encrypt(self, data: bytes) -> bytes:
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
        method: str,
        password: str,
    ):
        self._reader = reader
        self._method = method
        self._password = password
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

        while not self._buffer:
            chunk = await self._read_chunk()
            if not chunk:
                return b""
            self._buffer.extend(chunk)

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
        if length > MAX_CHUNK_SIZE:
            raise ShadowsocksError(f"Shadowsocks chunk too large: {length}")
        encrypted_payload = await self._reader.readexactly(length + TAG_SIZE)
        return decryptor.decrypt(encrypted_payload)

    async def _ensure_decryptor(self) -> ShadowsocksAEAD:
        if self._decryptor is not None:
            return self._decryptor
        spec = cipher_spec(self._method)
        salt = await self._reader.readexactly(spec.salt_size)
        self._decryptor = ShadowsocksAEAD(self._method, self._password, salt)
        return self._decryptor


class ShadowsocksStreamWriter:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        password: str,
    ):
        self._writer = writer
        self._method = method
        self._password = password
        self._encryptor: ShadowsocksAEAD | None = None

    def write(self, data: bytes) -> None:
        if not data:
            return
        encryptor = self._ensure_encryptor()
        for offset in range(0, len(data), MAX_CHUNK_SIZE):
            chunk = data[offset : offset + MAX_CHUNK_SIZE]
            self._writer.write(encryptor.encrypt(len(chunk).to_bytes(2, "big")))
            self._writer.write(encryptor.encrypt(chunk))

    async def drain(self) -> None:
        await self._writer.drain()

    def can_write_eof(self) -> bool:
        return self._writer.can_write_eof()

    def write_eof(self) -> None:
        self._writer.write_eof()

    def close(self) -> None:
        self._writer.close()

    async def wait_closed(self) -> None:
        try:
            await self._writer.wait_closed()
        except OSError:
            pass

    def _ensure_encryptor(self) -> ShadowsocksAEAD:
        if self._encryptor is not None:
            return self._encryptor
        spec = cipher_spec(self._method)
        salt = os.urandom(spec.salt_size)
        self._writer.write(salt)
        self._encryptor = ShadowsocksAEAD(self._method, self._password, salt)
        return self._encryptor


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


def encrypt_udp_packet(plaintext: bytes, method: str, password: str) -> bytes:
    spec = cipher_spec(method)
    salt = os.urandom(spec.salt_size)
    encryptor = ShadowsocksAEAD(method, password, salt)
    return salt + encryptor.encrypt(plaintext)


def decrypt_udp_packet(packet: bytes, method: str, password: str) -> bytes:
    spec = cipher_spec(method)
    if len(packet) < spec.salt_size + TAG_SIZE:
        raise ShadowsocksError("Shadowsocks UDP packet is too short")
    salt = packet[: spec.salt_size]
    encrypted_payload = packet[spec.salt_size :]
    decryptor = ShadowsocksAEAD(method, password, salt)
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
