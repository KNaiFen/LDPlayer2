from __future__ import annotations

import asyncio
from contextlib import suppress
import mmap
import os
import re
import shlex
import socket
import struct
import subprocess
import threading
import time
from typing import AsyncIterator, Awaitable, Callable
from uuid import uuid4

import cv2
import numpy as np

from ldplayer2_core.h264_fmp4 import AccessUnit, AnnexBStreamParser


LIVE_INPUT_KEYCODES = {"back": 4, "home": 3, "app_switch": 187, "enter": 66, "del": 67, "tab": 61}
LIVE_INPUT_APP_TARGETS = frozenset({"game", "executor", "proxy"})
LIVE_INPUT_SCRIPT_COMMANDS = frozenset({"stop", "start", "start_ui"})
_LIVE_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
_LIVE_COMPONENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+/[A-Za-z0-9_.$]+$")


def is_valid_live_input_text(value: object) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 256 and all(" " <= ch <= "~" for ch in value)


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


HOST_SHM_MAGIC = 0x314D4644
HOST_SHM_VERSION = 1
HOST_SHM_HEADER_SIZE = 64
HOST_SHM_FMT_RGBA8888 = 1
HOST_SHM_FMT_BGRA8888 = 2
HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT = 0x01
HOST_SHM_FLAG_FROM_HIDDEN_SKIP = 0x02
HOST_SHM_HEADER = struct.Struct("<12IQ2I")
HOST_SHM_DEFAULT_CAPACITY = 12 * 1024 * 1024
HOST_SHM_MAX_CAPACITY = 256 * 1024 * 1024
HOST_SHM_WAIT_TIMEOUT_SECONDS = 0.4


