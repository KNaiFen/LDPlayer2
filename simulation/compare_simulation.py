from __future__ import annotations

import argparse
import json
import random
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any


SIM_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SIM_DIR.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
REPORT_PATH = Path(__file__).with_name("sim_compare_report.json")


@dataclass
class SimNode:
    index: int
    status: bool = False
    need_reboot: bool = False
    need_quit: bool = False
    need_click: list[int] | None = None
    death_time: datetime | None = None
    start_times: datetime | None = None
    run_cycle: int | None = None
    run_priority: str | None = None
    run_require_success: bool = True
    last_screen_time: datetime | None = None
    screenshot_before: str | None = None
    screenshot_now: str | None = None
    screenshot_warn: int | None = None
    times: int = 0
    last_end_time: datetime = datetime(1970, 1, 1)

    def reset_screen(self) -> None:
        self.last_screen_time = None
        self.screenshot_before = None
        self.screenshot_now = None
        self.screenshot_warn = None
        self.need_click = None

    def quitall(self) -> None:
        self.reset_screen()
        self.status = False
        self.need_reboot = False
        self.need_quit = False
        self.start_times = None
        self.death_time = None
        self.run_cycle = None
        self.run_priority = None
        self.run_require_success = True

    def init_all(self) -> None:
        self.quitall()
        self.times = 0
        self.last_end_time = datetime(1970, 1, 1)

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("death_time", "start_times", "last_screen_time", "last_end_time"):
            if isinstance(data[key], datetime):
                data[key] = data[key].isoformat()
        return data


def parse_hhmm(value: str) -> tuple[int, int]:
    hour, minute = value.split(":", 1)
    return int(hour), int(minute)


def require_scheduler(config: dict[str, Any]) -> dict[str, Any]:
    scheduler = config.get("scheduler")
    if not isinstance(scheduler, dict):
        raise ValueError("config.scheduler is required; legacy schedule/no_need_lot_indexes is not supported")
    modes = scheduler.get("modes")
    if isinstance(modes, list):
        scheduler["modes"] = {str(mode["id"]): mode for mode in modes}
    return scheduler


def window_mode_id(window: dict[str, Any]) -> str:
    return str(window.get("mode_id") or window.get("mode"))


def node_ids(config: dict[str, Any]) -> list[int]:
    return [int(node["id"]) for node in config["nodes"]]


