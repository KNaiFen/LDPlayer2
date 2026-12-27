from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
import stat
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from backend import api
from backend.notifications import NotificationService, NotificationStateStore
from ldplayer2_core.config import (
    CoreOpsConfig, NotificationDefaults, NotificationEmailConfig, NotificationPolicy, NotificationScope,
    NotificationSettings, NotificationTrigger, core_ops_to_raw, parse_core_ops, parse_notifications,
)
from ldplayer2_core.config_recovery import atomic_write_bytes
from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from ldplayer2_core.vm_config_guard import (
    ConfigGuardError, VMConfigGuard, compute_semantic_hash, decode_ld_config_bytes, diff_vm_config,
    normalize_vm_config_patch, validate_vm_config_health,
)
from run_core_agent import CoreAgent
from tests.backend_isolation import activate_backend_test_isolation
from tests.helpers import FakeCommands, auth_headers, frozen_datetime, make_config, today_at_noon
from tests.test_core_agent_test_mode import test_config as agent_config


ROOT_KEY = "basicSettings.rootMode"


def corrupt_blob(path: Path, data: bytes) -> None:
    if path.exists():
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
    path.write_bytes(data)


def healthy_config():
    return {
        "advancedSettings.cpuCount": 4,
        "advancedSettings.memorySize": 2048,
        "advancedSettings.resolution": {"width": 1280, "height": 720},
        "advancedSettings.resolutionDpi": 240,
        "basicSettings.adbDebug": 1,
        ROOT_KEY: False,
        "basicSettings.isForceLandscape": True,
        "statusSettings.playerName": "雷电模拟器-1",
        "propertySettings.phoneIMEI": "fixture-imei",
        "propertySettings.phoneAndroidId": "fixture-android-id",
        "propertySettings.macAddress": "fixture-mac",
        "basicSettings.left": 0,
    }


