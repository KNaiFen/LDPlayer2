from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ldplayer2_core import node as node_module
from ldplayer2_core.config import ScheduleWindow
from ldplayer2_core.events import NodeEventType
from ldplayer2_core.remote_commands import RemoteCoreError
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import MaintenanceConflict, NodeTombstone, TaskCenter
from tests.helpers import FakeCommands, fast_node_sleep, frozen_datetime, make_config


NOW = datetime(2026, 6, 15, 12, 0, 0, 123456)


class SchedulerExitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        self.enterContext(fast_node_sleep())
        self.enterContext(patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW)))
        for module in ("actor", "metrics"):
            self.enterContext(patch(f"ldplayer2_core.{module}.datetime", frozen_datetime(NOW)))
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        self.config = replace(config, runtime=replace(config.runtime, loop_interval_seconds=3))

    def make_center(self, *, extra_cores: tuple[str, ...] = ()) -> TaskCenter:
        config = self.config
        if extra_cores:
            config = replace(
                config,
                cores=(*config.cores, *(replace(config.cores[0], id=key) for key in extra_cores)),
                nodes=(*config.nodes, *(replace(config.nodes[0], core_id=key) for key in extra_cores)),
            )
        self.commands = FakeCommands(config)
        center = TaskCenter(commands=self.commands, config=config)
        self.addAsyncCleanup(center._settle_runtime_workers)
        return center

    def track_current_window(self, center: TaskCenter, now: datetime = NOW) -> None:
        center.current_windows = center.get_active_windows(now)
        center.current_window = center.current_windows[0]
        center.current_window_keys = (center.current_window.key,)

    def mark_running(self, center: TaskCenter, key: str = "default:1") -> None:
        node = center.nodes[key]
        node.status = True
        node.run_source = "scheduler"
        node.run_mode_id = "Run"
        node.run_plan_id = "main"
        node.run_cycle = 1
        node.death_time = NOW + timedelta(seconds=1)
        node.start_times = (NOW - timedelta(minutes=5)).timestamp()
        node.last_screen_time = NOW - timedelta(minutes=5)
        self.commands.running.add((node.core_id, node.node_id))

    async def test_outside_window_stops_before_reset_and_ignores_stale_running_list(self) -> None:
        center = self.make_center()
        self.mark_running(center)
        node = center.nodes["default:1"]
        node.times = 4
        events = []
        center.set_operational_event_recorder(lambda **event: events.append(event["action"]))

        async def quit_with_stale_list(index: int, *, core_id: str) -> None:
            self.assertTrue(node.status)
            self.assertEqual(node.times, 4)
            self.commands.calls.append(("quit", core_id, index))

        async def finish(seconds: float) -> None:
            self.assertEqual(seconds, self.config.runtime.idle_reset_sleep_seconds)
            center.stop_requested = True

        with (
            patch.object(center, "get_active_windows", return_value=()),
            patch.object(center, "reconcile_emulator_status_forever", new_callable=AsyncMock),
            patch.object(self.commands, "quit", side_effect=quit_with_stale_list),
            patch.object(center, "_sleep", side_effect=finish),
        ):
            await asyncio.wait_for(center.run_forever(), timeout=5)
            await center.reconcile_emulator_status_once(refresh_windows=True)

        self.assertEqual(events, ["scheduler_policy_stop"])
        self.assertFalse(node.status)
        self.assertEqual(node.times, 0)
        self.assertEqual(center._running_list_stop_grace_until[node.key], NOW + timedelta(seconds=120))
        self.assertEqual(self.commands.calls.count(("quit", "default", 1)), 1)

    async def test_outside_window_retries_failure_and_offline_without_resetting_idle_again(self) -> None:
        center = self.make_center()
        self.mark_running(center)
        running = center.nodes["default:1"]
        idle = center.nodes["default:2"]
        idle.times = 2
        idle_actor = center.actors[idle.key]
        versions = []

        async def retry_then_finish(seconds: float) -> None:
            self.assertEqual(seconds, self.config.runtime.loop_interval_seconds)
            self.assertTrue(running.status)
            self.assertEqual(running.run_cycle, 1)
            versions.append(idle_actor.state_version)
            center.stop_requested = len(versions) == 2

        with (
            patch.object(center, "get_active_windows", return_value=()),
            patch.object(center, "reconcile_emulator_status_forever", new_callable=AsyncMock),
            patch.object(center, "_core_available", side_effect=lambda _: not versions),
            patch.object(self.commands, "quit", side_effect=RuntimeError("offline")) as quit_command,
            patch.object(center, "_sleep", side_effect=retry_then_finish),
            patch.object(center.actors[running.key], "reset_all", wraps=center.actors[running.key].reset_all) as reset,
        ):
            await asyncio.wait_for(center.run_forever(), timeout=5)
        quit_command.assert_awaited_once_with(1, core_id="default")
        reset.assert_not_called()
        self.assertEqual(versions, [1, 1])
        self.assertEqual(idle.times, 0)

    async def test_opening_window_during_serial_policy_stops_protects_remaining_nodes(self) -> None:
        center = self.make_center()
        self.mark_running(center)
        self.mark_running(center, "default:2")
        windows = center.get_active_windows()
        active = ()
        quit_command = self.commands.quit

        async def quit_and_open(index: int, *, core_id: str) -> None:
            nonlocal active
            await quit_command(index, core_id=core_id)
            active = windows

        with (
            patch.object(center, "get_active_windows", side_effect=lambda: active),
            patch.object(center, "reconcile_emulator_status_forever", new_callable=AsyncMock),
            patch.object(self.commands, "quit", side_effect=quit_and_open) as quit_mock,
            patch.object(center, "running", new_callable=AsyncMock) as running,
            patch.object(center, "_sleep", new_callable=AsyncMock) as sleep,
        ):
            async def enter_window(*args, **kwargs) -> None:
                center.stop_requested = True

            running.side_effect = enter_window
            await asyncio.wait_for(center.run_forever(), timeout=5)
            running.assert_awaited_once_with(windows, reset_on_entry=True)
            sleep.assert_not_awaited()
        quit_mock.assert_awaited_once_with(1, core_id="default")
        self.assertTrue(center.nodes["default:2"].status)

    async def test_policy_stop_rechecks_window_when_actor_dispatches(self) -> None:
        center = self.make_center()
        self.mark_running(center)
        windows = center.get_active_windows()
        active = ()
        actor = center.actors["default:1"]
        ask = actor.ask

        async def ask_after_window_opens(*args, **kwargs):
            nonlocal active
            active = windows
            return await ask(*args, **kwargs)

        with (
            patch.object(center, "get_active_windows", side_effect=lambda: active),
            patch.object(actor, "ask", side_effect=ask_after_window_opens),
        ):
            await center.reconcile_emulator_status_once(refresh_windows=True, policy_only=True)
        self.assertTrue(actor.node.status)
        self.assertNotIn(("quit", "default", 1), self.commands.calls)

    async def test_window_entry_confirms_each_core_from_initial_targets_and_respects_actor_version(self) -> None:
        center = self.make_center(extra_cores=("other", "late"))
        keys = ("default:1", "default:2", "other:1", "late:1")
        for key in keys:
            self.mark_running(center, key)
        other = center.nodes["other:1"]
        other.death_time = NOW - timedelta(seconds=1)
        other.need_quit = True
        other.need_quit_detected_at = NOW - timedelta(seconds=2)
        calls = []
        available = {"default", "other"}
        quitall = self.commands.quitall
        versions = {key: center.actors[key].state_version for key in keys}

        async def quit_each(*, core_id: str) -> None:
            calls.append(core_id)
            if core_id == "other":
                raise RuntimeError("other core stopped responding")
            available.add("late")
            await center.reconcile_emulator_status_once(refresh_windows=True)
            with self.assertRaisesRegex(MaintenanceConflict, "core_action"):
                await center.reboot_node(2)
            # Simulate a late state notification while the batch stop is in flight.
            center.actors["default:2"].reset_after_quitall()
            self.mark_running(center, "default:2")
            await quitall(core_id=core_id)

        center.stop_requested = True
        with (
            patch.object(center, "_core_available", side_effect=lambda key: key in available),
            patch.object(self.commands, "quitall", side_effect=quit_each),
        ):
            await center.running(center.get_active_windows())
        self.assertEqual(calls, ["default", "other"])
        self.assertFalse(center.nodes["default:1"].status)
        self.assertEqual(center.actors["default:1"].state_version, versions["default:1"] + 1)
        self.assertEqual(center._running_list_stop_grace_until, {"default:1": NOW + timedelta(seconds=120)})
        self.assertEqual(center._pending_window_exit_stops, set(keys[1:]))
        for key in keys[1:]:
            self.assertTrue(center.nodes[key].status)
            self.assertIsNone(center.nodes[key].run_cycle)
        self.assertEqual(center.actors["default:2"].state_version, versions["default:2"] + 1)
        self.assertEqual([call for call in self.commands.calls if call[0] == "quit"], [])

    async def test_failed_window_entry_with_same_mode_only_settles_old_run_as_policy_stop(self) -> None:
        scheduler = self.config.scheduler
        plan = replace(scheduler.plans[0], schedule=(
            ScheduleWindow(start="00:00", end="12:00", mode="Run"),
            ScheduleWindow(start="12:00", end="23:59", mode="Run"),
        ))
        self.config = replace(self.config, scheduler=replace(scheduler, plans=(plan,)))
        center = self.make_center()
        self.track_current_window(center, NOW - timedelta(minutes=1))
        self.mark_running(center)
        node = center.nodes["default:1"]
        node.death_time = NOW - timedelta(seconds=1)
        node.need_quit = True
        node.need_quit_detected_at = NOW - timedelta(seconds=10)
        center.stop_requested = True
        windows = center.get_active_windows()
        with patch.object(self.commands, "quitall", side_effect=RuntimeError("no confirmation")):
            await center.running(windows)
        center.stop_requested = False
        self.assertTrue(node.status)
        self.assertIn(node.key, center._pending_window_exit_stops)
        self.assertFalse(center._should_request_status_screenshot(node))
        await center.launch(windows)
        self.assertFalse(any(call[0] == "launch" for call in self.commands.calls))

        self.commands.running.clear()
        events = []
        center.set_operational_event_recorder(lambda **event: events.append(event["action"]))
        await center.reconcile_emulator_status_once(refresh_windows=True)
        await asyncio.to_thread(flush_sqlite_background_writes)
        self.assertEqual(events, ["scheduler_policy_stop"])
        self.assertFalse(node.status)
        self.assertNotIn(node.key, center._pending_window_exit_stops)
        self.assertEqual(center.window_node_next_cycles, {windows[0].key: {}})
        daily = center.metrics.get_node_daily(node.key)
        self.assertEqual((daily.success_count, daily.timeout_count, daily.launch_count), (0, 0, 0))

    async def test_staggered_cutover_keeps_continuous_plan_and_in_flight_patch(self) -> None:
        base = self.config
        for shared_core in (True, False):
            with self.subTest(shared_core=shared_core):
                main = replace(base.scheduler.plans[0], schedule=(
                    ScheduleWindow(start="00:00", end="12:00", mode="Run"),
                    ScheduleWindow(start="12:00", end="23:59", mode="Run"),
                ))
                steady = replace(main, id="steady", schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run"),))
                steady_core = "default" if shared_core else "other"
                self.config = replace(
                    base,
                    cores=(*base.cores, replace(base.cores[0], id="other")),
                    nodes=(base.nodes[0], replace(base.nodes[1], core_id=steady_core, plan_id="steady")),
                    scheduler=replace(base.scheduler, plans=(main, steady)),
                    console=replace(base.console, metrics_db=str(Path(base.console.metrics_db).with_name(f"parallel-{shared_core}.db"))),
                )
                center = self.make_center()
                old, continuous = center.get_active_windows(NOW - timedelta(minutes=1))
                center._set_active_windows((old, continuous))
                self.mark_running(center)
                running = center.nodes[f"{steady_core}:2"]
                self.mark_running(center, running.key)
                running.run_plan_id = "steady"
                running.run_window_key = continuous.key
                running.run_occurrence_date = continuous.occurrence_date.isoformat()
                center.group_current_times = {"main": 2, "steady": 5}
                progress_maps = (
                    center.window_node_attempts, center.window_node_next_cycles, center.window_node_retry_positions,
                    center.window_node_success_cycles, center.window_node_completed,
                )
                lookups = ({running.key: 1}, {running.key: 1}, {running.key: 4}, {running.key: {1}}, {"gone"})
                for mapping, value in zip(progress_maps, lookups):
                    mapping[continuous.key] = value
                center._window_progress_generation[continuous.key] = 6
                center.runtime_store.save(center.build_runtime_snapshot("paused"))
                restored = TaskCenter(commands=self.commands, config=center.config)
                self.assertEqual(restored.current_window_keys, (continuous.key,))
                self.assertTrue(restored.nodes[running.key].status)
                self.assertEqual(restored.nodes[running.key].run_window_key, continuous.key)
                self.assertEqual(restored.group_current_times, {"steady": 5})
                self.assertEqual(restored.window_node_retry_positions, {continuous.key: {running.key: 4}})
                self.assertTrue(restored.nodes["default:1"].status)
                self.assertEqual(restored._pending_window_exit_stops, {"default:1"})
                self.assertIsNone(restored.nodes["default:1"].run_cycle)
                self.commands.running.discard((steady_core, 2))
                entered, release = asyncio.Event(), asyncio.Event()
                original_launch = self.commands.launch

                async def patch_launch(index: int, *, core_id: str) -> None:
                    entered.set()
                    await release.wait()
                    await original_launch(index, core_id=core_id)

                with patch.object(self.commands, "launch", side_effect=patch_launch):
                    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                        patch_run = tasks.create_task(center._relaunch_unexpected_stopped_node(running, continuous, continuous.mode))
                        await entered.wait()
                        center.stop_requested = True
                        await center.running(center.get_active_windows())
                        center.stop_requested = False
                        release.set()
                    self.assertTrue(patch_run.result())
                await center.status_check(center.current_windows)
                self.assertFalse(center.nodes["default:1"].status)
                self.assertEqual(center.group_current_times, {"main": 0, "steady": 5})
                self.assertEqual(center._window_progress_generation[continuous.key], 6)
                for mapping, value in zip(progress_maps, lookups):
                    self.assertIs(mapping[continuous.key], value)
                    self.assertNotIn(old.key, mapping)
                self.assertTrue(running.status)
                self.assertEqual(running.run_window_key, continuous.key)
                self.assertEqual(running.current_reboot_count, 1)
                destructive = {"quitall", "adb_restart", "delete_all_temp_files"}
                self.assertEqual(
                    [(action, core) for action, core, _ in self.commands.calls if action in destructive],
                    [(action, "other" if shared_core else "default") for action in
                     ("quitall", "adb_restart", "delete_all_temp_files")],
                )
                if shared_core:
                    self.assertIn(("quit", "default", 1), self.commands.calls)

    async def test_launch_and_patch_confirmation_revalidate_hot_update_plan_move_and_same_mode_cutover(self) -> None:
        base = self.config
        for action in ("launch", "patch"):
            for change in ("sequence", "plan", "occurrence"):
                with self.subTest(action=action, change=change):
                    before = NOW - timedelta(minutes=5)
                    now = before

                    class MovingDateTime(datetime):
                        @classmethod
                        def now(cls, tz=None):
                            return cls.fromtimestamp(now.timestamp(), tz)

                    main = replace(base.scheduler.plans[0], schedule=(
                        ScheduleWindow(start="00:00", end="12:00", mode="Run"),
                        ScheduleWindow(start="12:00", end="23:59", mode="Run"),
                    ))
                    second = replace(main, id="second", schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run"),))
                    db = Path(base.console.metrics_db).with_name(f"{action}-{change}.db")
                    self.config = replace(
                        base, nodes=base.nodes[:1], scheduler=replace(base.scheduler, plans=(main, second)),
                        console=replace(base.console, metrics_db=str(db)),
                    )
                    center = self.make_center()
                    window = center.get_active_window(before)
                    center._set_active_windows(center.get_active_windows(before))
                    node = center.nodes["default:1"]
                    plan = center._resolve_run_plan(node, window.mode, window, now=before)
                    active_tasks = ({"id": "old-task"},)
                    plan = replace(plan, active_tasks=active_tasks)
                    deadline = NOW + timedelta(minutes=30)
                    if action == "patch":
                        self.mark_running(center)
                        self.commands.running.discard((node.core_id, node.node_id))
                        node.update_state(
                            death_time=deadline, run_window_key=window.key, run_occurrence_date=window.occurrence_date.isoformat(),
                            run_active_tasks=list(active_tasks),
                        )
                    entered, release = asyncio.Event(), asyncio.Event()
                    original_launch = self.commands.launch

                    async def launch(index: int, *, core_id: str) -> None:
                        entered.set()
                        await release.wait()
                        await original_launch(index, core_id=core_id)

                    with (
                        patch("ldplayer2_core.task_center.datetime", MovingDateTime),
                        patch.object(self.commands, "launch", side_effect=launch),
                    ):
                        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                            task = tasks.create_task(
                                center._run_node(node, deadline, plan=plan, active_window=window) if action == "launch"
                                else center._relaunch_unexpected_stopped_node(node, window, window.mode)
                            )
                            await entered.wait()
                            if change == "sequence":
                                changed = replace(window.mode, sequence=(
                                    replace(window.mode.sequence[0], require_success=False),
                                ))
                                next_config = replace(center.config, scheduler=replace(center.scheduler, modes={"Run": changed}))
                            elif change == "plan":
                                next_config = replace(center.config, nodes=(replace(center.config.nodes[0], plan_id="second"),))
                            else:
                                now = NOW
                                next_config = None
                            if next_config is not None:
                                center.commit_config_update(center.prepare_config_update(next_config))
                            release.set()
                        self.assertTrue(task.result())
                        self.assertTrue(node.status)
                        self.assertEqual(node.death_time, deadline)
                        self.assertTrue(node.run_require_success)
                        self.assertEqual(node.run_active_tasks, list(active_tasks))
                        self.assertEqual(node.run_source, "config_reset")
                        self.assertEqual((node.run_plan_id, node.run_mode_id, node.run_cycle,
                                          node.run_window_key, node.run_occurrence_date), (None,) * 5)
                        self.assertFalse(center.window_node_attempts[window.key])
                        expected_pending = {node.key} if change != "sequence" else set()
                        self.assertEqual(center._pending_window_exit_stops, expected_pending)
                        center.runtime_store.save(center.build_runtime_snapshot("paused"))
                        restored = TaskCenter(commands=self.commands, config=center.config)
                        self.assertTrue(restored.nodes[node.key].status)
                        self.assertEqual(restored._pending_window_exit_stops, expected_pending)
                        self.assertIsNone(restored.nodes[node.key].run_cycle)

    async def test_sampling_distinguishes_reconnected_unsampled_core_from_empty_result(self) -> None:
        for status_method in ("status_check", "reconcile_emulator_status_once"):
            with self.subTest(status_method=status_method):
                center = self.make_center(extra_cores=("other",))
                self.track_current_window(center)
                self.mark_running(center)
                self.mark_running(center, "default:2")
                center.nodes["default:2"].death_time = NOW - timedelta(seconds=1)
                self.commands.running.clear()
                online = {"other"}
                sampled = []

                async def list_running(*, core_id: str) -> list[int]:
                    sampled.append(core_id)
                    online.add("default")
                    return []

                async def check() -> None:
                    if status_method == "status_check":
                        await center.status_check(center.current_windows)
                    else:
                        await center.reconcile_emulator_status_once(refresh_windows=True)

                with (
                    patch.object(center, "_core_available", side_effect=online.__contains__),
                    patch.object(self.commands, "get_running_list", side_effect=list_running),
                ):
                    await check()
                    self.assertEqual(sampled, ["other"])
                    self.assertFalse(any(call[0] == "launch" for call in self.commands.calls))
                    self.assertIn(("quit", "default", 2), self.commands.calls)
                    self.assertTrue(center.nodes["default:1"].status)
                    await check()
                    self.assertEqual(sampled, ["other", "default", "other", "default", "other"])
                self.assertEqual(self.commands.calls.count(("launch", "default", 1)), 1)

    async def test_missing_scheduled_emulator_releases_slot_without_execution_error(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        node = center.nodes["default:1"]
        node.need_quit = True
        node.need_quit_detected_at = NOW
        original_quit = self.commands.quit

        async def missing(index: int, *, core_id: str) -> None:
            await original_quit(index, core_id=core_id)
            raise RemoteCoreError("removed", error_code="emulator_not_found")

        with patch.object(self.commands, "quit", side_effect=missing):
            await center.status_check(center.current_windows)
        self.assertFalse(node.status)
        self.assertEqual(sum(item.status for item in center.nodes.values()), 0)
        await self.assert_single_success(center, advance=True)
        self.assertIsNone(center.actors[node.key].last_error)
        self.assertEqual(center.stability.evaluate(node.key, now=NOW).errors_24h, 0)

    async def test_confirmed_quit_settles_once_before_cleanup_or_sleep_can_be_cancelled(self) -> None:
        base = self.config
        for phase in ("cleanup", "sleep"):
            for transition in ("pause", "prepare_for_backend_restart"):
                with self.subTest(phase=phase, transition=transition):
                    db = Path(base.console.metrics_db).with_name(f"quit-{phase}-{transition}.db")
                    self.config = replace(base, console=replace(base.console, metrics_db=str(db)))
                    center = self.make_center()
                    self.track_current_window(center)
                    self.mark_running(center)
                    self.detect_success(center)
                    center.lifecycle_state = "running"
                    entered = asyncio.Event()

                    async def block(*args, **kwargs) -> None:
                        entered.set()
                        await asyncio.Event().wait()

                    target, method = (self.commands, "delete_number_temp_files") if phase == "cleanup" else (
                        node_module, "_node_sleep",
                    )
                    with patch.object(target, method, side_effect=block):
                        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                            check = tasks.create_task(center.status_check(center.current_windows))
                            await entered.wait()
                            self.assertFalse(center.nodes["default:1"].status)
                            self.assertEqual(center.nodes["default:1"].times, 1)
                            self.assertEqual(center.window_node_success_cycles[center.current_window_keys[0]], {"default:1": {1}})
                            await getattr(center, transition)()
                    self.assertTrue(check.cancelled())
                    await self.assert_single_success(center, advance=True)
                    restored = self.make_center()
                    self.assertEqual(restored.nodes["default:1"].times, 1)
                    self.assertFalse(restored.nodes["default:1"].status)
                    self.assertEqual(restored.window_node_success_cycles, center.window_node_success_cycles)

    async def test_zero_idle_delay_and_idle_reconciler_do_not_resave_unchanged_state(self) -> None:
        self.config = replace(self.config, runtime=replace(self.config.runtime, idle_reset_sleep_seconds=0))
        center = self.make_center()
        waits = []

        async def tick(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 3:
                center.stop_requested = True

        with (
            patch.object(center, "get_active_windows", return_value=()),
            patch.object(center, "reconcile_emulator_status_forever", new_callable=AsyncMock),
            patch.object(center, "_sleep", side_effect=tick),
            patch.object(center.runtime_store, "save", wraps=center.runtime_store.save) as save,
            patch.object(center.runtime_store, "save_async", wraps=center.runtime_store.save_async) as save_async,
        ):
            await center.run_forever()
            self.assertEqual(waits, [0.5] * 3)
            save.assert_not_called()
            save_async.assert_called_once()
        self.assertTrue(center.runtime_store._background_writer.flush(timeout=5.0))
        center.stop_requested = False
        waits.clear()
        with (
            patch.object(center, "get_active_windows", return_value=()),
            patch("ldplayer2_core.task_center.asyncio.sleep", side_effect=tick),
            patch.object(center.runtime_store, "save", wraps=center.runtime_store.save) as save,
            patch.object(center.runtime_store, "save_async", wraps=center.runtime_store.save_async) as save_async,
        ):
            await center.reconcile_emulator_status_forever()
            self.assertEqual(len(waits), 3)
            save.assert_not_called()
            save_async.assert_not_called()

    async def test_auto_tap_rejects_an_older_actor_state_version(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        node = center.nodes["default:1"]
        node.need_click = [12, 34]
        original_list = self.commands.get_running_list

        async def list_after_config_change(*, core_id: str) -> list[int]:
            await center.actors[node.key].ask(NodeEventType.CONFIG_CHANGED)
            return await original_list(core_id=core_id)

        with patch.object(self.commands, "get_running_list", side_effect=list_after_config_change):
            await center.status_check(center.current_windows)
        self.assertEqual(node.need_click, [12, 34])
        self.assertFalse(any(call[0] == "tap" for call in self.commands.calls))
        await center.status_check(center.current_windows)
        self.assertEqual(self.commands.calls.count(("tap", "default", 1)), 1)

    def detect_success(self, center: TaskCenter) -> None:
        center._apply_detection_result(center.nodes["default:1"], {"type": "quit_success"})

    async def assert_single_success(self, center: TaskCenter, *, advance: bool) -> None:
        await asyncio.to_thread(flush_sqlite_background_writes)
        key = "default:1"
        window_key = center.current_window_keys[0]
        daily = center.metrics.get_node_daily(key)
        self.assertEqual((daily.success_count, daily.timeout_count), (1, 0))
        events = center.metrics.list_recent_stability_events(since=NOW - timedelta(minutes=10))
        self.assertEqual([event["event_type"] for event in events], ["clean_success"])
        self.assertEqual(center.window_node_success_cycles.get(window_key, {}).get(key), {1} if advance else None)
        self.assertEqual(self.commands.calls.count(("quit", "default", 1)), 1)
        self.assertIsNone(center.nodes[key].need_quit_detected_at)

    async def test_status_check_uses_first_detection_time_even_after_deadline(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        node = center.nodes["default:1"]
        self.assertFalse(center._should_request_status_screenshot(node))
        self.assertEqual(node.need_quit_detected_at, NOW)

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW + timedelta(seconds=2))):
            self.detect_success(center)
            self.assertEqual(node.need_quit_detected_at, NOW)
            await center.status_check(center.current_windows)
        await self.assert_single_success(center, advance=True)

    async def test_competing_reconciler_and_status_check_only_settle_success_once(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        entered, release = asyncio.Event(), asyncio.Event()
        quit = self.commands.quit

        async def blocked_quit(index: int, *, core_id: str) -> None:
            entered.set()
            await release.wait()
            await quit(index, core_id=core_id)

        with (
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW + timedelta(seconds=2))),
            patch.object(self.commands, "quit", side_effect=blocked_quit),
            patch.object(center, "_quit_node", wraps=center._quit_node) as settle,
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(center.status_check(center.current_windows))
                await entered.wait()
                tasks.create_task(center.reconcile_emulator_status_once(refresh_windows=True))
                await asyncio.sleep(0)
                release.set()
        self.assertEqual(settle.await_count, 2)
        await self.assert_single_success(center, advance=True)

    async def test_reconciler_settles_pre_deadline_success_instead_of_relaunch(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        self.commands.running.clear()
        await center.reconcile_emulator_status_once(refresh_windows=True)
        self.assertFalse(any(call[0] == "launch" for call in self.commands.calls))
        await self.assert_single_success(center, advance=True)

    async def test_detection_at_deadline_is_timeout_in_status_and_later_in_reconciler(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        for index, delay in ((1, 0), (2, 1)):
            node = center.nodes[f"default:{index}"]
            self.mark_running(center, node.key)
            with patch(
                "ldplayer2_core.task_center.datetime", frozen_datetime(node.death_time + timedelta(seconds=delay))
            ):
                center._apply_detection_result(node, {"type": "quit_success"})
            with patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW + timedelta(seconds=3))):
                if index == 1:
                    await center.status_check(center.current_windows)
                else:
                    await center.reconcile_emulator_status_once(refresh_windows=True)
        await asyncio.to_thread(flush_sqlite_background_writes)
        for key in center.nodes:
            daily = center.metrics.get_node_daily(key)
            self.assertEqual((daily.success_count, daily.timeout_count), (0, 1))
        events = center.metrics.list_recent_stability_events(since=NOW)
        self.assertEqual([event["event_type"] for event in events], ["timeout", "timeout"])

    async def test_policy_stop_takes_precedence_over_pre_deadline_detection(self) -> None:
        center = self.make_center()
        self.mark_running(center)
        self.detect_success(center)
        events = []
        center.set_operational_event_recorder(lambda **event: events.append(event["action"]))
        await center.status_check(())
        self.assertEqual(events, ["scheduler_policy_stop"])
        await asyncio.to_thread(flush_sqlite_background_writes)
        daily = center.metrics.get_node_daily("default:1")
        self.assertEqual((daily.success_count, daily.timeout_count), (0, 0))

    async def test_config_reset_preserves_detection_but_does_not_advance_new_sequence(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        scheduler = center.scheduler
        updated = replace(scheduler, modes={"Run": replace(scheduler.modes["Run"], repeat_last_cycle=True)})
        center.commit_config_update(center.prepare_config_update(replace(center.config, scheduler=updated)))
        node = center.nodes["default:1"]
        self.assertEqual(node.need_quit_detected_at, NOW)
        self.assertIsNone(node.run_cycle)
        await center.reconcile_emulator_status_once(refresh_windows=True)
        await self.assert_single_success(center, advance=False)

    async def test_mode_update_during_in_flight_quit_cannot_write_old_cycle(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        quit = self.commands.quit

        async def quit_while_config_changes(index: int, *, core_id: str) -> None:
            scheduler = center.scheduler
            updated = replace(scheduler, modes={"Run": replace(scheduler.modes["Run"], repeat_last_cycle=True)})
            center.commit_config_update(center.prepare_config_update(replace(center.config, scheduler=updated)))
            await quit(index, core_id=core_id)

        with patch.object(self.commands, "quit", side_effect=quit_while_config_changes):
            await center.status_check(center.current_windows)
        self.assertEqual(center.window_node_next_cycles, {center.current_window_keys[0]: {}})
        await self.assert_single_success(center, advance=False)

    async def test_detection_snapshot_survives_pause_resume_and_old_or_invalid_payloads(self) -> None:
        center = self.make_center()
        self.track_current_window(center)
        self.mark_running(center)
        self.detect_success(center)
        center.lifecycle_state = "running"
        self.assertTrue(await center.pause())
        restored = self.make_center()
        with patch.object(restored, "run_forever", new_callable=AsyncMock):
            self.assertTrue(await restored.resume())
            self.assertTrue(restored.nodes["default:1"].need_quit)
            self.assertEqual(restored.nodes["default:1"].need_quit_detected_at, NOW)

        snapshot = center.build_runtime_snapshot("paused")
        node_state = snapshot.nodes["default:1"]
        node_state.pop("need_quit_detected_at")
        center.runtime_store.save(snapshot)
        legacy = self.make_center()
        self.assertTrue(legacy.resume_available)
        self.assertTrue(legacy.nodes["default:1"].need_quit)
        self.assertIsNone(legacy.nodes["default:1"].need_quit_detected_at)

        for invalid in ("not-a-date", 123):
            with self.subTest(invalid=invalid):
                node_state["need_quit_detected_at"] = invalid
                center.runtime_store.save(snapshot)
                self.assertFalse(self.make_center().resume_available)
                self.assertIsNone(center.runtime_store.load(center.runtime_fingerprint()))


class DetectionBurstTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        self.enterContext(patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW)))
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        self.config = replace(
            config,
            cores=(config.cores[0], replace(config.cores[0], id="other")),
            nodes=tuple(
                replace(config.nodes[0], core_id=core, node_id=index)
                for core in ("default", "other") for index in range(1, 7)
            ),
        )
        self.center = TaskCenter(commands=FakeCommands(self.config), config=self.config)

    def emit(
        self, rule: str, indexes: tuple[int, ...], *, core: str = "default",
        result: str = "reboot", when: datetime = NOW,
    ) -> None:
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(when)):
            for index in indexes:
                self.center._record_detection_event(
                    node=self.center.nodes[f"{core}:{index}"],
                    screenshot_name="test", previous_screenshot_name=None,
                    result=result, inspection={"matched_rule_id": rule}, warning_before=None,
                )

    async def test_thresholds_core_and_rule_isolation_and_latest_result(self) -> None:
        self.emit("shared", (4, 3, 2, 1, 4, 3, 2), when=NOW - timedelta(seconds=1))
        self.emit("shared", (1, 2, 3, 1, 2, 3, 1, 2), core="other")
        self.emit("almost", (1, 2, 3, 4, 1, 2, 3))
        self.emit("almost", (4,), result="quit_success")
        self.assertEqual(self.center._build_burst_alerts(), [])
        self.emit("shared", (1,), result="threshold_reboot")
        with patch.object(self.center.metrics, "_read", side_effect=AssertionError("dashboard SQLite read")):
            alerts = self.center.get_dashboard_status(daily={})["burst_alerts"]
        self.assertEqual(alerts, [{
            "core_id": "default", "rule_id": "shared", "result": "threshold_reboot",
            "affected_nodes": 4, "event_count": 8, "window_minutes": 20,
            "latest_at": NOW.isoformat(), "node_keys": [f"default:{index}" for index in range(1, 5)],
        }])

    async def test_alert_order_and_limit(self) -> None:
        baseline = (1, 2, 3, 4) * 2
        self.emit("many_nodes", (*baseline, 5))
        self.emit("many_events", baseline + (1, 2))
        self.emit("newest", baseline)
        older = NOW - timedelta(minutes=1)
        self.emit("z_rule", baseline, when=older)
        self.emit("a_rule", baseline, core="other", when=older)
        self.emit("a_rule", baseline, when=older)
        alerts = self.center._build_burst_alerts()
        self.assertEqual([(alert["core_id"], alert["rule_id"]) for alert in alerts], [
            ("default", "many_nodes"), ("default", "many_events"), ("default", "newest"),
            ("default", "a_rule"), ("default", "z_rule"),
        ])

    async def test_expiration_future_events_and_removed_nodes(self) -> None:
        self.emit("old", (1, 2, 3, 4) * 2, when=NOW - timedelta(minutes=20))
        self.assertEqual([alert["rule_id"] for alert in self.center._build_burst_alerts()], ["old"])
        self.assertEqual(self.center._build_burst_alerts(now=NOW + timedelta(microseconds=1)), [])

        self.emit("needs_all", (1, 2, 3, 4) * 2)
        self.emit("future", (1, 2, 3, 4) * 2, when=NOW + timedelta(seconds=1))
        self.assertEqual([alert["rule_id"] for alert in self.center._build_burst_alerts()], ["needs_all"])
        self.center.node_tombstones["default:4"] = NodeTombstone(key="default:4", requires_quit=True)
        self.assertEqual(self.center._build_burst_alerts(), [])
        del self.center.nodes["default:4"]
        del self.center.node_tombstones["default:4"]
        self.assertEqual(self.center._build_burst_alerts(), [])

    async def test_restart_hydrates_identical_alerts_and_query_keeps_latest_rows(self) -> None:
        self.emit("shared", (1, 2, 3, 4, 1, 2, 3), when=NOW - timedelta(seconds=1))
        self.emit("shared", (4,), result="threshold_reboot")
        self.emit("ignored", (5,), result="quit_success")
        expected = self.center._build_burst_alerts()
        self.assertTrue(expected)
        await asyncio.to_thread(flush_sqlite_background_writes)
        restarted = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        self.assertEqual(restarted._build_burst_alerts(), expected)
        recent = restarted.metrics.list_recent_detection_events(
            since=NOW - timedelta(minutes=20), results=("reboot", "threshold_reboot"), limit=2,
        )
        self.assertEqual([(row["node_key"], row["result"], row["created_at"]) for row in recent], [
            ("default:3", "reboot", (NOW - timedelta(seconds=1)).isoformat()),
            ("default:4", "threshold_reboot", NOW.isoformat()),
        ])
