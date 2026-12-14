from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ldplayer2_core import config as config_module
from ldplayer2_core.config import parse_config
from tests import BACKEND_TEST_ISOLATION


ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = ROOT / "scripts" / "sync_project_from_network.bat"
SYNC_VALIDATOR = ROOT / "scripts" / "validate_sync_paths.py"


def _valid_config_raw() -> dict[str, object]:
    raw = json.loads(BACKEND_TEST_ISOLATION.config_path.read_text(encoding="utf-8"))
    console = raw["console"]
    assert isinstance(console, dict)
    console["metrics_db"] = "data/ldplayer2_metrics.sqlite3"
    console["frontend_dist"] = "frontend/dist"
    return raw


class ConsolePathSecurityTests(unittest.TestCase):
    def test_console_paths_are_canonicalized_inside_role_specific_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            relative_raw = _valid_config_raw()
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                relative_config = parse_config(relative_raw)

            self.assertEqual(
                Path(relative_config.console.metrics_db),
                project_root / "data" / "ldplayer2_metrics.sqlite3",
            )
            self.assertEqual(
                Path(relative_config.console.frontend_dist),
                project_root / "frontend" / "dist",
            )

            absolute_raw = _valid_config_raw()
            absolute_raw["console"]["metrics_db"] = str(project_root / "data" / "nested" / "metrics.db")
            absolute_raw["console"]["frontend_dist"] = str(project_root / "frontend" / "dist" / "release")
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                absolute_config = parse_config(absolute_raw)

            self.assertEqual(
                Path(absolute_config.console.metrics_db),
                project_root / "data" / "nested" / "metrics.db",
            )
            self.assertEqual(
                Path(absolute_config.console.frontend_dist),
                project_root / "frontend" / "dist" / "release",
            )

    def test_console_paths_reject_root_escape_parent_traversal_and_wrong_role_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            invalid_values = (
                ("metrics_db", str(Path(project_root.anchor))),
                ("metrics_db", str(project_root / "metrics.sqlite3")),
                ("metrics_db", "../metrics.sqlite3"),
                ("metrics_db", "data/../metrics.sqlite3"),
                ("metrics_db", "frontend/dist/metrics.sqlite3"),
                ("frontend_dist", str(Path(project_root.anchor))),
                ("frontend_dist", str(project_root / "frontend")),
                ("frontend_dist", "../dist"),
                ("frontend_dist", "frontend/dist/../../data"),
                ("frontend_dist", "data/frontend-dist"),
            )
            for field, value in invalid_values:
                with self.subTest(field=field, value=value):
                    raw = _valid_config_raw()
                    raw["console"][field] = value
                    with patch.object(config_module, "PROJECT_ROOT", project_root):
                        with self.assertRaises(ValueError):
                            parse_config(raw)

    def test_console_paths_reject_symlinked_allowed_root_and_nested_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            external = root / "external"
            external.mkdir()

            metrics_project = root / "metrics-project"
            metrics_project.mkdir()
            try:
                (metrics_project / "data").symlink_to(external, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"directory symlink is unavailable: {error}")
            raw = _valid_config_raw()
            with patch.object(config_module, "PROJECT_ROOT", metrics_project):
                with self.assertRaises(ValueError):
                    parse_config(raw)

            frontend_project = root / "frontend-project"
            (frontend_project / "data").mkdir(parents=True)
            (frontend_project / "frontend").mkdir(parents=True)
            (frontend_project / "frontend" / "dist").symlink_to(external, target_is_directory=True)
            raw = _valid_config_raw()
            with patch.object(config_module, "PROJECT_ROOT", frontend_project):
                with self.assertRaises(ValueError):
                    parse_config(raw)

            nested_project = root / "nested-project"
            (nested_project / "data").mkdir(parents=True)
            (nested_project / "frontend" / "dist").mkdir(parents=True)
            (nested_project / "data" / "linked").symlink_to(external, target_is_directory=True)
            raw = _valid_config_raw()
            raw["console"]["metrics_db"] = "data/linked/metrics.sqlite3"
            with patch.object(config_module, "PROJECT_ROOT", nested_project):
                with self.assertRaises(ValueError):
                    parse_config(raw)


