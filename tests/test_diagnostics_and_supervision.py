from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fastapi.testclient import TestClient

from backend import api
from backend.ops_api import OpsRuntime
from ldplayer2_core.diagnostics import CoreDiagnosticsForwarder, DiagnosticStore, Redactor, diagnostic_event, utc_text
from ldplayer2_core.logger import diagnostic_logging, log
from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreRegistry
from ldplayer2_core.supervision import RETRY_DELAYS, SubsystemSupervisor
from run_core_agent import CoreAgent
from tests.helpers import auth_headers
from tests.test_core_agent_logging import test_config as core_agent_fixture


def event(*, timestamp: str | None = None, level: str = "ERROR", message: str = "worker failed") -> dict:
    return {"timestamp_utc": timestamp or utc_text(), "level": level, "subsystem": "sample", "message": message}


class DiagnosticStorageTests(unittest.TestCase):
    def test_sqlite_filtering_cursor_dedup_aggregation_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            redactor = Redactor({"proxy": {"username": "proxy-user-1", "password": "proxy-password-1"}})
            store = DiagnosticStore(Path(temp) / "diagnostic.sqlite3", redactor, max_rows=3)
            try:
                timestamp = utc_text()
                raw = {**event(timestamp=timestamp), "traceback": "proxy-user-1 " + "界" * 8000, "node_id": 7}
                first = diagnostic_event({**raw, "event_id": "one", "job_id": "job-1"}, redactor, origin="core", core_id="lab")
                second = diagnostic_event({**raw, "event_id": "two", "message": "worker failed"}, redactor, origin="core", core_id="lab")
                self.assertTrue(store.enqueue([first, second, first]).result(5))
                store.emit(event(timestamp=utc_text(datetime.now(timezone.utc) - timedelta(days=15))))
                self.assertTrue(store.flush().result(5))
                filters = {"origin": "core", "core_id": "lab", "q": "WORKER", "node_id": 7}
                page = store.query(filters=filters, limit=1, cursor=None, aggregate=True)
                self.assertEqual(page["items"][0]["event_id"], "two")
                self.assertEqual(page["aggregated"][0]["count"], 2)
                self.assertEqual(page["aggregated"][0]["first_utc"], timestamp)
                sample = page["aggregated"][0]["sample"]
                self.assertLessEqual(len(sample["traceback"].encode()), 16384)
                self.assertNotIn("proxy-user-1", sample["traceback"])
                tail = store.query(filters=filters, limit=1, cursor=page["next_cursor"], aggregate=True)
                self.assertEqual(tail["items"][0]["job_id"], "job-1")
                self.assertIsNone(tail["next_cursor"])
                self.assertEqual(tail["aggregated"][0]["count"], 2)
                store.emit(event())
                store.emit(event())
                self.assertTrue(store.flush().result(5))
                self.assertEqual(len(store.query(filters={}, limit=50, cursor=None, aggregate=False)["items"]), 3)
                for open_db in (store._connect, store._reader):
                    conn = open_db()
                    try:
                        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                    finally:
                        conn.close()
            finally:
                store.close()

    def test_corrupt_diagnostic_database_does_not_raise_in_either_logging_stack(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "broken.sqlite3"
            path.write_bytes(b"not SQLite")
            redact = Redactor()
            store = DiagnosticStore(path, redact)
            logger = logging.getLogger("tests.broken_diagnostic_db")
            try:
                with diagnostic_logging(store.emit, redact, stdlib_logger=logger, backend_log=Path(temp) / "backend.log"):
                    log.warning("test Loguru write")
                    self.assertFalse(store.flush().result(5))
                    first_failures = store.write_errors
                    logger.error("test stdlib write")
                    self.assertFalse(store.flush().result(5))
                    self.assertGreater(store.write_errors, first_failures)
                    self.assertEqual(store.queue.maxsize, 2048)
                    self.assertIn("test Loguru write", (Path(temp) / "backend.log").read_text(encoding="utf-8"))
            finally:
                store.close()

    def test_core_buffer_preserves_errors_until_ack_without_disk(self) -> None:
        forwarder = CoreDiagnosticsForwarder("lab", Redactor())
        for _ in range(500):
            forwarder.emit(event(level="WARNING"))
        forwarder.emit(event(level="CRITICAL"))
        initial = forwarder.batch()
        self.assertEqual((forwarder.depth(), len(initial["events"]), initial["dropped_count"]), (500, 100, 1))
        self.assertIsNotNone(initial["dropped_window"]["first_utc"])
        last = initial["events"][-1]["event_id"]
        forwarder.ack("other:100")
        self.assertEqual(forwarder.batch(), initial)
        forwarder.ack(last)
        self.assertEqual(forwarder.depth(), 400)
        self.assertNotEqual(forwarder.batch()["events"][0]["event_id"], last)
        while batch := forwarder.batch():
            forwarder.ack(batch["events"][-1]["event_id"])
        self.assertEqual(batch, None)
        forwarder = CoreDiagnosticsForwarder("lab", Redactor(), capacity=2)
        forwarder.emit(event(level="CRITICAL"))
        forwarder.emit(event())
        forwarder.emit(event(level="WARNING"))
        self.assertEqual([item["level"] for item in forwarder.batch()["events"]], ["CRITICAL", "ERROR"])


async def wait_until(predicate, seconds: float = 2) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


class SupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_backoff_circuit_breaker_and_manual_restart(self) -> None:
        self.assertEqual(RETRY_DELAYS, (2, 5, 15, 30))
        supervisor = SubsystemSupervisor(Redactor(), retry_delays=(0.02, 0.035, 0.05, 0.07), poll_seconds=0.005)
        clock = asyncio.get_running_loop().time
        starts = []

        async def runner(progress):
            starts.append(clock())
            if len(starts) <= 5:
                raise RuntimeError("sample failure")
            progress.idle()
            await asyncio.Future()

        health = supervisor.register("worker", runner)
        supervisor.start()
        try:
            await wait_until(lambda: health.state == "failed")
            self.assertEqual((health.generation, health.restart_count), (5, 4))
            for elapsed, expected in zip((b - a for a, b in zip(starts, starts[1:])), supervisor.retry_delays):
                self.assertGreaterEqual(elapsed, expected - 0.001)
            self.assertTrue(supervisor.restart("worker"))
            self.assertFalse(supervisor.restart("worker"))
            await wait_until(lambda: health.generation == 6)
            self.assertEqual(health.state, "healthy")
        finally:
            await supervisor.close()

    async def test_legal_wait_then_wedged_generation_refuses_double_start(self) -> None:
        supervisor = SubsystemSupervisor(Redactor(), retry_delays=(0.02,), stop_timeout=0.02, poll_seconds=0.005)
        release = asyncio.Event()
        cancel_seen = asyncio.Event()

        async def runner(progress):
            if progress.generation > 1:
                progress.idle()
                await asyncio.Future()
            progress.advance(wait=0.1, budget=0.03)
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancel_seen.set()
                await release.wait()

        health = supervisor.register("worker", runner)
        supervisor.start()
        try:
            await asyncio.sleep(0.05)
            self.assertFalse(cancel_seen.is_set())
            await wait_until(lambda: health.state == "degraded")
            self.assertEqual(health.generation, 1)
            self.assertFalse(supervisor.restart("worker"))
            release.set()
            await wait_until(lambda: health.generation == 2)
        finally:
            release.set()
            await supervisor.close()

    async def test_core_reader_accepts_ack_and_restarts_a_single_async_component(self) -> None:
        agent = CoreAgent(core_agent_fixture(), test_mode=True)
        self.addCleanup(agent.close)
        agent._connection_supervisor = supervisor = SubsystemSupervisor(Redactor())

        async def worker(progress):
            progress.idle()
            await asyncio.Future()

        health = supervisor.register("command_worker", worker)
        supervisor.start()
        agent._diagnostics.emit(event())
        batch = agent._diagnostics.batch()
        stamp = int(datetime.now(timezone.utc).timestamp() * 1000) + 10_000
        restart = {"type": "command.request", "command": "ops_restart_subsystem", "request_id": "op-1",
                   "idempotency_key": "op", "deadline_unix_ms": stamp, "payload": {"component": "command_worker"}}

        class Channel:
            def __init__(self):
                self.sent = []

            async def __aiter__(self):
                yield json.dumps({"type": "core.diagnostics.ack", "payload": {"last_event_id": batch["events"][0]["event_id"]}})
                yield json.dumps(restart)
                yield json.dumps({**restart, "request_id": "op-2"})

            async def send(self, encoded):
                self.sent.append(json.loads(encoded))

        websocket = Channel()
        try:
            await agent._websocket_reader(websocket, asyncio.Queue())
            self.assertIsNone(agent._diagnostics.batch())
            self.assertEqual([item["request_id"] for item in websocket.sent], ["op-1", "op-2"])
            self.assertTrue(all(item["payload"]["accepted"] is True for item in websocket.sent))
            await wait_until(lambda: health.generation == 2)
        finally:
            await supervisor.close()

    async def test_revoked_core_connection_cannot_submit_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            redact = Redactor()
            store = DiagnosticStore(Path(temp) / "db.sqlite3", redact)
            runtime = OpsRuntime(store, SubsystemSupervisor(redact))
            registry = RemoteCoreRegistry(config=api.config)
            previous = CoreConnection(api.config.cores[0].id, Mock())
            registry.connections[previous.core_id] = CoreConnection(previous.core_id, Mock())
            try:
                await runtime.receive_batch(registry, previous, {"core_id": previous.core_id, "dropped_count": 0,
                                                                 "events": [{**event(), "event_id": "event-1"}]})
                self.assertTrue(await asyncio.wrap_future(store.flush()))
                self.assertEqual(store.health_counts(None), (0, 0))
                previous.websocket.send_json.assert_not_called()
            finally:
                await asyncio.to_thread(store.close)


class OpsHttpTests(unittest.TestCase):
    def test_management_auth_health_restart_logs_and_zip_over_real_lifespan(self) -> None:
        core = api.config.cores[0]
        api.active_auth_tokens.clear()
        with tempfile.TemporaryDirectory() as temp, patch.object(api, "PROJECT_ROOT", Path(temp)):
            with TestClient(api.create_app()) as client:
                restart_path = f"/ops/health/{core.id}/process/restart"
                for method, path in (("GET", "/ops/health"), ("GET", "/ops/logs"),
                                     ("POST", restart_path), ("POST", "/ops/diagnostics/export")):
                    self.assertEqual(client.request(method, path).status_code, 401)
                headers = auth_headers(client)
                self.assertEqual(client.get("/ops/logs?cursor=broken", headers=headers).status_code, 422)
                refused = client.post(restart_path, headers=headers, json={"confirm": True})
                self.assertEqual((refused.status_code, refused.json()), (409, {"detail": "core is offline"}))
                path = "/ops/health/backend/preview/restart"
                self.assertEqual(client.post(path, headers=headers, json={"confirm": False}).status_code, 422)
                self.assertEqual(client.post(path, headers=headers, json={"confirm": True}).status_code, 202)
                with client.websocket_connect("/core/ws") as websocket:
                    websocket.send_json({"type": "core.hello", "payload": {"core_id": core.id, "token": core.token,
                                                                        "capabilities": {"test_mode": True}}})
                    self.assertEqual(websocket.receive_json()["type"], "core.hello.ok")
                    websocket.send_json({"type": "core.heartbeat", "payload": {
                        "job_breakaway_verified": {"core_vm_launch": "verified"},
                        "subsystems": [dict(name="command_worker", state="healthy", generation=1, last_progress_utc=None,
                                            expected_wake_at=None, restart_count=0, last_error=None, queue_depth=0, detail="idle")],
                    }})
                    message = {"type": "core.diagnostics.batch", "payload": {
                        "core_id": core.id, "dropped_count": 2, "dropped_window": {"first_utc": utc_text(), "last_utc": utc_text()},
                        "events": [{**event(message=f"X-Core-Token: {core.token} socks5://fake-user:fake-password@host"),
                                    "event_id": "boot:1", "traceback": 'config.json={"arbitrary": "unlogged body"}'}],
                    }}
                    for _ in range(2):
                        websocket.send_json(message)
                        self.assertEqual(websocket.receive_json(), {"type": "core.diagnostics.ack", "payload": {"last_event_id": "boot:1"}})
                    health = client.get("/ops/health?since_id=0", headers=headers).json()
                    self.assertIs(health["core_process_restart_enabled"], True)
                    self.assertEqual(health["cores"][core.id]["job_breakaway_verified"], {
                        "status": "verified", "core_vm_launch": "verified", "start_runtime_svc": "not_configured",
                    })
                    self.assertEqual(health["error_count_since"], 1)
                    logs = client.get("/ops/logs?origin=core&aggregate=true", headers=headers).json()
                    self.assertEqual(len(logs["items"]), 1)
                    self.assertEqual(logs["total_dropped_core_events"], 2)
                    self.assertEqual(logs["aggregated"][0]["count"], 1)
                response = client.post("/ops/diagnostics/export", headers=headers, json={"core_ids": [core.id]})
                self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else "")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["content-type"], "application/zip")
                with ZipFile(BytesIO(response.content)) as archive:
                    self.assertEqual(set(archive.namelist()), {"health.json", "diagnostic_logs.jsonl", "recent_jobs.json", "toolkit_probes.json"})
                    all_text = " ".join(archive.read(name).decode() for name in archive.namelist())
                    for secret in (core.token, "fake-user", "fake-password", "unlogged body"):
                        self.assertNotIn(secret, all_text)
