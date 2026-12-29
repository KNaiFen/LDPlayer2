from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import xml.etree.ElementTree as ET

from fastapi import HTTPException
from pydantic import ValidationError

from backend import api
from backend.ops_service import OpsRequest, OpsService
from ldplayer2_core.admission import Slots, UnifiedAdmission, allocate_slots
from ldplayer2_core.config import (
    CoreOpsConfig,
    PerformanceModeConfig,
    _parse_runtime_settings,
)
from ldplayer2_core.ld5_headless import (
    cleanup_ephemeral_disks,
    create_ephemeral_disks,
    prepare_ephemeral_vbox,
)
from tests.helpers import FakeCommands, make_config
from tests.test_settings_transaction import config_to_raw


def _disk(path: Path, uuid: str) -> None:
    path.write_text(f'ddb.uuid.image = "{uuid}"\n', encoding="ascii")


class EphemeralVerifyTests(unittest.TestCase):
    def _install(self, root: Path) -> tuple[Path, Path]:
        install = root / "install"
        node = install / "vms" / "leidian1"
        node.mkdir(parents=True)
        for name, uuid in (
            ("system.vmdk", "11111111-1111-4111-8111-111111111111"),
            ("data.vmdk", "22222222-2222-4222-8222-222222222222"),
            ("sdcard.vmdk", "33333333-3333-4333-8333-333333333333"),
        ):
            _disk(node / name, uuid)
        root_xml = ET.Element("VirtualBox")
        machine = ET.SubElement(root_xml, "Machine", {"uuid": "{aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa}"})
        registry = ET.SubElement(machine, "MediaRegistry")
        hard_disks = ET.SubElement(registry, "HardDisks")
        for name, uuid in (
            ("system.vmdk", "11111111-1111-4111-8111-111111111111"),
            ("data.vmdk", "22222222-2222-4222-8222-222222222222"),
            ("sdcard.vmdk", "33333333-3333-4333-8333-333333333333"),
        ):
            ET.SubElement(hard_disks, "HardDisk", {
                "uuid": "{" + uuid + "}", "location": name, "format": "VMDK", "type": "Normal",
            })
        storage = ET.SubElement(machine, "StorageControllers")
        sata = ET.SubElement(storage, "StorageController", {"name": "SATA"})
        for port, uuid in enumerate((
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "33333333-3333-4333-8333-333333333333",
        )):
            attached = ET.SubElement(sata, "AttachedDevice", {"type": "HardDisk", "port": str(port), "device": "0"})
            ET.SubElement(attached, "Image", {"uuid": "{" + uuid + "}"})
        network = ET.SubElement(machine, "Network")
        adapter = ET.SubElement(network, "Adapter", {"enabled": "true"})
        ET.SubElement(adapter, "NAT")
        ET.ElementTree(root_xml).write(node / "leidian.vbox", encoding="utf-8", xml_declaration=True)
        return install, root / "work"

    def test_create_mount_and_cleanup_ephemeral_disks(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                install, work = self._install(Path(directory))
                calls: list[list[str]] = []

                async def run(argv, **_kwargs):
                    calls.append([str(item) for item in argv])
                    if "createmedium" in argv:
                        target = Path(argv[argv.index("--filename") + 1])
                        _disk(target, "44444444-4444-4444-8444-444444444444")

                paths = await create_ephemeral_disks(install, work, 1, Path("VBoxManage.exe"), run=run)
                self.assertEqual(set(paths), {"data.vmdk", "sdcard.vmdk"})
                self.assertEqual(sum("createmedium" in call for call in calls), 2)
                spec = prepare_ephemeral_vbox(
                    install, work, 1, ephemeral_data=True, ephemeral_disk_paths=paths,
                )
                tree = ET.parse(spec.vbox_path)
                parents = [item for item in tree.iter() if item.tag == "HardDisk" and item.get("location", "").endswith("data.vmdk")]
                self.assertEqual(len(parents), 1)
                children = [child for child in parents[0] if child.tag == "HardDisk"]
                self.assertEqual(len(children), 1)
                self.assertIsNone(children[0].get("type"))
                self.assertTrue(spec.ephemeral_data)

                # Orphan diff disk in the same headless workdir must also be swept.
                orphan = work / "headless" / "leidian1" / "ephemeral_data_orphan.vmdk"
                orphan.write_text("orphan", encoding="ascii")
                cleanup_ephemeral_disks(work, 1, spec.ephemeral_disk_paths)
                self.assertFalse(any(work.glob("headless/leidian1/ephemeral_*.vmdk")))

                # Path outside instance workdir must be rejected.
                with self.assertRaises(ValueError):
                    cleanup_ephemeral_disks(work, 1, (str(install / "vms" / "leidian1" / "data.vmdk"),))

        asyncio.run(scenario())

    def test_runtime_total_limit_is_compatible_and_bounded(self) -> None:
        raw = {
            "max_running_nodes": 2, "max_total_running_nodes": None,
            "screenshot_interval_seconds": 1, "loop_interval_seconds": 1,
            "idle_reset_sleep_seconds": 0, "adb_restart_sleep_seconds": 0,
            "patch_death_extra_minutes": 0, "cooldown_minutes": 0,
            "random_sleep_base_seconds": 0, "random_sleep_extra_seconds": 0,
            "min_screenshot_bytes": 0,
        }
        parsed = _parse_runtime_settings(raw)
        self.assertIsNone(parsed.max_total_running_nodes)
        self.assertEqual(parsed.effective_max_total_running_nodes, 2)
        with self.assertRaises(ValueError):
            _parse_runtime_settings({**raw, "max_total_running_nodes": 1})

    def test_option_a_does_not_borrow_when_daily_pool_is_full(self) -> None:
        self.assertEqual(
            allocate_slots(30, 4, 30, 0, 5, sample_trusted=True, total_capacity=30),
            Slots(0, 0),
        )
        self.assertEqual(
            allocate_slots(30, 4, 30, 0, 5, sample_trusted=True, total_capacity=32),
            Slots(2, 0),
        )
        # Regular launches must never consume the 2 reserved maintenance slots.
        self.assertEqual(
            allocate_slots(30, 4, 28, 0, 0, sample_trusted=True, total_capacity=32),
            Slots(0, 2),
        )
        self.assertEqual(
            allocate_slots(30, 4, 28, 0, 1, sample_trusted=True, total_capacity=32),
            Slots(1, 2),
        )
        # Combined regular + maintenance must never exceed T.
        self.assertEqual(
            allocate_slots(30, 8, 25, 6, 0, sample_trusted=True, total_capacity=32),
            Slots(0, 1),
        )

    def test_ops_request_and_preview_guards_for_ephemeral_data(self) -> None:
        with self.assertRaises(ValidationError):
            OpsRequest(
                kind="account_login",
                targets=[{"core_id": "Core_1", "node_id": 1}],
                params={"template_id": "tpl_1", "credential_session_id": "a" * 32, "ephemeral_data": "yes"},
            )

        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as directory:
                cfg = make_config(str(Path(directory) / "metrics.sqlite3"))
                core_id = cfg.cores[0].id
                node0 = replace(cfg.nodes[0], automation_enabled=True)
                node1 = replace(cfg.nodes[0], node_id=2, name="Verifier_2", automation_enabled=False)
                headless_core = replace(
                    cfg.cores[0],
                    ops=CoreOpsConfig(launch_mode="headless", performance_mode=PerformanceModeConfig(enabled=True)),
                )
                standard_core = replace(
                    cfg.cores[0],
                    ops=CoreOpsConfig(launch_mode="standard", performance_mode=PerformanceModeConfig(enabled=False)),
                )
                conn = SimpleNamespace(
                    capabilities={
                        "ops_v1": True,
                        "ops_manual_decision": True,
                        "ops_kit_version": "1",
                        "ops_features": ["account_login"],
                    },
                )

                def make_service(core_cfg, vault_has_cred=False):
                    app_cfg = replace(cfg, cores=(core_cfg,), nodes=(node0, node1))
                    registry = SimpleNamespace(
                        config=app_cfg,
                        connections={core_id: conn},
                        is_current_connection=lambda _c: True,
                    )
                    svc = OpsService.__new__(OpsService)
                    svc.registry = registry
                    svc.task_center = SimpleNamespace(nodes={node0.key: node0, node1.key: node1})
                    svc.admission = UnifiedAdmission()
                    svc.store = MagicMock()
                    svc.store.pending.return_value = []
                    svc.artifacts = MagicMock()
                    svc.login_templates = MagicMock()
                    svc.login_templates.build_execution_bundle.return_value = (
                        {"id": "tpl_1", "name": "官服", "steps": [{"type": "tap"}], "relogin_detection": {"enabled": False}},
                        {},
                    )
                    svc.login_credentials = MagicMock()
                    svc.login_credentials.has_any_entry.return_value = True
                    svc.login_vault = MagicMock()
                    svc.login_vault.vault_error = None
                    svc.login_vault.get_node_summary.return_value = (
                        {"has_credential": True} if vault_has_cred else None
                    )
                    svc.inspect = AsyncMock(return_value={
                        "pending_recovery": False,
                        "running_instances": [], "node_ids": [node0.node_id, node1.node_id],
                        "records_status": {"ok": True},
                    })
                    svc._targets = lambda req: {core_id: [f"{core_id}:{t.node_id}" for t in req.targets]}
                    return svc

                sess_id = "a" * 32
                # 1) ephemeral_data + save_credentials_to_vault => 422
                svc = make_service(headless_core)
                req_vault = OpsRequest(
                    kind="account_login",
                    targets=[{"core_id": core_id, "node_id": 2}],
                    params={
                        "template_id": "tpl_1", "credential_session_id": sess_id,
                        "ephemeral_data": True, "save_credentials_to_vault": True,
                    },
                )
                with self.assertRaises(HTTPException) as ctx:
                    await svc.preview(req_vault)
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.detail["code"], "ephemeral_data_forbids_vault_save")

                # 2) non-headless core => conflict ephemeral_data_requires_headless
                svc_std = make_service(standard_core)
                req_clean = OpsRequest(
                    kind="account_login",
                    targets=[{"core_id": core_id, "node_id": 2}],
                    params={"template_id": "tpl_1", "credential_session_id": sess_id, "ephemeral_data": True},
                )
                prev_std = await svc_std.preview(req_clean)
                self.assertFalse(prev_std["ok"])
                self.assertTrue(any(c["code"] == "ephemeral_data_requires_headless" for c in prev_std["conflicts"]))

                # 3) automation_enabled formal node => conflict ephemeral_data_forbids_formal_node
                req_auto = OpsRequest(
                    kind="account_login",
                    targets=[{"core_id": core_id, "node_id": node0.node_id}],
                    params={"template_id": "tpl_1", "credential_session_id": sess_id, "ephemeral_data": True},
                )
                prev_auto = await svc.preview(req_auto)
                self.assertFalse(prev_auto["ok"])
                self.assertTrue(any(c["code"] == "ephemeral_data_forbids_formal_node" for c in prev_auto["conflicts"]))

                # 4) node with saved vault credential => conflict ephemeral_data_forbids_formal_node
                svc_cred = make_service(headless_core, vault_has_cred=True)
                prev_cred = await svc_cred.preview(req_clean)
                self.assertFalse(prev_cred["ok"])
                self.assertTrue(any(c["code"] == "ephemeral_data_forbids_formal_node" for c in prev_cred["conflicts"]))

                # 5) clean headless non-automated node without vault credential => ok
                prev_ok = await svc.preview(req_clean)
                self.assertTrue(prev_ok["ok"], prev_ok)

        asyncio.run(scenario())


class CapacityHotReloadDuringMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_capacity_only_update_allowed_during_node_maintenance_but_blocked_for_other_fields_or_host_exclusive(self) -> None:
        from ldplayer2_core.task_center import MaintenanceConflict, TaskCenter

        with tempfile.TemporaryDirectory() as directory:
            root_path = Path(directory)
            (root_path / "data").mkdir()
            (root_path / "frontend" / "dist").mkdir(parents=True)
            cfg = make_config(str(root_path / "data" / "metrics.sqlite3"))
            cfg = replace(
                cfg,
                console=replace(cfg.console, frontend_dist=str(root_path / "frontend" / "dist")),
                runtime=replace(cfg.runtime, max_running_nodes=2, max_total_running_nodes=2),
            )
            core_id = cfg.cores[0].id
            import json
            raw_on_disk = json.loads(json.dumps(config_to_raw(cfg)))
            commands = FakeCommands(cfg)
            tc = TaskCenter(commands=commands, config=cfg)
            tc.admission.restore_node_online(f"{core_id}:1")
            tc.admission.changed.clear()

            stored = {"raw": raw_on_disk}

            def fake_load():
                import copy
                return copy.deepcopy(stored["raw"])

            def fake_write(next_raw):
                import copy
                stored["raw"] = copy.deepcopy(next_raw)

            with (
                patch("ldplayer2_core.config.PROJECT_ROOT", root_path),
                patch.object(api, "config", cfg),
                patch.object(api, "task_center", tc),
                patch.object(api, "load_raw_config", fake_load),
                patch.object(api, "write_raw_config", fake_write),
                patch.object(api, "config_backups", MagicMock()),
                patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
                patch.object(api, "_apply_config_to_runtime", MagicMock(return_value=())),
                patch.object(api, "_record_event", MagicMock()),
                patch.object(api, "notification_service", MagicMock()),
                patch.object(api, "ops_runtime", None),
            ):
                # 1) Capacity-only edit succeeds during node-level maintenance and wakes admission.
                next_cap = fake_load()
                next_cap["runtime"]["max_total_running_nodes"] = 4
                resp = await api._put_settings_config(api.SettingsConfigRequest(config=next_cap))
                self.assertEqual(resp["config"]["runtime"]["max_total_running_nodes"], 4)
                self.assertEqual(tc.runtime.effective_max_total_running_nodes, 4)
                self.assertTrue(tc.admission.changed.is_set())

                # 2) Non-capacity edit during node-level maintenance is still rejected (MaintenanceConflict -> 409).
                next_other = fake_load()
                next_other["runtime"]["cooldown_minutes"] = 99
                with self.assertRaises(MaintenanceConflict):
                    await api._put_settings_config(api.SettingsConfigRequest(config=next_other))

                # 3) Capacity-only edit during host-exclusive maintenance is rejected (MaintenanceConflict -> 409).
                tc.admission.restore_host_exclusive(core_id)
                next_cap2 = fake_load()
                next_cap2["runtime"]["max_total_running_nodes"] = 5
                with self.assertRaises(MaintenanceConflict):
                    await api._put_settings_config(api.SettingsConfigRequest(config=next_cap2))


if __name__ == "__main__":
    unittest.main()
