import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import api
from backend import ops_api
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.config import CoreOpsConfig, PerformanceModeConfig
from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.diagnostics import Redactor
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.ld5_headless import save_state
from ldplayer2_core.ops_kit import FLEET, HeadlessIdentityError
from ldplayer2_core.ops_executor import OpsExecutor
from ldplayer2_core.remote_commands import RemoteCommandAPI, RemoteCoreRegistry
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.utils import CommandExecutionError
from run_core_agent import CoreAgent
from tests.helpers import make_config
from tests.test_core_agent_test_mode import test_config, test_paths
from tests.test_settings_transaction import config_to_raw


class LD5RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.kit = AsyncMock()
        self.kit.work = self.kit.install = self.work
        self.run = AsyncMock(return_value="")
        self.runtime = LD5Runtime(test_paths, CoreOpsConfig, lambda: self.kit, run=self.run)
        self.active = LDPlayerProcessRecord(0, "vm0", True, 2, 3)
        self.idle = LDPlayerProcessRecord(0, "vm0", False, None, None)

    async def test_empty_sample_retries_once_under_the_shared_list2_lock(self):
        commands = object.__new__(LDPlayerCommandAPI)
        commands.paths = test_paths()
        good = "0,vm0,0,0,1,2,3"
        calls = []

        async def runtime_run(*args, **kwargs):
            calls.append("runtime")
            return "" if len(calls) == 1 else good

        async def admission_run(*args, **kwargs):
            calls.append("admission")
            return good

        self.runtime.run = runtime_run
        with patch("ldplayer2_core.safe_command_api.async_run_exec", side_effect=admission_run):
            runtime, admission = await asyncio.gather(self.runtime.list2(), commands.get_admission_sample())
        self.assertEqual(calls, ["runtime", "runtime", "admission"])
        self.assertEqual(runtime, {0: self.active})
        self.assertEqual(admission, ([0], [0]))
        with patch("ldplayer2_core.safe_command_api.async_run_exec", return_value="") as run:
            with self.assertRaisesRegex(ValueError, "empty LDPlayer list2 output"):
                await commands.get_admission_sample()
            self.assertEqual(run.await_count, 2)

    async def test_adb_restart_uses_the_configured_executable(self):
        commands = object.__new__(LDPlayerCommandAPI)
        adb = r"C:\Test ADB\adb.exe"
        commands.paths = SimpleNamespace(adb=f'"{adb}"')
        with patch("ldplayer2_core.safe_command_api.async_run_exec") as run:
            await commands.adb_restart()
        run.assert_awaited_once_with((adb, "kill-server"), timeout=10)

    async def test_runtime_start_does_not_pass_host_shm_flag_to_older_read_only_toolkits(self):
        mode = PerformanceModeConfig(enabled=True)
        owner = {"pid": 17, "startTicks": 44}
        self.kit.invoke.return_value = {"ok": True, "data": {"ServicePid": 17}}
        self.kit.status.return_value = {"verified_runtime_mode": "vulkan", "service_owner_record": owner}

        await self.runtime._start(self.kit, mode)

        self.assertNotIn("-HostShmCapture", self.kit.invoke.await_args.args)
        self.assertNotIn("-HiddenActiveFps", self.kit.invoke.await_args.args)
        self.assertNotIn("-HiddenIdleFps", self.kit.invoke.await_args.args)
        self.assertNotIn("-HiddenIdleDelayMs", self.kit.invoke.await_args.args)
        self.kit.invoke.reset_mock()
        mode = PerformanceModeConfig(enabled=True, hidden_active_fps=30, hidden_idle_fps=5,
                                     hidden_idle_delay_ms=1200)
        await self.runtime._start(self.kit, mode)
        args = self.kit.invoke.await_args.args
        self.assertEqual(args[args.index("-SkipMinimizedPresent"):args.index("-SkipMinimizedPresent") + 2],
                         ("-SkipMinimizedPresent", "1"))
        self.assertEqual(args[args.index("-HiddenActiveFps"):args.index("-HiddenActiveFps") + 6],
                         ("-HiddenActiveFps", "30", "-HiddenIdleFps", "5", "-HiddenIdleDelayMs", "1200"))

    async def test_prepare_launch_handles_exiting_idle_isolated_service_transition(self):
        from ldplayer2_core.ops_kit import STOCK
        mode = PerformanceModeConfig(enabled=True)
        self.kit.root = self.work / "bundle"
        probe = {"features": {"runtime_vulkan": {"available": True}}, "active_service": None,
                 "running_instances": [], "verified_runtime_mode": "conflict"}
        self.runtime.list2 = AsyncMock(return_value={0: self.idle})
        self.runtime._start = AsyncMock(return_value={"verified_runtime_mode": "vulkan"})

        # Case 1: Idle isolated LdVBoxSVC finished exiting between Status and processes() check
        self.kit.status.return_value = {"verified_runtime_mode": "conflict", "Instances": [], "ServicePids": [18024]}
        self.runtime.processes = AsyncMock(return_value=[])
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode, probe=probe))
        self.runtime._start.assert_awaited_once_with(self.kit, mode)

        # Case 2: Exiting isolated SVC coexisted briefly with idle stock SVC; after isolated exits, release stock
        self.runtime._start.reset_mock()
        isolated_svc = {"name": "LdVBoxSVC.exe", "pid": 18024, "path": str(self.kit.root / "runtime" / "LdVBoxSVC.exe")}
        stock_svc = {"name": "LdVBoxSVC.exe", "pid": 9999, "path": str(STOCK / "LdVBoxSVC.exe")}
        self.runtime.processes = AsyncMock(side_effect=[[isolated_svc, stock_svc], [stock_svc], [stock_svc]])
        self.runtime.wait_idle_service = AsyncMock(side_effect=[True, False])
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode, probe=probe))
        self.runtime._start.assert_awaited_once_with(self.kit, mode, release_idle_stock=True)

        # Case 3: Real VM process still running must fail closed
        self.runtime._start.reset_mock()
        self.runtime.processes = AsyncMock(return_value=[
            {"name": "dnplayer.exe", "pid": 4242, "path": str(self.work / "dnplayer.exe")},
        ])
        with self.assertRaisesRegex(ValueError, "拒绝混跑 Vulkan"):
            await self.runtime._prepare_launch(self.kit, mode, probe=probe)
        self.runtime._start.assert_not_awaited()

        # Case 4: Idle vulkan SVC right after previous batch exit waits for auto-exit then starts fresh SVC
        self.runtime._start.reset_mock()
        owner = {"pid": 18024, "startTicks": 99}
        (self.kit.work / "runtime-options.json").write_text(
            json.dumps({"owner": owner, "mode": asdict(mode)}), encoding="utf-8",
        )
        self.runtime._last_vm_exit_at = monotonic()
        self.kit.status.return_value = {
            "verified_runtime_mode": "vulkan", "Instances": [], "ServicePids": [18024],
            "service_owner_record": owner,
        }
        self.runtime.wait_idle_service = AsyncMock(return_value=True)
        self.runtime.processes = AsyncMock(return_value=[])
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode, probe=probe))
        self.runtime.wait_idle_service.assert_awaited_once_with(self.kit, stock=False, timeout=8)
        self.runtime._start.assert_awaited_once_with(self.kit, mode)

    async def test_prepare_launch_rejects_failed_headless_identity_before_stock_fallback(self):
        mode = PerformanceModeConfig(enabled=True)
        probe = {"headless_identity_failed": True,
                 "features": {"runtime_vulkan": {"available": False, "reason": "identity unresolved"}},
                 "active_service": None, "running_instances": []}
        self.runtime.processes = AsyncMock(return_value=[])
        self.runtime._start = AsyncMock()
        with self.assertRaisesRegex(HeadlessIdentityError, "identity unresolved"):
            await self.runtime._prepare_launch(self.kit, mode, probe=probe)
        self.runtime.processes.assert_not_awaited()
        self.runtime._start.assert_not_awaited()

    async def test_warm_verified_vulkan_fast_path_reuses_probe_status_and_invalidates_safely(self):
        mode = PerformanceModeConfig(enabled=True, hidden_active_fps=12, hidden_idle_fps=6)
        root = self.work / "bundle"
        (root / "runtime").mkdir(parents=True)
        manifest_path = root / "bundle-manifest.json"
        manifest_path.write_text('{"bundle_version":"2026.12.7"}', encoding="utf-8")
        self.kit.root = root
        owner = {"pid": 5500, "startTicks": 987654321}
        (self.kit.work / "runtime-options.json").write_text(
            json.dumps({"owner": owner, "mode": asdict(mode)}), encoding="utf-8",
        )
        status_snapshot = {
            "verified_runtime_mode": "vulkan",
            "Instances": [{"Index": 1, "Com": "Isolated", "Backend": "Vulkan"}],
            "ServicePids": [5500],
            "service_owner_record": owner,
        }
        self.kit._last_status = status_snapshot
        (root / "bin").mkdir(parents=True)
        save_state(self.work, {
            "index": 0, "vm_uuid": "uuid", "vm_name": "leidian0", "vbox_path": "vbox",
            "stop_file": "stop", "broker_config_path": "broker", "adb_port": 5555,
            "headless_pid": 5601, "headless_start_ticks": 111,
            "broker_pid": 5602, "broker_start_ticks": 112, "install_dir": str(self.work),
        })
        self.runtime.list2 = AsyncMock(return_value={
            0: LDPlayerProcessRecord(0, "leidian0", True, None, 5601),
        })
        probe = {
            "features": {"runtime_vulkan": {"available": True}, "headless_broker": {"available": True}},
            "active_service": {"pid": 5500},
            "running_instances": [{"node_id": 1}],
            "verified_runtime_mode": "vulkan",
        }

        # 1. _prepare_launch reuses kit._last_status from probe without invoking kit.status() a second time
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode, probe=probe))
        self.kit.status.assert_not_awaited()

        # 2. Warm fast path succeeds when the exact owned SVC + runtime Headless VM are alive
        svc_proc = {
            "name": "LdVBoxSVC.exe", "pid": 5500, "start_ticks": 987654321,
            "path": str(root / "runtime" / "LdVBoxSVC.exe"),
        }
        vm_proc = {
            "name": "LdVBoxHeadless.exe", "pid": 5601, "start_ticks": 111,
            "path": str(root / "runtime" / "LdVBoxHeadless.exe"),
        }
        broker_proc = {
            "name": "ld5_headless_broker.exe", "pid": 5602, "start_ticks": 112,
            "path": str(root / "bin" / "ld5_headless_broker.exe"),
        }
        self.runtime.processes = AsyncMock(return_value=[svc_proc, vm_proc, broker_proc])
        self.assertTrue(await self.runtime._try_fast_verified_vulkan(self.kit, mode, require_headless=True))
        # Changing only tune_running / affinity_mode still keeps warm fast path valid
        self.assertTrue(await self.runtime._try_fast_verified_vulkan(
            self.kit, replace(mode, tune_running=True, affinity_mode="ccd"), require_headless=True,
        ))

        # 3. 0 active VMs must fall back to full probe (idle SVC ~5s exit cliff protection)
        self.runtime.processes = AsyncMock(return_value=[svc_proc])
        self.assertFalse(await self.runtime._try_fast_verified_vulkan(self.kit, mode, require_headless=True))

        # 4. Foreign LdVBoxHeadless.exe invalidates fast path immediately
        self.runtime.processes = AsyncMock(return_value=[
            svc_proc,
            {"name": "LdVBoxHeadless.exe", "pid": 7777, "start_ticks": 222, "path": r"C:\Program Files\ldplayerbox\LdVBoxHeadless.exe"},
        ])
        self.assertFalse(await self.runtime._try_fast_verified_vulkan(self.kit, mode, require_headless=True))
        self.assertIsNone(self.runtime._verified_vulkan)

        # 5. Bundle manifest update or SVC PID change invalidates fast path
        self.runtime._record_verified_vulkan(self.kit, mode, status_snapshot, headless_available=True)
        manifest_path.write_text('{"bundle_version":"2026.12.8","changed":true}', encoding="utf-8")
        self.runtime.processes = AsyncMock(return_value=[svc_proc, vm_proc, broker_proc])
        self.assertFalse(await self.runtime._try_fast_verified_vulkan(self.kit, mode, require_headless=True))
        self.assertIsNone(self.runtime._verified_vulkan)

    async def test_guest_trim_audit_waits_for_android_boot_and_adb_registration(self):
        machine = self.work / "vms" / "leidian0" / "leidian.vbox"
        machine.parent.mkdir(parents=True)
        machine.write_text('<VirtualBox><Machine uuid="test-uuid"/></VirtualBox>', encoding="utf-8")
        self.kit.invoke.return_value = {"ok": True}
        self.runtime.launch = AsyncMock()
        self.runtime.list2 = AsyncMock(side_effect=[{0: self.idle}, {0: self.active}])
        executor = OpsExecutor("a", self.work, SimpleNamespace(paths=test_paths()), run=self.run, runtime=self.runtime)
        gate = SimpleNamespace(
            budget=SimpleNamespace(boot=1), mark_launch=Mock(),
            booted=AsyncMock(side_effect=[CommandExecutionError("not ready", signed_return_code=-1), True]),
        )
        serial = "127.0.0.1:5555"
        self.run.side_effect = ["", "already connected", f"{serial}\toffline", "", "connected", f"{serial}\tdevice"]
        with patch("ldplayer2_core.ops_executor.asyncio.sleep", new=AsyncMock()):
            reply = await executor._guest_trim({"target": 0}, {"action": "audit", "tier": 1}, gate)
        self.assertEqual(reply, {"ok": True})
        self.assertEqual([call.kwargs for call in self.runtime.list2.await_args_list], [{}, {}])
        self.assertEqual(gate.booted.await_count, 2)
        self.assertEqual([call.args[0][1:] for call in self.run.await_args_list], [
            ["start-server"],
            ["-H", "127.0.0.1", "-P", "5037", "connect", serial],
            ["-H", "127.0.0.1", "-P", "5037", "devices"],
            ["-H", "127.0.0.1", "-P", "5037", "disconnect", serial],
            ["-H", "127.0.0.1", "-P", "5037", "connect", serial],
            ["-H", "127.0.0.1", "-P", "5037", "devices"],
        ])
        self.kit.invoke.assert_awaited_once()

    async def test_shutdown_retries_once_and_confirms_both_processes(self):
        self.runtime.list2 = AsyncMock(side_effect=[{0: self.active}, {0: self.active}, {0: self.active}, {0: self.idle}])
        self.runtime.processes = AsyncMock(return_value=[])
        loop = asyncio.get_running_loop()
        base = loop.time() - monotonic()
        offset = 0

        async def advance(_seconds):
            nonlocal offset
            offset += 15

        with (patch.object(loop, "time", side_effect=lambda: monotonic() + base + offset),
              patch("ldplayer2_core.ld5_runtime.asyncio.sleep", side_effect=advance)):
            await self.runtime.shutdown(0)
        argv = [call.args[0][1:] for call in self.run.await_args_list]
        self.assertEqual(argv, [["-s", "127.0.0.1:5555", "shell", "sync; setprop sys.powerctl shutdown"],
                                ["quit", "--index", "0"], ["quit", "--index", "0"]])
        self.assertEqual(self.run.await_args_list[0].kwargs["timeout"], 5)
        self.runtime.processes.assert_awaited_once()

    async def test_hide_during_maintenance_skips_sort_and_uses_shutdown_then_launch(self):
        self.runtime.hidden = lambda: True
        self.runtime.shutdown = AsyncMock()
        commands = object.__new__(LDPlayerCommandAPI)
        commands.runtime = self.runtime
        self.assertIsNone(await commands.sort_window())
        await commands.reboot(0)
        self.runtime.shutdown.assert_awaited_once_with(0)
        self.assertEqual(self.run.await_args.args[0][1:], ["launch", "--index", "0", "--hide"])
        self.assertTrue(self.run.await_args.kwargs["breakaway_from_job"])
        self.assertTrue(self.run.await_args.kwargs["detach_stdio"])
        remote = object.__new__(RemoteCommandAPI)
        remote.registry = SimpleNamespace(config=SimpleNamespace(cores=[]), connections={
            "a": SimpleNamespace(capabilities={"heartbeat": {"hide_window_active": True}})
        }, production_connected_cores=lambda: [{"core_id": "a"}, {"core_id": "b"}])
        remote._request_output = AsyncMock(return_value="sorted")
        self.assertIsNone(await remote.sort_window("a"))  # Manual route also uses this API.
        self.assertEqual(await remote.sort_window(), "sorted")
        remote._request_output.assert_awaited_once_with("b", "sort_window")

    async def test_service_ownership_reuse_cold_start_and_external_conflict(self):
        mode = PerformanceModeConfig(enabled=True, etc_to_bc=True)
        self.kit.probe.return_value = {"features": {"runtime_vulkan": {"available": True}}}
        owner = {"pid": 17, "startTicks": 44}
        self.kit.status.return_value = {"verified_runtime_mode": "vulkan", "service_owner_record": owner}
        (self.work / "runtime-options.json").write_text(json.dumps({"owner": owner, "mode": asdict(mode)}))
        self.runtime._start = AsyncMock()
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode))
        self.runtime._start.assert_not_awaited()
        self.kit.status.return_value = {"verified_runtime_mode": "stock", "ServicePids": [], "Instances": []}
        self.runtime.list2 = AsyncMock(return_value={0: self.idle})
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode))
        self.runtime._start.assert_awaited_once_with(self.kit, mode)
        self.kit.status.return_value["ServicePids"] = [51]
        self.runtime.processes = AsyncMock(return_value=[{"name": "LdVBoxSVC.exe", "pid": 51,
                                                          "path": r"C:\Unexpected\LdVBoxSVC.exe"}])
        with self.assertRaisesRegex(ValueError, "拒绝混跑"):
            await self.runtime._prepare_launch(self.kit, mode)

    async def test_runtime_options_compatibility_ignores_startup_tuning_fields(self):
        mode = PerformanceModeConfig(enabled=True, tune_running=False, affinity_mode="pcore")
        recorded = asdict(mode)
        for key in ("hidden_active_fps", "hidden_idle_fps", "hidden_idle_delay_ms", "affinity_mode"):
            recorded.pop(key)
        recorded["tune_running"] = True
        owner = {"pid": 17, "startTicks": 44}
        (self.work / "runtime-options.json").write_text(json.dumps({"owner": owner, "mode": recorded}))
        self.kit.probe.return_value = {"features": {"runtime_vulkan": {"available": True}}}
        self.kit.status.return_value = {"verified_runtime_mode": "vulkan", "service_owner_record": owner}
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode))

    async def test_tune_passes_only_configured_affinity_mode(self):
        self.runtime.list2 = AsyncMock(return_value={0: self.active})
        for affinity_mode in ("none", "ccd", "pcore"):
            with self.subTest(affinity_mode=affinity_mode):
                self.runtime.ops = lambda affinity_mode=affinity_mode: SimpleNamespace(
                    performance_mode=SimpleNamespace(affinity_mode=affinity_mode))
                self.kit.invoke.reset_mock()
                await self.runtime._tune(self.kit, 0)
                args = self.kit.invoke.await_args.args
                self.assertEqual(args, (FLEET, "TuneRunning", "-Indices", "0") +
                                 (() if affinity_mode == "none" else ("-AffinityMode", affinity_mode)))

    async def test_idle_stock_service_release_is_opt_in_for_switch_and_cold_launch(self):
        mode = PerformanceModeConfig(enabled=True)
        stock_svc = r"C:\Program Files\ldplayerbox\LdVBoxSVC.exe"
        idle_service = {"name": "LdVBoxSVC.exe", "pid": 51, "path": stock_svc, "start_ticks": 1}
        self.kit.probe.return_value = {"verified_runtime_mode": "stock",
                                       "features": {"runtime_vulkan": {"available": True}}}
        self.runtime.unknown_vms = AsyncMock(return_value=False)
        self.runtime.list2 = AsyncMock(return_value={0: self.idle})
        self.runtime.processes = AsyncMock(return_value=[idle_service])
        self.runtime.wait_idle_service = AsyncMock(return_value=False)
        self.runtime._start = AsyncMock(return_value={"verified_runtime_mode": "vulkan", "Instances": []})

        switched = await self.runtime.switch(mode, allow_drain=False)
        self.assertTrue(switched["ok"])
        self.runtime._start.assert_awaited_once_with(self.kit, mode, release_idle_stock=True)

        self.runtime._start.reset_mock()
        self.kit.status.return_value = {"verified_runtime_mode": "stock", "ServicePids": [51], "Instances": []}
        self.assertTrue(await self.runtime._prepare_launch(self.kit, mode))
        self.runtime._start.assert_awaited_once_with(self.kit, mode, release_idle_stock=True)

        self.kit.invoke.return_value = {"ok": True, "data": {"ServicePid": 52}}
        owner = {"pid": 52, "startTicks": 53}
        self.kit.status.return_value = {"verified_runtime_mode": "vulkan", "service_owner_record": owner}
        await LD5Runtime._start(self.runtime, self.kit, mode, release_idle_stock=True)
        argv = self.kit.invoke.await_args.args
        self.assertIn("-ReleaseIdleStockService", argv)

    async def test_idle_stock_release_rejects_active_or_unknown_processes(self):
        mode = PerformanceModeConfig(enabled=True)
        stock_svc = r"C:\Program Files\ldplayerbox\LdVBoxSVC.exe"
        self.kit.probe.return_value = {"verified_runtime_mode": "stock",
                                       "features": {"runtime_vulkan": {"available": True}}}
        self.runtime.unknown_vms = AsyncMock(return_value=False)
        self.runtime.list2 = AsyncMock(return_value={0: self.idle})
        self.runtime.wait_idle_service = AsyncMock(return_value=False)
        self.runtime._start = AsyncMock()
        for processes in (
            [{"name": "LdVBoxSVC.exe", "pid": 51, "path": stock_svc},
             {"name": "dnplayer.exe", "pid": 52, "path": r"C:\LDPlayer\dnplayer.exe"}],
            [{"name": "LdVBoxSVC.exe", "pid": 53, "path": r"C:\Unexpected\LdVBoxSVC.exe"}],
        ):
            with self.subTest(processes=processes):
                self.runtime.processes = AsyncMock(return_value=processes)
                switched = await self.runtime.switch(mode, allow_drain=False)
                self.assertFalse(switched["ok"])
                self.runtime._start.assert_not_awaited()

                self.kit.status.return_value = {"verified_runtime_mode": "stock", "ServicePids": [51], "Instances": []}
                with self.assertRaisesRegex(ValueError, "拒绝混跑"):
                    await self.runtime._prepare_launch(self.kit, mode)
                self.runtime._start.assert_not_awaited()

    async def test_tune_failure_is_warning_does_not_relaunch(self):
        self.runtime.list2 = AsyncMock(return_value={0: self.active})
        self.kit.invoke.side_effect = CommandExecutionError("tuner failed")
        with patch("ldplayer2_core.ld5_runtime.log") as logger:
            await self.runtime._tune(self.kit, 0)
        logger.warning.assert_called_once()
        self.run.assert_not_awaited()

    async def test_headless_tune_waits_on_identity_and_adb_without_list2(self):
        identity = (123, 456, self.kit.install)
        self.runtime.headless_identity = AsyncMock(return_value=identity)
        self.runtime._headless_boot_completed = AsyncMock(side_effect=[False] * 5 + [True])
        self.runtime.list2 = AsyncMock(side_effect=AssertionError("headless tuning must not poll list2"))
        self.runtime.ops = lambda: SimpleNamespace(performance_mode=SimpleNamespace(affinity_mode="none"))
        self.runtime.paths = test_paths
        self.run.reset_mock()

        with patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new=AsyncMock()) as sleep:
            await self.runtime._tune(self.kit, 7, headless_identity=identity)

        self.assertEqual(self.runtime.headless_identity.await_count, 7)
        self.assertEqual(self.runtime._headless_boot_completed.await_count, 6)
        self.assertEqual(sleep.await_count, 5)
        self.runtime.list2.assert_not_awaited()
        self.run.assert_awaited_once()

    async def test_headless_tune_exits_when_instance_identity_changes(self):
        identity = (123, 456, self.kit.install)
        self.runtime.headless_identity = AsyncMock(return_value=None)
        self.runtime._headless_boot_completed = AsyncMock()
        self.runtime.list2 = AsyncMock(side_effect=AssertionError("headless tuning must not poll list2"))
        self.run.reset_mock()

        await self.runtime._tune(self.kit, 7, headless_identity=identity)

        self.runtime._headless_boot_completed.assert_not_awaited()
        self.runtime.list2.assert_not_awaited()
        self.run.assert_not_awaited()

    async def test_headless_tune_rechecks_after_transient_probe_failure_and_ready(self):
        identity = (123, 456, self.kit.install)
        self.runtime.headless_identity = AsyncMock(side_effect=[identity, identity, (124, 789, self.kit.install)])
        self.runtime._headless_boot_completed = AsyncMock(side_effect=[TimeoutError(), True])
        self.run.reset_mock()
        with patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new=AsyncMock()):
            await self.runtime._tune(self.kit, 7, headless_identity=identity)
        self.assertEqual(self.runtime._headless_boot_completed.await_count, 2)
        self.run.assert_not_awaited()

    async def test_shutdown_cancels_pending_tune_and_timeout_logs_non_empty_reason(self):
        # 1. TimeoutError with empty str() must still log non-empty reason ("TimeoutError")
        self.runtime.list2 = AsyncMock(return_value={0: self.active})
        self.kit.invoke.side_effect = TimeoutError()
        with patch("ldplayer2_core.ld5_runtime.log") as logger:
            await self.runtime._tune(self.kit, 0)
        logger.warning.assert_called_once_with("VM {} 运行中调优失败：{}", 0, "TimeoutError")

        # 2. shutdown(index) cancels a pending _tune task cleanly without logging a warning
        self.runtime.list2 = AsyncMock(return_value={0: self.idle})
        self.runtime.processes = AsyncMock(return_value=[])
        with patch("ldplayer2_core.ld5_runtime.log") as logger:
            self.runtime._schedule_tune(self.kit, 0)
            await asyncio.sleep(0)
            self.assertIn(0, self.runtime._tuning_by_index)
            await self.runtime.shutdown(0)
            await asyncio.sleep(0)
        self.assertNotIn(0, self.runtime._tuning_by_index)
        logger.warning.assert_not_called()

    async def test_trim_changes_tier_by_restoring_first_and_audit_never_writes(self):
        journal = self.work / "fleet-guest-0.json"
        journal.write_text('{"batch_tier":1}')
        calls = []

        async def invoke(tool, action, *args, **kwargs):
            calls.append(action)
            if action == "Restore":
                journal.unlink()
            return {"ok": True, "data": {}}

        self.kit.invoke.side_effect = invoke
        executor = OpsExecutor("a", self.work, Mock())
        await executor._trim_action(self.kit, 0, [], {"action": "apply", "tier": 2})
        await executor._trim_action(self.kit, 0, [], {"action": "audit"})
        self.assertEqual(calls, ["Restore", "Apply", "Audit"])

    async def test_guest_trim_audio_and_immersive_options_restore_changed_ledgers(self):
        request = lambda action, **options: OpsRequest(
            kind="guest_trim", targets=[{"core_id": "a", "node_id": 0}],
            params={"action": action, **options})
        for action in ("audit", "restore", "reenforce"):
            for key in ("disable_audio_hal", "immersive_status_bar"):
                with self.subTest(action=action, key=key), self.assertRaises(ValueError):
                    request(action, **{key: False})
        with self.assertRaises(ValueError):
            request("apply", tier=1, disable_audio_hal="true")

        executor = OpsExecutor("a", self.work, Mock())
        self.kit.invoke.return_value = {"ok": True, "data": {}}
        await executor._trim_action(self.kit, 0, [], {"action": "apply", "tier": 2,
                                                       "disable_audio_hal": True,
                                                       "immersive_status_bar": True})
        args = self.kit.invoke.await_args.args
        self.assertEqual(args[1], "Apply")
        self.assertIn("-DisableAudioHal", args)
        self.assertIn("-KeepAudioServer", args)
        self.assertIn("-ImmersiveStatusBar", args)

        journal = self.work / "fleet-guest-0.json"
        journal.write_text('{"batch_tier":2}')
        calls = []

        async def invoke(tool, action, *args, **kwargs):
            calls.append((action, args))
            if action == "Restore":
                journal.unlink()
            return {"ok": True, "data": {}}

        self.kit.invoke.side_effect = invoke
        await executor._trim_action(self.kit, 0, [], {"action": "apply", "tier": 2,
                                                       "disable_audio_hal": True})
        self.assertEqual([action for action, _ in calls], ["Restore", "Apply"])
        self.assertIn("-DisableAudioHal", calls[1][1])
        self.assertIn("-KeepAudioServer", calls[1][1])

        for unsafe_ledger in (
            '{"tier":2,"residual":{"audio":{"phone_disable_audio":"","audioserver":"running"}}}',
            '{"tier":2,"residual":{"wallpaper":{"status":"skipped"}}}',
        ):
            with self.subTest(unsafe_ledger=unsafe_ledger):
                calls.clear()
                journal.write_text(unsafe_ledger)
                await executor._trim_action(self.kit, 0, [], {"action": "apply", "tier": 2})
                self.assertEqual([action for action, _ in calls], ["Restore", "Apply"])
                for flag in ("-DisableAudioHal", "-KeepAudioServer", "-ImmersiveStatusBar"):
                    self.assertNotIn(flag, calls[1][1])

    async def test_guest_trim_consistent_ledger_reenforces_without_residual_switches(self):
        journal = self.work / "fleet-guest-0.json"
        journal.write_text('{"tier":2,"residual":{"audio":{"keep_audio_server":true},'
                           '"policy_control":{"original":"immersive"}}}')
        self.kit.invoke.return_value = {"ok": True, "data": {}}
        executor = OpsExecutor("a", self.work, Mock())
        await executor._trim_action(self.kit, 0, [], {"action": "apply", "tier": 2,
                                                       "disable_audio_hal": True,
                                                       "immersive_status_bar": True})
        args = self.kit.invoke.await_args.args
        self.assertEqual(args[1], "Reenforce")
        for flag in ("-DisableAudioHal", "-KeepAudioServer", "-ImmersiveStatusBar"):
            self.assertNotIn(flag, args)

    async def test_adblock_returns_conditional_key_conflict_unchanged(self):
        self.runtime.unknown_vms = AsyncMock(return_value=False)
        conflict = {"ok": False, "error_code": "adblock_config_conflict",
                    "data": {"conflicts": [{"key": "showBroadScreen", "current_json": "true"}]}}
        self.kit.invoke.return_value = conflict
        executor = OpsExecutor("a", self.work, Mock(), runtime=self.runtime)
        result = await executor._host_adblock({}, {"action": "restore"}, SimpleNamespace(
            list2=AsyncMock(return_value={0: self.idle})))
        self.assertEqual(result, conflict)
        self.kit.invoke.assert_awaited_once_with("ld5_ad_blocker", "RestoreConfig")

    async def test_restart_rejects_each_breakaway_path_and_unowned_vm(self):
        config = test_config()
        with patch("run_core_agent.LDPlayerCommandAPI"):
            agent = CoreAgent(config, config_path=self.work / "core.json", supervised=True)
        with patch("run_core_agent.probe_job_breakaway", return_value="blocked"):
            self.assertIn("虚拟机启动路径", await agent._process_restart_refusal())
        agent.config = type(config)(**{**vars(config), "ops": CoreOpsConfig(
            performance_mode=PerformanceModeConfig(enabled=True))})
        agent.runtime.kit = lambda: self.kit
        self.kit.probe.return_value = {"job_breakaway_verified": "blocked"}
        with patch("run_core_agent.probe_job_breakaway", return_value="verified"):
            self.assertIn("Vulkan SVC", await agent._process_restart_refusal())
            self.kit.probe.return_value = {"job_breakaway_verified": "not_required", "verified_runtime_mode": "vulkan"}
            agent.runtime.unknown_vms = AsyncMock(return_value=True)
            self.assertIn("归属不明", await agent._process_restart_refusal())


class LD5HeadlessLaunchOrderingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        root = self.work / "bundle"
        install = self.work / "install"
        (root / "runtime").mkdir(parents=True)
        (root / "bin").mkdir()
        install.mkdir()
        self.kit = SimpleNamespace(
            root=root, install=install, work=self.work,
            probe=AsyncMock(return_value={
                "features": {
                    "runtime_vulkan": {"available": True},
                    "headless_broker": {"available": True},
                },
                "active_service": None,
                "running_instances": [],
                "verified_runtime_mode": "unknown",
            }),
            _last_status={"verified_runtime_mode": "vulkan", "Instances": ["stale"]},
        )
        self.ops = CoreOpsConfig(
            launch_mode="headless",
            performance_mode=PerformanceModeConfig(enabled=True),
            headless_shared_system_vmdk_enabled=True,
        )
        self.runtime = LD5Runtime(test_paths, lambda: self.ops, lambda: self.kit,
                                  global_settings=lambda: None, run=AsyncMock(return_value=""))
        self.runtime.processes = AsyncMock(return_value=[])
        self.runtime._try_fast_verified_vulkan = AsyncMock(return_value=False)

    async def test_cold_headless_preparation_finishes_before_isolated_service_start(self):
        from ldplayer2_core.ld5_headless import HeadlessSpec

        folder = self.work / "headless" / "leidian0"
        folder.mkdir(parents=True)
        spec = HeadlessSpec(
            0, "vm-uuid", "vm-0", folder / "leidian.vbox", folder / "stop.flag",
            folder / "broker.json", 5555, 1280, 720,
        )
        events = []

        async def prepare_shared(*_args, **_kwargs):
            events.append("prepare_shared_system_vmdk")
            return SimpleNamespace(path=self.work / "shared.vmdk", uuid="shared-uuid")

        def check_compatibility(*_args, **_kwargs):
            events.append("check_node_compatibility")
            return {"compatible": True}

        def prepare_ephemeral(*_args, **_kwargs):
            events.append("prepare_ephemeral_vbox")
            return spec

        async def prepare_launch(*_args, **_kwargs):
            events.append("prepare_launch")
            self.assertIsNone(self.kit._last_status)
            return True

        self.runtime._prepare_launch = AsyncMock(side_effect=prepare_launch)
        self.runtime._unregister_vm = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("unregistervm"))
        self.runtime._register_vm = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("registervm"))
        with patch("ldplayer2_core.ld5_runtime.prepare_shared_system_vmdk", side_effect=prepare_shared), \
                patch("ldplayer2_core.ld5_runtime.check_node_compatibility", side_effect=check_compatibility), \
                patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox", side_effect=prepare_ephemeral), \
                patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(101, 1001), (102, 1002)]):
            await self.runtime.launch(0)

        self.assertEqual(events[:5], [
            "prepare_shared_system_vmdk", "check_node_compatibility",
            "prepare_ephemeral_vbox", "prepare_launch", "unregistervm",
        ])
        self.assertLess(events.index("prepare_ephemeral_vbox"), events.index("prepare_launch"))
        self.assertIsNone(self.kit._last_status)

    async def test_string_shared_system_error_reason_is_persisted_without_attribute_error(self):
        from ldplayer2_core.ld5_headless import HeadlessSpec, load_states
        from ldplayer2_core.ld5_shared_system import SharedSystemVmdkError

        folder = self.work / "headless" / "leidian1"
        folder.mkdir(parents=True)
        spec = HeadlessSpec(
            1, "vm-uuid", "vm-1", folder / "leidian.vbox", folder / "stop.flag",
            folder / "broker.json", 5557, 1280, 720,
        )
        self.runtime._try_fast_verified_vulkan = AsyncMock(return_value=True)
        self.runtime._unregister_vm = AsyncMock()
        self.runtime._register_vm = AsyncMock()
        with patch("ldplayer2_core.ld5_runtime.prepare_shared_system_vmdk",
                   side_effect=SharedSystemVmdkError("source_missing")), \
                patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox", return_value=spec), \
                patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(201, 2001), (202, 2002)]):
            await self.runtime.launch(1)
        self.assertEqual(load_states(self.work)[1]["system_disk_fallback_reason"], "source_missing")


class OptimizerSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_system_audit_scope_uses_read_only_rpc_with_short_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            connection = SimpleNamespace(core_id="c", capabilities={"ops_v1": True}, revoked_reason=None)
            registry = SimpleNamespace(
                connections={"c": connection}, is_current_connection=lambda value: value is connection,
                request=AsyncMock(return_value={"shared": None, "preparation_error": None,
                                                "runtime": {"instances": []}, "cache": {"entries": []}}),
            )
            service = OpsService(OpsStore(Path(tmp) / "ops.sqlite"), registry,
                                 SimpleNamespace(admission=SimpleNamespace()), Mock())
            result = await service.inspect("c", "shared_system_vmdk")
        self.assertIn("runtime", result)
        registry.request.assert_awaited_once_with("c", "ops_inspect", {"scope": "shared_system_vmdk"},
                                                  timeout=8, expected_connection=connection)

    async def test_save_with_running_vm_is_pending_without_config_write_or_broadcast(self):
        app = make_config("data/test-optimizer-settings.sqlite3")
        raw = config_to_raw(app)
        raw["console"]["cors_origins"] = list(raw["console"]["cors_origins"])
        jobs = SimpleNamespace(inspect=AsyncMock(return_value={"running_instances": [{"node_id": 0}]}))
        cases = (("enabled", True), ("hidden_active_fps", 30), ("hidden_idle_fps", 5), ("hidden_idle_delay_ms", 1000))
        with (patch.object(api, "config", app), patch.object(api, "load_raw_config", return_value=raw),
              patch.object(api, "task_center"), patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
              patch.object(api, "_apply_normalized_settings_config_locked", AsyncMock()) as apply,
              patch.object(api, "config_backups") as backup):
            replies = []
            for key, value in cases:
                next_raw = deepcopy(raw)
                next_raw["cores"][0]["ops"]["performance_mode"][key] = value
                replies.append(await api.put_settings_config(api.SettingsConfigRequest(config=next_raw)))
        for (key, value), reply in zip(cases, replies):
            self.assertEqual(reply["pending_runtime_switch"][0]["running_instances"], [{"node_id": 0}])
            self.assertEqual(reply["pending_runtime_switch"][0]["target_enabled"], key == "enabled")
            if key != "enabled":
                self.assertEqual(reply["pending_runtime_switch"][0]["options"][key], value)
            self.assertEqual(set(reply["pending_runtime_switch"][0]["options"]),
                             set(asdict(PerformanceModeConfig())) - {"enabled"})
        self.assertFalse(raw["cores"][0]["ops"]["performance_mode"]["enabled"])
        apply.assert_not_awaited()
        backup.create.assert_not_called()

    async def test_tune_running_and_affinity_mode_hot_save_without_runtime_switch(self):
        app = make_config("data/test-optimizer-hot-save.sqlite3")
        mode = PerformanceModeConfig(enabled=True)
        app = replace(app, cores=(replace(app.cores[0], ops=replace(app.cores[0].ops, performance_mode=mode)),))
        raw = config_to_raw(app)
        raw["console"]["cors_origins"] = list(raw["console"]["cors_origins"])
        jobs = SimpleNamespace(inspect=AsyncMock())
        apply_result = {"ok": True}
        with (patch.object(api, "config", app), patch.object(api, "load_raw_config", return_value=raw),
              patch.object(api, "task_center"), patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
              patch.object(api, "_apply_normalized_settings_config_locked", AsyncMock(return_value=apply_result)) as apply,
              patch.object(api, "config_backups") as backup):
            replies = []
            for key, value in (("tune_running", True), ("affinity_mode", "ccd")):
                next_raw = deepcopy(raw)
                next_raw["cores"][0]["ops"]["performance_mode"][key] = value
                replies.append(await api.put_settings_config(api.SettingsConfigRequest(config=next_raw)))
        self.assertEqual(replies, [apply_result, apply_result])
        self.assertEqual(apply.await_count, 2)
        jobs.inspect.assert_not_awaited()
        self.assertEqual(backup.create.call_count, 2)

    async def test_only_verified_mode_reaches_commit_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = SimpleNamespace(core_id="a", capabilities={"ops_v1": True}, send_lock=asyncio.Lock(),
                                   websocket=SimpleNamespace(send_json=AsyncMock()))
            registry = SimpleNamespace(is_current_connection=lambda _: True)
            admission = Mock()
            commit = AsyncMock()
            service = OpsService(OpsStore(Path(tmp) / "ops.sqlite"), registry, SimpleNamespace(admission=admission),
                                 Mock(), commit_runtime_mode=commit)
            for verified in ("stock", "vulkan"):
                options = {"etc_to_bc": True}
                params = OpsRequest(kind="performance_mode_switch", core_ids=["a"],
                                    params={"target_enabled": True, "options": options}).params
                job = service.store.create("performance_mode_switch", "host_exclusive", {"a": ["a"]}, params)["jobs"][0]
                item = service.get(job["id"])["items"][0]
                attempt = service.store.dispatch([item["id"]])[item["id"]]
                service._hosts["a"] = job["id"]
                requested = PerformanceModeConfig(enabled=True, etc_to_bc=True)
                event = {"job_id": job["id"], "item_id": item["id"], "attempt": attempt, "seq": 2,
                         "state": "succeeded", "phase": "succeeded", "result": {
                             "ok": True, "verified_runtime_mode": verified, "performance_mode": asdict(requested)}}
                self.assertTrue(await service.receive_event(conn, event))
                if verified == "stock":
                    commit.assert_not_awaited()
                    self.assertEqual(service.get(job["id"])["status"], "recovery_required")
                    admission.release_host_exclusive.assert_not_called()
                else:
                    commit.assert_awaited_once_with("a", requested)
                    self.assertEqual(service.get(job["id"])["status"], "succeeded")
                    admission.release_host_exclusive.assert_called_once_with("a")


