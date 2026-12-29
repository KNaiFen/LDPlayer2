from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import random
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend import api
from ldplayer2_core.config import Mode, ScheduleWindow
from ldplayer2_core.events import LaunchDeferred, NodeEventType
from ldplayer2_core.remote_commands import RemoteCommandAPI, RemoteCoreError
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.supervision import Progress
from ldplayer2_core.task_center import MaintenanceConflict, NodeTombstone, TaskCenter
from run_core_agent import CoreAgent
from tests.helpers import FakeCommands, frozen_datetime, make_config, today_at_noon


class TaskCenterOpsHooksTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.config = make_config(str(Path(root) / "metrics.sqlite"))
        self.now = today_at_noon()
        self.enterContext(patch("ldplayer2_core.task_center.datetime", frozen_datetime(self.now)))
        self.enterContext(patch("ldplayer2_core.node._node_sleep", new=AsyncMock()))

    def center(self, config=None, command_type=FakeCommands):
        config = config or self.config
        commands = command_type(config)
        center = TaskCenter(commands=commands, config=config)

        async def cleanup():
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()

        self.addAsyncCleanup(cleanup)
        return center, commands

    async def test_soft_drain_keeps_worker_reconciler_detection_and_settlement(self) -> None:
        config = replace(self.config, runtime=replace(self.config.runtime, loop_interval_seconds=0.01, screenshot_interval_seconds=0.01))
        center, commands = self.center(config)
        commands.paths = config.paths
        worker, reconciler = Progress("worker"), Progress("reconciler")
        center.supervise_progress(worker, reconciler)
        screenshot = asyncio.Event()

        async def inspect(*args, **kwargs):
            screenshot.set()
            return {"moved": False, "actions": []}

        commands.screenshot_inspect = inspect
        with patch.object(center, "pause", new=AsyncMock()) as pause:
            await center.start()
            async with asyncio.timeout(3):
                while not center.nodes["default:1"].status:
                    await asyncio.sleep(0.01)
                center.set_drain(True)
                node = center.nodes["default:1"]
                node.last_screen_time = self.now - timedelta(minutes=1)
                await screenshot.wait()
                worker_stamp, reconciler_stamp = worker.last_progress_utc, reconciler.last_progress_utc
                await asyncio.sleep(0.04)
                self.assertNotEqual(worker.last_progress_utc, worker_stamp)
                self.assertNotEqual(reconciler.last_progress_utc, reconciler_stamp)
                with self.assertRaisesRegex(MaintenanceConflict, "drain"):
                    await center.launch_node(2)
                # Let the reconciler settle a genuine deadline while both workers remain live.
                node.death_time = self.now - timedelta(seconds=1)
                while node.status:
                    await asyncio.sleep(0.01)
            pause.assert_not_awaited()
        self.assertEqual(center.lifecycle_state, "running")
        self.assertEqual([worker.state, reconciler.state], ["healthy", "healthy"])
        self.assertEqual([call for call in commands.calls if call[0] == "launch"], [("launch", "default", 1)])
        self.assertIn(("quit", "default", 1), commands.calls)

    async def test_ownership_precedes_pre_quit_reboots_stop_tombstone_and_unexpected_running(self) -> None:
        center, commands = self.center()
        await center._running_indexes_by_core()
        key = "default:1"
        center.admission.set_intercept(key)
        self.assertEqual(center.admission.claim_node_online(), key)
        node = center.nodes[key]
        commands.running.add(("default", 1))
        self.assertEqual(
            await node.run(commands, self.now, mode=Mode.Run_Patch, can_dispatch=lambda: not center.is_maintenance_target(key)),
            False,
        )
        with self.assertRaises(MaintenanceConflict):
            await center.reboot_node(1)
        self.assertFalse(await center._reboot_node(node, event_source="scheduler", reason="detection_reboot"))
        await center.status_check(center.get_active_windows())
        self.assertFalse(await center._quit_unexpected_running_node(node))
        with patch.object(api, "task_center", center), patch.object(api.remote_commands, "quitall", new=AsyncMock()) as quitall:
            with self.assertRaises(MaintenanceConflict):
                await api.quit_all_emulators()
            quitall.assert_not_awaited()
        center.node_tombstones[key] = NodeTombstone(key=key, requires_quit=True)
        await center.reconcile_node_tombstones()
        self.assertTrue(center.node_tombstones[key].requires_quit)
        self.assertEqual(center.node_tombstones[key].attempts, 0)
        center.lifecycle_state = "running"
        other = center.nodes["default:2"]
        other.status = True
        commands.running.add(("default", 2))
        await center.stop()
        self.assertEqual(commands.running, {("default", 1)})
        self.assertEqual(commands.calls, [("quit", "default", 2)])
        self.assertFalse(node.status)
        self.assertEqual(center.metrics.get_daily(), {})

    async def test_manual_quit_while_paused_and_hard_stop_refresh_admission(self) -> None:
        center, _ = self.center(replace(self.config, runtime=replace(self.config.runtime, max_running_nodes=2)))
        await center.launch_node(1)
        await center.launch_node(2)
        await center._running_indexes_by_core()
        center.lifecycle_state = "running"
        await center.pause()
        self.assertEqual(center.admission.snapshot()["regular_occupied"], 2)
        await center.quit_node(1)
        self.assertEqual(center.admission.snapshot()["regular_occupied"], 1)
        await center.quit_node(2)
        self.assertEqual(center.admission.snapshot()["regular_occupied"], 0)
        await center.launch_node(2)
        await center._running_indexes_by_core()
        await center.stop()
        self.assertEqual(center.admission.snapshot()["regular_occupied"], 0)
        self.assertTrue(center.admission.snapshot()["sample_trusted"])

    async def test_draining_node_hands_off_after_short_startup_grace(self) -> None:
        center, commands = self.center()
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        await center.launch(windows)
        node = center.nodes["default:1"]
        center.admission.set_intercept(node.key)
        commands.running.remove(("default", 1))
        node.start_times = (self.now - timedelta(seconds=5)).timestamp()
        await center.status_check(windows)
        self.assertTrue(node.status)
        node.start_times = (self.now - timedelta(seconds=11)).timestamp()
        await center.status_check(windows)
        self.assertFalse(node.status)
        self.assertNotIn(("quit", "default", 1), commands.calls)
        await center._running_indexes_by_core()
        self.assertEqual(center.admission.claim_node_online(), node.key)

    async def test_unexpected_stop_rechecks_before_dispatching_quit(self) -> None:
        center, commands = self.center()
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        await center.launch(windows)
        node = center.nodes["default:1"]
        node.start_times = (self.now - timedelta(minutes=3)).timestamp()
        commands.calls.clear()
        for second_sample in ([1], False):
            with self.subTest(second_sample=second_sample):
                commands.get_running_list = AsyncMock(side_effect=[[], second_sample])
                await center.status_check(windows)
                self.assertEqual(commands.get_running_list.await_count, 2)
                self.assertTrue(node.status)
                self.assertEqual(commands.calls, [])

    async def test_cutover_preserves_continuous_running_and_queued_relaunch_with_maintenance(self) -> None:
        plan = self.config.scheduler.plans[0]
        changed = replace(plan, id="changed", schedule=(
            ScheduleWindow(start="00:00", end="12:00", mode="Run"),
            ScheduleWindow(start="12:00", end="23:59", mode="Run"),
        ))
        nodes = (
            self.config.nodes[0], self.config.nodes[1],
            replace(self.config.nodes[0], node_id=3, id=3),
            replace(self.config.nodes[0], node_id=4, id=4, plan_id="changed"),
        )
        config = replace(self.config, nodes=nodes, scheduler=replace(self.config.scheduler, plans=(plan, changed)),
                         runtime=replace(self.config.runtime, max_running_nodes=5))
        center, commands = self.center(config)
        await center._running_indexes_by_core()
        center.admission.set_intercept("default:3")
        self.assertEqual(center.admission.claim_node_online(), "default:3")
        old = center.get_active_windows(self.now - timedelta(minutes=1))
        center._set_active_windows(old)
        for index, window in ((1, old[0]), (2, old[0]), (4, old[1])):
            node = center.nodes[f"default:{index}"]
            node.update_state(status=True)
            node.run_plan_id, node.run_window_key = window.plan_config.id, window.key
            node.run_occurrence_date, node.death_time = window.occurrence_date.isoformat(), self.now + timedelta(minutes=5)
        commands.running.update(("default", i) for i in (1, 3, 4))
        await center._running_indexes_by_core()
        actor = center.actors["default:2"]
        waiting = asyncio.Event()
        unblock = asyncio.Event()

        async def hold_screenshot(*args):
            waiting.set()
            await unblock.wait()

        actor.screenshot_handler = hold_screenshot
        await actor.ask(NodeEventType.SCREENSHOT_REQUESTED, wait=False)
        await waiting.wait()
        relaunch = asyncio.create_task(center._relaunch_unexpected_stopped_node(center.nodes[actor.node.key], old[0], old[0].mode))
        async with asyncio.timeout(2):
            while not actor.has_pending_launch:
                await asyncio.sleep(0)
            center.stop_requested = True  # execute entry, then run policy reconciliation once
            await center.running(center.get_active_windows())
            center.stop_requested = False
            await center.reconcile_emulator_status_once(refresh_windows=True, policy_only=True)
            unblock.set()
            self.assertTrue(await relaunch)
        self.assertEqual(commands.running, {("default", 1), ("default", 2), ("default", 3)})
        self.assertNotIn("quitall", [call[0] for call in commands.calls])
        self.assertNotIn("adb_restart", [call[0] for call in commands.calls])
        self.assertFalse(center.nodes["default:3"].status)

    async def test_launch_gate_deferral_skips_retry_metrics_output_and_reboot_changes(self) -> None:
        class GateCommands(FakeCommands):
            async def launch(self, index, core_id=None):
                if index == 1:
                    raise RemoteCoreError("occupied gate", error_code="launch_gate_busy")
                return await super().launch(index, core_id)

            async def reboot(self, index, core_id=None):
                return LaunchDeferred()

        center, commands = self.center(command_type=GateCommands)
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        actor = center.actors["default:1"]
        actor.last_error = "previous action"
        with patch.object(center, "_mark_node_retry", wraps=center._mark_node_retry) as retry:
            await center.launch(windows)
            retry.assert_not_called()
        self.assertFalse(actor.node.status)
        self.assertEqual(actor.last_error, "previous action")
        self.assertEqual(actor.state_version, 0)
        self.assertTrue(center.nodes["default:2"].status)
        second = center.nodes["default:2"]
        before = second.death_time, second.current_reboot_count, center.actors[second.key].state_version
        result = await center.actors[second.key].ask(NodeEventType.REBOOT_REQUESTED)
        self.assertEqual(result.deferred, LaunchDeferred())
        self.assertFalse(result.accepted)
        self.assertEqual(result.payload, {})
        self.assertEqual((second.death_time, second.current_reboot_count, center.actors[second.key].state_version), before)
        self.assertNotIn(actor.node.key, center.metrics.get_daily())
        self.assertEqual(center.metrics.list_recent_stability_events(since=self.now - timedelta(days=1), limit=20), [])
        self.assertEqual([call[2] for call in commands.calls if call[0] == "launch"], [2])

    async def test_intercept_keeps_external_alive_and_hands_off_at_confirmed_business_exit(self) -> None:
        center, commands = self.center()
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        node = center.nodes["default:1"]
        await center.launch(windows)
        center.admission.set_intercept(node.key)
        center.admission.set_intercept("default:2")
        commands.running.add(("default", 2))  # launched outside TaskCenter
        await center.status_check(windows)
        self.assertEqual(center.rebuild_launch_queue(windows), [])
        self.assertIsNone(center.admission.claim_node_online())
        self.assertIn(("default", 2), commands.running)
        with self.assertRaises(MaintenanceConflict):
            await center.launch_node(1)
        self.assertEqual(await center._run_node(node, self.now), LaunchDeferred("maintenance"))
        self.assertFalse(await center._relaunch_unexpected_stopped_node(node, windows[0], windows[0].mode))
        queued = await center.actors[node.key].ask(NodeEventType.LAUNCH_REQUESTED, mode=Mode.Run_Patch, death_time=self.now)
        self.assertEqual(queued.deferred, LaunchDeferred("maintenance"))
        center.admission.changed.clear()
        node.need_quit = True
        node.need_quit_detected_at = self.now
        await center.status_check(windows)
        self.assertTrue(center.admission.changed.is_set())
        self.assertFalse(node.status)
        await center._running_indexes_by_core()
        # Option A keeps T=D strict while the external node still occupies the daily pool.
        self.assertIsNone(center.admission.claim_node_online())
        self.assertIn(("default", 2), commands.running)
        with patch.object(api, "task_center", center), patch.object(
            api.remote_commands, "sort_window", new=AsyncMock(return_value=None),
        ) as sort:
            self.assertEqual(await api.sort_window(), {"output": None})
            sort.assert_awaited()
        status = center.admission.snapshot()
        self.assertEqual((status["regular_occupied"], status["maintenance_occupied"]), (1, 0))

    async def test_core_wire_sample_distinguishes_android_started_pids_and_legacy_reply(self) -> None:
        core_commands = LDPlayerCommandAPI(config=self.config)
        core = SimpleNamespace(
            test_mode=False, commands=core_commands, logger=SimpleNamespace(info=lambda *_: None),
            _prepare_screenshot_payload=lambda _command, payload, _index: payload,
            _trim_inspect_frame_cache=lambda: None,
        )
        core._handle_vm_command = CoreAgent._handle_vm_command.__get__(core)
        core._refresh_host_memory = CoreAgent._refresh_host_memory.__get__(core)
        core._host_memory_sample_seq = 0
        async def relay(core_id, command, payload, *, timeout):
            return await CoreAgent._handle_command(core, command, payload)

        request = AsyncMock(side_effect=relay)
        registry = SimpleNamespace(
            config=self.config, connections={"default": object()}, request=request,
        )
        commands = RemoteCommandAPI(registry)
        center, _ = self.center(command_type=lambda _: commands)
        memory = {"phys_total_mib": 8192, "phys_avail_mib": 3500, "phys_used_mib": 4692,
                  "commit_total_mib": 1000, "commit_limit_mib": 2000, "core_running_vms": 3,
                  "headroom_additional_vms": 1, "estimated_safe_max_vms": 4,
                  "per_vm_budget_mib": 922, "host_reserve_mib": 2048}
        with (patch("ldplayer2_core.safe_command_api.async_run_exec", new=AsyncMock(
                  return_value="1,Android,0,0,1,123,456\n2,starting,0,0,2,-1,-1\n99,external,0,0,0,-1,567",
              )), patch("run_core_agent.host_memory_snapshot", return_value=memory) as memory_probe):
            self.assertEqual(await center._running_indexes_by_core(), {"default": {1}})
        memory_probe.assert_called_once_with(3)
        self.assertEqual(core._host_memory_sample_seq, 1)
        self.assertEqual(center.admission.memory_block("default"), LaunchDeferred("host_memory_low"))
        blocked = center.preview_scheduler(self.now)
        self.assertTrue(blocked["memory_pressure_cores"]["default"]["paused"])
        self.assertIn("host_memory_low", {node["reason"] for node in blocked["blocked_nodes"]})
        self.assertEqual(center.admission.compute_occupancy().regular, {"default:1", "default:2", "default:99"})
        request.side_effect = None
        request.return_value = {"running": [1]}  # older Core omitted non_idle
        self.assertEqual(await center._running_indexes_by_core(), {"default": {1}})
        self.assertFalse(center.admission.compute_occupancy().sample_trusted)
        self.assertEqual(center.admission.regular_slots(), 0)

    async def test_status_and_reconciler_require_trusted_second_sample_before_mass_drop_release(self):
        for method in ("status_check", "reconcile_emulator_status_once"):
            with self.subTest(method=method):
                config = replace(
                    self.config, nodes=tuple(replace(self.config.nodes[0], id=i, node_id=i) for i in range(1, 8)),
                    runtime=replace(self.config.runtime, max_running_nodes=7),
                    console=replace(self.config.console, metrics_db=str(Path(self.config.console.metrics_db).with_name(f"{method}.db"))),
                )
                center, commands = self.center(config)
                window, = center.get_active_windows()
                center._set_active_windows((window,))
                events = []
                center.set_operational_event_recorder(lambda **event: events.append(event))
                for node in center.nodes.values():
                    node.status = True
                    node.start_times = (self.now - timedelta(minutes=3)).timestamp()
                    node.death_time = self.now + timedelta(minutes=10)
                    node.run_source, node.run_cycle = "scheduler", 1
                    node.run_window_key, node.run_occurrence_date = window.key, window.occurrence_date.isoformat()

                async def sweep():
                    if method == "status_check":
                        await center.status_check((window,))
                    else:
                        await center.reconcile_emulator_status_once()

                full = list(range(1, 8))
                for non_idle in (None, full):
                    with self.subTest(non_idle=non_idle):
                        commands.get_admission_sample = AsyncMock(return_value=([6, 7], non_idle))
                        await sweep()
                        self.assertTrue(all(node.status for node in center.nodes.values()))
                        self.assertEqual(events, [])

                for second, released in ((full, False), ([6, 7], True)):
                    commands.get_admission_sample = AsyncMock(side_effect=[([6, 7], [6, 7]), (second, second)])
                    await sweep()
                    self.assertEqual(commands.get_admission_sample.await_count, 2)
                    self.assertEqual({key for key, node in center.nodes.items() if node.status},
                                     {"default:6", "default:7"} if released else set(center.nodes))
                    self.assertEqual(commands.calls, [])
                    self.assertEqual([event["action"] for event in events], ["core_mass_drop_detected"] if released else [])
                self.assertEqual(len(center.window_node_retry_positions[window.key]), 5)
                self.assertEqual(center.admission.regular_slots(), 5)

    async def test_mass_drop_only_releases_nodes_confirmed_idle_in_both_samples(self):
        for method in ("status_check", "reconcile_emulator_status_once"):
            with self.subTest(method=method):
                config = replace(self.config, nodes=tuple(
                    replace(self.config.nodes[0], id=i, node_id=i) for i in range(1, 8)
                ))
                center, commands = self.center(config)
                window, = center.get_active_windows()
                center._set_active_windows((window,))
                for node in center.nodes.values():
                    node.status = True
                    node.start_times = (self.now - timedelta(minutes=3)).timestamp()
                    node.death_time = self.now + timedelta(minutes=10)
                    node.run_source, node.run_cycle = "scheduler", 1
                    node.run_window_key, node.run_occurrence_date = window.key, window.occurrence_date.isoformat()
                # Node 6 is in the starting/non-idle list at first and confirmed idle only in the second sample.
                commands.get_admission_sample = AsyncMock(side_effect=[([7], [6, 7]), ([7], [7])])
                with patch.object(center, "_relaunch_unexpected_stopped_node", new_callable=AsyncMock) as relaunch:
                    if method == "status_check":
                        await center.status_check((window,))
                    else:
                        await center.reconcile_emulator_status_once()
                relaunch.assert_awaited_once()
                self.assertEqual(relaunch.await_args.args[0].key, "default:6")
                self.assertEqual({key for key, node in center.nodes.items() if node.status}, {"default:6", "default:7"})
                self.assertEqual(set(center.window_node_retry_positions[window.key]), {f"default:{i}" for i in range(1, 6)})

    async def test_80_nodes_1200_concurrent_operations_preserve_capacity_ownership_and_metrics(self) -> None:
        class ConcurrentCommands(FakeCommands):
            async def launch(self, index, core_id=None):
                await asyncio.sleep(0)
                self.assert_unowned(core_id, index)
                return await super().launch(index, core_id)

            async def quit(self, index, core_id=None):
                await asyncio.sleep(0)
                self.assert_unowned(core_id, index)
                return await super().quit(index, core_id)

        config = replace(
            self.config, runtime=replace(self.config.runtime, max_running_nodes=16),
            nodes=tuple(replace(self.config.nodes[0], node_id=i, id=i) for i in range(1, 81)),
        )
        center, commands = self.center(config, ConcurrentCommands)
        admission = center.admission
        owned: set[str] = set()
        commands.assert_unowned = lambda core, index: self.assertNotIn(f"{core}:{index}", owned)
        rng = random.Random(20260521)
        counts = {"maintenance": 0, "deferrals": 0}

        async def operate(action, index):
            key = f"default:{index}"
            actor = center.actors[key]
            if action == 0:
                outcome = await actor.ask(NodeEventType.LAUNCH_REQUESTED, death_time=self.now + timedelta(minutes=5))
                counts["deferrals"] += int(outcome.deferred is not None)
            elif action == 1 and actor.node.status:
                await actor.ask(NodeEventType.QUIT_REQUESTED, mode=Mode.Quit)
            elif action == 2:
                admission.set_intercept(key)
                claimed = admission.claim_node_online()
                if claimed:
                    self.assertFalse(center.nodes[claimed].status)
                    owned.add(claimed)
                    commands.running.add(("default", int(claimed.split(":")[1])))
                    counts["maintenance"] += 1
            elif action == 3 and owned:
                claimed = min(owned)
                commands.running.discard(("default", int(claimed.split(":")[1])))
                admission.mark_maintenance_exit(claimed)
                await center._running_indexes_by_core()
                if claimed in owned and admission.release_node_online(claimed):
                    owned.remove(claimed)
                    admission.set_intercept(claimed, False)
            occupancy = admission.compute_occupancy()
            self.assertLessEqual(len(occupancy.regular), 16)
            self.assertLessEqual(len(occupancy.maintenance), 4)
            self.assertLessEqual(len(occupancy.regular | occupancy.maintenance), 17)
            if len(occupancy.regular | occupancy.maintenance) == 17:
                self.assertEqual((len(occupancy.regular), len(occupancy.maintenance)), (16, 1))
            self.assertTrue(occupancy.regular.isdisjoint(owned))

        for _ in range(60):
            await center._running_indexes_by_core()
            await asyncio.gather(*(operate(rng.randrange(4), rng.randint(1, 80)) for _ in range(20)))
        self.assertGreater(counts["maintenance"], 5)
        self.assertGreater(counts["deferrals"], 25)
        daily = center.metrics.get_daily()
        self.assertEqual(sum(row.launch_count for row in daily.values()), sum(call[0] == "launch" for call in commands.calls))
        self.assertEqual(sum(row.quit_count for row in daily.values()), sum(call[0] == "quit" for call in commands.calls))
        self.assertEqual(sum(row.reboot_count + row.timeout_count for row in daily.values()), 0)

    async def test_manual_launch_can_exceed_max_running_nodes_without_allowing_extra_scheduled_launches(self) -> None:
        base_node = self.config.nodes[0]
        nodes = tuple(replace(base_node, node_id=i, id=i, name=f"node-{i}") for i in range(1, 5))
        cfg = replace(self.config, nodes=nodes, runtime=replace(self.config.runtime, max_running_nodes=2))
        center, commands = self.center(cfg)
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        await center.launch(windows)
        self.assertEqual(len(commands.running), 2)
        # Manual launch of a 3rd node succeeds even though max_running_nodes == 2
        await center.launch_node(3)
        self.assertEqual(len(commands.running), 3)
        self.assertTrue(center.nodes["default:3"].status)
        self.assertEqual(center.nodes["default:3"].run_source, "manual")
        # Scheduled launch must not add a 4th node while running >= max_running_nodes
        await center.launch(windows)
        self.assertEqual(len(commands.running), 3)
        self.assertFalse(center.nodes["default:4"].status)
        # Reconcile/status_check must not evict the manually launched 3rd node
        await center.status_check(windows)
        self.assertTrue(center.nodes["default:3"].status)

    async def test_core_node_reboot_request_respects_manual_guard_cooldown_and_per_run_cap(self) -> None:
        base_node = self.config.nodes[0]
        nodes = tuple(replace(base_node, node_id=i, id=i, name=f"node-{i}") for i in range(1, 4))
        cfg = replace(self.config, nodes=nodes, runtime=replace(self.config.runtime, max_running_nodes=2))
        center, commands = self.center(cfg)
        center.lifecycle_state = "running"
        events: list[dict] = []
        center.set_operational_event_recorder(lambda **kwargs: events.append(kwargs))
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        await center.launch(windows)
        # Simulate a non-require-success run (like Run_PIG_Once) on node 1: must STILL auto-reboot!
        center.nodes["default:1"].run_require_success = False
        # Manual launch on node 3: must NOT auto-reboot
        await center.launch_node(3)
        self.assertEqual(center.nodes["default:3"].run_source, "manual")

        self.assertFalse(
            await center.handle_core_node_reboot_request(
                "default", 3, "boot_flow_failed", "timeout", cooldown_seconds=0,
            )
        )
        self.assertTrue(any(e.get("action") == "core_reboot_request_ignored_manual" for e in events))

        # Scheduled node 1 allows 2 auto-reboots per run, rejects the 3rd with critical health + limit event
        self.assertTrue(
            await center.handle_core_node_reboot_request(
                "default", 1, "boot_flow_failed", "quick_toggle timeout", cooldown_seconds=0,
            )
        )
        # Cooldown blocks immediate duplicate within 30s
        self.assertFalse(
            await center.handle_core_node_reboot_request(
                "default", 1, "boot_flow_failed", "duplicate", cooldown_seconds=30,
            )
        )
        death_time = center.nodes["default:1"].death_time
        self.assertTrue(
            await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "horn stuck 15s", cooldown_seconds=0,
            )
        )
        self.assertEqual(center.nodes["default:1"].death_time, death_time)
        self.assertFalse(
            await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "third attempt", cooldown_seconds=0,
            )
        )
        node = center.nodes["default:1"]
        saved = center._serializable_node_state(node)
        self.assertFalse(node.status)
        self.assertNotIn(("default", 1), commands.running)
        self.assertEqual(saved["core_auto_reboot_count"], 0)
        self.assertIsNone(saved["core_auto_reboot_run_identity"])
        self.assertIsNone(saved["core_auto_reboot_last_at"])
        self.assertFalse(saved["core_auto_reboot_fused"])
        self.assertEqual(saved["core_auto_reboot_fuse_count"], 1)
        until = (self.now + timedelta(minutes=5)).isoformat()
        self.assertEqual(saved["core_auto_reboot_backoff_until"], until)
        self.assertEqual(center._node_to_dict(node)["health"], "critical")
        self.assertEqual(center.window_node_next_cycles[windows[0].key][node.key], 1)
        self.assertIn(node.key, center.window_node_retry_positions[windows[0].key])
        self.assertEqual((center.metrics.get_node_daily(node.key).success_count,
                          center.metrics.get_node_daily(node.key).timeout_count), (0, 0))
        fuse = next(e for e in events if e["action"] == "auto_reboot_limit_reached")
        self.assertDictEqual(
            {k: fuse["payload"][k] for k in ("auto_reboot_count", "fuse_count", "backoff_seconds",
                                               "backoff_until", "action_taken")},
            {"auto_reboot_count": 2, "fuse_count": 1, "backoff_seconds": 300,
             "backoff_until": until, "action_taken": "fuse_quit_backoff"},
        )
        self.assertTrue(any(e["action"] == "scheduler_fuse_stop" and e["severity"] == "warning" for e in events))
        self.assertEqual(sum(1 for call in commands.calls if call == ("reboot", "default", 1)), 2)
        self.assertEqual(sum(1 for call in commands.calls if call == ("quit", "default", 1)), 1)
        self.assertIn("auto-reboot fused stop", center.last_replan_reason)

        # RemoteCoreRegistry dispatches core.node.reboot_request asynchronously to listener
        from ldplayer2_core.remote_commands import RemoteCoreRegistry
        registry = RemoteCoreRegistry(config=cfg)
        dispatched: list[tuple[str, int, str, str]] = []
        done = asyncio.Event()

        async def listener(core_id: str, node_id: int, reason: str, detail: str) -> None:
            dispatched.append((core_id, node_id, reason, detail))
            done.set()

        registry.node_reboot_request_listener = listener
        conn = await registry.register("default", SimpleNamespace(send_text=AsyncMock()), capabilities={})
        await registry.handle_message(conn, {
            "type": "core.node.reboot_request",
            "payload": {"node_id": 1, "reason": "boot_flow_failed", "detail": "timed out"},
        })
        await asyncio.wait_for(done.wait(), timeout=2.0)
        self.assertEqual(dispatched, [("default", 1, "boot_flow_failed", "timed out")])

    async def test_intercepted_node_auto_reboot_yields_to_maintenance_instead_of_stalling(self) -> None:
        sub_root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def fresh_center(tag: str):
            base = make_config(str(sub_root / f"{tag}.sqlite"))
            return self.center(replace(base, runtime=replace(base.runtime, max_auto_reboots_per_run=2)))

        # 1. Core/script reboot signal on intercepted scheduler node yields immediately without consuming reboot budget.
        center, commands = fresh_center("core_yield")
        events: list[dict] = []
        center.set_operational_event_recorder(lambda **ev: events.append(ev))
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        center.lifecycle_state = "running"
        await center.launch(windows)
        node = center.nodes["default:1"]
        self.assertTrue(node.status)
        center.admission.set_intercept(node.key)
        center.admission.changed.clear()

        self.assertFalse(
            await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "登录页等待进入游戏按钮超时(15秒)",
            )
        )
        self.assertFalse(node.status)
        self.assertNotIn(("default", 1), commands.running)
        self.assertEqual(center._core_auto_reboot_retries, {})
        self.assertEqual(node.core_auto_reboot_count, 0)
        self.assertIsNone(node.core_auto_reboot_backoff_until)
        self.assertFalse(node.core_auto_reboot_fused)
        self.assertEqual(node.core_auto_reboot_fuse_count, 0)
        self.assertEqual(sum(1 for call in commands.calls if call == ("reboot", "default", 1)), 0)
        self.assertEqual(sum(1 for call in commands.calls if call == ("quit", "default", 1)), 1)
        self.assertTrue(center.admission.changed.is_set())
        self.assertIsNone(center.actors[node.key].cooldown_until)
        self.assertEqual(center.window_node_next_cycles[windows[0].key][node.key], 1)
        self.assertIn(node.key, center.window_node_retry_positions[windows[0].key])
        self.assertEqual(center.metrics.get_node_daily(node.key).timeout_count, 0)
        self.assertEqual(center.metrics.list_recent_stability_events(since=self.now - timedelta(days=1), limit=20), [])
        yield_ev = next(e for e in events if e["action"] == "scheduler_maintenance_yield_stop")
        self.assertEqual(yield_ev["severity"], "info")
        self.assertEqual(yield_ev["payload"]["trigger_source"], "core")
        self.assertEqual(yield_ev["payload"]["trigger_reason"], "script_login_network_error")
        await center._running_indexes_by_core()
        self.assertEqual(center.admission.claim_node_online(), node.key)

        # 2. Detection threshold_reboot (need_reboot=True) on intercepted node also yields cleanly.
        center2, commands2 = fresh_center("detection_yield")
        events2: list[dict] = []
        center2.set_operational_event_recorder(lambda **ev: events2.append(ev))
        windows2 = center2.get_active_windows()
        center2._set_active_windows(windows2)
        center2.lifecycle_state = "running"
        await center2.launch(windows2)
        node2 = center2.nodes["default:1"]
        self.assertTrue(node2.status)
        node2.need_reboot = True
        node2.detection_reboot_trigger = ("threshold_reboot", "stable_unknown")
        center2.admission.set_intercept(node2.key)
        await center2.status_check(windows2)
        self.assertFalse(node2.status)
        self.assertFalse(node2.need_reboot)
        self.assertIsNone(node2.detection_reboot_trigger)
        self.assertEqual(sum(1 for call in commands2.calls if call == ("reboot", "default", 1)), 0)
        self.assertEqual(sum(1 for call in commands2.calls if call == ("quit", "default", 1)), 1)
        yield_ev2 = next(e for e in events2 if e["action"] == "scheduler_maintenance_yield_stop")
        self.assertEqual(yield_ev2["payload"]["trigger_source"], "detection")
        self.assertEqual(yield_ev2["payload"]["trigger_reason"], "threshold_reboot")
        self.assertEqual(yield_ev2["payload"]["rule_id"], "stable_unknown")
        await center2._running_indexes_by_core()
        self.assertEqual(center2.admission.claim_node_online(), node2.key)

        # 3. Host-exclusive soft drain also triggers maintenance yield on auto-reboot.
        center3, commands3 = fresh_center("host_drain_yield")
        windows3 = center3.get_active_windows()
        center3._set_active_windows(windows3)
        center3.lifecycle_state = "running"
        await center3.launch(windows3)
        self.assertTrue(center3.nodes["default:1"].status)
        self.assertTrue(center3.admission.register_host_exclusive("default"))
        node3 = center3.nodes["default:1"]
        node3.need_reboot = True
        await center3.status_check(windows3)
        self.assertFalse(node3.status)
        self.assertEqual(sum(1 for call in commands3.calls if call == ("quit", "default", 1)), 1)

        # 4. Race fallback: intercept added while _reboot_node returns LaunchDeferred("maintenance").
        center4, commands4 = fresh_center("race_yield")
        windows4 = center4.get_active_windows()
        center4._set_active_windows(windows4)
        center4.lifecycle_state = "running"
        await center4.launch(windows4)
        node4 = center4.nodes["default:1"]
        self.assertTrue(node4.status)

        async def racing_reboot(*_args, **_kwargs):
            center4.admission.set_intercept(node4.key)
            return LaunchDeferred("maintenance")

        with patch.object(center4, "_reboot_node", side_effect=racing_reboot):
            self.assertFalse(
                await center4.handle_core_node_reboot_request("default", 1, "boot_flow_failed", "race"),
            )
        self.assertFalse(node4.status)
        self.assertEqual(node4.core_auto_reboot_count, 0)
        self.assertEqual(center4._core_auto_reboot_retries, {})
        self.assertEqual(sum(1 for call in commands4.calls if call == ("quit", "default", 1)), 1)

        # 5. Manual launch node is not forcibly yielded by detection reboot while intercepted.
        center5, commands5 = fresh_center("manual_preserved")
        windows5 = center5.get_active_windows()
        center5._set_active_windows(windows5)
        center5.lifecycle_state = "running"
        await center5.launch_node(1)
        node5 = center5.nodes["default:1"]
        self.assertTrue(node5.status)
        node5.need_reboot = True
        center5.admission.set_intercept(node5.key)
        await center5.status_check(windows5)
        self.assertTrue(node5.status)
        self.assertEqual(sum(1 for call in commands5.calls if call == ("quit", "default", 1)), 0)
