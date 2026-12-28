from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core import sqlite_helpers
from ldplayer2_core.config import NodeConfig
from ldplayer2_core.metrics import DailyMetricsStore, NodeDailyMetrics
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config


class SQLiteBackgroundWriterContractTests(unittest.TestCase):
    def test_event_page_and_total_share_snapshot_and_release_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OperationalEventStore(Path(tmp) / "events.sqlite3")
            when = datetime.now()
            for action in ("first", "second"):
                newest = store.record(category="task", action=action, message=action, when=when)
            store.record(category="preview", action="error", message="skip", when=when)
            statements = []
            open_connection = store._sqlite._connect_once

            def connect():
                conn = open_connection()
                conn.set_trace_callback(statements.append)
                return conn

            with patch.object(store._sqlite, "_connect_once", side_effect=connect) as opened:
                rows, total = store.list_and_count(before=when, before_id=newest["id"], exclude_routine_preview=True)
                opened.assert_called_once()
            self.assertEqual(([row["action"] for row in rows], total), (["first"], 2))
            self.assertEqual([sql.strip().split()[0] for sql in statements], ["BEGIN", "SELECT", "SELECT", "COMMIT"])
            store.db_path.unlink()

    def test_writer_is_bounded_ordered_and_flushable(self) -> None:
        writer_type = getattr(sqlite_helpers, "SQLiteBackgroundWriter", None)
        self.assertIsNotNone(writer_type, "a bounded process-level SQLite writer is required")
        writer = writer_type(max_queue_size=1, thread_name="sqlite-writer-contract")
        first_started = threading.Event()
        release_first = threading.Event()
        completed: list[str] = []
        rejected: list[Exception] = []

        def first() -> None:
            first_started.set()
            if not release_first.wait(2.0):
                raise TimeoutError("test did not release the first write")

        try:
            self.assertTrue(
                writer.submit(
                    first,
                    action="first",
                    on_success=lambda: completed.append("first"),
                    on_error=rejected.append,
                )
            )
            self.assertTrue(first_started.wait(1.0))
            self.assertTrue(
                writer.submit(
                    lambda: None,
                    action="second",
                    on_success=lambda: completed.append("second"),
                    on_error=rejected.append,
                )
            )
            self.assertFalse(
                writer.submit(
                    lambda: None,
                    action="third",
                    on_success=lambda: completed.append("third"),
                    on_error=rejected.append,
                )
            )
            self.assertEqual(len(rejected), 1)
            self.assertIn("full", str(rejected[0]).lower())
            release_first.set()
            self.assertTrue(writer.flush(timeout=2.0))
            self.assertEqual(completed, ["first", "second"])
        finally:
            release_first.set()
            writer.close(timeout=2.0)


class AsyncSQLiteIsolationContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_sqlite_lock_contention_does_not_block_event_loop(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            store._sqlite.busy_timeout_ms = 5
            store._sqlite.max_retries = 20
            store._sqlite.retry_sleep_seconds = 0.005
            locker = sqlite3.connect(store.db_path, timeout=0.01)
            try:
                locker.execute("PRAGMA journal_mode = WAL").fetchone()
                locker.execute("BEGIN IMMEDIATE")
                store.record_launch("default:1", when=datetime(2026, 7, 27, 7, 0))

                for _attempt in range(20):
                    if store._sqlite.stats_snapshot()["busy_retries"]:
                        break
                    await asyncio.sleep(0.005)
                self.assertGreater(store._sqlite.stats_snapshot()["busy_retries"], 0)
                self.assertFalse(await asyncio.to_thread(store.flush_pending_writes, 0.01))
            finally:
                locker.rollback()
                locker.close()

            self.assertTrue(await asyncio.to_thread(store.flush_pending_writes, 2.0))
            self.assertEqual(
                store.get_node_daily("default:1", "2026-07-27").launch_count,
                1,
            )

    async def test_metrics_busy_retry_and_sleep_run_off_event_loop_in_fifo_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            original_connect = store._sqlite._connect_once
            attempts = 0
            sleep_threads: list[int] = []
            event_loop_thread = threading.get_ident()

            def flaky_connect() -> sqlite3.Connection:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise sqlite3.OperationalError("database is locked")
                return original_connect()

            with (
                patch.object(store._sqlite, "_connect_once", side_effect=flaky_connect),
                patch(
                    "ldplayer2_core.sqlite_helpers.time.sleep",
                    side_effect=lambda _seconds: sleep_threads.append(threading.get_ident()),
                ),
            ):
                store.record_launch("default:1", when=datetime(2026, 7, 27, 8, 0))
                store.record_reboot("default:1", when=datetime(2026, 7, 27, 8, 1))
                flushed = await asyncio.to_thread(store.flush_pending_writes, 2.0)

            self.assertTrue(flushed)
            self.assertTrue(sleep_threads)
            self.assertTrue(all(thread_id != event_loop_thread for thread_id in sleep_threads))
            daily = store.get_node_daily("default:1", "2026-07-27")
            self.assertEqual(daily.launch_count, 1)
            self.assertEqual(daily.reboot_count, 1)
            self.assertEqual(daily.last_event, "reboot")

    async def test_background_metrics_failure_is_observable_after_flush(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            with patch.object(
                store._sqlite,
                "run",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                store.record_launch("default:1")
                self.assertTrue(await asyncio.to_thread(store.flush_pending_writes, 2.0))

            health = store.health_snapshot()
            self.assertFalse(health["healthy"])
            self.assertEqual(health["consecutive_failures"], 1)
            self.assertEqual(health["last_failure_action"], "increment daily metrics launch_count")

    async def test_operational_event_busy_retry_runs_off_event_loop_and_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3")
            original_connect = store._sqlite._connect_once
            attempts = 0
            sleep_threads: list[int] = []
            event_loop_thread = threading.get_ident()

            def flaky_connect() -> sqlite3.Connection:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise sqlite3.OperationalError("database is locked")
                return original_connect()

            api._reset_event_store_health()
            try:
                with (
                    patch.object(api, "operational_events", store),
                    patch.object(store._sqlite, "_connect_once", side_effect=flaky_connect),
                    patch(
                        "ldplayer2_core.sqlite_helpers.time.sleep",
                        side_effect=lambda _seconds: sleep_threads.append(threading.get_ident()),
                    ),
                ):
                    api._record_event(
                        category="task_center",
                        action="resume",
                        message="resume task center",
                    )
                    self.assertTrue(await asyncio.to_thread(store.flush_pending_writes, 2.0))

                self.assertTrue(sleep_threads)
                self.assertTrue(all(thread_id != event_loop_thread for thread_id in sleep_threads))
                self.assertEqual(store.count(), 1)
                self.assertTrue(api._event_store_health_snapshot()["healthy"])
            finally:
                api._reset_event_store_health()

    async def test_daily_metrics_route_offloads_batch_read(self) -> None:
        event_loop_thread = threading.get_ident()
        read_threads: list[int] = []

        def get_daily_metrics(day: str | None = None) -> dict[str, object]:
            read_threads.append(threading.get_ident())
            return {"day": day, "nodes": [], "summary": {}}

        with patch.object(api.task_center, "get_daily_metrics", side_effect=get_daily_metrics):
            response = await api.daily_metrics(day="2026-07-27")

        self.assertEqual(response["day"], "2026-07-27")
        self.assertEqual(len(read_threads), 1)
        self.assertNotEqual(read_threads[0], event_loop_thread)


class DailyMetricsBatchContractTests(unittest.TestCase):
    def test_node_and_dashboard_polling_use_one_read_for_150_empty_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            config = replace(config, nodes=tuple(
                NodeConfig("default", index, index, str(index), "main") for index in range(1, 151)
            ))
            center = TaskCenter(commands=FakeCommands(config), config=config)
            with (
                patch.object(center.metrics, "get_daily", wraps=center.metrics.get_daily) as get_daily,
                patch.object(center.metrics, "get_node_daily", wraps=center.metrics.get_node_daily) as get_node_daily,
                patch.object(center.metrics, "_write", wraps=center.metrics._write) as write,
            ):
                node_lists = (center.list_nodes(), center.get_dashboard_status()["nodes"])
                self.assertEqual(get_daily.call_count, 2)
                node_lists += (center.list_nodes(daily={}), center.get_dashboard_status(daily={})["nodes"])
                self.assertEqual(get_daily.call_count, 2)
                get_node_daily.assert_not_called()
                self.assertTrue(center.has_node(150))
                self.assertFalse(center.has_node(151))
                get_node_daily.assert_not_called()
                daily_metrics = center.get_node(150)["daily_metrics"]
                get_node_daily.assert_called_once_with("default:150")
                write.assert_not_called()

            for nodes in node_lists:
                self.assertEqual(len(nodes), 150)
                self.assertEqual(nodes[-1]["daily_metrics"], daily_metrics)
                self.assertTrue(all(node["daily_metrics"]["run_seconds"] == 0 for node in nodes))

    def test_missing_node_daily_returns_zero_without_inserting_row(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            daily = store.get_node_daily("default:1", "2026-07-27")
            self.assertEqual(daily, NodeDailyMetrics(day="2026-07-27", index="default:1"))
            with store._connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_node_metrics").fetchone()[0], 0)

    def test_daily_report_reads_all_configured_nodes_in_one_batch_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.indexes = [f"default:{index}" for index in range(150)]
            task_center.metrics.record_launch(
                "default:0",
                when=datetime(2026, 7, 27, 9, 0),
            )

            with (
                patch.object(task_center.metrics, "get_daily", wraps=task_center.metrics.get_daily) as get_daily,
                patch.object(
                    task_center.metrics,
                    "get_node_daily",
                    side_effect=AssertionError("daily report must not issue per-node reads or writes"),
                ),
            ):
                report = task_center.get_daily_metrics("2026-07-27")

            get_daily.assert_called_once_with("2026-07-27")
            self.assertEqual(len(report["nodes"]), 150)
            self.assertEqual(report["nodes"][0]["launch_count"], 1)
            self.assertTrue(all(node["day"] == "2026-07-27" for node in report["nodes"]))
            self.assertEqual(report["summary"]["total_launches"], 1)


class SQLiteQueryPlanTests(unittest.TestCase):
    def test_hot_queries_use_ordered_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            metrics = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            events = OperationalEventStore(Path(temp_dir) / "events.sqlite3")
            plans: list[str] = []

            def explain_read(_action, query):
                statements = []
                conn.set_trace_callback(statements.append)
                try:
                    result = query(conn)
                finally:
                    conn.set_trace_callback(None)
                self.assertEqual(len(statements), 1)
                steps = conn.execute("EXPLAIN QUERY PLAN " + statements[0]).fetchall()
                self.assertEqual(len(steps), 1, [row[3] for row in steps])
                plans.append(steps[0][3])
                return result

            filters = {"node_key": "default:1", "plan_id": "main", "mode_id": "Run", "cycle": 1}
            with metrics._connect() as conn, patch.object(metrics, "_read", side_effect=explain_read):
                for day in (None, "2026-07-27"):
                    self.assertFalse(metrics.has_runtime_outcome(**filters, day=day))
                self.assertFalse(metrics.has_completed_runtime_cycle(
                    **filters, require_success=True,
                    window_start_dt=datetime(2026, 7, 27, 9), window_end_dt=datetime(2026, 7, 27, 12),
                ))
            for plan in plans[:2]:
                self.assertIn("SEARCH runtime_mode_metrics USING INDEX idx_runtime_mode_metrics_node_cycle_day", plan)
                self.assertIn("node_key=? AND plan_id=? AND mode_id=? AND cycle=?", plan)
            for plan in plans[2:]:
                self.assertIn("SEARCH runtime_mode_metrics USING INDEX", plan)
                self.assertIn("day=?", plan)

            with events._connect() as conn, patch.object(events, "_read", side_effect=explain_read):
                self.assertEqual(events.list(), [])
            self.assertIn("USING INDEX idx_operational_events_created_id", plans[-1])


class TimelineKeysetPaginationContractTests(unittest.TestCase):
    def test_large_timeline_uses_bounded_keyset_queries_without_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=1000)
            base = datetime(2026, 7, 27, 10, 0)
            rows_per_source = 350

            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO operational_events (
                        created_at, category, severity, core_id, node_id, node_key,
                        action, message, payload
                    )
                    VALUES (?, 'node', 'info', 'default', 1, 'default:1',
                            'scheduler_launch', ?, '{}')
                    """,
                    [
                        (
                            (base + timedelta(seconds=index)).isoformat(),
                            f"launch-{index}",
                        )
                        for index in range(rows_per_source)
                    ],
                )
            with closing(sqlite3.connect(task_center.metrics.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO node_detection_events (
                        created_at, core_id, node_id, node_key, screenshot_name,
                        result, matched_action, details
                    )
                    VALUES (?, 'default', 1, 'default:1', ?,
                            'quit_success', 'quit_success', '{}')
                    """,
                    [
                        (
                            (base + timedelta(seconds=index)).isoformat(),
                            f"detection-{index}",
                        )
                        for index in range(rows_per_source)
                    ],
                )

            operational_calls: list[tuple[dict[str, object], int]] = []
            detection_calls: list[tuple[dict[str, object], int]] = []
            original_operational_list = store.list_timeline_events
            original_detection_list = task_center.metrics.list_timeline_detection_events

            def observed_operational(*args: object, **kwargs: object) -> list[dict[str, object]]:
                rows = original_operational_list(*args, **kwargs)
                operational_calls.append((dict(kwargs), len(rows)))
                return rows

            def observed_detection(*args: object, **kwargs: object) -> list[dict[str, object]]:
                rows = original_detection_list(*args, **kwargs)
                detection_calls.append((dict(kwargs), len(rows)))
                return rows

            start_ms = int((base - timedelta(seconds=1)).timestamp() * 1000)
            end_ms = int((base + timedelta(seconds=rows_per_source + 1)).timestamp() * 1000)
            path = (
                "/cores/default/nodes/1/timeline/events"
                f"?start_ms={start_ms}&end_ms={end_ms}&limit=19"
            )
            pages: list[dict[str, object]] = []

            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                patch.object(store, "list_timeline_events", side_effect=observed_operational),
                patch.object(
                    task_center.metrics,
                    "list_timeline_detection_events",
                    side_effect=observed_detection,
                ),
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    cursor = None
                    while True:
                        suffix = f"&cursor={cursor}" if cursor else ""
                        response = client.get(f"{path}{suffix}", headers=headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        page = response.json()
                        pages.append(page)
                        cursor = page["next_cursor"]
                        if not page["has_more"]:
                            break

            expected_count = rows_per_source * 2
            events = [event for page in pages for event in page["events"]]
            self.assertEqual(len(events), expected_count)
            self.assertEqual(len({event["id"] for event in events}), expected_count)
            self.assertTrue(all(page["total_count"] == expected_count for page in pages))
            keys = [
                (
                    datetime.fromisoformat(str(event["created_at"])),
                    api.TIMELINE_EVENT_SOURCE_ORDER[str(event["id"]).split(":", 1)[0]],
                    int(str(event["id"]).split(":", 1)[1]),
                )
                for event in events
            ]
            self.assertEqual(keys, sorted(keys))

            observed_calls = operational_calls + detection_calls
            self.assertTrue(observed_calls)
            self.assertTrue(
                all(
                    isinstance(kwargs.get("limit"), int)
                    and int(kwargs["limit"]) <= api.TIMELINE_EVENT_QUERY_CHUNK_SIZE
                    and row_count <= int(kwargs["limit"])
                    for kwargs, row_count in observed_calls
                )
            )
            self.assertTrue(
                any(kwargs.get("after_created_at") is not None for kwargs, _row_count in observed_calls),
                "large ranges must advance with a SQL keyset cursor",
            )


if __name__ == "__main__":
    unittest.main()
