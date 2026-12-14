from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ldplayer2_core.actor import NodeActor
from ldplayer2_core.config import Mode
from ldplayer2_core.events import NodeEventType, NodeState
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, fast_node_sleep, make_config


def runtime_context() -> dict[str, object]:
    return {
        "node_key": "default:1",
        "plan_id": "main",
        "plan_name": "Main",
        "mode_id": "Run",
        "cycle": 1,
        "priority": "normal",
        "require_success": True,
        "death_minutes": 30,
    }


class FailingMetrics:
    @staticmethod
    def _fail() -> None:
        raise sqlite3.OperationalError("metrics database is read-only")

    def record_launch(self, *args: object, **kwargs: object) -> None:
        self._fail()

    def record_quit(self, *args: object, **kwargs: object) -> None:
        self._fail()

    def record_quit_with_runtime_outcome(self, *args: object, **kwargs: object) -> None:
        self._fail()

    def record_reboot(self, *args: object, **kwargs: object) -> None:
        self._fail()

    def record_runtime_outcome(self, *args: object, **kwargs: object) -> None:
        self._fail()


class NodeActorMetricsResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_launch_is_not_reclassified_when_metrics_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            node = EmulatorNode(core_id="default", index=1)
            actor = NodeActor(
                node=node,
                commands=commands,
                metrics=FailingMetrics(),  # type: ignore[arg-type]
                runtime=config.runtime,
            )
            try:
                result = await actor.ask(
                    NodeEventType.LAUNCH_REQUESTED,
                    death_time=datetime.now() + timedelta(minutes=30),
                    mode=Mode.Run,
                    **runtime_context(),
                )

                self.assertTrue(result.accepted)
                self.assertEqual(result.state, NodeState.RUNNING)
                self.assertTrue(node.status)
                self.assertIsNone(actor.last_error)
                self.assertIn(("launch", "default", 1), commands.calls)
            finally:
                await actor.stop()

    async def test_successful_quit_is_not_reclassified_when_atomic_metrics_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            commands.running.add(("default", 1))
            node = EmulatorNode(core_id="default", index=1)
            node.status = True
            node.start_times = (datetime.now() - timedelta(seconds=30)).timestamp()
            node.run_plan_id = "main"
            node.run_plan_name = "Main"
            node.run_mode_id = "Run"
            node.run_cycle = 1
            node.run_priority = "normal"
            node.run_require_success = True
            node.run_death_minutes = 30
            actor = NodeActor(
                node=node,
                commands=commands,
                metrics=FailingMetrics(),  # type: ignore[arg-type]
                runtime=config.runtime,
            )
            try:
                with fast_node_sleep():
                    result = await actor.ask(NodeEventType.QUIT_REQUESTED, mode=Mode.Quit_Good)

                self.assertTrue(result.accepted)
                self.assertEqual(result.state, NodeState.COOLDOWN)
                self.assertFalse(node.status)
                self.assertIsNone(actor.last_error)
                self.assertIn(("quit", "default", 1), commands.calls)
            finally:
                await actor.stop()

    async def test_successful_reboot_is_not_reclassified_when_metrics_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            commands.running.add(("default", 1))
            node = EmulatorNode(core_id="default", index=1)
            node.status = True
            node.start_times = datetime.now().timestamp()
            node.death_time = datetime.now() + timedelta(minutes=30)
            actor = NodeActor(
                node=node,
                commands=commands,
                metrics=FailingMetrics(),  # type: ignore[arg-type]
                runtime=config.runtime,
            )
            try:
                result = await actor.ask(NodeEventType.REBOOT_REQUESTED, mode=Mode.ReBoot)

                self.assertTrue(result.accepted)
                self.assertEqual(result.state, NodeState.RUNNING)
                self.assertTrue(node.status)
                self.assertIsNone(actor.last_error)
                self.assertIn(("reboot", "default", 1), commands.calls)
            finally:
                await actor.stop()


