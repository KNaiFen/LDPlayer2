from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class NodeState(str, Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    SCREENSHOTTING = "screenshotting"
    REBOOTING = "rebooting"
    STOPPING = "stopping"
    COOLDOWN = "cooldown"
    DISABLED = "disabled"
    ERROR = "error"


class NodeHealth(str, Enum):
    HEALTHY = "healthy"
    WARNING = "warning"
    CRITICAL = "critical"
    IDLE = "idle"


class NodeEventType(str, Enum):
    LAUNCH_REQUESTED = "launch_requested"
    QUIT_REQUESTED = "quit_requested"
    REBOOT_REQUESTED = "reboot_requested"
    SCREENSHOT_REQUESTED = "screenshot_requested"
    TAP_REQUESTED = "tap_requested"
    ACTIVE_TASK_ACTION_REQUESTED = "active_task_action_requested"
    CONFIG_CHANGED = "config_changed"
    UNEXPECTED_RUNNING = "unexpected_running"
    UNEXPECTED_STOPPED = "unexpected_stopped"
    TIMEOUT_REACHED = "timeout_reached"


@dataclass
class NodeEvent:
    type: NodeEventType
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)
    result_future: Any | None = field(default=None, repr=False)


@dataclass(frozen=True)
class LaunchDeferred:
    reason: str = "launch_gate_busy"


@dataclass
class NodeActionResult:
    accepted: bool
    event: NodeEventType
    index: int
    state: NodeState
    payload: dict[str, Any] = field(default_factory=dict)
    deferred: LaunchDeferred | None = None
