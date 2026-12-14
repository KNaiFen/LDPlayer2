from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from tests import BACKEND_TEST_ISOLATION
from tests.backend_isolation import FakeCommands, FakeNotificationAdapter


class BackendIsolationTests(unittest.TestCase):
    def test_backend_isolation_rejects_filesystem_root(self) -> None:
        env = os.environ.copy()
        env["LDP_TEST_ROOT"] = "/"
        result = subprocess.run(
            [sys.executable, "-c", "import tests"],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LDP_TEST_ROOT must not be a filesystem root", result.stderr)

    def test_backend_import_uses_only_isolated_runtime_paths_and_fakes(self) -> None:
        root = BACKEND_TEST_ISOLATION.root
        paths = (
            Path(api.config.console.metrics_db),
            api.task_center.runtime_store.db_path,
            api.operational_events.db_path,
            api.core_registry.preview_dir,
            api.core_registry.preview_history_store.db_path,
            api.notification_service.state_store.db_path,
            api.config_backups.directory,
        )

        self.assertTrue(all(path.resolve().is_relative_to(root) for path in paths), paths)
        self.assertIsInstance(api.task_center.commands, FakeCommands)
        self.assertFalse(hasattr(api, "local_commands"))
        self.assertFalse(api._backend_startup_automation_enabled)
        adapter = api.notification_service.adapter_factory("email", api.config.notifications.email)
        self.assertIsInstance(adapter, FakeNotificationAdapter)

    def test_lifespan_does_not_resume_or_execute_commands(self) -> None:
        task_commands = api.task_center.commands
        task_commands.calls.clear()

        with patch.object(api, "_maybe_resume_after_backend_auto_restart", new=AsyncMock()) as auto_resume:
            with TestClient(api.app, raise_server_exceptions=False) as client:
                response = client.get("/health")

        self.assertEqual(response.status_code, 200, response.text)
        auto_resume.assert_not_awaited()
        self.assertEqual(task_commands.calls, [])


if __name__ == "__main__":
    unittest.main()
