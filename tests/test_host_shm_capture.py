from __future__ import annotations

import asyncio
import ctypes
import mmap
import os
import subprocess
import sys
import threading
import time
import unittest
from ctypes import wintypes
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ldplayer2_core.live_capture import (
    HOST_SHM_DEFAULT_CAPACITY,
    HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT,
    HOST_SHM_FMT_BGRA8888,
    HOST_SHM_FMT_RGBA8888,
    HOST_SHM_HEADER,
    HOST_SHM_MAGIC,
    HOST_SHM_VERSION,
    HostShmCaptureError,
    HostShmFrameCapturer,
    HostShmTimeoutError,
    decode_raw_screencap_view,
    raw_view_to_bgr,
)
from ldplayer2_core.utils import CommandExecutionError


class NamedShmWriter:
    def __init__(
        self, pid: int, *, pixel_format: int, flags: int = 0, width: int = 3, height: int = 2,
        row_padding: int = 0,
    ) -> None:
        self.pid = pid
        self.pixel_format = pixel_format
        self.flags = flags
        self.width = width
        self.height = height
        self.stride = width * 4 + row_padding
        self.capacity = HOST_SHM_DEFAULT_CAPACITY
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateFileMappingW.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                                     wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR]
        self.kernel32.CreateFileMappingW.restype = wintypes.HANDLE
        self.kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                                wintypes.DWORD, ctypes.c_size_t]
        self.kernel32.MapViewOfFile.restype = wintypes.LPVOID
        self.kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel32.CreateEventW.restype = wintypes.HANDLE
        self.kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel32.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.UnmapViewOfFile.argtypes = [wintypes.LPVOID]
        prefix = f"Local\\LD5_B1_Frame"
        self.mapping = self.kernel32.CreateFileMappingW(
            wintypes.HANDLE(-1), None, 0x04, 0, 64 + self.capacity, f"{prefix}Shm_v1_{pid}",
        )
        if not self.mapping:
            raise ctypes.WinError(ctypes.get_last_error())
        self.address = self.kernel32.MapViewOfFile(self.mapping, 0xF001F, 0, 0, 64 + self.capacity)
        if not self.address:
            raise ctypes.WinError(ctypes.get_last_error())
        self.view = mmap.mmap(-1, 64 + self.capacity, tagname=f"{prefix}Shm_v1_{pid}",
                              access=mmap.ACCESS_WRITE)
        self.view[:] = bytes(len(self.view))
        self.view[:64] = HOST_SHM_HEADER.pack(
            HOST_SHM_MAGIC, HOST_SHM_VERSION, 64, self.capacity, pid, 0, 0, self.width, self.height,
            self.stride, self.pixel_format, self.flags, 0, 0, 0,
        )
        self.request = self.kernel32.CreateEventW(None, False, False, f"{prefix}Req_v1_{pid}")
        self.ready = self.kernel32.CreateEventW(None, False, False, f"{prefix}Ready_v1_{pid}")
        if not self.request or not self.ready:
            raise ctypes.WinError(ctypes.get_last_error())
        self._mutation: dict[str, int] | None = None
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def mutate_next(self, **values: int) -> None:
        self._mutation = values

    def _pixels(self, req: int) -> bytes:
        data = bytearray()
        for y in range(self.height):
            for x in range(self.width):
                if self.pixel_format == HOST_SHM_FMT_RGBA8888:
                    data.extend((req & 255, y, x, 255))
                else:
                    data.extend((x, y, req & 255, 255))
            data.extend(bytes(self.stride - self.width * 4))
        return bytes(data)

    def _run(self) -> None:
        while not self._stopping.is_set():
            if self.kernel32.WaitForSingleObject(self.request, 50) != 0:
                continue
            old = HOST_SHM_HEADER.unpack_from(self.view)
            target = old[5]
            mutation = self._mutation or {}
            self._mutation = None
            pixels = self._pixels(target)
            header = [HOST_SHM_MAGIC, HOST_SHM_VERSION, 64, self.capacity, self.pid, target, target,
                      self.width, self.height, self.stride, self.pixel_format, self.flags,
                      time.perf_counter_ns(), len(pixels), 0]
            for name, value in mutation.items():
                offsets = {"magic": 0, "version": 1, "header_size": 2, "capacity_bytes": 3,
                           "writer_pid": 4, "frame_seq": 6, "width": 7, "height": 8,
                           "stride": 9, "pixel_format": 10, "flags": 11, "data_bytes": 13, "status": 14}
                header[offsets[name]] = value
            self.view[64:64 + len(pixels)] = pixels
            self.view[:64] = HOST_SHM_HEADER.pack(*header)
            self.kernel32.SetEvent(self.ready)

    def close(self) -> None:
        self.pause()
        self.view.close()
        self.kernel32.UnmapViewOfFile(self.address)
        for handle in (self.ready, self.request, self.mapping):
            self.kernel32.CloseHandle(handle)

    def pause(self) -> None:
        self._stopping.set()
        self._thread.join(1)


