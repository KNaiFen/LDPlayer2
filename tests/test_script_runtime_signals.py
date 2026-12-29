from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from ldplayer2_core.config import core_ops_to_raw, parse_core_ops
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from run_core_agent import CoreAgent
from tests.helpers import FakeCommands, make_config
from tests.test_core_agent_test_mode import test_config


class ScriptRuntimeSignalConfigTests(unittest.TestCase):
    def test_detection_mode_defaults_validates_and_is_capability_gated(self) -> None:
        self.assertEqual(parse_core_ops({}).runtime_detection_mode, "screenshot_only")
        self.assertEqual(parse_core_ops({"runtime_detection_mode": ""}).runtime_detection_mode, "screenshot_only")
        assisted = parse_core_ops({"runtime_detection_mode": "script_assisted"})
        self.assertEqual(core_ops_to_raw(assisted)["runtime_detection_mode"], "script_assisted")
        with self.assertRaisesRegex(ValueError, "runtime_detection_mode"):
            parse_core_ops({"runtime_detection_mode": "surprise"})

        config = make_config(str(Path(tempfile.gettempdir()) / "script-runtime-config.sqlite3"))
        core = replace(config.cores[0], ops=replace(config.cores[0].ops, runtime_detection_mode="script_assisted"))
        config = replace(config, cores=(core,))
        with patch("ldplayer2_core.remote_commands.PROJECT_ROOT", Path(tempfile.gettempdir())):
            registry = RemoteCoreRegistry(config)
            self.assertNotIn("runtime_detection_mode", registry.core_config_payload(core.id)["ops"])
            self.assertEqual(
                registry.core_config_payload(core.id, capabilities={"script_runtime_signals": True})["ops"][
                    "runtime_detection_mode"
                ],
                "script_assisted",
            )


class ScriptRuntimeSignalAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_assisted_poll_reads_both_files_once_and_deduplicates_state(self) -> None:
        config = test_config()
        config = replace(config, ops=replace(config.ops, runtime_detection_mode="script_assisted"))
        agent = CoreAgent(config, test_mode=False)
        self.addCleanup(agent.close)
        agent._adb_tcp_transport = None
        agent._active_raw_capturer = lambda: None
        agent._active_websocket = object()
        commands: list[list[str]] = []
        sent: list[dict] = []
        state = {"state": "waiting_idle", "reason": "next_day_wait", "run_id": "run-1", "seq": 2, "ts": 1798140000}

        async def run(argv, **kwargs):
            commands.append(argv)
            return "__LDP_SCRIPT_STATE__\n" + json.dumps(state)

        async def send(_ws, message):
            sent.append(message)

        agent.runtime.run = run
        agent._send_json = send
        self.assertFalse(await agent._poll_script_signal_once(7))
        self.assertFalse(await agent._poll_script_signal_once(7))
        self.assertEqual(len(commands), 2)
        shell = " ".join(commands[0])
        self.assertIn("ldp_signal.json", shell)
        self.assertIn("ldp_state.json", shell)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "core.node.script_signal")
        self.assertEqual(sent[0]["payload"]["signal"], "waiting_idle")

        state["state"] = "running"
        await agent._poll_script_signal_once(7)
        self.assertEqual(len(sent), 1)
        state["state"] = "waiting_idle"
        state["seq"] = 3
        await agent._poll_script_signal_once(7)
        self.assertEqual(len(sent), 2)

        # Dedup history must survive reboot/quit signal tracking reset so old ldp_state.json is never replayed.
        agent._clear_script_signal_tracking(7)
        agent._signal_run_started_at[7] = float(state["ts"] + 30)
        await agent._poll_script_signal_once(7)
        self.assertEqual(len(sent), 2)

        # Stale state older than 60s before run start is ignored and removed.
        agent._signal_run_started_at[7] = float(state["ts"] + 500)
        state["seq"] = 4
        state["ts"] -= 500
        await agent._poll_script_signal_once(7)
        self.assertEqual(len(sent), 2)
        self.assertTrue(any("rm" in cmd and "ldp_state.json" in " ".join(cmd) for cmd in commands))

        # Terminal completed state is removed after delivery.
        commands.clear()
        state["state"] = "completed"
        state["reason"] = "run_completed"
        state["seq"] = 5
        state["ts"] = int(agent._signal_run_started_at[7] + 10)
        await agent._poll_script_signal_once(7)
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1]["payload"]["signal"], "completed")
        self.assertTrue(any("rm" in cmd and "ldp_state.json" in " ".join(cmd) for cmd in commands))

    async def test_screenshot_only_ignores_stuck_signal_and_state(self) -> None:
        config = test_config()
        config = replace(config, ops=replace(
            config.ops, boot_flow=replace(config.ops.boot_flow, executor_package="com.xxexecutor.app"),
        ))
        agent = CoreAgent(config, test_mode=False)
        self.addCleanup(agent.close)
        agent._adb_tcp_transport = None
        agent._active_raw_capturer = lambda: None
        agent._active_websocket = object()
        sent: list[dict] = []

        async def run(_argv, **_kwargs):
            return '{"action":"reboot","reason":"script_stuck_loop_no_progress"}'

        async def send(_ws, message):
            sent.append(message)

        agent.runtime.run = run
        agent._send_json = send
        self.assertFalse(await agent._poll_script_signal_once(4))
        self.assertEqual(sent, [])

    async def test_stale_reboot_signal_is_removed_without_reporting(self) -> None:
        config = test_config()
        config = replace(config, ops=replace(
            config.ops, boot_flow=replace(config.ops.boot_flow, executor_package="com.xxexecutor.app"),
        ))
        agent = CoreAgent(config, test_mode=False)
        self.addCleanup(agent.close)
        agent._adb_tcp_transport = None
        agent._active_raw_capturer = lambda: None
        agent._active_websocket = object()
        agent._signal_run_started_at[3] = 2_000_000_000.0
        commands: list[list[str]] = []
        sent: list[dict] = []

        async def run(argv, **_kwargs):
            commands.append(argv)
            if "cat" in argv:
                return '{"action":"reboot","reason":"login_network_error","ts":1900000000}'
            return ""

        async def send(_ws, message):
            sent.append(message)

        agent.runtime.run = run
        agent._send_json = send
        self.assertFalse(await agent._poll_script_signal_once(3))
        self.assertEqual(sent, [])
        self.assertTrue(any("rm" in command for command in commands))

    async def test_record_and_managed_assisted_watches_poll_at_15_seconds_until_exit(self) -> None:
        for mode in ("record", "managed"):
            config = test_config()
            flow = replace(config.ops.boot_flow, mode=mode)
            config = replace(config, ops=replace(
                config.ops, runtime_detection_mode="script_assisted", boot_flow=flow,
            ))
            agent = CoreAgent(config, test_mode=False)
            agent._poll_script_signal_once = AsyncMock(return_value=False)
            agent._vbox_pids.get = AsyncMock(return_value=5)
            agent.runtime.process_by_pid = AsyncMock(return_value=object())
            agent._schedule_signal_watch(2, initial_delay_seconds=0)
            await asyncio.sleep(0.03)
            self.assertEqual(agent._poll_script_signal_once.await_count, 1)
            self.assertIn(2, agent._signal_watch_tasks)
            self.assertFalse(agent._signal_watch_tasks[2].done())
            agent.close()
            await asyncio.sleep(0)

    async def test_hot_switch_enables_and_cancels_record_mode_watch(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            config = test_config()
            agent = CoreAgent(config, config_path=Path(root) / "core_agent.json", test_mode=False)
            self.addCleanup(agent.close)
            agent.runtime.list2 = AsyncMock(return_value={})
            self.assertTrue(agent._handle_config_message({"payload": {"ops": {
                "runtime_detection_mode": "script_assisted",
            }}}))
            await asyncio.sleep(0.02)
            agent._schedule_signal_watch(6)
            self.assertIn(6, agent._signal_watch_tasks)
            self.assertTrue(agent._handle_config_message({"payload": {"ops": {
                "runtime_detection_mode": "screenshot_only",
            }}}))
            self.assertNotIn(6, agent._signal_watch_tasks)

    async def test_capture_preview_event_preview_uploads_lossless_png_with_flag(self) -> None:
        import numpy as np

        config = test_config()
        agent = CoreAgent(config, test_mode=False)
        self.addCleanup(agent.close)
        bgr = np.full((32, 48, 3), 120, dtype=np.uint8)

        class _FakeHostShm:
            async def capture_bgr(self, _node_id, **_kwargs):
                return bgr, 1

        agent._active_host_shm_capturer = lambda: _FakeHostShm()
        uploaded: list[tuple] = []

        def fake_upload(node_id, image_bytes, content_type, captured_at, event_preview, request_id):
            uploaded.append((node_id, image_bytes, content_type, event_preview, request_id))
            return {"uploaded": True, "event_preview": event_preview}

        agent._upload_preview = fake_upload
        result = await agent._capture_preview(
            5, {"quality": 80, "compression_mode": "core", "event_preview": True},
        )
        self.assertTrue(result["uploaded"])
        self.assertTrue(result.get("event_preview"))
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(uploaded[0][0], 5)
        self.assertTrue(uploaded[0][1].startswith(b"\x89PNG\r\n\x1a\n"), "event_preview must encode real PNG bytes even in core compression_mode")
        self.assertEqual(uploaded[0][2], "image/png")
        self.assertTrue(uploaded[0][3])

    async def test_capture_script_signal_preview_uses_valid_screenshot_name_stem(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            commands = FakeCommands(config)
            captured: list[dict] = []

            async def fake_capture_preview(node_id, **kwargs):
                captured.append({"node_id": node_id, **kwargs})
                return {"uploaded": True, "screenshot_name": kwargs["screenshot_name"], "captured_at": "2026-12-30T03:10:00+08:00"}

            commands.capture_preview = fake_capture_preview
            center = TaskCenter(commands=commands, config=config)
            self.addAsyncCleanup(center._settle_runtime_workers)
            node = center.nodes["default:1"]
            meta = await center._capture_script_signal_preview(node)
            self.assertEqual(len(captured), 1)
            self.assertTrue(captured[0]["event_preview"])
            self.assertTrue(meta["preview_uploaded"])
            self.assertEqual(meta["screenshot_name"], captured[0]["screenshot_name"])
            self.assertEqual(meta["screenshot_captured_at"], "2026-12-30T03:10:00+08:00")
            agent = CoreAgent(test_config(), test_mode=False)
            self.addCleanup(agent.close)
            normalized = agent._prepare_screenshot_payload(
                "capture_preview",
                {"screenshot_name": captured[0]["screenshot_name"], "event_preview": True},
                node.index,
            )
            self.assertEqual(normalized["screenshot_name"], captured[0]["screenshot_name"])


class ScriptRuntimeSignalRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_script_signal_dispatch_requires_capability_and_current_connection(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch(
            "ldplayer2_core.remote_commands.PROJECT_ROOT", Path(root),
        ):
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            registry = RemoteCoreRegistry(config)
            websocket = type("WebSocket", (), {"close": AsyncMock()})()
            connection = await registry.register(
                "default", websocket, capabilities={"script_runtime_signals": True},
            )
            observed: list[tuple[str, dict]] = []
            done = asyncio.Event()

            async def listener(core_id, payload):
                observed.append((core_id, payload))
                done.set()

            registry.node_script_signal_listener = listener
            payload = {"node_id": 2, "signal": "waiting_idle", "reason": "next_day_wait"}
            await registry.handle_message(connection, {"type": "core.node.script_signal", "payload": payload})
            await asyncio.wait_for(done.wait(), 1)
            self.assertEqual(observed, [("default", payload)])

            await registry.handle_message(connection, {"type": "core.node.script_signal", "payload": {
                "node_id": 2, "signal": "unknown",
            }})
            replacement = await registry.register(
                "default", type("WebSocket", (), {"close": AsyncMock()})(),
                capabilities={"script_runtime_signals": True},
            )
            await registry.handle_message(connection, {"type": "core.node.script_signal", "payload": payload})
            self.assertEqual(observed, [("default", payload)])

            test_conn = await registry.register(
                "default", type("WebSocket", (), {"close": AsyncMock()})(),
                capabilities={"script_runtime_signals": True, "test_mode": True},
            )
            await registry.handle_message(test_conn, {"type": "core.node.script_signal", "payload": payload})
            await asyncio.sleep(0.02)
            self.assertEqual(observed, [("default", payload)])
            await registry.close_connection_cleanup_tasks()
            await registry.unregister("default", test_conn)


class ScriptRuntimeSignalTaskCenterTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_idle_arms_priority_window_and_rejects_non_success_run(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            core = replace(config.cores[0], ops=replace(
                config.cores[0].ops, runtime_detection_mode="script_assisted",
            ))
            config = replace(config, cores=(core,))
            center = TaskCenter(commands=FakeCommands(config), config=config)
            self.addAsyncCleanup(center._settle_runtime_workers)
            center.lifecycle_state = "running"
            node = center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp()
            node.run_require_success = True
            node.run_source = "scheduler"
            node.death_time = datetime.now() + timedelta(minutes=10)
            center.request_replan = lambda _reason: None

            accepted = await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait", "run_id": "r1", "seq": 2,
            })
            self.assertTrue(accepted)
            window = center._script_priority_inspect[node.key]
            self.assertEqual(window.interval_seconds, 10.0)
            self.assertEqual(window.attempts, 0)
            self.assertLessEqual((window.next_due_at - window.armed_at).total_seconds(), 0)
            node.last_inspection_attempt_at = window.armed_at
            self.assertEqual(center._screenshot_due_at(node), window.next_due_at)
            center._advance_script_priority_inspect(node, window.armed_at + timedelta(seconds=1), "no_match")
            self.assertEqual(window.attempts, 1)
            self.assertEqual(window.next_due_at, window.armed_at + timedelta(seconds=11))

            node.run_require_success = False
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait", "run_id": "r1", "seq": 3,
            }))
            self.assertEqual(window.attempts, 1)
            events: list[dict] = []
            center.set_operational_event_recorder(lambda **event: events.append(event))
            self.assertIsNone(center._script_priority_window_for(node, now=window.expires_at + timedelta(seconds=1)))
            self.assertNotIn(node.key, center._script_priority_inspect)
            self.assertEqual(events[-1]["action"], "script_idle_done_unconfirmed")

    async def test_stale_script_signal_and_stuck_mode_gate(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            center = TaskCenter(commands=FakeCommands(config), config=config)
            self.addAsyncCleanup(center._settle_runtime_workers)
            center.lifecycle_state = "running"
            node = center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp()
            node.run_require_success = True
            node.run_source = "scheduler"
            node.death_time = datetime.now() + timedelta(minutes=10)
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait",
                "signal_ts": int(node.start_times - 180),
            }))
            self.assertFalse(await center.handle_core_node_reboot_request(
                "default", 1, "script_stuck_loop_no_progress", "stuck", signal_ts=int(node.start_times),
            ))
            core = replace(config.cores[0], ops=replace(
                config.cores[0].ops, runtime_detection_mode="script_assisted",
            ))
            center.config = replace(config, cores=(core,))
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait",
                "signal_ts": int(node.start_times - 180),
            }))
            node.run_source = "manual"
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait",
            }))
            node.run_source = "scheduler"
            center.admission.set_intercept(node.key)
            center.admission.restore_node_online(node.key)
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait",
            }))
            center.admission.release_confirmed_online(node.key)
            center.admission.set_intercept(node.key, active=False)
            center._boot_relogin_guard[node.key] = (
                center._boot_relogin_epoch(node), datetime.now() + timedelta(seconds=60),
            )
            self.assertFalse(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait",
            }))

    async def test_completed_signal_captures_and_settles_success(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            config = make_config(str(Path(root) / "metrics.sqlite3"))
            core = replace(config.cores[0], ops=replace(
                config.cores[0].ops, runtime_detection_mode="script_assisted",
            ))
            config = replace(config, cores=(core,))
            center = TaskCenter(commands=FakeCommands(config), config=config)
            self.addAsyncCleanup(center._settle_runtime_workers)
            center.lifecycle_state = "running"
            node = center.nodes["default:1"]
            node.status = True
            node.start_times = datetime.now().timestamp()
            node.run_require_success = True
            node.run_source = "scheduler"
            node.death_time = datetime.now() + timedelta(minutes=10)
            center._capture_script_signal_preview = AsyncMock(return_value={
                "screenshot_name": "script_event_1_123",
                "screenshot_captured_at": "2026-12-30T03:00:00+08:00",
                "preview_uploaded": True,
            })
            center._capture_script_trace = AsyncMock()
            center._settle_scheduled_quit = AsyncMock()
            events: list[dict] = []
            center.set_operational_event_recorder(lambda **event: events.append(event))

            self.assertTrue(await center.handle_core_node_script_signal("default", {
                "node_id": 1, "signal": "completed", "reason": "run_completed", "run_id": "r2", "seq": 4,
            }))
            center._capture_script_signal_preview.assert_awaited_once()
            center._capture_script_trace.assert_awaited_once()
            center._settle_scheduled_quit.assert_awaited_once()
            completed_events = [e for e in events if e["action"] == "script_run_completed"]
            self.assertEqual(len(completed_events), 1)
            self.assertTrue(completed_events[0]["payload"]["preview_uploaded"])
            self.assertEqual(completed_events[0]["payload"]["screenshot_name"], "script_event_1_123")

    async def test_priority_window_handles_invalid_baseline_and_second_frame_quit_success(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        core = replace(config.cores[0], ops=replace(
            config.cores[0].ops, runtime_detection_mode="script_assisted",
        ))
        config = replace(config, cores=(core,))
        commands = FakeCommands(config)
        center = TaskCenter(commands=commands, config=config)
        async def cleanup():
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()
        self.addAsyncCleanup(cleanup)
        center.lifecycle_state = "running"
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.run_require_success = True
        node.run_source = "scheduler"
        node.death_time = datetime.now() + timedelta(minutes=10)
        center.request_replan = lambda _reason: None
        conn = object()
        center._admission_connections = lambda: {"default": conn}

        self.assertTrue(await center.handle_core_node_script_signal("default", {
            "node_id": 1, "signal": "waiting_idle", "reason": "lintili_wait", "run_id": "r3", "seq": 2,
        }))
        window = center._script_priority_inspect[node.key]

        # 1) Invalid frame must still advance next_due_at by 10s (no 2s busy-loop).
        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": False, "frame_valid": False, "actions": [],
            "inspection": {"status": "skipped", "skipped_reason": "not_moved", "details": {}},
        })
        await center._capture_and_inspect_screen(node, "inv.png")
        self.assertEqual(window.attempts, 1)
        self.assertGreater(window.next_due_at, window.armed_at + timedelta(seconds=9))

        # 2) First valid frame without baseline builds baseline_only and advances another 10s.
        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True, "frame_valid": True, "actions": [{"type": "quit_success", "rule_id": "battle_finished"}],
            "inspection": {"status": "matched", "matched_rule_id": "battle_finished", "matched_action": "quit_success", "details": {}},
        })
        await center._capture_and_inspect_screen(node, "frame1.png")
        self.assertEqual(node.screenshot_before, "frame1.png")
        self.assertFalse(node.need_quit)
        self.assertEqual(window.attempts, 2)
        self.assertIn(node.key, center._script_priority_inspect)

        # 3) Second frame hits quit_success and clears the priority window.
        center._publish_detection_preview = AsyncMock()
        center._capture_script_trace = AsyncMock()
        await center._capture_and_inspect_screen(node, "frame2.png")
        self.assertTrue(node.need_quit)
        self.assertNotIn(node.key, center._script_priority_inspect)

    async def test_priority_window_suppresses_warn_and_prevents_false_threshold_reboot(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        core = replace(config.cores[0], ops=replace(
            config.cores[0].ops, runtime_detection_mode="script_assisted",
        ))
        config = replace(config, cores=(core,))
        commands = FakeCommands(config)
        center = TaskCenter(commands=commands, config=config)
        async def cleanup():
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()
        self.addAsyncCleanup(cleanup)
        center.lifecycle_state = "running"
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.run_require_success = True
        node.run_source = "scheduler"
        node.death_time = datetime.now() + timedelta(minutes=10)
        node.screenshot_before = "baseline.png"
        node.last_screen_time = datetime.now()
        node.last_inspection_attempt_at = node.last_screen_time
        node.last_valid_inspection_at = node.last_screen_time
        node.screenshot_warn = 1
        center.request_replan = lambda _reason: None
        conn = object()
        center._admission_connections = lambda: {"default": conn}

        self.assertTrue(await center.handle_core_node_script_signal("default", {
            "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait", "run_id": "r_warn", "seq": 2,
            "signal_ts": int(datetime.now().timestamp()),
        }))
        # Replaying the exact same run_id/seq across a reboot must be rejected by TaskCenter too.
        self.assertFalse(await center.handle_core_node_script_signal("default", {
            "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait", "run_id": "r_warn", "seq": 2,
            "signal_ts": int(datetime.now().timestamp()),
        }))

        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True, "frame_valid": True,
            "actions": [{"type": "warn", "amount": 2, "rule_id": "stable_unknown"}],
            "inspection": {
                "status": "matched", "matched_rule_id": "stable_unknown",
                "matched_action": "warn", "details": {},
            },
        })
        await center._capture_and_inspect_screen(node, "p1.png")
        await center._capture_and_inspect_screen(node, "p2.png")
        self.assertFalse(node.need_reboot)
        self.assertFalse(node.need_quit)
        self.assertEqual(node.screenshot_warn, 1)
        self.assertIn(node.key, center._script_priority_inspect)
        self.assertEqual(center._script_priority_inspect[node.key].attempts, 2)

        # Once regular cadence has actually elapsed, normal warn rules still work as usual.
        node.last_inspection_attempt_at = datetime.now() - timedelta(
            seconds=center.runtime.screenshot_interval_seconds + 5,
        )
        center._publish_detection_preview = AsyncMock()
        center._capture_script_trace = AsyncMock()
        await center._capture_and_inspect_screen(node, "regular.png")
        self.assertTrue(node.need_reboot)
        self.assertEqual(node.screenshot_warn, 0)
        self.assertNotIn(node.key, center._script_priority_inspect)

    async def test_priority_window_expired_capture_advances_and_invalid_frames_do_not_trigger_blind_alarm(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        core = replace(config.cores[0], ops=replace(
            config.cores[0].ops, runtime_detection_mode="script_assisted",
        ))
        config = replace(config, cores=(core,))
        commands = FakeCommands(config)
        center = TaskCenter(commands=commands, config=config)
        async def cleanup():
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()
        self.addAsyncCleanup(cleanup)
        center.lifecycle_state = "running"
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.run_require_success = True
        node.run_source = "scheduler"
        node.death_time = datetime.now() + timedelta(minutes=10)
        node.screenshot_before = "baseline.png"
        node.last_screen_time = datetime.now()
        node.last_inspection_attempt_at = node.last_screen_time
        node.last_valid_inspection_at = node.last_screen_time
        center.request_replan = lambda _reason: None
        conn = object()
        center._admission_connections = lambda: {"default": conn}
        events: list[dict] = []
        center.set_operational_event_recorder(lambda **event: events.append(event))

        self.assertTrue(await center.handle_core_node_script_signal("default", {
            "node_id": 1, "signal": "waiting_idle", "reason": "next_day_wait", "run_id": "r_exp", "seq": 2,
            "signal_ts": int(datetime.now().timestamp()),
        }))
        window = center._script_priority_inspect[node.key]

        # 1) Early-return capture_expired must advance next_due_at by 10s (no 2s busy-loop).
        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": False, "frame_valid": False, "actions": [],
            "inspection": {"status": "skipped", "skipped_reason": "capture_expired",
                           "details": {"reason_code": "capture_expired"}},
        })
        self.assertFalse(await center._capture_and_inspect_screen(node, "exp.png"))
        self.assertEqual(window.attempts, 1)
        self.assertGreater(window.next_due_at, window.armed_at + timedelta(seconds=9))

        # 2) Three consecutive invalid frames during priority_only must NOT trip inspection_unavailable or stale.
        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True, "frame_valid": False, "actions": [],
            "inspection": {"status": "skipped", "skipped_reason": "invalid_screenshot",
                           "details": {"reason_code": "invalid_frame", "now_size": 0,
                                       "capture_details": {"png_guest_bytes": 0, "png_host_bytes": 0}}},
        })
        for idx in range(3):
            await center._capture_and_inspect_screen(node, f"bad_{idx}.png")
        self.assertEqual(node.inspection_failures, 0)
        self.assertEqual(node.blind_empty_streak, 0)
        self.assertFalse(any(e["action"] == "inspection_unavailable" for e in events))

        # 3) Recovery frame immediately evaluates quit_success (not discarded as stale baseline_only).
        commands.screenshot_inspect = AsyncMock(return_value={
            "moved_to_host": True, "frame_valid": True,
            "actions": [{"type": "quit_success", "rule_id": "battle_finished"}],
            "inspection": {"status": "matched", "matched_rule_id": "battle_finished",
                           "matched_action": "quit_success", "details": {}},
        })
        center._publish_detection_preview = AsyncMock()
        center._capture_script_trace = AsyncMock()
        await center._capture_and_inspect_screen(node, "good_quit.png")
        self.assertTrue(node.need_quit)
        self.assertNotIn(node.key, center._script_priority_inspect)

    async def test_script_stuck_guardrails_budget_cooldown_fuse_yield_and_preview_failure(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        config = make_config(str(Path(root) / "metrics.sqlite3"))
        core = replace(config.cores[0], ops=replace(
            config.cores[0].ops, runtime_detection_mode="script_assisted",
        ))
        config = replace(config, cores=(core,))
        commands = FakeCommands(config)
        commands.running.add(("default", 1))
        center = TaskCenter(commands=commands, config=config)
        async def cleanup():
            await center._settle_runtime_workers()
            flush_sqlite_background_writes()
        self.addAsyncCleanup(cleanup)
        center.lifecycle_state = "running"
        node = center.nodes["default:1"]
        node.status = True
        node.start_times = datetime.now().timestamp()
        node.run_require_success = True
        node.run_source = "scheduler"
        original_death = datetime.now() + timedelta(minutes=15)
        node.death_time = original_death
        node.initial_death_time = original_death
        await center._running_indexes_by_core()
        center._capture_script_trace = AsyncMock()
        center._capture_script_signal_preview = AsyncMock(side_effect=TimeoutError("preview timeout"))

        # Preview timeout must not block reboot; death_time must not extend; proxy attribution must not fire.
        reboots_recorded: list[dict] = []
        original_record_reboot = center.metrics.record_reboot
        center.metrics.record_reboot = lambda key, **kw: (reboots_recorded.append(kw), original_record_reboot(key, **kw))[1]
        events: list[dict] = []
        center.set_operational_event_recorder(lambda **event: events.append(event))

        ok1 = await center.handle_core_node_reboot_request(
            "default", 1, "script_stuck_no_color_match", "no color 6m",
            run_id="r4", stage="L2", task="ShangDian", signal_ts=int(node.start_times),
            max_auto_reboots_per_run=1, cooldown_seconds=30.0,
        )
        self.assertTrue(ok1)
        self.assertEqual(node.death_time, original_death)
        self.assertEqual(node.core_auto_reboot_count, 1)
        self.assertEqual(len(reboots_recorded), 1)
        self.assertNotIn("proxy_route", reboots_recorded[0])
        reboot_events = [e for e in events if e["action"] == "core_auto_reboot"]
        self.assertEqual(len(reboot_events), 1)
        self.assertIs(reboot_events[0]["payload"]["preview_uploaded"], False)
        self.assertIn("TimeoutError", reboot_events[0]["payload"]["preview_publish_error"])

        # Within 30s cooldown, second request is suppressed.
        ok_cooldown = await center.handle_core_node_reboot_request(
            "default", 1, "script_stuck_no_color_match", "again",
            signal_ts=int(node.start_times), max_auto_reboots_per_run=2, cooldown_seconds=30.0,
        )
        self.assertFalse(ok_cooldown)
        self.assertEqual(node.core_auto_reboot_count, 1)

        # After cooldown, exceeding budget fuses and triggers controlled quit backoff.
        node.core_auto_reboot_last_at = datetime.now() - timedelta(seconds=60)
        center._settle_scheduled_quit = AsyncMock()
        ok_fuse = await center.handle_core_node_reboot_request(
            "default", 1, "script_stuck_navigation_lost", "lost nav",
            signal_ts=int(node.start_times), max_auto_reboots_per_run=1, cooldown_seconds=30.0,
        )
        self.assertFalse(ok_fuse)
        self.assertTrue(node.core_auto_reboot_fused)
        center._settle_scheduled_quit.assert_awaited_once()

        # Maintenance yield: awaiting maintenance exit yields instead of rebooting and consumes no budget.
        node.core_auto_reboot_fused = False
        node.core_auto_reboot_backoff_until = None
        node.core_auto_reboot_count = 0
        node.core_auto_reboot_last_at = None
        center._settle_scheduled_quit.reset_mock()
        center._maintenance_awaiting_node_exit = lambda _n: True
        ok_yield = await center.handle_core_node_reboot_request(
            "default", 1, "script_stuck_short_task_timeout", "short task timeout",
            signal_ts=int(node.start_times), max_auto_reboots_per_run=2, cooldown_seconds=30.0,
        )
        self.assertFalse(ok_yield)
        self.assertEqual(node.core_auto_reboot_count, 0)
        center._settle_scheduled_quit.assert_awaited_once()
        self.assertEqual(center._settle_scheduled_quit.await_args.args[3], "maintenance_yield")


if __name__ == "__main__":
    unittest.main()
