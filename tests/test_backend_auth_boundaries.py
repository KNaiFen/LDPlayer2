from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend import api
from backend.ops_api import make_ops_router
from ldplayer2_core.config import ConsoleSettings
from ldplayer2_core.remote_commands import PreviewHistoryStore
from tests import BACKEND_TEST_ISOLATION
from tests.helpers import auth_headers, preview_jpeg


class BackendManagementAuthBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        if hasattr(api, "login_attempts"):
            api.login_attempts.clear()

    def tearDown(self) -> None:
        if hasattr(api, "login_attempts"):
            api.login_attempts.clear()

    def test_brand_icons_are_served_without_management_session(self) -> None:
        source_root = Path(__file__).resolve().parents[1]
        application = api.create_app()
        console = replace(api.config.console, frontend_dist="frontend/public")
        with patch.object(api, "PROJECT_ROOT", source_root), patch.object(api, "config", replace(api.config, console=console)):
            api._mount_frontend(application)
            client = TestClient(application)
            for filename, mime_types in [
                ("favicon.svg", {"image/svg+xml"}),
                ("favicon.ico", {"image/vnd.microsoft.icon", "image/x-icon"}),
                ("apple-touch-icon.png", {"image/png"}),
            ]:
                with self.subTest(filename=filename):
                    response = client.get(f"/{filename}")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn(response.headers["content-type"], mime_types)
                    self.assertEqual(response.content, (source_root / "frontend" / "public" / filename).read_bytes())
            client.close()

    def test_console_settings_has_no_usable_default_password(self) -> None:
        self.assertEqual(ConsoleSettings().auth_password, "")

    def test_parse_config_requires_explicit_nonempty_password(self) -> None:
        raw = json.loads(BACKEND_TEST_ISOLATION.config_path.read_text(encoding="utf-8"))

        for password in (None, ""):
            candidate = json.loads(json.dumps(raw))
            if password is None:
                candidate["console"].pop("auth_password")
            else:
                candidate["console"]["auth_password"] = password
            with self.subTest(password=password):
                with self.assertRaisesRegex(ValueError, "console.auth_password"):
                    api.parse_config(candidate)

    def test_non_loopback_bind_rejects_weak_management_credentials(self) -> None:
        weak_cases = (
            ("operator", "short-value"),
            ("operator", "1234567890123456"),
            ("same-identity", "same-identity"),
        )

        for username, password in weak_cases:
            with self.subTest(username=username):
                with self.assertRaisesRegex(ValueError, "management credentials") as raised:
                    api._validate_management_credentials_for_bind("0.0.0.0", username, password)
                self.assertNotIn(password, str(raised.exception))

        api._validate_management_credentials_for_bind(
            "0.0.0.0",
            "operator",
            "long-synthetic-passphrase-47!",
        )
        api._validate_management_credentials_for_bind(
            "0.0.0.0",
            "\u7528\u6237",
            "synthetic-unicode-passphrase-47!",
        )
        api._validate_management_credentials_for_bind("127.0.0.1", "operator", "short-value")

    def test_startup_security_uses_propagated_bind_host(self) -> None:
        weak_config = replace(
            api.config,
            console=replace(
                api.config.console,
                auth_username="operator",
                auth_password="short-value",
            ),
        )

        with (
            patch.object(api, "config", weak_config),
            patch.dict(os.environ, {"LDP_BACKEND_BIND_HOST": "0.0.0.0"}),
            self.assertRaisesRegex(RuntimeError, "management credentials"),
        ):
            api._validate_backend_startup_security()

    def test_non_loopback_settings_update_rejects_a_weak_password(self) -> None:
        current_raw = json.loads(BACKEND_TEST_ISOLATION.config_path.read_text(encoding="utf-8"))

        with (
            patch.dict(os.environ, {"LDP_BACKEND_BIND_HOST": "0.0.0.0"}),
            self.assertRaisesRegex(ValueError, "management credentials"),
        ):
            api._validate_settings_raw(
                {"console": {"auth_password": "short-value"}},
                current_raw,
            )

    def test_settings_update_rejects_non_boolean_auto_restart_flags(self) -> None:
        current_raw = json.loads(BACKEND_TEST_ISOLATION.config_path.read_text(encoding="utf-8"))

        for field_name in ("backend_auto_restart_enabled", "core_auto_restart_enabled"):
            with self.subTest(field_name=field_name):
                with self.assertRaisesRegex(ValueError, f"console.{field_name} must be boolean"):
                    api._validate_settings_raw(
                        {"console": {field_name: "false"}},
                        current_raw,
                    )

    def test_login_failures_are_throttled_without_echoing_credentials(self) -> None:
        username = "synthetic-invalid-user"
        password = "synthetic-invalid-password"
        with TestClient(api.app, raise_server_exceptions=False) as client:
            responses = [
                client.post("/auth/login", json={"username": username, "password": password})
                for _ in range(api.LOGIN_FAILURE_THRESHOLD)
            ]
            blocked_valid_login = client.post(
                "/auth/login",
                json={
                    "username": api.config.console.auth_username,
                    "password": api.config.console.auth_password,
                },
            )

        self.assertTrue(all(response.status_code == 401 for response in responses[:-1]))
        self.assertEqual(responses[-1].status_code, 429, responses[-1].text)
        self.assertEqual(blocked_valid_login.status_code, 429, blocked_valid_login.text)
        self.assertGreaterEqual(int(responses[-1].headers["Retry-After"]), 1)
        for response in (*responses, blocked_valid_login):
            self.assertNotIn(username, response.text)
            self.assertNotIn(password, response.text)

    def test_successful_login_clears_prior_failure_state(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            rejected = client.post(
                "/auth/login",
                json={"username": "synthetic-invalid-user", "password": "synthetic-invalid-password"},
            )
            accepted = client.post(
                "/auth/login",
                json={
                    "username": api.config.console.auth_username,
                    "password": api.config.console.auth_password,
                },
            )

        self.assertEqual(rejected.status_code, 401, rejected.text)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(api.login_attempts, {})

    def test_login_failure_tracking_is_bounded(self) -> None:
        with patch.object(api, "LOGIN_ATTEMPT_MAX_CLIENTS", 4):
            for index in range(5):
                api._record_login_failure(f"synthetic-client-{index}", now=100.0)

        self.assertLessEqual(len(api.login_attempts), 4)

    def test_login_backoff_doubles_after_each_failed_retry(self) -> None:
        client_key = "synthetic-backoff-client"

        delays = [
            api._record_login_failure(client_key, now=100.0),
            api._record_login_failure(client_key, now=100.0),
            api._record_login_failure(client_key, now=100.0),
            api._record_login_failure(client_key, now=101.0),
            api._record_login_failure(client_key, now=103.0),
        ]

        self.assertEqual(delays, [0, 0, 1, 2, 4])

    def test_raw_command_route_is_not_exposed(self) -> None:
        routes = {
            (method, route.path)
            for route in api.app.routes
            if isinstance(route, APIRoute)
            for method in route.methods or ()
        }
        self.assertNotIn(("POST", "/commands/raw"), routes)
        self.assertIn(("POST", "/commands/globalsetting"), routes)
        self.assertIn(("POST", "/commands/sort-window"), routes)

        self.assertFalse(hasattr(api, "local_commands"))
        with TestClient(api.app, raise_server_exceptions=False) as client:
            response = client.post(
                "/commands/raw",
                json={"command": "synthetic-harmless-payload"},
                headers=auth_headers(client),
            )

        self.assertEqual(response.status_code, 404, response.text)

    def test_all_management_http_routes_are_classified_for_auth(self) -> None:
        public_routes = {
            ("GET", "/health"),
            ("POST", "/auth/login"),
            ("POST", "/auth/session"),
            ("POST", "/auth/logout"),
            ("POST", "/cores/{core_id}/nodes/{node_id}/preview"),
            ("POST", "/cores/{core_id}/nodes/{node_id}/live-preview"),
            ("GET", "/cores/{core_id}/ops/artifacts/{artifact_id}"),
        }
        missing: list[str] = []
        for route in api.app.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in route.methods or ():
                if method in {"HEAD", "OPTIONS"}:
                    continue
                key = (method, route.path)
                requires_auth = api._requires_auth(route.path, method)
                if key in public_routes:
                    if requires_auth:
                        missing.append(f"{method} {route.path} should remain public")
                    continue
                if not requires_auth:
                    missing.append(f"{method} {route.path} is not protected")

        self.assertEqual(missing, [])

    def test_only_exact_artifact_download_uses_core_auth(self) -> None:
        exact = "/cores/core-1/ops/artifacts/art-1"
        self.assertFalse(api._requires_auth(exact, "GET"))
        for method, path in (("POST", exact), ("DELETE", exact), ("HEAD", exact),
                             ("POST", "/cores/core-1/ops/artifacts/preview"),
                             ("GET", exact + "/"), ("GET", exact + "/more"),
                             ("GET", "/cores/core-1/ops/jobs"),
                             ("GET", "/cores/core-1/ops/artifacts"), ("GET", "/ops/artifacts")):
            with self.subTest(method=method, path=path):
                self.assertTrue(api._requires_auth(path, method))
        with TestClient(api.app) as client:
            self.assertEqual(client.get(exact).json()["detail"]["code"], "invalid_core_token")
            core = api.config.cores[0]
            actual = f"/cores/{core.id}/ops/artifacts/art-1"
            forbidden = client.get(actual, headers={"X-Core-Token": core.token})
            self.assertEqual(forbidden.status_code, 403)
            self.assertEqual(forbidden.json()["detail"]["code"], "artifact_download_forbidden")

    def test_selected_management_routes_return_401_without_session(self) -> None:
        cases = [
            ("GET", "/docs", None),
            ("GET", "/openapi.json", None),
            ("GET", "/cores/default/nodes/1/action-impact?action=quit", None),
            ("GET", "/metrics/runtime", None),
            ("POST", "/notifications/test-email", {"email": {}, "recipients": ["ops@example.com"]}),
            ("POST", "/cores/default/diagnostics/commands", {}),
            ("GET", "/cores/default/nodes/1/preview/history/summary?bucket_count=64", None),
            ("GET", "/cores/default/nodes/1/preview/history/nearest?target_ms=1780272000000", None),
            ("GET", "/cores/default/nodes/1/preview/history/api-image-1/context", None),
            ("GET", "/dashboard/status", None),
            ("GET", "/nodes", None),
            ("GET", "/nodes/1", None),
            ("PATCH", "/nodes", {"indexes": [1], "state": {"automation_enabled": False}}),
            ("POST", "/nodes/1/launch", {}),
            ("POST", "/cores/default/nodes/1/launch", {}),
            ("GET", "/cores/default/nodes/1/preview/latest", None),
            ("GET", "/cores/default/nodes/1/preview/history", None),
            ("POST", "/viewer/card-preview", {"core_id": "default", "node_id": 1}),
            ("POST", "/viewer/live", {"core_id": "default", "node_id": 1}),
            ("POST", "/viewer/live/missing/ping", None),
            ("GET", "/viewer/live/missing/frame", None),
            ("DELETE", "/viewer/live/missing", None),
            ("GET", "/scheduler/config", None),
            ("PUT", "/scheduler/config", {"modes": [], "plans": []}),
            ("GET", "/settings/config", None),
            ("GET", "/ops/cores/default/shared-system-vmdk", None),
            ("PUT", "/settings/config", {"config": {}}),
            ("POST", "/task-center/start", None),
            ("POST", "/task-center/pause", None),
            ("GET", "/task-center/status", None),
            ("GET", "/emulators/running", None),
            ("POST", "/emulators/quitall", None),
        ]
        with TestClient(api.app, raise_server_exceptions=False) as client:
            for method, path, body in cases:
                with self.subTest(method=method, path=path):
                    response = client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 401, response.text)

    def test_shared_system_vmdk_statuses_and_old_core_capability_gate(self) -> None:
        from dataclasses import replace as dc_replace
        from tests.helpers import make_config

        base = make_config("data/test-shared-vmdk-api.sqlite3")
        core = base.cores[0]
        inspect = AsyncMock(return_value={
            "shared": {"version_id": "v1", "source_path": "source", "source_uuid": "source-uuid",
                       "source_size_bytes": 10, "source_mtime_ns": 20, "path": "shared", "uuid": "shared-uuid",
                       "capacity_bytes": 30, "logical_sha256": "a" * 64, "prepared_at": "2026-01-01T00:00:00Z"},
            "preparation_error": None,
            "runtime": {"shared_readonly": 0, "own_normal": 0, "unknown": 0, "instances": []},
            "cache": {"cached": 0, "compatible": 0, "incompatible": 0, "entries": []},
        })
        jobs = SimpleNamespace(inspect=inspect)
        current_config = dc_replace(base, cores=(core,))
        connections = {}
        registry = SimpleNamespace(config=current_config, connections=connections,
                                   is_current_connection=lambda conn: conn is connections.get(core.id))
        app = FastAPI()
        app.include_router(make_ops_router(lambda: SimpleNamespace(jobs=jobs), lambda: registry, lambda: None))
        path = f"/ops/cores/{core.id}/shared-system-vmdk"

        with TestClient(app) as client:
            self.assertEqual(client.get("/ops/cores/unknown/shared-system-vmdk").status_code, 404)
            offline = client.get(path)
            self.assertEqual((offline.status_code, offline.json()["status"]), (200, "offline"))
            connections[core.id] = SimpleNamespace(capabilities={"ops_v1": True}, revoked_reason=None)
            unsupported = client.get(path)
            self.assertEqual((unsupported.status_code, unsupported.json()["status"]), (200, "unsupported"))
            inspect.assert_not_awaited()

            connection = connections[core.id]
            connection.capabilities.update(headless_shared_system_vmdk=True,
                                           config={"headless_shared_system_vmdk_enabled": True})
            cases = [
                (dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="")), "not_configured"),
                (dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="kit", launch_mode="headless")), "disabled"),
                (dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="kit", launch_mode="standard",
                                                  headless_shared_system_vmdk_enabled=True)), "not_headless"),
                (dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="kit", launch_mode="headless",
                                                  headless_shared_system_vmdk_enabled=True)), "ready"),
            ]
            for configured, expected in cases:
                registry.config = dc_replace(current_config, cores=(configured,))
                result = client.get(path)
                self.assertEqual((result.status_code, result.json()["status"]), (200, expected), result.text)
                self.assertEqual(result.json()["schema_version"], 1)
                self.assertEqual(set(result.json()), {"schema_version", "core_id", "online", "supported", "enabled",
                                                       "launch_mode", "applied_enabled", "effective", "status", "reason",
                                                       "shared", "runtime", "cache"})
                self.assertEqual(set(result.json()["shared"]), {"version_id", "source_path", "source_uuid",
                                                                 "source_size_bytes", "source_mtime_ns", "path", "uuid",
                                                                 "capacity_bytes", "logical_sha256", "prepared_at"})
                self.assertEqual(result.json()["effective"], expected == "ready")
            ready_core = dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="kit", launch_mode="headless",
                                                        headless_shared_system_vmdk_enabled=True))
            registry.config = dc_replace(current_config, cores=(ready_core,))
            for applied in (False, None):
                with self.subTest(applied_enabled=applied):
                    connection.capabilities["config"] = {"headless_shared_system_vmdk_enabled": applied}
                    result = client.get(path).json()
                    self.assertEqual(result["status"], "ready")
                    self.assertIs(result["applied_enabled"], applied)
                    self.assertFalse(result["effective"])
            connection.capabilities["config"] = {"headless_shared_system_vmdk_enabled": True}
            applied_ready = client.get(path).json()
            self.assertTrue(applied_ready["effective"])
            enabled_headless = dc_replace(core, ops=dc_replace(core.ops, toolkit_dir="kit", launch_mode="headless",
                                                               headless_shared_system_vmdk_enabled=True))
            registry.config = dc_replace(current_config, cores=(enabled_headless,))
            inspect.return_value = {"shared": None, "preparation_error": None,
                                    "runtime": {"shared_readonly": 0, "own_normal": 0, "unknown": 0, "instances": []},
                                    "cache": {"cached": 0, "compatible": 0, "incompatible": 0, "entries": []}}
            not_prepared = client.get(path).json()
            self.assertEqual(not_prepared["status"], "not_prepared")
            inspect.return_value["preparation_error"] = "source_missing"
            preparation_failed = client.get(path).json()
            self.assertEqual((preparation_failed["status"], preparation_failed["reason"]),
                             ("preparation_failed", "source_missing"))
            self.assertEqual(inspect.await_args, call(core.id, "shared_system_vmdk"))

    def test_auth_session_still_verifies_token_without_bearer_header(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            token = headers["Authorization"].removeprefix("Bearer ")
            response = client.post("/auth/session", json={"token": token})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True})

    def test_authenticated_management_routes_still_work(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            responses = [
                client.get("/dashboard/status", headers=headers),
                client.get("/nodes", headers=headers),
                client.get("/scheduler/config", headers=headers),
                client.get("/settings/config", headers=headers),
                client.get("/task-center/status", headers=headers),
            ]

        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
        console = responses[3].json()["config"]["console"]
        for key in (
            "preview_thumbnail_max_edge",
            "preview_thumbnail_jpeg_quality",
            "preview_live_max_edge",
            "preview_live_jpeg_quality",
        ):
            self.assertIn(key, console)
        for legacy_key in (
            "preview_small_max_edge",
            "preview_small_jpeg_quality",
            "preview_timeline_max_edge",
            "preview_timeline_jpeg_quality",
        ):
            self.assertNotIn(legacy_key, console)

    def test_preview_upload_uses_core_auth_and_images_require_management_auth(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        prefix = f"/cores/{core.id}/nodes/{node.node_id}/preview"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            registry = api.core_registry
            with (
                patch.object(registry, "preview_dir", root / "previews"),
                patch.object(registry, "preview_history_store", PreviewHistoryStore(root / "history.sqlite3")),
                patch.object(registry, "preview_status", {}),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                rejected = client.post(prefix, content=preview_jpeg(60), headers={"Content-Type": "image/jpeg"})
                self.assertEqual(rejected.status_code, 401, rejected.text)
                accepted = client.post(
                    prefix,
                    content=preview_jpeg(90),
                    headers={"Content-Type": "image/jpeg", "X-Core-Token": core.token},
                )
                self.assertEqual(accepted.status_code, 200, accepted.text)
                headers = auth_headers(client) | {"Accept": "image/jpeg"}
                history = client.get(f"{prefix}/history", headers=headers)
                self.assertEqual(history.status_code, 200, history.text)
                image_id = history.json()["items"][0]["id"]

                for path in (f"{prefix}/latest", f"{prefix}/history/{image_id}", f"{prefix}/history/{image_id}/thumbnail"):
                    with self.subTest(path=path):
                        unauthenticated = client.get(path)
                        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)
                        authenticated = client.get(path, headers=headers)
                        self.assertEqual(authenticated.status_code, 200, authenticated.text)
                        self.assertEqual(authenticated.headers["content-type"], "image/jpeg")


if __name__ == "__main__":
    unittest.main()
