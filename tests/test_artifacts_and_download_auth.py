from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient

from backend import api
from backend.artifacts import ArtifactLibrary, LIMITS
from backend.ops_service import OpsRequest, OpsService
from backend.ops_store import OpsStore
from ldplayer2_core.android_sdk import AndroidSDK, ArtifactError
from ldplayer2_core.guest_maintenance import ArtifactCache
from ldplayer2_core.utils import CommandExecutionError, CommandTimeoutError
from tests.helpers import auth_headers


def apk_fixture():
    data = io.BytesIO()
    with ZipFile(data, "w") as apk:
        apk.writestr("AndroidManifest.xml", "SDK test fixture")
        apk.writestr("lib/x86/libtest.so", "test")
    return data.getvalue()


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = OpsStore(self.root / "ops.sqlite3")
        self.library = ArtifactLibrary(self.store)
        self.client = self.enterContext(TestClient(api.create_app()))
        self.admin = auth_headers(self.client)
        self.enterContext(patch.object(api.ops_runtime, "jobs", SimpleNamespace(store=self.store, artifacts=self.library)))

    def upload(self, filename, kind, data, media_type="application/octet-stream"):
        return self.client.post("/ops/artifacts", params={"filename": filename, "kind": kind},
                                headers=self.admin | {"Content-Type": media_type}, content=data)

    def test_streaming_dedup_grants_rotation_cross_core_and_revoke(self):
        data = b"return 1"
        artifact = self.upload("script.lua", "lua", iter([b"return", b" 1"])).json()
        copy = self.upload("copy.lua", "lua", data).json()
        self.assertNotEqual(artifact["id"], copy["id"])
        digest = sha256(data).hexdigest()
        self.assertEqual(artifact["sha256"], digest)
        self.assertEqual(list(self.library.blobs.iterdir()), [self.library.blobs / digest])
        listed = self.client.get("/ops/artifacts", headers=self.admin).json()
        self.assertEqual([row["id"] for row in listed["items"]], [copy["id"], artifact["id"]])

        core = api.config.cores[0]
        other = replace(core, id="other-core", token="z" * 43)
        registry_cfg = api.core_registry.config
        self.enterContext(patch.object(api.core_registry, "config", replace(registry_cfg, cores=(core, other))))
        core_headers = {"X-Core-Token": core.token}
        path = f"/cores/{core.id}/ops/artifacts/{artifact['id']}"
        self.assertEqual(self.client.get(path, headers=self.admin).status_code, 401)
        self.assertEqual(self.client.get(path, headers=core_headers).status_code, 403)
        params = {field: artifact[field if field != "artifact_id" else "id"]
                  for field in ("artifact_id", "sha256", "size_bytes")}
        job = self.store.create("artifact_prefetch", "slotless", {core.id: [core.id]}, params)["jobs"][0]
        item = self.store.get(job["id"])["items"][0]
        delete = f"/ops/artifacts/{artifact['id']}"
        self.assertEqual(self.client.delete(delete, headers=self.admin).status_code, 409)
        self.store.dispatch([item["id"]])
        self.assertEqual(self.client.get(path, headers={"X-Core-Token": other.token}).status_code, 401)
        self.assertEqual(self.client.get(path.replace(core.id, other.id),
                                         headers={"X-Core-Token": other.token}).status_code, 403)
        response = self.client.get(path, headers=core_headers)
        self.assertEqual(response.content, data)
        self.assertEqual(response.headers["X-Artifact-Sha256"], digest)
        self.assertEqual(response.headers["Content-Length"], str(len(data)))
        with self.store._write() as db:
            db.execute("UPDATE artifact_prefetch_grants SET created_at='2000-01-01'")
        self.assertEqual(self.client.get(path, headers=core_headers).status_code, 403)
        rotated = replace(core, token="r" * 43)
        with patch.object(api.core_registry, "config", replace(registry_cfg, cores=(rotated,))):
            self.assertEqual(self.client.get(path, headers=core_headers).status_code, 401)
        self.store.merge(core.id, {"job_id": job["id"], "item_id": item["id"], "state": "succeeded",
                                   "phase": "done", "seq": 1, "attempt": 1})
        self.assertEqual(self.client.get(path, headers=core_headers).status_code, 403)
        with self.store._write() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM artifact_prefetch_grants").fetchone()[0], 0)
        self.assertEqual(self.client.delete(delete, headers=self.admin).status_code, 204)
        self.assertTrue((self.library.blobs / digest).is_file())
        self.assertEqual(self.client.delete(f"/ops/artifacts/{copy['id']}", headers=self.admin).status_code, 204)
        self.assertFalse((self.library.blobs / digest).exists())

    def test_reject_file_names_limits_media_and_cleanup(self):
        for filename in ("../test.lua", r"a\test.lua", "test.LUA", "test.apk", "CON.lua"):
            with self.subTest(filename=filename):
                self.assertEqual(self.upload(filename, "lua", b"x").json()["detail"]["code"],
                                 "artifact_filename_invalid")
        self.assertEqual(self.upload("a.lua", "lua", b"x", "multipart/form-data").status_code, 415)
        with patch.dict(LIMITS, lua=3):
            response = self.upload("a.lua", "lua", iter([b"12", b"34"]))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(list(self.library.blobs.iterdir()), [])

    def test_missing_tools_does_not_block_scripts(self):
        with patch.object(AndroidSDK, "discover", return_value=AndroidSDK(None, None)):
            self.assertEqual(self.upload("test.apk", "apk", apk_fixture()).json()["detail"]["code"], "apk_tools_missing")
            self.assertEqual(self.upload("test.lua", "lua", b"return 1").status_code, 201)
            self.assertFalse(self.client.get("/ops/artifacts", headers=self.admin).json()["apk_tools"]["available"])

    def test_auto_grant_root_dialog_requires_root_check_on_preview_and_submit(self):
        request = {"kind": "apk_install", "targets": [{"core_id": api.config.cores[0].id, "node_id": 0}],
                   "params": {"artifact_id": "apk-1", "sha256": "a" * 64, "auto_grant_root_dialog": True}}
        for path in ("/ops/jobs/preview", "/ops/jobs"):
            with self.subTest(path=path):
                response = self.client.post(path, json=request, headers=self.admin)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("必须同时请求检查 ROOT", response.json()["detail"][0]["msg"])

    def test_apk_uses_sdk_tools_and_limits_zip(self):
        analyzer = Path("aapt2")
        sig = "ab" * 32
        outputs = ["package: name='com.example.app' versionCode='1' versionName='0.1.0'\n"
                   "sdkVersion:'24'\nuses-permission: name='android.permission.SYSTEM_ALERT_WINDOW'",
                   f"Signer #1 certificate SHA-256 digest: {sig}"]
        with patch.object(AndroidSDK, "discover", return_value=AndroidSDK(analyzer, Path("apksigner"))):
            with patch.object(AndroidSDK, "_run", new=AsyncMock(side_effect=outputs)) as run:
                response = self.upload("test.apk", "apk", apk_fixture())
                self.assertEqual(response.status_code, 201, response.text)
                meta = response.json()["metadata"]
                self.assertEqual(meta["supported_abis"], ["x86"])
                self.assertEqual(meta["signing_certificate_digest"], sig)
                self.assertEqual(run.await_args.args[1:7], ("verify", "--print-certs", "--min-sdk-version", 25,
                                                            "--max-sdk-version", 25))
            for flag, limit in (("ZIP_ENTRIES", 1), ("ZIP_EXPANDED", 1), ("ZIP_DIRECTORY", 10)):
                with patch("backend.artifacts." + flag, limit), patch.object(AndroidSDK, "_run", new=AsyncMock()) as run:
                    self.assertEqual(self.upload("test.apk", "apk", apk_fixture()).json()["detail"]["code"], "apk_unreadable")
                    run.assert_not_awaited()
            with patch.object(AndroidSDK, "_run", new=AsyncMock(side_effect=CommandTimeoutError("timeout"))):
                self.assertEqual(self.upload("test.apk", "apk", apk_fixture()).json()["detail"]["code"], "apk_unreadable")
            with patch.object(AndroidSDK, "_run", new=AsyncMock(
                    side_effect=[outputs[0], CommandExecutionError("invalid", signed_return_code=1)])):
                self.assertEqual(self.upload("test.apk", "apk", apk_fixture()).json()["detail"]["code"],
                                 "apk_signature_invalid_for_api")
        self.assertEqual(len(list(self.library.blobs.iterdir())), 1)


class StreamAndCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_apk_preview_distinguishes_automatic_and_manual_root_confirmation(self):
        self.enterContext(patch.object(AndroidSDK, "discover", return_value=AndroidSDK(Path("aapt2"), Path("apksigner"))))
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsStore(Path(tmp) / "ops.db")
            artifact = {"id": "apk-1", "filename": "a.apk", "kind": "apk", "sha256": "a" * 64,
                        "size_bytes": 9, "display_name": "a.apk", "metadata": {}, "note": "",
                        "uploaded_at": "2026-01-01"}
            store.add_artifact(artifact)
            registry = SimpleNamespace(config=SimpleNamespace(cores=[SimpleNamespace(id="core-1")]), connections={})
            service = OpsService(store, registry, Mock(), Mock())
            for extra, warning in (({}, "app_su_requires_manual_confirmation"),
                                   ({"auto_grant_root_dialog": True}, "root_dialog_auto_click_enabled")):
                request = OpsRequest(kind="apk_install", targets=[{"core_id": "core-1", "node_id": 0}],
                                     params={"artifact_id": artifact["id"], "sha256": artifact["sha256"],
                                             "check_or_enable_root": True, **extra})
                preview = await service.preview(request)
                self.assertEqual(preview["warnings"], [warning])

    async def test_upload_stops_reading_as_soon_as_limit_is_exceeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = ArtifactLibrary(OpsStore(Path(tmp) / "ops.db"))

            async def stream():
                yield b"123"
                yield b"456"
                self.fail("read beyond the limit")

            request = SimpleNamespace(headers={"content-type": "application/octet-stream"}, stream=stream)
            with patch.dict(LIMITS, lua=5), self.assertRaises(ArtifactError) as error:
                await library.upload(request, filename="test.lua", kind="lua")
            self.assertEqual(error.exception.status, 413)
            self.assertEqual(list(library.blobs.iterdir()), [])

    async def test_lru_reuses_download_and_keeps_in_use_blob(self):
        chunks = [b"aa", b"bbb", b"cccc"]
        digests = [sha256(data).hexdigest() for data in chunks]
        requests = []

        class Stream(httpx.AsyncByteStream):
            def __init__(self, data):
                self.data = data

            async def __aiter__(self):
                for byte in self.data:
                    yield bytes([byte])

        def transfer(request):
            self.assertEqual(request.headers["X-Core-Token"], "synthetic-core-token")
            i = int(request.url.path.rsplit("/", 1)[-1])
            requests.append(i)
            data = chunks[i] if i != 3 else b"zz"
            return httpx.Response(200, headers={"X-Artifact-Sha256": digests[0 if i == 3 else i],
                                                "Content-Length": str(len(data))}, stream=Stream(data))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = ArtifactCache(root, lambda: ("http://127.0.0.1", "synthetic-core-token", None), capacity=6)
            client = httpx.AsyncClient
            with patch("ldplayer2_core.guest_maintenance.httpx.AsyncClient",
                       side_effect=lambda **kwargs: client(transport=httpx.MockTransport(transfer), **kwargs)):
                for i in range(2):
                    self.assertFalse(await cache.prefetch("core-1", str(i), digests[i], len(chunks[i])))
                self.assertTrue(await cache.prefetch("core-1", "0", digests[0], 2))
                with cache.use(digests[0], 2) as pinned:
                    self.assertFalse(await cache.prefetch("core-1", "2", digests[2], 4))
                    self.assertEqual(pinned.read_bytes(), chunks[0])
                    self.assertFalse((root / digests[1]).exists())
                (root / digests[0]).unlink()
                with self.assertRaisesRegex(ArtifactError, "SHA-256"):
                    await cache.prefetch("core-1", "3", digests[0], 2)
                self.assertEqual(requests, [0, 1, 2, 3])
                self.assertEqual(list(root.glob("*.part")), [])
            remote = ArtifactCache(root, lambda: ("http://192.0.2.1", "token", None))
            with self.assertRaises(ArtifactError) as error:
                await remote.prefetch("core-1", "0", digests[0], 2)
            self.assertEqual(error.exception.code, "artifact_https_required")

    async def test_distribution_prefetch_is_committed_before_dispatch_or_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsStore(Path(tmp) / "ops.db")
            artifact = {"id": "art-1", "filename": "a.lua", "kind": "lua", "sha256": "5" * 64, "size_bytes": 9,
                        "display_name": "a.lua", "metadata": {}, "note": "", "uploaded_at": "2026-01-01"}
            store.add_artifact(artifact)
            core = "core-1"
            conn = SimpleNamespace(core_id=core)
            admission = Mock()
            admission.claim_node_group.return_value = ()
            center = SimpleNamespace(admission=admission, _admission_connections=lambda: [core],
                                     check_maintenance_admission=Mock())

            async def remote(_core, command, payload, **kwargs):
                self.assertEqual(command, "ops_begin")
                self.assertEqual(payload["kind"], "artifact_prefetch")
                self.assertEqual(payload["mode"], "slotless")
                self.assertEqual(store.granted_artifact(core, artifact["id"], "0"), artifact)
                return {"accepted": True}

            registry = SimpleNamespace(config=SimpleNamespace(cores=[]), connections={core: conn},
                                       is_current_connection=lambda _: True, request=remote)
            conn.capabilities = {}
            service = OpsService(store, registry, center, Mock())
            service._ready[core] = conn
            request = OpsRequest(kind="executor_script_push", targets=[{"core_id": core, "node_id": i} for i in (1, 2)],
                                 params={"artifact_id": artifact["id"], "sha256": artifact["sha256"]})
            created = service.enqueue(request.kind, service._targets(request), request.params)["jobs"][0]
            self.assertEqual(len(store.pending()), 3)
            service._advance()
            admission.claim_node_group.assert_not_called()
            admission.set_intercept.assert_not_called()
            await asyncio.gather(*service._rpc_tasks.values())
            prefetch = store.get(created["params"]["_prefetch_job_id"])["items"][0]
            self.assertEqual(store.get(created["id"])["items"][0]["wait_reason"], "caching_artifact")
            store.merge(core, {"job_id": prefetch["job_id"], "item_id": prefetch["id"], "attempt": 1, "seq": 1,
                               "phase": "succeeded", "state": "succeeded"})
            service._advance()
            admission.claim_node_group.assert_called_once()
            node = store.get(created["id"])["items"][0]
            store.dispatch([node["id"]])
            store.merge(core, {"job_id": node["job_id"], "item_id": node["id"], "attempt": 1, "seq": 1,
                               "phase": "succeeded", "state": "succeeded"})
            deployment = store.list_artifacts()[0]["latest_deployment"]
            self.assertEqual((deployment["job_id"], deployment["target_key"], deployment["success_count"]),
                             (created["id"], node["target_key"], 1))
