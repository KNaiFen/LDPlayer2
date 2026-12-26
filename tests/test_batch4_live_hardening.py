from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from backend import api
from ldplayer2_core.h264_fmp4 import LDMP_DELTA, LDMP_KEYFRAME, Fmp4Muxer, pack_ldmp_packet, parse_ldmp_packet
from ldplayer2_core.live_capture import AdbH264StreamCapturer, AdbRawCaptureError, HostShmCaptureError
from run_core_agent import CoreAgent
from tests.test_live_streaming import DELTA_AU, IDR_AU, PPS, SPS_480, backend_fixture, decode_time, live_fragments, raw_frame
from tests.test_core_agent_test_mode import test_config as agent_config


def sample_duration(packet: bytes) -> int:
    payload = parse_ldmp_packet(packet).payload.tobytes()
    return struct.unpack_from(">I", payload, payload.index(b"trun") + 16)[0]


def fmp4_decode_time(packet: bytes) -> int:
    return decode_time(parse_ldmp_packet(packet))


class Batch4MuxerTests(unittest.TestCase):
    def test_monotonic_clock_emits_mse_contiguous_tfdt_and_clamped_adaptive_duration(self):
        for fps in (6, 12, 30, 60):
            with self.subTest(fps=fps):
                now = [10.0]
                muxer = Fmp4Muxer(clock=lambda: now[0])
                muxer.update_init(SPS_480, PPS)
                packets = [pack_ldmp_packet(LDMP_KEYFRAME, muxer.init_gen, 1, muxer.mux_access_unit(IDR_AU))]
                for _ in range(4):
                    now[0] += 1 / fps
                    packets.append(pack_ldmp_packet(
                        LDMP_DELTA, muxer.init_gen, muxer.sequence_number + 1, muxer.mux_access_unit(DELTA_AU),
                    ))
                self.assertEqual(sample_duration(packets[0]), 3750)
                times = [fmp4_decode_time(packet) for packet in packets]
                durations = [sample_duration(packet) for packet in packets]
                self.assertEqual(times[0], 0)
                self.assertTrue(all(a < b for a, b in zip(times, times[1:])))
                # Every fragment must start exactly where the previous fragment ended (zero MSE gap/overlap).
                for idx in range(1, len(packets)):
                    self.assertEqual(times[idx], times[idx - 1] + durations[idx - 1])
                expected_step = round(90_000 / fps)
                self.assertTrue(all(abs(dur - expected_step) <= 1 for dur in durations[1:]))
                self.assertTrue(all(1500 <= dur <= 15_000 for dur in durations[1:]))
                # Burst / short jitter clamps duration to 1500 ticks without creating overlap.
                now[0] += 0.010
                jitter = pack_ldmp_packet(
                    LDMP_DELTA, muxer.init_gen, muxer.sequence_number + 1, muxer.mux_access_unit(DELTA_AU),
                )
                self.assertEqual(fmp4_decode_time(jitter), times[-1] + durations[-1])
                self.assertEqual(sample_duration(jitter), 1500)
                # Long static pause / segment reopen stays contiguous and caps duration to 15000 ticks (6 FPS).
                now[0] += 2.5
                after_pause = pack_ldmp_packet(
                    LDMP_KEYFRAME, muxer.init_gen, muxer.sequence_number + 1, muxer.mux_access_unit(IDR_AU),
                )
                self.assertEqual(fmp4_decode_time(after_pause), fmp4_decode_time(jitter) + 1500)
                self.assertEqual(sample_duration(after_pause), 15_000)

    def test_explicit_pts_ticks_stays_contiguous_with_clamped_duration(self):
        muxer = Fmp4Muxer()
        muxer.update_init(SPS_480, PPS)
        first = pack_ldmp_packet(LDMP_KEYFRAME, 1, 1, muxer.mux_access_unit(IDR_AU, pts_ticks=12_000))
        second = pack_ldmp_packet(LDMP_DELTA, 1, 2, muxer.mux_access_unit(DELTA_AU, pts_ticks=13_000))
        third = pack_ldmp_packet(LDMP_DELTA, 1, 3, muxer.mux_access_unit(DELTA_AU, pts_ticks=1_000))
        fourth = pack_ldmp_packet(LDMP_DELTA, 1, 4, muxer.mux_access_unit(DELTA_AU, pts_ticks=19_000))
        self.assertEqual((fmp4_decode_time(first), sample_duration(first)), (12_000, 3_750))
        self.assertEqual((fmp4_decode_time(second), sample_duration(second)), (15_750, 1_500))
        self.assertEqual((fmp4_decode_time(third), sample_duration(third)), (17_250, 1_500))
        self.assertEqual((fmp4_decode_time(fourth), sample_duration(fourth)), (18_750, 6_000))


