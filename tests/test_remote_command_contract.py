from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ldplayer2_core import utils
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry
from run_core_agent import CoreAgent, IdempotencyConflictError, OPS_COMMANDS
from tests.test_core_agent_test_mode import test_config
from tests.helpers import make_config


class BackendRecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send_text(self, data: str) -> None:
        self.messages.append(json.loads(data))


class CoreRecordingWebSocket:
    def __init__(self, incoming: list[dict[str, object]] | None = None) -> None:
        self.sent: list[dict[str, object]] = []
        self.incoming = list(incoming or [])

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def __aiter__(self) -> CoreRecordingWebSocket:
        return self

    async def __anext__(self) -> str:
        if not self.incoming:
            raise StopAsyncIteration
        return json.dumps(self.incoming.pop(0))


async def wait_for_messages(websocket: BackendRecordingWebSocket, count: int) -> None:
    for _ in range(100):
        if len(websocket.messages) >= count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} websocket messages, got {len(websocket.messages)}")


async def wait_for_path(path: Path) -> None:
    for _ in range(100):
        if path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected marker was not created: {path.name}")


def descendant_process_argv(marker: Path, started: Path, *, child_delay: float) -> list[str]:
    child_code = (
        "import time; from pathlib import Path; "
        f"time.sleep({child_delay}); Path({str(marker)!r}).write_text('alive', encoding='utf-8')"
    )
    parent_code = (
        "import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"Path({str(started)!r}).write_text('started', encoding='utf-8'); "
        "time.sleep(30)"
    )
    return [sys.executable, "-c", parent_code]


def descendant_process_command(marker: Path, started: Path, *, child_delay: float, windows: bool = False) -> str:
    argv = descendant_process_argv(marker, started, child_delay=child_delay)
    if windows:
        return subprocess.list2cmdline(argv)
    return "exec " + " ".join(shlex.quote(item) for item in argv)


class CommandProcessContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_timeout_is_rejected_before_process_start(self) -> None:
        with patch("ldplayer2_core.utils.asyncio.create_subprocess_shell") as spawn:
            for timeout in (0, -1, float("nan"), float("inf")):
                with self.subTest(timeout=timeout):
                    with self.assertRaisesRegex(ValueError, "timeout"):
                        await utils.async_run_cmd("harmless", timeout=timeout)

        spawn.assert_not_called()

    async def test_nonzero_exit_raises_failure(self) -> None:
        argv = [sys.executable, "-c", "import sys; print('result details'); sys.stderr.write('failed'); sys.exit(7)"]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

        with self.assertRaises(utils.CommandExecutionError) as failure:
            await utils.async_run_cmd(command, timeout=3)
        self.assertEqual(str(failure.exception), "command exited with exit code 7")
        self.assertEqual(failure.exception.signed_return_code, 7)
        self.assertEqual(failure.exception.stdout, "result details")
        self.assertEqual(failure.exception.stderr, "failed")

        with self.assertRaises(utils.CommandExecutionError) as quiet_failure:
            await utils.async_run_exec(argv, timeout=3, log_output=False)
        self.assertEqual(quiet_failure.exception.stdout, "<empty>")
        self.assertEqual(quiet_failure.exception.stderr, "failed")

    async def test_structured_exec_preserves_arguments_without_using_shell(self) -> None:
        literal = "$(this-must-not-run); & |"

        with patch(
            "ldplayer2_core.utils.asyncio.create_subprocess_shell",
            side_effect=AssertionError("structured exec must not use a shell"),
        ):
            output = await utils.async_run_exec(
                [sys.executable, "-c", "import sys; print(sys.argv[1])", literal],
                timeout=3,
            )

        self.assertEqual(output.strip(), literal)


