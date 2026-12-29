from __future__ import annotations

import json
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from typing import Any

from backend import api
from tests import BACKEND_TEST_ISOLATION
from tests.backend_isolation import render_test_config
from ldplayer2_core import config_recovery
from ldplayer2_core.config import _parse_node_config, load_raw_config, parse_config
from ldplayer2_core.config_recovery import (
    ConfigRecoveryError,
    corrupt_config_path,
    last_good_config_path,
    load_json_config,
    serialize_json,
    write_json_with_last_good,
)


ROOT = Path(__file__).resolve().parents[1]


def valid_config_raw() -> dict[str, Any]:
    return render_test_config(BACKEND_TEST_ISOLATION.root)


def write_json(path: Path, raw: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_history_entry(
    directory: Path,
    name: str,
    raw: dict[str, Any],
    *,
    created_at: str,
) -> None:
    write_json(
        directory / f"{name}.json",
        {
            "id": name,
            "created_at": created_at,
            "reason": "test",
            "changed_fields": [],
            "config": raw,
        },
    )


def set_config_value(raw: dict[str, Any], path: tuple[str | int, ...], value: Any) -> None:
    target: Any = raw
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


class ConfigRecoveryTests(unittest.TestCase):
    def test_node_config_accepts_zero_and_rejects_invalid_node_id_boundaries(self) -> None:
        explicit = _parse_node_config({"node_id": 0, "name": "基础虚拟机"})
        self.assertEqual((explicit.node_id, explicit.name), (0, "基础虚拟机"))

        for raw in (
            {"node_id": 0},
            {"node_id": 0, "name": None},
            {"node_id": 0, "name": ""},
            {"id": 0},
            {"node_id": None, "id": 0},
        ):
            with self.subTest(raw=raw):
                node = _parse_node_config(raw)
                self.assertEqual((node.node_id, node.name), (0, "0"))

        for raw in (
            {"node_id": -1},
            {"node_id": True},
            {"id": True},
            {"node_id": 0, "id": 1},
            {"node_id": 0, "name": "   "},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                _parse_node_config(raw)

    def test_parse_config_rejects_invalid_console_and_required_sections(self) -> None:
        for key, value in (
            ("cors_origins", "http://localhost:5173"),
            ("cors_origins", [" "]),
            ("cors_origins", [123]),
            ("unknown_setting", True),
            ("preview_compression_mode", "server"),
        ):
            with self.subTest(key=key, value=value):
                raw = valid_config_raw()
                raw["console"][key] = value
                with self.assertRaisesRegex(ValueError, key):
                    parse_config(raw)

        for key in ("hash_list", "click_targets"):
            with self.subTest(missing=key):
                raw = valid_config_raw()
                del raw[key]
                with self.assertRaisesRegex(ValueError, key):
                    parse_config(raw)

    def test_parse_config_rejects_non_integer_values_in_coordinates(self) -> None:
        for value in (True, 3.0, 3.9, "3"):
            with self.subTest(value=value):
                raw = valid_config_raw()
                raw["click_targets"]["tili_gift"][0] = value
                with self.assertRaisesRegex(ValueError, r"click_targets\.tili_gift\[0\].*integer"):
                    parse_config(raw)

    def test_utf8_bom_primary_loads_at_startup_and_as_raw_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            valid_raw = valid_config_raw()
            primary.write_bytes(b"\xef\xbb\xbf" + serialize_json(valid_raw))

            result = api._load_backend_startup_config(
                primary,
                history_directory=root / "data" / "config_backups",
            )

            self.assertEqual(result.source, "primary")
            self.assertEqual(result.raw, valid_raw)
            self.assertEqual(load_raw_config(primary), valid_raw)

    def test_task_center_startup_auto_run_defaults_to_disabled(self) -> None:
        raw = valid_config_raw()
        raw["console"].pop("task_center_auto_run_on_backend_startup", None)  # type: ignore[index]

        parsed = parse_config(raw)

        self.assertFalse(parsed.console.task_center_auto_run_on_backend_startup)

    def test_invalid_json_recovers_from_last_good_and_preserves_corrupt_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            corrupt_bytes = b'{"console": '
            primary.write_bytes(corrupt_bytes)
            valid_raw = valid_config_raw()
            write_json(last_good_config_path(primary), valid_raw)

            result = load_json_config(primary, parse_config)

            self.assertEqual(result.source, "last-good")
            self.assertTrue(result.repaired)
            self.assertEqual(corrupt_config_path(primary).read_bytes(), corrupt_bytes)
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), valid_raw)
            self.assertEqual(primary.read_bytes(), last_good_config_path(primary).read_bytes())

    def test_semantically_invalid_primary_recovers_before_refreshing_last_good(self) -> None:
        invalid_raw = valid_config_raw()
        invalid_raw["console"]["preview_jpeg_quality"] = 0
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            invalid_bytes = serialize_json(invalid_raw)
            primary.write_bytes(invalid_bytes)
            last_good_raw = valid_config_raw()
            last_good_raw["console"]["preview_jpeg_quality"] = 91
            last_good_bytes = serialize_json(last_good_raw)
            last_good_config_path(primary).write_bytes(last_good_bytes)

            result = load_json_config(primary, parse_config)

            self.assertEqual(result.source, "last-good")
            self.assertTrue(result.repaired)
            self.assertEqual(result.value.console.preview_jpeg_quality, 91)
            self.assertEqual(corrupt_config_path(primary).read_bytes(), invalid_bytes)
            self.assertEqual(primary.read_bytes(), last_good_bytes)
            self.assertEqual(last_good_config_path(primary).read_bytes(), last_good_bytes)

    def test_parse_config_rejects_every_invalid_core_path(self) -> None:
        path_fields = tuple(valid_config_raw()["cores"][0]["paths"])
        for field in path_fields:
            for invalid_value in ("", 7):
                with self.subTest(field=field, invalid_value=invalid_value):
                    invalid_raw = valid_config_raw()
                    set_config_value(invalid_raw, ("cores", 0, "paths", field), invalid_value)
                    with self.assertRaises(ValueError):
                        parse_config(invalid_raw)

    def test_parse_config_rejects_global_setting_type_and_range_matrix(self) -> None:
        fields = ("fps", "audio", "fastplay", "cleanmode")
        for field in fields:
            for invalid_value in (True, "1", 1.0):
                with self.subTest(field=field, invalid_value=invalid_value):
                    invalid_raw = valid_config_raw()
                    set_config_value(invalid_raw, ("cores", 0, "global_settings", field), invalid_value)
                    with self.assertRaises(ValueError):
                        parse_config(invalid_raw)

        invalid_ranges = {
            "fps": (0,),
            "audio": (-1, 2),
            "fastplay": (-1, 2),
            "cleanmode": (-1, 2),
        }
        for field, invalid_values in invalid_ranges.items():
            for invalid_value in invalid_values:
                with self.subTest(field=field, invalid_value=invalid_value):
                    invalid_raw = valid_config_raw()
                    set_config_value(invalid_raw, ("cores", 0, "global_settings", field), invalid_value)
                    with self.assertRaises(ValueError):
                        parse_config(invalid_raw)

    def test_parse_config_rejects_runtime_type_and_range_matrix(self) -> None:
        minimums = {
            "max_running_nodes": 1,
            "screenshot_interval_seconds": 1,
            "loop_interval_seconds": 1,
            "idle_reset_sleep_seconds": 0,
            "adb_restart_sleep_seconds": 0,
            "patch_death_extra_minutes": 0,
            "cooldown_minutes": 0,
            "random_sleep_base_seconds": 0,
            "random_sleep_extra_seconds": 0,
            "min_screenshot_bytes": 0,
        }
        valid_runtime = valid_config_raw()["runtime"]
        for field, minimum in minimums.items():
            valid_value = valid_runtime[field]
            for invalid_value in (True, str(valid_value), float(valid_value), minimum - 1):
                with self.subTest(field=field, invalid_value=invalid_value):
                    invalid_raw = valid_config_raw()
                    set_config_value(invalid_raw, ("runtime", field), invalid_value)
                    with self.assertRaises(ValueError):
                        parse_config(invalid_raw)

    def test_parse_config_rejects_invalid_section_and_boolean_types(self) -> None:
        invalid_values = (
            (("console",), []),
            (("cores", 0, "paths"), []),
            (("cores", 0, "global_settings"), []),
            (("runtime",), []),
            (("console", "backend_auto_restart_enabled"), "false"),
            (("console", "core_auto_restart_enabled"), 0),
            (("console", "task_center_auto_run_on_backend_startup"), "true"),
        )
        for path, invalid_value in invalid_values:
            with self.subTest(path=path, invalid_value=invalid_value):
                invalid_raw = valid_config_raw()
                set_config_value(invalid_raw, path, invalid_value)
                with self.assertRaises(ValueError):
                    parse_config(invalid_raw)

        invalid_raw = valid_config_raw()
        invalid_raw["notifications"] = {"email": {"enabled": "false"}}
        with self.assertRaises(ValueError):
            parse_config(invalid_raw)

    def test_parse_config_rejects_bool_for_every_console_integer(self) -> None:
        fields = (
            "poll_interval_seconds",
            "screenshot_cache_seconds",
            "preview_jpeg_quality",
            "preview_large_max_edge",
            "preview_thumbnail_max_edge",
            "preview_thumbnail_jpeg_quality",
            "preview_live_max_edge",
            "preview_live_jpeg_quality",
            "preview_active_interval_seconds",
            "preview_inactive_interval_seconds",
            "preview_request_spacing_seconds",
            "preview_history_limit",
            "preview_event_retention_days",
            "timeline_event_retention_days",
            "auto_restart_debounce_seconds",
        )
        for field in fields:
            with self.subTest(field=field):
                invalid_raw = valid_config_raw()
                set_config_value(invalid_raw, ("console", field), True)
                with self.assertRaises(ValueError):
                    parse_config(invalid_raw)

    def test_valid_last_good_recovers_without_scanning_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            primary.write_text("{", encoding="utf-8")
            write_json(last_good_config_path(primary), valid_config_raw())

            with patch.object(config_recovery, "_load_history_candidates") as load_history:
                result = load_json_config(
                    primary,
                    parse_config,
                    history_directory=root / "data" / "config_backups",
                )

            self.assertEqual(result.source, "last-good")
            load_history.assert_not_called()

    def test_history_candidates_are_checked_newest_first_and_invalid_entries_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            history = root / "data" / "config_backups"
            primary.write_text("not-json", encoding="utf-8")

            oldest = valid_config_raw()
            oldest["console"]["preview_jpeg_quality"] = 81  # type: ignore[index]
            newest_valid = valid_config_raw()
            newest_valid["console"]["preview_jpeg_quality"] = 82  # type: ignore[index]
            invalid = valid_config_raw()
            invalid["console"]["preview_jpeg_quality"] = 0  # type: ignore[index]
            write_history_entry(history, "oldest", oldest, created_at="2026-01-01T00:00:00")
            write_history_entry(history, "newest-valid", newest_valid, created_at="2026-01-03T00:00:00")
            write_history_entry(history, "newest-invalid", invalid, created_at="2026-01-04T00:00:00")
            (history / "latest-corrupt.json").write_text("{", encoding="utf-8")

            validator = Mock(wraps=parse_config)
            result = load_json_config(primary, validator, history_directory=history)

            self.assertEqual([call.args[0] for call in validator.call_args_list], [invalid, newest_valid])

            self.assertEqual(result.source, "history")
            self.assertEqual(result.value.console.preview_jpeg_quality, 82)
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), newest_valid)

    def test_history_entry_with_reparse_attribute_is_never_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            history = Path(temp_dir)
            raw = valid_config_raw()
            write_history_entry(history, "safe", raw, created_at="2026-01-01T00:00:00")
            write_history_entry(history, "reparse", raw, created_at="2026-01-03T00:00:00")
            lstat = Path.lstat
            read_bytes = Path.read_bytes

            def mark_reparse(path):
                file_stat = lstat(path)
                if path.name == "reparse.json":
                    return SimpleNamespace(st_mode=file_stat.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return file_stat

            with (
                patch.object(Path, "lstat", autospec=True, side_effect=mark_reparse),
                patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes) as read,
            ):
                result = config_recovery._load_history_candidates(history, parse_config)

            self.assertEqual(result[1], raw)
            read.assert_called_once_with(history / "safe.json")

    def test_last_good_repair_primary_replace_failure_stops_before_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            history = root / "history"
            corrupt_bytes = b"not-json"
            primary.write_bytes(corrupt_bytes)
            selected = valid_config_raw()
            selected["console"]["preview_jpeg_quality"] = 88
            selected_bytes = serialize_json(selected)
            last_good_config_path(primary).write_bytes(selected_bytes)
            older = valid_config_raw()
            older["console"]["preview_jpeg_quality"] = 77
            write_history_entry(history, "older", older, created_at="2026-01-01T00:00:00")
            real_replace = config_recovery.os.replace
            replacement_targets: list[Path] = []

            def fail_primary_only(source: str | Path, destination: str | Path) -> None:
                target = Path(destination)
                replacement_targets.append(target)
                if target == primary:
                    raise PermissionError("primary replacement blocked")
                real_replace(source, destination)

            with (
                patch.object(config_recovery.os, "replace", side_effect=fail_primary_only),
                patch.object(config_recovery, "_load_history_candidates", wraps=config_recovery._load_history_candidates) as load_history,
                self.assertRaises(ConfigRecoveryError) as caught,
            ):
                load_json_config(primary, parse_config, history_directory=history)

            load_history.assert_not_called()
            self.assertEqual(caught.exception.attempted_sources, ("primary", "last-good"))
            self.assertEqual([warning.stage for warning in caught.exception.warnings], ["recovery_repair"])
            self.assertEqual(caught.exception.warnings[0].error_type, "PermissionError")
            self.assertEqual(primary.read_bytes(), corrupt_bytes)
            self.assertEqual(last_good_config_path(primary).read_bytes(), selected_bytes)
            self.assertEqual(replacement_targets.count(primary), 1)

    def test_history_repair_primary_replace_failure_keeps_newest_valid_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            history = root / "history"
            corrupt_bytes = b"not-json"
            primary.write_bytes(corrupt_bytes)
            last_good_config_path(primary).write_text("{", encoding="utf-8")
            older = valid_config_raw()
            older["console"]["preview_jpeg_quality"] = 77
            selected = valid_config_raw()
            selected["console"]["preview_jpeg_quality"] = 88
            write_history_entry(history, "older", older, created_at="2026-01-01T00:00:00")
            write_history_entry(history, "selected", selected, created_at="2026-01-02T00:00:00")
            real_replace = config_recovery.os.replace
            replacement_targets: list[Path] = []

            def fail_primary_only(source: str | Path, destination: str | Path) -> None:
                target = Path(destination)
                replacement_targets.append(target)
                if target == primary:
                    raise PermissionError("primary replacement blocked")
                real_replace(source, destination)

            with patch.object(config_recovery.os, "replace", side_effect=fail_primary_only):
                with self.assertRaises(ConfigRecoveryError) as caught:
                    load_json_config(primary, parse_config, history_directory=history)

            self.assertEqual(caught.exception.attempted_sources, ("primary", "last-good", "history"))
            self.assertEqual([warning.stage for warning in caught.exception.warnings], ["recovery_repair"])
            self.assertEqual(caught.exception.warnings[0].error_type, "PermissionError")
            self.assertEqual(primary.read_bytes(), corrupt_bytes)
            self.assertEqual(last_good_config_path(primary).read_bytes(), b"{")
            self.assertEqual(replacement_targets.count(primary), 1)

    def test_backend_startup_loader_uses_history_without_sqlite_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            history = root / "backups"
            primary.write_text("{", encoding="utf-8")
            recovered = valid_config_raw()
            recovered["console"]["preview_jpeg_quality"] = 77  # type: ignore[index]
            write_history_entry(history, "recovery", recovered, created_at="2026-02-01T00:00:00")

            result = api._load_backend_startup_config(primary, history_directory=history)

            self.assertEqual(result.source, "history")
            self.assertEqual(result.value.console.preview_jpeg_quality, 77)
            self.assertFalse((history / "config_backups.sqlite3").exists())

    def test_all_sources_invalid_raises_safe_error_without_generating_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = root / "config.json"
            history = root / "history"
            secret = "do-not-log-this-token"
            primary_raw = {"token": secret, "password": "do-not-log-this-password"}
            primary_bytes = json.dumps(primary_raw).encode("utf-8")
            primary.write_bytes(primary_bytes)
            write_json(last_good_config_path(primary), {"token": secret})
            write_history_entry(history, "invalid", {"token": secret}, created_at="2026-01-01T00:00:00")

            with self.assertRaises(ConfigRecoveryError) as caught:
                load_json_config(primary, parse_config, history_directory=history)

            message = str(caught.exception)
            self.assertIn("primary, last-good, history", message)
            self.assertNotIn(secret, message)
            self.assertNotIn("do-not-log-this-password", message)
            self.assertEqual(primary.read_bytes(), primary_bytes)

    def test_last_good_write_failure_leaves_primary_bytes_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            original = b"original-primary-bytes\n"
            primary.write_bytes(original)

            with patch.object(config_recovery, "atomic_write_bytes_if_changed", side_effect=OSError("backup failed")):
                with self.assertRaises(OSError):
                    write_json_with_last_good(valid_config_raw(), primary)

            self.assertEqual(primary.read_bytes(), original)

    def test_save_persists_last_good_before_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            writes: list[str] = []
            real_atomic_write = config_recovery.atomic_write_bytes

            def track_atomic_write(path: str | Path, data: bytes) -> None:
                writes.append(Path(path).name)
                real_atomic_write(path, data)

            with patch.object(config_recovery, "atomic_write_bytes", side_effect=track_atomic_write):
                write_json_with_last_good(valid_config_raw(), primary)

            self.assertEqual(writes, ["config.json.last-good", "config.json"])
            self.assertEqual(primary.read_bytes(), last_good_config_path(primary).read_bytes())

    def test_atomic_replace_failure_preserves_primary_and_cleans_random_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            original = b"original-primary-bytes\n"
            primary.write_bytes(original)

            with patch.object(config_recovery.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    config_recovery.atomic_write_bytes(primary, b"replacement-bytes\n")

            self.assertEqual(primary.read_bytes(), original)
            self.assertEqual(list(primary.parent.glob(f".{primary.name}.*.tmp")), [])

    def test_atomic_write_interrupt_preserves_primary_and_cleans_random_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "core_agent.json"
            original = b"original-primary-bytes\n"
            primary.write_bytes(original)

            with patch.object(config_recovery.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    config_recovery.atomic_write_bytes(primary, b"replacement-secret-bytes\n")

            self.assertEqual(primary.read_bytes(), original)
            self.assertEqual(list(primary.parent.glob(f".{primary.name}.*.tmp")), [])

    def test_atomic_config_temp_files_are_excluded_from_git_and_windows_sync(self) -> None:
        candidates = (
            ".config.json.random.tmp",
            ".config.json.last-good.random.tmp",
            ".config.json.corrupt.random.tmp",
            ".core_agent.json.random.tmp",
            ".core_agent.json.last-good.random.tmp",
            ".core_agent.json.corrupt.random.tmp",
        )
        result = subprocess.run(
            ["git", "check-ignore", "--stdin", "--no-index"],
            cwd=ROOT,
            input=("\n".join(candidates) + "\n").encode("ascii"),
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(result.stdout.decode("ascii").splitlines(), candidates)

        sync_script = (ROOT / "scripts" / "sync_project_from_network.bat").read_text(
            encoding="utf-8",
        )
        self.assertIn(".config.json.*.tmp", sync_script)
        self.assertIn(".core_agent.json.*.tmp", sync_script)

    def test_valid_primary_does_not_rewrite_identical_last_good(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            data = serialize_json(valid_config_raw())
            primary.write_bytes(data)
            last_good_config_path(primary).write_bytes(data)

            with patch.object(config_recovery, "atomic_write_bytes", wraps=config_recovery.atomic_write_bytes) as atomic_write:
                result = load_json_config(primary, parse_config)

            self.assertEqual(result.source, "primary")
            atomic_write.assert_not_called()

    def test_corrupt_backup_failure_does_not_block_last_good_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            primary.write_text("{", encoding="utf-8")
            valid_raw = valid_config_raw()
            write_json(last_good_config_path(primary), valid_raw)
            real_atomic_write = config_recovery.atomic_write_bytes

            def fail_corrupt_only(path: str | Path, data: bytes) -> None:
                if Path(path) == corrupt_config_path(primary):
                    raise PermissionError("blocked")
                real_atomic_write(path, data)

            with patch.object(config_recovery, "atomic_write_bytes", side_effect=fail_corrupt_only):
                result = load_json_config(primary, parse_config)

            self.assertEqual(result.source, "last-good")
            self.assertIn("corrupt_backup_write", [warning.stage for warning in result.warnings])
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), valid_raw)

    def test_last_good_refresh_failure_warns_without_blocking_valid_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            valid_raw = valid_config_raw()
            write_json(primary, valid_raw)

            with patch.object(config_recovery, "atomic_write_bytes_if_changed", side_effect=PermissionError("blocked")):
                result = load_json_config(primary, parse_config)

            self.assertEqual(result.source, "primary")
            self.assertEqual([warning.stage for warning in result.warnings], ["last_good_refresh"])
            self.assertEqual(json.loads(primary.read_text(encoding="utf-8")), valid_raw)

    def test_backend_recovery_event_payload_does_not_include_config_secrets(self) -> None:
        secret = "backend-recovery-secret-token"
        with tempfile.TemporaryDirectory() as temp_dir:
            primary = Path(temp_dir) / "config.json"
            invalid_raw = valid_config_raw()
            invalid_raw["cores"][0]["token"] = secret  # type: ignore[index]
            invalid_raw["console"]["preview_jpeg_quality"] = 0  # type: ignore[index]
            write_json(primary, invalid_raw)
            valid_raw = valid_config_raw()
            valid_raw["cores"][0]["token"] = secret  # type: ignore[index]
            write_json(last_good_config_path(primary), valid_raw)
            result = load_json_config(primary, parse_config)

            with patch.object(api, "_record_event") as record_event, patch.object(api.log, "warning"):
                api._record_backend_config_load_result(result)

        event_call = record_event.call_args.kwargs
        serialized = json.dumps(event_call, ensure_ascii=False)
        self.assertEqual(event_call["payload"]["source"], "last-good")
        self.assertNotIn(secret, serialized)
        self.assertNotIn("config", event_call["payload"])


if __name__ == "__main__":
    unittest.main()
