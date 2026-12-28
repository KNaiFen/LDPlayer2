from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config import CoreOpsConfig, EmulatorPaths
from ldplayer2_core.cpu_affinity import LDPlayerProcessRecord
from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.remote_commands import RemoteCoreError
from ldplayer2_core.runtime_state import TaskCenterRuntimeSnapshot, TaskCenterRuntimeStore
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config


def _make_snapshot(status: str, fingerprint: str = "fp") -> TaskCenterRuntimeSnapshot:
    return TaskCenterRuntimeSnapshot(
        fingerprint=fingerprint,
        status=status,
        current_window_keys=(),
        window_occurrences=(),
        group_current_times={},
        window_node_attempts={},
        window_node_next_cycles={},
        window_node_retry_positions={},
        window_node_success_cycles={},
        window_node_completed={},
        retry_sequence=0,
        current_times=0,
        launch_queue=[],
        nodes={},
        saved_at=datetime.now(),
    )


class RuntimeSnapshotAsyncBarrierTests(unittest.TestCase):
    def test_async_snapshot_does_not_overwrite_subsequent_required_save_or_clear(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = TaskCenterRuntimeStore(Path(temp_dir) / "metrics.sqlite3")
            first_started = threading.Event()
            release_first = threading.Event()
            original_save = store._save_now
            calls = 0

            def slow_first_save(snapshot: TaskCenterRuntimeSnapshot) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_started.set()
                    release_first.wait(3)
                original_save(snapshot)

            with patch.object(store, "_save_now", side_effect=slow_first_save):
                self.assertTrue(store.save_async(_make_snapshot("running")))
                self.assertTrue(first_started.wait(2))
                # Queue a newer async snapshot while the first write is still running.
                self.assertTrue(store.save_async(_make_snapshot("running")))

                pause_done = threading.Event()

                def commit_pause() -> None:
                    store.save(_make_snapshot("paused"))
                    pause_done.set()

                pause_thread = threading.Thread(target=commit_pause)
                pause_thread.start()
                release_first.set()
                pause_thread.join(timeout=3)
                self.assertTrue(pause_done.is_set())

            loaded = store.load("fp")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.status, "paused")

            store.clear()
            self.assertIsNone(store.load("fp"))


class EventLoopOffloadAndGraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_startup_grace_is_45_seconds(self) -> None:
        self.assertEqual(api.PREVIEW_STARTUP_GRACE_SECONDS, 45)
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)
            node = tc.nodes["default:1"]
            node.status = True
            now = datetime.now()
            node.start_times = now.timestamp() - 30
            self.assertGreater(api._preview_startup_remaining_seconds(node, now), 0)
            node.start_times = now.timestamp() - 50
            self.assertEqual(api._preview_startup_remaining_seconds(node, now), 0)

    async def test_get_core_node_and_detection_events_offload_sqlite_reads(self) -> None:
        loop_thread = threading.get_ident()
        observed_threads: dict[str, int] = {}

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)
            real_get_daily = tc.metrics.get_node_daily
            real_list_det = tc.metrics.list_detection_events

            def tracked_daily(key: str):  # type: ignore[no-untyped-def]
                observed_threads["daily"] = threading.get_ident()
                return real_get_daily(key)

            def tracked_det(*args, **kwargs):  # type: ignore[no-untyped-def]
                observed_threads["detection"] = threading.get_ident()
                return real_list_det(*args, **kwargs)

            with (
                patch.object(api, "task_center", tc),
                patch.object(tc.metrics, "get_node_daily", side_effect=tracked_daily),
                patch.object(tc.metrics, "list_detection_events", side_effect=tracked_det),
            ):
                node_payload = await api.get_core_node("default", 1)
                det_payload = await api.get_core_node_detection_events("default", 1, limit=20)

        self.assertEqual(node_payload["node_id"], 1)
        self.assertEqual(det_payload["node_id"], 1)
        self.assertNotEqual(observed_threads["daily"], loop_thread)
        self.assertNotEqual(observed_threads["detection"], loop_thread)

    async def test_preview_health_offloads_cache_miss_metadata(self) -> None:
        loop_thread = threading.get_ident()
        observed_thread: int | None = None
        index_thread: int | None = None

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)

            latest_many = api.core_registry.latest_preview_metadata_many

            def tracked_metadata(pairs):
                nonlocal observed_thread
                observed_thread = threading.get_ident()
                return latest_many(pairs)

            def tracked_index() -> dict[str, object]:
                nonlocal index_thread
                index_thread = threading.get_ident()
                return {"state": "pending"}

            with (
                patch.object(api, "task_center", tc),
                patch.dict(api.core_registry.preview_status, clear=True),
                patch.object(api.core_registry, "latest_preview_metadata_many", side_effect=tracked_metadata) as batch,
                patch.object(api, "preview_history_index_status", side_effect=tracked_index),
            ):
                await api.dashboard_preview_health()
                batch.assert_called_once_with([(node.core_id, node.node_id) for node in tc.nodes.values()])

        self.assertIsNotNone(observed_thread)
        self.assertNotEqual(observed_thread, loop_thread)
        self.assertIsNotNone(index_thread)
        self.assertNotEqual(index_thread, loop_thread)


class LD5RuntimeSingleflightAndMatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_list2_coalesces_concurrent_non_fresh_calls_and_bypasses_when_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            paths = EmulatorPaths("dn.exe", "ld.exe", "ldexe.exe", "adb.exe", str(root), str(root), str(root))
            kit = type("FakeKit", (), {"root": root, "install": root, "work": root})()
            calls = 0
            gate = asyncio.Event()
            started = asyncio.Event()

            async def fake_run(*_args, **_kwargs) -> str:
                nonlocal calls
                calls += 1
                started.set()
                await gate.wait()
                return "0,LDPlayer,0,0,0,-1,-1\n1,Node1,0,0,1,100,200\n"

            runtime = LD5Runtime(lambda: paths, lambda: CoreOpsConfig(), lambda: kit, run=fake_run)
            t1 = asyncio.create_task(runtime.list2())
            await asyncio.wait_for(started.wait(), timeout=2)
            t2 = asyncio.create_task(runtime.list2())
            await asyncio.sleep(0)
            gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            self.assertEqual(calls, 1)
            self.assertIsNot(r1, r2)
            self.assertIsInstance(r1[1], LDPlayerProcessRecord)

            # Subsequent call must NOT serve stale cache; fresh=True runs anew.
            await runtime.list2(fresh=True)
            self.assertEqual(calls, 2)

    async def test_matching_headless_process_accepts_win32_none_command_line_and_rejects_mismatched_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            exe = root / "runtime" / "LdVBoxHeadless.exe"
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_bytes(b"")
            paths = EmulatorPaths("dn.exe", "ld.exe", "ldexe.exe", "adb.exe", str(root), str(root), str(root))
            kit = type("FakeKit", (), {"root": root, "install": root, "work": root})()
            runtime = LD5Runtime(lambda: paths, lambda: CoreOpsConfig(), lambda: kit)
            state = {
                "headless_pid": 4321,
                "headless_start_ticks": 123456789,
                "install_dir": str(root),
            }
            win32_proc = {
                "name": "LdVBoxHeadless.exe",
                "pid": 4321,
                "start_ticks": 123456789,
                "path": str(exe),
                "command_line": None,
            }
            self.assertIsNotNone(runtime._matching_headless_process(2, state, [win32_proc]))
            wrong_cli_proc = {**win32_proc, "command_line": "LdVBoxHeadless.exe --comment leidian9"}
            self.assertIsNone(runtime._matching_headless_process(2, state, [wrong_cli_proc]))
            right_cli_proc = {**win32_proc, "command_line": "LdVBoxHeadless.exe --comment leidian2"}
            self.assertIsNotNone(runtime._matching_headless_process(2, state, [right_cli_proc]))


class AsyncNodeOperationsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        api.node_manual_operations.records.clear()
        api.node_manual_operations.active_by_node.clear()
        api.node_manual_operations.tasks.clear()

    def tearDown(self) -> None:
        api.node_manual_operations.records.clear()
        api.node_manual_operations.active_by_node.clear()
        api.node_manual_operations.tasks.clear()

    def test_operations_requires_auth_and_static_route_beats_dynamic_node_index(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            unauth = client.get("/nodes/operations")
            self.assertEqual(unauth.status_code, 401)
            headers = auth_headers(client)
            listed = client.get("/nodes/operations", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(listed.json(), {"operations": []})

    def test_async_operation_returns_202_rejects_duplicate_409_and_completes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)
            gate = threading.Event()
            started = threading.Event()

            async def slow_launch(core_id: str, node_id: int, payload: object) -> dict[str, object]:
                started.set()
                await asyncio.to_thread(gate.wait, 3)
                return {"core_id": core_id, "node_id": node_id, "status": True}

            with (
                patch.object(api, "task_center", tc),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api, "_launch_node_action", side_effect=slow_launch),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                accepted = client.post(
                    "/cores/default/nodes/1/operations",
                    headers=headers,
                    json={"action": "launch"},
                )
                self.assertEqual(accepted.status_code, 202, accepted.text)
                op = accepted.json()["operation"]
                self.assertEqual(op["status"], "running")
                self.assertEqual(op["phase"], "正在启动")
                self.assertTrue(started.wait(2))

                dup = client.post(
                    "/cores/default/nodes/1/operations",
                    headers=headers,
                    json={"action": "reboot"},
                )
                self.assertEqual(dup.status_code, 409, dup.text)
                self.assertEqual(dup.json()["detail"]["code"], "node_operation_in_progress")

                gate.set()
                final = None
                for _ in range(40):
                    resp = client.get(f"/nodes/operations/{op['op_id']}", headers=headers)
                    self.assertEqual(resp.status_code, 200)
                    final = resp.json()["operation"]
                    if final["status"] in ("succeeded", "failed"):
                        break
                    threading.Event().wait(0.05)
                self.assertIsNotNone(final)
                self.assertEqual(final["status"], "succeeded")
                self.assertEqual(final["phase"], "已完成")

    def test_async_operation_offline_core_409_and_cancelled_error_releases_node_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)

            with (
                patch.object(api, "task_center", tc),
                patch.object(api, "_connected_non_test_core_ids", return_value=set()),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                offline = client.post(
                    "/cores/default/nodes/1/operations",
                    headers=headers,
                    json={"action": "launch"},
                )
                self.assertEqual(offline.status_code, 409)
                self.assertEqual(offline.json()["detail"]["code"], "core_offline")

            quit_calls = 0

            async def scripted_quit(*_args, **_kwargs) -> dict[str, object]:
                nonlocal quit_calls
                quit_calls += 1
                if quit_calls == 1:
                    raise asyncio.CancelledError()
                return {"ok": True}

            with (
                patch.object(api, "task_center", tc),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api, "_quit_node_action", side_effect=scripted_quit),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                first = client.post("/cores/default/nodes/1/operations", headers=headers, json={"action": "quit"})
                self.assertEqual(first.status_code, 202)
                op_id = first.json()["operation"]["op_id"]
                record = None
                for _ in range(40):
                    resp = client.get(f"/nodes/operations/{op_id}", headers=headers)
                    record = resp.json()["operation"]
                    if record["status"] == "failed":
                        break
                    threading.Event().wait(0.05)
                self.assertIsNotNone(record)
                self.assertEqual(record["error_code"], "operation_cancelled")
                # Node lock must have been released so a new operation succeeds.
                second = client.post("/cores/default/nodes/1/operations", headers=headers, json={"action": "quit"})
                self.assertEqual(second.status_code, 202, second.text)

    def test_async_operation_surfaces_config_guard_error_code(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            tc = TaskCenter(commands=FakeCommands(config), config=config)

            async def guard_blocked(*_args, **_kwargs) -> dict[str, object]:
                raise RemoteCoreError("配置守护熔断", error_code="config_guard_circuit_open")

            with (
                patch.object(api, "task_center", tc),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(tc, "launch_node", side_effect=guard_blocked),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                resp = client.post("/cores/default/nodes/1/operations", headers=headers, json={"action": "launch"})
                self.assertEqual(resp.status_code, 202)
                op_id = resp.json()["operation"]["op_id"]
                record = None
                for _ in range(40):
                    detail = client.get(f"/nodes/operations/{op_id}", headers=headers).json()["operation"]
                    if detail["status"] == "failed":
                        record = detail
                        break
                    threading.Event().wait(0.05)
                self.assertIsNotNone(record)
                self.assertEqual(record["error_code"], "config_guard_circuit_open")


if __name__ == "__main__":
    unittest.main()