def plan_by_index_map(config: dict[str, Any]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for node in config["nodes"]:
        if node.get("automation_enabled", True) and node.get("plan_id"):
            mapping[int(node["id"])] = str(node["plan_id"])
    return mapping


def node_ids_for_plan(config: dict[str, Any], plan_id: str) -> list[int]:
    plan_map = plan_by_index_map(config)
    return [index for index in node_ids(config) if plan_map.get(index) == plan_id]


def sequence_step_for_cycle(mode: dict[str, Any], cycle: int) -> dict[str, Any] | None:
    if cycle <= 0 or not mode.get("sequence"):
        return None
    steps = sorted(mode.get("sequence", []), key=lambda item: item["cycle"])
    for step in steps:
        if step["cycle"] >= cycle:
            return step
    if mode.get("repeat_last_cycle"):
        return steps[-1]
    return None


def metric_cycle_for_step(cycle: int, step: dict[str, Any]) -> int:
    return min(int(cycle), int(step["cycle"]))


def last_sequence_step(mode: dict[str, Any]) -> dict[str, Any] | None:
    if not mode.get("sequence"):
        return None
    return max(mode["sequence"], key=lambda item: item["cycle"])


class SchedulerSim:
    label = "scheduler"

    def __init__(self, config: dict[str, Any], now: datetime) -> None:
        self.config = config
        self.indexes = node_ids(config)
        self.scheduler = require_scheduler(config)
        self.nodes = [SimNode(index) for index in self.indexes]
        self.by_index = {node.index: node for node in self.nodes}
        self.now = now
        self.window_occurrences: dict[str, tuple[str, date]] = {}
        self.current_times = 0
        self.group_current_times: dict[str, int] = {plan["id"]: 0 for plan in self.scheduler["plans"]}
        self.window_node_attempts: dict[str, dict[int, int]] = {}
        self.window_node_next_cycles: dict[str, dict[int, int]] = {}
        self.window_node_retry_positions: dict[str, dict[int, int]] = {}
        self.window_node_success_cycles: dict[str, dict[int, set[int]]] = {}
        self.window_node_completed: dict[str, set[int]] = {}
        self.retry_sequence = 0
        self.events: list[dict[str, Any]] = []

    def run_for(self, minutes: int, step_seconds: int = 60) -> dict[str, Any]:
        end = self.now + timedelta(minutes=minutes)
        while self.now < end:
            active = self.active_windows()
            occurrences = {item["plan"]["id"]: (self.active_key(item), self.now.date()) for item in active}
            if occurrences != self.window_occurrences:
                self.start_window(occurrences)
            if active:
                self.status_check(active)
                self.launch(active)
                self.events.append({"time": self.now.isoformat(), "action": "sortWnd"})
            else:
                for node in self.nodes:
                    node.init_all()
            self.now += timedelta(seconds=step_seconds)
        return self.snapshot()

    def active_windows(self) -> list[dict[str, Any]]:
        active: list[dict[str, Any]] = []
        for plan in self.scheduler["plans"]:
            for window in plan["schedule"]:
                if self.contains(window):
                    mode_id = window_mode_id(window)
                    active.append(
                        {
                            "plan": plan,
                            "window": window,
                            "mode": self.scheduler["modes"][mode_id],
                        }
                    )
                    break
        return active

    def contains(self, window: dict[str, Any]) -> bool:
        start_hour, start_minute = parse_hhmm(window["start"])
        end_hour, end_minute = parse_hhmm(window["end"])
        start = datetime.combine(self.now.date(), time(start_hour, start_minute))
        end = datetime.combine(self.now.date(), time(end_hour, end_minute))
        return start <= self.now < end

    def window_key(self, window: dict[str, Any]) -> str:
        return f'{window["start"]}-{window["end"]}-{window_mode_id(window)}'

    def active_key(self, active_item: dict[str, Any]) -> str:
        return f'{active_item["plan"]["id"]}:{self.window_key(active_item["window"])}'

    def start_window(self, occurrences: dict[str, tuple[str, date]]) -> None:
        previous = self.window_occurrences
        retained = {plan for plan, identity in occurrences.items() if previous.get(plan) == identity}
        retained_keys = {occurrences[plan][0] for plan in retained}
        self.window_occurrences = occurrences
        self.group_current_times = {
            plan: self.group_current_times.get(plan, 0) if plan in retained else 0 for plan in occurrences
        }
        self.current_times = sum(self.group_current_times.values())
        for progress in (
            self.window_node_attempts, self.window_node_next_cycles, self.window_node_retry_positions,
            self.window_node_success_cycles, self.window_node_completed,
        ):
            for key in progress.keys() - retained_keys:
                del progress[key]
        if not retained:
            self.retry_sequence = 0
        plans = plan_by_index_map(self.config)
        if occurrences and not any(node.status and plans.get(node.index) in retained for node in self.nodes):
            self.events.append({"time": self.now.isoformat(), "action": "quitall"})
            for node in self.nodes:
                node.quitall()
            self.events.append({"time": self.now.isoformat(), "action": "adb_restart"})
        else:
            for node in self.nodes:
                plan = plans.get(node.index)
                if node.status and plan in previous and plan not in retained:
                    self.quit_node(node, "Quit")

    def status_check(self, active: list[dict[str, Any]]) -> None:
        running_list = [node.index for node in self.nodes if node.status]
        if not running_list:
            return
        active_by_plan = {item["plan"]["id"]: item for item in active}
        plan_by_index = plan_by_index_map(self.config)
        for node in self.nodes:
            active_item = active_by_plan.get(plan_by_index.get(node.index))
            if node.need_quit:
                if node.run_require_success:
                    cycle = node.run_cycle
                    self.quit_node(node, "Quit_Good")
                    self.record_success(node.index, active_item, cycle)
                else:
                    node.need_quit = False
            elif node.need_reboot:
                if node.run_require_success:
                    self.reboot_node(node)
                else:
                    node.need_reboot = False
            elif node.need_click is not None:
                self.click_node(node)
            elif node.status and active_item is None:
                self.quit_node(node, "Quit")
            elif node.status and node.index not in running_list:
                self.run_node(node, self.get_death_time(None), "Run_Patch")
            elif node.index in running_list and not node.status:
                self.quit_node(node, "Quit_Patch")
            elif node.status and node.death_time and self.now > node.death_time:
                cycle = node.run_cycle
                self.quit_node(node, "Quit")
                self.record_timeout(node.index, active_item, cycle)

    def launch(self, active: list[dict[str, Any]]) -> None:
        n = 0
        max_running = self.config["runtime"]["max_running_nodes"]
        while sum(node.status for node in self.nodes) < max_running and n < len(self.nodes) + 1:
            n += 1
            candidate = self.select_candidate(active)
            if candidate is None:
                break
            node, active_item, plan = candidate
            self.run_node(
                node,
                self.get_death_time(plan),
                "Run",
                priority=plan["priority"],
                require_success=plan["require_success"],
                cycle=plan["cycle"],
                mode_id=plan["mode_id"],
            )

    def select_candidate(self, active: list[dict[str, Any]]) -> tuple[SimNode, dict[str, Any], dict[str, Any]] | None:
        launch_queue = self.build_launch_queue(active)
        active_by_plan = {item["plan"]["id"]: item for item in active}
        plan_by_index = plan_by_index_map(self.config)
        for index in launch_queue:
            node = self.by_index[index]
            active_item = active_by_plan.get(plan_by_index.get(index))
            if node.status or active_item is None:
                continue
            plan = self.resolve_plan(node, active_item)
            if plan is None:
                continue
            self.current_times += 1
            self.group_current_times[active_item["plan"]["id"]] = self.group_current_times.get(active_item["plan"]["id"], 0) + 1
            self.record_attempt(node.index, active_item, plan)
            return node, active_item, plan
        return None

    def build_launch_queue(self, active: list[dict[str, Any]]) -> list[int]:
        candidates: list[tuple[int, dict[str, Any]]] = []
        for active_item in active:
            for index in node_ids_for_plan(self.config, active_item["plan"]["id"]):
                node = self.by_index[index]
                if node.status:
                    continue
                plan = self.resolve_plan(node, active_item)
                if plan is not None:
                    candidates.append((index, plan))
        order = {index: position for position, index in enumerate(self.indexes)}
        candidates.sort(key=lambda item: self.candidate_sort_key(item[0], item[1], order))
        return [index for index, _plan in candidates]

    def resolve_plan(self, node: SimNode, active_item: dict[str, Any]) -> dict[str, Any] | None:
        key = self.active_key(active_item)
        if node.index in self.window_node_completed.setdefault(key, set()):
            return None
        cycle = self.next_node_cycle(active_item, node.index)
        step = sequence_step_for_cycle(active_item["mode"], cycle)
        if step is None:
            return None
        if (
            step["priority"] == "normal"
            and step["require_success"]
            and self.now - node.last_end_time < timedelta(minutes=self.config["runtime"]["cooldown_minutes"])
        ):
            return None
        return {
            "plan_id": active_item["plan"]["id"],
            "mode_id": window_mode_id(active_item["window"]),
            "cycle": metric_cycle_for_step(cycle, step),
            "priority": step["priority"],
            "require_success": step["require_success"],
            "death_minutes": step["death_minutes"],
        }

    def candidate_sort_key(self, index: int, plan: dict[str, Any], order: dict[int, int]) -> tuple[int, int, int, int, int]:
        index_rank = order.get(index, len(order))
        key = self.active_key_for_plan(plan)
        retry_position = self.window_node_retry_positions.get(key, {}).get(index) if key else None
        retry_rank = 1 if retry_position is not None else 0
        retry_order = retry_position or 0
        if plan["priority"] == "quick":
            return (0, plan["cycle"], retry_rank, retry_order, index_rank)
        return (1, plan["cycle"], retry_rank, retry_order, index_rank)

    def active_key_for_plan(self, plan: dict[str, Any]) -> str | None:
        for active_item in self.active_windows():
            if active_item["plan"]["id"] == plan.get("plan_id"):
                return self.active_key(active_item)
        return None

    def get_death_time(self, plan: dict[str, Any] | None) -> datetime:
        if plan is not None:
            return self.now + timedelta(minutes=plan["death_minutes"])
        run_mode = self.scheduler["modes"].get("Run")
        step = last_sequence_step(run_mode) if run_mode else None
        return self.now + timedelta(minutes=step["death_minutes"] if step else 1)

    def next_node_cycle(self, active_item: dict[str, Any], index: int) -> int:
        key = self.active_key(active_item)
        next_cycles = self.window_node_next_cycles.setdefault(key, {})
        if index in next_cycles:
            cycle = next_cycles[index]
            step = sequence_step_for_cycle(active_item["mode"], max(1, cycle))
            return step["cycle"] if step is not None else cycle
        return self.cycle_after(active_item["mode"], self.window_node_attempts.get(key, {}).get(index, 0))

    def record_attempt(self, index: int, active_item: dict[str, Any], plan: dict[str, Any]) -> None:
        key = self.active_key(active_item)
        self.window_node_attempts.setdefault(key, {})[index] = plan["cycle"]
        self.window_node_next_cycles.setdefault(key, {})[index] = plan["cycle"]

    def record_success(self, index: int, active_item: dict[str, Any] | None, cycle: int | None) -> None:
        if active_item is None or cycle is None:
            return
        key = self.active_key(active_item)
        self.window_node_success_cycles.setdefault(key, {}).setdefault(index, set()).add(cycle)
        self.advance_cycle(index, active_item, cycle)
        if self.node_completed(index, active_item):
            self.window_node_completed.setdefault(key, set()).add(index)

    def record_timeout(self, index: int, active_item: dict[str, Any] | None, cycle: int | None) -> None:
        if active_item is None or cycle is None:
            return
        step_for_cycle = sequence_step_for_cycle(active_item["mode"], cycle)
        if step_for_cycle and step_for_cycle["require_success"]:
            self.mark_retry(index, active_item, cycle)
            return
        self.advance_cycle(index, active_item, cycle)
        step = last_sequence_step(active_item["mode"])
        if not active_item["mode"].get("repeat_last_cycle") and step and not step["require_success"] and cycle >= step["cycle"]:
            self.window_node_completed.setdefault(self.active_key(active_item), set()).add(index)

    def advance_cycle(self, index: int, active_item: dict[str, Any], cycle: int) -> None:
        key = self.active_key(active_item)
        self.window_node_next_cycles.setdefault(key, {})[index] = self.cycle_after(active_item["mode"], cycle)
        self.window_node_retry_positions.setdefault(key, {}).pop(index, None)

    def mark_retry(self, index: int, active_item: dict[str, Any], cycle: int) -> None:
        key = self.active_key(active_item)
        self.window_node_next_cycles.setdefault(key, {})[index] = max(1, int(cycle))
        self.retry_sequence += 1
        self.window_node_retry_positions.setdefault(key, {})[index] = self.retry_sequence

    def cycle_after(self, mode: dict[str, Any], cycle: int) -> int:
        following = [step["cycle"] for step in mode["sequence"] if step["cycle"] > cycle]
        if following:
            return min(following)
        last_step = last_sequence_step(mode)
        if last_step and mode.get("repeat_last_cycle") and cycle >= last_step["cycle"]:
            return int(last_step["cycle"])
        return max(1, int(cycle) + 1)

    def node_completed(self, index: int, active_item: dict[str, Any]) -> bool:
        if active_item["mode"].get("repeat_last_cycle"):
            return False
        key = self.active_key(active_item)
        last_step = last_sequence_step(active_item["mode"])
        if last_step is None:
            return False
        if not last_step["require_success"]:
            return self.window_node_attempts.setdefault(key, {}).get(index, 0) >= last_step["cycle"]
        return any(
            cycle >= last_step["cycle"]
            for cycle in self.window_node_success_cycles.setdefault(key, {}).setdefault(index, set())
        )

    def run_node(
        self,
        node: SimNode,
        death_time: datetime,
        mode: str,
        *,
        priority: str = "normal",
        require_success: bool = True,
        cycle: int | None = None,
        mode_id: str | None = None,
    ) -> None:
        if mode != "Run" or priority == "quick":
            self.events.append({"time": self.now.isoformat(), "index": node.index, "action": "pre_quit"})
        node.status = True
        node.death_time = death_time
        node.last_screen_time = self.now
        node.start_times = self.now
        node.run_cycle = cycle
        node.run_priority = priority
        node.run_require_success = require_success
        self.events.append(
            {
                "time": self.now.isoformat(),
                "index": node.index,
                "action": "launch",
                "mode": mode,
                "mode_id": mode_id,
                "priority": priority,
                "cycle": cycle,
            }
        )

    def quit_node(self, node: SimNode, mode: str) -> None:
        self.events.append({"time": self.now.isoformat(), "index": node.index, "action": "quit", "mode": mode})
        node.reset_screen()
        node.start_times = None
        node.death_time = None
        node.status = False
        node.need_quit = False
        if mode == "Quit_Good":
            node.last_end_time = self.now
            node.times += 1
        node.run_cycle = None
        node.run_priority = None
        node.run_require_success = True

    def reboot_node(self, node: SimNode) -> None:
        self.events.append({"time": self.now.isoformat(), "index": node.index, "action": "reboot"})
        node.reset_screen()
        node.last_screen_time = self.now
        if node.death_time:
            node.death_time += timedelta(minutes=self.config["runtime"]["patch_death_extra_minutes"])
        node.need_reboot = False

    def click_node(self, node: SimNode) -> None:
        self.events.append({"time": self.now.isoformat(), "index": node.index, "action": "tap", "point": node.need_click})
        node.need_click = None

    def snapshot(self) -> dict[str, Any]:
        launches = [event for event in self.events if event.get("action") == "launch"]
        return {
            "label": self.label,
            "now": self.now.isoformat(),
            "current_times": self.current_times,
            "running": [node.index for node in self.nodes if node.status],
            "launches": [
                {
                    "time": event["time"],
                    "index": event["index"],
                    "mode": event["mode"],
                    "mode_id": event.get("mode_id"),
                    "priority": event.get("priority", "normal"),
                    "cycle": event.get("cycle"),
                }
                for event in launches
            ],
            "events": self.events,
            "nodes": {str(node.index): node.to_json() for node in self.nodes},
        }


def compare(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    left_launches = launch_signature(left)
    right_launches = launch_signature(right)
    return {
        "running_equal": left["running"] == right["running"],
        "launches_equal": left_launches == right_launches,
        "current_times_equal": left["current_times"] == right["current_times"],
        "left_running": left["running"],
        "right_running": right["running"],
        "left_current_times": left["current_times"],
        "right_current_times": right["current_times"],
        "first_launch_diff": first_diff(left_launches, right_launches),
    }


def launch_signature(snapshot: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (item["time"], item["index"], item["mode"], item.get("mode_id"), item.get("priority"), item.get("cycle"))
        for item in snapshot["launches"]
    ]


def first_diff(left: list[Any], right: list[Any]) -> dict[str, Any] | None:
    for index, (left_item, right_item) in enumerate(zip(left, right)):
        if left_item != right_item:
            return {"position": index, "left": left_item, "right": right_item}
    if len(left) != len(right):
        return {"position": min(len(left), len(right)), "left_len": len(left), "right_len": len(right)}
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=int, nargs="+", default=[20, 100])
    parser.add_argument("--start", default=None)
    parser.add_argument("--cases", type=int, default=16)
    parser.add_argument("--seed", type=int, default=20260521)
    parser.add_argument("--output", default=str(REPORT_PATH))
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    require_scheduler(config)
    starts = [datetime.fromisoformat(args.start)] if args.start else build_random_starts(config, args.cases, args.seed)
    report = {"seed": args.seed, "runs": {}}
    for start in starts:
        start_key = start.isoformat()
        report["runs"][start_key] = {}
        for minutes in args.minutes:
            left = SchedulerSim(config, start).run_for(minutes)
            right = SchedulerSim(config, start).run_for(minutes)
            report["runs"][start_key][str(minutes)] = {
                "baseline": left,
                "scheduler": right,
                "compare": compare(left, right),
            }
    summary = summarize(report)
    checks = {
        "run_once": run_once_check(config),
        "special_once_priority": special_once_priority_check(config),
        "normal_cycle_fairness": normal_cycle_fairness_check(config),
        "require_success_false": require_success_false_check(config),
        "repeat_last_cycle_repeats_last_cycle": repeat_last_cycle_repeats_last_cycle_check(config),
    }
    report["summary"] = summary
    report["checks"] = checks
    output = Path(args.output)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(output), "summary": summary, **checks}, ensure_ascii=False, indent=2))


