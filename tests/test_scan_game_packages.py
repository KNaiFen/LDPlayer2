from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.scan_game_packages import (
    DEFAULT_GAME_PATTERNS,
    build_summary,
    discover_indices_from_install_dir,
    match_game_packages,
    parse_data_app_dir_entries,
    parse_packages_xml_third_party,
    parse_patterns_arg,
    parse_pm_list_packages,
    scan_single_node,
)


class ScanGamePackagesTests(unittest.TestCase):
    def test_parsers_and_matching(self):
        xml_bytes = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b"<packages>"
            b'<package name="com.android.settings" codePath="/system/priv-app/Settings" />'
            b'<package name="com.tanyu.cjhwy.aligames" codePath="/data/app/com.tanyu.cjhwy.aligames-1" />'
            b'<package name="com.github.shadowsocks" codePath="/data/app/com.github.shadowsocks-1" />'
            b"</packages>"
        )
        self.assertEqual(
            parse_packages_xml_third_party(xml_bytes),
            ["com.github.shadowsocks", "com.tanyu.cjhwy.aligames"],
        )
        self.assertEqual(
            parse_data_app_dir_entries([".", "..", "com.tanyu.cjhwy-1", "com.tanyu.cjhwy.m4399-2"]),
            ["com.tanyu.cjhwy", "com.tanyu.cjhwy.m4399"],
        )
        self.assertEqual(
            parse_pm_list_packages("package:com.tanyu.cjhwy\npackage:com.xxexecutor.app\n"),
            ["com.tanyu.cjhwy", "com.xxexecutor.app"],
        )
        self.assertEqual(
            parse_patterns_arg("com.tanyu.cjhwy，com.tanyu.cjhwy.*\ncom.tanyu.cjhwy"),
            ("com.tanyu.cjhwy", "com.tanyu.cjhwy.*"),
        )
        self.assertEqual(
            match_game_packages(
                ["com.github.shadowsocks", "com.xxexecutor.app", "com.tanyu.cjhwy", "com.tanyu.cjhwy.m4399"],
                DEFAULT_GAME_PATTERNS,
            ),
            ["com.tanyu.cjhwy", "com.tanyu.cjhwy.m4399"],
        )

    def test_discover_indices_prefers_config_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx in (0, 1, 4, 73):
                d = root / "vms" / f"leidian{idx}"
                d.mkdir(parents=True)
                (d / "data.vmdk").write_bytes(b"")
            self.assertEqual(discover_indices_from_install_dir(root), [1, 4, 73])
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"nodes": [{"id": 73}, {"id": 4}]}), encoding="utf-8")
            self.assertEqual(discover_indices_from_install_dir(root, config_json=cfg), [4, 73])

    def test_scan_single_node_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx in (1, 4, 73):
                d = root / "vms" / f"leidian{idx}"
                d.mkdir(parents=True)
                (d / "data.vmdk").write_bytes(b"stub")

            fake_map = {
                root / "vms" / "leidian1" / "data.vmdk": {
                    "source": "vmdk_offline",
                    "packages": ["com.tanyu.cjhwy", "com.github.shadowsocks"],
                    "warnings": [],
                },
                root / "vms" / "leidian4" / "data.vmdk": {
                    "source": "vmdk_offline",
                    "packages": ["com.tanyu.cjhwy.aligames"],
                    "warnings": [],
                },
                root / "vms" / "leidian73" / "data.vmdk": {
                    "source": "vmdk_offline",
                    "packages": ["com.tanyu.cjhwy", "com.tanyu.cjhwy.m4399"],
                    "warnings": [],
                },
            }

            with patch("scripts.scan_game_packages.read_packages_from_vmdk", side_effect=lambda p: fake_map[p]):
                rows = [
                    scan_single_node(
                        idx,
                        install_dir=root,
                        patterns=DEFAULT_GAME_PATTERNS,
                        mode="vmdk",
                        running_map={},
                        adb_exe=None,
                        adb_port=None,
                        controller=None,
                        auto_boot=False,
                        boot_timeout=30.0,
                    )
                    for idx in (1, 4, 73)
                ]

            summary = build_summary(rows, DEFAULT_GAME_PATTERNS)
            self.assertEqual(summary["total_nodes"], 3)
            self.assertEqual(summary["by_channel"]["com.tanyu.cjhwy"]["node_ids"], [1])
            self.assertEqual(summary["by_channel"]["com.tanyu.cjhwy.aligames"]["node_ids"], [4])
            self.assertEqual(
                summary["multi_match_nodes"],
                [{"node_id": 73, "matched_games": ["com.tanyu.cjhwy", "com.tanyu.cjhwy.m4399"]}],
            )
            self.assertEqual(summary["no_match_nodes"], [])
            self.assertEqual(summary["error_nodes"], [])


if __name__ == "__main__":
    unittest.main()
