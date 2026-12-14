from __future__ import annotations

import asyncio
from copy import deepcopy
import io
import json
import logging
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.request import Request
from unittest.mock import patch

import cv2
import numpy as np

from ldplayer2_core.config import EmulatorPaths, GlobalSettings
from ldplayer2_core.config_recovery import (
    ConfigRecoveryError,
    corrupt_config_path,
    last_good_config_path,
    serialize_json,
)
from run_core_agent import (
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

    async def test_launch_and_reboot_apply_cpu_affinity_when_enabled(self) -> None:
        agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
        commands = LaunchFakeCommands()
        affinity = FakeAffinityController()
        agent.commands = commands  # type: ignore[assignment]
        agent.cpu_affinity = affinity  # type: ignore[assignment]

        launch = await agent._handle_command("launch", {"node_id": 1})
        reboot = await agent._handle_command("reboot", {"node_id": 2})

        self.assertEqual(launch["output"], "launch-output")
        self.assertEqual(launch["cpu_affinity"]["status"], "applied")
        self.assertEqual(reboot["output"], "reboot-output")
        self.assertEqual(commands.calls, [("launch", 1), ("reboot", 2)])
        self.assertEqual(
            affinity.calls,
            [
                (1, test_paths().ldconsole, None),
                (2, test_paths().ldconsole, affinity.current_pid),
            ],
        )
        self.assertEqual(affinity.pid_calls, [(2, test_paths().ldconsole)])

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

                self.assertEqual(result["output"], "launch-output")
                self.assertEqual(result["cpu_affinity"]["status"], "warning")
                self.assertEqual(result["cpu_affinity"]["warning_code"], expected_code)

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

            def fail_upload(_node_id: int, _data: bytes) -> None:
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

            def capture_upload(_node_id: int, data: bytes, content_type: str = "image/jpeg") -> None:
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
        requests: list[Request] = []

        class FakeResponse:
            status = 200

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> bool:
                return False

        def fake_urlopen(request: Request, *args: object, **kwargs: object) -> FakeResponse:
            _ = args
            _ = kwargs
            requests.append(request)
            return FakeResponse()

        with patch("run_core_agent.urlopen", fake_urlopen):
            agent._upload_preview(
                1,
                b"\xff\xd8\xffevent",
                "image/jpeg",
                "2026-06-01T12:00:00",
                event_preview=True,
            )

        self.assertEqual(len(requests), 1)
        headers = dict(requests[0].header_items())
        self.assertEqual(headers["X-preview-kind"], "event")

    async def test_upload_live_preview_uses_requested_content_type(self) -> None:
        agent = CoreAgent(test_config())
        requests: list[Request] = []

        class FakeResponse:
            status = 200

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> bool:
                return False

        def fake_urlopen(request: Request, *args: object, **kwargs: object) -> FakeResponse:
            _ = args
            _ = kwargs
            requests.append(request)
            return FakeResponse()

        with patch("run_core_agent.urlopen", fake_urlopen):
            agent._upload_live_preview(
                1,
                b"\x89PNG\r\n\x1a\nbody",
                "capture-id",
                "session-id",
                "image/png",
            )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_header("Content-type"), "image/png")
        self.assertEqual(requests[0].get_header("X-preview-capture-id"), "capture-id")
        self.assertEqual(requests[0].get_header("X-live-session-id"), "session-id")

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
