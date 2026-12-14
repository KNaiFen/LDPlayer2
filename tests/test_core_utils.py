from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ldplayer2_core import utils


class CoreUtilsTests(unittest.TestCase):
    def test_run_duration_counts_full_days_and_clamps_future_starts(self) -> None:
        now = datetime(2026, 1, 10, 12)
        with patch.object(utils, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self.assertEqual(utils.get_time_interval((now - timedelta(hours=25)).timestamp()), "1500Min")
            self.assertEqual(utils.get_time_interval((now + timedelta(minutes=1)).timestamp()), "0  Min")


class CoreAsyncFileUtilsTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_file_helpers_operate_without_aiopath(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sample = root / "sample.bin"
            sample.write_bytes(b"12345")

            self.assertTrue(await utils.async_path_exists(str(sample)))
            self.assertFalse(await utils.async_path_exists(str(root / "missing.bin")))
            self.assertEqual(await utils.async_getsize(str(sample)), 5)
            self.assertEqual(await utils.async_listdir(str(root)), ["sample.bin"])


class CoreLoggerImportTests(unittest.TestCase):
    def test_core_imports_do_not_create_project_log(self) -> None:
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            shutil.copytree(source / "ldplayer2_core", root / "ldplayer2_core", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(source / "run_core_agent.py", root)

            check_no_log = 'assert not Path("Log.log").exists()'
            for imports in (("ldplayer2_core.logger", "ldplayer2_core"), ("run_core_agent",)):
                with self.subTest(imports=imports):
                    script = "; ".join(("from pathlib import Path", *(
                        f"import {module}; {check_no_log}" for module in imports
                    )))
                    result = subprocess.run(
                        [sys.executable, "-E", "-c", script],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse((root / "Log.log").exists())



class CoreCommandLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_run_cmd_logs_command_and_output_on_failure(self) -> None:
        messages: list[str] = []

        class FakeLog:
            def error(self, message: str) -> None:
                messages.append(message)

        command = (
            f'"{sys.executable}" -c '
            '"import sys; sys.stderr.write(\'ldplayer failure detail\'); raise SystemExit(7)"'
        )
        with patch.object(utils, "log", FakeLog()):
            with self.assertRaisesRegex(RuntimeError, "exit code 7"):
                await utils.async_run_cmd(command, timeout=3)

        combined = "\n".join(messages)
        self.assertIn("return_code=7", combined)
        self.assertIn("hex_return_code=0x7", combined)
        self.assertIn("stderr='ldplayer failure detail'", combined)
        self.assertIn(f"command={command!r}", combined)
