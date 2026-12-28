from __future__ import annotations

import asyncio
import ctypes
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ldplayer2_core.android_sdk import ArtifactError
from ldplayer2_core.boot_flow import BootFlowRunner
from ldplayer2_core.config import BootFlowConfig, CoreOpsConfig, core_ops_to_raw, parse_boot_flow, parse_core_ops
from ldplayer2_core.guest_maintenance import GuestMaintenance
from ldplayer2_core.guest_memory import (
    GUEST_MEMORY_SAMPLE_CMD,
    GuestMemorySample,
    GuestMemoryDelta,
    MemoryPressureTracker,
    diff_guest_memory_samples,
    evaluate_memory_pressure,
    find_best_vbox_log_summary,
    find_vbox_log_path,
    parse_guest_memory_sample,
    parse_vbox_log_memory_summary,
    read_host_process_memory_cpu,
)
from ldplayer2_core.ld5_headless import save_state
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.temp_cleanup import UnsafeTempCleanupError, delete_all_managed_temp_files
from ldplayer2_core.utils import CommandExecutionError


def _vbox_log(ram_hex: str, pages: int = 32768, tail: str = "00:02:17.545804 Changing the VM state from 'DESTROYING' to 'TERMINATED'") -> str:
    return (
        f"00:00:00.084852   RamSize           <integer> = {ram_hex} (4 294 967 296, 4 096 MB, 4.0 GB)\n"
        "00:00:00.407943 Changing the VM state from 'POWERING_ON' to 'RUNNING'\n"
        f"00:02:16.756999 /PGM/Page/cPrivatePages            {pages} count\n{tail}\n"
    )


def _guest_sample(*, available_kb: int = 300000, low_free_kb: int = 60000,
                  pgmajfault: int = 10, allocstall: int = 0, direct: int = 0,
                  kswapd: int = 4, refault: int = 100, dmesg: str = "") -> str:
    return (
        "__MEMINFO__\n"
        f"MemAvailable: {available_kb} kB\nLowFree: {low_free_kb} kB\n"
        "__VMSTAT__\n"
        f"pgmajfault {pgmajfault}\nallocstall_dma {allocstall}\nallocstall_normal 0\n"
        f"pgscan_direct 0\npgscan_direct_throttle {direct}\npgscan_kswapd {kswapd}\n"
        f"workingset_refault_file {refault}\n"
        f"__DMESG__\n{dmesg}"
    )


