from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from .command_base import EmulatorCommandAPI
from .config import Mode, RuntimeSettings, RuntimeWindow
from .events import LaunchDeferred
from .identity import node_key
from .logger import log
from .remote_commands import RemoteCoreError
from .temp_cleanup import UnsafeTempCleanupError
from .utils import CommandExecutionError, get_time_interval


_node_sleep = asyncio.sleep


async def _emulator_is_missing(
    commands: EmulatorCommandAPI, node: EmulatorNode, error: Exception,
    core_available: Callable[[str], bool] | None,
) -> bool:
    if getattr(error, "error_code", None) == "emulator_not_found" or (
        isinstance(error, CommandExecutionError)
        and error.signed_return_code == -1001
        and "player don't exist" in error.stdout.lower()
    ):
        return True
    if (
        isinstance(error, RemoteCoreError) and error.error_code is None and "exit code -1001" in str(error)
        and (core_available is None or core_available(node.core_id))
    ):
        try:
            running = await commands.get_running_list(core_id=node.core_id)
            return isinstance(running, list) and node.index not in {int(index) for index in running}
        except (RemoteCoreError, CommandExecutionError, OSError, ValueError, TypeError) as lookup_error:
            log.warning(f"client {node.label()}: failed to verify missing emulator: {lookup_error}")
    return False


