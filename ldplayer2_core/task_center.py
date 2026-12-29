from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as wall_time, timedelta, timezone
import hashlib
import json
import math
import time
from typing import Any, Callable, ContextManager, Iterable, Mapping

from .actor import NodeActor
from .admission import UnifiedAdmission
from .command_base import EmulatorCommandAPI
from .config import (
    ActiveTask,
    AppConfig,
    Mode,
    ModeSequenceStep,
    NodeConfig,
    RuntimeWindow,
    ScheduleWindow,
    SchedulePlan,
    SchedulerConfig,
    SchedulerMode,
    load_config,
    parse_hhmm,
    screenshot_detection_to_raw,
)
from .events import LaunchDeferred, NodeActionResult, NodeEventType, NodeState
from .identity import NodeKey, node_key
from .logger import log
from .metrics import DailyMetricsStore, NodeDailyMetrics, ProxyRouteSnapshot
from .node import EmulatorNode
from .node_stability import HYDRATION_WINDOW, NodeStabilityTracker
from .remote_commands import RemoteCoreError
from .runtime_state import RuntimeWindowOccurrence, TaskCenterRuntimeSnapshot, TaskCenterRuntimeStore
from .safe_command_api import LDPlayerCommandAPI
from .script_traces import ScriptTraceStore
from .supervision import Progress
from .utils import random_time
from .vm_config_guard import CONFIG_GUARD_PRELAUNCH_ERROR_CODES


@dataclass(frozen=True)
class ActiveWindow:
    plan_config: SchedulePlan
    window: ScheduleWindow
    mode: SchedulerMode
    occurrence_date: date

    @property
    def key(self) -> str:
        return self.window.key(self.plan_config.id)

    @property
    def identity(self) -> tuple[str, date]:
        return self.key, self.occurrence_date


@dataclass(frozen=True)
class RunPlan:
    plan_id: str
    plan_name: str
    mode_id: str
    cycle: int
    priority: str
    require_success: bool
    death_minutes: int
    attempt_cycle: int | None = None
    active_tasks: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class LaunchCandidate:
    node: EmulatorNode
    active_window: ActiveWindow
    plan: RunPlan


@dataclass
class CoreMassDropRecovery:
    quiet_until: datetime
    ramp_until: datetime
    last_launch_at: datetime | None = None
    min_interval_seconds: int = 10

    @property
    def next_launch_at(self) -> datetime:
        if self.last_launch_at is None:
            return self.quiet_until
        return min(self.ramp_until, self.last_launch_at + timedelta(seconds=self.min_interval_seconds))

    def preview(self, now: datetime) -> dict[str, str]:
        return {"stage": "quiet" if now < self.quiet_until else "ramp",
                "quiet_until": self.quiet_until.isoformat(), "ramp_until": self.ramp_until.isoformat(),
                "next_launch_at": self.next_launch_at.isoformat()}


@dataclass
class _ScriptPriorityInspectWindow:
    expires_at: datetime
    interval_seconds: float
    run_epoch: str
    reason: str
    task: str
    run_id: str
    armed_at: datetime
    attempts: int
    next_due_at: datetime


@dataclass
class NodeTombstone:
    key: str
    requires_quit: bool
    removed_at: datetime = field(default_factory=datetime.now)
    attempts: int = 0
    last_error: str | None = None
    last_attempt_at: datetime | None = None


@dataclass
class PreparedTaskCenterConfigUpdate:
    owner_id: int
    base_generation: int
    next_config: AppConfig
    removed_keys: tuple[str, ...]
    reset_window_keys: frozenset[str]
    reset_plan_ids: frozenset[str]
    reset_mode_ids: frozenset[str]
    previous_state: dict[str, Any]
    commit_started: bool = False
    committed: bool = False
    aborted: bool = False
    finalized: bool = False


TaskCenterEventRecorder = Callable[..., None]
RUNNING_LIST_SYNC_GRACE_SECONDS = 120
DEFAULT_SCREENSHOT_INSPECT_CONCURRENCY = 3
BLIND_EMPTY_MIN_SAMPLES = 4
BLIND_EXIT_MARGIN_SECONDS = 120
MAX_INSPECT_NODES_PER_ROUND_PER_CORE = 12
DRAIN_SYNC_GRACE_SECONDS = 10
RELAUNCH_BACKOFF_SECONDS = (15, 30, 60)
MAX_RELAUNCH_PER_RUN = len(RELAUNCH_BACKOFF_SECONDS)
CORE_AUTO_REBOOT_FUSE_BACKOFF_SECONDS = (300, 600, 900)
CORE_REBOOT_RETRY_SECONDS = 5
BURST_WINDOW_MINUTES = 20
BURST_WINDOW = timedelta(minutes=BURST_WINDOW_MINUTES)
BURST_MIN_NODES = 4
BURST_MIN_EVENTS = 8
BURST_MAX_ALERTS = 5
BURST_MAX_BUFFER_EVENTS = 4096
BURST_DETECTION_RESULTS = frozenset({"reboot", "threshold_reboot"})
TASK_CENTER_LIFECYCLE_TRANSITIONS: dict[str, frozenset[str]] = {
    "stopped": frozenset({"starting", "running", "paused"}),
    "starting": frozenset({"running", "paused", "stopped"}),
    "running": frozenset({"starting", "paused", "stopped"}),
    "paused": frozenset({"starting", "running", "stopped"}),
}


class NodeAlreadyRunningError(ValueError):
    def __init__(self) -> None:
        super().__init__("节点已在运行中，无需重复启动；如需重启请使用「重启」")


class TaskCenterStoppingError(RuntimeError):
    """Node commands are unavailable during a hard stop."""


class MaintenanceConflict(TaskCenterStoppingError):
    """An emulator operation conflicts with maintenance."""