@unittest.skipUnless(os.name == "nt", "SHM v1 uses Win32 named mappings and events")
class HostShmCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.pid = os.getpid()
        self.writer = NamedShmWriter(self.pid, pixel_format=HOST_SHM_FMT_RGBA8888,
                                     flags=HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT)
        self.pid_value = self.pid
        self.capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=self.pid_value),
                                             timeout_seconds=0.12)

    async def asyncTearDown(self) -> None:
        self.capturer.close()
        self.writer.close()

    async def test_per_call_wait_does_not_change_live_frame_timeout(self):
        with patch.object(self.capturer, "_capture_session_pixels", wraps=self.capturer._capture_session_pixels) as pixels:
            await self.capturer.capture_raw(1, frame_timeout_seconds=1.2)
            await self.capturer.capture_live_frame(1, 64)
        self.assertEqual([call.kwargs["frame_timeout_seconds"] for call in pixels.call_args_list], [1.2, None])
        self.assertEqual(self.capturer.timeout_seconds, 0.12)

    async def test_rgba_bottom_left_is_flipped_and_converted_to_bgr(self) -> None:
        raw = await self.capturer.capture_raw(1)
        view, width, height, pixel_format = decode_raw_screencap_view(raw)
        image = raw_view_to_bgr(view, pixel_format)
        self.assertEqual((width, height), (3, 2))
        self.assertEqual(tuple(image[0, 0]), (0, 1, 1))
        self.assertEqual(tuple(image[1, 2]), (2, 0, 1))

    async def test_bgra_without_flip_preserves_row_order(self) -> None:
        self.writer.close()
        self.writer = NamedShmWriter(self.pid, pixel_format=HOST_SHM_FMT_BGRA8888)
        self.capturer.close()
        self.capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=self.pid_value),
                                             timeout_seconds=0.12)
        raw = await self.capturer.capture_raw(2)
        view, _, _, pixel_format = decode_raw_screencap_view(raw)
        image = raw_view_to_bgr(view, pixel_format)
        self.assertEqual(tuple(image[0, 0]), (0, 0, 1))
        self.assertEqual(tuple(image[1, 2]), (2, 1, 1))

    async def test_live_bgr_path_handles_rgba_bgra_stride_and_bottom_left(self) -> None:
        expected = (
            (HOST_SHM_FMT_RGBA8888, HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT, (0, 1, 1), (2, 0, 1)),
            (HOST_SHM_FMT_BGRA8888, 0, (0, 0, 1), (2, 1, 1)),
        )
        for pixel_format, flags, top_left, bottom_right in expected:
            with self.subTest(pixel_format=pixel_format, flags=flags):
                self.writer.close()
                self.writer = NamedShmWriter(self.pid, pixel_format=pixel_format, flags=flags, row_padding=12)
                self.capturer.close()
                self.capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=self.pid),
                                                     timeout_seconds=0.12)
                image = await self.capturer.capture_live_frame(2, 4096)
                self.assertEqual(image.shape, (2, 3, 3))
                self.assertEqual(tuple(image[0, 0]), top_left)
                self.assertEqual(tuple(image[1, 2]), bottom_right)

    async def test_capture_bgr_matches_raw_with_padding_and_reclaims_only_idle(self):
        for fmt in (HOST_SHM_FMT_RGBA8888, HOST_SHM_FMT_BGRA8888):
            self.capturer.release_all()
            self.writer.close()
            self.writer = NamedShmWriter(self.pid, pixel_format=fmt, row_padding=12,
                                         flags=HOST_SHM_FLAG_ORIGIN_BOTTOM_LEFT)
            pixels = self.writer._pixels(17)
            with patch.object(self.writer, "_pixels", return_value=pixels):
                raw = await self.capturer.capture_raw(3)
                image, size = await self.capturer.capture_bgr(3)
            view, _, _, pixel_format = decode_raw_screencap_view(raw)
            expected = raw_view_to_bgr(view, pixel_format)
            self.assertEqual(size, len(raw))
            session = self.capturer._sessions[self.pid]
            lock = self.capturer._pid_locks[self.pid]
            self.assertEqual(self.capturer.reclaim_idle_sessions(), 0)
            session["last_used_monotonic"] -= 180
            with lock:
                self.capturer._pid_users[self.pid] = 1
                self.assertEqual(self.capturer.reclaim_idle_sessions(), 0)
                del self.capturer._pid_users[self.pid]
                self.assertEqual(await asyncio.wait_for(asyncio.to_thread(self.capturer.reclaim_idle_sessions), 1), 1)
            self.assertTrue(session["view"].closed)
            self.assertIs(self.capturer._pid_locks[self.pid], lock)
            self.assertTrue((image == expected).all())
            await self.capturer.capture_bgr(3)

    async def test_same_pid_requests_are_serialized_and_keep_order(self) -> None:
        frames = await asyncio.gather(*(self.capturer.capture_raw(3) for _ in range(6)))
        values = []
        for raw in frames:
            view, _, _, _ = decode_raw_screencap_view(raw)
            values.append(int(view[0, 0, 0]))
        self.assertEqual(values, list(range(1, 7)))

    async def test_batch_pid_refresh_is_shared_and_cannot_revive_released_node(self) -> None:
        for release_all in (False, True):
            with self.subTest(release_all=release_all):
                started, release = asyncio.Event(), asyncio.Event()

                async def resolve():
                    started.set()
                    await release.wait()
                    return {1: self.pid, 2: self.pid}

                batch = AsyncMock(side_effect=resolve)
                per_node = AsyncMock()
                capturer = HostShmFrameCapturer(per_node, pids_resolver=batch)
                try:
                    captures = asyncio.gather(capturer.capture_raw(1), capturer.capture_raw(2), return_exceptions=True)
                    await asyncio.wait_for(started.wait(), 1)
                    if release_all:
                        capturer.release_all()
                    else:
                        capturer.release_node(1)
                    release.set()
                    first, second = await asyncio.wait_for(captures, 2)
                    self.assertIsInstance(first, HostShmCaptureError)
                    self.assertNotIn(1, capturer._node_pids)
                    if release_all:
                        self.assertIsInstance(second, HostShmCaptureError)
                        self.assertFalse(capturer._node_pids)
                    else:
                        self.assertEqual(decode_raw_screencap_view(second)[1:3], (3, 2))
                    batch.assert_awaited_once()
                    per_node.assert_not_awaited()
                finally:
                    capturer.close()

    async def test_static_timeout_keeps_session_and_cooldown_skips_another_request(self) -> None:
        await self.capturer.capture_raw(2)
        self.writer.pause()
        session = self.capturer._sessions[self.pid]
        with patch.object(self.capturer, "_capture_session_pixels", wraps=self.capturer._capture_session_pixels) as wait:
            with self.assertRaisesRegex(HostShmTimeoutError, "timed out"):
                await self.capturer.capture_raw(2)
            self.assertIs(self.capturer._sessions[self.pid], session)
            self.assertFalse(session["view"].closed)
            self.assertIn(2, self.capturer._pid_cache_until)
            self.assertAlmostEqual(self.capturer._unavailable_until[self.pid] - time.monotonic(), 0.8, delta=0.15)
            with self.assertRaisesRegex(HostShmTimeoutError, "cooling down"):
                await self.capturer.capture_raw(2)
            wait.assert_called_once()

    async def test_failed_wait_disposes_session_and_is_not_a_static_timeout(self) -> None:
        await self.capturer.capture_raw(3)
        session = self.capturer._sessions[self.pid]
        with patch.object(self.capturer._api["kernel32"], "WaitForMultipleObjects", return_value=0xFFFFFFFF):
            with self.assertRaisesRegex(HostShmCaptureError, "waiting for the host SHM frame failed") as raised:
                await self.capturer.capture_raw(3)
        self.assertNotIsInstance(raised.exception, HostShmTimeoutError)
        self.assertNotIn(self.pid, self.capturer._sessions)
        self.assertTrue(session["view"].closed)

    async def test_invalid_writer_status_and_magic_fail_closed(self) -> None:
        for mutation in ({"writer_pid": self.pid + 1}, {"status": 2}, {"magic": 0}):
            with self.subTest(mutation=mutation):
                self.writer.mutate_next(**mutation)
                with self.assertRaises(HostShmCaptureError):
                    await self.capturer.capture_raw(4)
                self.capturer.close()
                self.capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=self.pid_value),
                                                     timeout_seconds=0.12)

    async def test_wait_runs_off_loop_and_core_capture_falls_back_to_adb(self) -> None:
        self.writer.pause()
        ticks = 0
        async def pulse() -> None:
            nonlocal ticks
            end = asyncio.get_running_loop().time() + 0.08
            while asyncio.get_running_loop().time() < end:
                ticks += 1
                await asyncio.sleep(0.005)

        result = await asyncio.gather(self.capturer.capture_raw(5), pulse(), return_exceptions=True)
        self.assertIsInstance(result[0], HostShmCaptureError)
        self.assertGreater(ticks, 5)

        from run_core_agent import CoreAgent
        agent = object.__new__(CoreAgent)
        agent._encode_lock = asyncio.Lock()
        agent._node_capture_locks = {}
        agent.host_shm_capturer = SimpleNamespace(
            capture_raw=AsyncMock(side_effect=CommandExecutionError("list2 unavailable")),
        )
        agent.raw_live_capturer = SimpleNamespace(capture_raw=AsyncMock(return_value=b"adb"))
        agent._raw_live_commands = None
        agent.commands = object()
        agent.logger = Mock()
        agent._active_host_shm_capturer = Mock(return_value=agent.host_shm_capturer)
        captured = await agent._try_capture_raw(5, 0.2, lambda data: data.decode())
        self.assertEqual(captured, ("adb", "raw"))

    async def test_probe_rejects_invalid_header_and_capacity_before_mapping(self) -> None:
        for mutation in ({"magic": 0}, {"version": HOST_SHM_VERSION + 1}, {"writer_pid": self.pid + 1},
                         {"capacity_bytes": 256 * 1024 * 1024 + 1}):
            with self.subTest(mutation=mutation):
                base = [HOST_SHM_MAGIC, HOST_SHM_VERSION, 64, self.writer.capacity, self.pid,
                        0, 0, self.writer.width, self.writer.height, self.writer.width * 4,
                        self.writer.pixel_format, 0, 0, 0, 0]
                offsets = {"magic": 0, "version": 1, "writer_pid": 4, "capacity_bytes": 3}
                for name, value in mutation.items():
                    base[offsets[name]] = value
                self.writer.view[:64] = HOST_SHM_HEADER.pack(*base)
                with self.assertRaises(HostShmCaptureError):
                    await self.capturer.capture_raw(4)
                self.capturer.close()
                self.capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=self.pid),
                                                     timeout_seconds=0.12)
                base[0:5] = [HOST_SHM_MAGIC, HOST_SHM_VERSION, 64, self.writer.capacity, self.pid]
                self.writer.view[:64] = HOST_SHM_HEADER.pack(*base)

    async def test_other_pid_capture_completes_while_one_pid_waits_for_writer(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
        slow_writer = None
        capturer = HostShmFrameCapturer(
            lambda node: asyncio.sleep(0, result=child.pid if node == 10 else self.pid),
            timeout_seconds=0.4,
        )
        try:
            slow_writer = NamedShmWriter(child.pid, pixel_format=HOST_SHM_FMT_RGBA8888)
            slow_writer.pause()
            slow_task = asyncio.create_task(capturer.capture_raw(10))
            request_set = await asyncio.to_thread(slow_writer.kernel32.WaitForSingleObject, slow_writer.request, 1000)
            self.assertEqual(request_set, 0)

            started = time.perf_counter()
            raw = await capturer.capture_raw(11)
            elapsed = time.perf_counter() - started
            self.assertEqual(decode_raw_screencap_view(raw)[1:3], (3, 2))
            self.assertLess(elapsed, 0.2)
            with self.assertRaises(HostShmCaptureError):
                await slow_task
        finally:
            capturer.close()
            if slow_writer is not None:
                slow_writer.close()
            child.terminate()
            child.wait(timeout=5)

    async def test_target_process_exit_aborts_wait_immediately(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
        writer = None
        capturer = HostShmFrameCapturer(
            lambda _node: asyncio.sleep(0, result=child.pid),
            timeout_seconds=2.0,
        )
        try:
            writer = NamedShmWriter(child.pid, pixel_format=HOST_SHM_FMT_RGBA8888)
            writer.pause()
            capture = asyncio.create_task(capturer.capture_raw(12))
            request_set = await asyncio.to_thread(writer.kernel32.WaitForSingleObject, writer.request, 1000)
            self.assertEqual(request_set, 0)
            session = capturer._sessions[child.pid]

            started = time.perf_counter()
            child.terminate()
            with self.assertRaisesRegex(HostShmCaptureError, "target VBox process exited"):
                await asyncio.wait_for(capture, timeout=0.5)
            elapsed = time.perf_counter() - started
            child.wait(timeout=5)

            self.assertLess(elapsed, 0.5)
            self.assertEqual(capturer._sessions, {})
            self.assertTrue(session["view"].closed)
        finally:
            capturer.close()
            if writer is not None:
                writer.close()
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)

    async def test_close_returns_without_waiting_for_one_pid_capture(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
        writer = None
        capturer = HostShmFrameCapturer(lambda _node: asyncio.sleep(0, result=child.pid), timeout_seconds=0.12)
        try:
            writer = NamedShmWriter(child.pid, pixel_format=HOST_SHM_FMT_RGBA8888)
            writer.pause()
            capture = asyncio.create_task(capturer.capture_raw(10))
            self.assertEqual(await asyncio.to_thread(writer.kernel32.WaitForSingleObject, writer.request, 1000), 0)
            started = time.perf_counter()
            capturer.close()
            self.assertLess(time.perf_counter() - started, 0.05)
            with self.assertRaises(HostShmCaptureError):
                await capture
            self.assertEqual(capturer._sessions, {})
        finally:
            capturer.close()
            if writer is not None:
                writer.close()
            child.terminate()
            child.wait(timeout=5)

    async def test_pid_change_reconnects_and_close_releases_sessions(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
        second_writer = None
        try:
            second_writer = NamedShmWriter(child.pid, pixel_format=HOST_SHM_FMT_BGRA8888)
            await self.capturer.capture_raw(6)
            old_session = self.capturer._sessions[self.pid]
            self.pid_value = child.pid
            self.capturer._pid_cache_until.pop(6, None)
            await self.capturer.capture_raw(6)
            self.assertNotIn(self.pid, self.capturer._sessions)
            self.assertIn(child.pid, self.capturer._sessions)
            self.assertTrue(old_session["view"].closed)
            self.capturer.close()
            self.assertEqual(self.capturer._sessions, {})
        finally:
            if second_writer is not None:
                second_writer.close()
            child.terminate()
            child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