@dataclass
class EmulatorNode:
    core_id: str
    index: int
    status: bool = False
    need_reboot: bool = False
    need_quit: bool = False
    need_quit_detected_at: datetime | None = None
    need_click: list[int] | None = None
    death_time: datetime | None = None
    start_times: float | None = None
    last_screen_time: datetime | None = None
    last_inspection_attempt_at: datetime | None = None
    last_valid_inspection_at: datetime | None = None
    inspection_failures: int = 0
    blind_empty_since: datetime | None = None
    blind_empty_streak: int = 0
    blind_recovery_attempted: bool = False
    screenshot_before: str | None = None
    screenshot_now: str | None = None
    screenshot_warn: int | None = None
    times: int = 0
    last_end_time: datetime = datetime(1970, 1, 1)
    runtime_windows: list[RuntimeWindow] | None = None
    current_reboot_count: int = 0
    last_reboot_time: datetime | None = None
    health_status: str = "idle"
    run_mode_id: str | None = None
    run_plan_id: str | None = None
    run_plan_name: str | None = None
    run_window_key: str | None = None
    run_occurrence_date: str | None = None
    run_cycle: int | None = None
    run_priority: str | None = None
    run_require_success: bool = True
    run_death_minutes: int | None = None
    run_completed: bool = False
    run_source: str | None = None
    run_active_tasks: list[dict[str, Any]] = field(default_factory=list)
    run_action_epoch_started_at: datetime | None = None
    run_active_task_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    core_auto_reboot_count: int = 0
    core_auto_reboot_run_identity: str | None = None
    core_auto_reboot_last_at: datetime | None = None
    core_auto_reboot_fused: bool = False
    core_auto_reboot_fuse_count: int = 0
    core_auto_reboot_backoff_until: datetime | None = None
    relaunch_count: int = 0
    relaunch_backoff_until: datetime | None = None
    initial_death_time: datetime | None = None
    accumulated_run_seconds: float = 0.0
    detection_reboot_trigger: tuple[str, str | None] | None = None

    @property
    def node_id(self) -> int:
        return self.index

    @property
    def key(self) -> str:
        return node_key(self.core_id, self.index)

    def label(self) -> str:
        return f"{self.core_id}:{self.index}"

    def current_run_started_at(self) -> datetime | None:
        if not self.status:
            return None
        started = datetime.fromtimestamp(float(self.start_times)) if self.start_times is not None else None
        return max((value for value in (started, self.last_reboot_time) if value is not None), default=None)

    def inspection_due_at(self, interval: int) -> datetime | None:
        if not self.status or not self.run_require_success or self.need_quit or self.need_reboot:
            return None
        anchor = self.last_inspection_attempt_at or self.last_screen_time or self.current_run_started_at()
        if self.inspection_failures:
            interval = 30 if self.inspection_failures == 1 else min(120, max(60, interval))
        return anchor + timedelta(seconds=interval) if anchor else None

    def inspection_unavailable(self) -> bool:
        return self.status and self.run_require_success and not self.need_quit and self.inspection_failures >= 3

    def reset_core_auto_reboot_backoff(self) -> None:
        self.core_auto_reboot_fuse_count = 0
        self.core_auto_reboot_backoff_until = None

    async def run(
        self,
        commands: EmulatorCommandAPI,
        death_time: datetime,
        mode: Mode = Mode.Run,
        *,
        priority: str = "normal",
        require_success: bool = True,
        cycle: int | None = None,
        mode_id: str | None = None,
        plan_id: str | None = None,
        plan_name: str | None = None,
        window_key: str | None = None,
        occurrence_date: str | None = None,
        death_minutes: int | None = None,
        run_source: str | None = None,
        active_tasks: list[dict[str, Any]] | None = None,
        before_launch: Callable[[], bool] | None = None,
        can_dispatch: Callable[[], bool | LaunchDeferred] | None = None,
        preserve_reboot_count: bool = False,
    ) -> bool | LaunchDeferred:
        if mode == Mode.Run:
            if priority == "quick":
                log.info(f"client {self.label()}: quick launch")
            else:
                log.info(f"client {self.label()}: launch")
        elif mode == Mode.Run_Chicken:
            log.info(f"client {self.label()}: launch chicken task")
        elif mode == Mode.Run_PIG:
            log.info(f"client {self.label()}: launch pig task")
        elif mode == Mode.Run_Patch:
            log.info(f"client {self.label()}: patch launch")

        allowed = can_dispatch() if can_dispatch is not None else True
        if allowed is not True:
            return allowed
        previous_death_time = self.death_time or death_time
        previous_run_seconds = (
            max(0.0, min(datetime.now(), previous_death_time).timestamp() - self.start_times)
            if preserve_reboot_count and self.start_times is not None else 0.0
        )
        if mode != Mode.Run or priority == "quick":
            await commands.quit(self.index, core_id=self.core_id)
            await _node_sleep(2)
        if before_launch is not None and not before_launch():
            return False
        try:
            result = await commands.launch(self.index, core_id=self.core_id)
        except RemoteCoreError as error:
            if error.error_code == "launch_gate_busy":
                return LaunchDeferred()
            raise
        if isinstance(result, LaunchDeferred):
            return result
        self.status = True
        self.need_quit = False
        self.need_quit_detected_at = None
        self.death_time = death_time
        self.init_screen()
        now = datetime.now()
        self.last_screen_time = now
        self.start_times = now.timestamp()
        if not preserve_reboot_count:
            self.blind_recovery_attempted = False
            self.current_reboot_count = 0
            self.core_auto_reboot_count = 0
            self.core_auto_reboot_run_identity = None
            self.core_auto_reboot_last_at = None
            self.core_auto_reboot_fused = False
            self.core_auto_reboot_backoff_until = None
            if run_source == "manual":
                self.reset_core_auto_reboot_backoff()
            self.relaunch_count = 0
            self.relaunch_backoff_until = None
            self.initial_death_time = death_time
            self.accumulated_run_seconds = 0.0
        else:
            self.initial_death_time = self.initial_death_time or previous_death_time
            self.accumulated_run_seconds += previous_run_seconds
        self.health_status = "healthy"
        self.run_mode_id = mode_id
        self.run_plan_id = plan_id
        self.run_plan_name = plan_name
        self.run_window_key = window_key
        self.run_occurrence_date = occurrence_date
        self.run_cycle = cycle
        self.run_priority = priority
        self.run_require_success = require_success
        self.run_death_minutes = death_minutes
        self.run_completed = False
        self.run_source = run_source
        self.run_active_tasks = list(active_tasks or [])
        self.run_action_epoch_started_at = now
        self.run_active_task_results = {}
        return True

    async def quit(
        self, commands: EmulatorCommandAPI, mode: Mode = Mode.Quit_Good, reason: str | None = None,
        *, on_confirmed: Callable[[], None] | None = None, core_available: Callable[[str], bool] | None = None,
    ) -> None:
        if mode == Mode.Quit_Good:
            log.success(f"client {self.label()}[{get_time_interval(self.start_times)}]: done, quit")
        elif mode == Mode.Quit:
            label = {
                "policy_stop": "policy stop",
                "timeout": "timeout",
                "auto_reboot_fused": "auto-reboot fused stop",
                "maintenance_yield": "maintenance yield stop",
                "boot_relogin_abort": "boot relogin abort stop",
            }.get(reason, "manual stop")
            log.info(f"client {self.label()}[{get_time_interval(self.start_times)}]: {label}, quit")
        elif mode == Mode.Quit_Patch:
            log.warning(f"client {self.label()}[{get_time_interval(self.start_times)}]: unexpected running, quit")

        try:
            await commands.quit(self.index, core_id=self.core_id)
        except Exception as error:
            if not await _emulator_is_missing(commands, self, error, core_available):
                raise
            log.info(f"client {self.label()}: emulator no longer exists")
        self.init_screen()
        self.start_times = None
        self.death_time = None
        self.status = False
        self.need_reboot = False
        self.need_quit = False
        self.need_quit_detected_at = None
        self.health_status = "idle"
        self._clear_run_context()
        if mode == Mode.Quit_Good:
            self.last_end_time = datetime.now()
            self.times += 1
            self.run_completed = True
        if on_confirmed is not None:
            on_confirmed()
        try:
            await commands.delete_number_temp_files(f"{self.index}", core_id=self.core_id)
        except Exception as error:
            log.warning(f"client {self.label()}: temp cleanup after quit failed: {error}")
        await _node_sleep(2)

    async def reboot(
        self,
        commands: EmulatorCommandAPI,
        mode: Mode = Mode.ReBoot,
        runtime: RuntimeSettings | None = None,
        on_confirmed: Callable[[], None] | None = None,
        *,
        extend_deadline: bool = True,
        count_as_abnormal: bool = True,
    ) -> LaunchDeferred | None:
        try:
            result = await commands.reboot(self.index, core_id=self.core_id)
        except RemoteCoreError as error:
            if error.error_code == "launch_gate_busy":
                return LaunchDeferred()
            raise
        if isinstance(result, LaunchDeferred):
            return result
        if mode == Mode.ReBoot:
            if count_as_abnormal:
                log.warning(f"client {self.label()}[{get_time_interval(self.start_times)}]: suspected stuck, reboot")
            else:
                log.info(f"client {self.label()}[{get_time_interval(self.start_times)}]: manual reboot")
        now = datetime.now()
        if count_as_abnormal:
            self.current_reboot_count += 1
            self.health_status = "warning"
        else:
            self.health_status = "healthy" if self.status else "idle"
        self.last_reboot_time = now
        self.init_screen()
        self.last_screen_time = now
        self.run_action_epoch_started_at = now
        self.run_active_task_results = {}
        minutes = runtime.patch_death_extra_minutes if runtime else 10
        if extend_deadline and minutes > 0 and self.death_time is not None:
            self.initial_death_time = self.initial_death_time or self.death_time
            deadline_cap = self.initial_death_time + timedelta(minutes=minutes)
            if self.death_time < deadline_cap:
                self.death_time = min(self.death_time + timedelta(minutes=minutes), deadline_cap)
        self.need_reboot = False
        self.need_quit = False
        self.need_quit_detected_at = None
        if on_confirmed is not None:
            on_confirmed()
        try:
            await commands.delete_number_temp_files(f"{self.index}", core_id=self.core_id)
        except (OSError, UnsafeTempCleanupError, RemoteCoreError) as error:
            log.warning(f"client {self.label()}: temp cleanup after reboot failed: {error}")
        return None

    async def click(self, commands: EmulatorCommandAPI, mode: Mode = Mode.Click) -> None:
        if self.need_click is not None:
            log.info(
                f"client {self.label()}[{get_time_interval(self.start_times)}]: "
                f"tap: {self.need_click[0]}, {self.need_click[1]}"
            )
            await commands.tap(self.index, self.need_click[0], self.need_click[1], core_id=self.core_id)
            self.need_click = None

    def quitall(self) -> None:
        self.init_screen()
        self.status = False
        self.need_reboot = False
        self.need_quit = False
        self.need_quit_detected_at = None
        self.start_times = None
        self.death_time = None
        self.current_reboot_count = 0
        self.health_status = "idle"
        self._clear_run_context()

    def _clear_run_context(self) -> None:
        self.blind_recovery_attempted = False
        self.relaunch_count = 0
        self.relaunch_backoff_until = None
        self.initial_death_time = None
        self.accumulated_run_seconds = 0.0
        self.run_mode_id = None
        self.run_plan_id = None
        self.run_plan_name = None
        self.run_window_key = None
        self.run_occurrence_date = None
        self.run_cycle = None
        self.run_priority = None
        self.run_require_success = True
        self.run_death_minutes = None
        self.run_completed = False
        self.run_source = None
        self.run_active_tasks = []
        self.run_action_epoch_started_at = None
        self.run_active_task_results = {}
        self.core_auto_reboot_count = 0
        self.core_auto_reboot_run_identity = None
        self.core_auto_reboot_last_at = None
        self.core_auto_reboot_fused = False

    def init_screen(self) -> None:
        self.last_inspection_attempt_at = None
        self.last_valid_inspection_at = None
        self.inspection_failures = 0
        self.blind_empty_since = None
        self.blind_empty_streak = 0
        self.last_screen_time = None
        self.screenshot_before = None
        self.screenshot_now = None
        self.screenshot_warn = None
        self.detection_reboot_trigger = None
        self.need_click = None

    def init_all(self) -> None:
        self.quitall()
        self.reset_core_auto_reboot_backoff()
        self.times = 0
        self.last_end_time = datetime(1970, 1, 1)
        self.last_reboot_time = None

    def update_state(self, **state: Any) -> None:
        editable = {
            "status",
            "need_reboot",
            "need_quit",
            "need_quit_detected_at",
            "need_click",
            "death_time",
            "start_times",
            "last_screen_time",
            "last_inspection_attempt_at", "last_valid_inspection_at", "inspection_failures",
            "blind_empty_since", "blind_empty_streak", "blind_recovery_attempted",
            "screenshot_before",
            "screenshot_now",
            "screenshot_warn",
            "times",
            "last_end_time",
            "runtime_windows",
            "current_reboot_count",
            "last_reboot_time",
            "health_status",
            "run_mode_id",
            "run_plan_id",
            "run_plan_name",
            "run_window_key",
            "run_occurrence_date",
            "run_cycle",
            "run_priority",
            "run_require_success",
            "run_death_minutes",
            "run_completed",
            "run_source",
            "run_active_tasks",
            "run_action_epoch_started_at",
            "run_active_task_results",
            "core_auto_reboot_count",
            "core_auto_reboot_run_identity",
            "core_auto_reboot_last_at",
            "core_auto_reboot_fused",
            "core_auto_reboot_fuse_count",
            "core_auto_reboot_backoff_until",
            "relaunch_count",
            "relaunch_backoff_until",
            "initial_death_time",
            "accumulated_run_seconds",
        }
        for key, value in state.items():
            if key in editable:
                setattr(self, key, value)

    def runtime_metric_context(self) -> dict[str, Any] | None:
        if not self.run_plan_id or not self.run_mode_id or self.run_cycle is None:
            return None
        return {
            "node_key": self.key,
            "plan_id": self.run_plan_id,
            "plan_name": self.run_plan_name or self.run_plan_id,
            "mode_id": self.run_mode_id,
            "cycle": self.run_cycle,
            "priority": self.run_priority,
            "require_success": self.run_require_success,
            "death_minutes": self.run_death_minutes,
        }

    def can_run_now(self, now: datetime | None = None) -> bool:
        if not self.runtime_windows:
            return True
        return any(window.contains(now) for window in self.runtime_windows)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("detection_reboot_trigger")
        data["node_id"] = self.index
        data["node_key"] = self.key
        for key in (
            "death_time", "last_screen_time", "last_end_time", "last_reboot_time",
            "last_inspection_attempt_at", "last_valid_inspection_at", "blind_empty_since",
            "run_action_epoch_started_at", "need_quit_detected_at",
            "relaunch_backoff_until", "initial_death_time", "core_auto_reboot_last_at",
            "core_auto_reboot_backoff_until",
        ):
            value = data[key]
            if value is not None:
                data[key] = value.isoformat()
        return data
