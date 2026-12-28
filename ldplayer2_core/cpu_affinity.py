from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import PureWindowsPath
from time import monotonic
from typing import Any, Awaitable, Callable, Protocol
from weakref import WeakValueDictionary

from .utils import async_run_exec


ALL_PROCESSOR_GROUPS = 0xFFFF
MAX_SUPPORTED_LOGICAL_PROCESSORS = 64
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_INFORMATION = 0x0200
VALID_LIST2_ANDROID_STATES = frozenset({0, 1, 2})
_list2_locks: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakValueDictionary()
SUPPORTED_VBOX_PROCESS_NAMES = frozenset({
    "ldvboxheadless.exe",
    "ld9boxheadless.exe",
})


class CpuAffinityError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LDPlayerProcessRecord:
    index: int
    title: str
    android_started: bool
    dnplayer_pid: int | None
    vbox_pid: int | None
    starting: bool = False


@dataclass(frozen=True)
class ProcessAffinitySnapshot:
    pid: int
    executable_name: str
    process_mask: int
    system_mask: int


class ProcessAffinityAPI(Protocol):
    @property
    def mask_width(self) -> int: ...

    def total_logical_processors(self) -> int: ...

    def read_process(self, pid: int) -> ProcessAffinitySnapshot: ...

    def set_single_cpu(self, pid: int, cpu_index: int) -> ProcessAffinitySnapshot: ...


class WindowsKernelGateway(Protocol):
    @property
    def pointer_bits(self) -> int: ...

    def active_processor_count(self) -> int: ...

    def open_process(self, pid: int, access: int) -> Any: ...

    def query_process_image_name(self, handle: Any) -> str: ...

    def get_process_affinity(self, handle: Any) -> tuple[int, int]: ...

    def set_process_affinity(self, handle: Any, mask: int) -> None: ...

    def close_handle(self, handle: Any) -> None: ...


class _CtypesWindowsKernel:
    def __init__(self) -> None:
        if os.name != "nt":
            raise CpuAffinityError("unsupported_platform", "CPU affinity requires Windows")

        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
        self._kernel32.GetActiveProcessorCount.restype = wintypes.DWORD
        self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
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
        self._kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        self._kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

    @property
    def pointer_bits(self) -> int:
        return self._ctypes.sizeof(self._ctypes.c_size_t) * 8

    def _last_error(self, code: str, operation: str) -> CpuAffinityError:
        return CpuAffinityError(code, f"{operation} failed winerror={self._ctypes.get_last_error()}")

    def active_processor_count(self) -> int:
        count = int(self._kernel32.GetActiveProcessorCount(ALL_PROCESSOR_GROUPS))
        if count <= 0:
            raise self._last_error("processor_count_failed", "GetActiveProcessorCount")
        return count

    def open_process(self, pid: int, access: int) -> Any:
        handle = self._kernel32.OpenProcess(access, False, pid)
        if not handle:
            raise self._last_error("open_process_failed", "OpenProcess")
        return handle

    def query_process_image_name(self, handle: Any) -> str:
        capacity = 32768
        buffer = self._ctypes.create_unicode_buffer(capacity)
        length = self._wintypes.DWORD(capacity)
        if not self._kernel32.QueryFullProcessImageNameW(handle, 0, buffer, self._ctypes.byref(length)):
            raise self._last_error("query_process_name_failed", "QueryFullProcessImageNameW")
        return buffer.value[: int(length.value)]

    def get_process_affinity(self, handle: Any) -> tuple[int, int]:
        process_mask = self._ctypes.c_size_t()
        system_mask = self._ctypes.c_size_t()
        if not self._kernel32.GetProcessAffinityMask(
            handle,
            self._ctypes.byref(process_mask),
            self._ctypes.byref(system_mask),
        ):
            raise self._last_error("query_affinity_failed", "GetProcessAffinityMask")
        return int(process_mask.value), int(system_mask.value)

    def set_process_affinity(self, handle: Any, mask: int) -> None:
        if not self._kernel32.SetProcessAffinityMask(handle, self._ctypes.c_size_t(mask)):
            raise self._last_error("set_affinity_failed", "SetProcessAffinityMask")

    def close_handle(self, handle: Any) -> None:
        self._kernel32.CloseHandle(handle)


