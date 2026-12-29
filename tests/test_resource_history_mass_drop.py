from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import api
from backend.native_crash import add_resource_history_mass_drops, build_recent_mass_drops
from backend.ops_api import make_ops_router
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.operational_events import OperationalEventStore


class ResourceHistoryMassDropTests(unittest.TestCase):
    def test_buckets_include_vm_min_average_mem_min_and_linked_crash_summary(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            metrics = DailyMetricsStore(root / "metrics.sqlite3")
            events = OperationalEventStore(root / "events.sqlite3")
            start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=30)
            values = list(range(10, 41))
            for index, running in enumerate(values):
                at = start + timedelta(seconds=index // 2)
                metrics.record_host_resource_sample(
                    "core-a",
                    host_memory={"phys_total_mib": 100, "phys_used_mib": running, "phys_avail_mib": 100 - running,
                                 "core_running_vms": running},
                    recorded_at=at,
                )
            event_at = (start + timedelta(seconds=10)).astimezone().replace(tzinfo=None)
            drop = events.record(
                category="ops", action="core_mass_drop_detected", severity="warning", core_id="core-a",
                message="core drop", when=event_at,
                payload={"suddenly_missing": 44, "logical_running": 70, "node_keys": ["core-a:1", "core-a:2"]},
            )
            events.record(
                category="ops", action="native_crash_diagnosis", severity="warning", core_id="core-a",
                message="diagnosis", when=event_at + timedelta(seconds=1),
                payload={"trigger_action": "core_mass_drop_detected", "trigger_event_id": drop["id"],
                         "hit_count": 3, "modules": {"amdvlk64.dll": 2},
                         "exception_codes": {"0xc0000005": 3}},
            )
            result = metrics.query_host_resource_history(
                "core-a", start_ts=int(start.timestamp()), end_ts=int((start + timedelta(seconds=15)).timestamp()),
                max_points=30,
            )
            enriched = add_resource_history_mass_drops(
                result, "core-a", start, start + timedelta(seconds=15), lambda: events,
            )
            self.assertEqual(len(enriched["points"]), 1)
            point = enriched["points"][0]
            self.assertEqual(point["core_running_vms"], 40)
            self.assertEqual(point["core_running_vms_min"], 10)
            self.assertEqual(point["core_running_vms_avg"], 25.0)
            self.assertEqual(point["mem_min_percent"], 10.0)
            self.assertEqual(enriched["summary"]["min_running_vms"], 10)
            self.assertEqual(enriched["summary"]["mass_drop_count"], 1)
            self.assertEqual(enriched["mass_drop_events"], [{
                "event_id": drop["id"],
                "ts": int((start + timedelta(seconds=10)).timestamp()),
                "created_at": event_at.isoformat(),
                "occurred_at_utc": (start + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
                "suddenly_missing": 44,
                "logical_running": 70,
                "crash_summary": {"hit_count": 3, "modules": {"amdvlk64.dll": 2},
                                  "exception_codes": {"0xc0000005": 3}},
            }])

    def test_no_store_and_dashboard_aggregation_have_empty_and_grouped_shapes(self) -> None:
        base = {"summary": {}, "points": []}
        self.assertEqual(add_resource_history_mass_drops(
            base, "core-a", datetime.now(timezone.utc), datetime.now(timezone.utc), None,
        ), {"summary": {"min_running_vms": None, "mass_drop_count": 0}, "points": [], "mass_drop_events": []})
        with tempfile.TemporaryDirectory() as folder:
            events = OperationalEventStore(Path(folder) / "events.sqlite3")
            now = datetime.now(timezone.utc)
            local = now.astimezone().replace(tzinfo=None)
            for missing in (3, 8):
                events.record(
                    category="ops", action="core_mass_drop_detected", severity="warning", core_id="core-a",
                    message="drop", when=local + timedelta(seconds=missing),
                    payload={"suddenly_missing": missing, "logical_running": 10, "node_keys": []},
                )
            recent = build_recent_mass_drops(events, now=now + timedelta(minutes=1))
            self.assertEqual(recent["window_hours"], 24)
            self.assertEqual(recent["total_count"], 2)
            self.assertEqual(recent["cores"][0]["core_id"], "core-a")
            self.assertEqual(recent["cores"][0]["count"], 2)
            self.assertEqual(recent["cores"][0]["max_single_drop"], {"suddenly_missing": 8, "logical_running": 10})

    def test_resource_route_uses_id_before_time_and_excludes_other_cores_and_relaunches(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        events = OperationalEventStore(root / "events.sqlite3")
        metrics = DailyMetricsStore(root / "metrics.sqlite3")
        now = datetime.now().replace(microsecond=0)
        drops = [events.record(category="core", action="core_mass_drop_detected", severity="warning",
                               core_id="core-a", message="drop", when=now + timedelta(seconds=offset),
                               payload={"suddenly_missing": 9, "logical_running": 15}) for offset in (0, 0, 300)]
        for core, action, offset, trigger, hits in (
            ("core-a", "core_mass_drop_detected", 5, drops[0]["id"], 3),
            ("core-b", "core_mass_drop_detected", 0, None, 8),
            ("core-a", "scheduler_relaunch", 0, None, 6),
            ("core-a", "core_mass_drop_detected", 90, None, 2),
            ("core-a", "core_mass_drop_detected", -10, None, 1),
        ):
            events.record(category="ops", action="native_crash_diagnosis", core_id=core,
                          message="diagnosis", when=now + timedelta(seconds=offset),
                          payload={"trigger_action": action, "trigger_event_id": trigger, "hit_count": hits})
        app = FastAPI()
        registry = SimpleNamespace(config=SimpleNamespace(cores=[SimpleNamespace(id="core-a")]))
        app.include_router(make_ops_router(lambda: None, lambda: registry, lambda: None,
                                           metrics=lambda: metrics, operational_events=lambda: events))
        params = {k: (now + timedelta(seconds=s)).astimezone(timezone.utc).isoformat()
                  for k, s in (("start", -1), ("end", 301))}
        with TestClient(app) as client:
            response = client.get("/ops/cores/core-a/resource-history", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["summary"]["mass_drop_count"], 3)
        self.assertEqual([row["event_id"] for row in data["mass_drop_events"]], [drop["id"] for drop in drops])
        first, second, last = data["mass_drop_events"]
        self.assertEqual(first["crash_summary"]["hit_count"], 3)
        self.assertEqual(second["crash_summary"]["hit_count"], 1)
        self.assertIsNone(last["crash_summary"])


class DashboardMassDropTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_actions_severity_and_total_across_cursor(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = OperationalEventStore(root / "events.sqlite3")
        now = datetime.now()
        for action, severity in (("drop", "warning"), ("other", "warning"), ("drop", "info"), ("diag", "critical")):
            store.record(action=action, category="ops", message="test", severity=severity, when=now)
        with patch.object(api, "operational_events", store):
            options = dict(limit=1, severity="warning,critical", actions="drop, diag,,drop")
            first = await api.dashboard_events(**options)
            second = await api.dashboard_events(**options, cursor=first["next_cursor"])
            self.assertEqual([page["events"][0]["action"] for page in (first, second)], ["diag", "drop"])
            self.assertEqual([page["total_count"] for page in (first, second)], [2, 2])
            self.assertEqual((await api.dashboard_events(severity="warning"))["total_count"], 2)
            with self.assertRaises(HTTPException) as error:
                await api.dashboard_events(severity="warning,error")
            self.assertEqual(error.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
