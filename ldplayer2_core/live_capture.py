from __future__ import annotations

import asyncio
from contextlib import suppress
import os
import re
import socket
import struct
import subprocess
import time
from typing import AsyncIterator, Callable

import cv2
import numpy as np

from ldplayer2_core.h264_fmp4 import AccessUnit, AnnexBStreamParser


LIVE_INPUT_KEYCODES = {"back": 4, "home": 3}


def resolve_live_input_dimensions(
    display_size: tuple[int, int] | None, frame_size: tuple[int, int] | None = None,
) -> tuple[int, int] | None:
    if display_size is None or min(display_size) <= 0:
        return None
    width, height = display_size
    if frame_size is not None:
        fw, fh = frame_size
        if min(fw, fh) > 0 and fw != fh and width != height and (fw > fh) != (width > height):
            return height, width
    return display_size


def normalized_to_pixel(nx: float, ny: float, width: int, height: int) -> tuple[int, int]:
    return round(min(max(nx, 0.0), 1.0) * (width - 1)), round(min(max(ny, 0.0), 1.0) * (height - 1))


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


class AdbH264CaptureError(AdbRawCaptureError):
    pass


def compute_h264_dimensions(src_w: int, src_h: int, max_edge: int) -> tuple[int, int]:
    scale = min(1.0, max_edge / max(src_w, src_h))
    return max(160, round(src_w * scale / 2) * 2), max(160, round(src_h * scale / 2) * 2)


def h264_target_bitrate(max_edge: int) -> int:
    return 800_000 if max_edge <= 480 else 1_500_000 if max_edge <= 960 else 2_500_000


class AdbServerCoordinator:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._last_start_server_attempt: float | None = None
        self._last_start_server_succeeded_at: float | None = None

    def lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            self._lock = asyncio.Lock()
        self._loop = loop
        return self._lock

    def reset(self) -> None:
        self._last_start_server_attempt = None
        self._last_start_server_succeeded_at = None


