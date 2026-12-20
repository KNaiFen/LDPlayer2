"""Read-only Windows CPU scheduling benchmark for LDPlayer2 under real load.

Collects host scheduler counters, per-logical-CPU balance, per-emulator
LdVBoxHeadless CPU/affinity saturation, lightweight read-only guest latency
probes, and read-only LDPlayer2 SQLite/log business metrics, plus A/B report
comparison. Never mutates emulators, configs, or databases.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ldplayer2_core.cpu_affinity import (
    LDPlayerProcessRecord,
    PROCESS_QUERY_LIMITED_INFORMATION,
    SUPPORTED_VBOX_PROCESS_NAMES,
    parse_ldplayer_list2,
)

PDH_FMT_DOUBLE = 0x00000200
SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION_CLASS = 8
LOG_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*\|")
AFFINITY_WARNING_CODE_RE = re.compile(r"\bwarning_code=([A-Za-z0-9_.-]+)")


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("IdleTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("DpcTime", ctypes.c_int64),
        ("InterruptTime", ctypes.c_int64),
        ("InterruptCount", wintypes.ULONG),
    ]


class _PDH_FMT_COUNTERVALUE_DOUBLE(ctypes.Structure):
    _fields_ = [
        ("CStatus", wintypes.DWORD),
        ("doubleValue", ctypes.c_double),
    ]


def _filetime_to_100ns(ft: _FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[low])
    weight = pos - low
    return float(ordered[low] * (1.0 - weight) + ordered[high] * weight)


def summarize_series(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "avg": None, "p50": None, "p95": None, "p99": None, "max": None, "min": None}
    return {
        "count": len(values),
        "avg": round(statistics.fmean(values), 3),
        "p50": round(percentile(values, 50.0) or 0.0, 3),
        "p95": round(percentile(values, 95.0) or 0.0, 3),
        "p99": round(percentile(values, 99.0) or 0.0, 3),
        "max": round(max(values), 3),
        "min": round(min(values), 3),
    }


def _mask_bits(mask: int) -> list[int]:
    return [bit for bit in range(mask.bit_length()) if mask & (1 << bit)]


def compute_per_cpu_utilization(
    prev_times: list[tuple[int, int, int]],
    curr_times: list[tuple[int, int, int]],
) -> list[float]:
    count = min(len(prev_times), len(curr_times))
    usages: list[float] = []
    for idx in range(count):
        prev_idle, prev_kernel, prev_user = prev_times[idx]
        curr_idle, curr_kernel, curr_user = curr_times[idx]
        d_idle = max(0, curr_idle - prev_idle)
        # Windows KernelTime includes IdleTime.
        d_total = max(0, (curr_kernel - prev_kernel) + (curr_user - prev_user))
        if d_total <= 0:
            usages.append(0.0)
            continue
        busy = max(0, d_total - d_idle)
        usages.append(round(min(100.0, (busy / d_total) * 100.0), 2))
    return usages


@dataclass(frozen=True)
class ProcessSample:
    pid: int
    executable_name: str
    kernel_100ns: int
    user_100ns: int
    cycles: int | None
    process_mask: int
    system_mask: int


class WindowsHostSampler:
    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("WindowsHostSampler requires Windows")
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        self._pdh = ctypes.WinDLL("pdh", use_last_error=True)

        self._kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
        self._kernel32.GetActiveProcessorCount.restype = wintypes.DWORD
        self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self._kernel32.GetProcessAffinityMask.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self._kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
        self._kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        self._kernel32.GetProcessTimes.restype = wintypes.BOOL
        self._kernel32.QueryProcessCycleTime.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_uint64),
        ]
        self._kernel32.QueryProcessCycleTime.restype = wintypes.BOOL

        self._ntdll.NtQuerySystemInformation.argtypes = [
            wintypes.ULONG,
            wintypes.LPVOID,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        self._ntdll.NtQuerySystemInformation.restype = wintypes.LONG

        self._pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        self._pdh.PdhOpenQueryW.restype = wintypes.LONG
        self._pdh.PdhAddEnglishCounterW.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            ctypes.c_size_t,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        self._pdh.PdhAddEnglishCounterW.restype = wintypes.LONG
        self._pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self._pdh.PdhCollectQueryData.restype = wintypes.LONG
        self._pdh.PdhGetFormattedCounterValue.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(_PDH_FMT_COUNTERVALUE_DOUBLE),
        ]
        self._pdh.PdhGetFormattedCounterValue.restype = wintypes.LONG
        self._pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        self._pdh.PdhCloseQuery.restype = wintypes.LONG

        self.logical_processors = int(self._kernel32.GetActiveProcessorCount(0xFFFF)) or (os.cpu_count() or 1)
        self._pdh_query = wintypes.HANDLE()
        self._pdh_counters: dict[str, wintypes.HANDLE] = {}
        self._init_pdh()

    def _init_pdh(self) -> None:
        if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._pdh_query)) != 0:
            self._pdh_query = wintypes.HANDLE()
            return
        for key, path in (
            ("processor_queue_length", r"\System\Processor Queue Length"),
            ("context_switches_per_sec", r"\System\Context Switches/sec"),
            ("total_cpu_pct", r"\Processor(_Total)\% Processor Time"),
        ):
            handle = wintypes.HANDLE()
            if self._pdh.PdhAddEnglishCounterW(self._pdh_query, path, 0, ctypes.byref(handle)) == 0:
                self._pdh_counters[key] = handle
        if self._pdh_counters:
            self._pdh.PdhCollectQueryData(self._pdh_query)

    def close(self) -> None:
        if self._pdh_query:
            self._pdh.PdhCloseQuery(self._pdh_query)
            self._pdh_query = wintypes.HANDLE()
            self._pdh_counters.clear()

    def collect_pdh(self) -> dict[str, float]:
        if not self._pdh_query or not self._pdh_counters:
            return {}
        if self._pdh.PdhCollectQueryData(self._pdh_query) != 0:
            return {}
        values: dict[str, float] = {}
        for key, handle in self._pdh_counters.items():
            formatted = _PDH_FMT_COUNTERVALUE_DOUBLE()
            rc = self._pdh.PdhGetFormattedCounterValue(
                handle,
                PDH_FMT_DOUBLE,
                None,
                ctypes.byref(formatted),
            )
            if rc == 0 and formatted.CStatus == 0 and math.isfinite(formatted.doubleValue):
                values[key] = float(formatted.doubleValue)
        return values

    def read_per_cpu_times(self) -> list[tuple[int, int, int]]:
        capacity = max(1, min(self.logical_processors, 64))
        buf = (_SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION * capacity)()
        ret_len = wintypes.ULONG(0)
        status = self._ntdll.NtQuerySystemInformation(
            SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION_CLASS,
            ctypes.byref(buf),
            ctypes.sizeof(buf),
            ctypes.byref(ret_len),
        )
        if status != 0:
            return []
        item_size = ctypes.sizeof(_SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION)
        count = min(capacity, int(ret_len.value) // item_size)
        return [(int(buf[i].IdleTime), int(buf[i].KernelTime), int(buf[i].UserTime)) for i in range(count)]

    def read_process(self, pid: int) -> ProcessSample | None:
        if pid <= 0:
            return None
        handle = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            cap = 32768
            name_buf = ctypes.create_unicode_buffer(cap)
            name_len = wintypes.DWORD(cap)
            if not self._kernel32.QueryFullProcessImageNameW(handle, 0, name_buf, ctypes.byref(name_len)):
                return None
            executable_name = Path(name_buf.value[: int(name_len.value)]).name
            if executable_name.casefold() not in SUPPORTED_VBOX_PROCESS_NAMES:
                return None

            p_mask = ctypes.c_size_t(0)
            s_mask = ctypes.c_size_t(0)
            if not self._kernel32.GetProcessAffinityMask(handle, ctypes.byref(p_mask), ctypes.byref(s_mask)):
                return None

            c_ft, e_ft, k_ft, u_ft = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if not self._kernel32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
                return None

            cycles_val = ctypes.c_uint64(0)
            cycles = (
                int(cycles_val.value)
                if self._kernel32.QueryProcessCycleTime(handle, ctypes.byref(cycles_val))
                else None
            )
            return ProcessSample(
                pid=int(pid),
                executable_name=executable_name,
                kernel_100ns=_filetime_to_100ns(k_ft),
                user_100ns=_filetime_to_100ns(u_ft),
                cycles=cycles,
                process_mask=int(p_mask.value),
                system_mask=int(s_mask.value),
            )
        finally:
            self._kernel32.CloseHandle(handle)


def load_emulator_vcpu_map(ldconsole_path: str) -> dict[int, int]:
    config_dir = Path(ldconsole_path).resolve().parent / "vms" / "config"
    if not config_dir.is_dir():
        return {}
    mapping: dict[int, int] = {}
    for cfg in config_dir.glob("leidian*.config"):
        suffix = cfg.stem[len("leidian"):]
        if not suffix.isdigit():
            continue
        try:
            raw = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        vcpu = raw.get("advancedSettings.cpuCount")
        if isinstance(vcpu, int) and vcpu > 0:
            mapping[int(suffix)] = vcpu
    return mapping


def _run_subprocess(argv: list[str], timeout: float, encoding: str = "utf-8") -> tuple[int, str]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    completed = subprocess.run(argv, check=False, **kwargs)
    return int(completed.returncode), completed.stdout.decode(encoding, errors="replace")


def query_list2(ldconsole_path: str, timeout: float = 4.0) -> dict[int, LDPlayerProcessRecord]:
    code, out = _run_subprocess([ldconsole_path, "list2"], timeout=timeout, encoding="gbk")
    if code != 0:
        raise RuntimeError(f"ldconsole list2 exited with {code}")
    return parse_ldplayer_list2(out)


def probe_guest_loadavg(ldexe_path: str, node_id: int, timeout: float = 5.0) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        code, out = _run_subprocess([ldexe_path, "-s", str(node_id), "cat /proc/loadavg"], timeout=timeout)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if code != 0:
            return {"node_id": node_id, "ok": False, "timeout": False, "latency_ms": round(elapsed_ms, 2)}
        parts = out.strip().split()
        load1 = float(parts[0]) if parts else None
        runnable = None
        if len(parts) >= 4 and "/" in parts[3]:
            runnable = int(parts[3].split("/", 1)[0])
        return {
            "node_id": node_id,
            "ok": True,
            "timeout": False,
            "latency_ms": round(elapsed_ms, 2),
            "load1": load1,
            "runnable": runnable,
        }
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return {"node_id": node_id, "ok": False, "timeout": True, "latency_ms": round(elapsed_ms, 2)}
    except Exception:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return {"node_id": node_id, "ok": False, "timeout": False, "latency_ms": round(elapsed_ms, 2)}


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot_metrics_db(metrics_db: Path) -> dict[str, int] | None:
    if not metrics_db.is_file():
        return None
    try:
        conn = _open_sqlite_readonly(metrics_db)
        try:
            daily = conn.execute(
                """
                SELECT
                    COALESCE(SUM(launch_count), 0) AS launch_count,
                    COALESCE(SUM(quit_count), 0) AS quit_count,
                    COALESCE(SUM(success_count), 0) AS success_count,
                    COALESCE(SUM(timeout_count), 0) AS timeout_count,
                    COALESCE(SUM(reboot_count), 0) AS reboot_count,
                    COALESCE(SUM(screenshot_count), 0) AS screenshot_count,
                    COALESCE(SUM(run_seconds), 0) AS run_seconds
                FROM daily_node_metrics
                """
            ).fetchone()
            mode = conn.execute(
                """
                SELECT
                    COALESCE(SUM(success_count), 0) AS mode_success_count,
                    COALESCE(SUM(success_run_seconds), 0) AS mode_success_run_seconds,
                    COALESCE(SUM(timeout_count), 0) AS mode_timeout_count,
                    COALESCE(SUM(error_count), 0) AS mode_error_count
                FROM runtime_mode_metrics
                """
            ).fetchone()
            return {key: int(daily[key]) for key in daily.keys()} | {key: int(mode[key]) for key in mode.keys()}
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def collect_db_window_summary(
    metrics_db: Path,
    events_db: Path,
    start_snap: dict[str, int] | None,
    end_snap: dict[str, int] | None,
    start_dt: datetime,
    end_dt: datetime,
) -> dict[str, Any]:
    duration_hours = max((end_dt - start_dt).total_seconds() / 3600.0, 1e-6)
    summary: dict[str, Any] = {"available": False}
    if start_snap is not None and end_snap is not None:
        deltas = {key: max(0, end_snap[key] - start_snap[key]) for key in start_snap}
        mode_success = deltas["mode_success_count"]
        avg_success_sec = (
            round(deltas["mode_success_run_seconds"] / mode_success, 2) if mode_success > 0 else None
        )
        summary.update({
            "available": True,
            "deltas": deltas,
            "completions_per_hour": round(deltas["success_count"] / duration_hours, 2),
            "reboots_per_hour": round(deltas["reboot_count"] / duration_hours, 2),
            "timeouts_per_hour": round(deltas["timeout_count"] / duration_hours, 2),
            "avg_success_duration_seconds": avg_success_sec,
        })

    start_iso = start_dt.isoformat()
    end_iso = end_dt.isoformat()

    if metrics_db.is_file():
        try:
            conn = _open_sqlite_readonly(metrics_db)
            try:
                stab_rows = conn.execute(
                    """
                    SELECT event_type, COUNT(*) AS cnt
                    FROM node_stability_events
                    WHERE created_at >= ? AND created_at <= ?
                    GROUP BY event_type
                    """,
                    (start_iso, end_iso),
                ).fetchall()
                det_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        COALESCE(SUM(need_reboot), 0) AS need_reboot,
                        COALESCE(SUM(need_quit), 0) AS need_quit
                    FROM node_detection_events
                    WHERE created_at >= ? AND created_at <= ?
                    """,
                    (start_iso, end_iso),
                ).fetchone()
                summary["available"] = True
                summary["stability_events"] = {str(row["event_type"]): int(row["cnt"]) for row in stab_rows}
                summary["detection_events"] = {
                    "total": int(det_row["total"]),
                    "need_reboot": int(det_row["need_reboot"]),
                    "need_quit": int(det_row["need_quit"]),
                }
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    if events_db.is_file():
        try:
            conn = _open_sqlite_readonly(events_db)
            try:
                ev_rows = conn.execute(
                    """
                    SELECT action, COUNT(*) AS cnt
                    FROM operational_events
                    WHERE created_at >= ? AND created_at <= ?
                    GROUP BY action
                    """,
                    (start_iso, end_iso),
                ).fetchall()
                summary["available"] = True
                summary["operational_events"] = {str(row["action"]): int(row["cnt"]) for row in ev_rows}
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return summary


