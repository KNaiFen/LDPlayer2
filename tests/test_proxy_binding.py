from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from backend import api
from backend.ops_service import OpsService
from backend.ops_store import OpsStore
from backend.proxy_binding import (
    BindingCommit, BindingRequest, BindingState, ProxyBindingService, plan_bindings, target_fingerprint,
)
from ldplayer2_core.config import Mode, NodeConfig
from ldplayer2_core.operation_records import GateBudget, OperationRecords, RecordError
from ldplayer2_core.ops_executor import OPS_COMMANDS, OpsExecutor
from ldplayer2_core.proxy_config import (
    build_core_gateway_payload, gateway_config_version, parse_proxy_settings, parse_ss_client_host,
)
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import MaintenanceConflict, TaskCenter
from ldplayer2_core.utils import CommandExecutionError
from run_core_agent import CoreAgent
from tests.helpers import FakeCommands, auth_headers, make_config
from tests.test_core_agent_test_mode import test_config
from tests.test_proxy_integration import SS_PASSWORD, proxy_config
from tests.testdata.harness import seeded_backend_client


_SCRIPT = b'{ "recordInfo": {"playOnBoot": true}, "mergedRecords": [{"recordInfo":{"playOnBoot":true}}] }\r\n'


_TEST_TEMP_DIR: tempfile.TemporaryDirectory | None = None


def setUpModule() -> None:
    global _TEST_TEMP_DIR
    _TEST_TEMP_DIR = tempfile.TemporaryDirectory(prefix="ldplayer2-proxy-binding-tests-")


def tearDownModule() -> None:
    if _TEST_TEMP_DIR is not None:
        _TEST_TEMP_DIR.cleanup()


def binding_config(count: int = 20, *, ports: int = 20, metrics_db: str | None = None):
    metrics_db = metrics_db or str(Path(_TEST_TEMP_DIR.name) / "metrics.sqlite3")
    config = make_config(metrics_db)
    raw = proxy_config("default")
    core = raw["cores"]["default"]
    core.update(ss_client_host="simulator-gateway.local", allocation_strategy="explicit_only")
    core["shadowsocks"]["listen_port_end"] = 8387 + ports
    for i in range(3, 6):
        raw["egresses"].append({"id": f"exit{i}", "host": "192.0.2.1", "port": 1080})
    core["slots"] = [{"slot_id": f"slot{i}", "egress_type": "socks5", "egress_id": entry["id"]}
                     for i, entry in enumerate(raw["egresses"], 1)]
    return replace(
        config, nodes=tuple(NodeConfig("default", i, i, f"Node {i}") for i in range(1, count + 1)),
        proxy=parse_proxy_settings(raw, {"default"}),
    )