class AdbRawScreencapCapturer:
    def __init__(
        self, host: str = "127.0.0.1", port: int = 5037, *,
        timeout_seconds: float = 4.0, max_bytes: int = 32 * 1024 * 1024,
        adb_executable: str | Callable[[], str | None] | None = None,
        server_coordinator: AdbServerCoordinator | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self._adb_executable = adb_executable
        self._server_coordinator = server_coordinator or AdbServerCoordinator()
        self._serial_cache: dict[int, str] = {}

    def clear_serial_cache(self, node_id: int | None = None, *, reset_server_cooldown: bool = False) -> None:
        if node_id is None:
            self._serial_cache.clear()
        else:
            self._serial_cache.pop(node_id, None)
        if reset_server_cooldown:
            self._server_coordinator.reset()

    def _resolve_adb_executable(self) -> str | None:
        raw = self._adb_executable() if callable(self._adb_executable) else self._adb_executable
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    async def _ensure_adb_server(self) -> bool:
        coordinator = self._server_coordinator
        async with coordinator.lock():
            now = time.monotonic()
            succeeded_at = coordinator._last_start_server_succeeded_at
            if succeeded_at is not None and now - succeeded_at < 2.0:
                return True
            attempted_at = coordinator._last_start_server_attempt
            if attempted_at is not None and now - attempted_at < 10.0:
                return False
            executable = self._resolve_adb_executable()
            if not executable:
                return False
            coordinator._last_start_server_attempt = now
            kwargs: dict[str, object] = {
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.DEVNULL,
                "stderr": asyncio.subprocess.DEVNULL,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            # Keep the process handle even when cancellation arrives during creation.
            start = asyncio.create_task(asyncio.create_subprocess_exec(executable, "start-server", **kwargs))
            try:
                proc = await asyncio.shield(start)
                async with asyncio.timeout(5.0):
                    await proc.wait()
            except (TimeoutError, asyncio.CancelledError) as error:
                try:
                    with suppress(OSError):
                        proc = await start
                        with suppress(OSError):
                            proc.kill()
                        await proc.wait()
                finally:
                    if isinstance(error, asyncio.CancelledError) and coordinator._last_start_server_attempt == now:
                        coordinator._last_start_server_attempt = None
                if isinstance(error, asyncio.CancelledError):
                    raise
                succeeded = False
            except OSError:
                succeeded = False
            else:
                succeeded = proc.returncode == 0
            if coordinator._last_start_server_attempt == now:
                finished_at = time.monotonic()
                coordinator._last_start_server_attempt = None if succeeded else finished_at
                if succeeded:
                    coordinator._last_start_server_succeeded_at = finished_at
            return succeeded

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
                self.clear_serial_cache(node_id)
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


    async def _open_device_service(
        self, node_id: int, service: str, *, retry_on_refused: bool = False,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        while True:
            writer = None
            submitted = False
            try:
                serial = self._serial_cache.get(node_id) or await self._find_serial(node_id)
                reader, writer = await asyncio.open_connection(self.host, self.port)
                self._configure_socket(writer)
                await self._request(reader, writer, f"host:transport:{serial}")
                # From the first write onward, a failed reply cannot tell us whether input ran.
                submitted = True
                await self._request(reader, writer, service)
                return reader, writer
            except (asyncio.CancelledError, AdbRawCaptureError, OSError, EOFError, ValueError) as error:
                if writer is not None:
                    writer.close()
                if submitted or not retry_on_refused or not isinstance(error, ConnectionRefusedError):
                    raise
                self.clear_serial_cache(node_id)
                if not await self._ensure_adb_server():
                    raise
                retry_on_refused = False

    async def probe_display_size(self, node_id: int) -> tuple[int, int] | None:
        try:
            async with asyncio.timeout(2.0):
                reader, writer = await self._open_device_service(node_id, "exec:wm size")
                try:
                    response = await reader.read()
                finally:
                    writer.close()
            sizes = dict((kind, (int(w), int(h))) for kind, w, h in re.findall(
                rb"^(Physical|Override) size:\s*(\d{1,4})x(\d{1,4})\s*$", response, re.MULTILINE,
            ) if 1 <= int(w) <= 4096 and 1 <= int(h) <= 4096)
            size = sizes.get(b"Override", sizes.get(b"Physical"))
        except (AdbRawCaptureError, OSError, EOFError, ValueError):
            size = None
        if size is None:
            self.clear_serial_cache(node_id)
        return size

    async def query_display_size(self, node_id: int) -> tuple[int, int]:
        return await self.probe_display_size(node_id) or (1280, 720)

    async def _run_input(self, node_id: int, arguments: str, timeout: float) -> None:
        success = False
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await self._open_device_service(
                    node_id, f"exec:input {arguments} >/dev/null 2>&1 && printf OK", retry_on_refused=True,
                )
                try:
                    response = await reader.read()
                finally:
                    writer.close()
            if response.strip() != b"OK":
                raise AdbRawCaptureError("ADB input did not report success")
            success = True
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB input timed out") from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB input failed: {error}") from error
        finally:
            if not success:
                self.clear_serial_cache(node_id)

    @staticmethod
    def _validate_input_coordinates(*coordinates: int) -> None:
        if not all(type(value) is int and 0 <= value <= 4096 for value in coordinates):
            raise ValueError("invalid ADB input coordinates")

    async def input_tap(self, node_id: int, x: int, y: int) -> None:
        self._validate_input_coordinates(x, y)
        await self._run_input(node_id, f"tap {x} {y}", 5.0)

    async def input_swipe(self, node_id: int, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 200) -> None:
        self._validate_input_coordinates(x1, y1, x2, y2)
        if type(duration_ms) is not int or not 50 <= duration_ms <= 2000:
            raise ValueError("invalid ADB swipe duration")
        await self._run_input(node_id, f"swipe {x1} {y1} {x2} {y2} {duration_ms}", max(5.0, duration_ms / 1000.0 + 3.5))

    async def input_keyevent(self, node_id: int, key: str) -> None:
        if not isinstance(key, str) or key not in LIVE_INPUT_KEYCODES:
            raise ValueError("unsupported ADB input key")
        await self._run_input(node_id, f"keyevent {LIVE_INPUT_KEYCODES[key]}", 5.0)


class AdbH264StreamCapturer(AdbRawScreencapCapturer):
    async def stream_segment(
        self, node_id: int, width: int, height: int, bitrate: int, *,
        time_limit: int = 180, first_frame_timeout: float = 4.5, idle_flush_seconds: float = 0.08,
        heartbeat_interval: float = 2.0, cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[AccessUnit | None]:
        """Yield access units, or None on a heartbeat, from one screenrecord socket."""
        loop = asyncio.get_running_loop()
        # Replace the Android shell so adbd reaps screenrecord directly on disconnect.
        service = (
            f"exec:exec screenrecord --output-format=h264 --bit-rate {bitrate} "
            f"--size {width}x{height} --time-limit {time_limit} -"
        )
        writer = None
        try:
            if cancel_event is not None and cancel_event.is_set():
                return
            first_deadline = loop.time() + first_frame_timeout
            try:
                async with asyncio.timeout_at(first_deadline):
                    reader, writer = await self._open_device_service(node_id, service)
            except ConnectionRefusedError:
                self._serial_cache.clear()
                if not await self._ensure_adb_server():
                    raise
                first_deadline = loop.time() + first_frame_timeout
                async with asyncio.timeout_at(first_deadline):
                    reader, writer = await self._open_device_service(node_id, service)

            parser = AnnexBStreamParser()
            started = False
            last_emitted = loop.time()
            segment_deadline = last_emitted + time_limit + 5.0
            while cancel_event is None or not cancel_event.is_set():
                deadline = segment_deadline if started else min(first_deadline, segment_deadline)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                eof = False
                interval = idle_flush_seconds if parser.has_pending_vcl() else 0.5
                try:
                    async with asyncio.timeout(min(remaining, interval)):
                        chunk = await reader.read(256 * 1024)
                except TimeoutError:
                    units = parser.flush_pending() if parser.has_pending_vcl() else []
                else:
                    eof = not chunk
                    units = parser.flush_pending() if eof else parser.feed(chunk)
                if cancel_event is not None and cancel_event.is_set():
                    return
                for unit in units:
                    if not started:
                        if loop.time() >= first_deadline:
                            break
                        if not (unit.is_keyframe and unit.sps and unit.pps):
                            continue
                        started = True
                    last_emitted = loop.time()
                    yield unit
                if eof:
                    break
                if started and loop.time() - last_emitted >= heartbeat_interval:
                    last_emitted = loop.time()
                    yield None
            if not started and (cancel_event is None or not cancel_event.is_set()):
                raise AdbRawCaptureError("screenrecord did not produce a first H.264 IDR")
        except (AdbRawCaptureError, OSError, EOFError, ValueError) as error:
            self._serial_cache.pop(node_id, None)
            detail = str(error) or "screenrecord first frame timed out"
            raise AdbH264CaptureError(f"ADB H.264 capture failed: {detail}") from error
        finally:
            if writer is not None:
                writer.close()
