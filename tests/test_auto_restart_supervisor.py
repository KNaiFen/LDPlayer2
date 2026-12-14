from __future__ import annotations

import json
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from ldplayer2_core.auto_restart import (
    DebouncedSourceChange,
    ProcessSupervisor,
    backend_restart_marker_path,
    is_watched_source,
    load_auto_restart_settings,
    peek_backend_restart_marker,
    scan_source_mtimes,
    write_backend_restart_marker,
)


class AutoRestartSupervisorTests(unittest.TestCase):
    def test_backend_settings_load_from_console_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                json.dumps({
                    "console": {
                        "backend_auto_restart_enabled": True,
                        "core_auto_restart_enabled": False,
                        "auto_restart_debounce_seconds": 7,
                    }
                }),
                encoding="utf-8",
            )

            settings = load_auto_restart_settings("backend", config_path)

        self.assertTrue(settings.enabled)
        self.assertEqual(settings.debounce_seconds, 7)

    def test_core_settings_load_from_core_agent_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "core_agent.json"
            config_path.write_text(
                json.dumps({
                    "auto_restart": {
                        "enabled": True,
                        "debounce_seconds": 6,
                    }
                }),
                encoding="utf-8",
            )

            settings = load_auto_restart_settings("core", config_path)

        self.assertTrue(settings.enabled)
        self.assertEqual(settings.debounce_seconds, 6)

    def test_non_boolean_restart_flags_fail_closed(self) -> None:
        cases = (
            ("backend", {"console": {"backend_auto_restart_enabled": "false"}}),
            ("core", {"auto_restart": {"enabled": "false"}}),
            ("core", {"core_auto_restart_enabled": "false"}),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            for index, (role, raw) in enumerate(cases):
                config_path = Path(temp_dir) / f"settings-{index}.json"
                config_path.write_text(json.dumps(raw), encoding="utf-8")

                with self.subTest(role=role, raw=raw):
                    settings = load_auto_restart_settings(role, config_path)

                self.assertFalse(settings.enabled)

    def test_source_watch_scope_excludes_config_data_dist_node_modules_and_git(self) -> None:
        root = Path("/project")

        self.assertTrue(is_watched_source(root / "backend" / "api.py", "backend", root))
        self.assertTrue(is_watched_source(root / "ldplayer2_core" / "task_center.py", "backend", root))
        self.assertTrue(is_watched_source(root / "run_core_agent.py", "core", root))
        self.assertFalse(is_watched_source(root / "config.json", "backend", root))
        self.assertFalse(is_watched_source(root / "core_agent.json", "core", root))
        self.assertFalse(is_watched_source(root / "data" / "logs" / "core.log", "backend", root))
        self.assertFalse(is_watched_source(root / "frontend" / "dist" / "assets" / "app.js", "backend", root))
        self.assertFalse(is_watched_source(root / "node_modules" / "pkg" / "index.py", "backend", root))
        self.assertFalse(is_watched_source(root / ".git" / "index", "core", root))

    def test_scan_source_mtimes_only_returns_watched_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "backend").mkdir()
            (root / "backend" / "api.py").write_text("x", encoding="utf-8")
            (root / "ldplayer2_core").mkdir()
            (root / "ldplayer2_core" / "task_center.py").write_text("x", encoding="utf-8")
            (root / "config.json").write_text("{}", encoding="utf-8")
            (root / "data").mkdir()
            (root / "data" / "generated.py").write_text("x", encoding="utf-8")

            snapshot = scan_source_mtimes(root, "backend")

        keys = set(snapshot)
        self.assertIn("backend/api.py", keys)
        self.assertIn("ldplayer2_core/task_center.py", keys)
        self.assertNotIn("config.json", keys)
        self.assertNotIn("data/generated.py", keys)

    def test_debounce_restarts_once_after_changes_are_stable(self) -> None:
        debounce = DebouncedSourceChange()
        first = {"backend/api.py": 1}
        second = {"backend/api.py": 2}

        self.assertFalse(debounce.should_restart(first, enabled=True, debounce_seconds=5, now=0))
        self.assertFalse(debounce.should_restart(second, enabled=True, debounce_seconds=5, now=1))
        self.assertFalse(debounce.should_restart(second, enabled=True, debounce_seconds=5, now=5))
        self.assertTrue(debounce.should_restart(second, enabled=True, debounce_seconds=5, now=6))
        self.assertFalse(debounce.should_restart(second, enabled=True, debounce_seconds=5, now=20))

    def test_debounce_restarts_stability_timer_after_returning_to_baseline(self) -> None:
        debounce = DebouncedSourceChange()
        baseline = {"backend/api.py": 1}
        changed = {"backend/api.py": 2}

        for at, snapshot in ((0, baseline), (1, changed), (2, baseline), (8, changed), (12, changed)):
            with self.subTest(at=at):
                self.assertFalse(debounce.should_restart(snapshot, enabled=True, debounce_seconds=5, now=at))
        self.assertTrue(debounce.should_restart(changed, enabled=True, debounce_seconds=5, now=13))

    def test_backend_restart_marker_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            marker = write_backend_restart_marker(root, reason="source_change")

            self.assertEqual(marker, backend_restart_marker_path(root))
            payload = peek_backend_restart_marker(root, max_age_seconds=300)

        self.assertIsNotNone(payload)
        self.assertEqual(payload["reason"], "source_change")

    def test_windows_restart_requests_ctrl_break_before_force_termination(self) -> None:
        for graceful in (True, False):
            with self.subTest(graceful=graceful), tempfile.TemporaryDirectory() as temp_dir:
                process = Mock()
                process.poll.return_value = None
                if not graceful:
                    process.wait.side_effect = [subprocess.TimeoutExpired("child", 15), 1]
                popen = Mock(return_value=process)
                root = Path(temp_dir)
                supervisor = ProcessSupervisor(role="backend", command=["python"], root=root, popen_factory=popen)
                with (
                    patch("ldplayer2_core.auto_restart.sys.platform", "win32"),
                    patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
                    patch.object(signal, "CTRL_BREAK_EVENT", 1, create=True),
                ):
                    supervisor._start_child()
                    supervisor._terminate_child(mark_backend_restart=True)

                popen.assert_called_once_with(["python"], cwd=str(root), creationflags=512)
                expected = [call.poll(), call.send_signal(1), call.wait(timeout=15)]
                if not graceful:
                    expected.extend((call.terminate(), call.wait(timeout=5)))
                self.assertEqual(process.mock_calls, expected)
                self.assertEqual(peek_backend_restart_marker(root)["reason"], "source_change")

    def test_posix_requests_sigterm_then_kills_after_timeout(self) -> None:
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("child", 15), -9]
        supervisor = ProcessSupervisor(role="core", command=["python"], popen_factory=Mock(return_value=process))
        with patch("ldplayer2_core.auto_restart.sys.platform", "linux"):
            supervisor._start_child()
            supervisor._terminate_child(mark_backend_restart=False)

        self.assertEqual(process.mock_calls, [call.poll(), call.terminate(), call.wait(timeout=15), call.kill(), call.wait(timeout=5)])

    @unittest.skipUnless(sys.platform == "win32", "Windows Ctrl-Break requires a Windows host")
    def test_windows_ctrl_break_reaches_child_shutdown_handler_or_forces_unresponsive_child(self) -> None:
        child = (
            "import pathlib, signal, sys, time\n"
            "def shutdown(signum, frame):\n"
            "    pathlib.Path(sys.argv[1]).write_text('shutdown', encoding='utf-8')\n"
            "    if sys.argv[2] == 'graceful':\n"
            "        raise SystemExit(0)\n"
            "signal.signal(signal.SIGBREAK, shutdown)\n"
            "print('ready', flush=True)\n"
            "deadline = time.monotonic() + 30\n"
            "while time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
        )

        def popen(command, **kwargs):
            return subprocess.Popen(command, stdout=subprocess.PIPE, text=True, **kwargs)

        for behavior in ("graceful", "ignore"):
            with self.subTest(behavior=behavior), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                marker = root / "shutdown"
                supervisor = ProcessSupervisor(
                    role="backend", command=[sys.executable, "-c", child, str(marker), behavior],
                    root=root, popen_factory=popen,
                )
                supervisor._start_child()
                process = supervisor.process
                assert process is not None and process.stdout is not None
                try:
                    self.assertEqual(process.stdout.readline().strip(), "ready")
                    wait = process.wait

                    def short_wait(timeout):
                        return wait(timeout=2 if timeout == 15 else timeout)

                    with (
                        patch.object(process, "wait", side_effect=short_wait),
                        patch.object(process, "terminate", wraps=process.terminate) as terminate,
                    ):
                        supervisor._terminate_child(mark_backend_restart=True)
                        if behavior == "graceful":
                            terminate.assert_not_called()
                            self.assertEqual(process.returncode, 0)
                        else:
                            terminate.assert_called_once()
                            self.assertEqual(process.returncode, 1)
                    self.assertEqual(marker.read_text(encoding="utf-8"), "shutdown")
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                    process.stdout.close()


if __name__ == "__main__":
    unittest.main()
