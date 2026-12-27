from __future__ import annotations

import asyncio
import math
import os
import random
import signal
import shutil
import subprocess
from contextlib import ExitStack
from datetime import datetime
from os import PathLike
from tempfile import TemporaryFile
from typing import Any, Awaitable, Callable, Sequence

from .logger import log
from .supervisor_job import ShortLivedToolJob, windows_creation_flags


class CommandExecutionError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        signed_return_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.signed_return_code = signed_return_code
        self.stdout = stdout
        self.stderr = stderr


class CommandTimeoutError(CommandExecutionError):
    pass


class _WindowsJob:
    def __init__(self, kernel32: Any, handle: Any) -> None:
        self._kernel32 = kernel32
        self._handle = handle

    @classmethod
    def attach(cls, proc: asyncio.subprocess.Process) -> _WindowsJob:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job_handle = kernel32.CreateJobObjectW(None, None)
        if not job_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            transport = getattr(proc, "_transport", None)
            popen = transport.get_extra_info("subprocess") if transport is not None else None
            process_handle = getattr(popen, "_handle", None)
            if process_handle is None:
                raise RuntimeError("asyncio subprocess handle is unavailable")
            if not kernel32.AssignProcessToJobObject(job_handle, wintypes.HANDLE(int(process_handle))):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            kernel32.CloseHandle(job_handle)
            raise
        return cls(kernel32, job_handle)

    def terminate(self) -> None:
        import ctypes

        handle = self._handle
        if handle is None:
            return
        try:
            if not self._kernel32.TerminateJobObject(handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.close()

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        self._kernel32.CloseHandle(handle)


def _decode_command_output(output: bytes, encoding: str) -> str:
    try:
        return output.decode(encoding, errors="replace")
    except LookupError:
        return output.decode("utf-8", errors="replace")


def _short_command_output(output: bytes, encoding: str, limit: int = 500) -> str:
    text = _decode_command_output(output, encoding).strip()
    if not text:
        return "<empty>"
    normalized = text.replace("\r", "\\r").replace("\n", "\\n")
    return normalized if len(normalized) <= limit else f"{normalized[:limit]}..."


def _signed_return_code(return_code: int) -> int:
    return return_code - 2**32 if return_code >= 2**31 else return_code


def _command_failure_message(command: str, return_code: int, stdout: bytes, stderr: bytes, encoding: str, timeout: float) -> str:
    signed_code = _signed_return_code(return_code)
    signed_part = f" signed_return_code={signed_code}" if signed_code != return_code else ""
    return (
        "Async_Run_Cmd failed "
        f"return_code={return_code}{signed_part} "
        f"hex_return_code={hex(return_code & 0xFFFFFFFF)} "
        f"timeout={timeout}s "
        f"command={command!r} "
        f"stdout={_short_command_output(stdout, encoding)!r} "
        f"stderr={_short_command_output(stderr, encoding)!r}"
    )


def _attach_windows_job(proc: asyncio.subprocess.Process) -> _WindowsJob | None:
    if os.name != "nt":
        return None
    try:
        return _WindowsJob.attach(proc)
    except Exception as error:
        log.warning(f"Async_Run_Cmd Windows Job Object unavailable error={error!r} pid={proc.pid}")
        return None


def _taskkill_process_tree(pid: int) -> int:
    result = subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode


async def _terminate_process_tree(proc: asyncio.subprocess.Process, windows_job: _WindowsJob | None) -> None:
    if os.name == "nt":
        if windows_job is not None:
            try:
                windows_job.terminate()
            except Exception as error:
                log.error(f"Async_Run_Cmd Job Object termination failed error={error!r} pid={proc.pid}")
                windows_job = None
        if windows_job is None:
            try:
                return_code = await asyncio.to_thread(_taskkill_process_tree, proc.pid)
                if return_code != 0 and proc.returncode is None:
                    log.error(f"Async_Run_Cmd taskkill returned code={return_code} pid={proc.pid}")
            except Exception as error:
                log.error(f"Async_Run_Cmd taskkill failed error={error!r} pid={proc.pid}")
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        return

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError as error:
        log.error(f"Async_Run_Cmd process-group kill failed error={error!r} pid={proc.pid}")
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


async def _reap_process(
    proc: asyncio.subprocess.Process,
    communicate_task: asyncio.Task[tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate_task), 10)
        return stdout or b"", stderr or b""
    except asyncio.TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        communicate_task.cancel()
        await asyncio.gather(communicate_task, return_exceptions=True)
        log.error(f"Async_Run_Cmd process reap timed out pid={proc.pid}")
        return b"", b""


async def _async_run_process(
    spawn: Callable[[], Awaitable[asyncio.subprocess.Process]],
    command_label: str,
    timeout: float,
    encoding: str,
    log_output: bool = True,
    *,
    log_error: bool = True,
    breakaway_from_job: bool = False,
    enforce_kill_on_close_job: bool = False,
) -> str:
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout):
        raise ValueError("command timeout must be a finite number")
    if timeout <= 0:
        raise ValueError("command timeout must be positive")

    start = asyncio.ensure_future(spawn())
    try:
        proc = await asyncio.shield(start)
    except asyncio.CancelledError:
        result, = await asyncio.gather(start, return_exceptions=True)
        if not isinstance(result, BaseException):
            if enforce_kill_on_close_job:
                result.kill()
            elif breakaway_from_job:
                if result.returncode is None:
                    result.kill()
            else:
                await _terminate_process_tree(result, _attach_windows_job(result))
            await _reap_process(result, asyncio.create_task(result.communicate()))
        raise
    except Exception as error:
        log.error(f"Async_Run_Cmd exception error={error!r} timeout={timeout}s command={command_label!r}")
        raise CommandExecutionError(f"command failed to start: {type(error).__name__}") from error

    windows_job = None if breakaway_from_job or enforce_kill_on_close_job else _attach_windows_job(proc)

    async def terminate() -> None:
        if enforce_kill_on_close_job:
            proc.kill()
        elif breakaway_from_job:
            if proc.returncode is None:
                proc.kill()
        else:
            await _terminate_process_tree(proc, windows_job)
    communicate_task = asyncio.create_task(proc.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate_task), timeout)
    except asyncio.TimeoutError as error:
        await terminate()
        stdout, stderr = await _reap_process(proc, communicate_task)
        if not log_output:
            stdout = stderr = b""
        (log.error if log_error else log.trace)(
            f"Async_Run_Cmd timeout timeout={timeout}s command={command_label!r} "
            f"stdout={_short_command_output(stdout, encoding)!r} "
            f"stderr={_short_command_output(stderr, encoding)!r}"
        )
        raise CommandTimeoutError(f"command timed out after {timeout}s") from error
    except asyncio.CancelledError:
        await terminate()
        await _reap_process(proc, communicate_task)
        log.warning(f"Async_Run_Cmd cancelled timeout={timeout}s command={command_label!r}")
        raise
    except Exception as error:
        await terminate()
        await _reap_process(proc, communicate_task)
        log.error(f"Async_Run_Cmd exception error={error!r} timeout={timeout}s command={command_label!r}")
        raise CommandExecutionError(f"command execution failed: {type(error).__name__}") from error

    stdout, stderr = stdout or b"", stderr or b""
    if proc.returncode != 0:
        await terminate()
        err_stderr = _short_command_output(stderr, encoding)
        if not log_output:
            stdout = stderr = b""
        (log.error if log_error else log.trace)(
            _command_failure_message(command_label, proc.returncode, stdout, stderr, encoding, timeout)
        )
        signed_return_code = _signed_return_code(proc.returncode)
        raise CommandExecutionError(
            f"command exited with exit code {signed_return_code}",
            signed_return_code=signed_return_code,
            stdout=_short_command_output(stdout, encoding),
            stderr=err_stderr,
        )

    if windows_job is not None:
        windows_job.close()
    return _decode_command_output(stdout, encoding)


