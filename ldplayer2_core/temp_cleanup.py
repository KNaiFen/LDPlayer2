from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from .config import PROJECT_ROOT
from .screenshot_paths import validate_screenshot_name


MANAGED_TEMP_MARKER = ".ldplayer2-managed-temp"
TEMP_FOLDER_ROLE = "temp_folder"
TEMP_SCREENSHOTS_ROLE = "temp_screenshots"

_ROLE_DIRECTORY_NAMES = {
    TEMP_FOLDER_ROLE: frozenset({"temp"}),
    TEMP_SCREENSHOTS_ROLE: frozenset({"temp_screenshots"}),
}
_ROLE_MARKER_CONTENT = {
    role: f"ldplayer2-managed-temp:v1:{role}".encode("ascii")
    for role in _ROLE_DIRECTORY_NAMES
}
_ROLE_EXTENSIONS = {
    TEMP_FOLDER_ROLE: frozenset({".jpg", ".png"}),
    TEMP_SCREENSHOTS_ROLE: frozenset({".png"}),
}
_CANONICAL_NODE_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,9})\Z", re.ASCII)


class UnsafeTempCleanupError(RuntimeError):
    """Raised when a configured directory cannot be proven safe to clean."""


@dataclass(frozen=True)
class _CleanupCandidate:
    path: Path
    device: int
    inode: int


def delete_all_managed_temp_files(temp_folder: str, temp_screenshots: str) -> None:
    roots = (
        _managed_directory(temp_folder, TEMP_FOLDER_ROLE),
        _managed_directory(temp_screenshots, TEMP_SCREENSHOTS_ROLE),
    )
    if _paths_overlap(*roots):
        raise UnsafeTempCleanupError("managed temp directories must not overlap")

    candidates: list[_CleanupCandidate] = []
    for role, root in zip((TEMP_FOLDER_ROLE, TEMP_SCREENSHOTS_ROLE), roots, strict=True):
        candidates.extend(_cleanup_candidates(root, role))
    _delete_unchanged_candidates(candidates)


def delete_managed_temp_files_for_node(temp_folder: str, target_number: str) -> None:
    node_number = str(target_number)
    if _CANONICAL_NODE_NUMBER.fullmatch(node_number) is None:
        raise UnsafeTempCleanupError("temp cleanup node number must be canonical")

    root = _managed_directory(temp_folder, TEMP_FOLDER_ROLE)
    prefix = f"{node_number}_"
    candidates = [
        candidate
        for candidate in _cleanup_candidates(root, TEMP_FOLDER_ROLE)
        if candidate.path.stem.startswith(prefix)
    ]
    _delete_unchanged_candidates(candidates)


def _managed_directory(configured_path: str, role: str) -> Path:
    if role not in _ROLE_DIRECTORY_NAMES:
        raise UnsafeTempCleanupError("unknown managed temp directory role")

    raw_path = os.fspath(configured_path)
    if not raw_path or "\x00" in raw_path:
        raise UnsafeTempCleanupError(f"{role} path is invalid")
    path = Path(raw_path)
    if ".." in path.parts:
        raise UnsafeTempCleanupError(f"{role} path must not contain parent traversal")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    lexical_path = Path(os.path.abspath(path))
    if lexical_path.name.casefold() not in _ROLE_DIRECTORY_NAMES[role]:
        raise UnsafeTempCleanupError(f"{role} must use its dedicated directory name")

    try:
        directory_stat = os.lstat(lexical_path)
    except OSError as error:
        raise UnsafeTempCleanupError(f"{role} directory is unavailable") from error
    if _is_link_or_reparse_point(directory_stat) or not stat.S_ISDIR(directory_stat.st_mode):
        raise UnsafeTempCleanupError(f"{role} must be a real directory")

    try:
        resolved_path = lexical_path.resolve(strict=True)
    except OSError as error:
        raise UnsafeTempCleanupError(f"{role} directory cannot be resolved") from error
    if resolved_path.parent == resolved_path or _is_broad_protected_directory(resolved_path):
        raise UnsafeTempCleanupError(f"{role} is too broad to clean")

    _verify_marker(resolved_path, role)
    return resolved_path


