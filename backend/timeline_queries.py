"""Read-only queries for stuck previews and node event timelines."""

from __future__ import annotations

import base64
import binascii
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Set
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import heapq
import json
import re
from typing import Any, TYPE_CHECKING

from fastapi import HTTPException

from ldplayer2_core.identity import node_key
from ldplayer2_core.logger import log

if TYPE_CHECKING:
    from ldplayer2_core import TaskCenter
    from ldplayer2_core.operational_events import OperationalEventStore
    from ldplayer2_core.remote_commands import RemoteCoreRegistry
    from ldplayer2_core.script_traces import ScriptTraceStore


def _stuck_preview_node_ref(event: dict[str, Any]) -> tuple[str, int] | None:
    core_id = str(event.get("core_id") or "")
    if not core_id:
        return None
    raw_node_id = event.get("node_id")
    if raw_node_id is None or raw_node_id == "" or isinstance(raw_node_id, bool):
        return None
    if not isinstance(raw_node_id, (int, str)):
        return None
    try:
        node_id = int(raw_node_id)
    except (TypeError, ValueError):
        return None
    if node_id < 0:
        return None
    return core_id, node_id


def _stuck_preview_node_key_from_event(event: dict[str, Any]) -> str:
    event_node_key = event.get("node_key")
    if event_node_key:
        return str(event_node_key)
    node_ref = _stuck_preview_node_ref(event)
    return node_key(*node_ref) if node_ref is not None else ""


def _stuck_preview_event_id(event: dict[str, Any]) -> int:
    return int(event.get("id") or 0)