def scan_core_agent_logs(logs_dir: Path, start_dt: datetime, end_dt: datetime) -> dict[str, Any]:
    counts: dict[str, Any] = {
        "available": False,
        "affinity_finished": 0,
        "affinity_warnings": 0,
        "affinity_warning_codes": {},
        "command_failed": 0,
        "cmd_timeouts": 0,
        "raw_screenshot_fallbacks": 0,
    }
    if not logs_dir.is_dir():
        return counts
    log_files = sorted(logs_dir.glob("core_agent_*.log"))
    if not log_files:
        return counts
    counts["available"] = True
    start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    warning_codes: dict[str, int] = {}
    for log_file in log_files:
        try:
            with log_file.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    match = LOG_TIMESTAMP_RE.match(line)
                    if not match:
                        continue
                    ts = match.group(1)
                    if ts < start_str or ts > end_str:
                        continue
                    if "cpu affinity finished" in line:
                        counts["affinity_finished"] += 1
                    elif "cpu affinity warning" in line:
                        counts["affinity_warnings"] += 1
                        code_match = AFFINITY_WARNING_CODE_RE.search(line)
                        code = code_match.group(1) if code_match else "unknown"
                        warning_codes[code] = warning_codes.get(code, 0) + 1
                    if "| ERROR | command failed" in line:
                        counts["command_failed"] += 1
                    if "Async_Run_Cmd timeout" in line or "command deadline exceeded" in line:
                        counts["cmd_timeouts"] += 1
                    if "raw screenshot failed; using shared PNG" in line:
                        counts["raw_screenshot_fallbacks"] += 1
        except OSError:
            continue
    counts["affinity_warning_codes"] = warning_codes
    return counts


