from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.measure_cpu_scheduling import (
    aggregate_report,
    collect_db_window_summary,
    compare_reports,
    compute_per_cpu_utilization,
    format_comparison,
    format_single_report,
    scan_core_agent_logs,
    snapshot_metrics_db,
)


class MeasureCpuSchedulingTests(unittest.TestCase):
    def test_compute_per_cpu_utilization_handles_kernel_including_idle(self) -> None:
        prev = [(100, 150, 50), (200, 200, 0)]
        curr = [(120, 200, 100), (300, 300, 0)]
        # Core 0: d_idle=20, d_kernel=50, d_user=50 -> d_total=100, busy=80 -> 80%
        # Core 1: d_idle=100, d_kernel=100, d_user=0 -> d_total=100, busy=0 -> 0%
        self.assertEqual(compute_per_cpu_utilization(prev, curr), [80.0, 0.0])

    def test_aggregate_and_compare_detects_better_scheduling_profile(self) -> None:
        start = datetime(2026, 12, 20, 20, 0, 0)
        end = start + timedelta(minutes=30)

        off_report = aggregate_report(
            label="affinity_off",
            start_dt=start,
            end_dt=end,
            logical_processors=16,
            cpu_affinity_config=False,
            ldconsole_path="D:/LD/ldconsole.exe",
            samples=[
                {
                    "t": 2.0,
                    "per_cpu_pct": [55.0, 58.0, 52.0, 60.0],
                    "processor_queue_length": 2.0,
                    "context_switches_per_sec": 45000.0,
                    "emulators": [
                        {"node_id": 1, "mask_bits": 4, "pinned_cpus": [], "configured_vcpus": 1, "cpu_pct": 42.0},
                        {"node_id": 2, "mask_bits": 4, "pinned_cpus": [], "configured_vcpus": 1, "cpu_pct": 46.0},
                    ],
                }
            ],
            guest_probes=[
                {"node_id": 1, "ok": True, "timeout": False, "latency_ms": 110.0, "load1": 1.2, "runnable": 1},
                {"node_id": 2, "ok": True, "timeout": False, "latency_ms": 140.0, "load1": 1.4, "runnable": 2},
            ],
            vcpu_map={1: 1, 2: 1},
            business_metrics={
                "available": True,
                "deltas": {
                    "success_count": 20,
                    "reboot_count": 2,
                    "timeout_count": 1,
                    "mode_success_count": 20,
                    "mode_success_run_seconds": 36000,
                },
                "completions_per_hour": 40.0,
                "reboots_per_hour": 4.0,
                "timeouts_per_hour": 2.0,
                "avg_success_duration_seconds": 1800.0,
            },
            core_logs={"available": False},
        )

        on_report = aggregate_report(
            label="affinity_on",
            start_dt=start,
            end_dt=end,
            logical_processors=16,
            cpu_affinity_config=True,
            ldconsole_path="D:/LD/ldconsole.exe",
            samples=[
                {
                    "t": 2.0,
                    "per_cpu_pct": [98.0, 96.0, 5.0, 4.0],
                    "processor_queue_length": 14.0,
                    "context_switches_per_sec": 95000.0,
                    "emulators": [
                        {"node_id": 1, "mask_bits": 1, "pinned_cpus": [0], "configured_vcpus": 2, "cpu_pct": 97.0},
                        {"node_id": 2, "mask_bits": 1, "pinned_cpus": [0], "configured_vcpus": 2, "cpu_pct": 95.0},
                    ],
                }
            ],
            guest_probes=[
                {"node_id": 1, "ok": True, "timeout": False, "latency_ms": 850.0, "load1": 4.5, "runnable": 5},
                {"node_id": 2, "ok": False, "timeout": True, "latency_ms": 5000.0},
            ],
            vcpu_map={1: 2, 2: 2},
            business_metrics={
                "available": True,
                "deltas": {
                    "success_count": 6,
                    "reboot_count": 12,
                    "timeout_count": 5,
                    "mode_success_count": 6,
                    "mode_success_run_seconds": 16200,
                },
                "completions_per_hour": 12.0,
                "reboots_per_hour": 24.0,
                "timeouts_per_hour": 10.0,
                "avg_success_duration_seconds": 2700.0,
            },
            core_logs={"available": False},
        )

        self.assertEqual(on_report["environment"]["vcpu_exceeds_affinity_mask_samples"], 2)
        self.assertEqual(on_report["emulators"]["max_emulators_per_pinned_core"]["max"], 2.0)
        self.assertEqual(on_report["emulators"]["saturated_emulators_ge90_ratio_pct"]["avg"], 100.0)
        self.assertEqual(on_report["guest_probes"]["timeout_rate_pct"], 50.0)

        rendered = format_single_report(on_report)
        self.assertIn("affinity_on", rendered)
        self.assertIn("自旋锁饥饿", rendered)

        comparison = compare_reports(off_report, on_report)
        self.assertGreater(comparison["baseline_score"], comparison["candidate_score"])
        self.assertIn("affinity_off", comparison["verdict"])
        table = format_comparison(comparison, off_report, on_report)
        self.assertIn("完成吞吐", table)
        self.assertIn("ADB 探测 P95 延迟", table)

    def test_readonly_sqlite_and_log_window_collection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metrics_db = root / "metrics.sqlite3"
            events_db = root / "events.sqlite3"
            logs_dir = root / "logs"
            logs_dir.mkdir()

            conn = sqlite3.connect(metrics_db)
            conn.executescript(
                """
                CREATE TABLE daily_node_metrics (
                    day TEXT, node_index TEXT, run_seconds INTEGER, reboot_count INTEGER,
                    launch_count INTEGER, quit_count INTEGER, screenshot_count INTEGER,
                    success_count INTEGER, timeout_count INTEGER
                );
                CREATE TABLE runtime_mode_metrics (
                    day TEXT, node_key TEXT, success_count INTEGER, success_run_seconds INTEGER,
                    timeout_count INTEGER, error_count INTEGER
                );
                CREATE TABLE node_stability_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, node_key TEXT, event_type TEXT
                );
                CREATE TABLE node_detection_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, need_reboot INTEGER, need_quit INTEGER
                );
                INSERT INTO daily_node_metrics VALUES ('2026-12-20', 'Core_1:1', 100, 1, 2, 1, 10, 1, 0);
                INSERT INTO runtime_mode_metrics VALUES ('2026-12-20', 'Core_1:1', 1, 100, 0, 0);
                """
            )
            conn.commit()
            start_dt = datetime(2026, 12, 20, 20, 0, 0)
            start_snap = snapshot_metrics_db(metrics_db)

            conn.executescript(
                """
                UPDATE daily_node_metrics SET run_seconds=700, reboot_count=3, success_count=4, timeout_count=1;
                UPDATE runtime_mode_metrics SET success_count=4, success_run_seconds=700;
                INSERT INTO node_stability_events(created_at, node_key, event_type)
                    VALUES ('2026-12-20T20:10:00', 'Core_1:1', 'reboot');
                INSERT INTO node_detection_events(created_at, need_reboot, need_quit)
                    VALUES ('2026-12-20T20:10:00', 1, 0), ('2026-12-20T20:20:00', 0, 1);
                """
            )
            conn.commit()
            conn.close()

            ev_conn = sqlite3.connect(events_db)
            ev_conn.executescript(
                """
                CREATE TABLE operational_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, action TEXT
                );
                INSERT INTO operational_events(created_at, action) VALUES ('2026-12-20T20:15:00', 'node_reboot');
                """
            )
            ev_conn.commit()
            ev_conn.close()

            end_dt = datetime(2026, 12, 20, 20, 30, 0)
            end_snap = snapshot_metrics_db(metrics_db)
            summary = collect_db_window_summary(metrics_db, events_db, start_snap, end_snap, start_dt, end_dt)
            self.assertTrue(summary["available"])
            self.assertEqual(summary["deltas"]["success_count"], 3)
            self.assertEqual(summary["deltas"]["reboot_count"], 2)
            self.assertEqual(summary["avg_success_duration_seconds"], 200.0)
            self.assertEqual(summary["completions_per_hour"], 6.0)
            self.assertEqual(summary["stability_events"], {"reboot": 1})
            self.assertEqual(summary["detection_events"], {"total": 2, "need_reboot": 1, "need_quit": 1})
            self.assertEqual(summary["operational_events"], {"node_reboot": 1})

            (logs_dir / "core_agent_Core_1.log").write_text(
                "\n".join([
                    "2026-12-20 19:59:59 | core=Core_1 | WARNING | cpu affinity warning warning_code=old_outside",
                    "2026-12-20 20:05:00 | core=Core_1 | INFO | cpu affinity finished command=launch node_id=1",
                    "2026-12-20 20:06:00 | core=Core_1 | WARNING | cpu affinity warning command=launch node_id=2 warning_code=vbox_pid_timeout",
                    "2026-12-20 20:07:00 | core=Core_1 | ERROR | command failed request_id=abc command=capture_preview",
                    "2026-12-20 20:08:00 | core=Core_1 | WARNING | raw screenshot failed; using shared PNG node_id=1",
                ]),
                encoding="utf-8",
            )
            log_stats = scan_core_agent_logs(logs_dir, start_dt, end_dt)
            self.assertTrue(log_stats["available"])
            self.assertEqual(log_stats["affinity_finished"], 1)
            self.assertEqual(log_stats["affinity_warnings"], 1)
            self.assertEqual(log_stats["affinity_warning_codes"], {"vbox_pid_timeout": 1})
            self.assertEqual(log_stats["command_failed"], 1)
            self.assertEqual(log_stats["raw_screenshot_fallbacks"], 1)


if __name__ == "__main__":
    unittest.main()
