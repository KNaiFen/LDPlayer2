from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math
import re
import time
from typing import Any, Callable

from ldplayer2_core.diagnostics import DiagnosticStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCoreError, RemoteCoreRegistry


log = logging.getLogger(__name__)
MASS_DROP = "core_mass_drop_detected"
SAMPLE_LIMITS = {MASS_DROP: 5, "scheduler_relaunch": 1}
MATCH_WINDOW = timedelta(seconds=120)


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _local_naive(value: datetime) -> datetime:
    return value.astimezone().replace(tzinfo=None)


def _event_utc(event: dict) -> datetime:
    payload = event["payload"]
    anchor = payload.get("trigger_at_utc") or payload.get("occurred_at_utc") or event["created_at"]
    return datetime.fromisoformat(anchor).astimezone(timezone.utc)


def associate_crash_diagnoses(drops: list[dict], diagnoses: list[dict]) -> dict[int, dict]:
    indexed = {}
    unlinked = defaultdict(list)
    for event in diagnoses:
        payload = event["payload"]
        core = event["core_id"]
        if (trigger_id := payload.get("trigger_event_id")) is not None:
            indexed.setdefault((core, trigger_id), payload)
        elif payload.get("trigger_action") == MASS_DROP:
            unlinked[core].append((_event_utc(event), payload))

    summaries = {}
    for drop in drops:
        core = drop["core_id"]
        match = indexed.get((core, drop["id"]))
        if match is None and unlinked[core]:
            anchor = _event_utc(drop)
            nearest, payload = min(unlinked[core], key=lambda item: abs(item[0] - anchor))
            if abs(nearest - anchor) <= MATCH_WINDOW:
                match = payload
        if match is not None:
            summaries[drop["id"]] = {
                "hit_count": match["hit_count"], "modules": match.get("modules", {}),
                "exception_codes": match.get("exception_codes", {}),
            }
    return summaries


def _window_drops(store: OperationalEventStore, start: datetime, end: datetime, core_id: str | None = None):
    drops = store.list(core_id=core_id, actions=(MASS_DROP,), limit=None,
                       start_at=_local_naive(start), end_at=_local_naive(end))
    if not drops:
        return []
    diagnoses = store.list(core_id=core_id, actions=("native_crash_diagnosis",), limit=None,
                           start_at=_local_naive(start - MATCH_WINDOW), end_at=_local_naive(end + MATCH_WINDOW))
    summaries = associate_crash_diagnoses(drops, diagnoses)
    rows = []
    for drop in drops:
        utc = _event_utc(drop)
        payload = drop["payload"]
        rows.append((drop["core_id"], {
            "event_id": drop["id"], "ts": math.floor(utc.timestamp()),
            "created_at": drop["created_at"], "occurred_at_utc": _utc_text(utc),
            "suddenly_missing": payload["suddenly_missing"], "logical_running": payload["logical_running"],
            "crash_summary": summaries.get(drop["id"]),
        }))
    return sorted(rows, key=lambda pair: (pair[1]["ts"], pair[1]["event_id"]))


def add_resource_history_mass_drops(
    result: dict, core_id: str, start_at: datetime, end_at: datetime,
    operational_events: Callable[[], OperationalEventStore] | None,
) -> dict:
    rows = _window_drops(operational_events(), start_at, end_at, core_id) if operational_events else []
    result["mass_drop_events"] = [item for _, item in rows]
    result["summary"].setdefault("min_running_vms", None)
    result["summary"]["mass_drop_count"] = len(rows)
    return result


def build_recent_mass_drops(
    store: OperationalEventStore,
    *,
    now: datetime | None = None,
    after_event_id: int = 0,
) -> dict:
    current = now or datetime.now(timezone.utc)
    rows = _window_drops(store, current - timedelta(hours=24), current)
    if after_event_id > 0:
        rows = [(core_id, row) for core_id, row in rows if int(row.get("event_id") or 0) > after_event_id]
    grouped = defaultdict(list)
    for core_id, row in rows:
        grouped[core_id].append(row)
    cores = []
    for core_id, events in sorted(grouped.items()):
        latest = events[-1]
        largest = max(events, key=lambda event: event["suddenly_missing"])
        cores.append({
            "core_id": core_id, "count": len(events), "latest_event_id": latest["event_id"],
            "latest_at_local": latest["created_at"], "latest_at_utc": latest["occurred_at_utc"],
            "max_single_drop": {key: largest[key] for key in ("suddenly_missing", "logical_running")},
            "crash_summary": latest["crash_summary"],
        })
    return {"window_hours": 24, "total_count": len(rows), "cores": cores}


