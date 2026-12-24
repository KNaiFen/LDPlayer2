from __future__ import annotations

import ctypes
from ctypes import wintypes as win
import os
import subprocess
import sys


CREATE_SUSPENDED = 0x00000004
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_QUERY = 0x0004
SUPERVISOR_JOB_ENV = "LDPLAYER2_SUPERVISOR_JOB_NAME"


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", win.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", win.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", win.DWORD), ("scheduling", win.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
        ("memory_limits", ctypes.c_size_t * 4),
    ]


class SupervisorJob:
    flags = KILL_ON_JOB_CLOSE | 0x0800

    def __init__(self, *, name: str | None = None) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [win.LPVOID, win.LPCWSTR]
        kernel.CreateJobObjectW.restype = win.HANDLE
        kernel.SetInformationJobObject.argtypes = [win.HANDLE, ctypes.c_int, win.LPVOID, win.DWORD]
        kernel.SetInformationJobObject.restype = win.BOOL
        kernel.AssignProcessToJobObject.argtypes = [win.HANDLE, win.HANDLE]
        kernel.AssignProcessToJobObject.restype = win.BOOL
        kernel.CloseHandle.argtypes = [win.HANDLE]
        kernel.CloseHandle.restype = win.BOOL
        self.kernel = kernel
        self.name = name
        self.handle = kernel.CreateJobObjectW(None, name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = self.flags
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process_handle: int) -> None:
        if not self.kernel.AssignProcessToJobObject(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.handle is not None:
            handle, self.handle = self.handle, None
            self.kernel.CloseHandle(handle)


class ShortLivedToolJob(SupervisorJob):
    flags = KILL_ON_JOB_CLOSE


def windows_creation_flags(*, breakaway_from_job: bool = False, suspended: bool = False) -> int:
    return (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            | (CREATE_BREAKAWAY_FROM_JOB if breakaway_from_job else 0)
            | (CREATE_SUSPENDED if suspended else 0))


def _open_job(name: str) -> int:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [win.DWORD, win.BOOL, win.LPCWSTR]
    kernel.OpenJobObjectW.restype = win.HANDLE
    handle = kernel.OpenJobObjectW(JOB_OBJECT_QUERY, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _is_in_job(process: int = -1, job: int | None = None) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.IsProcessInJob.argtypes = [win.HANDLE, win.HANDLE, ctypes.POINTER(win.BOOL)]
    kernel.IsProcessInJob.restype = win.BOOL
    assigned = win.BOOL()
    if not kernel.IsProcessInJob(process, job, ctypes.byref(assigned)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(assigned.value)


def probe_job_breakaway() -> str:
    if sys.platform != "win32":
        return "not_required"
    import _winapi

    job_handle = process = thread = None
    try:
        try:
            if not _is_in_job():
                return "not_required"
            job_name = os.environ.get(SUPERVISOR_JOB_ENV, "").strip()
            job_handle = _open_job(job_name) if job_name else None
            if job_handle is not None and not _is_in_job(-1, job_handle):
                return "blocked"
            process, thread, _, _ = _winapi.CreateProcess(
                sys.executable, subprocess.list2cmdline([sys.executable, "-c", "pass"]),
                None, None, False, windows_creation_flags(breakaway_from_job=True, suspended=True),
                None, None, subprocess.STARTUPINFO(),
            )
            in_job = _is_in_job(process, job_handle) if job_handle is not None else _is_in_job(process)
            return "blocked" if in_job else "verified"
        finally:
            try:
                if process is not None:
                    try:
                        _winapi.TerminateProcess(process, 1)
                        if _winapi.WaitForSingleObject(process, 5000) != _winapi.WAIT_OBJECT_0:
                            raise OSError("suspended probe did not terminate")
                    finally:
                        try:
                            _winapi.CloseHandle(thread)
                        finally:
                            _winapi.CloseHandle(process)
            finally:
                if job_handle is not None:
                    _winapi.CloseHandle(job_handle)
    except OSError:
        return "blocked"
