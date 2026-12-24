from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock

from .events import LaunchDeferred
from .identity import node_key


@dataclass(frozen=True)
class Occupancy:
    regular: frozenset[str]
    maintenance: frozenset[str]
    sample_trusted: bool


@dataclass(frozen=True)
class Slots:
    maintenance: int
    regular: int


def allocate_slots(
    capacity: int, concurrency: int, regular: int, maintenance: int, ready: int,
    *, sample_trusted: bool, launch_gate_allows_regular: bool = True, host_exclusive: bool = False,
) -> Slots:
    if host_exclusive or not sample_trusted:
        return Slots(0, 0)
    free = capacity - regular - maintenance
    if regular < capacity:
        extra = min(ready, max(0, concurrency - maintenance), max(0, free))
    elif regular == capacity and maintenance == 0:
        extra = min(ready, concurrency, 1)
    else:
        extra = 0
    return Slots(extra, max(0, free - extra) if launch_gate_allows_regular else 0)


class UnifiedAdmission:
    """One global capacity, with claims covering the interval before commands are confirmed."""

    def __init__(self, maintenance_concurrency: int = 4) -> None:
        if maintenance_concurrency < 1:
            raise ValueError("maintenance_concurrency must be positive")
        self._lock = RLock()
        self._concurrency = maintenance_concurrency
        self._capacity: Callable[[], int] = lambda: 0
        self._sources: Callable[[], Iterable[str]] = tuple
        self._connections: Callable[[], Mapping[str, object | None]] = dict
        self.changed = asyncio.Event()
        self._drain = False
        self._hosts: set[str] = set()
        self._online: dict[str, tuple[bool, int | None]] = {}  # invisible, exit sample barrier
        self._intercepts: dict[str, bool] = {}  # queue order; value marks readiness
        self._limits: dict[str, int] = {}
        self._closed_gates: set[str] = set()
        self._regular: set[str] = set()
        self._core_actions: set[str] = set()
        self._samples: dict[str, set[str]] = {}
        self._sample_connections: dict[str, object] = {}
        self._sample_versions: dict[str, int] = {}
        self._uncertain: dict[str, int] = {}
        self._sample_version = 0

    def bind(
        self, capacity: Callable[[], int], sources: Callable[[], Iterable[str]],
        connections: Callable[[], Mapping[str, object | None]],
    ) -> None:
        with self._lock:
            self._capacity, self._sources, self._connections = capacity, sources, connections

    def begin_sample(self) -> int:
        with self._lock:
            self._sample_version += 1
            return self._sample_version

    def needs_initial_sample(self) -> bool:
        with self._lock:
            return not self._sample_versions

    def record_sample(
        self, core_id: str, connection: object | None, version: int, non_idle: Iterable[int] | None,
    ) -> None:
        with self._lock:
            if version < self._sample_versions.get(core_id, 0) or connection is not self._connections().get(core_id):
                return
            self._sample_versions[core_id] = version
            if non_idle is None or connection is None:
                self._sample_connections.pop(core_id, None)
            else:
                self._samples[core_id] = {node_key(core_id, index) for index in non_idle}
                self._sample_connections[core_id] = connection
                self._uncertain = {
                    key: since for key, since in self._uncertain.items()
                    if not key.startswith(f"{core_id}:") or since >= version
                }
            self.changed.set()

    def compute_occupancy(self) -> Occupancy:
        with self._lock:
            cores = self._connections()
            for key in tuple(self._intercepts):
                if key.split(":", 1)[0] not in cores:
                    del self._intercepts[key]
                    self._limits.pop(key, None)
            trusted = all(
                connection is not None and self._sample_connections.get(core_id) is connection
                for core_id, connection in cores.items()
            )
            maintenance = set(self._online)
            regular = set(self._sources()) | self._regular | self._uncertain.keys()
            for core_id in cores:
                regular.update(self._samples.get(core_id, ()))
            return Occupancy(frozenset(regular - maintenance), frozenset(maintenance), trusted)

    def _ready_targets(self, occupancy: Occupancy) -> list[str]:
        busy = occupancy.regular | occupancy.maintenance
        available = self._sample_connections.keys() - self._hosts - self._core_actions
        return [
            key for key, ready in self._intercepts.items()
            if ready and key not in busy and key.split(":", 1)[0] in available
            and sum(item.startswith(key.split(":", 1)[0] + ":") for item in self._online)
            < self._limits.get(key, self._concurrency)
        ]

    def regular_slots(self, core_id: str | None = None) -> int:
        with self._lock:
            if not self._has_regular_target(core_id):
                return 0
            return self._slots(self.compute_occupancy()).regular

    def _has_regular_target(self, core_id: str | None = None) -> bool:
        cores = self._connections().keys() if core_id is None else {core_id}
        return not self._drain and bool(cores - self._hosts - self._closed_gates - self._core_actions)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            occupancy = self.compute_occupancy()
            slots = self._slots(occupancy)
            return {
                "capacity": self._capacity(), "maintenance_concurrency": self._concurrency,
                "regular_occupied": len(occupancy.regular), "maintenance_occupied": len(occupancy.maintenance),
                "sample_trusted": occupancy.sample_trusted, "drain": self._drain,
                "regular_slots": slots.regular if self._has_regular_target() else 0,
                "maintenance_slots": slots.maintenance, "host_exclusive_cores": sorted(self._hosts),
                "launch_gate_busy_cores": sorted(self._closed_gates),
            }

    def _slots(self, occupancy: Occupancy, ready: int | None = None, concurrency: int | None = None) -> Slots:
        if ready is None:
            targets = self._ready_targets(occupancy)
            ready = len(targets)
            concurrency = max((self._limits.get(key, self._concurrency) for key in targets),
                              default=self._concurrency)
        return allocate_slots(
            self._capacity(), self._concurrency if concurrency is None else concurrency,
            len(occupancy.regular), len(occupancy.maintenance), ready,
            sample_trusted=occupancy.sample_trusted,
        )

    def set_drain(self, active: bool) -> None:
        with self._lock:
            self._drain = active
            self.changed.set()

    def set_launch_gate(self, core_id: str, *, allows_regular: bool) -> None:
        with self._lock:
            (self._closed_gates.discard if allows_regular else self._closed_gates.add)(core_id)
            self.changed.set()

    def register_host_exclusive(self, core_id: str) -> bool:
        with self._lock:
            if core_id in self._hosts or core_id in self._core_actions:
                return False
            self._hosts.add(core_id)
            self.changed.set()
            return True

    def host_exclusive_ready(self, core_id: str, *, allow_running: bool = False) -> bool:
        with self._lock:
            occupancy = self.compute_occupancy()
            occupied = self._regular | self._uncertain.keys() | occupancy.maintenance if allow_running else (
                occupancy.regular | occupancy.maintenance)
            return (
                core_id in self._hosts and self._core_sample_trusted(core_id)
                and not any(key.startswith(f"{core_id}:") for key in occupied)
            )

    def host_is_draining(self, core_id: str) -> bool:
        with self._lock:
            return core_id in self._hosts

    def restore_host_exclusive(self, core_id: str) -> None:
        with self._lock:
            self._hosts.add(core_id)
            self.changed.set()

    def release_host_exclusive(self, core_id: str) -> None:
        with self._lock:
            self._hosts.remove(core_id)
            self.changed.set()

    def set_intercept(self, key: str, active: bool = True, *, ready: bool = True,
                      concurrency: int | None = None) -> None:
        with self._lock:
            if active:
                self._intercepts[key] = ready
                if concurrency is not None:
                    self._limits[key] = concurrency
            else:
                self._intercepts.pop(key, None)
                self._limits.pop(key, None)
            self.changed.set()

    def is_intercepted(self, key: str) -> bool:
        with self._lock:
            return key in self._intercepts

    def notify_regular_stopped(self, key: str) -> None:
        """Retain the slot until list2 confirms that exit has finished."""
        with self._lock:
            self._uncertain[key] = self._sample_version
            self.changed.set()

    def confirm_sampled_idle(self, key: str) -> bool:
        with self._lock:
            core_id = key.split(":", 1)[0]
            return self._core_sample_trusted(core_id) and key not in self._samples[core_id] and key not in self._regular

    def claim_node_online(self, *, invisible: bool = True) -> str | None:
        claimed = self.claim_node_group(limit=1, invisible=invisible)
        return claimed[0] if claimed else None

    def claim_node_group(self, core_id: str | None = None, *, keys: Iterable[str] | None = None,
                         concurrency: int | None = None, limit: int = 12, invisible: bool = True) -> tuple[str, ...]:
        with self._lock:
            occupancy = self.compute_occupancy()
            targets = self._ready_targets(occupancy)
            if not targets:
                return ()
            core_id = core_id if core_id is not None else targets[0].split(":", 1)[0]
            selected = None if keys is None else set(keys)
            candidates = [key for key in targets if key.startswith(f"{core_id}:")
                          and (selected is None or key in selected)]
            active = sum(key.startswith(f"{core_id}:") for key in self._online)
            budget = self._concurrency if concurrency is None else concurrency
            slots = self._slots(occupancy, len(candidates), budget).maintenance
            claimed = tuple(candidates[:min(12, limit, slots, max(0, budget - active))])
            for key in claimed:
                self._online[key] = (invisible, None)
            if claimed:
                self.changed.set()
            return claimed

    def restore_node_online(self, key: str) -> None:
        with self._lock:
            self._online[key] = (True, None)
            self.changed.set()

    def release_confirmed_online(self, key: str) -> None:
        with self._lock:
            del self._online[key]
            self.changed.set()

    def release_node_online(self, key: str) -> bool:
        """Release after a current sample confirms exit; leave a disconnected claim in M."""
        with self._lock:
            core_id = key.split(":", 1)[0]
            _, exit_barrier = self._online[key]
            if (exit_barrier is None or not self._core_sample_trusted(core_id) or key in self._samples[core_id]
                    or self._sample_versions[core_id] <= exit_barrier):
                return False
            del self._online[key]
            self._intercepts.pop(key, None)
            self._limits.pop(key, None)
            self.changed.set()
            return True

    def mark_maintenance_exit(self, key: str) -> None:
        """Called after the maintenance executor sends its stop command, before obtaining an exit sample."""
        with self._lock:
            invisible, _ = self._online[key]
            self._online[key] = (invisible, self._sample_version)

    def _core_sample_trusted(self, core_id: str) -> bool:
        connection = self._connections().get(core_id)
        return connection is not None and self._sample_connections.get(core_id) is connection

    def unavailable_cores(self) -> list[str]:
        with self._lock:
            return sorted(core_id for core_id in self._connections() if not self._core_sample_trusted(core_id))

    def is_node_owned(self, key: str) -> bool:
        with self._lock:
            return key in self._online

    def core_is_protected(self, core_id: str) -> bool:
        with self._lock:
            return core_id in self._hosts or any(
                key.startswith(f"{core_id}:") for key in (*self._online, *self._intercepts)
            )

    def invisible_nodes(self, core_id: str) -> frozenset[str]:
        with self._lock:
            return frozenset(
                key for key, (hidden, _) in self._online.items() if hidden and key.startswith(f"{core_id}:")
            )

    @contextmanager
    def core_action(self, core_id: str, *, sort: bool = False) -> Iterator[bool]:
        with self._lock:
            allowed = core_id not in self._core_actions and not (
                self.invisible_nodes(core_id) if sort else self.core_is_protected(core_id)
            )
            if allowed:
                self._core_actions.add(core_id)
        try:
            yield allowed
        finally:
            if allowed:
                with self._lock:
                    self._core_actions.remove(core_id)
                    self.changed.set()

    def launch_block(self, key: str) -> LaunchDeferred | None:
        with self._lock:
            core_id = key.split(":", 1)[0]
            if self.is_node_owned(key) or key in self._intercepts or core_id in self._hosts:
                return LaunchDeferred("maintenance")
            if self._drain:
                return LaunchDeferred("drain")
            if core_id in self._closed_gates:
                return LaunchDeferred("launch_gate_busy")
            if core_id in self._core_actions:
                return LaunchDeferred("core_action")
            return None

    def reserve_regular(
        self, key: str, *, continuing: bool = False, relaunch: bool = False, reboot: bool = False,
        allow_over_capacity: bool = False,
    ) -> LaunchDeferred | None:
        with self._lock:
            if blocked := self.launch_block(key):
                return blocked
            occupancy = self.compute_occupancy()
            core_id = key.split(":", 1)[0]
            if not self._core_sample_trusted(core_id):
                return LaunchDeferred("sample_untrusted")
            if not allow_over_capacity and not occupancy.sample_trusted:
                return LaunchDeferred("sample_untrusted")
            if key in self._regular or (key in self._uncertain and not reboot):
                return LaunchDeferred("node_busy")
            if relaunch and key in self._samples[core_id]:
                return LaunchDeferred("node_busy")
            if not continuing and not (reboot and key in occupancy.regular):
                if key in occupancy.regular:
                    return LaunchDeferred("node_busy")
                if not allow_over_capacity and not self._slots(occupancy).regular:
                    return LaunchDeferred("capacity")
            self._regular.add(key)
            return None

    def release_regular(self, key: str, *, uncertain: bool = False) -> None:
        with self._lock:
            self._regular.remove(key)
            if uncertain:
                self._uncertain[key] = self._sample_version
            self.changed.set()

    def maintenance_conflicts(self, *, key: str | None = None, core_id: str | None = None) -> bool:
        with self._lock:
            if key is not None:
                return self.is_node_owned(key)
            if core_id is not None:
                return self.core_is_protected(core_id)
            return bool(self._online or self._hosts or self._intercepts)
