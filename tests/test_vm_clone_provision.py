from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock

from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.script_config import resolve_script_ui_schema
from ldplayer2_core.utils import CommandExecutionError
from ldplayer2_core.vm_clone import (
    clone_instances_from_template,
    ensure_cloned_instance_identity_and_name,
    generate_random_android_id,
    generate_random_imei,
    generate_random_mac,
    remove_instances,
    render_clone_id_placeholders,
)
from ldplayer2_core.vm_config_guard import VMConfigGuard, decode_ld_config_bytes, serialize_ld_config


def _sample_ld_config(name: str, imei: str, aid: str, mac: str) -> dict:
    return {
        "advancedSettings.cpuCount": 2,
        "advancedSettings.memorySize": 2048,
        "advancedSettings.resolution": {"width": 1280, "height": 720},
        "advancedSettings.resolutionDpi": 240,
        "basicSettings.adbDebug": 1,
        "basicSettings.rootMode": True,
        "basicSettings.isForceLandscape": True,
        "statusSettings.playerName": name,
        "propertySettings.phoneIMEI": imei,
        "propertySettings.phoneAndroidId": aid,
        "propertySettings.macAddress": mac,
    }


def _write_vbox(vm_dir: Path, vm_uuid: str) -> None:
    vm_dir.mkdir(parents=True, exist_ok=True)
    (vm_dir / "leidian.vbox").write_text(
        f'<?xml version="1.0"?><VirtualBox><Machine uuid="{{{vm_uuid}}}" name="{vm_dir.name}"/></VirtualBox>',
        encoding="utf-8",
    )
    (vm_dir / "data.vmdk").write_bytes(b"vmdk" * 1024)


class VmCloneIdentityTests(unittest.TestCase):
    def test_generated_device_identifiers_are_valid_format(self):
        imei = generate_random_imei()
        self.assertEqual(len(imei), 15)
        self.assertTrue(imei.isdigit())
        self.assertTrue(imei.startswith("86"))
        # Luhn validation
        total = 0
        for idx, ch in enumerate(imei):
            d = int(ch)
            if idx % 2 == 1:
                d *= 2
                if d > 9:
                    d -= 9
            total += d
        self.assertEqual(total % 10, 0)

        aid = generate_random_android_id()
        self.assertEqual(len(aid), 16)
        int(aid, 16)

        mac = generate_random_mac()
        self.assertEqual(len(mac), 12)
        self.assertEqual(mac, mac.upper())
        first = int(mac[:2], 16)
        self.assertEqual(first & 0x03, 0x02)

    def test_ensure_cloned_identity_replaces_duplicate_fingerprint_and_sets_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "LDPlayer4"
            cfg_dir = install / "vms" / "config"
            cfg_dir.mkdir(parents=True)
            tpl_cfg = _sample_ld_config("模板0", "861234567890123", "0123456789abcdef", "02:11:22:33:44:55")
            (cfg_dir / "leidian0.config").write_bytes(serialize_ld_config(tpl_cfg))
            (cfg_dir / "leidian5.config").write_bytes(serialize_ld_config(tpl_cfg))

            info = ensure_cloned_instance_identity_and_name(install, 5, 0, "大号5")
            self.assertEqual(set(info["refreshed_fields"]), {"imei", "android_id", "mac"})
            updated = decode_ld_config_bytes((cfg_dir / "leidian5.config").read_bytes())
            self.assertEqual(updated["statusSettings.playerName"], "大号5")
            self.assertNotEqual(updated["propertySettings.phoneIMEI"], tpl_cfg["propertySettings.phoneIMEI"])
            self.assertNotEqual(updated["propertySettings.phoneAndroidId"], tpl_cfg["propertySettings.phoneAndroidId"])
            self.assertNotEqual(updated["propertySettings.macAddress"], tpl_cfg["propertySettings.macAddress"])


class VmCloneOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_clone_rolls_back_vulkan_clones_enrolls_guard_and_restores_vulkan(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "LDPlayer4"
            cfg_dir = install / "vms" / "config"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "leidians.config").write_text('{"framesPerSecond": 24}', encoding="utf-8")
            tpl_cfg = _sample_ld_config("模板0", "861234567890123", "0123456789abcdef", "02:11:22:33:44:55")
            (cfg_dir / "leidian0.config").write_bytes(serialize_ld_config(tpl_cfg))
            _write_vbox(install / "vms" / "leidian0", "11111111-1111-1111-1111-111111111111")

            rows = {0: LDPlayerProcessRecord(0, "leidian0", False, None, None)}
            next_idx = [1]
            commands: list[list[str]] = []

            async def fake_run(argv, **kwargs):
                commands.append(list(argv))
                if len(argv) >= 2 and argv[1] == "copy":
                    nid = next_idx[0]
                    next_idx[0] += 1
                    _write_vbox(install / "vms" / f"leidian{nid}", f"22222222-2222-2222-2222-22222222222{nid}")
                    (cfg_dir / f"leidian{nid}.config").write_bytes(serialize_ld_config(tpl_cfg))
                    rows[nid] = LDPlayerProcessRecord(nid, f"leidian{nid}", False, None, None)
                    # Simulate real LDPlayer4/5 returning the new VM index as process exit code.
                    if nid == 2:
                        raise CommandExecutionError("command exited with exit code 2", signed_return_code=2)
                return ""

            kit = SimpleNamespace(
                root=root / "kit",
                install=install,
                status=AsyncMock(return_value={"verified_runtime_mode": "vulkan", "Instances": []}),
                invoke=AsyncMock(return_value={"ok": True}),
            )
            runtime = SimpleNamespace(
                launch_lock=asyncio.Lock(),
                list2=AsyncMock(side_effect=lambda: dict(rows)),
                unknown_vms=AsyncMock(return_value=False),
                kit=lambda: kit,
                ops=lambda: SimpleNamespace(performance_mode=SimpleNamespace(enabled=True)),
                wait_idle_service=AsyncMock(return_value=True),
                processes=AsyncMock(return_value=[]),
                _only_idle_stock_service=lambda procs: False,
                _start=AsyncMock(return_value={"verified_runtime_mode": "vulkan"}),
                console=lambda cmd, *args: ["ldconsole.exe", cmd, *map(str, args)],
                _verified_vulkan={"cached": True},
            )
            guard = VMConfigGuard(root / "data", install)

            result = await clone_instances_from_template(
                runtime,
                template_node_id=0,
                nodes_spec=[
                    {"name": "新号A", "plan_id": "main", "automation_enabled": False, "profile_index": 0},
                    {"name": "新号B", "plan_id": None, "automation_enabled": True, "profile_index": 1},
                ],
                config_guard=guard,
                auto_enroll_config_guard=True,
                run=fake_run,
            )

            self.assertTrue(result["ok"])
            self.assertTrue(result["vulkan_restored"])
            self.assertEqual([item["node_id"] for item in result["created"]], [1, 2])
            self.assertTrue(all(item["config_guard_enrolled"] for item in result["created"]))
            kit.invoke.assert_awaited_once()
            runtime._start.assert_awaited_once()
            inspected = guard.inspect()
            enrolled_ids = {item["node_id"] for item in inspected["items"] if item["enrolled"]}
            self.assertEqual(enrolled_ids, {1, 2})

    async def test_ops_request_rejects_plaintext_password_in_vm_clone_batch(self):
        valid = OpsRequest(
            kind="vm_clone_batch",
            core_ids=["Core_1"],
            params={"template_node_id": 0, "nodes": [{"name": "号1", "script_ui": {"xmzr": "2"}}]},
        )
        self.assertEqual(valid.kind, "vm_clone_batch")
        with self.assertRaises(ValueError):
            OpsRequest(
                kind="vm_clone_batch",
                core_ids=["Core_1"],
                params={"template_node_id": 0, "nodes": [{"name": "号1", "password": "secret"}]},
            )

    async def test_finalize_vm_clone_batch_registers_nodes_and_enqueues_script_config_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsStore(Path(tmp) / "ops.sqlite3")
            registered: list[tuple[str, list[dict]]] = []

            async def fake_register(core_id: str, created: list[dict]) -> list[int]:
                registered.append((core_id, created))
                return [row["node_id"] for row in created]

            core_cfg = SimpleNamespace(
                id="Core_1",
                ops=SimpleNamespace(boot_flow=SimpleNamespace(executor_package="com.xxexecutor.app")),
            )
            registry = SimpleNamespace(
                config=SimpleNamespace(cores=[core_cfg]),
                connections={},
            )
            admission = SimpleNamespace(
                changed=SimpleNamespace(set=lambda: None),
                set_intercept=lambda *args, **kwargs: None,
                set_launch_gate=lambda *args, **kwargs: None,
                is_node_owned=lambda *args, **kwargs: False,
            )
            task_center = SimpleNamespace(
                admission=admission,
                _admission_connections=lambda: {},
                check_maintenance_admission=lambda: None,
                set_maintenance_intercepts=lambda *args, **kwargs: None,
                reconcile_maintenance_intercepts=lambda *args, **kwargs: None,
                request_replan=lambda *args, **kwargs: None,
            )
            events: list[dict] = []
            service = OpsService(
                store,
                registry,
                task_center,
                lambda **kw: events.append(kw),
                register_cloned_nodes=fake_register,
            )
            digest = resolve_script_ui_schema(service.artifacts)["ui_sha256"]
            job = {
                "id": "job-clone-1",
                "core_id": "Core_1",
                "kind": "vm_clone_batch",
                "params": {
                    "auto_register_nodes": True,
                    "auto_push_script_config": True,
                    "push_concurrency": 2,
                    "ui_sha256": digest,
                    "nodes": [
                        {"name": "A", "profile_index": 0, "script_ui": {"xmzr": "3"}},
                        {"name": "B", "profile_index": 1, "script_ui": {"xmzr": "3"}},
                    ],
                },
            }
            item = {
                "state": "succeeded",
                "result": {
                    "ok": True,
                    "created": [
                        {"node_id": 11, "name": "A", "profile_index": 0},
                        {"node_id": 12, "name": "B", "profile_index": 1},
                    ],
                },
            }
            await service._finalize_vm_clone_batch("Core_1", job, item)
            self.assertEqual(len(registered), 1)
            self.assertEqual([row["node_id"] for row in registered[0][1]], [11, 12])
            pushed_jobs = store.list(kind="executor_config_push")["items"]
            self.assertEqual(len(pushed_jobs), 1)
            detail = store.get(pushed_jobs[0]["id"])
            self.assertEqual(len(detail["items"]), 2)
            self.assertEqual(sorted(it["target_key"] for it in detail["items"]), ["Core_1:11", "Core_1:12"])
            self.assertEqual(detail["params"]["ui_sha256"], digest)
            self.assertEqual(detail["params"]["executor_package"], "com.xxexecutor.app")
            self.assertEqual(events[-1]["action"], "vm_clone_provisioned")
            self.assertEqual(events[-1]["payload"]["config_push_job_ids"], [pushed_jobs[0]["id"]])
            for mismatched_params in (
                {"ui_sha256": "0" * 64, "nodes": [{"script_ui": {"xmzr": "3"}}]},
                {"ui_sha256": digest, "nodes": [{"script_ui": {"xmzr": "3", "ui_sha256": "0" * 64}}]},
            ):
                with self.subTest(params=mismatched_params):
                    await service._finalize_vm_clone_batch("Core_1", {**job, "params": mismatched_params},
                        {"result": {"created": [{"node_id": 13, "profile_index": 0}]}})
                    self.assertFalse(events[-1]["payload"]["config_push_job_ids"])
                    self.assertEqual(len(store.list(kind="executor_config_push")["items"]), 1)

    async def test_remove_instances_rolls_back_vulkan_removes_unenrolls_and_restores(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "LDPlayer4"
            cfg_dir = install / "vms" / "config"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "leidians.config").write_text('{"framesPerSecond": 24}', encoding="utf-8")
            for nid in (0, 5):
                cfg = _sample_ld_config(f"虚拟机{nid}", f"86123456789012{nid}", f"0123456789abcde{nid}", f"02:11:22:33:44:5{nid}")
                (cfg_dir / f"leidian{nid}.config").write_bytes(serialize_ld_config(cfg))
                _write_vbox(install / "vms" / f"leidian{nid}", f"11111111-1111-1111-1111-11111111111{nid}")

            rows = {
                0: LDPlayerProcessRecord(0, "leidian0", False, None, None),
                5: LDPlayerProcessRecord(5, "leidian5", False, None, None),
            }

            async def fake_run(argv, **kwargs):
                if len(argv) >= 4 and argv[1] == "remove" and argv[2] == "--index":
                    nid = int(argv[3])
                    rows.pop(nid, None)
                return ""

            kit = SimpleNamespace(
                root=root / "kit",
                install=install,
                status=AsyncMock(return_value={"verified_runtime_mode": "vulkan", "Instances": []}),
                invoke=AsyncMock(return_value={"ok": True}),
            )
            runtime = SimpleNamespace(
                launch_lock=asyncio.Lock(),
                list2=AsyncMock(side_effect=lambda: dict(rows)),
                unknown_vms=AsyncMock(return_value=False),
                kit=lambda: kit,
                ops=lambda: SimpleNamespace(performance_mode=SimpleNamespace(enabled=True)),
                wait_idle_service=AsyncMock(return_value=True),
                processes=AsyncMock(return_value=[]),
                _only_idle_stock_service=lambda procs: False,
                _start=AsyncMock(return_value={"verified_runtime_mode": "vulkan"}),
                console=lambda cmd, *args: ["ldconsole.exe", cmd, *map(str, args)],
                _verified_vulkan={"cached": True},
            )
            guard = VMConfigGuard(root / "data", install)
            guard.enroll([5])

            # Base VM #0 is rejected immediately.
            rejected = await remove_instances(runtime, node_ids=[0], config_guard=guard, run=fake_run)
            self.assertFalse(rejected["ok"])
            self.assertIn("0 号基础虚拟机", rejected["error"])

            result = await remove_instances(runtime, node_ids=[5], config_guard=guard, run=fake_run)
            self.assertTrue(result["ok"])
            self.assertTrue(result["vulkan_restored"])
            self.assertEqual([r["node_id"] for r in result["removed"]], [5])
            self.assertTrue(result["removed"][0]["config_guard_unenrolled"])
            kit.invoke.assert_awaited_once()
            runtime._start.assert_awaited_once()
            enrolled_ids = {item["node_id"] for item in guard.inspect()["items"] if item["enrolled"]}
            self.assertNotIn(5, enrolled_ids)

    async def test_vm_remove_request_validation_preview_and_finalize(self):
        valid = OpsRequest(
            kind="vm_remove",
            core_ids=["Core_1"],
            params={"node_ids": [5, 6], "auto_unregister_nodes": True},
        )
        self.assertEqual(valid.kind, "vm_remove")
        with self.assertRaises(ValueError):
            OpsRequest(kind="vm_remove", core_ids=["Core_1"], params={"node_ids": [0]})
        with self.assertRaises(ValueError):
            OpsRequest(kind="vm_remove", core_ids=["Core_1"], params={"node_ids": [5, 5]})

        with tempfile.TemporaryDirectory() as tmp:
            store = OpsStore(Path(tmp) / "ops.sqlite3")
            unregistered: list[tuple[str, list[int]]] = []

            async def fake_unregister(core_id: str, removed_ids: list[int]) -> list[int]:
                unregistered.append((core_id, list(removed_ids)))
                return list(removed_ids)

            notif_policy = SimpleNamespace(
                id="pol-node-9",
                scope=SimpleNamespace(type="node", core_id="Core_1", node_id=9),
            )
            conn = SimpleNamespace(
                core_id="Core_1",
                capabilities={"ops_v1": True, "ops_features": ["vm_remove"]},
            )
            registry = SimpleNamespace(
                config=SimpleNamespace(
                    cores=[SimpleNamespace(id="Core_1")],
                    notifications=SimpleNamespace(policies=(notif_policy,)),
                ),
                connections={"Core_1": conn},
                is_current_connection=lambda c: c is conn,
                request=AsyncMock(return_value={
                    "launch_gate": "idle",
                    "node_ids": [0, 5, 9],
                    "running_instances": [],
                    "pending_recovery": False,
                }),
            )
            admission = SimpleNamespace(
                changed=SimpleNamespace(set=lambda: None),
                set_intercept=lambda *args, **kwargs: None,
                set_launch_gate=lambda *args, **kwargs: None,
                is_node_owned=lambda *args, **kwargs: False,
            )
            task_center = SimpleNamespace(
                admission=admission,
                nodes={},
                _admission_connections=lambda: {},
                check_maintenance_admission=lambda: None,
                set_maintenance_intercepts=lambda *args, **kwargs: None,
                reconcile_maintenance_intercepts=lambda *args, **kwargs: None,
                request_replan=lambda *args, **kwargs: None,
            )
            events: list[dict] = []
            service = OpsService(
                store,
                registry,
                task_center,
                lambda **kw: events.append(kw),
                unregister_removed_nodes=fake_unregister,
            )

            preview = await service.preview(OpsRequest(
                kind="vm_remove",
                core_ids=["Core_1"],
                params={"node_ids": [9, 99], "auto_unregister_nodes": True},
            ))
            self.assertFalse(preview["ok"])
            codes = {c["code"] for c in preview["conflicts"]}
            self.assertIn("unknown_remove_node", codes)
            self.assertIn("notification_policy_references_node", codes)

            await service._finalize_vm_remove(
                "Core_1",
                {"id": "job-rm-1", "params": {"auto_unregister_nodes": True}},
                {"state": "succeeded", "result": {"ok": True, "removed": [{"node_id": 5}]}},
            )
            self.assertEqual(unregistered, [("Core_1", [5])])
            self.assertEqual(events[-1]["action"], "vm_removed")
            self.assertEqual(events[-1]["payload"]["unregistered_node_ids"], [5])

            # Removing the last configured LDP node with auto_unregister_nodes=True is blocked at preview.
            registry.config.nodes = (SimpleNamespace(core_id="Core_1", node_id=5),)
            last_node_preview = await service.preview(OpsRequest(
                kind="vm_remove",
                core_ids=["Core_1"],
                params={"node_ids": [5], "auto_unregister_nodes": True},
            ))
            self.assertFalse(last_node_preview["ok"])
            self.assertIn("cannot_remove_last_ldp_node", {c["code"] for c in last_node_preview["conflicts"]})

            # Partial failure on vm_remove still finalizes & unregisters already-deleted VMs via ingest_event.
            registry.config.nodes = (
                SimpleNamespace(core_id="Core_1", node_id=5),
                SimpleNamespace(core_id="Core_1", node_id=9),
            )
            enq = service.enqueue("vm_remove", {"Core_1": ["Core_1"]}, {"node_ids": [5, 9], "auto_unregister_nodes": True})
            partial_job = store.get(enq["jobs"][0]["id"])
            partial_item = partial_job["items"][0]
            conn.send_lock = __import__("asyncio").Lock()
            conn.websocket = SimpleNamespace(send_json=AsyncMock())
            conn.generation = 1
            await service.receive_event(conn, {
                "job_id": partial_job["id"],
                "item_id": partial_item["id"],
                "attempt": partial_item["attempt"],
                "seq": 1,
                "state": "failed",
                "phase": "failed",
                "result": {"ok": False, "removed": [{"node_id": 5}], "failed": [{"node_id": 9, "error": "boom"}]},
                "error_code": "operation_failed",
                "error_message": "boom",
                "timestamp_utc": "2026-12-27T00:00:00+00:00",
            })
            self.assertEqual(unregistered[-1], ("Core_1", [5]))

    async def test_clone_without_vbox_initializes_native_vmdk_uuids_vbox_and_headless_boot(self):
        import asyncio
        import xml.etree.ElementTree as ET
        from ldplayer2_core.disk_maintenance import inventory
        from ldplayer2_core.ld5_headless import (
            _ldplayer_install_hash16_text,
            ldplayer_instance_uuids,
            prepare_ephemeral_vbox,
            read_vmdk_uuid,
        )

        self.assertEqual(_ldplayer_install_hash16_text(r"D:\Game\LEIDIAN_1\LDPlayer4"), 0x11D2)
        self.assertEqual(_ldplayer_install_hash16_text(r"D:\Game\LEIDIAN\LDPlayer4"), 0x72F3)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "LDPlayer4"
            cfg_dir = install / "vms" / "config"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "leidians.config").write_text('{"framesPerSecond": 24}', encoding="utf-8")
            tpl_cfg = _sample_ld_config("模板71", "861234567890123", "0123456789abcdef", "02:11:22:33:44:55")
            (cfg_dir / "leidian71.config").write_bytes(serialize_ld_config(tpl_cfg))

            tpl_dir = install / "vms" / "leidian71"
            tpl_dir.mkdir(parents=True)
            tpl_uuids = ldplayer_instance_uuids(install, 71)
            (tpl_dir / "leidian.vbox").write_text(
                f'''<?xml version="1.0"?>
<VirtualBox xmlns="http://www.virtualbox.org/" version="1.15-windows">
  <Machine uuid="{{{tpl_uuids["machine"]}}}" name="leidian71" OSType="Linux26">
    <MediaRegistry><HardDisks>
      <HardDisk uuid="{{{tpl_uuids["system.vmdk"]}}}" location="system.vmdk" format="VMDK" type="Normal"/>
      <HardDisk uuid="{{{tpl_uuids["data.vmdk"]}}}" location="data.vmdk" format="VMDK" type="Normal"/>
    </HardDisks></MediaRegistry>
    <Hardware>
      <CPU count="1"><PAE enabled="true"/></CPU>
      <Memory RAMSize="1344"/>
      <Network><Adapter slot="0" enabled="true" MACAddress="00DBF9732872" cable="true" type="virtio"><NAT/></Adapter></Network>
      <SharedFolders/>
    </Hardware>
    <StorageControllers><StorageController name="SATA" type="AHCI" PortCount="3">
      <AttachedDevice type="HardDisk" hotpluggable="false" port="0" device="0"><Image uuid="{{{tpl_uuids["system.vmdk"]}}}"/></AttachedDevice>
      <AttachedDevice type="HardDisk" hotpluggable="false" port="1" device="0"><Image uuid="{{{tpl_uuids["data.vmdk"]}}}"/></AttachedDevice>
    </StorageController></StorageControllers>
  </Machine>
</VirtualBox>''',
                encoding="utf-8",
            )
            for disk_name in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
                (tpl_dir / disk_name).write_text(f'ddb.uuid.image="{tpl_uuids[disk_name]}"\n', encoding="ascii")

            rows = {71: LDPlayerProcessRecord(71, "leidian71", False, None, None)}
            sethduuid_calls: list[tuple[str, str]] = []

            async def fake_run(argv, **kwargs):
                if len(argv) >= 2 and argv[1] == "copy":
                    # Real LDPlayer4 ldconsole copy raw-copies the 3 VMDKs and .config WITHOUT generating leidian.vbox.
                    new_dir = install / "vms" / "leidian72"
                    new_dir.mkdir(parents=True, exist_ok=True)
                    for disk_name in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
                        (new_dir / disk_name).write_bytes((tpl_dir / disk_name).read_bytes())
                    (cfg_dir / "leidian72.config").write_bytes(serialize_ld_config(tpl_cfg))
                    rows[72] = LDPlayerProcessRecord(72, "leidian72", False, None, None)
                    raise CommandExecutionError("command exited with exit code 72", signed_return_code=72)
                if len(argv) >= 5 and argv[1] == "internalcommands" and argv[2] == "sethduuid":
                    disk_path = Path(argv[3])
                    new_uuid = argv[4]
                    sethduuid_calls.append((disk_path.name, new_uuid))
                    disk_path.write_text(f'ddb.uuid.image="{new_uuid}"\n', encoding="ascii")
                return ""

            kit = SimpleNamespace(
                root=root / "kit",
                install=install,
                status=AsyncMock(return_value={"verified_runtime_mode": "vulkan", "Instances": []}),
                invoke=AsyncMock(return_value={"ok": True}),
            )
            runtime = SimpleNamespace(
                launch_lock=asyncio.Lock(),
                list2=AsyncMock(side_effect=lambda: dict(rows)),
                unknown_vms=AsyncMock(return_value=False),
                kit=lambda: kit,
                ops=lambda: SimpleNamespace(performance_mode=SimpleNamespace(enabled=True)),
                wait_idle_service=AsyncMock(return_value=True),
                processes=AsyncMock(return_value=[]),
                _only_idle_stock_service=lambda procs: False,
                _start=AsyncMock(return_value={"verified_runtime_mode": "vulkan"}),
                _vboxmanage=lambda _kit: Path("VBoxManage.exe"),
                console=lambda cmd, *args: ["ldconsole.exe", cmd, *map(str, args)],
                _verified_vulkan={"cached": True},
            )
            guard = VMConfigGuard(root / "data", install)

            result = await clone_instances_from_template(
                runtime,
                template_node_id=71,
                nodes_spec=[{"name": "节点 74", "plan_id": None, "automation_enabled": False, "profile_index": 0}],
                config_guard=guard,
                auto_enroll_config_guard=True,
                run=fake_run,
            )

            expected = ldplayer_instance_uuids(install, 72)
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(result["created"]), 1)
            self.assertEqual(result["created"][0]["node_id"], 72)
            self.assertEqual(result["created"][0]["vm_uuid"], expected["machine"])
            self.assertTrue(result["created"][0]["config_guard_enrolled"])
            self.assertEqual(
                sethduuid_calls,
                [
                    ("system.vmdk", expected["system.vmdk"]),
                    ("data.vmdk", expected["data.vmdk"]),
                    ("sdcard.vmdk", expected["sdcard.vmdk"]),
                ],
            )

            cloned_dir = install / "vms" / "leidian72"
            cloned_vbox = cloned_dir / "leidian.vbox"
            self.assertTrue(cloned_vbox.is_file())
            for disk_name in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
                self.assertEqual(read_vmdk_uuid(cloned_dir / disk_name), expected[disk_name])
                self.assertEqual(read_vmdk_uuid(tpl_dir / disk_name), tpl_uuids[disk_name])

            tree = ET.parse(cloned_vbox)
            machine = next(el for el in tree.getroot().iter() if el.tag.endswith("Machine"))
            self.assertEqual(machine.get("uuid"), "{" + expected["machine"] + "}")
            self.assertEqual(machine.get("name"), "leidian72")
            cpu = next(el for el in machine.iter() if el.tag.endswith("CPU"))
            mem = next(el for el in machine.iter() if el.tag.endswith("Memory"))
            adapter = next(el for el in machine.iter() if el.tag.endswith("Adapter"))
            self.assertEqual((cpu.get("count"), mem.get("RAMSize")), ("2", "2048"))
            self.assertRegex(adapter.get("MACAddress") or "", r"^00DB[0-9A-F]{8}$")
            self.assertNotEqual(adapter.get("MACAddress"), "00DBF9732872")

            # Immediately compatible with pure headless (own_normal & shared_readonly) and disk inventory.
            spec_own = prepare_ephemeral_vbox(install, root / "work-own", 72)
            self.assertEqual(spec_own.system_disk_uuid, expected["system.vmdk"])
            shared_disk = root / "shared-system.vmdk"
            shared_disk.write_bytes(b"shared")
            shared_spec = SimpleNamespace(path=shared_disk, uuid="99999999-9999-4999-8999-999999999999")
            spec_shared = prepare_ephemeral_vbox(install, root / "work-shared", 72, shared_system=shared_spec)
            self.assertEqual(spec_shared.system_disk_mode, "shared_readonly")
            inv_nodes = {item["node_id"]: item["vm_uuid"] for item in inventory(install, rows)["nodes"]}
            self.assertEqual(inv_nodes[72], expected["machine"])
            guard_items = {item["node_id"]: item for item in guard.inspect()["items"]}
            self.assertEqual(guard_items[72]["vm_uuid"], expected["machine"])
            self.assertEqual(guard_items[72]["status"], "healthy")

    async def test_clone_renders_real_id_placeholders_and_separate_ldp_node_name(self):
        import asyncio

        self.assertEqual(render_clone_id_placeholders("{id:03}对外_官服_01", 82), "082对外_官服_01")
        self.assertEqual(render_clone_id_placeholders("节点-{ID}", 7), "节点-7")
        self.assertEqual(render_clone_id_placeholders("对外_官服_01", 82), "对外_官服_01")

        valid_req = OpsRequest(
            kind="vm_clone_batch",
            core_ids=["Core_1"],
            params={
                "template_node_id": 72,
                "nodes": [
                    {"name": "{id:03}对外_官服_01", "node_name": "对外_官服_01"},
                    {"name": "{id:03}对外_官服_02", "node_name": "节点-{id:03}-02"},
                ],
            },
        )
        self.assertEqual(len(valid_req.params["nodes"]), 2)
        with self.assertRaises(ValueError):
            OpsRequest(
                kind="vm_clone_batch",
                core_ids=["Core_1"],
                params={"template_node_id": 72, "nodes": [{"name": "ok", "node_name": "超" * 61}]},
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "LDPlayer4"
            cfg_dir = install / "vms" / "config"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "leidians.config").write_text('{"framesPerSecond": 24}', encoding="utf-8")
            tpl_cfg = _sample_ld_config("072模板_官服", "861234567890123", "0123456789abcdef", "02:11:22:33:44:55")
            (cfg_dir / "leidian72.config").write_bytes(serialize_ld_config(tpl_cfg))
            _write_vbox(install / "vms" / "leidian72", "11111111-1111-1111-1111-111111111111")

            rows = {72: LDPlayerProcessRecord(72, "leidian72", False, None, None)}
            allocated_ids = iter([82, 83])
            copy_names: list[str] = []

            async def fake_run(argv, **kwargs):
                if len(argv) >= 4 and argv[1] == "copy":
                    copy_names.append(argv[3])
                    nid = next(allocated_ids)
                    _write_vbox(install / "vms" / f"leidian{nid}", f"22222222-2222-2222-2222-2222222222{nid}")
                    (cfg_dir / f"leidian{nid}.config").write_bytes(serialize_ld_config(tpl_cfg))
                    rows[nid] = LDPlayerProcessRecord(nid, f"leidian{nid}", False, None, None)
                    raise CommandExecutionError(f"exit {nid}", signed_return_code=nid)
                return ""

            kit = SimpleNamespace(
                root=None,
                install=install,
            )
            runtime = SimpleNamespace(
                launch_lock=asyncio.Lock(),
                list2=AsyncMock(side_effect=lambda: dict(rows)),
                unknown_vms=AsyncMock(return_value=False),
                kit=lambda: kit,
                ops=lambda: SimpleNamespace(performance_mode=SimpleNamespace(enabled=False)),
                console=lambda cmd, *args: ["ldconsole.exe", cmd, *map(str, args)],
            )
            guard = VMConfigGuard(root / "data", install)

            result = await clone_instances_from_template(
                runtime,
                template_node_id=72,
                nodes_spec=[
                    {"name": "{id:03}对外_官服_01", "node_name": "对外_官服_01", "profile_index": 0},
                    {"name": "{id:03}对外_官服_02", "node_name": "节点-{id:03}-02", "profile_index": 1},
                ],
                config_guard=guard,
                auto_enroll_config_guard=True,
                run=fake_run,
            )

            self.assertTrue(result["ok"], result)
            # Initial copy CLI --name strips {id:03} so ldconsole never receives braces or colons.
            self.assertEqual(copy_names, ["对外_官服_01", "对外_官服_02"])
            self.assertEqual(result["created"][0]["node_id"], 82)
            self.assertEqual(result["created"][0]["name"], "082对外_官服_01")
            self.assertEqual(result["created"][0]["node_name"], "对外_官服_01")
            self.assertEqual(result["created"][1]["node_id"], 83)
            self.assertEqual(result["created"][1]["name"], "083对外_官服_02")
            self.assertEqual(result["created"][1]["node_name"], "节点-083-02")

            cfg82 = decode_ld_config_bytes((cfg_dir / "leidian82.config").read_bytes())
            cfg83 = decode_ld_config_bytes((cfg_dir / "leidian83.config").read_bytes())
            self.assertEqual(cfg82["statusSettings.playerName"], "082对外_官服_01")
            self.assertEqual(cfg83["statusSettings.playerName"], "083对外_官服_02")

            inspected = {item["node_id"]: item for item in guard.inspect()["items"]}
            self.assertEqual(inspected[82]["current_summary"]["player_name"], "082对外_官服_01")
            self.assertEqual(inspected[83]["current_summary"]["player_name"], "083对外_官服_02")


if __name__ == "__main__":
    unittest.main()
