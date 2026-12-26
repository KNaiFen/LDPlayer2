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
from ldplayer2_core.utils import CommandExecutionError
from ldplayer2_core.vm_clone import (
    clone_instances_from_template,
    ensure_cloned_instance_identity_and_name,
    generate_random_android_id,
    generate_random_imei,
    generate_random_mac,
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
                is_node_owned=lambda *args, **kwargs: False,
            )
            task_center = SimpleNamespace(
                admission=admission,
                _admission_connections=lambda: {},
                check_maintenance_admission=lambda: None,
                set_maintenance_intercepts=lambda *args, **kwargs: None,
                reconcile_maintenance_intercepts=lambda *args, **kwargs: None,
            )
            events: list[dict] = []
            service = OpsService(
                store,
                registry,
                task_center,
                lambda **kw: events.append(kw),
                register_cloned_nodes=fake_register,
            )
            job = {
                "id": "job-clone-1",
                "core_id": "Core_1",
                "kind": "vm_clone_batch",
                "params": {
                    "auto_register_nodes": True,
                    "auto_push_script_config": True,
                    "push_concurrency": 2,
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
            self.assertEqual(events[-1]["action"], "vm_clone_provisioned")
            self.assertEqual(events[-1]["payload"]["config_push_job_ids"], [pushed_jobs[0]["id"]])


if __name__ == "__main__":
    unittest.main()
