from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import struct
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import cv2
from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
from starlette.websockets import WebSocketDisconnect
import websockets

from backend import api
from ldplayer2_core.live_capture import (
    AdbRawCaptureError,
    AdbRawScreencapCapturer,
    decode_raw_screencap_view,
)
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from run_core_agent import CoreAgent
from tests.helpers import preview_jpeg, preview_png
from tests.test_core_agent_test_mode import test_config as agent_config


def raw_frame(level=0, *, pixel_format=1, long_header=False):
    channels = 3 if pixel_format == 3 else 4
    return struct.pack("<III", 8, 4, pixel_format) + bytes(4 * long_header) + bytes([level]) * (32 * channels)


class AdbScreencapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.devices = b"emulator-5556\toffline\nemulator-5558\tdevice\n127.0.0.1:5557\tdevice\n"
        self.connectable_serials: set[str] = set()
        self.devices_delay = 0
        self.services = []
        self.done = asyncio.Event()
        self.tasks = set()
        self.raw = raw_frame()
        self.send_frame = self._send_fragmented
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.assertNotEqual(self.port, 5037)
        self.capture = AdbRawScreencapCapturer(port=self.port)

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _send_fragmented(self, reader, writer):
        for chunk in (b"O", b"KAY", self.raw[:3], self.raw[3:16], self.raw[16:]):
            writer.write(chunk)
            await writer.drain()
            await asyncio.sleep(0)

    async def _handle(self, reader, writer):
        self.tasks.add(asyncio.current_task())
        name = None

        async def service():
            name = (await reader.readexactly(int(await reader.readexactly(4), 16))).decode("ascii")
            self.services.append(name)
            return name

        try:
            name = await service()
            if name == "host:devices":
                await asyncio.sleep(self.devices_delay)
                writer.write(b"OKAY" + f"{len(self.devices):04x}".encode("ascii") + self.devices)
                await writer.drain()
            elif name.startswith("host:connect:"):
                target = name.removeprefix("host:connect:")
                if target in self.connectable_serials:
                    line = f"{target}\tdevice\n".encode("utf-8")
                    if line not in self.devices:
                        self.devices += line
                    reply = f"connected to {target}".encode("utf-8")
                else:
                    reply = f"cannot connect to {target}: refused".encode("utf-8")
                writer.write(b"OKAY" + f"{len(reply):04x}".encode("ascii") + reply)
                await writer.drain()
            else:
                writer.write(b"OKAY")
                await writer.drain()
                if await service() == "exec:/system/bin/screencap":
                    await self.send_frame(reader, writer)
        except (OSError, EOFError):
            pass
        finally:
            writer.close()
            if name != "host:devices" and not (name or "").startswith("host:connect:"):
                self.done.set()
            with suppress(OSError):
                await writer.wait_closed()

    async def test_fragmented_frames_use_exact_online_serial_and_cache(self):
        for pixel_format, long_header in ((1, False), (2, True), (3, False), (3, True)):
            with self.subTest(pixel_format=pixel_format, long_header=long_header):
                self.raw = raw_frame(51, pixel_format=pixel_format, long_header=long_header)
                data = await self.capture.capture_raw(1)
                view, width, height, fmt = decode_raw_screencap_view(data)
                self.assertEqual((width, height, fmt), (8, 4, pixel_format))
                self.assertEqual(int(view[0, 0, 0]), 51)
                self.assertFalse(view.flags.owndata)
                self.assertFalse(view.flags.writeable)
        self.assertEqual(self.services.count("host:devices"), 1)
        self.assertEqual(self.services[1::2], ["host:transport:127.0.0.1:5557"] * 4)
        with self.assertRaisesRegex(AdbRawCaptureError, "target emulator adb serial not found"):
            await self.capture.capture_raw(0)
        self.assertEqual(self.services[-2:], ["host:devices", "host:connect:127.0.0.1:5555"])
        self.raw = raw_frame()[:-1]
        with self.assertRaisesRegex(ValueError, "length"):
            decode_raw_screencap_view(await self.capture.capture_raw(1))
        for invalid in (b"123", struct.pack("<IIII", 4097, 1, 1, 0), struct.pack("<IIII", 1, 1, 9, 0)):
            with self.assertRaises(ValueError):
                decode_raw_screencap_view(invalid)

    async def test_fail_status_invalidates_cached_serial(self):
        async def fail(_reader, writer):
            writer.write(b"FAIL0004gone")
            await writer.drain()

        await self.capture.capture_raw(1)
        self.send_frame = fail
        with self.assertRaisesRegex(AdbRawCaptureError, "gone"):
            await self.capture.capture_raw(1)
        self.devices += b"emulator-5556\tdevice\n"
        self.send_frame = self._send_fragmented
        await self.capture.capture_raw(1)
        self.assertEqual(self.services[-3:], ["host:devices", "host:transport:emulator-5556", "exec:/system/bin/screencap"])

    async def test_frame_byte_limit_closes_connection(self):
        async def oversized(_reader, writer):
            writer.write(b"OKAY")
            block = b"\0" * 65536
            for _ in range(513):
                writer.write(block)
                await writer.drain()

        self.send_frame = oversized
        with self.assertRaisesRegex(AdbRawCaptureError, "byte limit"):
            await self.capture.capture_raw(1)
        await asyncio.wait_for(self.done.wait(), 1)

    async def test_device_lookup_and_slow_frame_share_four_second_deadline(self):
        async def drip(reader, writer):
            writer.write(b"OKAY")
            while not reader.at_eof():
                writer.write(b"\0")
                await writer.drain()
                await asyncio.sleep(0.2)

        self.devices_delay = 2.0
        self.send_frame = drip
        started = time.monotonic()
        with self.assertRaisesRegex(AdbRawCaptureError, "timed out"):
            await self.capture.capture_raw(1)
        self.assertLess(time.monotonic() - started, 5.0)
        await asyncio.wait_for(self.done.wait(), 1)

    async def test_cancel_closes_socket(self):
        started = asyncio.Event()

        async def stall(reader, writer):
            writer.write(b"OKAY")
            await writer.drain()
            started.set()
            self.assertEqual(await reader.read(), b"")

        self.send_frame = stall
        task = asyncio.create_task(self.capture.capture_raw(1))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.done.wait(), 1)

    async def test_high_node_index_connects_network_serial_and_rejects_other_serials(self):
        self.connectable_serials.add("127.0.0.1:5653")
        data = await self.capture.capture_raw(49)
        _, width, height, _ = decode_raw_screencap_view(data)
        self.assertEqual((width, height), (8, 4))
        self.assertEqual(
            self.services,
            ["host:devices", "host:connect:127.0.0.1:5653", "host:devices", "host:transport:127.0.0.1:5653", "exec:/system/bin/screencap"],
        )
        await self.capture.capture_raw(49)
        self.assertEqual(self.services[-2:], ["host:transport:127.0.0.1:5653", "exec:/system/bin/screencap"])
        with self.assertRaisesRegex(AdbRawCaptureError, "target emulator adb serial not found"):
            await self.capture.capture_raw(50)

    async def test_connection_refused_starts_adb_server_and_retries(self):
        capturer = AdbRawScreencapCapturer(port=self.port, adb_executable="C:/fake/adb.exe")
        capturer._serial_cache[1] = "stale-serial"
        real_open = asyncio.open_connection
        refused_once = False

        async def flaky_open(host, port):
            nonlocal refused_once
            if not refused_once:
                refused_once = True
                raise ConnectionRefusedError("adb server not running")
            return await real_open(host, port)

        fake_proc = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0), kill=lambda: None)
        spawn = AsyncMock(return_value=fake_proc)
        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=flaky_open),
            patch("ldplayer2_core.live_capture.asyncio.create_subprocess_exec", spawn),
        ):
            data = await capturer.capture_raw(1)
            self.assertEqual(decode_raw_screencap_view(data)[1:3], (8, 4))
        spawn.assert_awaited_once()
        self.assertEqual(spawn.await_args.args, ("C:/fake/adb.exe", "start-server"))
        self.assertEqual(spawn.await_args.kwargs["stdin"], asyncio.subprocess.DEVNULL)
        self.assertEqual(spawn.await_args.kwargs["stdout"], asyncio.subprocess.DEVNULL)
        self.assertEqual(spawn.await_args.kwargs["stderr"], asyncio.subprocess.DEVNULL)

        # Within the 10s throttle window, a repeated ConnectionRefusedError fails without respawning adb.
        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=ConnectionRefusedError("still down")),
            patch("ldplayer2_core.live_capture.asyncio.create_subprocess_exec", spawn),
        ):
            with self.assertRaisesRegex(AdbRawCaptureError, "still down"):
                await capturer.capture_raw(1)
        self.assertEqual(spawn.await_count, 1)


class CoreLiveStreamingTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def payload(session_id="session"):
        return dict(session_id=session_id, node_id=1, max_edge=480, quality=65, compression_mode="core", max_fps=8.0)

    async def test_static_skips_full_conversion_then_motion_resumes_and_disconnect_cancels_capture(self):
        level = 20
        moved = False
        blocked = asyncio.Event()
        cancelled = asyncio.Event()
        delivered = asyncio.Future()

        async def capture(_node):
            if moved:
                blocked.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return raw_frame(level)

        async def backend(websocket):
            nonlocal level, moved
            try:
                self.assertEqual(json.loads(await websocket.recv()), {
                    "type": "live.hello", "core_id": "default", "token": "token", "session_id": "session",
                })
                self.assertEqual(websocket.request.path, "/cores/default/nodes/1/live-stream")
                await websocket.send('{"type":"live.hello.ok"}')
                meta = json.loads(await websocket.recv())
                self.assertEqual(meta, {"type": "live.meta", "capture_mode": "raw"})
                first = await websocket.recv()
                heartbeat = json.loads(await websocket.recv())
                self.assertEqual(heartbeat, {
                    "type": "live.heartbeat", "capture_mode": "raw", "width": 8, "height": 4, "skipped_static": True,
                })
                level = 220
                second = await websocket.recv()
                self.assertIsInstance(first, bytes)
                self.assertIsInstance(second, bytes)
                self.assertNotEqual(first, second)
                moved = True
                await asyncio.wait_for(blocked.wait(), 1)
                await websocket.close()
                delivered.set_result(None)
            except Exception as error:
                delivered.set_exception(error)

        async with websockets.serve(backend, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            config = replace(agent_config(), backend_ws_url=f"ws://127.0.0.1:{port}/core/ws")
            agent = CoreAgent(config, raw_live_capturer=SimpleNamespace(capture_raw=capture))
            import run_core_agent
            with (
                patch("run_core_agent.raw_view_to_bgr", wraps=run_core_agent.raw_view_to_bgr) as convert,
                patch("run_core_agent.encode_bgr_frame", wraps=run_core_agent.encode_bgr_frame) as encode,
            ):
                await agent._start_live_stream(self.payload())
                stream = agent._live_stream_task
                await agent._stop_live_stream("previous")
                self.assertIs(agent._live_stream_task, stream)
                await asyncio.wait_for(delivered, 5)
                await asyncio.wait_for(cancelled.wait(), 1)
                await asyncio.wait_for(stream, 1)
                self.assertEqual(convert.call_count, 2)
                self.assertEqual(encode.call_count, 2)
                self.assertIsNone(agent._live_stream_task)

    async def test_test_mode_and_fake_commands_never_connect_to_adb(self):
        forbidden = AsyncMock(side_effect=AssertionError("real ADB is forbidden"))

        async def control():
            yield json.dumps({"type": "live.start", "payload": self.payload()})

        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", forbidden),
            patch("run_core_agent.LDPlayerCommandAPI", return_value=AsyncMock(spec=LDPlayerCommandAPI)),
        ):
            test_agent = CoreAgent(agent_config(), test_mode=True)
            fake_agent = CoreAgent(agent_config())
            self.assertIsNone(test_agent.raw_live_capturer)
            self.assertIsNone(fake_agent.raw_live_capturer)
            self.assertNotIn("live_stream", test_agent._capabilities())
            self.assertEqual(fake_agent._capabilities()["live_stream"], "ws")
            await test_agent._websocket_reader(control(), None)
            self.assertIsNone(test_agent._live_stream_task)
            send = asyncio.Event()
            stream = SimpleNamespace(send=AsyncMock(side_effect=lambda item: send.set() if isinstance(item, bytes) else None))
            with patch.object(fake_agent, "_capture_live_fallback", return_value=np.zeros((8, 4, 3), dtype=np.uint8)):
                running = asyncio.create_task(fake_agent._send_live_frames(stream, 1, 480, 65, "core", 8.0))
                await asyncio.wait_for(send.wait(), 1)
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running
            self.assertEqual(json.loads(stream.send.await_args_list[0].args[0]), {"type": "live.meta", "capture_mode": "fallback_png"})
            self.assertTrue(stream.send.await_args_list[1].args[0].startswith(b"\xff\xd8"))
            forbidden.assert_not_called()

    async def test_failed_raw_capture_falls_back_and_cancel_cleans_independent_pngs(self):
        moving = asyncio.Event()
        release = asyncio.Event()
        raw_capture = AsyncMock(side_effect=AdbRawCaptureError("no raw support"))
        socket = SimpleNamespace(send=AsyncMock())
        with tempfile.TemporaryDirectory() as root:
            shared, temp = Path(root) / "Temp_Screenshots", Path(root) / "Temp"
            shared.mkdir()
            temp.mkdir()
            config = agent_config()
            paths = replace(config.paths, temp_screenshots=str(shared), temp_folder=str(temp))
            agent = CoreAgent(replace(config, paths=paths), raw_live_capturer=SimpleNamespace(capture_raw=raw_capture))
            keep = temp / "default_1_live.png"
            keep.write_bytes(b"old protocol")

            async def screencap(node_id, name):
                self.assertEqual((node_id, name), (1, "default_1_livestream_abc123"))
                (shared / (name + ".png")).write_bytes(preview_png(50))

            async def move(name):
                moving.set()
                await release.wait()
                (temp / (name + ".png")).write_bytes((shared / (name + ".png")).read_bytes())
                return True

            agent.commands = SimpleNamespace(paths=paths, screencap_to_shared_pictures=screencap, move_shared_screenshot_to_temp=move)
            task = asyncio.create_task(agent._send_live_frames(socket, 1, 480, 65, "core", 8.0, session_id="abc-123456"))
            await asyncio.wait_for(moving.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertEqual(raw_capture.await_count, 1)
            self.assertEqual(socket.send.await_args_list, [])
            self.assertEqual(list(shared.iterdir()), [])
            self.assertEqual(list(temp.iterdir()), [keep])

            # Non-canceled silent fallback delivers live.meta(fallback_png) + JPEG without live.error.
            frame_sent = asyncio.Event()
            socket = SimpleNamespace(send=AsyncMock(side_effect=lambda item: frame_sent.set() if isinstance(item, bytes) else None))
            raw_capture.reset_mock()
            release.set()
            task = asyncio.create_task(agent._send_live_frames(socket, 1, 480, 65, "core", 8.0, session_id="abc-123456"))
            await asyncio.wait_for(frame_sent.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertEqual(raw_capture.await_count, 1)
            self.assertEqual(json.loads(socket.send.await_args_list[0].args[0]), {"type": "live.meta", "capture_mode": "fallback_png"})
            self.assertTrue(socket.send.await_args_list[1].args[0].startswith(b"\xff\xd8"))

    async def test_live_pipeline_disables_ws_compression_resizes_before_bgr_and_emits_stats(self):
        import run_core_agent

        big_raw = struct.pack("<III", 160, 80, 1) + bytes([120]) * (160 * 80 * 4)
        stats_received = asyncio.Event()
        received_stats = []

        async def capture(_node):
            return big_raw

        async def record_send(payload):
            if isinstance(payload, str):
                parsed = json.loads(payload)
                if parsed.get("type") == "live.stats":
                    received_stats.append(parsed)
                    stats_received.set()

        socket = SimpleNamespace(send=AsyncMock(side_effect=record_send))
        agent = CoreAgent(agent_config(), raw_live_capturer=SimpleNamespace(capture_raw=capture))
        seen_shapes = []
        real_convert = run_core_agent.raw_view_to_bgr

        def spy_convert(view, pixel_format):
            seen_shapes.append(view.shape)
            return real_convert(view, pixel_format)

        with (
            patch.object(run_core_agent, "LIVE_STATS_INTERVAL_SECONDS", 0.0),
            patch("run_core_agent.raw_view_to_bgr", side_effect=spy_convert),
        ):
            task = asyncio.create_task(agent._send_live_frames(socket, 1, 80, 65, "core", 8.0, session_id="stat01"))
            await asyncio.wait_for(stats_received.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertEqual(seen_shapes[0], (40, 80, 4))
        self.assertEqual(received_stats[0]["captured"], 1)
        self.assertEqual(received_stats[0]["sent"], 1)
        self.assertEqual(received_stats[0]["skipped_static"], 0)
        self.assertGreaterEqual(received_stats[0]["capture_ms"], 0.0)
        self.assertGreater(received_stats[0]["avg_kb"], 0.0)

        # Verify live data websocket disables permessage-deflate compression.
        seen_kwargs = {}

        class DummyConnect:
            async def __aenter__(self):
                raise run_core_agent.ConnectionClosedOK(None, None)

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def fake_connect(*_args, **kwargs):
            seen_kwargs.update(kwargs)
            return DummyConnect()

        with patch("run_core_agent.websockets.connect", side_effect=fake_connect):
            await agent._run_live_stream("s1", 1, 960, 78, "core", 8.0)
        self.assertIs(seen_kwargs.get("compression"), None)


@contextmanager
def backend_fixture(mode="core", *, capabilities=None):
    core = api.config.cores[0]
    node = next(node for node in api.task_center.nodes.values() if node.core_id == core.id)
    config = replace(api.config, console=replace(api.config.console, preview_compression_mode=mode))
    control = AsyncMock()
    connection = api.CoreConnection(core.id, control, capabilities={"live_stream": "ws"} if capabilities is None else capabilities)
    with (
        patch.object(node, "status", True),
        patch.object(api, "config", config),
        patch.object(api.core_registry, "connections", {core.id: connection}),
        patch.object(api, "active_auth_tokens", {"viewer-token"}),
        patch.object(api, "live_session", None),
        patch.object(api, "live_preview_task", None),
        patch.object(api, "live_lease_task", None),
        patch.object(api, "ended_live_sessions", {}),
    ):
        yield core, node, connection


class BackendLiveEndpointTests(unittest.TestCase):
    headers = {"Authorization": "Bearer viewer-token"}

    @staticmethod
    def client():
        app = FastAPI()
        app.include_router(api.router)
        return TestClient(app)

    def test_jpeg_and_png_push_are_in_memory_and_expose_legacy_http_frame(self):
        for mode in ("core", "backend"):
            with (
                self.subTest(mode=mode),
                backend_fixture(mode) as (core, node, control),
                self.client() as client,
                patch.object(api.core_registry, "_normalize_preview_jpeg", wraps=api.core_registry._normalize_preview_jpeg) as normalize,
            ):
                body = {"core_id": core.id, "node_id": node.node_id, "max_edge": 96, "quality": 39}
                for override in ({"quality": 101}, {"max_edge": 0}, {"max_edge": 4097}, {"quality": 2.5}):
                    self.assertEqual(client.post("/viewer/live", json={**body, **override}, headers=self.headers).status_code, 422)
                response = client.post("/viewer/live", json=body, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text)
                start = response.json()
                session_id = start["session_id"]
                self.assertEqual(start["transport"], "ws")
                self.assertEqual(control.websocket.send_json.await_args.args[0], {
                    "type": "live.start", "payload": {**{k: v for k, v in body.items() if k != "core_id"},
                                                     "session_id": session_id, "compression_mode": mode, "max_fps": 8.0},
                })
                self.assertEqual((api.config.console.preview_live_max_edge, api.config.console.preview_live_jpeg_quality), (480, 65))
                self.assertIsNone(api.live_preview_task)
                history = api.core_registry.preview_history_store.count()
                files = set(api.core_registry.preview_dir.rglob("*"))
                path = f"/cores/{core.id}/nodes/{node.node_id}/live-stream"
                with client.websocket_connect(path) as source, client.websocket_connect(start["stream_url"]) as viewer:
                    source.send_json({"type": "live.hello", "core_id": core.id, "token": core.token, "session_id": session_id})
                    self.assertEqual(source.receive_json()["type"], "live.hello.ok")
                    viewer.send_json({"type": "auth", "token": "viewer-token"})
                    self.assertEqual(viewer.receive_json()["payload"]["frame_version"], 0)
                    if mode == "backend":
                        png = preview_png(95, width=192, height=96)
                        source.send_bytes(png[:16] + struct.pack(">II", 4097, 96) + png[24:])
                        self.assertIn("dimensions", viewer.receive_json()["payload"]["last_error"])
                        normalize.assert_not_called()
                        source.send_bytes(png)
                    else:
                        source.send_bytes(preview_jpeg(95, width=96, height=48))
                    frame = viewer.receive_bytes()
                    self.assertEqual(cv2.imdecode(np.frombuffer(frame, dtype=np.uint8), cv2.IMREAD_COLOR).shape[:2], (48, 96))
                    status = viewer.receive_json()["payload"]
                    self.assertEqual((status["frame_version"], status["width"], status["height"]), (1, 96, 48))
                    self.assertEqual(client.get(f"/viewer/live/{session_id}/frame", headers=self.headers).content, frame)
                    viewer.send_json({"type": "stop"})
                    self.assertEqual(viewer.receive_json(), {"type": "ended", "reason": "closed"})
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        viewer.receive_json()
                    self.assertEqual(closed.exception.code, 1000)
                self.assertIsNone(api.live_session)
                self.assertEqual(api.core_registry.preview_history_store.count(), history)
                self.assertEqual(set(api.core_registry.preview_dir.rglob("*")), files)
                if mode == "backend":
                    self.assertEqual(normalize.call_args.kwargs, {"quality": 39, "max_edge": 96})

    def test_first_message_rejects_timeout_credentials_path_and_session_mismatch(self):
        with (
            backend_fixture() as (core, node, _),
            self.client() as client,
            patch.object(api, "CORE_WS_HELLO_TIMEOUT_SECONDS", 0.05),
        ):
            start = client.post("/viewer/live", json={"core_id": core.id, "node_id": node.node_id}, headers=self.headers).json()
            source = f"/cores/{core.id}/nodes/{node.node_id}/live-stream"
            viewer = start["stream_url"]
            hello = {"type": "live.hello", "core_id": core.id, "token": core.token, "session_id": start["session_id"]}
            auth = {"type": "auth", "token": "viewer-token"}
            for path, message in (
                (source, None), (viewer, None), (source, {**hello, "token": "wrong"}),
                (source, {**hello, "session_id": "wrong"}), (source, {**hello, "core_id": "other"}),
                (f"/cores/{core.id}/nodes/{node.node_id + 1}/live-stream", hello),
                (viewer, {**auth, "token": "wrong"}), ("/viewer/live/wrong/ws", auth),
                (viewer, {**auth, "padding": "x" * 4096}),
            ):
                with self.subTest(path=path, message_type=(message or {}).get("type")), client.websocket_connect(path) as socket:
                    if message is not None:
                        socket.send_json(message)
                    with self.assertRaises(WebSocketDisconnect) as rejected:
                        socket.receive_json()
                    self.assertEqual(rejected.exception.code, 1008)
            client.delete(f"/viewer/live/{start['session_id']}", headers=self.headers)

    def test_old_core_polls_with_session_snapshot(self):
        frame = preview_jpeg(95, width=96, height=48)

        async def capture(_node_id, capture_id, **kwargs):
            api.pending_preview_captures[capture_id]["future"].set_result(frame)
            return {"uploaded": True}

        with (
            backend_fixture(capabilities={}) as (core, node, control),
            self.client() as client,
            patch.object(api.remote_commands, "capture_live_preview", side_effect=capture) as command,
        ):
            response = client.post("/viewer/live", json={"core_id": core.id, "node_id": node.node_id,
                                                         "max_edge": 96, "quality": 39}, headers=self.headers)
            status = response.json()
            self.assertEqual(status["transport"], "poll")
            for _ in range(50):
                latest = client.get(f"/viewer/live/{status['session_id']}/frame", headers=self.headers)
                if latest.status_code == 200:
                    break
                time.sleep(0.01)
            self.assertEqual(latest.content, frame)
            client.delete(f"/viewer/live/{status['session_id']}", headers=self.headers)
            control.websocket.send_json.assert_not_called()
            self.assertEqual((command.call_args.kwargs["max_edge"], command.call_args.kwargs["quality"]), (96, 39))

    def test_viewer_token_revocation_closes_connection_and_prevents_ping(self):
        for ping in (False, True):
            with self.subTest(ping=ping), backend_fixture() as (core, node, _), self.client() as client:
                start = client.post("/viewer/live", json={"core_id": core.id, "node_id": node.node_id}, headers=self.headers).json()
                with client.websocket_connect(start["stream_url"]) as viewer:
                    viewer.send_json({"type": "auth", "token": "viewer-token"})
                    viewer.receive_json()
                    previous_lease = api.live_session["lease_expires_at"]
                    api.active_auth_tokens.clear()
                    if ping:
                        viewer.send_json({"type": "ping"})
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        viewer.receive_json()
                    self.assertEqual(closed.exception.code, 1008)
                    self.assertEqual(api.live_session["lease_expires_at"], previous_lease)
                api.active_auth_tokens.add("viewer-token")
                client.delete(f"/viewer/live/{start['session_id']}", headers=self.headers)


class BackendLiveRaceTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def socket(hello):
        receive = asyncio.Queue()
        receive.put_nowait({"type": "websocket.receive", "text": json.dumps(hello)})
        return AsyncMock(receive=receive.get), receive

    async def start(self, core, node):
        return (await api.start_live_preview(api.LivePreviewRequest(core_id=core.id, node_id=node.node_id)))["session_id"]

    async def connect_core(self, core, node, session_id):
        source, incoming = self.socket({
            "type": "live.hello", "core_id": core.id, "token": core.token, "session_id": session_id,
        })
        hello = asyncio.Event()
        source.send_json.side_effect = lambda _: hello.set()
        handling = asyncio.create_task(api.core_live_stream(source, core.id, node.node_id))
        await asyncio.wait_for(hello.wait(), 1)
        return source, incoming, handling

    async def test_old_core_conversion_and_late_disconnect_do_not_touch_new_generation(self):
        started, release = Event(), Event()
        converted = preview_jpeg(10)

        def convert(*args, **kwargs):
            started.set()
            if not release.wait(2):
                raise AssertionError("test did not release PNG conversion")
            return converted

        with (
            backend_fixture("backend") as (core, node, old_connection),
            patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 60),
        ):
            first = await self.start(core, node)
            old_session = api.live_session
            with patch.object(api.core_registry, "_normalize_preview_jpeg", side_effect=convert):
                _, incoming, handling = await self.connect_core(core, node, first)
                try:
                    incoming.put_nowait({"type": "websocket.receive", "bytes": preview_png(10)})
                    self.assertTrue(await asyncio.to_thread(started.wait, 1))
                    replacement = await api.core_registry.register(
                        core.id, AsyncMock(), capabilities={"live_stream": "ws"},
                    )
                    self.assertFalse(await api._handle_core_disconnect(core.id, old_connection))
                finally:
                    release.set()
                await asyncio.wait_for(handling, 1)
            self.assertEqual(old_session["frame_version"], 0)
            self.assertIsNone(old_session["last_activity_at"])
            self.assertEqual(old_session["ended_reason"], "core_offline")
            second = await self.start(core, node)
            self.assertIs(api.live_session["core_connection"], replacement)
            self.assertFalse(await api._handle_core_disconnect(core.id, old_connection))
            self.assertEqual(api.live_session["session_id"], second)
            await api._stop_live_session(second, "closed")

    async def test_replaced_viewer_cannot_renew_or_stop_with_queued_messages(self):
        for message in ("ping", "stop"):
            with self.subTest(message=message), backend_fixture() as (core, node, _):
                session_id = await self.start(core, node)
                frame = preview_jpeg(10)
                await api._set_live_session_frame(session_id, frame)
                old, old_incoming = self.socket({"type": "auth", "token": "viewer-token"})
                sending = asyncio.Event()

                async def block(_):
                    sending.set()
                    await asyncio.Future()

                old.send_bytes.side_effect = block
                old_route = asyncio.create_task(api.viewer_live_stream(old, session_id))
                await asyncio.wait_for(sending.wait(), 1)
                current, current_incoming = self.socket({"type": "auth", "token": "viewer-token"})
                current_ready = asyncio.Event()
                current.send_bytes.side_effect = lambda _: current_ready.set()
                current_route = asyncio.create_task(api.viewer_live_stream(current, session_id))
                await asyncio.wait_for(current_ready.wait(), 1)
                original_lease = api.live_session["lease_expires_at"]
                old_incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": message})})
                await asyncio.wait_for(old_route, 1)
                self.assertEqual(api.live_session["lease_expires_at"], original_lease)
                self.assertIs(api.live_session["viewer_ws"], current)
                current_incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"stop"}'})
                await asyncio.wait_for(current_route, 1)
                self.assertIsNone(api.live_session)

    async def test_viewer_send_timeout_leaves_http_fallback_and_stop_wakes_before_slow_cleanup(self):
        with backend_fixture() as (core, node, connection):
            session_id = await self.start(core, node)
            await api._set_live_session_frame(session_id, preview_jpeg(10))

            async def slow_viewer():
                viewer, _ = self.socket({"type": "auth", "token": "viewer-token"})
                sending = asyncio.Event()

                async def block(_):
                    sending.set()
                    await asyncio.Future()

                viewer.send_bytes.side_effect = block
                route = asyncio.create_task(api.viewer_live_stream(viewer, session_id))
                await asyncio.wait_for(sending.wait(), 1)
                return route, viewer

            route, viewer = await slow_viewer()
            await asyncio.wait_for(route, 3)
            viewer.close.assert_awaited_once_with(code=1000)
            self.assertIsNotNone(api.live_session)
            self.assertEqual((await api.get_live_preview_frame(session_id)).status_code, 200)

            route, viewer = await slow_viewer()
            cleanup_started = asyncio.Event()

            async def slow_control(_):
                cleanup_started.set()
                await asyncio.Future()

            connection.websocket.send_json.side_effect = slow_control
            stop = asyncio.create_task(api._stop_live_session(session_id, "closed"))
            await asyncio.wait_for(cleanup_started.wait(), 1)
            self.assertIsNone(api.live_session)
            self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_closed")
            self.assertFalse(stop.done())
            self.assertEqual((await asyncio.wait_for(stop, 1.3))["state"], "stopped")
            await asyncio.wait_for(route, 2)
            viewer.close.assert_awaited_once_with(code=1000)

    async def test_watchdog_deadlines_require_a_connection_and_real_first_frame(self):
        for connected in (False, True):
            with (
                self.subTest(connected=connected),
                backend_fixture() as (core, node, _),
                patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 0.01),
            ):
                session_id = await self.start(core, node)
                session = api.live_session
                if connected:
                    _, incoming, handling = await self.connect_core(core, node, session_id)
                    incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"live.meta","capture_mode":"fallback_png"}'})
                    await asyncio.wait_for(session["frame_event"].wait(), 1)
                    self.assertEqual(session["capture_mode"], "fallback_png")
                    session["frame_event"].clear()
                    incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({
                        "type": "live.stats",
                        "capture_ms": 182.4, "encode_ms": 6.5, "send_ms": 1.2,
                        "captured": 10, "sent": 8, "skipped_static": 2, "avg_kb": 42.3,
                    })})
                    await asyncio.wait_for(session["frame_event"].wait(), 1)
                    self.assertEqual(api._live_session_status()["stream_stats"]["capture_ms"], 182.4)
                    self.assertIsNone(session["last_activity_at"])
                    session["frame_event"].clear()
                    # Malformed stats (negative/bool/NaN) are silently ignored.
                    incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({
                        "type": "live.stats",
                        "capture_ms": -1, "encode_ms": 0, "send_ms": 0,
                        "captured": True, "sent": 0, "skipped_static": 0, "avg_kb": 0,
                    })})
                    heartbeat = {"type": "live.heartbeat", "capture_mode": "raw", "width": 8, "height": 4, "skipped_static": True}
                    incoming.put_nowait({"type": "websocket.receive", "text": json.dumps(heartbeat)})
                    incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"live.error","error":"failed"}'})
                    await asyncio.wait_for(session["frame_event"].wait(), 1)
                    self.assertEqual(session["capture_mode"], "fallback_png")
                    self.assertEqual(api._live_session_status()["stream_stats"]["capture_ms"], 182.4)
                    self.assertEqual(session["last_error"], "failed")
                self.assertIsNone(session["last_activity_at"])
                session["started_at"] -= timedelta(seconds=21 if connected else 11)
                await asyncio.wait_for(api.live_lease_task, 1)
                self.assertEqual(session["ended_reason"], "frame_timeout")
                if connected:
                    incoming.put_nowait({"type": "websocket.disconnect"})
                    await asyncio.wait_for(handling, 1)

    async def test_static_heartbeat_renews_activity_after_frame_but_error_does_not(self):
        with backend_fixture() as (core, node, _), patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 0.05):
            session_id = await self.start(core, node)
            session = api.live_session
            _, incoming, handling = await self.connect_core(core, node, session_id)
            incoming.put_nowait({"type": "websocket.receive", "bytes": preview_jpeg(10, width=8, height=4)})
            await asyncio.wait_for(session["frame_event"].wait(), 1)
            near_timeout = datetime.now() - timedelta(seconds=19)
            session["last_activity_at"] = near_timeout
            session["frame_event"].clear()
            incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({
                "type": "live.heartbeat", "capture_mode": "raw", "width": 8, "height": 4, "skipped_static": True,
            })})
            await asyncio.wait_for(session["frame_event"].wait(), 1)
            self.assertEqual(session["frame_version"], 1)
            self.assertGreater(session["last_activity_at"], near_timeout)
            self.assertEqual(api._live_session_status()["capture_mode"], "raw")
            activity = session["last_activity_at"]
            session["frame_event"].clear()
            incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"live.error","error":"failed"}'})
            await asyncio.wait_for(session["frame_event"].wait(), 1)
            self.assertEqual(session["last_activity_at"], activity)
            incoming.put_nowait({"type": "websocket.disconnect"})
            await asyncio.wait_for(handling, 1)
            self.assertEqual(session["ended_reason"], "core_stream_closed")

    async def test_control_start_failure_releases_preview(self):
        with backend_fixture() as (core, node, connection):
            connection.websocket.send_json.side_effect = RuntimeError("closed")
            with self.assertRaises(api.HTTPException) as failure:
                await self.start(core, node)
            self.assertEqual(failure.exception.status_code, 502)
            self.assertIsNone(api.live_session)
            self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_core_offline")