def aggregate_report(
    *,
    label: str,
    start_dt: datetime,
    end_dt: datetime,
    logical_processors: int,
    cpu_affinity_config: bool | None,
    ldconsole_path: str,
    samples: list[dict[str, Any]],
    guest_probes: list[dict[str, Any]],
    vcpu_map: dict[int, int],
    business_metrics: dict[str, Any],
    core_logs: dict[str, Any],
) -> dict[str, Any]:
    duration_seconds = round(max(0.0, (end_dt - start_dt).total_seconds()), 2)
    host_total_cpu: list[float] = []
    core_stddevs: list[float] = []
    core_spreads: list[float] = []
    hot_core_ratios: list[float] = []
    idle_core_ratios: list[float] = []
    queue_lengths: list[float] = []
    ctx_switches: list[float] = []
    running_counts: list[float] = []
    bound_ratios: list[float] = []
    max_collision_counts: list[float] = []
    per_emu_cpu_pcts: list[float] = []
    per_emu_saturations: list[float] = []
    saturated_emu_ratios: list[float] = []
    mismatched_vcpu_samples = 0
    per_core_accum: list[list[float]] = []

    for sample in samples:
        per_cpu = sample.get("per_cpu_pct") or []
        if per_cpu:
            if not per_core_accum:
                per_core_accum = [[] for _ in range(len(per_cpu))]
            for idx, val in enumerate(per_cpu):
                if idx < len(per_core_accum):
                    per_core_accum[idx].append(float(val))
            host_total_cpu.append(statistics.fmean(per_cpu))
            core_stddevs.append(statistics.pstdev(per_cpu) if len(per_cpu) > 1 else 0.0)
            core_spreads.append(max(per_cpu) - min(per_cpu))
            hot_core_ratios.append(sum(1 for v in per_cpu if v >= 90.0) / len(per_cpu) * 100.0)
            idle_core_ratios.append(sum(1 for v in per_cpu if v <= 10.0) / len(per_cpu) * 100.0)
        elif sample.get("pdh_total_cpu_pct") is not None:
            host_total_cpu.append(float(sample["pdh_total_cpu_pct"]))

        if sample.get("processor_queue_length") is not None:
            queue_lengths.append(float(sample["processor_queue_length"]))
        if sample.get("context_switches_per_sec") is not None:
            ctx_switches.append(float(sample["context_switches_per_sec"]))

        emus = sample.get("emulators") or []
        running_counts.append(float(len(emus)))
        if emus:
            single_core_emus = [e for e in emus if e.get("mask_bits") == 1]
            bound_ratios.append(len(single_core_emus) / len(emus) * 100.0)
            core_occupancy: dict[int, int] = {}
            for emu in single_core_emus:
                bits = emu.get("pinned_cpus") or []
                if len(bits) == 1:
                    core_occupancy[bits[0]] = core_occupancy.get(bits[0], 0) + 1
            max_collision_counts.append(float(max(core_occupancy.values())) if core_occupancy else 0.0)

            sat_count = 0
            cpu_samples_in_tick = 0
            for emu in emus:
                vcpu = emu.get("configured_vcpus")
                mask_bits = emu.get("mask_bits") or 0
                if isinstance(vcpu, int) and mask_bits > 0 and mask_bits < vcpu:
                    mismatched_vcpu_samples += 1
                cpu_pct = emu.get("cpu_pct")
                if cpu_pct is not None:
                    cpu_samples_in_tick += 1
                    per_emu_cpu_pcts.append(float(cpu_pct))
                    allowed_pct = max(1, mask_bits) * 100.0
                    saturation = min(100.0, (float(cpu_pct) / allowed_pct) * 100.0)
                    per_emu_saturations.append(saturation)
                    if saturation >= 90.0:
                        sat_count += 1
            if cpu_samples_in_tick > 0:
                saturated_emu_ratios.append((sat_count / cpu_samples_in_tick) * 100.0)

    probe_latencies = [float(p["latency_ms"]) for p in guest_probes if p.get("ok")]
    probe_loads = [float(p["load1"]) for p in guest_probes if p.get("ok") and p.get("load1") is not None]
    probe_runnables = [float(p["runnable"]) for p in guest_probes if p.get("ok") and p.get("runnable") is not None]
    probe_total = len(guest_probes)
    probe_failed = sum(1 for p in guest_probes if not p.get("ok"))
    probe_timeouts = sum(1 for p in guest_probes if p.get("timeout"))

    observed_nodes = sorted({
        int(e["node_id"]) for s in samples for e in (s.get("emulators") or []) if "node_id" in e
    })
    vcpu_distribution: dict[str, int] = {}
    for node_id in observed_nodes:
        key = str(vcpu_map.get(node_id, "unknown"))
        vcpu_distribution[key] = vcpu_distribution.get(key, 0) + 1

    return {
        "schema_version": 1,
        "label": label,
        "started_at": start_dt.isoformat(),
        "ended_at": end_dt.isoformat(),
        "duration_seconds": duration_seconds,
        "sample_count": len(samples),
        "environment": {
            "logical_processors": logical_processors,
            "cpu_affinity_enabled_in_config": cpu_affinity_config,
            "ldconsole_path": ldconsole_path,
            "observed_emulator_count": len(observed_nodes),
            "observed_vcpu_distribution": vcpu_distribution,
            "vcpu_exceeds_affinity_mask_samples": mismatched_vcpu_samples,
        },
        "host": {
            "total_cpu_pct": summarize_series(host_total_cpu),
            "core_imbalance_stddev_pct": summarize_series(core_stddevs),
            "core_spread_max_minus_min_pct": summarize_series(core_spreads),
            "hot_cores_ge90_ratio_pct": summarize_series(hot_core_ratios),
            "idle_cores_le10_ratio_pct": summarize_series(idle_core_ratios),
            "processor_queue_length": summarize_series(queue_lengths),
            "processor_queue_per_cpu": summarize_series(
                [q / max(1, logical_processors) for q in queue_lengths]
            ),
            "context_switches_per_sec": summarize_series(ctx_switches),
            "per_core_avg_pct": [round(statistics.fmean(vals), 2) for vals in per_core_accum if vals],
        },
        "emulators": {
            "running_count": summarize_series(running_counts),
            "single_core_bound_ratio_pct": summarize_series(bound_ratios),
            "max_emulators_per_pinned_core": summarize_series(max_collision_counts),
            "per_emulator_cpu_pct": summarize_series(per_emu_cpu_pcts),
            "per_emulator_allowed_core_saturation_pct": summarize_series(per_emu_saturations),
            "saturated_emulators_ge90_ratio_pct": summarize_series(saturated_emu_ratios),
        },
        "guest_probes": {
            "total": probe_total,
            "failed": probe_failed,
            "timeouts": probe_timeouts,
            "failure_rate_pct": round((probe_failed / probe_total) * 100.0, 2) if probe_total else None,
            "timeout_rate_pct": round((probe_timeouts / probe_total) * 100.0, 2) if probe_total else None,
            "latency_ms": summarize_series(probe_latencies),
            "guest_load1": summarize_series(probe_loads),
            "guest_runnable": summarize_series(probe_runnables),
        },
        "business_metrics": business_metrics,
        "core_agent_logs": core_logs,
    }


