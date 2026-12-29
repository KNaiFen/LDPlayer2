from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config import Mode
from ldplayer2_core.events import NodeEventType
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.node_stability import MAX_EVENTS_PER_NODE, NodeStabilityTracker
from ldplayer2_core.remote_commands import RemoteCoreError
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from ldplayer2_core.utils import CommandExecutionError
from tests.helpers import FakeCommands, auth_headers, fast_node_sleep, frozen_datetime, make_config


NOW = datetime(2026, 5, 30, 12)
NODE = "default:1"
ATTENTION_FIELDS = ("health", "attention_level", "attention_score", "attention_reasons")


class NodeStabilityTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tracker = NodeStabilityTracker()

    def record(self, *kinds: str, when: datetime = NOW) -> None:
        for kind in kinds:
            self.tracker.record(NODE, kind, when)

    def assert_score(self, level: str, score: int, *, now: datetime = NOW, **kwargs):
        result = self.tracker.evaluate(NODE, now=now, **kwargs)
        self.assertEqual((result.level, result.score), (level, score))
        self.assertEqual(bool(result.reasons), level != "normal")
        return result

    def test_primary_window_weights_and_counts(self) -> None:
        for events, level, score in (
            (("reboot",) * 3, "warning", 30),
            (("reboot",) * 6, "critical", 60),
            (("timeout",) * 2, "warning", 30),
            (("relaunch",) * 2, "warning", 30),
            (("timeout", "reboot", "reboot"), "warning", 35),
            (("error", "error", "error"), "critical", 60),
        ):
            with self.subTest(events=events):
                self.record("reset", *events, when=NOW - timedelta(hours=6))
                result = self.assert_score(level, score)
                self.assertEqual(
                    (result.reboots_6h, result.relaunches_6h, result.timeouts_6h, result.errors_6h),
                    tuple(events.count(kind) for kind in ("reboot", "relaunch", "timeout", "error")),
                )

    def test_current_round_boost_applies_only_while_running(self) -> None:
        self.assert_score("normal", 0, current_reboot_count=4)
        self.assert_score("normal", 0, running=True, current_reboot_count=1)
        warning = self.assert_score("warning", 30, running=True, current_reboot_count=2)
        self.assertEqual(warning.reasons, ("本轮重启 2 次",))
        self.assert_score("critical", 60, running=True, current_reboot_count=4)

    def test_unrecovered_carry_survives_six_hours_and_expires_after_24(self) -> None:
        self.record("reboot", "timeout", "relaunch", "error")
        warning = self.assert_score("warning", 30, now=NOW + timedelta(hours=7))
        self.assertEqual(warning.reasons, ("24小时内异常未恢复（重启 1 次、意外补拉 1 次、超时 1 次、执行错误 1 次）",))
        self.record("error", "error", "error")
        critical = self.assert_score("critical", 60, now=NOW + timedelta(hours=24))
        self.assertEqual((critical.reboots_6h, critical.reboots_24h, critical.errors_24h), (0, 1, 4))
        self.assert_score("normal", 0, now=NOW + timedelta(hours=24, seconds=1))

    def test_one_clean_success_caps_observation_and_two_erase_history(self) -> None:
        self.record(*(("error",) * 6), "clean_success")
        warning = self.assert_score("warning", 55)
        self.assertEqual(warning.reasons[0], "恢复观察中（已稳定 1 轮）")
        self.assert_score("critical", 100, running=True, current_reboot_count=4)
        self.record("clean_success")
        self.assertEqual(self.assert_score("normal", 0).errors_24h, 0)
        self.record("reboot")
        result = self.assert_score("normal", 10)
        self.assertEqual((result.reboots_24h, result.errors_24h), (1, 0))

    def test_light_recovery_ages_out_and_abnormal_event_breaks_streak(self) -> None:
        self.record("timeout", "relaunch", "clean_success")
        self.assert_score("normal", 10)
        self.record("error", "clean_success")
        self.assert_score("warning", 30)
        self.record("clean_success")
        self.assert_score("normal", 0)
        self.record(*(("reboot",) * 6), "clean_success")
        self.assert_score("normal", 0, now=NOW + timedelta(hours=6, seconds=1))
        self.record(*(("reboot",) * 6))
        self.record("clean_success", when=NOW + timedelta(hours=2))
        self.assert_score("warning", 30, now=NOW + timedelta(hours=12))
        self.assert_score("normal", 0, now=NOW + timedelta(hours=12, seconds=1))

    def test_critical_escalation_records_current_round_even_without_polling(self) -> None:
        other = NodeStabilityTracker()
        for tracker in (self.tracker, other):
            tracker.record(NODE, "relaunch", NOW, current_reboot_count=4)
            if tracker is other:
                for hours in (1, 25, 48):
                    tracker.evaluate(NODE, now=NOW + timedelta(hours=hours))
            tracker.record(NODE, "clean_success", NOW + timedelta(hours=2))
        now = NOW + timedelta(hours=3)
        self.assert_score("warning", 30, now=now)
        self.assertEqual(other.evaluate(NODE, now=now), self.tracker.evaluate(NODE, now=now))
        self.record("reset", when=now)
        self.assert_score("normal", 0, now=now)

    def test_observation_expires_one_second_after_24_hours(self) -> None:
        self.record("error", "error", "error")
        self.record("reboot", "clean_success", when=NOW + timedelta(hours=23))
        self.assert_score("warning", 30, now=NOW + timedelta(hours=24))
        self.assert_score("normal", 0, now=NOW + timedelta(hours=24, seconds=1))

        self.record("reboot", "clean_success", when=NOW + timedelta(hours=34))
        self.assert_score("normal", 0, now=NOW + timedelta(hours=35))

    def test_capacity_retains_latest_events_in_time_order(self) -> None:
        for seconds in reversed(range(MAX_EVENTS_PER_NODE)):
            self.record("relaunch", when=NOW + timedelta(seconds=seconds))
        self.record("error", when=NOW - timedelta(seconds=1))
        result = self.assert_score("critical", 15 * MAX_EVENTS_PER_NODE, now=NOW + timedelta(minutes=10))
        self.assertEqual((result.relaunches_24h, result.errors_24h), (MAX_EVENTS_PER_NODE, 0))
        late = NOW + timedelta(hours=25)
        self.record("reboot", when=late)
        self.assertEqual(self.assert_score("normal", 10, now=late).relaunches_24h, 0)

    def test_hydrate_uses_time_then_id_and_ignores_malformed_rows(self) -> None:
        self.record("error", "error", "error")
        rows = [
            {"id": 5, "created_at": NOW.isoformat(), "node_key": NODE, "event_type": "reboot"},
            {"id": 4, "created_at": NOW.isoformat(), "node_key": NODE, "event_type": "reset"},
            {"id": 10, "created_at": (NOW - timedelta(minutes=1)).isoformat(), "node_key": NODE, "event_type": "error"},
            {"id": 6, "created_at": "invalid", "node_key": NODE, "event_type": "relaunch"},
            {"id": 7, "created_at": NOW.isoformat(), "node_key": NODE, "event_type": "unknown"},
        ]
        self.tracker.hydrate(rows, now=NOW)
        result = self.assert_score("normal", 10)
        self.assertEqual((result.reboots_24h, result.errors_24h), (1, 0))


