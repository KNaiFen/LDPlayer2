"""Read-only guest and host memory sampling primitives."""
from __future__ import annotations

from collections import OrderedDict
import asyncio
from dataclasses import asdict, dataclass, field
import ctypes
from functools import lru_cache
import os
from pathlib import Path
import re
from time import monotonic, time
from typing import Any


GUEST_MEMORY_SAMPLE_CMD = (
    "echo __MEMINFO__; cat /proc/meminfo; "
    "echo __VMSTAT__; cat /proc/vmstat; "
    "echo __DMESG__; dmesg | grep -iE 'lowmemorykiller|oom-killer|Out of memory|Killed process' | tail -n 64"
)
_MIB = 1024 * 1024
_RAM_SIZE_RE = re.compile(r"\bRamSize\s+<integer>\s*=\s*0x([0-9a-fA-F]+)")
_PRIVATE_PAGES_RE = re.compile(r"/PGM/Page/cPrivatePages\s+(\d+)\s+count\b")
_TIMESTAMP_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})\.(\d{1,9})", re.MULTILINE)
_DMESG_TIMESTAMP_RE = re.compile(r"^\s*\[?(\d+(?:\.\d+)?)\]?\s*(.*)$")
_LMK_RE = re.compile(r"lowmemorykiller|oom-killer|out of memory|killed process", re.IGNORECASE)
_CRASH_MARKER_RE = re.compile(r"rtR3WinUnhandledXcptFilter|Xcpt PC|ExceptionCode|FatalError", re.IGNORECASE)
_CRASH_EXCEPTION_RE = re.compile(r"ExceptionCode\s*[:=]?\s*((?:0x)?[0-9a-f]+)\b", re.I)
_CRASH_PC_RE = re.compile(r"Xcpt PC\s*[:=]?\s*((?:0x)?[0-9a-f]+)\b", re.I)
_CRASH_QUEUE_RE = re.compile(r"queue[\s_]*serial[\s_:]*index\s*[:=]?\s*(0x[0-9a-f]+|\d+)", re.I)
_CRASH_MODULE_RE = re.compile(r"(?i)\b([A-Za-z0-9_.+-]+\.(?:dll|so))\b")
_VBOX_LINE_PREFIX = r"(?:\d{2}:\d{2}:\d{2}\.\d{1,9}\s+)?"
_CRASH_STARRED_MODULE_RE = re.compile(
    rf"(?i)^\s*{_VBOX_LINE_PREFIX}[0-9a-f]+\.\.[0-9a-f]+\*.*?\b([A-Za-z0-9_.+-]+\.(?:dll|so))\b"
)
_CRASH_MODULE_ROW_RE = re.compile(rf"(?i)^\s*{_VBOX_LINE_PREFIX}[0-9a-f]+\.\.[0-9a-f]+\*?")
_CRASH_LOADED_MODULES_RE = re.compile(rf"(?im)^\s*{_VBOX_LINE_PREFIX}Loaded Modules:\s*$")
_CRASH_NEXT_SECTION_RE = re.compile(
    rf"(?im)^\s*{_VBOX_LINE_PREFIX}(?:Xcpt PC|Stack\b|Potential code addresses)[^\n]*$"
)
_CRASH_HEADER_BOUNDARY_RE = re.compile(rf"(?im)^\s*{_VBOX_LINE_PREFIX}(?:Stack\b|Loaded Modules:)")


@dataclass(frozen=True)
class VBoxMemoryLogSummary:
    ram_size_mb: int | None
    guest_phys_peak_mib: float | None
    vbox_duration_sec: float | None
    log_mtime_ns: int
    parse_quality: str


@dataclass(frozen=True)
class VBoxCrashFingerprint:
    crashed: bool
    exception_code: str | None
    xcpt_pc: str | None
    fault_module: str | None
    queue_serial_index: str | None
    summary_line: str | None
    log_name: str
    log_mtime_ns: int


