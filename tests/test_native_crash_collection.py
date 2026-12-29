from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend import api
from backend.native_crash import NativeCrashCollector, build_recent_mass_drops
from ldplayer2_core.diagnostics import DiagnosticStore, Redactor
from ldplayer2_core.guest_memory import inspect_vbox_crash_log
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from run_core_agent import CoreAgent, QUERY_COMMANDS
from tests.helpers import make_config


class NativeCrashCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_tail_fingerprint_reads_current_or_fresh_rotated_logs_without_returning_paths(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            logs = root / "headless" / "leidian2" / "Logs"
            logs.mkdir(parents=True)
            (logs / "VBox.log").write_text("normal shutdown\n", encoding="utf-8")
            rotated = logs / "VBox.log.1"
            rotated.write_text(
                "rtR3WinUnhandledXcptFilter: ExceptionCode=0xc0000005 Xcpt PC=0x00007ff01234 "
                "fault in amdvlk64.dll queue serial index=0xffffffff\n",
                encoding="utf-8",
            )
            found = inspect_vbox_crash_log(2, headless_root=root / "headless", fresh_window_seconds=300)
            self.assertIsNotNone(found)
            self.assertTrue(found.crashed)
            self.assertEqual(found.exception_code, "0xc0000005")
            self.assertEqual(found.xcpt_pc, "0x00007ff01234")
            self.assertEqual(found.fault_module, "amdvlk64.dll")
            self.assertEqual(found.queue_serial_index, "0xffffffff")
            self.assertEqual(found.log_name, "VBox.log.1")
            self.assertFalse(hasattr(found, "log_path"))
            old = rotated.stat().st_mtime - 600
            os.utime(rotated, (old, old))
            self.assertIsNone(inspect_vbox_crash_log(2, headless_root=root / "headless", fresh_window_seconds=300))

    def test_only_fresh_logs_from_the_latest_runtime_directory_can_match(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        headless = root / "headless"
        current = headless / "leidian2/Logs/VBox.log"
        old = root / "vms/leidian2/Logs/VBox.log"
        current.parent.mkdir(parents=True)
        old.parent.mkdir(parents=True)
        current.write_text("normal shutdown", encoding="utf-8")
        old.write_text("FatalError in old.dll", encoding="utf-8")
        now = datetime.now().timestamp()
        os.utime(current, (now - 1, now - 1))
        stale = now - 10 * 86400
        os.utime(old, (stale, stale))
        self.assertIsNone(inspect_vbox_crash_log(2, headless_root=headless, install_dir=root))
        self.assertIsNone(inspect_vbox_crash_log(2, install_dir=root))
        self.assertEqual(inspect_vbox_crash_log(2, install_dir=root, fresh_window_seconds=0).fault_module, "old.dll")
        os.utime(old, (now - 5, now - 5))
        self.assertIsNone(inspect_vbox_crash_log(2, headless_root=headless, install_dir=root))
        os.utime(old, (now, now))
        self.assertEqual(inspect_vbox_crash_log(2, headless_root=headless, install_dir=root).fault_module, "old.dll")

    async def test_query_boundary_and_per_node_isolation(self):
        command = "inspect_vbox_crash_logs"
        self.assertIn(command, QUERY_COMMANDS)
        agent = SimpleNamespace(test_mode=True)
        for data in ({"node_ids": [0], "path": "x"}, {"node_ids": [True]}, {"node_ids": [-1]},
                     {"node_ids": list(range(9))}, {"node_ids": "0"}, {"node_ids": [1], "fresh_window_seconds": True},
                     {"node_ids": [1], "fresh_window_seconds": 601}, {"node_ids": [1], "fresh_window_seconds": -1}):
            with self.assertRaises(ValueError):
                await CoreAgent._handle_command(agent, command, data)
        self.assertEqual(await CoreAgent._handle_command(agent, command, {"node_ids": [0]}),
                         {"ok": True, "test_mode": True, "supported": False, "items": []})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        agent.test_mode = False
        agent.runtime = SimpleNamespace(kit=lambda: SimpleNamespace(work=root, install=root))
        (root / "vms/leidian0/Logs/VBox.log").mkdir(parents=True)
        current = root / "vms/leidian2/Logs/VBox.log"
        current.parent.mkdir(parents=True)
        current.write_bytes(b"QueueSerialIndex=91\n\xffExceptionCode: c0000005\nXcpt PC: 0x1234 C:\\private\\libGLESv2.DLL")
        self.assertIsNone(inspect_vbox_crash_log(2, install_dir=root, max_tail_bytes=10))
        result = await CoreAgent._handle_command(agent, command, {"node_ids": [0, 1, 2, 2]})
        error, clean, crash = result["items"]
        self.assertEqual(error["error_code"], "inspection_failed")
        self.assertFalse(clean["crashed"])
        self.assertEqual(crash["fault_module"], "libGLESv2.DLL")
        self.assertEqual(crash["queue_serial_index"], "91")
        self.assertNotIn("private", str(result))

    async def test_collector_records_aggregate_and_node_diagnostics_without_blocking_trigger(self) -> None:
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            config = make_config(str(root / "metrics.sqlite3"))
            events = OperationalEventStore(root / "events.sqlite3")
            diagnostics = DiagnosticStore(root / "diagnostics.sqlite3", Redactor(config))
            stack.callback(diagnostics.close)

            class Registry:
                def __init__(self):
                    self.connection = SimpleNamespace(capabilities={})
                    self.connections = {"core-a": self.connection}
                    self.request_args = None

                def is_current_connection(self, value):
                    return value is self.connection

                async def request(self, core_id, command, payload, timeout, *, expected_connection):
                    self.request_args = (core_id, command, payload, timeout, expected_connection)
                    return {"ok": True, "supported": True, "items": [
                        {"node_id": 1, "crashed": True, "exception_code": "0xc0000005",
                         "fault_module": "amdvlk64.dll", "xcpt_pc": "0x1", "queue_serial_index": "0xffffffff",
                         "log_name": "VBox.log", "log_mtime_ns": 7, "summary_line": "private body"},
                        {"node_id": 2, "crashed": False},
                    ]}

            registry = Registry()
            collector = NativeCrashCollector(registry, lambda: events, diagnostics)
            trigger_at = datetime.now(timezone.utc).replace(microsecond=0)
            keys = [f"core-a:{index}" for index in range(1, 8)]
            with patch.object(api, "operational_events", events), patch.object(api, "native_crash_collector", collector):
                api._record_event(
                    category="core", action="core_mass_drop_detected", core_id="core-a", message="drop",
                    payload={"node_keys": keys, "occurred_at_utc": trigger_at.isoformat().replace("+00:00", "Z"),
                             "suddenly_missing": 7, "logical_running": 10},
                )
                self.assertIsNone(registry.request_args)
                await asyncio.to_thread(flush_sqlite_background_writes)
            trigger = events.list(actions=("core_mass_drop_detected",))[0]
            await asyncio.gather(*tuple(collector._tasks))
            collector.schedule_event(trigger, registry.connection)
            self.assertFalse(collector._tasks)
            self.assertEqual(registry.request_args[1:4], (
                "inspect_vbox_crash_logs", {"node_ids": [1, 2, 3, 4, 5], "fresh_window_seconds": 300}, 3.0,
            ))
            diagnosis = events.list(actions=("native_crash_diagnosis",), limit=5)[0]
            self.assertEqual(diagnosis["payload"]["trigger_event_id"], trigger["id"])
            self.assertEqual(events.count(actions=("native_crash_diagnosis",)), 1)
            self.assertEqual(diagnosis["payload"]["hit_count"], 1)
            self.assertEqual(diagnosis["payload"]["modules"], {"amdvlk64.dll": 1})
            self.assertNotIn("summary_line", diagnosis["payload"]["node_hits"][0])
            self.assertNotIn("log_path", diagnosis["payload"]["node_hits"][0])
            self.assertTrue(diagnostics.flush().result(timeout=3))
            summary = build_recent_mass_drops(events, now=trigger_at + timedelta(minutes=1))
            self.assertEqual(summary["cores"][0]["crash_summary"]["hit_count"], 1)
            diagnostic_rows = diagnostics.query(filters={}, limit=10, cursor=None, aggregate=False)["items"]
            self.assertEqual(len(diagnostic_rows), 1)
            self.assertEqual(diagnostic_rows[0]["subsystem"], "native_crash")
            await collector.close()

    async def test_event_store_failure_still_emits_each_hit_and_propagates(self):
        registry = SimpleNamespace(is_current_connection=lambda _: True, request=AsyncMock(return_value={
            "ok": True, "items": [{"node_id": node, "crashed": node != 2} for node in (1, 2, 3)],
        }))
        events = Mock()
        events.record.side_effect = OSError("event store unavailable")
        diagnostics = Mock()
        collector = NativeCrashCollector(registry, lambda: events, diagnostics)
        trigger = dict(id=1, action="core_mass_drop_detected", core_id="default", payload={},
                       created_at=datetime.now(timezone.utc).isoformat())
        with self.assertRaisesRegex(OSError, "event store unavailable"):
            await collector._collect(trigger, [1, 2, 3], object())
        self.assertEqual([call.args[0]["node_id"] for call in diagnostics.emit.call_args_list], [1, 3])

    async def test_offline_core_is_skipped(self) -> None:
        events = OperationalEventStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.sqlite3")

        class Registry:
            connections = {}

            def is_current_connection(self, _value):
                return False

        collector = NativeCrashCollector(Registry(), lambda: events, SimpleNamespace())
        self.assertIsNone(collector.on_recorded("scheduler_relaunch", "core-a"))
        self.assertEqual(events.list(actions=("native_crash_diagnosis",), limit=5), [])
        await collector.close()

    async def test_relaunch_switch_and_shutdown_discard_late_results(self):
        connection = SimpleNamespace(capabilities={})
        started = asyncio.Event()
        release = asyncio.Event()
        live = {"core-a": connection}

        async def query(core_id, command, payload, **kwargs):
            self.assertEqual(payload["node_ids"], [0])
            started.set()
            await release.wait()
            return {"ok": True, "items": [{"node_id": 0, "crashed": True}]}

        registry = SimpleNamespace(connections=live, request=query,
                                   is_current_connection=lambda conn: live["core-a"] is conn)
        events = OperationalEventStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.sqlite3")
        collector = NativeCrashCollector(registry, lambda: events, None)
        event = events.record(category="core", action="scheduler_relaunch", message="restart", core_id="core-a", node_id=0)
        collector.schedule_event(event, connection)
        await asyncio.wait_for(started.wait(), timeout=2)
        live["core-a"] = object()
        release.set()
        await asyncio.gather(*tuple(collector._tasks))
        live["core-a"] = connection
        release.clear()
        started.clear()
        collector.schedule_event({**event, "id": 2}, connection)
        await asyncio.wait_for(started.wait(), timeout=2)
        await collector.close()
        self.assertFalse(collector._tasks)
        self.assertEqual(events.count(actions=("native_crash_diagnosis",)), 0)


if __name__ == "__main__":
    unittest.main()
