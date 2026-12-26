from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from backend.ops_store import OpsStore
from backend import api
from ldplayer2_core.diagnostics import DiagnosticStore, Redactor, diagnostic_event, utc_text
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.live_capture import HostShmCaptureError, HostShmFrameCapturer
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.remote_commands import PreviewHistoryStore, RemoteCoreRegistry
from run_core_agent import CoreAgent
from backend.timeline_queries import TimelineQueries
from ss2socks5.monitor import ProxyMonitorService
from tests.test_proxy_gateway import gateway_config
from tests.test_core_agent_logging import test_config as core_config


class Batch3MetricsTests(unittest.TestCase):
    def test_runtime_metric_single_pass_matches_previous_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = DailyMetricsStore(Path(temp) / "metrics.sqlite3")
            samples = [
                ("2026-05-01", "default:1", "main", "Main", "Run", 1, "normal", 1, 30, 3, 60, 0, 0, "success", "2026-05-01T10:00:00"),
                ("2026-05-02", "default:1", "main", "Main", "Run", 1, "normal", 0, 45, 2, 90, 1, 0, "timeout", "2026-05-02T10:00:00"),
                ("2026-05-02", "default:1", "main", "Main", "Run", 1, "normal", 1, 35, 1, 10, 0, 1, "error", "2026-05-01T10:00:00"),
                ("2026-05-02", "default:2", "other", "Other", "Wait", 2, "quick", 1, 20, 0, 0, 0, 0, None, None),
            ]
            with store._connect() as conn:
                conn.executemany("INSERT INTO runtime_mode_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", samples)
                where, params = store._runtime_metric_where(None, None)
                old_rows = conn.execute(
                    f"""WITH filtered AS (SELECT * FROM runtime_mode_metrics WHERE {where}),
                        node_totals AS (
                            SELECT node_key, plan_id, MIN(plan_name) plan_name, mode_id, cycle,
                                   MIN(priority) priority, MAX(require_success) require_success,
                                   MAX(death_minutes) death_minutes, SUM(success_count) success_count,
                                   SUM(success_run_seconds) success_run_seconds, SUM(timeout_count) timeout_count,
                                   SUM(error_count) error_count, COUNT(DISTINCT day) sample_days
                            FROM filtered GROUP BY node_key, plan_id, mode_id, cycle
                        ), ranked_latest AS (
                            SELECT node_key, plan_id, mode_id, cycle, last_outcome, last_outcome_time,
                                   ROW_NUMBER() OVER (PARTITION BY node_key, plan_id, mode_id, cycle
                                                      ORDER BY last_outcome_time DESC, day DESC) rn
                            FROM filtered WHERE last_outcome_time IS NOT NULL
                        )
                        SELECT node_totals.node_key, node_totals.plan_id, node_totals.plan_name,
                               node_totals.mode_id, node_totals.cycle, node_totals.priority,
                               node_totals.require_success, node_totals.death_minutes,
                               node_totals.success_count, node_totals.success_run_seconds,
                               node_totals.timeout_count, node_totals.error_count, node_totals.sample_days,
                               ranked_latest.last_outcome, ranked_latest.last_outcome_time
                        FROM node_totals LEFT JOIN ranked_latest
                          ON ranked_latest.node_key=node_totals.node_key AND ranked_latest.plan_id=node_totals.plan_id
                         AND ranked_latest.mode_id=node_totals.mode_id AND ranked_latest.cycle=node_totals.cycle
                         AND ranked_latest.rn=1
                        ORDER BY node_totals.plan_id,node_totals.mode_id,node_totals.cycle,node_totals.node_key""",
                    params,
                ).fetchall()
                new_rows = store._runtime_metric_rows(conn, None, None)
            self.assertEqual([tuple(row) for row in new_rows], [tuple(row) for row in old_rows])

    def test_runtime_metrics_cache_keys_and_shared_invalidation(self) -> None:
        async def run() -> None:
            api.runtime_metrics_cache.invalidate()
            metrics = Mock(side_effect=lambda **query: {"query": query})
            center = type("Center", (), {"get_runtime_metrics": metrics})()
            with patch.object(api, "task_center", center):
                await api.runtime_metrics(range_name="day", day="2026-05-01", month=None)
                await api.runtime_metrics(range_name="day", day="2026-05-01", month=None)
                self.assertEqual(metrics.call_count, 1)
                await api.runtime_metrics(range_name="day", day="2026-05-02", month=None)
                self.assertEqual(metrics.call_count, 2)
                api._invalidate_read_snapshot_cache()
                await api.runtime_metrics(range_name="day", day="2026-05-01", month=None)
                self.assertEqual(metrics.call_count, 3)

        asyncio.run(run())

    def test_detection_prune_is_throttled_and_proxy_line_index_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = DailyMetricsStore(Path(temp) / "metrics.sqlite3")
            with patch.object(store, "_prune_detection_events", wraps=store._prune_detection_events) as prune:
                for offset in range(1, 101):
                    store.record_detection_event(
                        core_id="default", node_id=1, node_key="default:1", screenshot_name=None,
                        previous_screenshot_name=None, result="reboot", matched_rule_id=None,
                        matched_action=None, warning_before=None, warning_after=None, need_quit=False,
                        need_reboot=False, need_click=None, skipped_reason=None,
                        when=datetime(2026, 5, 1) + timedelta(seconds=offset),
                    )
                self.assertEqual(prune.call_count, 1)
            with store._connect() as conn:
                indexes = {row["name"] for row in conn.execute("PRAGMA index_list(daily_proxy_line_metrics)")}
                plan = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM daily_proxy_line_metrics WHERE core_id=? AND day>=?",
                    ("default", "2026-05-01"),
                ).fetchall()
            self.assertIn("idx_daily_proxy_line_metrics_core_day", indexes)
            self.assertTrue(any("idx_daily_proxy_line_metrics_core_day" in row["detail"] for row in plan), plan)

    def test_unknown_vm_broker_validation_uses_one_kit_and_one_process_snapshot_map(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "kit"
            install = Path(temp) / "install"
            headless_path = root / "runtime" / "LdVBoxHeadless.exe"
            broker_path = root / "bin" / "ld5_headless_broker.exe"
            runtime = object.__new__(LD5Runtime)
            runtime.paths = lambda: type("Paths", (), {"ldconsole": str(install / "ldconsole.exe")})()
            kit = type("Kit", (), {"root": root, "install": install, "work": Path(temp)})()
            runtime.kit = Mock(return_value=kit)
            sample = {1: type("Record", (), {"dnplayer_pid": None, "vbox_pid": 20,
                                               "android_started": True, "starting": False})()}
            processes = [
                {"name": "LdVBoxHeadless.exe", "pid": 20, "start_ticks": 200,
                 "path": str(headless_path), "command_line": "VBoxHeadless --comment leidian1"},
                {"name": "ld5_headless_broker.exe", "pid": 30, "start_ticks": 300, "path": str(broker_path)},
            ]
            states = {1: {"install_dir": str(install), "headless_pid": 20, "headless_start_ticks": 200,
                          "broker_pid": 30, "broker_start_ticks": 300}}
            with patch("ldplayer2_core.ld5_runtime.load_states", return_value=states):
                unknown = asyncio.run(runtime.unknown_vms(sample=sample, processes=processes))
            self.assertFalse(unknown)
            runtime.kit.assert_called_once_with()

    def test_stuck_preview_missing_nearest_file_falls_back_in_distance_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            registry = object.__new__(RemoteCoreRegistry)
            registry.preview_history_store = Mock()
            queries = object.__new__(TimelineQueries)
            object.__setattr__(queries, "nearby_detection_seconds", 180)
            object.__setattr__(queries, "core_registry", registry)
            target = datetime(2026, 5, 1, 12, 0)
            candidates = [
                {"id": image_id, "captured_at": (target + timedelta(seconds=offset)).isoformat(),
                 "_disk_unverified": True}
                for image_id, offset in (("far", 7), ("next", 4), ("nearest", 1), ("outside", 181))
            ]
            root = Path(temp)
            (root / "next").touch()
            registry.resolve_existing_preview_history_path = Mock(side_effect=lambda core, node, image_id, **kw:
                path if (path := root / image_id).exists() else None)

            result = queries._nearest_preview_history_item(candidates, [target], ("default", 1))

            self.assertEqual(result["id"], "next")
            self.assertEqual([call.args[2] for call in registry.resolve_existing_preview_history_path.call_args_list],
                             ["nearest", "next"])
            registry.preview_history_store.delete.assert_called_once_with("default", 1, ["nearest"])

    def test_preview_index_count_tracks_insert_upsert_and_delete_during_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = PreviewHistoryStore(Path(temp) / "index.sqlite3")
            def save(image_id: str) -> None:
                store.upsert(
                    core_id="default", node_id=1, image_id=image_id, captured_at=datetime(2026, 5, 1, 12),
                    size=100, event_preview=False, filename=f"{image_id}.jpg",
                    thumbnail_filename=f"{image_id}.thumb.jpg",
                )
            save("first")
            status = store.begin_preview_history_rebuild()
            self.assertEqual(status["indexed_items"], 1)
            save("first")
            save("second")
            self.assertEqual(store.preview_history_rebuild_status()["indexed_items"], 2)
            store.delete("default", 1, ["first"])
            completed = store.complete_preview_history_rebuild(
                rebuild_generation=status["rebuild_generation"], scanned_nodes=1, total_nodes=1,
                started_at=status["started_at"], stale_rows=[],
            )
            self.assertEqual(completed["indexed_items"], 1)


class Batch3OpsAndDiagnosticsTests(unittest.TestCase):
    def test_pending_decodes_job_params_once_and_waiting_many_updates_together(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = OpsStore(Path(temp) / "ops.sqlite3")
            created = store.create("guest_trim", "node_online", {"core": ["core:1", "core:2", "core:3"]}, {"action": "apply"})
            job_id = created["jobs"][0]["id"]
            with patch("backend.ops_store.json.loads", wraps=json.loads) as loads:
                items = store.pending()
            self.assertEqual(loads.call_count, 1)
            self.assertEqual([item["params"]["action"] for item in items], ["apply"] * 3)
            with patch.object(store, "_write", wraps=store._write) as write:
                store.waiting_many([item["id"] for item in items], "awaiting_core")
            self.assertEqual(write.call_count, 1)
            self.assertTrue(all(item["wait_reason"] == "awaiting_core" for item in store.get(job_id)["items"]))

    def test_diagnostic_window_aggregation_preserves_latest_sample_and_uses_level_id_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = DiagnosticStore(Path(temp) / "diagnostics.sqlite3", Redactor())
            try:
                base = datetime.now(timezone.utc).replace(second=0, microsecond=0)
                events = [
                    diagnostic_event({"event_id": f"e{index}", "timestamp_utc": utc_text(base.replace(minute=index)),
                                     "level": "ERROR", "subsystem": "worker", "error_code": "same",
                                     "message": f"failure {index}"}, store.redact, origin="core", core_id="lab")
                    for index in range(3)
                ]
                self.assertTrue(store.enqueue(events).result(5))
                result = store.query(filters={"level": "ERROR"}, limit=10, cursor=None, aggregate=True)
                self.assertEqual(result["items"][0]["event_id"], "e2")
                self.assertEqual(result["aggregated"][0]["count"], 3)
                self.assertEqual(result["aggregated"][0]["sample"]["event_id"], "e2")
                conn = store._reader()
                try:
                    plan = conn.execute(
                        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM diagnostic_logs WHERE level IN ('ERROR','CRITICAL') AND id>?",
                        (0,),
                    ).fetchall()
                finally:
                    conn.close()
                self.assertTrue(any("idx_diagnostic_logs_level_id" in row["detail"] for row in plan), plan)
            finally:
                store.close()

    def test_ops_query_plans_use_filter_and_deployment_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = OpsStore(Path(temp) / "ops.sqlite3")
            with closing(sqlite3.connect(store.path)) as conn:
                conn.row_factory = sqlite3.Row
                listing = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT rowid AS cursor,* FROM ops_jobs WHERE status=? ORDER BY rowid DESC LIMIT ?",
                    ("running", 51),
                ).fetchall()
                deployments = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT j.id FROM artifacts a "
                    "CROSS JOIN ops_jobs j "
                    "ON json_extract(j.params_json,'$.artifact_id')=+a.id AND j.kind IN ('apk_install','executor_script_push') "
                    "CROSS JOIN ops_items i ON i.job_id=j.id AND i.state='succeeded'",
                ).fetchall()
            self.assertTrue(any("ops_jobs_status" in row[3] for row in listing), listing)
            self.assertTrue(any("SEARCH j" in row[3] and "ops_jobs_deployment_artifact" in row[3]
                                for row in deployments), [row[3] for row in deployments])
            self.assertTrue(any("SEARCH i" in row[3] and "ops_items_job_state" in row[3]
                                for row in deployments), [row[3] for row in deployments])