class WindowsProcessAffinityAPI:
    def __init__(self, gateway: WindowsKernelGateway | None = None) -> None:
        self._gateway = gateway or _CtypesWindowsKernel()

    @property
    def mask_width(self) -> int:
        return self._gateway.pointer_bits

    def total_logical_processors(self) -> int:
        return self._gateway.active_processor_count()

    def _snapshot(self, pid: int, access: int) -> ProcessAffinitySnapshot:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise CpuAffinityError("invalid_pid", "VBox PID must be a positive integer")
        handle = self._gateway.open_process(pid, access)
        try:
            image_path = self._gateway.query_process_image_name(handle)
            executable_name = PureWindowsPath(image_path).name
            if executable_name.casefold() not in SUPPORTED_VBOX_PROCESS_NAMES:
                raise CpuAffinityError(
                    "unexpected_process_name",
                    f"PID {pid} belongs to unexpected process {executable_name!r}",
                )
            process_mask, system_mask = self._gateway.get_process_affinity(handle)
            if process_mask <= 0 or system_mask <= 0:
                raise CpuAffinityError("invalid_affinity_mask", f"PID {pid} returned an empty affinity mask")
            return ProcessAffinitySnapshot(
                pid=pid,
                executable_name=executable_name,
                process_mask=process_mask,
                system_mask=system_mask,
            )
        finally:
            self._gateway.close_handle(handle)

    def read_process(self, pid: int) -> ProcessAffinitySnapshot:
        return self._snapshot(pid, PROCESS_QUERY_LIMITED_INFORMATION)

    def set_single_cpu(self, pid: int, cpu_index: int) -> ProcessAffinitySnapshot:
        if isinstance(cpu_index, bool) or not isinstance(cpu_index, int) or cpu_index < 0:
            raise CpuAffinityError("invalid_cpu_index", "CPU index must be a non-negative integer")
        handle = self._gateway.open_process(
            pid,
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_INFORMATION,
        )
        try:
            image_path = self._gateway.query_process_image_name(handle)
            executable_name = PureWindowsPath(image_path).name
            if executable_name.casefold() not in SUPPORTED_VBOX_PROCESS_NAMES:
                raise CpuAffinityError(
                    "unexpected_process_name",
                    f"PID {pid} belongs to unexpected process {executable_name!r}",
                )
            process_mask, system_mask = self._gateway.get_process_affinity(handle)
            requested_mask = 1 << cpu_index
            if requested_mask > ((1 << self.mask_width) - 1) or not system_mask & requested_mask:
                raise CpuAffinityError(
                    "cpu_not_available",
                    f"CPU {cpu_index} is not available to PID {pid}",
                )
            self._gateway.set_process_affinity(handle, requested_mask)
            return ProcessAffinitySnapshot(
                pid=pid,
                executable_name=executable_name,
                process_mask=requested_mask,
                system_mask=system_mask,
            )
        finally:
            self._gateway.close_handle(handle)


def parse_ldplayer_list2(output: str, *, strict: bool = False) -> dict[int, LDPlayerProcessRecord]:
    output = str(output or "")
    if strict and "\ufffd" in output:
        raise ValueError("empty LDPlayer list2 output")
    records: dict[int, LDPlayerProcessRecord] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = [field.strip() for field in line.split(",")]
        try:
            index = int(fields[0])
        except (IndexError, ValueError):
            if strict:
                raise ValueError("invalid LDPlayer list2 index") from None
            continue
        if index < 0:
            if strict:
                raise ValueError("negative LDPlayer list2 index")
            continue

        parsed_tail: list[int] | None = None
        title = ""
        for tail_size in (8, 5):
            if len(fields) < tail_size + 2:
                continue
            try:
                candidate = [int(value) for value in fields[-tail_size:]]
            except ValueError:
                continue
            if candidate[2] not in VALID_LIST2_ANDROID_STATES:
                continue
            parsed_tail = candidate
            title = ",".join(fields[1:-tail_size]).strip()
            break
        if parsed_tail is None:
            if strict:
                raise ValueError(f"incomplete LDPlayer list2 record for index {index}")
            continue
        if strict and index in records:
            raise ValueError(f"duplicate LDPlayer list2 record for index {index}")

        dnplayer_pid = parsed_tail[3] if parsed_tail[3] > 0 else None
        vbox_pid = parsed_tail[4] if parsed_tail[4] > 0 else None
        records[index] = LDPlayerProcessRecord(
            index=index,
            title=title,
            android_started=parsed_tail[2] == 1,
            dnplayer_pid=dnplayer_pid,
            vbox_pid=vbox_pid,
            starting=parsed_tail[2] == 2,
        )
    if strict and not records:
        raise ValueError("empty LDPlayer list2 output")
    return records


def get_list2_lock() -> asyncio.Lock:
    return _list2_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


async def read_list2(command, run, *, timeout, lock_held: bool = False):
    async def read():
        output = await run(command, timeout=timeout, encoding="gbk", log_output=False)
        try:
            return parse_ldplayer_list2(output, strict=True)
        except ValueError:
            await asyncio.sleep(0.15)
        output = await run(command, timeout=timeout, encoding="gbk", log_output=False)
        return parse_ldplayer_list2(output, strict=True)

    if lock_held:
        return await read()
    async with get_list2_lock():
        return await read()