class OptimizerRestartHttpTests(unittest.TestCase):
    def test_release_gate_checks_vm_and_svc_before_requesting_restart(self):
        health = {"online": True, "performance_mode_enabled": True, "unknown_running_vms": False,
                  "job_breakaway_verified": {"core_vm_launch": "blocked", "start_runtime_svc": "blocked"}}
        runtime = SimpleNamespace(core_health=lambda registry: {"a": health}, store=Mock())
        request = AsyncMock(side_effect=[{"accepted": False, "reason": "存在归属不明的运行中 VM"},
                                         {"accepted": True, "reason": None}])
        app = FastAPI()
        app.include_router(ops_api.make_ops_router(lambda: runtime, lambda: SimpleNamespace(request=request), lambda: None))
        path = "/ops/health/a/process/restart"
        payload = {"confirm": True}
        with TestClient(app) as client:
            for vm, svc, unknown, reason in (
                ("blocked", "verified", False, "虚拟机启动路径"),
                ("verified", "blocked", False, "Vulkan SVC"),
                ("verified", "not_required", True, "归属不明"),
            ):
                with self.subTest(vm=vm, svc=svc, unknown=unknown):
                    health["job_breakaway_verified"].update(core_vm_launch=vm, start_runtime_svc=svc)
                    health["unknown_running_vms"] = unknown
                    response = client.post(path, json=payload)
                    self.assertEqual(response.status_code, 409)
                    self.assertIn(reason, response.json()["detail"])
            request.assert_not_awaited()

            health["unknown_running_vms"] = False
            response = client.post(path, json=payload)
            self.assertEqual(response.status_code, 409)
            self.assertIn("归属不明", response.json()["detail"])
            request.assert_awaited_once()

            response = client.post(path, json=payload)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json(), {"accepted": True, "scope": "a", "component": "process"})


class OptimizerRestartHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_vm_ownership_heartbeat_controls_process_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch("ldplayer2_core.remote_commands.PROJECT_ROOT", Path(tmp)):
            registry = RemoteCoreRegistry(make_config("data/test-optimizer-heartbeat.sqlite3"))
            agent = CoreAgent(test_config(), config_path=Path(tmp) / "core.json", supervised=True)
            self.addCleanup(agent.close)
            agent._breakaway_status = "verified"
            probe = agent.runtime.unknown_vms = AsyncMock(side_effect=[True, CommandExecutionError("list2 failed"),
                                                                      False, False])

            async def receive_core_frame(frame):
                await registry.handle_message(connection, json.loads(frame))

            async def receive_restart_request(frame):
                await agent._handle_ops_restart(core_socket, json.loads(frame))

            core_socket = SimpleNamespace(send=receive_core_frame)
            backend_socket = SimpleNamespace(send_text=AsyncMock(side_effect=receive_restart_request))
            host_memory = {"phys_total_mib": 8192, "phys_avail_mib": 4096, "phys_used_mib": 4096,
                           "commit_total_mib": 1000, "commit_limit_mib": 2000, "core_running_vms": 0,
                           "headroom_additional_vms": 2, "estimated_safe_max_vms": 2,
                           "per_vm_budget_mib": 922, "host_reserve_mib": 2048}
            core_id = agent.config.core_id
            agent.last_boot_flow_status = {"ok": True, "node_id": 3, "status": "succeeded"}
            connection = await registry.register(core_id, backend_socket)
            runtime = ops_api.OpsRuntime(Mock(redact=Redactor()), Mock())
            app = FastAPI()
            app.include_router(ops_api.make_ops_router(lambda: runtime, lambda: registry, lambda: None))
            path = f"/ops/health/{core_id}/process/restart"

            with (patch("run_core_agent.probe_job_breakaway", return_value="verified"),
                  patch("run_core_agent.perf_counter") as clock,
                  patch("run_core_agent.host_memory_snapshot", return_value=host_memory) as memory):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    for count, (unknown, status, detail) in enumerate((
                        (True, 409, "存在归属不明的运行中实例，拒绝重启"),
                        (None, 409, "尚未确认运行中实例归属状态，拒绝重启"),
                        (False, 202, None),
                    ), start=1):
                        with self.subTest(unknown=unknown):
                            clock.return_value = count * 31
                            await agent._send_heartbeat(core_socket)
                            self.assertIs(runtime.core_health(registry)[core_id]["unknown_running_vms"], unknown)
                            self.assertEqual(runtime.core_health(registry)[core_id]["last_boot_flow"],
                                             agent.last_boot_flow_status)
                            self.assertEqual(runtime.core_health(registry)[core_id]["host_memory"], host_memory)
                            await agent._send_heartbeat(core_socket)
                            self.assertEqual(probe.await_count, count)
                            self.assertEqual(memory.call_count, count)
                            self.assertEqual(connection.capabilities["heartbeat"]["host_memory_sample_seq"], count)
                            response = await client.post(path, json={"confirm": True})
                            self.assertEqual(response.status_code, status)
                            if detail is not None:
                                self.assertEqual(response.json()["detail"], detail)
                                backend_socket.send_text.assert_not_awaited()
            backend_socket.send_text.assert_awaited_once()
            self.assertTrue(agent.process_restart_requested)
            self.assertEqual(probe.await_count, 4)  # Accepted restart rechecks ownership outside the heartbeat cache.

    async def test_test_mode_heartbeat_has_no_host_memory_probe(self):
        with tempfile.TemporaryDirectory() as tmp, patch("ldplayer2_core.remote_commands.PROJECT_ROOT", Path(tmp)):
            agent = CoreAgent(test_config(), config_path=Path(tmp) / "core.json", test_mode=True)
            self.addCleanup(agent.close)
            websocket = SimpleNamespace(send=AsyncMock())
            with patch("run_core_agent.host_memory_snapshot") as memory:
                await agent._send_heartbeat(websocket)
            payload = json.loads(websocket.send.await_args.args[0])["payload"]
            self.assertIsNone(payload["host_memory"])
            memory.assert_not_called()
