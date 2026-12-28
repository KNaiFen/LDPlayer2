from __future__ import annotations

import asyncio
from copy import deepcopy
import io
import json
import logging
import struct
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from time import perf_counter, sleep
import weakref
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import cv2
import httpx
import numpy as np

from ldplayer2_core.config import EmulatorPaths, GlobalSettings, parse_screenshot_detection
from ldplayer2_core.config_recovery import (
    ConfigRecoveryError,
    corrupt_config_path,
    last_good_config_path,
    serialize_json,
)
from ldplayer2_core.detection import inspect_screenshot_images_detailed, inspect_screenshot_pair_detailed
from ldplayer2_core.image_hash import phash_image, read_screenshot_image
from ldplayer2_core.live_capture import AdbRawCaptureError, HostShmCaptureError
from ldplayer2_core.utils import CommandExecutionError
from run_core_agent import (
    CommandCancelledError,
    CoreAgent,
    CoreAgentConfig,
    core_agent_config_to_raw,
    load_core_agent_config_result,
    parse_core_agent_config,
)


def test_paths() -> EmulatorPaths:
    return EmulatorPaths(
        dnconsole="D:/LDPlayer/dnconsole.exe",
        ldconsole="D:/LDPlayer/ldconsole.exe",
        ldexe="D:/LDPlayer/ld.exe",
        adb="D:/LDPlayer/adb.exe",
        temp_folder="D:/LDPlayer/Temp",
        output_folder="D:/LDPlayer/Output",
        temp_screenshots="C:/Users/Core/Pictures/Temp_Screenshots",
    )


def test_global_settings(fps: int = 25) -> GlobalSettings:
    return GlobalSettings(fps=fps, audio=1, fastplay=1, cleanmode=1)


def test_config() -> CoreAgentConfig:
    return CoreAgentConfig(
        core_id="default",
        backend_ws_url="ws://127.0.0.1:8000/core/ws",
        backend_http_url="http://127.0.0.1:8000",
        token="token",
        ca_cert=None,
        paths=test_paths(),
        global_settings=test_global_settings(),
    )


def valid_core_agent_raw() -> dict[str, Any]:
    return core_agent_config_to_raw(test_config())


def detailed_test_frame() -> tuple[np.ndarray, bytes, bytes]:
    bgr = np.random.default_rng(42).integers(0, 256, (24, 48, 3), dtype=np.uint8)
    height, width = bgr.shape[:2]
    raw = struct.pack("<4I", width, height, 1, 0) + cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA).tobytes()
    return bgr, raw, cv2.imencode(".png", bgr)[1].tobytes()


class FakeCommands:
    def __init__(self) -> None:
        self.read_calls: list[str] = []
        self.dangerous_calls: list[str] = []
        self.paths = test_paths()
        self.global_settings = test_global_settings()

    async def get_running_list(self) -> list[int]:
        self.read_calls.append("get_running_list")
        return [1, 3]

    async def globalsetting(self) -> None:
        self.dangerous_calls.append("globalsetting")
        raise AssertionError("globalsetting must be skipped in test mode")

    async def launch(self, _node_id: int) -> None:
        self.dangerous_calls.append("launch")
        raise AssertionError("launch must be skipped in test mode")

    async def quit(self, _node_id: int) -> None:
        self.dangerous_calls.append("quit")
        raise AssertionError("quit must be skipped in test mode")

    async def quitall(self) -> None:
        self.dangerous_calls.append("quitall")
        raise AssertionError("quitall must be skipped in test mode")

    async def reboot(self, _node_id: int) -> None:
        self.dangerous_calls.append("reboot")
        raise AssertionError("reboot must be skipped in test mode")

    async def sort_window(self) -> None:
        self.dangerous_calls.append("sort_window")
        raise AssertionError("sort_window must be skipped in test mode")

    async def tap(self, _node_id: int, _x: int, _y: int) -> None:
        self.dangerous_calls.append("tap")
        raise AssertionError("tap must be skipped in test mode")

    async def start_app(self, _node_id: int, _package_name: str, _activity: str | None = None) -> None:
        self.dangerous_calls.append("start_app")
        raise AssertionError("start_app must be skipped in test mode")

    async def screencap_to_shared_pictures(self, _node_id: int, _screenshot_name: str) -> None:
        self.dangerous_calls.append("screenshot")
        raise AssertionError("screenshot must be skipped in test mode")

    async def move_shared_screenshot_to_temp(self, _screenshot_name: str) -> None:
        self.dangerous_calls.append("move_shared_screenshot_to_temp")
        raise AssertionError("screenshot move must be skipped in test mode")

    async def adb_restart(self) -> None:
        self.dangerous_calls.append("adb_restart")
        raise AssertionError("adb_restart must be skipped in test mode")

    async def delete_all_temp_files(self) -> None:
        self.dangerous_calls.append("delete_all_temp_files")
        raise AssertionError("delete_all_temp_files must be skipped in test mode")

    async def delete_number_temp_files(self, _target_number: str) -> None:
        self.dangerous_calls.append("delete_number_temp_files")
        raise AssertionError("delete_number_temp_files must be skipped in test mode")


