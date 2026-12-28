from __future__ import annotations

import concurrent.futures
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import cv2
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
import numpy as np
from starlette.websockets import WebSocketDisconnect

from backend import api
from tests import BACKEND_TEST_ISOLATION
from tests.backend_isolation import render_test_config
from tests.helpers import auth_headers, preview_jpeg, preview_png
from tests.test_core_agent_test_mode import test_config
from ldplayer2_core.remote_commands import PreviewHistoryStore, RemoteCommandAPI, RemoteCoreError, RemoteCoreRegistry
from run_core_agent import CoreAgent


class FailingWebSocket:
    async def send_text(self, _data: str) -> None:
        raise RuntimeError("send failed")


class RecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.closed: list[tuple[int, str]] = []

    async def send_text(self, data: str) -> None:
        self.messages.append(json.loads(data))

    async def close(self, code: int, reason: str) -> None:
        self.closed.append((code, reason))


class RemoteCoreBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_publishes_new_connection_while_old_send_lock_is_held(self) -> None:
        core = api.config.cores[0]
        registry = RemoteCoreRegistry(api.config)
        old_socket = RecordingWebSocket()
        old_connection = await registry.register(core.id, old_socket)  # type: ignore[arg-type]
        await old_connection.send_lock.acquire()
        pending = asyncio.get_running_loop().create_future()
        old_connection.pending["pending"] = pending

        try:
            new_socket = RecordingWebSocket()
            new_connection = await asyncio.wait_for(
                registry.register(core.id, new_socket), timeout=0.1,  # type: ignore[arg-type]
            )
            self.assertIs(registry.connections[core.id], new_connection)
            self.assertTrue(pending.done())
            with self.assertRaisesRegex(RemoteCoreError, "core reconnected"):
                await pending
            self.assertEqual(old_socket.closed, [])
            old_connection.send_lock.release()
            await registry.close_connection_cleanup_tasks()
            self.assertEqual(old_socket.closed, [(1008, "core reconnected")])
        finally:
            if old_connection.send_lock.locked():
                old_connection.send_lock.release()
            await registry.unregister(core.id)

    async def test_core_ws_publishes_only_after_hello_send_and_reconciles_with_reader_running(self) -> None:
        core = api.config.cores[0]
        registry = RemoteCoreRegistry(api.config)
        old_socket = RecordingWebSocket()
        old_connection = await registry.register(core.id, old_socket)  # type: ignore[arg-type]
        pending = asyncio.get_running_loop().create_future()
        old_connection.pending["old"] = pending
        reconciled = asyncio.Event()
        hello_started = asyncio.Event()
        hello_release = asyncio.Event()

        for fail_send in (True, False):
            with self.subTest(fail_send=fail_send):
                websocket = AsyncMock()
                hello_started.clear()
                hello_release.clear()
                messages = 0

                async def receive() -> dict:
                    nonlocal messages
                    messages += 1
                    if messages == 1:
                        return {"type": "core.hello", "payload": {"core_id": core.id, "token": core.token}}
                    await asyncio.wait_for(reconciled.wait(), 1)
                    raise WebSocketDisconnect()

                async def send_hello(message: dict) -> None:
                    self.assertEqual(message["type"], "core.hello.ok")
                    self.assertEqual(message["payload"]["preview_jpeg_quality"], api.config.console.preview_jpeg_quality)
                    self.assertEqual(message["payload"]["config"], registry.core_config_payload(core.id))
                    hello_started.set()
                    await hello_release.wait()
                    if fail_send:
                        raise RuntimeError("send failed")

                async def reconcile() -> None:
                    self.assertIs(registry.connections[core.id].websocket, websocket)
                    self.assertEqual(messages, 2)
                    reconciled.set()

                websocket.receive_json.side_effect = receive
                websocket.send_json.side_effect = send_hello
                with (
                    patch.object(api, "core_registry", registry),
                    patch.object(api.task_center, "reconcile_node_tombstones", side_effect=reconcile) as cleanup,
                    patch.object(api, "_wake_preview_worker") as wake,
                    patch.object(api, "_record_event"),
                ):
                    handling = asyncio.create_task(api.core_ws(websocket))
                    await asyncio.wait_for(hello_started.wait(), 1)
                    self.assertIs(registry.connections[core.id], old_connection)
                    self.assertFalse(pending.done())
                    self.assertEqual(old_socket.closed, [])
                    hello_release.set()
                    await asyncio.wait_for(handling, 2)
                    if fail_send:
                        self.assertIs(registry.connections[core.id], old_connection)
                        self.assertFalse(pending.done())
                        cleanup.assert_not_awaited()
                        wake.assert_not_called()
                    else:
                        cleanup.assert_awaited_once()
                        wake.assert_called_once_with("core_connect")
                        self.assertEqual(old_socket.closed, [(1008, "core reconnected")])
                        with self.assertRaisesRegex(RemoteCoreError, "core reconnected"):
                            await pending

    async def test_slow_core_hello_cannot_replace_newer_connection(self) -> None:
        core = api.config.cores[0]
        registry = RemoteCoreRegistry(api.config)
        slow_socket = AsyncMock()
        slow_socket.receive_json.return_value = {"type": "core.hello", "payload": {"core_id": core.id, "token": core.token}}
        slow_hello_started = asyncio.Event()
        release_slow_hello = asyncio.Event()

        async def send_hello(_message: dict) -> None:
            slow_hello_started.set()
            await release_slow_hello.wait()

        slow_socket.send_json.side_effect = send_hello
        with patch.object(api, "core_registry", registry):
            slow_handler = asyncio.create_task(api.core_ws(slow_socket))
            await asyncio.wait_for(slow_hello_started.wait(), 1)
            newer = await registry.register(core.id, RecordingWebSocket())  # type: ignore[arg-type]
            release_slow_hello.set()
            await asyncio.wait_for(slow_handler, 1)

        self.assertIs(registry.connections[core.id], newer)
        slow_socket.close.assert_awaited_once_with(code=1008, reason="core connection superseded")

    async def test_preview_upload_revalidates_policy_after_reading_body(self) -> None:
        core = api.config.cores[0]
        node = next(node for node in api.config.nodes if node.core_id == core.id)
        data = preview_jpeg(90)
        for change, expected_status in (("removed", 404), ("tombstone", 404), ("rotated", 401)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp_dir:
                registry = RemoteCoreRegistry(api.config)
                registry.preview_dir = Path(temp_dir)
                tombstones: dict[str, object] = {}

                async def receive() -> dict:
                    if change == "removed":
                        registry.update_config(replace(api.config, nodes=tuple(item for item in api.config.nodes if item.key != node.key)))
                    elif change == "tombstone":
                        tombstones[node.key] = object()
                    else:
                        rotated = replace(core, token=core.token + "-rotated")
                        registry.update_config(replace(api.config, cores=(rotated, *api.config.cores[1:])))
                    return {"type": "http.request", "body": data, "more_body": False}

                request = Request({"type": "http", "headers": [(b"content-type", b"image/jpeg")]}, receive)
                with patch.object(api, "core_registry", registry), patch.object(api.task_center, "node_tombstones", tombstones):
                    with self.assertRaises(HTTPException) as rejected:
                        await api.upload_node_preview(
                            core.id, node.node_id, request, core.token, None, None,
                        )
                self.assertEqual(rejected.exception.status_code, expected_status)
                self.assertEqual(list(registry.preview_dir.iterdir()), [])

    async def test_core_config_payload_includes_cpu_affinity_setting(self) -> None:
        enabled_core = replace(api.config.cores[0], cpu_affinity_enabled=True)
        config = replace(
            api.config,
            cores=(enabled_core, *api.config.cores[1:]),
        )
        registry = RemoteCoreRegistry(config)

        payload = registry.core_config_payload(enabled_core.id)

        self.assertTrue(payload["cpu_affinity_enabled"])

    async def test_transient_preview_command_uses_dedicated_live_tier_and_capture_binding(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        with patch.object(registry, "request", new=AsyncMock(return_value={"uploaded": True})) as request:
            result = await commands.capture_live_preview(
                1,
                "capture-1",
                compression_mode="backend",
                quality=61,
                max_edge=333,
                session_id="session-1",
                core_id="default",
                max_queue_age_ms=12345,
            )

        self.assertTrue(result["uploaded"])
        payload = request.await_args.args[2]
        self.assertEqual(payload["capture_id"], "capture-1")
        self.assertEqual(payload["session_id"], "session-1")
        self.assertEqual(payload["max_queue_age_ms"], 12345)
        self.assertEqual(payload["compression_mode"], "backend")
        self.assertEqual(payload["max_edge"], 333)
        self.assertEqual(payload["quality"], 61)

    async def test_transient_preview_snapshots_compression_settings_across_hot_update(self) -> None:
        original_config = api.config
        initial_config = replace(
            original_config,
            console=replace(
                original_config.console,
                preview_compression_mode="backend",
                preview_live_max_edge=321,
                preview_live_jpeg_quality=54,
            ),
        )
        updated_config = replace(
            initial_config,
            console=replace(
                initial_config.console,
                preview_compression_mode="core",
                preview_live_max_edge=654,
                preview_live_jpeg_quality=78,
            ),
        )
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        snapshots: list[dict[str, object]] = []

        async def fake_capture(_node_id: int, capture_id: str, **kwargs: object) -> dict[str, object]:
            with api.preview_capture_lock:
                capture = api.pending_preview_captures[capture_id]
                snapshots.append({
                    "command": dict(kwargs),
                    "capture": dict(capture),
                })
            if len(snapshots) == 1:
                first_started.set()
                await release_first.wait()
            capture["future"].set_result(preview_jpeg(40 + len(snapshots)))
            return {"uploaded": True}

        with (
            patch.object(api, "config", initial_config),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=fake_capture),
        ):
            first = asyncio.create_task(
                api._capture_transient_preview(kind="card", core_id="default", node_id=1)
            )
            await asyncio.wait_for(first_started.wait(), timeout=1)
            api.config = updated_config
            release_first.set()
            await first
            await api._capture_transient_preview(kind="card", core_id="default", node_id=1)

        expected = [
            ("backend", 321, 54),
            ("core", 654, 78),
        ]
        self.assertEqual(len(snapshots), 2)
        for snapshot, (mode, max_edge, quality) in zip(snapshots, expected, strict=True):
            command = snapshot["command"]
            capture = snapshot["capture"]
            self.assertEqual(command["compression_mode"], mode)
            self.assertEqual(command["max_edge"], max_edge)
            self.assertEqual(command["quality"], quality)
            self.assertEqual(capture["compression_mode"], mode)
            self.assertEqual(capture["preview_live_max_edge"], max_edge)
            self.assertEqual(capture["preview_live_jpeg_quality"], quality)

    async def test_request_cleans_pending_when_websocket_send_fails(self) -> None:
        connection = await api.core_registry.register("default", FailingWebSocket())  # type: ignore[arg-type]
        try:
            with self.assertRaises(RuntimeError):
                await api.core_registry.request("default", "launch", {"node_id": 1}, timeout=1)
            self.assertEqual(connection.pending, {})
        finally:
            await api.core_registry.unregister("default", connection)

    async def test_cancelled_request_removes_pending_future(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        websocket = RecordingWebSocket()
        connection = await registry.register("default", websocket)  # type: ignore[arg-type]
        try:
            request = asyncio.create_task(
                registry.request("default", "capture_live_preview", {"node_id": 1}, timeout=30)
            )
            for _ in range(20):
                if websocket.messages:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(connection.pending)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertEqual(connection.pending, {})
        finally:
            await registry.unregister("default", connection)

    async def test_stale_core_disconnect_does_not_cancel_reconnected_core_capture(self) -> None:
        old_connection = await api.core_registry.register("default", RecordingWebSocket())  # type: ignore[arg-type]
        new_connection = await api.core_registry.register("default", RecordingWebSocket())  # type: ignore[arg-type]
        capture_id, future = api._register_preview_capture(
            kind="card",
            core_id="default",
            node_id=1,
            session_id=None,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="core",
            preview_live_max_edge=480,
            preview_live_jpeg_quality=65,
        )
        try:
            disconnected = await api._handle_core_disconnect("default", old_connection)

            self.assertFalse(disconnected)
            self.assertIs(api.core_registry.connections["default"], new_connection)
            self.assertIn(capture_id, api.pending_preview_captures)
            self.assertFalse(future.done())
        finally:
            api._discard_preview_capture(capture_id, "test cleanup")
            await api.core_registry.unregister("default", new_connection)

    async def test_normal_remote_commands_reject_test_mode_core(self) -> None:
        connection = await api.core_registry.register("default", FailingWebSocket(), {"test_mode": True})  # type: ignore[arg-type]
        try:
            with self.assertRaises(RemoteCoreError) as context:
                await api.remote_commands.launch(1, core_id="default")
            self.assertIn("test mode", str(context.exception))
        finally:
            await api.core_registry.unregister("default", connection)

    async def test_task_center_core_availability_excludes_test_mode_core(self) -> None:
        connection = await api.core_registry.register("default", RecordingWebSocket(), {"test_mode": True})  # type: ignore[arg-type]
        try:
            self.assertTrue(api.core_registry.is_test_mode("default"))
            self.assertFalse(api.task_center._core_available("default"))
            self.assertFalse(api.task_center._any_core_available())
        finally:
            await api.core_registry.unregister("default", connection)

    async def test_remote_command_broadcasts_skip_test_mode_cores(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        production = await registry.register("default", RecordingWebSocket())  # type: ignore[arg-type]
        diagnostic = await registry.register("diagnostic", RecordingWebSocket(), {"test_mode": True})  # type: ignore[arg-type]
        calls: list[tuple[str, str]] = []

        async def fake_request(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None, *, allow_test_mode: bool = False) -> dict[str, object]:
            _ = payload
            _ = timeout
            _ = allow_test_mode
            calls.append((core_id, command))
            return {"output": f"{core_id}:{command}"}

        try:
            registry.request = fake_request  # type: ignore[method-assign]
            await commands.quitall()
            await commands.adb_restart()
            await commands.delete_all_temp_files()
        finally:
            await registry.unregister("default", production)
            await registry.unregister("diagnostic", diagnostic)

        self.assertEqual(
            calls,
            [
                ("default", "quitall"),
                ("default", "adb_restart"),
                ("default", "delete_all_temp_files"),
            ],
        )

    async def test_remote_quitall_scopes_to_the_requested_core(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        calls: list[tuple[str, str]] = []

        async def fake_request(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None, *, allow_test_mode: bool = False) -> dict[str, object]:
            _ = payload
            _ = timeout
            _ = allow_test_mode
            calls.append((core_id, command))
            return {"output": "scoped"}

        registry.request = fake_request  # type: ignore[method-assign]

        output = await commands.quitall("default")

        self.assertEqual(output, "scoped")
        self.assertEqual(calls, [("default", "quitall")])

    async def test_remote_start_app_sends_structured_payload(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        requests: list[tuple[str, dict[str, object] | None]] = []

        async def fake_request(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None, *, allow_test_mode: bool = False) -> dict[str, object]:
            _ = core_id
            _ = timeout
            _ = allow_test_mode
            requests.append((command, payload))
            return {"output": "started"}

        registry.request = fake_request  # type: ignore[method-assign]

        output = await commands.start_app(7, "com.example.app", activity=".MainActivity", core_id="default")

        self.assertEqual(output, "started")
        self.assertEqual(requests, [
            (
                "start_app",
                {"node_id": 7, "package_name": "com.example.app", "activity": ".MainActivity"},
            )
        ])

    async def test_remote_screenshot_move_result_uses_core_response(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        requests: list[tuple[str, dict[str, object] | None]] = []

        async def fake_request(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None, *, allow_test_mode: bool = False) -> dict[str, object]:
            _ = core_id
            _ = timeout
            _ = allow_test_mode
            requests.append((command, payload))
            return {
                "output": "screenshot command output",
                "moved_to_host": False,
                "screenshot_name": "manual",
            }

        registry.request = fake_request  # type: ignore[method-assign]

        output = await commands.screencap_to_shared_pictures(1, "manual", core_id="default")
        moved = await commands.move_shared_screenshot_to_temp("manual", core_id="default")

        self.assertEqual(output, "screenshot command output")
        self.assertFalse(moved)
        self.assertEqual(requests, [("screenshot", {"node_id": 1, "screenshot_name": "manual"})])

    async def test_publish_screenshot_preview_marks_event_payload(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        commands = RemoteCommandAPI(registry)
        requests: list[tuple[str, dict[str, object] | None]] = []

        async def fake_request(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None, *, allow_test_mode: bool = False) -> dict[str, object]:
            _ = core_id
            _ = timeout
            _ = allow_test_mode
            requests.append((command, payload))
            return {"uploaded": True}

        registry.request = fake_request  # type: ignore[method-assign]

        result = await commands.publish_screenshot_preview(
            7,
            "decision",
            captured_at="2026-06-01T12:00:00",
            core_id="default",
            event_preview=True,
        )

        self.assertTrue(result["uploaded"])
        self.assertEqual(requests, [
            (
                "publish_screenshot_preview",
                {
                    "node_id": 7,
                    "quality": 80,
                    "max_edge": 0,
                    "screenshot_name": "decision",
                    "captured_at": "2026-06-01T12:00:00",
                    "compression_mode": "core",
                    "event_preview": True,
                },
            )
        ])


class DashboardIdentityTests(unittest.TestCase):
    def test_anomaly_ranking_preserves_full_node_identity(self) -> None:
        node = next(iter(api.task_center.nodes.values()))
        node.health_status = "critical"
        node.need_reboot = True
        try:
            ranking = api.task_center.get_dashboard_status()["anomaly_ranking"]
            ranked = next(item for item in ranking if item["index"] == node.index)
            self.assertEqual(ranked["core_id"], node.core_id)
            self.assertEqual(ranked["node_id"], node.node_id)
            self.assertEqual(ranked["node_key"], node.key)
        finally:
            node.health_status = "idle"
            node.need_reboot = False


class LegacyNodeEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_legacy_node_actions_return_503_when_remote_core_is_unavailable(self) -> None:
        async def raise_remote_error(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise RemoteCoreError("core is not connected: default")

        endpoints = [
            ("launch_node", "/nodes/1/launch", {}),
            ("quit_node", "/nodes/1/quit", {}),
            ("reboot_node", "/nodes/1/reboot", {}),
            ("click_node", "/nodes/1/tap", {"x": 1, "y": 2}),
            ("screenshot_node", "/nodes/1/screenshot", {}),
        ]
        for method_name, path, body in endpoints:
            with self.subTest(path=path):
                with patch.object(api.task_center, method_name, raise_remote_error):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.post(path, headers=headers, json=body)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertIn("core is not connected", response.text)


class InvalidCoreIdBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_core_node_http_routes_reject_invalid_core_id_without_500(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            responses = [
                client.get("/cores/bad$core/nodes/1", headers=headers),
                client.get("/cores/bad$core/nodes/1/preview/latest", headers=headers),
                client.get("/cores/bad$core/nodes/1/preview/history", headers=headers),
                client.post("/cores/bad$core/nodes/1/launch", headers=headers, json={}),
            ]
        for response in responses:
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("core_id is invalid", response.text)

    def test_core_ws_rejects_invalid_core_id_with_policy_violation(self) -> None:
        with TestClient(api.app) as client:
            with client.websocket_connect("/core/ws") as ws:
                ws.send_json({"type": "core.hello", "payload": {"core_id": "bad$core", "token": "x"}})
                executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    future = executor.submit(ws.receive_json)
                    with self.assertRaises(WebSocketDisconnect) as context:
                        future.result(timeout=2)
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
        self.assertEqual(context.exception.code, 1008)

    def test_core_ws_closes_when_hello_is_not_sent_before_timeout(self) -> None:
        with patch.object(api, "CORE_WS_HELLO_TIMEOUT_SECONDS", 0.01, create=True):
            with TestClient(api.app) as client:
                with client.websocket_connect("/core/ws") as ws:
                    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                    try:
                        future = executor.submit(ws.receive_json)
                        with self.assertRaises(WebSocketDisconnect) as context:
                            future.result(timeout=1)
                    finally:
                        executor.shutdown(wait=False, cancel_futures=True)
        self.assertEqual(context.exception.code, 1008)


class CoreDiagnosticsEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_core_diagnostics_returns_503_when_core_is_offline(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            response = client.post("/cores/default/diagnostics/commands", headers=headers, json={})

        self.assertEqual(response.status_code, 503, response.text)

    def test_core_diagnostics_requires_test_mode_core(self) -> None:
        async def run_case() -> int:
            connection = await api.core_registry.register("default", RecordingWebSocket())  # type: ignore[arg-type]
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.post("/cores/default/diagnostics/commands", headers=headers, json={})
                return response.status_code
            finally:
                await api.core_registry.unregister("default", connection)

        self.assertEqual(asyncio.run(run_case()), 409)

    def test_core_diagnostics_returns_per_command_report(self) -> None:
        calls: list[tuple[str, str, dict[str, object]]] = []

        async def fake_request_diagnostic(core_id: str, command: str, payload: dict[str, object] | None = None, timeout: int | None = None) -> dict[str, object]:
            _ = timeout
            calls.append((core_id, command, payload or {}))
            return {
                "command": command,
                "payload": payload or {},
                "test_mode": True,
            }

        async def run_case() -> dict[str, object]:
            connection = await api.core_registry.register("default", RecordingWebSocket(), {"test_mode": True})  # type: ignore[arg-type]
            try:
                with patch.object(api.core_registry, "request_diagnostic", fake_request_diagnostic, create=True):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.post(
                            "/cores/default/diagnostics/commands",
                            headers=headers,
                            json={"node_id": 7, "commands": ["diagnostic_ping", "launch"]},
                        )
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()
            finally:
                await api.core_registry.unregister("default", connection)

        body = asyncio.run(run_case())

        self.assertTrue(body["ok"])
        self.assertEqual(body["core_id"], "default")
        self.assertEqual([item["command"] for item in body["results"]], ["diagnostic_ping", "launch"])
        self.assertEqual(calls[0], ("default", "diagnostic_ping", {"node_id": 7}))
        self.assertEqual(calls[1], ("default", "launch", {"node_id": 7}))


class PreviewUploadBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_preview_upload_rejects_node_that_is_not_configured_for_core(self) -> None:
        config = api.config
        core = config.cores[0]
        max_node_id = max(node.node_id for node in config.nodes if node.core_id == core.id)
        unknown_node_id = max_node_id + 10000

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{unknown_node_id}/preview",
                content=b"not really a jpg",
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                },
            )

        self.assertEqual(response.status_code, 404, response.text)

    def test_latest_preview_rejects_stale_file_for_unconfigured_node(self) -> None:
        config = api.config
        core = config.cores[0]
        max_node_id = max(node.node_id for node in config.nodes if node.core_id == core.id)
        unknown_node_id = max_node_id + 20000
        stale_path = api.core_registry.preview_path(core.id, unknown_node_id)
        stale_path.parent.mkdir(parents=True, exist_ok=True)
        stale_path.write_bytes(b"stale preview")
        try:
            with TestClient(api.app) as client:
                headers = auth_headers(client)
                response = client.get(
                    f"/cores/{core.id}/nodes/{unknown_node_id}/preview/latest",
                    headers=headers,
                )
            self.assertEqual(response.status_code, 404, response.text)
        finally:
            stale_path.unlink(missing_ok=True)

    def test_preview_upload_rejects_node_that_belongs_to_a_different_core(self) -> None:
        config = api.config
        core = config.cores[0]
        foreign_core = replace(core, id="foreign", name="Foreign Core")
        foreign_node = replace(config.nodes[0], core_id=foreign_core.id)
        patched_config = replace(
            config,
            cores=(core, foreign_core),
            nodes=(foreign_node, *config.nodes[1:]),
        )

        with patch.object(api, "config", patched_config), patch.object(api.core_registry, "config", patched_config):
            with TestClient(api.app) as client:
                response = client.post(
                    f"/cores/{core.id}/nodes/{foreign_node.node_id}/preview",
                    content=b"not really a jpg",
                    headers={
                        "Content-Type": "image/jpeg",
                        "X-Core-Token": core.token,
                    },
                )

        self.assertEqual(response.status_code, 404, response.text)


class LivePreviewLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        api.active_auth_tokens.clear()
        if api.live_session is not None:
            await api._stop_live_session(str(api.live_session["session_id"]), "test_cleanup")
        api.ended_live_sessions.clear()
        self.core = api.config.cores[0]
        self.node_config = next(item for item in api.config.nodes if item.core_id == self.core.id)
        self.node = api.task_center.nodes[self.node_config.key]
        self.previous_status = self.node.status
        self.node.status = True
        self.connection = await api.core_registry.register(self.core.id, RecordingWebSocket())  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        if api.live_session is not None:
            await api._stop_live_session(str(api.live_session["session_id"]), "test_cleanup")
        await api.core_registry.unregister(self.core.id, self.connection)
        self.node.status = self.previous_status
        api.ended_live_sessions.clear()

    async def test_live_session_is_global_pauses_preview_and_never_accumulates_frames(self) -> None:
        capture_started = asyncio.Event()
        release_capture = asyncio.Event()
        capture_calls = 0
        ordinary_preview_calls = 0

        async def fake_live_capture(*_args, **_kwargs) -> dict[str, object]:  # type: ignore[no-untyped-def]
            nonlocal capture_calls
            capture_calls += 1
            capture_started.set()
            await release_capture.wait()
            return {"uploaded": True}

        async def fake_preview_capture(*_args, **_kwargs) -> dict[str, object]:  # type: ignore[no-untyped-def]
            nonlocal ordinary_preview_calls
            ordinary_preview_calls += 1
            return {"uploaded": True}

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=fake_live_capture),
            patch.object(api.remote_commands, "capture_preview", side_effect=fake_preview_capture),
            patch.object(api, "LIVE_PREVIEW_REFRESH_SECONDS", 0.05),
        ):
            status = await api.start_live_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )
            await asyncio.wait_for(capture_started.wait(), timeout=1)
            await asyncio.sleep(api.LIVE_PREVIEW_REFRESH_SECONDS * 2)
            self.assertEqual(capture_calls, 1)
            self.assertTrue(api._live_session_is_active())
            self.assertTrue(api.preview_worker_status()["paused"])
            self.assertEqual(api._preview_health_for_node(self.node)["state"], "live")
            renewed = await api.ping_live_preview(status["session_id"], None)
            self.assertGreater(
                datetime.fromisoformat(renewed["lease_expires_at"]),
                datetime.fromisoformat(status["lease_expires_at"]),
            )
            await api._request_preview_round()
            self.assertEqual(ordinary_preview_calls, 0)
            with self.assertRaises(api.HTTPException) as conflict:
                await api.start_live_preview(
                    api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                    None,
                )
            self.assertEqual(conflict.exception.status_code, 409)
            stopped = await api.stop_live_preview(status["session_id"], None)

        self.assertEqual(stopped["state"], "stopped")
        self.assertIsNone(api.live_session)
        self.assertFalse(api.preview_worker_status()["paused"])
        self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_closed")
        with self.assertRaises(api.HTTPException) as ended:
            await api.ping_live_preview(status["session_id"], None)
        self.assertEqual(ended.exception.status_code, 410)

    async def test_live_session_watchdog_expires_lease_and_stops_when_node_stops(self) -> None:
        async def fake_live_capture(*_args, **_kwargs) -> dict[str, object]:  # type: ignore[no-untyped-def]
            return {"uploaded": True}

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=fake_live_capture),
            patch.object(api, "LIVE_PREVIEW_WATCHDOG_SECONDS", 0.05),
        ):
            status = await api.start_live_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )
            self.assertIsNotNone(api.live_session)
            self.assertIsNone(
                await api._stop_live_session(status["session_id"], "lease_expired", only_if_invalid=True)
            )
            self.assertIsNotNone(api.live_session)
            api.live_session["lease_expires_at"] = datetime.now() + timedelta(milliseconds=30)  # type: ignore[index]
            watchdog = api.live_lease_task
            assert watchdog is not None
            await asyncio.wait_for(watchdog, timeout=2)
            self.assertIsNone(api.live_session)
            self.assertIn(status["session_id"], api.ended_live_sessions)

            second = await api.start_live_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )
            self.node.status = False
            watchdog = api.live_lease_task
            assert watchdog is not None
            await asyncio.wait_for(watchdog, timeout=2)

        self.assertIsNone(api.live_session)
        self.assertIn(second["session_id"], api.ended_live_sessions)
        self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_node_stopped")

    async def test_live_command_timeout_ends_session_without_queuing_another_frame(self) -> None:
        capture_calls = 0

        async def fake_live_capture(*_args, **_kwargs) -> dict[str, object]:  # type: ignore[no-untyped-def]
            nonlocal capture_calls
            capture_calls += 1
            raise asyncio.TimeoutError

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=fake_live_capture),
        ):
            status = await api.start_live_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )
            for _ in range(20):
                if api.live_session is None:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

        self.assertIsNone(api.live_session)
        self.assertEqual(capture_calls, 1)
        self.assertIn(status["session_id"], api.ended_live_sessions)
        self.assertEqual(api.preview_worker_state["last_wakeup_reason"], "live_preview_frame_timeout")


class PreviewGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = RemoteCoreRegistry(api.config)
        self.registry.preview_dir = root / "previews"
        self.registry.preview_history_store = PreviewHistoryStore(root / "history.sqlite3")
        self.core = api.config.cores[0]
        self.node = next(node for node in api.task_center.nodes.values() if node.core_id == self.core.id)
        self.connection = await self.registry.register(self.core.id, RecordingWebSocket())
        self.enterContext(patch.object(api, "core_registry", self.registry))
        self.enterContext(patch.object(api, "_configured_preview_nodes", return_value=[self.node]))
        self.enterContext(patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}))
        self.enterContext(patch.object(api, "preview_worker_state", {}))
        self.enterContext(patch.object(api, "preview_round_cursors", {}))
        self.enterContext(patch.object(api, "live_session", None))
        self.enterContext(patch.object(self.node, "status", True))
        self.enterContext(patch.object(self.node, "start_times", time.time() - 1200))
        self.enterContext(patch.object(self.node, "last_reboot_time", None))
        self.events = self.enterContext(patch.object(api, "_record_event"))
        self.running = self.enterContext(patch.object(api.remote_commands, "get_running_list",
                                                     AsyncMock(return_value=[self.node.node_id])))
        self.capture = self.enterContext(patch.object(api.remote_commands, "capture_preview", AsyncMock()))
        self.ids = self.core.id, self.node.node_id

    async def upload(self, when, data, request_id=None, kind=None):
        headers = [] if request_id is None else [(b"x-preview-request-id", request_id.encode())]
        request = Request({"type": "http", "headers": headers}, receive=AsyncMock(return_value={
            "type": "http.request", "body": data, "more_body": False,
        }))
        return await api.upload_node_preview(*self.ids, request, self.core.token, when.isoformat(), kind)

    async def test_preview_request_id_passes_core_ws_validation(self):
        async def reply(data):
            await self.registry.handle_message(self.connection, {
                "type": "command.result", "request_id": json.loads(data)["request_id"],
                "ok": True, "payload": {"uploaded": True},
            })

        self.capture.side_effect = RemoteCommandAPI(self.registry).capture_preview
        with patch.object(self.connection.websocket, "send_text", side_effect=reply) as send:
            for prefix in ("-", "_"):
                with self.subTest(prefix=prefix), patch.object(api, "token_urlsafe", return_value=prefix + "x" * 31):
                    await api._request_preview_round()
                    message = json.loads(send.await_args.args[0])
                    self.assertFalse(message["request_id"].startswith(("-", "_")))
                    self.assertEqual(message["payload"]["request_id"], message["request_id"])
                    CoreAgent._validate_command_request(message)
        self.assertEqual(send.await_count, 2)

    async def test_preview_reuse_compares_instants_across_time_zones(self):
        latest = datetime.now().astimezone() - timedelta(seconds=5)
        await self.upload(latest, preview_jpeg(50))
        self.capture.return_value = {"uploaded": True}
        await api._request_preview_round()
        payload = self.capture.await_args.kwargs
        self.assertEqual(datetime.fromisoformat(payload["latest_captured_at"]), latest)
        self.assertEqual(self.registry.get_preview_status(*self.ids)["latest_captured_at"],
                         latest.replace(tzinfo=None).isoformat())

        agent = CoreAgent(test_config(), test_mode=True)
        agent._try_capture_raw = AsyncMock(return_value=(b"new", "raw"))
        agent._post_preview = Mock()
        other_zone = timezone(timedelta(hours=-8 if latest.utcoffset() >= timedelta(0) else 8))
        for delta, mode in ((-1, "raw"), (0, "raw"), (1, "inspect_cache")):
            with self.subTest(delta=delta):
                captured = (latest + timedelta(seconds=delta)).astimezone(other_zone).isoformat()
                frame = np.zeros((8, 8, 3), dtype=np.uint8)
                agent._inspect_frame_cache[1] = ("shot", frame, frame.nbytes, captured, time.perf_counter())
                result = await agent._capture_preview(1, payload)
                self.assertEqual(result["capture_mode"], mode)

    async def test_backoff_before_sampling_error_edges_event_order_and_duplicate_latest(self):
        first = datetime.now() - timedelta(minutes=2)
        await self.upload(first, preview_jpeg(50))
        latest = self.registry.preview_path(*self.ids)
        original = latest.read_bytes()
        self.capture.return_value = {"uploaded": False, "reason_code": "invalid_frame", "error": "bad" * 400}
        for i, delay in enumerate((30, 60, 120, 300, 300), 1):
            status = self.registry.preview_status[self.node.key]
            status["_retry_after"] = 0
            start = time.monotonic()
            await api._request_preview_round()
            status = self.registry.preview_status[self.node.key]
            self.assertEqual(status["consecutive_failures"], i)
            self.assertAlmostEqual(status["_retry_after"] - start, delay, delta=1)
            self.assertEqual(status["last_error_code"], "invalid_frame")
            self.assertLessEqual(len(status["last_error"]), 512)
            self.assertIsNone(api.preview_worker_state["last_error"])
            self.assertIs(self.capture.await_args.kwargs["expected_connection"], self.connection)
            self.assertIs(self.running.await_args.kwargs["expected_connection"], self.connection)
            self.assertEqual(self.capture.await_args.kwargs["latest_captured_at"], first.astimezone().isoformat())
            await api._request_preview_round()
            self.assertEqual(self.running.await_count, i)
        self.events.assert_called_once()
        self.assertEqual(self.events.call_args.kwargs["severity"], "warning")
        await self.upload(first, preview_jpeg(130))
        self.assertEqual(len(self.registry.list_preview_history(*self.ids)), 1)
        await self.upload(first - timedelta(minutes=1), preview_jpeg(150), kind="event")
        self.assertEqual(latest.read_bytes(), original)
        self.assertEqual(self.registry.get_preview_status(*self.ids)["consecutive_failures"], 5)
        self.assertEqual(len(self.registry.list_preview_history(*self.ids)), 2)
        await self.upload(first + timedelta(seconds=2), preview_jpeg(110))
        await self.upload(first + timedelta(seconds=3), preview_jpeg(120))
        status = self.registry.get_preview_status(*self.ids)
        self.assertEqual((status["consecutive_failures"], status["next_retry_at"], status["last_error"]), (0, None, None))
        self.assertEqual([call.kwargs["action"] for call in self.events.call_args_list], ["error", "recovered"])
        self.assertNotEqual(latest.read_bytes(), original)

    async def test_active_request_rejects_expired_or_rebooted_upload_including_during_decode(self):
        request_ids = []
        async def valid(*args, **kwargs):
            request_ids.append(kwargs["request_id"])
            await self.upload(datetime.now(), preview_jpeg(50), request_ids[-1])
            return {"uploaded": True}
        self.capture.side_effect = valid
        await api._request_preview_round()
        self.assertEqual(len(request_ids), 1)
        self.assertNotIn(request_ids[0], api.active_preview_requests)
        with self.assertRaises(HTTPException) as late:
            await self.upload(datetime.now(), preview_jpeg(100), request_ids[0])
        self.assertEqual(late.exception.status_code, 410)
        path = self.registry.preview_path(*self.ids)
        original = path.read_bytes()
        prepare = self.registry._prepare_preview_jpeg
        def reboot(*args, **kwargs):
            self.node.last_reboot_time = datetime.now()
            return prepare(*args, **kwargs)
        with patch.object(self.registry, "_prepare_preview_jpeg", side_effect=reboot):
            await api._request_preview_round()
        self.assertEqual(len(request_ids), 2)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(api.preview_worker_state["last_round_skipped_stale"], 1)
        self.events.assert_not_called()

    async def test_replaced_connection_and_generation_drop_failures_without_resampling(self):
        async def replace_connection(*args, **kwargs):
            await self.registry.register(self.core.id, RecordingWebSocket())
            raise RemoteCoreError("disconnected")
        self.capture.side_effect = replace_connection
        await api._request_preview_round()
        await self.registry.close_connection_cleanup_tasks()
        self.running.assert_awaited_once()
        self.events.assert_not_called()
        self.assertEqual(api.preview_worker_state["last_round_skipped_stale"], 1)
        self.capture.side_effect = None
        self.capture.return_value = {"uploaded": False, "reason_code": "capture_failed"}
        await api._request_preview_round()
        self.events.assert_called_once()
        self.node.start_times += 3
        async def change_run(**kwargs):
            self.node.start_times += 1
            return [self.node.node_id]
        self.running.side_effect = change_run
        await api._request_preview_round()
        self.assertEqual((self.running.await_count, self.capture.await_count), (3, 2))
        self.assertIsNone(self.registry.get_preview_status(*self.ids).get("last_error"))
        self.events.assert_called_once()



class CardPreviewLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        api.active_auth_tokens.clear()
        api.live_session = None
        api.pending_preview_captures.clear()
        api.card_preview_tasks.clear()
        api.card_preview_core_locks.clear()
        self.core = api.config.cores[0]
        self.node_config = next(item for item in api.config.nodes if item.core_id == self.core.id)
        self.previous_statuses = {key: node.status for key, node in api.task_center.nodes.items()}
        for node in api.task_center.nodes.values():
            node.status = node.key == self.node_config.key
        self.previous_viewer_seen = api.last_viewer_seen

    async def asyncTearDown(self) -> None:
        api._cancel_card_preview_tasks()
        await asyncio.sleep(0)
        api._cancel_preview_captures("test cleanup")
        api.card_preview_tasks.clear()
        api.card_preview_core_locks.clear()
        api.live_session = None
        api.last_viewer_seen = self.previous_viewer_seen
        for key, status in self.previous_statuses.items():
            api.task_center.nodes[key].status = status

    @staticmethod
    def _complete_capture(capture_id: str, data: bytes) -> None:
        with api.preview_capture_lock:
            capture = api.pending_preview_captures[capture_id]
            capture["future"].set_result(data)

    async def test_card_capture_never_coalesces_across_reboot_or_returns_previous_frame(self):
        started, release = asyncio.Event(), asyncio.Event()
        node = api.task_center.nodes[self.node_config.key]
        async def capture(**kwargs):
            if not started.is_set():
                started.set()
                await release.wait()
                return b"previous"
            return b"current"

        with (patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
              patch.object(api, "_capture_transient_preview", side_effect=capture) as grab,
              patch.object(node, "last_reboot_time", None)):
            first = asyncio.create_task(api._get_card_preview(node.core_id, node.node_id))
            await asyncio.wait_for(started.wait(), 1)
            node.last_reboot_time = datetime.now()
            current = asyncio.create_task(api._get_card_preview(node.core_id, node.node_id))
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(api.CardPreviewConflict):
                await first
            self.assertEqual(await current, b"current")
            self.assertEqual(grab.await_count, 2)

    async def test_card_preview_does_not_pause_history_or_change_viewer_activity(self) -> None:
        card_data = preview_jpeg(70, width=480, height=270)
        ordinary_calls = 0

        async def fake_card_capture(_node_id: int, capture_id: str, **_kwargs):  # type: ignore[no-untyped-def]
            self._complete_capture(capture_id, card_data)
            return {"uploaded": True}

        async def fake_ordinary_capture(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            nonlocal ordinary_calls
            ordinary_calls += 1
            return {"uploaded": True}

        viewer_seen = datetime.now() - timedelta(seconds=3)
        api.last_viewer_seen = viewer_seen
        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=fake_card_capture),
        ):
            response = await api.card_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )

        self.assertEqual(response.body, card_data)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertFalse(api.preview_worker_status()["paused"])
        self.assertEqual(api.preview_worker_status()["active_interval_seconds"], api.config.console.preview_active_interval_seconds)
        self.assertEqual(api.last_viewer_seen, viewer_seen)

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api, "_preview_startup_remaining_seconds", return_value=0),
            patch.object(
                api,
                "_preview_running_lists_by_core",
                new=AsyncMock(return_value=({self.core.id: {self.node_config.node_id}}, [])),
            ),
            patch.object(api.remote_commands, "capture_preview", side_effect=fake_ordinary_capture),
        ):
            await api._request_preview_round()

        self.assertEqual(ordinary_calls, 1)
        self.assertFalse(api.preview_worker_status()["paused"])

    async def test_same_node_card_requests_coalesce_and_core_queue_expires(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0
        data = preview_jpeg(90)

        async def slow_capture(_node_id: int, capture_id: str, **_kwargs):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            self._complete_capture(capture_id, data)
            return {"uploaded": True}

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=slow_capture),
        ):
            first = asyncio.create_task(api._get_card_preview(self.core.id, self.node_config.node_id))
            second = asyncio.create_task(api._get_card_preview(self.core.id, self.node_config.node_id))
            await asyncio.wait_for(started.wait(), timeout=1)
            self.assertEqual(calls, 1)
            release.set()
            first_data, second_data = await asyncio.gather(first, second)

        self.assertEqual(first_data, data)
        self.assertEqual(second_data, data)
        core_lock = api._card_preview_core_lock(self.core.id)
        await core_lock.acquire()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await api._run_card_preview_capture(
                    self.core.id,
                    self.node_config.node_id,
                    time.monotonic() + 0.01,
                )
        finally:
            core_lock.release()

    async def test_cancelling_one_coalesced_card_waiter_keeps_shared_capture_running(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        data = preview_jpeg(100)

        async def slow_capture(_node_id: int, capture_id: str, **_kwargs):  # type: ignore[no-untyped-def]
            started.set()
            await release.wait()
            self._complete_capture(capture_id, data)
            return {"uploaded": True}

        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(api.remote_commands, "capture_live_preview", side_effect=slow_capture),
        ):
            first = asyncio.create_task(api._get_card_preview(self.core.id, self.node_config.node_id))
            second = asyncio.create_task(api._get_card_preview(self.core.id, self.node_config.node_id))
            await asyncio.wait_for(started.wait(), timeout=1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(second.done())
            release.set()
            self.assertEqual(await second, data)

    async def test_core_reported_card_queue_expiry_maps_to_gateway_timeout(self) -> None:
        with (
            patch.object(api, "_connected_non_test_core_ids", return_value={self.core.id}),
            patch.object(
                api.remote_commands,
                "capture_live_preview",
                new=AsyncMock(return_value={"uploaded": False, "expired": True}),
            ),
        ):
            with self.assertRaises(api.HTTPException) as expired:
                await api.card_preview(
                    api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                    None,
                )

        self.assertEqual(expired.exception.status_code, 504)
        self.assertEqual(api.pending_preview_captures, {})

    async def test_formal_live_session_alone_blocks_card_preview(self) -> None:
        api.live_session = {
            "session_id": "formal-live",
            "core_id": self.core.id,
            "node_id": self.node_config.node_id,
            "node_key": self.node_config.key,
            "state": "waiting",
            "frame_version": 0,
            "frame_data": None,
            "last_frame_at": None,
            "last_error": None,
            "lease_expires_at": datetime.now() + timedelta(seconds=30),
        }

        with self.assertRaises(api.HTTPException) as conflict:
            await api.card_preview(
                api.LivePreviewRequest(core_id=self.core.id, node_id=self.node_config.node_id),
                None,
            )

        self.assertEqual(conflict.exception.status_code, 409)
        self.assertTrue(api.preview_worker_status()["paused"])


class LivePreviewUploadTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        api.live_session = None
        api.live_preview_task = None
        api.live_lease_task = None
        api.ended_live_sessions.clear()
        api.pending_preview_captures.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_preview_dir = api.core_registry.preview_dir
        api.core_registry.preview_dir = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        api.live_session = None
        api.live_preview_task = None
        api.live_lease_task = None
        api.ended_live_sessions.clear()
        api.pending_preview_captures.clear()
        api.core_registry.preview_dir = self.previous_preview_dir
        self.temp_dir.cleanup()

    def test_live_upload_requires_capture_binding_stays_in_memory_and_never_enters_history(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        session_id = "test-live-session"
        api.live_session = {
            "session_id": session_id,
            "core_id": core.id,
            "node_id": node.node_id,
            "node_key": node.key,
            "state": "waiting",
            "frame_version": 0,
            "frame_data": None,
            "last_frame_at": None,
            "last_error": None,
            "lease_expires_at": datetime.now() + timedelta(seconds=30),
        }
        history_count = api.core_registry.preview_history_store.count()
        first_id, first_future = api._register_preview_capture(
            kind="live",
            core_id=core.id,
            node_id=node.node_id,
            session_id=session_id,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="core",
            preview_live_max_edge=480,
            preview_live_jpeg_quality=65,
        )

        with TestClient(api.app) as client:
            wrong_token = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_jpeg(20, width=440, height=240),
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": "wrong",
                    "X-Preview-Capture-Id": first_id,
                    "X-Live-Session-Id": session_id,
                },
            )
            self.assertEqual(wrong_token.status_code, 401, wrong_token.text)
            wrong_session = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_jpeg(30, width=440, height=240),
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": first_id,
                    "X-Live-Session-Id": "wrong-session",
                },
            )
            self.assertEqual(wrong_session.status_code, 409, wrong_session.text)
            first_data = preview_jpeg(40, width=440, height=240)
            first = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=first_data,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": first_id,
                    "X-Live-Session-Id": session_id,
                },
            )
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first_future.result(timeout=1), first_data)
            self.assertNotIn(first_id, api.pending_preview_captures)
            asyncio.run(api._set_live_session_frame(session_id, first_data))

            second_id, second_future = api._register_preview_capture(
                kind="live",
                core_id=core.id,
                node_id=node.node_id,
                session_id=session_id,
                deadline_monotonic=time.monotonic() + 30,
                compression_mode="core",
                preview_live_max_edge=480,
                preview_live_jpeg_quality=65,
            )
            second_data = preview_jpeg(80, width=440, height=240)
            second = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=second_data,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": second_id,
                    "X-Live-Session-Id": session_id,
                },
            )
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second_future.result(timeout=1), second_data)
            self.assertNotIn(second_id, api.pending_preview_captures)
            asyncio.run(api._set_live_session_frame(session_id, second_data))
            headers = auth_headers(client)
            frame = client.get(f"/viewer/live/{session_id}/frame", headers=headers)
            self.assertEqual(frame.status_code, 200, frame.text)
            self.assertEqual(frame.headers["cache-control"], "no-store")
            self.assertEqual(frame.content, second_data)
            self.assertEqual(api.live_session["frame_version"], 2)
            self.assertEqual(list(Path(self.temp_dir.name).rglob("*.jpg")), [])
            self.assertFalse(api.core_registry.preview_path(core.id, node.node_id).exists())

        self.assertEqual(api.core_registry.preview_history_store.count(), history_count)

    def test_card_upload_uses_capture_id_without_live_session(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        capture_id, future = api._register_preview_capture(
            kind="card",
            core_id=core.id,
            node_id=node.node_id,
            session_id=None,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="core",
            preview_live_max_edge=480,
            preview_live_jpeg_quality=65,
        )
        data = preview_jpeg(65, width=480, height=270)

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=data,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": capture_id,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(future.result(timeout=1), data)
        self.assertNotIn(capture_id, api.pending_preview_captures)
        self.assertEqual(list(Path(self.temp_dir.name).rglob("*.jpg")), [])

    def test_backend_compression_returns_jpeg_with_snapshot_dimensions_and_no_files(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        cases = (
            ("landscape", 320, 160, (50, 100)),
            ("portrait", 160, 320, (100, 50)),
            ("small", 32, 18, (18, 32)),
        )
        original_imencode = cv2.imencode
        jpeg_qualities: list[int] = []

        def record_imencode(extension: str, image: np.ndarray, params: list[int] | None = None):  # type: ignore[no-untyped-def]
            if extension == ".jpg" and params:
                jpeg_qualities.append(int(params[-1]))
            return original_imencode(extension, image, params or [])

        with patch("ldplayer2_core.remote_commands.cv2.imencode", side_effect=record_imencode):
            with TestClient(api.app) as client:
                for label, width, height, expected_shape in cases:
                    with self.subTest(label=label):
                        capture_id, future = api._register_preview_capture(
                            kind="card",
                            core_id=core.id,
                            node_id=node.node_id,
                            session_id=None,
                            deadline_monotonic=time.monotonic() + 30,
                            compression_mode="backend",
                            preview_live_max_edge=100,
                            preview_live_jpeg_quality=47,
                        )
                        response = client.post(
                            f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                            content=preview_png(60, width=width, height=height),
                            headers={
                                "Content-Type": "image/png",
                                "X-Core-Token": core.token,
                                "X-Preview-Capture-Id": capture_id,
                            },
                        )

                        self.assertEqual(response.status_code, 200, response.text)
                        preview_data = future.result(timeout=1)
                        image = cv2.imdecode(np.frombuffer(preview_data, dtype=np.uint8), cv2.IMREAD_COLOR)
                        self.assertIsNotNone(image)
                        self.assertEqual(image.shape[:2], expected_shape)
                        self.assertTrue(preview_data.startswith(b"\xff\xd8"))
                        self.assertTrue(preview_data.endswith(b"\xff\xd9"))
                        self.assertNotIn(capture_id, api.pending_preview_captures)

        self.assertEqual(jpeg_qualities, [47, 47, 47])
        self.assertEqual(list(Path(self.temp_dir.name).rglob("*")), [])

    def test_live_upload_strictly_rejects_format_that_disagrees_with_capture_snapshot(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        backend_id, backend_future = api._register_preview_capture(
            kind="card",
            core_id=core.id,
            node_id=node.node_id,
            session_id=None,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="backend",
            preview_live_max_edge=100,
            preview_live_jpeg_quality=47,
        )
        core_capture_id, core_future = api._register_preview_capture(
            kind="card",
            core_id=core.id,
            node_id=node.node_id,
            session_id=None,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="core",
            preview_live_max_edge=100,
            preview_live_jpeg_quality=47,
        )

        with TestClient(api.app) as client:
            backend_response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_jpeg(20),
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": backend_id,
                },
            )
            core_response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_png(30),
                headers={
                    "Content-Type": "image/png",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": core_capture_id,
                },
            )
            self.assertFalse(backend_future.done())
            self.assertFalse(core_future.done())

        self.assertEqual(backend_response.status_code, 422, backend_response.text)
        self.assertEqual(core_response.status_code, 422, core_response.text)

    def test_backend_conversion_rechecks_capture_before_completing_future(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        capture_id, original_future = api._register_preview_capture(
            kind="card",
            core_id=core.id,
            node_id=node.node_id,
            session_id=None,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="backend",
            preview_live_max_edge=100,
            preview_live_jpeg_quality=47,
        )
        original_capture = api.pending_preview_captures[capture_id]
        replacement_future: concurrent.futures.Future[bytes] = concurrent.futures.Future()

        def replace_capture(*_args: object, **_kwargs: object) -> bytes:
            with api.preview_capture_lock:
                api.pending_preview_captures[capture_id] = {
                    **original_capture,
                    "future": replacement_future,
                }
            return preview_jpeg(70, width=100, height=50)

        with (
            patch.object(api.core_registry, "_normalize_preview_jpeg", side_effect=replace_capture),
            TestClient(api.app) as client,
        ):
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_png(70, width=200, height=100),
                headers={
                    "Content-Type": "image/png",
                    "X-Core-Token": core.token,
                    "X-Preview-Capture-Id": capture_id,
                },
            )
            self.assertFalse(original_future.done())
            self.assertFalse(replacement_future.done())

        self.assertEqual(response.status_code, 410, response.text)

    def test_live_upload_rejects_expired_capture_and_non_jpeg_payload(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        session_id = "expiring-live-session"
        api.live_session = {
            "session_id": session_id,
            "core_id": core.id,
            "node_id": node.node_id,
            "node_key": node.key,
            "state": "waiting",
            "frame_version": 0,
            "frame_data": None,
            "last_frame_at": None,
            "last_error": None,
            "lease_expires_at": datetime.now() + timedelta(seconds=30),
        }
        expired_id, _ = api._register_preview_capture(
            kind="live",
            core_id=core.id,
            node_id=node.node_id,
            session_id=session_id,
            deadline_monotonic=time.monotonic() - 1,
            compression_mode="core",
            preview_live_max_edge=480,
            preview_live_jpeg_quality=65,
        )
        invalid_id, _ = api._register_preview_capture(
            kind="live",
            core_id=core.id,
            node_id=node.node_id,
            session_id=session_id,
            deadline_monotonic=time.monotonic() + 30,
            compression_mode="core",
            preview_live_max_edge=480,
            preview_live_jpeg_quality=65,
        )
        with TestClient(api.app) as client:
            common_headers = {
                "Content-Type": "image/jpeg",
                "X-Core-Token": core.token,
                "X-Live-Session-Id": session_id,
            }
            expired = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=preview_jpeg(50),
                headers={**common_headers, "X-Preview-Capture-Id": expired_id},
            )
            invalid = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/live-preview",
                content=b"not-jpeg",
                headers={**common_headers, "X-Preview-Capture-Id": invalid_id},
            )

        self.assertEqual(expired.status_code, 410, expired.text)
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(list(Path(self.temp_dir.name).rglob("*")), [])


class PreviewHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_preview_dir = api.core_registry.preview_dir
        self.previous_preview_history_store = api.core_registry.preview_history_store
        api.core_registry.preview_dir = Path(self.temp_dir.name)
        api.core_registry.preview_history_store = PreviewHistoryStore(Path(self.temp_dir.name) / "preview_history.sqlite3")

    def tearDown(self) -> None:
        api.core_registry.preview_dir = self.previous_preview_dir
        api.core_registry.preview_history_store = self.previous_preview_history_store
        self.temp_dir.cleanup()

    def test_preview_upload_persists_latest_history_and_thumbnail(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=preview_jpeg(60, width=284, height=160),
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            headers = auth_headers(client)
            history_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                headers=headers,
            )
            self.assertEqual(history_response.status_code, 200, history_response.text)
            items = history_response.json()["items"]
            self.assertEqual(len(items), 1)
            item = items[0]
            image_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history/{item['id']}",
                headers=headers,
            )
            thumbnail_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history/{item['id']}/thumbnail",
                headers=headers,
            )
            latest_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/latest",
                headers=headers,
            )
            removed_timeline_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history/{item['id']}/timeline-thumbnail",
                headers=headers,
            )
            removed_latest_thumbnail_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/latest/thumbnail",
                headers=headers,
            )

        self.assertEqual(image_response.status_code, 200, image_response.text)
        self.assertEqual(thumbnail_response.status_code, 200, thumbnail_response.text)
        self.assertEqual(latest_response.status_code, 200, latest_response.text)
        self.assertEqual(removed_timeline_response.status_code, 404, removed_timeline_response.text)
        self.assertEqual(removed_latest_thumbnail_response.status_code, 404, removed_latest_thumbnail_response.text)
        self.assertEqual(image_response.headers["content-type"], "image/jpeg")
        self.assertEqual(thumbnail_response.headers["content-type"], "image/jpeg")
        self.assertEqual(
            thumbnail_response.headers["cache-control"],
            "public, max-age=31536000, immutable",
        )
        thumbnail_image = cv2.imdecode(np.frombuffer(thumbnail_response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(thumbnail_image)
        self.assertEqual(thumbnail_image.shape[:2], (80, 142))
        history_dir = api.core_registry.preview_history_dir(core.id, node.node_id)
        self.assertEqual(len(list(history_dir.glob("*.thumb.jpg"))), 1)
        self.assertEqual(len(list(history_dir.glob("*.timeline.thumb.jpg"))), 0)
        self.assertFalse(api.core_registry.preview_thumbnail_path(core.id, node.node_id).exists())
        self.assertIn("captured_at", item)
        self.assertIsInstance(item["captured_at_ms"], int)
        self.assertGreater(item["size"], 0)

    def test_mixed_preview_history_downloads_untouched_event_png_and_jpeg_derivatives(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        base = f"/cores/{core.id}/nodes/{node.node_id}/preview"
        pixels = np.random.default_rng(7).integers(0, 256, (180, 320, 3), dtype=np.uint8)
        png = cv2.imencode(".png", pixels, [cv2.IMWRITE_PNG_COMPRESSION, 0])[1].tobytes()
        history_dir = api.core_registry.preview_history_dir(core.id, node.node_id)
        configured = replace(api.config, console=replace(api.config.console, preview_large_max_edge=160))
        with patch.object(api.core_registry, "config", configured), TestClient(api.app) as client:
            for body, content_type, event in (
                (preview_jpeg(50), "image/jpeg", False),
                (preview_jpeg(75), "image/jpeg", True),
                (png, "image/png", True),
            ):
                headers = {"X-Core-Token": core.token, "Content-Type": content_type}
                if event:
                    headers["X-Preview-Kind"] = "event"
                response = client.post(base, content=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
            auth = auth_headers(client)
            listing = client.get(f"{base}/history", headers=auth)
            self.assertEqual(listing.status_code, 200, listing.text)
            items = listing.json()["items"]
            self.assertEqual(len(items), 3)
            self.assertEqual({(item["event_preview"], Path(item["filename"]).suffix) for item in items}, {
                (False, ".jpg"), (True, ".jpg"), (True, ".png"),
            })
            for item in items:
                url = f"{base}/history/{item['id']}"
                response = client.get(url, headers=auth)
                self.assertEqual(response.status_code, 200, response.text)
                extension = Path(item["filename"]).suffix
                self.assertEqual(response.headers["content-type"], "image/png" if extension == ".png" else "image/jpeg")
                self.assertEqual(response.headers["cache-control"], "public, max-age=31536000, immutable")
                if extension == ".png":
                    self.assertTrue(item["filename"].endswith(".event.png"))
                    self.assertEqual(response.content, png)
                    self.assertEqual((history_dir / item["filename"]).read_bytes(), png)
                    np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR), pixels)
                    thumbnail = client.get(f"{url}/thumbnail", headers=auth)
                    self.assertEqual(thumbnail.status_code, 200, thumbnail.text)
                    self.assertEqual(thumbnail.headers["content-type"], "image/jpeg")
                    self.assertTrue(thumbnail.content.startswith(b"\xff\xd8\xff"))
                elif item["event_preview"]:
                    # A same-ID PNG rejected by index rebuild must not shadow its indexed JPEG.
                    sibling = history_dir / f"{item['id']}.png"
                    sibling.write_bytes(b"broken png")
                    again = client.get(url, headers=auth)
                    self.assertEqual(again.headers["content-type"], "image/jpeg")
                    self.assertEqual(again.content, response.content)
            latest = client.get(f"{base}/latest", headers=auth)
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.headers["content-type"], "image/jpeg")
            self.assertEqual(cv2.imdecode(np.frombuffer(latest.content, np.uint8), cv2.IMREAD_COLOR).shape[:2], (90, 160))
            oversized = png[:16] + (4097).to_bytes(4, "big") + png[20:]
            for malformed in (oversized, png[:32]):
                response = client.post(base, content=malformed, headers={
                    "X-Core-Token": core.token, "Content-Type": "image/png", "X-Preview-Kind": "event",
                })
                self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(api.core_registry.preview_history_store.count(), 3)

    def test_thumbnail_preserves_orientation_and_does_not_upscale(self) -> None:
        cases = [
            ("landscape", preview_jpeg(40, width=284, height=160), (80, 142)),
            ("portrait", preview_jpeg(80, width=160, height=284), (142, 80)),
            ("small", preview_jpeg(120), (18, 32)),
        ]
        for label, data, expected_shape in cases:
            with self.subTest(label=label):
                path = Path(self.temp_dir.name) / f"{label}.thumb.jpg"
                api.core_registry._write_preview_thumbnails(data, ((path, 142),))
                image = cv2.imread(str(path), cv2.IMREAD_COLOR)
                self.assertIsNotNone(image)
                self.assertEqual(image.shape[:2], expected_shape)

    def test_persistent_preview_tiers_apply_dimensions_qualities_and_hot_updates(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        configured = replace(
            api.config,
            console=replace(
                api.config.console,
                preview_jpeg_quality=77,
                preview_large_max_edge=180,
                preview_thumbnail_max_edge=60,
                preview_thumbnail_jpeg_quality=55,
            ),
        )
        original_imencode = cv2.imencode
        jpeg_qualities: list[int] = []

        def record_imencode(extension: str, image: np.ndarray, params: list[int] | None = None):  # type: ignore[no-untyped-def]
            if extension == ".jpg" and params:
                jpeg_qualities.append(int(params[-1]))
            return original_imencode(extension, image, params or [])

        with patch.object(api.core_registry, "config", configured), patch(
            "ldplayer2_core.remote_commands.cv2.imencode",
            side_effect=record_imencode,
        ):
            asyncio.run(
                api.core_registry.save_preview(
                    core.id,
                    node.node_id,
                    preview_png(90, width=360, height=200),
                    content_type="image/png",
                )
            )

        latest = cv2.imread(str(api.core_registry.preview_path(core.id, node.node_id)), cv2.IMREAD_COLOR)
        history = api.core_registry.list_preview_history(core.id, node.node_id)
        image_id = history[0]["id"]
        thumbnail = cv2.imread(
            str(api.core_registry.preview_history_thumbnail_path(core.id, node.node_id, image_id)),
            cv2.IMREAD_COLOR,
        )
        self.assertEqual(max(latest.shape[:2]), 180)
        self.assertEqual(max(thumbnail.shape[:2]), 60)
        self.assertEqual(jpeg_qualities, [77, 55])
        self.assertFalse(api.core_registry.preview_thumbnail_path(core.id, node.node_id).exists())

        updated = replace(
            configured,
            console=replace(
                configured.console,
                preview_large_max_edge=100,
                preview_thumbnail_max_edge=40,
            ),
        )
        with patch.object(api.core_registry, "config", updated):
            asyncio.run(
                api.core_registry.save_preview(
                    core.id,
                    node.node_id,
                    preview_png(120, width=360, height=200),
                    content_type="image/png",
                )
            )
        refreshed = cv2.imread(str(api.core_registry.preview_path(core.id, node.node_id)), cv2.IMREAD_COLOR)
        refreshed_id = api.core_registry.list_preview_history(core.id, node.node_id)[-1]["id"]
        refreshed_thumbnail = cv2.imread(
            str(api.core_registry.preview_history_thumbnail_path(core.id, node.node_id, refreshed_id)),
            cv2.IMREAD_COLOR,
        )
        self.assertEqual(max(refreshed.shape[:2]), 100)
        self.assertEqual(max(refreshed_thumbnail.shape[:2]), 40)

        with patch.object(api.core_registry, "config", updated):
            asyncio.run(
                api.core_registry.save_preview(
                    core.id,
                    node.node_id,
                    preview_png(130, width=200, height=360),
                    content_type="image/png",
                )
            )
        portrait_large = cv2.imread(str(api.core_registry.preview_path(core.id, node.node_id)), cv2.IMREAD_COLOR)
        portrait_id = api.core_registry.list_preview_history(core.id, node.node_id)[-1]["id"]
        portrait_thumbnail = cv2.imread(
            str(api.core_registry.preview_history_thumbnail_path(core.id, node.node_id, portrait_id)),
            cv2.IMREAD_COLOR,
        )
        for image, max_edge in ((portrait_large, 100), (portrait_thumbnail, 40)):
            self.assertGreater(image.shape[0], image.shape[1])
            self.assertEqual(max(image.shape[:2]), max_edge)

        with patch.object(api.core_registry, "config", updated):
            asyncio.run(
                api.core_registry.save_preview(
                    core.id,
                    node.node_id,
                    preview_png(140, width=20, height=10),
                    content_type="image/png",
                )
            )
        tiny_large = cv2.imread(str(api.core_registry.preview_path(core.id, node.node_id)), cv2.IMREAD_COLOR)
        tiny_id = api.core_registry.list_preview_history(core.id, node.node_id)[-1]["id"]
        tiny_thumbnail = cv2.imread(
            str(api.core_registry.preview_history_thumbnail_path(core.id, node.node_id, tiny_id)),
            cv2.IMREAD_COLOR,
        )
        self.assertEqual(tiny_large.shape[:2], (10, 20))
        self.assertEqual(tiny_thumbnail.shape[:2], (10, 20))

    def test_preview_tier_validation_rejects_invalid_quality_and_order(self) -> None:
        with self.assertRaisesRegex(ValueError, "preview_thumbnail_jpeg_quality"):
            replace(api.config.console, preview_thumbnail_jpeg_quality=0)
        with self.assertRaisesRegex(ValueError, "preview_live_max_edge"):
            replace(api.config.console, preview_live_max_edge=0)
        with self.assertRaisesRegex(ValueError, "preview_thumbnail_max_edge"):
            replace(api.config.console, preview_large_max_edge=100, preview_thumbnail_max_edge=101)

    def test_legacy_preview_fields_migrate_without_reusing_old_small_tier_for_live(self) -> None:
        raw = render_test_config(BACKEND_TEST_ISOLATION.root)
        console_raw = raw["console"]
        for key in (
            "preview_thumbnail_max_edge",
            "preview_thumbnail_jpeg_quality",
            "preview_live_max_edge",
            "preview_live_jpeg_quality",
        ):
            console_raw.pop(key, None)
        console_raw.update({
            "preview_small_max_edge": 333,
            "preview_small_jpeg_quality": 44,
            "preview_timeline_max_edge": 111,
            "preview_timeline_jpeg_quality": 57,
        })

        parsed = api.parse_config(raw)

        self.assertEqual(parsed.console.preview_thumbnail_max_edge, 111)
        self.assertEqual(parsed.console.preview_thumbnail_jpeg_quality, 57)
        self.assertEqual(parsed.console.preview_live_max_edge, 480)
        self.assertEqual(parsed.console.preview_live_jpeg_quality, 65)

    def test_next_preview_removes_legacy_latest_thumbnail(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        large_path = api.core_registry.preview_path(core.id, node.node_id)
        large_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_thumbnail_path = api.core_registry.preview_thumbnail_path(core.id, node.node_id)
        legacy_thumbnail_path.write_bytes(preview_jpeg(40))
        asyncio.run(
            api.core_registry.save_preview(
                core.id,
                node.node_id,
                preview_jpeg(50, width=284, height=160),
                content_type="image/jpeg",
            )
        )

        self.assertFalse(legacy_thumbnail_path.exists())

    def test_thumbnail_prefers_legacy_timeline_file_and_falls_back_to_generic(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with TestClient(api.app) as client:
            upload = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=preview_jpeg(70, width=284, height=160),
                headers={"Content-Type": "image/jpeg", "X-Core-Token": core.token},
            )
            self.assertEqual(upload.status_code, 200, upload.text)
            headers = auth_headers(client)
            history = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                headers=headers,
            )
            self.assertEqual(history.status_code, 200, history.text)
            image_id = history.json()["items"][0]["id"]
            endpoint = f"/cores/{core.id}/nodes/{node.node_id}/preview/history/{image_id}/thumbnail"
            timeline_path = api.core_registry.preview_history_timeline_thumbnail_path(core.id, node.node_id, image_id)
            generic_path = api.core_registry.preview_history_thumbnail_path(core.id, node.node_id, image_id)
            legacy_data = preview_jpeg(20, width=71, height=40)
            timeline_path.write_bytes(legacy_data)

            dedicated = client.get(endpoint, headers=headers)
            self.assertEqual(dedicated.status_code, 200, dedicated.text)
            self.assertEqual(dedicated.content, legacy_data)

            timeline_path.unlink()
            fallback = client.get(endpoint, headers=headers)
            self.assertEqual(fallback.status_code, 200, fallback.text)
            self.assertEqual(fallback.content, generic_path.read_bytes())

            generic_path.unlink()
            missing = client.get(endpoint, headers=headers)

        self.assertEqual(missing.status_code, 404, missing.text)

    def test_preview_history_uses_index_without_rescanning_directory(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=preview_jpeg(60),
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            with patch.object(api.core_registry, "_preview_history_image_paths", side_effect=AssertionError("history should use preview index")):
                headers = auth_headers(client)
                history_response = client.get(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                    headers=headers,
                )

        self.assertEqual(history_response.status_code, 200, history_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertGreater(items[0]["size"], 0)

    def test_png_preview_upload_is_compressed_to_jpeg_by_backend(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=preview_png(90),
                headers={
                    "Content-Type": "image/png",
                    "X-Core-Token": core.token,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            headers = auth_headers(client)
            latest_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/latest",
                headers=headers,
            )
            history_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                headers=headers,
            )

        self.assertEqual(latest_response.status_code, 200, latest_response.text)
        self.assertEqual(latest_response.headers["content-type"], "image/jpeg")
        self.assertTrue(latest_response.content.startswith(b"\xff\xd8\xff"))
        self.assertEqual(history_response.status_code, 200, history_response.text)
        self.assertEqual(len(history_response.json()["items"]), 1)

    def test_preview_upload_rejects_body_larger_than_configured_limit(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with patch.object(api, "PREVIEW_UPLOAD_MAX_BYTES", 32, create=True):
            with TestClient(api.app) as client:
                response = client.post(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview",
                    content=preview_jpeg(60),
                    headers={
                        "Content-Type": "image/jpeg",
                        "X-Core-Token": core.token,
                    },
                )

        self.assertEqual(response.status_code, 413, response.text)
        self.assertFalse(api.core_registry.preview_path(core.id, node.node_id).exists())
        self.assertEqual(api.core_registry.preview_history_store.count(), 0)

    def test_preview_upload_rejects_corrupt_jpeg_body(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=b"\xff\xd8\xffnot a decodable jpeg",
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Core-Token": core.token,
                },
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertFalse(api.core_registry.preview_path(core.id, node.node_id).exists())
        self.assertEqual(api.core_registry.preview_history_store.count(), 0)

    def test_preview_upload_uses_core_captured_at_header_for_history_time(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)
        captured_at = "2026-05-31T12:34:56"

        with TestClient(api.app) as client:
            response = client.post(
                f"/cores/{core.id}/nodes/{node.node_id}/preview",
                content=preview_png(90),
                headers={
                    "Content-Type": "image/png",
                    "X-Core-Token": core.token,
                    "X-Preview-Captured-At": captured_at,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            headers = auth_headers(client)
            history_response = client.get(
                f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                headers=headers,
            )

        self.assertEqual(history_response.status_code, 200, history_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["captured_at"], captured_at)
        self.assertEqual(items[0]["captured_at_ms"], int(datetime.fromisoformat(captured_at).timestamp() * 1000))

    def test_preview_health_uses_backend_clock_and_custom_directory_for_metadata(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        runtime_node = api.task_center.nodes[node.key]
        registry = RemoteCoreRegistry(api.config)
        registry.preview_dir = api.core_registry.preview_dir
        registry.preview_history_store = api.core_registry.preview_history_store
        registry.record_preview_error(core.id, node.node_id, "previous preview failed")
        captured_at = (datetime.now() - timedelta(hours=3)).replace(microsecond=0)
        data = preview_jpeg(90)

        with (
            patch.object(api, "core_registry", registry),
            patch.object(runtime_node, "status", True),
            patch.object(runtime_node, "start_times", None),
            patch.object(api, "_connected_non_test_core_ids", return_value={core.id}),
        ):
            with TestClient(api.app) as client:
                uploaded = client.post(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview",
                    content=data,
                    headers={"X-Core-Token": core.token, "X-Preview-Captured-At": captured_at.isoformat()},
                )
                self.assertEqual(uploaded.status_code, 200, uploaded.text)
                response = client.get("/dashboard/preview-health", headers=auth_headers(client))
            self.assertEqual(response.status_code, 200, response.text)
            health = next(item for item in response.json()["nodes"] if item["node_key"] == node.key)
            self.assertEqual(health["state"], "fresh")
            self.assertGreater(health["last_success_at"], health["last_error_at"])
            self.assertEqual(registry.latest_preview_metadata(core.id, node.node_id)["captured_at"], captured_at.isoformat())
            registry.preview_status.clear()
            metadata = registry.latest_preview_metadata(core.id, node.node_id)
            self.assertTrue(metadata["exists"])
            self.assertEqual(metadata["captured_at"], captured_at.isoformat())
            self.assertEqual(metadata["size"], len(data))

    def test_preview_upload_normalizes_aware_core_timestamp_for_health_and_history(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)
        captured_at = "2026-05-31T04:34:56+00:00"
        expected_local = datetime.fromisoformat(captured_at).astimezone().replace(tzinfo=None)
        expected_ms = int(expected_local.timestamp() * 1000)

        original_status = api.task_center.nodes[node.key].status
        api.task_center.nodes[node.key].status = True
        try:
            with TestClient(api.app, raise_server_exceptions=False) as client:
                response = client.post(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview",
                    content=preview_png(90),
                    headers={
                        "Content-Type": "image/png",
                        "X-Core-Token": core.token,
                        "X-Preview-Captured-At": captured_at,
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                headers = auth_headers(client)
                history_response = client.get(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                    headers=headers,
                )
                health_response = client.get("/dashboard/preview-health", headers=headers)
        finally:
            api.task_center.nodes[node.key].status = original_status
            api.core_registry.preview_status.pop(node.key, None)

        self.assertEqual(history_response.status_code, 200, history_response.text)
        self.assertEqual(health_response.status_code, 200, health_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["captured_at"], expected_local.isoformat())
        self.assertEqual(items[0]["captured_at_ms"], expected_ms)

    def test_preview_history_prunes_oldest_items_by_configured_limit(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)
        patched_config = replace(config, console=replace(config.console, preview_history_limit=2))

        with patch.object(api, "config", patched_config), patch.object(api.core_registry, "config", patched_config):
            with TestClient(api.app) as client:
                for seed in (20, 80, 140):
                    response = client.post(
                        f"/cores/{core.id}/nodes/{node.node_id}/preview",
                        content=preview_jpeg(seed),
                        headers={
                            "Content-Type": "image/jpeg",
                            "X-Core-Token": core.token,
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                headers = auth_headers(client)
                history_response = client.get(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                    headers=headers,
                )

        self.assertEqual(history_response.status_code, 200, history_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual([item["captured_at_ms"] for item in items], sorted(item["captured_at_ms"] for item in items))
        history_dir = api.core_registry.preview_history_dir(core.id, node.node_id)
        self.assertEqual(len([path for path in history_dir.glob("*.jpg") if not path.name.endswith(".thumb.jpg")]), 2)
        generic_thumbnails = [
            path
            for path in history_dir.glob("*.thumb.jpg")
            if not path.name.endswith(".timeline.thumb.jpg")
        ]
        timeline_thumbnails = list(history_dir.glob("*.timeline.thumb.jpg"))
        self.assertEqual(len(generic_thumbnails), 2)
        self.assertEqual(len(timeline_thumbnails), 0)

    def test_event_preview_history_does_not_count_against_normal_limit(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)
        patched_config = replace(
            config,
            console=replace(config.console, preview_history_limit=1, preview_event_retention_days=7),
        )
        base_time = datetime.now().replace(microsecond=0)

        with patch.object(api, "config", patched_config), patch.object(api.core_registry, "config", patched_config):
            with TestClient(api.app) as client:
                uploads = [
                    (20, base_time, None),
                    (80, base_time + timedelta(seconds=1), "event"),
                    (140, base_time + timedelta(seconds=2), None),
                ]
                for seed, captured_at, preview_kind in uploads:
                    headers = {
                        "Content-Type": "image/jpeg",
                        "X-Core-Token": core.token,
                        "X-Preview-Captured-At": captured_at.isoformat(),
                    }
                    if preview_kind:
                        headers["X-Preview-Kind"] = preview_kind
                    response = client.post(
                        f"/cores/{core.id}/nodes/{node.node_id}/preview",
                        content=preview_jpeg(seed),
                        headers=headers,
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                headers = auth_headers(client)
                history_response = client.get(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                    headers=headers,
                )

        self.assertEqual(history_response.status_code, 200, history_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual([item["event_preview"] for item in items], [True, False])
        history_dir = api.core_registry.preview_history_dir(core.id, node.node_id)
        image_paths = [path for path in history_dir.glob("*.jpg") if not path.name.endswith(".thumb.jpg")]
        self.assertEqual(len([path for path in image_paths if ".event" not in path.stem]), 1)
        self.assertEqual(len([path for path in image_paths if path.stem.endswith(".event")]), 1)

    def test_event_preview_history_is_pruned_by_retention_days(self) -> None:
        config = api.config
        core = config.cores[0]
        node = next(item for item in config.nodes if item.core_id == core.id)
        patched_config = replace(
            config,
            console=replace(config.console, preview_history_limit=10, preview_event_retention_days=7),
        )
        recent_time = datetime.now().replace(microsecond=0)
        expired_time = recent_time - timedelta(days=8)

        with patch.object(api, "config", patched_config), patch.object(api.core_registry, "config", patched_config):
            with TestClient(api.app) as client:
                for seed, captured_at in ((30, expired_time), (90, recent_time)):
                    response = client.post(
                        f"/cores/{core.id}/nodes/{node.node_id}/preview",
                        content=preview_jpeg(seed),
                        headers={
                            "Content-Type": "image/jpeg",
                            "X-Core-Token": core.token,
                            "X-Preview-Captured-At": captured_at.isoformat(),
                            "X-Preview-Kind": "event",
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                headers = auth_headers(client)
                history_response = client.get(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview/history",
                    headers=headers,
                )

        self.assertEqual(history_response.status_code, 200, history_response.text)
        items = history_response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["event_preview"])
        self.assertEqual(items[0]["captured_at"], recent_time.isoformat())

    def test_expired_event_png_prunes_both_big_formats_and_thumbnail_variants(self) -> None:
        registry = api.core_registry
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        history_dir = registry.preview_history_dir(core.id, node.node_id)
        captured_at = datetime.now() - timedelta(days=api.config.console.preview_event_retention_days + 1)
        png = preview_png(30)
        path = registry._save_preview_history(core.id, node.node_id, png, captured_at, event_preview=True, extension=".png")
        image_id = path.stem
        for suffix in (".jpg", ".timeline.thumb.jpg"):
            (history_dir / f"{image_id}{suffix}").write_bytes(preview_jpeg(30))
        self.assertEqual(registry.preview_history_store.count(), 1)
        self.assertEqual(len(list(history_dir.iterdir())), 4)

        self.assertEqual(registry.list_preview_history(core.id, node.node_id), [])

        self.assertEqual(registry.preview_history_store.count(), 0)
        self.assertEqual(list(history_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
