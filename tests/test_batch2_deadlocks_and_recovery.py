from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree as ET

from fastapi import HTTPException

from backend import api
from backend.ops_service import OpsService
from ldplayer2_core.auto_restart import ProcessSupervisor, load_auto_restart_settings
from ldplayer2_core.config import CoreOpsConfig, PerformanceModeConfig
from ldplayer2_core.config_recovery import write_json_with_last_good
from ldplayer2_core.disk_maintenance import DiskMaintenance, vm_uuid
from ldplayer2_core.ld5_headless import HeadlessSpec
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.ops_executor import OpsExecutor
from ldplayer2_core.runtime_state import TaskCenterRuntimeStore
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import MaintenanceConflict, TaskCenter
from run_core_agent import CoreAgent
from ss2socks5.config import atomic_write_json, merge_hot_config
from tests.helpers import FakeCommands, make_config
from tests.test_settings_transaction import config_to_raw
from tests.test_core_agent_test_mode import test_config, test_paths
from tests.test_proxy_gateway import gateway_config


_TEST_TEMP_DIR: tempfile.TemporaryDirectory | None = None


def setUpModule() -> None:
    global _TEST_TEMP_DIR
    _TEST_TEMP_DIR = tempfile.TemporaryDirectory(prefix="ldplayer2-batch2-tests-")


def tearDownModule() -> None:
    if _TEST_TEMP_DIR is not None:
        _TEST_TEMP_DIR.cleanup()


def _test_metrics_db() -> str:
    return str(Path(_TEST_TEMP_DIR.name) / "metrics.sqlite3")


