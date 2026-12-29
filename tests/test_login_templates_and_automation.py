from __future__ import annotations

import asyncio
import base64
from collections import deque
from concurrent.futures import Future
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import cv2
import numpy as np

from backend.login_credentials import LoginCredentialVault, mask_username
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.admission import UnifiedAdmission
from ldplayer2_core.login_automation import (
    LoginAutomationError,
    LoginAutomationRunner,
    capture_ui_snapshot,
    _encode_android_input_text,
    match_template_image,
    match_ui_nodes,
    parse_top_activity,
    parse_uiautomator_xml,
    test_locator_on_device as evaluate_device_locator,
)
from ldplayer2_core.login_templates import (
    LoginTemplateError,
    LoginTemplateStore,
    build_official_starter_template,
    normalize_login_template,
)
from ldplayer2_core.operation_records import GateBudget
from ldplayer2_core.ops_executor import OpsExecutor


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int] = (20, 40, 60), *, marker: tuple[int, int, int, int] | None = None) -> bytes:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[:, :] = color
    if marker is not None:
        x1, y1, x2, y2 = marker
        cv2.rectangle(img, (x1, y1), (x2, y2), (240, 210, 50), -1)
        cv2.circle(img, ((x1 + x2) // 2, (y1 + y2) // 2), max(4, min(x2 - x1, y2 - y1) // 4), (30, 80, 220), -1)
    ok, encoded = cv2.imencode(".png", img)
    assert ok
    return encoded.tobytes()


class LoginTemplateStoreTests(unittest.TestCase):
    def test_relogin_detection_numeric_ranges_and_legacy_defaults(self) -> None:
        raw = build_official_starter_template("configurable_detection")
        detection = raw["relogin_detection"]
        detection.update(
            detect_timeout_seconds=5,
            pre_tap_cooldown_seconds=0.5,
            pre_tap_max_triggers=1,
        )
        normalized = normalize_login_template(raw)["relogin_detection"]
        self.assertEqual(normalized["detect_timeout_seconds"], 5)
        self.assertEqual(normalized["pre_tap_cooldown_seconds"], 0.5)
        self.assertEqual(normalized["pre_tap_max_triggers"], 1)

        detection.update(detect_timeout_seconds=300, pre_tap_cooldown_seconds=30, pre_tap_max_triggers=30)
        normalized = normalize_login_template(raw)["relogin_detection"]
        self.assertEqual(normalized["detect_timeout_seconds"], 300)
        self.assertEqual(normalized["pre_tap_cooldown_seconds"], 30)
        self.assertEqual(normalized["pre_tap_max_triggers"], 30)

        for key, value in (
            ("detect_timeout_seconds", 4.99),
            ("detect_timeout_seconds", 300.01),
            ("pre_tap_cooldown_seconds", 0.49),
            ("pre_tap_cooldown_seconds", 30.01),
            ("pre_tap_max_triggers", 0),
            ("pre_tap_max_triggers", 31),
        ):
            with self.subTest(key=key, value=value):
                invalid = build_official_starter_template("configurable_detection")
                invalid["relogin_detection"][key] = value
                with self.assertRaises(LoginTemplateError):
                    normalize_login_template(invalid)

        legacy = build_official_starter_template("configurable_detection")
        legacy["relogin_detection"].pop("pre_tap_cooldown_seconds", None)
        legacy["relogin_detection"].pop("pre_tap_max_triggers", None)
        defaults = normalize_login_template(legacy)["relogin_detection"]
        self.assertEqual(defaults["pre_tap_cooldown_seconds"], 2.5)
        self.assertEqual(defaults["pre_tap_max_triggers"], 6)

    def test_crud_duplicate_export_import_and_assets(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp) / "login_templates")
            starter = build_official_starter_template("cjhwy_official")
            created = store.create_template(starter)
            self.assertEqual(created["id"], "cjhwy_official")
            self.assertEqual(created["game_packages"], ["com.tanyu.cjhwy"])

            png = _make_png_bytes(48, 24, (10, 20, 30), marker=(6, 4, 42, 20))
            asset = store.save_asset(
                "cjhwy_official", png, asset_id="btn_login", label="登录按钮", default_region=[1, 2, 40, 22],
            )
            self.assertEqual(asset["width"], 48)
            self.assertEqual(asset["height"], 24)
            self.assertEqual(asset["default_region"], [1, 2, 40, 22])
            manifest = json.loads(store._asset_meta_path("cjhwy_official").read_text(encoding="utf-8"))
            self.assertEqual(manifest["btn_login"]["default_region"], [1, 2, 40, 22])
            self.assertEqual(store.list_assets("cjhwy_official")[0]["default_region"], [1, 2, 40, 22])
            self.assertEqual(store.get_template("cjhwy_official")["assets"][0]["default_region"], [1, 2, 40, 22])

            updated_steps = list(created["steps"])
            updated_steps.append({
                "id": "tap_img",
                "name": "点击参考图按钮",
                "action": "tap",
                "enabled": True,
                "on_timeout": "manual",
                "after_delay_seconds": 0.5,
                "locator": {"type": "image", "asset_id": "btn_login", "threshold": 0.85},
            })
            updated = store.update_template("cjhwy_official", {**created, "steps": updated_steps})
            self.assertEqual(len(updated["steps"]), len(created["steps"]) + 1)

            bundle = store.build_execution_bundle("cjhwy_official")
            self.assertIn("btn_login", bundle["assets_b64"])

            copied = store.duplicate_template("cjhwy_official", new_name="4399 渠道模板", new_id="cjhwy_4399")
            self.assertEqual(copied["id"], "cjhwy_4399")
            self.assertEqual(len(copied["assets"]), 1)
            self.assertEqual(copied["assets"][0]["default_region"], [1, 2, 40, 22])
            self.assertIsNotNone(store.read_asset_bytes("cjhwy_4399", "btn_login"))

            exported = store.export_template_bundle("cjhwy_4399")
            self.assertEqual(exported["kind"], "ldp_login_template_bundle")
            self.assertEqual(len(exported["assets"]), 1)
            self.assertEqual(exported["assets"][0]["default_region"], [1, 2, 40, 22])

            reimported = store.import_template_bundle(exported, overwrite=False)
            self.assertNotEqual(reimported["id"], "cjhwy_4399")
            self.assertEqual(len(reimported["assets"]), 1)
            self.assertEqual(reimported["assets"][0]["default_region"], [1, 2, 40, 22])

            legacy_bundle = dict(exported)
            legacy_bundle["template"] = {**exported["template"], "id": "legacy_bundle"}
            legacy_bundle["assets"] = [{k: v for k, v in exported["assets"][0].items() if k != "default_region"}]
            legacy_import = store.import_template_bundle(legacy_bundle)
            self.assertIsNone(legacy_import["assets"][0]["default_region"])

            legacy_meta = json.loads(store._asset_meta_path("cjhwy_4399").read_text(encoding="utf-8"))
            del legacy_meta["btn_login"]["default_region"]
            store._asset_meta_path("cjhwy_4399").write_text(json.dumps(legacy_meta), encoding="utf-8")
            self.assertIsNone(store.list_assets("cjhwy_4399")[0]["default_region"])
            self.assertIsNone(store.get_template("cjhwy_4399")["assets"][0]["default_region"])
            legacy_meta["btn_login"]["default_region"] = [1.5, 2, 40, 22]
            store._asset_meta_path("cjhwy_4399").write_text(json.dumps(legacy_meta), encoding="utf-8")
            self.assertIsNone(store.list_assets("cjhwy_4399")[0]["default_region"])

            with self.assertRaises(LoginTemplateError) as ctx:
                store.delete_asset("cjhwy_official", "btn_login")
            self.assertEqual(ctx.exception.code, "asset_in_use")
            self.assertIn("btn_login", store.build_execution_bundle("cjhwy_official")["assets_b64"])
            store.update_template("cjhwy_official", created)
            self.assertTrue(store.delete_asset("cjhwy_official", "btn_login"))
            self.assertIsNone(store.read_asset_bytes("cjhwy_official", "btn_login"))

            self.assertTrue(store.delete_template("cjhwy_4399"))
            self.assertIsNone(store.get_template("cjhwy_4399"))

    def test_rejects_invalid_ids_and_non_png_assets(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp) / "login_templates")
            store.create_template(build_official_starter_template("safe_tpl"))
            with self.assertRaises(LoginTemplateError):
                store.get_template("../escape")
            with self.assertRaises(LoginTemplateError):
                store.save_asset("safe_tpl", b"not a png", asset_id="bad")

    def test_asset_region_validation_and_metadata_patch(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp))
            store.create_template(build_official_starter_template("region_tpl"))
            png = _make_png_bytes(48, 24, marker=(6, 4, 42, 20))
            for region in ([1, 2, 3], [1, True, 20, 22], [1, 2.0, 20, 22], [20, 2, 4, 22],
                           [-1, 2, 20, 22], [1, 2, 20, 8193]):
                with self.subTest(region=region), self.assertRaises(LoginTemplateError) as error:
                    store.save_asset("region_tpl", png, default_region=region)
                self.assertEqual((error.exception.code, error.exception.status_code), ("invalid_asset_region", 422))

            store.save_asset("region_tpl", png, asset_id="sample", label="示例", default_region=[1, 2, 30, 20])
            changed = store.update_asset_metadata("region_tpl", "sample", label="  更新名称  ")
            self.assertEqual(changed["label"], "更新名称")
            self.assertEqual(changed["default_region"], [1, 2, 30, 20])
            changed = store.update_asset_metadata("region_tpl", "sample", default_region=(2, 3, 29, 19))
            self.assertEqual(changed["default_region"], [2, 3, 29, 19])
            changed = store.update_asset_metadata("region_tpl", "sample", default_region=None)
            self.assertIsNone(changed["default_region"])
            self.assertEqual(changed["label"], "更新名称")
            for template_id, asset_id, expected_code in (
                ("missing", "sample", "template_not_found"),
                ("region_tpl", "missing", "asset_not_found"),
            ):
                with self.subTest(template_id=template_id, asset_id=asset_id), self.assertRaises(LoginTemplateError) as error:
                    store.update_asset_metadata(template_id, asset_id, label="新名")
                self.assertEqual((error.exception.code, error.exception.status_code), (expected_code, 404))

    def test_remote_challenges_normalize_and_protect_image_assets(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp) / "login_templates")
            template = store.create_template({
                "id": "remote_tpl", "name": "远程挑战", "steps": [
                    {"id": "verify", "name": "完成登录校验", "action": "assert_success",
                     "locator": {"type": "ui", "text": "成功"}},
                ],
            })
            self.assertEqual(template["remote_challenges"], [])
            store.save_asset(template["id"], _make_png_bytes(48, 24, marker=(6, 4, 42, 20)), asset_id="otp")
            normalized = store.update_template(template["id"], {
                **template,
                "remote_challenges": [{
                    "id": "sms", "name": "短信验证码", "enabled": True, "challenge_type": "sms_otp",
                    "locator": {"type": "image", "asset_id": "otp"},
                    "input_locator": {"type": "ui", "class_name": "EditText"},
                    "submit_locator": {"type": "ui", "text": "确定"}, "prompt": "请输入短信验证码",
                }],
            })
            challenge = normalized["remote_challenges"][0]
            self.assertEqual((challenge["max_length"], challenge["timeout_seconds"], challenge["max_attempts"]),
                             (6, 120, 3))
            with self.assertRaises(LoginTemplateError) as ctx:
                store.delete_asset(template["id"], "otp")
            self.assertEqual(ctx.exception.code, "asset_in_use")
            for patch_fields in (
                {"locator": {"type": "none"}},
                {"locator": {"type": "coords", "x": 1, "y": 2}},
                {"input_locator": {"type": "none"}},
                {"max_length": 33},
                {"digits_only": "true"},
            ):
                rule = dict(challenge)
                rule.update(patch_fields)
                with self.subTest(patch_fields=patch_fields), self.assertRaises(LoginTemplateError):
                    store.update_template(template["id"], {**normalized, "remote_challenges": [rule]})
            invalid_rule = {**challenge, "max_attemps": 2}
            with self.assertRaises(LoginTemplateError) as unknown:
                store.update_template(template["id"], {**normalized, "remote_challenges": [invalid_rule]})
            self.assertEqual(unknown.exception.code, "invalid_remote_challenge")
            self.assertEqual(unknown.exception.status_code, 422)

    def test_legacy_detection_steps_can_be_read_but_not_saved_or_dispatched(self) -> None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp))
            draft = {**build_official_starter_template(), "steps": [{"action": "assert_success", "locator": {"type": "none"}}]}
            stored = store.create_template(draft)
            tid = stored["id"]
            self.assertEqual(stored["steps"][0]["locator"]["type"], "none")
            for action in ("wait_ui", "assert_success"):
                with self.subTest(action=action):
                    stored["steps"][0].update(action=action, locator={"type": "coords", "x": 20, "y": 30})
                    with self.assertRaisesRegex(LoginTemplateError, "不能使用纯坐标定位") as saving:
                        store.update_template(tid, stored)
                    self.assertEqual(saving.exception.status_code, 422)
                    store.index_path.write_text(json.dumps({"templates": {tid: stored}}), encoding="utf-8")
                    self.assertEqual(store.get_template(tid)["steps"][0]["locator"]["type"], "coords")
                    with self.assertRaisesRegex(LoginTemplateError, "必须配置控件") as dispatch:
                        store.build_execution_bundle(tid)
                    self.assertEqual(dispatch.exception.status_code, 409)


