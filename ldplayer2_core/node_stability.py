from __future__ import annotations

from bisect import insort
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from operator import attrgetter
from typing import Any, Iterable, Mapping


_WEIGHTS = {"reboot": 10, "relaunch": 15, "timeout": 15, "error": 20}
STABILITY_EVENT_TYPES = frozenset((*_WEIGHTS, "clean_success", "reset"))
PRIMARY_WINDOW = timedelta(hours=6)
RETENTION_WINDOW = timedelta(hours=24)
HYDRATION_WINDOW = timedelta(hours=48)
OBSERVATION_HEAVY_WINDOW = timedelta(hours=12)
MAX_EVENTS_PER_NODE = 512


@dataclass(frozen=True)
class StabilityEvent:
    ts: datetime
    kind: str


@dataclass(frozen=True)
class NodeStabilityEvaluation:
    level: str
    score: int
    reasons: tuple[str, ...]
    reboots_6h: int
    relaunches_6h: int
    timeouts_6h: int
    errors_6h: int
    reboots_24h: int
    relaunches_24h: int
    timeouts_24h: int
    errors_24h: int


@dataclass
class _NodeStabilityState:
    events: list[StabilityEvent] = field(default_factory=list)
    clean_success_streak: int = 0
    escalated_critical_at: datetime | None = None


class NodeStabilityTracker:
    def __init__(self) -> None:
        self._states: dict[str, _NodeStabilityState] = {}

    def record(self, node_key: str, event_type: str, when: datetime, *, current_reboot_count: int = 0) -> None:
        if event_type not in STABILITY_EVENT_TYPES:
            raise ValueError(f"unsupported stability event: {event_type}")
        if event_type == "reset":
            self._states.pop(node_key, None)
            return

        if event_type == "clean_success" and node_key not in self._states:
            return
        state = self._states.setdefault(node_key, _NodeStabilityState())
        cutoff = when - RETENTION_WINDOW
        state.events[:] = [event for event in state.events if event.ts >= cutoff]
        if state.escalated_critical_at is not None and state.escalated_critical_at < cutoff:
            state.escalated_critical_at = None

        if event_type == "clean_success":
            if state.events:
                state.clean_success_streak += 1
                if state.clean_success_streak >= 2:
                    self._states.pop(node_key)
            return

        state.clean_success_streak = 0
        insort(state.events, StabilityEvent(when, event_type), key=attrgetter("ts"))
        del state.events[:-MAX_EVENTS_PER_NODE]
        recent_cutoff = when - PRIMARY_WINDOW
        pen_6h = sum(_WEIGHTS[event.kind] for event in state.events if event.ts >= recent_cutoff)
        pen_24h = sum(_WEIGHTS[event.kind] for event in state.events)
        if pen_6h >= 60 or pen_24h >= 120 or current_reboot_count >= 4:
            state.escalated_critical_at = when

    def has_history(self, node_key: str, *, now: datetime) -> bool:
        state = self._states.get(node_key)
        if state is None or not state.events:
            return False
        return any(now - event.ts <= RETENTION_WINDOW for event in state.events)

    def evaluate(
        self, node_key: str, *, now: datetime, running: bool = False, current_reboot_count: int = 0
    ) -> NodeStabilityEvaluation:
        state = self._states.get(node_key)
        events_24h = [event for event in state.events if now - event.ts <= RETENTION_WINDOW] if state else []
        counts_24h = Counter(event.kind for event in events_24h)
        counts_6h = Counter(event.kind for event in events_24h if now - event.ts <= PRIMARY_WINDOW)
        pen_6h = sum(counts_6h[kind] * weight for kind, weight in _WEIGHTS.items())
        pen_24h = sum(counts_24h[kind] * weight for kind, weight in _WEIGHTS.items())
        cur_boost = (60 if current_reboot_count >= 4 else 30 if current_reboot_count >= 2 else 0) if running else 0

        eff_6h = pen_6h
        carry_24h = 0
        in_observation = False
        if events_24h and state is not None:
            if state.clean_success_streak == 1:
                eff_6h = max(0, pen_6h - 20)
                escalated_at = state.escalated_critical_at
                in_observation = (
                    escalated_at is not None
                    and now - escalated_at <= RETENTION_WINDOW
                    and (pen_6h > 0 or (pen_24h >= 120 and now - escalated_at <= OBSERVATION_HEAVY_WINDOW))
                )
            elif pen_24h >= 60:
                carry_24h = pen_24h // 2

        if in_observation and cur_boost < 60:
            score = min(max(eff_6h, cur_boost, 30), 55)
            level = "warning"
        else:
            score = max(eff_6h, carry_24h, cur_boost)
            level = "critical" if score >= 60 else "warning" if score >= 30 else "normal"

        reasons = []
        if level != "normal":
            if in_observation:
                reasons.append("恢复观察中（已稳定 1 轮）")
            labels = {"reboot": "重启", "relaunch": "意外补拉", "timeout": "超时", "error": "执行错误"}
            reasons.extend(f"近6小时{label} {counts_6h[kind]} 次" for kind, label in labels.items() if counts_6h[kind])
            if cur_boost:
                reasons.append(f"本轮重启 {current_reboot_count} 次")
            if (carry_24h >= 30 and eff_6h < carry_24h) or (in_observation and not counts_6h):
                summary = "、".join(f"{label} {counts_24h[kind]} 次" for kind, label in labels.items() if counts_24h[kind])
                label = "24小时内累计异常" if in_observation else "24小时内异常未恢复"
                reasons.append(f"{label}（{summary}）")

        return NodeStabilityEvaluation(
            level, score, tuple(reasons),
            counts_6h["reboot"], counts_6h["relaunch"], counts_6h["timeout"], counts_6h["error"],
            counts_24h["reboot"], counts_24h["relaunch"], counts_24h["timeout"], counts_24h["error"],
        )

    def hydrate(self, events: Iterable[Mapping[str, Any]], *, now: datetime | None = None) -> None:
        self._states.clear()
        rows = []
        for row in events:
            event_type = row.get("event_type")
            node_key = row.get("node_key")
            if not isinstance(event_type, str) or event_type not in STABILITY_EVENT_TYPES or not isinstance(node_key, str):
                continue
            try:
                when = datetime.fromisoformat(row.get("created_at"))
                row_id = int(row.get("id", 0))
                reboot_count = int(row.get("current_reboot_count", 0))
            except (TypeError, ValueError, OverflowError):
                continue
            # Persisted timestamps use the same local wall clock as the scheduler.
            if when.tzinfo is not None:
                continue
            rows.append((when, row_id, node_key, event_type, reboot_count))
        for when, _, node_key, event_type, reboot_count in sorted(rows, key=lambda row: (row[0], row[1])):
            self.record(node_key, event_type, when, current_reboot_count=reboot_count)
        if now is not None:
            cutoff = now - RETENTION_WINDOW
            for node_key, state in list(self._states.items()):
                state.events[:] = [event for event in state.events if event.ts >= cutoff]
                if state.escalated_critical_at is not None and state.escalated_critical_at < cutoff:
                    state.escalated_critical_at = None
                if not state.events:
                    self._states.pop(node_key)