class Batch2HeadlessAndNodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_headless_save_state_failure_rolls_back_registered_vm_without_delete(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            kit_root, install = root / "kit", root / "install"
            (kit_root / "runtime").mkdir(parents=True)
            (kit_root / "bin").mkdir()
            install.mkdir()
            kit = SimpleNamespace(root=kit_root, install=install, work=root,
                                  probe=AsyncMock(return_value={"features": {"headless_broker": {"available": True}}}),
                                  invoke=AsyncMock())
            runtime = LD5Runtime(
                test_paths, lambda: CoreOpsConfig(
                    launch_mode="headless", performance_mode=PerformanceModeConfig(enabled=True),
                ), lambda: kit, global_settings=lambda: SimpleNamespace(fps=30), run=AsyncMock(return_value=""),
            )
            runtime._prepare_launch = AsyncMock(return_value=True)
            runtime.processes = AsyncMock(return_value=[])
            spec = HeadlessSpec(2, "uuid", "ld5_headless_2", root / "headless" / "leidian2" / "leidian.vbox",
                                root / "headless" / "leidian2" / "stop.flag",
                                root / "headless" / "leidian2" / "broker.json", 5559, 1280, 720)
            with (patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox", return_value=spec),
                  patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(101, 1001), (102, 1002)]),
                  patch("ldplayer2_core.ld5_runtime.save_state", side_effect=OSError("state write failed")),
                  self.assertRaisesRegex(OSError, "state write failed")):
                await runtime.launch(2)
            commands = [call.args[0] for call in runtime.run.await_args_list]
            self.assertIn([str(runtime._vboxmanage(kit)), "unregistervm", "uuid"], commands)
            self.assertFalse(any("--delete" in command for command in commands))

    async def test_quitall_includes_registered_orphan_broker_without_vbox_row(self):
        runtime = SimpleNamespace(
            list2=AsyncMock(return_value={}), orphaned_broker_indices=AsyncMock(return_value=[9]),
            shutdown=AsyncMock(), ops=lambda: CoreOpsConfig(
                launch_mode="headless", performance_mode=PerformanceModeConfig(enabled=False),
            ),
        )
        commands = object.__new__(LDPlayerCommandAPI)
        commands.runtime = runtime
        await commands.quitall()
        runtime.shutdown.assert_awaited_once_with(9)

    async def test_boot_flow_failure_reboot_does_not_extend_death_time(self):
        death_time = datetime.now() + timedelta(minutes=5)
        node = EmulatorNode("default", 1, status=True, death_time=death_time)
        commands = SimpleNamespace(reboot=AsyncMock(return_value=None), delete_number_temp_files=AsyncMock())
        await node.reboot(commands, extend_deadline=False)
        self.assertEqual(node.death_time, death_time)
        self.assertEqual(node.current_reboot_count, 1)

    async def test_pause_save_failure_resume_keeps_memory_state_instead_of_restoring_old_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            config = make_config(str(Path(folder) / "metrics.sqlite"))
            center = TaskCenter(commands=SimpleNamespace(), config=config)
            center.lifecycle_state = "running"
            node = center.nodes["default:1"]
            node.status = False
            with (patch.object(center.runtime_store, "save", side_effect=RuntimeError("save failed")),
                  self.assertRaisesRegex(RuntimeError, "save failed")):
                await center.pause()
            self.assertTrue(center._resume_memory_state_unpersisted)
            with (patch.object(center.runtime_store, "save"),
                  patch.object(center, "_restore_runtime_snapshot") as restore,
                  patch.object(center, "run_forever", new=AsyncMock())):
                self.assertTrue(await center.resume())
                restore.assert_not_called()
            self.assertFalse(node.status)
            await center.worker_task
            await asyncio.to_thread(flush_sqlite_background_writes, 10)

    async def test_signal_watcher_switches_from_fast_to_low_frequency_polling(self):
        config = test_config()
        config = replace(config, ops=replace(config.ops, boot_flow=replace(
            config.ops.boot_flow, executor_package="com.example.executor")))
        agent = CoreAgent(config, test_mode=False)
        self.addCleanup(agent.close)
        now = {"value": 0.0}
        sleeps: list[float] = []
        polls = 0

        class Clock:
            @staticmethod
            def time():
                return now["value"]

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            now["value"] += seconds

        async def poll(_node_id):
            nonlocal polls
            polls += 1
            return polls == 2

        agent._poll_script_signal_once = poll
        agent.runtime.list2 = AsyncMock(return_value={
            7: SimpleNamespace(android_started=True, starting=False, dnplayer_pid=1, vbox_pid=2),
        })
        agent.runtime.processes = AsyncMock(return_value=[{"pid": 2}])
        with (patch("run_core_agent.asyncio.get_running_loop", return_value=Clock()),
              patch("run_core_agent.asyncio.sleep", side_effect=fake_sleep)):
            agent._schedule_signal_watch(7, duration_seconds=1, interval_seconds=10)
            await agent._signal_watch_tasks[7]
        self.assertEqual(sleeps, [10, 45])
        agent.runtime.list2.assert_awaited_once()

    async def test_cancelled_temp_cleanup_waits_for_thread_owner_and_invalidates_cache(self):
        agent = CoreAgent(test_config(), test_mode=False)
        self.addCleanup(agent.close)
        started, release = Event(), Event()
        invalidated = Mock()

        def delete(*_args):
            started.set()
            self.assertTrue(release.wait(3))

        agent._invalidate_all_inspect_cache = invalidated
        with patch("ldplayer2_core.safe_command_api.delete_all_managed_temp_files", side_effect=delete):
            command = asyncio.create_task(agent._handle_command("delete_all_temp_files", {}))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            command.cancel()
            await asyncio.sleep(0)
            self.assertFalse(command.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await command
        invalidated.assert_called_once_with()


class Batch2PersistenceAndConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_snapshot_callbacks_stay_with_their_write_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            config = make_config(str(Path(folder) / "metrics.sqlite"))
            center = TaskCenter(commands=SimpleNamespace(), config=config)
            store = TaskCenterRuntimeStore(Path(folder) / "runtime.sqlite")
            snapshot = center.build_runtime_snapshot("paused")
            first_started, release_first, callbacks_done = Event(), Event(), Event()
            outcomes: list[str] = []
            writes = 0

            def write(_snapshot):
                nonlocal writes
                writes += 1
                if writes == 1:
                    first_started.set()
                    self.assertTrue(release_first.wait(3))
                else:
                    raise OSError("second write failed")

            store._save_now = write
            store.save_async(snapshot, on_success=lambda: outcomes.append("success-1"),
                             on_error=lambda _error: outcomes.append("error-1"))
            self.assertTrue(await asyncio.to_thread(first_started.wait, 2))
            store.save_async(snapshot, on_success=lambda: outcomes.append("success-2"),
                             on_error=lambda _error: (outcomes.append("error-2"), callbacks_done.set()))
            release_first.set()
            self.assertTrue(await asyncio.to_thread(callbacks_done.wait, 3))
            self.assertEqual(outcomes, ["success-1", "error-2"])
            self.assertEqual(store._pending_success_callbacks, {})
            self.assertEqual(store._pending_error_callbacks, {})

    async def test_supervisor_recovers_last_good_and_refuses_to_guess_core_id(self):
        with tempfile.TemporaryDirectory() as folder:
            primary = Path(folder) / "core_agent.json"
            primary.write_text("[]", encoding="utf-8")
            Path(str(primary) + ".last-good").write_text(
                json.dumps({"core_id": "worker-a", "auto_restart": {"enabled": True}}), encoding="utf-8",
            )
            self.assertTrue(load_auto_restart_settings("core", primary).enabled)
            Path(str(primary) + ".last-good").write_text(json.dumps({"auto_restart": {"enabled": True}}),
                                                          encoding="utf-8")
            supervisor = ProcessSupervisor(role="core", command=["python", "run_core_agent.py"],
                                           settings_path=primary, enable_proxy_gateway=False)
            with self.assertRaisesRegex(ValueError, "unable to read valid supervisor settings"):
                supervisor._core_id()

    async def test_last_good_is_rolled_back_when_primary_replace_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            primary = Path(folder) / "config.json"
            backup = Path(str(primary) + ".last-good")
            primary.write_bytes(b"primary-old")
            backup.write_bytes(b"backup-old")
            original_write = __import__("ldplayer2_core.config_recovery", fromlist=["atomic_write_bytes"]).atomic_write_bytes

            def fail_primary(path, data, **kwargs):
                if Path(path) == primary:
                    raise OSError("primary replace failed")
                return original_write(path, data, **kwargs)

            with patch("ldplayer2_core.config_recovery.atomic_write_bytes", side_effect=fail_primary):
                with self.assertRaisesRegex(OSError, "primary replace failed"):
                    write_json_with_last_good({"value": 1}, primary)
            self.assertEqual(primary.read_bytes(), b"primary-old")
            self.assertEqual(backup.read_bytes(), b"backup-old")

            desired = Path(folder) / "desired.json"
            desired_backup = Path(str(desired) + ".last-good")
            desired.write_bytes(b"desired-old")
            desired_backup.write_bytes(b"desired-backup-old")
            original_atomic = __import__("ss2socks5.config", fromlist=["atomic_write_bytes"]).atomic_write_bytes

            def fail_desired(path, data, **kwargs):
                if Path(path) == desired:
                    raise OSError("desired replace failed")
                return original_atomic(path, data, **kwargs)

            with patch("ss2socks5.config.atomic_write_bytes", side_effect=fail_desired):
                with self.assertRaisesRegex(OSError, "desired replace failed"):
                    atomic_write_json(desired, {"value": 1}, last_good=True)
            self.assertEqual(desired.read_bytes(), b"desired-old")
            self.assertEqual(desired_backup.read_bytes(), b"desired-backup-old")

    async def test_port_range_restart_defers_slot_routes_with_listener_range(self):
        active = gateway_config(23000, count=2)
        desired = replace(active, shadowsocks=replace(
            active.shadowsocks, listen_port_start=23100, listen_port_end=23101,
        ), slot_overrides={23100: "new-route"}, allocation_strategy="explicit_only")
        merged = merge_hot_config(active, desired)
        self.assertEqual((merged.shadowsocks.listen_port_start, merged.shadowsocks.listen_port_end),
                         (active.shadowsocks.listen_port_start, active.shadowsocks.listen_port_end))
        self.assertEqual(merged.slot_overrides, active.slot_overrides)
        self.assertEqual(merged.slots, active.slots)
        self.assertEqual(merged.allocation_strategy, active.allocation_strategy)
        self.assertEqual(merged.config_version, active.config_version)

    async def test_legacy_top_level_values_do_not_override_explicit_per_core_edits(self):
        config = make_config(_test_metrics_db())
        current = config_to_raw(config)
        current["console"]["metrics_db"] = "data/test-batch2-settings.sqlite3"
        current["paths"] = asdict(config.paths)
        current["global_settings"] = asdict(config.global_settings)
        incoming = json.loads(json.dumps(current))
        incoming["paths"]["adb"] = "legacy-adb.exe"
        incoming["global_settings"]["fps"] = 30
        incoming["cores"][0]["paths"]["adb"] = "core-adb.exe"
        incoming["cores"][0]["global_settings"]["fps"] = 45
        with patch.object(api, "config", config):
            _next, next_raw, *_ = api._validate_settings_raw(incoming, current)
        self.assertEqual(next_raw["cores"][0]["paths"]["adb"], "core-adb.exe")
        self.assertEqual(next_raw["cores"][0]["global_settings"]["fps"], 45)

    async def test_headless_performance_disable_requires_sibling_launch_mode(self):
        config = make_config(_test_metrics_db())
        old_core = config.cores[0]
        old_core = replace(old_core, ops=replace(old_core.ops, launch_mode="headless",
                                                 performance_mode=PerformanceModeConfig(enabled=True)))
        new_core = replace(old_core, ops=replace(old_core.ops, launch_mode="hidden",
                                                 performance_mode=PerformanceModeConfig(enabled=False)))
        with patch.object(api, "config", replace(config, cores=(old_core,))):
            changes = api._performance_mode_changes(replace(config, cores=(new_core,)))
        self.assertEqual(changes[old_core.id]["target_launch_mode"], "hidden")
        self.assertNotIn("target_launch_mode", changes[old_core.id]["options"])
        bad_core = replace(new_core, ops=replace(new_core.ops, launch_mode="headless"))
        with patch.object(api, "config", replace(config, cores=(old_core,))):
            with self.assertRaises(HTTPException) as error:
                api._performance_mode_changes(replace(config, cores=(bad_core,)))
        self.assertEqual(error.exception.status_code, 422)

    async def test_verified_performance_commit_updates_launch_mode_and_hide_flag_atomically(self):
        config = make_config(_test_metrics_db())
        core = replace(config.cores[0], ops=replace(
            config.cores[0].ops, launch_mode="headless", hide_window_enabled=False,
            performance_mode=PerformanceModeConfig(enabled=True),
        ))
        raw = config_to_raw(replace(config, cores=(core,)))
        raw["console"]["cors_origins"] = list(raw["console"]["cors_origins"])
        raw["console"]["metrics_db"] = "data/test-batch2-commit.sqlite3"
        disabled = PerformanceModeConfig(enabled=False)
        with (patch.object(api, "load_raw_config", return_value=raw),
              patch.object(api, "config_backups"),
              patch.object(api, "_apply_staged_config_update_locked", new_callable=AsyncMock) as apply,
              patch.object(api, "_broadcast_core_config_updates", new_callable=AsyncMock),
              patch.object(api, "_invalidate_read_snapshot_cache"),
              patch.object(api.notification_service, "request_evaluate"),
              patch.object(api, "task_center", SimpleNamespace(node_tombstones={}))):
            await api._commit_verified_performance_mode(core.id, disabled, "hidden")
        committed = apply.await_args.args[0]["cores"][0]["ops"]
        self.assertEqual(committed["launch_mode"], "hidden")
        self.assertTrue(committed["hide_window_enabled"])
        self.assertEqual(committed["performance_mode"], asdict(disabled))


class Batch2DiskTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_disk_recovery_only_confirms_same_idle_no_transaction_target(self):
        with tempfile.TemporaryDirectory() as folder:
            disk_path = Path(folder) / "data.vmdk"
            disk_path.write_bytes(b"same-size")
            disks = SimpleNamespace(
                address=Mock(return_value=disk_path),
                transaction=AsyncMock(return_value={
                    "ok": True, "recovery_required": False,
                    "disks": [{"recovery_status": "no_transaction"}],
                }),
            )
            executor = object.__new__(OpsExecutor)
            executor.disks = disks
            executor.runtime = SimpleNamespace(unknown_vms=AsyncMock(return_value=False), kit=lambda: object())
            idle = SimpleNamespace(android_started=False, starting=False, dnplayer_pid=None, vbox_pid=None)
            gate = SimpleNamespace(list2=AsyncMock(return_value={1: idle}))
            item = {"item_id": "item-1", "target": {
                "node_id": 1, "vm_uuid": "uuid", "disk_type": "data.vmdk", "disk_path": str(disk_path),
                "tx_id": "tx-1", "size_bytes": disk_path.stat().st_size,
            }}
            self.assertEqual(await executor._recover_missing_disk_items("job-1", [item], gate), ["item-1"])
            disks.transaction.assert_awaited_once()
            disk_path.write_bytes(b"different-size")
            disks.transaction.reset_mock()
            self.assertEqual(await executor._recover_missing_disk_items("job-1", [item], gate), [])
            disks.transaction.assert_not_awaited()

    async def test_audit_unsafe_refusal_is_terminal_without_recovery_and_vbox_parse_is_explicit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            vm = root / "vms" / "leidian1"
            vm.mkdir(parents=True)
            (vm / "leidian.vbox").write_text('<VirtualBox><Machine uuid="20160302-aaaa-aaaa-11d2-000000000000"/></VirtualBox>')
            disk = vm / "data.vmdk"
            disk.write_bytes(b"disk")
            row = {"node_id": 1, "vm_uuid": "20160302-aaaa-aaaa-11d2-000000000000",
                   "disk_type": "data.vmdk", "disk_path": str(disk), "tx_id": None}
            kit = SimpleNamespace(
                install=root, work=root, manifest=Mock(return_value={"disk_tx_protocol_version": 2}),
                invoke=AsyncMock(return_value={
                    "ok": False, "error_code": "dirty_ext4_with_unproven_duplicate_gte",
                    "disks": [{**row, "refusal_code": "dirty_ext4_with_unproven_duplicate_gte"}],
                    "backups_created": [],
                }),
            )
            executor = SimpleNamespace(data_dir=root, runtime=SimpleNamespace(kit=lambda: kit), _event=Mock(),
                                       core_id="lab")
            maintenance = DiskMaintenance(executor)
            entry = {"kind": "disk_audit", "job_id": "job", "item_id": "item", "state": "running",
                     "cancel_requested": False}
            result = await maintenance.transaction("Audit", entry, {"_disk": row})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], "dirty_ext4_with_unproven_duplicate_gte")
            self.assertFalse(result["recovery_required"])
            (vm / "leidian.vbox").write_text("<VirtualBox>")
            with self.assertRaisesRegex(ValueError, "XML 无法解析"):
                vm_uuid(vm)

    async def test_online_disk_scan_failure_keeps_cached_snapshot(self):
        config = make_config(_test_metrics_db())
        core = replace(config.cores[0], ops=replace(config.cores[0].ops))
        conn = object()
        cached = {"volume": {"free_bytes": 12, "total_bytes": 34, "fs_type": "NTFS"}, "nodes": []}
        service = object.__new__(OpsService)
        service.registry = SimpleNamespace(config=replace(config, cores=(core,)), connections={core.id: conn})
        service._connection = lambda _core_id: conn
        service._disk_snapshots = {core.id: cached}
        service.inspect = AsyncMock(side_effect=HTTPException(503, "Core scan timeout"))
        service.store = SimpleNamespace(disks=lambda _core_id: {
            "audits": {}, "kpi": {}, "backups": [],
        }, last_disk_cycle=lambda _core_id: None, pending=lambda: [])
        service._schedule_blocked = {}
        service._disk_protocol = lambda _conn: 2
        result = await service.disks(core.id)
        self.assertEqual(result["scan_error"], "Core scan timeout")
        self.assertEqual(result["volume"], cached["volume"])
        self.assertIs(service._disk_snapshots[core.id], cached)


