from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from backend.api import _validate_console
from ldplayer2_core.config import parse_config
from ldplayer2_core.guest_maintenance import GuestMaintenance
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreRegistry
from ldplayer2_core.script_traces import ScriptTraceStore, format_trace_text, parse_trace_lines
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config


class ScriptTraceTests(unittest.TestCase):
    def test_config_defaults_and_rejects_invalid_script_trace_values(self):
        fixture = Path(__file__).parent / "fixtures" / "config.test.json"
        raw = json.loads(fixture.read_text(encoding="utf-8"))
        raw["console"]["metrics_db"] = "data/ldplayer2_metrics.sqlite3"
        raw["console"]["frontend_dist"] = "frontend/dist"
        names = {
            "script_trace_abnormal_enabled": True,
            "script_trace_abnormal_retention_days": 7,
            "script_trace_abnormal_max_mb": 200,
            "script_trace_completed_enabled": True,
            "script_trace_completed_retention_days": 3,
            "script_trace_completed_max_mb": 100,
        }
        for name in names:
            raw["console"].pop(name, None)
        parsed = parse_config(raw).console
        for name, expected in names.items():
            self.assertEqual(getattr(parsed, name), expected)

        current = json.loads(fixture.read_text(encoding="utf-8"))["console"]
        current.update(names)
        for name in names:
            for invalid in ((False, 0, -1, True, 1.5) if name.endswith(("days", "max_mb")) else ("true", 1, None)):
                bad = dict(names)
                bad[name] = invalid
                with self.subTest(name=name, value=invalid):
                    with self.assertRaises(ValueError):
                        _validate_console(bad, current)
                    invalid_raw = json.loads(fixture.read_text(encoding="utf-8"))
                    invalid_raw["console"]["metrics_db"] = "data/ldplayer2_metrics.sqlite3"
                    invalid_raw["console"]["frontend_dist"] = "frontend/dist"
                    invalid_raw["console"].update(bad)
                    with self.assertRaises(ValueError):
                        parse_config(invalid_raw)

    def test_parse_filters_comma_separated_kinds_and_ignores_bad_lines(self):
        lines = ["", "{bad", json.dumps({"task": "AoZhan", "k": "click,color"}),
                 json.dumps({"task": "other", "k": "color"})]
        self.assertEqual(parse_trace_lines(lines, task="AoZhan", kind="color", tail_lines=1),
                         [{"task": "AoZhan", "k": "click,color"}])

    def test_text_format_uses_real_lua_trace_fields(self):
        entries = [
            {"t": "12:00:00", "ts": 1, "seq": 7, "dt": 12, "task": "AoZhan", "k": "click", "x": 12, "y": 34, "src": "battle"},
            {"t": "12:00:01", "task": "AoZhan", "k": "swipe", "dir": "left", "x": 1, "y": 2, "dist": 50, "dur": 300},
            {"t": "12:00:02", "task": "AoZhan", "k": "color", "id": 3, "name": "boss", "hit": True, "x": 4, "y": 5, "cost": 20, "n": 2, "dur": 80},
            {"t": "12:00:03", "task": "AoZhan", "k": "wait", "ms": 100, "act": 80, "n": 2},
            {"t": "12:00:04", "task": "AoZhan", "k": "guard", "tag": "hp", "detail": "low"},
            {"t": "12:00:05", "task": "AoZhan", "k": "hud", "text": "ready", "n": 2},
            {"t": "12:00:06", "task": "AoZhan", "k": "toast", "text": "done"},
            {"t": "12:00:07", "task": "AoZhan", "k": "run", "ev": "start", "trigger": "manual", "status": "ok", "reason": "go", "dur": 9},
            {"t": "12:00:08", "task": "AoZhan", "k": "task", "ev": "finish", "status": "ok"},
        ]
        text = format_trace_text({"core_id": "Core_1", "node_id": 13, "source": "live"}, entries)
        self.assertIn("# Core_1:13 | source=live", text)
        for expected in ("12:00:00 #7 [AoZhan] click (12,34) battle", "swipe left (1,2) dist=50 300ms",
                         "color #3 boss HIT @(4,5) 20ms (x2, 80ms)", "wait req=100ms act=80ms (x2)",
                         "guard hp: low", "hud ready (x2)", "toast done", "run start trigger=manual status=ok reason=go dur=9",
                         "task finish status=ok"):
            self.assertIn(expected, text)

    def test_snapshot_atomic_metadata_pruning_missing_file_and_path_rejection(self):
        with TemporaryDirectory() as directory:
            store = ScriptTraceStore(directory)
            captured = datetime.now().astimezone()
            sid = store.save_snapshot(core_id="default", node_id=1, category="abnormal", reason="reboot",
                rule_id="r1", screenshot_name="shot-1", captured_at=captured, lines=['{"task":"x"}'])
            row = store._rows()[0]
            path = Path(row["filename"])
            self.assertTrue(path.is_file())
            self.assertFalse(path.with_suffix(path.suffix + ".tmp").exists())
            self.assertEqual(store.get_snapshot("default", 1, sid)["meta"]["rule_id"], "r1")
            with self.assertRaises(ValueError):
                store.save_snapshot(core_id="default", node_id=1, category="abnormal", reason="bad",
                                    lines=[], snapshot_id="../../escape")
            path.unlink()
            self.assertIsNone(store.get_snapshot("default", 1, sid))
            self.assertEqual(store._rows(), [])

    def test_categories_prune_independently_even_when_disabled(self):
        with TemporaryDirectory() as directory:
            store = ScriptTraceStore(directory)
            old = datetime.now().astimezone() - timedelta(days=5)
            stale = store.save_snapshot(core_id="default", node_id=1, category="abnormal", reason="old", lines=["x"], captured_at=old)
            kept = store.save_snapshot(core_id="default", node_id=1, category="completed", reason="new", lines=["y"])
            settings = SimpleNamespace(script_trace_abnormal_enabled=False, script_trace_abnormal_retention_days=1,
                script_trace_abnormal_max_mb=10, script_trace_completed_enabled=True,
                script_trace_completed_retention_days=30, script_trace_completed_max_mb=10)
            store.prune(settings)
            self.assertIsNone(store.get_snapshot("default", 1, stale))
            self.assertIsNotNone(store.get_snapshot("default", 1, kept))

    def test_event_matching_does_not_overwrite_same_node_events(self):
        with TemporaryDirectory() as directory:
            store = ScriptTraceStore(directory)
            now = datetime.now().astimezone()
            first = store.save_snapshot(core_id="default", node_id=1, category="abnormal", reason="a",
                screenshot_name="shot-a", captured_at=now, lines=[])
            second = store.save_snapshot(core_id="default", node_id=1, category="completed", reason="b",
                screenshot_name="shot-b", captured_at=now + timedelta(seconds=90), lines=[])
            matches = store.find_snapshots_for_events([
                {"event_id": "a", "core_id": "default", "node_id": 1, "screenshot_name": "shot-a", "captured_at": None},
                {"event_id": "b", "core_id": "default", "node_id": 1, "screenshot_name": "shot-b", "captured_at": None},
                {"event_id": "near", "core_id": "default", "node_id": 1, "screenshot_name": None,
                 "captured_at": (now + timedelta(seconds=40)).isoformat()},
            ])
            self.assertEqual(matches["a"]["snapshot_id"], first)
            self.assertEqual(matches["b"]["snapshot_id"], second)
            self.assertEqual(matches["near"]["snapshot_id"], first)

    def test_guest_read_slots_crlf_truncation_and_missing_directory(self):
        async def run(command, **kwargs):
            self.assertIn("wc -c", command[-1])
            return ("__DIR__/storage/public\r\n__SLOT0_SIZE__19__\r\n"
                    '{"seq":2,"ts":"b"}\r\n{"seq":1,"ts":"a"}\r\n__END_SLOT__\r\n'
                    '__SLOT1_SIZE__19__\r\n{"seq":1,"ts":"a"}\r\n__END_SLOT__')
        result = asyncio.run(GuestMaintenance("adb", 0, run).read_script_trace())
        self.assertEqual([json.loads(line)["seq"] for line in result["lines"]], [1, 2])
        self.assertTrue(result["exists"])
        self.assertFalse(result["truncated"])

        async def absent(command, **kwargs):
            return "__DIR__\n__SLOT0_SIZE__0__\n\n__END_SLOT__\n__SLOT1_SIZE__0__\n\n__END_SLOT__"
        empty = asyncio.run(GuestMaintenance("adb", 0, absent).read_script_trace())
        self.assertFalse(empty["exists"])
        self.assertEqual(empty["lines"], [])

        with self.assertRaises(ValueError):
            asyncio.run(GuestMaintenance("adb", 0, run).read_script_trace(executor_package="../../bad"))

    def test_guest_read_drops_partial_head_only_when_wc_reports_truncation(self):
        async def run(command, **kwargs):
            return '__DIR__/x\n__SLOT0_SIZE__5000__\n{"seq":0}\n{"seq":1}\n__END_SLOT__\n__SLOT1_SIZE__0__\n\n__END_SLOT__'
        result = asyncio.run(GuestMaintenance("adb", 0, run).read_script_trace(max_bytes=1024))
        self.assertTrue(result["truncated"])
        self.assertEqual([json.loads(line)["seq"] for line in result["lines"]], [1])

    def test_guest_read_does_not_splice_older_slot_when_newer_slot_is_truncated(self):
        async def run(command, **kwargs):
            return (
                '__DIR__/x\n'
                '__SLOT0_SIZE__5000__\n{"seq":49}\n{"seq":50}\n__END_SLOT__\n'
                '__SLOT1_SIZE__5000__\n{"seq":70}\n{"seq":71}\n{"seq":72}\n__END_SLOT__'
            )
        result = asyncio.run(GuestMaintenance("adb", 0, run).read_script_trace(max_bytes=1024))
        self.assertTrue(result["truncated"])
        self.assertEqual([json.loads(line)["seq"] for line in result["lines"]], [71, 72])


class TaskCenterScriptTraceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = self.enterContext(TemporaryDirectory())
        self.config = make_config(str(Path(self.root) / "metrics.sqlite3"))
        self.store = ScriptTraceStore(self.root)
        self.commands = FakeCommands(self.config)
        self.commands.paths = self.config.paths
        self.commands.read_script_trace = AsyncMock(return_value={
            "ok": True,
            "node_running": True,
            "exists": True,
            "lines": [json.dumps({"seq": 1, "t": "16:00:00", "task": "AoZhan", "k": "click", "x": 1050, "y": 636})],
            "total_bytes": 78,
            "truncated": False,
        })
        self.commands.publish_screenshot_preview = AsyncMock(return_value={"uploaded": True})
        self.center = TaskCenter(commands=self.commands, config=self.config)
        self.center.script_trace_store = self.store

        async def cleanup():
            await self.center._settle_runtime_workers()
            flush_sqlite_background_writes()

        self.addAsyncCleanup(cleanup)

    async def test_screenshot_inspect_captures_completed_and_abnormal_with_rule_id_and_debounce(self):
        node = self.center.nodes["default:1"]
        node.status = True
        node.screenshot_before = "1_100"
        node.screenshot_now = "1_100"
        captured_at = datetime.now().astimezone().isoformat()
        self.commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True,
            "captured_at": captured_at,
            "actions": [{"type": "quit_success", "rule_id": "stable_battle_finished"}],
            "inspection": {
                "status": "matched",
                "matched_rule_id": "stable_battle_finished",
                "matched_action": "quit_success",
                "actions": [{"type": "quit_success", "rule_id": "stable_battle_finished"}],
                "matches": [],
                "details": {},
            },
        })
        result1 = await self.center._screenshot_for_actor(node, {"screenshot_name": "1_101", "inspect": True})
        self.assertTrue(result1["moved_to_host"])
        completed = self.store.list_snapshots(core_id="default", node_id=1, category="completed")
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["reason"], "quit_success")
        self.assertEqual(completed[0]["rule_id"], "stable_battle_finished")
        self.assertEqual(completed[0]["screenshot_name"], "1_101")

        # 15s debounce suppresses duplicate capture for same (core, node, category)
        await self.center._capture_script_trace(node, category="completed", reason="quit_success", screenshot_name="1_102")
        self.assertEqual(len(self.store.list_snapshots(core_id="default", node_id=1, category="completed")), 1)

        # Abnormal category is independent of completed debounce
        self.commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True,
            "captured_at": captured_at,
            "actions": [{"type": "reboot", "rule_id": "stable_unknown"}],
            "inspection": {
                "status": "matched",
                "matched_rule_id": "stable_unknown",
                "matched_action": "reboot",
                "actions": [{"type": "reboot", "rule_id": "stable_unknown"}],
                "matches": [],
                "details": {},
            },
        })
        await self.center._screenshot_for_actor(node, {"screenshot_name": "1_103", "inspect": True})
        abnormal = self.store.list_snapshots(core_id="default", node_id=1, category="abnormal")
        self.assertEqual(len(abnormal), 1)
        self.assertEqual(abnormal[0]["reason"], "reboot")
        self.assertEqual(abnormal[0]["rule_id"], "stable_unknown")
        self.assertEqual(abnormal[0]["screenshot_name"], "1_103")

    async def test_timeout_splits_category_by_require_success_and_toggle_off_is_noop(self):
        node1 = self.center.nodes["default:1"]
        node1.status = True
        node1.run_require_success = True
        with patch.object(self.center, "_quit_node", new=AsyncMock(return_value=True)):
            await self.center._settle_scheduled_quit(node1, None, self.center._actor_for("default:1").state_version, "timeout")
        abnormal = self.store.list_snapshots(core_id="default", node_id=1, category="abnormal")
        self.assertEqual(len(abnormal), 1)
        self.assertEqual(abnormal[0]["reason"], "timeout")

        node2 = self.center.nodes["default:2"]
        node2.status = True
        node2.run_require_success = False
        with patch.object(self.center, "_quit_node", new=AsyncMock(return_value=True)):
            await self.center._settle_scheduled_quit(node2, None, self.center._actor_for("default:2").state_version, "timeout")
        completed = self.store.list_snapshots(core_id="default", node_id=2, category="completed")
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["reason"], "scheduled_timeout_completed")

        # Toggle off abnormal capture -> no-op
        self.center.config = replace(self.center.config, console=replace(self.center.config.console, script_trace_abnormal_enabled=False))
        self.center._script_trace_last_captured.clear()
        self.commands.read_script_trace.reset_mock()
        saved = await self.center._capture_script_trace(node1, category="abnormal", reason="timeout")
        self.assertIsNone(saved)
        self.commands.read_script_trace.assert_not_awaited()

    async def test_core_reboot_request_captures_abnormal_and_rpc_error_does_not_block(self):
        node = self.center.nodes["default:1"]
        self.center.lifecycle_state = "running"
        node.status = True
        node.start_times = 100.0
        node.run_source = "scheduler"
        node.death_time = datetime.now() + timedelta(minutes=20)
        with patch.object(self.center, "_reboot_node", new=AsyncMock(return_value=True)) as reboot_mock:
            accepted = await self.center.handle_core_node_reboot_request("default", 1, "login_network_error", "timeout")
        self.assertTrue(accepted)
        reboot_mock.assert_awaited_once()
        abnormal = self.store.list_snapshots(core_id="default", node_id=1, category="abnormal")
        self.assertEqual(len(abnormal), 1)
        self.assertEqual(abnormal[0]["reason"], "core_reboot:login_network_error")

        # Failing RPC must never raise or block capture helper
        self.center._script_trace_last_captured.clear()
        self.commands.read_script_trace = AsyncMock(side_effect=TimeoutError("adb stalled"))
        self.assertIsNone(await self.center._capture_script_trace(node, category="abnormal", reason="reboot"))


