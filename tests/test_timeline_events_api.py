from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api, timeline_queries
from ldplayer2_core import remote_commands
from ldplayer2_core.config import load_raw_config, parse_config
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config, preview_jpeg, preview_png


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _record_detection(
    store: DailyMetricsStore,
    *,
    result: str,
    when: datetime,
    screenshot_name: str,
) -> None:
    store.record_detection_event(
        core_id="default",
        node_id=1,
        node_key="default:1",
        screenshot_name=screenshot_name,
        previous_screenshot_name=None,
        result=result,
        matched_rule_id="timeline_rule",
        matched_action="reboot" if result in {"threshold_reboot", "reboot"} else "quit_success",
        warning_before=0,
        warning_after=0,
        need_quit=result == "quit_success",
        need_reboot=result in {"threshold_reboot", "reboot"},
        need_click=None,
        skipped_reason=None,
        details={"captured_at": when.isoformat()},
        when=when,
    )


class TimelineEventsApiTests(unittest.TestCase):
    def test_preview_history_attaches_events_to_event_images_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(str(root / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(root / "operational.sqlite3", retention=100)
            with patch.object(remote_commands, "PROJECT_ROOT", root):
                registry = remote_commands.RemoteCoreRegistry(config=config)

            base = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
            times = [base + timedelta(seconds=30 * index) for index in range(5)]
            expected_events = {}
            for index, result, kind, label, action in (
                (1, "reboot", "reboot", "重启", "reboot"),
                (3, "quit_success", "stop_success", "停止", "quit_success"),
            ):
                # A different time and an explicit offset force timestamp matching against the naive preview time.
                when = (times[index] + timedelta(seconds=3)).astimezone()
                screenshot_name = f"1_{result}"
                _record_detection(task_center.metrics, result=result, when=when, screenshot_name=screenshot_name)
                expected_events[index] = {
                    "label": label,
                    "timeline_kind": kind,
                    "created_at": when.isoformat(),
                    "summary": f"卡死检测：{label} · 规则 timeline_rule · 动作 {action}",
                    "screenshot_name": screenshot_name,
                    "rule_id": "timeline_rule",
                }

            async def save_previews():
                for index, captured_at in enumerate(times):
                    is_event = index in expected_events
                    await registry.save_preview(
                        "default", 1, preview_png(index) if is_event else preview_jpeg(index),
                        content_type="image/png" if is_event else "image/jpeg",
                        captured_at=captured_at, event_preview=is_event,
                    )

            asyncio.run(save_previews())
            with (
                patch.object(api, "config", config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "core_registry", registry),
                patch.object(api, "operational_events", store),
                TestClient(api.app) as client,
            ):
                headers = auth_headers(client)
                url = "/cores/default/nodes/1/preview/history"

                def read_history(suffix="", **params):
                    response = client.get(url + suffix, headers=headers, params=params)
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.json()

                def assert_preview(item, index):
                    self.assertEqual(item["captured_at"], times[index].isoformat())
                    self.assertIs(item["event_preview"], index in expected_events)
                    if index in expected_events:
                        expected = expected_events[index]
                        self.assertIn("event", item)
                        self.assertEqual({key: item["event"][key] for key in expected}, expected)
                    else:
                        self.assertNotIn("event", item)

                legacy = read_history()["items"]
                self.assertEqual(len(legacy), len(times))
                by_time = {item["captured_at"]: item for item in legacy}
                ids = []
                for index, captured_at in enumerate(times):
                    item = by_time[captured_at.isoformat()]
                    assert_preview(item, index)
                    ids.append(item["id"])

                window = {"start_ms": _ms(times[0]), "end_ms": _ms(times[-1])}
                page = read_history(**window, limit=2)
                for start, end in ((0, 2), (2, 4), (4, 5)):
                    self.assertEqual([item["id"] for item in page["items"]], ids[start:end])
                    for index, item in enumerate(page["items"], start):
                        assert_preview(item, index)
                    if end < len(times):
                        self.assertTrue(page["next_cursor"])
                        page = read_history(**window, limit=2, cursor=page["next_cursor"])
                self.assertIsNone(page["next_cursor"])

                summary = read_history("/summary", **window, bucket_count=5)
                for key, indices in (("regular_item", (0, 2, 4)), ("event_item", (1, 3))):
                    items = [bucket[key] for bucket in summary["buckets"] if bucket[key] is not None]
                    self.assertEqual([item["id"] for item in items], [ids[index] for index in indices])
                    for item, index in zip(items, indices):
                        assert_preview(item, index)

                for index, image_id in enumerate(ids):
                    with self.subTest(index=index):
                        assert_preview(read_history("/nearest", target_ms=_ms(times[index]))["item"], index)
                        context = read_history(f"/{image_id}/context")
                        assert_preview(context["item"], index)
                        if index > 0:
                            assert_preview(context["previous"], index - 1)
                        if index < len(times) - 1:
                            assert_preview(context["next"], index + 1)

                with (
                    patch.object(timeline_queries.TimelineQueries, "_timeline_events_for_node") as event_query,
                    patch.object(timeline_queries.TimelineQueries, "_timeline_page_snapshot") as event_snapshot,
                ):
                    regular = read_history(**window, event_preview=False)["items"]
                    self.assertEqual([item["id"] for item in regular], [ids[0], ids[2], ids[4]])
                    for item, index in zip(regular, (0, 2, 4)):
                        assert_preview(item, index)
                    middle_ms = _ms(times[2])
                    bucket, = read_history("/summary", start_ms=middle_ms - 1, end_ms=middle_ms + 1,
                                           bucket_count=1)["buckets"]
                    self.assertIsNone(bucket["event_item"])
                    assert_preview(bucket["regular_item"], 2)
                    assert_preview(read_history("/nearest", target_ms=middle_ms, event_preview=False)["item"], 2)
                    context = read_history(f"/{ids[2]}/context", event_preview=False)
                    for key, index in (("previous", 0), ("item", 2), ("next", 4)):
                        assert_preview(context[key], index)
                    event_query.assert_not_called()
                    event_snapshot.assert_not_called()

    def test_summary_and_cursor_page_merge_only_timeline_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=100)
            base = datetime(2026, 7, 10, 8, 0, 0)

            store.record(
                category="node",
                action="scheduler_launch",
                message="launch",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base,
            )
            store.record(
                category="node",
                action="scheduler_timeout_stop",
                message="timeout",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base + timedelta(minutes=10),
            )
            _record_detection(
                task_center.metrics,
                result="threshold_reboot",
                when=base + timedelta(minutes=20),
                screenshot_name="reboot-shot",
            )
            store.record(
                category="node",
                action="scheduler_reboot",
                message="reboot",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base + timedelta(minutes=20, seconds=30),
            )
            _record_detection(
                task_center.metrics,
                result="quit_success",
                when=base + timedelta(minutes=30),
                screenshot_name="stop-shot",
            )
            for label in ("same-time-a", "same-time-b"):
                store.record(
                    category="node",
                    action="scheduler_launch",
                    message=label,
                    core_id="default",
                    node_id=1,
                    node_key="default:1",
                    when=base + timedelta(minutes=40),
                )
            store.record(
                category="node",
                action="scheduler_click",
                message="not a timeline event",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base + timedelta(minutes=45),
            )
            _record_detection(
                task_center.metrics,
                result="warned",
                when=base + timedelta(minutes=50),
                screenshot_name="warning-shot",
            )

            start_ms = _ms(base - timedelta(minutes=1))
            end_ms = _ms(base + timedelta(hours=1))
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    summary = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events/summary"
                            f"?start_ms={start_ms}&end_ms={end_ms}&bucket_count=8"
                        ),
                        headers=headers,
                    )
                    store.record(
                        category="node",
                        action="scheduler_launch",
                        message="outside frozen window",
                        core_id="default",
                        node_id=1,
                        node_key="default:1",
                        when=base + timedelta(hours=2),
                    )
                    updated_summary = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events/summary"
                            f"?start_ms={start_ms}&end_ms={end_ms}&bucket_count=8"
                        ),
                        headers=headers,
                    )
                    pages: list[dict[str, object]] = []
                    cursor = None
                    while True:
                        suffix = f"&cursor={cursor}" if cursor else ""
                        response = client.get(
                            (
                                "/cores/default/nodes/1/timeline/events"
                                f"?start_ms={start_ms}&end_ms={end_ms}&limit=2{suffix}"
                            ),
                            headers=headers,
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        body = response.json()
                        pages.append(body)
                        cursor = body["next_cursor"]
                        if not body["has_more"]:
                            break
                    store.record(
                        category="node",
                        action="scheduler_launch",
                        message="invalidate page cursor",
                        core_id="default",
                        node_id=1,
                        node_key="default:1",
                        when=base + timedelta(hours=3),
                    )
                    stable_cursor = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events"
                            f"?start_ms={start_ms}&end_ms={end_ms}&limit=2&cursor={pages[0]['next_cursor']}"
                        ),
                        headers=headers,
                    )
                    wrong_range = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events"
                            f"?start_ms={start_ms}&end_ms={end_ms + 1}&limit=2&cursor={pages[0]['next_cursor']}"
                        ),
                        headers=headers,
                    )
                    wrong_node = client.get(
                        (
                            "/cores/default/nodes/2/timeline/events"
                            f"?start_ms={start_ms}&end_ms={end_ms}&limit=2&cursor={pages[0]['next_cursor']}"
                        ),
                        headers=headers,
                    )
                    invalid_bucket_count = client.get(
                        "/cores/default/nodes/1/timeline/events/summary?bucket_count=0",
                        headers=headers,
                    )
                    missing_summary_range = client.get(
                        "/cores/default/nodes/1/timeline/events/summary?bucket_count=8",
                        headers=headers,
                    )
                    old_events = client.get("/cores/default/nodes/1/events?limit=200", headers=headers)

        self.assertEqual(summary.status_code, 200, summary.text)
        summary_body = summary.json()
        self.assertEqual(summary_body["total_count"], 6)
        self.assertEqual(
            summary_body["counts"],
            {"launch": 3, "stop_success": 1, "timeout_stop": 1, "reboot": 1, "other": 0},
        )
        self.assertTrue(summary_body["revision"])
        self.assertEqual(updated_summary.status_code, 200, updated_summary.text)
        self.assertEqual(updated_summary.json()["total_count"], 6)
        self.assertNotEqual(updated_summary.json()["revision"], summary_body["revision"])
        self.assertEqual(updated_summary.json()["history_end_ms"], _ms(base + timedelta(hours=2)))
        self.assertTrue(summary_body["buckets"])
        self.assertLessEqual(len(summary_body["buckets"]), 8)
        self.assertEqual(
            sum(sum(bucket["counts"].values()) for bucket in summary_body["buckets"]),
            6,
        )
        for bucket in summary_body["buckets"]:
            self.assertEqual(set(bucket["counts"]), {"launch", "stop_success", "timeout_stop", "reboot", "other"})
            self.assertEqual(set(bucket["representatives"]), set(bucket["counts"]))
            self.assertGreater(sum(bucket["counts"].values()), 0)

        events = [event for page in pages for event in page["events"]]
        self.assertTrue(all(page["total_count"] == 6 for page in pages))
        self.assertEqual(len(events), 6)
        self.assertNotIn("detection:1", {event["id"] for event in events})
        self.assertIn("detection:2", {event["id"] for event in events})
        same_time_ids = [event["id"] for event in events if event["created_at"] == (base + timedelta(minutes=40)).isoformat()]
        self.assertEqual(same_time_ids, sorted(same_time_ids, key=lambda value: int(value.split(":", 1)[1])))
        reboot = next(event for event in events if event["timeline_kind"] == "reboot")
        self.assertEqual(reboot["payload"]["screenshot_name"], "reboot-shot")
        self.assertEqual(stable_cursor.status_code, 200, stable_cursor.text)
        self.assertEqual(wrong_range.status_code, 422, wrong_range.text)
        self.assertEqual(wrong_node.status_code, 422, wrong_node.text)
        self.assertEqual(invalid_bucket_count.status_code, 422, invalid_bucket_count.text)
        self.assertEqual(missing_summary_range.status_code, 422, missing_summary_range.text)
        self.assertEqual(old_events.status_code, 200, old_events.text)

    def test_cursor_keeps_first_request_snapshot_across_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=100)
            base = datetime(2026, 7, 10, 8, 0, 0)
            expected_ids: set[str] = set()
            for index, minute in enumerate((5, 10, 15, 20), start=1):
                event = store.record(
                    category="node",
                    action="scheduler_launch",
                    message=f"initial-{index}",
                    core_id="default",
                    node_id=1,
                    node_key="default:1",
                    when=base + timedelta(minutes=minute),
                )
                expected_ids.add(f"operational:{event['id']}")
            _record_detection(
                task_center.metrics,
                result="quit_success",
                when=base + timedelta(minutes=25),
                screenshot_name="initial-detection",
            )
            expected_ids.add("detection:1")

            original_list = store.list_timeline_events
            injected_during_read = False
            observed_max_ids: list[int | None] = []

            def list_with_concurrent_write(*args: object, **kwargs: object) -> list[dict[str, object]]:
                nonlocal injected_during_read
                observed_max_ids.append(kwargs.get("max_id") if isinstance(kwargs.get("max_id"), int) else None)
                if not injected_during_read:
                    injected_during_read = True
                    store.record(
                        category="node",
                        action="scheduler_launch",
                        message="inserted-between-metadata-and-read",
                        core_id="default",
                        node_id=1,
                        node_key="default:1",
                        when=base + timedelta(minutes=30),
                    )
                return original_list(*args, **kwargs)

            start_ms = _ms(base)
            end_ms = _ms(base + timedelta(hours=1))
            page_path = (
                "/cores/default/nodes/1/timeline/events"
                f"?start_ms={start_ms}&end_ms={end_ms}&limit=2"
            )
            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                patch.object(store, "list_timeline_events", side_effect=list_with_concurrent_write),
            ):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    first = client.get(page_path, headers=headers)
                    self.assertEqual(first.status_code, 200, first.text)
                    first_body = first.json()

                    store.record(
                        category="node",
                        action="scheduler_launch",
                        message="outside-range-after-snapshot",
                        core_id="default",
                        node_id=1,
                        node_key="default:1",
                        when=base + timedelta(hours=2),
                    )
                    store.record(
                        category="node",
                        action="scheduler_launch",
                        message="inside-range-after-snapshot",
                        core_id="default",
                        node_id=1,
                        node_key="default:1",
                        when=base + timedelta(minutes=35),
                    )
                    _record_detection(
                        task_center.metrics,
                        result="quit_success",
                        when=base + timedelta(minutes=40),
                        screenshot_name="after-snapshot-detection",
                    )

                    pages = [first_body]
                    cursor = first_body["next_cursor"]
                    with (
                        patch.object(
                            store,
                            "timeline_event_metadata",
                            side_effect=AssertionError("cursor pages must not reload operational metadata"),
                        ),
                        patch.object(
                            task_center.metrics,
                            "timeline_detection_event_metadata",
                            side_effect=AssertionError("cursor pages must not reload detection metadata"),
                        ),
                    ):
                        while cursor:
                            response = client.get(f"{page_path}&cursor={cursor}", headers=headers)
                            self.assertEqual(response.status_code, 200, response.text)
                            body = response.json()
                            pages.append(body)
                            cursor = body["next_cursor"]

        events = [event for page in pages for event in page["events"]]
        self.assertTrue(injected_during_read)
        self.assertTrue(observed_max_ids)
        self.assertTrue(all(max_id == 4 for max_id in observed_max_ids))
        self.assertTrue(all(page["revision"] == pages[0]["revision"] for page in pages))
        self.assertTrue(all(page["total_count"] == 5 for page in pages))
        self.assertEqual({event["id"] for event in events}, expected_ids)
        self.assertEqual(len(events), len({event["id"] for event in events}))
        self.assertNotIn(
            "after-snapshot-detection",
            {
                event.get("payload", {}).get("screenshot_name")
                for event in events
                if isinstance(event.get("payload"), dict)
            },
        )
        self.assertFalse(
            {
                "inserted-between-metadata-and-read",
                "outside-range-after-snapshot",
                "inside-range-after-snapshot",
            }
            & {event["message"] for event in events}
        )

    def test_daily_occurrence_replays_midnight_prefix_and_dedup_on_single_item_pages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=100)
            midnight = datetime(2026, 7, 10)

            def record(action: str, seconds: int) -> str:
                event = store.record(
                    category="node", action=action, message=action, core_id="default", node_id=1,
                    node_key="default:1", when=midnight + timedelta(seconds=seconds),
                )
                return f"operational:{event['id']}"

            record("scheduler_launch", -3600)
            record("scheduler_reboot", -1500)
            launch = record("scheduler_launch", -900)
            same_time_launch = record("scheduler_launch", -900)
            reboot = record("scheduler_reboot", -30)
            next_launch = record("scheduler_launch", 60)
            next_reboot = record("scheduler_reboot", 210)
            for seconds in (-210, 30, 540):
                _record_detection(
                    task_center.metrics, result="threshold_reboot",
                    when=midnight + timedelta(seconds=seconds), screenshot_name=f"reboot-{seconds}",
                )

            params = {
                "start_ms": _ms(midnight - timedelta(minutes=20)),
                "end_ms": _ms(midnight + timedelta(minutes=10)),
            }
            path = "/cores/default/nodes/1/timeline/events"
            with (
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", store),
                TestClient(api.app, raise_server_exceptions=False) as client,
            ):
                headers = auth_headers(client)
                summary_response = client.get(f"{path}/summary", params={**params, "bucket_count": 128}, headers=headers)
                self.assertEqual(summary_response.status_code, 200, summary_response.text)
                summary = summary_response.json()
                first = client.get(path, params={**params, "limit": 1}, headers=headers)
                self.assertEqual(first.status_code, 200, first.text)
                pages = [first.json()]
                # A backdated write belongs to the same day but is outside the cursor's snapshot.
                record("scheduler_launch", -2700)
                while pages[-1]["has_more"]:
                    response = client.get(path, params={**params, "limit": 1, "cursor": pages[-1]["next_cursor"]}, headers=headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    pages.append(response.json())

        expected = [(launch, 2), (same_time_launch, 3), (reboot, 2), (next_launch, 1), (next_reboot, 1), ("detection:3", 2)]
        self.assertEqual(
            [(event["id"], event["daily_occurrence_index"]) for page in pages for event in page["events"]],
            expected,
        )
        self.assertEqual(summary["total_count"], len(expected))
        self.assertEqual(summary["counts"], {"launch": 3, "stop_success": 0, "timeout_stop": 0, "reboot": 3, "other": 0})
        self.assertTrue(all(page["total_count"] == len(expected) for page in pages))
        self.assertTrue(all(page["revision"] == pages[0]["revision"] for page in pages))
        representatives = {
            event["id"]: event["daily_occurrence_index"]
            for bucket in summary["buckets"] for event in bucket["representatives"].values() if event is not None
        }
        self.assertEqual(representatives, {event_id: count for event_id, count in expected if event_id != same_time_launch})

    def test_exact_180_second_dedup_uses_neighbors_across_window_edges(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=100)
            window_start = datetime(2026, 7, 10, 8, 0, 0)
            window_end = window_start + timedelta(minutes=10)

            _record_detection(
                task_center.metrics,
                result="threshold_reboot",
                when=window_start - timedelta(seconds=180),
                screenshot_name="before-window-boundary",
            )
            canonical_start = store.record(
                category="node",
                action="scheduler_reboot",
                message="canonical-at-window-start",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=window_start,
            )
            _record_detection(
                task_center.metrics,
                result="quit_success",
                when=window_end,
                screenshot_name="inside-window-boundary",
            )
            store.record(
                category="node",
                action="scheduler_stop_success",
                message="canonical-after-window-end",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=window_end + timedelta(seconds=180),
            )

            start_ms = _ms(window_start)
            end_ms = _ms(window_end)
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    page = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events"
                            f"?start_ms={start_ms}&end_ms={end_ms}&limit=10"
                        ),
                        headers=headers,
                    )
                    summary = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events/summary"
                            f"?start_ms={start_ms}&end_ms={end_ms}&bucket_count=4"
                        ),
                        headers=headers,
                    )
                    next_window = client.get(
                        (
                            "/cores/default/nodes/1/timeline/events"
                            f"?start_ms={end_ms + 1}&end_ms={_ms(window_end + timedelta(minutes=10))}&limit=10"
                        ),
                        headers=headers,
                    )

        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(next_window.status_code, 200, next_window.text)
        self.assertEqual(page.json()["total_count"], 1)
        self.assertEqual(summary.json()["total_count"], 1)
        event = page.json()["events"][0]
        self.assertEqual(event["id"], f"operational:{canonical_start['id']}")
        self.assertEqual(event["payload"]["screenshot_name"], "before-window-boundary")
        self.assertNotIn("detection:2", {item["id"] for item in page.json()["events"]})
        self.assertEqual(next_window.json()["total_count"], 1)
        next_event = next_window.json()["events"][0]
        self.assertEqual(next_event["message"], "canonical-after-window-end")
        self.assertEqual(next_event["payload"]["screenshot_name"], "inside-window-boundary")

    def test_auth_millisecond_boundary_and_dedup_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3", retention=100)
            base = datetime(2026, 7, 10, 8, 0, 0)

            _record_detection(
                task_center.metrics,
                result="threshold_reboot",
                when=base + timedelta(seconds=10),
                screenshot_name="dedup-at-180",
            )
            store.record(
                category="node",
                action="scheduler_reboot",
                message="dedup exact boundary",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base + timedelta(seconds=190),
            )
            _record_detection(
                task_center.metrics,
                result="quit_success",
                when=base + timedelta(seconds=300),
                screenshot_name="kept-at-181",
            )
            store.record(
                category="node",
                action="scheduler_stop_success",
                message="outside dedup boundary",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=base + timedelta(seconds=481),
            )
            same_time = base + timedelta(seconds=240)
            _record_detection(
                task_center.metrics,
                result="quit_success",
                when=same_time,
                screenshot_name="same-time-detection",
            )
            store.record(
                category="node",
                action="scheduler_launch",
                message="same time different kind",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=same_time,
            )
            end_at = base + timedelta(minutes=10)
            store.record(
                category="node",
                action="scheduler_launch",
                message="inside final millisecond",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=end_at + timedelta(microseconds=500),
            )
            store.record(
                category="node",
                action="scheduler_launch",
                message="outside final millisecond",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=end_at + timedelta(milliseconds=1),
            )

            start_ms = _ms(base)
            end_ms = _ms(end_at)
            summary_path = (
                "/cores/default/nodes/1/timeline/events/summary"
                f"?start_ms={start_ms}&end_ms={end_ms}&bucket_count=4"
            )
            page_path = (
                "/cores/default/nodes/1/timeline/events"
                f"?start_ms={start_ms}&end_ms={end_ms}&limit=1"
            )
            with patch.object(api, "task_center", task_center), patch.object(api, "operational_events", store):
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    anonymous_summary = client.get(summary_path)
                    anonymous_page = client.get(page_path)
                    headers = auth_headers(client)
                    summary = client.get(summary_path, headers=headers)
                    events: list[dict[str, object]] = []
                    cursor = None
                    while True:
                        suffix = f"&cursor={cursor}" if cursor else ""
                        response = client.get(f"{page_path}{suffix}", headers=headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        body = response.json()
                        events.extend(body["events"])
                        cursor = body["next_cursor"]
                        if not body["has_more"]:
                            break

        self.assertEqual(anonymous_summary.status_code, 401)
        self.assertEqual(anonymous_page.status_code, 401)
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(summary.json()["total_count"], 6)
        self.assertEqual(summary.json()["history_start_ms"], _ms(base + timedelta(seconds=190)))
        self.assertEqual(
            summary.json()["counts"],
            {"launch": 2, "stop_success": 3, "timeout_stop": 0, "reboot": 1, "other": 0},
        )
        self.assertEqual(sum(sum(bucket["counts"].values()) for bucket in summary.json()["buckets"]), 6)
        self.assertEqual(max(bucket["index"] for bucket in summary.json()["buckets"]), 3)
        event_ids = {str(event["id"]) for event in events}
        self.assertNotIn("detection:1", event_ids, "180 秒边界应由 operational 事件去重")
        self.assertIn("detection:2", event_ids, "181 秒外的 detection 事件不得被去重")
        self.assertEqual(len(events), 6)
        same_time_events = [event for event in events if event["created_at"] == same_time.isoformat()]
        self.assertEqual([str(event["id"]).split(":", 1)[0] for event in same_time_events], ["operational", "detection"])
        self.assertIn("inside final millisecond", {event["message"] for event in events})
        self.assertNotIn("outside final millisecond", {event["message"] for event in events})


class TimelineEventRetentionTests(unittest.TestCase):
    def test_operational_timeline_event_is_protected_beyond_regular_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = OperationalEventStore(
                Path(temp_dir) / "events.sqlite3",
                timeline_event_retention_days=7,
            )
            now = datetime.now().replace(microsecond=0)
            protected = store.record(
                category="node",
                action="scheduler_launch",
                message="protected",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=now - timedelta(days=2),
            )
            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO operational_events (
                        created_at, category, severity, action, message, payload
                    ) VALUES (?, 'config', 'info', 'noise', ?, '{}')
                    """,
                    [
                        ((now + timedelta(seconds=index)).isoformat(), f"noise {index}")
                        for index in range(5001)
                    ],
                )
            store.set_timeline_event_retention_days(7)
            store.prune_timeline_events()

            before = store.list(limit=6000, max_limit=6000)
            store.set_timeline_event_retention_days(1)
            before_prune = store.list(limit=6000, max_limit=6000)
            store.prune_timeline_events()
            after = store.list(limit=6000, max_limit=6000)

        self.assertEqual(len(before), 5001)
        self.assertIn(protected["id"], {event["id"] for event in before})
        self.assertIn(protected["id"], {event["id"] for event in before_prune})
        self.assertEqual(len(after), 5000)
        self.assertNotIn(protected["id"], {event["id"] for event in after})

    def test_detection_timeline_event_is_protected_beyond_per_node_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DailyMetricsStore(
                Path(temp_dir) / "metrics.sqlite3",
                timeline_event_retention_days=7,
            )
            now = datetime.now().replace(microsecond=0)
            _record_detection(
                store,
                result="reboot",
                when=now - timedelta(days=2),
                screenshot_name="protected",
            )
            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO node_detection_events (
                        created_at, core_id, node_id, node_key, screenshot_name, result, details
                    ) VALUES (?, 'default', 1, 'default:1', ?, 'warned', '{}')
                    """,
                    [
                        ((now + timedelta(seconds=index)).isoformat(), f"noise-{index}")
                        for index in range(498)
                    ],
                )
            for index in range(498, 501):
                _record_detection(
                    store,
                    result="warned",
                    when=now + timedelta(seconds=index),
                    screenshot_name=f"noise-{index}",
                )

            before = store.list_detection_events("default:1", limit=1000)
            store.set_timeline_event_retention_days(1)
            before_prune = store.list_detection_events("default:1", limit=1000)
            store.prune_timeline_events()
            after = store.list_detection_events("default:1", limit=1000)

            with closing(sqlite3.connect(store.db_path)) as conn, conn:
                indexes = {row[1]: row for row in conn.execute("PRAGMA index_list(node_detection_events)")}
                columns = [
                    row[2]
                    for row in conn.execute(
                        "PRAGMA index_info(idx_node_detection_events_node_created_id_result)"
                    )
                ]

        self.assertEqual(len(before), 501)
        self.assertIn("protected", {event["screenshot_name"] for event in before})
        self.assertIn("protected", {event["screenshot_name"] for event in before_prune})
        self.assertEqual(len(after), 500)
        self.assertNotIn("protected", {event["screenshot_name"] for event in after})
        self.assertIn("idx_node_detection_events_node_created_id_result", indexes)
        self.assertEqual(columns, ["node_key", "created_at", "id", "result"])

    def test_failed_runtime_apply_rolls_back_without_pruning_old_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            previous_config = replace(
                base_config,
                console=replace(base_config.console, timeline_event_retention_days=7),
            )
            next_config = replace(
                previous_config,
                console=replace(previous_config.console, timeline_event_retention_days=1),
            )
            task_center = TaskCenter(commands=FakeCommands(previous_config), config=previous_config)
            operational_store = OperationalEventStore(
                Path(temp_dir) / "operational.sqlite3",
                retention=100,
                timeline_event_retention_days=7,
            )
            now = datetime.now().replace(microsecond=0)
            protected_operational = operational_store.record(
                category="node",
                action="scheduler_launch",
                message="protected operational",
                core_id="default",
                node_id=1,
                node_key="default:1",
                when=now - timedelta(days=2),
            )
            with closing(sqlite3.connect(operational_store.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO operational_events (
                        created_at, category, severity, action, message, payload
                    ) VALUES (?, 'config', 'info', 'noise', ?, '{}')
                    """,
                    [
                        ((now + timedelta(seconds=index)).isoformat(), f"noise {index}")
                        for index in range(101)
                    ],
                )
            with closing(sqlite3.connect(task_center.metrics.db_path)) as conn, conn:
                conn.executemany(
                    """
                    INSERT INTO node_detection_events (
                        created_at, core_id, node_id, node_key, screenshot_name, result, details
                    ) VALUES (?, 'default', 1, 'default:1', ?, ?, '{}')
                    """,
                    [
                        (
                            (now - timedelta(days=2)).isoformat(),
                            "protected detection",
                            "reboot",
                        ),
                        *[
                            (
                                (now + timedelta(seconds=index)).isoformat(),
                                f"noise-{index}",
                                "warned",
                            )
                            for index in range(501)
                        ],
                    ],
                )

            current_raw = {"console": {"timeline_event_retention_days": 7}}
            next_raw = {"console": {"timeline_event_retention_days": 1}}
            writes: list[dict[str, object]] = []

            def update_notification_context(**kwargs: object) -> None:
                if kwargs.get("config") is next_config:
                    raise RuntimeError("runtime context apply failed")

            remote_commands = SimpleNamespace(config=previous_config, paths=previous_config.paths)
            core_registry = SimpleNamespace(config=previous_config)
            core_registry.update_config = lambda value: setattr(core_registry, "config", value)
            notification_service = SimpleNamespace(update_context=update_notification_context)

            with (
                patch.object(api, "config", previous_config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", operational_store),
                patch.object(api, "remote_commands", remote_commands),
                patch.object(api, "core_registry", core_registry),
                patch.object(api, "notification_service", notification_service),
                patch.object(api, "OperationalEventStore") as create_operational_store,
                patch.object(api, "load_raw_config", return_value=current_raw),
                patch.object(
                    api,
                    "write_raw_config",
                    side_effect=lambda raw: writes.append(deepcopy(raw)),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "runtime context apply failed"):
                    asyncio.run(api._apply_staged_config_update_locked(next_raw, next_config))

                self.assertIs(api.config, previous_config)
                self.assertIs(api.operational_events, operational_store)
                self.assertEqual(task_center.metrics.timeline_event_retention_days, 7)
                self.assertEqual(operational_store.timeline_event_retention_days, 7)
                create_operational_store.assert_not_called()

            operational_ids = {
                event["id"]
                for event in operational_store.list(limit=1000, max_limit=1000)
            }
            detection_names = {
                event["screenshot_name"]
                for event in task_center.metrics.list_detection_events("default:1", limit=1000)
            }
            self.assertEqual(writes, [next_raw, current_raw])
            self.assertIn(protected_operational["id"], operational_ids)
            self.assertIn("protected detection", detection_names)

    def test_prune_failure_does_not_fail_committed_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            next_config = replace(
                previous_config,
                console=replace(previous_config.console, timeline_event_retention_days=1),
            )
            task_center = TaskCenter(commands=FakeCommands(previous_config), config=previous_config)
            operational_store = OperationalEventStore(Path(temp_dir) / "operational.sqlite3")
            current_raw = {"console": {"timeline_event_retention_days": 7}}
            next_raw = {"console": {"timeline_event_retention_days": 1}}
            writes: list[dict[str, object]] = []
            remote_commands = SimpleNamespace(config=previous_config, paths=previous_config.paths)
            core_registry = SimpleNamespace(config=previous_config, proxy_status_listener=None)
            core_registry.update_config = lambda value: setattr(core_registry, "config", value)
            notification_service = SimpleNamespace(update_context=lambda **_kwargs: None)

            with (
                patch.object(api, "config", previous_config),
                patch.object(api, "task_center", task_center),
                patch.object(api, "operational_events", operational_store),
                patch.object(api, "remote_commands", remote_commands),
                patch.object(api, "core_registry", core_registry),
                patch.object(api, "notification_service", notification_service),
                patch.object(api, "OperationalEventStore") as create_operational_store,
                patch.object(api, "load_raw_config", return_value=current_raw),
                patch.object(
                    api,
                    "write_raw_config",
                    side_effect=lambda raw: writes.append(deepcopy(raw)),
                ),
                patch.object(task_center, "request_replan") as request_replan,
                patch.object(
                    task_center.metrics,
                    "prune_timeline_events",
                    side_effect=RuntimeError("detection prune failed"),
                ) as prune_detection,
                patch.object(operational_store, "prune_timeline_events") as prune_operational,
                patch.object(api.log, "warning") as warning,
            ):
                asyncio.run(api._apply_staged_config_update_locked(next_raw, next_config))

                self.assertIs(api.config, next_config)
                self.assertIs(api.operational_events, operational_store)
                self.assertEqual(task_center.metrics.timeline_event_retention_days, 1)
                self.assertEqual(operational_store.timeline_event_retention_days, 1)
                create_operational_store.assert_not_called()

            self.assertEqual(writes, [next_raw])
            prune_detection.assert_called_once_with()
            prune_operational.assert_called_once_with()
            request_replan.assert_called_once_with("scheduler config changed")
            self.assertTrue(
                any("failed to prune detection timeline events" in str(call) for call in warning.call_args_list)
            )

    def test_config_default_minimum_and_task_center_application(self) -> None:
        raw = deepcopy(load_raw_config())
        raw["console"].pop("timeline_event_retention_days", None)
        self.assertEqual(parse_config(raw).console.timeline_event_retention_days, 7)
        raw["console"]["timeline_event_retention_days"] = 0
        with self.assertRaisesRegex(ValueError, "timeline_event_retention_days"):
            parse_config(raw)

        with tempfile.TemporaryDirectory() as temp_dir:
            config = make_config(str(Path(temp_dir) / "metrics.sqlite3"))
            config = replace(
                config,
                console=replace(config.console, timeline_event_retention_days=3),
            )
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
        self.assertEqual(task_center.metrics.timeline_event_retention_days, 3)


if __name__ == "__main__":
    unittest.main()
