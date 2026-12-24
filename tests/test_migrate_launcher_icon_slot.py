from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr

from scripts.migrate_launcher_icon_slot import (
    DEFAULT_NEW_ACTIVITY,
    DEFAULT_NEW_PACKAGE,
    DEFAULT_NEW_TITLE,
    DEFAULT_OLD_PACKAGE,
    DEFAULT_UI_CONFIG_NAME,
    LAUNCHER_DB_REMOTE,
    build_launcher_intent,
    compute_script_config_md5,
    main as cli_main,
    migrate_favorites_db,
    migrate_ui_config_on_guest,
    parse_indices,
    parse_selected_script_xml,
    parse_target_slot,
    posix_printf_literal,
    process_instance,
    read_favorites,
    restore_ui_config_instance,
    validate_package_name,
    validate_ui_config_bytes,
    validate_ui_config_name,
)


_LD5_SCHEMA = """
CREATE TABLE android_metadata (locale TEXT);
CREATE TABLE workspaceScreens (_id INTEGER, screenRank INTEGER, modified INTEGER NOT NULL DEFAULT 0);
CREATE TABLE favorites (
  _id INTEGER PRIMARY KEY, title TEXT, intent TEXT, container INTEGER, screen INTEGER,
  cellX INTEGER, cellY INTEGER, spanX INTEGER, spanY INTEGER, itemType INTEGER,
  appWidgetId INTEGER NOT NULL DEFAULT -1, isShortcut INTEGER, iconType INTEGER,
  iconPackage TEXT, iconResource TEXT, icon BLOB, uri TEXT, displayMode INTEGER,
  appWidgetProvider TEXT, modified INTEGER NOT NULL DEFAULT 0, restored INTEGER NOT NULL DEFAULT 0,
  profileId INTEGER DEFAULT 0
);
"""


def _make_db(path: Path, rows: list[tuple]) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_LD5_SCHEMA)
        conn.execute("INSERT INTO workspaceScreens VALUES (3, 0, 1000)")
        for row in rows:
            conn.execute(
                "INSERT INTO favorites (_id, title, intent, container, screen, cellX, cellY, spanX, spanY, "
                "itemType, appWidgetId, iconType, profileId) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, -1, 0, 0)",
                row,
            )
        conn.commit()
    finally:
        conn.close()
    return path