class Batch3ResourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_shm_release_keeps_shared_pid_and_reclaims_missing_node(self) -> None:
        capturer = object.__new__(HostShmFrameCapturer)
        capturer._batch_pids = None
        capturer._sessions_lock = threading.Lock()
        capturer._node_pids = {1: 77, 2: 77}
        capturer._pid_cache_until = {1: 100.0, 2: 100.0}
        capturer._sessions = {77: {"session": True}}
        capturer._unavailable_until = {77: 5.0}
        capturer._pid_locks = {77: threading.Lock()}
        capturer._pid_users = {}
        capturer._resolving = {}
        capturer._closed = False
        capturer._dispose_session = Mock()
        capturer.release_node(1)
        self.assertIn(77, capturer._sessions)
        capturer._dispose_session.assert_not_called()
        capturer.release_node(2)
        self.assertNotIn(77, capturer._sessions)
        self.assertNotIn(77, capturer._pid_locks)
        capturer._dispose_session.assert_called_once()

        capturer._node_pids[3] = 88
        capturer._sessions[88] = {"session": True}
        capturer._pid_locks[88] = threading.Lock()
        capturer._pid_resolver = AsyncMock(return_value=None)
        with self.assertRaises(HostShmCaptureError):
            await capturer.capture_raw(3)
        self.assertNotIn(3, capturer._node_pids)
        self.assertNotIn(88, capturer._sessions)

    async def test_host_shm_released_on_quit_reboot_and_performance_mode_off(self) -> None:
        config = core_config()
        config = replace(config, ops=replace(config.ops, performance_mode=replace(config.ops.performance_mode, enabled=True)))
        agent = CoreAgent(config, test_mode=True)
        self.addCleanup(agent.close)
        capturer = agent.host_shm_capturer = Mock()
        async def reboot(node_id, *, before_stop):
            before_stop()
            capturer.release_node.assert_called_once_with(node_id)
        agent.commands = SimpleNamespace(quit=AsyncMock(), quitall=AsyncMock(), reboot=reboot)
        agent._schedule_boot_flow = Mock()
        agent._schedule_cpu_affinity = Mock()
        await agent._handle_vm_command("quit", {}, 1)
        capturer.release_node.assert_called_once_with(1)
        capturer.release_node.reset_mock()
        await agent._handle_vm_command("reboot", {}, 2)
        await agent._handle_vm_command("quitall", {}, 0)
        capturer.release_all.assert_called_once_with()
        self.assertTrue(agent._handle_config_message({"payload": {"ops": {"performance_mode": {"enabled": False}}}}))
        capturer.close.assert_called_once_with()
        self.assertIsNone(agent.host_shm_capturer)

    async def test_proxy_store_reuses_and_closes_connection_and_long_refresh_is_throttled(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "monitor.sqlite3"
            config = gateway_config(24000)
            config = replace(
                config, monitor=replace(config.monitor, enabled=True),
                slots=(replace(config.slots[0], monitor_enabled=True),),
            )
            service = ProxyMonitorService(path, AsyncMock())
            with (
                patch.object(service, "_run", asyncio.Event().wait),
                patch.object(service.store, "long_windows", wraps=service.store.long_windows) as long_windows,
                patch.object(service.store, "prune", wraps=service.store.prune) as prune,
            ):
                try:
                    await service.configure(config)
                    await service._long_task
                    self.assertEqual(long_windows.call_count, 1)
                    connection = service.store._connection
                    self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")

                    await service._refresh(samples=[])
                    await service._refresh(samples=[])
                    self.assertEqual(long_windows.call_count, 1)
                    self.assertEqual(prune.call_count, 1)
                    self.assertIs(service.store._connection, connection)

                    service._long_refreshed_at = time.monotonic() - 301
                    await service._refresh(samples=[])
                    await service._long_task
                    self.assertEqual(long_windows.call_count, 2)
                    await service.configure(replace(config, config_version="v2"))
                    await service._long_task
                    self.assertEqual(long_windows.call_count, 3)
                finally:
                    await service.close()
            self.assertIsNone(service.store._connection)
            path.unlink()