def _subprocess_kwargs(*, breakaway_from_job: bool = False, detach_stdio: bool = False) -> dict[str, Any]:
    process_kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if detach_stdio:
        process_kwargs.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        process_kwargs["creationflags"] = windows_creation_flags(breakaway_from_job=breakaway_from_job)
    else:
        process_kwargs["start_new_session"] = True
    return process_kwargs


async def async_run_cmd(command: str, timeout: float = 10, encoding: str = "utf-8", *,
                        enforce_kill_on_close_job: bool = False, breakaway_from_job: bool = False,
                        detach_stdio: bool = False) -> str:
    if enforce_kill_on_close_job and os.name == "nt":
        shell = os.environ.get("ComSpec") or os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
        if not os.path.isabs(shell):
            raise ValueError("command shell path must be absolute")
        spawn = lambda: _spawn_short_tool(shell, f'"{shell}" /c "{command}"')
    else:
        spawn = lambda: asyncio.create_subprocess_shell(command, **_subprocess_kwargs(
            breakaway_from_job=breakaway_from_job, detach_stdio=detach_stdio,
        ))
    return await _run_track(spawn, command, timeout, encoding, True,
                            enforce_kill_on_close_job, breakaway_from_job, detach_stdio)


async def async_run_exec(
    argv: Sequence[str | PathLike[str]],
    timeout: float = 10,
    encoding: str = "utf-8",
    *,
    log_output: bool = True,
    log_error: bool = True,
    command_label: str | None = None,
    enforce_kill_on_close_job: bool = False,
    breakaway_from_job: bool = False,
    detach_stdio: bool = False,
    inherit_job: bool = False,
) -> str:
    if isinstance(argv, (str, bytes)) or not argv:
        raise ValueError("command argv must be a non-empty sequence")
    normalized: list[str] = []
    for index, value in enumerate(argv):
        item = os.fspath(value)
        if not isinstance(item, str) or (index == 0 and not item.strip()):
            raise ValueError("command argv must contain text values and a non-empty executable")
        normalized.append(item)
    resolved_label = command_label if command_label is not None else repr(tuple(normalized))
    if enforce_kill_on_close_job and os.name == "nt":
        spawn = lambda: _spawn_short_tool(None, subprocess.list2cmdline(normalized))
    else:
        spawn = lambda: asyncio.create_subprocess_exec(*normalized, **_subprocess_kwargs(
            breakaway_from_job=breakaway_from_job, detach_stdio=detach_stdio,
        ))
    if inherit_job:
        if enforce_kill_on_close_job or breakaway_from_job or not detach_stdio:
            raise ValueError("inherited job runs must use detached stdio without other Job options")
        # Reap only the launcher, leaving the inherited supervisor Job unchanged.
        return await _async_run_process(spawn, resolved_label, timeout, encoding, log_output,
                                        log_error=log_error, breakaway_from_job=True)
    return await _run_track(spawn, resolved_label, timeout, encoding, log_output,
                            enforce_kill_on_close_job, breakaway_from_job, detach_stdio,
                            log_error=log_error)