def _payload_str(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    return str(value)


def _payload_int(payload: dict[str, Any], key: str) -> int | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_event_plan_summary(payload: dict[str, Any]) -> str:
    plan = _payload_str(payload, "plan_name") or _payload_str(payload, "plan_id")
    mode = _payload_str(payload, "mode_id")
    cycle = _payload_int(payload, "cycle")
    parts = [item for item in (plan, mode, f"第 {cycle} 轮" if cycle is not None else None) if item]
    return " · ".join(parts)


def _detection_timeline_kind(result: str) -> str | None:
    if result in {"threshold_reboot", "reboot"}:
        return "reboot"
    if result == "quit_success":
        return "stop_success"
    return None


def _detection_screenshot_payload(event: dict[str, Any]) -> dict[str, Any]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    preview_publish = details.get("preview_publish") if isinstance(details.get("preview_publish"), dict) else {}
    captured_at = (
        preview_publish.get("captured_at")
        or details.get("captured_at")
        or event.get("created_at")
    )
    payload: dict[str, Any] = {
        "screenshot_name": event.get("screenshot_name"),
        "previous_screenshot_name": event.get("previous_screenshot_name"),
        "screenshot_captured_at": captured_at,
    }
    if "uploaded" in preview_publish:
        payload["preview_uploaded"] = bool(preview_publish.get("uploaded"))
    if preview_publish.get("error"):
        payload["preview_publish_error"] = preview_publish.get("error")
    return {key: value for key, value in payload.items() if value is not None}


def _detection_preview_target_times(event: dict[str, Any]) -> list[datetime]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    preview_publish = details.get("preview_publish") if isinstance(details.get("preview_publish"), dict) else {}
    values = [
        preview_publish.get("captured_at"),
        details.get("captured_at"),
        payload.get("screenshot_captured_at"),
        payload.get("image_captured_at"),
        payload.get("captured_at"),
        event.get("created_at"),
    ]
    times: list[datetime] = []
    for value in values:
        parsed = _parse_iso_datetime(value)
        if parsed is not None and parsed not in times:
            times.append(parsed)
    return times


def _embedded_detection_run_context(event: dict[str, Any]) -> dict[str, Any]:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    run_context = details.get("run_context") if isinstance(details.get("run_context"), dict) else {}
    return dict(run_context) if run_context else {}


def _group_events_by_node_key(events: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        grouped.setdefault(_stuck_preview_node_key_from_event(event), []).append(event)
    return grouped


def _stuck_detection_label(result: str) -> str:
    return {
        "threshold_reboot": "警告阈值重启",
        "reboot": "卡死重启",
        "quit_success": "正常停止",
    }.get(result, "卡死事件")


def _stuck_operational_label(kind: str, fallback: str) -> str:
    return {
        "timeout_stop": "超时停止",
        "stop_policy": "策略停止",
    }.get(kind, fallback or "节点事件")


def _parse_dashboard_day(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"invalid {field_name}") from error


def decode_event_cursor(cursor: str | None, *, source_order: Mapping[str, int]) -> dict[str, Any] | None:
    if cursor is None:
        return None
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}={0,2}", cursor):
            raise ValueError("invalid cursor encoding")
        raw = cursor.encode("ascii")
        raw += b"=" * (-len(raw) % 4)
        payload = json.loads(base64.b64decode(raw, altchars=b"-_", validate=True))
        if not isinstance(payload, dict) or payload.keys() != {"source", "created_at", "id"}:
            raise ValueError("invalid cursor payload")
        source, created_at, event_id = payload["source"], payload["created_at"], payload["id"]
        if not isinstance(source, str) or source not in source_order:
            raise ValueError("invalid cursor source")
        parsed = _parse_iso_datetime(created_at)
        if parsed is None or parsed.isoformat() != created_at:
            raise ValueError("invalid cursor created_at")
        if type(event_id) is not int or not 0 < event_id < 2**63:
            raise ValueError("invalid cursor id")
    except (ValueError, OverflowError, OSError, RecursionError) as error:
        raise HTTPException(status_code=422, detail="invalid cursor") from error
    return payload


def _stuck_preview_encode_cursor(source: str, event: dict[str, Any]) -> str:
    payload = {
        "created_at": str(event.get("created_at") or ""),
        "source": source,
        "id": _stuck_preview_event_id(event),
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(data).decode("ascii")


def _stuck_preview_range_response_base(
    start_date: date,
    end_date: date,
    *,
    total_events: int,
    preview_count: int,
    node_count: int,
    summary_only: bool,
    nodes: list[dict[str, Any]],
    limit: int,
    cursor: str | None,
    has_more: bool,
    next_cursor: str | None,
) -> dict[str, Any]:
    return {
        "day": start_date.isoformat(),
        "start_day": start_date.isoformat(),
        "end_day": end_date.isoformat(),
        "total_events": total_events,
        "preview_count": preview_count,
        "node_count": node_count,
        "summary_only": summary_only,
        "limit": limit,
        "cursor": cursor,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "nodes": nodes,
    }


def _event_created_at_values(events: list[dict[str, Any]]) -> list[str]:
    return [str(event.get("created_at") or "") for event in events if event.get("created_at")]


def _next_before_from_events(events: list[dict[str, Any]]) -> str | None:
    values = _event_created_at_values(events)
    return min(values) if values else None


def _safe_local_timestamp_ms(value: datetime) -> int:
    if value.tzinfo is not None:
        return int(value.timestamp() * 1000)
    try:
        return int(value.timestamp() * 1000)
    except (OSError, OverflowError, ValueError):
        local_tz = datetime.now().astimezone().tzinfo
        return int(value.replace(tzinfo=local_tz).timestamp() * 1000)


@dataclass
class _PendingTimelineDetection:
    row: dict[str, Any]
    event: dict[str, Any]
    created_at: datetime
    timeline_kind: str
    suppressed: bool = False


def _next_valid_timeline_row(
    rows: Iterator[dict[str, Any]],
) -> tuple[datetime, int, dict[str, Any]] | None:
    for row in rows:
        created_at = _parse_iso_datetime(str(row.get("created_at") or ""))
        if created_at is not None:
            return created_at, int(row["id"]), row
    return None


def _timeline_datetime_from_ms(value: int, field_name: str) -> datetime:
    try:
        return datetime.fromtimestamp(int(value) / 1000)
    except (OverflowError, OSError, ValueError) as error:
        raise HTTPException(status_code=422, detail=f"invalid {field_name}") from error


def _validate_timeline_window(start_ms: int, end_ms: int) -> tuple[datetime, datetime]:
    start_at = _timeline_datetime_from_ms(start_ms, "start_ms")
    end_at = (
        _timeline_datetime_from_ms(end_ms, "end_ms")
        + timedelta(milliseconds=1)
        - timedelta(microseconds=1)
    )
    if int(end_ms) <= int(start_ms):
        raise HTTPException(status_code=422, detail="end_ms must be greater than start_ms")
    return start_at, end_at


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


@dataclass(frozen=True)
class TimelineQueries:
    """The stores and query settings for a single read aggregation."""

    task_center: TaskCenter
    operational_events: OperationalEventStore
    core_registry: RemoteCoreRegistry
    node_event_limit_max: int
    significant_detection_results: Set[str]
    significant_detection_skips: Set[str]
    stuck_detection_types: Mapping[str, str]
    stuck_operational_types: Mapping[str, str]
    stuck_event_types: tuple[str, ...]
    nearby_detection_seconds: int
    stuck_page_limit_max: int
    stuck_source_order: Mapping[str, int]
    timeline_event_kinds: tuple[str, ...]
    timeline_source_order: Mapping[str, int]
    timeline_cursor_version: int
    timeline_page_limit_max: int
    query_chunk_size: int
    script_trace_store: ScriptTraceStore | None = None

    def attach_events_to_preview_items(self, core_id: str, node_id: int, items: Iterable[dict[str, Any]]) -> None:
        preview_items = [
            item for item in items
            if isinstance(item, dict) and item.get("event_preview") is True
        ]
        if not preview_items:
            return
        try:
            captured = [
                value for item in preview_items
                if (value := _parse_iso_datetime(item.get("captured_at"))) is not None
            ]
            if not captured:
                return
            start_at = min(captured) - timedelta(seconds=120)
            end_at = max(captured) + timedelta(seconds=120)
            snapshot = self._timeline_page_snapshot(core_id, node_id)
            events = [
                event for event in self._timeline_events_for_node(
                    core_id, node_id, start_at=start_at, end_at=end_at, **snapshot,
                )
                if event.get("kind") != "core_mass_drop_detected"
                and (event.get("payload") or {}).get("association") != "core_mass_drop_detected"
            ]
            for item in preview_items:
                captured_at = _parse_iso_datetime(item.get("captured_at"))
                if captured_at is None:
                    continue
                payload_matches = []
                for event in events:
                    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                    image_id = item.get("id")
                    if ((image_id is not None and str(payload.get("screenshot_id") or "") == str(image_id))
                            or (image_id is not None and str(payload.get("image_id") or "") == str(image_id))
                            or payload.get("screenshot_captured_at") == item.get("captured_at")):
                        payload_matches.append(event)
                match = min(payload_matches, key=self._timeline_event_sort_key, default=None)
                if match is None:
                    timed = []
                    for event in events:
                        event_at = _parse_iso_datetime(event.get("created_at"))
                        if event_at is None:
                            continue
                        delta = abs((event_at - captured_at).total_seconds())
                        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                        if delta <= 120 and payload.get("preview_uploaded") is not False:
                            timed.append((delta, 0 if event.get("timeline_kind") else 1, event))
                    if timed:
                        match = min(timed, key=lambda row: (row[0], row[1], self._timeline_event_sort_key(row[2])))[2]
                if match is None:
                    nearby = []
                    for event in events:
                        event_at = _parse_iso_datetime(event.get("created_at"))
                        if event_at is not None:
                            delta = abs((event_at - captured_at).total_seconds())
                            if delta <= 60:
                                nearby.append((delta, self._timeline_event_sort_key(event), event))
                    if nearby:
                        match = min(nearby, key=lambda row: (row[0], row[1]))[2]
                if match is None:
                    continue
                payload = match.get("payload") if isinstance(match.get("payload"), dict) else {}
                item["event"] = {
                    "id": str(match["id"]),
                    "created_at": str(match["created_at"]),
                    "kind": str(match.get("kind") or ""),
                    "timeline_kind": match.get("timeline_kind"),
                    "label": str(match.get("label") or ""),
                    "summary": str(match.get("summary") or match.get("message") or ""),
                    "severity": str(match.get("severity") or "info"),
                    "screenshot_name": payload.get("screenshot_name"),
                    "rule_id": payload.get("matched_rule_id") or payload.get("rule_id"),
                }
        except Exception as error:
            log.warning(f"failed to attach events to preview history items: {error}")

    def _node_events_limit(self, limit: int) -> int:
        return max(1, min(self.node_event_limit_max, int(limit)))

    def _stuck_preview_page_limit(self, limit: int) -> int:
        return max(1, min(self.stuck_page_limit_max, int(limit)))

    def _nearest_preview_history_item(
        self,
        candidates: list[dict[str, Any]],
        target_times: list[datetime],
        node_ref: tuple[str, int] | None = None,
    ) -> dict[str, Any] | None:
        ranked: list[tuple[float, int, int, dict[str, Any]]] = []
        for order, item in enumerate(candidates):
            captured_at = _parse_iso_datetime(str(item.get("captured_at") or ""))
            if captured_at is None:
                continue
            delta, target_order = min(
                (abs((captured_at - target_time).total_seconds()), target_order)
                for target_order, target_time in enumerate(target_times)
            )
            if delta <= self.nearby_detection_seconds:
                ranked.append((delta, target_order, order, item))
        ranked.sort(key=lambda row: row[:3])
        if not ranked:
            return None
        if not ranked[0][3].get("_disk_unverified"):
            return ranked[0][3]
        if node_ref is None:
            return None
        return self.core_registry.find_existing_event_preview_history_item(
            node_ref[0], node_ref[1], [item for _, _, _, item in ranked],
        )

    def _batch_event_preview_history_items(
        self,
        keyed_events: list[tuple[tuple[str, int], dict[str, Any]]],
    ) -> dict[tuple[str, int], dict[str, Any] | None]:
        refs: set[tuple[str, int]] = set()
        event_by_key: dict[tuple[str, int], dict[str, Any]] = {}
        targets_by_key: dict[tuple[str, int], list[datetime]] = {}
        all_targets: list[datetime] = []
        for key, event in keyed_events:
            event_by_key[key] = event
            ref = _stuck_preview_node_ref(event)
            target_times = _detection_preview_target_times(event)
            if ref is None or not target_times:
                continue
            refs.add(ref)
            targets_by_key[key] = target_times
            all_targets.extend(target_times)
        if not refs or not all_targets:
            return {}
        start_at = min(all_targets) - timedelta(seconds=self.nearby_detection_seconds)
        end_at = max(all_targets) + timedelta(seconds=self.nearby_detection_seconds)
        try:
            grouped = self.core_registry.list_event_preview_history_for_nodes_between(
                refs, start_at, end_at, include_missing=True,
            )
        except Exception as error:
            log.warning(f"failed to look up related event previews: {error}")
            return {}
        results: dict[tuple[str, int], dict[str, Any] | None] = {}
        for key, target_times in targets_by_key.items():
            event = event_by_key[key]
            ref = _stuck_preview_node_ref(event)
            if ref is None:
                continue
            results[key] = self._nearest_preview_history_item(grouped.get(ref, []), target_times, ref)
        return results

    def _select_nearby_run_context(self, event: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
        event_time = _parse_iso_datetime(str(event.get("created_at") or ""))
        if event_time is None:
            return {}
        start_at = event_time - timedelta(seconds=60)
        end_at = event_time + timedelta(seconds=self.nearby_detection_seconds)
        for row in rows:
            row_time = _parse_iso_datetime(str(row.get("created_at") or ""))
            if row_time is None or row_time < start_at or row_time > end_at:
                continue
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if payload.get("cycle") is not None or payload.get("plan_id") or payload.get("mode_id"):
                return dict(payload)
        return {}

    def _batch_detection_run_contexts(self, events: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        contexts: dict[int, dict[str, Any]] = {}
        missing_events: list[dict[str, Any]] = []
        for event in events:
            event_id = _stuck_preview_event_id(event)
            embedded = _embedded_detection_run_context(event)
            if embedded:
                contexts[event_id] = embedded
            else:
                missing_events.append(event)
        if not missing_events:
            return contexts
        event_times = [
            parsed
            for parsed in (_parse_iso_datetime(str(event.get("created_at") or "")) for event in missing_events)
            if parsed is not None
        ]
        node_keys = sorted({_stuck_preview_node_key_from_event(event) for event in missing_events if event.get("core_id") is not None})
        if not event_times or not node_keys:
            return contexts
        query_limit = max(1, len(missing_events) * 20)
        rows = self.operational_events.list(
            category="node",
            node_keys=node_keys,
            start_at=min(event_times) - timedelta(seconds=60),
            end_at=max(event_times) + timedelta(seconds=self.nearby_detection_seconds),
            limit=query_limit,
            max_limit=query_limit,
        )
        rows_by_node = _group_events_by_node_key(rows)
        for event in missing_events:
            contexts[_stuck_preview_event_id(event)] = self._select_nearby_run_context(
                event,
                rows_by_node.get(_stuck_preview_node_key_from_event(event), []),
            )
        return contexts

    def _stuck_preview_event_item(
        self,
        event: dict[str, Any],
        *,
        run_context: dict[str, Any],
        preview_item: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "id": f"detection:{event['id']}",
            "created_at": event["created_at"],
            "core_id": event["core_id"],
            "node_id": int(event["node_id"]),
            "node_key": event["node_key"],
            "result": event["result"],
            "event_type": self.stuck_detection_types.get(event["result"], "other"),
            "label": _stuck_detection_label(str(event.get("result") or "")),
            "matched_rule_id": event.get("matched_rule_id"),
            "matched_action": event.get("matched_action"),
            "screenshot_name": event.get("screenshot_name"),
            "previous_screenshot_name": event.get("previous_screenshot_name"),
            "image_id": preview_item.get("id") if preview_item else None,
            "image_captured_at": preview_item.get("captured_at") if preview_item else None,
            "image_captured_at_ms": preview_item.get("captured_at_ms") if preview_item else None,
            "image_size": preview_item.get("size") if preview_item else None,
            "execution_state": run_context.get("state"),
            "current_action": run_context.get("current_action"),
            "plan_id": run_context.get("plan_id"),
            "plan_name": run_context.get("plan_name"),
            "mode_id": run_context.get("mode_id"),
            "mode_name": run_context.get("mode_name"),
            "cycle": run_context.get("cycle"),
            "priority": run_context.get("priority"),
            "death_minutes": run_context.get("death_minutes"),
        }

    def _stuck_preview_operational_item(
        self,
        event: dict[str, Any],
        normalized: dict[str, Any],
        *,
        preview_item: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if event.get("core_id") is None or event.get("node_id") is None:
            return None
        payload = normalized["payload"]
        kind = str(normalized.get("kind") or event.get("action") or "")
        return {
            "id": normalized["id"],
            "created_at": normalized["created_at"],
            "core_id": str(event["core_id"]),
            "node_id": int(event["node_id"]),
            "node_key": str(event.get("node_key") or node_key(str(event["core_id"]), int(event["node_id"]))),
            "result": kind,
            "event_type": self.stuck_operational_types.get(event["action"], "other"),
            "label": _stuck_operational_label(kind, str(normalized.get("label") or "")),
            "matched_rule_id": None,
            "matched_action": None,
            "screenshot_name": payload.get("screenshot_name"),
            "previous_screenshot_name": payload.get("previous_screenshot_name"),
            "image_id": preview_item.get("id") if preview_item else None,
            "image_captured_at": preview_item.get("captured_at") if preview_item else None,
            "image_captured_at_ms": preview_item.get("captured_at_ms") if preview_item else None,
            "image_size": preview_item.get("size") if preview_item else None,
            "execution_state": payload.get("state"),
            "current_action": payload.get("current_action"),
            "plan_id": payload.get("plan_id"),
            "plan_name": payload.get("plan_name"),
            "mode_id": payload.get("mode_id"),
            "mode_name": payload.get("mode_name"),
            "cycle": payload.get("cycle"),
            "priority": payload.get("priority"),
            "death_minutes": payload.get("death_minutes"),
        }

    def _stuck_preview_cursor_filter(self, source: str, cursor: dict[str, Any] | None) -> dict[str, Any]:
        if cursor is None:
            return {}
        source_rank = self.stuck_source_order[source]
        cursor_rank = self.stuck_source_order[str(cursor["source"])]
        if source_rank == cursor_rank:
            return {"before": str(cursor["created_at"]), "before_id": int(cursor["id"])}
        if source_rank < cursor_rank:
            return {"before": str(cursor["created_at"]), "include_equal_created_at": True}
        return {"before": str(cursor["created_at"])}

    def _stuck_preview_sort_key(self, source: str, event: dict[str, Any]) -> tuple[datetime, int, int]:
        created_at = _parse_iso_datetime(str(event.get("created_at") or "")) or datetime.min
        return created_at, self.stuck_source_order[source], _stuck_preview_event_id(event)

    def _operational_detection_events_by_node(self, rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        if not rows:
            return {}
        event_times = [
            parsed
            for parsed in (_parse_iso_datetime(str(row.get("created_at") or "")) for row in rows)
            if parsed is not None
        ]
        node_keys = sorted({_stuck_preview_node_key_from_event(row) for row in rows if row.get("core_id") is not None})
        if not event_times or not node_keys:
            return {}
        query_limit = max(1, len(rows) * 20)
        detection_rows = self.task_center.metrics.list_detection_events_between(
            min(event_times) - timedelta(seconds=self.nearby_detection_seconds),
            max(event_times) + timedelta(microseconds=1),
            results=self.stuck_detection_types,
            node_keys=node_keys,
            limit=query_limit,
        )
        return _group_events_by_node_key(detection_rows)

    def _stuck_preview_grouped_nodes(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for item in items:
            node_key_value = str(item.get("node_key") or node_key(str(item.get("core_id") or ""), int(item.get("node_id") or 0)))
            node_config = self.task_center.node_configs.get(node_key_value)
            group = grouped.setdefault(
                node_key_value,
                {
                    "core_id": item["core_id"],
                    "node_id": item["node_id"],
                    "node_key": node_key_value,
                    "name": node_config.name if node_config else str(item["node_id"]),
                    "event_count": 0,
                    "preview_count": 0,
                    "events": [],
                },
            )
            group["event_count"] += 1
            if item.get("image_id"):
                group["preview_count"] += 1
            group["events"].append(item)
        node_order = {key: index for index, key in enumerate(self.task_center.indexes)}
        nodes = sorted(
            grouped.values(),
            key=lambda item: (
                node_order.get(str(item["node_key"]), len(node_order)),
                str(item["core_id"]),
                int(item["node_id"]),
            ),
        )
        for group in nodes:
            group["events"].sort(key=lambda item: str(item["created_at"]), reverse=True)
        return nodes

    def stuck_preview_dashboard_response(
        self,
        day: str | None,
        start_day: str | None,
        end_day: str | None,
        summary: bool,
        limit: int,
        cursor: str | None,
        event_types: str | None,
        node_key: str | None,
    ) -> dict[str, Any]:
        if start_day or end_day:
            start_day_text = start_day or day or date.today().isoformat()
            end_day_text = end_day or start_day_text
        else:
            start_day_text = day or date.today().isoformat()
            end_day_text = start_day_text
        start_date = _parse_dashboard_day(start_day_text, "start_day")
        end_date = _parse_dashboard_day(end_day_text, "end_day")
        if start_date > end_date:
            raise HTTPException(status_code=422, detail="start_day must be before end_day")
        start_at = datetime.fromisoformat(start_date.isoformat())
        end_at = datetime.combine(end_date, datetime.max.time())
        page_limit = self._stuck_preview_page_limit(limit)
        decoded_cursor = decode_event_cursor(cursor or None, source_order=self.stuck_source_order)
        requested_types = {part.strip() for part in event_types.split(",")} if event_types and event_types.strip() else set(self.stuck_event_types)
        if requested_types.difference(self.stuck_event_types):
            raise HTTPException(status_code=422, detail="invalid event_types")
        configured_node_keys = list(self.task_center.nodes)
        operational_range = {"category": "node", "start_at": start_at, "end_at": end_at}
        if summary:
            detection_total = self.task_center.metrics.count_detection_events_for_range(
                start_date, end_date, results=self.stuck_detection_types,
            )
            operational_total = self.operational_events.count(
                **operational_range, actions=self.stuck_operational_types, node_keys=configured_node_keys,
            ) if configured_node_keys else 0
            summary_node_keys = {
                _stuck_preview_node_key_from_event(ref)
                for ref in self.task_center.metrics.list_detection_event_node_refs_for_range(
                    start_date,
                    end_date,
                    results=self.stuck_detection_types,
                )
            }
            if configured_node_keys:
                for ref in self.operational_events.list_node_refs(
                    **operational_range,
                    actions=self.stuck_operational_types,
                    node_keys=configured_node_keys,
                ):
                    ref_node_key = _stuck_preview_node_key_from_event(ref)
                    if ref_node_key in self.task_center.nodes:
                        summary_node_keys.add(ref_node_key)
            return _stuck_preview_range_response_base(
                start_date,
                end_date,
                total_events=detection_total + operational_total,
                preview_count=0,
                node_count=len(summary_node_keys),
                summary_only=True,
                nodes=[],
                limit=page_limit,
                cursor=cursor,
                has_more=False,
                next_cursor=None,
            )
        results = [result for result, kind in self.stuck_detection_types.items() if kind in requested_types]
        actions = [action for action, kind in self.stuck_operational_types.items() if kind in requested_types]
        detection_node_keys = [node_key] if node_key else None
        operational_node_keys = [key for key in configured_node_keys if not node_key or key == node_key]
        stats: dict[str, Any] = {}
        if decoded_cursor is None:
            detection_counts = self.task_center.metrics.count_detection_events_by_node_and_result(
                start_date, end_date, results=self.stuck_detection_types,
            )
            operational_counts = self.operational_events.count_by_node_and_action(
                **operational_range, actions=self.stuck_operational_types, node_keys=configured_node_keys,
            ) if configured_node_keys else []
            node_counts: dict[str, int] = {}
            event_type_counts = dict.fromkeys(self.stuck_event_types, 0)
            for row, kind in (
                [(row, self.stuck_detection_types[row["result"]]) for row in detection_counts]
                + [(row, self.stuck_operational_types[row["action"]]) for row in operational_counts]
            ):
                key = row["node_key"]
                count = row["count"]
                node_counts[key] = node_counts.get(key, 0) + count
                if not node_key or key == node_key:
                    event_type_counts[kind] += count
            node_order = {key: index for index, key in enumerate(self.task_center.indexes)}
            stats["available_nodes"] = [
                {
                    "node_key": key,
                    "name": self.task_center.node_configs[key].name if key in self.task_center.node_configs else key.rsplit(":", 1)[-1],
                    "event_count": node_counts[key],
                }
                for key in sorted(node_counts, key=lambda key: (node_order.get(key, len(node_order)), key))
            ]
            stats["event_type_counts"] = event_type_counts
            total_events = sum(event_type_counts[kind] for kind in requested_types)
        else:
            total_events = self.task_center.metrics.count_detection_events_for_range(
                start_date, end_date, results=results, node_keys=detection_node_keys,
            ) if results else 0
            if actions and operational_node_keys:
                total_events += self.operational_events.count(
                    **operational_range, actions=actions, node_keys=operational_node_keys,
                )
        detection_events = self.task_center.metrics.list_detection_events_for_range(
            start_date,
            end_date,
            results=results,
            node_keys=detection_node_keys,
            limit=page_limit + 1,
            **self._stuck_preview_cursor_filter("detection", decoded_cursor),
        ) if results else []
        operational_rows: list[dict[str, Any]] = []
        if actions and operational_node_keys:
            operational_rows = self.operational_events.list(
                **operational_range,
                actions=actions,
                node_keys=operational_node_keys,
                limit=page_limit + 1,
                max_limit=page_limit + 1,
                **self._stuck_preview_cursor_filter("operational", decoded_cursor),
            )
        candidates = [
            ("detection", event)
            for event in detection_events
        ] + [
            ("operational", event)
            for event in operational_rows
        ]
        candidates.sort(key=lambda item: self._stuck_preview_sort_key(item[0], item[1]), reverse=True)
        page_candidates = candidates[:page_limit]
        has_more = len(candidates) > page_limit
        next_cursor = _stuck_preview_encode_cursor(page_candidates[-1][0], page_candidates[-1][1]) if has_more and page_candidates else None
        page_detection_events = [event for source, event in page_candidates if source == "detection"]
        page_operational_rows = [event for source, event in page_candidates if source == "operational"]
        detection_contexts = self._batch_detection_run_contexts(page_detection_events)
        operational_detection_events = self._operational_detection_events_by_node(page_operational_rows)
        normalized_operational = {}
        preview_sources: list[tuple[tuple[str, int], dict[str, Any]]] = []
        for event in page_detection_events:
            preview_sources.append((("detection", _stuck_preview_event_id(event)), event))
        for event in page_operational_rows:
            event_node_key = _stuck_preview_node_key_from_event(event)
            normalized = self._normalize_operational_node_event(event, operational_detection_events.get(event_node_key, []))
            event_id = _stuck_preview_event_id(event)
            normalized_operational[event_id] = normalized
            preview_sources.append((("operational", event_id), {**event, "payload": normalized["payload"]}))
        preview_items = self._batch_event_preview_history_items(preview_sources)
        items: list[dict[str, Any]] = []
        for source, event in page_candidates:
            key = (source, _stuck_preview_event_id(event))
            if source == "detection":
                items.append(
                    self._stuck_preview_event_item(
                        event,
                        run_context=detection_contexts.get(_stuck_preview_event_id(event), {}),
                        preview_item=preview_items.get(key),
                    )
                )
                continue
            item = self._stuck_preview_operational_item(
                event,
                normalized_operational[key[1]],
                preview_item=preview_items.get(key),
            )
            if item is not None:
                items.append(item)
        if self.script_trace_store is not None:
            trace_matches = self.script_trace_store.find_snapshots_for_events([
                {"event_id": str(item["id"]),
                 "core_id": item.get("core_id"), "node_id": item.get("node_id"),
                 "screenshot_name": item.get("screenshot_name"), "captured_at": item.get("created_at")}
                for item in items if item.get("core_id") is not None and item.get("node_id") is not None
            ])
            for item in items:
                trace = trace_matches.get(str(item["id"]))
                item["trace_snapshot_id"] = trace.get("snapshot_id") if trace else None
                item["trace_category"] = trace.get("category") if trace else None
        nodes = self._stuck_preview_grouped_nodes(items)
        response = _stuck_preview_range_response_base(
            start_date,
            end_date,
            total_events=total_events,
            preview_count=sum(group["preview_count"] for group in nodes),
            node_count=len(nodes),
            summary_only=False,
            nodes=nodes,
            limit=page_limit,
            cursor=cursor,
            has_more=has_more,
            next_cursor=next_cursor,
        )
        return {**response, **stats}

    def _nearby_detection_screenshot_payload(
        self,
        created_at: str,
        timeline_kind: str | None,
        detection_events_for_node: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not timeline_kind:
            return {}
        event_time = _parse_iso_datetime(created_at)
        if event_time is None:
            return {}
        for event in detection_events_for_node:
            if _detection_timeline_kind(str(event.get("result") or "")) != timeline_kind:
                continue
            other_time = _parse_iso_datetime(str(event.get("created_at") or ""))
            if other_time is None:
                continue
            delta = (event_time - other_time).total_seconds()
            if 0 <= delta <= self.nearby_detection_seconds:
                return _detection_screenshot_payload(event)
        return {}

    def _normalize_operational_node_event(
        self,
        event: dict[str, Any],
        detection_events_for_node: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        action = str(event.get("action") or "")
        payload = dict(event.get("payload") if isinstance(event.get("payload"), dict) else {})
        if action == "core_mass_drop_detected":
            return {
                "id": f"operational:{event['id']}",
                "created_at": event["created_at"],
                "source": "core",
                "kind": "core_mass_drop_detected",
                "severity": "warning",
                "label": "集中掉线",
                "message": "核心集中掉线，槽位已释放重排",
                "timeline_kind": "other",
                "payload": {
                    "association": "core_mass_drop_detected",
                    "preview_uploaded": False,
                    "suddenly_missing": int(payload.get("suddenly_missing") or 0),
                    "logical_running": int(payload.get("logical_running") or 0),
                    "node_keys": list(payload.get("node_keys") or []),
                },
            }
        source = _payload_str(payload, "source") or ("scheduler" if action.startswith("scheduler_") else "manual")
        severity = str(event.get("severity") or "info")
        kind = action
        label = action
        timeline_kind: str | None = None

        if action in {"launch", "scheduler_launch", "scheduler_relaunch"}:
            kind = "launch"
            label = "启动"
            timeline_kind = "launch"
        elif action in {"quit", "scheduler_stop_success"}:
            kind = "stop_success"
            label = "停止"
            timeline_kind = "stop_success"
        elif action in {"scheduler_timeout_stop"}:
            kind = "timeout_stop"
            label = "超时"
            timeline_kind = "timeout_stop"
        elif action in {
            "scheduler_policy_stop",
            "scheduler_maintenance_yield_stop",
            "scheduler_patch_stop",
            "scheduler_unexpected_running_quit",
        }:
            kind = "stop_policy"
            label = "停止"
            timeline_kind = "timeout_stop"
        elif action in {"reboot", "scheduler_reboot"}:
            kind = "reboot"
            label = "重启"
            timeline_kind = "reboot"
        elif action in {"scheduler_click"}:
            kind = "click"
            label = "点击"
        elif action in {"scheduler_active_task", "scheduler_active_task_succeeded"}:
            kind = "active_task"
            label = "主动任务"
        elif action in {"scheduler_active_task_failed"}:
            kind = "active_task_failed"
            label = "主动任务失败"
            severity = "warning"
        elif action.startswith("config_guard_"):
            label = {
                "config_guard_restored": "配置已恢复",
                "config_guard_blocked_unmanaged": "配置守护拦截",
                "config_guard_restore_failed": "配置恢复失败",
                "config_guard_circuit_open": "配置守护熔断",
            }.get(action, action)
        elif action.endswith("_failed"):
            kind = "error"
            label = "失败"
            severity = "warning"

        summary = _node_event_plan_summary(payload)
        message = str(event.get("message") or "")
        if summary and summary not in message:
            message = f"{message} · {summary}"
        screenshot_payload = self._nearby_detection_screenshot_payload(
            str(event.get("created_at") or ""),
            timeline_kind,
            detection_events_for_node or [],
        )
        if screenshot_payload:
            payload.update(screenshot_payload)
        return {
            "id": f"operational:{event['id']}",
            "created_at": event["created_at"],
            "source": source,
            "kind": kind,
            "severity": severity,
            "label": label,
            "message": message,
            "timeline_kind": timeline_kind,
            "payload": payload,
        }

    def _is_significant_detection_event(self, event: dict[str, Any]) -> bool:
        result = str(event.get("result") or "")
        skipped_reason = event.get("skipped_reason")
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        if skipped_reason == "invalid_screenshot" and details.get("inspection_failures", 1) > 1:
            return False
        if result in self.significant_detection_results:
            return True
        if skipped_reason in self.significant_detection_skips:
            return True
        status = str(details.get("inspection_status") or "")
        return "error" in status.lower()

    def _normalize_detection_node_event(
        self, event: dict[str, Any], operational_events_for_node: list[dict[str, Any]],
    ) -> dict[str, Any]:
        result = str(event.get("result") or "")
        matched_rule_id = event.get("matched_rule_id")
        matched_action = event.get("matched_action")
        payload = {
            "source": "detection",
            "result": result,
            "matched_rule_id": matched_rule_id,
            "matched_action": matched_action,
            "screenshot_name": event.get("screenshot_name"),
            "previous_screenshot_name": event.get("previous_screenshot_name"),
            "warning_before": event.get("warning_before"),
            "warning_after": event.get("warning_after"),
            "need_quit": event.get("need_quit"),
            "need_reboot": event.get("need_reboot"),
            "need_click": event.get("need_click"),
            "skipped_reason": event.get("skipped_reason"),
        }
        payload.update(_detection_screenshot_payload(event))
        kind = {
            "threshold_reboot": "detection_reboot",
            "reboot": "detection_reboot",
            "quit_success": "detection_quit_success",
            "warned": "detection_warned",
            "click": "detection_click",
            "skipped": "detection_error",
        }.get(result, f"detection_{result}")
        label = {
            "warned": "警告",
            "threshold_reboot": "重启",
            "reboot": "重启",
            "quit_success": "停止",
            "click": "点击",
            "skipped": "检测失败",
        }.get(result, "检测")
        severity = "warning" if result in {"warned", "threshold_reboot", "reboot", "skipped"} else "info"
        timeline_kind = _detection_timeline_kind(result)
        if timeline_kind and self._has_nearby_operational_timeline_event(event["created_at"], timeline_kind, operational_events_for_node):
            timeline_kind = None
        rule_text = f"规则 {matched_rule_id}" if matched_rule_id else "未命中具体规则"
        action_text = f"动作 {matched_action}" if matched_action else "无动作"
        message = f"卡死检测：{label} · {rule_text} · {action_text}"
        if event.get("skipped_reason"):
            message = f"卡死检测：{label} · {event['skipped_reason']}"
        return {
            "id": f"detection:{event['id']}",
            "created_at": event["created_at"],
            "source": "detection",
            "kind": kind,
            "severity": severity,
            "label": label,
            "message": message,
            "timeline_kind": timeline_kind,
            "payload": payload,
        }

    def _has_nearby_operational_timeline_event(
        self, created_at: str, timeline_kind: str, operational_events_for_node: list[dict[str, Any]],
    ) -> bool:
        event_time = _parse_iso_datetime(created_at)
        if event_time is None:
            return False
        for event in operational_events_for_node:
            if event["timeline_kind"] != timeline_kind:
                continue
            other_time = _parse_iso_datetime(str(event.get("created_at") or ""))
            if other_time is None:
                continue
            delta = (other_time - event_time).total_seconds()
            if 0 <= delta <= self.nearby_detection_seconds:
                return True
        return False

    def node_events_response(
        self,
        core_id: str, node_id: int, limit: int, before: datetime | None, cursor: dict[str, Any] | None,
    ) -> dict[str, Any]:
        bounded_limit = self._node_events_limit(limit)
        probe_limit = bounded_limit + 1
        key = node_key(core_id, node_id)
        operational_filter = self._stuck_preview_cursor_filter("operational", cursor) if cursor else {"before": before}
        operational = self.operational_events.list(
            core_id=core_id,
            node_id=node_id,
            limit=probe_limit,
            **operational_filter,
            max_limit=probe_limit,
        )
        mass_drops = self.operational_events.list_core_mass_drop_events(
            core_id=core_id, node_id=node_id, limit=probe_limit, **operational_filter,
        )
        operational.extend(row for row in mass_drops if row["node_id"] != node_id)
        detection_filter = self._stuck_preview_cursor_filter("detection", cursor) if cursor else {"before": before}
        detection = []
        while len(detection) < probe_limit:
            batch = self.task_center.metrics.list_detection_events(key, limit=self.query_chunk_size, **detection_filter)
            detection.extend(row for row in batch if self._is_significant_detection_event(row))
            if len(batch) < self.query_chunk_size:
                break
            last = batch[-1]
            detection_filter = {"before": last["created_at"], "before_id": last["id"]}

        candidates = [("operational", row) for row in operational] + [("detection", row) for row in detection[:probe_limit]]
        candidates.sort(key=lambda item: self._stuck_preview_sort_key(*item), reverse=True)
        page = candidates[:bounded_limit]
        has_more = len(candidates) > bounded_limit
        page_events = []
        if page:
            first_at, last_at = (self._stuck_preview_sort_key(*item)[0] for item in (page[0], page[-1]))
            context_span = timedelta(seconds=self.nearby_detection_seconds)
            operational_context = [
                self._normalize_operational_node_event(row) for row in self._iter_operational_timeline_rows(
                    core_id, node_id, start_at=last_at, end_at=first_at + context_span, max_id=None,
                )
            ]
            detection_context = list(self._iter_detection_timeline_rows(
                key, start_at=last_at - context_span, end_at=first_at, max_id=None,
            ))
            detection_context.reverse()
            page_events = [
                self._normalize_operational_node_event(row, detection_context) if source == "operational"
                else self._normalize_detection_node_event(row, operational_context)
                for source, row in page
            ]
        return {
            "core_id": core_id,
            "node_id": int(node_id),
            "node_key": key,
            "limit": bounded_limit,
            "before": before.isoformat() if before else None,
            "has_more": has_more,
            "next_before": _next_before_from_events(page_events),
            "next_cursor": _stuck_preview_encode_cursor(*page[-1]) if has_more else None,
            "events": page_events,
        }

    def _timeline_event_storage_ref(self, event: dict[str, Any]) -> tuple[str, int]:
        source, separator, event_id = str(event.get("id") or "").partition(":")
        if separator != ":" or source not in self.timeline_source_order:
            raise ValueError("invalid normalized timeline event id")
        return source, int(event_id)

    def _timeline_event_sort_key(self, event: dict[str, Any]) -> tuple[datetime, int, int]:
        created_at = _parse_iso_datetime(str(event.get("created_at") or ""))
        if created_at is None:
            raise ValueError("invalid normalized timeline event time")
        source, event_id = self._timeline_event_storage_ref(event)
        return created_at, self.timeline_source_order[source], event_id

    def _timeline_event_group(self, event: dict[str, Any]) -> str | None:
        timeline_kind = event.get("timeline_kind")
        if not timeline_kind:
            return None
        kind = str(timeline_kind)
        return kind if kind in self.timeline_event_kinds[:-1] else "other"

    def _timeline_event_time_ms(self, event: dict[str, Any]) -> int:
        return _safe_local_timestamp_ms(self._timeline_event_sort_key(event)[0])

    def _iter_operational_timeline_rows(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime,
        end_at: datetime,
        max_id: int | None,
    ) -> Iterator[dict[str, Any]]:
        scope = dict(core_id=core_id, node_id=node_id, start_at=start_at, end_at=end_at, max_id=max_id)
        yield from heapq.merge(
            self._iter_node_operational_rows(**scope),
            self.operational_events.list_core_mass_drop_events(**scope),
            key=lambda row: (row["created_at"], row["id"]),
        )

    def _iter_node_operational_rows(
        self, *, core_id: str, node_id: int, start_at: datetime, end_at: datetime, max_id: int | None,
    ) -> Iterator[dict[str, Any]]:
        after_created_at: str | None = None
        after_id: int | None = None
        while True:
            rows = self.operational_events.list_timeline_events(
                core_id=core_id,
                node_id=node_id,
                start_at=start_at,
                end_at=end_at,
                max_id=max_id,
                after_created_at=after_created_at,
                after_id=after_id,
                limit=self.query_chunk_size,
            )
            if not rows:
                return
            for row in rows:
                yield row
            last = rows[-1]
            after_created_at = str(last.get("created_at") or "")
            after_id = int(last["id"])
            if len(rows) < self.query_chunk_size:
                return

    def _iter_detection_timeline_rows(
        self,
        node_key_value: str,
        *,
        start_at: datetime,
        end_at: datetime,
        max_id: int | None,
    ) -> Iterator[dict[str, Any]]:
        after_created_at: str | None = None
        after_id: int | None = None
        while True:
            rows = self.task_center.metrics.list_timeline_detection_events(
                node_key_value,
                start_at=start_at,
                end_at=end_at,
                max_id=max_id,
                after_created_at=after_created_at,
                after_id=after_id,
                limit=self.query_chunk_size,
            )
            if not rows:
                return
            for row in rows:
                yield row
            last = rows[-1]
            after_created_at = str(last.get("created_at") or "")
            after_id = int(last["id"])
            if len(rows) < self.query_chunk_size:
                return

    def _merge_timeline_rows(
        self,
        operational_rows: Iterator[dict[str, Any]],
        detection_rows: Iterator[dict[str, Any]],
    ) -> Iterator[tuple[str, datetime, dict[str, Any]]]:
        operational = _next_valid_timeline_row(operational_rows)
        detection = _next_valid_timeline_row(detection_rows)
        while operational is not None or detection is not None:
            if detection is None:
                use_operational = True
            elif operational is None:
                use_operational = False
            else:
                operational_key = (operational[0], self.timeline_source_order["operational"], operational[1])
                detection_key = (detection[0], self.timeline_source_order["detection"], detection[1])
                use_operational = operational_key <= detection_key
            if use_operational:
                assert operational is not None
                created_at, _event_id, row = operational
                yield "operational", created_at, row
                operational = _next_valid_timeline_row(operational_rows)
            else:
                assert detection is not None
                created_at, _event_id, row = detection
                yield "detection", created_at, row
                detection = _next_valid_timeline_row(detection_rows)

    def _iter_timeline_events_for_node(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime,
        end_at: datetime,
        operational_max_id: int | None,
        detection_max_id: int | None,
    ) -> Iterator[dict[str, Any]]:
        key = node_key(core_id, node_id)
        operational_rows = self._iter_operational_timeline_rows(
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at + timedelta(seconds=self.nearby_detection_seconds),
            max_id=operational_max_id,
        )
        detection_rows = self._iter_detection_timeline_rows(
            key,
            start_at=start_at - timedelta(seconds=self.nearby_detection_seconds),
            end_at=end_at,
            max_id=detection_max_id,
        )
        merged_rows = self._merge_timeline_rows(operational_rows, detection_rows)

        # Hold detections for 180 seconds so a later operational event can absorb and suppress them.
        pending_detections: deque[_PendingTimelineDetection] = deque()
        recent_by_kind: dict[str, deque[_PendingTimelineDetection]] = {}
        unmatched_by_kind: dict[str, deque[_PendingTimelineDetection]] = {}
        ready: list[tuple[tuple[datetime, int, int], int, dict[str, Any]]] = []
        ready_sequence = 0

        def push_ready(event: dict[str, Any]) -> None:
            nonlocal ready_sequence
            event_time = self._timeline_event_sort_key(event)[0]
            if not start_at <= event_time <= end_at:
                return
            ready_sequence += 1
            heapq.heappush(ready, (self._timeline_event_sort_key(event), ready_sequence, event))

        def finalize_detection(item: _PendingTimelineDetection) -> None:
            recent = recent_by_kind[item.timeline_kind]
            if not recent or recent[0] is not item:  # pragma: no cover - internal ordering invariant
                raise RuntimeError("timeline detection ordering is inconsistent")
            recent.popleft()
            if not recent:
                recent_by_kind.pop(item.timeline_kind, None)
            if item.suppressed:
                return
            unmatched = unmatched_by_kind[item.timeline_kind]
            if not unmatched or unmatched[0] is not item:  # pragma: no cover - internal ordering invariant
                raise RuntimeError("timeline unmatched detection ordering is inconsistent")
            unmatched.popleft()
            if not unmatched:
                unmatched_by_kind.pop(item.timeline_kind, None)
            push_ready(item.event)

        def finalize_before(cutoff: datetime, *, inclusive: bool) -> None:
            while pending_detections:
                created_at = pending_detections[0].created_at
                if created_at > cutoff or (created_at == cutoff and not inclusive):
                    return
                finalize_detection(pending_detections.popleft())

        def drain_ready(cutoff: datetime | None, *, inclusive: bool = True) -> Iterator[dict[str, Any]]:
            while ready:
                created_at = ready[0][0][0]
                if cutoff is not None and (created_at > cutoff or (created_at == cutoff and not inclusive)):
                    return
                yield heapq.heappop(ready)[2]

        group_time: datetime | None = None
        group_rows: list[tuple[str, dict[str, Any]]] = []

        def process_group(created_at: datetime, rows: list[tuple[str, dict[str, Any]]]) -> Iterator[dict[str, Any]]:
            cutoff = created_at - timedelta(seconds=self.nearby_detection_seconds)
            finalize_before(cutoff, inclusive=False)
            yield from drain_ready(cutoff, inclusive=False)

            for source, row in rows:
                if source != "detection":
                    continue
                event = self._normalize_detection_node_event(row, [])
                timeline_kind = self._timeline_event_group(event)
                if timeline_kind is None:
                    continue
                item = _PendingTimelineDetection(
                    row=row,
                    event=event,
                    created_at=created_at,
                    timeline_kind=timeline_kind,
                )
                pending_detections.append(item)
                recent_by_kind.setdefault(timeline_kind, deque()).append(item)
                unmatched_by_kind.setdefault(timeline_kind, deque()).append(item)

            for source, row in rows:
                if source != "operational":
                    continue
                event = self._normalize_operational_node_event(row)
                timeline_kind = self._timeline_event_group(event)
                if timeline_kind is None:
                    continue
                recent = recent_by_kind.get(timeline_kind)
                if recent:
                    event = self._normalize_operational_node_event(row, [recent[-1].row])
                unmatched = unmatched_by_kind.get(timeline_kind)
                if unmatched:
                    while unmatched:
                        item = unmatched.popleft()
                        item.suppressed = True
                    unmatched_by_kind.pop(timeline_kind, None)
                push_ready(event)

            finalize_before(cutoff, inclusive=True)
            yield from drain_ready(cutoff, inclusive=True)

        for source, created_at, row in merged_rows:
            if group_time is None:
                group_time = created_at
            if created_at != group_time:
                yield from process_group(group_time, group_rows)
                group_rows = []
                group_time = created_at
            group_rows.append((source, row))
        if group_time is not None:
            yield from process_group(group_time, group_rows)
        while pending_detections:
            finalize_detection(pending_detections.popleft())
        yield from drain_ready(None)

    def _timeline_events_for_node(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime,
        end_at: datetime,
        operational_max_id: int | None = None,
        detection_max_id: int | None = None,
    ) -> list[dict[str, Any]]:
        return list(
            self._iter_timeline_events_for_node(
                core_id,
                node_id,
                start_at=start_at,
                end_at=end_at,
                operational_max_id=operational_max_id,
                detection_max_id=detection_max_id,
            )
        )

    def _iter_numbered_timeline_events(
        self,
        core_id: str,
        node_id: int,
        *,
        start_at: datetime,
        end_at: datetime,
        snapshot: dict[str, int],
        cursor_key: tuple[datetime, int, int] | None = None,
    ) -> Iterator[dict[str, Any]]:
        scan_start = (cursor_key[0] if cursor_key else start_at).replace(hour=0, minute=0, second=0, microsecond=0)
        day = None
        counts: dict[str, int] = {}
        for event in self._iter_timeline_events_for_node(core_id, node_id, start_at=scan_start, end_at=end_at, **snapshot):
            key = self._timeline_event_sort_key(event)
            event_day = key[0].date()
            if event_day != day:
                day = event_day
                counts.clear()
            group = self._timeline_event_group(event)
            if group is not None:
                counts[group] = counts.get(group, 0) + 1
                event["daily_occurrence_index"] = counts[group]
            if key[0] >= start_at and (cursor_key is None or key > cursor_key):
                yield event

    def _timeline_event_metadata(self, core_id: str, node_id: int) -> dict[str, Any]:
        key = node_key(core_id, node_id)
        operational = self.operational_events.timeline_event_metadata(core_id=core_id, node_id=node_id)
        detection = self.task_center.metrics.timeline_detection_event_metadata(key)
        start_values = [
            parsed
            for value in (operational.get("start_at"), detection.get("start_at"))
            if (parsed := _parse_iso_datetime(value)) is not None
        ]
        end_values = [
            parsed
            for value in (operational.get("end_at"), detection.get("end_at"))
            if (parsed := _parse_iso_datetime(value)) is not None
        ]
        history_start = min(start_values) if start_values else None
        history_end = max(end_values) if end_values else None
        operational_start = _parse_iso_datetime(operational.get("start_at"))
        detection_start = _parse_iso_datetime(detection.get("start_at"))
        if detection_start is not None and (operational_start is None or detection_start < operational_start):
            boundary_events = self._timeline_events_for_node(
                core_id,
                node_id,
                start_at=detection_start,
                end_at=detection_start + timedelta(seconds=self.nearby_detection_seconds),
            )
            if boundary_events:
                history_start = min(self._timeline_event_sort_key(event)[0] for event in boundary_events)
        return {
            "history_start_ms": _safe_local_timestamp_ms(history_start) if history_start is not None else None,
            "history_end_ms": _safe_local_timestamp_ms(history_end) if history_end is not None else None,
            "version": {
                "operational": operational,
                "detection": detection,
            },
        }

    def _timeline_counts(self, events: list[dict[str, Any]]) -> dict[str, int]:
        counts = {kind: 0 for kind in self.timeline_event_kinds}
        for event in events:
            kind = self._timeline_event_group(event)
            if kind is not None:
                counts[kind] += 1
        return counts

    def _timeline_revision(
        self,
        events: list[dict[str, Any]],
        *,
        start_ms: int,
        end_ms: int,
        global_version: dict[str, Any],
        bucket_count: int | None = None,
    ) -> str:
        source = {
            "version": self.timeline_cursor_version,
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "bucket_count": bucket_count,
            "global_version": global_version,
            "events": [
                [event.get("id"), event.get("created_at"), event.get("timeline_kind"), event.get("daily_occurrence_index")]
                for event in events
            ],
        }
        encoded = json.dumps(source, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]

    def _timeline_page_snapshot(self, core_id: str, node_id: int) -> dict[str, int]:
        operational = self.operational_events.timeline_event_metadata(core_id=core_id, node_id=node_id)
        detection = self.task_center.metrics.timeline_detection_event_metadata(node_key(core_id, node_id))
        return {
            "operational_max_id": max(0, int(operational.get("max_id") or 0)),
            "detection_max_id": max(0, int(detection.get("max_id") or 0)),
        }

    def _timeline_page_revision(
        self,
        *,
        core_id: str,
        node_id: int,
        start_ms: int,
        end_ms: int,
        snapshot: dict[str, int],
        total_count: int,
    ) -> str:
        source = {
            "version": self.timeline_cursor_version,
            "core_id": str(core_id),
            "node_id": int(node_id),
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "snapshot": snapshot,
            "total_count": max(0, int(total_count)),
        }
        encoded = json.dumps(source, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]

    def _timeline_encode_cursor(
        self,
        *,
        core_id: str,
        node_id: int,
        start_ms: int,
        end_ms: int,
        revision: str,
        snapshot: dict[str, int],
        total_count: int,
        event: dict[str, Any],
    ) -> str:
        source, event_id = self._timeline_event_storage_ref(event)
        payload = {
            "v": self.timeline_cursor_version,
            "core_id": str(core_id),
            "node_id": int(node_id),
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "revision": str(revision),
            "snapshot": {
                "operational_max_id": int(snapshot["operational_max_id"]),
                "detection_max_id": int(snapshot["detection_max_id"]),
            },
            "total_count": max(0, int(total_count)),
            "created_at": str(event.get("created_at") or ""),
            "source": source,
            "id": event_id,
        }
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")

    def _timeline_decode_cursor(
        self,
        cursor: str,
        *,
        core_id: str,
        node_id: int,
        start_ms: int,
        end_ms: int,
    ) -> dict[str, Any]:
        try:
            raw = cursor.encode("ascii")
            raw += b"=" * (-len(raw) % 4)
            payload = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("cursor payload must be an object")
            if int(payload.get("v")) != self.timeline_cursor_version:
                raise ValueError("cursor version mismatch")
            if str(payload.get("core_id")) != str(core_id) or int(payload.get("node_id")) != int(node_id):
                raise ValueError("cursor node mismatch")
            if int(payload.get("start_ms")) != int(start_ms) or int(payload.get("end_ms")) != int(end_ms):
                raise ValueError("cursor range mismatch")
            snapshot_payload = payload.get("snapshot")
            if not isinstance(snapshot_payload, dict):
                raise ValueError("cursor snapshot is invalid")
            snapshot = {
                "operational_max_id": int(snapshot_payload.get("operational_max_id")),
                "detection_max_id": int(snapshot_payload.get("detection_max_id")),
            }
            if any(value < 0 for value in snapshot.values()):
                raise ValueError("cursor snapshot is invalid")
            total_count = int(payload.get("total_count"))
            if total_count < 0:
                raise ValueError("cursor total count is invalid")
            revision = self._timeline_page_revision(
                core_id=core_id,
                node_id=node_id,
                start_ms=start_ms,
                end_ms=end_ms,
                snapshot=snapshot,
                total_count=total_count,
            )
            if str(payload.get("revision") or "") != revision:
                raise ValueError("cursor revision mismatch")
            source = str(payload.get("source") or "")
            if source not in self.timeline_source_order:
                raise ValueError("cursor source is invalid")
            created_at = _parse_iso_datetime(str(payload.get("created_at") or ""))
            if created_at is None:
                raise ValueError("cursor time is invalid")
            event_id = int(payload.get("id"))
            if event_id <= 0:
                raise ValueError("cursor id is invalid")
            if event_id > snapshot[f"{source}_max_id"]:
                raise ValueError("cursor id exceeds snapshot")
        except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as error:
            raise HTTPException(status_code=422, detail="invalid timeline cursor") from error
        return {
            "key": (created_at, self.timeline_source_order[source], event_id),
            "snapshot": snapshot,
            "revision": revision,
            "total_count": total_count,
        }

    def timeline_events_page_response(
        self,
        core_id: str,
        node_id: int,
        *,
        start_ms: int,
        end_ms: int,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        start_at, end_at = _validate_timeline_window(start_ms, end_ms)
        page_limit = max(1, min(self.timeline_page_limit_max, int(limit)))
        probe_limit = page_limit + 1
        if cursor:
            decoded_cursor = self._timeline_decode_cursor(
                cursor,
                core_id=core_id,
                node_id=node_id,
                start_ms=start_ms,
                end_ms=end_ms,
            )
            snapshot = decoded_cursor["snapshot"]
            revision = str(decoded_cursor["revision"])
            cursor_key = decoded_cursor["key"]
            total_count = int(decoded_cursor["total_count"])
            events_probe: list[dict[str, Any]] = []
            for event in self._iter_numbered_timeline_events(
                core_id,
                node_id,
                start_at=start_at,
                end_at=end_at,
                snapshot=snapshot,
                cursor_key=cursor_key,
            ):
                events_probe.append(event)
                if len(events_probe) >= probe_limit:
                    break
        else:
            snapshot = self._timeline_page_snapshot(core_id, node_id)
            cursor_key = None
            events_probe = []
            total_count = 0
            for event in self._iter_numbered_timeline_events(
                core_id,
                node_id,
                start_at=start_at,
                end_at=end_at,
                snapshot=snapshot,
            ):
                total_count += 1
                if len(events_probe) < probe_limit:
                    events_probe.append(event)
            revision = self._timeline_page_revision(
                core_id=core_id,
                node_id=node_id,
                start_ms=start_ms,
                end_ms=end_ms,
                snapshot=snapshot,
                total_count=total_count,
            )
        page_events = events_probe[:page_limit]
        has_more = len(events_probe) > page_limit
        next_cursor = None
        if has_more and page_events:
            next_cursor = self._timeline_encode_cursor(
                core_id=core_id,
                node_id=node_id,
                start_ms=start_ms,
                end_ms=end_ms,
                revision=revision,
                snapshot=snapshot,
                total_count=total_count,
                event=page_events[-1],
            )
        return {
            "core_id": core_id,
            "node_id": int(node_id),
            "node_key": node_key(core_id, node_id),
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "limit": page_limit,
            "revision": revision,
            "total_count": total_count,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "events": page_events,
        }

    def timeline_events_summary_response(
        self,
        core_id: str,
        node_id: int,
        *,
        start_ms: int,
        end_ms: int,
        bucket_count: int,
    ) -> dict[str, Any]:
        start_at, end_at = _validate_timeline_window(start_ms, end_ms)
        metadata = self._timeline_event_metadata(core_id, node_id)
        window_start_ms = int(start_ms)
        window_end_ms = int(end_ms)
        window_events = list(self._iter_numbered_timeline_events(
            core_id,
            node_id,
            start_at=start_at,
            end_at=end_at,
            snapshot={
                "operational_max_id": int(metadata["version"]["operational"].get("max_id") or 0),
                "detection_max_id": int(metadata["version"]["detection"].get("max_id") or 0),
            },
        ))
        safe_bucket_count = max(1, min(1024, int(bucket_count)))
        duration_ms = max(1, window_end_ms - window_start_ms)
        buckets_by_index: dict[int, dict[str, Any]] = {}
        representative_distances: dict[int, dict[str, int]] = {}
        for event in window_events:
            kind = self._timeline_event_group(event)
            if kind is None:
                continue
            event_ms = self._timeline_event_time_ms(event)
            bucket_index = min(
                safe_bucket_count - 1,
                max(0, ((event_ms - window_start_ms) * safe_bucket_count) // duration_ms),
            )
            bucket = buckets_by_index.setdefault(
                bucket_index,
                {
                    "index": bucket_index,
                    "start_ms": window_start_ms + (duration_ms * bucket_index) // safe_bucket_count,
                    "end_ms": window_start_ms + (duration_ms * (bucket_index + 1)) // safe_bucket_count,
                    "counts": {event_kind: 0 for event_kind in self.timeline_event_kinds},
                    "representatives": {event_kind: None for event_kind in self.timeline_event_kinds},
                },
            )
            bucket["counts"][kind] += 1
            midpoint_ms = (int(bucket["start_ms"]) + int(bucket["end_ms"])) // 2
            distance = abs(event_ms - midpoint_ms)
            kind_distances = representative_distances.setdefault(bucket_index, {})
            current = bucket["representatives"][kind]
            if (
                current is None
                or distance < kind_distances[kind]
                or (distance == kind_distances[kind] and self._timeline_event_sort_key(event) < self._timeline_event_sort_key(current))
            ):
                bucket["representatives"][kind] = event
                kind_distances[kind] = distance

        return {
            "core_id": core_id,
            "node_id": int(node_id),
            "node_key": node_key(core_id, node_id),
            "history_start_ms": metadata["history_start_ms"],
            "history_end_ms": metadata["history_end_ms"],
            "global_start_ms": metadata["history_start_ms"],
            "global_end_ms": metadata["history_end_ms"],
            "window_start_ms": window_start_ms,
            "window_end_ms": window_end_ms,
            "total_count": len(window_events),
            "counts": self._timeline_counts(window_events),
            "bucket_count": safe_bucket_count,
            "revision": self._timeline_revision(
                window_events,
                start_ms=window_start_ms,
                end_ms=window_end_ms,
                global_version=metadata["version"],
                bucket_count=safe_bucket_count,
            ),
            "buckets": [buckets_by_index[index] for index in sorted(buckets_by_index)],
        }
