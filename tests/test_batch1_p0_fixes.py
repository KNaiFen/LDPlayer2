from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import WebSocketDisconnect

from backend import api
from backend.ops_service import OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.config import CoreOpsConfig, Mode, PerformanceModeConfig
from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.events import LaunchDeferred, NodeEventType
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.operation_records import GateBudget
from ldplayer2_core.ops_executor import OpsExecutor
from ldplayer2_core.remote_commands import RemoteCommandAPI, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import MaintenanceConflict, NodeTombstone, TaskCenter, TaskCenterStoppingError
from tests.helpers import FakeCommands, frozen_datetime, make_config, today_at_noon
from tests.test_settings_transaction import config_to_raw


class TaskCenterBatch1Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = make_config(str(self.root / "metrics.sqlite"))
        self.commands = FakeCommands(self.config)
        self.center = TaskCenter(commands=self.commands, config=self.config)
        self.node = self.center.nodes["default:1"]
        self.enterContext(patch("ldplayer2_core.node._node_sleep", new_callable=AsyncMock))
        self.addAsyncCleanup(self._settle)

    async def _settle(self):
        await self.center._settle_runtime_workers()
        flush_sqlite_background_writes()

    @contextmanager
    def clock(self, now):
        with ExitStack() as stack:
            for module in ("task_center", "node", "actor", "metrics"):
                stack.enter_context(patch(f"ldplayer2_core.{module}.datetime", frozen_datetime(now)))
            yield

    async def _running_scheduler_node(self):
        self.center.lifecycle_state = "running"
        await self.center.launch_node(1)
        self.node.run_source = "scheduler"

    async def test_core_gate_deferral_retries_once_without_consuming_reboot_quota(self):
        await self._running_scheduler_node()
        command = AsyncMock(side_effect=[LaunchDeferred(), None, None])
        with (patch.object(self.commands, "reboot", command),
              patch("ldplayer2_core.task_center.CORE_REBOOT_RETRY_SECONDS", 0)):
            self.assertFalse(await self.center.handle_core_node_reboot_request("default", 1, "boot_flow_failed"))
            await asyncio.wait_for(self.center._core_auto_reboot_retries[self.node.key], 2)
            self.assertEqual(self.node.current_reboot_count, 1)
            self.assertTrue(await self.center.handle_core_node_reboot_request(
                "default", 1, "boot_flow_failed", cooldown_seconds=0,
            ))
            self.assertFalse(await self.center.handle_core_node_reboot_request(
                "default", 1, "boot_flow_failed", cooldown_seconds=0,
            ))
        self.assertEqual(command.await_count, 3)

    async def test_core_gate_deferral_does_not_repeat_or_survive_pause_and_stop(self):
        await self._running_scheduler_node()
        command = AsyncMock(return_value=LaunchDeferred())
        with (patch.object(self.commands, "reboot", command),
              patch("ldplayer2_core.task_center.CORE_REBOOT_RETRY_SECONDS", 0)):
            self.assertFalse(await self.center.handle_core_node_reboot_request("default", 1, "boot_flow_failed"))
            await asyncio.wait_for(self.center._core_auto_reboot_retries[self.node.key], 2)
            self.assertEqual(command.await_count, 2)
            self.assertEqual(self.center._core_auto_reboot_retries, {})
        for action in (self.center.pause, self.center.stop):
            with self.subTest(action=action.__name__), patch.object(self.commands, "reboot", command):
                self.center.lifecycle_state = "running"
                self.center.stop_requested = False
                self.assertFalse(await self.center.handle_core_node_reboot_request("default", 1, "boot_flow_failed"))
                retry = self.center._core_auto_reboot_retries[self.node.key]
                self.assertTrue(await action())
                self.assertTrue(retry.cancelled())
                self.assertEqual(self.center._core_auto_reboot_retries, {})
        self.assertEqual(command.await_count, 4)

    async def test_core_request_rejects_unsafe_states_without_starting_actor(self):
        now = datetime.now()
        self.node.status = True
        self.node.run_source = "scheduler"
        self.node.death_time = now + timedelta(minutes=5)
        for lifecycle, state, pending, tombstone in (
            ("paused", {}, False, False),
            ("stopped", {}, False, False),
            ("running", {}, False, True),
            ("running", {"need_quit": True}, False, False),
            ("running", {"need_quit_detected_at": now}, False, False),
            ("running", {"death_time": now}, False, False),
            ("running", {}, True, False),
        ):
            with self.subTest(lifecycle=lifecycle, state=state, pending=pending, tombstone=tombstone):
                self.center.lifecycle_state = lifecycle
                self.center._pending_window_exit_stops = {self.node.key} if pending else set()
                self.center.node_tombstones = (
                    {self.node.key: NodeTombstone(self.node.key, requires_quit=True)} if tombstone else {}
                )
                self.node.update_state(**({"need_quit": False, "need_quit_detected_at": None,
                                           "death_time": now + timedelta(minutes=5)} | state))
                self.assertFalse(await self.center.handle_core_node_reboot_request("default", 1, "boot_flow_failed"))
                self.assertIsNone(self.center.actors[self.node.key].worker_task)
                self.assertEqual(self.center._core_auto_reboot_retries, {})
        self.assertEqual(self.commands.calls, [])

    async def test_core_reboot_rechecks_success_mark_when_actor_dispatches(self):
        await self._running_scheduler_node()
        actor = self.center.actors[self.node.key]
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_screenshot(*args):
            entered.set()
            await release.wait()

        actor.screenshot_handler = hold_screenshot
        await actor.ask(NodeEventType.SCREENSHOT_REQUESTED, wait=False)
        await asyncio.wait_for(entered.wait(), 2)
        reboot = asyncio.create_task(self.center.handle_core_node_reboot_request("default", 1, "boot_flow_failed"))
        async with asyncio.timeout(2):
            while not actor.has_pending_launch:
                await asyncio.sleep(0)
        self.node.need_quit = True
        self.node.need_quit_detected_at = datetime.now()
        deadline = self.node.death_time
        release.set()
        self.assertFalse(await asyncio.wait_for(reboot, 2))
        self.assertTrue(self.node.need_quit)
        self.assertEqual(self.node.death_time, deadline)
        self.assertNotIn(("reboot", "default", 1), self.commands.calls)

    async def test_manual_reboot_of_confirmed_idle_starts_manual_run(self):
        await self.center.reboot_node(1)
        self.assertTrue(self.node.status)
        self.assertEqual(self.node.run_source, "manual")
        self.assertIsNotNone(self.node.start_times)
        self.assertEqual(self.node.death_time, self.node.initial_death_time)
        self.assertEqual(self.commands.calls, [("launch", "default", 1)])
        await self.center.reconcile_emulator_status_once(refresh_windows=True)
        self.assertTrue(self.node.status)
        self.assertIn(("default", 1), self.commands.running)

    async def test_manual_reboot_does_not_treat_untrusted_or_non_idle_sample_as_idle(self):
        self.commands.get_admission_sample = AsyncMock(return_value=([], None))
        with self.assertRaisesRegex(MaintenanceConflict, "sample_untrusted"):
            await self.center.reboot_node(1)
        self.assertEqual(self.commands.calls, [])
        self.commands.get_admission_sample.return_value = ([], [1])
        await self.center.reboot_node(1)
        self.assertEqual(self.commands.calls[0], ("reboot", "default", 1))

    async def test_manual_dispatch_cannot_cross_noop_stop_or_node_tombstone_during_sample(self):
        for operation, remove in ((self.center.launch_node, False), (self.center.reboot_node, True)):
            with self.subTest(operation=operation.__name__):
                entered, release = asyncio.Event(), asyncio.Event()

                async def sample(core_id):
                    entered.set()
                    await release.wait()
                    return [], []

                with patch.object(self.commands, "get_admission_sample", sample, create=True):
                    task = asyncio.create_task(operation(1))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        if remove:
                            next_config = replace(self.config, nodes=tuple(
                                node for node in self.config.nodes if node.key != self.node.key
                            ))
                            self.center.commit_config_update(self.center.prepare_config_update(next_config))
                            self.assertIn(self.node.key, self.center.node_tombstones)
                        else:
                            self.assertFalse(await self.center.stop())
                    finally:
                        release.set()
                    with self.assertRaises(TaskCenterStoppingError):
                        await asyncio.wait_for(task, 2)
                self.assertEqual(self.commands.calls, [])
                self.assertFalse(self.node.status)

    async def test_manual_quit_defaults_to_no_success_and_preserves_explicit_success(self):
        with patch.object(api, "task_center", self.center):
            await self.center.launch_node(1)
            await api._quit_node_action("default", 1, None)
            await self.center.launch_node(1)
            await self.center.quit_node(1)
            self.assertEqual(self.center.metrics.get_node_daily(self.node.key).success_count, 0)
            await self.center.launch_node(1)
            await api._quit_node_action("default", 1, api.ModeRequest(mode=Mode.Quit_Good))
        self.assertEqual(self.center.metrics.get_node_daily(self.node.key).success_count, 1)

    async def test_relaunch_backoff_caps_five_and_quit_settles_all_online_segments(self):
        now = today_at_noon()
        deadline = now + timedelta(hours=1)
        events = []
        self.center.set_operational_event_recorder(lambda **event: events.append(event))
        with self.clock(now):
            self.assertTrue(await self.center._run_node(self.node, deadline))
        for count, backoff in enumerate((15, 30, 60, 120, 120), start=1):
            self.commands.running.clear()
            now += timedelta(seconds=130)
            with self.clock(now):
                self.assertTrue(await self.center._relaunch_unexpected_stopped_node(self.node, None, None))
                self.assertEqual(self.node.relaunch_count, count)
                self.assertEqual(self.node.relaunch_backoff_until, now + timedelta(seconds=backoff))
                self.assertEqual(self.node.accumulated_run_seconds, 130 * count)
            self.commands.running.clear()
            with self.clock(now + timedelta(seconds=backoff - 1)):
                self.assertFalse(await self.center._relaunch_unexpected_stopped_node(self.node, None, None))
        with self.clock(now + timedelta(seconds=150)):
            self.assertFalse(await self.center._relaunch_unexpected_stopped_node(self.node, None, None))
            self.assertEqual(self.node.death_time, deadline)
            self.assertEqual(self.node.health_status, "critical")
            self.assertEqual([event["action"] for event in events].count("scheduler_relaunch_limit_reached"), 1)
            await self.center.quit_node(1)
            self.assertEqual(self.center.metrics.get_node_daily(self.node.key).run_seconds, 800)
        self.assertEqual(self.node.accumulated_run_seconds, 0)
        self.assertEqual(self.node.relaunch_count, 0)
        self.assertIsNone(self.node.initial_death_time)

    async def test_reboot_extends_deadline_at_most_three_times(self):
        original = datetime.now() + timedelta(minutes=20)
        runtime = replace(self.center.runtime, patch_death_extra_minutes=3)
        await self.node.run(self.commands, original)
        for count, extra in enumerate((3, 6, 9, 9), start=1):
            await self.node.reboot(self.commands, runtime=runtime)
            self.assertEqual(self.node.current_reboot_count, count)
            self.assertEqual(self.node.death_time, original + timedelta(minutes=extra))

    async def test_runtime_snapshot_restores_relaunch_fields_and_old_snapshot_defaults(self):
        now = today_at_noon()
        self.node.relaunch_count = 3
        self.node.accumulated_run_seconds = 127.5
        self.node.relaunch_backoff_until = now + timedelta(seconds=60)
        self.node.initial_death_time = now + timedelta(minutes=20)
        self.node.times = 2
        self.center._save_runtime_snapshot("paused", required=True)
        snapshot = self.center.runtime_store.load(self.center.runtime_fingerprint())
        restored = TaskCenter(commands=self.commands, config=self.config).nodes[self.node.key]
        fields = ("relaunch_count", "relaunch_backoff_until", "accumulated_run_seconds", "initial_death_time")
        self.assertEqual([getattr(restored, key) for key in fields], [getattr(self.node, key) for key in fields])
        legacy = deepcopy(snapshot.nodes)
        for state in legacy.values():
            for key in fields:
                state.pop(key)
        self.center.runtime_store.save(replace(snapshot, nodes=legacy))
        restored = TaskCenter(commands=self.commands, config=self.config).nodes[self.node.key]
        self.assertEqual([getattr(restored, key) for key in fields], [0, None, 0.0, None])
        self.assertEqual(restored.times, 2)


