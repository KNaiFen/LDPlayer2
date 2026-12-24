from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from ldplayer2_core.auto_restart import CHILD_RETRY_DELAYS, ProcessSupervisor
from ldplayer2_core.supervisor_job import (
    SUPERVISOR_JOB_ENV,
    ShortLivedToolJob,
    SupervisorJob,
    _is_in_job,
    probe_job_breakaway,
)
from ldplayer2_core.utils import CommandExecutionError, async_run_exec


class ProcessRecoveryTests(unittest.TestCase):
    def test_failed_core_recovers_without_proxy_or_source_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            now = 0.0
            first, second = Mock(), Mock()
            first.poll.return_value = 1
            second.poll.return_value = 0
            starts = []

            def spawn(_command):
                starts.append(now)
                return first if len(starts) == 1 else second

            def sleep(delay):
                nonlocal now
                now += delay

            supervisor = ProcessSupervisor(role="core", command=["python"], root=Path(temp), enable_proxy_gateway=False,
                                           lock_core_instance=False, poll_interval_seconds=0.25)
            with (patch.object(supervisor, "_install_signal_handlers"), patch.object(supervisor, "_spawn", side_effect=spawn),
                  patch("ldplayer2_core.auto_restart.time.monotonic", side_effect=lambda: now),
                  patch("ldplayer2_core.auto_restart.time.sleep", side_effect=sleep)):
                self.assertEqual(supervisor.run(), 0)
            self.assertEqual(starts[0], 0)
            self.assertGreaterEqual(starts[1], CHILD_RETRY_DELAYS[0])
            self.assertEqual(len(starts), 2)
            second.send_signal.assert_not_called()

    @unittest.skipUnless(sys.platform != "win32", "non-Windows compatibility result")
    def test_probe_not_required_on_non_windows(self) -> None:
        self.assertEqual(probe_job_breakaway(), "not_required")

    def test_named_supervisor_job_name_is_injected_into_child_environment(self) -> None:
        process = Mock()
        process._handle = 4
        supervisor = ProcessSupervisor(role="core", command=["python"], root=Path.cwd(),
                                       enable_proxy_gateway=False, lock_core_instance=False,
                                       popen_factory=Mock(return_value=process))
        supervisor._job = Mock(name="job")
        supervisor._job.name = r"Local\LDPlayer2Supervisor_test"
        supervisor._spawn(["python", "run_core_agent.py"])
        env = supervisor.popen_factory.call_args.kwargs["env"]
        self.assertEqual(env[SUPERVISOR_JOB_ENV], supervisor._job.name)
        self.assertEqual(env["PATH"], os.environ["PATH"])


