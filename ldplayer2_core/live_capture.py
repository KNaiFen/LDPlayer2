from __future__ import annotations

import asyncio
from contextlib import suppress
import os
import socket
import struct
import subprocess
import time
from typing import Callable

import cv2
import numpy as np


def decode_raw_screencap_view(raw: bytes) -> tuple[np.ndarray, int, int, int]:
    if len(raw) < 16:
        raise ValueError("raw screencap header is truncated")
    width, height, pixel_format = struct.unpack_from("<III", raw)
    if not (1 <= width <= 4096 and 1 <= height <= 4096 and width * height <= 16_777_216):
        raise ValueError("raw screencap dimensions are invalid")
    if pixel_format in (1, 2):
        channels = 4
    elif pixel_format == 3:
        channels = 3
    else:
        raise ValueError("raw screencap pixel format is unsupported")
    offset = len(raw) - width * height * channels
    if offset not in (12, 16):
        raise ValueError("raw screencap length does not match its dimensions")
    view = np.frombuffer(raw, dtype=np.uint8, offset=offset).reshape(height, width, channels)
    return view, width, height, pixel_format


def raw_view_to_bgr(view: np.ndarray, pixel_format: int) -> np.ndarray:
    return cv2.cvtColor(view, cv2.COLOR_RGB2BGR if pixel_format == 3 else cv2.COLOR_RGBA2BGR)