def _get_nested(data: dict[str, Any], path: tuple[str, ...]) -> float | None:
    cur: Any = data
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    if cur is None or isinstance(cur, bool):
        return None
    try:
        val = float(cur)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _fmt_num(value: float | None, unit: str = "") -> str:
    if value is None:
        return "-"
    text = f"{value:.2f}" if abs(value) < 1000 else f"{value:.1f}"
    return f"{text}{unit}"


def format_single_report(report: dict[str, Any]) -> str:
    env = report["environment"]
    host = report["host"]
    emus = report["emulators"]
    probes = report["guest_probes"]
    biz = report["business_metrics"]
    logs = report["core_agent_logs"]
    lines = [
        f"================ CPU 调度质量测量报告 [{report['label']}] ================",
        f"采样时段: {report['started_at']} ~ {report['ended_at']} ({report['duration_seconds']}s, 共 {report['sample_count']} 帧)",
        f"宿主机环境: {env['logical_processors']} 逻辑核 | 配置 cpu_affinity_enabled={env['cpu_affinity_enabled_in_config']} | 观察到实例数={env['observed_emulator_count']} | 实例 vCPU 分布={env['observed_vcpu_distribution']}",
    ]
    if env.get("vcpu_exceeds_affinity_mask_samples", 0) > 0:
        lines.append(
            f"[警告] 检测到 {env['vcpu_exceeds_affinity_mask_samples']} 次“实例配置 vCPU 数 > 绑定核心数”样本，可能引发 VirtualBox 自旋锁饥饿！"
        )
    lines.extend([
        "",
        "【1. 宿主机调度层】",
        f"  总 CPU 利用率        : avg={_fmt_num(host['total_cpu_pct']['avg'], '%')}  p95={_fmt_num(host['total_cpu_pct']['p95'], '%')}  max={_fmt_num(host['total_cpu_pct']['max'], '%')}",
        f"  核心负载均衡(StdDev) : avg={_fmt_num(host['core_imbalance_stddev_pct']['avg'], '%')}  p95={_fmt_num(host['core_imbalance_stddev_pct']['p95'], '%')} (越低越均衡)",
        f"  单核极差(Max-Min)    : avg={_fmt_num(host['core_spread_max_minus_min_pct']['avg'], '%')}  满载核(>=90%)占比={_fmt_num(host['hot_cores_ge90_ratio_pct']['avg'], '%')}",
        f"  CPU 就绪队列长度     : avg={_fmt_num(host['processor_queue_length']['avg'])}  p95={_fmt_num(host['processor_queue_length']['p95'])}  max={_fmt_num(host['processor_queue_length']['max'])} (每核均值={_fmt_num(host['processor_queue_per_cpu']['avg'])})",
        f"  上下文切换/秒        : avg={_fmt_num(host['context_switches_per_sec']['avg'])}  p95={_fmt_num(host['context_switches_per_sec']['p95'])}",
        "",
        "【2. 模拟器进程层 (LdVBoxHeadless / Ld9BoxHeadless)】",
        f"  同时在线实例数       : avg={_fmt_num(emus['running_count']['avg'])}  max={_fmt_num(emus['running_count']['max'])}",
        f"  单核绑定覆盖率       : avg={_fmt_num(emus['single_core_bound_ratio_pct']['avg'], '%')}  单核最大挤占数={_fmt_num(emus['max_emulators_per_pinned_core']['max'])}",
        f"  单实例 CPU 消耗      : avg={_fmt_num(emus['per_emulator_cpu_pct']['avg'], '%')}  p95={_fmt_num(emus['per_emulator_cpu_pct']['p95'], '%')} (按单核=100%计)",
        f"  允许核心饱和度       : avg={_fmt_num(emus['per_emulator_allowed_core_saturation_pct']['avg'], '%')}  p95={_fmt_num(emus['per_emulator_allowed_core_saturation_pct']['p95'], '%')}  打满(>=90%)实例占比={_fmt_num(emus['saturated_emulators_ge90_ratio_pct']['avg'], '%')}",
        "",
        "【3. 安卓端响应探测 (只读 cat /proc/loadavg)】",
        f"  探测总次数 / 失败率  : {probes['total']} 次 | 失败={probes['failed']} ({_fmt_num(probes['failure_rate_pct'], '%')}) | 超时={probes['timeouts']} ({_fmt_num(probes['timeout_rate_pct'], '%')})",
        f"  往返延迟 (ms)        : p50={_fmt_num(probes['latency_ms']['p50'], 'ms')}  p95={_fmt_num(probes['latency_ms']['p95'], 'ms')}  p99={_fmt_num(probes['latency_ms']['p99'], 'ms')}  max={_fmt_num(probes['latency_ms']['max'], 'ms')}",
        f"  安卓 Load1 / 就绪数  : load1 avg={_fmt_num(probes['guest_load1']['avg'])} p95={_fmt_num(probes['guest_load1']['p95'])} | runnable avg={_fmt_num(probes['guest_runnable']['avg'])}",
    ])

    if biz.get("available"):
        lines.append("")
        lines.append("【4. 生产业务结果 (只读 SQLite 窗口增量)】")
        if "deltas" in biz:
            d = biz["deltas"]
            lines.append(
                f"  吞吐与稳定性         : 完成={d['success_count']} ({_fmt_num(biz.get('completions_per_hour'))}/h) | "
                f"卡死重启={d['reboot_count']} ({_fmt_num(biz.get('reboots_per_hour'))}/h) | "
                f"超时={d['timeout_count']} ({_fmt_num(biz.get('timeouts_per_hour'))}/h)"
            )
            lines.append(
                f"  平均成功轮次耗时     : {_fmt_num(biz.get('avg_success_duration_seconds'), 's')} (样本={d['mode_success_count']})"
            )
        if "detection_events" in biz:
            det = biz["detection_events"]
            lines.append(
                f"  巡检检测统计         : 总检测={det['total']} | 触发重启={det['need_reboot']} | 检出完成={det['need_quit']}"
            )

    if logs.get("available"):
        lines.append("")
        lines.append("【5. Core Agent 日志统计 (窗口内)】")
        lines.append(
            f"  绑核成功/告警        : finished={logs['affinity_finished']} | warning={logs['affinity_warnings']} {logs['affinity_warning_codes']}"
        )
        lines.append(
            f"  命令与抓图异常       : command_failed={logs['command_failed']} | timeout={logs['cmd_timeouts']} | raw_screenshot_fallback={logs['raw_screenshot_fallbacks']}"
        )

    return "\n".join(lines)