class Batch2BackendOperationTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_node_operation_records_maintenance_conflict_separately(self):
        config = make_config(_test_metrics_db())
        center = SimpleNamespace(
            has_node=lambda _node_id, core_id=None: core_id == "default",
            _hard_stop_in_progress=lambda: False,
            require_no_maintenance=Mock(), node_configs={},
        )
        manager = api.NodeManualOperationManager()
        with (patch.object(api, "task_center", center),
              patch.object(api, "node_manual_operations", manager),
              patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
              patch.object(api, "_launch_node_action", new_callable=AsyncMock,
                           side_effect=MaintenanceConflict("maintenance active"))):
            await api.start_core_node_operation("default", 1, api.NodeOperationRequest(action="launch"))
            async with asyncio.timeout(2):
                while manager.tasks:
                    await asyncio.sleep(0)
        operation = manager.list()[0]
        self.assertEqual(operation["error_code"], "maintenance_active")

    async def test_runtime_window_batch_change_does_not_schedule_reconcile_while_paused_or_stopped(self):
        for state in ("paused", "stopped"):
            with self.subTest(state=state):
                center = SimpleNamespace(lifecycle_state=state, request_replan=Mock())
                with (patch.object(api, "task_center", center),
                      patch.object(api, "runtime_windows_reconcile_task", None),
                      patch.object(api, "runtime_windows_reconcile_requested", False)):
                    api._schedule_runtime_windows_reconcile("test")
                    self.assertFalse(api.runtime_windows_reconcile_requested)
                    center.request_replan.assert_not_called()

    async def test_preview_rechecks_node_generation_after_acquiring_semaphore(self):
        config = make_config(_test_metrics_db())
        center = TaskCenter(commands=FakeCommands(config), config=config)
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        acquired, release = asyncio.Event(), asyncio.Event()

        class Semaphore:
            async def __aenter__(self):
                acquired.set()
                await release.wait()

            async def __aexit__(self, *_args):
                return None

        registry = SimpleNamespace(record_preview_skip=Mock(), connections={"default": object()},
                                   is_current_connection=Mock(return_value=True))
        capture = AsyncMock(return_value={"ok": True})
        with (patch.object(api, "task_center", center),
              patch.object(api, "core_registry", registry),
              patch.object(api, "remote_commands", SimpleNamespace(capture_preview=capture)),
              patch.object(api, "preview_round_cursors", {}),
              patch.object(api, "_live_session_is_active", return_value=False),
              patch("backend.api.asyncio.Semaphore", return_value=Semaphore())):
            request = asyncio.create_task(api._request_preview_round_for_core(
                "default", [api.PreviewContext.snapshot(node)], quality=70, compression_mode="core", spacing=0,
            ))
            await asyncio.wait_for(acquired.wait(), 2)
            node.last_reboot_time = datetime.now()
            release.set()
            result = await request
        capture.assert_not_awaited()
        registry.record_preview_skip.assert_called_once_with("default", 1, "node_state_changed")
        self.assertEqual(result["requested"], 0)


