from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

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
    def test_crud_duplicate_export_import_and_assets(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = LoginTemplateStore(Path(tmp) / "login_templates")
            starter = build_official_starter_template("cjhwy_official")
            created = store.create_template(starter)
            self.assertEqual(created["id"], "cjhwy_official")
            self.assertEqual(created["game_packages"], ["com.tanyu.cjhwy"])

            png = _make_png_bytes(48, 24, (10, 20, 30), marker=(6, 4, 42, 20))
            asset = store.save_asset("cjhwy_official", png, asset_id="btn_login", label="登录按钮")
            self.assertEqual(asset["width"], 48)
            self.assertEqual(asset["height"], 24)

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
            self.assertIsNotNone(store.read_asset_bytes("cjhwy_4399", "btn_login"))

            exported = store.export_template_bundle("cjhwy_4399")
            self.assertEqual(exported["kind"], "ldp_login_template_bundle")
            self.assertEqual(len(exported["assets"]), 1)

            reimported = store.import_template_bundle(exported, overwrite=False)
            self.assertNotEqual(reimported["id"], "cjhwy_4399")
            self.assertEqual(len(reimported["assets"]), 1)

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

            # Core emits waiting_manual -> live preview exemption becomes True & warning event recorded
            ok = await service.receive_event(conn, {
                "job_id": job["id"],
                "item_id": item["id"],
                "attempt": 1,
                "seq": 1,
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
                "seq": 2,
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


class LoginTemplateHttpApiTests(unittest.TestCase):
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
                    },
                )
                self.assertEqual(asset_resp.status_code, 201, asset_resp.text)
                asset = asset_resp.json()
                self.assertEqual(asset["width"], 320)
                self.assertEqual(asset["height"], 160)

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

                exp_resp = client.get("/ops/login-templates/cjhwy_4399/export", headers=headers)
                self.assertEqual(exp_resp.status_code, 200)
                imp_resp = client.post(
                    "/ops/login-templates/import",
                    headers=headers,
                    json={"bundle": exp_resp.json(), "overwrite": False},
                )
                self.assertEqual(imp_resp.status_code, 201, imp_resp.text)
                self.assertEqual(len(imp_resp.json()["assets"]), 1)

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
