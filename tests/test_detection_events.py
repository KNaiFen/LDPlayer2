from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import cv2
from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.config import (
    ScreenshotDetectionAction,
    ScreenshotDetectionCondition,
    ScreenshotDetectionConfig,
    ScreenshotDetectionRule,
)
from ldplayer2_core.detection import inspect_screenshot_pair_detailed
from ldplayer2_core.image_hash import get_phash
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config, preview_png


class DetectionInspectionTests(unittest.TestCase):
    def test_ignore_rule_is_reported_without_executable_action(self) -> None:
        detection = ScreenshotDetectionConfig(
            regions={"full": (0, 0, 1279, 719)},
            rules=(
                ScreenshotDetectionRule(
                    id="stable_qiyuan",
                    enabled=True,
                    conditions=(
                        ScreenshotDetectionCondition(
                            type="hash_match",
                            region="full",
                            image="now",
                            hashes=("QiYuan",),
                            max_distance=0,
                        ),
                    ),
                    action=ScreenshotDetectionAction(type="ignore"),
                    stop_on_match=True,
                ),
            ),
        )
        with (
            patch("ldplayer2_core.detection.read_screenshot_image"),
            patch("ldplayer2_core.detection.phash_image", return_value="0" * 64),
        ):
            result = inspect_screenshot_pair_detailed(
                "before.png",
                "now.png",
                detection,
                {"QiYuan": "0" * 64},
                {"tili_gift": [770, 650]},
            )

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["matched_rule_id"], "stable_qiyuan")
        self.assertEqual(result["matched_action"], "ignore")
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["matches"][0]["rule_id"], "stable_qiyuan")

    def test_rule_order_prefers_first_stable_match_over_stable_unknown(self) -> None:
        detection = ScreenshotDetectionConfig(
            regions={"full": (0, 0, 1279, 719)},
            rules=(
                ScreenshotDetectionRule(
                    id="stable_qiyuan",
                    enabled=True,
                    conditions=(
                        ScreenshotDetectionCondition(
                            type="image_distance",
                            region="full",
                            min_distance=3,
                            max_distance=6,
                        ),
                        ScreenshotDetectionCondition(
                            type="hash_match",
                            region="full",
                            image="now",
                            hashes=("QiYuan",),
                            max_distance=6,
                        ),
                    ),
                    action=ScreenshotDetectionAction(type="ignore"),
                    stop_on_match=True,
                ),
                ScreenshotDetectionRule(
                    id="stable_unknown",
                    enabled=True,
                    conditions=(
                        ScreenshotDetectionCondition(
                            type="image_distance",
                            region="full",
                            max_distance=6,
                        ),
                    ),
                    action=ScreenshotDetectionAction(type="warn", amount=2),
                    stop_on_match=True,
                ),
            ),
        )

        def fake_phash(path: str, *_coords: int) -> str:
            return "0" * 64 if path == "before.png" else "1" * 64

        def fake_hanming(left: str, right: str) -> int:
            if (left, right) == ("0" * 64, "1" * 64):
                return 4
            if (left, right) == ("1" * 64, "0" * 64):
                return 4
            if left == "1" * 64 and right == "1" * 64:
                return 0
            return 64

        with (
            patch("ldplayer2_core.detection.read_screenshot_image", side_effect=lambda path: path),
            patch("ldplayer2_core.detection.phash_image", side_effect=fake_phash),
            patch("ldplayer2_core.detection.get_hanming", side_effect=fake_hanming),
        ):
            result = inspect_screenshot_pair_detailed(
                "before.png",
                "now.png",
                detection,
                {"QiYuan": "1" * 64},
                {"tili_gift": [770, 650]},
            )

        self.assertEqual(result["matched_rule_id"], "stable_qiyuan")
        self.assertEqual(result["matched_action"], "ignore")
        self.assertEqual(result["actions"], [])
        self.assertEqual([match["rule_id"] for match in result["matches"]], ["stable_qiyuan"])

    def test_invalid_image_or_unknown_region_does_not_match_stuck_rule(self) -> None:
        rule = ScreenshotDetectionRule(
            id="stuck",
            enabled=True,
            conditions=(ScreenshotDetectionCondition(type="image_distance", region="full", max_distance=0),),
            action=ScreenshotDetectionAction(type="reboot"),
            stop_on_match=True,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            before, after = (Path(temp_dir) / name for name in ("前.png", "后.png"))
            before.write_bytes(b"corrupt png")
            after.write_bytes(b"")
            self.assertIsNone(get_phash(str(before)))
            self.assertIsNone(get_phash(str(after)))
            corrupt = inspect_screenshot_pair_detailed(
                str(before), str(after), ScreenshotDetectionConfig(regions={"full": (0, 0, 16, 16)}, rules=(rule,)), {}, {},
            )
            before.write_bytes(preview_png(90))
            after.write_bytes(before.read_bytes())
            missing_region = inspect_screenshot_pair_detailed(
                str(before), str(after), ScreenshotDetectionConfig(regions={}, rules=(rule,)), {}, {},
            )

        for result in (corrupt, missing_region):
            self.assertEqual(result["status"], "no_match")
            self.assertEqual(result["actions"], [])

    def test_inspection_decodes_each_unicode_path_once_across_multiple_regions(self) -> None:
        rule = ScreenshotDetectionRule(
            id="stuck",
            enabled=True,
            conditions=tuple(
                ScreenshotDetectionCondition(type="image_distance", region=name, max_distance=0)
                for name in ("left", "right")
            ),
            action=ScreenshotDetectionAction(type="reboot"),
            stop_on_match=True,
        )
        detection = ScreenshotDetectionConfig(regions={"left": (0, 0, 16, 16), "right": (16, 0, 32, 16)}, rules=(rule,))
        with tempfile.TemporaryDirectory() as temp_dir:
            before, after = (Path(temp_dir) / name for name in ("前.png", "后.png"))
            png = preview_png(90)
            before.write_bytes(png)
            after.write_bytes(png)
            self.assertIsNotNone(get_phash(str(before)))
            with patch("ldplayer2_core.image_hash.cv2.imdecode", wraps=cv2.imdecode) as decode:
                result = inspect_screenshot_pair_detailed(str(before), str(after), detection, {}, {})

        self.assertEqual(result["actions"], [{"type": "reboot", "rule_id": "stuck"}])
        self.assertEqual(decode.call_count, 2)

class DetectionEventStoreTests(unittest.TestCase):
    def test_detection_events_are_pruned_per_node_and_listed_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(Path(temp_dir) / "metrics.sqlite3")
            base = datetime(2026, 5, 31, 10, 0)
            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO node_detection_events (
                        created_at, core_id, node_id, node_key, screenshot_name, result, details
                    ) VALUES (?, 'default', ?, ?, ?, 'warned', '{}')
                    """,
                    [
                        (base.isoformat(), 2, "default:2", "other-node"),
                        *[
                            ((base + timedelta(minutes=index)).isoformat(), 1, "default:1", f"1_{index}")
                            for index in range(500)
                        ],
                    ],
                )
            for index in range(500, 505):
                store.record_detection_event(
                    core_id="default",
                    node_id=1,
                    node_key="default:1",
                    screenshot_name=f"1_{index}",
                    previous_screenshot_name=f"1_{index - 1}" if index else None,
                    result="warned",
                    matched_rule_id="stable_unknown",
                    matched_action="warn",
                    warning_before=0,
                    warning_after=1,
                    need_quit=False,
                    need_reboot=False,
                    need_click=None,
                    skipped_reason=None,
                    details={"index": index},
                    when=base + timedelta(minutes=index),
                )

            events = store.list_detection_events("default:1", limit=600)
            other_events = store.list_detection_events("default:2", limit=600)

        self.assertEqual(len(events), 500)
        self.assertEqual(events[0]["screenshot_name"], "1_504")
        self.assertEqual(events[-1]["screenshot_name"], "1_5")
        self.assertEqual(events[0]["details"]["index"], 504)
        self.assertEqual([event["screenshot_name"] for event in other_events], ["other-node"])

    def test_detection_events_endpoint_requires_auth_and_filters_node(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="1_120",
                previous_screenshot_name="1_0",
                result="ignored",
                matched_rule_id="stable_qiyuan",
                matched_action="ignore",
                warning_before=1,
                warning_after=0,
                need_quit=False,
                need_reboot=False,
                need_click=None,
                skipped_reason=None,
                details={"distance": 4},
                when=datetime(2026, 5, 31, 12, 0, 0),
            )
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=1,
                node_key="default:1",
                screenshot_name="1_090",
                previous_screenshot_name="1_0",
                result="warned",
                matched_rule_id="stable_unknown",
                matched_action="warn",
                warning_before=0,
                warning_after=1,
                need_quit=False,
                need_reboot=False,
                need_click=None,
                skipped_reason=None,
                details={"distance": 8},
                when=datetime(2026, 5, 31, 11, 0, 0),
            )
            task_center.metrics.record_detection_event(
                core_id="default",
                node_id=2,
                node_key="default:2",
                screenshot_name="2_120",
                previous_screenshot_name="2_0",
                result="warned",
                matched_rule_id="stable_unknown",
                matched_action="warn",
                warning_before=0,
                warning_after=1,
                need_quit=False,
                need_reboot=False,
                need_click=None,
                skipped_reason=None,
                details={},
            )

            with patch.object(api, "task_center", task_center):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    anon = client.get("/cores/default/nodes/1/detection-events")
                    headers = auth_headers(client)
                    response = client.get("/cores/default/nodes/1/detection-events?limit=200", headers=headers)
                    page = client.get("/cores/default/nodes/1/detection-events?limit=1", headers=headers)
                    older = client.get(
                        "/cores/default/nodes/1/detection-events?limit=1&before=2026-05-31T12:00:00",
                        headers=headers,
                    )

        self.assertEqual(anon.status_code, 401)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(older.status_code, 200, older.text)
        body = response.json()
        self.assertEqual(body["node_key"], "default:1")
        self.assertEqual(body["limit"], 100)
        self.assertEqual(len(body["events"]), 2)
        self.assertEqual(body["events"][0]["matched_action"], "ignore")
        page_body = page.json()
        self.assertTrue(page_body["has_more"])
        self.assertEqual(page_body["next_before"], "2026-05-31T12:00:00")
        older_body = older.json()
        self.assertFalse(older_body["has_more"])
        self.assertEqual(older_body["next_before"], "2026-05-31T11:00:00")
        self.assertEqual(older_body["events"][0]["screenshot_name"], "1_090")


if __name__ == "__main__":
    unittest.main()
