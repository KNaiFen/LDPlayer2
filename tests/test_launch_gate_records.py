from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.operation_records import GateBudget, LaunchGate, OperationRecords, RegularDrainTimeout
from ldplayer2_core.ops_executor import OpsExecutor
from ldplayer2_core.utils import CommandExecutionError
from run_core_agent import CoreAgent
from tests.test_core_agent_test_mode import test_config


ORIGINAL = b'{ "recordInfo": {"playOnBoot": true} }\r\n'


class LaunchGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "a" / "vms" / "operationRecords"
        self.directory.mkdir(parents=True)
        self.record = self.directory / "boot.record"
        self.record.write_bytes(ORIGINAL)
        self.records = OperationRecords(str(self.root / "a" / "ldconsole.exe"), self.root / "record_recovery.json")
        self.sample = {node: LDPlayerProcessRecord(node, str(node), False, None, None) for node in range(1, 7)}
        self.list2 = AsyncMock(side_effect=lambda: dict(self.sample))
        self.quit_node = AsyncMock()
        self.booted = AsyncMock(return_value=True)
        self.budget = GateBudget(drain=.05, observe=.02, stagger=.01, boot=.05, operation=.05,
                                 quit=.06, quit_retry=.02, group=.14, poll=.005, regular_turn=.04)
        self.gate = self.new_gate()

    def new_gate(self, **kwargs):
        return LaunchGate("a", self.records, self.root / "maintenance_instances.json", self.list2,
                          self.quit_node, self.booted, budget=self.budget, **kwargs)

    def test_documented_production_budgets(self):
        actual = GateBudget()
        self.assertEqual((actual.drain, actual.observe, actual.stagger, actual.boot, actual.operation,
                          actual.quit_retry, actual.quit, actual.group), (60, 4, 5, 90, 120, 15, 35, 330))
        self.assertEqual(actual.poll, 1.0)

    async def test_freeze_at_most_twelve_and_allow_a_regular_turn(self):
        with self.assertRaises(ValueError):
            await self.gate.enter("large", tuple(range(1, 14)))
        for idx in range(1, 13):
            self.sample.setdefault(idx, LDPlayerProcessRecord(idx, f"vm{idx}", False, None, None))
        await self.gate.enter("first", tuple(range(1, 13)))
        self.assertEqual(self.gate.members, tuple(range(1, 13)))
        self.assertFalse(self.gate.acquire_regular(13))
        self.assertTrue((await self.gate.recover(finishing=True))["ok"])
        next_group = asyncio.create_task(self.gate.enter("second", (1,)))
        await asyncio.sleep(.005)
        self.assertTrue(self.gate.acquire_regular(13))
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
        self.gate.release_regular(13)
        await next_group
        self.assertEqual(self.gate.members, (1,))
        await self.gate.recover(finishing=True)

    async def test_drain_timeout_withdraws_without_editing_records(self):
        self.gate.acquire_regular(1)
        task = asyncio.create_task(self.gate.enter("waiting", (2,)))
        await asyncio.sleep(.005)
        self.assertEqual(self.gate.state, "draining_regular")
        self.assertFalse(self.gate.acquire_regular(3))
        with self.assertRaises(RegularDrainTimeout):
            await task
        self.assertFalse(self.gate.pending)
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
        self.assertTrue(self.gate.acquire_regular(3))
        self.gate.release_regular(1)
        self.gate.release_regular(3)

    async def test_regular_permit_waits_for_continuous_boot_observation(self):
        self.gate.budget = replace(self.budget, drain=0.5)
        self.sample[1] = replace(self.sample[1], android_started=True, dnplayer_pid=42, vbox_pid=43)
        allowed, boot_observed = asyncio.Event(), asyncio.Event()

        async def booted(_node_id):
            if allowed.is_set():
                boot_observed.set()
                return True
            return False

        self.booted.side_effect = booted
        self.assertEqual(await self.gate.regular(1, AsyncMock(return_value="started")), "started")
        self.assertFalse(self.gate.acquire_regular(1))
        task = asyncio.create_task(self.gate.enter("ma", (2,)))
        await asyncio.sleep(0)
        self.assertEqual(self.gate.state, "draining_regular")
        allowed.set()
        await asyncio.wait_for(boot_observed.wait(), 0.5)
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
        await task
        self.assertEqual(self.gate.state, "holding_maintenance")
        await self.gate.recover(finishing=True)

    async def test_timed_out_launch_retains_maintenance_exclusion_and_accepts_reboot(self):
        self.sample[1] = replace(self.sample[1], vbox_pid=42)
        self.assertEqual(await self.gate.regular(1, AsyncMock(return_value="started")), "started")
        await self._assert_reboot_takes_over_timed_out_watch()

    async def test_explicit_timeout_hands_off_only_a_watched_regular_and_keeps_drain_locked(self):
        self.budget = replace(self.budget, boot=90)
        self.gate = self.new_gate()
        self.assertFalse(self.gate.mark_regular_timed_out(1))
        self.assertTrue(self.gate.acquire_regular(1))
        self.assertFalse(self.gate.mark_regular_timed_out(1))
        self.gate.release_regular(1)
        self.sample[1] = replace(self.sample[1], vbox_pid=42)
        await self.gate.regular(1, AsyncMock())
        self.assertTrue(self.gate.mark_regular_timed_out(1))
        await self._assert_reboot_takes_over_timed_out_watch()

    async def test_reboot_failure_before_stop_can_be_retried_after_observation_timeout(self):
        self.sample[1] = replace(self.sample[1], android_started=True, vbox_pid=42)
        with self.assertRaisesRegex(CommandExecutionError, "shutdown failed"):
            await self.gate.regular(1, AsyncMock(side_effect=CommandExecutionError("shutdown failed")), reboot=True)
        await self._assert_reboot_takes_over_timed_out_watch()

    async def _assert_reboot_takes_over_timed_out_watch(self):
        self.addAsyncCleanup(self._cancel_regular_watchers)
        async with asyncio.timeout(2):
            while 1 not in self.gate._timed_out_regular:
                await asyncio.sleep(.005)
        old_watch = self.gate._regular_watchers[1]
        maintenance = asyncio.create_task(self.gate.enter("blocked", (2,)))
        await asyncio.sleep(0)
        reboot = AsyncMock(return_value="rebooted")
        self.assertEqual((await self.gate.regular(1, reboot, reboot=True))["error_code"], "launch_gate_busy")
        reboot.assert_not_awaited()
        with self.assertRaises(RegularDrainTimeout):
            await maintenance
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
        self.assertEqual((await self.gate.regular(1, AsyncMock()))["error_code"], "launch_gate_busy")
        self.assertEqual(await self.gate.regular(1, reboot, reboot=True), "rebooted")
        with self.assertRaises(asyncio.CancelledError):
            await old_watch
        self.assertIn(1, self.gate._regular)
        self.sample[1] = replace(self.sample[1], android_started=True, vbox_pid=43)
        await self.gate.enter("after-boot", (2,))
        self.assertFalse(self.gate._regular_watchers)
        self.assertFalse(self.gate._timed_out_regular)
        await self.gate.recover(finishing=True)

    async def _cancel_regular_watchers(self):
        tasks = tuple(self.gate._watchers)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_group_expiry_and_one_remaining_process_prevent_restoration(self):
        self.budget = replace(self.budget, group=.025)
        self.gate = self.new_gate()
        await self.gate.enter("expired", (1, 2))
        self.gate.mark_launch(1)
        self.sample[1] = replace(self.sample[1], vbox_pid=43)
        await asyncio.sleep(.03)
        with self.assertRaises(TimeoutError):
            self.gate.mark_launch(2)
        failed = await self.gate.recover(finishing=True)
        self.assertTrue(failed["recovery_required"])
        self.assertEqual(self.gate.state, "conflict")
        self.assertEqual(self.quit_node.await_count, 2)
        self.assertNotEqual(self.record.read_bytes(), ORIGINAL)
        self.sample[1] = replace(self.sample[1], vbox_pid=None)
        self.assertTrue((await self.gate.recover())["recovered"])
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
        self.assertFalse(self.gate.pending)

    async def test_recovery_waits_for_recent_launch_to_materialize_before_restoring(self):
        async def retire(node):
            self.assertNotEqual(self.record.read_bytes(), ORIGINAL)
            self.sample[node] = replace(self.sample[node], vbox_pid=None)

        retire_node = AsyncMock(side_effect=retire)
        self.gate = self.new_gate(retire=retire_node)
        await self.gate.enter("launch-interrupted", (1,))
        self.gate.mark_launch(1)

        async def materialize(_delay):
            self.sample[1] = replace(self.sample[1], vbox_pid=43)

        with patch("ldplayer2_core.operation_records.asyncio.sleep", side_effect=materialize):
            self.assertTrue((await self.gate.recover(finishing=True))["recovered"])
        self.assertEqual(retire_node.await_count, 2)
        self.assertEqual(self.record.read_bytes(), ORIGINAL)

    async def test_core_quit_releases_unobserved_start_before_maintenance_drain_timeout(self):
        agent = CoreAgent(test_config(), config_path=self.root / "core_agent.json")
        self.addCleanup(agent.close)
        agent.commands = SimpleNamespace(quit=AsyncMock(return_value="quit"))
        agent.ops = SimpleNamespace(gate=self.gate, host_locked=False)
        self.gate.budget = replace(self.budget, boot=1)
        await self.gate.regular(1, AsyncMock())
        self.assertEqual(await agent._handle_command("quit", {"node_id": 1}), {"output": "quit"})
        await self.gate.enter("after-quit", (1,))
        self.assertTrue((await self.gate.recover(finishing=True))["ok"])

    async def test_third_party_edit_blocks_only_this_installation(self):
        await self.gate.enter("change", (1,))
        self.record.write_bytes(b"external")
        self.assertFalse((await self.gate.recover(finishing=True))["ok"])
        self.assertEqual(self.record.read_bytes(), b"external")
        other = LaunchGate("a", OperationRecords(str(self.root / "b" / "ldconsole.exe"), self.root / "b.json"),
                           self.root / "b-retirement.json", self.list2, self.quit_node, self.booted)
        self.assertFalse(self.gate.acquire_regular(2))
        self.assertTrue(other.acquire_regular(2))
        other.release_regular(2)

    async def test_restart_requires_explicit_recovery_and_retires_the_frozen_members(self):
        await self.gate.enter("crash", (1, 2))
        self.gate.mark_launch(1)
        self.sample[1] = replace(self.sample[1], dnplayer_pid=42)
        restarted = self.new_gate()
        self.assertEqual(restarted.state, "conflict")
        self.assertFalse(restarted.acquire_regular(3))
        self.assertFalse((await restarted.recover("records"))["ok"])

        async def quit_node(node):
            self.sample[node] = replace(self.sample[node], dnplayer_pid=None)

        self.quit_node.side_effect = quit_node
        self.assertTrue((await restarted.recover())["recovered"])
        self.quit_node.assert_awaited_once_with(1)
        self.assertEqual(self.record.read_bytes(), ORIGINAL)

    async def test_core_rejects_launch_and_reboot_immediately_while_quit_still_dispatches(self):
        agent = CoreAgent(test_config(), config_path=self.root / "core_agent.json")
        agent.commands = SimpleNamespace(paths=test_config().paths, quit=AsyncMock(return_value="quit"))
        agent.ops.gate.state = "conflict"
        watchers = tuple(asyncio.create_task(asyncio.Event().wait()) for _ in range(2))
        agent._boot_flow_tasks[1], agent._signal_watch_tasks[1] = watchers
        async def cleanup():
            agent.close()
            await asyncio.gather(*watchers, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        launch = await asyncio.wait_for(agent._handle_command("launch", {"node_id": 1}), .15)
        reboot = await asyncio.wait_for(agent._handle_command("reboot", {"node_id": 1}), .15)
        self.assertEqual((launch["error_code"], reboot["error_code"]), ("launch_gate_busy", "launch_gate_busy"))
        self.assertTrue(all(not task.done() and not task.cancelling() for task in watchers))
        self.assertEqual(await agent._handle_command("quit", {"node_id": 1}), {"output": "quit"})
        agent.close()

    async def test_executor_staggers_frozen_group_and_stops_new_actions_at_budget(self):
        paths = SimpleNamespace(ldconsole=str(self.root / "a" / "ldconsole.exe"))
        runner = AsyncMock(return_value="\n".join(f"{n},vm,0,0,0,-1,-1" for n in range(1, 5)))
        executor = OpsExecutor("a", self.root / "ops", SimpleNamespace(paths=paths), run=runner,
                               budget=replace(self.budget, quit=.08, group=.55, stagger=.20))
        called = []

        async def handler(entry, params, gate):
            called.append((entry["target"], asyncio.get_running_loop().time()))
            await asyncio.sleep(2)
            return {"ok": True}

        executor.handlers["noop_node"] = handler
        await executor.command("ops_begin", {"job_id": "j", "item_id": "1", "attempt": 1,
                                            "target": 1, "kind": "noop_node", "mode": "node_online",
                                            "params": {"_group": [{"item_id": str(node), "attempt": 1, "target": node}
                                                                  for node in (2, 3, 4)]}})
        await asyncio.gather(*executor._active)
        self.assertEqual([node for node, _ in called[:2]], [1, 2])
        self.assertNotIn(4, [node for node, _ in called])
        self.assertGreaterEqual(called[1][1] - called[0][1], .10)
        self.assertEqual({event["state"] for event in executor.events()}, {"failed"})
        self.assertEqual(self.record.read_bytes(), ORIGINAL)
