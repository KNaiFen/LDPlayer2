from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from functools import partial
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from anyio.from_thread import start_blocking_portal
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import cv2
import httpx
import numpy as np
from fastapi import HTTPException

from backend import api
from backend.login_vault import DPAPIProtector, LoginVaultError, LoginVaultStore
from backend.ops_api import OpsRuntime
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.boot_flow import BootFlowRunner
from ldplayer2_core.config import parse_boot_flow
from ldplayer2_core.diagnostics import DiagnosticStore, Redactor
from ldplayer2_core.logger import diagnostic_logging
from ldplayer2_core.login_automation import LoginAutomationRunner
from ldplayer2_core.login_templates import (
    LoginTemplateError, LoginTemplateStore, normalize_login_template, referenced_asset_ids,
    validate_template_for_unattended_relogin,
)
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.supervision import SubsystemSupervisor
from ldplayer2_core.task_center import TaskCenter
from run_core_agent import BootReloginClient
from tests.helpers import FakeCommands, auth_headers, frozen_datetime, make_config, today_at_noon
from tests.testdata.harness import seeded_backend_client


PASSWORD = "Unit-Vault-Secret-9283"
USERNAME = "vault-test-account-421"
PASSPHRASE = "Unit-Vault-Passphrase-1735"
PACKAGE = "com.example.game"


class PortableProtector:
    def __init__(self):
        self.key = AESGCM.generate_key(bit_length=256)

    def protect(self, value):
        nonce = os.urandom(12)
        return nonce + AESGCM(self.key).encrypt(nonce, value, None)

    def unprotect(self, value):
        return AESGCM(self.key).decrypt(value[:12], value[12:], None)


def template():
    return {
        "id": "login", "name": "登号", "game_packages": [PACKAGE], "settle_seconds": 0,
        "steps": [
            {"id": "password", "name": "输入", "action": "input_text", "input_source": "password",
             "clear_first": False, "after_delay_seconds": 0, "locator": {"type": "none"}},
            {"id": "verified", "name": "确认", "action": "assert_success", "after_delay_seconds": 0,
             "locator": {"type": "ui", "text": "已登录"}},
        ],
        "manual_guards": [{"id": "captcha", "name": "验证码", "locator": {"type": "ui", "text": "验证码"}}],
        "relogin_detection": {
            "enabled": True,
            "logged_in_locators": [{"type": "ui", "text": "已登录"}],
            "logged_out_locators": [{"type": "ui", "text": "已掉登录"}],
        },
    }


def seed(store, core_id="Core_1", node_id=1):
    return store.upsert_node(core_id, node_id, username=USERNAME, password=PASSWORD,
                             login_template_id="login", auto_relogin_enabled=True)


class LoginVaultTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "data" / "login_vault.enc"
        self.protector = DPAPIProtector() if os.name == "nt" else PortableProtector()

    def test_native_dpapi_aes_roundtrip_node_aad_and_corruption(self):
        store = LoginVaultStore(self.path, protector=self.protector)
        first = seed(store)
        seed(store, node_id=2)
        self.assertEqual(first["credential_version"], 1)
        self.assertNotEqual(first["username_hint"], USERNAME)
        source = self.path.read_bytes()
        for secret in (USERNAME, PASSWORD):
            self.assertNotIn(secret.encode(), source)
            self.assertNotIn(secret, json.dumps(store.list_nodes()))
        raw = json.loads(source)
        key = self.protector.unprotect(base64.b64decode(raw["wrapped_master_key_b64"]))
        self.assertEqual(len(key), 32)
        self.assertNotIn(base64.b64encode(key), source)
        first_row, second_row = raw["nodes"]["Core_1:1"], raw["nodes"]["Core_1:2"]
        self.assertNotEqual(first_row["nonce_b64"], second_row["nonce_b64"])
        self.assertEqual(len(nonce := base64.b64decode(first_row["nonce_b64"])), 12)
        plaintext = AESGCM(key).decrypt(nonce, base64.b64decode(first_row["ciphertext_b64"]), b"Core_1:1")
        self.assertEqual(json.loads(plaintext), {"username": USERNAME, "password": PASSWORD})
        reopened = LoginVaultStore(self.path, protector=self.protector)
        self.assertEqual(reopened.get_plaintext_for_internal("Core_1", 1), (json.loads(plaintext), 1))

        wrong_user = LoginVaultStore(self.path, protector=PortableProtector())
        self.assertEqual(wrong_user.vault_error, "login_vault_unavailable")
        with self.assertRaisesRegex(LoginVaultError, "凭据库不可用"):
            wrong_user.delete_node("Core_1", 1)
        self.assertEqual(self.path.read_bytes(), source)
        second_row.update({k: first_row[k] for k in ("ciphertext_b64", "nonce_b64")})
        tampered = json.dumps(raw).encode()
        self.path.write_bytes(tampered)
        self.assertEqual(LoginVaultStore(self.path, protector=self.protector).vault_error, "login_vault_unavailable")
        self.assertEqual(self.path.read_bytes(), tampered)

    def test_encrypted_migration_and_explicit_recovery(self):
        source = LoginVaultStore(self.path, protector=self.protector)
        seed(source)
        bundle = source.export_encrypted_bundle(PASSPHRASE)
        for secret in (USERNAME, PASSWORD, PASSPHRASE):
            self.assertNotIn(secret, json.dumps(bundle))
        target_path = self.root / "second" / "login_vault.enc"
        target = LoginVaultStore(target_path, protector=PortableProtector())
        seed(target, node_id=2)
        before = target_path.read_bytes()
        for invalid_bundle, phrase in ((bundle, "wrong-passphrase"), ({**bundle, "ciphertext_b64": "broken"}, PASSPHRASE)):
            with self.assertRaises(LoginVaultError) as caught:
                target.import_encrypted_bundle(invalid_bundle, phrase, overwrite=True)
            self.assertEqual(caught.exception.status, 422)
            self.assertEqual(target_path.read_bytes(), before)
        self.assertEqual(target.import_encrypted_bundle(bundle, PASSPHRASE), {"imported": 1, "skipped": 0, "total": 1})
        self.assertEqual(target.import_encrypted_bundle(bundle, PASSPHRASE), {"imported": 0, "skipped": 1, "total": 1})
        self.assertFalse(target.get_node_summary("Core_1", 1)["auto_relogin_enabled"])
        self.assertEqual(target.get_plaintext_for_internal("Core_1", 1)[0]["password"], PASSWORD)
        self.path.write_bytes(b"damaged")
        failed = LoginVaultStore(self.path, protector=self.protector)
        with self.assertRaises(LoginVaultError):
            failed.import_encrypted_bundle(bundle, PASSPHRASE)
        self.assertEqual(self.path.read_bytes(), b"damaged")
        self.assertEqual(failed.import_encrypted_bundle(bundle, PASSPHRASE, overwrite=True)["imported"], 1)
        self.assertIsNone(failed.vault_error)
        failed.reset()
        self.assertEqual(failed.list_nodes(), [])

    def test_refuses_reparse_directory_without_touching_target(self):
        source = LoginVaultStore(self.path, protector=self.protector)
        seed(source)
        original = self.path.read_bytes()
        link = self.root / "linked"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.path.parent)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(self.path.parent, target_is_directory=True)
        unsafe = LoginVaultStore(link / self.path.name, protector=self.protector)
        self.assertEqual(unsafe.vault_error, "login_vault_unavailable")
        with self.assertRaises(LoginVaultError):
            unsafe.reset()
        self.assertEqual(self.path.read_bytes(), original)

    def test_pending_is_durable_and_reports_are_idempotent(self):
        store = LoginVaultStore(self.path, protector=self.protector)
        seed(store)
        key = ("Core_1", 1)
        begin = partial(store.begin_boot_attempt, *key, run_epoch="run-1", template_updated_at="template-1")
        report = partial(store.record_boot_report, *key)
        _, attempt = begin()
        aid = attempt["attempt_id"]
        other = LoginVaultStore(self.path, protector=self.protector)
        self.assertEqual(other.get_node_summary(*key)["pending_attempt"], attempt)
        self.assertTrue(other.is_node_relogin_blocked("Core_1:1"))
        with self.assertRaises(LoginVaultError):
            other.begin_boot_attempt(*key, run_epoch="run-2", template_updated_at="template-1")
        report(attempt_id=None, outcome="detect_timeout")
        self.assertEqual(store.get_node_summary(*key)["pending_attempt"], attempt)
        self.assertEqual(report(attempt_id=aid, outcome="failed", current_run_epoch="run-2"), {"stale": True})
        terminal = report(attempt_id=aid, outcome="failed")
        self.assertEqual(terminal["node"]["consecutive_failures"], 1)
        self.assertFalse(terminal["circuit_opened"])
        self.assertEqual(report(attempt_id=aid, outcome="failed"), {"duplicate": True})
        updated = store.upsert_node(*key, username=USERNAME, password=PASSWORD + "v2")
        self.assertEqual(updated["credential_version"], 2)
        self.assertEqual(report(attempt_id=aid, outcome="guard_triggered"), {"stale": True})
        for i in range(2):
            _, attempt = begin()
            terminal = report(attempt_id=attempt["attempt_id"], outcome="failed")
            self.assertEqual(terminal["circuit_opened"], i == 1)
        self.assertFalse(store.record_manual_login_succeeded(*key, expected_credential_version=1))
        self.assertTrue(store.record_manual_login_succeeded(*key, expected_credential_version=2))
        _, attempt = begin()
        terminal = report(attempt_id=attempt["attempt_id"], outcome="guard_triggered",
                          matched_guard="验证码", error_code="login_guard_triggered")
        self.assertTrue(terminal["circuit_opened"])
        self.assertEqual(terminal["node"]["last_guard"], "验证码")

    def test_detection_templates_validate_evidence_and_asset_budget(self):
        raw = template()
        raw["relogin_detection"].update(on_detect_timeout="reboot", logged_in_locators=[])
        with self.assertRaises(LoginTemplateError):
            normalize_login_template(raw)
        raw = template()
        raw["steps"][1]["on_timeout"] = "skip"
        with self.assertRaises(LoginTemplateError):
            validate_template_for_unattended_relogin(normalize_login_template(raw))
        raw = template()
        raw["steps"][1]["locator"] = {"type": "coords", "x": 10, "y": 20}
        with self.assertRaises(LoginTemplateError):
            validate_template_for_unattended_relogin(normalize_login_template(raw))
        raw = template()
        raw["relogin_detection"]["logged_out_locators"] = [{"type": "image", "asset_id": "detect"}]
        library = LoginTemplateStore(self.root / "templates")
        normalized = library.create_template(raw)
        validate_template_for_unattended_relogin(normalized)
        self.assertEqual(referenced_asset_ids(normalized), {"detect"})
        with self.assertRaisesRegex(LoginTemplateError, "缺少参考图"):
            library.build_detect_bundle("login")
        small = np.random.default_rng(0).integers(0, 256, (32, 32, 3), dtype=np.uint8)
        library.save_asset("login", cv2.imencode(".png", small)[1].tobytes(), asset_id="detect")
        detector = library.build_detect_bundle("login")
        self.assertNotIn("steps", detector)
        self.assertEqual(set(detector["assets_b64"]), {"detect"})
        self.assertEqual(library.export_template_bundle("login")["assets"][0]["asset_id"], "detect")
        large = np.random.default_rng(0).integers(0, 256, (500, 500, 3), dtype=np.uint8)
        library.save_asset("login", cv2.imencode(".png", large)[1].tobytes(), asset_id="detect")
        for build in (library.build_detect_bundle, library.build_execution_bundle):
            with self.assertRaises(LoginTemplateError) as caught:
                build("login")
            self.assertEqual(caught.exception.code, "template_assets_payload_too_large")

    def test_unattended_template_rejects_enabled_pause_and_every_invalid_assertion(self):
        good = normalize_login_template(template())
        for step, message in (
            ({"action": "pause_manual"}, "人工暂停"),
            ({"action": "assert_success", "locator": {"type": "none"}}, "必须配置控件"),
            ({"action": "assert_success", "locator": {"type": "coords", "x": 10, "y": 20}}, "必须配置控件"),
            ({"action": "assert_success", "locator": {"type": "ui", "text": "已登录"}, "on_timeout": "skip"}, "超时跳过"),
        ):
            with self.subTest(step=step):
                candidate = {**good, "steps": [*good["steps"], step]}
                with self.assertRaisesRegex(LoginTemplateError, message) as rejected:
                    validate_template_for_unattended_relogin(candidate)
                self.assertEqual(rejected.exception.status_code, 409)
                validate_template_for_unattended_relogin({**good, "steps": [*good["steps"], {**step, "enabled": False}]})


class LoginCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_managed_boot_states_only_acquire_on_exclusive_logout(self):
        for state, policy, expected in (
            ("logged_in", "fallback_start", True),
            ("logged_out", "fallback_start", True),
            ("timeout", "fallback_start", True),
            ("timeout", "reboot", False),
            ("ambiguous", "reboot", True),
            ("unreadable", "fallback_start", True),
        ):
            with self.subTest(state=state, policy=policy):
                normalized = normalize_login_template(template())
                detection = {**normalized["relogin_detection"], "detect_timeout_seconds": 0.04,
                             "poll_interval_seconds": 0.01, "on_detect_timeout": policy}
                if state == "unreadable":
                    detection["logged_in_locators"] = [{"type": "activity", "activity_contains": PACKAGE}]
                plan = {"eligible": True, **normalized, "relogin_detection": detection, "assets_b64": {}}
                cred = {"username": USERNAME, "password": PASSWORD}
                hook = SimpleNamespace(
                    fetch_detect_plan=AsyncMock(return_value=plan),
                    acquire=AsyncMock(return_value={"attempt_id": "attempt", "template": normalized,
                                                   "assets_b64": {}, "credentials": cred}),
                    report=AsyncMock(return_value={"ok": True}),
                )
                calls, ui_reads = [], []
                typed = False

                async def adb(argv, **kwargs):
                    nonlocal typed
                    command = " ".join(argv)
                    calls.append(command)
                    if "sys.boot_completed" in command:
                        return "1"
                    if "wm size" in command:
                        return "1280x720"
                    if "cat /data/local/tmp/ldp_ui_" in command:
                        texts = (["已登录"] if state == "logged_in" or typed else
                                 ["已登录", "已掉登录"] if state == "ambiguous" else
                                 ["已掉登录"] if state in {"logged_out", "unreadable"} else [])
                        ui_reads.append(tuple(texts))
                        return "<hierarchy>" + "".join(f'<node text="{t}" bounds="[0,0][10,10]"/>' for t in texts) + "</hierarchy>"
                    if "input text" in command:
                        typed = True
                    return ""

                sleeper = AsyncMock()
                result = await BootFlowRunner("adb", run=adb, sleep=sleeper, boot_relogin_hook=hook).run_for_node(
                    1, parse_boot_flow({"mode": "managed", "game_package": PACKAGE, "proxy_enabled": False,
                                       "executor_enabled": False, "game_wait_seconds": 25}),
                )
                self.assertEqual(result["ok"], expected)
                self.assertEqual("script_triggered" in result["steps"], expected)
                self.assertEqual(hook.acquire.await_count, int(state == "logged_out"))
                self.assertNotIn(25, [call.args[0] for call in sleeper.await_args_list])
                if state == "logged_out":
                    hook.report.assert_awaited_once_with(1, outcome="succeeded", attempt_id="attempt")
                    self.assertEqual(cred, {})
                    self.assertEqual(sum("input text" in call for call in calls), 1)
                    self.assertEqual(sum("monkey" in call and PACKAGE in call for call in calls), 1)
                else:
                    hook.report.assert_awaited_once_with(1, outcome="logged_in" if state == "logged_in" else "detect_timeout")
                    self.assertFalse(typed)
                    if state not in {"timeout", "unreadable"}:
                        self.assertEqual(len(ui_reads), 1)
                if not expected:
                    self.assertTrue(result["retryable"])

    async def test_unattended_guards_pause_and_duplicate_password_stop(self):
        normalized = normalize_login_template(template())
        runner = LoginAutomationRunner("adb", 1, normalized, {}, {"password": PASSWORD},
                                       run=AsyncMock(return_value="1280x720"), dump_ui=AsyncMock(
                                           return_value='<hierarchy><node text="验证码" bounds="[0,0][10,10]"/></hierarchy>'))
        result = await runner.run_flow(skip_launch_game=True, unattended=True)
        self.assertEqual((result["outcome"], result["matched_guard"]), ("guard_triggered", "验证码"))
        runner._run_secret_shell = AsyncMock()
        runner._dump_ui = AsyncMock(return_value="<hierarchy/>")
        password_step = normalized["steps"][0]
        normalized["steps"] = [password_step, {**password_step, "id": "repeat"}]
        result = await runner.run_flow(skip_launch_game=True, unattended=True)
        self.assertEqual(result["error_code"], "repeated_password_input")
        self.assertEqual(runner._run_secret_shell.await_count, 1)
        normalized["steps"] = [password_step]
        result = await runner.run_flow(skip_launch_game=True, unattended=True)
        self.assertEqual(result["error_code"], "unattended_missing_success_evidence")
        normalized["steps"] = [{"action": "pause_manual", "name": "暂停", "id": "pause"}]
        result = await runner.run_flow(skip_launch_game=True, unattended=True)
        self.assertEqual(result["outcome"], "manual_required")
        runner.credentials["password"] = "账号密码"
        result = await runner.run_flow(skip_launch_game=True, unattended=True)
        self.assertEqual(result["error_code"], "non_ascii_input_unsupported")

    async def test_core_client_enforces_tls_and_retries_report_only(self):
        config = SimpleNamespace(core_id="Core_1", token="core-secret",
                                 backend_ws_url="ws://remote.example/core/ws", backend_http_url="https://remote.example")
        client = BootReloginClient(SimpleNamespace(config=config, _ssl_context=lambda _: None))
        client.connection_token = "connection-secret"
        with self.assertRaises(PermissionError):
            await client.fetch_detect_plan(1, PACKAGE)
        config.backend_ws_url = "wss://remote.example/core/ws"
        config.backend_http_url = "http://remote.example"
        with self.assertRaises(PermissionError):
            await client.fetch_detect_plan(1, PACKAGE)
        config.backend_ws_url = "ws://[::1]/core/ws"
        config.backend_http_url = "http://127.0.0.1"
        requests = []

        def transport(request):
            self.assertEqual(request.headers["X-Core-Connection-Token"], "connection-secret")
            requests.append((request.url.path, json.loads(request.content)))
            if request.url.path.endswith("detect-plan"):
                return httpx.Response(200, json={"eligible": True, "plan_id": "plan", "relogin_detection": {}, "assets_b64": {}})
            if len(requests) < 4:
                return httpx.Response(503)
            return httpx.Response(200, json={"duplicate": True})

        real_client = httpx.AsyncClient
        with patch("run_core_agent.httpx.AsyncClient", side_effect=lambda **kw: real_client(
            transport=httpx.MockTransport(transport), **kw,
        )):
            await client.fetch_detect_plan(1, PACKAGE)
            report = await client.report(1, outcome="failed", attempt_id="single")
        self.assertTrue(report["duplicate"])
        self.assertEqual(len(requests), 4)
        self.assertEqual([request[1]["attempt_id"] for request in requests[1:]], ["single"] * 3)


class LoginTaskCenterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = today_at_noon()
        self.enterContext(patch("ldplayer2_core.task_center.datetime", frozen_datetime(self.now)))
        self.config = make_config(str(self.root / "metrics.sqlite3"))
        self.commands = FakeCommands(self.config)
        self.vault = LoginVaultStore(self.root / "login_vault.enc", protector=PortableProtector())
        self.center = TaskCenter(commands=self.commands, config=self.config,
                                 is_node_relogin_blocked=self.vault.is_node_relogin_blocked,
                                 pending_relogin_run_epoch=self.vault.pending_relogin_run_epoch)
        self.center.lifecycle_state = "running"
        self.windows = self.center.get_active_windows()
        self.center._set_active_windows(self.windows)
        self.addAsyncCleanup(self.center.stop)
        await self.center.launch(self.windows)

    async def test_guard_suppresses_inflight_inspection_and_active_actions_then_controlled_abort(self):
        center, node = self.center, self.center.nodes["default:1"]
        start, done = asyncio.Event(), asyncio.Event()

        async def screenshot(*args, **kwargs):
            start.set()
            await done.wait()
            return {"moved": True, "actions": [{"type": "reboot"}]}

        self.commands.screenshot_inspect = screenshot
        node.screenshot_before = "prior"
        inspect = asyncio.create_task(center._capture_and_inspect_screen(node, "fresh"))
        await start.wait()
        center.set_boot_relogin_guard("default", 1, 110)
        node.run_action_epoch_started_at = self.now - timedelta(seconds=5)
        node.run_active_tasks = ({"id": "task", "steps": [{"type": "tap", "x": 10, "y": 20}]},)
        self.assertIsNone(center._screenshot_due_at(node))
        await center._run_due_active_tasks()
        self.assertEqual(self.commands.active_calls, [])
        done.set()
        self.assertFalse(await inspect)
        self.assertFalse(node.need_reboot)

        self.assertTrue(await center.handle_boot_relogin_abort("default", 1, reason="relogin_failed", circuit_opened=False))
        node_metrics = center.metrics.get_node_daily(node.key)
        self.assertEqual((node_metrics.reboot_count, node_metrics.success_count, node_metrics.timeout_count), (0, 0, 0))
        self.assertEqual(self.commands.calls.count(("quit", "default", 1)), 1)
        self.assertEqual(center.admission.regular_slots(), 1)
        self.assertNotIn(node.key, center._boot_relogin_guard)
        self.assertEqual(center._boot_relogin_block_reason(node.key), "boot_relogin_backoff")
        center.clear_boot_relogin_backoff("default", 1)
        self.assertIsNone(center._boot_relogin_block_reason(node.key))

    async def test_pending_report_expiry_stops_scheduled_run_and_manual_run_is_not_forced(self):
        center = self.center
        seed(self.vault, "default")
        epoch = center.boot_relogin_run_epoch("default", 1)
        self.vault.begin_boot_attempt("default", 1, run_epoch=epoch, template_updated_at="v1")
        center.set_boot_relogin_guard("default", 1, 110)
        node = center.nodes["default:1"]
        actor = center.actors[node.key]
        with patch("ldplayer2_core.task_center.datetime", frozen_datetime(self.now + timedelta(seconds=111))):
            await center._evaluate_node_status(node, self.windows[0], progress_window=self.windows[0],
                                               expected_state_version=actor.state_version,
                                               running_by_core=None, sampled_at=self.now)
        self.assertFalse(node.status)
        blocked = next(x for x in center.preview_scheduler()["blocked_nodes"] if x["node_key"] == node.key)
        self.assertEqual(blocked["reason"], "boot_relogin_circuit_open")
        self.assertTrue(self.vault.is_node_relogin_blocked(node.key))
        await center.launch_node(1)
        self.assertTrue(node.status)
        center.set_boot_relogin_guard("default", 1, 110)
        self.assertFalse(await center.handle_boot_relogin_abort("default", 1, reason="manual_required", circuit_opened=True))
        self.assertTrue(node.status)
        self.assertNotIn(node.key, center._boot_relogin_guard)
        self.vault.reset_circuit("default", 1)
        self.assertFalse(self.vault.is_node_relogin_blocked(node.key))


class LoginOpsTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_login_credentials_waits_for_preflight_and_durable_job_creation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = make_config(str(root / "metrics.sqlite3"))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        registry = RemoteCoreRegistry(config=config)
        conn = await registry.register("default", SimpleNamespace(send_json=AsyncMock()), token=config.cores[0].token,
                                       capabilities={"ops_v1": True, "ops_features": ["account_login"], "ops_manual_decision": True})
        service = OpsService(OpsStore(root / "ops.sqlite3"), registry, center, lambda **kw: None)
        self.addAsyncCleanup(service.close)
        service._ready["default"] = conn
        registry.request = AsyncMock(return_value={"node_ids": [1, 2], "running_instances": [], "pending_recovery": False,
                                                  "launch_gate": "idle", "records_status": {"ok": True}})
        service.login_vault = LoginVaultStore(root / "login_vault.enc", protector=PortableProtector())
        original = seed(service.login_vault, "default", 1)
        service.login_templates.create_template({**template(), "id": "replacement"})
        entries = [{"core_id": "default", "node_id": node_id, "username": user, "password": "demo-new"}
                   for node_id, user in ((1, "new-account"), (2, "x" * 129), (999, "missing-node"))]
        csid = service.login_credentials.create_session(entries)["session_id"]
        params = {"template_id": "replacement", "credential_session_id": csid, "save_credentials_to_vault": True}

        for node_ids, error_type in (((1, 999), HTTPException), ((1, 2), LoginVaultError)):
            with self.subTest(node_ids=node_ids), self.assertRaises(error_type):
                await service.submit(OpsRequest(kind="account_login", params=params,
                                                targets=[{"core_id": "default", "node_id": node_id} for node_id in node_ids]))
            self.assertEqual(service.login_vault.get_node_summary("default", 1), original)

        request = OpsRequest(kind="account_login", targets=[{"core_id": "default", "node_id": 1}], params=params)
        with patch.object(service.store, "create", side_effect=sqlite3.IntegrityError("fixture insert failure")):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture insert failure"):
                await service.submit(request)
        self.assertEqual(service.login_vault.get_node_summary("default", 1), original)
        self.assertFalse(service.store.list(kind="account_login")["items"])

        self.assertEqual(len((await service.submit(request))["jobs"]), 1)
        saved = service.login_vault.get_node_summary("default", 1)
        self.assertEqual(saved["login_template_id"], "replacement")
        self.assertEqual(saved["credential_version"], original["credential_version"] + 1)

    async def test_vm_number_reuse_removal_and_saved_account_login_dispatch(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = make_config(str(root / "metrics.sqlite3"))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        registry = RemoteCoreRegistry(config=config)
        conn = await registry.register("default", SimpleNamespace(send_json=AsyncMock()), token=config.cores[0].token,
                                       capabilities={"ops_v1": True, "ops_features": ["account_login"], "ops_manual_decision": True})
        events = []
        service = OpsService(OpsStore(root / "ops.sqlite3"), registry, center, lambda **kw: events.append(kw))
        service.login_vault = LoginVaultStore(root / "login_vault.enc", protector=PortableProtector())
        service.login_templates.create_template(template())
        service._ready["default"] = conn
        self.addAsyncCleanup(service.close)
        vault = service.login_vault
        seed(vault, "default", 1)
        await service._finalize_vm_clone_batch("default", {"id": "clone", "params": {}},
                                              {"result": {"created": [{"node_id": 1, "profile_index": 3}]}})
        self.assertIsNone(vault.get_node_summary("default", 1))
        csid = service.login_credentials.create_session(
            [{"profile_index": 3, "username": USERNAME, "password": PASSWORD}],
        )["session_id"]
        clone = OpsRequest(kind="vm_clone_batch", core_ids=["default"], params={
            "template_node_id": 0, "nodes": [{"profile_index": 3}], "vault_template_id": "login",
            "save_credentials_to_vault": True, "auto_relogin_enabled": True, "auto_login_credential_session_id": csid,
        })
        await service._finalize_vm_clone_batch("default", {"id": "clone-save", "params": clone.params},
                                              {"result": {"created": [{"node_id": 1, "profile_index": 3}]}})
        self.assertTrue(vault.get_node_summary("default", 1)["auto_relogin_enabled"])
        _, attempt = vault.begin_boot_attempt("default", 1, run_epoch="1", template_updated_at="1")
        vault.record_boot_report("default", 1, attempt_id=attempt["attempt_id"], outcome="manual_required")
        self.assertTrue(vault.is_node_relogin_blocked("default:1"))

        sent_begins = []

        async def rpc(core_id, command, payload=None, **kwargs):
            if command == "ops_inspect":
                return {"node_ids": [1, 2], "running_instances": [], "pending_recovery": False,
                        "launch_gate": "idle", "records_status": {"ok": True}}
            self.assertEqual(command, "ops_begin")
            sent_begins.append(deepcopy(payload))
            return {"accepted": True}

        registry.request = rpc
        request = OpsRequest(kind="account_login", targets=[{"core_id": "default", "node_id": 1}],
                             params={"template_id": "login", "use_saved_credential": True})
        for verified in (False, True):
            queued = (await service.submit(request))["jobs"][0]
            item = service.get(queued["id"])["items"][0]
            attempts = service.store.dispatch([item["id"]])
            await service._begin(conn, service.store.pending(), attempts)
            self.assertEqual(sent_begins[-1]["params"]["_transient_credentials"][item["id"]]["password"], PASSWORD)
            await service.receive_event(conn, {
                "job_id": queued["id"], "item_id": item["id"], "attempt": attempts[item["id"]],
                "seq": 1, "state": "succeeded", "phase": "succeeded", "result": {
                    "ok": True, "completed_steps": [{"step_id": "verified", "status": "done"}] if verified else [],
                },
            })
            self.assertEqual(vault.is_node_relogin_blocked("default:1"), not verified)
        self.assertFalse(vault.is_node_relogin_blocked("default:1"))
        self.assertEqual(vault.get_node_summary("default", 1)["last_status"], "succeeded")
        await service._finalize_vm_remove("default", {"id": "remove", "params": {"auto_unregister_nodes": False}},
                                       {"result": {"removed": [{"node_id": 1}]}})
        self.assertIsNone(vault.get_node_summary("default", 1))
        for path in root.glob("*.sqlite3*"):
            self.assertNotIn(PASSWORD.encode(), path.read_bytes())
            self.assertNotIn(USERNAME.encode(), path.read_bytes())
        self.assertNotIn(PASSWORD, json.dumps(events))


class LoginVaultApiTests(unittest.TestCase):
    def test_real_management_and_own_current_core_boundaries_no_plaintext_exports(self):
        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            root = api.PROJECT_ROOT
            base = make_config(str(root / "data" / "relogin-test.sqlite3"))
            original_core = base.cores[0]
            core = replace(original_core, ops=replace(original_core.ops, boot_flow=parse_boot_flow({"mode": "managed"})))
            config = replace(base, cores=(core,))
            registry = RemoteCoreRegistry(config=config)
            commands = FakeCommands(config)
            center = TaskCenter(commands=commands, config=config)
            ops = OpsService(OpsStore(root / "data" / "relogin-ops.sqlite3"), registry, center, api._record_event)
            if os.name != "nt":
                ops.login_vault = LoginVaultStore(root / "data" / "login_vault.enc", protector=PortableProtector())
            ops.login_templates.create_template(template())
            diagnostics = DiagnosticStore(root / "data" / "relogin-diagnostics.sqlite3", Redactor())
            runtime = OpsRuntime(diagnostics, SubsystemSupervisor(diagnostics.redact), ops)
            params = {"resolved_game_package": PACKAGE}
            url = "/cores/default/nodes/1/boot-relogin"
            table = "/ops/login-vault/nodes/default/1"
            with (closing(diagnostics), diagnostic_logging(
                      diagnostics.emit, diagnostics.redact, backend_log=root / "data" / "relogin-test.log"),
                  start_blocking_portal() as portal, patch.object(client, "portal", portal),
                  patch.object(api, "task_center", center), patch.object(api, "core_registry", registry),
                  patch.object(api, "ops_runtime", runtime)):
                manager = auth_headers(client)
                self.assertEqual(client.get(table).status_code, 401)
                bad = client.put(table, headers=manager, json={"username": USERNAME, "password": [PASSWORD]})
                self.assertEqual(bad.status_code, 422)
                for secret in (USERNAME, PASSWORD):
                    self.assertNotIn(secret, bad.text)
                bad = client.post("/ops/login-vault/import", headers=manager,
                                  json={"bundle": {"credentials": {"password": PASSWORD}}, "passphrase": [PASSPHRASE]})
                self.assertEqual(bad.status_code, 422)
                for secret in (PASSWORD, PASSPHRASE):
                    self.assertNotIn(secret, bad.text)
                node = client.put(table, headers=manager, json={
                    "username": USERNAME, "password": PASSWORD, "login_template_id": "login", "auto_relogin_enabled": True,
                })
                self.assertEqual(node.status_code, 200, node.text)
                self.assertNotIn(PASSWORD, node.text)
                self.assertNotIn(USERNAME, node.text)
                portal.call(center.launch_node, 1)
                for action in ("detect-plan", "acquire", "report"):
                    response = client.post(f"{url}/{action}", headers=manager, json={})
                    self.assertEqual(response.status_code, 401, response.text)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertTrue(api._requires_auth(url + "/acquire/", "POST"))
                self.assertTrue(api._requires_auth(url + "/acquire", "GET"))
                base_headers = {"X-Core-Token": core.token}
                self.assertEqual(client.get(table, headers=base_headers).status_code, 401)
                self.assertEqual(client.post(url + "/detect-plan", headers=base_headers, json=params).status_code, 403)

                with client.websocket_connect("/core/ws") as socket:
                    socket.send_json({"type": "core.hello", "payload": {
                        "core_id": core.id, "token": core.token, "capabilities": {"boot_relogin": True},
                    }})
                    hello = socket.receive_json()
                    headers = {**base_headers, "X-Core-Connection-Token": hello["payload"]["boot_relogin_token"]}
                    plan = client.post(url + "/detect-plan", headers=headers, json=params)
                    self.assertEqual(plan.status_code, 200, plan.text)
                    self.assertTrue(plan.json()["eligible"])
                    self.assertNotIn("steps", plan.json())
                    self.assertNotIn("credentials", plan.json())
                    plan_id = plan.json()["plan_id"]
                    acquire = client.post(url + "/acquire", headers=headers, json={**params, "plan_id": plan_id})
                    self.assertEqual(acquire.status_code, 200, acquire.text)
                    self.assertEqual(acquire.headers["cache-control"], "no-store")
                    self.assertEqual(acquire.json()["credentials"]["password"], PASSWORD)
                    reopened = LoginVaultStore(ops.login_vault.path, protector=ops.login_vault._protector)
                    pending = reopened.get_node_summary("default", 1)["pending_attempt"]
                    self.assertEqual(pending["attempt_id"], acquire.json()["attempt_id"])
                    self.assertFalse(client.post(url + "/detect-plan", headers=headers, json=params).json()["eligible"])
                    self.assertEqual(client.post(url + "/acquire", headers=headers,
                                                 json={**params, "plan_id": plan_id}).status_code, 409)
                    report_body = {"plan_id": plan_id, "attempt_id": pending["attempt_id"], "outcome": "guard_triggered",
                                   "matched_guard": "captcha", "error_code": "login_guard_triggered"}
                    report = client.post(url + "/report", headers=headers, json=report_body)
                    self.assertEqual(report.json(), {"ok": True}, report.text)
                    self.assertTrue(client.post(url + "/report", headers=headers, json=report_body).json()["duplicate"])
                    self.assertTrue(center.nodes["default:1"].status)
                with client.websocket_connect("/core/ws") as test_socket:
                    test_socket.send_json({"type": "core.hello", "payload": {
                        "core_id": core.id, "token": core.token, "capabilities": {"test_mode": True, "boot_relogin": True},
                    }})
                    self.assertNotIn("boot_relogin_token", test_socket.receive_json()["payload"])
                    for action in ("detect-plan", "acquire", "report"):
                        self.assertEqual(client.post(f"{url}/{action}", headers=headers, json={}).status_code, 403)
                vault_node = client.get(table, headers=manager).json()
                self.assertTrue(vault_node["circuit_open"])
                self.assertEqual(vault_node["consecutive_failures"], 1)
                self.assertFalse(client.post(table + "/reset-circuit", headers=manager).json()["circuit_open"])
                bundle = client.post("/ops/login-vault/export", headers=manager, json={"passphrase": PASSPHRASE})
                self.assertEqual(bundle.status_code, 200, bundle.text)
                self.assertEqual(bundle.headers["cache-control"], "no-store")
                self.assertNotIn(PASSWORD, bundle.text)
                self.assertNotIn(PASSPHRASE, bundle.text)
                self.assertTrue(diagnostics.flush().result(timeout=5))
                exported = client.post("/ops/diagnostics/export", headers=manager, json={})
                self.assertEqual(exported.status_code, 200, exported.text[:200])
                with ZipFile(io.BytesIO(exported.content)) as archive:
                    self.assertNotIn("login_vault.enc", archive.namelist())
                    for name in archive.namelist():
                        for secret in (USERNAME, PASSWORD, PASSPHRASE):
                            self.assertNotIn(secret.encode(), archive.read(name))
                portal.call(center.stop)
                portal.call(registry.close_connection_cleanup_tasks)
            for path in (*root.glob("*.json"), *(root / "data").glob("*.sqlite3*"), root / "data" / "relogin-test.log"):
                for secret in (USERNAME, PASSWORD, PASSPHRASE):
                    self.assertNotIn(secret.encode(), path.read_bytes())


class BootReloginBlindAuditHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_screencap_and_unknown_errors_settle_pending_and_pre_issue_409_continues(self) -> None:
        from ldplayer2_core.boot_flow import BootFlowRunner
        from ldplayer2_core.config import BootFlowConfig
        from ldplayer2_core.login_automation import LoginAutomationError
        from run_core_agent import BootReloginRejectedError

        reported: list[dict] = []

        class _HookError:
            def __init__(self) -> None:
                self.finished: list[int] = []

            async def fetch_detect_plan(self, node_id: int, pkg: str) -> dict:
                return {
                    "eligible": True,
                    "plan_id": "a" * 32,
                    "base_width": 1280,
                    "base_height": 720,
                    "assets_b64": {},
                    "relogin_detection": {
                        "enabled": True,
                        "detect_timeout_seconds": 5,
                        "poll_interval_seconds": 0.5,
                        "on_detect_timeout": "fallback_start",
                        "logged_in_locators": [{"type": "ui", "text": "主城"}],
                        "logged_out_locators": [{"type": "ui", "text": "登录"}],
                    },
                }

            async def acquire(self, node_id: int, pkg: str) -> dict:
                return {
                    "attempt_id": "b" * 32,
                    "template": {"id": "t1", "name": "T1", "base_width": 1280, "base_height": 720, "steps": [], "manual_guards": []},
                    "assets_b64": {},
                    "credentials": {"username": "u", "password": "p"},
                }

            async def report(self, node_id: int, *, outcome: str, **details) -> dict:
                reported.append({"outcome": outcome, **details})
                return {"ok": True}

            def finish_node(self, node_id: int) -> None:
                self.finished.append(node_id)

        async def fake_run(cmd, **kwargs):
            joined = " ".join(str(x) for x in cmd)
            if "getprop" in joined:
                return "1"
            if "service check activity" in joined:
                return "Service activity: found"
            if "resolve-activity" in joined:
                return "com.tanyu.cjhwy/.MainActivity"
            return ""

        hook = _HookError()
        runner = BootFlowRunner("adb.exe", run=fake_run, sleep=AsyncMock(), post_boot_settle_seconds=0)
        runner.boot_relogin_hook = hook
        cfg = BootFlowConfig(mode="managed", proxy_enabled=False, executor_enabled=False, game_package="com.tanyu.cjhwy")

        with patch("ldplayer2_core.login_automation.LoginAutomationRunner.detect_login_state",
                   AsyncMock(return_value={"state": "logged_out"})), \
             patch("ldplayer2_core.login_automation.LoginAutomationRunner.run_flow",
                   AsyncMock(side_effect=LoginAutomationError("unexpected_custom_error", "boom"))):
            res = await runner.run_for_node(1, cfg)
        self.assertFalse(res["ok"])
        self.assertEqual(hook.finished, [1])
        self.assertEqual(reported[-1]["error_code"], "relogin_failed")

        # Pre-issue 409 falls back to normal script trigger ("continue") rather than aborting idle VM.
        class _Hook409(_HookError):
            async def acquire(self, node_id: int, pkg: str) -> dict:
                raise BootReloginRejectedError(409, "plan stale")

        hook_409 = _Hook409()
        runner.boot_relogin_hook = hook_409
        with patch("ldplayer2_core.login_automation.LoginAutomationRunner.detect_login_state",
                   AsyncMock(return_value={"state": "logged_out"})):
            res_409 = await runner.run_for_node(1, cfg)
        self.assertTrue(res_409["ok"])
        self.assertIn("script_triggered", res_409["steps"])
        self.assertEqual(hook_409.finished, [1])

    async def test_disabled_node_short_circuits_zero_http_and_insecure_ws_blocks_account_login(self) -> None:
        from run_core_agent import BootReloginClient
        from backend.ops_service import OpsService
        from backend.ops_store import OpsStore
        from ldplayer2_core.admission import UnifiedAdmission
        from ldplayer2_core.login_templates import build_official_starter_template

        # 1. BootReloginClient 0ms short-circuit when enabled_node_ids excludes node_id
        agent = SimpleNamespace(
            config=SimpleNamespace(core_id="c1", token="t", backend_http_url="http://127.0.0.1:8000", backend_ws_url="ws://127.0.0.1:8000/core/ws"),
            _ssl_context=lambda _: None,
        )
        client = BootReloginClient(agent)
        client.connection_token = "tok"
        client.set_enabled_nodes([5, 8])
        client._post = AsyncMock(side_effect=AssertionError("must not issue HTTP for disabled node"))
        out = await client.fetch_detect_plan(1, "com.tanyu.cjhwy")
        self.assertEqual(out, {"eligible": False})

        # 2. OpsService._begin rejects remote non-TLS connection for account_login
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = OpsStore(root / "ops.sqlite3")
            admission = UnifiedAdmission()
            events: list[dict] = []
            insecure_conn = SimpleNamespace(
                core_id="Core_1",
                generation=1,
                is_secure_or_loopback=False,
                capabilities={"ops_v1": True, "ops_features": ["account_login", "vm_clone_batch"], "ops_manual_decision": True},
                send_lock=asyncio.Lock(),
                websocket=SimpleNamespace(send_json=AsyncMock()),
            )
            registry = SimpleNamespace(
                config=SimpleNamespace(
                    cores=[SimpleNamespace(id="Core_1", ops=SimpleNamespace(
                        maintenance_concurrency=2,
                        boot_flow=SimpleNamespace(executor_package="com.xxexecutor.app"),
                    ))],
                    nodes=[SimpleNamespace(core_id="Core_1", node_id=10)],
                ),
                connections={"Core_1": insecure_conn},
                is_current_connection=lambda c: c is insecure_conn,
                request=AsyncMock(side_effect=AssertionError("must not send ops_begin over insecure remote WS")),
            )
            task_center = SimpleNamespace(
                nodes={"Core_1:10": object()},
                admission=admission,
                check_maintenance_admission=lambda: None,
                request_replan=lambda *a, **kw: None,
                clear_boot_relogin_backoff=lambda *a, **kw: None,
                _admission_connections=lambda: {"Core_1"},
            )
            service = OpsService(store, registry, task_center, lambda **kw: events.append(kw))
            service._ready["Core_1"] = insecure_conn
            tpl = service.login_templates.create_template(build_official_starter_template("cjhwy_official"))
            service.login_vault.upsert_node("Core_1", 10, username="u10", password="p10", login_template_id=tpl["id"])

            async def fake_inspect(core_id, cmd, payload=None, **kw):
                return {
                    "ops_v1": True,
                    "ops_features": ["account_login"],
                    "pending_recovery": False,
                    "launch_gate": "idle",
                    "node_ids": [10],
                    "running_instances": [],
                    "records_status": {"ok": True},
                }

            registry.request = fake_inspect
            from backend.ops_service import OpsRequest
            created = await service.submit(OpsRequest(
                kind="account_login",
                targets=[{"core_id": "Core_1", "node_id": 10}],
                params={"template_id": tpl["id"], "use_saved_credential": True, "concurrency": 1},
            ))
            job_id = created["jobs"][0]["id"]
            item = service.get(job_id)["items"][0]
            attempts = store.dispatch([item["id"]])
            registry.request = AsyncMock(side_effect=AssertionError("must not send ops_begin over insecure remote WS"))
            await service._begin(insecure_conn, [store.pending()[0]], attempts)
            failed_item = service.get(job_id)["items"][0]
            self.assertEqual(failed_item["state"], "failed")
            self.assertEqual(failed_item["error_code"], "core_transport_insecure")

            # 3. _finalize_vm_clone_batch emits warning event when save_credentials_to_vault session expired
            await service._finalize_vm_clone_batch(
                "Core_1",
                {"id": "job_clone_1", "params": {"save_credentials_to_vault": True, "auto_login_credential_session_id": "expired", "auto_register_nodes": False}},
                {"result": {"created": [{"profile_index": 0, "node_id": 25, "name": "New25"}]}},
            )
            self.assertTrue(any(e.get("action") == "vm_clone_vault_credential_missing" and e.get("node_id") == 25 for e in events))

    async def test_pre_detect_taps_schema_bundling_and_runtime_guards(self) -> None:
        # 1. Schema validation: defaults to [], rejects activity and >6 items, bundles referenced PNGs
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = template()
            norm_default = normalize_login_template(raw)
            self.assertEqual(norm_default["relogin_detection"]["pre_detect_taps"], [])

            bad_act = template()
            bad_act["relogin_detection"]["pre_detect_taps"] = [{"type": "activity", "activity_contains": "Main"}]
            with self.assertRaises(LoginTemplateError):
                normalize_login_template(bad_act)

            too_many = template()
            too_many["relogin_detection"]["pre_detect_taps"] = [{"type": "coords", "x": 10, "y": 10}] * 7
            with self.assertRaises(LoginTemplateError):
                normalize_login_template(too_many)

            with_img = template()
            with_img["relogin_detection"]["pre_detect_taps"] = [
                {"type": "image", "asset_id": "notice_close"},
                {"type": "coords", "x": 640, "y": 360},
            ]
            store = LoginTemplateStore(root / "templates")
            created = store.create_template(with_img)
            self.assertEqual(referenced_asset_ids(created), {"notice_close"})
            small = np.random.default_rng(7).integers(0, 256, (24, 24, 3), dtype=np.uint8)
            store.save_asset("login", cv2.imencode(".png", small)[1].tobytes(), asset_id="notice_close")
            detect_bundle = store.build_detect_bundle("login")
            self.assertEqual(set(detect_bundle["assets_b64"]), {"notice_close"})
            self.assertEqual(len(detect_bundle["relogin_detection"]["pre_detect_taps"]), 2)

        # 2. Runtime: dismiss notice via UI tap -> tap coords -> reveal logged_in (zero acquire)
        stage = "notice"
        taps: list[tuple[int, int]] = []

        async def adb_sequence(argv, **kwargs):
            nonlocal stage
            cmd = " ".join(argv)
            if "wm size" in cmd:
                return "1280x720"
            if "input tap" in cmd:
                parts = cmd.split()
                tx, ty = int(parts[-2]), int(parts[-1])
                taps.append((tx, ty))
                if stage == "notice" and (tx, ty) == (1120, 62):
                    stage = "title"
                elif stage == "title" and (tx, ty) == (640, 500):
                    stage = "logged_in"
                return ""
            if "cat /data/local/tmp/ldp_ui_" in cmd:
                if stage == "notice":
                    return '<hierarchy><node text="关闭公告" bounds="[1100,42][1140,82]"/></hierarchy>'
                if stage == "title":
                    return '<hierarchy><node text="点击进入" bounds="[600,480][680,520]"/></hierarchy>'
                return '<hierarchy><node text="已登录" bounds="[0,0][100,40]"/></hierarchy>'
            return ""

        det_tpl = normalize_login_template(template())
        detection = {
            **det_tpl["relogin_detection"],
            "detect_timeout_seconds": 1.0,
            "poll_interval_seconds": 0.01,
            "pre_detect_taps": [
                {"type": "ui", "text_contains": "关闭公告"},
                {"type": "coords", "x": 640, "y": 500},
            ],
        }
        runner = LoginAutomationRunner("adb", 1, det_tpl, {}, {}, run=adb_sequence)
        res = await runner.detect_login_state(detection, pre_tap_cooldown=0.0, pre_coords_cooldown=0.0)
        self.assertEqual(res["state"], "logged_in")
        self.assertEqual(taps, [(1120, 62), (640, 500)])

        # 3. Runtime: when already logged_in on first round, pre_detect_taps never fire
        taps.clear()
        stage = "logged_in"
        res_direct = await runner.detect_login_state(detection, pre_tap_cooldown=0.0, pre_coords_cooldown=0.0)
        self.assertEqual(res_direct["state"], "logged_in")
        self.assertEqual(taps, [])

        # 4. Runtime: max trigger cap bounds repeated taps when target never clears
        taps.clear()
        stage = "notice"
        cap_detection = {
            **det_tpl["relogin_detection"],
            "detect_timeout_seconds": 0.08,
            "poll_interval_seconds": 0.01,
            "pre_detect_taps": [{"type": "ui", "text_contains": "关闭公告"}],
        }

        async def adb_sticky_notice(argv, **kwargs):
            cmd = " ".join(argv)
            if "wm size" in cmd:
                return "1280x720"
            if "input tap" in cmd:
                parts = cmd.split()
                taps.append((int(parts[-2]), int(parts[-1])))
                return ""
            if "cat /data/local/tmp/ldp_ui_" in cmd:
                return '<hierarchy><node text="关闭公告" bounds="[1100,42][1140,82]"/></hierarchy>'
            return ""

        sticky_runner = LoginAutomationRunner("adb", 1, det_tpl, {}, {}, run=adb_sticky_notice)
        res_timeout = await sticky_runner.detect_login_state(
            cap_detection,
            pre_tap_cooldown=0.0,
            pre_tap_max_triggers=2,
        )
        self.assertEqual(res_timeout["state"], "timeout")
        self.assertEqual(len(taps), 2)
