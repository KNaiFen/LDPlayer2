from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from secrets import token_urlsafe
import unittest
from contextlib import suppress
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import api
from ldplayer2_core.config import parse_config
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry


def _config_raw_with_token(token: str) -> dict[str, object]:
    raw = copy.deepcopy(api.load_raw_config())
    cores = raw.get("cores")
    if not isinstance(cores, list) or not cores or not isinstance(cores[0], dict):
        raise AssertionError("isolated test config must contain a core")
    cores[0]["token"] = token
    return raw


def _rotated_config(token: str):
    core = api.config.cores[0]
    return replace(
        api.config,
        cores=(replace(core, token=token), *api.config.cores[1:]),
    )


class ClosableRecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def send_text(self, data: str) -> None:
        self.messages.append(json.loads(data))

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason


class CoreTokenSettingsContractTests(unittest.TestCase):
    def test_settings_response_never_contains_plaintext_core_tokens(self) -> None:
        secret = token_urlsafe(32)
        raw = _config_raw_with_token(secret)
        app_config = parse_config(raw)

        first = api._settings_config_response(
            raw,
            app_config,
            warnings=[],
            restart_required=False,
            replan_required=False,
            changed_fields=[],
        )
        second = api._settings_config_response(
            raw,
            app_config,
            warnings=[],
            restart_required=False,
            replan_required=False,
            changed_fields=[],
        )
        first_core = first["config"]["cores"][0]
        second_core = second["config"]["cores"][0]

        if "token" in first_core or secret in json.dumps(first, ensure_ascii=False):
            self.fail("settings response includes a plaintext core credential")
        self.assertIs(first_core["token_configured"], True)
        self.assertEqual(
            first_core["token_fingerprint"],
            f"sha256:{hashlib.sha256(secret.encode('utf-8')).hexdigest()[:16]}",
        )
        self.assertEqual(first_core["token_fingerprint"], second_core["token_fingerprint"])
        self.assertNotEqual(first_core["token_fingerprint"], secret)
        self.assertFalse(first_core["cpu_affinity_enabled"])

    def test_blank_or_missing_existing_token_preserves_current_secret(self) -> None:
        secret = token_urlsafe(32)
        current_raw = _config_raw_with_token(secret)

        for replacement in (None, "", "   "):
            with self.subTest(replacement="missing" if replacement is None else "blank"):
                incoming = copy.deepcopy(current_raw)
                core = incoming["cores"][0]
                core["token_configured"] = True
                core["token_fingerprint"] = "sha256:client-supplied"
                if replacement is None:
                    core.pop("token")
                else:
                    core["token"] = replacement

                _, normalized, *_ = api._validate_settings_raw(incoming, current_raw)
                preserved = normalized["cores"][0]["token"]
                self.assertTrue(
                    api.compare_digest(str(preserved), secret),
                    "blank settings token did not preserve the configured credential",
                )

    def test_new_or_rotated_token_must_have_32_bytes_of_url_safe_entropy(self) -> None:
        current_raw = _config_raw_with_token(token_urlsafe(32))
        incoming = copy.deepcopy(current_raw)
        incoming["cores"][0]["token"] = "short-token"

        with self.assertRaisesRegex(ValueError, "32 bytes"):
            api._validate_settings_raw(incoming, current_raw)

        incoming = copy.deepcopy(current_raw)
        new_core = copy.deepcopy(incoming["cores"][0])
        new_core.update({"id": "remote", "name": "Remote", "token": "short-token"})
        incoming["cores"].append(new_core)
        with self.assertRaisesRegex(ValueError, "32 bytes"):
            api._validate_settings_raw(incoming, current_raw)


class CoreTokenRegistryContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_rotation_disconnects_old_ws_and_fails_pending_requests(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        core = api.config.cores[0]
        websocket = ClosableRecordingWebSocket()
        await registry.register(core.id, websocket)  # type: ignore[arg-type]
        pending = asyncio.create_task(
            registry.request(core.id, "status", {}, timeout=10, allow_test_mode=True)
        )
        while not websocket.messages:
            await asyncio.sleep(0)

        new_token = token_urlsafe(32)
        invalidated = registry.update_config(_rotated_config(new_token))
        await registry.disconnect_invalidated_credentials(invalidated)

        with self.assertRaisesRegex(RemoteCoreError, "credentials changed"):
            await pending
        self.assertNotIn(core.id, registry.connections)
        self.assertEqual(websocket.close_code, 1008)
        self.assertIn("reconnect", websocket.close_reason or "")
        self.assertFalse(registry.authenticate(core.id, core.token))
        self.assertTrue(registry.authenticate(core.id, new_token))

    async def test_rotation_does_not_disconnect_connection_created_after_config_update(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        core = api.config.cores[0]
        old_websocket = ClosableRecordingWebSocket()
        new_websocket = ClosableRecordingWebSocket()
        await registry.register(core.id, old_websocket)  # type: ignore[arg-type]

        invalidated = registry.update_config(_rotated_config(token_urlsafe(32)))
        new_connection = await registry.register(core.id, new_websocket)  # type: ignore[arg-type]
        await registry.disconnect_invalidated_credentials(invalidated)

        self.assertIs(registry.connections.get(core.id), new_connection)
        self.assertIsNone(new_websocket.close_code)
        self.assertEqual(old_websocket.close_code, 1008)

    async def test_registration_rechecks_token_after_waiting_for_registry_lock(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        core = api.config.cores[0]
        self.assertTrue(registry.authenticate(core.id, core.token))
        new_token = token_urlsafe(32)
        registry.update_config(_rotated_config(new_token))

        with self.assertRaisesRegex(RemoteCoreError, "invalid core token"):
            await registry.register(
                core.id,
                ClosableRecordingWebSocket(),  # type: ignore[arg-type]
                token=core.token,
            )
        connection = await registry.register(
            core.id,
            ClosableRecordingWebSocket(),  # type: ignore[arg-type]
            token=new_token,
        )
        self.assertIs(registry.connections.get(core.id), connection)

    async def test_rotation_closes_slow_old_socket_without_cancelling_new_card_capture(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        closing = asyncio.Event()

        async def slow_close(**_kwargs):
            closing.set()
            await asyncio.Future()

        old_socket = AsyncMock()
        old_socket.close.side_effect = slow_close
        await registry.register(core.id, old_socket, token=core.token)
        token = token_urlsafe(32)
        invalidated = registry.update_config(_rotated_config(token))

        def register_capture():
            return api._register_preview_capture(
                kind="card", core_id=core.id, node_id=node.node_id, session_id=None,
                deadline_monotonic=api.time.monotonic() + 30,
                compression_mode="core", preview_live_max_edge=480, preview_live_jpeg_quality=65,
            )

        async def card():
            await asyncio.Future()

        with (
            patch.object(api, "core_registry", registry),
            patch.object(api, "pending_preview_captures", {}),
            patch.object(api, "card_preview_tasks", {}),
        ):
            old_id, old_capture = register_capture()
            old_card = asyncio.create_task(card())
            api.card_preview_tasks[node.key] = old_card
            rotation = asyncio.create_task(api._disconnect_invalidated_core_credentials(invalidated))
            new_card = None
            try:
                await asyncio.wait_for(closing.wait(), 1)
                new_socket = AsyncMock()
                new_connection = await registry.register(core.id, new_socket, token=token)
                new_id, new_capture = register_capture()
                new_card = asyncio.create_task(card())
                api.card_preview_tasks[node.key] = new_card
                await asyncio.wait_for(rotation, 2.5)
                with self.assertRaises(asyncio.CancelledError):
                    await old_card
                self.assertNotIn(old_id, api.pending_preview_captures)
                self.assertIn("credentials changed", str(old_capture.exception()))
                self.assertIs(api.card_preview_tasks[node.key], new_card)
                self.assertFalse(new_card.done())
                self.assertIs(api.pending_preview_captures[new_id]["future"], new_capture)
                self.assertFalse(new_capture.done())
                self.assertIs(registry.connections[core.id], new_connection)
                new_socket.close.assert_not_awaited()
            finally:
                for task in (rotation, old_card, new_card):
                    if task is not None:
                        if not task.done():
                            task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task

    async def test_config_broadcast_times_out_send_and_lock_in_one_window(self) -> None:
        core = api.config.cores[0]
        other = replace(core, id="other-core")
        registry = RemoteCoreRegistry(replace(api.config, cores=(core, other)))
        sending = asyncio.Event()

        async def stall(_message):
            sending.set()
            await asyncio.Future()

        socket = AsyncMock()
        socket.send_text.side_effect = stall
        blocked_send = await registry.register(core.id, socket)
        blocked_lock = await registry.register(other.id, AsyncMock())
        async with blocked_lock.send_lock:
            broadcast = asyncio.create_task(registry.broadcast_core_configs())
            await asyncio.wait_for(sending.wait(), 1)
            self.assertEqual((blocked_send.config_status, blocked_lock.config_status), ("sending", "sending"))
            await asyncio.wait_for(broadcast, 5.5)
        for connection in (blocked_send, blocked_lock):
            self.assertEqual((connection.config_status, connection.last_error), ("error", "core config update timed out"))
        blocked_lock.websocket.send_text.assert_not_awaited()


class CoreTokenEndpointContractTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_old_token_is_rejected_and_new_token_works_for_ws_and_upload(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        new_token = token_urlsafe(32)
        rotated = _rotated_config(new_token)

        with (
            patch.object(api, "config", rotated),
            patch.object(api.core_registry, "config", rotated),
            patch.object(
                api.core_registry,
                "save_preview",
                new=AsyncMock(return_value=Path("isolated-preview.jpg")),
            ),
        ):
            with TestClient(api.app) as client:
                old_upload = client.post(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview",
                    content=b"safe-test-image",
                    headers={"Content-Type": "image/jpeg", "X-Core-Token": core.token},
                )
                new_upload = client.post(
                    f"/cores/{core.id}/nodes/{node.node_id}/preview",
                    content=b"safe-test-image",
                    headers={"Content-Type": "image/jpeg", "X-Core-Token": new_token},
                )
                self.assertEqual(old_upload.status_code, 401)
                self.assertEqual(new_upload.status_code, 200)

                with client.websocket_connect("/core/ws") as old_ws:
                    old_ws.send_json({
                        "type": "core.hello",
                        "payload": {"core_id": core.id, "token": core.token},
                    })
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        old_ws.receive_json()
                self.assertEqual(closed.exception.code, 1008)

                with client.websocket_connect("/core/ws") as new_ws:
                    new_ws.send_json({
                        "type": "core.hello",
                        "payload": {"core_id": core.id, "token": new_token},
                    })
                    hello = new_ws.receive_json()
                    self.assertEqual(hello["type"], "core.hello.ok")

    def test_failed_config_write_does_not_disconnect_current_core(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["cores"][0]["token"] = token_urlsafe(32)
        next_config = parse_config(next_raw)

        with (
            patch.object(api, "write_raw_config", side_effect=OSError("isolated write failure")),
            patch.object(
                api.core_registry,
                "disconnect_invalidated_credentials",
                new=AsyncMock(),
                create=True,
            ) as disconnect,
        ):
            with self.assertRaisesRegex(OSError, "isolated write failure"):
                asyncio.run(api._apply_staged_config_update_locked(next_raw, next_config))

        disconnect.assert_not_awaited()

    def test_rotation_cancels_transient_captures_and_live_session(self) -> None:
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        session_id = "isolated-live-session"
        original_live_session = api.live_session
        original_live_preview_task = api.live_preview_task
        original_live_lease_task = api.live_lease_task
        original_ended_live_sessions = dict(api.ended_live_sessions)
        card_id = live_id = ""
        try:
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
                "lease_expires_at": api.datetime.now() + api.timedelta(seconds=30),
            }
            api.live_preview_task = None
            api.live_lease_task = None
            card_id, card_future = api._register_preview_capture(
                kind="card",
                core_id=core.id,
                node_id=node.node_id,
                session_id=None,
                deadline_monotonic=api.time.monotonic() + 30,
                compression_mode="core",
                preview_live_max_edge=480,
                preview_live_jpeg_quality=65,
            )
            live_id, live_future = api._register_preview_capture(
                kind="live",
                core_id=core.id,
                node_id=node.node_id,
                session_id=session_id,
                deadline_monotonic=api.time.monotonic() + 30,
                compression_mode="core",
                preview_live_max_edge=480,
                preview_live_jpeg_quality=65,
            )
            invalidated = api.core_registry.update_config(_rotated_config(token_urlsafe(32)))
            with patch.object(
                api.core_registry,
                "disconnect_invalidated_credentials",
                new=AsyncMock(),
            ) as disconnect:
                asyncio.run(api._disconnect_invalidated_core_credentials(invalidated))

            disconnect.assert_awaited_once_with(invalidated)
            self.assertIsNone(api.live_session)
            self.assertNotIn(card_id, api.pending_preview_captures)
            self.assertNotIn(live_id, api.pending_preview_captures)
            self.assertIn("credentials changed", str(card_future.exception()))
            self.assertIn("credentials changed", str(live_future.exception()))
        finally:
            if card_id:
                api._discard_preview_capture(card_id)
            if live_id:
                api._discard_preview_capture(live_id)
            api.live_session = original_live_session
            api.live_preview_task = original_live_preview_task
            api.live_lease_task = original_live_lease_task
            api.ended_live_sessions.clear()
            api.ended_live_sessions.update(original_ended_live_sessions)
            api.core_registry.update_config(api.config)