class HostShmCaptureError(RuntimeError):
    def __init__(self, message: str, *, reason: str = "shm_unavailable", received_bytes: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.received_bytes = received_bytes


class HostShmTimeoutError(HostShmCaptureError):
    pass


class VBoxPidSnapshot:
    """Coalesce observational PID lookups without reintroducing retired instances."""

    def __init__(self, resolver: Callable[[], Awaitable[dict[int, int]]], ttl_seconds: float = 20.0) -> None:
        self._resolver = resolver
        self._ttl_seconds = ttl_seconds
        self._pids: dict[int, int] = {}
        self._until = 0.0
        self._global_generation = 0
        self._node_generations: dict[int, int] = {}
        self._invalidated_nodes: set[int] = set()
        self._refresh_task: asyncio.Task[dict[int, int]] | None = None

    def generation(self, node_id: int) -> tuple[int, int]:
        return self._global_generation, self._node_generations.get(node_id, 0)

    def cached_pid(self, node_id: int) -> int | None:
        return self._pids.get(node_id) if time.monotonic() < self._until else None

    def invalidate(self, node_id: int | None = None) -> None:
        if node_id is None:
            self._until = 0.0
            self._global_generation += 1
            self._node_generations.clear()
            self._invalidated_nodes.clear()
            self._pids.clear()
        else:
            self._node_generations[node_id] = self._node_generations.get(node_id, 0) + 1
            self._invalidated_nodes.add(node_id)
            self._pids.pop(node_id, None)

    async def _refresh(self, global_generation: int, node_generations: dict[int, int]) -> dict[int, int]:
        pids = await self._resolver()
        if global_generation != self._global_generation:
            return {}
        self._invalidated_nodes = {
            node for node, generation in self._node_generations.items()
            if generation != node_generations.get(node, 0)
        }
        self._pids = {node: pid for node, pid in pids.items() if node not in self._invalidated_nodes}
        self._until = time.monotonic() + self._ttl_seconds
        return self._pids

    async def get_all(self) -> dict[int, int]:
        if not self._invalidated_nodes and time.monotonic() < self._until:
            return self._pids
        if self._refresh_task is None or self._refresh_task.done():
            task = self._refresh_task = asyncio.create_task(
                self._refresh(self._global_generation, self._node_generations.copy()),
            )
            # A cancelled caller leaves the shared refresh running for other readers.
            task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        return await asyncio.shield(self._refresh_task)

    async def get(self, node_id: int) -> int | None:
        if node_id not in self._invalidated_nodes and time.monotonic() < self._until:
            return self._pids.get(node_id)
        generation = self.generation(node_id)
        pids = await self.get_all()
        return pids.get(node_id) if generation == self.generation(node_id) else None


class HostShmFrameCapturer:
    """Read one requested frame from the public LD5 B1 SHM v1 contract."""

    def __init__(
        self,
        pid_resolver: Callable[[int], Awaitable[int | None]],
        *,
        timeout_seconds: float = HOST_SHM_WAIT_TIMEOUT_SECONDS,
        pids_resolver: Callable[[], Awaitable[dict[int, int]]] | None = None,
        pid_cache_ttl_seconds: float = 20.0,
    ) -> None:
        if os.name != "nt":
            raise HostShmCaptureError("host shared-memory capture requires Windows")
        self._pid_resolver = pid_resolver
        self._batch_pids = VBoxPidSnapshot(pids_resolver, pid_cache_ttl_seconds) if pids_resolver else None
        self._pid_cache_ttl_seconds = pid_cache_ttl_seconds
        self.timeout_seconds = timeout_seconds
        self._api = self._make_win32_api()
        self._node_pids: dict[int, int] = {}
        self._pid_cache_until: dict[int, float] = {}
        self._sessions: dict[int, dict[str, object]] = {}
        self._unavailable_until: dict[int, float] = {}
        self._sessions_lock = threading.Lock()
        self._pid_locks: dict[int, threading.Lock] = {}
        self._pid_users: dict[int, int] = {}
        self._resolving: dict[int, set[object]] = {}
        self._closed = False

    @staticmethod
    def _make_win32_api() -> dict[str, object]:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenFileMappingW.restype = wintypes.HANDLE
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForMultipleObjects.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD,
        ]
        kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        return {
            "ctypes": ctypes,
            "kernel32": kernel32,
            "FILE_MAP_ALL_ACCESS": 0x000F001F,
            "EVENT_MODIFY_STATE": 0x0002,
            "SYNCHRONIZE": 0x00100000,
            "PROCESS_SYNCHRONIZE": 0x00100000,
            "WAIT_OBJECT_0": 0,
            "WAIT_TIMEOUT": 0x102,
        }

    def _open_session(self, pid: int) -> dict[str, object]:
        api = self._api
        kernel32 = api["kernel32"]
        process = kernel32.OpenProcess(api["PROCESS_SYNCHRONIZE"], False, pid)
        if not process:
            raise HostShmCaptureError("target VBox process is unavailable")
        mapping = request = ready = None
        view = None
        try:
            shm_name = f"Local\\LD5_B1_FrameShm_v1_{pid}"
            req_name = f"Local\\LD5_B1_FrameReq_v1_{pid}"
            ready_name = f"Local\\LD5_B1_FrameReady_v1_{pid}"
            mapping = kernel32.OpenFileMappingW(api["FILE_MAP_ALL_ACCESS"], False, shm_name)
            request = kernel32.OpenEventW(api["EVENT_MODIFY_STATE"] | api["SYNCHRONIZE"], False, req_name)
            ready = kernel32.OpenEventW(api["SYNCHRONIZE"], False, ready_name)
            if not mapping or not request or not ready:
                raise HostShmCaptureError("host SHM v1 objects are unavailable")
            with mmap.mmap(-1, HOST_SHM_HEADER_SIZE, tagname=shm_name, access=mmap.ACCESS_READ) as probe:
                header = HOST_SHM_HEADER.unpack_from(probe)
            magic, version, header_size, capacity, writer_pid = header[:5]
            if (magic != HOST_SHM_MAGIC or version != HOST_SHM_VERSION or header_size != HOST_SHM_HEADER_SIZE
                    or writer_pid != pid or not 0 < capacity <= HOST_SHM_MAX_CAPACITY):
                raise HostShmCaptureError("host SHM v1 mapping header failed validation")
            view = mmap.mmap(-1, HOST_SHM_HEADER_SIZE + capacity, tagname=shm_name, access=mmap.ACCESS_WRITE)
            if len(view) < HOST_SHM_HEADER_SIZE + capacity:
                raise HostShmCaptureError("host SHM v1 mapping is shorter than its capacity")
            return {"pid": pid, "process": process, "mapping": mapping, "request": request,
                    "ready": ready, "view": view, "capacity": capacity,
                    "last_used_monotonic": time.monotonic()}
        except BaseException:
            if view is not None:
                view.close()
            for handle in (ready, request, mapping, process):
                if handle:
                    kernel32.CloseHandle(handle)
            raise

    def _dispose_session(self, session: dict[str, object]) -> None:
        session["view"].close()
        for key in ("ready", "request", "mapping", "process"):
            self._api["kernel32"].CloseHandle(session[key])

    def _capture_session_pixels(self, session: dict[str, object], pid: int, *,
                                frame_timeout_seconds: float | None = None) -> tuple[np.ndarray, int]:
        import ctypes

        api = self._api
        kernel32 = api["kernel32"]
        process = session.get("process")
        if process and kernel32.WaitForSingleObject(process, 0) != api["WAIT_TIMEOUT"]:
            raise HostShmCaptureError("target VBox process exited")
        wait_handles = (ctypes.c_void_p * 2)(session["ready"], process) if process else None
        view = session["view"]
        req_value = ctypes.c_long.from_buffer(view, 0x14)
        target = (int(req_value.value) + 1) & 0xFFFFFFFF
        if target == 0:
            target = 1
        req_value.value = ctypes.c_long(target).value
        del req_value
        if not kernel32.SetEvent(session["request"]):
            raise HostShmCaptureError("could not signal host SHM frame request")

        deadline = time.monotonic() + (self.timeout_seconds if frame_timeout_seconds is None else frame_timeout_seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if process and kernel32.WaitForSingleObject(process, 0) != api["WAIT_TIMEOUT"]:
                    raise HostShmCaptureError("target VBox process exited")
                raise HostShmTimeoutError("host SHM frame request timed out", reason="shm_timeout")
            wait_ms = max(1, int(remaining * 1000 + 0.999))
            if wait_handles is None:
                wait_result = kernel32.WaitForSingleObject(session["ready"], wait_ms)
            else:
                wait_result = kernel32.WaitForMultipleObjects(2, wait_handles, False, wait_ms)
                if wait_result == api["WAIT_OBJECT_0"] + 1:
                    raise HostShmCaptureError("target VBox process exited")
            if wait_result == api["WAIT_TIMEOUT"]:
                if process and kernel32.WaitForSingleObject(process, 0) != api["WAIT_TIMEOUT"]:
                    raise HostShmCaptureError("target VBox process exited")
                raise HostShmTimeoutError("host SHM frame request timed out", reason="shm_timeout")
            if wait_result != api["WAIT_OBJECT_0"]:
                raise HostShmCaptureError("waiting for the host SHM frame failed")
            fields = HOST_SHM_HEADER.unpack_from(view)
            (magic, version, header_size, capacity, writer_pid, _, frame_seq, width, height,
             stride, pixel_format, flags, _, data_bytes, status) = fields
            if (magic != HOST_SHM_MAGIC or version != HOST_SHM_VERSION or header_size != HOST_SHM_HEADER_SIZE
                    or writer_pid != pid or capacity != session["capacity"]
                    or capacity > len(view) - HOST_SHM_HEADER_SIZE):
                raise HostShmCaptureError("host SHM frame header failed validation")
            if frame_seq != target:
                continue
            if (status != 0 or width <= 0 or height <= 0 or stride < width * 4
                    or data_bytes < stride * height or data_bytes > capacity):
                raise HostShmCaptureError("host SHM frame header failed validation")
            if pixel_format not in (HOST_SHM_FMT_RGBA8888, HOST_SHM_FMT_BGRA8888):
                raise HostShmCaptureError("host SHM pixel format is unsupported")
            pixels = bytes(view[HOST_SHM_HEADER_SIZE:HOST_SHM_HEADER_SIZE + data_bytes])
            frame = np.ndarray((height, width, 4), dtype=np.uint8, buffer=pixels,
                               strides=(stride, 4, 1))
            if flags & HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT:
                frame = frame[::-1]
            return frame, pixel_format

    def _capture_sync(self, node_id: int, pid: int, *, live_max_edge: int | None = None,
                      frame_timeout_seconds: float | None = None) -> bytes | np.ndarray:
        with self._sessions_lock:
            if self._closed or self._node_pids.get(node_id) != pid:
                raise HostShmCaptureError("host SHM capture was released")
            pid_lock = self._pid_locks.setdefault(pid, threading.Lock())
            self._pid_users[pid] = self._pid_users.get(pid, 0) + 1
        try:
            with pid_lock:
                with self._sessions_lock:
                    if self._closed or self._node_pids.get(node_id) != pid:
                        raise HostShmCaptureError("host SHM capture was released")
                    session = self._sessions.get(pid)
                    unavailable_until = self._unavailable_until.get(pid, 0.0)
                if time.monotonic() < unavailable_until:
                    if session is not None:
                        process = session["process"]
                        if not process or self._api["kernel32"].WaitForSingleObject(
                            process, 0,
                        ) == self._api["WAIT_TIMEOUT"]:
                            raise HostShmTimeoutError("host SHM frame request is cooling down", reason="shm_cooldown")
                    else:
                        raise HostShmCaptureError("host SHM v1 objects are unavailable")
                if session is None:
                    try:
                        session = self._open_session(pid)
                    except HostShmCaptureError:
                        with self._sessions_lock:
                            self._unavailable_until[pid] = time.monotonic() + 1.0
                        raise
                    with self._sessions_lock:
                        self._sessions[pid] = session
                        self._unavailable_until.pop(pid, None)
                try:
                    frame, pixel_format = self._capture_session_pixels(
                        session, pid, frame_timeout_seconds=frame_timeout_seconds,
                    )
                    if live_max_edge is not None:
                        frame = resize_image_to_max_edge(frame, live_max_edge)
                        conversion = cv2.COLOR_RGBA2BGR if pixel_format == HOST_SHM_FMT_RGBA8888 else cv2.COLOR_BGRA2BGR
                        return cv2.cvtColor(frame, conversion)
                    conversion = cv2.COLOR_RGBA2RGB if pixel_format == HOST_SHM_FMT_RGBA8888 else cv2.COLOR_BGRA2RGB
                    rgb = cv2.cvtColor(frame, conversion)
                    return struct.pack("<III", frame.shape[1], frame.shape[0], 3) + rgb.tobytes()
                except HostShmTimeoutError:
                    with self._sessions_lock:
                        self._unavailable_until[pid] = time.monotonic() + 0.8
                    raise
                except BaseException:
                    with self._sessions_lock:
                        self._sessions.pop(pid)
                        self._unavailable_until[pid] = time.monotonic() + 1.0
                    self._dispose_session(session)
                    raise
        finally:
            with self._sessions_lock:
                if pid in self._sessions:
                    self._sessions[pid]["last_used_monotonic"] = time.monotonic()
                self._pid_users[pid] -= 1
                if self._pid_users[pid] == 0:
                    del self._pid_users[pid]
                retired = self._retire_unreferenced_pid_locked(pid)
            if retired is not None:
                self._dispose_session(retired)

    def reclaim_idle_sessions(self, max_idle_seconds: float = 180.0) -> int:
        cutoff = time.monotonic() - max_idle_seconds
        with self._sessions_lock:
            idle = [pid for pid, session in self._sessions.items()
                    if self._pid_users.get(pid, 0) == 0 and session["last_used_monotonic"] <= cutoff]
            retired = [self._sessions.pop(pid) for pid in idle]
        for session in retired:
            self._dispose_session(session)
        return len(retired)

    def _retire_unreferenced_pid_locked(self, pid: int) -> dict[str, object] | None:
        if pid in self._pid_users or pid in self._node_pids.values():
            return None
        self._pid_locks.pop(pid, None)
        self._unavailable_until.pop(pid, None)
        return self._sessions.pop(pid, None)

    async def _capture(self, node_id: int, *, live_max_edge: int | None = None,
                      frame_timeout_seconds: float | None = None) -> bytes | np.ndarray:
        token = object()
        batch = self._batch_pids
        generation = batch.generation(node_id) if batch is not None else None
        with self._sessions_lock:
            if self._closed:
                raise HostShmCaptureError("host SHM capturer is closed")
            now = time.monotonic()
            pid = self._node_pids[node_id] if batch is None and now < self._pid_cache_until.get(node_id, 0.0) else None
            if pid is not None:
                self._pid_cache_until[node_id] = now + 2.0
            else:
                self._pid_cache_until = {node: until for node, until in self._pid_cache_until.items() if until > now}
                self._unavailable_until = {pid: until for pid, until in self._unavailable_until.items() if until > now}
                pending = self._resolving.setdefault(node_id, set())
                pending.add(token)
        if pid is None:
            try:
                pid = await (batch.get(node_id) if batch is not None else self._pid_resolver(node_id))
                with self._sessions_lock:
                    if self._closed or self._resolving.get(node_id) is not pending:
                        raise HostShmCaptureError("host SHM capture was released")
                    if type(pid) is int and pid > 0:
                        old_pid = self._node_pids.get(node_id)
                        self._node_pids[node_id] = pid
                        self._pid_cache_until[node_id] = time.monotonic() + (
                            self._pid_cache_ttl_seconds if batch is not None else 2.0
                        )
                        retired = self._retire_unreferenced_pid_locked(old_pid) if old_pid not in (None, pid) else None
                    else:
                        retired = self._release_node_locked(node_id)
                if retired is not None:
                    self._dispose_session(retired)
                if type(pid) is not int or pid <= 0:
                    raise HostShmCaptureError("list2 has no active VBox PID for the node")
            finally:
                with self._sessions_lock:
                    pending.discard(token)
                    if not pending and self._resolving.get(node_id) is pending:
                        del self._resolving[node_id]
        try:
            frame = await asyncio.to_thread(
                self._capture_sync, node_id, pid, live_max_edge=live_max_edge, frame_timeout_seconds=frame_timeout_seconds,
            )
            if batch is not None and batch.generation(node_id) != generation:
                raise HostShmCaptureError("host SHM capture was released")
            return frame
        except HostShmTimeoutError:
            raise
        except (HostShmCaptureError, OSError, ValueError):
            with self._sessions_lock:
                if self._node_pids.get(node_id) == pid and (batch is None or batch.generation(node_id) == generation):
                    self._pid_cache_until.pop(node_id, None)
                    if batch is not None:
                        batch.invalidate(node_id)
            raise

    async def capture_raw(self, node_id: int, *, frame_timeout_seconds: float | None = None) -> bytes:
        return await self._capture(node_id, frame_timeout_seconds=frame_timeout_seconds)

    async def capture_bgr(self, node_id: int, *, frame_timeout_seconds: float | None = None) -> tuple[np.ndarray, int]:
        frame = await self._capture(node_id, live_max_edge=0, frame_timeout_seconds=frame_timeout_seconds)
        return frame, 12 + frame.nbytes

    async def capture_live_frame(self, node_id: int, max_edge: int) -> np.ndarray:
        """Capture one SHM frame directly as BGR for the live encoder."""
        return await self._capture(node_id, live_max_edge=max_edge)

    def _release_node_locked(self, node_id: int) -> dict[str, object] | None:
        self._resolving.pop(node_id, None)
        self._pid_cache_until.pop(node_id, None)
        pid = self._node_pids.pop(node_id, None)
        return self._retire_unreferenced_pid_locked(pid) if pid is not None else None

    def release_node(self, node_id: int) -> None:
        if self._batch_pids is not None:
            self._batch_pids.invalidate(node_id)
        with self._sessions_lock:
            retired = self._release_node_locked(node_id)
        if retired is not None:
            self._dispose_session(retired)

    def close(self) -> None:
        with self._sessions_lock:
            self._closed = True
        self.release_all()

    def release_all(self) -> None:
        if self._batch_pids is not None:
            self._batch_pids.invalidate()
        with self._sessions_lock:
            self._node_pids.clear()
            self._pid_cache_until.clear()
            self._resolving.clear()
            self._unavailable_until.clear()
            retired = [self._retire_unreferenced_pid_locked(pid) for pid in tuple(self._pid_locks)]
        for session in retired:
            if session is not None:
                self._dispose_session(session)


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
    def __init__(
        self, message: str, *, reason: str = "adb_failed", received_bytes: int | None = None,
        submitted: bool = False,
    ):
        super().__init__(message)
        self.reason = reason
        self.received_bytes = received_bytes
        self.submitted = submitted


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
        self.on_serial_cleared: Callable[[int | None], None] | None = None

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
        prefer_network_serial: bool | Callable[[int], bool] = False,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self._adb_executable = adb_executable
        self._server_coordinator = server_coordinator or AdbServerCoordinator()
        self._serial_cache: dict[int, str] = {}
        self.prefer_network_serial = prefer_network_serial

    def clear_serial_cache(self, node_id: int | None = None, *, reset_server_cooldown: bool = False) -> None:
        if node_id is None:
            self._serial_cache.clear()
        else:
            self._serial_cache.pop(node_id, None)
        if self._server_coordinator.on_serial_cleared is not None:
            self._server_coordinator.on_serial_cleared(node_id)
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
        payload = service.encode("utf-8")
        if len(payload) > 0xFFFF:
            raise ValueError("ADB service request exceeds 65535 bytes")
        writer.write(f"{len(payload):04x}".encode("ascii") + payload)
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

    async def _try_disconnect_network_serial(self, network_serial: str) -> None:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        self._configure_socket(writer)
        try:
            await self._request(reader, writer, f"host:disconnect:{network_serial}")
            size = int(await reader.readexactly(4), 16)
            await reader.readexactly(size)
        except (AdbRawCaptureError, OSError, EOFError, ValueError):
            pass
        finally:
            with suppress(OSError, RuntimeError):
                writer.close()

    async def disconnect_network_serial(self, node_id: int, *, timeout: float = 3.0) -> None:
        serial = f"127.0.0.1:{5555 + 2 * int(node_id)}"
        self.clear_serial_cache(int(node_id))
        try:
            async with asyncio.timeout(timeout):
                await self._try_disconnect_network_serial(serial)
        except (TimeoutError, OSError, AdbRawCaptureError):
            pass

    async def ensure_network_serial(self, node_id: int, *, timeout: float = 5.0) -> bool:
        serial = f"127.0.0.1:{5555 + 2 * int(node_id)}"
        try:
            async with asyncio.timeout(timeout):
                try:
                    devices = await self._list_online_devices()
                except ConnectionRefusedError:
                    if not await self._ensure_adb_server():
                        raise
                    devices = await self._list_online_devices()
                if f"{serial}\tdevice" in devices:
                    self._serial_cache[int(node_id)] = serial
                    return True
                if f"{serial}\toffline" in devices:
                    self.clear_serial_cache(int(node_id))
                    await self._try_disconnect_network_serial(serial)
                if not await self._try_connect_network_serial(serial):
                    return False
                for attempt in range(3):
                    devices = await self._list_online_devices()
                    if f"{serial}\tdevice" in devices:
                        self._serial_cache[int(node_id)] = serial
                        return True
                    if attempt < 2:
                        await asyncio.sleep(0.15)
                return False
        except ConnectionRefusedError:
            self.clear_serial_cache(int(node_id))
            raise
        except (TimeoutError, AdbRawCaptureError, OSError, EOFError, ValueError):
            self.clear_serial_cache(int(node_id))
            return False

    def _network_only(self, node_id: int) -> bool:
        prefer = self.prefer_network_serial
        return prefer(node_id) if callable(prefer) else prefer

    async def _find_serial(self, node_id: int, *, prefer_network_serial: bool = False) -> str:
        emulator_serial = f"emulator-{5554 + node_id * 2}"
        network_serial = f"127.0.0.1:{5555 + node_id * 2}"
        candidates = ((network_serial,) if prefer_network_serial or self._network_only(node_id)
                      else (emulator_serial, network_serial))
        devices = await self._list_online_devices()
        for serial in candidates:
            if f"{serial}\tdevice" in devices:
                self._serial_cache[node_id] = serial
                return serial
        if f"{network_serial}\toffline" in devices:
            self.clear_serial_cache(node_id)
            await self._try_disconnect_network_serial(network_serial)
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
        raise AdbRawCaptureError("target emulator adb serial not found", reason="serial_not_found")

    async def capture_raw(self, node_id: int) -> bytes:
        success = False
        size = None
        try:
            async with asyncio.timeout(self.timeout_seconds) as deadline:
                reader, writer = await self._open_device_service(
                    node_id, "exec:/system/bin/screencap", retry_on_refused=True, capture_deadline=deadline,
                )
                try:
                    chunks: list[bytes] = []
                    size = 0
                    while chunk := await reader.read(262144):
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise AdbRawCaptureError("raw screencap exceeds the byte limit", reason="raw_too_large", received_bytes=size)
                        chunks.append(chunk)
                finally:
                    writer.close()
            success = True
            return b"".join(chunks)
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB raw screencap timed out", reason="raw_timeout", received_bytes=size) from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB raw screencap failed: {error}", received_bytes=size) from error
        finally:
            if not success:
                self.clear_serial_cache(node_id)


    async def run_exec_output(
        self, node_id: int, shell_command: str, *, timeout: float = 6.0, max_bytes: int = 512 * 1024,
        prefer_network_serial: bool = False,
    ) -> str:
        success = False
        submitted = False
        max_bytes = max(1, int(max_bytes))
        try:
            async with asyncio.timeout(timeout) as deadline:
                reader, writer = await self._open_device_service(
                    node_id, f"exec:{shell_command}", retry_on_refused=False,
                    **({"prefer_network_serial": True, "capture_deadline": deadline} if prefer_network_serial else {}),
                )
                submitted = True
                try:
                    output = bytearray()
                    while len(output) < max_bytes:
                        chunk = await reader.read(min(65536, max_bytes - len(output)))
                        if not chunk:
                            break
                        output.extend(chunk)
                    if len(output) == max_bytes and await reader.read(1):
                        raise AdbRawCaptureError(
                            "ADB read command exceeds the byte limit", reason="output_too_large", submitted=True,
                        )
                finally:
                    writer.close()
            success = True
            return output.decode("utf-8", errors="replace")
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB read command timed out", submitted=submitted) from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB read command failed: {error}", submitted=submitted) from error
        finally:
            if not success:
                self.clear_serial_cache(node_id)

    async def run_shell_checked(
        self,
        node_id: int,
        shell_command: str,
        *,
        timeout: float = 6.0,
        max_bytes: int = 4 * 1024 * 1024,
        prefer_network_serial: bool = True,
    ) -> tuple[str, int]:
        max_bytes = max(1, int(max_bytes))
        marker = f"__LDP_RC_{uuid4().hex}__"
        script = f'{shell_command}; __ldp_rc=$?; printf "\\n{marker}:%s\\n" "$__ldp_rc"'
        service = f"exec:/system/bin/sh -c {shlex.quote(script)}"
        success = False
        submitted = False
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await self._open_device_service(
                    node_id,
                    service,
                    retry_on_refused=not prefer_network_serial,
                    prefer_network_serial=prefer_network_serial,
                )
                submitted = True
                try:
                    output = bytearray()
                    limit = max_bytes + len(marker) + 16
                    while len(output) < limit:
                        chunk = await reader.read(min(65536, limit - len(output)))
                        if not chunk:
                            break
                        output.extend(chunk)
                    if len(output) == limit and await reader.read(1):
                        raise AdbRawCaptureError(
                            "ADB shell output exceeds the byte limit", reason="output_too_large", submitted=True,
                        )
                finally:
                    writer.close()
            match = re.search(rb"\n" + marker.encode("ascii") + rb":(\d+)\n$", bytes(output))
            if match is None:
                raise AdbRawCaptureError("ADB shell exit status is missing", submitted=True)
            stdout_bytes = bytes(output[:match.start()])
            if len(stdout_bytes) > max_bytes:
                raise AdbRawCaptureError(
                    "ADB shell output exceeds the byte limit", reason="output_too_large", submitted=True,
                )
            success = True
            return stdout_bytes.decode("utf-8", errors="replace"), int(match.group(1))
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB shell command timed out", submitted=submitted) from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB shell command failed: {error}", submitted=submitted) from error
        finally:
            if not success:
                self.clear_serial_cache(node_id)

    async def _open_device_service(
        self, node_id: int, service: str, *, retry_on_refused: bool = False,
        capture_deadline: asyncio.Timeout | None = None, prefer_network_serial: bool = False,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        loop = asyncio.get_running_loop()
        capture_budget = capture_deadline.when() - loop.time() if capture_deadline is not None else None
        while True:
            writer = None
            submitted = False
            try:
                network = prefer_network_serial or self._network_only(node_id)
                serial = self._serial_cache.get(node_id)
                if not serial or (network and serial != f"127.0.0.1:{5555 + node_id * 2}"):
                    serial = await self._find_serial(node_id, prefer_network_serial=network)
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
                if isinstance(error, AdbRawCaptureError):
                    error.submitted = submitted
                if prefer_network_serial and not submitted and (
                    not isinstance(error, asyncio.CancelledError)
                    or capture_deadline is not None and capture_deadline.expired()
                ):
                    raise AdbRawCaptureError(str(error), reason="transport_unavailable") from error
                if submitted or not retry_on_refused or not isinstance(error, ConnectionRefusedError):
                    raise
                self.clear_serial_cache(node_id)
                if capture_deadline is not None:
                    # Server startup is separate from the raw read / first IDR budget.
                    capture_deadline.reschedule(None)
                if not await self._ensure_adb_server():
                    raise
                if capture_deadline is not None:
                    capture_deadline.reschedule(loop.time() + capture_budget)
                retry_on_refused = False

    async def probe_display_size(self, node_id: int) -> tuple[int, int] | None:
        try:
            async with asyncio.timeout(6.0):
                reader, writer = await self._open_device_service(node_id, "exec:wm size", retry_on_refused=True)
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

    async def _run_exec_ok(
        self,
        node_id: int,
        shell_command: str,
        timeout: float,
        *,
        label: str = "ADB command",
        prefer_network_serial: bool = False,
    ) -> None:
        success = False
        submitted = False
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await self._open_device_service(
                    node_id,
                    f"exec:{shell_command} >/dev/null 2>&1 && printf OK",
                    retry_on_refused=not prefer_network_serial,
                    prefer_network_serial=prefer_network_serial,
                )
                submitted = True
                try:
                    response = await reader.read()
                finally:
                    writer.close()
            if response.strip() != b"OK":
                raise AdbRawCaptureError(f"{label} did not report success", submitted=True)
            success = True
        except TimeoutError as error:
            raise AdbRawCaptureError(f"{label} timed out", submitted=submitted) from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"{label} failed: {error}", submitted=submitted) from error
        finally:
            if not success:
                self.clear_serial_cache(node_id)

    async def _run_input(self, node_id: int, arguments: str, timeout: float) -> None:
        await self._run_exec_ok(node_id, f"input {arguments}", timeout, label="ADB input")

    async def list_third_party_packages(self, node_id: int) -> list[str]:
        success = False
        try:
            async with asyncio.timeout(6.0):
                reader, writer = await self._open_device_service(
                    node_id, "exec:pm list packages -3 -e", retry_on_refused=True,
                )
                try:
                    response = await reader.read()
                finally:
                    writer.close()
            packages: list[str] = []
            seen: set[str] = set()
            for raw_line in response.decode("utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line.startswith("package:"):
                    continue
                pkg = line[len("package:"):].strip()
                if pkg and _LIVE_PACKAGE_RE.fullmatch(pkg) and pkg not in seen:
                    seen.add(pkg)
                    packages.append(pkg)
            success = True
            return packages
        except TimeoutError as error:
            raise AdbRawCaptureError("ADB package list timed out") from error
        except (OSError, EOFError, ValueError) as error:
            raise AdbRawCaptureError(f"ADB package list failed: {error}") from error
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

    async def input_text(self, node_id: int, text: str) -> None:
        from .login_automation import _encode_android_input_text

        if not is_valid_live_input_text(text):
            raise ValueError("键盘文本必须为 1–256 个可打印 ASCII 字符")
        # Android interprets %s inside one input argument as a space.
        parts = re.split(r"(?<=%)(?=s)", text)
        command = " && ".join(_encode_android_input_text(part) for part in parts)
        if len(parts) > 1:
            command = f"{{ {command}; }}"
        try:
            await self._run_exec_ok(node_id, command, 8.0, label="ADB text input")
        except RuntimeError:
            raise AdbRawCaptureError("客机键盘文本输入失败") from None

    async def switch_app(self, node_id: int, package_name: str, activity: str | None = None) -> None:
        pkg = str(package_name or "").strip()
        if not _LIVE_PACKAGE_RE.fullmatch(pkg):
            raise ValueError("invalid Android package name")
        component = ""
        if activity:
            act = str(activity).strip()
            candidate = act if "/" in act else f"{pkg}/{act}"
            if not _LIVE_COMPONENT_RE.fullmatch(candidate) or candidate.split("/", 1)[0] != pkg:
                raise ValueError("invalid Android component name")
            component = candidate
        if component:
            cmd = f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n {component}"
        else:
            cmd = (
                f'comp=$(cmd package resolve-activity --brief {pkg} 2>/dev/null | tail -n 1); '
                f'case "$comp" in {pkg}/*) am start -n "$comp" ;; '
                f'*) monkey -p {pkg} -c android.intent.category.LAUNCHER 1 ;; esac'
            )
        await self._run_exec_ok(node_id, cmd, 8.0, label="ADB app switch")

    async def control_script(self, node_id: int, executor_package: str, command: str) -> None:
        pkg = str(executor_package or "").strip()
        if not _LIVE_PACKAGE_RE.fullmatch(pkg):
            raise ValueError("invalid executor package name")
        if command not in LIVE_INPUT_SCRIPT_COMMANDS:
            raise ValueError("unsupported script control command")
        service = f"{pkg}/com.xxexecutor.engine.EngineForegroundService"
        if command == "stop":
            cmd = f"am startservice -n {service} -a com.xxexecutor.engine.STOP_KEEP_ARMED"
        elif command == "start":
            cmd = f"am startservice -n {service} -a com.xxexecutor.engine.RUN_SELECTED --ez auto_confirm_ui true"
        else:
            cmd = f"am startservice -n {service} -a com.xxexecutor.engine.RUN_SELECTED --ez auto_confirm_ui false"
        await self._run_exec_ok(node_id, cmd, 8.0, label="ADB script control")


class AdbH264StreamCapturer(AdbRawScreencapCapturer):
    async def stream_segment(
        self, node_id: int, width: int, height: int, bitrate: int, *,
        time_limit: int = 60, first_frame_timeout: float = 4.5, idle_flush_seconds: float = 0.25,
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
            async with asyncio.timeout(first_frame_timeout) as deadline:
                reader, writer = await self._open_device_service(
                    node_id, service, retry_on_refused=True, capture_deadline=deadline,
                )
                first_deadline = deadline.when()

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
            self.clear_serial_cache(node_id)
            detail = str(error) or "screenrecord first frame timed out"
            raise AdbH264CaptureError(f"ADB H.264 capture failed: {detail}") from error
        finally:
            if writer is not None:
                writer.close()