COMPARISON_SPECS: tuple[tuple[str, tuple[str, ...], str, str, float], ...] = (
    ("完成吞吐 (次/小时)", ("business_metrics", "completions_per_hour"), "/h", "higher", 3.0),
    ("平均成功耗时 (秒)", ("business_metrics", "avg_success_duration_seconds"), "s", "lower", 2.5),
    ("卡死重启率 (次/小时)", ("business_metrics", "reboots_per_hour"), "/h", "lower", 3.0),
    ("超时率 (次/小时)", ("business_metrics", "timeouts_per_hour"), "/h", "lower", 2.5),
    ("ADB 探测 P95 延迟", ("guest_probes", "latency_ms", "p95"), "ms", "lower", 2.0),
    ("ADB 探测失败率", ("guest_probes", "failure_rate_pct"), "%", "lower", 2.0),
    ("安卓 Load1 均值", ("guest_probes", "guest_load1", "avg"), "", "lower", 1.0),
    ("单实例 CPU 消耗均值", ("emulators", "per_emulator_cpu_pct", "avg"), "%", "lower", 1.5),
    ("实例核心打满(>=90%)占比", ("emulators", "saturated_emulators_ge90_ratio_pct", "avg"), "%", "lower", 2.0),
    ("宿主机就绪队列均值", ("host", "processor_queue_length", "avg"), "", "lower", 1.5),
    ("核心负载均衡 StdDev", ("host", "core_imbalance_stddev_pct", "avg"), "%", "lower", 1.0),
    ("满载核(>=90%)占比", ("host", "hot_cores_ge90_ratio_pct", "avg"), "%", "lower", 1.5),
    ("上下文切换/秒均值", ("host", "context_switches_per_sec", "avg"), "", "lower", 0.5),
)