class TaskCenter:
    """Dynamic emulator task center with an API-friendly surface."""

    def __init__(
        self,
        commands: EmulatorCommandAPI | None = None,
        indexes: Iterable[str] | None = None,
        config: AppConfig | None = None,
        proxy_route_resolver: Callable[[str, int], dict[str, str] | None] | None = None,
        admission: UnifiedAdmission | None = None,
        script_trace_store: ScriptTraceStore | None = None,
        is_node_relogin_blocked: Callable[[str], bool] | None = None,
        pending_relogin_run_epoch: Callable[[str], str | None] | None = None,
    ) -> None:
        self.config = config or (commands.config if commands else load_config())
        self.commands = commands or LDPlayerCommandAPI(config=self.config)
        self.runtime = self.config.runtime
        self.proxy_route_resolver = proxy_route_resolver
        self.admission = admission if admission is not None else UnifiedAdmission()
        self.script_trace_store = script_trace_store
        self.is_node_relogin_blocked = is_node_relogin_blocked
        self.pending_relogin_run_epoch = pending_relogin_run_epoch
        self._boot_relogin_guard: dict[str, tuple[str, datetime]] = {}
        self._boot_relogin_backoff_until: dict[str, datetime] = {}
        self._script_trace_last_captured: dict[tuple[str, int, str], float] = {}
        self.admission.bind(
            lambda: self.runtime.max_running_nodes, self._admission_sources, self._admission_connections,
            total_capacity=lambda: self.runtime.effective_max_total_running_nodes,
            memory_guard_config=lambda: (
                self.runtime.host_memory_guard_min_avail_mib,
                self.runtime.host_memory_guard_resume_hysteresis_mib,
                self.runtime.host_memory_guard_per_vm_reserve_mib,
            ),
            on_memory_guard_transition=self._on_memory_guard_transition,
        )
        self.metrics = DailyMetricsStore(
            self.config.console.metrics_db,
            timeline_event_retention_days=self.config.console.timeline_event_retention_days,
        )
        self.stability = NodeStabilityTracker()
        self._recent_burst_events: deque[tuple[datetime, str, str, str, str]] = deque(maxlen=BURST_MAX_BUFFER_EVENTS)
        self._burst_ack_before: datetime | None = None
        self.mass_drop_ack_event_id: int = 0
        now = datetime.now()
        try:
            ack_state = self.metrics.get_alert_ack_state()
            burst_ack_raw = ack_state.get("burst_ack_before")
            if isinstance(burst_ack_raw, str) and burst_ack_raw.strip():
                parsed_ack = datetime.fromisoformat(burst_ack_raw.strip())
                if parsed_ack.tzinfo is None:
                    self._burst_ack_before = parsed_ack
            self.mass_drop_ack_event_id = max(0, int(ack_state.get("mass_drop_ack_event_id") or 0))
        except Exception as error:
            log.warning(f"failed to load alert ack state: {error}")
        try:
            self.hydrate_node_stability(self.metrics.list_recent_stability_events(since=now - HYDRATION_WINDOW), now=now)
        except Exception as error:
            log.warning(f"failed to hydrate node stability: {error}")
        try:
            self.hydrate_burst_events(self.metrics.list_recent_detection_events(
                since=now - BURST_WINDOW, results=BURST_DETECTION_RESULTS, limit=BURST_MAX_BUFFER_EVENTS,
            ), now=now)
        except Exception as error:
            log.warning(f"failed to hydrate detection bursts: {error}")
        self.runtime_store = TaskCenterRuntimeStore(self.config.console.metrics_db)
        self.hash_list = self.config.hash_list
        self.click_targets = self.config.click_targets
        self.screenshot_detection = self.config.screenshot_detection
        self.node_configs: dict[str, NodeConfig] = {node.key: node for node in self.config.nodes}
        self.indexes = tuple(indexes or self.config.node_keys)
        self.scheduler = self.config.scheduler
        self.plans = {plan.id: plan for plan in self.scheduler.plans}
        self.node_plan_by_index = self._build_node_plan_map()
        self.nodes = {
            key: EmulatorNode(
                core_id=self.node_configs[key].core_id,
                index=self.node_configs[key].node_id,
                runtime_windows=list(self.node_configs[key].runtime_windows) if self.node_configs.get(key) and self.node_configs[key].runtime_windows else None,
            )
            for key in self.indexes
        }
        self.actors = {key: self._create_actor(node) for key, node in self.nodes.items()}
        self._backend_startup_automation_consumed = False
        self.stop_requested = False
        self.worker_task: asyncio.Task | None = None
        self.reconciler_task: asyncio.Task | None = None
        self._worker_progress: Progress | None = None
        self._reconciler_progress: Progress | None = None
        self.current_window: ActiveWindow | None = None
        self.current_windows: tuple[ActiveWindow, ...] = ()
        self.current_window_keys: tuple[str, ...] = ()
        self.group_current_times: dict[str, int] = {plan.id: 0 for plan in self.scheduler.plans}
        self.window_node_attempts: dict[str, dict[str, int]] = {}
        self.window_node_next_cycles: dict[str, dict[str, int]] = {}
        self.window_node_retry_positions: dict[str, dict[str, int]] = {}
        self.window_node_success_cycles: dict[str, dict[str, set[int]]] = {}
        self.window_node_completed: dict[str, set[str]] = {}
        self._window_progress_generation: dict[str, int] = {}
        self._window_metric_recovery_blocked: set[str] = set()
        self._pending_window_exit_stops: set[str] = set()
        self._admission_resample = False
        self._window_entry_reset_in_progress = False
        self.retry_sequence = 0
        self.current_times = 0
        self.launch_queue: list[str] = []
        self._config_guard_backoff_until: dict[str, datetime] = {}
        self._screenshot_retry_after: dict[str, datetime] = {}
        self._script_priority_inspect: dict[str, _ScriptPriorityInspectWindow] = {}
        self._consumed_script_signals: OrderedDict[tuple[str, str, int, str, str], None] = OrderedDict()
        self._timeout_quit_retry_after: dict[str, datetime] = {}
        self._blind_recovery_locks: dict[str, tuple[EmulatorNode, datetime | None]] = {}
        self._inspection_connections: dict[str, object | None] = {}
        self._screenshot_retry_connections: dict[str, object] = {}
        self.last_replan_reason: str | None = None
        self.last_replan_time: datetime | None = None
        self.replan_event = asyncio.Event()
        self.lifecycle_state = "stopped"
        self.resume_available = False
        self._resume_memory_state_unpersisted = False
        self.resume_loaded_at: datetime | None = None
        self._last_runtime_snapshot_saved_at: datetime | None = None
        self.restored_snapshot_status: str | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_generation = 0
        self._stop_epoch = 0
        self._lifecycle_operation: str | None = None
        self.operational_event_recorder: TaskCenterEventRecorder | None = None
        self._node_decision_locks: dict[str, asyncio.Lock] = {}
        self._core_auto_reboot_retries: dict[str, asyncio.Task] = {}
        self._running_list_stop_grace_until: dict[str, datetime] = {}
        self._reported_mass_drop_keys: dict[str, set[str]] = {}
        self._core_mass_drop_recovery: dict[str, CoreMassDropRecovery] = {}
        self.node_tombstones: dict[str, NodeTombstone] = {}
        self._recent_memory_run_contexts: dict[str, dict[str, Any]] = {}
        self._node_tombstone_lock = asyncio.Lock()
        self._config_generation = 0
        self._runtime_fingerprint_cache: tuple[AppConfig, int, str] | None = None
        self._last_runtime_snapshot_save_error_at: datetime | None = None
        self._runtime_snapshot_save_error_count = 0
        self._restore_runtime_snapshot()

    def set_operational_event_recorder(self, recorder: TaskCenterEventRecorder | None) -> None:
        self.operational_event_recorder = recorder

    def hydrate_node_stability(self, events: Iterable[Mapping[str, Any]], now: datetime | None = None) -> None:
        self.stability.hydrate(events, now=now)

    def hydrate_burst_events(self, rows: Iterable[Mapping[str, Any]], *, now: datetime) -> None:
        cutoff = now - BURST_WINDOW
        if self._burst_ack_before is not None and self._burst_ack_before > cutoff:
            cutoff = self._burst_ack_before
        for row in rows:
            created_at = datetime.fromisoformat(row["created_at"])
            result = row["result"]
            if created_at > cutoff and result in BURST_DETECTION_RESULTS:
                self._recent_burst_events.append((
                    created_at, row["core_id"], row["node_key"], str(row["matched_rule_id"] or result), result,
                ))

    def acknowledge_alerts(
        self,
        *,
        scope: str = "all",
        core_id: str | None = None,
        node_id: int | None = None,
        mass_drop_latest_event_id: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now()
        today = now.date().isoformat()
        if scope == "node":
            if node_id is None:
                raise KeyError("node_id is required")
            target_node = self._require_node(node_id, core_id or "default")
            target_keys = [target_node.key]
        else:
            target_keys = list(self.nodes.keys())

        cleared_nodes = 0
        reset_keys: list[str] = []
        for key in target_keys:
            node = self.nodes.get(key)
            if node is None:
                continue
            actor = self.actors.get(key)
            had_stability = self.stability.has_history(key, now=now)
            had_round_reboots = node.current_reboot_count > 0
            had_stale_conn = False
            if actor is not None and self._core_available(node.core_id):
                if actor.connection_error_count > 0 or actor.connection_error_day == today:
                    had_stale_conn = actor.connection_error_count > 0
                    actor.connection_error_count = 0
                    actor.connection_error_day = None
                if (
                    actor.state != NodeState.ERROR
                    and actor.last_error
                    and self._is_transient_connection_error_message(actor.last_error)
                ):
                    had_stale_conn = True
                    actor.last_error = None
                    actor.last_error_time = None
            if had_stability:
                self.stability.record(key, "reset", now)
                reset_keys.append(key)
            if had_round_reboots:
                node.current_reboot_count = 0
                if node.health_status == "warning":
                    node.health_status = "healthy" if node.status else "idle"
            if had_stability or had_round_reboots or had_stale_conn:
                cleared_nodes += 1

        if reset_keys:
            self.metrics.record_stability_resets(reset_keys, when=now)

        cleared_burst_alerts = 0
        if scope == "all":
            cleared_burst_alerts = len(self._build_burst_alerts(now=now))
            self._burst_ack_before = now
            self._recent_burst_events = deque(
                (item for item in self._recent_burst_events if item[0] > now),
                maxlen=BURST_MAX_BUFFER_EVENTS,
            )
            next_mass_drop_id = max(self.mass_drop_ack_event_id, max(0, int(mass_drop_latest_event_id or 0)))
            self.mass_drop_ack_event_id = next_mass_drop_id
            self.metrics.save_alert_ack_state(
                burst_ack_before=now.isoformat(),
                mass_drop_ack_event_id=next_mass_drop_id,
            )

        target_key_set = set(target_keys)
        cards = self.list_nodes()
        remaining_realtime_abnormal = sum(
            1
            for card in cards
            if (scope != "node" or card.get("node_key") in target_key_set)
            and card.get("attention_level") in {"warning", "critical"}
        )
        return {
            "ok": True,
            "scope": scope,
            "cleared_nodes": cleared_nodes,
            "cleared_burst_alerts": cleared_burst_alerts,
            "remaining_realtime_abnormal": remaining_realtime_abnormal,
            "acknowledged_at": now.isoformat(),
        }

    def _record_stability_event(
        self, node_key: str, event_type: str, current_reboot_count: int, when: datetime
    ) -> None:
        if event_type != "reset" and node_key in self.node_tombstones:
            return
        self.stability.record(node_key, event_type, when, current_reboot_count=current_reboot_count)
        self.metrics.record_stability_event(node_key, event_type, current_reboot_count=current_reboot_count, when=when)

    def list_nodes(self, daily: dict[str, NodeDailyMetrics] | None = None) -> list[dict[str, Any]]:
        if daily is None:
            daily = self.metrics.get_daily()
        day = datetime.now().date().isoformat()
        return [
            self._node_to_dict(node, daily.get(node.key) or NodeDailyMetrics(day=day, index=node.key))
            for key in self.indexes
            if (node := self.nodes.get(key)) is not None
        ]

    def has_node(self, index: int, core_id: str = "default") -> bool:
        key = self._node_key(core_id, index)
        return key in self.nodes and key not in self.node_tombstones

    def get_node(
        self, index: int, core_id: str = "default", daily: NodeDailyMetrics | None = None,
    ) -> dict[str, Any] | None:
        key = self._node_key(core_id, index)
        if key in self.node_tombstones:
            return None
        node = self.nodes.get(key)
        return self._node_to_dict(node, metrics=daily) if node else None

    async def set_node_state(self, index: int, core_id: str = "default", **state: Any) -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        node.update_state(**state)
        await self._actor_for(node.key).ask(NodeEventType.CONFIG_CHANGED)
        await self.reconcile_now(f"node {node.key} state changed")
        return self._node_to_dict(node)

    async def add_node(
        self,
        index: int,
        core_id: str = "default",
        runtime_windows: list[RuntimeWindow] | None = None,
    ) -> dict[str, Any]:
        self.require_no_maintenance()
        self._require_node_actions_allowed()
        key = self._node_key(core_id, index)
        if key in self.nodes:
            raise ValueError(f"node already exists: {key}")
        node = EmulatorNode(core_id=core_id, index=index, runtime_windows=runtime_windows)
        self.nodes[key] = node
        self.node_configs[key] = NodeConfig(
            core_id=core_id,
            node_id=index,
            id=index,
            name=str(index),
            plan_id=None,
            automation_enabled=False,
            runtime_windows=tuple(runtime_windows) if runtime_windows is not None else None,
        )
        self.actors[key] = self._create_actor(node)
        self.indexes = tuple([*self.indexes, key])
        self.node_plan_by_index = self._build_node_plan_map()
        self._config_generation += 1
        await self.reconcile_now(f"node {key} added")
        return self._node_to_dict(node)

    async def remove_node(self, index: int, core_id: str = "default", quit_running: bool = True) -> dict[str, Any]:
        self.require_no_maintenance()
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        if quit_running:
            await self._quit_node(node, Mode.Quit_Patch)
        data = self._node_to_dict(node)
        actor = self.actors.pop(node.key, None)
        if actor:
            await actor.stop()
        del self.nodes[node.key]
        self._clear_screenshot_retry(node.key)
        self.node_configs.pop(node.key, None)
        self._node_decision_locks.pop(node.key, None)
        self._running_list_stop_grace_until.pop(node.key, None)
        self.indexes = tuple(item for item in self.indexes if item != node.key)
        self.node_plan_by_index = self._build_node_plan_map()
        self._config_generation += 1
        await self.reconcile_now(f"node {node.key} removed")
        return data

    async def set_nodes_state(self, indexes: Iterable[int], core_id: str = "default", **state: Any) -> list[dict[str, Any]]:
        changed_nodes = []
        for index in indexes:
            self._require_node_actions_allowed()
            node = self._require_node(index, core_id)
            node.update_state(**state)
            await self._actor_for(node.key).ask(NodeEventType.CONFIG_CHANGED)
            changed_nodes.append(self._node_to_dict(node))
        await self.reconcile_now("batch node state changed")
        return changed_nodes

    async def set_node_runtime_windows(
        self,
        index: int,
        windows: list[RuntimeWindow] | None,
        core_id: str = "default",
        *,
        wait_for_config: bool = True,
        reconcile: bool = True,
    ) -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        node.runtime_windows = windows
        config = self.node_configs.get(node.key)
        if config is not None:
            self.node_configs[node.key] = NodeConfig(
                core_id=config.core_id,
                node_id=config.node_id,
                id=config.id,
                name=config.name,
                plan_id=config.plan_id,
                automation_enabled=config.automation_enabled,
                runtime_windows=tuple(windows) if windows is not None else None,
            )
        self._config_generation += 1
        await self._actor_for(node.key).ask(NodeEventType.CONFIG_CHANGED, wait=wait_for_config)
        if reconcile:
            await self.reconcile_now(f"node {node.key} runtime windows changed")
        return self._node_to_dict(node)

    async def set_nodes_runtime_windows(
        self,
        updates: Iterable[tuple[str, int, list[RuntimeWindow] | None]],
        *,
        wait_for_config: bool = True,
        reconcile: bool = True,
    ) -> list[dict[str, Any]]:
        changed_nodes: list[EmulatorNode] = []
        for core_id, index, windows in updates:
            self._require_node_actions_allowed()
            node = self._require_node(index, core_id)
            node.runtime_windows = windows
            config = self.node_configs.get(node.key)
            if config is not None:
                self.node_configs[node.key] = NodeConfig(
                    core_id=config.core_id,
                    node_id=config.node_id,
                    id=config.id,
                    name=config.name,
                    plan_id=config.plan_id,
                    automation_enabled=config.automation_enabled,
                    runtime_windows=tuple(windows) if windows is not None else None,
                )
            self._config_generation += 1
            await self._actor_for(node.key).ask(NodeEventType.CONFIG_CHANGED, wait=wait_for_config)
            changed_nodes.append(node)
        if reconcile:
            await self.reconcile_now("batch node runtime windows changed")
        else:
            self.request_replan("batch node runtime windows changed")
        return [self._node_to_dict(node) for node in changed_nodes]

    async def launch_node(self, index: int, mode: Mode = Mode.Run, core_id: str = "default") -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        if blocked := self.admission.launch_block(node.key):
            raise MaintenanceConflict(blocked.reason)
        can_dispatch = self._manual_launch_guard(node)
        running_by_core = await self._running_indexes_by_core()
        if not can_dispatch():
            raise TaskCenterStoppingError("manual launch superseded")
        if node.status or node.node_id in running_by_core.get(node.core_id, ()):
            raise NodeAlreadyRunningError()
        result = await self._run_node(
            node, self.get_death_time(node, mode), mode=mode,
            can_dispatch=lambda: can_dispatch() and not node.status,
        )
        if isinstance(result, LaunchDeferred):
            raise MaintenanceConflict(result.reason)
        if not result:
            if can_dispatch() and node.status:
                raise NodeAlreadyRunningError()
            self.require_no_maintenance(node_key=node.key)
            raise TaskCenterStoppingError("task center is stopping")
        self.request_replan(f"node {node.key} manually launched")
        return self._node_to_dict(node)

    async def quit_node(self, index: int, mode: Mode = Mode.Quit, core_id: str = "default") -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        self.require_no_maintenance(node_key=node.key)
        if not await self._quit_node(node, mode=mode):
            raise TaskCenterStoppingError("task center is stopping")
        await self._running_indexes_by_core()
        self.request_replan(f"node {node.key} manually quit")
        return self._node_to_dict(node)

    async def reboot_node(self, index: int, mode: Mode = Mode.ReBoot, core_id: str = "default") -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        if blocked := self.admission.launch_block(node.key):
            raise MaintenanceConflict(blocked.reason)
        can_dispatch = self._manual_launch_guard(node)
        sampled = await self._running_indexes_by_core()
        if not can_dispatch():
            raise TaskCenterStoppingError("manual reboot superseded")
        if (not node.status and node.core_id in sampled
                and self.admission.confirm_sampled_idle(node.key)):
            result = await self._run_node(node, self.get_death_time(node, Mode.Run), can_dispatch=can_dispatch)
        else:
            result = await self._reboot_node(node, mode=mode, can_dispatch=can_dispatch, sample_refreshed=True)
        if isinstance(result, LaunchDeferred):
            raise MaintenanceConflict(result.reason)
        if not result:
            self.require_no_maintenance(node_key=node.key)
            raise TaskCenterStoppingError("task center is stopping")
        self.request_replan(f"node {node.key} manually rebooted")
        return self._node_to_dict(node)

    def _manual_launch_guard(self, node: EmulatorNode) -> Callable[[], bool]:
        generation, stop_epoch = self._lifecycle_generation, self._stop_epoch
        return lambda: (
            not self._hard_stop_in_progress()
            and self._lifecycle_generation == generation and self._stop_epoch == stop_epoch
            and self.nodes.get(node.key) is node and node.key not in self.node_tombstones
        )

    async def click_node(self, index: int, x: int, y: int, core_id: str = "default") -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        self.require_no_maintenance(node_key=node.key)
        result = await self._actor_for(node.key).ask(
            NodeEventType.TAP_REQUESTED, point=[x, y], can_dispatch=lambda: not self.is_maintenance_target(node.key),
        )
        if not result.accepted:
            self.require_no_maintenance(node_key=node.key)
            raise TaskCenterStoppingError("task center is stopping")
        self.request_replan(f"node {node.key} manually clicked")
        return self._node_to_dict(node)

    async def screenshot_node(self, index: int, screenshot_name: str | None = None, core_id: str = "default") -> dict[str, Any]:
        self._require_node_actions_allowed()
        node = self._require_node(index, core_id)
        self.require_no_maintenance(node_key=node.key)
        result = await self._actor_for(node.key).ask(
            NodeEventType.SCREENSHOT_REQUESTED,
            screenshot_name=screenshot_name,
            inspect=False,
            can_dispatch=lambda: not self.is_maintenance_target(node.key),
        )
        if not result.accepted:
            self.require_no_maintenance(node_key=node.key)
            raise TaskCenterStoppingError("task center is stopping")
        return result.payload

    def _hard_stop_in_progress(self) -> bool:
        return self._lifecycle_operation == "stop"

    def is_maintenance_target(self, node_key: str) -> bool:
        return self.admission.is_node_owned(node_key)

    def _maintenance_awaiting_node_exit(self, node: EmulatorNode) -> bool:
        return (
            not self.is_maintenance_target(node.key)
            and (self.admission.is_intercepted(node.key) or self.admission.host_is_draining(node.core_id))
        )

    def require_no_maintenance(self, *, node_key: str | None = None, core_id: str | None = None) -> None:
        if self.admission.maintenance_conflicts(key=node_key, core_id=core_id):
            raise MaintenanceConflict("maintenance is active")

    def set_drain(self, active: bool) -> None:
        self.admission.set_drain(active)
        self.request_replan("regular launch drain changed")

    def check_maintenance_admission(self) -> None:
        if self.lifecycle_state == "starting" or self._lifecycle_operation is not None:
            raise MaintenanceConflict("TaskCenter is changing lifecycle state")

    def _proxy_route_snapshot(self, node: EmulatorNode) -> ProxyRouteSnapshot:
        route = self.proxy_route_resolver(node.core_id, node.node_id) if self.proxy_route_resolver else None
        if not route:
            return ProxyRouteSnapshot()
        primary = route.get("primary_egress_id") or ""
        active = route.get("active_egress_id") or ""
        if active:
            name = route.get("active_egress_name") or active
        elif primary:
            name = route.get("primary_egress_name") or primary
        else:
            return ProxyRouteSnapshot()
        return ProxyRouteSnapshot(primary, active, name)

    def _require_node_actions_allowed(self) -> None:
        if self._hard_stop_in_progress():
            raise TaskCenterStoppingError("task center is stopping")

    async def _screenshot_for_actor(self, node: EmulatorNode, payload: dict[str, Any]) -> dict[str, Any]:
        screenshot_name = payload.get("screenshot_name")
        if screenshot_name is None:
            if node.start_times is not None:
                running_duration = int(datetime.now().timestamp() - node.start_times)
            else:
                running_duration = 0
            screenshot_name = f"{node.node_id}_{running_duration}"
        inspect = payload.get("inspect", False)
        if inspect:
            moved = await self._capture_and_inspect_screen(
                node, screenshot_name, defer_snapshot=payload.get("defer_snapshot", False),
            )
        else:
            moved = await self._capture_screen_only(node, screenshot_name)
        return {
            "index": node.index,
            "core_id": node.core_id,
            "node_id": node.node_id,
            "node_key": node.key,
            "screenshot_name": screenshot_name,
            "moved_to_host": moved,
            "path": f"{self.commands.paths.temp_folder}/{screenshot_name}.png",
        }

    async def _capture_script_trace(self, node, *, category, reason, rule_id=None, screenshot_name=None,
                                    captured_at=None, timeout_seconds=4.0) -> str | None:
        store = self.script_trace_store
        if store is None or category not in {"abnormal", "completed"}:
            return None
        prefix = "script_trace_abnormal" if category == "abnormal" else "script_trace_completed"
        if not getattr(self.config.console, prefix + "_enabled", False):
            return None
        key = (node.core_id, node.node_id, category)
        now = time.monotonic()
        if now - self._script_trace_last_captured.get(key, float("-inf")) < 15:
            return None
        self._script_trace_last_captured[key] = now
        try:
            core = next((item for item in self.config.cores if item.id == node.core_id), None)
            package = core.ops.boot_flow.executor_package if core else "com.xxexecutor.app"
            capture_max_kb = max(64, min(4096, int(getattr(self.config.console, "script_trace_capture_max_kb", 1024))))
            result = await self.commands.read_script_trace(node.index, executor_package=package,
                max_bytes=capture_max_kb * 1024, core_id=node.core_id, timeout_seconds=timeout_seconds)
            if not isinstance(result, dict) or result.get("ok") is not True or not result.get("lines"):
                return None
            return await asyncio.to_thread(store.save_snapshot, core_id=node.core_id, node_id=node.node_id,
                category=category, reason=reason, rule_id=rule_id, screenshot_name=screenshot_name,
                captured_at=datetime.fromisoformat(captured_at) if captured_at else None,
                lines=result["lines"], truncated=bool(result.get("truncated")),
                retention_days=getattr(self.config.console, prefix + "_retention_days"),
                max_mb=getattr(self.config.console, prefix + "_max_mb"))
        except Exception as error:
            log.bind(core_id=node.core_id, node_id=node.node_id).opt(exception=error).warning("script trace capture failed")
            return None

    def _transition_lifecycle_state(self, next_state: str, *, generation: int | None = None) -> bool:
        if generation is not None and generation != self._lifecycle_generation:
            return False
        current_state = self.lifecycle_state
        if current_state == next_state:
            return True
        allowed_states = TASK_CENTER_LIFECYCLE_TRANSITIONS.get(current_state, frozenset())
        if next_state not in allowed_states:
            raise RuntimeError(f"illegal task center lifecycle transition: {current_state} -> {next_state}")
        self.lifecycle_state = next_state
        if next_state in {"paused", "stopped"}:
            for progress in (self._worker_progress, self._reconciler_progress):
                if progress is not None:
                    progress.state = "stopped"
                    progress.idle(detail=next_state)
        return True

    def supervise_progress(self, worker: Progress | None, reconciler: Progress | None) -> None:
        self._worker_progress, self._reconciler_progress = worker, reconciler

    def _advance_worker(self, detail: str, *, wait: float | None = None, budget: float = 120) -> None:
        if self._worker_progress is not None and asyncio.current_task() is self.worker_task:
            self._worker_progress.advance(detail=detail, wait=wait, budget=budget, queue_depth=len(self.launch_queue))

    def _track_runtime_task(self, task: asyncio.Task, progress: Progress | None, generation: int) -> asyncio.Task:
        if progress is not None:
            progress.state, progress.generation, progress.last_error = "healthy", generation, None
            progress.advance(budget=300, detail="starting")

            def done(completed: asyncio.Task) -> None:
                if generation != self._lifecycle_generation or completed.cancelled() or self.stop_requested:
                    return
                error = completed.exception()
                progress.state = "failed"
                progress.last_error = str(error) if error else "subsystem exited"
                log.bind(subsystem=progress.name).opt(exception=error).error("{} exited unexpectedly", progress.name)

            task.add_done_callback(done)
        return task

    def _next_lifecycle_generation(self) -> int:
        self._lifecycle_generation += 1
        return self._lifecycle_generation

    def _lifecycle_generation_is_active(self, generation: int) -> bool:
        return generation == self._lifecycle_generation and not self.stop_requested

    @staticmethod
    def _task_is_running(task: asyncio.Task | None) -> bool:
        return task is not None and not task.done()

    async def _settle_owned_task(self, attribute: str) -> None:
        task = getattr(self, attribute)
        if task is None:
            return
        if task is asyncio.current_task():
            setattr(self, attribute, None)
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as error:
            log.warning(f"task center {attribute} exited with error during lifecycle transition: {error}")
        finally:
            if getattr(self, attribute) is task:
                setattr(self, attribute, None)

    async def _settle_runtime_workers(self) -> None:
        retries = tuple(self._core_auto_reboot_retries.values())
        for task in retries:
            task.cancel()
        if retries:
            await asyncio.gather(*retries, return_exceptions=True)
        # The worker owns reconciler creation, so settle it first to close that race.
        await self._settle_owned_task("worker_task")
        await self._settle_owned_task("reconciler_task")
        for actor in list(self.actors.values()):
            await actor.stop()

    async def start(self) -> bool:
        requested_during_operation = self._lifecycle_operation
        async with self._lifecycle_lock:
            self.require_no_maintenance()
            if requested_during_operation is not None:
                return False
            if self._task_is_running(self.worker_task):
                return False
            self._lifecycle_operation = "start"
            try:
                if not self.node_tombstones:
                    self.runtime_store.clear()
                self._reset_runtime_tracking()
                for node in self.nodes.values():
                    node.core_auto_reboot_count = 0
                    node.core_auto_reboot_run_identity = None
                    node.core_auto_reboot_last_at = None
                    node.core_auto_reboot_fused = False
                generation = self._next_lifecycle_generation()
                self._transition_lifecycle_state("starting", generation=generation)
                if self.node_tombstones:
                    self._save_runtime_snapshot("starting", sync=True)
                self.stop_requested = True
                await self._settle_owned_task("worker_task")
                await self._settle_owned_task("reconciler_task")
                self.stop_requested = False
                self.worker_task = self._track_runtime_task(
                    asyncio.create_task(self.run_forever(generation=generation)), self._worker_progress, generation,
                )
            finally:
                self._lifecycle_operation = None
            return True

    async def stop(self) -> bool:
        async with self._lifecycle_lock:
            self._stop_epoch += 1
            if (
                self.lifecycle_state == "stopped"
                and not self._task_is_running(self.worker_task)
                and not self._task_is_running(self.reconciler_task)
                and not any(node.status for node in self.nodes.values())
                and not any(self._task_is_running(actor.worker_task) for actor in self.actors.values())
            ):
                return False
            self._lifecycle_operation = "stop"
            generation = self._next_lifecycle_generation()
            self.stop_requested = True
            confirmed_cores: set[str] = set()
            confirmed_nodes: set[str] = set()
            protected_cores: set[str] = set()
            launching = {key for key, actor in self.actors.items() if actor.launch_in_flight}
            try:
                await self._settle_runtime_workers()
                cores = self._available_core_ids()
                for core_id in cores:
                    with self.admission.core_action(core_id) as allowed:
                        if allowed:
                            if await self._run_hard_stop_command("quitall", self.commands.quitall, core_id):
                                confirmed_cores.add(core_id)
                        else:
                            protected_cores.add(core_id)
                            for node in self.nodes.values():
                                if (node.core_id != core_id or self.is_maintenance_target(node.key)
                                        or (node.run_source == "manual" and self.admission.is_intercepted(node.key))):
                                    continue
                                if (node.status or node.key in launching) and await self._run_hard_stop_command(
                                    "quit", lambda *, core_id: self.commands.quit(node.index, core_id=core_id), core_id,
                                ):
                                    confirmed_nodes.add(node.key)
                for core_id in cores:
                    if core_id not in protected_cores:
                        with self.admission.core_action(core_id) as allowed:
                            if allowed:
                                await self._run_hard_stop_command("adb_restart", self.commands.adb_restart, core_id)
            finally:
                try:
                    for node in list(self.nodes.values()):
                        if self.is_maintenance_target(node.key):
                            continue
                        tombstone = self.node_tombstones.get(node.key)
                        if node.core_id in confirmed_cores or node.key in confirmed_nodes:
                            if node.status or node.key in launching or (tombstone and tombstone.requires_quit):
                                self.admission.notify_regular_stopped(node.key)
                            self._actor_for(node.key).reset_after_quitall()
                            if tombstone:
                                tombstone.requires_quit = False
                        elif tombstone and tombstone.requires_quit and node.key in launching:
                            node.status = True
                        elif not node.status:
                            self._actor_for(node.key).reset_after_quitall()
                    self._reset_runtime_tracking()
                    self._admission_resample = True
                    self._transition_lifecycle_state("stopped", generation=generation)
                    if self.node_tombstones:
                        self._save_runtime_snapshot("stopped", sync=True)
                    else:
                        self.runtime_store.clear()
                finally:
                    self._lifecycle_operation = None
            if self._any_core_available():
                await self._running_indexes_by_core()
            return True

    async def pause(self) -> bool:
        async with self._lifecycle_lock:
            if self.lifecycle_state not in {"starting", "running"}:
                return False
            self._lifecycle_operation = "pause"
            generation = self._next_lifecycle_generation()
            self.stop_requested = True
            try:
                await self._settle_runtime_workers()
                self._transition_lifecycle_state("paused", generation=generation)
                self.resume_available = False
                try:
                    self._save_runtime_snapshot("paused", required=True)
                except Exception:
                    self._resume_memory_state_unpersisted = True
                    raise
                self._resume_memory_state_unpersisted = False
                self.resume_available = True
            finally:
                self._lifecycle_operation = None
            return True

    async def prepare_for_backend_restart(self) -> None:
        async with self._lifecycle_lock:
            preserve_running = self.lifecycle_state in {"starting", "running"} or self._task_is_running(
                self.worker_task
            )
            if not preserve_running:
                if self.lifecycle_state == "paused" and self.resume_available:
                    try:
                        self._save_runtime_snapshot("paused", required=True)
                    except Exception:
                        self.resume_available = False
                        raise
                return
            self._lifecycle_operation = "prepare_for_backend_restart"
            generation = self._next_lifecycle_generation()
            self.stop_requested = True
            try:
                await self._settle_runtime_workers()
                self._transition_lifecycle_state("paused", generation=generation)
                self.resume_available = False
                self.restored_snapshot_status = None
                self._save_runtime_snapshot("running", required=True)
                self.resume_available = True
                self.restored_snapshot_status = "running"
            finally:
                self._lifecycle_operation = None

    async def resume(self) -> bool:
        requested_during_operation = self._lifecycle_operation
        async with self._lifecycle_lock:
            self.require_no_maintenance()
            if requested_during_operation is not None:
                return False
            if self._task_is_running(self.worker_task):
                return False
            if not self.resume_available and not self._resume_memory_state_unpersisted:
                self._restore_runtime_snapshot()
            if (not self.resume_available and not self._resume_memory_state_unpersisted
                    or self.lifecycle_state != "paused"):
                return False
            self._lifecycle_operation = "resume"
            try:
                if self._resume_memory_state_unpersisted:
                    self._save_runtime_snapshot("paused", required=True)
                    self._resume_memory_state_unpersisted = False
                    self.resume_available = True
                if self._set_active_windows(self.get_active_windows()):
                    self._save_runtime_snapshot()
                generation = self._next_lifecycle_generation()
                await self._settle_owned_task("worker_task")
                await self._settle_owned_task("reconciler_task")
                self.stop_requested = False
                self._transition_lifecycle_state("running", generation=generation)
                self.worker_task = self._track_runtime_task(
                    asyncio.create_task(self.run_forever(reset_on_window_entry=False, generation=generation)),
                    self._worker_progress, generation,
                )
            finally:
                self._lifecycle_operation = None
            return True

    async def run_forever(
        self,
        *,
        reset_on_window_entry: bool = True,
        generation: int | None = None,
    ) -> None:
        generation = self._lifecycle_generation if generation is None else generation
        if not self._lifecycle_generation_is_active(generation):
            return
        try:
            await self.commands.globalsetting()
        except Exception as error:
            log.warning(f"task center globalsetting failed: {error}")
        if not self._lifecycle_generation_is_active(generation):
            return
        if reset_on_window_entry:
            try:
                await self.commands.delete_all_temp_files()
            except Exception as error:
                log.warning(f"task center delete temp files on start failed: {error}")
        for actor in list(self.actors.values()):
            if not self._lifecycle_generation_is_active(generation):
                return
            await actor.start()
        if not self._lifecycle_generation_is_active(generation):
            return
        if self.reconciler_task is None or self.reconciler_task.done():
            self.reconciler_task = self._track_runtime_task(
                asyncio.create_task(self.reconcile_emulator_status_forever(generation=generation)),
                self._reconciler_progress, generation,
            )

        log.info("task center running...")
        log.info("initializing emulator nodes...")
        if not self._transition_lifecycle_state("running", generation=generation):
            return

        try:
            while self._lifecycle_generation_is_active(generation):
                try:
                    self._advance_worker("evaluating active windows")
                    active_windows = self.get_active_windows()
                    if active_windows:
                        await self.running(active_windows, reset_on_entry=reset_on_window_entry)
                        reset_on_window_entry = True
                    else:
                        log.info("outside schedule, reset node parameters")
                        await self.reconcile_node_tombstones()
                        if self._set_active_windows(()):
                            self._save_runtime_snapshot()
                        if any(node.status for node in self.nodes.values() if node.key not in self.node_tombstones):
                            await self.reconcile_emulator_status_once(refresh_windows=True, policy_only=True)
                            if self.get_active_windows():
                                continue
                        retry_stop = False
                        changed = False
                        for node in list(self.nodes.values()):
                            if node.key in self.node_tombstones:
                                continue
                            actor = self._actor_for(node.key)
                            if node.status or actor.current_action is not None:
                                retry_stop = True
                                continue
                            if self._node_needs_idle_reset(node, actor):
                                actor.reset_all()
                                changed = True
                            if node.key in self._pending_window_exit_stops:
                                self._pending_window_exit_stops.remove(node.key)
                                changed = True
                        if changed:
                            self._save_runtime_snapshot()
                        else:
                            self._save_runtime_snapshot_if_due()
                        if self.get_active_windows():
                            continue
                        await self._sleep(
                            self.runtime.loop_interval_seconds if retry_stop
                            else max(0.5, float(self.runtime.idle_reset_sleep_seconds))
                        )
                except KeyboardInterrupt:
                    self.stop_requested = True
                    break
                except Exception as error:
                    log.warning(f"task center main loop failed: {error}")
                    self._save_runtime_snapshot()
                    await self._sleep(self.runtime.loop_interval_seconds)
        except asyncio.CancelledError:
            if generation == self._lifecycle_generation:
                self.stop_requested = True
            raise

    @staticmethod
    def _node_needs_idle_reset(node: EmulatorNode, actor: NodeActor) -> bool:
        return (
            node.times != 0
            or node.last_end_time != datetime(1970, 1, 1)
            or node.last_reboot_time is not None
            or node.need_quit
            or node.need_quit_detected_at is not None
            or node.need_reboot
            or node.need_click is not None
            or node.death_time is not None
            or node.run_source is not None
            or node.run_plan_id is not None
            or node.run_mode_id is not None
            or node.run_cycle is not None
            or actor.state != NodeState.IDLE
            or actor.last_error is not None
            or actor.cooldown_until is not None
        )

    def get_active_window(self, now: datetime | None = None) -> ActiveWindow | None:
        windows = self.get_active_windows(now)
        return windows[0] if windows else None

    def get_active_windows(self, now: datetime | None = None) -> tuple[ActiveWindow, ...]:
        now = now or datetime.now()
        active: list[ActiveWindow] = []
        for plan_config in self.scheduler.plans:
            for window in plan_config.schedule:
                if window.contains(now):
                    mode = self.scheduler.modes[window.mode_id]
                    active.append(
                        ActiveWindow(
                            plan_config=plan_config,
                            window=window,
                            mode=mode,
                            occurrence_date=now.date(),
                        )
                    )
                    break
        return tuple(active)

    def _set_active_windows(
        self,
        active_windows: tuple[ActiveWindow, ...],
        *,
        previous: tuple[RuntimeWindowOccurrence, ...] | None = None,
    ) -> bool:
        if previous is None:
            previous = self._window_occurrences(self.current_windows)
        old_by_plan = {window.plan_id: window for window in previous}
        old_ids = {(window.window_key, window.occurrence_date) for window in previous}
        new_ids = {window.identity for window in active_windows}
        retained_keys = {key for key, _ in old_ids & new_ids}
        changed = old_ids != new_ids
        nodes_changed = False
        new_by_plan = {window.plan_config.id: window for window in active_windows}
        for node in self.nodes.values():
            plan_id = self.node_plan_by_index.get(node.key)
            old_window = old_by_plan.get(node.run_plan_id or plan_id)
            new_window = new_by_plan.get(plan_id)
            left_window = old_window is not None and (old_window.window_key, old_window.occurrence_date) not in new_ids
            if left_window:
                node.reset_core_auto_reboot_backoff()
                node.core_auto_reboot_fused = False
            if (
                not node.status or node.key in self.node_tombstones
                or node.key in self._pending_window_exit_stops
            ):
                continue
            wrong_owner = (old_window is not None or node.run_window_key is not None) and not self._run_belongs_to_window(
                node, new_window,
            )
            if not (left_window or wrong_owner):
                continue
            if not left_window:
                self._remove_node_window_progress(node.key)
            self._detach_node_scheduler_context(node)
            self._pending_window_exit_stops.add(node.key)
            nodes_changed = True

        if changed:
            self._window_metric_recovery_blocked.intersection_update(retained_keys)
            for key, _ in old_ids - new_ids:
                self._window_progress_generation[key] = self._window_progress_generation.get(key, 0) + 1
            self.group_current_times = {
                window.plan_config.id: self.group_current_times.get(window.plan_config.id, 0)
                if window.key in retained_keys else 0
                for window in active_windows
            }
            self.current_times = sum(self.group_current_times.values())
            if not retained_keys:
                self.retry_sequence = 0
            self.launch_queue = []

        for progress in (
            self.window_node_attempts, self.window_node_next_cycles, self.window_node_retry_positions,
            self.window_node_success_cycles, self.window_node_completed,
        ):
            for key in progress.keys() - retained_keys if changed else ():
                del progress[key]
            for window in active_windows:
                progress.setdefault(window.key, set() if progress is self.window_node_completed else {})
        for window in active_windows:
            self.group_current_times.setdefault(window.plan_config.id, 0)
            self._window_progress_generation.setdefault(window.key, 0)
        self.current_windows = active_windows
        self.current_window = active_windows[0] if active_windows else None
        self.current_window_keys = tuple(window.key for window in active_windows)
        return changed or nodes_changed

    async def running(self, active_windows: tuple[ActiveWindow, ...], *, reset_on_entry: bool = True) -> None:
        occurrences = self._window_occurrences(active_windows)
        await self.reconcile_node_tombstones()
        if active_windows != self.get_active_windows():
            return
        old_ids = {window.identity for window in self.current_windows}
        new_ids = {window.identity for window in active_windows}
        continuous = old_ids & new_ids
        if self._set_active_windows(active_windows):
            self._save_runtime_snapshot()
        if reset_on_entry and (old_ids != new_ids or not continuous):
            protected_plans = {window.plan_config.id for window in active_windows if window.identity in continuous}

            def core_is_protected(core_id: str) -> bool:
                return self.admission.core_is_protected(core_id) or any(
                    node.core_id == core_id
                    and self.node_plan_by_index.get(node.key) in protected_plans
                    and node.key not in self.node_tombstones
                    and (node.status or self._actor_for(node.key).current_action is not None
                         or self._actor_for(node.key).has_pending_launch)
                    for node in self.nodes.values()
                )

            def mark_policy_stops(core_id: str) -> None:
                for node in entry_nodes:
                    if (
                        node.core_id == core_id and node.status and not self.is_maintenance_target(node.key)
                        and (not continuous or self._should_stop_for_policy(node, self._active_window_for_node(node.key, active_windows)))
                    ):
                        self._pending_window_exit_stops.add(node.key)

            self._window_entry_reset_in_progress = True
            try:
                entry_nodes = [node for node in self.nodes.values() if node.key not in self.node_tombstones]
                expected_versions = {node.key: self._actor_for(node.key).state_version for node in entry_nodes}
                target_cores = [
                    core_id for core_id in self._available_core_ids() if not core_is_protected(core_id)
                ]
                entry_cores = set(target_cores) if continuous else {
                    node.core_id for node in entry_nodes if not core_is_protected(node.core_id)
                }
                for core_id in {node.core_id for node in entry_nodes}:
                    if core_is_protected(core_id):
                        mark_policy_stops(core_id)
                confirmed_cores: set[str] = set()
                for core_id in target_cores:
                    self._advance_worker("waiting for window entry stop", budget=300)
                    if core_is_protected(core_id):
                        entry_cores.discard(core_id)
                        mark_policy_stops(core_id)
                        continue
                    with self.admission.core_action(core_id) as allowed:
                        if not allowed:
                            entry_cores.discard(core_id)
                            mark_policy_stops(core_id)
                            continue
                        try:
                            await self.commands.quitall(core_id=core_id)
                        except Exception as error:
                            log.warning(f"task center quitall before window entry failed for core {core_id}: {error}")
                        else:
                            confirmed_cores.add(core_id)
                for node in list(self.nodes.values()):
                    if (node.key in self.node_tombstones or node.core_id not in entry_cores
                            or self.is_maintenance_target(node.key)):
                        continue
                    actor = self._actor_for(node.key)
                    if (
                        (node.core_id in confirmed_cores or not node.status)
                        and actor.current_action is None
                        and actor.state_version == expected_versions.get(node.key)
                    ):
                        was_running = node.status
                        actor.reset_after_quitall()
                        self._clear_screenshot_retry(node.key)
                        self._timeout_quit_retry_after.pop(node.key, None)
                        self._pending_window_exit_stops.discard(node.key)
                        if was_running:
                            self._mark_running_list_stop_grace(node)
                            self.admission.notify_regular_stopped(node.key)
                            self._admission_resample = True
                    elif node.status:
                        self._detach_node_scheduler_context(node)
                        self._pending_window_exit_stops.add(node.key)
                for core_id in target_cores:
                    self._advance_worker("preparing ADB for window entry", budget=300)
                    if core_is_protected(core_id):
                        continue
                    with self.admission.core_action(core_id) as allowed:
                        if not allowed:
                            continue
                        try:
                            await self.commands.adb_restart(core_id=core_id)
                        except Exception as error:
                            log.warning(f"task center adb restart before window entry failed for core {core_id}: {error}")
                    if continuous and not core_is_protected(core_id):
                        try:
                            await self.commands.delete_all_temp_files(core_id=core_id)
                        except Exception as error:
                            log.warning(f"task center cleanup temp files failed for core {core_id}: {error}")
            finally:
                self._window_entry_reset_in_progress = False
            self._save_runtime_snapshot()
            if target_cores:
                await self._sleep(self.runtime.adb_restart_sleep_seconds)
        else:
            await self.reconcile_emulator_status_once(refresh_windows=True)
            self.rebuild_launch_queue(active_windows)

        while not self.stop_requested:
            try:
                active_windows = self.get_active_windows()
                if self._window_occurrences(active_windows) != occurrences:
                    break
                await self._inspect_due_nodes(active_windows, occurrences)
                active_windows = self.get_active_windows()
                if self._window_occurrences(active_windows) != occurrences:
                    break
                self.current_windows = active_windows
                self.current_window = active_windows[0]
                await self.status_check(active_windows)
                await self._run_due_active_tasks()
                woke_for_replan = await self.launch(active_windows)
                self._save_runtime_snapshot()
                if woke_for_replan:
                    continue
                woke_for_replan = await self._sleep(
                    self._compute_running_loop_sleep_seconds(active_windows, datetime.now()),
                )
                if woke_for_replan:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning(f"task center running loop failed: {error}")
                self._save_runtime_snapshot()
                await self._sleep(self.runtime.loop_interval_seconds)
        if not self.stop_requested:
            await self.reconcile_emulator_status_once(refresh_windows=True, policy_only=True)
        still_active = {window.identity for window in self.get_active_windows()}
        if not (still_active & {window.identity for window in self.current_windows}) and self._any_core_available():
            try:
                await self.commands.delete_all_temp_files()
            except Exception as error:
                log.warning(f"task center cleanup temp files failed: {error}")
        self._save_runtime_snapshot()

    async def _running_indexes_by_core(self) -> dict[str, set[int]]:
        self._admission_resample = False
        running_by_core: dict[str, set[int]] = {}
        connections = self._admission_connections()
        version = self.admission.begin_sample()
        sample = getattr(self.commands, "get_admission_sample", None)
        consume_memory = getattr(self.commands, "consume_admission_host_memory", None)

        async def read(core_id: str, connection: object | None) -> None:
            non_idle = None
            if connection is not None:
                try:
                    if sample is None:
                        # Local command substitutes implement the running-list contract directly.
                        running = await self.commands.get_running_list(core_id=core_id)
                        non_idle = running
                    else:
                        running, non_idle = await sample(core_id)
                        if consume_memory is not None and (memory_sample := consume_memory(core_id)) is not None:
                            memory_connection, memory, seq = memory_sample
                            self.admission.record_host_memory(core_id, memory_connection, memory, sample_seq=seq)
                    if isinstance(running, list) and all(type(index) is int and index >= 0 for index in running):
                        if self._admission_connections().get(core_id) is connection:
                            running_by_core[core_id] = set(running)
                    if not isinstance(non_idle, list) or not all(type(index) is int and index >= 0 for index in non_idle):
                        non_idle = None
                    elif core_id not in running_by_core or not running_by_core[core_id].issubset(non_idle):
                        non_idle = None
                except Exception as error:
                    log.warning(f"failed to query running list for core {core_id}: {error}")
            self.admission.record_sample(core_id, connection, version, non_idle)

        if len(connections) == 1:
            core_id, connection = next(iter(connections.items()))
            await read(core_id, connection)
        else:
            await asyncio.gather(*(read(core, connections[core]) for core in sorted(connections)))
        return running_by_core

    async def _detect_mass_drop_cores(self, running_by_core: dict[str, set[int]], sampled_at: datetime) -> set[str]:
        def meets_threshold(keys: set[str], logical_running: int) -> bool:
            return len(keys) >= 5 and 10 * len(keys) >= 3 * logical_running

        def assess(samples: dict[str, set[int]], earlier: dict[str, set[str]] | None = None):
            running_counts: dict[str, int] = {}
            missing: dict[str, set[str]] = {}
            for node in self.nodes.values():
                core, key = node.core_id, node.key
                if (core not in samples or not self._core_available(core) or self.admission.host_is_draining(core)
                        or not node.status or key in self.node_tombstones or key in self._pending_window_exit_stops
                        or self.is_maintenance_target(key)):
                    continue
                running_counts[core] = running_counts.get(core, 0) + 1
                if ((earlier is None or key in earlier.get(core, ())) and node.node_id not in samples[core]
                        and not self._within_running_list_sync_grace(node, sampled_at)
                        and self.admission.confirm_sampled_idle(key)):
                    missing.setdefault(core, set()).add(key)
            for core in samples.keys() & self._reported_mass_drop_keys.keys():
                reported = self._reported_mass_drop_keys[core]
                reported.intersection_update(missing.get(core, ()))
                if not reported:
                    del self._reported_mass_drop_keys[core]
            return {core: (keys, running_counts[core]) for core, keys in missing.items()
                    if meets_threshold(keys, running_counts[core])}

        candidates = assess(running_by_core)
        if not candidates:
            return set()
        confirmed = await self._running_indexes_by_core()
        mass_drops = assess({core: confirmed[core] for core in candidates.keys() & confirmed.keys()},
                            {core: keys for core, (keys, _) in candidates.items()})
        for core in running_by_core.keys() & confirmed.keys():
            running_by_core[core].update(confirmed[core])
        for core, (keys, logical_running) in mass_drops.items():
            reported = self._reported_mass_drop_keys.setdefault(core, set())
            new_keys = keys - reported
            if meets_threshold(new_keys, logical_running):
                reported.update(keys)
                confirmed_at = datetime.now()
                quiet_until = confirmed_at + timedelta(seconds=25)
                self._core_mass_drop_recovery[core] = CoreMassDropRecovery(
                    quiet_until=quiet_until, ramp_until=quiet_until + timedelta(seconds=180),
                )
                occurred_at_utc = confirmed_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                self._emit_task_center_operational_event(
                    action="core_mass_drop_detected", message=f"core {core} has {len(new_keys)} unexpectedly idle nodes",
                    core_id=core, severity="warning",
                    payload={"logical_running": logical_running, "suddenly_missing": len(new_keys),
                             "node_keys": sorted(new_keys), "occurred_at_utc": occurred_at_utc, "crash_summary": None},
                )
        return {key for keys, _ in mass_drops.values() for key in keys}

    async def status_check(self, active_windows: tuple[ActiveWindow, ...]) -> None:
        await self.reconcile_node_tombstones()
        decision_versions = {
            key: actor.state_version
            for key, actor in self.actors.items()
        }
        running_by_core = await self._running_indexes_by_core()
        now = datetime.now()
        mass_drop_nodes = await self._detect_mass_drop_cores(running_by_core, now)
        if active_windows:
            active_windows = self.get_active_windows(now)

        for node in list(self.nodes.values()):
            self._advance_worker("checking node status")
            if node.key in self.node_tombstones:
                continue
            try:
                if not self._core_available(node.core_id):
                    continue
                expected_state_version = decision_versions.get(node.key)
                if expected_state_version is None:
                    continue
                active_window = self._active_window_for_node(node.key, active_windows)
                await self._evaluate_node_status(
                    node,
                    active_window,
                    progress_window=active_window,
                    expected_state_version=expected_state_version,
                    running_by_core=running_by_core,
                    sampled_at=now,
                    mass_drop_nodes=mass_drop_nodes,
                    handle_detection_actions=True,
                )
            except Exception as error:
                log.bind(subsystem="task_center", core_id=node.core_id, node_id=node.node_id).opt(
                    exception=error,
                ).warning("scheduled node status check failed")
                continue

    def _blind_recovery_locked(self, core_id: str) -> bool:
        trial = self._blind_recovery_locks.get(core_id)
        if trial is None:
            return False
        target, _ = trial
        return self.nodes.get(target.key) is target and target.status and target.blind_recovery_attempted

    def _blind_local_evidence_ready(self, node: EmulatorNode, now: datetime) -> bool:
        interval = self.runtime.screenshot_interval_seconds
        recent = max(180, 2 * interval)
        last = node.last_inspection_attempt_at
        if (not node.inspection_unavailable() or node.blind_empty_streak < BLIND_EMPTY_MIN_SAMPLES
                or node.blind_empty_since is None or node.run_source != "scheduler"
                or node.death_time is None or (node.death_time - now).total_seconds() <= BLIND_EXIT_MARGIN_SECONDS
                or last is None or (now - node.blind_empty_since).total_seconds() < max(300, 3 * interval)
                or (last - node.blind_empty_since).total_seconds() < max(300, 3 * interval)
                or not 0 <= (now - last).total_seconds() <= recent
                or node.need_reboot or node.need_click is not None or node.need_quit_detected_at is not None
                or node.key in self._pending_window_exit_stops or node.key in self.node_tombstones
                or self.is_maintenance_target(node.key) or not self._core_available(node.core_id)
                or node.core_id in self.admission.unavailable_cores()
                or self.admission.confirm_sampled_idle(node.key)):
            return False
        current_connection = self._admission_connections().get(node.core_id)
        if current_connection is None or self._inspection_connections.get(node.key) is not current_connection:
            return False
        return True

    def _blind_recovery_ready(self, node: EmulatorNode, now: datetime, running: set[int]) -> bool:
        recent = max(180, 2 * self.runtime.screenshot_interval_seconds)
        if (not self._blind_local_evidence_ready(node, now) or self.admission.snapshot()["drain"]
                or self.admission.host_is_draining(node.core_id) or self.admission.is_intercepted(node.key)):
            return False
        connection = self._admission_connections().get(node.core_id)
        peers = [other for other in self.nodes.values() if other.core_id == node.core_id
                 and other.node_id in running and other.status and other.run_require_success
                 and not other.need_quit and other.key not in self.node_tombstones
                 and other.key not in self._pending_window_exit_stops and not self.is_maintenance_target(other.key)
                 and not self._boot_relogin_guarded(other)]
        return (sum(other.inspection_unavailable() for other in peers) * 10 < 3 * len(peers)
                and any(other is not node and not other.inspection_failures
                        and self._inspection_connections.get(other.key) is connection
                        and other.last_valid_inspection_at is not None
                        and 0 <= (now - other.last_valid_inspection_at).total_seconds() <= recent
                        for other in peers))

    async def _evaluate_node_status(
        self,
        node: EmulatorNode,
        active_window: ActiveWindow | None,
        *,
        progress_window: ActiveWindow | None,
        expected_state_version: int,
        running_by_core: dict[str, set[int]] | None,
        sampled_at: datetime,
        handle_detection_actions: bool = False,
        policy_only: bool = False,
        refresh_windows: bool = False,
        mass_drop_nodes: set[str] | None = None,
    ) -> None:
        if self.is_maintenance_target(node.key):
            return
        scheduler_mode = active_window.mode if active_window else self.scheduler.modes.get("Run")
        if (node.status and node.run_source == "manual" and self.admission.is_intercepted(node.key)
                and running_by_core is not None and node.core_id in running_by_core
                and node.node_id not in running_by_core[node.core_id]
                and not self._within_running_list_sync_grace(node, sampled_at, seconds=DRAIN_SYNC_GRACE_SECONDS)):
            actor = self._actor_for(node.key)
            if (actor.state_version == expected_state_version and actor.current_action is None
                    and self.admission.confirm_sampled_idle(node.key)):
                actor.reset_after_quitall()
                self._confirm_node_quit(node)
            return
        if node.status and self._should_stop_for_policy(node, active_window):
            if node.run_source == "manual" and self.admission.is_intercepted(node.key):
                return
            if handle_detection_actions:
                await self._settle_scheduled_quit(node, progress_window, expected_state_version, "policy_stop")
            else:
                await self._settle_scheduled_quit(
                    node, progress_window, expected_state_version, "policy_stop",
                    can_dispatch=(lambda n=node: n.status and self._should_stop_for_policy(
                        n, self._active_window_for_node(n.key, self.get_active_windows()),
                    )) if refresh_windows else None,
                )
        elif policy_only:
            return
        elif node.status and node.core_auto_reboot_fused and node.core_auto_reboot_backoff_until is not None:
            await self._settle_scheduled_quit(node, progress_window, expected_state_version, "auto_reboot_fused")
        elif not self._boot_relogin_guarded(node) and self._has_pre_deadline_need_quit(node):
            await self._settle_scheduled_quit(node, progress_window, expected_state_version, "detection_quit_success")
        elif node.status and node.death_time and datetime.now() >= node.death_time:
            if self._timeout_quit_retry_after.get(node.key, datetime.min) <= datetime.now():
                await self._settle_scheduled_quit(node, progress_window, expected_state_version, "timeout")
        elif self._boot_relogin_guarded(node):
            return
        elif (node.status and node.run_source in {"scheduler", "config_reset"} and self.pending_relogin_run_epoch
                and (pending_epoch := self.pending_relogin_run_epoch(node.key)) is not None
                and pending_epoch == self.boot_relogin_run_epoch(node.core_id, node.node_id)):
            await self.handle_boot_relogin_abort(node.core_id, node.node_id, reason="pending_unconfirmed",
                                                 circuit_opened=True, run_epoch=pending_epoch)
        elif handle_detection_actions and node.need_quit:
            if node.run_require_success:
                await self._settle_scheduled_quit(node, progress_window, expected_state_version, "detection_quit_success")
            else:
                node.need_quit = False
                node.need_quit_detected_at = None
                node.health_status = "healthy" if node.status else "idle"
        elif handle_detection_actions and node.need_reboot:
            if node.run_require_success:
                reason, rule_id = node.detection_reboot_trigger or ("detection_reboot", None)
                await self._execute_or_fuse_auto_reboot(
                    node, expected_state_version, source="detection", reason=reason,
                    rule_id=rule_id, target_window=progress_window,
                )
            else:
                node.need_reboot = False
                node.detection_reboot_trigger = None
                node.health_status = "healthy" if node.status else "idle"
        elif handle_detection_actions and node.need_click is not None:
            point = list(node.need_click)
            event_payload = self._node_event_payload(node, source="scheduler", reason="detection_click", extra={"point": point})
            self._emit_node_operational_event(
                node,
                action="scheduler_click",
                message=f"node {node.key} scheduled click requested",
                payload=event_payload,
            )
            try:
                await self._ask_actor_if_current(
                    node, NodeEventType.TAP_REQUESTED, expected_state_version=expected_state_version
                )
            except Exception as error:
                self._emit_node_operational_event(
                    node,
                    action="scheduler_click_failed",
                    message=f"node {node.key} scheduled click failed: {error}",
                    severity="warning",
                    payload={**event_payload, "error": str(error)},
                )
        elif running_by_core is not None and node.core_id in running_by_core:
            running_indexes = running_by_core[node.core_id]
            if (node.node_id in running_indexes and node.inspection_unavailable()
                    and self._maintenance_awaiting_node_exit(node)
                    and not any(key.startswith(node.core_id + ":") for key in mass_drop_nodes or ())
                    and self._blind_local_evidence_ready(node, sampled_at)):
                await self._execute_or_fuse_auto_reboot(
                    node, expected_state_version, source="detection", reason="inspection_blind_recovery",
                    target_window=progress_window, blind_running=running_indexes, blind_yield_only=True,
                )
                return
            if (node.node_id in running_indexes and node.inspection_unavailable()
                    and not node.blind_recovery_attempted and not self._blind_recovery_locked(node.core_id)
                    and not any(key.startswith(node.core_id + ":") for key in mass_drop_nodes or ())
                    and self._blind_recovery_ready(node, sampled_at, running_indexes)):
                await self._execute_or_fuse_auto_reboot(
                    node, expected_state_version, source="detection", reason="inspection_blind_recovery",
                    target_window=progress_window, blind_running=running_indexes,
                )
                return
            if node.node_id not in running_indexes:
                self._running_list_stop_grace_until.pop(node.key, None)
            if node.status and node.node_id not in running_indexes:
                if self.admission.is_intercepted(node.key) or self.admission.host_is_draining(node.core_id):
                    if self._within_running_list_sync_grace(node, sampled_at, seconds=DRAIN_SYNC_GRACE_SECONDS):
                        return
                    actor = self._actor_for(node.key)
                    if (actor.state_version == expected_state_version and actor.current_action is None
                            and self.admission.confirm_sampled_idle(node.key)):
                        actor.reset_after_quitall()
                        self._confirm_node_quit(node)
                    return
                if self._within_running_list_sync_grace(node, sampled_at):
                    return
                if mass_drop_nodes and node.key in mass_drop_nodes:
                    await self._release_unexpected_idle_slot(node, progress_window, expected_state_version,
                                                            reason="mass_drop")
                    return
                await self._relaunch_unexpected_stopped_node(
                    node,
                    active_window,
                    scheduler_mode,
                    expected_state_version=expected_state_version,
                )
            elif node.node_id in running_indexes and not node.status:
                if self._within_running_list_stop_grace(node, sampled_at):
                    return
                await self._quit_unexpected_running_node(
                    node,
                    expected_state_version=expected_state_version,
                )

    async def _run_due_active_tasks(self) -> None:
        now = datetime.now()
        for node in list(self.nodes.values()):
            if node.key in self.node_tombstones or self.is_maintenance_target(node.key):
                continue
            if (not node.status or not node.run_action_epoch_started_at or not node.run_active_tasks
                    or self._boot_relogin_guarded(node)):
                continue
            if node.need_quit or node.need_reboot or node.key in self._pending_window_exit_stops:
                continue
            elapsed_seconds = int((now - node.run_action_epoch_started_at).total_seconds())
            action_epoch = node.run_action_epoch_started_at
            for due_action in self._due_active_task_actions(node, elapsed_seconds):
                if (self.nodes.get(node.key) is not node or node.key in self.node_tombstones
                        or not node.status or node.run_action_epoch_started_at != action_epoch):
                    break
                await self._execute_active_task_action(node, due_action, elapsed_seconds, action_epoch)

    def _due_active_task_actions(self, node: EmulatorNode, elapsed_seconds: int) -> list[dict[str, Any]]:
        due: list[dict[str, Any]] = []
        for task in node.run_active_tasks:
            if not isinstance(task, dict) or not task.get("enabled", True):
                continue
            task_id = str(task.get("id") or "")
            task_name = str(task.get("name") or task_id)
            cursor = int(task.get("start_after_seconds") or 0)
            steps = task.get("steps") if isinstance(task.get("steps"), list) else []
            for step_index, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                step_type = str(step.get("type") or "")
                if step_type == "wait":
                    cursor += int(step.get("seconds") or 0)
                    continue
                action_key = f"{task_id}:{step_index}"
                if action_key in node.run_active_task_results or cursor > elapsed_seconds:
                    continue
                action = self._resolve_active_task_action(step)
                due.append({
                    "action_key": action_key,
                    "task_id": task_id,
                    "task_name": task_name,
                    "step_index": step_index,
                    "due_seconds": cursor,
                    "action": action,
                })
        return due

    def _resolve_active_task_action(self, step: dict[str, Any]) -> dict[str, Any]:
        step_type = str(step.get("type") or "")
        if step_type == "tap" and step.get("target"):
            target = str(step.get("target"))
            point = self.click_targets.get(target)
            if point is None:
                return {"type": "invalid", "error": f"unknown click target: {target}", "target": target}
            return {"type": "tap", "x": int(point[0]), "y": int(point[1]), "target": target}
        return dict(step)

    async def _execute_active_task_action(
        self,
        node: EmulatorNode,
        due_action: dict[str, Any],
        elapsed_seconds: int,
        action_epoch: datetime,
    ) -> None:
        if (self.nodes.get(node.key) is not node or node.key in self.node_tombstones or self._boot_relogin_guarded(node)
                or not node.status or node.run_action_epoch_started_at != action_epoch):
            return
        action = due_action["action"]
        action_key = str(due_action["action_key"])
        payload = self._node_event_payload(
            node,
            source="scheduler",
            reason="active_task",
            extra={
                "active_task_id": due_action["task_id"],
                "active_task_name": due_action["task_name"],
                "active_task_step_index": due_action["step_index"],
                "active_task_action_type": action.get("type"),
                "due_seconds": due_action["due_seconds"],
                "elapsed_seconds": elapsed_seconds,
                "late_by_seconds": max(0, elapsed_seconds - int(due_action["due_seconds"])),
            },
        )
        self._emit_node_operational_event(
            node,
            action="scheduler_active_task",
            message=f"node {node.key} active task action requested",
            payload=payload,
        )
        try:
            if action.get("type") == "invalid":
                raise ValueError(str(action.get("error") or "invalid active task action"))
            result = await self._actor_for(node.key).ask(
                NodeEventType.ACTIVE_TASK_ACTION_REQUESTED, action=action,
                can_dispatch=lambda: not self._boot_relogin_guarded(node),
            )
            if (self.nodes.get(node.key) is not node or node.key in self.node_tombstones
                    or not node.status or node.run_action_epoch_started_at != action_epoch):
                return
            if not result.accepted:
                return
        except Exception as error:
            if (self.nodes.get(node.key) is not node or node.key in self.node_tombstones
                    or not node.status or node.run_action_epoch_started_at != action_epoch):
                return
            node.run_active_task_results[action_key] = {
                "status": "failed",
                "error": str(error),
                "finished_at": datetime.now().isoformat(),
            }
            self._emit_node_operational_event(
                node,
                action="scheduler_active_task_failed",
                message=f"node {node.key} active task action failed: {error}",
                severity="warning",
                payload={**payload, "error": str(error)},
            )
            self._save_runtime_snapshot()
            return
        node.run_active_task_results[action_key] = {
            "status": "success",
            "finished_at": datetime.now().isoformat(),
        }
        self._emit_node_operational_event(
            node,
            action="scheduler_active_task_succeeded",
            message=f"node {node.key} active task action succeeded",
            payload=payload,
        )
        self._save_runtime_snapshot()

    def _mass_drop_launch_allowed(self, core_id: str) -> bool:
        recovery = self._core_mass_drop_recovery.get(core_id)
        return recovery is None or datetime.now() >= recovery.next_launch_at

    def _record_mass_drop_launch(self, core_id: str) -> None:
        # Actor 最后一次准入复验与 before_launch 之间没有 await，须在等待启动回执前占用间隔。
        recovery = self._core_mass_drop_recovery.get(core_id)
        if recovery is not None and recovery.quiet_until <= (now := datetime.now()) < recovery.ramp_until:
            recovery.last_launch_at = now

    async def launch(self, active_windows: tuple[ActiveWindow, ...]) -> bool:
        occurrences = self._window_occurrences(active_windows)
        config_generation = self._config_generation

        def can_dispatch() -> bool:
            return (
                not self._hard_stop_in_progress()
                and config_generation == self._config_generation
                and occurrences == self._window_occurrences(self.get_active_windows())
            )

        if self._hard_stop_in_progress() or active_windows != self.get_active_windows():
            return True
        if not self.indexes:
            self.rebuild_launch_queue(active_windows)
            return False
        if self._admission_resample or self.admission.needs_initial_sample():
            await self._running_indexes_by_core()
        n = 0
        deferred_keys: set[str] = set()
        while self.admission.regular_slots() and n < len(self.nodes) + 1:
            n += 1
            candidate = self._select_next_launch_candidate(active_windows, skip=deferred_keys)
            if candidate is None:
                break
            try:
                accepted = await self._run_node(
                    candidate.node,
                    self.get_death_time(candidate.node, candidate.plan),
                    plan=candidate.plan,
                    can_dispatch=can_dispatch,
                    active_window=candidate.active_window,
                )
            except Exception:
                if not can_dispatch():
                    return True
                retry_cycle = candidate.plan.attempt_cycle or candidate.plan.cycle
                self._mark_node_retry(candidate.node.key, candidate.active_window, retry_cycle)
                self._save_runtime_snapshot()
                continue
            dispatch_current = can_dispatch()
            if isinstance(accepted, LaunchDeferred):
                if not dispatch_current:
                    return True
                deferred_keys.add(candidate.node.key)
                continue
            if not accepted or not dispatch_current:
                return True
            delay = await random_time(self.runtime.random_sleep_base_seconds, self.runtime.random_sleep_extra_seconds)
            if not can_dispatch():
                return True
            woke_for_replan = await self._sleep(delay)
            if not can_dispatch() or woke_for_replan:
                return True
        self.rebuild_launch_queue(active_windows)
        try:
            await self.sort_windows()
        except Exception as error:
            log.warning(f"task center sort window failed: {error}")
        return not can_dispatch()

    def get_death_time(
        self,
        node: EmulatorNode,
        mode: Mode | SchedulerMode | RunPlan,
        ordinal: int | None = None,
        plan_config: SchedulePlan | None = None,
    ) -> datetime:
        if isinstance(mode, RunPlan):
            return datetime.now() + timedelta(minutes=mode.death_minutes)
        launch_ordinal = self.current_times if ordinal is None else ordinal
        if isinstance(mode, SchedulerMode):
            plan_size = len(self._node_keys_for_plan(plan_config.id)) if plan_config else len(self.indexes)
            step = self._sequence_step_for_ordinal(mode, launch_ordinal, plan_size)
            minutes = step.death_minutes if step else self._fallback_death_minutes()
            return datetime.now() + timedelta(minutes=minutes)
        scheduler_mode = self._manual_scheduler_mode(mode)
        if scheduler_mode is not None:
            cycle = node.times + 1
            step = self._sequence_step_for_cycle(scheduler_mode, cycle) or self._last_sequence_step(scheduler_mode)
            if step is not None:
                return datetime.now() + timedelta(minutes=step.death_minutes)
        return datetime.now() + timedelta(minutes=self._fallback_death_minutes())

    def _compute_running_loop_sleep_seconds(self, active_windows: tuple[ActiveWindow, ...], now: datetime) -> float:
        loop_interval = float(self.runtime.loop_interval_seconds)
        short_floor = min(2.0, loop_interval)
        inspect_floor = min(8.0, loop_interval)
        short_due = math.inf
        for active in active_windows:
            end = datetime.combine(active.occurrence_date, wall_time(*parse_hhmm(active.window.end)))
            short_due = min(short_due, max(0.0, (end - now).total_seconds()))
        inspect_due = math.inf
        priority_inspect = False
        recovery_due = math.inf
        for core, recovery in tuple(self._core_mass_drop_recovery.items()):
            if now >= recovery.ramp_until:
                del self._core_mass_drop_recovery[core]
            elif now < recovery.next_launch_at:
                recovery_due = min(recovery_due, (recovery.next_launch_at - now).total_seconds())
        for node in self.nodes.values():
            if (node.key in self.node_tombstones or self.is_maintenance_target(node.key)
                    or not self._core_available(node.core_id)):
                continue
            if node.status and node.death_time is not None:
                deadline = max(node.death_time, self._timeout_quit_retry_after.get(node.key, datetime.min))
                short_due = min(short_due, (deadline - now).total_seconds())
            backoff_until = node.core_auto_reboot_backoff_until
            if not node.status and backoff_until is not None and self.admission.regular_slots(node.core_id) > 0:
                short_due = min(short_due, (backoff_until - now).total_seconds() + 0.5)
            if guard := self._boot_relogin_guard.get(node.key):
                short_due = min(short_due, (guard[1] - now).total_seconds())
            if not node.status and (relogin_backoff := self._boot_relogin_backoff_until.get(node.key)) is not None:
                if relogin_backoff <= now:
                    self._boot_relogin_backoff_until.pop(node.key)
                elif self.admission.regular_slots(node.core_id) > 0:
                    short_due = min(short_due, (relogin_backoff - now).total_seconds() + 0.5)
            if (due_at := self._screenshot_due_at(node)) is not None:
                inspect_due = min(inspect_due, (due_at - now).total_seconds())
                priority_inspect = priority_inspect or node.key in self._script_priority_inspect
        actual_inspect_floor = short_floor if priority_inspect else inspect_floor
        return min(loop_interval, recovery_due, max(short_floor, short_due), max(actual_inspect_floor, inspect_due))

    def _clear_screenshot_retry(self, key: str) -> None:
        self._screenshot_retry_after.pop(key, None)
        self._screenshot_retry_connections.pop(key, None)

    def _screenshot_due_at(self, node: EmulatorNode) -> datetime | None:
        due = node.inspection_due_at(self.runtime.screenshot_interval_seconds)
        window = self._script_priority_window_for(node)
        if due is not None and window is not None:
            due = min(due, window.next_due_at)
        if (due is None or node.key in self.node_tombstones
                or node.key in self._pending_window_exit_stops or self.is_maintenance_target(node.key)
                or not self._core_available(node.core_id) or self._boot_relogin_guarded(node)):
            return None
        return max(
            due,
            self._screenshot_retry_after.get(node.key, datetime.min),
        )

    def _script_priority_window_for(
        self, node: EmulatorNode, *, now: datetime | None = None,
    ) -> _ScriptPriorityInspectWindow | None:
        window = self._script_priority_inspect.get(node.key)
        if window is None:
            return None
        now = now or datetime.now()
        if window.run_epoch != self._boot_relogin_epoch(node):
            self._script_priority_inspect.pop(node.key, None)
            return None
        if node.need_quit or node.need_quit_detected_at is not None or node.need_reboot:
            self._script_priority_inspect.pop(node.key, None)
            return None
        if now >= window.expires_at:
            self._script_priority_inspect.pop(node.key, None)
            self._emit_node_operational_event(
                node, action="script_idle_done_unconfirmed", severity="warning",
                message=f"node {node.key} script idle-done window expired without quit_success",
                payload={"reason": window.reason, "task": window.task, "run_id": window.run_id,
                         "attempts": window.attempts, "armed_at": window.armed_at.isoformat()},
            )
            return None
        return window

    @staticmethod
    def _boot_relogin_epoch(node: EmulatorNode) -> str:
        last_reboot = node.last_reboot_time
        return f"{node.start_times!r}:{last_reboot.isoformat() if last_reboot else ''}"

    def boot_relogin_run_epoch(self, core_id: str, node_id: int) -> str | None:
        key = node_key(core_id, node_id)
        node = self.nodes.get(key)
        if (node is None or not node.status or node.start_times is None or self.stop_requested
                or key in self.node_tombstones or key in self._pending_window_exit_stops
                or self.is_maintenance_target(key) or self.actors[key].state in {NodeState.STARTING, NodeState.STOPPING, NodeState.REBOOTING}
                or (node.death_time is not None and datetime.now() >= node.death_time)):
            return None
        return self._boot_relogin_epoch(node)

    def set_boot_relogin_guard(self, core_id: str, node_id: int, ttl_seconds: float) -> None:
        key = node_key(core_id, node_id)
        epoch = self.boot_relogin_run_epoch(core_id, node_id)
        if epoch is not None:
            self._boot_relogin_guard[key] = (epoch, datetime.now() + timedelta(seconds=ttl_seconds))
            self.request_replan("boot relogin guard")

    def clear_boot_relogin_guard(self, core_id: str, node_id: int | None = None, *, run_epoch: str | None = None) -> None:
        if node_id is None:
            for key in tuple(self._boot_relogin_guard):
                if key.startswith(f"{core_id}:"):
                    self._boot_relogin_guard.pop(key)
        else:
            key = node_key(core_id, node_id)
            guard = self._boot_relogin_guard.get(key)
            if guard is not None and (run_epoch is None or guard[0] == run_epoch):
                self._boot_relogin_guard.pop(key)

    def _boot_relogin_guarded(self, node: EmulatorNode) -> bool:
        guard = self._boot_relogin_guard.get(node.key)
        if guard is None:
            return False
        if node.status and guard[0] == self._boot_relogin_epoch(node) and guard[1] > datetime.now():
            return True
        self._boot_relogin_guard.pop(node.key)
        return False

    def _boot_relogin_block_reason(self, key: str, now: datetime | None = None) -> str | None:
        if self.is_node_relogin_blocked and self.is_node_relogin_blocked(key):
            return "boot_relogin_circuit_open"
        until = self._boot_relogin_backoff_until.get(key)
        if until is not None:
            if until > (now or datetime.now()):
                return "boot_relogin_backoff"
            self._boot_relogin_backoff_until.pop(key)
        return None

    def clear_boot_relogin_backoff(self, core_id: str, node_id: int) -> None:
        self._boot_relogin_backoff_until.pop(node_key(core_id, node_id), None)

    async def handle_boot_relogin_abort(
        self, core_id: str, node_id: int, *, reason: str, circuit_opened: bool, run_epoch: str | None = None,
    ) -> bool:
        key = node_key(core_id, node_id)
        epoch = run_epoch or self.boot_relogin_run_epoch(core_id, node_id)
        if epoch is None:
            return False
        decision_lock = self._node_decision_locks.setdefault(key, asyncio.Lock())
        async with decision_lock:
            def current() -> bool:
                return self.boot_relogin_run_epoch(core_id, node_id) == epoch

            try:
                if not current():
                    return False
                node = self.nodes[key]
                if node.run_source not in {"scheduler", "config_reset"}:
                    return False
                if not circuit_opened:
                    self._boot_relogin_backoff_until[key] = datetime.now() + timedelta(seconds=300)
                window = self._active_window_for_node(key, self.get_active_windows())
                await self._settle_scheduled_quit(
                    node, window, self.actors[key].state_version, "boot_relogin_abort",
                    can_dispatch=current, decision_lock_held=True, extra_payload={"trigger_reason": reason},
                )
                if node.status:
                    return False
            finally:
                self.clear_boot_relogin_guard(core_id, node_id, run_epoch=epoch)
        samples = await self._running_indexes_by_core()
        return core_id in samples and node_id not in samples[core_id] and self.admission.confirm_sampled_idle(key)

    def _should_request_status_screenshot(self, node: EmulatorNode) -> bool:
        due_at = self._screenshot_due_at(node)
        return due_at is not None and due_at <= datetime.now()

    async def _inspect_due_nodes(
        self, active_windows: tuple[ActiveWindow, ...], occurrences: tuple[RuntimeWindowOccurrence, ...],
    ) -> None:
        by_core: dict[str, list[EmulatorNode]] = {}
        for node in sorted(
            (self.nodes[key] for key in self.indexes if self._should_request_status_screenshot(self.nodes[key])),
            key=self._screenshot_due_at,
        ):
            batch = by_core.setdefault(node.core_id, [])
            if len(batch) < MAX_INSPECT_NODES_PER_ROUND_PER_CORE:
                batch.append(node)

        connections = getattr(getattr(self.commands, "registry", None), "connections", {})

        async def inspect(node: EmulatorNode, semaphore: asyncio.Semaphore) -> None:
            def can_dispatch() -> bool:
                if self.stop_requested:
                    return False
                windows = self.get_active_windows()
                return (
                    (windows == active_windows or self._window_occurrences(windows) == occurrences)
                    and self.nodes.get(node.key) is node and self._should_request_status_screenshot(node)
                )

            async with semaphore:
                if not can_dispatch():
                    return
                self._advance_worker("inspecting screenshots")
                actor = self._actor_for(node.key)
                connection = connections.get(node.core_id)
                previous_attempt = node.last_inspection_attempt_at
                logger = log.bind(subsystem="task_center", core_id=node.core_id, node_id=node.node_id)
                try:
                    result = await actor.ask(
                        NodeEventType.SCREENSHOT_REQUESTED, inspect=True, defer_snapshot=True,
                        expected_state_version=actor.state_version, can_dispatch=can_dispatch,
                    )
                except Exception as error:
                    logger.opt(exception=error).warning("scheduled screenshot inspection failed")
                else:
                    if result.accepted:
                        self._clear_screenshot_retry(node.key)
                        return
                    logger.warning("scheduled screenshot inspection failed: actor did not accept request")
                if (self.nodes.get(node.key) is node and node.last_inspection_attempt_at == previous_attempt and node.status
                        and connection is connections.get(node.core_id)):
                    node.blind_empty_since, node.blind_empty_streak = None, 0
                    self._screenshot_retry_after[node.key] = datetime.now() + timedelta(
                        seconds=min(30, self.runtime.loop_interval_seconds),
                    )
                    if connection is not None:
                        self._screenshot_retry_connections[node.key] = connection

        if by_core:
            semaphores = {core_id: asyncio.Semaphore(DEFAULT_SCREENSHOT_INSPECT_CONCURRENCY) for core_id in by_core}
            await asyncio.gather(*(inspect(node, semaphores[core_id]) for core_id, batch in by_core.items() for node in batch))
            self._save_runtime_snapshot()

    async def _capture_screen_only(self, node: EmulatorNode, screenshot_name: str) -> bool:
        await self.commands.screencap_to_shared_pictures(node.index, screenshot_name, core_id=node.core_id)
        moved = await self.commands.move_shared_screenshot_to_temp(screenshot_name, core_id=node.core_id)
        if moved:
            node.screenshot_now = screenshot_name
            self.metrics.record_screenshot(node.key, screenshot_name)
            self._save_runtime_snapshot()
        return moved

    async def _capture_and_inspect_screen(
        self, node: EmulatorNode, screenshot_name: str, *, defer_snapshot: bool = False,
    ) -> bool:
        if self._boot_relogin_guarded(node):
            return False
        current = self._manual_launch_guard(node)
        run = node.start_times, node.last_reboot_time
        connection = self._admission_connections().get(node.core_id)
        inspect_started_at = datetime.now()
        regular_due_at = node.inspection_due_at(self.runtime.screenshot_interval_seconds)
        priority_window = self._script_priority_window_for(node, now=inspect_started_at)
        priority_only = (
            priority_window is not None
            and (regular_due_at is None or inspect_started_at < regular_due_at)
        )
        anchor = node.last_valid_inspection_at or node.last_screen_time or node.current_run_started_at()
        stale = node.inspection_failures >= 3 or (anchor is not None and
            (inspect_started_at - anchor).total_seconds() > max(120, 2 * self.runtime.screenshot_interval_seconds))
        # 旧 Core 无前帧时不返回尺寸；带回候选帧取证，陈旧比对仍只用于重建基线。
        legacy_probe = self._inspection_connections.get(node.key, connection) is None
        previous_screenshot_name = None if stale and not legacy_probe else node.screenshot_before
        warning_before = node.screenshot_warn
        actions_before = (node.need_quit, node.need_reboot, node.need_click)
        result = await self.commands.screenshot_inspect(
            node.index,
            screenshot_name,
            previous_screenshot_name=previous_screenshot_name,
            detection=screenshot_detection_to_raw(self.screenshot_detection),
            hash_list=self.hash_list,
            click_targets={key: list(value) for key, value in self.click_targets.items()},
            min_screenshot_bytes=self.runtime.min_screenshot_bytes,
            core_id=node.core_id,
            **({"collect_evidence_on_invalid": True} if node.inspection_failures == 2 else {}),
        )
        if (not current() or not node.status or run != (node.start_times, node.last_reboot_time)
                or self._boot_relogin_guarded(node) or self.is_maintenance_target(node.key)
                or connection is None or connection is not self._admission_connections().get(node.core_id)):
            return False
        moved = bool(result.get("moved_to_host") or result.get("moved"))
        inspection = self._normalize_inspection_result(result, moved, previous_screenshot_name)
        skipped = inspection["skipped_reason"]
        details = inspection["details"]
        if skipped == "node_state_changed" or details.get("reason_code") in {
            "node_not_running", "capture_expired", "capture_cancelled",
        }:
            self._advance_script_priority_inspect(node, datetime.now(), "skipped")
            return False
        now = node.last_inspection_attempt_at = datetime.now()
        self._clear_screenshot_retry(node.key)
        previous_connection = self._inspection_connections.get(node.key)
        frame_valid = result.get("frame_valid")
        if type(frame_valid) is bool:
            self._inspection_connections[node.key] = connection
            valid = moved and frame_valid and skipped not in {"invalid_screenshot", "not_moved"}
        else:
            self._inspection_connections.pop(node.key, None)
            size = details.get("now_size")
            exists = moved and details.get("now_exists") is not False and skipped != "not_moved"
            if exists and skipped == "missing_previous_screenshot" and size is None:
                self._inspection_connections[node.key] = None
                node.blind_empty_since, node.blind_empty_streak = None, 0
                if node.screenshot_before is None:
                    node.screenshot_before = screenshot_name
                self._advance_script_priority_inspect(node, now, None)
                self._record_detection_event(node=node, screenshot_name=screenshot_name,
                                             previous_screenshot_name=previous_screenshot_name, result="skipped",
                                             inspection=inspection, warning_before=warning_before)
                if not defer_snapshot:
                    self._save_runtime_snapshot()
                return moved
            minimum = 0 if details.get("capture_mode") in {"raw", "host_shm"} else self.runtime.min_screenshot_bytes
            valid = exists and (size > minimum if size is not None else not skipped and inspection["status"] in {
                "no_match", "matched", "ignore", "warn", "click", "quit_success", "reboot",
            })
        details["frame_valid"] = valid
        if not valid:
            inspection.update(status="skipped", skipped_reason="invalid_screenshot" if moved else "not_moved",
                              actions=[], matches=[], matched_rule_id=None, matched_action=None)
            details["actions_count"] = 0
            first_blind = False
            if not priority_only:
                capture = details.get("capture_details") or {}
                host_bytes = capture.get("png_host_bytes")
                empty = (result.get("frame_valid") is False and moved and capture.get("png_guest_bytes") in (None, 0)
                         and (host_bytes == 0 or (host_bytes is None and details.get("now_size") == 0 and (
                             capture.get("final_reason") == "png_empty" or details.get("reason_code") == "invalid_frame"
                         ))))
                if not empty or previous_connection is not connection:
                    node.blind_empty_since, node.blind_empty_streak = None, 0
                if empty:
                    node.blind_empty_since = node.blind_empty_since or now
                    node.blind_empty_streak += 1
                first_blind = node.inspection_failures == 2
                node.inspection_failures = min(3, node.inspection_failures + 1)
            details["inspection_failures"] = node.inspection_failures
            if first_blind:
                self._emit_node_operational_event(
                    node, action="inspection_unavailable", severity="warning", message="画面采集失效，卡死检测不可用",
                    payload={**details, "host_memory": self.admission.memory_pressure_cores().get(node.core_id)},
                )
            self._advance_script_priority_inspect(node, now, "skipped")
            self._record_detection_event(node=node, screenshot_name=screenshot_name,
                                         previous_screenshot_name=previous_screenshot_name, result="skipped",
                                         inspection=inspection, warning_before=warning_before)
            if first_blind or not defer_snapshot:
                self._save_runtime_snapshot()
            return moved

        recovered = node.inspection_failures >= 3
        node.inspection_failures = node.blind_empty_streak = 0
        node.blind_empty_since = None
        node.last_valid_inspection_at = now
        node.screenshot_now = screenshot_name
        self.metrics.record_screenshot(node.key, screenshot_name)
        if recovered:
            self._emit_node_operational_event(node, action="inspection_recovered", message="画面采集恢复，卡死检测可用")
        trial = self._blind_recovery_locks.get(node.core_id)
        if trial and trial[0] is node and node.last_reboot_time != trial[1]:
            self._blind_recovery_locks.pop(node.core_id)
        baseline_only = stale or previous_screenshot_name is None or skipped in {
            "baseline_unavailable", "missing_previous_screenshot", "invalid_screenshot",
        }
        if stale:
            node.screenshot_warn = 0
        if baseline_only:
            inspection.update(status="skipped", actions=[], matches=[], matched_rule_id=None, matched_action=None,
                              skipped_reason=skipped or "missing_previous_screenshot")
            details["actions_count"] = 0
        actions = [] if baseline_only else [action for action in result.get("actions", []) if isinstance(action, dict)]
        warning_action_seen = False
        executable_action_seen = False
        if not baseline_only:
            if priority_only:
                quit_actions = [action for action in actions if action.get("type") == "quit_success"]
                if len(quit_actions) != len(actions) or (
                    not quit_actions and inspection.get("matched_action") not in {None, "ignore"}
                ):
                    details["priority_inspect_suppressed_action"] = inspection.get("matched_action")
                    details["priority_inspect_suppressed_rule_id"] = inspection.get("matched_rule_id")
                    inspection.update(
                        status="no_match",
                        actions=[],
                        matched_rule_id=None,
                        matched_action=None,
                    )
                    details["actions_count"] = 0
                actions = quit_actions
            if not priority_only and node.screenshot_warn is None:
                node.screenshot_warn = 0
            for action in actions:
                if action.get("type") == "warn":
                    warning_action_seen = True
                else:
                    executable_action_seen = True
                self._apply_detection_result(node, action)
            if not priority_only and node.screenshot_warn is not None and node.screenshot_warn >= 1:
                node.screenshot_warn -= 1

        detection_result = self._classify_detection_event(
            inspection=inspection,
            actions=actions,
            warning_action_seen=warning_action_seen,
            executable_action_seen=executable_action_seen,
        )
        if not baseline_only and not priority_only and node.screenshot_warn is not None and node.screenshot_warn >= 2:
            node.screenshot_warn = 0
            node.need_reboot = True
            detection_result = "threshold_reboot"
        self._advance_script_priority_inspect(node, now, detection_result)
        publish_event = moved and detection_result in {"quit_success", "reboot", "threshold_reboot"}
        if publish_event:
            if detection_result in {"reboot", "threshold_reboot"}:
                reason = "detection_reboot" if detection_result == "reboot" else detection_result
                node.detection_reboot_trigger = (reason, inspection.get("matched_rule_id"))
        if moved and node.need_reboot is not True:
            node.screenshot_before = node.screenshot_now
        node.last_screen_time = now
        self._clear_screenshot_retry(node.key)
        if (defer_snapshot and (recovered or node.screenshot_warn != warning_before
                or (node.need_quit, node.need_reboot, node.need_click) != actions_before)):
            self._save_runtime_snapshot()
        if publish_event:
            captured_at = result.get("captured_at") if isinstance(result.get("captured_at"), str) else None
            category = "completed" if detection_result == "quit_success" else "abnormal"
            await asyncio.gather(
                self._publish_detection_preview(node, screenshot_name, captured_at=captured_at, inspection=inspection),
                self._capture_script_trace(node, category=category, reason=detection_result,
                    rule_id=inspection.get("matched_rule_id"), screenshot_name=screenshot_name,
                    captured_at=captured_at, timeout_seconds=4.0),
                return_exceptions=True,
            )
        self._record_detection_event(
            node=node,
            screenshot_name=screenshot_name,
            previous_screenshot_name=previous_screenshot_name,
            result=detection_result,
            inspection=inspection,
            warning_before=warning_before,
        )
        if not defer_snapshot:
            self._save_runtime_snapshot()
        return moved

    def _advance_script_priority_inspect(
        self, node: EmulatorNode, now: datetime, detection_result: str | None,
    ) -> None:
        window = self._script_priority_window_for(node, now=now)
        if window is None:
            return
        if detection_result == "quit_success" or node.need_quit or node.need_quit_detected_at is not None or node.need_reboot:
            self._script_priority_inspect.pop(node.key, None)
            return
        window.attempts += 1
        window.next_due_at = now + timedelta(seconds=window.interval_seconds)

    def _apply_detection_result(self, node: EmulatorNode, action: dict[str, Any]) -> None:
        action_type = action.get("type")
        if action_type == "quit_success":
            node.need_quit = True
            if node.need_quit_detected_at is None:
                node.need_quit_detected_at = datetime.now()
        elif action_type == "reboot":
            node.need_reboot = True
            node.health_status = "critical"
        elif action_type == "click":
            point = action.get("point")
            if isinstance(point, list) and len(point) == 2:
                node.need_click = [int(point[0]), int(point[1])]
        elif action_type == "warn":
            node.screenshot_warn = (node.screenshot_warn or 0) + int(action.get("amount") or 1)

    def _normalize_inspection_result(
        self,
        command_result: dict[str, Any],
        moved: bool,
        previous_screenshot_name: str | None,
    ) -> dict[str, Any]:
        raw = command_result.get("inspection")
        if isinstance(raw, dict):
            inspection = dict(raw)
        else:
            inspection = {}
        actions = [action for action in command_result.get("actions", []) if isinstance(action, dict)]
        if not inspection:
            first_action = actions[0] if actions else {}
            if not moved or previous_screenshot_name is None:
                status = "skipped"
                skipped_reason = "not_moved" if not moved else "missing_previous_screenshot"
            else:
                status = "matched" if actions else "no_match"
                skipped_reason = None
            inspection = {
                "status": status,
                "actions": actions,
                "matches": [],
                "matched_rule_id": first_action.get("rule_id"),
                "matched_action": first_action.get("type"),
                "skipped_reason": skipped_reason,
                "details": {},
            }
        inspection.setdefault("actions", actions)
        inspection.setdefault("matches", [])
        inspection.setdefault("matched_rule_id", None)
        inspection.setdefault("matched_action", None)
        inspection.setdefault("skipped_reason", None)
        inspection.setdefault("details", {})
        if inspection.get("status") is None:
            inspection["status"] = "matched" if inspection.get("matched_rule_id") else "no_match"
        if inspection["status"] == "skipped" and not inspection.get("skipped_reason"):
            inspection["skipped_reason"] = "not_moved" if not moved else "missing_previous_screenshot"
        details = inspection.get("details")
        if isinstance(details, dict):
            details = dict(details)
        if not isinstance(details, dict):
            details = {"raw_details": details}
        details.update(
            {
                "moved_to_host": moved,
                "previous_screenshot_name": previous_screenshot_name,
                "captured_at": command_result.get("captured_at"),
                "actions_count": len(actions),
            }
        )
        inspection["details"] = details
        return inspection

    def _classify_detection_event(
        self,
        *,
        inspection: dict[str, Any],
        actions: list[dict[str, Any]],
        warning_action_seen: bool,
        executable_action_seen: bool,
    ) -> str:
        if inspection.get("status") == "skipped":
            return "skipped"
        action_types = {str(action.get("type")) for action in actions}
        if "reboot" in action_types:
            return "reboot"
        if "quit_success" in action_types:
            return "quit_success"
        if "click" in action_types:
            return "click"
        if warning_action_seen:
            return "warned"
        matched_action = inspection.get("matched_action")
        if matched_action == "ignore":
            return "ignored"
        if matched_action == "warn":
            return "warned"
        if executable_action_seen:
            return "matched"
        if inspection.get("status") == "matched":
            return "ignored" if matched_action == "ignore" else "no_match"
        return "no_match"

    def _record_detection_event(
        self,
        *,
        node: EmulatorNode,
        screenshot_name: str,
        previous_screenshot_name: str | None,
        result: str,
        inspection: dict[str, Any],
        warning_before: int | None,
    ) -> None:
        details = dict(inspection.get("details") if isinstance(inspection.get("details"), dict) else {})
        details["matches"] = inspection.get("matches") if isinstance(inspection.get("matches"), list) else []
        details["inspection_status"] = inspection.get("status")
        actor_state = self._actor_for(node.key).snapshot()
        details["run_context"] = {
            **self._node_event_payload(node, source="detection", reason="screenshot_inspect"),
            "state": actor_state.get("state"),
            "current_action": actor_state.get("current_action"),
        }
        when = datetime.now()
        matched_rule_id = inspection.get("matched_rule_id")
        self.metrics.record_detection_event(
            core_id=node.core_id,
            node_id=node.node_id,
            node_key=node.key,
            screenshot_name=screenshot_name,
            previous_screenshot_name=previous_screenshot_name,
            result=result,
            matched_rule_id=matched_rule_id,
            matched_action=inspection.get("matched_action"),
            warning_before=int(warning_before or 0),
            warning_after=int(node.screenshot_warn or 0),
            need_quit=bool(node.need_quit),
            need_reboot=bool(node.need_reboot),
            need_click=list(node.need_click) if node.need_click is not None else None,
            skipped_reason=inspection.get("skipped_reason"),
            details=details,
            when=when,
        )
        if result in BURST_DETECTION_RESULTS and node.key not in self.node_tombstones:
            self._recent_burst_events.append((when, node.core_id, node.key, str(matched_rule_id or result), result))
            self._prune_burst_events(when - BURST_WINDOW)

    async def _publish_detection_preview(
        self,
        node: EmulatorNode,
        screenshot_name: str,
        *,
        captured_at: str | None,
        inspection: dict[str, Any],
    ) -> None:
        details = inspection.get("details")
        if not isinstance(details, dict):
            details = {}
            inspection["details"] = details
        publish = getattr(self.commands, "publish_screenshot_preview", None)
        if publish is None:
            details["preview_publish"] = {"uploaded": False, "skipped": "unsupported_command_api"}
            return
        try:
            result = await publish(
                node.index,
                screenshot_name,
                quality=int(getattr(self.config.console, "preview_jpeg_quality", 80)),
                captured_at=captured_at,
                core_id=node.core_id,
                compression_mode=str(getattr(self.config.console, "preview_compression_mode", "core")),
                event_preview=True,
            )
        except Exception as error:
            details["preview_publish"] = {"uploaded": False, "error": str(error)}
            return
        if isinstance(result, dict):
            details["preview_publish"] = {
                "uploaded": bool(result.get("uploaded")),
                "screenshot_name": result.get("screenshot_name"),
                "captured_at": result.get("captured_at") or captured_at,
                "compression_mode": result.get("compression_mode"),
                "event_preview": bool(result.get("event_preview", True)),
                "error": result.get("error"),
            }
        else:
            details["preview_publish"] = {"uploaded": False, "error": "invalid publish result"}

    async def _capture_script_signal_preview(self, node: EmulatorNode) -> dict[str, Any]:
        screenshot_name = f"script_event_{node.index}_{int(time.time() * 1000)}"
        capture_preview = getattr(self.commands, "capture_preview", None)
        async with asyncio.timeout(3.0):
            if capture_preview is not None:
                result = await capture_preview(
                    node.index,
                    quality=int(getattr(self.config.console, "preview_jpeg_quality", 80)),
                    screenshot_name=screenshot_name,
                    core_id=node.core_id,
                    compression_mode=str(getattr(self.config.console, "preview_compression_mode", "core")),
                    timeout_seconds=3,
                    event_preview=True,
                )
                if isinstance(result, dict):
                    uploaded = bool(result.get("uploaded"))
                    captured_at = result.get("captured_at") if isinstance(result.get("captured_at"), str) else None
                    final_name = (
                        result.get("screenshot_name")
                        if isinstance(result.get("screenshot_name"), str) and result.get("screenshot_name")
                        else screenshot_name
                    )
                    error_text = str(result.get("error") or "")[:200]
                    return {
                        "screenshot_name": final_name,
                        **({"screenshot_captured_at": captured_at} if captured_at else {}),
                        "preview_uploaded": uploaded,
                        **({"preview_publish_error": error_text} if not uploaded and error_text else {}),
                    }
                return {"screenshot_name": screenshot_name, "preview_uploaded": False}
            await self.commands.screencap_to_shared_pictures(
                node.index, screenshot_name, core_id=node.core_id,
            )
            moved = await self.commands.move_shared_screenshot_to_temp(screenshot_name, core_id=node.core_id)
            if moved:
                captured_at = datetime.now().isoformat()
                inspection: dict[str, Any] = {"details": {}}
                await self._publish_detection_preview(
                    node, screenshot_name, captured_at=captured_at, inspection=inspection,
                )
                publish = inspection.get("details", {}).get("preview_publish")
                if isinstance(publish, dict):
                    uploaded = bool(publish.get("uploaded"))
                    pub_at = publish.get("captured_at") if isinstance(publish.get("captured_at"), str) else captured_at
                    pub_error = str(publish.get("error") or "")[:200]
                    return {
                        "screenshot_name": str(publish.get("screenshot_name") or screenshot_name),
                        **({"screenshot_captured_at": pub_at} if pub_at else {}),
                        "preview_uploaded": uploaded,
                        **({"preview_publish_error": pub_error} if not uploaded and pub_error else {}),
                    }
            return {"screenshot_name": screenshot_name, "preview_uploaded": False}

    def _create_actor(self, node: EmulatorNode) -> NodeActor:
        return NodeActor(
            node=node,
            commands=self.commands,
            metrics=self.metrics,
            runtime=self.runtime,
            screenshot_handler=self._screenshot_for_actor,
            hard_stop_in_progress=self._hard_stop_in_progress,
            config_generation=lambda: self._config_generation,
            stability_event_recorder=self._record_stability_event,
            core_available=self._core_available,
            admission=self.admission,
            memory_run_context_recorder=self._record_memory_run_context,
        )

    def _record_memory_run_context(self, node: EmulatorNode, outcome: str, plan_id: str | None) -> None:
        context = node.runtime_metric_context()
        self._recent_memory_run_contexts[node.key] = {
            "outcome": outcome if outcome in {"clean_success", "timeout", "reboot", "manual"} else "unknown",
            "plan_id": plan_id or (context.get("plan_id") if context else None),
            "recorded_at": time.monotonic(),
        }

    def record_core_memory_run(self, core_id: str, payload: dict[str, Any]) -> bool:
        if (not isinstance(payload, dict) or type(payload.get("node_id")) is not int or payload["node_id"] < 0
                or type(payload.get("log_mtime_ns")) is not int):
            return False
        key = node_key(core_id, payload["node_id"])
        now = time.monotonic()
        context = self._recent_memory_run_contexts.get(key)
        if context is not None and now - context["recorded_at"] > 120:
            self._recent_memory_run_contexts.pop(key, None)
            context = None
        node = self.nodes.get(key)
        if context is None and node is not None and node.status:
            actor = self.actors.get(key)
            event = actor._current_event if actor is not None else None
            event_payload = event.payload if event is not None else {}
            context = {
                "outcome": "timeout" if event_payload.get("reason") == "timeout" else
                           "manual" if event_payload.get("event_source") == "manual" else
                           "reboot" if actor is not None and actor.state.value == "rebooting" else "unknown",
                "plan_id": (node.runtime_metric_context() or {}).get("plan_id"),
                "recorded_at": now,
            }
        record = {
            **payload,
            "core_id": core_id,
            "outcome": context["outcome"] if context else "unknown",
            "plan_id": context["plan_id"] if context else None,
        }
        return self.metrics.record_vm_memory_run(record)

    def _actor_for(self, index: str) -> NodeActor:
        try:
            return self.actors[index]
        except KeyError as exc:
            raise KeyError(f"unknown emulator index: {index}") from exc

    async def _ask_actor_if_current(
        self,
        node: EmulatorNode,
        event_type: NodeEventType,
        *,
        expected_state_version: int | None,
        before_ask: Callable[[], None] | None = None,
        decision_lock_held: bool = False,
        **payload: Any,
    ) -> NodeActionResult | None:
        actor = self._actor_for(node.key)
        if self.is_maintenance_target(node.key):
            return None
        if event_type == NodeEventType.UNEXPECTED_RUNNING and self.admission.is_intercepted(node.key):
            return None
        if event_type in (NodeEventType.UNEXPECTED_STOPPED, NodeEventType.REBOOT_REQUESTED):
            if blocked := self.admission.launch_block(node.key):
                return NodeActionResult(False, event_type, node.index, actor.state, deferred=blocked)
        if event_type in (
            NodeEventType.UNEXPECTED_STOPPED, NodeEventType.REBOOT_REQUESTED,
            NodeEventType.QUIT_REQUESTED, NodeEventType.TIMEOUT_REACHED,
        ):
            previous_check = payload.get("can_dispatch")

            payload["can_dispatch"] = lambda: not self.is_maintenance_target(node.key) and (
                previous_check is None or previous_check())
        if expected_state_version is None:
            if before_ask is not None:
                before_ask()
            return await actor.ask(event_type, **payload)

        if decision_lock_held:
            if actor.state_version != expected_state_version:
                return None
            if before_ask is not None:
                before_ask()
            return await actor.ask(
                event_type, expected_state_version=expected_state_version, **payload,
            )

        decision_lock = self._node_decision_locks.setdefault(node.key, asyncio.Lock())
        async with decision_lock:
            if actor.state_version != expected_state_version:
                return None
            if before_ask is not None:
                before_ask()
            return await actor.ask(
                event_type,
                expected_state_version=expected_state_version,
                **payload,
            )

    def runtime_fingerprint(self) -> str:
        cached = self._runtime_fingerprint_cache
        if cached is not None and cached[0] is self.config and cached[1] == self._config_generation:
            return cached[2]
        payload = {
            "nodes": [
                {
                    "key": key,
                    "plan_id": config.plan_id,
                    "automation_enabled": config.automation_enabled,
                    "runtime_windows": [
                        {
                            "start_hour": window.start_hour,
                            "start_minute": window.start_minute,
                            "end_hour": window.end_hour,
                            "end_minute": window.end_minute,
                            "date": window.date,
                        }
                        for window in (config.runtime_windows or ())
                    ],
                }
                for key in self.config.node_keys
                if (config := self.node_configs.get(key)) is not None
            ],
            "scheduler": {
                "modes": {
                    mode_id: {
                        "repeat_last_cycle": mode.repeat_last_cycle,
                        "sequence": [
                            {
                                "cycle": step.cycle,
                                "priority": step.priority,
                                "require_success": step.require_success,
                                "death_minutes": step.death_minutes,
                                "active_tasks": self._active_tasks_payload(step.active_tasks),
                            }
                            for step in mode.sequence
                        ],
                    }
                    for mode_id, mode in sorted(self.scheduler.modes.items())
                },
                "plans": [
                    {
                        "id": plan.id,
                        "schedule": [
                            {"start": window.start, "end": window.end, "mode_id": window.mode_id}
                            for window in plan.schedule
                        ],
                    }
                    for plan in self.scheduler.plans
                ],
            },
            "runtime": {
                "max_running_nodes": self.runtime.max_running_nodes,
                "max_total_running_nodes": self.runtime.effective_max_total_running_nodes,
                "cooldown_minutes": self.runtime.cooldown_minutes,
            },
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        self._runtime_fingerprint_cache = (self.config, self._config_generation, fingerprint)
        return fingerprint

    def build_runtime_snapshot(self, status: str | None = None) -> TaskCenterRuntimeSnapshot:
        return TaskCenterRuntimeSnapshot(
            fingerprint=self.runtime_fingerprint(),
            status=status or self.lifecycle_state,
            current_window_keys=self.current_window_keys,
            window_occurrences=self._window_occurrences(self.current_windows),
            group_current_times=dict(self.group_current_times),
            window_node_attempts={
                window_key: dict(attempts)
                for window_key, attempts in self.window_node_attempts.items()
            },
            window_node_next_cycles={
                window_key: dict(cycles)
                for window_key, cycles in self.window_node_next_cycles.items()
            },
            window_node_retry_positions={
                window_key: dict(positions)
                for window_key, positions in self.window_node_retry_positions.items()
            },
            window_node_success_cycles={
                window_key: {node_key: set(cycles) for node_key, cycles in nodes.items()}
                for window_key, nodes in self.window_node_success_cycles.items()
            },
            window_node_completed={
                window_key: set(node_keys)
                for window_key, node_keys in self.window_node_completed.items()
            },
            retry_sequence=self.retry_sequence,
            current_times=self.current_times,
            launch_queue=list(self.launch_queue),
            nodes={key: self._serializable_node_state(node) for key, node in self.nodes.items()},
            saved_at=datetime.now(),
            pending_window_exit_stops=set(self._pending_window_exit_stops),
            window_metric_recovery_blocked=set(self._window_metric_recovery_blocked),
        )

    def _save_runtime_snapshot(
        self,
        status: str | None = None,
        *,
        required: bool = False,
        sync: bool = False,
    ) -> bool:
        snapshot = None
        try:
            snapshot = self.build_runtime_snapshot(status or self.lifecycle_state)
            if not required and not sync:
                save_async = getattr(self.runtime_store, "save_async", None)
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    if callable(save_async):
                        saved_at = snapshot.saved_at
                        def saved() -> None:
                            self._last_runtime_snapshot_saved_at = saved_at

                        def failed(error: Exception) -> None:
                            self._runtime_snapshot_save_error_count += 1
                            now = datetime.now()
                            if (self._last_runtime_snapshot_save_error_at is None
                                    or now - self._last_runtime_snapshot_save_error_at >= timedelta(minutes=1)):
                                self._last_runtime_snapshot_save_error_at = now
                                log.warning(
                                    "task center runtime snapshot save failed "
                                    f"count={self._runtime_snapshot_save_error_count} "
                                    f"status={status or self.lifecycle_state} error={error}"
                                )

                        submitted = bool(save_async(snapshot, on_success=saved, on_error=failed))
                        if submitted:
                            self._last_runtime_snapshot_saved_at = snapshot.saved_at
                        return submitted
            self.runtime_store.save(snapshot)
        except Exception as error:
            self._runtime_snapshot_save_error_count += 1
            now = datetime.now()
            if (
                self._last_runtime_snapshot_save_error_at is None
                or now - self._last_runtime_snapshot_save_error_at >= timedelta(minutes=1)
            ):
                self._last_runtime_snapshot_save_error_at = now
                log.warning(
                    "task center runtime snapshot save failed "
                    f"count={self._runtime_snapshot_save_error_count} "
                    f"status={status or self.lifecycle_state} error={error}"
                )
            if required:
                raise
            return False
        self._last_runtime_snapshot_saved_at = snapshot.saved_at
        return True

    def _save_runtime_snapshot_if_due(self) -> None:
        interval = max(self.runtime.loop_interval_seconds, self.runtime.screenshot_interval_seconds)
        if (
            self._last_runtime_snapshot_saved_at is None
            or datetime.now() - self._last_runtime_snapshot_saved_at >= timedelta(seconds=interval)
        ):
            self._save_runtime_snapshot()

    def _restore_runtime_snapshot(self) -> None:
        try:
            snapshot = self.runtime_store.load(self.runtime_fingerprint())
        except Exception as error:
            log.warning(f"task center runtime snapshot load failed: {error}")
            snapshot = None
        if snapshot is None:
            self.resume_available = False
            self.restored_snapshot_status = None
            return
        self._last_runtime_snapshot_saved_at = snapshot.saved_at
        restored_tombstones = self._restore_snapshot_tombstones(snapshot)
        if not snapshot.fingerprint_matched:
            self._reset_runtime_tracking()
            self.lifecycle_state = "paused" if snapshot.status == "paused" else "stopped"
            self.restored_snapshot_status = "paused" if snapshot.status == "paused" else None
            self.resume_available = snapshot.status == "paused"
            self.resume_loaded_at = snapshot.saved_at if self.resume_available else None
            self._save_runtime_snapshot()
            return
        if snapshot.status not in {"paused", "running"}:
            if restored_tombstones:
                self.lifecycle_state = "stopped"
                self.resume_available = False
                self.restored_snapshot_status = None
                return
            self._clear_stale_runtime_snapshot(f"status {snapshot.status}")
            self.resume_available = False
            self.restored_snapshot_status = None
            return
        old_ids = {(item.window_key, item.occurrence_date) for item in snapshot.window_occurrences}
        retained_windows = tuple(window for window in self.get_active_windows() if window.identity in old_ids)
        self.restored_snapshot_status = snapshot.status
        retained_keys = {window.key for window in retained_windows}
        self.group_current_times = {
            window.plan_config.id: snapshot.group_current_times.get(window.plan_config.id, 0)
            for window in retained_windows
        }
        self.window_node_attempts = {key: snapshot.window_node_attempts.get(key, {}) for key in retained_keys}
        self.window_node_next_cycles = {key: snapshot.window_node_next_cycles.get(key, {}) for key in retained_keys}
        self.window_node_retry_positions = {
            key: snapshot.window_node_retry_positions.get(key, {}) for key in retained_keys
        }
        self.window_node_success_cycles = {
            key: snapshot.window_node_success_cycles.get(key, {}) for key in retained_keys
        }
        self.window_node_completed = {key: snapshot.window_node_completed.get(key, set()) for key in retained_keys}
        self.retry_sequence = snapshot.retry_sequence
        self.current_times = snapshot.current_times
        self._pending_window_exit_stops = snapshot.pending_window_exit_stops & set(self.indexes)
        self._window_metric_recovery_blocked = snapshot.window_metric_recovery_blocked & retained_keys
        for key, state in snapshot.nodes.items():
            node = self.nodes.get(key)
            if node is not None and key not in self.node_tombstones:
                node.update_state(**self._parse_node_state(state))
        changed = self._set_active_windows(retained_windows, previous=snapshot.window_occurrences)
        self._repair_dangling_window_attempts()
        self._repair_missing_running_plan_contexts()
        self.rebuild_launch_queue(retained_windows)
        self.lifecycle_state = "paused"
        self.resume_available = True
        self.resume_loaded_at = snapshot.saved_at
        if changed:
            self._save_runtime_snapshot(snapshot.status)

    @staticmethod
    def _window_occurrences(active_windows: tuple[ActiveWindow, ...]) -> tuple[RuntimeWindowOccurrence, ...]:
        return tuple(
            RuntimeWindowOccurrence(
                occurrence_date=window.occurrence_date,
                plan_id=window.plan_config.id,
                mode_id=window.mode.id,
                window_key=window.key,
                window_start=window.window.start,
                window_end=window.window.end,
            )
            for window in active_windows
        )

    def _clear_stale_runtime_snapshot(self, reason: str) -> None:
        try:
            self.runtime_store.clear()
        except Exception as error:
            log.warning(f"stale task center runtime snapshot clear failed: {reason}; error={error}")
            return
        log.warning(f"stale task center runtime snapshot cleared: {reason}")

    def _restore_snapshot_tombstones(self, snapshot: TaskCenterRuntimeSnapshot) -> bool:
        restored = False
        for key, state in snapshot.nodes.items():
            if not state.get("config_tombstone"):
                continue
            try:
                identity = NodeKey.parse(key)
            except (TypeError, ValueError) as error:
                log.warning(f"invalid node tombstone ignored during restore: {key} {error}")
                continue
            node = self.nodes.get(key)
            if node is None:
                node = EmulatorNode(core_id=identity.core_id, index=identity.node_id)
                self.nodes[key] = node
                self.actors[key] = self._create_actor(node)
            node.update_state(**self._parse_node_state(state))
            self.node_tombstones[key] = NodeTombstone(
                key=key,
                requires_quit=bool(state.get("config_tombstone_requires_quit", node.status)),
            )
            self._script_priority_inspect.pop(key, None)
            restored = True
        if restored:
            self.indexes = tuple(key for key in self.indexes if key not in self.node_tombstones)
        return restored

    def _reset_runtime_tracking(self) -> None:
        self._script_priority_inspect.clear()
        for node in self.nodes.values():
            node.reset_core_auto_reboot_backoff()
        self._pending_window_exit_stops.clear()
        self._screenshot_retry_after.clear()
        self._boot_relogin_guard.clear()
        self._blind_recovery_locks.clear()
        self._inspection_connections.clear()
        self._screenshot_retry_connections.clear()
        self._timeout_quit_retry_after.clear()
        self._window_metric_recovery_blocked.clear()
        self._resume_memory_state_unpersisted = False
        for key in self.window_node_next_cycles.keys() | set(self.current_window_keys):
            self._window_progress_generation[key] = self._window_progress_generation.get(key, 0) + 1
        self.current_window = None
        self.current_windows = ()
        self.current_window_keys = ()
        self.group_current_times = {plan.id: 0 for plan in self.scheduler.plans}
        self.window_node_attempts = {}
        self.window_node_next_cycles = {}
        self.window_node_retry_positions = {}
        self.window_node_success_cycles = {}
        self.window_node_completed = {}
        self.retry_sequence = 0
        self.current_times = 0
        self.launch_queue = []
        self.resume_available = False
        self.resume_loaded_at = None
        self._last_runtime_snapshot_saved_at = None

    def _serializable_node_state(self, node: EmulatorNode) -> dict[str, Any]:
        data = node.to_dict()
        data.pop("runtime_windows", None)
        tombstone = self.node_tombstones.get(node.key)
        data["config_tombstone"] = tombstone is not None
        if tombstone is not None:
            data["config_tombstone_requires_quit"] = tombstone.requires_quit
        return data

    def _parse_node_state(self, state: dict[str, Any]) -> dict[str, Any]:
        parsed = dict(state)
        parsed.setdefault("run_window_key", None)
        parsed.setdefault("run_occurrence_date", None)
        parsed.setdefault("relaunch_count", 0)
        parsed.setdefault("accumulated_run_seconds", 0.0)
        parsed.setdefault("inspection_failures", 0)
        parsed.setdefault("blind_empty_streak", 0)
        parsed.setdefault("blind_recovery_attempted", False)
        parsed.setdefault("core_auto_reboot_count", 0)
        parsed.setdefault("core_auto_reboot_run_identity", None)
        parsed.setdefault("core_auto_reboot_last_at", None)
        parsed.setdefault("core_auto_reboot_fused", False)
        parsed.setdefault("core_auto_reboot_fuse_count", 0)
        parsed.setdefault("core_auto_reboot_backoff_until", None)
        parsed.pop("config_tombstone", None)
        parsed.pop("config_tombstone_requires_quit", None)
        for key in (
            "last_inspection_attempt_at", "last_valid_inspection_at", "blind_empty_since",
            "death_time", "last_screen_time", "last_end_time", "last_reboot_time",
            "run_action_epoch_started_at", "need_quit_detected_at",
            "relaunch_backoff_until", "initial_death_time", "core_auto_reboot_last_at",
            "core_auto_reboot_backoff_until",
        ):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                parsed[key] = datetime.fromisoformat(value)
            elif value in ("", None):
                parsed[key] = None if key != "last_end_time" else datetime(1970, 1, 1)
        return parsed

    def request_replan(self, reason: str) -> None:
        self.last_replan_reason = reason
        self.last_replan_time = datetime.now()
        self.replan_event.set()
        self.rebuild_launch_queue(self.current_windows)

    async def reconcile_now(self, reason: str) -> None:
        self.require_no_maintenance()
        self.request_replan(reason)
        await self.reconcile_emulator_status_once(refresh_windows=True)
        self.rebuild_launch_queue(self.current_windows)
        self._save_runtime_snapshot()
        if (
            self._task_is_running(self.worker_task)
            and self.launch_queue
            and sum(node.status for node in self.nodes.values()) < self.runtime.max_running_nodes
        ):
            self.replan_event.set()

    async def reconcile_emulator_status_forever(self, *, generation: int | None = None) -> None:
        generation = self._lifecycle_generation if generation is None else generation
        interval = max(self.runtime.loop_interval_seconds, self.runtime.screenshot_interval_seconds)
        while self._lifecycle_generation_is_active(generation):
            progress = self._reconciler_progress
            if progress is not None:
                progress.advance(budget=180, detail="sampling running nodes")
            try:
                await self.reconcile_emulator_status_once(refresh_windows=True)
                self._save_runtime_snapshot_if_due()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.bind(subsystem="reconciler").opt(exception=error).warning("reconcile emulator status loop failed")
            if progress is not None:
                progress.advance(wait=interval, detail="waiting for next reconcile round")
            await asyncio.sleep(interval)

    async def reconcile_emulator_status_once(
        self, *, refresh_windows: bool = False, policy_only: bool = False
    ) -> None:
        if self._hard_stop_in_progress() or self._window_entry_reset_in_progress:
            return
        lifecycle_generation = self._lifecycle_generation
        await self.reconcile_node_tombstones()
        decision_versions = {
            key: actor.state_version
            for key, actor in self.actors.items()
        }
        running_by_core = None if policy_only else await self._running_indexes_by_core()
        now = datetime.now()
        mass_drop_nodes = await self._detect_mass_drop_cores(running_by_core, now) if running_by_core is not None else None
        for node in list(self.nodes.values()):
            if self._reconciler_progress is not None and asyncio.current_task() is self.reconciler_task:
                self._reconciler_progress.advance(budget=120, detail="reconciling node status")
            if (
                self._hard_stop_in_progress() or self._window_entry_reset_in_progress
                or lifecycle_generation != self._lifecycle_generation
            ):
                return
            if node.key in self.node_tombstones:
                continue
            try:
                if not self._core_available(node.core_id):
                    continue
                expected_state_version = decision_versions.get(node.key)
                if expected_state_version is None:
                    continue
                active_windows = self.get_active_windows() if refresh_windows or node.run_window_key else self.current_windows
                active_window = self._active_window_for_node(node.key, active_windows)
                progress_window = (
                    active_window
                    if active_window is not None and any(
                        window.key == active_window.key and window.occurrence_date == active_window.occurrence_date
                        for window in self.current_windows
                    )
                    else None
                )
                await self._evaluate_node_status(
                    node,
                    active_window,
                    progress_window=progress_window,
                    expected_state_version=expected_state_version,
                    running_by_core=running_by_core,
                    sampled_at=now,
                    mass_drop_nodes=mass_drop_nodes,
                    policy_only=policy_only,
                    refresh_windows=refresh_windows,
                )
            except Exception as error:
                log.bind(subsystem="reconciler", core_id=node.core_id, node_id=node.node_id).opt(
                    exception=error,
                ).warning("node reconciliation failed")
                continue

    def rebuild_launch_queue(self, active_windows: tuple[ActiveWindow, ...] | None) -> list[str]:
        if not active_windows:
            self.launch_queue = []
            return self.launch_queue
        candidates: list[LaunchCandidate] = []
        now = datetime.now()
        for active_window in active_windows:
            for key in self._node_keys_for_plan(active_window.plan_config.id):
                node = self.nodes.get(key)
                if (node is None or node.status or not self._core_available(node.core_id)
                        or self.admission.launch_block(node.key)):
                    continue
                plan = self._resolve_run_plan(node, active_window.mode, active_window, now)
                if plan is None:
                    continue
                candidates.append(LaunchCandidate(node=node, active_window=active_window, plan=plan))
        index_order = {index: position for position, index in enumerate(self.indexes)}
        candidates.sort(key=lambda item: self._candidate_sort_key(item, index_order, now=now))
        self.launch_queue = [item.node.key for item in candidates]
        return self.launch_queue

    def get_scheduler_state(self) -> dict[str, Any]:
        visible_nodes = [
            self.nodes[key]
            for key in self.indexes
            if key in self.nodes and key not in self.node_tombstones
        ]
        return {
            "lifecycle_state": self.lifecycle_state,
            "resume_available": self.resume_available,
            "resume_loaded_at": self.resume_loaded_at.isoformat() if self.resume_loaded_at else None,
            "current_times": self.current_times,
            "current_times_by_group": dict(self.group_current_times),
            "current_times_by_plan": dict(self.group_current_times),
            "current_window": self.current_window.window.mode_id if self.current_window else None,
            "current_windows": [
                {
                    "group_id": window.plan_config.id,
                    "group_name": window.plan_config.name,
                    "plan_id": window.plan_config.id,
                    "plan_name": window.plan_config.name,
                    "start": window.window.start,
                    "end": window.window.end,
                    "mode": window.window.mode_id,
                    "mode_id": window.window.mode_id,
                    "mode_name": window.mode.name or window.mode.id,
                }
                for window in self.current_windows
            ],
            "launch_queue": list(self.launch_queue),
            "launch_queue_indexes": [self.nodes[key].index for key in self.launch_queue if key in self.nodes],
            "running_indexes": [node.index for node in visible_nodes if node.status],
            "running_node_keys": [node.key for node in visible_nodes if node.status],
            "window_completed_indexes": {
                key: sorted(self.nodes[node_key].index for node_key in indexes if node_key in self.nodes)
                for key, indexes in self.window_node_completed.items()
            },
            "window_completed_node_keys": {
                key: sorted(indexes)
                for key, indexes in self.window_node_completed.items()
            },
            "actor_states": {
                key: self.actors[key].snapshot()["state"]
                for key in self.indexes
                if key in self.actors and key not in self.node_tombstones
            },
            "last_replan_reason": self.last_replan_reason,
            "last_replan_time": self.last_replan_time.isoformat() if self.last_replan_time else None,
        }

    def describe_node_action_impact(self, index: int, action: str, core_id: str = "default") -> dict[str, Any]:
        if action not in {"launch", "quit", "reboot"}:
            raise ValueError(f"unsupported node action: {action}")
        node = self._require_node(index, core_id)
        scheduler_running = self.lifecycle_state == "running" or (
            self.worker_task is not None and not self.worker_task.done()
        )
        active_windows = self.current_windows if scheduler_running else self.get_active_windows()
        active_window = self._active_window_for_node(node.key, active_windows)
        plan = self._resolve_run_plan(node, active_window.mode, active_window) if active_window else None
        warnings: list[dict[str, str]] = []
        reasons: list[str] = []
        likely_after_action = "manual_only"

        if not self._core_available(node.core_id):
            warnings.append({"level": "critical", "message": "核心离线，手动命令可能无法送达。"})
            reasons.append("核心离线")

        if not scheduler_running:
            reasons.append("任务中心未运行，不会自动反向处理这次手动动作。")
            likely_after_action = "manual_only"
        elif action == "quit":
            if plan is not None:
                likely_after_action = "may_be_relaunched"
                warnings.append({"level": "warning", "message": "节点仍符合当前调度计划，退出后可能被任务中心重新启动。"})
                reasons.append("节点在当前窗口内仍可运行")
            else:
                likely_after_action = "kept_stopped"
                reasons.append(self._node_block_reason(node, active_window))
        else:
            if active_window is None or not node.can_run_now():
                likely_after_action = "may_be_stopped"
                warnings.append({"level": "warning", "message": "节点不符合当前调度窗口或额外时间限制，启动后可能被任务中心退出。"})
                reasons.append(self._node_block_reason(node, active_window))
            else:
                likely_after_action = "kept_running"
                reasons.append("节点符合当前调度窗口，任务中心通常会保留运行状态。")

        config = self.node_configs.get(node.key)
        return {
            "action": action,
            "core_id": node.core_id,
            "node_id": node.node_id,
            "node_key": node.key,
            "task_center": {
                "running": scheduler_running,
                "state": self.lifecycle_state,
            },
            "node": {
                "running": bool(node.status),
                "automation_enabled": bool(config.automation_enabled) if config else False,
                "plan_id": config.plan_id if config else None,
                "core_online": self._core_available(node.core_id),
            },
            "active_windows": [self._active_window_to_dict(window) for window in active_windows],
            "active_window": self._active_window_to_dict(active_window) if active_window else None,
            "current_plan": self._current_plan_for_node(node),
            "candidate_plan": self._run_plan_to_dict(plan) if plan else None,
            "will_scheduler_reconsider": scheduler_running,
            "likely_after_action": likely_after_action,
            "warnings": warnings,
            "reasons": list(dict.fromkeys(reasons)),
        }

    def preview_scheduler(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now()
        scheduler_running = self.lifecycle_state == "running" or (
            self.worker_task is not None and not self.worker_task.done()
        )
        active_windows = self.current_windows if scheduler_running else self.get_active_windows(now)
        scenario = "current" if scheduler_running else "start_now"
        capacity_running_nodes = [node for node in self.nodes.values() if node.status]
        running_nodes = [
            self.nodes[key]
            for key in self.indexes
            if key in self.nodes
            and key not in self.node_tombstones
            and self.nodes[key].status
        ]
        candidates: list[LaunchCandidate] = []
        eligible_nodes: list[dict[str, Any]] = []
        blocked_nodes: list[dict[str, Any]] = []
        memory_pressure = self.admission.memory_pressure_cores()

        for active_window in active_windows:
            for key in self._node_keys_for_plan(active_window.plan_config.id):
                node = self.nodes.get(key)
                if node is None:
                    continue
                if node.status:
                    blocked_nodes.append(self._preview_blocked_node(node, active_window, "already_running", "节点已经在运行"))
                    continue
                if reason := self._boot_relogin_block_reason(key, now):
                    blocked_nodes.append(self._preview_blocked_node(node, active_window, reason, self._node_block_reason(node, active_window, now=now)))
                    continue
                if not self._core_available(node.core_id):
                    blocked_nodes.append(self._preview_blocked_node(node, active_window, "core_offline", "核心离线"))
                    continue
                if memory_pressure.get(node.core_id, {}).get("paused"):
                    blocked_nodes.append(self._preview_blocked_node(
                        node, active_window, "host_memory_low", "宿主机可用内存不足或采样过期",
                    ))
                    continue
                recovery = self._core_mass_drop_recovery.get(node.core_id)
                if recovery and now < recovery.next_launch_at:
                    phase = recovery.preview(now)
                    blocked = self._preview_blocked_node(
                        node, active_window, f"core_mass_drop_{phase['stage']}",
                        "核心集中掉线后冷静期" if phase["stage"] == "quiet" else "核心集中掉线后错峰启动",
                    )
                    blocked["mass_drop_recovery"] = phase
                    blocked_nodes.append(blocked)
                    continue
                until = node.core_auto_reboot_backoff_until
                if until is not None and until > now:
                    blocked_nodes.append(self._preview_blocked_node(
                        node, active_window, "auto_reboot_backoff", self._node_block_reason(node, active_window, now=now),
                    ))
                    continue
                plan = self._resolve_run_plan(node, active_window.mode, active_window, now)
                if plan is None:
                    blocked_nodes.append(self._preview_blocked_node(node, active_window, "not_eligible", self._node_block_reason(node, active_window, now=now)))
                    continue
                candidates.append(LaunchCandidate(node=node, active_window=active_window, plan=plan))
        index_order = {index: position for position, index in enumerate(self.indexes)}
        candidates.sort(key=lambda item: self._candidate_sort_key(item, index_order, now=now))
        for candidate in candidates:
            eligible_nodes.append(
                {
                    "core_id": candidate.node.core_id,
                    "node_id": candidate.node.node_id,
                    "node_key": candidate.node.key,
                    "name": self.node_configs.get(candidate.node.key).name if self.node_configs.get(candidate.node.key) else str(candidate.node.index),
                    "plan_id": candidate.active_window.plan_config.id,
                    "plan_name": candidate.active_window.plan_config.name,
                    "run_plan": self._run_plan_to_dict(candidate.plan),
                    "reason": "符合当前窗口和运行条件",
                }
            )
        capacity = {
            "max_running_nodes": self.runtime.max_running_nodes,
            "max_total_running_nodes": self.runtime.effective_max_total_running_nodes,
            "maintenance_reserved_slots": max(
                0, self.runtime.effective_max_total_running_nodes - self.runtime.max_running_nodes,
            ),
            "running_nodes": len(capacity_running_nodes),
            "available_slots": max(0, self.runtime.max_running_nodes - len(capacity_running_nodes)),
        }
        return {
            "ok": True,
            "generated_at": now.isoformat(),
            "scenario": scenario,
            "active_windows": [self._active_window_to_dict(window) for window in active_windows],
            "capacity": capacity,
            "running_nodes": [
                {
                    "core_id": node.core_id,
                    "node_id": node.node_id,
                    "node_key": node.key,
                    "name": self.node_configs.get(node.key).name if self.node_configs.get(node.key) else str(node.index),
                }
                for node in running_nodes
            ],
            "launch_queue": [item["node_key"] for item in eligible_nodes],
            "eligible_nodes": eligible_nodes,
            "blocked_nodes": blocked_nodes,
            "memory_pressure_cores": memory_pressure,
            "mass_drop_recovery": {core: recovery.preview(now)
                                   for core, recovery in self._core_mass_drop_recovery.items()
                                   if now < recovery.ramp_until},
            "notes": ["任务中心未运行时按现在启动的首轮状态预演。"] if not scheduler_running else [],
        }

    def get_daily_metrics(self, day: str | None = None) -> dict[str, Any]:
        day_text = day or datetime.now().date().isoformat()
        metrics = self.metrics.get_daily(day_text)
        nodes = [
            metrics.get(index, NodeDailyMetrics(day=day_text, index=index)).to_dict()
            for index in self.indexes
        ]
        return {
            "day": day_text,
            "nodes": nodes,
            "summary": self._summarize_metrics(metrics),
        }

    def get_runtime_metrics(
        self,
        *,
        range_name: str = "day",
        day: str | None = None,
        month: str | None = None,
    ) -> dict[str, Any]:
        return self.metrics.get_runtime_metrics(range_name=range_name, day=day, month=month)

    def get_dashboard_status(self, daily: dict[str, NodeDailyMetrics] | None = None) -> dict[str, Any]:
        if daily is None:
            daily = self.metrics.get_daily()
        day = datetime.now().date().isoformat()
        node_cards = [
            self._node_to_dict(self.nodes[key], daily.get(key) or NodeDailyMetrics(day=day, index=key))
            for key in self.indexes
            if key in self.nodes and key not in self.node_tombstones
        ]
        summary = self._summarize_metrics(daily)
        worker_running = self.worker_task is not None and not self.worker_task.done()
        health_counts: dict[str, int] = {"healthy": 0, "warning": 0, "critical": 0, "idle": 0}
        for node in node_cards:
            health = node["health"]
            health_counts[health] = health_counts.get(health, 0) + 1
        return {
            "task_center": {
                "running": worker_running,
                "state": self.lifecycle_state,
                "resume_available": self.resume_available,
                "stop_requested": self.stop_requested,
                "scheduler": self.get_scheduler_state(),
            },
            "summary": {
                **summary,
                "total_nodes": len(self.node_configs),
                "running_nodes": sum(node.status for node in self.nodes.values()),
                "launch_queue_size": len(self.launch_queue),
            },
            "health_counts": health_counts,
            "metrics_store": self.metrics.health_snapshot(),
            "attention_summary": self._summarize_attention(node_cards),
            "window_progress": self._build_window_progress(),
            "burst_alerts": self._build_burst_alerts(),
            "anomaly_ranking": self._build_anomaly_ranking(node_cards),
            "reboot_ranking": self._build_reboot_ranking(daily),
            "nodes": node_cards,
        }

    def _prune_burst_events(self, cutoff: datetime) -> None:
        while self._recent_burst_events and self._recent_burst_events[0][0] < cutoff:
            self._recent_burst_events.popleft()

    def _build_burst_alerts(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or datetime.now()
        cutoff = now - BURST_WINDOW
        self._prune_burst_events(cutoff)
        ack_before = self._burst_ack_before
        groups: dict[tuple[str, str], list[tuple[datetime, str, str]]] = {}
        for when, core_id, key, rule_id, result in self._recent_burst_events:
            if ack_before is not None and when <= ack_before:
                continue
            if cutoff <= when <= now and key in self.nodes and key not in self.node_tombstones:
                groups.setdefault((core_id, rule_id), []).append((when, key, result))

        alerts = []
        for core_id, rule_id in sorted(groups):
            events = groups[core_id, rule_id]
            if len(events) < BURST_MIN_EVENTS:
                continue
            nodes = {key for _, key, _ in events}
            if len(nodes) < BURST_MIN_NODES:
                continue
            latest_at, _, latest_result = max(reversed(events), key=lambda event: event[0])
            alerts.append({
                "core_id": core_id,
                "rule_id": rule_id,
                "result": latest_result,
                "affected_nodes": len(nodes),
                "event_count": len(events),
                "window_minutes": BURST_WINDOW_MINUTES,
                "latest_at": latest_at.isoformat(),
                "node_keys": sorted(nodes),
            })
        alerts.sort(key=lambda alert: (alert["affected_nodes"], alert["event_count"], alert["latest_at"]), reverse=True)
        return alerts[:BURST_MAX_ALERTS]

    def _select_next_launch_candidate(
        self,
        active_windows: tuple[ActiveWindow, ...],
        *,
        skip: set[str] | None = None,
    ) -> LaunchCandidate | None:
        if not self.indexes:
            self.launch_queue = []
            return None
        self.rebuild_launch_queue(active_windows)
        active_by_plan = {window.plan_config.id: window for window in active_windows}
        for key in list(self.launch_queue):
            if (skip and key in skip) or self._config_guard_in_backoff(key):
                continue
            node = self.nodes.get(key)
            active_window = active_by_plan.get(self.node_plan_by_index.get(key, ""))
            if node is None or node.status or active_window is None:
                continue
            if not self._mass_drop_launch_allowed(node.core_id):
                continue
            if self.admission.memory_block(node.core_id):
                continue
            plan = self._resolve_run_plan(node, active_window.mode, active_window)
            if plan is None:
                continue
            return LaunchCandidate(node=node, active_window=active_window, plan=plan)
        return None

    def _resolve_run_plan(
        self,
        node: EmulatorNode,
        mode: SchedulerMode,
        active_window: ActiveWindow,
        now: datetime | None = None,
    ) -> RunPlan | None:
        now = now or datetime.now()
        if not node.can_run_now(now) or self._boot_relogin_block_reason(node.key, now):
            return None
        if node.core_auto_reboot_backoff_until is not None and now < node.core_auto_reboot_backoff_until:
            return None
        if node.key in self.window_node_completed.get(active_window.key, ()):
            return None
        next_cycle = self._peek_next_node_cycle(active_window, node.key)
        step = self._sequence_step_for_cycle(mode, next_cycle)
        if step is None:
            return None
        if step.priority == "normal" and step.require_success and now - node.last_end_time < timedelta(minutes=self.runtime.cooldown_minutes):
            return None
        cycle = self._metric_cycle_for_step(next_cycle, step)
        return RunPlan(
            plan_id=active_window.plan_config.id,
            plan_name=active_window.plan_config.name,
            mode_id=mode.id,
            cycle=cycle,
            priority=step.priority,
            require_success=step.require_success,
            death_minutes=step.death_minutes,
            attempt_cycle=cycle,
            active_tasks=tuple(self._active_tasks_payload(step.active_tasks)),
        )

    def _should_stop_for_policy(self, node: EmulatorNode, active_window: ActiveWindow | None = None) -> bool:
        return (
            node.key in self._pending_window_exit_stops
            or not node.can_run_now()
            or not self._run_belongs_to_window(node, active_window)
        )

    @staticmethod
    def _run_belongs_to_window(node: EmulatorNode, window: ActiveWindow | None) -> bool:
        return window is not None and (
            (node.run_plan_id is None or node.run_plan_id == window.plan_config.id)
            and (node.run_mode_id is None or node.run_mode_id == window.mode.id)
            and (node.run_window_key is None or node.run_window_key == window.key)
            and (node.run_occurrence_date is None or node.run_occurrence_date == window.occurrence_date.isoformat())
        )

    def _has_pre_deadline_need_quit(self, node: EmulatorNode) -> bool:
        if not (node.status and node.need_quit and node.run_require_success):
            return False
        if node.death_time is None:
            return True
        return node.need_quit_detected_at is not None and node.need_quit_detected_at < node.death_time

    def _within_running_list_sync_grace(
        self, node: EmulatorNode, now: datetime | None = None, *, seconds: int = RUNNING_LIST_SYNC_GRACE_SECONDS,
    ) -> bool:
        now = now or datetime.now()
        grace = timedelta(seconds=seconds)
        if node.start_times is not None:
            started_at = datetime.fromtimestamp(node.start_times)
            if now - started_at < grace:
                return True
        if node.last_reboot_time is not None and now - node.last_reboot_time < grace:
            return True
        return False

    def _mark_running_list_stop_grace(self, node: EmulatorNode) -> None:
        self._clear_screenshot_retry(node.key)
        self.clear_boot_relogin_guard(node.core_id, node.node_id)
        self._timeout_quit_retry_after.pop(node.key, None)
        self._running_list_stop_grace_until[node.key] = datetime.now() + timedelta(
            seconds=RUNNING_LIST_SYNC_GRACE_SECONDS
        )

    def _within_running_list_stop_grace(self, node: EmulatorNode, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        grace_until = self._running_list_stop_grace_until.get(node.key)
        if grace_until is None:
            return False
        if now < grace_until:
            return True
        self._running_list_stop_grace_until.pop(node.key, None)
        return False

    def _node_block_reason(
        self, node: EmulatorNode, active_window: ActiveWindow | None, *, now: datetime | None = None,
    ) -> str:
        now = now or datetime.now()
        if relogin_reason := self._boot_relogin_block_reason(node.key, now):
            return "自动重登熔断或等待确认" if relogin_reason == "boot_relogin_circuit_open" else "自动重登失败退避中"
        until = node.core_auto_reboot_backoff_until
        if until is not None and until > now:
            return f"自动重启熔断退避中，至 {until:%H:%M:%S} 后优先补位"
        config = self.node_configs.get(node.key)
        if config is None:
            return "节点配置不存在"
        if not config.automation_enabled:
            return "节点自动化已停用"
        if not config.plan_id:
            return "节点未分配运行计划"
        if active_window is None:
            return "当前没有命中该节点的运行窗口"
        if not node.can_run_now(now):
            return "节点不在额外运行时间段限制内"
        if node.key in self.window_node_completed.get(active_window.key, set()):
            return "节点已完成当前窗口"
        plan = self._resolve_run_plan(node, active_window.mode, active_window, now)
        if plan is None:
            return "当前 cycle、冷却或模式配置不允许启动"
        return "节点当前可运行"

    def _preview_blocked_node(self, node: EmulatorNode, active_window: ActiveWindow, reason: str, detail: str) -> dict[str, Any]:
        return {
            "core_id": node.core_id,
            "node_id": node.node_id,
            "node_key": node.key,
            "name": self.node_configs.get(node.key).name if self.node_configs.get(node.key) else str(node.index),
            "plan_id": active_window.plan_config.id,
            "plan_name": active_window.plan_config.name,
            "reason": reason,
            "detail": detail,
        }

    @staticmethod
    def _active_window_to_dict(window: ActiveWindow) -> dict[str, Any]:
        return {
            "key": window.key,
            "group_id": window.plan_config.id,
            "group_name": window.plan_config.name,
            "plan_id": window.plan_config.id,
            "plan_name": window.plan_config.name,
            "start": window.window.start,
            "end": window.window.end,
            "mode": window.window.mode_id,
            "mode_id": window.window.mode_id,
            "mode_name": window.mode.name or window.mode.id,
        }

    @staticmethod
    def _run_plan_to_dict(plan: RunPlan) -> dict[str, Any]:
        return {
            "plan_id": plan.plan_id,
            "plan_name": plan.plan_name,
            "mode_id": plan.mode_id,
            "cycle": plan.cycle,
            "priority": plan.priority,
            "require_success": plan.require_success,
            "death_minutes": plan.death_minutes,
            "active_tasks": [dict(task) for task in plan.active_tasks],
        }

    @staticmethod
    def _active_tasks_payload(tasks: Iterable[ActiveTask]) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = []
        for task in tasks:
            payload.append({
                "id": task.id,
                "name": task.name,
                "enabled": task.enabled,
                "start_after_seconds": task.start_after_seconds,
                "steps": [
                    {
                        key: value
                        for key, value in {
                            "type": step.type,
                            "package_name": step.package_name,
                            "activity": step.activity,
                            "x": step.x,
                            "y": step.y,
                            "seconds": step.seconds,
                            "target": step.target,
                        }.items()
                        if value is not None
                    }
                    for step in task.steps
                ],
            })
        return payload

    def _core_available(self, core_id: str) -> bool:
        registry = getattr(self.commands, "registry", None)
        if registry is None:
            return True
        if hasattr(registry, "is_production_core"):
            return bool(registry.is_production_core(core_id))
        connections = getattr(registry, "connections", {})
        connection = connections.get(core_id)
        return bool(connection and not getattr(connection, "capabilities", {}).get("test_mode"))

    def _any_core_available(self) -> bool:
        registry = getattr(self.commands, "registry", None)
        if registry is None:
            return True
        if hasattr(registry, "production_connected_cores"):
            return bool(registry.production_connected_cores())
        connections = getattr(registry, "connections", {})
        return any(not getattr(connection, "capabilities", {}).get("test_mode") for connection in connections.values())

    def _available_core_ids(self) -> list[str]:
        return [
            core_id
            for core_id in dict.fromkeys([*(core.id for core in self.config.cores), *(node.core_id for node in self.nodes.values())])
            if self._core_available(core_id)
        ]

    def _admission_connections(self) -> dict[str, object | None]:
        registry = getattr(self.commands, "registry", None)
        cores = dict.fromkeys([
            *(core.id for core in self.config.cores), *(node.core_id for node in self.nodes.values()),
        ])
        if registry is None:
            return {core_id: self.commands if self._core_available(core_id) else None for core_id in cores}
        return {
            core_id: registry.connections.get(core_id) if self._core_available(core_id) else None
            for core_id in cores
        }

    def _admission_sources(self) -> set[str]:
        return {
            key for key, node in self.nodes.items()
            if node.status or self.actors[key].launch_in_flight
            or self.actors[key].state in {NodeState.REBOOTING, NodeState.STOPPING}
        } | self._pending_window_exit_stops | {
            key for key, tombstone in self.node_tombstones.items() if tombstone.requires_quit
        }

    async def sort_windows(self, command: Callable[..., Any] | None = None) -> str | None:
        command = self.commands.sort_window if command is None else command
        cores = self._available_core_ids()
        if not cores:
            return await command()
        outputs = []
        for core_id in cores:
            with self.admission.core_action(core_id, sort=True) as allowed:
                if allowed and (output := await command(core_id=core_id)):
                    outputs.append(output)
        return "\n".join(outputs) if outputs else None

    def core_quitall(self, core_id: str) -> ContextManager[bool]:
        self.require_no_maintenance(core_id=core_id)
        return self.admission.core_action(core_id)

    def _node_key(self, core_id: str, index: int) -> str:
        from .identity import node_key

        return node_key(core_id, index)

    def _require_node(self, index: int, core_id: str = "default") -> EmulatorNode:
        key = self._node_key(core_id, index)
        if key in self.node_tombstones:
            raise KeyError(f"unknown emulator node: {key}")
        try:
            return self.nodes[key]
        except KeyError as exc:
            raise KeyError(f"unknown emulator node: {key}") from exc

    async def _sleep(self, seconds: float) -> bool:
        self._advance_worker("waiting for scheduler work", wait=seconds)
        if self.replan_event.is_set():
            self.replan_event.clear()
            return True
        sleep_task = asyncio.create_task(asyncio.sleep(seconds))
        replan_task = asyncio.create_task(self.replan_event.wait())
        try:
            done, pending = await asyncio.wait(
                {sleep_task, replan_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            woke_for_replan = replan_task in done and self.replan_event.is_set()
            if woke_for_replan:
                self.replan_event.clear()
            return woke_for_replan
        except asyncio.CancelledError:
            self.stop_requested = True
            sleep_task.cancel()
            replan_task.cancel()
            raise

    def _launch_window_payload(
        self, node: EmulatorNode, window: ActiveWindow, *, attempt: RunPlan | None = None,
        keep_context: bool = True,
    ) -> dict[str, Any]:
        window_progress_gen = self._window_progress_generation.get(window.key, 0)

        def same_occurrence() -> bool:
            live = self._active_window_for_node(node.key, self.get_active_windows())
            return live is not None and live.identity == window.identity

        def still_current() -> bool:
            return (
                node.key not in self.node_tombstones
                and node.key not in self._pending_window_exit_stops
                and same_occurrence()
                and self._window_progress_generation.get(window.key, 0) == window_progress_gen
            )

        def confirmed() -> None:
            if still_current():
                if attempt is not None:
                    self._record_node_attempt(node, window, attempt)
            else:
                self._detach_node_scheduler_context(node)
                if node.key not in self.node_tombstones and not same_occurrence():
                    self._pending_window_exit_stops.add(node.key)
            self._save_runtime_snapshot()

        return {
            "window_key": window.key,
            "occurrence_date": window.occurrence_date.isoformat(),
            "target_plan_id": window.plan_config.id,
            "keep_window_context": keep_context,
            "window_progress_gen": window_progress_gen,
            "can_dispatch": still_current,
            "on_confirmed": confirmed,
        }

    async def _run_node(
        self,
        node: EmulatorNode,
        death_time: datetime,
        mode: Mode = Mode.Run,
        plan: RunPlan | None = None,
        *,
        can_dispatch: Callable[[], bool] | None = None,
        active_window: ActiveWindow | None = None,
    ) -> bool | LaunchDeferred:
        if blocked := self.admission.launch_block(node.key):
            return blocked
        if self._admission_resample or self.admission.needs_initial_sample():
            await self._running_indexes_by_core()
        if can_dispatch is not None and not can_dispatch():
            return False
        payload: dict[str, Any] = {
            "death_time": death_time,
            "mode": mode,
            "run_source": "manual",
            "can_dispatch": can_dispatch,
        }
        if plan is not None:
            event_payload = self._node_event_payload(node, plan=plan, source="scheduler", reason="scheduler_launch", mode=Mode.Run)
            window_payload = self._launch_window_payload(node, active_window, attempt=plan) if active_window else {}
            window_is_current = window_payload.pop("can_dispatch", None)

            def can_launch() -> bool:
                return (
                    (can_dispatch is None or can_dispatch())
                    and (window_is_current is None or window_is_current())
                    and self._mass_drop_launch_allowed(node.core_id)
                    and not node.status and node.can_run_now()
                    and not self._boot_relogin_block_reason(node.key)
                )

            def before_launch() -> None:
                self._record_mass_drop_launch(node.core_id)
                self._emit_node_operational_event(node, action="scheduler_launch", message=f"node {node.key} scheduled launch requested", payload=event_payload)

            payload.update(
                mode=Mode.Run,
                run_source="scheduler",
                config_generation=self._config_generation,
                can_dispatch=can_launch,
                before_launch=before_launch,
                **window_payload,
                **self._run_plan_to_dict(plan),
            )
        try:
            result = await self._actor_for(node.key).ask(
                NodeEventType.LAUNCH_REQUESTED,
                **payload,
            )
        except Exception as error:
            if plan is not None and (can_dispatch is None or can_dispatch()):
                self._emit_node_operational_event(
                    node,
                    action="scheduler_launch_failed",
                    message=f"node {node.key} scheduled launch failed: {error}",
                    severity="warning",
                    payload={**event_payload, **self._scheduler_launch_error(node, error)},
                )
            raise
        if result.deferred:
            return result.deferred
        if not result.accepted:
            if plan is not None and not self._hard_stop_in_progress():
                self.request_replan("scheduled launch superseded")
            return False
        self._clear_screenshot_retry(node.key)
        if "on_confirmed" not in payload:
            self._save_runtime_snapshot()
        return True

    async def _relaunch_unexpected_stopped_node(
        self,
        node: EmulatorNode,
        active_window: ActiveWindow | None,
        scheduler_mode: SchedulerMode | None,
        *,
        expected_state_version: int | None = None,
    ) -> bool:
        def below_relaunch_limit() -> bool:
            return node.relaunch_count < MAX_RELAUNCH_PER_RUN and (
                node.relaunch_backoff_until is None or datetime.now() >= node.relaunch_backoff_until
            )

        limit_reached = node.relaunch_count >= MAX_RELAUNCH_PER_RUN
        if limit_reached and expected_state_version is None:
            expected_state_version = self._actor_for(node.key).state_version
        if not limit_reached and (not below_relaunch_limit() or self._config_guard_in_backoff(node.key)
                                  or self.admission.launch_block(node.key) or self.admission.memory_block(node.core_id)
                                  or not self._mass_drop_launch_allowed(node.core_id)):
            return False
        confirmed = await self._running_indexes_by_core()
        if (node.core_id not in confirmed or node.node_id in confirmed[node.core_id]
                or not self.admission.confirm_sampled_idle(node.key)):
            return False
        if limit_reached:
            await self._release_unexpected_idle_slot(node, active_window, expected_state_version,
                                                    reason="relaunch_limit")
            return False
        if node.run_source != "manual" and self._boot_relogin_block_reason(node.key):
            await self._release_unexpected_idle_slot(node, active_window, expected_state_version,
                                                    reason="boot_relogin_circuit_open")
            return False
        plan = self._running_run_plan_for_node(node)
        preserved_death_time = node.death_time
        if plan is not None:
            payload: dict[str, Any] = {
                "death_time": preserved_death_time or self.get_death_time(node, plan),
                "mode": Mode.Run_Patch,
                "run_source": "scheduler",
                **self._run_plan_to_dict(plan),
            }
        else:
            payload = {
                "death_time": preserved_death_time or self.get_death_time(
                    node,
                    scheduler_mode or Mode.Run,
                    plan_config=active_window.plan_config if active_window else None,
                ),
                "mode": Mode.Run_Patch,
                "run_source": node.run_source or "manual",
                "require_success": node.run_require_success,
                "active_tasks": list(node.run_active_tasks),
            }
        if active_window is not None:
            payload.update(self._launch_window_payload(node, active_window, keep_context=plan is not None))
        window_is_current = payload.get("can_dispatch")
        payload["can_dispatch"] = lambda: (
            self.nodes.get(node.key) is node and node.key not in self.node_tombstones
            and below_relaunch_limit()
            and self._mass_drop_launch_allowed(node.core_id)
            and (preserved_death_time is None or datetime.now() < preserved_death_time)
            and (window_is_current is None or window_is_current())
        )
        payload["before_launch"] = lambda: self._record_mass_drop_launch(node.core_id)
        confirm_window = payload.get("on_confirmed")

        def count_relaunch() -> None:
            node.relaunch_backoff_until = datetime.now() + timedelta(seconds=RELAUNCH_BACKOFF_SECONDS[node.relaunch_count])
            node.relaunch_count += 1
            if node.relaunch_count == MAX_RELAUNCH_PER_RUN:
                node.health_status = "critical"

        def confirmed_relaunch() -> None:
            self._clear_screenshot_retry(node.key)
            count_relaunch()
            if confirm_window is not None:
                confirm_window()
            else:
                self._save_runtime_snapshot()

        payload["on_confirmed"] = confirmed_relaunch
        event_payload = self._node_event_payload(node, source="scheduler", reason="unexpected_stopped", mode=Mode.Run_Patch)
        requested_severity = self._scheduler_restart_request_severity(node.core_id)
        try:
            result = await self._ask_actor_if_current(
                node,
                NodeEventType.UNEXPECTED_STOPPED,
                expected_state_version=expected_state_version,
                before_ask=lambda: self._emit_node_operational_event(
                    node,
                    action="scheduler_relaunch",
                    message=f"node {node.key} unexpected stopped, relaunch requested",
                    severity=requested_severity,
                    payload=event_payload,
                ),
                **payload,
            )
        except Exception as error:
            if not (isinstance(error, RemoteCoreError) and not error.vm_touched
                    and error.error_code in CONFIG_GUARD_PRELAUNCH_ERROR_CODES):
                count_relaunch()
                self._save_runtime_snapshot()
            self._emit_node_operational_event(
                node,
                action="scheduler_relaunch_failed",
                message=f"node {node.key} unexpected stopped relaunch failed: {error}",
                severity="warning",
                payload={**event_payload, **self._scheduler_launch_error(node, error)},
            )
            raise
        if result is None or not result.accepted:
            return False
        return True

    async def _release_unexpected_idle_slot(self, node: EmulatorNode, window: ActiveWindow | None,
                                            expected_state_version: int, *, reason: str) -> None:
        key = node.key
        decision_lock = self._node_decision_locks.setdefault(key, asyncio.Lock())
        async with decision_lock:
            if (self.nodes.get(key) is not node or not node.status or key in self.node_tombstones
                    or key in self._pending_window_exit_stops or self.is_maintenance_target(key)
                    or self.admission.is_intercepted(key) or self.admission.host_is_draining(node.core_id)):
                return
            actor = self._actor_for(key)
            if (actor.state_version != expected_state_version or actor.current_action is not None
                    or actor.has_pending_launch or not self.admission.confirm_sampled_idle(key)):
                return
            cycle = node.run_cycle
            if node.run_source == "scheduler" and self._run_belongs_to_window(node, window):
                live = self._active_window_for_node(key, self.get_active_windows())
                if live is not None and live.identity == window.identity:
                    self._record_node_retry(key, window, cycle)
            if reason == "relaunch_limit":
                self._emit_node_operational_event(
                    node, action="scheduler_relaunch_limit_reached",
                    message=f"node {key} reached relaunch limit ({MAX_RELAUNCH_PER_RUN}); releasing slot",
                    severity="warning", payload=self._node_event_payload(
                        node, source="scheduler", reason="unexpected_stopped", mode=Mode.Run_Patch,
                        extra={"action_taken": "release_slot", "relaunch_count": node.relaunch_count},
                    ),
                )
            actor.reset_after_quitall()
            self._confirm_node_quit(node, sampled_idle=True)
            self.request_replan(f"node {key} released after {reason}")

    async def _quit_unexpected_running_node(
        self,
        node: EmulatorNode,
        *,
        expected_state_version: int | None = None,
    ) -> bool:
        event_payload = self._node_event_payload(
            node,
            source="scheduler",
            reason="unexpected_running",
            mode=Mode.Quit_Patch,
        )
        try:
            result = await self._ask_actor_if_current(
                node,
                NodeEventType.UNEXPECTED_RUNNING,
                expected_state_version=expected_state_version,
                before_ask=lambda: self._emit_node_operational_event(
                    node,
                    action="scheduler_unexpected_running_quit",
                    message=f"node {node.key} unexpected running, quit patch requested",
                    severity="warning",
                    payload=event_payload,
                ),
                mode=Mode.Quit_Patch,
                on_confirmed=lambda: self._confirm_node_quit(node),
            )
        except Exception as error:
            self._emit_node_operational_event(
                node,
                action="scheduler_unexpected_running_quit_failed",
                message=f"node {node.key} unexpected running quit patch failed: {error}",
                severity="warning",
                payload={**event_payload, "error": str(error)},
            )
            raise
        if result is None or not result.accepted:
            return False
        return True

    async def _settle_scheduled_quit(
        self,
        node: EmulatorNode,
        target_window: ActiveWindow | None,
        expected_state_version: int,
        reason: str,
        *,
        can_dispatch: Callable[[], bool] | None = None,
        decision_lock_held: bool = False,
        extra_payload: dict[str, Any] | None = None,
    ) -> None:
        cycle = node.run_cycle
        window_progress_gen = self._window_progress_generation.get(target_window.key, 0) if target_window else None
        successful = reason == "detection_quit_success"

        def settle_progress() -> None:
            if target_window is None:
                return
            live = self._active_window_for_node(node.key, self.get_active_windows())
            if (
                live is None or live.identity != target_window.identity
                or node.key in self.node_tombstones or node.key in self._pending_window_exit_stops
                or self._window_progress_generation.get(target_window.key, 0) != window_progress_gen
            ):
                return
            if successful:
                self._record_node_completion(node.key, target_window, cycle)
            elif reason == "timeout":
                self._record_node_timeout(node.key, target_window, cycle)
            else:
                self._record_node_retry(node.key, target_window, cycle)

        eligible = node.key not in self._pending_window_exit_stops and self._run_belongs_to_window(node, target_window)
        if reason == "timeout":
            require_success = node.run_require_success is not False
            await self._capture_script_trace(node, category="abnormal" if require_success else "completed",
                reason="timeout" if require_success else "scheduled_timeout_completed", timeout_seconds=3.5)
        await self._quit_node(
            node,
            Mode.Quit_Good if successful else Mode.Quit,
            event_source="scheduler",
            reason=reason,
            expected_state_version=expected_state_version,
            can_dispatch=can_dispatch,
            decision_lock_held=decision_lock_held,
            settle_progress=settle_progress if eligible else None,
            extra_payload=extra_payload,
        )

    def _confirm_node_quit(self, node: EmulatorNode, settle_progress: Callable[[], None] | None = None,
                           *, sampled_idle: bool = False) -> None:
        if self._blind_recovery_locks.get(node.core_id, (None,))[0] is node:
            self._blind_recovery_locks.pop(node.core_id)
        self._inspection_connections.pop(node.key, None)
        self._mark_running_list_stop_grace(node)
        if settle_progress is not None:
            settle_progress()
        self._pending_window_exit_stops.discard(node.key)
        if tombstone := self.node_tombstones.get(node.key):
            tombstone.requires_quit = False
        self._admission_resample = True
        self.admission.notify_regular_stopped(node.key, sampled_idle=sampled_idle)
        self._save_runtime_snapshot()

    async def _quit_node(
        self,
        node: EmulatorNode,
        mode: Mode = Mode.Quit_Good,
        *,
        event_source: str = "manual",
        reason: str | None = None,
        expected_state_version: int | None = None,
        can_dispatch: Callable[[], bool] | None = None,
        settle_progress: Callable[[], None] | None = None,
        decision_lock_held: bool = False,
        extra_payload: dict[str, Any] | None = None,
    ) -> bool:
        self._script_priority_inspect.pop(node.key, None)
        event_type = NodeEventType.TIMEOUT_REACHED if reason == "timeout" else NodeEventType.QUIT_REQUESTED
        event_payload = self._node_event_payload(
            node, source=event_source, reason=reason, mode=mode, extra=extra_payload,
        )
        action: str | None = None
        before_ask: Callable[[], None] | None = None
        if event_source == "scheduler":
            action = "scheduler_stop_success"
            severity = "info"
            label = "successful stop requested"
            if reason == "auto_reboot_fused":
                action = "scheduler_fuse_stop"
                severity = "warning"
                label = "auto-reboot fused stop requested"
            elif reason == "maintenance_yield":
                action = "scheduler_maintenance_yield_stop"
                severity = "info"
                label = "maintenance yield stop requested"
            elif reason == "boot_relogin_abort":
                action = "scheduler_boot_relogin_abort_stop"
                severity = "warning"
                label = "boot relogin abort stop requested"
            elif mode == Mode.Quit:
                action = "scheduler_policy_stop" if reason == "policy_stop" else "scheduler_timeout_stop"
                severity = "warning"
                label = "timeout stop requested" if reason != "policy_stop" else "policy stop requested"
                if reason != "policy_stop" and event_payload.get("require_success") is False:
                    severity = "info"
                    label = "expected timeout completed"
            elif mode == Mode.Quit_Patch:
                action = "scheduler_patch_stop"
                severity = "warning"
                label = "patch stop requested"
            before_ask = lambda: self._emit_node_operational_event(
                node,
                action=action,
                message=f"node {node.key} {label}",
                severity=severity,
                payload=event_payload,
            )
        def confirmed() -> None:
            self._confirm_node_quit(node, settle_progress)
            if reason == "auto_reboot_fused":
                self.request_replan(f"node {node.key} auto-reboot fused stop")
            elif reason == "maintenance_yield":
                self.request_replan(f"node {node.key} yielded to maintenance")
            elif reason == "boot_relogin_abort":
                self.request_replan(f"node {node.key} boot relogin aborted")

        try:
            result = await self._ask_actor_if_current(
                node,
                event_type,
                expected_state_version=expected_state_version,
                before_ask=before_ask,
                can_dispatch=can_dispatch,
                decision_lock_held=decision_lock_held,
                mode=mode,
                reason=reason,
                event_source=event_source,
                proxy_route_snapshot=self._proxy_route_snapshot(node) if reason == "timeout" else None,
                on_confirmed=confirmed,
            )
        except Exception as error:
            if reason == "timeout":
                self._timeout_quit_retry_after[node.key] = datetime.now() + timedelta(
                    seconds=min(30, self.runtime.loop_interval_seconds),
                )
            if event_source == "scheduler" and action:
                self._emit_node_operational_event(
                    node,
                    action=f"{action}_failed",
                    message=f"node {node.key} {action} failed: {error}",
                    severity="warning",
                    payload={**event_payload, "error": str(error)},
                )
            raise
        return result is not None and result.accepted

    async def _yield_for_maintenance_instead_of_reboot(
        self,
        node: EmulatorNode,
        *,
        expected_state_version: int,
        source: str,
        reason: str,
        detail: str,
        rule_id: str | None,
        target_window: ActiveWindow | None,
        can_dispatch: Callable[[], bool],
    ) -> None:
        if source == "core":
            target_window = (
                self._active_window_for_node(node.key, self.current_windows)
                or self._active_window_for_node(node.key, self.get_active_windows())
            )
        log.info(
            "node {} auto-reboot yielded to pending maintenance (source={}, reason={})",
            node.key,
            source,
            reason,
        )
        await self._settle_scheduled_quit(
            node,
            target_window,
            expected_state_version,
            "maintenance_yield",
            can_dispatch=can_dispatch,
            decision_lock_held=True,
            extra_payload={
                "trigger_source": source,
                "trigger_reason": reason,
                **({"detail": detail} if detail else {}),
                **({"rule_id": rule_id} if rule_id else {}),
            },
        )

    def _remember_consumed_script_signal(self, key: tuple[str, str, int, str, str]) -> None:
        self._consumed_script_signals[key] = None
        self._consumed_script_signals.move_to_end(key)
        while len(self._consumed_script_signals) > 2048:
            self._consumed_script_signals.popitem(last=False)

    async def handle_core_node_script_signal(self, core_id: str, payload: dict[str, Any]) -> bool:
        configured = next((core for core in self.config.cores if core.id == core_id), None)
        if configured is None or configured.ops.runtime_detection_mode != "script_assisted":
            return False
        if self.lifecycle_state != "running" or self.stop_requested:
            return False
        node_id = payload.get("node_id")
        if type(node_id) is not int or node_id < 0:
            return False
        key = node_key(core_id, node_id)
        node = self.nodes.get(key)
        if (node is None or not node.status or key in self.node_tombstones or node.run_source == "manual"
                or self.is_maintenance_target(key) or self._boot_relogin_guarded(node)
                or node.need_quit or node.need_quit_detected_at is not None
                or key in self._pending_window_exit_stops
                or self._actor_for(key).state in {NodeState.STARTING, NodeState.STOPPING, NodeState.REBOOTING}
                or (node.death_time is not None and datetime.now() >= node.death_time)):
            return False
        signal_ts = payload.get("signal_ts")
        run_started = node.current_run_started_at()
        if (type(signal_ts) is int and run_started is not None
                and signal_ts < run_started.timestamp() - 60):
            return False
        if node.run_require_success is not True:
            self._emit_node_operational_event(
                node, action="script_signal_ignored_non_success_run", severity="info",
                message=f"node {key} script signal ignored because this run does not require success",
                payload={"signal": payload.get("signal"), "reason": payload.get("reason"),
                         "run_id": payload.get("run_id")},
            )
            return False
        signal = str(payload.get("signal") or "")
        reason = str(payload.get("reason") or "")
        run_id = str(payload.get("run_id") or "")
        seq = payload.get("seq") if type(payload.get("seq")) is int else 0
        dedup_run_id = run_id or (f"ts:{signal_ts}" if type(signal_ts) is int else "")
        dedup_key = (key, dedup_run_id, seq, signal, reason) if dedup_run_id else None
        if dedup_key is not None and dedup_key in self._consumed_script_signals:
            return False
        run_epoch = self._boot_relogin_epoch(node)
        if signal == "waiting_idle":
            if reason not in {"next_day_wait", "lintili_wait", "qiyuan_wait"}:
                return False
            if dedup_key is not None:
                self._remember_consumed_script_signal(dedup_key)
            now = datetime.now()
            self._script_priority_inspect[key] = _ScriptPriorityInspectWindow(
                expires_at=now + timedelta(seconds=90), interval_seconds=10.0,
                run_epoch=run_epoch, reason=reason, task=str(payload.get("task") or ""),
                run_id=run_id, armed_at=now, attempts=0, next_due_at=now,
            )
            self._emit_node_operational_event(
                node, action="script_idle_done_received", severity="info",
                message=f"node {key} script idle-done signal received; prioritizing inspection",
                payload={"reason": reason, "task": payload.get("task"), "run_id": payload.get("run_id"),
                         "seq": payload.get("seq")},
            )
            self.request_replan("script idle done signal")
            return True
        if signal != "completed" or reason != "run_completed":
            return False

        actor = self._actor_for(key)
        expected_state_version = actor.state_version
        decision_lock = self._node_decision_locks.setdefault(key, asyncio.Lock())
        async with decision_lock:
            def can_dispatch() -> bool:
                latest_core = next((core for core in self.config.cores if core.id == core_id), None)
                latest_started = node.current_run_started_at()
                return bool(
                    latest_core is not None and latest_core.ops.runtime_detection_mode == "script_assisted"
                    and self.lifecycle_state == "running" and not self.stop_requested
                    and self.nodes.get(key) is node and node.status and key not in self.node_tombstones
                    and node.run_source != "manual" and not self.is_maintenance_target(key)
                    and not self._boot_relogin_guarded(node) and not node.need_quit
                    and node.need_quit_detected_at is None and key not in self._pending_window_exit_stops
                    and node.run_require_success is True
                    and actor.state not in {NodeState.STARTING, NodeState.STOPPING, NodeState.REBOOTING}
                    and (node.death_time is None or datetime.now() < node.death_time)
                    and self._boot_relogin_epoch(node) == run_epoch
                    and (type(signal_ts) is not int or latest_started is None
                         or signal_ts >= latest_started.timestamp() - 60)
                    and actor.state_version == expected_state_version
                )

            if (dedup_key is not None and dedup_key in self._consumed_script_signals) or not can_dispatch() or node.run_require_success is not True:
                return False
            preview_meta: dict[str, Any] = {}

            async def preview() -> None:
                nonlocal preview_meta
                try:
                    result = await self._capture_script_signal_preview(node)
                    if isinstance(result, dict):
                        preview_meta = result
                except Exception as error:
                    detail_err = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
                    log.warning(f"script completion preview failed for {key}: {detail_err}")
                    preview_meta = {"preview_uploaded": False, "preview_publish_error": detail_err[:200]}

            await asyncio.gather(
                preview(),
                self._capture_script_trace(node, category="completed", reason="run_completed", timeout_seconds=3.5),
                return_exceptions=True,
            )
            if not can_dispatch():
                return False
            if dedup_key is not None:
                self._remember_consumed_script_signal(dedup_key)
            self._emit_node_operational_event(
                node, action="script_run_completed", severity="info",
                message=f"node {key} script run completed",
                payload={"reason": reason, "task": payload.get("task"), "run_id": payload.get("run_id"),
                         "seq": payload.get("seq"), **preview_meta},
            )
            self._script_priority_inspect.pop(key, None)
            target_window = self._active_window_for_node(key, self.get_active_windows())
            await self._settle_scheduled_quit(
                node, target_window, expected_state_version, "detection_quit_success",
                can_dispatch=can_dispatch, decision_lock_held=True,
                extra_payload={"trigger_reason": "script_run_completed", "run_id": payload.get("run_id")},
            )
            return True

    async def handle_core_node_reboot_request(
        self,
        core_id: str,
        node_id: int,
        reason: str,
        detail: str = "",
        *,
        run_id: str | None = None,
        stage: str | None = None,
        task: str | None = None,
        signal_ts: int | None = None,
        max_auto_reboots_per_run: int | None = None,
        cooldown_seconds: float = 30.0,
        _retry: bool = False,
    ) -> bool:
        key = node_key(core_id, int(node_id))
        node = self.nodes.get(key)
        if node is None:
            return False
        if reason.startswith("script_stuck_"):
            configured = next((core for core in self.config.cores if core.id == core_id), None)
            if configured is None or configured.ops.runtime_detection_mode != "script_assisted":
                log.warning(f"ignored script stuck reboot signal for {key}: script-assisted mode is disabled")
                return False
            started = node.current_run_started_at()
            if (type(signal_ts) is int and started is not None
                    and signal_ts < started.timestamp() - 60):
                return False
        return await self._execute_or_fuse_auto_reboot(
            node, self._actor_for(key).state_version, source="core", reason=reason, detail=detail,
            run_id=run_id, stage=stage, task=task, signal_ts=signal_ts,
            max_auto_reboots_per_run=max_auto_reboots_per_run, cooldown_seconds=cooldown_seconds,
            retrying=_retry,
        )

    async def _execute_or_fuse_auto_reboot(
        self, node: EmulatorNode, expected_state_version: int, *, source: str, reason: str, detail: str = "",
        rule_id: str | None = None, target_window: ActiveWindow | None = None,
        run_id: str | None = None, stage: str | None = None, task: str | None = None,
        signal_ts: int | None = None,
        max_auto_reboots_per_run: int | None = None, cooldown_seconds: float = 30.0,
        retrying: bool = False, blind_running: set[int] | None = None, blind_yield_only: bool = False,
    ) -> bool:
        key = node.key
        actor = self._actor_for(key)
        if source == "core" and reason.startswith("script_stuck_"):
            configured = next((core for core in self.config.cores if core.id == node.core_id), None)
            if configured is None or configured.ops.runtime_detection_mode != "script_assisted":
                log.warning(f"ignored script stuck reboot signal for {key}: script-assisted mode is disabled")
                return False
        generation, start_times = self._lifecycle_generation, node.start_times
        initial_last_reboot_time = node.last_reboot_time
        blind = reason == "inspection_blind_recovery"
        blind_connection = self._admission_connections().get(node.core_id) if blind else None
        transition_states = {NodeState.STOPPING, NodeState.REBOOTING, NodeState.STARTING}

        def can_dispatch() -> bool:
            blind_ready = not blind
            if blind:
                same_connection = self._admission_connections().get(node.core_id) is blind_connection
                if same_connection and blind_running is not None:
                    if blind_yield_only:
                        blind_ready = (not self.is_maintenance_target(key)
                                       and self._maintenance_awaiting_node_exit(node)
                                       and self._blind_local_evidence_ready(node, datetime.now()))
                    else:
                        blind_ready = self._blind_recovery_ready(node, datetime.now(), blind_running)
            return (
                blind_ready
                and ((source != "core" and not blind) or (self._lifecycle_generation == generation
                                      and self.lifecycle_state == "running" and not self.stop_requested
                                      and node.last_reboot_time == initial_last_reboot_time
                                      and not self._should_stop_for_policy(
                                          node, self._active_window_for_node(key, self.get_active_windows()),
                                      )))
                and self.nodes.get(key) is node and key not in self.node_tombstones
                and not self.is_maintenance_target(key)
                and not self._boot_relogin_guarded(node)
                and node.status and node.start_times == start_times
                and not node.need_quit and node.need_quit_detected_at is None
                and key not in self._pending_window_exit_stops
                and (type(signal_ts) is not int or node.current_run_started_at() is None
                     or signal_ts >= node.current_run_started_at().timestamp() - 60)
                and (node.death_time is None or datetime.now() < node.death_time)
            )

        decision_lock = self._node_decision_locks.setdefault(key, asyncio.Lock())
        async with decision_lock:
            if (actor.state_version != expected_state_version or not can_dispatch() or self._config_guard_in_backoff(key)
                    or (source == "core" and key in self._core_auto_reboot_retries and not retrying)):
                return False
            if blind_yield_only and (self.is_maintenance_target(key)
                                     or not self._maintenance_awaiting_node_exit(node)
                                     or not self._blind_local_evidence_ready(node, datetime.now())):
                return False
            if blind and not blind_yield_only and (node.blind_recovery_attempted or self._blind_recovery_locked(node.core_id)):
                return False
            if actor.state in transition_states:
                return False
            if source == "core" and node.run_source == "manual":
                self._emit_node_operational_event(
                    node,
                    action="core_reboot_request_ignored_manual",
                    message=f"node {node.key} core reboot request ({reason}) ignored for manual launch",
                    severity="warning",
                    payload=self._node_event_payload(
                        node,
                        source="core",
                        reason=reason,
                        extra={"detail": detail},
                    ),
                )
                return False
            preview_meta: dict[str, Any] = {}
            if source == "core":
                async def capture_stuck_preview() -> None:
                    nonlocal preview_meta
                    try:
                        result = await self._capture_script_signal_preview(node)
                        if isinstance(result, dict):
                            preview_meta = result
                    except Exception as error:
                        detail_err = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
                        log.warning(f"script stuck preview failed for {key}: {detail_err}")
                        preview_meta = {"preview_uploaded": False, "preview_publish_error": detail_err[:200]}

                if reason.startswith("script_stuck_"):
                    await asyncio.gather(
                        self._capture_script_trace(
                            node, category="abnormal", reason=f"core_reboot:{reason}", timeout_seconds=3.5,
                        ),
                        capture_stuck_preview(),
                        return_exceptions=True,
                    )
                else:
                    await self._capture_script_trace(
                        node, category="abnormal", reason=f"core_reboot:{reason}", timeout_seconds=3.5,
                    )
                if not can_dispatch() or actor.state in transition_states:
                    return False
            now = datetime.now()
            run_clock = node.initial_death_time or node.death_time
            run_identity = run_clock.isoformat() if run_clock is not None else (
                f"{start_times:.6f}" if start_times is not None else None
            )
            prev_run = node.core_auto_reboot_run_identity
            original_count = node.core_auto_reboot_count
            prev_count = original_count if prev_run == run_identity else 0
            if source == "core":
                prev_at = node.core_auto_reboot_last_at
                if (prev_run == run_identity and prev_at is not None
                        and (now - prev_at).total_seconds() < max(0.0, float(cooldown_seconds))):
                    return False
            limit = (self.runtime.max_auto_reboots_per_run if max_auto_reboots_per_run is None
                     else max(1, int(max_auto_reboots_per_run)))
            if node.run_source != "manual" and self._maintenance_awaiting_node_exit(node):
                await self._yield_for_maintenance_instead_of_reboot(
                    node,
                    expected_state_version=actor.state_version if source == "core" else expected_state_version,
                    source=source,
                    reason=reason,
                    detail=detail,
                    rule_id=rule_id,
                    target_window=target_window,
                    can_dispatch=can_dispatch,
                )
                return False
            trigger_payload = {
                "detail": detail,
                **preview_meta,
                **({"rule_id": rule_id} if rule_id else {}),
                **({"run_id": run_id} if run_id else {}),
                **({"stage": stage} if stage else {}),
                **({"task": task} if task else {}),
                **({"signal_ts": signal_ts} if signal_ts is not None else {}),
            }
            if prev_count >= limit:
                if source == "detection":
                    node.need_reboot = False
                    node.screenshot_warn = 0
                    node.detection_reboot_trigger = None
                if node.core_auto_reboot_fused and node.core_auto_reboot_backoff_until is not None:
                    return False
                backoffs = CORE_AUTO_REBOOT_FUSE_BACKOFF_SECONDS
                backoff_seconds = backoffs[min(node.core_auto_reboot_fuse_count, len(backoffs) - 1)]
                node.core_auto_reboot_fuse_count += 1
                node.core_auto_reboot_backoff_until = now + timedelta(seconds=backoff_seconds)
                node.core_auto_reboot_run_identity = run_identity
                node.core_auto_reboot_count = prev_count
                node.core_auto_reboot_fused = True
                node.health_status = "critical"
                self._save_runtime_snapshot()
                self._emit_node_operational_event(
                    node,
                    action="auto_reboot_limit_reached",
                    message=(
                        f"node {node.key} reached auto-reboot limit ({limit}) "
                        f"for reason={reason}: {detail}"
                    ),
                    severity="warning",
                    payload=self._node_event_payload(
                        node,
                        source=source,
                        reason=reason,
                        extra={
                            **trigger_payload,
                            "auto_reboot_count": prev_count,
                            "auto_reboot_limit": limit,
                            "fuse_count": node.core_auto_reboot_fuse_count,
                            "backoff_seconds": backoff_seconds,
                            "backoff_until": node.core_auto_reboot_backoff_until.isoformat(),
                            "action_taken": "fuse_quit_backoff",
                        },
                    ),
                )
                if source == "core":
                    target_window = (
                        self._active_window_for_node(key, self.current_windows)
                        or self._active_window_for_node(key, self.get_active_windows())
                    )
                await self._settle_scheduled_quit(
                    node, target_window, actor.state_version if source == "core" else expected_state_version,
                    "auto_reboot_fused",
                    can_dispatch=can_dispatch, decision_lock_held=True,
                )
                return False
            prev_fused = node.core_auto_reboot_fused
            node.core_auto_reboot_run_identity = run_identity
            node.core_auto_reboot_count = prev_count + 1
            if blind:
                node.blind_recovery_attempted = True
                self._blind_recovery_locks[node.core_id] = (node, initial_last_reboot_time)
            if source == "core":
                node.core_auto_reboot_last_at = now
            node.core_auto_reboot_fused = False
            self._save_runtime_snapshot()
            event_payload = self._node_event_payload(
                node, source=source, reason=reason,
                extra={**trigger_payload, "auto_reboot_attempt": prev_count + 1, "auto_reboot_limit": limit},
            )

            def confirmed_core_reboot() -> None:
                self._emit_node_operational_event(
                    node,
                    action="core_auto_reboot",
                    message=f"node {key} auto-reboot triggered ({reason})" + (f": {detail}" if detail else ""),
                    severity=self._scheduler_restart_request_severity(node.core_id), payload=event_payload,
                )

            def rollback_attempt() -> None:
                node.core_auto_reboot_run_identity = prev_run
                node.core_auto_reboot_count = original_count
                node.core_auto_reboot_fused = prev_fused
                if blind:
                    node.blind_recovery_attempted = False
                    self._blind_recovery_locks.pop(node.core_id, None)
                if source == "core":
                    node.core_auto_reboot_last_at = prev_at
                self._save_runtime_snapshot()

            try:
                outcome = await self._reboot_node(
                    node,
                    Mode.ReBoot,
                    event_source="scheduler",
                    reason=reason,
                    expected_state_version=None if source == "core" else expected_state_version,
                    decision_lock_held=True,
                    can_dispatch=can_dispatch,
                    on_confirmed=confirmed_core_reboot if source == "core" else None,
                )
            except asyncio.CancelledError:
                rollback_attempt()
                raise
            except Exception as error:
                if (isinstance(error, RemoteCoreError) and error.error_code in CONFIG_GUARD_PRELAUNCH_ERROR_CODES
                        and not error.vm_touched):
                    rollback_attempt()
                raise
            if outcome is not True:
                rollback_attempt()
                if (
                    isinstance(outcome, LaunchDeferred)
                    and outcome.reason == "maintenance"
                    and node.run_source != "manual"
                    and self._maintenance_awaiting_node_exit(node)
                    and can_dispatch()
                ):
                    await self._yield_for_maintenance_instead_of_reboot(
                        node,
                        expected_state_version=actor.state_version,
                        source=source,
                        reason=reason,
                        detail=detail,
                        rule_id=rule_id,
                        target_window=target_window,
                        can_dispatch=can_dispatch,
                    )
                    return False
                if isinstance(outcome, LaunchDeferred) and source == "core" and not retrying and can_dispatch():
                    async def retry() -> None:
                        await asyncio.sleep(CORE_REBOOT_RETRY_SECONDS)
                        if can_dispatch():
                            try:
                                await self.handle_core_node_reboot_request(
                                    node.core_id, node.node_id, reason, detail, _retry=True,
                                    run_id=run_id, stage=stage, task=task, signal_ts=signal_ts,
                                    max_auto_reboots_per_run=max_auto_reboots_per_run,
                                    cooldown_seconds=cooldown_seconds,
                                )
                            except Exception as error:
                                log.warning(f"node {key} delayed Core reboot failed: {error}")

                    task = asyncio.create_task(retry())
                    self._core_auto_reboot_retries[key] = task
                    task.add_done_callback(lambda _: self._core_auto_reboot_retries.pop(key))
                return False
            return True

    async def _reboot_node(
        self,
        node: EmulatorNode,
        mode: Mode = Mode.ReBoot,
        *,
        event_source: str = "manual",
        reason: str | None = None,
        expected_state_version: int | None = None,
        decision_lock_held: bool = False,
        can_dispatch: Callable[[], bool] | None = None,
        sample_refreshed: bool = False,
        on_confirmed: Callable[[], None] | None = None,
    ) -> bool | LaunchDeferred:
        self._script_priority_inspect.pop(node.key, None)
        if event_source == "scheduler" and self._config_guard_in_backoff(node.key):
            return False
        if not sample_refreshed and not node.status and not self.admission.launch_block(node.key):
            await self._running_indexes_by_core()
        if can_dispatch is not None and not can_dispatch():
            return False
        event_payload = self._node_event_payload(node, source=event_source, reason=reason, mode=mode)

        def confirmed() -> None:
            self._clear_screenshot_retry(node.key)
            self.clear_boot_relogin_guard(node.core_id, node.node_id)
            self._timeout_quit_retry_after.pop(node.key, None)
            if on_confirmed is not None:
                on_confirmed()
            if event_source == "scheduler":
                self._emit_node_operational_event(
                    node, action="scheduler_reboot", message=f"node {node.key} scheduled reboot requested",
                    severity=self._scheduler_restart_request_severity(node.core_id), payload=event_payload,
                )

        try:
            result = await self._ask_actor_if_current(
                node,
                NodeEventType.REBOOT_REQUESTED,
                expected_state_version=expected_state_version,
                decision_lock_held=decision_lock_held,
                on_confirmed=confirmed,
                mode=mode,
                event_source=event_source,
                reason=reason,
                can_dispatch=can_dispatch,
                proxy_route_snapshot=(
                    self._proxy_route_snapshot(node)
                    if event_source == "scheduler" and reason in {"detection_reboot", "threshold_reboot", "script_login_network_error"}
                    else None
                ),
            )
        except Exception as error:
            if event_source == "scheduler":
                self._emit_node_operational_event(
                    node,
                    action="scheduler_reboot_failed",
                    message=f"node {node.key} scheduled reboot failed: {error}",
                    severity="warning",
                    payload={**event_payload, **self._scheduler_launch_error(node, error)},
                )
            raise
        if result is not None and result.deferred:
            log.info("node {} reboot deferred: {}", node.key, result.deferred.reason)
            return result.deferred
        if result is None or not result.accepted:
            return False
        self._save_runtime_snapshot()
        return True

    def _scheduler_restart_request_severity(self, core_id: str) -> str:
        # Once the guard may turn a restart into a refusal, its outcome owns the warning.
        return "info" if any(core.id == core_id and core.ops.vm_config_guard_enabled
                             for core in self.config.cores) else "warning"

    def _scheduler_launch_error(self, node: EmulatorNode, error: Exception) -> dict[str, Any]:
        payload = {"error": str(error)}
        if isinstance(error, RemoteCoreError) and error.error_code:
            payload["error_code"] = error.error_code
            if error.error_code.startswith("config_guard_"):
                self._config_guard_backoff_until[node.key] = datetime.now() + timedelta(seconds=60)
        return payload

    def _config_guard_in_backoff(self, key: str) -> bool:
        until = self._config_guard_backoff_until.get(key)
        if until is None:
            return False
        if until > datetime.now():
            return True
        del self._config_guard_backoff_until[key]
        return False

    def clear_config_guard_backoff(self, core_id: str, node_ids: Iterable[int] | None = None) -> None:
        keys = (tuple(key for key in self._config_guard_backoff_until if key.startswith(f"{core_id}:"))
                if node_ids is None else (node_key(core_id, node_id) for node_id in node_ids))
        for key in keys:
            self._config_guard_backoff_until.pop(key, None)

    def _node_event_payload(
        self,
        node: EmulatorNode,
        *,
        source: str,
        reason: str | None = None,
        mode: Mode | str | None = None,
        plan: RunPlan | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": source,
            "reason": reason,
            "mode": mode.value if isinstance(mode, Mode) else mode,
            "plan_id": plan.plan_id if plan else node.run_plan_id,
            "plan_name": plan.plan_name if plan else node.run_plan_name,
            "mode_id": plan.mode_id if plan else node.run_mode_id,
            "cycle": plan.cycle if plan else node.run_cycle,
            "priority": plan.priority if plan else node.run_priority,
            "require_success": plan.require_success if plan else node.run_require_success,
            "death_minutes": plan.death_minutes if plan else node.run_death_minutes,
            "current_reboot_count": node.current_reboot_count,
            "screenshot_warn": node.screenshot_warn,
        }
        if extra:
            payload.update(extra)
        return payload

    def _emit_node_operational_event(
        self,
        node: EmulatorNode,
        *,
        action: str,
        message: str,
        severity: str = "info",
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self.operational_event_recorder is None:
            return
        try:
            self.operational_event_recorder(
                category="node",
                action=action,
                message=message,
                severity=severity,
                core_id=node.core_id,
                node_id=node.node_id,
                node_key_value=node.key,
                payload=payload or {},
            )
        except Exception:
            log.warning(f"failed to record node operational event: {node.key} {action}")

    async def _run_hard_stop_command(self, command_name: str, command: Callable[..., Any], core_id: str) -> bool:
        try:
            await command(core_id=core_id)
        except Exception as error:
            message = f"task center hard stop {command_name} failed for core {core_id}: {error}"
            log.warning(message)
            self._emit_task_center_operational_event(
                action="task_center_hard_stop_command_failed",
                message=message,
                severity="warning",
                payload={"command": command_name, "core_id": core_id, "error": str(error)},
            )
            return False
        return True

    def _emit_task_center_operational_event(
        self,
        *,
        action: str,
        message: str,
        severity: str = "info",
        payload: dict[str, Any] | None = None,
        core_id: str | None = None,
    ) -> None:
        if self.operational_event_recorder is None:
            return
        try:
            self.operational_event_recorder(
                category="task_center",
                action=action,
                message=message,
                severity=severity,
                payload=payload or {},
                **({"core_id": core_id} if core_id is not None else {}),
            )
        except Exception:
            log.warning(f"failed to record task center operational event: {action}")

    def _on_memory_guard_transition(self, core_id: str, paused: bool, detail: dict) -> None:
        action = "host_memory_guard_paused" if paused else "host_memory_guard_resumed"
        self._emit_task_center_operational_event(
            action=action, message=f"core {core_id}: {action}", core_id=core_id,
            severity="warning" if paused else "info", payload=detail,
        )
        if not paused:
            self.request_replan(f"core {core_id} host memory recovered")

    def _node_to_dict(self, node: EmulatorNode, metrics: NodeDailyMetrics | None = None) -> dict[str, Any]:
        data = node.to_dict()
        started = node.current_run_started_at()
        data["current_run_started_at"] = started.isoformat() if started is not None else None
        now = datetime.now()
        if node.status:
            data["current_run_seconds"] = int(now.timestamp() - node.start_times) if node.start_times else 0
        else:
            data["current_run_seconds"] = 0
        actor_state = self._actor_for(node.key).snapshot()
        data.update(actor_state)
        metrics_data = metrics or self.metrics.get_node_daily(node.key)
        data["daily_metrics"] = metrics_data.to_dict()
        config = self.node_configs.get(node.key)
        plan_id = self.node_plan_by_index.get(node.key)
        plan_config = self.plans.get(plan_id) if plan_id else None
        data["name"] = config.name if config else str(node.index)
        data["plan_id"] = plan_id
        data["plan_name"] = plan_config.name if plan_config else None
        data["automation_enabled"] = config.automation_enabled if config else False
        data["boot_relogin_block_reason"] = self._boot_relogin_block_reason(node.key, now)
        tombstone = self.node_tombstones.get(node.key)
        data["config_tombstone"] = tombstone is not None
        data["config_tombstone_error"] = tombstone.last_error if tombstone else None
        data["core_online"] = self._core_available(node.core_id)
        data["group_id"] = plan_id
        data["group_name"] = data["plan_name"]
        data["current_plan"] = self._current_plan_for_node(node)
        data.update(self._node_attention(node, data, now=now))
        data.pop("status", None)
        data.pop("need_reboot", None)
        data.pop("need_quit", None)
        data.pop("need_click", None)
        data.pop("health_status", None)
        return data

    def _summarize_metrics(self, metrics: dict[str, Any]) -> dict[str, Any]:
        return {
            "day": datetime.now().date().isoformat(),
            "total_run_seconds": sum(item.run_seconds for item in metrics.values()),
            "total_reboots": sum(item.reboot_count for item in metrics.values()),
            "total_launches": sum(item.launch_count for item in metrics.values()),
            "total_quits": sum(item.quit_count for item in metrics.values()),
            "total_screenshots": sum(item.screenshot_count for item in metrics.values()),
            "total_successes": sum(item.success_count for item in metrics.values()),
            "total_timeouts": sum(item.timeout_count for item in metrics.values()),
        }

    def _current_plan_for_node(self, node: EmulatorNode) -> dict[str, Any] | None:
        context = self._running_plan_context_for_node(node)
        if context is None:
            return None
        cycle = context["cycle"]
        step: ModeSequenceStep | None = None
        mode = self.scheduler.modes.get(str(context["mode_id"] or ""))
        if mode is not None:
            step = self._sequence_step_for_cycle(mode, cycle)
        return {
            "plan_id": context["plan_id"],
            "plan_name": context["plan_name"],
            "mode_id": context["mode_id"],
            "cycle": cycle,
            "priority": context["priority"],
            "require_success": context["require_success"],
            "death_minutes": (
                context["death_minutes"]
                if context["death_minutes"] is not None
                else (step.death_minutes if step else None)
            ),
        }

    def _repair_missing_running_plan_contexts(self) -> None:
        for node in self.nodes.values():
            if not node.status or node.key in self.node_tombstones or node.key in self._pending_window_exit_stops:
                continue
            active_window = self._active_window_for_node(node.key, self.current_windows)
            if not self._run_belongs_to_window(node, active_window):
                self._detach_node_scheduler_context(node)
                self._pending_window_exit_stops.add(node.key)
                continue
            context = self._running_plan_context_for_node(node)
            if context is None:
                continue
            node.run_plan_id = str(context["plan_id"])
            node.run_plan_name = str(context["plan_name"])
            node.run_mode_id = str(context["mode_id"])
            node.run_cycle = int(context["cycle"])
            node.run_window_key = active_window.key
            node.run_occurrence_date = active_window.occurrence_date.isoformat()
            node.run_priority = str(context["priority"] or "normal")
            node.run_require_success = bool(context["require_success"])
            node.run_death_minutes = context["death_minutes"]

    def _repair_dangling_window_attempts(self) -> None:
        for active_window in self.current_windows:
            window_key = active_window.key
            attempts = self.window_node_attempts.setdefault(window_key, {})
            next_cycles = self.window_node_next_cycles.setdefault(window_key, {})
            completed = self.window_node_completed.get(window_key, ())
            retry_positions = self.window_node_retry_positions.setdefault(window_key, {})
            success_cycles = self.window_node_success_cycles.setdefault(window_key, {})
            for node_key in dict.fromkeys((*attempts, *next_cycles)):
                node = self.nodes.get(node_key)
                if (
                    node is None or node_key in self.node_tombstones or node_key in self._pending_window_exit_stops
                    or node.run_source == "config_reset" or node_key in completed
                    or self.node_plan_by_index.get(node_key) != active_window.plan_config.id
                    or not self._run_belongs_to_window(node, active_window)
                ):
                    continue
                attempted = attempts.get(node_key, next_cycles.get(node_key, 0))
                if node.status:
                    if node.run_window_key is None and node.run_source != "manual":
                        self._repair_running_node_attempt(node, active_window, attempted)
                    continue
                next_cycle = next_cycles.get(node_key, 0)
                if (
                    node_key in retry_positions or next_cycle > attempted or attempted <= 0
                    or (next_cycle == attempted and attempted in success_cycles.get(node_key, ()))
                ):
                    continue
                repaired_cycle = self._next_incomplete_cycle_for_node(node_key, active_window, through=attempted)
                attempts[node_key] = min(attempted, repaired_cycle)
                next_cycles[node_key] = repaired_cycle
                if node_key in success_cycles:
                    success_cycles[node_key] = {
                        item for item in success_cycles[node_key] if item <= repaired_cycle
                    }
                if self._sequence_step_for_cycle(active_window.mode, repaired_cycle) is None:
                    self.window_node_completed[window_key].add(node_key)
                elif attempted >= repaired_cycle and not self._runtime_cycle_completed(node_key, active_window, repaired_cycle):
                    retry_positions[node_key] = self._next_retry_position()

    def _repair_running_node_attempt(
        self,
        node: EmulatorNode,
        active_window: ActiveWindow,
        attempted_cycle: int,
    ) -> None:
        context_cycle = node.run_cycle if node.run_cycle is not None else attempted_cycle
        repaired_cycle = self._next_incomplete_cycle_for_node(node.key, active_window, through=context_cycle - 1)
        if repaired_cycle >= context_cycle:
            return
        attempts = self.window_node_attempts.setdefault(active_window.key, {})
        attempts[node.key] = repaired_cycle
        self.window_node_next_cycles.setdefault(active_window.key, {})[node.key] = repaired_cycle
        self.window_node_retry_positions.setdefault(active_window.key, {})[node.key] = self._next_retry_position()
        success_cycles = self.window_node_success_cycles.setdefault(active_window.key, {})
        if node.key in success_cycles:
            success_cycles[node.key] = {
                item for item in success_cycles[node.key] if item < repaired_cycle
            }
        step = self._sequence_step_for_cycle(active_window.mode, repaired_cycle)
        node.run_plan_id = active_window.plan_config.id
        node.run_plan_name = active_window.plan_config.name
        node.run_mode_id = active_window.mode.id
        node.run_cycle = repaired_cycle
        node.run_priority = step.priority if step is not None else (node.run_priority or "normal")
        node.run_require_success = step.require_success if step is not None else node.run_require_success
        if step is not None:
            node.run_death_minutes = step.death_minutes
            if node.start_times is not None:
                node.death_time = datetime.fromtimestamp(node.start_times) + timedelta(minutes=step.death_minutes)
            else:
                node.death_time = datetime.now() + timedelta(minutes=step.death_minutes)
        node.run_source = "scheduler"

    def _next_incomplete_cycle_for_node(
        self,
        node_key: str,
        active_window: ActiveWindow,
        *,
        through: int,
    ) -> int:
        cycle = self._cycle_after(active_window.mode, 0)
        while cycle <= through and self._sequence_step_for_cycle(active_window.mode, cycle) is not None:
            if not self._runtime_cycle_completed(node_key, active_window, cycle):
                return cycle
            next_cycle = self._cycle_after(active_window.mode, cycle)
            if next_cycle == cycle:
                return cycle
            cycle = next_cycle
        return cycle

    def _runtime_cycle_completed(
        self,
        node_key: str,
        active_window: ActiveWindow,
        cycle: int,
    ) -> bool:
        success_cycles = self.window_node_success_cycles.get(active_window.key, {}).get(node_key, set())
        if int(cycle) in success_cycles:
            return True
        # Metrics rows written before or during a mode reset have no sequence generation.
        if active_window.key in self._window_metric_recovery_blocked:
            return False
        step = self._sequence_step_for_cycle(active_window.mode, cycle)
        if step is None:
            return False
        day = active_window.occurrence_date.isoformat()
        return self.metrics.has_completed_runtime_cycle(
            node_key=node_key,
            plan_id=active_window.plan_config.id,
            mode_id=active_window.mode.id,
            cycle=step.cycle,
            require_success=step.require_success,
            window_start_dt=datetime.fromisoformat(f"{day}T{active_window.window.start}"),
            window_end_dt=datetime.fromisoformat(f"{day}T{active_window.window.end}"),
        )

    def _next_retry_position(self) -> int:
        self.retry_sequence += 1
        return self.retry_sequence

    def _running_run_plan_for_node(self, node: EmulatorNode) -> RunPlan | None:
        context = self._running_plan_context_for_node(node)
        if context is None:
            return None
        death_minutes = context["death_minutes"]
        if death_minutes is None:
            mode = self.scheduler.modes.get(str(context["mode_id"] or ""))
            step = self._sequence_step_for_cycle(mode, int(context["cycle"])) if mode is not None else None
            death_minutes = step.death_minutes if step is not None else self._fallback_death_minutes()
        return RunPlan(
            plan_id=str(context["plan_id"]),
            plan_name=str(context["plan_name"]),
            mode_id=str(context["mode_id"]),
            cycle=int(context["cycle"]),
            priority=str(context["priority"] or "normal"),
            require_success=bool(context["require_success"]),
            death_minutes=int(death_minutes),
            active_tasks=tuple(dict(task) for task in node.run_active_tasks if isinstance(task, dict)),
        )

    def _running_plan_context_for_node(self, node: EmulatorNode) -> dict[str, Any] | None:
        if node.run_source == "config_reset" or node.key in self._pending_window_exit_stops or node.key in self.node_tombstones:
            return None
        if node.run_source == "manual" and (not node.run_plan_id or not node.run_mode_id or node.run_cycle is None):
            return None
        cycle = node.run_cycle
        plan_id = node.run_plan_id
        plan_name = node.run_plan_name
        mode_id = node.run_mode_id
        priority = node.run_priority
        require_success = node.run_require_success
        death_minutes = node.run_death_minutes
        inferred_from_window = False

        if cycle is None or not plan_id or not mode_id:
            if not node.status:
                return None
            active_window = self._active_window_for_node(node.key, self.current_windows)
            if active_window is None:
                return None
            attempts = self.window_node_attempts.get(active_window.key, {})
            cycle = cycle if cycle is not None else attempts.get(node.key)
            if cycle is None:
                return None
            plan_id = plan_id or active_window.plan_config.id
            plan_name = plan_name or active_window.plan_config.name
            mode_id = mode_id or active_window.mode.id
            inferred_from_window = True

        mode = self.scheduler.modes.get(str(mode_id or ""))
        step = self._sequence_step_for_cycle(mode, int(cycle)) if mode is not None else None
        if step is not None:
            priority = priority or step.priority
            if inferred_from_window:
                require_success = step.require_success
            death_minutes = death_minutes if death_minutes is not None else step.death_minutes

        return {
            "plan_id": plan_id,
            "plan_name": plan_name or plan_id,
            "mode_id": mode_id,
            "cycle": int(cycle),
            "priority": priority or "normal",
            "require_success": True if require_success is None else require_success,
            "death_minutes": death_minutes,
        }

    def _node_attention(self, node: EmulatorNode, data: dict[str, Any], *, now: datetime) -> dict[str, Any]:
        realtime: list[tuple[int, str]] = []
        if data["core_online"] is False:
            realtime.append((95, "核心离线"))
        if data["config_tombstone"]:
            realtime.append((95, "配置已删除，等待受控退出"))
        if data["state"] == "error":
            realtime.append((90, "当前异常"))
        last_error = data["last_error"]
        if last_error and self._is_transient_connection_error_message(last_error):
            connection_error_count = data["connection_error_count"]
            if data["connection_error_day"] == now.date().isoformat() and connection_error_count >= 2:
                realtime.append((80, f"最近断联 {connection_error_count} 次"))
        if node.need_reboot:
            realtime.append((85, "等待重启"))
        until = node.core_auto_reboot_backoff_until
        if until is not None and now < until:
            realtime.append((95, f"自动重启熔断退避至 {until:%H:%M:%S}"))
        elif node.core_auto_reboot_fused:
            realtime.append((95, "自动重启已熔断"))
        if node.inspection_unavailable():
            realtime.append((70, "画面采集失效，卡死检测不可用"))
        if (warning := node.screenshot_warn or 0) > 0:
            realtime.append((85 if warning >= 2 else 45, f"卡死警告分 {warning}"))
        if node.status and node.death_time:
            overdue_after = node.death_time + timedelta(seconds=self.runtime.loop_interval_seconds + 10)
            if now >= overdue_after:
                realtime.append((80, "已超过计划结束时间"))

        stability = self.stability.evaluate(node.key, now=now, running=node.status, current_reboot_count=node.current_reboot_count)
        stale_conn_clearable = bool(
            data["core_online"] is not False
            and last_error
            and self._is_transient_connection_error_message(last_error)
            and data["connection_error_day"] == now.date().isoformat()
            and data["connection_error_count"] >= 2
        )
        has_clearable_anomaly = bool(
            stability.level in {"warning", "critical"}
            or (node.status and node.current_reboot_count >= 2)
            or stale_conn_clearable
        )
        realtime_score = max((score for score, _ in realtime), default=0)
        if realtime_score >= 80 or stability.level == "critical":
            health = level = "critical"
            score = max(realtime_score, stability.score + 20 if stability.level == "critical" else 0, 80)
        elif realtime_score or stability.level == "warning":
            health = level = "warning"
            score = min(79, max(realtime_score, stability.score + 5 if stability.level == "warning" else 0, 35))
        else:
            health, level = ("healthy", "active") if node.status else ("idle", "normal")
            score = 0
        realtime_reasons = [reason for _, reason in realtime]
        if stability.level == "critical" and realtime_score < 80:
            reasons = dict.fromkeys([*stability.reasons, *realtime_reasons])
        else:
            reasons = dict.fromkeys([*realtime_reasons, *stability.reasons])
        return {
            "health": health,
            "attention_level": level,
            "attention_score": score,
            "attention_reasons": list(reasons),
            "has_clearable_anomaly": has_clearable_anomaly,
        }

    @staticmethod
    def _is_transient_connection_error_message(message: str) -> bool:
        lowered = message.lower()
        return (
            "core is not connected" in lowered
            or "core disconnected" in lowered
            or "core reconnected" in lowered
        )

    def _summarize_attention(self, node_cards: list[dict[str, Any]]) -> dict[str, int]:
        counts = {"critical": 0, "warning": 0, "active": 0, "normal": 0}
        for node in node_cards:
            level = node.get("attention_level", "normal")
            counts[level] = counts.get(level, 0) + 1
        return counts

    def _build_anomaly_ranking(self, node_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ranked = [
            {
                "core_id": node.get("core_id"),
                "node_id": node.get("node_id"),
                "node_key": node.get("node_key"),
                "index": node["index"],
                "group_name": node.get("group_name"),
                "health": node.get("health"),
                "state": node.get("state"),
                "attention_level": node.get("attention_level"),
                "attention_score": node.get("attention_score", 0),
                "attention_reasons": node.get("attention_reasons", []),
                "current_action": node.get("current_action"),
                "success_count": node.get("daily_metrics", {}).get("success_count", 0),
                "timeout_count": node.get("daily_metrics", {}).get("timeout_count", 0),
                "reboot_count": node.get("daily_metrics", {}).get("reboot_count", 0),
                "last_event_time": node.get("daily_metrics", {}).get("last_event_time"),
            }
            for node in node_cards
            if node.get("attention_level") in {"warning", "critical"}
        ]
        ranked.sort(key=lambda item: (item["attention_score"], item["timeout_count"], item["reboot_count"]), reverse=True)
        return ranked[:10]

    def _build_window_progress(self) -> list[dict[str, Any]]:
        progress: list[dict[str, Any]] = []
        queue = set(self.launch_queue)
        running = {node.key for node in self.nodes.values() if node.status}
        for window in self.current_windows:
            plan_node_keys = self._node_keys_for_plan(window.plan_config.id)
            total = len(plan_node_keys)
            cycle_progress = self._build_window_cycle_progress(window, plan_node_keys, running, queue)
            selected_cycle = self._window_progress_selected_cycle(cycle_progress, total)
            completed = self._window_progress_completed_count(window, plan_node_keys)
            running_count = len([key for key in plan_node_keys if key in running])
            queued_count = len([key for key in plan_node_keys if key in queue])
            attempts = self.window_node_attempts.get(window.key, {})
            max_cycle = max(attempts.values(), default=0)
            remaining = max(0, total - completed)
            estimate_minutes = math.ceil(remaining / max(1, self.runtime.max_running_nodes) * self._window_plan_minutes(window))
            progress.append(
                {
                    "key": window.key,
                    "group_id": window.plan_config.id,
                    "group_name": window.plan_config.name,
                    "plan_id": window.plan_config.id,
                    "plan_name": window.plan_config.name,
                    "start": window.window.start,
                    "end": window.window.end,
                    "mode": window.window.mode_id,
                    "mode_id": window.window.mode_id,
                    "mode_name": window.mode.name or window.mode.id,
                    "total": total,
                    "completed": completed,
                    "remaining": remaining,
                    "running": running_count,
                    "queued": queued_count,
                    "max_cycle": max_cycle,
                    "selected_cycle": selected_cycle,
                    "cycle_progress": cycle_progress,
                    "estimated_remaining_minutes": estimate_minutes,
                }
            )
        return progress

    def _build_window_cycle_progress(
        self,
        window: ActiveWindow,
        plan_node_keys: Iterable[str],
        running: set[str],
        queue: set[str],
    ) -> list[dict[str, Any]]:
        node_keys = list(plan_node_keys)
        if not node_keys:
            return []
        node_cycles = {key: self._peek_next_node_cycle(window, key) for key in node_keys}
        last_step = self._last_sequence_step(window.mode)
        progress: list[dict[str, Any]] = []
        for step in sorted(window.mode.sequence, key=lambda item: item.cycle):
            active_nodes = [key for key in node_keys if node_cycles.get(key, 1) == step.cycle]
            completed_nodes = self._window_cycle_completed_nodes(window, node_keys, step, node_cycles, last_step)
            pending_nodes = self._window_cycle_pending_nodes(window, node_keys, step.cycle, completed_nodes)
            progress.append(
                {
                    "cycle": step.cycle,
                    "active": len(active_nodes),
                    "completed": len(completed_nodes),
                    "running": len([key for key in active_nodes if key in running]),
                    "queued": len([key for key in active_nodes if key in queue]),
                    "pending_nodes": pending_nodes,
                    "priority": step.priority,
                    "require_success": step.require_success,
                    "death_minutes": step.death_minutes,
                }
            )
        return progress

    @staticmethod
    def _window_progress_selected_cycle(cycle_progress: list[dict[str, Any]], total: int) -> int:
        if not cycle_progress:
            return 1
        for item in cycle_progress:
            if int(item.get("completed", 0)) < total:
                return int(item["cycle"])
        return int(cycle_progress[-1]["cycle"])

    def _window_cycle_completed_nodes(
        self,
        window: ActiveWindow,
        node_keys: list[str],
        step: ModeSequenceStep,
        node_cycles: dict[str, int],
        last_step: ModeSequenceStep | None,
    ) -> list[str]:
        if last_step is None:
            return []
        completed_nodes = self.window_node_completed.get(window.key, set())
        if not window.mode.repeat_last_cycle or step.cycle < last_step.cycle:
            return [key for key in node_keys if key in completed_nodes or node_cycles.get(key, 1) > step.cycle]
        if not last_step.require_success:
            attempts = self.window_node_attempts.get(window.key, {})
            return [key for key in node_keys if key in completed_nodes or attempts.get(key, 0) >= last_step.cycle]
        success_cycles = self.window_node_success_cycles.get(window.key, {})
        return [
            key
            for key in node_keys
            if key in completed_nodes or any(cycle >= last_step.cycle for cycle in success_cycles.get(key, set()))
        ]

    def _window_progress_completed_count(self, window: ActiveWindow, plan_node_keys: Iterable[str]) -> int:
        if not window.mode.repeat_last_cycle:
            return len(self.window_node_completed.get(window.key, set()))
        last_step = self._last_sequence_step(window.mode)
        if last_step is None:
            return 0
        if not last_step.require_success:
            attempts = self.window_node_attempts.get(window.key, {})
            return len([key for key in plan_node_keys if attempts.get(key, 0) >= last_step.cycle])
        success_cycles = self.window_node_success_cycles.get(window.key, {})
        return len(
            [
                key
                for key in plan_node_keys
                if any(cycle >= last_step.cycle for cycle in success_cycles.get(key, set()))
            ]
        )

    def _window_cycle_pending_nodes(
        self,
        window: ActiveWindow,
        node_keys: list[str],
        cycle: int,
        completed_nodes: Iterable[str],
    ) -> list[dict[str, Any]]:
        completed_set = set(completed_nodes)
        pending: list[dict[str, Any]] = []
        for node_key in node_keys:
            if node_key in completed_set:
                continue
            if self._peek_next_node_cycle(window, node_key) > cycle:
                continue
            config = self.node_configs.get(node_key)
            node = self.nodes.get(node_key)
            pending.append(
                {
                    "node_key": node_key,
                    "node_id": config.node_id if config is not None else node.index if node is not None else None,
                    "name": config.name if config is not None else str(node.index) if node is not None else node_key,
                }
            )
        return pending

    def _window_plan_minutes(self, window: ActiveWindow) -> int:
        step = self._last_sequence_step(window.mode)
        return step.death_minutes if step else self._fallback_death_minutes()

    def _build_reboot_ranking(self, daily: dict[str, Any]) -> list[dict[str, Any]]:
        ranking = sorted(
            (
                {
                    "index": metrics.index,
                    "reboot_count": metrics.reboot_count,
                    "run_seconds": metrics.run_seconds,
                    "last_event_time": metrics.last_event_time,
                }
                for metrics in daily.values()
            ),
            key=lambda item: (item["reboot_count"], item["run_seconds"]),
            reverse=True,
        )
        return ranking[:10]

    def _build_node_plan_map(self) -> dict[str, str]:
        return {
            node.key: node.plan_id
            for node in self.node_configs.values()
            if node.automation_enabled and node.plan_id
        }

    def _node_keys_for_plan(self, plan_id: str) -> tuple[str, ...]:
        return tuple(
            key
            for key in self.indexes
            if self.node_plan_by_index.get(key) == plan_id and key not in self.node_tombstones
        )

    def _active_window_for_node(
        self,
        index: str,
        active_windows: tuple[ActiveWindow, ...],
    ) -> ActiveWindow | None:
        plan_id = self.node_plan_by_index.get(index)
        if plan_id is None:
            return None
        for active_window in active_windows:
            if active_window.plan_config.id == plan_id:
                return active_window
        return None

    def _sequence_step_for_ordinal(
        self,
        mode: SchedulerMode,
        ordinal: int,
        plan_size: int,
    ) -> ModeSequenceStep | None:
        if plan_size <= 0 or not mode.sequence:
            return None
        sorted_steps = sorted(mode.sequence, key=lambda item: item.cycle)
        return sorted_steps[min(ordinal // plan_size, len(sorted_steps) - 1)]

    def _manual_scheduler_mode(self, mode: Mode) -> SchedulerMode | None:
        if mode in {Mode.Run, Mode.Run_Chicken, Mode.Run_PIG, Mode.Run_World}:
            return self.scheduler.modes.get(mode.value)
        return self.scheduler.modes.get("Run")

    def _fallback_death_minutes(self) -> int:
        run_mode = self.scheduler.modes.get("Run")
        step = self._last_sequence_step(run_mode) if run_mode else None
        return step.death_minutes if step else 1

    def _sequence_step_for_cycle(self, mode: SchedulerMode, cycle: int) -> ModeSequenceStep | None:
        if cycle <= 0 or not mode.sequence:
            return None
        sorted_steps = sorted(mode.sequence, key=lambda item: item.cycle)
        for step in sorted_steps:
            if step.cycle >= cycle:
                return step
        if mode.repeat_last_cycle:
            return sorted_steps[-1]
        return None

    @staticmethod
    def _metric_cycle_for_step(attempt_cycle: int, step: ModeSequenceStep) -> int:
        return min(int(attempt_cycle), int(step.cycle))

    def _peek_next_node_cycle(self, active_window: ActiveWindow, index: str) -> int:
        next_cycles = self.window_node_next_cycles.get(active_window.key, {})
        if index in next_cycles:
            cycle = next_cycles[index]
            step = self._sequence_step_for_cycle(active_window.mode, max(1, cycle))
            return step.cycle if step is not None else cycle
        attempts = self.window_node_attempts.get(active_window.key, {})
        return self._cycle_after(active_window.mode, attempts.get(index, 0))

    def _candidate_sort_key(
        self, candidate: LaunchCandidate, index_order: dict[str, int], *, now: datetime | None = None,
    ) -> tuple[int, datetime, int, int, int, int, int]:
        until = candidate.node.core_auto_reboot_backoff_until
        fuse_due = until is not None and until <= (now or datetime.now())
        index_rank = index_order.get(candidate.node.key, len(index_order))
        retry_position = self.window_node_retry_positions.get(candidate.active_window.key, {}).get(candidate.node.key)
        retry_rank = 1 if retry_position is not None else 0
        retry_order = retry_position or 0
        return (
            0 if fuse_due else 1, until if fuse_due else datetime.min,
            0 if candidate.plan.priority == "quick" else 1,
            candidate.plan.attempt_cycle or candidate.plan.cycle, retry_rank, retry_order, index_rank,
        )

    def _record_node_attempt(self, node: EmulatorNode, active_window: ActiveWindow, plan: RunPlan) -> None:
        cycle = plan.attempt_cycle or plan.cycle
        plan_id = active_window.plan_config.id
        self.current_times += 1
        self.group_current_times[plan_id] = self.group_current_times.get(plan_id, 0) + 1
        self.window_node_attempts.setdefault(active_window.key, {})[node.key] = cycle
        self.window_node_next_cycles.setdefault(active_window.key, {})[node.key] = cycle

    def _record_node_completion(self, index: str, active_window: ActiveWindow | None, cycle: int | None) -> None:
        if active_window is None or cycle is None:
            return
        success_cycles = self.window_node_success_cycles.setdefault(active_window.key, {}).setdefault(index, set())
        success_cycles.add(cycle)
        self._advance_node_cycle(index, active_window, cycle)
        last_step = self._last_sequence_step(active_window.mode)
        if not active_window.mode.repeat_last_cycle and last_step and cycle >= last_step.cycle:
            self.window_node_completed.setdefault(active_window.key, set()).add(index)

    def _record_node_timeout(self, index: str, active_window: ActiveWindow | None, cycle: int | None) -> None:
        if active_window is None or cycle is None:
            return
        step_for_cycle = self._sequence_step_for_cycle(active_window.mode, cycle)
        if step_for_cycle is None:
            return
        if step_for_cycle.require_success:
            self._mark_node_retry(index, active_window, cycle)
            return
        self._record_node_completion(index, active_window, cycle)

    def _record_node_retry(self, index: str, active_window: ActiveWindow | None, cycle: int | None) -> None:
        if active_window is None or cycle is None:
            return
        self._mark_node_retry(index, active_window, cycle)

    def _advance_node_cycle(self, index: str, active_window: ActiveWindow, cycle: int) -> None:
        self.nodes[index].reset_core_auto_reboot_backoff()
        next_cycle = self._cycle_after(active_window.mode, cycle)
        self.window_node_next_cycles.setdefault(active_window.key, {})[index] = next_cycle
        self._clear_node_retry(index, active_window)

    def _mark_node_retry(self, index: str, active_window: ActiveWindow, cycle: int) -> None:
        self.window_node_next_cycles.setdefault(active_window.key, {})[index] = max(1, int(cycle))
        self.window_node_retry_positions.setdefault(active_window.key, {})[index] = self._next_retry_position()

    def _clear_node_retry(self, index: str, active_window: ActiveWindow) -> None:
        retries = self.window_node_retry_positions.setdefault(active_window.key, {})
        retries.pop(index, None)

    def _cycle_after(self, mode: SchedulerMode, cycle: int) -> int:
        following = [step.cycle for step in mode.sequence if step.cycle > cycle]
        if following:
            return min(following)
        if mode.repeat_last_cycle and mode.sequence:
            return max(step.cycle for step in mode.sequence)
        return max(1, int(cycle) + 1)

    def _last_sequence_step(self, mode: SchedulerMode) -> ModeSequenceStep | None:
        if not mode.sequence:
            return None
        return max(mode.sequence, key=lambda item: item.cycle)

    def prepare_config_update(self, next_config: AppConfig) -> PreparedTaskCenterConfigUpdate:
        next_keys = tuple(node.key for node in next_config.nodes)
        next_key_set = set(next_keys)
        if len(next_key_set) != len(next_keys):
            raise ValueError("node keys must be unique")
        changed_mode_ids = {
            mode_id
            for mode_id in set(self.scheduler.modes) | set(next_config.scheduler.modes)
            if self._mode_execution_signature(self.scheduler.modes.get(mode_id))
            != self._mode_execution_signature(next_config.scheduler.modes.get(mode_id))
        }
        tracked_window_keys = set(self.current_window_keys)
        for progress in (
            self.window_node_attempts,
            self.window_node_next_cycles,
            self.window_node_retry_positions,
            self.window_node_success_cycles,
            self.window_node_completed,
        ):
            tracked_window_keys.update(progress)
        old_window_modes: dict[str, str] = {}
        old_window_plans: dict[str, str] = {}
        for plan in self.scheduler.plans:
            for window in plan.schedule:
                key = window.key(plan.id)
                old_window_modes[key] = window.mode_id
                old_window_plans[key] = plan.id
        reset_windows = frozenset(
            key
            for key in tracked_window_keys
            if old_window_modes.get(key) in changed_mode_ids
        )
        reset_plans = frozenset(
            old_window_plans[key] for key in reset_windows if key in old_window_plans
        )
        return PreparedTaskCenterConfigUpdate(
            owner_id=id(self),
            base_generation=self._config_generation,
            next_config=next_config,
            removed_keys=tuple(key for key in self.indexes if key not in next_key_set),
            reset_window_keys=reset_windows,
            reset_plan_ids=reset_plans,
            reset_mode_ids=frozenset(changed_mode_ids),
            previous_state=self._capture_config_update_state(),
        )

    def commit_config_update(self, prepared: PreparedTaskCenterConfigUpdate) -> None:
        self._validate_prepared_config_update(prepared)
        if prepared.aborted:
            raise RuntimeError("config update was aborted")
        if prepared.commit_started:
            raise RuntimeError("config update was already committed")
        if prepared.base_generation != self._config_generation:
            raise RuntimeError("config update is stale")

        prepared.commit_started = True
        next_config = prepared.next_config
        previous_node_plans = dict(self.node_plan_by_index)
        next_node_configs = {node.key: node for node in next_config.nodes}
        configured_indexes = tuple(node.key for node in next_config.nodes)
        next_indexes = tuple(
            key for key in configured_indexes if key not in self.node_tombstones
        )

        self.config = next_config
        previous_runtime = self.runtime
        self.runtime = next_config.runtime
        self.hash_list = next_config.hash_list
        self.click_targets = next_config.click_targets
        self.screenshot_detection = next_config.screenshot_detection
        self.scheduler = next_config.scheduler
        self.node_configs = next_node_configs
        self.indexes = next_indexes
        self.plans = {plan.id: plan for plan in self.scheduler.plans}
        self.node_plan_by_index = self._build_node_plan_map()

        for key in configured_indexes:
            if key in self.node_tombstones:
                continue
            node_config = next_node_configs[key]
            node = self.nodes.get(key)
            if node is None:
                node = EmulatorNode(
                    core_id=node_config.core_id,
                    index=node_config.node_id,
                    runtime_windows=list(node_config.runtime_windows) if node_config.runtime_windows else None,
                )
                self.nodes[key] = node
                self.actors[key] = self._create_actor(node)
            else:
                node.runtime_windows = list(node_config.runtime_windows) if node_config.runtime_windows else None

        for key in prepared.removed_keys:
            node = self.nodes.get(key)
            if node is None:
                continue
            self._script_priority_inspect.pop(key, None)
            self.node_tombstones.setdefault(
                key,
                NodeTombstone(key=key, requires_quit=True),
            )
            if self._actor_for(key).launch_in_flight:
                node.status = True
            self._pending_window_exit_stops.discard(key)
            self._detach_node_scheduler_context(node)

        changed_plan_keys = {
            key
            for key in set(previous_node_plans) | set(self.node_plan_by_index)
            if previous_node_plans.get(key) != self.node_plan_by_index.get(key)
        }
        for key in set(prepared.removed_keys) | changed_plan_keys:
            self._remove_node_window_progress(key)
            if key not in prepared.removed_keys:
                node = self.nodes[key]
                node.reset_core_auto_reboot_backoff()
                if (node.run_window_key in prepared.reset_window_keys or node.run_plan_id in prepared.reset_plan_ids
                        or previous_node_plans.get(node.key) in prepared.reset_plan_ids
                        or self.node_plan_by_index.get(node.key) in prepared.reset_plan_ids):
                    self._script_priority_inspect.pop(node.key, None)
                if node.status and node.run_source != "manual":
                    self._detach_node_scheduler_context(node)
                    self._pending_window_exit_stops.add(key)

        self.group_current_times = {
            plan.id: 0 if plan.id in prepared.reset_plan_ids else self.group_current_times.get(plan.id, 0)
            for plan in self.scheduler.plans
        }
        self._set_active_windows(self._remap_active_windows(self.current_windows, self.scheduler))
        self._window_metric_recovery_blocked.update(prepared.reset_window_keys)
        for window_key in prepared.reset_window_keys:
            self._window_progress_generation[window_key] = self._window_progress_generation.get(window_key, 0) + 1
            self.window_node_attempts[window_key] = {}
            self.window_node_next_cycles[window_key] = {}
            self.window_node_retry_positions[window_key] = {}
            self.window_node_success_cycles[window_key] = {}
            self.window_node_completed[window_key] = set()
        if prepared.reset_window_keys:
            for node in self.nodes.values():
                if (node.run_window_key in prepared.reset_window_keys
                        or node.run_plan_id in prepared.reset_plan_ids
                        or previous_node_plans.get(node.key) in prepared.reset_plan_ids
                        or self.node_plan_by_index.get(node.key) in prepared.reset_plan_ids):
                    node.reset_core_auto_reboot_backoff()
                if (
                    node.status
                    and node.run_source != "manual"
                    and node.run_mode_id in prepared.reset_mode_ids
                ):
                    self._detach_node_scheduler_context(node)
        self.current_times = sum(self.group_current_times.values())
        self.retry_sequence = max(
            (
                position
                for positions in self.window_node_retry_positions.values()
                for position in positions.values()
            ),
            default=0,
        )
        self.launch_queue = [
            key
            for key in self.launch_queue
            if key in self.node_configs and key not in self.node_tombstones
        ]
        for actor in self.actors.values():
            actor.runtime = self.runtime

        self._config_generation += 1
        if previous_runtime != self.runtime:
            self.admission.changed.set()
            self.replan_event.set()
            self.rebuild_launch_queue(self.current_windows)
        prepared.committed = True
        self._save_runtime_snapshot(sync=True)

    async def abort_config_update(self, prepared: PreparedTaskCenterConfigUpdate) -> None:
        self._validate_prepared_config_update(prepared, require_current=False)
        if prepared.finalized:
            raise RuntimeError("finalized config update cannot be aborted")
        if prepared.aborted:
            return
        if prepared.commit_started:
            await self._restore_config_update_state(prepared.previous_state)
            self._config_generation += 1
            self._save_runtime_snapshot(sync=True)
        prepared.aborted = True

    async def finalize_config_update(
        self,
        prepared: PreparedTaskCenterConfigUpdate,
        *,
        reconcile: bool = True,
        reconcile_tombstones: bool = True,
    ) -> None:
        self._validate_prepared_config_update(prepared, require_current=False)
        if prepared.aborted or not prepared.committed:
            raise RuntimeError("config update must be committed before finalize")
        if prepared.finalized:
            return
        prepared.finalized = True

        for key in self.indexes:
            actor = self.actors.get(key)
            if actor is None:
                continue
            try:
                worker = actor.worker_task
                if (
                    worker is None
                    or worker.done()
                    or worker.get_loop() is not asyncio.get_running_loop()
                ):
                    actor.mark_config_changed()
                else:
                    await actor.ask(NodeEventType.CONFIG_CHANGED, wait=False)
            except Exception as error:
                log.warning(f"failed to notify actor after config commit: {key} {error}")
        if reconcile_tombstones:
            await self.reconcile_node_tombstones()
        if reconcile:
            await self.reconcile_now("scheduler config changed")

    async def reconcile_node_tombstones(self) -> None:
        if self._hard_stop_in_progress():
            return
        if self._screenshot_retry_connections:
            connections = self.commands.registry.connections
            for key, previous in tuple(self._screenshot_retry_connections.items()):
                current = connections.get(self.nodes[key].core_id)
                if current is not None and current is not previous:
                    self._clear_screenshot_retry(key)
                    self.replan_event.set()
        lifecycle_generation = self._lifecycle_generation
        async with self._node_tombstone_lock:
            changed = False
            for key, tombstone in list(self.node_tombstones.items()):
                if self._hard_stop_in_progress() or lifecycle_generation != self._lifecycle_generation:
                    break
                if self.node_tombstones.get(key) is not tombstone:
                    continue
                if self.is_maintenance_target(key):
                    continue
                node = self.nodes.get(key)
                actor = self.actors.get(key)
                if node is None:
                    if actor is not None:
                        node = actor.node
                    else:
                        try:
                            identity = NodeKey.parse(key)
                        except (TypeError, ValueError) as error:
                            if tombstone.last_error != str(error):
                                tombstone.last_error = str(error)
                                changed = True
                            log.warning(f"invalid node tombstone retained during cleanup: {key} {error}")
                            continue
                        node = EmulatorNode(core_id=identity.core_id, index=identity.node_id)
                    self.nodes[key] = node
                if actor is None:
                    actor = self._create_actor(node)
                    self.actors[key] = actor
                tombstone.attempts += 1
                tombstone.last_attempt_at = datetime.now()
                replacement: EmulatorNode | None = None
                replacement_actor: NodeActor | None = None
                try:
                    if tombstone.requires_quit:
                        accepted = await self._quit_node(
                            node, Mode.Quit_Patch, event_source="config", reason="node_removed_from_config",
                        )
                        if not accepted:
                            continue
                    await actor.stop()
                    replacement_config = self.node_configs.get(key)
                    if replacement_config is not None:
                        replacement = EmulatorNode(
                            core_id=replacement_config.core_id,
                            index=replacement_config.node_id,
                            runtime_windows=(
                                list(replacement_config.runtime_windows)
                                if replacement_config.runtime_windows
                                else None
                            ),
                        )
                        replacement_actor = self._create_actor(replacement)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    continue
                except Exception as error:
                    if tombstone.last_error != str(error):
                        tombstone.last_error = str(error)
                        changed = True
                    log.warning(
                        f"node tombstone cleanup failed: {key} "
                        f"attempt={tombstone.attempts} error={error}"
                    )
                    continue
                if self.node_tombstones.get(key) is not tombstone or self.is_maintenance_target(key):
                    continue
                self.node_tombstones.pop(key, None)
                self.actors.pop(key, None)
                self.nodes.pop(key, None)
                self._clear_screenshot_retry(key)
                self._timeout_quit_retry_after.pop(key, None)
                self._node_decision_locks.pop(key, None)
                self._running_list_stop_grace_until.pop(key, None)
                self._record_stability_event(key, "reset", 0, datetime.now())
                if replacement is not None and replacement_actor is not None:
                    self.nodes[key] = replacement
                    self.actors[key] = replacement_actor
                self.indexes = tuple(
                    node.key
                    for node in self.config.nodes
                    if node.key not in self.node_tombstones
                )
                changed = True
            if changed:
                self._save_runtime_snapshot()

    async def update_scheduler_config(
        self,
        scheduler: SchedulerConfig,
        nodes: tuple[NodeConfig, ...] | None = None,
        *,
        reconcile: bool = True,
    ) -> None:
        next_config = replace(
            self.config,
            scheduler=scheduler,
            nodes=self.config.nodes if nodes is None else nodes,
        )
        prepared = self.prepare_config_update(next_config)
        try:
            self.commit_config_update(prepared)
        except Exception:
            await self.abort_config_update(prepared)
            raise
        await self.finalize_config_update(prepared, reconcile=reconcile)

    def _capture_config_update_state(self) -> dict[str, Any]:
        return {
            "config": self.config,
            "runtime": self.runtime,
            "hash_list": self.hash_list,
            "click_targets": self.click_targets,
            "screenshot_detection": self.screenshot_detection,
            "scheduler": self.scheduler,
            "node_configs": dict(self.node_configs),
            "indexes": tuple(self.indexes),
            "plans": dict(self.plans),
            "node_plan_by_index": dict(self.node_plan_by_index),
            "nodes": dict(self.nodes),
            "actors": dict(self.actors),
            "node_tombstones": dict(self.node_tombstones),
            "node_decision_locks": dict(self._node_decision_locks),
            "running_list_stop_grace_until": dict(self._running_list_stop_grace_until),
            "pending_window_exit_stops": set(self._pending_window_exit_stops),
            "window_progress_generation": dict(self._window_progress_generation),
            "window_metric_recovery_blocked": set(self._window_metric_recovery_blocked),
            "group_current_times": dict(self.group_current_times),
            "window_node_attempts": deepcopy(self.window_node_attempts),
            "window_node_next_cycles": deepcopy(self.window_node_next_cycles),
            "window_node_retry_positions": deepcopy(self.window_node_retry_positions),
            "window_node_success_cycles": deepcopy(self.window_node_success_cycles),
            "window_node_completed": deepcopy(self.window_node_completed),
            "retry_sequence": self.retry_sequence,
            "current_times": self.current_times,
            "current_window": self.current_window,
            "current_windows": self.current_windows,
            "current_window_keys": self.current_window_keys,
            "launch_queue": list(self.launch_queue),
            "last_replan_reason": self.last_replan_reason,
            "last_replan_time": self.last_replan_time,
            "replan_event_set": self.replan_event.is_set(),
            "node_states": {
                key: self._serializable_node_state(node)
                for key, node in self.nodes.items()
            },
            "node_runtime_windows": {
                key: list(node.runtime_windows) if node.runtime_windows is not None else None
                for key, node in self.nodes.items()
            },
            "actor_runtimes": {key: actor.runtime for key, actor in self.actors.items()},
        }

    async def _restore_config_update_state(self, state: dict[str, Any]) -> None:
        previous_actors = state["actors"]
        added_actors = [
            (key, actor)
            for key, actor in self.actors.items()
            if previous_actors.get(key) is not actor
        ]
        self.config = state["config"]
        self.runtime = state["runtime"]
        self.hash_list = state["hash_list"]
        self.click_targets = state["click_targets"]
        self.screenshot_detection = state["screenshot_detection"]
        self.scheduler = state["scheduler"]
        self.node_configs = dict(state["node_configs"])
        self.indexes = tuple(state["indexes"])
        self.plans = dict(state["plans"])
        self.node_plan_by_index = dict(state["node_plan_by_index"])
        self.nodes = dict(state["nodes"])
        self.actors = dict(previous_actors)
        self.node_tombstones = dict(state["node_tombstones"])
        self._node_decision_locks = dict(state["node_decision_locks"])
        self._running_list_stop_grace_until = dict(state["running_list_stop_grace_until"])
        self._pending_window_exit_stops = set(state["pending_window_exit_stops"])
        self._window_progress_generation = dict(state["window_progress_generation"])
        self._window_metric_recovery_blocked = set(state["window_metric_recovery_blocked"])
        self.group_current_times = dict(state["group_current_times"])
        self.window_node_attempts = deepcopy(state["window_node_attempts"])
        self.window_node_next_cycles = deepcopy(state["window_node_next_cycles"])
        self.window_node_retry_positions = deepcopy(state["window_node_retry_positions"])
        self.window_node_success_cycles = deepcopy(state["window_node_success_cycles"])
        self.window_node_completed = deepcopy(state["window_node_completed"])
        self.retry_sequence = state["retry_sequence"]
        self.current_times = state["current_times"]
        self.current_window = state["current_window"]
        self.current_windows = state["current_windows"]
        self.current_window_keys = state["current_window_keys"]
        self.launch_queue = list(state["launch_queue"])
        self.last_replan_reason = state["last_replan_reason"]
        self.last_replan_time = state["last_replan_time"]
        if state["replan_event_set"]:
            self.replan_event.set()
        else:
            self.replan_event.clear()
        for key, node_state in state["node_states"].items():
            node = self.nodes.get(key)
            if node is not None:
                node.update_state(**self._parse_node_state(node_state))
        for key, runtime_windows in state["node_runtime_windows"].items():
            node = self.nodes.get(key)
            if node is not None:
                node.runtime_windows = list(runtime_windows) if runtime_windows is not None else None
        for key, actor in self.actors.items():
            actor.runtime = state["actor_runtimes"].get(key, self.runtime)
        for key, actor in added_actors:
            try:
                await actor.stop()
            except Exception as error:
                log.warning(f"failed to stop added actor during config abort: {key} {error}")

    def _validate_prepared_config_update(
        self,
        prepared: PreparedTaskCenterConfigUpdate,
        *,
        require_current: bool = True,
    ) -> None:
        if prepared.owner_id != id(self):
            raise RuntimeError("config update belongs to another task center")
        if require_current and prepared.base_generation != self._config_generation:
            raise RuntimeError("config update is stale")

    @staticmethod
    def _mode_execution_signature(mode: SchedulerMode | None) -> tuple[Any, ...] | None:
        if mode is None:
            return None
        return (mode.repeat_last_cycle, mode.sequence)

    @staticmethod
    def _remap_active_windows(
        current_windows: tuple[ActiveWindow, ...],
        scheduler: SchedulerConfig,
    ) -> tuple[ActiveWindow, ...]:
        next_windows: dict[str, tuple[SchedulePlan, ScheduleWindow, SchedulerMode]] = {}
        for plan in scheduler.plans:
            for window in plan.schedule:
                mode = scheduler.modes.get(window.mode_id)
                if mode is not None:
                    next_windows[window.key(plan.id)] = (plan, window, mode)
        remapped: list[ActiveWindow] = []
        for current in current_windows:
            resolved = next_windows.get(current.key)
            if resolved is None:
                continue
            plan, window, mode = resolved
            remapped.append(
                ActiveWindow(
                    plan_config=plan,
                    window=window,
                    mode=mode,
                    occurrence_date=current.occurrence_date,
                )
            )
        return tuple(remapped)

    @staticmethod
    def _detach_node_scheduler_context(node: EmulatorNode) -> None:
        node.run_plan_id = None
        node.run_plan_name = None
        node.run_mode_id = None
        node.run_cycle = None
        node.run_window_key = None
        node.run_occurrence_date = None
        node.run_priority = None
        node.run_death_minutes = None
        if node.run_source != "manual":
            node.run_source = "config_reset"

    def _remove_node_window_progress(self, key: str) -> None:
        for progress in (
            self.window_node_attempts,
            self.window_node_next_cycles,
            self.window_node_retry_positions,
        ):
            for nodes in progress.values():
                nodes.pop(key, None)
        for nodes in self.window_node_success_cycles.values():
            nodes.pop(key, None)
        for nodes in self.window_node_completed.values():
            nodes.discard(key)
