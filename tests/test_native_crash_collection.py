from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
from time import perf_counter, time as wall_time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from backend import api
from backend.native_crash import NativeCrashCollector, _node_hits, build_recent_mass_drops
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

    async def test_real_layout_reads_512k_tail_and_prefers_xcpt_pc_module(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        total = 336 * 1024
        marker_offset = total - 264 * 1024
        pc_offset = total - 145 * 1024
        header = b"00:09:16.206155 !!! rtR3WinUnhandledXcptFilter caught an exception on thread 1df4!!!\n00:09:16.206165 ExceptionCode=0xc0000005\n"
        stack = b"00:09:16.206208 Stack 00000000a34eaa40, dumping 0x55c0 bytes\n" + b"00:09:16.206212 00007ffbf933bee6 libGLESv2.DLL\n" * 2400
        modules = (b"00:09:16.207733 Loaded Modules:\n"
                   b"00:09:16.208100 00007ffb00000000..00007ffb00ffffff  11111111  <DIR>\\ntdll.dll\n"
                   b"00:09:16.208171 00007ffb01000000..00007ffb01ffffff  22222222  <DIR>\\libGLESv2.DLL\n"
                   b"00:09:16.208177 00007ffbf9070000..00007ffbfee95fff*  66c7eb9c  <DIR>\\starred_fallback.dll\n")
        prefix = b"P" * marker_offset + header + stack + modules
        self.assertLess(len(prefix), pc_offset)
        pad = b"Q" * (pc_offset - len(prefix) - 1) + b"\n"
        pc_line = (b"00:09:16.208264 Xcpt PC         : 00007ffbf933bee6 - 0x002cbee6 bytes into "
                   b"<DIR>\\amdvlk64.dll\n")
        suffix_size = total - len(prefix) - len(pad) - len(pc_line)
        suffix = b"Stack return addresses\n" + b"00007ffbf933bee6 libGLESv2.DLL\n" * 6000
        suffix = (suffix + b"Z" * suffix_size)[:suffix_size]
        realistic = prefix + pad + pc_line + suffix
        self.assertEqual(len(realistic), total)

        headless = root / "headless"
        now = wall_time()
        for index in range(5):
            node_logs = headless / f"leidian{index}" / "Logs"
            node_logs.mkdir(parents=True, exist_ok=True)
            (node_logs / "VBox.log").write_text("normal shutdown\n", encoding="utf-8")
            (node_logs / "VBox.log.1").write_text("normal rotated log\n", encoding="utf-8")
            (node_logs / "VBox.log.2").write_bytes(realistic)
            os.utime(node_logs / "VBox.log", (now, now))
            os.utime(node_logs / "VBox.log.1", (now - 10, now - 10))
            os.utime(node_logs / "VBox.log.2", (now - 20, now - 20))

        agent = SimpleNamespace(test_mode=False, runtime=SimpleNamespace(kit=lambda: SimpleNamespace(
            work=root, install=root / "install")))
        started = perf_counter()
        result = await CoreAgent._handle_command(
            agent, "inspect_vbox_crash_logs", {"node_ids": list(range(5))},
        )
        elapsed = perf_counter() - started
        self.offline_sample_elapsed_seconds = elapsed
        self.assertLess(elapsed, 3.0)
        self.assertEqual(len(result["items"]), 5)
        for item in result["items"]:
            self.assertTrue(item.get("crashed"), item)
            self.assertEqual(item["exception_code"], "0xc0000005")
            self.assertEqual(item["xcpt_pc"], "00007ffbf933bee6")
            self.assertEqual(item["fault_module"], "amdvlk64.dll")
            self.assertEqual(item["log_name"], "VBox.log.2")
        self.assertNotIn(str(root), str(result))
        self.assertNotIn("Stack return addresses", str(result))

    def test_fault_module_fallback_is_limited_to_starred_module_or_crash_header(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "vms/leidian2/Logs/VBox.log"
        log.parent.mkdir(parents=True)
        log.write_text(
            "00:09:16.206155 !!! rtR3WinUnhandledXcptFilter caught an exception!!!\n"
            "00:09:16.206165 ExceptionCode=0xc0000005\n"
            "00:09:16.206208 Stack 00000000a34eaa40, dumping 0x55c0 bytes\n"
            "00:09:16.207733 Loaded Modules:\n"
            "00:09:16.208100 00000000..00001000  11111111  <DIR>\\ntdll.dll\n"
            "00:09:16.208177 00002000..00003000* 22222222  <DIR>\\amdvlk64.dll\n"
            "00:09:16.208262 Potential code addresses on the stack:\n"
            "00:09:16.208274 00004000 libGLESv2.DLL\n",
            encoding="utf-8",
        )
        self.assertEqual(inspect_vbox_crash_log(2, install_dir=root).fault_module, "amdvlk64.dll")

        log.write_text(
            "FatalError in legacy.dll\nLoaded Modules:\n"
            "00000000..00001000  11111111 <DIR>\\ntdll.dll\n"
            "Stack return addresses\n00004000 libGLESv2.DLL\n",
            encoding="utf-8",
        )
        self.assertEqual(inspect_vbox_crash_log(2, install_dir=root).fault_module, "legacy.dll")

        log.write_text(
            "00:09:16.206155 rtR3WinUnhandledXcptFilter: ExceptionCode=0xc0000005\n"
            "00:09:16.207733 Loaded Modules:\n"
            "00:09:16.208100 00000000..00001000  11111111 <DIR>\\ntdll.dll\n"
            "00:09:16.208262 Potential code addresses on the stack:\n"
            "00:09:16.208274 00004000 libGLESv2.DLL\n",
            encoding="utf-8",
        )
        self.assertIsNone(inspect_vbox_crash_log(2, install_dir=root).fault_module)

    def test_stale_rotated_log_and_older_runtime_directory_are_not_fallbacks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        headless_log = root / "headless/leidian2/Logs/VBox.log"
        stale_rotated = root / "headless/leidian2/Logs/VBox.log.2"
        old_runtime = root / "vms/leidian2/Logs/VBox.log.2"
        headless_log.parent.mkdir(parents=True)
        old_runtime.parent.mkdir(parents=True)
        headless_log.write_text("normal shutdown", encoding="utf-8")
        stale_rotated.write_text("FatalError in stale.dll", encoding="utf-8")
        old_runtime.write_text("FatalError in old-runtime.dll", encoding="utf-8")
        now = wall_time()
        os.utime(headless_log, (now, now))
        os.utime(stale_rotated, (now - 600, now - 600))
        os.utime(old_runtime, (now - 1, now - 1))
        self.assertIsNone(inspect_vbox_crash_log(2, headless_root=root / "headless", install_dir=root))

    def test_backend_node_hits_keeps_rotated_name_without_paths_or_stack(self):
        hit, = _node_hits([{"node_id": 2, "crashed": True, "fault_module": "amdvlk64.dll",
                            "exception_code": "0xc0000005", "xcpt_pc": "0x1234",
                            "queue_serial_index": "7", "log_name": "VBox.log.2", "log_path": "private",
                            "summary_line": "private stack"}], [2])
        self.assertEqual(hit["log_name"], "VBox.log.2")
        self.assertNotIn("log_path", hit)
        self.assertNotIn("summary_line", hit)
        self.assertNotIn("private", str(hit))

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