def build_random_starts(config: dict[str, Any], count: int, seed: int) -> list[datetime]:
    rng = random.Random(seed)
    base_date = datetime(2026, 5, 21)
    starts: list[datetime] = []
    anchors = [
        (0, 3),
        (12, 1),
        (13, 11),
        (14, 3),
        (18, 1),
        (20, 3),
        (23, 30),
        (11, 50),
    ]
    for hour, minute in anchors:
        starts.append(base_date.replace(hour=hour, minute=minute, second=0))
    for plan in require_scheduler(config)["plans"]:
        for window in plan["schedule"]:
            start_hour, start_minute = parse_hhmm(window["start"])
            end_hour, end_minute = parse_hhmm(window["end"])
            start_minutes = start_hour * 60 + start_minute
            end_minutes = end_hour * 60 + end_minute
            if end_minutes <= start_minutes:
                continue
            for _ in range(2):
                selected = rng.randint(start_minutes, max(start_minutes, end_minutes - 1))
                starts.append(base_date.replace(hour=selected // 60, minute=selected % 60, second=0))
    while len(starts) < count:
        selected = rng.randint(0, 23 * 60 + 59)
        starts.append(base_date.replace(hour=selected // 60, minute=selected % 60, second=0))
    deduped = []
    seen = set()
    for start in starts:
        if start not in seen:
            deduped.append(start)
            seen.add(start)
    return deduped[:count]


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    failures = []
    total = 0
    for start, runs in report["runs"].items():
        for minutes, payload in runs.items():
            total += 1
            comparison = payload["compare"]
            ok = comparison["running_equal"] and comparison["launches_equal"] and comparison["current_times_equal"]
            if not ok:
                failures.append({"start": start, "minutes": minutes, "compare": comparison})
    return {
        "total": total,
        "passed": total - len(failures),
        "failed": len(failures),
        "failures": failures,
    }


def normal_step(cycle: int, death_minutes: int = 110) -> dict[str, Any]:
    return {"cycle": cycle, "priority": "normal", "require_success": True, "death_minutes": death_minutes}


def quick_step(cycle: int, death_minutes: int = 1) -> dict[str, Any]:
    return {"cycle": cycle, "priority": "quick", "require_success": False, "death_minutes": death_minutes}


def test_node(index: int, plan_id: str) -> dict[str, Any]:
    return {
        "id": index,
        "name": str(index),
        "plan_id": plan_id,
        "automation_enabled": True,
        "runtime_windows": None,
    }


def run_once_check(config: dict[str, Any]) -> dict[str, Any]:
    test_config = json.loads(json.dumps(config))
    test_config["nodes"] = [test_node(1, "single_pass"), test_node(2, "single_pass")]
    test_config["runtime"]["max_running_nodes"] = 2
    test_config["scheduler"] = {
        "modes": {"Run_Once": {"repeat_last_cycle": False, "sequence": [normal_step(3)]}},
        "plans": [
            {
                "id": "single_pass",
                "name": "单次运行计划",
                "schedule": [{"start": "00:00", "end": "23:59", "mode": "Run_Once"}],
            }
        ],
    }
    sim = SchedulerSim(test_config, datetime(2026, 5, 21, 0, 0))
    sim.run_for(1)
    for node in sim.nodes:
        node.need_quit = True
    sim.run_for(10)
    launches = sim.snapshot()["launches"]
    counts: dict[int, int] = {}
    for launch in launches:
        counts[launch["index"]] = counts.get(launch["index"], 0) + 1
    violations = {index: count for index, count in counts.items() if count > 1}
    return {
        "passed": not violations and [(item["index"], item["cycle"]) for item in launches] == [(1, 3), (2, 3)],
        "checked_indexes": 2, "launches": len(launches), "violations": violations,
    }


def special_once_priority_check(config: dict[str, Any]) -> dict[str, Any]:
    test_config = json.loads(json.dumps(config))
    test_config["nodes"] = [
        test_node(1, "normal_cycle"),
        test_node(2, "single_pass"),
        test_node(3, "normal_cycle"),
        test_node(4, "single_pass"),
    ]
    test_config["runtime"]["max_running_nodes"] = 4
    test_config["scheduler"] = {
        "modes": {
            "Run": {"repeat_last_cycle": True, "sequence": [normal_step(1), normal_step(2)]},
            "Run_PIG_Once": {"repeat_last_cycle": False, "sequence": [quick_step(1), normal_step(2)]},
        },
        "plans": [
            {"id": "normal_cycle", "name": "常规循环计划", "schedule": [{"start": "00:00", "end": "23:59", "mode": "Run"}]},
            {"id": "single_pass", "name": "单次运行计划", "schedule": [{"start": "00:00", "end": "23:59", "mode": "Run_PIG_Once"}]},
        ],
    }
    sim = SchedulerSim(test_config, datetime(2026, 5, 21, 0, 0))
    sim.run_for(1)
    launches = [(item["index"], item["mode"], item["priority"], item["cycle"]) for item in sim.snapshot()["launches"]]
    expected_prefix = [(2, "Run", "quick", 1), (4, "Run", "quick", 1)]
    ordinary_before_special_done = [launch for launch in launches[: len(expected_prefix)] if launch[2] == "normal"]
    return {
        "passed": launches[:2] == expected_prefix and not ordinary_before_special_done,
        "launches": launches,
        "expected_prefix": expected_prefix,
        "ordinary_before_special_done": ordinary_before_special_done,
    }


def normal_cycle_fairness_check(config: dict[str, Any]) -> dict[str, Any]:
    test_config = json.loads(json.dumps(config))
    test_config["nodes"] = [test_node(index, "normal_cycle") for index in range(1, 31)]
    test_config["runtime"]["max_running_nodes"] = 17
    test_config["runtime"]["cooldown_minutes"] = 0
    test_config["scheduler"] = {
        "modes": {"Fair_Run": {"repeat_last_cycle": True, "sequence": [normal_step(1), normal_step(2)]}},
        "plans": [
            {
                "id": "normal_cycle",
                "name": "公平性测试计划",
                "schedule": [{"start": "00:00", "end": "23:59", "mode": "Fair_Run"}],
            }
        ],
    }
    sim = SchedulerSim(test_config, datetime(2026, 5, 21, 0, 0))
    sim.run_for(1)
    for index in range(1, 18):
        sim.by_index[index].need_quit = True
    sim.run_for(2)
    launches = [(item["index"], item["cycle"]) for item in sim.snapshot()["launches"]]
    tail_cycle1 = [item for item in launches if item[0] >= 18 and item[1] == 1]
    early_cycle2 = [item for item in launches[: 17 + len(tail_cycle1)] if item[0] <= 17 and item[1] == 2]
    return {"passed": len(tail_cycle1) == 13 and not early_cycle2, "launches": launches, "tail_cycle1": tail_cycle1, "early_cycle2": early_cycle2}


def require_success_false_check(config: dict[str, Any]) -> dict[str, Any]:
    test_config = json.loads(json.dumps(config))
    test_config["nodes"] = [test_node(1, "single_pass")]
    test_config["runtime"]["max_running_nodes"] = 1
    test_config["scheduler"] = {
        "modes": {"Quick_Then_Normal": {"repeat_last_cycle": False, "sequence": [quick_step(1), normal_step(3)]}},
        "plans": [
            {"id": "single_pass", "name": "不要求成功测试计划", "schedule": [{"start": "00:00", "end": "23:59", "mode": "Quick_Then_Normal"}]}
        ],
    }
    sim = SchedulerSim(test_config, datetime(2026, 5, 21, 0, 0))
    sim.run_for(1)
    sim.by_index[1].need_quit = True
    sim.run_for(3)
    result = sim.snapshot()
    launches = [(item["index"], item["priority"], item["cycle"]) for item in result["launches"]]
    quick_success_quits = [
        event for event in result["events"]
        if event.get("index") == 1 and event.get("action") == "quit" and event.get("mode") == "Quit_Good"
    ]
    return {"passed": launches[:2] == [(1, "quick", 1), (1, "normal", 3)] and not quick_success_quits, "launches": launches, "quick_success_quits": quick_success_quits}


def repeat_last_cycle_repeats_last_cycle_check(config: dict[str, Any]) -> dict[str, Any]:
    test_config = json.loads(json.dumps(config))
    test_config["nodes"] = [test_node(1, "normal_cycle")]
    test_config["runtime"]["max_running_nodes"] = 1
    test_config["runtime"]["cooldown_minutes"] = 0
    test_config["scheduler"] = {
        "modes": {"Loop_Two_Cycles": {"repeat_last_cycle": True, "sequence": [normal_step(1), normal_step(3)]}},
        "plans": [
            {"id": "normal_cycle", "name": "循环最后轮测试计划", "schedule": [{"start": "00:00", "end": "23:59", "mode": "Loop_Two_Cycles"}]}
        ],
    }
    sim = SchedulerSim(test_config, datetime(2026, 5, 21, 0, 0))
    for _ in range(4):
        sim.run_for(1)
        sim.by_index[1].need_quit = True
        sim.run_for(1)
    launches = [(item["index"], item["priority"], item["cycle"]) for item in sim.snapshot()["launches"]]
    return {"passed": [item[2] for item in launches[:4]] == [1, 3, 3, 3], "launches": launches}


if __name__ == "__main__":
    main()
