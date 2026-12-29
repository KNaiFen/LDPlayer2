from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
from threading import Event
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import api
from backend.ops_api import make_ops_router
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.admission import UnifiedAdmission
from ldplayer2_core.config import CoreOpsConfig
from ldplayer2_core.ops_executor import ChallengeGate, OPS_COMMANDS, OpsExecutor
from ldplayer2_core.operation_records import GateBudget
from ldplayer2_core.remote_commands import RemoteCoreError
from run_core_agent import CoreAgent, _summarize_command_payload
from tests.testdata.harness import seeded_backend_client


def event(job, item, state="succeeded", *, attempt=1, seq=1):
    return {"job_id": job, "item_id": item, "attempt": attempt, "seq": seq, "phase": state, "state": state}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = OpsStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "ops.db")

    def create(self, *, core="a", state="succeeded", cycle=None, split=False):
        targets = {core: [f"{core}:1"]}
        if split:
            targets["b"] = ["b:1"]
        group = self.store.create("noop_node", "node_online", targets, {},
                                  source="schedule" if cycle else "manual", schedule_cycle_key=cycle)
        jobs = []
        for stub in group["jobs"]:
            job = self.store.get(stub["id"])
            jid, iid = job["id"], job["items"][0]["id"]
            if state != "queued":
                self.store.dispatch([iid])
                self.assertEqual(self.store.merge(job["core_id"], event(jid, iid, state)), (True, True))
            jobs.append((jid, iid))
        return jobs

    def test_foreign_keys_on_every_connection_and_cascade(self):
        (job, item), = self.create()
        for _ in range(2):
            with closing(self.store.connect()) as db, db:
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE ops_items SET job_id='unknown' WHERE id=?", (item,))
        with closing(self.store.connect()) as db, db:
            db.execute("DELETE FROM ops_jobs WHERE id=?", (job,))
            self.assertIsNone(db.execute("SELECT id FROM ops_items WHERE id=?", (item,)).fetchone())

    def test_prune_only_discardable_batches_and_preserve_complete_split_group(self):
        (unresolved, _), = self.create(state="recovery_required")
        (queued, _), = self.create(state="queued")
        (retained, source), (sibling, _) = self.create(split=True)
        (removed_backup, removed_source), = self.create()
        (older_anchor, _), = self.create(cycle="cycle-1")
        (anchor, _), = self.create(cycle="cycle-2")
        (other_anchor, _), = self.create(core="b", cycle="cycle-1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.create(cycle="cycle-2")
        with closing(self.store.connect()) as db, db:
            db.executemany("""INSERT INTO disk_backups
                (id,source_item_id,core_id,node_id,vm_uuid,disk_type,source_disk_path,source_identity_json,
                 backup_kind,host_rel_key,size_bytes,allocated_bytes,status,created_at)
                VALUES (?,?,'a',1,'vm','data.vmdk','test.vmdk','{}','compact_bak','test.vmdk.bak',1,1,?,'now')""",
                [(source, source, "retained"), (removed_source, removed_source, "cleaned")])
        for _ in range(201):
            self.create()
        self.assertEqual(self.store.prune(), 3)
        for job in (unresolved, queued, retained, sibling, anchor, other_anchor):
            self.assertIsNotNone(self.store.get(job))
        self.assertIsNone(self.store.get(older_anchor))
        self.assertIsNone(self.store.get(removed_backup))
        self.assertEqual(len(self.store.list(limit=500)["items"]), 206)

    def test_transitions_attempt_and_sequence(self):
        (job, item), = self.create(state="queued")
        self.assertEqual(self.store.merge("a", event(job, item)), (False, False))
        self.assertEqual(self.store.dispatch([item]), {item: 1})
        self.assertEqual(self.store.merge("b", event(job, item)), (False, False))
        self.assertEqual(self.store.merge("a", event(job, item, attempt=2)), (False, False))
        self.assertEqual(self.store.merge("a", event(job, item, "recovery_required")), (True, True))
        self.assertTrue(self.store.request_cancel(job))
        self.assertEqual(self.store.get(job)["items"][0]["state"], "recovery_required")
        self.assertEqual(self.store.merge("a", event(job, item, "cancelled", seq=2)), (True, True))
        self.assertEqual(self.store.merge("a", event(job, item, "running")), (True, False))
        self.assertEqual(self.store.merge("a", event(job, item, "running", seq=3)), (False, False))
        self.assertEqual(self.store.get(job)["status"], "cancelled")

    def test_public_mode_selection_rejects_all_overrides(self):
        for extras in ({"mode": "host_exclusive"}, {"mode_override": "host_exclusive"},
                       {"params": {"mode": "host_exclusive"}}):
            with self.assertRaises(ValidationError):
                OpsRequest.model_validate({"kind": "noop", "core_ids": ["a"], **extras})

    def test_account_login_verification_parameters_are_strict_and_backward_compatible(self):
        body = OpsRequest.model_validate({
            "kind": "account_login", "targets": [{"core_id": "a", "node_id": 1}],
            "params": {"template_id": "tpl", "credential_session_id": "a" * 32},
        })
        self.assertEqual(body.params.get("verification_mode", "standard"), "standard")
        self.assertFalse(body.params.get("allow_remote_challenge", False))
        for params in (
            {"template_id": "tpl", "credential_session_id": "a" * 32, "verification_mode": "other"},
            {"template_id": "tpl", "credential_session_id": "a" * 32, "allow_remote_challenge": "true"},
        ):
            with self.assertRaises(ValidationError):
                OpsRequest.model_validate({
                    "kind": "account_login", "targets": [{"core_id": "a", "node_id": 1}], "params": params,
                })

    def test_challenge_input_route_is_strict_and_disables_caching(self):
        jobs = SimpleNamespace(send_challenge_input=AsyncMock(return_value={
            "ok": True, "job_id": "job", "item_id": "item", "challenge_id": "c" * 32,
        }))
        app = FastAPI()
        app.include_router(make_ops_router(lambda: SimpleNamespace(jobs=jobs), lambda: SimpleNamespace(), lambda: None))
        with TestClient(app) as client:
            response = client.post("/ops/jobs/job/items/item/challenge-input",
                                   json={"challenge_id": "c" * 32, "code": "123456"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("cache-control"), "no-store")
            self.assertEqual(response.json()["challenge_id"], "c" * 32)
            invalid = client.post("/ops/jobs/job/items/item/challenge-input",
                                  json={"challenge_id": "c" * 32, "code": "123456", "extra": "x"})
            self.assertEqual(invalid.status_code, 422)

    def test_challenge_code_is_hidden_from_core_command_log_summary(self):
        self.assertEqual(_summarize_command_payload({"challenge_id": "safe", "code": "123456"}),
                         {"challenge_id": "safe", "code": "***"})


class ReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = OpsStore(self.root / "backend.db")
        self.cmds = SimpleNamespace(paths=SimpleNamespace(ldconsole=str(self.root / "a" / "ldconsole.exe")))
        self.executor = OpsExecutor("a", self.root / "ops" / "a", self.cmds, run=AsyncMock(return_value="1,vm,0,0,0,-1,-1"))
        self.admission = UnifiedAdmission()
        self.registry = SimpleNamespace(config=SimpleNamespace(cores=[
                                            SimpleNamespace(id=core_id, ops=CoreOpsConfig()) for core_id in ("a", "b")]),
                                        connections={}, request=AsyncMock(side_effect=self.remote))
        self.registry.is_current_connection = lambda conn: self.registry.connections.get(conn.core_id) is conn
        self.connections = {}
        for generation, core in enumerate(("a", "b"), 1):
            conn = SimpleNamespace(core_id=core, generation=generation, capabilities=self.executor.capabilities(),
                                   send_lock=asyncio.Lock(), websocket=SimpleNamespace(send_json=AsyncMock()))
            self.connections[core] = self.registry.connections[core] = conn
        self.admission.bind(lambda: 4, set, lambda: self.registry.connections)
        self.center = SimpleNamespace(admission=self.admission, _admission_connections=lambda: self.registry.connections,
                                      nodes={"a:1": object(), "b:1": object()},
                                      check_maintenance_admission=Mock(), request_replan=Mock())
        self.audit = Mock()
        self.ops = OpsService(self.store, self.registry, self.center, self.audit)
        self.lost_begin = False
        self.got_begin = asyncio.Event()
        self.finish = asyncio.Event()
        self.executor.handlers["noop"] = self.handler
        await self.ops.reconcile(self.connections["a"])
        await self.ops.reconcile(self.connections["b"])

    async def asyncTearDown(self):
        self.finish.set()
        await asyncio.gather(*self.executor._active)
        await self.ops.close()

    async def handler(self, entry, params, gate):
        self.assertEqual(json.loads(self.executor.path.read_bytes())[entry["item_id"]]["state"], "running")
        self.got_begin.set()
        await self.finish.wait()
        return {"ok": True}

    async def remote(self, core, command, payload=None, **kwargs):
        self.assertIs(kwargs["expected_connection"], self.registry.connections[core])
        if command == "ops_begin":
            job = self.store.get(payload["job_id"])
            self.assertEqual(job["items"][0]["state"], "running")
            self.assertEqual(job["items"][0]["attempt"], payload["attempt"])
            result = await self.executor.command(command, payload)
            if self.lost_begin:
                self.finish.set()
                await asyncio.gather(*self.executor._active)
                raise RemoteCoreError("response lost")
            return result
        return await self.executor.command(command, payload or {})

    def submit(self):
        result = self.ops.enqueue("noop", {"a": ["a"]}, {})
        job = result["jobs"][0]["id"]
        self.ops._advance()
        return job

    async def test_lost_begin_response_reconciles_durable_execution_once(self):
        self.lost_begin = True
        job = self.submit()
        await asyncio.gather(*self.ops._rpc_tasks.values())
        saved = self.store.get(job)
        self.assertEqual(saved["status"], "succeeded")
        self.assertEqual(saved["items"][0]["attempt"], 1)
        self.assertEqual(sum(call.args[1] == "ops_begin" for call in self.registry.request.call_args_list), 1)
        self.assertTrue(self.got_begin.is_set())

    async def test_lost_terminal_ack_is_replayed_after_commit_without_state_change(self):
        job = self.submit()
        await self.got_begin.wait()
        self.finish.set()
        await asyncio.gather(*self.executor._active)
        terminal, = self.executor.events()
        conn = self.connections["a"]
        seen = []

        async def ack(message):
            self.assertEqual(self.store.get(job)["status"], "succeeded")
            seen.append(message)
            if len(seen) == 1:
                raise OSError("ACK lost")
            self.executor.ack(message["payload"])

        conn.websocket.send_json.side_effect = ack
        self.assertTrue(await self.ops.receive_event(conn, terminal))
        first = self.store.get(job)
        self.assertEqual(self.executor.events(), [terminal])
        self.assertTrue(await self.ops.receive_event(conn, terminal))
        self.assertEqual(self.store.get(job), first)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(self.executor.events(), [])
        self.assertEqual([call.kwargs["action"] for call in self.audit.call_args_list],
                         ["job_started", "job_finished"])

    async def test_core_process_restart_reports_unconfirmed_item_without_rerun(self):
        job = self.submit()
        await self.got_begin.wait()
        restarted = OpsExecutor("a", self.executor.data_dir, self.cmds, run=self.executor.run)
        old, = self.executor.events()
        recovery, = restarted.events()
        self.assertEqual((recovery["attempt"], recovery["seq"]), (old["attempt"], old["seq"] + 1))
        self.assertEqual(recovery["state"], "recovery_required")
        self.assertTrue(await self.ops.receive_event(self.connections["a"], recovery))
        self.assertEqual(self.store.counts()["recovery_required_jobs"], 1)
        self.assertEqual(self.store.get(job)["status"], "recovery_required")
        duplicate = await restarted.command("ops_begin", {key: recovery[key] for key in ("job_id", "attempt", "item_id")})
        self.assertEqual(duplicate["state"], "recovery_required")
        self.assertFalse(restarted._active)

    async def test_snapshot_missing_keeps_claim_and_rejects_replaced_connection(self):
        job = self.store.create("noop_node", "node_online", {"a": ["a:1"]}, {})["jobs"][0]["id"]
        item = self.store.get(job)["items"][0]["id"]
        self.store.dispatch([item])
        self.ops.restore()
        old = self.connections["a"]
        conn = SimpleNamespace(**{**vars(old), "generation": 99})
        self.registry.connections["a"] = conn
        self.assertFalse(await self.ops.receive_event(old, event(job, item)))
        await self.ops.reconcile(conn)
        self.ops._advance()
        saved, = self.store.get(job)["items"]
        self.assertEqual((saved["state"], saved["wait_reason"], saved["attempt"]),
                         ("running", "awaiting_reconciliation", 1))
        self.assertTrue(self.admission.is_node_owned("a:1"))
        self.assertFalse(any(call.args[1] == "ops_begin" for call in self.registry.request.call_args_list))

    async def reconnect_after_lost_begin(self, kind):
        old = self.connections["a"]
        self.admission.record_sample("a", old, self.admission.begin_sample(), ())
        job = self.ops.enqueue(kind, {"a": ["a"]}, {})["jobs"][0]["id"]

        async def drop_begin(core, command, payload, **kwargs):
            self.assertEqual((core, command, payload["job_id"]), ("a", "ops_begin", job))
            self.ops.disconnected(old)
            del self.registry.connections[core]
            raise RemoteCoreError("response lost before Core accepted the job")

        with patch.object(self.registry, "request", new=AsyncMock(side_effect=drop_begin)):
            self.ops._advance()
            await self.ops._rpc_tasks["a"]
        conn = SimpleNamespace(**{**vars(old), "generation": 99})
        self.registry.connections["a"] = conn
        await self.ops.reconcile(conn)
        item, = self.store.get(job)["items"]
        self.assertEqual((item["state"], item["wait_reason"], item["attempt"]),
                         ("running", "awaiting_reconciliation", 1))
        self.assertNotIn(item["id"], self.executor.entries)
        return job, conn

    async def test_missing_host_job_retains_drain_until_trusted_idle_recovery(self):
        job, conn = await self.reconnect_after_lost_begin("noop_host")
        for sample in ("1,vm,0,0,0,-1,42", "invalid list2"):
            with self.subTest(sample=sample):
                self.executor.run.return_value = sample
                result = await self.ops.recover(job, "all")
                self.assertTrue(result["pending_recovery"])
                self.assertEqual(result["job"]["items"][0]["wait_reason"], "awaiting_reconciliation")
                self.assertTrue(self.admission.host_is_draining("a"))
                self.assertEqual(self.ops._hosts["a"], job)

        self.executor.run.return_value = "1,vm,0,0,0,-1,-1"
        result = await self.ops.recover(job, "all")
        self.assertTrue(result["recovered"])
        self.assertFalse(result["pending_recovery"])
        item, = result["job"]["items"]
        self.assertEqual((item["state"], item["error_code"]), ("failed", "outcome_unconfirmed"))
        self.assertFalse(self.admission.host_is_draining("a"))
        self.assertNotIn("a", self.ops._hosts)

        self.admission.record_sample("a", conn, self.admission.begin_sample(), ())
        new_job = self.ops.enqueue("noop_host", {"a": ["a"]}, {})["jobs"][0]["id"]
        self.ops._advance()
        await self.ops._rpc_tasks["a"]
        await asyncio.gather(*self.executor._active)
        await self.ops.reconcile(conn)
        self.assertEqual(self.store.get(new_job)["status"], "succeeded")

    async def test_missing_slotless_job_recovers_while_host_is_busy(self):
        job, _ = await self.reconnect_after_lost_begin("noop")
        self.executor.run.return_value = "1,vm,0,0,1,41,42"
        result = await self.ops.recover(job, "all")
        self.assertTrue(result["recovered"])
        self.assertFalse(result["pending_recovery"])
        item, = result["job"]["items"]
        self.assertEqual((item["state"], item["error_code"]), ("failed", "outcome_unconfirmed"))

    async def test_missing_node_job_stays_pending_after_partial_recovery(self):
        job = self.store.create("noop_node", "node_online", {"a": ["a:1", "a:2"]}, {})["jobs"][0]["id"]
        self.store.dispatch([item["id"] for item in self.store.get(job)["items"]])
        self.ops.restore()
        await self.ops.reconcile(self.connections["a"])
        self.executor.run.return_value = "1,vm,0,0,0,-1,-1\n2,vm,0,0,1,41,42"

        result = await self.ops.recover(job, "all")
        self.assertTrue(result["pending_recovery"])
        first, second = result["job"]["items"]
        self.assertEqual((first["state"], second["state"], second["wait_reason"]),
                         ("failed", "running", "awaiting_reconciliation"))
        self.assertFalse(self.admission.is_node_owned("a:1"))
        self.assertTrue(self.admission.is_node_owned("a:2"))

    async def test_proxy_bind_dispatch_accepts_current_version_after_backend_restart(self):
        frozen = {"port": 8388, "ss_client_host": "192.0.2.5", "expected_method": "aes-256-gcm",
                  "expected_password_fingerprint": "fingerprint", "expected_gateway_version": "old-process"}
        current = {**frozen, "expected_gateway_version": "current-process"}
        job, = self.store.create("proxy_bind", "node_online", {"a": ["a:1"]},
                                 {"by_core": {"a": {"bindings": {"1": frozen}}}})["jobs"]
        self.ops.proxy = SimpleNamespace(
            parameters=Mock(return_value={"bindings": {"1": current}}),
            gateway_matches=Mock(side_effect=lambda core, version: version == "current-process"),
        )
        self.ops._ready["a"] = self.connections["a"]
        self.admission.record_sample("a", self.connections["a"], self.admission.begin_sample(), ())

        self.ops._advance()

        item, = self.store.get(job["id"])["items"]
        self.assertEqual(item["wait_reason"], "awaiting_slot")
        self.assertTrue(self.admission.is_intercepted(item["target_key"]))
        self.assertFalse(self.admission.is_node_owned(item["target_key"]))
        self.assertIn(("a", "current-process"),
                      {call.args for call in self.ops.proxy.gateway_matches.call_args_list})

    async def test_backend_releases_capacity_for_regular_turn_between_groups(self):
        job = self.store.create("noop_node", "node_online", {"a": ["a:1", "a:2"]}, {})["jobs"][0]["id"]
        first, second = self.store.get(job)["items"]
        self.store.dispatch([first["id"]])
        self.ops.restore()
        for core, conn in self.connections.items():
            self.admission.record_sample(core, conn, self.admission.begin_sample(), ())
        conn = self.connections["a"]
        self.ops.observe_gate(conn, {"launch_gate": "holding_maintenance"})
        self.ops.observe_gate(conn, {"launch_gate": "idle"})
        await self.ops.receive_event(conn, event(job, first["id"]))
        self.assertEqual(self.admission.regular_slots("a"), 4)
        self.assertTrue(self.admission.is_intercepted(second["target_key"]))
        self.ops._advance()
        self.assertEqual(self.store.get(job)["items"][1]["state"], "queued")

    async def test_account_login_preserves_verification_options_on_dispatch_and_retry(self):
        self.connections["a"].capabilities.update(ops_features=["account_login"], ops_manual_decision=True)
        self.ops.login_templates.create_template({
            "id": "tpl", "name": "自动验证", "steps": [{
                "id": "verified", "action": "assert_success", "locator": {"type": "ui", "text": "已登录"},
            }],
        })
        self.ops.login_vault = Mock(vault_error=None)
        self.ops.login_vault.get_node_summary.return_value = {"has_credential": True, "username_hint": "t***t"}
        self.ops.login_vault.get_plaintext_for_internal.return_value = ({"username": "test", "password": "test"}, 1)
        body = OpsRequest.model_validate({
            "kind": "account_login", "targets": [{"core_id": "a", "node_id": 1}],
            "params": {"template_id": "tpl", "use_saved_credential": True,
                       "verification_mode": "auto", "allow_remote_challenge": True},
        })
        job, = (await self.ops.submit(body))["jobs"]
        for core, conn in self.connections.items():
            self.admission.record_sample(core, conn, self.admission.begin_sample(), ())
        with patch.object(self.registry, "request", AsyncMock(return_value={"accepted": True})) as request:
            self.ops._advance()
            await self.ops._rpc_tasks["a"]
        core, command, payload = request.await_args.args
        self.assertEqual((core, command, payload["job_id"]), ("a", "ops_begin", job["id"]))
        await self.ops.receive_event(self.connections["a"], event(job["id"], payload["item_id"], "failed"))
        retry, = (await self.ops.retry(job["id"]))["jobs"]
        for params in (self.store.get(job["id"])["params"], payload["params"], self.store.get(retry["id"])["params"]):
            self.assertEqual(params["verification_mode"], "auto")
            self.assertIs(params["allow_remote_challenge"], True)

    async def test_preview_splits_cores_then_cancel_and_retry_only_failed_or_cancelled(self):
        body = OpsRequest(kind="noop", core_ids=["a", "b", "a"])
        self.assertEqual((await self.ops.preview(body))["split_cores"], ["a", "b"])
        batch = await self.ops.submit(body)
        first, second = batch["jobs"]
        self.assertEqual(first["batch_group_id"], second["batch_group_id"])
        self.assertEqual((first["core_id"], second["core_id"]), ("a", "b"))
        job = self.ops.cancel(first["id"])
        self.assertTrue(job["cancel_requested"])
        self.assertEqual(job["status"], "queued")
        self.ops._advance()
        self.assertEqual(self.ops.get(first["id"])["status"], "cancelled")
        retry, = (await self.ops.retry(first["id"]))["jobs"]
        self.assertNotEqual(retry["id"], first["id"])

    def test_all_ops_names_pass_the_real_command_validator(self):
        import time
        self.assertEqual(len(OPS_COMMANDS), 7)
        self.assertIn("ops_manual_decision", OPS_COMMANDS)
        self.assertIn("ops_challenge_input", OPS_COMMANDS)
        for name in OPS_COMMANDS:
            CoreAgent._validate_command_request({"command": name, "request_id": "1", "idempotency_key": "1",
                "deadline_unix_ms": int(time.time() * 1000) + 5000, "payload": {}})

    async def test_challenge_input_requires_exact_attempt_and_stays_out_of_accepted_file(self):
        item_id = "item-1"
        self.executor.entries[item_id] = {
            "job_id": "job-1", "item_id": item_id, "attempt": 2, "kind": "account_login",
            "mode": "node_online", "target": 1, "state": "running", "event": {"phase": "waiting_challenge"},
        }
        self.executor._save()
        gate = ChallengeGate(
            job_id="job-1", item_id=item_id, attempt=2, challenge_id="c" * 32,
            expires_at=asyncio.get_running_loop().time() + 10, max_length=6, digits_only=True,
            max_attempts=2, attempts_used=0, event=asyncio.Event(),
        )
        self.executor._challenge_gates[item_id] = gate
        wrong_id = await self.executor.command("ops_challenge_input", {
            "job_id": "job-1", "item_id": item_id, "attempt": 2, "challenge_id": "wrong", "code": "123456",
        })
        wrong_attempt = await self.executor.command("ops_challenge_input", {
            "job_id": "job-1", "item_id": item_id, "attempt": 1, "challenge_id": "c" * 32, "code": "123456",
        })
        invalid_code = await self.executor.command("ops_challenge_input", {
            "job_id": "job-1", "item_id": item_id, "attempt": 2, "challenge_id": "c" * 32, "code": "１２３４５６",
        })
        self.assertFalse(wrong_id["accepted"])
        self.assertFalse(wrong_attempt["accepted"])
        self.assertFalse(invalid_code["accepted"])
        accepted = await self.executor.command("ops_challenge_input", {
            "job_id": "job-1", "item_id": item_id, "attempt": 2, "challenge_id": "c" * 32, "code": "123456",
        })
        self.assertTrue(accepted["accepted"])
        self.assertEqual(gate.code, "123456")
        self.assertEqual(gate.attempts_used, 1)
        self.assertNotIn(b"123456", self.executor.path.read_bytes())

    async def test_account_login_verification_outcomes_cover_auto_and_manual_evidence(self):
        class Gate:
            budget = GateBudget()
            state = "idle"
            deadline = asyncio.get_running_loop().time() + 120
            seen_group_budget = None

            async def enter(self, *_args, **kwargs):
                self.seen_group_budget = kwargs.get("group_budget")
                return None

            async def recover(self, **_kwargs):
                return {"ok": True}

        cases = (
            ("manual", {"verification_mode": "standard"}, {"ok": True, "marked_manual_success": True},
             "verified_manual", True),
            ("verified", {"verification_mode": "auto"}, {"ok": True, "success_verified": True},
             "verified_auto", True),
            ("missing", {"verification_mode": "auto"}, {"ok": True}, "failed", False),
            ("prefailed", {"verification_mode": "auto"}, {"ok": False}, "failed", False),
            ("already_logged_in", {"verification_mode": "standard"},
             {"ok": False, "outcome": "failed", "error_code": "already_logged_in",
              "error": "节点当前已有已登录的账号，请先退出旧账号后再执行登号"}, "failed", False),
            ("detect_timeout", {
                "verification_mode": "auto",
                "template": {
                    "manual_timeout_seconds": 60,
                    "relogin_detection": {"enabled": True, "detect_timeout_seconds": 300},
                },
            },
             {"ok": False, "outcome": "manual_required", "error_code": "login_state_detect_timeout",
              "error": "在 30 秒内未检测到登录界面特征"}, "failed", False),
            ("legacy", {"verification_mode": "standard"}, {"ok": True}, "unverified", True),
        )
        for suffix, params, result, expected, ok in cases:
            item_id = f"item-{suffix}"
            entry = {"job_id": f"job-{suffix}", "item_id": item_id, "attempt": 1, "kind": "account_login",
                     "mode": "node_online", "target": 1, "cancel_requested": False, "state": "running"}
            self.executor.entries[item_id] = entry

            async def handler(_entry, _params, _gate, value=result):
                return dict(value)

            self.executor.handlers["account_login"] = handler
            gate = Gate()
            await self.executor._execute("account_login", "node_online", params,
                                         [{"item_id": item_id, "attempt": 1, "target": 1}], gate)
            saved = self.executor.entries[item_id]
            self.assertEqual(saved["event"]["result"]["verification_outcome"], expected, saved)
            self.assertEqual(saved["event"]["result"]["ok"], ok)
            if suffix == "already_logged_in":
                self.assertEqual(saved["event"]["error_code"], "already_logged_in")
                self.assertEqual(saved["event"]["error_message"], "节点当前已有已登录的账号，请先退出旧账号后再执行登号")
            if suffix == "detect_timeout":
                self.assertEqual(saved["event"]["error_code"], "login_state_detect_timeout")
                self.assertEqual(saved["event"]["error_message"], "在 30 秒内未检测到登录界面特征")
                self.assertGreaterEqual(gate.seen_group_budget, 665.0)
            if suffix == "missing":
                self.assertEqual(saved["event"]["result"]["error_code"], "unattended_missing_success_evidence")
            if suffix == "prefailed":
                self.assertNotIn("error_code", saved["event"]["result"])
                self.assertEqual(saved["event"]["error_code"], "operation_failed")

    async def test_challenge_input_rejects_expired_duplicate_and_exhausted_gates(self):
        item_id = "item-challenge-rejections"
        self.executor.entries[item_id] = {
            "job_id": "job-1", "item_id": item_id, "attempt": 1, "kind": "account_login",
            "mode": "node_online", "target": 1, "state": "running", "event": {"phase": "waiting_challenge"},
        }
        payload = {"job_id": "job-1", "item_id": item_id, "attempt": 1,
                   "challenge_id": "c" * 32, "code": "123456"}

        expired = ChallengeGate(
            job_id="job-1", item_id=item_id, attempt=1, challenge_id=payload["challenge_id"],
            expires_at=asyncio.get_running_loop().time() - 1, max_length=6, digits_only=True,
            max_attempts=2, attempts_used=0, event=asyncio.Event(),
        )
        self.executor._challenge_gates[item_id] = expired
        rejected = await self.executor.command("ops_challenge_input", payload)
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["error"], "远程挑战已过期")

        duplicate = ChallengeGate(
            job_id="job-1", item_id=item_id, attempt=1, challenge_id=payload["challenge_id"],
            expires_at=asyncio.get_running_loop().time() + 10, max_length=6, digits_only=True,
            max_attempts=2, attempts_used=1, event=asyncio.Event(), code="123456",
        )
        self.executor._challenge_gates[item_id] = duplicate
        rejected = await self.executor.command("ops_challenge_input", payload)
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["error"], "远程挑战尝试次数已用尽或已受理")

        exhausted = ChallengeGate(
            job_id="job-1", item_id=item_id, attempt=1, challenge_id=payload["challenge_id"],
            expires_at=asyncio.get_running_loop().time() + 10, max_length=6, digits_only=True,
            max_attempts=1, attempts_used=1, event=asyncio.Event(),
        )
        self.executor._challenge_gates[item_id] = exhausted
        rejected = await self.executor.command("ops_challenge_input", payload)
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["error"], "远程挑战尝试次数已用尽或已受理")


class WebSocketFlowTests(unittest.TestCase):
    def test_snapshot_rpc_can_receive_its_result_through_the_live_ws_reader(self):
        with seeded_backend_client() as client:
            config = api.config
            core = config.cores[0]
            jobs = api.proxy_bindings.ops
            ready = Event()
            reconcile = jobs.reconcile

            async def observe(connection):
                await reconcile(connection)
                if jobs._ready.get(core.id) is connection:
                    ready.set()

            with (patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
                  patch.object(jobs, "reconcile", observe), client.websocket_connect("/core/ws") as ws):
                ws.send_json({"type": "core.hello", "payload": {"core_id": core.id, "token": core.token,
                              "capabilities": {"ops_v1": True, "ops_features": ["noop"]}}})
                self.assertEqual(ws.receive_json()["type"], "core.hello.ok")
                request = ws.receive_json()
                self.assertEqual(request["command"], "ops_snapshot")
                ws.send_json({"type": "command.result", "request_id": request["request_id"], "ok": True,
                              "payload": {"items": [], "launch_gate": "idle"}})
                self.assertTrue(ready.wait(2))