class Batch4CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_display_probe_requests_adb_server_retry_with_six_second_budget(self):
        capture = AdbH264StreamCapturer()
        reader = asyncio.StreamReader()
        reader.feed_data(b"Override size: 960x540\r\n")
        reader.feed_eof()
        writer = SimpleNamespace(close=Mock())
        with (
            patch("ldplayer2_core.live_capture.asyncio.timeout", wraps=asyncio.timeout) as timeout,
            patch.object(capture, "_open_device_service", new=AsyncMock(return_value=(reader, writer))) as open_service,
        ):
            self.assertEqual(await capture.probe_display_size(4), (960, 540))
        timeout.assert_called_once_with(6.0)
        open_service.assert_awaited_once_with(4, "exec:wm size", retry_on_refused=True)

    async def test_h264_unknown_display_size_switches_to_jpeg_without_guessing(self):
        capturer = SimpleNamespace(
            probe_display_size=AsyncMock(return_value=None), stream_segment=Mock(),
        )
        agent = CoreAgent(agent_config(), h264_live_capturer=capturer)
        with self.assertLogs(agent.logger, "WARNING"):
            fallback = await agent._send_live_h264_frames(AsyncMock(), capturer, 4, 480, {}, asyncio.Event())
        self.assertFalse(fallback)
        capturer.stream_segment.assert_not_called()

    async def test_annex_b_default_idle_flush_keeps_idr_after_130ms_fragment_gap(self):
        capture = AdbH264StreamCapturer()
        reader = asyncio.StreamReader()
        writer = SimpleNamespace(close=Mock())
        reader.feed_data(b"\0\0\0\1" + SPS_480 + b"\0\0\1" + PPS + b"\0\0\1" + IDR_AU.nals[-1] + b"\x33" * 300_000)

        async def producer():
            await asyncio.sleep(0.13)
            reader.feed_data(b"\0\0\1" + b"\x41\x80\x21")
            reader.feed_eof()

        with patch.object(capture, "_open_device_service", new=AsyncMock(return_value=(reader, writer))):
            producing = asyncio.create_task(producer())
            async with aclosing(capture.stream_segment(1, 480, 270, 800_000)) as stream:
                units = [unit async for unit in stream]
            await producing
        self.assertEqual(units[0].nals[-1], IDR_AU.nals[-1] + b"\x33" * 300_000)
        self.assertTrue(units[0].is_keyframe)

    async def test_raw_failure_retries_after_cooldown_and_png_send_is_throttled(self):
        now = [100.0]
        raw = SimpleNamespace(capture_raw=AsyncMock(side_effect=[AdbRawCaptureError("raw failed"), raw_frame(1)]))
        host = SimpleNamespace(timeout_seconds=0.01, capture_live_frame=AsyncMock(side_effect=HostShmCaptureError("no shm")))
        agent = CoreAgent(agent_config(), raw_live_capturer=raw)
        agent._active_host_shm_capturer = Mock(return_value=host)
        fallback = AsyncMock(side_effect=lambda *_args, **_kwargs: advance_clock(now))
        agent._capture_live_fallback = fallback
        emitted = asyncio.Queue()

        async def send(message):
            emitted.put_nowait(message)
            if isinstance(message, bytes) and raw.capture_raw.await_count >= 2:
                await asyncio.sleep(0)

        def advance_clock(_clock):
            now[0] += 5.01
            import numpy as np
            return np.zeros((4, 8, 3), dtype=np.uint8)

        with patch("run_core_agent.perf_counter", side_effect=lambda: now[0]):
            task = asyncio.create_task(agent._send_live_frames(send, 1, 8, 70, "core", 8.0, {}))
            try:
                await asyncio.wait_for(emitted.get(), 1)  # raw failure and fallback meta or image
                while raw.capture_raw.await_count < 2:
                    await asyncio.sleep(0.02)
                self.assertEqual(raw.capture_raw.await_count, 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertGreaterEqual(fallback.await_count, 1)

    async def test_fallback_png_is_limited_to_two_fps_even_when_host_shm_exists(self):
        host = SimpleNamespace(
            timeout_seconds=0.01, capture_live_frame=AsyncMock(side_effect=HostShmCaptureError("no shm")),
        )
        agent = CoreAgent(agent_config())
        agent.raw_live_capturer = None
        agent._active_host_shm_capturer = Mock(return_value=host)
        captures = 0
        sent_at = []

        async def fallback(*_args, **_kwargs):
            nonlocal captures
            captures += 1
            import numpy as np
            return np.full((4, 8, 3), captures, dtype=np.uint8)

        async def send(message):
            if isinstance(message, bytes):
                sent_at.append(time.monotonic())

        agent._capture_live_fallback = fallback
        task = asyncio.create_task(agent._send_live_frames(send, 1, 8, 70, "core", 8.0, {}))
        try:
            await asyncio.sleep(0.05)
            if task.done():
                task.result()
            await asyncio.sleep(1.15)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertGreaterEqual(host.capture_live_frame.await_count, 1)
        self.assertGreaterEqual(captures, 2)
        self.assertLessEqual(len(sent_at), 3)


class Batch4CoreQueueTests(unittest.IsolatedAsyncioTestCase):
    def test_viewer_generation_drops_queued_old_inputs_and_keeps_new_generation(self):
        queue = asyncio.Queue(maxsize=2)
        queue.put_nowait({"viewer_gen": 4, "id": 1})
        queue.put_nowait({"viewer_gen": 5, "id": 2})
        current = CoreAgent._advance_live_viewer_generation(queue, 0, 5)
        self.assertEqual(current, 5)
        self.assertEqual(queue.get_nowait(), {"viewer_gen": 5, "id": 2})

    async def test_h264_start_waits_only_for_old_h264_cleanup(self):
        agent = CoreAgent(agent_config())
        cleanup_release = asyncio.Event()
        old_started = asyncio.Event()
        new_started = asyncio.Event()

        async def old_stream():
            old_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await cleanup_release.wait()
                raise

        async def new_stream(*_args, **_kwargs):
            new_started.set()

        old_task = asyncio.create_task(old_stream())
        await old_started.wait()
        agent._live_stream_task = old_task
        agent._live_stream_session_id = "old"
        agent._live_stream_node_id = 3
        agent._live_stream_codec = "h264"
        agent._run_live_stream = new_stream
        with patch("run_core_agent.LIVE_STREAM_STOP_TIMEOUT_SECONDS", 0.01):
            starting = asyncio.create_task(agent._start_live_stream({
                "session_id": "new", "node_id": 3, "max_edge": 480, "quality": 65,
                "compression_mode": "core", "max_fps": 8.0, "codec": "h264",
            }))
            await asyncio.sleep(0.04)
            self.assertFalse(new_started.is_set())
            cleanup_release.set()
            await asyncio.wait_for(starting, 1)
            await asyncio.wait_for(new_started.wait(), 1)
        await agent._stop_live_stream("new")


class Batch4BackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_rechecks_node_running_state_after_waiting_for_session_lock(self):
        with backend_fixture() as (core, node, _):
            async with api.live_session_lock:
                starting = asyncio.create_task(api.start_live_preview(api.LivePreviewRequest(
                    core_id=core.id, node_id=node.node_id,
                )))
                await asyncio.sleep(0)
                node.status = False
            with self.assertRaises(api.HTTPException) as failure:
                await starting
            self.assertEqual(failure.exception.status_code, 409)

    async def test_viewers_get_independent_eight_second_keyframe_windows(self):
        with backend_fixture(capabilities={"live_stream": "ws", "live_stream_codecs": ["h264"]}) as (core, node, _):
            status = await api.start_live_preview(api.LivePreviewRequest(
                core_id=core.id, node_id=node.node_id, preferred_codec="h264",
            ))
            session = api.live_session
            session["fmp4_init"] = live_fragments()[0]
            session["fmp4_init_gen"] = 1
            session["fmp4_init_at"] = time.monotonic() - 1
            session["fmp4_keyframe_requested_at"] = time.monotonic() - 1
            viewer = AsyncMock()
            session["viewer_ws"] = viewer
            session["viewer_ws_gen"] = 1
            with patch.object(api, "LIVE_KEYFRAME_WAIT_SECONDS", 0.2):
                task = asyncio.create_task(api._send_live_viewer(viewer, session, "viewer-token"))
                await asyncio.sleep(0.1)
                self.assertFalse(task.done())
                await asyncio.wait_for(task, 0.2)
            await api._stop_live_session(status["session_id"], "closed")

    async def test_status_telemetry_is_throttled_but_structure_changes_send_immediately(self):
        with backend_fixture(capabilities={"live_stream": "ws", "live_stream_codecs": ["h264"]}) as (core, node, _):
            status = await api.start_live_preview(api.LivePreviewRequest(
                core_id=core.id, node_id=node.node_id, preferred_codec="h264",
            ))
            session = api.live_session
            viewer = AsyncMock()
            session["viewer_ws"] = viewer
            session["viewer_ws_gen"] = 1
            task = asyncio.create_task(api._send_live_viewer(viewer, session, "viewer-token"))
            try:
                while viewer.send_json.await_count < 1:
                    await asyncio.sleep(0)
                session["frame_version"] = 1
                session["frame_event"].set()
                await asyncio.sleep(0.05)
                self.assertEqual(viewer.send_json.await_count, 1)
                session["capture_mode"] = "h264"
                session["frame_event"].set()
                while viewer.send_json.await_count < 2:
                    await asyncio.sleep(0)
                self.assertEqual(viewer.send_json.await_args.args[0]["payload"]["capture_mode"], "h264")
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await api._stop_live_session(status["session_id"], "closed")

