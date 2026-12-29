from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import xml.etree.ElementTree as ET
from uuid import NAMESPACE_DNS, uuid5

import numpy as np
from fastapi import HTTPException

from backend import api
from ldplayer2_core.boot_flow import BootFlowRunner
from ldplayer2_core.config import (
    BootFlowConfig,
    CoreOpsConfig,
    PerformanceModeConfig,
    core_ops_to_raw,
    parse_boot_flow,
    parse_core_ops,
)
from ldplayer2_core.cpu_affinity import CPUAffinityController, LDPlayerProcessRecord
from ldplayer2_core.ld5_headless import load_state, load_states, prepare_ephemeral_vbox, save_state
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.ld5_shared_system import (
    SharedSystemVmdkError,
    SharedSystemVmdkReason,
    check_node_compatibility,
    inspect_shared_system_vmdk,
    inspect_vmdk,
    prepare_shared_system_vmdk,
)
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.utils import CommandExecutionError
from run_core_agent import CoreAgent
from tests.helpers import make_config
from tests.test_core_agent_test_mode import test_config, test_paths
from tests.test_settings_transaction import config_to_raw


def write_ld5_sparse_vmdk(path: Path, *, first=b"A", last=b"B", reversed_physical=False, uuid="11111111-1111-4111-8111-111111111111"):
    path.parent.mkdir(parents=True, exist_ok=True)
    capacity_sectors = 257  # two full 64 KiB grains plus one 512-byte logical tail
    first_sector, last_sector = (140, 12) if reversed_physical else (12, 140)
    data = bytearray((max(first_sector, last_sector) + 128) * 512)
    struct.pack_into("<4sIIQQQQIQQQ", data, 0, b"KDMV", 1, 0x3, capacity_sectors, 128, 1, 1, 512, 2, 3, 12)
    descriptor = ("# Disk DescriptorFile\nversion=1\nCID=12345678\nparentCID=ffffffff\n"
                  f"createType=\"monolithicSparse\"\nRW 257 SPARSE \"{path.name}\"\n"
                  f"ddb.uuid.image = \"{uuid}\"\n").encode("ascii")
    data[512:512 + len(descriptor)] = descriptor
    struct.pack_into("<I", data, 3 * 512, 4)
    struct.pack_into("<512I", data, 4 * 512, first_sector, 0, last_sector, *([0] * 509))
    struct.pack_into("<I", data, 2 * 512, 8)
    data[8 * 512:12 * 512] = data[4 * 512:8 * 512]
    data[first_sector * 512:(first_sector + 1) * 512] = first * 512
    data[(first_sector + 1) * 512:(first_sector + 128) * 512] = first * (127 * 512)
    data[last_sector * 512:(last_sector + 1) * 512] = last * 512
    data[(last_sector + 1) * 512:(last_sector + 128) * 512] = last * (127 * 512)
    path.write_bytes(data)