class PreviewFakeCommands:
    def __init__(self, paths: EmulatorPaths) -> None:
        self.paths = paths
        self.global_settings = test_global_settings()

    async def screencap_to_shared_pictures(self, _node_id: int, _screenshot_name: str) -> str:
        return "ok"

    async def move_shared_screenshot_to_temp(self, screenshot_name: str) -> bool:
        Path(self.paths.temp_folder).mkdir(parents=True, exist_ok=True)
        image = np.zeros((2, 2, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode(".png", image)
        if not ok:
            raise AssertionError("failed to encode test png")
        (Path(self.paths.temp_folder) / f"{screenshot_name}.png").write_bytes(encoded.tobytes())
        return True


class FailingScreenshotCommands(PreviewFakeCommands):
    async def screencap_to_shared_pictures(self, _node_id: int, _screenshot_name: str) -> str:
        raise RuntimeError("screenshot command failed")


class LaunchFakeCommands:
    def __init__(self) -> None:
        self.paths = test_paths()
        self.global_settings = test_global_settings()
        self.calls: list[tuple[str, int]] = []

    async def launch(self, node_id: int) -> str:
        self.calls.append(("launch", node_id))
        return "launch-output"

    async def quit(self, node_id: int) -> str:
        self.calls.append(("quit", node_id))
        return "quit-output"

    async def quitall(self) -> str:
        self.calls.append(("quitall", -1))
        return "quitall-output"

    async def reboot(self, node_id: int) -> str:
        self.calls.append(("reboot", node_id))
        return "reboot-output"


class FakeAffinityController:
    def __init__(
        self,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
        current_pid: int | None = 90,
    ) -> None:
        self.result = result or {
            "status": "applied",
            "node_id": 1,
            "pid": 100,
            "cpu_index": 2,
            "mask": "0x4",
            "logical_processor_count": 16,
            "available_processor_count": 16,
            "warning_code": None,
            "message": None,
        }
        self.error = error
        self.current_pid = current_pid
        self.calls: list[tuple[int, str, int | None]] = []
        self.pid_calls: list[tuple[int, str]] = []

    async def current_vbox_pid(self, node_id: int, ldconsole_path: str) -> int | None:
        self.pid_calls.append((node_id, ldconsole_path))
        return self.current_pid

    async def apply_after_start(
        self,
        node_id: int,
        ldconsole_path: str,
        *,
        previous_pid: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append((node_id, ldconsole_path, previous_pid))
        if self.error is not None:
            raise self.error
        return {**self.result, "node_id": node_id}


class InspectionFrameContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = replace(test_paths(), temp_folder=str(self.root), temp_screenshots=str(self.root / "shared"))
        self.adb = SimpleNamespace(capture_raw=AsyncMock(side_effect=AdbRawCaptureError("offline", reason="adb_offline")),
                                   run_exec_output=AsyncMock(return_value="sf=10 display=ON"))
        self.agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=self.adb)
        self.agent.commands = PreviewFakeCommands(paths)
        self.agent._active_host_shm_capturer = Mock(return_value=None)
        self.agent._send_json = AsyncMock()
        self.agent._post_preview = Mock()
        self.agent._schedule_memory_pressure_sample = Mock()
        self.bgr, self.raw, self.png = detailed_test_frame()
        self.payload = {"node_id": 1, "screenshot_name": "now", "min_screenshot_bytes": 12}

    async def process(self, command):
        await self.agent._process_command_message(None, {
            "request_id": "random-req", "command": command, "payload": self.payload,
        })
        return self.agent._send_json.await_args.args[1]

    async def test_invalid_first_png_and_decode_failure_preserve_last_raw_and_age(self):
        agent = self.agent
        saved = ("good", self.bgr, len(self.raw), agent._timestamp(), perf_counter())
        agent._inspect_frame_cache[1] = saved
        self.payload["detection"] = {
            "regions": {"detail": [3, 2, 38, 21]},
            "rules": [{"id": "same", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}],
                       "action": {"type": "reboot"}}],
        }
        agent.commands.move_shared_screenshot_to_temp = AsyncMock(return_value=True)
        for prior in (None, "good"):
            for data in (b"", b"x" * 12, b"x" * 80, self.png[:34]):
                with self.subTest(prior=prior, size=len(data)):
                    (self.root / "now.png").write_bytes(data)
                    self.payload["previous_screenshot_name"] = prior
                    result = await self.process("screenshot_inspect")
                    self.assertTrue(result["ok"], result)
                    payload = result["payload"]
                    self.assertTrue(payload["moved_to_host"])
                    self.assertFalse(payload["frame_valid"])
                    self.assertEqual(payload["actions"], [])
                    self.assertEqual(payload["inspection"]["skipped_reason"], "invalid_screenshot")
                    self.assertEqual(payload["inspection"]["details"]["capture_details"]["png_host_bytes"], len(data))
                    self.assertEqual(agent.last_screenshot_status["reason_code"], "invalid_frame")
                    self.assertIs(agent._inspect_frame_cache[1], saved)
        (self.root / "now.png").write_bytes(self.png)
        self.payload["previous_screenshot_name"] = None
        with patch("run_core_agent.cv2.imdecode", wraps=cv2.imdecode) as decode:
            valid = await agent._screenshot_inspect(1, self.payload)
            decode.assert_called_once()
        self.assertTrue(valid["frame_valid"])
        self.assertEqual(valid["inspection"]["skipped_reason"], "missing_previous_screenshot")
        self.assertNotIn(1, agent._inspect_frame_cache)

    async def test_screencap_device_offline_in_stderr_is_classified(self):
        self.agent.commands.screencap_to_shared_pictures = AsyncMock(
            side_effect=CommandExecutionError("exit code 1", stderr="adb: error: device offline"),
        )
        result = await self.process("screenshot_inspect")
        self.assertEqual(result["payload"]["inspection"]["details"]["capture_details"]["final_reason"], "adb_offline")

    async def test_command_classification_keeps_offline_observable_and_logs_only_once(self):
        agent = self.agent
        agent.commands.screencap_to_shared_pictures = capture = AsyncMock()
        with self.assertLogs(agent.logger, level="DEBUG") as entries:
            for message in ("adb serial not found", "adb offline", "screencap exit 1", "headless instance 1 is not running!"):
                capture.side_effect = CommandExecutionError(message)
                result = await self.process("screenshot_inspect")
                self.assertTrue(result["ok"], result)
                self.assertFalse(result["payload"]["frame_valid"])
                self.assertEqual(result["payload"]["inspection"]["skipped_reason"], "not_moved")
            for error, reason in ((CommandExecutionError("headless instance 1 is not running"), "node_not_running"),
                                  (CommandCancelledError("cancelled"), "capture_cancelled"),
                                  (RuntimeError("internal"), "capture_internal_error")):
                capture.side_effect = error
                result = await self.process("screenshot_inspect")
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], reason)
            capture.side_effect = None
            agent._post_preview.side_effect = RuntimeError("preview upload failed: HTTP 410")
            self.assertEqual((await self.process("capture_preview"))["payload"]["reason_code"], "capture_expired")
            self.assertTrue(agent.last_preview_status["error"])
            agent._post_preview.side_effect = RuntimeError("preview upload failed: HTTP 401")
            self.assertEqual((await self.process("capture_preview"))["error_code"], "upload_auth_failed")
        severe = [r for r in entries.records if r.levelno >= logging.WARNING]
        self.assertEqual([(r.levelname, r.node_id, r.error_code) for r in severe], [
            ("ERROR", 1, "screenshot_inspect:1:capture_internal_error"),
            ("ERROR", 1, "capture_preview:1:upload_auth_failed"),
        ])
        capture.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.process("screenshot_inspect")

    async def test_evidence_only_on_prompted_failure_and_outside_capture_gate(self):
        agent = self.agent
        self.payload["collect_evidence_on_invalid"] = True
        await agent._screenshot_inspect(1, self.payload)
        self.adb.run_exec_output.assert_not_awaited()
        agent.commands.move_shared_screenshot_to_temp = AsyncMock(return_value=False)
        async def observe(*args, **kwargs):
            async with agent._capture_gate.exclusive():
                return "sf=7 display=OFF\n" + "Out of memory: Killed process 10 (game)\n" * 6
        self.adb.run_exec_output.side_effect = observe
        result = await agent._screenshot_inspect(1, self.payload)
        details = result["inspection"]["details"]
        self.assertEqual(details["evidence_status"], "ok")
        self.assertLessEqual(len(json.dumps(details["evidence"]).encode()), 1024)
        self.assertLessEqual(len(details["evidence"]["lmk"]), 3)
        self.assertEqual(self.adb.run_exec_output.await_args.kwargs, {"timeout": 1.2, "max_bytes": 2048})
        async with agent._evidence_lock:
            self.assertEqual((await agent._inspection_evidence(1))["evidence_status"], "busy")
        self.adb.run_exec_output.assert_awaited_once()
        async def hang(*args, **kwargs):
            await asyncio.Future()
        self.adb.run_exec_output.side_effect = hang
        with patch("run_core_agent.EVIDENCE_TIMEOUT_SECONDS", 0.01):
            self.assertEqual((await agent._inspection_evidence(1))["evidence_status"], "timeout")

    async def test_inspect_cache_preserves_time_and_format_but_never_serves_duplicates_or_live_cards(self):
        agent = self.agent
        self.adb.capture_raw.side_effect = None
        self.adb.capture_raw.return_value = self.raw
        first = await agent._screenshot_inspect(1, self.payload)
        captured = first["captured_at"]
        self.adb.capture_raw.reset_mock()
        options = {"request_id": "ws-1", "max_edge": 20, "reuse_inspect_max_age_seconds": 30}
        for mode, shape in (("core", (10, 20)), ("backend", self.bgr.shape[:2])):
            result = await agent._capture_preview(1, {**options, "compression_mode": mode})
            self.assertEqual(result["capture_mode"], "inspect_cache")
            _, data, headers = agent._post_preview.call_args.args
            self.assertEqual(headers["X-Preview-Request-Id"], "ws-1")
            self.assertEqual(headers["X-Preview-Captured-At"], captured)
            self.assertEqual(headers["Content-Type"], "image/jpeg" if mode == "core" else "image/png")
            decoded = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape[:2], shape)
        self.adb.capture_raw.assert_not_awaited()
        for latest in (captured, "2099-01-01T00:00:00+00:00"):
            self.assertEqual((await agent._capture_preview(1, {**options, "latest_captured_at": latest}))["capture_mode"], "raw")
        await agent._capture_preview(1, options, capture_id="card")
        agent._inspect_frame_cache[1] = (*agent._inspect_frame_cache[1][:4], perf_counter()-31)
        self.assertEqual((await agent._capture_preview(1, options))["capture_mode"], "raw")
        self.assertEqual(self.adb.capture_raw.await_count, 4)

    async def test_action_frame_survives_budget_until_event_publication(self):
        agent = self.agent
        agent.inspect_frame_cache_max_bytes = self.bgr.nbytes
        self.adb.capture_raw.side_effect = None
        self.adb.capture_raw.return_value = self.raw
        payload = {**self.payload, "detection": {
            "regions": {"detail": [3, 2, 38, 21]},
            "rules": [{"id": "same", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}],
                       "action": {"type": "reboot"}}],
        }}
        await agent._screenshot_inspect(1, payload)
        result = await agent._screenshot_inspect(1, {
            **payload, "screenshot_name": "event", "previous_screenshot_name": "now",
        })
        self.assertTrue(result["actions"])
        await agent._screenshot_inspect(2, {**payload, "node_id": 2, "screenshot_name": "other"})
        self.assertEqual(list(agent._inspect_frame_cache), [1])
        event = await agent._publish_screenshot_preview(1, {"screenshot_name": "event", "event_preview": True})
        self.assertTrue(event["uploaded"])
        self.assertEqual(event["uploaded_format"], "image/png")
        await agent._screenshot_inspect(3, {**payload, "node_id": 3, "screenshot_name": "new"})
        self.assertEqual(list(agent._inspect_frame_cache), [3])
        self.assertEqual(list(agent._inspect_baseline_cache), [1, 2, 3])

    async def test_shm_and_adb_consume_only_one_budget(self):
        host = SimpleNamespace(capture_raw=AsyncMock(side_effect=HostShmCaptureError("not ready")))
        self.agent._active_host_shm_capturer.return_value = host
        details = {}
        await self.agent._try_capture_raw(1, 8, bytes, capture_details=details)
        host.capture_raw.assert_awaited_once_with(1, frame_timeout_seconds=1.2)
        self.assertEqual(details["raw_reason"], "adb_offline")
        self.assertIsNone(details["raw_bytes"])
        self.adb.capture_raw.reset_mock()
        with patch("run_core_agent.perf_counter", side_effect=[0, 0, 0.2, 1, 1.01]):
            self.assertIsNone(await self.agent._try_capture_raw(1, 1, bytes))
        self.assertAlmostEqual(host.capture_raw.await_args.kwargs["frame_timeout_seconds"], 0.8)
        self.adb.capture_raw.assert_not_awaited()