def compute_motion_thumb(image_view: np.ndarray, *, channels_order: str) -> np.ndarray:
    color = {"rgba": cv2.COLOR_RGBA2GRAY, "rgb": cv2.COLOR_RGB2GRAY, "bgr": cv2.COLOR_BGR2GRAY}
    thumbnail = cv2.resize(image_view, (64, 36), interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(thumbnail, color[channels_order])


def is_frame_static(
    prev_thumb: np.ndarray | None,
    curr_thumb: np.ndarray,
    *,
    mean_threshold: float = 1.5,
    max_threshold: float = 12.0,
) -> bool:
    if prev_thumb is None or prev_thumb.shape != curr_thumb.shape:
        return False
    delta = cv2.absdiff(prev_thumb, curr_thumb)
    return bool(delta.mean() < mean_threshold and delta.max() < max_threshold)


def resize_image_to_max_edge(image: np.ndarray, max_edge: int) -> np.ndarray:
    height, width = image.shape[:2]
    edge = max(height, width)
    if 0 < max_edge < edge:
        width = max(1, round(width * max_edge / edge))
        height = max(1, round(height * max_edge / edge))
        return cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    return image


def encode_bgr_frame(
    bgr: np.ndarray, *, compression_mode: str, quality: int, max_edge: int,
) -> tuple[bytes, int, int]:
    bgr = resize_image_to_max_edge(bgr, max_edge)
    height, width = bgr.shape[:2]
    if compression_mode == "core":
        ok, encoded = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    elif compression_mode == "backend":
        ok, encoded = cv2.imencode(".png", bgr)
    else:
        raise ValueError("unsupported live compression mode")
    if not ok:
        raise ValueError("live frame could not be encoded")
    return encoded.tobytes(), width, height


def validate_png_ihdr_dimensions(
    data: bytes, *, max_edge: int = 4096, max_pixels: int = 16_777_216,
) -> tuple[int, int]:
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"):
        raise ValueError("live frame must have a PNG IHDR")
    width, height = struct.unpack_from(">II", data, 16)
    if not (1 <= width <= max_edge and 1 <= height <= max_edge and width * height <= max_pixels):
        raise ValueError("PNG dimensions exceed the preview limit")
    return width, height


class AdbRawCaptureError(RuntimeError):
    pass


class AdbRawScreencapCapturer:
    def __init__(
        self, host: str = "127.0.0.1", port: int = 5037, *,
        timeout_seconds: float = 4.0, max_bytes: int = 32 * 1024 * 1024,
        adb_executable: str | Callable[[], str | None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self._adb_executable = adb_executable
        self._last_start_server_attempt: float | None = None
        self._serial_cache: dict[int, str] = {}

    def _resolve_adb_executable(self) -> str | None:
        raw = self._adb_executable() if callable(self._adb_executable) else self._adb_executable
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    async def _ensure_adb_server(self) -> bool:
        executable = self._resolve_adb_executable()
        if not executable:
            return False
        now = time.monotonic()
        if self._last_start_server_attempt is not None and now - self._last_start_server_attempt < 10.0:
            return False
        self._last_start_server_attempt = now
        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.DEVNULL,
            "stderr": asyncio.subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = await asyncio.create_subprocess_exec(executable, "start-server", **kwargs)
        except OSError:
            return False
        try:
            async with asyncio.timeout(5.0):
                await proc.wait()
        except TimeoutError:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(ProcessLookupError, OSError):
                await proc.wait()
            return False
        except asyncio.CancelledError:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(ProcessLookupError, OSError):
                await proc.wait()
            raise
        return proc.returncode == 0

    @staticmethod
    def _configure_socket(writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    @staticmethod
    async def _request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, service: str) -> None:
        writer.write(f"{len(service):04x}{service}".encode("ascii"))
        await writer.drain()
        status = await reader.readexactly(4)
        if status == b"FAIL":
            size = int(await reader.readexactly(4), 16)
            detail = (await reader.readexactly(size)).decode("utf-8", errors="replace")
            raise AdbRawCaptureError(detail)
        if status != b"OKAY":
            raise AdbRawCaptureError("invalid ADB service status")

    async def _list_online_devices(self) -> list[str]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        self._configure_socket(writer)
        try:
            await self._request(reader, writer, "host:devices")
            size = int(await reader.readexactly(4), 16)
            devices = (await reader.readexactly(size)).decode("utf-8")
        finally:
            with suppress(OSError, RuntimeError):
                writer.close()
        return devices.splitlines()

    async def _try_connect_network_serial(self, network_serial: str) -> bool:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        self._configure_socket(writer)
        try:
            await self._request(reader, writer, f"host:connect:{network_serial}")
            size = int(await reader.readexactly(4), 16)
            reply = (await reader.readexactly(size)).decode("utf-8", errors="replace").lower()
            return "connected" in reply and "cannot" not in reply and "unable" not in reply
        except (AdbRawCaptureError, OSError, EOFError, ValueError):
            return False
        finally:
            with suppress(OSError, RuntimeError):
                writer.close()

    async def _find_serial(self, node_id: int) -> str:
        emulator_serial = f"emulator-{5554 + node_id * 2}"
        network_serial = f"127.0.0.1:{5555 + node_id * 2}"
        candidates = (emulator_serial, network_serial)
        devices = await self._list_online_devices()
        for serial in candidates:
            if f"{serial}\tdevice" in devices:
                self._serial_cache[node_id] = serial
                return serial
        # ADB auto-scans only ports 5555..5585 (indices 0..15); connect higher LDPlayer indices explicitly.
        if await self._try_connect_network_serial(network_serial):
            for attempt in range(3):
                devices = await self._list_online_devices()
                for serial in candidates:
                    if f"{serial}\tdevice" in devices:
                        self._serial_cache[node_id] = serial
                        return serial
                if attempt < 2:
                    await asyncio.sleep(0.15)
        raise AdbRawCaptureError("target emulator adb serial not found")

    async def _capture_raw_once(self, node_id: int) -> bytes:
        async with asyncio.timeout(self.timeout_seconds):
            serial = self._serial_cache.get(node_id) or await self._find_serial(node_id)
            reader, writer = await asyncio.open_connection(self.host, self.port)
            self._configure_socket(writer)
            try:
                await self._request(reader, writer, f"host:transport:{serial}")
                await self._request(reader, writer, "exec:/system/bin/screencap")
                chunks: list[bytes] = []
                size = 0
                while chunk := await reader.read(262144):
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise AdbRawCaptureError("raw screencap exceeds the byte limit")
                    chunks.append(chunk)
            finally:
                with suppress(OSError, RuntimeError):
                    writer.close()
            return b"".join(chunks)

    async def capture_raw(self, node_id: int) -> bytes:
        success = False
        try:
            try:
                result = await self._capture_raw_once(node_id)
            except ConnectionRefusedError:
                self._serial_cache.clear()
                if not await self._ensure_adb_server():
                    raise
                result = await self._capture_raw_once(node_id)
            success = True
            return result
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB raw screencap timed out") from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB raw screencap failed: {error}") from error
        finally:
            if not success:
                self._serial_cache.pop(node_id, None)
