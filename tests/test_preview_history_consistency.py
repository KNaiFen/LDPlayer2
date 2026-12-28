from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.remote_commands import PreviewHistoryStore, RemoteCoreRegistry
from tests.helpers import preview_jpeg, preview_png


class PreviewHistorySchemaMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "preview_history.sqlite3"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_legacy_schema_adds_rebuild_generation_without_losing_rows(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE preview_history (
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    image_id TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    event_preview INTEGER NOT NULL DEFAULT 0,
                    filename TEXT NOT NULL,
                    thumbnail_filename TEXT NOT NULL,
                    indexed_at TEXT NOT NULL,
                    PRIMARY KEY (core_id, node_id, image_id)
                );
                CREATE TABLE preview_history_rebuild_state (
                    job_name TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    cursor_core_id TEXT,
                    cursor_node_id INTEGER,
                    cursor_image_id TEXT,
                    scanned_nodes INTEGER NOT NULL DEFAULT 0,
                    total_nodes INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    last_error TEXT
                );
                INSERT INTO preview_history VALUES (
                    'default', 1, 'legacy-image', '2026-07-01T10:00:00', 123,
                    0, 'legacy-image.jpg', 'legacy-image.thumb.jpg', '2026-07-01T10:00:01'
                );
                INSERT INTO preview_history_rebuild_state VALUES (
                    'preview_history', 'running', 'default', 1, 'legacy-image',
                    0, 1, '2026-07-01T10:00:00', '2026-07-01T10:00:02',
                    NULL, NULL
                );
                """
            )

        store = PreviewHistoryStore(self.db_path)

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            history_columns = {row[1] for row in conn.execute("PRAGMA table_info(preview_history)")}
            state_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(preview_history_rebuild_state)")
            }
            row = conn.execute(
                "SELECT image_id, rebuild_generation FROM preview_history"
            ).fetchone()
            state = conn.execute(
                "SELECT state, rebuild_generation FROM preview_history_rebuild_state"
            ).fetchone()

        self.assertIn("rebuild_generation", history_columns)
        self.assertIn("rebuild_generation", state_columns)
        self.assertEqual(row, ("legacy-image", 0))
        self.assertEqual(state, ("running", 0))
        self.assertEqual(store.count(), 1)

        restarted = store.begin_preview_history_rebuild()

        self.assertEqual(restarted["state"], "running")
        self.assertEqual(restarted["rebuild_generation"], 1)
        self.assertIsNone(restarted["cursor_core_id"])
        self.assertIsNone(restarted["cursor_node_id"])
        self.assertIsNone(restarted["cursor_image_id"])


class PreviewHistoryAtomicPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.registry = RemoteCoreRegistry(api.config)
        self.registry.preview_dir = self.root / "previews"
        self.registry.preview_history_store = PreviewHistoryStore(self.root / "preview_history.sqlite3")
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        self.core_id = core.id
        self.node_id = node.node_id
        self.captured_at = datetime(2026, 7, 1, 12, 0, 0)
        self.data = preview_jpeg(70)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_preview_write_does_not_fsync_and_config_write_still_does(self) -> None:
        path = self.root / "atomic" / "preview.jpg"

        with patch("ldplayer2_core.config_recovery.os.fsync", wraps=os.fsync) as fsync:
            self.registry._write_bytes_atomically(path, self.data)
            self.assertEqual(fsync.call_count, 0)

        self.assertEqual(path.read_bytes(), self.data)

        from ldplayer2_core.config_recovery import atomic_write_bytes

        with patch("ldplayer2_core.config_recovery.os.fsync", wraps=os.fsync) as fsync:
            atomic_write_bytes(self.root / "config.json", self.data)
        self.assertGreaterEqual(fsync.call_count, 1 if os.name == "nt" else 2)

    def test_normal_upload_defers_event_pruning_until_list(self) -> None:
        expired = datetime.now() - timedelta(days=api.config.console.preview_event_retention_days + 1)
        self.registry._save_preview_sync(self.core_id, self.node_id, self.data, "image/jpeg", datetime.now(), True)
        with patch("ldplayer2_core.remote_commands.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now() + (datetime.now() - expired)
            self.registry._save_preview_sync(self.core_id, self.node_id, self.data, "image/jpeg", clock.now(), False)
            self.assertEqual(self.registry.preview_history_store.count(), 2)
            history = self.registry.list_preview_history(self.core_id, self.node_id)
        self.assertEqual([item["event_preview"] for item in history], [False])

    def test_save_preview_writes_latest_history_and_thumbnail_without_fsync(self) -> None:
        with patch("ldplayer2_core.config_recovery.os.fsync", wraps=os.fsync) as fsync:
            self.registry._save_preview_sync(
                self.core_id, self.node_id, self.data, "image/jpeg", self.captured_at, False,
            )

        self.assertEqual(fsync.call_count, 0)
        self.assertTrue(self.registry.preview_path(self.core_id, self.node_id).is_file())
        self.assertEqual(self.registry.preview_history_store.count(), 1)

    def test_atomic_replace_failure_preserves_existing_file_and_cleans_temp(self) -> None:
        path = self.root / "atomic" / "preview.jpg"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"previous-preview")

        with patch("ldplayer2_core.config_recovery.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                self.registry._write_bytes_atomically(path, self.data)

        self.assertEqual(path.read_bytes(), b"previous-preview")
        self.assertEqual(list(path.parent.glob(".*.tmp")), [])

    def test_thumbnail_write_failure_leaves_no_history_file_or_index_row(self) -> None:
        real_atomic_write = self.registry._write_bytes_atomically

        def fail_thumbnail(path: Path, data: bytes) -> None:
            if path.name.endswith(".thumb.jpg"):
                raise OSError("thumbnail write failed")
            real_atomic_write(path, data)

        with patch.object(self.registry, "_write_bytes_atomically", side_effect=fail_thumbnail):
            with self.assertRaises(OSError):
                self.registry._save_preview_history(
                    self.core_id,
                    self.node_id,
                    self.data,
                    self.captured_at,
                )

        history_dir = self.registry.preview_history_dir(self.core_id, self.node_id)
        self.assertEqual(list(history_dir.glob("*.jpg")), [])
        self.assertEqual(list(history_dir.glob(".*.tmp")), [])
        self.assertEqual(self.registry.preview_history_store.count(), 0)

    def test_index_failure_removes_committed_history_files(self) -> None:
        with patch.object(
            self.registry.preview_history_store,
            "upsert",
            side_effect=sqlite3.OperationalError("index unavailable"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.registry._save_preview_history(
                    self.core_id,
                    self.node_id,
                    self.data,
                    self.captured_at,
                )

        history_dir = self.registry.preview_history_dir(self.core_id, self.node_id)
        self.assertEqual(list(history_dir.glob("*.jpg")), [])
        self.assertEqual(self.registry.preview_history_store.count(), 0)

    def test_persistent_preview_rejects_oversized_png_before_decode_in_both_modes(self) -> None:
        png = bytearray(preview_png(50))
        struct.pack_into(">I", png, 16, 65536)
        core = next(core for core in api.config.cores if core.id == self.core_id)
        headers = {"X-Core-Token": core.token, "Content-Type": "image/png"}
        with (
            patch.object(api, "core_registry", self.registry),
            patch("ldplayer2_core.remote_commands.cv2.imdecode", side_effect=AssertionError("must validate before decode")) as decode,
            TestClient(api.app, raise_server_exceptions=False) as client,
        ):
            for kind in ("", "event"):
                response = client.post(
                    f"/cores/{self.core_id}/nodes/{self.node_id}/preview", content=bytes(png),
                    headers={**headers, "X-Preview-Kind": kind},
                )
                self.assertEqual(response.status_code, 422, response.text)
        decode.assert_not_called()
        self.assertEqual(self.registry.preview_history_store.count(), 0)

    def test_expired_event_previews_prune_stopped_and_retired_nodes_and_retry_locked_files(self) -> None:
        now = datetime.now()
        expired = now - timedelta(days=self.registry.config.console.preview_event_retention_days + 1)
        stopped = self.registry._save_preview_history(
            self.core_id, self.node_id, preview_png(50), expired, event_preview=True, extension=".png",
        )
        retired = self.registry._save_preview_history("retired", 999, self.data, expired, event_preview=True)
        recent = self.registry._save_preview_history("retired", 999, self.data, now, event_preview=True)
        normal = self.registry._save_preview_history("retired", 999, self.data, expired, event_preview=False)
        image_id = stopped.stem
        old_jpeg = stopped.with_suffix(".jpg")
        old_thumb = stopped.with_name(f"{image_id}.timeline.thumb.jpg")
        old_jpeg.write_bytes(self.data)
        old_thumb.write_bytes(self.data)
        original_unlink = Path.unlink

        def unlink_locked(path, *args, **kwargs):
            if path == stopped:
                raise PermissionError("simulated Windows file in use")
            return original_unlink(path, *args, **kwargs)

        async def prune():
            with patch.object(Path, "unlink", unlink_locked):
                cursor = await self.registry.prune_expired_event_previews(limit=1)
                self.assertTrue(stopped.exists())
                self.assertTrue(retired.exists())
                self.assertIsNotNone(cursor)
                self.assertEqual(self.registry.preview_history_store.count(), 4)
                cursor = await self.registry.prune_expired_event_previews(cursor, limit=1)
                self.assertFalse(retired.exists())
                self.assertIsNone(await self.registry.prune_expired_event_previews(cursor, limit=1))
            self.assertIsNone(await self.registry.prune_expired_event_previews())

        asyncio.run(prune())
        for path in (stopped, retired, old_jpeg, old_thumb, stopped.with_name(f"{image_id}.thumb.jpg")):
            self.assertFalse(path.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(normal.exists())
        self.assertEqual(self.registry.preview_history_store.count(), 2)


class PreviewHistoryRebuildConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.registry = RemoteCoreRegistry(api.config)
        self.registry.preview_dir = self.root / "previews"
        self.registry.preview_history_store = PreviewHistoryStore(self.root / "preview_history.sqlite3")
        core = api.config.cores[0]
        node = next(item for item in api.config.nodes if item.core_id == core.id)
        self.core_id = core.id
        self.node_id = node.node_id

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _history_dir(self) -> Path:
        path = self.registry.preview_history_dir(self.core_id, self.node_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _upsert_missing_row(self, image_id: str) -> None:
        self.registry.preview_history_store.upsert(
            core_id=self.core_id,
            node_id=self.node_id,
            image_id=image_id,
            captured_at=datetime(2026, 7, 1, 11, 0, 0),
            size=123,
            event_preview=False,
            filename=f"{image_id}.jpg",
            thumbnail_filename=f"{image_id}.thumb.jpg",
        )

    def _run_rebuild(self, *, batch_size: int = 1) -> dict[str, object]:
        for _ in range(20):
            status = self.registry.rebuild_preview_history_index_batch(batch_size=batch_size)
            if status["state"] == "completed":
                return status
        self.fail("preview history rebuild did not complete")

    def test_completed_index_is_reconciled_with_orphan_and_missing_files(self) -> None:
        stale_id = "20260701T110000000000-stale000"
        orphan_id = "20260701T120000000000-orphan00"
        self._upsert_missing_row(stale_id)
        (self._history_dir() / f"{orphan_id}.jpg").write_bytes(preview_jpeg(80))

        self.assertTrue(self.registry.preview_history_index_needs_rebuild())
        status = self._run_rebuild()

        self.assertEqual(status["state"], "completed")
        items = self.registry.preview_history_store.list(self.core_id, self.node_id)
        self.assertEqual([item["id"] for item in items], [orphan_id])

    def test_restart_reuses_completed_nonempty_index_without_disk_scan_or_decode(self) -> None:
        image_id = "20260701T120000000000-reused00"
        (self._history_dir() / f"{image_id}.jpg").write_bytes(preview_jpeg(80))
        self.assertEqual(self._run_rebuild()["indexed_items"], 1)

        restarted = RemoteCoreRegistry(api.config)
        restarted.preview_dir = self.registry.preview_dir
        restarted.preview_history_store = PreviewHistoryStore(self.registry.preview_history_store.db_path)
        api.RemoteCommandAPI(restarted)
        with (
            patch.object(restarted, "_preview_history_node_dirs") as scan,
            patch("ldplayer2_core.remote_commands.cv2.imdecode") as decode,
            patch.object(api, "core_registry", restarted),
            patch.object(api, "preview_history_index_task", None),
        ):
            api._schedule_preview_history_index_rebuild()
            self.assertIsNone(api.preview_history_index_task)
            scan.assert_not_called()
            decode.assert_not_called()
        self.assertEqual(restarted.preview_history_index_status()["indexed_items"], 1)

    def test_completed_empty_index_rebuilds_after_historical_file_appears(self) -> None:
        self.assertEqual(self._run_rebuild()["indexed_items"], 0)
        self.assertFalse(self.registry.preview_history_index_needs_rebuild())

        image_id = "20260701T120000000000-orphan00"
        (self._history_dir() / f"{image_id}.jpg").write_bytes(preview_jpeg(80))
        self.assertTrue(self.registry.preview_history_index_needs_rebuild())
        self.assertEqual(self._run_rebuild()["indexed_items"], 1)

    def test_corrupt_half_written_jpeg_is_not_indexed(self) -> None:
        image_id = "20260701T120000000000-partial0"
        (self._history_dir() / f"{image_id}.jpg").write_bytes(b"\xff\xd8\xffpartial")

        status = self._run_rebuild()

        self.assertEqual(status["state"], "completed")
        self.assertEqual(self.registry.preview_history_store.count(), 0)

    def test_batched_rebuild_keeps_png_priority_and_falls_back_to_valid_same_id_jpeg(self) -> None:
        history_dir = self._history_dir()
        normal, legacy, event_png, damaged_png = ("a-normal", "b-legacy.event", "c-lossless.event", "d-damaged.event")
        jpeg, png = preview_jpeg(40), preview_png(70)
        candidates = {
            f"{normal}.jpg": jpeg, f"{normal}.png": png, f"{legacy}.jpg": jpeg,
            f"{event_png}.png": png, f"{event_png}.jpg": jpeg, f"{event_png}.thumb.jpg": jpeg,
            f"{damaged_png}.png": png[:32], f"{damaged_png}.jpg": jpeg,
        }
        for name, data in candidates.items():
            (history_dir / name).write_bytes(data)
        self.assertEqual(self.registry.preview_history_store.count(), 0)
        first = self.registry.rebuild_preview_history_index_batch(batch_size=1)
        self.assertEqual(first["cursor_image_id"], normal)
        self.registry._reset_preview_history_rebuild_session()
        completed = self._run_rebuild(batch_size=1)

        expected = {normal: ".jpg", legacy: ".jpg", event_png: ".png", damaged_png: ".jpg"}
        self.assertEqual(completed["indexed_items"], len(expected))
        rows = {item["id"]: item["filename"] for item in self.registry.preview_history_store.list(self.core_id, self.node_id)}
        self.assertEqual(rows, {image_id: f"{image_id}{ext}" for image_id, ext in expected.items()})
        for image_id, ext in expected.items():
            self.assertEqual(self.registry.preview_history_path(self.core_id, self.node_id, image_id), history_dir / f"{image_id}{ext}")

    def test_failed_sweep_does_not_commit_completed_rebuild_status(self) -> None:
        stale_id = "20260701T110000000000-stale000"
        self._upsert_missing_row(stale_id)

        def install_delete_guard(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TRIGGER block_preview_history_sweep
                BEFORE DELETE ON preview_history
                BEGIN
                    SELECT RAISE(ABORT, 'sweep blocked');
                END
                """
            )

        self.registry.preview_history_store._write("install preview history delete guard", install_delete_guard)

        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.rebuild_preview_history_index_batch(batch_size=10)

        status = self.registry.preview_history_index_status()
        self.assertEqual(status["state"], "running")
        self.assertEqual(self.registry.preview_history_store.count(), 1)

    def test_failed_batch_discards_uncommitted_scan_progress_before_retry(self) -> None:
        image_id = "20260701T120000000000-retry000"
        (self._history_dir() / f"{image_id}.jpg").write_bytes(preview_jpeg(80))

        with patch.object(
            self.registry.preview_history_store,
            "bulk_upsert",
            side_effect=sqlite3.OperationalError("index unavailable"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.registry.rebuild_preview_history_index_batch(batch_size=1)

        completed = self._run_rebuild(batch_size=1)

        self.assertEqual(completed["state"], "completed")
        items = self.registry.preview_history_store.list(self.core_id, self.node_id)
        self.assertEqual([item["id"] for item in items], [image_id])

    def test_resume_sweep_removes_file_deleted_after_prior_batch(self) -> None:
        history_dir = self._history_dir()
        image_ids = [
            "20260701T120000000000-first000",
            "20260701T120001000000-second00",
        ]
        paths = []
        for index, image_id in enumerate(image_ids):
            path = history_dir / f"{image_id}.jpg"
            path.write_bytes(preview_jpeg(60 + index))
            paths.append(path)

        first = self.registry.rebuild_preview_history_index_batch(batch_size=1)
        self.assertEqual(first["state"], "running")
        paths[0].unlink()

        resumed = RemoteCoreRegistry(api.config)
        resumed.preview_dir = self.registry.preview_dir
        resumed.preview_history_store = self.registry.preview_history_store
        for _ in range(10):
            completed = resumed.rebuild_preview_history_index_batch(batch_size=1)
            if completed["state"] == "completed":
                break
        else:
            self.fail("resumed preview history rebuild did not complete")

        items = resumed.preview_history_store.list(self.core_id, self.node_id)
        self.assertEqual([item["id"] for item in items], [image_ids[1]])

    def test_live_preview_written_after_scan_snapshot_survives_sweep(self) -> None:
        history_dir = self._history_dir()
        for index in range(2):
            image_id = f"20260701T12000{index}000000-existing{index}"
            (history_dir / f"{image_id}.jpg").write_bytes(preview_jpeg(60 + index))

        first = self.registry.rebuild_preview_history_index_batch(batch_size=1)
        self.assertEqual(first["state"], "running")

        live_path = self.registry._save_preview_history(
            self.core_id,
            self.node_id,
            preview_jpeg(90),
            datetime(2026, 7, 1, 12, 1, 0),
        )
        completed = self._run_rebuild(batch_size=1)

        self.assertEqual(completed["state"], "completed")
        item_ids = {
            item["id"]
            for item in self.registry.preview_history_store.list(self.core_id, self.node_id)
        }
        self.assertIn(live_path.stem, item_ids)
        self.assertEqual(len(item_ids), 3)

    def test_synchronous_rebuild_uses_global_mark_and_sweep(self) -> None:
        stale_id = "20260701T110000000000-stale000"
        orphan_id = "20260701T120000000000-orphan00"
        self._upsert_missing_row(stale_id)
        (self._history_dir() / f"{orphan_id}.jpg").write_bytes(preview_jpeg(80))

        rebuilt = self.registry.rebuild_preview_history_index_from_disk()

        self.assertEqual(rebuilt, 1)
        items = self.registry.preview_history_store.list(self.core_id, self.node_id)
        self.assertEqual([item["id"] for item in items], [orphan_id])


if __name__ == "__main__":
    unittest.main()