def _is_broad_protected_directory(path: Path) -> bool:
    protected_paths = {
        PROJECT_ROOT.resolve(),
        Path.cwd().resolve(),
        Path.home().resolve(),
        Path(tempfile.gettempdir()).resolve(),
    }
    for protected in protected_paths:
        if path == protected or protected.is_relative_to(path):
            return True
    return False


def _verify_marker(root: Path, role: str) -> None:
    marker = root / MANAGED_TEMP_MARKER
    try:
        marker_stat = os.lstat(marker)
    except OSError as error:
        raise UnsafeTempCleanupError(f"{role} ownership marker is missing") from error
    if (
        _is_link_or_reparse_point(marker_stat)
        or not stat.S_ISREG(marker_stat.st_mode)
        or marker_stat.st_nlink != 1
    ):
        raise UnsafeTempCleanupError(f"{role} ownership marker is invalid")

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(marker, flags)
        try:
            opened_stat = os.fstat(descriptor)
            content = os.read(descriptor, 257)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise UnsafeTempCleanupError(f"{role} ownership marker cannot be read") from error
    if (
        _is_link_or_reparse_point(opened_stat)
        or not stat.S_ISREG(opened_stat.st_mode)
        or opened_stat.st_nlink != 1
        or _file_identity(opened_stat) != _file_identity(marker_stat)
        or content not in {
            _ROLE_MARKER_CONTENT[role],
            _ROLE_MARKER_CONTENT[role] + b"\n",
            _ROLE_MARKER_CONTENT[role] + b"\r\n",
        }
    ):
        raise UnsafeTempCleanupError(f"{role} ownership marker is invalid")


def _paths_overlap(first: Path, second: Path) -> bool:
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def _cleanup_candidates(root: Path, role: str) -> list[_CleanupCandidate]:
    candidates: list[_CleanupCandidate] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not _is_allowed_screenshot_filename(entry.name, role):
                    continue
                entry_path = root / entry.name
                try:
                    entry_stat = os.lstat(entry_path)
                except FileNotFoundError:
                    continue
                if (
                    _is_link_or_reparse_point(entry_stat)
                    or not stat.S_ISREG(entry_stat.st_mode)
                    or entry_stat.st_nlink != 1
                ):
                    continue
                candidates.append(
                    _CleanupCandidate(
                        path=entry_path,
                        device=entry_stat.st_dev,
                        inode=entry_stat.st_ino,
                    )
                )
    except OSError as error:
        raise UnsafeTempCleanupError(f"{role} directory cannot be inspected safely") from error
    return candidates


def _is_allowed_screenshot_filename(filename: str, role: str) -> bool:
    suffix = Path(filename).suffix.lower()
    if suffix not in _ROLE_EXTENSIONS[role]:
        return False
    stem = filename[: -len(suffix)]
    try:
        validate_screenshot_name(stem)
    except ValueError:
        return False
    return True


def _delete_unchanged_candidates(candidates: list[_CleanupCandidate]) -> None:
    for candidate in candidates:
        try:
            current_stat = os.lstat(candidate.path)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise UnsafeTempCleanupError("managed temp file cannot be revalidated") from error
        if (
            _is_link_or_reparse_point(current_stat)
            or not stat.S_ISREG(current_stat.st_mode)
            or current_stat.st_nlink != 1
            or _file_identity(current_stat) != (candidate.device, candidate.inode)
        ):
            continue
        try:
            for attempt in range(4):
                try:
                    candidate.path.unlink()
                    break
                except OSError as error:
                    if getattr(error, "winerror", None) != 32 or attempt == 3:
                        raise
                    time.sleep((0.05, 0.1, 0.2)[attempt])
        except FileNotFoundError:
            continue
        except OSError as error:
            raise UnsafeTempCleanupError("managed temp file cannot be deleted safely") from error


def _is_link_or_reparse_point(file_stat: os.stat_result) -> bool:
    return stat.S_ISLNK(file_stat.st_mode) or bool(
        getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _file_identity(file_stat: os.stat_result) -> tuple[int, int]:
    return file_stat.st_dev, file_stat.st_ino
