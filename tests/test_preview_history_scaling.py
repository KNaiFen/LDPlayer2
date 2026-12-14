from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from backend import api
from ldplayer2_core.remote_commands import PreviewHistoryStore, _local_timestamp
from tests.helpers import preview_jpeg


def _write_history_jpeg(path: Path, data: bytes, captured_at: datetime) -> None:
    path.write_bytes(data)
    timestamp = _local_timestamp(captured_at)
    os.utime(path, (timestamp, timestamp))


def _history_row(
    core_id: str,
    node_id: int,
    image_id: str,
    captured_at: datetime,
    *,
    event_preview: bool = False,
) -> tuple[object, ...]:
    return (
        core_id,
        node_id,
        image_id,
        captured_at.isoformat(),
        128,
        1 if event_preview else 0,
        f"{image_id}.jpg",
        f"{image_id}.thumb.jpg",
        captured_at.isoformat(),
    )


class PreviewHistoryStoreScalingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = PreviewHistoryStore(Path(self.temp_dir.name) / "preview_history.sqlite3")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_summary_preserves_explicit_window(self) -> None:
        start_at = datetime(2026, 6, 1, 0, 0, 0)
        end_at = start_at + timedelta(days=7)

        summary = self.store.summary(
            "default",
            1,
            start_at=start_at,
            end_at=end_at,
            bucket_count=64,
        )

        self.assertIsNone(summary["history_start_ms"])
        self.assertIsNone(summary["history_end_ms"])
        self.assertEqual(summary["window_start_ms"], int(start_at.timestamp() * 1000))
        self.assertEqual(summary["window_end_ms"], int(end_at.timestamp() * 1000))
        self.assertEqual(summary["total_count"], 0)
        self.assertEqual(len(summary["buckets"]), 64)
        self.assertTrue(all(bucket["regular_count"] == 0 for bucket in summary["buckets"]))

        preset_summary = self.store.summary(
            "default",
            1,
            start_at=None,
            end_at=None,
            bucket_count=64,
            span=timedelta(hours=12),
        )
        self.assertIsInstance(preset_summary["window_start_ms"], int)
        self.assertIsInstance(preset_summary["window_end_ms"], int)
        self.assertEqual(
            preset_summary["window_end_ms"] - preset_summary["window_start_ms"],
            12 * 60 * 60 * 1000,
        )
        self.assertNotEqual(summary["revision"], preset_summary["revision"])

    def test_seven_day_fifty_thousand_item_summary_is_bounded_and_conserves_counts(self) -> None:
        start_at = datetime(2026, 6, 1, 0, 0, 0)
        end_at = start_at + timedelta(days=7)
        item_count = 50_000
        span_seconds = (end_at - start_at).total_seconds()
        rows = []
        expected_event_count = 0
        for index in range(item_count):
            captured_at = start_at + timedelta(seconds=span_seconds * index / (item_count - 1))
            event_preview = index % 11 == 0
            expected_event_count += int(event_preview)
            rows.append(
                _history_row(
                    "default",
                    1,
                    f"image-{index:05d}",
                    captured_at,
                    event_preview=event_preview,
                )
            )
        self.store.bulk_upsert(rows)

        summary = self.store.summary(
            "default",
            1,
            start_at=start_at,
            end_at=end_at,
            bucket_count=1024,
        )

        self.assertEqual(summary["bucket_count"], 1024)
        self.assertEqual(len(summary["buckets"]), 1024)
        self.assertEqual(summary["total_count"], item_count)
        self.assertEqual(summary["event_preview_count"], expected_event_count)
        self.assertEqual(summary["regular_count"], item_count - expected_event_count)
        self.assertEqual(
            sum(bucket["regular_count"] + bucket["event_preview_count"] for bucket in summary["buckets"]),
            item_count,
        )
        self.assertTrue(any(bucket["regular_item"] is not None for bucket in summary["buckets"]))
        self.assertTrue(any(bucket["event_item"] is not None for bucket in summary["buckets"]))

    def test_summary_assigns_exact_boundaries_to_the_following_bucket(self) -> None:
        start_at = datetime(2026, 6, 1, 0, 0, 0)
        end_at = start_at + timedelta(seconds=1)
        self.store.bulk_upsert(
            [
                _history_row("default", 1, f"boundary-{offset}", start_at + timedelta(milliseconds=offset))
                for offset in (0, 250, 500, 750, 1000)
            ]
        )

        summary = self.store.summary(
            "default",
            1,
            start_at=start_at,
            end_at=end_at,
            bucket_count=4,
        )

        self.assertEqual(
            [bucket["regular_count"] for bucket in summary["buckets"]],
            [1, 1, 1, 2],
        )

    def test_summary_truncates_submillisecond_positions_before_bucketing(self) -> None:
        start_at = datetime(2026, 6, 1, 0, 0, 0)
        end_at = start_at + timedelta(seconds=1)
        self.store.bulk_upsert(
            [
                _history_row("default", 1, "before-boundary", start_at + timedelta(microseconds=249_900)),
                _history_row("default", 1, "at-boundary", start_at + timedelta(milliseconds=250)),
            ]
        )

        summary = self.store.summary(
            "default",
            1,
            start_at=start_at,
            end_at=end_at,
            bucket_count=4,
        )

        self.assertEqual(
            [bucket["regular_count"] for bucket in summary["buckets"]],
            [1, 1, 0, 0],
        )

    def test_range_cursor_pagination_and_category_filter(self) -> None:
        start_at = datetime(2026, 6, 1, 10, 0, 0)
        rows = [
            _history_row(
                "default",
                1,
                f"image-{index}",
                start_at + timedelta(minutes=index),
                event_preview=index % 2 == 1,
            )
            for index in range(8)
        ]
        self.store.bulk_upsert(rows)

        first = self.store.list_page(
            "default",
            1,
            start_at=start_at + timedelta(minutes=1),
            end_at=start_at + timedelta(minutes=6),
            limit=2,
            event_preview=True,
        )
        second = self.store.list_page(
            "default",
            1,
            start_at=start_at + timedelta(minutes=1),
            end_at=start_at + timedelta(minutes=6),
            limit=2,
            cursor=first["next_cursor"],
            event_preview=True,
        )

        self.assertEqual([item["id"] for item in first["items"]], ["image-1", "image-3"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["total_count"], 3)
        self.assertEqual([item["id"] for item in second["items"]], ["image-5"])
        self.assertFalse(second["has_more"])
        self.assertIsNone(second["next_cursor"])
        with self.assertRaisesRegex(ValueError, "cursor is invalid"):
            self.store.list_page(
                "default",
                1,
                start_at=None,
                end_at=None,
                limit=2,
                cursor="not-a-cursor",
            )

    def test_nearest_respects_tie_category_and_visible_range(self) -> None:
        base = datetime(2026, 6, 1, 10, 0, 0)
        self.store.bulk_upsert(
            [
                _history_row("default", 1, "regular-before", base),
                _history_row("default", 1, "event-middle", base + timedelta(minutes=5), event_preview=True),
                _history_row("default", 1, "regular-after", base + timedelta(minutes=10)),
                _history_row("default", 1, "outside", base + timedelta(hours=2)),
            ]
        )

        nearest = self.store.nearest(
            "default",
            1,
            base + timedelta(minutes=5),
            start_at=base,
            end_at=base + timedelta(minutes=30),
            event_preview=False,
        )
        event_nearest = self.store.nearest(
            "default",
            1,
            base,
            start_at=base,
            end_at=base + timedelta(minutes=30),
            event_preview=True,
        )

        self.assertEqual(nearest["id"], "regular-before")
        self.assertEqual(event_nearest["id"], "event-middle")

    def test_context_reports_zero_based_index_and_neighbors_inside_window(self) -> None:
        base = datetime(2026, 6, 1, 10, 0, 0)
        self.store.bulk_upsert(
            [
                _history_row("default", 1, f"image-{index}", base + timedelta(minutes=index))
                for index in range(5)
            ]
        )

        context = self.store.context(
            "default",
            1,
            "image-2",
            start_at=base + timedelta(minutes=1),
            end_at=base + timedelta(minutes=3),
        )

        self.assertIsNotNone(context)
        self.assertEqual(context["item"]["id"], "image-2")
        self.assertEqual(context["index"], 1)
        self.assertEqual(context["total"], 3)
        self.assertEqual(context["previous"]["id"], "image-1")
        self.assertEqual(context["next"]["id"], "image-3")


class PreviewHistoryScalingApiTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_preview_dir = api.core_registry.preview_dir
        self.previous_store = api.core_registry.preview_history_store
        self.previous_index_verified = api.core_registry._preview_history_index_verified
        self.preview_dir = Path(self.temp_dir.name) / "previews"
        self.store = PreviewHistoryStore(Path(self.temp_dir.name) / "preview_history.sqlite3")
        api.core_registry.preview_dir = self.preview_dir
        api.core_registry.preview_history_store = self.store
        api.core_registry._reset_preview_history_rebuild_session()
        api.core_registry._preview_history_index_verified = False
        self.core = api.config.cores[0]
        self.node = next(item for item in api.config.nodes if item.core_id == self.core.id)
        self.base = datetime.now().replace(microsecond=0) - timedelta(hours=14)
        self.jpeg_data = preview_jpeg(80)
        rows = []
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        history_dir.mkdir(parents=True, exist_ok=True)
        for index, hours in enumerate((0, 3, 8, 13)):
            image_id = f"api-image-{index}"
            captured_at = self.base + timedelta(hours=hours)
            rows.append(_history_row(self.core.id, self.node.node_id, image_id, captured_at))
            _write_history_jpeg(history_dir / f"{image_id}.jpg", self.jpeg_data, captured_at)
        self.store.bulk_upsert(rows)

    def tearDown(self) -> None:
        api.core_registry._reset_preview_history_rebuild_session()
        api.core_registry.preview_dir = self.previous_preview_dir
        api.core_registry.preview_history_store = self.previous_store
        api.core_registry._preview_history_index_verified = self.previous_index_verified
        self.temp_dir.cleanup()

    @staticmethod
    def _auth_headers(client: TestClient) -> dict[str, str]:
        response = client.post(
            "/auth/login",
            json={"username": api.config.console.auth_username, "password": api.config.console.auth_password},
        )
        if response.status_code != 200:
            raise AssertionError(response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def test_http_summary_pagination_nearest_context_and_legacy_compatibility(self) -> None:
        prefix = f"/cores/{self.core.id}/nodes/{self.node.node_id}/preview/history"
        start_ms = int(self.base.timestamp() * 1000)
        end_ms = int((self.base + timedelta(hours=14)).timestamp() * 1000)
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = self._auth_headers(client)
            legacy = client.get(prefix, headers=headers)
            first_page = client.get(
                f"{prefix}?start_ms={start_ms}&end_ms={end_ms}&limit=2",
                headers=headers,
            )
            first_payload = first_page.json()
            second_page = client.get(
                f"{prefix}?start_ms={start_ms}&end_ms={end_ms}&limit=2&cursor={first_payload['next_cursor']}",
                headers=headers,
            )
            summary = client.get(f"{prefix}/summary?preset=12h&bucket_count=64", headers=headers)
            nearest = client.get(
                f"{prefix}/nearest?target_ms={int((self.base + timedelta(hours=7)).timestamp() * 1000)}"
                f"&start_ms={start_ms}&end_ms={end_ms}&event_preview=false",
                headers=headers,
            )
            context = client.get(
                f"{prefix}/api-image-2/context?start_ms={start_ms}&end_ms={end_ms}",
                headers=headers,
            )

        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(set(legacy.json()), {"items"})
        self.assertEqual(len(legacy.json()["items"]), 4)
        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(first_payload["total_count"], 4)
        self.assertTrue(first_payload["has_more"])
        self.assertEqual(len(second_page.json()["items"]), 2)
        self.assertFalse(second_page.json()["has_more"])
        self.assertEqual(summary.status_code, 200, summary.text)
        summary_payload = summary.json()
        self.assertEqual(summary_payload["bucket_count"], 64)
        self.assertEqual(summary_payload["window_end_ms"], int((self.base + timedelta(hours=13)).timestamp() * 1000))
        self.assertEqual(summary_payload["window_start_ms"], int((self.base + timedelta(hours=1)).timestamp() * 1000))
        self.assertEqual(nearest.status_code, 200, nearest.text)
        self.assertEqual(nearest.json()["item"]["id"], "api-image-2")
        self.assertEqual(context.status_code, 200, context.text)
        self.assertEqual(context.json()["index"], 2)
        self.assertEqual(context.json()["total"], 4)
        self.assertEqual(context.json()["previous"]["id"], "api-image-1")
        self.assertEqual(context.json()["next"]["id"], "api-image-3")

    def test_http_summary_buckets_use_the_serialized_millisecond_window(self) -> None:
        window_start = datetime.fromtimestamp(0)
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        rows = []
        for offset_ms in (0, 250, 500, 750, 1000):
            image_id = f"api-boundary-{offset_ms}"
            captured_at = window_start + timedelta(milliseconds=offset_ms)
            rows.append(
                _history_row(
                    self.core.id,
                    self.node.node_id,
                    image_id,
                    captured_at,
                )
            )
            _write_history_jpeg(history_dir / f"{image_id}.jpg", self.jpeg_data, captured_at)
        self.store.bulk_upsert(rows)
        prefix = f"/cores/{self.core.id}/nodes/{self.node.node_id}/preview/history"

        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = self._auth_headers(client)
            response = client.get(
                f"{prefix}/summary?start_ms=0&end_ms=1000&bucket_count=4",
                headers=headers,
            )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["window_start_ms"], 0)
        self.assertEqual(payload["window_end_ms"], 1000)
        self.assertEqual(
            [bucket["regular_count"] for bucket in payload["buckets"]],
            [1, 1, 1, 2],
        )

    def test_http_range_round_trip_keeps_latest_submillisecond_item(self) -> None:
        image_id = "api-submillisecond-latest"
        captured_at = self.base + timedelta(hours=14, microseconds=123900)
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        _write_history_jpeg(history_dir / f"{image_id}.jpg", self.jpeg_data, captured_at)
        self.store.bulk_upsert(
            [_history_row(self.core.id, self.node.node_id, image_id, captured_at)]
        )
        prefix = f"/cores/{self.core.id}/nodes/{self.node.node_id}/preview/history"
        start_ms = int(self.base.timestamp() * 1000)

        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = self._auth_headers(client)
            summary = client.get(f"{prefix}/summary?preset=all&bucket_count=64", headers=headers)
            end_ms = summary.json()["window_end_ms"]
            page = client.get(
                f"{prefix}?start_ms={start_ms}&end_ms={end_ms}&limit=2000",
                headers=headers,
            )
            nearest = client.get(
                f"{prefix}/nearest?target_ms={end_ms}&start_ms={start_ms}&end_ms={end_ms}",
                headers=headers,
            )
            context = client.get(
                f"{prefix}/{image_id}/context?start_ms={start_ms}&end_ms={end_ms}",
                headers=headers,
            )

        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(end_ms, int(captured_at.timestamp() * 1000))
        self.assertIn(image_id, [item["id"] for item in page.json()["items"]])
        self.assertEqual(nearest.json()["item"]["id"], image_id)
        self.assertEqual(context.status_code, 200, context.text)
        self.assertEqual(context.json()["item"]["id"], image_id)

    def test_page_cleans_more_than_three_missing_files_before_returning(self) -> None:
        stale_base = self.base + timedelta(days=1)
        rows = [
            _history_row(self.core.id, self.node.node_id, f"stale-{index}", stale_base + timedelta(seconds=index))
            for index in range(4)
        ]
        valid_id = "after-stale"
        valid_at = stale_base + timedelta(seconds=4)
        rows.append(_history_row(self.core.id, self.node.node_id, valid_id, valid_at))
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        _write_history_jpeg(history_dir / f"{valid_id}.jpg", self.jpeg_data, valid_at)
        self.store.bulk_upsert(rows)

        result = api.core_registry.list_preview_history_page(
            self.core.id,
            self.node.node_id,
            start_at=stale_base,
            end_at=valid_at,
            limit=1,
            cursor=None,
            event_preview=None,
        )

        self.assertEqual([item["id"] for item in result["items"]], [valid_id])
        self.assertEqual(result["total_count"], 1)
        self.assertFalse(result["has_more"])

    def test_summary_cleans_more_than_three_missing_representatives_before_returning(self) -> None:
        stale_base = self.base + timedelta(days=1)
        rows = [
            _history_row(
                self.core.id,
                self.node.node_id,
                f"summary-stale-{index}",
                stale_base + timedelta(seconds=index),
            )
            for index in range(4)
        ]
        valid_id = "summary-valid"
        valid_at = stale_base + timedelta(seconds=4)
        rows.append(_history_row(self.core.id, self.node.node_id, valid_id, valid_at))
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        _write_history_jpeg(history_dir / f"{valid_id}.jpg", self.jpeg_data, valid_at)
        self.store.bulk_upsert(rows)

        result = api.core_registry.preview_history_summary(
            self.core.id,
            self.node.node_id,
            start_at=stale_base,
            end_at=valid_at,
            bucket_count=1,
        )

        self.assertEqual(result["total_count"], 1)
        self.assertEqual(result["regular_count"], 1)
        self.assertEqual(result["buckets"][0]["regular_item"]["id"], valid_id)

    def test_nearest_cleans_more_than_three_missing_candidates_before_returning(self) -> None:
        target_at = self.base + timedelta(days=2)
        rows = [
            _history_row(
                self.core.id,
                self.node.node_id,
                f"nearest-stale-{index}",
                target_at + timedelta(seconds=index),
            )
            for index in range(4)
        ]
        valid_id = "nearest-valid"
        valid_at = target_at + timedelta(seconds=4)
        rows.append(_history_row(self.core.id, self.node.node_id, valid_id, valid_at))
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        _write_history_jpeg(history_dir / f"{valid_id}.jpg", self.jpeg_data, valid_at)
        self.store.bulk_upsert(rows)

        result = api.core_registry.nearest_preview_history(
            self.core.id,
            self.node.node_id,
            target_at,
            start_at=target_at,
            end_at=valid_at,
            event_preview=None,
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["id"], valid_id)
        remaining = self.store.list_page(
            self.core.id,
            self.node.node_id,
            start_at=target_at,
            end_at=valid_at,
            limit=10,
        )
        self.assertEqual([item["id"] for item in remaining["items"]], [valid_id])

    def test_context_cleans_missing_neighbor_chains_until_context_is_stable(self) -> None:
        range_start = self.base + timedelta(days=3)
        previous_id = "context-previous"
        current_id = "context-current"
        next_id = "context-next"
        rows = [_history_row(self.core.id, self.node.node_id, previous_id, range_start)]
        rows.extend(
            _history_row(
                self.core.id,
                self.node.node_id,
                f"context-before-stale-{index}",
                range_start + timedelta(seconds=index + 1),
            )
            for index in range(4)
        )
        current_at = range_start + timedelta(seconds=5)
        rows.append(_history_row(self.core.id, self.node.node_id, current_id, current_at))
        rows.extend(
            _history_row(
                self.core.id,
                self.node.node_id,
                f"context-after-stale-{index}",
                range_start + timedelta(seconds=index + 6),
            )
            for index in range(4)
        )
        range_end = range_start + timedelta(seconds=10)
        rows.append(_history_row(self.core.id, self.node.node_id, next_id, range_end))
        history_dir = self.preview_dir / self.core.id / "history" / str(self.node.node_id)
        for image_id, captured_at in (
            (previous_id, range_start),
            (current_id, current_at),
            (next_id, range_end),
        ):
            _write_history_jpeg(history_dir / f"{image_id}.jpg", self.jpeg_data, captured_at)
        self.store.bulk_upsert(rows)

        result = api.core_registry.preview_history_context(
            self.core.id,
            self.node.node_id,
            current_id,
            start_at=range_start,
            end_at=range_end,
            event_preview=None,
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["item"]["id"], current_id)
        self.assertEqual(result["previous"]["id"], previous_id)
        self.assertEqual(result["next"]["id"], next_id)
        self.assertEqual(result["index"], 1)
        self.assertEqual(result["total"], 3)

    def test_invalid_ranges_and_cursor_return_422(self) -> None:
        prefix = f"/cores/{self.core.id}/nodes/{self.node.node_id}/preview/history"
        with TestClient(api.app, raise_server_exceptions=False) as client:
            headers = self._auth_headers(client)
            partial_range = client.get(f"{prefix}?start_ms=1", headers=headers)
            inverted_range = client.get(f"{prefix}/summary?start_ms=2&end_ms=1", headers=headers)
            invalid_cursor = client.get(f"{prefix}?cursor=bad&limit=2", headers=headers)
            oversized_buckets = client.get(f"{prefix}/summary?bucket_count=1025", headers=headers)
            invalid_preset = client.get(f"{prefix}/summary?preset=2h", headers=headers)

        self.assertEqual(partial_range.status_code, 422, partial_range.text)
        self.assertEqual(inverted_range.status_code, 422, inverted_range.text)
        self.assertEqual(invalid_cursor.status_code, 422, invalid_cursor.text)
        self.assertEqual(oversized_buckets.status_code, 422, oversized_buckets.text)
        self.assertEqual(invalid_preset.status_code, 422, invalid_preset.text)


if __name__ == "__main__":
    unittest.main()
