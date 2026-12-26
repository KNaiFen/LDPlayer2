from __future__ import annotations

from hashlib import md5, sha256
import io
import json
from pathlib import Path
import unittest
import zipfile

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
    def test_default_schema_resolves_all_94_controls_and_fallback_labels(self):
        schema = resolve_script_ui_schema()
        self.assertEqual(schema["config_file"], "save_超进化物语.dat")
        self.assertEqual(len(schema["controls"]), 94)
        self.assertEqual(len(schema["pages"]), 8)
        by_id = {c["id"]: c for c in schema["controls"]}
        self.assertEqual(by_id["yhyj"]["label"], "暴走一号援军")
        self.assertEqual(by_id["buluoyuanjunyihaoui"]["label"], "部落BOSS一号援军")
        self.assertEqual(by_id["dsqdxsui"]["type"], "Edit")
        self.assertEqual(by_id["dsqdxsui"]["default_value"], "0")
        self.assertTrue(schema["version"])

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
        self.assertEqual(count_full, 94)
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

        # Partial merge: only touch sdnrui, keep xmzr=4 and dsqdxsui=8 intact.
        partial_bytes, merged_partial, count_partial = serialize_saved_dat(
            schema["controls"],
            {"sdnrui": "1", "xmzr": "0"},
            base_values=restored,
            merge_ids=["sdnrui"],
        )
        self.assertEqual(count_partial, 1)
        self.assertEqual(merged_partial["sdnrui"], "1")
        self.assertEqual(merged_partial["xmzr"], "4")
        self.assertEqual(merged_partial["dsqdxsui"], "8")
        restored2, _ = saved_dat_to_values(schema, partial_bytes)
        self.assertEqual(restored2["xmzr"], "4")
        self.assertEqual(restored2["sdnrui"], "1")

    def test_standalone_html_is_offline_self_contained_and_prompt_free(self):
        schema = resolve_script_ui_schema()
        html = render_standalone_configurator_html(schema)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("save_超进化物语.dat", html)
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
            self.assertEqual(len(body["controls"]), 94)

            html_resp = client.get("/ops/script-config/standalone.html", headers=headers)
            self.assertEqual(html_resp.status_code, 200)
            self.assertIn("text/html", html_resp.headers["content-type"])
            self.assertIn("attachment; filename=", html_resp.headers["content-disposition"])
            self.assertIn("save_超进化物语.dat", html_resp.text)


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
            conn = SimpleNamespace(core_id="Core_1", generation=1, capabilities={"ops_v1": True})
            registry = SimpleNamespace(
                config=SimpleNamespace(cores=[core_cfg]),
                connections={"Core_1": conn},
                request=AsyncMock(side_effect=fake_request),
                is_current_connection=lambda c: c is conn,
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
            enqueued = service.enqueue(
                "executor_config_push",
                {"Core_1": ["Core_1:7"]},
                {"values": {"xmzr": "2"}, "mode": "replace", "concurrency": 1},
            )
            job = store.get(enqueued["jobs"][0]["id"])
            item = job["items"][0]
            item_with_meta = {**item, "kind": job["kind"], "mode": job["mode"], "params": job["params"]}
            await service._begin(conn, [item_with_meta], {item["id"]: 1})
            self.assertEqual(len(sent), 1)
            params = sent[0]["payload"]["params"]
            self.assertEqual(params["executor_package"], "com.xxexecutor.app")
            self.assertEqual(len(params["controls"]), 94)
            self.assertEqual(params["values"], {"xmzr": "2"})


if __name__ == "__main__":
    unittest.main()
