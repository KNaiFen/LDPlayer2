from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

import backend.api as api
import ldplayer2_core.task_center as tc_module
from backend.ops_api import OpsRuntime, _validated_cpu_percent, make_ops_router
from ldplayer2_core.config import CoreOpsConfig, PerformanceModeConfig
from ldplayer2_core.diagnostics import DiagnosticStore, Redactor
from ldplayer2_core.ld5_runtime import HostCpuSampler, LD5Runtime, save_state
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.node import EmulatorNode
from ldplayer2_core.ops_kit import OpsKit
from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.supervision import SubsystemSupervisor
from ldplayer2_core.task_center import (
    CORE_AUTO_REBOOT_FUSE_BACKOFF_SECONDS,
    NodeAlreadyRunningError,
    TaskCenter,
)
from ldplayer2_core.utils import CommandExecutionError
from tests.helpers import FakeCommands, make_config


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self, tz=None) -> datetime:
        return self.current if tz is None else self.current.astimezone(tz)


class FuseBackoffAndAlreadyRunningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = _Clock(datetime(2026, 12, 26, 10, 0, 0))
        self.config = make_config(str(Path(self.temp.name) / "metrics.sqlite3"))

    def _make_center(self, node_count: int = 4, max_running: int = 1) -> tuple[TaskCenter, FakeCommands]:
        base = self.config.nodes[0]
        nodes = tuple(replace(base, node_id=i, id=i, name=f"node-{i}") for i in range(1, node_count + 1))
        cfg = replace(
            self.config,
            nodes=nodes,
            runtime=replace(
                self.config.runtime,
                max_running_nodes=max_running,
                random_sleep_base_seconds=0,
                random_sleep_extra_seconds=0,
            ),
        )
        commands = FakeCommands(cfg)
        center = TaskCenter(commands=commands, config=cfg)
        center.lifecycle_state = "running"

        async def cleanup() -> None:
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()

        self.addAsyncCleanup(cleanup)
        return center, commands

    async def test_progressive_fuse_backoff_yields_during_wait_and_jumps_ahead_when_due(self) -> None:
        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.clock.now(tz)

        with patch.object(tc_module, "datetime", FakeDatetime), \
             patch("ldplayer2_core.node.datetime", FakeDatetime), \
             patch("ldplayer2_core.actor.datetime", FakeDatetime), \
             patch("ldplayer2_core.node._node_sleep", new=AsyncMock()):
            center, commands = self._make_center(node_count=4, max_running=1)
            for actor in center.actors.values():
                await actor.start()

            windows = center.get_active_windows()
            center._set_active_windows(windows)
            await center.launch(windows)
            self.assertTrue(center.nodes["default:1"].status)
            self.assertFalse(center.nodes["default:2"].status)

            # Trigger 2 auto-reboots (script_login_network_error must NOT extend death_time) + 3rd fuse
            n1 = center.nodes["default:1"]
            original_death = n1.death_time
            self.assertTrue(await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "timeout 1", cooldown_seconds=0,
            ))
            self.assertEqual(n1.death_time, original_death)
            self.assertTrue(await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "timeout 2", cooldown_seconds=0,
            ))
            self.assertEqual(n1.death_time, original_death)
            self.assertFalse(await center.handle_core_node_reboot_request(
                "default", 1, "script_login_network_error", "timeout 3", cooldown_seconds=0,
            ))
            self.assertFalse(n1.status)
            self.assertEqual(n1.core_auto_reboot_fuse_count, 1)
            self.assertEqual(n1.core_auto_reboot_backoff_until, self.clock.current + timedelta(seconds=300))

            # During backoff (even with a free slot!), node 1 yields to node 2 and appears blocked in preview
            preview = center.preview_scheduler(self.clock.current)
            blocked_map = {item["node_key"]: item for item in preview["blocked_nodes"]}
            self.assertIn("default:1", blocked_map)
            self.assertEqual(blocked_map["default:1"]["reason"], "auto_reboot_backoff")
            await center.launch(windows)
            self.assertFalse(n1.status)
            self.assertTrue(center.nodes["default:2"].status)

            # At +4m59s, still in backoff: quitting node 2 launches node 3 (not node 1)
            self.clock.current += timedelta(seconds=299)
            await center._quit_node(center.nodes["default:2"])
            await center.launch(windows)
            self.assertFalse(n1.status)
            self.assertTrue(center.nodes["default:3"].status)

            # At +5m01s, backoff expired: quitting node 3 lets node 1 JUMP AHEAD of fresh node 4!
            self.clock.current += timedelta(seconds=2)
            await center._quit_node(center.nodes["default:3"])
            queue = center.rebuild_launch_queue(windows)
            self.assertEqual(queue[0], "default:1")
            await center.launch(windows)
            self.assertTrue(n1.status)
            self.assertFalse(center.nodes["default:4"].status)
            self.assertIsNone(n1.core_auto_reboot_backoff_until)
            self.assertEqual(n1.core_auto_reboot_fuse_count, 1)

            # 2nd fuse in same cycle escalates to 10m (600s); 3rd -> 15m (900s); 4th capped at 15m (900s)
            for expected_count, expected_secs in ((2, 600), (3, 900), (4, 900)):
                for attempt in range(2):
                    self.assertTrue(await center.handle_core_node_reboot_request(
                        "default", 1, "script_login_network_error", f"r-{attempt}", cooldown_seconds=0,
                    ))
                self.assertFalse(await center.handle_core_node_reboot_request(
                    "default", 1, "script_login_network_error", "fuse", cooldown_seconds=0,
                ))
                self.assertFalse(n1.status)
                self.assertEqual(n1.core_auto_reboot_fuse_count, expected_count)
                self.assertEqual(n1.core_auto_reboot_backoff_until, self.clock.current + timedelta(seconds=expected_secs))
                # Verify snapshot round-trip keeps fuse state
                saved = center._serializable_node_state(n1)
                parsed = center._parse_node_state(saved)
                self.assertEqual(parsed["core_auto_reboot_fuse_count"], expected_count)
                self.assertEqual(parsed["core_auto_reboot_backoff_until"], n1.core_auto_reboot_backoff_until)
                # Advance past backoff and re-launch node 1 for next escalation check
                self.clock.current += timedelta(seconds=expected_secs + 1)
                if expected_count < 4:
                    await center.launch(windows)
                    self.assertTrue(n1.status)

            # Manual launch clears fuse backoff state completely
            await center.launch_node(1)
            self.assertTrue(n1.status)
            self.assertEqual(n1.core_auto_reboot_fuse_count, 0)
            self.assertIsNone(n1.core_auto_reboot_backoff_until)

    async def test_already_running_launch_is_rejected_at_task_center_and_headless_runtime(self) -> None:
        with patch("ldplayer2_core.node._node_sleep", new=AsyncMock()):
            center, commands = self._make_center(node_count=2, max_running=2)
            for actor in center.actors.values():
                await actor.start()

            await center.launch_node(1)
            self.assertTrue(center.nodes["default:1"].status)
            calls_before = len(commands.calls)
            with self.assertRaises(NodeAlreadyRunningError):
                await center.launch_node(1)
            # No extra launch command sent to Core
            self.assertEqual(len([c for c in commands.calls[calls_before:] if c[0] == "launch"]), 0)

            # Even if TaskCenter thinks node 2 is stopped, live running sample blocks duplicate launch
            commands.running.add(("default", 2))
            with self.assertRaises(NodeAlreadyRunningError):
                await center.launch_node(2)

            # Headless LD5Runtime layer also rejects duplicate launch BEFORE unregistervm
            work = Path(self.temp.name) / "kit_work"
            install = Path(self.temp.name) / "ld_install"
            (install / "vms" / "config").mkdir(parents=True)
            work.mkdir(parents=True)
            save_state(work, {
                "index": 1,
                "vm_uuid": "uuid-1",
                "vm_name": "leidian1",
                "headless_pid": 4321,
                "headless_start_ticks": 99999,
                "install_dir": str(install),
            })
            ops = CoreOpsConfig(
                launch_mode="headless",
                performance_mode=PerformanceModeConfig(enabled=True),
            )
            kit = OpsKit(Path(self.temp.name), install, work)
            run_mock = AsyncMock(return_value="")
            runtime = LD5Runtime(
                paths=lambda: self.config.paths,
                ops=lambda: ops,
                kit=lambda: kit,
                run=run_mock,
            )
            with patch.object(runtime, "processes", AsyncMock(return_value=[{"pid": 4321}])), \
                 patch.object(runtime, "_matching_headless_process", return_value={"pid": 4321}):
                with self.assertRaises(CommandExecutionError) as ctx:
                    await runtime.launch(1)
            self.assertIn("已在运行中", str(ctx.exception))
            run_mock.assert_not_called()

            # Backend _run_node_action maps NodeAlreadyRunningError to HTTP 409 with code=node_already_running
            with self.assertRaises(HTTPException) as http_ctx:
                await api._run_node_action(
                    "default", 1, "launch", lambda: center.launch_node(1), invalidate_cache=True,
                )
            self.assertEqual(http_ctx.exception.status_code, 409)
            self.assertIsInstance(http_ctx.exception.detail, dict)
            self.assertEqual(http_ctx.exception.detail.get("code"), "node_already_running")