async def _run_track(spawn: Callable[[], Awaitable[asyncio.subprocess.Process | _SuspendedTool]], label: str,
                     timeout: float, encoding: str, log_output: bool, short_job: bool, breakaway: bool, detach: bool,
                     *, log_error: bool = True) -> str:
    if (short_job and (breakaway or detach)) or (breakaway and not detach):
        raise ValueError("short tool jobs and detached breakaway launches are separate paths")
    return await _async_run_process(spawn, label, timeout, encoding, log_output,
                                    log_error=log_error,
                                    breakaway_from_job=breakaway, enforce_kill_on_close_job=short_job and os.name == "nt")


class _SuspendedTool:
    def __init__(self, process, pid, job, files, stdout, stderr):
        self.handle, self.pid, self.job, self.files = process, pid, job, files
        self.stdout, self.stderr = stdout, stderr
        self.returncode = None

    def kill(self) -> None:
        if self.job is not None:
            self.job.close()
            self.job = None

    async def communicate(self) -> tuple[bytes, bytes]:
        import _winapi

        try:
            while _winapi.WaitForSingleObject(self.handle, 0) == _winapi.WAIT_TIMEOUT:
                await asyncio.sleep(0.02)
            self.returncode = _winapi.GetExitCodeProcess(self.handle)
            self.kill()
            self.stdout.seek(0)
            self.stderr.seek(0)
            return self.stdout.read(), self.stderr.read()
        finally:
            self.kill()
            _winapi.CloseHandle(self.handle)
            self.files.close()


