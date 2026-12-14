from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import AsyncMock, call, patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend import api


ROOT = Path(__file__).resolve().parents[1]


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


@contextmanager
def _composition_client() -> TestClient:
    with (
        patch.object(api, "_startup_backend_runtime", new=AsyncMock()),
        patch.object(api, "_shutdown_backend_runtime", new=AsyncMock()),
        patch.object(api, "_mount_frontend", new=unittest.mock.Mock()),
    ):
        application = api.create_app()
        with TestClient(application, raise_server_exceptions=False) as client:
            yield client


class BackendImportBoundaryTests(unittest.TestCase):
    def test_import_and_create_app_have_no_runtime_side_effects(self) -> None:
        script = textwrap.dedent(
            """
            from pathlib import Path
            import tempfile
            from unittest.mock import patch

            import ldplayer2_core
            from backend import notifications
            from ldplayer2_core import config as config_module
            from ldplayer2_core import config_backups
            from ldplayer2_core import config_recovery
            from ldplayer2_core import operational_events
            from ldplayer2_core import remote_commands

            def forbidden(label):
                def fail(*_args, **_kwargs):
                    raise AssertionError(f"runtime side effect during import: {label}")
                return fail

            with tempfile.TemporaryDirectory(prefix="ldp-composition-import-") as temp_dir:
                root = Path(temp_dir)
                with (
                    patch.object(config_module, "PROJECT_ROOT", root),
                    patch.object(config_module, "DEFAULT_CONFIG_PATH", root / "config.json"),
                    patch.object(config_recovery, "load_json_config", side_effect=forbidden("config recovery")),
                    patch.object(ldplayer2_core, "LDPlayerCommandAPI", side_effect=forbidden("local commands")),
                    patch.object(ldplayer2_core, "TaskCenter", side_effect=forbidden("task center")),
                    patch.object(remote_commands, "RemoteCoreRegistry", side_effect=forbidden("core registry")),
                    patch.object(operational_events, "OperationalEventStore", side_effect=forbidden("event store")),
                    patch.object(config_backups, "ConfigBackupStore", side_effect=forbidden("backup store")),
                    patch.object(notifications, "NotificationService", side_effect=forbidden("notification service")),
                ):
                    from backend import api as imported_api

                    assert not hasattr(imported_api, "config")
                    created_app = imported_api.create_app()
                    paths = {
                        route.path
                        for route in created_app.routes
                        if hasattr(route, "path")
                    }
                    assert "/health" in paths
                    assert "/task-center/status" in paths
                    assert "/cores/{core_id}/nodes/{node_id}/launch" in paths
                    assert list(root.iterdir()) == []
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_create_app_registers_complete_api_without_legacy_event_hooks(self) -> None:
        application = api.create_app()
        routes = {
            (method, route.path)
            for route in application.routes
            if isinstance(route, APIRoute)
            for method in route.methods or ()
        }

        self.assertIn(("GET", "/health"), routes)
        self.assertIn(("POST", "/commands/globalsetting"), routes)
        self.assertIn(("POST", "/emulators/{index}/launch"), routes)
        self.assertIn(("POST", "/nodes/{index}/launch"), routes)
        self.assertIn(("POST", "/cores/{core_id}/nodes/{node_id}/launch"), routes)
        self.assertEqual(application.router.on_startup, [])
        self.assertEqual(application.router.on_shutdown, [])

    def test_cors_reads_runtime_config_after_lifespan_initialization(self) -> None:
        origin = api.config.console.cors_origins[0]
        with _composition_client() as client:
            response = client.options(
                "/nodes",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            unauthorized = client.get("/nodes", headers={"Origin": origin})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("access-control-allow-origin"), origin)
        self.assertEqual(unauthorized.status_code, 401, unauthorized.text)
        self.assertEqual(unauthorized.headers.get("access-control-allow-origin"), origin)
        self.assertIn("Origin", unauthorized.headers.get("vary", ""))


class BackendProcessLockTests(unittest.TestCase):
    @staticmethod
    def _lock_types() -> tuple[type[Exception], type[object]]:
        from backend.process_lock import BackendAlreadyRunningError, BackendProcessLock

        return BackendAlreadyRunningError, BackendProcessLock

    def test_second_lock_fails_and_release_allows_reacquire(self) -> None:
        lock_error, lock_type = self._lock_types()
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "data" / "backend.lock"
            first = lock_type(lock_path)
            second = lock_type(lock_path)
            first.acquire()
            try:
                with self.assertRaises(lock_error) as raised:
                    second.acquire()
                self.assertIn(str(os.getpid()), str(raised.exception))
            finally:
                first.release()

            third = lock_type(lock_path)
            third.acquire()
            third.release()

    def test_owner_pid_write_failure_releases_the_lock(self) -> None:
        _lock_error, lock_type = self._lock_types()
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "backend.lock"
            with patch("backend.process_lock.os.getpid", side_effect=RuntimeError("synthetic pid failure")):
                with self.assertRaisesRegex(RuntimeError, "synthetic pid failure"):
                    lock_type(lock_path).acquire()

            replacement = lock_type(lock_path)
            replacement.acquire()
            replacement.release()

    def test_lock_error_does_not_echo_untrusted_lock_contents(self) -> None:
        lock_error, lock_type = self._lock_types()
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "backend.lock"
            first = lock_type(lock_path)
            second = lock_type(lock_path)
            first.acquire()
            try:
                lock_file = first._file
                self.assertIsNotNone(lock_file)
                assert lock_file is not None
                lock_file.seek(0)
                lock_file.truncate()
                lock_file.write("synthetic-untrusted-lock-content\n")
                lock_file.flush()

                with self.assertRaises(lock_error) as raised:
                    second.acquire()
                self.assertNotIn("synthetic-untrusted-lock-content", str(raised.exception))
            finally:
                first.release()

    def test_lifespan_holds_lock_before_initialization(self) -> None:
        lock_error, lock_type = self._lock_types()
        with tempfile.TemporaryDirectory() as temp_dir:
            lock_path = Path(temp_dir) / "backend.lock"
            observed_contention: list[bool] = []

            def initialize() -> None:
                contender = lock_type(lock_path)
                try:
                    contender.acquire()
                except lock_error:
                    observed_contention.append(True)
                else:
                    contender.release()
                    observed_contention.append(False)

            with (
                patch.object(api, "_backend_process_lock_path", return_value=lock_path),
                patch.object(api, "_initialize_backend_runtime", side_effect=initialize),
                patch.object(api, "_mount_frontend"),
                patch.object(api, "_startup_backend_runtime", new=AsyncMock()),
                patch.object(api, "_shutdown_backend_runtime", new=AsyncMock()),
            ):
                with TestClient(api.create_app()) as client:
                    self.assertEqual(client.get("/health").status_code, 200)

            self.assertEqual(observed_contention, [True])

    def test_initialization_and_startup_failures_release_lock(self) -> None:
        _lock_error, lock_type = self._lock_types()
        for failing_stage in ("initialize", "startup"):
            with self.subTest(failing_stage=failing_stage), tempfile.TemporaryDirectory() as temp_dir:
                lock_path = Path(temp_dir) / "backend.lock"
                initialize = unittest.mock.Mock()
                startup = AsyncMock()
                shutdown = AsyncMock()
                if failing_stage == "initialize":
                    initialize.side_effect = RuntimeError("synthetic initialization failure")
                else:
                    startup.side_effect = RuntimeError("synthetic startup failure")

                with (
                    patch.object(api, "_backend_process_lock_path", return_value=lock_path),
                    patch.object(api, "_initialize_backend_runtime", new=initialize),
                    patch.object(api, "_mount_frontend"),
                    patch.object(api, "_startup_backend_runtime", new=startup),
                    patch.object(api, "_shutdown_backend_runtime", new=shutdown),
                ):
                    expected_stage = "initialization" if failing_stage == "initialize" else failing_stage
                    with self.assertRaisesRegex(RuntimeError, f"synthetic {expected_stage} failure"):
                        with TestClient(api.create_app()):
                            pass

                if failing_stage == "initialize":
                    shutdown.assert_not_awaited()
                else:
                    shutdown.assert_awaited_once_with()
                replacement = lock_type(lock_path)
                replacement.acquire()
                replacement.release()


class BackendActionCompositionTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_core_and_legacy_node_routes_share_canonical_actions(self) -> None:
        cases = (
            (
                "launch",
                {},
                "launch_node",
                call(1, mode=api.Mode.Run, core_id="default"),
                "manually launched",
            ),
            (
                "quit",
                {},
                "quit_node",
                call(1, mode=api.Mode.Quit_Good, core_id="default"),
                "manually quit",
            ),
            (
                "reboot",
                {},
                "reboot_node",
                call(1, mode=api.Mode.ReBoot, core_id="default"),
                "manually rebooted",
            ),
            (
                "tap",
                {"json": {"x": 17, "y": 23}},
                "click_node",
                call(1, 17, 23, core_id="default"),
                "manually tapped",
            ),
            (
                "screenshot",
                {"params": {"screenshot_name": "safe_capture"}},
                "screenshot_node",
                call(1, "safe_capture", core_id="default"),
                "screenshot requested",
            ),
        )
        record_event = unittest.mock.Mock()
        with (
            patch.object(api, "_record_event", new=record_event),
            patch.object(api, "_wake_preview_worker"),
            _composition_client() as client,
        ):
            headers = _auth_headers(client)
            for action, request_kwargs, method_name, expected_call, expected_message in cases:
                action_method = AsyncMock(return_value={"action": action, "core_id": "default", "node_id": 1})
                with self.subTest(action=action), patch.object(api.task_center, method_name, new=action_method):
                    responses = [
                        client.post(
                            f"/cores/default/nodes/1/{action}",
                            headers=headers,
                            **request_kwargs,
                        ),
                        client.post(f"/nodes/1/{action}", headers=headers, **request_kwargs),
                        client.post(f"/emulators/1/{action}", headers=headers, **request_kwargs),
                    ]

                    self.assertTrue(
                        all(response.status_code == 200 for response in responses),
                        [response.text for response in responses],
                    )
                    self.assertEqual([response.json() for response in responses], [responses[0].json()] * 3)
                    self.assertEqual(action_method.await_args_list, [expected_call] * 3)
                    action_messages = [
                        call_kwargs["message"]
                        for _call_args, call_kwargs in record_event.call_args_list[-3:]
                    ]
                    self.assertEqual(action_messages, [f"node default:1 {expected_message}"] * 3)

    def test_command_and_emulator_global_routes_only_use_remote_core(self) -> None:
        self.assertFalse(hasattr(api, "local_commands"))
        globalsetting = AsyncMock(return_value="global-output")
        sort_window = AsyncMock(return_value="sort-output")
        quitall = AsyncMock(return_value="quitall-output")
        get_running_list = AsyncMock(return_value=[1, 3])

        with (
            patch.object(api.remote_commands, "globalsetting", new=globalsetting),
            patch.object(api.remote_commands, "sort_window", new=sort_window),
            patch.object(api.remote_commands, "quitall", new=quitall),
            patch.object(api.remote_commands, "get_running_list", new=get_running_list),
            _composition_client() as client,
        ):
            headers = _auth_headers(client)
            responses = (
                client.post("/commands/globalsetting", headers=headers),
                client.post("/commands/sort-window", headers=headers),
                client.post("/emulators/quitall", headers=headers),
                client.get("/emulators/running", headers=headers),
            )

        self.assertEqual([response.status_code for response in responses], [200, 200, 200, 200])
        self.assertEqual(responses[0].json(), {"output": "global-output"})
        self.assertEqual(responses[1].json(), {"output": "sort-output"})
        self.assertEqual(responses[2].json(), {"output": "quitall-output"})
        self.assertEqual(responses[3].json(), {"running": [1, 3]})
        globalsetting.assert_awaited_once_with()
        sort_window.assert_awaited_once_with()
        quitall.assert_awaited_once_with("default")
        get_running_list.assert_awaited_once_with("default")

    def test_remote_command_failures_are_reported_as_service_unavailable(self) -> None:
        quitall = AsyncMock(side_effect=api.RemoteCoreError("synthetic core unavailable"))
        get_running_list = AsyncMock(side_effect=api.RemoteCoreError("synthetic core unavailable"))

        with (
            patch.object(api.remote_commands, "quitall", new=quitall),
            patch.object(api.remote_commands, "get_running_list", new=get_running_list),
            _composition_client() as client,
        ):
            headers = _auth_headers(client)
            quit_response = client.post("/emulators/quitall", headers=headers)
            running_response = client.get("/emulators/running", headers=headers)

        self.assertEqual(quit_response.status_code, 503, quit_response.text)
        self.assertEqual(running_response.status_code, 503, running_response.text)


if __name__ == "__main__":
    unittest.main()