class NodeStabilityStoreTests(unittest.TestCase):
    def test_recent_events_keep_latest_in_replay_order_and_prune_old_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            store.record_stability_event(NODE, "error", when=NOW - timedelta(hours=49))
            store.record_stability_event(NODE, "timeout", when=NOW)
            store.record_stability_event(NODE, "reboot", when=NOW - timedelta(minutes=1))
            for _ in range(98):
                store.record_stability_event(NODE, "relaunch", when=NOW)
            store.record_stability_event(NODE, "clean_success", when=NOW)

            rows = store.list_recent_stability_events(since=NOW - timedelta(days=3))
            self.assertEqual(len(rows), 101)
            self.assertEqual([row["event_type"] for row in rows[:2]], ["reboot", "timeout"])
            latest = store.list_recent_stability_events(since=NOW, limit=2)
            self.assertEqual([row["event_type"] for row in latest], ["relaunch", "clean_success"])


class NodeStabilityTaskCenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
        self.addAsyncCleanup(asyncio.to_thread, flush_sqlite_background_writes)
        self.enterContext(fast_node_sleep())
        for module in ("task_center", "actor", "metrics"):
            self.enterContext(patch(f"ldplayer2_core.{module}.datetime", frozen_datetime(NOW)))

    async def test_confirmed_action_chain_matches_restarted_task_center(self) -> None:
        commands = FakeCommands(self.config)
        center = TaskCenter(commands=commands, config=self.config)
        node = center.nodes[NODE]
        actor = center.actors[NODE]
        self.addAsyncCleanup(actor.stop)
        window = center.get_active_window(NOW)
        assert window is not None
        plan = center._resolve_run_plan(node, window.mode, window, now=NOW)
        assert plan is not None
        deadline = NOW + timedelta(minutes=30)

        await center.launch((window,))
        self.assertTrue(node.status)
        center._apply_detection_result(node, {"type": "quit_success"})
        self.assertTrue(node.need_quit)
        self.assertEqual(actor.snapshot()["health"], "healthy")
        pending = center.list_nodes()[0]
        self.assertEqual(tuple(pending[key] for key in ATTENTION_FIELDS), ("healthy", "active", 0, []))
        self.assertEqual(center.get_dashboard_status()["anomaly_ranking"], [])
        await center.status_check((window,))

        self.assertTrue(await center._run_node(node, deadline, plan=plan))
        self.assertTrue(await center._reboot_node(node, event_source="scheduler", reason="detection_reboot"))
        commands.running.discard((node.core_id, node.index))
        self.assertTrue(await center._relaunch_unexpected_stopped_node(node, window, window.mode))
        self.assertEqual(node.current_reboot_count, 2)
        node.need_quit = True
        await center.status_check((window,))

        self.assertTrue(await center._run_node(node, deadline, plan=plan))
        await center.quit_node(node.index, mode=Mode.Quit_Good)
        await center.launch_node(node.index)
        await center.quit_node(node.index, mode=Mode.Quit_Good)
        await center.quit_node(node.index, mode=Mode.Quit_Good)

        for require_success in (True, False):
            self.assertTrue(await center._run_node(node, deadline, plan=replace(plan, require_success=require_success)))
            node.death_time = NOW - timedelta(seconds=1)
            await center.status_check((window,))
            self.assertFalse(node.status)

        result = await actor.ask(NodeEventType.REBOOT_REQUESTED, expected_state_version=actor.state_version - 1)
        self.assertFalse(result.accepted)
        self.assertEqual(sum(call[0] == "reboot" for call in commands.calls), 1)
        await center.launch_node(node.index)
        for error in (RemoteCoreError("core disconnected"), RuntimeError("reboot failed")):
            with patch.object(commands, "reboot", side_effect=error), self.assertRaisesRegex(type(error), str(error)):
                await center.reboot_node(node.index)
        await center.quit_node(node.index)

        self.assertTrue(await center._run_node(node, deadline, plan=plan))
        node.need_quit = True
        await center.status_check((window,))
        await asyncio.to_thread(flush_sqlite_background_writes)
        rows = center.metrics.list_recent_stability_events(since=NOW - timedelta(hours=24))
        self.assertEqual(
            [(row["event_type"], row["current_reboot_count"]) for row in rows],
            [("clean_success", 0), ("reboot", 1), ("relaunch", 2), ("timeout", 0), ("error", 0), ("clean_success", 0)],
        )
        self.assertEqual(center.metrics.get_node_daily(NODE).timeout_count, 1)

        restarted = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        before = [tuple(card[key] for key in ATTENTION_FIELDS) for card in center.list_nodes()]
        after = [tuple(card[key] for key in ATTENTION_FIELDS) for card in restarted.list_nodes()]
        self.assertEqual(before, after)
        self.assertEqual(before[0][:3], ("warning", "warning", 45))
        self.assertEqual(before[0][3][0], "恢复观察中（已稳定 1 轮）")

    async def test_cancelled_reboot_has_no_confirmed_stability_event(self) -> None:
        commands = FakeCommands(self.config)
        center = TaskCenter(commands=commands, config=self.config)
        await center._running_indexes_by_core()
        actor = center.actors[NODE]
        started = asyncio.Event()

        async def blocked_reboot(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with patch.object(commands, "reboot", new=blocked_reboot):
            action = asyncio.create_task(actor.ask(NodeEventType.REBOOT_REQUESTED))
            await started.wait()
            await actor.stop()
            with self.assertRaises(asyncio.CancelledError):
                await action
        self.assertEqual(center.metrics.list_recent_stability_events(since=NOW), [])

    async def test_inspection_failure_is_realtime_only_and_recovery_leaves_error_in_details(self) -> None:
        commands = FakeCommands(self.config)
        commands.paths = self.config.paths
        commands.screenshot_result = {"moved": True, "actions": []}
        center = TaskCenter(commands=commands, config=self.config)
        center.nodes[NODE].status = True
        actor = center.actors[NODE]
        self.addAsyncCleanup(actor.stop)

        with patch.object(commands, "screenshot_inspect", side_effect=RuntimeError("inspection failed")):
            with self.assertRaisesRegex(RuntimeError, "inspection failed"):
                await actor.ask(NodeEventType.SCREENSHOT_REQUESTED, inspect=True)
        card = center.get_node(1)
        self.assertEqual((card["state"], card["attention_level"]), ("error", "critical"))
        self.assertEqual(card["attention_reasons"], ["当前异常"])
        self.assertEqual([entry["node_key"] for entry in center.get_dashboard_status()["anomaly_ranking"]], [NODE])

        result = await actor.ask(NodeEventType.SCREENSHOT_REQUESTED, inspect=True)
        self.assertTrue(result.accepted)
        card = center.get_node(1)
        self.assertEqual((card["state"], card["attention_level"]), ("running", "active"))
        self.assertEqual(card["last_error"], "inspection failed")
        self.assertEqual(center.get_dashboard_status()["anomaly_ranking"], [])
        self.assertEqual(center.stability.evaluate(NODE, now=NOW).errors_24h, 0)
        self.assertEqual(center.metrics.list_recent_stability_events(since=NOW), [])

    async def test_queued_automatic_inspection_is_skipped_after_quit(self) -> None:
        commands = FakeCommands(self.config)
        center = TaskCenter(commands=commands, config=self.config)
        windows = center.get_active_windows()
        node = center.nodes[NODE]
        node.status = True
        node.last_screen_time = NOW - timedelta(minutes=5)
        commands.running.add((node.core_id, node.node_id))
        actor = center.actors[NODE]
        self.addAsyncCleanup(actor.stop)
        quit_started, release_quit, inspection_queued = (asyncio.Event() for _ in range(3))
        original_quit = commands.quit
        original_put = actor.queue.put

        async def quit_after_inspection_queued(*args, **kwargs):
            quit_started.set()
            await release_quit.wait()
            await original_quit(*args, **kwargs)

        async def put(event):
            await original_put(event)
            if event.type == NodeEventType.SCREENSHOT_REQUESTED:
                inspection_queued.set()

        with (
            patch.object(commands, "quit", side_effect=quit_after_inspection_queued),
            patch.object(commands, "screenshot_inspect", wraps=commands.screenshot_inspect) as inspect,
            patch.object(actor.queue, "put", side_effect=put),
            patch.object(center, "launch", return_value=False),
            patch.object(center, "_sleep", return_value=False),
        ):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(center.quit_node(node.node_id, mode=Mode.Quit))
                await asyncio.wait_for(quit_started.wait(), timeout=2)
                tasks.create_task(center.running(windows, reset_on_entry=False))
                await asyncio.wait_for(inspection_queued.wait(), timeout=2)
                center.stop_requested = True
                release_quit.set()

        inspect.assert_not_awaited()
        card = center.get_node(1)
        self.assertEqual((card["state"], card["last_error"]), ("idle", None))
        self.assertEqual(center.metrics.list_recent_stability_events(since=NOW), [])

    async def test_tombstone_completion_clears_stability_for_readded_node(self) -> None:
        center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        for _ in range(3):
            center._record_stability_event(NODE, "reboot", 0, NOW)
        self.assertEqual(center.list_nodes()[0]["attention_level"], "warning")

        await center.update_scheduler_config(self.config.scheduler, nodes=self.config.nodes[1:], reconcile=False)
        self.assertNotIn(NODE, center.nodes)
        await center.update_scheduler_config(self.config.scheduler, nodes=self.config.nodes, reconcile=False)
        restarted = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        for task_center in (center, restarted):
            self.assertEqual(task_center.get_node(1)["attention_level"], "normal")
        rows = center.metrics.list_recent_stability_events(since=NOW)
        self.assertEqual([row["event_type"] for row in rows], ["reboot", "reboot", "reboot", "reset"])

    async def test_confirmed_missing_tombstone_replaces_actor_without_recording_error(self) -> None:
        message = "command exited with exit code -1001"
        cases = (
            ("new-core", RemoteCoreError(message, error_code="emulator_not_found"), False),
            ("local", CommandExecutionError(message, signed_return_code=-1001, stdout="player don't exist!"), False),
            ("old-core", RemoteCoreError(message), True),
        )
        for case, error, needs_running_list in cases:
            with self.subTest(case=case):
                config = make_config(str(Path(self.config.console.metrics_db).with_name(f"{case}.sqlite3")))
                commands = FakeCommands(config)
                center = TaskCenter(commands=commands, config=config)
                old_actor = center.actors[NODE]
                self.addAsyncCleanup(old_actor.stop)
                center._record_stability_event(NODE, "reboot", 0, NOW)
                removal = center.prepare_config_update(replace(config, nodes=config.nodes[1:]))
                center.commit_config_update(removal)

                with (
                    patch.object(commands, "quit", side_effect=error),
                    patch.object(commands, "get_running_list", return_value=[]) as running_list,
                ):
                    await center.update_scheduler_config(config.scheduler, nodes=config.nodes, reconcile=False)
                    await center.reconcile_node_tombstones()

                if needs_running_list:
                    running_list.assert_awaited_once_with(core_id=old_actor.node.core_id)
                else:
                    running_list.assert_not_awaited()
                self.assertIsNone(old_actor.worker_task)
                self.assertNotIn(NODE, center.node_tombstones)
                self.assertIsNot(center.actors[NODE], old_actor)
                self.assertIsNot(center.nodes[NODE], old_actor.node)
                self.assertIs(center.actors[NODE].node, center.nodes[NODE])
                rows = center.metrics.list_recent_stability_events(since=NOW)
                self.assertEqual([row["event_type"] for row in rows], ["reboot", "reset"])

    async def test_unconfirmed_missing_tombstone_keeps_retrying_without_resaving(self) -> None:
        message = "command exited with exit code -1001"
        cases = (
            ("disconnect", RemoteCoreError("core disconnected"), None),
            ("offline", None, []),
            ("invalid-result", None, False),
            ("invalid-index", None, ["invalid"]),
            ("still-running", None, ["1"]),
        )
        for case, lookup_error, running in cases:
            with self.subTest(case=case):
                config = make_config(str(Path(self.config.console.metrics_db).with_name(f"{case}.sqlite3")))
                commands = FakeCommands(config)
                center = TaskCenter(commands=commands, config=config)
                actor = center.actors[NODE]
                self.addAsyncCleanup(actor.stop)
                next_config = replace(config, nodes=() if case == "disconnect" else config.nodes[1:])
                center.commit_config_update(center.prepare_config_update(next_config))
                original_quit = commands.quit

                async def quit_node(index, *, core_id):
                    if index == actor.node.node_id:
                        raise RemoteCoreError(message)
                    return await original_quit(index, core_id=core_id)

                if case == "offline":
                    commands.registry = SimpleNamespace(connections={})
                with (
                    patch.object(commands, "quit", side_effect=quit_node),
                    patch.object(commands, "get_running_list", return_value=running, side_effect=lookup_error) as running_list,
                    patch.object(center, "_save_runtime_snapshot", wraps=center._save_runtime_snapshot) as save,
                ):
                    await center.reconcile_node_tombstones()
                    self.assertEqual(save.call_count, 2 if case == "disconnect" else 1)
                    save.reset_mock()
                    await center.reconcile_node_tombstones()
                    save.assert_not_called()

                if case == "offline":
                    running_list.assert_not_awaited()
                else:
                    self.assertEqual(running_list.await_count, 2)
                    running_list.assert_awaited_with(core_id=actor.node.core_id)
                self.assertIs(center.actors[NODE], actor)
                tombstone = center.node_tombstones[NODE]
                self.assertTrue(tombstone.requires_quit)
                self.assertEqual((tombstone.attempts, tombstone.last_error), (2, message))
                self.assertEqual(center.stability.evaluate(NODE, now=NOW).errors_24h, 0)
                rows = center.metrics.list_recent_stability_events(since=NOW)
                self.assertEqual(
                    [(row["node_key"], row["event_type"]) for row in rows],
                    [("default:2", "reset")] if case == "disconnect" else [],
                )

    async def test_restart_rebuilds_observation_when_escalation_depends_on_events_older_than_24h(self) -> None:
        center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        for hours, kind in ((0, "error"), (0, "error"), (4, "error"), (20, "reboot"), (25, "clean_success")):
            center._record_stability_event(NODE, kind, 0, NOW + timedelta(hours=hours))

        now = NOW + timedelta(hours=25)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            restarted = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        live = center.stability.evaluate(NODE, now=now)
        cold = restarted.stability.evaluate(NODE, now=now)
        self.assertEqual((live.level, live.score, live.errors_24h), ("warning", 30, 1))
        self.assertEqual(cold, live)

    async def test_manual_reboot_is_isolated_from_stability_and_abnormal_reboot_metrics(self) -> None:
        commands = FakeCommands(self.config)
        center = TaskCenter(commands=commands, config=self.config)
        node = center.nodes[NODE]
        actor = center.actors[NODE]
        self.addAsyncCleanup(actor.stop)
        window = center.get_active_window(NOW)
        assert window is not None
        plan = center._resolve_run_plan(node, window.mode, window, now=NOW)
        assert plan is not None
        deadline = NOW + timedelta(minutes=30)

        self.assertTrue(await center._run_node(node, deadline, plan=plan))
        for _ in range(4):
            await center.reboot_node(node.index)
        await asyncio.to_thread(flush_sqlite_background_writes)

        card = center.get_node(node.index)
        self.assertEqual(node.current_reboot_count, 0)
        self.assertEqual(node.health_status, "healthy")
        self.assertEqual((card["health"], card["attention_level"], card["attention_reasons"]), ("healthy", "active", []))
        self.assertFalse(card["has_clearable_anomaly"])
        self.assertEqual(center.metrics.get_node_daily(NODE).reboot_count, 0)
        self.assertEqual(center.metrics.list_recent_stability_events(since=NOW - timedelta(hours=24)), [])
        self.assertEqual(center.get_dashboard_status()["anomaly_ranking"], [])
        self.assertEqual(center.get_dashboard_status()["summary"]["total_reboots"], 0)
        self.assertTrue(all(item["reboot_count"] == 0 for item in center.get_dashboard_status()["reboot_ranking"]))

        # Scheduler/automatic reboot still counts toward stability and daily reboot metrics.
        self.assertTrue(await center._reboot_node(node, event_source="scheduler", reason="detection_reboot"))
        await asyncio.to_thread(flush_sqlite_background_writes)
        self.assertEqual(node.current_reboot_count, 1)
        self.assertEqual(center.metrics.get_node_daily(NODE).reboot_count, 1)
        rows = center.metrics.list_recent_stability_events(since=NOW - timedelta(hours=24))
        self.assertEqual([(row["event_type"], row["current_reboot_count"]) for row in rows], [("reboot", 1)])

    async def test_rolling_critical_reason_precedes_minor_realtime_warning(self) -> None:
        center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        node = center.nodes[NODE]
        node.screenshot_warn = 1
        for _ in range(3):
            center._record_stability_event(NODE, "error", 0, NOW)

        card = center.get_node(1)
        self.assertEqual(card["attention_level"], "critical")
        self.assertEqual(card["attention_reasons"], ["近6小时执行错误 3 次", "卡死警告分 1"])
        node.need_reboot = True
        self.assertEqual(center.get_node(1)["attention_reasons"][0], "等待重启")


class NodeStabilityApiTests(unittest.TestCase):
    def test_restart_preserves_idle_anomaly_and_ranks_only_abnormal_nodes(self) -> None:
        api.read_snapshot_cache.invalidate()
        self.addCleanup(api.read_snapshot_cache.invalidate)
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW)),
            patch("ldplayer2_core.metrics.datetime", frozen_datetime(NOW)),
            patch.object(api, "active_auth_tokens", set()),
            patch.object(api, "login_attempts", {}),
        ):
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            store = DailyMetricsStore(config.console.metrics_db)
            for minutes in (30, 20, 10):
                store.record_stability_event(NODE, "reboot", when=NOW - timedelta(minutes=minutes))
            # Daily counters alone must not send the comparison node to the anomaly ranking.
            for _ in range(6):
                store.record_reboot("default:2", when=NOW)
            center = TaskCenter(commands=FakeCommands(config), config=config)
            with patch.object(api, "task_center", center), closing(TestClient(api.app)) as client:
                headers = auth_headers(client)
                nodes = client.get("/nodes", headers=headers)
                dashboard = client.get("/dashboard/status", headers=headers)
                self.assertEqual(nodes.status_code, 200, nodes.text)
                self.assertEqual(dashboard.status_code, 200, dashboard.text)
                for payload in (nodes.json(), dashboard.json()):
                    cards = {node["node_key"]: node for node in payload["nodes"]}
                    self.assertTrue(all(card["core_online"] for card in cards.values()))
                    self.assertEqual(cards["default:2"]["daily_metrics"]["reboot_count"], 6)
                    self.assertEqual(
                        [(cards[key]["state"], cards[key]["health"], cards[key]["attention_level"]) for key in (NODE, "default:2")],
                        [("idle", "warning", "warning"), ("idle", "idle", "normal")],
                    )
                ranking = dashboard.json()["anomaly_ranking"]
                self.assertEqual([entry["node_key"] for entry in ranking], [NODE])
                self.assertEqual(ranking[0]["attention_reasons"], ["近6小时重启 3 次"])

    def test_acknowledge_alerts_clears_history_preserves_live_faults_and_persists_across_restart(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        api.read_snapshot_cache.invalidate()
        self.addCleanup(api.read_snapshot_cache.invalidate)
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch("ldplayer2_core.task_center.datetime", frozen_datetime(NOW)),
            patch("ldplayer2_core.metrics.datetime", frozen_datetime(NOW)),
            patch.object(api, "active_auth_tokens", set()),
            patch.object(api, "login_attempts", {}),
        ):
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            store = DailyMetricsStore(config.console.metrics_db)
            ops_events = OperationalEventStore(config.console.metrics_db)
            for minutes in (30, 20, 10):
                store.record_stability_event(NODE, "reboot", when=NOW - timedelta(minutes=minutes))
                store.record_stability_event("default:2", "error", when=NOW - timedelta(minutes=minutes))
            ops_events.record(
                category="scheduler",
                action="core_mass_drop_detected",
                severity="critical",
                core_id="default",
                message="Core default 集中掉线",
                payload={
                    "core_id": "default",
                    "suddenly_missing": 6,
                    "logical_running": 10,
                    "node_keys": [NODE, "default:2"],
                },
            )

            center = TaskCenter(commands=FakeCommands(config), config=config)
            center.nodes[NODE].status = True
            center.nodes[NODE].current_reboot_count = 2
            center.nodes[NODE].health_status = "warning"
            # Give default:2 both historical errors and a real live fault + fuse backoff.
            center.nodes["default:2"].screenshot_warn = 2
            center.nodes["default:2"].core_auto_reboot_count = 2
            center.nodes["default:2"].core_auto_reboot_fuse_count = 1
            center.nodes["default:2"].core_auto_reboot_backoff_until = NOW + timedelta(minutes=5)
            # Inject burst alert events matching 4 unique node keys? Use 2-node config, so check burst_ack_before directly + via _recent_burst_events.
            center._recent_burst_events.append((NOW - timedelta(minutes=2), "default", NODE, "stuck_rule", "reboot"))

            with (
                patch.object(api, "task_center", center),
                patch.object(api, "operational_events", ops_events),
                closing(TestClient(api.app)) as client,
            ):
                headers = auth_headers(client)
                before = client.get("/dashboard/status", headers=headers).json()
                self.assertEqual(before["recent_mass_drops"]["total_count"], 1)
                cards_before = {item["node_key"]: item for item in before["nodes"]}
                self.assertTrue(cards_before[NODE]["has_clearable_anomaly"])
                self.assertTrue(cards_before["default:2"]["has_clearable_anomaly"])

                # 1. Single-node ack clears only default:1 and reports remaining_realtime_abnormal=0 for target node.
                single = client.post(
                    "/dashboard/alerts/acknowledge",
                    headers=headers,
                    json={"scope": "node", "core_id": "default", "node_id": 1},
                )
                self.assertEqual(single.status_code, 200, single.text)
                single_body = single.json()
                self.assertEqual(single_body["scope"], "node")
                self.assertEqual(single_body["cleared_nodes"], 1)
                self.assertEqual(single_body["remaining_realtime_abnormal"], 0)
                self.assertEqual(center.nodes[NODE].current_reboot_count, 0)
                self.assertEqual(center.nodes[NODE].health_status, "healthy")
                self.assertFalse(center.get_node(1)["has_clearable_anomaly"])
                # default:2 and mass drops are untouched by single-node ack.
                self.assertTrue(center.get_node(2)["has_clearable_anomaly"])
                self.assertEqual(client.get("/dashboard/status", headers=headers).json()["recent_mass_drops"]["total_count"], 1)

                # 2. Global ack clears default:2 history, burst buffer, and mass-drop card, while keeping live faults & fuse state.
                global_resp = client.post(
                    "/dashboard/alerts/acknowledge",
                    headers=headers,
                    json={"scope": "all"},
                )
                self.assertEqual(global_resp.status_code, 200, global_resp.text)
                global_body = global_resp.json()
                self.assertEqual(global_body["cleared_nodes"], 1)
                self.assertEqual(global_body["cleared_mass_drops"], 1)
                self.assertEqual(global_body["remaining_realtime_abnormal"], 1)
                self.assertEqual(center.nodes["default:2"].core_auto_reboot_count, 2)
                self.assertEqual(center.nodes["default:2"].core_auto_reboot_backoff_until, NOW + timedelta(minutes=5))
                self.assertEqual(len(center._recent_burst_events), 0)

                after = client.get("/dashboard/status", headers=headers).json()
                self.assertEqual(after["recent_mass_drops"]["total_count"], 0)
                self.assertEqual(after["recent_mass_drops"]["cores"], [])
                cards_after = {item["node_key"]: item for item in after["nodes"]}
                self.assertEqual(cards_after[NODE]["attention_level"], "active")
                self.assertEqual(cards_after["default:2"]["attention_level"], "critical")
                self.assertFalse(cards_after["default:2"]["has_clearable_anomaly"])
                # Operational events audit history is preserved.
                retained_events, retained_total = ops_events.list_and_count(actions=("core_mass_drop_detected",))
                self.assertGreaterEqual(retained_total, 1)
                self.assertGreaterEqual(len(retained_events), 1)

                # 3. Restarting TaskCenter preserves both stability resets and mass-drop/burst watermarks.
                restarted = TaskCenter(commands=FakeCommands(config), config=config)
                self.assertEqual(restarted.get_node(1)["attention_level"], "normal")
                self.assertEqual(restarted.get_node(2)["attention_level"], "normal")
                self.assertEqual(restarted.mass_drop_ack_event_id, center.mass_drop_ack_event_id)
                self.assertEqual(restarted._burst_ack_before, NOW)

                # 4. New mass drop recorded after acknowledgement surfaces immediately.
                ops_events.record(
                    category="scheduler",
                    action="core_mass_drop_detected",
                    severity="critical",
                    core_id="default",
                    message="Core default 新一波集中掉线",
                    payload={"core_id": "default", "suddenly_missing": 5, "logical_running": 8, "node_keys": [NODE]},
                )
                api.read_snapshot_cache.invalidate()
                resurfaced = client.get("/dashboard/status", headers=headers).json()
                self.assertEqual(resurfaced["recent_mass_drops"]["total_count"], 1)