async def _spawn_short_tool(executable: str | None, command: str) -> _SuspendedTool:
    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes as win

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.ResumeThread.argtypes = [win.HANDLE]
    kernel.ResumeThread.restype = win.DWORD
    with ExitStack() as files:
        stdin = files.enter_context(open(os.devnull, "rb"))
        stdout = files.enter_context(TemporaryFile())
        stderr = files.enter_context(TemporaryFile())
        handles = []
        for file in (stdin, stdout, stderr):
            handle = _winapi.DuplicateHandle(
                _winapi.GetCurrentProcess(), msvcrt.get_osfhandle(file.fileno()), _winapi.GetCurrentProcess(),
                0, True, _winapi.DUPLICATE_SAME_ACCESS,
            )
            handles.append(handle)
            files.callback(_winapi.CloseHandle, handle)
        startup = subprocess.STARTUPINFO(
            dwFlags=subprocess.STARTF_USESTDHANDLES, hStdInput=handles[0], hStdOutput=handles[1],
            hStdError=handles[2], lpAttributeList={"handle_list": handles},
        )
        job = ShortLivedToolJob()
        try:
            process, thread, pid, _ = _winapi.CreateProcess(
                executable, command, None, None, True, windows_creation_flags(suspended=True), None, None, startup,
            )
            try:
                job.assign(process)
                if kernel.ResumeThread(thread) == 0xFFFFFFFF:
                    raise ctypes.WinError(ctypes.get_last_error())
            except BaseException:
                try:
                    _winapi.TerminateProcess(process, 1)
                    _winapi.WaitForSingleObject(process, 5000)
                finally:
                    _winapi.CloseHandle(process)
                raise
            finally:
                _winapi.CloseHandle(thread)
        except BaseException:
            job.close()
            raise
        return _SuspendedTool(process, pid, job, files.pop_all(), stdout, stderr)


async def async_path_exists(path: str) -> bool:
    return await asyncio.to_thread(os.path.exists, path)


async def async_remove_file(filepath: str) -> None:
    await asyncio.to_thread(os.remove, filepath)


async def async_move(src: str, dst: str) -> None:
    await asyncio.to_thread(shutil.move, src, dst)


async def async_copy(filepath: str, output: str) -> None:
    await asyncio.to_thread(shutil.copy, filepath, output)


async def async_getsize(path: str) -> int:
    return await asyncio.to_thread(os.path.getsize, path)


async def async_listdir(path: str) -> list[str]:
    return await asyncio.to_thread(os.listdir, path)


async def random_time(i: int = 3, extra: int = 3) -> float:
    return i + random.random() * extra


def get_time_interval(start_time: float | None) -> str:
    try:
        if start_time is None:
            return "0  Min"
        time_array = datetime.fromtimestamp(start_time)
        interval = datetime.now() - time_array
        minutes = max(0, int(interval.total_seconds())) // 60
        return f"{minutes:<3d}Min"
    except Exception:
        return "0  Min"