def compare_reports(base: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    score_base = 0.0
    score_cand = 0.0
    for title, path, unit, better_dir, weight in COMPARISON_SPECS:
        a = _get_nested(base, path)
        b = _get_nested(cand, path)
        if a is None or b is None:
            continue
        delta = b - a
        rel_pct = ((delta / abs(a)) * 100.0) if abs(a) > 1e-9 else (0.0 if abs(b) <= 1e-9 else 100.0)
        # Treat <3% relative difference (and tiny absolute difference) as tie/noise.
        if abs(rel_pct) < 3.0 and abs(delta) < 0.5:
            winner = "tie"
        elif (better_dir == "higher" and delta > 0) or (better_dir == "lower" and delta < 0):
            winner = "candidate"
            score_cand += weight
        else:
            winner = "baseline"
            score_base += weight
        rows.append({
            "metric": title,
            "unit": unit,
            "better": better_dir,
            "baseline": round(a, 3),
            "candidate": round(b, 3),
            "delta": round(delta, 3),
            "delta_pct": round(rel_pct, 2),
            "winner": winner,
            "weight": weight,
        })

    if score_cand > score_base + 1.0:
        verdict = f"候选方案 [{cand.get('label', 'B')}] 综合更优 ({score_cand:.1f} vs {score_base:.1f})"
    elif score_base > score_cand + 1.0:
        verdict = f"基线方案 [{base.get('label', 'A')}] 综合更优 ({score_base:.1f} vs {score_cand:.1f})"
    else:
        verdict = f"两方案接近/无显著差距 ({base.get('label', 'A')}={score_base:.1f}, {cand.get('label', 'B')}={score_cand:.1f})"

    return {
        "baseline_label": base.get("label", "baseline"),
        "candidate_label": cand.get("label", "candidate"),
        "baseline_score": round(score_base, 2),
        "candidate_score": round(score_cand, 2),
        "verdict": verdict,
        "rows": rows,
    }


def format_comparison(comparison: dict[str, Any], base: dict[str, Any], cand: dict[str, Any]) -> str:
    la = comparison["baseline_label"]
    lb = comparison["candidate_label"]
    lines = [
        f"================ A/B 调度对比: [{la}] vs [{lb}] ================",
        f"基线 [{la}]: 时长 {base.get('duration_seconds')}s, 平均在线 {_fmt_num(_get_nested(base, ('emulators', 'running_count', 'avg')))} 台, 单核绑定占比 {_fmt_num(_get_nested(base, ('emulators', 'single_core_bound_ratio_pct', 'avg')), '%')}",
        f"候选 [{lb}]: 时长 {cand.get('duration_seconds')}s, 平均在线 {_fmt_num(_get_nested(cand, ('emulators', 'running_count', 'avg')))} 台, 单核绑定占比 {_fmt_num(_get_nested(cand, ('emulators', 'single_core_bound_ratio_pct', 'avg')), '%')}",
        "",
        f"{'指标':<24} | {la:<14} | {lb:<14} | {'变化':<16} | 判定",
        "-" * 88,
    ]
    for row in comparison["rows"]:
        u = row["unit"]
        a_str = _fmt_num(row["baseline"], u)
        b_str = _fmt_num(row["candidate"], u)
        sign = "+" if row["delta"] >= 0 else ""
        delta_str = f"{sign}{row['delta']:.2f} ({sign}{row['delta_pct']:.1f}%)"
        tag = {"candidate": f"{lb} 胜", "baseline": f"{la} 胜", "tie": "持平"}[row["winner"]]
        lines.append(f"{row['metric']:<24} | {a_str:<14} | {b_str:<14} | {delta_str:<16} | {tag}")
    lines.extend([
        "-" * 88,
        f"综合结论: {comparison['verdict']}",
    ])
    return "\n".join(lines)


def _resolve_paths(args: argparse.Namespace) -> tuple[Path, str, str, bool | None]:
    project_dir = Path(args.project_dir).resolve()
    core_agent_path = Path(args.core_agent_config).resolve() if args.core_agent_config else project_dir / "core_agent.json"
    explicit_ldconsole = bool(args.ldconsole)
    ldconsole = args.ldconsole
    ldexe = args.ldexe
    affinity_enabled: bool | None = None
    if core_agent_path.is_file():
        try:
            raw = json.loads(core_agent_path.read_text(encoding="utf-8-sig"))
            paths = raw.get("paths") if isinstance(raw.get("paths"), dict) else {}
            if not ldconsole and isinstance(paths.get("ldconsole"), str):
                ldconsole = paths["ldconsole"]
            if not ldexe and not explicit_ldconsole and isinstance(paths.get("ldexe"), str):
                ldexe = paths["ldexe"]
            if isinstance(raw.get("cpu_affinity_enabled"), bool):
                affinity_enabled = raw["cpu_affinity_enabled"]
        except Exception:
            pass
    if not ldconsole:
        raise SystemExit("未找到 ldconsole.exe 路径，请通过 --ldconsole 或 --core-agent-config 指定。")
    if not ldexe:
        candidate_ldexe = Path(ldconsole).resolve().parent / "ld.exe"
        if candidate_ldexe.is_file():
            ldexe = str(candidate_ldexe)
    return project_dir, ldconsole, ldexe or "", affinity_enabled


def run_benchmark(args: argparse.Namespace) -> int:
    project_dir, ldconsole_path, ldexe_path, affinity_enabled = _resolve_paths(args)
    metrics_db = Path(args.metrics_db) if args.metrics_db else project_dir / "data" / "ldplayer2_metrics.sqlite3"
    events_db = Path(args.events_db) if args.events_db else project_dir / "data" / "ldplayer2_operational_events.sqlite3"
    logs_dir = Path(args.logs_dir) if args.logs_dir else project_dir / "data" / "logs"

    vcpu_map = load_emulator_vcpu_map(ldconsole_path)
    sampler = WindowsHostSampler()
    start_dt = datetime.now()
    start_snap = snapshot_metrics_db(metrics_db)

    print(
        f"[开始采样] label={args.label} duration={args.duration}s interval={args.interval}s "
        f"logical_cpus={sampler.logical_processors} cpu_affinity_enabled={affinity_enabled} "
        f"adb_probe={'off' if args.no_adb_probe or not ldexe_path else f'every {args.probe_interval}s'}",
        flush=True,
    )
    print("提示: 全程只读，不修改模拟器/配置/数据库；按 Ctrl+C 可提前结束并输出当前完整报告。", flush=True)

    samples: list[dict[str, Any]] = []
    guest_probes: list[dict[str, Any]] = []
    prev_cpu_times = sampler.read_per_cpu_times()
    prev_proc_times: dict[int, tuple[float, int, int]] = {}
    probe_cursor = 0
    started_mono = time.monotonic()
    deadline = started_mono + args.duration
    next_probe_at = started_mono + min(args.probe_interval, max(2.0, args.interval))
    next_progress_at = started_mono + max(5.0, args.progress_interval)

    try:
        while True:
            now_mono = time.monotonic()
            remaining = deadline - now_mono
            if remaining <= 0:
                break
            time.sleep(min(args.interval, remaining))
            tick_mono = time.monotonic()

            curr_cpu_times = sampler.read_per_cpu_times()
            per_cpu_pct = compute_per_cpu_utilization(prev_cpu_times, curr_cpu_times)
            prev_cpu_times = curr_cpu_times
            pdh_vals = sampler.collect_pdh()

            try:
                records = query_list2(ldconsole_path)
            except Exception as error:
                records = {}
                print(f"[警告] ldconsole list2 失败: {error}", file=sys.stderr, flush=True)

            emulators_tick: list[dict[str, Any]] = []
            seen_pids: set[int] = set()
            for node_id, rec in sorted(records.items()):
                if rec.vbox_pid is None:
                    continue
                proc = sampler.read_process(rec.vbox_pid)
                if proc is None:
                    continue
                seen_pids.add(proc.pid)
                cpu_pct: float | None = None
                kernel_share_pct: float | None = None
                prev = prev_proc_times.get(proc.pid)
                if prev is not None:
                    dt = tick_mono - prev[0]
                    if dt > 0.05:
                        dk = max(0, proc.kernel_100ns - prev[1])
                        du = max(0, proc.user_100ns - prev[2])
                        d_total_sec = (dk + du) / 1e7
                        cpu_pct = round((d_total_sec / dt) * 100.0, 2)
                        if dk + du > 0:
                            kernel_share_pct = round((dk / (dk + du)) * 100.0, 2)
                prev_proc_times[proc.pid] = (tick_mono, proc.kernel_100ns, proc.user_100ns)
                pinned_cpus = _mask_bits(proc.process_mask)
                emulators_tick.append({
                    "node_id": node_id,
                    "pid": proc.pid,
                    "executable": proc.executable_name,
                    "android_started": rec.android_started,
                    "starting": rec.starting,
                    "configured_vcpus": vcpu_map.get(node_id),
                    "mask": f"0x{proc.process_mask:X}",
                    "mask_bits": len(pinned_cpus),
                    "pinned_cpus": pinned_cpus if len(pinned_cpus) <= 4 else [],
                    "cpu_pct": cpu_pct,
                    "kernel_share_pct": kernel_share_pct,
                })

            for stale_pid in list(prev_proc_times):
                if stale_pid not in seen_pids:
                    prev_proc_times.pop(stale_pid, None)

            samples.append({
                "t": round(tick_mono - started_mono, 2),
                "per_cpu_pct": per_cpu_pct,
                "pdh_total_cpu_pct": pdh_vals.get("total_cpu_pct"),
                "processor_queue_length": pdh_vals.get("processor_queue_length"),
                "context_switches_per_sec": pdh_vals.get("context_switches_per_sec"),
                "emulators": emulators_tick,
            })

            if not args.no_adb_probe and ldexe_path and tick_mono >= next_probe_at:
                next_probe_at = tick_mono + args.probe_interval
                ready_nodes = sorted(e["node_id"] for e in emulators_tick if e["android_started"])
                if ready_nodes:
                    batch_size = min(args.probe_batch, len(ready_nodes))
                    targets = [ready_nodes[(probe_cursor + i) % len(ready_nodes)] for i in range(batch_size)]
                    probe_cursor = (probe_cursor + batch_size) % len(ready_nodes)
                    for target_node in targets:
                        if time.monotonic() >= deadline:
                            break
                        guest_probes.append(probe_guest_loadavg(ldexe_path, target_node, timeout=args.probe_timeout))

            if tick_mono >= next_progress_at:
                next_progress_at = tick_mono + max(5.0, args.progress_interval)
                elapsed = int(tick_mono - started_mono)
                cpu_avg = statistics.fmean(per_cpu_pct) if per_cpu_pct else 0.0
                cpu_std = statistics.pstdev(per_cpu_pct) if len(per_cpu_pct) > 1 else 0.0
                bound_n = sum(1 for e in emulators_tick if e["mask_bits"] == 1)
                qlen = pdh_vals.get("processor_queue_length")
                recent_lat = [p["latency_ms"] for p in guest_probes[-12:] if p.get("ok")]
                lat_p95 = percentile(recent_lat, 95.0)
                print(
                    f"[进度 {elapsed:4d}s/{int(args.duration)}s] 在线={len(emulators_tick)} (单核绑={bound_n}) | "
                    f"CPU={cpu_avg:5.1f}% std={cpu_std:4.1f}% | 队列={_fmt_num(qlen)} | "
                    f"近期ADB P95={_fmt_num(lat_p95, 'ms')}",
                    flush=True,
                )
    except KeyboardInterrupt:
        print("\n[收到中断] 正在汇总已采集样本...", flush=True)
    finally:
        sampler.close()

    end_dt = datetime.now()
    end_snap = snapshot_metrics_db(metrics_db)
    business_metrics = collect_db_window_summary(metrics_db, events_db, start_snap, end_snap, start_dt, end_dt)
    core_logs = scan_core_agent_logs(logs_dir, start_dt, end_dt)

    report = aggregate_report(
        label=args.label,
        start_dt=start_dt,
        end_dt=end_dt,
        logical_processors=sampler.logical_processors,
        cpu_affinity_config=affinity_enabled,
        ldconsole_path=ldconsole_path,
        samples=samples,
        guest_probes=guest_probes,
        vcpu_map=vcpu_map,
        business_metrics=business_metrics,
        core_logs=core_logs,
    )
    if args.save_raw:
        report["raw_samples"] = samples
        report["raw_guest_probes"] = guest_probes

    print()
    print(format_single_report(report))

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[已保存报告] {out_path.resolve()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LDPlayer2 生产负载 CPU 调度质量测量与 A/B 对比脚本（全程只读）",
    )
    parser.add_argument("--compare", nargs=2, metavar=("BASELINE_JSON", "CANDIDATE_JSON"), help="对比两份已保存的 JSON 报告")
    parser.add_argument("--label", default="run", help="本次采样标签，例如 affinity_off 或 affinity_on")
    parser.add_argument("--duration", type=float, default=600.0, help="采样总时长（秒），默认 600 秒（建议生产测 900~1800 秒）")
    parser.add_argument("--interval", type=float, default=2.0, help="宿主机与进程采样间隔（秒），默认 2.0")
    parser.add_argument("--progress-interval", type=float, default=15.0, help="终端进度打印间隔（秒），默认 15.0")
    parser.add_argument("--probe-interval", type=float, default=10.0, help="安卓只读响应探测间隔（秒），默认 10.0")
    parser.add_argument("--probe-batch", type=int, default=4, help="每轮轮询探测的在线实例上限，默认 4")
    parser.add_argument("--probe-timeout", type=float, default=5.0, help="单次安卓探测超时（秒），默认 5.0")
    parser.add_argument("--no-adb-probe", action="store_true", help="跳过安卓端 ld.exe 探测，仅采集宿主机与业务指标")
    parser.add_argument("--project-dir", default=str(PROJECT_ROOT), help="项目根目录（用于自动发现 core_agent.json / data/）")
    parser.add_argument("--core-agent-config", default="", help="指定 core_agent.json 路径")
    parser.add_argument("--ldconsole", default="", help="显式指定 ldconsole.exe 路径")
    parser.add_argument("--ldexe", default="", help="显式指定 ld.exe 路径")
    parser.add_argument("--metrics-db", default="", help="显式指定 ldplayer2_metrics.sqlite3 路径")
    parser.add_argument("--events-db", default="", help="显式指定 ldplayer2_operational_events.sqlite3 路径")
    parser.add_argument("--logs-dir", default="", help="显式指定 data/logs 目录")
    parser.add_argument("--output", default="", help="输出 JSON 报告路径（可用于后续 --compare）")
    parser.add_argument("--save-raw", action="store_true", help="同时将逐帧原始样本写入 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.compare:
        base_path, cand_path = Path(args.compare[0]), Path(args.compare[1])
        base = json.loads(base_path.read_text(encoding="utf-8-sig"))
        cand = json.loads(cand_path.read_text(encoding="utf-8-sig"))
        comparison = compare_reports(base, cand)
        print(format_comparison(comparison, base, cand))
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n[已保存对比结果] {out_path.resolve()}")
        return 0
    if args.duration <= 0 or args.interval <= 0:
        parser.error("--duration 与 --interval 必须大于 0")
    return run_benchmark(args)


if __name__ == "__main__":
    raise SystemExit(main())