class CurrentRunPreviewMetadataTests(unittest.TestCase):
    def test_preview_health_distinguishes_idle_old_preview_vs_running_current_run_preview(self) -> None:
        now = datetime.now()
        old_mtime = (now - timedelta(hours=2)).isoformat()
        fresh_mtime = (now + timedelta(seconds=5)).isoformat()
        node = EmulatorNode(core_id="Core_1", index=14)
        node.status = False
        node.start_times = None

        fake_registry = SimpleNamespace(
            get_preview_status=lambda core_id, node_id: {},
            latest_preview_metadata=lambda core_id, node_id: {"exists": True, "mtime": old_mtime, "size": 12000},
        )
        fake_tc = SimpleNamespace(node_configs={"Core_1:14": SimpleNamespace(name="n14")})
        with patch.object(api, "core_registry", fake_registry), \
             patch.object(api, "task_center", fake_tc), \
             patch.object(api, "_connected_non_test_core_ids", return_value={"Core_1"}), \
             patch.object(api, "_live_session_is_active", return_value=False), \
             patch.object(api, "_preview_startup_remaining_seconds", return_value=0), \
             patch.object(api, "_recent_preview_wakeup", return_value=None):
            # 1) Idle node: old preview is allowed
            idle_health = api._preview_health_for_node(node)
            self.assertTrue(idle_health["is_current_run_preview"])
            self.assertIsNone(idle_health["current_run_started_at"])
            self.assertEqual(idle_health["state"], "not_running")

            # 2) Running node with ONLY pre-launch old preview on disk: hidden!
            node.status = True
            node.start_times = now.timestamp()
            running_old = api._preview_health_for_node(node)
            self.assertFalse(running_old["is_current_run_preview"])
            self.assertIsNotNone(running_old["current_run_started_at"])
            self.assertIsNone(running_old["age_seconds"])
            self.assertNotIn(running_old["state"], {"fresh", "stale"})

            # 3) Running node after new preview captured after start_times: visible & fresh!
            fresh_health = api._preview_health_for_node(
                node, latest_metadata={"exists": True, "mtime": fresh_mtime, "size": 15000},
            )
            self.assertTrue(fresh_health["is_current_run_preview"])
            self.assertEqual(fresh_health["state"], "fresh")

            # 4) After reboot (last_reboot_time > fresh_mtime): hidden again until post-reboot preview!
            node.last_reboot_time = now + timedelta(seconds=30)
            post_reboot = api._preview_health_for_node(
                node, latest_metadata={"exists": True, "mtime": fresh_mtime, "size": 15000},
            )
            self.assertFalse(post_reboot["is_current_run_preview"])
            self.assertIsNone(post_reboot["age_seconds"])

            # 5) Pre-launch error / skip status does not pollute the new run
            stale_status_registry = SimpleNamespace(
                get_preview_status=lambda core_id, node_id: {
                    "last_error_at": old_mtime,
                    "last_error": "previous run timeout",
                    "last_skipped_at": old_mtime,
                    "last_skip_reason": "not_running_on_core",
                },
                latest_preview_metadata=lambda core_id, node_id: {"exists": True, "mtime": old_mtime, "size": 12000},
            )
            with patch.object(api, "core_registry", stale_status_registry):
                clean_new_run = api._preview_health_for_node(node)
            self.assertFalse(clean_new_run["is_current_run_preview"])
            self.assertEqual(clean_new_run["state"], "missing")


class HostCpuAndResourceHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = DailyMetricsStore(Path(self.temp.name) / "metrics.sqlite3")
        self.config = make_config(str(Path(self.temp.name) / "metrics.sqlite3"))

    def test_host_cpu_sampler_differential_math_and_guards(self) -> None:
        sampler = HostCpuSampler()
        readings = iter([
            (1000, 2000, 1000),  # baseline -> None
            (1500, 2800, 1200),  # d_idle=500, d_kernel=800, d_user=200 => total=1000, busy=500 => 50.0%
            (1500, 2800, 1200),  # zero delta -> None
            (1400, 2700, 1200),  # negative delta -> None
            (1400, 2900, 1500),  # d_idle=0, d_kernel=200, d_user=300 => 100.0%
        ])
        with patch.object(HostCpuSampler, "_read_times", staticmethod(lambda: next(readings))):
            self.assertIsNone(sampler.sample())
            self.assertEqual(sampler.sample(), 50.0)
            self.assertIsNone(sampler.sample())
            self.assertIsNone(sampler.sample())
            self.assertEqual(sampler.sample(), 100.0)

        self.assertEqual(_validated_cpu_percent(42.34), 42.3)
        self.assertEqual(_validated_cpu_percent(0), 0.0)
        self.assertIsNone(_validated_cpu_percent(True))
        self.assertIsNone(_validated_cpu_percent(-0.1))
        self.assertIsNone(_validated_cpu_percent(100.1))
        self.assertIsNone(_validated_cpu_percent(float("nan")))

    def test_resource_samples_store_downsample_and_prune(self) -> None:
        base_now = datetime.now(timezone.utc).replace(microsecond=0)
        # Insert one 15-day-old sample (should be pruned) and 60 recent samples over 30 minutes
        old_at = base_now - timedelta(days=15)
        self.store.record_host_resource_sample(
            "default",
            host_memory={"phys_total_mib": 61440, "phys_used_mib": 30720, "phys_avail_mib": 30720,
                         "commit_total_mib": 32000, "commit_limit_mib": 70000, "core_running_vms": 10},
            cpu_percent=20.0,
            recorded_at=old_at,
        )
        # Force next call to prune
        self.store._last_host_resource_prune_at = float("-inf")
        start_recent = base_now - timedelta(minutes=30)
        for i in range(60):
            ts = start_recent + timedelta(seconds=i * 30)
            used = 30720 + i * 100
            self.store.record_host_resource_sample(
                "default",
                host_memory={"phys_total_mib": 61440, "phys_used_mib": used, "phys_avail_mib": 61440 - used,
                             "commit_total_mib": used + 2000, "commit_limit_mib": 70000,
                             "core_running_vms": 20 + (i % 5)},
                cpu_percent=30.0 + (i % 40),
                recorded_at=ts,
            )

        # Old 15-day sample was pruned
        old_query = self.store.query_host_resource_history(
            "default",
            start_ts=int((old_at - timedelta(hours=1)).timestamp()),
            end_ts=int((old_at + timedelta(hours=1)).timestamp()),
            max_points=100,
        )
        self.assertEqual(old_query["raw_count"], 0)

        # Recent query with max_points=30 downsamples 60 raw points into <=30 buckets
        recent = self.store.query_host_resource_history(
            "default",
            start_ts=int(start_recent.timestamp()),
            end_ts=int(base_now.timestamp()),
            max_points=30,
        )
        self.assertEqual(recent["raw_count"], 60)
        self.assertLessEqual(len(recent["points"]), 30)
        self.assertGreater(len(recent["points"]), 10)
        self.assertEqual(recent["summary"]["peak_running_vms"], 24)
        self.assertEqual(recent["summary"]["phys_total_mib"], 61440)
        self.assertIsNotNone(recent["summary"]["latest"])
        for pt in recent["points"]:
            self.assertGreaterEqual(pt["cpu_max_percent"], pt["cpu_percent"])
            self.assertGreaterEqual(pt["mem_max_percent"], pt["mem_percent"])

    def test_resource_history_http_endpoint_auth_presets_custom_and_validation(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.store.record_host_resource_sample(
            "default",
            host_memory={"phys_total_mib": 61440, "phys_used_mib": 40960, "phys_avail_mib": 20480,
                         "commit_total_mib": 45000, "commit_limit_mib": 70000, "core_running_vms": 36},
            cpu_percent=64.5,
            recorded_at=now - timedelta(minutes=5),
        )
        registry = RemoteCoreRegistry(self.config)
        conn = CoreConnection("default", object(), capabilities={
            "heartbeat": {
                "host_cpu_percent": 58.2,
                "host_memory": {
                    "phys_total_mib": 61440, "phys_avail_mib": 20480, "phys_used_mib": 40960,
                    "commit_total_mib": 45000, "commit_limit_mib": 70000, "core_running_vms": 36,
                    "headroom_additional_vms": 20, "estimated_safe_max_vms": 56,
                    "per_vm_budget_mib": 922, "host_reserve_mib": 2048,
                },
            }
        })
        registry.connections["default"] = conn
        redactor = Redactor()
        diag = DiagnosticStore(Path(self.temp.name) / "diag.sqlite3", redactor)
        ops_rt = OpsRuntime(diag, SubsystemSupervisor(redactor))

        def require_auth(authorization: str | None = Header(default=None)) -> None:
            if authorization != "Bearer secret":
                raise HTTPException(status_code=401, detail="unauthorized")

        app = FastAPI()
        app.include_router(make_ops_router(
            lambda: ops_rt, lambda: registry, require_auth, metrics=lambda: self.store,
        ))
        client = TestClient(app)
        headers = {"Authorization": "Bearer secret"}

        # 401 without auth
        self.assertEqual(client.get("/ops/cores/default/resource-history").status_code, 401)
        # 404 unknown core
        self.assertEqual(client.get("/ops/cores/missing_core/resource-history", headers=headers).status_code, 404)
        # 400 validation errors
        self.assertEqual(client.get("/ops/cores/default/resource-history?start=2026-12-26T00:00:00Z", headers=headers).status_code, 400)
        self.assertEqual(client.get("/ops/cores/default/resource-history?start=bad&end=2026-12-26T01:00:00Z", headers=headers).status_code, 400)
        self.assertEqual(
            client.get(
                f"/ops/cores/default/resource-history?start={(now - timedelta(days=15)).isoformat()}&end={now.isoformat()}",
                headers=headers,
            ).status_code,
            400,
        )

        # Default preset = 6h
        res = client.get("/ops/cores/default/resource-history", headers=headers)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["core_id"], "default")
        self.assertEqual(body["preset"], "6h")
        self.assertEqual(body["raw_count"], 1)
        self.assertEqual(body["points"][0]["cpu_percent"], 64.5)
        self.assertEqual(body["summary"]["peak_running_vms"], 36)

        # All presets accepted
        for preset in ("1h", "6h", "12h", "today", "yesterday", "3d", "7d"):
            r = client.get(f"/ops/cores/default/resource-history?preset={preset}", headers=headers)
            self.assertEqual(r.status_code, 200, preset)
            self.assertEqual(r.json()["preset"], preset)

        # Custom start/end
        custom = client.get(
            "/ops/cores/default/resource-history",
            params={"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat(), "max_points": 60},
            headers=headers,
        )
        self.assertEqual(custom.status_code, 200)
        self.assertIsNone(custom.json()["preset"])
        self.assertEqual(custom.json()["raw_count"], 1)

        # core_health exposes validated host_cpu_percent
        health_cores = ops_rt.core_health(registry)
        self.assertEqual(health_cores["default"]["host_cpu_percent"], 58.2)


if __name__ == "__main__":
    unittest.main()
