from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager, contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import socket
import shlex
import struct
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import cv2
from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
from starlette.websockets import WebSocketDisconnect
import uvicorn
import websockets

from backend import api
from ldplayer2_core.h264_fmp4 import (
    LDMP_DELTA,
    LDMP_INIT,
    LDMP_KEYFRAME,
    AccessUnit,
    AnnexBStreamParser,
    Fmp4Muxer,
    pack_ldmp_packet,
    parse_ldmp_packet,
    parse_sps,
)
from ldplayer2_core.live_capture import (
    AdbH264CaptureError,
    AdbH264StreamCapturer,
    AdbRawCaptureError,
    AdbRawScreencapCapturer,
    AdbServerCoordinator,
    HostShmCaptureError,
    compute_h264_dimensions,
    decode_raw_screencap_view,
    normalized_to_pixel,
    resolve_live_input_dimensions,
)
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from run_core_agent import CoreAgent, _LiveInputs
from tests.helpers import preview_jpeg, preview_png
from tests.test_core_agent_test_mode import test_config as agent_config


def raw_frame(level=0, *, pixel_format=1, long_header=False):
    channels = 3 if pixel_format == 3 else 4
    return struct.pack("<III", 8, 4, pixel_format) + bytes(4 * long_header) + bytes([level]) * (32 * channels)


SPS_960 = bytes.fromhex("6742c01fd900f0117ef011000003000100000300320f183248")
SPS_480 = bytes.fromhex("6742c015d901e08feb011000000300100000030320f162e480")
SPS_HIGH = bytes.fromhex("6764001eacd940a02ff97011000003000100000300320f162d96")
PPS = bytes.fromhex("68cb83cb20")
IDR = b"\x65\x88\x84"
DELTA = b"\x41\x9a\x21"
SEI = b"\x06\x80"
IDR_AU = AccessUnit((SEI, IDR), True, SPS_480, PPS)
DELTA_AU = AccessUnit((DELTA,), False, SPS_480, PPS)


def annex_b(*nals):
    codes = (b"\0\0\0\1", b"\0\0\1")
    return b"".join(codes[i % 2] + nal for i, nal in enumerate(nals))


def live_fragments():
    muxer = Fmp4Muxer()
    gen, _, _, _, init = muxer.update_init(SPS_480, PPS)
    return pack_ldmp_packet(LDMP_INIT, gen, 0, init), muxer


def live_media(muxer, au):
    media = muxer.mux_access_unit(au)
    return pack_ldmp_packet(LDMP_KEYFRAME if au.is_keyframe else LDMP_DELTA, muxer.init_gen, muxer.sequence_number, media)


def decode_time(packet):
    payload = packet.payload.tobytes()
    return struct.unpack_from(">Q", payload, payload.index(b"tfdt") + 8)[0]


class H264Fmp4Tests(unittest.TestCase):
    def test_sps_baseline_cropped_and_high_profile(self):
        for nal, dimensions, codec in (
            (SPS_960, (960, 540), "avc1.42c01f"),
            (SPS_480, (480, 270), "avc1.42c015"),
            (SPS_HIGH, (640, 360), "avc1.64001e"),
        ):
            with self.subTest(codec=codec):
                sps = parse_sps(nal)
                self.assertEqual((sps.width, sps.height), dimensions)
                self.assertEqual(sps.codec, codec)
                self.assertEqual(sps.codec_mime, f'video/mp4; codecs="{codec}"')
        with self.assertRaises(ValueError):
            parse_sps(SPS_480[:7])
        self.assertEqual([compute_h264_dimensions(1280, 720, edge) for edge in (480, 960, 1280)],
                         [(480, 270), (960, 540), (1280, 720)])

    def test_annex_b_fragmentation_access_units_idle_flush_and_limit(self):
        second_slice = b"\x65\x40\x81"
        stream = annex_b(b"\x09\xf0", SPS_480, PPS, SEI, IDR, second_slice, DELTA, SPS_960, PPS, IDR)
        for size in range(1, 8):
            with self.subTest(size=size):
                parser = AnnexBStreamParser()
                units = []
                for start in range(0, len(stream), size):
                    units.extend(parser.feed(stream[start:start + size]))
                self.assertEqual(units, [AccessUnit((SEI, IDR, second_slice), True, SPS_480, PPS), DELTA_AU])
                self.assertTrue(parser.has_pending_vcl())
                self.assertEqual(parser.flush_pending(), [AccessUnit((IDR,), True, SPS_960, PPS)])
                self.assertFalse(parser.has_pending_vcl())
                self.assertEqual(parser.flush_pending(), [])
                self.assertEqual(parser.feed(annex_b(DELTA)), [])
                self.assertEqual(parser.flush_pending(), [AccessUnit((DELTA,), False, SPS_960, PPS)])
        parser = AnnexBStreamParser()
        parser.feed(b"\0\0\1" + b"\x65" * (4 * 1024 * 1024))
        with self.assertRaisesRegex(ValueError, "byte limit"):
            parser.feed(b"\x65")

    def test_fmp4_offsets_flags_continuity_and_generation_wrap(self):
        init, muxer = live_fragments()
        header = struct.pack(">4sBHBI", b"LDMP", 1, 1, 0, 0)
        self.assertEqual(init[:12], header)
        avcc = parse_ldmp_packet(init).payload.tobytes()
        for box in (b"ftyp", b"moov", b"mvex", b"avcC", b"stsd", b"stts", b"stsc", b"stsz", b"stco"):
            self.assertIn(box, avcc)
        self.assertIn(SPS_480, avcc)
        self.assertIn(PPS, avcc)
        self.assertIsNone(muxer.update_init(SPS_480, PPS))
        for seq, au, flags in ((1, IDR_AU, 0x02000000), (2, DELTA_AU, 0x01010000)):
            packet = parse_ldmp_packet(live_media(muxer, au))
            self.assertEqual((packet.kind, packet.init_gen, packet.seq), (seq + 1, 1, seq))
            self.assertEqual(decode_time(packet), (seq - 1) * 3750)
            payload = packet.payload.tobytes()
            trun = payload.index(b"trun")
            version_flags, count, offset, duration, size, sample_flags = struct.unpack_from(">IIiIII", payload, trun + 4)
            self.assertEqual((version_flags, count, duration, sample_flags), (0x701, 1, 3750, flags))
            self.assertEqual(payload[offset - 4:offset], b"mdat")
            self.assertEqual(payload[offset:offset + size], b"".join(struct.pack(">I", len(nal)) + nal for nal in au.nals))
        muxer.init_gen = 65535
        gen, mime, width, height, _ = muxer.update_init(SPS_HIGH, PPS)
        self.assertEqual((gen, mime, width, height), (1, 'video/mp4; codecs="avc1.64001e"', 640, 360))
        packet = parse_ldmp_packet(live_media(muxer, replace(IDR_AU, sps=SPS_HIGH)))
        self.assertEqual((packet.seq, decode_time(packet)), (3, 7500))

    def test_ldmp_rejects_invalid_envelope_truncated_boxes_and_byte_limit(self):
        init, muxer = live_fragments()
        media = live_media(muxer, IDR_AU)
        for data in (
            b"FAIL" + init[4:], init[:4] + b"\x04" + init[5:], init[:5] + b"\0\0" + init[7:],
            init[:7] + b"\x01" + init[8:], init[:11] + b"\x01" + init[12:],
            media[:8] + b"\0" * 4 + media[12:], media[:-1], media + b"\0",
            init[:12] + b"\0\0\0\x07ftyp", init[:12] + b"\0\0\0\x08ftyp",
            init[:12] + b"\0\0\0\x08moov", media + b"\0" * (8 * 1024 * 1024),
        ):
            with self.subTest(header=data[:20]):
                with self.assertRaises(ValueError):
                    parse_ldmp_packet(data)
        with self.assertRaisesRegex(ValueError, "length"):
            parse_ldmp_packet(media, max_bytes=len(media) - 1)


