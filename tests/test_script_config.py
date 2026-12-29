from __future__ import annotations

from hashlib import md5, sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from fastapi import HTTPException

from ldplayer2_core.guest_maintenance import GuestMaintenance
from ldplayer2_core.script_config import (
    XSP_HEADER,
    ScriptConfigError,
    extract_ui_json_from_xsp_bytes,
    render_standalone_configurator_html,
    resolve_script_ui_schema,
    saved_dat_to_values,
    serialize_saved_dat,
    validate_config_filename,
)
from backend.ops_service import OpsRequest
from tests.testdata.harness import seeded_backend_client


def _make_xsp_bytes(ui_obj: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ui/ui.json", json.dumps(ui_obj, ensure_ascii=False).encode("utf-8"))
        zf.writestr("manifest.json", b'{"main":"main.lua","tengine":100,"version":"1.0.0"}')
    return XSP_HEADER + buf.getvalue()


class ScriptConfigSchemaTests(unittest.TestCase):
    def test_default_schema_resolves_all_111_controls_and_fallback_labels(self):
        schema = resolve_script_ui_schema()
        self.assertEqual(schema["config_file"], "save_超进化物语.dat")
        self.assertEqual(len(schema["controls"]), 111)
        self.assertEqual(len(schema["pages"]), 8)
        by_id = {c["id"]: c for c in schema["controls"]}
        self.assertEqual(by_id["yhyj"]["label"], "暴走一号援军")
        self.assertEqual(by_id["yhyj"]["default_value"], "1")
        self.assertTrue(by_id["yhyj"]["searchable"])
        self.assertEqual(len(by_id["yhyj"]["options"]), 119)
        self.assertEqual(len(by_id["yhyj"]["search_keys"]), 119)
        self.assertEqual(by_id["yhyj"]["options"][1], "诡枪")
        self.assertEqual(by_id["ehyj"]["default_value"], "18")
        self.assertEqual(by_id["ehyj"]["options"][18], "御空")
        self.assertEqual(by_id["buluoyuanjunyihaoui"]["label"], "部落BOSS一号援军")
        self.assertEqual(by_id["aozhanyuanjun1ui"]["default_value"], "1")
        self.assertEqual(by_id["aozhanyuanjun3ui"]["default_value"], "0")
        self.assertEqual(by_id["jixianyuanjun1ui"]["default_value"], "1")
        self.assertEqual(by_id["jixianyuanjun2ui"]["default_value"], "18")
        self.assertEqual(by_id["jixianyuanjun10ui"]["default_value"], "0")
        self.assertEqual(by_id["dsqdxsui"]["type"], "Edit")
        self.assertEqual(by_id["dsqdxsui"]["default_value"], "0")
        self.assertEqual(by_id["sjgqyltl"]["type"], "Edit")
        self.assertEqual(by_id["sjgqyltl"]["default_value"], "180")
        self.assertEqual(by_id["sfykqdrtg"]["type"], "ComboBox")
        self.assertEqual(by_id["sfykqdrtg"]["default_value"], "1")
        self.assertTrue(schema["version"])
        with patch("ldplayer2_core.script_config._sibling_script_ui_path", return_value=None):
            bundled = resolve_script_ui_schema()
        self.assertEqual(len(bundled["controls"]), 111)
        self.assertEqual(bundled["ui_sha256"], schema["ui_sha256"])

    def test_extract_ui_json_from_xsp_bytes_validates_header_and_contents(self):
        ui_obj = {
            "config": "save_test.dat",
            "views": [
                {
                    "type": "Page",
                    "text": "基础",
                    "views": [{"type": "ComboBox", "id": "opt1", "text": "开关", "list": "开,关", "select": "0"}],
                }
            ],
        }
        raw_xsp = _make_xsp_bytes(ui_obj)
        extracted = extract_ui_json_from_xsp_bytes(raw_xsp)
        self.assertEqual(extracted["config"], "save_test.dat")
        with self.assertRaises(ScriptConfigError):
            extract_ui_json_from_xsp_bytes(b"NOT_XSP" + raw_xsp[8:])

    def test_serialize_and_merge_saved_dat_preserves_untouched_keys(self):
        schema = resolve_script_ui_schema()
        full_bytes, merged_full, count_full = serialize_saved_dat(
            schema["controls"],
            {**schema["defaults"], "xmzr": "4", "sdnrui": "0", "dsqdxsui": "8"},
        )
        self.assertEqual(count_full, 111)
        parsed_raw = json.loads(full_bytes.decode("utf-8"))
        by_id = {entry["id"]: entry["value"] for entry in parsed_raw}
        self.assertIs(type(by_id["xmzr"]), int)
        self.assertEqual(by_id["xmzr"], 4)
        self.assertIs(type(by_id["dsqdxsui"]), str)
        self.assertEqual(by_id["dsqdxsui"], "8")

        restored, warnings = saved_dat_to_values(schema, full_bytes)
        self.assertEqual(warnings, [])
        self.assertEqual(restored["xmzr"], "4")
        self.assertEqual(restored["sdnrui"], "0")
        self.assertEqual(restored["dsqdxsui"], "8")

        original = [{"id": "xmzr", "value": "4", "legacy_meta": [1, False]},
                    {"id": "oldTab", "value": {"old_fields": [2, True]}},
                    {"id": "dsqdxsui", "value": 8}]
        base_values, _ = saved_dat_to_values(schema, json.dumps(original))
        partial_bytes, merged_partial, count_partial = serialize_saved_dat(
            schema["controls"],
            {"sdnrui": "1", "xmzr": "0"},
            base_values=base_values,
            merge_ids=["sdnrui"],
        )
        self.assertEqual(count_partial, 1)
        self.assertEqual(merged_partial["sdnrui"], "1")
        self.assertEqual(merged_partial["xmzr"], "4")
        self.assertEqual(merged_partial["dsqdxsui"], "8")
        self.assertEqual(json.loads(partial_bytes), [*original, {"id": "sdnrui", "value": 1}])
        restored2, _ = saved_dat_to_values(schema, partial_bytes)
        self.assertEqual(restored2["xmzr"], "4")
        self.assertEqual(restored2["sdnrui"], "1")

        # Updating an existing entry preserves extra legacy keys on that entry.
        updated_existing_bytes, _, _ = serialize_saved_dat(
            schema["controls"],
            {"xmzr": "2"},
            base_values=base_values,
            merge_ids=["xmzr"],
        )
        updated_entries = json.loads(updated_existing_bytes)
        self.assertEqual(updated_entries[0], {"id": "xmzr", "value": 2, "legacy_meta": [1, False]})

    def test_standalone_html_is_offline_self_contained_and_prompt_free(self):
        schema = resolve_script_ui_schema()
        html = render_standalone_configurator_html(schema)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("save_超进化物语.dat", html)
        self.assertIn("filterSearchableOptions", html)
        self.assertIn("createSearchableSelect", html)
        self.assertIn("诡枪", html)
        self.assertIn("御空", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("window.prompt(", html)
        self.assertNotIn("window.confirm(", html)

    def test_validate_config_filename_rejects_traversal(self):
        self.assertEqual(validate_config_filename("save_超进化物语.dat"), "save_超进化物语.dat")
        for bad in ("", "../evil.dat", "a/b.dat", "a\\b.dat", ".hidden"):
            with self.assertRaises(ScriptConfigError):
                validate_config_filename(bad)


class GuestScriptConfigAdbTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_push_never_writes_a_corrupt_save_and_initializes_a_missing_save(self):
        from ldplayer2_core.operation_records import GateBudget
        from ldplayer2_core.ops_executor import OpsExecutor

        controls = [{"id": "known", "type": "Edit", "default_value": "0", "options": []}]
        with TemporaryDirectory() as tmp:
            runtime = SimpleNamespace(launch=AsyncMock(), list2=AsyncMock(return_value={1: SimpleNamespace(android_started=True)}))
            executor = OpsExecutor("Core_1", Path(tmp), None, runtime=runtime)
            executor.disks.record_boot = lambda _node: None
            gate = SimpleNamespace(mark_launch=lambda _node: None, budget=GateBudget())
            executor._gates["fake"] = gate, SimpleNamespace(adb="adb")
            entry = {"target": 1, "cancel_requested": False}
            params = {"controls": controls, "values": {"known": "new"}, "config_file": "save_test.dat",
                      "mode": "merge", "merge_ids": ["known"]}
            with patch("ldplayer2_core.ops_executor.GuestMaintenance", autospec=True) as guest_cls:
                guest = guest_cls.return_value
                guest.shell.return_value = "1"
                for raw in ("", "{oops", "{}", "[]", '[{"id":"known","value":null}]'):
                    with self.subTest(raw=raw):
                        guest.read_script_config.return_value = {"exists": True, "raw_text": raw}
                        with self.assertRaisesRegex(ScriptConfigError, "无法局部合并"):
                            await executor._executor_config_push(entry, params, gate)
                guest.write_script_config.assert_not_awaited()
                guest.read_script_config.return_value = {"exists": False, "raw_text": ""}
                guest.write_script_config.return_value = {"ok": True}
                self.assertTrue((await executor._executor_config_push(entry, params, gate))["ok"])
                self.assertEqual(json.loads(guest.write_script_config.await_args.args[1]), [{"id": "known", "value": "new"}])

    async def test_read_and_write_script_config_derives_md5_and_verifies_sha256(self):
        script_path = "/data/user/0/com.xxexecutor.app/files/scripts/super_evo.xsp"
        expected_md5 = md5(script_path.encode("utf-8")).hexdigest()
        expected_target = f"/storage/emulated/0/Android/data/com.xxexecutor.app/files/{expected_md5}/save_超进化物语.dat"
        prefs_xml = f'<?xml version="1.0" encoding="utf-8"?><map><string name="selectedScript">{script_path}</string></map>'
        files: dict[str, bytes] = {
            script_path: b"xsp-dummy",
            "/data/user/0/com.xxexecutor.app/shared_prefs/executor.xml": prefs_xml.encode("utf-8"),
        }
        commands: list[list[str]] = []

        async def fake_run(argv, **kwargs):
            commands.append(list(argv))
            subcmd = argv[7] if len(argv) > 7 else ""
            if subcmd == "push":
                local, remote = argv[8], argv[9]
                files[remote] = Path(local).read_bytes()
                return ""
            if subcmd == "shell":
                cmd = argv[8]
                if "pm list packages" in cmd:
                    return "package:com.xxexecutor.app"
                if cmd == "id -u":
                    return "0"
                if "if [ -d /storage/emulated/0 ]" in cmd:
                    return "yes"
                if cmd.startswith("if [ -e "):
                    target = cmd.split("if [ -e ", 1)[1].split(" ]", 1)[0].strip("'\"")
                    return "present" if target in files else ""
                if cmd.startswith("cat "):
                    target = cmd[4:].strip("'\"")
                    return files[target].decode("utf-8")
                if cmd.startswith("stat -c %s "):
                    target = cmd.split()[-1].strip("'\"")
                    return str(len(files[target]))
                if cmd.startswith("mkdir -p "):
                    return ""
                if cmd.startswith("sha256sum "):
                    target = cmd[len("sha256sum "):].strip("'\"")
                    return f"{sha256(files[target]).hexdigest()}  {target}"
                if cmd.startswith("mv -f "):
                    parts = cmd[len("mv -f "):].split()
                    src, dst = parts[0].strip("'\""), parts[1].strip("'\"")
                    files[dst] = files.pop(src)
                    return ""
                if cmd.startswith("rm -f "):
                    target = cmd[len("rm -f "):].strip("'\"")
                    files.pop(target, None)
                    return ""
                if cmd.startswith("am startservice "):
                    return "Starting service"
            return ""

        guest = GuestMaintenance("adb.exe", 1, fake_run)
        initial = await guest.read_script_config("save_超进化物语.dat")
        self.assertTrue(initial["ok"])
        self.assertFalse(initial["exists"])
        self.assertEqual(initial["config_path"], expected_target)

        payload = b'[{"id":"xmzr","value":3}]'
        digest = sha256(payload).hexdigest()
        written = await guest.write_script_config(
            "save_超进化物语.dat",
            payload,
            expected_sha256=digest,
            restart_script=True,
        )
        self.assertTrue(written["ok"])
        self.assertTrue(written["restarted_script"])
        self.assertEqual(files[expected_target], payload)
        self.assertTrue(any("STOP_KEEP_ARMED" in " ".join(c) for c in commands))
        self.assertTrue(any("RUN_SELECTED" in " ".join(c) for c in commands))

        read_back = await guest.read_script_config("save_超进化物语.dat")
        self.assertTrue(read_back["exists"])
        self.assertEqual(read_back["raw_text"], payload.decode("utf-8"))

    async def test_adb_tcp_shell_encodes_utf8_chinese_paths_with_byte_length_header(self):
        import asyncio
        from ldplayer2_core.live_capture import AdbRawCaptureError, AdbRawScreencapCapturer

        received_services: list[bytes] = []

        async def handle_adb(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    try:
                        raw_len = await reader.readexactly(4)
                    except asyncio.IncompleteReadError:
                        break
                    byte_len = int(raw_len.decode("ascii"), 16)
                    payload = await reader.readexactly(byte_len)
                    received_services.append(payload)
                    text = payload.decode("utf-8")
                    if text == "host:devices":
                        body = b"127.0.0.1:5557\tdevice\n"
                        writer.write(b"OKAY" + f"{len(body):04x}".encode("ascii") + body)
                        await writer.drain()
                        break
                    if text.startswith("host:transport:"):
                        writer.write(b"OKAY")
                        await writer.drain()
                        continue
                    if text.startswith("exec:"):
                        marker_prefix = "__LDP_RC_"
                        marker_idx = text.index(marker_prefix)
                        marker_end = text.index("__", marker_idx + len(marker_prefix)) + 2
                        marker = text[marker_idx:marker_end]
                        writer.write(b"OKAY" + f'[{{"id":"xmzr","value":3}}]\n{marker}:0\n'.encode("utf-8"))
                        await writer.drain()
                        break
                    writer.write(b"FAIL0004oops")
                    await writer.drain()
                    break
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_adb, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            client = AdbRawScreencapCapturer(port=port)
            stdout, rc = await client.run_shell_checked(
                1,
                "cat '/storage/emulated/0/Android/data/com.xxexecutor.app/files/abc/save_超进化物语.dat'",
                prefer_network_serial=True,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(stdout, '[{"id":"xmzr","value":3}]')
            exec_frames = [frame.decode("utf-8") for frame in received_services if frame.startswith(b"exec:")]
            self.assertEqual(len(exec_frames), 1)
            self.assertIn("save_超进化物语.dat", exec_frames[0])

            # Reject requests whose UTF-8 byte length exceeds 65535 bytes cleanly.
            with self.assertRaisesRegex(AdbRawCaptureError, "65535"):
                await client.run_shell_checked(1, "echo " + ("超" * 22000), prefer_network_serial=True)
        finally:
            server.close()
            await server.wait_closed()


class ScriptConfigOpsAndApiTests(unittest.TestCase):
    def test_ops_request_validates_executor_config_push(self):
        req = OpsRequest(
            kind="executor_config_push",
            targets=[{"core_id": "Core_1", "node_id": 1}],
            params={"values": {"xmzr": "2"}, "mode": "replace", "concurrency": 2},
        )
        self.assertEqual(req.kind, "executor_config_push")
        with self.assertRaises(ValueError):
            OpsRequest(
                kind="executor_config_push",
                targets=[{"core_id": "Core_1", "node_id": 1}],
                params={"values": {"xmzr": "2"}, "mode": "merge"},
            )

    def test_backend_schema_and_standalone_html_endpoints(self):
        from backend import api as backend_api

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            self.assertEqual(client.get("/ops/script-config/schema").status_code, 401)
            login = client.post(
                "/auth/login",
                json={
                    "username": backend_api.config.console.auth_username,
                    "password": backend_api.config.console.auth_password,
                },
            )
            self.assertEqual(login.status_code, 200)
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            resp = client.get("/ops/script-config/schema", headers=headers)
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["config_file"], "save_超进化物语.dat")
            self.assertEqual(len(body["controls"]), 111)

            html_resp = client.get("/ops/script-config/standalone.html", headers=headers)
            self.assertEqual(html_resp.status_code, 200)
            self.assertIn("text/html", html_resp.headers["content-type"])
            self.assertIn("attachment; filename=", html_resp.headers["content-disposition"])
            self.assertIn("save_超进化物语.dat", html_resp.text)

    def test_read_node_script_config_reports_missing_and_unparseable_saves_separately(self):
        from backend import api
        from tests.helpers import auth_headers

        with seeded_backend_client(preset="smoke", multi_core=False, runtime_state="paused") as client:
            headers = auth_headers(client)
            registry = api.core_registry
            core_id = registry.config.cores[0].id
            conn = SimpleNamespace(capabilities={"script_config": True})
            path = f"/ops/cores/{core_id}/nodes/1/script-config"
            with (patch.object(api, "ops_runtime", SimpleNamespace(jobs=api.proxy_bindings.ops)),
                  patch.dict(registry.connections, {core_id: conn}),
                  patch.object(registry, "is_current_connection", return_value=True),
                  patch.object(registry, "request", new_callable=AsyncMock) as request):
                for exists, raw, parse_ok in ((False, "", True), (True, "", False), (True, "[]", False),
                                              (True, '[{"id":"xmzr","value":[]}]', False),
                                              (True, '[{"id":"xmzr","value":2}]', True)):
                    with self.subTest(raw=raw, exists=exists):
                        request.return_value = {"ok": True, "exists": exists, "raw_text": raw}
                        reply = client.get(path, headers=headers)
                        self.assertEqual(reply.status_code, 200, reply.text)
                        self.assertIs(reply.json()["parse_ok"], parse_ok)
                        self.assertIs(bool(reply.json()["warnings"]), not parse_ok)


class ExecutorConfigPushDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_ops_begin_forwards_controls_and_executor_package_for_config_push(self):
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from backend.ops_service import OpsService
        from backend.ops_store import OpsStore

        with tempfile.TemporaryDirectory() as tmp:
            store = OpsStore(Path(tmp) / "ops.sqlite3")
            sent: list[dict] = []

            async def fake_request(core_id, command, payload, **kwargs):
                sent.append({"core_id": core_id, "command": command, "payload": payload})
                return {"accepted": True}

            core_cfg = SimpleNamespace(
                id="Core_1",
                ops=SimpleNamespace(
                    maintenance_concurrency=4,
                    boot_flow=SimpleNamespace(executor_package="com.xxexecutor.app"),
                ),
            )
            second_cfg = SimpleNamespace(id="Core_2", ops=SimpleNamespace(boot_flow=SimpleNamespace(executor_package=" com.example.other ")))
            connections = {core_id: SimpleNamespace(core_id=core_id, generation=1, capabilities={"ops_v1": True})
                           for core_id in ("Core_1", "Core_2")}
            registry = SimpleNamespace(
                config=SimpleNamespace(cores=[core_cfg, second_cfg]),
                connections=connections,
                request=AsyncMock(side_effect=fake_request),
                is_current_connection=lambda c: connections[c.core_id] is c,
            )
            admission = SimpleNamespace(
                changed=SimpleNamespace(set=lambda: None),
                set_intercept=lambda *args, **kwargs: None,
                is_node_owned=lambda *args, **kwargs: False,
            )
            task_center = SimpleNamespace(
                admission=admission,
                _admission_connections=lambda: {"Core_1"},
                check_maintenance_admission=lambda: None,
            )
            service = OpsService(store, registry, task_center, lambda **kw: None)
            targets = {"Core_1": ["Core_1:7"], "Core_2": ["Core_2:7"]}
            base_params = {"values": {"xmzr": "2"}, "mode": "replace", "concurrency": 1}
            for mismatch in ({"ui_sha256": "0" * 64}, {"script_ui": {"ui_sha256": "0" * 64}}):
                with self.subTest(mismatch=mismatch), self.assertRaises(HTTPException) as rejected:
                    service.enqueue("executor_config_push", targets, {**base_params, **mismatch})
                self.assertEqual(rejected.exception.status_code, 409)
                self.assertIn("与所选物料不一致", rejected.exception.detail)
            self.assertFalse(store.list(kind="executor_config_push")["items"])
            digest = resolve_script_ui_schema(service.artifacts)["ui_sha256"]
            enqueued = service.enqueue(
                "executor_config_push",
                targets,
                {**base_params, "ui_sha256": digest, "script_ui": {"ui_sha256": digest}},
            )
            for queued in enqueued["jobs"]:
                job = store.get(queued["id"])
                item = job["items"][0]
                item_with_meta = {**item, "kind": job["kind"], "mode": job["mode"], "params": job["params"]}
                await service._begin(connections[job["core_id"]], [item_with_meta], {item["id"]: 1})
            self.assertEqual(len(sent), 2)
            self.assertEqual({row["core_id"]: row["payload"]["params"]["executor_package"] for row in sent},
                             {"Core_1": "com.xxexecutor.app", "Core_2": "com.example.other"})
            for row in sent:
                params = row["payload"]["params"]
                self.assertEqual(len(params["controls"]), 111)
                self.assertEqual(params["values"], {"xmzr": "2"})
                self.assertEqual(params["ui_sha256"], digest)


if __name__ == "__main__":
    unittest.main()
