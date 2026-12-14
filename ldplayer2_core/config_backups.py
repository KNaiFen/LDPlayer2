from __future__ import annotations

import base64
import binascii
from copy import deepcopy
from contextlib import contextmanager
import csv
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import threading
from typing import Any, Callable, Iterator, TypeVar
from uuid import uuid4

from .config import PROJECT_ROOT
from .config_recovery import atomic_write_bytes
from .logger import log
from .sqlite_helpers import SQLiteAccess


T = TypeVar("T")


def _is_windows() -> bool:
    return os.name == "nt"


class ConfigBackupStore:
    _REPAIR_MARKER_SUFFIX = ".repair"
    _RECOVERY_INDEX_NAME = "config_backups.recovered.sqlite3"
    _CURSOR_VERSION = 1
    DEFAULT_MAX_COUNT = 500
    DEFAULT_MAX_AGE_DAYS = 180
    DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024
    MAX_PAGE_LIMIT = 100
    _SYSTEM_SID = "S-1-5-18"
    _ADMINISTRATORS_SID = "S-1-5-32-544"

    def __init__(
        self,
        directory: str | Path,
        *,
        max_count: int = DEFAULT_MAX_COUNT,
        max_age_days: int = DEFAULT_MAX_AGE_DAYS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    ) -> None:
        path = Path(directory)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        self.directory = path
        self.max_count = self._positive_limit("max_count", max_count)
        self.max_age_days = self._positive_limit("max_age_days", max_age_days)
        self.max_total_bytes = self._positive_limit("max_total_bytes", max_total_bytes)
        self._lock = threading.RLock()
        self._windows_principal_sid: str | None = None
        self._prepare_directory()
        self._secure_existing_storage()
        self.index_path = self.directory / "config_backups.sqlite3"
        self._prepare_index_file()
        self._sqlite = SQLiteAccess(self.index_path, label="config_backup_index")
        self._init_index()
        self._index_existing_backups()
        self._secure_sqlite_files()

    def create(
        self,
        config: dict[str, Any],
        *,
        reason: str,
        changed_fields: list[str] | None = None,
        created_at: datetime | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            created = created_at or datetime.now()
            raw = deepcopy(config)
            payload = json.dumps(raw, ensure_ascii=False, sort_keys=True)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]
            slug = self._slug(reason)
            backup_id = f"{created.strftime('%Y%m%dT%H%M%S%f')}-{slug}-{digest}"
            entry = {
                "id": backup_id,
                "created_at": created.isoformat(),
                "reason": reason,
                "changed_fields": list(changed_fields or []),
                "config": raw,
            }
            path = self._path(backup_id)
            self._write_json_atomically(path, entry)
            metadata = self._metadata(entry, path)
            try:
                self._upsert_metadata(metadata)
            except Exception as error:
                self._mark_repair_needed(backup_id, error)
                return metadata
            self._clear_repair_marker(backup_id)
            self._apply_retention()
            return metadata

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            self._repair_metadata_index()

            def _list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
                return conn.execute(
                    """
                    SELECT id, created_at, reason, changed_fields, size
                    FROM config_backup_metadata
                    ORDER BY created_at DESC, id DESC
                    """
                ).fetchall()

            rows = self._read("list config backup metadata", _list)
            return [self._row_to_metadata(row) for row in rows]

    def list_page(self, *, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        page_limit = self._page_limit(limit)
        boundary = self._decode_cursor(cursor) if cursor is not None else None
        with self._lock:
            self._repair_metadata_index()

            def _list_page(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], int]:
                parameters: list[Any] = []
                where = ""
                if boundary is not None:
                    created_at, backup_id = boundary
                    where = "WHERE created_at < ? OR (created_at = ? AND id < ?)"
                    parameters.extend([created_at, created_at, backup_id])
                parameters.append(page_limit + 1)
                rows = conn.execute(
                    f"""
                    SELECT id, created_at, reason, changed_fields, size
                    FROM config_backup_metadata
                    {where}
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    parameters,
                ).fetchall()
                total_count = int(conn.execute("SELECT COUNT(*) FROM config_backup_metadata").fetchone()[0])
                return rows, total_count

            rows, total_count = self._read("page config backup metadata", _list_page)
        has_more = len(rows) > page_limit
        page_rows = rows[:page_limit]
        backups = [self._row_to_metadata(row) for row in page_rows]
        next_cursor = self._encode_cursor(page_rows[-1]) if has_more and page_rows else None
        return {
            "backups": backups,
            "limit": page_limit,
            "cursor": cursor,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "total_count": total_count,
        }

    def retention_policy(self) -> dict[str, int]:
        return {
            "max_count": self.max_count,
            "max_age_days": self.max_age_days,
            "max_total_bytes": self.max_total_bytes,
        }

    def load(self, backup_id: str) -> dict[str, Any]:
        path = self._path(backup_id)
        try:
            entry = self._read_json_file(path)
        except FileNotFoundError as error:
            raise KeyError(f"config backup not found: {backup_id}") from error
        except ValueError:
            raise
        except OSError:
            raise
        if not isinstance(entry, dict) or not isinstance(entry.get("config"), dict):
            raise ValueError(f"config backup is invalid: {backup_id}")
        if str(entry.get("id") or "") != backup_id:
            raise ValueError(f"config backup is invalid: {backup_id}")
        return entry

    def _prepare_directory(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            directory_stat = self.directory.lstat()
        except FileNotFoundError as error:
            raise OSError(f"config backup directory is unavailable: {self.directory}") from error
        if not stat.S_ISDIR(directory_stat.st_mode) or self._is_reparse_stat(directory_stat):
            raise ValueError("config backup directory must be a real directory")
        if not _is_windows():
            self._secure_posix_directory()

    def _prepare_index_file(self) -> None:
        recovery_selected = False
        while True:
            unsafe_artifacts = self._unsafe_index_artifacts()
            if not unsafe_artifacts:
                break
            unsafe_details = [
                {
                    "name": path.name,
                    "mode": oct(file_stat.st_mode),
                    "nlink": int(getattr(file_stat, "st_nlink", 1)),
                    "reparse": self._is_reparse_stat(file_stat),
                }
                for path, file_stat in unsafe_artifacts
            ]
            try:
                quarantined_paths = self._quarantine_index_artifacts()
            except OSError as error:
                if recovery_selected:
                    raise
                blocked_index_name = self.index_path.name
                self.index_path = self._select_recovery_index_path()
                recovery_selected = True
                error_code = getattr(error, "winerror", None)
                if error_code is None:
                    error_code = getattr(error, "errno", None)
                log.warning(
                    "unsafe config backup index could not be quarantined; "
                    "using recovery index "
                    f"unsafe={unsafe_details} "
                    f"blocked={blocked_index_name} "
                    f"recovery={self.index_path.name} "
                    f"error_type={type(error).__name__} "
                    f"error_code={error_code}"
                )
                continue
            else:
                log.warning(
                    "unsafe config backup index artifacts quarantined before rebuild "
                    f"unsafe={unsafe_details} "
                    f"quarantined={[path.name for path in quarantined_paths]}"
                )

        try:
            index_stat = self.index_path.lstat()
        except FileNotFoundError:
            flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
            descriptor = os.open(self.index_path, flags, 0o600)
            os.close(descriptor)
        else:
            if not self._is_safe_regular_stat(index_stat):
                raise ValueError("config backup index must be a regular file")
        for companion in self._sqlite_paths()[1:]:
            try:
                companion_stat = companion.lstat()
            except FileNotFoundError:
                continue
            if not self._is_safe_regular_stat(companion_stat):
                raise ValueError("config backup index companion must be a regular file")
        self._secure_regular_file(self.index_path, required=True)

    def _unsafe_index_artifacts(
        self,
        index_path: Path | None = None,
    ) -> list[tuple[Path, os.stat_result]]:
        unsafe_artifacts: list[tuple[Path, os.stat_result]] = []
        selected_index_path = self.index_path if index_path is None else index_path
        for path in self._sqlite_paths_for(selected_index_path):
            try:
                file_stat = path.lstat()
            except FileNotFoundError:
                continue
            if not self._is_safe_regular_stat(file_stat):
                unsafe_artifacts.append((path, file_stat))
        return unsafe_artifacts

    def _select_recovery_index_path(self) -> Path:
        preferred = self.directory / self._RECOVERY_INDEX_NAME
        if not self._unsafe_index_artifacts(preferred):
            return preferred
        suffix = f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}-{uuid4().hex[:8]}"
        return self.directory / f"config_backups.recovered-{suffix}.sqlite3"

    def _quarantine_index_artifacts(self) -> list[Path]:
        suffix = f"{datetime.now().strftime('%Y%m%dT%H%M%S%f')}-{uuid4().hex[:8]}"
        sources: list[Path] = []
        for source in (*self._sqlite_paths()[1:], self.index_path):
            try:
                source.lstat()
            except FileNotFoundError:
                continue
            sources.append(source)
        targets = {
            source: source.with_name(f"{source.name}.unsafe-{suffix}")
            for source in sources
        }
        moved: list[tuple[Path, Path]] = []
        try:
            for source in sources:
                target = targets[source]
                source.replace(target)
                moved.append((source, target))
        except Exception:
            for source, target in reversed(moved):
                try:
                    target.replace(source)
                except Exception as restore_error:  # pragma: no cover - best effort after filesystem failure
                    log.error(
                        "failed to restore config backup index artifact "
                        f"{source.name}: {restore_error}"
                    )
            raise
        return [target for _, target in moved]

    def _secure_existing_storage(self) -> None:
        if _is_windows():
            self._secure_windows_tree()
            return
        for path in self.directory.iterdir():
            try:
                file_stat = path.lstat()
            except FileNotFoundError:
                continue
            if self._is_safe_regular_stat(file_stat):
                self._secure_regular_file(path)

    def _secure_sqlite_files(self) -> None:
        for path in self._sqlite_paths():
            self._secure_regular_file(path)

    def _sqlite_paths(self) -> tuple[Path, Path, Path]:
        return self._sqlite_paths_for(self.index_path)

    @staticmethod
    def _sqlite_paths_for(index_path: Path) -> tuple[Path, Path, Path]:
        return (
            index_path,
            index_path.with_name(f"{index_path.name}-wal"),
            index_path.with_name(f"{index_path.name}-shm"),
        )

    def _secure_posix_directory(self) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.directory, flags)
        try:
            if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise ValueError("config backup directory must be a real directory")
            os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)

    def _secure_regular_file(self, path: Path, *, required: bool = False) -> bool:
        try:
            file_stat = path.lstat()
        except FileNotFoundError:
            if required:
                raise
            return False
        if not self._is_safe_regular_stat(file_stat):
            if required:
                raise ValueError(f"config backup storage path is not a regular file: {path.name}")
            return False
        if _is_windows():
            return self._secure_windows_path(path, required=required)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            if required:
                raise
            return False
        try:
            if not self._is_safe_regular_stat(os.fstat(descriptor)):
                if required:
                    raise ValueError(f"config backup storage path is not a regular file: {path.name}")
                return False
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        return True

    def _secure_windows_tree(self) -> None:
        principal_sid = self._current_windows_sid()
        if self._contains_unsafe_recursive_entry():
            self._secure_windows_directory(principal_sid)
            for path in self.directory.iterdir():
                self._secure_regular_file(path)
            return
        self._run_icacls([str(self.directory), "/reset", "/T", "/Q"])
        self._grant_windows_directory_tree(principal_sid, recursive=False)

    def _secure_windows_directory(self, principal_sid: str) -> None:
        self._run_icacls([str(self.directory), "/reset", "/Q"])
        self._grant_windows_directory_tree(principal_sid, recursive=False)

    def _grant_windows_directory_tree(self, principal_sid: str, *, recursive: bool = True) -> None:
        grants = [
            f"*{principal_sid}:(OI)(CI)F",
            f"*{self._SYSTEM_SID}:(OI)(CI)F",
            f"*{self._ADMINISTRATORS_SID}:(OI)(CI)F",
        ]
        arguments = [str(self.directory), "/inheritance:r", "/grant:r", *grants]
        if recursive:
            arguments.append("/T")
        arguments.append("/Q")
        self._run_icacls(arguments)

    def _secure_windows_path(self, path: Path, *, required: bool) -> bool:
        principal_sid = self._current_windows_sid()
        grants = [
            f"*{principal_sid}:F",
            f"*{self._SYSTEM_SID}:F",
            f"*{self._ADMINISTRATORS_SID}:F",
        ]
        try:
            self._run_icacls([str(path), "/reset", "/Q"])
            self._run_icacls([str(path), "/inheritance:r", "/grant:r", *grants, "/Q"])
        except (subprocess.CalledProcessError, FileNotFoundError):
            if not required:
                try:
                    path.lstat()
                except FileNotFoundError:
                    return False
            raise
        return True

    def _contains_unsafe_recursive_entry(self) -> bool:
        for path in self.directory.iterdir():
            try:
                file_stat = path.lstat()
            except FileNotFoundError:
                continue
            if not self._is_safe_regular_stat(file_stat):
                return True
        return False

    def _current_windows_sid(self) -> str:
        if self._windows_principal_sid is not None:
            return self._windows_principal_sid
        result = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            check=True,
            capture_output=True,
            text=True,
            shell=False,
        )
        rows = list(csv.reader(result.stdout.splitlines()))
        if len(rows) != 1 or len(rows[0]) < 2:
            raise RuntimeError("unable to determine the current Windows principal SID")
        sid = rows[0][1].strip()
        if not re.fullmatch(r"S-\d+(?:-\d+)+", sid, flags=re.IGNORECASE):
            raise RuntimeError("unable to determine the current Windows principal SID")
        self._windows_principal_sid = sid
        return sid

    @staticmethod
    def _run_icacls(arguments: list[str]) -> None:
        subprocess.run(
            ["icacls", *arguments],
            check=True,
            capture_output=True,
            text=True,
            shell=False,
        )

    @staticmethod
    def _is_regular_file(path: Path) -> bool:
        try:
            return ConfigBackupStore._is_safe_regular_stat(path.lstat())
        except FileNotFoundError:
            return False

    @staticmethod
    def _is_reparse_stat(file_stat: os.stat_result) -> bool:
        if stat.S_ISLNK(file_stat.st_mode):
            return True
        reparse_point_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse_point_flag and getattr(file_stat, "st_file_attributes", 0) & reparse_point_flag)

    @staticmethod
    def _is_safe_regular_stat(file_stat: os.stat_result) -> bool:
        return (
            stat.S_ISREG(file_stat.st_mode)
            and int(getattr(file_stat, "st_nlink", 1)) == 1
            and not ConfigBackupStore._is_reparse_stat(file_stat)
        )

    @staticmethod
    def _read_regular_bytes(path: Path) -> bytes:
        try:
            file_stat = path.lstat()
        except FileNotFoundError:
            raise
        if not ConfigBackupStore._is_safe_regular_stat(file_stat):
            raise ValueError(f"config backup is not a regular file: {path.stem}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            if not ConfigBackupStore._is_safe_regular_stat(os.fstat(descriptor)):
                raise ValueError(f"config backup is not a regular file: {path.stem}")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                return handle.read()
        finally:
            os.close(descriptor)

    @classmethod
    def _read_json_file(cls, path: Path) -> Any:
        return json.loads(cls._read_regular_bytes(path).decode("utf-8"))

    def _apply_retention(self) -> None:
        self._repair_metadata_index()

        def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute(
                """
                SELECT id, created_at, size
                FROM config_backup_metadata
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()

        rows = self._read("list config backup retention candidates", _rows)
        if not rows:
            return
        cutoff = datetime.now() - timedelta(days=self.max_age_days)
        kept_rows: list[sqlite3.Row] = []
        for index, row in enumerate(rows):
            created_at = self._parse_created_at(str(row["created_at"]))
            if index < self.max_count and created_at is not None and created_at >= cutoff:
                kept_rows.append(row)
        total_bytes = sum(max(0, int(row["size"] or 0)) for row in kept_rows)
        while len(kept_rows) > 1 and total_bytes > self.max_total_bytes:
            removed = kept_rows.pop()
            total_bytes -= max(0, int(removed["size"] or 0))
        kept_ids = {str(row["id"]) for row in kept_rows}
        deleted_ids = [str(row["id"]) for row in rows if str(row["id"]) not in kept_ids]
        if not deleted_ids:
            return
        for backup_id in deleted_ids:
            self._path(backup_id).unlink(missing_ok=True)
            self._repair_marker_path(backup_id).unlink(missing_ok=True)
        self._delete_metadata(deleted_ids)

    @staticmethod
    def _parse_created_at(value: str) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed

    @classmethod
    def _encode_cursor(cls, row: sqlite3.Row | dict[str, str]) -> str:
        payload = json.dumps(
            {
                "v": cls._CURSOR_VERSION,
                "created_at": str(row["created_at"]),
                "id": str(row["id"]),
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        return base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")

    @classmethod
    def _decode_cursor(cls, cursor: str) -> tuple[str, str]:
        if not cursor or len(cursor) > 512 or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
            raise ValueError("config backup cursor is invalid")
        padding = "=" * (-len(cursor) % 4)
        try:
            decoded = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
            payload = json.loads(decoded.decode("ascii"))
        except (binascii.Error, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("config backup cursor is invalid") from error
        if not isinstance(payload, dict) or set(payload) != {"v", "created_at", "id"}:
            raise ValueError("config backup cursor is invalid")
        created_at = payload.get("created_at")
        backup_id = payload.get("id")
        if payload.get("v") != cls._CURSOR_VERSION or not isinstance(created_at, str) or not isinstance(backup_id, str):
            raise ValueError("config backup cursor is invalid")
        if not created_at or len(created_at) > 128 or any(ord(character) < 32 for character in created_at):
            raise ValueError("config backup cursor is invalid")
        cls._validate_id(backup_id)
        canonical = cls._encode_cursor({"created_at": created_at, "id": backup_id})
        if cursor != canonical:
            raise ValueError("config backup cursor is invalid")
        return created_at, backup_id

    @classmethod
    def _page_limit(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= cls.MAX_PAGE_LIMIT:
            raise ValueError(f"config backup limit must be between 1 and {cls.MAX_PAGE_LIMIT}")
        return value

    @staticmethod
    def _positive_limit(name: str, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
        return value

    def _path(self, backup_id: str) -> Path:
        safe_id = self._validate_id(backup_id)
        return self.directory / f"{safe_id}.json"

    @staticmethod
    def _metadata(entry: dict[str, Any], path: Path) -> dict[str, Any]:
        changed_fields = entry.get("changed_fields") or []
        if not isinstance(changed_fields, list):
            changed_fields = []
        file_stat = path.lstat()
        if not ConfigBackupStore._is_safe_regular_stat(file_stat):
            raise ValueError(f"config backup is not a regular file: {path.stem}")
        return {
            "id": str(entry["id"]),
            "created_at": str(entry.get("created_at", "")),
            "reason": str(entry.get("reason", "")),
            "changed_fields": list(changed_fields),
            "size": file_stat.st_size,
        }

    def _init_index(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS config_backup_metadata (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    changed_fields TEXT NOT NULL DEFAULT '[]',
                    size INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_config_backup_metadata_created
                ON config_backup_metadata(created_at DESC, id DESC)
                """
            )
        self._write("init config backup index", _init)

    def _index_existing_backups(self) -> None:
        def _indexed_ids(conn: sqlite3.Connection) -> set[str]:
            return {
                str(row["id"])
                for row in conn.execute("SELECT id FROM config_backup_metadata").fetchall()
            }
        indexed_ids = self._read("list indexed config backups", _indexed_ids)
        pending = []
        for path in self.directory.glob("*.json"):
            if path.stem in indexed_ids or not self._is_regular_file(path):
                continue
            try:
                entry = self._read_json_file(path)
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                continue
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("id"), str)
                or not isinstance(entry.get("config"), dict)
                or str(entry["id"]) != path.stem
            ):
                continue
            try:
                self._validate_id(entry["id"])
            except ValueError:
                continue
            pending.append(self._metadata(entry, path))
        if pending:
            self._upsert_metadata_batch(pending)

    def _repair_metadata_index(self) -> None:
        stale_ids = self._stale_metadata_ids()
        if stale_ids:
            self._delete_metadata(stale_ids)
            for backup_id in stale_ids:
                self._clear_repair_marker(backup_id)
        for marker_path in self.directory.glob(f"*{self._REPAIR_MARKER_SUFFIX}"):
            if not self._is_regular_file(marker_path):
                continue
            try:
                backup_id = self._repair_marker_backup_id(marker_path)
            except ValueError:
                continue
            path = self._path(backup_id)
            if not self._is_regular_file(path):
                self._delete_metadata([backup_id])
                self._clear_repair_marker(backup_id)
                continue
            try:
                entry = self._read_json_file(path)
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(entry, dict) or str(entry.get("id") or "") != backup_id:
                continue
            try:
                self._upsert_metadata(self._metadata(entry, path))
            except Exception:
                continue
            self._clear_repair_marker(backup_id)

    def _stale_metadata_ids(self) -> list[str]:
        def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute("SELECT id FROM config_backup_metadata").fetchall()
        rows = self._read("list stale config backup metadata ids", _rows)
        stale_ids: list[str] = []
        for backup_id in (str(row["id"]) for row in rows):
            try:
                path = self._path(backup_id)
            except ValueError:
                stale_ids.append(backup_id)
                continue
            if not self._is_regular_file(path):
                stale_ids.append(backup_id)
        return stale_ids

    def _upsert_metadata(self, metadata: dict[str, Any]) -> None:
        self._upsert_metadata_batch([metadata])

    def _upsert_metadata_batch(self, entries: list[dict[str, Any]]) -> None:
        def _upsert(conn: sqlite3.Connection) -> None:
            indexed_at = datetime.now().isoformat()
            conn.executemany(
                """
                INSERT INTO config_backup_metadata (
                    id, created_at, reason, changed_fields, size, indexed_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    created_at = excluded.created_at,
                    reason = excluded.reason,
                    changed_fields = excluded.changed_fields,
                    size = excluded.size,
                    indexed_at = excluded.indexed_at
                """,
                [
                    (
                        metadata["id"],
                        metadata["created_at"],
                        metadata["reason"],
                        json.dumps(metadata["changed_fields"], ensure_ascii=False, sort_keys=True),
                        metadata["size"],
                        indexed_at,
                    )
                    for metadata in entries
                ],
            )
        self._write("upsert config backup metadata", _upsert)

    def _delete_metadata(self, backup_ids: list[str]) -> None:
        if not backup_ids:
            return
        def _delete(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "DELETE FROM config_backup_metadata WHERE id = ?",
                [(str(backup_id),) for backup_id in backup_ids],
            )
        self._write("delete config backup metadata", _delete)

    @staticmethod
    def _row_to_metadata(row: sqlite3.Row) -> dict[str, Any]:
        try:
            changed_fields = json.loads(str(row["changed_fields"] or "[]"))
        except json.JSONDecodeError:
            changed_fields = []
        if not isinstance(changed_fields, list):
            changed_fields = []
        return {
            "id": str(row["id"]),
            "created_at": str(row["created_at"]),
            "reason": str(row["reason"]),
            "changed_fields": changed_fields,
            "size": int(row["size"] or 0),
        }

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._sqlite.connect() as conn:
            yield conn

    def _read(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            return self._sqlite.run(operation, action=action, write=False)

    def _write(self, action: str, operation: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            return self._sqlite.run(operation, action=action, write=True)

    def _mark_repair_needed(self, backup_id: str, error: Exception | str) -> None:
        payload = {
            "id": str(backup_id),
            "marked_at": datetime.now().isoformat(),
            "error": str(error),
        }
        self._write_json_atomically(self._repair_marker_path(backup_id), payload)

    def _clear_repair_marker(self, backup_id: str) -> None:
        self._repair_marker_path(backup_id).unlink(missing_ok=True)

    def _repair_marker_path(self, backup_id: str) -> Path:
        safe_id = self._validate_id(backup_id)
        return self.directory / f"{safe_id}{self._REPAIR_MARKER_SUFFIX}"

    def _repair_marker_backup_id(self, marker_path: Path) -> str:
        name = marker_path.name
        if not name.endswith(self._REPAIR_MARKER_SUFFIX):
            raise ValueError("repair marker path is invalid")
        return self._validate_id(name[: -len(self._REPAIR_MARKER_SUFFIX)])

    def _write_json_atomically(self, path: Path, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        atomic_write_bytes(path, data)
        self._secure_regular_file(path, required=True)

    @staticmethod
    def _slug(value: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip())[:40].strip("_")
        return slug or "backup"

    @staticmethod
    def _validate_id(value: str) -> str:
        if not value or len(value) > 128 or value in {".", ".."}:
            raise ValueError("backup id is invalid")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            raise ValueError("backup id is invalid")
        return value