class ObservationSamplingTests(unittest.IsolatedAsyncioTestCase):
    async def test_regular_observers_share_inflight_list2_but_maintenance_resamples(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = replace(make_config(str(root / "metrics.sqlite")).paths, ldconsole=str(root / "ldconsole.exe"))
        record_dir = root / "vms" / "operationRecords"
        record_dir.mkdir(parents=True)
        (record_dir / "boot.record").write_bytes(b'{"recordInfo":{"playOnBoot":true}}')
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def sample(*, lock_held):
            task = asyncio.current_task()
            calls.append(task)
            entered.set()
            await release.wait()
            return {1: LDPlayerProcessRecord(1, "one", True, None, 42),
                    2: LDPlayerProcessRecord(2, "two", True, None, 43),
                    3: LDPlayerProcessRecord(3, "three", False, None, None)}

        kit = SimpleNamespace(install=root, work=root, root=None)
        runtime = LD5Runtime(lambda: paths, CoreOpsConfig, lambda: kit)
        runtime._list2_once = sample
        executor = OpsExecutor("default", root / "ops", SimpleNamespace(paths=paths), runtime=runtime,
                               budget=GateBudget(observe=0, drain=2))
        gate = executor.gate
        gate.booted = AsyncMock(return_value=True)
        for node_id in (1, 2):
            await gate.regular(node_id, AsyncMock())
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        await gate.enter("test", (3,))
        self.assertEqual(len(calls), 2)
        self.assertIsNot(calls[0], calls[1])
        self.assertTrue((await gate.recover(finishing=True))["ok"])
        self.assertEqual(len(calls), 3)


class BackendBatch1Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = make_config(str(self.root / "data" / "metrics.sqlite"))
        self.enterContext(patch("ldplayer2_core.node._node_sleep", new_callable=AsyncMock))
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)

    async def test_removing_core_with_nodes_or_pending_tombstone_returns_409_before_write(self):
        first = self.config.cores[0]
        second = replace(first, id="other")
        one, two = self.config.nodes
        old = replace(self.config, cores=(first, second), nodes=(one, replace(two, core_id=second.id)))
        for shape in ("retained_node", "simultaneous_removal", "pending_tombstone"):
            with self.subTest(shape=shape):
                current = replace(old, nodes=(one,)) if shape == "pending_tombstone" else old
                registry = RemoteCoreRegistry(current)
                commands = RemoteCommandAPI(registry)
                center = TaskCenter(commands=commands, config=current)
                ws = SimpleNamespace(close=AsyncMock())
                conn = await registry.register(second.id, ws, token=second.token)
                if shape == "pending_tombstone":
                    center.node_tombstones["other:2"] = NodeTombstone("other:2", requires_quit=True)
                raw = config_to_raw(current)
                raw["console"]["cors_origins"] = list(raw["console"]["cors_origins"])
                request = {"cores": raw["cores"][:1]}
                if shape != "retained_node":
                    request["nodes"] = raw["nodes"][:1]
                with (
                    patch.object(api, "config", current), patch.object(api, "task_center", center),
                    patch.object(api, "core_registry", registry), patch.object(api, "config_apply_lock", asyncio.Lock()),
                    patch.object(api, "load_raw_config", return_value=raw),
                    patch.object(api, "write_raw_config") as write, patch.object(api, "config_backups") as backups,
                ):
                    with self.assertRaises(api.HTTPException) as error:
                        await api.put_settings_config(api.SettingsConfigRequest(config=request))
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertIn("等待停机确认", error.exception.detail)
                    write.assert_not_called()
                    backups.create.assert_not_called()
                    self.assertIs(api.config, current)
                    self.assertIs(center.config, current)
                    self.assertIs(registry.connections["other"], conn)
                    ws.close.assert_not_awaited()

    async def test_pruning_keeps_old_active_records_and_duplicate_submission_returns_409(self):
        third = replace(self.config.nodes[-1], node_id=3, id=3)
        config = replace(self.config, nodes=(*self.config.nodes, third))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        manager = api.NodeManualOperationManager()
        release = asyncio.Event()

        async def block_launch(core_id, node_id, payload):
            await release.wait()

        with (
            patch.object(api, "task_center", center), patch.object(api, "node_manual_operations", manager),
            patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
            patch.object(api, "_launch_node_action", side_effect=block_launch),
        ):
            try:
                payload = api.NodeOperationRequest(action="launch")
                active_ids = {
                    (await api.start_core_node_operation("default", i, payload))["operation"]["op_id"]
                    for i in (1, 2, 3)
                }
                now = datetime.now().isoformat()
                old = (datetime.now() - timedelta(minutes=10)).isoformat()
                for op_id in active_ids:
                    manager.records[op_id]["created_at"] = old
                for i in range(55):
                    op_id = f"done-{i}"
                    manager.records[op_id] = {"op_id": op_id, "node_key": f"default:{10 + i}",
                                              "created_at": now, "finished_at": now}
                manager.records["expired"] = {"op_id": "expired", "node_key": "default:99",
                                              "created_at": old, "finished_at": old}
                manager.active_by_node["default:99"] = "expired"
                rows = (await api.list_node_operations())["operations"]
                self.assertEqual(len(rows), 50)
                self.assertEqual({row["op_id"] for row in rows if row["finished_at"] is None}, active_ids)
                self.assertNotIn("default:99", manager.active_by_node)
                with self.assertRaises(api.HTTPException) as error:
                    await api.start_core_node_operation("default", 1, payload)
                self.assertEqual(error.exception.status_code, 409)
                self.assertEqual(error.exception.detail["code"], "node_operation_in_progress")
            finally:
                release.set()
                await asyncio.gather(*manager.tasks.values())

    async def test_performance_mode_event_acks_and_reads_same_socket_tombstone_quit_result(self):
        initial = replace(self.config, nodes=self.config.nodes[1:])
        raw = config_to_raw(initial)
        registry = RemoteCoreRegistry(initial)
        commands = RemoteCommandAPI(registry)
        center = TaskCenter(commands=commands, config=initial)
        self.addAsyncCleanup(center._settle_runtime_workers)
        center.node_tombstones["default:1"] = NodeTombstone("default:1", requires_quit=True)
        store = OpsStore(self.root / "ops.sqlite")
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()

        async def commit(core_id, mode):
            try:
                await api._commit_verified_performance_mode(core_id, mode)
            except Exception as error:
                outgoing.put_nowait({"type": "commit_error", "error": str(error)})
                raise

        jobs = OpsService(store, registry, center, Mock(), commit_runtime_mode=commit)
        mode = PerformanceModeConfig(enabled=True)
        options = asdict(mode)
        del options["enabled"]
        params = {"target_enabled": True, "options": options}
        rpc_names = []

        async def receive_json():
            message = await incoming.get()
            if message is None:
                raise WebSocketDisconnect()
            return message

        async def send_text(text):
            message = json.loads(text)
            if message["type"] != "command.request":
                return
            rpc_names.append(message["command"])
            payload = {"items": [], "launch_gate": "idle"} if message["command"] == "ops_snapshot" else {}
            await incoming.put({"type": "command.result", "request_id": message["request_id"],
                                "ok": True, "payload": payload})

        ws = SimpleNamespace(accept=AsyncMock(), close=AsyncMock(), receive_json=receive_json,
                             send_json=outgoing.put, send_text=send_text)
        path = self.root / "config.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with (
            patch.object(api, "config", initial), patch.object(api, "task_center", center),
            patch.object(api, "core_registry", registry), patch.object(api, "remote_commands", commands),
            patch("ldplayer2_core.config.PROJECT_ROOT", self.root),
            patch.object(api, "config_apply_lock", asyncio.Lock()),
            patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs, store=SimpleNamespace(redact=Mock()))),
            patch.object(api, "load_raw_config", side_effect=lambda: json.loads(path.read_text(encoding="utf-8"))),
            patch.object(api, "write_raw_config", side_effect=lambda data: path.write_text(json.dumps(data), encoding="utf-8")),
            patch.object(api, "config_backups"), patch.object(api, "notification_service"),
            patch.object(api, "operational_events"), patch.object(api, "proxy_bindings"),
            patch.object(api, "_after_production_core_connect", new_callable=AsyncMock),
            patch.object(api, "tombstone_reconcile_tasks", set()),
        ):
            await incoming.put({"type": "core.hello", "payload": {
                "core_id": "default", "token": initial.cores[0].token, "capabilities": {"ops_v1": True},
            }})
            loop = asyncio.create_task(api.core_ws(ws))
            try:
                async with asyncio.timeout(3):
                    self.assertEqual((await outgoing.get())["type"], "core.hello.ok")
                    while "default" not in jobs._ready:
                        await asyncio.sleep(.01)
                    job = store.create("performance_mode_switch", "host_exclusive",
                                       {"default": ["default"]}, params)["jobs"][0]
                    item = jobs.get(job["id"])["items"][0]
                    attempt = store.dispatch([item["id"]])[item["id"]]
                    event = {
                        "job_id": job["id"], "item_id": item["id"], "attempt": attempt, "seq": 2,
                        "state": "succeeded", "phase": "succeeded",
                        "result": {"ok": True, "verified_runtime_mode": "vulkan", "performance_mode": asdict(mode)},
                    }
                    await incoming.put({"type": "core.ops.event", "payload": event})
                    while (message := await outgoing.get())["type"] != "core.ops.event.ack":
                        self.assertNotEqual(message["type"], "commit_error", message)
                    self.assertEqual(message["payload"]["item_id"], item["id"])
                    while center.node_tombstones:
                        await asyncio.sleep(.01)
                self.assertEqual(store.get(job["id"])["status"], "succeeded")
                self.assertIn("quit", rpc_names)
                self.assertEqual(api.config.cores[0].ops.performance_mode, mode)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["cores"][0]["ops"]["performance_mode"],
                                 asdict(mode))
            finally:
                await incoming.put(None)
                if not loop.done():
                    loop.cancel()
                await asyncio.gather(loop, *api.tombstone_reconcile_tasks, return_exceptions=True)
