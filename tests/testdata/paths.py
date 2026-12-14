from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import stat
from typing import Iterator

from backend.process_lock import BackendProcessLock

MANAGED_MARKER = Path("data/.ldplayer2-testdata-managed")
DATABASES = (
    "ldplayer2_metrics.sqlite3",
    "ldplayer2_operational_events.sqlite3",
    "ldplayer2_preview_history.sqlite3",
    "ldplayer2_notification_state.sqlite3",
)
DATASET_PATHS = (
    *(Path(f"{stem}.json{suffix}") for stem in ("config", "core_agent") for suffix in ("", ".last-good", ".corrupt")),
    *(Path("data") / (db + suffix) for db in DATABASES for suffix in ("", "-wal", "-shm")),
    Path("data/previews"),
    Path("data/config_backups"),
    MANAGED_MARKER,
)


def reject_reparse(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"symlink or reparse point is not allowed: {path}")


def safe_root(value: str | Path) -> Path:
    path = Path(value).absolute()
    if ".." in path.parts:
        raise ValueError(f"parent traversal is not allowed: {path}")
    for entry in (*reversed(path.parents), path):
        reject_reparse(entry)
    resolved = path.resolve()
    if resolved.parent == resolved:
        raise ValueError("dataset directory must not be a filesystem root")
    return resolved


def within_directory(path: Path, directory: Path) -> bool:
    return path.is_relative_to(directory) or any(
        entry.exists() and entry.samefile(directory)
        for entry in (path, *path.parents)
    )


@contextmanager
def locked_target(root: Path, *, allow_overwrite: bool) -> Iterator[None]:
    data = root / "data"
    for path in (data, root / ".sandbox_paths", data / "backend.lock", *(root / path for path in DATASET_PATHS)):
        reject_reparse(path)
    if not allow_overwrite and not (root / MANAGED_MARKER).is_file() and (
        (root / "config.json").exists() or (root / "core_agent.json").exists() or data.exists()
    ):
        raise ValueError(f"target contains unmanaged data; pass --force to replace: {root}")
    with BackendProcessLock(data / "backend.lock"):
        yield