class ScriptTraceApiTests(unittest.TestCase):
    def test_script_trace_http_endpoints_auth_filters_fallback_and_stuck_preview_linkage(self):
        with TemporaryDirectory() as directory:
            config = make_config(str(Path(directory) / "metrics.sqlite3"))
            store = ScriptTraceStore(directory)
            center = TaskCenter(commands=FakeCommands(config), config=config)
            center.script_trace_store = store
            op_events = OperationalEventStore(Path(directory) / "operational.sqlite3", retention=100)
            now = datetime.now().astimezone()
            trace_lines = [
                json.dumps({"seq": 10, "ts": int(now.timestamp()), "t": "16:10:00", "dt": 100, "task": "AoZhan", "k": "click", "x": 1050, "y": 636, "src": "AoZhan.lua:46"}),
                json.dumps({"seq": 11, "ts": int(now.timestamp()), "t": "16:10:02", "dt": 2100, "task": "AoZhan", "k": "color", "id": 171, "name": "鏖战买次", "hit": True, "cost": 18}),
                json.dumps({"seq": 12, "ts": int(now.timestamp()), "t": "16:10:03", "dt": 3100, "task": "AoZhan", "k": "guard", "tag": "aozhan_diamond_modal", "detail": "cancel_and_exit"}),
                json.dumps({"seq": 13, "ts": int(now.timestamp()), "t": "16:10:04", "dt": 4100, "task": "BaoZou", "k": "wait", "ms": 1000, "act": 1800}),
            ]
            sid = store.save_snapshot(
                core_id="default", node_id=1, category="abnormal", reason="threshold_reboot",
                rule_id="stable_unknown", screenshot_name="1_9001", captured_at=now, lines=trace_lines,
            )
            center.metrics.record_detection_event(
                core_id="default", node_id=1, node_key="default:1",
                screenshot_name="1_9001", previous_screenshot_name="1_9000",
                result="threshold_reboot", matched_rule_id="stable_unknown", matched_action="reboot",
                warning_before=1, warning_after=0, need_quit=False, need_reboot=True,
                need_click=None, skipped_reason=None, details={"captured_at": now.isoformat()}, when=now,
            )

            live_conn = CoreConnection("default", websocket=None, capabilities={"script_trace": True})
            registry = RemoteCoreRegistry(config=config)
            registry.connections["default"] = live_conn
            registry.is_current_connection = lambda conn: conn is live_conn
            registry.request = AsyncMock(return_value={
                "ok": True, "node_running": True, "exists": True,
                "lines": trace_lines, "total_bytes": 420, "truncated": True,
            })

            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", center),
                patch.object(api, "operational_events", op_events),
                patch.object(api, "script_trace_store", store),
                patch.object(api, "core_registry", registry),
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    # 1. Auth required
                    self.assertEqual(client.get("/ops/cores/default/nodes/1/script-trace").status_code, 401)
                    self.assertEqual(client.get("/ops/cores/default/script-traces/snapshots").status_code, 401)
                    headers = auth_headers(client)

                    # 2. Live read + truncated propagation + comma kind & task filtering
                    live_resp = client.get(
                        "/ops/cores/default/nodes/1/script-trace?source=live&task=AoZhan&kind=click,guard",
                        headers=headers,
                    )
                    self.assertEqual(live_resp.status_code, 200, live_resp.text)
                    body = live_resp.json()
                    self.assertEqual(body["source"], "live")
                    self.assertTrue(body["online"])
                    self.assertTrue(body["capability_supported"])
                    self.assertTrue(body["stats"]["truncated"])
                    self.assertEqual([e["k"] for e in body["entries"]], ["click", "guard"])
                    for snap in body["snapshots"]:
                        self.assertNotIn("filename", snap)
                        self.assertNotIn("captured_at_ts", snap)

                    # 3. Text format response
                    text_resp = client.get(
                        f"/ops/cores/default/nodes/1/script-trace?source=snapshot&snapshot_id={sid}&format=text",
                        headers=headers,
                    )
                    self.assertEqual(text_resp.status_code, 200)
                    self.assertTrue(text_resp.headers["content-type"].startswith("text/plain"))
                    self.assertIn("aozhan_diamond_modal: cancel_and_exit", text_resp.text)

                    # 4. Invalid snapshot_id -> 422; nonexistent -> 404
                    self.assertEqual(
                        client.get("/ops/cores/default/nodes/1/script-trace?snapshot_id=../../bad", headers=headers).status_code,
                        422,
                    )
                    self.assertEqual(
                        client.get("/ops/cores/default/nodes/1/script-trace?snapshot_id=nonexistent12345", headers=headers).status_code,
                        404,
                    )

                    # 5. source=auto falls back to latest snapshot when live returns empty lines
                    registry.request = AsyncMock(return_value={
                        "ok": True, "node_running": True, "exists": False,
                        "lines": [], "total_bytes": 0, "truncated": False,
                    })
                    auto_resp = client.get("/ops/cores/default/nodes/1/script-trace?source=auto", headers=headers)
                    self.assertEqual(auto_resp.status_code, 200)
                    self.assertEqual(auto_resp.json()["source"], "snapshot")
                    self.assertEqual(auto_resp.json()["snapshot"]["snapshot_id"], sid)

                    # 6. Snapshots list + dual-category storage summary
                    list_resp = client.get("/ops/cores/default/script-traces/snapshots?category=abnormal", headers=headers)
                    self.assertEqual(list_resp.status_code, 200)
                    list_body = list_resp.json()
                    self.assertEqual(len(list_body["items"]), 1)
                    self.assertEqual(list_body["storage"]["abnormal"]["count"], 1)
                    self.assertEqual(list_body["storage"]["completed"]["count"], 0)

                    # 7. Stuck previews attaches trace_snapshot_id & trace_category
                    day_str = now.date().isoformat()
                    stuck_resp = client.get(f"/dashboard/stuck-previews?start_day={day_str}&end_day={day_str}", headers=headers)
                    self.assertEqual(stuck_resp.status_code, 200, stuck_resp.text)
                    events = [e for n in stuck_resp.json()["nodes"] for e in n["events"]]
                    matched = [e for e in events if e["screenshot_name"] == "1_9001"]
                    self.assertEqual(len(matched), 1)
                    self.assertEqual(matched[0]["trace_snapshot_id"], sid)
                    self.assertEqual(matched[0]["trace_category"], "abnormal")


if __name__ == "__main__":
    unittest.main()