class MigrateLauncherIconSlotTests(unittest.TestCase):
    def test_parsers(self):
        self.assertEqual(parse_indices("0, 2-4, 2"), [0, 2, 3, 4])
        self.assertEqual(parse_target_slot("2,1"), (None, 2, 1))
        self.assertEqual(parse_target_slot("3:1,0"), (3, 1, 0))
        with self.assertRaises(ValueError):
            parse_indices("5-2")
        with self.assertRaises(ValueError):
            parse_target_slot("-1,0")

    def test_swap_existing_icons_and_dry_run_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _make_db(Path(tmp) / "launcher.db", [
                (10, "OldXX", build_launcher_intent(DEFAULT_OLD_PACKAGE, ".Main"), -100, 3, 2, 0, 0),
                (14, "NF Executor", build_launcher_intent(DEFAULT_NEW_PACKAGE, DEFAULT_NEW_ACTIVITY), -100, 3, 4, 1, 0),
            ])
            before_bytes = db.read_bytes()

            preview = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                mode="swap",
                dry_run=True,
            )
            self.assertEqual(preview["status"], "planned")
            self.assertEqual(preview["action"], "swap_existing")
            self.assertEqual(db.read_bytes(), before_bytes)

            applied = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                mode="swap",
                dry_run=False,
            )
            self.assertEqual(applied["status"], "migrated")
            rows, _ = read_favorites(db)
            by_pkg = {r.package: (r.screen, r.cell_x, r.cell_y) for r in rows}
            self.assertEqual(by_pkg[DEFAULT_NEW_PACKAGE], (3, 2, 0))
            self.assertEqual(by_pkg[DEFAULT_OLD_PACKAGE], (3, 4, 1))

            # Second run is idempotent once old slot was moved; checking target_slot is already_aligned
            again = migrate_favorites_db(
                db,
                old_package="com.missing.pkg",
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                target_slot=(3, 2, 0),
                dry_run=False,
            )
            self.assertEqual(again["status"], "already_aligned")
            self.assertFalse(again["changed"])

    def test_replace_in_place_when_new_icon_not_yet_in_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _make_db(Path(tmp) / "launcher.db", [
                (10, "OldXX", build_launcher_intent(DEFAULT_OLD_PACKAGE, ".Main"), -100, 3, 2, 0, 0),
            ])
            applied = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                mode="replace",
                dry_run=False,
            )
            self.assertEqual(applied["action"], "replace_in_place")
            rows, _ = read_favorites(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].package, DEFAULT_NEW_PACKAGE)
            self.assertEqual((rows[0].screen, rows[0].cell_x, rows[0].cell_y), (3, 2, 0))

    def test_swap_inserts_new_icon_and_moves_old_to_free_cell(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _make_db(Path(tmp) / "launcher.db", [
                (1, "系统应用", None, -100, 3, 0, 0, 2),
                (10, "OldXX", build_launcher_intent(DEFAULT_OLD_PACKAGE, ".Main"), -100, 3, 1, 0, 0),
            ])
            applied = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                mode="swap",
                dry_run=False,
            )
            self.assertEqual(applied["action"], "swap_insert_new")
            rows, _ = read_favorites(db)
            by_pkg = {r.package: (r.cell_x, r.cell_y) for r in rows if r.package}
            self.assertEqual(by_pkg[DEFAULT_NEW_PACKAGE], (1, 0))
            self.assertEqual(by_pkg[DEFAULT_OLD_PACKAGE], (2, 0))

    def test_park_folder_moves_old_icon_into_folder_leaving_proxy_slot_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _make_db(Path(tmp) / "launcher.db", [
                (1, "系统应用", None, -100, 3, 0, 0, 2),
                (2, "设置", build_launcher_intent("com.android.settings", ".Settings"), 1, 0, 0, 0, 0),
                (10, "DATGT#QA", build_launcher_intent(DEFAULT_OLD_PACKAGE, ".Splash"), -100, 3, 5, 1, 0),
                (16, "NF Executor", build_launcher_intent(DEFAULT_NEW_PACKAGE, DEFAULT_NEW_ACTIVITY), -100, 3, 1, 0, 0),
            ])
            applied = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                mode="park-folder",
                dry_run=False,
            )
            self.assertEqual(applied["action"], "park_existing")
            rows, _ = read_favorites(db)
            by_pkg = {r.package: (r.container, r.screen, r.cell_x, r.cell_y) for r in rows if r.package}
            self.assertEqual(by_pkg[DEFAULT_NEW_PACKAGE], (-100, 3, 5, 1))
            self.assertEqual(by_pkg[DEFAULT_OLD_PACKAGE], (1, 0, 1, 0))
            desktop_1_0 = [r for r in rows if r.container == -100 and (r.cell_x, r.cell_y) == (1, 0)]
            self.assertEqual(desktop_1_0, [])

    def test_target_slot_fallback_swaps_with_occupant(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _make_db(Path(tmp) / "launcher.db", [
                (12, "Shadowsocks", build_launcher_intent("com.github.shadowsocks", ".MainActivity"), -100, 3, 1, 0, 0),
                (14, "NF Executor", build_launcher_intent(DEFAULT_NEW_PACKAGE, DEFAULT_NEW_ACTIVITY), -100, 3, 3, 0, 0),
            ])
            applied = migrate_favorites_db(
                db,
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=DEFAULT_NEW_ACTIVITY,
                new_title=DEFAULT_NEW_TITLE,
                target_slot=(None, 1, 0),
                dry_run=False,
            )
            self.assertEqual(applied["action"], "swap_existing")
            rows, _ = read_favorites(db)
            by_pkg = {r.package: (r.cell_x, r.cell_y) for r in rows}
            self.assertEqual(by_pkg[DEFAULT_NEW_PACKAGE], (1, 0))
            self.assertEqual(by_pkg["com.github.shadowsocks"], (3, 0))


def _decode_posix_printf(literal: str) -> str:
    assert literal.startswith("'") and literal.endswith("'"), f"unexpected printf literal: {literal}"
    inner = literal[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        if inner[i] == "\\" and i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
            out.append(int(inner[i + 1 : i + 4], 8))
            i += 4
        else:
            out.extend(inner[i].encode("ascii"))
            i += 1
    return out.decode("utf-8")


class FakeGuestAdb:
    """In-memory Android 7.1 guest simulator for testing UI config + icon slot migration."""

    def __init__(self, serial: str = "127.0.0.1:5557") -> None:
        self.serial = serial
        self.files: dict[str, tuple[bytes, int]] = {}
        self.commands: list[str] = []
        self.connected = False

    def put_file(self, path: str, content: bytes, mtime: int = 1700000000) -> None:
        self.files[path] = (content, mtime)

    def connect(self) -> None:
        self.connected = True

    def resolve_launcher_activity(self, package: str) -> str | None:
        if package == DEFAULT_NEW_PACKAGE:
            return DEFAULT_NEW_ACTIVITY
        return None

    def pull(self, remote: str, local: Path) -> None:
        if remote not in self.files:
            raise RuntimeError(f"remote file not found: {remote}")
        local.write_bytes(self.files[remote][0])

    def push(self, local: Path, remote: str) -> None:
        self.files[remote] = (local.read_bytes(), 1700000500)

    def shell(self, command: str, *, timeout: int = 15) -> str:
        self.commands.append(command)
        # Guardrail: Android 7.1 toybox does not guarantee awk
        assert "awk" not in command, f"shell command must not depend on awk: {command}"

        if command.startswith("stat -c '%u:%g %a' "):
            return "10012:10012 660\n"

        if command.startswith(f"am force-stop ") and "mv " in command and LAUNCHER_DB_REMOTE in command:
            remote_tmp = f"{LAUNCHER_DB_REMOTE}.migrating"
            self.files[LAUNCHER_DB_REMOTE] = self.files.pop(remote_tmp)
            return ""

        if command.startswith("am force-stop ") and "mv -f" not in command:
            return ""

        if command.startswith("am start -a android.intent.action.MAIN -c android.intent.category.HOME"):
            return ""

        if command.startswith("rm -f "):
            for token in command.split()[2:]:
                cleaned = token.strip("'\"")
                self.files.pop(cleaned, None)
            return ""

        if "rm -f " in command and command.startswith("D=$(printf "):
            match_d = re.search(r"D=\$\(printf ('[^']*')\)", command)
            match_rm = re.search(r"rm -f ([^\s]+) \"\$D/([^\"]+)\"", command)
            if match_d and match_rm:
                d = _decode_posix_printf(match_d.group(1))
                self.files.pop(match_rm.group(1).strip("'"), None)
                self.files.pop(f"{d}/{match_rm.group(2)}", None)
            return ""

        # Check script existence: P=$(printf ...); [ -f "$P" ] && echo YES || echo NO
        if command.startswith("P=$(printf ") and "echo YES || echo NO" in command:
            lit = re.search(r"P=\$\(printf ('[^']*')\)", command)
            assert lit is not None
            path = _decode_posix_printf(lit.group(1))
            return "YES\n" if path in self.files else "NO\n"

        # Read executor.xml
        if "XML_OK" in command and "XML_MISSING" in command:
            match = re.search(r"\[ -f ([^\s]+) \]", command)
            assert match is not None
            prefs_path = match.group(1)
            if prefs_path in self.files:
                return "XML_OK\n" + self.files[prefs_path][0].decode("utf-8")
            return "XML_MISSING\n"

        # Find scripts under scripts_dir
        if "find " in command and "-maxdepth 2 -type f" in command:
            match = re.search(r"find ([^\s]+) -maxdepth 2 -type f", command)
            assert match is not None
            prefix = match.group(1) + "/"
            found = sorted(p for p in self.files if p.startswith(prefix))
            return "\n".join(found) + ("\n" if found else "")

        # Discover old UI config candidates under tengine/
        if command.startswith("NAME=$(printf ") and "NO_TENGINE" in command:
            lit = re.search(r"NAME=\$\(printf ('[^']*')\)", command)
            assert lit is not None
            name = _decode_posix_printf(lit.group(1))
            m_pri = re.search(r"if \[ -d ([^\s]+) \]; then BASE=", command)
            assert m_pri is not None
            base = m_pri.group(1)
            prefix = base + "/"
            subdirs = sorted({p[len(prefix) :].split("/", 1)[0] for p in self.files if p.startswith(prefix) and "/" in p[len(prefix) :]})
            if not subdirs:
                return "NO_TENGINE\n"
            lines = [f"BASE {base}"]
            for sub in subdirs:
                full = f"{base}/{sub}/{name}"
                if full in self.files:
                    data, mtime = self.files[full]
                    sha = hashlib.sha256(data).hexdigest()
                    lines.append(f"CAND {mtime} {len(data)} {sha} {sub}")
            return "\n".join(lines) + "\n"

        # Probe UTF-8 remote file
        if command.startswith("D=$(printf ") and 'echo "FOUND $S $H"' in command:
            md = re.search(r"D=\$\(printf ('[^']*')\)", command)
            mn = re.search(r"N=\$\(printf ('[^']*')\)", command)
            assert md and mn
            full = f"{_decode_posix_printf(md.group(1))}/{_decode_posix_printf(mn.group(1))}"
            if full not in self.files:
                return "MISSING\n"
            data, mtime = self.files[full]
            return f"FOUND {mtime} {len(data)} {hashlib.sha256(data).hexdigest()}\n"

        # Pull UTF-8 remote file to stage
        if command.startswith("D=$(printf ") and 'cp "$D/$N" ' in command:
            md = re.search(r"D=\$\(printf ('[^']*')\)", command)
            mn = re.search(r"N=\$\(printf ('[^']*')\)", command)
            ms = re.search(r'cp "\$D/\$N" ([^\s]+)$', command)
            assert md and mn and ms
            full = f"{_decode_posix_printf(md.group(1))}/{_decode_posix_printf(mn.group(1))}"
            stage = ms.group(1).strip("'")
            if full not in self.files:
                raise RuntimeError(f"missing source: {full}")
            self.files[stage] = self.files[full]
            return ""

        # Push UI config atomically
        if "mv -f \"$T\" \"$D/$N\"" in command:
            md = re.search(r"D=\$\(printf ('[^']*')\)", command)
            mn = re.search(r"N=\$\(printf ('[^']*')\)", command)
            ms = re.search(r'cp ([^\s]+) "\$T"', command)
            assert md and mn and ms
            full = f"{_decode_posix_printf(md.group(1))}/{_decode_posix_printf(mn.group(1))}"
            stage = ms.group(1).strip("'")
            self.files[full] = self.files[stage]
            return ""

        # Readback sha256sum
        if command.startswith("D=$(printf ") and 'sha256sum "$D/$N"' in command:
            md = re.search(r"D=\$\(printf ('[^']*')\)", command)
            mn = re.search(r"N=\$\(printf ('[^']*')\)", command)
            assert md and mn
            full = f"{_decode_posix_printf(md.group(1))}/{_decode_posix_printf(mn.group(1))}"
            data, _ = self.files[full]
            return f"{hashlib.sha256(data).hexdigest()}  {full}\n"

        raise AssertionError(f"unhandled shell command in FakeGuestAdb: {command}")


class MigrateUiConfigTests(unittest.TestCase):
    SCRIPT_PATH = f"/data/user/0/{DEFAULT_NEW_PACKAGE}/files/scripts/super-evolution.xsp"
    EXPECTED_MD5 = "1d843ff50693f94344882cc8a4794956"
    SAMPLE_OLD_DAT = json.dumps(
        [{"id": "task1", "value": "1"}, {"id": "speed", "value": 2}, {"id": "flag", "value": True}],
        ensure_ascii=False,
    ).encode("utf-8")
    SAMPLE_OTHER_DAT = json.dumps([{"id": "task1", "value": "0"}], ensure_ascii=False).encode("utf-8")

    def _executor_xml(self, script_path: str) -> bytes:
        return (
            '<?xml version="1.0" encoding="utf-8" standalone="yes" ?>\n'
            f'<map><string name="selectedScript">{script_path}</string></map>\n'
        ).encode("utf-8")

    def test_ui_config_helpers_and_validators(self):
        lit = posix_printf_literal(DEFAULT_UI_CONFIG_NAME)
        self.assertTrue(lit.isascii())
        self.assertEqual(_decode_posix_printf(lit), DEFAULT_UI_CONFIG_NAME)

        dash_lit = posix_printf_literal("-weird'name%\\test")
        self.assertTrue(dash_lit.isascii())
        self.assertFalse(dash_lit[1:].startswith("-"))
        self.assertEqual(_decode_posix_printf(dash_lit), "-weird'name%\\test")

        self.assertEqual(compute_script_config_md5(self.SCRIPT_PATH), self.EXPECTED_MD5)
        with self.assertRaises(ValueError):
            compute_script_config_md5("relative/path.xsp")

        self.assertEqual(
            parse_selected_script_xml(self._executor_xml(self.SCRIPT_PATH).decode("utf-8")),
            self.SCRIPT_PATH,
        )
        self.assertIsNone(parse_selected_script_xml("<map></map>"))
        with self.assertRaises(ValueError):
            parse_selected_script_xml("<notmap/>")

        meta = validate_ui_config_bytes(self.SAMPLE_OLD_DAT)
        self.assertEqual(meta["valid_entries"], 3)
        self.assertEqual(meta["invalid_items"], 0)
        for bad in (b"", b"\xff\xfe", b"{not json", b'{"id":"a"}', b'[{"id":"","value":"1"}]'):
            with self.assertRaises(ValueError):
                validate_ui_config_bytes(bad)

        self.assertEqual(validate_package_name(DEFAULT_NEW_PACKAGE), DEFAULT_NEW_PACKAGE)
        with self.assertRaises(ValueError):
            validate_package_name("bad;rm -rf /")
        with self.assertRaises(ValueError):
            validate_ui_config_name("../escape.dat")

    def test_migrate_ui_config_dry_run_then_execute_and_idempotent(self):
        adb = FakeGuestAdb()
        old_base = f"/data/user/0/{DEFAULT_OLD_PACKAGE}/tengine"
        # Newer candidate is corrupted JSON; older candidate is valid -> must skip corrupt & pick valid
        adb.put_file(f"{old_base}/aaaa1111/{DEFAULT_UI_CONFIG_NAME}", b"{corrupt", mtime=1700000900)
        adb.put_file(f"{old_base}/bbbb2222/{DEFAULT_UI_CONFIG_NAME}", self.SAMPLE_OLD_DAT, mtime=1700000800)
        adb.put_file(
            f"/data/user/0/{DEFAULT_NEW_PACKAGE}/shared_prefs/executor.xml",
            self._executor_xml(self.SCRIPT_PATH),
        )
        adb.put_file(self.SCRIPT_PATH, b"XSPDATA")
        expected_target = (
            f"/storage/emulated/0/Android/data/{DEFAULT_NEW_PACKAGE}/files/{self.EXPECTED_MD5}/{DEFAULT_UI_CONFIG_NAME}"
        )

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "bak"
            preview = migrate_ui_config_on_guest(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir,
                execute=False,
            )
            self.assertEqual(preview["status"], "planned")
            self.assertEqual(preview["action"], "copy_new")
            self.assertEqual(preview["target_md5"], self.EXPECTED_MD5)
            self.assertEqual(preview["selected_source"]["dir_name"], "bbbb2222")
            self.assertNotIn(expected_target, adb.files)
            self.assertFalse(backup_dir.exists())

            applied = migrate_ui_config_on_guest(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir,
                execute=True,
            )
            self.assertEqual(applied["status"], "migrated")
            self.assertEqual(applied["verified_sha256"], hashlib.sha256(self.SAMPLE_OLD_DAT).hexdigest())
            self.assertEqual(adb.files[expected_target][0], self.SAMPLE_OLD_DAT)
            self.assertTrue(Path(applied["backups"]["source"]).is_file())

            # Re-running is idempotent
            second = migrate_ui_config_on_guest(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir,
                execute=True,
            )
            self.assertEqual(second["status"], "already_synced")
            self.assertFalse(second["changed"])

    def test_migrate_ui_config_protects_existing_different_target_and_restore(self):
        adb = FakeGuestAdb()
        old_base = f"/data/user/0/{DEFAULT_OLD_PACKAGE}/tengine"
        adb.put_file(f"{old_base}/d9dc3724/{DEFAULT_UI_CONFIG_NAME}", self.SAMPLE_OLD_DAT, mtime=1700000800)
        adb.put_file(
            f"/data/user/0/{DEFAULT_NEW_PACKAGE}/shared_prefs/executor.xml",
            self._executor_xml(self.SCRIPT_PATH),
        )
        adb.put_file(self.SCRIPT_PATH, b"XSPDATA")
        target = (
            f"/storage/emulated/0/Android/data/{DEFAULT_NEW_PACKAGE}/files/{self.EXPECTED_MD5}/{DEFAULT_UI_CONFIG_NAME}"
        )
        adb.put_file(target, self.SAMPLE_OTHER_DAT, mtime=1700000850)

        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "bak"
            blocked = migrate_ui_config_on_guest(
                adb,
                "vm2",
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir,
                execute=True,
            )
            self.assertEqual(blocked["status"], "target_exists_different")
            self.assertFalse(blocked["changed"])
            self.assertEqual(adb.files[target][0], self.SAMPLE_OTHER_DAT)

            overwritten = migrate_ui_config_on_guest(
                adb,
                "vm2",
                old_package=DEFAULT_OLD_PACKAGE,
                new_package=DEFAULT_NEW_PACKAGE,
                overwrite_ui_config=True,
                backup_dir=backup_dir,
                execute=True,
            )
            self.assertEqual(overwritten["status"], "migrated")
            self.assertEqual(overwritten["action"], "overwrite_existing")
            self.assertEqual(adb.files[target][0], self.SAMPLE_OLD_DAT)
            target_before_bak = Path(overwritten["backups"]["target_before"])
            self.assertEqual(target_before_bak.read_bytes(), self.SAMPLE_OTHER_DAT)

            restored = restore_ui_config_instance(
                adb,
                target_before_bak,
                new_package=DEFAULT_NEW_PACKAGE,
            )
            self.assertEqual(restored["status"], "restored")
            self.assertEqual(adb.files[target][0], self.SAMPLE_OTHER_DAT)

    def test_migrate_ui_config_blockers_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "bak"

            # 1. source_not_found
            adb = FakeGuestAdb()
            adb.put_file(self.SCRIPT_PATH, b"XSPDATA")
            res = migrate_ui_config_on_guest(
                adb, "vm3", old_package=DEFAULT_OLD_PACKAGE, new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir, execute=False,
            )
            self.assertEqual(res["status"], "source_not_found")

            # 2. stale selectedScript in executor.xml must block rather than write wrong MD5
            adb2 = FakeGuestAdb()
            adb2.put_file(
                f"/data/user/0/{DEFAULT_OLD_PACKAGE}/tengine/oldhash/{DEFAULT_UI_CONFIG_NAME}",
                self.SAMPLE_OLD_DAT,
            )
            adb2.put_file(
                f"/data/user/0/{DEFAULT_NEW_PACKAGE}/shared_prefs/executor.xml",
                self._executor_xml(f"/data/user/0/{DEFAULT_NEW_PACKAGE}/files/scripts/deleted.xsp"),
            )
            res2 = migrate_ui_config_on_guest(
                adb2, "vm3", old_package=DEFAULT_OLD_PACKAGE, new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir, execute=True,
            )
            self.assertEqual(res2["status"], "selected_script_missing")
            self.assertFalse(res2["changed"])

            # 3. scripts_single_file fallback when executor.xml absent
            adb3 = FakeGuestAdb()
            adb3.put_file(
                f"/data/user/0/{DEFAULT_OLD_PACKAGE}/tengine/oldhash/{DEFAULT_UI_CONFIG_NAME}",
                self.SAMPLE_OLD_DAT,
            )
            adb3.put_file(self.SCRIPT_PATH, b"XSPDATA")
            res3 = migrate_ui_config_on_guest(
                adb3, "vm3", old_package=DEFAULT_OLD_PACKAGE, new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir, execute=False,
            )
            self.assertEqual(res3["status"], "planned")
            self.assertEqual(res3["script_path_source"], "scripts_single_file")
            self.assertEqual(res3["target_md5"], self.EXPECTED_MD5)

            # 4. ambiguous_new_script when two scripts exist and no executor.xml
            adb3.put_file(f"/data/user/0/{DEFAULT_NEW_PACKAGE}/files/scripts/another.xsp", b"XSP2")
            res4 = migrate_ui_config_on_guest(
                adb3, "vm3", old_package=DEFAULT_OLD_PACKAGE, new_package=DEFAULT_NEW_PACKAGE,
                backup_dir=backup_dir, execute=False,
            )
            self.assertEqual(res4["status"], "ambiguous_new_script")

    def test_process_instance_combined_and_skip_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = _make_db(Path(tmp) / "launcher.db", [
                (1, "系统应用", None, -100, 3, 0, 0, 2),
                (10, "OldXX", build_launcher_intent(DEFAULT_OLD_PACKAGE, ".Splash"), -100, 3, 5, 1, 0),
                (16, "NF Executor", build_launcher_intent(DEFAULT_NEW_PACKAGE, DEFAULT_NEW_ACTIVITY), -100, 3, 1, 0, 0),
            ])
            adb = FakeGuestAdb()
            adb.put_file(LAUNCHER_DB_REMOTE, db_path.read_bytes())
            adb.put_file(
                f"/data/user/0/{DEFAULT_OLD_PACKAGE}/tengine/d9dc3724/{DEFAULT_UI_CONFIG_NAME}",
                self.SAMPLE_OLD_DAT,
            )
            adb.put_file(
                f"/data/user/0/{DEFAULT_NEW_PACKAGE}/shared_prefs/executor.xml",
                self._executor_xml(self.SCRIPT_PATH),
            )
            adb.put_file(self.SCRIPT_PATH, b"XSPDATA")

            backup_dir = Path(tmp) / "bak"
            outcome = process_instance(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                old_title=None,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=None,
                new_title=DEFAULT_NEW_TITLE,
                mode="park-folder",
                park_folder_title="系统应用",
                target_slot=None,
                backup_dir=backup_dir,
                execute=True,
                list_only=False,
            )
            self.assertEqual(outcome["status"], "migrated")
            self.assertFalse(outcome["has_blocker"])
            self.assertEqual(outcome["icon_slot"]["status"], "migrated")
            self.assertEqual(outcome["ui_config"]["status"], "migrated")

            # Re-run on already migrated instance: must still restart HOME if launcher was stopped
            adb.commands.clear()
            again = process_instance(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                old_title=None,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=None,
                new_title=DEFAULT_NEW_TITLE,
                mode="park-folder",
                park_folder_title="系统应用",
                target_slot=(3, 5, 1),
                backup_dir=backup_dir,
                execute=True,
                list_only=False,
            )
            self.assertEqual(again["ui_config"]["status"], "already_synced")
            self.assertTrue(
                any("android.intent.category.HOME" in cmd for cmd in adb.commands),
                "HOME must be restarted after force-stopping Launcher3 even when icon slot unchanged",
            )

            # skip_icon_slot touches only UI config
            only_ui = process_instance(
                adb,
                "vm1",
                old_package=DEFAULT_OLD_PACKAGE,
                old_title=None,
                new_package=DEFAULT_NEW_PACKAGE,
                new_activity=None,
                new_title=DEFAULT_NEW_TITLE,
                mode="park-folder",
                park_folder_title="系统应用",
                target_slot=None,
                backup_dir=backup_dir,
                execute=False,
                list_only=False,
                skip_icon_slot=True,
            )
            self.assertIsNone(only_ui["icon_slot"])
            self.assertEqual(only_ui["ui_config"]["status"], "already_synced")

    def test_cli_argument_guards(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--serial", "127.0.0.1:5557", "--skip-icon-slot", "--skip-ui-config"])
        self.assertEqual(rc, 2)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--serial", "127.0.0.1:5557", "--restore", "a.bak", "--restore-ui-config", "b.bak", "--execute"])
        self.assertEqual(rc, 2)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--serial", "127.0.0.1:5557", "--adb", "adb.exe", "--restore-ui-config", "b.bak"])
        self.assertEqual(rc, 2)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--serial", "127.0.0.1:5557", "--auto-boot"])
        self.assertEqual(rc, 2)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli_main(["--indices", "1", "--concurrency", "0"])
        self.assertEqual(rc, 2)

    def test_auto_boot_lifecycle_and_list2_parser(self):
        from scripts.migrate_launcher_icon_slot import (
            parse_ldconsole_list2_running,
            run_with_auto_boot,
        )

        parsed = parse_ldconsole_list2_running(
            "0,雷电模拟器,0,0,0,-1,-1\n"
            "1,雷电模拟器-1,123,456,1,9001,9002\n"
            "2,雷电模拟器-2,0,0,0,0,8888\n"
        )
        self.assertEqual(parsed, {0: False, 1: True, 2: True})

        class FakeController:
            def __init__(self, initially_running: bool):
                self.running = initially_running
                self.launched: list[tuple[int, bool]] = []
                self.quits: list[int] = []

            def is_running(self, index: int) -> bool:
                return self.running

            def launch(self, index: int, *, hide: bool = True) -> None:
                self.launched.append((index, hide))
                self.running = True

            def quit(self, index: int) -> None:
                self.quits.append(index)
                self.running = False

        # Case 1: Offline VM is launched hidden, migrated, then gracefully shut down
        ctrl1 = FakeController(initially_running=False)
        adb1 = FakeGuestAdb()
        original_shell = adb1.shell

        def shutdown_shell(cmd: str, *, timeout: int = 15) -> str:
            if "sys.powerctl shutdown" in cmd:
                ctrl1.running = False
                return ""
            return original_shell(cmd, timeout=timeout)

        adb1.shell = shutdown_shell  # type: ignore[method-assign]
        res1 = run_with_auto_boot(
            ctrl1, adb1, 5, "vm5", boot_timeout=10, hide=True,
            worker=lambda c: {"target": "vm5", "status": "migrated"},
        )
        self.assertTrue(res1["auto_booted"])
        self.assertEqual(ctrl1.launched, [(5, True)])
        self.assertFalse(ctrl1.running)
        self.assertEqual(ctrl1.quits, [])  # graceful shutdown succeeded without needing quit

        # Case 2: Already-running VM is NOT shut down afterwards
        ctrl2 = FakeController(initially_running=True)
        adb2 = FakeGuestAdb()
        res2 = run_with_auto_boot(
            ctrl2, adb2, 6, "vm6", boot_timeout=10, hide=True,
            worker=lambda c: {"target": "vm6", "status": "migrated"},
        )
        self.assertFalse(res2["auto_booted"])
        self.assertEqual(ctrl2.launched, [])
        self.assertTrue(ctrl2.running)
        self.assertEqual(ctrl2.quits, [])


if __name__ == "__main__":
    unittest.main()
