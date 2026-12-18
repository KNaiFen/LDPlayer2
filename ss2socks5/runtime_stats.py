from __future__ import annotations

from collections import Counter
from collections import defaultdict
import asyncio
from copy import deepcopy
import json
import logging
import os
import time
from typing import Any


LOG = logging.getLogger("ss2socks5.metrics")


class RuntimeStats:
    def __init__(
        self,
        *,
        interval_seconds: float | None = None,
        slow_log_ms: float | None = None,
        enabled: bool | None = None,
    ):
        self.enabled = _env_bool("SS2SOCKS5_STATS_ENABLED", True) if enabled is None else enabled
        self.interval_seconds = (
            _env_float("SS2SOCKS5_STATS_INTERVAL_SECONDS", 30.0)
            if interval_seconds is None
            else interval_seconds
        )
        self.slow_log_ms = (
            _env_float("SS2SOCKS5_SLOW_LOG_MS", 1000.0)
            if slow_log_ms is None
            else slow_log_ms
        )
        self._started_at = time.monotonic()
        self._last_report_at = self._started_at
        self._last_process_time = time.process_time()
        self._counters: Counter[str] = Counter()
        self._samples: dict[str, list[float]] = defaultdict(list)
        self._tcp_active = 0
        self._udp_sessions_active = 0
        self._last_snapshot: dict[str, Any] = {"counters": {}, "latency_ms": {}}
        self._report_task: asyncio.Task | None = None

    def start(self) -> None:
        if not self.enabled or self._report_task is not None:
            return
        self._report_task = asyncio.create_task(self._run_reporter())

    async def stop(self) -> None:
        if self._report_task is not None:
            self._report_task.cancel()
            await asyncio.gather(self._report_task, return_exceptions=True)
            self._report_task = None
        if self.enabled:
            self.report(loop_lag_ms=0.0, final=True)

    def tcp_started(self, egress_index: str) -> None:
        self._tcp_active += 1
        self.increment("tcp.started", egress_index=egress_index)

    def tcp_connected(self, egress_index: str) -> None:
        self.increment("tcp.connected", egress_index=egress_index)

    def tcp_finished(self, egress_index: str, result: str) -> None:
        self._tcp_active = max(0, self._tcp_active - 1)
        self.increment(f"tcp.finished.{result}", egress_index=egress_index)

    def udp_received(self, egress_index: str) -> None:
        self.increment("udp.received", egress_index=egress_index)

    def udp_forwarded(self, egress_index: str) -> None:
        self.increment("udp.forwarded", egress_index=egress_index)

    def udp_failed(self, egress_index: str, result: str) -> None:
        self.increment(f"udp.failed.{result}", egress_index=egress_index)

    def udp_session_opened(self, egress_index: str) -> None:
        self._udp_sessions_active += 1
        self.increment("udp.session.opened", egress_index=egress_index)

    def udp_session_closed(self, egress_index: str) -> None:
        self._udp_sessions_active = max(0, self._udp_sessions_active - 1)
        self.increment("udp.session.closed", egress_index=egress_index)

    def increment(
        self,
        name: str,
        amount: int = 1,
        *,
        egress_index: str | None = None,
    ) -> None:
        self._counters[_metric_key(name, egress_index)] += amount

    def observe(
        self,
        name: str,
        value: float,
        *,
        egress_index: str | None = None,
    ) -> None:
        self._samples[_metric_key(name, egress_index)].append(value)

    def add_bytes(self, name: str, amount: int, *, egress_index: str | None = None) -> None:
        if amount > 0:
            self.increment(name, amount=amount, egress_index=egress_index)

    def log_slow(self, name: str, duration_ms: float, **fields: Any) -> None:
        if duration_ms < self.slow_log_ms:
            return
        payload = {
            "event": "slow",
            "name": name,
            "duration_ms": round(duration_ms, 3),
            **fields,
        }
        LOG.warning("SLOW %s", _json(payload))

    def snapshot(self) -> dict[str, Any]:
        return {
            **deepcopy(self._last_snapshot),
            "uptime_s": round(time.monotonic() - self._started_at, 3),
            "tcp_active": self._tcp_active,
            "udp_sessions_active": self._udp_sessions_active,
        }

    def report(self, *, loop_lag_ms: float, final: bool = False) -> None:
        now = time.monotonic()
        process_now = time.process_time()
        interval_s = max(0.001, now - self._last_report_at)
        cpu_pct = max(0.0, (process_now - self._last_process_time) / interval_s * 100)
        payload = {
            "event": "metrics",
            "final": final,
            "uptime_s": round(now - self._started_at, 3),
            "interval_s": round(interval_s, 3),
            "loop_lag_ms": round(max(0.0, loop_lag_ms), 3),
            "process_cpu_pct": round(cpu_pct, 3),
            "tcp_active": self._tcp_active,
            "udp_sessions_active": self._udp_sessions_active,
            "counters": dict(sorted(self._counters.items())),
            "latency_ms": _sample_summary(self._samples),
        }
        if not final:
            self._last_snapshot = payload
        LOG.info("METRICS %s", _json(payload))
        self._counters.clear()
        self._samples.clear()
        self._last_report_at = now
        self._last_process_time = process_now

    async def _run_reporter(self) -> None:
        while True:
            expected = time.monotonic() + self.interval_seconds
            await asyncio.sleep(self.interval_seconds)
            self.report(loop_lag_ms=(time.monotonic() - expected) * 1000)


def _metric_key(name: str, egress_index: str | None) -> str:
    if egress_index is None:
        return name
    return f"{name}.egress_{egress_index}"


def _sample_summary(samples: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    summary: dict[str, dict[str, float]] = {}
    for key, values in sorted(samples.items()):
        if not values:
            continue
        ordered = sorted(values)
        summary[key] = {
            "count": len(ordered),
            "avg": round(sum(ordered) / len(ordered), 3),
            "p95": round(_percentile(ordered, 0.95), 3),
            "max": round(ordered[-1], 3),
        }
    return summary


def _percentile(ordered: list[float], fraction: float) -> float:
    if len(ordered) == 1:
        return ordered[0]
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))
