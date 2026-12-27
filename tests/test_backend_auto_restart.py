from __future__ import annotations

import asyncio
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from backend import api
from ldplayer2_core.auto_restart import write_backend_restart_marker
from ldplayer2_core.task_center import MaintenanceConflict, TaskCenter
from tests.helpers import FakeCommands, make_config


class BackendAutoRestartTests(unittest.TestCase):
    @staticmethod
    async def _run_startup_case(
        *,
        auto_run_enabled: bool,
        restored_status: str | None,
        resume_available: bool,
        marker: bool,
        existing_worker: bool = False,
        repeat: bool = False,
    ) -> tuple[int, int, int, bool, tuple[str, ...]]:
        class FakeWorker:
            def done(self) -> bool:
                return False

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            if marker:
                write_backend_restart_marker(root, reason="source_change")

            fake_task_center = type("FakeTaskCenter", (), {})()
            fake_task_center._backend_startup_automation_consumed = False
            fake_task_center.restored_snapshot_status = restored_status
            fake_task_center.resume_available = resume_available
            fake_task_center.worker_task = FakeWorker() if existing_worker else None

            def mark_worker_started() -> None:
                fake_task_center.worker_task = FakeWorker()

            fake_task_center.resume = AsyncMock(side_effect=mark_worker_started)
            fake_task_center.start = AsyncMock(side_effect=mark_worker_started)
            events = Mock()
            next_config = replace(
                api.config,
                console=replace(
                    api.config.console,
                    task_center_auto_run_on_backend_startup=auto_run_enabled,
                ),
            )
            with (
                patch.object(api, "PROJECT_ROOT", root),
                patch.object(api, "config", next_config),
                patch.object(api, "task_center", fake_task_center),
                patch.object(api, "_record_event", events),
                patch.object(api, "_wake_preview_worker"),
                patch.object(api, "_invalidate_read_snapshot_cache"),
            ):
                await api._maybe_resume_after_backend_auto_restart()
                if repeat:
                    await api._maybe_resume_after_backend_auto_restart()
            marker_exists = (root / "data" / "backend_auto_restart.marker.json").exists()
            return (
                fake_task_center.resume.await_count,
                fake_task_center.start.await_count,
                events.call_count,
                marker_exists,
                tuple(call.kwargs["action"] for call in events.call_args_list),
            )

    def test_disabled_setting_preserves_marker_only_running_resume_behavior(self) -> None:
        running = asyncio.run(self._run_startup_case(
            auto_run_enabled=False,
            restored_status="running",
            resume_available=True,
            marker=True,
        ))
        paused = asyncio.run(self._run_startup_case(
            auto_run_enabled=False,
            restored_status="paused",
            resume_available=True,
            marker=True,
        ))
        no_marker = asyncio.run(self._run_startup_case(
            auto_run_enabled=False,
            restored_status="running",
            resume_available=True,
            marker=False,
        ))

        self.assertEqual(running, (1, 0, 1, False, ("auto_resume_after_backend_restart",)))
        self.assertEqual(paused, (0, 0, 0, False, ()))
        self.assertEqual(no_marker, (0, 0, 0, False, ()))

    def test_enabled_setting_resumes_running_keeps_paused_and_starts_without_snapshot(self) -> None:
        running = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status="running",
            resume_available=True,
            marker=False,
        ))
        paused = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status="paused",
            resume_available=True,
            marker=True,
            repeat=True,
        ))
        no_snapshot = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status=None,
            resume_available=False,
            marker=False,
        ))

        self.assertEqual(running, (1, 0, 1, False, ("auto_resume_on_backend_startup",)))
        self.assertEqual(paused, (0, 0, 1, False, ("auto_run_preserved_paused_on_backend_startup",)))
        self.assertEqual(no_snapshot, (0, 1, 1, False, ("auto_start_on_backend_startup",)))

    def test_startup_marker_is_consumed_once_and_existing_worker_is_idempotent(self) -> None:
        repeated = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status=None,
            resume_available=False,
            marker=True,
            repeat=True,
        ))
        already_running = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status=None,
            resume_available=False,
            marker=True,
            existing_worker=True,
            repeat=True,
        ))

        self.assertEqual(repeated, (0, 1, 1, False, ("auto_start_on_backend_startup",)))
        self.assertEqual(already_running, (0, 0, 0, False, ()))

    def test_running_snapshot_without_resume_flag_starts_when_enabled(self) -> None:
        result = asyncio.run(self._run_startup_case(
            auto_run_enabled=True,
            restored_status="running",
            resume_available=False,
            marker=True,
        ))

        self.assertEqual(result, (0, 1, 1, False, ("auto_start_on_backend_startup",)))

    def test_legacy_helper_contract_consumes_marker(self) -> None:
        async def run_case() -> bool:
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                write_backend_restart_marker(root, reason="source_change")

                fake_task_center = type("FakeTaskCenter", (), {})()
                fake_task_center._backend_startup_automation_consumed = False
                fake_task_center.restored_snapshot_status = "paused"
                fake_task_center.resume_available = True
                fake_task_center.worker_task = None
                fake_task_center.resume = AsyncMock()
                fake_task_center.start = AsyncMock()

                with (
                    patch.object(api, "PROJECT_ROOT", root),
                    patch.object(api, "task_center", fake_task_center),
                    patch.object(api, "_record_event"),
                    patch.object(api, "_wake_preview_worker"),
                ):
                    await api._maybe_resume_after_backend_auto_restart()
                return (root / "data" / "backend_auto_restart.marker.json").exists()

        self.assertFalse(asyncio.run(run_case()))

    def test_shutdown_marker_uses_preserve_path_instead_of_stop(self) -> None:
        async def run_case() -> tuple[int, int]:
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                write_backend_restart_marker(root, reason="source_change")
                fake_task_center = type("FakeTaskCenter", (), {})()
                fake_task_center.prepare_for_backend_restart = AsyncMock()
                fake_task_center.stop = AsyncMock()

                with patch.object(api, "PROJECT_ROOT", root), patch.object(api, "task_center", fake_task_center):
                    await api._prepare_task_center_for_backend_shutdown()
                return fake_task_center.prepare_for_backend_restart.await_count, fake_task_center.stop.await_count

        preserve_count, stop_count = asyncio.run(run_case())

        self.assertEqual(preserve_count, 1)
        self.assertEqual(stop_count, 0)

    def test_maintenance_conflict_skips_startup_automation_without_crashing(self) -> None:
        cases = (
            ("marker_resume", False, "running", True, True, "resume", "auto_resume_after_backend_restart"),
            ("auto_run_resume", True, "running", True, False, "resume", "auto_resume_on_backend_startup"),
            ("auto_run_start", True, None, False, False, "start", "auto_start_on_backend_startup"),
        )
        for name, auto_run, restored_status, resume_available, marker, method, expected_intent in cases:
            with self.subTest(case=name):
                async def run_case() -> tuple[int, int, bool, bool, list[dict], int]:
                    with tempfile.TemporaryDirectory() as temp_dir:
                        root = Path(temp_dir)
                        if marker:
                            write_backend_restart_marker(root, reason="source_change")
                        fake_task_center = type("FakeTaskCenter", (), {})()
                        fake_task_center._backend_startup_automation_consumed = False
                        fake_task_center.restored_snapshot_status = restored_status
                        fake_task_center.resume_available = resume_available
                        fake_task_center.worker_task = None
                        fake_task_center.resume = AsyncMock(
                            side_effect=MaintenanceConflict("maintenance is active") if method == "resume" else None,
                        )
                        fake_task_center.start = AsyncMock(
                            side_effect=MaintenanceConflict("maintenance is active") if method == "start" else None,
                        )
                        events: list[dict] = []
                        invalidate = Mock()
                        next_config = replace(
                            api.config,
                            console=replace(
                                api.config.console,
                                task_center_auto_run_on_backend_startup=auto_run,
                            ),
                        )
                        with (
                            patch.object(api, "PROJECT_ROOT", root),
                            patch.object(api, "config", next_config),
                            patch.object(api, "task_center", fake_task_center),
                            patch.object(api, "_record_event", side_effect=lambda **kw: events.append(kw)),
                            patch.object(api, "_wake_preview_worker") as wake,
                            patch.object(api, "_invalidate_read_snapshot_cache", invalidate),
                        ):
                            await api._maybe_resume_after_backend_auto_restart()
                            await api._maybe_resume_after_backend_auto_restart()
                            wake.assert_not_called()
                        return (
                            fake_task_center.resume.await_count,
                            fake_task_center.start.await_count,
                            fake_task_center._backend_startup_automation_consumed,
                            (root / "data" / "backend_auto_restart.marker.json").exists(),
                            events,
                            invalidate.call_count,
                        )

                resume_n, start_n, consumed, marker_exists, events, invalidates = asyncio.run(run_case())
                self.assertEqual(resume_n, 1 if method == "resume" else 0)
                self.assertEqual(start_n, 1 if method == "start" else 0)
                self.assertTrue(consumed)
                self.assertFalse(marker_exists)
                self.assertEqual(invalidates, 1)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["action"], "auto_run_skipped_due_to_maintenance")
                self.assertEqual(events[0]["severity"], "warning")
                self.assertEqual(events[0]["payload"]["intended_action"], expected_intent)
                self.assertIn("maintenance is active", events[0]["payload"]["error"])

    def test_real_task_center_active_maintenance_does_not_abort_startup_auto_resume(self) -> None:
        async def run_case() -> tuple[str, bool, list[dict]]:
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                cfg = make_config(str(root / "metrics.sqlite"))
                center = TaskCenter(commands=FakeCommands(cfg), config=cfg)
                try:
                    center.lifecycle_state = "paused"
                    center.restored_snapshot_status = "running"
                    center.resume_available = True
                    center.admission.set_intercept("default:1")
                    write_backend_restart_marker(root, reason="source_change")
                    events: list[dict] = []
                    next_config = replace(
                        api.config,
                        console=replace(
                            api.config.console,
                            task_center_auto_run_on_backend_startup=False,
                        ),
                    )
                    with (
                        patch.object(api, "PROJECT_ROOT", root),
                        patch.object(api, "config", next_config),
                        patch.object(api, "task_center", center),
                        patch.object(api, "_record_event", side_effect=lambda **kw: events.append(kw)),
                        patch.object(api, "_wake_preview_worker"),
                        patch.object(api, "_invalidate_read_snapshot_cache"),
                    ):
                        await api._maybe_resume_after_backend_auto_restart()
                    return center.lifecycle_state, center._backend_startup_automation_consumed, events
                finally:
                    await center._settle_runtime_workers()

        state, consumed, events = asyncio.run(run_case())
        self.assertEqual(state, "paused")
        self.assertTrue(consumed)
        self.assertEqual([e["action"] for e in events], ["auto_run_skipped_due_to_maintenance"])


if __name__ == "__main__":
    unittest.main()
