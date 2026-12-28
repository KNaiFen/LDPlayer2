from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch
import xml.etree.ElementTree as ET

from ldplayer2_core.android_sdk import AndroidSDK, ArtifactError
from ldplayer2_core.cpu_affinity import parse_ldplayer_list2
from ldplayer2_core.guest_maintenance import APP_DIR, EXECUTOR, PREFS, SCRIPTS, SU_WINDOW, GuestMaintenance
from ldplayer2_core.utils import CommandExecutionError


class GuestMaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_tcp_guest_shell_and_connect_skip_adb_cli(self):
        from ldplayer2_core.live_capture import AdbRawCaptureError

        transport = SimpleNamespace(
            ensure_network_serial=AsyncMock(return_value=True),
            run_shell_checked=AsyncMock(return_value=("value", 0)),
        )
        run = AsyncMock()
        guest = GuestMaintenance("adb.exe", 3, run, adb_transport=transport)
        await guest.connect()
        self.assertEqual(await guest.shell("getprop", "ro.product.model"), "value")
        transport.ensure_network_serial.assert_awaited_once_with(3)
        self.assertTrue(transport.run_shell_checked.await_args.kwargs["prefer_network_serial"])
        run.assert_not_awaited()

        transport.run_shell_checked.side_effect = AdbRawCaptureError(
            "connection failed before submission", reason="transport_unavailable", submitted=False,
        )
        run.return_value = "fallback"
        self.assertEqual(await guest.shell("getprop", "ro.product.model"), "fallback")
        self.assertEqual(run.await_count, 1)

        run.reset_mock()
        transport.run_shell_checked.side_effect = AdbRawCaptureError(
            "submitted result unknown", reason="transport_unavailable", submitted=True,
        )
        with self.assertRaises(CommandExecutionError):
            await guest.shell("input", "tap", 2, 3)
        run.assert_not_awaited()

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.guest = GuestMaintenance("adb", 0, AsyncMock())
        self.local = self.root / "artifact"
        self.local.write_bytes(b"guest maintenance fixture")
        self.digest = sha256(self.local.read_bytes()).hexdigest()
        self.params = {"artifact_id": "artifact-1", "sha256": self.digest, "size_bytes": self.local.stat().st_size}

    async def test_connect_starts_adb_and_retries_transient_exit(self):
        adb, serial = self.guest.adb, self.guest.serial
        self.guest.run.side_effect = ["", CommandExecutionError("command exited with exit code 1"),
                                      "List of devices attached\n127.0.0.1:5557\tdevice", "", f"{serial}\tdevice"]

        await self.guest.connect()

        self.assertEqual(self.guest.run.await_args_list, [
            call(["adb", "start-server"], timeout=10, log_output=False, detach_stdio=True, inherit_job=True),
            call([*adb, "connect", serial], timeout=10, log_output=False),
            call([*adb, "devices"], timeout=5, log_output=False),
            call([*adb, "connect", serial], timeout=10, log_output=False),
            call([*adb, "devices"], timeout=5, log_output=False),
        ])

    async def test_connect_disconnects_offline_guest_before_retrying(self):
        adb, serial = self.guest.adb, self.guest.serial
        self.guest.run.side_effect = ["", "", f"{serial}\toffline", "", "", f"{serial}\tdevice"]

        await self.guest.connect()

        self.assertEqual([c.args[0] for c in self.guest.run.await_args_list], [
            ["adb", "start-server"], [*adb, "connect", serial], [*adb, "devices"],
            [*adb, "disconnect", serial], [*adb, "connect", serial], [*adb, "devices"],
        ])

    def apk_fixture(self, *, api=25, abi="x86", installed_cert="same", old_version=1):
        package = "com.test.app"
        params = {**self.params, "grant_basic_permissions": True, "check_or_enable_root": True,
                  "metadata": {"package_name": package, "min_sdk": 24, "supported_abis": ["x86"], "version_code": 1,
                               "version_name": "0.1.0", "signing_certificate_digest": "same", "verified_for_api": 25,
                               "requested_permissions": ["android.permission.SYSTEM_ALERT_WINDOW",
                                                         "android.permission.POST_NOTIFICATIONS"]}}

        async def shell(*args, **kwargs):
            outputs = {("getprop", "ro.build.version.sdk"): str(api), ("getprop", "ro.product.cpu.abilist"): abi,
                       ("pm", "list", "packages", "--user", 0, package): "package:" + package,
                       ("dumpsys", "package", package): f"\n    versionCode={old_version} minSdk=24\n    versionName=0.1.0",
                       ("pm", "path", "--user", 0, package): "package:/data/app/com.test.app-1/base.apk",
                       ("id", "-u"): "0", ("appops", "set", package, "SYSTEM_ALERT_WINDOW", "allow"): "",
                       ("appops", "get", package, "SYSTEM_ALERT_WINDOW"): "SYSTEM_ALERT_WINDOW: allow",
                       ("pm", "install", "-r"): "Success", ("rm", "-f"): ""}
            return outputs.get(args, outputs.get(args[:3], outputs.get(args[:2])))

        self.guest.shell = AsyncMock(side_effect=shell)
        self.guest.command = AsyncMock(return_value="")

        async def verify(path, api):
            return installed_cert if Path(path).name == "installed.apk" else "same"

        sdk = AndroidSDK(Path("aapt2"), Path("apksigner"))
        self.enterContext(patch.object(AndroidSDK, "discover", return_value=sdk))
        self.verify = self.enterContext(patch.object(AndroidSDK, "verify", new=AsyncMock(side_effect=verify)))
        return params

    async def test_api_abi_signature_and_downgrade_block_before_install(self):
        for kwargs, expected in (({"api": 23}, "apk_min_sdk_incompatible"),
                                 ({"abi": "arm64-v8a"}, "apk_abi_incompatible"),
                                 ({"installed_cert": "other"}, "apk_signature_mismatch"),
                                 ({"old_version": 2}, "apk_downgrade_forbidden")):
            with self.subTest(expected=expected):
                params = self.apk_fixture(**kwargs)
                with self.assertRaises(ArtifactError) as error:
                    await self.guest.install(self.local, params, True)
                self.assertEqual(error.exception.code, expected)
                self.assertFalse(any(call.args[:2] == ("pm", "install") for call in self.guest.shell.await_args_list))

    async def test_same_version_reinstall_permissions_and_root_report(self):
        params = self.apk_fixture()
        result = await self.guest.install(self.local, params, True)
        self.assertTrue(result["reinstalled"])
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual(result["permissions"]["SYSTEM_ALERT_WINDOW"]["status"], "granted")
        self.assertEqual(result["permissions"]["READ_EXTERNAL_STORAGE"]["status"], "skipped_not_requested")
        self.assertEqual(result["permissions"]["POST_NOTIFICATIONS"]["status"], "skipped_unsupported_api")
        self.assertFalse(any(call.args[:2] == ("pm", "grant") for call in self.guest.shell.await_args_list))
        self.assertEqual(result["root"], {"instance_root_mode": True, "adb_root_uid0": True,
                                           "app_su_grant_status": "requires_first_manual_confirm",
                                           "executor_preferred_backend": None, "auto_grant_attempted": False,
                                           "auto_grant_outcome": None, "auto_grant_detail": None})

    async def root_dialog(self, *, package=EXECUTOR, checked=False, ordinary=False, no_dialog=False,
                          cancel_after_remember=False, countdown=False, app_label="NF Executor",
                          force_stop_error=False):
        xml = (Path(__file__).parent / "fixtures/ld5_root_dialog.xml").read_text(encoding="utf-8")
        if ordinary:
            xml = xml.replace('package="com.android.settings"', 'package="com.other.app"')
        if package != EXECUTOR:
            xml = xml.replace("XX Executor", "其他应用")
        elif app_label != "XX Executor":
            xml = xml.replace("XX Executor", app_label)
        window, allowed, taps, dumps = None, False, [], 0
        activity = (f"{package}/com.xxexecutor.ui.MainActivity" if package == EXECUTOR else f"{package}/{package}.Home")

        async def shell(*args, **kwargs):
            nonlocal checked, window, allowed
            match args[:2]:
                case ("id", "-u"):
                    return "0"
                case ("dumpsys", "window"):
                    return f"    mCurrentFocus=Window{{deadbeef u0 {window}}}" if window else "mCurrentFocus=null"
                case ("cmd", "package"):
                    self.assertEqual(args[-2:], ("-p", package))
                    return "priority=0\n" + activity
                case ("am", "start"):
                    self.assertEqual(args[-2:], ("-n", activity))
                    window = activity if no_dialog else SU_WINDOW
                    return "Status: ok"
                case ("input", "tap"):
                    taps.append(args[2:])
                    if args[2:] == (621, 576):
                        checked = not checked
                    elif args[2:] == (799, 644):
                        self.assertTrue(checked)
                        self.assertTrue(not countdown or dumps >= 2)
                        window, allowed = activity, True
                    else:
                        self.fail(f"意外点击：{args}")
                case ("am", "force-stop"):
                    if force_stop_error:
                        raise CommandExecutionError("force-stop failed")
                    return ""
                case ("rm", "-f"):
                    return ""
                case _:
                    self.fail(f"意外 ADB 命令：{args}")

        async def tree(*args, **kwargs):
            nonlocal dumps
            dumps += 1
            self.assertIn("uiautomator dump", args[-1])
            if no_dialog:
                return f'<hierarchy><node package="{package}" text="Root：已连接" /></hierarchy>'
            snapshot = xml.replace('checked="false"', 'checked="true"') if checked else xml
            if countdown and dumps == 1:
                snapshot = snapshot.replace('text="允许"', 'text="允许 (1)"').replace(
                    'enabled="true" bounds="[641,608]', 'enabled="false" bounds="[641,608]')
            return snapshot

        async def backend():
            return "ROOT" if allowed or no_dialog else None

        self.guest.shell = AsyncMock(side_effect=shell)
        self.guest.command = AsyncMock(side_effect=tree)
        self.guest.executor_backend = AsyncMock(side_effect=backend)
        root = await self.guest.root_state(package, True)
        await self.guest.auto_grant_root(package, root, cancelled=lambda: cancel_after_remember and checked,
                                         deadline=asyncio.get_running_loop().time() + (5.5 if no_dialog else 25))
        self.assertIn(("am", "force-stop", "--user", 0, package),
                      [call.args for call in self.guest.shell.await_args_list])
        return root, taps

    async def test_ld5_dialog_clicks_remember_then_allow_and_verifies_executor(self):
        for label in ("NF Executor", "XX Executor"):
            with self.subTest(app_label=label):
                root, taps = await self.root_dialog(app_label=label)
                self.assertEqual(taps, [(621, 576), (799, 644)])
                self.assertTrue(root["auto_grant_attempted"])
                self.assertEqual(root["auto_grant_outcome"], "granted_and_remembered")
                self.assertEqual(root["app_su_grant_status"], "auto_granted_and_remembered")
                self.assertEqual(root["executor_preferred_backend"], "ROOT")

    async def test_ld5_dialog_rejects_unrelated_request_name_for_executor(self):
        root, taps = await self.root_dialog(app_label="其他应用")
        self.assertEqual(taps, [])
        self.assertEqual(root["auto_grant_outcome"], "dialog_mismatch")

    async def test_ld5_dialog_checked_option_is_not_clicked_again(self):
        root, taps = await self.root_dialog(checked=True, countdown=True)
        self.assertEqual(taps, [(799, 644)])
        self.assertEqual(root["auto_grant_outcome"], "granted_and_remembered")

    async def test_ordinary_window_and_cancellation_never_click_allow(self):
        root, taps = await self.root_dialog(ordinary=True)
        self.assertEqual(taps, [])
        self.assertEqual(root["auto_grant_outcome"], "dialog_mismatch")
        root, taps = await self.root_dialog(cancel_after_remember=True)
        self.assertEqual(taps, [(621, 576)])
        self.assertEqual(root["auto_grant_outcome"], "cancelled")

    async def test_connected_executor_is_reported_without_dialog_not_triggered(self):
        root, taps = await self.root_dialog(no_dialog=True)
        self.assertEqual(taps, [])
        self.assertEqual(root["auto_grant_outcome"], "granted_and_remembered")
        self.assertEqual(root["app_su_grant_status"], "auto_granted_and_remembered")

    async def test_generic_package_launches_and_closes_with_unverified_grant(self):
        root, taps = await self.root_dialog(package="com.test.app")
        self.assertEqual(taps, [(621, 576), (799, 644)])
        self.assertEqual(root["auto_grant_outcome"], "allow_clicked_unverified")
        self.assertEqual(root["app_su_grant_status"], "remembered_unverified")
        self.assertIsNone(root["executor_preferred_backend"])

    async def test_failed_force_stop_does_not_skip_remote_xml_cleanup(self):
        root, _ = await self.root_dialog(force_stop_error=True)
        commands = [call.args for call in self.guest.shell.await_args_list]
        self.assertTrue(any(args[:2] == ("rm", "-f") for args in commands))
        self.assertIn("应用停止未确认", root["auto_grant_detail"])
        self.assertNotIn("临时控件树清理未确认", root["auto_grant_detail"])

    async def test_root_changes_only_after_confirmation_and_idle_sample(self):
        records = self.root / "vms/operationRecords"
        config = records.parent / "config" / "leidian0.config"
        config.parent.mkdir(parents=True)
        config.write_text('{"basicSettings.rootMode":false,"other":2}', encoding="utf-8")
        gate = SimpleNamespace(records=SimpleNamespace(directory=records), state="holding_maintenance",
                               members=(0,), list2=AsyncMock(return_value=parse_ldplayer_list2("0,test,0,0,0,-1,-1")))
        self.assertFalse(await self.guest.instance_root(gate, 0, False))
        with patch.object(gate, "state", "idle"), self.assertRaises(ArtifactError):
            await self.guest.instance_root(gate, 0, True)
        self.assertTrue(await self.guest.instance_root(gate, 0, True))
        self.assertEqual(json.loads(config.read_bytes()), {"basicSettings.rootMode": True, "other": 2})

    def script_fixture(self, *, selected=True, debug=True, two=True, has_files=True, has_prefs=True):
        name = "fixture.lua"
        left = SCRIPTS / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" / name
        right = SCRIPTS / "12345678-0000-1234-4321-123456789012" / name
        literal = str(left).replace("/data/user/0/", "/data/data/") if selected else str(SCRIPTS / "other.lua")
        paths = ([str(left), str(right)] if two else [str(left)]) if has_files else []
        prefs = ET.fromstring(f'<map><string name="selectedScript">{literal}</string>'
                              '<string name="preferredBackend">ROOT</string><int name="unchanged" value="7"/></map>')
        label = "u:object_r:app_data_file:s0:c1,c2"
        self.guest.installed = AsyncMock(return_value=True)
        self.guest.ensure_dir = AsyncMock()
        self.guest.read_prefs = AsyncMock(return_value=prefs)
        self.guest.identity = AsyncMock(return_value=("10111:10111", "700", label, 16))
        self.guest.exists = AsyncMock(side_effect=lambda path: has_prefs and path == PREFS)
        writes = {}

        async def publish(local, target, *args):
            writes[target] = (Path(local).read_bytes(), args)

        self.guest.publish = AsyncMock(side_effect=publish)

        async def shell(*args, **kwargs):
            if args == ("getenforce",):
                return "Enforcing"
            if args == ("ls", "-Zd", APP_DIR):
                return f"{label} {APP_DIR}"
            if args == ("dumpsys", "package", EXECUTOR):
                return "\n    userId=10111\n    flags=[" + (" DEBUGGABLE " if debug else " HAS_CODE ") + "]"
            if args[:2] == ("id", "-u"):
                return "0"
            if args[:2] == ("run-as", EXECUTOR):
                return "10111"
            if args[0] == "find":
                return "\0".join(paths) + "\0"
            return ""

        self.guest.shell = AsyncMock(side_effect=shell)
        return {**self.params, "filename": name, "set_as_selected": False, "cleanup_duplicate_copies": False}, (
            left, right, literal, writes, prefs)

    async def test_push_script_retries_force_stop_timeout_before_publishing(self):
        params, (left, _, _, writes, _) = self.script_fixture()
        base_shell = self.guest.shell.side_effect
        attempts = 0

        async def shell(*args, **kwargs):
            nonlocal attempts
            if args[:2] == ("am", "force-stop"):
                attempts += 1
                if attempts == 1:
                    raise TimeoutError("ADB command timed out")
            return await base_shell(*args, **kwargs)

        self.guest.shell = AsyncMock(side_effect=shell)
        with patch("ldplayer2_core.guest_maintenance.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await self.guest.push_script(self.local, params)
        self.assertEqual(attempts, 2)
        self.assertEqual(result["target_path"], str(left).replace("/data/user/0/", "/data/data/"))
        self.assertIn(left, writes)
        sleep.assert_awaited_once_with(0.1)

    async def test_alias_preserves_selected_literal_and_duplicate_by_default(self):
        params, (left, right, literal, writes, prefs) = self.script_fixture()
        result = await self.guest.push_script(self.local, params)
        self.assertEqual(list(writes), [left])
        self.assertEqual(result["target_path"], literal)
        self.assertEqual(result["selected_script"], literal)
        self.assertEqual(result["duplicate_copies_preserved"], [str(right)])
        self.assertEqual(result["verification_channel"], "run_as")
        self.assertFalse(any(call.args[0] == "rm" for call in self.guest.shell.await_args_list))
        self.assertEqual(prefs.findtext("./string[@name='preferredBackend']"), "ROOT")

    async def test_release_verification_and_explicit_duplicate_cleanup(self):
        params, (left, right, _, writes, _) = self.script_fixture(debug=False)
        result = await self.guest.push_script(self.local, {**params, "cleanup_duplicate_copies": True})
        self.assertEqual(list(writes), [left])
        self.assertIs(writes[left][1][-1], False)
        self.assertEqual(result["verification_channel"], "adb_root")
        self.assertEqual(result["duplicate_copies_removed"], [str(right)])
        self.guest.shell.assert_any_await("rm", str(right))
        self.guest.shell.assert_any_await("rmdir", right.parent)
        self.assertFalse(any(call.args[0] == "run-as" for call in self.guest.shell.await_args_list))

    async def test_unselected_multiple_conflict_and_preferences_keep_other_keys(self):
        params, (_, _, _, writes, _) = self.script_fixture(selected=False)
        with self.assertRaises(ArtifactError) as error:
            await self.guest.push_script(self.local, {**params, "cleanup_duplicate_copies": True})
        self.assertEqual(error.exception.code, "executor_script_conflict")
        self.assertEqual(writes, {})
        for exists in (True, False):
            params, (left, _, _, writes, _) = self.script_fixture(selected=False, two=False, has_files=exists)
            result = await self.guest.push_script(self.local, {**params, "set_as_selected": True})
            self.assertEqual(result["target_path"], str(left if exists else SCRIPTS / params["filename"]))
            xml = ET.fromstring(writes[PREFS][0])
            self.assertEqual(xml.findtext("./string[@name='selectedScript']"), result["target_path"])
            self.assertEqual(xml.findtext("./string[@name='preferredBackend']"), "ROOT")
            self.assertEqual(xml.find("./int[@name='unchanged']").attrib["value"], "7")
            self.assertEqual(writes[PREFS][1][1], "660")

    async def test_unverified_release_stage_never_moves_over_original(self):
        self.guest.exists = AsyncMock(return_value=True)
        self.guest.command = AsyncMock(return_value="")
        self.guest.shell = AsyncMock(return_value="")
        info = ("10111:10111", "600", "u:object_r:app_data_file:s0", self.params["size_bytes"])
        self.guest.identity = AsyncMock(return_value=(*info[:2], "u:object_r:other:s0", info[-1]))
        with self.assertRaises(ArtifactError) as error:
            await self.guest.publish(self.local, SCRIPTS / "a.lua", info[0], "600", info[2],
                                     info[-1], self.digest, False)
        self.assertEqual(error.exception.code, "executor_file_unverified")
        self.assertFalse(any(call.args[0] == "mv" for call in self.guest.shell.await_args_list))
        self.assertEqual(self.guest.shell.await_args.args[:2], ("rm", "-f"))
        self.guest.identity.return_value = info
        self.guest.shell.side_effect = lambda *args: self.digest + "  script" if args[0] == "sha256sum" else ""
        await self.guest.publish(self.local, SCRIPTS / "a.lua", info[0], "600", info[2], info[-1], self.digest, False)
        self.assertEqual(sum(call.args[0] == "sha256sum" for call in self.guest.shell.await_args_list), 2)

    async def test_selinux_active_unknown_or_contradictory_without_label_rejects(self):
        for mode, enforce_present in (("Enforcing", True), ("Permissive", True), ("Unknown", False), ("Disabled", True)):
            with self.subTest(mode=mode, enforce_present=enforce_present):
                params, (_, _, _, writes, _) = self.script_fixture()
                old_shell = self.guest.shell.side_effect

                async def shell(*args, **kwargs):
                    if args == ("getenforce",):
                        return mode
                    if args == ("ls", "-Zd", APP_DIR):
                        return f"? {APP_DIR}"
                    return await old_shell(*args)

                self.guest.shell.side_effect = shell
                self.guest.exists.side_effect = lambda path: path == "/sys/fs/selinux/enforce" and enforce_present
                with self.assertRaises(ArtifactError) as error:
                    await self.guest.push_script(self.local, params)
                self.assertEqual(error.exception.code, "executor_file_unverified")
                self.assertEqual(writes, {})
                self.guest.ensure_dir.assert_not_awaited()

    async def test_explicit_selinux_disabled_preserves_owner_modes_and_digest_checks(self):
        self.guest.exists = AsyncMock(return_value=False)
        self.guest.command = AsyncMock(return_value="")
        numbers = f"10111:10111 600 {self.params['size_bytes']}"
        digest = self.digest
        label_present = False

        async def shell(*args, **kwargs):
            if args == ("getenforce",):
                return "Disabled"
            if args[:2] == ("ls", "-Zd"):
                prefix = "u:object_r:app_data_file:s0" if label_present else "?"
                return f"{prefix} {args[2]}"
            if args[0] == "stat":
                return numbers
            if args[:3] == ("run-as", EXECUTOR, "sha256sum"):
                return digest + " fixture.lua"
            return ""

        self.guest.shell = AsyncMock(side_effect=shell)
        self.guest.selinux_mode = await self.guest.detect_selinux()
        self.assertEqual(self.guest.selinux_mode, "disabled")
        self.assertEqual(await self.guest.identity(APP_DIR), ("10111:10111", "600", None, self.params["size_bytes"]))
        args = (self.local, SCRIPTS / "a.lua", "10111:10111", "600", None, self.params["size_bytes"], self.digest, True)
        await self.guest.publish(*args)
        calls = [call.args for call in self.guest.shell.await_args_list]
        self.assertTrue(any(call[:2] == ("chmod", "600") for call in calls))
        self.assertFalse(any(call[0] == "chcon" for call in calls))
        self.assertEqual(sum(call[:3] == ("run-as", EXECUTOR, "sha256sum") for call in calls), 2)
        for bad_numbers, bad_digest in ((f"10001:10111 600 {self.params['size_bytes']}", self.digest),
                                        (f"10111:10111 644 {self.params['size_bytes']}", self.digest),
                                        (numbers, "0" * 64)):
            with self.subTest(numbers=bad_numbers, digest=bad_digest):
                numbers, digest = bad_numbers, bad_digest
                self.guest.shell.reset_mock()
                with self.assertRaises(ArtifactError):
                    await self.guest.publish(*args)
                self.assertFalse(any(call.args[0] == "mv" for call in self.guest.shell.await_args_list))
        label_present = True
        self.assertEqual(await self.guest.detect_selinux(), "unknown")