def inspect_vbox_crash_log(
    node_id: int,
    *,
    headless_root: Path | None = None,
    install_dir: Path | None = None,
    fresh_window_seconds: int = 300,
    max_tail_bytes: int = 524288,
) -> VBoxCrashFingerprint | None:
    candidates: list[Path] = []
    if headless_root is not None:
        base = Path(headless_root) / f"leidian{node_id}" / "Logs"
        candidates.extend((base / "VBox.log", base / "VBox.log.1", base / "VBox.log.2"))
    if install_dir is not None:
        base = Path(install_dir) / "vms" / f"leidian{node_id}" / "Logs"
        candidates.extend((base / "VBox.log", base / "VBox.log.1", base / "VBox.log.2"))
    now = time()
    available: list[tuple[int, Path, int]] = []
    for path in candidates:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if fresh_window_seconds > 0 and now - stat.st_mtime > fresh_window_seconds:
            continue
        available.append((stat.st_mtime_ns, path, stat.st_size))
    if not available:
        return None
    available.sort(key=lambda entry: entry[0], reverse=True)
    active_dir = available[0][1].parent
    for mtime_ns, path, size in available:
        if path.parent != active_dir:
            continue
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, size - max_tail_bytes))
                tail = stream.read(max_tail_bytes).decode("utf-8", errors="replace")
        except FileNotFoundError:
            continue
        marker = _CRASH_MARKER_RE.search(tail)
        if not marker:
            continue
        excerpt = tail[marker.start():]
        exception = _CRASH_EXCEPTION_RE.search(excerpt)
        pc = _CRASH_PC_RE.search(excerpt)
        queue = _CRASH_QUEUE_RE.search(tail)
        module = None
        if pc:
            line_end = excerpt.find("\n", pc.end())
            pc_line = excerpt[pc.end():line_end if line_end >= 0 else len(excerpt)]
            module = _CRASH_MODULE_RE.search(pc_line)
        if module is None:
            loaded = _CRASH_LOADED_MODULES_RE.search(excerpt)
            if loaded:
                modules = excerpt[loaded.end():]
                next_section = _CRASH_NEXT_SECTION_RE.search(modules)
                module_rows = modules[:next_section.start()] if next_section else modules
                for line in module_rows.splitlines():
                    if not _CRASH_MODULE_ROW_RE.match(line):
                        if line.strip():
                            break
                        continue
                    module = _CRASH_STARRED_MODULE_RE.search(line)
                    if module:
                        break
        if module is None:
            boundary = _CRASH_HEADER_BOUNDARY_RE.search(excerpt)
            header = excerpt[:boundary.start()] if boundary else excerpt[:4096]
            module = _CRASH_MODULE_RE.search(header)
        summary = " ".join([marker.group(), *(m.group(1) for m in (exception, pc, module, queue) if m)])
        return VBoxCrashFingerprint(
            crashed=True,
            exception_code=exception.group(1).lower() if exception else None,
            xcpt_pc=pc.group(1).lower() if pc else None,
            fault_module=module.group(1) if module else None,
            queue_serial_index=queue.group(1).lower() if queue else None,
            summary_line=summary[:300],
            log_name=path.name,
            log_mtime_ns=mtime_ns,
        )
    return None


async def inspect_vbox_crash_logs(payload: dict, *, test_mode: bool, kit) -> dict:
    if payload.keys() - {"node_ids", "fresh_window_seconds"}:
        raise ValueError("inspect_vbox_crash_logs does not accept paths or other fields")
    nodes = payload.get("node_ids")
    if (not isinstance(nodes, list) or not 1 <= len(nodes) <= 8
            or any(type(node) is not int or node < 0 for node in nodes)):
        raise ValueError("node_ids must contain 1 to 8 non-negative integers")
    window = payload.get("fresh_window_seconds", 300)
    if type(window) is not int or not 0 <= window <= 600:
        raise ValueError("fresh_window_seconds must be an integer from 0 to 600")
    if test_mode:
        return {"ok": True, "test_mode": True, "supported": False, "items": []}
    items = []
    for node_id in dict.fromkeys(nodes):
        try:
            fingerprint = await asyncio.to_thread(
                inspect_vbox_crash_log, node_id, headless_root=Path(kit.work) / "headless",
                install_dir=kit.install, fresh_window_seconds=window,
            )
        except (OSError, ValueError):
            items.append({"node_id": node_id, "crashed": False, "error_code": "inspection_failed"})
        else:
            items.append({"node_id": node_id, **(asdict(fingerprint) if fingerprint else {"crashed": False})})
    return {"ok": True, "supported": True, "items": items}


