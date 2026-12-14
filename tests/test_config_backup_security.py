from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config_backups import ConfigBackupStore
from tests.helpers import auth_headers


def backup_payload(label: str, *, size: int = 0) -> dict[str, object]:
    return {"label": label, "content": "x" * size}


def write_legacy_backup(directory: Path, backup_id: str, created_at: datetime) -> Path:
    path = directory / f"{backup_id}.json"
    path.write_text(
        (
            "{\n"
            f'  "id": "{backup_id}",\n'
            f'  "created_at": "{created_at.isoformat()}",\n'
            '  "reason": "legacy",\n'
            '  "changed_fields": [],\n'
            '  "config": {"label": "legacy"}\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    return path


@unittest.skipIf(os.name == "nt", "POSIX mode checks are not applicable on Windows")
class ConfigBackupPosixSecurityTests(unittest.TestCase):
    def test_store_migrates_wide_permissions_without_deleting_existing_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir) / "config_backups"
            directory.mkdir()
            directory.chmod(0o777)
            first = write_legacy_backup(
                directory,
                "20260101T000000000000-legacy-11111111",
                datetime(2026, 1, 1),
            )
            second = write_legacy_backup(
                directory,
                "20260102T000000000000-legacy-22222222",
                datetime(2026, 1, 2),
            )
            first.chmod(0o666)
            second.chmod(0o664)
            original_bytes = {path.name: path.read_bytes() for path in (first, second)}

            store = ConfigBackupStore(
                directory,
                max_count=1,
                max_age_days=1,
                max_total_bytes=1,
            )

            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(second.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(store.index_path.stat().st_mode), 0o600)
            self.assertEqual({path.name: path.read_bytes() for path in (first, second)}, original_bytes)
            self.assertEqual(len(store.list()), 2)

    def test_created_backup_and_repair_marker_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            created = store.create(backup_payload("created"), reason="settings_saved")
            backup_path = store._path(created["id"])

            with patch.object(
                store,
                "_upsert_metadata",
                side_effect=sqlite3.OperationalError("index unavailable"),
            ):
                pending = store.create(backup_payload("pending"), reason="settings_saved")
            marker_path = store._repair_marker_path(pending["id"])

            self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(marker_path.stat().st_mode), 0o600)

    def test_symlinked_backup_is_not_followed_or_chmodded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            directory.mkdir()
            outside = write_legacy_backup(
                root,
                "outside",
                datetime(2026, 1, 1),
            )
            outside.chmod(0o666)
            linked = directory / "linked.json"
            linked.symlink_to(outside)

            store = ConfigBackupStore(directory)

            self.assertTrue(linked.is_symlink())
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o666)
            with self.assertRaises(ValueError):
                store.load("linked")

    def test_hardlinked_backup_is_not_read_or_chmodded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            directory.mkdir()
            outside = write_legacy_backup(
                root,
                "outside",
                datetime(2026, 1, 1),
            )
            outside.chmod(0o666)
            os.link(outside, directory / "linked.json")

            store = ConfigBackupStore(directory)

            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o666)
            with self.assertRaises(ValueError):
                store.load("linked")


