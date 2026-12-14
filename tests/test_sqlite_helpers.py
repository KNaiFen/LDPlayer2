from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend import api
from ldplayer2_core.config import PROJECT_ROOT
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import PreviewHistoryStore
from ldplayer2_core.runtime_state import TaskCenterRuntimeStore
from ldplayer2_core.sqlite_helpers import SQLiteAccess


class SQLiteConnectionPolicyTests(unittest.TestCase):
    def test_wal_is_initialized_once_per_database_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "helper.sqlite3"
            first = SQLiteAccess(path, label="first")
            second = SQLiteAccess(path, label="second")
            real_connect = sqlite3.connect
            statements: list[str] = []

            def trace_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            with patch("ldplayer2_core.sqlite_helpers.sqlite3.connect", side_effect=trace_connect):
                with first.connect() as conn:
                    conn.execute("CREATE TABLE sample (value INTEGER)")
                with second.connect() as conn:
                    conn.execute("INSERT INTO sample VALUES (1)")
                with first.connect() as conn:
                    self.assertEqual(conn.execute("SELECT value FROM sample").fetchone()[0], 1)
                self.assertEqual(statements.count("PRAGMA journal_mode = WAL"), 1)

                path.unlink()
                with second.connect() as conn:
                    conn.execute("CREATE TABLE replacement (value INTEGER)")
                    self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(statements.count("PRAGMA journal_mode = WAL"), 2)
                self.assertEqual(statements.count("PRAGMA synchronous = NORMAL"), 4)
                self.assertEqual(statements.count("PRAGMA busy_timeout = 5000"), 4)

    def test_all_store_connections_use_shared_sqlite_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            stores = [
                (DailyMetricsStore(temp_path / "metrics.sqlite3"), 1),
                (TaskCenterRuntimeStore(temp_path / "runtime.sqlite3"), 2),
                (OperationalEventStore(temp_path / "events.sqlite3"), 1),
                (PreviewHistoryStore(temp_path / "preview_history.sqlite3"), 1),
                (ConfigBackupStore(temp_path / "backups"), 1),
            ]

            for store, expected_synchronous in stores:
                with store._connect() as conn:
                    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                    busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                    synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])

                self.assertEqual(journal_mode, "wal")
                self.assertEqual(busy_timeout, 5000)
                self.assertEqual(synchronous, expected_synchronous)

    def test_operational_event_store_retries_locked_write_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3")
            original_connect = store._sqlite._connect_once
            attempts = 0

            def flaky_connect() -> sqlite3.Connection:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise sqlite3.OperationalError("database is locked")
                return original_connect()

            with (
                patch.object(store._sqlite, "_connect_once", side_effect=flaky_connect),
                patch("ldplayer2_core.sqlite_helpers.time.sleep") as sleep,
                patch("ldplayer2_core.sqlite_helpers.log.warning") as warning,
            ):
                event = store.record(
                    category="task_center",
                    action="resume",
                    message="resume task center",
                )

            self.assertEqual(event["action"], "resume")
            self.assertEqual(store.count(), 1)
            self.assertEqual(store._sqlite.stats_snapshot()["busy_retries"], 1)
            self.assertEqual(store._sqlite.stats_snapshot()["write_failures"], 0)
            sleep.assert_called_once()
            warning.assert_called_once()

    def test_sqlite_helper_rate_limits_busy_and_failure_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            helper = SQLiteAccess(Path(temp_dir) / "helper.sqlite3", label="helper_test", max_retries=1)
            with (
                patch.object(
                    helper,
                    "_connect_once",
                    side_effect=sqlite3.OperationalError("database is locked"),
                ),
                patch("ldplayer2_core.sqlite_helpers.time.sleep"),
                patch("ldplayer2_core.sqlite_helpers.time.monotonic", return_value=100.0),
                patch("ldplayer2_core.sqlite_helpers.log.warning") as warning,
            ):
                for _ in range(2):
                    with self.assertRaises(sqlite3.OperationalError):
                        helper.run(
                            lambda conn: conn.execute("SELECT 1"),
                            action="select",
                            write=True,
                        )

            stats = helper.stats_snapshot()
            self.assertEqual(stats["busy_retries"], 2)
            self.assertEqual(stats["write_failures"], 2)
            self.assertEqual(warning.call_count, 2)


class OperationalEventsStoreTests(unittest.TestCase):
    def test_backend_uses_dedicated_operational_events_database(self) -> None:
        self.assertEqual(api.operational_events.db_path, PROJECT_ROOT / "data" / "ldplayer2_operational_events.sqlite3")
        self.assertNotEqual(api.operational_events.db_path, Path(api.config.console.metrics_db))

    def test_store_migrates_legacy_rows_into_dedicated_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            legacy_db = temp_path / "ldplayer2_metrics.sqlite3"
            with closing(sqlite3.connect(legacy_db)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE operational_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at TEXT NOT NULL,
                        category TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        core_id TEXT,
                        node_id INTEGER,
                        node_key TEXT,
                        action TEXT NOT NULL,
                        message TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO operational_events (
                        created_at, category, severity, core_id, node_id, node_key,
                        action, message, payload
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "2026-06-03T12:00:00",
                        "node",
                        "warning",
                        "default",
                        1,
                        "default:1",
                        "scheduler_timeout_stop",
                        "node default:1 timeout stop requested",
                        "{}",
                    ),
                )
                conn.commit()

            with patch("ldplayer2_core.operational_events.PROJECT_ROOT", temp_path):
                store = OperationalEventStore(legacy_db_path=legacy_db)

            self.assertEqual(store.db_path, temp_path / "data" / "ldplayer2_operational_events.sqlite3")
            items = store.list(category="node", node_id=1, limit=10, max_limit=10)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["action"], "scheduler_timeout_stop")
            self.assertEqual(items[0]["message"], "node default:1 timeout stop requested")

    def test_store_batches_prune_instead_of_pruning_every_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=100, prune_interval=3)
            with patch.object(store, "_prune", wraps=store._prune) as prune:
                for index in range(5):
                    store.record(
                        category="task_center",
                        action="resume",
                        message=f"resume {index}",
                    )

        self.assertEqual(prune.call_count, 1)


if __name__ == "__main__":
    unittest.main()