class LoginCredentialVaultTests(unittest.TestCase):
    def test_ttl_rebind_and_consume(self) -> None:
        clock = [1000.0]
        vault = LoginCredentialVault(now_monotonic=lambda: clock[0])
        self.assertEqual(mask_username("13812345678"), "13***78")

        sess = vault.create_session(
            [
                {"profile_index": 0, "username": "player_alpha", "password": "Secret#123!"},
                {"profile_index": 1, "username": "player_beta", "password": "Secret#456!"},
            ],
            ttl_seconds=300,
        )
        sid = sess["session_id"]
        self.assertTrue(vault.has_any_profile(sid))
        rebound = vault.rebind_cloned_targets(sid, "Core_1", [
            {"profile_index": 0, "node_id": 15},
            {"profile_index": 1, "node_id": 16},
        ])
        self.assertEqual(rebound, ["Core_1:15", "Core_1:16"])
        self.assertEqual(vault.get_for_dispatch(sid, "Core_1:15"), {"username": "player_alpha", "password": "Secret#123!"})

        vault.consume_target(sid, "Core_1:15")
        self.assertIsNone(vault.get_for_dispatch(sid, "Core_1:15"))
        self.assertTrue(vault.has_target(sid, "Core_1:16"))

        clock[0] += 305.0
        self.assertFalse(vault.has_session(sid))
        self.assertIsNone(vault.get_for_dispatch(sid, "Core_1:16"))