class BindingPlanTests(unittest.TestCase):
    def test_node_zero_is_valid_in_binding_requests_and_plans(self):
        config = binding_config(2)
        config = replace(config, nodes=(
            NodeConfig("default", 0, 0, "Zero"),
            NodeConfig("default", 1, 1, "One"),
        ))
        request = BindingRequest(node_ids=[0], rebalance_node_ids=[0], route_overrides={0: "slot1"})
        plan = plan_bindings(config, "default", request, {})
        self.assertEqual(plan["node_ports"], {"0": 8388})
        self.assertEqual(plan["sync_target_node_ids"], [0])
        self.assertEqual(plan["slot_distribution"][0]["after_node_ids"], [0])
        BindingCommit(**request.model_dump(), plan_revision=plan["plan_revision"])
        with self.assertRaises(ValidationError):
            BindingRequest(node_ids=[-1])
        with self.assertRaises(ValidationError):
            BindingRequest(route_overrides={-1: "slot1"})

    def test_full_rotation_then_reuse_only_the_deleted_slot(self):
        config = binding_config()
        body = BindingRequest()
        first = plan_bindings(config, "default", body, {})
        self.assertEqual(first["slot_distribution"][0]["after_node_ids"], [1, 6, 11, 16])
        core = replace(config.proxy.cores["default"], node_ports=first["node_ports"], slot_overrides=first["slot_overrides"])
        changed = replace(config, nodes=(*config.nodes[:1], *config.nodes[2:], NodeConfig("default", 21, 21, "New")),
                          proxy=replace(config.proxy, cores={"default": core}))
        next_plan = plan_bindings(changed, "default", body, {}, running=set())
        self.assertEqual(next_plan["node_ports"]["21"], first["node_ports"]["2"])
        self.assertEqual(next_plan["nodes"][-1]["planned_slot_id"], "slot2")
        self.assertTrue(all(node["route_action"] == "keep" for node in next_plan["nodes"][:-1]))
        for running, tombstones in ((None, frozenset()), ({2}, frozenset()), (set(), frozenset({2}))):
            unavailable = plan_bindings(changed, "default", body, {}, running=running, tombstone_ids=tombstones)
            self.assertEqual(unavailable["preserved_orphan_ports"], {"2": 8389})
            self.assertEqual(unavailable["port_shortage"], 1)
            self.assertEqual(unavailable["suggested_port_end"], 8408)

    def test_duplicate_manual_collision_and_override(self):
        config = binding_config(3, ports=3)
        old = config.proxy.cores["default"]
        core = replace(old, node_ports={"1": 8388, "2": 8388}, slot_overrides={"8389": "slot1", "8390": "slot2"})
        changed = replace(config, proxy=replace(config.proxy, cores={"default": core}))
        plan = plan_bindings(changed, "default", BindingRequest(), {})
        self.assertEqual({conflict["type"] for conflict in plan["conflicts"]}, {"duplicate_node_port", "manual_override"})
        core = replace(old, node_ports={"1": 8388, "2": 8389, "3": 8390},
                       slot_overrides={"8388": "slot1", "8389": "slot1", "8390": "slot1"})
        changed = replace(config, proxy=replace(config.proxy, cores={"default": core}))
        plan = plan_bindings(changed, "default", BindingRequest(
            mode="routes_only", rebalance_node_ids=[2], route_overrides={1: "slot5"},
        ), {})
        self.assertEqual([node["route_action"] for node in plan["nodes"]], ["change", "change", "keep"])
        self.assertEqual(plan["slot_overrides"]["8388"], "slot5")

    def test_host_validation_does_not_affect_gateway_version(self):
        config = binding_config(1)
        core = config.proxy.cores["default"]
        version = gateway_config_version(build_core_gateway_payload(config, "default", "pending"))
        edited = replace(config, proxy=replace(config.proxy, cores={"default": replace(core, ss_client_host="192.0.2.1")}))
        self.assertEqual(gateway_config_version(build_core_gateway_payload(edited, "default", "pending")), version)
        self.assertEqual(parse_ss_client_host(" 2001:db8::2 "), "2001:db8::2")
        for host in ("127.15.1.9", "::ffff:127.0.0.1", "localhost.", "0.0.0.0", "::", "bad host", "host\x00"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                parse_ss_client_host(host)

    def test_direct_slot_is_included_in_default_rotation_and_can_be_excluded(self):
        config = binding_config(12, ports=12)
        raw = proxy_config("default")
        core_raw = raw["cores"]["default"]
        core_raw.update(ss_client_host="simulator-gateway.local", allocation_strategy="explicit_only")
        core_raw["shadowsocks"]["listen_port_end"] = 8399
        for i in range(3, 6):
            raw["egresses"].append({"id": f"exit{i}", "host": "192.0.2.1", "port": 1080})
        core_raw["direct_egresses"] = [{"id": "direct1", "name": "Direct_1", "local_host": "0.0.0.0"}]
        core_raw["slots"] = [
            {"slot_id": "slot_direct", "egress_type": "direct", "egress_id": "direct1"},
            *[{"slot_id": f"slot{i}", "egress_type": "socks5", "egress_id": entry["id"]}
              for i, entry in enumerate(raw["egresses"], 1)],
        ]
        with_direct = replace(config, proxy=parse_proxy_settings(raw, {"default"}))
        default_plan = plan_bindings(with_direct, "default", BindingRequest(), {})
        by_slot = {entry["slot_id"]: entry["after_node_ids"] for entry in default_plan["slot_distribution"]}
        self.assertEqual(by_slot["slot_direct"], [1, 7])
        self.assertEqual([len(by_slot[key]) for key in by_slot], [2, 2, 2, 2, 2, 2])
        socks_only = plan_bindings(with_direct, "default", BindingRequest(include_direct=False), {})
        by_slot_socks = {entry["slot_id"]: entry["after_node_ids"] for entry in socks_only["slot_distribution"]}
        self.assertEqual(by_slot_socks["slot_direct"], [])
        self.assertEqual(sum(len(v) for v in by_slot_socks.values()), 12)


class OperationRecordsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / "vms" / "operationRecords"
        self.directory.mkdir(parents=True)
        self.first = self.directory / "first.record"
        self.first.write_bytes(_SCRIPT)
        self.records = OperationRecords(str(self.root / "ldconsole.exe"), self.root / "recovery.json")

    def disable(self):
        return self.records.disable(job_id="job", core_id="default", node_id=1)

    def test_top_level_only_multiple_and_zero_enabled(self):
        second = self.directory / "second.record"
        second.write_bytes(_SCRIPT)
        manifest = self.disable()
        self.assertEqual(len(manifest["records"]), 2)
        for path in (self.first, second):
            data = json.loads(path.read_bytes())
            self.assertFalse(data["recordInfo"]["playOnBoot"])
            self.assertTrue(data["mergedRecords"][0]["recordInfo"]["playOnBoot"])
        self.records.restore(manifest)
        self.assertEqual([path.read_bytes() for path in (self.first, second)], [_SCRIPT, _SCRIPT])
        self.records.recovery_path.unlink()
        second.unlink()
        self.first.write_bytes(b'{"recordInfo":{"playOnBoot":false}}')
        self.assertEqual(self.records.status()["play_on_boot_files"], [])
        self.assertEqual(len(self.disable()["records"]), 1)

    def test_malformed_or_missing_records_reject_before_writing(self):
        self.first.unlink()
        self.assertFalse(self.records.status()["ok"])
        self.first.write_bytes(_SCRIPT)
        (self.directory / "broken.record").write_bytes(b'{')
        (self.directory / "missing.record").write_bytes(b'{}')
        self.assertEqual(len(self.records.status()["errors"]), 2)
        with self.assertRaises(RecordError):
            self.disable()
        self.assertEqual(self.first.read_bytes(), _SCRIPT)
        self.assertFalse(self.records.recovery_path.exists())

    def test_partial_write_recovers_original_and_external_files_are_never_overwritten(self):
        from ldplayer2_core.config_recovery import atomic_write_bytes
        second = self.directory / "second.record"
        second.write_bytes(_SCRIPT)

        def interrupted(path, data):
            if path == second:
                raise OSError("simulated interruption")
            atomic_write_bytes(path, data)

        with patch("ldplayer2_core.operation_records.atomic_write_bytes", side_effect=interrupted), self.assertRaises(OSError):
            self.disable()
        manifest = self.records.load("default")
        self.assertNotEqual(self.first.read_bytes(), _SCRIPT)
        self.records.restore(manifest)
        self.assertEqual(self.first.read_bytes(), _SCRIPT)
        second.write_bytes(b"external edit")
        with self.assertRaisesRegex(RecordError, "second.record.*externally"):
            self.records.restore(manifest)
        self.assertEqual(second.read_bytes(), b"external edit")
        self.assertEqual(self.records.load("default")["state"], "conflict")


class CoreProvisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.records_dir = self.root / "vms" / "operationRecords"
        self.records_dir.mkdir(parents=True)
        self.script = self.records_dir / "example.record"
        self.script.write_bytes(_SCRIPT)
        self.device = self.root / "test-device"
        self.device.mkdir()
        self.calls = []
        self.running = False
        self.quit_fails = False
        self.quit_ignores = 0
        self.readback_fails = False
        self.rollback_readback_fails = False
        self.list2_output = None
        self.replacements = 0
        self.bridge = SimpleNamespace(core_id="default", data_dir=self.root, status=AsyncMock(return_value={
            "state": "running", "active_config_version": "expected",
        }))
        raw = build_core_gateway_payload(binding_config(1), "default", "expected")
        (self.root / "active_config.json").write_text(json.dumps(raw), encoding="utf-8")
        commands = SimpleNamespace(
            paths=SimpleNamespace(ldconsole=str(self.root / "ldconsole.exe"), adb=str(self.root / "adb.exe"),
                                  ldexe=str(self.root / "ld.exe")),
            launch=self.launch, quit=self.quit,
        )
        self.ops = OpsExecutor("default", self.root / "ops", commands, bridge=self.bridge, run=self.exec,
                               budget=GateBudget(quit=.11, quit_retry=.03, poll=.005, regular_turn=0))
        self.gate = self.ops.gate
        self.payload = {
            "node_id": 1, "job_id": "job", "port": 8388, "ss_client_host": "192.0.2.5",
            "expected_method": "aes-256-gcm", "expected_gateway_version": "expected",
            "expected_password_fingerprint": sha256(SS_PASSWORD.encode()).hexdigest()[:12],
        }

    async def provision(self, payload=None):
        from ldplayer2_core.shadowsocks_provision import ShadowsocksProvision
        payload = (payload or self.payload).copy()
        # Tests exercising the handler's preflight can call it with an already frozen group.
        if self.running:
            handler = ShadowsocksProvision(self.ops.commands.paths, self.bridge, gate=self.gate, run=self.exec)
            self.gate.members = (1,)
            return await handler.provision(payload)
        item_id = str(len(self.ops.entries))
        await self.ops.command("ops_begin", {"job_id": "job", "item_id": item_id, "attempt": 1,
                                           "kind": "proxy_bind", "mode": "node_online", "target": 1,
                                           "params": {"bindings": {"1": payload}}})
        await asyncio.gather(*self.ops._active)
        return self.ops.entries[item_id]["event"]["result"]

    def seed(self, *, count=1, profile_id=4):
        for name in ("profile.db", "config.db"):
            source = self.root / name
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("CREATE TABLE KeyValuePair (key TEXT PRIMARY KEY, valueType INTEGER, value BLOB)")
                if name == "profile.db":
                    db.execute("""CREATE TABLE Profile (
                        id INTEGER PRIMARY KEY, name TEXT, host TEXT, remotePort INTEGER, method TEXT, password TEXT,
                        route TEXT, remoteDns TEXT, proxyApps INTEGER, bypass INTEGER, individual TEXT
                    )""")
                    db.executemany("INSERT INTO Profile VALUES (?, 'Profile', 'old', 1234, 'old', 'old', 'all', 'dns', 1, 0, 'apps')",
                                   [(i + 4,) for i in range(count)])
                    db.execute("INSERT INTO KeyValuePair VALUES ('proxy', 5, X'6F6C64')")
                else:
                    db.execute("INSERT INTO KeyValuePair VALUES ('profileId', 4, ?)", (profile_id.to_bytes(8, "big"),))
                db.commit()
                for suffix in ("", "-wal", "-shm"):
                    shutil.copyfile(str(source) + suffix, self.device / (name + suffix))

    async def launch(self, node_id):
        self.calls.append(("launch", node_id))
        self.assertFalse(json.loads(self.script.read_bytes())["recordInfo"]["playOnBoot"])
        self.assertIn(node_id, self.gate.launched)
        self.running = True

    async def quit(self, node_id):
        self.calls.append(("quit", node_id))
        if self.quit_fails:
            raise CommandExecutionError("simulated quit failure")
        if self.quit_ignores > 0:
            self.quit_ignores -= 1
            return
        self.running = False

    async def exec(self, argv, **kwargs):
        args = tuple(str(value) for value in argv)
        self.calls.append(args)
        self.assertNotIn(SS_PASSWORD, repr(args))
        self.assertFalse(kwargs["log_output"])
        if args[1] == "launch":
            self.assertEqual(args[2:], ("--index", "1", "--hide"))
            await self.launch(1)
            return ""
        if args[1] == "quit":
            await self.quit(1)
            return ""
        if args[1:] == ("list2",):
            return self.list2_output if self.list2_output is not None else (
                "1,Test Phone,0,0,0,432,433\n" if self.running else "1,Test Phone,0,0,0,-1,-1\n"
            )
        if args[-1] in ("sys.boot_completed", "getprop sys.boot_completed"):
            return "1"
        if args[1] == "start-server":
            return ""
        if args[1] == "devices":
            return "List of devices attached\nemulator-5554\tdevice\nemulator-5556\tdevice\n"
        self.assertEqual(args[1:3], ("-s", "emulator-5556"))
        if args[3] == "pull":
            remote = args[4]
            filename = remote.rsplit("/", 1)[-1]
            expected_dir = "/data/user_de/0/com.github.shadowsocks/databases" if filename.startswith("config.db") else "/data/data/com.github.shadowsocks/databases"
            self.assertEqual(remote, f"{expected_dir}/{filename}")
            if ((args[-1].endswith("verified.db") and self.readback_fails)
                    or (args[-1].endswith("restored.db") and self.rollback_readback_fails)):
                Path(args[-1]).write_bytes(b"corrupt readback")
            else:
                shutil.copyfile(self.device / filename, args[-1])
        elif args[3] == "push":
            shutil.copyfile(args[4], self.device / "profile.db.ldp_tmp")
        elif args[4] == "stat":
            return "10008:10008\n"
        elif args[4].startswith("if test -f"):
            return "1" if (self.device / args[4].split()[3].rstrip(";").rsplit("/", 1)[-1]).is_file() else "0"
        elif args[4].startswith("mv "):
            self.replacements += 1
            (self.device / "profile.db.ldp_tmp").replace(self.device / "profile.db")
            for suffix in ("-wal", "-shm"):
                (self.device / ("profile.db" + suffix)).unlink(missing_ok=True)
        return ""

    async def test_provisions_wal_profile_and_its_editor_cache_with_verified_cleanup(self):
        self.seed()
        config_files = {path.name: path.read_bytes() for path in self.device.glob("config.db*")}
        result = await self.provision()
        self.assertTrue(result["ok"], result)
        self.assertNotIn(SS_PASSWORD, repr(result))
        with closing(sqlite3.connect(self.device / "profile.db")) as conn:
            self.assertEqual(conn.execute("SELECT * FROM Profile").fetchone(),
                             (4, "Profile", "192.0.2.5", 8388, "aes-256-gcm", SS_PASSWORD, "all", "dns", 1, 0, "apps"))
            self.assertEqual(dict(conn.execute("SELECT key, value FROM KeyValuePair")), {
                "proxy": b"192.0.2.5", "remotePortNum": b"8388", "encMethod": b"aes-256-gcm",
                "sitekey": SS_PASSWORD.encode(), "profileDirty": b"\x00",
            })
        self.assertEqual({path.name: path.read_bytes() for path in self.device.glob("config.db*")}, config_files)
        permission = next(i for i, call in enumerate(self.calls) if "chown 10008:10008" in str(call))
        move = next(i for i, call in enumerate(self.calls) if "mv /data/data/" in str(call))
        self.assertLess(permission, move)
        self.assertEqual(self.script.read_bytes(), _SCRIPT)
        self.assertFalse(self.gate.records.recovery_path.exists())

    async def test_rejects_wrong_version_or_pid_before_touching_scripts(self):
        result = await self.provision({**self.payload, "expected_gateway_version": "old"})
        self.assertIn("required active configuration", result["error"])
        self.running = True
        result = await self.provision()
        self.assertIn("still running", result["error"])
        self.assertNotIn(("launch", 1), self.calls)
        self.assertEqual(self.script.read_bytes(), _SCRIPT)

    async def test_invalid_profile_counts_and_active_id(self):
        for count, active, message in ((0, 4, "found 0"), (2, 4, "found 2"), (1, 99, "profileId does not match")):
            with self.subTest(count=count, active=active):
                for name in ("profile.db", "config.db"):
                    (self.root / name).unlink(missing_ok=True)
                self.seed(count=count, profile_id=active)
                result = await self.provision()
                self.assertIn(message, result["error"])
                self.assertFalse(result["recovery_required"])
                self.assertEqual(self.replacements, 0)

    async def test_readback_failure_rolls_back_and_quit_failure_keeps_scripts_disabled(self):
        self.seed()
        self.readback_fails = True
        self.quit_fails = True
        result = await self.provision()
        self.assertIn("original restored", result["error"])
        self.assertTrue(result["database_replacement_failed"])
        self.assertIn("instance or recording cleanup", result["error"])
        self.assertTrue(result["recovery_required"])
        self.assertNotIn(SS_PASSWORD, repr(result))
        self.assertEqual(self.replacements, 2)
        self.assertNotEqual(self.script.read_bytes(), _SCRIPT)
        with closing(sqlite3.connect(self.device / "profile.db")) as copy:
            self.assertEqual(copy.execute("SELECT host FROM Profile").fetchone(), ("old",))
        self.quit_fails = False
        self.assertTrue((await self.ops.command("ops_recover", {"scope": "all"}))["recovered"])
        self.assertFalse(self.running)
        self.assertFalse(self.gate.records.recovery_path.exists())
        self.assertEqual(self.script.read_bytes(), _SCRIPT)

    async def test_failed_database_rollback_requires_confirmation_even_after_cleanup(self):
        self.seed()
        self.readback_fails = self.rollback_readback_fails = True
        result = await self.provision()
        self.assertFalse(result["ok"])
        self.assertTrue(result["database_replacement_failed"])
        self.assertTrue(result["recovery_required"])
        self.assertIn("profile.db replacement failed; rollback failed", result["error"])
        self.assertIn("manually inspect or resynchronize", result["error"])
        self.assertEqual(self.replacements, 2)
        self.assertFalse(self.running)
        self.assertEqual(self.script.read_bytes(), _SCRIPT)
        self.assertFalse(self.gate.records.recovery_path.exists())
        self.assertFalse((await self.ops.command("ops_recover", {"scope": "all"}))["recovered"])

    async def test_quit_retries_once_and_never_force_kills(self):
        self.seed()
        self.quit_ignores = 1
        result = await self.provision()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["database_verified"])
        self.assertEqual(self.calls.count(("quit", 1)), 2)
        self.assertFalse(any(call[0] == "taskkill" for call in self.calls if isinstance(call, tuple)))

        self.calls.clear()
        self.quit_ignores = 99
        result = await self.provision()
        self.assertFalse(result["ok"])
        self.assertTrue(result["recovery_required"])
        self.assertTrue(result["database_verified"])
        self.assertEqual(self.calls.count(("quit", 1)), 2)
        self.assertFalse(any(call[0] == "taskkill" for call in self.calls))
        self.assertTrue(self.running)
        self.assertNotEqual(self.script.read_bytes(), _SCRIPT)
        self.assertEqual(self.gate.state, "conflict")

    async def test_inspection_and_explicit_recovery_of_legacy_crash_manifest(self):
        self.list2_output = "1,Test Phone,0,0,0,-1,-1\ninvalid line"
        with self.assertRaises(ValueError):
            await self.ops.command("ops_inspect", {})
        self.list2_output = None
        legacy = self.gate.legacy
        manifest = legacy.disable(job_id="old-job", core_id="default", node_id=1)
        legacy.mark_launch(manifest)
        self.running = True
        restarted = OpsExecutor("default", self.ops.data_dir, self.ops.commands, bridge=self.bridge, run=self.exec)
        result = await restarted.command("ops_inspect", {})
        self.assertTrue(result["legacy_binding_recovery"])
        self.assertEqual(result["launch_gate"], "conflict")
        self.assertTrue((await restarted.command("ops_recover", {"scope": "all"}))["recovered"])
        self.assertFalse(self.running)
        self.assertEqual(self.script.read_bytes(), _SCRIPT)
        self.assertFalse(legacy.recovery_path.exists())

    async def test_headless_provision_waits_for_adb_without_ld_exe_and_disconnects_offline(self):
        from ldplayer2_core.config import CoreOpsConfig
        from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
        self.seed()
        network = "127.0.0.1:5557"
        calls = []
        running = [False]
        device_replies = iter([
            f"List of devices attached\n{network}\toffline\n",
            f"List of devices attached\n{network}\tdevice\n",
        ])

        async def headless_exec(argv, **kwargs):
            args = tuple(str(value) for value in argv)
            calls.append(args)
            self.assertNotIn("ld.exe", args[0].lower())
            if args[1] == "start-server":
                return ""
            if args[1] in ("connect", "disconnect"):
                return ""
            if args[1] == "devices":
                return next(device_replies)
            if args[-2:] == ("getprop", "sys.boot_completed"):
                return "1"
            self.assertEqual(args[1:3], ("-s", network))
            if args[3] == "pull":
                filename = args[4].rsplit("/", 1)[-1]
                shutil.copyfile(self.device / filename, args[-1])
            elif args[3] == "push":
                shutil.copyfile(args[4], self.device / "profile.db.ldp_tmp")
            elif args[4] == "stat":
                return "10008:10008\n"
            elif args[4].startswith("if test -f"):
                return "1" if (self.device / args[4].split()[3].rstrip(";").rsplit("/", 1)[-1]).is_file() else "0"
            elif args[4].startswith("mv "):
                (self.device / "profile.db.ldp_tmp").replace(self.device / "profile.db")
                for suffix in ("-wal", "-shm"):
                    (self.device / ("profile.db" + suffix)).unlink(missing_ok=True)
            return ""

        launched = []
        stopped = []

        async def fake_launch(node_id, *, hidden=False):
            launched.append((node_id, hidden))
            running[0] = True

        async def fake_shutdown(node_id):
            stopped.append(node_id)
            running[0] = False

        async def fake_list2():
            return {1: LDPlayerProcessRecord(1, "ld5_headless_1", running[0], None, 9001 if running[0] else None)}

        runtime = SimpleNamespace(
            ops=lambda: CoreOpsConfig(launch_mode="headless"),
            list2=fake_list2,
            launch=fake_launch,
            shutdown=fake_shutdown,
            is_headless_instance=AsyncMock(return_value=True),
            is_booted=AsyncMock(return_value=True),
        )
        ops = OpsExecutor("default", self.root / "ops_headless", self.ops.commands, bridge=self.bridge,
                          run=headless_exec, runtime=runtime,
                          budget=GateBudget(quit=.11, quit_retry=.03, poll=.005, regular_turn=0))
        with patch("ldplayer2_core.shadowsocks_provision.asyncio.sleep", new=AsyncMock()):
            await ops.command("ops_begin", {"job_id": "job", "item_id": "headless-1", "attempt": 1,
                                            "kind": "proxy_bind", "mode": "node_online", "target": 1,
                                            "params": {"bindings": {"1": self.payload.copy()}}})
            await asyncio.gather(*ops._active)
        result = ops.entries["headless-1"]["event"]["result"]
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["database_verified"])
        self.assertEqual(launched, [(1, True)])
        self.assertIn(1, stopped)
        self.assertFalse(running[0])
        self.assertIn((self.ops.commands.paths.adb.strip('"'), "disconnect", network), calls)
        self.assertFalse(any("ld.exe" in call[0].lower() for call in calls))

    async def test_test_mode_reports_and_skips_all_provision_commands(self):
        agent = CoreAgent(test_config(), config_path=self.root / "core_agent.json", test_mode=True)
        self.assertNotIn("ops_v1", agent._capabilities())
        for name in OPS_COMMANDS:
            result = await agent._handle_command(name, {})
            self.assertTrue(result["skipped_execution"], result)


class BindingMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = binding_config(2, metrics_db=str(self.root / "metrics.sqlite"))
        self.config = replace(self.config, runtime=replace(self.config.runtime, max_running_nodes=1))
        self.registry = RemoteCoreRegistry(self.config)
        self.commands = FakeCommands(self.config)
        self.tc = TaskCenter(commands=self.commands, config=self.config)
        self.tc._admission_connections = lambda: {
            core.id: self.registry.connections.get(core.id) for core in self.config.cores}
        self.tc.admission.bind(lambda: self.tc.runtime.max_running_nodes,
                               self.tc._admission_sources, self.tc._admission_connections)
        self.commands.get_admission_sample = self.sample
        self.state = BindingState(self.root / "binding.json")
        self.ops_service = OpsService(OpsStore(self.root / "ops.sqlite3"), self.registry, self.tc, lambda **event: None)
        self.service = ProxyBindingService(
            self.state, lambda: self.config, lambda: self.registry, lambda: self.tc, asyncio.Lock(),
            self.apply, self.broadcast, self.ops_service,
        )
        self.ops_service.proxy = self.service
        self.connection = await self.registry.register("default", AsyncMock(), {
            "ops_v1": True, "ops_features": ["proxy_bind"], "proxy_gateway": True})
        self.preflight_rows = []
        self.calls = []
        self.block = asyncio.Event()
        self.reply = {"ok": True, "recovery_required": False}
        self.recovery_reply = {"ok": True, "recovered": True}
        self.events = {}
        self.request = self.enterContext(patch.object(self.registry, "request", side_effect=self.remote))
        self.enterContext(patch("ldplayer2_core.node._node_sleep", new=AsyncMock()))
        await self.ops_service.reconcile(self.connection)

    async def asyncTearDown(self):
        await self.ops_service.close()
        for actor in self.tc.actors.values():
            await actor.stop()
        await asyncio.to_thread(flush_sqlite_background_writes, 10)

    async def apply(self, core_id, changes):
        core = replace(self.config.proxy.cores[core_id], **changes)
        self.config = replace(self.config, proxy=replace(self.config.proxy, cores={core_id: core}))
        self.registry.config = self.config

    async def test_sync_enqueues_node_zero(self):
        self.config = replace(self.config, nodes=(
            NodeConfig("default", 0, 0, "Zero"),
            NodeConfig("default", 1, 1, "One"),
        ))
        self.registry.config = self.config
        self.service.broadcast = AsyncMock()
        request = BindingRequest(node_ids=[0])
        plan = self.service._plan("default", request)
        commit = BindingCommit(**request.model_dump(), plan_revision=plan["plan_revision"])
        with patch.object(self.ops_service, "enqueue") as enqueue:
            result = await self.service.sync("default", commit)
        self.assertTrue(result["ok"])
        self.assertEqual(self.config.proxy.cores["default"].node_ports["0"], 8388)
        self.assertEqual(enqueue.call_args.args[0:2], ("proxy_bind", {"default": ["default:0"]}))
        self.assertEqual(enqueue.call_args.args[2]["by_core"]["default"]["bindings"]["0"]["port"], 8388)

    async def broadcast(self):
        version = gateway_config_version(build_core_gateway_payload(self.config, "default", "pending"))
        await self.registry.handle_message(self.connection, {"type": "core.proxy.status", "payload": {
            "state": "running", "active_config_version": version,
        }})

    async def sample(self, core_id):
        return ([row["node_id"] for row in self.preflight_rows if row.get("android_started")],
                [row["node_id"] for row in self.preflight_rows])

    async def remote(self, core_id, command, payload=None, **kwargs):
        self.calls.append((core_id, command, payload))
        if command == "ops_inspect":
            return {
                "running_instances": list(self.preflight_rows), "node_ids": [1, 2], "launch_gate": "idle",
                "pending_recovery": False, "records_status": {"ok": True},
            }
        if command == "ops_snapshot":
            return {"items": list(self.events.values()), "launch_gate": "idle"}
        if command == "ops_recover":
            for event in self.events.values():
                if event["state"] == "recovery_required":
                    event.update(seq=event["seq"] + 1, state="failed", phase="recovered")
            return {**self.recovery_reply, "idle_targets": payload.get("targets", [])}
        self.assertEqual(command, "ops_begin")
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply == "wait":
            await self.block.wait()
        state = "recovery_required" if self.reply.get("recovery_required") else "succeeded"
        event = {**{key: payload[key] for key in ("job_id", "item_id", "attempt")}, "seq": 1, "state": state,
                 "phase": state, "result": self.reply, "error_message": self.reply.get("error")}
        self.events[event["item_id"]] = event
        await self.ops_service.receive_event(self.connection, event)
        return {"accepted": True, "state": "running"}

    def body(self, **changes):
        params = BindingRequest(node_ids=[1], **changes)
        plan = plan_bindings(self.config, "default", params, self.state.verified)
        return BindingCommit(**params.model_dump(), plan_revision=plan["plan_revision"])

    async def wait_state(self, state):
        async with asyncio.timeout(3):
            while True:
                await self.tc._running_indexes_by_core()
                self.ops_service._advance()
                if self.service.job("default")["state"] == state:
                    return
                await asyncio.sleep(0.01)

    async def test_running_pid_reserves_capacity_and_non_target_quit_unblocks_binding(self):
        self.preflight_rows = [{"node_id": 91, "android_started": False, "dnplayer_pid": 123, "vbox_pid": None}]
        self.tc.nodes["default:2"].status = True
        await self.service.sync("default", self.body())
        await self.wait_state("waiting_for_slot")
        job = self.service.job("default")
        self.assertEqual(job["occupied_count"], 2)
        self.assertEqual(job["running_business_nodes"], [
            {"node_key": "default:2", "core_id": "default", "node_id": 2, "managed": True, "death_time": None},
            {"node_key": "default:91", "core_id": "default", "node_id": 91, "managed": False, "death_time": None},
        ])
        self.assertFalse(any(command == "ops_begin" for _, command, _ in self.calls))
        for operation in (lambda: self.tc.launch_node(1), lambda: self.tc.reboot_node(1)):
            with self.assertRaises(MaintenanceConflict):
                await operation()
        await self.tc.quit_node(2)
        self.preflight_rows.clear()
        await self.wait_state("completed")
        self.assertIn("default:1", BindingState(self.state.path).verified)
        self.assertFalse(self.tc.admission.maintenance_conflicts())
        self.assertNotIn(SS_PASSWORD, repr(self.calls))

    async def test_offline_core_makes_capacity_unknown(self):
        remote = replace(self.config.cores[0], id="Other")
        self.config = replace(
            self.config, cores=(*self.config.cores, remote),
            nodes=(*self.config.nodes, NodeConfig("Other", 3, 3, "Other node")),
        )
        await self.service.sync("default", self.body())
        await self.wait_state("waiting_for_slot")
        self.assertEqual(self.service.job("default")["unavailable_core_ids"], ["Other"])
        self.assertFalse(any(cmd == "ops_begin" for _, cmd, _ in self.calls))

    async def test_remote_timeout_persists_guard_until_explicit_recovery(self):
        self.reply = RemoteCoreError("synthetic timeout")
        await self.service.sync("default", self.body())
        await self.wait_state("recovery_required")
        self.assertTrue(self.tc.is_maintenance_target("default:1"))
        self.assertEqual(self.service.job("default")["target_node_id"], 1)
        with self.assertRaises(MaintenanceConflict):
            await self.tc.quit_node(1)
        self.assertTrue((await self.service.recover("default"))["recovered"])
        self.assertFalse(self.tc.is_maintenance_target("default:1"))

    async def test_worker_cancellation_keeps_guard_on_backend_restart(self):
        self.reply = "wait"
        await self.service.sync("default", self.body())
        await self.wait_state("provisioning")
        await self.ops_service.close()
        self.tc.admission.release_confirmed_online("default:1")
        self.ops_service = OpsService(OpsStore(self.ops_service.store.path), self.registry, self.tc, lambda **event: None)
        self.ops_service.proxy = self.service
        self.service.ops = self.ops_service
        self.ops_service.restore()
        self.assertTrue(self.tc.is_maintenance_target("default:1"))
        await self.ops_service.reconcile(self.connection)
        await self.service.recover("default")
        self.assertFalse(self.tc.is_maintenance_target("default:1"))

    async def test_failed_database_rollback_invalidates_verification_and_blocks_until_recover(self):
        await self.apply("default", {"node_ports": {"1": 8388}})
        core = self.config.proxy.cores["default"]
        old = {"port": 8388, "verified_at": "2026-01-01T00:00:00",
               "target_fingerprint": target_fingerprint("default", 1, core, core.ss_client_host, 8388)}
        self.state.save(verified_nodes={"default:1": old})
        self.tc.lifecycle_state = "running"
        resume = self.enterContext(patch.object(self.tc, "resume", new_callable=AsyncMock))
        self.reply = {
            "ok": False, "recovery_required": True,
            "error": "profile.db replacement failed; rollback failed; manually inspect or resynchronize this node",
        }
        params = BindingRequest(ss_client_host="192.0.2.8")
        plan = self.service._plan("default", params)
        await self.service.sync("default", BindingCommit(**params.model_dump(), plan_revision=plan["plan_revision"]))
        await self.wait_state("recovery_required")
        saved = BindingState(self.state.path)
        job = self.service.job("default")
        self.assertEqual(job["state"], "recovery_required")
        self.assertTrue(job["recovery_required"])
        self.assertEqual(job["target_node_id"], 1)
        self.assertEqual(job["error"], self.reply["error"])
        self.assertEqual(saved.verified, {})
        self.assertEqual([payload["target"] for _, command, payload in self.calls if command == "ops_begin"], [1])
        self.assertEqual(self.tc.lifecycle_state, "running")
        resume.assert_not_awaited()
        for operation in (self.tc.quit_node(1), self.tc.click_node(1, 0, 0), self.tc.screenshot_node(1)):
            with self.assertRaises(MaintenanceConflict):
                await operation
        self.recovery_reply = {"ok": True, "recovered": False}
        recovery = await self.service.recover("default")
        self.assertFalse(recovery["recovered"])
        self.assertEqual(recovery["job"]["state"], "running")
        self.assertEqual(recovery["job"]["results"][0]["error"], self.reply["error"])
        self.assertFalse(self.tc.is_maintenance_target("default:1"))
        resume.assert_not_awaited()

    async def test_empty_maintenance_items_fall_back_to_job_updated_at(self):
        job = {
            "id": "empty-job", "status": "running", "items": [],
            "params": {"by_core": {"default": {"bindings": {}}}},
            "created_at": "created", "updated_at": "updated",
        }
        with (patch.object(self.ops_service.store, "list", return_value={"items": [{"id": "empty-job"}]}),
              patch.object(self.ops_service.store, "get", return_value=job)):
            result = self.service.job("default")
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["updated_at"], "updated")

    async def test_database_verified_survives_cleanup_timeout_recovery(self):
        self.reply = {
            "ok": False, "recovery_required": True, "database_verified": True,
            "error": "instance exit confirmation: TimeoutError (android_started=False, dnplayer_pid=432, vbox_pid=433)",
        }
        params = BindingRequest(node_ids=[1])
        plan = self.service._plan("default", params)
        await self.service.sync("default", BindingCommit(**params.model_dump(), plan_revision=plan["plan_revision"]))
        await self.wait_state("recovery_required")
        saved = BindingState(self.state.path)
        self.assertEqual(self.service.job("default")["state"], "recovery_required")
        self.assertIn("default:1", saved.verified)
        self.assertEqual(saved.verified["default:1"]["port"], 8388)

    async def test_revision_conflict_and_starting_refuse_before_config_is_written(self):
        request = self.body()
        tc = self.tc
        tc.lifecycle_state = "starting"
        with self.assertRaises(MaintenanceConflict):
            await self.service.sync("default", request)
        tc.lifecycle_state = "stopped"
        self.config = replace(self.config, nodes=tuple(reversed(self.config.nodes)))
        with self.assertRaises(HTTPException) as error:
            await self.service.sync("default", request)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIsNone(self.state.job)

    async def test_enqueue_failure_rolls_back_proxy_binding_config(self):
        before = self.config.proxy.cores["default"]
        with patch.object(self.ops_service, "enqueue", side_effect=RuntimeError("enqueue failed")):
            with self.assertRaisesRegex(RuntimeError, "enqueue failed"):
                await self.service.sync("default", self.body())
        after = self.config.proxy.cores["default"]
        self.assertEqual(after, before)
        self.assertIsNone(self.state.job)

    async def test_hot_routes_use_no_provisioning_commands_or_pause(self):
        await self.apply("default", {"node_ports": {"1": 8388, "2": 8389}, "slot_overrides": {"8388": "slot1"}})
        await self.broadcast()
        self.service.broadcast = AsyncMock()  # The connected Core still reports the previous version.
        body = self.body(mode="routes_only", route_overrides={1: "slot3"})
        task = asyncio.create_task(self.service.routes("default", body))
        await asyncio.sleep(0)
        self.service.broadcast.assert_awaited_once()
        self.assertFalse(task.done())
        await self.broadcast()
        result = await task
        self.assertEqual(result["updated_ports"], [8388])
        self.assertEqual(result["allocation_strategy"], "explicit_only")
        self.assertTrue(result["route_overrides_effective"])
        self.assertTrue(result["gateway_applied"])
        self.assertEqual(self.config.proxy.cores["default"].slot_overrides, {"8388": "slot3"})
        self.assertEqual([call for call in self.calls if call[1] != "ops_snapshot"], [])
        self.assertFalse(self.tc.admission.maintenance_conflicts())

    async def test_revision_rejects_changed_orphan_occupancy_and_request(self):
        await self.apply("default", {"node_ports": {"91": 8388}})
        self.preflight_rows = [{"node_id": 91}]
        params = BindingRequest(node_ids=[1])
        sample = await self.service._preflight("default")
        plan = self.service._plan("default", params, sample)
        self.assertEqual(plan["preserved_orphan_ports"], {"91": 8388})
        commit = BindingCommit(**params.model_dump(), plan_revision=plan["plan_revision"])
        with self.assertRaises(HTTPException) as error:
            await self.service.sync("default", commit.model_copy(update={"include_direct": False}))
        self.assertEqual((error.exception.status_code, error.exception.detail), (409, "binding plan revision changed"))
        self.preflight_rows.clear()
        with self.assertRaises(HTTPException) as error:
            await self.service.sync("default", commit)
        self.assertEqual((error.exception.status_code, error.exception.detail), (409, "binding plan revision changed"))
        self.assertIsNone(self.state.job)


class BindingMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_incidents_use_frozen_route_and_expected_timeout_is_excluded(self):
        with tempfile.TemporaryDirectory() as root:
            config = binding_config(1, metrics_db=str(Path(root) / "metrics.sqlite"))
            commands = FakeCommands(config)
            route = {"primary_egress_id": "exitA", "active_egress_id": "exitB", "active_egress_name": "Line B"}
            tc = TaskCenter(commands=commands, config=config, proxy_route_resolver=lambda *_: route)
            node = tc.nodes["default:1"]
            self.addAsyncCleanup(tc.actors["default:1"].stop)
            with patch("ldplayer2_core.node._node_sleep", new=AsyncMock()):
                node.run_require_success = False
                await tc._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
                node.run_require_success = True
                await tc._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
                original_reboot = commands.reboot

                async def change_route_during_reboot(*args, **kwargs):
                    route.update(active_egress_id="exitC", active_egress_name="Line C")
                    await original_reboot(*args, **kwargs)

                with patch.object(commands, "reboot", side_effect=change_route_during_reboot):
                    await tc._reboot_node(node, event_source="scheduler", reason="detection_reboot")
                await tc._reboot_node(node, event_source="scheduler", reason="detection_reboot")
                await tc.reboot_node(1)
                with patch.object(commands, "reboot", side_effect=RemoteCoreError("synthetic disconnected")):
                    with self.assertRaises(RemoteCoreError):
                        await tc._reboot_node(node, event_source="scheduler", reason="detection_reboot")
                tc.proxy_route_resolver = lambda *_: None
                await tc._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
                tc.proxy_route_resolver = api._resolve_proxy_route
                with patch.object(api, "build_node_proxy_info", return_value={
                    "gateway_applied": True, "primary_egress_id": "line-a", "primary_egress_name": "Line A",
                    "active_egress_id": None, "active_egress_type": None,
                }):
                    await tc._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
                    await tc._reboot_node(node, event_source="scheduler", reason="detection_reboot")
                self.assertTrue(await asyncio.to_thread(flush_sqlite_background_writes, 10))
                rows = {row["active_egress_id"]: row for row in tc.metrics.get_proxy_line_metrics(
                    "default", 7, {"exitB": 2}, {},
                )}
                self.assertEqual((rows["exitB"]["timeout_count"], rows["exitB"]["stuck_reboot_count"]), (1, 1))
                self.assertEqual(rows["exitB"]["incidents_per_bound_node"], 1)
                self.assertEqual(rows["exitB"]["unavailable_incident_count"], 0)
                self.assertEqual(rows["exitC"]["stuck_reboot_count"], 1)
                self.assertTrue(rows[""]["is_unknown"])
                self.assertEqual(rows[""]["timeout_count"], 1)
                self.assertEqual(rows[""]["unavailable_incident_count"], 0)
                unavailable = rows["line-a"]
                self.assertFalse(unavailable["is_unknown"])
                self.assertEqual(unavailable["egress_name"], "Line A")
                self.assertEqual((unavailable["timeout_count"], unavailable["stuck_reboot_count"]), (1, 1))
                self.assertEqual(unavailable["unavailable_incident_count"], 2)
                with closing(sqlite3.connect(config.console.metrics_db)) as db:
                    self.assertEqual(db.execute(
                        "SELECT primary_egress_id FROM daily_proxy_line_metrics WHERE active_egress_id='' "
                        "ORDER BY primary_egress_id"
                    ).fetchall(), [("",), ("line-a",)])
                    db.execute("UPDATE daily_proxy_line_metrics SET egress_name='未确认/未绑定' WHERE primary_egress_id='line-a'")
                    db.commit()
                    rows = {row["active_egress_id"]: row for row in tc.metrics.get_proxy_line_metrics("default", 7, {}, {})}
                    self.assertEqual(rows["line-a"]["egress_name"], "line-a")
                    db.execute(
                        """INSERT INTO daily_proxy_line_metrics
                           (day, core_id, node_id, primary_egress_id, active_egress_id, egress_name, timeout_count)
                           VALUES (?, 'default', 1, 'line-a', 'line-a', 'Historic A', 1)""",
                        ((date.today() - timedelta(days=1)).isoformat(),),
                    )
                    db.commit()
                for names, expected in (({}, "Historic A"), ({"line-a": "Renamed A"}, "Renamed A")):
                    rows = {row["active_egress_id"]: row for row in tc.metrics.get_proxy_line_metrics("default", 7, {}, names)}
                    self.assertEqual(rows["line-a"]["egress_name"], expected)
                    self.assertEqual(rows["line-a"]["unavailable_incident_count"], 2)


