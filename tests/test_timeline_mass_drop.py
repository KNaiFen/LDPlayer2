from __future__ import annotations

import base64
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from backend.timeline_queries import TimelineQueries
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, make_config


def _queries(task_center: TaskCenter, events: OperationalEventStore) -> TimelineQueries:
    return TimelineQueries(
        task_center=task_center, operational_events=events, core_registry=None,
        node_event_limit_max=200, significant_detection_results=set(), significant_detection_skips=set(),
        stuck_detection_types={}, stuck_operational_types={}, stuck_event_types=("other",),
        nearby_detection_seconds=180, stuck_page_limit_max=200, stuck_source_order={"operational": 0, "detection": 1},
        timeline_event_kinds=("launch", "stop_success", "timeout_stop", "reboot", "other"),
        timeline_source_order={"operational": 0, "detection": 1}, timeline_cursor_version=4,
        timeline_page_limit_max=500, query_chunk_size=10,
    )


class TimelineMassDropTests(unittest.TestCase):
    def test_core_drop_is_read_time_merged_and_cursor_pages_keep_same_timestamp_ids(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = make_config(str(root / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            events = OperationalEventStore(root / "events.sqlite3")
            queries = _queries(task_center, events)
            when = datetime.now().replace(microsecond=0) - timedelta(minutes=1)
            for keys in (["default:1"], ["default:1"], ["default:2"]):
                events.record(
                    category="ops", action="core_mass_drop_detected", severity="warning", core_id="default",
                    message="batch drop", when=when,
                    payload={"suddenly_missing": 2, "logical_running": 10, "node_keys": keys},
                )
            first = queries.node_events_response("default", 1, 1, None, None)
            self.assertTrue(first["has_more"])
            self.assertEqual(first["events"][0]["source"], "core")
            self.assertEqual(first["events"][0]["kind"], "core_mass_drop_detected")
            self.assertEqual(first["events"][0]["timeline_kind"], "other")
            self.assertEqual(first["events"][0]["payload"], {
                "association": "core_mass_drop_detected", "suddenly_missing": 2,
                "preview_uploaded": False,
                "logical_running": 10, "node_keys": ["default:1"],
            })
            raw = first["next_cursor"].encode("ascii")
            cursor = json.loads(base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4)))
            second = queries.node_events_response("default", 1, 1, None, cursor)
            self.assertEqual(len(second["events"]), 1)
            self.assertNotEqual(first["events"][0]["id"], second["events"][0]["id"])
            rows = list(queries._iter_operational_timeline_rows(
                "default", 1, start_at=when - timedelta(seconds=1), end_at=when + timedelta(seconds=1), max_id=None,
            ))
            self.assertEqual(len(rows), 2)
            metadata = events.timeline_event_metadata(core_id="default", node_id=1)
            self.assertEqual(metadata["event_count"], 2)
            self.assertEqual(metadata["max_id"], rows[-1]["id"])
            events.record(category="ops", core_id="default", action="launch", message="launch", node_id=1, when=when)
            events.record(category="ops", core_id="default", action="core_mass_drop_detected", node_id=1,
                          message="legacy", when=when, payload={"node_keys": ["default:1"]})
            self.assertEqual(len(queries.node_events_response("default", 1, 5, None, None)["events"]), 4)
            stamp = int(when.timestamp() * 1000)
            window = dict(start_ms=stamp - 1000, end_ms=stamp + 1000, limit=1)
            page = queries.timeline_events_page_response("default", 1, cursor=None, **window)
            self.assertEqual(page["total_count"], 4)
            ids = [page["events"][0]["id"]]
            events.record(category="ops", action="core_mass_drop_detected", core_id="default", message="late",
                          when=when, payload={"node_keys": ["default:1"]})
            while page["has_more"]:
                page = queries.timeline_events_page_response("default", 1, cursor=page["next_cursor"], **window)
                ids.append(page["events"][0]["id"])
            self.assertEqual(set(ids), {"operational:1", "operational:2", "operational:4", "operational:5"})

    def test_preview_skips_closer_core_drop_in_both_time_matching_passes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = make_config(str(root / "metrics.sqlite3"))
        center = TaskCenter(commands=FakeCommands(config), config=config)
        events = OperationalEventStore(root / "events.sqlite3")
        queries = _queries(center, events)
        when = datetime.now().replace(microsecond=0) - timedelta(minutes=2)
        events.record(category="core", action="core_mass_drop_detected", core_id="default", message="drop",
                      when=when, payload={"node_keys": ["default:1", "default:2"]})
        preview = dict(event_preview=True, captured_at=(when + timedelta(seconds=1)).isoformat())
        queries.attach_events_to_preview_items("default", 1, [preview])
        self.assertNotIn("event", preview)
        for node_id, uploaded in ((1, True), (2, False)):
            center.metrics.record_detection_event(
                core_id="default", node_id=node_id, node_key=f"default:{node_id}",
                screenshot_name="reboot.png", previous_screenshot_name=None, result="reboot",
                matched_rule_id="stuck", matched_action="reboot", warning_before=0, warning_after=0,
                need_quit=False, need_reboot=True, need_click=None, skipped_reason=None,
                details={"preview_publish": {"uploaded": uploaded}}, when=when + timedelta(seconds=30),
            )
            flush_sqlite_background_writes()
            item = preview.copy()
            queries.attach_events_to_preview_items("default", node_id, [item])
            self.assertEqual(item["event"]["kind"], "detection_reboot")

    def test_core_drops_and_diagnoses_survive_global_pruning_for_at_least_14_days(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = OperationalEventStore(root / "events.sqlite3", retention=100, prune_interval=200)
        for age in (15, 13):
            for action in ("core_mass_drop_detected", "native_crash_diagnosis", "launch"):
                events.record(category="ops", action=action, core_id="default", message=str(age),
                              node_id=1 if action == "launch" else None, when=datetime.now() - timedelta(days=age))
        for _ in range(101):
            events.record(category="ops", action="noise", message="padding")
        events.prune_timeline_events()
        retained = events.list(core_id="default")
        self.assertEqual([(row["action"], row["message"]) for row in retained],
                         [("native_crash_diagnosis", "13"), ("core_mass_drop_detected", "13")])


if __name__ == "__main__":
    unittest.main()
