from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from backend import api
from ldplayer2_core.actor import NodeActor
from ldplayer2_core.config import AppConfig
from ldplayer2_core.events import NodeEventType, NodeState
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import NodeTombstone, TaskCenter, TaskCenterStoppingError
from tests.helpers import FakeCommands, fast_node_sleep, make_config


class BlockingQuitAllCommands(FakeCommands):
    def __init__(self, config: AppConfig) -> None:
        super().__init__(config)
        self.quitall_entered = asyncio.Event()
        self.allow_quitall = asyncio.Event()

    async def quitall(self, core_id: str | None = None) -> str | None:
        result = await super().quitall(core_id=core_id)
        self.quitall_entered.set()
        await self.allow_quitall.wait()
        return result


class TaskCenterLifecycleConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        metrics_db = Path(self.temp_dir.name) / "metrics.sqlite3"
        self.config = make_config(str(metrics_db))

    async def _wait_for(self, predicate: Callable[[], bool]) -> None:
        for _ in range(100):
            if predicate():
                return
            await asyncio.sleep(0)
        self.fail("timed out waiting for lifecycle state")

    async def _cleanup(self, task_center: TaskCenter) -> None:
        await task_center.stop()

    async def test_start_requested_during_stop_does_not_leave_a_new_worker(self) -> None:
        commands = BlockingQuitAllCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        task_center.lifecycle_state = "running"
        self.addAsyncCleanup(self._cleanup, task_center)

        stop_task = asyncio.create_task(task_center.stop())
        await commands.quitall_entered.wait()
        start_task = asyncio.create_task(task_center.start())
        await asyncio.sleep(0)
        commands.allow_quitall.set()
        await asyncio.gather(stop_task, start_task)

        self.assertEqual(task_center.lifecycle_state, "stopped")
        self.assertIsNone(task_center.worker_task)
        self.assertIsNone(task_center.reconciler_task)
        self.assertEqual(sum(call[0] == "quitall" for call in commands.calls), 1)

    async def test_stopped_pause_and_duplicate_requests_are_idempotent(self) -> None:
        commands = FakeCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        self.addAsyncCleanup(self._cleanup, task_center)

        self.assertEqual(task_center._lifecycle_generation, 0)
        self.assertFalse(await task_center.pause())
        self.assertEqual(task_center.lifecycle_state, "stopped")
        self.assertFalse(task_center.resume_available)
        self.assertEqual(task_center._lifecycle_generation, 0)

        self.assertTrue(await task_center.start())
        await self._wait_for(lambda: task_center.lifecycle_state == "running")
        first_worker = task_center.worker_task
        self.assertEqual(task_center._lifecycle_generation, 1)
        self.assertFalse(await task_center.start())
        self.assertIs(task_center.worker_task, first_worker)
        self.assertEqual(task_center._lifecycle_generation, 1)

        self.assertTrue(await task_center.pause())
        self.assertEqual(task_center.lifecycle_state, "paused")
        self.assertEqual(task_center._lifecycle_generation, 2)
        self.assertFalse(await task_center.pause())
        self.assertEqual(task_center._lifecycle_generation, 2)

        self.assertTrue(await task_center.resume())
        await self._wait_for(lambda: task_center.lifecycle_state == "running")
        resumed_worker = task_center.worker_task
        self.assertEqual(task_center._lifecycle_generation, 3)
        self.assertFalse(await task_center.resume())
        self.assertIs(task_center.worker_task, resumed_worker)
        self.assertEqual(task_center._lifecycle_generation, 3)

        quitall_before_stop = sum(call[0] == "quitall" for call in commands.calls)
        self.assertTrue(await task_center.stop())
        quitall_after_stop = sum(call[0] == "quitall" for call in commands.calls)
        self.assertEqual(task_center._lifecycle_generation, 4)
        self.assertEqual(quitall_after_stop, quitall_before_stop + 1)
        self.assertFalse(await task_center.stop())
        self.assertEqual(task_center._lifecycle_generation, 4)
        self.assertEqual(sum(call[0] == "quitall" for call in commands.calls), quitall_after_stop)

    async def test_stop_from_stopped_still_hard_stops_a_manually_running_node(self) -> None:
        commands = FakeCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        self.addAsyncCleanup(self._cleanup, task_center)
        await task_center.launch_node(1)

        self.assertEqual(task_center.lifecycle_state, "stopped")
        self.assertTrue(task_center.nodes["default:1"].status)
        self.assertTrue(await task_center.stop())

        self.assertFalse(task_center.nodes["default:1"].status)
        self.assertIsNone(task_center.actors["default:1"].worker_task)
        self.assertIn(("quitall", "default", None), commands.calls)

    async def test_hard_stop_rejects_manual_commands_and_actor_start_until_quitall_finishes(self) -> None:
        commands = BlockingQuitAllCommands(self.config)
        task_center = TaskCenter(commands=commands, config=self.config)
        self.addAsyncCleanup(self._cleanup, task_center)
        await task_center.launch_node(1)
        actor = task_center.actors["default:1"]
        stop = asyncio.create_task(task_center.stop())
        try:
            await asyncio.wait_for(commands.quitall_entered.wait(), timeout=1)
            for operation, args in (
                (task_center.launch_node, (1,)),
                (task_center.quit_node, (1,)),
                (task_center.reboot_node, (1,)),
                (task_center.click_node, (1, 10, 20)),
                (task_center.screenshot_node, (1,)),
            ):
                with self.subTest(operation=operation.__name__), self.assertRaises(TaskCenterStoppingError):
                    await asyncio.wait_for(operation(*args), timeout=1)
            with patch.object(api, "task_center", task_center), self.assertRaises(api.HTTPException) as error:
                await api._launch_node_action("default", 1, None)
            self.assertEqual(error.exception.status_code, 409)
            result = await asyncio.wait_for(
                actor.ask(NodeEventType.TAP_REQUESTED, point=[10, 20]), timeout=1
            )
            self.assertFalse(result.accepted)
            self.assertIsNone(actor.worker_task)
            self.assertFalse(commands.running)
        finally:
            commands.allow_quitall.set()
            await stop

        self.assertTrue(all(item.worker_task is None for item in task_center.actors.values()))
        self.assertEqual(commands.calls.count(("launch", "default", 1)), 1)
        self.assertEqual(task_center.lifecycle_state, "stopped")
        await task_center.launch_node(1)
        self.assertEqual(commands.running, {("default", 1)})

    async def test_stop_settles_worker_reconciler_and_actor_tasks_before_returning(self) -> None:
        task_center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        self.addAsyncCleanup(self._cleanup, task_center)
        await task_center.start()
        await self._wait_for(
            lambda: task_center.worker_task is not None
            and task_center.reconciler_task is not None
            and all(actor.worker_task is not None for actor in task_center.actors.values())
        )
        worker = task_center.worker_task
        reconciler = task_center.reconciler_task

        await task_center.stop()

        self.assertIsNotNone(worker)
        self.assertTrue(worker.done())
        self.assertIsNotNone(reconciler)
        self.assertTrue(reconciler.done())
        self.assertIsNone(task_center.worker_task)
        self.assertIsNone(task_center.reconciler_task)
        self.assertTrue(all(actor.worker_task is None for actor in task_center.actors.values()))
        self.assertEqual(task_center.lifecycle_state, "stopped")

    async def test_hard_stop_records_each_core_and_keeps_unconfirmed_tombstone_across_restart(self) -> None:
        first, second = self.config.nodes[:2]
        config = replace(self.config, cores=(*self.config.cores, replace(self.config.cores[0], id="other")),
                         nodes=(first, replace(second, core_id="other")),
                         runtime=replace(self.config.runtime, max_running_nodes=2))
        commands = BlockingLaunchCommands(config)
        center = TaskCenter(commands=commands, config=config)
        center.lifecycle_state = "running"
        center.nodes[first.key].status = True
        commands.running.add(("default", 1))
        key = "other:2"
        launch = asyncio.create_task(center.launch_node(2, core_id="other"))
        async with asyncio.timeout(5):
            await commands.launch_started.wait()
            removal = replace(config, nodes=())
            center.commit_config_update(center.prepare_config_update(removal))
            self.assertTrue(center.actors[key].launch_in_flight)
            original_quitall = commands.quitall

            async def quitall(*, core_id: str) -> None:
                if core_id == "default":
                    await original_quitall(core_id=core_id)
                else:
                    raise RuntimeError("no stop confirmation")

            with (
                patch.object(commands, "quitall", side_effect=quitall) as quit,
                patch.object(center.runtime_store, "clear", wraps=center.runtime_store.clear) as clear,
            ):
                await center.stop()
                self.assertEqual([call.kwargs["core_id"] for call in quit.await_args_list], ["default", "other"])
                clear.assert_not_called()
            with self.assertRaises(asyncio.CancelledError):
                await launch
        self.assertFalse(center.nodes[first.key].status)
        self.assertFalse(center.node_tombstones[first.key].requires_quit)
        self.assertTrue(center.nodes[key].status)
        self.assertTrue(center.node_tombstones[key].requires_quit)
        restored = TaskCenter(commands=FakeCommands(removal), config=removal)
        self.assertEqual(restored.lifecycle_state, "stopped")
        self.assertTrue(restored.nodes[key].status)
        self.assertFalse(restored.nodes[first.key].status)

    async def test_stopped_maintenance_retries_after_actor_cancel_and_propagates_outer_cancel(self) -> None:
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        commands = FakeCommands(self.config)
        center = TaskCenter(commands=commands, config=self.config)
        key = "default:1"
        center.node_tombstones[key] = NodeTombstone(key, requires_quit=True)
        center.nodes[key].status = True
        first_quit, third_tick = asyncio.Event(), asyncio.Event()
        original_quit = commands.quit
        original_sleep = asyncio.sleep
        attempts = 0
        ticks = 0

        async def quit(*args, **kwargs) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_quit.set()
                await asyncio.Event().wait()
            await original_quit(*args, **kwargs)

        async def tick(seconds: float) -> None:
            nonlocal ticks
            if seconds == 0:
                await original_sleep(0)
                return
            self.assertEqual(seconds, api.RUNTIME_WINDOW_CLEANUP_INTERVAL_SECONDS)
            ticks += 1
            if ticks == 3:
                third_tick.set()
                await asyncio.Event().wait()

        with (
            patch.object(api, "task_center", center),
            patch.object(api, "_cleanup_expired_runtime_windows", new_callable=AsyncMock) as cleanup,
            patch.object(api.asyncio, "sleep", side_effect=tick),
            patch.object(commands, "quit", side_effect=quit),
            fast_node_sleep(),
        ):
            task = asyncio.create_task(api._runtime_window_cleanup_loop())
            try:
                async with asyncio.timeout(5):
                    await first_quit.wait()
                    await center.actors[key].stop()
                    await third_tick.wait()
                self.assertEqual(attempts, 2)
                self.assertNotIn(key, center.node_tombstones)
                self.assertEqual(cleanup.await_count, 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task


class BlockingLaunchCommands(FakeCommands):
    def __init__(self, config) -> None:  # type: ignore[no-untyped-def]
        super().__init__(config)
        self.launch_started = asyncio.Event()
        self.release_launch = asyncio.Event()

    async def launch(self, index: int, core_id: str | None = None) -> str | None:
        self.launch_started.set()
        await self.release_launch.wait()
        return await super().launch(index, core_id=core_id)


class NodeActorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_settles_cancelled_starting_actor_back_to_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = BlockingLaunchCommands(config)
            task_center = TaskCenter(commands=commands, config=config)
            task_center.lifecycle_state = "running"
            actor = task_center.actors["default:1"]
            cooldown_until = datetime.now() + timedelta(minutes=10)
            actor.cooldown_until = cooldown_until
            launch = asyncio.create_task(task_center.launch_node(1))
            try:
                await asyncio.wait_for(commands.launch_started.wait(), timeout=1)
                self.assertEqual(actor.state, NodeState.STARTING)

                self.assertTrue(await asyncio.wait_for(task_center.pause(), timeout=1))
                with self.assertRaises(asyncio.CancelledError):
                    await launch

                self.assertFalse(actor.node.status)
                self.assertEqual(actor.state, NodeState.COOLDOWN)
                self.assertEqual(actor.cooldown_until, cooldown_until)
                self.assertIsNone(actor.current_action)
                self.assertIsNone(actor.worker_task)
            finally:
                await actor.stop()
                await asyncio.gather(launch, return_exceptions=True)

    async def test_stop_settles_current_and_queued_waiters(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = BlockingLaunchCommands(config)
            actor = NodeActor(
                node=EmulatorNode(core_id="default", index=1),
                commands=commands,
                metrics=DailyMetricsStore(config.console.metrics_db),
                runtime=config.runtime,
            )
            death_time = datetime.now() + timedelta(minutes=10)

            running = asyncio.create_task(
                actor.ask(
                    NodeEventType.LAUNCH_REQUESTED,
                    death_time=death_time,
                    mode_id="Run",
                    plan_id="main",
                    plan_name="Main",
                    death_minutes=10,
                )
            )
            await asyncio.wait_for(commands.launch_started.wait(), timeout=0.2)
            queued = asyncio.create_task(actor.ask(NodeEventType.CONFIG_CHANGED))
            await self._wait_for_queue_size(actor, 1)

            await actor.stop()

            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=0.2)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(queued, timeout=0.2)
            self.assertEqual(actor.queue.qsize(), 0)

    async def _wait_for_queue_size(self, actor: NodeActor, size: int) -> None:
        deadline = asyncio.get_running_loop().time() + 0.2
        while actor.queue.qsize() < size:
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(f"queue size did not reach {size}")
            await asyncio.sleep(0)


if __name__ == "__main__":
    unittest.main()