class WindowsJobTests(unittest.IsolatedAsyncioTestCase):
    def _probe_in_named_job(self, *, job_name: str | None = None, inner_job: bool = False,
                            unrelated_job: bool = False) -> str:
        import secrets

        actual_name = f"Local\\LDPlayer2Probe_{os.getpid()}_{secrets.token_hex(8)}"
        supervisor_job = SupervisorJob(name=actual_name)
        inner = ShortLivedToolJob() if inner_job else None
        unrelated = SupervisorJob(name=f"Local\\LDPlayer2Other_{os.getpid()}_{secrets.token_hex(8)}") if unrelated_job else None
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            gate = root / "go"
            script = (
                "import pathlib, sys, time\n"
                "from ldplayer2_core.supervisor_job import probe_job_breakaway\n"
                "gate = pathlib.Path(sys.argv[1])\n"
                "while not gate.exists(): time.sleep(0.01)\n"
                "print(probe_job_breakaway(), flush=True)\n"
            )
            env = {**os.environ, SUPERVISOR_JOB_ENV: job_name or (unrelated.name if unrelated else actual_name)}
            child = subprocess.Popen([sys.executable, "-c", script, str(gate)], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=env)
            try:
                supervisor_job.assign(int(child._handle))
                if inner is not None:
                    inner.assign(int(child._handle))
                gate.touch()
                output, error = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 0, error)
                return output.strip()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(5)
                if inner is not None:
                    inner.close()
                supervisor_job.close()
                if unrelated is not None:
                    unrelated.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    async def test_short_tool_assign_failure_never_runs_child(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "started"
            with patch.object(ShortLivedToolJob, "assign", side_effect=OSError("synthetic job assignment refusal")) as assign:
                with self.assertRaisesRegex(CommandExecutionError, "failed to start"):
                    await async_run_exec([sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                                          marker], enforce_kill_on_close_job=True)
            self.assertTrue(assign.called)
            self.assertFalse(marker.exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    async def test_closing_short_tool_job_reaps_descendant_even_after_tool_exits(self) -> None:
        import _winapi

        self.assertEqual(ShortLivedToolJob.flags, 0x2000)
        command = (
            "import subprocess, sys; "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']); "
            "print(child.pid, flush=True)"
        )
        pids = []
        real_close = ShortLivedToolJob.close

        def close(job):
            # The child already printed its pid. Enumerate Job members before closing so the
            # test can wait on actual process handles even when Windows recycles a pid.
            import ctypes
            from ctypes import wintypes as win
            kernel = job.kernel
            kernel.QueryInformationJobObject.argtypes = [win.HANDLE, ctypes.c_int, win.LPVOID, win.DWORD, win.LPVOID]
            kernel.QueryInformationJobObject.restype = win.BOOL

            class Members(ctypes.Structure):
                _fields_ = [("assigned", win.DWORD), ("listed", win.DWORD), ("pids", ctypes.c_size_t * 32)]

            members = Members()
            try:
                self.assertTrue(kernel.QueryInformationJobObject(job.handle, 3, ctypes.byref(members), ctypes.sizeof(members), None))
                for pid in members.pids[:members.listed]:
                    pids.append((pid, _winapi.OpenProcess(0x00100000, False, pid)))
            finally:
                real_close(job)

        try:
            with patch.object(ShortLivedToolJob, "close", close):
                output = await async_run_exec([sys.executable, "-c", command], enforce_kill_on_close_job=True)
            child = int(output)
            handle = dict(pids)[child]
            self.assertEqual(_winapi.WaitForSingleObject(handle, 5000), _winapi.WAIT_OBJECT_0)
        finally:
            for _, handle in pids:
                _winapi.CloseHandle(handle)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    async def test_named_supervisor_probe_verifies_breakaway_inside_outer_desktop_job(self) -> None:
        import _winapi
        import asyncio

        self.assertEqual(SupervisorJob.flags, 0x2800)
        parent_script = (
            "import asyncio, pathlib, sys, time\n"
            "from ldplayer2_core.supervisor_job import probe_job_breakaway\n"
            "from ldplayer2_core.utils import async_run_exec\n"
            "root = pathlib.Path(sys.argv[1])\n"
            "while not (root / 'go').exists(): time.sleep(0.02)\n"
            "(root / 'probe').write_text(probe_job_breakaway())\n"
            "try:\n"
            "    asyncio.run(async_run_exec([sys.executable, '-c', sys.argv[2], str(root)], "
            "breakaway_from_job=True, detach_stdio=True))\n"
            "except Exception as error:\n"
            "    (root / 'failure').write_text(repr(error.__cause__ or error))\n"
            "    raise\n"
            "(root / 'ready').touch()\n"
            "time.sleep(20)\n"
        )
        launcher = (
            "import pathlib, subprocess, sys\n"
            "root = pathlib.Path(sys.argv[1])\n"
            "worker = \"import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(20)\"\n"
            "subprocess.Popen([sys.executable, '-c', worker, str(root / 'pid')])\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job = SupervisorJob(name=f"Local\\LDPlayer2Supervisor_{os.getpid()}_survival")
            handle = None
            options = {"PYTHONPATH": str(Path(sys.executable).parent.parent / "Lib" / "site-packages")} if sys.prefix != sys.base_prefix else {}
            options[SUPERVISOR_JOB_ENV] = job.name
            parent = subprocess.Popen([sys._base_executable, "-c", parent_script, temp, launcher], stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, env={**os.environ, **options})
            try:
                job.assign(int(parent._handle))
                (root / "go").touch()
                async with asyncio.timeout(8):
                    while not (root / "ready").exists() or not (root / "pid").exists() or not (pid := (root / "pid").read_text().strip()):
                        failure = root / "failure"
                        self.assertIsNone(parent.poll(), failure.read_text() if failure.exists() else "parent exited")
                        await asyncio.sleep(0.01)
                # The runner may have an outer Job that keeps the child after our Job is closed.
                handle = _winapi.OpenProcess(0x00100401, False, int(pid))  # SYNCHRONIZE | QUERY_INFORMATION | TERMINATE
                self.assertEqual((root / "probe").read_text(), "verified")
                self.assertIsNone(parent.poll())
                job.close()
                await asyncio.to_thread(parent.wait, 5)  # The parent sleeps 20s unless the Job terminates it.
                self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
            finally:
                job.close()
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(5)
                if handle is not None:
                    if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT:
                        _winapi.TerminateProcess(handle, 1)
                        _winapi.WaitForSingleObject(handle, 5000)
                    _winapi.CloseHandle(handle)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    async def test_named_probe_rejects_inner_nonbreakaway_and_forged_jobs(self) -> None:
        self.assertEqual(self._probe_in_named_job(inner_job=True), "blocked")
        self.assertEqual(self._probe_in_named_job(job_name=r"Local\LDPlayer2Missing_probe"), "blocked")
        self.assertEqual(self._probe_in_named_job(unrelated_job=True), "blocked")

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object")
    async def test_probe_checks_membership_and_reclaims_original_native_handles(self) -> None:
        import _winapi

        self.assertIn(probe_job_breakaway(), ("verified", "blocked", "not_required"))
        with patch("ldplayer2_core.supervisor_job._is_in_job", return_value=False), patch.object(_winapi, "CreateProcess") as spawn:
            self.assertEqual(probe_job_breakaway(), "not_required")
            spawn.assert_not_called()

        create = _winapi.CreateProcess
        close = _winapi.CloseHandle
        for child_in_job in (False, True):
            with self.subTest(child_in_job=child_in_job):
                captured = []

                def create_probe(*args):
                    # Force the ordinary create flag in this handle-lifetime test so host Job
                    # policy cannot prevent creation; the survival test covers actual Breakaway.
                    args = list(args)
                    self.assertEqual(args[5] & 0x01000004, 0x01000004)
                    args[5] &= ~0x01000000
                    process, thread, pid, tid = create(*args)
                    captured.append((process, thread, _winapi.DuplicateHandle(
                        _winapi.GetCurrentProcess(), process, _winapi.GetCurrentProcess(), 0, False, _winapi.DUPLICATE_SAME_ACCESS,
                    )))
                    return process, thread, pid, tid

                with (patch("ldplayer2_core.supervisor_job._is_in_job", side_effect=(True, child_in_job)),
                      patch.object(_winapi, "CreateProcess", side_effect=create_probe),
                      patch.object(_winapi, "CloseHandle", wraps=close) as closed):
                    self.assertEqual(probe_job_breakaway(), "blocked" if child_in_job else "verified")
                process, thread, duplicate = captured[0]
                try:
                    self.assertEqual(_winapi.WaitForSingleObject(duplicate, 0), _winapi.WAIT_OBJECT_0)
                    self.assertEqual({call.args[0] for call in closed.call_args_list}, {process, thread})
                finally:
                    close(duplicate)