class ConfigBackupIndexRecoveryTests(unittest.TestCase):
    def test_backup_list_exposes_metadata_and_load_restores_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            raw = backup_payload("saved configuration")
            created = store.create(raw, reason="settings_saved", changed_fields=["runtime.max_running_nodes"])
            metadata, = store.list_page()["backups"]
            loaded = store.load(created["id"])

        self.assertEqual(metadata["id"], created["id"])
        self.assertNotIn("config", metadata)
        self.assertEqual(loaded["config"], raw)
        self.assertEqual(loaded["reason"], "settings_saved")

    def test_backup_list_reads_the_index_without_opening_backup_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            created = store.create(backup_payload("indexed"), reason="settings_saved")
            with (
                patch.object(ConfigBackupStore, "_read_json_file", side_effect=AssertionError("listing read backup JSON")),
                patch.object(ConfigBackupStore, "_read_regular_bytes", side_effect=AssertionError("listing read backup bytes")),
            ):
                metadata, = store.list_page()["backups"]

        self.assertEqual(metadata["id"], created["id"])
        self.assertNotIn("config", metadata)

    def test_backup_list_drops_stale_metadata_for_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            created = store.create(backup_payload("missing"), reason="settings_saved")
            store._path(created["id"]).unlink()

            page = store.list_page()

        self.assertEqual(page["backups"], [])
        self.assertEqual(page["total_count"], 0)

    def test_directory_at_index_path_is_quarantined_and_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir) / "config_backups"
            directory.mkdir()
            backup_id = "20260101T000000000000-legacy-11111111"
            write_legacy_backup(directory, backup_id, datetime(2026, 1, 1))
            index_path = directory / "config_backups.sqlite3"
            index_path.mkdir()
            (index_path / "sentinel.txt").write_text("keep", encoding="utf-8")

            store = ConfigBackupStore(directory)

            quarantined = list(directory.glob(f"{index_path.name}.unsafe-*"))
            self.assertEqual(len(quarantined), 1)
            self.assertTrue(quarantined[0].is_dir())
            self.assertEqual((quarantined[0] / "sentinel.txt").read_text(encoding="utf-8"), "keep")
            self.assertTrue(store.index_path.is_file())
            self.assertEqual([entry["id"] for entry in store.list()], [backup_id])

    def test_symlinked_index_is_quarantined_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            directory.mkdir()
            outside = root / "outside.sqlite3"
            outside_bytes = b"do not modify"
            outside.write_bytes(outside_bytes)
            index_path = directory / "config_backups.sqlite3"
            try:
                index_path.symlink_to(outside)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")

            store = ConfigBackupStore(directory)

            quarantined = list(directory.glob(f"{index_path.name}.unsafe-*"))
            self.assertEqual(len(quarantined), 1)
            self.assertTrue(quarantined[0].is_symlink())
            self.assertEqual(outside.read_bytes(), outside_bytes)
            self.assertTrue(store.index_path.is_file())
            self.assertEqual(store.list(), [])

    def test_hardlinked_index_is_quarantined_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            directory.mkdir()
            outside = root / "outside.sqlite3"
            outside_bytes = b"do not modify"
            outside.write_bytes(outside_bytes)
            index_path = directory / "config_backups.sqlite3"
            os.link(outside, index_path)

            store = ConfigBackupStore(directory)

            quarantined = list(directory.glob(f"{index_path.name}.unsafe-*"))
            self.assertEqual(len(quarantined), 1)
            self.assertEqual(quarantined[0].read_bytes(), outside_bytes)
            self.assertEqual(outside.read_bytes(), outside_bytes)
            self.assertTrue(store.index_path.is_file())
            self.assertEqual(store.index_path.stat().st_nlink, 1)
            self.assertEqual(store.list(), [])

    def test_unsafe_companion_quarantines_index_family_before_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            store = ConfigBackupStore(directory)
            created = store.create(backup_payload("existing"), reason="settings_saved")
            outside = root / "outside-wal"
            outside_bytes = b"do not modify"
            outside.write_bytes(outside_bytes)
            wal_path = Path(f"{store.index_path}-wal")
            try:
                wal_path.symlink_to(outside)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")

            rebuilt = ConfigBackupStore(directory)

            quarantined_index = list(directory.glob(f"{store.index_path.name}.unsafe-*"))
            quarantined_wal = list(directory.glob(f"{wal_path.name}.unsafe-*"))
            self.assertEqual(len(quarantined_index), 1)
            self.assertEqual(len(quarantined_wal), 1)
            self.assertTrue(quarantined_wal[0].is_symlink())
            self.assertEqual(outside.read_bytes(), outside_bytes)
            self.assertEqual([entry["id"] for entry in rebuilt.list()], [created["id"]])

    def test_permission_denied_quarantine_uses_stable_recovery_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir) / "config_backups"
            directory.mkdir()
            backup_id = "20260101T000000000000-legacy-11111111"
            write_legacy_backup(directory, backup_id, datetime(2026, 1, 1))
            blocked_index = directory / "config_backups.sqlite3"
            blocked_index.mkdir()
            sentinel = blocked_index / "sentinel.txt"
            sentinel.write_text("keep", encoding="utf-8")
            original_replace = Path.replace

            def deny_blocked_index(source: Path, target: Path) -> Path:
                if source == blocked_index:
                    error = PermissionError(13, "permission denied", str(source))
                    error.winerror = 5  # type: ignore[attr-defined]
                    raise error
                return original_replace(source, target)

            with patch.object(Path, "replace", autospec=True, side_effect=deny_blocked_index):
                first = ConfigBackupStore(directory)
                second = ConfigBackupStore(directory)

            recovery_index = directory / "config_backups.recovered.sqlite3"
            self.assertEqual(first.index_path, recovery_index)
            self.assertEqual(second.index_path, recovery_index)
            self.assertTrue(recovery_index.is_file())
            self.assertTrue(blocked_index.is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertEqual(list(directory.glob(f"{blocked_index.name}.unsafe-*")), [])
            self.assertEqual([entry["id"] for entry in second.list()], [backup_id])


class ConfigBackupAtomicWriteTests(unittest.TestCase):
    def test_failed_atomic_replace_leaves_no_partial_backup_or_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")

            with patch("ldplayer2_core.config_recovery.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    store.create(backup_payload("failed"), reason="settings_saved")

            self.assertEqual(list(store.directory.glob("*.json")), [])
            self.assertEqual(list(store.directory.glob("*.tmp")), [])


class ConfigBackupRetentionTests(unittest.TestCase):
    def test_index_failure_preserves_backups_and_list_repairs_missing_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=1,
                max_age_days=1,
                max_total_bytes=1,
            )
            existing = store.create(backup_payload("existing"), reason="settings_saved")

            with patch.object(
                store,
                "_upsert_metadata",
                side_effect=sqlite3.OperationalError("index unavailable"),
            ):
                pending = store.create(backup_payload("pending"), reason="settings_saved")

            self.assertTrue(store._path(existing["id"]).exists())
            self.assertTrue(store._path(pending["id"]).exists())
            repair_marker = store._repair_marker_path(pending["id"])
            self.assertTrue(repair_marker.exists())
            page = store.list_page()

            self.assertEqual([item["id"] for item in page["backups"]], [pending["id"], existing["id"]])
            self.assertNotIn("config", page["backups"][0])
            self.assertFalse(repair_marker.exists())

    def test_count_retention_keeps_only_newest_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=2,
                max_age_days=3650,
                max_total_bytes=10_000_000,
            )
            start = datetime.now() - timedelta(minutes=3)
            created = [
                store.create(backup_payload(str(offset)), reason="settings_saved", created_at=start + timedelta(minutes=offset))
                for offset in range(3)
            ]

            listed = store.list()
            self.assertEqual([item["id"] for item in listed], [created[2]["id"], created[1]["id"]])
            self.assertFalse(store._path(created[0]["id"]).exists())

    def test_age_retention_runs_after_a_new_backup_but_not_during_migration(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir) / "config_backups"
            directory.mkdir()
            legacy_id = "20250101T000000000000-legacy-11111111"
            legacy_path = write_legacy_backup(directory, legacy_id, datetime.now() - timedelta(days=30))
            store = ConfigBackupStore(
                directory,
                max_count=100,
                max_age_days=7,
                max_total_bytes=10_000_000,
            )

            self.assertTrue(legacy_path.exists())
            current = store.create(backup_payload("current"), reason="settings_saved")

            self.assertFalse(legacy_path.exists())
            self.assertEqual([item["id"] for item in store.list()], [current["id"]])

    def test_total_byte_retention_keeps_the_newest_backup_when_it_alone_exceeds_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=100,
                max_age_days=3650,
                max_total_bytes=100,
            )
            first = store.create(backup_payload("first", size=2_000), reason="settings_saved")
            second = store.create(backup_payload("second", size=2_000), reason="settings_saved")

            self.assertFalse(store._path(first["id"]).exists())
            self.assertTrue(store._path(second["id"]).exists())
            self.assertEqual([item["id"] for item in store.list()], [second["id"]])

    def test_retention_policy_is_reported_without_filesystem_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=12,
                max_age_days=34,
                max_total_bytes=56,
            )

            self.assertEqual(
                store.retention_policy(),
                {"max_count": 12, "max_age_days": 34, "max_total_bytes": 56},
            )