def is_non_idle(record: LDPlayerProcessRecord) -> bool:
    return record.android_started or record.starting or record.dnplayer_pid is not None or record.vbox_pid is not None


def select_cpu_index(system_mask: int, bound_masks: list[int]) -> int:
    available = [index for index in range(system_mask.bit_length()) if system_mask & (1 << index)]
    if not available:
        raise CpuAffinityError("no_available_cpu", "system affinity mask contains no available CPU")

    counts = {index: 0 for index in available}
    for mask in bound_masks:
        if mask <= 0 or mask & (mask - 1):
            continue
        cpu_index = mask.bit_length() - 1
        if cpu_index in counts:
            counts[cpu_index] += 1

    minimum = min(counts.values())
    candidates = [index for index, count in counts.items() if count == minimum]
    return min(candidates) if minimum == 0 else max(candidates)


def _mask_text(mask: int | None) -> str | None:
    return f"0x{mask:X}" if isinstance(mask, int) and mask >= 0 else None


class CPUAffinityController:
    def __init__(
        self,
        process_api: ProcessAffinityAPI | None = None,
        *,
        poll_timeout_seconds: float = 15,
        poll_interval_seconds: float = 0.5,
        list2_timeout_seconds: float = 3,
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        list2_runner: Callable[[str, float], Awaitable[str]] | None = None,
        records_provider: Callable[[float], Awaitable[dict[int, LDPlayerProcessRecord]]] | None = None,
    ) -> None:
        self._process_api = process_api
        self.poll_timeout_seconds = poll_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.list2_timeout_seconds = list2_timeout_seconds
        self._clock = clock
        self._sleep = sleep
        self._list2_runner = list2_runner or self._run_list2
        self._records_provider = records_provider
        self._assign_lock = asyncio.Lock()
        self._tracked_pids: dict[int, int] = {}

    async def _run_list2(self, ldconsole_path: str, timeout: float) -> str:
        return await async_run_exec(
            (ldconsole_path, "list2"),
            timeout=timeout,
            encoding="gbk",
        )

    def _api(self) -> ProcessAffinityAPI:
        if self._process_api is None:
            self._process_api = WindowsProcessAffinityAPI()
        return self._process_api

    async def _records(self, ldconsole_path: str, timeout: float) -> dict[int, LDPlayerProcessRecord]:
        if self._records_provider is not None:
            return await self._records_provider(timeout)
        return parse_ldplayer_list2(await self._list2_runner(str(ldconsole_path), timeout))

    async def current_vbox_pid(self, node_id: int, ldconsole_path: str) -> int | None:
        record = (await self._records(ldconsole_path, self.list2_timeout_seconds)).get(int(node_id))
        return record.vbox_pid if record is not None else None

    @staticmethod
    def disabled_result(node_id: int) -> dict[str, Any]:
        return {
            "status": "disabled",
            "node_id": int(node_id),
            "pid": None,
            "cpu_index": None,
            "mask": None,
            "logical_processor_count": None,
            "available_processor_count": None,
            "warning_code": None,
            "message": None,
        }

    @staticmethod
    def scheduled_result(node_id: int) -> dict[str, Any]:
        return {
            "status": "scheduled",
            "node_id": int(node_id),
            "pid": None,
            "cpu_index": None,
            "mask": None,
            "logical_processor_count": None,
            "available_processor_count": None,
            "warning_code": None,
            "message": None,
        }

    @staticmethod
    def _result(
        status: str,
        node_id: int,
        *,
        pid: int | None = None,
        cpu_index: int | None = None,
        mask: int | None = None,
        logical_processor_count: int | None = None,
        available_processor_count: int | None = None,
        warning_code: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "node_id": int(node_id),
            "pid": pid,
            "cpu_index": cpu_index,
            "mask": _mask_text(mask),
            "logical_processor_count": logical_processor_count,
            "available_processor_count": available_processor_count,
            "warning_code": warning_code,
            "message": message,
        }

    async def apply_after_start(
        self,
        node_id: int,
        ldconsole_path: str,
        *,
        previous_pid: int | None = None,
        known_pid: int | None = None,
    ) -> dict[str, Any]:
        logical_count: int | None = None
        target_pid: int | None = None
        cpu_index: int | None = None
        result_mask: int | None = None
        available_count: int | None = None
        try:
            api = self._api()
            logical_count = api.total_logical_processors()
            if logical_count > MAX_SUPPORTED_LOGICAL_PROCESSORS or logical_count > api.mask_width:
                return self._result(
                    "warning",
                    node_id,
                    logical_processor_count=logical_count,
                    warning_code="unsupported_processor_groups",
                    message=(
                        f"CPU affinity supports at most {min(MAX_SUPPORTED_LOGICAL_PROCESSORS, api.mask_width)} "
                        "logical processors"
                    ),
                )

            deadline = self._clock() + self.poll_timeout_seconds
            records: dict[int, LDPlayerProcessRecord] = {}
            fallback_pid: int | None = None
            last_error: Exception | None = None
            use_known_pid = type(known_pid) is int and known_pid > 0 and known_pid != previous_pid
            if use_known_pid:
                target_pid = known_pid
            while target_pid is None and self._clock() < deadline:
                remaining = max(0.01, deadline - self._clock())
                try:
                    records = await self._records(ldconsole_path, min(self.list2_timeout_seconds, remaining))
                    record = records.get(int(node_id))
                    observed_pid = record.vbox_pid if record is not None else None
                    if observed_pid is not None and observed_pid != previous_pid:
                        target_pid = observed_pid
                        break
                    if observed_pid is not None:
                        fallback_pid = observed_pid
                    last_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    last_error = error

                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                await self._sleep(min(self.poll_interval_seconds, remaining))

            if target_pid is None and fallback_pid is not None:
                target_pid = fallback_pid

            if target_pid is None:
                message = (
                    "new VBox PID did not appear before the affinity deadline"
                    if previous_pid is not None
                    else "VBox PID did not appear before the affinity deadline"
                )
                if last_error is not None:
                    message = f"{message}; last_error={type(last_error).__name__}"
                return self._result(
                    "warning",
                    node_id,
                    logical_processor_count=logical_count,
                    warning_code="vbox_pid_timeout",
                    message=message,
                )

            async with self._assign_lock:
                target = api.read_process(target_pid)
                result_mask = target.process_mask
                available_count = target.system_mask.bit_count()
                if target.process_mask > 0 and target.process_mask & (target.process_mask - 1) == 0:
                    cpu_index = target.process_mask.bit_length() - 1
                    self._tracked_pids[int(node_id)] = target_pid
                    return self._result(
                        "already_bound",
                        node_id,
                        pid=target_pid,
                        cpu_index=cpu_index,
                        mask=target.process_mask,
                        logical_processor_count=logical_count,
                        available_processor_count=available_count,
                    )

                if use_known_pid:
                    try:
                        async with asyncio.timeout(self.list2_timeout_seconds):
                            records = await self._records(ldconsole_path, self.list2_timeout_seconds)
                    except (OSError, RuntimeError, ValueError) as error:
                        logging.getLogger(__name__).warning(
                            "CPU affinity using tracked PIDs after list2 failed: %s", type(error).__name__,
                        )

                candidate_pids: list[int] = []
                seen_pids: set[int] = {target_pid}
                for record in records.values():
                    if record.vbox_pid is not None and record.vbox_pid not in seen_pids:
                        seen_pids.add(record.vbox_pid)
                        candidate_pids.append(record.vbox_pid)
                for tracked_node, tracked_pid in self._tracked_pids.items():
                    if tracked_node == int(node_id):
                        continue
                    if tracked_pid not in seen_pids:
                        seen_pids.add(tracked_pid)
                        candidate_pids.append(tracked_pid)

                bound_masks: list[int] = []
                dead_pids: set[int] = set()
                for pid in candidate_pids:
                    try:
                        snapshot = api.read_process(pid)
                    except CpuAffinityError:
                        dead_pids.add(pid)
                        continue
                    bound_masks.append(snapshot.process_mask)

                for tracked_node, tracked_pid in list(self._tracked_pids.items()):
                    if tracked_pid in dead_pids:
                        self._tracked_pids.pop(tracked_node, None)

                cpu_index = select_cpu_index(target.system_mask, bound_masks)
                result_mask = 1 << cpu_index
                applied = api.set_single_cpu(target_pid, cpu_index)
                self._tracked_pids[int(node_id)] = target_pid
                return self._result(
                    "applied",
                    node_id,
                    pid=target_pid,
                    cpu_index=cpu_index,
                    mask=applied.process_mask,
                    logical_processor_count=logical_count,
                    available_processor_count=applied.system_mask.bit_count(),
                )
        except asyncio.CancelledError:
            raise
        except CpuAffinityError as error:
            return self._result(
                "warning",
                node_id,
                pid=target_pid,
                cpu_index=cpu_index,
                mask=result_mask,
                logical_processor_count=logical_count,
                available_processor_count=available_count,
                warning_code=error.code,
                message=str(error),
            )
        except Exception as error:
            return self._result(
                "warning",
                node_id,
                pid=target_pid,
                cpu_index=cpu_index,
                mask=result_mask,
                logical_processor_count=logical_count,
                available_processor_count=available_count,
                warning_code="unexpected_error",
                message=f"CPU affinity failed with {type(error).__name__}",
            )
