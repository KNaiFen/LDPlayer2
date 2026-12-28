from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from ldplayer2_core import node as node_module
from ldplayer2_core.config import (
    ActiveTask,
    ActiveTaskStep,
    AppConfig,
    Mode,
    ModeSequenceStep,
    RuntimeWindow,
    SchedulePlan,
    ScheduleWindow,
    SchedulerConfig,
    SchedulerMode,
)
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.remote_commands import RemoteCommandAPI
from ldplayer2_core.runtime_state import TaskCenterRuntimeStore
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import ActiveWindow, NodeTombstone, TaskCenter
from backend import api
from tests.helpers import FakeCommands, auth_headers, fast_node_sleep, frozen_datetime, make_config, today_at_noon


class FailingQuitAllCommands(FakeCommands):
    async def quitall(self, core_id: str | None = None) -> str | None:
        await super().quitall(core_id=core_id)
        raise RuntimeError("quitall failed")


class ConcurrentRunningListCommands(FakeCommands):
    def __init__(self, config: AppConfig, running_list: list[int] | None = None) -> None:
        super().__init__(config)
        self.concurrent_running_list = list(running_list if running_list is not None else [1])
        self.running_list_queries = 0
        self.running_list_barrier = asyncio.Event()

    async def get_running_list(self, core_id: str | None = None) -> list[int]:
        self.running_list_queries += 1
        if self.running_list_queries == 2:
            self.running_list_barrier.set()
        await self.running_list_barrier.wait()
        return list(self.concurrent_running_list)


class RuntimeStoreTests(unittest.TestCase):
    def test_runtime_window_can_be_limited_to_one_date(self) -> None:
        window = RuntimeWindow(
            start_hour=19,
            start_minute=59,
            end_hour=23,
            end_minute=59,
            date="2026-06-01",
        )
        daily_window = RuntimeWindow(
            start_hour=19,
            start_minute=59,
            end_hour=23,
            end_minute=59,
        )

        self.assertTrue(window.contains(datetime(2026, 6, 1, 20, 0)))
        self.assertFalse(window.contains(datetime(2026, 6, 2, 20, 0)))
        self.assertTrue(daily_window.contains(datetime(2026, 6, 2, 20, 0)))

    def test_store_round_trips_node_and_window_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            store = TaskCenterRuntimeStore(config.console.metrics_db)
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
            assert window is not None
            task_center.current_windows = (window,)
            task_center.current_window = window
            task_center.current_window_keys = (window.key,)
            task_center.current_times = 3
            task_center.group_current_times = {"main": 3}
            task_center.window_node_attempts = {window.key: {"default:1": 1}}
            task_center.window_node_next_cycles = {window.key: {"default:1": 2}}
            task_center.window_node_retry_positions = {window.key: {"default:1": 7}}
            task_center.window_node_success_cycles = {window.key: {"default:1": {1}}}
            task_center.window_node_completed = {window.key: {"default:1"}}
            task_center.retry_sequence = 7
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime(2026, 5, 26, 11, 30).timestamp()
            node.death_time = datetime(2026, 5, 26, 12, 30)
            node.last_end_time = datetime(2026, 5, 26, 10, 0)
            node.run_cycle = 1
            node.run_mode_id = "Run"

            store.save(task_center.build_runtime_snapshot("paused"))
            snapshot = store.load(task_center.runtime_fingerprint())

            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertEqual(snapshot.status, "paused")
            self.assertEqual(snapshot.current_times, 3)
            self.assertEqual(snapshot.window_node_next_cycles, {window.key: {"default:1": 2}})
            self.assertEqual(snapshot.window_node_retry_positions, {window.key: {"default:1": 7}})
            self.assertEqual(snapshot.window_node_completed, {window.key: {"default:1"}})
            self.assertEqual(snapshot.retry_sequence, 7)
            self.assertTrue(snapshot.nodes["default:1"]["status"])
            self.assertEqual(snapshot.nodes["default:1"]["run_cycle"], 1)
            self.assertEqual(len(snapshot.window_occurrences), 1)
            occurrence = snapshot.window_occurrences[0]
            self.assertEqual(occurrence.occurrence_date.isoformat(), "2026-05-26")
            self.assertEqual(occurrence.plan_id, "main")
            self.assertEqual(occurrence.mode_id, "Run")
            self.assertEqual(occurrence.window_key, window.key)
            self.assertEqual((occurrence.window_start, occurrence.window_end), ("00:00", "23:59"))

    def test_runtime_snapshot_save_failure_does_not_escape(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)

            with patch.object(task_center.runtime_store, "save", side_effect=RuntimeError("sqlite locked")):
                task_center._save_runtime_snapshot("running")

    def test_corrupt_runtime_snapshot_is_discarded_without_breaking_startup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            first = TaskCenter(commands=FakeCommands(config), config=config)
            first.runtime_store.save(first.build_runtime_snapshot("paused"))
            with closing(sqlite3.connect(config.console.metrics_db)) as conn, conn:
                conn.execute(
                    "UPDATE task_center_runtime_state SET payload = ? WHERE id = 'task_center'",
                    ("{",),
                )

            restored = TaskCenter(commands=FakeCommands(config), config=config)

            self.assertEqual(restored.lifecycle_state, "stopped")
            self.assertFalse(restored.resume_available)
            with closing(sqlite3.connect(config.console.metrics_db)) as conn, conn:
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM task_center_runtime_state WHERE id = 'task_center'"
                ).fetchone()[0]
            self.assertEqual(remaining, 0)

    def test_corrupt_runtime_snapshot_node_date_is_discarded_without_breaking_startup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            first = TaskCenter(commands=FakeCommands(config), config=config)
            first.runtime_store.save(first.build_runtime_snapshot("paused"))
            with closing(sqlite3.connect(config.console.metrics_db)) as conn, conn:
                payload = json.loads(
                    conn.execute(
                        "SELECT payload FROM task_center_runtime_state WHERE id = 'task_center'"
                    ).fetchone()[0]
                )
                payload["nodes"]["default:1"]["death_time"] = "not-a-date"
                conn.execute(
                    "UPDATE task_center_runtime_state SET payload = ? WHERE id = 'task_center'",
                    (json.dumps(payload),),
                )

            restored = TaskCenter(commands=FakeCommands(config), config=config)

            self.assertEqual(restored.lifecycle_state, "stopped")
            self.assertFalse(restored.resume_available)
            with closing(sqlite3.connect(config.console.metrics_db)) as conn, conn:
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM task_center_runtime_state WHERE id = 'task_center'"
                ).fetchone()[0]
            self.assertEqual(remaining, 0)


class TaskCenterResumeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(fast_node_sleep())
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        self.config = make_config(str(Path(self.temp_dir.name) / "metrics.sqlite3"))
        self.commands = FakeCommands(self.config)

    async def test_batch_runtime_windows_can_skip_actor_wait_and_reconcile(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = RuntimeWindow(start_hour=19, start_minute=59, end_hour=23, end_minute=59)
        actor = task_center._actor_for("default:1")

        with (
            patch.object(actor, "ask", AsyncMock()) as ask,
            patch.object(task_center, "reconcile_now", AsyncMock()) as reconcile,
            patch.object(task_center, "request_replan") as request_replan,
        ):
            nodes = await task_center.set_nodes_runtime_windows(
                [("default", 1, [window])],
                wait_for_config=False,
                reconcile=False,
            )

        ask.assert_awaited_once()
        self.assertEqual(ask.await_args.args[0].value, "config_changed")
        self.assertFalse(ask.await_args.kwargs["wait"])
        reconcile.assert_not_awaited()
        request_replan.assert_called_once_with("batch node runtime windows changed")
        self.assertEqual(nodes[0]["runtime_windows"], [{"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": None}])

    def _config_with_active_tasks(self) -> AppConfig:
        scheduler = SchedulerConfig(
            modes={
                "Run": SchedulerMode(
                    id="Run",
                    name="Run",
                    repeat_last_cycle=False,
                    sequence=(
                        ModeSequenceStep(
                            cycle=1,
                            priority="normal",
                            require_success=True,
                            death_minutes=30,
                            active_tasks=(
                                ActiveTask(
                                    id="OpenApp",
                                    name="启动APP并点击",
                                    enabled=True,
                                    start_after_seconds=30,
                                    steps=(
                                        ActiveTaskStep(type="launch_app", package_name="com.example.app"),
                                        ActiveTaskStep(type="wait", seconds=2),
                                        ActiveTaskStep(type="tap", x=5, y=6),
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            },
            plans=self.config.scheduler.plans,
            warnings=(),
        )
        return replace(self.config, scheduler=scheduler)

    async def test_active_tasks_run_when_due_and_do_not_repeat(self) -> None:
        config = self._config_with_active_tasks()
        commands = FakeCommands(config)
        task_center = TaskCenter(commands=commands, config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        node = task_center.nodes["default:1"]
        plan = task_center._resolve_run_plan(node, window.mode, window)
        assert plan is not None

        await task_center._run_node(node, datetime.now() + timedelta(minutes=30), plan=plan)
        node.run_action_epoch_started_at = datetime.now() - timedelta(seconds=31)
        await task_center._run_due_active_tasks()
        await task_center._run_due_active_tasks()

        self.assertEqual(commands.active_calls, [
            ("start_app", "default", 1, {"package_name": "com.example.app", "activity": ""}),
        ])

        node.run_action_epoch_started_at = datetime.now() - timedelta(seconds=33)
        await task_center._run_due_active_tasks()
        await task_center._run_due_active_tasks()

        self.assertEqual(commands.active_calls, [
            ("start_app", "default", 1, {"package_name": "com.example.app", "activity": ""}),
            ("tap", "default", 1, {"x": 5, "y": 6}),
        ])
        self.assertEqual(sorted(node.run_active_task_results), ["OpenApp:0", "OpenApp:2"])

    async def test_active_task_failure_records_event_and_continues_running(self) -> None:
        class FailingStartAppCommands(FakeCommands):
            async def start_app(self, index: int, package_name: str, activity: str | None = None, core_id: str | None = None) -> str | None:
                await super().start_app(index, package_name, activity, core_id)
                raise RuntimeError("app missing")

        config = self._config_with_active_tasks()
        commands = FailingStartAppCommands(config)
        task_center = TaskCenter(commands=commands, config=config)
        events: list[dict[str, object]] = []
        task_center.set_operational_event_recorder(lambda **event: events.append(event))
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        node = task_center.nodes["default:1"]
        plan = task_center._resolve_run_plan(node, window.mode, window)
        assert plan is not None

        await task_center._run_node(node, datetime.now() + timedelta(minutes=30), plan=plan)
        node.run_action_epoch_started_at = datetime.now() - timedelta(seconds=31)
        await task_center._run_due_active_tasks()

        self.assertTrue(node.status)
        self.assertIn("OpenApp:0", node.run_active_task_results)
        self.assertEqual(node.run_active_task_results["OpenApp:0"]["status"], "failed")
        actions = [event["action"] for event in events]
        self.assertIn("scheduler_active_task_failed", actions)

    async def test_reboot_resets_active_task_epoch_and_results(self) -> None:
        config = self._config_with_active_tasks()
        commands = FakeCommands(config)
        task_center = TaskCenter(commands=commands, config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        node = task_center.nodes["default:1"]
        plan = task_center._resolve_run_plan(node, window.mode, window)
        assert plan is not None

        await task_center._run_node(node, datetime.now() + timedelta(minutes=30), plan=plan)
        node.run_active_task_results["OpenApp:0"] = {"status": "success"}
        previous_epoch = node.run_action_epoch_started_at
        await task_center._reboot_node(node, event_source="scheduler", reason="detection_reboot")

        self.assertEqual(node.run_active_task_results, {})
        self.assertIsNotNone(node.run_action_epoch_started_at)
        self.assertNotEqual(node.run_action_epoch_started_at, previous_epoch)

    async def test_reboot_clears_inspection_state_and_temp_without_creating_archives(self) -> None:
        root = Path(self.temp_dir.name)
        source = root / "temp"
        output = root / "output"
        source.mkdir()
        output.mkdir()
        config = replace(self.config, paths=replace(self.config.paths, temp_folder=str(source), output_folder=str(output)))
        remote_requests = AsyncMock(return_value={"output": "ok"})
        remote = RemoteCommandAPI(SimpleNamespace(config=config, request=remote_requests))
        local = FakeCommands(config)
        local.paths = config.paths
        original_death = datetime.now() + timedelta(minutes=20)
        for commands in (remote, local):
            with self.subTest(commands=type(commands).__name__):
                node = EmulatorNode(
                    core_id="default", index=1, status=True, need_reboot=True,
                    screenshot_before="1_10", screenshot_now="1_20", screenshot_warn=2,
                    death_time=original_death, run_active_task_results={"task:0": {"status": "success"}},
                )
                if commands is local:
                    (source / "1_10.png").write_bytes(b"before")
                    (source / "1_20.png").write_bytes(b"after")
                await node.reboot(commands, runtime=config.runtime)
                self.assertTrue(node.status)
                self.assertFalse(node.need_reboot)
                self.assertIsNone(node.screenshot_before)
                self.assertIsNone(node.screenshot_now)
                self.assertIsNone(node.screenshot_warn)
                self.assertEqual(node.last_screen_time, node.run_action_epoch_started_at)
                self.assertEqual(node.run_active_task_results, {})
                self.assertEqual(node.death_time, original_death + timedelta(minutes=10))
                self.assertFalse(list(output.iterdir()))

        self.assertEqual([call.args[1] for call in remote_requests.await_args_list], ["reboot", "delete_number_temp_files"])
        self.assertIn(("delete_number_temp_files", "default", 1), local.calls)

    async def test_pause_persists_without_quitting_running_nodes(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        snapshot_time = today_at_noon()
        window = task_center.get_active_window(snapshot_time)
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.lifecycle_state = "running"
        node = task_center.nodes["default:1"]
        await task_center._run_node(node, datetime.now() + timedelta(minutes=30))

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            await task_center.pause()
            resumed = TaskCenter(commands=FakeCommands(self.config), config=self.config)

        self.assertIn(("default", 1), self.commands.running)
        self.assertFalse(any(action == "quitall" for action, *_ in self.commands.calls))
        self.assertEqual(resumed.lifecycle_state, "paused")
        self.assertTrue(resumed.nodes["default:1"].status)

    async def test_cross_day_restore_keeps_resume_intent_but_drops_stale_window_state(self) -> None:
        day_one = datetime(2026, 7, 20, 12, 0)
        day_two = day_one + timedelta(days=1)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(day_one)):
            first = TaskCenter(commands=self.commands, config=self.config)
            window = first.get_active_window()
            assert window is not None
            first.current_windows = (window,)
            first.current_window = window
            first.current_window_keys = (window.key,)
            first.window_node_attempts = {window.key: {"default:1": 1}}
            first.window_node_next_cycles = {window.key: {"default:1": 2}}
            node = first.nodes["default:1"]
            node.status = True
            node.start_times = (day_one - timedelta(minutes=5)).timestamp()
            node.death_time = day_one + timedelta(minutes=25)
            node.run_plan_id = "main"
            node.run_plan_name = "Main"
            node.run_mode_id = "Run"
            node.run_cycle = 1
            node.run_priority = "normal"
            node.run_require_success = True
            node.run_death_minutes = 30
            node.run_source = "scheduler"
            first.runtime_store.save(first.build_runtime_snapshot("paused"))

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(day_two)):
            restored = TaskCenter(commands=FakeCommands(self.config), config=self.config)

        self.assertEqual(restored.lifecycle_state, "paused")
        self.assertTrue(restored.resume_available)
        self.assertEqual(restored.restored_snapshot_status, "paused")
        self.assertEqual(restored.current_window_keys, ())
        self.assertEqual(restored.window_node_attempts, {})
        self.assertEqual(restored.window_node_next_cycles, {})
        self.assertTrue(restored.nodes["default:1"].status)
        self.assertIsNone(restored.nodes["default:1"].run_cycle)
        self.assertEqual(restored._pending_window_exit_stops, {"default:1"})

    async def test_same_process_resume_discards_stale_progress_and_preserves_tombstone(self) -> None:
        paused_at = datetime(2026, 7, 20, 12)
        for elapsed, mode_id in ((timedelta(days=1), "Run"), (timedelta(minutes=5), "InvalidMode")):
            with self.subTest(elapsed=elapsed, mode_id=mode_id):
                config = replace(self.config, console=replace(
                    self.config.console, metrics_db=str(Path(self.temp_dir.name) / f"{elapsed.days}.sqlite3")
                ))
                commands = FakeCommands(config)
                with patch("ldplayer2_core.task_center.datetime", frozen_datetime(paused_at)):
                    center = TaskCenter(commands=commands, config=config)
                    window = center.get_active_window()
                    assert window is not None
                    center.current_windows = (window,)
                    center.current_window = window
                    center.current_window_keys = (window.key,)
                    center.lifecycle_state = "running"
                    center.window_node_attempts[window.key] = {"default:1": 2}
                    center.window_node_next_cycles[window.key] = {"default:1": 2}
                    node = center.nodes["default:1"]
                    node.update_state(status=True, run_source="scheduler", run_plan_id="main", run_mode_id=mode_id,
                                      run_cycle=2, death_time=paused_at + timedelta(minutes=30))
                    commands.running.add(("default", 1))
                    tombstone = NodeTombstone("default:2", requires_quit=True)
                    center.node_tombstones[tombstone.key] = tombstone
                    self.assertTrue(await center.pause())

                resumed_at = paused_at + elapsed
                with (
                    patch("ldplayer2_core.task_center.datetime", frozen_datetime(resumed_at)),
                    patch.object(center, "run_forever", new=AsyncMock()) as worker,
                ):
                    self.assertTrue(await center.resume())
                    await center.worker_task
                    worker.assert_awaited_once_with(reset_on_window_entry=False, generation=center._lifecycle_generation)
                    self.assertTrue(node.status)
                    self.assertEqual(node.death_time, paused_at + timedelta(minutes=30))
                    self.assertIsNone(node.run_plan_id)
                    self.assertEqual(center._pending_window_exit_stops, {node.key})
                    self.assertEqual(center.window_node_attempts, {window.key: {}})
                    self.assertEqual(center.window_node_next_cycles, {window.key: {}})
                    self.assertIs(center.node_tombstones[tombstone.key], tombstone)
                    self.assertTrue(tombstone.requires_quit)
                    active_windows = center.get_active_windows()
                    self.assertIsNone(center._select_next_launch_candidate(active_windows))
                    await center.reconcile_emulator_status_once(refresh_windows=True, policy_only=True)
                    self.assertFalse(node.status)
                    candidate = center._select_next_launch_candidate(active_windows)
                    assert candidate is not None
                    self.assertEqual(candidate.plan.cycle, 1)
                    self.assertEqual(candidate.active_window.occurrence_date, resumed_at.date())

    async def test_same_process_resume_keeps_same_window_death_time_and_elapsed_cooldown(self) -> None:
        center = TaskCenter(commands=self.commands, config=self.config)
        paused_at = datetime(2026, 7, 20, 12)
        death_time = paused_at + timedelta(minutes=45)
        last_end_time = paused_at - timedelta(minutes=85)
        window = center.get_active_window(paused_at)
        assert window is not None
        center.current_windows = (window,)
        center.current_window = window
        center.current_window_keys = (window.key,)
        center.lifecycle_state = "running"
        running = center.nodes["default:1"]
        cooling = center.nodes["default:2"]
        running.update_state(status=True, run_source="scheduler", run_plan_id="main", run_mode_id="Run",
                             run_cycle=1, death_time=death_time)
        cooling.last_end_time = last_end_time
        center.window_node_attempts[window.key] = {"default:1": 1}
        center.window_node_next_cycles[window.key] = {"default:1": 1}
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(paused_at)):
            self.assertEqual(center.rebuild_launch_queue((window,)), [])
            self.assertTrue(await center.pause())

        with (
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(paused_at + timedelta(minutes=10))),
            patch.object(center, "run_forever", new=AsyncMock()),
        ):
            self.assertTrue(await center.resume())
            await center.worker_task
            self.assertEqual(center.rebuild_launch_queue((window,)), ["default:2"])

        self.assertTrue(running.status)
        self.assertEqual(running.death_time, death_time)
        self.assertEqual(cooling.last_end_time, last_end_time)
        self.assertEqual(center.window_node_next_cycles[window.key], {"default:1": 1})

    async def test_launch_rechecks_window_after_command_sleep_and_quick_preparation(self) -> None:
        inside = datetime(2026, 7, 20, 23, 58)
        outside = inside + timedelta(minutes=1)
        for boundary in ("command", "sleep", "quick"):
            with self.subTest(boundary=boundary):
                mode = self.config.scheduler.modes["Run"]
                scheduler = replace(self.config.scheduler, modes={
                    "Run": replace(mode, sequence=(replace(mode.sequence[0], priority="quick"),))
                }) if boundary == "quick" else self.config.scheduler
                config = replace(
                    self.config, scheduler=scheduler,
                    runtime=replace(self.config.runtime, max_running_nodes=2),
                    console=replace(self.config.console, metrics_db=str(Path(self.temp_dir.name) / f"{boundary}.sqlite3")),
                )
                commands = FakeCommands(config)
                center = TaskCenter(commands=commands, config=config)
                self.addAsyncCleanup(center.stop)
                window = center.get_active_window(inside)
                assert window is not None
                now = inside

                class MovingDateTime(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return cls.fromtimestamp(now.timestamp(), tz)

                async def cross_boundary(*_args, **_kwargs):
                    nonlocal now
                    now = outside
                    return False

                original_launch = commands.launch

                async def launch_then_cross(*args, **kwargs):
                    await original_launch(*args, **kwargs)
                    await cross_boundary()

                target, attribute, operation = {
                    "command": (commands, "launch", launch_then_cross),
                    "sleep": (center, "_sleep", cross_boundary),
                    "quick": (node_module, "_node_sleep", cross_boundary),
                }[boundary]
                with (
                    patch("ldplayer2_core.task_center.datetime", MovingDateTime),
                    patch.object(target, attribute, side_effect=operation),
                ):
                    self.assertTrue(await center.launch((window,)))

                expected = [] if boundary == "quick" else [("launch", "default", 1)]
                self.assertEqual([call for call in commands.calls if call[0] == "launch"], expected)
                self.assertEqual(center.current_times, 1 if boundary == "sleep" else 0)
                self.assertEqual(center._pending_window_exit_stops, {"default:1"} if boundary == "command" else set())
                self.assertFalse(center.nodes["default:2"].status)

    async def test_policy_stop_keeps_short_cycle_retryable_and_real_timeout_advances_it(self) -> None:
        now = today_at_noon()
        mode = replace(self.config.scheduler.modes["Run"], sequence=(
            ModeSequenceStep(cycle=1, priority="normal", require_success=False, death_minutes=11),
            ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=30),
        ))
        config = replace(self.config, nodes=self.config.nodes[:1], scheduler=replace(self.config.scheduler, modes={"Run": mode}))
        commands = FakeCommands(config)
        center = TaskCenter(commands=commands, config=config)
        self.addAsyncCleanup(center.stop)
        events: list[dict[str, object]] = []
        center.set_operational_event_recorder(lambda **event: events.append(event))
        window = center.get_active_window(now)
        assert window is not None
        node = center.nodes["default:1"]
        # No scheduler worker or cached window is needed to enforce the new limit.
        excluded = RuntimeWindow(0, 0, 0, 1, date=(now.date() - timedelta(days=1)).isoformat())
        with (
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)),
        ):
            await center.launch((window,))
            self.assertTrue(node.status)
            self.assertEqual(node.run_cycle, 1)
            node.start_times = (datetime.now() - timedelta(seconds=125)).timestamp()
            await center.set_node_runtime_windows(1, [excluded])
            self.assertFalse(node.status)
            daily = center.metrics.get_daily()["default:1"]
            self.assertEqual(daily.quit_count, 1)
            self.assertGreaterEqual(daily.run_seconds, 120)
            self.assertEqual(daily.timeout_count, 0)
            cycle = dict(
                node_key=node.key, plan_id="main", mode_id="Run", cycle=1, require_success=False,
                window_start_dt=now.replace(hour=0), window_end_dt=now.replace(hour=23, minute=59),
            )
            self.assertFalse(center.metrics.has_completed_runtime_cycle(**cycle))
            self.assertEqual(sum(event.get("action") == "scheduler_policy_stop" for event in events), 1)
            self.assertFalse(any(event.get("action") == "scheduler_timeout_stop" for event in events))

            center.current_window = window
            center.current_windows = (window,)
            center.current_window_keys = (window.key,)
            await center.set_node_runtime_windows(1, None)
            await center.launch((window,))
            self.assertTrue(node.status)
            self.assertEqual(node.run_cycle, 1)
            node.death_time = now - timedelta(seconds=1)
            await center.reconcile_now("short cycle reached its deadline")
            self.assertFalse(node.status)
            self.assertTrue(center.metrics.has_completed_runtime_cycle(**cycle))
            self.assertEqual(center.window_node_next_cycles[window.key][node.key], 2)
            await center.launch((window,))
            self.assertEqual(node.run_cycle, 2)

    async def test_manual_quit_mode_does_not_complete_short_cycle_without_deadline(self) -> None:
        now = today_at_noon()
        mode = replace(self.config.scheduler.modes["Run"], sequence=(
            ModeSequenceStep(cycle=1, priority="normal", require_success=False, death_minutes=11),
        ))
        config = replace(self.config, scheduler=replace(self.config.scheduler, modes={"Run": mode}))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        self.addAsyncCleanup(center.stop)
        with (
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)),
        ):
            window = center.get_active_window()
            assert window is not None
            await center.launch((window,))
            await center.quit_node(1, mode=Mode.Quit)

        self.assertFalse(center.metrics.has_completed_runtime_cycle(
            node_key="default:1", plan_id="main", mode_id="Run", cycle=1, require_success=False,
            window_start_dt=now.replace(hour=0), window_end_dt=now.replace(hour=23, minute=59),
        ))
        self.assertEqual(center.metrics.get_daily()["default:1"].quit_count, 1)

    async def test_live_queue_never_queries_telemetry_or_repairs_cursors(self) -> None:
        now = today_at_noon()
        center = TaskCenter(commands=self.commands, config=self.config)
        window = center.get_active_window(now)
        assert window is not None
        center.current_windows = (window,)
        center.current_window = window
        center.current_window_keys = (window.key,)
        center.window_node_attempts[window.key] = {"default:1": 1, "default:2": 1}
        center.window_node_next_cycles[window.key] = {"default:1": 1, "default:2": 2}
        center.window_node_retry_positions[window.key] = {"default:1": 7}
        center.window_node_completed[window.key] = {"default:2"}
        center.retry_sequence = 7
        with patch.object(center.metrics, "has_completed_runtime_cycle", wraps=center.metrics.has_completed_runtime_cycle) as query:
            self.assertEqual(center.rebuild_launch_queue((window,)), ["default:1"])
            query.assert_not_called()
            self.assertEqual(center.retry_sequence, 7)

            # A missing cursor is repaired only when a snapshot is restored.
            center.window_node_next_cycles[window.key].pop("default:1")
            center.rebuild_launch_queue((window,))
            query.assert_not_called()
            self.assertNotIn("default:1", center.window_node_next_cycles[window.key])
            self.assertEqual(center.window_node_retry_positions[window.key]["default:1"], 7)
            self.assertEqual(center.retry_sequence, 7)

    async def test_runtime_fingerprint_is_cached_and_invalidated_by_window_update(self) -> None:
        center = TaskCenter(commands=self.commands, config=self.config)
        self.addAsyncCleanup(center.stop)
        with patch("ldplayer2_core.task_center.hashlib.sha256", wraps=hashlib.sha256) as sha256:
            before = center.runtime_fingerprint()
            self.assertEqual(center.build_runtime_snapshot().fingerprint, before)
            sha256.assert_not_called()

            await center.set_node_runtime_windows(1, [RuntimeWindow(12, 0, 13, 0)], reconcile=False)
            after = center.build_runtime_snapshot().fingerprint
            self.assertNotEqual(after, before)
            self.assertEqual(center.runtime_fingerprint(), after)
            sha256.assert_called_once()
    async def test_restore_from_window_a_to_b_marks_stale_node_pending_and_drops_progress(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_A": SchedulerMode(
                    id="Run_A",
                    sequence=(ModeSequenceStep(cycle=1, priority="normal", require_success=True, death_minutes=30),),
                ),
                "Run_B": SchedulerMode(
                    id="Run_B",
                    sequence=(ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),),
                ),
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(
                        ScheduleWindow(start="09:00", end="10:00", mode="Run_A"),
                        ScheduleWindow(start="10:00", end="11:00", mode="Run_B"),
                    ),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        window_a_time = datetime(2026, 7, 20, 9, 30)
        window_b_time = datetime(2026, 7, 20, 10, 30)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(window_a_time)):
            first = TaskCenter(commands=FakeCommands(config), config=config)
            window_a = first.get_active_window(window_a_time)
            assert window_a is not None
            first.current_windows = (window_a,)
            first.current_window = window_a
            first.current_window_keys = (window_a.key,)
            first.window_node_attempts = {window_a.key: {"default:1": 1}}
            first.window_node_next_cycles = {window_a.key: {"default:1": 1}}
            node = first.nodes["default:1"]
            node.status = True
            node.start_times = (window_a_time - timedelta(minutes=5)).timestamp()
            node.death_time = window_a_time + timedelta(minutes=25)
            node.run_plan_id = "main"
            node.run_plan_name = "Main"
            node.run_mode_id = "Run_A"
            node.run_cycle = 1
            node.run_priority = "normal"
            node.run_require_success = True
            node.run_death_minutes = 30
            node.run_source = "scheduler"
            first.runtime_store.save(first.build_runtime_snapshot("paused"))

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(window_b_time)):
            restored = TaskCenter(commands=FakeCommands(config), config=config)

        self.assertEqual(restored.lifecycle_state, "paused")
        self.assertTrue(restored.resume_available)
        self.assertEqual(restored.current_window_keys, ())
        self.assertEqual(restored.window_node_attempts, {})
        self.assertTrue(restored.nodes["default:1"].status)
        self.assertEqual(restored._pending_window_exit_stops, {"default:1"})
        self.assertIsNone(restored.nodes["default:1"].run_window_key)

    async def test_snapshot_preserves_pause_when_scheduling_runtime_changes(self) -> None:
        first = TaskCenter(commands=self.commands, config=self.config)
        first.runtime_store.save(first.build_runtime_snapshot("paused"))
        changed_config = replace(
            self.config,
            runtime=replace(
                self.config.runtime,
                max_running_nodes=self.config.runtime.max_running_nodes + 1,
            ),
        )

        restored = TaskCenter(commands=FakeCommands(changed_config), config=changed_config)

        self.assertEqual(restored.lifecycle_state, "paused")
        self.assertTrue(restored.resume_available)
        self.assertEqual(restored.window_node_attempts, {})

    async def test_snapshot_preserves_pause_when_node_runtime_windows_change(self) -> None:
        first = TaskCenter(commands=self.commands, config=self.config)
        first.runtime_store.save(first.build_runtime_snapshot("paused"))
        changed_node = replace(
            self.config.nodes[0],
            runtime_windows=(RuntimeWindow(8, 0, 12, 0, date="2026-07-26"),),
        )
        changed_config = replace(
            self.config,
            nodes=(changed_node, *self.config.nodes[1:]),
        )

        restored = TaskCenter(commands=FakeCommands(changed_config), config=changed_config)

        self.assertEqual(restored.lifecycle_state, "paused")
        self.assertTrue(restored.resume_available)
        self.assertEqual(restored.window_node_attempts, {})

    async def test_pause_surfaces_required_snapshot_save_failure(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        task_center.lifecycle_state = "running"

        with (
            patch.object(task_center.runtime_store, "save", side_effect=RuntimeError("save failed")),
            self.assertRaisesRegex(RuntimeError, "save failed"),
        ):
            await task_center.pause()

        self.assertEqual(task_center.lifecycle_state, "paused")
        self.assertFalse(task_center.resume_available)
        self.assertIsNone(task_center.worker_task)

    async def test_backend_restart_surfaces_required_snapshot_save_failure(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        task_center.lifecycle_state = "running"

        with (
            patch.object(task_center.runtime_store, "save", side_effect=RuntimeError("save failed")),
            self.assertRaisesRegex(RuntimeError, "save failed"),
        ):
            await task_center.prepare_for_backend_restart()

        self.assertEqual(task_center.lifecycle_state, "paused")
        self.assertFalse(task_center.resume_available)
        self.assertIsNone(task_center.restored_snapshot_status)
        self.assertIsNone(task_center.worker_task)

    async def test_stop_preserves_unconfirmed_running_status_when_hard_stop_command_fails(self) -> None:
        commands = FailingQuitAllCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        events: list[dict[str, object]] = []
        task_center.set_operational_event_recorder(lambda **event: events.append(event))
        task_center.lifecycle_state = "running"
        node = task_center.nodes["default:1"]
        node.status = True
        commands.running.add(("default", 1))
        task_center.runtime_store.save(task_center.build_runtime_snapshot("running"))

        await task_center.stop()

        self.assertEqual(task_center.lifecycle_state, "stopped")
        self.assertFalse(task_center.resume_available)
        self.assertTrue(node.status)
        self.assertFalse(task_center.nodes["default:2"].status)
        self.assertIsNone(task_center.runtime_store.load(task_center.runtime_fingerprint()))
        self.assertIn(("quitall", "default", None), commands.calls)
        self.assertIn(("adb_restart", "default", None), commands.calls)
        self.assertTrue(
            any(event.get("action") == "task_center_hard_stop_command_failed" for event in events),
            events,
        )

    async def test_stop_surfaces_clear_failure_after_settling_runtime_state(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        task_center.lifecycle_state = "running"
        task_center.resume_available = True
        task_center.nodes["default:1"].status = True

        with (
            patch.object(task_center.runtime_store, "clear", side_effect=RuntimeError("clear failed")),
            self.assertRaisesRegex(RuntimeError, "clear failed"),
        ):
            await task_center.stop()

        self.assertEqual(task_center.lifecycle_state, "stopped")
        self.assertFalse(task_center.resume_available)
        self.assertTrue(all(not node.status for node in task_center.nodes.values()))
        self.assertIsNone(task_center.worker_task)
        self.assertIsNone(task_center.reconciler_task)

    async def test_blind_state_v3_round_trip_and_legacy_clock(self):
        center = TaskCenter(commands=self.commands, config=self.config)
        node = center.nodes["default:1"]
        now = today_at_noon()
        window = center.get_active_window(now)
        center.current_window = window
        center.current_windows = (window,)
        center.current_window_keys = (window.key,)
        center.window_node_attempts = {window.key: {node.key: 1}}
        node.status = True
        node.start_times = (now - timedelta(minutes=20)).timestamp()
        node.death_time = now + timedelta(minutes=30)
        node.last_valid_inspection_at = node.last_screen_time = now - timedelta(minutes=12)
        node.last_inspection_attempt_at = now
        node.blind_empty_since = now - timedelta(minutes=6)
        node.inspection_failures, node.blind_empty_streak, node.blind_recovery_attempted = 3, 5, True
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            snapshot = center.build_runtime_snapshot("running")
            center.runtime_store.save(snapshot)
            resumed = TaskCenter(commands=FakeCommands(self.config), config=self.config)
            restored = resumed.nodes[node.key]
            fields = ("last_inspection_attempt_at", "last_valid_inspection_at", "blind_empty_since",
                      "inspection_failures", "blind_empty_streak", "blind_recovery_attempted")
            for field in fields:
                self.assertEqual(getattr(restored, field), getattr(node, field))
                snapshot.nodes[node.key].pop(field)
            center.runtime_store.save(snapshot)
            old = TaskCenter(commands=FakeCommands(self.config), config=self.config)
            legacy = old.nodes[node.key]
            self.assertEqual((legacy.inspection_failures, legacy.blind_recovery_attempted), (0, False))
            self.assertEqual(old._screenshot_due_at(legacy),
                             node.last_screen_time + timedelta(seconds=old.runtime.screenshot_interval_seconds))

    async def test_restored_running_node_infers_current_plan_from_attempt_snapshot(self) -> None:
        first = TaskCenter(commands=self.commands, config=self.config)
        snapshot_time = today_at_noon()
        window = first.get_active_window(snapshot_time)
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        first.window_node_attempts = {window.key: {"default:1": 1}}
        node = first.nodes["default:1"]
        node.status = True
        node.start_times = snapshot_time.timestamp()
        node.death_time = snapshot_time + timedelta(minutes=30)

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            first.runtime_store.save(first.build_runtime_snapshot("running"))
            resumed = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        restored = resumed.list_nodes()[0]

        self.assertEqual(restored["state"], "running")
        self.assertEqual(restored["current_plan"]["plan_id"], "main")
        self.assertEqual(restored["current_plan"]["mode_id"], "Run")
        self.assertEqual(restored["current_plan"]["cycle"], 1)
        self.assertEqual(restored["current_plan"]["priority"], "normal")
        self.assertEqual(resumed.nodes["default:1"].run_plan_id, "main")
        self.assertEqual(resumed.nodes["default:1"].run_cycle, 1)

    async def test_unexpected_stopped_relaunch_preserves_running_cycle_death_minutes(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        commands = FakeCommands(config)
        task_center = TaskCenter(commands=commands, config=config)
        now = today_at_noon()
        window = task_center.get_active_window(now)
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 2}}
        task_center.current_times = 1
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (now - timedelta(seconds=600)).timestamp()
        node.death_time = now + timedelta(minutes=100)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run_PIG"
        node.run_cycle = 2
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 110
        node.current_reboot_count = 2
        last_reboot_time = now - timedelta(minutes=10)
        node.last_reboot_time = last_reboot_time

        self.addAsyncCleanup(task_center.actors[node.key].stop)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            await task_center.status_check((window,))

        self.assertEqual([call for call in commands.calls if call[0] == "launch"], [("launch", "default", 1)])
        remaining_minutes = (node.death_time - now).total_seconds() / 60
        self.assertEqual(node.run_cycle, 2)
        self.assertEqual(node.run_death_minutes, 110)
        self.assertEqual(remaining_minutes, 100)
        self.assertEqual(node.current_reboot_count, 3)
        self.assertEqual(node.last_reboot_time, last_reboot_time)
        snapshot = task_center.runtime_store.load(task_center.runtime_fingerprint())
        assert snapshot is not None
        self.assertEqual(snapshot.nodes[node.key]["current_reboot_count"], 3)
        self.assertEqual(task_center.metrics.get_node_daily(node.key).reboot_count, 0)
        events = task_center.metrics.list_recent_stability_events(since=datetime.now() - timedelta(hours=1))
        self.assertEqual(
            [(event["node_key"], event["event_type"], event["current_reboot_count"]) for event in events],
            [(node.key, "relaunch", 3)],
        )

    async def test_repeated_relaunch_keeps_deadline_and_does_not_launch_at_expiry(self) -> None:
        center = TaskCenter(commands=self.commands, config=self.config)
        start = now = today_at_noon()
        deadline = start + timedelta(minutes=10)
        window = center.get_active_window(now)
        assert window is not None
        center.current_windows = (window,)
        node = center.nodes["default:1"]
        self.addAsyncCleanup(center.actors[node.key].stop)
        plan = center._resolve_run_plan(node, window.mode, window, now=start)
        assert plan is not None

        class MovingDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(now.timestamp(), tz)

        async def finish_preparing_after_deadline(*args, **kwargs):
            nonlocal now
            now = deadline

        with (
            patch("ldplayer2_core.task_center.datetime", MovingDateTime),
            patch("ldplayer2_core.node.datetime", MovingDateTime),
            patch("ldplayer2_core.actor.datetime", MovingDateTime),
        ):
            await center._run_node(node, deadline, plan=plan, active_window=window)
            for minutes in (3, 6):
                now = start + timedelta(minutes=minutes)
                self.commands.running.clear()
                await center.reconcile_emulator_status_once()
                self.assertEqual(node.death_time, deadline)
                self.assertEqual(sum(call[0] == "launch" for call in self.commands.calls), 1 + minutes // 3)

            now = start + timedelta(minutes=9)
            self.commands.running.clear()
            with patch.object(node_module, "_node_sleep", side_effect=finish_preparing_after_deadline) as prepare:
                await center.reconcile_emulator_status_once()
            prepare.assert_awaited_once_with(2)
            self.assertTrue(node.status)
            self.assertEqual(node.death_time, deadline)
            self.commands.calls.clear()
            self.assertFalse(await center._relaunch_unexpected_stopped_node(node, window, window.mode))
            self.assertEqual(self.commands.calls, [])
            await center.status_check((window,))

        self.assertFalse(node.status)
        self.assertEqual(self.commands.calls, [("quit", "default", 1), ("delete_number_temp_files", "default", 1)])
        self.assertEqual(center.metrics.get_node_daily(node.key).timeout_count, 1)
        rows = center.metrics.list_recent_stability_events(since=start)
        self.assertEqual([row["event_type"] for row in rows], ["relaunch", "relaunch", "timeout"])

    async def test_mode_reset_runs_keep_old_success_contract_without_advancing_new_sequence(self) -> None:
        original = self._config_with_active_tasks()
        mode = original.scheduler.modes["Run"]
        old_step = mode.sequence[0]
        now = today_at_noon()
        deadline = now + timedelta(minutes=10)
        for require_success in (False, True):
            with self.subTest(require_success=require_success):
                old_mode = replace(mode, sequence=(replace(old_step, require_success=require_success),))
                old_scheduler = replace(original.scheduler, modes={"Run": old_mode})
                metrics_db = str(Path(self.temp_dir.name) / f"mode-reset-{require_success}.sqlite3")
                config = replace(original, scheduler=old_scheduler, console=replace(original.console, metrics_db=metrics_db))
                commands = FakeCommands(config)
                center = TaskCenter(commands=commands, config=config)
                window = center.get_active_window(now)
                assert window is not None
                center.current_windows = (window,)
                center.current_window = window
                center.current_window_keys = (window.key,)
                node = center.nodes["default:1"]
                self.addAsyncCleanup(center.actors[node.key].stop)
                plan = center._resolve_run_plan(node, window.mode, window, now=now)
                assert plan is not None
                await center._run_node(node, deadline, plan=plan, active_window=window)
                active_tasks = list(node.run_active_tasks)
                self.assertTrue(active_tasks)

                new_step = replace(old_step, require_success=not require_success, active_tasks=())
                new_scheduler = replace(old_scheduler, modes={"Run": replace(mode, sequence=(new_step,))})
                await center.update_scheduler_config(new_scheduler, reconcile=False)
                await center.actors[node.key].queue.join()
                self.assertEqual(node.run_source, "config_reset")
                self.assertEqual((node.run_plan_id, node.run_mode_id, node.run_cycle), (None, None, None))
                if require_success:
                    self.assertEqual(node.current_reboot_count, 0)
                    center._apply_detection_result(node, {"type": "quit_success"})
                    with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                        await center.status_check(center.current_windows)
                    expected_events = ["clean_success"]
                else:
                    node.start_times = (now - timedelta(minutes=3)).timestamp()
                    commands.running.clear()
                    with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                        await center.reconcile_emulator_status_once()
                    self.assertEqual(commands.calls.count(("launch", "default", 1)), 2)
                    self.assertTrue(node.status)
                    self.assertEqual(node.run_source, "config_reset")
                    self.assertIs(node.run_require_success, False)
                    self.assertEqual(node.run_active_tasks, active_tasks)
                    self.assertEqual(node.death_time, deadline)
                    self.assertEqual((node.run_plan_id, node.run_mode_id, node.run_cycle), (None, None, None))
                    with patch("ldplayer2_core.task_center.datetime", frozen_datetime(deadline)):
                        await center.reconcile_emulator_status_once()
                    expected_events = ["relaunch"]

                self.assertFalse(node.status)
                self.assertEqual(center.metrics.get_node_daily(node.key).timeout_count, 0)
                rows = center.metrics.list_recent_stability_events(since=now.replace(hour=0))
                self.assertEqual([row["event_type"] for row in rows], expected_events)
                self.assertEqual(center.window_node_attempts[window.key], {})
                self.assertEqual(center.window_node_next_cycles[window.key], {})
                self.assertEqual(center.window_node_success_cycles[window.key], {})
                self.assertEqual(center.window_node_completed[window.key], set())

    async def test_repeat_last_cycle_progress_counts_nodes_that_completed_last_cycle_once(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        task_center = TaskCenter(commands=FakeCommands(config), config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 5, "default:2": 2}}
        task_center.window_node_success_cycles = {window.key: {"default:1": {3}, "default:2": {2}}}
        task_center.window_node_completed = {window.key: set()}

        progress = task_center._build_window_progress()[0]

        self.assertEqual(progress["total"], 2)
        self.assertEqual(progress["completed"], 1)
        self.assertEqual(progress["remaining"], 1)
        self.assertEqual(task_center.window_node_completed[window.key], set())

    async def test_window_progress_defaults_to_first_incomplete_cycle(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        task_center = TaskCenter(commands=FakeCommands(config), config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_next_cycles = {window.key: {"default:1": 2, "default:2": 3}}
        task_center.window_node_attempts = {window.key: {"default:1": 1, "default:2": 2}}
        task_center.window_node_completed = {window.key: set()}
        task_center.nodes["default:1"].status = True
        task_center.nodes["default:1"].start_times = datetime.now().timestamp()
        task_center.nodes["default:1"].run_cycle = 2
        task_center.launch_queue = []

        progress = task_center._build_window_progress()[0]

        self.assertEqual(progress["selected_cycle"], 2)
        self.assertEqual([item["cycle"] for item in progress["cycle_progress"]], [1, 2, 3])
        self.assertEqual(progress["cycle_progress"][0]["completed"], 2)
        self.assertEqual(progress["cycle_progress"][1]["completed"], 1)
        self.assertEqual(progress["cycle_progress"][2]["completed"], 0)
        self.assertEqual(progress["cycle_progress"][0]["active"], 0)
        self.assertEqual(progress["cycle_progress"][1]["active"], 1)
        self.assertEqual(progress["cycle_progress"][1]["running"], 1)
        self.assertEqual(progress["cycle_progress"][2]["active"], 1)

    async def test_window_progress_includes_pending_nodes_for_selected_cycle(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        task_center = TaskCenter(commands=FakeCommands(config), config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_next_cycles = {window.key: {"default:1": 2, "default:2": 3}}
        task_center.window_node_attempts = {window.key: {"default:1": 1, "default:2": 2}}
        task_center.window_node_completed = {window.key: set()}

        progress = task_center._build_window_progress()[0]
        cycle_two = next(item for item in progress["cycle_progress"] if item["cycle"] == 2)
        cycle_three = next(item for item in progress["cycle_progress"] if item["cycle"] == 3)

        self.assertEqual(
            cycle_two["pending_nodes"],
            [{"node_key": "default:1", "node_id": 1, "name": "1"}],
        )
        self.assertEqual(
            cycle_three["pending_nodes"],
            [
                {"node_key": "default:1", "node_id": 1, "name": "1"},
                {"node_key": "default:2", "node_id": 2, "name": "2"},
            ],
        )

    async def test_running_list_failure_does_not_relaunch_or_mark_missing_nodes(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running_list_result = False
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.death_time = datetime.now() + timedelta(minutes=30)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))
        await task_center.reconcile_emulator_status_once()

        self.assertTrue(node.status)
        self.assertNotIn(("launch", "default", 1), self.commands.calls)
        self.assertNotIn(("reboot", "default", 1), self.commands.calls)
        self.assertEqual(task_center.metrics.get_runtime_metrics(range_name="day")["groups"], [])

    async def test_concurrent_status_owners_issue_one_unexpected_running_quit(self) -> None:
        commands = ConcurrentRunningListCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        events: list[dict[str, object]] = []
        task_center.set_operational_event_recorder(lambda **event: events.append(event))
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)

        await asyncio.wait_for(
            asyncio.gather(
                task_center.status_check((window,)),
                task_center.reconcile_emulator_status_once(),
            ),
            timeout=1,
        )
        await task_center.reconcile_emulator_status_once()
        quit_calls = [call for call in commands.calls if call == ("quit", "default", 1)]
        self.assertEqual(quit_calls, [("quit", "default", 1)])
        self.assertEqual(
            sum(event.get("action") == "scheduler_unexpected_running_quit" for event in events),
            1,
        )

    async def test_concurrent_status_owners_record_one_timeout(self) -> None:
        commands = ConcurrentRunningListCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        events: list[dict[str, object]] = []
        task_center.set_operational_event_recorder(lambda **event: events.append(event))
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=35)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await asyncio.wait_for(
            asyncio.gather(
                task_center.status_check((window,)),
                task_center.reconcile_emulator_status_once(),
            ),
            timeout=1,
        )
        await task_center.reconcile_emulator_status_once()
        quit_calls = [call for call in commands.calls if call == ("quit", "default", 1)]
        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(quit_calls, [("quit", "default", 1)])
        self.assertEqual(metrics["groups"][0]["timeout_count"], 1)
        self.assertEqual(
            sum(event.get("action") == "scheduler_timeout_stop" for event in events),
            1,
        )

    async def test_concurrent_status_owners_issue_one_unexpected_stopped_relaunch(self) -> None:
        commands = ConcurrentRunningListCommands(self.config, running_list=[])
        task_center = TaskCenter(commands=commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=3)).timestamp()
        node.death_time = datetime.now() + timedelta(minutes=30)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await asyncio.wait_for(
            asyncio.gather(
                task_center.status_check((window,)),
                task_center.reconcile_emulator_status_once(),
            ),
            timeout=1,
        )
        launch_calls = [call for call in commands.calls if call == ("launch", "default", 1)]
        self.assertEqual(launch_calls, [("launch", "default", 1)])

    async def test_concurrent_status_owners_record_one_policy_retry(self) -> None:
        commands = ConcurrentRunningListCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        events: list[dict[str, object]] = []
        task_center.set_operational_event_recorder(lambda **event: events.append(event))
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=3)).timestamp()
        node.death_time = datetime.now() + timedelta(minutes=30)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        with patch.object(task_center, "_should_stop_for_policy", return_value=True):
            await asyncio.wait_for(
                asyncio.gather(
                    task_center.status_check((window,)),
                    task_center.reconcile_emulator_status_once(),
                ),
                timeout=1,
            )

        quit_calls = [call for call in commands.calls if call == ("quit", "default", 1)]
        self.assertEqual(quit_calls, [("quit", "default", 1)])
        self.assertEqual(task_center.window_node_next_cycles[window.key]["default:1"], 1)
        self.assertEqual(task_center.window_node_retry_positions[window.key]["default:1"], 1)
        self.assertEqual(
            sum(event.get("action") == "scheduler_policy_stop" for event in events),
            1,
        )

    async def test_stale_running_list_after_quit_does_not_repeat_patch_quit(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        self.commands.running_list_result = [1]

        await task_center.status_check((window,))
        await task_center.reconcile_emulator_status_once()
        quit_calls = [call for call in self.commands.calls if call == ("quit", "default", 1)]
        self.assertEqual(quit_calls, [("quit", "default", 1)])

    async def test_recent_launch_missing_from_running_list_does_not_patch_relaunch(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running_list_result = []
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(seconds=30)).timestamp()
        node.death_time = datetime.now() + timedelta(minutes=30)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))
        await task_center.reconcile_emulator_status_once()

        self.assertTrue(node.status)
        self.assertNotIn(("launch", "default", 1), self.commands.calls)

    async def test_recent_reboot_missing_from_running_list_does_not_patch_relaunch(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running_list_result = []
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=20)).timestamp()
        node.last_reboot_time = datetime.now() - timedelta(seconds=30)
        node.death_time = datetime.now() + timedelta(minutes=30)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))
        await task_center.reconcile_emulator_status_once()

        self.assertTrue(node.status)
        self.assertNotIn(("launch", "default", 1), self.commands.calls)

    async def test_running_list_failure_still_allows_timeout_stop(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running_list_result = False
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=35)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(metrics["groups"][0]["timeout_count"], 1)
        self.assertIn(("quit", "default", 1), self.commands.calls)
        self.assertNotIn(("launch", "default", 1), self.commands.calls)

    async def test_timeout_preempts_unexpected_stopped_relaunch(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running_list_result = []
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=35)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(metrics["groups"][0]["timeout_count"], 1)
        self.assertIn(("quit", "default", 1), self.commands.calls)
        self.assertNotIn(("launch", "default", 1), self.commands.calls)
        self.assertNotIn(("reboot", "default", 1), self.commands.calls)

    async def test_timeout_preempts_pending_detection_reboot(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 1}}
        self.commands.running.add(("default", 1))
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=35)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        node.need_reboot = True
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run"
        node.run_cycle = 1
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 30

        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(metrics["groups"][0]["timeout_count"], 1)
        self.assertFalse(node.need_reboot)
        self.assertIn(("quit", "default", 1), self.commands.calls)
        self.assertNotIn(("reboot", "default", 1), self.commands.calls)

    async def test_restore_rolls_back_unfinished_attempt_without_outcome(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        first = TaskCenter(commands=FakeCommands(config), config=config)
        snapshot_time = today_at_noon()
        window = first.get_active_window(snapshot_time)
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        first.window_node_attempts = {window.key: {"default:1": 2}}
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
        )
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            first.runtime_store.save(first.build_runtime_snapshot("running"))
            resumed = TaskCenter(commands=FakeCommands(config), config=config)
        restored_window = resumed.get_active_window(snapshot_time)
        assert restored_window is not None
        plan = resumed._resolve_run_plan(resumed.nodes["default:1"], restored_window.mode, restored_window)

        self.assertEqual(resumed.window_node_attempts[window.key]["default:1"], 2)
        self.assertEqual(resumed.window_node_next_cycles[window.key]["default:1"], 2)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.cycle, 2)
        self.assertEqual(plan.death_minutes, 110)

    async def test_restore_ignores_previous_day_runtime_outcome_when_repairing_attempts(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        first = TaskCenter(commands=FakeCommands(config), config=config)
        snapshot_time = today_at_noon()
        window = first.get_active_window(snapshot_time)
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        first.window_node_attempts = {window.key: {"default:1": 2}}
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
            when=datetime.now(),
        )
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=2,
            priority="normal",
            require_success=True,
            death_minutes=110,
            outcome="success",
            when=datetime.now() - timedelta(days=1),
        )
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            first.runtime_store.save(first.build_runtime_snapshot("running"))
            resumed = TaskCenter(commands=FakeCommands(config), config=config)

        self.assertEqual(resumed.window_node_attempts[window.key]["default:1"], 2)
        self.assertEqual(resumed.window_node_next_cycles[window.key]["default:1"], 2)

    async def test_restore_retries_required_cycle_after_timeout_outcome(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        first = TaskCenter(commands=FakeCommands(config), config=config)
        snapshot_time = today_at_noon()
        window = first.get_active_window(snapshot_time)
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        first.window_node_attempts = {window.key: {"default:1": 3}}
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
            when=datetime.now(),
        )
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=2,
            priority="normal",
            require_success=True,
            death_minutes=110,
            outcome="timeout",
            when=datetime.now(),
        )
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            first.runtime_store.save(first.build_runtime_snapshot("running"))
            resumed = TaskCenter(commands=FakeCommands(config), config=config)
        restored_window = resumed.get_active_window(snapshot_time)
        assert restored_window is not None
        plan = resumed._resolve_run_plan(resumed.nodes["default:1"], restored_window.mode, restored_window)

        self.assertEqual(resumed.window_node_attempts[window.key]["default:1"], 2)
        self.assertEqual(resumed.window_node_next_cycles[window.key]["default:1"], 2)
        self.assertIn("default:1", resumed.window_node_retry_positions[window.key])
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.cycle, 2)
        self.assertEqual(plan.death_minutes, 110)

    async def test_manual_launch_does_not_infer_scheduler_context_from_stale_attempts(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run": SchedulerMode(
                    id="Run",
                    repeat_last_cycle=True,
                    sequence=(ModeSequenceStep(cycle=1, priority="normal", require_success=True, death_minutes=110),),
                ),
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                ),
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler, nodes=(self.config.nodes[0],))
        task_center = TaskCenter(commands=FakeCommands(config), config=config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 3}}
        task_center.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
            when=datetime.now(),
        )

        await task_center.launch_node(1)
        node = task_center.nodes["default:1"]
        rendered = task_center.list_nodes()[0]

        self.assertTrue(node.status)
        self.assertIsNone(node.run_plan_id)
        self.assertIsNone(node.run_mode_id)
        self.assertIsNone(node.run_cycle)
        self.assertIsNone(rendered["current_plan"])

    async def test_startup_repairs_stale_stopped_attempts_before_next_cycle(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler, nodes=(self.config.nodes[0],))
        task_center = TaskCenter(commands=FakeCommands(config), config=config)
        now = datetime(2026, 5, 26, 12, 0)
        window = task_center.get_active_window(now)
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        task_center.window_node_attempts = {window.key: {"default:1": 3}}
        task_center.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
            when=now,
        )

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            task_center.runtime_store.save(task_center.build_runtime_snapshot("paused"))
            restored = TaskCenter(commands=FakeCommands(config), config=config)
            candidate = restored._select_next_launch_candidate((window,))

        self.assertIsNotNone(candidate)
        assert candidate is not None
        self.assertEqual(candidate.node.key, "default:1")
        self.assertEqual(candidate.plan.cycle, 2)
        self.assertEqual(candidate.plan.death_minutes, 110)
        self.assertEqual(restored.window_node_attempts[window.key]["default:1"], 2)

    async def test_startup_retries_when_telemetry_cannot_prove_current_window_or_sequence(self) -> None:
        now = datetime(2026, 7, 20, 13)
        for hot_reset in (False, True):
            with self.subTest(hot_reset=hot_reset):
                main = replace(self.config.scheduler.plans[0], schedule=(
                    ScheduleWindow(start="08:00", end="12:00", mode="Run"),
                    ScheduleWindow(start="12:00", end="15:00", mode="Run"),
                ))
                config = replace(
                    self.config, nodes=self.config.nodes[:1], scheduler=replace(self.config.scheduler, plans=(main,)),
                    console=replace(self.config.console, metrics_db=str(Path(self.temp_dir.name) / f"recovery-{hot_reset}.db")),
                )
                with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                    center = TaskCenter(commands=FakeCommands(config), config=config)
                    center._set_active_windows(center.get_active_windows())
                    window = center.current_windows[0]
                    context = dict(node_key="default:1", plan_id="main", plan_name="Main", mode_id="Run",
                                   cycle=1, priority="normal", require_success=True, death_minutes=30)
                    center.metrics.record_runtime_outcome(**context, outcome="success", when=now if hot_reset else now.replace(hour=10))
                    if hot_reset:
                        step = window.mode.sequence[0]
                        mode = replace(window.mode, sequence=(replace(step, death_minutes=step.death_minutes + 1),))
                        config = replace(config, scheduler=replace(config.scheduler, modes={"Run": mode}))
                        center.commit_config_update(center.prepare_config_update(config))
                    else:
                        center.metrics.record_runtime_outcome(**context, outcome="error", when=now)
                    center.window_node_attempts[window.key] = {"default:1": 1}
                    center.window_node_next_cycles[window.key] = {"default:1": 1}
                    center.runtime_store.save(center.build_runtime_snapshot("paused"))
                    restored = TaskCenter(commands=FakeCommands(config), config=config)
                    self.assertEqual(restored.window_node_retry_positions[window.key], {"default:1": 1})
                    self.assertEqual(restored.window_node_next_cycles[window.key], {"default:1": 1})
                    self.assertEqual(restored.rebuild_launch_queue(restored.current_windows), ["default:1"])
                    self.assertFalse(restored.window_node_completed[window.key])

    async def test_restore_running_plan_rolls_back_when_previous_cycle_has_no_outcome(self) -> None:
        scheduler = SchedulerConfig(
            modes={
                "Run_PIG": SchedulerMode(
                    id="Run_PIG",
                    repeat_last_cycle=True,
                    sequence=(
                        ModeSequenceStep(cycle=1, priority="quick", require_success=False, death_minutes=11),
                        ModeSequenceStep(cycle=2, priority="normal", require_success=True, death_minutes=110),
                        ModeSequenceStep(cycle=3, priority="normal", require_success=True, death_minutes=40),
                    ),
                )
            },
            plans=(
                SchedulePlan(
                    id="main",
                    name="Main",
                    schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run_PIG"),),
                ),
            ),
            warnings=(),
        )
        config = replace(self.config, scheduler=scheduler)
        first = TaskCenter(commands=FakeCommands(config), config=config)
        snapshot_time = today_at_noon()
        window = first.get_active_window(snapshot_time)
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        first.window_node_attempts = {window.key: {"default:1": 3}}
        first.metrics.record_runtime_outcome(
            node_key="default:1",
            plan_id="main",
            plan_name="Main",
            mode_id="Run_PIG",
            cycle=1,
            priority="quick",
            require_success=False,
            death_minutes=11,
            outcome="timeout",
            when=datetime.now(),
        )
        node = first.nodes["default:1"]
        node.status = True
        node.start_times = snapshot_time.timestamp()
        node.death_time = snapshot_time + timedelta(minutes=40)
        node.run_plan_id = "main"
        node.run_plan_name = "Main"
        node.run_mode_id = "Run_PIG"
        node.run_cycle = 3
        node.run_priority = "normal"
        node.run_require_success = True
        node.run_death_minutes = 40
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(snapshot_time)):
            first.runtime_store.save(first.build_runtime_snapshot("running"))
            resumed = TaskCenter(commands=FakeCommands(config), config=config)
        restored = resumed.nodes["default:1"]

        self.assertEqual(restored.run_plan_id, "main")
        self.assertEqual(restored.run_mode_id, "Run_PIG")
        self.assertEqual(restored.run_cycle, 2)
        self.assertEqual(restored.run_death_minutes, 110)
        self.assertIsNotNone(restored.death_time)
        assert restored.death_time is not None
        remaining_minutes = (restored.death_time - snapshot_time).total_seconds() / 60
        self.assertGreater(remaining_minutes, 100)

    async def test_resume_keeps_cooldown_elapsed_during_backend_downtime(self) -> None:
        first = TaskCenter(commands=self.commands, config=self.config)
        window = first.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        node = first.nodes["default:1"]
        node.last_end_time = datetime.now() - timedelta(minutes=60)
        first.window_node_attempts = {window.key: {"default:1": 1}}
        first.window_node_success_cycles = {window.key: {"default:1": {1}}}
        first.window_node_completed = {window.key: set()}
        await first.pause()

        resumed = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        resumed.nodes["default:1"].last_end_time = datetime.now() - timedelta(minutes=91)
        try:
            await resumed.resume()
            plan = resumed._resolve_run_plan(resumed.nodes["default:1"], window.mode, window)

            self.assertIsNotNone(plan)
        finally:
            await resumed.pause()

    async def test_resume_without_snapshot_does_not_start_scheduler(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)

        await task_center.resume()

        self.assertIsNone(task_center.worker_task)
        self.assertEqual(task_center.lifecycle_state, "stopped")

    async def test_resume_times_out_expired_running_node_without_launching_over_it(self) -> None:
        now = today_at_noon()
        first = TaskCenter(commands=self.commands, config=self.config)
        window = first.get_active_window(now)
        assert window is not None
        first.lifecycle_state = "running"
        first.current_windows = (window,)
        first.current_window = window
        first.current_window_keys = (window.key,)
        node = first.nodes["default:1"]
        node.status = True
        node.start_times = (now - timedelta(minutes=40)).timestamp()
        node.death_time = now - timedelta(minutes=5)
        node.run_cycle = 1
        node.run_mode_id = "Run"
        node.run_plan_id = "main"
        node.run_require_success = True
        self.commands.running.add(("default", 1))
        self.assertTrue(await first.pause())

        resumed_commands = FakeCommands(self.config)
        resumed_commands.running.add(("default", 1))
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            resumed = TaskCenter(commands=resumed_commands, config=self.config)
            self.assertTrue(resumed.nodes["default:1"].status)
            self.addAsyncCleanup(resumed.actors[node.key].stop)
            await resumed.status_check(resumed.current_windows)

        self.assertFalse(resumed.nodes["default:1"].status)
        self.assertEqual(
            [call for call in resumed_commands.calls if call[0] in {"quit", "launch"}],
            [("quit", "default", 1)],
        )
        self.assertEqual(resumed.list_nodes()[0]["daily_metrics"]["timeout_count"], 1)

    async def test_screenshot_inspection_persists_runtime_snapshot_while_running(self) -> None:
        self.commands.screenshot_result = {
            "moved_to_host": True,
            "actions": [{"type": "reboot", "rule_id": "stuck"}],
            "captured_at": "2026-05-31T12:34:56",
        }
        task_center = TaskCenter(commands=self.commands, config=self.config)
        window = task_center.get_active_window(datetime(2026, 5, 26, 12, 0))
        assert window is not None
        task_center.lifecycle_state = "running"
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=5)).timestamp()
        node.last_screen_time = datetime.now() - timedelta(seconds=60)
        node.screenshot_before = "1_0"
        node.run_plan_id = "normal_cycle"
        node.run_plan_name = "常规循环计划"
        node.run_mode_id = "Run_PIG"
        node.run_cycle = 2
        node.run_priority = "normal"
        node.run_death_minutes = 40

        await task_center._capture_and_inspect_screen(node, "1_60")

        await asyncio.to_thread(flush_sqlite_background_writes, 5)
        snapshot = task_center.runtime_store.load(task_center.runtime_fingerprint())
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(snapshot.status, "running")
        self.assertTrue(snapshot.nodes["default:1"]["status"])
        self.assertTrue(snapshot.nodes["default:1"]["need_reboot"])
        self.assertEqual(snapshot.nodes["default:1"]["screenshot_now"], "1_60")
        self.assertEqual(len(self.commands.published_previews), 1)
        self.assertEqual(self.commands.published_previews[0]["screenshot_name"], "1_60")
        self.assertEqual(self.commands.published_previews[0]["captured_at"], "2026-05-31T12:34:56")
        self.assertTrue(self.commands.published_previews[0]["event_preview"])
        detection_event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
        self.assertEqual(detection_event["details"]["run_context"]["plan_name"], "常规循环计划")
        self.assertEqual(detection_event["details"]["run_context"]["mode_id"], "Run_PIG")
        self.assertEqual(detection_event["details"]["run_context"]["cycle"], 2)
        self.assertEqual(detection_event["details"]["run_context"]["state"], "running")

    async def test_failed_screenshot_move_preserves_last_inspection_baseline(self) -> None:
        self.commands.screenshot_result = {"moved_to_host": False, "actions": []}
        task_center = TaskCenter(commands=self.commands, config=self.config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.screenshot_before = "1_good"
        self.assertFalse(await task_center._capture_and_inspect_screen(node, "1_failed"))
        self.assertEqual(node.screenshot_before, "1_good")
        event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
        self.assertEqual(event["skipped_reason"], "not_moved")

    async def test_screenshot_inspection_does_not_publish_non_decision_results(self) -> None:
        self.commands.screenshot_result = {
            "moved_to_host": True,
            "actions": [{"type": "warn", "rule_id": "still"}],
            "captured_at": "2026-05-31T12:34:56",
        }
        task_center = TaskCenter(commands=self.commands, config=self.config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=5)).timestamp()
        node.last_screen_time = datetime.now() - timedelta(seconds=60)
        node.screenshot_before = "1_0"

        await task_center._capture_and_inspect_screen(node, "1_60")

        self.assertEqual(self.commands.published_previews, [])

    async def test_screenshot_warn_requires_two_consecutive_matches_before_reboot(self) -> None:
        self.commands.screenshot_result = {
            "moved_to_host": True,
            "actions": [{"type": "warn", "rule_id": "stable_unknown", "amount": 2}],
            "captured_at": "2026-05-31T12:34:56",
        }
        task_center = TaskCenter(commands=self.commands, config=self.config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=5)).timestamp()
        node.last_screen_time = datetime.now() - timedelta(seconds=60)
        node.screenshot_before = "1_0"

        await task_center._capture_and_inspect_screen(node, "1_60")

        first_event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
        self.assertEqual(first_event["result"], "warned")
        self.assertEqual(first_event["warning_before"], 0)
        self.assertEqual(first_event["warning_after"], 1)
        self.assertFalse(node.need_reboot)
        self.assertEqual(node.screenshot_warn, 1)
        self.assertEqual(node.screenshot_before, "1_60")
        self.assertEqual(self.commands.published_previews, [])

        node.last_screen_time = datetime.now() - timedelta(seconds=60)
        await task_center._capture_and_inspect_screen(node, "1_120")

        second_event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
        self.assertEqual(second_event["result"], "threshold_reboot")
        self.assertEqual(second_event["warning_before"], 1)
        self.assertEqual(second_event["warning_after"], 0)
        self.assertTrue(node.need_reboot)
        self.assertEqual(node.screenshot_warn, 0)
        self.assertEqual(node.screenshot_before, "1_60")
        self.assertEqual(len(self.commands.published_previews), 1)
        self.assertEqual(self.commands.published_previews[0]["screenshot_name"], "1_120")

    async def test_screenshot_warn_decays_only_after_valid_non_matching_rounds(self) -> None:
        for label, screenshot_result in (
            (
                "no_match",
                {
                    "moved_to_host": True,
                    "actions": [],
                    "inspection": {
                        "status": "no_match",
                        "actions": [],
                        "matches": [],
                        "matched_rule_id": None,
                        "matched_action": None,
                        "skipped_reason": None,
                        "details": {},
                    },
                },
            ),
            (
                "ignore",
                {
                    "moved_to_host": True,
                    "actions": [],
                    "inspection": {
                        "status": "matched",
                        "actions": [],
                        "matches": [{"rule_id": "stable_qiyuan", "action": "ignore"}],
                        "matched_rule_id": "stable_qiyuan",
                        "matched_action": "ignore",
                        "skipped_reason": None,
                        "details": {},
                    },
                },
            ),
            (
                "invalid_screenshot",
                {
                    "moved_to_host": True,
                    "actions": [],
                    "inspection": {
                        "status": "skipped",
                        "actions": [],
                        "matches": [],
                        "matched_rule_id": None,
                        "matched_action": None,
                        "skipped_reason": "invalid_screenshot",
                        "details": {},
                    },
                },
            ),
            (
                "not_moved",
                {
                    "moved_to_host": False,
                    "actions": [],
                    "inspection": {
                        "status": "skipped",
                        "actions": [],
                        "matches": [],
                        "matched_rule_id": None,
                        "matched_action": None,
                        "skipped_reason": "not_moved",
                        "details": {},
                    },
                },
            ),
        ):
            with self.subTest(label=label):
                task_center = TaskCenter(commands=self.commands, config=self.config)
                self.commands.screenshot_result = screenshot_result
                node = task_center.nodes["default:1"]
                node.status = True
                node.start_times = (datetime.now() - timedelta(minutes=5)).timestamp()
                node.last_screen_time = datetime.now() - timedelta(seconds=60)
                node.screenshot_before = "1_0"
                node.screenshot_now = None
                node.screenshot_warn = 1
                node.need_reboot = False

                await task_center._capture_and_inspect_screen(node, "1_60")

                event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
                self.assertEqual(event["warning_before"], 1)
                expected = 0 if label in {"no_match", "ignore"} else 1
                self.assertEqual(event["warning_after"], expected)
                self.assertEqual(node.screenshot_warn, expected)
                self.assertEqual(node.inspection_failures, expected)
                self.assertFalse(node.need_reboot)

    async def test_direct_reboot_action_still_reboots_immediately(self) -> None:
        self.commands.screenshot_result = {
            "moved_to_host": True,
            "actions": [{"type": "reboot", "rule_id": "longmian"}],
            "captured_at": "2026-05-31T12:34:56",
        }
        task_center = TaskCenter(commands=self.commands, config=self.config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = (datetime.now() - timedelta(minutes=5)).timestamp()
        node.last_screen_time = datetime.now() - timedelta(seconds=60)
        node.screenshot_before = "1_0"
        node.screenshot_warn = 1

        await task_center._capture_and_inspect_screen(node, "1_60")

        event = task_center.metrics.list_detection_events("default:1", limit=1)[0]
        self.assertEqual(event["result"], "reboot")
        self.assertTrue(node.need_reboot)
        self.assertEqual(len(self.commands.published_previews), 1)

    async def test_status_screenshot_pauses_when_run_does_not_require_success(self) -> None:
        task_center = TaskCenter(commands=self.commands, config=self.config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.last_screen_time = datetime.now() - timedelta(seconds=120)
        node.run_require_success = False

        self.assertFalse(task_center._should_request_status_screenshot(node))
        snapshot = task_center._actor_for(node.key).snapshot()
        self.assertIsNone(snapshot["next_screenshot_at"])
        self.assertEqual(snapshot["screenshot_detection_paused_reason"], "当前轮次不要求成功")

        node.run_require_success = True

        self.assertTrue(task_center._should_request_status_screenshot(node))

    def test_snapshot_preserves_pause_and_tombstone_when_scheduler_topology_changes(self) -> None:
        first = TaskCenter(commands=self.commands, config=self.config)
        node = first.nodes["default:1"]
        node.status = True
        first.node_tombstones[node.key] = NodeTombstone(node.key, requires_quit=True)
        first.runtime_store.save(first.build_runtime_snapshot("paused"))
        changed_scheduler = SchedulerConfig(
            modes={
                "Run": SchedulerMode(
                    id="Run",
                    repeat_last_cycle=False,
                    sequence=(ModeSequenceStep(cycle=1, priority="quick", require_success=True, death_minutes=30),),
                )
            },
            plans=self.config.scheduler.plans,
            warnings=(),
        )
        changed_config = replace(self.config, scheduler=changed_scheduler)

        restored = TaskCenter(commands=FakeCommands(changed_config), config=changed_config)

        self.assertEqual(restored.lifecycle_state, "paused")
        self.assertTrue(restored.resume_available)
        self.assertTrue(restored.nodes[node.key].status)
        self.assertTrue(restored.node_tombstones[node.key].requires_quit)
        self.assertNotIn(node.key, restored.indexes)
        snapshot = restored.runtime_store.load(restored.runtime_fingerprint())
        self.assertTrue(snapshot.fingerprint_matched)
        self.assertEqual(snapshot.status, "paused")
        self.assertEqual(snapshot.window_node_attempts, {})


class TaskCenterApiLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_pause_and_resume_routes_delegate_to_task_center(self) -> None:
        calls: list[str] = []

        async def fake_pause() -> None:
            calls.append("pause")

        async def fake_resume() -> None:
            calls.append("resume")

        original_pause = getattr(api.task_center, "pause")
        original_resume = getattr(api.task_center, "resume")
        try:
            api.task_center.pause = fake_pause  # type: ignore[method-assign]
            api.task_center.resume = fake_resume  # type: ignore[method-assign]
            from fastapi.testclient import TestClient

            with TestClient(api.app) as client:
                headers = auth_headers(client)
                pause = client.post("/task-center/pause", headers=headers)
                resume = client.post("/task-center/resume", headers=headers)
        finally:
            api.task_center.pause = original_pause  # type: ignore[method-assign]
            api.task_center.resume = original_resume  # type: ignore[method-assign]

        self.assertEqual(pause.status_code, 200, pause.text)
        self.assertEqual(resume.status_code, 200, resume.text)
        self.assertEqual(calls, ["pause", "resume"])
        self.assertIn("state", pause.json())
        self.assertIn("resume_available", pause.json())

    def test_noop_pause_route_keeps_stopped_state_without_recording_pause_event(self) -> None:
        from fastapi.testclient import TestClient

        with (
            patch.object(api.task_center, "pause", AsyncMock(return_value=False)),
            patch.object(api.task_center, "lifecycle_state", "stopped"),
            patch.object(api.task_center, "resume_available", False),
            patch.object(api, "_record_event") as record_event,
            TestClient(api.app, raise_server_exceptions=False) as client,
        ):
            response = client.post("/task-center/pause", headers=auth_headers(client))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {"running": False, "state": "stopped", "resume_available": False},
        )
        self.assertFalse(
            any(call.kwargs.get("action") == "pause" for call in record_event.call_args_list),
            record_event.call_args_list,
        )

    async def _call_prepare_backend_restart(self, task_center: TaskCenter) -> None:
        await task_center.prepare_for_backend_restart()

    def test_prepare_for_backend_restart_preserves_running_snapshot_without_quitall(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            task_center = TaskCenter(commands=commands, config=config)
            task_center.lifecycle_state = "running"
            task_center.nodes["default:1"].status = True

            import asyncio

            asyncio.run(self._call_prepare_backend_restart(task_center))

            restored = TaskCenter(commands=FakeCommands(config), config=config)

        self.assertEqual(restored.restored_snapshot_status, "running")
        self.assertTrue(restored.resume_available)
        self.assertFalse(any(call[0] in {"quitall", "adb_restart"} for call in commands.calls))


if __name__ == "__main__":
    unittest.main()
