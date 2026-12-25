from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from fastapi import FastAPI, HTTPException
import httpx

from backend.ops_api import make_ops_router
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.admission import UnifiedAdmission
from ldplayer2_core.config import CoreOpsConfig, DiskCompactScheduleConfig
from ldplayer2_core.disk_maintenance import DISK_TYPES
from ldplayer2_core.ops_executor import OpsExecutor
from ldplayer2_core.task_center import MaintenanceConflict

VM = "20160302-aaaa-aaaa-11d2-000000000000"
DAY = datetime(2026, 12, 22, 5, 30, tzinfo=timezone.utc)


class DiskMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = OpsStore(self.tmp / "ops.db")
        vm = self.tmp / "vms" / "leidian0"
        vm.mkdir(parents=True)
        (vm / "leidian.vbox").write_text(f'<VirtualBox><Machine uuid="{VM}"/></VirtualBox>')
        self.disk_rows = []
        for kind in DISK_TYPES:
            path = vm / kind
            path.write_bytes(b"replacement")
            self.disk_rows.append(dict(node_id=0, vm_uuid=VM, disk_type=kind, disk_path=str(path), size_bytes=11))
        self.sample = {0: SimpleNamespace(index=0, android_started=False, starting=False, dnplayer_pid=None, vbox_pid=None)}
        self.kit = SimpleNamespace(install=self.tmp, probe=AsyncMock(), invoke=AsyncMock(),
                                   manifest=Mock(return_value={"disk_tx_protocol_version": 2}))
        self.runtime = SimpleNamespace(kit=lambda: self.kit, processes=AsyncMock(return_value=[]),
                                       unknown_vms=AsyncMock(return_value=False), shutdown=AsyncMock(side_effect=self.retire),
                                       launch_lock=asyncio.Lock())
        paths = SimpleNamespace(ldconsole=str(self.tmp / "ldconsole.exe"), ldexe="ld.exe")
        self.executor = OpsExecutor("lab", self.tmp / "core", SimpleNamespace(paths=paths),
                                    runtime=self.runtime, run=AsyncMock(return_value="1"))
        self.executor.toolkit_probe = {"disk_tx_protocol_version": 2}
        self.gate = self.executor.gate
        self.gate.list2 = AsyncMock(side_effect=lambda: dict(self.sample))
        self.gate.recover = AsyncMock(return_value={"ok": True, "recovery_required": False})
        self.kit.invoke.side_effect = self.tool
        self.conn = SimpleNamespace(core_id="lab", capabilities=self.executor.capabilities(), generation=1,
                                    send_lock=asyncio.Lock(), websocket=SimpleNamespace(send_json=AsyncMock()))
        self.config = SimpleNamespace(id="lab", ops=CoreOpsConfig())
        self.registry = SimpleNamespace(config=SimpleNamespace(cores=[self.config]), connections={"lab": self.conn},
                                        is_current_connection=lambda c: c is self.conn, request=AsyncMock(side_effect=self.rpc))
        admission = UnifiedAdmission()
        admission.bind(lambda: 2, tuple, lambda: self.registry.connections)
        self.center = SimpleNamespace(admission=admission, nodes={"lab:0": object()},
                                      _admission_connections=lambda: self.registry.connections,
                                      check_maintenance_admission=Mock(), request_replan=Mock(),
                                      pause=AsyncMock(), start=AsyncMock(), resume=AsyncMock())
        self.ops = OpsService(self.db, self.registry, self.center, Mock())
        await self.ops.reconcile(self.conn)

    async def asyncTearDown(self):
        await self.ops.close()
        for task in tuple(self.executor._active):
            task.cancel()
        await asyncio.gather(*self.executor._active, return_exceptions=True)

    async def rpc(self, core, name, payload=None, **_):
        if name == "ops_inspect" and payload == {"scope": "disks"}:
            return {**self.executor.capabilities(), "launch_gate": "idle",
                    "running_instances": [{"node_id": 0}] if self.sample[0].android_started else [],
                    "volume": {"free_bytes": 900, "total_bytes": 1000, "fs_type": "NTFS"},
                    "nodes": [{"node_id": 0, "vm_uuid": VM, "running": self.sample[0].android_started,
                               "disks": self.disk_rows}]}
        return await self.executor.command(name, payload or {})

    def running(self, running=True):
        row = self.sample[0]
        row.android_started = running
        row.dnplayer_pid = 11 if running else None
        row.vbox_pid = 12 if running else None
        admission = self.center.admission
        admission.record_sample("lab", self.conn, admission.begin_sample(), [0] if running else [])

    async def retire(self, node):
        self.assertEqual(node, 0)
        self.running(False)

    async def tool(self, tool, action, *args, **_):
        disk = next(d for d in self.disk_rows if d["disk_path"] == args[args.index("-DiskPath") + 1])
        tx = UUID(args[args.index("-TxId") + 1]).hex if "-TxId" in args else None
        path = Path(disk["disk_path"])
        backup = dict(node_id=0, vm_uuid=VM, disk_type=disk["disk_type"], source_disk_path=str(path),
                      source_identity={"size": 100, "header_sha256": "old"},
                      replaced_identity={"size": 11, "mtime_ns": path.stat().st_mtime_ns},
                      backup_kind="compact_bak", host_rel_key=f"vms/leidian0/{path.name}.bak",
                      verified=True, size_bytes=100)
        write = action != "Audit"
        return dict(schema_version=2, tool=tool, action=action, ok=True,
                    disks=[{**disk, "tx_id": tx, "status": "compacted" if write else "audit",
                            "decision_point": "publish_verified" if write else None}],
                    ledger=dict(logical_saved_bytes=89 if write else 0, retained_backup_bytes=100 if write else 0,
                                net_volume_freed_bytes=-11 if write else 0, system_allocated_saved_bytes=0),
                    summary={"EstimatedSavingsBytes": 89}, backups_created=[backup] if write else [])

    def compact(self, **params):
        return OpsRequest(kind="disk_compact", core_ids=["lab"],
                          params=params or {"node_ids": [0], "shutdown_mode": "graceful_now"})

    async def tick(self, *, finish=False):
        self.ops._advance()
        await asyncio.gather(*self.ops._rpc_tasks.values())
        if finish:
            await asyncio.gather(*self.executor._active)
            for event in self.executor.events():
                await self.ops.receive_event(self.conn, event)
                self.executor.ack(event)

    async def test_schedule_window_due_once_after_restart_and_skips_missed_window(self):
        self.config.ops = replace(self.config.ops, disk_compact_schedule=DiskCompactScheduleConfig(
            enabled=True, interval_days=3, target_node_ids=(0,)))
        await self.ops.schedule_disks(DAY.replace(hour=7))
        self.assertIsNone(self.db.last_disk_cycle("lab"))
        await self.ops.schedule_disks(DAY)
        original = self.db.last_disk_cycle("lab")
        self.assertEqual(original["schedule_cycle_key"], "lab:2026-12-22:05:00")
        self.ops.cancel(original["id"])
        await self.tick()
        self.ops = OpsService(self.db, self.registry, self.center, Mock())
        self.ops.restore()
        await self.ops.schedule_disks(DAY)
        await self.ops.schedule_disks(DAY + timedelta(days=3, hours=3))
        self.assertEqual(self.db.last_disk_cycle("lab")["id"], original["id"])
        await self.ops.schedule_disks(DAY + timedelta(days=4))
        self.assertEqual(self.db.last_disk_cycle("lab")["schedule_cycle_key"], "lab:2026-12-26:05:00")

    async def test_schedule_maintenance_conflict_is_blocked_and_retried_next_round(self):
        self.config.ops = replace(self.config.ops, disk_compact_schedule=DiskCompactScheduleConfig(
            enabled=True, interval_days=3, target_node_ids=(0,)))
        with patch.object(self.ops, "_submit_disk", side_effect=[
            MaintenanceConflict("busy"),
            None,
        ]) as submit:
            await self.ops.schedule_disks(DAY)
            self.assertEqual(self.ops._schedule_blocked["lab"], "maintenance_overlap")
            await self.ops.schedule_disks(DAY + timedelta(minutes=1))
        self.assertEqual(submit.await_count, 2)
        self.assertNotEqual(self.ops._schedule_blocked.get("lab"), "maintenance_overlap")

    async def test_soft_drain_preserves_intent_then_retires_gracefully_at_timeout(self):
        for intent in ("paused", "stopped"):
            with self.subTest(intent=intent):
                self.center.lifecycle = intent
                self.running()
                job, = (await self.ops.submit(self.compact(node_ids=[0], shutdown_mode="soft_drain",
                                                          drain_timeout_minutes=1)))["jobs"]
                await self.tick()
                self.assertTrue(self.center.admission.host_is_draining("lab"))
                self.assertEqual(self.center.admission.regular_slots("lab"), 0)
                self.runtime.shutdown.assert_not_awaited()
                self.kit.invoke.assert_not_awaited()
                with self.db._write() as db:
                    db.execute("UPDATE ops_jobs SET created_at=? WHERE id=?",
                               ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(), job["id"]))
                await self.tick(finish=True)
                await self.tick(finish=True)
                self.runtime.shutdown.assert_awaited_once_with(0)
                self.assertEqual(self.ops.get(job["id"])["status"], "succeeded")
                self.assertFalse(self.center.admission.host_is_draining("lab"))
                self.assertEqual(self.center.lifecycle, intent)
                self.runtime.shutdown.reset_mock()
                self.kit.invoke.reset_mock()
        for command in (self.center.pause, self.center.start, self.center.resume):
            command.assert_not_awaited()

    async def test_window_tail_and_cancel_leave_current_single_disk_to_finish(self):
        self.running(False)
        entered, finish = asyncio.Event(), asyncio.Event()
        async def invoke(*args, **kwargs):
            entered.set()
            await finish.wait()
            return await self.tool(*args, **kwargs)
        self.kit.invoke.side_effect = invoke
        end = datetime.now(timezone.utc) + timedelta(minutes=3)
        job, = (await self.ops._submit_disk(self.compact(), window_end=end))["jobs"]
        await self.tick()
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual(self.kit.invoke.await_count, 1)
        args = self.kit.invoke.call_args.args
        self.assertIn("-Execute", args)
        self.assertEqual(args[args.index("-VmUuid") + 1], VM)
        self.assertEqual(args[args.index("-DiskPath") + 1], self.disk_rows[0]["disk_path"])
        self.assertEqual(args[args.index("-InstallId") + 1], "lab")
        self.assertNotIn("-TxJournalDir", args)
        for unapproved in ("-Indices", "-Targets", "-AllowLiveFileChanges", "-SkipVBoxImg"):
            self.assertNotIn(unapproved, args)
        reply = await self.executor.command("ops_cancel", {"job_id": job["id"]})
        self.assertTrue(reply["deferred_critical_section"])
        finish.set()
        await asyncio.gather(*self.executor._active)
        for event in self.executor.events():
            await self.ops.receive_event(self.conn, event)
        with patch("backend.ops_service.window_open", return_value=False):
            await self.tick()
        self.assertEqual(self.kit.invoke.await_count, 1)
        done = self.ops.get(job["id"])
        self.assertEqual(done["items"][1]["error_code"], "maintenance_window_ending")
        self.assertEqual(len(self.db.disks("lab")["backups"]), 1)

    async def test_external_multiboxer_blocks_without_stopping_instances(self):
        self.running()
        self.runtime.processes.return_value = [{"name": "dnmultiplayerex.exe"}]
        job, = (await self.ops.submit(self.compact()))["jobs"]
        await self.tick()
        async with asyncio.timeout(2):
            while not any(e["phase"] == "host_blocked" for e in self.executor.events()):
                await asyncio.sleep(.01)
        for event in self.executor.events():
            await self.ops.receive_event(self.conn, event)
        self.assertEqual((await self.ops.disks("lab"))["schedule_state"]["blocked_reason"], "external_instance_manager")
        await self.executor.command("ops_cancel", {"job_id": job["id"]})
        self.runtime.shutdown.assert_not_awaited()
        self.kit.invoke.assert_not_awaited()

    async def test_compact_v1_and_unsafe_parameters_are_rejected(self):
        app = FastAPI()
        app.include_router(make_ops_router(lambda: SimpleNamespace(jobs=self.ops), lambda: self.registry, lambda: None))
        self.conn.capabilities["disk_tx_protocol_version"] = 1
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = self.compact().model_dump(exclude_none=True)
            preview = await client.post("/ops/jobs/preview", json=body)
            self.assertEqual(preview.json()["conflicts"][0]["code"], "disk_tx_protocol_unsupported")
            self.assertEqual((await client.post("/ops/jobs", json=body)).status_code, 409)
            for kind in ("disk_audit", "disk_compact"):
                for field in ("allow_live_file_changes", "skip_vbox_img"):
                    body["kind"] = kind
                    body["params"][field] = False
                    self.assertEqual((await client.post("/ops/jobs/preview", json=body)).status_code, 422)
                    del body["params"][field]
            body["kind"] = "disk_backup_cleanup"
            body["params"] = {"backup_ids": ["a" * 32], "path": "vms/*"}
            self.assertEqual((await client.post("/ops/jobs", json=body)).status_code, 422)

    async def test_restart_holds_launch_gate_and_recover_replays_original_transaction(self):
        self.running(False)
        self.kit.invoke.side_effect = TimeoutError()
        job, = (await self.ops.submit(self.compact()))["jobs"]
        await self.tick(finish=True)
        item = self.ops.get(job["id"])["items"][0]
        self.assertEqual(item["state"], "recovery_required")
        self.assertTrue(self.executor.host_locked)
        self.assertTrue(self.center.admission.host_is_draining("lab"))
        previous = self.executor
        self.executor = OpsExecutor("lab", previous.data_dir, previous.commands,
                                    runtime=self.runtime, run=previous.run)
        self.executor._gates = previous._gates
        self.assertTrue(self.executor.host_locked)
        self.kit.invoke.side_effect = self.tool
        result = await self.ops.recover(job["id"], "all")
        self.assertFalse(result["pending_recovery"])
        args = self.kit.invoke.call_args.args
        self.assertEqual(args[1], "Recover")
        self.assertEqual(args[args.index("-TxId") + 1], item["target_key"])
        self.assertNotIn("-Execute", args)
        stored = self.db.disks("lab")
        self.assertEqual(len(stored["backups"]), 1)
        self.assertEqual(stored["kpi"], {"logical_saved_bytes": 89, "retained_backup_bytes": 100,
                                         "cumulative_net_freed_bytes": -11})
        event = self.executor.events()[0]
        self.assertEqual(self.db.merge("lab", event), (True, False))
        self.assertEqual(self.db.disks("lab")["kpi"], stored["kpi"])

    async def test_recover_clears_prewrite_dirty_ext4_no_transaction_without_deadlocking_audit(self):
        self.running(False)

        async def refuse_then_recover(tool, action, *args, **kwargs):
            disk_path = Path(args[args.index("-DiskPath") + 1])
            disk_type = args[args.index("-DiskType") + 1]
            node_id = int(disk_path.parent.name.removeprefix("leidian"))
            vm_uuid = args[args.index("-VmUuid") + 1]
            row = {
                "path": str(disk_path), "disk_path": str(disk_path),
                "node_id": node_id, "vm_uuid": vm_uuid, "disk_type": disk_type,
                "bytes_before": 100, "bytes_after": 100, "savings_bytes": 0,
            }
            if action == "Compact":
                return {
                    "schema_version": 2, "tool": tool, "action": action, "ok": False,
                    "ledger": {"logical_saved_bytes": 0, "retained_backup_bytes": 0,
                               "net_volume_freed_bytes": 0, "system_allocated_saved_bytes": 0},
                    "backups_created": [],
                    "disks": [{**row, "status": "refused",
                               "refusal_code": "dirty_ext4_with_unproven_duplicate_gte",
                               "error": "ext4 has an orphan inode pending recovery"}],
                    "error_code": "dirty_ext4_with_unproven_duplicate_gte",
                    "error": "One or more disks were refused; see disk results.",
                }
            if action == "Recover":
                return {
                    "schema_version": 2, "tool": tool, "action": action, "ok": True,
                    "ledger": {"logical_saved_bytes": 0, "retained_backup_bytes": 0,
                               "net_volume_freed_bytes": 0, "system_allocated_saved_bytes": 0},
                    "backups_created": [],
                    "disks": [{**row, "status": "skipped", "recovery_status": "no_transaction",
                               "decision_point": None}],
                }
            raise AssertionError(f"Audit should not re-run for no_transaction pre-write refusal: {action}")

        self.kit.invoke.side_effect = refuse_then_recover
        job, = (await self.ops.submit(self.compact()))["jobs"]
        await self.tick(finish=True)
        item = self.ops.get(job["id"])["items"][0]
        self.assertEqual(item["state"], "recovery_required")
        self.assertEqual(item["error_code"], "dirty_ext4_with_unproven_duplicate_gte")

        result = await self.ops.recover(job["id"], "all")
        self.assertTrue(result["ok"])
        self.assertTrue(result["recovered"])
        self.assertFalse(result["pending_recovery"])
        recovered_item = self.ops.get(job["id"])["items"][0]
        self.assertEqual(recovered_item["state"], "failed")
        self.assertEqual(recovered_item["error_code"], "dirty_ext4_with_unproven_duplicate_gte")

    async def test_cleanup_needs_verified_boot_and_uses_disk_scoped_slotless_admission(self):
        self.running(False)
        job, = (await self.ops.submit(self.compact()))["jobs"]
        await self.tick(finish=True)
        stored = self.db.disks("lab")
        row, = stored["backups"]
        cleanup = OpsRequest(kind="disk_backup_cleanup", core_ids=["lab"], params={"backup_ids": [row["id"]]})
        self.assertEqual((await self.ops.preview(cleanup))["conflicts"][0]["code"], "backup_boot_unverified")
        self.running()
        reports = await self.executor.disks.boot_reports()
        self.ops.observe_gate(self.conn, {"disk_boot_reports": reports})
        self.assertTrue(self.db.disks("lab")["backups"][0]["post_replace_boot_verified"])
        self.assertEqual((await self.ops.preview(cleanup))["conflicts"][0]["code"], "backup_target_running")
        self.running(False)
        with self.db._write() as db:
            db.execute("UPDATE ops_items SET state='recovery_required' WHERE id=?", (row["source_item_id"],))
        self.assertIn("recovery_required", [c["code"] for c in (await self.ops.preview(cleanup))["conflicts"]])
        with self.db._write() as db:
            db.execute("UPDATE ops_items SET state='succeeded' WHERE id=?", (row["source_item_id"],))
        unknown = OpsRequest(kind="disk_backup_cleanup", core_ids=["lab"], params={"backup_ids": ["a" * 32]})
        self.assertEqual((await self.ops.preview(unknown))["conflicts"][0]["code"], "backup_not_retained")
        self.assertTrue((await self.ops.preview(cleanup))["ok"])  # sdcard job item is queued
        queued, = (await self.ops.submit(cleanup))["jobs"]
        self.assertEqual(queued["mode"], "slotless")
        self.assertEqual(self.center.admission.snapshot()["maintenance_occupied"], 0)
        self.assertIn("maintenance_overlap", [c["code"] for c in (await self.ops.preview(self.compact()))["conflicts"]])
        forged = {**row, "post_replace_boot_verified": True, "host_rel_key": "../data.vmdk.bak"}
        with self.assertRaisesRegex(ValueError, "受管目录"):
            await self.executor.disks.cleanup(None, {"_backup": forged}, self.gate)
        self.assertEqual(self.ops.get(job["id"])["status"], "running")

    async def test_pruning_keeps_cycle_recovery_and_retained_backup_sources(self):
        self.running(False)
        job, = (await self.ops.submit(self.compact()))["jobs"]
        await self.tick(finish=True)
        await self.tick(finish=True)
        anchor, = self.db.create("disk_compact", "host_exclusive", {"lab": ["cycle"]}, {},
                                source="schedule", schedule_cycle_key="lab:2026-12-22:05:00")["jobs"]
        required, = self.db.create("noop_host", "host_exclusive", {"lab": ["lab"]}, {})["jobs"]
        awaiting, = self.db.create("noop_host", "host_exclusive", {"lab": ["lab"]}, {})["jobs"]
        with self.db._write() as db:
            for current in (required, awaiting):
                phase = "recovery_required" if current is required else "running"
                db.execute("UPDATE ops_items SET state=?,wait_reason='awaiting_reconciliation' WHERE job_id=?",
                           (phase, current["id"]))
            db.execute("UPDATE ops_items SET state='succeeded' WHERE job_id=?", (anchor["id"],))
            db.execute("UPDATE ops_jobs SET status='succeeded' WHERE id=?", (anchor["id"],))
        old = None
        for i in range(201):
            new, = self.db.create("noop", "slotless", {"lab": ["lab"]}, {})["jobs"]
            old = old or new
            self.db.request_cancel(new["id"])
            self.db.cancel_queued(self.db.get(new["id"])["items"][0]["id"])
        self.assertEqual(self.db.prune(), 1)
        self.assertIsNone(self.db.get(old["id"]))
        for preserved in (job, anchor, awaiting, required):
            self.assertIsNotNone(self.db.get(preserved["id"]))
        with closing(self.db.connect()) as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM ops_jobs WHERE id=?", (job["id"],))
