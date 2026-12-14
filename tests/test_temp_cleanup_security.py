from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import ldplayer2_core
from ldplayer2_core.config import EmulatorPaths, GlobalSettings, Mode
from ldplayer2_core.node import EmulatorNode
import ldplayer2_core.task_center as task_center_module
from ldplayer2_core.temp_cleanup import UnsafeTempCleanupError
import run_core_agent


MARKER_NAME = ".ldplayer2-managed-temp"
MARKER_CONTENT = {
    "temp_folder": "ldplayer2-managed-temp:v1:temp_folder\n",
    "temp_screenshots": "ldplayer2-managed-temp:v1:temp_screenshots\n",
}
from tests.helpers import fast_node_sleep


def _mark(directory: Path, role: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / MARKER_NAME
    marker.write_text(MARKER_CONTENT[role], encoding="ascii")
    return marker


def _commands(temp_folder: Path, temp_screenshots: Path) -> ldplayer2_core.LDPlayerCommandAPI:
    paths = EmulatorPaths(
        dnconsole="dnconsole.exe",
        ldconsole="ldconsole.exe",
        ldexe="ld.exe",
        adb="adb.exe",
        temp_folder=str(temp_folder),
        output_folder=str(temp_folder.parent / "output"),
        temp_screenshots=str(temp_screenshots),
    )
    global_settings = GlobalSettings(fps=25, audio=1, fastplay=1, cleanmode=1)
    config = SimpleNamespace(
        paths=paths,
        global_settings=global_settings,
        hash_list={},
        click_targets={},
    )
    return ldplayer2_core.LDPlayerCommandAPI(
        paths=paths,
        global_settings=global_settings,
        config=config,
    )


class CleanupFailingCommands:
    def __init__(self, temp_folder: Path) -> None:
        self.paths = SimpleNamespace(temp_folder=str(temp_folder))
        self.calls: list[str] = []

    async def quit(self, _index: int, core_id: str | None = None) -> None:
        self.calls.append(f"quit:{core_id}")

    async def reboot(self, _index: int, core_id: str | None = None) -> None:
        self.calls.append(f"reboot:{core_id}")

    async def delete_number_temp_files(
        self,
        _target_number: str,
        core_id: str | None = None,
    ) -> None:
        self.calls.append(f"cleanup:{core_id}")
        raise UnsafeTempCleanupError("synthetic refusal")


class TempCleanupSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_filesystem_root_is_rejected_before_delete_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            shared = Path(temp_dir) / "Temp_Screenshots"
            _mark(shared, "temp_screenshots")
            commands = _commands(Path(os.path.abspath(os.sep)), shared)
            with (
                patch(
                    "ldplayer2_core.command_api.async_listdir",
                    new=AsyncMock(return_value=["1_capture.png"]),
                ),
                patch(
                    "ldplayer2_core.command_api.async_remove_file",
                    new=AsyncMock(),
                ) as remove_file,
            ):
                with self.assertRaises(UnsafeTempCleanupError):
                    await commands.delete_all_temp_files()
            remove_file.assert_not_awaited()

    async def test_shared_directory_name_is_rejected_before_any_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Pictures"
            _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            host_capture = temp_folder / "1_capture.png"
            shared_capture = shared / "1_capture.png"
            host_capture.write_bytes(b"host")
            shared_capture.write_bytes(b"shared")

            with self.assertRaises(UnsafeTempCleanupError):
                await _commands(temp_folder, shared).delete_all_temp_files()

            self.assertTrue(host_capture.exists())
            self.assertTrue(shared_capture.exists())

    async def test_parent_traversal_is_rejected_even_when_it_resolves_to_marked_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            capture = temp_folder / "1_capture.png"
            capture.write_bytes(b"capture")
            (root / "nested").mkdir()
            traversing_path = root / "nested" / ".." / "Temp"

            with self.assertRaises(UnsafeTempCleanupError):
                await _commands(traversing_path, shared).delete_all_temp_files()

            self.assertTrue(capture.exists())

    async def test_symlink_root_is_rejected_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target"
            shared = root / "Temp_Screenshots"
            _mark(target, "temp_folder")
            _mark(shared, "temp_screenshots")
            capture = target / "1_capture.png"
            capture.write_bytes(b"capture")
            symlink_root = root / "Temp"
            try:
                symlink_root.symlink_to(target, target_is_directory=True)
            except OSError as error:
                if error.errno == errno.EPERM or getattr(error, "winerror", None) == 1314:
                    self.skipTest(f"directory symlink permission is unavailable: {error}")
                raise

            with self.assertRaises(UnsafeTempCleanupError):
                await _commands(symlink_root, shared).delete_all_temp_files()

            self.assertTrue(capture.exists())
            self.assertTrue((target / MARKER_NAME).exists())

    async def test_missing_marker_refuses_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            temp_folder.mkdir()
            shared.mkdir()
            capture = temp_folder / "1_capture.png"
            capture.write_bytes(b"capture")

            with self.assertRaises(UnsafeTempCleanupError):
                await _commands(temp_folder, shared).delete_all_temp_files()

            self.assertTrue(capture.exists())

    async def test_cleanup_deletes_only_allowed_regular_screenshot_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            host_marker = _mark(temp_folder, "temp_folder")
            shared_marker = _mark(shared, "temp_screenshots")
            host_marker.write_bytes(
                MARKER_CONTENT["temp_folder"].rstrip("\n").encode("ascii")
            )
            shared_marker.write_bytes(
                MARKER_CONTENT["temp_screenshots"].replace("\n", "\r\n").encode("ascii")
            )
            allowed_files = (
                temp_folder / "1_capture.png",
                temp_folder / "manual-capture.jpg",
                temp_folder / "important.PNG",
                shared / "2_capture.png",
            )
            for path in allowed_files:
                path.write_bytes(b"capture")
            sentinels = (
                temp_folder / "notes.txt",
                temp_folder / "important.backup.PNG",
                shared / "keep.json",
            )
            for path in sentinels:
                path.write_bytes(b"sentinel")
            matching_directory = temp_folder / "3_capture.png"
            matching_directory.mkdir()

            await _commands(temp_folder, shared).delete_all_temp_files()

            for path in allowed_files:
                self.assertFalse(path.exists(), path)
            for path in (*sentinels, host_marker, shared_marker, matching_directory):
                self.assertTrue(path.exists(), path)

    async def test_cleanup_rejects_windows_reparse_points_even_with_regular_modes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            marker = _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            candidate = temp_folder / "1_capture.png"
            candidate.write_bytes(b"capture")
            real_lstat = os.lstat

            for target, flag_at, error in (
                (temp_folder, 1, "real directory"),
                (marker, 1, "ownership marker is invalid"),
                (candidate, 1, None),
                (candidate, 2, None),
            ):
                with self.subTest(path=target.name, flag_at=flag_at):
                    inspections = 0

                    def mark_reparse(path, *args, **kwargs):
                        nonlocal inspections
                        info = real_lstat(path, *args, **kwargs)
                        if Path(path) == target:
                            inspections += 1
                            if inspections == flag_at:
                                return SimpleNamespace(
                                    st_mode=info.st_mode,
                                    st_nlink=info.st_nlink,
                                    st_dev=info.st_dev,
                                    st_ino=info.st_ino,
                                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                )
                        return info

                    with patch("ldplayer2_core.temp_cleanup.os.lstat", side_effect=mark_reparse):
                        if error:
                            with self.assertRaisesRegex(UnsafeTempCleanupError, error):
                                await _commands(temp_folder, shared).delete_all_temp_files()
                        else:
                            await _commands(temp_folder, shared).delete_all_temp_files()

                    self.assertGreaterEqual(inspections, flag_at)
                    self.assertTrue(candidate.exists())

    async def test_cleanup_preserves_matching_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            external = root / "external.png"
            external.write_bytes(b"external")
            symlink = temp_folder / "4_capture.png"
            try:
                symlink.symlink_to(external)
            except OSError as error:
                if error.errno == errno.EPERM or getattr(error, "winerror", None) == 1314:
                    self.skipTest(f"file symlink permission is unavailable: {error}")
                raise

            await _commands(temp_folder, shared).delete_all_temp_files()

            self.assertTrue(symlink.is_symlink())
            self.assertEqual(external.read_bytes(), b"external")

    async def test_cleanup_preserves_matching_hardlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            external = root / "external.png"
            external.write_bytes(b"external")
            hardlink = temp_folder / "5_capture.png"
            os.link(external, hardlink)

            await _commands(temp_folder, shared).delete_all_temp_files()

            self.assertTrue(hardlink.samefile(external))
            self.assertEqual(external.read_bytes(), b"external")

    async def test_number_cleanup_requires_canonical_number_and_strict_file_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = root / "Temp_Screenshots"
            marker = _mark(temp_folder, "temp_folder")
            _mark(shared, "temp_screenshots")
            deleted = (
                temp_folder / "12_10.png",
                temp_folder / "12_preview.jpg",
            )
            kept = (
                temp_folder / "12.png",
                temp_folder / "12_notes.txt",
                temp_folder / "12evil_10.png",
                temp_folder / "012_10.png",
                temp_folder / "13_10.png",
            )
            for path in (*deleted, *kept):
                path.write_bytes(b"data")

            commands = _commands(temp_folder, shared)
            await commands.delete_number_temp_files("12")

            for path in deleted:
                self.assertFalse(path.exists(), path)
            for path in (*kept, marker):
                self.assertTrue(path.exists(), path)
            for invalid_target in ("", "012", "-1", "../12", "12_extra"):
                with self.subTest(invalid_target=invalid_target), self.assertRaises(
                    UnsafeTempCleanupError
                ):
                    await commands.delete_number_temp_files(invalid_target)

    async def test_overlapping_managed_directories_are_rejected_before_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            temp_folder = root / "Temp"
            shared = temp_folder / "Temp_Screenshots"
            host_marker = _mark(temp_folder, "temp_folder")
            shared_marker = _mark(shared, "temp_screenshots")
            capture = temp_folder / "1_capture.png"
            capture.write_bytes(b"capture")

            with self.assertRaises(UnsafeTempCleanupError):
                await _commands(temp_folder, shared).delete_all_temp_files()

            self.assertTrue(capture.exists())
            self.assertTrue(host_marker.exists())
            self.assertTrue(shared_marker.exists())

    async def test_cleanup_refusal_does_not_block_node_quit_state_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = CleanupFailingCommands(Path(temp_dir))
            node = EmulatorNode(core_id="default", index=12, status=True)
            node.start_times = time.time() - 5
            node.need_quit = True

            with fast_node_sleep():
                await node.quit(commands, mode=Mode.Quit)

            self.assertEqual(commands.calls, ["quit:default", "cleanup:default"])
            self.assertFalse(node.status)
            self.assertFalse(node.need_quit)
            self.assertEqual(node.health_status, "idle")

    async def test_cleanup_refusal_does_not_block_node_reboot_state_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            commands = CleanupFailingCommands(Path(temp_dir))
            node = EmulatorNode(core_id="default", index=12, status=True, need_reboot=True)
            node.start_times = time.time() - 5

            await node.reboot(commands)

            self.assertEqual(commands.calls, ["reboot:default", "cleanup:default"])
            self.assertFalse(node.need_reboot)
            self.assertEqual(node.current_reboot_count, 1)

    def test_all_local_production_entrypoints_use_safe_command_api(self) -> None:
        command_type = ldplayer2_core.LDPlayerCommandAPI
        self.assertEqual(command_type.__module__, "ldplayer2_core.safe_command_api")
        self.assertIs(task_center_module.LDPlayerCommandAPI, command_type)
        self.assertIs(run_core_agent.LDPlayerCommandAPI, command_type)


if __name__ == "__main__":
    unittest.main()