class WindowsSyncPathSecurityTests(unittest.TestCase):
    def test_sync_script_defaults_to_copy_only_and_validates_before_writes(self) -> None:
        content = SYNC_SCRIPT.read_text(encoding="utf-8")

        self.assertIn('set "MIRROR_MODE=0"', content)
        self.assertIn('if /I "%~1"=="--mirror"', content)
        self.assertIn('set "COPY_MODE=/E"', content)
        self.assertIn('if "%MIRROR_MODE%"=="1" set "COPY_MODE=/MIR"', content)
        validator_call = content.index("validate_sync_paths.py")
        self.assertLess(validator_call, content.index('mkdir "%TARGET_FULL%"'))
        self.assertLess(validator_call, content.index('robocopy "%SOURCE_FULL%"'))

    def test_windows_path_validator_rejects_destructive_targets_and_overlap(self) -> None:
        self.assertTrue(SYNC_VALIDATOR.exists(), "Windows sync path validator is missing")
        spec = importlib.util.spec_from_file_location("validate_sync_paths", SYNC_VALIDATOR)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        environment = {
            "SystemDrive": "C:",
            "SystemRoot": "C:\\Windows",
            "ProgramFiles": "C:\\Program Files",
            "ProgramFiles(x86)": "C:\\Program Files (x86)",
            "ProgramData": "C:\\ProgramData",
            "USERPROFILE": "C:\\Users\\Operator",
            "PUBLIC": "C:\\Users\\Public",
        }
        source = r"\\server\share\LDPlayer2"
        invalid_targets = (
            "C:\\",
            "Z:\\",
            r"\\server\deployment",
            r"C:\Windows",
            "C:\\Windows. ",
            r"C:\Windows\Temp\LDPlayer2",
            r"C:\Program Files\LDPlayer2",
            r"C:\ProgramData\LDPlayer2",
            r"C:\Users",
            r"C:\Users\Operator",
            r"D:\Windows\LDPlayer2",
            r"D:\Program Files\LDPlayer2",
            r"D:\Program Files (x86)\LDPlayer2",
            r"D:\ProgramData\LDPlayer2",
            r"D:\Users",
            r"D:\System Volume Information\LDPlayer2",
            r"D:\$Recycle.Bin\LDPlayer2",
            r"D:\Game\..\Windows",
            r"relative\LDPlayer2",
            r"\\?\C:\Game\LDPlayer2",
        )
        with patch.object(module.os.path, "realpath", side_effect=lambda path: path):
            for target in invalid_targets:
                with self.subTest(target=target), self.assertRaises(module.SyncPathError):
                    module.validate_sync_paths(source, target, environment=environment)

            for invalid_source in ("C:\\", r"\\server\share"):
                with self.subTest(source=invalid_source), self.assertRaises(module.SyncPathError):
                    module.validate_sync_paths(invalid_source, r"D:\Game\LDPlyaer2", environment=environment)

            overlap_cases = (
                (r"D:\Game\LDPlayer2", r"D:\Game\LDPlayer2"),
                (r"D:\Game\LDPlayer2", r"D:\Game\LDPlayer2\deploy"),
                (r"D:\Game\LDPlayer2\source", r"D:\Game\LDPlayer2"),
            )
            for overlapping_source, target in overlap_cases:
                with self.subTest(source=overlapping_source, target=target), self.assertRaises(
                    module.SyncPathError
                ):
                    module.validate_sync_paths(overlapping_source, target, environment=environment)

            normalized_source, normalized_target = module.validate_sync_paths(
                source,
                r"D:\Game\LDPlyaer2",
                environment=environment,
            )
            self.assertEqual(normalized_source, source)
            self.assertEqual(normalized_target, r"D:\Game\LDPlyaer2")

            normalized_source, normalized_target = module.validate_sync_paths(
                r"D:\Game\LDPlyaer2",
                r"\\server\deployment\LDPlayer2",
                environment=environment,
            )
            self.assertEqual(normalized_source, r"D:\Game\LDPlyaer2")
            self.assertEqual(normalized_target, r"\\server\deployment\LDPlayer2")

    def test_windows_path_validator_resolves_protected_environment_aliases(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_sync_paths", SYNC_VALIDATOR)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        environment = {"ProgramData": r"D:\CORPDA~1"}

        def resolve_alias(path: str) -> str:
            if path == r"D:\CORPDA~1":
                return r"D:\CorporateData"
            return path

        with (
            patch.object(module.os, "name", "nt"),
            patch.object(module.os.path, "realpath", side_effect=resolve_alias),
            self.assertRaises(module.SyncPathError),
        ):
            module.validate_sync_paths(
                r"\\server\share\LDPlayer2",
                r"D:\CorporateData\LDPlayer2",
                environment=environment,
            )

    @unittest.skipUnless(os.name == "nt", "Windows realpath requires a Windows host")
    def test_windows_path_validator_accepts_separate_local_directories(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_sync_paths", SYNC_VALIDATOR)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir).resolve()
            source, target = base / "source", base / "target"
            source.mkdir()
            target.mkdir()
            self.assertEqual(module.validate_sync_paths(str(source), str(target)), (str(source), str(target)))


if __name__ == "__main__":
    unittest.main()
