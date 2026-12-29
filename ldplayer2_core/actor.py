from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from .admission import UnifiedAdmission
from .command_base import EmulatorCommandAPI
from .config import Mode, RuntimeSettings
from .events import LaunchDeferred, NodeActionResult, NodeEvent, NodeEventType, NodeHealth, NodeState
from .logger import log
from .metrics import DailyMetricsStore, ProxyRouteSnapshot
from .node import EmulatorNode
from .remote_commands import RemoteCoreError
from .vm_config_guard import CONFIG_GUARD_PRELAUNCH_ERROR_CODES


ScreenshotHandler = Callable[[EmulatorNode, dict[str, Any]], Awaitable[dict[str, Any]]]
_STALE_EVENT_RESULT = object()
_TRANSITION_STATES = {NodeState.STARTING, NodeState.STOPPING, NodeState.REBOOTING, NodeState.SCREENSHOTTING}
_LAUNCH_EVENTS = {NodeEventType.LAUNCH_REQUESTED, NodeEventType.UNEXPECTED_STOPPED, NodeEventType.REBOOT_REQUESTED}


class NodeActor:
    """Serializes all command-side actions for one emulator node."""

    def __init__(
        self,
        node: EmulatorNode,
        commands: EmulatorCommandAPI,
        metrics: DailyMetricsStore,
        runtime: RuntimeSettings,
        screenshot_handler: ScreenshotHandler | None = None,
        *,
        hard_stop_in_progress: Callable[[], bool] | None = None,
        config_generation: Callable[[], int] | None = None,
        stability_event_recorder: Callable[[str, str, int, datetime], None] | None = None,
        core_available: Callable[[str], bool] | None = None,
        admission: UnifiedAdmission | None = None,
        memory_run_context_recorder: Callable[[EmulatorNode, str, str | None], None] | None = None,
    ) -> None:
        self.node = node
        self.commands = commands
        self.metrics = metrics
        self.runtime = runtime
        self.screenshot_handler = screenshot_handler
        self._hard_stop_in_progress = hard_stop_in_progress
        self._config_generation = config_generation
        self._stability_event_recorder = stability_event_recorder
        self._core_available = core_available
        self.admission = admission
        self._memory_run_context_recorder = memory_run_context_recorder
        self.queue: asyncio.Queue[NodeEvent] = asyncio.Queue()
        self.worker_task: asyncio.Task | None = None
        self.state = NodeState.RUNNING if node.status else NodeState.IDLE
        self.current_action: str | None = None
        self.launch_in_flight = False
        self.last_error: str | None = None
        self.last_error_time: datetime | None = None
        self.connection_error_day: str | None = None
        self.connection_error_count: int = 0
        self.last_event: NodeEventType | None = None
        self.last_event_time: datetime | None = None
        self.cooldown_until: datetime | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._current_event: NodeEvent | None = None
        self._generation = 0
        self._state_version = 0
        self._pending_launches = 0

    @property
    def state_version(self) -> int:
        return self._state_version

    @property
    def has_pending_launch(self) -> bool:
        return self._pending_launches > 0

    async def start(self) -> int | None:
        if self._hard_stop_in_progress and self._hard_stop_in_progress():
            return None
        generation = self._generation
        async with self._lifecycle_lock:
            if generation != self._generation or (self._hard_stop_in_progress and self._hard_stop_in_progress()):
                return None
            if self.worker_task and not self.worker_task.done():
                return self._generation
            self.worker_task = asyncio.create_task(self._run())
            return self._generation

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._generation += 1
            if not self.worker_task:
                self._cancel_pending_events()
                return
            self.worker_task.cancel()
            try:
                await self.worker_task
            except asyncio.CancelledError:
                pass
            self.worker_task = None
            self._cancel_pending_events()

    async def ask(self, event_type: NodeEventType, wait: bool = True, **payload: Any) -> NodeActionResult:
        generation = await self.start()
        if generation is None:
            return NodeActionResult(False, event_type, self.node.index, self.state, self.snapshot())
        future = asyncio.get_running_loop().create_future() if wait else None
        event = NodeEvent(event_type, payload, result_future=future)
        async with self._lifecycle_lock:
            if self._hard_stop_in_progress and self._hard_stop_in_progress():
                return NodeActionResult(False, event_type, self.node.index, self.state, self.snapshot())
            if generation != self._generation:
                if future and not future.done():
                    future.cancel()
            else:
                if event_type in _LAUNCH_EVENTS:
                    self._pending_launches += 1
                await self.queue.put(event)
        accepted = True
        result_payload: dict[str, Any] | None = None
        deferred = None
        if future:
            result = await future
            if result is _STALE_EVENT_RESULT:
                accepted = False
            elif isinstance(result, LaunchDeferred):
                accepted = False
                deferred = result
            elif isinstance(result, dict):
                result_payload = result
        return NodeActionResult(
            accepted=accepted,
            event=event_type,
            index=self.node.index,
            state=self.state,
            payload=result_payload if result_payload else ({} if deferred else self.snapshot()),
            deferred=deferred,
        )

    def mark_config_changed(self) -> None:
        self.last_event = NodeEventType.CONFIG_CHANGED
        self.last_event_time = datetime.now()
        self._sync_passive_state()

    def reset_after_quitall(self) -> None:
        self.node.quitall()
        self._state_version += 1
        self.state = NodeState.IDLE
        self.current_action = None
        self.last_error = None
        self.last_error_time = None
        self.connection_error_day = None
        self.connection_error_count = 0
        self.cooldown_until = None

    def reset_all(self) -> None:
        self.node.init_all()
        self._state_version += 1
        self.state = NodeState.IDLE
        self.current_action = None
        self.last_error = None
        self.last_error_time = None
        self.connection_error_day = None
        self.connection_error_count = 0
        self.cooldown_until = None

    def snapshot(self) -> dict[str, Any]:
        self._sync_passive_state()
        next_screenshot_at = None
        screenshot_detection_paused_reason = None
        if self.node.status and self.node.run_require_success is False:
            screenshot_detection_paused_reason = "当前轮次不要求成功"
        else:
            next_screenshot_at = self.node.inspection_due_at(self.runtime.screenshot_interval_seconds)
        return {
            "state": self.state.value,
            "health": self._resolve_health().value,
            "current_action": self.current_action,
            "last_error": self.last_error,
            "last_error_time": self.last_error_time.isoformat() if self.last_error_time else None,
            "connection_error_day": self.connection_error_day,
            "connection_error_count": self.connection_error_count,
            "next_screenshot_at": next_screenshot_at.isoformat() if next_screenshot_at else None,
            "screenshot_detection_paused_reason": screenshot_detection_paused_reason,
            "death_time": self.node.death_time.isoformat() if self.node.death_time else None,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "pending_events": self.queue.qsize(),
            "last_actor_event": self.last_event.value if self.last_event else None,
            "last_actor_event_time": self.last_event_time.isoformat() if self.last_event_time else None,
        }

    async def _run(self) -> None:
        while True:
            event = await self.queue.get()
            result: Any = None
            completed = False
            attempted = False
            reserved = False
            uncertain = False
            self._current_event = event
            try:
                expected_state_version = event.payload.get("expected_state_version")
                config_generation = event.payload.get("config_generation")
                can_dispatch = event.payload.get("can_dispatch")
                if (
                    (self._hard_stop_in_progress and self._hard_stop_in_progress())
                    or (expected_state_version is not None and expected_state_version != self._state_version)
                    or (
                        self._config_generation is not None
                        and config_generation is not None
                        and config_generation != self._config_generation()
                    )
                    or (can_dispatch is not None and not can_dispatch())
                ):
                    result = _STALE_EVENT_RESULT
                elif event.type != NodeEventType.CONFIG_CHANGED and self.admission and self.admission.is_node_owned(self.node.key):
                    result = _STALE_EVENT_RESULT
                elif event.type == NodeEventType.UNEXPECTED_RUNNING and self.admission and self.admission.is_intercepted(self.node.key):
                    result = _STALE_EVENT_RESULT
                else:
                    if event.type in _LAUNCH_EVENTS and self.admission:
                        manual_launch = (
                            (event.type == NodeEventType.LAUNCH_REQUESTED and event.payload.get("run_source") == "manual")
                            or (event.type == NodeEventType.REBOOT_REQUESTED and event.payload.get("event_source") == "manual")
                        )
                        result = self.admission.reserve_regular(
                            self.node.key, continuing=self.node.status,
                            relaunch=event.type == NodeEventType.UNEXPECTED_STOPPED,
                            reboot=event.type == NodeEventType.REBOOT_REQUESTED,
                            allow_over_capacity=manual_launch,
                        )
                        reserved = result is None
                    if result is None:
                        attempted = True
                        result = await self._handle(event)
                        if isinstance(result, LaunchDeferred):
                            attempted = False
                        elif reserved and event.type == NodeEventType.REBOOT_REQUESTED and not self.node.status:
                            uncertain = True
                completed = True
            except asyncio.CancelledError:
                uncertain = reserved and attempted
                if self.state in _TRANSITION_STATES:
                    self.state = NodeState.IDLE
                    self._sync_passive_state()
                if event.result_future and not event.result_future.done():
                    event.result_future.cancel()
                raise
            except Exception as error:  # pragma: no cover - actor runtime guard
                guard_block = (isinstance(error, RemoteCoreError)
                               and error.error_code in CONFIG_GUARD_PRELAUNCH_ERROR_CODES and not error.vm_touched)
                uncertain = reserved and isinstance(error, RemoteCoreError) and not guard_block
                try:
                    self._record_runtime_outcome(event, "error")
                except Exception:
                    pass
                transient_connection_error = self._is_transient_connection_error(error)
                self.last_error = str(error)
                self.last_error_time = datetime.now()
                if guard_block:
                    self.state = NodeState.RUNNING if self.node.status else NodeState.IDLE
                    self._sync_passive_state()
                elif transient_connection_error:
                    # Connection jitter is recoverable; keep the passive state and only buffer it.
                    self._record_connection_error(self.last_error_time)
                    self.state = NodeState.RUNNING if self.node.status else NodeState.IDLE
                    self._sync_passive_state()
                else:
                    self.state = NodeState.ERROR
                    self.node.health_status = NodeHealth.CRITICAL.value
                    if attempted and event.type != NodeEventType.SCREENSHOT_REQUESTED:
                        self._emit_stability_event("error", self.node.current_reboot_count, self.last_error_time)
                if event.result_future and not event.result_future.done():
                    event.result_future.set_exception(error)
            finally:
                if reserved:
                    self.admission.release_regular(
                        self.node.key, uncertain=uncertain,
                        keep_memory_reserve=completed and attempted and result is not _STALE_EVENT_RESULT,
                    )
                if attempted:
                    self._state_version += 1
                    self.last_event = event.type
                    self.last_event_time = datetime.now()
                self.current_action = None
                if completed and event.result_future and not event.result_future.done():
                    event.result_future.set_result(result)
                self._current_event = None
                if event.type in _LAUNCH_EVENTS:
                    self._pending_launches -= 1
                self.queue.task_done()

    def _cancel_pending_events(self) -> None:
        current = self._current_event
        if current and current.result_future and not current.result_future.done():
            current.result_future.cancel()
        while True:
            try:
                event = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if event.result_future and not event.result_future.done():
                event.result_future.cancel()
            if event.type in _LAUNCH_EVENTS:
                self._pending_launches -= 1
            self.queue.task_done()

    async def _handle(self, event: NodeEvent) -> Any:
        if event.type == NodeEventType.LAUNCH_REQUESTED:
            return await self._launch(event)
        if event.type in {NodeEventType.QUIT_REQUESTED, NodeEventType.TIMEOUT_REACHED, NodeEventType.UNEXPECTED_RUNNING}:
            return await self._quit(event)
        if event.type == NodeEventType.REBOOT_REQUESTED:
            return await self._reboot(event)
        if event.type == NodeEventType.UNEXPECTED_STOPPED:
            return await self._launch(event)
        if event.type == NodeEventType.SCREENSHOT_REQUESTED:
            return await self._screenshot(event)
        if event.type == NodeEventType.TAP_REQUESTED:
            return await self._tap(event)
        if event.type == NodeEventType.ACTIVE_TASK_ACTION_REQUESTED:
            return await self._active_task_action(event)
        if event.type == NodeEventType.CONFIG_CHANGED:
            self.mark_config_changed()
        return None

    async def _launch(self, event: NodeEvent) -> Any:
        mode = event.payload.get("mode", Mode.Run)
        is_relaunch = event.type == NodeEventType.UNEXPECTED_STOPPED
        previous_state = self.state
        self.state = NodeState.STARTING
        priority = str(event.payload.get("priority", "normal"))
        cycle = event.payload.get("cycle")
        self.current_action = f"{priority}:cycle{cycle}" if cycle is not None else (
            mode.value if isinstance(mode, Mode) else str(mode)
        )
        before_launch = event.payload.get("before_launch")
        can_dispatch = event.payload.get("can_dispatch")

        def can_start() -> bool | LaunchDeferred:
            blocked = self.admission.launch_block(self.node.key) if self.admission else None
            return blocked or (can_dispatch is None or can_dispatch())

        gate_deferral = None

        def ready_to_launch() -> bool:
            nonlocal gate_deferral
            allowed = can_start()
            if isinstance(allowed, LaunchDeferred):
                gate_deferral = allowed
            if allowed is not True:
                return False
            if before_launch is not None:
                before_launch()
            self.launch_in_flight = True
            return True

        try:
            launched = await self.node.run(
                self.commands,
                event.payload["death_time"],
                mode=mode,
                priority=priority,
                require_success=bool(event.payload.get("require_success", True)),
                cycle=cycle,
                mode_id=event.payload.get("mode_id"),
                plan_id=event.payload.get("plan_id"),
                plan_name=event.payload.get("plan_name"),
                window_key=event.payload.get("window_key") if event.payload.get("keep_window_context", True) else None,
                occurrence_date=event.payload.get("occurrence_date") if event.payload.get("keep_window_context", True) else None,
                death_minutes=event.payload.get("death_minutes"),
                run_source=event.payload.get("run_source"),
                active_tasks=event.payload.get("active_tasks") if isinstance(event.payload.get("active_tasks"), list) else None,
                before_launch=ready_to_launch,
                can_dispatch=can_start,
                preserve_reboot_count=is_relaunch,
            )
        finally:
            self.launch_in_flight = False
        if isinstance(launched, LaunchDeferred) or gate_deferral:
            self.state = previous_state
            return gate_deferral or launched
        if not launched:
            self.state = NodeState.IDLE
            self._sync_passive_state()
            return _STALE_EVENT_RESULT
        if is_relaunch:
            self.node.current_reboot_count += 1
        if on_confirmed := event.payload.get("on_confirmed"):
            on_confirmed()
        if is_relaunch:
            self._emit_stability_event("relaunch", self.node.current_reboot_count, datetime.now())
        self._record_metrics("launch", self.metrics.record_launch, self.node.key)
        self.last_error = None
        self.state = NodeState.RUNNING
        self.cooldown_until = None

    async def _quit(self, event: NodeEvent) -> None:
        mode = event.payload.get("mode", Mode.Quit_Good)
        self.state = NodeState.STOPPING
        self.current_action = mode.value if isinstance(mode, Mode) else str(mode)
        started_at = self.node.start_times
        prior_run_seconds = self.node.accumulated_run_seconds
        was_running = self.node.status
        pre_quit_reboot_count = self.node.current_reboot_count
        pre_quit_require_success = self.node.run_require_success
        pre_quit_run_source = self.node.run_source
        runtime_context = self.node.runtime_metric_context()
        reason = event.payload.get("reason")
        if self._memory_run_context_recorder is not None:
            outcome = ("timeout" if reason == "timeout" else "manual" if event.payload.get("event_source") == "manual"
                       else "clean_success" if mode == Mode.Quit_Good else "unknown")
            context = runtime_context or self._runtime_context_from_event(event) or {}
            self._memory_run_context_recorder(self.node, outcome, context.get("plan_id"))
        def confirmed() -> None:
            if on_confirmed := event.payload.get("on_confirmed"):
                on_confirmed()
            now = datetime.now()
            run_seconds = int(prior_run_seconds + (
                max(0.0, now.timestamp() - started_at) if started_at is not None else 0.0
            ))
            outcome = None
            if mode == Mode.Quit_Good:
                outcome = "success"
            elif mode == Mode.Quit and reason == "timeout":
                outcome = "timeout"
            require_success = runtime_context.get("require_success") if runtime_context is not None else pre_quit_require_success
            expected_timeout = outcome == "timeout" and require_success is False
            daily_outcome = None if expected_timeout else outcome
            proxy = {}
            if outcome == "timeout" and not expected_timeout:
                self._emit_stability_event("timeout", pre_quit_reboot_count, now)
                proxy["proxy_route"] = event.payload.get("proxy_route_snapshot") or ProxyRouteSnapshot()
            elif (
                mode == Mode.Quit_Good
                and was_running
                and pre_quit_run_source in {"scheduler", "config_reset"}
                and event.payload.get("event_source") != "manual"
                and pre_quit_require_success is not False
                and pre_quit_reboot_count == 0
            ):
                self._emit_stability_event("clean_success", 0, now)
            if outcome and runtime_context:
                self._record_metrics(
                    "quit",
                    self.metrics.record_quit_with_runtime_outcome,
                    index=self.node.key,
                    run_seconds=run_seconds,
                    daily_outcome=daily_outcome,
                    runtime_context=runtime_context,
                    runtime_outcome=outcome,
                    when=now,
                    **proxy,
                )
            else:
                self._record_metrics(
                    "quit",
                    self.metrics.record_quit,
                    self.node.key,
                    run_seconds=run_seconds,
                    outcome=daily_outcome,
                    when=now,
                    **proxy,
                )
            if mode == Mode.Quit_Good:
                self.cooldown_until = self.node.last_end_time + timedelta(minutes=self.runtime.cooldown_minutes)
                self.state = NodeState.COOLDOWN
            else:
                self.cooldown_until = None
                self.state = NodeState.IDLE

        await self.node.quit(
            self.commands, mode=mode, reason=reason, on_confirmed=confirmed, core_available=self._core_available,
        )

    async def _reboot(self, event: NodeEvent) -> LaunchDeferred | None:
        mode = event.payload.get("mode", Mode.ReBoot)
        is_manual = event.payload.get("event_source") == "manual"
        previous_state = self.state
        self.state = NodeState.REBOOTING
        self.current_action = mode.value if isinstance(mode, Mode) else str(mode)
        if self._memory_run_context_recorder is not None:
            context = self.node.runtime_metric_context() or self._runtime_context_from_event(event) or {}
            self._memory_run_context_recorder(self.node, "reboot", context.get("plan_id"))
        def confirmed() -> None:
            if callback := event.payload.get("on_confirmed"):
                callback()
            if is_manual:
                self.node.reset_core_auto_reboot_backoff()
                self.node.core_auto_reboot_count = 0
                self.node.core_auto_reboot_run_identity = None
                self.node.core_auto_reboot_last_at = None
                self.node.core_auto_reboot_fused = False
                return
            now = datetime.now()
            self._emit_stability_event("reboot", self.node.current_reboot_count, now)
            proxy = {}
            if event.payload.get("event_source") == "scheduler" and event.payload.get("reason") in {
                "detection_reboot",
                "threshold_reboot",
                "script_login_network_error",
            }:
                proxy["proxy_route"] = event.payload.get("proxy_route_snapshot") or ProxyRouteSnapshot()
            self._record_metrics("reboot", self.metrics.record_reboot, self.node.key, when=now, **proxy)

        deferred = await self.node.reboot(
            self.commands, mode=mode, runtime=self.runtime, on_confirmed=confirmed,
            extend_deadline=event.payload.get("reason") not in {
                "boot_flow_failed", "script_login_network_error", "inspection_blind_recovery",
            } and not str(event.payload.get("reason") or "").startswith("script_stuck_"),
            count_as_abnormal=not is_manual,
        )
        if deferred:
            self.state = previous_state
            return deferred
        self.state = NodeState.RUNNING if self.node.status else NodeState.IDLE
        return None

    async def _screenshot(self, event: NodeEvent) -> dict[str, Any] | None:
        self.state = NodeState.SCREENSHOTTING
        self.current_action = NodeEventType.SCREENSHOT_REQUESTED.value
        result = await self.screenshot_handler(self.node, event.payload) if self.screenshot_handler else None
        self.state = NodeState.RUNNING if self.node.status else NodeState.IDLE
        return result

    async def _tap(self, event: NodeEvent) -> None:
        point = event.payload.get("point")
        if point is not None:
            self.node.need_click = list(point)
        self.current_action = NodeEventType.TAP_REQUESTED.value
        await self.node.click(self.commands)
        self._sync_passive_state()

    async def _active_task_action(self, event: NodeEvent) -> Any:
        action = event.payload.get("action") if isinstance(event.payload.get("action"), dict) else {}
        action_type = str(action.get("type") or "")
        self.current_action = f"主动任务:{action_type}"
        if action_type == "launch_app":
            return await self.commands.start_app(
                self.node.index,
                str(action["package_name"]),
                activity=str(action["activity"]) if action.get("activity") else None,
                core_id=self.node.core_id,
            )
        if action_type == "tap":
            point = action.get("point")
            if isinstance(point, list) and len(point) == 2:
                x, y = int(point[0]), int(point[1])
            else:
                x, y = int(action["x"]), int(action["y"])
            return await self.commands.tap(self.node.index, x, y, core_id=self.node.core_id)
        raise ValueError(f"unsupported active task action: {action_type}")

    def _record_runtime_outcome(self, event: NodeEvent, outcome: str, run_seconds: int = 0) -> None:
        context = self.node.runtime_metric_context() or self._runtime_context_from_event(event)
        if not context:
            return
        self._record_metrics(
            "runtime_outcome",
            self.metrics.record_runtime_outcome,
            **context,
            outcome=outcome,
            run_seconds=run_seconds,
        )

    def _record_metrics(self, action: str, operation: Callable[..., None], *args: Any, **kwargs: Any) -> None:
        try:
            operation(*args, **kwargs)
        except Exception as error:
            log.warning(f"client {self.node.label()}: metrics recording failed action={action} error={error}")

    def _emit_stability_event(self, event_type: str, current_reboot_count: int, when: datetime) -> None:
        if self._stability_event_recorder is not None:
            try:
                self._stability_event_recorder(self.node.key, event_type, current_reboot_count, when)
            except Exception as error:
                log.warning(f"client {self.node.label()}: stability event recording failed type={event_type} error={error}")

    def _record_connection_error(self, when: datetime) -> None:
        day = when.date().isoformat()
        if self.connection_error_day == day:
            self.connection_error_count += 1
            return
        self.connection_error_day = day
        self.connection_error_count = 1

    def _runtime_context_from_event(self, event: NodeEvent) -> dict[str, Any] | None:
        if not event.payload.get("plan_id") or not event.payload.get("mode_id") or event.payload.get("cycle") is None:
            return None
        return {
            "node_key": self.node.key,
            "plan_id": event.payload.get("plan_id"),
            "plan_name": event.payload.get("plan_name") or event.payload.get("plan_id"),
            "mode_id": event.payload.get("mode_id"),
            "cycle": event.payload.get("cycle"),
            "priority": event.payload.get("priority"),
            "require_success": event.payload.get("require_success"),
            "death_minutes": event.payload.get("death_minutes"),
        }

    @staticmethod
    def _is_transient_connection_error(error: Exception) -> bool:
        message = str(error).lower()
        return (
            "core is not connected" in message
            or "core disconnected" in message
            or "core reconnected" in message
        )

    def _sync_passive_state(self) -> None:
        if self.state in _TRANSITION_STATES or self.state in {NodeState.ERROR, NodeState.DISABLED}:
            return
        if self.node.status:
            self.state = NodeState.RUNNING
            self.cooldown_until = None
        elif self.cooldown_until and datetime.now() < self.cooldown_until:
            self.state = NodeState.COOLDOWN
        else:
            self.state = NodeState.IDLE
            self.cooldown_until = None

    def _resolve_health(self) -> NodeHealth:
        if self.state == NodeState.ERROR:
            return NodeHealth.CRITICAL
        if self.node.need_reboot or (self.node.screenshot_warn or 0) >= 2:
            return NodeHealth.CRITICAL
        if not self.node.status:
            return NodeHealth.IDLE
        if self.node.inspection_unavailable() or self.node.current_reboot_count >= 2 or (self.node.screenshot_warn or 0) > 0:
            return NodeHealth.WARNING
        return NodeHealth.HEALTHY
