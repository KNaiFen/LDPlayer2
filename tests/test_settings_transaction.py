from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from threading import Event, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend import api
from ldplayer2_core.config import (
    AppConfig,
    ModeSequenceStep,
    RuntimeWindow,
    SchedulerConfig,
    SchedulerMode,
    cores_to_raw,
    nodes_to_raw,
    scheduler_config_to_raw,
    screenshot_detection_to_raw,
)
from ldplayer2_core.events import NodeEventType
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCommandAPI, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, frozen_datetime, make_config, today_at_noon
from tests.testdata.harness import seeded_backend_client


def config_to_raw(config: AppConfig) -> dict[str, object]:
    console = asdict(config.console)
    console["auth_username"] = "settings-transaction-user"
    console["auth_password"] = "settings-transaction-password"
    return {
        "console": console,
        "runtime": asdict(config.runtime),
        "cores": cores_to_raw(config.cores),
        "click_targets": {key: list(value) for key, value in config.click_targets.items()}
        or {"tili_gift": [1, 1]},
        "nodes": nodes_to_raw(config.nodes),
        "scheduler": scheduler_config_to_raw(config.scheduler),
        "hash_list": dict(config.hash_list) or {"SampleHash": "0" * 64},
        "screenshot_detection": screenshot_detection_to_raw(config.screenshot_detection),
    }


def config_with_changed_run_sequence(config: AppConfig) -> AppConfig:
    current_mode = config.scheduler.modes["Run"]
    changed_mode = SchedulerMode(
        id=current_mode.id,
        name=current_mode.name,
        repeat_last_cycle=current_mode.repeat_last_cycle,
        sequence=(
            ModeSequenceStep(
                cycle=1,
                priority="quick",
                require_success=False,
                death_minutes=11,
            ),
            ModeSequenceStep(
                cycle=2,
                priority="normal",
                require_success=True,
                death_minutes=22,
            ),
        ),
    )
    scheduler = SchedulerConfig(
        modes={**config.scheduler.modes, "Run": changed_mode},
        plans=config.scheduler.plans,
        warnings=config.scheduler.warnings,
    )
    return replace(config, scheduler=scheduler)


class SettingsTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        self.config = make_config(str(Path(self.temp_dir.name) / "metrics.sqlite3"))
        self.commands = FakeCommands(self.config)
        self.task_center = TaskCenter(commands=self.commands, config=self.config)

    async def asyncTearDown(self) -> None:
        for actor in list(self.task_center.actors.values()):
            await actor.stop()


    async def test_cpu_affinity_setting_is_hot_applied_without_replan_or_restart(self) -> None:
        current_raw = config_to_raw(self.config)
        current_raw["console"]["cors_origins"] = list(  # type: ignore[index]
            current_raw["console"]["cors_origins"]  # type: ignore[index]
        )
        current_raw["console"]["metrics_db"] = "data/test-cpu-affinity-settings.sqlite3"  # type: ignore[index]
        incoming_raw = copy.deepcopy(current_raw)
        incoming_raw["cores"][0]["cpu_affinity_enabled"] = True  # type: ignore[index]

        with patch.object(api, "config", self.config):
            next_config, next_raw, _warnings, restart_required, replan_required, changed_fields = (
                api._validate_settings_raw(incoming_raw, current_raw)
            )

        self.assertTrue(next_config.cores[0].cpu_affinity_enabled)
        self.assertTrue(next_raw["cores"][0]["cpu_affinity_enabled"])
        self.assertFalse(restart_required)
        self.assertFalse(replan_required)
        self.assertEqual(changed_fields, ["cores"])

        for expected_replan in (False, True):
            with self.subTest(replan_required=expected_replan):
                with (
                    patch.object(
                        api,
                        "_apply_staged_config_update_locked",
                        AsyncMock(),
                    ) as apply_staged,
                    patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
                    patch.object(api, "_invalidate_read_snapshot_cache"),
                    patch.object(api.notification_service, "request_evaluate"),
                ):
                    await api._apply_normalized_settings_config_locked(
                        next_raw,
                        next_config,
                        warnings=[],
                        restart_required=False,
                        replan_required=expected_replan,
                        changed_fields=["cores"],
                    )

                apply_staged.assert_awaited_once_with(
                    next_raw,
                    next_config,
                    request_replan=expected_replan,
                    auth_session_invalidated=False,
                )

    async def test_shared_system_vmdk_switch_does_not_request_runtime_switch(self) -> None:
        current_raw = config_to_raw(self.config)
        current_raw["console"]["cors_origins"] = list(current_raw["console"]["cors_origins"])
        current_raw["console"]["metrics_db"] = "data/test-shared-system-vmdk-settings.sqlite3"
        next_raw = copy.deepcopy(current_raw)
        next_raw["cores"][0]["ops"]["headless_shared_system_vmdk_enabled"] = True
        jobs = SimpleNamespace(inspect=AsyncMock())
        apply_result = {"ok": True}
        with (patch.object(api, "config", self.config), patch.object(api, "load_raw_config", return_value=current_raw),
              patch.object(api, "task_center"), patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
              patch.object(api, "_apply_normalized_settings_config_locked", AsyncMock(return_value=apply_result)) as apply,
              patch.object(api, "config_backups") as backups):
            reply = await api.put_settings_config(api.SettingsConfigRequest(config=next_raw))
        self.assertEqual(reply, apply_result)
        apply.assert_awaited_once()
        jobs.inspect.assert_not_awaited()
        backups.create.assert_called_once()

    async def test_password_commit_revokes_old_token_before_prune_and_slow_broadcast(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = replace(self.config, console=replace(self.config.console, auth_password="isolated-rotated-password"))
        next_raw = config_to_raw(next_config)
        next_raw["console"]["auth_password"] = next_config.console.auth_password
        registry = RemoteCoreRegistry(self.config)
        store = OperationalEventStore(Path(self.temp_dir.name) / "operational.sqlite3")
        pruning_started, broadcasting, release_broadcast = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release_prune = Event()
        frame_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        prune_threads = []
        prune = self.task_center.metrics.prune_timeline_events

        def slow_prune():
            prune_threads.append(get_ident())
            loop.call_soon_threadsafe(pruning_started.set)
            if not release_prune.wait(2):
                raise TimeoutError("prune did not leave the event loop")
            return prune()

        async def slow_send(_message):
            broadcasting.set()
            await release_broadcast.wait()

        websocket = AsyncMock()
        websocket.send_text.side_effect = slow_send
        await registry.register(self.config.cores[0].id, websocket)
        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "operational_events", store),
            patch.object(api, "core_registry", registry),
            patch.object(api, "remote_commands", RemoteCommandAPI(registry)),
            patch.object(api, "active_auth_tokens", {"old-token"}),
            patch.object(api, "login_attempts", {}),
            patch.object(api, "live_session", {"frame_event": frame_event}),
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config"),
            patch.object(api.notification_service, "update_context"),
            patch.object(api.notification_service, "request_evaluate"),
            patch.object(self.task_center.metrics, "prune_timeline_events", side_effect=slow_prune),
        ):
            saving = asyncio.create_task(api._apply_normalized_settings_config(
                next_raw, next_config, warnings=[], restart_required=False, replan_required=False,
                changed_fields=["console.auth_password"], auth_session_invalidated=True,
            ))
            try:
                await asyncio.wait_for(pruning_started.wait(), 1)
                self.assertNotEqual(prune_threads, [loop_thread])
                self.assertTrue(frame_event.is_set())
                self.assertFalse(saving.done())
                with self.assertRaises(api.HTTPException) as revoked:
                    await api.auth_session(api.SessionRequest(token="old-token"))
                self.assertEqual(revoked.exception.status_code, 401)
                release_prune.set()
                await asyncio.wait_for(broadcasting.wait(), 1)
                request = api.Request({"type": "http", "client": ("isolated-settings-test", 1)})
                login = await api.login(api.LoginRequest(
                    username=next_config.console.auth_username, password=next_config.console.auth_password,
                ), request)
                self.assertFalse(saving.done())
            finally:
                release_prune.set()
                release_broadcast.set()
                await asyncio.wait_for(saving, 2)
            self.assertEqual(await api.auth_session(api.SessionRequest(token=login["token"])), {"ok": True})

    async def test_write_failure_preserves_removed_actor_and_pending_command(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        next_raw = config_to_raw(next_config)
        actor = self.task_center.actors["default:1"]
        handler_started = asyncio.Event()
        release_handler = asyncio.Event()

        async def blocked_handler(*_args: object, **_kwargs: object) -> None:
            handler_started.set()
            await release_handler.wait()

        def write_with_failure(raw: dict[str, object]) -> None:
            if raw == next_raw:
                raise RuntimeError("write failed")

        pending: asyncio.Task[object] | None = None
        try:
            with (
                patch.object(actor, "_handle", side_effect=blocked_handler),
                patch.object(api, "task_center", self.task_center),
                patch.object(api, "config", self.config),
                patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
                patch.object(api, "write_raw_config", side_effect=write_with_failure),
                patch.object(api, "_apply_config_to_runtime"),
            ):
                pending = asyncio.create_task(actor.ask(NodeEventType.CONFIG_CHANGED))
                await asyncio.wait_for(handler_started.wait(), timeout=0.2)

                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    await api._apply_staged_config_update_locked(next_raw, next_config)

                self.assertIs(self.task_center.actors["default:1"], actor)
                self.assertFalse(pending.done())
                self.assertIsNotNone(actor.worker_task)
                self.assertFalse(actor.worker_task.done())
        finally:
            release_handler.set()
            if pending is not None:
                await asyncio.gather(pending, return_exceptions=True)

    async def test_runtime_window_write_failure_sends_no_config_changed_event(self) -> None:
        current_raw = config_to_raw(self.config)
        actor = self.task_center.actors["default:1"]
        window = RuntimeWindow(9, 0, 10, 0)
        next_node = replace(self.config.nodes[0], runtime_windows=(window,))
        next_config = replace(self.config, nodes=(next_node, *self.config.nodes[1:]))

        def write_with_failure(raw: dict[str, object]) -> None:
            if raw != current_raw:
                raise RuntimeError("write failed")

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config", side_effect=write_with_failure),
            patch.object(api, "parse_config", return_value=next_config),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api, "_apply_config_to_runtime"),
            patch.object(actor, "ask", AsyncMock()) as ask,
        ):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                await api._set_node_runtime_windows(
                    "default",
                    1,
                    api.RuntimeWindowsRequest(
                        runtime_windows=[
                            api.RuntimeWindowPayload(
                                start_hour=window.start_hour,
                                start_minute=window.start_minute,
                                end_hour=window.end_hour,
                                end_minute=window.end_minute,
                            )
                        ]
                    ),
                )

        ask.assert_not_awaited()
        self.assertIsNone(self.task_center.nodes["default:1"].runtime_windows)

    async def test_removed_running_node_is_persisted_before_quit_and_actor_stop(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        next_raw = config_to_raw(next_config)
        node = self.task_center.nodes["default:1"]
        actor = self.task_center.actors["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.death_time = datetime.now() + timedelta(minutes=30)
        order: list[str] = []

        def write_config(_raw: dict[str, object]) -> None:
            order.append("write")

        async def quit_node(*_args: object, **_kwargs: object) -> bool:
            order.append("quit")
            node.status = False
            return True

        async def stop_actor() -> None:
            order.append("stop")

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config", side_effect=write_config),
            patch.object(api, "_apply_config_to_runtime"),
            patch.object(self.task_center, "_quit_node", side_effect=quit_node),
            patch.object(actor, "stop", side_effect=stop_actor),
            patch.object(self.task_center.actors["default:2"], "ask", AsyncMock()),
        ):
            await api._apply_staged_config_update_locked(next_raw, next_config)

        self.assertEqual(order, ["write", "quit", "stop"])
        self.assertNotIn("default:1", self.task_center.nodes)
        self.assertNotIn("default:1", self.task_center.actors)

    async def test_removed_idle_node_still_uses_controlled_quit(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        next_raw = config_to_raw(next_config)
        actor = self.task_center.actors["default:1"]
        order: list[str] = []

        async def quit_node(*_args: object, **_kwargs: object) -> bool:
            order.append("quit")
            return True

        async def stop_actor() -> None:
            order.append("stop")

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config", side_effect=lambda _raw: order.append("write")),
            patch.object(api, "_apply_config_to_runtime"),
            patch.object(self.task_center, "_quit_node", side_effect=quit_node),
            patch.object(actor, "stop", side_effect=stop_actor),
        ):
            await api._apply_staged_config_update_locked(next_raw, next_config)

        self.assertEqual(order, ["write", "quit", "stop"])

    async def test_failed_tombstone_quit_is_retained_and_retried(self) -> None:
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        node = self.task_center.nodes["default:1"]
        actor = self.task_center.actors["default:1"]
        node.status = True
        attempts = 0

        async def quit_node(*_args: object, **_kwargs: object) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("quit failed")
            node.status = False
            return True

        with (
            patch.object(self.task_center, "_quit_node", side_effect=quit_node),
            patch.object(actor, "stop", AsyncMock()) as stop,
            patch.object(self.task_center.actors["default:2"], "ask", AsyncMock()),
        ):
            prepared = self.task_center.prepare_config_update(next_config)
            self.task_center.commit_config_update(prepared)
            await self.task_center.finalize_config_update(prepared, reconcile=False)

            self.assertIn("default:1", self.task_center.node_tombstones)
            self.assertIn("default:1", self.task_center.nodes)
            self.assertIn("default:1", self.task_center.actors)
            self.assertEqual(self.task_center.node_tombstones["default:1"].attempts, 1)
            self.assertEqual(sum(item.status for item in self.task_center.nodes.values()), 1)
            stop.assert_not_awaited()

            await self.task_center.reconcile_node_tombstones()

        self.assertEqual(attempts, 2)
        self.assertNotIn("default:1", self.task_center.node_tombstones)
        self.assertNotIn("default:1", self.task_center.nodes)
        self.assertNotIn("default:1", self.task_center.actors)
        stop.assert_awaited_once()

    async def test_failed_tombstone_is_restored_after_task_center_recreation(self) -> None:
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        node = self.task_center.nodes["default:1"]
        node.status = True

        with (
            patch.object(
                self.task_center,
                "_quit_node",
                AsyncMock(side_effect=RuntimeError("quit failed")),
            ),
            patch.object(self.task_center.actors["default:2"], "ask", AsyncMock()),
        ):
            prepared = self.task_center.prepare_config_update(next_config)
            self.task_center.commit_config_update(prepared)
            await self.task_center.finalize_config_update(prepared, reconcile=False)

        restored = TaskCenter(commands=FakeCommands(next_config), config=next_config)
        try:
            restored_node = restored.nodes["default:1"]
            restored_actor = restored.actors["default:1"]
            self.assertTrue(restored_node.status)
            self.assertIn("default:1", restored.node_tombstones)

            async def quit_node(*_args: object, **_kwargs: object) -> bool:
                restored_node.status = False
                return True

            with (
                patch.object(restored, "_quit_node", side_effect=quit_node),
                patch.object(restored_actor, "stop", AsyncMock()) as stop,
            ):
                await restored.reconcile_node_tombstones()

            self.assertNotIn("default:1", restored.node_tombstones)
            self.assertNotIn("default:1", restored.nodes)
            stop.assert_awaited_once()
        finally:
            for remaining_actor in list(restored.actors.values()):
                await remaining_actor.stop()

    async def test_readding_node_during_tombstone_quit_replaces_old_actor(self) -> None:
        removed_config = replace(self.config, nodes=self.config.nodes[1:])
        old_node = self.task_center.nodes["default:1"]
        old_actor = self.task_center.actors["default:1"]
        old_node.status = True
        removed = self.task_center.prepare_config_update(removed_config)
        self.task_center.commit_config_update(removed)
        quit_started = asyncio.Event()
        release_quit = asyncio.Event()

        async def blocked_quit(*_args: object, **_kwargs: object) -> bool:
            quit_started.set()
            await release_quit.wait()
            old_node.status = False
            return True

        cleanup: asyncio.Task[None] | None = None
        try:
            with (
                patch.object(self.task_center, "_quit_node", side_effect=blocked_quit),
                patch.object(old_actor, "stop", wraps=old_actor.stop) as stop,
            ):
                cleanup = asyncio.create_task(self.task_center.reconcile_node_tombstones())
                await asyncio.wait_for(quit_started.wait(), timeout=0.2)

                window = RuntimeWindow(11, 0, 12, 0)
                readded_node = replace(
                    self.config.nodes[0],
                    name="readded",
                    runtime_windows=(window,),
                )
                readded_config = replace(
                    self.config,
                    nodes=(readded_node, *self.config.nodes[1:]),
                )
                readded = self.task_center.prepare_config_update(readded_config)
                self.task_center.commit_config_update(readded)

                self.assertIn("default:1", self.task_center.node_tombstones)
                self.assertNotIn("default:1", self.task_center.indexes)
                self.assertEqual(
                    {item["node_key"] for item in self.task_center.list_nodes()},
                    {"default:2"},
                )
                dashboard = self.task_center.get_dashboard_status()
                self.assertEqual(
                    {item["node_key"] for item in dashboard["nodes"]},
                    {"default:2"},
                )
                self.assertNotIn(
                    "default:1",
                    dashboard["task_center"]["scheduler"]["running_node_keys"],
                )
                preview = self.task_center.preview_scheduler()
                self.assertEqual(preview["capacity"]["running_nodes"], 1)
                self.assertNotIn(
                    "default:1",
                    {item["node_key"] for item in preview["running_nodes"]},
                )
                release_quit.set()
                await cleanup

                replacement_node = self.task_center.nodes["default:1"]
                replacement_actor = self.task_center.actors["default:1"]
                self.assertIsNot(replacement_node, old_node)
                self.assertIsNot(replacement_actor, old_actor)
                self.assertEqual(replacement_node.runtime_windows, [window])
                self.assertIn("default:1", self.task_center.indexes)
                self.assertIsNotNone(self.task_center.get_node(1))
                stop.assert_awaited_once()
        finally:
            release_quit.set()
            if cleanup is not None:
                await asyncio.gather(cleanup, return_exceptions=True)

    async def test_readded_node_pending_cleanup_restores_tombstone(self) -> None:
        removed_config = replace(self.config, nodes=self.config.nodes[1:])
        old_node = self.task_center.nodes["default:1"]
        old_node.status = True
        removed = self.task_center.prepare_config_update(removed_config)
        self.task_center.commit_config_update(removed)

        readded_node = replace(self.config.nodes[0], name="readded")
        readded_config = replace(
            self.config,
            nodes=(readded_node, *self.config.nodes[1:]),
        )
        readded = self.task_center.prepare_config_update(readded_config)
        self.task_center.commit_config_update(readded)
        self.assertIn("default:1", self.task_center.node_tombstones)

        restored = TaskCenter(commands=FakeCommands(readded_config), config=readded_config)
        try:
            restored_old_node = restored.nodes["default:1"]
            restored_old_node.status = True
            restored_old_actor = restored.actors["default:1"]
            self.assertIn("default:1", restored.node_tombstones)
            self.assertNotIn("default:1", restored.indexes)

            async def quit_node(*_args: object, **_kwargs: object) -> bool:
                restored_old_node.status = False
                return True

            with (
                patch.object(restored, "_quit_node", side_effect=quit_node),
                patch.object(restored_old_actor, "stop", wraps=restored_old_actor.stop) as stop,
            ):
                await restored.reconcile_node_tombstones()

            self.assertNotIn("default:1", restored.node_tombstones)
            self.assertIn("default:1", restored.indexes)
            self.assertIsNot(restored.nodes["default:1"], restored_old_node)
            self.assertIsNot(restored.actors["default:1"], restored_old_actor)
            stop.assert_awaited_once()
        finally:
            for remaining_actor in list(restored.actors.values()):
                await remaining_actor.stop()

    async def test_readded_tombstone_with_missing_actor_is_rebuilt_after_quit(self) -> None:
        removed_config = replace(self.config, nodes=self.config.nodes[1:])
        old_node = self.task_center.nodes["default:1"]
        old_node.status = True
        removed = self.task_center.prepare_config_update(removed_config)
        self.task_center.commit_config_update(removed)

        readded_config = replace(
            self.config,
            nodes=(self.config.nodes[0], *self.config.nodes[1:]),
        )
        readded = self.task_center.prepare_config_update(readded_config)
        self.task_center.commit_config_update(readded)
        old_actor = self.task_center.actors.pop("default:1")

        async def quit_node(node: object, *_args: object, **_kwargs: object) -> bool:
            self.assertIs(node, old_node)
            old_node.status = False
            return True

        with patch.object(self.task_center, "_quit_node", side_effect=quit_node) as quit_node_mock:
            await self.task_center.reconcile_node_tombstones()

        self.assertNotIn("default:1", self.task_center.node_tombstones)
        self.assertIn("default:1", self.task_center.indexes)
        self.assertIsNot(self.task_center.nodes["default:1"], old_node)
        self.assertIsNot(self.task_center.actors["default:1"], old_actor)
        quit_node_mock.assert_awaited_once()

    async def test_tombstone_runtime_windows_is_rejected_before_config_apply(self) -> None:
        removed_config = replace(self.config, nodes=self.config.nodes[1:])
        removed = self.task_center.prepare_config_update(removed_config)
        self.task_center.commit_config_update(removed)
        readded = self.task_center.prepare_config_update(self.config)
        self.task_center.commit_config_update(readded)

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "load_raw_config", return_value=config_to_raw(self.config)),
            patch.object(api.config_backups, "create"),
            patch.object(api, "_apply_staged_config_update_locked", AsyncMock()) as apply_config,
        ):
            with self.assertRaises(api.HTTPException) as raised:
                await api._set_node_runtime_windows(
                    "default",
                    1,
                    api.RuntimeWindowsRequest(runtime_windows=None),
                )

        self.assertEqual(raised.exception.status_code, 404)
        apply_config.assert_not_awaited()

    async def test_tombstone_is_rejected_by_card_and_live_preview_entrypoints(self) -> None:
        removed_config = replace(self.config, nodes=self.config.nodes[1:])
        node = self.task_center.nodes["default:1"]
        node.status = True
        removed = self.task_center.prepare_config_update(removed_config)
        self.task_center.commit_config_update(removed)
        readded = self.task_center.prepare_config_update(self.config)
        self.task_center.commit_config_update(readded)
        payload = api.LivePreviewRequest(core_id="default", node_id=1)

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api.core_registry, "has_configured_node", return_value=True),
            patch.object(api, "_get_card_preview", AsyncMock()) as get_card_preview,
        ):
            with self.assertRaises(api.HTTPException) as card_error:
                await api.card_preview(payload, None)
            with self.assertRaises(api.HTTPException) as live_error:
                await api.start_live_preview(payload, None)

        self.assertEqual(card_error.exception.status_code, 404)
        self.assertEqual(live_error.exception.status_code, 404)
        get_card_preview.assert_not_awaited()

    async def test_abort_after_commit_restores_node_and_preview_visibility(self) -> None:
        next_config = replace(self.config, nodes=self.config.nodes[1:])
        node = self.task_center.nodes["default:1"]
        actor = self.task_center.actors["default:1"]
        node.status = True
        prepared = self.task_center.prepare_config_update(next_config)

        self.task_center.commit_config_update(prepared)

        with patch.object(api, "task_center", self.task_center):
            preview_keys = {item.key for item in api._configured_preview_nodes()}
        self.assertEqual(preview_keys, {"default:2"})
        self.assertIn("default:1", self.task_center.node_tombstones)

        await self.task_center.abort_config_update(prepared)

        self.assertEqual(self.task_center.indexes, ("default:1", "default:2"))
        self.assertIs(self.task_center.nodes["default:1"], node)
        self.assertIs(self.task_center.actors["default:1"], actor)
        self.assertNotIn("default:1", self.task_center.node_tombstones)
        self.assertTrue(node.status)

    async def test_abort_restores_old_topology_before_waiting_for_added_actor_stop(self) -> None:
        added_node = replace(self.config.nodes[0], node_id=3, id=3, name="3")
        next_config = replace(self.config, nodes=(*self.config.nodes, added_node))
        prepared = self.task_center.prepare_config_update(next_config)
        self.task_center.commit_config_update(prepared)
        added_actor = self.task_center.actors["default:3"]
        stop_started = asyncio.Event()
        release_stop = asyncio.Event()

        async def blocked_stop() -> None:
            stop_started.set()
            await release_stop.wait()

        with patch.object(added_actor, "stop", side_effect=blocked_stop):
            abort_task = asyncio.create_task(self.task_center.abort_config_update(prepared))
            await asyncio.wait_for(stop_started.wait(), timeout=0.2)

            self.assertEqual(self.task_center.indexes, ("default:1", "default:2"))
            self.assertNotIn("default:3", self.task_center.nodes)
            self.assertNotIn("default:3", self.task_center.actors)

            release_stop.set()
            await abort_task

    async def test_finalize_failure_cannot_be_aborted_after_side_effects_begin(self) -> None:
        next_config = replace(
            self.config,
            runtime=replace(
                self.config.runtime,
                max_running_nodes=self.config.runtime.max_running_nodes + 1,
            ),
        )
        prepared = self.task_center.prepare_config_update(next_config)
        self.task_center.commit_config_update(prepared)

        with (
            patch.object(self.task_center.actors["default:1"], "ask", AsyncMock()),
            patch.object(self.task_center.actors["default:2"], "ask", AsyncMock()),
            patch.object(
                self.task_center,
                "reconcile_now",
                AsyncMock(side_effect=RuntimeError("reconcile failed")),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "reconcile failed"):
                await self.task_center.finalize_config_update(prepared)

        self.assertTrue(prepared.finalized)
        with self.assertRaisesRegex(RuntimeError, "finalized config update cannot be aborted"):
            await self.task_center.abort_config_update(prepared)
        self.assertIs(self.task_center.config, next_config)

    async def test_sequence_write_failure_preserves_window_progress(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = config_with_changed_run_sequence(self.config)
        next_raw = config_to_raw(next_config)
        window = self.task_center.get_active_window()
        self.assertIsNotNone(window)
        assert window is not None
        self.task_center.current_window = window
        self.task_center.current_windows = (window,)
        self.task_center.current_window_keys = (window.key,)
        self.task_center.group_current_times = {window.plan_config.id: 4}
        self.task_center.window_node_attempts = {window.key: {"default:1": 2}}
        self.task_center.window_node_next_cycles = {window.key: {"default:1": 2}}
        self.task_center.window_node_retry_positions = {window.key: {"default:1": 7}}
        self.task_center.window_node_success_cycles = {window.key: {"default:1": {1}}}
        self.task_center.window_node_completed = {window.key: {"default:2"}}
        self.task_center.retry_sequence = 7
        self.task_center.current_times = 4
        self.task_center.launch_queue = ["default:2"]
        node = self.task_center.nodes["default:1"]
        node.status = True
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 2
        node.run_source = "scheduler"
        death_time = datetime.now() + timedelta(minutes=9)
        node.death_time = death_time

        def write_with_failure(raw: dict[str, object]) -> None:
            if raw == next_raw:
                raise RuntimeError("write failed")

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config", side_effect=write_with_failure),
            patch.object(api, "_apply_config_to_runtime"),
        ):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                await api._apply_staged_config_update_locked(next_raw, next_config)

        self.assertIs(self.task_center.scheduler, self.config.scheduler)
        self.assertEqual(self.task_center.window_node_attempts[window.key], {"default:1": 2})
        self.assertEqual(self.task_center.window_node_next_cycles[window.key], {"default:1": 2})
        self.assertEqual(self.task_center.window_node_retry_positions[window.key], {"default:1": 7})
        self.assertEqual(self.task_center.window_node_success_cycles[window.key], {"default:1": {1}})
        self.assertEqual(self.task_center.window_node_completed[window.key], {"default:2"})
        self.assertEqual(node.run_cycle, 2)
        self.assertEqual(node.death_time, death_time)

    async def test_runtime_apply_failure_restores_notification_event_store_context(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = replace(
            self.config,
            runtime=replace(
                self.config.runtime,
                max_running_nodes=self.config.runtime.max_running_nodes + 1,
            ),
        )
        next_raw = config_to_raw(next_config)
        previous_events = object()
        replacement_events = object()

        def apply_runtime(config: AppConfig) -> None:
            api.operational_events = replacement_events  # type: ignore[assignment]
            if config is next_config:
                raise RuntimeError("runtime apply failed")

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "operational_events", previous_events),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config"),
            patch.object(api, "_apply_config_to_runtime", side_effect=apply_runtime),
            patch.object(api.notification_service, "update_context") as update_context,
        ):
            with self.assertRaisesRegex(RuntimeError, "runtime apply failed"):
                await api._apply_staged_config_update_locked(next_raw, next_config)

            self.assertIs(api.operational_events, previous_events)
            self.assertIs(update_context.call_args.kwargs["operational_events"], previous_events)
            self.assertIs(update_context.call_args.kwargs["config"], self.config)
            self.assertIs(self.task_center.config, self.config)

    async def test_sequence_commit_resets_progress_and_detaches_running_cycle(self) -> None:
        current_raw = config_to_raw(self.config)
        next_config = config_with_changed_run_sequence(self.config)
        next_raw = config_to_raw(next_config)
        window = self.task_center.get_active_window()
        self.assertIsNotNone(window)
        assert window is not None
        self.task_center.current_window = window
        self.task_center.current_windows = (window,)
        self.task_center.current_window_keys = (window.key,)
        self.task_center.group_current_times = {window.plan_config.id: 4}
        self.task_center.window_node_attempts = {window.key: {"default:1": 2}}
        self.task_center.window_node_next_cycles = {window.key: {"default:1": 2}}
        self.task_center.window_node_retry_positions = {window.key: {"default:1": 7}}
        self.task_center.window_node_success_cycles = {window.key: {"default:1": {1}}}
        self.task_center.window_node_completed = {window.key: {"default:2"}}
        self.task_center.retry_sequence = 7
        self.task_center.current_times = 4
        self.task_center.launch_queue = ["default:2"]
        node = self.task_center.nodes["default:1"]
        node.status = True
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 2
        node.run_priority = "normal"
        node.run_source = "scheduler"
        death_time = datetime.now() + timedelta(minutes=9)
        node.death_time = death_time

        with (
            patch.object(api, "task_center", self.task_center),
            patch.object(api, "config", self.config),
            patch.object(api, "load_raw_config", return_value=copy.deepcopy(current_raw)),
            patch.object(api, "write_raw_config"),
            patch.object(api, "_apply_config_to_runtime"),
            patch.object(self.task_center.actors["default:1"], "ask", AsyncMock()),
            patch.object(self.task_center.actors["default:2"], "ask", AsyncMock()),
        ):
            await api._apply_staged_config_update_locked(next_raw, next_config)

        self.assertIs(self.task_center.scheduler, next_config.scheduler)
        self.assertEqual(self.task_center.window_node_attempts[window.key], {})
        self.assertEqual(self.task_center.window_node_next_cycles[window.key], {})
        self.assertEqual(self.task_center.window_node_retry_positions[window.key], {})
        self.assertEqual(self.task_center.window_node_success_cycles[window.key], {})
        self.assertEqual(self.task_center.window_node_completed[window.key], set())
        self.assertEqual(self.task_center.group_current_times[window.plan_config.id], 0)
        self.assertEqual(self.task_center.retry_sequence, 0)
        self.assertIsNone(node.run_plan_id)
        self.assertIsNone(node.run_mode_id)
        self.assertIsNone(node.run_cycle)
        self.assertEqual(node.death_time, death_time)
        self.assertTrue(node.status)

    async def test_queued_launch_is_rejected_after_config_commit_without_booking_attempt(self) -> None:
        now = today_at_noon()
        for change_sequence in (True, False):
            with self.subTest(change_sequence=change_sequence):
                config = replace(self.config, console=replace(
                    self.config.console, metrics_db=str(Path(self.temp_dir.name) / f"generation-{change_sequence}.sqlite3")
                ))
                commands = FakeCommands(config)
                center = TaskCenter(commands=commands, config=config)
                actor = center.actors["default:1"]
                self.addAsyncCleanup(center.stop)
                window = center.get_active_window(now)
                assert window is not None
                center.current_windows = (window,)
                center.current_window = window
                center.current_window_keys = (window.key,)
                center.group_current_times = {"main": 4}
                center.current_times = 4
                events: list[dict[str, object]] = []
                center.set_operational_event_recorder(lambda **event: events.append(event))
                tap_started = asyncio.Event()
                release_tap = asyncio.Event()
                launch_queued = asyncio.Event()
                original_put = actor.queue.put

                async def tap(*_args, **_kwargs):
                    tap_started.set()
                    await release_tap.wait()

                async def put(event):
                    await original_put(event)
                    if event.type == NodeEventType.LAUNCH_REQUESTED:
                        self.assertEqual(event.payload["config_generation"], 0)
                        launch_queued.set()

                with (
                    patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)),
                    patch.object(commands, "tap", side_effect=tap),
                    patch.object(actor.queue, "put", side_effect=put),
                ):
                    await actor.ask(NodeEventType.TAP_REQUESTED, wait=False, point=[1, 2])
                    await asyncio.wait_for(tap_started.wait(), timeout=1)
                    launch = asyncio.create_task(center.launch((window,)))
                    try:
                        await asyncio.wait_for(launch_queued.wait(), timeout=1)
                        next_config = config_with_changed_run_sequence(config) if change_sequence else replace(
                            config, runtime=replace(config.runtime, max_running_nodes=2)
                        )
                        prepared = center.prepare_config_update(next_config)
                        center.commit_config_update(prepared)
                        await center.finalize_config_update(prepared, reconcile=False)
                    finally:
                        release_tap.set()
                        self.assertTrue(await asyncio.wait_for(launch, timeout=1))

                self.assertEqual(commands.calls, [])
                self.assertEqual(events, [])
                self.assertFalse(actor.node.status)
                self.assertEqual(center.window_node_attempts.get(window.key, {}), {})
                self.assertEqual(center.window_node_next_cycles.get(window.key, {}), {})
                self.assertEqual(center.window_node_retry_positions.get(window.key, {}), {})
                self.assertEqual(center.current_times, 0 if change_sequence else 4)
                self.assertEqual(center.group_current_times["main"], center.current_times)
                self.assertTrue(center.replan_event.is_set())

    async def test_sequence_commit_resets_tracked_progress_without_current_window_object(self) -> None:
        next_config = config_with_changed_run_sequence(self.config)
        window = self.task_center.get_active_window()
        self.assertIsNotNone(window)
        assert window is not None
        self.task_center.current_window = None
        self.task_center.current_windows = ()
        self.task_center.current_window_keys = ()
        self.task_center.window_node_attempts = {window.key: {"default:1": 2}}
        self.task_center.window_node_next_cycles = {window.key: {"default:1": 2}}
        node = self.task_center.nodes["default:1"]
        node.status = True
        node.run_plan_id = "main"
        node.run_mode_id = "Run"
        node.run_cycle = 2
        node.run_source = "scheduler"

        prepared = self.task_center.prepare_config_update(next_config)
        self.task_center.commit_config_update(prepared)

        self.assertEqual(self.task_center.window_node_attempts[window.key], {})
        self.assertEqual(self.task_center.window_node_next_cycles[window.key], {})
        self.assertIsNone(node.run_plan_id)
        self.assertIsNone(node.run_mode_id)
        self.assertIsNone(node.run_cycle)


class PersistentNodeConfigApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_node_config_response_preserves_plan_for_disabled_node(self) -> None:
        with seeded_backend_client():
            node = next(node for node in api.config.nodes if not node.automation_enabled)
            response = await api.patch_core_node_config(
                node.core_id, node.node_id,
                api.PersistentNodeConfigPatch(plan_id="normal_cycle"),
            )

            self.assertEqual(response["plan_id"], "normal_cycle")
            self.assertFalse(response["automation_enabled"])
            saved_node = next(
                node for node in api.load_raw_config()["nodes"]
                if node["core_id"] == response["core_id"] and node["node_id"] == response["node_id"]
            )
            self.assertEqual(saved_node["plan_id"], "normal_cycle")
            self.assertFalse(saved_node["automation_enabled"])

    async def test_single_node_config_persists_replans_and_rolls_back_failed_apply(self) -> None:
        from fastapi import HTTPException
        from pydantic import ValidationError

        with seeded_backend_client() as _client:
            core_id = api.config.nodes[0].core_id
            node_id = api.config.nodes[0].node_id
            plan_id = api.config.scheduler.plans[0].id
            replan = api.task_center.request_replan
            with patch.object(api.task_center, "request_replan", wraps=replan) as request_replan:
                response = await api.patch_core_node_config(
                    core_id, node_id, api.PersistentNodeConfigPatch(name="阶段 A 节点", plan_id=plan_id),
                )
            self.assertEqual(response["name"], "阶段 A 节点")
            self.assertEqual(response["plan_id"], plan_id)
            request_replan.assert_called_once()
            self.assertEqual(api.load_raw_config()["nodes"][0]["name"], "阶段 A 节点")

            with self.assertRaises(HTTPException) as bad_plan:
                await api.patch_core_node_config(
                    core_id, node_id, api.PersistentNodeConfigPatch(plan_id="missing_plan"),
                )
            self.assertEqual(bad_plan.exception.status_code, 422)
            with self.assertRaises(HTTPException) as unknown_node:
                await api.patch_core_node_config(
                    core_id, 29990, api.PersistentNodeConfigPatch(name="不存在"),
                )
            self.assertEqual(unknown_node.exception.status_code, 404)
            with self.assertRaises(ValidationError):
                api.PersistentNodeConfigPatch.model_validate({"name": "x", "unexpected": True})

            before = api.load_raw_config()
            with patch.object(api, "_apply_config_to_runtime", side_effect=RuntimeError("injected runtime apply failure")):
                with self.assertRaises(RuntimeError):
                    await api.patch_core_node_config(
                        core_id, node_id, api.PersistentNodeConfigPatch(name="must roll back"),
                    )
            self.assertEqual(api.load_raw_config(), before)
            self.assertEqual(api.config.nodes[0].name, "阶段 A 节点")

    async def test_automation_state_persists_and_only_quits_the_requested_node(self) -> None:
        with seeded_backend_client() as _client:
            node = api.config.nodes[0]
            core_id, node_id = node.core_id, node.node_id
            node_state = api.task_center.nodes[f"{core_id}:{node_id}"]
            node_state.status = True
            connection = type("Conn", (), {"core_id": core_id, "capabilities": {}})()
            api.core_registry.connections[core_id] = connection
            with (
                patch.object(api.core_registry, "is_current_connection", side_effect=lambda conn: conn is connection),
                patch.object(api.task_center, "quit_node", AsyncMock(return_value={"id": node_id})) as quit_node,
                patch.object(api.task_center, "request_replan"),
                patch.object(api.task_center, "pause", AsyncMock()) as pause,
                patch.object(api.task_center, "stop", AsyncMock()) as stop,
            ):
                response = await api.put_core_node_automation_state(
                    core_id, node_id, api.NodeAutomationStateRequest(enabled=False, stop_running=True),
                )
                self.assertEqual(response["stop_outcome"], "stopped")
                self.assertTrue(response["stop_requested"])
                quit_node.assert_awaited_once()
                pause.assert_not_awaited()
                stop.assert_not_awaited()

            self.assertFalse(api.load_raw_config()["nodes"][0]["automation_enabled"])
            self.assertFalse(api.config.nodes[0].automation_enabled)
            self.assertFalse(api.task_center.node_configs[f"{core_id}:{node_id}"].automation_enabled)
            node_state.status = False
            del api.core_registry.connections[core_id]
            offline = await api.put_core_node_automation_state(
                core_id, node_id, api.NodeAutomationStateRequest(enabled=False, stop_running=True),
            )
            self.assertEqual(offline["stop_outcome"], "core_offline")
            self.assertFalse(api.load_raw_config()["nodes"][0]["automation_enabled"])
            restored = await api.put_core_node_automation_state(
                core_id, node_id, api.NodeAutomationStateRequest(enabled=True),
            )
            self.assertTrue(restored["automation_enabled"])
            self.assertEqual(restored["stop_outcome"], "not_requested")
            self.assertTrue(api.config.nodes[0].automation_enabled)
            self.assertTrue(api.task_center.node_configs[f"{core_id}:{node_id}"].automation_enabled)

    async def test_automation_state_requires_confirmed_idle_sample_for_already_stopped(self) -> None:
        with seeded_backend_client():
            node = api.config.nodes[0]
            core_id, node_id = node.core_id, node.node_id
            api.core_registry.connections[core_id] = SimpleNamespace(
                core_id=core_id, capabilities={}, revoked_reason=None, authenticated_token=None,
            )
            for sample, expected in (
                ((None, None), "stop_failed"),
                (([], None), "stop_failed"),
                (([], [node_id]), "stop_failed"),
                (([], []), "already_stopped"),
                (([node_id], [node_id]), "stopped"),
            ):
                with (
                    self.subTest(sample=sample),
                    patch.object(api.task_center.commands, "get_admission_sample",
                                 AsyncMock(return_value=sample), create=True),
                    patch.object(api.task_center, "quit_node") as quit_node,
                ):
                    response = await api.put_core_node_automation_state(
                        core_id, node_id, api.NodeAutomationStateRequest(enabled=False, stop_running=True),
                    )
                    self.assertEqual(response["stop_outcome"], expected)
                    self.assertFalse(api.load_raw_config()["nodes"][0]["automation_enabled"])
                    if expected == "stopped":
                        quit_node.assert_awaited_once_with(node_id, mode=api.Mode.Quit, core_id=core_id)
                    else:
                        quit_node.assert_not_awaited()

    async def test_automation_state_persists_when_running_sample_raises(self) -> None:
        with seeded_backend_client():
            node = api.config.nodes[0]
            api.core_registry.connections[node.core_id] = SimpleNamespace(
                core_id=node.core_id, capabilities={}, revoked_reason=None, authenticated_token=None,
            )
            with (
                patch.object(api.task_center, "_running_indexes_by_core", side_effect=RuntimeError("sample failed")),
                patch.object(api.task_center, "quit_node") as quit_node,
            ):
                response = await api.put_core_node_automation_state(
                    node.core_id, node.node_id, api.NodeAutomationStateRequest(enabled=False, stop_running=True),
                )
            self.assertEqual(response["stop_outcome"], "stop_failed")
            self.assertFalse(api.load_raw_config()["nodes"][0]["automation_enabled"])
            quit_node.assert_not_awaited()

    async def test_automation_state_persists_when_stop_running_fails(self) -> None:
        with seeded_backend_client() as _client:
            node = api.config.nodes[0]
            core_id, node_id = node.core_id, node.node_id
            api.task_center.nodes[f"{core_id}:{node_id}"].status = True
            connection = type("Conn", (), {"core_id": core_id, "capabilities": {}})()
            api.core_registry.connections[core_id] = connection
            with (
                patch.object(api.core_registry, "is_current_connection", side_effect=lambda conn: conn is connection),
                patch.object(api.task_center, "quit_node", AsyncMock(side_effect=RuntimeError("stop failed"))) as quit_node,
                patch.object(api.task_center, "request_replan"),
            ):
                response = await api.put_core_node_automation_state(
                    core_id, node_id, api.NodeAutomationStateRequest(enabled=False, stop_running=True),
                )
            self.assertEqual(response["stop_outcome"], "stop_failed")
            self.assertTrue(response["stop_requested"])
            quit_node.assert_awaited_once()
            self.assertFalse(api.load_raw_config()["nodes"][0]["automation_enabled"])
            self.assertFalse(api.config.nodes[0].automation_enabled)
            self.assertFalse(api.task_center.node_configs[f"{core_id}:{node_id}"].automation_enabled)


if __name__ == "__main__":
    unittest.main()
