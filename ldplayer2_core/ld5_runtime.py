"""LD5 shutdown and runtime ownership for Core-managed launches."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextvars import ContextVar
import ctypes
from dataclasses import asdict, replace
import json
import os
import re
from functools import cache
from pathlib import Path
from ctypes import wintypes
import time
from typing import Callable

from .config_recovery import atomic_write_bytes, serialize_json
from .config import parse_performance_mode
from .cpu_affinity import LDPlayerProcessRecord, get_list2_lock, is_non_idle, read_list2
from .guest_memory import VBoxMemoryLogSummary, find_best_vbox_log_summary
from . import ld5_headless
from .ld5_headless import (
    build_headless_env,
    clear_state,
    cleanup_ephemeral_disks,
    create_ephemeral_disks,
    ensure_instance_vbox_initialized,
    load_states,
    prepare_ephemeral_vbox,
    prepare_vk_pipeline_cache_for_launch,
    promote_vk_pipeline_cache,
    save_state,
    spawn_detached,
)
from .ld5_shared_system import (
    SharedSystemVmdkError,
    check_node_compatibility,
    prepare_shared_system_vmdk,
)
from .logger import log
from .live_capture import AdbRawCaptureError
from .ops_kit import FLEET, STOCK, HeadlessIdentityError
from .utils import CommandExecutionError, async_run_exec
from .vm_config_guard import VMConfigGuard


_PROCESS_NAMES = frozenset({
    "dnplayer.exe", "ldvboxheadless.exe", "ld5_headless_broker.exe",
    "ldvboxsvc.exe", "dnmultiplayer.exe", "dnmultiplayerex.exe",
})
_FILETIME_EPOCH_TICKS = 504911232000000000
_LIST2_FORCE_FRESH: ContextVar[bool] = ContextVar("_LIST2_FORCE_FRESH", default=False)
# Report the shutdown path to the calling reboot without changing the quit RPC output.
_HEADLESS_SHUTDOWN: ContextVar[bool | None] = ContextVar("_HEADLESS_SHUTDOWN", default=None)
HEADLESS_REBOOT_SETTLE_SECONDS = 2.5


def _processes_by_identity(processes):
    indexed = defaultdict(list)
    for process in processes:
        indexed[process.get("name", "").casefold(), process.get("pid"), process.get("start_ticks")].append(process)
    return indexed


async def call_fresh_list2(runtime):
    token = _LIST2_FORCE_FRESH.set(True)
    try:
        return await runtime.list2()
    finally:
        _LIST2_FORCE_FRESH.reset(token)


@cache
def _process_api():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _query_windows_process(pid: int, name: str = "", path_buffer=None) -> dict | None:
    api = _process_api()
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle and ctypes.get_last_error() == 87:
        return None
    if handle:
        try:
            if path_buffer is None:
                path_buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path_buffer))
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if (api.QueryFullProcessImageNameW(handle, 0, path_buffer, ctypes.byref(size))
                    and api.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                            ctypes.byref(kernel), ctypes.byref(user))):
                if exited.dwHighDateTime or exited.dwLowDateTime:
                    return None
                path = path_buffer.value
                ticks = _FILETIME_EPOCH_TICKS + (created.dwHighDateTime << 32) + created.dwLowDateTime
                return {"name": Path(path).name, "pid": pid, "path": path, "start_ticks": ticks, "command_line": None}
        finally:
            api.CloseHandle(handle)
    # 全量归属检查必须能看见访问被拒的进程，点查则不能据此认领。
    return {"name": name, "pid": pid, "path": None, "start_ticks": None, "command_line": None}


def _enumerate_windows_processes() -> list[dict]:
    if os.name != "nt":
        raise ValueError("LD5 进程归属核验需要 Windows")

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    path_buffer = ctypes.create_unicode_buffer(32768)
    snapshot = kernel32.CreateToolhelp32Snapshot(2, 0)
    if snapshot == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    rows: list[dict] = []
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        has_entry = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while has_entry:
            name = str(entry.szExeFile)
            if name.casefold() in _PROCESS_NAMES:
                pid = int(entry.th32ProcessID)
                row = _query_windows_process(pid, name, path_buffer)
                if row is not None:
                    rows.append(row)
            has_entry = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return rows


class HostCpuSampler:
    def __init__(self) -> None:
        self._previous: tuple[int, int, int] | None = None

    @staticmethod
    def _read_times() -> tuple[int, int, int] | None:
        if os.name != "nt":
            return None
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        try:
            if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user),
            ):
                return None
        except (AttributeError, OSError):
            return None
        return tuple((value.dwHighDateTime << 32) | value.dwLowDateTime for value in (idle, kernel, user))

    def sample(self) -> float | None:
        current = self._read_times()
        if current is None:
            return None
        previous, self._previous = self._previous, current
        if previous is None:
            return None
        idle, kernel, user = (end - start for end, start in zip(current, previous))
        total = kernel + user
        if min(idle, kernel, user) < 0 or total <= 0:
            return None
        return round(min(100.0, max(0.0, (total - idle) / total * 100.0)), 1)


_HOST_MEMORY_KEYS = ("phys_total_mib", "phys_avail_mib", "phys_used_mib", "commit_total_mib",
                     "commit_limit_mib", "core_running_vms", "headroom_additional_vms",
                     "estimated_safe_max_vms", "per_vm_budget_mib", "host_reserve_mib")


def validated_host_memory(value: object) -> dict | None:
    if not isinstance(value, dict) or any(type(value.get(key)) is not int or value[key] < 0
                                           for key in _HOST_MEMORY_KEYS):
        return None
    total, available, used = (value[key] for key in ("phys_total_mib", "phys_avail_mib", "phys_used_mib"))
    if available > total or used != total - available or value["per_vm_budget_mib"] <= 0:
        return None
    return {key: value[key] for key in _HOST_MEMORY_KEYS}


def host_memory_snapshot(core_running_vms: int) -> dict | None:
    if os.name != "nt" or type(core_running_vms) is not int or core_running_vms < 0:
        return None

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class PerformanceInformation(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t),
                    ("CommitLimit", ctypes.c_size_t), ("CommitPeak", ctypes.c_size_t),
                    ("PhysicalTotal", ctypes.c_size_t), ("PhysicalAvailable", ctypes.c_size_t),
                    ("SystemCache", ctypes.c_size_t), ("KernelTotal", ctypes.c_size_t),
                    ("KernelPaged", ctypes.c_size_t), ("KernelNonpaged", ctypes.c_size_t),
                    ("PageSize", ctypes.c_size_t), ("HandleCount", wintypes.DWORD),
                    ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]

    try:
        memory = MemoryStatusEx()
        memory.dwLength = ctypes.sizeof(memory)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            return None
        performance = PerformanceInformation()
        performance.cb = ctypes.sizeof(performance)
        if not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(performance), performance.cb):
            return None
        mib = 1024 * 1024
        total = max(0, int(memory.ullTotalPhys) // mib)
        available = min(total, max(0, int(memory.ullAvailPhys) // mib))
        commit_total = max(0, int(performance.CommitTotal) * int(performance.PageSize) // mib)
        commit_limit = max(0, int(performance.CommitLimit) * int(performance.PageSize) // mib)
    except Exception:
        return None
    headroom = max(0, (available - 2048) // 922)
    return {"phys_total_mib": total, "phys_avail_mib": available, "phys_used_mib": total - available,
            "commit_total_mib": commit_total, "commit_limit_mib": commit_limit,
            "core_running_vms": core_running_vms, "headroom_additional_vms": headroom,
            "estimated_safe_max_vms": core_running_vms + headroom,
            "per_vm_budget_mib": 922, "host_reserve_mib": 2048}


def _require_headless_identity(probe: dict) -> None:
    if probe.get("headless_identity_failed"):
        raise HeadlessIdentityError(probe["features"]["runtime_vulkan"]["reason"])


class LD5Runtime:
    def __init__(self, paths, ops, kit, *, hidden=lambda: False, breakaway=lambda: True,
                 global_settings=lambda: None, run=async_run_exec, config_guard: VMConfigGuard | None = None,
                 on_vm_memory_log: Callable[[int, VBoxMemoryLogSummary], None] | None = None,
                 headless_reboot_settle_seconds: float = HEADLESS_REBOOT_SETTLE_SECONDS,
                 adb_read=None):
        self.paths, self.ops, self.kit = paths, ops, kit
        self.config_guard = config_guard
        self.on_vm_memory_log = on_vm_memory_log
        self.headless_reboot_settle_seconds = headless_reboot_settle_seconds
        self.global_settings = global_settings
        self.hidden, self.breakaway, self.run = hidden, breakaway, run
        self.launch_lock = asyncio.Lock()
        self.registry_lock = asyncio.Lock()
        self.tuning = set()
        self._tuning_by_index: dict[int, asyncio.Task] = {}
        self.running_vm_count = 0
        self._boot_cache = {}
        self.adb_read = adb_read
        self.headless_nodes: set[int] = set()
        self.connected_adb: dict[str, tuple[int, int, Path]] = {}
        self._last_vm_exit_at: float | None = None
        self._verified_vulkan: dict | None = None
        self._list2_inflight: asyncio.Task[dict[int, LDPlayerProcessRecord]] | None = None

    def console(self, command, *args):
        return [self.paths().ldconsole.strip('"'), command, *map(str, args)]

    @staticmethod
    def _vm_not_registered(error: CommandExecutionError) -> bool:
        message = f"{error}\n{getattr(error, 'stdout', '')}\n{getattr(error, 'stderr', '')}".casefold()
        return any(marker in message for marker in (
            "not found", "does not exist", "not registered", "could not find a registered machine",
        ))

    @staticmethod
    def _vboxmanage(kit) -> Path:
        stock_tool = STOCK / "VBoxManage.exe"
        if stock_tool.is_file():
            return stock_tool
        install_tool = kit.install / "VBoxManage.exe"
        if install_tool.is_file():
            return install_tool
        return stock_tool

    def _quiet(self, **kwargs):
        if self.run is async_run_exec:
            kwargs["log_error"] = False
        return kwargs

    async def _register_vm(self, vboxmanage: Path, vbox_path: Path) -> None:
        async with self.registry_lock:
            await self.run([str(vboxmanage), "registervm", str(vbox_path)], timeout=15, log_output=False)

    async def _unregister_vm(self, vboxmanage: Path, vm_uuid: str) -> None:
        async with self.registry_lock:
            await self.run([str(vboxmanage), "unregistervm", vm_uuid], **self._quiet(timeout=10, log_output=False))

    def _read_vm_memory_log(self, index: int, kit=None, *, include_rotated: bool = False) -> VBoxMemoryLogSummary | None:
        kit = self.kit() if kit is None else kit
        return find_best_vbox_log_summary(
            int(index), headless_root=Path(kit.work) / "headless", install_dir=Path(kit.install),
            include_rotated=include_rotated,
        )

    async def _collect_vm_memory_log(
        self, index: int, kit=None, *, include_rotated: bool = False,
    ) -> VBoxMemoryLogSummary | None:
        if self.on_vm_memory_log is None:
            return None
        try:
            summary = await asyncio.to_thread(self._read_vm_memory_log, index, kit, include_rotated=include_rotated)
            if summary is not None:
                self.on_vm_memory_log(int(index), summary)
            return summary
        except Exception as error:
            log.warning("VM {} VBox memory log collection failed: {}", index, error)
            return None

    def forget_adb_connection(self, index: int | None = None) -> None:
        if index is None:
            self.connected_adb = {}
        else:
            self.connected_adb.pop(f"127.0.0.1:{5555 + 2 * index}", None)

    async def _headless_boot_completed(self, index: int, adb: str, timeout: int) -> bool:
        serial = f"127.0.0.1:{5555 + 2 * index}"
        if self.adb_read is not None:
            try:
                value = await self.adb_read(index, "getprop sys.boot_completed", timeout=timeout,
                                            prefer_network_serial=True)
                return value.strip() == "1"
            except AdbRawCaptureError as error:
                self.connected_adb.pop(serial, None)
                if error.reason != "transport_unavailable":
                    raise CommandExecutionError(str(error)) from error
            except ConnectionError:
                self.connected_adb.pop(serial, None)
        try:
            await self.run([adb, "connect", serial], **self._quiet(timeout=timeout, log_output=False))
            value = await self.run([adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                                   **self._quiet(timeout=timeout, log_output=False))
            return value.strip() == "1"
        except (CommandExecutionError, OSError, TimeoutError):
            self.connected_adb.pop(serial, None)
            try:
                await self.run([adb, "disconnect", serial], **self._quiet(timeout=2, log_output=False))
            except (CommandExecutionError, OSError, TimeoutError) as error:
                log.debug("VM {} ADB disconnect failed: {}", index, error)
            raise

    async def _probe_headless_record(self, index: int, state: dict, adb: str) -> tuple[int, LDPlayerProcessRecord]:
        pid = int(state["headless_pid"])
        key = (index, pid)
        if self._boot_cache.get(key) == "1":
            booted = True
        else:
            try:
                booted = await self._headless_boot_completed(index, adb, 3)
            except (AdbRawCaptureError, CommandExecutionError, OSError, TimeoutError):
                booted = False
            if booted:
                self._boot_cache[key] = "1"
        return index, LDPlayerProcessRecord(index, state.get("vm_name", f"leidian{index}"),
                                            booted, None, pid, starting=not booted)

    async def list2(self, fresh: bool = False):
        force_fresh = fresh or _LIST2_FORCE_FRESH.get()
        task = self._list2_inflight
        if not force_fresh and task is not None and not task.done():
            return dict(await asyncio.shield(task))
        async with get_list2_lock():
            task = self._list2_inflight
            if not force_fresh and task is not None and not task.done():
                pass
            else:
                task = asyncio.create_task(self._list2_once(lock_held=True))
                if not force_fresh:
                    self._list2_inflight = task
                    task.add_done_callback(lambda completed: setattr(self, "_list2_inflight", None)
                                           if self._list2_inflight is completed else None)
            try:
                return dict(await asyncio.shield(task))
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass
                raise

    async def _list2_once(self, *, lock_held: bool = False):
        rows = await read_list2(self.console("list2"), self.run, timeout=3, lock_held=lock_held)
        kit = self.kit()
        states = await asyncio.to_thread(load_states, kit.work)
        if not states:
            if self.headless_nodes:
                self.headless_nodes.clear()
                self.forget_adb_connection()
            return rows
        processes = _processes_by_identity(await self.processes())
        adb = self.paths().adb.strip('"')
        active = [
            (index, state)
            for index, state in states.items()
            if self._matching_headless_process(
                index, state, processes.get(("ldvboxheadless.exe", state.get("headless_pid"),
                                             state.get("headless_start_ticks")), ()), kit=kit,
            ) is not None
        ]
        active_nodes = {index for index, _ in active}
        for stopped in self.headless_nodes - active_nodes:
            self.forget_adb_connection(stopped)
        self.headless_nodes = active_nodes
        if active:
            probed = await asyncio.gather(*(self._probe_headless_record(index, state, adb) for index, state in active))
            for index, record in probed:
                rows[index] = record
        return rows

    def _matching_headless_process(self, index, state, processes, *, kit=None):
        if kit is None:
            kit = self.kit()
        if (kit.root is None or not state.get("headless_pid") or not state.get("headless_start_ticks")
                or not state.get("install_dir")
                or Path(state["install_dir"]).resolve() != kit.install.resolve()):
            return None
        expected_path = kit.root / "runtime" / "LdVBoxHeadless.exe"
        for process in processes:
            if (process.get("name", "").casefold() == "ldvboxheadless.exe"
                    and process.get("pid") == state.get("headless_pid")
                    and process.get("start_ticks") == state.get("headless_start_ticks")
                    and process.get("path") and Path(process["path"]).resolve() == expected_path.resolve()
                    and (process.get("command_line") is None
                         or re.search(rf'(?<!\S)"?--comment"?\s+"?leidian{int(index)}"?(?!\S)',
                                      str(process["command_line"]), re.IGNORECASE))):
                return process
        return None

    async def process_by_pid(self, pid: int):
        if os.name == "nt" and getattr(self.processes, "__func__", None) is LD5Runtime.processes:
            return await asyncio.to_thread(_query_windows_process, pid)
        return next((row for row in await self.processes() if row["pid"] == pid), None)

    async def headless_identity(self, index: int) -> tuple[int, int, Path] | None:
        index = int(index)
        connections = self.connected_adb
        kit = self.kit()
        state = await asyncio.to_thread(ld5_headless.load_state, kit.work, index)
        if state is not None:
            pid = state.get("headless_pid")
            if (type(pid) is int and 0 < pid <= 0xffffffff and type(state.get("headless_start_ticks")) is int
                    and isinstance(state.get("install_dir"), str)):
                process = await self.process_by_pid(pid)
                if process and await asyncio.to_thread(self._matching_headless_process, index, state, [process], kit=kit):
                    if connections is not self.connected_adb:
                        return None
                    self.headless_nodes.add(index)
                    return pid, state["headless_start_ticks"], kit.install
        self.headless_nodes.discard(index)
        self.forget_adb_connection(index)
        return None

    async def is_headless_instance(self, index) -> bool:
        return await self.headless_identity(index) is not None

    async def is_booted(self, index) -> bool:
        if await self.is_headless_instance(index):
            return await self._headless_boot_completed(int(index), self.paths().adb.strip('"'), 5)
        result = await self.run([self.paths().ldexe.strip('"'), "-s", str(index), "getprop",
                                 "sys.boot_completed"], **self._quiet(timeout=5, log_output=False))
        return result.strip() == "1"

    async def processes(self):
        return await asyncio.to_thread(_enumerate_windows_processes)

    async def unknown_vms(self, *, sample=None, processes=None, fresh: bool = False):
        install = Path(self.paths().ldconsole.strip('"')).absolute().parent
        kit = self.kit()
        allowed = {"dnplayer.exe": {install / "dnplayer.exe"},
                   "ldvboxheadless.exe": {STOCK / "LdVBoxHeadless.exe"}}
        if kit.root is not None:
            allowed["ldvboxheadless.exe"].add(kit.root / "runtime" / "LdVBoxHeadless.exe")
        states = await asyncio.to_thread(load_states, kit.work)
        sample = (
            await call_fresh_list2(self) if fresh else await self.list2()
        ) if sample is None else sample
        self.running_vm_count = sum(is_non_idle(row) for row in sample.values())
        known = {pid: name for row in sample.values()
                 for pid, name in ((row.dnplayer_pid, "dnplayer.exe"), (row.vbox_pid, "ldvboxheadless.exe")) if pid}
        found = {}
        process_rows = await self.processes() if processes is None else processes
        by_identity = _processes_by_identity(process_rows)
        valid_brokers = {
            (state.get("broker_pid"), state.get("broker_start_ticks"))
            for index, state in states.items()
            if self._matching_headless_process(
                index, state, by_identity.get(("ldvboxheadless.exe", state.get("headless_pid"),
                                               state.get("headless_start_ticks")), ()), kit=kit,
            ) is not None
        }
        broker_path = (kit.root / "bin" / "ld5_headless_broker.exe").resolve() if kit.root is not None else None
        for process in process_rows:
            name = process["name"].lower()
            if name == "ld5_headless_broker.exe":
                if (broker_path is None or Path(process.get("path") or "").resolve() != broker_path
                        or (process.get("pid"), process.get("start_ticks")) not in valid_brokers):
                    return True
                continue
            if name in allowed:
                found[process["pid"]] = name
                if (known.get(process["pid"]) != name or not process["path"]
                        or Path(process["path"]) not in allowed[name] or not process["start_ticks"]):
                    return True
        return found != known

    def _matching_broker_process(self, state, processes, *, kit=None):
        if kit is None:
            kit = self.kit()
        if kit.root is None or not state.get("broker_pid") or not state.get("broker_start_ticks"):
            return None
        expected = (kit.root / "bin" / "ld5_headless_broker.exe").resolve()
        for process in processes:
            if (process.get("name", "").casefold() == "ld5_headless_broker.exe"
                    and process.get("pid") == state.get("broker_pid")
                    and process.get("start_ticks") == state.get("broker_start_ticks")
                    and process.get("path") and Path(process["path"]).resolve() == expected):
                return process
        return None

    async def orphaned_broker_indices(self):
        kit = self.kit()
        states = await asyncio.to_thread(load_states, kit.work)
        processes = _processes_by_identity(await self.processes())
        orphaned = []
        for index, state in states.items():
            headless = processes.get(("ldvboxheadless.exe", state.get("headless_pid"), state.get("headless_start_ticks")), ())
            broker = processes.get(("ld5_headless_broker.exe", state.get("broker_pid"), state.get("broker_start_ticks")), ())
            if (self._matching_headless_process(index, state, headless, kit=kit) is None
                    and self._matching_broker_process(state, broker, kit=kit) is not None):
                orphaned.append(index)
        return orphaned

    def _cancel_tune(self, index: int) -> None:
        task = self._tuning_by_index.pop(int(index), None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_tune(self, kit, index: int, *, headless_identity: tuple[int, int, Path] | None = None) -> None:
        idx = int(index)
        self._cancel_tune(idx)
        task = asyncio.create_task(self._tune(kit, idx, headless_identity=headless_identity))
        self.tuning.add(task)
        self._tuning_by_index[idx] = task

        def _cleanup(done: asyncio.Task) -> None:
            self.tuning.discard(done)
            if self._tuning_by_index.get(idx) is done:
                self._tuning_by_index.pop(idx, None)

        task.add_done_callback(_cleanup)

    async def shutdown(self, index):
        self._cancel_tune(int(index))
        state = await asyncio.to_thread(ld5_headless.load_state, self.kit().work, int(index))
        if state:
            processes = await self.processes()
            headless_alive = self._matching_headless_process(int(index), state, processes) is not None
            broker_alive = self._matching_broker_process(state, processes) is not None
            if headless_alive or broker_alive:
                output = await self._shutdown_headless(int(index), state)
                if _HEADLESS_SHUTDOWN.get() is not None:
                    _HEADLESS_SHUTDOWN.set(True)
                return output
            # Clean up stale headless state after crash/reboot, then fall through to regular shutdown.
            kit = self.kit()
            vboxmanage = self._vboxmanage(kit)
            await self._collect_vm_memory_log(int(index), kit)
            try:
                await self._unregister_vm(vboxmanage, state["vm_uuid"])
            except CommandExecutionError as error:
                if not self._vm_not_registered(error):
                    raise
            cleanup_ephemeral_disks(kit.work, int(index), tuple(state.get("ephemeral_disk_paths") or ()))
            await asyncio.to_thread(promote_vk_pipeline_cache, kit.work, int(index))
            Path(state["stop_file"]).unlink(missing_ok=True)
            clear_state(kit.work, int(index))
            await self._disconnect_headless_adb(int(index), state)
            self._boot_cache.pop((int(index), state.get("headless_pid")), None)
        loop = asyncio.get_running_loop()
        retry_at = loop.time() + 15
        output = None
        async with asyncio.timeout(35):
            row = (await call_fresh_list2(self)).get(index)
            if row is None or not is_non_idle(row):
                await self._collect_vm_memory_log(int(index))
                return None
            pids = {row.dnplayer_pid, row.vbox_pid} - {None}
            paths = self.paths()
            adb = paths.adb.strip('"')
            serial = f"127.0.0.1:{5555 + 2 * index}"
            try:
                await self.run([adb, "-s", serial, "shell", "sync; setprop sys.powerctl shutdown"], timeout=5)
            except CommandExecutionError as error:
                log.warning("VM {} 客机退场请求失败，继续正常退出：{}", index, error)
            quit_cmd = self.console("quit", "--index", index)
            while True:
                try:
                    output = await self.run(quit_cmd, timeout=5)
                except CommandExecutionError as error:
                    log.warning("VM {} 退出命令失败，继续确认进程：{}", index, error)
                while True:
                    row = (await call_fresh_list2(self)).get(index)
                    if row is None:
                        raise ValueError(f"实例 {index} 在退出时消失，无法确认状态")
                    if not is_non_idle(row):
                        if not pids or not any(p["pid"] in pids for p in await self.processes()):
                            self._last_vm_exit_at = time.monotonic()
                            await self._collect_vm_memory_log(int(index))
                            return output
                    else:
                        pids.update(pid for pid in (row.dnplayer_pid, row.vbox_pid) if pid)
                    if retry_at is not None and loop.time() >= retry_at:
                        retry_at = None
                        break
                    await asyncio.sleep(0.5)

    async def _terminate_verified_headless_processes(self, index: int, state: dict) -> None:
        if os.name != "nt":
            return
        processes = await self.processes()
        targets = []
        headless = self._matching_headless_process(index, state, processes)
        if headless is not None:
            targets.append(int(headless["pid"]))
        broker = self._matching_broker_process(state, processes)
        if broker is not None:
            targets.append(int(broker["pid"]))
        for pid in targets:
            handle = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)
            if handle:
                try:
                    ctypes.windll.kernel32.TerminateProcess(handle, 1)
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)

    async def _disconnect_headless_adb(self, index: int, state: dict) -> None:
        self.headless_nodes.discard(index)
        self.forget_adb_connection(index)
        adb = self.paths().adb.strip('"')
        serial = f"127.0.0.1:{state.get('adb_port', 5555 + 2 * index)}"
        try:
            await self.run([adb, "disconnect", serial], **self._quiet(timeout=3, log_output=False))
        except (CommandExecutionError, OSError, TimeoutError) as error:
            log.debug("VM {} ADB disconnect failed: {}", index, error)

    async def _shutdown_headless(self, index, state):
        kit = self.kit()
        stop_file = Path(state["stop_file"])
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        stop_file.write_text("stop\n", encoding="ascii")
        headless_pid, broker_pid = state["headless_pid"], state["broker_pid"]

        async def wait_exit(seconds):
            deadline = asyncio.get_running_loop().time() + seconds
            while asyncio.get_running_loop().time() < deadline:
                processes = await self.processes()
                if (self._matching_headless_process(index, state, processes) is None
                        and self._matching_broker_process(state, processes) is None):
                    return True
                await asyncio.sleep(0.5)
            processes = await self.processes()
            return (self._matching_headless_process(index, state, processes) is None
                    and self._matching_broker_process(state, processes) is None)

        if not await wait_exit(12):
            serial = f"127.0.0.1:{state.get('adb_port', 5555 + 2 * index)}"
            adb = self.paths().adb.strip('"')
            try:
                await self.run([adb, "-s", serial, "shell", "sync; setprop sys.powerctl shutdown"],
                               timeout=5, log_output=False)
            except (CommandExecutionError, OSError, TimeoutError) as error:
                log.warning("VM {} headless ADB fallback failed: {}", index, error)
            if not await wait_exit(10):
                vboxmanage = self._vboxmanage(kit)
                try:
                    await self.run([str(vboxmanage), "controlvm", state["vm_uuid"], "poweroff"], timeout=10,
                                   log_output=False)
                except CommandExecutionError as error:
                    log.warning("VM {} headless poweroff failed, terminating verified processes: {}", index, error)
                    await self._terminate_verified_headless_processes(int(index), state)
                if not await wait_exit(5):
                    await self._terminate_verified_headless_processes(int(index), state)
                    if not await wait_exit(5):
                        raise ValueError(f"无头实例 {index} 进程未退出，保留注册状态以待恢复")
        vboxmanage = self._vboxmanage(kit)
        if self.on_vm_memory_log is not None:
            try:
                summary = await asyncio.to_thread(self._read_vm_memory_log, int(index), kit)
                deadline = asyncio.get_running_loop().time() + 2.5
                while summary is None or summary.parse_quality != "complete":
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.25, remaining))
                    summary = await asyncio.to_thread(self._read_vm_memory_log, int(index), kit)
                if summary is not None:
                    self.on_vm_memory_log(int(index), summary)
            except Exception as error:
                log.warning("VM {} VBox memory log collection failed: {}", index, error)
        try:
            await self._unregister_vm(vboxmanage, state["vm_uuid"])
        except CommandExecutionError as error:
            if not self._vm_not_registered(error):
                raise
        cleanup_ephemeral_disks(kit.work, int(index), tuple(state.get("ephemeral_disk_paths") or ()))
        await asyncio.to_thread(promote_vk_pipeline_cache, kit.work, int(index))
        stop_file.unlink(missing_ok=True)
        clear_state(kit.work, index)
        await self._disconnect_headless_adb(index, state)
        self._boot_cache.pop((index, headless_pid), None)
        self._last_vm_exit_at = time.monotonic()
        return None

    async def wait_idle_service(self, kit, *, stock=False, timeout=12):
        if not stock and kit.root is None:
            return True
        exe = (STOCK if stock else kit.root / "runtime") / "LdVBoxSVC.exe"
        try:
            async with asyncio.timeout(timeout):
                while any(p["path"] and Path(p["path"]) == exe for p in await self.processes()):
                    await asyncio.sleep(0.5)
        except TimeoutError:
            return False
        return True

    @staticmethod
    def _only_idle_stock_service(processes):
        return (len(processes) == 1 and processes[0]["name"].lower() == "ldvboxsvc.exe"
                and processes[0]["path"] and Path(processes[0]["path"]) == STOCK / "LdVBoxSVC.exe")

    @staticmethod
    def _only_idle_isolated_service(kit, processes):
        return (kit.root is not None and len(processes) == 1
                and processes[0]["name"].lower() == "ldvboxsvc.exe"
                and processes[0]["path"] and Path(processes[0]["path"]) == kit.root / "runtime" / "LdVBoxSVC.exe")

    @staticmethod
    def _only_idle_known_services(kit, processes):
        allowed = {STOCK / "LdVBoxSVC.exe"}
        if kit.root is not None:
            allowed.add(kit.root / "runtime" / "LdVBoxSVC.exe")
        return bool(processes) and all(
            p["name"].lower() == "ldvboxsvc.exe" and p["path"] and Path(p["path"]) in allowed
            for p in processes
        )

    @staticmethod
    def _vulkan_mode_key(mode) -> dict:
        key = asdict(mode)
        key.pop("tune_running", None)
        key.pop("affinity_mode", None)
        return key

    @staticmethod
    def _manifest_sig(kit) -> tuple[int, int] | None:
        if kit.root is None:
            return None
        try:
            info = (kit.root / "bundle-manifest.json").stat()
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _record_verified_vulkan(self, kit, mode, status, *, headless_available: bool) -> None:
        if kit.root is None or not isinstance(status, dict) or status.get("verified_runtime_mode") != "vulkan":
            return
        owner = status.get("service_owner_record")
        if not isinstance(owner, dict) or not owner.get("pid"):
            return
        ticks = owner.get("startTicks") if owner.get("startTicks") is not None else owner.get("start_ticks")
        if ticks is None:
            return
        self._verified_vulkan = {
            "verified_at": time.monotonic(),
            "root": str(kit.root),
            "install": str(kit.install),
            "manifest_sig": self._manifest_sig(kit),
            "mode_key": self._vulkan_mode_key(mode),
            "owner": dict(owner),
            "owner_pid": int(owner["pid"]),
            "owner_ticks": int(ticks),
            "headless_available": bool(headless_available),
        }

    async def _try_fast_verified_vulkan(self, kit, mode, *, require_headless: bool) -> bool:
        cached = self._verified_vulkan
        if not cached or kit.root is None:
            return False
        if time.monotonic() - cached["verified_at"] >= 300.0:
            self._verified_vulkan = None
            return False
        if (cached["root"] != str(kit.root)
                or cached["install"] != str(kit.install)
                or cached["mode_key"] != self._vulkan_mode_key(mode)
                or (require_headless and not cached["headless_available"])):
            self._verified_vulkan = None
            return False
        manifest_sig = self._manifest_sig(kit)
        if manifest_sig is None or manifest_sig != cached["manifest_sig"]:
            self._verified_vulkan = None
            return False
        try:
            options = json.loads(await asyncio.to_thread((kit.work / "runtime-options.json").read_bytes))
            if (options.get("owner") != cached["owner"]
                    or self._vulkan_mode_key(parse_performance_mode(options["mode"])) != cached["mode_key"]):
                self._verified_vulkan = None
                return False
        except (OSError, ValueError, KeyError, TypeError):
            self._verified_vulkan = None
            return False
        try:
            processes = await self.processes()
        except (CommandExecutionError, OSError, TimeoutError, ValueError):
            self._verified_vulkan = None
            return False
        states = await asyncio.to_thread(load_states, kit.work)
        expected_svc = (kit.root / "runtime" / "LdVBoxSVC.exe").resolve()
        expected_headless = (kit.root / "runtime" / "LdVBoxHeadless.exe").resolve()
        expected_dnplayer = (kit.install / "dnplayer.exe").resolve()
        services = [p for p in processes if str(p.get("name", "")).lower() == "ldvboxsvc.exe"]
        if len(services) != 1:
            self._verified_vulkan = None
            return False
        svc = services[0]
        if (svc.get("pid") != cached["owner_pid"]
                or svc.get("start_ticks") != cached["owner_ticks"]
                or not svc.get("path")
                or Path(svc["path"]).resolve() != expected_svc):
            self._verified_vulkan = None
            return False
        has_active_vm = False
        for proc in processes:
            name = str(proc.get("name", "")).lower()
            if name in ("dnmultiplayer.exe", "dnmultiplayerex.exe"):
                self._verified_vulkan = None
                return False
            if name == "ldvboxheadless.exe":
                if not proc.get("path") or Path(proc["path"]).resolve() != expected_headless:
                    self._verified_vulkan = None
                    return False
                has_active_vm = True
            elif name == "dnplayer.exe":
                if not proc.get("path") or Path(proc["path"]).resolve() != expected_dnplayer:
                    self._verified_vulkan = None
                    return False
                has_active_vm = True
        if not has_active_vm:
            # 0 active VMs means the isolated LdVBoxSVC may be near its ~5s idle auto-exit cliff.
            return False
        registered_headless: set[int] = set()
        registered_brokers: set[int] = set()
        for index, state in states.items():
            headless = self._matching_headless_process(index, state, processes)
            broker = self._matching_broker_process(state, processes)
            if headless is None or broker is None:
                self._verified_vulkan = None
                return False
            registered_headless.add(int(headless["pid"]))
            registered_brokers.add(int(broker["pid"]))
        if any(str(proc.get("name", "")).casefold() == "ld5_headless_broker.exe"
               and int(proc.get("pid") or 0) not in registered_brokers for proc in processes):
            self._verified_vulkan = None
            return False
        if any(str(proc.get("name", "")).casefold() == "ldvboxheadless.exe"
               and Path(str(proc.get("path") or "")).resolve() == expected_headless
               and int(proc.get("pid") or 0) not in registered_headless for proc in processes):
            self._verified_vulkan = None
            return False
        try:
            sample = await call_fresh_list2(self)
        except (CommandExecutionError, OSError, TimeoutError, ValueError):
            self._verified_vulkan = None
            return False
        for index, state in states.items():
            headless = self._matching_headless_process(index, state, processes)
            row = sample.get(index)
            if (headless is None or row is None or row.vbox_pid != headless["pid"] or not is_non_idle(row)):
                self._verified_vulkan = None
                return False
        return True

    @staticmethod
    def _check_vulkan_options(kit, mode, status):
        options = json.loads((kit.work / "runtime-options.json").read_bytes())
        recorded = asdict(parse_performance_mode(options["mode"]))
        expected = asdict(mode)
        recorded.pop("tune_running")
        expected.pop("tune_running")
        recorded.pop("affinity_mode")
        expected.pop("affinity_mode")
        if options["owner"] != status["service_owner_record"] or recorded != expected:
            raise ValueError("活跃 Vulkan 服务的参数与 Core 配置不一致")
        return True

    async def _start(self, kit, mode, *, release_idle_stock=False):
        skip_present = bool(mode.skip_minimized_present or mode.hidden_active_fps > 0 or mode.hidden_idle_fps > 0)
        flags = ["-EtcToBc", str(int(mode.etc_to_bc)), "-DownsampleFormat", mode.downsample_format,
                 "-SkipMinimizedPresent", str(int(skip_present))]
        if mode.hidden_active_fps > 0 or mode.hidden_idle_fps > 0:
            flags += ["-HiddenActiveFps", str(mode.hidden_active_fps), "-HiddenIdleFps", str(mode.hidden_idle_fps),
                      "-HiddenIdleDelayMs", str(mode.hidden_idle_delay_ms)]
        if mode.allow_third_party_layers:
            flags.append("-AllowThirdPartyVulkanLayers")
        if release_idle_stock:
            flags.append("-ReleaseIdleStockService")
        started = await kit.invoke(FLEET, "StartRuntime", *flags, timeout=30, checked=True)
        if not started["ok"]:
            raise ValueError(started["error"])
        status = await kit.status(checked=True)
        record = status["service_owner_record"]
        if status["verified_runtime_mode"] != "vulkan" or record["pid"] != started["data"]["ServicePid"]:
            raise ValueError("隔离运行时启动后未能确认归属")
        atomic_write_bytes(kit.work / "runtime-options.json", serialize_json({"owner": record, "mode": asdict(mode)}))
        self._last_vm_exit_at = None
        return status

    async def _prepare_launch(self, kit, mode, *, probe=None):
        probe = await kit.probe() if probe is None else probe
        _require_headless_identity(probe)
        feature = probe["features"]["runtime_vulkan"]
        headless_available = bool(probe["features"].get("headless_broker", {}).get("available"))
        if not feature["available"]:
            if not probe["active_service"] and not probe["running_instances"]:
                # A failed toolkit probe must not affect the ordinary stock scheduler.
                if not any(p["name"].lower() == "ldvboxsvc.exe" and
                           (not p["path"] or Path(p["path"]) != STOCK / "LdVBoxSVC.exe") for p in await self.processes()):
                    log.warning("Vulkan 不可用，使用原版启动：{}", feature["reason"])
                    return False
            if probe["verified_runtime_mode"] == "stock":
                log.warning("Vulkan 不可用，使用原版启动：{}", feature["reason"])
                return False
            raise ValueError(feature["reason"])
        cached_status = getattr(kit, "_last_status", None)
        status = cached_status if isinstance(cached_status, dict) else await kit.status(checked=True)
        if status["verified_runtime_mode"] == "vulkan":
            # After a batch finishes, an idle isolated LdVBoxSVC auto-exits ~5s after its last COM
            # client disconnects. Wait for that dying SVC to exit instead of launching a VM onto it
            # right at the 5s cliff (which would make COM auto-spawn an unowned LdVBoxSVC).
            if (not status.get("Instances")
                    and self._last_vm_exit_at is not None
                    and time.monotonic() - self._last_vm_exit_at < 15.0):
                await asyncio.to_thread(self._check_vulkan_options, kit, mode, status)
                if not await self.wait_idle_service(kit, stock=False, timeout=8):
                    self._record_verified_vulkan(kit, mode, status, headless_available=headless_available)
                    return True
                self._last_vm_exit_at = None
                status = {**status, "verified_runtime_mode": "stock"}
            else:
                await asyncio.to_thread(self._check_vulkan_options, kit, mode, status)
                self._record_verified_vulkan(kit, mode, status, headless_available=headless_available)
                return True
        if status["Instances"] or any(is_non_idle(r) for r in (await call_fresh_list2(self)).values()):
            raise ValueError("已有原版或归属不明的 LD5 进程，拒绝混跑 Vulkan")
        release_idle_stock = False
        if status["ServicePids"]:
            processes = await self.processes()
            if processes:
                if not self._only_idle_known_services(kit, processes):
                    raise ValueError("已有原版或归属不明的 LD5 进程，拒绝混跑 Vulkan")
                if not self._only_idle_stock_service(processes):
                    # An idle isolated LdVBoxSVC exits ~5s after the previous headless batch stops;
                    # wait for it to finish exiting rather than misclassifying the transition as conflict.
                    await self.wait_idle_service(kit, stock=False, timeout=8)
                    processes = await self.processes()
                if processes:
                    if self._only_idle_stock_service(processes):
                        if not await self.wait_idle_service(kit, stock=True, timeout=5):
                            if not self._only_idle_stock_service(await self.processes()):
                                raise ValueError("原版 LD5 服务退出等待期间出现活动或未知进程，拒绝混跑 Vulkan")
                            release_idle_stock = True
                    elif self._only_idle_isolated_service(kit, processes):
                        status = await kit.status(checked=True)
                        if status["verified_runtime_mode"] == "vulkan":
                            await asyncio.to_thread(self._check_vulkan_options, kit, mode, status)
                            self._record_verified_vulkan(kit, mode, status, headless_available=headless_available)
                            return True
                        raise ValueError("已有原版或归属不明的 LD5 进程，拒绝混跑 Vulkan")
                    else:
                        raise ValueError("已有原版或归属不明的 LD5 进程，拒绝混跑 Vulkan")
        if release_idle_stock:
            started_status = await self._start(kit, mode, release_idle_stock=True)
        else:
            started_status = await self._start(kit, mode)
        self._record_verified_vulkan(kit, mode, started_status, headless_available=headless_available)
        return True

    async def check_launch_config(self, index, *, after_stop=False):
        try:
            rows = await call_fresh_list2(self)
        except (CommandExecutionError, OSError, ValueError, TimeoutError) as error:
            raise self.config_guard.report_restore_failure(index, "无法确认实例运行状态，拒绝覆盖配置",
                                                           after_stop=after_stop) from error
        running = {node for node, row in rows.items() if is_non_idle(row)}
        if after_stop and (index not in rows or index in running):
            raise self.config_guard.report_restore_failure(index, "重启停机后无法确认实例空闲，拒绝启动",
                                                           after_stop=True)
        self.config_guard.ensure_ready_for_launch(index, is_node_running=index in running, host_idle=not running,
                                                  after_stop=after_stop)

    async def reboot(self, index, *, before_stop=None):
        async with self.launch_lock:
            ops = self.ops()
            if ops.vm_config_guard_enabled:
                self.config_guard.precheck_enrolled(index)
            stop_first = (ops.vm_config_guard_enabled or ops.launch_mode in ("hidden", "headless")
                          or self.hidden() or ops.hide_window_enabled or ops.graceful_shutdown_enabled
                          or ops.performance_mode.enabled or await self.is_headless_instance(index))
            if before_stop is not None:
                before_stop()
            if stop_first:
                token = _HEADLESS_SHUTDOWN.set(False)
                try:
                    await self.shutdown(index)
                    stopped_headless = _HEADLESS_SHUTDOWN.get()
                finally:
                    _HEADLESS_SHUTDOWN.reset(token)
                if stopped_headless and self.headless_reboot_settle_seconds > 0:
                    await asyncio.sleep(self.headless_reboot_settle_seconds)
                if ops.vm_config_guard_enabled:
                    await self.check_launch_config(index, after_stop=True)
            output = await self._launch_locked(index, ops, command="launch" if stop_first else "reboot")
            if not stop_first:
                await self._collect_vm_memory_log(int(index), include_rotated=True)
            return output

    async def launch(self, index, *, hidden=False, command="launch", allow_headless=True,
                     skip_config_guard=False, ephemeral_data: bool = False):
        async with self.launch_lock:
            ops = self.ops()
            if ephemeral_data and (ops.launch_mode != "headless" or not ops.performance_mode.enabled):
                raise ValueError("ephemeral_data_requires_headless")
            if ops.vm_config_guard_enabled and not skip_config_guard:
                await self.check_launch_config(index)
            return await self._launch_locked(index, ops, hidden=hidden, command=command,
                                             allow_headless=allow_headless, ephemeral_data=ephemeral_data)

    async def _launch_locked(self, index, ops, *, hidden=False, command="launch", allow_headless=True,
                             ephemeral_data: bool = False):
        kit = self.kit()
        if ephemeral_data and (ops.launch_mode != "headless" or not ops.performance_mode.enabled):
            raise ValueError("ephemeral_data_requires_headless")
        if allow_headless and ops.launch_mode == "headless":
            if not ops.performance_mode.enabled:
                raise ValueError("纯无头启动必须启用性能模式")
            state = await asyncio.to_thread(ld5_headless.load_state, kit.work, int(index))
            if state is not None and self._matching_headless_process(int(index), state, await self.processes(), kit=kit):
                raise CommandExecutionError(f"实例 {index} 已在运行中，无法重复启动（请先停止或使用重启）")
            fast_verified = await self._try_fast_verified_vulkan(kit, ops.performance_mode, require_headless=True)
            probe = None
            if not fast_verified:
                if kit.root is None:
                    raise ValueError("纯无头启动需要可用的工具包")
                probe = await kit.probe()
                _require_headless_identity(probe)
                if not probe["features"]["headless_broker"]["available"]:
                    raise ValueError("纯无头启动需要包含 headless_broker 的工具包")
            vboxmanage = self._vboxmanage(kit)
            await ensure_instance_vbox_initialized(
                kit.install,
                int(index),
                vboxmanage,
                run=self.run,
                only_if_uninitialized_clone=True,
            )
            shared_system = None
            fallback_reason = None
            prepared_shared = False
            if ops.headless_shared_system_vmdk_enabled:
                prepared_shared = True
                try:
                    shared_system = await prepare_shared_system_vmdk(kit, vboxmanage, self.run)
                    compatibility = await asyncio.to_thread(check_node_compatibility, kit, int(index), shared_system)
                    if not compatibility["compatible"]:
                        fallback_reason = getattr(compatibility["reason"], "value", compatibility["reason"])
                        shared_system = None
                except SharedSystemVmdkError as error:
                    fallback_reason = getattr(error.reason, "value", str(error.reason))
                if fallback_reason:
                    log.warning("VM {} shared system.vmdk fallback to own-normal: {}", index, fallback_reason)
            spec = prepare_ephemeral_vbox(kit.install, kit.work, int(index), shared_system=shared_system)
            if fallback_reason:
                spec = replace(spec, system_disk_fallback_reason=fallback_reason)
            if not fast_verified:
                if prepared_shared and not probe.get("running_instances"):
                    kit._last_status = None
                if not await self._prepare_launch(kit, ops.performance_mode, probe=probe):
                    raise ValueError("纯无头启动需要成功准备隔离 Vulkan 运行时")
            try:
                await self._unregister_vm(vboxmanage, spec.vm_uuid)
            except CommandExecutionError as error:
                if not self._vm_not_registered(error):
                    raise
            cleanup_ephemeral_disks(kit.work, int(index))
            if ephemeral_data:
                try:
                    ephemeral_paths = await create_ephemeral_disks(
                        kit.install, kit.work, int(index), vboxmanage, run=self.run,
                    )
                    spec = prepare_ephemeral_vbox(
                        kit.install, kit.work, int(index), shared_system=shared_system,
                        ephemeral_data=True, ephemeral_disk_paths=ephemeral_paths,
                    )
                except BaseException:
                    cleanup_ephemeral_disks(kit.work, int(index))
                    raise
            try:
                await self._register_vm(vboxmanage, spec.vbox_path)
            except BaseException:
                try:
                    await self._unregister_vm(vboxmanage, spec.vm_uuid)
                except CommandExecutionError as error:
                    if not self._vm_not_registered(error):
                        raise
                cleanup_ephemeral_disks(kit.work, int(index), tuple(spec.ephemeral_disk_paths))
                raise
            spec.stop_file.unlink(missing_ok=True)
            settings = self.global_settings()
            fps = ops.performance_mode.hidden_active_fps or (getattr(settings, "fps", None) if settings else None)
            if not isinstance(fps, int) or fps <= 0:
                fps = 24
            atomic_write_bytes(spec.broker_config_path, serialize_json({
                "instances": [{
                    "tag": f"leidian{index}",
                    "index": int(index),
                    "width": spec.width,
                    "height": spec.height,
                    "fps": fps,
                    "framePacer": True,
                }],
            }))
            await asyncio.to_thread(prepare_vk_pipeline_cache_for_launch, kit.work, int(index))
            env_mode = {**asdict(ops.performance_mode), "index": int(index)}
            env = build_headless_env(kit, env_mode, kit.work)
            broker = kit.root / "bin" / "ld5_headless_broker.exe"
            runtime_dir = kit.root / "runtime"
            broker_pid = broker_ticks = headless_pid = headless_ticks = None
            state = {"index": int(index), "vm_uuid": spec.vm_uuid, "vm_name": spec.vm_name,
                     "vbox_path": str(spec.vbox_path), "stop_file": str(spec.stop_file),
                     "broker_config_path": str(spec.broker_config_path), "adb_port": spec.adb_port,
                     "headless_pid": None, "headless_start_ticks": None,
                     "broker_pid": None, "broker_start_ticks": None,
                     "install_dir": str(kit.install),
                     "system_disk_mode": spec.system_disk_mode,
                     "system_disk_path": spec.system_disk_path,
                     "system_disk_uuid": spec.system_disk_uuid,
                     "system_disk_fallback_reason": spec.system_disk_fallback_reason,
                     "ephemeral_data": bool(ephemeral_data),
                     "ephemeral_disk_paths": list(spec.ephemeral_disk_paths)}
            try:
                broker_pid, broker_ticks = spawn_detached(
                    [str(broker), "--serve", "--config", str(spec.broker_config_path), "--stop-file",
                     str(spec.stop_file), "--duration-ms", "0"], cwd=runtime_dir, env=env,
                    breakaway_from_job=self.breakaway())
                state.update(broker_pid=broker_pid, broker_start_ticks=broker_ticks)
                headless_pid, headless_ticks = spawn_detached(
                    [str(runtime_dir / "LdVBoxHeadless.exe"), "--startvm", spec.vm_uuid,
                     "--comment", f"leidian{index}", "--vrde", "off"], cwd=runtime_dir, env=env,
                    breakaway_from_job=self.breakaway())
                state.update(headless_pid=headless_pid, headless_start_ticks=headless_ticks)
                save_state(kit.work, state)
            except BaseException as error:
                try:
                    if broker_pid is not None:
                        await self._shutdown_headless(int(index), state)
                    else:
                        spec.stop_file.write_text("stop\n", encoding="ascii")
                        await self._unregister_vm(vboxmanage, spec.vm_uuid)
                        cleanup_ephemeral_disks(kit.work, int(index), tuple(spec.ephemeral_disk_paths))
                except BaseException as rollback_error:
                    if isinstance(rollback_error, CommandExecutionError) and self._vm_not_registered(rollback_error):
                        pass
                    else:
                        error.add_note(f"headless launch rollback failed: {rollback_error}")
                raise
            if ops.performance_mode.tune_running:
                self._schedule_tune(kit, index, headless_identity=(headless_pid, headless_ticks, kit.install))
            return None
        vulkan = ops.performance_mode.enabled and (
            await self._try_fast_verified_vulkan(kit, ops.performance_mode, require_headless=False)
            or await self._prepare_launch(kit, ops.performance_mode)
        )
        argv = self.console(command, "--index", index)
        if hidden or self.hidden() or ops.hide_window_enabled or ops.launch_mode == "hidden":
            argv.append("--hide")
        detach_job = self.breakaway()
        output = await self.run(argv, breakaway_from_job=detach_job, inherit_job=not detach_job, detach_stdio=True)
        if vulkan and ops.performance_mode.tune_running:
            self._schedule_tune(kit, index)
        return output

    async def _tune(self, kit, index, *, headless_identity: tuple[int, int, Path] | None = None):
        try:
            async with asyncio.timeout(90):
                if headless_identity is not None:
                    while True:
                        if await self.headless_identity(index) != headless_identity:
                            return
                        try:
                            if await self._headless_boot_completed(index, self.paths().adb.strip('"'), 5):
                                if await self.headless_identity(index) != headless_identity:
                                    return
                                break
                        except (CommandExecutionError, OSError, TimeoutError):
                            pass
                        await asyncio.sleep(1)
                    row = None
                else:
                    while not (row := (await self.list2()).get(index)) or not row.android_started:
                        await asyncio.sleep(1)
                affinity_mode = self.ops().performance_mode.affinity_mode
                if row is None or await self.is_headless_instance(index) or row.dnplayer_pid is None:
                    flags = ["--apply", "--only-index", str(index)]
                    if affinity_mode != "none":
                        flags += ["--affinity", affinity_mode]
                    await self.run([str(kit.root / "bin" / "ld5_host_tuner.exe"), *flags], timeout=30,
                                   log_output=False)
                else:
                    flags = ["-Indices", str(index)]
                    if affinity_mode != "none":
                        flags += ["-AffinityMode", affinity_mode]
                    result = await kit.invoke(FLEET, "TuneRunning", *flags)
                    if not result["ok"]:
                        raise ValueError(result["error"])
        except asyncio.CancelledError:
            raise
        except (CommandExecutionError, OSError, ValueError, TimeoutError) as error:
            detail = str(error).strip() or type(error).__name__
            log.warning("VM {} 运行中调优失败：{}", index, detail)

    async def switch(self, mode, *, allow_drain):
        async with self.launch_lock:
            self._verified_vulkan = None
            kit = self.kit()
            probe = await kit.probe()
            if probe["verified_runtime_mode"] in ("conflict", "unknown"):
                return {"ok": False, "error": "无法确认宿主运行时归属"}
            if mode.enabled and not probe["features"]["runtime_vulkan"]["available"]:
                return {"ok": False, "error": probe["features"]["runtime_vulkan"]["reason"]}
            if await self.unknown_vms(fresh=True):
                return {"ok": False, "error": "宿主机存在归属不明的 LD5 实例"}
            running = [index for index, row in (await call_fresh_list2(self)).items() if is_non_idle(row)]
            if running and not allow_drain:
                return {"ok": False, "error": "现在有运行实例，请确认后提交切换任务"}
            for index in running:
                await self.shutdown(index)
            if any(is_non_idle(row) for row in (await call_fresh_list2(self)).values()) or await self.unknown_vms(fresh=True):
                return {"ok": False, "error": "未确认宿主机实例全部停止"}
            release_idle_stock = False
            if mode.enabled and not await self.wait_idle_service(kit, stock=True, timeout=5):
                if not self._only_idle_stock_service(await self.processes()):
                    return {"ok": False, "error": "原版 LD5 服务未自退且宿主存在活动或未知 LD5 进程"}
                release_idle_stock = True
            try:
                if probe["verified_runtime_mode"] == "vulkan" or not mode.enabled:
                    await self.wait_idle_service(kit)
                    rolled = await kit.invoke(FLEET, "StopAndRollback", checked=True)
                    if not rolled["ok"]:
                        raise ValueError(rolled["error"])
                if mode.enabled:
                    result = (await self._start(kit, mode, release_idle_stock=True) if release_idle_stock
                              else await self._start(kit, mode))
                else:
                    result = await kit.status(checked=True)
                expected = "vulkan" if mode.enabled else "stock"
                if result["verified_runtime_mode"] != expected or result["Instances"]:
                    raise ValueError("切换后的运行模式与目标不一致")
            except (CommandExecutionError, OSError, ValueError, TimeoutError, KeyError) as error:
                return {"ok": False, "recovery_required": True, "error": str(error)}
            return {"ok": True, "verified_runtime_mode": expected, "performance_mode": asdict(mode)}
