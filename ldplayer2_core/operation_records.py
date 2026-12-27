"""Installation-local startup permits and durable boot-script recovery."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from .config_recovery import atomic_write_bytes, serialize_json
from .cpu_affinity import is_non_idle
from .logger import log
from .utils import CommandExecutionError


class RecordError(RuntimeError):
    pass


class RegularDrainTimeout(RecordError):
    pass


@dataclass(frozen=True)
class GateBudget:
    drain: float = 60
    observe: float = 4
    stagger: float = 5
    boot: float = 90
    operation: float = 120
    quit: float = 35
    quit_retry: float = 15
    group: float = 330
    poll: float = 1.0
    regular_turn: float = 2


class OperationRecords:
    def __init__(self, ldconsole: str, recovery_path: Path, *, records_dir: Path | None = None) -> None:
        self.directory = (
            records_dir if records_dir is not None
            else Path(ldconsole.strip('"')).resolve().parent / "vms" / "operationRecords"
        )
        self.recovery_path = recovery_path

    def _scan(self) -> tuple[dict, list[tuple[Path, bytes, bytes]]]:
        errors = []
        records = []
        play_on_boot = []
        try:
            paths = sorted(self.directory.iterdir())
        except OSError as error:
            paths = []
            errors.append(f"cannot scan operationRecords ({type(error).__name__})")
        for path in paths:
            if path.suffix.lower() != ".record" or path.is_dir():
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    raise ValueError("not a regular record")
                original = path.read_bytes()
                raw = json.loads(original.decode("utf-8-sig"))
                flag = raw["recordInfo"]["playOnBoot"]
                if type(flag) is not bool:
                    raise ValueError("playOnBoot must be boolean")
                if flag:
                    play_on_boot.append(path.name)
                    raw["recordInfo"]["playOnBoot"] = False
                records.append((path, original, serialize_json(raw) if flag else original))
            except (OSError, ValueError, TypeError, KeyError) as error:
                errors.append(f"{path.name}: invalid record or recordInfo.playOnBoot ({type(error).__name__})")
        if not records:
            errors.append("no recognizable operation records")
        return {
            "ok": not errors, "dir": str(self.directory),
            "play_on_boot_files": play_on_boot, "errors": errors,
        }, records

    def status(self) -> dict:
        return self._scan()[0]

    def _save(self, manifest: dict) -> None:
        atomic_write_bytes(self.recovery_path, serialize_json(manifest))

    def load(self, core_id: str) -> dict | None:
        try:
            data = self.recovery_path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            raw = json.loads(data)
            if (raw["schema_version"] not in (1, 2) or raw["core_id"] != core_id
                    or raw["state"] not in ("active", "conflict")
                    or not isinstance(raw["job_id"], str)
                    or (raw["conflict_reason"] is not None and not isinstance(raw["conflict_reason"], str))
                    or not isinstance(raw["records"], list) or not raw["records"]):
                raise ValueError
            if raw["schema_version"] == 1:
                if (type(raw["node_id"]) is not int or raw["node_id"] < 0
                        or type(raw["launched_by_maintenance"]) is not bool):
                    raise ValueError
            elif not _valid_members(raw["members"]):
                raise ValueError
            names = set()
            for record in raw["records"]:
                name = record["filename"]
                if (not isinstance(name, str) or any(c in name for c in "/\\:")
                        or Path(name).suffix.lower() != ".record" or name in names
                        or sha256(base64.b64decode(record["original_b64"], validate=True)).hexdigest()
                        != record["original_sha256"]
                        or not isinstance(record["modified_sha256"], str)
                        or len(record["modified_sha256"]) != 64):
                    raise ValueError
                names.add(name)
        except (ValueError, TypeError, KeyError):
            raise RecordError("invalid binding recovery manifest") from None
        return raw

    def disable(self, *, job_id: str, core_id: str, node_id: int | None = None,
                members: tuple[int, ...] = ()) -> dict:
        if self.load(core_id) is not None:
            raise RecordError("unfinished binding recovery")
        status, records = self._scan()
        if not status["ok"]:
            raise RecordError("; ".join(status["errors"]))
        group = {"schema_version": 2, "members": list(members)} if members else {
            "schema_version": 1, "node_id": node_id, "launched_by_maintenance": False,
        }
        manifest = {
            **group, "job_id": job_id, "core_id": core_id, "state": "active", "conflict_reason": None,
            "records": [{
                "filename": path.name, "original_sha256": sha256(original).hexdigest(),
                "modified_sha256": sha256(modified).hexdigest(),
                "original_b64": base64.b64encode(original).decode("ascii"),
            } for path, original, modified in records],
        }
        self._save(manifest)
        for path, original, modified in records:
            if path.is_symlink() or path.read_bytes() != original:
                raise RecordError(f"{path.name}: changed before disabling the boot script")
            if modified != original:
                atomic_write_bytes(path, modified)
                if path.read_bytes() != modified:
                    raise RecordError(f"{path.name}: boot script write could not be verified")
        return manifest

    def mark_launch(self, manifest: dict) -> None:
        self._save({**manifest, "launched_by_maintenance": True})
        manifest["launched_by_maintenance"] = True

    def restore(self, manifest: dict) -> None:
        errors = []
        restore = []
        for record in manifest["records"]:
            path = self.directory / record["filename"]
            try:
                if path.is_symlink():
                    raise RecordError("record replaced by a link")
                current = sha256(path.read_bytes()).hexdigest()
                if current == record["original_sha256"]:
                    continue
                if current != record["modified_sha256"]:
                    raise RecordError("record was modified externally")
                restore.append((path, record))
            except (OSError, RecordError) as error:
                detail = str(error) if isinstance(error, RecordError) else type(error).__name__
                errors.append(f"{path.name}: {detail}")
        if errors:
            reason = "; ".join(errors)
            self._save({**manifest, "state": "conflict", "conflict_reason": reason})
            raise RecordError(reason)
        for path, record in restore:
            if path.is_symlink() or sha256(path.read_bytes()).hexdigest() != record["modified_sha256"]:
                raise RecordError(f"{path.name}: record changed during restoration")
            original = base64.b64decode(record["original_b64"])
            atomic_write_bytes(path, original)
            if path.read_bytes() != original:
                raise RecordError(f"{path.name}: restored bytes could not be verified")


def _valid_members(members: object) -> bool:
    return (isinstance(members, (tuple, list)) and 1 <= len(members) <= 12
            and all(type(node) is int and node >= 0 for node in members)
            and len(set(members)) == len(members))


class LaunchGate:
    def __init__(self, core_id, records: OperationRecords, retirement_path: Path, list2, quit_node, booted,
                 *, legacy_path: Path | None = None, budget: GateBudget = GateBudget(), on_change=lambda: None,
                 retire=None, poll_list2=None):
        self.core_id, self.records, self.retirement_path = core_id, records, retirement_path
        self.list2, self.quit_node, self.booted = list2, quit_node, booted
        self.poll_list2 = poll_list2
        self.retire = retire
        self.legacy = OperationRecords("", legacy_path, records_dir=records.directory) if legacy_path else None
        self.budget = budget
        self.members: tuple[int, ...] = ()
        self.launched: set[int] = set()
        self._launched_at: dict[int, float] = {}
        self.deadline = 0.0
        self._regular: set[int] = set()
        self._timed_out_regular: set[int] = set()
        self._regular_watchers: dict[int, asyncio.Task] = {}
        self._stopped_regular: set[int] = set()
        self._watchers: set[asyncio.Task] = set()
        self._regular_changed = asyncio.Event()
        self._turn_until = 0.0
        self._recovering = False
        self._state = "conflict" if self.pending else "idle"
        self._on_change = on_change

    @property
    def state(self) -> str:
        return self._state

    @state.setter
    def state(self, value: str) -> None:
        if self._state != value:
            self._state = value
            self._on_change()

    @property
    def pending(self) -> bool:
        return (self.records.recovery_path.exists() or self.retirement_path.exists()
                or bool(self.legacy and self.legacy.recovery_path.exists()))

    def acquire_regular(self, node_id: int) -> bool:
        if self.state != "idle" or node_id in self._regular:
            return False
        self._regular.add(node_id)
        self._stopped_regular.discard(node_id)
        self._turn_until = 0.0
        return True

    def release_regular(self, node_id: int) -> None:
        self._regular.discard(node_id)
        self._timed_out_regular.discard(node_id)
        self._stopped_regular.discard(node_id)
        watcher = self._regular_watchers.pop(node_id, None)
        if watcher is not None:
            watcher.cancel()
        self._regular_changed.set()

    def mark_regular_timed_out(self, node_id: int) -> bool:
        if node_id not in self._regular or node_id not in self._regular_watchers:
            return False
        self._timed_out_regular.add(node_id)
        return True

    def notify_regular_stopped(self, node_id: int | None = None) -> None:
        if node_id is None:
            self._stopped_regular.update(self._regular)
        elif node_id in self._regular:
            self._stopped_regular.add(node_id)

    async def regular(self, node_id: int, command, *, reboot: bool = False):
        takeover = reboot and self.state == "idle" and node_id in self._timed_out_regular
        if takeover:
            watcher = self._regular_watchers.pop(node_id, None)
            if watcher is not None:
                watcher.cancel()
            self._timed_out_regular.discard(node_id)
            self._stopped_regular.discard(node_id)
            self._turn_until = 0.0
        elif not self.acquire_regular(node_id):
            return {"error_code": "launch_gate_busy", "error": "installation launch gate is busy"}
        try:
            previous = (await self.list2()).get(node_id) if reboot else None
        except (CommandExecutionError, OSError, RecordError, ValueError, asyncio.CancelledError) as error:
            if takeover:
                self._watch_regular(node_id, None, failed=True)
                self._timed_out_regular.add(node_id)
            else:
                self.release_regular(node_id)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise RecordError("could not sample the instance before reboot") from error
        try:
            result = await command()
        except BaseException as error:
            rejected_before_stop = getattr(error, "release_launch_gate", False)
            if rejected_before_stop and not takeover:
                self.release_regular(node_id)
            else:
                self._watch_regular(node_id, previous, failed=True)
                if rejected_before_stop:
                    self._timed_out_regular.add(node_id)
            raise
        self._watch_regular(node_id, previous, failed=False)
        return result

    def _watch_regular(self, node_id, previous, *, failed: bool) -> None:
        async def watch():
            loop = asyncio.get_running_loop()
            observed = None
            started = False
            transition = previous is None
            failure_at = loop.time() + self.budget.boot
            while True:
                try:
                    row = (await (self.poll_list2 or self.list2)()).get(node_id)
                    idle = row is not None and not is_non_idle(row)
                    if row is not None and previous is not None:
                        transition = transition or not row.android_started or (
                            (row.dnplayer_pid, row.vbox_pid) != (previous.dnplayer_pid, previous.vbox_pid))
                    if transition and row is not None and not idle:
                        started = True
                    if idle and (failed or started or node_id in self._stopped_regular or loop.time() >= failure_at):
                        return
                    if row is not None and loop.time() >= failure_at and not idle:
                        if node_id not in self._timed_out_regular:
                            self._timed_out_regular.add(node_id)
                            log.warning("regular startup timed out while node {} remains non-idle; retaining launch gate", node_id)
                    if transition and row and row.android_started and await self.booted(node_id):
                        observed = loop.time() if observed is None else observed
                        if loop.time() - observed >= self.budget.observe:
                            return
                    else:
                        observed = None
                except (CommandExecutionError, OSError, RecordError, ValueError) as error:
                    observed = None
                    log.warning("regular startup observation failed for {}: {}", node_id, type(error).__name__)
                await asyncio.sleep(self.budget.poll)

        task = asyncio.create_task(watch())
        self._regular_watchers[node_id] = task
        self._watchers.add(task)

        def finished(done):
            self._watchers.discard(done)
            if self._regular_watchers.get(node_id) is not done:
                return
            self._regular_watchers.pop(node_id, None)
            if done.cancelled() or done.exception() is None:
                self.release_regular(node_id)
            else:
                self._timed_out_regular.discard(node_id)
                log.error("regular startup watcher stopped for {}: {}", node_id, type(done.exception()).__name__)

        task.add_done_callback(finished)

    async def enter(self, job_id: str, members: tuple[int, ...], *, group_budget: float | None = None) -> None:
        if not _valid_members(members):
            raise ValueError("maintenance group requires 1–12 distinct nodes")
        loop = asyncio.get_running_loop()
        while (delay := self._turn_until - loop.time()) > 0:
            await asyncio.sleep(delay)
        if self.state != "idle" or self.pending:
            raise RecordError("unfinished maintenance recovery")
        self.state, self.members = "draining_regular", members
        try:
            async with asyncio.timeout(self.budget.drain):
                while self._regular:
                    self._regular_changed.clear()
                    await self._regular_changed.wait()
                sample = await self.list2()
                if any(node not in sample or is_non_idle(sample[node]) for node in members):
                    raise RecordError("maintenance target missing or no longer idle")
        except BaseException as error:
            self.state, self.members = "idle", ()
            if isinstance(error, TimeoutError):
                raise RegularDrainTimeout("regular startups did not drain before record changes") from error
            raise
        self.state = "holding_maintenance"
        effective_budget = self.budget.group if group_budget is None else max(self.budget.group, float(group_budget))
        self.deadline = loop.time() + effective_budget
        try:
            self.records.disable(job_id=job_id, core_id=self.core_id, members=members)
            self._save_retirement()
        except (RecordError, OSError):
            self.state = "conflict" if self.pending else "idle"
            if not self.pending:
                self.members = ()
            raise

    def _save_retirement(self) -> None:
        atomic_write_bytes(self.retirement_path, serialize_json({
            "members": list(self.members), "launched": sorted(self.launched),
        }))

    def mark_launch(self, node_id: int) -> None:
        if node_id not in self.members or self.state != "holding_maintenance":
            raise RecordError("node is outside the frozen maintenance group")
        now = asyncio.get_running_loop().time()
        if now >= self.deadline:
            raise TimeoutError("maintenance group budget expired")
        self.launched.add(node_id)
        self._launched_at[node_id] = now
        self._save_retirement()

    async def _retire(self, node_id: int) -> None:
        if self.retire is not None:
            await self.retire(node_id)
            return
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(self.budget.quit):
            row = (await self.list2()).get(node_id)
            if row is not None and not is_non_idle(row):
                return
            retry_at = loop.time() + self.budget.quit_retry
            retry = True
            try:
                await self.quit_node(node_id)
            except CommandExecutionError as error:
                log.warning("maintenance quit failed for {}: {}", node_id, type(error).__name__)
            while True:
                row = (await self.list2()).get(node_id)
                if row is not None and not is_non_idle(row):
                    return
                if retry and loop.time() >= retry_at:
                    retry = False
                    try:
                        await self.quit_node(node_id)
                    except CommandExecutionError as error:
                        log.warning("maintenance quit retry failed for {}: {}", node_id, type(error).__name__)
                await asyncio.sleep(self.budget.poll)

    async def recover(self, scope: str = "all", *, finishing: bool = False) -> dict:
        if self._recovering or (not finishing and self.state in {"draining_regular", "holding_maintenance"}):
            return {"ok": False, "error": "maintenance group is active"}
        self._recovering = True
        try:
            return await self._recover(scope)
        except (OSError, ValueError, RecordError, CommandExecutionError, TimeoutError) as error:
            self.state = "conflict"
            return {"ok": False, "recovery_required": True, "error": str(error) or type(error).__name__}
        finally:
            self._recovering = False

    async def _recover(self, scope: str) -> dict:
        pending = self.pending
        if self.legacy and self.legacy.recovery_path.exists():
            manifest = self.legacy.load(self.core_id)
            legacy_owned = {manifest["node_id"]} if manifest["launched_by_maintenance"] else set()
            await self._confirm_retirement((manifest["node_id"],), legacy_owned, scope)
            if scope != "instances":
                self.legacy.restore(manifest)
                self.legacy.recovery_path.unlink()
        manifest = self.records.load(self.core_id)
        members = tuple(manifest["members"]) if manifest else ()
        if self.retirement_path.exists():
            raw = json.loads(self.retirement_path.read_bytes())
            if (not _valid_members(raw.get("members")) or not isinstance(raw.get("launched"), list)
                    or not all(type(node) is int and node in raw["members"] for node in raw["launched"])
                    or members and tuple(raw["members"]) != members):
                raise RecordError("invalid maintenance retirement manifest")
            members, launched = tuple(raw["members"]), set(raw["launched"])
        elif members:
            # A missing retirement manifest cannot establish which processes are ours to stop.
            launched = set()
        else:
            launched = set()
        if members:
            await self._confirm_retirement(members, launched, scope)
        if scope != "instances":
            if manifest:
                self.records.restore(manifest)
                self.records.recovery_path.unlink()
            self.retirement_path.unlink(missing_ok=True)
        if self.pending:
            self.state = "conflict"
        else:
            self.state, self.members = "idle", ()
            self.launched.clear()
            self._launched_at.clear()
            if pending:
                self._turn_until = asyncio.get_running_loop().time() + self.budget.regular_turn
        return {"ok": True, "recovered": pending and not self.pending, "recovery_required": self.pending}

    async def _confirm_retirement(self, members, launched, scope):
        retiring = launched if scope != "records" else ()
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            if retiring:
                results = await asyncio.gather(*(self._retire(node) for node in retiring), return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            sample = await self.list2()
            if attempt or not retiring:
                break
            now = loop.time()
            retirement_after = {node: self._launched_at.get(node, -float("inf")) + 3 for node in retiring}
            retiring = {node for node, after in retirement_after.items()
                        if after > now or (node in sample and is_non_idle(sample[node]))}
            if not retiring:
                break
            await asyncio.sleep(max(self.budget.poll, max(retirement_after[node] - now for node in retiring)))
        if any(node not in sample or is_non_idle(sample[node]) for node in members):
            raise RecordError("cannot confirm both maintenance processes have exited")