class VBoxLogTests(unittest.TestCase):
    def test_streamed_middle_peak_cached_until_log_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "VBox.log"
            filler = "00:00:00.000 filler\n" * 2048
            path.write_text(filler + "/PGM/Page/cPrivatePages 65536 count\n" + filler
                            + "00:00:06.000 TERMINATED\n00:00:09.000 /PGM/Page/cPrivatePages 3 count\n")
            with patch.object(Path, "read_text", side_effect=AssertionError):
                first = parse_vbox_log_memory_summary(path)
                self.assertEqual((first.guest_phys_peak_mib, first.vbox_duration_sec), (256.0, 6.0))
                with patch.object(Path, "open", side_effect=AssertionError):
                    self.assertIs(parse_vbox_log_memory_summary(path), first)
                with path.open("a") as stream:
                    stream.write("/PGM/Page/cPrivatePages 131072 count\n")
                self.assertEqual(parse_vbox_log_memory_summary(path).guest_phys_peak_mib, 512.0)

    def test_real_ram_sizes_private_pages_duration_and_truncated_logs(self):
        values = (("0x0000000060000000", 1536), ("0x0000000050000000", 1280),
                  ("0x0000000048000000", 1152), ("0x0000000100000000", 4096))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "VBox.log"
            for ram_hex, expected_mb in values:
                path.write_text(_vbox_log(ram_hex, 186866), encoding="utf-8")
                summary = parse_vbox_log_memory_summary(path)
                self.assertEqual(summary.ram_size_mb, expected_mb)
                self.assertEqual(summary.guest_phys_peak_mib, round(186866 * 4 / 1024, 2))
                self.assertEqual(summary.vbox_duration_sec, 137.545804)
                self.assertEqual(summary.parse_quality, "complete")
            path.write_text("00:00:00.084852 RamSize absent\n", encoding="utf-8")
            partial = parse_vbox_log_memory_summary(path)
            self.assertEqual(partial.parse_quality, "partial")
            self.assertIsNone(partial.ram_size_mb)
            self.assertIsNone(partial.guest_phys_peak_mib)
            self.assertEqual(partial.vbox_duration_sec, 0.084852)
            self.assertIsNone(parse_vbox_log_memory_summary(Path(directory) / "missing.log"))

    def test_multiline_timestamp_fallback_uses_last_timestamp_without_shutdown_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "VBox.log"
            path.write_text(
                "VBox Headless startup\n"
                "00:00:00.084852 RamSize <integer> = 0x0000000100000000\n"
                "00:00:04.500000 /PGM/Page/cPrivatePages 32768 count\n"
                "00:01:23.456789 VM state flush complete\n",
                encoding="utf-8",
            )
            summary = parse_vbox_log_memory_summary(path)
            self.assertEqual(summary.vbox_duration_sec, 83.456789)
            self.assertEqual(summary.parse_quality, "complete")

    def test_rotated_vbox_log_is_used_only_when_fresh_and_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory) / "headless" / "leidian7" / "Logs"
            logs.mkdir(parents=True)
            current = logs / "VBox.log"
            rotated = logs / "VBox.log.1"
            current.write_text("partial shutdown\n", encoding="utf-8")
            rotated.write_text(_vbox_log("0x0000000100000000"), encoding="utf-8")
            now = time.time()
            os.utime(current, (now, now))
            os.utime(rotated, (now - 10, now - 10))
            fresh = find_best_vbox_log_summary(7, headless_root=Path(directory) / "headless", include_rotated=True)
            self.assertEqual(fresh.parse_quality, "complete")
            self.assertEqual(fresh.log_mtime_ns, rotated.stat().st_mtime_ns)
            excluded = find_best_vbox_log_summary(
                7,
                headless_root=Path(directory) / "headless",
                include_rotated=True,
                exclude_mtime_ns=rotated.stat().st_mtime_ns,
            )
            self.assertEqual(excluded.parse_quality, "partial")
            self.assertEqual(excluded.log_mtime_ns, current.stat().st_mtime_ns)

            current.unlink()
            os.utime(rotated, (now - 10, now - 10))
            fresh_without_current = find_best_vbox_log_summary(
                7, headless_root=Path(directory) / "headless", include_rotated=True,
            )
            self.assertEqual(fresh_without_current.parse_quality, "complete")
            os.utime(rotated, (now - 61, now - 61))
            stale_without_current = find_best_vbox_log_summary(
                7, headless_root=Path(directory) / "headless", include_rotated=True,
            )
            self.assertIsNone(stale_without_current)
            current.write_text("partial shutdown\n", encoding="utf-8")
            os.utime(current, (now, now))
            stale = find_best_vbox_log_summary(7, headless_root=Path(directory) / "headless", include_rotated=True)
            self.assertEqual(stale.parse_quality, "partial")

    def test_find_vbox_log_path_uses_latest_existing_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            headless = root / "headless" / "leidian7" / "Logs" / "VBox.log"
            installed = root / "install" / "vms" / "leidian7" / "Logs" / "VBox.log"
            headless.parent.mkdir(parents=True)
            installed.parent.mkdir(parents=True)
            headless.write_text("old", encoding="utf-8")
            installed.write_text("new", encoding="utf-8")
            headless.touch()
            installed.touch()
            self.assertEqual(find_vbox_log_path(7, headless_root=root / "headless", install_dir=root / "install"), installed)


