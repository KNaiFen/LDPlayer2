from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Awaitable, Callable

from .diagnostics import Redactor, utc_text
from .logger import log


RETRY_DELAYS = (2, 5, 15, 30)
FAULT_STATES = {"degraded", "restarting", "failed"}


@dataclass
class Progress:
    name: str
    generation: int = 0
    state: str = "stopped"
    last_progress_utc: str | None = None
    expected_wake_at: str | None = None
    restart_count: int = 0
    last_error: str | None = None
    queue_depth: int = 0
    detail: str = ""
    _deadline: float | None = field(default=None, repr=False)

    def advance(self, *, wait: float | None = None, budget: float = 60, queue_depth: int = 0, detail: str = "") -> None:
        now = datetime.now(timezone.utc)
        self.last_progress_utc = utc_text(now)
        self.expected_wake_at = utc_text(now + timedelta(seconds=wait)) if wait is not None else None
        self._deadline = monotonic() + (wait or 0) + budget
        self.queue_depth = queue_depth
        self.detail = detail

    def idle(self, *, detail: str = "waiting for work", progressed: bool = True) -> None:
        if progressed:
            self.advance(detail=detail)
        self.detail = detail
        self.expected_wake_at = self._deadline = None

    def snapshot(self) -> dict:
        return {key: value for key, value in vars(self).items() if not key.startswith("_")}


@dataclass
class _Component:
    progress: Progress
    run: Callable[[Progress], Awaitable[None]] | None
    task: asyncio.Task | None = None
    failures: deque[float] = field(default_factory=deque)
    next_attempt: float = 0
    settling: bool = False
    cancel_requested: bool = False


class SubsystemSupervisor:
    def __init__(self, redact: Redactor, *, retry_delays: tuple[float, ...] = RETRY_DELAYS,
                 stop_timeout: float = 5, poll_seconds: float = 0.5) -> None:
        self.redact = redact
        self.retry_delays = retry_delays
        self.stop_timeout = stop_timeout
        self.poll_seconds = poll_seconds
        self._components: dict[str, _Component] = {}
        self._watchdog: asyncio.Task | None = None
        self._operations: set[asyncio.Task] = set()
        self._closed = False

    def register(self, name: str, run: Callable[[Progress], Awaitable[None]] | None = None) -> Progress:
        if name in self._components:
            raise ValueError(f"duplicate subsystem: {name}")
        progress = Progress(name)
        self._components[name] = _Component(progress, run)
        return progress

    def progress(self, name: str) -> Progress:
        return self._components[name].progress

    def start(self) -> None:
        for entry in self._components.values():
            if entry.run is not None:
                self._launch(entry)
        self._watchdog = asyncio.create_task(self._watch())

    def _launch(self, entry: _Component) -> None:
        assert entry.run is not None and (entry.task is None or entry.task.done())
        health = entry.progress
        health.restart_count += int(health.generation > 0)
        health.generation += 1
        health.state = "healthy"
        health.advance(detail="starting")
        entry.cancel_requested = False
        entry.task = asyncio.create_task(entry.run(health), name=f"subsystem:{health.name}:{health.generation}")

    def _failure(self, entry: _Component, error: str, exception: BaseException | None = None) -> None:
        now = monotonic()
        while entry.failures and now - entry.failures[0] > 600:
            entry.failures.popleft()
        entry.failures.append(now)
        entry.progress.last_error = self.redact.text(error)
        entry.progress.state = "failed" if len(entry.failures) >= 5 else "restarting"
        entry.next_attempt = now + self.retry_delays[min(len(entry.failures) - 1, len(self.retry_delays) - 1)]
        log.bind(subsystem=entry.progress.name, error_code="subsystem_failure").opt(exception=exception).error(
            "subsystem {} {}: {}", entry.progress.name, entry.progress.state, entry.progress.last_error,
        )

    async def _watch(self) -> None:
        while True:
            for entry in self._components.values():
                if entry.run is None or entry.settling:
                    continue
                task, health = entry.task, entry.progress
                if task is not None and task.done():
                    error = None if task.cancelled() else task.exception()
                    entry.task = None
                    if not entry.cancel_requested and not self._closed:
                        self._failure(entry, f"{type(error).__name__}: {error}" if error else "subsystem exited", error)
                    elif health.state == "degraded":
                        self._failure(entry, "old generation exited after the stop deadline")
                if entry.task is None:
                    if health.state == "restarting" and monotonic() >= entry.next_attempt:
                        self._launch(entry)
                elif not entry.cancel_requested and health._deadline is not None and monotonic() > health._deadline:
                    self._schedule_replacement(entry, automatic=True)
            await asyncio.sleep(self.poll_seconds)

    def restartable(self, name: str) -> bool:
        entry = self._components.get(name)
        return entry is not None and entry.run is not None

    def restart(self, name: str) -> bool:
        if not self.can_restart(name):
            return False
        self._schedule_replacement(self._components[name], automatic=False)
        return True

    def can_restart(self, name: str) -> bool:
        entry = self._components[name]
        return not (self._closed or entry.settling or
                    (entry.cancel_requested and entry.task is not None and not entry.task.done()))

    def _schedule_replacement(self, entry: _Component, *, automatic: bool) -> None:
        entry.settling = True
        entry.progress.state = "restarting"
        operation = asyncio.create_task(self._replace(entry, automatic=automatic))
        self._operations.add(operation)
        operation.add_done_callback(self._operations.discard)

    async def _replace(self, entry: _Component, *, automatic: bool) -> None:
        try:
            if not await self._cancel(entry):
                entry.progress.state = "degraded"
                entry.progress.last_error = "old generation did not exit; replacement refused"
                log.bind(subsystem=entry.progress.name).error(entry.progress.last_error)
            elif automatic:
                self._failure(entry, "progress deadline exceeded")
            elif not self._closed:
                entry.failures.clear()
                entry.progress.last_error = None
                self._launch(entry)
        finally:
            entry.settling = False

    async def _cancel(self, entry: _Component) -> bool:
        task = entry.task
        if task is None:
            return True
        if not task.done():
            if not entry.cancel_requested:
                entry.cancel_requested = True
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=self.stop_timeout)
            if not done:
                return False
        if not task.cancelled():
            task.exception()
        entry.task = None
        return True

    def snapshots(self) -> list[dict]:
        result = []
        for entry in self._components.values():
            progress = entry.progress
            health = progress.snapshot()
            if entry.run is None and progress.state == "healthy" and progress._deadline is not None and monotonic() > progress._deadline:
                health.update(state="degraded", last_error="progress deadline exceeded")
            for key in ("detail", "last_error"):
                if health[key]:
                    health[key] = self.redact.text(health[key])
            result.append(health)
        return result

    async def close(self, *, wait_for_exit: bool = False) -> None:
        self._closed = True
        if self._watchdog is not None:
            self._watchdog.cancel()
            await asyncio.gather(self._watchdog, return_exceptions=True)
        if self._operations:
            await asyncio.gather(*self._operations)
        for entry, stopped in zip(self._components.values(), await asyncio.gather(*(
            self._cancel(entry) for entry in self._components.values()
        ))):
            entry.progress.state = "stopped" if stopped else "degraded"
        if wait_for_exit:
            pending = {entry.task for entry in self._components.values() if entry.task is not None}
            if pending:
                await asyncio.wait(pending)
