from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MACOS_SCRIPT = ROOT / "scripts" / "start_all_macos.sh"
WINDOWS_SCRIPT = ROOT / "scripts" / "start_all_windows.ps1"
SUPERVISOR_SCRIPT = ROOT / "scripts" / "supervise_process.py"


class StartupScriptsTest(unittest.TestCase):
    def test_macos_default_dry_run_starts_backend_frontend_and_skips_core(self) -> None:
        result = self._run_macos_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(
            result.stdout,
            r"python(?:3)?(?:\.exe)? -m uvicorn backend\.api:app --host 127\.0\.0\.1 --port 8000 --workers 1",
        )
        self.assertIn("--no-access-log", result.stdout)
        self.assertIn("scripts/supervise_process.py --role backend", result.stdout)
        self.assertIn("npm --prefix frontend run dev", result.stdout)
        self.assertIn("Core agent: skipped", result.stdout)
        self.assertNotIn("run_core_agent.py --config", result.stdout)

    def test_macos_with_core_dry_run_includes_core_test_mode_and_log_dir(self) -> None:
        result = self._run_macos_script("--with-core", "--core-test-mode", "--core-log-dir", "data/logs")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("scripts/supervise_process.py --role core", result.stdout)
        self.assertIn("run_core_agent.py --config core_agent.json --test-mode --log-dir data/logs", result.stdout)

    def test_macos_propagates_backend_bind_host_to_security_guard(self) -> None:
        result = self._run_macos_script("--backend-host", "0.0.0.0")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("env LDP_BACKEND_BIND_HOST=0.0.0.0 ", result.stdout)

    def test_supervisor_script_can_import_project_package_when_run_by_path(self) -> None:
        result = subprocess.run(
            [os.sys.executable, str(SUPERVISOR_SCRIPT), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LDPlayer2 source-change restart supervisor", result.stdout)

    def test_windows_dry_run_honors_backend_host_and_core_options(self) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            self.skipTest("pwsh is not installed")

        script = "'" + str(WINDOWS_SCRIPT).replace("'", "''") + "'"
        commands = (
            (
                f"& {script} -DryRun -SkipCore",
                "127.0.0.1",
            ),
            (
                f"& {script} -DryRun -CoreTestMode -CoreLogDir 'data/logs' -BackendHost 0.0.0.0",
                "0.0.0.0",
            ),
        )
        for command, backend_host in commands:
            with self.subTest(backend_host=backend_host):
                check_bind_host = (
                    f"if ($env:LDP_BACKEND_BIND_HOST -ne '{backend_host}') "
                    "{ throw 'Dry run did not propagate the backend bind host' }"
                )
                result = subprocess.run(
                    [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                     f"$ErrorActionPreference = 'Stop'; {command}; {check_bind_host}"],
                    cwd=ROOT,
                    env=self._dry_run_env(),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertRegex(result.stdout, r"python(?:3)?(?:\.exe)? -m uvicorn backend\.api:app")
                self.assertIn(f"--host {backend_host} --port 8000 --workers 1 --no-access-log", result.stdout)
                self.assertIn("scripts/supervise_process.py --role backend", result.stdout)
                self.assertRegex(result.stdout, r"npm(?:\.cmd)? --prefix frontend run dev")
                if backend_host == "127.0.0.1":
                    self.assertIn("Core agent: skipped (-SkipCore).", result.stdout)
                    self.assertNotIn("run_core_agent.py --config", result.stdout)
                else:
                    self.assertIn("scripts/supervise_process.py --role core", result.stdout)
                    self.assertIn(
                        "run_core_agent.py --config core_agent.json --test-mode --log-dir data/logs",
                        result.stdout,
                    )

    @staticmethod
    def _dry_run_env() -> dict[str, str]:
        env = os.environ.copy()
        for name in (
            "LDP_START_CORE", "LDP_SKIP_CORE", "LDP_BACKEND_HOST", "LDP_BACKEND_PORT",
            "LDP_BACKEND_BIND_HOST", "LDP_FRONTEND_HOST", "LDP_FRONTEND_PORT",
            "LDP_CORE_CONFIG", "LDP_CORE_TEST_MODE", "LDP_CORE_LOG_DIR", "LDP_DRY_RUN",
            "PYTHON_BIN", "NPM_BIN",
        ):
            env.pop(name, None)
        return env

    def _find_bash(self) -> str | None:
        if os.name == "nt":
            for candidate in (
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "bash.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
        return shutil.which("bash")

    def _run_macos_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        bash = self._find_bash()
        if bash is None:
            self.skipTest("bash is not installed in this environment")
        env = self._dry_run_env()
        env["LDP_DRY_RUN"] = "1"
        return subprocess.run(
            [bash, str(MACOS_SCRIPT), *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )


if __name__ == "__main__":
    unittest.main()
