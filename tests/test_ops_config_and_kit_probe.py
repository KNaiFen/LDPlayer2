import asyncio
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend.ops_api import OpsRuntime
from ldplayer2_core.config import (CoreOpsConfig, PerformanceModeConfig, cores_to_public_raw, cores_to_raw,
                                   parse_performance_mode, parse_cores)
from ldplayer2_core.ld5_runtime import host_memory_snapshot
from ldplayer2_core.ops_kit import ADBLOCK, FLEET, HeadlessIdentityError, OpsKit, SCRIPTS, STOCK_FILES
from ldplayer2_core.utils import CommandExecutionError
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from run_core_agent import CoreAgent, core_agent_config_to_raw, parse_core_agent_config
from scripts.import_ss2socks5_config import convert as import_proxy_config
from tests.helpers import make_config
from tests.test_core_agent_test_mode import test_config


class OpsConfigTests(unittest.TestCase):
    def test_headless_shared_system_switch_defaults_off(self):
        self.assertFalse(CoreOpsConfig().headless_shared_system_vmdk_enabled)
        enabled = CoreOpsConfig(headless_shared_system_vmdk_enabled=True)
        core = replace(make_config("data/test-shared-switch.sqlite3").cores[0], ops=enabled)
        self.assertTrue(parse_cores(cores_to_raw((core,)))[0].ops.headless_shared_system_vmdk_enabled)

    def test_performance_mode_new_fields_validate_and_old_wire_roundtrips(self):
        legacy = parse_performance_mode({"enabled": True, "tune_running": True})
        self.assertEqual(legacy, PerformanceModeConfig(enabled=True, tune_running=True))
        self.assertEqual(parse_performance_mode(asdict(legacy)), legacy)
        mode = parse_performance_mode({"hidden_active_fps": 60, "hidden_idle_fps": 60,
                                       "hidden_idle_delay_ms": 60000, "affinity_mode": "pcore"})
        self.assertEqual((mode.hidden_active_fps, mode.hidden_idle_fps, mode.hidden_idle_delay_ms,
                          mode.affinity_mode), (60, 60, 60000, "pcore"))
        for key, value in (("hidden_active_fps", -1), ("hidden_active_fps", 61),
                           ("hidden_idle_fps", -1), ("hidden_idle_fps", 61),
                           ("hidden_idle_delay_ms", -1), ("hidden_idle_delay_ms", 60001),
                           ("hidden_active_fps", True)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                parse_performance_mode({key: value})
        with self.assertRaisesRegex(ValueError, "cannot exceed"):
            parse_performance_mode({"hidden_active_fps": 20, "hidden_idle_fps": 21})
        with self.assertRaisesRegex(ValueError, "affinity_mode"):
            parse_performance_mode({"affinity_mode": "ecore"})

    def test_host_memory_snapshot_and_core_health_validation(self):
        class Kernel:
            def GlobalMemoryStatusEx(self, pointer):
                memory = pointer._obj
                memory.ullTotalPhys = 8 * 1024**3
                memory.ullAvailPhys = 4 * 1024**3
                return 1

        class Psapi:
            def GetPerformanceInfo(self, pointer, _size):
                info = pointer._obj
                info.CommitTotal = 400_000
                info.CommitLimit = 1_000_000
                info.PageSize = 4096
                return 1

        with (patch("ldplayer2_core.ld5_runtime.os.name", "nt"),
              patch("ldplayer2_core.ld5_runtime.ctypes.windll",
                    SimpleNamespace(kernel32=Kernel(), psapi=Psapi()), create=True)):
            snapshot = host_memory_snapshot(2)
        self.assertEqual(snapshot, {"phys_total_mib": 8192, "phys_avail_mib": 4096, "phys_used_mib": 4096,
                                    "commit_total_mib": 1562, "commit_limit_mib": 3906,
                                    "core_running_vms": 2, "headroom_additional_vms": 2,
                                    "estimated_safe_max_vms": 4, "per_vm_budget_mib": 922,
                                    "host_reserve_mib": 2048})
        with patch("ldplayer2_core.ld5_runtime.os.name", "posix"):
            self.assertIsNone(host_memory_snapshot(2))

        app = make_config("data/test-host-memory.sqlite3")
        core = app.cores[0]
        heartbeat = {"host_memory": snapshot}
        connection = SimpleNamespace(capabilities={"heartbeat": heartbeat})
        registry = SimpleNamespace(config=app, connections={core.id: connection}, is_current_connection=lambda _: True)
        runtime = OpsRuntime(Mock(), Mock())
        self.assertEqual(runtime.core_health(registry)[core.id]["host_memory"], snapshot)
        for invalid in (None, {}, {**snapshot, "phys_avail_mib": True},
                        {**snapshot, "phys_avail_mib": 8193}, {**snapshot, "phys_used_mib": 1},
                        {**snapshot, "per_vm_budget_mib": 0}):
            with self.subTest(invalid=invalid):
                heartbeat["host_memory"] = invalid
                self.assertIsNone(runtime.core_health(registry)[core.id]["host_memory"])

    def test_settings_wire_and_cached_agent_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_config(str(Path(tmp) / "metrics.sqlite"))
            legacy = cores_to_raw(app.cores)
            legacy[0].pop("ops")
            legacy[0]["global_settings"]["fps"] = 75
            core = parse_cores(legacy)[0]
            self.assertEqual(core.global_settings.fps, 75)
            self.assertFalse(core.ops.graceful_shutdown_enabled)
            self.assertFalse(core.ops.performance_mode.enabled)
            self.assertEqual(core.ops.toolkit_dir, "")
            self.assertEqual(core.ops.maintenance_concurrency, 4)
            legacy[0]["ops"] = {"maintenance_concurrency": 12}
            self.assertEqual(parse_cores(legacy)[0].ops.maintenance_concurrency, 12)
            legacy[0]["ops"] = {"maintenance_concurrency": 13}
            with self.assertRaisesRegex(ValueError, "between 1 and 12"):
                parse_cores(legacy)
            legacy[0]["ops"] = {
                "toolkit_dir": "D:/Tools/ld5", "hide_window_enabled": True, "graceful_shutdown_enabled": True,
                "maintenance_concurrency": 2, "performance_mode": {"enabled": True, "tune_running": True},
                "disk_compact_schedule": {"enabled": True, "target_node_ids": [0, 3]}}
            cores = parse_cores(legacy)
            public = cores_to_public_raw(cores)[0]
            self.assertNotIn("token", public)
            self.assertEqual(public["ops"], cores_to_raw(cores)[0]["ops"])
            with patch("ldplayer2_core.remote_commands.PROJECT_ROOT", Path(tmp)):
                registry = RemoteCoreRegistry(config=replace(app, cores=cores))
            payload = registry.core_config_payload(core.id, capabilities={
                "vm_config_guard": True, "guest_memory_monitor": True,
                "headless_shared_system_vmdk": True, "script_runtime_signals": True,
            })
            self.assertNotIn("disk_compact_schedule", payload["ops"])
            self.assertIs(payload["ops"]["vm_config_guard_enabled"], cores[0].ops.vm_config_guard_enabled)
            self.assertIs(payload["ops"]["memory_pressure_patrol_enabled"], cores[0].ops.memory_pressure_patrol_enabled)
            old_payload = registry.core_config_payload(core.id, capabilities={"vm_config_guard": True})
            self.assertNotIn("headless_shared_system_vmdk_enabled", old_payload["ops"])
            self.assertIs(payload["ops"]["headless_shared_system_vmdk_enabled"], False)
            cache = Path(tmp) / "core_agent.json"
            cache.write_text(json.dumps(core_agent_config_to_raw(test_config())), encoding="utf-8")
            with patch("run_core_agent.LDPlayerCommandAPI"):
                agent = CoreAgent(test_config(), config_path=cache)
            self.assertIs(agent._capabilities()["headless_shared_system_vmdk"], True)
            agent.test_mode = True
            self.assertNotIn("headless_shared_system_vmdk", agent._capabilities())
            agent.test_mode = False
            self.assertTrue(agent._handle_config_message({"payload": {"ops": payload["ops"], "global_settings": payload["global_settings"]}}))
            reread = parse_core_agent_config(json.loads(cache.read_bytes()))
            self.assertEqual(reread.ops, agent.config.ops)
            self.assertEqual(reread.global_settings.fps, 75)
            self.assertEqual(core_agent_config_to_raw(reread)["ops"], payload["ops"])
            updated_ops = dict(payload["ops"])
            updated_ops["headless_shared_system_vmdk_enabled"] = True
            agent._send_json = AsyncMock()
            asyncio.run(agent._apply_config_message(None, {"payload": {
                "ops": updated_ops, "global_settings": payload["global_settings"],
            }}))
            self.assertEqual(agent._send_json.await_args.args[1]["payload"]["headless_shared_system_vmdk_enabled"], True)

    def test_legacy_import_preserves_receiver_v2_tcp_protocol(self):
        with tempfile.TemporaryDirectory() as directory:
            app = make_config(str(Path(directory) / "metrics.sqlite3"))
            core_id = app.cores[0].id
            target = {"cores": cores_to_raw(app.cores), "proxy": {}}
            source = {
                "shadowsocks": {"password": "fixture-password", "listen_port": 8388},
                "upstream_socks5": [{"name": "legacy", "host": "192.0.2.10", "port": 1080, "api_port": 8080}],
                "ddns": {"token": "fixture-token", "protocol_version": 2, "transport": "tcp"},
            }

            imported, _ = import_proxy_config(source, target, core_id)

            receiver = imported["proxy"]["receivers"][0]
            self.assertEqual((receiver["protocol_version"], receiver["transport"]), (2, "tcp"))


class KitProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bundle = self.root / "kit"
        self.kit = OpsKit(self.bundle, self.root, self.root / "work", run=AsyncMock(side_effect=self.run_tool))
        required = SCRIPTS | {"bin/ld5_host_tuner.exe", "runtime/LdVBoxSVC.exe.manifest",
                              "runtime/LdVBoxHeadless.exe.manifest"} | {f"runtime/{f}" for f in STOCK_FILES}
        files = {}
        for name in required:
            path = self.bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            files[name] = {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
        manifest = {"schema_version": 1, "protocol_version": 1, "disk_tx_protocol_version": 2,
                    "bundle_version": "2026.12.2", "min_python_version": "3.12", "files": files}
        (self.bundle / "bundle-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.com = True
        self.stock_mismatch = []
        self.breakaway = "not_required"
        self.python = "Python 3.13.2"

    async def run_tool(self, argv, **kwargs):
        if "--version" in argv:
            return "PowerShell 7.6.1" if argv[0] == "pwsh" else self.python
        action = argv[argv.index("-Action") + 1]
        script = Path(argv[argv.index("-File") + 1]).stem
        self.assertEqual(Path(argv[argv.index("-WorkDir") + 1]), self.kit.work)
        self.assertEqual(Path(argv[argv.index("-InstallDir") + 1]), self.kit.install)
        result = {}
        if action in ("Status", "StartRuntime"):
            self.assertTrue(kwargs["inherit_job"])
            self.assertFalse(kwargs["enforce_kill_on_close_job"])
            self.assertTrue(kwargs["detach_stdio"])
        if action == "Status":
            result = {"ServicePids": [], "Instances": [], "service_ownership": [],
                      "com_baseline_matched": self.com, "com_baseline_mismatches": [],
                      "stock_file_mismatches": self.stock_mismatch,
                      "job_breakaway_verified": {"state": self.breakaway}, "PendingGuestRestores": []}
        elif action != "StartRuntime":
            self.assertTrue(kwargs["enforce_kill_on_close_job"])
            self.assertFalse(kwargs["inherit_job"])
        Path(argv[argv.index("-ResultJsonPath") + 1]).write_text(json.dumps({
            "schema_version": 1, "tool": script, "action": action, "ok": True, "data": result}), encoding="utf-8")
        return "mixed host output"

    async def test_status_retries_the_entire_transient_probe(self):
        status = {"service_ownership": [], "ServicePids": [], "Instances": [],
                  "com_baseline_matched": True, "stock_file_mismatches": [],
                  "job_breakaway_verified": {"state": "not_required"}}
        failed = {"ok": False, "error_code": "headless_pid_identity_transient",
                  "error": "Cannot identify LD5 headless PID"}
        succeeded = {"ok": True, "data": status}
        self.kit._invoke_once = AsyncMock(side_effect=[failed, succeeded])
        with patch("ldplayer2_core.ops_kit.shutil.which", return_value="pwsh"), \
                patch("ldplayer2_core.ops_kit.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await self.kit.status(checked=True)
        self.assertEqual(result["verified_runtime_mode"], "stock")
        self.assertEqual(self.kit._invoke_once.await_count, 2)
        self.assertEqual([call.args[2] for call in self.kit._invoke_once.await_args_list], ["Status", "Status"])
        sleep.assert_awaited_once_with(self.kit.headless_identity_retry_seconds)

    async def test_probe_marks_second_transient_status_failure_and_command_exception(self):
        failed = {"ok": False, "error_code": "headless_pid_identity_transient",
                  "error": "Cannot identify LD5 headless PID"}
        for retry_result in (failed, CommandExecutionError("Status command failed")):
            with self.subTest(retry_result=type(retry_result).__name__):
                self.kit._invoke_once = AsyncMock(side_effect=[failed, retry_result])
                with patch("ldplayer2_core.ops_kit.shutil.which", return_value="pwsh"), \
                        patch("ldplayer2_core.ops_kit.asyncio.sleep", new=AsyncMock()):
                    result = await self.kit.probe()
                self.assertTrue(result["headless_identity_failed"])
                self.assertFalse(result["features"]["runtime_vulkan"]["available"])
                self.assertEqual(self.kit._invoke_once.await_count, 2)

    async def test_probe_uses_independent_status_and_isolates_capabilities(self):
        with patch("ldplayer2_core.ops_kit.shutil.which", side_effect=lambda name: name):
            for state in ("verified", "not_required", "blocked"):
                self.breakaway = state
                reply = await self.kit.probe()
                self.assertEqual(reply["job_breakaway_verified"], state)
                self.assertEqual(reply["features"]["runtime_vulkan"]["available"], state != "blocked")
                self.assertFalse(reply["features"]["headless_broker"]["available"])
                self.assertFalse(reply["features"]["host_ram_inspector"]["available"])
            self.breakaway = "verified"
            for self.com, self.stock_mismatch in ((False, []), (True, ["VBoxRT.dll"])):
                reply = await self.kit.probe()
                self.assertFalse(reply["features"]["runtime_vulkan"]["available"])
                self.assertTrue(reply["features"]["guest_trim"]["available"])
                self.assertTrue(reply["features"]["host_adblock"]["available"])
            self.com, self.stock_mismatch, self.python = True, [], "Python 3.11.9"
            reply = await self.kit.probe()
            self.assertFalse(reply["python_version_ok"])
            self.assertFalse(reply["features"]["disk_compact"]["available"])
            self.assertTrue(reply["features"]["runtime_vulkan"]["available"])
            self.assertTrue((await self.kit.invoke(ADBLOCK, "Audit"))["ok"])
            self.assertTrue((await self.kit.invoke(FLEET, "StartRuntime"))["ok"])

    async def test_probe_exposes_new_read_only_features_without_changing_legacy_ok(self):
        with patch("ldplayer2_core.ops_kit.shutil.which", side_effect=lambda name: name):
            old = await self.kit.probe()
            self.assertTrue(old["ok"])
            self.assertEqual(old["features"]["headless_broker"]["reason"],
                             "工具包未包含纯无头管家（需 2026.12.5 或以上）")
            self.assertEqual(old["features"]["host_ram_inspector"]["reason"],
                             "工具包未包含宿主内存拆解脚本（需 2026.12.5 或以上）")
            manifest_path = self.bundle / "bundle-manifest.json"
            manifest = json.loads(manifest_path.read_bytes())
            for name in ("bin/ld5_headless_broker.exe", "scripts/vbox_headless_prep.py",
                         "scripts/inspect_host_ram_vad.py"):
                path = self.bundle / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
                manifest["files"][name] = {"size": 7, "sha256": hashlib.sha256(b"fixture").hexdigest()}
            manifest["bundle_version"] = "2026.12.5"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            current = await self.kit.probe()
        self.assertTrue(current["ok"])
        self.assertTrue(current["features"]["headless_broker"]["available"])
        self.assertTrue(current["features"]["host_ram_inspector"]["available"])

    async def test_probe_refuses_missing_tampered_or_unconfigured_bundle(self):
        script = self.bundle / "scripts" / f"{FLEET}.ps1"
        script.write_bytes(b"changed")
        tampered = await self.kit.probe()
        self.assertIn("SHA-256", tampered["checks"][0]["reason"])
        for name in ("headless_broker", "host_ram_inspector"):
            self.assertFalse(tampered["features"][name]["available"])
            self.assertIn("SHA-256", tampered["features"][name]["reason"])
        script.unlink()
        self.assertFalse((await self.kit.probe())["features"]["host_adblock"]["available"])
        self.kit.run.assert_not_awaited()
        reply = await OpsKit("", self.root, self.root / "work").probe()
        self.assertFalse(reply["toolkit_configured"])
        self.assertFalse(reply["features"]["runtime_vulkan"]["available"])

    async def test_probe_reports_missing_pwsh_before_executing_scripts(self):
        with patch("ldplayer2_core.ops_kit.shutil.which", return_value=None):
            reply = await self.kit.probe()
        self.assertFalse(reply["features"]["guest_trim"]["available"])
        self.assertIn("PowerShell", reply["features"]["host_adblock"]["reason"])
        self.kit.run.assert_not_awaited()