class Batch2TaskCenterConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_reboot_request_drops_when_actor_version_changes_before_decision_lock(self):
        config = make_config(_test_metrics_db())
        commands = FakeCommands(config)
        center = TaskCenter(commands=commands, config=config)
        center.lifecycle_state = "running"
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.run_source = "scheduler"
        lock = center._node_decision_locks.setdefault(node.key, asyncio.Lock())
        await lock.acquire()
        request = asyncio.create_task(center.handle_core_node_reboot_request(
            "default", 1, "script_login_network_error", cooldown_seconds=0,
        ))
        await asyncio.sleep(0)
        center._actor_for(node.key)._state_version += 1
        lock.release()
        self.assertFalse(await request)
        self.assertFalse(any(call[0] == "reboot" for call in commands.calls))

    async def test_active_task_result_is_not_written_after_run_epoch_changes(self):
        config = make_config(_test_metrics_db())
        center = TaskCenter(commands=FakeCommands(config), config=config)
        node = center.nodes["default:1"]
        node.status = True
        epoch = datetime.now()
        node.run_action_epoch_started_at = epoch
        actor = center._actor_for(node.key)

        async def advance_epoch(*_args, **_kwargs):
            node.run_action_epoch_started_at = epoch + timedelta(seconds=1)
            return SimpleNamespace(accepted=True)

        actor.ask = AsyncMock(side_effect=advance_epoch)
        await center._execute_active_task_action(
            node, {"action_key": "step-1", "action": {"type": "tap", "x": 1, "y": 2},
                   "task_id": "task-1", "task_name": "task", "step_index": 0, "due_seconds": 5}, 10, epoch,
        )
        self.assertEqual(node.run_active_task_results, {})


class Batch2OpsExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_exception_terminalizes_every_disk_member(self):
        first = {"item_id": "a", "job_id": "j", "kind": "disk_compact", "state": "running",
                 "cancel_requested": False}
        second = {"item_id": "b", "job_id": "j", "kind": "disk_compact", "state": "running",
                  "cancel_requested": False}
        executor = object.__new__(OpsExecutor)
        executor.entries = {"a": first, "b": second}
        executor._run_item = AsyncMock(side_effect=[ET.ParseError("bad XML"), {"ok": True}])
        executor._event = Mock()
        gate = SimpleNamespace(state="idle")
        await executor._execute("disk_compact", "host_exclusive", {}, [
            {"item_id": "a"}, {"item_id": "b"},
        ], gate)
        terminal = {call.args[0]["item_id"]: call.args[1] for call in executor._event.call_args_list}
        self.assertEqual(set(terminal), {"a", "b"})
        self.assertTrue(set(terminal.values()) <= {"recovery_required", "succeeded"})


if __name__ == "__main__":
    unittest.main()