def _node_hits(items: list, sampled: list[int]) -> list[dict]:
    hits = {}
    for item in items:
        if not isinstance(item, dict) or item.get("crashed") is not True:
            continue
        node = item.get("node_id")
        if type(node) is not int or node not in sampled:
            continue
        hit = {"node_id": node}
        for field, pattern in (
            ("fault_module", r"[\w.+-]{1,128}\.(?:dll|so)"),
            ("exception_code", r"(?:0x)?[0-9a-f]{1,16}"),
            ("xcpt_pc", r"(?:0x)?[0-9a-f]{1,16}"),
            ("queue_serial_index", r"0x[0-9a-f]{1,16}|\d{1,20}"),
        ):
            value = item.get(field)
            hit[field] = value if isinstance(value, str) and re.fullmatch(pattern, value, re.I) else None
        name, mtime = item.get("log_name"), item.get("log_mtime_ns")
        hit["log_name"] = name if name in ("VBox.log", "VBox.log.1", "VBox.log.2") else None
        hit["log_mtime_ns"] = mtime if type(mtime) is int else None
        hits[node] = hit
    return list(hits.values())


class NativeCrashCollector:
    def __init__(self, registry: RemoteCoreRegistry, event_store: Callable[[], OperationalEventStore],
                 diagnostic_store: DiagnosticStore) -> None:
        self.registry = registry
        self.event_store = event_store
        self.diagnostic_store = diagnostic_store
        self._tasks: set[asyncio.Task] = set()
        self._scheduled: dict[tuple[Any, ...], float] = {}
        self._closed = False

    def on_recorded(self, action: str, core_id: str | None) -> Callable[[dict], None] | None:
        if action not in SAMPLE_LIMITS or not core_id:
            return None
        connection = self.registry.connections.get(core_id)
        if connection is None or connection.capabilities.get("test_mode"):
            return None
        loop = asyncio.get_running_loop()

        def recorded(event: dict) -> None:
            if not self._closed:
                loop.call_soon_threadsafe(self.schedule_event, event, connection)

        return recorded

    def schedule_event(self, event: dict, connection) -> None:
        if self._closed or not self.registry.is_current_connection(connection):
            return
        core_id, action = event["core_id"], event["action"]
        if action == MASS_DROP:
            prefix = f"{core_id}:"
            nodes = sorted({int(key[len(prefix):]) for key in event["payload"]["node_keys"]
                            if key.startswith(prefix) and key[len(prefix):].isdecimal()})[:SAMPLE_LIMITS[action]]
        else:
            nodes = [event["node_id"]]
        if not nodes:
            return
        now = time.monotonic()
        self._scheduled = {key: when for key, when in self._scheduled.items() if now - when < 30}
        key = (core_id, action, tuple(nodes), event["id"])
        if key in self._scheduled:
            return
        self._scheduled[key] = now
        task = asyncio.create_task(self._collect(event, nodes, connection))
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.warning("native crash collection failed (%s)", type(error).__name__)

    async def _collect(self, trigger: dict, nodes: list[int], connection) -> None:
        core_id, action = trigger["core_id"], trigger["action"]
        try:
            response = await self.registry.request(
                core_id, "inspect_vbox_crash_logs", {"node_ids": nodes, "fresh_window_seconds": 300},
                timeout=3.0, expected_connection=connection,
            )
        except (RemoteCoreError, OSError, TimeoutError) as error:
            log.debug("native crash query unavailable for %s (%s)", core_id, type(error).__name__)
            return
        if (not self.registry.is_current_connection(connection) or not isinstance(response, dict)
                or not response.get("ok") or not isinstance(response.get("items"), list)):
            return
        hits = _node_hits(response["items"], nodes)
        if not hits:
            return
        event_payload = {
            "trigger_action": action, "trigger_event_id": trigger["id"], "trigger_at_utc": _utc_text(_event_utc(trigger)),
            "sampled_node_ids": nodes, "sample_limit": SAMPLE_LIMITS[action], "hit_count": len(hits),
            "modules": dict(Counter(hit["fault_module"] for hit in hits if hit["fault_module"])),
            "exception_codes": dict(Counter(hit["exception_code"] for hit in hits if hit["exception_code"])),
            "node_hits": hits,
        }
        try:
            await asyncio.to_thread(
                self.event_store().record, category="ops", action="native_crash_diagnosis", severity="warning",
                core_id=core_id, message=f"检测到 {len(hits)} 台实例的原生崩溃指纹", payload=event_payload,
            )
        finally:
            for hit in hits:
                self.diagnostic_store.emit({
                    "origin": "backend", "timestamp_utc": datetime.now(timezone.utc).isoformat(), "core_id": core_id,
                    "node_id": hit["node_id"], "subsystem": "native_crash", "level": "WARNING",
                    "error_code": hit["exception_code"] or "native_crash_detected",
                    "message": f"原生崩溃：{hit['fault_module']}" if hit["fault_module"] else "检测到原生崩溃指纹",
                })

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
