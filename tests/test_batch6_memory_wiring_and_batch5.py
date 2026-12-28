from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

import backend.api as api
import run_core_agent as core_agent_module
from backend.ops_api import make_ops_router
from ldplayer2_core.guest_memory import GuestMemorySample, VBoxMemoryLogSummary
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreRegistry
from ldplayer2_core.safe_command_api import LDPlayerCommandAPI
from ldplayer2_core.task_center import TaskCenter
from run_core_agent import CoreAgent
from tests.helpers import FakeCommands, make_config, preview_jpeg
from tests.test_core_agent_test_mode import test_config as make_core_agent_config


class MemoryWiringCoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = make_config(str(Path(self.temp.name) / "metrics.sqlite3"))

    async def test_config_capability_gate_and_memory_event_dispatch_are_nonblocking(self) -> None:
        core = self.config.cores[0]
        core = replace(core, ops=replace(
            core.ops,
            memory_pressure_patrol_enabled=True,
            boot_flow=replace(core.ops.boot_flow, guest_memory_trim_enabled=True),
        ))
        config = replace(self.config, cores=(core,))
        registry = RemoteCoreRegistry(config)
        legacy = registry.core_config_payload("default", capabilities={})["ops"]
        capable = registry.core_config_payload("default", capabilities={"guest_memory_monitor": True})["ops"]
        self.assertNotIn("memory_pressure_patrol_enabled", legacy)
        self.assertNotIn("guest_memory_trim_enabled", legacy["boot_flow"])
        self.assertIs(capable["memory_pressure_patrol_enabled"], True)
        self.assertIs(capable["boot_flow"]["guest_memory_trim_enabled"], True)
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        self.assertNotIn("guest_memory_monitor", agent._capabilities())
        agent.test_mode = False
        self.assertIs(agent._capabilities()["guest_memory_monitor"], True)

        started = asyncio.Event()
        release = asyncio.Event()

        async def listener(core_id: str, payload: dict) -> None:
            started.set()
            await release.wait()

        registry.node_memory_run_listener = listener
        connection = CoreConnection("default", object(), capabilities={"guest_memory_monitor": True})
        registry.connections["default"] = connection
        await asyncio.wait_for(registry.handle_message(connection, {
            "type": "core.node.memory_run", "payload": {"node_id": 2, "log_mtime_ns": 8},
        }), 0.1)
        await asyncio.wait_for(started.wait(), 0.1)
        self.assertEqual(len(registry._node_memory_run_tasks), 1)
        release.set()
        await asyncio.gather(*tuple(registry._node_memory_run_tasks))

    async def test_probe_is_independent_of_query_worker_and_limits_concurrency_to_eight(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        started = asyncio.Event()
        release = asyncio.Event()

        async def handle(command: str, payload: dict) -> dict:
            if command == "memory_probe":
                started.set()
                await release.wait()
                return {"core_id": "default"}
            return {"running": [1]}

        agent._handle_command = handle

        class Socket:
            def __init__(self) -> None:
                self.messages: list[dict] = []
                self.sent = asyncio.Event()

            async def send(self, data: str) -> None:
                self.messages.append(json.loads(data))
                self.sent.set()

        socket = Socket()
        memory_message = {"request_id": "probe-1", "idempotency_key": "probe-1", "command": "memory_probe",
                          "payload": {"duration_seconds": 10}, "deadline_unix_ms": 2**62}
        await agent._start_memory_probe_command(socket, memory_message)
        await asyncio.wait_for(started.wait(), 0.1)
        queue: asyncio.Queue = asyncio.Queue()
        await agent._enqueue_command(queue, {
            "request_id": "list-1", "idempotency_key": "list-1", "command": "get_running_list",
            "payload": {}, "deadline_unix_ms": 2**62,
        })
        worker = asyncio.create_task(agent._command_worker(socket, queue))
        await asyncio.wait_for(socket.sent.wait(), 0.2)
        self.assertEqual(socket.messages[-1]["payload"], {"running": [1]})
        self.assertTrue(agent._memory_probe_active)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        release.set()
        await asyncio.gather(*tuple(agent._memory_probe_tasks))

        active = 0
        maximum = 0
        calls = 0
        node_calls: dict[int, int] = {}
        samples = GuestMemorySample(500.0, 100.0, {"pgmajfault": 4}, ())

        async def snapshot(node_id: int, semaphore: asyncio.Semaphore) -> dict:
            nonlocal active, maximum, calls
            async with semaphore:
                active += 1
                maximum = max(maximum, active)
                calls += 1
                node_calls[node_id] = node_calls.get(node_id, 0) + 1
                await asyncio.sleep(0)
                value = calls
                active -= 1
            if node_id == 9 and node_calls[node_id] == 1:
                raise RuntimeError("node sample unavailable")
            return {"sample": samples, "pid": node_id + 100, "host_ws_mib": 700.0,
                    "host_cpu_seconds": float(value), "ram_size_mb": 4096}

        agent.commands.get_running_list = AsyncMock(return_value=list(range(10)))
        agent._read_memory_probe_snapshot = snapshot
        async_module = SimpleNamespace(Semaphore=asyncio.Semaphore, gather=asyncio.gather, sleep=AsyncMock())
        with patch.object(core_agent_module, "asyncio", async_module):
            response = await agent._memory_probe({"duration_seconds": 10})
        self.assertEqual(async_module.sleep.await_args.args, (10,))
        self.assertLessEqual(maximum, 8)
        self.assertEqual((response["node_count"], len(response["items"])), (10, 10))
        failed_item = next(item for item in response["items"] if item["node_id"] == 9)
        self.assertEqual((failed_item["rating"], failed_item["error"]), ("unknown", "node sample unavailable"))
        self.assertEqual(set(response["items"][0]), {
            "node_id", "ram_size_mb", "mem_avail_mb", "low_free_mb", "host_cpu_pct", "host_ws_mb",
            "d_maj_fault", "d_alloc_stall", "d_direct_scan", "d_kswapd_scan", "d_refault", "lmk_kills",
            "dmesg_wrapped", "rating", "error",
        })

    async def test_memory_probe_discards_samples_when_vm_pid_changes_or_disappears(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        sample = GuestMemorySample(500.0, 100.0, {"pgmajfault": 4}, ())
        with patch("run_core_agent.asyncio.sleep", new=AsyncMock()):
            for start_pid, end_pid in ((10, 11), (10, None), (None, 11)):
                with self.subTest(start_pid=start_pid, end_pid=end_pid):
                    agent._read_memory_probe_snapshot = AsyncMock(side_effect=[
                        {"sample": sample, "pid": start_pid, "host_ws_mib": 700.0,
                         "host_cpu_seconds": 1.0, "ram_size_mb": 4096},
                        {"sample": sample, "pid": end_pid, "host_ws_mib": 710.0,
                         "host_cpu_seconds": 2.0, "ram_size_mb": 4096},
                    ])
                    response = await agent._memory_probe({"node_ids": [2], "duration_seconds": 3})
                    item = response["items"][0]
                    self.assertEqual(item["rating"], "unknown")
                    self.assertEqual(item["error"], "探测期间虚拟机重启，样本已失效")

    async def test_memory_run_queue_retries_on_reconnect_and_is_bounded(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        first_socket, second_socket = object(), object()
        sent: list[tuple[object, dict]] = []

        async def send(websocket, message):
            if websocket is first_socket:
                raise ConnectionError("disconnected")
            sent.append((websocket, message))

        agent._send_json = send
        agent._active_websocket = first_socket
        summary = VBoxMemoryLogSummary(4096, 3200.0, 120.0, 55, "complete")
        agent._on_vm_memory_log(1, summary)
        await asyncio.gather(*tuple(agent._memory_run_send_tasks))
        self.assertNotIn(1, agent._memory_run_log_mtimes)
        self.assertIn((1, 55), agent._pending_memory_run_logs)

        agent._active_websocket = second_socket
        agent._schedule_memory_run_flush(second_socket)
        await asyncio.gather(*tuple(agent._memory_run_send_tasks))
        self.assertEqual(agent._memory_run_log_mtimes[1], 55)
        self.assertEqual(agent._pending_memory_run_logs, {})
        self.assertEqual(sent[0][1]["type"], "core.node.memory_run")

        agent._active_websocket = None
        for mtime in range(100, 165):
            agent._on_vm_memory_log(2, VBoxMemoryLogSummary(4096, 3200.0, 120.0, mtime, "complete"))
        self.assertEqual(len(agent._pending_memory_run_logs), 64)
        self.assertNotIn((2, 100), agent._pending_memory_run_logs)
        self.assertIn((2, 164), agent._pending_memory_run_logs)

    async def test_partial_memory_run_retries_until_complete_and_sends_once(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        agent.MEMORY_RUN_RETRY_WAIT_SECONDS = 0.05
        agent.MEMORY_RUN_RETRY_POLL_INTERVAL_SECONDS = 0.001
        agent.runtime.kit = Mock(return_value=SimpleNamespace(work=Path(self.temp.name), install=Path(self.temp.name)))

        class Socket:
            def __init__(self) -> None:
                self.messages: list[dict] = []

            async def send(self, data: str) -> None:
                self.messages.append(json.loads(data))

        socket = Socket()
        agent._active_websocket = socket
        partial = VBoxMemoryLogSummary(4096, None, 120.0, 55, "partial")
        complete = VBoxMemoryLogSummary(4096, 3200.0, 120.0, 55, "complete")
        with patch("run_core_agent.find_best_vbox_log_summary", return_value=complete) as find_best:
            agent._on_vm_memory_log(1, partial)
            self.assertEqual(socket.messages, [])
            await asyncio.gather(*tuple(agent._memory_run_retry_tasks.values()))
            await asyncio.gather(*tuple(agent._memory_run_send_tasks))
        find_best.assert_called_once_with(
            1, headless_root=Path(self.temp.name) / "headless", install_dir=Path(self.temp.name),
            include_rotated=False, exclude_mtime_ns=None,
        )
        self.assertEqual(len(socket.messages), 1)
        payload = socket.messages[0]["payload"]
        self.assertEqual(payload["parse_quality"], "complete")
        self.assertEqual(payload["guest_phys_peak_mib"], 3200.0)
        self.assertEqual(agent._memory_run_log_mtimes, {1: 55})

        # Subsequent quit after a recent reboot must skip the already-reported rotated VBox.log.1
        # and keep polling until the new VBox.log finishes flushing.
        second_partial = VBoxMemoryLogSummary(4096, None, 30.0, 80, "partial")
        second_complete = VBoxMemoryLogSummary(4096, 3100.0, 33.3, 88, "complete")
        logs_dir = Path(self.temp.name) / "vms" / "leidian1" / "Logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        rotated = logs_dir / "VBox.log.1"
        current = logs_dir / "VBox.log"
        rotated.write_text(
            "00:00:00.084852 RamSize <integer> = 0x0000000100000000\n"
            "00:01:34.000000 /PGM/Page/cPrivatePages 108018 count\n"
            "00:01:34.432328 Changing the VM state from 'DESTROYING' to 'TERMINATED'\n",
            encoding="utf-8",
        )
        os.utime(rotated, ns=(55, 55))
        current.write_text("00:00:00.084852 RamSize <integer> = 0x0000000100000000\n", encoding="utf-8")
        os.utime(current, ns=(80, 80))
        poll_count = 0

        def fake_find(node_id, **kwargs):
            nonlocal poll_count
            poll_count += 1
            self.assertIs(kwargs["include_rotated"], False)
            self.assertEqual(kwargs["exclude_mtime_ns"], 55)
            return second_partial if poll_count == 1 else second_complete

        with patch("run_core_agent.find_best_vbox_log_summary", side_effect=fake_find):
            agent._on_vm_memory_log(1, second_partial)
            await asyncio.gather(*tuple(agent._memory_run_retry_tasks.values()))
            await asyncio.gather(*tuple(agent._memory_run_send_tasks))
        self.assertEqual(len(socket.messages), 2)
        self.assertEqual(socket.messages[1]["payload"]["log_mtime_ns"], 88)
        self.assertEqual(socket.messages[1]["payload"]["parse_quality"], "complete")
        self.assertEqual(agent._memory_run_log_mtimes, {1: 88})

        agent._on_vm_memory_log(2, partial)
        retry_task = agent._memory_run_retry_tasks[2]
        agent.close()
        self.assertEqual(agent._memory_run_retry_tasks, {})
        await asyncio.gather(retry_task, return_exceptions=True)

    async def test_managed_boot_flow_failed_log_includes_warnings(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json")
        agent.config = replace(agent.config, ops=replace(
            agent.config.ops,
            boot_flow=replace(agent.config.ops.boot_flow, mode="managed"),
        ))
        agent.logger = Mock()
        agent.runtime.is_headless_instance = AsyncMock(return_value=False)
        agent.boot_flow_runner.run_for_node = AsyncMock(return_value={
            "ok": False, "game_package": "com.example.game", "error": "launch failed",
            "steps": ["wait_boot"], "retryable": False, "warnings": ["activity unavailable"],
        })
        agent.cpu_affinity.current_vbox_pid = AsyncMock(return_value=None)
        agent._schedule_boot_flow(3)
        await asyncio.gather(*tuple(agent._boot_flow_tasks.values()))
        warning_args = agent.logger.warning.call_args.args
        self.assertIn("warnings=%s", warning_args[0])
        self.assertEqual(warning_args[-1], ["activity unavailable"])

    async def test_agent_quit_quitall_and_reboot_collect_vm_logs(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json")
        agent.commands.quit = AsyncMock(return_value="quit")
        agent.commands.quitall = AsyncMock(return_value="quitall")
        agent.commands.reboot = AsyncMock(return_value="reboot")
        agent.runtime.list2 = AsyncMock(return_value={
            1: SimpleNamespace(android_started=False, starting=False, dnplayer_pid=None, vbox_pid=101),
            2: SimpleNamespace(android_started=True, starting=False, dnplayer_pid=202, vbox_pid=203),
        })
        agent.runtime._collect_vm_memory_log = AsyncMock()
        agent.ops.gate.notify_regular_stopped = Mock()
        try:
            await agent._handle_vm_command("quit", {}, 1)
            await agent._handle_vm_command("quitall", {}, 0)
            await agent._handle_vm_command("reboot", {}, 2)
        finally:
            agent.close()
        self.assertEqual(
            [call.args[0] for call in agent.runtime._collect_vm_memory_log.call_args_list], [1, 1, 2, 2],
        )

    async def test_safe_command_api_records_standard_quit_quitall_and_reboot(self) -> None:
        rows = {
            1: SimpleNamespace(android_started=False, starting=False, dnplayer_pid=None, vbox_pid=101),
            2: SimpleNamespace(android_started=True, starting=False, dnplayer_pid=202, vbox_pid=203),
        }
        runtime = SimpleNamespace(
            ops=lambda: SimpleNamespace(
                launch_mode="standard", hide_window_enabled=False, graceful_shutdown_enabled=False,
                performance_mode=SimpleNamespace(enabled=False), vm_config_guard_enabled=False,
            ),
            hidden=lambda: False,
            is_headless_instance=AsyncMock(return_value=False),
            list2=AsyncMock(return_value=rows),
            orphaned_broker_indices=AsyncMock(return_value=[]),
            _collect_vm_memory_log=AsyncMock(),
        )
        commands = object.__new__(LDPlayerCommandAPI)
        commands.runtime = runtime
        base = LDPlayerCommandAPI.__mro__[1]
        with patch.object(base, "quit", new_callable=AsyncMock, return_value="quit"), \
                patch.object(base, "quitall", new_callable=AsyncMock, return_value="quitall"), \
                patch.object(base, "reboot", new_callable=AsyncMock, return_value="reboot"), \
                patch("ldplayer2_core.safe_command_api.os.name", "posix"):
            await commands.quit(1)
            await commands.quitall()
            await commands.reboot(3)
        self.assertEqual(
            [call.args[0] for call in runtime._collect_vm_memory_log.call_args_list], [1, 1, 2, 3],
        )

    async def test_memory_probe_cancel_cancels_inflight_samples_and_releases_slot(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        agent.commands.get_running_list = AsyncMock(return_value=list(range(12)))
        started = asyncio.Event()
        cancelled: list[int] = []
        started_count = 0

        async def blocked_snapshot(node_id: int, semaphore: asyncio.Semaphore) -> dict:
            nonlocal started_count
            async with semaphore:
                started_count += 1
                if started_count == 8:
                    started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.append(node_id)
                    raise

        agent._read_memory_probe_snapshot = blocked_snapshot

        class Socket:
            def __init__(self) -> None:
                self.messages: list[dict] = []

            async def send(self, data: str) -> None:
                self.messages.append(json.loads(data))

        socket = Socket()
        first = {"request_id": "probe-cancel", "idempotency_key": "probe-cancel", "command": "memory_probe",
                 "payload": {"duration_seconds": 10}, "deadline_unix_ms": 2**62}
        await agent._start_memory_probe_command(socket, first)
        await asyncio.wait_for(started.wait(), 0.1)
        second = {**first, "request_id": "probe-busy", "idempotency_key": "probe-busy"}
        await agent._start_memory_probe_command(socket, second)
        self.assertIn("already running", socket.messages[-1]["error"])
        agent._cancel_command({"idempotency_key": "probe-cancel"})
        await asyncio.gather(*tuple(agent._memory_probe_tasks))
        self.assertEqual(len(cancelled), 8)
        self.assertFalse(agent._memory_probe_active)
        self.assertNotIn("idempotency:probe-cancel", agent._pending_commands)

    async def test_boot_trim_is_per_node_and_memory_log_sends_required_payload(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        agent.test_mode = False
        agent.memory_pressure_tracker.set_memory_trim_applied(1, 99, True)

        class Socket:
            def __init__(self) -> None:
                self.messages: list[dict] = []

            async def send(self, data: str) -> None:
                self.messages.append(json.loads(data))

        socket = Socket()
        agent._active_websocket = socket
        agent._on_vm_memory_log(1, VBoxMemoryLogSummary(4096, 3200.0, 120.0, 55, "complete"))
        await asyncio.gather(*tuple(agent._memory_run_send_tasks))
        payload = socket.messages[0]["payload"]
        self.assertEqual(socket.messages[0]["type"], "core.node.memory_run")
        self.assertEqual(set(payload), {
            "node_id", "log_mtime_ns", "ram_size_mb", "guest_phys_peak_mib", "vbox_duration_sec",
            "memory_trim_applied", "peak_host_ws_mib", "pressure_warn_count", "lmk_kill_total", "parse_quality",
        })
        self.assertEqual(agent._memory_run_log_mtimes, {1: 55})
        self.assertFalse(agent._pending_memory_run_logs)
        self.assertIs(payload["memory_trim_applied"], True)
        self.assertEqual(agent.memory_pressure_tracker.run_summary(0)["pressure_warn_count"], 0)

    async def test_last_cpu_affinity_cancel_idles_supervisor_immediately(self) -> None:
        agent = CoreAgent(make_core_agent_config(), config_path=Path(self.temp.name) / "core.json", test_mode=True)
        task = asyncio.create_task(asyncio.sleep(10))
        agent._cpu_affinity_tasks[4] = task
        agent._affinity_progress = Mock()
        agent._cancel_cpu_affinity_task(4)
        agent._affinity_progress.advance.assert_called_once()
        agent._affinity_progress.idle.assert_called_once_with(detail="waiting for emulator starts")
        await asyncio.gather(task, return_exceptions=True)


class MemoryWiringBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = make_config(str(Path(self.temp.name) / "metrics.sqlite3"))
        self.metrics = DailyMetricsStore(self.config.console.metrics_db)
        self.registry = RemoteCoreRegistry(self.config)

    def test_memory_ops_routes_are_authenticated_and_match_frontend_response_types(self) -> None:
        self.metrics.record_vm_memory_run({
            "core_id": "default", "node_id": 0, "log_mtime_ns": 123,
            "ram_size_mb": 4096, "guest_phys_peak_mib": 3000.0, "vbox_duration_sec": 120.0,
            "outcome": "clean_success", "plan_id": "plan-a", "memory_trim_applied": True,
            "peak_host_ws_mib": 3400.0, "pressure_warn_count": 1, "lmk_kill_total": 2,
            "parse_quality": "complete",
        })

        def auth(authorization: str | None = Header(None)) -> None:
            if authorization != "Bearer test":
                raise HTTPException(401, "管理认证失败")

        app = FastAPI()
        app.include_router(make_ops_router(lambda: None, lambda: self.registry, auth, metrics=lambda: self.metrics))
        with TestClient(app) as client:
            self.assertEqual(client.get("/ops/cores/default/memory-runs").status_code, 401)
            headers = {"Authorization": "Bearer test"}
            self.assertEqual(client.get("/ops/cores/missing/memory-runs", headers=headers).status_code, 404)
            self.assertEqual(client.get("/ops/cores/default/memory-runs?days=31", headers=headers).status_code, 422)
            runs = client.get("/ops/cores/default/memory-runs?days=7", headers=headers).json()
            self.assertEqual(set(runs), {"core_id", "days", "total_runs", "groups", "recent_runs"})
            self.assertEqual(set(runs["groups"][0]), {
                "ram_size_mb", "memory_trim_applied", "plan_id", "sample_count", "avg_guest_phys_peak_mib",
                "p95_guest_phys_peak_mib", "max_guest_phys_peak_mib", "avg_vbox_duration_sec", "success_rate",
                "timeout_rate", "avg_pressure_warn_count", "lmk_kill_total", "avg_peak_host_ws_mib",
            })
            self.assertEqual(set(runs["recent_runs"][0]), {
                "node_id", "recorded_at", "ram_size_mb", "guest_phys_peak_mib", "vbox_duration_sec",
                "outcome", "plan_id", "memory_trim_applied", "peak_host_ws_mib", "pressure_warn_count",
                "lmk_kill_total", "parse_quality",
            })
            self.assertAlmostEqual(runs["groups"][0]["success_rate"], 1.0)

            self.assertEqual(client.post("/ops/cores/missing/memory-probe", headers=headers, json={}).status_code, 404)
            self.assertEqual(client.post("/ops/cores/default/memory-probe", headers=headers,
                                         json={"duration_seconds": 2}).status_code, 422)
            self.assertEqual(client.post("/ops/cores/default/memory-probe", headers=headers,
                                         json={"node_ids": [-1]}).status_code, 422)
            self.assertEqual(client.post("/ops/cores/default/memory-probe", headers=headers, json={}).status_code, 503)
            connection = CoreConnection("default", object(), capabilities={"guest_memory_monitor": True})
            connection.authenticated_token = self.config.cores[0].token
            self.registry.connections["default"] = connection
            response = {"core_id": "default", "duration_seconds": 3, "probed_at": "2026-12-25T00:00:00+00:00",
                        "node_count": 0, "items": []}
            self.registry.request = AsyncMock(return_value=response)
            result = client.post("/ops/cores/default/memory-probe", headers=headers,
                                 json={"node_ids": [], "duration_seconds": 3})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(set(result.json()), {"core_id", "duration_seconds", "probed_at", "node_count", "items"})
            self.registry.request.assert_awaited_once_with(
                "default", "memory_probe", {"node_ids": [], "duration_seconds": 3}, timeout=45,
                expected_connection=connection,
            )

    def test_memory_run_context_covers_exit_reasons_and_out_of_order_event(self) -> None:
        center = TaskCenter(commands=FakeCommands(self.config), config=self.config)
        center.metrics.record_vm_memory_run = Mock(return_value=True)
        node_key, node = next(iter(center.nodes.items()))
        outcomes = ("clean_success", "timeout", "reboot", "manual", "unknown")
        for index, outcome in enumerate(outcomes, 1):
            center._record_memory_run_context(node, outcome, f"plan-{index}")
            self.assertTrue(center.record_core_memory_run("default", {
                "node_id": node.index, "log_mtime_ns": index, "ram_size_mb": 4096,
            }))
            self.assertEqual(center.metrics.record_vm_memory_run.call_args.args[0]["outcome"], outcome)
            self.assertEqual(center.metrics.record_vm_memory_run.call_args.args[0]["plan_id"], f"plan-{index}")

        center._recent_memory_run_contexts.pop(node_key, None)
        node.status = True
        node.run_plan_id, node.run_mode_id, node.run_cycle = "plan-live", "mode", 1
        actor = center.actors[node_key]
        actor._current_event = SimpleNamespace(payload={"reason": "timeout", "event_source": "scheduler"})
        actor.state = SimpleNamespace(value="stopping")
        center.record_core_memory_run("default", {"node_id": node.index, "log_mtime_ns": 99})
        record = center.metrics.record_vm_memory_run.call_args.args[0]
        self.assertEqual((record["outcome"], record["plan_id"]), ("timeout", "plan-live"))

    def test_preview_late_event_does_not_replace_latest_and_detection_cursor_uses_id(self) -> None:
        with tempfile.TemporaryDirectory() as preview_root:
            self.registry.preview_dir = Path(preview_root)
            newest = datetime(2026, 12, 25, 12, 0, 1)
            older = newest - timedelta(seconds=1)
            asyncio.run(self.registry.save_preview("default", 0, preview_jpeg(190), captured_at=newest))
            latest_path = self.registry.preview_path("default", 0)
            latest_bytes = latest_path.read_bytes()
            self.registry.preview_status.clear()
            asyncio.run(self.registry.save_preview("default", 0, preview_jpeg(80), captured_at=older,
                                                   event_preview=True))
            self.assertEqual(latest_path.read_bytes(), latest_bytes)
            self.assertEqual(self.registry.preview_status["default:0"]["latest_captured_at"], newest.isoformat())
            self.assertEqual(len(self.registry.list_preview_history("default", 0)), 2)

        created = datetime(2026, 12, 25, 13, 0, 0)
        for screenshot in ("a", "b", "c"):
            self.metrics.record_detection_event(
                core_id="default", node_id=0, node_key="default:0", screenshot_name=screenshot,
                previous_screenshot_name=None, result="ignore", matched_rule_id=None, matched_action=None,
                warning_before=0, warning_after=0, need_quit=False, need_reboot=False, need_click=None,
                skipped_reason=None, when=created,
            )

        class Center:
            def __init__(self, metrics: DailyMetricsStore) -> None:
                self.metrics = metrics

            def has_node(self, _node_id: int, *, core_id: str) -> bool:
                return core_id == "default"

        with patch.object(api, "task_center", Center(self.metrics)):
            first = asyncio.run(api.get_core_node_detection_events("default", 0, 1, None, None, None))
            second = asyncio.run(api.get_core_node_detection_events(
                "default", 0, 1, first["next_before"], first["next_before_id"], None,
            ))
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_before"], created.isoformat())
        self.assertGreater(first["next_before_id"], second["next_before_id"])
        self.assertNotEqual(first["events"][0]["id"], second["events"][0]["id"])

    def test_screenshot_wakes_preview_and_manual_operation_times_are_utc(self) -> None:
        async def run_screenshot() -> None:
            with patch.object(api, "_run_node_action", new=AsyncMock(return_value={"ok": True})) as run:
                await api._screenshot_node_action("default", 0, None)
            self.assertTrue(run.await_args.kwargs["wake_preview"])

        asyncio.run(run_screenshot())

        center = SimpleNamespace(
            has_node=lambda _node_id, *, core_id: core_id == "default",
            _hard_stop_in_progress=lambda: False,
            require_no_maintenance=Mock(),
            node_configs={},
        )
        manager = api.NodeManualOperationManager()
        async def launch_operation() -> dict:
            with (
                patch.object(api, "task_center", center),
                patch.object(api, "node_manual_operations", manager),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api, "_screenshot_node_action", new=AsyncMock(return_value={"ok": True})),
            ):
                response = await api.start_core_node_operation(
                    "default", 0, api.NodeOperationRequest(action="screenshot"),
                )
                await manager.tasks[response["operation"]["op_id"]]
                return manager.get(response["operation"]["op_id"])

        record = asyncio.run(launch_operation())
        self.assertIsNotNone(record)
        for key in ("created_at", "started_at", "finished_at"):
            self.assertEqual(datetime.fromisoformat(record[key]).utcoffset(), timedelta(0))
        stale_manager = api.NodeManualOperationManager()
        old = datetime.now(timezone.utc) - timedelta(seconds=301)
        stale_manager.records["old"] = {
            "op_id": "old", "node_key": "default:0", "created_at": old.isoformat(),
            "finished_at": old.replace(tzinfo=None).isoformat(),
        }
        stale_manager._prune()
        self.assertNotIn("old", stale_manager.records)


if __name__ == "__main__":
    unittest.main()