def find_vbox_log_path(
    node_id: int,
    *,
    headless_root: Path | None = None,
    install_dir: Path | None = None,
) -> Path | None:
    candidates = []
    if headless_root is not None:
        candidates.append(Path(headless_root) / f"leidian{node_id}" / "Logs" / "VBox.log")
    if install_dir is not None:
        candidates.append(Path(install_dir) / "vms" / f"leidian{node_id}" / "Logs" / "VBox.log")
    existing = []
    for candidate in candidates:
        try:
            if candidate.is_file():
                existing.append((candidate.stat().st_mtime_ns, candidate))
        except OSError:
            continue
    return max(existing, default=(0, None))[1]


def parse_vbox_log_memory_summary(log_path: Path) -> VBoxMemoryLogSummary | None:
    try:
        path = Path(log_path).resolve()
        stat = path.stat()
        # Windows 短时间等长重写小日志可能保留相同时间戳。
        scan = _scan_vbox_log if stat.st_size < 4096 and time() - stat.st_mtime < 0.1 else _cached_vbox_log
        return scan(path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _scan_vbox_log(path: Path, mtime_ns: int, size: int) -> VBoxMemoryLogSummary:
    ram_size_mb = peak = shutdown_match = latest = None
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if ram_size_mb is None and "RamSize" in line and (match := _RAM_SIZE_RE.search(line)):
                ram_size_mb = int(match[1], 16) // _MIB
            if "cPrivatePages" in line:
                for match in _PRIVATE_PAGES_RE.finditer(line):
                    peak = max(peak or 0, int(match[1]))
            if match := _TIMESTAMP_RE.match(line):
                latest = match
                if "TERMINATED" in line or "POWERING_OFF" in line:
                    shutdown_match = match
    guest_phys_peak_mib = round(peak * 4.0 / 1024.0, 2) if peak is not None else None
    timestamp = shutdown_match or latest
    duration = None
    if timestamp:
        hours, minutes, seconds = (int(timestamp.group(index)) for index in (1, 2, 3))
        fraction = float("0." + timestamp.group(4))
        duration = hours * 3600 + minutes * 60 + seconds + fraction
    quality = "complete" if all(value is not None for value in (ram_size_mb, guest_phys_peak_mib, duration)) else "partial"
    return VBoxMemoryLogSummary(ram_size_mb, guest_phys_peak_mib, duration, mtime_ns, quality)


_cached_vbox_log = lru_cache(maxsize=128)(_scan_vbox_log)


def find_best_vbox_log_summary(
    node_id: int,
    *,
    headless_root: Path | None = None,
    install_dir: Path | None = None,
    include_rotated: bool = False,
    rotated_max_age_seconds: float = 60.0,
    exclude_mtime_ns: int | None = None,
) -> VBoxMemoryLogSummary | None:
    log_path = find_vbox_log_path(node_id, headless_root=headless_root, install_dir=install_dir)
    summary = parse_vbox_log_memory_summary(log_path) if log_path else None
    if summary is not None and summary.parse_quality == "complete" and summary.log_mtime_ns != exclude_mtime_ns:
        return summary
    if not include_rotated:
        return summary

    rotated_path = log_path.parent / "VBox.log.1" if log_path else None
    if rotated_path is None:
        candidates = []
        if headless_root is not None:
            candidates.append(Path(headless_root) / f"leidian{node_id}" / "Logs" / "VBox.log.1")
        if install_dir is not None:
            candidates.append(Path(install_dir) / "vms" / f"leidian{node_id}" / "Logs" / "VBox.log.1")
        existing = []
        for candidate in candidates:
            try:
                if candidate.is_file():
                    existing.append((candidate.stat().st_mtime_ns, candidate))
            except OSError:
                continue
        rotated_path = max(existing, default=(0, None))[1]
    if rotated_path is None:
        return summary
    try:
        rotated_mtime = rotated_path.stat().st_mtime
        if log_path is not None:
            fresh = abs(rotated_mtime - log_path.stat().st_mtime) <= rotated_max_age_seconds
        else:
            fresh = abs(time() - rotated_mtime) <= rotated_max_age_seconds
    except OSError:
        return summary
    if not fresh:
        return summary
    rotated_summary = parse_vbox_log_memory_summary(rotated_path)
    if (
        rotated_summary is not None
        and rotated_summary.parse_quality == "complete"
        and rotated_summary.log_mtime_ns != exclude_mtime_ns
    ):
        return rotated_summary
    return summary


@dataclass(frozen=True)
class GuestMemorySample:
    mem_available_mib: float | None
    low_free_mib: float | None
    counters: dict[str, int]
    lmk_signatures: tuple[str, ...]


@dataclass(frozen=True)
class GuestMemoryDelta:
    mem_available_mib: float | None
    low_free_mib: float | None
    d_pgmajfault: int | None
    d_alloc_stall: int | None
    d_direct_scan: int | None
    d_kswapd_scan: int | None
    d_workingset_refault: int | None
    lmk_kills: int | None
    dmesg_wrapped: bool = False
    counter_reset: bool = False


def _aggregate_vmstat(lines: list[str]) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in lines:
        match = re.match(r"^\s*([A-Za-z0-9_]+)\s+(\d+)\s*$", line)
        if match:
            values[match.group(1)] = int(match.group(2))
    counters = {}
    for key, prefixes in {
        "pgmajfault": ("pgmajfault",),
        "allocstall": ("allocstall",),
        "pgscan_direct": ("pgscan_direct",),
        "pgscan_kswapd": ("pgscan_kswapd",),
        "workingset_refault": ("workingset_refault",),
    }.items():
        matched = [value for name, value in values.items() if any(name.startswith(prefix) for prefix in prefixes)]
        if matched:
            counters[key] = sum(matched)
    return counters


def _lmk_signature(line: str) -> str | None:
    if not _LMK_RE.search(line):
        return None
    normalized = " ".join(line.strip().split())
    match = _DMESG_TIMESTAMP_RE.match(normalized)
    if match:
        return f"{match.group(1)}|{match.group(2)}"
    return normalized


def parse_guest_memory_sample(text: str) -> GuestMemorySample:
    mem_values: dict[str, float] = {}
    for name in ("MemAvailable", "LowFree"):
        match = re.search(rf"(?m)^\s*{name}:\s*(\d+)\s*kB\b", text)
        if match:
            mem_values[name] = int(match.group(1)) / 1024.0
    vmstat_lines = text.split("__VMSTAT__", 1)[-1].split("__DMESG__", 1)[0].splitlines()
    signatures = OrderedDict()
    dmesg = text.split("__DMESG__", 1)[-1] if "__DMESG__" in text else text
    for line in dmesg.splitlines():
        signature = _lmk_signature(line)
        if signature:
            signatures[signature] = None
    return GuestMemorySample(
        mem_values.get("MemAvailable"),
        mem_values.get("LowFree"),
        _aggregate_vmstat(vmstat_lines),
        tuple(signatures)[-64:],
    )


def diff_guest_memory_samples(previous: GuestMemorySample | None, current: GuestMemorySample) -> GuestMemoryDelta:
    if previous is None:
        deltas = {name: None for name in ("pgmajfault", "allocstall", "pgscan_direct", "pgscan_kswapd", "workingset_refault")}
        lmk_kills = None
        wrapped = False
        reset = False
    else:
        reset = False
        deltas = {}
        for name in ("pgmajfault", "allocstall", "pgscan_direct", "pgscan_kswapd", "workingset_refault"):
            old, new = previous.counters.get(name), current.counters.get(name)
            delta = None if old is None or new is None else new - old
            if delta is not None and delta < 0:
                reset = True
                delta = None
            deltas[name] = delta
        old_signatures = set(previous.lmk_signatures)
        current_signatures = set(current.lmk_signatures)
        wrapped = bool(old_signatures and not old_signatures.intersection(current_signatures))
        lmk_kills = None if wrapped else len(current_signatures - old_signatures)
    return GuestMemoryDelta(
        current.mem_available_mib,
        current.low_free_mib,
        deltas["pgmajfault"],
        deltas["allocstall"],
        deltas["pgscan_direct"],
        deltas["pgscan_kswapd"],
        deltas["workingset_refault"],
        lmk_kills,
        wrapped,
        reset,
    )


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def read_host_process_memory_cpu(pid: int) -> tuple[float | None, float | None]:
    if os.name != "nt":
        return None, None
    handle = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None, None
        counters = _PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        psapi.GetProcessMemoryInfo.argtypes = (ctypes.c_void_p, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX), ctypes.c_ulong)
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None, None

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        created, exited, kernel, user = (FILETIME() for _ in range(4))
        kernel32.GetProcessTimes.argtypes = (ctypes.c_void_p, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME))
        kernel32.GetProcessTimes.restype = ctypes.c_int
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(value) for value in (created, exited, kernel, user))):
            return None, None
        ticks = lambda value: (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
        return counters.WorkingSetSize / _MIB, (ticks(kernel) + ticks(user)) / 10_000_000.0
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        return None, None
    finally:
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except (AttributeError, OSError):
                pass


def evaluate_memory_pressure(delta: GuestMemoryDelta) -> str:
    if delta.lmk_kills is not None and delta.lmk_kills > 0:
        return "critical"
    if (delta.d_alloc_stall is not None and delta.d_alloc_stall >= 10
            and delta.d_direct_scan is not None and delta.d_direct_scan >= 5000):
        return "critical"
    if (delta.low_free_mib is not None and delta.low_free_mib < 40
            or delta.mem_available_mib is not None and delta.mem_available_mib < 150
            or delta.d_alloc_stall is not None and delta.d_alloc_stall >= 3
            or delta.d_direct_scan is not None and delta.d_direct_scan >= 1500):
        return "warning"
    if all(value is None for value in (
        delta.mem_available_mib, delta.low_free_mib, delta.d_pgmajfault, delta.d_alloc_stall,
        delta.d_direct_scan, delta.d_kswapd_scan, delta.d_workingset_refault, delta.lmk_kills,
    )):
        return "unknown"
    return "healthy"


@dataclass
class _PressureSession:
    previous: GuestMemorySample | None = None
    memory_trim_applied: bool | None = None
    peak_host_ws_mib: float | None = None
    pressure_warn_count: int = 0
    lmk_kill_total: int = 0
    consecutive_warnings: int = 0
    last_warn_alert_at: float | None = None
    last_host_cpu_seconds: float | None = None
    last_host_cpu_at: float | None = None


@dataclass(frozen=True)
class MemoryPressureUpdate:
    delta: GuestMemoryDelta
    pressure: str
    should_alert: bool
    memory_trim_applied: bool | None
    peak_host_ws_mib: float | None
    pressure_warn_count: int
    lmk_kill_total: int
    consecutive_warnings: int
    last_warn_alert_at: float | None


class MemoryPressureTracker:
    def __init__(self) -> None:
        self._sessions: dict[tuple[int, int], _PressureSession] = {}
        self._active_pid: dict[int, int] = {}

    def update(
        self,
        node_id: int,
        pid: int,
        sample: GuestMemorySample,
        *,
        memory_trim_applied: bool | None = None,
        host_ws_mib: float | None = None,
        now: float | None = None,
    ) -> MemoryPressureUpdate:
        node_id, pid = int(node_id), int(pid)
        if self._active_pid.get(node_id) != pid:
            old_pid = self._active_pid.get(node_id)
            if old_pid is not None:
                self._sessions.pop((node_id, old_pid), None)
            self._active_pid[node_id] = pid
        session = self._sessions.setdefault((node_id, pid), _PressureSession())
        delta = diff_guest_memory_samples(session.previous, sample)
        session.previous = sample
        if memory_trim_applied is not None:
            session.memory_trim_applied = memory_trim_applied
        if host_ws_mib is not None:
            session.peak_host_ws_mib = max(session.peak_host_ws_mib or host_ws_mib, host_ws_mib)
        session.lmk_kill_total += max(0, delta.lmk_kills or 0)
        pressure = evaluate_memory_pressure(delta)
        should_alert = False
        if pressure == "critical":
            should_alert = True
            session.pressure_warn_count += 1
            session.consecutive_warnings = 0
        elif pressure == "warning":
            session.pressure_warn_count += 1
            session.consecutive_warnings += 1
            current_time = monotonic() if now is None else float(now)
            if session.consecutive_warnings >= 2 and (
                session.last_warn_alert_at is None or current_time - session.last_warn_alert_at >= 600
            ):
                should_alert = True
                session.last_warn_alert_at = current_time
        elif pressure == "healthy":
            session.consecutive_warnings = 0
        return MemoryPressureUpdate(
            delta, pressure, should_alert, session.memory_trim_applied, session.peak_host_ws_mib,
            session.pressure_warn_count, session.lmk_kill_total, session.consecutive_warnings,
            session.last_warn_alert_at,
        )

    def set_memory_trim_applied(self, node_id: int, pid: int, applied: bool | None) -> None:
        node_id, pid = int(node_id), int(pid)
        if self._active_pid.get(node_id) != pid:
            old_pid = self._active_pid.get(node_id)
            if old_pid is not None:
                self._sessions.pop((node_id, old_pid), None)
            self._active_pid[node_id] = pid
        self._sessions.setdefault((node_id, pid), _PressureSession()).memory_trim_applied = applied

    def run_summary(self, node_id: int) -> dict[str, Any]:
        pid = self._active_pid.get(int(node_id))
        session = self._sessions.get((int(node_id), pid)) if pid is not None else None
        if session is None:
            return {
                "memory_trim_applied": None,
                "peak_host_ws_mib": None,
                "pressure_warn_count": 0,
                "lmk_kill_total": 0,
            }
        return {
            "memory_trim_applied": session.memory_trim_applied,
            "peak_host_ws_mib": session.peak_host_ws_mib,
            "pressure_warn_count": session.pressure_warn_count,
            "lmk_kill_total": session.lmk_kill_total,
        }

    def probe_rating(
        self,
        delta: GuestMemoryDelta,
        *,
        node_id: int = 0,
        pid: int = 0,
        host_cpu_seconds: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        node_id, pid = int(node_id), int(pid)
        if self._active_pid.get(node_id) != pid:
            if node_id in self._active_pid:
                self._sessions.pop((node_id, self._active_pid[node_id]), None)
            self._active_pid[node_id] = pid
        session = self._sessions.setdefault((node_id, pid), _PressureSession())
        current_time = monotonic() if now is None else float(now)
        cpu_pct = None
        if host_cpu_seconds is not None and session.last_host_cpu_seconds is not None:
            previous_at = session.last_host_cpu_at if session.last_host_cpu_at is not None else current_time
            elapsed = current_time - previous_at
            if elapsed > 0:
                cpu_pct = max(0.0, (host_cpu_seconds - session.last_host_cpu_seconds) / elapsed * 100.0)
        if host_cpu_seconds is not None:
            session.last_host_cpu_seconds = host_cpu_seconds
            session.last_host_cpu_at = current_time
        return {"rating": evaluate_memory_pressure(delta), "host_cpu_pct": cpu_pct}