class GuestMemorySampleTests(unittest.TestCase):
    def test_read_only_command_and_aggregates_lmk_dedup_wrapping_and_reboot_reset(self):
        self.assertIn("/proc/meminfo", GUEST_MEMORY_SAMPLE_CMD)
        self.assertIn("/proc/vmstat", GUEST_MEMORY_SAMPLE_CMD)
        self.assertIn("dmesg | grep", GUEST_MEMORY_SAMPLE_CMD)
        self.assertNotIn("dumpsys meminfo", GUEST_MEMORY_SAMPLE_CMD)
        self.assertNotIn("logcat", GUEST_MEMORY_SAMPLE_CMD)
        old = parse_guest_memory_sample(_guest_sample(allocstall=2, direct=100, dmesg="[ 10.0] lowmemorykiller: Killed process 10\n"))
        new = parse_guest_memory_sample(_guest_sample(allocstall=5, direct=1600, dmesg=(
            "[ 10.0] lowmemorykiller: Killed process 10\n"
            "[ 11.0] lowmemorykiller: Killed process 11\n"
            "[ 11.0] lowmemorykiller: Killed process 11\n"
        )))
        delta = diff_guest_memory_samples(old, new)
        self.assertEqual(delta.d_alloc_stall, 3)
        self.assertEqual(delta.d_direct_scan, 1500)
        self.assertEqual(delta.lmk_kills, 1)
        self.assertEqual(new.mem_available_mib, 300000 / 1024)
        wrapped = parse_guest_memory_sample(_guest_sample(dmesg="[ 90.0] oom-killer: Killed process 99\n"))
        wrapped_delta = diff_guest_memory_samples(new, wrapped)
        self.assertTrue(wrapped_delta.dmesg_wrapped)
        self.assertIsNone(wrapped_delta.lmk_kills)
        reset = parse_guest_memory_sample(_guest_sample(pgmajfault=2, allocstall=1, direct=1))
        reset_delta = diff_guest_memory_samples(old, reset)
        self.assertTrue(reset_delta.counter_reset)
        self.assertIsNone(reset_delta.d_pgmajfault)
        self.assertIsNone(reset_delta.d_alloc_stall)

    def test_pressure_threshold_edges_unknown_and_non_windows_host_probe(self):
        self.assertEqual(evaluate_memory_pressure(GuestMemoryDelta(
            150.0, 40.0, None, 10, 5000, None, None, 0)), "critical")
        self.assertEqual(evaluate_memory_pressure(GuestMemoryDelta(
            150.0, 40.0, None, 3, 1499, None, None, 0)), "warning")
        self.assertEqual(evaluate_memory_pressure(GuestMemoryDelta(
            None, None, None, None, None, None, None, None)), "unknown")
        with patch("ldplayer2_core.guest_memory.os.name", "posix"):
            self.assertEqual(read_host_process_memory_cpu(42), (None, None))
        if os.name == "nt":
            working_set_mib, cpu_seconds = read_host_process_memory_cpu(os.getpid())
            self.assertIsNotNone(working_set_mib)
            self.assertIsNotNone(cpu_seconds)
            self.assertGreaterEqual(working_set_mib, 0)
            self.assertGreaterEqual(cpu_seconds, 0)

    def test_windows_host_probe_uses_resident_working_set(self):
        def get_memory_info(_handle, pointer, _size):
            counters = pointer._obj
            counters.WorkingSetSize = 100 * 1024 * 1024
            counters.PrivateUsage = 500 * 1024 * 1024
            return 1

        def get_process_times(_handle, created, exited, kernel, user):
            created._obj.dwLowDateTime = 0
            exited._obj.dwLowDateTime = 0
            kernel._obj.dwLowDateTime = 5_000_000
            user._obj.dwLowDateTime = 10_000_000
            return 1

        kernel32 = SimpleNamespace(
            OpenProcess=Mock(return_value=7), CloseHandle=Mock(return_value=1),
            GetProcessTimes=Mock(side_effect=get_process_times),
        )
        psapi = SimpleNamespace(GetProcessMemoryInfo=Mock(side_effect=get_memory_info))
        with patch("ldplayer2_core.guest_memory.os.name", "nt"), patch(
            "ldplayer2_core.guest_memory.ctypes.WinDLL", create=True,
            side_effect=lambda name, **_kwargs: kernel32 if name == "kernel32" else psapi,
        ):
            self.assertEqual(read_host_process_memory_cpu(42), (100.0, 1.5))

    def test_pressure_pid_reset_cooldown_critical_and_cpu_probe(self):
        tracker = MemoryPressureTracker()
        low1 = parse_guest_memory_sample(_guest_sample(available_kb=100000))
        first = tracker.update(2, 10, low1, now=100)
        second = tracker.update(2, 10, low1, now=100)
        self.assertEqual(first.pressure, "warning")
        self.assertFalse(first.should_alert)
        self.assertTrue(second.should_alert)
        self.assertEqual(second.pressure_warn_count, 2)
        self.assertFalse(tracker.update(2, 10, low1, now=699).should_alert)
        self.assertTrue(tracker.update(2, 10, low1, now=700).should_alert)
        healthy = tracker.update(2, 10, parse_guest_memory_sample(_guest_sample()), now=701)
        self.assertEqual(healthy.consecutive_warnings, 0)
        fresh_pid = tracker.update(2, 11, low1, now=702)
        self.assertEqual(fresh_pid.pressure_warn_count, 1)
        critical_delta = diff_guest_memory_samples(
            parse_guest_memory_sample(_guest_sample(dmesg="[ 1.0] oom-killer: Killed process 1\n")),
            parse_guest_memory_sample(_guest_sample(dmesg=(
                "[ 1.0] oom-killer: Killed process 1\n[ 2.0] oom-killer: Killed process 2\n"
            ))),
        )
        self.assertEqual(evaluate_memory_pressure(critical_delta), "critical")
        self.assertTrue(tracker.update(2, 11, parse_guest_memory_sample(_guest_sample(
            dmesg="[ 3.0] oom-killer: Killed process 3\n")), now=703).should_alert)
        self.assertEqual(tracker.probe_rating(critical_delta, node_id=2, pid=11,
                                              host_cpu_seconds=4.0, now=10)["host_cpu_pct"], None)
        probe = tracker.probe_rating(critical_delta, node_id=2, pid=11, host_cpu_seconds=6.0, now=20)
        self.assertEqual(probe, {"rating": "critical", "host_cpu_pct": 20.0})


class ConfigAndBootFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _boot_run(self, *, uid="0", trim_output="", failure=None, **config):
        calls = []

        async def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-3:] == ["service", "check", "activity"]:
                return "Service activity: found"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return "tun0: <POINTOPOINT,UP,LOWER_UP>"
            if argv[-2:] == ["id", "-u"]:
                if failure:
                    raise failure
                return uid
            if "shell" in argv and len(argv) == argv.index("shell") + 2:
                return trim_output
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False, "executor_enabled": False,
                                "game_package": "", **config})
        result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock(), post_boot_settle_seconds=0).run_for_node(4, flow)
        return result, calls

    async def test_new_config_flags_strict_defaults_and_serialization(self):
        self.assertFalse(BootFlowConfig().guest_memory_trim_enabled)
        self.assertFalse(CoreOpsConfig().memory_pressure_patrol_enabled)
        self.assertFalse(parse_boot_flow({}).guest_memory_trim_enabled)
        self.assertFalse(parse_core_ops({}).memory_pressure_patrol_enabled)
        with self.assertRaisesRegex(ValueError, "guest_memory_trim_enabled"):
            parse_boot_flow({"guest_memory_trim_enabled": 1})
        with self.assertRaisesRegex(ValueError, "memory_pressure_patrol_enabled"):
            parse_core_ops({"memory_pressure_patrol_enabled": "true"})
        self.assertFalse(core_ops_to_raw(parse_core_ops({}))[
            "boot_flow"]["guest_memory_trim_enabled"])

    async def test_guest_trim_disabled_root_skip_failure_and_order(self):
        default, default_calls = await self._boot_run()
        self.assertFalse(default["memory_trim_applied"])
        self.assertFalse(any(argv[-2:] == ["id", "-u"] for argv, _ in default_calls))
        nonroot, calls = await self._boot_run(guest_memory_trim_enabled=True, uid="2000")
        self.assertTrue(nonroot["ok"])
        self.assertFalse(nonroot["memory_trim_applied"])
        self.assertTrue(any("UID 0" in warning for warning in nonroot["warnings"]))
        self.assertFalse(any("sh" in argv for argv, _ in calls))
        check_failed, _ = await self._boot_run(guest_memory_trim_enabled=True,
                                               failure=CommandExecutionError("ADB unavailable"))
        self.assertTrue(check_failed["ok"])
        self.assertFalse(check_failed["memory_trim_applied"])
        self.assertTrue(check_failed["warnings"])
        success_output = "\r\n".join(f"MEMORY_TRIM_{index}=ok" for index in range(1, 6)) + "\r\n"
        success, ordered_calls = await self._boot_run(guest_memory_trim_enabled=True, trim_output=success_output,
                                                      proxy_enabled=True)
        self.assertTrue(success["memory_trim_applied"])
        self.assertIn("guest_memory_trim_applied", success["steps"])
        self.assertEqual(success["warnings"], [])
        ams_index = next(i for i, (argv, _) in enumerate(ordered_calls)
                         if argv[-3:] == ["service", "check", "activity"])
        trim_index = next(i for i, (argv, _) in enumerate(ordered_calls)
                          if "shell" in argv and len(argv) == argv.index("shell") + 2
                          and argv[-1].startswith("stop cameraserver;"))
        proxy_index = next(i for i, (argv, _) in enumerate(ordered_calls)
                           if argv[-4:] == ["ip", "link", "show", "tun0"])
        self.assertLess(ams_index, trim_index)
        self.assertLess(trim_index, proxy_index)
        output = "\n".join(f"MEMORY_TRIM_{index}={'failed' if index == 3 else 'ok'}" for index in range(1, 6))
        partial, calls = await self._boot_run(guest_memory_trim_enabled=True, trim_output=output)
        self.assertTrue(partial["ok"])
        self.assertFalse(partial["memory_trim_applied"])
        shell_index = next(i for i, (argv, _) in enumerate(calls)
                           if "shell" in argv and len(argv) == argv.index("shell") + 2
                           and argv[-1].startswith("stop cameraserver;"))
        executor_index = next(i for i, (argv, _) in enumerate(calls) if "RUN_SELECTED" in str(argv))
        self.assertLess(shell_index, executor_index)
        command = calls[shell_index][0][-1]
        shell_args = calls[shell_index][0][calls[shell_index][0].index("shell") + 1:]
        self.assertEqual(len(shell_args), 1)
        self.assertNotIn("\n", command)
        self.assertNotIn('"', command)
        self.assertFalse(command.startswith("sh -c"))
        self.assertNotIn("audioserver", command)
        self.assertNotIn("stop audioserver", command)
        self.assertNotIn("drop_caches", command)
        self.assertNotIn("lowmemorykiller", command)
        self.assertTrue(all(item in command for item in (
            "cameraserver", "stop drm", "stop mediadrm", "phone.disable_audio 1", "logcat -G 64K",
            "read_ahead_kb", "vfs_cache_pressure", "dirty_background_ratio", "dirty_expire_centisecs",
        )))

    async def test_multi_channel_activity_prefix_mismatch_uses_resolved_package(self):
        calls = []

        async def run(argv, **kwargs):
            calls.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-3:] == ["service", "check", "activity"]:
                return "Service activity: found"
            if "pm" in argv and "packages" in argv:
                return "package:com.game.channel2"
            if "resolve-activity" in argv:
                return "com.game.channel2/com.game.Main"
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False, "executor_enabled": False,
                                "game_package": "com.game.channel1,com.game.channel2",
                                "game_activity": "com.game.channel1/com.game.OldMain", "game_wait_seconds": 0})
        result = await BootFlowRunner("adb", run=run, sleep=AsyncMock(), post_boot_settle_seconds=0).run_for_node(2, flow)
        self.assertTrue(result["ok"], result)
        self.assertTrue(any(argv[-2:] == ["-n", "com.game.channel2/com.game.Main"] for argv in calls))


class MetricsAndRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_vm_memory_metrics_dedup_nearest_rank_rates_and_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyMetricsStore(Path(directory) / "metrics.db")
            recent_record = {"core_id": "c", "node_id": 1, "log_mtime_ns": 1,
                             "recorded_at": "2026-12-25T00:00:00+00:00", "outcome": "succeeded"}
            self.assertTrue(store.record_vm_memory_run(recent_record))
            self.assertFalse(store.record_vm_memory_run(recent_record))
            store._last_vm_memory_prune_at = 0
            self.assertTrue(store.record_vm_memory_run({
                "core_id": "c", "node_id": 99, "log_mtime_ns": 99,
                "recorded_at": "2000-01-01T00:00:00+00:00", "outcome": "succeeded",
            }))
            self.assertEqual(store._read("verify VM memory retention", lambda conn: conn.execute(
                "SELECT COUNT(*) FROM vm_memory_runs WHERE node_id=99"
            ).fetchone()[0]), 0)
            for index, (peak, outcome) in enumerate(((1.0, "succeeded"), (2.0, "timeout"),
                                                      (3.0, "failed"), (4.0, "succeeded")), start=2):
                store.record_vm_memory_run({
                    "core_id": "c", "node_id": 1, "log_mtime_ns": index,
                    "recorded_at": "2026-12-25T00:00:00+00:00", "ram_size_mb": 4096,
                    "guest_phys_peak_mib": peak, "vbox_duration_sec": peak * 10,
                    "outcome": outcome, "plan_id": "p", "memory_trim_applied": True,
                    "peak_host_ws_mib": peak * 2, "pressure_warn_count": index,
                    "lmk_kill_total": 1, "parse_quality": "complete",
                })
            summary = store.get_vm_memory_runs_summary("c", days=7)
            self.assertEqual(summary["total_runs"], 5)
            group = summary["groups"][0]
            self.assertEqual(group["p95_guest_phys_peak_mib"], 4.0)
            self.assertEqual(group["success_rate"], 0.5)
            self.assertEqual(group["timeout_rate"], 0.25)
            self.assertEqual(group["lmk_kill_total"], 4)
            self.assertEqual(store.get_vm_memory_runs_summary("c")["total_runs"], 5)

    def test_vm_memory_partial_record_upgrades_to_complete_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyMetricsStore(Path(directory) / "metrics.db")
            partial_record = {
                "core_id": "c", "node_id": 2, "log_mtime_ns": 22,
                "recorded_at": "2026-12-25T00:00:00+00:00", "ram_size_mb": 4096,
                "guest_phys_peak_mib": None, "vbox_duration_sec": 120.0,
                "outcome": "unknown", "plan_id": None, "memory_trim_applied": None,
                "peak_host_ws_mib": None, "pressure_warn_count": 1, "lmk_kill_total": 0,
                "parse_quality": "partial",
            }
            self.assertTrue(store.record_vm_memory_run(partial_record))
            complete_record = {
                **partial_record, "guest_phys_peak_mib": 3200.0, "plan_id": "plan-a",
                "memory_trim_applied": True, "peak_host_ws_mib": 900.0,
                "pressure_warn_count": 2, "lmk_kill_total": 1, "parse_quality": "complete",
                "outcome": "succeeded",
            }
            self.assertTrue(store.record_vm_memory_run(complete_record))
            self.assertFalse(store.record_vm_memory_run(complete_record))
            upgraded = store._read("verify VM memory run upgrade", lambda conn: conn.execute(
                "SELECT guest_phys_peak_mib, plan_id, parse_quality FROM vm_memory_runs "
                "WHERE core_id='c' AND node_id=2 AND log_mtime_ns=22"
            ).fetchone())
            self.assertEqual(tuple(upgraded), (3200.0, "plan-a", "complete"))

    async def test_headless_shutdown_and_stale_state_collect_before_unregister(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            log_path = work / "headless" / "leidian3" / "Logs" / "VBox.log"
            log_path.parent.mkdir(parents=True)
            log_path.write_text(_vbox_log("0x0000000100000000"), encoding="utf-8")
            state = {"index": 3, "vm_uuid": "vm-uuid", "vm_name": "leidian3",
                     "stop_file": str(work / "headless" / "leidian3" / "stop.flag"),
                     "headless_pid": 100, "broker_pid": 101}
            save_state(work, state)
            events = []
            kit = SimpleNamespace(work=work, install=work, root=None)

            async def run(argv, **kwargs):
                if "unregistervm" in argv:
                    events.append("unregister")
                return ""

            runtime = LD5Runtime(lambda: SimpleNamespace(adb="adb", ldconsole="ldconsole"), CoreOpsConfig,
                                 lambda: kit, run=run, on_vm_memory_log=lambda node, summary:
                                 events.append((node, summary.ram_size_mb)))
            runtime.processes = AsyncMock(return_value=[])
            runtime.list2 = AsyncMock(return_value={})
            await runtime.shutdown(3)
            self.assertEqual(events[0], (3, 4096))
            self.assertEqual(events[1], "unregister")

            events.clear()
            await runtime._shutdown_headless(3, state)
            self.assertEqual(events[0], (3, 4096))
            self.assertEqual(events[1], "unregister")

    async def test_headless_shutdown_waits_briefly_for_complete_vbox_log(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            log_path = work / "headless" / "leidian3" / "Logs" / "VBox.log"
            log_path.parent.mkdir(parents=True)
            log_path.write_text(
                "00:00:00.084852 RamSize <integer> = 0x0000000100000000\n",
                encoding="utf-8",
            )
            state = {"index": 3, "vm_uuid": "vm-uuid", "vm_name": "leidian3",
                     "stop_file": str(work / "headless" / "leidian3" / "stop.flag"),
                     "headless_pid": 100, "broker_pid": 101}
            kit = SimpleNamespace(work=work, install=work, root=None)
            events = []

            async def finish_log():
                await asyncio.sleep(0.05)
                log_path.write_text(_vbox_log("0x0000000100000000"), encoding="utf-8")

            async def run(argv, **kwargs):
                if "unregistervm" in argv:
                    events.append("unregister")
                return ""

            runtime = LD5Runtime(lambda: SimpleNamespace(adb="adb", ldconsole="ldconsole"), CoreOpsConfig,
                                 lambda: kit, run=run, on_vm_memory_log=lambda _node, summary:
                                 events.append(summary.parse_quality))
            runtime.processes = AsyncMock(return_value=[])
            runtime.list2 = AsyncMock(return_value={})
            finish_task = asyncio.create_task(finish_log())
            await runtime._shutdown_headless(3, state)
            await finish_task
            self.assertEqual(events, ["complete", "unregister"])

    async def test_non_stop_first_reboot_collects_rotated_vbox_log(self):
        kit = SimpleNamespace(work=Path("work"), install=Path("install"), root=None)
        runtime = LD5Runtime(lambda: SimpleNamespace(adb="adb", ldconsole="ldconsole"), CoreOpsConfig,
                             lambda: kit)
        runtime.ops = lambda: SimpleNamespace(
            vm_config_guard_enabled=False, launch_mode="standard", hide_window_enabled=False,
            graceful_shutdown_enabled=False, performance_mode=SimpleNamespace(enabled=False),
        )
        runtime.hidden = lambda: False
        runtime.is_headless_instance = AsyncMock(return_value=False)
        runtime._launch_locked = AsyncMock(return_value="rebooted")
        runtime._collect_vm_memory_log = AsyncMock()
        self.assertEqual(await runtime.reboot(3), "rebooted")
        runtime._collect_vm_memory_log.assert_called_once_with(3, include_rotated=True)


class Batch5RegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_winerror_32_gets_bounded_short_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Temp"
            root.mkdir()
            (root / ".ldplayer2-managed-temp").write_text("ldplayer2-managed-temp:v1:temp_folder", encoding="ascii")
            screenshots = Path(directory) / "Temp_Screenshots"
            screenshots.mkdir()
            (screenshots / ".ldplayer2-managed-temp").write_text(
                "ldplayer2-managed-temp:v1:temp_screenshots", encoding="ascii")
            image = root / "7_capture.png"
            image.write_bytes(b"png")
            original_unlink = Path.unlink
            attempts = 0

            def unlink(path, *args, **kwargs):
                nonlocal attempts
                if path == image:
                    attempts += 1
                    if attempts < 4:
                        error = OSError("busy")
                        error.winerror = 32
                        raise error
                return original_unlink(path, *args, **kwargs)

            with patch("ldplayer2_core.temp_cleanup.Path.unlink", new=unlink), \
                    patch("ldplayer2_core.temp_cleanup.time.sleep") as sleep:
                delete_all_managed_temp_files(str(root), str(screenshots))
            self.assertEqual(attempts, 4)
            self.assertEqual([item.args[0] for item in sleep.call_args_list], [0.05, 0.1, 0.2])
            self.assertFalse(image.exists())

    async def test_force_stop_timeout_has_two_retries_and_stops_before_publication(self):
        guest = GuestMaintenance("adb", 0, AsyncMock())
        guest.installed = AsyncMock(return_value=True)
        attempts = 0

        async def shell(*args, **kwargs):
            nonlocal attempts
            if args == ("id", "-u"):
                return "0"
            if args[:2] == ("am", "force-stop"):
                attempts += 1
                self.assertEqual(kwargs["timeout"], 10)
                raise TimeoutError("guest shell timed out")
            self.fail(f"unexpected command after force-stop timeout: {args}")

        guest.shell = AsyncMock(side_effect=shell)
        with patch("ldplayer2_core.guest_maintenance.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(ArtifactError) as error:
                await guest.push_script(Path("script.xsp"), {})
        self.assertEqual(error.exception.code, "executor_force_stop_timeout")
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.await_count, 2)


if __name__ == "__main__":
    unittest.main()
