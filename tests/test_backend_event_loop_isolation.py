from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import cv2
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.remote_commands import PreviewHistoryStore, RemoteCoreRegistry
from ldplayer2_core.metrics import DailyMetricsStore
from tests.helpers import auth_headers, preview_jpeg


def clear_read_cache_if_present() -> None:
    clear = getattr(api, "_invalidate_read_snapshot_cache", None)
    if clear is not None:
        clear()


def reset_event_store_health_if_present() -> None:
    reset = getattr(api, "_reset_event_store_health", None)
    if reset is not None:
        reset()


class PreviewPersistenceIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("ldplayer2_core.remote_commands.PROJECT_ROOT", root))

    async def test_cold_preview_revalidates_before_equal_timestamp_return(self):
        registry = RemoteCoreRegistry(api.config)
        now = datetime.now()
        loop_thread = threading.get_ident()
        stale = threading.Event()

        def lookup(*args):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            stale.set()
            return {"captured_at": now.isoformat()}

        def validate():
            if stale.is_set():
                raise HTTPException(410, "expired")

        with patch.object(registry.preview_history_store, "latest", side_effect=lookup):
            with self.assertRaises(HTTPException) as caught:
                await registry.save_preview("default", 1, b"", captured_at=now, validate_upload=validate)
        self.assertEqual(caught.exception.status_code, 410)

    async def test_latest_many_one_closed_connection_and_tie_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PreviewHistoryStore(Path(tmp) / "preview.sqlite3")
            now = datetime.now()
            for image_id in ("b", "a"):
                store.upsert(core_id="default", node_id=1, image_id=image_id, captured_at=now, size=1,
                             event_preview=False, filename=image_id, thumbnail_filename="thumb")
            with patch.object(store._sqlite, "_connect_once", wraps=store._sqlite._connect_once) as connect:
                rows = await asyncio.to_thread(store.latest_many, [("default", 1), ("default", 2)])
                self.assertEqual(connect.call_count, 1)
            self.assertEqual(rows["default:1"]["id"], "b")
            self.assertIsNone(rows["default:2"])
            store.db_path.unlink()

    async def test_save_preview_offloads_file_and_thumbnail_work_to_thread(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        with tempfile.TemporaryDirectory() as temp_dir:
            registry.preview_dir = Path(temp_dir)
            calls: list[str] = []

            async def fake_to_thread(func, *args, **kwargs):  # type: ignore[no-untyped-def]
                calls.append(getattr(func, "__name__", repr(func)))
                return func(*args, **kwargs)

            with (
                patch("ldplayer2_core.remote_commands.asyncio.to_thread", side_effect=fake_to_thread),
                patch("ldplayer2_core.remote_commands.cv2.imdecode", wraps=cv2.imdecode) as decode,
            ):
                await registry.save_preview("default", 1, preview_jpeg(90))
            self.assertEqual(decode.call_count, 1)

            self.assertIn("_save_preview_sync", calls)
            self.assertTrue(registry.preview_path("default", 1).is_file())
            self.assertEqual(len(registry.list_preview_history("default", 1)), 1)

    async def test_save_preview_allows_different_nodes_to_persist_concurrently(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        with tempfile.TemporaryDirectory() as temp_dir:
            registry.preview_dir = Path(temp_dir)
            active = 0
            max_active = 0
            lock = threading.Lock()
            both_active = threading.Event()

            def fake_save_sync(core_id, node_id, data, content_type, captured_at, event_preview):  # type: ignore[no-untyped-def]
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                    if active >= 2:
                        both_active.set()
                both_active.wait(0.2)
                path = registry.preview_path(core_id, node_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                with lock:
                    active -= 1
                return path

            with patch.object(registry, "_save_preview_sync", side_effect=fake_save_sync):
                await asyncio.gather(
                    registry.save_preview("default", 1, preview_jpeg(90)),
                    registry.save_preview("default", 2, preview_jpeg(120)),
                )

            self.assertGreaterEqual(max_active, 2)

    async def test_cancelled_upload_keeps_node_save_lock_and_queued_upload_revalidates(self) -> None:
        registry = RemoteCoreRegistry(api.config)
        first_started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        valid = True

        def validate() -> None:
            if not valid:
                raise HTTPException(status_code=404)

        with tempfile.TemporaryDirectory() as temp_dir:
            registry.preview_dir = Path(temp_dir)
            real_save = registry._save_preview_sync

            def slow_save(*args):  # type: ignore[no-untyped-def]
                loop.call_soon_threadsafe(first_started.set)
                release.wait(2)
                return real_save(*args)

            with patch.object(registry, "_save_preview_sync", side_effect=slow_save) as save:
                first = asyncio.create_task(registry.save_preview("default", 1, preview_jpeg(90), validate_upload=validate))
                try:
                    await asyncio.wait_for(first_started.wait(), 1)
                    first.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await first
                    second = asyncio.create_task(registry.save_preview("default", 1, preview_jpeg(120), validate_upload=validate))
                    await asyncio.sleep(0)
                    self.assertFalse(second.done())
                    valid = False
                finally:
                    release.set()
                with self.assertRaises(HTTPException) as rejected:
                    await asyncio.wait_for(second, 2)
                self.assertEqual(rejected.exception.status_code, 404)
                save.assert_called_once()
                self.assertEqual(registry.preview_path("default", 1).read_bytes(), preview_jpeg(90))


class AsyncThreadLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_waiter_does_not_permanently_acquire_lock(self) -> None:
        lock = api.AsyncThreadLock()
        waiter_started = asyncio.Event()

        async def cancelled_waiter() -> None:
            waiter_started.set()
            async with lock:
                pass

        async with lock:
            waiter = asyncio.create_task(cancelled_waiter())
            await waiter_started.wait()
            await asyncio.sleep(0.05)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter

        async def acquire_after_cancel() -> bool:
            async with lock:
                return True

        self.assertTrue(await asyncio.wait_for(acquire_after_cancel(), timeout=0.5))


class EndpointLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_waiters_does_not_leak_capacity(self) -> None:
        limiter = api.EndpointLimiter(1, acquire_timeout_seconds=0.5)
        started = asyncio.Event()
        release = asyncio.Event()

        async def foreground_work() -> None:
            started.set()
            await release.wait()

        active = asyncio.create_task(limiter.run("active", foreground_work))
        await started.wait()

        def unexpected_work() -> None:
            self.fail("cancelled waiter ran the business function")

        waiting = asyncio.create_task(limiter.run("waiting", unexpected_work))
        await asyncio.sleep(0)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        release.set()
        await active
        self.assertEqual(await limiter.run("next", lambda: "ok"), "ok")

    async def test_cancelling_in_flight_request_keeps_capacity_until_thread_finishes(self) -> None:
        limiter = api.EndpointLimiter(1, acquire_timeout_seconds=0.02)
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def work() -> None:
            loop.call_soon_threadsafe(started.set)
            release.wait(2)

        active = asyncio.create_task(limiter.run("active", lambda: asyncio.to_thread(work)))
        try:
            await asyncio.wait_for(started.wait(), 1)
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
            with self.assertRaises(HTTPException) as busy:
                await limiter.run("waiting", lambda: self.fail("thread still owns the slot"))
            self.assertEqual(busy.exception.status_code, 503)
        finally:
            release.set()
        limiter.acquire_timeout_seconds = 1
        self.assertEqual(await limiter.run("next", lambda: "ok"), "ok")


class ReadSnapshotCacheTests(unittest.TestCase):
    EMPTY_PROXY_SUMMARY = dict.fromkeys((
        "configured_cores", "enabled_cores", "running_cores", "offline_or_error_cores",
        "restart_required_cores", "active_connections", "egress_total", "egress_monitored_total", "egress_healthy",
        "egress_unhealthy", "egress_disabled", "egress_degraded", "egress_unmonitored", "ddns_error_cores",
    ), 0)

    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        clear_read_cache_if_present()
        reset_event_store_health_if_present()

    def tearDown(self) -> None:
        clear_read_cache_if_present()
        reset_event_store_health_if_present()

    def test_dashboard_status_reuses_snapshot_within_ttl(self) -> None:
        calls = 0

        def fake_dashboard_status(*, daily) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"call": calls}

        with patch.object(api.task_center, "get_dashboard_status", side_effect=fake_dashboard_status):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                first = client.get("/dashboard/status", headers=headers)
                second = client.get("/dashboard/status", headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        expected = {
            "call": 1,
            "recent_mass_drops": {"window_hours": 24, "total_count": 0, "cores": []},
            "event_store_healthy": True,
            "poll_interval_seconds": api.config.console.poll_interval_seconds,
            "proxy_summary": self.EMPTY_PROXY_SUMMARY,
        }
        self.assertEqual(first.json(), expected)
        self.assertEqual(second.json(), expected)
        self.assertEqual(calls, 1)

    def test_dashboard_status_exposes_live_event_store_health_outside_snapshot_cache(self) -> None:
        calls = 0

        def fake_dashboard_status(*, daily) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"call": calls}

        with patch.object(api.task_center, "get_dashboard_status", side_effect=fake_dashboard_status):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                first = client.get("/dashboard/status", headers=headers)
                with (
                    patch.object(
                        api.operational_events,
                        "record",
                        side_effect=RuntimeError("event store offline"),
                    ),
                    patch.object(api.log, "warning"),
                ):
                    api._record_event(
                        category="scheduler",
                        action="tick",
                        message="simulated failure",
                    )
                second = client.get("/dashboard/status", headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(
            first.json(),
            {
                "call": 1,
                "recent_mass_drops": {"window_hours": 24, "total_count": 0, "cores": []},
                "event_store_healthy": True,
                "poll_interval_seconds": api.config.console.poll_interval_seconds,
                "proxy_summary": self.EMPTY_PROXY_SUMMARY,
            },
        )
        self.assertEqual(
            second.json(),
            {
                "call": 1,
                "recent_mass_drops": {"window_hours": 24, "total_count": 0, "cores": []},
                "event_store_healthy": False,
                "poll_interval_seconds": api.config.console.poll_interval_seconds,
                "proxy_summary": self.EMPTY_PROXY_SUMMARY,
            },
        )
        self.assertEqual(calls, 1)

    def test_nodes_snapshot_is_invalidated_by_runtime_window_update(self) -> None:
        calls = 0
        configured_node = api.config.nodes[0]
        configured_key = f"{configured_node.core_id}:{configured_node.node_id}"
        identity = {"core_id": configured_node.core_id, "node_id": configured_node.node_id, "node_key": configured_key}

        def fake_list_nodes(*, daily) -> list[dict[str, object]]:
            nonlocal calls
            calls += 1
            return [{**identity, "call": calls}]

        async def fake_set_runtime_windows(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"node_key": configured_key, "runtime_windows": None}

        with (
            patch.object(api.task_center, "list_nodes", side_effect=fake_list_nodes),
            patch.object(api.task_center, "set_node_runtime_windows", side_effect=fake_set_runtime_windows),
        ):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                first = client.get("/nodes", headers=headers)
                second = client.get("/nodes", headers=headers)
                update = client.put(
                    f"/cores/{configured_node.core_id}/nodes/{configured_node.node_id}/runtime-windows",
                    headers=headers,
                    json={"runtime_windows": None},
                )
                third = client.get("/nodes", headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(update.status_code, 200, update.text)
        self.assertEqual(third.status_code, 200, third.text)
        self.assertEqual(first.json()["nodes"], [{**identity, "call": 1, "proxy": None, "active_ops": None}])
        self.assertEqual(second.json()["nodes"], [{**identity, "call": 1, "proxy": None, "active_ops": None}])
        self.assertEqual(third.json()["nodes"], [{**identity, "call": 2, "proxy": None, "active_ops": None}])
        self.assertEqual(calls, 2)

    def test_read_aggregation_limiter_returns_503_without_running_work_when_busy(self) -> None:
        calls = 0
        limiter = getattr(api, "read_aggregation_limiter", None)
        self.assertIsNotNone(limiter, "read_aggregation_limiter is required")
        release = threading.Event()
        started = threading.Barrier(3, timeout=3)

        def hold_slot(*_args, **_kwargs) -> dict[str, object]:  # type: ignore[no-untyped-def]
            started.wait()
            release.wait(3)
            return {"ok": True}

        def fake_dashboard_status(*, daily) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"call": calls}

        with (
            patch.object(limiter, "acquire_timeout_seconds", 0.01),
            patch.object(api.task_center, "get_runtime_metrics", side_effect=hold_slot),
            patch.object(api.task_center, "get_dashboard_status", side_effect=fake_dashboard_status),
            TestClient(api.app, raise_server_exceptions=False) as client,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            headers = auth_headers(client)
            active = [pool.submit(client.get, "/metrics/runtime", headers=headers) for _ in range(2)]
            try:
                started.wait()
                response = client.get("/dashboard/status", headers=headers)
            finally:
                release.set()
            for request in active:
                completed = request.result(timeout=3)
                self.assertEqual(completed.status_code, 200, completed.text)

        self.assertEqual(response.status_code, 503, response.text)
        self.assertIn("backend busy; retry later", response.text)
        self.assertEqual(calls, 0)

    def test_scheduler_preview_is_not_cached(self) -> None:
        calls = 0

        def fake_preview_scheduler() -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"ok": True, "call": calls}

        with patch.object(api.task_center, "preview_scheduler", side_effect=fake_preview_scheduler):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                first = client.get("/dashboard/scheduler-preview", headers=headers)
                second = client.get("/dashboard/scheduler-preview", headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json(), {"ok": True, "call": 1})
        self.assertEqual(second.json(), {"ok": True, "call": 2})
        self.assertEqual(calls, 2)


class AsyncReadSnapshotCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_detection_write_completion_invalidates_on_event_loop(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            written = asyncio.Event()
            store.on_detection_event_written = written.set
            store.record_detection_event(
                core_id="default", node_id=1, node_key="default:1", screenshot_name=None,
                previous_screenshot_name=None, result="skipped", matched_rule_id=None,
                matched_action=None, warning_before=None, warning_after=None, need_quit=False,
                need_reboot=False, need_click=None, skipped_reason="invalid_frame",
            )
            self.assertTrue(await asyncio.to_thread(store.flush_pending_writes, 2.0))
            await asyncio.wait_for(written.wait(), 1.0)

    async def test_daily_singleflight_and_response_mutations_are_isolated(self):
        node = dict(core_id="default", node_id=1, daily_metrics={"reboot_count": 2}, attention_reasons=["a"],
                    run_active_task_results={"a": {"done": False}})
        with (
            patch.object(api, "read_snapshot_cache", api.ReadSnapshotCache(60)),
            patch.object(api.task_center.metrics, "get_daily", return_value={}) as daily,
            patch.object(api.task_center, "get_dashboard_status", return_value={"nodes": [node], "summary": {"x": 1}}) as build,
            patch.object(api.task_center, "list_nodes", return_value=[node, {**node, "config_tombstone": True}]),
        ):
            first, second = await asyncio.gather(api.dashboard_status(), api.list_nodes())
            self.assertEqual((len(first["nodes"]), len(second["nodes"])), (1, 2))
            first["summary"]["x"] = 0
            for result in (first, second):
                card = result["nodes"][0]
                card["daily_metrics"]["reboot_count"] = 9
                card["attention_reasons"].clear()
                card["run_active_task_results"]["a"]["done"] = True
            updated = await api.dashboard_status()
            self.assertEqual(updated["summary"]["x"], 1)
            for result in (updated, await api.list_nodes()):
                card = result["nodes"][0]
                self.assertEqual(card["daily_metrics"]["reboot_count"], 2)
                self.assertEqual(card["attention_reasons"], ["a"])
                self.assertFalse(card["run_active_task_results"]["a"]["done"])
            daily.assert_called_once()
            build.assert_called_once()

    async def test_read_crossing_invalidation_cannot_replace_new_snapshot(self) -> None:
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        cases = (
            (api.dashboard_status, "get_dashboard_status", lambda response: response["value"]),
            (api.list_nodes, "list_nodes", lambda response: response["nodes"][0]["value"]),
        )
        for endpoint, builder, response_value in cases:
            with self.subTest(builder=builder):
                pending = asyncio.Event()
                release = threading.Event()
                reads = 0

                def read_daily():
                    nonlocal reads
                    self.assertNotEqual(threading.get_ident(), loop_thread)
                    reads += 1
                    if reads == 1:
                        loop.call_soon_threadsafe(pending.set)
                        self.assertTrue(release.wait(5))
                        return {"value": "old"}
                    return {"value": "new"}

                def serialize(*, daily):
                    self.assertEqual(threading.get_ident(), loop_thread)
                    return daily if builder == "get_dashboard_status" else [{"core_id": "default", "node_id": 1, **daily}]

                with (
                    patch.object(api, "read_snapshot_cache", api.ReadSnapshotCache(ttl_seconds=60)),
                    patch.object(api.task_center.metrics, "get_daily", side_effect=read_daily),
                    patch.object(api.task_center, builder, side_effect=serialize),
                ):
                    old = asyncio.create_task(endpoint())
                    try:
                        await asyncio.wait_for(pending.wait(), timeout=3)
                        api._invalidate_read_snapshot_cache()
                        self.assertEqual(response_value(await endpoint()), "new")
                    finally:
                        release.set()
                        old_response = await old
                    self.assertEqual(response_value(old_response), "old")
                    self.assertEqual(response_value(await endpoint()), "new")
                    self.assertEqual(reads, 2)


if __name__ == "__main__":
    unittest.main()