def write_ld5_extent_vmdk(path: Path, *, extent_sectors=130, capacity_sectors=256,
                          extent_name="android_system_disk.vmdk", reversed_physical=False,
                          tail_nonzero=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    first_sector, last_sector = (140, 12) if reversed_physical else (12, 140)
    data = bytearray((max(first_sector, last_sector) + 128) * 512)
    struct.pack_into("<4sIIQQQQIQQQ", data, 0, b"KDMV", 1, 0x3, capacity_sectors, 128, 1, 1, 512, 2, 3, 12)
    descriptor = ("# Disk DescriptorFile\nversion=1\nCID=12345678\nparentCID=ffffffff\n"
                  "createType=\"monolithicSparse\"\n"
                  f"RW {extent_sectors} SPARSE \"{extent_name}\"\n"
                  "ddb.uuid.image = \"11111111-1111-4111-8111-111111111111\"\n").encode("ascii")
    data[512:512 + len(descriptor)] = descriptor
    struct.pack_into("<I", data, 3 * 512, 4)
    struct.pack_into("<512I", data, 4 * 512, first_sector, last_sector, *([0] * 510))
    struct.pack_into("<I", data, 2 * 512, 8)
    data[8 * 512:12 * 512] = data[4 * 512:8 * 512]
    data[first_sector * 512:(first_sector + 1) * 512] = b"A" * 512
    data[(first_sector + 1) * 512:(first_sector + 128) * 512] = b"A" * (127 * 512)
    data[last_sector * 512:last_sector * 512 + 2 * 512] = b"B" * (2 * 512)
    if tail_nonzero:
        data[last_sector * 512 + 2 * 512] = 1
    path.write_bytes(data)


class Stage2ConfigTests(unittest.TestCase):
    def test_launch_mode_compatibility_and_boot_flow_validation(self):
        legacy = parse_core_ops({"hide_window_enabled": True})
        self.assertEqual(legacy.launch_mode, "hidden")
        explicit = parse_core_ops({"launch_mode": "headless", "hide_window_enabled": True})
        self.assertEqual((explicit.launch_mode, explicit.hide_window_enabled), ("headless", False))
        raw = core_ops_to_raw(explicit)
        self.assertEqual(raw["launch_mode"], "headless")
        self.assertFalse(raw["hide_window_enabled"])
        self.assertEqual(parse_core_ops(raw), explicit)
        with self.assertRaisesRegex(ValueError, "launch_mode"):
            parse_core_ops({"launch_mode": "windowless-ish"})

        default = parse_boot_flow({})
        self.assertEqual(default, BootFlowConfig())
        for key, minimum, maximum in (
            ("proxy_tap_x", 0, 4096), ("proxy_tap_y", 0, 4096),
            ("proxy_timeout_seconds", 3, 120), ("executor_ready_delay_seconds", 0, 60),
            ("game_wait_seconds", 0, 180), ("game_ready_max_distance", 0, 64),
            ("game_ready_timeout_seconds", 5, 300),
        ):
            for edge in (minimum, maximum):
                self.assertEqual(getattr(parse_boot_flow({key: edge}), key), edge)
        self.assertEqual(parse_boot_flow({"game_ready_hashes": [str(i) for i in range(16)]}).game_ready_hashes,
                         tuple(str(i) for i in range(16)))
        self.assertEqual(len(parse_boot_flow({"script_tap_steps": [{"x": 0, "y": 4096, "delay_ms": 30000}]
                                             * 8}).script_tap_steps), 8)
        self.assertEqual(len(parse_boot_flow({"game_activity": "A" * 192}).game_activity), 192)
        multi = parse_boot_flow({
            "game_package": "com.tanyu.cjhwy，com.tanyu.cjhwy.aligames\ncom.tanyu.cjhwy.* , com.tanyu.cjhwy",
        })
        self.assertEqual(
            multi.game_package,
            "com.tanyu.cjhwy, com.tanyu.cjhwy.aligames, com.tanyu.cjhwy.*",
        )
        ready = parse_boot_flow({"mode": "managed", "game_wait_mode": "screen_match",
                                 "game_ready_region": "ready", "game_ready_hashes": ["H", "H"],
                                 "script_trigger_mode": "tap_sequence", "script_tap_steps": [
                                     {"x": 4096, "y": 0, "delay_ms": 30000}]})
        self.assertEqual(ready.game_ready_hashes, ("H",))
        self.assertEqual(ready.script_tap_steps[0].x, 4096)
        invalid = [
            {"proxy_tap_x": True}, {"proxy_tap_x": -1}, {"proxy_tap_y": 4097},
            {"proxy_timeout_seconds": 2}, {"proxy_timeout_seconds": 121},
            {"executor_ready_delay_seconds": True}, {"executor_ready_delay_seconds": 61},
            {"game_wait_seconds": -1}, {"game_wait_seconds": 181},
            {"game_ready_max_distance": 65}, {"game_ready_timeout_seconds": 4},
            {"script_tap_steps": [{"x": True, "y": 0}]},
            {"script_tap_steps": [{"x": 0, "y": 0, "delay_ms": 30001}]},
            {"proxy_package": "bad;package"}, {"executor_package": "a.b && shell"},
            {"game_package": "*"}, {"game_package": "a.*"},
            {"game_package": "com.tanyu.**"}, {"game_package": "com.tanyu..cjhwy"},
            {"game_package": ", ,"}, {"game_package": ",".join(f"com.a.p{i}" for i in range(17))},
            {"game_activity": "Activity ; pm grant"}, {"game_ready_hashes": [""]},
            {"game_ready_hashes": [str(i) for i in range(17)]},
            {"script_tap_steps": [{"x": 0, "y": 0}] * 9},
            {"mode": "managed", "proxy_enabled": True, "proxy_package": ""},
            {"mode": "managed", "script_trigger_mode": "tap_sequence"},
            {"mode": "managed", "game_package": "", "game_wait_mode": "screen_match",
             "game_ready_region": "", "game_ready_hashes": []},
        ]
        for raw_flow in invalid:
            with self.subTest(raw_flow=raw_flow), self.assertRaises(ValueError):
                parse_boot_flow(raw_flow)

    def test_backend_screen_match_assets_are_required_and_protected(self):
        config = make_config("data/test-stage2.sqlite3")
        current = config_to_raw(config)
        incoming = json.loads(json.dumps(current))
        flow = incoming["cores"][0]["ops"]["boot_flow"]
        flow.update(mode="managed", game_wait_mode="screen_match", game_ready_region="ready",
                    game_ready_hashes=["H"])
        incoming["screenshot_detection"]["regions"] = {"ready": [0, 0, 10, 10]}
        incoming["hash_list"]["H"] = "0" * 64
        with patch.object(api, "config", config):
            _, normalized, _, _, _, _ = api._validate_settings_raw(incoming, current)
            self.assertIn("ready", normalized["screenshot_detection"]["regions"])
            missing_hash = json.loads(json.dumps(incoming))
            missing_hash["hash_list"].pop("H")
            with self.assertRaisesRegex(ValueError, "哈希不存在"):
                api._validate_settings_raw(missing_hash, current)
            incoming["screenshot_detection"]["regions"] = {}
            with self.assertRaisesRegex(ValueError, "就绪区域不存在"):
                api._validate_settings_raw(incoming, current)

        with self.assertRaises(HTTPException) as error:
            api._ensure_screenshot_detection_deletions_allowed(
                {"regions": {"ready": [0, 0, 10, 10]}, "rules": []},
                {"regions": {}, "rules": []}, {"H": "0" * 64}, {}, {}, {},
                [{"id": "core-a", "ops": {"boot_flow": flow}}],
            )
        self.assertEqual(error.exception.status_code, 409)

    def test_remote_config_sends_resolved_screen_match_context(self):
        config = make_config("data/test-stage2-context.sqlite3")
        flow = parse_boot_flow({"mode": "managed", "game_wait_mode": "screen_match",
                                "game_ready_region": "ready", "game_ready_hashes": ["H"]})
        core = replace(config.cores[0], ops=replace(config.cores[0].ops, boot_flow=flow))
        config = replace(config, cores=(core,), hash_list={"H": "0123456789abcdef" * 4},
                         screenshot_detection=replace(config.screenshot_detection, regions={"ready": (1, 2, 30, 40)}))
        with patch("ldplayer2_core.remote_commands.PROJECT_ROOT", Path(tempfile.gettempdir())):
            payload = RemoteCoreRegistry(config=config).core_config_payload(core.id)
        self.assertEqual(payload["boot_flow_match_context"],
                         {"region_rect": [1, 2, 30, 40], "hashes": {"H": "0123456789abcdef" * 4}})


class HeadlessPreparationTests(unittest.TestCase):
    def test_shared_system_vmdk_updates_only_system_media_and_fails_closed_on_ambiguous_topology(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            vm = install / "vms" / "leidian4"
            vm.mkdir(parents=True)
            (vm / "system.vmdk").write_text('ddb.uuid.image = "source"\n', encoding="ascii")
            (vm / "data.vmdk").write_text('ddb.uuid.image = "data"\n', encoding="ascii")
            (vm / "sdcard.vmdk").write_text('ddb.uuid.image = "sdcard"\n', encoding="ascii")
            vbox = vm / "leidian.vbox"
            vbox.write_text('''<VirtualBox><Machine uuid="{old}" name="vm"><MediaRegistry><HardDisks>
              <HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{data}" location="data.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{sd}" location="sdcard.vmdk" format="VMDK" type="Normal"/>
              </HardDisks></MediaRegistry><Hardware><Network><Adapter enabled="true"><NAT/></Adapter></Network></Hardware>
              <StorageControllers><StorageController name="SATA"><AttachedDevice type="HardDisk" port="0" device="0">
              <Image uuid="{sys}"/></AttachedDevice><AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{data}"/>
              </AttachedDevice><AttachedDevice type="HardDisk" port="2" device="0"><Image uuid="{sd}"/></AttachedDevice>
              </StorageController></StorageControllers></Machine></VirtualBox>''', encoding="utf-8")
            shared_path = root / "shared" / "system.vmdk"
            shared_path.parent.mkdir()
            shared_path.write_bytes(b"managed")
            shared = SimpleNamespace(path=shared_path, uuid="22222222-2222-4222-8222-222222222222")
            spec = prepare_ephemeral_vbox(install, root / "work", 4, shared_system=shared)
            tree = ET.parse(spec.vbox_path)
            hard_disks = [item for item in tree.getroot().iter() if item.tag.endswith("HardDisk")]
            by_name = {Path(item.get("location")).name: item for item in hard_disks}
            self.assertEqual((by_name["system.vmdk"].get("location"), by_name["system.vmdk"].get("type"),
                              by_name["system.vmdk"].get("uuid")),
                             (str(shared_path.resolve()), "Readonly", "{" + shared.uuid + "}"))
            self.assertEqual(by_name["data.vmdk"].get("type"), "Normal")
            self.assertEqual(by_name["sdcard.vmdk"].get("type"), "Normal")
            port0 = next(item for item in tree.getroot().iter() if item.tag.endswith("AttachedDevice")
                         and item.get("port") == "0")
            self.assertEqual(next(item for item in port0 if item.tag.endswith("Image")).get("uuid"),
                             "{" + shared.uuid + "}")
            source_xml = vbox.read_text(encoding="utf-8")
            system_hard_disk = '<HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>'
            port0 = ('<AttachedDevice type="HardDisk" port="0" device="0">\n'
                     '              <Image uuid="{sys}"/></AttachedDevice>')
            malformed = (
                source_xml.replace(system_hard_disk, system_hard_disk + system_hard_disk),
                source_xml.replace(system_hard_disk, ""),
                source_xml.replace(port0, ""),
                source_xml.replace(port0, port0 + port0),
                source_xml.replace('<Image uuid="{sys}"/>', ""),
                source_xml.replace('<Image uuid="{sys}"/>', '<Image uuid="{sys}"/><Image uuid="{sys}"/>'),
            )
            for index, invalid_xml in enumerate(malformed):
                with self.subTest(index=index):
                    vbox.write_text(invalid_xml, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "唯一"):
                        prepare_ephemeral_vbox(install, root / f"work{index}", 4, shared_system=shared)

    def test_own_normal_rejects_system_vmdk_hardlink_to_install_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            vm = install / "vms" / "leidian4"
            vm.mkdir(parents=True)
            install_system = install / "system.vmdk"
            install_system.write_bytes(b"original-install-system")
            node_system = vm / "system.vmdk"
            os.link(install_system, node_system)
            (vm / "data.vmdk").write_bytes(b"node-data")
            (vm / "leidian.vbox").write_text('''<VirtualBox><Machine uuid="{old}" name="vm">
              <MediaRegistry><HardDisks>
              <HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{data}" location="data.vmdk" format="VMDK" type="Normal"/>
              </HardDisks></MediaRegistry><Hardware><Network><Adapter enabled="true"><NAT/></Adapter></Network></Hardware>
              <StorageControllers><StorageController name="SATA"><AttachedDevice type="HardDisk" port="0" device="0">
              <Image uuid="{sys}"/></AttachedDevice><AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{data}"/>
              </AttachedDevice></StorageController></StorageControllers></Machine></VirtualBox>''', encoding="utf-8")
            original = install_system.read_bytes()
            with self.assertRaisesRegex(ValueError, "安装目录原始磁盘"):
                prepare_ephemeral_vbox(install, root / "work", 4)
            self.assertEqual(install_system.read_bytes(), original)
            self.assertFalse((root / "work").exists())
            compatibility = check_node_compatibility(
                SimpleNamespace(install=install, work=root / "work"), 4,
                SimpleNamespace(capacity_bytes=0, logical_sha256=""),
            )
            self.assertFalse(compatibility["compatible"])
            self.assertEqual(compatibility["reason"], SharedSystemVmdkReason.NODE_DISK_SOURCE_ALIAS)


class SharedSystemVmdkTests(unittest.IsolatedAsyncioTestCase):
    async def test_ops_inspect_shared_system_scope_passes_only_verified_active_states(self):
        kit = SimpleNamespace(install=Path("install"), work=Path("work"))
        runtime = SimpleNamespace(kit=lambda: kit, processes=AsyncMock(return_value=["processes"]),
                                  shutdown=AsyncMock(),
                                  _matching_headless_process=Mock(side_effect=lambda node, *_args, **_kwargs:
                                                                  object() if node == 4 else None))
        from ldplayer2_core.ops_executor import OpsExecutor
        executor = OpsExecutor("c", Path(tempfile.mkdtemp()), Mock(paths=test_paths()), runtime=runtime)
        expected = {"shared": None, "preparation_error": None}
        with patch("ldplayer2_core.ops_executor.load_states", return_value={
                4: {"index": 4}, 5: {"index": 5}}), \
                patch("ldplayer2_core.ops_executor.inspect_shared_system_vmdk", return_value=expected) as audit:
            result = await executor.command("ops_inspect", {"scope": "shared_system_vmdk"})
        self.assertIs(result, expected)
        audit.assert_called_once_with(kit, {4})

    async def test_source_change_publishes_new_version_and_preserves_referenced_old_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install, work = root / "install", root / "work"
            install.mkdir()
            source = install / "system.vmdk"
            write_ld5_sparse_vmdk(source)
            kit = SimpleNamespace(install=install, work=work)
            uuids = iter(("22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333",
                          "44444444-4444-4444-8444-444444444444"))
            async def set_uuid(argv, **_kwargs):
                path = Path(argv[-1])
                path.write_bytes(path.read_bytes().replace(b"11111111-1111-4111-8111-111111111111",
                                                           next(uuids).encode("ascii")))
            first = await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
            save_state(work, {"index": 2, "system_disk_path": str(first.path), "system_disk_mode": "shared_readonly"})
            old_stat = source.stat()
            write_ld5_sparse_vmdk(source, last=b"C")
            os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
            second = await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
            self.assertNotEqual(first.version_id, second.version_id)
            self.assertTrue(first.path.exists())
            self.assertTrue(second.path.exists())
            from ldplayer2_core.ld5_headless import clear_state
            clear_state(work, 2)
            old_stat = source.stat()
            write_ld5_sparse_vmdk(source, last=b"D")
            os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
            third = await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
            self.assertFalse(first.path.exists())
            self.assertFalse(second.path.exists())
            self.assertTrue(third.path.exists())

    async def test_uuid_and_publish_failures_persist_reason_and_clean_staging(self):
        import ldplayer2_core.ld5_shared_system as shared_module

        for failure, expected in (("assignment", SharedSystemVmdkReason.UUID_ASSIGNMENT_FAILED),
                                  ("same_uuid", SharedSystemVmdkReason.SHARED_UUID_INVALID),
                                  ("publish", SharedSystemVmdkReason.COPY_FAILED)):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                install, work = root / "install", root / "work"
                install.mkdir()
                write_ld5_sparse_vmdk(install / "system.vmdk")
                kit = SimpleNamespace(install=install, work=work)

                async def set_uuid(argv, **_kwargs):
                    if failure == "assignment":
                        raise RuntimeError("sethduuid failed")
                    if failure == "publish":
                        path = Path(argv[-1])
                        path.write_bytes(path.read_bytes().replace(b"11111111-1111-4111-8111-111111111111",
                                                                   b"22222222-2222-4222-8222-222222222222"))

                try:
                    if failure == "publish":
                        with patch.object(shared_module, "os", SimpleNamespace(replace=Mock(side_effect=OSError("publish failed")))):
                            await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
                    else:
                        await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
                except SharedSystemVmdkError as error:
                    self.assertEqual(error.reason, expected)
                else:
                    self.fail(f"{failure} failure was accepted")
                hash_dir = next((work / "shared").iterdir())
                self.assertEqual(json.loads((hash_dir / "last_error.json").read_text())["reason"], expected.value)
                self.assertEqual(list(hash_dir.glob(".staging-*")), [])

    def test_logical_hash_ignores_physical_grain_order_and_rejects_layout_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "one.vmdk", root / "two.vmdk"
            write_ld5_sparse_vmdk(first)
            write_ld5_sparse_vmdk(second, reversed_physical=True)
            info = inspect_vmdk(first)
            self.assertEqual(info, inspect_vmdk(second))
            changed = root / "changed.vmdk"
            write_ld5_sparse_vmdk(changed, last=b"C")
            self.assertNotEqual(info.logical_sha256, inspect_vmdk(changed).logical_sha256)

            variants = [
                ("magic", SharedSystemVmdkReason.INVALID_VMDK),
                ("flags", SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT),
                ("unclean", SharedSystemVmdkReason.UNCLEAN_SHUTDOWN),
                ("compressed", SharedSystemVmdkReason.COMPRESSED_VMDK),
                ("truncated_table", SharedSystemVmdkReason.INVALID_VMDK),
                ("truncated_data", SharedSystemVmdkReason.INVALID_VMDK),
                ("capacity", SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT),
                ("layout", SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT),
                ("uuid", SharedSystemVmdkReason.SOURCE_UUID_UNREADABLE),
            ]
            for name, reason in variants:
                path = root / f"{name}.vmdk"
                write_ld5_sparse_vmdk(path)
                raw = bytearray(path.read_bytes())
                if name == "magic":
                    raw[:4] = b"NOPE"
                elif name == "flags":
                    struct.pack_into("<I", raw, 8, 1)
                elif name == "unclean":
                    raw[72] = 1
                elif name == "compressed":
                    struct.pack_into("<H", raw, 77, 1)
                elif name == "truncated_table":
                    raw = raw[:4 * 512 + 10]
                elif name == "truncated_data":
                    raw = raw[:-512]
                elif name == "capacity":
                    raw[512:1024] = raw[512:1024].replace(b"RW 257", b"RW 256")
                elif name == "layout":
                    raw[512:1024] = raw[512:1024].replace(b"monolithicSparse", b"monolithicFlat")
                else:
                    raw[512:1024] = raw[512:1024].replace(b"11111111-1111-4111-8111-111111111111", b"invalid-uuid")
                path.write_bytes(raw)
                with self.subTest(name=name), self.assertRaises(SharedSystemVmdkError) as caught:
                    inspect_vmdk(path)
                self.assertEqual(caught.exception.reason, reason)

    def test_historical_extent_name_and_grain_aligned_capacity_are_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "one.vmdk", root / "two.vmdk"
            write_ld5_extent_vmdk(first)
            write_ld5_extent_vmdk(second, reversed_physical=True)
            info = inspect_vmdk(first)
            self.assertEqual(info, inspect_vmdk(second))
            self.assertEqual(info.capacity_bytes, 256 * 512)

            for name in ("../other.vmdk", "sub/disk.vmdk"):
                path = root / f"{len(name)}.vmdk"
                write_ld5_extent_vmdk(path, extent_name=name)
                with self.subTest(name=name), self.assertRaises(SharedSystemVmdkError) as caught:
                    inspect_vmdk(path)
                self.assertEqual(caught.exception.reason, SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT)

            non_aligned = root / "non-aligned.vmdk"
            write_ld5_extent_vmdk(non_aligned, extent_sectors=130, capacity_sectors=384)
            with self.assertRaises(SharedSystemVmdkError) as caught:
                inspect_vmdk(non_aligned)
            self.assertEqual(caught.exception.reason, SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT)

            nonzero_tail = root / "nonzero-tail.vmdk"
            write_ld5_extent_vmdk(nonzero_tail, tail_nonzero=True)
            with self.assertRaises(SharedSystemVmdkError) as caught:
                inspect_vmdk(nonzero_tail)
            self.assertEqual(caught.exception.reason, SharedSystemVmdkReason.INVALID_VMDK)

    async def test_managed_copy_uuid_readonly_reuse_cache_and_read_only_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install, work = root / "install", root / "work"
            install.mkdir()
            source = install / "system.vmdk"
            write_ld5_sparse_vmdk(source)
            node_disk = install / "vms" / "leidian0" / "system.vmdk"
            node_disk.parent.mkdir(parents=True)
            node_disk.write_bytes(source.read_bytes())
            kit = SimpleNamespace(install=install, work=work)
            calls = []

            async def set_uuid(argv, **kwargs):
                calls.append(argv)
                disk = Path(argv[-1])
                raw = disk.read_bytes()
                old = b"11111111-1111-4111-8111-111111111111"
                new = b"22222222-2222-4222-8222-222222222222"
                disk.write_bytes(raw.replace(old, new))

            spec = await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
            self.assertEqual(spec.uuid, "22222222-2222-4222-8222-222222222222")
            self.assertFalse(spec.path.stat().st_mode & 0o200)
            self.assertEqual(len(calls), 1)
            compatible = check_node_compatibility(kit, 0, spec)
            self.assertTrue(compatible["compatible"])
            missing_node = check_node_compatibility(kit, 2, spec)
            self.assertEqual(missing_node["reason"], SharedSystemVmdkReason.NODE_DISK_MISSING)
            with patch("ldplayer2_core.ld5_shared_system.inspect_vmdk", side_effect=AssertionError("cache miss")):
                self.assertTrue(check_node_compatibility(kit, 0, spec)["compatible"])
                again = await prepare_shared_system_vmdk(kit, root / "VBoxManage.exe", set_uuid)
            self.assertEqual(again, spec)
            self.assertEqual(len(calls), 1)
            before = node_disk.stat()
            os.utime(node_disk, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
            with patch("ldplayer2_core.ld5_shared_system.inspect_vmdk", wraps=inspect_vmdk) as parse_disk:
                self.assertTrue(check_node_compatibility(kit, 0, spec)["compatible"])
            parse_disk.assert_called_once_with(node_disk)
            changed_node = install / "vms" / "leidian8" / "system.vmdk"
            changed_node.parent.mkdir(parents=True)
            write_ld5_sparse_vmdk(changed_node, last=b"C")
            self.assertEqual(check_node_compatibility(kit, 8, spec)["reason"],
                             SharedSystemVmdkReason.LOGICAL_CONTENT_MISMATCH)
            small_node = install / "vms" / "leidian9" / "system.vmdk"
            small_node.parent.mkdir(parents=True)
            write_ld5_sparse_vmdk(small_node)
            small_raw = bytearray(small_node.read_bytes())
            struct.pack_into("<Q", small_raw, 12, 256)
            small_raw[512:1024] = small_raw[512:1024].replace(b"RW 257", b"RW 256")
            struct.pack_into("<I", small_raw, 4 * 512 + 8, 0)
            struct.pack_into("<I", small_raw, 8 * 512 + 8, 0)
            small_node.write_bytes(small_raw)
            self.assertEqual(check_node_compatibility(kit, 9, spec)["reason"], SharedSystemVmdkReason.CAPACITY_MISMATCH)
            changing_node = install / "vms" / "leidian10" / "system.vmdk"
            changing_node.parent.mkdir(parents=True)
            write_ld5_sparse_vmdk(changing_node)
            original_info = inspect_vmdk
            def change_while_auditing(path):
                info = original_info(path)
                current_stat = path.stat()
                os.utime(path, ns=(current_stat.st_atime_ns, current_stat.st_mtime_ns + 1_000_000))
                return info
            with patch("ldplayer2_core.ld5_shared_system.inspect_vmdk", side_effect=change_while_auditing):
                self.assertEqual(check_node_compatibility(kit, 10, spec)["reason"],
                                 SharedSystemVmdkReason.NODE_DISK_CHANGED_DURING_AUDIT)
            save_state(work, {"index": 0, "system_disk_mode": "shared_readonly", "system_disk_path": str(spec.path),
                              "system_disk_uuid": spec.uuid, "system_disk_fallback_reason": None})
            save_state(work, {"index": 1, "vm_uuid": "legacy"})
            before = {p: p.read_bytes() for p in work.rglob("*") if p.is_file()}
            with patch("ldplayer2_core.ld5_shared_system.inspect_vmdk", side_effect=AssertionError("audit hashed disk")):
                audit = inspect_shared_system_vmdk(kit, {0, 1})
            after = {p: p.read_bytes() for p in work.rglob("*") if p.is_file()}
            self.assertEqual(before, after)
            self.assertEqual(audit["runtime"]["shared_readonly"], 1)
            self.assertEqual(audit["runtime"]["unknown"], 1)
            self.assertEqual(audit["cache"]["compatible"], 1)
    def test_ephemeral_vbox_preserves_source_disks_and_adds_only_existing_shared_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            vm = install / "vms" / "leidian7"
            vm.mkdir(parents=True)
            source = vm / "leidian.vbox"
            source.write_text('''<?xml version="1.0"?><VirtualBox xmlns="http://www.virtualbox.org/" version="1.15-windows">
              <Machine uuid="{old}" name="leidian7">
              <MediaRegistry><HardDisks><HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{data}" location="data.vmdk" format="VMDK" type="Normal"/></HardDisks></MediaRegistry>
              <Hardware><Network><Adapter slot="0" enabled="true" type="virtio"><NAT>
              <Forwarding name="Rule 1" proto="1" hostport="2222" guestport="2222"/></NAT></Adapter></Network>
              <SharedFolders><SharedFolder name="old" hostPath="missing"/></SharedFolders></Hardware>
              <StorageControllers><StorageController name="SATA" type="AHCI" PortCount="3">
              <AttachedDevice type="HardDisk" port="0" device="0"><Image uuid="{sys}"/></AttachedDevice>
              <AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{data}"/></AttachedDevice>
              </StorageController></StorageControllers></Machine></VirtualBox>''', encoding="utf-8")
            system = vm / "system.vmdk"
            data = vm / "data.vmdk"
            sdcard = vm / "sdcard.vmdk"
            system.write_text('ddb.uuid.image = "system-uuid"\n', encoding="ascii")
            data.write_text('ddb.uuid.image = "data-uuid"\n', encoding="ascii")
            sdcard.write_text('ddb.uuid.image = "sdcard-uuid"\n', encoding="ascii")
            pictures = root / "Pictures"
            pictures.mkdir()
            missing = root / "Missing"
            config = install / "vms" / "config" / "leidian7.config"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "statusSettings.sharedPictures": str(pictures),
                "statusSettings.sharedMisc": str(missing),
                "statusSettings.sharedApplications": str(missing),
                "advancedSettings.resolution": {"width": 1600, "height": 900},
            }), encoding="utf-8")
            originals = {path: path.read_bytes() for path in (source, system, data, sdcard, config)}

            spec = prepare_ephemeral_vbox(install, root / "work", 7)
            raw_xml = spec.vbox_path.read_text(encoding="utf-8")
            self.assertNotIn("ns0:", raw_xml)
            tree = ET.parse(spec.vbox_path)
            machine = next(item for item in tree.getroot().iter() if item.tag.endswith("Machine"))
            registry = [item for item in machine.iter() if item.tag.endswith("HardDisk")]
            disks = {Path(item.get("location")).name: item for item in registry}
            attached = [item for item in machine.iter() if item.tag.endswith("AttachedDevice")]
            forwardings = [item for item in machine.iter() if item.tag.endswith("Forwarding")]
            self.assertEqual(len(forwardings), 1)
            forwarding = forwardings[0]
            folders = [item for item in machine.iter() if item.tag.endswith("SharedFolder")]
            self.assertEqual(spec.vm_uuid, str(uuid5(NAMESPACE_DNS, f"ld5-headless:{install.resolve()}:7")))
            self.assertEqual((spec.adb_port, spec.width, spec.height), (5569, 1600, 900))
            self.assertEqual((spec.system_disk_mode, spec.system_disk_path, spec.system_disk_uuid),
                             ("own_normal", str(system.resolve()), "sys"))
            self.assertEqual({name: item.get("uuid") for name, item in disks.items()},
                             {"system.vmdk": "{sys}", "data.vmdk": "{data}", "sdcard.vmdk": "{sdcard-uuid}"})
            self.assertTrue(all(Path(item.get("location")).is_absolute() for item in registry))
            self.assertEqual(next(item.get("port") for item in attached if item.get("port") == "2"), "2")
            self.assertEqual((forwarding.get("hostip"), forwarding.get("hostport"), forwarding.get("guestport")),
                             ("127.0.0.1", "5569", "5555"))
            self.assertEqual([(item.get("name"), item.get("hostPath")) for item in folders],
                             [("Pictures", str(pictures.resolve()))])
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_ephemeral_vbox_syncs_cpu_and_memory_from_config_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            vm = install / "vms" / "leidian3"
            vm.mkdir(parents=True)
            source = vm / "leidian.vbox"
            source.write_text('''<?xml version="1.0"?><VirtualBox xmlns="http://www.virtualbox.org/" version="1.15-windows">
              <Machine uuid="{old}" name="leidian3">
              <MediaRegistry><HardDisks><HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{data}" location="data.vmdk" format="VMDK" type="Normal"/></HardDisks></MediaRegistry>
              <Hardware><CPU count="4"><PAE enabled="true"/><LongMode enabled="false"/></CPU>
              <Memory RAMSize="4096" PageFusion="true"/>
              <Network><Adapter slot="0" enabled="true" type="virtio"><NAT/></Adapter></Network></Hardware>
              <StorageControllers><StorageController name="SATA" type="AHCI" PortCount="3">
              <AttachedDevice type="HardDisk" port="0" device="0"><Image uuid="{sys}"/></AttachedDevice>
              <AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{data}"/></AttachedDevice>
              </StorageController></StorageControllers></Machine></VirtualBox>''', encoding="utf-8")
            (vm / "system.vmdk").write_text('ddb.uuid.image = "system-uuid"\n', encoding="ascii")
            (vm / "data.vmdk").write_text('ddb.uuid.image = "data-uuid"\n', encoding="ascii")
            config = install / "vms" / "config" / "leidian3.config"
            config.parent.mkdir(parents=True)
            config.write_bytes(json.dumps({
                "statusSettings.playerName": "测试节点",
                "advancedSettings.cpuCount": 2,
                "advancedSettings.memorySize": 2048,
                "advancedSettings.resolution": {"width": 960, "height": 540},
            }, ensure_ascii=False).encode("gbk"))
            source_before = source.read_bytes()

            spec = prepare_ephemeral_vbox(install, root / "work", 3)
            tree = ET.parse(spec.vbox_path)
            cpu = next(item for item in tree.getroot().iter() if item.tag.endswith("CPU"))
            mem = next(item for item in tree.getroot().iter() if item.tag.endswith("Memory"))
            pae = next(item for item in cpu.iter() if item.tag.endswith("PAE"))
            self.assertEqual(cpu.get("count"), "2")
            self.assertEqual(pae.get("enabled"), "true")
            self.assertEqual((mem.get("RAMSize"), mem.get("PageFusion")), ("2048", "true"))
            self.assertEqual((spec.width, spec.height), (960, 540))
            self.assertEqual(source.read_bytes(), source_before)


class HeadlessRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        root = self.work / "kit"
        install = self.work / "install"
        (root / "runtime").mkdir(parents=True)
        (root / "bin").mkdir()
        self.kit = SimpleNamespace(root=root, install=install, work=self.work,
                                   probe=AsyncMock(return_value={"features": {"headless_broker": {"available": True}}}),
                                   invoke=AsyncMock())
        self.ops = CoreOpsConfig(launch_mode="headless", performance_mode=PerformanceModeConfig(enabled=True))
        self.run = AsyncMock(return_value="")
        self.runtime = LD5Runtime(test_paths, lambda: self.ops, lambda: self.kit,
                                  global_settings=lambda: SimpleNamespace(fps=27), run=self.run)

    async def test_single_identity_requires_exact_comment_and_registered_process(self):
        state = dict(index=1, headless_pid=91, headless_start_ticks=123, install_dir=str(self.kit.install))
        save_state(self.work, state)
        row = dict(name="LdVBoxHeadless.exe", pid=91, start_ticks=123,
                   path=str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"))
        self.runtime.processes = AsyncMock(return_value=[row])
        with patch("ldplayer2_core.ld5_runtime.load_states", side_effect=AssertionError):
            for comment in ("leidian10", "leidian1-extra", "leidian11"):
                row["command_line"] = f"--comment {comment}"
                self.assertFalse(await self.runtime.is_headless_instance(1))
            row["command_line"] = '"--COMMENT" "LeiDian1" --vrde off'
            self.assertEqual(await self.runtime.headless_identity(1), (91, 123, self.kit.install))
            row["start_ticks"] += 1
            self.assertFalse(await self.runtime.is_headless_instance(1))
        (self.work / "headless/leidian1/state.json").write_text("{")
        self.assertIsNone(load_state(self.work, 1))
        self.assertIsNone(load_state(self.work, 10))

    async def test_tcp_boot_success_only_cache_and_refused_fallback(self):
        self.runtime.adb_read = AsyncMock(side_effect=["0", "1\n", ConnectionRefusedError()])
        state = {"headless_pid": 42}
        for expected in (False, True, True):
            _, record = await self.runtime._probe_headless_record(1, state, "adb")
            self.assertEqual(record.android_started, expected)
            self.assertEqual(self.runtime._boot_cache, {(1, 42): "1"} if expected else {})
        self.run.assert_not_awaited()
        self.runtime.is_headless_instance = AsyncMock(return_value=True)
        self.run.return_value = "1"
        self.assertTrue(await self.runtime.is_booted(1))
        self.assertEqual([c.args[0][1] for c in self.run.await_args_list], ["connect", "-s"])
        self.assertTrue(all(c.kwargs["prefer_network_serial"] for c in self.runtime.adb_read.await_args_list))

    async def test_tcp_boot_post_submit_error_wraps_as_command_execution_error(self):
        from ldplayer2_core.live_capture import AdbRawCaptureError

        self.runtime.is_headless_instance = AsyncMock(return_value=True)
        self.runtime.adb_read = AsyncMock(side_effect=AdbRawCaptureError("ADB read command timed out"))
        with self.assertRaisesRegex(CommandExecutionError, "timed out"):
            await self.runtime.is_booted(1)
        self.run.assert_not_awaited()
        _, record = await self.runtime._probe_headless_record(1, {"headless_pid": 42}, "adb")
        self.assertFalse(record.android_started)
        self.assertEqual(self.runtime._boot_cache, {})

    async def test_warm_headless_command_reconnects_only_after_failure_or_restart(self):
        commands = object.__new__(LDPlayerCommandAPI)
        commands.paths, commands.runtime = test_paths(), self.runtime
        self.runtime.headless_identity = AsyncMock(return_value=(91, 123, self.kit.install))
        await commands.tap(1, 2, 3)
        await commands.start_app(1, "app")
        self.run.side_effect = [CommandExecutionError("offline"), "", "", "ok"]
        with self.assertRaisesRegex(CommandExecutionError, "offline"):
            await commands.tap(1, 4, 5)
        await commands.tap(1, 6, 7)
        self.runtime.headless_identity.return_value = (91, 124, self.kit.install)
        self.run.side_effect = None
        await commands.tap(1, 2, 3)
        self.assertEqual([c.args[0][1] for c in self.run.await_args_list],
                         ["connect", "-s", "-s", "-s", "disconnect", "connect", "-s", "connect", "-s"])
        self.run.reset_mock()
        self.run.side_effect = [CommandExecutionError("offline"), "", "", "ok"]
        self.assertEqual(await commands.screencap_to_shared_pictures(1, "shot"), "ok")
        self.assertEqual([c.args[0][1] for c in self.run.await_args_list], ["-s", "disconnect", "connect", "-s"])
        self.run.reset_mock(side_effect=True)
        self.runtime.headless_identity.side_effect = [(92, 125, self.kit.install), (93, 126, self.kit.install)]
        with self.assertRaisesRegex(CommandExecutionError, "changed"):
            await commands.screencap_to_shared_pictures(1, "shot")
        self.assertEqual([c.args[0][1] for c in self.run.await_args_list], ["connect"])

    async def test_headless_gates_and_launch_persist_state(self):
        self.runtime._prepare_launch = AsyncMock(return_value=True)
        self.kit.install.mkdir()
        with patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox") as prepare, \
                patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(101, 1001), (102, 1002)]):
            from ldplayer2_core.ld5_headless import HeadlessSpec
            folder = self.work / "headless" / "leidian2"
            folder.mkdir(parents=True)
            spec = HeadlessSpec(2, "uuid", "ld5_headless_2", folder / "leidian.vbox", folder / "stop.flag",
                                folder / "broker-config.json", 5559, 1280, 720)
            prepare.return_value = spec
            await self.runtime.launch(2)
        state = load_states(self.work)[2]
        self.assertEqual((state["headless_pid"], state["broker_pid"], state["adb_port"]), (102, 101, 5559))
        expected_vboxmanage = str(self.runtime._vboxmanage(self.kit))
        self.assertIn([expected_vboxmanage, "registervm", str(spec.vbox_path)],
                      [call.args[0] for call in self.run.await_args_list])
        broker_json = json.loads(spec.broker_config_path.read_text())
        self.assertEqual(broker_json, {"instances": [{
            "tag": "leidian2", "index": 2, "width": 1280, "height": 720, "fps": 27, "framePacer": True,
        }]})

        self.ops = replace(self.ops, performance_mode=PerformanceModeConfig(enabled=False))
        with self.assertRaisesRegex(ValueError, "必须启用性能模式"):
            await self.runtime.launch(2)
        self.ops = replace(self.ops, performance_mode=PerformanceModeConfig(enabled=True))
        self.kit.probe.return_value["features"]["headless_broker"]["available"] = False
        with self.assertRaisesRegex(ValueError, "headless_broker"):
            await self.runtime.launch(2)

    async def test_runtime_rejects_hardlinked_install_system_disk_before_register(self):
        self.ops = replace(self.ops, headless_shared_system_vmdk_enabled=True)
        self.runtime._try_fast_verified_vulkan = AsyncMock(return_value=True)
        self.kit.install.mkdir()
        install_system = self.kit.install / "system.vmdk"
        install_system.write_bytes(b"original-install-system")
        node = self.kit.install / "vms" / "leidian11"
        node.mkdir(parents=True)
        os.link(install_system, node / "system.vmdk")
        (node / "data.vmdk").write_bytes(b"node-data")
        (node / "leidian.vbox").write_text('''<VirtualBox><Machine uuid="{old}" name="vm">
          <MediaRegistry><HardDisks>
          <HardDisk uuid="{sys}" location="system.vmdk" format="VMDK" type="Normal"/>
          <HardDisk uuid="{data}" location="data.vmdk" format="VMDK" type="Normal"/>
          </HardDisks></MediaRegistry><Hardware><Network><Adapter enabled="true"><NAT/></Adapter></Network></Hardware>
          <StorageControllers><StorageController name="SATA"><AttachedDevice type="HardDisk" port="0" device="0">
          <Image uuid="{sys}"/></AttachedDevice><AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{data}"/>
          </AttachedDevice></StorageController></StorageControllers></Machine></VirtualBox>''', encoding="utf-8")
        original = install_system.read_bytes()
        with self.assertRaisesRegex(ValueError, "安装目录原始磁盘"):
            await self.runtime.launch(11)
        self.assertEqual(install_system.read_bytes(), original)
        self.runtime.run.assert_not_awaited()
        self.assertFalse((self.work / "headless" / "leidian11").exists())

    async def test_shared_system_launch_persists_mode_path_uuid_and_fallback_reason(self):
        from ldplayer2_core.ld5_headless import HeadlessSpec

        self.ops = replace(self.ops, headless_shared_system_vmdk_enabled=True)
        self.runtime._prepare_launch = AsyncMock(return_value=True)
        self.kit.install.mkdir()
        write_ld5_sparse_vmdk(self.kit.install / "system.vmdk")
        node = self.kit.install / "vms" / "leidian6" / "system.vmdk"
        node.parent.mkdir(parents=True)
        node.write_bytes((self.kit.install / "system.vmdk").read_bytes())
        shared_uuid = "22222222-2222-4222-8222-222222222222"

        async def run(argv, **kwargs):
            if "internalcommands" in argv:
                path = Path(argv[-1])
                path.write_bytes(path.read_bytes().replace(b"11111111-1111-4111-8111-111111111111",
                                                           shared_uuid.encode("ascii")))
            return ""

        self.runtime.run = AsyncMock(side_effect=run)
        folder = self.work / "headless" / "leidian6"
        folder.mkdir(parents=True)
        def make_spec(_install, _work, index, *, shared_system=None):
            return HeadlessSpec(index, "vm-uuid", f"vm-{index}", folder / "leidian.vbox", folder / "stop.flag",
                                folder / "broker.json", 5555 + 2 * index, 1280, 720,
                                "shared_readonly" if shared_system else "own_normal",
                                str(shared_system.path) if shared_system else str(node),
                                shared_system.uuid if shared_system else "11111111-1111-4111-8111-111111111111")
        with patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox", side_effect=make_spec), \
                patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(101, 1001), (102, 1002)]):
            await self.runtime.launch(6)
        state = load_states(self.work)[6]
        self.assertEqual((state["system_disk_mode"], state["system_disk_uuid"], state["system_disk_fallback_reason"]),
                         ("shared_readonly", shared_uuid, None))
        self.assertTrue(Path(state["system_disk_path"]).is_file())

    async def test_shared_system_preparation_failure_falls_back_and_registry_commands_serialize(self):
        from ldplayer2_core.ld5_headless import HeadlessSpec

        self.ops = replace(self.ops, headless_shared_system_vmdk_enabled=True)
        self.runtime._prepare_launch = AsyncMock(return_value=True)
        self.kit.install.mkdir()
        folder = self.work / "headless" / "leidian7"
        folder.mkdir(parents=True)
        spec = HeadlessSpec(7, "vm-uuid-7", "vm-7", folder / "leidian.vbox", folder / "stop.flag",
                            folder / "broker.json", 5569, 1280, 720, "own_normal", str(self.kit.install / "vms" / "leidian7" / "system.vmdk"),
                            "11111111-1111-4111-8111-111111111111")
        with patch("ldplayer2_core.ld5_runtime.prepare_ephemeral_vbox", return_value=spec), \
                patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(201, 2001), (202, 2002)]):
            await self.runtime.launch(7)
        state = load_states(self.work)[7]
        self.assertEqual((state["system_disk_mode"], state["system_disk_fallback_reason"]),
                         ("own_normal", SharedSystemVmdkReason.SOURCE_MISSING))

        active = 0
        maximum = 0
        async def serialized_run(argv, **kwargs):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
        self.runtime.run = serialized_run
        await asyncio.gather(self.runtime._register_vm(Path("VBoxManage.exe"), Path("one.vbox")),
                             self.runtime._unregister_vm(Path("VBoxManage.exe"), "uuid"))
        self.assertEqual(maximum, 1)

    async def test_headless_launch_auto_initializes_unbooted_clone_before_shared_system_check(self):
        from ldplayer2_core.ld5_headless import ldplayer_instance_uuids, read_vmdk_uuid

        self.ops = replace(self.ops, headless_shared_system_vmdk_enabled=True)
        self.runtime._prepare_launch = AsyncMock(return_value=True)
        self.kit.install.mkdir()
        write_ld5_sparse_vmdk(self.kit.install / "system.vmdk")
        tpl_dir = self.kit.install / "vms" / "leidian0"
        tpl_dir.mkdir(parents=True)
        tpl_uuids = ldplayer_instance_uuids(self.kit.install, 0)
        (tpl_dir / "leidian.vbox").write_text(
            f'''<?xml version="1.0"?><VirtualBox xmlns="http://www.virtualbox.org/" version="1.15-windows">
              <Machine uuid="{{{tpl_uuids["machine"]}}}" name="leidian0">
              <MediaRegistry><HardDisks>
              <HardDisk uuid="{{{tpl_uuids["system.vmdk"]}}}" location="system.vmdk" format="VMDK" type="Normal"/>
              <HardDisk uuid="{{{tpl_uuids["data.vmdk"]}}}" location="data.vmdk" format="VMDK" type="Normal"/>
              </HardDisks></MediaRegistry>
              <Hardware><CPU count="1"/><Memory RAMSize="1344"/>
              <Network><Adapter slot="0" enabled="true" MACAddress="00DB11223344" type="virtio"><NAT/></Adapter></Network>
              <SharedFolders/></Hardware>
              <StorageControllers><StorageController name="SATA" type="AHCI" PortCount="3">
              <AttachedDevice type="HardDisk" port="0" device="0"><Image uuid="{{{tpl_uuids["system.vmdk"]}}}"/></AttachedDevice>
              <AttachedDevice type="HardDisk" port="1" device="0"><Image uuid="{{{tpl_uuids["data.vmdk"]}}}"/></AttachedDevice>
              </StorageController></StorageControllers></Machine></VirtualBox>''',
            encoding="utf-8",
        )
        # Simulate a freshly cloned leidian72 without leidian.vbox and with duplicate template VMDK UUIDs.
        node_dir = self.kit.install / "vms" / "leidian72"
        node_dir.mkdir(parents=True)
        (node_dir / "system.vmdk").write_bytes((self.kit.install / "system.vmdk").read_bytes())
        (node_dir / "data.vmdk").write_text(f'ddb.uuid.image="{tpl_uuids["data.vmdk"]}"\n', encoding="ascii")
        (node_dir / "sdcard.vmdk").write_text(f'ddb.uuid.image="{tpl_uuids["sdcard.vmdk"]}"\n', encoding="ascii")
        cfg_dir = self.kit.install / "vms" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "leidian72.config").write_text(
            json.dumps({"advancedSettings.cpuCount": 2, "advancedSettings.memorySize": 2048}),
            encoding="utf-8",
        )

        shared_uuid = "22222222-2222-4222-8222-222222222222"
        expected = ldplayer_instance_uuids(self.kit.install, 72)

        async def run(argv, **kwargs):
            if len(argv) >= 4 and argv[1] == "internalcommands" and argv[2] == "sethduuid":
                path = Path(argv[3])
                new_uuid = argv[4] if len(argv) >= 5 else shared_uuid
                raw = path.read_bytes()
                if b"11111111-1111-4111-8111-111111111111" in raw:
                    path.write_bytes(raw.replace(b"11111111-1111-4111-8111-111111111111", new_uuid.encode("ascii")))
                else:
                    path.write_text(f'ddb.uuid.image="{new_uuid}"\n', encoding="ascii")
            return ""

        self.runtime.run = AsyncMock(side_effect=run)
        with patch("ldplayer2_core.ld5_runtime.spawn_detached", side_effect=[(301, 3001), (302, 3002)]):
            await self.runtime.launch(72)

        self.assertTrue((node_dir / "leidian.vbox").is_file())
        self.assertEqual(read_vmdk_uuid(node_dir / "system.vmdk"), expected["system.vmdk"])
        self.assertEqual(read_vmdk_uuid(node_dir / "data.vmdk"), expected["data.vmdk"])
        self.assertEqual(read_vmdk_uuid(node_dir / "sdcard.vmdk"), expected["sdcard.vmdk"])
        state = load_states(self.work)[72]
        self.assertEqual((state["system_disk_mode"], state["system_disk_uuid"], state["system_disk_fallback_reason"]),
                         ("shared_readonly", shared_uuid, None))

        # Hardlinked system.vmdk on an unbooted clone must still fail closed without touching the install master.
        bad_dir = self.kit.install / "vms" / "leidian73"
        bad_dir.mkdir(parents=True)
        os.link(self.kit.install / "system.vmdk", bad_dir / "system.vmdk")
        (bad_dir / "data.vmdk").write_text('ddb.uuid.image="11111111-1111-4111-8111-111111111111"\n', encoding="ascii")
        (cfg_dir / "leidian73.config").write_text("{}", encoding="utf-8")
        master_before = (self.kit.install / "system.vmdk").read_bytes()
        with self.assertRaisesRegex(ValueError, "硬链接|安装目录原始磁盘"):
            await self.runtime.launch(73)
        self.assertEqual((self.kit.install / "system.vmdk").read_bytes(), master_before)
        self.assertFalse((bad_dir / "leidian.vbox").exists())

    async def test_list_fusion_and_unknown_process_ownership(self):
        state = {"index": 4, "vm_uuid": "uuid", "vm_name": "ld5_headless_4", "vbox_path": "vbox",
                 "stop_file": "stop", "broker_config_path": "broker", "adb_port": 5563,
                 "headless_pid": 41, "headless_start_ticks": 140, "broker_pid": 42,
                 "broker_start_ticks": 240, "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        processes = [
            {"name": "LdVBoxHeadless.exe", "pid": 41, "start_ticks": 140,
             "path": str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"),
             "command_line": '"LdVBoxHeadless.exe" --startvm uuid --comment leidian4 --vrde off'},
            {"name": "ld5_headless_broker.exe", "pid": 42, "start_ticks": 240,
             "path": str(self.kit.root / "bin" / "ld5_headless_broker.exe"), "command_line": "broker"},
        ]
        self.runtime.processes = AsyncMock(return_value=processes)
        with patch("ldplayer2_core.ld5_runtime.read_list2", new=AsyncMock(return_value={})), \
                patch.object(self.runtime, "run", new=AsyncMock(return_value="1")):
            rows = await self.runtime.list2()
            self.assertEqual(rows[4], LDPlayerProcessRecord(4, "ld5_headless_4", True, None, 41))
            self.assertFalse(await self.runtime.unknown_vms(sample=rows, processes=processes))
            wild_broker = [*processes, {**processes[1], "pid": 99}]
            self.assertTrue(await self.runtime.unknown_vms(sample=rows, processes=wild_broker))
            wild_vm = [processes[1], {**processes[0], "pid": 99}]
            self.assertTrue(await self.runtime.unknown_vms(sample={}, processes=wild_vm))

    async def test_headless_list2_disconnects_offline_adb_before_next_probe(self):
        state = {"index": 4, "vm_uuid": "uuid", "vm_name": "ld5_headless_4", "vbox_path": "vbox",
                 "stop_file": "stop", "broker_config_path": "broker", "adb_port": 5563,
                 "headless_pid": 41, "headless_start_ticks": 140, "broker_pid": 42,
                 "broker_start_ticks": 240, "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        processes = [
            {"name": "LdVBoxHeadless.exe", "pid": 41, "start_ticks": 140,
             "path": str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"),
             "command_line": '"LdVBoxHeadless.exe" --startvm uuid --comment leidian4 --vrde off'},
        ]
        self.runtime.processes = AsyncMock(return_value=processes)
        calls = []
        disconnected = [False]

        async def fake_run(argv, **kwargs):
            calls.append(argv)
            if argv[1:3] == ["disconnect", "127.0.0.1:5563"]:
                disconnected[0] = True
                return "disconnected 127.0.0.1:5563"
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                if not disconnected[0]:
                    raise CommandExecutionError("error: device offline")
                return "1"
            return "connected"

        with patch("ldplayer2_core.ld5_runtime.read_list2", new=AsyncMock(return_value={})), \
                patch.object(self.runtime, "run", side_effect=fake_run):
            first = await self.runtime.list2()
            self.assertFalse(first[4].android_started)
            self.assertTrue(first[4].starting)
            self.assertTrue(disconnected[0])
            second = await self.runtime.list2()
            self.assertTrue(second[4].android_started)
            self.assertFalse(second[4].starting)

    async def test_headless_reboot_disconnects_and_settles_before_launch(self):
        state = {"index": 1, "vm_uuid": "uuid", "vm_name": "ld5_headless_1", "vbox_path": "vbox",
                 "stop_file": str(self.work / "headless" / "leidian1" / "stop.flag"),
                 "broker_config_path": "broker", "adb_port": 5557, "headless_pid": 41,
                 "headless_start_ticks": 140, "broker_pid": 42, "broker_start_ticks": 240,
                 "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        state["stop_file"] and Path(state["stop_file"]).parent.mkdir(parents=True, exist_ok=True)
        process = {"name": "LdVBoxHeadless.exe", "pid": 41, "start_ticks": 140,
                   "path": str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"),
                   "command_line": "--comment leidian1"}
        self.runtime.processes = AsyncMock(side_effect=[[process], [], []])
        self.run.side_effect = ["", CommandExecutionError("adb did not exit cleanly")]
        timeline = Mock()
        timeline.attach_mock(self.run, "run")
        self.runtime._launch_locked = AsyncMock(return_value="launched")
        timeline.attach_mock(self.runtime._launch_locked, "launch")
        with patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new_callable=AsyncMock) as settle:
            timeline.attach_mock(settle, "settle")
            self.assertEqual(await self.runtime.reboot(1), "launched")
            settle.assert_awaited_once_with(2.5)
        self.assertEqual([entry[0] for entry in timeline.mock_calls], ["run", "run", "settle", "launch"])
        args = [call.args[0] for call in self.run.await_args_list]
        self.assertEqual(args, [[str(self.runtime._vboxmanage(self.kit)), "unregistervm", "uuid"],
                                [test_paths().adb.strip('"'), "disconnect", "127.0.0.1:5557"]])
        self.assertEqual(self.run.await_args.kwargs, {"timeout": 3, "log_output": False})
        self.assertNotIn("--delete", args[0])
        self.assertFalse(load_states(self.work))

    async def test_windowed_shutdown_and_direct_reboot_collect_memory_log(self):
        self.ops = CoreOpsConfig()
        active = LDPlayerProcessRecord(1, "vm1", True, 11, 12)
        idle = LDPlayerProcessRecord(1, "vm1", False, None, None)
        summary = SimpleNamespace(log_mtime_ns=8)
        callback = Mock()
        self.runtime.on_vm_memory_log = callback
        self.runtime.processes = AsyncMock(return_value=[])
        with patch("ldplayer2_core.ld5_runtime.call_fresh_list2", new=AsyncMock(
            side_effect=[{1: active}, {1: idle}],
        )), patch("ldplayer2_core.ld5_runtime.find_best_vbox_log_summary", return_value=summary):
            await self.runtime.shutdown(1)
        callback.assert_called_once_with(1, summary)

        callback.reset_mock()
        self.runtime.is_headless_instance = AsyncMock(return_value=False)
        self.runtime._launch_locked = AsyncMock(return_value="rebooted")
        with patch("ldplayer2_core.ld5_runtime.find_best_vbox_log_summary", return_value=summary):
            self.assertEqual(await self.runtime.reboot(2), "rebooted")
        callback.assert_called_once_with(2, summary)

    async def test_headless_tune_uses_host_tuner_directly(self):
        self.ops = replace(self.ops, performance_mode=PerformanceModeConfig(enabled=True, tune_running=True,
                                                                              affinity_mode="ccd"))
        self.runtime.list2 = AsyncMock(return_value={0: LDPlayerProcessRecord(0, "vm", True, None, 44)})
        self.runtime.is_headless_instance = AsyncMock(return_value=True)
        await self.runtime._tune(self.kit, 0)
        self.assertEqual(self.run.await_args.args[0], [str(self.kit.root / "bin" / "ld5_host_tuner.exe"),
                                                       "--apply", "--only-index", "0", "--affinity", "ccd"])
        self.kit.invoke.assert_not_awaited()

    async def test_shutdown_uses_adb_fallback_after_stop_file(self):
        stop_file = self.work / "headless" / "leidian3" / "stop.flag"
        state = {"index": 3, "vm_uuid": "uuid3", "vm_name": "ld5_headless_3", "vbox_path": "vbox",
                 "stop_file": str(stop_file), "broker_config_path": "broker", "adb_port": 5561,
                 "headless_pid": 43, "headless_start_ticks": 143, "broker_pid": 44,
                 "broker_start_ticks": 244, "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        active = {"name": "LdVBoxHeadless.exe", "pid": 43, "start_ticks": 143,
                  "path": str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"),
                  "command_line": "--comment leidian3"}
        broker_active = {"name": "ld5_headless_broker.exe", "pid": 44, "start_ticks": 244,
                         "path": str(self.kit.root / "bin" / "ld5_headless_broker.exe"), "command_line": "broker"}
        adb_called = False
        calls = []

        async def run(argv, **kwargs):
            nonlocal adb_called
            calls.append(argv)
            if "shell" in argv:
                adb_called = True
            return ""

        async def processes():
            return [] if adb_called else [active, broker_active]

        self.runtime.run = run
        self.runtime.processes = processes
        loop = asyncio.get_running_loop()
        clock = [0]

        def advance_clock():
            clock[0] += 5
            return clock[0]

        with patch.object(loop, "time", side_effect=advance_clock), \
                patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new=AsyncMock()):
            await self.runtime.shutdown(3)
        self.assertTrue(stop_file.is_file() is False)
        self.assertIn([test_paths().adb.strip('"'), "-s", "127.0.0.1:5561", "shell",
                       "sync; setprop sys.powerctl shutdown"], calls)
        self.assertEqual(calls[-2:], [[str(self.runtime._vboxmanage(self.kit)), "unregistervm", "uuid3"],
                                      [test_paths().adb.strip('"'), "disconnect", "127.0.0.1:5561"]])
        self.assertFalse(any("--delete" in call for call in calls))

    async def test_stale_headless_state_cleans_up_and_still_shuts_down_windowed_vm(self):
        stop_file = self.work / "headless" / "leidian5" / "stop.flag"
        stop_file.parent.mkdir(parents=True, exist_ok=True)
        stop_file.write_text("stale\n", encoding="ascii")
        state = {"index": 5, "vm_uuid": "stale-uuid-5", "vm_name": "ld5_headless_5", "vbox_path": "vbox",
                 "stop_file": str(stop_file), "broker_config_path": "broker", "adb_port": 5565,
                 "headless_pid": 9991, "headless_start_ticks": 111, "broker_pid": 9992,
                 "broker_start_ticks": 222, "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        windowed_row = LDPlayerProcessRecord(5, "leidian5", True, 501, 502)
        idle_row = LDPlayerProcessRecord(5, "leidian5", False, None, None)
        self.runtime.processes = AsyncMock(return_value=[])
        self.runtime.list2 = AsyncMock(side_effect=[{5: windowed_row}, {5: idle_row}])
        self.runtime._launch_locked = AsyncMock()
        with patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new_callable=AsyncMock) as settle:
            await self.runtime.reboot(5)
            settle.assert_not_awaited()
        calls = [call.args[0] for call in self.run.await_args_list]
        self.assertIn([str(self.runtime._vboxmanage(self.kit)), "unregistervm", "stale-uuid-5"], calls)
        self.assertIn([test_paths().adb.strip('"'), "disconnect", "127.0.0.1:5565"], calls)
        self.assertIn([test_paths().ldconsole.strip('"'), "quit", "--index", "5"], calls)
        self.assertNotIn(5, load_states(self.work))
        self.assertFalse(stop_file.exists())

    async def test_vm_not_registered_checks_stderr_and_poweroff_failure_falls_back_to_kill(self):
        err = CommandExecutionError(
            "command exited with exit code 1",
            signed_return_code=1,
            stdout="",
            stderr="VBoxManage.exe: error: Could not find a registered machine with UUID {abc}",
        )
        self.assertTrue(self.runtime._vm_not_registered(err))
        self.assertFalse(self.runtime._vm_not_registered(CommandExecutionError("command exited with exit code 1")))

        stop_file = self.work / "headless" / "leidian4" / "stop.flag"
        state = {"index": 4, "vm_uuid": "uuid4", "vm_name": "ld5_headless_4", "vbox_path": "vbox",
                 "stop_file": str(stop_file), "broker_config_path": "broker", "adb_port": 5563,
                 "headless_pid": 44, "headless_start_ticks": 144, "broker_pid": 45,
                 "broker_start_ticks": 245, "install_dir": str(self.kit.install)}
        save_state(self.work, state)
        active = {"name": "LdVBoxHeadless.exe", "pid": 44, "start_ticks": 144,
                  "path": str(self.kit.root / "runtime" / "LdVBoxHeadless.exe"),
                  "command_line": "--comment leidian4"}
        killed = False

        async def fake_kill(_idx, _state):
            nonlocal killed
            killed = True

        async def run(argv, **kwargs):
            if "controlvm" in argv:
                raise CommandExecutionError("command exited with exit code 1", signed_return_code=1,
                                            stderr="Invalid machine state: Starting")
            return ""

        async def processes():
            return [] if killed else [active]

        self.runtime.run = run
        self.runtime.processes = processes
        self.runtime._terminate_verified_headless_processes = fake_kill
        loop = asyncio.get_running_loop()
        clock = [0]

        def advance_clock():
            clock[0] += 6
            return clock[0]

        with patch.object(loop, "time", side_effect=advance_clock), \
                patch("ldplayer2_core.ld5_runtime.asyncio.sleep", new=AsyncMock()):
            await self.runtime.shutdown(4)
        self.assertTrue(killed)
        self.assertNotIn(4, load_states(self.work))


class BootFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_managed_boot_uses_tcp_for_boot_and_activity_polling(self):
        run = AsyncMock()
        transport = SimpleNamespace(ensure_network_serial=AsyncMock(return_value=True))

        async def checked(_node, command, **_kwargs):
            if command == "getprop sys.boot_completed":
                return "1", 0
            if command == "service check activity":
                return "Service activity: found", 0
            raise AssertionError(command)

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False,
                                "executor_enabled": False, "game_package": ""})
        result = await BootFlowRunner(
            "adb.exe", run=run, adb_shell=checked, adb_transport=transport, sleep=AsyncMock(),
        ).run_for_node(0, flow)
        self.assertTrue(result["ok"])
        self.assertEqual(len(run.await_args_list), 1)
        self.assertEqual(run.await_args_list[0].args[0][4:6], ["am", "startservice"])
        transport.ensure_network_serial.assert_awaited_once_with(0)

    async def test_managed_boot_tcp_retry_disconnects_via_tcp_and_skips_cli_connect(self):
        run = AsyncMock()
        transport = SimpleNamespace(
            ensure_network_serial=AsyncMock(side_effect=[False, True]),
            disconnect_network_serial=AsyncMock(),
        )

        async def checked(_node, command, **_kwargs):
            if command == "getprop sys.boot_completed":
                return "1", 0
            if command == "service check activity":
                return "Service activity: found", 0
            raise AssertionError(command)

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False,
                                "executor_enabled": False, "game_package": ""})
        result = await BootFlowRunner(
            "adb.exe", run=run, adb_shell=checked, adb_transport=transport, sleep=AsyncMock(),
        ).run_for_node(0, flow)
        self.assertTrue(result["ok"])
        self.assertEqual(transport.ensure_network_serial.await_count, 2)
        transport.disconnect_network_serial.assert_awaited_once_with(0)
        self.assertEqual(len(run.await_args_list), 1)
        self.assertEqual(run.await_args_list[0].args[0][4:6], ["am", "startservice"])

    async def test_tun0_unknown_is_never_toggled_and_reconnect_can_confirm_up(self):
        offline = CommandExecutionError("ADB failed", stderr="error: device offline")
        for probes, ok, toggles, reconnects in (
            ([TimeoutError(), offline, offline], False, 0, 2),
            ([offline, "tun0: UP"], True, 0, 1),
            ([CommandExecutionError("ip failed", stderr='Device "tun0" does not exist.'), offline,
              "tun0: UP"], True, 1, 1),
        ):
            with self.subTest(ok=ok, toggles=toggles):
                values = iter(probes)
                calls = []

                async def run(argv, **kwargs):
                    calls.append(argv)
                    if argv[-2:] == ["getprop", "sys.boot_completed"]:
                        return "1"
                    if argv[-4:] == ["ip", "link", "show", "tun0"]:
                        value = next(values)
                        if isinstance(value, Exception):
                            raise value
                        return value
                    return ""

                flow = parse_boot_flow({"mode": "managed", "proxy_enabled": True, "proxy_verify_vpn": True,
                                        "executor_enabled": False, "game_package": ""})
                result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock()).run_for_node(0, flow)
                self.assertEqual(result["ok"], ok)
                self.assertEqual(sum("QuickToggleShortcut" in str(call) for call in calls), toggles)
                self.assertEqual(sum("disconnect" in call for call in calls), reconnects)
                if not ok:
                    self.assertTrue(result["retryable"])
                    self.assertIn("ADB 通信异常", result["error"])

    async def test_vpn_verify_deadline_bounds_persistent_offline(self):
        tick = [0]
        probes, toggles = 0, 0

        async def sleep(seconds):
            tick[0] += seconds

        async def run(argv, **kwargs):
            nonlocal probes, toggles
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                probes += 1
                if probes == 1:
                    return "tun0: DOWN"
                raise CommandExecutionError("device offline")
            if "QuickToggleShortcut" in str(argv):
                toggles += 1
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": True, "proxy_verify_vpn": True,
                                "proxy_timeout_seconds": 3})
        async with asyncio.timeout(1):
            result = await BootFlowRunner("adb.exe", run=run, sleep=sleep, clock=lambda: tick[0]).run_for_node(0, flow)
        self.assertFalse(result["ok"])
        self.assertIn("限定时间", result["error"])
        self.assertEqual((probes, toggles), (5, 1))

    async def test_proxy_up_skips_toggle_and_executor_intent_runs(self):
        calls = []

        async def run(argv, **kwargs):
            calls.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return "tun0: <POINTOPOINT,UP,LOWER_UP>"
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": True, "executor_enabled": True,
                                "executor_ready_delay_seconds": 0, "game_package": "",
                                "script_auto_confirm_ui": False})
        result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock()).run_for_node(0, flow)
        self.assertTrue(result["ok"])
        self.assertIn("proxy_already_up", result["steps"])
        self.assertFalse(any("QuickToggleShortcut" in str(call) for call in calls))
        self.assertTrue(any("RUN_SELECTED" in str(call) for call in calls))
        self.assertTrue(any("auto_confirm_ui" in call and "false" in call for call in calls))
        self.assertEqual(calls[0], ["adb.exe", "connect", "127.0.0.1:5555"])

    async def test_quick_toggle_verification_and_vpn_timeout(self):
        calls = []
        link_values = iter(["tun0: DOWN", "tun0: UP"])

        async def run(argv, **kwargs):
            calls.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return next(link_values)
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_timeout_seconds": 3, "executor_enabled": False,
                                "game_package": "", "script_trigger_mode": "tap_sequence",
                                "script_tap_steps": [{"x": 4, "y": 5, "delay_ms": 0}]})
        result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock()).run_for_node(0, flow)
        self.assertTrue(result["ok"])
        self.assertTrue(any("QuickToggleShortcut" in str(call) for call in calls))

        calls.clear()
        link_values = iter(["tun0: DOWN", "tun0: UP"])
        tap_flow = replace(flow, proxy_connect_mode="tap", proxy_tap_x=12, proxy_tap_y=34)
        result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock()).run_for_node(0, tap_flow)
        self.assertTrue(result["ok"])
        self.assertTrue(any("monkey" in call for call in calls))
        self.assertTrue(any(call[-4:] == ["input", "tap", "12", "34"] for call in calls))

        tick = [0]
        async def advance(seconds):
            tick[0] += seconds
        async def down(argv, **kwargs):
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return "tun0: DOWN"
            return ""
        result = await BootFlowRunner("adb.exe", run=down, sleep=advance, clock=lambda: tick[0]).run_for_node(0, flow)
        self.assertFalse(result["ok"])
        self.assertIn("tun0", result["error"])

    async def test_delay_screen_match_fallback_and_cancellation(self):
        image = np.arange(16, dtype=np.uint8).reshape(4, 4)
        image = np.repeat(image[:, :, None], 3, axis=2)
        from ldplayer2_core.image_hash import phash_image
        expected = phash_image(image, 0, 0, 4, 4)
        calls = []
        async def run(argv, **kwargs):
            calls.append(argv)
            return "1" if argv[-2:] == ["getprop", "sys.boot_completed"] else ""
        sleeps = []
        async def sleep(seconds):
            sleeps.append(seconds)
        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False, "executor_enabled": False,
                                "game_wait_mode": "screen_match", "game_package": "com.example.game",
                                "game_ready_region": "r", "game_ready_hashes": ["H"],
                                "script_trigger_mode": "tap_sequence", "script_tap_steps": [{"x": 1, "y": 2}]})
        result = await BootFlowRunner("adb", run=run, capture_frame=AsyncMock(return_value=image),
                                      sleep=sleep).run_for_node(0, flow,
                                      match_context={"region_rect": [0, 0, 4, 4], "hashes": {"H": expected}})
        self.assertTrue(result["ok"])
        self.assertIn("game_ready_matched", result["steps"])
        self.assertEqual(sleeps[0], 3)

        tick = [0]
        async def advance(seconds):
            tick[0] += seconds
        mismatch = np.zeros_like(image)
        result = await BootFlowRunner("adb", run=run, capture_frame=AsyncMock(return_value=mismatch),
                                      sleep=advance, clock=lambda: tick[0]).run_for_node(
            0, replace(flow, game_ready_timeout_seconds=5, game_ready_fallback_start=True,
                        game_ready_max_distance=0),
            match_context={"region_rect": [0, 0, 4, 4], "hashes": {"H": expected}})
        self.assertTrue(result["ok"])
        self.assertTrue(result["warnings"])
        stopped = await BootFlowRunner("adb", run=run, capture_frame=AsyncMock(return_value=mismatch),
                                       sleep=advance, clock=lambda: tick[0]).run_for_node(
            0, replace(flow, game_ready_timeout_seconds=5, game_ready_fallback_start=False,
                        game_ready_max_distance=0),
            match_context={"region_rect": [0, 0, 4, 4], "hashes": {"H": expected}})
        self.assertFalse(stopped["ok"])
        self.assertIn("匹配超时", stopped["error"])

        delay_sleeps = []
        async def record_sleep(seconds):
            delay_sleeps.append(seconds)
        delayed = await BootFlowRunner("adb", run=run, sleep=record_sleep).run_for_node(
            0, replace(flow, game_wait_mode="delay", game_wait_seconds=9))
        self.assertTrue(delayed["ok"])
        self.assertIn(9, delay_sleeps)

        entered = asyncio.Event()
        async def blocked(_seconds):
            entered.set()
            await asyncio.Future()
        task = asyncio.create_task(BootFlowRunner("adb", run=run, sleep=blocked).run_for_node(
            0, replace(flow, game_wait_mode="delay", game_wait_seconds=10)))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_boot_flow_retries_initial_adb_connect_timeout_and_disconnects(self):
        calls = []
        connect_attempts = [0]

        async def run(argv, **kwargs):
            calls.append(argv)
            if argv[1:2] == ["connect"]:
                connect_attempts[0] += 1
                if connect_attempts[0] == 1:
                    raise CommandExecutionError("command timed out after 5s")
                return "connected"
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1" if connect_attempts[0] >= 2 else ""
            return ""

        flow = parse_boot_flow({"mode": "managed", "proxy_enabled": False, "executor_enabled": False,
                                "game_package": "", "script_trigger_mode": "executor_intent"})
        result = await BootFlowRunner("adb.exe", run=run, sleep=AsyncMock()).run_for_node(1, flow)
        self.assertTrue(result["ok"], result)
        self.assertEqual(connect_attempts[0], 2)
        self.assertIn(["adb.exe", "disconnect", "127.0.0.1:5557"], calls)
        self.assertEqual(result["steps"], ["android_booted", "script_triggered"])

    async def test_boot_flow_multi_channel_resolution_conflict_and_launch_failure(self):
        # 1. Wildcard + explicit candidate resolves unique channel package and ignores proxy/executor
        calls = []

        async def run_aligames(argv, **kwargs):
            calls.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["pm", "list", "packages", "-3"]:
                return "\n".join([
                    "package:com.github.shadowsocks",
                    "package:com.xxexecutor.app",
                    "package:com.tanyu.cjhwy.aligames",
                ])
            return "Events injected: 1"

        flow = parse_boot_flow({
            "mode": "managed", "proxy_enabled": False, "executor_enabled": False,
            "game_package": "com.tanyu.cjhwy, com.tanyu.cjhwy.*",
            "game_activity": "com.tanyu.cjhwy/.SplashActivity",
            "game_wait_seconds": 0, "script_trigger_mode": "executor_intent",
        })
        result = await BootFlowRunner("adb.exe", run=run_aligames, sleep=AsyncMock()).run_for_node(4, flow)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["game_package"], "com.tanyu.cjhwy.aligames")
        # Cross-channel explicit activity is skipped and monkey launches the resolved channel package
        self.assertTrue(any(
            call[-5:] == ["monkey", "-p", "com.tanyu.cjhwy.aligames", "-c", "android.intent.category.LAUNCHER"]
            or ("monkey" in call and "com.tanyu.cjhwy.aligames" in call)
            for call in calls
        ))
        self.assertFalse(any("com.tanyu.cjhwy/.SplashActivity" in call for call in calls))

        # 2. Multiple matching channel packages abort safely without guessing
        async def run_conflict(argv, **kwargs):
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["pm", "list", "packages", "-3"]:
                return "package:com.tanyu.cjhwy\npackage:com.tanyu.cjhwy.m4399\n"
            return ""

        conflict = await BootFlowRunner("adb.exe", run=run_conflict, sleep=AsyncMock()).run_for_node(73, flow)
        self.assertFalse(conflict["ok"])
        self.assertFalse(conflict["retryable"])
        self.assertIn("com.tanyu.cjhwy", conflict["error"])
        self.assertIn("com.tanyu.cjhwy.m4399", conflict["error"])

        # 3. Zero matching channel packages abort cleanly with installed list
        async def run_missing(argv, **kwargs):
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["pm", "list", "packages", "-3"]:
                return "package:com.github.shadowsocks\npackage:com.other.game\n"
            return ""

        missing = await BootFlowRunner("adb.exe", run=run_missing, sleep=AsyncMock()).run_for_node(9, flow)
        self.assertFalse(missing["ok"])
        self.assertFalse(missing["retryable"])
        self.assertIn("com.other.game", missing["error"])

        # 4. Single package monkey failure is surfaced instead of silently continuing
        async def run_monkey_fail(argv, **kwargs):
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if "monkey" in argv:
                return "** No activities found to run, monkey aborted."
            return ""

        single_flow = parse_boot_flow({
            "mode": "managed", "proxy_enabled": False, "executor_enabled": False,
            "game_package": "com.tanyu.cjhwy", "game_wait_seconds": 0,
        })
        failed = await BootFlowRunner("adb.exe", run=run_monkey_fail, sleep=AsyncMock()).run_for_node(5, single_flow)
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["retryable"])
        self.assertIn("com.tanyu.cjhwy", failed["error"])

    async def test_boot_flow_quick_toggle_timeout_checks_tun0_before_retry_and_uses_15s_timeout(self):
        # Case A: First QuickToggleShortcut times out after 15s, but tun0 already came UP -> must NOT double-toggle
        calls_a: list[tuple[list[str], float | None]] = []
        tun_checks_a = iter(["tun0: DOWN", "tun0: UP", "tun0: UP"])
        sleeps_a: list[float] = []

        async def sleep_a(seconds):
            sleeps_a.append(seconds)

        async def run_already_up(argv, **kwargs):
            calls_a.append((argv, kwargs.get("timeout")))
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-3:] == ["service", "check", "activity"]:
                return "Service activity: found"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return next(tun_checks_a)
            if any("QuickToggleShortcut" in part for part in argv):
                raise CommandExecutionError("command timed out after 15s")
            return ""

        flow = parse_boot_flow({
            "mode": "managed", "proxy_enabled": True, "proxy_connect_mode": "quick_toggle",
            "executor_enabled": True, "executor_ready_delay_seconds": 0,
            "game_package": "", "script_trigger_mode": "executor_intent",
        })
        res_a = await BootFlowRunner("adb.exe", run=run_already_up, sleep=sleep_a).run_for_node(55, flow)
        self.assertTrue(res_a["ok"], res_a)
        toggle_calls_a = [(argv, timeout) for argv, timeout in calls_a if any("QuickToggleShortcut" in p for p in argv)]
        self.assertEqual(len(toggle_calls_a), 1)
        self.assertEqual(toggle_calls_a[0][1], 15)
        self.assertEqual(sleeps_a[0], 3.0)
        self.assertEqual(sleeps_a[1], 2.0)
        self.assertIn(["adb.exe", "disconnect", "127.0.0.1:5665"], [argv for argv, _ in calls_a])
        self.assertTrue(any(
            "com.xxexecutor.app/com.xxexecutor.ui.MainActivity" in argv
            for argv, _ in calls_a
        ))
        self.assertTrue(any(
            argv[-2:] == ["-f", "/storage/emulated/0/Android/data/com.xxexecutor.app/files/public/ldp_signal.json"]
            for argv, _ in calls_a
        ))

        # Case B: QuickToggle fails twice (backoff 2s -> 4s) before succeeding; direct executor launch retries twice;
        # resolved game activity launches via am start instead of monkey.
        calls_b: list[list[str]] = []
        sleeps_b: list[float] = []
        toggle_count = [0]
        exec_count = [0]
        tun_checks_b = iter(["tun0: DOWN", "tun0: DOWN", "tun0: DOWN", "tun0: UP"])

        async def sleep_b(seconds):
            sleeps_b.append(seconds)

        async def run_retry(argv, **kwargs):
            calls_b.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-3:] == ["service", "check", "activity"]:
                return "Service activity: found"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return next(tun_checks_b)
            if any("QuickToggleShortcut" in part for part in argv):
                toggle_count[0] += 1
                if toggle_count[0] <= 2:
                    raise CommandExecutionError("command timed out after 15s")
                return "Starting: Intent"
            if "com.xxexecutor.app/com.xxexecutor.ui.MainActivity" in argv:
                exec_count[0] += 1
                if exec_count[0] <= 2:
                    raise CommandExecutionError("device offline")
                return "Starting: Intent"
            if argv[-4:-1] == ["cmd", "package", "resolve-activity"] or (
                "resolve-activity" in argv and "com.tanyu.cjhwy" in argv
            ):
                return "priority=0 preferredOrder=0\ncom.tanyu.cjhwy/com.tanyu.cjhwy.SplashActivity\n"
            return ""

        game_flow = replace(flow, game_package="com.tanyu.cjhwy", game_wait_seconds=0)
        res_b = await BootFlowRunner("adb.exe", run=run_retry, sleep=sleep_b).run_for_node(1, game_flow)
        self.assertTrue(res_b["ok"], res_b)
        self.assertEqual(toggle_count[0], 3)
        self.assertEqual(exec_count[0], 3)
        self.assertEqual(res_b["steps"], ["android_booted", "proxy_started", "executor_started", "game_started", "script_triggered"])
        self.assertTrue(any("com.tanyu.cjhwy/com.tanyu.cjhwy.SplashActivity" in call for call in calls_b))
        self.assertFalse(any("monkey" in call for call in calls_b))
        self.assertIn(2.0, sleeps_b)
        self.assertIn(4.0, sleeps_b)

        # Case C: All 3 QuickToggleShortcut attempts fail while tun0 stays DOWN -> retryable=True failure
        async def run_all_fail(argv, **kwargs):
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if argv[-4:] == ["ip", "link", "show", "tun0"]:
                return "tun0: DOWN"
            if any("QuickToggleShortcut" in part for part in argv):
                raise CommandExecutionError("command timed out after 15s")
            return ""

        res_c = await BootFlowRunner("adb.exe", run=run_all_fail, sleep=AsyncMock()).run_for_node(64, flow)
        self.assertFalse(res_c["ok"])
        self.assertTrue(res_c["retryable"])

    async def test_core_agent_boot_flow_auto_reboot_and_script_signal_watch(self):
        cfg = test_config()
        cfg = replace(cfg, ops=replace(cfg.ops, boot_flow=parse_boot_flow({
            "mode": "managed", "executor_package": "com.xxexecutor.app",
        })))
        agent = CoreAgent(cfg, test_mode=False)
        sent: list[dict] = []

        async def fake_send(_ws, message):
            sent.append(message)

        agent._active_websocket = object()
        agent._send_json = fake_send
        agent.runtime.is_headless_instance = AsyncMock(return_value=True)
        agent.cpu_affinity.current_vbox_pid = AsyncMock(return_value=None)

        # 1. Retryable boot_flow failure emits core.node.reboot_request(boot_flow_failed)
        agent.boot_flow_runner.run_for_node = AsyncMock(return_value={
            "ok": False, "node_id": 64, "status": "failed", "retryable": True,
            "steps": ["android_booted"], "warnings": [], "error": "command timed out after 15s",
        })
        agent._schedule_boot_flow(64)
        await agent._boot_flow_tasks[64]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "core.node.reboot_request")
        self.assertEqual(sent[0]["payload"]["node_id"], 64)
        self.assertEqual(sent[0]["payload"]["reason"], "boot_flow_failed")

        # 2. Non-retryable static package config failure does NOT emit reboot request
        sent.clear()
        agent.boot_flow_runner.run_for_node = AsyncMock(return_value={
            "ok": False, "node_id": 73, "status": "failed", "retryable": False,
            "steps": ["android_booted"], "warnings": [], "error": "节点同时安装了多个匹配的游戏包",
        })
        agent._schedule_boot_flow(73)
        await agent._boot_flow_tasks[73]
        self.assertEqual(sent, [])

        # 3. Script signal file triggers rm -f + core.node.reboot_request(script_login_network_error)
        adb_cmds: list[list[str]] = []

        async def fake_run(argv, **kwargs):
            adb_cmds.append(argv)
            if "cat" in argv:
                return json.dumps({"action": "reboot", "reason": "login_network_error", "ts": 1798140000})
            return ""

        agent.runtime.run = fake_run
        triggered = await agent._poll_script_signal_once(37)
        self.assertTrue(triggered)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "core.node.reboot_request")
        self.assertEqual(sent[0]["payload"]["node_id"], 37)
        self.assertEqual(sent[0]["payload"]["reason"], "script_login_network_error")
        self.assertTrue(any("rm" in cmd and "ldp_signal.json" in cmd[-1] for cmd in adb_cmds))
        agent.close()

    async def test_android_boot_timeout_reports_bounded_vbox_tail_without_list2_and_hands_off_gate(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = test_config()
        cfg = replace(cfg, ops=replace(cfg.ops, boot_flow=parse_boot_flow({"mode": "managed"})))
        logger = Mock()
        agent = CoreAgent(cfg, config_path=root / "core_agent.json", logger=logger)
        self.addCleanup(agent.close)
        kit = agent.runtime.kit()
        state = {"index": 4, "headless_pid": 41, "headless_start_ticks": 140,
                 "broker_pid": 42, "broker_start_ticks": 240}
        save_state(kit.work, state)
        path = kit.work / "headless" / "leidian4" / "Logs" / "VBox.log"
        path.parent.mkdir(parents=True)
        path.write_text("ignored\n\nboot one\nboot two\n\nboot three\n", encoding="utf-8")
        agent.runtime.is_headless_instance = AsyncMock(return_value=True)
        agent.runtime.processes = AsyncMock(return_value=[])
        agent.runtime.list2 = AsyncMock(side_effect=AssertionError("must not query list2"))
        timeout_error = "等待 Android 启动完成超时（90 秒）"
        agent.boot_flow_runner.run_for_node = AsyncMock(return_value={"ok": False, "error": timeout_error})
        gate = agent.ops.gate
        watcher = asyncio.create_task(asyncio.Event().wait())
        async def cleanup():
            gate.release_regular(4)
            await asyncio.gather(watcher, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        self.assertTrue(gate.acquire_regular(4))
        gate._regular_watchers[4] = watcher

        async def send(node_id, *, reason, detail):
            self.assertIn(node_id, gate._timed_out_regular)
            self.assertEqual((node_id, reason, detail), (4, "boot_flow_failed", timeout_error))

        agent._send_node_reboot_request = AsyncMock(side_effect=send)
        agent._schedule_boot_flow(4)
        await agent._boot_flow_tasks[4]
        agent._send_node_reboot_request.assert_awaited_once()
        agent.runtime.list2.assert_not_awaited()
        summary = logger.warning.call_args.args[3].split("; ", 1)[1]
        self.assertIn("boot one | boot two | boot three", summary)
        self.assertNotIn("ignored", summary)
        self.assertLessEqual(len(summary), 300)

    async def test_script_signal_survives_disconnect_and_is_deleted_after_send(self):
        agent = CoreAgent(test_config(), test_mode=False)
        self.addCleanup(agent.close)
        actions = []

        async def run(argv, **kwargs):
            if "cat" in argv:
                actions.append("read")
                return '{"action":"reboot","reason":"login_network_error"}'
            self.assertIn("rm", argv)
            actions.append("delete")
            return ""

        async def send(websocket, message):
            self.assertIs(websocket, agent._active_websocket)
            self.assertEqual(message["payload"]["reason"], "script_login_network_error")
            actions.append("send")

        agent.runtime.run = run
        agent._send_json = send
        self.assertFalse(await agent._poll_script_signal_once(37))
        self.assertEqual(actions, ["read"])
        agent._active_websocket = object()
        self.assertTrue(await agent._poll_script_signal_once(37))
        self.assertEqual(actions, ["read", "read", "send", "delete"])

    async def test_script_signal_retries_delete_without_resending_reboot_request(self):
        agent = CoreAgent(test_config(), test_mode=False)
        self.addCleanup(agent.close)
        actions = []
        delete_attempts = 0
        sent = []

        async def run(argv, **kwargs):
            nonlocal delete_attempts
            if "cat" in argv:
                actions.append("read")
                return '{"action":"reboot","reason":"login_network_error"}'
            self.assertIn("rm", argv)
            delete_attempts += 1
            actions.append("delete")
            if delete_attempts == 1:
                raise TimeoutError("rm timed out")
            return ""

        async def send(_websocket, message):
            sent.append(message)

        agent.runtime.run = run
        agent._active_websocket = object()
        agent._send_json = send

        self.assertFalse(await agent._poll_script_signal_once(37))
        self.assertEqual(actions, ["read", "delete"])
        self.assertEqual(len(sent), 1)
        self.assertIn(37, agent._signal_pending_delete)
        self.assertTrue(await agent._poll_script_signal_once(37))
        self.assertEqual(actions, ["read", "delete", "delete"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn(37, agent._signal_pending_delete)


class SharedRuntimeConsumersTests(unittest.IsolatedAsyncioTestCase):
    async def test_headless_tap_and_start_app_use_tcp_without_adb_subprocess(self):
        from ldplayer2_core.live_capture import AdbRawCaptureError
        from ldplayer2_core.utils import async_run_exec

        commands = object.__new__(LDPlayerCommandAPI)
        tcp = SimpleNamespace(_run_exec_ok=AsyncMock())
        runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            headless_identity=AsyncMock(return_value=(10, 20)), run=async_run_exec,
            adb_raw_capturer=tcp, connected_adb={},
        )
        commands.runtime = runtime
        await commands.tap(2, 12, 34)
        await commands.start_app(2, "com.example.game", "com.example.game.MainActivity")
        self.assertEqual(
            [call.args[1] for call in tcp._run_exec_ok.await_args_list],
            ["input tap 12 34", "am start -n com.example.game/com.example.game.MainActivity"],
        )
        self.assertEqual(runtime.run, async_run_exec)
        self.assertEqual(runtime.connected_adb["127.0.0.1:5559"], (10, 20))

    async def test_headless_submitted_tcp_failure_never_replays_command(self):
        from ldplayer2_core.live_capture import AdbRawCaptureError
        from ldplayer2_core.utils import async_run_exec

        commands = object.__new__(LDPlayerCommandAPI)
        tcp = SimpleNamespace(_run_exec_ok=AsyncMock(side_effect=AdbRawCaptureError(
            "unknown result", reason="adb_failed", submitted=True,
        )), clear_serial_cache=Mock())
        runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            headless_identity=AsyncMock(return_value=(10, 20)), run=async_run_exec,
            adb_raw_capturer=tcp, connected_adb={"127.0.0.1:5559": (10, 20)},
        )
        commands.runtime = runtime
        with self.assertRaisesRegex(CommandExecutionError, "failed"):
            await commands.tap(2, 12, 34)
        tcp.clear_serial_cache.assert_called_once_with(2)

    async def test_headless_unsubmitted_tcp_failure_falls_back_once(self):
        from ldplayer2_core.live_capture import AdbRawCaptureError

        commands = object.__new__(LDPlayerCommandAPI)
        tcp = SimpleNamespace(_run_exec_ok=AsyncMock(side_effect=AdbRawCaptureError(
            "connection failed", reason="transport_unavailable", submitted=False,
        )))
        fallback_run = AsyncMock(return_value="ok")
        runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            headless_identity=AsyncMock(return_value=(10, 20)), run=fallback_run,
            adb_raw_capturer=tcp, connected_adb={},
        )
        commands.runtime = runtime
        commands.paths = SimpleNamespace(adb="adb.exe")
        with patch("ldplayer2_core.safe_command_api.async_run_exec", fallback_run):
            self.assertEqual(await commands.tap(2, 12, 34), "ok")
        tcp._run_exec_ok.assert_awaited_once()
        self.assertEqual(runtime.run.await_count, 2)
        self.assertEqual(runtime.run.await_args_list[0].args[0][1], "connect")
        self.assertEqual(runtime.run.await_args_list[1].args[0][-3:], ["tap", "12", "34"])

    async def test_headless_missing_never_falls_back_to_ld_exe(self):
        commands = object.__new__(LDPlayerCommandAPI)
        commands.runtime = SimpleNamespace(ops=lambda: CoreOpsConfig(launch_mode="headless"),
                                           is_headless_instance=AsyncMock(return_value=False), run=AsyncMock())
        base = LDPlayerCommandAPI.__mro__[1]
        for name, args in (("tap", (0, 2, 3)), ("start_app", (0, "com.example.app")),
                           ("screencap_to_shared_pictures", (0, "shot"))):
            with self.subTest(name=name), patch.object(base, name, new_callable=AsyncMock) as fallback:
                with self.assertRaisesRegex(CommandExecutionError, "headless instance 0 is not running"):
                    await getattr(commands, name)(*args)
                fallback.assert_not_awaited()
        commands.runtime.run.assert_not_awaited()

    async def test_headless_screenshot_reconnects_once_but_tap_does_not_repeat(self):
        commands = object.__new__(LDPlayerCommandAPI)
        commands.paths = test_paths()
        run = AsyncMock(side_effect=["", CommandExecutionError("offline"), "", "", "captured"])
        commands.runtime = SimpleNamespace(ops=lambda: CoreOpsConfig(launch_mode="headless"),
                                           is_headless_instance=AsyncMock(return_value=True), run=run)
        with patch("ldplayer2_core.safe_command_api.async_run_exec", run):
            self.assertEqual(await commands.screencap_to_shared_pictures(0, "shot"), "captured")
        self.assertEqual([call.args[0][1] for call in run.await_args_list],
                         ["connect", "-s", "disconnect", "connect", "-s"])
        for attempt in (run.await_args_list[1], run.await_args_list[-1]):
            shell = attempt.args[0][-1]
            self.assertIn("rc=$?", shell)
            self.assertIn("wc -c", shell)
            self.assertTrue(shell.endswith('exit "$rc"'))
            self.assertFalse(attempt.kwargs["log_error"])

        run.reset_mock()
        run.side_effect = ["", CommandExecutionError("offline"), ""]
        with self.assertRaisesRegex(CommandExecutionError, "offline"):
            await commands.tap(0, 2, 3)
        self.assertEqual([call.args[0][1] for call in run.await_args_list], ["connect", "-s", "disconnect"])

    async def test_safe_api_uses_runtime_for_lists_and_direct_adb_for_headless_commands(self):
        commands = object.__new__(LDPlayerCommandAPI)
        commands.paths = test_paths()
        commands.runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"), hidden=lambda: False,
            run=AsyncMock(return_value="ok"), list2=AsyncMock(return_value={
                0: LDPlayerProcessRecord(0, "headless", True, None, 7)}),
            is_headless_instance=AsyncMock(return_value=True), shutdown=AsyncMock(),
            launch=AsyncMock(return_value="launched"), kit=lambda: SimpleNamespace(root=None),
            wait_idle_service=AsyncMock(),
        )
        self.assertTrue(commands._hidden())
        self.assertEqual(await commands.get_running_list(), [0])
        self.assertEqual(await commands.get_admission_sample(), ([0], [0]))
        await commands.tap(0, 2, 3)
        await commands.start_app(0, "com.example.app")
        await commands.screencap_to_shared_pictures(0, "shot")
        self.assertEqual(commands.runtime.run.await_count, 6)
        self.assertEqual(commands.runtime.run.await_args_list[1].args[0][1:], ["-s", "127.0.0.1:5555", "shell", "input", "tap", "2", "3"])
        self.assertIsNone(await commands.sort_window())
        await commands.quit(0)
        commands.runtime.shutdown.assert_awaited_once_with(0)

    async def test_ops_gate_and_cpu_affinity_use_runtime_list(self):
        runtime = SimpleNamespace(list2=AsyncMock(return_value={0: LDPlayerProcessRecord(0, "v", True, None, 3)}),
                                  ops=lambda: CoreOpsConfig(launch_mode="headless"),
                                  is_headless_instance=AsyncMock(return_value=True),
                                  shutdown=AsyncMock(return_value="stopped"), is_booted=AsyncMock(return_value=True))
        from ldplayer2_core.ops_executor import OpsExecutor
        executor = OpsExecutor("c", Path(tempfile.mkdtemp()), Mock(paths=test_paths()), runtime=runtime)
        gate = executor.gate
        await gate.list2()
        await gate.quit_node(0)
        self.assertTrue(await gate.booted(0))
        runtime.list2.assert_awaited_once()
        runtime.shutdown.assert_awaited_once_with(0)
        runtime.is_booted.assert_awaited_once_with(0)

        record = LDPlayerProcessRecord(0, "v", True, None, 55)
        provider = AsyncMock(return_value={0: record})
        controller = CPUAffinityController(records_provider=provider)
        self.assertEqual(await controller.current_vbox_pid(0, "unused"), 55)
        self.assertEqual(provider.await_args.args[0], controller.list2_timeout_seconds)

        class ProcessApi:
            mask_width = 64
            def total_logical_processors(self): return 8
            def read_process(self, pid): return SimpleNamespace(process_mask=4, system_mask=255)
            def set_single_cpu(self, pid, cpu): return SimpleNamespace(process_mask=1 << cpu, system_mask=255)

        provider.reset_mock(return_value=True)
        provider.return_value = {0: record}
        controller = CPUAffinityController(ProcessApi(), records_provider=provider)
        result = await controller.apply_after_start(0, "unused")
        self.assertEqual(result["status"], "already_bound")
        self.assertEqual(provider.await_count, 1)

    async def test_headless_maintenance_helpers_and_quiet_exec(self):
        from ldplayer2_core.disk_maintenance import DiskMaintenance
        from ldplayer2_core.ld5_runtime import LD5Runtime
        from ldplayer2_core.live_capture import AdbRawScreencapCapturer
        from ldplayer2_core.utils import async_run_exec
        import sys

        # 1. DiskMaintenance._booted() uses runtime.is_booted in headless mode (never ld.exe)
        run_mock = AsyncMock(side_effect=AssertionError("ld.exe should not be called in headless mode"))
        runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            is_headless_instance=AsyncMock(return_value=True),
            is_booted=AsyncMock(return_value=True),
        )
        ops_stub = SimpleNamespace(data_dir=Path(tempfile.mkdtemp()), runtime=runtime, run=run_mock, paths=test_paths)
        disks = DiskMaintenance(ops_stub)
        self.assertEqual(await disks._booted(4), 4)
        runtime.is_booted.assert_awaited_once_with(4)

        # 2. LD5Runtime.launch(..., allow_headless=False) uses windowed --hide even in headless mode
        launch_run = AsyncMock(return_value="")
        kit = SimpleNamespace(root=None, install=Path(tempfile.mkdtemp()), work=Path(tempfile.mkdtemp()))
        rt = LD5Runtime(test_paths, lambda: CoreOpsConfig(launch_mode="headless"), lambda: kit, run=launch_run)
        await rt.launch(3, hidden=True, allow_headless=False)
        self.assertEqual(launch_run.await_args.args[0][1:], ["launch", "--index", "3", "--hide"])

        # 3. LDPlayerCommandAPI._headless_adb disconnects serial on failure
        adb_calls = []

        async def fail_adb(argv, **kwargs):
            adb_calls.append(argv)
            if "shell" in argv:
                raise CommandExecutionError("device offline", signed_return_code=1)
            return ""

        commands = object.__new__(LDPlayerCommandAPI)
        commands.paths = test_paths()
        commands.runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            is_headless_instance=AsyncMock(return_value=True),
            run=fail_adb,
        )
        with self.assertRaises(CommandExecutionError):
            await commands.tap(2, 10, 20)
        self.assertIn([test_paths().adb.strip('"'), "disconnect", "127.0.0.1:5559"], adb_calls)

        # 4. AdbRawScreencapCapturer._find_serial disconnects offline network transport before reconnecting
        capturer = AdbRawScreencapCapturer()
        capturer._list_online_devices = AsyncMock(side_effect=[
            ["127.0.0.1:5559\toffline"],
            ["127.0.0.1:5559\tdevice"],
        ])
        capturer._try_disconnect_network_serial = AsyncMock()
        capturer._try_connect_network_serial = AsyncMock(return_value=True)
        self.assertEqual(await capturer._find_serial(2), "127.0.0.1:5559")
        capturer._try_disconnect_network_serial.assert_awaited_once_with("127.0.0.1:5559")
        capturer._try_connect_network_serial.assert_awaited_once_with("127.0.0.1:5559")

        # 5. async_run_exec(log_error=False) suppresses log.error on non-zero exit while still raising
        with patch("ldplayer2_core.utils.log.error") as err_log:
            with self.assertRaises(CommandExecutionError):
                await async_run_exec([sys.executable, "-c", "import sys; sys.exit(1)"],
                                     timeout=5, log_output=False, log_error=False)
            err_log.assert_not_called()

        # 6. BootFlowRunner reconnects and retries once if ADB transiently drops before RUN_SELECTED
        retry_calls = []
        startservice_attempts = [0]

        async def flaky_adb(argv, **kwargs):
            retry_calls.append(argv)
            if argv[-2:] == ["getprop", "sys.boot_completed"]:
                return "1"
            if "startservice" in argv:
                startservice_attempts[0] += 1
                if startservice_attempts[0] == 1:
                    raise CommandExecutionError("device offline", signed_return_code=1)
            return ""

        flow = parse_boot_flow({
            "mode": "managed", "proxy_enabled": False, "executor_enabled": False,
            "game_package": "com.tanyu.cjhwy", "game_wait_mode": "delay", "game_wait_seconds": 0,
            "script_trigger_mode": "executor_intent",
        })
        res = await BootFlowRunner("adb.exe", run=flaky_adb, sleep=AsyncMock()).run_for_node(10, flow)
        self.assertTrue(res["ok"], res)
        self.assertEqual(startservice_attempts[0], 2)
        self.assertIn(["adb.exe", "disconnect", "127.0.0.1:5575"], retry_calls)
        self.assertEqual(res["steps"], ["android_booted", "game_started", "script_triggered"])

        # 7. build_headless_env defaults headless Pbuffer + 8 MiB SHM and forces skip-present while Pbuffer is active
        from ldplayer2_core.ld5_headless import build_headless_env
        work = Path(tempfile.mkdtemp())
        env_paced = build_headless_env(
            None, {"index": 3, "skip_minimized_present": False, "hidden_active_fps": 12, "hidden_idle_fps": 6}, work,
        )
        self.assertEqual(env_paced["LD_ANGLE_SKIP_MINIMIZED_PRESENT"], "1")
        self.assertEqual(env_paced["LD_ANGLE_HEADLESS_PBUFFER"], "1")
        self.assertEqual(env_paced["LD_ANGLE_HOST_SHM_MAX_BYTES"], str(8 * 1024 * 1024))
        self.assertEqual((env_paced["LD_ANGLE_HIDDEN_ACTIVE_FPS"], env_paced["LD_ANGLE_HIDDEN_IDLE_FPS"]), ("12", "6"))
        env_unpaced = build_headless_env(
            None, {"index": 3, "skip_minimized_present": False, "hidden_active_fps": 0, "hidden_idle_fps": 0}, work,
        )
        self.assertEqual(env_unpaced["LD_ANGLE_HEADLESS_PBUFFER"], "1")
        self.assertEqual(env_unpaced["LD_ANGLE_SKIP_MINIMIZED_PRESENT"], "1")
        with patch.dict(os.environ, {"LD_ANGLE_HEADLESS_PBUFFER": "0"}):
            env_pbuffer_off = build_headless_env(
                None, {"index": 3, "skip_minimized_present": False, "hidden_active_fps": 0, "hidden_idle_fps": 0}, work,
            )
        self.assertEqual(env_pbuffer_off["LD_ANGLE_HEADLESS_PBUFFER"], "0")
        self.assertEqual(env_pbuffer_off["LD_ANGLE_SKIP_MINIMIZED_PRESENT"], "0")
        env_custom_shm = build_headless_env(None, {"index": 3, "host_shm_max_bytes": 12 * 1024 * 1024}, work)
        self.assertEqual(env_custom_shm["LD_ANGLE_HOST_SHM_MAX_BYTES"], str(12 * 1024 * 1024))
        with patch.dict(os.environ, {"LD_ANGLE_HOST_SHM_MAX_BYTES": "16777216"}):
            env_env_shm = build_headless_env(None, {"index": 3, "host_shm_max_bytes": 12 * 1024 * 1024}, work)
        self.assertEqual(env_env_shm["LD_ANGLE_HOST_SHM_MAX_BYTES"], "16777216")

        # 8. Shared read-only AMD Vulkan pipeline cache (golden_*.parc) injection, promotion, delta guard, and opt-out
        import shutil
        from ldplayer2_core.ld5_headless import (
            latest_vk_golden_cache,
            prepare_vk_pipeline_cache_for_launch,
            promote_vk_pipeline_cache,
            vk_pipeline_cache_dir,
        )
        vk_work = Path(tempfile.mkdtemp())
        vk_dir = vk_pipeline_cache_dir(vk_work)
        try:
            with patch.dict(os.environ, {}, clear=False):
                for key in (
                    "AMD_VK_PIPELINE_CACHE_PATH",
                    "AMD_VK_PIPELINE_CACHE_FILENAME",
                    "AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME",
                    "LD_ANGLE_AMD_VK_SHARED_CACHE",
                ):
                    os.environ.pop(key, None)
                # Cold start: creates vkcache, sets per-VM filename, omits READ_ONLY_FILENAME until golden exists
                cold_env = build_headless_env(None, {"index": 11}, vk_work)
                self.assertEqual(Path(cold_env["AMD_VK_PIPELINE_CACHE_PATH"]), vk_dir)
                self.assertEqual(cold_env["AMD_VK_PIPELINE_CACHE_FILENAME"], "vm_11")
                self.assertNotIn("AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME", cold_env)

                # 4 KiB stub is never promoted
                (vk_dir / "vm_11.parc").write_bytes(b"A" * 4096)
                self.assertIsNone(promote_vk_pipeline_cache(vk_work, 11))
                self.assertIsNone(latest_vk_golden_cache(vk_work))

                # Full 512 KiB cache promotes into immutable golden_<ts>_<sha8>.parc and removes vm_11.parc
                full_v1 = b"V1" * (256 * 1024)
                (vk_dir / "vm_11.parc").write_bytes(full_v1)
                g1 = promote_vk_pipeline_cache(vk_work, 11)
                self.assertIsNotNone(g1)
                self.assertTrue(g1.name.startswith("golden_") and g1.name.endswith(".parc"))
                self.assertFalse((vk_dir / "vm_11.parc").exists())

                # Next launch injects exact READ_ONLY_FILENAME including .parc suffix
                warm_env = build_headless_env(None, {"index": 12}, vk_work)
                self.assertEqual(warm_env["AMD_VK_PIPELINE_CACHE_FILENAME"], "vm_12")
                self.assertEqual(warm_env["AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME"], g1.name)

                # Small 100 KiB delta (< 75% of 512 KiB golden) must NOT clobber base golden
                (vk_dir / "vm_12.parc").write_bytes(b"D" * (100 * 1024))
                self.assertIsNone(promote_vk_pipeline_cache(vk_work, 12))
                self.assertEqual(latest_vk_golden_cache(vk_work), g1)

                # Identical hash full cache is deduped and cleans up vm_12.parc
                (vk_dir / "vm_12.parc").write_bytes(full_v1)
                self.assertIsNone(promote_vk_pipeline_cache(vk_work, 12))
                self.assertEqual(latest_vk_golden_cache(vk_work), g1)
                self.assertFalse((vk_dir / "vm_12.parc").exists())

                # Driver upgrade full recompile (480 KiB >= 75% of 512 KiB, new hash) creates new versioned golden
                full_v2 = b"V2" * (240 * 1024)
                (vk_dir / "vm_13.parc").write_bytes(full_v2)
                g2 = promote_vk_pipeline_cache(vk_work, 13)
                self.assertIsNotNone(g2)
                self.assertNotEqual(g2, g1)
                self.assertTrue(g1.exists())  # Retains newest 2 so running VMs keep their handle
                self.assertEqual(latest_vk_golden_cache(vk_work), g2)

                # Third golden prunes oldest (g1), keeping newest 2 (g2, g3)
                full_v3 = b"V3" * (240 * 1024)
                (vk_dir / "vm_14.parc").write_bytes(full_v3)
                g3 = promote_vk_pipeline_cache(vk_work, 14)
                self.assertIsNotNone(g3)
                self.assertFalse(g1.exists())
                self.assertTrue(g2.exists() and g3.exists())
                self.assertEqual(latest_vk_golden_cache(vk_work), g3)

                # prepare_vk_pipeline_cache_for_launch clears stale per-VM stubs when golden exists
                (vk_dir / "vm_15.parc").write_bytes(b"S" * 4096)
                (vk_dir / "vm_15_1.parc").write_bytes(b"S" * 4096)
                self.assertEqual(prepare_vk_pipeline_cache_for_launch(vk_work, 15), g3)
                self.assertFalse((vk_dir / "vm_15.parc").exists())
                self.assertFalse((vk_dir / "vm_15_1.parc").exists())

                # Caller custom AMD_VK_PIPELINE_CACHE_PATH does not get our managed golden injected
                custom_dir = str(vk_work / "external_vk")
                with patch.dict(os.environ, {"AMD_VK_PIPELINE_CACHE_PATH": custom_dir}):
                    ext_env = build_headless_env(None, {"index": 16}, vk_work)
                    self.assertEqual(ext_env["AMD_VK_PIPELINE_CACHE_PATH"], custom_dir)
                    self.assertNotIn("AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME", ext_env)

                # Explicit opt-out disables all AMD_VK_* injection
                with patch.dict(os.environ, {"LD_ANGLE_AMD_VK_SHARED_CACHE": "0"}):
                    off_env = build_headless_env(None, {"index": 17}, vk_work)
                    self.assertNotIn("AMD_VK_PIPELINE_CACHE_PATH", off_env)
                    self.assertNotIn("AMD_VK_PIPELINE_CACHE_FILENAME", off_env)
                    self.assertNotIn("AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME", off_env)
        finally:
            shutil.rmtree(vk_work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
