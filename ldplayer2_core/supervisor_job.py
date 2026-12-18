from __future__ import annotations

import ctypes
from ctypes import wintypes as win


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
    def __init__(self) -> None:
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
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process_handle: int) -> None:
        if not self.kernel.AssignProcessToJobObject(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)