class ConfigBackupPaginationTests(unittest.TestCase):
    def test_legacy_backups_are_indexed_together_and_listed_without_acl_updates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            start = datetime.now()
            for offset in range(3):
                write_legacy_backup(store.directory, f"legacy-{offset}", start + timedelta(seconds=offset))

            with (
                patch.object(store, "_write", wraps=store._write) as write,
                patch.object(store, "_secure_sqlite_files") as secure,
            ):
                store._index_existing_backups()
                page = store.list_page()

            write.assert_called_once()
            secure.assert_not_called()
            self.assertEqual([item["id"] for item in page["backups"]], ["legacy-2", "legacy-1", "legacy-0"])

    def test_store_uses_stable_keyset_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=100,
                max_age_days=3650,
                max_total_bytes=10_000_000,
            )
            start = datetime.now() - timedelta(minutes=5)
            created_ids = [
                store.create(backup_payload(str(offset)), reason="settings_saved", created_at=start + timedelta(minutes=offset))["id"]
                for offset in range(5)
            ]

            first = store.list_page(limit=2)
            second = store.list_page(limit=2, cursor=first["next_cursor"])
            third = store.list_page(limit=2, cursor=second["next_cursor"])

            self.assertEqual([item["id"] for item in first["backups"]], list(reversed(created_ids))[:2])
            self.assertEqual(len(second["backups"]), 2)
            self.assertEqual(len(third["backups"]), 1)
            self.assertTrue(first["has_more"])
            self.assertFalse(third["has_more"])
            self.assertEqual(first["total_count"], 5)
            all_ids = [item["id"] for page in (first, second, third) for item in page["backups"]]
            self.assertEqual(all_ids, list(reversed(created_ids)))
            with self.assertRaises(ValueError):
                store.list_page(limit=2, cursor="not-a-valid-cursor")

    def test_http_backup_list_is_bounded_and_rejects_invalid_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(
                Path(temp_dir) / "config_backups",
                max_count=100,
                max_age_days=3650,
                max_total_bytes=10_000_000,
            )
            start = datetime.now() - timedelta(minutes=3)
            for offset in range(3):
                store.create(
                    backup_payload(str(offset)),
                    reason="settings_saved",
                    created_at=start + timedelta(minutes=offset),
                )

            with patch.object(api, "config_backups", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    first = client.get(
                        "/settings/config/backups",
                        params={"limit": 2},
                        headers=headers,
                    )
                    invalid = client.get(
                        "/settings/config/backups",
                        params={"cursor": "not-a-valid-cursor"},
                        headers=headers,
                    )

            self.assertEqual(first.status_code, 200, first.text)
            body = first.json()
            self.assertEqual(len(body["backups"]), 2)
            self.assertTrue(body["has_more"])
            self.assertIsNotNone(body["next_cursor"])
            self.assertEqual(body["total_count"], 3)
            self.assertEqual(body["retention"], store.retention_policy())
            self.assertNotIn(str(store.directory), first.text)
            self.assertEqual(invalid.status_code, 422, invalid.text)


class ConfigBackupWindowsAclContractTests(unittest.TestCase):
    def test_windows_acl_ignores_disappearing_optional_wal_but_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ConfigBackupStore(Path(temp_dir) / "config_backups")
            _, wal, _ = store._sqlite_paths()
            store._windows_principal_sid = "S-1-5-21-1000"

            def fail_icacls(arguments):
                if Path(arguments[0]) == wal:
                    wal.unlink()
                raise subprocess.CalledProcessError(1, arguments)

            with (
                patch("ldplayer2_core.config_backups._is_windows", return_value=True),
                patch.object(store, "_run_icacls", side_effect=fail_icacls),
            ):
                wal.touch()
                self.assertFalse(store._secure_regular_file(wal))
                wal.touch()
                with self.assertRaises(subprocess.CalledProcessError):
                    store._secure_regular_file(wal, required=True)
                with self.assertRaises(subprocess.CalledProcessError):
                    store._secure_regular_file(store.index_path)

    def test_windows_acl_removes_inheritance_and_grants_only_control_principals(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(command)
            if command[0].lower() == "whoami":
                return subprocess.CompletedProcess(command, 0, '"HOST\\runner","S-1-5-21-1000"\n', "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch("ldplayer2_core.config_backups._is_windows", return_value=True, create=True),
                patch("ldplayer2_core.config_backups.subprocess.run", side_effect=fake_run),
            ):
                ConfigBackupStore(Path(temp_dir) / "config_backups")

        icacls_calls = [command for command in calls if command[0].lower() == "icacls"]
        self.assertTrue(icacls_calls)
        flattened = " ".join(part for command in icacls_calls for part in command)
        self.assertIn("/inheritance:r", flattened)
        self.assertIn("*S-1-5-21-1000", flattened)
        self.assertIn("*S-1-5-18", flattened)
        self.assertIn("*S-1-5-32-544", flattened)
        self.assertTrue(any("/reset" in command and "/T" in command for command in icacls_calls))
        self.assertFalse(
            any("/grant:r" in command and "/T" in command for command in icacls_calls),
            "directory (OI)(CI) grants must not use /T or existing leaf files lose all ACEs on Windows",
        )

    def test_windows_acl_does_not_recursively_follow_a_backup_symlink(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(command)
            if command[0].lower() == "whoami":
                return subprocess.CompletedProcess(command, 0, '"HOST\\runner","S-1-5-21-1000"\n', "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            directory = root / "config_backups"
            directory.mkdir()
            outside = write_legacy_backup(root, "outside", datetime(2026, 1, 1))
            try:
                (directory / "linked.json").symlink_to(outside)
            except OSError as error:
                self.skipTest(f"file symlink is unavailable: {error}")
            with (
                patch("ldplayer2_core.config_backups._is_windows", return_value=True, create=True),
                patch("ldplayer2_core.config_backups.subprocess.run", side_effect=fake_run),
            ):
                ConfigBackupStore(directory)

        icacls_calls = [command for command in calls if command[0].lower() == "icacls"]
        self.assertFalse(any("/T" in command for command in icacls_calls))
        self.assertFalse(any(str(outside) in command for command in icacls_calls))


if __name__ == "__main__":
    unittest.main()
