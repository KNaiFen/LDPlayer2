"""离线测试数据流水线契约测试（全离线，基于 tests/fixtures/production_profile.json，不访问生产目录）。

覆盖 4 类契约：
1. 生产画像脱敏与白名单提取（ProductionProfileContractTests）
2. 固定种子确定性生成、目录安全防呆与 CLI 入口（DeterministicGeneratorTests）
3. 生产同构假数据驱动真实 FastAPI 只读接口、JPEG 预览真解码与隔离恢复（SeededBackendApiTests）
4. 只读生产同步脱敏、预览裁剪、断点指纹修复与异常不破目标（ProductionSyncTests）
"""

from __future__ import annotations

from datetime import datetime, timedelta
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from backend import api
from backend.process_lock import BackendAlreadyRunningError, BackendProcessLock
from ldplayer2_core import config as config_module
from ldplayer2_core.config import parse_config
from ldplayer2_core.runtime_state import TaskCenterRuntimeStore
from ldplayer2_core.task_center import TaskCenter
from tests import BACKEND_TEST_ISOLATION
from tests.testdata.generator import DEFAULT_TEST_PASSWORD, generate_testdata, verify_dataset
from tests.testdata.harness import seeded_backend_client
from tests.testdata.profile import assert_profile_sanitized, extract_production_profile, load_production_profile
from tests.testdata.prod_sync import sync_production_data
from tests.backend_isolation import FakeCommands