class AdbH264CaptureTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def adb(self, recording):
        services, completed, handlers = [], asyncio.Event(), set()

        async def handle(reader, writer):
            handlers.add(asyncio.current_task())

            async def service():
                command = (await reader.readexactly(int(await reader.readexactly(4), 16))).decode("ascii")
                services.append(command)
                return command

            try:
                if await service() == "host:devices":
                    serials = b"emulator-5556\tdevice\n"
                    writer.write(b"OKAY" + f"{len(serials):04x}".encode() + serials)
                else:
                    writer.write(b"OKAY")
                    await writer.drain()
                    command = await service()
                    if command == "exec:wm size":
                        writer.write(b"OKAYPhysical size: 1280x720\r\nOverride size: 960x540\r\n")
                    elif command == "exec:/system/bin/screencap":
                        writer.write(b"OKAY" + raw_frame())
                    else:
                        await recording(reader, writer)
                        completed.set()
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
            try:
                yield AdbH264StreamCapturer(port=server.sockets[0].getsockname()[1]), services, completed
            finally:
                if handlers:
                    await asyncio.wait_for(asyncio.gather(*handlers), 1)

    async def test_stream_uses_override_size_and_flushes_on_eof(self):
        async def recording(_, writer):
            writer.write(b"OKAY" + annex_b(SPS_480, PPS, IDR, DELTA))

        async with self.adb(recording) as (capture, services, _):
            self.assertEqual(await capture.probe_display_size(1), (960, 540))
            units = [au async for au in capture.stream_segment(1, 480, 270, 800_000)]
        self.assertEqual(units, [replace(IDR_AU, nals=(IDR,)), DELTA_AU])
        self.assertEqual(services, [
            "host:devices", "host:transport:emulator-5556", "exec:wm size",
            "host:transport:emulator-5556",
            "exec:exec screenrecord --output-format=h264 --bit-rate 800000 --size 480x270 --time-limit 60 -",
        ])

    async def test_static_idr_flush_heartbeat_and_event_closes_socket(self):
        async def recording(reader, writer):
            writer.write(b"OKAY" + annex_b(SPS_480, PPS, IDR))
            await writer.drain()
            self.assertEqual(await reader.read(), b"")

        cancel = asyncio.Event()
        async with self.adb(recording) as (capture, _, completed):
            async with aclosing(capture.stream_segment(
                1, 480, 270, 800_000, heartbeat_interval=0.15, cancel_event=cancel,
            )) as stream:
                started = time.monotonic()
                self.assertEqual(await asyncio.wait_for(anext(stream), 0.4), replace(IDR_AU, nals=(IDR,)))
                self.assertGreaterEqual(time.monotonic() - started, 0.07)
                self.assertFalse(completed.is_set())
                self.assertIsNone(await asyncio.wait_for(anext(stream), 0.8))
                cancel.set()
                with self.assertRaises(StopAsyncIteration):
                    await anext(stream)
            await asyncio.wait_for(completed.wait(), 0.5)

    async def test_first_frame_timeout_ignores_non_idr_and_closes_socket(self):
        async def recording(reader, writer):
            writer.write(b"OKAY" + annex_b(SPS_480, PPS, DELTA))
            await writer.drain()
            self.assertEqual(await reader.read(), b"")

        async with self.adb(recording) as (capture, _, completed):
            with self.assertRaisesRegex(AdbH264CaptureError, "first H.264 IDR"):
                await asyncio.wait_for(anext(capture.stream_segment(1, 480, 270, 800_000, first_frame_timeout=0.12)), 0.5)
            await asyncio.wait_for(completed.wait(), 0.5)

    async def test_shared_adb_cold_start_retries_both_capturers_and_recovers_after_cancellation(self):
        async def recording(_, writer):
            writer.write(b"OKAY" + annex_b(SPS_480, PPS, IDR))

        for cancel_raw in (False, True):
            with self.subTest(cancel_raw=cancel_raw):
                online = False
                waiting, both_refused, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
                refused = 0
                real_open = asyncio.open_connection

                async def connect(host, port):
                    nonlocal refused
                    if not online:
                        refused += 1
                        if refused == 2:
                            both_refused.set()
                        raise ConnectionRefusedError("ADB is offline")
                    return await real_open(host, port)

                async def first_wait():
                    nonlocal online
                    waiting.set()
                    await release.wait()
                    if not first.killed:
                        online = True
                    return first.returncode

                def kill_first():
                    first.killed, first.returncode = True, -1
                    release.set()

                async def second_wait():
                    nonlocal online
                    online = True
                    return 0

                first = SimpleNamespace(killed=False, returncode=0, wait=AsyncMock(side_effect=first_wait), kill=kill_first)
                second = SimpleNamespace(returncode=0, wait=AsyncMock(side_effect=second_wait))
                spawn = AsyncMock(side_effect=[first, second])
                async with self.adb(recording) as (server_capture, _, _):
                    coordinator = AdbServerCoordinator()
                    options = dict(port=server_capture.port, adb_executable="fake-adb", server_coordinator=coordinator)
                    raw, h264 = AdbRawScreencapCapturer(**options), AdbH264StreamCapturer(**options)
                    with (
                        patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=connect),
                        patch("ldplayer2_core.live_capture.asyncio.create_subprocess_exec", spawn),
                    ):
                        async with asyncio.timeout(3):
                            async with aclosing(h264.stream_segment(1, 480, 270, 800_000)) as stream:
                                raw_task = asyncio.create_task(raw.capture_raw(1))
                                await waiting.wait()
                                h264_task = asyncio.create_task(anext(stream))
                                await both_refused.wait()
                                self.assertEqual(spawn.await_count, 1)
                                if cancel_raw:
                                    raw_task.cancel()
                                    with self.assertRaises(asyncio.CancelledError):
                                        await raw_task
                                else:
                                    release.set()
                                    self.assertEqual(await raw_task, raw_frame())
                                self.assertEqual(await h264_task, replace(IDR_AU, nals=(IDR,)))
                self.assertEqual(spawn.await_count, 2 if cancel_raw else 1)
                self.assertEqual(first.killed, cancel_raw)
                self.assertEqual(first.wait.await_count, 2 if cancel_raw else 1)


class LiveInputCoordinatesTests(unittest.TestCase):
    def test_mapping_clamps_pixels_and_uses_confirmed_display_orientation(self):
        self.assertIsNone(resolve_live_input_dimensions(None, (480, 270)))
        self.assertIsNone(resolve_live_input_dimensions((0, 720), (480, 270)))
        for display, frame, expected in (
            ((1280, 720), None, (1280, 720)),
            ((1280, 720), (480, 270), (1280, 720)),
            ((1280, 720), (270, 480), (720, 1280)),
            ((720, 1280), (480, 270), (1280, 720)),
            ((720, 1280), (480, 0), (720, 1280)),
            ((720, 1280), (480, 480), (720, 1280)),
            ((720, 720), (270, 480), (720, 720)),
        ):
            with self.subTest(display=display, frame=frame):
                self.assertEqual(resolve_live_input_dimensions(display, frame), expected)
        self.assertEqual(normalized_to_pixel(-0.5, 1.2, 1280, 720), (0, 719))
        self.assertEqual(normalized_to_pixel(1.0, 0.0, 720, 1280), (719, 0))
        self.assertEqual(normalized_to_pixel(0.5, 0.5, 8, 4), (4, 2))


class AdbScreencapTests(unittest.IsolatedAsyncioTestCase):
    async def test_headless_transport_ignores_warm_emulator_serial(self):
        self.devices = b"emulator-5556\tdevice\n"
        self.capture._serial_cache[1] = "emulator-5556"
        self.connectable_serials.add("127.0.0.1:5557")
        self.capture.prefer_network_serial = True
        self.assertEqual(await self.capture.probe_display_size(1), (960, 540))
        self.assertIn("host:connect:127.0.0.1:5557", self.services)
        self.assertIn("host:transport:127.0.0.1:5557", self.services)
        self.assertNotIn("host:transport:emulator-5556", self.services)

    async def test_boot_read_only_falls_back_before_transport_submission(self):
        self.devices_delay = 1
        with self.assertRaises(AdbRawCaptureError) as early:
            await self.capture.run_exec_output(1, "getprop sys.boot_completed", timeout=0.08, prefer_network_serial=True)
        self.assertEqual(early.exception.reason, "transport_unavailable")
        self.devices_delay = 0
        with self.assertRaisesRegex(AdbRawCaptureError, "denied") as submitted:
            await self.capture.run_exec_output(1, "getprop sys.boot_completed", timeout=1, prefer_network_serial=True)
        self.assertNotEqual(submitted.exception.reason, "transport_unavailable")
        self.assertEqual(self.services.count("exec:getprop sys.boot_completed"), 1)

    async def asyncSetUp(self):
        self.devices = b"emulator-5556\toffline\nemulator-5558\tdevice\n127.0.0.1:5557\tdevice\n"
        self.connectable_serials: set[str] = set()
        self.devices_delay = 0
        self.services = []
        self.done = asyncio.Event()
        self.tasks = set()
        self.raw = raw_frame()
        self.send_frame = self._send_fragmented
        self.display_response = b"Physical size: 1280x720\r\nOverride size: 960x540\r\n"
        self.input_response = b" OK\n"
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
                command = await service()
                if command == "exec:/system/bin/screencap":
                    await self.send_frame(reader, writer)
                elif command == "exec:wm size":
                    writer.write(b"OKAY" + self.display_response)
                    await writer.drain()
                elif command == "exec:getprop sys.boot_completed":
                    writer.write(b"FAIL0006denied")
                    await writer.drain()
                elif command.startswith(("exec:input ", "exec:{ input ", "exec:am ", "exec:comp=")):
                    writer.write(b"OKAY")
                    if self.input_response is None:
                        await writer.drain()
                        self.assertEqual(await reader.read(), b"")
                    else:
                        writer.write(self.input_response)
                        await writer.drain()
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

        # A recent success permits a retry without respawning adb.
        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=ConnectionRefusedError("still down")),
            patch("ldplayer2_core.live_capture.asyncio.create_subprocess_exec", spawn),
        ):
            with self.assertRaisesRegex(AdbRawCaptureError, "still down"):
                await capturer.capture_raw(1)
        self.assertEqual(spawn.await_count, 1)

    async def test_adb_start_timeout_reaps_process_and_cools_down_until_reset(self):
        capturer = AdbRawScreencapCapturer(adb_executable="fake-adb")
        timed_out = SimpleNamespace(wait=AsyncMock(side_effect=[TimeoutError(), -1]), kill=Mock())
        started = SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
        with patch("ldplayer2_core.live_capture.asyncio.create_subprocess_exec", side_effect=[timed_out, started]) as spawn:
            self.assertFalse(await capturer._ensure_adb_server())
            timed_out.kill.assert_called_once()
            self.assertEqual(timed_out.wait.await_count, 2)
            self.assertFalse(await capturer._ensure_adb_server())
            spawn.assert_awaited_once()
            capturer.clear_serial_cache(reset_server_cooldown=True)
            self.assertTrue(await capturer._ensure_adb_server())
            self.assertEqual(spawn.await_count, 2)

    async def test_probe_display_size_prefers_override_and_clears_only_failed_serial(self):
        self.assertEqual(await self.capture.probe_display_size(1), (960, 540))
        self.assertEqual(self.services[-2:], ["host:transport:127.0.0.1:5557", "exec:wm size"])
        self.capture._serial_cache[2] = "emulator-5558"
        self.display_response = b"Physical size: 0x720\r\nOverride size: not available\r\n"
        self.assertIsNone(await self.capture.probe_display_size(1))
        self.assertEqual(self.capture._serial_cache, {2: "emulator-5558"})
        self.display_response = b"Physical size: 1280x720\r\n"
        self.assertEqual(await self.capture.probe_display_size(1), (1280, 720))

    async def test_adb_input_uses_only_typed_commands_and_requires_exit_marker(self):
        await self.capture.input_tap(1, 0, 4096)
        await self.capture.input_swipe(1, 10, 11, 10, 11)
        await self.capture.input_keyevent(1, "back")
        await self.capture.input_keyevent(1, "home")
        await self.capture.input_keyevent(1, "app_switch")
        for key in ("enter", "del", "tab"):
            await self.capture.input_keyevent(1, key)
        self.assertEqual(self.services[2::2], [
            f"exec:input {args} >/dev/null 2>&1 && printf OK" for args in (
                "tap 0 4096", "swipe 10 11 10 11 200", "keyevent 4", "keyevent 3", "keyevent 187",
                "keyevent 66", "keyevent 67", "keyevent 61",
            )
        ])
        await self.capture.switch_app(1, "com.xxexecutor.app", "com.xxexecutor.ui.MainActivity")
        await self.capture.control_script(1, "com.xxexecutor.app", "stop")
        await self.capture.control_script(1, "com.xxexecutor.app", "start")
        self.assertEqual(self.services[-5::2], [
            "exec:am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -n com.xxexecutor.app/com.xxexecutor.ui.MainActivity >/dev/null 2>&1 && printf OK",
            "exec:am startservice -n com.xxexecutor.app/com.xxexecutor.engine.EngineForegroundService -a com.xxexecutor.engine.STOP_KEEP_ARMED >/dev/null 2>&1 && printf OK",
            "exec:am startservice -n com.xxexecutor.app/com.xxexecutor.engine.EngineForegroundService -a com.xxexecutor.engine.RUN_SELECTED --ez auto_confirm_ui true >/dev/null 2>&1 && printf OK",
        ])
        original = list(self.services)
        for method, args in (
            (self.capture.input_tap, (1, True, 0)),
            (self.capture.input_tap, (1, 4097, 0)),
            (self.capture.input_swipe, (1, 0, -1, 0, 0, 200)),
            (self.capture.input_swipe, (1, 0, 0, 0, 0, 49)),
            (self.capture.input_swipe, (1, 0, 0, 0, 0, 200.0)),
            (self.capture.input_keyevent, (1, "power")),
            (self.capture.switch_app, (1, "bad;rm -rf /", None)),
            (self.capture.switch_app, (1, "com.example.app", "com.other/.Main")),
            (self.capture.control_script, (1, "com.xxexecutor.app", "kill")),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                await method(*args)
        self.assertEqual(self.services, original)

    async def test_keyboard_text_is_quoted_and_adb_errors_do_not_echo_it(self):
        secret = " demo'\"$;|&! %s "
        await self.capture.input_text(1, secret)
        self.assertEqual(self.services[-2], "host:transport:127.0.0.1:5557")
        shell = self.services[-1].removeprefix("exec:{ ").removesuffix("; } >/dev/null 2>&1 && printf OK")
        first, second = shell.split(" && ")
        self.assertEqual(shlex.split(first), ["input", "text", "%sdemo'\"$;|&!%s%"])
        self.assertEqual(shlex.split(second), ["input", "text", "s%s"])

        with patch.object(self.capture, "_open_device_service", side_effect=AdbRawCaptureError(secret)) as open_service:
            with self.assertRaisesRegex(AdbRawCaptureError, "^客机键盘文本输入失败$") as error:
                await self.capture.input_text(1, secret)
            self.assertTrue(error.exception.__suppress_context__)
            open_service.assert_awaited_once()
            for invalid in ("", "中", "x" * 257, "line\nbreak", "\x7f", 123):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    await self.capture.input_text(1, invalid)
            open_service.assert_awaited_once()

    async def test_adb_input_does_not_retry_non_ok_eof_or_timeout(self):
        with patch.object(self.capture, "_ensure_adb_server", new_callable=AsyncMock) as restart:
            for response, error in ((b"KO", "did not report success"), (b"", "did not report success"),
                                    (None, "timed out")):
                with self.subTest(response=response):
                    self.services.clear()
                    self.done.clear()
                    self.input_response = response
                    with self.assertRaisesRegex(AdbRawCaptureError, error):
                        await self.capture.input_tap(1, 2, 3)
                    await asyncio.wait_for(self.done.wait(), 1)
                    self.assertEqual(self.services.count("exec:input tap 2 3 >/dev/null 2>&1 && printf OK"), 1)
            restart.assert_not_awaited()

    async def test_adb_input_retries_one_connection_refusal_before_submitting(self):
        self.capture._serial_cache[1] = "stale-serial"
        real_open = asyncio.open_connection
        calls = 0

        async def open_once_refused(host, port):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionRefusedError("ADB is offline")
            return await real_open(host, port)

        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=open_once_refused),
            patch.object(self.capture, "_ensure_adb_server", new_callable=AsyncMock, return_value=True) as start,
        ):
            await self.capture.input_tap(1, 2, 3)
            start.assert_awaited_once()
        self.assertEqual(calls, 3)
        self.assertEqual(self.services, [
            "host:devices", "host:transport:127.0.0.1:5557", "exec:input tap 2 3 >/dev/null 2>&1 && printf OK",
        ])
        with (
            patch("ldplayer2_core.live_capture.asyncio.open_connection", side_effect=ConnectionRefusedError) as connect,
            patch.object(self.capture, "_ensure_adb_server", new_callable=AsyncMock, return_value=True) as start,
        ):
            with self.assertRaisesRegex(AdbRawCaptureError, "ADB input failed"):
                await self.capture.input_tap(1, 2, 3)
            start.assert_awaited_once()
            self.assertEqual(connect.await_count, 2)

    async def test_adb_input_cannot_retry_refusal_at_exec_handshake(self):
        request = self.capture._request

        async def request_without_exec_confirmation(reader, writer, service):
            await request(reader, writer, service)
            if service.startswith("exec:"):
                raise ConnectionRefusedError("lost exec response")

        with (
            patch.object(self.capture, "_request", side_effect=request_without_exec_confirmation),
            patch.object(self.capture, "_ensure_adb_server", new_callable=AsyncMock) as start,
        ):
            with self.assertRaisesRegex(AdbRawCaptureError, "lost exec response"):
                await self.capture.input_tap(1, 2, 3)
            start.assert_not_awaited()
        self.assertEqual(self.services.count("exec:input tap 2 3 >/dev/null 2>&1 && printf OK"), 1)


class CoreLiveStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_static_wake_and_input_during_capture_survive_old_frame(self):
        inputs = _LiveInputs()
        waiting, sent = asyncio.Event(), asyncio.Queue()
        original_wait = inputs.wake_event.wait

        async def idle():
            waiting.set()
            return await original_wait()

        inputs.wake_event.wait = idle
        captured = []

        async def capture(node_id):
            captured.append(inputs.input_seq)
            if inputs.input_seq == 1:
                inputs.input_seq += 1
                inputs.wake_event.set()
            return raw_frame(42)

        async def send(data):
            if isinstance(data, bytes):
                sent.put_nowait(captured[-1])

        agent = CoreAgent(agent_config(), raw_live_capturer=SimpleNamespace(capture_raw=capture))
        task = asyncio.create_task(agent._send_live_frames(send, 1, 480, 65, "core", 8, {}, live_inputs=inputs))
        try:
            self.assertEqual(await asyncio.wait_for(sent.get(), 1), 0)
            await asyncio.wait_for(waiting.wait(), 3)
            inputs.input_seq += 1
            inputs.wake_event.set()
            self.assertEqual(await asyncio.wait_for(sent.get(), 0.3), 1)
            self.assertEqual(await asyncio.wait_for(sent.get(), 0.3), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_viewer_change_during_size_probe_blocks_tap(self):
        inputs = _LiveInputs(viewer_gen=1)
        async def probe(node_id):
            inputs.viewer_gen += 1
            return (1280, 720)
        adb = SimpleNamespace(probe_display_size=probe, input_tap=AsyncMock())
        agent = CoreAgent(agent_config(), raw_live_capturer=adb)
        ack = await agent._execute_live_input(
            1, {"viewer_gen": 1, "action": "tap", "x": 0.5, "y": 0.5},
            {"sent_frame": (640, 360), "display": None}, inputs,
        )
        self.assertFalse(ack["ok"])
        adb.input_tap.assert_not_awaited()

    async def test_host_shm_frame_preserves_display_dimensions_and_falls_back_to_adb(self):
        def make_frame(width, height, value=0):
            return struct.pack("<III", width, height, 3) + bytes([value]) * (width * height * 3)

        for host_error in (None, HostShmCaptureError("host writer timeout")):
            with self.subTest(host_error=host_error):
                agent = CoreAgent(agent_config())
                host_frame = make_frame(510, 287)
                adb_frame = make_frame(8, 4, 12)
                host = SimpleNamespace(
                    timeout_seconds=0.4,
                    capture_raw=AsyncMock(return_value=host_frame) if host_error is None
                    else AsyncMock(side_effect=host_error),
                )
                adb = SimpleNamespace(capture_raw=AsyncMock(return_value=adb_frame))
                agent._active_host_shm_capturer = Mock(return_value=host)
                agent._active_raw_capturer = Mock(return_value=adb)
                state = {"display": (1280, 720)}
                sent_frame = asyncio.Event()
                send = AsyncMock(side_effect=lambda item: sent_frame.set() if isinstance(item, bytes) else None)
                task = asyncio.create_task(agent._send_live_frames(send, 1, 480, 65, "core", 8.0, state))
                try:
                    await asyncio.wait_for(sent_frame.wait(), 1)
                    metadata = json.loads(send.await_args_list[0].args[0])
                    self.assertEqual(metadata["capture_mode"], "host_shm" if host_error is None else "raw")
                    self.assertEqual(state["display"], (1280, 720) if host_error is None else (8, 4))
                    self.assertEqual(host.capture_raw.await_count, 1)
                    self.assertEqual(adb.capture_raw.await_count, 0 if host_error is None else 1)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

    async def test_node_lifecycle_and_adb_restart_clear_both_serial_caches(self):
        agent = CoreAgent(agent_config())
        raw, h264 = agent.raw_live_capturer, agent.h264_live_capturer
        coordinator = raw._server_coordinator
        self.assertIs(coordinator, h264._server_coordinator)
        agent.runtime.connected_adb["127.0.0.1:5557"] = (91, 123, Path("test"))
        raw.clear_serial_cache(1)
        self.assertEqual(agent.runtime.connected_adb, {})
        agent.commands = SimpleNamespace(**{
            name: AsyncMock() for name in ("launch", "quit", "reboot", "quitall", "adb_restart")
        })
        agent.ops.gate.list2 = AsyncMock(return_value={})
        for command in ("launch", "quit", "reboot", "quitall", "adb_restart"):
            with self.subTest(command=command):
                coordinator._last_start_server_attempt = 10.0
                coordinator._last_start_server_succeeded_at = 11.0
                for capturer in (raw, h264):
                    capturer._serial_cache.update({1: "old-serial", 2: "other-serial"})
                await agent._handle_command(command, {"node_id": 1})
                expected = {} if command in {"quitall", "adb_restart"} else {2: "other-serial"}
                self.assertEqual(raw._serial_cache, expected)
                self.assertEqual(h264._serial_cache, expected)
                self.assertEqual(coordinator._last_start_server_attempt, None if command == "adb_restart" else 10.0)
                self.assertEqual(coordinator._last_start_server_succeeded_at, None if command == "adb_restart" else 11.0)
                if command in {"launch", "reboot"}:
                    watchers = tuple(agent.ops.gate._watchers)
                    for task in watchers:
                        task.cancel()
                    await asyncio.gather(*watchers, return_exceptions=True)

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
                running = asyncio.create_task(fake_agent._send_live_frames(stream.send, 1, 480, 65, "core", 8.0, {}))
                await asyncio.wait_for(send.wait(), 1)
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running
            self.assertEqual(json.loads(stream.send.await_args_list[0].args[0]), {"type": "live.meta", "capture_mode": "fallback_png"})
            self.assertTrue(stream.send.await_args_list[1].args[0].startswith(b"\xff\xd8"))
            forbidden.assert_not_called()

    async def test_live_input_test_mode_never_consults_adb_or_command_api(self):
        agent = CoreAgent(agent_config(), test_mode=True)
        self.assertNotIn("live_input", agent._capabilities())
        self.assertNotIn("live_input_text", agent._capabilities())
        self.assertIs(CoreAgent(agent_config())._capabilities()["live_input"], True)
        agent.commands = SimpleNamespace(tap=AsyncMock())
        forbidden = Mock(side_effect=AssertionError("test mode must not resolve an ADB capturer"))
        with patch.object(agent, "_active_h264_capturer", forbidden), patch.object(agent, "_active_raw_capturer", forbidden):
            ack = await agent._execute_live_input(1, {"id": 2, "viewer_gen": 1, "action": "tap", "x": 0.5, "y": 0}, {})
        self.assertEqual(ack, {
            "type": "live.input.ack", "id": 2, "viewer_gen": 1, "action": "tap", "ok": False,
            "error": "当前连接不支持实时操控",
        })
        forbidden.assert_not_called()
        agent.commands.tap.assert_not_awaited()

    async def test_live_input_probe_never_uses_h264_recording_default(self):
        adb = SimpleNamespace(probe_display_size=AsyncMock(return_value=None), input_tap=AsyncMock())
        agent = CoreAgent(agent_config(), raw_live_capturer=adb)
        state = {"display": None, "sent_frame": (480, 270)}
        payload = {"id": 2, "viewer_gen": 1, "action": "tap", "x": 1, "y": 1}
        waiting = await agent._execute_live_input(1, payload, {**state, "sent_frame": None})
        self.assertEqual((waiting["ok"], waiting["error"]), (False, "画面切换中，请稍候"))
        adb.probe_display_size.assert_not_awaited()
        ack = await agent._execute_live_input(1, payload, state)
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["error"], "无法确认模拟器分辨率")
        adb.input_tap.assert_not_awaited()
        adb.probe_display_size.assert_awaited_once_with(1)
        adb.probe_display_size.return_value = (540, 960)
        ack = await agent._execute_live_input(1, payload, state)
        self.assertEqual((ack["ok"], ack["x"], ack["y"], ack["viewer_gen"]), (True, 959, 539, 1))
        adb.input_tap.assert_awaited_once_with(1, 959, 539)

    async def test_live_input_failure_keeps_frames_and_busy_queue_is_cancelled(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        received = asyncio.Queue()
        level = 20

        async def capture(_):
            return raw_frame(level)

        async def blocking_tap(*_):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        tap = AsyncMock(side_effect=RuntimeError("tap failed"))

        async def backend(websocket):
            nonlocal level

            async def send_input(input_id, **extra):
                await websocket.send(json.dumps({
                    "type": "live.input", "id": input_id, "viewer_gen": 7,
                    "action": "tap", "x": 1, "y": 1, **extra,
                }, ensure_ascii=False))

            async def next_payload(kind):
                while True:
                    item = await websocket.recv()
                    if isinstance(item, bytes):
                        if kind == "frame":
                            return item
                    else:
                        item = json.loads(item)
                        self.assertNotEqual(item["type"], "live.error")
                        if item["type"] == kind:
                            return item

            try:
                self.assertEqual(json.loads(await websocket.recv())["type"], "live.hello")
                await websocket.send('{"type":"live.hello.ok"}')
                first = await next_payload("frame")
                await send_input(90, padding="界" * 1400)
                await send_input(1)
                ack = await next_payload("live.input.ack")
                self.assertEqual(ack, {
                    "type": "live.input.ack", "id": 1, "viewer_gen": 7,
                    "action": "tap", "ok": False, "error": "tap failed",
                })
                level = 220
                self.assertNotEqual(await next_payload("frame"), first)
                tap.side_effect = blocking_tap
                await send_input(2)
                await started.wait()
                for input_id in (3, 4, 5):
                    await send_input(input_id)
                self.assertEqual(await next_payload("live.input.ack"), {
                    "type": "live.input.ack", "id": 5, "viewer_gen": 7,
                    "action": "tap", "ok": False, "error": "操作队列繁忙，请稍候",
                })
                await websocket.close()
            except Exception as error:
                received.put_nowait(error)
            else:
                received.put_nowait(None)

        adb = SimpleNamespace(capture_raw=capture, input_tap=tap)
        async with websockets.serve(backend, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            config = replace(agent_config(), backend_ws_url=f"ws://127.0.0.1:{port}/core/ws")
            agent = CoreAgent(config, raw_live_capturer=adb)
            with self.assertLogs(agent.logger, level="WARNING") as logs:
                await agent._start_live_stream(self.payload())
                running = agent._live_stream_task
                try:
                    if (error := await asyncio.wait_for(received.get(), 3)) is not None:
                        raise error
                    await asyncio.wait_for(running, 1)
                    self.assertTrue(cancelled.is_set())
                    self.assertIsNone(agent._live_stream_task)
                finally:
                    await agent._stop_live_stream()
        self.assertIn("tap failed", logs.output[0])
        self.assertEqual([call.args for call in tap.await_args_list], [(1, 7, 3), (1, 7, 3)])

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
            task = asyncio.create_task(agent._send_live_frames(socket.send, 1, 480, 65, "core", 8.0, {}, session_id="abc-123456"))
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
            task = asyncio.create_task(agent._send_live_frames(socket.send, 1, 480, 65, "core", 8.0, {}, session_id="abc-123456"))
            await asyncio.wait_for(frame_sent.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertEqual(raw_capture.await_count, 1)
            self.assertEqual(json.loads(socket.send.await_args_list[0].args[0]), {"type": "live.meta", "capture_mode": "fallback_png"})
            self.assertTrue(socket.send.await_args_list[1].args[0].startswith(b"\xff\xd8"))

    async def test_control_stop_retires_slow_png_cleanup_and_starts_with_new_keyframe_event(self):
        moving, release = asyncio.Event(), asyncio.Event()

        async def backend(websocket):
            await websocket.recv()
            await websocket.send('{"type":"live.hello.ok"}')
            await websocket.wait_closed()

        with tempfile.TemporaryDirectory() as root:
            shared, temp = Path(root) / "Temp_Screenshots", Path(root) / "Temp"
            shared.mkdir()
            temp.mkdir()

            async def screencap(_node_id, name):
                (shared / f"{name}.png").write_bytes(preview_png(50))

            async def move(name):
                if name.endswith("_old123"):
                    moving.set()
                    await release.wait()
                (shared / f"{name}.png").replace(temp / f"{name}.png")
                return True

            async def control():
                for kind, payload in (
                    ("live.stop", {"session_id": "old123"}),
                    ("live.start", self.payload("new456")),
                    ("live.keyframe", {"session_id": "old123"}),
                ):
                    yield json.dumps({"type": kind, "payload": payload})

            async with websockets.serve(backend, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                config = agent_config()
                paths = replace(config.paths, temp_screenshots=str(shared), temp_folder=str(temp))
                agent = CoreAgent(replace(config, paths=paths, backend_ws_url=f"ws://127.0.0.1:{port}/core/ws"))
                agent.commands = SimpleNamespace(paths=paths, screencap_to_shared_pictures=screencap, move_shared_screenshot_to_temp=move)
                await agent._start_live_stream(self.payload("old123"))
                old_task, old_event = agent._live_stream_task, agent._live_stream_keyframe_event
                try:
                    await asyncio.wait_for(moving.wait(), 1)
                    await asyncio.wait_for(agent._websocket_reader(control(), None), 1)
                    self.assertIn(old_task, agent._retiring_live_tasks)
                    self.assertEqual(old_task.cancelling(), 1)
                    self.assertEqual(agent._live_stream_session_id, "new456")
                    self.assertIsNot(old_event, agent._live_stream_keyframe_event)
                    self.assertFalse(agent._live_stream_keyframe_event.is_set())
                finally:
                    release.set()
                    await agent._stop_live_stream()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(old_task, 1)
                self.assertFalse(agent._retiring_live_tasks)
                self.assertFalse(list(shared.glob("*old123*")) + list(temp.glob("*old123*")))

    async def test_jpeg_static_resends_after_successful_input_and_ten_seconds(self):
        offset = 0.0
        raw = raw_frame(30)
        adb = SimpleNamespace(capture_raw=AsyncMock(return_value=raw), input_keyevent=AsyncMock())
        delivered = asyncio.Future()

        async def backend(websocket):
            try:
                await websocket.recv()
                await websocket.send('{"type":"live.hello.ok"}')
                self.assertEqual(json.loads(await websocket.recv())["type"], "live.meta")
                first = await websocket.recv()
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(websocket.recv(), 0.35)
                await websocket.send('{"type":"live.input","action":"key","key":"back","viewer_gen":1}')
                seen = set()
                while len(seen) < 2:
                    message = await websocket.recv()
                    if isinstance(message, bytes):
                        self.assertEqual(message, first)
                        seen.add("frame")
                    else:
                        ack = json.loads(message)
                        self.assertEqual((ack["type"], ack["ok"]), ("live.input.ack", True))
                        seen.add("ack")
                nonlocal offset
                offset += 10.1
                self.assertEqual(await websocket.recv(), first)
            except Exception as error:
                delivered.set_exception(error)
            else:
                delivered.set_result(None)

        async with websockets.serve(backend, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            config = replace(agent_config(), backend_ws_url=f"ws://127.0.0.1:{port}/core/ws")
            agent = CoreAgent(config, raw_live_capturer=adb)
            with patch("run_core_agent.perf_counter", side_effect=lambda: time.perf_counter() + offset):
                await agent._start_live_stream(self.payload())
                try:
                    await asyncio.wait_for(delivered, 3)
                    adb.input_keyevent.assert_awaited_once_with(1, "back")
                finally:
                    await agent._stop_live_stream()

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
            task = asyncio.create_task(agent._send_live_frames(socket.send, 1, 80, 65, "core", 8.0, {}, session_id="stat01"))
            await asyncio.wait_for(stats_received.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertEqual(seen_shapes[0], (40, 80, 4))
        self.assertEqual(received_stats[0]["captured"], 1)
        self.assertEqual(received_stats[0]["sent"], 1)
        self.assertEqual(received_stats[0]["skipped_static"], 0)
        self.assertGreaterEqual(received_stats[0]["capture_ms"], 0.0)
        self.assertGreaterEqual(received_stats[0]["encode_ms"], 0.0)
        self.assertGreaterEqual(received_stats[0]["encode_lock_wait_ms"], 0.0)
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
            await agent._run_live_stream("s1", 1, 960, 78, "core", 8.0, keyframe_event=asyncio.Event())
        self.assertIs(seen_kwargs.get("compression"), None)

    async def test_h264_eof_and_coalesced_keyframe_reopen_without_resetting_timeline(self):
        seen = asyncio.Queue()
        allow_reopen = asyncio.Event()
        closed_segments = []
        active = 0
        opened = 0

        async def segment(node_id, width, height, bitrate, *, cancel_event):
            nonlocal opened, active
            self.assertEqual((node_id, width, height, bitrate), (1, 480, 270, 800_000))
            self.assertFalse(cancel_event.is_set())
            self.assertEqual(active, 0)
            opened += 1
            active += 1
            index = opened
            try:
                yield IDR_AU
                if index == 1:
                    yield DELTA_AU
                elif index == 2:
                    await cancel_event.wait()
                    await allow_reopen.wait()
                else:
                    yield None
                    await asyncio.Future()
            finally:
                active -= 1
                closed_segments.append(index)

        capturer = SimpleNamespace(probe_display_size=AsyncMock(return_value=(1280, 720)), stream_segment=segment)
        agent = CoreAgent(agent_config(), h264_live_capturer=capturer)
        agent._live_stream_session_id = "current"
        agent._live_stream_keyframe_event = keyframe_event = asyncio.Event()

        async def control(*session_ids):
            for session_id in session_ids:
                yield json.dumps({"type": "live.keyframe", "payload": {"session_id": session_id}})

        async def receive():
            message = await asyncio.wait_for(seen.get(), 1)
            return parse_ldmp_packet(message) if isinstance(message, bytes) else json.loads(message)

        release_idr = asyncio.Event()

        async def send(message):
            if isinstance(message, bytes) and parse_ldmp_packet(message).seq == 1:
                await release_idr.wait()
            seen.put_nowait(message)

        websocket = SimpleNamespace(send=AsyncMock(side_effect=send))
        display_state = {"display": None, "sent_frame": None}
        with patch("run_core_agent.LIVE_STATS_INTERVAL_SECONDS", 0):
            running = asyncio.create_task(agent._send_live_h264_frames(websocket.send, capturer, 1, 480, display_state, keyframe_event))
            try:
                self.assertEqual(await receive(), {
                    "type": "live.meta", "capture_mode": "h264", "codec": "h264",
                    "codec_mime": 'video/mp4; codecs="avc1.42c015"', "width": 480, "height": 270,
                })
                self.assertEqual((await receive()).kind, LDMP_INIT)
                self.assertEqual(display_state, {"display": (1280, 720), "sent_frame": None})
                release_idr.set()
                for seq, kind in ((1, LDMP_KEYFRAME), (2, LDMP_DELTA), (3, LDMP_KEYFRAME)):
                    packet = await receive()
                    self.assertEqual((packet.kind, packet.init_gen, packet.seq, decode_time(packet)),
                                     (kind, 1, seq, (seq - 1) * 3750))
                    stats = await receive()
                    self.assertEqual((stats["type"], stats["captured"], stats["sent"]), ("live.stats", 1, 1))
                    self.assertGreater(stats["bitrate_kb_s"], 0)
                self.assertEqual(display_state["sent_frame"], (480, 270))
                self.assertEqual(closed_segments, [1])
                await agent._websocket_reader(control("previous"), None)
                self.assertFalse(agent._live_stream_keyframe_event.is_set())
                await asyncio.wait_for(agent._websocket_reader(control("current", "current"), None), 0.2)
                self.assertTrue(agent._live_stream_keyframe_event.is_set())
                self.assertEqual(opened, 2)
                allow_reopen.set()
                packet = await receive()
                self.assertEqual((packet.kind, packet.init_gen, packet.seq, decode_time(packet)), (LDMP_KEYFRAME, 1, 4, 11250))
                self.assertEqual((await receive())["type"], "live.stats")
                self.assertEqual((await receive())["type"], "live.heartbeat")
                self.assertEqual(closed_segments, [1, 2])
                self.assertEqual(capturer.probe_display_size.await_count, 3)
            finally:
                running.cancel()
                with suppress(asyncio.CancelledError):
                    await running
        self.assertEqual(closed_segments, [1, 2, 3])

    async def test_h264_initial_failure_is_silent_and_sends_jpeg_meta_before_each_wire_format(self):
        async def failed_segment(*args, **kwargs):
            if False:
                yield
            raise AdbH264CaptureError("h264 is unsupported")

        for compression_mode, signature in (("core", b"\xff\xd8"), ("backend", b"\x89PNG\r\n\x1a\n")):
            with self.subTest(compression_mode=compression_mode):
                received = asyncio.Queue()

                async def backend(websocket):
                    await received.put(json.loads(await websocket.recv()))
                    await websocket.send('{"type":"live.hello.ok"}')
                    await received.put(json.loads(await websocket.recv()))
                    await received.put(await websocket.recv())
                    await websocket.wait_closed()

                capturer = SimpleNamespace(
                    probe_display_size=AsyncMock(return_value=(1280, 720)), stream_segment=failed_segment,
                )
                async with websockets.serve(backend, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]
                    config = replace(agent_config(), backend_ws_url=f"ws://127.0.0.1:{port}/core/ws")
                    raw = SimpleNamespace(capture_raw=AsyncMock(return_value=raw_frame()))
                    agent = CoreAgent(config, raw_live_capturer=raw, h264_live_capturer=capturer)
                    with self.assertLogs(agent.logger, level="WARNING") as logs:
                        await agent._start_live_stream({**self.payload(), "codec": "h264", "compression_mode": compression_mode})
                        try:
                            self.assertEqual((await asyncio.wait_for(received.get(), 1))["session_id"], "session")
                            self.assertEqual(await asyncio.wait_for(received.get(), 1),
                                             {"type": "live.meta", "capture_mode": "raw", "codec": "jpeg"})
                            self.assertTrue((await asyncio.wait_for(received.get(), 1)).startswith(signature))
                        finally:
                            await agent._stop_live_stream("session")
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn("switching to JPEG", logs.output[0])

    async def test_h264_after_first_frame_stops_after_two_failed_segments(self):
        opened = 0

        async def segment(*args, **kwargs):
            nonlocal opened
            opened += 1
            if opened == 1:
                yield IDR_AU
            else:
                raise AdbH264CaptureError("recorder stopped")

        capturer = SimpleNamespace(probe_display_size=AsyncMock(return_value=(1280, 720)), stream_segment=segment)
        agent = CoreAgent(agent_config(), h264_live_capturer=capturer)
        websocket = SimpleNamespace(send=AsyncMock())
        with self.assertLogs(agent.logger, level="WARNING"):
            self.assertTrue(await asyncio.wait_for(
                agent._send_live_h264_frames(websocket.send, capturer, 1, 480, {}, asyncio.Event()), 1,
            ))
        self.assertEqual(opened, 3)
        self.assertEqual(json.loads(websocket.send.await_args.args[0]), {"type": "live.error", "error": "recorder stopped"})

    def test_h264_capabilities_with_test_mode_fake_and_later_replaced_commands(self):
        self.assertNotIn("live_stream_codecs", CoreAgent(agent_config(), test_mode=True)._capabilities())
        with patch("run_core_agent.LDPlayerCommandAPI", return_value=AsyncMock(spec=LDPlayerCommandAPI)):
            agent = CoreAgent(agent_config())
            self.assertEqual(agent._capabilities()["live_stream_codecs"], ["jpeg"])
            self.assertIsNone(agent.h264_live_capturer)
            agent = CoreAgent(agent_config(), h264_live_capturer=AdbH264StreamCapturer())
            self.assertIsNone(agent._active_h264_capturer())
        agent = CoreAgent(agent_config())
        self.assertEqual(agent._capabilities()["live_stream_codecs"], ["h264", "jpeg"])
        agent.commands = AsyncMock(spec=LDPlayerCommandAPI)
        self.assertIsNone(agent._active_h264_capturer())
        self.assertEqual(agent._capabilities()["live_stream_codecs"], ["jpeg"])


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
                    while True:
                        outgoing = viewer.receive()
                        if outgoing.get("bytes") is not None:
                            frame = outgoing["bytes"]
                            break
                        status = outgoing["text"]
                        self.assertEqual(json.loads(status)["type"], "status")
                    self.assertEqual(cv2.imdecode(np.frombuffer(frame, dtype=np.uint8), cv2.IMREAD_COLOR).shape[:2], (48, 96))
                    status = json.loads(status)["payload"]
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
            self.assertFalse(status["input_supported"])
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

    async def start(self, core, node, *, codec="jpeg"):
        return (await api.start_live_preview(api.LivePreviewRequest(
            core_id=core.id, node_id=node.node_id, preferred_codec=codec,
        )))["session_id"]

    async def connect_core(self, core, node, session_id):
        source, incoming = self.socket({
            "type": "live.hello", "core_id": core.id, "token": core.token, "session_id": session_id,
        })
        hello = asyncio.Event()
        source.send_json.side_effect = lambda _: hello.set()
        handling = asyncio.create_task(api.core_live_stream(source, core.id, node.node_id))
        await asyncio.wait_for(hello.wait(), 1)
        return source, incoming, handling

    @asynccontextmanager
    async def live_viewer(self, session_id):
        viewer, incoming = self.socket({"type": "auth", "token": "viewer-token"})
        outgoing = asyncio.Queue()
        viewer.send_json.side_effect = outgoing.put_nowait
        task = asyncio.create_task(api.viewer_live_stream(viewer, session_id))
        try:
            self.assertEqual((await asyncio.wait_for(outgoing.get(), 1))["type"], "status")
            yield viewer, incoming, outgoing, task
        finally:
            incoming.put_nowait({"type": "websocket.disconnect"})
            await asyncio.wait_for(task, 2)

    async def test_live_input_round_trip_over_both_websockets_with_validation_and_rate_limit(self):
        adb = SimpleNamespace(
            capture_raw=AsyncMock(return_value=raw_frame()), input_tap=AsyncMock(),
            input_swipe=AsyncMock(), input_keyevent=AsyncMock(), input_text=AsyncMock(),
            switch_app=AsyncMock(), control_script=AsyncMock(),
        )
        now = 100.0
        app = FastAPI()
        app.include_router(api.router)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            listener.listen()
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical", ws="websockets-sansio"))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(6):
                    while not server.started:
                        await asyncio.sleep(0.01)
                    base = f"ws://127.0.0.1:{port}"
                    config = replace(agent_config(), backend_ws_url=f"{base}/core/ws")
                    agent = CoreAgent(config, raw_live_capturer=adb)
                    with (
                        backend_fixture(capabilities=agent._capabilities()) as (core, node, control),
                        patch.object(api, "time", SimpleNamespace(monotonic=lambda: now)),
                    ):
                        agent.config = replace(agent.config, core_id=core.id, token=core.token)
                        status = await api.start_live_preview(api.LivePreviewRequest(core_id=core.id, node_id=node.node_id, max_edge=4))
                        self.assertTrue(status["input_supported"])
                        self.assertTrue(status["input_text_supported"])
                        await agent._start_live_stream(control.websocket.send_json.await_args.args[0]["payload"])
                        try:
                            async with websockets.connect(base + status["stream_url"]) as viewer:
                                await viewer.send('{"type":"auth","token":"viewer-token"}')
                                ws_status = json.loads(await viewer.recv())["payload"]
                                self.assertTrue(ws_status["input_supported"])
                                self.assertTrue(ws_status["input_text_supported"])
                                while isinstance(frame := await viewer.recv(), str):
                                    self.assertEqual(json.loads(frame)["type"], "status")
                                self.assertEqual(cv2.imdecode(np.frombuffer(frame, dtype=np.uint8), cv2.IMREAD_COLOR).shape[:2], (2, 4))

                                async def send_input(**payload):
                                    await viewer.send(json.dumps({"type": "input", **payload}))
                                    while True:
                                        message = await viewer.recv()
                                        if isinstance(message, str) and (ack := json.loads(message))["type"] == "input.ack":
                                            return ack

                                self.assertEqual(await send_input(id=1, action="tap", x=0.5, y=1, node_id=999, frame_width=80, frame_height=40),
                                                 {"type": "input.ack", "id": 1, "action": "tap", "ok": True, "x": 4, "y": 3})
                                self.assertEqual(await send_input(id=2, action="swipe", x1=0, y1=1, x2=1, y2=0),
                                                 {"type": "input.ack", "id": 2, "action": "swipe", "ok": True, "x": 7, "y": 0})
                                self.assertEqual(await send_input(action="key", key="home"),
                                                 {"type": "input.ack", "action": "key", "ok": True, "key": "home"})
                                self.assertEqual(await send_input(action="key", key="app_switch"),
                                                 {"type": "input.ack", "action": "key", "ok": True, "key": "app_switch"})
                                self.assertEqual(await send_input(action="switch_app", target="executor"),
                                                 {"type": "input.ack", "action": "switch_app", "ok": True, "target": "executor"})
                                self.assertEqual(await send_input(action="script", command="stop"),
                                                 {"type": "input.ack", "action": "script", "ok": True, "command": "stop"})
                                for fw, fh in ((40, 80), (60, 40), (40, 40)):
                                    ack = await send_input(action="tap", x=0.5, y=0.5, frame_width=fw, frame_height=fh)
                                    self.assertEqual((ack["ok"], ack["error"]), (False, "画面方向或分辨率已变化，请重试"))
                                adb.input_tap.assert_awaited_once_with(node.node_id, 4, 3)
                                adb.input_swipe.assert_awaited_once_with(node.node_id, 0, 3, 7, 0, 200)
                                self.assertEqual(adb.input_keyevent.await_count, 2)
                                adb.switch_app.assert_awaited_once_with(
                                    node.node_id, "com.xxexecutor.app", "com.xxexecutor.app/com.xxexecutor.ui.MainActivity",
                                )
                                adb.control_script.assert_awaited_once_with(node.node_id, "com.xxexecutor.app", "stop")

                                invalid = (
                                    {"action": "tap", "x": 1.01, "y": 0}, {"action": "tap", "x": True, "y": 0},
                                    {"action": "tap", "x": float("nan"), "y": 0},
                                    {"action": "tap", "x": 0, "y": float("inf")}, {"action": "text"},
                                    *({"action": "text", "text": item} for item in ("", "中", "x" * 257, "a\tb", 123)),
                                    {"action": "swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "duration_ms": 2001},
                                    {"action": "key", "key": "power"}, {"action": "key", "key": "back", "id": True},
                                    {"action": "switch_app", "target": "settings"},
                                    {"action": "script", "command": "kill"},
                                    {"action": "tap", "x": 0, "y": 0, "frame_width": 10},
                                    {"action": "tap", "x": 0, "y": 0, "frame_width": True, "frame_height": 10},
                                    {"action": "swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "frame_width": 10, "frame_height": 4097},
                                )
                                for payload in invalid:
                                    with self.subTest(payload=payload):
                                        ack = await send_input(**payload)
                                        self.assertEqual((ack["ok"], ack["error"]), (False, "invalid input payload"))
                                for input_id in range(10, 13):
                                    self.assertTrue((await send_input(id=input_id, action="key", key="back"))["ok"])
                                self.assertEqual(await send_input(id=13, action="key", key="back"), {
                                    "type": "input.ack", "id": 13, "action": "key", "ok": False, "error": "操作过于频繁",
                                })
                                self.assertEqual(adb.input_keyevent.await_count, 5)
                                now += 1.0
                                self.assertTrue((await send_input(id=14, action="key", key="back"))["ok"])
                                self.assertEqual(adb.input_keyevent.await_count, 6)
                                for key in ("enter", "del", "tab"):
                                    self.assertEqual(await send_input(action="key", key=key),
                                                     {"type": "input.ack", "action": "key", "ok": True, "key": key})
                                self.assertEqual([call.args[1] for call in adb.input_keyevent.await_args_list[-3:]],
                                                 ["enter", "del", "tab"])
                                secret = " " + "private ' \" $ &" * 17
                                self.assertEqual(len(secret), 256)
                                self.assertEqual(await send_input(id=15, action="text", text=secret),
                                                 {"type": "input.ack", "id": 15, "action": "text", "ok": True})
                                adb.input_text.assert_awaited_once_with(node.node_id, secret)

                                for error in (AdbRawCaptureError(secret), RuntimeError(secret)):
                                    adb.input_text.side_effect = error
                                    with self.assertLogs(agent.logger, level="WARNING") as logs:
                                        ack = await send_input(action="text", text=secret)
                                    self.assertEqual(ack, {"type": "input.ack", "action": "text", "ok": False,
                                                           "error": "客机键盘文本输入失败"})
                                    self.assertNotIn(secret.strip()[:15], "\n".join(logs.output))
                        finally:
                            await agent._stop_live_stream()
                            await api._stop_live_session(status["session_id"], "closed")
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, 3)

    async def test_live_input_checks_capability_and_completed_core_hello(self):
        for capability in (False, True, "true", 1):
            caps = {"live_stream": "ws", "live_input": capability}
            supported = capability is True
            with self.subTest(supported=supported), backend_fixture(capabilities=caps) as (core, node, _):
                session_id = await self.start(core, node)
                session = api.live_session
                source, incoming = self.socket({
                    "type": "live.hello", "core_id": core.id, "token": core.token, "session_id": session_id,
                })
                sending, finish = asyncio.Event(), asyncio.Event()

                async def hold_hello(_):
                    sending.set()
                    await finish.wait()

                source.send_json.side_effect = hold_hello
                source_task = asyncio.create_task(api.core_live_stream(source, core.id, node.node_id))
                try:
                    await asyncio.wait_for(sending.wait(), 1)
                    self.assertFalse(session["core_ws_ready"])
                    async with self.live_viewer(session_id) as (_, viewer_in, viewer_out, _):
                        viewer_in.put_nowait({"type": "websocket.receive", "text": '{"type":"input","action":"tap","x":0,"y":0}'})
                        self.assertEqual(await asyncio.wait_for(viewer_out.get(), 1), {
                            "type": "input.ack", "action": "tap", "ok": False,
                            "error": "发送操控指令失败" if supported else "当前连接不支持实时操控",
                        })
                        self.assertFalse(api._live_session_status(session)["input_text_supported"])
                        viewer_in.put_nowait({"type": "websocket.receive",
                                               "text": '{"type":"input","action":"text","text":"hello"}'})
                        self.assertEqual(await asyncio.wait_for(viewer_out.get(), 1), {
                            "type": "input.ack", "action": "text", "ok": False,
                            "error": "当前连接不支持键盘文本输入" if supported else "当前连接不支持实时操控",
                        })
                        source.send_json.assert_awaited_once_with({"type": "live.hello.ok"})
                finally:
                    finish.set()
                    incoming.put_nowait({"type": "websocket.disconnect"})
                    await asyncio.wait_for(source_task, 2)
                self.assertFalse(session["core_ws_ready"])

    def test_text_ack_drops_unexpected_fields_and_error_details(self):
        raw = {"id": 7, "action": "text", "text": "private user input", "x": 99, "y": 10}
        self.assertEqual(api._sanitize_live_input_ack({**raw, "ok": True}),
                         {"id": 7, "action": "text", "ok": True})
        self.assertEqual(api._sanitize_live_input_ack({**raw, "ok": False, "error": raw["text"]}),
                         {"id": 7, "action": "text", "ok": False, "error": "客机键盘文本输入失败"})

    async def test_live_input_replacement_and_logout_drop_stale_messages_and_acks(self):
        caps = {"live_stream": "ws", "live_input": True}
        with backend_fixture(capabilities=caps) as (core, node, _):
            session_id = await self.start(core, node)
            session = api.live_session
            source, core_in, source_task = await self.connect_core(core, node, session_id)
            forwarded = asyncio.Queue()
            source.send_json.side_effect = forwarded.put_nowait
            lock = session["core_ws_send_lock"]

            def key_input(incoming, input_id):
                incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({
                    "type": "input", "id": input_id, "action": "key", "key": "back",
                })})

            def core_ack(request, **extra):
                core_in.put_nowait({"type": "websocket.receive", "text": json.dumps({
                    "type": "live.input.ack", "id": request["id"], "viewer_gen": request["viewer_gen"],
                    "action": "key", "ok": True, "key": "back", **extra,
                })})

            try:
                async with self.live_viewer(session_id) as (_, old_in, _, old_task):
                    key_input(old_in, 1)
                    first = await asyncio.wait_for(forwarded.get(), 1)
                    self.assertEqual(first["viewer_gen"], 1)

                    current, current_in = self.socket({"type": "auth", "token": "viewer-token"})
                    new_status, new_out = asyncio.Event(), asyncio.Queue()

                    async def viewer_send(message):
                        if message["type"] == "status":
                            new_status.set()
                        else:
                            new_out.put_nowait(message)

                    current.send_json.side_effect = viewer_send
                    async with lock:
                        key_input(old_in, 2)
                        await asyncio.sleep(0)
                        self.assertEqual(len(session["input_rate_timestamps"]), 2)
                        current_task = asyncio.create_task(api.viewer_live_stream(current, session_id))
                    await asyncio.wait_for(new_status.wait(), 1)
                    try:
                        await asyncio.wait_for(old_task, 1)
                        self.assertEqual(await asyncio.wait_for(forwarded.get(), 1), {
                            "type": "live.viewer_gen", "session_id": session_id, "viewer_gen": 2,
                        })
                        self.assertTrue(forwarded.empty())
                        core_ack(first)
                        # Reusing the id is safe: the previous Viewer used the same id and token.
                        key_input(current_in, 1)
                        fresh = await asyncio.wait_for(forwarded.get(), 1)
                        self.assertEqual(fresh["viewer_gen"], 2)
                        core_ack(fresh, key="home", x=123, extra="discarded")
                        self.assertEqual(await asyncio.wait_for(new_out.get(), 1), {
                            "type": "input.ack", "id": 1, "action": "key", "ok": True, "key": "home",
                        })
                        self.assertTrue(new_out.empty())

                        async with lock:
                            key_input(current_in, 3)
                            await asyncio.sleep(0)
                            self.assertEqual(len(session["input_rate_timestamps"]), 4)
                            await api.logout(api.SessionRequest(token="viewer-token"))
                            core_ack(fresh)
                        await asyncio.wait_for(current_task, 2)
                        current.close.assert_awaited_once_with(code=1008)
                        self.assertTrue(forwarded.empty())
                        self.assertTrue(new_out.empty())
                        self.assertFalse(session["viewer_input_acks"])
                    finally:
                        current_in.put_nowait({"type": "websocket.disconnect"})
                        await asyncio.wait_for(current_task, 2)
            finally:
                core_in.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(source_task, 2)

    async def test_live_input_send_failure_and_ack_do_not_refresh_frame_watchdog(self):
        caps = {"live_stream": "ws", "live_input": True, "live_input_text": True}
        with backend_fixture(capabilities=caps) as (core, node, _), patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 0.05):
            session_id = await self.start(core, node)
            session = api.live_session
            source, core_in, source_task = await self.connect_core(core, node, session_id)
            forwarded = asyncio.Queue()

            def forward(payload):
                if payload["id"] == 1:
                    raise OSError(payload["text"])
                forwarded.put_nowait(payload)

            source.send_json.side_effect = forward
            try:
                await self.push_live(session, core_in, preview_jpeg(5))
                watchdog = api.live_lease_task
                async with self.live_viewer(session_id) as (_, viewer_in, viewer_out, _):
                    with patch.object(api.log, "warning") as warning:
                        viewer_in.put_nowait({"type": "websocket.receive",
                                               "text": '{"type":"input","id":1,"action":"text","text":"private input"}'})
                        self.assertEqual(await asyncio.wait_for(viewer_out.get(), 1), {
                            "type": "input.ack", "id": 1, "action": "text", "ok": False, "error": "发送操控指令失败",
                        })
                        warning.assert_called_once()
                        self.assertNotIn("private input", repr(warning.call_args))
                    viewer_in.put_nowait({"type": "websocket.receive", "text": '{"type":"input","id":2,"action":"key","key":"home"}'})
                    request = await asyncio.wait_for(forwarded.get(), 1)
                    activity = datetime.now() - timedelta(seconds=19)
                    session["last_activity_at"] = activity
                    session["frame_timestamps"][0] -= 3.0  # A status read must not mutate the prior sample.
                    frame_timestamps = tuple(session["frame_timestamps"])
                    self.assertEqual(api._live_session_status(session)["fps"], 0.0)
                    error = "x" * 300
                    core_in.put_nowait({"type": "websocket.receive", "text": json.dumps({
                        "type": "live.input.ack", "id": request["id"], "viewer_gen": request["viewer_gen"],
                        "action": "key", "ok": False, "error": error, "x": 42,
                    })})
                    self.assertEqual(await asyncio.wait_for(viewer_out.get(), 1), {
                        "type": "input.ack", "id": 2, "action": "key", "ok": False, "error": error[:256],
                    })
                    self.assertEqual((session["last_activity_at"], session["frame_version"]), (activity, 1))
                    self.assertEqual(api._live_session_status(session)["fps"], 0.0)
                    self.assertEqual(tuple(session["frame_timestamps"]), frame_timestamps)
                    session["last_activity_at"] -= timedelta(seconds=2)
                    await asyncio.wait_for(watchdog, 1)
                    self.assertEqual(session["ended_reason"], "frame_timeout")
            finally:
                core_in.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(source_task, 2)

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
                "type": "live.heartbeat", "capture_mode": "host_shm", "width": 8, "height": 4, "skipped_static": True,
            })})
            await asyncio.wait_for(session["frame_event"].wait(), 1)
            self.assertEqual(session["frame_version"], 1)
            self.assertGreater(session["last_activity_at"], near_timeout)
            self.assertEqual(api._live_session_status()["capture_mode"], "host_shm")
            activity = session["last_activity_at"]
            session["frame_event"].clear()
            incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"live.error","error":"failed"}'})
            await asyncio.wait_for(session["frame_event"].wait(), 1)
            self.assertEqual(session["last_activity_at"], activity)
            incoming.put_nowait({"type": "websocket.disconnect"})
            await asyncio.wait_for(handling, 1)
            self.assertEqual(session["ended_reason"], "core_stream_closed")

    async def test_poll_watchdog_releases_lease_on_repeated_soft_failures(self):
        for sent_frame in (False, True):
            with (
                self.subTest(sent_frame=sent_frame),
                backend_fixture(capabilities={}) as (core, node, _),
                patch.object(api, "LIVE_PREVIEW_REFRESH_SECONDS", 0.01),
                patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 0.01),
            ):
                failed_twice = asyncio.Event()
                captures = 0

                async def capture(_node_id, capture_id, **_kwargs):
                    nonlocal captures
                    captures += 1
                    if sent_frame and captures == 1:
                        api.pending_preview_captures[capture_id]["future"].set_result(preview_jpeg(20))
                        return {"uploaded": True}
                    if captures >= 3:
                        failed_twice.set()
                    return {"uploaded": False}

                with patch.object(api.remote_commands, "capture_live_preview", side_effect=capture):
                    await self.start(core, node)
                    session = api.live_session
                    await asyncio.wait_for(failed_twice.wait(), 1)
                    self.assertEqual(session["frame_version"], int(sent_frame))
                    deadline_field = "last_activity_at" if sent_frame else "started_at"
                    session[deadline_field] = datetime.now() - timedelta(seconds=11)
                    self.assertFalse(api._live_stop_condition_still_applies("frame_timeout", session))
                    session[deadline_field] -= timedelta(seconds=10)
                    await asyncio.wait_for(api.live_lease_task, 1)
                    self.assertEqual(session["ended_reason"], "frame_timeout")
                    self.assertIsNone(api.live_session)

    async def test_control_start_failure_releases_preview(self):
        with backend_fixture() as (core, node, connection):
            connection.websocket.send_json.side_effect = RuntimeError("closed")
            with self.assertRaises(api.HTTPException) as failure:
                await self.start(core, node)
            self.assertEqual(failure.exception.status_code, 502)
            self.assertIsNone(api.live_session)
            self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_core_offline")

    @staticmethod
    async def push_live(session, incoming, *messages):
        session["frame_event"].clear()
        for message in messages:
            field = {"bytes": message} if isinstance(message, bytes) else {"text": json.dumps(message)}
            incoming.put_nowait({"type": "websocket.receive", **field})
        await asyncio.wait_for(session["frame_event"].wait(), 1)

    @staticmethod
    def h264_viewer(session):
        received = asyncio.Queue()
        viewer = AsyncMock()
        viewer.send_json.side_effect = received.put_nowait
        viewer.send_bytes.side_effect = received.put_nowait
        session["viewer_ws"] = viewer
        session["frame_event"].set()
        return viewer, received, asyncio.create_task(api._send_live_viewer(viewer, session, "viewer-token"))

    async def test_h264_negotiation_status_before_fragments_late_join_and_jpeg_fallback(self):
        caps = {"live_stream": "ws", "live_stream_codecs": ["h264", "jpeg"]}
        for capabilities, request_codec in ((caps, None), ({"live_stream": "ws"}, "h264")):
            with self.subTest(capabilities=capabilities), backend_fixture(capabilities=capabilities) as (core, node, control):
                body = {"core_id": core.id, "node_id": node.node_id}
                if request_codec:
                    body["preferred_codec"] = request_codec
                status = await api.start_live_preview(api.LivePreviewRequest(**body))
                self.assertEqual((status["codec"], status["codec_mime"]), ("jpeg", None))
                self.assertNotIn("codec", control.websocket.send_json.await_args.args[0]["payload"])
                await api._stop_live_session(status["session_id"], "closed")

        with backend_fixture(capabilities=caps) as (core, node, control):
            session_id = await self.start(core, node, codec="h264")
            session = api.live_session
            self.assertEqual(control.websocket.send_json.await_args.args[0]["payload"]["codec"], "h264")
            with self.assertRaises(api.HTTPException) as conflict:
                await api.get_live_preview_frame(session_id)
            self.assertEqual((conflict.exception.status_code, conflict.exception.detail), (409, "live session uses h264 stream"))
            _, incoming, source_task = await self.connect_core(core, node, session_id)
            _, received, viewer_task = self.h264_viewer(session)
            late_task = None

            async def receive_media(queue):
                status = None
                while True:
                    message = await asyncio.wait_for(queue.get(), 1)
                    if isinstance(message, bytes):
                        return status, message
                    status = message["payload"]

            try:
                initial_status = (await asyncio.wait_for(received.get(), 1))["payload"]
                self.assertEqual((initial_status["codec"], initial_status["codec_mime"]), ("h264", None))
                mime = 'video/mp4; codecs="avc1.42c015"'
                meta = {"type": "live.meta", "capture_mode": "h264", "codec": "h264",
                        "codec_mime": mime, "width": 480, "height": 270}
                init, muxer = live_fragments()
                idr = live_media(muxer, IDR_AU)
                await self.push_live(session, incoming, meta, init, idr)
                status, packet = await receive_media(received)
                self.assertEqual((status["codec"], status["codec_mime"], status["width"], status["height"]),
                                 ("h264", mime, 480, 270))
                self.assertEqual(packet, init)
                self.assertEqual(await receive_media(received), (None, idr))
                for au in (DELTA_AU, IDR_AU, DELTA_AU):
                    packet = live_media(muxer, au)
                    await self.push_live(session, incoming, packet)
                    _, delivered = await receive_media(received)
                    self.assertEqual(packet, delivered)

                _, received_late, late_task = self.h264_viewer(session)
                status, packet = await receive_media(received_late)
                self.assertEqual((status["codec_mime"], packet), (mime, init))
                self.assertEqual([parse_ldmp_packet((await receive_media(received_late))[1]).seq for _ in range(2)], [3, 4])

                # A new SPS changes the status and replaces the previously queued generation.
                gen, new_mime, width, height, init_bytes = muxer.update_init(SPS_960, PPS)
                new_init = pack_ldmp_packet(LDMP_INIT, gen, 0, init_bytes)
                new_idr = live_media(muxer, replace(IDR_AU, sps=SPS_960))
                new_meta = {**meta, "codec_mime": new_mime, "width": width, "height": height}
                await self.push_live(session, incoming, new_meta, new_init, new_idr)
                status, packet = await receive_media(received_late)
                self.assertEqual((status["codec_mime"], status["width"], packet), (new_mime, 960, new_init))
                self.assertEqual(await receive_media(received_late), (None, new_idr))
                self.assertEqual(tuple(chunk[0] for chunk in session["fmp4_chunks"]), (5,))

                jpg = preview_jpeg(10)
                await self.push_live(session, incoming, {"type": "live.meta", "codec": "jpeg", "capture_mode": "host_shm"}, jpg)
                status, packet = await receive_media(received_late)
                self.assertEqual((status["codec"], status["codec_mime"], packet), ("jpeg", None, jpg))
                self.assertEqual(session["capture_mode"], "host_shm")
                self.assertEqual((session["fmp4_init"], session["fmp4_init_gen"], session["fmp4_bytes"]), (None, 0, 0))
                self.assertFalse(session["fmp4_chunks"])
                self.assertEqual((await api.get_live_preview_frame(session_id)).body, jpg)
            finally:
                incoming.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(source_task, 2)
                await asyncio.wait_for(viewer_task, 2)
                if late_task is not None:
                    await asyncio.wait_for(late_task, 2)

    async def test_h264_overflow_caps_count_and_bytes_and_merges_late_viewer_keyframe_requests(self):
        caps = {"live_stream": "ws", "live_stream_codecs": ["h264"]}
        with backend_fixture(capabilities=caps) as (core, node, control):
            session_id = await self.start(core, node, codec="h264")
            session = api.live_session
            _, incoming, source_task = await self.connect_core(core, node, session_id)
            viewers = []
            signal = asyncio.Event()
            control.websocket.send_json.side_effect = lambda _: signal.set()
            init, muxer = live_fragments()
            try:
                await self.push_live(session, incoming, init, live_media(muxer, IDR_AU),
                                     *(live_media(muxer, DELTA_AU) for _ in range(120)))
                self.assertEqual(len(session["fmp4_chunks"]), 120)
                self.assertEqual(session["fmp4_chunks"][0][:2], (2, False))
                arbitrary_top_box = struct.pack(">I4s", 1024 * 1024, b"free") + b"\0" * (1024 * 1024 - 8)
                await self.push_live(session, incoming, *(live_media(muxer, DELTA_AU) + arbitrary_top_box for _ in range(4)))
                self.assertEqual(session["fmp4_bytes"], sum(len(chunk[3]) for chunk in session["fmp4_chunks"]))
                self.assertLessEqual(session["fmp4_bytes"], 4 * 1024 * 1024)
                self.assertLess(len(session["fmp4_chunks"]), 120)

                first, _, first_task = self.h264_viewer(session)
                viewers.append(first_task)
                await asyncio.wait_for(signal.wait(), 1)
                first.send_bytes.assert_not_called()
                self.assertEqual(control.websocket.send_json.await_args.args[0], {
                    "type": "live.keyframe", "payload": {"session_id": session_id},
                })
                _, received, late_task = self.h264_viewer(session)
                viewers.append(late_task)
                await asyncio.wait_for(received.get(), 1)
                gained = [live_media(muxer, au) for au in (IDR_AU, DELTA_AU)]
                await self.push_live(session, incoming, *gained)
                observed = []
                while len(observed) < 3:
                    if isinstance(message := await asyncio.wait_for(received.get(), 1), bytes):
                        observed.append(message)
                self.assertEqual(observed, [init, *gained])
                self.assertEqual(sum(call.args[0]["type"] == "live.keyframe" for call in control.websocket.send_json.await_args_list), 1)
            finally:
                incoming.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(source_task, 2)
                await asyncio.wait_for(asyncio.gather(*viewers), 2)

    async def test_h264_slow_viewer_does_not_send_orphan_deltas_and_closes_without_idr(self):
        caps = {"live_stream": "ws", "live_stream_codecs": ["h264"]}
        with (
            backend_fixture(capabilities=caps) as (core, node, control),
            patch.object(api, "LIVE_FMP4_MAX_CHUNKS", 3),
            patch.object(api, "LIVE_KEYFRAME_WAIT_SECONDS", 0.1),
        ):
            session_id = await self.start(core, node, codec="h264")
            session = api.live_session
            _, incoming, source_task = await self.connect_core(core, node, session_id)
            init, muxer = live_fragments()
            viewer, received, viewer_task = self.h264_viewer(session)
            entered, release = asyncio.Event(), asyncio.Event()
            idr, held = (live_media(muxer, au) for au in (IDR_AU, DELTA_AU))

            async def send(packet):
                if packet == held:
                    entered.set()
                    await release.wait()
                received.put_nowait(packet)

            viewer.send_bytes.side_effect = send
            try:
                await self.push_live(session, incoming, init, idr, held)
                await asyncio.wait_for(entered.wait(), 1)
                await self.push_live(session, incoming, *(live_media(muxer, DELTA_AU) for _ in range(4)))
                release.set()
                await asyncio.wait_for(viewer_task, 1)
                self.assertEqual([c.args[0] for c in viewer.send_bytes.await_args_list], [init, idr, held])
                viewer.close.assert_awaited_once_with(code=1000)
                self.assertIs(api.live_session, session)
                self.assertEqual(control.websocket.send_json.await_args.args[0]["type"], "live.keyframe")
            finally:
                release.set()
                incoming.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(source_task, 2)
                await asyncio.wait_for(viewer_task, 2)

    async def test_h264_generation_needs_retained_idr_before_deltas_and_heartbeats_keep_it_alive(self):
        caps = {"live_stream": "ws", "live_stream_codecs": ["h264"]}
        with backend_fixture(capabilities=caps) as (core, node, control):
            session_id = await self.start(core, node, codec="h264")
            control.websocket.send_json.reset_mock()
            session = api.live_session
            _, incoming, source_task = await self.connect_core(core, node, session_id)
            viewer, outgoing, viewer_task = self.h264_viewer(session)
            init, muxer = live_fragments()
            stats = dict(type="live.stats", capture_ms=0, encode_ms=0, send_ms=0, avg_kb=0, captured=0, sent=0, skipped_static=0)
            heartbeat = {"type": "live.heartbeat", "capture_mode": "h264"}
            try:
                await self.push_live(session, incoming, init, live_media(muxer, DELTA_AU), heartbeat, stats)
                self.assertEqual(session["frame_version"], 0)
                self.assertIsNone(session["last_activity_at"])
                self.assertFalse(session["fmp4_chunks"])
                self.assertFalse(session["fmp4_gen_ready"])
                first_idr = live_media(muxer, IDR_AU)
                await self.push_live(session, incoming, first_idr)
                output = [await asyncio.wait_for(outgoing.get(), 1) for _ in range(3)]
                while sum(isinstance(item, bytes) for item in output) < 2:
                    output.append(await asyncio.wait_for(outgoing.get(), 1))
                self.assertEqual([item for item in output if isinstance(item, bytes)], [init, first_idr])
                self.assertTrue(session["fmp4_gen_ready"])
                control.websocket.send_json.assert_not_awaited()
                self.assertEqual(viewer.send_bytes.await_count, 2)

                generation, _, _, _, init_data = muxer.update_init(SPS_960, PPS)
                next_init = pack_ldmp_packet(LDMP_INIT, generation, 0, init_data)
                activity = datetime.now() - timedelta(seconds=19)
                session["last_activity_at"] = activity
                box_size = api.LIVE_FMP4_MAX_BYTES
                oversized_idr = live_media(muxer, replace(IDR_AU, sps=SPS_960)) + struct.pack(">I4s", box_size, b"free") + bytes(box_size - 8)
                await self.push_live(
                    session, incoming, next_init, oversized_idr, live_media(muxer, replace(DELTA_AU, sps=SPS_960)), heartbeat, stats,
                )
                self.assertIn("buffer byte limit", session["last_error"])
                self.assertEqual((session["last_activity_at"], session["frame_version"]), (activity, 1))
                self.assertFalse(session["fmp4_gen_ready"])
                self.assertFalse(session["fmp4_chunks"])
                self.assertEqual(session["fmp4_bytes"], 0)

                # An empty generation requests an IDR after the grace period.
                asked = asyncio.Event()
                control.websocket.send_json.side_effect = lambda _: asked.set()
                await asyncio.wait_for(asked.wait(), 1.0)
                self.assertEqual(control.websocket.send_json.await_args.args[0]["type"], "live.keyframe")
                await self.push_live(session, incoming, live_media(muxer, replace(IDR_AU, sps=SPS_960)))
                self.assertTrue(session["fmp4_gen_ready"])
                self.assertEqual(session["frame_version"], 2)
                session["last_activity_at"] = activity
                await self.push_live(session, incoming, heartbeat)
                self.assertGreater(session["last_activity_at"], activity)
            finally:
                incoming.put_nowait({"type": "websocket.disconnect"})
                await asyncio.wait_for(asyncio.gather(source_task, viewer_task), 2)

    async def test_h264_invalid_packets_do_not_refresh_activity_and_stale_core_cannot_publish(self):
        caps = {"live_stream": "ws", "live_stream_codecs": ["h264"]}
        with backend_fixture(capabilities=caps) as (core, node, original):
            session_id = await self.start(core, node, codec="h264")
            session = api.live_session
            _, incoming, source_task = await self.connect_core(core, node, session_id)
            init, muxer = live_fragments()
            idr = live_media(muxer, IDR_AU)
            await self.push_live(session, incoming, init)
            self.assertIsNone(session["last_activity_at"])
            self.assertEqual(session["frame_version"], 0)
            await self.push_live(session, incoming, idr)
            activity = session["last_activity_at"]
            with patch.object(api, "PREVIEW_UPLOAD_MAX_BYTES", 1024):
                for invalid in (idr[:-1], idr + b"\0" * 1024, idr, idr[:5] + b"\0\x02" + idr[7:]):
                    await self.push_live(session, incoming, invalid)
                    self.assertIsNotNone(session["last_error"])
                    self.assertEqual((session["last_activity_at"], session["frame_version"]), (activity, 1))
            session["last_activity_at"] = datetime.now() - timedelta(seconds=19)
            await self.push_live(session, incoming, {"type": "live.heartbeat", "capture_mode": "h264"})
            self.assertGreaterEqual(session["last_activity_at"], activity)
            replacement = await api.core_registry.register(core.id, AsyncMock(), capabilities=caps)
            self.assertFalse(await api._handle_core_disconnect(core.id, original))
            await asyncio.wait_for(api.live_lease_task, 1)
            new_id = await self.start(core, node, codec="h264")
            current = api.live_session
            incoming.put_nowait({"type": "websocket.receive", "bytes": live_media(muxer, DELTA_AU)})
            await asyncio.wait_for(source_task, 1)
            self.assertIs(current["core_connection"], replacement)
            self.assertIs(api.live_session, current)
            self.assertEqual(current["frame_version"], 0)
            self.assertIsNone(current["last_activity_at"])
            await api._stop_live_session(new_id, "closed")

    def test_live_stats_only_accept_optional_non_negative_finite_bitrate(self):
        base = {"capture_ms": 0, "encode_ms": 0, "send_ms": 0.12, "captured": 24, "sent": 24, "skipped_static": 0, "avg_kb": 5.1}
        self.assertIsNone(api._sanitize_live_stream_stats(base)["bitrate_kb_s"])
        self.assertEqual(api._sanitize_live_stream_stats({**base, "bitrate_kb_s": 196.43})["bitrate_kb_s"], 196.4)
        self.assertEqual(api._sanitize_live_stream_stats({**base, "encode_lock_wait_ms": 12.34})["encode_lock_wait_ms"], 12.3)
        for invalid in (False, -1, float("nan"), float("inf"), 100001):
            self.assertIsNone(api._sanitize_live_stream_stats({**base, "bitrate_kb_s": invalid}))
            self.assertIsNone(api._sanitize_live_stream_stats({**base, "encode_lock_wait_ms": invalid}))