@unittest.skipIf(os.name == "nt", "harmless process-group checks run in the macOS sandbox")
class PosixProcessGroupContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_structured_exec_cancellation_reclaims_descendant_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "exec-descendant-survived"
            started = Path(temp_dir) / "exec-descendant-started"
            argv = descendant_process_argv(marker, started, child_delay=0.8)
            task = asyncio.create_task(utils.async_run_exec(argv, timeout=30))
            await wait_for_path(started)

            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            await asyncio.sleep(1)
            self.assertFalse(marker.exists())

    async def test_timeout_raises_and_reclaims_descendant_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "descendant-survived"
            started = Path(temp_dir) / "descendant-started"
            command = descendant_process_command(marker, started, child_delay=0.8)

            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await utils.async_run_cmd(command, timeout=0.3)

            self.assertTrue(started.exists())
            await asyncio.sleep(1)
            self.assertFalse(marker.exists())

    async def test_cancellation_reclaims_descendant_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "descendant-survived"
            started = Path(temp_dir) / "descendant-started"
            command = descendant_process_command(marker, started, child_delay=0.8)
            task = asyncio.create_task(utils.async_run_cmd(command, timeout=30))
            await wait_for_path(started)

            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            await asyncio.sleep(1)
            self.assertFalse(marker.exists())