class InstallFixture:
    def __init__(self, root):
        self.root = root
        self.install = root / "ld5"
        self.live_dir = self.install / "vms" / "config"
        self.live_dir.mkdir(parents=True)
        self.live = self.live_dir / "leidian1.config"
        self.global_config = self.live_dir / "leidians.config"
        self.events = []
        self.guard = VMConfigGuard(root / "data", self.install,
                                   on_event=lambda action, **values: self.events.append((action, values)))

    def write(self, raw=None, *, encoding="utf-8"):
        data = json.dumps(healthy_config() if raw is None else raw, ensure_ascii=False).encode(encoding)
        self.live.write_bytes(data)
        return data

    def bind_uuid(self):
        identity = str(uuid4())
        file = self.install / "vms" / "leidian1" / "leidian.vbox"
        file.parent.mkdir(exist_ok=True)
        file.write_text(f'<VirtualBox><Machine uuid="{{{identity}}}" /></VirtualBox>', encoding="utf-8")
        return file, identity


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.fx = InstallFixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.guard = self.fx.guard

    def ready(self, **kwargs):
        self.guard.ensure_ready_for_launch(1, **{"is_node_running": False, "host_idle": True, **kwargs})

    def row(self):
        return self.guard.inspect(1)["items"][0]

    def test_encoding_semantic_hash_and_typed_diff(self):
        raw = healthy_config()
        for encoding in ("utf-8-sig", "gbk"):
            self.assertEqual(decode_ld_config_bytes(self.fx.write(raw, encoding=encoding)), raw)
        ignored = {f"basicSettings.{key}": 5 for key in ("left", "top", "width", "height", "realWidth", "realHeigh")}
        windowed = {**raw, **ignored}
        self.assertEqual(compute_semantic_hash(raw), compute_semantic_hash(windowed))
        current = {**windowed, "basicSettings.adbDebug": True}
        self.assertNotEqual(compute_semantic_hash(raw), compute_semantic_hash(current))
        self.assertEqual(diff_vm_config(raw, current), (1, [{
            "key": "basicSettings.adbDebug", "baseline": 1, "current": True, "change": "modified",
        }]))
        self.assertEqual(diff_vm_config({"nested": [1]}, {"nested": [True]})[0], 1)
        count, rows = diff_vm_config({}, {str(i): i for i in range(60)})
        self.assertEqual((count, len(rows)), (60, 50))

    def test_health_rejects_skeleton_and_invalid_json(self):
        summary, warnings = validate_vm_config_health(healthy_config())
        self.assertEqual(summary, {"player_name": "雷电模拟器-1", "cpu_count": 4, "memory_size": 2048,
                                   "resolution": "1280x720@240", "adb_debug": 1,
                                   "root_mode": False, "force_landscape": True})
        self.assertTrue(warnings)
        skeleton = {**{f"window.{i}": 0 for i in range(20)}, "statusSettings.playerName": "雷电模拟器", ROOT_KEY: False}
        self.assertEqual(len(skeleton), 22)
        for data in (self.fx.write(skeleton), b"", b"{", b"[]", b'{"cpu":NaN}'):
            with self.subTest(data=data):
                self.fx.live.write_bytes(data)
                self.assertFalse(self.guard.enroll([1])[0]["ok"])
                self.assertFalse(self.guard.manifest_path.exists())
        with self.assertRaisesRegex(ValueError, "cpuCount"):
            validate_vm_config_health({**healthy_config(), "advancedSettings.cpuCount": True})

    def test_blob_precedes_manifest_and_interrupted_commit_preserves_previous_baseline(self):
        original = self.fx.write()
        self.assertTrue(self.guard.enroll([1])[0]["ok"])
        old_blob = self.guard.blobs / f"{sha256(original).hexdigest()}.config"
        old_manifest = self.guard.manifest_path.read_bytes()
        self.assertFalse(old_blob.stat().st_mode & 0o200)
        new = self.fx.write({**healthy_config(), "advancedSettings.cpuCount": 8})
        new_blob = self.guard.blobs / f"{sha256(new).hexdigest()}.config"

        def fail_commit(path, data):
            if path == self.guard.manifest_path:
                self.assertEqual(new_blob.read_bytes(), new)
                self.assertTrue(old_blob.exists())
                raise OSError("fixture: interruption before manifest replace")
            atomic_write_bytes(path, data)

        with patch("ldplayer2_core.vm_config_guard.atomic_write_bytes", side_effect=fail_commit):
            with self.assertRaisesRegex(OSError, "interruption"):
                self.guard.enroll([1], adopt=True)
        self.assertEqual(self.guard.manifest_path.read_bytes(), old_manifest)
        self.ready()
        self.assertEqual(self.fx.live.read_bytes(), original)
        self.assertTrue(old_blob.exists())
        self.assertFalse(new_blob.exists())
        self.fx.write({**healthy_config(), "advancedSettings.cpuCount": 8})
        self.assertTrue(self.guard.enroll([1], adopt=True)[0]["ok"])
        self.assertFalse(old_blob.exists())
        self.assertTrue(new_blob.exists())
        self.assertFalse(new_blob.stat().st_mode & 0o200)

    def test_recovery_revalidates_raw_semantic_and_health_before_touching_live(self):
        for corruption in ("raw", "semantic", "health"):
            with self.subTest(corruption=corruption):
                original = self.fx.write()
                self.assertTrue(self.guard.enroll([1], adopt=True)[0]["ok"])
                entry = json.loads(self.guard.manifest_path.read_bytes())
                row = entry["nodes"]["1"]
                if corruption == "raw":
                    corrupt_blob(self.guard.blobs / f"{row['blob_sha256']}.config", original + b" ")
                elif corruption == "semantic":
                    row["semantic_hash"] = "0" * 64
                else:
                    poisoned = {"format": "22-key stub"}
                    data = json.dumps(poisoned).encode()
                    row.update(blob_sha256=sha256(data).hexdigest(), semantic_hash=compute_semantic_hash(poisoned))
                    corrupt_blob(self.guard.blobs / f"{row['blob_sha256']}.config", data)
                self.guard.manifest_path.write_text(json.dumps(entry), encoding="utf-8")
                self.fx.live.write_bytes(b"damaged")
                for restore in (self.ready, lambda: self.guard.restore(1)):
                    with self.assertRaises(ConfigGuardError) as raised:
                        restore()
                    self.assertEqual(raised.exception.error_code, "config_guard_restore_failed")
                    self.assertEqual(self.fx.live.read_bytes(), b"damaged")

    def test_uuid_match_recreated_missing_and_unreadable(self):
        vbox, identity = self.fx.bind_uuid()
        original = self.fx.write()
        self.assertTrue(self.guard.enroll([1])[0]["ok"])
        self.assertEqual(self.row()["vm_uuid"], identity)
        self.ready()
        self.fx.bind_uuid()
        self.fx.live.write_bytes(b"drift")
        with self.assertRaises(ConfigGuardError) as raised:
            self.ready()
        self.assertEqual(raised.exception.error_code, "config_guard_unmanaged")
        self.assertEqual(raised.exception.detail["reason"], "vm_uuid_mismatch")
        self.assertEqual(self.row()["status"], "vm_uuid_mismatch")
        vbox.unlink()
        for broken in (None, "<VirtualBox"):
            if broken:
                vbox.write_text(broken, encoding="utf-8")
            with self.assertRaisesRegex(ConfigGuardError, "无法读取实例 leidian.vbox") as raised:
                self.ready()
            self.assertEqual(raised.exception.error_code, "config_guard_restore_failed")
            self.assertEqual(self.fx.live.read_bytes(), b"drift")
        self.fx.live.write_bytes(original)
        self.assertFalse(self.guard.enroll([1], adopt=True)[0]["ok"])

    def test_circuit_reset_adopt_and_archive_retention(self):
        original = self.fx.write()
        self.guard.enroll([1])
        for _ in range(2):
            self.fx.live.write_bytes(b"broken")
            self.ready()
        self.fx.live.write_bytes(b"third")
        with self.assertRaises(ConfigGuardError) as raised:
            self.ready()
        self.assertEqual(raised.exception.error_code, "config_guard_circuit_open")
        self.assertEqual(self.fx.live.read_bytes(), b"third")
        self.assertTrue(self.row()["circuit_open"])
        self.assertEqual(self.fx.events[-1][0], "config_guard_circuit_open")
        self.guard.reset_circuit([1])
        self.ready()
        self.assertEqual(self.row()["consecutive_restores"], 1)
        self.ready()
        self.assertEqual(self.row()["consecutive_restores"], 0)
        for number in range(7):
            self.fx.live.write_bytes(f"broken {number}".encode())
            self.ready()
            self.ready()
        self.assertEqual(self.fx.live.read_bytes(), original)
        copies = list((self.guard.directory / "corrupt_archive").glob("leidian1.*.config"))
        self.assertEqual({file.read_bytes() for file in copies}, {f"broken {i}".encode() for i in range(2, 7)})
        for _ in range(3):
            self.fx.live.write_bytes(b"damaged again")
            if self.row()["consecutive_restores"] == 2:
                with self.assertRaises(ConfigGuardError):
                    self.ready()
            else:
                self.ready()
        self.assertTrue(self.row()["circuit_open"])
        self.guard.restore(1)
        self.assertFalse(self.row()["circuit_open"])
        self.assertEqual(self.row()["consecutive_restores"], 0)
        self.ready()
        for _ in range(3):
            self.fx.live.write_bytes(b"damaged thrice")
            if self.row()["consecutive_restores"] == 2:
                with self.assertRaises(ConfigGuardError):
                    self.ready()
            else:
                self.ready()
        self.assertTrue(self.row()["circuit_open"])
        self.fx.write({**healthy_config(), "advancedSettings.cpuCount": 6})
        self.assertTrue(self.guard.enroll([1], adopt=True)[0]["ok"])
        self.assertFalse(self.row()["circuit_open"])
        self.ready()

    def test_global_repair_idle_only_and_no_empty_baseline(self):
        self.fx.write()
        self.fx.global_config.write_bytes(b"{}")
        self.guard.enroll([1])
        self.assertFalse(self.guard.inspect()["global_config"]["has_backup"])
        good = b'{"players":["fixture"]}'
        self.fx.global_config.write_bytes(good)
        self.guard.enroll([1], adopt=True)
        self.fx.global_config.write_bytes(b"{}")
        self.guard.enroll([1], adopt=True)
        with self.assertRaises(ConfigGuardError):
            self.guard.ensure_ready_for_launch(2, is_node_running=False, host_idle=True)
        self.assertEqual(self.fx.global_config.read_bytes(), b"{}")
        with self.assertRaisesRegex(ConfigGuardError, "仍有运行中的实例"):
            self.ready(host_idle=False)
        self.assertEqual(self.fx.global_config.read_bytes(), b"{}")
        self.ready()
        self.assertEqual(self.fx.global_config.read_bytes(), good)
        self.assertEqual(self.fx.events[-1][1]["detail"]["reason"], "global_config_corrupt")

    def test_normalize_vm_config_patch_bounds_and_types(self):
        valid = normalize_vm_config_patch({
            "cpu_count": 2,
            "memory_size": 3072,
            "resolution": {"width": 960, "height": 540},
            "resolution_dpi": 160,
            "root_mode": True,
            "force_landscape": False,
            "auto_rotate": True,
            "lock_window": False,
            "adb_debug": 2,
        })
        self.assertEqual(valid["cpu_count"], 2)
        self.assertEqual(valid["memory_size"], 3072)
        self.assertEqual(valid["resolution"], {"width": 960, "height": 540})
        for invalid in (
            None, [], {},
            {"unknown_key": 1},
            {"cpu_count": 0}, {"cpu_count": 17}, {"cpu_count": True}, {"cpu_count": "2"},
            {"memory_size": 256}, {"memory_size": 16385}, {"memory_size": False},
            {"resolution": {"width": 1280}},
            {"resolution": {"width": 319, "height": 720}},
            {"resolution": {"width": 1280, "height": 4000}},
            {"resolution": {"width": 1280, "height": 720, "extra": 1}},
            {"resolution_dpi": 100}, {"resolution_dpi": 641}, {"resolution_dpi": True},
            {"root_mode": 1}, {"force_landscape": "true"}, {"auto_rotate": 0}, {"lock_window": None},
            {"adb_debug": 0}, {"adb_debug": 3}, {"adb_debug": True},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_vm_config_patch(invalid)

    def test_update_node_config_enrolled_unmanaged_noop_rollback_and_rejections(self):
        self.fx.bind_uuid()
        raw = {**healthy_config(), "basicSettings.left": 123, "basicSettings.autoRotate": False}
        self.fx.write(raw, encoding="gbk")

        # Unmanaged healthy node updates live config while staying unmanaged.
        res_unmanaged = self.guard.update_node_config(1, {"memory_size": 3072, "cpu_count": 2, "auto_rotate": True})
        self.assertTrue(res_unmanaged["ok"])
        self.assertEqual(set(res_unmanaged["changed_keys"]), {
            "advancedSettings.memorySize", "advancedSettings.cpuCount", "basicSettings.autoRotate",
        })
        live_after = decode_ld_config_bytes(self.fx.live.read_bytes())
        self.assertEqual(live_after["advancedSettings.memorySize"], 3072)
        self.assertEqual(live_after["advancedSettings.cpuCount"], 2)
        self.assertIs(live_after["basicSettings.autoRotate"], True)
        self.assertEqual(live_after["basicSettings.left"], 123)
        self.assertEqual(live_after["propertySettings.phoneIMEI"], "fixture-imei")
        row = self.row()
        self.assertEqual(row["status"], "unmanaged")
        self.assertEqual(row["current_config"]["memory_size"], 3072)
        self.assertEqual(row["current_config"]["cpu_count"], 2)
        self.assertIs(row["current_config"]["auto_rotate"], True)
        self.assertIsNone(row["current_config"]["lock_window"])

        # Enroll then update: updates both live and golden baseline in sync.
        self.assertTrue(self.guard.enroll([1])[0]["ok"])
        old_blob = self.row()["blob_sha256"]
        res_enrolled = self.guard.update_node_config(1, {
            "memory_size": 1536,
            "resolution": {"width": 960, "height": 540},
            "resolution_dpi": 160,
            "root_mode": True,
            "lock_window": True,
            "adb_debug": 2,
        })
        self.assertTrue(res_enrolled["ok"])
        self.assertEqual(len(res_enrolled["changed_keys"]), 6)
        row = self.row()
        self.assertEqual(row["status"], "healthy")
        self.assertEqual(row["diff_count"], 0)
        self.assertNotEqual(row["blob_sha256"], old_blob)
        self.assertEqual(row["summary"]["memory_size"], 1536)
        self.assertEqual(row["summary"]["resolution"], "960x540@160")
        self.assertIs(row["summary"]["root_mode"], True)
        self.assertEqual(row["summary"]["adb_debug"], 2)
        self.assertIs(row["current_config"]["lock_window"], True)
        self.ready()

        # Idempotent no-op when values already match.
        blob_before = self.row()["blob_sha256"]
        noop = self.guard.update_node_config(1, {"memory_size": 1536, "root_mode": True})
        self.assertEqual((noop["ok"], noop["changed_keys"]), (True, []))
        self.assertEqual(self.row()["blob_sha256"], blob_before)

        # Failed manifest commit rolls back live file so live and baseline remain consistent.
        before_bytes = self.fx.live.read_bytes()

        def fail_manifest_commit(path, data):
            if path == self.guard.manifest_path:
                raise OSError("fixture: commit failed")
            atomic_write_bytes(path, data)

        with patch("ldplayer2_core.vm_config_guard.atomic_write_bytes", side_effect=fail_manifest_commit):
            with self.assertRaisesRegex(OSError, "commit failed"):
                self.guard.update_node_config(1, {"memory_size": 4096})
        self.assertEqual(self.fx.live.read_bytes(), before_bytes)
        self.assertEqual(self.row()["status"], "healthy")

        # Rejects drifted node.
        self.fx.write({**decode_ld_config_bytes(before_bytes), "advancedSettings.cpuCount": 8})
        with self.assertRaisesRegex(ValueError, "已漂移"):
            self.guard.update_node_config(1, {"memory_size": 4096})

        # Rejects circuit_open node.
        for _ in range(3):
            self.fx.live.write_bytes(b"corrupted")
            if self.row()["consecutive_restores"] == 2:
                with self.assertRaises(ConfigGuardError):
                    self.ready()
            else:
                self.ready()
        self.fx.live.write_bytes(before_bytes)
        with self.assertRaisesRegex(ValueError, "已熔断"):
            self.guard.update_node_config(1, {"memory_size": 4096})
        self.guard.reset_circuit([1])

        # Rejects vm_uuid_mismatch.
        self.fx.bind_uuid()
        with self.assertRaisesRegex(ValueError, "已重建"):
            self.guard.update_node_config(1, {"memory_size": 4096})

        # Rejects corrupt / missing files.
        self.guard.unenroll([1])
        self.fx.live.write_bytes(b"{broken")
        with self.assertRaisesRegex(ValueError, "损坏"):
            self.guard.update_node_config(1, {"memory_size": 4096})
        self.fx.live.unlink()
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.guard.update_node_config(1, {"memory_size": 4096})


class CoreGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fx = InstallFixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        base = agent_config()
        self.config = replace(base, paths=replace(base.paths, ldconsole=str(self.fx.install / "ldconsole.exe")),
                              ops=CoreOpsConfig(vm_config_guard_enabled=True))
        self.agent = CoreAgent(self.config, config_path=self.fx.root / "core_agent.json")
        self.addCleanup(self.agent.close)
        self.guard = self.agent.config_guard
        self.rows = {i: LDPlayerProcessRecord(i, "fixture", False, None, None) for i in (1, 2)}
        self.agent.runtime.list2 = AsyncMock(side_effect=lambda: self.rows.copy())

    async def test_unmanaged_reboot_precheck_releases_gate_and_preserves_running_vm(self):
        self.rows[1] = replace(self.rows[1], android_started=True)
        self.agent.runtime.shutdown = AsyncMock()
        tasks = [asyncio.create_task(asyncio.Event().wait()) for _ in range(2)]
        self.agent._boot_flow_tasks[1], self.agent._signal_watch_tasks[1] = tasks

        async def cleanup():
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        socket = SimpleNamespace(send=AsyncMock())
        await self.agent._process_command_message(socket, {
            "command": "reboot", "payload": {"node_id": 1}, "request_id": "guard-test",
            "idempotency_key": "guard-test", "deadline_unix_ms": int((time.time() + 10) * 1000),
        })
        result = json.loads(socket.send.await_args.args[0])
        self.assertEqual((result["ok"], result["error_code"], result["vm_touched"]),
                         (False, "config_guard_unmanaged", False))
        self.assertNotIn(1, self.agent.ops.gate._regular)
        self.assertFalse(self.agent.ops.gate._watchers)
        self.agent.runtime.shutdown.assert_not_awaited()
        self.assertIs(self.agent._boot_flow_tasks[1], tasks[0])
        self.assertIs(self.agent._signal_watch_tasks[1], tasks[1])
        self.assertTrue(all(not task.done() and not task.cancelling() for task in tasks))

    async def test_reboot_samples_again_and_restores_after_shutdown(self):
        original = self.fx.write()
        self.guard.enroll([1])
        self.rows[1] = replace(self.rows[1], android_started=True)

        async def stop(index):
            self.assertEqual(index, 1)
            self.assertTrue(self.agent.runtime.launch_lock.locked())
            self.fx.live.write_bytes(b"damaged by stop")
            self.rows[1] = replace(self.rows[1], android_started=False)

        async def run(argv, **_):
            self.assertEqual(argv[1:], ["launch", "--index", "1"])
            self.assertEqual(self.fx.live.read_bytes(), original)
            return "launched"

        self.agent.runtime.shutdown = AsyncMock(side_effect=stop)
        self.agent.runtime.run = AsyncMock(side_effect=run)
        self.assertEqual(await self.agent.commands.reboot(1), "launched")
        self.agent.runtime.list2.assert_awaited_once()
        self.assertEqual(self.guard.inspect(1)["items"][0]["restore_count"], 1)

    async def test_reboot_failure_after_stop_has_distinct_wire_state(self):
        data = self.fx.write()
        self.guard.enroll([1])
        corrupt_blob(self.guard.blobs / f"{sha256(data).hexdigest()}.config", b"bad baseline")
        self.fx.live.write_bytes(b"damaged")
        self.agent.runtime.shutdown = AsyncMock()
        self.agent.runtime.run = AsyncMock()
        with self.assertRaises(ConfigGuardError) as raised:
            await self.agent.commands.reboot(1)
        error = raised.exception
        self.assertEqual(error.error_code, "config_guard_restore_failed_after_stop")
        self.assertTrue(error.vm_touched)
        self.assertFalse(error.release_launch_gate)
        self.agent.runtime.run.assert_not_awaited()

    async def test_manual_restore_refuses_running_missing_and_occupied_nodes(self):
        original = self.fx.write()
        self.guard.enroll([1])
        self.fx.live.write_bytes(b"damage")
        self.rows[1] = replace(self.rows[1], starting=True)
        payload = {"action": "restore", "node_ids": [1, 88]}
        result = await self.agent._handle_command("config_guard_mutate", payload)
        self.assertEqual([row["ok"] for row in result["results"]], [False, False])
        self.assertIn("尚未停机", result["results"][0]["error"])
        self.assertIn("找不到", result["results"][1]["error"])
        self.rows[1] = replace(self.rows[1], starting=False)
        gate = self.agent.ops.gate
        self.assertTrue(gate.acquire_regular(1))
        self.assertFalse((await self.agent._handle_command("config_guard_mutate", payload))["results"][0]["ok"])
        gate.release_regular(1)
        gate.state, gate.members = "holding_maintenance", (1,)
        self.assertFalse((await self.agent._handle_command("config_guard_mutate", payload))["results"][0]["ok"])
        self.assertEqual(self.fx.live.read_bytes(), b"damage")
        gate.state, gate.members = "idle", ()
        self.assertTrue((await self.agent._handle_command("config_guard_mutate", payload))["results"][0]["ok"])
        self.assertEqual(self.fx.live.read_bytes(), original)

    async def test_core_update_config_enforces_idle_gate_and_updates_baseline(self):
        self.fx.write()
        self.guard.enroll([1])
        self.assertIs(self.agent._capabilities()["vm_config_guard_edit"], True)
        payload = {"action": "update_config", "node_ids": [1, 88], "config_patch": {"memory_size": 3072, "cpu_count": 2}}

        # Running/starting node and unknown node are rejected.
        self.rows[1] = replace(self.rows[1], android_started=True)
        res = await self.agent._handle_command("config_guard_mutate", payload)
        self.assertEqual([row["ok"] for row in res["results"]], [False, False])
        self.assertIn("尚未停机", res["results"][0]["error"])
        self.assertIn("找不到", res["results"][1]["error"])

        # Launch gate occupation blocks update.
        self.rows[1] = replace(self.rows[1], android_started=False)
        gate = self.agent.ops.gate
        self.assertTrue(gate.acquire_regular(1))
        blocked = await self.agent._handle_command("config_guard_mutate", payload)
        self.assertFalse(blocked["results"][0]["ok"])
        self.assertIn("占位", blocked["results"][0]["error"])
        gate.release_regular(1)

        # Idle node succeeds and keeps golden baseline healthy.
        ok_res = await self.agent._handle_command("config_guard_mutate", {
            "action": "update_config", "node_ids": [1], "config_patch": {"memory_size": 3072, "cpu_count": 2},
        })
        self.assertTrue(ok_res["results"][0]["ok"])
        inspected = self.guard.inspect(1)["items"][0]
        self.assertEqual(inspected["status"], "healthy")
        self.assertEqual((inspected["summary"]["cpu_count"], inspected["summary"]["memory_size"]), (2, 3072))

    async def test_apk_root_restores_gbk_and_updates_only_root_key(self):
        raw = healthy_config()
        self.fx.write(raw, encoding="gbk")
        self.guard.enroll([1])
        self.fx.write({**raw, "advancedSettings.cpuCount": 32}, encoding="gbk")
        ops = self.agent.ops
        gate = ops.gate
        gate.state, gate.members = "holding_maintenance", (1,)
        gate.deadline = asyncio.get_running_loop().time() + 60
        ops.artifact_cache.use = lambda *_: nullcontext(self.fx.root / "fixture.apk")
        ops.disks.record_boot = lambda _: None

        async def run(argv, **_):
            if argv[1] == "launch":
                self.assertEqual(decode_ld_config_bytes(self.fx.live.read_bytes()), {**raw, ROOT_KEY: True})
                self.rows[1] = replace(self.rows[1], android_started=True)
            return ""

        self.agent.runtime.run = run
        async def launch(node_id, **_kwargs):
            self.rows[node_id] = replace(self.rows[node_id], android_started=True)

        self.agent.runtime.launch = AsyncMock(side_effect=launch)
        params = {"sha256": "fixture", "size_bytes": 1, "check_or_enable_root": True,
                  "confirm_enable_instance_root": True}
        entry = {"kind": "apk_install", "target": 1, "cancel_requested": False}
        with (patch("ldplayer2_core.ops_executor.AndroidSDK.discover"),
              patch("ldplayer2_core.guest_maintenance.GuestMaintenance.connect", new=AsyncMock()),
              patch("ldplayer2_core.guest_maintenance.GuestMaintenance.shell", new=AsyncMock(return_value="1")),
              patch("ldplayer2_core.guest_maintenance.GuestMaintenance.install", new=AsyncMock(return_value={"ok": True}))):
            self.assertTrue((await ops._guest_artifact(entry, params, gate))["ok"])
        self.agent.runtime.launch.assert_awaited_once_with(1, hidden=True, skip_config_guard=True)
        row = self.guard.inspect(1)["items"][0]
        self.assertEqual((row["status"], row["restore_count"]), ("healthy", 1))
        blob = (self.guard.blobs / f"{row['blob_sha256']}.config").read_bytes()
        self.assertEqual(decode_ld_config_bytes(blob), {**raw, ROOT_KEY: True})
        self.assertIn(b"\r\n    ", blob)
        self.assertFalse(blob.endswith(b"\n"))

    async def test_test_agent_refuses_guard_commands(self):
        test_agent = CoreAgent(self.config, config_path=self.fx.root / "test.json", test_mode=True)
        self.addCleanup(test_agent.close)
        self.assertNotIn("vm_config_guard", test_agent._capabilities())
        self.assertIsNone(test_agent.config_guard)
        for command in ("config_guard_inspect", "config_guard_mutate"):
            with self.assertRaisesRegex(ValueError, "测试 Core 不允许读写真实"):
                await test_agent._handle_command(command, {})


class BackendGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        activate_backend_test_isolation()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = make_config(str(self.root / "metrics.sqlite3"))
        self.config = replace(self.config, cores=(replace(self.config.cores[0], ops=CoreOpsConfig(
            vm_config_guard_enabled=True,
        )),))
        self.registry = RemoteCoreRegistry(self.config)

    async def test_legacy_capability_omits_flag_and_capable_agent_acknowledges_it(self):
        self.assertFalse(parse_core_ops({}).vm_config_guard_enabled)
        for invalid in (1, "false", None):
            with self.assertRaises(ValueError):
                parse_core_ops({"vm_config_guard_enabled": invalid})
        self.assertTrue(core_ops_to_raw(self.config.cores[0].ops, include_vm_config_guard=False)["vm_config_guard_enabled"])
        legacy_socket = SimpleNamespace(send_text=AsyncMock(), close=AsyncMock())
        legacy = await self.registry.register("default", legacy_socket)
        await self.registry.send_config_update(legacy)
        legacy_ops = json.loads(legacy_socket.send_text.await_args.args[0])["payload"]["ops"]
        self.assertNotIn("vm_config_guard_enabled", legacy_ops)
        socket = SimpleNamespace(send_text=AsyncMock(), send=AsyncMock())
        connection = await self.registry.register("default", socket, {"vm_config_guard": True})
        await self.registry.send_config_update(connection)
        message = json.loads(socket.send_text.await_args.args[0])
        self.assertIs(message["payload"]["ops"]["vm_config_guard_enabled"], True)
        fx = InstallFixture(self.root)
        paths = replace(agent_config().paths, ldconsole=str(fx.install / "ldconsole.exe"))
        message["payload"]["paths"] = {key: getattr(paths, key) for key in paths.__dataclass_fields__}
        agent = CoreAgent(replace(agent_config(), paths=paths), config_path=self.root / "core_agent.json")
        self.addCleanup(agent.close)
        await agent._apply_config_message(socket, message)
        await self.registry.handle_message(connection, json.loads(socket.send.await_args.args[0]))
        self.assertIs(connection.capabilities["config"]["vm_config_guard_enabled"], True)
        self.assertIs(agent._capabilities()["vm_config_guard"], True)

    async def test_scheduler_backoff_keeps_80_nodes_moving_and_releases_actor_slot(self):
        config = replace(self.config, nodes=tuple(replace(self.config.nodes[0], id=i, node_id=i) for i in range(1, 81)))

        class Commands(FakeCommands):
            async def launch(self, index, core_id=None):
                if index == 1:
                    self.calls.append(("blocked", core_id, index))
                    raise RemoteCoreError("实例未纳管", error_code="config_guard_unmanaged")
                return await super().launch(index, core_id)

        commands = Commands(config)
        center = TaskCenter(commands=commands, config=config)
        self.assertEqual(center._scheduler_restart_request_severity("default"), "info")
        self.addAsyncCleanup(center._settle_runtime_workers)
        self.addCleanup(flush_sqlite_background_writes)
        self.enterContext(patch("ldplayer2_core.task_center.datetime", frozen_datetime(today_at_noon())))
        windows = center.get_active_windows()
        center._set_active_windows(windows)
        events = []
        center.set_operational_event_recorder(lambda **event: events.append(event))
        await center.launch(windows)
        self.assertEqual(commands.calls.count(("blocked", "default", 1)), 1)
        self.assertTrue(center.nodes["default:2"].status)
        self.assertNotIn("default:1", center.admission.compute_occupancy().regular)
        self.assertIn("default:1", center._config_guard_backoff_until)
        self.assertNotEqual(center._select_next_launch_candidate(windows).node.node_id, 1)
        failed = next(row for row in events if row["action"] == "scheduler_launch_failed")
        self.assertEqual(failed["payload"]["error_code"], "config_guard_unmanaged")
        with patch.object(api, "task_center", center), patch.object(api, "operational_events", OperationalEventStore(
                self.root / "scheduler-events.sqlite3")):
            api._record_config_guard_action("default", "enroll", [1], 0)
        self.assertNotIn("default:1", center._config_guard_backoff_until)

    async def test_ws_events_are_current_core_only_and_use_dedicated_email_cooldown(self):
        store = OperationalEventStore(self.root / "events.sqlite3")
        state = NotificationStateStore(self.root / "state.sqlite3")
        sender = SimpleNamespace(send=AsyncMock(return_value={"ok": True}))
        policy = NotificationPolicy("abnormal", "异常", True, "alert", "email", NotificationScope("global"),
                                    trigger=NotificationTrigger("rolling_abnormal_nodes", 60, 1))
        settings = NotificationSettings(email=NotificationEmailConfig(enabled=True, from_email="ops@example.com"),
                                        defaults=NotificationDefaults(("ops@example.com",)), policies=(policy,))
        svc = NotificationService(config=replace(self.config, notifications=settings), task_center=SimpleNamespace(),
                                  operational_events=store, state_store=state, adapter_factory=lambda *_: sender,
                                  event_recorder=api._record_event)
        old = await self.registry.register("default", SimpleNamespace(close=AsyncMock()), {"vm_config_guard": True})
        current = await self.registry.register("default", SimpleNamespace(), {"vm_config_guard": True})
        self.registry.config_guard_event_listener = api._handle_config_guard_event

        async def event(action, connection=current):
            await self.registry.handle_message(connection, {"type": "core.config_guard.event", "payload": {
                "action": action, "node_id": 1, "core_id": "untrusted", "message": "测试配置事件",
                "detail": {"reason": "semantic_drift", "changed_keys": [ROOT_KEY], "content": "private"},
            }})

        with patch.object(api, "notification_service", svc), patch.object(api, "operational_events", store):
            await event("config_guard_restore_failed", old)
            await event("config_guard_restored")
            self.assertEqual((await svc.evaluate_once())[0]["status"], "not_triggered")
            sender.send.assert_not_awaited()
            for _ in range(2):
                await event("config_guard_restore_failed")
                await event("config_guard_circuit_open")
            await asyncio.gather(*tuple(api.config_guard_alert_tasks))
            self.assertEqual(sender.send.await_count, 2)
            store.record(category="node", action="scheduler_launch_failed", core_id="default", node_id=1,
                         node_key="default:1", severity="warning", message="守护拦截",
                         payload={"error_code": "config_guard_unmanaged"})
            self.assertEqual((await svc.evaluate_once())[0]["status"], "not_triggered")
            now = datetime.now()
            with patch("backend.notifications.datetime", frozen_datetime(now + timedelta(minutes=29))):
                self.assertEqual((await svc.notify_config_guard_alert(
                    core_id="default", node_id=1, action="config_guard_restore_failed", message="失败",
                ))["status"], "cooldown")
            with patch("backend.notifications.datetime", frozen_datetime(now + timedelta(minutes=31))):
                self.assertEqual((await svc.notify_config_guard_alert(
                    core_id="default", node_id=1, action="config_guard_restore_failed", message="失败",
                ))["status"], "sent")
        self.assertEqual(sender.send.await_count, 3)
        rows = store.list(category="node", limit=20)
        restored = next(row for row in rows if row["action"] == "config_guard_restored")
        self.assertEqual((restored["core_id"], restored["severity"]), ("default", "warning"))
        self.assertNotIn("content", restored["payload"])
        self.assertEqual(sum(row["action"] == "config_guard_restore_failed" for row in rows), 2)
        self.assertEqual(len(store.list(category="notification")), 3)
        self.assertIn("config_guard_restored", {row["action"] for row in store.list_timeline_events(
            core_id="default", node_id=1, limit=20,
        )})
        self.assertFalse(parse_notifications({"enabled": False}).enabled)


class GuardHttpTests(unittest.TestCase):
    def setUp(self):
        activate_backend_test_isolation()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fx = InstallFixture(root)
        base = make_config(str(root / "metrics.sqlite3"))
        self.config = replace(base, cores=(replace(base.cores[0], ops=CoreOpsConfig(vm_config_guard_enabled=True)),))
        self.registry = RemoteCoreRegistry(self.config)
        self.center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        self.store = OperationalEventStore(root / "events.sqlite3")
        for name, value in (("config", self.config), ("core_registry", self.registry), ("task_center", self.center),
                            ("operational_events", self.store), ("ops_runtime", None),
                            ("_after_production_core_connect", AsyncMock()), ("_handle_core_disconnect",
                             self.registry.unregister)):
            self.enterContext(patch.object(api, name, value))
        app = api.create_app()
        app.router.lifespan_context = lambda _: nullcontext()
        self.addCleanup(flush_sqlite_background_writes)
        self.client = self.enterContext(TestClient(app))
        self.headers = auth_headers(self.client)
        self.url = "/ops/cores/default/config-guard"
        self.hello = {"core_id": "default", "token": "token"}

    def test_http_status_actions_and_old_core_hello(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertEqual(self.client.get(self.url.replace("default", "missing"), headers=self.headers).status_code, 404)
        offline = self.client.get(self.url, headers=self.headers).json()
        self.assertEqual((offline["online"], offline["supported"], offline["guard_enabled"],
                          offline["applied_guard_enabled"], offline["items"], offline["global_config"]),
                         (False, False, True, None, [], None))
        self.assertEqual(offline["counts"]["total"], 0)
        self.assertEqual(self.client.post(self.url + "/actions", headers=self.headers,
                                         json={"action": "enroll", "node_ids": [1]}).json()["detail"]["code"],
                         "core_offline")
        with self.client.websocket_connect("/core/ws") as legacy:
            legacy.send_json({"type": "core.hello", "payload": self.hello})
            hello = legacy.receive_json()
            self.assertNotIn("vm_config_guard_enabled", hello["payload"]["config"]["ops"])
            state = self.client.get(self.url, headers=self.headers).json()
            self.assertTrue(state["online"])
            self.assertFalse(state["supported"])
            rejected = self.client.post(self.url + "/actions", headers=self.headers,
                                        json={"action": "enroll", "node_ids": [1]})
            self.assertEqual((rejected.status_code, rejected.json()["detail"]["code"]), (409, "config_guard_unsupported"))

        self.fx.write()
        self.center._config_guard_backoff_until["default:1"] = datetime.now() + timedelta(minutes=1)
        with self.client.websocket_connect("/core/ws") as ws, ThreadPoolExecutor(max_workers=1) as executor:
            ws.send_json({"type": "core.hello", "payload": {**self.hello, "capabilities": {"vm_config_guard": True}}})
            self.assertIs(ws.receive_json()["payload"]["config"]["ops"]["vm_config_guard_enabled"], True)
            ws.send_json({"type": "core.config.applied", "payload": {"vm_config_guard_enabled": True}})
            for ids in ([], [-1], [True], ["1"], list(range(201))):
                request = self.client.post(self.url + "/actions", headers=self.headers,
                                           json={"action": "enroll", "node_ids": ids})
                self.assertEqual(request.status_code, 422, request.text)

            def reply(request, command, respond):
                wire = ws.receive_json()
                self.assertEqual(wire["command"], command)
                ws.send_json({"type": "command.result", "request_id": wire["request_id"], "ok": True,
                              "payload": respond(wire["payload"])})
                response = request.result(timeout=3)
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            enroll = executor.submit(self.client.post, self.url + "/actions", headers=self.headers,
                                     json={"action": "enroll", "node_ids": [1, 1, 2]})
            result = reply(enroll, "config_guard_mutate", lambda payload: {
                "results": self.fx.guard.enroll(payload["node_ids"]),
            })
            self.assertEqual((result["ok"], result["succeeded_count"], result["failed_count"]), (False, 1, 1))
            self.assertNotIn("default:1", self.center._config_guard_backoff_until)
            self.fx.write({**healthy_config(), "advancedSettings.cpuCount": 8})
            (self.fx.live_dir / "leidian99.config").write_bytes(json.dumps(healthy_config(), ensure_ascii=False).encode("utf-8"))
            for params, expect_diff in (({}, False), ({"node_id": 1}, True)):
                request = executor.submit(self.client.get, self.url, headers=self.headers, params=params)
                result = reply(request, "config_guard_inspect", lambda payload: self.fx.guard.inspect(
                    payload["node_id"], known_ids=payload.get("known_ids") or (), running_ids=set(),
                ))
                self.assertIs(result["applied_guard_enabled"], True)
                self.assertEqual(result["counts"]["drifted"], 1)
                row = next(item for item in result["items"] if item["node_id"] == 1)
                self.assertEqual((row["configured_in_ldp"], row["ldp_name"], row["automation_enabled"]),
                                 (True, "1", True))
                self.assertEqual(row["diff_count"], 1)
                self.assertEqual(row["diff"] is not None, expect_diff)
                if not expect_diff:
                    disk_only = next(item for item in result["items"] if item["node_id"] == 99)
                    self.assertEqual((disk_only["configured_in_ldp"], disk_only["ldp_name"], disk_only["automation_enabled"]),
                                     (False, None, None))
                    missing_ldp = next(item for item in result["items"] if item["node_id"] == 2)
                    self.assertEqual((missing_ldp["configured_in_ldp"], missing_ldp["ldp_name"], missing_ldp["status"]),
                                     (True, "2", "missing"))
        self.assertEqual(len(self.store.list(category="ops", actions=("config_guard_enroll",))), 1)

    def test_guard_rejection_is_409_on_both_manual_route_forms(self):
        for action in ("launch", "reboot"):
            with patch.object(self.center, f"{action}_node", new=AsyncMock(side_effect=RemoteCoreError(
                    "实例未纳管", error_code="config_guard_unmanaged",
            ))):
                for prefix in ("/cores/default/nodes", "/nodes"):
                    response = self.client.post(f"{prefix}/1/{action}", headers=self.headers, json={})
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["detail"], {"code": "config_guard_unmanaged", "message": "实例未纳管"})

    def test_toggling_guard_does_not_request_performance_switch(self):
        core = self.config.cores[0]
        disabled = replace(core, ops=replace(core.ops, vm_config_guard_enabled=False))
        self.assertEqual(api._performance_mode_changes(replace(self.config, cores=(disabled,))), {})

    def test_http_update_config_capability_validation_and_roundtrip(self):
        # Old Core with vm_config_guard=True but without vm_config_guard_edit returns edit_supported=False and 409.
        with self.client.websocket_connect("/core/ws") as old_ws, ThreadPoolExecutor(max_workers=1) as executor:
            old_ws.send_json({"type": "core.hello", "payload": {**self.hello, "capabilities": {"vm_config_guard": True}}})
            old_ws.receive_json()
            req = executor.submit(self.client.get, self.url, headers=self.headers)
            wire = old_ws.receive_json()
            old_ws.send_json({"type": "command.result", "request_id": wire["request_id"], "ok": True,
                              "payload": self.fx.guard.inspect(None, known_ids=(1,), running_ids=set())})
            state = req.result(timeout=3).json()
            self.assertIs(state["supported"], True)
            self.assertIs(state["edit_supported"], False)
            rejected = self.client.post(self.url + "/actions", headers=self.headers, json={
                "action": "update_config", "node_ids": [1], "config_patch": {"memory_size": 3072},
            })
            self.assertEqual((rejected.status_code, rejected.json()["detail"]["code"]),
                             (409, "config_guard_edit_unsupported"))

        # Capable Core validates schema and roundtrips update_config cleanly.
        self.fx.write()
        self.fx.guard.enroll([1])
        with self.client.websocket_connect("/core/ws") as ws, ThreadPoolExecutor(max_workers=1) as executor:
            ws.send_json({"type": "core.hello", "payload": {
                **self.hello, "capabilities": {
                    "vm_config_guard": True,
                    "vm_config_guard_edit": True,
                    "vm_config_guard_rename": True,
                },
            }})
            ws.receive_json()

            # Validation errors -> 422.
            for bad_body in (
                {"action": "update_config", "node_ids": [1]},
                {"action": "update_config", "node_ids": [1], "config_patch": {}},
                {"action": "update_config", "node_ids": [1], "config_patch": {"memory_size": 128}},
                {"action": "update_config", "node_ids": [1], "config_patch": {"cpu_count": True}},
                {"action": "update_config", "node_ids": [1], "config_patch": {"adb_debug": 0}},
                {"action": "update_config", "node_ids": [1], "config_patch": {"player_name": "   "}},
                {"action": "update_config", "node_ids": [1], "config_patch": {"player_name": "bad/name"}},
                {"action": "update_config", "node_ids": [1, 2], "config_patch": {"player_name": "批量改名应拒绝"}},
                {"action": "enroll", "node_ids": [1], "config_patch": {"memory_size": 2048}},
            ):
                bad = self.client.post(self.url + "/actions", headers=self.headers, json=bad_body)
                self.assertEqual(bad.status_code, 422, f"{bad_body}: {bad.text}")

            req_inspect = executor.submit(self.client.get, self.url, headers=self.headers)
            wire = ws.receive_json()
            ws.send_json({"type": "command.result", "request_id": wire["request_id"], "ok": True,
                          "payload": self.fx.guard.inspect(None, known_ids=(1,), running_ids=set())})
            inspected = req_inspect.result(timeout=3).json()
            self.assertIs(inspected["edit_supported"], True)
            self.assertIs(inspected["rename_supported"], True)
            self.assertEqual(inspected["items"][0]["current_config"]["memory_size"], 2048)

            req_edit = executor.submit(self.client.post, self.url + "/actions", headers=self.headers, json={
                "action": "update_config", "node_ids": [1],
                "config_patch": {"player_name": "测试大号-1", "memory_size": 3072, "cpu_count": 2},
            })
            wire = ws.receive_json()
            self.assertEqual(wire["command"], "config_guard_mutate")
            self.assertEqual(wire["payload"], {
                "action": "update_config", "node_ids": [1],
                "config_patch": {"player_name": "测试大号-1", "cpu_count": 2, "memory_size": 3072},
            })
            ws.send_json({"type": "command.result", "request_id": wire["request_id"], "ok": True,
                          "payload": {"results": [self.fx.guard.update_node_config(1, wire["payload"]["config_patch"])]}})
            edited = req_edit.result(timeout=3).json()
            self.assertEqual((edited["ok"], edited["succeeded_count"], edited["failed_count"]), (True, 1, 0))
            updated_summary = self.fx.guard.inspect(1)["items"][0]["summary"]
            self.assertEqual(updated_summary["memory_size"], 3072)
            self.assertEqual(updated_summary["player_name"], "测试大号-1")
        events = self.store.list(category="ops", actions=("config_guard_update_config",))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["changed_keys"], ["cpu_count", "memory_size", "player_name"])

        # Core with vm_config_guard_edit=True but without vm_config_guard_rename rejects player_name with 409.
        with self.client.websocket_connect("/core/ws") as edit_only_ws:
            edit_only_ws.send_json({"type": "core.hello", "payload": {
                **self.hello, "capabilities": {"vm_config_guard": True, "vm_config_guard_edit": True},
            }})
            edit_only_ws.receive_json()
            rejected_rename = self.client.post(self.url + "/actions", headers=self.headers, json={
                "action": "update_config", "node_ids": [1], "config_patch": {"player_name": "旧核心改名"},
            })
            self.assertEqual((rejected_rename.status_code, rejected_rename.json()["detail"]["code"]),
                             (409, "config_guard_rename_unsupported"))
