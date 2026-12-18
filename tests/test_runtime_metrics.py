from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config import Mode, ModeSequenceStep, SchedulePlan, ScheduleWindow, SchedulerConfig, SchedulerMode
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, fast_node_sleep, frozen_datetime, make_config, today_at_noon


def runtime_context(**overrides: object) -> dict[str, object]:
    context: dict[str, object] = {
        "node_key": "default:1",
        "plan_id": "main",
        "plan_name": "Main",
        "mode_id": "Run",
        "cycle": 1,
        "priority": "normal",
        "require_success": True,
        "death_minutes": 30,
    }
    context.update(overrides)
    return context


def first_group(response: dict[str, object]) -> dict[str, object]:
    groups = response["groups"]
    assert isinstance(groups, list)
    if not groups:
        raise AssertionError("expected at least one runtime metrics group")
    return groups[0]


class RuntimeMetricsStoreTests(unittest.TestCase):
    def test_migrates_legacy_table_once_and_keeps_same_day_success_buckets_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "metrics.sqlite3"
            with sqlite3.connect(path) as conn:
                conn.execute("""
                    CREATE TABLE runtime_mode_metrics (
                        day TEXT NOT NULL, node_key TEXT NOT NULL, plan_id TEXT NOT NULL, plan_name TEXT NOT NULL,
                        mode_id TEXT NOT NULL, cycle INTEGER NOT NULL, priority TEXT NOT NULL, require_success INTEGER NOT NULL,
                        death_minutes INTEGER NOT NULL, success_count INTEGER NOT NULL, success_run_seconds INTEGER NOT NULL,
                        timeout_count INTEGER NOT NULL, error_count INTEGER NOT NULL, last_outcome TEXT, last_outcome_time TEXT,
                        PRIMARY KEY (day, node_key, plan_id, mode_id, cycle)
                    )""")
                legacy = ("2026-05-30", "default:9", "main", "Legacy", "Run", 3, "quick", 0,
                          12, 2, 777, 3, 4, "error", "2026-05-30T12:00:00")
                conn.execute("INSERT INTO runtime_mode_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", legacy)
                conn.execute("CREATE INDEX idx_runtime_mode_metrics_node_cycle_day ON runtime_mode_metrics(node_key, plan_id, mode_id, cycle, day)")
            conn.close()
            for _ in range(2):
                store = DailyMetricsStore(path)
                with store._connect() as conn:
                    migrated = conn.execute("SELECT * FROM runtime_mode_metrics").fetchall()
                    self.assertEqual([tuple(row) for row in migrated], [legacy])
                    primary_key = sorted((row["pk"], row["name"]) for row in conn.execute(
                        "PRAGMA table_info(runtime_mode_metrics)"
                    ) if row["pk"])
                    self.assertEqual([name for _, name in primary_key], [
                        "day", "node_key", "plan_id", "mode_id", "cycle", "require_success",
                    ])
                    indexes = {row["name"] for row in conn.execute("PRAGMA index_list(runtime_mode_metrics)")}
                    self.assertIn("idx_runtime_mode_metrics_node_cycle_day", indexes)
                    self.assertIn("idx_runtime_mode_metrics_success_day_group", indexes)

            when = datetime(2026, 5, 30, 13)
            for required, outcome, seconds in ((True, "success", 120), (False, "timeout", 0), (True, "success", 180)):
                store.record_runtime_outcome(**runtime_context(require_success=required), outcome=outcome, run_seconds=seconds, when=when)
            group = first_group(store.get_runtime_metrics(range_name="day", day="2026-05-30"))
            self.assertEqual((group["success_count"], group["avg_success_seconds"], group["timeout_count"]), (2, 150, 0))
            with store._connect() as conn:
                rows = conn.execute("""
                    SELECT require_success, success_count, success_run_seconds, timeout_count
                    FROM runtime_mode_metrics WHERE node_key = 'default:1' ORDER BY require_success
                """).fetchall()
            self.assertEqual([tuple(row) for row in rows], [(0, 0, 0, 1), (1, 2, 300, 0)])

    def test_completion_requires_matching_outcome_in_the_same_bucket_and_occurrence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            start = datetime(2026, 5, 30, 13)
            end = start + timedelta(hours=1)
            criteria = dict(node_key="default:1", plan_id="main", mode_id="Run", cycle=1,
                            window_start_dt=start, window_end_dt=end)
            store.record_runtime_outcome(**runtime_context(), outcome="success", when=start - timedelta(seconds=1))
            store.record_runtime_outcome(**runtime_context(require_success=False), outcome="timeout", when=start)
            self.assertFalse(store.has_completed_runtime_cycle(**criteria, require_success=True))
            self.assertTrue(store.has_completed_runtime_cycle(**criteria, require_success=False))
            store.record_runtime_outcome(**runtime_context(), outcome="error", when=start)
            self.assertFalse(store.has_completed_runtime_cycle(**criteria, require_success=True))
            store.record_runtime_outcome(**runtime_context(), outcome="success", when=end)
            self.assertFalse(store.has_completed_runtime_cycle(**criteria, require_success=True))
            store.record_runtime_outcome(**runtime_context(), outcome="success", when=end - timedelta(seconds=1))
            self.assertTrue(store.has_completed_runtime_cycle(**criteria, require_success=True))

    def test_success_average_uses_only_successful_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            when = datetime(2026, 5, 30, 12, 0)
            store.record_runtime_outcome(**runtime_context(), outcome="success", run_seconds=120, when=when)
            store.record_runtime_outcome(**runtime_context(), outcome="success", run_seconds=180, when=when)
            store.record_runtime_outcome(**runtime_context(), outcome="timeout", run_seconds=999, when=when)
            store.record_runtime_outcome(**runtime_context(), outcome="error", run_seconds=888, when=when)

            metrics = store.get_runtime_metrics(range_name="day", day="2026-05-30")

        group = first_group(metrics)
        self.assertEqual(group["success_count"], 2)
        self.assertEqual(group["success_run_seconds"], 300)
        self.assertEqual(group["avg_success_seconds"], 150)
        self.assertEqual(group["timeout_count"], 1)
        self.assertEqual(group["error_count"], 1)
        node = group["nodes"][0]
        self.assertEqual(node["node_key"], "default:1")
        self.assertEqual(node["avg_success_seconds"], 150)

    def test_time_ranges_cover_day_7d_month_and_all(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            samples = [
                ("2026-04-30", 10),
                ("2026-05-01", 20),
                ("2026-05-23", 30),
                ("2026-05-24", 40),
                ("2026-05-30", 50),
            ]
            for day, seconds in samples:
                store.record_runtime_outcome(
                    **runtime_context(),
                    outcome="success",
                    run_seconds=seconds,
                    when=datetime.fromisoformat(f"{day}T12:00:00"),
                )

            day_metrics = store.get_runtime_metrics(range_name="day", day="2026-05-30")
            seven_day_metrics = store.get_runtime_metrics(range_name="7d", day="2026-05-30")
            month_metrics = store.get_runtime_metrics(range_name="month", month="2026-05")
            all_metrics = store.get_runtime_metrics(range_name="all")

        self.assertEqual(first_group(day_metrics)["success_run_seconds"], 50)
        self.assertEqual(first_group(seven_day_metrics)["success_run_seconds"], 90)
        self.assertEqual(first_group(month_metrics)["success_run_seconds"], 140)
        self.assertEqual(first_group(all_metrics)["success_run_seconds"], 150)
        self.assertEqual(seven_day_metrics["start_day"], "2026-05-24")
        self.assertEqual(seven_day_metrics["end_day"], "2026-05-30")
        self.assertEqual(all_metrics["start_day"], "2026-04-30")
        self.assertEqual(all_metrics["end_day"], "2026-05-30")

    def test_runtime_metric_rows_are_sql_aggregated_before_python_grouping(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            for offset in range(10):
                store.record_runtime_outcome(
                    **runtime_context(),
                    outcome="success",
                    run_seconds=60 + offset,
                    when=datetime.fromisoformat(f"2026-05-{offset + 1:02d}T12:00:00"),
                )

            with store._connect() as conn:
                rows = store._runtime_metric_rows(conn, None, None)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["success_count"], 10)
        self.assertEqual(rows[0]["sample_days"], 10)

    def test_daily_average_counts_use_sample_days_not_calendar_days(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            store.record_runtime_outcome(
                **runtime_context(),
                outcome="success",
                run_seconds=120,
                when=datetime.fromisoformat("2026-05-24T12:00:00"),
            )
            store.record_runtime_outcome(
                **runtime_context(),
                outcome="timeout",
                when=datetime.fromisoformat("2026-05-24T12:05:00"),
            )
            store.record_runtime_outcome(
                **runtime_context(),
                outcome="error",
                when=datetime.fromisoformat("2026-05-24T12:10:00"),
            )
            store.record_runtime_outcome(
                **runtime_context(),
                outcome="success",
                run_seconds=180,
                when=datetime.fromisoformat("2026-05-30T12:00:00"),
            )
            for minute in (5, 6, 7):
                store.record_runtime_outcome(
                    **runtime_context(),
                    outcome="timeout",
                    when=datetime.fromisoformat(f"2026-05-30T12:{minute:02d}:00"),
                )
            store.record_runtime_outcome(
                **runtime_context(),
                outcome="error",
                when=datetime.fromisoformat("2026-05-30T12:10:00"),
            )
            for minute in (11, 12):
                store.record_runtime_outcome(
                    **runtime_context(node_key="default:2"),
                    outcome="timeout",
                    when=datetime.fromisoformat(f"2026-05-30T12:{minute:02d}:00"),
                )

            metrics = store.get_runtime_metrics(range_name="7d", day="2026-05-30")

        self.assertEqual(metrics["summary"]["sample_days"], 2)
        self.assertEqual(metrics["summary"]["success_count"], 2)
        self.assertEqual(metrics["summary"]["timeout_count"], 6)
        self.assertEqual(metrics["summary"]["error_count"], 2)
        self.assertEqual(metrics["summary"]["avg_daily_success_count"], 1.0)
        self.assertEqual(metrics["summary"]["avg_daily_timeout_count"], 3.0)
        self.assertEqual(metrics["summary"]["avg_daily_error_count"], 1.0)
        group = first_group(metrics)
        self.assertEqual(group["sample_days"], 2)
        self.assertEqual(group["avg_success_seconds"], 150)
        self.assertEqual(group["avg_daily_success_count"], 1.0)
        self.assertEqual(group["avg_daily_timeout_count"], 3.0)
        self.assertEqual(group["avg_daily_error_count"], 1.0)
        nodes = {node["node_key"]: node for node in group["nodes"]}
        self.assertEqual(nodes["default:1"]["sample_days"], 2)
        self.assertEqual(nodes["default:1"]["avg_daily_timeout_count"], 2.0)
        self.assertEqual(nodes["default:1"]["avg_daily_error_count"], 1.0)
        self.assertEqual(nodes["default:2"]["sample_days"], 1)
        self.assertEqual(nodes["default:2"]["avg_daily_timeout_count"], 2.0)
        self.assertEqual(nodes["default:2"]["avg_daily_error_count"], 0.0)

    def test_average_is_null_when_only_timeout_or_error_exists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            when = datetime(2026, 5, 30, 12, 0)
            store.record_runtime_outcome(**runtime_context(), outcome="timeout", run_seconds=100, when=when)
            store.record_runtime_outcome(**runtime_context(), outcome="error", run_seconds=100, when=when)

            metrics = store.get_runtime_metrics(range_name="day", day="2026-05-30")

        group = first_group(metrics)
        self.assertEqual(group["success_count"], 0)
        self.assertIsNone(group["avg_success_seconds"])
        self.assertEqual(group["timeout_count"], 1)
        self.assertEqual(group["error_count"], 1)

    def test_expected_timeout_rows_are_hidden_from_runtime_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            when = datetime(2026, 5, 30, 12, 0)
            store.record_runtime_outcome(
                **runtime_context(priority="quick", require_success=False, death_minutes=11),
                outcome="timeout",
                run_seconds=660,
                when=when,
            )
            store.record_runtime_outcome(
                **runtime_context(cycle=2, death_minutes=110),
                outcome="success",
                run_seconds=6000,
                when=when,
            )

            metrics = store.get_runtime_metrics(range_name="day", day="2026-05-30")

        self.assertEqual(metrics["summary"]["timeout_count"], 0)
        self.assertEqual([group["cycle"] for group in metrics["groups"]], [2])

    def test_daily_metrics_keep_real_timeout_when_expected_timeout_also_exists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            when = datetime(2026, 5, 30, 12, 0)
            for cycle, require_success in ((1, False), (2, True)):
                store.record_quit_with_runtime_outcome(
                    index="default:1",
                    run_seconds=660,
                    daily_outcome="timeout" if require_success else None,
                    runtime_context=runtime_context(cycle=cycle, require_success=require_success),
                    runtime_outcome="timeout",
                    when=when,
                )

            daily = store.get_node_daily("default:1", day="2026-05-30")
            all_daily = store.get_daily(day="2026-05-30")

        self.assertEqual(daily.timeout_count, 1)
        self.assertEqual(all_daily["default:1"].timeout_count, 1)


class TaskCenterRuntimeMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(fast_node_sleep())
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config = make_config(str(Path(self.temp_dir.name) / "metrics.sqlite3"))
        self.task_centers: list[TaskCenter] = []

    async def asyncTearDown(self) -> None:
        for task_center in self.task_centers:
            for actor in task_center.actors.values():
                task = actor.worker_task
                if task is None:
                    continue
                if task.done():
                    try:
                        task.result()
                    except Exception:
                        pass
                else:
                    await actor.stop()
        await asyncio.to_thread(flush_sqlite_background_writes)
        self.temp_dir.cleanup()

    def make_task_center(self, commands: FakeCommands, config: object | None = None) -> TaskCenter:
        task_center = TaskCenter(commands=commands, config=config or self.config)
        self.task_centers.append(task_center)
        return task_center

    async def test_scheduled_success_records_mode_cycle_average_sample(self) -> None:
        commands = FakeCommands(self.config)
        task_center = self.make_task_center(commands)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        node.start_times = (datetime.now() - timedelta(seconds=123)).timestamp()
        node.need_quit = True
        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        group = first_group(metrics)
        self.assertEqual(group["plan_id"], "main")
        self.assertEqual(group["mode_id"], "Run")
        self.assertEqual(group["cycle"], 1)
        self.assertEqual(group["success_count"], 1)
        self.assertGreaterEqual(group["success_run_seconds"], 120)
        self.assertEqual(group["timeout_count"], 0)

    async def test_scheduled_timeout_counts_without_success_seconds(self) -> None:
        commands = FakeCommands(self.config)
        task_center = self.make_task_center(commands)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        node.start_times = (datetime.now() - timedelta(seconds=300)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        group = first_group(metrics)
        self.assertEqual(group["success_count"], 0)
        self.assertEqual(group["success_run_seconds"], 0)
        self.assertIsNone(group["avg_success_seconds"])
        self.assertEqual(group["timeout_count"], 1)

    async def test_overdue_attention_waits_one_scheduler_cycle_plus_buffer(self) -> None:
        config = replace(self.config, runtime=replace(self.config.runtime, loop_interval_seconds=15))
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()

        node.death_time = datetime.now() - timedelta(seconds=10)
        rendered = task_center.list_nodes()[0]
        self.assertNotIn("已超过计划结束时间", rendered["attention_reasons"])
        self.assertNotIn("距离计划结束不足 10 分钟", rendered["attention_reasons"])

        node.death_time = datetime.now() - timedelta(seconds=30)
        rendered = task_center.list_nodes()[0]
        self.assertIn("已超过计划结束时间", rendered["attention_reasons"])

    async def test_transient_core_disconnect_is_buffered_before_attention(self) -> None:
        commands = FakeCommands(self.config)
        task_center = self.make_task_center(commands)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        actor = task_center._actor_for(node.key)
        actor.last_error = "core is not connected: default"
        actor.last_error_time = datetime.now()
        actor.connection_error_day = datetime.now().date().isoformat()
        actor.connection_error_count = 1

        rendered = task_center.list_nodes()[0]

        self.assertEqual(rendered["attention_score"], 0)
        self.assertEqual(rendered["attention_reasons"], [])
        self.assertEqual(rendered["attention_level"], "active")

    async def test_repeated_core_disconnect_enters_attention(self) -> None:
        commands = FakeCommands(self.config)
        task_center = self.make_task_center(commands)
        node = task_center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        actor = task_center._actor_for(node.key)
        actor.last_error = "core is not connected: default"
        actor.last_error_time = datetime.now()
        actor.connection_error_day = datetime.now().date().isoformat()
        actor.connection_error_count = 2

        rendered = task_center.list_nodes()[0]

        self.assertGreaterEqual(rendered["attention_score"], 80)
        self.assertIn("最近断联 2 次", rendered["attention_reasons"])
        self.assertEqual(rendered["attention_level"], "critical")

    async def test_expected_timeout_advances_next_scheduler_cycle(self) -> None:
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
        config = replace(self.config, scheduler=scheduler, nodes=(self.config.nodes[0],))
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        self.assertEqual(node.run_cycle, 1)
        node.start_times = (datetime.now() - timedelta(seconds=660)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))

        self.assertTrue(
            task_center.metrics.has_runtime_outcome(
                node_key="default:1",
                plan_id="main",
                mode_id="Run_PIG",
                cycle=1,
            )
        )
        rendered = task_center.list_nodes()[0]
        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(rendered["daily_metrics"]["timeout_count"], 0)
        self.assertNotIn("今日超时", rendered["attention_reasons"])
        self.assertEqual(metrics["groups"], [])

        await task_center.launch((window,))

        self.assertTrue(node.status)
        self.assertEqual(node.run_cycle, 2)
        self.assertEqual(node.run_death_minutes, 110)
        rendered = task_center.list_nodes()[0]
        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(rendered["daily_metrics"]["timeout_count"], 0)
        self.assertEqual(metrics["groups"], [])

    async def test_expected_timeout_after_mode_update_detaches_runtime_context(self) -> None:
        mode = self.config.scheduler.modes["Run"]
        original_step = replace(mode.sequence[0], require_success=False)
        scheduler = replace(self.config.scheduler, modes={"Run": replace(mode, sequence=(original_step,))})
        config = replace(self.config, scheduler=scheduler, nodes=(self.config.nodes[0],))
        task_center = self.make_task_center(FakeCommands(config), config=config)
        now = today_at_noon()
        window = task_center.get_active_window(now)
        assert window is not None
        task_center.current_windows = (window,)
        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        self.assertTrue(node.status)
        self.assertIsNotNone(node.runtime_metric_context())

        await task_center.update_scheduler_config(self.config.scheduler, reconcile=False)
        await task_center.actors[node.key].queue.join()
        self.assertIsNone(node.runtime_metric_context())
        self.assertIs(node.run_require_success, False)
        window = task_center.get_active_window(now)
        assert window is not None
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))

        self.assertFalse(node.status)
        daily = task_center.metrics.get_node_daily(node.key)
        self.assertEqual((daily.quit_count, daily.timeout_count), (1, 0))
        self.assertEqual(task_center.metrics.list_recent_stability_events(since=now - timedelta(days=1)), [])

    async def test_required_success_timeout_retries_same_scheduler_cycle(self) -> None:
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
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        node.start_times = (datetime.now() - timedelta(seconds=660)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))
        await task_center.launch((window,))
        self.assertEqual(node.run_cycle, 2)
        self.assertEqual(node.run_death_minutes, 110)

        node.start_times = (datetime.now() - timedelta(seconds=6600)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))
        await task_center.launch((window,))

        self.assertTrue(node.status)
        self.assertEqual(node.run_cycle, 2)
        self.assertEqual(node.run_death_minutes, 110)

    async def test_required_success_advances_after_successful_retry(self) -> None:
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
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        node.start_times = (datetime.now() - timedelta(seconds=660)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))
        await task_center.launch((window,))
        node.need_quit = True
        await task_center.status_check((window,))
        node.last_end_time = datetime.now() - timedelta(minutes=91)
        await task_center.launch((window,))

        self.assertTrue(node.status)
        self.assertEqual(node.run_cycle, 3)
        self.assertEqual(node.run_death_minutes, 40)

    async def test_failed_required_cycle_retries_after_unattempted_same_cycle_nodes(self) -> None:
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
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.current_windows = (window,)
        task_center.current_window = window
        task_center.current_window_keys = (window.key,)

        await task_center.launch((window,))
        first = task_center.nodes["default:1"]
        first.start_times = (datetime.now() - timedelta(seconds=660)).timestamp()
        first.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))
        await task_center.launch((window,))
        second = task_center.nodes["default:2"]
        self.assertEqual(second.run_cycle, 1)
        second.start_times = (datetime.now() - timedelta(seconds=660)).timestamp()
        second.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))
        await task_center.launch((window,))
        self.assertEqual(first.run_cycle, 2)
        first.start_times = (datetime.now() - timedelta(seconds=6600)).timestamp()
        first.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))

        candidate = task_center._select_next_launch_candidate((window,))

        self.assertIsNotNone(candidate)
        assert candidate is not None
        self.assertEqual(candidate.node.key, "default:2")
        self.assertEqual(candidate.plan.cycle, 2)

    async def test_quick_required_timeouts_share_one_slot_in_retry_fifo_order(self) -> None:
        mode = replace(self.config.scheduler.modes["Run"], sequence=(
            ModeSequenceStep(cycle=1, priority="quick", require_success=True, death_minutes=5),
        ))
        config = replace(self.config, scheduler=replace(self.config.scheduler, modes={"Run": mode}),
                         runtime=replace(self.config.runtime, max_running_nodes=1))
        commands = FakeCommands(config)
        center = self.make_task_center(commands, config)
        now = today_at_noon()
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
            windows = center.get_active_windows()
            center._set_active_windows(windows)
            for expected in (1, 2, 1, 2, 1, 2):
                await center.launch(windows)
                self.assertEqual(commands.running, {("default", expected)})
                center.nodes[f"default:{expected}"].death_time = now - timedelta(seconds=1)
                await center.status_check(windows)
                self.assertFalse(commands.running)
        self.assertEqual([idx for action, _, idx in commands.calls if action == "launch"], [1, 2, 1, 2, 1, 2])

    async def test_gapped_sequence_starts_at_first_configured_cycle_and_advances_across_restart(self) -> None:
        for cycles in ((1, 3), (3,)):
            for repeat in (False, True):
                with self.subTest(cycles=cycles, repeat=repeat):
                    mode = replace(self.config.scheduler.modes["Run"], repeat_last_cycle=repeat, sequence=tuple(
                        ModeSequenceStep(cycle=cycle, priority="normal", require_success=False, death_minutes=5)
                        for cycle in cycles
                    ))
                    config = replace(
                        self.config, nodes=self.config.nodes[:1], scheduler=replace(self.config.scheduler, modes={"Run": mode}),
                        console=replace(self.config.console, metrics_db=str(Path(self.temp_dir.name) / f"gap-{cycles}-{repeat}.db")),
                    )
                    commands = FakeCommands(config)
                    now = today_at_noon()
                    with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                        center = self.make_task_center(commands, config)
                        windows = center.get_active_windows()
                        center._set_active_windows(windows)
                        for cycle in cycles:
                            await center.launch(windows)
                            node = center.nodes["default:1"]
                            self.assertTrue(node.status)
                            self.assertEqual(node.run_cycle, cycle)
                            node.death_time = now - timedelta(seconds=1)
                            await center.status_check(windows)
                            center.runtime_store.save(center.build_runtime_snapshot("paused"))
                            center = self.make_task_center(commands, config)
                        await center.launch(windows)
                        node = center.nodes["default:1"]
                        self.assertEqual(node.status, repeat)
                        self.assertEqual(node.run_cycle, 3 if repeat else None)

    async def test_repeated_last_cycle_records_runtime_metrics_under_configured_cycle(self) -> None:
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
        commands = FakeCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None
        task_center.window_node_attempts = {window.key: {"default:1": 3}}

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        self.assertEqual(node.run_cycle, 3)
        self.assertEqual(task_center.window_node_attempts[window.key]["default:1"], 3)
        node.start_times = (datetime.now() - timedelta(seconds=2400)).timestamp()
        node.death_time = datetime.now() - timedelta(seconds=1)
        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        group = first_group(metrics)
        self.assertEqual(group["mode_id"], "Run_PIG")
        self.assertEqual(group["cycle"], 3)
        self.assertEqual(group["timeout_count"], 1)

    async def test_actor_error_counts_without_success_seconds(self) -> None:
        class FailingQuitCommands(FakeCommands):
            async def quit(self, index: int, core_id: str | None = None) -> str | None:
                raise RuntimeError("quit failed")

        commands = FailingQuitCommands(self.config)
        task_center = self.make_task_center(commands)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))
        node = task_center.nodes["default:1"]
        node.need_quit = True
        await task_center.status_check((window,))

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        group = first_group(metrics)
        self.assertEqual(group["success_count"], 0)
        self.assertEqual(group["success_run_seconds"], 0)
        self.assertEqual(group["error_count"], 1)
        self.assertTrue(node.status)

    async def test_launch_failure_does_not_block_other_scheduler_nodes(self) -> None:
        config = replace(self.config, runtime=replace(self.config.runtime, max_running_nodes=2))

        class FailingLaunchCommands(FakeCommands):
            async def launch(self, index: int, core_id: str | None = None) -> str | None:
                if index == 1:
                    raise RuntimeError("launch failed")
                return await super().launch(index, core_id=core_id)

        commands = FailingLaunchCommands(config)
        task_center = self.make_task_center(commands, config=config)
        window = task_center.get_active_window(today_at_noon())
        assert window is not None

        await task_center.launch((window,))

        self.assertFalse(task_center.nodes["default:1"].status)
        self.assertTrue(task_center.nodes["default:2"].status)
        self.assertIn(("launch", "default", 2), commands.calls)

    async def test_manual_runs_do_not_write_mode_cycle_metrics(self) -> None:
        commands = FakeCommands(self.config)
        task_center = self.make_task_center(commands)

        await task_center.launch_node(1)
        await task_center.quit_node(1, mode=Mode.Quit_Good)

        metrics = task_center.metrics.get_runtime_metrics(range_name="day")
        self.assertEqual(metrics["groups"], [])


class RuntimeMetricsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_runtime_metrics_endpoint_returns_task_center_payload(self) -> None:
        payload = {
            "range": "7d",
            "start_day": "2026-05-24",
            "end_day": "2026-05-30",
            "generated_at": "2026-05-30T12:00:00",
            "summary": {
                "sample_days": 2,
                "success_count": 2,
                "timeout_count": 1,
                "error_count": 0,
                "avg_daily_success_count": 1.0,
                "avg_daily_timeout_count": 0.5,
                "avg_daily_error_count": 0.0,
            },
            "groups": [
                {
                    "plan_id": "main",
                    "plan_name": "Main",
                    "mode_id": "Run",
                    "cycle": 1,
                    "priority": "normal",
                    "require_success": True,
                    "death_minutes": 30,
                    "success_count": 2,
                    "success_run_seconds": 300,
                    "avg_success_seconds": 150,
                    "timeout_count": 1,
                    "error_count": 0,
                    "sample_days": 2,
                    "avg_daily_success_count": 1.0,
                    "avg_daily_timeout_count": 0.5,
                    "avg_daily_error_count": 0.0,
                    "nodes": [],
                }
            ],
        }
        with patch.object(api.task_center, "get_runtime_metrics", return_value=payload) as get_runtime_metrics:
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                response = client.get("/metrics/runtime?range=7d&day=2026-05-30", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), payload)
        get_runtime_metrics.assert_called_once_with(range_name="7d", day="2026-05-30", month=None)

    def test_runtime_metrics_endpoint_supports_single_day_query_for_yesterday(self) -> None:
        payload = {
            "range": "day",
            "start_day": "2026-05-29",
            "end_day": "2026-05-29",
            "generated_at": "2026-05-30T12:00:00",
            "summary": {
                "sample_days": 1,
                "success_count": 1,
                "timeout_count": 0,
                "error_count": 0,
                "avg_daily_success_count": 1.0,
                "avg_daily_timeout_count": 0.0,
                "avg_daily_error_count": 0.0,
            },
            "groups": [],
        }
        with patch.object(api.task_center, "get_runtime_metrics", return_value=payload) as get_runtime_metrics:
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                response = client.get("/metrics/runtime?range=day&day=2026-05-29", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), payload)
        get_runtime_metrics.assert_called_once_with(range_name="day", day="2026-05-29", month=None)


if __name__ == "__main__":
    unittest.main()