class ProductionProfileContractTests(unittest.TestCase):
    def test_checked_in_profile_is_sanitized_and_auditor_fails_closed(self) -> None:
        profile = load_production_profile()
        self.assertEqual(len(profile["runtime"]), 10)
        self.assertTrue(all(re.fullmatch(r"[01]{64}", value) for value in profile["hash_list"].values()))
        self.assertTrue(all(re.fullmatch(r"模拟节点 \d+", node["name"]) for node in profile["nodes"]))
        for bad in (
            {"value": "C:/Users/name/data"},
            {r"C:\temp\data": "value"},
            {"value": "/home/user/data"},
            {"value": "\\\\server\\share"},
            {"value": "name@example.invalid"},
            {"value": "Core_1:1"},
            {"value": "ldplayer4"},
            {"console": {"auth_password": "secret"}},
            {"core_token": "token-value"},
            {"smtp": {"host": "localhost"}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                assert_profile_sanitized(bad)

    def test_extractor_whitelists_untrusted_config_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-profile-test-") as temp:
            root = Path(temp).resolve()
            generated = generate_testdata(root, preset="smoke", node_count=2, days=1, previews_per_node=1, runtime_state="none", allow_overwrite=True)
            path = root / "config.json"
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["runtime"]["credential_dump"] = "Bearer abc"
            raw["scheduler"]["smtp_password"] = "secret"
            raw["scheduler"]["modes"][0]["sequence"][0]["unknown"] = "name@example.invalid"
            raw["cores"][0]["name"] = "ldplayer4 production owner"
            raw["cores"][0]["private_path"] = "Y:\\secret"
            raw["nodes"][0]["name"] = "ldplayer4-user-account"
            raw["click_targets"]["ignored"] = "garbage"
            raw["screenshot_detection"]["private_path"] = "C:/private"
            path.write_text(json.dumps(raw), encoding="utf-8")
            profile = extract_production_profile(root)
            self.assertNotIn("credential_dump", profile["runtime"])
            self.assertNotIn("smtp_password", profile["scheduler"])
            self.assertEqual(profile["cores"][0]["name"], "核心主机 1")
            self.assertEqual(profile["nodes"][0]["name"], "模拟节点 01")
            self.assertNotIn("ignored", profile["click_targets"])
            assert_profile_sanitized(profile)
            self.assertEqual(generated["nodes"], 2)
            with self.assertRaisesRegex(ValueError, "outside the production directory"):
                extract_production_profile(root, output_path=root / "profile.json")


class DeterministicGeneratorTests(unittest.TestCase):
    def test_same_seed_rewrites_identical_config_and_store_counts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-generator-test-") as temp:
            root = Path(temp).resolve() / "data-root"
            anchor = datetime(2026, 12, 14, 12, 0, 0)
            first = generate_testdata(root, preset="smoke", node_count=4, days=1, previews_per_node=2, seed=17, anchor_time=anchor, multi_core=True, allow_overwrite=True)
            config_first = (root / "config.json").read_bytes()
            verified_first = verify_dataset(root)
            second = generate_testdata(root, preset="smoke", node_count=4, days=1, previews_per_node=2, seed=17, anchor_time=anchor, multi_core=True)
            verified_second = verify_dataset(root)
            self.assertEqual(config_first, (root / "config.json").read_bytes())
            self.assertEqual(first["nodes"], second["nodes"])
            self.assertEqual(verified_first["counts"], verified_second["counts"])
            self.assertEqual(first["cores"], 2)
            self.assertEqual(first["nodes"], 4)
            self.assertTrue(verified_second["ok"], verified_second)

    def test_refuses_unmanaged_target_without_force_and_allows_managed_or_force(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-generator-guard-") as temp:
            root = Path(temp).resolve() / "unmanaged"
            root.mkdir()
            (root / "keep.txt").write_text("untouched", encoding="utf-8")
            (root / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unmanaged data"):
                generate_testdata(root, preset="smoke", node_count=2, days=1, previews_per_node=1)
            self.assertEqual((root / "keep.txt").read_text(encoding="utf-8"), "untouched")
            with BackendProcessLock(root / "data" / "backend.lock"):
                with self.assertRaises(BackendAlreadyRunningError):
                    generate_testdata(root, preset="smoke", node_count=2, days=1, previews_per_node=1, allow_overwrite=True)
            generate_testdata(root, preset="smoke", node_count=2, days=1, previews_per_node=1, allow_overwrite=True)
            self.assertTrue((root / "data" / ".ldplayer2-testdata-managed").is_file())
            self.assertEqual((root / "keep.txt").read_text(encoding="utf-8"), "untouched")

    def test_cli_generates_and_verifies_smoke_dataset(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "scripts" / "testdata_tool.py"
        with tempfile.TemporaryDirectory(prefix="ldp-cli-testdata-") as temp:
            target = Path(temp).resolve() / "cli-out"
            gen = subprocess.run(
                [
                    sys.executable, str(tool), "generate",
                    "--preset", "smoke", "--nodes", "2", "--days", "1", "--previews-per-node", "2",
                    "--target", str(target), "--seed", "19", "--anchor-time", "2026-12-14T12:00:00",
                ],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)
            gen_payload = json.loads(gen.stdout)
            self.assertEqual(gen_payload["nodes"], 2)

            verify = subprocess.run(
                [sys.executable, str(tool), "verify-dataset", "--target", str(target)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr)
            verify_payload = json.loads(verify.stdout)
            self.assertTrue(verify_payload["ok"], verify_payload)
            self.assertEqual(verify_payload["nodes"], 2)


class SeededBackendApiTests(unittest.TestCase):
    def test_read_only_api_surface_uses_seeded_data_and_real_previews(self) -> None:
        with seeded_backend_client(preset="smoke", multi_core=True, runtime_state="paused") as client:
            login = client.post("/auth/login", json={"username": "admin", "password": DEFAULT_TEST_PASSWORD})
            self.assertEqual(login.status_code, 200, login.text)
            headers = {"Authorization": f"Bearer {login.json()['token']}"}
            status = client.get("/dashboard/status", headers=headers)
            self.assertEqual(status.status_code, 200, status.text)
            payload = status.json()
            self.assertGreaterEqual(payload["summary"]["total_nodes"], 12)
            self.assertGreater(payload["summary"]["total_run_seconds"], 0)
            self.assertTrue(payload["anomaly_ranking"])
            self.assertTrue(all(item["attention_level"] in {"warning", "critical"} for item in payload["anomaly_ranking"]))
            self.assertTrue(any("核心离线" in item["attention_reasons"] for item in payload["anomaly_ranking"]))
            self.assertTrue(payload["task_center"]["resume_available"])
            for path in (
                "/dashboard/scheduler-preview", "/dashboard/preview-health", "/dashboard/stuck-previews",
                "/dashboard/stuck-previews?summary=true", "/dashboard/events", "/metrics/daily",
                "/metrics/runtime?range=month", "/metrics/runtime?range=day", "/nodes", "/scheduler/config", "/settings/config",
                "/settings/config/backups",
            ):
                response = client.get(path, headers=headers)
                self.assertEqual(response.status_code, 200, f"{path}: {response.text}")
            nodes = client.get("/nodes", headers=headers).json()["nodes"]
            self.assertGreaterEqual(len(nodes), 12)
            node = nodes[0]
            core_id, node_id = node["core_id"], node["node_id"]
            base = f"/cores/{core_id}/nodes/{node_id}"
            detail = client.get(base, headers=headers)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(client.get(base + "/preview/latest", headers=headers).status_code, 200)
            history = client.get(base + "/preview/history", headers=headers)
            self.assertEqual(history.status_code, 200, history.text)
            first_image = history.json()["items"][0]
            image_id = first_image["id"]
            now = datetime.now()
            timeline_range = f"start_ms={int((now - timedelta(days=3)).timestamp() * 1000)}&end_ms={int(now.timestamp() * 1000)}"
            for suffix in (
                "/preview/history/summary", f"/preview/history/nearest?target_ms={first_image['captured_at_ms']}",
                "/detection-events", "/events", f"/timeline/events?{timeline_range}", f"/timeline/events/summary?{timeline_range}",
            ):
                response = client.get(base + suffix, headers=headers)
                self.assertEqual(response.status_code, 200, f"{suffix}: {response.text}")
            for suffix in (f"/preview/history/{image_id}", f"/preview/history/{image_id}/thumbnail"):
                response = client.get(base + suffix, headers=headers)
                self.assertEqual(response.status_code, 200, response.text[:200])
                self.assertIsNotNone(cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR))
            context = client.get(base + f"/preview/history/{image_id}/context", headers=headers)
            self.assertEqual(context.status_code, 200, context.text)
            stuck = client.get("/dashboard/stuck-previews", headers=headers).json()
            self.assertGreater(stuck["preview_count"], 0)
            summary = client.get("/dashboard/stuck-previews?summary=true", headers=headers).json()
            self.assertEqual(summary["total_events"], stuck["total_events"])
            event = next(event for group in stuck["nodes"] for event in group["events"] if event.get("image_id") and event["id"].startswith("detection:"))
            captured = datetime.fromisoformat(event["image_captured_at"])
            self.assertLessEqual(abs((captured - datetime.fromisoformat(event["created_at"])).total_seconds()), 2)
            event_base = f"/cores/{event['core_id']}/nodes/{event['node_id']}/preview/history/{event['image_id']}"
            large = client.get(event_base, headers=headers)
            thumb = client.get(event_base + "/thumbnail", headers=headers)
            self.assertEqual((large.status_code, thumb.status_code), (200, 200))
            self.assertIsNotNone(cv2.imdecode(np.frombuffer(large.content, dtype=np.uint8), cv2.IMREAD_COLOR))
            self.assertIsNotNone(cv2.imdecode(np.frombuffer(thumb.content, dtype=np.uint8), cv2.IMREAD_COLOR))
            timeline = client.get(
                f"/cores/{event['core_id']}/nodes/{event['node_id']}/timeline/events?{timeline_range}", headers=headers,
            ).json()
            self.assertTrue(any(
                item["payload"].get("screenshot_captured_at") == event["image_captured_at"] for item in timeline["events"]
            ))
            settings = client.get("/settings/config", headers=headers).text
            self.assertNotIn(DEFAULT_TEST_PASSWORD, settings)
            self.assertNotIn("test_only_core_token_", settings)
            self.assertTrue(client.get("/settings/config/backups", headers=headers).json()["backups"])

    def test_context_restores_preexisting_backend_isolation(self) -> None:
        before = BACKEND_TEST_ISOLATION.root.resolve()
        original = (api.config, api.task_center, api.core_registry, api.config_backups, api.notification_service)
        with seeded_backend_client(preset="smoke", node_count=2, days=1, previews_per_node=1):
            self.assertFalse(Path(api.config.console.metrics_db).is_relative_to(before))
        self.assertEqual(original, (api.config, api.task_center, api.core_registry, api.config_backups, api.notification_service))
        self.assertTrue(Path(api.task_center.runtime_store.db_path).resolve().is_relative_to(before))


class ProductionSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temporary_directory = tempfile.TemporaryDirectory(prefix="ldp-prod-source-")
        cls.addClassCleanup(temporary_directory.cleanup)
        source = cls.source = Path(temporary_directory.name).resolve() / "source"
        generate_testdata(source, preset="smoke", seed=41, runtime_state="paused", allow_overwrite=True)
        config_path = source / "config.json"
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw["console"]["auth_password"] = "real-source-password"
        raw["cores"][0]["token"] = "sensitive-source-token-abcdefghijklmnopqrstuvwxyz1234567"
        raw["cores"][0]["paths"]["dnconsole"] = "Y:\\LDPlayer\\dnconsole.exe"
        raw["notifications"]["email"].update({"enabled": True, "host": "smtp.invalid", "username": "mailer", "password": "smtp-secret", "from_email": "person@example.invalid"})
        raw["notifications"]["defaults"]["recipients"] = ["person@example.invalid"]
        for policy in raw["notifications"]["policies"]:
            policy["enabled"] = True
            policy["recipients"] = ["person@example.invalid"]
        config_path.write_text(json.dumps(raw), encoding="utf-8")
        db = source / "data" / "ldplayer2_preview_history.sqlite3"
        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute("SELECT core_id,node_id,filename,thumbnail_filename FROM preview_history WHERE event_preview=1 ORDER BY captured_at DESC LIMIT 1").fetchone()
            history = source / "data" / "previews" / row[0] / "history" / str(row[1])
            jpeg = history / row[2]
            image = cv2.imdecode(np.frombuffer(jpeg.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            png = jpeg.with_suffix(".png")
            cls.event_png_data = cv2.imencode(".png", image)[1].tobytes()
            png.write_bytes(cls.event_png_data)
            jpeg.unlink()
            (history / row[3]).unlink()
            cls.event_png_path = png.relative_to(source)
            conn.execute(
                "UPDATE preview_history SET filename=?, size=? WHERE core_id=? AND node_id=? AND filename=?",
                (png.name, len(cls.event_png_data), row[0], row[1], row[2]),
            )
        cls.source_digest = cls._tree_digest(source)

    @staticmethod
    def _tree_digest(root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()
        }

    def test_balanced_sync_sanitizes_without_modifying_source_and_repairs_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-prod-sync-test-") as temp:
            parent = Path(temp).resolve()
            source = self.source
            target = parent / "target"
            source_backup_index = source / "data" / "config_backups" / "config_backups.sqlite3"
            real_copy = shutil.copyfile

            def inaccessible_backup_index(path: Path, destination: Path) -> object:
                if path == source_backup_index:
                    raise PermissionError("simulated production ACL")
                return real_copy(path, destination)

            with patch("shutil.copyfile", side_effect=inaccessible_backup_index) as copy:
                report = sync_production_data(source, target, preview_mode="balanced", max_history_per_node=4, anonymize_names=True)
            self.assertNotIn(source_backup_index, [call.args[0] for call in copy.call_args_list])
            self.assertEqual(self.source_digest, self._tree_digest(source))
            self.assertTrue(report["verification"]["ok"], report)
            self.assertEqual(report["nodes"], 12)
            self.assertTrue(report["runtime_snapshot_updated"])
            self.assertGreater(report["thumbnail_generated"], 0)
            self.assertEqual(report["history_copied"], 12 * 4)
            self.assertTrue(self.event_png_path.name.endswith(".event.png"))
            self.assertEqual((target / self.event_png_path).read_bytes(), self.event_png_data)
            self.assertEqual(report["verification"]["config_backup_files"], 2)
            raw = json.loads((target / "config.json").read_text(encoding="utf-8"))
            self.assertFalse(raw["console"]["backend_auto_restart_enabled"])
            self.assertFalse(raw["console"]["core_auto_restart_enabled"])
            self.assertFalse(raw["console"]["task_center_auto_run_on_backend_startup"])
            self.assertEqual(raw["notifications"]["email"]["password"], "")
            self.assertEqual(raw["notifications"]["email"]["from_email"], "")
            self.assertEqual(raw["notifications"]["defaults"]["recipients"], [])
            self.assertEqual(raw["nodes"][0]["name"], "模拟节点 01")
            self.assertTrue(all(not policy["enabled"] and policy["recipients"] == [] for policy in raw["notifications"]["policies"]))
            with patch.object(config_module, "PROJECT_ROOT", target):
                parsed = parse_config(raw)
                center = TaskCenter(commands=FakeCommands(parsed), config=parsed)
            snapshot = TaskCenterRuntimeStore(target / "data" / "ldplayer2_metrics.sqlite3").load(center.runtime_fingerprint())
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot.status, "paused")

    def test_latest_only_and_overlapping_roots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-prod-sync-modes-") as temp:
            parent = Path(temp).resolve()
            source = self.source
            target = parent / "target"
            report = sync_production_data(source, target, preview_mode="latest-only")
            self.assertTrue(report["verification"]["ok"])
            self.assertEqual(report["history_copied"], 0)
            self.assertTrue((target / "data" / "previews" / "Core_1" / "1.jpg").is_file())
            with self.assertRaisesRegex(ValueError, "overlap"):
                sync_production_data(source, source / "nested")
            with self.assertRaisesRegex(ValueError, "overlap"):
                sync_production_data(source, source.parent)

    def test_failed_sqlite_quick_check_preserves_existing_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ldp-prod-sync-invalid-") as temp:
            parent = Path(temp).resolve()
            source = parent / "source"
            (source / "data").mkdir(parents=True)
            shutil.copyfile(self.source / "config.json", source / "config.json")
            target = parent / "target"
            target.mkdir()
            config = target / "config.json"
            config.write_bytes(b"existing")
            (source / "data" / "ldplayer2_metrics.sqlite3").write_bytes(b"invalid sqlite")
            with self.assertRaises(sqlite3.DatabaseError):
                sync_production_data(source, target, allow_overwrite=True)
            self.assertEqual(config.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
