from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.native_crash import NativeCrashCollector
from ldplayer2_core.task_center import CoreMassDropRecovery, TaskCenter
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from tests.helpers import FakeCommands, fast_node_sleep, frozen_datetime, make_config, today_at_noon


class TaskCenterMassDropBackoffTests(unittest.IsolatedAsyncioTestCase):
    async def _center(self, *, count=2, slots=1, other_core=False) -> TaskCenter:
        self.temp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self.temp.cleanup)
        config = make_config(str(Path(self.temp.name) / "metrics.sqlite3"))
        base = config.nodes[0]
        nodes = tuple(replace(base, node_id=i, id=i, name=str(i)) for i in range(1, count + 1))
        if other_core:
            config = replace(config, cores=(*config.cores, replace(config.cores[0], id="other")))
            nodes += (replace(base, core_id="other", id=count + 1),)
        config = replace(config, nodes=nodes, runtime=replace(config.runtime, max_running_nodes=slots))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        for actor in center.actors.values():
            await actor.start()
        async def cleanup() -> None:
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()
        self.addAsyncCleanup(cleanup)
        return center

    async def test_quiet_blocks_regular_candidates_and_preview_but_not_manual_launch(self) -> None:
        center = await self._center()
        now = datetime.now()
        quiet_until = now + timedelta(seconds=25)
        center._core_mass_drop_recovery["default"] = CoreMassDropRecovery(
            quiet_until=quiet_until, ramp_until=quiet_until + timedelta(seconds=180),
        )
        windows = center.get_active_windows(now)
        self.assertIsNone(center._select_next_launch_candidate(windows))
        preview = center.preview_scheduler(now)
        blocked = {item["node_key"]: item for item in preview["blocked_nodes"]}
        self.assertEqual(blocked["default:1"]["reason"], "core_mass_drop_quiet")
        self.assertEqual(blocked["default:1"]["mass_drop_recovery"]["stage"], "quiet")
        self.assertEqual(blocked["default:1"]["mass_drop_recovery"]["quiet_until"], quiet_until.isoformat())
        self.assertEqual(center._compute_running_loop_sleep_seconds((), now), 25)
        await center.launch_node(1)
        self.assertTrue(center.nodes["default:1"].status)

    async def test_ramp_enforces_ten_second_spacing_and_records_regular_success(self) -> None:
        center = await self._center()
        now = datetime.now()
        recovery = CoreMassDropRecovery(
            quiet_until=now - timedelta(seconds=1), ramp_until=now + timedelta(seconds=179),
        )
        center._core_mass_drop_recovery["default"] = recovery
        windows = center.get_active_windows(now)
        await center.launch(windows)
        self.assertTrue(center.nodes["default:1"].status)
        self.assertIsNotNone(recovery.last_launch_at)
        self.assertIsNone(center._select_next_launch_candidate(windows))
        preview_now = recovery.last_launch_at + timedelta(seconds=5)
        blocked = {item["node_key"]: item for item in center.preview_scheduler(preview_now)["blocked_nodes"]}
        self.assertEqual(blocked["default:2"]["reason"], "core_mass_drop_ramp")
        self.assertEqual(blocked["default:2"]["mass_drop_recovery"]["stage"], "ramp")
        self.assertEqual(center._compute_running_loop_sleep_seconds((), preview_now), 5)
        recovery.last_launch_at = datetime.now() - timedelta(seconds=11)
        self.assertIsNotNone(center._select_next_launch_candidate(windows))

    async def test_node_becoming_idle_between_samples_waits_for_quiet_to_end(self):
        center = await self._center(count=11, slots=11)
        self.enterContext(fast_node_sleep())
        start = today_at_noon()
        windows = center.get_active_windows(start)
        for node in center.nodes.values():
            node.status = True
            node.start_times = (start - timedelta(minutes=3)).timestamp()
            node.death_time = start + timedelta(minutes=10)
            node.run_source = "scheduler"
        late = center.nodes["default:11"]
        # 第 11 台已不在运行列表，但第一轮仍有进程，第二轮才退净。
        sample = AsyncMock(side_effect=[([], [11]), ([], []), ([], [])])
        with (patch.object(center.commands, "get_admission_sample", sample, create=True),
              patch("ldplayer2_core.task_center.datetime", frozen_datetime(start))):
            await center.status_check(windows)
        self.assertEqual({key for key, node in center.nodes.items() if node.status}, {late.key})
        self.assertEqual(center.commands.calls, [])
        self.assertEqual(sample.await_count, 2)
        before = start + timedelta(seconds=24)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(before)):
            await center.status_check(windows)
        self.assertEqual(center.commands.calls, [])
        self.assertEqual(late.relaunch_count, 0)
        self.assertEqual(center._compute_running_loop_sleep_seconds(windows, before), 1)
        due = start + timedelta(seconds=25)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(due)):
            await center.status_check(windows)
        self.assertEqual(center.commands.running, {("default", 11)})
        self.assertEqual(late.relaunch_count, 1)

    async def test_ramp_shares_dispatch_interval_between_relaunch_and_regular_launch(self):
        center = await self._center(count=3, slots=3)
        start = today_at_noon()
        windows = center.get_active_windows(start)
        center._core_mass_drop_recovery["default"] = CoreMassDropRecovery(start, start + timedelta(seconds=180))
        node = center.nodes["default:1"]
        node.status = True
        node.death_time = start + timedelta(minutes=10)
        node.run_source = "scheduler"
        preparing, dispatched = asyncio.Event(), asyncio.Event()
        launch_vm = center.commands.launch

        async def prepare_relaunch(_seconds):
            preparing.set()
            await dispatched.wait()

        async def launch(index, core_id=None):
            await launch_vm(index, core_id)
            if index == 2:
                # 常规启动已派发但尚未回执，此时让补拉执行最后一次准入复验。
                dispatched.set()
                await sweep

        with (patch("ldplayer2_core.task_center.datetime", frozen_datetime(start)),
              patch("ldplayer2_core.node._node_sleep", new=prepare_relaunch),
              patch.object(center.commands, "launch", new=launch)):
            async with asyncio.timeout(5):
                sweep = asyncio.create_task(center.status_check(windows))
                await preparing.wait()
                await center.launch(windows)
                await sweep
        self.assertEqual(center.commands.running, {("default", 2)})
        self.assertEqual(node.relaunch_count, 0)
        for seconds, expected in ((9, [2]), (10, [2, 1]), (19, [2, 1]), (20, [2, 1, 3])):
            now = start + timedelta(seconds=seconds)
            with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)), fast_node_sleep():
                await center.status_check(windows)
                await center.launch(windows)
            self.assertEqual([index for action, _, index in center.commands.calls if action == "launch"], expected)
        self.assertEqual(node.relaunch_count, 1)

    async def test_confirmation_requires_two_idle_samples_and_does_not_reset_quiet(self):
        center = await self._center(count=5, slots=5)
        for node in center.nodes.values():
            node.status = True
        now = datetime.now()
        samples = await center._running_indexes_by_core()
        center.commands.running.add(("default", 1))
        self.assertFalse(await center._detect_mass_drop_cores(samples, now))
        self.assertFalse(center._core_mass_drop_recovery)
        center.commands.running.clear()
        recorded = []
        center.operational_event_recorder = lambda **event: recorded.append(event)
        for offset in (0, 3):
            samples = await center._running_indexes_by_core()
            dropped = await center._detect_mass_drop_cores(samples, now + timedelta(seconds=offset))
            self.assertEqual(dropped, set(center.nodes))
        recovery = center._core_mass_drop_recovery["default"]
        self.assertEqual(len(recorded), 1)
        self.assertTrue(recorded[0]["payload"]["occurred_at_utc"].endswith("Z"))
        self.assertIsNone(recorded[0]["payload"]["crash_summary"])
        self.assertGreaterEqual(recovery.quiet_until, now + timedelta(seconds=25))
        self.assertLessEqual(recovery.quiet_until, datetime.now() + timedelta(seconds=25))
        self.assertEqual(recovery.ramp_until, recovery.quiet_until + timedelta(seconds=180))
        self.assertIsNone(recovery.last_launch_at)

    async def test_queued_intercepts_remain_in_mass_drop_detection_and_recovery(self):
        center = await self._center(count=30, slots=30)
        start = today_at_noon()
        for node in center.nodes.values():
            node.status = True
            node.start_times = (start - timedelta(minutes=5)).timestamp()
        center.commands.running = {("default", index) for index in range(26, 31)}
        for index in range(1, 26):
            center.admission.set_intercept(f"default:{index}", ready=False)
        recorded = []
        center.operational_event_recorder = lambda **event: recorded.append(event)

        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(start)):
            samples = await center._running_indexes_by_core()
            self.assertEqual(await center._detect_mass_drop_cores(samples, start),
                             {f"default:{index}" for index in range(1, 26)})
            self.assertEqual(await center._detect_mass_drop_cores(samples, start + timedelta(seconds=3)),
                             {f"default:{index}" for index in range(1, 26)})

        self.assertEqual([event["action"] for event in recorded], ["core_mass_drop_detected"])
        self.assertEqual(recorded[0]["payload"]["suddenly_missing"], 25)
        recovery = center._core_mass_drop_recovery["default"]
        self.assertEqual(recovery.quiet_until, start + timedelta(seconds=25))
        self.assertEqual(recovery.ramp_until, start + timedelta(seconds=205))
        self.assertEqual([call[0] for call in center.commands.calls if call[0] == "launch"], [])

        for index in range(1, 26):
            center.nodes[f"default:{index}"].status = False
            center.admission.set_intercept(f"default:{index}", False)
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(start + timedelta(seconds=4))):
            await center.launch(center.get_active_windows(start + timedelta(seconds=4)))
            self.assertFalse(await center._detect_mass_drop_cores(await center._running_indexes_by_core(),
                                                                  start + timedelta(seconds=4)))
        self.assertFalse(any(call[0] == "launch" for call in center.commands.calls))
        self.assertEqual(len(recorded), 1)

    async def test_mass_drop_still_excludes_claimed_and_host_draining_targets(self):
        for case in ("claimed", "host_draining"):
            with self.subTest(case=case):
                center = await self._center(count=10, slots=10)
                for node in center.nodes.values():
                    node.status = True
                center.commands.running = {("default", index) for index in range(6, 11)}
                if case == "claimed":
                    center.admission.restore_node_online("default:1")
                else:
                    center.admission.register_host_exclusive("default")
                recorded = []
                center.operational_event_recorder = lambda **event: recorded.append(event)
                samples = await center._running_indexes_by_core()
                await center._detect_mass_drop_cores(samples, datetime.now())
                self.assertFalse(recorded)

    async def test_mass_drop_threshold_grace_and_sample_trust_controls_remain(self):
        cases = ((4, 4, "threshold"), (20, 5, "ratio"), (10, 5, "grace"),
                 (10, 5, "one_round"), (10, 5, "untrusted"))
        for count, missing, case in cases:
            with self.subTest(case=case):
                center = await self._center(count=count, slots=count)
                start = today_at_noon()
                for node in center.nodes.values():
                    node.status = True
                    node.start_times = (start - timedelta(minutes=5)).timestamp()
                missing_ids = set(range(1, missing + 1))
                center.commands.running = {("default", index) for index in set(range(1, count + 1)) - missing_ids}
                if case == "grace":
                    for index in missing_ids:
                        center.nodes[f"default:{index}"].start_times = start.timestamp()
                samples = await center._running_indexes_by_core()
                recorded = []
                center.operational_event_recorder = lambda **event: recorded.append(event)
                with patch("ldplayer2_core.task_center.datetime", frozen_datetime(start)):
                    if case == "one_round":
                        center.commands.running.add(("default", 1))
                    if case == "untrusted":
                        with patch.object(center.admission, "confirm_sampled_idle", return_value=False):
                            await center._detect_mass_drop_cores(samples, start)
                    else:
                        await center._detect_mass_drop_cores(samples, start)
                self.assertFalse(recorded)

    async def test_same_core_waits_but_other_core_can_launch_immediately(self):
        center = await self._center(slots=2, other_core=True)
        now = datetime.now()
        center._core_mass_drop_recovery["default"] = CoreMassDropRecovery(
            quiet_until=now - timedelta(seconds=2), ramp_until=now + timedelta(seconds=178),
        )
        await center.launch(center.get_active_windows())
        self.assertEqual(center.commands.running, {("default", 1), ("other", 1)})

    async def test_full_recovery_returns_to_main_loop_for_other_core_inspections_and_actions(self):
        center = await self._center(count=32, slots=33, other_core=True)
        center.commands.paths = center.commands.config.paths
        start = today_at_noon()
        elapsed = 0

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(start.timestamp() + elapsed, tz)

        for node in center.nodes.values():
            node.status = True
            if node.core_id == "other" or node.node_id > 18:
                center.commands.running.add((node.core_id, node.node_id))
        other = center.nodes["other:1"]
        other.run_require_success = True
        other.last_inspection_attempt_at = start - timedelta(seconds=16)
        other.run_action_epoch_started_at = start
        other.run_active_tasks = [{"id": "check", "start_after_seconds": 45, "steps": [
            {"type": "tap", "x": 1, "y": 2}, {"type": "wait", "seconds": 110}, {"type": "tap", "x": 3, "y": 4},
        ]}]
        launches, inspections, batches = [], [], []
        launch_batch = center.launch
        launch_vm = center.commands.launch

        async def batch(windows):
            before = elapsed
            result = await launch_batch(windows)
            batches.append(elapsed - before)
            return result

        async def launch(index, core_id=None):
            launches.append(elapsed)
            await launch_vm(index, core_id)

        async def inspect(*args, core_id, **kwargs):
            if core_id == "other":
                inspections.append(elapsed)
            return {"moved": True, "frame_valid": True, "actions": []}

        async def advance(delay):
            nonlocal elapsed
            if elapsed >= 205 or len(batches) > 60:
                center.stop_requested = True
            else:
                elapsed += delay
            return False

        center.launch = batch
        center.commands.launch = launch
        center.commands.screenshot_inspect = inspect
        center._sleep = advance
        with (patch("ldplayer2_core.task_center.datetime", Clock), patch("ldplayer2_core.node.datetime", Clock),
              patch("ldplayer2_core.task_center.random_time", return_value=1)):
            await center.running(center.get_active_windows(), reset_on_entry=False)
        self.assertEqual(launches, list(range(25, 205, 10)))
        self.assertEqual(max(batches), 1)
        self.assertLessEqual(len(batches), 60)
        self.assertEqual(inspections, [44, 104, 164])
        self.assertEqual([r["finished_at"] for r in other.run_active_task_results.values() if r["status"] == "success"],
                         [(start + timedelta(seconds=n)).isoformat() for n in (45, 155)])
        self.assertEqual(elapsed, 205)
        self.assertNotIn("default", center._core_mass_drop_recovery)

    async def test_consecutive_distinct_waves_refresh_recovery_and_schedule_new_diagnosis(self):
        center = await self._center(count=32, slots=32)
        for node in center.nodes.values():
            node.status = True
        connection = object()
        registry = SimpleNamespace(is_current_connection=lambda conn: conn is connection,
                                   request=AsyncMock(return_value={"ok": True, "items": []}))
        collector = NativeCrashCollector(registry, None, None)
        self.addAsyncCleanup(collector.close)
        drops = []

        def record(**event):
            if event["action"] == "core_mass_drop_detected":
                drops.append(event)
                collector.schedule_event(dict(event, id=len(drops)), connection)

        center.operational_event_recorder = record
        for offset, first in ((0, 1), (7, 11)):
            now = today_at_noon() + timedelta(seconds=offset)
            center.commands.running = {("default", i) for i in range(first + 10, 33)}
            with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                await center.status_check(center.get_active_windows())
            await asyncio.gather(*tuple(collector._tasks))
            self.assertEqual(len(drops), registry.request.await_count)
            self.assertEqual(set(drops[-1]["payload"]["node_keys"]), {f"default:{i}" for i in range(first, first + 10)})
            self.assertEqual(registry.request.await_args.args[2]["node_ids"], list(range(first, first + 5)))
            recovery = center._core_mass_drop_recovery["default"]
            self.assertEqual(recovery.quiet_until, now + timedelta(seconds=25))
            self.assertEqual(recovery.ramp_until, now + timedelta(seconds=205))
            self.assertEqual(sum(node.status for node in center.nodes.values()), 33 - first - 10)
        self.assertEqual(len(drops), 2)

    async def test_unreleased_wave_and_one_more_missing_node_do_not_restart_quiet(self):
        center = await self._center(count=32, slots=32)
        for node in center.nodes.values():
            node.status = True
        drops = []
        center.operational_event_recorder = lambda **event: drops.append(event)
        start = today_at_noon()
        for offset, missing in ((0, 10), (4, 10), (8, 11)):
            now = start + timedelta(seconds=offset)
            center.commands.running = {("default", i) for i in range(missing + 1, 33)}
            with patch("ldplayer2_core.task_center.datetime", frozen_datetime(now)):
                keys = await center._detect_mass_drop_cores(await center._running_indexes_by_core(), now)
            self.assertEqual(len(keys), missing)
            self.assertEqual(len(drops), 1)
            self.assertEqual(center._core_mass_drop_recovery["default"].quiet_until, start + timedelta(seconds=25))


if __name__ == "__main__":
    unittest.main()