class BindingApiTests(unittest.TestCase):
    def test_explicit_switch_conflict_and_offline_single_node_route_update(self):
        with seeded_backend_client() as client:
            headers = auth_headers(client)
            core_id = api.config.cores[0].id
            target, other = [node.node_id for node in api.config.nodes if node.core_id == core_id][:2]
            orphan = 29990
            raw = proxy_config(core_id)
            raw["cores"][core_id].update(
                allocation_strategy="legacy_modulo", node_ports={str(target): 8388, str(other): 8389, str(orphan): 8390},
                ss_client_host="192.0.2.9",
            )
            raw["cores"][core_id]["shadowsocks"]["listen_port_end"] = 8390
            response = client.put("/settings/config", headers=headers, json={"config": {"proxy": raw}})
            self.assertEqual(response.status_code, 200, response.text)
            path = f"/proxy/cores/{core_id}/bindings"
            switch = {"switch_to_explicit_only": True}
            response = client.post(path + "/preview", headers=headers, json={"mode": "ports_only", **switch})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["detail"], "ports_only cannot switch allocation_strategy to explicit_only")
            params = {"mode": "routes_only", "node_ids": [target], "route_overrides": {str(target): "slotA"}}
            response = client.post(path + "/preview", headers=headers, json={**params, **switch})
            self.assertEqual(response.status_code, 200, response.text)
            conflict = {"type": "unpinned_ports_on_explicit_switch", "ports": [8389, 8390], "node_ids": sorted([other, orphan])}
            self.assertEqual(response.json()["conflicts"], [conflict])
            commit = {**params, **switch, "plan_revision": response.json()["plan_revision"]}
            response = client.put(path + "/routes", headers=headers, json=commit)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["conflicts"], [conflict])
            response = client.post(path + "/preview", headers=headers, json=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["slot_overrides"], {"8388": "slotA"})
            edit = {**params, "plan_revision": response.json()["plan_revision"]}
            response = client.put(path + "/routes", headers=headers, json={**edit, "mode": "ports_and_routes"})
            self.assertEqual(response.status_code, 409)
            response = client.put(path + "/routes", headers=headers, json=edit)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {
                "ok": True, "updated_ports": [8388], "route_change_count": 1, "allocation_strategy": "legacy_modulo",
                "route_overrides_effective": False, "gateway_applied": False,
                "tcp_notice": "已有 TCP 连接沿用原线路，新连接使用新线路。",
            })
            self.assertEqual(api.config.proxy.cores[core_id].slot_overrides, {"8388": "slotA"})

    def test_auth_validation_guard_and_delete_invalidation(self):
        with seeded_backend_client() as client:
            headers = {"Authorization": "Bearer " + client.post("/auth/login", json={
                "username": api.config.console.auth_username, "password": api.config.console.auth_password,
            }).json()["token"]}
            core_id = api.config.cores[0].id
            path = f"/proxy/cores/{core_id}/line-metrics"
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(path + "?days=91", headers=headers).status_code, 422)
            self.assertEqual(client.get(path, headers=headers).json()["lines"], [])
            target = next(node for node in api.config.nodes if node.core_id == core_id)
            api.task_center.admission.restore_node_online(target.key)
            for path in ("/task-center/start", "/task-center/resume"):
                self.assertEqual(client.post(path, headers=headers).status_code, 409, path)
            with self.assertRaises(MaintenanceConflict):
                api.task_center.core_quitall(core_id)
            self.assertEqual(client.put("/settings/config", headers=headers, json={"config": {}}).status_code, 409)
            for path in ("/viewer/card-preview", "/viewer/live"):
                result = client.post(path, headers=headers, json={"core_id": core_id, "node_id": target.node_id})
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(result.json()["detail"], "maintenance is active")
            api.task_center.admission.release_confirmed_online(target.key)
            node = api.config.nodes[-1]
            api.proxy_bindings.state.save(verified_nodes={
                node.key: {"port": 8388, "target_fingerprint": "0" * 64, "verified_at": "2026-01-01T00:00:00"},
            })
            from ldplayer2_core.config import load_raw_config
            original = load_raw_config()
            raw = deepcopy(original)
            raw["nodes"] = [item for item in original["nodes"]
                            if (item["core_id"], item["node_id"]) != (node.core_id, node.node_id)]
            response = client.put("/settings/config", headers=headers, json={"config": {"nodes": raw["nodes"]}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(node.key, api.proxy_bindings.state.verified)
            backup = api.config_backups.create(raw, reason="test_node_removed", changed_fields=["nodes"])
            response = client.put("/settings/config", headers=headers, json={"config": {"nodes": original["nodes"]}})
            self.assertEqual(response.status_code, 200, response.text)
            verified = {"port": 8388, "target_fingerprint": "0" * 64, "verified_at": "2026-01-01T00:00:00"}
            api.proxy_bindings.state.save(verified_nodes={node.key: verified})
            response = client.post(f"/settings/config/backups/{backup['id']}/restore", headers=headers, json={"confirm": True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(node.key, api.proxy_bindings.state.verified)
            response = client.post("/nodes", headers=headers, json={"index": 777})
            self.assertEqual(response.status_code, 200, response.text)
            api.proxy_bindings.state.save(verified_nodes={"default:777": verified})
            response = client.delete("/nodes/777", headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("default:777", api.proxy_bindings.state.verified)