class DailyMetricsStoreResilienceTests(unittest.TestCase):
    def test_corrupt_database_is_quarantined_and_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "metrics.sqlite3"
            corrupt_bytes = b"this is not a sqlite database"
            db_path.write_bytes(corrupt_bytes)

            store = DailyMetricsStore(db_path)
            quarantined = list(db_path.parent.glob(f"{db_path.name}.corrupt-*"))
            store.record_launch("default:1", when=datetime(2026, 7, 26, 12, 0))

            self.assertEqual(len(quarantined), 1)
            self.assertEqual(quarantined[0].read_bytes(), corrupt_bytes)
            self.assertEqual(store.get_node_daily("default:1", "2026-07-26").launch_count, 1)
            health = store.health_snapshot()
            self.assertTrue(health["healthy"])
            self.assertEqual(health["corruption_recoveries"], 1)
            self.assertEqual(health["last_quarantined_file"], quarantined[0].name)

    def test_non_corruption_init_failure_does_not_quarantine_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "metrics.sqlite3"
            original_bytes = b"leave this file in place"
            db_path.write_bytes(original_bytes)

            with patch(
                "ldplayer2_core.metrics.SQLiteAccess.run",
                side_effect=sqlite3.OperationalError("unable to open database file"),
            ):
                with self.assertRaises(sqlite3.OperationalError):
                    DailyMetricsStore(db_path)

            self.assertEqual(db_path.read_bytes(), original_bytes)
            self.assertEqual(list(db_path.parent.glob(f"{db_path.name}.corrupt-*")), [])

    def test_failed_write_enters_observable_degraded_state_and_later_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            with patch.object(
                store._sqlite,
                "run",
                side_effect=sqlite3.OperationalError("attempt to write a readonly database"),
            ):
                store.record_launch("default:1")

            degraded = store.health_snapshot()
            self.assertFalse(degraded["healthy"])
            self.assertEqual(degraded["consecutive_failures"], 1)
            self.assertEqual(degraded["last_failure_action"], "increment daily metrics launch_count")
            self.assertIn("OperationalError", str(degraded["last_error"]))

            store.record_launch("default:1")

            recovered = store.health_snapshot()
            self.assertTrue(recovered["healthy"])
            self.assertEqual(recovered["consecutive_failures"], 0)
            self.assertIsNotNone(recovered["last_success_at"])

    def test_dashboard_status_exposes_metrics_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            with patch.object(
                task_center.metrics._sqlite,
                "run",
                side_effect=sqlite3.OperationalError("attempt to write a readonly database"),
            ):
                task_center.metrics.record_launch("default:1")

            health = task_center.get_dashboard_status()["metrics_store"]
            self.assertFalse(health["healthy"])
            self.assertEqual(health["consecutive_failures"], 1)

    def test_quit_daily_and_runtime_outcome_roll_back_together(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.execute(
                    """
                    CREATE TRIGGER fail_runtime_outcome
                    BEFORE INSERT ON runtime_mode_metrics
                    BEGIN
                        SELECT RAISE(ABORT, 'forced runtime outcome failure');
                    END
                    """
                )

            store.record_quit_with_runtime_outcome(
                index="default:1",
                run_seconds=45,
                daily_outcome="success",
                runtime_context=runtime_context(),
                runtime_outcome="success",
                when=datetime(2026, 7, 26, 12, 0),
            )

            daily = store.get_node_daily("default:1", "2026-07-26")
            runtime = store.get_runtime_metrics(range_name="day", day="2026-07-26")
            self.assertEqual(daily.quit_count, 0)
            self.assertEqual(daily.run_seconds, 0)
            self.assertEqual(daily.success_count, 0)
            self.assertEqual(runtime["summary"]["success_count"], 0)
            self.assertFalse(store.health_snapshot()["healthy"])


if __name__ == "__main__":
    unittest.main()
