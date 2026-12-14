from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config import EmulatorPaths, GlobalSettings
from run_core_agent import CoreAgent, CoreAgentConfig


INVALID_SCREENSHOT_NAMES = (
    None,
    123,
    "",
    "../escape",
    'capture";quit',
    "has space",
    "capture.png",
    "a" * 129,
)
INVALID_HTTP_SCREENSHOT_NAMES = tuple(
    value for value in INVALID_SCREENSHOT_NAMES if isinstance(value, str)
)


def _auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/auth/login",
        json={
            "username": api.config.console.auth_username,
            "password": api.config.console.auth_password,
        },
    )
    if response.status_code != 200:
        raise AssertionError(response.text)
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _paths(root: Path) -> EmulatorPaths:
    temp_folder = root / "temp"
    temp_screenshots = root / "shared"
    temp_folder.mkdir(parents=True, exist_ok=True)
    temp_screenshots.mkdir(parents=True, exist_ok=True)
    return EmulatorPaths(
        dnconsole=str(root / "dnconsole.exe"),
        ldconsole=str(root / "ldconsole.exe"),
        ldexe=str(root / "ld.exe"),
        adb=str(root / "adb.exe"),
        temp_folder=str(temp_folder),
        output_folder=str(root / "output"),
        temp_screenshots=str(temp_screenshots),
    )


def _core_agent(
    paths: EmulatorPaths,
    *,
    logger: logging.Logger | None = None,
    test_mode: bool = False,
) -> CoreAgent:
    config = CoreAgentConfig(
        core_id="default",
        backend_ws_url="ws://127.0.0.1:8000/core/ws",
        backend_http_url="http://127.0.0.1:8000",
        token="synthetic-core-token",
        ca_cert=None,
        paths=paths,
        global_settings=GlobalSettings(fps=25, audio=1, fastplay=1, cleanmode=1),
    )
    return CoreAgent(config, logger=logger, test_mode=test_mode)


class RecordingScreenshotCommands:
    def __init__(self, paths: EmulatorPaths) -> None:
        self.paths = paths
        self.calls: list[tuple[str, int | str]] = []

    async def screencap_to_shared_pictures(self, node_id: int, screenshot_name: str) -> str:
        self.calls.append(("screencap", node_id))
        self.calls.append(("screenshot_name", screenshot_name))
        return "captured"

    async def move_shared_screenshot_to_temp(self, screenshot_name: str) -> bool:
        self.calls.append(("move", screenshot_name))
        return True


class SymlinkCreatingScreenshotCommands(RecordingScreenshotCommands):
    def __init__(self, paths: EmulatorPaths, sentinel: Path) -> None:
        super().__init__(paths)
        self.sentinel = sentinel

    async def move_shared_screenshot_to_temp(self, screenshot_name: str) -> bool:
        self.calls.append(("move", screenshot_name))
        (Path(self.paths.temp_folder) / f"{screenshot_name}.png").symlink_to(self.sentinel)
        return True


class RecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(self, data: str) -> None:
        self.messages.append(json.loads(data))


class ScreenshotNameHttpBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_all_http_screenshot_routes_reject_invalid_names_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            screenshot_node = AsyncMock(return_value={"moved": True})
            with (
                patch.object(api, "_configured_core_paths", return_value=commands.paths),
                patch.object(api.task_center, "screenshot_node", new=screenshot_node),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = _auth_headers(client)
                routes = (
                    "/emulators/1/screenshot",
                    "/cores/default/nodes/1/screenshot",
                    "/nodes/1/screenshot",
                )
                for route in routes:
                    for screenshot_name in INVALID_HTTP_SCREENSHOT_NAMES:
                        with self.subTest(route=route, screenshot_name=repr(screenshot_name)):
                            response = client.post(
                                route,
                                params={"screenshot_name": screenshot_name},
                                headers=headers,
                            )
                            self.assertEqual(response.status_code, 422, response.text)
                            if screenshot_name:
                                self.assertNotIn(screenshot_name, response.text)

            self.assertEqual(commands.calls, [])
            screenshot_node.assert_not_awaited()

    def test_all_http_screenshot_routes_accept_exact_length_boundary(self) -> None:
        screenshot_name = "a" * 128
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            screenshot_node = AsyncMock(return_value={"moved": True, "screenshot_name": screenshot_name})
            with (
                patch.object(api, "_configured_core_paths", return_value=commands.paths),
                patch.object(api.task_center, "screenshot_node", new=screenshot_node),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = _auth_headers(client)
                for route in (
                    "/emulators/1/screenshot",
                    "/cores/default/nodes/1/screenshot",
                    "/nodes/1/screenshot",
                ):
                    with self.subTest(route=route):
                        response = client.post(
                            route,
                            params={"screenshot_name": screenshot_name},
                            headers=headers,
                        )
                        self.assertEqual(response.status_code, 200, response.text)

            self.assertEqual(commands.calls, [])
            self.assertEqual(screenshot_node.await_count, 3)

    def test_http_rejects_resolved_symlink_paths_before_local_command(self) -> None:
        for path_field in ("temp_folder", "temp_screenshots"):
            with self.subTest(path_field=path_field), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                paths = _paths(root)
                outside = root / "outside"
                outside.mkdir()
                sentinel = outside / "sentinel.png"
                sentinel.write_bytes(b"sentinel-must-survive")
                candidate = Path(getattr(paths, path_field)) / "sentinel.png"
                try:
                    candidate.symlink_to(sentinel)
                except OSError as error:
                    self.skipTest(f"file symlink is unavailable: {error}")
                commands = RecordingScreenshotCommands(paths)

                with (
                    patch.object(api, "_configured_core_paths", return_value=commands.paths),
                    TestClient(api.app, raise_server_exceptions=False) as client,
                ):
                    response = client.post(
                        "/emulators/1/screenshot",
                        params={"screenshot_name": "sentinel"},
                        headers=_auth_headers(client),
                    )

                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(commands.calls, [])
                self.assertTrue(candidate.is_symlink())
                self.assertEqual(sentinel.read_bytes(), b"sentinel-must-survive")


class ScreenshotNameCoreBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_test_mode_still_skips_malformed_screenshot_commands(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            agent = _core_agent(commands.paths, test_mode=True)
            agent.commands = commands  # type: ignore[assignment]

            result = await agent._handle_command("capture_live_preview", {})

            self.assertTrue(result["skipped_execution"])
            self.assertEqual(commands.calls, [])

    async def test_core_rejects_strict_invalid_name_set_before_commands(self) -> None:
        for screenshot_name in INVALID_SCREENSHOT_NAMES:
            with self.subTest(screenshot_name=repr(screenshot_name)), tempfile.TemporaryDirectory() as temp_dir:
                commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
                agent = _core_agent(commands.paths)
                agent.commands = commands  # type: ignore[assignment]

                with self.assertRaisesRegex(ValueError, "^screenshot name is invalid$"):
                    await agent._handle_command(
                        "screenshot",
                        {"node_id": 1, "screenshot_name": screenshot_name},
                    )

                self.assertEqual(commands.calls, [])

    async def test_core_accepts_exact_length_boundary(self) -> None:
        for screenshot_name in ("a", "capture_01-A", "a" * 128):
            with self.subTest(length=len(screenshot_name)), tempfile.TemporaryDirectory() as temp_dir:
                commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
                agent = _core_agent(commands.paths)
                agent.commands = commands  # type: ignore[assignment]

                result = await agent._handle_command(
                    "screenshot",
                    {"node_id": 1, "screenshot_name": screenshot_name},
                )

                self.assertTrue(result["moved_to_host"])
                self.assertEqual(
                    commands.calls,
                    [
                        ("screencap", 1),
                        ("screenshot_name", screenshot_name),
                        ("move", screenshot_name),
                    ],
                )

    async def test_every_core_screenshot_command_validates_before_dispatch(self) -> None:
        cases = (
            ("screenshot", {"node_id": 1, "screenshot_name": "../escape"}),
            (
                "screenshot_inspect",
                {"node_id": 1, "screenshot_name": "../escape", "previous_screenshot_name": "safe"},
            ),
            ("capture_preview", {"node_id": 1, "screenshot_name": "../escape"}),
            (
                "capture_live_preview",
                {"node_id": 1, "capture_id": "capture_0123456789", "screenshot_name": "../escape"},
            ),
            ("publish_screenshot_preview", {"node_id": 1, "screenshot_name": "../escape"}),
        )
        for command, payload in cases:
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp_dir:
                commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
                agent = _core_agent(commands.paths)
                agent.commands = commands  # type: ignore[assignment]

                with self.assertRaisesRegex(ValueError, "^screenshot name is invalid$"):
                    await agent._handle_command(command, payload)

                self.assertEqual(commands.calls, [])

    async def test_core_validates_previous_screenshot_name_before_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            agent = _core_agent(commands.paths)
            agent.commands = commands  # type: ignore[assignment]

            with self.assertRaisesRegex(ValueError, "^screenshot name is invalid$"):
                await agent._handle_command(
                    "screenshot_inspect",
                    {
                        "node_id": 1,
                        "screenshot_name": "current",
                        "previous_screenshot_name": "../escape",
                    },
                )

            self.assertEqual(commands.calls, [])

    async def test_core_rejects_previous_symlink_before_dispatch_or_stat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = _paths(root)
            sentinel = root / "outside.png"
            sentinel.write_bytes(b"outside-sentinel")
            candidate = Path(paths.temp_folder) / "previous.png"
            try:
                candidate.symlink_to(sentinel)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")
            commands = RecordingScreenshotCommands(paths)
            agent = _core_agent(paths)
            agent.commands = commands  # type: ignore[assignment]

            with self.assertRaisesRegex(ValueError, "^screenshot path is invalid$"):
                await agent._handle_command(
                    "screenshot_inspect",
                    {
                        "node_id": 1,
                        "screenshot_name": "current",
                        "previous_screenshot_name": "previous",
                    },
                )

            self.assertEqual(commands.calls, [])
            self.assertTrue(candidate.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"outside-sentinel")

    async def test_invalid_name_is_not_logged(self) -> None:
        malicious_name = 'capture";quit'
        stream = io.StringIO()
        logger = logging.getLogger(f"screenshot-name-security-{id(self)}")
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        logger.addHandler(logging.StreamHandler(stream))
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            agent = _core_agent(commands.paths, logger=logger)
            agent.commands = commands  # type: ignore[assignment]

            with self.assertRaisesRegex(ValueError, "^screenshot name is invalid$"):
                await agent._handle_command(
                    "screenshot",
                    {"node_id": 1, "screenshot_name": malicious_name},
                )

        self.assertNotIn(malicious_name, stream.getvalue())
        self.assertEqual(commands.calls, [])

    async def test_command_worker_redacts_invalid_name_before_validation(self) -> None:
        malicious_name = 'capture";quit'
        stream = io.StringIO()
        logger = logging.getLogger(f"screenshot-name-worker-security-{id(self)}")
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        logger.addHandler(logging.StreamHandler(stream))
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = RecordingScreenshotCommands(_paths(Path(temp_dir)))
            agent = _core_agent(commands.paths, logger=logger)
            agent.commands = commands  # type: ignore[assignment]
            websocket = RecordingWebSocket()
            queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
            await queue.put({
                "request_id": "invalid-screenshot",
                "command": "screenshot",
                "payload": {"node_id": 1, "screenshot_name": malicious_name},
            })
            await queue.put(None)

            await agent._command_worker(websocket, queue)

        self.assertNotIn(malicious_name, stream.getvalue())
        self.assertEqual(commands.calls, [])
        self.assertEqual(len(websocket.messages), 1)
        self.assertFalse(websocket.messages[0]["ok"])
        self.assertEqual(websocket.messages[0]["error"], "screenshot name is invalid")

    async def test_symlink_source_is_not_read_or_uploaded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = _paths(root)
            sentinel = root / "outside.png"
            sentinel.write_bytes(b"outside-sentinel")
            candidate = Path(paths.temp_folder) / "event.png"
            try:
                candidate.symlink_to(sentinel)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")
            commands = RecordingScreenshotCommands(paths)
            uploads: list[bytes] = []
            agent = _core_agent(paths)
            agent.commands = commands  # type: ignore[assignment]
            agent._upload_preview = lambda _node_id, data, *_args: uploads.append(data)  # type: ignore[method-assign]

            with self.assertRaisesRegex(ValueError, "^screenshot path is invalid$"):
                await agent._handle_command(
                    "publish_screenshot_preview",
                    {
                        "node_id": 1,
                        "screenshot_name": "event",
                        "compression_mode": "backend",
                    },
                )

            self.assertEqual(commands.calls, [])
            self.assertEqual(uploads, [])
            self.assertTrue(candidate.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"outside-sentinel")

    async def test_live_cleanup_does_not_unlink_symlink_outside_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = _paths(root)
            sentinel = root / "outside.png"
            sentinel.write_bytes(b"outside-sentinel")
            candidate = Path(paths.temp_folder) / "live.png"
            try:
                candidate.symlink_to(sentinel)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")
            commands = RecordingScreenshotCommands(paths)
            uploads: list[bytes] = []
            agent = _core_agent(paths)
            agent.commands = commands  # type: ignore[assignment]
            agent._upload_live_preview = lambda _node_id, data, *_args: uploads.append(data)  # type: ignore[method-assign]

            with self.assertRaisesRegex(ValueError, "^screenshot path is invalid$"):
                await agent._handle_command(
                    "capture_live_preview",
                    {
                        "node_id": 1,
                        "capture_id": "capture_0123456789",
                        "screenshot_name": "live",
                        "compression_mode": "backend",
                    },
                )

            self.assertEqual(commands.calls, [])
            self.assertEqual(uploads, [])
            self.assertTrue(candidate.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"outside-sentinel")

    async def test_live_cleanup_rechecks_path_changed_after_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = _paths(root)
            sentinel = root / "outside.png"
            sentinel.write_bytes(b"outside-sentinel")
            candidate = Path(paths.temp_folder) / "live.png"
            probe_link = root / "probe.png"
            try:
                probe_link.symlink_to(sentinel)
                probe_link.unlink()
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")
            commands = SymlinkCreatingScreenshotCommands(paths, sentinel)
            uploads: list[bytes] = []
            agent = _core_agent(paths)
            agent.commands = commands  # type: ignore[assignment]
            agent._upload_live_preview = lambda _node_id, data, *_args: uploads.append(data)  # type: ignore[method-assign]

            with self.assertRaisesRegex(ValueError, "^screenshot path is invalid$"):
                await agent._handle_command(
                    "capture_live_preview",
                    {
                        "node_id": 1,
                        "capture_id": "capture_0123456789",
                        "screenshot_name": "live",
                        "compression_mode": "backend",
                    },
                )

            self.assertNotEqual(commands.calls, [])
            self.assertEqual(uploads, [])
            self.assertTrue(candidate.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"outside-sentinel")


if __name__ == "__main__":
    unittest.main()