class LoginVisionAndRunnerTests(unittest.IsolatedAsyncioTestCase):
    def _pre_detection_template(self, *, enabled: bool = True) -> dict:
        return normalize_login_template({
            "id": "pre_detection",
            "name": "登录态前置检测",
            "launch_game": True,
            "settle_seconds": 0,
            "steps": [{
                "id": "assert_success", "name": "验证登录成功", "action": "assert_success",
                "locator": {"type": "ui", "text": "已登录"},
            }],
            "relogin_detection": {
                "enabled": enabled,
                "detect_timeout_seconds": 12,
                "poll_interval_seconds": 1.5,
                "logged_in_locators": [{"type": "ui", "text": "已登录"}],
                "logged_out_locators": [{"type": "ui", "text": "账号"}],
            },
        })

    def _pre_detection_runner(self, *, enabled: bool = True, on_waiting_manual=None):
        progress: list[tuple[str, dict]] = []
        runner = LoginAutomationRunner(
            "adb", 1, self._pre_detection_template(enabled=enabled), {},
            {"username": "user", "password": "pass"},
            run=AsyncMock(return_value="1280x720"),
            on_progress=lambda phase, detail: progress.append((phase, detail)),
            on_waiting_manual=on_waiting_manual,
        )
        runner._read_screen_size = AsyncMock()
        runner._launch_target_game = AsyncMock(return_value="com.example.game")
        runner._wait_for_locator = AsyncMock(return_value=({"point": [10, 20]}, None))
        return runner, progress

    async def test_run_flow_pre_detection_allows_steps_only_on_logged_out(self) -> None:
        runner, progress = self._pre_detection_runner()
        runner.detect_login_state = AsyncMock(return_value={"state": "logged_out"})
        result = await runner.run_flow(unattended=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["success_verified"])
        runner.detect_login_state.assert_awaited_once()
        runner._wait_for_locator.assert_awaited_once()
        self.assertEqual(runner.detect_login_state.await_args.args[0]["pre_tap_max_triggers"], 6)
        self.assertEqual(
            [phase for phase, _ in progress],
            ["launching_game", "detecting_login_state", "step:1/1"],
        )

    async def test_run_flow_pre_detection_rejects_already_logged_in_for_both_modes(self) -> None:
        for unattended in (True, False):
            with self.subTest(unattended=unattended):
                on_waiting = AsyncMock(return_value="resume")
                runner, _ = self._pre_detection_runner(on_waiting_manual=on_waiting)
                runner.detect_login_state = AsyncMock(return_value={"state": "logged_in"})
                result = await runner.run_flow(unattended=unattended)
                self.assertEqual(result["outcome"], "failed")
                self.assertEqual(result["error_code"], "already_logged_in")
                self.assertEqual(result["error"], "节点当前已有已登录的账号，请先退出旧账号后再执行登号")
                runner._wait_for_locator.assert_not_awaited()
                on_waiting.assert_not_awaited()

    async def test_run_flow_pre_detection_auto_failures_keep_specific_errors(self) -> None:
        for state, code, error in (
            ("timeout", "login_state_detect_timeout", "在 12 秒内未检测到登录界面特征"),
            ("ambiguous", "login_state_ambiguous", "同时匹配到已登录和掉登录特征，无法判定登录界面"),
        ):
            with self.subTest(state=state):
                runner, _ = self._pre_detection_runner()
                runner.detect_login_state = AsyncMock(return_value={"state": state})
                result = await runner.run_flow(unattended=True)
                self.assertEqual(result["outcome"], "manual_required")
                self.assertEqual(result["error_code"], code)
                self.assertEqual(result["error"], error)
                runner._wait_for_locator.assert_not_awaited()

    async def test_run_flow_pre_detection_manual_resume_mark_success_and_cancel(self) -> None:
        for state in ("timeout", "ambiguous"):
            with self.subTest(state=state, decision="resume"):
                on_waiting = AsyncMock(return_value="resume")
                runner, progress = self._pre_detection_runner(on_waiting_manual=on_waiting)
                runner.detect_login_state = AsyncMock(side_effect=[{"state": state}, {"state": "logged_out"}])
                result = await runner.run_flow()
                self.assertTrue(result["ok"])
                self.assertTrue(result["success_verified"])
                self.assertEqual(runner.detect_login_state.await_count, 2)
                manual_info = on_waiting.await_args.args[0]
                self.assertEqual(manual_info["step_index"], -1)
                self.assertEqual(manual_info["step_name"], "检测登录界面")
                self.assertEqual(manual_info["reason"], f"detect_{state}")
                self.assertEqual([phase for phase, _ in progress].count("detecting_login_state"), 2)

        for decision in ("mark_succeeded", "cancel"):
            with self.subTest(decision=decision):
                on_waiting = AsyncMock(return_value=decision)
                runner, _ = self._pre_detection_runner(on_waiting_manual=on_waiting)
                runner.detect_login_state = AsyncMock(return_value={"state": "timeout"})
                result = await runner.run_flow()
                runner._wait_for_locator.assert_not_awaited()
                if decision == "mark_succeeded":
                    self.assertTrue(result["ok"])
                    self.assertTrue(result["marked_manual_success"])
                else:
                    self.assertTrue(result["cancelled"])
                    self.assertFalse(result["ok"])

    async def test_run_flow_skips_pre_detection_when_launch_is_skipped_or_disabled(self) -> None:
        skipped, _ = self._pre_detection_runner()
        skipped.detect_login_state = AsyncMock(side_effect=AssertionError("detection should be skipped"))
        result = await skipped.run_flow(skip_launch_game=True)
        self.assertTrue(result["ok"])
        skipped.detect_login_state.assert_not_awaited()

        disabled, _ = self._pre_detection_runner(enabled=False)
        disabled.detect_login_state = AsyncMock(side_effect=AssertionError("detection should be skipped"))
        result = await disabled.run_flow()
        self.assertTrue(result["ok"])
        disabled.detect_login_state.assert_not_awaited()

    async def test_runner_prefers_direct_bgr_capture(self) -> None:
        image = np.full((24, 32, 3), 127, dtype=np.uint8)
        capture_png = AsyncMock(side_effect=AssertionError("PNG capture should not run"))
        runner = LoginAutomationRunner(
            "adb", 1, {"base_width": 32, "base_height": 24}, {}, {},
            capture_bgr=AsyncMock(return_value=image), capture_png=capture_png,
        )
        result = await runner._take_screen_bgr()
        self.assertIs(result, image)
        self.assertEqual((runner.screen_width, runner.screen_height), (32, 24))
        capture_png.assert_not_awaited()

    async def test_ui_snapshot_uses_bgr_and_tcp_shell_without_adb_process(self) -> None:
        from ldplayer2_core.utils import async_run_exec

        image = np.full((24, 32, 3), 127, dtype=np.uint8)
        transport = SimpleNamespace(
            ensure_network_serial=AsyncMock(return_value=True),
            run_shell_checked=AsyncMock(return_value=("", 0)),
        )
        with patch("ldplayer2_core.login_automation.decode_png_bgr",
                   side_effect=AssertionError("BGR dimensions should skip PNG decode")):
            result = await capture_ui_snapshot(
                "adb.exe", 1, run=async_run_exec, include_ui_tree=False,
                capture_bgr=AsyncMock(return_value=image), adb_transport=transport,
            )
        self.assertEqual((result["width"], result["height"]), (32, 24))
        self.assertEqual(base64.b64decode(result["screenshot_png_base64"])[:8], b"\x89PNG\r\n\x1a\n")
        self.assertGreaterEqual(transport.run_shell_checked.await_count, 1)

    async def test_ui_and_image_offsets_scale_with_sign_then_clamp(self) -> None:
        png = _make_png_bytes(80, 40, marker=(8, 6, 70, 34))
        runner = LoginAutomationRunner("adb", 1, {}, {"button": base64.b64encode(png).decode("ascii")}, {})
        runner.screen_width, runner.screen_height = 640, 540
        screen = np.zeros((540, 640, 3), dtype=np.uint8)
        patch_img = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
        screen[85:115, 80:120] = cv2.resize(patch_img, (40, 30), interpolation=cv2.INTER_AREA)
        ui_nodes = parse_uiautomator_xml('<hierarchy><node text="确定" bounds="[80,85][120,115]" /></hierarchy>')
        cache = {"screen": screen, "ui_nodes": ui_nodes}
        for locator in ({"type": "ui", "text": "确定"}, {"type": "image", "asset_id": "button"}):
            with self.subTest(locator=locator):
                hit = await runner._evaluate_locator({**locator, "offset_x": -40, "offset_y": 40}, cache=cache)
                self.assertEqual(hit["point"], (80, 130))
                hit = await runner._evaluate_locator({**locator, "offset_x": -400, "offset_y": 800}, cache=cache)
                self.assertEqual(hit["point"], (0, 539))

    async def test_ui_locator_adapts_screen_orientation_when_portrait_tree_exceeds_landscape_height(self) -> None:
        runner = LoginAutomationRunner("adb", 1, {"base_width": 1280, "base_height": 720}, {}, {})
        runner.screen_width, runner.screen_height = 1280, 720
        portrait_nodes = parse_uiautomator_xml('<hierarchy><node text="登录" bounds="[200,960][520,1040]" /></hierarchy>')
        hit = await runner._evaluate_locator({"type": "ui", "text": "登录"}, cache={"ui_nodes": portrait_nodes})
        self.assertIsNotNone(hit)
        self.assertEqual(hit["point"], (360, 1000))
        self.assertEqual((runner.screen_width, runner.screen_height), (720, 1280))

    async def test_runner_rejects_coordinate_detection_before_device_io(self) -> None:
        for action in ("wait_ui", "assert_success"):
            with self.subTest(action=action):
                run = AsyncMock()
                runner = LoginAutomationRunner("adb", 1, {"steps": [
                    {"action": action, "locator": {"type": "coords", "x": 20, "y": 30}},
                ]}, {}, {}, run=run)
                with self.assertRaisesRegex(LoginAutomationError, "必须配置控件"):
                    await runner.run_flow()
                run.assert_not_awaited()

    async def test_remote_challenge_absent_does_not_call_remote_callback(self) -> None:
        async def fake_run(cmd, **kwargs):
            _ = kwargs
            return "Physical size: 1280x720" if "wm size" in " ".join(cmd) else ""

        async def dump_ui():
            return "<hierarchy><node text='成功' bounds='[10,10][100,50]' clickable='true'/></hierarchy>"

        callback = AsyncMock(return_value="123456")
        runner = LoginAutomationRunner(
            "adb", 1,
            normalize_login_template({"id": "x", "name": "x", "steps": [{"id": "ok", "name": "成功", "action": "assert_success",
                "locator": {"type": "ui", "text": "成功"}}],
             "remote_challenges": [{"id": "sms", "name": "验证码", "enabled": True,
                "locator": {"type": "ui", "text": "验证码"},
                "input_locator": {"type": "ui", "class_name": "EditText"}, "prompt": "请输入验证码"}],
             "settle_seconds": 0}), {}, {}, run=fake_run, dump_ui=dump_ui, on_remote_challenge=callback,
        )
        result = await runner.run_flow(allow_remote_challenge=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["success_verified"])
        callback.assert_not_awaited()

    async def test_remote_challenge_input_then_assert_success(self) -> None:
        recorded: list[str] = []

        async def fake_run(cmd, **kwargs):
            _ = kwargs
            command = " ".join(cmd)
            recorded.append(command)
            return "Physical size: 1280x720" if "wm size" in command else ""

        frames = iter((
            "<hierarchy><node text='验证码' bounds='[10,10][120,50]' clickable='true'/></hierarchy>",
            "<hierarchy><node class='android.widget.EditText' bounds='[100,100][400,150]' clickable='true'/></hierarchy>",
            "<hierarchy><node text='成功' bounds='[10,10][120,50]' clickable='true'/></hierarchy>",
        ))

        async def dump_ui():
            return next(frames)

        async def challenge(info):
            self.assertEqual(info["rule_id"], "sms")
            return "123456"

        runner = LoginAutomationRunner(
            "adb", 1,
            normalize_login_template({"id": "x", "name": "x", "steps": [{"id": "ok", "name": "成功", "action": "assert_success",
                "locator": {"type": "ui", "text": "成功"}}],
             "remote_challenges": [{"id": "sms", "name": "验证码", "enabled": True,
                "locator": {"type": "ui", "text": "验证码"},
                "input_locator": {"type": "ui", "class_name": "EditText"}, "prompt": "请输入验证码",
                "after_delay_seconds": 0}], "settle_seconds": 0}), {}, {}, run=fake_run,
            dump_ui=dump_ui, on_remote_challenge=challenge,
        )
        result = await runner.run_flow(allow_remote_challenge=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["success_verified"])
        self.assertTrue(any("input text '123456'" in command for command in recorded))

    async def test_remote_challenge_refreshes_step_deadline_after_slow_input(self) -> None:
        async def fake_run(cmd, **kwargs):
            _ = kwargs
            return "Physical size: 1280x720" if "wm size" in " ".join(cmd) else ""

        frames = iter((
            "<hierarchy><node text='验证码' bounds='[10,10][120,50]' clickable='true'/></hierarchy>",
            "<hierarchy><node class='android.widget.EditText' bounds='[100,100][400,150]'/></hierarchy>",
            "<hierarchy><node text='等待' bounds='[10,10][120,50]'/></hierarchy>",
            "<hierarchy><node text='成功' bounds='[10,10][120,50]' clickable='true'/></hierarchy>",
        ))

        async def dump_ui():
            return next(frames)

        async def challenge(_info):
            await asyncio.sleep(0.35)
            return "123456"

        runner = LoginAutomationRunner(
            "adb", 1,
            normalize_login_template({"id": "x", "name": "x", "steps": [{
                "id": "ok", "name": "成功", "action": "assert_success",
                "locator": {"type": "ui", "text": "成功"},
            }], "remote_challenges": [{
                "id": "sms", "name": "验证码", "locator": {"type": "ui", "text": "验证码"},
                "input_locator": {"type": "ui", "class_name": "EditText"},
                "prompt": "请输入验证码", "after_delay_seconds": 0,
            }], "settle_seconds": 0}),
            {}, {"username": "user", "password": "password"}, run=fake_run,
            dump_ui=dump_ui, on_remote_challenge=challenge,
        )
        runner.step_timeout = 0.2
        result = await runner.run_flow(unattended=True, allow_remote_challenge=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["success_verified"])

    async def test_remote_challenge_timeout_and_max_attempts_are_terminal(self) -> None:
        async def fake_run(cmd, **kwargs):
            _ = kwargs
            return "Physical size: 1280x720" if "wm size" in " ".join(cmd) else ""

        async def timeout_callback(_info):
            raise LoginAutomationError("challenge_timeout", "超时")

        base = normalize_login_template({"id": "x", "name": "x", "steps": [{"id": "ok", "name": "成功", "action": "assert_success",
                "locator": {"type": "ui", "text": "成功"}}],
                "remote_challenges": [{"id": "sms", "name": "验证码", "enabled": True, "max_attempts": 1,
                    "locator": {"type": "ui", "text": "验证码"},
                    "input_locator": {"type": "ui", "class_name": "EditText"}, "prompt": "请输入验证码",
                    "after_delay_seconds": 0}], "settle_seconds": 0})
        captcha = "<hierarchy><node text='验证码' bounds='[10,10][120,50]' clickable='true'/></hierarchy>"
        runner = LoginAutomationRunner("adb", 1, base, {}, {}, run=fake_run,
                                       dump_ui=lambda: asyncio.sleep(0, result=captcha),
                                       on_remote_challenge=timeout_callback)
        timed_out = await runner.run_flow(allow_remote_challenge=True)
        self.assertEqual(timed_out["outcome"], "challenge_timeout")

        async def cancel_callback(_info):
            raise LoginAutomationError("cancelled", "已取消")

        runner = LoginAutomationRunner("adb", 1, base, {}, {}, run=fake_run,
                                       dump_ui=lambda: asyncio.sleep(0, result=captcha),
                                       on_remote_challenge=cancel_callback)
        cancelled = await runner.run_flow(allow_remote_challenge=True)
        self.assertTrue(cancelled["cancelled"])

        frames = iter((captcha,
                       "<hierarchy><node class='android.widget.EditText' bounds='[100,100][400,150]'/></hierarchy>",
                       captcha))

        async def challenge(_info):
            return "123456"

        runner = LoginAutomationRunner("adb", 1, base, {}, {}, run=fake_run,
                                       dump_ui=lambda: asyncio.sleep(0, result=next(frames)),
                                       on_remote_challenge=challenge)
        exhausted = await runner.run_flow(allow_remote_challenge=True)
        self.assertEqual(exhausted["outcome"], "challenge_max_attempts")

    async def test_core_locator_command_uses_query_queue_and_requires_an_online_node(self) -> None:
        import json
        from time import time

        from run_core_agent import CoreAgent
        from tests.test_core_agent_test_mode import test_config

        agent = CoreAgent(test_config())
        test_agent = CoreAgent(test_config(), test_mode=True)
        locator = {"type": "activity", "activity_contains": "LoginActivity"}
        payload = {"node_id": 2, "locator": locator}
        message = {
            "type": "command.request", "request_id": "locator-test", "idempotency_key": "locator-test",
            "deadline_unix_ms": int(time() * 1000) + 18000, "command": "login_locator_test", "payload": payload,
        }

        async def socket():
            yield json.dumps(message)

        control_queue, query_queue = asyncio.Queue(), asyncio.Queue()
        await agent._websocket_reader(socket(), control_queue, query_queue=query_queue)
        self.assertTrue(control_queue.empty())
        self.assertEqual(query_queue.get_nowait(), message)
        self.assertIs(agent._capabilities()["login_locator_test"], True)
        self.assertNotIn("login_locator_test", test_agent._capabilities())
        with self.assertRaisesRegex(ValueError, "测试 Core 不允许"):
            await test_agent._handle_command("login_locator_test", payload)

        with (
            patch.object(agent.runtime, "list2", return_value={}) as list2,
            patch("ldplayer2_core.login_automation.test_locator_on_device", return_value={"matched": True}) as read,
        ):
            for invalid in (
                {**payload, "node_id": True}, {**payload, "base_width": 320.0},
                {**payload, "locator": {"type": "none"}}, {**payload, "assets_b64": {"extra": "invalid"}},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    await agent._handle_command("login_locator_test", invalid)
            list2.assert_not_awaited()
            offline = await agent._handle_command("login_locator_test", payload)
            self.assertEqual(offline["error_code"], "node_not_running")
            read.assert_not_awaited()
            list2.return_value = {2: SimpleNamespace(android_started=True)}
            self.assertEqual(await agent._handle_command("login_locator_test", payload), {"matched": True})
            self.assertEqual(read.await_args.args, (agent.config.paths.adb, 2))
            self.assertEqual(read.await_args.kwargs["locator"], locator)

    async def test_locator_reads_live_state_without_executing_any_input(self) -> None:
        xml = """<hierarchy><node text="登录" resource-id="com.test.app:id/login"
                 content-desc="确认" class="android.widget.Button" bounds="[100,80][200,120]" /></hierarchy>"""
        commands = []

        async def run(command, **kwargs):
            commands.append(command)
            if command[1:] == ["start-server"]:
                return ""
            if command[-2:] == ["connect", "127.0.0.1:5559"]:
                return ""
            if command[-1] == "devices":
                return "List of devices attached\n127.0.0.1:5559\tdevice\n"
            self.assertEqual(command[-4:-1], ["-s", "127.0.0.1:5559", "shell"])
            shell = command[-1]
            if shell == "wm size":
                return "Physical size: 720x1280\nOverride size: 640x360"
            if shell.startswith("uiautomator dump /data/local/tmp/ldp_ui_"):
                return ""
            if shell.startswith("cat /data/local/tmp/ldp_ui_"):
                return xml
            if shell.startswith("rm -f /data/local/tmp/ldp_ui_"):
                return ""
            if shell == "dumpsys window windows":
                return "mCurrentFocus=Window{a123 u0 com.test.app/.LoginActivity}"
            self.fail(f"定位器发出了意外命令：{command}")

        asset = np.random.default_rng(42).integers(0, 256, (60, 80, 3), dtype=np.uint8)
        screen = np.zeros((360, 640, 3), dtype=np.uint8)
        screen[85:115, 180:220] = cv2.resize(asset, (40, 30), interpolation=cv2.INTER_AREA)
        asset_b64 = base64.b64encode(cv2.imencode(".png", asset)[1]).decode("ascii")
        png = cv2.imencode(".png", screen)[1].tobytes()
        image_locator = {"type": "image", "asset_id": "login", "threshold": 0.95, "offset_x": -40, "offset_y": 20}
        with patch("ldplayer2_core.login_automation.capture_screencap_png", return_value=png) as capture:
            image = await evaluate_device_locator("adb", 2, locator=image_locator, assets_b64={"login": asset_b64}, run=run)
            missing_image = await evaluate_device_locator(
                "adb", 2, locator={**image_locator, "region": [0, 0, 100, 100]},
                assets_b64={"login": asset_b64}, run=run,
            )
            self.assertEqual(capture.await_count, 2)
            capture.assert_awaited_with("adb", "127.0.0.1:5559")
        self.assertEqual((image["matched"], image["locator_type"], image["score"]), (True, "image", 1.0))
        self.assertEqual((image["point"], image["base_point"]), ([180, 110], [360, 220]))
        self.assertFalse(missing_image["matched"])
        self.assertIsNotNone(missing_image["score"])
        self.assertLess(missing_image["score"], 0.95)
        self.assertIsNone(missing_image["point"])

        ui = await evaluate_device_locator("adb", 2, locator={"type": "ui", "resource_id": "login", "offset_x": 20}, run=run)
        self.assertEqual((ui["matched"], ui["point"], ui["base_point"]), (True, [160, 100], [320, 200]))
        self.assertEqual(ui["matched_node"], {
            "text": "登录", "resource_id": "com.test.app:id/login", "content_desc": "确认",
            "class_name": "android.widget.Button", "bounds": [100, 80, 200, 120],
        })
        dump, read, cleanup = (command[-1] for command in commands[-3:])
        self.assertEqual((read, cleanup), (f"cat {dump.split()[-1]}", f"rm -f {dump.split()[-1]}"))

        for target, matched in (("LoginActivity", True), ("MainActivity", False)):
            activity = await evaluate_device_locator("adb", 2, locator={"type": "activity", "activity_contains": target}, run=run)
            self.assertIs(activity["matched"], matched)
            self.assertEqual(activity["activity"], "com.test.app/.LoginActivity")
            self.assertIsNone(activity["point"])
            self.assertIsNone(activity["base_point"])

        coords = await evaluate_device_locator("adb", 2, locator={"type": "coords", "x": 640, "y": 360}, run=run)
        self.assertEqual((coords["matched"], coords["point"], coords["base_point"]), (True, [320, 180], [640, 360]))
        self.assertEqual((coords["screen_width"], coords["screen_height"]), (640, 360))
        self.assertIsNone(coords["score"])
        self.assertIsNone(coords["matched_node"])
        self.assertGreaterEqual(coords["duration_ms"], 0)
        self.assertIn("当前画面未匹配到目标", missing_image["message"])
        self.assertIn("低于阈值", missing_image["message"])

    async def test_locator_never_treats_template_dimensions_as_an_observation(self) -> None:
        async def run(command, **kwargs):
            if command[-1] == "devices":
                return "127.0.0.1:5559\tdevice\n"
            return ""

        with self.assertRaisesRegex(LoginAutomationError, "无法确认客机屏幕尺寸"):
            await evaluate_device_locator("adb", 2, locator={"type": "coords", "x": 10, "y": 20}, run=run)

    def test_uiautomator_parser_and_opencv_template_matching(self) -> None:
        xml = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
        <hierarchy rotation="1">
          <node index="0" text="账号密码登录" resource-id="com.tanyu.cjhwy:id/btn_pwd" class="android.widget.Button" content-desc="" clickable="true" focusable="true" enabled="true" bounds="[400,300][600,380]" />
          <node index="1" text="" resource-id="com.tanyu.cjhwy:id/et_user" class="android.widget.EditText" content-desc="账号输入框" clickable="true" focusable="true" enabled="true" bounds="[300,200][700,260]" />
          <node index="2" text="" resource-id="com.tanyu.cjhwy:id/et_pass" class="android.widget.EditText" content-desc="密码输入框" clickable="true" focusable="true" enabled="true" bounds="[300,280][700,340]" />
        </hierarchy>"""
        nodes = parse_uiautomator_xml(xml)
        self.assertEqual(len(nodes), 3)
        hit = match_ui_nodes(nodes, {"type": "ui", "resource_id": "btn_pwd"})
        self.assertIsNotNone(hit)
        self.assertEqual(hit["center"], [500, 340])
        second_edit = match_ui_nodes(nodes, {"type": "ui", "class_name": "EditText", "index": 1})
        self.assertIsNotNone(second_edit)
        self.assertEqual(second_edit["resource_id"], "com.tanyu.cjhwy:id/et_pass")

        self.assertEqual(
            parse_top_activity("  mCurrentFocus=Window{abc u0 com.tanyu.cjhwy/com.tanyu.sdk.LoginActivity}"),
            "com.tanyu.cjhwy/com.tanyu.sdk.LoginActivity",
        )

        # OpenCV match with synthetic button marker
        screen_png = _make_png_bytes(640, 360, (15, 25, 35), marker=(200, 120, 280, 170))
        screen = cv2.imdecode(np.frombuffer(screen_png, dtype=np.uint8), cv2.IMREAD_COLOR)
        tpl = screen[120:170, 200:280].copy()
        matched = match_template_image(screen, tpl, threshold=0.9, base_width=640, base_height=360)
        self.assertIsNotNone(matched)
        cx, cy, score = matched
        self.assertAlmostEqual(cx, 240, delta=2)
        self.assertAlmostEqual(cy, 145, delta=2)
        self.assertGreaterEqual(score, 0.95)

        encoded = _encode_android_input_text("a b$c'd!")
        self.assertIn("a%sb$c", encoded)
        with self.assertRaises(LoginAutomationError) as ctx:
            _encode_android_input_text("中文密码")
        self.assertEqual(ctx.exception.code, "non_ascii_input_unsupported")

    async def test_runner_full_flow_with_optional_skip_and_manual_guard_resume(self) -> None:
        recorded_cmds: list[list[str]] = []

        async def fake_run(cmd, **kwargs):
            recorded_cmds.append(list(cmd))
            joined = " ".join(str(part) for part in cmd)
            if "wm size" in joined:
                return "Physical size: 1280x720"
            if "pm list packages" in joined:
                return "package:com.tanyu.cjhwy\n"
            if "resolve-activity" in joined:
                return "com.tanyu.cjhwy/.MainActivity\n"
            return ""

        dump_calls = [0]

        async def fake_dump() -> str:
            dump_calls[0] += 1
            if dump_calls[0] == 1:
                # Step 1 optional privacy dialog: absent (times out quickly and skips)
                return "<hierarchy><node text='无关' bounds='[0,0][100,100]' clickable='true'/></hierarchy>"
            if dump_calls[0] == 2:
                # Guard triggers captcha before typing!
                return "<hierarchy><node text='请完成图形验证码' bounds='[100,100][500,300]' clickable='true'/></hierarchy>"
            return """<hierarchy>
                <node text='' class='android.widget.EditText' bounds='[200,200][600,250]' clickable='true'/>
                <node text='' class='android.widget.EditText' bounds='[200,280][600,330]' clickable='true'/>
                <node text='登录' class='android.widget.Button' bounds='[300,400][500,460]' clickable='true'/>
                <node text='进入游戏' class='android.widget.Button' bounds='[500,500][780,580]' clickable='true'/>
            </hierarchy>"""

        manual_events: list[dict] = []

        async def fake_waiting_manual(info: dict) -> str:
            manual_events.append(info)
            return "resume"

        tpl = {
            "id": "test_tpl",
            "name": "测试官服模板",
            "game_packages": ["com.tanyu.cjhwy"],
            "base_width": 1280,
            "base_height": 720,
            "launch_game": True,
            "force_stop_before_launch": True,
            "step_timeout_seconds": 1.0,
            "manual_timeout_seconds": 60,
            "settle_seconds": 0,
            "steps": [
                {
                    "id": "opt_privacy",
                    "name": "可选隐私弹窗",
                    "action": "tap",
                    "enabled": True,
                    "optional": True,
                    "on_timeout": "skip",
                    "timeout_seconds": 0.1,
                    "after_delay_seconds": 0,
                    "locator": {"type": "ui", "text_contains": "同意协议"},
                },
                {
                    "id": "input_u",
                    "name": "输入账号",
                    "action": "input_text",
                    "enabled": True,
                    "on_timeout": "fail",
                    "input_source": "username",
                    "clear_first": True,
                    "after_delay_seconds": 0,
                    "locator": {"type": "ui", "class_name": "EditText", "index": 0},
                },
                {
                    "id": "input_p",
                    "name": "输入密码",
                    "action": "input_text",
                    "enabled": True,
                    "on_timeout": "fail",
                    "input_source": "password",
                    "clear_first": True,
                    "after_delay_seconds": 0,
                    "locator": {"type": "ui", "class_name": "EditText", "index": 1},
                },
                {
                    "id": "tap_login",
                    "name": "点登录",
                    "action": "tap",
                    "enabled": True,
                    "on_timeout": "fail",
                    "after_delay_seconds": 0,
                    "locator": {"type": "ui", "text": "登录"},
                },
                {
                    "id": "assert_done",
                    "name": "校验成功",
                    "action": "assert_success",
                    "enabled": True,
                    "on_timeout": "fail",
                    "after_delay_seconds": 0,
                    "locator": {"type": "ui", "text": "进入游戏"},
                },
            ],
            "manual_guards": [
                {
                    "id": "g_captcha",
                    "name": "验证码守卫",
                    "enabled": True,
                    "prompt": "请处理验证码",
                    "locator": {"type": "ui", "text_contains": "验证码"},
                }
            ],
        }

        runner = LoginAutomationRunner(
            "adb.exe",
            10,
            tpl,
            {},
            {"username": "user01", "password": "PassWord!99"},
            run=fake_run,
            dump_ui=fake_dump,
            on_waiting_manual=fake_waiting_manual,
        )
        res = await runner.run_flow()
        self.assertTrue(res["ok"])
        self.assertEqual(res["game_package"], "com.tanyu.cjhwy")
        self.assertEqual(len(manual_events), 1)
        self.assertEqual(manual_events[0]["matched_guard"], "验证码守卫")
        self.assertEqual(res["completed_steps"][0]["status"], "skipped")
        self.assertTrue(any("input text 'user01'" in " ".join(c) for c in recorded_cmds))
        self.assertTrue(any("input text 'PassWord!99'" in " ".join(c) for c in recorded_cmds))


class AccountLoginOpsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_zero_plaintext_persistence_waiting_manual_decision_and_clone_relay(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = OpsStore(root / "ops.sqlite3")
            admission = UnifiedAdmission()
            events: list[dict] = []

            conn = SimpleNamespace(
                core_id="Core_1",
                generation=1,
                capabilities={
                    "ops_v1": True,
                    "ops_features": ["vm_clone_batch", "executor_config_push", "account_login"],
                    "ops_manual_decision": True,
                },
                send_lock=asyncio.Lock(),
                websocket=SimpleNamespace(send_json=AsyncMock()),
            )
            sent_rpcs: list[tuple[str, dict]] = []

            async def fake_request(core_id, command, payload=None, **kwargs):
                sent_rpcs.append((command, payload or {}))
                if command == "ops_inspect":
                    return {
                        "ops_v1": True,
                        "ops_features": ["vm_clone_batch", "executor_config_push", "account_login"],
                        "pending_recovery": False,
                        "launch_gate": "idle",
                        "node_ids": [0, 10],
                        "running_instances": [],
                        "records_status": {"ok": True},
                    }
                if command == "ops_begin":
                    return {"accepted": True, "state": "running"}
                if command == "ops_manual_decision":
                    return {"accepted": True, "action": payload["action"]}
                if command == "ops_challenge_input":
                    return {"accepted": True}
                return {"ok": True}

            registry = SimpleNamespace(
                config=SimpleNamespace(
                    cores=[SimpleNamespace(id="Core_1", ops=SimpleNamespace(
                        maintenance_concurrency=4,
                        boot_flow=SimpleNamespace(executor_package="com.xxexecutor.app"),
                    ))],
                    nodes=[SimpleNamespace(core_id="Core_1", node_id=10)],
                ),
                connections={"Core_1": conn},
                is_current_connection=lambda c: c is conn,
                request=fake_request,
            )
            task_center = SimpleNamespace(
                nodes={"Core_1:10": object()},
                admission=admission,
                check_maintenance_admission=lambda: None,
                request_replan=lambda *a, **kw: None,
                _admission_connections=lambda: {"Core_1"},
            )
            service = OpsService(
                store,
                registry,
                task_center,
                lambda **kw: events.append(kw),
                register_cloned_nodes=AsyncMock(return_value=[21]),
            )
            service._ready["Core_1"] = conn

            # Create starter template
            tpl = service.login_templates.create_template(build_official_starter_template("cjhwy_official"))

            # Reject plaintext password inside OpsRequest
            with self.assertRaises(ValueError):
                OpsRequest(
                    kind="account_login",
                    targets=[{"core_id": "Core_1", "node_id": 10}],
                    params={"template_id": tpl["id"], "credential_session_id": "a" * 32, "password": "leak"},
                )

            # Create ephemeral RAM credential session and submit account_login
            sess = service.login_credentials.create_session([
                {"core_id": "Core_1", "node_id": 10, "username": "my_acc", "password": "UltraSecretPassword!"},
            ])
            incomplete_tpl = service.login_templates.create_template({
                "id": "no_assert", "name": "缺少自动断言", "steps": [{
                    "id": "tap", "name": "点击", "action": "tap", "locator": {"type": "ui", "text": "登录"},
                }],
            })
            auto_preview = await service.preview(OpsRequest(
                kind="account_login", targets=[{"core_id": "Core_1", "node_id": 10}],
                params={"template_id": incomplete_tpl["id"], "credential_session_id": sess["session_id"],
                        "verification_mode": "auto"},
            ))
            self.assertFalse(auto_preview["ok"])
            self.assertIn("template_auto_verification_invalid", [item["code"] for item in auto_preview["conflicts"]])
            created = await service.submit(OpsRequest(
                kind="account_login",
                targets=[{"core_id": "Core_1", "node_id": 10}],
                params={"template_id": tpl["id"], "credential_session_id": sess["session_id"], "concurrency": 1},
            ))
            job = service.get(created["jobs"][0]["id"])
            item = job["items"][0]

            # Verify SQLite persistence contains ZERO plaintext password
            raw_db_text = (root / "ops.sqlite3").read_bytes().decode("latin-1", errors="ignore")
            self.assertNotIn("UltraSecretPassword!", raw_db_text)
            self.assertEqual(job["params"]["username_hints"]["Core_1:10"], "my***cc")

            # Dispatch _begin -> transient credentials injected in WS RPC only
            attempts = store.dispatch([item["id"]])
            await service._begin(conn, [store.pending()[0]], attempts)
            begin_payload = next(p for cmd, p in sent_rpcs if cmd == "ops_begin")
            self.assertEqual(begin_payload["params"]["_transient_credentials"][item["id"]]["password"], "UltraSecretPassword!")

            challenge_id = "b" * 32
            await service.receive_event(conn, {
                "job_id": job["id"], "item_id": item["id"], "attempt": 1, "seq": 1,
                "state": "running", "phase": "waiting_challenge", "wait_reason": "remote_challenge_required",
                "result": {"challenge_id": challenge_id, "max_length": 6, "digits_only": True,
                           "attempts_used": 0, "max_attempts": 3},
            })
            challenge_result = await service.send_challenge_input(job["id"], item["id"], challenge_id, "123456")
            self.assertTrue(challenge_result["ok"])
            challenge_rpc = next(p for cmd, p in sent_rpcs if cmd == "ops_challenge_input")
            self.assertEqual(challenge_rpc["attempt"], 1)
            self.assertEqual(challenge_rpc["code"], "123456")
            saved_job = service.get(job["id"])
            self.assertNotIn("123456", repr(saved_job["params"]))
            self.assertNotIn("123456", (root / "ops.sqlite3").read_bytes().decode("latin-1", errors="ignore"))

            # Core emits waiting_manual -> live preview exemption becomes True & warning event recorded
            ok = await service.receive_event(conn, {
                "job_id": job["id"],
                "item_id": item["id"],
                "attempt": 1,
                "seq": 2,
                "state": "running",
                "phase": "waiting_manual",
                "wait_reason": "manual_intervention_required",
                "result": {"manual_prompt": "请处理滑块", "matched_guard": "验证码"},
                "error_code": None,
                "error_message": None,
            })
            self.assertTrue(ok)
            self.assertTrue(service.has_waiting_manual_login("Core_1", 10))
            self.assertTrue(any(e.get("action") == "account_login_waiting_manual" for e in events))

            # Send manual decision
            decision_res = await service.send_manual_decision(job["id"], item["id"], "resume")
            self.assertTrue(decision_res["ok"])
            self.assertTrue(any(cmd == "ops_manual_decision" and p["action"] == "resume" for cmd, p in sent_rpcs))

            # Core completes login -> live exemption clears AND RAM credential is immediately scrubbed
            await service.receive_event(conn, {
                "job_id": job["id"],
                "item_id": item["id"],
                "attempt": 1,
                "seq": 3,
                "state": "succeeded",
                "phase": "succeeded",
                "wait_reason": None,
                "result": {"ok": True, "template_id": tpl["id"]},
                "error_code": None,
                "error_message": None,
            })
            self.assertFalse(service.has_waiting_manual_login("Core_1", 10))
            self.assertIsNone(service.login_credentials.get_for_dispatch(sess["session_id"], "Core_1:10"))

            # Verify vm_clone_batch -> executor_config_push -> account_login automatic relay
            clone_sess = service.login_credentials.create_session([
                {"profile_index": 0, "username": "cloned_acc", "password": "ClonedSecret!88"},
            ])
            clone_created = await service.submit(OpsRequest(
                kind="vm_clone_batch",
                core_ids=["Core_1"],
                params={
                    "template_node_id": 0,
                    "nodes": [{"name": "新号 21", "script_ui": {"dygrw": "0"}}],
                    "auto_enroll_config_guard": True,
                    "auto_register_nodes": True,
                    "auto_push_script_config": True,
                    "auto_login_template_id": tpl["id"],
                    "auto_login_credential_session_id": clone_sess["session_id"],
                    "auto_login_concurrency": 1,
                },
            ))
            clone_job = service.get(clone_created["jobs"][0]["id"])
            clone_item = clone_job["items"][0]
            store.dispatch([clone_item["id"]])
            # Simulate clone completion creating node 21 (add node 21 to task_center.nodes as register_cloned_nodes would)
            task_center.nodes["Core_1:21"] = object()
            await service.receive_event(conn, {
                "job_id": clone_job["id"],
                "item_id": clone_item["id"],
                "attempt": 1,
                "seq": 1,
                "state": "succeeded",
                "phase": "succeeded",
                "wait_reason": None,
                "result": {"ok": True, "created": [{"profile_index": 0, "node_id": 21, "name": "新号 21"}]},
                "error_code": None,
                "error_message": None,
            })
            # Script config push job should be queued first; login waits for it to avoid overlap
            pending_after_clone = store.pending()
            self.assertEqual([p["kind"] for p in pending_after_clone], ["executor_config_push"])
            self.assertEqual(
                service.login_credentials.get_for_dispatch(clone_sess["session_id"], "Core_1:21"),
                {"username": "cloned_acc", "password": "ClonedSecret!88"},
            )
            cfg_item = pending_after_clone[0]
            store.dispatch([cfg_item["id"]])
            await service.receive_event(conn, {
                "job_id": cfg_item["job_id"],
                "item_id": cfg_item["id"],
                "attempt": 1,
                "seq": 1,
                "state": "succeeded",
                "phase": "succeeded",
                "wait_reason": None,
                "result": {"ok": True},
                "error_code": None,
                "error_message": None,
            })
            # Now account_login for Core_1:21 should be automatically enqueued!
            pending_after_cfg = store.pending()
            self.assertEqual(len(pending_after_cfg), 1)
            self.assertEqual(pending_after_cfg[0]["kind"], "account_login")
            self.assertEqual(pending_after_cfg[0]["target_key"], "Core_1:21")
            self.assertEqual(pending_after_cfg[0]["params"]["template_id"], tpl["id"])

    async def test_core_executor_strips_transient_credentials_from_accepted_json(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "LDPlayer"
            (install / "vms" / "operationRecords").mkdir(parents=True)
            paths = SimpleNamespace(ldconsole=str(install / "ldconsole.exe"), ldexe=str(install / "ld.exe"), adb="adb.exe")
            executor = OpsExecutor(
                "Core_1",
                root / "core_ops",
                SimpleNamespace(paths=paths),
                budget=GateBudget(drain=1, observe=0, stagger=0, boot=2, operation=5, quit=2, group=20, poll=0.05),
            )
            # Register stub handler for account_login that returns immediately without VM boot
            seen_creds: list[dict | None] = []

            async def stub_login(entry, params, gate):
                seen_creds.append(executor._transient_credentials.get(entry["item_id"]))
                return {"ok": True}

            executor.handlers["account_login"] = stub_login
            gate = executor.gate
            observed_budgets: list[float | None] = []

            async def fake_enter(job_id, members, *, group_budget=None):
                observed_budgets.append(group_budget)
                gate.deadline = asyncio.get_running_loop().time() + (group_budget or 120.0)

            gate.enter = fake_enter
            gate.recover = AsyncMock(return_value={"ok": True})

            res = executor.begin(
                {
                    "job_id": "j1",
                    "item_id": "i1",
                    "attempt": 1,
                    "kind": "account_login",
                    "mode": "node_online",
                    "target": 10,
                    "params": {
                        "template": {"id": "t1", "manual_timeout_seconds": 60},
                        "_transient_credentials": {"i1": {"username": "u1", "password": "CoreSecretPassword!"}},
                    },
                },
                gate,
            )
            self.assertTrue(res["accepted"])
            # Wait for task completion
            await asyncio.gather(*tuple(executor._active), return_exceptions=True)
            accepted_text = (root / "core_ops" / "accepted.json").read_text(encoding="utf-8")
            self.assertNotIn("CoreSecretPassword!", accepted_text)
            self.assertEqual(seen_creds, [{"username": "u1", "password": "CoreSecretPassword!"}])
            self.assertEqual(len(observed_budgets), 1)
            self.assertIsNotNone(observed_budgets[0])
            # Cleared from RAM after finish
            self.assertNotIn("i1", executor._transient_credentials)


class ActiveOpsStateTests(unittest.TestCase):
    @staticmethod
    def service_with_pending(items: list[dict]) -> OpsService:
        service = OpsService.__new__(OpsService)
        service.store = SimpleNamespace(pending=lambda: items)
        return service

    def test_has_active_account_login_matches_running_states_and_phases(self) -> None:
        for phase in ("launching_game", "running_step", "waiting_manual"):
            item = {
                "core_id": "Core_1", "kind": "account_login", "target_key": "Core_1:10",
                "state": "running", "phase": phase,
            }
            service = self.service_with_pending([item])
            with self.subTest(phase=phase):
                self.assertTrue(service.has_active_account_login("Core_1", 10))

        for state in ("queued", "succeeded", "failed"):
            item = {
                "core_id": "Core_1", "kind": "account_login", "target_key": "Core_1:10",
                "state": state, "phase": state,
            }
            service = self.service_with_pending([item])
            with self.subTest(state=state):
                self.assertFalse(service.has_active_account_login("Core_1", 10))

    def test_active_node_ops_map_prefers_running_and_only_flags_running_login_preview(self) -> None:
        queued = {
            "job_id": "job-queued", "id": "item-queued", "core_id": "Core_1", "kind": "account_login",
            "target_key": "Core_1:10", "state": "queued", "phase": None, "wait_reason": None,
        }
        running = {
            "job_id": "job-running", "id": "item-running", "core_id": "Core_1", "kind": "account_login",
            "target_key": "Core_1:10", "state": "running", "phase": "running_step", "wait_reason": None,
        }
        queued_after = {
            "job_id": "job-later", "id": "item-later", "core_id": "Core_1", "kind": "executor_config_push",
            "target_key": "Core_1:10", "state": "queued", "phase": None, "wait_reason": "waiting",
        }
        manual = {
            "job_id": "job-manual", "id": "item-manual", "core_id": "Core_1", "kind": "account_login",
            "target_key": "Core_1:11", "state": "running", "phase": "waiting_manual",
            "wait_reason": "manual_intervention_required",
        }
        config = {
            "job_id": "job-config", "id": "item-config", "core_id": "Core_1", "kind": "executor_config_push",
            "target_key": "Core_1:12", "state": "queued", "phase": None, "wait_reason": None,
        }
        queued_login = {
            "job_id": "job-queued-login", "id": "item-queued-login", "core_id": "Core_1", "kind": "account_login",
            "target_key": "Core_1:14", "state": "queued", "phase": None, "wait_reason": None,
        }
        running_config = {
            "job_id": "job-running-config", "id": "item-running-config", "core_id": "Core_1",
            "kind": "executor_config_push", "target_key": "Core_1:15", "state": "running",
            "phase": "writing", "wait_reason": None,
        }
        recovery_push = {
            "job_id": "job-recovery", "id": "item-recovery", "core_id": "Core_1",
            "kind": "executor_script_push", "target_key": "Core_1:16", "state": "recovery_required",
            "phase": "recovery", "wait_reason": "core_restarted",
        }
        queued_under_recovery = {
            "job_id": "job-queued-16", "id": "item-queued-16", "core_id": "Core_1",
            "kind": "executor_config_push", "target_key": "Core_1:16", "state": "queued",
            "phase": "queued", "wait_reason": None,
        }
        awaiting_login = {
            "job_id": "job-awaiting-login", "id": "item-awaiting-login", "core_id": "Core_1",
            "kind": "account_login", "target_key": "Core_1:17", "state": "running",
            "phase": "awaiting_slot", "wait_reason": "awaiting_slot",
        }
        whole_core = {**queued, "id": "item-core", "target_key": "Core_1"}
        terminal = {**queued, "id": "item-done", "target_key": "Core_1:13", "state": "succeeded"}
        service = self.service_with_pending([
            queued, running, queued_after, manual, config, queued_login, running_config,
            queued_under_recovery, recovery_push, awaiting_login, whole_core, terminal,
        ])

        self.assertEqual(service.active_node_ops_map(), {
            "Core_1:10": {
                "job_id": "job-running", "item_id": "item-running", "kind": "account_login", "state": "running",
                "phase": "running_step", "wait_reason": None, "live_preview_available": True,
            },
            "Core_1:11": {
                "job_id": "job-manual", "item_id": "item-manual", "kind": "account_login", "state": "running",
                "phase": "waiting_manual", "wait_reason": "manual_intervention_required",
                "live_preview_available": True,
            },
            "Core_1:12": {
                "job_id": "job-config", "item_id": "item-config", "kind": "executor_config_push", "state": "queued",
                "phase": "queued", "wait_reason": None, "live_preview_available": False,
            },
            "Core_1:14": {
                "job_id": "job-queued-login", "item_id": "item-queued-login", "kind": "account_login",
                "state": "queued", "phase": "queued", "wait_reason": None, "live_preview_available": False,
            },
            "Core_1:15": {
                "job_id": "job-running-config", "item_id": "item-running-config", "kind": "executor_config_push",
                "state": "running", "phase": "writing", "wait_reason": None, "live_preview_available": False,
            },
            "Core_1:16": {
                "job_id": "job-recovery", "item_id": "item-recovery", "kind": "executor_script_push",
                "state": "recovery_required", "phase": "recovery", "wait_reason": "core_restarted",
                "live_preview_available": False,
            },
            "Core_1:17": {
                "job_id": "job-awaiting-login", "item_id": "item-awaiting-login", "kind": "account_login",
                "state": "running", "phase": "awaiting_slot", "wait_reason": "awaiting_slot",
                "live_preview_available": False,
            },
        })


class ActiveLoginLivePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_login_allows_read_only_preview_paths(self) -> None:
        from backend import api

        jobs = SimpleNamespace(
            has_active_account_login=lambda _core_id, _node_id: True,
            has_waiting_manual_login=lambda _core_id, _node_id: False,
        )
        future = Future()
        future.set_result(b"jpeg")
        connection = api.CoreConnection("Core_1", AsyncMock())
        node = SimpleNamespace(status=False)
        session = {"core_id": "Core_1", "node_id": 10, "node_key": "Core_1:10"}
        with (
            patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
            patch.object(api, "_register_preview_capture", return_value=("capture-id", future)),
            patch.object(api, "_discard_preview_capture") as discard,
            patch.object(api.remote_commands, "capture_live_preview", new=AsyncMock(return_value={})),
            patch.object(api.task_center, "require_no_maintenance") as require_no_maintenance,
            patch.object(api.task_center, "nodes", {"Core_1:10": node}),
            patch.object(api.task_center, "is_maintenance_target", return_value=True),
            patch.object(api, "_node_is_config_tombstone", return_value=False),
        ):
            self.assertTrue(api._allows_active_login_live_preview("Core_1", 10))
            self.assertFalse(api._allows_manual_login_live_preview("Core_1", 10))
            self.assertEqual(await api._capture_transient_preview(kind="live", core_id="Core_1", node_id=10), b"jpeg")
            self.assertFalse(api._live_stop_condition_still_applies("node_stopped", session))
            await api._send_live_control(connection, "live.start", {"node_id": 10})

        with patch.object(api, "ops_runtime", SimpleNamespace(jobs=SimpleNamespace(
            has_active_account_login=lambda _core_id, _node_id: True,
            has_waiting_manual_login=lambda _core_id, _node_id: True,
        ))):
            self.assertTrue(api._allows_active_login_live_preview("Core_1", 10))
            self.assertTrue(api._allows_manual_login_live_preview("Core_1", 10))

        require_no_maintenance.assert_not_called()
        discard.assert_called_once_with("capture-id", "preview capture ended before upload completed")
        connection.websocket.send_json.assert_awaited_once_with({
            "type": "live.start", "payload": {"node_id": 10},
        })

    async def test_live_input_is_blocked_until_manual_takeover(self) -> None:
        from backend import api

        class ViewerSocket:
            def __init__(self) -> None:
                self.messages = iter(({"type": "websocket.receive"}, {"type": "websocket.disconnect"}))

            async def receive(self) -> dict:
                return next(self.messages)

        async def run_case(waiting_manual: bool) -> tuple[AsyncMock, AsyncMock]:
            websocket = ViewerSocket()
            core_ws = SimpleNamespace(send_json=AsyncMock())
            session = {
                "viewer_ws": websocket, "viewer_ws_gen": 1, "input_supported": True,
                "input_text_supported": True, "core_ws": core_ws, "core_ws_send_lock": asyncio.Lock(),
                "input_rate_timestamps": deque(), "node_key": "Core_1:10", "core_id": "Core_1",
                "node_id": 10, "core_ws_ready": True,
            }
            ack = Mock()
            with (
                patch.object(api, "live_session", session),
                patch.object(api, "active_auth_tokens", {"viewer-token"}),
                patch.object(api, "_live_session_is_active", return_value=True),
                patch.object(api, "_live_ws_json", return_value={"type": "input", "action": "tap"}),
                patch.object(api, "_live_input_identity", return_value={"id": "input-1", "action": "tap"}),
                patch.object(api, "_sanitize_live_input", return_value={"action": "tap", "x": 20, "y": 30}),
                patch.object(api, "_allows_active_login_live_preview", return_value=True),
                patch.object(api, "_allows_manual_login_live_preview", return_value=waiting_manual),
                patch.object(api.task_center, "is_maintenance_target", return_value=True),
                patch.object(api, "_live_core_ws_is_current", return_value=True),
                patch.object(api, "_queue_live_input_ack", ack),
            ):
                self.assertFalse(await api._receive_live_viewer(websocket, session, "viewer-token"))
            return core_ws.send_json, ack

        auto_send, auto_ack = await run_case(False)
        auto_send.assert_not_awaited()
        auto_ack.assert_called_once()
        self.assertEqual(auto_ack.call_args.args[2]["error"],
                         "自动登号执行中，当前仅支持只读直播围观（进入人工接管后自动解锁操控）")

        manual_send, manual_ack = await run_case(True)
        manual_send.assert_awaited_once_with({"type": "live.input", "viewer_gen": 1,
                                              "action": "tap", "x": 20, "y": 30})
        manual_ack.assert_not_called()


class LoginTemplateHttpApiTests(unittest.TestCase):
    def test_node_routes_attach_active_ops_and_leave_idle_nodes_empty(self) -> None:
        from backend import api
        from tests.helpers import auth_headers
        from tests.testdata.harness import seeded_backend_client

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            rows = api.task_center.list_nodes()
            self.assertGreaterEqual(len(rows), 2)
            active_key = rows[0]["node_key"]
            active_ops = {
                "job_id": "login-job", "item_id": "login-item", "kind": "account_login", "state": "running",
                "phase": "launching_game", "wait_reason": None, "live_preview_available": True,
            }
            jobs = SimpleNamespace(active_node_ops_map=Mock(return_value={active_key: active_ops}))
            with (
                patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
                patch.object(api, "_poll_daily", new=AsyncMock(return_value={})),
                patch.object(api.task_center, "list_nodes", return_value=rows),
                patch.object(api.task_center, "get_dashboard_status", return_value={"nodes": rows, "summary": {}}),
            ):
                api.read_snapshot_cache.invalidate()
                headers = auth_headers(client)
                node_response = client.get("/nodes", headers=headers)
                dashboard_response = client.get("/dashboard/status", headers=headers)

        self.assertEqual(node_response.status_code, 200, node_response.text)
        self.assertEqual(dashboard_response.status_code, 200, dashboard_response.text)
        for cards in (node_response.json()["nodes"], dashboard_response.json()["nodes"]):
            by_key = {card["node_key"]: card for card in cards}
            self.assertEqual(by_key[active_key]["active_ops"], active_ops)
            idle_key = next(card["node_key"] for card in cards if card["node_key"] != active_key)
            self.assertIsNone(by_key[idle_key]["active_ops"])

    def test_live_preview_start_allows_running_login_during_maintenance(self) -> None:
        from backend import api
        from tests.helpers import auth_headers
        from tests.testdata.harness import seeded_backend_client

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            core = api.config.cores[0]
            node = next(node for node in api.task_center.nodes.values() if node.core_id == core.id)
            connection = api.CoreConnection(core.id, AsyncMock(), capabilities={"live_stream": "ws"})
            jobs = SimpleNamespace(
                has_active_account_login=Mock(return_value=True),
                has_waiting_manual_login=Mock(return_value=False),
            )
            with (
                patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
                patch.object(api.core_registry, "connections", {core.id: connection}),
                patch.object(api, "_connected_non_test_core_ids", return_value={core.id}),
                patch.object(api.task_center, "is_maintenance_target", return_value=True),
                patch.object(api.task_center, "require_no_maintenance", side_effect=api.MaintenanceConflict("维护中")) as require,
                patch.object(node, "status", False),
            ):
                headers = auth_headers(client)
                started = client.post("/viewer/live", headers=headers, json={"core_id": core.id, "node_id": node.node_id})
                self.assertEqual(started.status_code, 200, started.text)
                stopped = client.delete(f"/viewer/live/{started.json()['session_id']}", headers=headers)

        self.assertEqual(stopped.status_code, 200, stopped.text)
        require.assert_not_called()

    def test_locator_route_auth_capability_assets_and_dispatch(self) -> None:
        from starlette.websockets import WebSocketDisconnect

        from backend import api
        from ldplayer2_core.remote_commands import CoreConnection, RemoteCoreError
        from tests.helpers import auth_headers
        from tests.testdata.harness import seeded_backend_client

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            jobs = api.proxy_bindings.ops
            template = jobs.login_templates.create_template({
                **build_official_starter_template("locator_test"), "base_width": 800, "base_height": 480,
            })
            png = _make_png_bytes(40, 40, marker=(4, 4, 24, 28))
            jobs.login_templates.save_asset(template["id"], png, asset_id="login")
            registry = api.core_registry
            core_id = registry.config.cores[0].id
            node_id = 2
            connection = CoreConnection(core_id, AsyncMock())
            url = f"/ops/cores/{core_id}/nodes/{node_id}/login-templates/test-locator"
            payload = {"locator": {"type": "image", "asset_id": "login"}, "template_id": template["id"], "base_height": 600}
            coords = {"locator": {"type": "coords", "x": 0, "y": 0}}
            reply = {
                "matched": True, "locator_type": "image", "score": 0.98, "point": [20, 30],
                "base_point": [40, 60], "screen_width": 400, "screen_height": 300, "activity": None,
                "matched_node": None, "duration_ms": 28, "message": "命中参考图",
            }
            with (
                patch.object(api, "ops_runtime", SimpleNamespace(jobs=jobs)),
                patch.object(registry, "connections", {}),
                patch.object(registry, "request", return_value=reply) as dispatch,
            ):
                denied = client.post(url, json=payload)
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(denied.headers["Cache-Control"], "no-store")
                headers = auth_headers(client)
                self.assertEqual(client.post(url, headers=headers, json=payload).status_code, 503)
                registry.connections[core_id] = connection
                for capabilities in ({"test_mode": True, "login_locator_test": True}, {}, {"login_locator_test": 1}):
                    connection.capabilities = capabilities
                    self.assertEqual(client.post(url, headers=headers, json=payload).status_code, 409)
                connection.capabilities = {"login_locator_test": True}
                for candidate, status in (
                    ({"locator": payload["locator"]}, 409),
                    ({**payload, "template_id": "missing"}, 404),
                    ({**payload, "locator": {"type": "image", "asset_id": "missing"}}, 404),
                    ({"locator": {"type": "none"}}, 422),
                    ({**coords, "base_width": 319}, 422),
                    ({**coords, "assets_b64": {}}, 422),
                ):
                    with self.subTest(candidate=candidate):
                        response = client.post(url, headers=headers, json=candidate)
                        self.assertEqual(response.status_code, status, response.text)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(client.post(url.replace("/2/", "/-1/"), headers=headers, json=coords).status_code, 422)
                with patch.object(jobs.login_templates, "read_asset_bytes", return_value=b"x" * (600 * 1024)):
                    self.assertEqual(client.post(url, headers=headers, json=payload).status_code, 409)
                dispatch.assert_not_awaited()

                response = client.post(url, headers=headers, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.json(), reply)
                dispatch.assert_awaited_once_with(core_id, "login_locator_test", {
                    "node_id": node_id, "locator": {**payload["locator"], "threshold": 0.82},
                    "base_width": 800, "base_height": 600, "assets_b64": {"login": base64.b64encode(png).decode("ascii")},
                }, timeout=18, expected_connection=connection)
                dispatch.return_value = {"error_code": "node_not_running", "error": "目标节点未运行"}
                self.assertEqual(client.post(url, headers=headers, json=coords).status_code, 409)
                self.assertEqual(dispatch.await_args.args[2], {
                    "node_id": node_id, "locator": coords["locator"], "base_width": 1280, "base_height": 720,
                    "assets_b64": {},
                })
                for error in (RemoteCoreError("remote command timed out"), WebSocketDisconnect()):
                    dispatch.side_effect = error
                    self.assertEqual(client.post(url, headers=headers, json=coords).status_code, 503)

    def test_login_template_and_credential_session_http_routes(self) -> None:
        from unittest.mock import patch
        from backend import api as backend_api
        from tests.testdata.harness import seeded_backend_client

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            with patch.object(backend_api, "ops_runtime", SimpleNamespace(jobs=backend_api.proxy_bindings.ops)):
                self.assertEqual(client.get("/ops/login-templates").status_code, 401)
                login = client.post(
                    "/auth/login",
                    json={
                        "username": backend_api.config.console.auth_username,
                        "password": backend_api.config.console.auth_password,
                    },
                )
                self.assertEqual(login.status_code, 200)
                headers = {"Authorization": f"Bearer {login.json()['token']}"}

                # Starter creation
                starter = client.post("/ops/login-templates/starter", headers=headers)
                self.assertEqual(starter.status_code, 201, starter.text)
                tpl = starter.json()
                tid = tpl["id"]
                self.assertEqual(tpl["game_packages"], ["com.tanyu.cjhwy"])

                # Crop and upload asset PNG (320x180 screenshot normalized to starter's 1280x720 base -> 4x)
                full_png = _make_png_bytes(320, 180, (10, 20, 30), marker=(100, 50, 180, 90))
                asset_resp = client.post(
                    f"/ops/login-templates/{tid}/assets",
                    headers=headers,
                    json={
                        "png_base64": base64.b64encode(full_png).decode("ascii"),
                        "label": "登录按钮裁剪",
                        "crop": [100, 50, 180, 90],
                        "default_region": [40, 20, 300, 160],
                    },
                )
                self.assertEqual(asset_resp.status_code, 201, asset_resp.text)
                asset = asset_resp.json()
                self.assertEqual(asset["width"], 320)
                self.assertEqual(asset["height"], 160)
                self.assertEqual(asset["default_region"], [40, 20, 300, 160])
                template_assets = client.get(f"/ops/login-templates/{tid}", headers=headers).json()["assets"]
                self.assertEqual(template_assets[0]["default_region"], [40, 20, 300, 160])

                asset_patch_path = f"/ops/login-templates/{tid}/assets/{asset['asset_id']}"
                region_patch = client.patch(asset_patch_path, headers=headers, json={"default_region": [50, 30, 280, 150]})
                self.assertEqual(region_patch.status_code, 200, region_patch.text)
                self.assertEqual(region_patch.json()["default_region"], [50, 30, 280, 150])

                # Reject solid/flat crop patch with no visual contrast
                flat_png = _make_png_bytes(320, 180, (10, 20, 30))
                flat_resp = client.post(
                    f"/ops/login-templates/{tid}/assets",
                    headers=headers,
                    json={
                        "png_base64": base64.b64encode(flat_png).decode("ascii"),
                        "label": "纯色块",
                        "crop": [10, 10, 90, 50],
                    },
                )
                self.assertEqual(flat_resp.status_code, 422, flat_resp.text)

                # Fetch PNG bytes back (authed)
                raw_resp = client.get(f"/ops/login-templates/{tid}/assets/{asset['asset_id']}", headers=headers)
                self.assertEqual(raw_resp.status_code, 200)
                self.assertEqual(raw_resp.headers["content-type"], "image/png")
                self.assertTrue(raw_resp.content.startswith(b"\x89PNG\r\n\x1a\n"))

                # Duplicate + Export + Import
                dup_resp = client.post(
                    f"/ops/login-templates/{tid}/duplicate",
                    headers=headers,
                    json={"name": "4399 模板", "id": "cjhwy_4399"},
                )
                self.assertEqual(dup_resp.status_code, 201, dup_resp.text)
                self.assertEqual(len(dup_resp.json()["assets"]), 1)
                self.assertEqual(dup_resp.json()["assets"][0]["default_region"], [50, 30, 280, 150])

                exp_resp = client.get("/ops/login-templates/cjhwy_4399/export", headers=headers)
                self.assertEqual(exp_resp.status_code, 200)
                self.assertEqual(exp_resp.json()["assets"][0]["default_region"], [50, 30, 280, 150])
                imp_resp = client.post(
                    "/ops/login-templates/import",
                    headers=headers,
                    json={"bundle": exp_resp.json(), "overwrite": False},
                )
                self.assertEqual(imp_resp.status_code, 201, imp_resp.text)
                self.assertEqual(len(imp_resp.json()["assets"]), 1)
                self.assertEqual(imp_resp.json()["assets"][0]["default_region"], [50, 30, 280, 150])

                label_patch = client.patch(asset_patch_path, headers=headers, json={"label": "  新素材名  "})
                self.assertEqual(label_patch.status_code, 200, label_patch.text)
                self.assertEqual(label_patch.json()["label"], "新素材名")
                self.assertEqual(label_patch.json()["default_region"], [50, 30, 280, 150])
                clear_patch = client.patch(asset_patch_path, headers=headers, json={"default_region": None})
                self.assertEqual(clear_patch.status_code, 200, clear_patch.text)
                self.assertIsNone(clear_patch.json()["default_region"])
                self.assertEqual(clear_patch.json()["label"], "新素材名")
                for invalid_region in ([1, 2, 1, 5], [1, True, 3, 4], [1.5, 2, 3, 4], [1, 2, 9000, 4]):
                    with self.subTest(invalid_region=invalid_region):
                        invalid_patch = client.patch(
                            asset_patch_path, headers=headers, json={"default_region": invalid_region},
                        )
                        self.assertEqual(invalid_patch.status_code, 422, invalid_patch.text)
                missing_patch = client.patch(
                    f"/ops/login-templates/{tid}/assets/missing_asset", headers=headers, json={"label": "找不到"},
                )
                self.assertEqual(missing_patch.status_code, 404, missing_patch.text)

                asset_path = f"/ops/login-templates/{tid}/assets/{asset['asset_id']}"
                locator = {"type": "image", "asset_id": asset["asset_id"]}
                for patch_fields in (
                    {"steps": [{"action": "tap", "locator": locator}]},
                    {"manual_guards": [{"locator": locator}]},
                    *({"relogin_detection": {key: [locator]}} for key in
                      ("pre_detect_taps", "logged_in_locators", "logged_out_locators")),
                ):
                    with self.subTest(reference=patch_fields):
                        saved = client.put(f"/ops/login-templates/{tid}", headers=headers, json={**tpl, **patch_fields})
                        self.assertEqual(saved.status_code, 200, saved.text)
                        blocked = client.delete(asset_path, headers=headers)
                        self.assertEqual(blocked.status_code, 409, blocked.text)
                        self.assertIn("请先解除引用并保存后再删除", blocked.json()["detail"])
                        self.assertEqual(client.get(asset_path, headers=headers).content, raw_resp.content)
                self.assertEqual(client.put(f"/ops/login-templates/{tid}", headers=headers, json=tpl).status_code, 200)
                self.assertEqual(client.delete(asset_path, headers=headers).status_code, 204)

                # Ephemeral RAM credential session create & revoke (never echoes plaintext password)
                sess_resp = client.post(
                    "/ops/login/sessions",
                    headers=headers,
                    json={
                        "entries": [
                            {"core_id": "Core_1", "node_id": 1, "username": "demo_user", "password": "SuperSecret!123"},
                        ],
                        "ttl_seconds": 600,
                    },
                )
                self.assertEqual(sess_resp.status_code, 201, sess_resp.text)
                self.assertNotIn("SuperSecret!123", sess_resp.text)
                sid = sess_resp.json()["session_id"]
                self.assertEqual(client.delete(f"/ops/login/sessions/{sid}", headers=headers).status_code, 204)

                # Cleanup delete
                self.assertEqual(client.delete("/ops/login-templates/cjhwy_4399", headers=headers).status_code, 204)

    def test_cross_resolution_crop_normalization_and_flat_patch_rejection(self) -> None:
        from unittest.mock import patch
        from backend import api as backend_api
        from tests.testdata.harness import seeded_backend_client

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            with patch.object(backend_api, "ops_runtime", SimpleNamespace(jobs=backend_api.proxy_bindings.ops)):
                login = client.post(
                    "/auth/login",
                    json={
                        "username": backend_api.config.console.auth_username,
                        "password": backend_api.config.console.auth_password,
                    },
                )
                headers = {"Authorization": f"Bearer {login.json()['token']}"}
                tpl = client.post("/ops/login-templates/starter", headers=headers).json()
                tid = tpl["id"]
                shot_960 = _make_png_bytes(960, 540, (10, 20, 30), marker=(100, 100, 160, 130))
                res = client.post(
                    f"/ops/login-templates/{tid}/assets",
                    headers=headers,
                    json={
                        "png_base64": base64.b64encode(shot_960).decode("ascii"),
                        "label": "跨分辨率裁片",
                        "crop": [100, 100, 160, 130],
                    },
                )
                self.assertEqual(res.status_code, 201, res.text)
                self.assertEqual(res.json()["width"], 80)
                self.assertEqual(res.json()["height"], 40)

                flat_png = _make_png_bytes(100, 60, (50, 50, 50), marker=None)
                flat_res = client.post(
                    f"/ops/login-templates/{tid}/assets",
                    headers=headers,
                    json={"png_base64": base64.b64encode(flat_png).decode("ascii"), "label": "纯色块"},
                )
                self.assertEqual(flat_res.status_code, 422)


class BlindAuditHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_secret_adb_spawn_failure_never_leaks_password_to_logger(self) -> None:
        from ldplayer2_core.logger import log as core_log

        captured: list[str] = []
        sink_id = core_log.add(lambda msg: captured.append(str(msg)), level="TRACE")
        try:
            runner = LoginAutomationRunner(
                r"Z:\nonexistent_dir_e2e\missing_adb_binary.exe",
                10,
                build_official_starter_template("leak_check"),
                {},
                {"username": "u_test", "password": "P0_NEVER_LEAK_SECRET_999!"},
            )
            with self.assertRaises(LoginAutomationError) as ctx:
                await runner._run_secret_shell("input text 'P0_NEVER_LEAK_SECRET_999!'")
            self.assertEqual(ctx.exception.code, "input_text_failed")
        finally:
            core_log.remove(sink_id)

        joined_logs = "\n".join(captured)
        self.assertNotIn("P0_NEVER_LEAK_SECRET_999!", joined_logs)
        self.assertIn("<redacted>", joined_logs)

    async def test_game_package_override_takes_precedence_over_template_packages(self) -> None:
        launched_cmds: list[str] = []

        async def fake_run(cmd, **kwargs):
            joined = " ".join(str(p) for p in cmd)
            launched_cmds.append(joined)
            if "pm list packages" in joined:
                return "package:com.tanyu.cjhwy\npackage:com.tanyu.4399.cjhwy\n"
            if "resolve-activity" in joined:
                return "com.tanyu.4399.cjhwy/.MainActivity\n"
            return ""

        runner = LoginAutomationRunner(
            "adb.exe",
            10,
            build_official_starter_template("override_test"),
            {},
            {"username": "u", "password": "p"},
            game_package_override="com.tanyu.4399.cjhwy",
            run=fake_run,
        )
        launched = await runner._launch_target_game()
        self.assertEqual(launched, "com.tanyu.4399.cjhwy")
        self.assertTrue(any("com.tanyu.4399.cjhwy/.MainActivity" in c for c in launched_cmds))

    def test_hollow_draft_and_oversized_asset_bundle_rejected_before_dispatch(self) -> None:
        import tempfile
        from ldplayer2_core.login_templates import MAX_DISPATCH_ASSETS_B64_BYTES

        with tempfile.TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp) / "tpls")
            hollow = store.create_template({
                "id": "hollow_tpl",
                "name": "空草稿",
                "steps": [
                    {"id": "w1", "name": "等", "action": "wait", "duration_seconds": 1},
                    {"id": "a1", "name": "空校验", "action": "assert_success", "locator": {"type": "none"}},
                ],
            })
            with self.assertRaises(LoginTemplateError) as ctx:
                store.build_execution_bundle(hollow["id"])
            self.assertEqual(ctx.exception.code, "template_not_executable")

            rng = np.random.default_rng(42)
            noisy = rng.integers(0, 255, size=(420, 420, 3), dtype=np.uint8)
            ok, encoded = cv2.imencode(".png", noisy)
            assert ok
            big_png = encoded.tobytes()
            assert len(base64.b64encode(big_png)) > MAX_DISPATCH_ASSETS_B64_BYTES

            big_tpl = store.create_template({
                "id": "big_assets_tpl",
                "name": "大图模板",
                "steps": [
                    {"id": "s1", "name": "点大图", "action": "tap", "locator": {"type": "image", "asset_id": "big1"}},
                ],
            })
            store.save_asset(big_tpl["id"], big_png, asset_id="big1", label="超大截图")
            with self.assertRaises(LoginTemplateError) as big_ctx:
                store.build_execution_bundle(big_tpl["id"])
            self.assertEqual(big_ctx.exception.code, "template_assets_payload_too_large")

    async def test_partial_clone_retry_preserves_profile_index_and_failed_config_blocks_login(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = OpsStore(root / "ops.sqlite3")
            admission = UnifiedAdmission()
            events: list[dict] = []
            conn = SimpleNamespace(
                core_id="Core_1",
                generation=1,
                capabilities={
                    "ops_v1": True,
                    "ops_features": ["vm_clone_batch", "executor_config_push", "account_login"],
                    "ops_manual_decision": True,
                },
                send_lock=asyncio.Lock(),
                websocket=SimpleNamespace(send_json=AsyncMock()),
            )
            async def fake_request(core_id, command, payload=None, **kwargs):
                if command == "ops_inspect":
                    return {
                        "ops_v1": True,
                        "ops_features": ["vm_clone_batch", "executor_config_push", "account_login"],
                        "pending_recovery": False,
                        "launch_gate": "idle",
                        "node_ids": [0, 10, 20, 21, 22],
                        "running_instances": [],
                        "records_status": {"ok": True},
                    }
                return {"accepted": True}

            registry = SimpleNamespace(
                config=SimpleNamespace(
                    cores=[SimpleNamespace(id="Core_1", ops=SimpleNamespace(
                        maintenance_concurrency=4,
                        boot_flow=SimpleNamespace(executor_package="com.xxexecutor.app"),
                    ))],
                    nodes=[],
                ),
                connections={"Core_1": conn},
                is_current_connection=lambda c: c is conn,
                request=fake_request,
            )
            task_center = SimpleNamespace(
                nodes={"Core_1:20": object(), "Core_1:21": object(), "Core_1:22": object()},
                admission=admission,
                check_maintenance_admission=lambda: None,
                request_replan=lambda *a, **kw: None,
                _admission_connections=lambda: {"Core_1"},
            )
            service = OpsService(
                store,
                registry,
                task_center,
                lambda **kw: events.append(kw),
                register_cloned_nodes=AsyncMock(side_effect=lambda cid, rows: [r["node_id"] for r in rows]),
            )
            service._ready["Core_1"] = conn
            tpl = service.login_templates.create_template(build_official_starter_template("cjhwy_official"))

            with self.assertRaises(ValueError):
                OpsRequest(
                    kind="vm_clone_batch",
                    core_ids=["Core_1"],
                    params={
                        "template_node_id": 0,
                        "nodes": [{"name": "A"}],
                        "auto_register_nodes": False,
                        "auto_login_template_id": tpl["id"],
                        "auto_login_credential_session_id": "a" * 32,
                    },
                )

            sess = service.login_credentials.create_session([
                {"profile_index": 0, "username": "acc_0", "password": "pwd_0"},
                {"profile_index": 1, "username": "acc_1", "password": "pwd_1"},
                {"profile_index": 2, "username": "acc_2", "password": "pwd_2"},
            ])
            created = await service.submit(OpsRequest(
                kind="vm_clone_batch",
                core_ids=["Core_1"],
                params={
                    "template_node_id": 0,
                    "nodes": [
                        {"name": "N0", "script_ui": {"dygrw": "0"}},
                        {"name": "N1", "script_ui": {"dygrw": "1"}},
                        {"name": "N2", "script_ui": {"dygrw": "2"}},
                    ],
                    "auto_register_nodes": True,
                    "auto_push_script_config": True,
                    "auto_login_template_id": tpl["id"],
                    "auto_login_credential_session_id": sess["session_id"],
                },
            ))
            job1 = service.get(created["jobs"][0]["id"])
            item1 = job1["items"][0]
            store.dispatch([item1["id"]])
            await service.receive_event(conn, {
                "job_id": job1["id"],
                "item_id": item1["id"],
                "attempt": 1,
                "seq": 1,
                "state": "failed",
                "phase": "failed",
                "wait_reason": None,
                "result": {"ok": False, "created": [{"profile_index": 0, "node_id": 20, "name": "N0"}]},
                "error_code": "clone_failed",
                "error_message": "partial",
            })
            cfg_item_20 = store.pending()[0]
            self.assertEqual(cfg_item_20["kind"], "executor_config_push")
            store.dispatch([cfg_item_20["id"]])
            await service.receive_event(conn, {
                "job_id": cfg_item_20["job_id"],
                "item_id": cfg_item_20["id"],
                "attempt": 1,
                "seq": 1,
                "state": "failed",
                "phase": "failed",
                "wait_reason": None,
                "result": {"ok": False},
                "error_code": "config_write_failed",
                "error_message": "disk full",
            })
            self.assertEqual(store.pending(), [])
            self.assertIsNone(service.login_credentials.get_for_dispatch(sess["session_id"], "Core_1:20"))

            retried = await service.retry(job1["id"])
            job2 = service.get(retried["jobs"][0]["id"])
            self.assertEqual([n["profile_index"] for n in job2["params"]["nodes"]], [1, 2])
            store.dispatch([job2["items"][0]["id"]])
            await service.receive_event(conn, {
                "job_id": job2["id"],
                "item_id": job2["items"][0]["id"],
                "attempt": 1,
                "seq": 1,
                "state": "succeeded",
                "phase": "succeeded",
                "wait_reason": None,
                "result": {
                    "ok": True,
                    "created": [
                        {"profile_index": 1, "node_id": 21, "name": "N1"},
                        {"profile_index": 2, "node_id": 22, "name": "N2"},
                    ],
                },
                "error_code": None,
                "error_message": None,
            })
            self.assertEqual(service.login_credentials.get_for_dispatch(sess["session_id"], "Core_1:21")["username"], "acc_1")
            self.assertEqual(service.login_credentials.get_for_dispatch(sess["session_id"], "Core_1:22")["username"], "acc_2")


if __name__ == "__main__":
    unittest.main()