@unittest.skipUnless(os.name == "nt", "Windows Job Object verification requires a Windows host")
class WindowsJobObjectContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_reclaims_descendant_process(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "descendant-survived"
            started = Path(temp_dir) / "descendant-started"
            command = descendant_process_command(marker, started, child_delay=1.5, windows=True)

            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await utils.async_run_cmd(command, timeout=0.5)

            self.assertTrue(started.exists())
            await asyncio.sleep(2)
            self.assertFalse(marker.exists())


class RemoteRegistryCommandContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project_patch = patch(
            "ldplayer2_core.remote_commands.PROJECT_ROOT",
            Path(self.temp_dir.name),
        )
        self.project_patch.start()
        config = make_config(str(Path(self.temp_dir.name) / "metrics.sqlite3"))
        self.registry = RemoteCoreRegistry(config)
        self.websocket = BackendRecordingWebSocket()
        self.connection = await self.registry.register("default", self.websocket)  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        for future in self.connection.pending.values():
            if not future.done():
                future.cancel()
        self.connection.pending.clear()
        await self.registry.unregister("default", self.connection)
        self.project_patch.stop()
        self.temp_dir.cleanup()

    async def test_request_sends_deadline_and_reusable_idempotency_key(self) -> None:
        before_ms = int(time.time() * 1000)
        request = asyncio.create_task(
            self.registry.request(
                "default",
                "launch",
                {"node_id": 1},
                timeout=1,
                idempotency_key="launch-operation-1",
            )
        )
        await wait_for_messages(self.websocket, 1)
        message = self.websocket.messages[0]

        self.assertEqual(message["type"], "command.request")
        self.assertEqual(message["idempotency_key"], "launch-operation-1")
        self.assertGreaterEqual(int(message["deadline_unix_ms"]), before_ms + 900)
        self.assertLessEqual(int(message["deadline_unix_ms"]), before_ms + 1500)

        await self.registry.handle_message(
            self.connection,
            {
                "type": "command.result",
                "request_id": message["request_id"],
                "ok": True,
                "payload": {"output": "started"},
            },
        )
        self.assertEqual(await request, {"output": "started"})
        self.assertEqual(self.connection.pending, {})

    async def test_command_failure_preserves_optional_error_code(self) -> None:
        message = "command exited with exit code -1001"
        for number, fields in enumerate(({"error_code": "emulator_not_found"}, {}), start=1):
            with self.subTest(fields=fields):
                request = asyncio.create_task(self.registry.request("default", "quit", {"node_id": 1}, timeout=2))
                await wait_for_messages(self.websocket, number)
                await self.registry.handle_message(self.connection, {
                    "type": "command.result",
                    "request_id": self.websocket.messages[-1]["request_id"],
                    "ok": False,
                    "error": message,
                    **fields,
                })
                with self.assertRaises(RemoteCoreError) as failure:
                    await request
                self.assertEqual(str(failure.exception), message)
                self.assertEqual(failure.exception.error_code, fields.get("error_code"))

    async def test_timeout_sends_cancel_and_cleans_pending(self) -> None:
        with self.assertRaisesRegex(RemoteCoreError, "timed out"):
            await self.registry.request(
                "default",
                "launch",
                {"node_id": 1},
                timeout=0.02,
                idempotency_key="launch-timeout-1",
            )

        self.assertEqual([message["type"] for message in self.websocket.messages], ["command.request", "command.cancel"])
        request_message, cancel_message = self.websocket.messages
        self.assertEqual(cancel_message["request_id"], request_message["request_id"])
        self.assertEqual(cancel_message["idempotency_key"], "launch-timeout-1")
        self.assertEqual(cancel_message["reason"], "deadline_exceeded")
        self.assertEqual(self.connection.pending, {})

    async def test_caller_cancellation_sends_cancel_and_cleans_pending(self) -> None:
        request = asyncio.create_task(
            self.registry.request(
                "default",
                "launch",
                {"node_id": 1},
                timeout=10,
                idempotency_key="launch-cancelled-1",
            )
        )
        await wait_for_messages(self.websocket, 1)

        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request

        self.assertEqual([message["type"] for message in self.websocket.messages], ["command.request", "command.cancel"])
        request_message, cancel_message = self.websocket.messages
        self.assertEqual(cancel_message["request_id"], request_message["request_id"])
        self.assertEqual(cancel_message["idempotency_key"], "launch-cancelled-1")
        self.assertEqual(cancel_message["reason"], "caller_cancelled")
        self.assertEqual(self.connection.pending, {})

    async def test_invalid_idempotency_key_is_rejected_without_sending(self) -> None:
        for idempotency_key in ("", "contains spaces", "x" * 129):
            with self.subTest(idempotency_key=idempotency_key):
                with self.assertRaisesRegex(RemoteCoreError, "idempotency key"):
                    await self.registry.request(
                        "default",
                        "launch",
                        {"node_id": 1},
                        idempotency_key=idempotency_key,
                    )

        self.assertEqual(self.websocket.messages, [])

    async def test_timeout_above_protocol_maximum_is_rejected_without_sending(self) -> None:
        invalid_timeouts = (
            (301, "must not exceed 300"),
            (float("nan"), "finite number"),
            (float("inf"), "finite number"),
        )
        for timeout, error_pattern in invalid_timeouts:
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(RemoteCoreError, error_pattern):
                    await self.registry.request("default", "launch", {"node_id": 1}, timeout=timeout)

        self.assertEqual(self.websocket.messages, [])
        self.assertEqual(self.connection.pending, {})

    async def test_pending_limit_rejects_without_sending(self) -> None:
        loop = asyncio.get_running_loop()
        for index in range(128):
            self.connection.pending[f"existing-{index}"] = loop.create_future()

        with self.assertRaisesRegex(RemoteCoreError, "too many pending"):
            await self.registry.request("default", "launch", {"node_id": 1}, timeout=0.02)

        self.assertEqual(self.websocket.messages, [])
        self.assertEqual(len(self.connection.pending), 128)


class CoreAgentCommandContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_queue_rejects_without_blocking_reader(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue(maxsize=1)
        await agent._enqueue_command(
            queue,
            {"request_id": "queued", "command": "diagnostic_ping", "payload": {}},
        )

        with self.assertRaises(asyncio.QueueFull):
            await asyncio.wait_for(
                agent._enqueue_command(
                    queue,
                    {"request_id": "overflow", "command": "diagnostic_ping", "payload": {}},
                ),
                timeout=0.1,
            )

    async def test_reader_returns_failure_when_command_queue_is_full(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue(maxsize=1)
        await agent._enqueue_command(
            queue,
            {"request_id": "queued", "command": "diagnostic_ping", "payload": {}},
        )
        websocket = CoreRecordingWebSocket(
            [
                {
                    "type": "command.request",
                    "request_id": "overflow",
                    "idempotency_key": "overflow-operation",
                    "deadline_unix_ms": int((time.time() + 5) * 1000),
                    "command": "diagnostic_ping",
                    "payload": {},
                }
            ]
        )

        await agent._websocket_reader(websocket, queue)

        self.assertEqual(len(websocket.sent), 1)
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("queue is full", str(websocket.sent[0]["error"]))

    async def test_reader_rejects_missing_command_contract_fields(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        websocket = CoreRecordingWebSocket(
            [{"type": "command.request", "request_id": "legacy", "command": "diagnostic_ping", "payload": {}}]
        )

        await agent._websocket_reader(websocket, queue)

        self.assertTrue(queue.empty())
        self.assertEqual(len(websocket.sent), 1)
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("idempotency key is required", str(websocket.sent[0]["error"]))

    async def test_reader_rejects_oversized_protocol_identifiers_without_echoing_them(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        oversized_identifier = "x" * 129
        websocket = CoreRecordingWebSocket(
            [
                {
                    "type": "command.request",
                    "request_id": "request",
                    "idempotency_key": oversized_identifier,
                    "deadline_unix_ms": int((time.time() + 5) * 1000),
                    "command": "diagnostic_ping",
                    "payload": {},
                },
                {
                    "type": "command.request",
                    "request_id": oversized_identifier,
                    "idempotency_key": "valid-operation",
                    "deadline_unix_ms": int((time.time() + 5) * 1000),
                    "command": "diagnostic_ping",
                    "payload": {},
                }
            ]
        )

        await agent._websocket_reader(websocket, queue)

        self.assertTrue(queue.empty())
        self.assertEqual(len(websocket.sent), 2)
        self.assertTrue(all(not message["ok"] for message in websocket.sent))
        self.assertEqual(websocket.sent[0]["request_id"], "request")
        self.assertNotIn("idempotency_key", websocket.sent[0])
        self.assertEqual(websocket.sent[1]["request_id"], "")
        self.assertEqual(websocket.sent[1]["idempotency_key"], "valid-operation")

    async def test_expired_command_is_not_executed(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        await agent._enqueue_command(
            queue,
            {
                "request_id": "expired",
                "idempotency_key": "expired-operation",
                "deadline_unix_ms": int(time.time() * 1000) - 1,
                "command": "diagnostic_ping",
                "payload": {},
            },
        )
        await agent._enqueue_command(queue, None)
        handled: list[str] = []

        async def fake_handle(command: str, _payload: dict[str, object]) -> dict[str, object]:
            handled.append(command)
            return {"ok": True}

        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            await agent._command_worker(websocket, queue)

        self.assertEqual(handled, [])
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("deadline exceeded", str(websocket.sent[0]["error"]))
        self.assertNotIn("expired-operation", agent._idempotency_results)
        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            await agent._process_command_message(websocket, {
                "request_id": "retry-expired",
                "idempotency_key": "expired-operation",
                "deadline_unix_ms": int((time.time() + 5) * 1000),
                "command": "diagnostic_ping",
                "payload": {},
            })
        self.assertEqual(handled, ["diagnostic_ping"])
        self.assertTrue(websocket.sent[1]["ok"])

    async def test_running_command_can_be_cancelled(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        message = {
            "request_id": "cancel-running",
            "idempotency_key": "cancel-operation",
            "deadline_unix_ms": int((time.time() + 5) * 1000),
            "command": "diagnostic_ping",
            "payload": {},
        }
        await agent._enqueue_command(queue, message)
        started = asyncio.Event()

        async def wait_forever(_command: str, _payload: dict[str, object]) -> dict[str, object]:
            started.set()
            await asyncio.Event().wait()
            return {"ok": True}

        with patch.object(agent, "_handle_command", side_effect=wait_forever):
            worker = asyncio.create_task(agent._command_worker(websocket, queue))
            await asyncio.wait_for(started.wait(), timeout=1)
            agent._cancel_command(message)
            await agent._enqueue_command(queue, None)
            await asyncio.wait_for(worker, timeout=1)

        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("cancelled", str(websocket.sent[0]["error"]))
        with patch.object(agent, "_handle_command", side_effect=AssertionError("already dispatched")) as handle:
            await agent._process_command_message(websocket, {**message, "request_id": "retry-running"})
        handle.assert_not_awaited()
        self.assertEqual(websocket.sent[1], {**websocket.sent[0], "request_id": "retry-running"})

    async def test_running_command_stops_at_deadline(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        await agent._enqueue_command(
            queue,
            {
                "request_id": "deadline-running",
                "idempotency_key": "deadline-operation",
                "deadline_unix_ms": int((time.time() + 0.1) * 1000),
                "command": "diagnostic_ping",
                "payload": {},
            },
        )
        await agent._enqueue_command(queue, None)
        cancelled = asyncio.Event()

        async def wait_forever(_command: str, _payload: dict[str, object]) -> dict[str, object]:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch.object(agent, "_handle_command", side_effect=wait_forever):
            await asyncio.wait_for(agent._command_worker(websocket, queue), timeout=1)

        self.assertTrue(cancelled.is_set())
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("deadline exceeded", str(websocket.sent[0]["error"]))

    async def test_reader_applies_cancel_protocol_to_queued_command(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        request = {
            "type": "command.request",
            "request_id": "cancel-queued",
            "idempotency_key": "cancel-queued-operation",
            "deadline_unix_ms": int((time.time() + 5) * 1000),
            "command": "diagnostic_ping",
            "payload": {},
        }
        websocket = CoreRecordingWebSocket(
            [
                request,
                {
                    "type": "command.cancel",
                    "request_id": request["request_id"],
                    "idempotency_key": request["idempotency_key"],
                    "reason": "caller_cancelled",
                },
            ]
        )

        await agent._websocket_reader(websocket, queue)
        await agent._enqueue_command(queue, None)
        with patch.object(agent, "_handle_command", side_effect=AssertionError("cancelled command must not execute")):
            await agent._command_worker(websocket, queue)

        self.assertEqual(len(websocket.sent), 1)
        self.assertFalse(websocket.sent[0]["ok"])
        self.assertIn("cancelled", str(websocket.sent[0]["error"]))
        self.assertNotIn("cancel-queued-operation", agent._idempotency_results)
        with patch.object(agent, "_handle_command", return_value={"ok": True}) as handle:
            await agent._process_command_message(websocket, {**request, "request_id": "retry-queued"})
        handle.assert_awaited_once()
        self.assertTrue(websocket.sent[1]["ok"])

    async def test_duplicate_idempotency_key_executes_once(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        deadline = int((time.time() + 5) * 1000)
        for request_id in ("duplicate-1", "duplicate-2"):
            await agent._enqueue_command(
                queue,
                {
                    "request_id": request_id,
                    "idempotency_key": "same-operation",
                    "deadline_unix_ms": deadline,
                    "command": "diagnostic_ping",
                    "payload": {},
                },
            )
        await agent._enqueue_command(queue, None)
        handled: list[str] = []

        async def fake_handle(command: str, _payload: dict[str, object]) -> dict[str, object]:
            handled.append(command)
            return {"execution": len(handled)}

        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            await agent._command_worker(websocket, queue)

        self.assertEqual(handled, ["diagnostic_ping"])
        self.assertEqual([message["request_id"] for message in websocket.sent], ["duplicate-1", "duplicate-2"])
        self.assertEqual(websocket.sent[0]["payload"], websocket.sent[1]["payload"])

    async def test_control_worker_runs_different_nodes_concurrently(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        for sequence, node_id in enumerate((1, 2, 3, 4, 5)):
            queue.put_nowait((1, sequence, {
                "request_id": f"concurrent-{node_id}", "idempotency_key": f"concurrent-key-{node_id}",
                "command": "tap", "payload": {"node_id": node_id},
            }))
        queue.put_nowait((3, 5, None))
        completed: dict[int, float] = {}
        active = peak = 0

        async def process(_websocket: object, message: dict[str, object]) -> None:
            nonlocal active, peak
            node_id = int(message["payload"]["node_id"])
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.2 if node_id == 1 else 0.01)
            completed[node_id] = time.perf_counter()
            active -= 1

        with patch.object(agent, "_process_command_message", side_effect=process):
            await asyncio.wait_for(agent._command_worker(CoreRecordingWebSocket(), queue), timeout=1)

        self.assertEqual(peak, 4)
        self.assertTrue(all(completed[node_id] < completed[1] for node_id in (2, 3, 4, 5)))

    async def test_control_worker_preserves_same_node_order(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        for sequence, value in enumerate((1, 2)):
            queue.put_nowait((1, sequence, {
                "request_id": f"serial-{value}", "idempotency_key": f"serial-key-{value}",
                "command": "tap", "payload": {"node_id": 3, "value": value},
            }))
        queue.put_nowait((3, 2, None))
        events: list[tuple[str, int]] = []

        async def process(_websocket: object, message: dict[str, object]) -> None:
            value = int(message["payload"]["value"])
            events.append(("start", value))
            await asyncio.sleep(0.01)
            events.append(("end", value))

        with patch.object(agent, "_process_command_message", side_effect=process):
            await asyncio.wait_for(agent._command_worker(CoreRecordingWebSocket(), queue), timeout=1)

        self.assertEqual(events, [("start", 1), ("end", 1), ("start", 2), ("end", 2)])

    async def test_control_worker_serializes_inflight_idempotency_key_and_replays(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        deadline = int((time.time() + 5) * 1000)
        for sequence, request_id in enumerate(("duplicate-control-1", "duplicate-control-2")):
            queue.put_nowait((1, sequence, {
                "request_id": request_id, "idempotency_key": "same-control-operation", "deadline_unix_ms": deadline,
                "command": "tap", "payload": {"node_id": 5, "x": 10, "y": 20},
            }))
        queue.put_nowait((3, 2, None))
        calls = 0

        async def handle(_command: str, _payload: dict[str, object]) -> dict[str, object]:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return {"calls": calls}

        with patch.object(agent, "_handle_command", side_effect=handle):
            await asyncio.wait_for(agent._command_worker(websocket, queue), timeout=1)

        self.assertEqual(calls, 1)
        self.assertEqual([result["request_id"] for result in websocket.sent], ["duplicate-control-1", "duplicate-control-2"])
        self.assertEqual(websocket.sent[0]["payload"], websocket.sent[1]["payload"])

    async def test_control_queue_rejects_inflight_key_payload_conflict_at_enqueue(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        first = {
            "request_id": "control-first", "idempotency_key": "control-conflict",
            "deadline_unix_ms": int((time.time() + 5) * 1000),
            "command": "tap", "payload": {"node_id": 2, "x": 1, "y": 1},
        }
        second = {**first, "request_id": "control-second", "payload": {"node_id": 3, "x": 2, "y": 2}}
        await agent._enqueue_command(queue, first)
        started, release = asyncio.Event(), asyncio.Event()

        async def handle(_command, _payload):
            started.set()
            await release.wait()
            return {"ok": True}

        with patch.object(agent, "_handle_command", side_effect=handle):
            worker = asyncio.create_task(agent._command_worker(CoreRecordingWebSocket(), queue))
            await asyncio.wait_for(started.wait(), 1)
            with self.assertRaisesRegex(IdempotencyConflictError, "different command or payload"):
                await agent._enqueue_command(queue, second)
            release.set()
            await agent._enqueue_command(queue, None)
            await asyncio.wait_for(worker, 1)
        self.assertFalse(agent._pending_commands)

    async def test_control_worker_restart_rejects_running_and_queued_commands(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        agent._connection_supervisor = SimpleNamespace(progress=lambda _name: None)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        started = asyncio.Event()
        for request, node_id in enumerate((1, 1, 2, 3, 4, 5), 1):
            await agent._enqueue_command(queue, {
                "request_id": f"restart-{request}", "idempotency_key": f"restart-key-{request}",
                "deadline_unix_ms": int((time.time() + 5) * 1000), "command": "tap",
                "payload": {"node_id": node_id},
            })

        async def block(_command: str, _payload: dict[str, object]) -> dict[str, object]:
            started.set()
            await asyncio.Event().wait()
            return {"ok": True}

        with patch.object(agent, "_handle_command", side_effect=block):
            worker = asyncio.create_task(agent._command_worker(websocket, queue))
            await asyncio.wait_for(started.wait(), timeout=1)
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(worker, timeout=1)

        await asyncio.wait_for(queue.join(), 1)
        self.assertEqual(len(websocket.sent), 6)
        self.assertTrue(all(result["error"] == "command worker restarted" for result in websocket.sent))
        self.assertEqual(agent._pending_commands, {})
        self.assertEqual(queue.qsize(), 0)

    def test_control_worker_classifies_global_and_config_guard_commands(self) -> None:
        classify = CoreAgent._control_command_node
        for command in ("globalsetting", "quitall", "delete_all_temp_files", "adb_restart", "sort_window", *OPS_COMMANDS):
            self.assertIsNone(classify({"command": command, "payload": {"node_id": 5}}))
        for invalid in (-1, True, "2", 2.0, None):
            self.assertIsNone(classify({"command": "launch", "payload": {"node_id": invalid}}))
        for ids in ([], [1, 2], [True], [-1]):
            self.assertIsNone(classify({"command": "config_guard_mutate", "payload": {"node_ids": ids}}))
        self.assertEqual(classify({"command": "config_guard_mutate", "payload": {"node_ids": [0]}}), 0)

    async def test_control_worker_barrier_waits_for_nodes_and_blocks_later_work(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        messages = [
            (1, "tap", {"node_id": 1, "delay": 0.06}),
            (4, "quit", {"node_id": 1, "delay": 0.01}),
            (5, "tap", {"node_id": 3, "delay": 0.0}),
            (2, "globalsetting", {"delay": 0.03}),
            (3, "tap", {"node_id": 2, "delay": 0.0}),
        ]
        for sequence, (order, command, payload) in enumerate(messages):
            queue.put_nowait((1, sequence, {
                "request_id": f"barrier-{order}", "idempotency_key": f"barrier-key-{order}",
                "command": command, "payload": payload,
            }))
        queue.put_nowait((3, len(messages), None))
        events: list[tuple[str, float]] = []

        async def process(_websocket: object, message: dict[str, object]) -> None:
            command = str(message["command"])
            suffix = str(message["payload"].get("node_id", "global"))
            events.append((f"start:{command}:{suffix}", time.perf_counter()))
            await asyncio.sleep(float(message["payload"].get("delay", 0)))
            events.append((f"end:{command}:{suffix}", time.perf_counter()))

        with patch.object(agent, "_process_command_message", side_effect=process):
            await asyncio.wait_for(agent._command_worker(CoreRecordingWebSocket(), queue), timeout=1)

        times = dict(events)
        self.assertLess(times["end:tap:3"], times["end:tap:1"])
        self.assertLess(times["end:tap:1"], times["start:quit:1"])
        self.assertLess(times["end:quit:1"], times["start:globalsetting:global"])
        self.assertLess(times["end:globalsetting:global"], times["start:tap:2"])

    async def test_quit_reports_and_replays_emulator_not_found_without_changing_failure(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        message = "command exited with exit code -1001"
        error = utils.CommandExecutionError(message, signed_return_code=-1001, stdout="Player don't exist!")
        request = {
            "idempotency_key": "missing-emulator",
            "deadline_unix_ms": int((time.time() + 5) * 1000),
            "command": "quit",
            "payload": {"node_id": 1},
        }

        with patch.object(agent, "_handle_command", side_effect=error) as handle:
            for request_id in ("first-quit", "second-quit"):
                await agent._process_command_message(websocket, {**request, "request_id": request_id})
            await agent._process_command_message(websocket, {
                **request, "request_id": "failed-launch", "idempotency_key": "failed-launch", "command": "launch",
            })

        self.assertEqual(handle.await_count, 2)
        expected = {
            "type": "command.result", "ok": False, "idempotency_key": "missing-emulator",
            "error": message, "error_code": "emulator_not_found",
        }
        self.assertEqual(websocket.sent[:2], [
            {**expected, "request_id": "first-quit"},
            {**expected, "request_id": "second-quit"},
        ])
        self.assertNotIn("error_code", websocket.sent[2])
        self.assertEqual(websocket.sent[2]["error"], message)

    async def test_idempotency_key_reuse_with_different_payload_is_rejected(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        websocket = CoreRecordingWebSocket()
        queue: asyncio.PriorityQueue[tuple[int, int, dict[str, object] | None]] = asyncio.PriorityQueue()
        deadline = int((time.time() + 5) * 1000)
        for request_id, value in (("first", 1), ("conflict", 2)):
            await agent._enqueue_command(
                queue,
                {
                    "request_id": request_id,
                    "idempotency_key": "conflicting-operation",
                    "deadline_unix_ms": deadline,
                    "command": "diagnostic_ping",
                    "payload": {"value": value},
                },
            )
        await agent._enqueue_command(queue, None)
        handled: list[dict[str, object]] = []

        async def fake_handle(_command: str, payload: dict[str, object]) -> dict[str, object]:
            handled.append(payload)
            return {"execution": len(handled)}

        with patch.object(agent, "_handle_command", side_effect=fake_handle):
            await agent._command_worker(websocket, queue)

        self.assertEqual(handled, [{"value": 1}])
        self.assertTrue(websocket.sent[0]["ok"])
        self.assertFalse(websocket.sent[1]["ok"])
        self.assertIn("different command or payload", str(websocket.sent[1]["error"]))

    async def test_idempotency_result_cache_is_bounded(self) -> None:
        agent = CoreAgent(test_config(), test_mode=True)
        for index in range(257):
            message = {"idempotency_key": f"operation-{index}"}
            agent._cache_command_result(
                message,
                fingerprint=f"fingerprint-{index}",
                result_message={"type": "command.result", "request_id": str(index), "ok": True, "payload": {}},
            )

        self.assertEqual(len(agent._idempotency_results), 256)
        self.assertNotIn("operation-0", agent._idempotency_results)
        self.assertIn("operation-256", agent._idempotency_results)


if __name__ == "__main__":
    unittest.main()
