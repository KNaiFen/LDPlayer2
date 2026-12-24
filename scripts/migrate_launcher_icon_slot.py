#!/usr/bin/env python3
"""One-time CLI migration tool: align LDPlayer 5 Launcher3 icon slots and migrate script UI configs.

Handles two legacy-to-new executor migration tasks in one pass (each can also be
skipped independently via --skip-icon-slot / --skip-ui-config):
1. Desktop icon slot: moves/swaps/parks a new app icon (default: com.xxexecutor.app)
   into the exact (container, screen, cellX, cellY) desktop slot previously occupied by
   an old app (default: com.FATQWA.ASRTQAW) so legacy LDPlayer .record scripts keep
   clicking the same desktop coordinates during transition.
2. Script UI config (save_*.dat): locates the account's legacy saved UI selections under
   /data/user/0/<old_package>/tengine/*/<ui_config_name>, validates the UTF-8 JSON array,
   computes the new executor's exact MD5 config directory from selectedScript, and
   atomically copies + SHA-256 verifies it into
   /storage/emulated/0/Android/data/<new_package>/files/<md5>/<ui_config_name>.

Safety defaults:
- Read-only dry-run by default; pass --execute to write changes to guest.
- Always verifies SQLite PRAGMA integrity_check before and after editing launcher.db.
- Always validates save_*.dat UTF-8 JSON array structure and SHA-256 readback.
- Never silently overwrites a differing existing target save_*.dat unless --overwrite-ui-config is set.
- Always saves local timestamped backups before modifying launcher.db or save_*.dat.
- Supports --restore / --restore-ui-config to roll back a single instance from backup.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from uuid import uuid4
import xml.etree.ElementTree as ET


LAUNCHER_PACKAGE = "com.android.launcher3"
LAUNCHER_DB_REMOTE = f"/data/data/{LAUNCHER_PACKAGE}/databases/launcher.db"
CONTAINER_DESKTOP = -100
ITEM_TYPE_APPLICATION = 0
COMPONENT_RE = re.compile(r"component=([^/;]+)/([^;]+)")
PACKAGE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")
DEFAULT_OLD_PACKAGE = "com.FATQWA.ASRTQAW"
DEFAULT_NEW_PACKAGE = "com.xxexecutor.app"
DEFAULT_NEW_ACTIVITY = "com.xxexecutor.ui.MainActivity"
DEFAULT_NEW_TITLE = "NF Executor"
DEFAULT_UI_CONFIG_NAME = "save_超进化物语.dat"
REMOTE_STAGE_DIR = "/data/local/tmp"


@dataclass(frozen=True)
class FavoriteRow:
    row_id: int
    title: str
    intent: str | None
    container: int
    screen: int
    cell_x: int
    cell_y: int
    span_x: int
    span_y: int
    item_type: int
    profile_id: int

    @property
    def package(self) -> str | None:
        if not self.intent:
            return None
        match = COMPONENT_RE.search(self.intent)
        return match.group(1) if match else None

    @property
    def slot(self) -> dict[str, int]:
        return {
            "container": self.container,
            "screen": self.screen,
            "cellX": self.cell_x,
            "cellY": self.cell_y,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.row_id,
            "title": self.title,
            "package": self.package,
            "container": self.container,
            "screen": self.screen,
            "cellX": self.cell_x,
            "cellY": self.cell_y,
            "itemType": self.item_type,
        }


def validate_package_name(package: str) -> str:
    value = package.strip()
    if not PACKAGE_NAME_RE.fullmatch(value):
        raise ValueError(f"无效的 Android 包名：{package!r}")
    return value


def validate_ui_config_name(name: str) -> str:
    value = name.strip()
    if (
        not value
        or "/" in value
        or "\\" in value
        or ".." in value
        or "\x00" in value
        or value in (".", "..")
    ):
        raise ValueError(f"无效的 UI 配置文件名：{name!r}")
    return value


def posix_printf_literal(text: str) -> str:
    """Encode an arbitrary UTF-8 string as a pure-ASCII single-quoted POSIX printf format."""
    parts: list[str] = []
    for idx, byte in enumerate(text.encode("utf-8")):
        ch = chr(byte)
        if idx == 0 and ch == "-":
            parts.append(f"\\{byte:03o}")
        elif 32 <= byte <= 126 and ch not in ("'", "\\", "%"):
            parts.append(ch)
        else:
            parts.append(f"\\{byte:03o}")
    return "'" + "".join(parts) + "'"


def compute_script_config_md5(script_abs_path: str) -> str:
    """Match XX_Executor ConfigStore::new(base, script_path): lowercase MD5 of literal UTF-8 path."""
    if not script_abs_path or not script_abs_path.startswith("/"):
        raise ValueError(f"脚本路径必须为客机绝对路径：{script_abs_path!r}")
    return hashlib.md5(script_abs_path.encode("utf-8")).hexdigest()


def parse_selected_script_xml(xml_text: str) -> str | None:
    """Parse shared_prefs/executor.xml and return the verbatim selectedScript literal if non-empty."""
    root = ET.fromstring(xml_text)
    if root.tag != "map":
        raise ValueError("executor.xml 根节点不是 <map>")
    elem = root.find("./string[@name='selectedScript']")
    if elem is None or elem.text is None:
        return None
    value = elem.text.strip()
    return value or None


def validate_ui_config_bytes(raw: bytes) -> dict[str, Any]:
    """Validate save_*.dat bytes against XX_Executor UiConfigStore.kt contract."""
    if not raw:
        raise ValueError("UI 配置文件为空")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"UI 配置文件不是有效 UTF-8：{error}") from error
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"UI 配置文件不是合法 JSON：{error}") from error
    if not isinstance(parsed, list):
        raise ValueError("UI 配置文件 JSON 根节点必须是数组")
    valid_entries = 0
    invalid_items = 0
    for item in parsed:
        if (
            isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item["id"] != ""
            and isinstance(item.get("value"), (str, int, float, bool))
        ):
            valid_entries += 1
        else:
            invalid_items += 1
    if valid_entries == 0:
        raise ValueError("UI 配置文件不含任何有效的 {id, value} 条目")
    return {
        "valid": True,
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "total_items": len(parsed),
        "valid_entries": valid_entries,
        "invalid_items": invalid_items,
    }


def parse_indices(spec: str) -> list[int]:
    indices: list[int] = []
    seen: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_s, end_s = token.split("-", 1)
            start, end = int(start_s.strip()), int(end_s.strip())
            if start < 0 or end < start:
                raise ValueError(f"无效的实例范围：{token}")
            values = range(start, end + 1)
        else:
            value = int(token)
            if value < 0:
                raise ValueError(f"实例编号不能为负：{token}")
            values = (value,)
        for value in values:
            if value not in seen:
                seen.add(value)
                indices.append(value)
    if not indices:
        raise ValueError("实例列表不能为空")
    return indices


def parse_target_slot(raw: str) -> tuple[int | None, int, int]:
    text = raw.strip()
    screen: int | None = None
    if ":" in text:
        screen_s, coords = text.split(":", 1)
        screen = int(screen_s.strip())
        if screen < 0:
            raise ValueError(f"无效的 screen：{raw}")
    else:
        coords = text
    parts = [p.strip() for p in coords.split(",")]
    if len(parts) != 2:
        raise ValueError(f"target-slot 需为 cellX,cellY 或 screen:cellX,cellY：{raw}")
    cell_x, cell_y = int(parts[0]), int(parts[1])
    if cell_x < 0 or cell_y < 0:
        raise ValueError(f"网格坐标不能为负：{raw}")
    return screen, cell_x, cell_y


def build_launcher_intent(package: str, activity: str) -> str:
    component = activity if "/" in activity else f"{package}/{activity}"
    return (
        "#Intent;action=android.intent.action.MAIN;"
        "category=android.intent.category.LAUNCHER;"
        "launchFlags=0x10200000;"
        f"component={component};l.profile=0;end"
    )


def _check_integrity(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        raise RuntimeError(f"launcher.db SQLite 完整性校验失败：{rows}")


def read_favorites(db_path: Path) -> tuple[list[FavoriteRow], list[tuple[int, int]]]:
    conn = sqlite3.connect(str(db_path))
    try:
        _check_integrity(conn)
        rows = [
            FavoriteRow(
                row_id=int(r[0]),
                title=str(r[1] or ""),
                intent=r[2],
                container=int(r[3]),
                screen=int(r[4]),
                cell_x=int(r[5]),
                cell_y=int(r[6]),
                span_x=int(r[7] if r[7] is not None else 1),
                span_y=int(r[8] if r[8] is not None else 1),
                item_type=int(r[9] if r[9] is not None else 0),
                profile_id=int(r[10] if r[10] is not None else 0),
            )
            for r in conn.execute(
                "SELECT _id, title, intent, container, screen, cellX, cellY, spanX, spanY, itemType, profileId "
                "FROM favorites ORDER BY container, screen, cellY, cellX, _id"
            )
        ]
        screens = [
            (int(r[0]), int(r[1]))
            for r in conn.execute("SELECT _id, screenRank FROM workspaceScreens ORDER BY screenRank, _id")
        ]
        return rows, screens
    finally:
        conn.close()


def _find_free_cell(rows: list[FavoriteRow], container: int, screen: int, *, exclude_ids: set[int] = frozenset()) -> tuple[int, int]:
    occupied: set[tuple[int, int]] = set()
    max_x = 5
    max_y = 3
    for row in rows:
        if row.row_id in exclude_ids or row.container != container or row.screen != screen:
            continue
        for dx in range(max(1, row.span_x)):
            for dy in range(max(1, row.span_y)):
                occupied.add((row.cell_x + dx, row.cell_y + dy))
        max_x = max(max_x, row.cell_x + row.span_x)
        max_y = max(max_y, row.cell_y + row.span_y)
    for y in range(max_y + 2):
        for x in range(max(6, max_x + 1)):
            if (x, y) not in occupied:
                return x, y
    return max_x + 1, max_y + 1


def migrate_favorites_db(
    db_path: Path,
    *,
    old_package: str,
    new_package: str,
    new_activity: str,
    new_title: str,
    mode: str = "park-folder",
    old_title: str | None = None,
    park_folder_title: str = "系统应用",
    target_slot: tuple[int | None, int, int] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    if mode not in ("park-folder", "swap", "replace"):
        raise ValueError(f"不支持的模式：{mode}")
    if old_package == new_package:
        raise ValueError("旧包名与新包名不能相同")

    rows, screens = read_favorites(db_path)
    desktop_rows = [r for r in rows if r.container == CONTAINER_DESKTOP]

    def match_old(row: FavoriteRow) -> bool:
        if row.package == old_package:
            return True
        if old_title and row.title.strip() == old_title.strip():
            return True
        return False

    old_row = next((r for r in desktop_rows if match_old(r)), None) or next((r for r in rows if match_old(r)), None)
    new_row = next((r for r in desktop_rows if r.package == new_package), None) or next(
        (r for r in rows if r.package == new_package), None
    )
    folder_row = next(
        (r for r in desktop_rows if r.item_type == 2 and r.title.strip() == park_folder_title.strip()),
        None,
    ) or next((r for r in desktop_rows if r.item_type == 2), None)

    new_intent = build_launcher_intent(new_package, new_activity)
    now_ms = int(time.time() * 1000)

    if old_row is not None:
        dest_container, dest_screen, dest_x, dest_y = old_row.container, old_row.screen, old_row.cell_x, old_row.cell_y
        if new_row is not None and (new_row.container, new_row.screen, new_row.cell_x, new_row.cell_y) == (
            dest_container, dest_screen, dest_x, dest_y
        ):
            return {
                "status": "already_aligned",
                "changed": False,
                "target_slot": old_row.slot,
                "old_before": old_row.summary(),
                "new_before": new_row.summary(),
            }
        effective_mode = mode
        if effective_mode == "park-folder" and folder_row is None:
            effective_mode = "swap"
        plan_action = (
            "park_existing" if (new_row is not None and effective_mode == "park-folder")
            else "park_insert_new" if (new_row is None and effective_mode == "park-folder")
            else "swap_existing" if (new_row is not None and effective_mode == "swap")
            else "replace_existing" if (new_row is not None and effective_mode == "replace")
            else "swap_insert_new" if effective_mode == "swap"
            else "replace_in_place"
        )
        old_target: tuple[int, int, int, int] | None = None
        if plan_action in ("park_existing", "park_insert_new"):
            assert folder_row is not None
            folder_items = [r for r in rows if r.container == folder_row.row_id]
            used = {(r.cell_x, r.cell_y) for r in folder_items}
            placed = None
            for y in range(20):
                for x in range(3):
                    if (x, y) not in used:
                        placed = (x, y)
                        break
                if placed is not None:
                    break
            assert placed is not None
            old_target = (folder_row.row_id, 0, placed[0], placed[1])
        elif plan_action == "swap_existing":
            assert new_row is not None
            old_target = (new_row.container, new_row.screen, new_row.cell_x, new_row.cell_y)
        elif plan_action == "swap_insert_new":
            free_x, free_y = _find_free_cell(rows, dest_container, dest_screen)
            old_target = (dest_container, dest_screen, free_x, free_y)
    elif target_slot is not None:
        req_screen, dest_x, dest_y = target_slot
        dest_container = CONTAINER_DESKTOP
        if req_screen is not None:
            dest_screen = req_screen
        elif screens:
            dest_screen = screens[0][0]
        else:
            dest_screen = 0
        if new_row is not None and (new_row.container, new_row.screen, new_row.cell_x, new_row.cell_y) == (
            dest_container, dest_screen, dest_x, dest_y
        ):
            return {
                "status": "already_aligned",
                "changed": False,
                "target_slot": {"container": dest_container, "screen": dest_screen, "cellX": dest_x, "cellY": dest_y},
                "old_before": None,
                "new_before": new_row.summary(),
            }
        occupant = next(
            (
                r for r in rows
                if r.container == dest_container and r.screen == dest_screen
                and r.cell_x == dest_x and r.cell_y == dest_y
                and (new_row is None or r.row_id != new_row.row_id)
            ),
            None,
        )
        old_row = occupant
        if new_row is not None and occupant is not None:
            plan_action = "swap_existing"
            old_target = (new_row.container, new_row.screen, new_row.cell_x, new_row.cell_y)
        elif new_row is not None:
            plan_action = "move_to_empty"
            old_target = None
        elif occupant is not None:
            plan_action = "swap_insert_new"
            free_x, free_y = _find_free_cell(rows, dest_container, dest_screen)
            old_target = (dest_container, dest_screen, free_x, free_y)
        else:
            plan_action = "insert_into_empty"
            old_target = None
    else:
        return {
            "status": "old_icon_not_found",
            "changed": False,
            "old_before": None,
            "new_before": new_row.summary() if new_row else None,
            "hint": "未在 launcher.db 中找到旧包名图标；可检查 --old-package，或通过 --target-slot cellX,cellY 显式指定格子。",
        }

    result: dict[str, Any] = {
        "status": "planned" if dry_run else "migrated",
        "action": plan_action,
        "changed": True,
        "dry_run": dry_run,
        "target_slot": {"container": dest_container, "screen": dest_screen, "cellX": dest_x, "cellY": dest_y},
        "old_before": old_row.summary() if old_row else None,
        "new_before": new_row.summary() if new_row else None,
        "old_moved_to": (
            {"container": old_target[0], "screen": old_target[1], "cellX": old_target[2], "cellY": old_target[3]}
            if old_target is not None else None
        ),
    }
    if dry_run:
        return result

    conn = sqlite3.connect(str(db_path))
    try:
        _check_integrity(conn)
        with conn:
            if plan_action in ("swap_existing", "park_existing"):
                assert old_row is not None and new_row is not None and old_target is not None
                conn.execute(
                    "UPDATE favorites SET container=?, screen=?, cellX=?, cellY=?, modified=? WHERE _id=?",
                    (dest_container, dest_screen, dest_x, dest_y, now_ms, new_row.row_id),
                )
                conn.execute(
                    "UPDATE favorites SET container=?, screen=?, cellX=?, cellY=?, modified=? WHERE _id=?",
                    (old_target[0], old_target[1], old_target[2], old_target[3], now_ms, old_row.row_id),
                )
            elif plan_action == "replace_existing":
                assert old_row is not None and new_row is not None
                conn.execute("DELETE FROM favorites WHERE _id=?", (old_row.row_id,))
                conn.execute(
                    "UPDATE favorites SET container=?, screen=?, cellX=?, cellY=?, modified=? WHERE _id=?",
                    (dest_container, dest_screen, dest_x, dest_y, now_ms, new_row.row_id),
                )
            elif plan_action == "replace_in_place":
                assert old_row is not None
                conn.execute(
                    "UPDATE favorites SET title=?, intent=?, itemType=?, appWidgetId=-1, "
                    "iconType=0, iconPackage=NULL, iconResource=NULL, icon=NULL, modified=? WHERE _id=?",
                    (new_title, new_intent, ITEM_TYPE_APPLICATION, now_ms, old_row.row_id),
                )
            elif plan_action == "move_to_empty":
                assert new_row is not None
                conn.execute(
                    "UPDATE favorites SET container=?, screen=?, cellX=?, cellY=?, modified=? WHERE _id=?",
                    (dest_container, dest_screen, dest_x, dest_y, now_ms, new_row.row_id),
                )
            elif plan_action in ("swap_insert_new", "park_insert_new", "insert_into_empty"):
                if plan_action in ("swap_insert_new", "park_insert_new"):
                    assert old_row is not None and old_target is not None
                    conn.execute(
                        "UPDATE favorites SET container=?, screen=?, cellX=?, cellY=?, modified=? WHERE _id=?",
                        (old_target[0], old_target[1], old_target[2], old_target[3], now_ms, old_row.row_id),
                    )
                next_id = int(conn.execute("SELECT COALESCE(MAX(_id), 0) + 1 FROM favorites").fetchone()[0])
                conn.execute(
                    "INSERT INTO favorites (_id, title, intent, container, screen, cellX, cellY, spanX, spanY, "
                    "itemType, appWidgetId, iconType, iconPackage, iconResource, icon, modified, restored, profileId) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, -1, 0, NULL, NULL, NULL, ?, 0, 0)",
                    (next_id, new_title, new_intent, dest_container, dest_screen, dest_x, dest_y,
                     ITEM_TYPE_APPLICATION, now_ms),
                )
        _check_integrity(conn)
    finally:
        conn.close()

    after_rows, _ = read_favorites(db_path)
    after_new = next((r for r in after_rows if r.package == new_package), None)
    if after_new is None or (after_new.container, after_new.screen, after_new.cell_x, after_new.cell_y) != (
        dest_container, dest_screen, dest_x, dest_y
    ):
        raise RuntimeError("写后本地复核失败：新执行器图标未落在目标槽位")
    result["new_after"] = after_new.summary()
    return result


class AdbClient:
    def __init__(self, adb_exe: str, serial: str, *, adb_port: int | None = None) -> None:
        self.adb_exe = adb_exe
        self.serial = serial
        self.adb_port = adb_port

    def _base(self) -> list[str]:
        cmd = [self.adb_exe]
        if self.adb_port is not None:
            cmd += ["-P", str(self.adb_port)]
        return cmd

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.adb_port is not None:
            env["ADB_SERVER_SOCKET"] = f"tcp:{self.adb_port}"
        return env

    def run(self, *args: str, timeout: int = 15, check: bool = True) -> str:
        proc = subprocess.run(
            [*self._base(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=self._env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"adb {' '.join(args)} 失败（rc={proc.returncode}）：{proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def connect(self) -> None:
        self.run("connect", self.serial, timeout=8, check=False)
        try:
            boot = self.shell("getprop sys.boot_completed", timeout=8).strip()
        except RuntimeError:
            self.run("disconnect", self.serial, timeout=5, check=False)
            time.sleep(0.5)
            self.run("connect", self.serial, timeout=8, check=False)
            boot = self.shell("getprop sys.boot_completed", timeout=8).strip()
        if boot != "1":
            raise RuntimeError(f"实例 {self.serial} 未开机就绪（sys.boot_completed={boot!r}）")

    def shell(self, command: str, *, timeout: int = 15) -> str:
        return self.run("-s", self.serial, "shell", command, timeout=timeout)

    def pull(self, remote: str, local: Path) -> None:
        self.run("-s", self.serial, "pull", remote, str(local), timeout=20)

    def push(self, local: Path, remote: str) -> None:
        self.run("-s", self.serial, "push", str(local), remote, timeout=20)

    def resolve_launcher_activity(self, package: str) -> str | None:
        out = self.shell(
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}",
            timeout=10,
        )
        for line in reversed([ln.strip() for ln in out.splitlines() if ln.strip()]):
            if line.startswith(f"{package}/"):
                return line.split("/", 1)[1]
        return None


def _read_remote_owner_and_mode(adb: AdbClient) -> tuple[str, str]:
    out = adb.shell(f"stat -c '%u:%g %a' {LAUNCHER_DB_REMOTE}", timeout=10).strip()
    parts = out.split()
    if len(parts) != 2 or ":" not in parts[0] or not parts[1].isdigit():
        raise RuntimeError(f"无法读取远端 launcher.db 属主与权限：{out!r}")
    return parts[0], parts[1]


def _push_db_atomically(adb: AdbClient, local_db: Path, owner: str, mode: str) -> None:
    remote_tmp = f"{LAUNCHER_DB_REMOTE}.migrating"
    adb.push(local_db, remote_tmp)
    # Replace DB while stopping Launcher3 right after replacement so the restarted
    # HOME process loads the new inode instead of keeping the pre-swap in-memory model.
    adb.shell(
        f"am force-stop {LAUNCHER_PACKAGE} && "
        f"rm -f {LAUNCHER_DB_REMOTE}-journal {LAUNCHER_DB_REMOTE}-wal {LAUNCHER_DB_REMOTE}-shm && "
        f"mv {remote_tmp} {LAUNCHER_DB_REMOTE} && "
        f"chown {owner} {LAUNCHER_DB_REMOTE} && "
        f"chmod {mode} {LAUNCHER_DB_REMOTE} && "
        f"(restorecon {LAUNCHER_DB_REMOTE} >/dev/null 2>&1 || true) && sync && "
        f"am force-stop {LAUNCHER_PACKAGE}",
        timeout=15,
    )
    time.sleep(0.6)
    adb.shell("am start -a android.intent.action.MAIN -c android.intent.category.HOME >/dev/null 2>&1", timeout=10)


def _pull_utf8_remote_file(adb: AdbClient, remote_dir: str, filename: str, local_dst: Path) -> bytes:
    """Copy a guest file with non-ASCII name to a pure-ASCII staging path before adb pull."""
    stage = f"{REMOTE_STAGE_DIR}/.ld5-uiconfig-pull-{uuid4().hex}.tmp"
    dir_lit = posix_printf_literal(remote_dir)
    name_lit = posix_printf_literal(filename)
    try:
        adb.shell(
            f"D=$(printf {dir_lit}); N=$(printf {name_lit}); "
            f'test -f "$D/$N" && test ! -L "$D/$N" && cp "$D/$N" {shlex.quote(stage)}',
            timeout=15,
        )
        adb.pull(stage, local_dst)
        return local_dst.read_bytes()
    finally:
        try:
            adb.shell(f"rm -f {shlex.quote(stage)}", timeout=8)
        except RuntimeError:
            pass


def _probe_utf8_remote_file(adb: AdbClient, remote_dir: str, filename: str) -> dict[str, Any] | None:
    """Return {mtime, size, sha256} if regular non-symlink file exists on guest, else None."""
    dir_lit = posix_printf_literal(remote_dir)
    name_lit = posix_printf_literal(filename)
    out = adb.shell(
        f"D=$(printf {dir_lit}); N=$(printf {name_lit}); "
        f'if [ -f "$D/$N" ] && [ ! -L "$D/$N" ]; then '
        f'S=$(stat -c "%Y %s" "$D/$N") && H=$(sha256sum "$D/$N") && H=${{H%% *}} && '
        f'echo "FOUND $S $H"; else echo "MISSING"; fi',
        timeout=12,
    )
    for line in reversed([ln.strip() for ln in out.splitlines() if ln.strip()]):
        if line == "MISSING":
            return None
        if line.startswith("FOUND "):
            parts = line.split()
            if (
                len(parts) == 4
                and parts[1].isdigit()
                and parts[2].isdigit()
                and re.fullmatch(r"[0-9a-fA-F]{64}", parts[3])
            ):
                return {"mtime": int(parts[1]), "size": int(parts[2]), "sha256": parts[3].lower()}
    raise RuntimeError(f"无法解析客机文件探测输出：{out!r}")


def _push_ui_config_atomically(
    adb: AdbClient,
    local_file: Path,
    *,
    new_package: str,
    target_dir: str,
    ui_config_name: str,
    expected_sha256: str,
) -> str:
    """Push save_*.dat via pure-ASCII staging and verify guest readback SHA-256."""
    token = uuid4().hex
    stage = f"{REMOTE_STAGE_DIR}/.ld5-uiconfig-push-{token}.tmp"
    tmp_name = f".ld5-uiconfig-write-{token}.tmp"
    dir_lit = posix_printf_literal(target_dir)
    name_lit = posix_printf_literal(ui_config_name)
    try:
        adb.push(local_file, stage)
        adb.shell(
            f"am force-stop {new_package} && "
            f"D=$(printf {dir_lit}) && N=$(printf {name_lit}) && "
            f'mkdir -p "$D" && test ! -L "$D" && test ! -L "$D/$N" && '
            f'T="$D/{tmp_name}" && '
            f'cp {shlex.quote(stage)} "$T" && '
            f'(chmod 0660 "$T" >/dev/null 2>&1 || true) && '
            f'mv -f "$T" "$D/$N" && sync',
            timeout=15,
        )
        out = adb.shell(
            f"D=$(printf {dir_lit}); N=$(printf {name_lit}); "
            f'test -f "$D/$N" && test ! -L "$D/$N" && sha256sum "$D/$N"',
            timeout=12,
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        actual_sha = lines[-1].split()[0].lower() if lines and lines[-1].split() else ""
        if actual_sha != expected_sha256.lower():
            raise RuntimeError(
                f"写后客机 SHA-256 校验不一致：期望 {expected_sha256}，实际 {actual_sha!r}"
            )
        return actual_sha
    finally:
        try:
            adb.shell(
                f"D=$(printf {dir_lit}); rm -f {shlex.quote(stage)} \"$D/{tmp_name}\"",
                timeout=8,
            )
        except RuntimeError:
            pass


def _discover_old_ui_config_candidates(
    adb: AdbClient,
    old_package: str,
    ui_config_name: str,
) -> tuple[str | None, list[dict[str, Any]]]:
    """List regular non-symlink <tengine>/<md5>/<ui_config_name> files on guest."""
    name_lit = posix_printf_literal(ui_config_name)
    primary = f"/data/user/0/{old_package}/tengine"
    fallback = f"/data/data/{old_package}/tengine"
    out = adb.shell(
        f"NAME=$(printf {name_lit}); "
        f'if [ -d {primary} ]; then BASE={primary}; '
        f'elif [ -d {fallback} ]; then BASE={fallback}; '
        f'else echo "NO_TENGINE"; exit 0; fi; '
        f'echo "BASE $BASE"; '
        f'for d in "$BASE"/*; do '
        f'  [ -d "$d" ] && [ ! -L "$d" ] || continue; '
        f'  f="$d/$NAME"; '
        f'  if [ -f "$f" ] && [ ! -L "$f" ]; then '
        f'    b=$(basename "$d"); '
        f'    s=$(stat -c "%Y %s" "$f"); '
        f'    h=$(sha256sum "$f"); h=${{h%% *}}; '
        f'    echo "CAND $s $h $b"; '
        f'  fi; '
        f'done',
        timeout=15,
    )
    base_dir: str | None = None
    candidates: list[dict[str, Any]] = []
    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "NO_TENGINE":
            return None, []
        if line.startswith("BASE "):
            base_dir = line.split(" ", 1)[1].strip()
        elif line.startswith("CAND "):
            parts = line.split(" ", 4)
            if (
                len(parts) == 5
                and parts[1].isdigit()
                and parts[2].isdigit()
                and re.fullmatch(r"[0-9a-fA-F]{64}", parts[3])
            ):
                sub = parts[4].strip()
                if not sub or "/" in sub or "\\" in sub or ".." in sub:
                    continue
                candidates.append(
                    {
                        "dir_name": sub,
                        "remote_dir": f"{base_dir}/{sub}" if base_dir else sub,
                        "mtime": int(parts[1]),
                        "size": int(parts[2]),
                        "sha256": parts[3].lower(),
                    }
                )
    candidates.sort(key=lambda item: (-item["mtime"], -item["size"], item["dir_name"]))
    return base_dir, candidates


def _resolve_new_script_path(
    adb: AdbClient,
    new_package: str,
    *,
    script_path_override: str | None,
) -> tuple[str | None, str, list[str]]:
    """Resolve the exact literal script_abs_path used by XX_Executor for MD5 derivation."""
    if script_path_override:
        return script_path_override.strip(), "cli_override", []

    prefs_path = f"/data/user/0/{new_package}/shared_prefs/executor.xml"
    prefs_out = adb.shell(
        f'if [ -f {prefs_path} ] && [ ! -L {prefs_path} ]; then echo "XML_OK"; cat {prefs_path}; else echo "XML_MISSING"; fi',
        timeout=10,
    )
    lines = prefs_out.splitlines()
    if lines and lines[0].strip() == "XML_OK":
        xml_body = "\n".join(lines[1:]).strip()
        if xml_body:
            selected = parse_selected_script_xml(xml_body)
            if selected:
                return selected, "executor.xml", []

    scripts_dir = f"/data/user/0/{new_package}/files/scripts"
    find_out = adb.shell(
        f'if [ -d {scripts_dir} ]; then find {scripts_dir} -maxdepth 2 -type f; fi',
        timeout=10,
    )
    found = sorted(
        ln.strip()
        for ln in find_out.splitlines()
        if ln.strip().startswith(scripts_dir + "/")
        and ln.strip().lower().endswith((".xsp", ".lua"))
    )
    if len(found) == 1:
        return found[0], "scripts_single_file", found
    if len(found) > 1:
        return None, "ambiguous_new_script", found
    return None, "new_script_not_found", []


def migrate_ui_config_on_guest(
    adb: AdbClient,
    label: str,
    *,
    old_package: str,
    new_package: str,
    ui_config_name: str = DEFAULT_UI_CONFIG_NAME,
    ui_config_source: str | None = None,
    script_path_override: str | None = None,
    overwrite_ui_config: bool = False,
    backup_dir: Path,
    execute: bool,
    list_only: bool = False,
) -> dict[str, Any]:
    old_package = validate_package_name(old_package)
    new_package = validate_package_name(new_package)
    ui_config_name = validate_ui_config_name(ui_config_name)

    with tempfile.TemporaryDirectory(prefix=f"ld5-uiconfig-{label}-") as tmp:
        tmp_dir = Path(tmp)
        warnings: list[str] = []

        # 1. Discover and validate source save_*.dat
        source_bytes: bytes | None = None
        source_meta: dict[str, Any] | None = None
        selected_source: dict[str, Any] | None = None
        candidates_report: list[dict[str, Any]] = []

        if ui_config_source:
            src_clean = ui_config_source.strip()
            if not src_clean.startswith("/") or ".." in PurePosixPath(src_clean).parts or "\x00" in src_clean:
                raise ValueError(f"无效的 --ui-config-source 客机绝对路径：{ui_config_source!r}")
            src_posix = PurePosixPath(src_clean)
            src_dir = str(src_posix.parent)
            src_name = validate_ui_config_name(src_posix.name)
            probe = _probe_utf8_remote_file(adb, src_dir, src_name)
            if probe is not None:
                pulled = _pull_utf8_remote_file(adb, src_dir, src_name, tmp_dir / "source_override.dat")
                meta = validate_ui_config_bytes(pulled)
                source_bytes = pulled
                source_meta = meta
                selected_source = {
                    "remote_path": src_clean,
                    "mtime": probe["mtime"],
                    "size_bytes": meta["size_bytes"],
                    "sha256": meta["sha256"],
                    "valid_entries": meta["valid_entries"],
                }
                candidates_report.append(selected_source)
        else:
            _, raw_candidates = _discover_old_ui_config_candidates(adb, old_package, ui_config_name)
            distinct_valid_hashes: set[str] = set()
            for idx, cand in enumerate(raw_candidates):
                entry = {
                    "dir_name": cand["dir_name"],
                    "remote_path": f"{cand['remote_dir']}/{ui_config_name}",
                    "mtime": cand["mtime"],
                    "size_bytes": cand["size"],
                    "sha256": cand["sha256"],
                }
                try:
                    pulled = _pull_utf8_remote_file(
                        adb, cand["remote_dir"], ui_config_name, tmp_dir / f"cand_{idx}.dat"
                    )
                    meta = validate_ui_config_bytes(pulled)
                    entry.update(
                        {
                            "valid": True,
                            "valid_entries": meta["valid_entries"],
                            "invalid_items": meta["invalid_items"],
                            "sha256": meta["sha256"],
                        }
                    )
                    distinct_valid_hashes.add(meta["sha256"])
                    if selected_source is None:
                        selected_source = entry
                        source_bytes = pulled
                        source_meta = meta
                except Exception as error:
                    entry.update({"valid": False, "error": str(error)})
                candidates_report.append(entry)
            if len(distinct_valid_hashes) > 1:
                warnings.append(
                    f"旧执行器 tengine 下存在 {len(distinct_valid_hashes)} 份内容不同的有效 {ui_config_name}，"
                    f"默认选用最新修改项 {selected_source['dir_name'] if selected_source else ''}"
                )

        # 2. Resolve new executor's script path & MD5 target directory
        resolved_script, script_source, discovered_scripts = _resolve_new_script_path(
            adb, new_package, script_path_override=script_path_override
        )
        target_md5: str | None = None
        target_dir: str | None = None
        target_path: str | None = None
        target_probe: dict[str, Any] | None = None
        target_info: dict[str, Any] | None = None
        target_before_bytes: bytes | None = None
        script_exists: bool | None = None

        if resolved_script:
            script_exists = (
                adb.shell(
                    f"P=$(printf {posix_printf_literal(resolved_script)}); [ -f \"$P\" ] && echo YES || echo NO",
                    timeout=8,
                ).strip()
                == "YES"
            )
            if not script_exists:
                warnings.append(f"客机上未找到目标脚本文件：{resolved_script}")
            target_md5 = compute_script_config_md5(resolved_script)
            target_dir = f"/storage/emulated/0/Android/data/{new_package}/files/{target_md5}"
            target_path = f"{target_dir}/{ui_config_name}"
            target_probe = _probe_utf8_remote_file(adb, target_dir, ui_config_name)
            if target_probe is not None:
                target_before_bytes = _pull_utf8_remote_file(
                    adb, target_dir, ui_config_name, tmp_dir / "target_before.dat"
                )
                target_info = {
                    "exists": True,
                    "remote_path": target_path,
                    "mtime": target_probe["mtime"],
                    "size_bytes": len(target_before_bytes),
                    "sha256": hashlib.sha256(target_before_bytes).hexdigest(),
                }
                try:
                    tmeta = validate_ui_config_bytes(target_before_bytes)
                    target_info.update({"valid": True, "valid_entries": tmeta["valid_entries"]})
                except Exception as error:
                    target_info.update({"valid": False, "error": str(error)})
            else:
                target_info = {"exists": False, "remote_path": target_path}

        base_report: dict[str, Any] = {
            "ui_config_name": ui_config_name,
            "candidates": candidates_report,
            "selected_source": selected_source,
            "script_path": resolved_script,
            "script_path_source": script_source,
            "script_exists": script_exists,
            "target_md5": target_md5,
            "target": target_info,
            "warnings": warnings,
        }
        if list_only:
            return base_report

        if selected_source is None or source_bytes is None or source_meta is None:
            return {
                **base_report,
                "status": "source_not_found",
                "changed": False,
                "hint": f"未在旧包 {old_package} 下找到有效的 {ui_config_name}；可确认账号是否保存过设置，或用 --ui-config-source 指定。",
            }

        if not resolved_script or not target_dir or not target_path:
            return {
                **base_report,
                "status": script_source,
                "changed": False,
                "discovered_scripts": discovered_scripts,
                "hint": (
                    "新执行器 scripts 目录下存在多份脚本且 executor.xml 未指定 selectedScript，请先选中或传 --script-path。"
                    if script_source == "ambiguous_new_script"
                    else "未在新执行器中找到已推送脚本，请先在控制台推送脚本或传 --script-path。"
                ),
            }

        if script_source == "executor.xml" and script_exists is False:
            return {
                **base_report,
                "status": "selected_script_missing",
                "changed": False,
                "dry_run": not execute,
                "hint": (
                    f"executor.xml 中的 selectedScript（{resolved_script}）在客机上不存在，"
                    "为避免写入错误 MD5 配置目录已阻止迁移；请先在控制台重新推送脚本或显式传 --script-path。"
                ),
            }

        if target_info and target_info.get("exists"):
            if target_info.get("sha256") == source_meta["sha256"]:
                return {
                    **base_report,
                    "status": "already_synced",
                    "changed": False,
                    "dry_run": not execute,
                }
            if not overwrite_ui_config:
                return {
                    **base_report,
                    "status": "target_exists_different",
                    "changed": False,
                    "dry_run": not execute,
                    "hint": "目标目录已存在内容不同的 save_*.dat，默认不覆盖；确认需要覆盖请追加 --overwrite-ui-config。",
                }

        action = "overwrite_existing" if (target_info and target_info.get("exists")) else "copy_new"
        result: dict[str, Any] = {
            **base_report,
            "status": "planned" if not execute else "migrated",
            "action": action,
            "changed": True,
            "dry_run": not execute,
        }
        if not execute:
            return result

        # Execute atomically with local backups and guest SHA-256 readback
        backup_dir.mkdir(parents=True, exist_ok=True)
        backups: dict[str, str] = {}
        source_bak = backup_dir / f"{label}_ui_config_source.dat.bak"
        source_bak.write_bytes(source_bytes)
        backups["source"] = str(source_bak)
        if target_before_bytes is not None:
            target_bak = backup_dir / f"{label}_ui_config_target_before.dat.bak"
            target_bak.write_bytes(target_before_bytes)
            backups["target_before"] = str(target_bak)

        local_stage = tmp_dir / "source_to_push.dat"
        local_stage.write_bytes(source_bytes)
        verified_sha = _push_ui_config_atomically(
            adb,
            local_stage,
            new_package=new_package,
            target_dir=target_dir,
            ui_config_name=ui_config_name,
            expected_sha256=source_meta["sha256"],
        )
        result["backups"] = backups
        result["verified_sha256"] = verified_sha
        return result


def restore_ui_config_instance(
    adb: AdbClient,
    backup_file: Path,
    *,
    new_package: str,
    ui_config_name: str = DEFAULT_UI_CONFIG_NAME,
    script_path_override: str | None = None,
) -> dict[str, Any]:
    new_package = validate_package_name(new_package)
    ui_config_name = validate_ui_config_name(ui_config_name)
    if not backup_file.is_file():
        raise FileNotFoundError(f"UI 配置备份文件不存在：{backup_file}")
    raw = backup_file.read_bytes()
    meta = validate_ui_config_bytes(raw)
    adb.connect()
    resolved_script, script_source, _ = _resolve_new_script_path(
        adb, new_package, script_path_override=script_path_override
    )
    if not resolved_script:
        raise RuntimeError(f"无法解析目标脚本路径（{script_source}），请显式传入 --script-path")
    target_md5 = compute_script_config_md5(resolved_script)
    target_dir = f"/storage/emulated/0/Android/data/{new_package}/files/{target_md5}"
    verified_sha = _push_ui_config_atomically(
        adb,
        backup_file,
        new_package=new_package,
        target_dir=target_dir,
        ui_config_name=ui_config_name,
        expected_sha256=meta["sha256"],
    )
    return {
        "status": "restored",
        "serial": adb.serial,
        "backup": str(backup_file),
        "script_path": resolved_script,
        "target_path": f"{target_dir}/{ui_config_name}",
        "verified_sha256": verified_sha,
        "valid_entries": meta["valid_entries"],
    }


def _summarize_combined_status(
    icon_outcome: dict[str, Any] | None,
    ui_outcome: dict[str, Any] | None,
    *,
    execute: bool,
) -> tuple[str, bool, bool]:
    """Return (overall_status, changed, has_blocker)."""
    steps = [s for s in (icon_outcome, ui_outcome) if s is not None]
    blocker_statuses = {
        "old_icon_not_found",
        "source_not_found",
        "new_script_not_found",
        "ambiguous_new_script",
        "selected_script_missing",
        "target_exists_different",
    }
    changed = any(bool(s.get("changed")) for s in steps)
    has_blocker = any(s.get("status") in blocker_statuses for s in steps)
    if has_blocker and changed:
        return "partial", True, True
    if has_blocker:
        return "needs_attention", False, True
    if changed:
        return ("migrated" if execute else "planned"), True, False
    return "already_aligned", False, False


def process_instance(
    adb: AdbClient,
    label: str,
    *,
    old_package: str,
    old_title: str | None,
    new_package: str,
    new_activity: str | None,
    new_title: str,
    mode: str,
    park_folder_title: str,
    target_slot: tuple[int | None, int, int] | None,
    backup_dir: Path,
    execute: bool,
    list_only: bool,
    skip_icon_slot: bool = False,
    skip_ui_config: bool = False,
    ui_config_name: str = DEFAULT_UI_CONFIG_NAME,
    ui_config_source: str | None = None,
    script_path_override: str | None = None,
    overwrite_ui_config: bool = False,
) -> dict[str, Any]:
    old_package = validate_package_name(old_package)
    new_package = validate_package_name(new_package)
    adb.connect()

    icon_outcome: dict[str, Any] | None = None
    ui_outcome: dict[str, Any] | None = None

    if not skip_icon_slot:
        with tempfile.TemporaryDirectory(prefix=f"ld5-icon-{label}-") as tmp:
            work_db = Path(tmp) / "launcher.db"
            launcher_stopped = False
            launcher_pushed = False
            try:
                if execute and not list_only:
                    owner, file_mode = _read_remote_owner_and_mode(adb)
                    adb.shell(f"am force-stop {LAUNCHER_PACKAGE}", timeout=10)
                    launcher_stopped = True
                    time.sleep(0.5)
                adb.pull(LAUNCHER_DB_REMOTE, work_db)
                if list_only:
                    rows, screens = read_favorites(work_db)
                    icon_outcome = {
                        "screens": screens,
                        "favorites": [r.summary() for r in rows],
                    }
                else:
                    resolved_activity = new_activity
                    if not resolved_activity:
                        resolved_activity = adb.resolve_launcher_activity(new_package) or (
                            DEFAULT_NEW_ACTIVITY if new_package == DEFAULT_NEW_PACKAGE else None
                        )
                    if not resolved_activity:
                        raise RuntimeError(
                            f"客机未安装或无法解析 {new_package} 的启动 Activity，请先安装 APK 或传 --new-activity"
                        )

                    backup_path: Path | None = None
                    if execute:
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        backup_path = backup_dir / f"{label}_launcher.db.bak"
                        shutil.copy2(work_db, backup_path)

                    icon_outcome = migrate_favorites_db(
                        work_db,
                        old_package=old_package,
                        new_package=new_package,
                        new_activity=resolved_activity,
                        new_title=new_title,
                        mode=mode,
                        old_title=old_title,
                        park_folder_title=park_folder_title,
                        target_slot=target_slot,
                        dry_run=not execute,
                    )
                    icon_outcome["resolved_activity"] = resolved_activity
                    if backup_path is not None:
                        icon_outcome["backup"] = str(backup_path)
                    if execute and icon_outcome.get("changed"):
                        _push_db_atomically(adb, work_db, owner, file_mode)
                        launcher_pushed = True
                        time.sleep(2.0)
                        verify_db = Path(tmp) / "verify.db"
                        adb.pull(LAUNCHER_DB_REMOTE, verify_db)
                        verify_rows, _ = read_favorites(verify_db)
                        verified = next((r for r in verify_rows if r.package == new_package), None)
                        expected = icon_outcome["target_slot"]
                        if verified is None or verified.slot != expected:
                            raise RuntimeError(
                                f"重启桌面后复核不一致：期望 {expected}，实际 {verified.slot if verified else None}；"
                                f"可用 --restore \"{backup_path}\" 回滚"
                            )
                        icon_outcome["verified_after_restart"] = verified.summary()
            finally:
                if launcher_stopped and not launcher_pushed:
                    try:
                        adb.shell(
                            "am start -a android.intent.action.MAIN -c android.intent.category.HOME >/dev/null 2>&1",
                            timeout=10,
                        )
                    except RuntimeError:
                        pass

    if not skip_ui_config:
        ui_outcome = migrate_ui_config_on_guest(
            adb,
            label,
            old_package=old_package,
            new_package=new_package,
            ui_config_name=ui_config_name,
            ui_config_source=ui_config_source,
            script_path_override=script_path_override,
            overwrite_ui_config=overwrite_ui_config,
            backup_dir=backup_dir,
            execute=execute,
            list_only=list_only,
        )

    if list_only:
        return {
            "target": label,
            "serial": adb.serial,
            "icon_slot": icon_outcome,
            "ui_config": ui_outcome,
        }

    overall_status, changed, has_blocker = _summarize_combined_status(icon_outcome, ui_outcome, execute=execute)
    return {
        "target": label,
        "serial": adb.serial,
        "status": overall_status,
        "changed": changed,
        "has_blocker": has_blocker,
        "dry_run": not execute,
        "icon_slot": icon_outcome,
        "ui_config": ui_outcome,
    }


def restore_instance(adb: AdbClient, backup_file: Path) -> dict[str, Any]:
    if not backup_file.is_file():
        raise FileNotFoundError(f"备份文件不存在：{backup_file}")
    read_favorites(backup_file)  # integrity check before pushing
    adb.connect()
    owner, file_mode = _read_remote_owner_and_mode(adb)
    adb.shell(f"am force-stop {LAUNCHER_PACKAGE}", timeout=10)
    time.sleep(0.5)
    _push_db_atomically(adb, backup_file, owner, file_mode)
    return {"status": "restored", "serial": adb.serial, "backup": str(backup_file)}


def resolve_adb_exe(install_dir: str | None, adb_arg: str | None) -> str:
    if adb_arg:
        return adb_arg
    if install_dir:
        candidate = Path(install_dir) / "adb.exe"
        if candidate.is_file():
            return str(candidate)
    for known in (r"Y:\Game\LEIDIAN\LDPlayer4\adb.exe", r"D:\Game\LEIDIAN_1\LDPlayer4\adb.exe"):
        if Path(known).is_file():
            return known
    found = shutil.which("adb")
    if found:
        return found
    raise FileNotFoundError("未找到 adb.exe，请通过 --install-dir 或 --adb 指定")


def resolve_ldconsole_exe(install_dir: str | None, adb_exe: str) -> str:
    candidates: list[Path] = []
    if install_dir:
        candidates.append(Path(install_dir) / "ldconsole.exe")
    adb_path = Path(adb_exe)
    if adb_path.parent != Path("."):
        candidates.append(adb_path.parent / "ldconsole.exe")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError("开启 --auto-boot 时未找到 ldconsole.exe，请通过 --install-dir 或 --adb 指向雷电安装目录")


def parse_ldconsole_list2_running(output: str) -> dict[int, bool]:
    running: dict[int, bool] = {}
    for line in output.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        idx = int(parts[0])
        try:
            android_started = int(parts[4])
            dn_pid = int(parts[5])
            vbox_pid = int(parts[6])
        except ValueError:
            continue
        running[idx] = (android_started == 1) or (dn_pid > 0) or (vbox_pid > 0)
    return running


class LdConsoleController:
    """Thread-safe wrapper around ldconsole.exe for --auto-boot rolling migration."""

    def __init__(self, ldconsole_exe: str) -> None:
        self.ldconsole_exe = ldconsole_exe
        self._lock = threading.Lock()

    def _run(self, *args: str, timeout: int = 20) -> str:
        with self._lock:
            proc = subprocess.run(
                [self.ldconsole_exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"ldconsole {' '.join(args)} 失败（rc={proc.returncode}）：{detail}")
        return proc.stdout

    def is_running(self, index: int) -> bool:
        return parse_ldconsole_list2_running(self._run("list2", timeout=15)).get(int(index), False)

    def launch(self, index: int, *, hide: bool = True) -> None:
        argv = ["launch", "--index", str(index)]
        if hide:
            argv.append("--hide")
        self._run(*argv, timeout=30)

    def quit(self, index: int) -> None:
        self._run("quit", "--index", str(index), timeout=20)


def run_with_auto_boot(
    controller: LdConsoleController,
    client: AdbClient,
    index: int,
    label: str,
    *,
    boot_timeout: float,
    hide: bool,
    worker: Any,
) -> dict[str, Any]:
    """Boot VM if offline, wait for sys.boot_completed=1, run worker(), then gracefully shut down if we booted it."""
    was_running = controller.is_running(index)
    auto_booted = False
    if not was_running:
        print(f"[auto-boot] {label}: 启动中...", file=sys.stderr, flush=True)
        controller.launch(index, hide=hide)
        auto_booted = True

    try:
        deadline = time.monotonic() + max(10.0, float(boot_timeout))
        last_error: Exception | None = None
        while True:
            try:
                client.connect()
                break
            except Exception as error:
                last_error = error
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"{label} 在 {int(boot_timeout)}s 内未开机就绪：{last_error}"
                    ) from last_error
                time.sleep(1.5)
        outcome = worker(client)
        outcome["auto_booted"] = auto_booted
        return outcome
    finally:
        if auto_booted:
            shutdown_note = "ok"
            try:
                try:
                    client.shell("sync; setprop sys.powerctl shutdown", timeout=8)
                except Exception:
                    pass
                soft_deadline = time.monotonic() + 10.0
                while time.monotonic() < soft_deadline and controller.is_running(index):
                    time.sleep(1.0)
                if controller.is_running(index):
                    controller.quit(index)
                    hard_deadline = time.monotonic() + 15.0
                    while time.monotonic() < hard_deadline and controller.is_running(index):
                        time.sleep(1.0)
                if controller.is_running(index):
                    shutdown_note = "timeout"
            except Exception as err:
                shutdown_note = f"error:{err}"
            finally:
                try:
                    client.run("disconnect", client.serial, timeout=5, check=False)
                except Exception:
                    pass
            print(f"[auto-boot] {label}: 已关机 ({shutdown_note})", file=sys.stderr, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "一次性手动迁移脚本：在雷电 5 中同步完成「桌面图标槽位接管」与"
            "「旧执行器脚本 UI 配置 save_*.dat 迁移」（默认只读 dry-run，加 --execute 落盘）"
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--indices", help="实例号列表或区间，例如 0 或 0,1,2 或 1-71,73")
    target.add_argument("--serial", help="单个 ADB 设备序列号，例如 127.0.0.1:5555")
    parser.add_argument("--install-dir", help="雷电安装目录（用于定位 adb.exe 与 ldconsole.exe）")
    parser.add_argument("--adb", help="显式指定 adb.exe 路径")
    parser.add_argument("--adb-port", type=int, help="可选独立 ADB 服务端口（默认系统 5037）")
    parser.add_argument("--auto-boot", action="store_true",
                        help="自动拉起未开机的目标实例，迁移完成后自动优雅关机（原已开机的实例不关）")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="并行处理的实例数（默认 1；配合 --auto-boot 批量迁移建议 2-4）")
    parser.add_argument("--boot-timeout", type=float, default=90.0,
                        help="--auto-boot 等待单个实例开机就绪的超时秒数（默认 90）")
    parser.add_argument("--no-hide", action="store_true",
                        help="--auto-boot 启动实例时显示窗口（默认使用 --hide 静默隐藏启动）")
    parser.add_argument("--old-package", default=DEFAULT_OLD_PACKAGE, help=f"旧执行器包名（默认 {DEFAULT_OLD_PACKAGE}）")
    parser.add_argument("--old-title", help="可选旧图标名称兜底匹配")
    parser.add_argument("--new-package", default=DEFAULT_NEW_PACKAGE, help=f"新执行器包名（默认 {DEFAULT_NEW_PACKAGE}）")
    parser.add_argument("--new-activity", help="新执行器主 Activity（留空自动通过 pm 解析）")
    parser.add_argument("--new-title", default=DEFAULT_NEW_TITLE, help=f"新图标名称（默认 {DEFAULT_NEW_TITLE}）")
    parser.add_argument("--mode", choices=("park-folder", "swap", "replace"), default="park-folder",
                        help="park-folder=新图标接管旧槽位并把旧图标收入系统应用文件夹（默认，避免直连机占用代理格子）；swap=互换；replace=覆盖删旧")
    parser.add_argument("--park-folder-title", default="系统应用", help="park-folder 模式下收纳旧图标的桌面文件夹名（默认 系统应用）")
    parser.add_argument("--target-slot", help="找不到旧图标时的兜底目标槽位：cellX,cellY 或 screen:cellX,cellY")
    parser.add_argument("--skip-icon-slot", action="store_true", help="跳过桌面图标槽位迁移（仅迁移 save_*.dat）")
    parser.add_argument("--skip-ui-config", action="store_true", help="跳过脚本 UI 配置 save_*.dat 迁移（仅迁移桌面图标槽位）")
    parser.add_argument("--ui-config-name", default=DEFAULT_UI_CONFIG_NAME,
                        help=f"要迁移的脚本 UI 配置文件名（默认 {DEFAULT_UI_CONFIG_NAME}）")
    parser.add_argument("--ui-config-source", help="显式指定旧 UI 配置在客机内的绝对路径（留空自动扫描旧包 tengine/）")
    parser.add_argument("--script-path", help="显式指定新执行器用于计算 MD5 的脚本绝对路径（留空自动读取 executor.xml）")
    parser.add_argument("--overwrite-ui-config", action="store_true",
                        help="当新执行器目标目录已存在内容不同的 save_*.dat 时允许备份后覆盖（默认保护跳过）")
    parser.add_argument("--backup-dir", help="本地备份目录（默认 data/launcher_icon_backups/<timestamp>）")
    parser.add_argument("--list-only", action="store_true", help="仅只读列出每个目标实例的桌面图标坐标与 UI 配置发现状态")
    parser.add_argument("--execute", action="store_true", help="显式写入客机（不传则为只读 dry-run 预览）")
    parser.add_argument("--restore", help="从本地备份 launcher.db.bak 恢复单个实例的桌面布局（需配合 --execute）")
    parser.add_argument("--restore-ui-config", help="从本地备份 ui_config .bak 恢复单个实例的 save_*.dat（需配合 --execute）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.skip_icon_slot and args.skip_ui_config and not args.restore and not args.restore_ui_config:
        print("错误：--skip-icon-slot 与 --skip-ui-config 不能同时指定", file=sys.stderr)
        return 2
    if args.restore and args.restore_ui_config:
        print("错误：--restore 与 --restore-ui-config 请分开执行", file=sys.stderr)
        return 2
    if args.concurrency < 1:
        print("错误：--concurrency 必须为 >= 1 的整数", file=sys.stderr)
        return 2
    if args.auto_boot and args.serial:
        print("错误：--auto-boot 需要配合 --indices 使用（--serial 无法定位雷电实例号）", file=sys.stderr)
        return 2

    adb_exe = resolve_adb_exe(args.install_dir, args.adb)
    controller: LdConsoleController | None = None
    if args.auto_boot:
        controller = LdConsoleController(resolve_ldconsole_exe(args.install_dir, adb_exe))
    slot = parse_target_slot(args.target_slot) if args.target_slot else None
    backup_dir = Path(args.backup_dir) if args.backup_dir else (
        Path("data") / "launcher_icon_backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
    )

    targets: list[tuple[int | None, str, str]]
    if args.serial:
        targets = [(None, re.sub(r"[^A-Za-z0-9_.-]+", "_", args.serial), args.serial)]
    else:
        targets = [(i, f"vm{i}", f"127.0.0.1:{5555 + 2 * i}") for i in parse_indices(args.indices)]

    if args.restore or args.restore_ui_config:
        if len(targets) != 1:
            print("错误：恢复操作每次只能作用于 1 个目标实例", file=sys.stderr)
            return 2
        if not args.execute:
            print("错误：恢复操作必须同时传入 --execute 确认写回", file=sys.stderr)
            return 2
        _, _, serial = targets[0]
        client = AdbClient(adb_exe, serial, adb_port=args.adb_port)
        if args.restore:
            outcome = restore_instance(client, Path(args.restore))
        else:
            outcome = restore_ui_config_instance(
                client,
                Path(args.restore_ui_config),
                new_package=args.new_package,
                ui_config_name=args.ui_config_name,
                script_path_override=args.script_path,
            )
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
        return 0

    def _run_one(item: tuple[int | None, str, str]) -> dict[str, Any]:
        vm_index, label, serial = item
        client = AdbClient(adb_exe, serial, adb_port=args.adb_port)

        def _invoke(adb_client: AdbClient) -> dict[str, Any]:
            return process_instance(
                adb_client,
                label,
                old_package=args.old_package,
                old_title=args.old_title,
                new_package=args.new_package,
                new_activity=args.new_activity,
                new_title=args.new_title,
                mode=args.mode,
                park_folder_title=args.park_folder_title,
                target_slot=slot,
                backup_dir=backup_dir,
                execute=args.execute,
                list_only=args.list_only,
                skip_icon_slot=args.skip_icon_slot,
                skip_ui_config=args.skip_ui_config,
                ui_config_name=args.ui_config_name,
                ui_config_source=args.ui_config_source,
                script_path_override=args.script_path,
                overwrite_ui_config=args.overwrite_ui_config,
            )

        try:
            if controller is not None and vm_index is not None:
                return run_with_auto_boot(
                    controller,
                    client,
                    vm_index,
                    label,
                    boot_timeout=args.boot_timeout,
                    hide=not args.no_hide,
                    worker=_invoke,
                )
            return _invoke(client)
        except Exception as error:
            return {"target": label, "serial": serial, "status": "error", "error": str(error)}

    total = len(targets)
    completed = 0
    ordered_results: list[dict[str, Any] | None] = [None] * total

    def _log_progress(outcome: dict[str, Any]) -> None:
        nonlocal completed
        completed += 1
        ui_st = (outcome.get("ui_config") or {}).get("status") if isinstance(outcome.get("ui_config"), dict) else None
        extra = f" ui={ui_st}" if ui_st else ""
        print(
            f"[{completed}/{total}] {outcome.get('target')}: status={outcome.get('status')}{extra}",
            file=sys.stderr,
            flush=True,
        )

    workers = min(args.concurrency, max(1, total))
    if workers == 1:
        for pos, item in enumerate(targets):
            outcome = _run_one(item)
            ordered_results[pos] = outcome
            if args.auto_boot or total > 1:
                _log_progress(outcome)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_run_one, item): pos for pos, item in enumerate(targets)}
            for fut in as_completed(future_map):
                pos = future_map[fut]
                outcome = fut.result()
                ordered_results[pos] = outcome
                _log_progress(outcome)

    results = [r for r in ordered_results if r is not None]
    failed = sum(1 for r in results if r.get("status") == "error")
    needs_attention = sum(1 for r in results if r.get("has_blocker"))

    print(
        json.dumps(
            {
                "execute": args.execute,
                "failed": failed,
                "needs_attention": needs_attention,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
