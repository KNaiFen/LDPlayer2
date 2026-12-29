from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import struct
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from ldplayer2_core.guest_memory import GUEST_MEMORY_SAMPLE_CMD
from ldplayer2_core.live_capture import AdbRawCaptureError, AdbRawScreencapCapturer
from ldplayer2_core.remote_commands import RemoteCommandAPI
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.supervision import SubsystemSupervisor
from ldplayer2_core.task_center import TaskCenter
from run_core_agent import CoreAgent, _CaptureCommandQueue, async_run_exec
from tests.helpers import FakeCommands, frozen_datetime, make_config
from tests.test_core_agent_logging import BlockingWebSocket, FakeConnectContext, FakeWebSocket
from tests.test_core_agent_test_mode import test_config


class TaskCenterInspectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = make_config(str(folder / "metrics.sqlite"))
        self.commands = FakeCommands(config)
        self.commands.paths = config.paths
        self.commands.registry = SimpleNamespace(connections={"default": object(), "other": object()})
        nodes = tuple(replace(config.nodes[0], core_id=core_id, node_id=i, id=offset + i)
                      for core_id, offset in (("default", 0), ("other", 100)) for i in range(1, 15))
        self.center = TaskCenter(commands=self.commands, config=replace(config, nodes=nodes))
        self.center._save_runtime_snapshot = Mock()
        self.center.metrics.record_screenshot = Mock()
        self.center.metrics.record_detection_event = Mock()
        self.now = datetime(2026, 5, 21, 12, 0, 56)
        self.windows = self.center.get_active_windows(self.now)
        self.center.get_active_windows = Mock(return_value=self.windows)
        self.node = self.center.nodes["default:1"]
        self.node.status = True
        self.node.run_require_success = True
        self.node.last_screen_time = self.now - timedelta(seconds=59)
        self.center.admission.regular_slots = Mock(return_value=1)

    async def asyncTearDown(self):
        await asyncio.gather(*(actor.stop() for actor in self.center.actors.values()))
        flush_sqlite_background_writes()

    async def test_invalid_inspection_is_inert_until_valid_rebaseline(self):
        node, center = self.node, self.center
        node.screenshot_before = node.screenshot_now = "valid"
        node.screenshot_warn = 1
        node.need_click = (4, 2)
        node.last_valid_inspection_at = node.last_screen_time = datetime.now()
        center._emit_node_operational_event = Mock()
        center._publish_detection_preview = AsyncMock()
        invalid = {"frame_valid": False, "moved_to_host": True, "actions": [{"type": "reboot"}],
                   "inspection": {"status": "matched", "matches": [{"type": "warn"}],
                                  "details": {"reason_code": "invalid_frame", "now_size": 0,
                                              "capture_details": {"png_guest_bytes": 0, "png_host_bytes": 0},
                                              "evidence": {"display": "sf=32"}}}}
        self.commands.screenshot_inspect = AsyncMock(return_value=invalid)
        for i in range(4):
            await center._capture_and_inspect_screen(node, f"bad{i}", defer_snapshot=True)
            self.assertEqual(node.inspection_failures, min(i + 1, 3))
            self.assertEqual(node.blind_empty_streak, i + 1)
            self.assertEqual(node.need_click, (4, 2))
            self.assertEqual((node.screenshot_warn, node.need_reboot, node.need_quit), (1, False, False))
            self.assertEqual((node.screenshot_before, node.screenshot_now), ("valid", "valid"))
            self.assertEqual(self.commands.screenshot_inspect.await_args.kwargs.get("collect_evidence_on_invalid"), True if i == 2 else None)
            interval = 30 if i == 0 else min(120, max(60, center.runtime.screenshot_interval_seconds))
            due = node.last_inspection_attempt_at + timedelta(seconds=interval)
            self.assertEqual(center._screenshot_due_at(node), due)
            self.assertEqual(center.actors[node.key].snapshot()["next_screenshot_at"], due.isoformat())
        center._save_runtime_snapshot.assert_called_once()
        center.metrics.record_screenshot.assert_not_called()
        center._publish_detection_preview.assert_not_awaited()
        center._emit_node_operational_event.assert_called_once()
        event = center._emit_node_operational_event.call_args.kwargs
        self.assertEqual((event["action"], event["severity"]), ("inspection_unavailable", "warning"))
        self.assertEqual(event["payload"]["evidence"]["display"], "sf=32")
        self.assertEqual(center.actors[node.key].snapshot()["health"], "warning")
        self.commands.move_shared_screenshot_to_temp = AsyncMock(return_value=True)
        valid_before = node.last_valid_inspection_at
        await center._capture_screen_only(node, "manual")
        self.assertEqual((node.inspection_failures, center._screenshot_due_at(node), node.last_valid_inspection_at),
                         (3, due, valid_before))
        self.commands.screenshot_inspect.return_value = {**invalid, "frame_valid": True, "inspection": {"status": "no_match"}}
        await center._capture_and_inspect_screen(node, "new")
        self.assertIsNone(self.commands.screenshot_inspect.await_args.kwargs["previous_screenshot_name"])
        self.assertEqual((node.screenshot_warn, node.screenshot_before, node.inspection_failures, node.blind_empty_streak),
                         (0, "new", 0, 0))
        self.assertFalse(node.need_reboot)
        self.assertEqual([c.kwargs["action"] for c in center._emit_node_operational_event.call_args_list],
                         ["inspection_unavailable", "inspection_recovered"])

    async def test_legacy_empty_png_survives_stale_reprobe_without_false_recovery(self):
        center, node = self.center, self.node
        node.last_screen_time = self.now
        node.screenshot_warn = 1
        center._emit_node_operational_event = Mock()

        def legacy(*args, previous_screenshot_name, **kwargs):
            if previous_screenshot_name is None:
                return {"moved_to_host": True, "inspection": {
                    "status": "skipped", "skipped_reason": "missing_previous_screenshot",
                }}
            return {"moved_to_host": True, "inspection": {
                "status": "skipped", "skipped_reason": "invalid_screenshot", "details": {"now_size": 0},
            }}

        self.commands.screenshot_inspect = AsyncMock(side_effect=legacy)
        for seconds, failures in ((0, 0), (60, 1), (90, 2), (150, 2), (210, 3), (270, 3)):
            now = self.now + timedelta(seconds=seconds)
            with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                await center._capture_and_inspect_screen(node, f"shot{seconds}")
            self.assertEqual(node.last_inspection_attempt_at, now)
            self.assertEqual((node.inspection_failures, node.screenshot_warn, node.blind_empty_streak), (failures, 1, 0))
            self.assertEqual(node.screenshot_before, "shot0")
            self.assertIsNone(node.last_valid_inspection_at)
        self.assertIsNone(self.commands.screenshot_inspect.await_args_list[3].kwargs["previous_screenshot_name"])
        center.metrics.record_screenshot.assert_not_called()
        center._emit_node_operational_event.assert_called_once()
        self.assertEqual(center._emit_node_operational_event.call_args.kwargs["action"], "inspection_unavailable")
        self.commands.screenshot_inspect.side_effect = None
        self.commands.screenshot_inspect.return_value = {
            "moved_to_host": True, "inspection": {"status": "matched"}, "actions": [{"type": "reboot"}],
        }
        await center._capture_and_inspect_screen(node, "healthy")
        self.assertEqual((node.screenshot_before, node.inspection_failures, node.screenshot_warn), ("healthy", 0, 0))
        self.assertFalse(node.need_reboot)
        self.assertEqual(center._emit_node_operational_event.call_args.kwargs["action"], "inspection_recovered")

    async def test_legacy_partial_or_stale_capture_cannot_trigger_blind_trial(self):
        center, node = self.center, self.node
        node.screenshot_before = "old"
        node.last_valid_inspection_at = datetime.now() - timedelta(hours=1)
        node.screenshot_warn = 2
        self.commands.screenshot_inspect = AsyncMock()
        for flags, guest in (({}, 0), ({"frame_valid": False}, 35)):
            node.blind_empty_streak = 3
            self.commands.screenshot_inspect.return_value = {
                **flags, "moved_to_host": True, "inspection": {"status": "skipped", "skipped_reason": "invalid_screenshot",
                "details": {"now_size": 0, "capture_details": {"png_host_bytes": 0, "png_guest_bytes": guest}}}}
            await center._capture_and_inspect_screen(node, "bad")
            self.assertIsNone(self.commands.screenshot_inspect.await_args.kwargs["previous_screenshot_name"])
            self.assertEqual((node.blind_empty_streak, node.screenshot_warn, node.screenshot_before), (0, 2, "old"))
        def disconnected(*args, **kwargs):
            self.commands.registry.connections["default"] = object()
            return {"moved_to_host": True, "frame_valid": True}
        self.commands.screenshot_inspect.side_effect = disconnected
        self.assertFalse(await center._capture_and_inspect_screen(node, "late"))
        self.assertEqual((node.inspection_failures, node.screenshot_before), (2, "old"))

    async def _prepare_blind_trial(self, count):
        center, node = self.center, self.node
        center.lifecycle_state = "running"
        now = datetime.now()
        for index in range(1, count + 1):
            peer = center.nodes[f"default:{index}"]
            peer.status = peer.run_require_success = True
            peer.run_source = "scheduler"
            peer.start_times = (now - timedelta(minutes=20)).timestamp()
            peer.death_time = now + timedelta(hours=1)
            peer.last_valid_inspection_at = now - timedelta(seconds=3)
            peer.last_inspection_attempt_at = now
            self.commands.running.add(("default", index))
            center._inspection_connections[peer.key] = self.commands.registry.connections["default"]
        node.inspection_failures, node.blind_empty_streak = 3, 4
        node.blind_empty_since = now - timedelta(minutes=10)
        return await center._running_indexes_by_core()

    async def _evaluate_blind(self, sample, mass_drop_nodes=None):
        await self.center._evaluate_node_status(
            self.node, self.windows[0], progress_window=self.windows[0],
            expected_state_version=self.center.actors[self.node.key].state_version, running_by_core=sample,
            sampled_at=datetime.now(), mass_drop_nodes=mass_drop_nodes,
        )

    async def test_isolated_empty_trial_uses_real_reboot_budget_and_unlocks_only_on_valid_frame(self):
        sample = await self._prepare_blind_trial(10)
        node, center = self.node, self.center
        deadline = node.death_time
        await self._evaluate_blind(sample)
        self.assertIn(("reboot", "default", 1), self.commands.calls)
        self.assertEqual(node.death_time, deadline)
        self.assertTrue(node.blind_recovery_attempted)
        self.assertEqual((node.core_auto_reboot_count, node.inspection_failures, node.blind_empty_streak), (1, 0, 0))
        self.assertTrue(center._blind_recovery_locked("default"))
        self.commands.screenshot_result = {"frame_valid": True, "moved_to_host": True}
        await center._capture_and_inspect_screen(node, "restored")
        self.assertFalse(center._blind_recovery_locked("default"))
        self.assertTrue(node.blind_recovery_attempted)
        node.inspection_failures, node.blind_empty_streak = 3, 4
        node.blind_empty_since = datetime.now() - timedelta(hours=1)
        await self._evaluate_blind(sample)
        self.assertEqual(self.commands.calls.count(("reboot", "default", 1)), 1)

    async def test_blind_trial_still_blocks_second_node_after_300_seconds_until_exit(self):
        sample = await self._prepare_blind_trial(10)
        center, first = self.center, self.node
        await self._evaluate_blind(sample)
        self.assertTrue(first.blind_recovery_attempted)
        first.inspection_failures = 3
        self.node = second = center.nodes["default:2"]
        second.inspection_failures, second.blind_empty_streak = 3, 4
        second.blind_empty_since = datetime.now() - timedelta(seconds=360)
        center._execute_or_fuse_auto_reboot = AsyncMock()
        with patch("ldplayer2_core.task_center.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 301
            await self._evaluate_blind(sample)
            center._execute_or_fuse_auto_reboot.assert_not_awaited()
            first.status = False
            await self._evaluate_blind(sample)
        center._execute_or_fuse_auto_reboot.assert_awaited_once()
        self.assertIs(center._execute_or_fuse_auto_reboot.await_args.args[0], second)

    async def test_blind_trial_requires_fresh_samples_spanning_the_observation_window(self):
        running = (await self._prepare_blind_trial(10))["default"]
        now = datetime.now()
        node = self.node
        for start, age, ready in ((360, 90, False), (360, 60, True), (600, 181, False), (600, None, False)):
            with self.subTest(start=start, age=age):
                node.blind_empty_since = now - timedelta(seconds=start)
                node.last_inspection_attempt_at = now - timedelta(seconds=age) if age is not None else None
                self.assertEqual(self.center._blind_recovery_ready(node, now, running), ready)

    async def test_blind_trial_requires_trusted_isolated_scheduler_run(self):
        sample = await self._prepare_blind_trial(10)
        node, center = self.node, self.center
        center._execute_or_fuse_auto_reboot = AsyncMock()
        center._settle_scheduled_quit = AsyncMock()
        for field, value in (("run_source", "manual"), ("run_require_success", False), ("need_quit", True),
                             ("blind_empty_streak", 3), ("blind_empty_since", datetime.now()), ("blind_recovery_attempted", True),
                             ("death_time", datetime.now() + timedelta(seconds=30))):
            with self.subTest(field=field), patch.object(node, field, value):
                await self._evaluate_blind(sample)
                center._execute_or_fuse_auto_reboot.assert_not_awaited()
        await self._evaluate_blind(sample, {"default:3"})
        await self._evaluate_blind({})
        center.admission.set_drain(True)
        await self._evaluate_blind(sample)
        center.admission.set_drain(False)
        with patch.dict(self.commands.registry.connections, default=object()):
            await self._evaluate_blind(sample)
        with patch.object(center, "is_maintenance_target", return_value=True):
            await self._evaluate_blind(sample)
        with patch.object(center, "_blind_recovery_locked", return_value=True):
            await self._evaluate_blind(sample)
        with patch.object(center.nodes["default:2"], "inspection_failures", 3), patch.object(
            center.nodes["default:3"], "inspection_failures", 3,
        ):
            await self._evaluate_blind(sample)  # 恰好 30%。
        for peer in center.nodes.values():
            peer.last_valid_inspection_at = datetime.now() - timedelta(hours=1)
        await self._evaluate_blind(sample)
        center._execute_or_fuse_auto_reboot.assert_not_awaited()
        center.nodes["default:2"].last_valid_inspection_at = datetime.now()
        await self._evaluate_blind(sample)
        self.assertEqual(center._execute_or_fuse_auto_reboot.await_args.kwargs["reason"], "inspection_blind_recovery")

    async def test_maintenance_waiting_blind_nodes_yield_without_reboot_budget_or_lock(self):
        sample = await self._prepare_blind_trial(10)
        center, node = self.center, self.node
        settle = AsyncMock()
        center._settle_scheduled_quit = settle
        center._emit_node_operational_event = Mock()
        other = center.nodes["default:2"]
        limit = center.runtime.max_auto_reboots_per_run

        for scenario in ("queued_intercept", "host_drain", "all_peers_blind", "other_lock", "already_attempted",
                         "budget_exhausted"):
            with self.subTest(scenario=scenario):
                center.admission.set_intercept(node.key, False)
                if center.admission.host_is_draining("default"):
                    center.admission.release_host_exclusive("default")
                center._blind_recovery_locks.clear()
                for peer in center.nodes.values():
                    peer.blind_recovery_attempted = False
                    peer.inspection_failures = 0
                    peer.last_valid_inspection_at = datetime.now()
                node.inspection_failures, node.blind_empty_streak = 3, 4
                node.blind_empty_since = datetime.now() - timedelta(minutes=10)
                node.last_inspection_attempt_at = datetime.now()
                node.core_auto_reboot_run_identity = None
                node.core_auto_reboot_count = 0
                node.core_auto_reboot_fused = False
                center.admission.set_intercept(node.key, ready=False)
                if scenario == "host_drain":
                    center.admission.set_intercept(node.key, False)
                    center.admission.register_host_exclusive("default")
                elif scenario == "all_peers_blind":
                    for peer in center.nodes.values():
                        peer.inspection_failures, peer.blind_empty_streak = 3, 4
                        peer.blind_empty_since = datetime.now() - timedelta(minutes=10)
                        peer.last_valid_inspection_at = datetime.now() - timedelta(hours=1)
                elif scenario == "other_lock":
                    other.blind_recovery_attempted = True
                    center._blind_recovery_locks["default"] = (other, other.last_reboot_time)
                elif scenario == "already_attempted":
                    node.blind_recovery_attempted = True
                elif scenario == "budget_exhausted":
                    node.core_auto_reboot_run_identity = (node.initial_death_time or node.death_time).isoformat()
                    node.core_auto_reboot_count = limit

                self.assertTrue(center._maintenance_awaiting_node_exit(node))
                self.assertTrue(center._blind_local_evidence_ready(node, datetime.now()))
                await self._evaluate_blind(sample)

                self.assertEqual(settle.await_count, 1)
                self.assertEqual(settle.await_args.args[3], "maintenance_yield")
                self.assertFalse(any(call[0] == "reboot" for call in self.commands.calls))
                self.assertEqual(node.core_auto_reboot_count, limit if scenario == "budget_exhausted" else 0)
                self.assertFalse(node.core_auto_reboot_fused)
                if scenario == "other_lock":
                    self.assertIs(center._blind_recovery_locks["default"][0], other)
                else:
                    self.assertNotIn("default", center._blind_recovery_locks)
                self.assertFalse(any(call.kwargs.get("action") == "auto_reboot_limit_reached"
                                     for call in center._emit_node_operational_event.call_args_list))
                settle.reset_mock()
                center._emit_node_operational_event.reset_mock()

        center.admission.set_intercept(node.key, ready=False)
        await self._evaluate_blind(sample, {"default:3"})
        settle.assert_not_awaited()
        with patch.object(center.admission, "unavailable_cores", return_value=["default"]):
            self.assertFalse(center._blind_local_evidence_ready(node, datetime.now()))
            await self._evaluate_blind(sample)
        settle.assert_not_awaited()

    async def test_blind_maintenance_yield_cancels_if_waiting_state_disappears_before_lock(self):
        sample = await self._prepare_blind_trial(10)
        center, node = self.center, self.node
        center.admission.set_intercept(node.key, ready=False)
        center._settle_scheduled_quit = AsyncMock()
        lock = center._node_decision_locks.setdefault(node.key, asyncio.Lock())
        await lock.acquire()
        task = asyncio.create_task(center._execute_or_fuse_auto_reboot(
            node, center.actors[node.key].state_version, source="detection", reason="inspection_blind_recovery",
            blind_running=sample["default"], blind_yield_only=True,
        ))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        center.admission.set_intercept(node.key, False)
        lock.release()
        self.assertFalse(await task)
        center._settle_scheduled_quit.assert_not_awaited()
        self.assertFalse(any(call[0] == "reboot" for call in self.commands.calls))
        self.assertFalse(node.blind_recovery_attempted)
        self.assertNotIn("default", center._blind_recovery_locks)

    async def test_blind_trial_does_not_bypass_budget_or_running_sample(self):
        sample = await self._prepare_blind_trial(10)
        node, center = self.node, self.center
        with patch.object(center, "_execute_or_fuse_auto_reboot", AsyncMock()) as decide:
            sample["default"].remove(1)
            with patch.object(center, "_within_running_list_sync_grace", return_value=True):
                await self._evaluate_blind(sample)
            decide.assert_not_awaited()
        sample["default"].add(1)
        node.core_auto_reboot_run_identity = node.death_time.isoformat()
        node.core_auto_reboot_count = center.runtime.max_auto_reboots_per_run
        center._settle_scheduled_quit = AsyncMock()
        await self._evaluate_blind(sample)
        self.assertTrue(node.core_auto_reboot_fused)
        self.assertNotIn(("reboot", "default", 1), self.commands.calls)

    async def test_collective_blindness_32_nodes_never_reboots(self):
        for index in range(15, 33):
            self.center.nodes[f"default:{index}"] = replace(self.node, index=index)
        sample = await self._prepare_blind_trial(32)
        self.center._execute_or_fuse_auto_reboot = AsyncMock()
        for i in range(1, 33):
            peer = self.center.nodes[f"default:{i}"]
            peer.inspection_failures, peer.blind_empty_streak = 3, 5
            peer.blind_empty_since = self.node.blind_empty_since
        for i in range(1, 33):
            self.assertFalse(self.center._blind_recovery_ready(self.center.nodes[f"default:{i}"], datetime.now(), sample["default"]))
        await self._evaluate_blind(sample)
        self.center._execute_or_fuse_auto_reboot.assert_not_awaited()

    async def test_dynamic_sleep_layers_exclude_offline_and_replan_interrupts(self):
        compute = self.center._compute_running_loop_sleep_seconds
        self.assertEqual(compute(self.windows, self.now), 8)
        self.node.death_time = self.now + timedelta(seconds=1)
        self.assertEqual(compute(self.windows, self.now), 2)
        self.node.death_time = None
        near_end = replace(self.windows[0], window=replace(self.windows[0].window, end="12:01"))
        self.assertEqual(compute((near_end,), self.now), 4)
        self.node.status = False
        self.node.core_auto_reboot_backoff_until = self.now + timedelta(seconds=3)
        self.assertEqual(compute(self.windows, self.now), 3.5)
        self.center.admission.regular_slots.return_value = 0
        self.assertEqual(compute(self.windows, self.now), 60)
        self.node.status = True
        self.node.death_time = self.now + timedelta(seconds=1)
        connection = self.commands.registry.connections.pop("default")
        self.assertEqual(compute(self.windows, self.now), 60)
        self.commands.registry.connections["default"] = connection
        self.center.runtime = replace(self.center.runtime, loop_interval_seconds=1)
        self.assertEqual(compute(self.windows, self.now), 1)
        self.node.death_time = None
        self.assertEqual(compute(self.windows, self.now), 1)

        wait = asyncio.create_task(self.center._sleep(60))
        await asyncio.sleep(0)
        self.center.replan_event.set()
        self.assertTrue(await asyncio.wait_for(wait, 1))

    async def test_rejected_and_raised_inspections_back_off_until_reconnect_or_reset(self):
        other = self.center.nodes["default:2"]
        for node in (self.node, other):
            node.status = True
            node.last_screen_time = datetime.now() - timedelta(minutes=2)
        self.center.actors[self.node.key].ask = AsyncMock(side_effect=OSError("remote capture failed"))
        self.center.actors[other.key].ask = AsyncMock(return_value=SimpleNamespace(accepted=False))
        started = datetime.now()
        await self.center._inspect_due_nodes(self.windows, self.center._window_occurrences(self.windows))
        self.assertEqual(set(self.center._screenshot_retry_after), {self.node.key, other.key})
        for node in (self.node, other):
            self.assertFalse(self.center._should_request_status_screenshot(node))
            self.assertGreaterEqual(self.center._screenshot_retry_after[node.key], started + timedelta(seconds=30))
        self.assertGreaterEqual(self.center._compute_running_loop_sleep_seconds((), started), 30)
        self.commands.registry.connections["default"] = object()
        await self.center.reconcile_node_tombstones()
        self.assertTrue(self.center._should_request_status_screenshot(self.node))
        self.assertNotIn(self.node.key, self.center._screenshot_retry_after)
        self.assertTrue(self.center.replan_event.is_set())
        self.assertNotIn(other.key, self.center._screenshot_retry_after)
        self.center._screenshot_retry_after[self.node.key] = started + timedelta(seconds=30)
        self.center._reset_runtime_tracking()
        self.assertFalse(self.center._screenshot_retry_after)

    async def test_failed_timeout_quit_waits_for_retry_deadline_and_clears_on_confirmation(self):
        self.node.last_screen_time = None
        self.node.death_time = self.now - timedelta(seconds=1)
        actor = self.center.actors[self.node.key]
        self.commands.quit = AsyncMock(side_effect=[OSError("quit failed"), None])

        async def sweep():
            await self.center._evaluate_node_status(
                self.node, self.windows[0], progress_window=self.windows[0],
                expected_state_version=actor.state_version, running_by_core=None, sampled_at=self.now,
            )

        with (patch("ldplayer2_core.task_center.datetime", frozen_datetime(self.now)),
              patch("ldplayer2_core.node._node_sleep", new_callable=AsyncMock)):
            with self.assertRaisesRegex(OSError, "quit failed"):
                await sweep()
            self.assertTrue(self.node.status)
            self.assertEqual(self.center._compute_running_loop_sleep_seconds(self.windows, self.now), 30)
            await sweep()
            self.commands.quit.assert_awaited_once()

        retry_at = self.now + timedelta(seconds=30)
        with (patch("ldplayer2_core.task_center.datetime", frozen_datetime(retry_at)),
              patch("ldplayer2_core.node._node_sleep", new_callable=AsyncMock)):
            await sweep()
        self.assertFalse(self.node.status)
        self.assertEqual(self.commands.quit.await_count, 2)
        self.assertNotIn(self.node.key, self.center._timeout_quit_retry_after)

    async def test_backoff_wakeup_requires_target_core_slot_and_handles_just_expired_backoff(self):
        self.node.status = False
        self.node.core_auto_reboot_backoff_until = self.now + timedelta(seconds=1)
        del self.center.admission.regular_slots  # Use real Core memory/capacity decisions for this case.
        admission = self.center.admission
        version = admission.begin_sample()
        for core, connection in self.commands.registry.connections.items():
            admission.record_sample(core, connection, version, [])
        admission.record_host_memory("default", self.commands.registry.connections["default"], {"phys_avail_mib": 1})
        self.assertGreater(admission.regular_slots("other"), 0)
        self.assertEqual(admission.regular_slots("default"), 0)
        compute = self.center._compute_running_loop_sleep_seconds
        self.assertEqual(compute(self.windows, self.now), 60)
        admission.record_host_memory("default", self.commands.registry.connections["default"], {"phys_avail_mib": 16384})
        self.assertGreater(admission.regular_slots("default"), 0)
        self.assertEqual(compute(self.windows, self.now), 2)
        self.assertEqual(compute(self.windows, self.now + timedelta(seconds=2)), 2)

    async def test_cores_overlap_with_three_slots_and_twelve_oldest_per_round(self):
        started: list[str] = []
        active = Counter()
        full = asyncio.Event()
        release = asyncio.Event()
        for node in self.center.nodes.values():
            node.status = True
            node.last_screen_time = datetime.now() - timedelta(minutes=5, seconds=node.node_id // 2)

            async def ask(_event, *, can_dispatch, defer_snapshot, expected_state_version, inspect, node=node):
                self.assertTrue(can_dispatch())
                self.assertTrue(defer_snapshot and inspect)
                self.assertEqual(expected_state_version, self.center.actors[node.key].state_version)
                active[node.core_id] += 1
                self.assertLessEqual(active[node.core_id], 3)
                started.append(node.key)
                if len(started) == 6:
                    full.set()
                await release.wait()
                active[node.core_id] -= 1
                node.last_screen_time = datetime.now()
                return SimpleNamespace(accepted=True)

            self.center.actors[node.key].ask = ask
        before = {key: self.center.nodes[key].last_screen_time for key in self.center.indexes}
        occurrences = self.center._window_occurrences(self.windows)
        batch = asyncio.create_task(self.center._inspect_due_nodes(self.windows, occurrences))
        try:
            await asyncio.wait_for(full.wait(), 2)
            self.assertEqual(active, {"default": 3, "other": 3})
        finally:
            release.set()
            await asyncio.wait_for(batch, 2)
        for core_id in ("default", "other"):
            expected = sorted((key for key in before if key.startswith(core_id + ":")), key=before.get)
            self.assertEqual([key for key in started if key.startswith(core_id + ":")], expected[:12])
        self.center._save_runtime_snapshot.assert_called_once()

    async def test_window_change_stops_queued_inspections(self):
        waiters = []
        full = asyncio.Event()
        for node in self.center.nodes.values():
            node.status = True
            node.last_screen_time = datetime.now() - timedelta(minutes=5)

            async def ask(_event, *, can_dispatch, **_kwargs):
                waiters.append(can_dispatch)
                if len(waiters) == 6:
                    full.set()
                await full.wait()
                self.center.get_active_windows.return_value = ()
                self.assertFalse(can_dispatch())
                return SimpleNamespace(accepted=False)

            self.center.actors[node.key].ask = ask
        await asyncio.wait_for(self.center._inspect_due_nodes(self.windows, self.center._window_occurrences(self.windows)), 2)
        self.assertEqual(len(waiters), 6)

    async def test_no_match_merges_snapshot_and_match_saves_before_preview(self):
        self.node.last_screen_time = datetime.now() - timedelta(seconds=90)
        self.node.screenshot_before = "1_1"
        self.node.screenshot_warn = 0
        self.commands.screenshot_result = {"moved": True, "actions": []}
        await self.center._inspect_due_nodes(self.windows, self.center._window_occurrences(self.windows))
        self.assertEqual(self.center.metrics.record_detection_event.call_args.kwargs["result"], "no_match")
        self.center._save_runtime_snapshot.assert_called_once()

        self.center._save_runtime_snapshot.reset_mock()
        self.commands.screenshot_result = {"moved": True, "actions": [{"type": "reboot", "rule_id": "test"}]}

        async def publish(*_args, **_kwargs):
            self.center._save_runtime_snapshot.assert_called_once()
            self.assertTrue(self.node.need_reboot)

        self.center._publish_detection_preview = AsyncMock(side_effect=publish)
        await self.center._capture_and_inspect_screen(self.node, "1_3", defer_snapshot=True)
        self.center._publish_detection_preview.assert_awaited_once()
        self.center._save_runtime_snapshot.assert_called_once()

    async def test_sort_window_skips_hidden_and_headless_cores(self):
        core = self.commands.config.cores[0]
        cores = tuple(replace(core, id=mode, ops=replace(core.ops, launch_mode=mode))
                      for mode in ("standard", "hidden", "headless"))
        registry = SimpleNamespace(
            config=replace(self.commands.config, cores=cores), connections={},
            production_connected_cores=lambda: [{"core_id": c.id} for c in cores],
        )
        commands = RemoteCommandAPI(registry)
        commands._request_output = AsyncMock(return_value="sorted")
        self.assertEqual(await commands.sort_window(), "sorted")
        self.assertIsNone(await commands.sort_window("headless"))
        commands._request_output.assert_awaited_once_with("standard", "sort_window")


class CoreInspectionTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, *, test_mode=True, raw=None, patrol=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = test_config()
        config = replace(config, paths=replace(config.paths, temp_folder=str(root)), ops=replace(
            config.ops, memory_pressure_patrol_enabled=patrol,
            boot_flow=replace(config.ops.boot_flow, executor_package="com.example.executor"),
        ))
        agent = CoreAgent(config, config_path=root / "core_agent.json", test_mode=test_mode, raw_live_capturer=raw)
        self.addCleanup(agent.close)
        return agent

    @staticmethod
    async def enqueue(agent, queue, name, node, command="screenshot_inspect"):
        await agent._enqueue_command(queue, {
            "request_id": name, "idempotency_key": name, "command": command,
            "payload": {"node_id": node, "screenshot_name": f"{node}_1"},
        })

    async def test_direct_and_supervised_workers_overlap_io_but_serialize_encode(self):
        for supervised in (False, True):
            with self.subTest(supervised=supervised):
                at_capture, release_capture, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
                release_encode, encoding = Event(), Event()
                raw_calls, encoded = [], []
                data = struct.pack("<III", 2, 2, 3) + bytes(12)

                async def capture(node):
                    raw_calls.append(node)
                    if len(raw_calls) == 3:
                        at_capture.set()
                    await release_capture.wait()
                    return data

                def encode(view, _format):
                    encoded.append(view)
                    encoding.set()
                    if not release_encode.wait(3):
                        raise TimeoutError("test did not release the encoder")
                    return view

                agent = self.agent(raw=SimpleNamespace(capture_raw=capture))
                agent.host_shm_capturer = Mock()
                if supervised:
                    agent._control_supervisor = SubsystemSupervisor(agent._redact)
                    agent._control_supervisor.register("control_connection")
                socket = BlockingWebSocket()

                async def reader(_ws, _commands, _proxy, capture_queue, _query):
                    for node in (1, 2, 3):
                        await self.enqueue(agent, capture_queue, str(node), node)
                    await sent.wait()

                async def command(_command, payload):
                    return await agent._screenshot_inspect(payload["node_id"], payload)

                agent._handle_command = command
                agent._websocket_reader = reader
                agent._apply_config_message = AsyncMock()
                with (patch("run_core_agent.websockets.connect", return_value=FakeConnectContext(socket)),
                      patch("run_core_agent.raw_view_to_bgr", side_effect=encode)):
                    running = asyncio.create_task(agent._run_once())
                    try:
                        await asyncio.wait_for(at_capture.wait(), 2)
                        self.assertEqual(raw_calls, [1, 2, 3])
                        self.assertFalse(agent._encode_lock.locked())
                        release_capture.set()
                        self.assertTrue(await asyncio.to_thread(encoding.wait, 2))
                        await asyncio.sleep(0.04)
                        self.assertEqual(len(encoded), 1)
                        release_encode.set()
                        async with asyncio.timeout(2):
                            while sum(item["type"] == "command.result" for item in socket.sent) != 3:
                                await asyncio.sleep(0.001)
                    finally:
                        release_capture.set()
                        release_encode.set()
                        sent.set()
                        await asyncio.wait_for(running, 3)
                self.assertEqual(len(encoded), 3)
                self.assertFalse(agent._pending_commands)
                agent.host_shm_capturer.release_all.assert_called_once_with()

    async def test_same_node_serializes_and_live_limits_inspection_with_preview_priority(self):
        agent, socket = self.agent(), FakeWebSocket()
        queue = _CaptureCommandQueue(64)
        agent._live_stream_task = asyncio.create_task(asyncio.Event().wait())
        self.addAsyncCleanup(self.cancel, agent._live_stream_task)
        started: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
        release = {i: asyncio.Event() for i in (1, 2, 3)}

        async def handle(command, payload):
            node = payload["node_id"]
            started.put_nowait((command, node))
            await release[node].wait()
            return {}

        agent._handle_command = handle
        await self.enqueue(agent, queue, "card", 3, "capture_preview")
        await self.enqueue(agent, queue, "live-same-node", 1, "capture_live_preview")
        await self.enqueue(agent, queue, "inspect-a", 1)
        await self.enqueue(agent, queue, "inspect-b", 2)
        await self.enqueue(agent, queue, "live-other", 3, "capture_live_preview")
        await agent._enqueue_command(queue, None)
        worker = asyncio.create_task(agent._capture_command_worker(socket, queue))
        self.addAsyncCleanup(self.cancel, worker)
        self.assertEqual(await asyncio.wait_for(started.get(), 1), ("screenshot_inspect", 1))
        self.assertEqual(await asyncio.wait_for(started.get(), 1), ("capture_live_preview", 3))
        self.assertTrue(started.empty())
        release[1].set()
        self.assertEqual(await asyncio.wait_for(started.get(), 1), ("screenshot_inspect", 2))
        self.assertTrue(started.empty())
        release[3].set()
        self.assertEqual(await asyncio.wait_for(started.get(), 1), ("capture_live_preview", 1))
        self.assertEqual(await asyncio.wait_for(started.get(), 1), ("capture_preview", 3))
        release[2].set()
        await asyncio.wait_for(worker, 2)
        self.assertFalse(agent._pending_commands)

    async def test_jpeg_live_capture_serializes_with_same_node_inspection_only(self):
        entered: asyncio.Queue[int] = asyncio.Queue()
        release_live = asyncio.Event()
        data = struct.pack("<III", 2, 2, 3) + bytes(12)

        async def capture(node_id):
            entered.put_nowait(node_id)
            if node_id == 1 and not release_live.is_set():
                await release_live.wait()
            return data

        agent = self.agent(raw=SimpleNamespace(capture_raw=capture))
        live = asyncio.create_task(agent._send_live_frames(AsyncMock(), 1, 32, 75, "core", 0.2, {}))
        self.addAsyncCleanup(self.cancel, live)
        self.assertEqual(await asyncio.wait_for(entered.get(), 1), 1)
        same = asyncio.create_task(agent._screenshot_inspect(1, {"screenshot_name": "1_now"}))
        self.addAsyncCleanup(self.cancel, same)
        other = asyncio.create_task(agent._screenshot_inspect(2, {"screenshot_name": "2_now"}))
        self.addAsyncCleanup(self.cancel, other)
        self.assertEqual(await asyncio.wait_for(entered.get(), 1), 2)
        self.assertEqual((await asyncio.wait_for(other, 1))["capture_mode"], "raw")
        self.assertTrue(entered.empty())
        self.assertFalse(same.done())
        release_live.set()
        self.assertEqual(await asyncio.wait_for(entered.get(), 1), 1)
        self.assertEqual((await asyncio.wait_for(same, 1))["capture_mode"], "raw")

    async def test_cancelled_fallback_png_move_holds_shared_gate_until_thread_finishes(self):
        agent = self.agent()
        agent.raw_live_capturer = None
        agent.commands.screencap_to_shared_pictures = AsyncMock(return_value="captured")
        moving, release_move = asyncio.Event(), Event()
        order = []
        loop = asyncio.get_running_loop()

        def move_in_thread():
            loop.call_soon_threadsafe(moving.set)
            if not release_move.wait(3):
                raise TimeoutError("test did not release the screenshot move")
            order.append("move finished")
            return True

        async def move(_name):
            return await asyncio.to_thread(move_in_thread)

        async def delete():
            order.append("delete entered")

        agent.commands.move_shared_screenshot_to_temp = move
        agent.commands.delete_all_temp_files = AsyncMock(side_effect=delete)
        inspect = asyncio.create_task(agent._screenshot_inspect(1, {"screenshot_name": "1_now"}))
        self.addAsyncCleanup(self.cancel, inspect)
        try:
            await asyncio.wait_for(moving.wait(), 1)
            inspect.cancel()
            deletion = asyncio.create_task(agent._handle_vm_command("delete_all_temp_files", {}, 0))
            self.addAsyncCleanup(self.cancel, deletion)
            await asyncio.sleep(0)
            self.assertFalse(inspect.done())
            agent.commands.delete_all_temp_files.assert_not_awaited()
        finally:
            release_move.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(inspect, 1)
        await asyncio.wait_for(deletion, 1)
        self.assertEqual(order, ["move finished", "delete entered"])

    async def test_queue_capacity_deferred_limit_and_supervised_worker_cancellation(self):
        agent, socket = self.agent(), FakeWebSocket()
        agent._connection_supervisor = SubsystemSupervisor(agent._redact)
        progress = agent._connection_supervisor.register("capture_command_worker")
        queue = _CaptureCommandQueue(64)
        entered, cancelled = set(), set()

        async def handle(_command, payload):
            node = payload["node_id"]
            entered.add(node)
            try:
                await asyncio.Future()
            finally:
                cancelled.add(node)

        agent._handle_command = handle
        await self.enqueue(agent, queue, "first", 1)
        for i in range(8):
            await self.enqueue(agent, queue, f"deferred-{i}", 1)
        worker = asyncio.create_task(agent._capture_command_worker(socket, queue))
        self.addAsyncCleanup(self.cancel, worker)
        async with asyncio.timeout(2):
            while progress.queue_depth != 8 or entered != {1}:
                await asyncio.sleep(0.001)
        for node in (2, 3, 4):
            await self.enqueue(agent, queue, f"active-{node}", node, "capture_preview" if node == 4 else "screenshot_inspect")
        async with asyncio.timeout(2):
            while len(entered) != 4:
                await asyncio.sleep(0.001)
        for i in range(64):
            await self.enqueue(agent, queue, f"queued-{i}", 5)
        await asyncio.sleep(0)
        self.assertEqual(queue.qsize(), 64)
        with self.assertRaises(asyncio.QueueFull):
            await self.enqueue(agent, queue, "overflow", 5)
        await self.cancel(worker)
        self.assertEqual(cancelled, entered)
        self.assertEqual(len(socket.sent), 12)
        self.assertTrue(all(message["error"] == "command worker restarted" for message in socket.sent))
        self.assertEqual(set(agent._pending_commands), {f"idempotency:queued-{i}" for i in range(64)})
        self.assertEqual(queue.qsize(), 64)

    @staticmethod
    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_exclusive_gate_waits_for_reader_and_cancellation_unblocks_readers(self):
        agent = self.agent()
        gate = agent._capture_gate
        writer_entered, reader_entered, release_writer = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def writer():
            async with gate.exclusive():
                writer_entered.set()
                await release_writer.wait()

        async def reader():
            async with gate.shared():
                reader_entered.set()

        async with gate.shared():
            blocked = asyncio.create_task(writer())
            await asyncio.sleep(0)
            second_reader = asyncio.create_task(reader())
            await asyncio.sleep(0)
            self.assertFalse(writer_entered.is_set() or reader_entered.is_set())
            await self.cancel(blocked)
            await asyncio.wait_for(second_reader, 1)
            self.assertTrue(reader_entered.is_set())
            blocked = asyncio.create_task(writer())
            self.addAsyncCleanup(self.cancel, blocked)
            await asyncio.sleep(0)
            self.assertFalse(writer_entered.is_set())
        await asyncio.wait_for(writer_entered.wait(), 1)
        release_writer.set()
        await asyncio.wait_for(blocked, 1)

    async def test_node_retirement_discards_detection_and_does_not_refill_frame_cache(self):
        agent = self.agent()
        raw = np.zeros((2, 2, 3), dtype=np.uint8)
        agent._try_capture_raw = AsyncMock(return_value=((raw, 12), "raw"))
        agent._inspect_frame_cache[1] = ("1_before", raw, 12, "then", 0.0)
        detection_entered, release = asyncio.Event(), asyncio.Event()
        action = {"type": "reboot", "rule_id": "detected"}

        async def encode(*_args):
            detection_entered.set()
            await release.wait()
            return {"status": "matched", "actions": [action], "matches": [action],
                    "matched_action": "reboot", "matched_rule_id": "detected"}

        agent._encode_capture = encode
        inspect = asyncio.create_task(agent._screenshot_inspect(
            1, {"screenshot_name": "1_now", "previous_screenshot_name": "1_before", "detection": {}},
        ))
        self.addAsyncCleanup(self.cancel, inspect)
        await asyncio.wait_for(detection_entered.wait(), 1)
        agent.commands.delete_number_temp_files = AsyncMock()
        deletion = asyncio.create_task(agent._handle_vm_command("delete_number_temp_files", {"target_number": "2"}, 0))
        self.addAsyncCleanup(self.cancel, deletion)
        await asyncio.sleep(0)
        agent.commands.delete_number_temp_files.assert_not_awaited()
        agent.commands.quit = AsyncMock()
        agent.runtime._collect_vm_memory_log = AsyncMock()
        await agent._handle_vm_command("quit", {}, 1)
        release.set()
        result = await asyncio.wait_for(inspect, 1)
        await asyncio.wait_for(deletion, 1)
        agent.commands.delete_number_temp_files.assert_awaited_once_with("2")
        self.assertFalse(result["actions"])
        self.assertEqual(result["inspection"]["status"], "skipped")
        self.assertEqual(result["inspection"]["skipped_reason"], "node_state_changed")
        self.assertFalse(result["inspection"]["actions"])
        self.assertNotIn(1, agent._inspect_frame_cache)

    async def test_readonly_capture_uses_adb_tcp_and_keeps_mock_run_compatibility(self):
        raw = SimpleNamespace(run_exec_output=AsyncMock(side_effect=["memory-output", "", AdbRawCaptureError("offline")]))
        agent = self.agent(test_mode=False, raw=raw)
        self.assertIs(agent.runtime.run, async_run_exec)
        with patch("run_core_agent.parse_guest_memory_sample", return_value="memory") as parse:
            self.assertEqual(await agent._read_guest_memory_sample(2), "memory")
            parse.assert_called_once_with("memory-output")
        raw.run_exec_output.assert_awaited_once_with(2, GUEST_MEMORY_SAMPLE_CMD, timeout=12.0)
        self.assertFalse(await agent._poll_script_signal_once(2))
        self.assertIn("ldp_signal.json 2>/dev/null", raw.run_exec_output.await_args.args[1])
        self.assertFalse(await agent._poll_script_signal_once(2))
        agent.runtime.run = AsyncMock(return_value="")
        self.assertFalse(await agent._poll_script_signal_once(2))
        with patch("run_core_agent.parse_guest_memory_sample"):
            await agent._read_guest_memory_sample(2)
        self.assertEqual(raw.run_exec_output.await_count, 3)
        self.assertEqual(agent.runtime.run.await_count, 3)

    async def test_tcp_reader_bounds_output_and_drops_serial_on_timeout(self):
        capturer = AdbRawScreencapCapturer()
        reader = asyncio.StreamReader()
        reader.feed_data(b"success-and-extra")
        reader.feed_eof()
        writer = Mock()
        capturer._open_device_service = AsyncMock(return_value=(reader, writer))
        with self.assertRaisesRegex(AdbRawCaptureError, "byte limit"):
            await capturer.run_exec_output(3, "cat marker", max_bytes=7)
        capturer._open_device_service.assert_awaited_once_with(3, "exec:cat marker", retry_on_refused=False)
        writer.close.assert_called_once()
        capturer._serial_cache[3] = "stale"
        capturer._open_device_service.return_value = (asyncio.StreamReader(), writer)
        with self.assertRaisesRegex(AdbRawCaptureError, "timed out"):
            await capturer.run_exec_output(3, "cat marker", timeout=0.02)
        self.assertNotIn(3, capturer._serial_cache)
        self.assertEqual(writer.close.call_count, 2)

    async def test_readonly_tcp_connection_refused_does_not_start_adb_server(self):
        capturer = AdbRawScreencapCapturer()
        with (patch("ldplayer2_core.live_capture.asyncio.open_connection",
                    side_effect=ConnectionRefusedError("offline")) as connect,
              patch.object(capturer, "_ensure_adb_server", new_callable=AsyncMock) as start):
            with self.assertRaisesRegex(AdbRawCaptureError, "offline"):
                await capturer.run_exec_output(3, "cat marker")
        connect.assert_awaited_once()
        start.assert_not_awaited()

    async def test_checked_tcp_shell_returns_exit_code_and_rejects_truncated_output(self):
        capturer = AdbRawScreencapCapturer()
        reader = asyncio.StreamReader()
        reader.feed_data(b"hello\n__LDP_RC_test__:7\n")
        reader.feed_eof()
        writer = Mock()
        capturer._open_device_service = AsyncMock(return_value=(reader, writer))
        with patch("ldplayer2_core.live_capture.uuid4", return_value=SimpleNamespace(hex="test")):
            self.assertEqual(await capturer.run_shell_checked(3, "false", max_bytes=16), ("hello", 7))
        self.assertTrue(capturer._open_device_service.await_args.kwargs["prefer_network_serial"])
        writer.close.assert_called_once()

        reader = asyncio.StreamReader()
        reader.feed_data(b"12345\n__LDP_RC_test__:0\n")
        reader.feed_eof()
        capturer._open_device_service = AsyncMock(return_value=(reader, writer))
        with patch("ldplayer2_core.live_capture.uuid4", return_value=SimpleNamespace(hex="test")):
            with self.assertRaisesRegex(AdbRawCaptureError, "byte limit") as caught:
                await capturer.run_shell_checked(3, "cat large", max_bytes=4)
        self.assertTrue(caught.exception.submitted)

    async def test_memory_patrol_returns_immediately_deduplicates_and_stops_at_shutdown(self):
        agent = self.agent(test_mode=False, patrol=True)
        sample_started: asyncio.Queue[int] = asyncio.Queue()
        cancelled = set()
        async def sample(node):
            sample_started.put_nowait(node)
            try:
                await asyncio.Future()
            finally:
                cancelled.add(node)
        agent._sample_memory_pressure = sample
        agent._screenshot_inspect = AsyncMock(return_value={"actions": []})
        for node in (1, 1, 2, 3):
            await asyncio.wait_for(agent._handle_vm_command("screenshot_inspect", {"screenshot_name": f"{node}_1"}, node), 1)
        self.assertEqual([await asyncio.wait_for(sample_started.get(), 1) for _ in range(2)], [1, 2])
        self.assertEqual(set(agent._memory_patrol_tasks), {1, 2, 3})
        self.assertTrue(sample_started.empty())
        tasks = tuple(agent._memory_patrol_tasks.values())
        agent.commands.quit = AsyncMock()
        agent.runtime._collect_vm_memory_log = AsyncMock()
        await agent._handle_vm_command("quit", {}, 1)
        self.assertEqual(await asyncio.wait_for(sample_started.get(), 1), 3)
        self.assertNotIn(1, agent._memory_patrol_tasks)
        agent.config = replace(agent.config, cpu_affinity_enabled=False)

        async def reboot(_node, *, before_stop):
            before_stop()
            self.assertNotIn(2, agent._memory_patrol_tasks)

        agent.commands.reboot = reboot
        await agent._handle_vm_command("reboot", {}, 2)
        agent.commands.quitall = AsyncMock()
        agent.runtime.list2 = AsyncMock(return_value={})
        await agent._handle_vm_command("quitall", {}, 0)
        await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(cancelled, {1, 2, 3})
        self.assertFalse(agent._memory_patrol_tasks)

    async def test_shared_pid_refresh_discards_retired_nodes_and_memory_sample_epoch(self):
        agent = self.agent(test_mode=False, patrol=True)
        requested, resolved = asyncio.Event(), asyncio.Event()
        record = SimpleNamespace(vbox_pid=42, android_started=True, starting=False, dnplayer_pid=1)

        async def list2():
            requested.set()
            await resolved.wait()
            return {1: record, 2: record}

        agent.runtime.list2 = AsyncMock(side_effect=list2)
        fetch = asyncio.gather(agent._vbox_pids.get(1), agent._vbox_pids.get(2))
        await asyncio.wait_for(requested.wait(), 1)
        agent._vbox_pids.invalidate(1)
        resolved.set()
        self.assertEqual(await fetch, [None, 42])
        agent.runtime.list2.assert_awaited_once()
        agent._read_guest_memory_sample = AsyncMock(side_effect=lambda _node: agent._vbox_pids.invalidate(2))
        agent.memory_pressure_tracker.update = Mock()
        with patch("run_core_agent.read_host_process_memory_cpu", return_value=(0, 0)):
            await agent._sample_memory_pressure(2)
        agent.memory_pressure_tracker.update.assert_not_called()

    async def test_memory_patrol_with_no_shared_pid_does_not_list_again(self):
        agent = self.agent(test_mode=False, patrol=True)
        agent.runtime.list2 = AsyncMock(return_value={})
        agent._read_guest_memory_sample = AsyncMock()
        await agent._sample_memory_pressure(2)
        agent.runtime.list2.assert_awaited_once()
        agent._read_guest_memory_sample.assert_not_awaited()

    async def test_reboot_failure_invalidates_pid_and_shm_again_after_vm_stop(self):
        agent = self.agent(test_mode=False)
        agent.config = replace(agent.config, cpu_affinity_enabled=False)
        agent.host_shm_capturer = Mock()
        agent.runtime.list2 = AsyncMock(return_value={
            2: SimpleNamespace(vbox_pid=42, android_started=True, starting=False, dnplayer_pid=1),
        })

        async def reboot(node_id, *, before_stop):
            before_stop()
            self.assertEqual(await agent._vbox_pids.get(node_id), 42)
            raise OSError("start failed")

        agent.commands.reboot = reboot
        with self.assertRaisesRegex(OSError, "start failed"):
            await agent._handle_vm_command("reboot", {}, 2)
        agent.runtime.list2.return_value = {}
        self.assertIsNone(await agent._vbox_pids.get(2))
        self.assertEqual(agent.runtime.list2.await_count, 2)
        self.assertEqual([call.args for call in agent.host_shm_capturer.release_node.call_args_list], [(2,), (2,)])