class CoreAgentTestModeTests(unittest.IsolatedAsyncioTestCase):
    def test_core_config_parser_rejects_missing_required_fields(self) -> None:
        for field in ("core_id", "backend_ws_url", "backend_http_url", "token", "paths", "global_settings"):
            with self.subTest(field=field):
                raw = valid_core_agent_raw()
                raw.pop(field)
                with self.assertRaises(ValueError):
                    parse_core_agent_config(raw)

        for section in ("paths", "global_settings"):
            for field in tuple(valid_core_agent_raw()[section]):
                with self.subTest(section=section, field=field):
                    raw = valid_core_agent_raw()
                    raw[section].pop(field)
                    with self.assertRaises(ValueError):
                        parse_core_agent_config(raw)

    def test_core_config_parser_rejects_raw_type_and_range_errors(self) -> None:
        with self.assertRaises(ValueError):
            parse_core_agent_config([])  # type: ignore[arg-type]

        invalid_values = (
            ("core_id empty", ("core_id",), ""),
            ("core_id type", ("core_id",), 1),
            ("ws url empty", ("backend_ws_url",), ""),
            ("ws url type", ("backend_ws_url",), 1),
            ("ws url scheme", ("backend_ws_url",), "http://127.0.0.1/core/ws"),
            ("http url empty", ("backend_http_url",), ""),
            ("http url type", ("backend_http_url",), False),
            ("http url scheme", ("backend_http_url",), "ws://127.0.0.1"),
            ("token empty", ("token",), " "),
            ("token type", ("token",), 123),
            ("ca cert type", ("ca_cert",), ["cert.pem"]),
            ("paths type", ("paths",), "not-an-object"),
            ("global settings type", ("global_settings",), []),
            ("cpu affinity type", ("cpu_affinity_enabled",), 1),
            ("fps bool", ("global_settings", "fps"), True),
            ("fps float", ("global_settings", "fps"), 25.0),
            ("fps range", ("global_settings", "fps"), 0),
            ("audio bool", ("global_settings", "audio"), False),
            ("audio range", ("global_settings", "audio"), 2),
            ("fastplay range", ("global_settings", "fastplay"), -1),
            ("cleanmode type", ("global_settings", "cleanmode"), "1"),
            ("auto restart type", ("auto_restart",), None),
            ("auto restart enabled", ("auto_restart", "enabled"), "false"),
            ("auto restart debounce bool", ("auto_restart", "debounce_seconds"), True),
            ("auto restart debounce float", ("auto_restart", "debounce_seconds"), 5.0),
            ("auto restart debounce range", ("auto_restart", "debounce_seconds"), 0),
        )
        for label, path, value in invalid_values:
            with self.subTest(label=label):
                raw = valid_core_agent_raw()
                target = raw
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValueError):
                    parse_core_agent_config(raw)

    def test_cpu_affinity_config_defaults_false_and_round_trips_true(self) -> None:
        raw = valid_core_agent_raw()
        raw.pop("cpu_affinity_enabled")

        self.assertFalse(parse_core_agent_config(raw).cpu_affinity_enabled)

        raw["cpu_affinity_enabled"] = True
        parsed = parse_core_agent_config(raw)
        self.assertTrue(parsed.cpu_affinity_enabled)
        self.assertTrue(core_agent_config_to_raw(parsed)["cpu_affinity_enabled"])

        for field in test_paths().__dict__:
            for value in ("", 1):
                with self.subTest(path_field=field, value=value):
                    raw = valid_core_agent_raw()
                    raw["paths"][field] = value
                    with self.assertRaises(ValueError):
                        parse_core_agent_config(raw)

    def test_core_startup_recovers_invalid_json_from_last_good(self) -> None:
        raw_config = {
            "core_id": "default",
            "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
            "backend_http_url": "http://127.0.0.1:8000",
            "token": "token",
            "ca_cert": None,
            "paths": test_paths().__dict__,
            "global_settings": test_global_settings(25).__dict__,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            corrupt_bytes = b'{"token": '
            config_path.write_bytes(corrupt_bytes)
            last_good_config_path(config_path).write_text(json.dumps(raw_config), encoding="utf-8")

            result = load_core_agent_config_result(config_path)

            self.assertEqual(result.source, "last-good")
            self.assertEqual(result.value.core_id, "default")
            self.assertEqual(corrupt_config_path(config_path).read_bytes(), corrupt_bytes)
            self.assertEqual(config_path.read_bytes(), last_good_config_path(config_path).read_bytes())

    def test_core_startup_recovers_semantically_invalid_primary(self) -> None:
        valid_raw = {
            "core_id": "default",
            "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
            "backend_http_url": "http://127.0.0.1:8000",
            "token": "token",
            "ca_cert": None,
            "paths": test_paths().__dict__,
            "global_settings": test_global_settings(25).__dict__,
        }
        invalid_raw = dict(valid_raw)
        invalid_raw.pop("paths")
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(json.dumps(invalid_raw), encoding="utf-8")
            last_good_config_path(config_path).write_text(json.dumps(valid_raw), encoding="utf-8")

            result = load_core_agent_config_result(config_path)

            self.assertEqual(result.source, "last-good")
            self.assertEqual(result.value.paths.dnconsole, test_paths().dnconsole)

    def test_core_startup_semantic_damage_does_not_refresh_last_good(self) -> None:
        invalid_values = (
            (("token",), ""),
            (("paths", "adb"), 7),
            (("global_settings", "fps"), 0),
            (("global_settings", "audio"), True),
            (("auto_restart", "enabled"), "false"),
            (("auto_restart", "debounce_seconds"), 0),
        )
        for path, value in invalid_values:
            with self.subTest(path=path, value=value), tempfile.TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "core_agent.json"
                valid_raw = valid_core_agent_raw()
                last_good_bytes = serialize_json(valid_raw)
                invalid_raw = deepcopy(valid_raw)
                target = invalid_raw
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                invalid_bytes = serialize_json(invalid_raw)
                config_path.write_bytes(invalid_bytes)
                last_good_config_path(config_path).write_bytes(last_good_bytes)

                result = load_core_agent_config_result(config_path)

                self.assertEqual(result.source, "last-good")
                self.assertEqual(result.value.token, test_config().token)
                self.assertEqual(last_good_config_path(config_path).read_bytes(), last_good_bytes)
                self.assertEqual(config_path.read_bytes(), last_good_bytes)
                self.assertEqual(corrupt_config_path(config_path).read_bytes(), invalid_bytes)

    def test_core_startup_all_sources_invalid_error_redacts_secret(self) -> None:
        secret = "core-secret-token-that-must-not-leak"
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(json.dumps({"token": secret}), encoding="utf-8")
            last_good_config_path(config_path).write_text(json.dumps({"token": secret}), encoding="utf-8")

            with self.assertRaises(ConfigRecoveryError) as caught:
                load_core_agent_config_result(config_path)

            self.assertNotIn(secret, str(caught.exception))

    async def test_test_mode_capabilities_are_advertised(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)

        capabilities = agent._capabilities()

        self.assertTrue(capabilities["test_mode"])
        self.assertEqual(capabilities["read_only_commands"], ["get_running_list"])
        self.assertNotIn("preview_upload", capabilities)

    async def test_test_mode_runs_only_read_only_commands(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        fake_commands = FakeCommands()
        agent.commands = fake_commands  # type: ignore[assignment]

        ping = await agent._handle_command("diagnostic_ping", {})
        running = await agent._handle_command("get_running_list", {})

        self.assertEqual(ping["core_id"], "default")
        self.assertTrue(ping["test_mode"])
        self.assertEqual(running["running"], [1, 3])
        self.assertEqual(fake_commands.read_calls, ["get_running_list"])

    async def test_test_mode_skips_dangerous_commands_successfully(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        fake_commands = FakeCommands()
        agent.commands = fake_commands  # type: ignore[assignment]
        command_payloads = {
            "globalsetting": {},
            "launch": {"node_id": 1},
            "quit": {"node_id": 1},
            "quitall": {},
            "reboot": {"node_id": 1},
            "sort_window": {},
            "tap": {"node_id": 1, "x": 10, "y": 20},
            "start_app": {"node_id": 1, "package_name": "com.example.app"},
            "screenshot": {"node_id": 1, "screenshot_name": "diagnostic"},
            "screenshot_inspect": {"node_id": 1, "screenshot_name": "diagnostic"},
            "capture_preview": {"node_id": 1, "screenshot_name": "diagnostic_preview"},
            "publish_screenshot_preview": {"node_id": 1, "screenshot_name": "diagnostic"},
            "adb_restart": {},
            "delete_all_temp_files": {},
            "delete_number_temp_files": {"target_number": "1"},
        }

        for command, payload in command_payloads.items():
            with self.subTest(command=command):
                result = await agent._handle_command(command, payload)
                self.assertEqual(result["command"], command)
                self.assertTrue(result["test_mode"])
                self.assertFalse(result["executed"])
                self.assertTrue(result["skipped_execution"])

        self.assertEqual(fake_commands.dangerous_calls, [])

    async def test_test_mode_config_update_does_not_write_shared_config(self) -> None:
        raw_config = {
            "core_id": "default",
            "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
            "backend_http_url": "http://127.0.0.1:8000",
            "token": "token",
            "ca_cert": None,
            "paths": test_paths().__dict__,
            "global_settings": test_global_settings(25).__dict__,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(json.dumps(raw_config, ensure_ascii=False), encoding="utf-8")
            agent = CoreAgent(test_config(), config_path=config_path, test_mode=True)

            applied = agent._handle_config_message({
                "payload": {
                    "config": {
                        "global_settings": test_global_settings(10).__dict__,
                    },
                },
            })

            self.assertTrue(applied)
            self.assertEqual(agent.config.global_settings.fps, 10)
            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["global_settings"]["fps"], 25)
            self.assertFalse(config_path.with_suffix(".json.tmp").exists())

    async def test_core_config_update_persists_auto_restart_settings(self) -> None:
        raw_config = {
            "core_id": "default",
            "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
            "backend_http_url": "http://127.0.0.1:8000",
            "token": "token",
            "ca_cert": None,
            "paths": test_paths().__dict__,
            "global_settings": test_global_settings(25).__dict__,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(json.dumps(raw_config, ensure_ascii=False), encoding="utf-8")
            agent = CoreAgent(test_config(), config_path=config_path)

            applied = agent._handle_config_message({
                "payload": {
                    "config": {
                        "auto_restart": {
                            "enabled": True,
                            "debounce_seconds": 8,
                        },
                    },
                },
            })

            self.assertTrue(applied)
            self.assertTrue(agent.config.core_auto_restart_enabled)
            self.assertEqual(agent.config.auto_restart_debounce_seconds, 8)
            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            persisted_last_good = json.loads(last_good_config_path(config_path).read_text(encoding="utf-8"))

        self.assertEqual(persisted["auto_restart"], {"enabled": True, "debounce_seconds": 8})
        self.assertEqual(persisted_last_good, persisted)

    async def test_core_config_update_persists_cpu_affinity_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_bytes(serialize_json(valid_core_agent_raw()))
            agent = CoreAgent(test_config(), config_path=config_path)

            applied = agent._handle_config_message({
                "payload": {
                    "config": {
                        "cpu_affinity_enabled": True,
                    },
                },
            })

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            persisted_last_good = json.loads(last_good_config_path(config_path).read_text(encoding="utf-8"))

        self.assertTrue(applied)
        self.assertTrue(agent.config.cpu_affinity_enabled)
        self.assertTrue(persisted["cpu_affinity_enabled"])
        self.assertEqual(persisted_last_good, persisted)

    async def test_core_config_update_rejects_invalid_payload_without_writing_cache(self) -> None:
        invalid_payloads = (
            {"paths": {**test_paths().__dict__, "adb": 7}},
            {"global_settings": {**test_global_settings().__dict__, "audio": True}},
            {"global_settings": {**test_global_settings().__dict__, "fps": 0}},
            {"cpu_affinity_enabled": "true"},
            {"auto_restart": {"enabled": "false", "debounce_seconds": 5}},
            {"auto_restart": {"enabled": False, "debounce_seconds": 0}},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "core_agent.json"
                original = serialize_json(valid_core_agent_raw())
                config_path.write_bytes(original)
                last_good_config_path(config_path).write_bytes(original)
                agent = CoreAgent(test_config(), config_path=config_path)
                config_before = agent.config

                applied = agent._handle_config_message({"payload": {"config": payload}})

                self.assertFalse(applied)
                self.assertIs(agent.config, config_before)
                self.assertEqual(config_path.read_bytes(), original)
                self.assertEqual(last_good_config_path(config_path).read_bytes(), original)
                self.assertFalse(corrupt_config_path(config_path).exists())

    async def test_launch_and_reboot_apply_cpu_affinity_in_background_when_enabled(self) -> None:
        agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
        commands = LaunchFakeCommands()
        gate = asyncio.Event()
        started = asyncio.Event()

        class GatedAffinityController(FakeAffinityController):
            async def apply_after_start(
                self,
                node_id: int,
                ldconsole_path: str,
                *,
                previous_pid: int | None = None,
            ) -> dict[str, Any]:
                started.set()
                await gate.wait()
                return await super().apply_after_start(
                    node_id,
                    ldconsole_path,
                    previous_pid=previous_pid,
                )

        affinity = GatedAffinityController()
        agent.commands = commands  # type: ignore[assignment]
        agent.cpu_affinity = affinity  # type: ignore[assignment]
        agent.ops.gate.list2 = AsyncMock(return_value={})

        launch = await asyncio.wait_for(agent._handle_command("launch", {"node_id": 1}), timeout=0.2)
        reboot = await asyncio.wait_for(agent._handle_command("reboot", {"node_id": 2}), timeout=0.2)

        self.assertEqual(launch["output"], "launch-output")
        self.assertEqual(launch["cpu_affinity"]["status"], "scheduled")
        self.assertEqual(reboot["output"], "reboot-output")
        self.assertEqual(reboot["cpu_affinity"]["status"], "scheduled")
        self.assertEqual(commands.calls, [("launch", 1), ("reboot", 2)])
        self.assertEqual(affinity.pid_calls, [(2, test_paths().ldconsole)])

        await asyncio.wait_for(started.wait(), timeout=0.5)
        self.assertEqual(sorted(agent._cpu_affinity_tasks), [1, 2])
        tasks = list(agent._cpu_affinity_tasks.values())
        gate.set()
        results = await asyncio.gather(*tasks)

        self.assertEqual([item["status"] for item in results], ["applied", "applied"])
        self.assertEqual(
            affinity.calls,
            [
                (1, test_paths().ldconsole, None),
                (2, test_paths().ldconsole, affinity.current_pid),
            ],
        )
        self.assertEqual(agent._cpu_affinity_tasks, {})
        self.assertIsNotNone(agent.last_cpu_affinity_status)
        self.assertEqual(agent.last_cpu_affinity_status["status"], "applied")

    async def test_concurrent_affinity_results_update_each_command_status(self) -> None:
        agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
        agent.commands = LaunchFakeCommands()
        agent.ops.gate.list2 = AsyncMock(return_value={})
        agent.runtime.list2 = AsyncMock(return_value={})
        agent.runtime.headless_nodes.update({1, 2})
        agent.runtime.headless_identity = AsyncMock(side_effect=lambda node: (100 + node, 42, Path(".")))
        websocket = SimpleNamespace(send=AsyncMock())
        started, release = asyncio.Event(), asyncio.Event()
        statuses = {}

        async def launch(node_id):
            statuses[node_id] = agent.last_command_status
            if node_id == 1:
                started.set()
                await release.wait()
            return "launched"

        async def apply(node_id, _path, *, previous_pid, known_pid):
            return {"status": "applied", "node_id": node_id, "pid": known_pid}

        agent.commands.launch = launch
        agent.cpu_affinity.apply_after_start = apply

        async def request(node_id):
            await agent._process_command_message(websocket, {
                "request_id": f"launch-{node_id}", "command": "launch", "payload": {"node_id": node_id},
            })

        first = asyncio.create_task(request(1))
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(request(2), 1)
        release.set()
        await asyncio.wait_for(first, 1)
        await asyncio.gather(*tuple(agent._cpu_affinity_tasks.values()))
        for node in (1, 2):
            self.assertEqual(statuses[node]["request_id"], f"launch-{node}")
            self.assertEqual(statuses[node]["cpu_affinity"]["pid"], 100 + node)
        self.assertIs(agent.last_command_status, statuses[2])

    async def test_encode_capture_timed_separates_lock_wait_from_work(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        async with agent._encode_lock:
            task = asyncio.create_task(agent._encode_capture_timed(lambda: sleep(0.01) or "done"))
            await asyncio.sleep(0.01)
        result, lock_wait_ms, work_ms = await task

        self.assertEqual(result, "done")
        self.assertGreaterEqual(lock_wait_ms, 5)
        self.assertGreaterEqual(work_ms, 5)

    async def test_quit_quitall_and_disable_cancel_pending_background_affinity(self) -> None:
        started = asyncio.Event()
        cancelled_nodes: list[int] = []

        class BlockingAffinityController(FakeAffinityController):
            async def apply_after_start(
                self,
                node_id: int,
                ldconsole_path: str,
                *,
                previous_pid: int | None = None,
            ) -> dict[str, Any]:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled_nodes.append(node_id)
                    raise

        agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
        agent.commands = LaunchFakeCommands()  # type: ignore[assignment]
        agent.cpu_affinity = BlockingAffinityController()  # type: ignore[assignment]

        await agent._handle_command("launch", {"node_id": 1})
        await asyncio.wait_for(started.wait(), timeout=0.5)
        task1 = agent._cpu_affinity_tasks[1]
        await agent._handle_command("quit", {"node_id": 1})
        await asyncio.gather(task1, return_exceptions=True)
        self.assertTrue(task1.cancelled())
        self.assertEqual(cancelled_nodes, [1])

        started.clear()
        await agent._handle_command("launch", {"node_id": 2})
        await asyncio.wait_for(started.wait(), timeout=0.5)
        task2 = agent._cpu_affinity_tasks[2]
        await agent._handle_command("quitall", {})
        await asyncio.gather(task2, return_exceptions=True)
        self.assertTrue(task2.cancelled())
        self.assertEqual(cancelled_nodes, [1, 2])

        started.clear()
        await agent._handle_command("launch", {"node_id": 3})
        await asyncio.wait_for(started.wait(), timeout=0.5)
        task3 = agent._cpu_affinity_tasks[3]
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_bytes(serialize_json({**valid_core_agent_raw(), "cpu_affinity_enabled": True}))
            agent.config_path = config_path
            self.assertTrue(agent._handle_config_message({"payload": {"config": {"cpu_affinity_enabled": False}}}))
        await asyncio.gather(task3, return_exceptions=True)
        self.assertTrue(task3.cancelled())
        self.assertEqual(cancelled_nodes, [1, 2, 3])
        self.assertEqual(agent._cpu_affinity_tasks, {})

    async def test_affinity_warning_and_unexpected_error_do_not_fail_launch(self) -> None:
        warning = {
            "status": "warning",
            "node_id": 1,
            "pid": None,
            "cpu_index": None,
            "mask": None,
            "logical_processor_count": 16,
            "available_processor_count": None,
            "warning_code": "open_process_failed",
            "message": "OpenProcess failed winerror=5",
        }
        for controller, expected_code in (
            (FakeAffinityController(result=warning), "open_process_failed"),
            (FakeAffinityController(error=RuntimeError("synthetic failure")), "unexpected_error"),
        ):
            with self.subTest(expected_code=expected_code):
                agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
                agent.commands = LaunchFakeCommands()  # type: ignore[assignment]
                agent.cpu_affinity = controller  # type: ignore[assignment]

                result = await agent._handle_command("launch", {"node_id": 1})
                tasks = list(agent._cpu_affinity_tasks.values())
                self.assertEqual(len(tasks), 1)
                bg_result = await tasks[0]

                self.assertEqual(result["output"], "launch-output")
                self.assertEqual(result["cpu_affinity"]["status"], "scheduled")
                self.assertEqual(bg_result["status"], "warning")
                self.assertEqual(bg_result["warning_code"], expected_code)
                self.assertEqual(agent.last_cpu_affinity_status["status"], "warning")
                self.assertEqual(agent.last_cpu_affinity_status["warning_code"], expected_code)

    async def test_disabled_and_test_mode_never_apply_cpu_affinity(self) -> None:
        disabled_agent = CoreAgent(test_config())
        disabled_agent.commands = LaunchFakeCommands()  # type: ignore[assignment]
        disabled_affinity = FakeAffinityController(error=AssertionError("must not run"))
        disabled_agent.cpu_affinity = disabled_affinity  # type: ignore[assignment]

        disabled_result = await disabled_agent._handle_command("launch", {"node_id": 1})

        self.assertEqual(disabled_result["cpu_affinity"]["status"], "disabled")
        self.assertEqual(disabled_affinity.calls, [])

        test_agent = CoreAgent(
            replace(test_config(), cpu_affinity_enabled=True),
            test_mode=True,
        )
        test_affinity = FakeAffinityController(error=AssertionError("must not run"))
        test_agent.cpu_affinity = test_affinity  # type: ignore[assignment]

        test_result = await test_agent._handle_command("launch", {"node_id": 1})

        self.assertFalse(test_result["executed"])
        self.assertEqual(test_affinity.calls, [])

    async def test_core_config_update_rebuilds_invalid_primary_from_memory_without_unknown_fields(self) -> None:
        secret = "invalid-primary-secret-token"
        invalid_raw = {
            "core_id": "default",
            "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
            "backend_http_url": "http://127.0.0.1:8000",
            "token": secret,
            "unknown_extension": {"password": "secret-password"},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(json.dumps(invalid_raw), encoding="utf-8")
            stream = io.StringIO()
            logger = logging.getLogger(f"test-core-config-recovery-{id(self)}")
            logger.handlers.clear()
            logger.propagate = False
            logger.setLevel(logging.WARNING)
            logger.addHandler(logging.StreamHandler(stream))
            agent = CoreAgent(test_config(), config_path=config_path, logger=logger)

            applied = agent._handle_config_message({
                "payload": {
                    "config": {
                        "global_settings": test_global_settings(15).__dict__,
                    },
                },
            })

            persisted = json.loads(config_path.read_text(encoding="utf-8"))
            persisted_last_good = json.loads(last_good_config_path(config_path).read_text(encoding="utf-8"))
            preserved_corrupt = json.loads(corrupt_config_path(config_path).read_text(encoding="utf-8"))
            log_text = stream.getvalue()

        self.assertTrue(applied)
        self.assertEqual(persisted["global_settings"]["fps"], 15)
        self.assertNotIn("unknown_extension", persisted)
        self.assertEqual(persisted_last_good, persisted)
        self.assertEqual(preserved_corrupt["unknown_extension"]["password"], "secret-password")
        self.assertNotIn(secret, log_text)
        self.assertNotIn("secret-password", log_text)

    async def test_capture_preview_upload_failure_updates_last_preview_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]

            def fail_upload(_node_id: int, _data: bytes, *_metadata) -> None:
                raise RuntimeError("preview upload failed: HTTP Error 401: Unauthorized")

            agent._upload_preview = fail_upload  # type: ignore[method-assign]

            with self.assertRaisesRegex(RuntimeError, "HTTP Error 401"):
                await agent._handle_command("capture_preview", {"node_id": 1})

        self.assertIsNotNone(agent.last_preview_status)
        self.assertFalse(agent.last_preview_status["uploaded"])
        self.assertEqual(agent.last_preview_status["node_id"], 1)
        self.assertIn("HTTP Error 401", agent.last_preview_status["error"])

    async def test_capture_preview_backend_compression_uploads_png_without_core_jpeg_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots=str(Path(temp_dir) / "shared"),
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]
            uploaded: dict[str, object] = {}
            shared = Path(paths.temp_screenshots)
            shared.mkdir()
            leftover = shared / "backend_preview.png"
            leftover.write_bytes(b"temporary screenshot in shared pictures")

            def capture_upload(_node_id: int, data: bytes, content_type: str = "image/jpeg", *_metadata) -> None:
                uploaded["data"] = data
                uploaded["content_type"] = content_type

            agent._upload_preview = capture_upload  # type: ignore[method-assign]

            with patch("run_core_agent.cv2.imdecode", side_effect=AssertionError("backend compression mode must not decode on core")):
                result = await agent._handle_command("capture_preview", {
                    "node_id": 1,
                    "screenshot_name": "backend_preview",
                    "compression_mode": "backend",
                })
            self.assertFalse(leftover.exists())
            self.assertFalse((Path(paths.temp_folder) / "backend_preview.png").exists())

        self.assertTrue(result["uploaded"])
        self.assertEqual(result["compression_mode"], "backend")
        self.assertEqual(uploaded["content_type"], "image/png")
        self.assertTrue(bytes(uploaded["data"]).startswith(b"\x89PNG"))
        self.assertIsNotNone(agent.last_preview_status)
        self.assertEqual(agent.last_preview_status["compression_mode"], "backend")

    async def test_capture_live_preview_resizes_and_uploads_with_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]
            uploaded: dict[str, object] = {}

            def capture_upload(
                node_id: int,
                data: bytes,
                capture_id: str,
                session_id: str | None,
                content_type: str = "image/jpeg",
            ) -> None:
                uploaded.update(
                    node_id=node_id,
                    data=data,
                    capture_id=capture_id,
                    session_id=session_id,
                    content_type=content_type,
                )

            agent._upload_live_preview = capture_upload  # type: ignore[method-assign]
            result = await agent._handle_command(
                "capture_live_preview",
                {
                    "node_id": 1,
                    "capture_id": "capture-1",
                    "session_id": "live-session",
                    "quality": 61,
                    "max_edge": 1,
                },
            )
            self.assertFalse((Path(temp_dir) / "default_1_live_capture-1.png").exists())

        image = cv2.imdecode(np.frombuffer(bytes(uploaded["data"]), dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertTrue(result["uploaded"])
        self.assertEqual(uploaded["node_id"], 1)
        self.assertEqual(uploaded["capture_id"], "capture-1")
        self.assertEqual(uploaded["session_id"], "live-session")
        self.assertEqual(uploaded["content_type"], "image/jpeg")
        self.assertIsNotNone(image)
        self.assertEqual(image.shape[:2], (1, 1))

    async def test_capture_live_preview_backend_mode_uploads_png_without_core_codec(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            source_image = np.zeros((6, 10, 3), dtype=np.uint8)
            ok, encoded = cv2.imencode(".png", source_image)
            self.assertTrue(ok)
            png_data = encoded.tobytes()
            agent = CoreAgent(config)
            commands = PreviewFakeCommands(paths)

            async def move_existing_png(screenshot_name: str) -> bool:
                Path(paths.temp_folder, f"{screenshot_name}.png").write_bytes(png_data)
                return True

            commands.move_shared_screenshot_to_temp = move_existing_png  # type: ignore[method-assign]
            agent.commands = commands  # type: ignore[assignment]
            uploaded: dict[str, object] = {}

            def capture_upload(
                node_id: int,
                data: bytes,
                capture_id: str,
                session_id: str | None,
                content_type: str = "image/jpeg",
            ) -> None:
                uploaded.update(
                    node_id=node_id,
                    data=data,
                    capture_id=capture_id,
                    session_id=session_id,
                    content_type=content_type,
                )

            agent._upload_live_preview = capture_upload  # type: ignore[method-assign]
            with (
                patch("run_core_agent.cv2.imdecode", side_effect=AssertionError("backend mode must not decode on core")),
                patch("run_core_agent.cv2.imencode", side_effect=AssertionError("backend mode must not encode on core")),
            ):
                result = await agent._handle_command(
                    "capture_live_preview",
                    {
                        "node_id": 1,
                        "capture_id": "backend-capture",
                        "session_id": "live-session",
                        "compression_mode": "backend",
                        "quality": 47,
                        "max_edge": 3,
                    },
                )
            self.assertFalse((Path(temp_dir) / "default_1_live_backend-capt.png").exists())

        self.assertTrue(result["uploaded"])
        self.assertFalse(result["encoded"])
        self.assertEqual(result["compression_mode"], "backend")
        self.assertEqual(result["max_edge"], 3)
        self.assertEqual(uploaded["data"], png_data)
        self.assertEqual(uploaded["content_type"], "image/png")

    async def test_capture_live_preview_removes_temp_png_when_upload_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]

            def fail_upload(*_args, **_kwargs):  # type: ignore[no-untyped-def]
                raise RuntimeError("upload failed")

            agent._upload_live_preview = fail_upload  # type: ignore[method-assign]
            with self.assertRaises(RuntimeError):
                await agent._handle_command(
                    "capture_live_preview",
                    {
                        "node_id": 1,
                        "capture_id": "failed-capture",
                        "compression_mode": "backend",
                        "quality": 61,
                        "max_edge": 480,
                    },
                )

            self.assertFalse((Path(temp_dir) / "default_1_live_failed-captu.png").exists())

    async def test_expired_live_preview_command_skips_screenshot(self) -> None:
        config = test_config()
        agent = CoreAgent(config)
        with patch.object(
            agent.commands,
            "screencap_to_shared_pictures",
            side_effect=AssertionError("expired capture must not take a screenshot"),
        ):
            result = await agent._handle_command(
                "capture_live_preview",
                {"node_id": 1, "capture_id": "expired-capture", "_capture_deadline_monotonic": 1},
            )

        self.assertFalse(result["uploaded"])
        self.assertTrue(result["expired"])

    async def test_screenshot_success_updates_last_screenshot_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]

            result = await agent._handle_command("screenshot", {"node_id": 1, "screenshot_name": "manual"})

        self.assertTrue(result["moved_to_host"])
        self.assertEqual(agent.last_screenshot_status["command"], "screenshot")
        self.assertEqual(agent.last_screenshot_status["node_id"], 1)
        self.assertEqual(agent.last_screenshot_status["screenshot_name"], "manual")
        self.assertTrue(agent.last_screenshot_status["moved_to_host"])
        self.assertIsNone(agent.last_screenshot_status["error"])

    async def test_periodic_and_card_previews_encode_raw_without_touching_shared_files(self) -> None:
        bgr, raw, _ = detailed_test_frame()
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = replace(test_paths(), temp_folder=temp_dir, temp_screenshots=str(Path(temp_dir) / "shared"))
            capturer = SimpleNamespace(capture_raw=AsyncMock(return_value=raw))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=capturer)
            commands = SimpleNamespace(
                paths=paths, screencap_to_shared_pictures=AsyncMock(), move_shared_screenshot_to_temp=AsyncMock(),
            )
            agent.commands = commands
            with patch.object(agent, "_upload_preview") as periodic_upload, patch.object(agent, "_upload_live_preview") as card_upload:
                periodic = await agent._handle_command("capture_preview", {
                    "node_id": 1, "compression_mode": "core", "max_edge": 20,
                })
                card = await agent._handle_command("capture_live_preview", {
                    "node_id": 1, "capture_id": "card-id", "compression_mode": "backend", "max_edge": 20,
                    "_capture_deadline_monotonic": perf_counter() + 5.0,
                })
            commands.screencap_to_shared_pictures.assert_not_awaited()
            commands.move_shared_screenshot_to_temp.assert_not_awaited()
            self.assertEqual(list(Path(temp_dir).iterdir()), [])
        self.assertEqual(capturer.capture_raw.await_count, 2)
        for result in (periodic, card):
            self.assertTrue(result["uploaded"])
            self.assertTrue(result["moved_to_host"])
            self.assertEqual(result["capture_mode"], "raw")
        jpeg = periodic_upload.call_args.args[1]
        self.assertTrue(jpeg.startswith(b"\xff\xd8\xff"))
        self.assertEqual(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR).shape[:2], (10, 20))
        _, png, capture_id, session_id, content_type = card_upload.call_args.args
        self.assertEqual((capture_id, session_id, content_type), ("card-id", None, "image/png"))
        np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR), bgr)

    async def test_preview_raw_failure_and_card_timeout_fall_back_with_time_to_upload(self) -> None:
        async def stall(_node_id: int) -> bytes:
            await asyncio.Future()
            raise AssertionError("raw capture should time out")

        with tempfile.TemporaryDirectory() as temp_dir:
            paths = replace(test_paths(), temp_folder=temp_dir, temp_screenshots=str(Path(temp_dir) / "shared"))
            raw = SimpleNamespace(capture_raw=AsyncMock(), clear_serial_cache=Mock())
            h264 = SimpleNamespace(clear_serial_cache=Mock())
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=raw, h264_live_capturer=h264)
            agent.commands = PreviewFakeCommands(paths)
            cases = (
                ("capture_preview", AdbRawCaptureError("ADB disconnected"), None),
                ("capture_live_preview", stall, 3.0),
                ("capture_live_preview", AssertionError("raw should be skipped below 2.5s"), 2.0),
            )
            for command, failure, budget in cases:
                with self.subTest(command=command, budget=budget):
                    raw.capture_raw.reset_mock(side_effect=True)
                    raw.capture_raw.side_effect = failure
                    payload = {"node_id": 1, "compression_mode": "backend"}
                    if budget is not None:
                        payload.update(capture_id="card-id", _capture_deadline_monotonic=perf_counter() + budget)
                    with (
                        patch.object(agent, "_upload_preview") as periodic_upload,
                        patch.object(agent, "_upload_live_preview") as card_upload,
                        patch.object(agent.commands, "screencap_to_shared_pictures", wraps=agent.commands.screencap_to_shared_pictures) as fallback,
                    ):
                        async with asyncio.timeout(budget or 5.0):
                            result = await agent._handle_command(command, payload)
                        self.assertTrue(result["uploaded"])
                        self.assertEqual(result["capture_mode"], "fallback_png")
                        fallback.assert_awaited_once()
                        upload = card_upload if budget is not None else periodic_upload
                        upload.assert_called_once()
                        self.assertTrue(upload.call_args.args[1].startswith(b"\x89PNG"))
                    self.assertEqual(raw.capture_raw.await_count, 0 if budget == 2.0 else 1)
                    self.assertEqual(list(Path(temp_dir).glob("*.png")), [])
            self.assertEqual([call.args for call in raw.clear_serial_cache.call_args_list], [(1,), (1,)])
            h264.clear_serial_cache.assert_not_called()

    async def test_screenshot_inspect_rejects_small_host_shm_and_accepts_usable_dimensions(self) -> None:
        def frame(width: int, height: int) -> bytes:
            return struct.pack("<III", width, height, 3) + bytes(width * height * 3)

        small_raw = frame(510, 287)
        full_raw = frame(1280, 720)
        with tempfile.TemporaryDirectory() as root:
            paths = replace(test_paths(), temp_folder=root, temp_screenshots=str(Path(root) / "shared"))
            host = SimpleNamespace(capture_raw=AsyncMock(side_effect=[small_raw, full_raw, small_raw]))
            adb = SimpleNamespace(capture_raw=AsyncMock(return_value=full_raw))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=adb)
            agent.commands = SimpleNamespace(paths=paths)
            agent._active_host_shm_capturer = Mock(return_value=host)
            full_image = np.zeros((720, 1280, 3), dtype=np.uint8)
            agent._inspect_frame_cache[1] = ("baseline", full_image, len(full_raw), "captured", perf_counter())
            detection = {
                "regions": {"full": [0, 0, 1279, 719]},
                "rules": [{
                    "id": "same", "conditions": [{"type": "image_distance", "region": "full", "max_distance": 0}],
                    "action": {"type": "ignore"},
                }],
            }
            payload = {"screenshot_name": "small_rejected", "previous_screenshot_name": "baseline",
                       "detection": detection}

            rejected = await agent._screenshot_inspect(1, payload)
            self.assertEqual(rejected["capture_mode"], "raw")
            self.assertEqual(host.capture_raw.await_count, 1)
            self.assertEqual(adb.capture_raw.await_count, 1)

            agent._inspect_frame_cache[1] = ("baseline", full_image, len(full_raw), "captured", perf_counter())
            accepted = await agent._screenshot_inspect(1, {**payload, "screenshot_name": "full_accepted"})
            self.assertEqual(accepted["capture_mode"], "host_shm")
            self.assertEqual(adb.capture_raw.await_count, 1)

            agent._inspect_frame_cache[1] = ("baseline", full_image, len(full_raw), "captured", perf_counter())
            small_region = {
                "regions": {"window": [0, 0, 509, 286]},
                "rules": [{
                    "id": "same", "conditions": [{"type": "image_distance", "region": "window", "max_distance": 0}],
                    "action": {"type": "ignore"},
                }],
            }
            mismatch = await agent._screenshot_inspect(
                1, {**payload, "screenshot_name": "size_mismatch", "detection": small_region},
            )
            self.assertEqual(mismatch["capture_mode"], "raw")
            self.assertEqual(host.capture_raw.await_count, 3)
            self.assertEqual(adb.capture_raw.await_count, 2)

    async def test_inspection_raw_png_pixels_phash_and_actions_match_across_capture_modes(self) -> None:
        bgr, raw, png = detailed_test_frame()
        region = (3, 2, 38, 21)
        detection = {
            "regions": {"detail": list(region)},
            "rules": [{
                "id": "same_detail", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}],
                "action": {"type": "reboot"},
            }],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = replace(test_paths(), temp_folder=temp_dir, temp_screenshots=str(Path(temp_dir) / "shared"))
            capturer = SimpleNamespace(capture_raw=AsyncMock(side_effect=[raw, AdbRawCaptureError("offline"), raw]))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=capturer)

            async def move_png(name: str) -> bool:
                (Path(temp_dir) / f"{name}.png").write_bytes(png)
                return True

            commands = SimpleNamespace(paths=paths, screencap_to_shared_pictures=AsyncMock(), move_shared_screenshot_to_temp=AsyncMock(side_effect=move_png))
            agent.commands = commands
            payload = {"node_id": 1, "min_screenshot_bytes": 1024, "detection": detection}
            first = await agent._handle_command("screenshot_inspect", {**payload, "screenshot_name": "first"})
            self.assertEqual(first["capture_mode"], "raw")
            self.assertEqual(first["inspection"]["skipped_reason"], "missing_previous_screenshot")
            self.assertFalse((Path(temp_dir) / "first.png").exists())
            name, memory_image, size, captured_at, captured_monotonic = agent._inspect_frame_cache[1]
            self.assertGreater(captured_monotonic, 0)
            self.assertEqual((name, size, captured_at), ("first", len(raw), first["captured_at"]))
            second = await agent._handle_command("screenshot_inspect", {
                **payload, "screenshot_name": "second", "previous_screenshot_name": "first",
            })
            self.assertNotIn(1, agent._inspect_frame_cache)
            third = await agent._handle_command("screenshot_inspect", {
                **payload, "screenshot_name": "third", "previous_screenshot_name": "second",
            })
            disk = Path(temp_dir) / "second.png"
            disk_image = read_screenshot_image(disk)
            np.testing.assert_array_equal(memory_image, bgr)
            np.testing.assert_array_equal(memory_image, disk_image)
            region_hash = phash_image(memory_image, *region)
            self.assertIsNotNone(region_hash)
            self.assertEqual(region_hash, phash_image(disk_image, *region))
            rules = parse_screenshot_detection(detection, hash_list={}, click_targets={})
            disk_actions = inspect_screenshot_pair_detailed(str(disk), str(disk), rules, {}, {})["actions"]
            self.assertEqual(disk_actions, [{"type": "reboot", "rule_id": "same_detail"}])
            for result, mode, before_size, now_size in (
                (second, "fallback_png", len(raw), len(png)), (third, "raw", len(png), len(raw)),
            ):
                self.assertEqual(result["capture_mode"], mode)
                self.assertEqual(result["actions"], disk_actions)
                details = result["inspection"]["details"]
                self.assertEqual((details["capture_mode"], details["previous_size"], details["now_size"]), (mode, before_size, now_size))
            commands.screencap_to_shared_pictures.assert_awaited_once_with(1, "second")
            commands.move_shared_screenshot_to_temp.assert_awaited_once_with("second")

    async def test_inspection_cache_is_bounded_and_lifecycle_prevents_reusing_old_frames(self) -> None:
        _, raw, _ = detailed_test_frame()
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = replace(test_paths(), temp_folder=temp_dir, temp_screenshots=str(Path(temp_dir) / "shared"))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=SimpleNamespace(capture_raw=AsyncMock(return_value=raw)))
            commands = ("launch", "quit", "reboot", "quitall", "delete_number_temp_files", "delete_all_temp_files")
            agent.commands = SimpleNamespace(paths=paths, **{name: AsyncMock() for name in commands})
            agent.ops.gate.list2 = AsyncMock(return_value={})
            for node_id in range(1, 34):
                await agent._handle_command("screenshot_inspect", {"node_id": node_id, "screenshot_name": f"{node_id}_old"})
            self.assertEqual(list(agent._inspect_frame_cache), list(range(2, 34)))
            for command in commands:
                with self.subTest(command=command):
                    await agent._handle_command("screenshot_inspect", {"node_id": 33, "screenshot_name": "33_old"})
                    await agent._handle_command(command, {"node_id": 33, "target_number": "33"})
                    result = await agent._handle_command("screenshot_inspect", {
                        "node_id": 33, "screenshot_name": "33_new", "previous_screenshot_name": "33_old",
                    })
                    self.assertTrue(result["frame_valid"])
                    self.assertEqual(result["inspection"]["skipped_reason"], "baseline_unavailable")
                    self.assertFalse(result["inspection"]["details"]["previous_exists"])
                    if command in {"quitall", "delete_all_temp_files"}:
                        self.assertEqual(list(agent._inspect_frame_cache), [33])
                    if command in {"launch", "reboot"}:
                        watchers = tuple(agent.ops.gate._watchers)
                        for task in watchers:
                            task.cancel()
                        await asyncio.gather(*watchers, return_exceptions=True)

    async def test_inspection_cache_keeps_two_rounds_for_forty_online_nodes_and_shrinks(self) -> None:
        _, raw, _ = detailed_test_frame()
        detection = {
            "regions": {"detail": [3, 2, 38, 21]},
            "rules": [{
                "id": "same_detail", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}],
                "action": {"type": "reboot"},
            }],
        }
        with tempfile.TemporaryDirectory() as root:
            paths = replace(test_paths(), temp_folder=root, temp_screenshots=str(Path(root) / "shared"))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=SimpleNamespace(capture_raw=AsyncMock(return_value=raw)))
            nodes = list(range(1, 41))
            running = AsyncMock(side_effect=[nodes, False, []])
            agent.commands = SimpleNamespace(paths=paths, get_running_list=running)
            self.assertEqual(await agent._handle_command("get_running_list", {}), {"running": nodes})
            for node in nodes:
                await agent._handle_command("screenshot_inspect", {"node_id": node, "screenshot_name": f"{node}_first"})
            self.assertEqual(await agent._handle_command("get_running_list", {}), {"running": False})
            for node in nodes:
                result = await agent._handle_command("screenshot_inspect", {
                    "node_id": node, "screenshot_name": f"{node}_second", "previous_screenshot_name": f"{node}_first",
                    "detection": detection, "min_screenshot_bytes": len(raw) + 1,
                })
                self.assertEqual(result["actions"], [{"type": "reboot", "rule_id": "same_detail"}], node)
                self.assertEqual(result["inspection"]["details"]["previous_size"], len(raw))
            self.assertEqual(await agent._handle_command("get_running_list", {}), {"running": []})
            self.assertEqual(list(agent._inspect_frame_cache), nodes[-32:])

    async def test_inspection_baseline_survives_bgr_ttl_and_region_changes_fail_closed(self) -> None:
        _, raw, png = detailed_test_frame()
        detection = {
            "regions": {"detail": [3, 2, 38, 21]},
            "rules": [{
                "id": "same_detail", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}],
                "action": {"type": "reboot"},
            }],
        }
        with tempfile.TemporaryDirectory() as root:
            paths = replace(test_paths(), temp_folder=root, temp_screenshots=str(Path(root) / "shared"))
            agent = CoreAgent(
                replace(test_config(), paths=paths),
                raw_live_capturer=SimpleNamespace(capture_raw=AsyncMock(return_value=raw)),
            )
            agent.commands = SimpleNamespace(paths=paths)
            first = await agent._handle_command("screenshot_inspect", {
                "node_id": 1, "screenshot_name": "baseline-first", "detection": detection,
            })
            self.assertTrue(first["frame_valid"])
            self.assertTrue(agent._inspect_baseline_cache[1]["region_hashes"])

            disk = Path(root) / "reference.png"
            disk.write_bytes(png)
            rules = parse_screenshot_detection(detection, hash_list={}, click_targets={})
            reference = inspect_screenshot_pair_detailed(str(disk), str(disk), rules, {}, {})
            pixels = weakref.ref(agent._inspect_frame_cache[1][1])
            agent._inspect_frame_cache[1] = (*agent._inspect_frame_cache[1][:4], perf_counter() - 61)
            agent._maintain_inspect_frame_cache()
            self.assertIsNone(pixels())
            self.assertIn(1, agent._inspect_baseline_cache)
            with patch("ldplayer2_core.detection.phash_image", wraps=phash_image) as hashes:
                second = await agent._handle_command("screenshot_inspect", {
                    "node_id": 1, "screenshot_name": "baseline-second", "previous_screenshot_name": "baseline-first",
                    "detection": detection,
                })
            self.assertEqual(hashes.call_count, 1)
            self.assertEqual({key: second["inspection"][key] for key in reference}, reference)
            self.assertEqual(second["actions"], [{"type": "reboot", "rule_id": "same_detail"}])
            self.assertTrue(second["inspection"]["details"]["previous_exists"])
            self.assertEqual(second["inspection"]["details"]["previous_size"], len(raw))
            agent._inspect_frame_cache[1] = (*agent._inspect_frame_cache[1][:4], perf_counter() - 61)
            agent._maintain_inspect_frame_cache()
            changed = {**detection, "regions": {"detail": [2, 2, 38, 21]}}
            third = await agent._handle_command("screenshot_inspect", {
                "node_id": 1, "screenshot_name": "baseline-third", "previous_screenshot_name": "baseline-second",
                "detection": changed,
            })
            self.assertEqual(third["inspection"]["skipped_reason"], "baseline_unavailable")
            agent.commands.reboot = AsyncMock()
            agent.ops.gate.list2 = AsyncMock(return_value={})
            agent.runtime.list2 = AsyncMock(return_value={})
            agent.runtime._collect_vm_memory_log = AsyncMock()
            await agent._handle_command("reboot", {"node_id": 1})
            self.assertNotIn(1, agent._inspect_baseline_cache)
            self.assertNotIn(1, agent._inspect_frame_cache)

    async def test_detection_reuses_cached_before_phash_without_loading_before_image(self) -> None:
        bgr, _, _ = detailed_test_frame()
        region = (3, 2, 38, 21)
        expected = phash_image(bgr, *region)
        detection = parse_screenshot_detection({
            "regions": {"detail": list(region)},
            "rules": [{
                "id": "cached_before", "conditions": [{
                    "type": "hash_match", "image": "before", "region": "detail", "hashes": ["expected"],
                    "max_distance": 0,
                }], "action": {"type": "warn", "amount": 1},
            }],
        }, hash_list={"expected": expected}, click_targets={})
        before = Mock(side_effect=AssertionError("cached pHash should avoid loading the before image"))
        current_hashes: dict[tuple[str, tuple[int, int, int, int]], str] = {}

        result = inspect_screenshot_images_detailed(
            before, bgr, detection, {"expected": expected}, {}, before_shape=bgr.shape[:2],
            before_region_hashes={("detail", region): expected}, now_region_hashes_out=current_hashes,
        )

        before.assert_not_called()
        self.assertEqual(result["actions"], [{"type": "warn", "rule_id": "cached_before", "amount": 1}])
        self.assertEqual(current_hashes[("detail", region)], expected)

    async def test_inspection_missing_baseline_only_matches_current_frame_rules_and_rejects_invalid_regions(self) -> None:
        bgr, raw, _ = detailed_test_frame()
        region = [3, 2, 38, 21]
        hash_list = {"current": phash_image(bgr, *region)}
        exact = {"type": "hash_match", "region": "detail", "hashes": ["current"], "max_distance": 0}
        detection = {
            "regions": {"detail": region},
            "rules": [
                {"id": "distance", "conditions": [{"type": "image_distance", "region": "detail", "max_distance": 0}], "action": {"type": "reboot"}},
                {"id": "before_only", "conditions": [{**exact, "image": "before"}], "action": {"type": "reboot"}},
                {"id": "now_only", "conditions": [{**exact, "image": "now"}], "action": {"type": "quit_success"}},
            ],
        }
        self.assertIsNone(phash_image(bgr, 0, 0, 49, 24))
        self.assertIsNone(phash_image(bgr, -1, 0, 48, 24))
        self.assertIsNone(phash_image(np.array([1]), 0, 0, 1, 1))
        with tempfile.TemporaryDirectory() as root:
            paths = replace(test_paths(), temp_folder=root, temp_screenshots=str(Path(root) / "shared"))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=SimpleNamespace(capture_raw=AsyncMock(return_value=raw)))
            agent.commands = SimpleNamespace(paths=paths)
            payload = {"node_id": 1, "screenshot_name": "now", "detection": detection, "hash_list": hash_list}
            first = await agent._handle_command("screenshot_inspect", payload)
            self.assertEqual(first["inspection"]["skipped_reason"], "missing_previous_screenshot")
            result = await agent._handle_command("screenshot_inspect", {**payload, "previous_screenshot_name": "missing"})
            self.assertFalse(result["inspection"]["details"]["previous_exists"])
            self.assertEqual(result["actions"], [{"type": "quit_success", "rule_id": "now_only"}])

            # Both regions fit and match exactly, but the full images differ in size.
            other = cv2.copyMakeBorder(bgr, 0, 1, 0, 1, cv2.BORDER_CONSTANT)
            (Path(root) / "different_size.png").write_bytes(cv2.imencode(".png", other)[1].tobytes())
            result = await agent._handle_command("screenshot_inspect", {
                **payload, "detection": {**detection, "rules": detection["rules"][:1]},
                "previous_screenshot_name": "different_size",
            })
            self.assertEqual(result["inspection"]["status"], "no_match")
            self.assertEqual(result["actions"], [])

    async def test_screenshot_inspect_success_updates_actions_count(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]

            result = await agent._handle_command("screenshot_inspect", {"node_id": 1, "screenshot_name": "inspect"})

        self.assertTrue(result["moved_to_host"])
        self.assertIn("captured_at", result)
        self.assertEqual(agent.last_screenshot_status["command"], "screenshot_inspect")
        self.assertEqual(agent.last_screenshot_status["actions_count"], 0)
        self.assertIsNone(agent.last_screenshot_status["error"])

    async def test_event_preview_in_core_mode_preserves_full_resolution_from_memory_or_disk(self) -> None:
        bgr, raw, png = detailed_test_frame()
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = replace(test_paths(), temp_folder=temp_dir, temp_screenshots=str(Path(temp_dir) / "shared"))
            agent = CoreAgent(replace(test_config(), paths=paths), raw_live_capturer=SimpleNamespace(capture_raw=AsyncMock(return_value=raw)))
            result = await agent._handle_command("screenshot_inspect", {"node_id": 1, "screenshot_name": "memory"})
            self.assertFalse((Path(temp_dir) / "memory.png").exists())
            (Path(temp_dir) / "disk.png").write_bytes(png)
            with patch.object(agent, "_upload_preview") as upload:
                for name in ("memory", "disk"):
                    published = await agent._handle_command("publish_screenshot_preview", {
                        "node_id": 1, "screenshot_name": name, "event_preview": True, "compression_mode": "core", "max_edge": 8,
                    })
                    self.assertTrue(published["uploaded"])
                    self.assertEqual(published["uploaded_format"], "image/png")
                    _, image_bytes, content_type, captured_at, event = upload.call_args.args
                    self.assertTrue(event)
                    self.assertEqual(content_type, "image/png")
                    np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR), bgr)
                    if name == "disk":
                        self.assertEqual(image_bytes, png)
                    else:
                        self.assertEqual(captured_at, result["captured_at"])
                missing = await agent._handle_command("publish_screenshot_preview", {
                    "node_id": 2, "screenshot_name": "memory", "event_preview": True,
                })
                self.assertEqual(missing["error"], "source screenshot png not found")
                self.assertEqual(upload.call_count, 2)

    async def test_publish_screenshot_preview_uploads_existing_png_in_backend_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            image = np.zeros((2, 2, 3), dtype=np.uint8)
            ok, encoded = cv2.imencode(".png", image)
            self.assertTrue(ok)
            Path(paths.temp_folder, "decision.png").write_bytes(encoded.tobytes())
            agent = CoreAgent(config)
            uploaded: dict[str, object] = {}

            def capture_upload(
                _node_id: int,
                data: bytes,
                content_type: str = "image/jpeg",
                captured_at: str | None = None,
                event_preview: bool = False,
            ) -> None:
                uploaded["data"] = data
                uploaded["content_type"] = content_type
                uploaded["captured_at"] = captured_at
                uploaded["event_preview"] = event_preview

            agent._upload_preview = capture_upload  # type: ignore[method-assign]
            result = await agent._handle_command("publish_screenshot_preview", {
                "node_id": 1,
                "screenshot_name": "decision",
                "captured_at": "2026-05-31T12:34:56",
                "compression_mode": "backend",
                "event_preview": True,
            })

        self.assertTrue(result["uploaded"])
        self.assertEqual(result["screenshot_name"], "decision")
        self.assertEqual(result["compression_mode"], "backend")
        self.assertEqual(uploaded["content_type"], "image/png")
        self.assertEqual(uploaded["captured_at"], "2026-05-31T12:34:56")
        self.assertTrue(uploaded["event_preview"])
        self.assertTrue(bytes(uploaded["data"]).startswith(b"\x89PNG"))

    async def test_publish_screenshot_preview_uploads_existing_png_as_jpeg_in_core_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            image = np.zeros((2, 2, 3), dtype=np.uint8)
            ok, encoded = cv2.imencode(".png", image)
            self.assertTrue(ok)
            Path(paths.temp_folder, "decision.png").write_bytes(encoded.tobytes())
            agent = CoreAgent(config)
            uploaded: dict[str, object] = {}

            def capture_upload(
                _node_id: int,
                data: bytes,
                content_type: str = "image/jpeg",
                captured_at: str | None = None,
                event_preview: bool = False,
            ) -> None:
                uploaded["data"] = data
                uploaded["content_type"] = content_type
                uploaded["captured_at"] = captured_at
                uploaded["event_preview"] = event_preview

            agent._upload_preview = capture_upload  # type: ignore[method-assign]
            result = await agent._handle_command("publish_screenshot_preview", {
                "node_id": 1,
                "screenshot_name": "decision",
                "captured_at": "2026-05-31T12:34:56",
                "compression_mode": "core",
                "quality": 70,
            })

        self.assertTrue(result["uploaded"])
        self.assertEqual(result["compression_mode"], "core")
        self.assertEqual(uploaded["content_type"], "image/jpeg")
        self.assertEqual(uploaded["captured_at"], "2026-05-31T12:34:56")
        self.assertFalse(uploaded["event_preview"])
        self.assertTrue(bytes(uploaded["data"]).startswith(b"\xff\xd8\xff"))

    async def test_upload_preview_marks_event_preview_header(self) -> None:
        agent = CoreAgent(test_config())
        requests: list[httpx.Request] = []

        def receive(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200)

        client = httpx.Client(transport=httpx.MockTransport(receive))
        self.assertIsNone(agent._preview_http_client)
        with patch("run_core_agent.httpx.Client", return_value=client) as create:
            agent._upload_preview(1, b"\x89PNG\r\n\x1a\nevent", "image/png", "2026-06-01T12:00:00", event_preview=True)
            agent._upload_live_preview(1, b"jpeg", "capture-id")
        create.assert_called_once()
        self.assertFalse(create.call_args.kwargs["trust_env"])
        self.assertEqual(create.call_args.kwargs["timeout"], 30.0)
        limits = create.call_args.kwargs["limits"]
        self.assertEqual((limits.max_keepalive_connections, limits.max_connections, limits.keepalive_expiry), (4, 8, 60.0))
        self.assertEqual([request.url.path.rsplit("/", 1)[-1] for request in requests], ["preview", "live-preview"])
        self.assertEqual(requests[0].headers["x-preview-kind"], "event")
        self.assertEqual(requests[0].headers["x-preview-captured-at"], "2026-06-01T12:00:00")
        self.assertEqual(requests[0].headers["x-core-token"], "token")
        self.assertEqual(requests[0].headers["content-type"], "image/png")
        self.assertEqual(requests[0].content, b"\x89PNG\r\n\x1a\nevent")
        agent.close()
        self.assertTrue(client.is_closed)

    async def test_upload_live_preview_uses_requested_content_type(self) -> None:
        agent = CoreAgent(test_config())
        requests: list[httpx.Request] = []

        def receive(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(200)
            if len(requests) == 2:
                return httpx.Response(307)
            raise httpx.ConnectError("offline", request=request)

        with httpx.Client(transport=httpx.MockTransport(receive)) as client:
            agent._preview_http_client = client
            agent._upload_live_preview(1, b"\x89PNG\r\n\x1a\nbody", "capture-id", "session-id", "image/png")
            with self.assertRaisesRegex(RuntimeError, "live preview upload failed: HTTP 307"):
                agent._upload_live_preview(1, b"jpeg", "capture-id")
            with self.assertRaisesRegex(RuntimeError, "preview upload failed: offline"):
                agent._upload_preview(1, b"jpeg")

        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0].headers["content-type"], "image/png")
        self.assertEqual(requests[0].headers["x-preview-capture-id"], "capture-id")
        self.assertEqual(requests[0].headers["x-live-session-id"], "session-id")
        self.assertEqual(requests[0].content, b"\x89PNG\r\n\x1a\nbody")

    async def test_screenshot_failure_updates_last_screenshot_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            paths = EmulatorPaths(
                dnconsole="dnconsole.exe",
                ldconsole="ldconsole.exe",
                ldexe="ld.exe",
                adb="adb.exe",
                temp_folder=temp_dir,
                output_folder="output",
                temp_screenshots="shared",
            )
            config = CoreAgentConfig(
                core_id="default",
                backend_ws_url="ws://127.0.0.1:8000/core/ws",
                backend_http_url="http://127.0.0.1:8000",
                token="token",
                ca_cert=None,
                paths=paths,
                global_settings=test_global_settings(),
            )
            agent = CoreAgent(config)
            agent.commands = FailingScreenshotCommands(paths)  # type: ignore[assignment]

            with self.assertRaisesRegex(RuntimeError, "screenshot command failed"):
                await agent._handle_command("screenshot", {"node_id": 1, "screenshot_name": "manual"})

        self.assertEqual(agent.last_screenshot_status["command"], "screenshot")
        self.assertFalse(agent.last_screenshot_status["moved_to_host"])
        self.assertIn("screenshot command failed", agent.last_screenshot_status["error"])


if __name__ == "__main__":
    unittest.main()
