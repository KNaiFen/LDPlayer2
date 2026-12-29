from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from backend.timeline_queries import _stuck_preview_node_key_from_event, _stuck_preview_node_ref
from ldplayer2_core.config import Mode, NodeConfig, parse_config
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.remote_commands import PreviewHistoryStore, RemoteCommandAPI, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import RunPlan, TaskCenter
from tests.helpers import FakeCommands, auth_headers, fast_node_sleep, make_config, preview_jpeg, today_at_noon


class OperationalDashboardApiTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        self._preview_wakeup_at = api.preview_worker_state.get("last_wakeup_at")
        self._preview_wakeup_reason = api.preview_worker_state.get("last_wakeup_reason")
        api.preview_worker_state["last_wakeup_at"] = None
        api.preview_worker_state["last_wakeup_reason"] = None
        reset = getattr(api, "_reset_event_store_health", None)
        if reset is not None:
            reset()

    def tearDown(self) -> None:
        api.preview_worker_state["last_wakeup_at"] = self._preview_wakeup_at
        api.preview_worker_state["last_wakeup_reason"] = self._preview_wakeup_reason

    def test_stuck_preview_node_ref_accepts_zero_and_rejects_invalid_ids(self) -> None:
        zero_event = {"core_id": "default", "node_id": 0}
        self.assertEqual(_stuck_preview_node_ref(zero_event), ("default", 0))
        self.assertEqual(_stuck_preview_node_key_from_event(zero_event), "default:0")

        for event in (
            {"core_id": "default"},
            {"core_id": "default", "node_id": None},
            {"core_id": "default", "node_id": ""},
            {"core_id": "default", "node_id": True},
            {"core_id": "default", "node_id": -1},
            {"core_id": "default", "node_id": 1.5},
        ):
            with self.subTest(event=event):
                self.assertIsNone(_stuck_preview_node_ref(event))
                self.assertEqual(_stuck_preview_node_key_from_event(event), "")

    def test_dashboard_exposes_the_configured_console_poll_interval(self) -> None:
        api._invalidate_read_snapshot_cache()
        self.addCleanup(api._invalidate_read_snapshot_cache)
        configured = replace(
            api.config,
            console=replace(api.config.console, poll_interval_seconds=17),
        )
        with patch.object(api.task_center, "get_dashboard_status", return_value={"ok": True}):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                with patch.object(api, "config", configured):
                    response = client.get("/dashboard/status", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["poll_interval_seconds"], 17)

    def test_dashboard_include_nodes_false_preserves_summary(self) -> None:
        api._invalidate_read_snapshot_cache()
        self.addCleanup(api._invalidate_read_snapshot_cache)
        with patch.object(api.task_center, "get_dashboard_status", return_value={
            "nodes": [{"core_id": "default", "node_id": 1, "daily_metrics": {"total_runs": 2}}],
            "summary": {"running": 1},
        }):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                full = client.get("/dashboard/status", headers=headers)
                light = client.get("/dashboard/status?include_nodes=false", headers=headers)
        self.assertEqual(full.status_code, 200, full.text)
        self.assertEqual(light.status_code, 200, light.text)
        self.assertEqual(len(full.json()["nodes"]), 1)
        self.assertEqual(light.json()["nodes"], [])
        self.assertEqual({key: value for key, value in full.json().items() if key != "nodes"},
                         {key: value for key, value in light.json().items() if key != "nodes"})

    def test_stuck_preview_summary_is_cached_and_event_write_invalidates_it(self) -> None:
        api._invalidate_read_snapshot_cache()
        self.addCleanup(api._invalidate_read_snapshot_cache)
        calls = 0

        def build(*_args):
            nonlocal calls
            calls += 1
            return {"summary_only": True, "total_events": calls}

        with patch.object(api, "_stuck_preview_dashboard_response", side_effect=build):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                path = "/dashboard/stuck-previews?summary=true&day=2026-12-28"
                first = client.get(path, headers=headers)
                second = client.get(path, headers=headers)
                second.json()["total_events"] = 999
                third = client.get(path, headers=headers)
                api._event_store_write_succeeded()
                fourth = client.get(path, headers=headers)
        self.assertEqual([item.status_code for item in (first, second, third, fourth)], [200] * 4)
        self.assertEqual(calls, 2)
        self.assertEqual([first.json()["total_events"], third.json()["total_events"],
                          fourth.json()["total_events"]], [1, 1, 2])

    def test_selective_gzip_compresses_complete_json_only(self) -> None:
        async def invoke(scope_type="http", path="/dashboard/status", status=200, content_type=b"application/json",
                         body=b"x" * 2048, extra_headers=(), chunks=None, other_message=None):
            output = []

            async def app(_scope, _receive, send):
                await send({"type": f"{scope_type}.response.start", "status": status,
                            "headers": [(b"content-type", content_type), *extra_headers]})
                if not other_message or other_message["type"] != "http.response.pathsend":
                    values = chunks if chunks is not None else [body]
                    for index, part in enumerate(values):
                        await send({"type": f"{scope_type}.response.body", "body": part,
                                    "more_body": index < len(values) - 1})
                if other_message is not None:
                    await send(other_message)

            async def receive():
                return {"type": f"{scope_type}.request"}

            async def send(message):
                output.append(message)

            scope = {"type": scope_type, "path": path,
                     "headers": [(b"accept-encoding", b"gzip")]}
            await api.SelectiveGZipMiddleware(app)(scope, receive, send)
            return output

        import gzip
        json_body = b'{"nodes":[' + b",".join(
            b'{"name":"LDPlayer node","state":"running","core_id":"default"}' for _ in range(32)
        ) + b']}'
        compressed = asyncio.run(invoke(body=json_body))
        start = compressed[0]
        compressed_body = compressed[1]["body"]
        self.assertEqual(dict(start["headers"])[b"content-encoding"], b"gzip")
        self.assertEqual(gzip.decompress(compressed_body), json_body)
        self.assertLessEqual(len(compressed_body), len(json_body) * 0.75)
        self.assertEqual(int(dict(start["headers"])[b"content-length"]), len(compressed_body))
        self.assertIn(b"accept-encoding", dict(start["headers"])[b"vary"].lower())

        image = asyncio.run(invoke(content_type=b"image/jpeg"))
        png_image = asyncio.run(invoke(content_type=b"image/png"))
        artifact = asyncio.run(invoke(path="/ops/artifacts/abc", content_type=b"text/plain",
                                      extra_headers=((b"content-disposition", b"attachment"),)))
        streamed = asyncio.run(invoke(chunks=[b"x" * 1024, b"y" * 1024]))
        empty = asyncio.run(invoke(status=204))
        file_pathsend = asyncio.run(invoke(
            content_type=b"application/json",
            other_message={"type": "http.response.pathsend", "path": "fixture"},
        ))
        websocket = asyncio.run(invoke(scope_type="websocket"))
        for response in (image, png_image, artifact, streamed, empty, file_pathsend, websocket):
            self.assertNotIn(b"content-encoding", {
                key.lower() for key, _ in response[0].get("headers", [])
            })
        self.assertEqual(len(streamed), 3)
        self.assertEqual(file_pathsend[-1]["type"], "http.response.pathsend")

    def test_app_compresses_real_dashboard_json_through_auth_middleware(self) -> None:
        api._invalidate_read_snapshot_cache()
        self.addCleanup(api._invalidate_read_snapshot_cache)
        payload = {
            "nodes": [
                {"core_id": "default", "node_id": idx, "name": f"node-{idx}", "status": "running"}
                for idx in range(1, 33)
            ],
            "summary": {"running": 32},
        }
        with patch.object(api.task_center, "get_dashboard_status", return_value=payload):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                compressed = client.get("/dashboard/status", headers={**headers, "Accept-Encoding": "gzip"})
                plain = client.get("/dashboard/status", headers={**headers, "Accept-Encoding": "identity"})
        self.assertEqual(compressed.status_code, 200, compressed.text)
        self.assertEqual(compressed.headers.get("content-encoding"), "gzip")
        self.assertIn("accept-encoding", compressed.headers.get("vary", "").lower())
        self.assertEqual(compressed.json(), plain.json())
        self.assertNotIn("content-encoding", plain.headers)
        self.assertIn("accept-encoding", plain.headers.get("vary", "").lower())

    def test_action_impact_warns_manual_quit_may_be_relaunched(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            window = task_center.get_active_window(today_at_noon())
            self.assertIsNotNone(window)
            assert window is not None
            task_center.lifecycle_state = "running"
            task_center.current_windows = (window,)
            task_center.current_window = window
            task_center.current_window_keys = (window.key,)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp()

            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/cores/default/nodes/1/action-impact?action=quit",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["action"], "quit")
        self.assertEqual(body["node_key"], "default:1")
        self.assertEqual(body["likely_after_action"], "may_be_relaunched")
        self.assertTrue(body["will_scheduler_reconsider"])
        self.assertTrue(any("重新启动" in item["message"] for item in body["warnings"]))

    def test_action_impact_warns_manual_launch_outside_window_may_be_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.lifecycle_state = "running"
            task_center.current_windows = ()
            task_center.current_window = None
            task_center.current_window_keys = ()

            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/cores/default/nodes/1/action-impact?action=launch",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["likely_after_action"], "may_be_stopped")
        self.assertTrue(any("退出" in item["message"] for item in body["warnings"]))

    def test_scheduler_preview_does_not_mutate_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            window = task_center.get_active_window(today_at_noon())
            self.assertIsNotNone(window)
            assert window is not None
            task_center.lifecycle_state = "running"
            task_center.current_windows = (window,)
            task_center.current_window = window
            task_center.current_window_keys = (window.key,)
            task_center.current_times = 7
            task_center.group_current_times = {"main": 3}
            task_center.window_node_attempts = {window.key: {"default:1": 1}}
            task_center.launch_queue = ["default:2"]
            before_attempts = copy.deepcopy(task_center.window_node_attempts)

            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get("/dashboard/scheduler-preview", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["scenario"], "current")
        self.assertIn("active_windows", body)
        self.assertIn("launch_queue", body)
        self.assertIn("blocked_nodes", body)
        self.assertEqual(task_center.current_times, 7)
        self.assertEqual(task_center.group_current_times, {"main": 3})
        self.assertEqual(task_center.window_node_attempts, before_attempts)
        self.assertEqual(task_center.launch_queue, ["default:2"])

    def test_stuck_preview_dashboard_groups_today_reboot_events_by_node_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            today = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            node_two_time = today + timedelta(minutes=5)
            node_one_time = today + timedelta(minutes=10)
            try:
                asyncio.run(api.core_registry.save_preview("default", 2, preview_jpeg(60), captured_at=node_two_time, event_preview=True))
                asyncio.run(api.core_registry.save_preview("default", 1, preview_jpeg(90), captured_at=node_one_time, event_preview=True))
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=2,
                    node_key="default:2",
                    screenshot_name="default_2_stuck",
                    previous_screenshot_name="default_2_prev",
                    result="reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="reboot",
                    warning_before=1,
                    warning_after=0,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={
                        "captured_at": node_two_time.isoformat(),
                        "preview_publish": {"uploaded": True, "captured_at": node_two_time.isoformat()},
                        "run_context": {"state": "running", "plan_name": "常规循环计划", "mode_id": "Run_PIG", "cycle": 3},
                    },
                    when=node_two_time,
                )
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=1,
                    node_key="default:1",
                    screenshot_name="default_1_stuck",
                    previous_screenshot_name="default_1_prev",
                    result="threshold_reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="warn",
                    warning_before=2,
                    warning_after=3,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={
                        "captured_at": node_one_time.isoformat(),
                        "preview_publish": {"uploaded": True, "captured_at": node_one_time.isoformat()},
                        "run_context": {"state": "rebooting", "plan_name": "常规循环计划", "mode_id": "Run_PIG", "cycle": 2},
                    },
                    when=node_one_time,
                )
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=1,
                    node_key="default:1",
                    screenshot_name="default_1_warned",
                    previous_screenshot_name="default_1_prev",
                    result="warned",
                    matched_rule_id="stuck_rule",
                    matched_action="warn",
                    warning_before=1,
                    warning_after=2,
                    need_quit=False,
                    need_reboot=False,
                    need_click=None,
                    skipped_reason=None,
                    details={},
                    when=today + timedelta(minutes=15),
                )
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=3,
                    node_key="default:3",
                    screenshot_name="default_3_yesterday",
                    previous_screenshot_name="default_3_prev",
                    result="reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="reboot",
                    warning_before=1,
                    warning_after=0,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={},
                    when=today - timedelta(days=1),
                )
                with patch.object(api, "task_center", task_center):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/stuck-previews", headers=headers)
            finally:
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["total_events"], 2)
        self.assertEqual(body["preview_count"], 2)
        self.assertEqual([node["node_key"] for node in body["nodes"]], ["default:1", "default:2"])
        first_event = body["nodes"][0]["events"][0]
        self.assertEqual(first_event["cycle"], 2)
        self.assertEqual(first_event["execution_state"], "rebooting")
        self.assertIsNotNone(first_event["image_id"])
        second_event = body["nodes"][1]["events"][0]
        self.assertEqual(second_event["cycle"], 3)
        self.assertEqual(second_event["execution_state"], "running")
        self.assertIsNotNone(second_event["image_id"])
    def test_stuck_preview_dashboard_filters_custom_day_range(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            today = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            yesterday = today - timedelta(days=1)
            older = today - timedelta(days=4)
            for node_id, when in ((1, today), (2, yesterday), (3, older)):
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=node_id,
                    node_key=f"default:{node_id}",
                    screenshot_name=f"default_{node_id}_stuck",
                    previous_screenshot_name=f"default_{node_id}_prev",
                    result="reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="reboot",
                    warning_before=1,
                    warning_after=0,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={},
                    when=when,
                )

            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/dashboard/stuck-previews",
                        params={"start_day": yesterday.date().isoformat(), "end_day": today.date().isoformat()},
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["start_day"], yesterday.date().isoformat())
        self.assertEqual(body["end_day"], today.date().isoformat())
        self.assertEqual(body["total_events"], 2)
        self.assertEqual([node["node_key"] for node in body["nodes"]], ["default:1", "default:2"])

    def test_stuck_preview_dashboard_details_are_cursor_paginated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            base_time = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            for offset in range(3):
                node_id = offset + 1
                when = base_time - timedelta(minutes=offset)
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=node_id,
                    node_key=f"default:{node_id}",
                    screenshot_name=f"default_{node_id}_stuck",
                    previous_screenshot_name=f"default_{node_id}_prev",
                    result="reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="reboot",
                    warning_before=1,
                    warning_after=0,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={"run_context": {"state": "running", "cycle": node_id}},
                    when=when,
                )
            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    first = client.get(
                        "/dashboard/stuck-previews",
                        params={"start_day": base_time.date().isoformat(), "end_day": base_time.date().isoformat(), "limit": 2},
                        headers=headers,
                    )
                    self.assertEqual(first.status_code, 200, first.text)
                    first_body = first.json()
                    second = client.get(
                        "/dashboard/stuck-previews",
                        params={
                            "start_day": base_time.date().isoformat(),
                            "end_day": base_time.date().isoformat(),
                            "limit": 2,
                            "cursor": first_body["next_cursor"],
                        },
                        headers=headers,
                    )

        self.assertEqual(second.status_code, 200, second.text)
        first_body = first.json()
        second_body = second.json()
        first_events = [event for node in first_body["nodes"] for event in node["events"]]
        second_events = [event for node in second_body["nodes"] for event in node["events"]]
        self.assertEqual(len(first_events), 2)
        self.assertEqual(len(second_events), 1)
        self.assertTrue(first_body["has_more"])
        self.assertIsNotNone(first_body["next_cursor"])
        self.assertFalse(second_body["has_more"])
        self.assertIsNone(second_body["next_cursor"])
        self.assertEqual(first_body["total_events"], 3)
        self.assertEqual(second_body["total_events"], 3)
        self.assertEqual([event["node_key"] for event in first_events + second_events], ["default:1", "default:2", "default:3"])

    def test_stuck_preview_dashboard_cursor_paginates_mixed_sources_at_same_time(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=20)
            base_time = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="default_1_stuck",
                previous_screenshot_name="default_1_prev",
                result="reboot",
                matched_rule_id="stuck_rule",
                matched_action="reboot",
                warning_before=1,
                warning_after=0,
                need_quit=False,
                need_reboot=True,
                need_click=None,
                skipped_reason=None,
                details={"run_context": {"state": "running", "cycle": 1}},
                when=base_time,
            )
            store.record(
                category="node",
                action="scheduler_timeout_stop",
                message="node default:2 timeout stop requested",
                severity="warning",
                core_id="default",
                node_id=2,
                node_key="default:2",
                payload={"source": "scheduler", "cycle": 2, "death_minutes": 40},
                when=base_time,
            )
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    first = client.get(
                        "/dashboard/stuck-previews",
                        params={"start_day": base_time.date().isoformat(), "end_day": base_time.date().isoformat(), "limit": 1},
                        headers=headers,
                    )
                    self.assertEqual(first.status_code, 200, first.text)
                    second = client.get(
                        "/dashboard/stuck-previews",
                        params={
                            "start_day": base_time.date().isoformat(),
                            "end_day": base_time.date().isoformat(),
                            "limit": 1,
                            "cursor": first.json()["next_cursor"],
                        },
                        headers=headers,
                    )

        self.assertEqual(second.status_code, 200, second.text)
        first_events = [event for node in first.json()["nodes"] for event in node["events"]]
        second_events = [event for node in second.json()["nodes"] for event in node["events"]]
        self.assertEqual([event["id"] for event in first_events + second_events], ["detection:1", "operational:1"])
        self.assertTrue(first.json()["has_more"])
        self.assertFalse(second.json()["has_more"])
        self.assertEqual(first.json()["total_events"], 2)
        self.assertEqual(second.json()["total_events"], 2)

    def test_stuck_preview_filters_before_limit_and_reports_range_wide_facets(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=20)
            base = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
            for offset, node_id, result in [(0, 2, "quit_success"), (1, 2, "reboot"), (2, 2, "reboot"), (3, 1, "reboot")]:
                task_center.metrics.record_detection_event(
                    core_id="default", node_id=node_id, node_key=f"default:{node_id}", screenshot_name=None,
                    previous_screenshot_name=None, result=result, matched_rule_id=None, matched_action=None,
                    warning_before=0, warning_after=0, need_quit=False, need_reboot=False, need_click=None,
                    skipped_reason=None, details={}, when=base + timedelta(minutes=offset),
                )
            for node_id, when in [(2, base), (2, base.replace(hour=0) + timedelta(days=1)), (99, base)]:
                store.record(
                    category="node", action="scheduler_timeout_stop", message="timeout", core_id="default",
                    node_id=node_id, node_key=f"default:{node_id}", when=when,
                )

            path = "/dashboard/stuck-previews"
            params = {"day": base.date().isoformat(), "node_key": "default:2", "limit": 1}
            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                filtered = {**params, "event_types": "timeout,stop_success"}
                first = client.get(path, params=filtered, headers=headers)
                self.assertEqual(first.status_code, 200, first.text)
                first_body = first.json()
                second = client.get(path, params={**filtered, "cursor": first_body["next_cursor"]}, headers=headers)
                self.assertEqual(second.status_code, 200, second.text)
                other = client.get(path, params={**params, "event_types": "other"}, headers=headers)
                invalid = client.get(path, params={**params, "event_types": "stuck,bad"}, headers=headers)
                missing_node = client.get(path, params={**params, "node_key": "default:99", "event_types": "timeout"}, headers=headers)

        second_body = second.json()
        self.assertEqual(first_body["total_events"], 2)
        self.assertEqual(second_body["total_events"], 2)
        self.assertEqual(first_body["event_type_counts"], {"stuck": 2, "timeout": 1, "stop_success": 1, "policy_stop": 0, "other": 0})
        self.assertEqual([(item["node_key"], item["event_count"]) for item in first_body["available_nodes"]], [("default:1", 1), ("default:2", 4)])
        self.assertEqual([page["nodes"][0]["events"][0]["event_type"] for page in [first_body, second_body]], ["stop_success", "timeout"])
        self.assertFalse(second_body["has_more"])
        self.assertIsNone(second_body.get("available_nodes"))
        for empty in (other, missing_node):
            self.assertEqual(empty.status_code, 200, empty.text)
            self.assertEqual(empty.json()["nodes"], [])
            self.assertEqual(empty.json()["total_events"], 0)
        self.assertEqual(invalid.status_code, 422)

    def test_stuck_preview_dashboard_summary_skips_preview_history_scan(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=20)
            today = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="default_1_stuck",
                previous_screenshot_name="default_1_prev",
                result="reboot",
                matched_rule_id="stuck_rule",
                matched_action="reboot",
                warning_before=1,
                warning_after=0,
                need_quit=False,
                need_reboot=True,
                need_click=None,
                skipped_reason=None,
                details={},
                when=today,
            )
            store.record(
                category="node",
                action="scheduler_timeout_stop",
                message="node default:2 timeout stop requested",
                severity="warning",
                core_id="default",
                node_id=2,
                node_key="default:2",
                payload={"source": "scheduler", "cycle": 2, "death_minutes": 40},
                when=today + timedelta(minutes=1),
            )
            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                patch.object(api.core_registry, "list_preview_history", return_value=[]) as list_preview_history,
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get("/dashboard/stuck-previews?summary=true", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["summary_only"])
        self.assertEqual(body["total_events"], 2)
        self.assertEqual(body["node_count"], 2)
        self.assertEqual(body["preview_count"], 0)
        self.assertEqual(body["nodes"], [])
        list_preview_history.assert_not_called()

    def test_stuck_preview_dashboard_uses_nearest_event_preview_from_batch_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            when = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="default_1_stuck",
                previous_screenshot_name="default_1_prev",
                result="reboot",
                matched_rule_id="stuck_rule",
                matched_action="reboot",
                warning_before=1,
                warning_after=0,
                need_quit=False,
                need_reboot=True,
                need_click=None,
                skipped_reason=None,
                details={"captured_at": when.isoformat()},
                when=when,
            )
            far_preview_item = {
                "id": "far-event-image",
                "captured_at": (when + timedelta(seconds=120)).isoformat(),
                "captured_at_ms": int((when + timedelta(seconds=120)).timestamp() * 1000),
                "size": 456,
                "event_preview": True,
            }
            near_preview_item = {
                "id": "nearby-event-image",
                "captured_at": (when + timedelta(seconds=5)).isoformat(),
                "captured_at_ms": int((when + timedelta(seconds=5)).timestamp() * 1000),
                "size": 123,
                "event_preview": True,
            }
            with (
                patch.object(api, "task_center", task_center),
                patch.object(
                    api.core_registry,
                    "list_event_preview_history_for_nodes_between",
                    return_value={("default", 1): [far_preview_item, near_preview_item]},
                ) as list_event_previews,
                patch.object(
                    api.core_registry,
                    "find_event_preview_history_item",
                    side_effect=AssertionError("per-event preview lookup should not be used"),
                ) as find_nearest,
                patch.object(api.core_registry, "list_event_preview_history", return_value=[]) as list_event_history,
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get("/dashboard/stuck-previews", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        event = response.json()["nodes"][0]["events"][0]
        self.assertEqual(event["image_id"], "nearby-event-image")
        list_event_previews.assert_called_once()
        find_nearest.assert_not_called()
        list_event_history.assert_not_called()

    def test_stuck_preview_dashboard_details_batches_event_preview_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            previous_preview_dir = api.core_registry.preview_dir
            previous_preview_history_store = api.core_registry.preview_history_store
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_history_store = PreviewHistoryStore(Path(temp_dir) / "preview_history.sqlite3")
            base_time = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            try:
                for node_id, captured_at in ((1, base_time), (2, base_time + timedelta(minutes=1))):
                    asyncio.run(
                        api.core_registry.save_preview(
                            "default",
                            node_id,
                            preview_jpeg(40 + node_id),
                            captured_at=captured_at,
                            event_preview=True,
                        )
                    )
                    task_center.metrics.record_detection_event(
                        core_id="default",
                        node_id=node_id,
                        node_key=f"default:{node_id}",
                        screenshot_name=f"default_{node_id}_stuck",
                        previous_screenshot_name=f"default_{node_id}_prev",
                        result="reboot",
                        matched_rule_id="stuck_rule",
                        matched_action="reboot",
                        warning_before=1,
                        warning_after=0,
                        need_quit=False,
                        need_reboot=True,
                        need_click=None,
                        skipped_reason=None,
                        details={
                            "captured_at": captured_at.isoformat(),
                            "run_context": {"state": "running", "cycle": node_id},
                        },
                        when=captured_at,
                    )
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(
                        api.core_registry,
                        "find_event_preview_history_item",
                        side_effect=AssertionError("per-event preview lookup should not be used"),
                    ) as find_single,
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get(
                            "/dashboard/stuck-previews",
                            params={"start_day": base_time.date().isoformat(), "end_day": base_time.date().isoformat()},
                            headers=headers,
                        )
            finally:
                api.core_registry.preview_dir = previous_preview_dir
                api.core_registry.preview_history_store = previous_preview_history_store

        self.assertEqual(response.status_code, 200, response.text)
        events = [event for node in response.json()["nodes"] for event in node["events"]]
        self.assertEqual(len(events), 2)
        self.assertTrue(all(event["image_id"] for event in events))
        find_single.assert_not_called()

    def test_stuck_preview_dashboard_details_batches_nearby_run_context_lookup(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=50)
            base_time = datetime(2026, 6, 1, 10, 30, 0)
            for node_id, captured_at in ((1, base_time), (2, base_time + timedelta(minutes=1))):
                store.record(
                    category="node",
                    action="scheduler_launch",
                    message=f"node default:{node_id} scheduled launch",
                    core_id="default",
                    node_id=node_id,
                    node_key=f"default:{node_id}",
                    payload={
                        "source": "scheduler",
                        "state": "running",
                        "current_action": "Run",
                        "plan_id": "main",
                        "plan_name": "常规循环计划",
                        "mode_id": "Run",
                        "mode_name": "运行",
                        "cycle": node_id,
                        "priority": "normal",
                        "death_minutes": 40,
                    },
                    when=captured_at - timedelta(seconds=30),
                )
                task_center.metrics.record_detection_event(
                    core_id="default",
                    node_id=node_id,
                    node_key=f"default:{node_id}",
                    screenshot_name=f"default_{node_id}_stuck",
                    previous_screenshot_name=f"default_{node_id}_prev",
                    result="reboot",
                    matched_rule_id="stuck_rule",
                    matched_action="reboot",
                    warning_before=1,
                    warning_after=0,
                    need_quit=False,
                    need_reboot=True,
                    need_click=None,
                    skipped_reason=None,
                    details={"captured_at": captured_at.isoformat()},
                    when=captured_at,
                )
            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                patch.object(store, "list", wraps=store.list) as list_events,
                patch.object(api.core_registry, "find_event_preview_history_item", return_value=None),
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/dashboard/stuck-previews",
                        params={"start_day": "2026-06-01", "end_day": "2026-06-01"},
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        events = [event for node in response.json()["nodes"] for event in node["events"]]
        self.assertEqual({event["cycle"] for event in events}, {1, 2})
        nearby_calls = [
            call
            for call in list_events.call_args_list
            if call.kwargs.get("core_id") is not None and call.kwargs.get("node_id") is not None
        ]
        self.assertEqual(nearby_calls, [])

    def test_stuck_preview_dashboard_rejects_invalid_day_range(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/dashboard/stuck-previews?start_day=2026-06-02&end_day=2026-06-01",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 422, response.text)

    def test_stuck_preview_dashboard_includes_timeout_event_types(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=20)
            now = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0)
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="default_1_stuck",
                previous_screenshot_name="default_1_prev",
                result="reboot",
                matched_rule_id="stuck_rule",
                matched_action="reboot",
                warning_before=1,
                warning_after=0,
                need_quit=False,
                need_reboot=True,
                need_click=None,
                skipped_reason=None,
                details={},
                when=now,
            )
            store.record(
                category="node",
                action="scheduler_timeout_stop",
                message="node default:2 timeout stop requested",
                severity="warning",
                core_id="default",
                node_id=2,
                node_key="default:2",
                payload={"source": "scheduler", "plan_id": "main", "mode_id": "Run", "cycle": 2, "death_minutes": 40},
                when=now + timedelta(minutes=1),
            )
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get("/dashboard/stuck-previews", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        events = [event for node in response.json()["nodes"] for event in node["events"]]
        event_types = {event["event_type"] for event in events}
        self.assertIn("stuck", event_types)
        self.assertIn("timeout", event_types)
        timeout_event = next(event for event in events if event["event_type"] == "timeout")
        self.assertEqual(timeout_event["label"], "超时停止")
        self.assertEqual(timeout_event["cycle"], 2)

    def test_preview_health_reports_not_running_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:2"].status = True
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                    patch.object(api.remote_commands, "capture_preview", return_value={"ok": True}),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        states = {item["node_key"]: item["state"] for item in response.json()["nodes"]}
        self.assertEqual(states["default:1"], "not_running")
        self.assertEqual(states["default:2"], "missing")

    def test_preview_health_includes_worker_status(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            response = client.get("/dashboard/preview-health", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        worker = body["worker"]
        for key in (
            "running",
            "last_round_started_at",
            "last_round_finished_at",
            "next_round_after",
            "last_wakeup_at",
            "last_wakeup_reason",
            "last_error",
            "last_round_running_nodes",
            "last_round_requested",
            "last_round_skipped_offline",
        ):
            self.assertIn(key, worker)
        index = body["preview_history_index"]
        for key in (
            "running",
            "state",
            "indexed_items",
            "scanned_nodes",
            "total_nodes",
            "updated_at",
            "last_error",
        ):
            self.assertIn(key, index)

    def test_preview_history_index_worker_uses_batched_rebuild_until_completed(self) -> None:
        batch_results = [
            {
                "state": "running",
                "indexed_items": 2,
                "scanned_nodes": 0,
                "total_nodes": 1,
                "cursor_core_id": "default",
                "cursor_node_id": 1,
                "cursor_image_id": "20260601T103001000000-b2222222",
                "updated_at": datetime.now().isoformat(),
                "last_error": None,
            },
            {
                "state": "completed",
                "indexed_items": 3,
                "scanned_nodes": 1,
                "total_nodes": 1,
                "cursor_core_id": None,
                "cursor_node_id": None,
                "cursor_image_id": None,
                "updated_at": datetime.now().isoformat(),
                "last_error": None,
            },
        ]

        async def fake_to_thread(func, *args, **kwargs):  # type: ignore[no-untyped-def]
            return func(*args, **kwargs)

        with (
            patch("backend.api.asyncio.to_thread", side_effect=fake_to_thread),
            patch("backend.api.asyncio.sleep", new=AsyncMock()) as sleep,
            patch.object(
                api.core_registry,
                "rebuild_preview_history_index_from_disk",
                side_effect=AssertionError("full rebuild should not be used"),
            ) as full_rebuild,
            patch.object(api.core_registry, "rebuild_preview_history_index_batch", side_effect=batch_results) as rebuild_batch,
        ):
            asyncio.run(api._rebuild_preview_history_index_once())

        full_rebuild.assert_not_called()
        self.assertEqual(rebuild_batch.call_count, 2)
        sleep.assert_awaited()

    def test_viewer_and_lifecycle_routes_wake_preview_worker(self) -> None:
        async def fake_launch(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"ok": True}

        with (
            patch.object(api, "last_viewer_seen", None),
            patch.object(api, "_wake_preview_worker", create=True) as wake,
            patch.object(api.task_center, "start", AsyncMock()),
            patch.object(api.task_center, "resume", AsyncMock()),
            patch.object(api.task_center, "launch_node", side_effect=fake_launch),
        ):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                viewer = client.post("/viewer/ping", headers=headers)
                start = client.post("/task-center/start", headers=headers)
                resume = client.post("/task-center/resume", headers=headers)
                launch = client.post("/cores/default/nodes/1/launch", headers=headers, json={})

        self.assertEqual(viewer.status_code, 200, viewer.text)
        self.assertEqual(start.status_code, 200, start.text)
        self.assertEqual(resume.status_code, 200, resume.text)
        self.assertEqual(launch.status_code, 200, launch.text)
        wake.assert_any_call("viewer_ping")
        wake.assert_any_call("task_center_start")
        wake.assert_any_call("task_center_resume")
        wake.assert_any_call("manual_launch")

    def test_repeated_viewer_ping_only_wakes_preview_worker_once_while_active(self) -> None:
        with (
            patch.object(api, "last_viewer_seen", None),
            patch.object(api, "_wake_preview_worker") as wake,
        ):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                first = client.post("/viewer/ping", headers=headers)
                second = client.post("/viewer/ping", headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        wake.assert_called_once_with("viewer_ping")

    def test_events_endpoint_filters_and_limits_results(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=10)
            store.record(
                category="core",
                action="connect",
                message="core default connected",
                severity="info",
                core_id="default",
            )
            store.record(
                category="preview",
                action="error",
                message="preview failed",
                severity="warning",
                core_id="default",
                node_id=2,
                node_key="default:2",
            )
            with patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/dashboard/events?category=preview&limit=1",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["events"]), 1)
        self.assertEqual(body["events"][0]["category"], "preview")
        self.assertEqual(body["events"][0]["node_key"], "default:2")

    def test_events_endpoint_filters_by_time_range(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=10)
            store.record(
                category="task_center",
                action="before",
                message="before range",
                when=datetime(2026, 6, 1, 8, 0),
            )
            store.record(
                category="task_center",
                action="inside",
                message="inside range",
                when=datetime(2026, 6, 1, 12, 30),
            )
            store.record(
                category="task_center",
                action="after",
                message="after range",
                when=datetime(2026, 6, 1, 18, 0),
            )
            with patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        "/dashboard/events?start_at=2026-06-01T12:00:00&end_at=2026-06-01T13:00:00&limit=500",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual([event["action"] for event in body["events"]], ["inside"])
        self.assertEqual(body["limit"], 500)
        self.assertEqual(body["start_at"], "2026-06-01T12:00:00")
        self.assertEqual(body["end_at"], "2026-06-01T13:00:00")

    def test_detection_timeline_keeps_first_invalid_frame_and_legacy_events(self):
        significant = api._timeline_queries()._is_significant_detection_event
        event = {"result": "skipped", "skipped_reason": "invalid_screenshot"}
        self.assertTrue(significant(event))
        for failures in (1, 2, 3):
            self.assertEqual(significant({**event, "details": {"inspection_failures": failures}}), failures == 1)

    def test_dashboard_excludes_only_routine_preview_before_pagination_and_count(self):
        with tempfile.TemporaryDirectory() as folder:
            store = api.OperationalEventStore(Path(folder) / "events.sqlite")
            for category, action in (("node", "error"), ("preview", "index_rebuilt"),
                                     ("preview", "error"), ("preview", "recovered")):
                store.record(category=category, action=action, message=action)
            with patch.object(api, "operational_events", store):
                first = asyncio.run(api.dashboard_events(limit=1, exclude_routine_preview=True))
                second = asyncio.run(api.dashboard_events(limit=1, cursor=first["next_cursor"], exclude_routine_preview=True))
                history = asyncio.run(api.dashboard_events())
        self.assertEqual(first["events"][0]["action"], "index_rebuilt")
        self.assertEqual(second["events"][0]["category"], "node")
        self.assertEqual((first["total_count"], second["total_count"], history["total_count"]), (2, 2, 4))
        self.assertFalse(second["has_more"])

    def test_events_cursor_probes_past_max_page_and_breaks_timestamp_ties(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=1500)
            when = datetime(2026, 6, 1, 12, 30, 0, 123456)
            for index in range(1001):
                store.record(category="preview", action="warning", message=str(index), severity="warning", when=when)
            store.record(category="preview", action="ok", message="outside filter", severity="info", when=when)
            with patch.object(api, "operational_events", store), TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                params = {"category": "preview", "severity": "warning", "limit": 1000}
                first = client.get("/dashboard/events", params=params, headers=headers)
                self.assertEqual(first.status_code, 200, first.text)
                first_body = first.json()
                self.assertEqual(first_body["limit"], 1000)
                self.assertTrue(first_body["has_more"])
                second = client.get("/dashboard/events", params={**params, "cursor": first_body["next_cursor"]}, headers=headers)
                self.assertEqual(second.status_code, 200, second.text)
                invalid = client.get("/dashboard/events", params={"cursor": "bad!"}, headers=headers)

        second_body = second.json()
        self.assertEqual(first_body["total_count"], 1001)
        self.assertEqual(second_body["total_count"], 1001)
        self.assertEqual([event["id"] for event in first_body["events"] + second_body["events"]], list(range(1001, 0, -1)))
        self.assertFalse(second_body["has_more"])
        self.assertIsNone(second_body["next_cursor"])
        self.assertEqual(invalid.status_code, 422)

    def test_node_events_endpoint_merges_lifecycle_and_key_detection_events(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "events.sqlite3", retention=50)
            detection_time = datetime(2026, 5, 31, 12, 0, 0)
            store.record(
                category="node",
                action="scheduler_launch",
                message="node default:1 scheduled launch",
                core_id="default",
                node_id=1,
                node_key="default:1",
                payload={"source": "scheduler", "plan_id": "main", "mode_id": "Run", "cycle": 1},
            )
            store.record(
                category="node",
                action="scheduler_launch",
                message="node default:1 old scheduled launch",
                core_id="default",
                node_id=1,
                node_key="default:1",
                payload={"source": "scheduler", "plan_id": "main", "mode_id": "Run", "cycle": 0},
                when=detection_time - timedelta(hours=1),
            )
            store.record(
                category="node",
                action="scheduler_reboot",
                message="node default:1 scheduled reboot",
                severity="warning",
                core_id="default",
                node_id=1,
                node_key="default:1",
                payload={"source": "scheduler", "plan_id": "main", "mode_id": "Run", "cycle": 1},
                when=detection_time + timedelta(seconds=30),
            )
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="1_100",
                previous_screenshot_name="1_50",
                result="threshold_reboot",
                matched_rule_id="stable_unknown",
                matched_action="warn",
                warning_before=0,
                warning_after=0,
                need_quit=False,
                need_reboot=True,
                need_click=None,
                skipped_reason=None,
                details={
                    "inspection_status": "matched",
                    "captured_at": detection_time.isoformat(),
                    "preview_publish": {
                        "uploaded": True,
                        "screenshot_name": "1_100",
                        "captured_at": detection_time.isoformat(),
                    },
                },
                when=detection_time,
            )
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="1_120",
                previous_screenshot_name="1_100",
                result="no_match",
                matched_rule_id=None,
                matched_action=None,
                warning_before=0,
                warning_after=0,
                need_quit=False,
                need_reboot=False,
                need_click=None,
                skipped_reason=None,
                details={"inspection_status": "no_match"},
            )
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    anon = client.get("/cores/default/nodes/1/events")
                    headers = auth_headers(client)
                    response = client.get("/cores/default/nodes/1/events?limit=200", headers=headers)
                    page = client.get(
                        f"/cores/default/nodes/1/events?limit=1&before={(detection_time + timedelta(seconds=1)).isoformat()}",
                        headers=headers,
                    )
                    missing = client.get("/cores/default/nodes/999/events", headers=headers)

        self.assertEqual(anon.status_code, 401, anon.text)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(missing.status_code, 404, missing.text)
        body = response.json()
        self.assertEqual(body["limit"], 200)
        self.assertEqual(body["node_key"], "default:1")
        kinds = {event["kind"] for event in body["events"]}
        self.assertIn("launch", kinds)
        self.assertIn("detection_reboot", kinds)
        self.assertNotIn("no_match", kinds)
        launch = next(event for event in body["events"] if event["kind"] == "launch")
        self.assertEqual(launch["source"], "scheduler")
        self.assertEqual(launch["timeline_kind"], "launch")
        self.assertEqual(launch["payload"]["plan_id"], "main")
        reboot = next(event for event in body["events"] if event["kind"] == "reboot")
        self.assertEqual(reboot["timeline_kind"], "reboot")
        self.assertEqual(reboot["payload"]["screenshot_name"], "1_100")
        self.assertEqual(reboot["payload"]["screenshot_captured_at"], detection_time.isoformat())
        page_body = page.json()
        self.assertTrue(page_body["has_more"])
        self.assertEqual(page_body["next_before"], detection_time.isoformat())
        self.assertEqual(len(page_body["events"]), 1)
        self.assertEqual(page_body["events"][0]["id"], "detection:1")
        self.assertTrue(reboot["payload"]["preview_uploaded"])
        detection_reboot = next(event for event in body["events"] if event["kind"] == "detection_reboot")
        self.assertIsNone(detection_reboot["timeline_kind"])
        self.assertEqual(detection_reboot["payload"]["screenshot_name"], "1_100")

    def test_node_events_cursor_keeps_timestamp_ties_and_searches_past_regular_inspections(self) -> None:
        from ldplayer2_core.operational_events import OperationalEventStore

        with tempfile.TemporaryDirectory() as root:
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(root) / "events.sqlite3")
            tied = datetime.now() - timedelta(minutes=10)

            def detection(result, *, when=tied, skip=None, status="no_match"):
                center.metrics.record_detection_event(
                    core_id="default", node_id=1, node_key="default:1", screenshot_name="first",
                    previous_screenshot_name="previous", result=result, matched_rule_id=None, matched_action=None,
                    warning_before=0, warning_after=0, need_quit=False, need_reboot=False, need_click=None,
                    skipped_reason=skip, details={"inspection_status": status}, when=when,
                )

            detection("reboot")
            detection("skipped", skip="not_moved")
            detection("no_match", status="InspectionError")
            for _ in range(270):
                detection("no_match", when=tied + timedelta(seconds=1))
            for action in ("scheduler_reboot", "scheduler_launch"):
                store.record(category="node", action=action, message=action, core_id="default", node_id=1, when=tied)

            with patch.object(api, "task_center", center), patch.object(api, "operational_events", store):
                client = TestClient(api.app)
                headers = auth_headers(client)
                new_path, legacy_path = "/cores/default/nodes/1/events", "/nodes/1/events"
                response = client.get(new_path, params={"limit": 2}, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                first = response.json()
                self.assertEqual([item["id"] for item in first["events"]], ["detection:3", "detection:2"])
                self.assertTrue(first["has_more"])
                self.assertEqual(first["next_before"], tied.isoformat())
                second = client.get(legacy_path, params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers).json()
                self.assertEqual([item["id"] for item in second["events"]], ["detection:1", "operational:2"])
                self.assertIsNone(second["events"][0]["timeline_kind"])
                self.assertTrue(second["has_more"])
                third = client.get(new_path, params={"limit": 2, "cursor": second["next_cursor"]}, headers=headers).json()
                self.assertEqual([item["id"] for item in third["events"]], ["operational:1"])
                self.assertEqual(third["events"][0]["payload"]["screenshot_name"], "first")
                self.assertFalse(third["has_more"])
                self.assertIsNone(third["next_cursor"])
                for invalid in ("", "not!a!cursor", api._stuck_preview_encode_cursor("invalid", {"id": 1, "created_at": tied.isoformat()})):
                    self.assertEqual(client.get(new_path, params={"cursor": invalid}, headers=headers).status_code, 422)


class TaskCenterOperationalEventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(fast_node_sleep())

    async def test_scheduler_lifecycle_records_node_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            task_center = TaskCenter(commands=commands, config=config)
            events: list[dict[str, object]] = []
            task_center.set_operational_event_recorder(lambda **event: events.append(event))
            node = task_center.nodes["default:1"]
            plan = RunPlan(
                plan_id="main",
                plan_name="Main",
                mode_id="Run",
                cycle=1,
                priority="normal",
                require_success=True,
                death_minutes=60,
            )
            await task_center._run_node(node, datetime.now() + timedelta(minutes=60), plan=plan)
            node.need_quit = True
            await task_center._quit_node(node, Mode.Quit_Good, event_source="scheduler", reason="detection_quit_success")

            await task_center._run_node(node, datetime.now() + timedelta(minutes=60), plan=plan)
            await task_center._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")

            await task_center._run_node(node, datetime.now() + timedelta(minutes=60), plan=plan)
            await task_center._reboot_node(node, Mode.ReBoot, event_source="scheduler", reason="detection_reboot")
            await asyncio.to_thread(flush_sqlite_background_writes)

        actions = [str(event["action"]) for event in events]
        self.assertIn("scheduler_launch", actions)
        self.assertIn("scheduler_stop_success", actions)
        self.assertIn("scheduler_timeout_stop", actions)
        self.assertIn("scheduler_reboot", actions)
        launch_event = next(event for event in events if event["action"] == "scheduler_launch")
        self.assertEqual(launch_event["core_id"], "default")
        self.assertEqual(launch_event["node_id"], 1)
        self.assertEqual(launch_event["payload"]["plan_id"], "main")
        self.assertEqual(launch_event["payload"]["mode_id"], "Run")
        self.assertEqual(launch_event["payload"]["cycle"], 1)

    async def test_scheduler_timeout_event_is_recorded_before_actor_failure(self) -> None:
        class FailingQuitCommands(FakeCommands):
            async def quit(self, index: int, core_id: str | None = None) -> str | None:
                raise RuntimeError("quit failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            commands = FailingQuitCommands(config)
            task_center = TaskCenter(commands=commands, config=config)
            events: list[dict[str, object]] = []
            task_center.set_operational_event_recorder(lambda **event: events.append(event))
            node = task_center.nodes["default:1"]
            plan = RunPlan(
                plan_id="main",
                plan_name="Main",
                mode_id="Run",
                cycle=1,
                priority="normal",
                require_success=True,
                death_minutes=60,
            )
            await task_center._run_node(node, datetime.now() + timedelta(minutes=60), plan=plan)

            with self.assertRaisesRegex(RuntimeError, "quit failed"):
                await task_center._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
            await asyncio.sleep(0)
            actor = task_center._actor_for(node.key)
            if actor.worker_task and actor.worker_task.done():
                try:
                    actor.worker_task.result()
                except RuntimeError:
                    pass
            elif actor.worker_task:
                await actor.stop()
            await asyncio.to_thread(flush_sqlite_background_writes)

        actions = [str(event["action"]) for event in events]
        self.assertIn("scheduler_timeout_stop", actions)
        self.assertIn("scheduler_timeout_stop_failed", actions)
        timeout_index = actions.index("scheduler_timeout_stop")
        failed_index = actions.index("scheduler_timeout_stop_failed")
        self.assertLess(timeout_index, failed_index)

    async def test_expected_scheduler_timeout_event_is_info(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            events: list[dict[str, object]] = []
            task_center.set_operational_event_recorder(lambda **event: events.append(event))
            node = task_center.nodes["default:1"]
            plan = RunPlan(
                plan_id="main",
                plan_name="Main",
                mode_id="Run",
                cycle=1,
                priority="quick",
                require_success=False,
                death_minutes=11,
            )
            await task_center._run_node(node, datetime.now() + timedelta(minutes=11), plan=plan)
            await task_center._quit_node(node, Mode.Quit, event_source="scheduler", reason="timeout")
            await asyncio.to_thread(flush_sqlite_background_writes)

        timeout_event = next(event for event in events if event["action"] == "scheduler_timeout_stop")
        self.assertEqual(timeout_event["severity"], "info")
        self.assertIn("expected timeout completed", str(timeout_event["message"]))
        self.assertFalse(timeout_event["payload"]["require_success"])

    def test_config_diff_does_not_write_config(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["runtime"]["max_running_nodes"] = int(next_raw["runtime"]["max_running_nodes"]) + 1
        writes: list[dict[str, object]] = []

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", side_effect=lambda raw: writes.append(raw)),
        ):
            with TestClient(api.app, raise_server_exceptions=False) as client:
                headers = auth_headers(client)
                response = client.post(
                    "/settings/config/diff",
                    headers=headers,
                    json={"config": next_raw},
                )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertIn("runtime.max_running_nodes", body["changed_fields"])
        self.assertEqual(writes, [])

    def test_config_diff_redacts_core_tokens_when_core_list_changes(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["cores"][0]["name"] = f"{next_raw['cores'][0]['name']} renamed"
        token = str(current_raw["cores"][0]["token"])

        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            response = client.post(
                "/settings/config/diff",
                headers=headers,
                json={"config": next_raw},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(f'"token":"{token}"', response.text.replace(" ", ""))
        self.assertIn('"token":"***"', response.text.replace(" ", ""))

    def test_config_backup_diff_redacts_core_tokens(self) -> None:
        current_raw = api.load_raw_config()
        backup_raw = copy.deepcopy(current_raw)
        backup_raw["cores"][0]["name"] = f"{backup_raw['cores'][0]['name']} backup"
        token = str(current_raw["cores"][0]["token"])

        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir))
            backup = store.create(backup_raw, reason="settings_saved", changed_fields=["cores"])
            with patch.object(api, "config_backups", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.get(
                        f"/settings/config/backups/{backup['id']}/diff",
                        headers=headers,
                    )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(f'"token":"{token}"', response.text.replace(" ", ""))
        self.assertIn('"token":"***"', response.text.replace(" ", ""))

    def test_config_backup_diff_accepts_old_mode_and_plan_together(self) -> None:
        current_raw = api.load_raw_config()
        backup_raw = copy.deepcopy(current_raw)
        mode_ids = {mode["id"]: f"historical_{index}" for index, mode in enumerate(backup_raw["scheduler"]["modes"])}
        plan_ids = {plan["id"]: f"historical_plan_{index}" for index, plan in enumerate(backup_raw["scheduler"]["plans"])}
        for mode in backup_raw["scheduler"]["modes"]:
            mode["id"] = mode_ids[mode["id"]]
        for plan in backup_raw["scheduler"]["plans"]:
            plan["id"] = plan_ids[plan["id"]]
            for window in plan["schedule"]:
                window["mode_id"] = mode_ids[window["mode_id"]]
        for node in backup_raw["nodes"]:
            if node.get("plan_id") in plan_ids:
                node["plan_id"] = plan_ids[node["plan_id"]]
        parse_config(backup_raw)

        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir))
            backup = store.create(backup_raw, reason="settings_saved", changed_fields=["scheduler"])
            with patch.object(api, "config_backups", store), TestClient(api.app) as client:
                headers = auth_headers(client)
                response = client.get(f"/settings/config/backups/{backup['id']}/diff", headers=headers)
                ordinary_diff = client.post("/settings/config/diff", headers=headers, json={"config": backup_raw})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["backup_id"], backup["id"])
        self.assertTrue(response.json()["replan_required"])
        self.assertTrue(any(field.startswith("scheduler.") for field in response.json()["changed_fields"]))
        self.assertEqual(ordinary_diff.status_code, 409, ordinary_diff.text)

    def test_config_restore_requires_explicit_confirm(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = auth_headers(client)
            response = client.post(
                "/settings/config/backups/missing/restore",
                headers=headers,
                json={},
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("confirm", response.text)

    def test_task_center_startup_auto_run_setting_round_trips_without_immediate_action(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["console"]["task_center_auto_run_on_backend_startup"] = True
        writes: list[dict[str, object]] = []
        original_config = api.config

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", side_effect=lambda raw: writes.append(copy.deepcopy(raw))),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api.task_center, "start", AsyncMock()) as start,
            patch.object(api.task_center, "resume", AsyncMock()) as resume,
            patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
        ):
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    response = client.put(
                        "/settings/config",
                        headers=auth_headers(client),
                        json={"config": next_raw},
                    )
            finally:
                api.config = original_config
                api._apply_config_to_runtime(original_config)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["config"]["console"]["task_center_auto_run_on_backend_startup"])
        self.assertTrue(response.json()["restart_required"])
        self.assertTrue(writes[-1]["console"]["task_center_auto_run_on_backend_startup"])
        start.assert_not_awaited()
        resume.assert_not_awaited()

    def test_auth_change_invalidates_existing_sessions(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["console"]["auth_password"] = "new-test-password"
        original_config = api.config
        original_tokens = api.active_auth_tokens.copy()

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", return_value=None),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
        ):
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    token = headers["Authorization"].removeprefix("Bearer ")
                    response = client.put(
                        "/settings/config",
                        headers=headers,
                        json={"config": next_raw},
                    )
                    session_response = client.post("/auth/session", json={"token": token})
            finally:
                api.config = original_config
                api._apply_config_to_runtime(original_config)
                api.active_auth_tokens.clear()
                api.active_auth_tokens.update(original_tokens)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["auth_session_invalidated"])
        self.assertEqual(session_response.status_code, 401, session_response.text)

    def test_runtime_change_keeps_existing_sessions(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["runtime"]["max_running_nodes"] = int(next_raw["runtime"]["max_running_nodes"]) + 1
        original_config = api.config
        original_tokens = api.active_auth_tokens.copy()

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", return_value=None),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
        ):
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    token = headers["Authorization"].removeprefix("Bearer ")
                    response = client.put(
                        "/settings/config",
                        headers=headers,
                        json={"config": next_raw},
                    )
                    session_response = client.post("/auth/session", json={"token": token})
            finally:
                api.config = original_config
                api._apply_config_to_runtime(original_config)
                api.active_auth_tokens.clear()
                api.active_auth_tokens.update(original_tokens)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["auth_session_invalidated"])
        self.assertEqual(session_response.status_code, 200, session_response.text)

    def test_settings_apply_keeps_runtime_and_disk_when_prepare_fails(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        next_raw["runtime"]["max_running_nodes"] = int(next_raw["runtime"]["max_running_nodes"]) + 1
        next_config = parse_config(next_raw)
        original_config = api.config
        writes: list[dict[str, object]] = []

        try:
            with (
                patch.object(api, "load_raw_config", return_value=current_raw),
                patch.object(api, "write_raw_config", side_effect=lambda raw: writes.append(copy.deepcopy(raw))),
                patch.object(
                    api.task_center,
                    "prepare_config_update",
                    side_effect=RuntimeError("config prepare failed"),
                ),
                patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
            ):
                with self.assertRaisesRegex(RuntimeError, "config prepare failed"):
                    asyncio.run(
                        api._apply_normalized_settings_config(
                            next_raw,
                            next_config,
                            warnings=[],
                            restart_required=False,
                            replan_required=True,
                            changed_fields=["runtime.max_running_nodes"],
                        )
                    )

                self.assertIs(api.config, original_config)
                self.assertTrue(not writes or writes[-1] == current_raw, writes)
        finally:
            api.config = original_config
            api._apply_config_to_runtime(original_config)

    def test_settings_apply_does_not_reconcile_before_config_write_succeeds(self) -> None:
        current_raw = api.load_raw_config()
        next_raw = copy.deepcopy(current_raw)
        fail_value = int(next_raw["runtime"]["max_running_nodes"]) + 1
        next_raw["runtime"]["max_running_nodes"] = fail_value
        next_config = parse_config(next_raw)
        original_config = api.config
        writes: list[dict[str, object]] = []

        def fake_write(raw: dict[str, object]) -> None:
            writes.append(copy.deepcopy(raw))
            runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
            if int(runtime.get("max_running_nodes", 0)) == fail_value:
                raise RuntimeError("write failed")

        try:
            with (
                patch.object(api, "load_raw_config", return_value=current_raw),
                patch.object(api, "write_raw_config", side_effect=fake_write),
                patch.object(api.task_center, "reconcile_now", AsyncMock()) as reconcile,
                patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
            ):
                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    asyncio.run(
                        api._apply_normalized_settings_config(
                            next_raw,
                            next_config,
                            warnings=[],
                            restart_required=False,
                            replan_required=True,
                            changed_fields=["runtime.max_running_nodes"],
                        )
                    )

                reconcile.assert_not_awaited()
                self.assertIs(api.config, original_config)
                self.assertEqual(writes[-1], current_raw)
        finally:
            api.config = original_config
            api._apply_config_to_runtime(original_config)

    async def test_settings_apply_serializes_failed_rollback_against_successful_save(self) -> None:
        current_raw = api.load_raw_config()
        success_raw = copy.deepcopy(current_raw)
        fail_raw = copy.deepcopy(current_raw)
        base_value = int(current_raw["runtime"]["max_running_nodes"])
        success_value = base_value + 1
        fail_value = base_value + 2
        success_raw["runtime"]["max_running_nodes"] = success_value
        fail_raw["runtime"]["max_running_nodes"] = fail_value
        success_config = parse_config(success_raw)
        fail_config = parse_config(fail_raw)
        original_config = api.config
        disk_raw = copy.deepcopy(current_raw)
        update_started = asyncio.Event()
        release_first_update = asyncio.Event()
        original_abort = api.task_center.abort_config_update

        async def blocking_abort(prepared: object) -> None:
            update_started.set()
            await release_first_update.wait()
            await original_abort(prepared)  # type: ignore[arg-type]

        def fake_load_raw_config() -> dict[str, object]:
            return copy.deepcopy(disk_raw)

        def fake_write_raw_config(raw: dict[str, object]) -> None:
            nonlocal disk_raw
            runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
            if int(runtime.get("max_running_nodes", 0)) == fail_value:
                raise RuntimeError("write failed")
            disk_raw = copy.deepcopy(raw)

        try:
            with (
                patch.object(api, "load_raw_config", side_effect=fake_load_raw_config),
                patch.object(api, "write_raw_config", side_effect=fake_write_raw_config),
                patch.object(api.task_center, "abort_config_update", side_effect=blocking_abort),
                patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
            ):
                failed_task = asyncio.create_task(
                    api._apply_normalized_settings_config(
                        fail_raw,
                        fail_config,
                        warnings=[],
                        restart_required=False,
                        replan_required=True,
                        changed_fields=["runtime.max_running_nodes"],
                    )
                )
                await asyncio.wait_for(update_started.wait(), timeout=0.2)
                success_task = asyncio.create_task(
                    api._apply_normalized_settings_config(
                        success_raw,
                        success_config,
                        warnings=[],
                        restart_required=False,
                        replan_required=True,
                        changed_fields=["runtime.max_running_nodes"],
                    )
                )
                await asyncio.sleep(0)
                release_first_update.set()
                results = await asyncio.gather(failed_task, success_task, return_exceptions=True)

            self.assertTrue(any(isinstance(result, RuntimeError) for result in results), results)
            self.assertTrue(any(isinstance(result, dict) for result in results), results)
            self.assertEqual(int(disk_raw["runtime"]["max_running_nodes"]), success_value)
            self.assertEqual(api.config.runtime.max_running_nodes, success_value)
        finally:
            api.config = original_config
            api._apply_config_to_runtime(original_config)

    def test_scheduler_and_runtime_windows_saves_do_not_overwrite_each_other(self) -> None:
        async def run_case() -> None:
            current_raw = api.load_raw_config()
            disk_raw = copy.deepcopy(current_raw)
            configured_nodes = current_raw["nodes"][:1]
            self.assertEqual(len(configured_nodes), 1)
            scheduler_raw = copy.deepcopy(current_raw["scheduler"])
            scheduler_raw["plans"][0]["name"] = "并发保存计划"
            runtime_windows_raw = [{"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"}]
            update_started = asyncio.Event()
            release_scheduler_update = asyncio.Event()
            writes: list[dict[str, object]] = []
            original_config = api.config
            original_finalize = api.task_center.finalize_config_update

            def fake_load_raw_config() -> dict[str, object]:
                return copy.deepcopy(disk_raw)

            def fake_write_raw_config(raw: dict[str, object]) -> None:
                nonlocal disk_raw
                disk_raw = copy.deepcopy(raw)
                writes.append(copy.deepcopy(raw))

            async def blocking_finalize(prepared: object, *, reconcile: bool = True) -> None:
                if not update_started.is_set():
                    update_started.set()
                    await release_scheduler_update.wait()
                await original_finalize(prepared, reconcile=reconcile)  # type: ignore[arg-type]

            try:
                with (
                    patch.object(api, "load_raw_config", side_effect=fake_load_raw_config),
                    patch.object(api, "write_raw_config", side_effect=fake_write_raw_config),
                    patch.object(api.config_backups, "create", return_value={"id": "backup"}),
                    patch.object(api.task_center, "finalize_config_update", side_effect=blocking_finalize),
                    patch.object(api, "_schedule_runtime_windows_reconcile", return_value=None, create=True),
                    patch.object(api, "_broadcast_core_config_updates", AsyncMock()),
                ):
                    scheduler_task = asyncio.create_task(api.put_scheduler_config(api.SchedulerConfigRequest(**scheduler_raw)))
                    await asyncio.wait_for(update_started.wait(), timeout=0.2)
                    runtime_task = asyncio.create_task(
                        api.set_nodes_runtime_windows(
                            api.BulkRuntimeWindowsRequest(
                                nodes=[
                                    api.RuntimeWindowsTarget(
                                        core_id=node.get("core_id", "default"),
                                        node_id=node["node_id"],
                                    )
                                    for node in configured_nodes
                                ],
                                runtime_windows=[api.RuntimeWindowPayload(**window) for window in runtime_windows_raw],
                            )
                        )
                    )
                    await asyncio.sleep(0)
                    release_scheduler_update.set()
                    await asyncio.gather(scheduler_task, runtime_task)

                self.assertGreaterEqual(len(writes), 2)
                self.assertEqual(disk_raw["scheduler"]["plans"][0]["name"], "并发保存计划")
                self.assertEqual(disk_raw["nodes"][0]["runtime_windows"], runtime_windows_raw)
            finally:
                api.config = original_config
                api._apply_config_to_runtime(original_config)

        asyncio.run(run_case())

    def test_bulk_runtime_windows_rolls_back_disk_when_transaction_commit_fails(self) -> None:
        current_raw = api.load_raw_config()
        configured_nodes = current_raw["nodes"][:2]
        self.assertGreaterEqual(len(configured_nodes), 2)
        disk_raw = copy.deepcopy(current_raw)
        writes: list[dict[str, object]] = []
        original_config = api.config

        def fake_load_raw_config() -> dict[str, object]:
            return copy.deepcopy(disk_raw)

        def fake_write_raw_config(raw: dict[str, object]) -> None:
            nonlocal disk_raw
            disk_raw = copy.deepcopy(raw)
            writes.append(copy.deepcopy(raw))

        with (
            patch.object(api, "load_raw_config", side_effect=fake_load_raw_config),
            patch.object(api, "write_raw_config", side_effect=fake_write_raw_config),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(
                api.task_center,
                "commit_config_update",
                side_effect=RuntimeError("task center config commit failed"),
            ),
            patch.object(api, "_schedule_runtime_windows_reconcile", return_value=None, create=True),
        ):
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.put(
                        "/nodes/runtime-windows",
                        headers=headers,
                        json={
                            "nodes": [
                                {"core_id": node.get("core_id", "default"), "node_id": node["node_id"]}
                                for node in configured_nodes
                            ],
                            "runtime_windows": [
                                {"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"}
                            ],
                        },
                    )
            finally:
                api.config = original_config
                api._apply_config_to_runtime(original_config)

        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(disk_raw, current_raw)

    def test_scheduler_config_endpoint_returns_schema_v2(self) -> None:
        with TestClient(api.app, raise_server_exceptions=False) as client:
            response = client.get("/scheduler/config", headers=auth_headers(client))

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["schema_version"], 2)
        self.assertIsInstance(body["modes"], list)
        self.assertIn("id", body["modes"][0])
        self.assertIn("name", body["modes"][0])
        self.assertIn("mode_id", body["plans"][0]["schedule"][0])
        self.assertNotIn("mode", body["plans"][0]["schedule"][0])

    def test_scheduler_config_put_accepts_legacy_payload_and_writes_schema_v2(self) -> None:
        current_raw = api.load_raw_config()
        writes: list[dict[str, object]] = []

        def fake_write(raw: dict[str, object]) -> None:
            writes.append(copy.deepcopy(raw))

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", side_effect=fake_write),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
        ):
            original_config = api.config
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.put(
                        "/scheduler/config",
                        headers=headers,
                        json={
                            "modes": current_raw["scheduler"]["modes"],
                            "plans": current_raw["scheduler"]["plans"],
                        },
                    )
            finally:
                api.config = original_config

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["schema_version"], 2)
        self.assertEqual(writes[0]["scheduler"]["schema_version"], 2)
        self.assertIsInstance(writes[0]["scheduler"]["modes"], list)
        self.assertIn("mode_id", writes[0]["scheduler"]["plans"][0]["schedule"][0])

    def test_bulk_runtime_windows_saves_nodes_with_single_transaction_commit(self) -> None:
        current_raw = api.load_raw_config()
        configured_nodes = current_raw["nodes"][:2]
        self.assertGreaterEqual(len(configured_nodes), 2)
        next_raw = copy.deepcopy(current_raw)
        for node in next_raw["nodes"][:2]:
            node["runtime_windows"] = [
                {"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"}
            ]
        next_config = parse_config(next_raw)
        writes: list[dict[str, object]] = []
        prepared = object()
        response_nodes = [
            {
                "node_key": f"{node.get('core_id', 'default')}:{node['node_id']}",
                "runtime_windows": next_raw["nodes"][index]["runtime_windows"],
            }
            for index, node in enumerate(configured_nodes)
        ]
        original_config = api.config

        with (
            patch.object(api, "load_raw_config", return_value=current_raw),
            patch.object(api, "write_raw_config", side_effect=lambda raw: writes.append(raw)),
            patch.object(api, "parse_config", return_value=next_config),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api.task_center, "prepare_config_update", return_value=prepared) as prepare_update,
            patch.object(api.task_center, "commit_config_update") as commit_update,
            patch.object(api.task_center, "finalize_config_update", AsyncMock()),
            patch.object(api.task_center, "get_node", side_effect=response_nodes),
            patch.object(api.task_center.metrics, "get_daily", return_value={}) as get_daily,
            patch.object(api, "_apply_config_to_runtime", return_value=None),
            patch.object(api, "_schedule_runtime_windows_reconcile", return_value=None, create=True) as schedule_reconcile,
            patch.object(api.core_registry, "update_config", return_value=None),
            patch.object(api, "_invalidate_read_snapshot_cache", return_value=None),
        ):
            try:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.put(
                        "/nodes/runtime-windows",
                        headers=headers,
                        json={
                            "nodes": [
                                {"core_id": node.get("core_id", "default"), "node_id": node["node_id"]}
                                for node in configured_nodes
                            ],
                            "runtime_windows": [
                                {"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"}
                            ],
                        },
                    )
            finally:
                api.config = original_config

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(writes), 1)
        prepare_update.assert_called_once_with(next_config)
        commit_update.assert_called_once_with(prepared)
        schedule_reconcile.assert_called_once_with("batch node runtime windows changed")
        self.assertEqual(len(response.json()["nodes"]), 2)
        get_daily.assert_called_once_with()

    def test_prune_expired_runtime_windows_keeps_current_and_daily_rules(self) -> None:
        prune = getattr(api, "_prune_expired_runtime_windows_raw", None)
        self.assertIsNotNone(prune)
        assert prune is not None
        raw = copy.deepcopy(api.load_raw_config())
        for node in raw["nodes"]:
            node["runtime_windows"] = None
        raw["nodes"][0]["runtime_windows"] = [
            {"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"},
            {"start_hour": 20, "start_minute": 0, "end_hour": 21, "end_minute": 0, "date": "2026-06-02"},
            {"start_hour": 22, "start_minute": 0, "end_hour": 23, "end_minute": 0},
        ]

        pruned_raw, removed = prune(raw, datetime(2026, 6, 2).date())

        self.assertEqual(removed, [{"node_key": f"{raw['nodes'][0].get('core_id', 'default')}:{raw['nodes'][0]['node_id']}", "removed": 1}])
        self.assertEqual(
            pruned_raw["nodes"][0]["runtime_windows"],
            [
                {"start_hour": 20, "start_minute": 0, "end_hour": 21, "end_minute": 0, "date": "2026-06-02"},
                {"start_hour": 22, "start_minute": 0, "end_hour": 23, "end_minute": 0},
            ],
        )
        self.assertEqual(len(raw["nodes"][0]["runtime_windows"]), 3)

    def test_cleanup_expired_runtime_windows_writes_config_and_refreshes_task_center(self) -> None:
        cleanup = getattr(api, "_cleanup_expired_runtime_windows", None)
        self.assertIsNotNone(cleanup)
        assert cleanup is not None
        current_raw = api.load_raw_config()
        raw = copy.deepcopy(current_raw)
        for node in raw["nodes"]:
            node["runtime_windows"] = None
        raw["nodes"][0]["runtime_windows"] = [
            {"start_hour": 19, "start_minute": 59, "end_hour": 23, "end_minute": 59, "date": "2026-06-01"}
        ]
        writes: list[dict[str, object]] = []
        prepared = object()
        original_config = api.config

        with (
            patch.object(api, "load_raw_config", return_value=raw),
            patch.object(api, "write_raw_config", side_effect=lambda next_raw: writes.append(next_raw)),
            patch.object(api.config_backups, "create", return_value={"id": "backup"}),
            patch.object(api, "_apply_config_to_runtime", return_value=None),
            patch.object(api.task_center, "prepare_config_update", return_value=prepared) as prepare_update,
            patch.object(api.task_center, "commit_config_update") as commit_update,
            patch.object(api.task_center, "finalize_config_update", AsyncMock()),
            patch.object(api, "_broadcast_core_config_updates", new_callable=AsyncMock),
            patch.object(api, "_invalidate_read_snapshot_cache", return_value=None),
        ):
            try:
                removed_count = asyncio.run(cleanup(datetime(2026, 6, 2, 0, 1)))
            finally:
                api.config = original_config

        self.assertEqual(removed_count, 1)
        self.assertEqual(len(writes), 1)
        self.assertIsNone(writes[0]["nodes"][0]["runtime_windows"])
        self.assertIsNone(prepare_update.call_args.args[0].nodes[0].runtime_windows)
        commit_update.assert_called_once_with(prepared)

    def test_scheduler_preview_blocks_test_mode_core(self) -> None:
        async def run_case() -> dict[str, object]:
            with tempfile.TemporaryDirectory() as temp_dir:
                config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
                registry = RemoteCoreRegistry(config)
                commands = RemoteCommandAPI(registry)
                task_center = TaskCenter(commands=commands, config=config)
                connection = await registry.register("default", object(), {"test_mode": True})  # type: ignore[arg-type]
                try:
                    return task_center.preview_scheduler(datetime.now())
                finally:
                    await registry.unregister("default", connection)

        preview = asyncio.run(run_case())

        self.assertEqual(preview["eligible_nodes"], [])
        blocked = preview["blocked_nodes"]
        self.assertTrue(blocked)
        self.assertTrue(all(item["reason"] == "core_offline" for item in blocked))


class PreviewHealthClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(api, "preview_round_cursors", {}))
        self._preview_wakeup_at = api.preview_worker_state.get("last_wakeup_at")
        self._preview_wakeup_reason = api.preview_worker_state.get("last_wakeup_reason")
        api.preview_worker_state["last_wakeup_at"] = None
        api.preview_worker_state["last_wakeup_reason"] = None

    def tearDown(self) -> None:
        api.preview_worker_state["last_wakeup_at"] = self._preview_wakeup_at
        api.preview_worker_state["last_wakeup_reason"] = self._preview_wakeup_reason

    def test_running_online_node_without_request_explains_backend_has_not_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_status.pop("default:1", None)
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    body = asyncio.run(api.dashboard_preview_health())
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        health = next(item for item in body["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "missing")
        self.assertIn("尚未向核心请求预览", health["reason"])

    def test_running_online_node_after_request_explains_waiting_for_core_upload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_status["default:1"] = {
                "last_request_at": datetime.now().isoformat(),
            }
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    body = asyncio.run(api.dashboard_preview_health())
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        health = next(item for item in body["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "missing")
        self.assertIn("等待核心上传或返回结果", health["reason"])

    def test_preview_round_records_worker_counts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            task_center.nodes["default:2"].status = True
            task_center.nodes["default:2"].core_id = "offline"
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                    patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1])),
                    patch.object(api.remote_commands, "capture_preview", return_value={"uploaded": True}),
                ):
                    asyncio.run(api._request_preview_round())
                    worker = api.preview_worker_status()
            finally:
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(worker["last_round_running_nodes"], 2)
        self.assertEqual(worker["last_round_requested"], 1)
        self.assertEqual(worker["last_round_skipped_offline"], 1)
        self.assertIsNone(worker["last_error"])

    def test_preview_round_skips_recently_started_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 30
            capture_preview = AsyncMock(return_value={"uploaded": True})
            api.core_registry.preview_status.pop("default:1", None)

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1])),
                patch.object(api.remote_commands, "capture_preview", capture_preview),
            ):
                asyncio.run(api._request_preview_round())
                worker = api.preview_worker_status()
                preview_status = api.core_registry.get_preview_status("default", 1)

        capture_preview.assert_not_awaited()
        self.assertEqual(worker["last_round_running_nodes"], 1)
        self.assertEqual(worker["last_round_requested"], 0)
        self.assertEqual(worker["last_round_skipped_startup"], 1)
        self.assertNotIn("last_request_at", preview_status)

    def test_preview_round_skips_nodes_not_in_core_running_list_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            capture_preview = AsyncMock(return_value={"uploaded": True})
            get_running_list = AsyncMock(return_value=[])
            api.core_registry.preview_status.pop("default:1", None)

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api.remote_commands, "get_running_list", get_running_list),
                patch.object(api.remote_commands, "capture_preview", capture_preview),
            ):
                asyncio.run(api._request_preview_round())
                worker = api.preview_worker_status()
                preview_status = api.core_registry.get_preview_status("default", 1)

        get_running_list.assert_awaited_once_with(core_id="default", timeout_seconds=api.PREVIEW_RUNNING_LIST_TIMEOUT_SECONDS)
        capture_preview.assert_not_awaited()
        self.assertEqual(worker["last_round_running_nodes"], 1)
        self.assertEqual(worker["last_round_requested"], 0)
        self.assertEqual(worker["last_round_skipped_not_running"], 1)
        self.assertEqual(preview_status["last_skip_reason"], "not_running_on_core")
        self.assertNotIn("last_error", preview_status)

    def test_preview_health_reports_core_not_running_skip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_status["default:1"] = {
                "last_skipped_at": datetime.now().isoformat(),
                "last_skip_reason": "not_running_on_core",
                "last_error_at": (datetime.now() - timedelta(seconds=5)).isoformat(),
                "last_error": "old preview error",
            }
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "not_running_on_core")
        self.assertIn("核心已停止该节点", health["reason"])

    def test_preview_health_success_overrides_old_core_not_running_skip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            preview_path = api.core_registry.preview_path("default", 1)
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_bytes(b"new preview")
            api.core_registry.preview_status["default:1"] = {
                "last_skipped_at": (datetime.now() - timedelta(seconds=30)).isoformat(),
                "last_skip_reason": "not_running_on_core",
                "last_success_at": datetime.now().isoformat(),
                "last_size": 11,
            }
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "fresh")
        self.assertNotIn("核心已停止该节点", health["reason"])

    def test_preview_health_uses_cached_preview_metadata_without_file_stat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            cache = {key: {"last_success_at": datetime.now().isoformat(), "last_size": 123}
                     for key in task_center.nodes}
            with (
                patch.dict(api.core_registry.preview_status, cache, clear=True),
                patch.object(api, "task_center", task_center),
                patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                patch.object(api.core_registry, "is_test_mode", return_value=False),
                patch.object(api.core_registry, "preview_path", side_effect=AssertionError("preview health should use metadata")),
            ):
                body = asyncio.run(api.dashboard_preview_health())
                self.assertEqual({item["node_key"] for item in body["nodes"]}, set(cache))
                del api.core_registry.preview_status["default:2"]
                with patch.object(api.core_registry, "preview_path", return_value=Path(temp_dir) / "missing") as path:
                    mixed = asyncio.run(api.dashboard_preview_health())
                path.assert_called_once_with("default", 2)
                by_key = {item["node_key"]: item for item in mixed["nodes"]}
                self.assertEqual(set(by_key), set(cache))
                self.assertEqual(by_key["default:1"]["last_size"], 123)
                self.assertIsNone(by_key["default:2"]["latest_file_mtime"])

        health = next(item for item in body["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "fresh")
        self.assertEqual(health["last_size"], 123)

    def test_preview_health_reports_startup_warmup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 30
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "startup_warmup")
        self.assertIn("刚启动", health["reason"])

    def test_preview_round_passes_configured_compression_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            config = replace(config, console=replace(config.console, preview_compression_mode="backend"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            capture_preview = AsyncMock(return_value={"uploaded": True})

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1])),
                patch.object(api.remote_commands, "capture_preview", capture_preview),
            ):
                asyncio.run(api._request_preview_round())

        capture_preview.assert_awaited_once()
        self.assertEqual(capture_preview.await_args.kwargs["compression_mode"], "backend")

    def test_preview_round_limits_capture_preview_concurrency_per_core(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            config = replace(config, console=replace(config.console, preview_request_spacing_seconds=0))
            config = replace(config, nodes=(*config.nodes, NodeConfig("default", 3, 3, "3", "main", True, None)))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            task_center.nodes["default:2"].status = True
            task_center.nodes["default:3"].status = True
            active = 0
            max_active = 0
            started_two = asyncio.Event()
            release = asyncio.Event()
            capture_calls: list[dict[str, object]] = []

            async def fake_capture_preview(
                index: int,
                quality: int = 80,
                screenshot_name: str | None = None,
                core_id: str | None = None,
                compression_mode: str = "core",
                timeout_seconds: int | None = None,
                **_context,
            ) -> dict[str, object]:
                nonlocal active, max_active
                _ = quality
                _ = screenshot_name
                active += 1
                max_active = max(max_active, active)
                capture_calls.append({
                    "index": index,
                    "core_id": core_id,
                    "compression_mode": compression_mode,
                    "timeout_seconds": timeout_seconds,
                })
                if active >= 2:
                    started_two.set()
                if index in {1, 2}:
                    await release.wait()
                active -= 1
                return {"uploaded": True}

            async def exercise() -> dict[str, object]:
                with (
                    patch.object(api, "config", config),
                    patch.object(api, "task_center", task_center),
                    patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                    patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1, 2, 3])),
                    patch.object(api.remote_commands, "capture_preview", side_effect=fake_capture_preview),
                ):
                    round_task = asyncio.create_task(api._request_preview_round())
                    await asyncio.wait_for(started_two.wait(), timeout=0.3)
                    release.set()
                    await round_task
                    return api.preview_worker_status()

            worker = asyncio.run(exercise())

        self.assertEqual(max_active, 2)
        self.assertEqual(worker["last_round_requested"], 3)
        self.assertEqual({int(call["index"]) for call in capture_calls}, {1, 2, 3})
        self.assertTrue(all(call["compression_mode"] == "core" for call in capture_calls))
        self.assertTrue(all(call["timeout_seconds"] == api.PREVIEW_COMMAND_TIMEOUT_SECONDS for call in capture_calls))

    def test_preview_round_drops_stale_queued_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            config = replace(config, console=replace(config.console, preview_request_spacing_seconds=0))
            config = replace(config, nodes=(*config.nodes, NodeConfig("default", 3, 3, "3", "main", True, None)))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            task_center.nodes["default:2"].status = True
            task_center.nodes["default:3"].status = True
            capture_calls: list[int] = []

            async def fake_capture_preview(
                index: int,
                quality: int = 80,
                screenshot_name: str | None = None,
                core_id: str | None = None,
                compression_mode: str = "core",
                timeout_seconds: int | None = None,
                **_context,
            ) -> dict[str, object]:
                _ = quality
                _ = screenshot_name
                _ = core_id
                _ = compression_mode
                _ = timeout_seconds
                capture_calls.append(index)
                await asyncio.sleep(0.03)
                return {"uploaded": True}

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1, 2, 3])),
                patch.object(api.remote_commands, "capture_preview", side_effect=fake_capture_preview),
                patch.object(api, "PREVIEW_REQUEST_QUEUE_STALE_SECONDS", 0.01),
            ):
                asyncio.run(api._request_preview_round())
                worker = api.preview_worker_status()
                node_three_status = api.core_registry.get_preview_status("default", 3)

        self.assertEqual(sorted(capture_calls), [1, 2])
        self.assertEqual(worker["last_round_requested"], 2)
        self.assertEqual(worker["last_round_skipped_stale"], 1)
        self.assertEqual(node_three_status["last_skip_reason"], "request_queue_stale")

    def test_preview_round_rotates_past_queue_cutoff_on_same_core(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            node_ids = list(range(1, 27))
            config = replace(
                config,
                console=replace(config.console, preview_request_spacing_seconds=0),
                nodes=tuple(NodeConfig("default", i, i, str(i), "main", True, None) for i in node_ids),
            )
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            for node in task_center.nodes.values():
                node.status = True
            capture_calls: list[int] = []
            elapsed = 0.0

            async def capture(node_id: int, **_kwargs) -> dict[str, bool]:  # type: ignore[no-untyped-def]
                nonlocal elapsed
                capture_calls.append(node_id)
                await asyncio.sleep(0)
                elapsed += 1
                return {"uploaded": True}

            async def run_rounds() -> tuple[list[int], list[int], int]:
                await api._request_preview_round()
                first, skipped = list(capture_calls), api.preview_worker_status()["last_round_skipped_stale"]
                capture_calls.clear()
                await api._request_preview_round()
                return first, capture_calls, skipped

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "time", SimpleNamespace(monotonic=lambda: elapsed)),
                patch.object(api, "PREVIEW_CORE_MAX_CONCURRENCY", 1),
                patch.object(api, "_connected_non_test_core_ids", return_value={"default"}),
                patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=node_ids)),
                patch.object(api.remote_commands, "capture_preview", side_effect=capture),
                patch.dict(api.core_registry.preview_status, clear=True),
            ):
                first, second, skipped = asyncio.run(run_rounds())

        self.assertEqual(first, node_ids[:20])
        self.assertEqual(skipped, 6)
        self.assertEqual(second[:6], node_ids[20:])
        self.assertEqual(set(first + second), set(node_ids))

    def test_stale_preview_is_reported_from_status_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            preview_path = api.core_registry.preview_path("default", 1)
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_bytes(b"old preview")
            api.core_registry.preview_status["default:1"] = {
                "last_success_at": (datetime.now() - timedelta(seconds=5000)).isoformat(),
                "last_request_at": (datetime.now() - timedelta(seconds=5100)).isoformat(),
            }
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api, "last_viewer_seen", datetime.now()),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                    patch.object(api.remote_commands, "capture_preview", return_value={"ok": True}),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "stale")
        self.assertGreaterEqual(health["age_seconds"], 5000)

    def test_stale_preview_waits_after_viewer_wakeup_before_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            preview_path = api.core_registry.preview_path("default", 1)
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            preview_path.write_bytes(b"old preview")
            api.core_registry.preview_status["default:1"] = {
                "last_success_at": (datetime.now() - timedelta(seconds=5000)).isoformat(),
                "last_request_at": (datetime.now() - timedelta(seconds=5100)).isoformat(),
            }
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api, "last_viewer_seen", datetime.now()),
                    patch.dict(api.preview_worker_state, {"last_wakeup_at": datetime.now(), "last_wakeup_reason": "viewer_ping"}),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "refresh_pending")
        self.assertIn("等待本轮预览刷新", health["reason"])

    def test_missing_preview_waits_after_viewer_wakeup_before_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            node = task_center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp() - 300
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_status.pop("default:1", None)
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api, "last_viewer_seen", datetime.now()),
                    patch.dict(api.preview_worker_state, {"last_wakeup_at": datetime.now(), "last_wakeup_reason": "viewer_ping"}),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                ):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "refresh_pending")
        self.assertIn("等待本轮预览刷新", health["reason"])

    def test_preview_round_records_core_uploaded_false_as_health_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.nodes["default:1"].status = True
            task_center.nodes["default:2"].status = False
            previous_preview_dir = api.core_registry.preview_dir
            api.core_registry.preview_dir = Path(temp_dir) / "previews"
            api.core_registry.preview_status.pop("default:1", None)
            try:
                with (
                    patch.object(api, "task_center", task_center),
                    patch.object(api.core_registry, "connected_cores", return_value=[{"core_id": "default"}]),
                    patch.object(api.core_registry, "is_test_mode", return_value=False),
                    patch.object(api.remote_commands, "get_running_list", AsyncMock(return_value=[1])),
                    patch.object(
                        api.remote_commands,
                        "capture_preview",
                        return_value={
                            "uploaded": False,
                            "moved_to_host": True,
                            "encoded": False,
                            "screenshot_name": "default_1_preview",
                        },
                    ),
                ):
                    asyncio.run(api._request_preview_round())
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.get("/dashboard/preview-health", headers=headers)
            finally:
                api.core_registry.preview_status.pop("default:1", None)
                api.core_registry.preview_dir = previous_preview_dir

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item for item in response.json()["nodes"] if item["node_key"] == "default:1")
        self.assertEqual(health["state"], "error")
        self.assertIn("encoded=False", health["last_error"])


class EventStoreHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        reset = getattr(api, "_reset_event_store_health", None)
        if reset is not None:
            reset()

    def tearDown(self) -> None:
        reset = getattr(api, "_reset_event_store_health", None)
        if reset is not None:
            reset()

    def test_record_event_failure_marks_store_unhealthy_without_raising(self) -> None:
        with (
            patch.object(
                api.operational_events,
                "record",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            patch.object(api.log, "warning") as warning,
        ):
            api._record_event(
                category="scheduler",
                action="tick",
                message="persist event",
            )

        snapshot = api._event_store_health_snapshot()
        self.assertFalse(snapshot["healthy"])
        self.assertEqual(snapshot["consecutive_failures"], 1)
        self.assertIn("database is locked", str(snapshot["last_error"]))
        self.assertIsNotNone(snapshot["last_failure_at"])
        warning.assert_called_once()

    def test_record_event_failure_warning_is_rate_limited(self) -> None:
        with (
            patch.object(
                api.operational_events,
                "record",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            patch.object(api.log, "warning") as warning,
        ):
            api._record_event(
                category="scheduler",
                action="tick",
                message="first failure",
            )
            api._record_event(
                category="scheduler",
                action="tick",
                message="second failure",
            )

        snapshot = api._event_store_health_snapshot()
        self.assertFalse(snapshot["healthy"])
        self.assertEqual(snapshot["consecutive_failures"], 2)
        warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
