from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ldplayer2_core.config import EmulatorPaths
from run_core_agent import CoreAgent, CoreAgentConfig, configure_core_agent_logging
from ldplayer2_core.proxy_bridge import PROXY_COMMANDS
from tests.test_core_agent_test_mode import (
    FakeAffinityController,
    LaunchFakeCommands,
    PreviewFakeCommands,
    test_config,
    test_global_settings,
)


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))


class FailingSendWebSocket:
    async def send(self, data: str) -> None:
        raise RuntimeError("send failed")


class BlockingWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self._stop = asyncio.Event()

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        return json.dumps({"type": "core.hello.ok", "payload": {}})

    def __aiter__(self) -> "BlockingWebSocket":
        return self

    async def __anext__(self) -> str:
        await self._stop.wait()
        raise StopAsyncIteration


class FakeConnectContext:
    def __init__(self, websocket: BlockingWebSocket) -> None:
        self.websocket = websocket

    async def __aenter__(self) -> BlockingWebSocket:
        return self.websocket

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        return None


def flush_logger(logger) -> None:
    for handler in logger.handlers:
        handler.flush()


def close_logger(logger) -> None:
    for handler in list(logger.handlers):
        handler.flush()
        logger.removeHandler(handler)
        handler.close()


class CoreAgentLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_channels_run_independently_while_control_command_waits(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        control_waiting = asyncio.Event()
        release_control = asyncio.Event()
        completed: set[str] = set()
        proxy_command = next(iter(PROXY_COMMANDS))

        async def process(_websocket, message):  # type: ignore[no-untyped-def]
            command = message["command"]
            if command == "launch":
                control_waiting.set()
                await release_control.wait()
            completed.add(command)

        agent._process_command_message = process
        command_queue = asyncio.PriorityQueue()
        capture_queue = asyncio.PriorityQueue()
        query_queue = asyncio.Queue()
        proxy_queue = asyncio.Queue()
        for index, (queue, command) in enumerate((
            (command_queue, "launch"), (capture_queue, "capture_preview"),
            (query_queue, "get_running_list"), (proxy_queue, proxy_command),
        )):
            await agent._enqueue_command(queue, {"request_id": f"request-{index}", "command": command, "payload": {}})
        workers = [asyncio.create_task(agent._command_worker(FakeWebSocket(), queue)) for queue in
                   (command_queue, capture_queue, query_queue, proxy_queue)]
        try:
            await asyncio.wait_for(control_waiting.wait(), 0.2)
            for _ in range(10):
                if {"capture_preview", "get_running_list", proxy_command}.issubset(completed):
                    break
                await asyncio.sleep(0)
            self.assertTrue({"capture_preview", "get_running_list", proxy_command}.issubset(completed))
        finally:
            release_control.set()
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    def test_default_file_logging_filters_info_details(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "core.log"
            logger = configure_core_agent_logging(
                "default",
                log_file=log_file,
                console_stream=io.StringIO(),
            )
            try:
                logger.info("normal preview success detail")
                logger.warning("core warning")
                flush_logger(logger)
                file_text = log_file.read_text(encoding="utf-8")
            finally:
                close_logger(logger)

        self.assertNotIn("normal preview success detail", file_text)
        self.assertIn("core warning", file_text)

    def test_file_logging_records_info_and_console_only_records_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "core.log"
            console = io.StringIO()
            logger = configure_core_agent_logging(
                "default",
                log_file=log_file,
                file_log_level="INFO",
                console_log_level="WARNING",
                console_stream=console,
            )
            try:
                logger.info("core startup detail")
                logger.warning("core warning")
                flush_logger(logger)

                file_text = log_file.read_text(encoding="utf-8")
                console_text = console.getvalue()
            finally:
                close_logger(logger)

        self.assertIn("core startup detail", file_text)
        self.assertIn("core warning", file_text)
        self.assertNotIn("core startup detail", console_text)
        self.assertIn("core warning", console_text)

    async def test_command_worker_logs_lifecycle_and_redacts_sensitive_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "core.log"
            console = io.StringIO()
            logger = configure_core_agent_logging(
                "default",
                log_file=log_file,
                file_log_level="INFO",
                console_log_level="WARNING",
                console_stream=console,
            )
            try:
                agent = CoreAgent(test_config(), test_mode=True, logger=logger)
                websocket = FakeWebSocket()
                queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
                await queue.put({
                    "type": "command.request",
                    "request_id": "req-1",
                    "command": "diagnostic_ping",
                    "payload": {
                        "node_id": 1,
                        "token": "secret-token",
                        "password": "secret-password",
                    },
                })
                await queue.put(None)

                await agent._command_worker(websocket, queue)
                flush_logger(logger)
                file_text = log_file.read_text(encoding="utf-8")
            finally:
                close_logger(logger)

        self.assertEqual(websocket.sent[0]["type"], "command.result")
        self.assertTrue(websocket.sent[0]["ok"])
        self.assertIn("command received", file_text)
        self.assertIn("command finished", file_text)
        self.assertIn("command.result sent", file_text)
        self.assertIn("diagnostic_ping", file_text)
        self.assertIn("req-1", file_text)
        self.assertIn("***", file_text)
        self.assertNotIn("secret-token", file_text)
        self.assertNotIn("secret-password", file_text)

    async def test_cpu_affinity_result_is_exposed_in_last_command_heartbeat(self) -> None:
        agent = CoreAgent(replace(test_config(), cpu_affinity_enabled=True))
        agent.commands = LaunchFakeCommands()  # type: ignore[assignment]
        agent.cpu_affinity = FakeAffinityController()  # type: ignore[assignment]
        websocket = FakeWebSocket()

        await agent._process_command_message(websocket, {
            "request_id": "launch-affinity",
            "command": "launch",
            "payload": {"node_id": 1},
        })
        if agent._cpu_affinity_tasks:
            await asyncio.gather(*agent._cpu_affinity_tasks.values())
        with patch.object(agent.runtime, "unknown_vms", return_value=False):
            await agent._send_heartbeat(websocket)

        self.assertEqual(websocket.sent[0]["payload"]["cpu_affinity"]["status"], "scheduled")  # type: ignore[index]
        self.assertEqual(agent.last_command_status["cpu_affinity"]["status"], "applied")
        heartbeat = websocket.sent[-1]
        self.assertEqual(
            heartbeat["payload"]["last_command"]["cpu_affinity"]["cpu_index"],  # type: ignore[index]
            2,
        )
        self.assertEqual(
            heartbeat["payload"]["last_cpu_affinity"]["status"],  # type: ignore[index]
            "applied",
        )
        self.assertEqual(
            heartbeat["payload"]["last_cpu_affinity"]["cpu_index"],  # type: ignore[index]
            2,
        )

    async def test_priority_queue_orders_inspection_before_normal_before_live_and_keeps_fifo(self) -> None:
        agent = CoreAgent(test_config())
        websocket = FakeWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        messages = [
            {"request_id": "live", "command": "capture_live_preview", "payload": {}},
            {"request_id": "normal-1", "command": "capture_preview", "payload": {}},
            {"request_id": "inspect", "command": "screenshot_inspect", "payload": {}},
            {"request_id": "normal-2", "command": "launch", "payload": {}},
        ]
        for message in messages:
            await agent._enqueue_command(queue, message)
        await agent._enqueue_command(queue, None)
        handled: list[str] = []

        async def fake_handle(command: str, _payload: dict[str, object]) -> dict[str, object]:
            handled.append(command)
            return {"ok": True}

        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            await agent._command_worker(websocket, queue)

        self.assertEqual(handled, ["screenshot_inspect", "capture_preview", "launch", "capture_live_preview"])
        self.assertEqual(
            [message["request_id"] for message in websocket.sent],
            ["inspect", "normal-1", "normal-2", "live"],
        )

    async def test_priority_queue_is_non_preemptive_but_reorders_waiting_commands(self) -> None:
        agent = CoreAgent(test_config())
        websocket = FakeWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        live_started = asyncio.Event()
        release_live = asyncio.Event()
        handled: list[str] = []

        async def fake_handle(command: str, _payload: dict[str, object]) -> dict[str, object]:
            handled.append(command)
            if command == "capture_live_preview":
                live_started.set()
                await release_live.wait()
            return {"ok": True}

        await agent._enqueue_command(queue, {"request_id": "live", "command": "capture_live_preview", "payload": {}})
        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            worker = asyncio.create_task(agent._command_worker(websocket, queue))
            await asyncio.wait_for(live_started.wait(), timeout=1)
            await agent._enqueue_command(queue, {"request_id": "normal", "command": "capture_preview", "payload": {}})
            await agent._enqueue_command(queue, {"request_id": "inspect", "command": "screenshot_inspect", "payload": {}})
            await agent._enqueue_command(queue, None)
            self.assertEqual(handled, ["capture_live_preview"])
            release_live.set()
            await asyncio.wait_for(worker, timeout=1)

        self.assertEqual(handled, ["capture_live_preview", "screenshot_inspect", "capture_preview"])

    async def test_command_worker_logs_errors_and_still_returns_failure_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "core.log"
            console = io.StringIO()
            logger = configure_core_agent_logging(
                "default",
                log_file=log_file,
                file_log_level="INFO",
                console_log_level="WARNING",
                console_stream=console,
            )
            try:
                agent = CoreAgent(test_config(), test_mode=True, logger=logger)
                websocket = FakeWebSocket()
                queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
                await queue.put({
                    "type": "command.request",
                    "request_id": "req-error",
                    "command": "not_real",
                    "payload": {},
                })
                await queue.put(None)

                await agent._command_worker(websocket, queue)
                flush_logger(logger)
                file_text = log_file.read_text(encoding="utf-8")
            finally:
                close_logger(logger)

        self.assertEqual(websocket.sent[0]["type"], "command.result")
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("command failed", file_text)
        self.assertIn("unknown command: not_real", file_text)
        self.assertIn("command.result sent", file_text)

    async def test_command_worker_result_send_failure_exits_worker(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        await queue.put({
            "type": "command.request",
            "request_id": "req-send-failed",
            "command": "diagnostic_ping",
            "payload": {},
        })

        with self.assertRaisesRegex(RuntimeError, "command.result send failed"):
            await agent._command_worker(FailingSendWebSocket(), queue)

    async def test_result_send_error_fingerprint_is_independent_of_request_id(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        with self.assertLogs(agent.logger, level="ERROR") as logs:
            for request_id in ("req-first", "req-second"):
                with self.assertRaisesRegex(RuntimeError, "command.result send failed"):
                    await agent._process_command_message(FailingSendWebSocket(), {
                        "request_id": request_id, "command": "diagnostic_ping", "payload": {"node_id": 7},
                    })
        self.assertEqual([(r.error_code, r.node_id) for r in logs.records], [("command_result_send_failed", 7)] * 2)

    async def test_run_once_exits_when_command_worker_exits_while_reader_waits(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = BlockingWebSocket()

        async def worker_exits(_websocket, _queue) -> None:  # type: ignore[no-untyped-def]
            raise RuntimeError("worker died")

        async def heartbeat_waits(_websocket) -> None:  # type: ignore[no-untyped-def]
            await asyncio.Event().wait()

        with (
            patch("run_core_agent.websockets.connect", return_value=FakeConnectContext(websocket)),
            patch.object(agent, "_command_worker", side_effect=worker_exits),
            patch.object(agent, "_heartbeat_loop", side_effect=heartbeat_waits),
        ):
            with self.assertRaisesRegex(RuntimeError, "worker died"):
                await asyncio.wait_for(agent._run_once(), timeout=0.2)

    async def test_screenshot_and_preview_logs_capture_details(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            log_file = Path(temp_dir) / "core.log"
            logger = configure_core_agent_logging("default", log_file=log_file, file_log_level="DEBUG", console_stream=io.StringIO())
            try:
                paths = EmulatorPaths(
                    dnconsole="dnconsole.exe",
                    ldconsole="ldconsole.exe",
                    ldexe="ld.exe",
                    adb="adb.exe",
                    temp_folder=temp_dir,
                    output_folder="output",
                    temp_screenshots="shared",
                )
                config = CoreAgentConfig(
                    core_id="default",
                    backend_ws_url="ws://127.0.0.1:8000/core/ws",
                    backend_http_url="http://127.0.0.1:8000",
                    token="token",
                    ca_cert=None,
                    paths=paths,
                    global_settings=test_global_settings(),
                )
                agent = CoreAgent(config, logger=logger)
                agent.commands = PreviewFakeCommands(paths)  # type: ignore[assignment]

                result = await agent._handle_command("screenshot", {"node_id": 1, "screenshot_name": "manual"})

                def fail_upload(_node_id: int, _data: bytes, *_metadata) -> None:
                    raise RuntimeError("preview upload failed: HTTP Error 401: Unauthorized")

                agent._upload_preview = fail_upload  # type: ignore[method-assign]
                with self.assertRaisesRegex(RuntimeError, "HTTP Error 401"):
                    await agent._handle_command("capture_preview", {"node_id": 1, "screenshot_name": "preview"})
                flush_logger(logger)
                file_text = log_file.read_text(encoding="utf-8")
            finally:
                close_logger(logger)

        self.assertTrue(result["moved_to_host"])
        self.assertIn("screenshot request received", file_text)
        self.assertIn("screenshot moved", file_text)
        self.assertIn("moved_to_host=True", file_text)
        self.assertIn("preview request received", file_text)
        self.assertIn("preview jpg encoded", file_text)
        self.assertIn("preview upload failed", file_text)

    async def test_run_forever_cancel_prints_normal_exit_status(self) -> None:
        console = io.StringIO()
        agent = CoreAgent(test_config(), status_stream=console)

        async def raise_cancelled() -> None:
            raise asyncio.CancelledError()

        with patch.object(agent, "_run_once", side_effect=raise_cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await agent.run_forever()

        self.assertIn("核心已退出", console.getvalue())


if __name__ == "__main__":
    unittest.main()
