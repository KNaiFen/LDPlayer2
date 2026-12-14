from __future__ import annotations

import argparse
from collections.abc import Mapping
import ntpath
import os
from pathlib import PureWindowsPath
import sys


class SyncPathError(ValueError):
    """Raised when project sync paths could affect a destructive location."""


def validate_sync_paths(
    source: str,
    target: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    env = environment if environment is not None else os.environ
    source_path = _normalize_absolute_path(source, "source")
    target_path = _normalize_absolute_path(target, "target")

    if _is_root(source_path):
        raise SyncPathError("source must not be a drive or UNC share root")
    if _is_root(target_path):
        raise SyncPathError("target must not be a drive or UNC share root")
    if _paths_overlap(source_path, target_path):
        raise SyncPathError("source and target must not overlap")

    protected_trees, protected_exact = _protected_target_paths(target_path, env)
    if any(_is_same_or_child(target_path, protected) for protected in protected_trees):
        raise SyncPathError("target must not be inside a Windows system directory")
    if any(target_path == protected for protected in protected_exact):
        raise SyncPathError("target must not be a shared or user profile root")
    return str(source_path), str(target_path)


def _normalize_absolute_path(value: str, label: str) -> PureWindowsPath:
    text = str(value or "").strip()
    if not text or "\x00" in text:
        raise SyncPathError(f"{label} path is invalid")
    lowered = text.replace("/", "\\").casefold()
    if lowered.startswith("\\\\?\\") or lowered.startswith("\\\\.\\"):
        raise SyncPathError(f"{label} device paths are not allowed")
    configured = PureWindowsPath(text)
    if ".." in configured.parts:
        raise SyncPathError(f"{label} path must not contain parent traversal")
    if not configured.is_absolute():
        raise SyncPathError(f"{label} path must be absolute")
    for part in configured.parts[1:]:
        if part != part.rstrip(" .") or ":" in part:
            raise SyncPathError(f"{label} path contains an unsafe Windows component")
    normalized = ntpath.normpath(text)
    if os.name == "nt":
        normalized = os.path.realpath(normalized)
    return PureWindowsPath(normalized)


def _is_root(path: PureWindowsPath) -> bool:
    return path == PureWindowsPath(path.anchor)


def _paths_overlap(first: PureWindowsPath, second: PureWindowsPath) -> bool:
    return _is_same_or_child(first, second) or _is_same_or_child(second, first)


def _is_same_or_child(path: PureWindowsPath, parent: PureWindowsPath) -> bool:
    return path == parent or path.is_relative_to(parent)


def _protected_target_paths(
    target: PureWindowsPath,
    environment: Mapping[str, str],
) -> tuple[set[PureWindowsPath], set[PureWindowsPath]]:
    protected_trees = {
        _environment_path(environment, key)
        for key in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "PUBLIC")
    }
    anchor = PureWindowsPath(target.anchor)
    protected_trees.update(
        anchor / name
        for name in ("$Recycle.Bin", "Boot", "EFI", "PerfLogs", "Recovery", "System Volume Information")
    )
    if len(target.drive) == 2 and target.drive.endswith(":"):
        protected_trees.update(
            anchor / name
            for name in ("Windows", "Program Files", "Program Files (x86)", "ProgramData")
        )
    system_drive = str(environment.get("SystemDrive") or target.drive).rstrip("\\/")
    protected_exact = {
        _environment_path(environment, "USERPROFILE"),
        PureWindowsPath(f"{system_drive}\\Users") if system_drive else None,
    }
    if len(target.drive) == 2 and target.drive.endswith(":"):
        protected_exact.add(anchor / "Users")
    return (
        {path for path in protected_trees if path is not None},
        {path for path in protected_exact if path is not None},
    )


def _environment_path(
    environment: Mapping[str, str],
    key: str,
) -> PureWindowsPath | None:
    value = str(environment.get(key) or "").strip()
    if not value:
        return None
    normalized = ntpath.normpath(value)
    if os.name == "nt":
        normalized = os.path.realpath(normalized)
    path = PureWindowsPath(normalized)
    return path if path.is_absolute() else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate LDPlayer2 Windows sync paths")
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    try:
        validate_sync_paths(args.source, args.target)
    except SyncPathError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
