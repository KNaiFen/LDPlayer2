from __future__ import annotations

from copy import deepcopy
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import random
import shutil
import sqlite3
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

from backend.notifications import NotificationStateStore
from ldplayer2_core import config as config_module
from ldplayer2_core.config import parse_config
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.config_recovery import write_json_with_last_good
from ldplayer2_core.identity import node_key
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import PreviewHistoryStore
from ldplayer2_core.runtime_state import (
    RuntimeWindowOccurrence,
    TaskCenterRuntimeSnapshot,
    TaskCenterRuntimeStore,
)
from ldplayer2_core.task_center import TaskCenter
from run_core_agent import parse_core_agent_config

from .preview_synth import create_synthetic_preview_pair
from .profile import DEFAULT_PROFILE_PATH, load_production_profile
from .paths import DATABASES, DATASET_PATHS, MANAGED_MARKER, locked_target, safe_root

DEFAULT_TEST_USERNAME = "admin"
DEFAULT_TEST_PASSWORD = "test-only-console-pass-2026"
DEFAULT_TEST_CORE_TOKEN_PREFIX = "test_only_core_token_"


@dataclass(frozen=True)
class GeneratorPreset:
    name: str
    node_count: int
    days: int
    previews_per_node: int
    event_previews_per_node: int
    detections_per_node: int
    image_width: int
    image_height: int
    backup_count: int
    include_runtime_window_nodes: int


PRESETS: dict[str, GeneratorPreset] = {
    "smoke": GeneratorPreset(
        name="smoke",
        node_count=12,
        days=3,
        previews_per_node=8,
        event_previews_per_node=3,
        detections_per_node=24,
        image_width=320,
        image_height=180,
        backup_count=2,
        include_runtime_window_nodes=1,
    ),
    "standard": GeneratorPreset(
        name="standard",
        node_count=36,
        days=14,
        previews_per_node=16,
        event_previews_per_node=5,
        detections_per_node=60,
        image_width=640,
        image_height=360,
        backup_count=3,
        include_runtime_window_nodes=2,
    ),
    "prod-like": GeneratorPreset(
        name="prod-like",
        node_count=70,
        days=30,
        previews_per_node=24,
        event_previews_per_node=6,
        detections_per_node=100,
        image_width=640,
        image_height=360,
        backup_count=4,
        include_runtime_window_nodes=2,
    ),
}


def deterministic_core_token(core_id: str, seed: int = 20261214) -> str:
    digest = hashlib.sha256(f"{seed}:core-token:{core_id}".encode("utf-8")).hexdigest()
    return f"{DEFAULT_TEST_CORE_TOKEN_PREFIX}{digest[:43]}"


def build_sandbox_emulator_paths(target_root: Path, core_id: str) -> dict[str, str]:
    base = (target_root.resolve() / ".sandbox_paths" / core_id).as_posix()
    return {
        "dnconsole": f"{base}/fake-emulator/dnconsole.exe",
        "ldconsole": f"{base}/fake-emulator/ldconsole.exe",
        "ldexe": f"{base}/fake-emulator/ld.exe",
        "adb": f"{base}/fake-emulator/adb.exe",
        "temp_folder": f"{base}/Temp",
        "output_folder": f"{base}/Output",
        "temp_screenshots": f"{base}/Temp_Screenshots",
    }


def write_dataset_config(root: Path, raw: dict[str, Any]) -> None:
    primary_core = raw["cores"][0]
    core_agent_raw = {
        "core_id": primary_core["id"],
        "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
        "backend_http_url": "http://127.0.0.1:8000",
        "token": primary_core["token"],
        "ca_cert": "",
        "paths": primary_core["paths"],
        "global_settings": primary_core["global_settings"],
        "cpu_affinity_enabled": primary_core["cpu_affinity_enabled"],
        "auto_restart": {"enabled": False, "debounce_seconds": 5},
    }
    parse_core_agent_config(core_agent_raw)
    write_json_with_last_good(raw, root / "config.json")
    write_json_with_last_good(core_agent_raw, root / "core_agent.json")


def _select_nodes(
    profile: dict[str, Any],
    *,
    node_count: int,
    multi_core: bool,
    include_runtime_window_nodes: int,
    anchor: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    base_cores = deepcopy(profile.get("cores") or [{"id": "Core_1", "name": "核心主机 1", "global_settings": {"fps": 24, "audio": 1, "fastplay": 1, "cleanmode": 1}, "cpu_affinity_enabled": False}])
    if multi_core and len(base_cores) == 1:
        second = deepcopy(base_cores[0])
        second["id"] = "Core_2"
        second["name"] = "核心主机 2"
        second["cpu_affinity_enabled"] = True
        base_cores.append(second)

    profile_nodes: list[dict[str, Any]] = deepcopy(profile.get("nodes") or [])
    if node_count >= len(profile_nodes):
        selected = list(profile_nodes)
        existing_ids = {int(n["node_id"]) for n in selected}
        next_id = max(existing_ids, default=0) + 1
        while len(selected) < node_count:
            selected.append(
                {
                    "core_id": base_cores[0]["id"],
                    "node_id": next_id,
                    "name": f"模拟节点 {next_id:02d}",
                    "plan_id": "normal_cycle" if next_id % 3 == 0 else "single_pass",
                    "automation_enabled": True,
                }
            )
            next_id += 1
    else:
        # Stratified sample preserving plan_id=normal_cycle, single_pass, None, and automation_enabled=False
        normal = [n for n in profile_nodes if n.get("plan_id") == "normal_cycle" and n.get("automation_enabled")]
        single = [n for n in profile_nodes if n.get("plan_id") == "single_pass" and n.get("automation_enabled")]
        unassigned = [n for n in profile_nodes if n.get("plan_id") is None]
        disabled = [n for n in profile_nodes if not n.get("automation_enabled")]

        selected = []
        if unassigned and node_count >= 4:
            selected.append(unassigned[0])
        if disabled and node_count >= 5:
            selected.append(disabled[0])

        remaining = node_count - len(selected)
        normal_target = max(1, round(remaining * 0.4))
        single_target = max(0, remaining - normal_target)
        selected.extend(normal[:normal_target])
        selected.extend(single[:single_target])
        # Fill any shortfall
        seen = {(n["core_id"], int(n["node_id"])) for n in selected}
        for n in profile_nodes:
            if len(selected) >= node_count:
                break
            ref = (n["core_id"], int(n["node_id"]))
            if ref not in seen:
                selected.append(n)
                seen.add(ref)

    nodes_raw: list[dict[str, Any]] = []
    for item in selected:
        nid = int(item["node_id"])
        nodes_raw.append(
            {
                "core_id": str(item.get("core_id") or base_cores[0]["id"]),
                "node_id": nid,
                "id": nid,
                "name": str(item.get("name") or f"模拟节点 {nid:02d}"),
                "plan_id": item.get("plan_id"),
                "automation_enabled": bool(item.get("automation_enabled", True)),
                "runtime_windows": None,
            }
        )

    if multi_core and len(base_cores) >= 2:
        for index, node in enumerate(nodes_raw):
            if index % 2:
                node["core_id"] = base_cores[1]["id"]

    # Inject active runtime_windows on a few automated nodes to exercise that UI/API flow.
    if include_runtime_window_nodes > 0:
        start_dt = max(anchor.replace(hour=0, minute=0, second=0, microsecond=0), anchor - timedelta(hours=1))
        end_dt = min(anchor.replace(hour=23, minute=59, second=0, microsecond=0), anchor + timedelta(hours=2))
        if end_dt <= start_dt:
            start_dt = anchor.replace(hour=0, minute=5, second=0, microsecond=0)
            end_dt = anchor.replace(hour=23, minute=55, second=0, microsecond=0)
        window_spec = [
            {
                "start_hour": start_dt.hour,
                "start_minute": start_dt.minute,
                "end_hour": end_dt.hour,
                "end_minute": end_dt.minute,
                "date": anchor.date().isoformat(),
            }
        ]
        injected = 0
        for node in nodes_raw:
            if injected >= include_runtime_window_nodes:
                break
            if node["automation_enabled"] and node["plan_id"] is not None:
                node["runtime_windows"] = deepcopy(window_spec)
                injected += 1

    return base_cores, nodes_raw


def _build_notifications_raw(cores_raw: list[dict[str, Any]], nodes_raw: list[dict[str, Any]]) -> dict[str, Any]:
    primary_core_id = cores_raw[0]["id"]
    first_node_id = int(nodes_raw[0]["node_id"])
    return {
        "email": {
            "enabled": False,
            "host": "",
            "port": 465,
            "username": "",
            "password": "",
            "security": "ssl",
            "from_name": "LDPlayer2 测试控制台",
            "from_email": "",
            "timeout_seconds": 10,
        },
        "defaults": {
            "recipients": [],
            "subject_prefix": "[TEST]",
        },
        "policies": [
            {
                "id": "demo_core_offline",
                "name": "核心离线提醒（测试占位）",
                "enabled": False,
                "kind": "alert",
                "channel": "email",
                "recipients": [],
                "scope": {"type": "core", "core_id": primary_core_id},
                "trigger": {"type": "rolling_total_reboots", "window_minutes": 60, "threshold": 3},
                "cooldown_minutes": 30,
            },
            {
                "id": "demo_node_reboots",
                "name": "节点高频重启提醒（测试占位）",
                "enabled": False,
                "kind": "alert",
                "channel": "email",
                "recipients": [],
                "scope": {"type": "node", "core_id": primary_core_id, "node_id": first_node_id},
                "trigger": {"type": "rolling_node_reboots", "window_minutes": 60, "threshold": 3},
                "cooldown_minutes": 60,
            },
        ],
    }


def _weighted_choice(rng: random.Random, weights: dict[str, float], fallback: str) -> str:
    if not weights:
        return fallback
    keys = list(weights.keys())
    vals = [max(0.0, float(weights[k])) for k in keys]
    if sum(vals) <= 0:
        return fallback
    return rng.choices(keys, weights=vals, k=1)[0]


def _pick_mode_for_plan(scheduler: dict[str, Any], plan_id: str | None) -> tuple[str, str, int, str, bool, int]:
    plans = {p["id"]: p for p in scheduler.get("plans") or []}
    modes = {m["id"]: m for m in scheduler.get("modes") or []}
    plan = plans.get(plan_id or "") or (next(iter(plans.values())) if plans else None)
    if not plan:
        return ("normal_cycle", "常规循环计划", 1, "Run", True, 60)
    sched = plan.get("schedule") or []
    mode_id = sched[0]["mode_id"] if sched else next(iter(modes.keys()), "Run")
    mode = modes.get(mode_id) or {}
    seq = mode.get("sequence") or []
    step = seq[-1] if seq else {"cycle": 1, "priority": "normal", "require_success": True, "death_minutes": 60}
    return (
        plan["id"],
        plan.get("name") or plan["id"],
        int(step.get("cycle", 1)),
        mode_id,
        bool(step.get("require_success", True)),
        int(step.get("death_minutes", 60)),
    )


def _active_windows_for_time(scheduler: dict[str, Any], when: datetime) -> list[RuntimeWindowOccurrence]:
    now_hm = when.strftime("%H:%M")
    occurrences: list[RuntimeWindowOccurrence] = []
    for plan in scheduler.get("plans") or []:
        matched = None
        for entry in plan.get("schedule") or []:
            if entry["start"] <= now_hm < entry["end"]:
                matched = entry
                break
        if matched is not None:
            wkey = f"{plan['id']}:{matched['start']}-{matched['end']}:{matched['mode_id']}"
            occurrences.append(
                RuntimeWindowOccurrence(
                    occurrence_date=when.date(),
                    plan_id=str(plan["id"]),
                    mode_id=str(matched["mode_id"]),
                    window_key=wkey,
                    window_start=str(matched["start"]),
                    window_end=str(matched["end"]),
                )
            )
    return occurrences


def _create_dummy_commands(parsed_config: Any) -> Any:
    class _NoopCommands:
        def __init__(self, cfg: Any) -> None:
            self.config = cfg

    return _NoopCommands(parsed_config)


def generate_testdata(target_root: str | Path, *, allow_overwrite: bool = False, **options: Any) -> dict[str, Any]:
    root = safe_root(target_root)
    with locked_target(root, allow_overwrite=allow_overwrite):
        return _generate_testdata(root, **options)


def _generate_testdata(
    root: Path,
    *,
    preset: str = "prod-like",
    profile_path: str | Path = DEFAULT_PROFILE_PATH,
    seed: int = 20261214,
    days: int | None = None,
    node_count: int | None = None,
    previews_per_node: int | None = None,
    multi_core: bool = False,
    runtime_state: str = "paused",
    image_size: tuple[int, int] | None = None,
    auth_username: str = DEFAULT_TEST_USERNAME,
    auth_password: str = DEFAULT_TEST_PASSWORD,
    anchor_time: datetime | None = None,
) -> dict[str, Any]:
    """Generate a deterministic, production-shaped dataset in target_root."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}; expected one of {sorted(PRESETS.keys())}")
    if runtime_state not in {"paused", "stopped", "none"}:
        raise ValueError("runtime_state must be 'paused', 'stopped', or 'none'")

    spec = PRESETS[preset]
    profile = load_production_profile(profile_path)
    anchor = (anchor_time or datetime.now()).replace(microsecond=0)
    rng = random.Random(int(seed))

    resolved_nodes = int(node_count) if node_count is not None else spec.node_count
    resolved_days = int(days) if days is not None else spec.days
    resolved_previews = int(previews_per_node) if previews_per_node is not None else spec.previews_per_node
    resolved_event_previews = min(resolved_previews, max(1, spec.event_previews_per_node))
    img_w, img_h = image_size if image_size is not None else (spec.image_width, spec.image_height)
    if min(resolved_nodes, resolved_days, resolved_previews, img_w, img_h) < 1:
        raise ValueError("node count, days, preview count and image dimensions must be positive")

    cores_meta, nodes_raw = _select_nodes(
        profile,
        node_count=resolved_nodes,
        multi_core=multi_core,
        include_runtime_window_nodes=spec.include_runtime_window_nodes,
        anchor=anchor,
    )

    cores_raw: list[dict[str, Any]] = []
    for cmeta in cores_meta:
        cid = str(cmeta["id"])
        cores_raw.append(
            {
                "id": cid,
                "name": str(cmeta.get("name") or cid),
                "token": deterministic_core_token(cid, seed=seed),
                "paths": build_sandbox_emulator_paths(root, cid),
                "global_settings": deepcopy(cmeta.get("global_settings") or {"fps": 24, "audio": 1, "fastplay": 1, "cleanmode": 1}),
                "cpu_affinity_enabled": bool(cmeta.get("cpu_affinity_enabled", False)),
            }
        )

    console_raw = deepcopy(profile.get("console") or {})
    console_raw.update(
        {
            "metrics_db": "data/ldplayer2_metrics.sqlite3",
            "frontend_dist": "frontend/dist",
            "auth_username": auth_username,
            "auth_password": auth_password,
            "backend_auto_restart_enabled": False,
            "core_auto_restart_enabled": False,
            "task_center_auto_run_on_backend_startup": False,
        }
    )

    runtime_raw = deepcopy(profile.get("runtime") or {})
    scheduler_raw = deepcopy(profile.get("scheduler") or {})
    raw_config: dict[str, Any] = {
        "console": console_raw,
        "runtime": runtime_raw,
        "cores": cores_raw,
        "click_targets": deepcopy(profile.get("click_targets") or {"tili_gift": [770, 650]}),
        "nodes": nodes_raw,
        "scheduler": scheduler_raw,
        "hash_list": deepcopy(profile.get("hash_list") or {}),
        "screenshot_detection": deepcopy(profile.get("screenshot_detection") or {"regions": {}, "rules": []}),
        "notifications": _build_notifications_raw(cores_raw, nodes_raw),
    }

    # Validate config against real parser with PROJECT_ROOT bound to target root.
    with patch.object(config_module, "PROJECT_ROOT", root):
        parsed_config = parse_config(deepcopy(raw_config))

    for name in DATASET_PATHS:
        path = root / name
        if name in {Path("data/previews"), Path("data/config_backups")} and path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    write_dataset_config(root, raw_config)

    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    metrics_db = data_dir / "ldplayer2_metrics.sqlite3"
    events_db = data_dir / "ldplayer2_operational_events.sqlite3"
    preview_db = data_dir / "ldplayer2_preview_history.sqlite3"
    notif_db = data_dir / "ldplayer2_notification_state.sqlite3"
    backups_dir = data_dir / "config_backups"
    previews_dir = data_dir / "previews"

    # Initialize exact schemas through production store classes.
    with patch.object(config_module, "PROJECT_ROOT", root):
        DailyMetricsStore(metrics_db, timeline_event_retention_days=int(console_raw.get("timeline_event_retention_days", 7)))
        runtime_store = TaskCenterRuntimeStore(metrics_db)
        OperationalEventStore(events_db, timeline_event_retention_days=int(console_raw.get("timeline_event_retention_days", 7)))
        PreviewHistoryStore(preview_db)
        notif_store = NotificationStateStore(notif_db)
        backup_store = ConfigBackupStore(backups_dir)

    # Identify a small set of "hot/problematic" nodes so dashboard anomaly rankings look rich.
    hot_node_keys = {
        node_key(str(n["core_id"]), int(n["node_id"]))
        for n in nodes_raw[: max(2, min(6, len(nodes_raw) // 5))]
        if n["automation_enabled"]
    }

    metrics_stats = profile.get("metrics_stats") or {}
    daily_stats = metrics_stats.get("daily_node_metrics") or {}
    runtime_profiles: list[dict[str, Any]] = list(metrics_stats.get("runtime_mode_profiles") or [])
    profiles_by_plan: dict[str, list[dict[str, Any]]] = {}
    for rp in runtime_profiles:
        profiles_by_plan.setdefault(str(rp["plan_id"]), []).append(rp)

    # 1. Populate daily_node_metrics & runtime_mode_metrics
    daily_rows: list[tuple[Any, ...]] = []
    runtime_rows: list[tuple[Any, ...]] = []
    avg_run = float(daily_stats.get("avg_run_seconds", 14500.0))
    avg_launch = float(daily_stats.get("avg_launch_count", 9.0))
    avg_reboot = float(daily_stats.get("avg_reboot_count", 2.0))
    avg_shot = float(daily_stats.get("avg_screenshot_count", 110.0))
    avg_success = float(daily_stats.get("avg_success_count", 3.5))
    avg_timeout = float(daily_stats.get("avg_timeout_count", 0.5))

    for day_offset in range(resolved_days - 1, -1, -1):
        day_dt = anchor - timedelta(days=day_offset)
        day_str = day_dt.date().isoformat()
        is_today = day_offset == 0
        # Today progresses up to anchor time of day.
        day_fraction = max(0.25, (anchor.hour * 60 + anchor.minute) / 1440.0) if is_today else 1.0

        for node in nodes_raw:
            cid = str(node["core_id"])
            nid = int(node["node_id"])
            nkey = node_key(cid, nid)
            if not node["automation_enabled"] and rng.random() < 0.7:
                continue

            is_hot = nkey in hot_node_keys
            factor = rng.uniform(0.65, 1.35) * day_fraction
            run_seconds = max(300, int(avg_run * factor * (1.2 if is_hot else 1.0)))
            launch_count = max(1, int(round(avg_launch * factor)))
            quit_count = max(1, launch_count - (1 if is_today and rng.random() < 0.2 else 0))
            reboot_count = max(
                0,
                int(round(avg_reboot * factor * (2.6 if is_hot else rng.uniform(0.3, 1.3)))),
            )
            screenshot_count = max(5, int(round(avg_shot * factor)))
            timeout_count = max(
                1 if (is_hot and is_today) else 0,
                int(round(avg_timeout * factor * (3.2 if is_hot else rng.uniform(0.0, 1.5)))),
            )
            success_count = max(1, int(round(avg_success * factor * (0.75 if is_hot else 1.05))))
            last_shot = f"{nid}_{rng.randint(100, 9999)}"
            event_ts = (
                anchor - timedelta(minutes=rng.randint(2, max(5, int(day_fraction * 420))))
                if is_today
                else day_dt.replace(hour=rng.randint(12, 23), minute=rng.randint(0, 59), second=rng.randint(0, 59))
            )
            last_outcome = "timeout" if (is_hot and rng.random() < 0.45) else "success"
            daily_rows.append(
                (
                    day_str,
                    nkey,
                    run_seconds,
                    reboot_count,
                    launch_count,
                    quit_count,
                    screenshot_count,
                    success_count,
                    timeout_count,
                    last_shot,
                    "quit",
                    event_ts.isoformat(),
                    last_outcome,
                    event_ts.isoformat(),
                )
            )

            plan_id = node.get("plan_id")
            if plan_id and plan_id in profiles_by_plan:
                for rp in profiles_by_plan[plan_id]:
                    if is_today and rng.random() > min(0.95, day_fraction + 0.3):
                        continue
                    req_success = bool(rp.get("require_success", True))
                    death_min = int(rp.get("death_minutes", 60))
                    if not req_success:
                        s_cnt = 0
                        s_sec = 0
                        t_cnt = max(1, int(round(float(rp.get("avg_daily_attempts_per_active_node", 1.0)) * day_fraction)))
                        e_cnt = 0
                        r_outcome = "timeout"
                    else:
                        base_attempts = max(1, int(round(float(rp.get("avg_daily_attempts_per_active_node", 1.2)))))
                        s_cnt = max(1, int(round(base_attempts * max(0.5, float(rp.get("success_rate", 0.75))))))
                        avg_dur = float(rp.get("avg_success_run_seconds", 2400.0)) or 2400.0
                        s_sec = int(sum(max(180.0, rng.gauss(avg_dur, avg_dur * 0.18)) for _ in range(s_cnt)))
                        t_cnt = (1 if (is_hot or rng.random() < float(rp.get("timeout_rate", 0.08))) else 0)
                        e_cnt = (1 if (is_hot and rng.random() < 0.35) else 0)
                        r_outcome = "timeout" if t_cnt > 0 and rng.random() < 0.4 else "success"
                    runtime_rows.append(
                        (
                            day_str,
                            nkey,
                            str(rp["plan_id"]),
                            str(rp["plan_name"]),
                            str(rp["mode_id"]),
                            int(rp["cycle"]),
                            str(rp["priority"]),
                            1 if req_success else 0,
                            death_min,
                            s_cnt,
                            s_sec,
                            t_cnt,
                            e_cnt,
                            r_outcome,
                            event_ts.isoformat(),
                        )
                    )

    # 2. Populate node_detection_events, operational_events, and synchronized previews!
    detection_rows: list[tuple[Any, ...]] = []
    operational_rows: list[tuple[Any, ...]] = []
    preview_rows: list[tuple[Any, ...]] = []

    retention_days = max(1, min(resolved_days, int(console_raw.get("timeline_event_retention_days", 7))))
    event_span_minutes = max(180, retention_days * 24 * 60 - 15)

    jpeg_quality = int(console_raw.get("preview_jpeg_quality", 75))
    thumb_edge = int(console_raw.get("preview_thumbnail_max_edge", 142))
    thumb_quality = int(console_raw.get("preview_thumbnail_jpeg_quality", 52))

    # System-level operational events
    system_events = [
        (anchor - timedelta(hours=6), "core", "info", cores_raw[0]["id"], None, None, "connect", f"core {cores_raw[0]['id']} connected", {"capabilities": ["launch", "quit", "preview"]}),
        (anchor - timedelta(hours=5, minutes=30), "config", "info", None, None, None, "settings_saved", "settings config saved", {"changed_fields": ["nodes", "scheduler"]}),
        (anchor - timedelta(hours=3, minutes=20), "task_center", "info", None, None, None, "resume", "task center resumed", {"source": "api"}),
        (anchor - timedelta(minutes=25), "task_center", "info", None, None, None, "pause", "task center paused", {"source": "api"}),
    ]
    for ev_ts, cat, sev, cid, nid, nkey, act, msg, pl in system_events:
        operational_rows.append(
            (ev_ts.isoformat(), cat, sev, cid, nid, nkey, act, msg, json.dumps(pl, ensure_ascii=False, sort_keys=True))
        )

    # Rules lookup for realistic detection events
    detection_events_by_type = [
        ("threshold_reboot", "stable_unknown", "warn", 1, 0, 0, 1, None, None),
        ("reboot", "longmian", "reboot", 0, 0, 0, 1, None, None),
        ("quit_success", "battle_finished", "quit_success", 0, 0, 1, 0, None, None),
        ("warned", "stable_unknown", "warn", 0, 1, 0, 0, None, None),
        ("ignored", "stable_xuanmen", "ignore", 0, 0, 0, 0, None, None),
        ("click", "tili_gift", "click", 0, 0, 0, 0, json.dumps([770, 650]), None),
        ("skipped", None, None, 0, 0, 0, 0, None, "missing_previous_screenshot"),
        ("no_match", None, None, 0, 0, 0, 0, None, None),
    ]

    total_preview_files = 0
    for node_idx, node in enumerate(nodes_raw):
        cid = str(node["core_id"])
        nid = int(node["node_id"])
        nkey = node_key(cid, nid)
        is_hot = nkey in hot_node_keys
        plan_id, plan_name, cycle, mode_id, req_success, death_minutes = _pick_mode_for_plan(scheduler_raw, node.get("plan_id"))

        node_preview_dir = previews_dir / cid
        node_history_dir = node_preview_dir / "history" / str(nid)
        node_history_dir.mkdir(parents=True, exist_ok=True)

        # Build sorted timestamps for this node's previews (recent window so today's panels are populated).
        regular_count = resolved_previews - resolved_event_previews
        event_timestamps: list[tuple[datetime, str, str | None]] = []

        # Ensure at least 2 event previews land within TODAY so stuck-previews default view is always rich!
        today_start = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
        today_minutes = max(10, int((anchor - today_start).total_seconds() // 60))
        event_kind_cycle = (
            [("threshold_reboot", "stable_unknown"), ("reboot", "longmian"), ("quit_success", "battle_finished")]
            if is_hot
            else [("quit_success", "battle_finished"), ("threshold_reboot", "stable_unknown"), ("reboot", "longmian")]
        )

        for ev_i in range(resolved_event_previews):
            ev_kind, ev_rule = event_kind_cycle[ev_i % len(event_kind_cycle)]
            if ev_i < 2:
                offset_min = max(1, int(today_minutes * (ev_i + 1) / 3) + rng.randint(0, 4))
                ev_ts = max(today_start, anchor - timedelta(minutes=offset_min, seconds=rng.randint(1, 45)))
            else:
                offset_min = rng.randint(today_minutes + 15, max(today_minutes + 60, event_span_minutes))
                ev_ts = anchor - timedelta(minutes=offset_min, seconds=rng.randint(1, 55))
            event_timestamps.append((ev_ts.replace(microsecond=rng.randint(100000, 999000)), ev_kind, ev_rule))

        regular_timestamps: list[datetime] = []
        for reg_i in range(regular_count):
            frac = (reg_i + 1) / float(regular_count + 1)
            offset_min = max(2, int(event_span_minutes * (1.0 - frac)) + rng.randint(0, 10))
            ts = (anchor - timedelta(minutes=offset_min, seconds=rng.randint(0, 59))).replace(
                microsecond=rng.randint(100000, 999000)
            )
            regular_timestamps.append(ts)

        # Write regular previews
        latest_bytes: bytes | None = None
        latest_ts: datetime | None = None
        frame_seq = 1
        for ts in sorted(regular_timestamps):
            large_bytes, thumb_bytes = create_synthetic_preview_pair(
                core_id=cid,
                node_id=nid,
                label="normal",
                timestamp=ts,
                width=img_w,
                height=img_h,
                frame_seq=frame_seq,
                jpeg_quality=jpeg_quality,
                thumbnail_max_edge=thumb_edge,
                thumbnail_quality=thumb_quality,
            )
            digest8 = hashlib.sha256(large_bytes).hexdigest()[:8]
            image_id = f"{ts.strftime('%Y%m%dT%H%M%S%f')}-{digest8}"
            filename = f"{image_id}.jpg"
            thumb_name = f"{image_id}.thumb.jpg"
            (node_history_dir / filename).write_bytes(large_bytes)
            (node_history_dir / thumb_name).write_bytes(thumb_bytes)
            total_preview_files += 2
            preview_rows.append(
                (cid, nid, image_id, ts.isoformat(), len(large_bytes), 0, filename, thumb_name, anchor.isoformat(), 1)
            )
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
                latest_bytes = large_bytes
            frame_seq += 1

        # Write event previews + synchronized detection_events + operational_events!
        for ev_ts, ev_kind, ev_rule in sorted(event_timestamps, key=lambda x: x[0]):
            large_bytes, thumb_bytes = create_synthetic_preview_pair(
                core_id=cid,
                node_id=nid,
                label=ev_kind,
                timestamp=ev_ts,
                width=img_w,
                height=img_h,
                frame_seq=frame_seq,
                rule_id=ev_rule,
                jpeg_quality=jpeg_quality,
                thumbnail_max_edge=thumb_edge,
                thumbnail_quality=thumb_quality,
            )
            digest8 = hashlib.sha256(large_bytes).hexdigest()[:8]
            image_id = f"{ev_ts.strftime('%Y%m%dT%H%M%S%f')}-{digest8}.event"
            filename = f"{image_id}.jpg"
            thumb_name = f"{image_id}.thumb.jpg"
            (node_history_dir / filename).write_bytes(large_bytes)
            (node_history_dir / thumb_name).write_bytes(thumb_bytes)
            total_preview_files += 2
            preview_rows.append(
                (cid, nid, image_id, ev_ts.isoformat(), len(large_bytes), 1, filename, thumb_name, anchor.isoformat(), 1)
            )
            if latest_ts is None or ev_ts > latest_ts:
                latest_ts = ev_ts
                latest_bytes = large_bytes

            shot_now = f"{nid}_{1000 + frame_seq * 37}"
            shot_prev = f"{nid}_{960 + frame_seq * 37}"
            matched_action = (
                "warn" if ev_kind == "threshold_reboot" else ("reboot" if ev_kind == "reboot" else "quit_success")
            )
            details = {
                "moved_to_host": True,
                "previous_screenshot_name": shot_prev,
                "captured_at": ev_ts.isoformat(),
                "actions_count": 1,
                "preview_publish": {
                    "uploaded": True,
                    "screenshot_name": shot_now,
                    "captured_at": ev_ts.isoformat(),
                    "compression_mode": "core",
                    "event_preview": True,
                    "error": None,
                },
                "matches": [
                    {
                        "rule_id": ev_rule,
                        "action": matched_action,
                        "target": None,
                        "amount": 2 if matched_action == "warn" else None,
                        "executable": True,
                    }
                ],
                "inspection_status": "matched",
                "run_context": {
                    "source": "detection",
                    "reason": "screenshot_inspect",
                    "mode": None,
                    "plan_id": plan_id,
                    "plan_name": plan_name,
                    "mode_id": mode_id,
                    "cycle": cycle,
                    "priority": "normal",
                    "require_success": req_success,
                    "death_minutes": death_minutes,
                    "current_reboot_count": 1 if ev_kind != "quit_success" else 0,
                    "screenshot_warn": 0,
                    "state": "screenshotting",
                    "current_action": "screenshot_requested",
                },
            }
            detection_rows.append(
                (
                    ev_ts.replace(microsecond=0).isoformat(),
                    cid,
                    nid,
                    nkey,
                    shot_now,
                    shot_prev,
                    ev_kind,
                    ev_rule,
                    matched_action,
                    1 if ev_kind == "threshold_reboot" else 0,
                    0,
                    1 if ev_kind == "quit_success" else 0,
                    1 if ev_kind in {"threshold_reboot", "reboot"} else 0,
                    None,
                    None,
                    json.dumps(details, ensure_ascii=False),
                )
            )

            # Matching operational launch before + stop/reboot immediately after
            launch_ts = ev_ts - timedelta(minutes=rng.randint(15, 45))
            base_payload = {
                "current_reboot_count": 1 if ev_kind != "quit_success" else 0,
                "cycle": cycle,
                "death_minutes": death_minutes,
                "mode": "Run",
                "mode_id": mode_id,
                "plan_id": plan_id,
                "plan_name": plan_name,
                "priority": "normal",
                "reason": "scheduler_launch",
                "require_success": req_success,
                "screenshot_warn": 0,
                "source": "scheduler",
            }
            operational_rows.append(
                (
                    launch_ts.isoformat(),
                    "node",
                    "info",
                    cid,
                    nid,
                    nkey,
                    "scheduler_launch",
                    f"node {nkey} scheduled launch requested",
                    json.dumps(base_payload, ensure_ascii=False, sort_keys=True),
                )
            )
            if ev_kind == "quit_success":
                stop_payload = {**base_payload, "mode": "Quit_Good", "reason": "detection_quit_success"}
                operational_rows.append(
                    (
                        (ev_ts + timedelta(seconds=1)).isoformat(),
                        "node",
                        "info",
                        cid,
                        nid,
                        nkey,
                        "scheduler_stop_success",
                        f"node {nkey} successful stop requested",
                        json.dumps(stop_payload, ensure_ascii=False, sort_keys=True),
                    )
                )
            else:
                rb_payload = {**base_payload, "mode": "ReBoot", "reason": "detection_reboot"}
                operational_rows.append(
                    (
                        (ev_ts + timedelta(seconds=1)).isoformat(),
                        "node",
                        "warning",
                        cid,
                        nid,
                        nkey,
                        "scheduler_reboot",
                        f"node {nkey} scheduled reboot requested",
                        json.dumps(rb_payload, ensure_ascii=False, sort_keys=True),
                    )
                )
            frame_seq += 1

        # Write latest node preview image `{node_id}.jpg`
        if latest_bytes is None:
            latest_bytes, _ = create_synthetic_preview_pair(
                core_id=cid,
                node_id=nid,
                label="normal",
                timestamp=anchor,
                width=img_w,
                height=img_h,
                frame_seq=0,
                jpeg_quality=jpeg_quality,
                thumbnail_max_edge=thumb_edge,
                thumbnail_quality=thumb_quality,
            )
        (node_preview_dir / f"{nid}.jpg").write_bytes(latest_bytes)
        total_preview_files += 1

        # Additional non-event detection rows (no_match, warned, ignored, skipped, click)
        extra_det = max(4, spec.detections_per_node - resolved_event_previews)
        det_weights = {
            "no_match": 0.78,
            "skipped": 0.08,
            "warned": 0.08,
            "ignored": 0.04,
            "click": 0.02,
        }
        det_lookup = {item[0]: item for item in detection_events_by_type}
        for d_i in range(extra_det):
            res = _weighted_choice(rng, det_weights, "no_match")
            _, rule_id, action_name, w_b, w_a, n_q, n_r, n_c, skip_r = det_lookup[res]
            dts = anchor - timedelta(minutes=rng.randint(3, event_span_minutes), seconds=rng.randint(0, 59))
            shot_now = f"{nid}_{3000 + d_i * 19}"
            shot_prev = None if res == "skipped" else f"{nid}_{2980 + d_i * 19}"
            details = {
                "moved_to_host": True,
                "previous_screenshot_name": shot_prev,
                "captured_at": dts.isoformat(),
                "actions_count": 1 if action_name in {"warn", "click"} else 0,
                "matches": (
                    [{"rule_id": rule_id, "action": action_name, "target": "tili_gift" if res == "click" else None, "amount": 2 if res == "warned" else None, "executable": res != "ignored"}]
                    if rule_id
                    else []
                ),
                "inspection_status": "skipped" if res == "skipped" else ("matched" if rule_id else "no_match"),
                "run_context": {
                    "source": "detection",
                    "reason": "screenshot_inspect",
                    "mode": None,
                    "plan_id": plan_id,
                    "plan_name": plan_name,
                    "mode_id": mode_id,
                    "cycle": cycle,
                    "priority": "normal",
                    "require_success": req_success,
                    "death_minutes": death_minutes,
                    "current_reboot_count": 0,
                    "screenshot_warn": w_a,
                    "state": "screenshotting",
                    "current_action": "screenshot_requested",
                },
            }
            detection_rows.append(
                (
                    dts.replace(microsecond=0).isoformat(),
                    cid,
                    nid,
                    nkey,
                    shot_now,
                    shot_prev,
                    res,
                    rule_id,
                    action_name,
                    w_b,
                    w_a,
                    n_q,
                    n_r,
                    n_c,
                    skip_r,
                    json.dumps(details, ensure_ascii=False),
                )
            )

        # Add timeout_stop / policy_stop / relaunch / preview recovered operational events for timeline diversity
        to_ts = max(today_start, anchor - timedelta(minutes=rng.randint(8, max(20, today_minutes))))
        to_payload = {
            "current_reboot_count": 0,
            "cycle": 1,
            "death_minutes": 11,
            "mode": "Quit",
            "mode_id": mode_id,
            "plan_id": plan_id,
            "plan_name": plan_name,
            "priority": "quick" if node_idx % 2 == 0 else "normal",
            "reason": "timeout",
            "require_success": False if node_idx % 2 == 0 else True,
            "screenshot_warn": 0,
            "source": "scheduler",
        }
        operational_rows.append(
            (
                to_ts.isoformat(),
                "node",
                "info" if node_idx % 2 == 0 else "warning",
                cid,
                nid,
                nkey,
                "scheduler_timeout_stop",
                f"node {nkey} {'expected timeout completed' if node_idx % 2 == 0 else 'timeout stop requested'}",
                json.dumps(to_payload, ensure_ascii=False, sort_keys=True),
            )
        )
        if is_hot:
            operational_rows.append(
                (
                    (to_ts - timedelta(minutes=20)).isoformat(),
                    "node",
                    "warning",
                    cid,
                    nid,
                    nkey,
                    "scheduler_relaunch",
                    f"node {nkey} unexpected stopped, relaunch requested",
                    json.dumps({**to_payload, "mode": "Run_Patch", "reason": "unexpected_stopped"}, ensure_ascii=False, sort_keys=True),
                )
            )
            operational_rows.append(
                (
                    (to_ts - timedelta(minutes=40)).isoformat(),
                    "preview",
                    "warning",
                    cid,
                    nid,
                    nkey,
                    "error",
                    f"preview failed for {nkey}: synthetic transient timeout",
                    "{}",
                )
            )
            operational_rows.append(
                (
                    (to_ts - timedelta(minutes=35)).isoformat(),
                    "preview",
                    "info",
                    cid,
                    nid,
                    nkey,
                    "recovered",
                    f"preview recovered for {nkey}",
                    "{}",
                )
            )

    # Batch insert into metrics SQLite
    with closing(sqlite3.connect(metrics_db)) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO daily_node_metrics (
                day, node_index, run_seconds, reboot_count, launch_count, quit_count,
                screenshot_count, success_count, timeout_count, last_screenshot_name,
                last_event, last_event_time, last_outcome, last_outcome_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            daily_rows,
        )
        conn.executemany(
            """
            INSERT OR REPLACE INTO runtime_mode_metrics (
                day, node_key, plan_id, plan_name, mode_id, cycle, priority,
                require_success, death_minutes, success_count, success_run_seconds,
                timeout_count, error_count, last_outcome, last_outcome_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            runtime_rows,
        )
        conn.executemany(
            """
            INSERT INTO node_detection_events (
                created_at, core_id, node_id, node_key, screenshot_name,
                previous_screenshot_name, result, matched_rule_id, matched_action,
                warning_before, warning_after, need_quit, need_reboot, need_click,
                skipped_reason, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sorted(detection_rows, key=lambda r: r[0]),
        )
        conn.commit()

    # Batch insert into operational events SQLite
    with closing(sqlite3.connect(events_db)) as conn:
        conn.executemany(
            """
            INSERT INTO operational_events (
                created_at, category, severity, core_id, node_id, node_key,
                action, message, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sorted(operational_rows, key=lambda r: r[0]),
        )
        conn.commit()

    # Batch insert into preview history SQLite + mark rebuild state completed
    with closing(sqlite3.connect(preview_db)) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO preview_history (
                core_id, node_id, image_id, captured_at, size, event_preview,
                filename, thumbnail_filename, indexed_at, rebuild_generation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            preview_rows,
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO preview_history_rebuild_state (
                job_name, state, cursor_core_id, cursor_node_id, cursor_image_id,
                scanned_nodes, total_nodes, started_at, updated_at, completed_at,
                last_error, rebuild_generation
            ) VALUES ('preview_history', 'completed', NULL, NULL, NULL, ?, ?, ?, ?, ?, NULL, 1)
            """,
            (len(nodes_raw), len(nodes_raw), anchor.isoformat(), anchor.isoformat(), anchor.isoformat()),
        )
        conn.commit()

    # 3. Write matching TaskCenter runtime snapshot (v3) if requested
    if runtime_state != "none":
        with patch.object(config_module, "PROJECT_ROOT", root):
            temp_tc = TaskCenter(commands=_create_dummy_commands(parsed_config), config=parsed_config)
            fingerprint = temp_tc.runtime_fingerprint()

        occurrences = tuple(_active_windows_for_time(scheduler_raw, anchor))
        window_keys = tuple(occ.window_key for occ in occurrences)
        occ_by_plan = {occ.plan_id: occ for occ in occurrences}

        window_node_attempts: dict[str, dict[str, int]] = {wk: {} for wk in window_keys}
        window_node_next_cycles: dict[str, dict[str, int]] = {wk: {} for wk in window_keys}
        window_node_retry_positions: dict[str, dict[str, int]] = {wk: {} for wk in window_keys}
        window_node_success_cycles: dict[str, dict[str, set[int]]] = {wk: {} for wk in window_keys}
        window_node_completed: dict[str, set[str]] = {wk: set() for wk in window_keys}

        snapshot_nodes: dict[str, dict[str, Any]] = {}
        launch_queue: list[str] = []
        max_running = min(int(runtime_raw.get("max_running_nodes", 16)), max(2, len(nodes_raw) // 4))
        running_assigned = 0

        for idx, node in enumerate(nodes_raw):
            cid = str(node["core_id"])
            nid = int(node["node_id"])
            nkey = node_key(cid, nid)
            pid = node.get("plan_id")
            occ = occ_by_plan.get(str(pid)) if pid else None
            is_running = (
                runtime_state == "paused"
                and bool(node["automation_enabled"])
                and occ is not None
                and running_assigned < max_running
            )
            if is_running:
                running_assigned += 1
            elif bool(node["automation_enabled"]) and occ is not None:
                if idx % 5 == 0:
                    window_node_completed[occ.window_key].add(nkey)
                    window_node_success_cycles[occ.window_key][nkey] = {1}
                    window_node_next_cycles[occ.window_key][nkey] = 2
                else:
                    launch_queue.append(nkey)
                    window_node_next_cycles[occ.window_key][nkey] = 1 if idx % 3 != 0 else 2
                    if idx % 4 == 0:
                        window_node_attempts[occ.window_key][nkey] = 1
                        window_node_retry_positions[occ.window_key][nkey] = idx

            started_at = anchor - timedelta(minutes=rng.randint(5, 25)) if is_running else None
            death_ts = (anchor + timedelta(minutes=rng.randint(15, 80))).isoformat() if is_running else None
            snapshot_nodes[nkey] = {
                "config_tombstone": False,
                "core_id": cid,
                "current_reboot_count": 1 if (is_running and nkey in hot_node_keys) else 0,
                "death_time": death_ts,
                "health_status": "warning" if (is_running and nkey in hot_node_keys) else ("running" if is_running else "idle"),
                "index": nid,
                "last_end_time": (anchor - timedelta(minutes=rng.randint(10, 120))).isoformat(),
                "last_reboot_time": (anchor - timedelta(hours=2)).isoformat() if nkey in hot_node_keys else None,
                "last_screen_time": (anchor - timedelta(seconds=rng.randint(20, 90))).isoformat() if is_running else None,
                "need_click": None,
                "need_quit": False,
                "need_reboot": False,
                "node_id": nid,
                "node_key": nkey,
                "run_action_epoch_started_at": started_at.isoformat() if started_at else None,
                "run_active_task_results": {},
                "run_active_tasks": [],
                "run_completed": False,
                "run_cycle": 1 if is_running else None,
                "run_death_minutes": 110 if is_running else None,
                "run_mode_id": occ.mode_id if (is_running and occ) else None,
                "run_plan_id": occ.plan_id if (is_running and occ) else None,
                "run_plan_name": next((p["name"] for p in scheduler_raw.get("plans") or [] if occ and p["id"] == occ.plan_id), None) if is_running else None,
                "run_priority": "normal" if is_running else None,
                "run_require_success": True,
                "run_source": "scheduler" if is_running else None,
                "screenshot_before": f"{nid}_1001" if is_running else None,
                "screenshot_now": f"{nid}_1042" if is_running else None,
                "screenshot_warn": 1 if (is_running and nkey in hot_node_keys) else 0,
                "start_times": started_at.timestamp() if started_at else None,
                "status": is_running,
                "times": 1 if is_running else 0,
            }

        snapshot = TaskCenterRuntimeSnapshot(
            fingerprint=fingerprint,
            status=runtime_state,
            current_window_keys=window_keys,
            window_occurrences=occurrences,
            group_current_times={occ.plan_id: 2 for occ in occurrences},
            window_node_attempts=window_node_attempts,
            window_node_next_cycles=window_node_next_cycles,
            window_node_retry_positions=window_node_retry_positions,
            window_node_success_cycles=window_node_success_cycles,
            window_node_completed=window_node_completed,
            retry_sequence=len(nodes_raw),
            current_times=max(1, running_assigned),
            launch_queue=launch_queue,
            nodes=snapshot_nodes,
            saved_at=anchor,
        )
        runtime_store.save(snapshot)
        if runtime_store.load(fingerprint) != snapshot:
            raise ValueError("generated runtime snapshot did not round-trip")

    # 4. Notification state sample rows
    notif_store.mark_sent(
        "demo_core_offline",
        f"core:{cores_raw[0]['id']}",
        f"offline:{anchor.date().isoformat()}",
        anchor - timedelta(hours=4),
    )
    notif_store.mark_failed(
        "demo_node_reboots",
        f"node:{node_key(cores_raw[0]['id'], int(nodes_raw[0]['node_id']))}",
        f"reboots:{anchor.date().isoformat()}",
        "SMTP disabled in synthetic testdata",
    )

    # 5. Config backups (clean sanitized snapshots for Settings -> Backups / Diff)
    backup_reasons = [
        ("initial_testdata_seed", ["nodes", "scheduler"]),
        ("settings_saved", ["runtime"]),
        ("scheduler_saved", ["scheduler"]),
        ("runtime_windows_saved", ["nodes"]),
    ]
    for b_idx in range(spec.backup_count):
        reason, changed = backup_reasons[b_idx % len(backup_reasons)]
        variant = deepcopy(raw_config)
        variant["runtime"]["max_running_nodes"] = max(1, int(variant["runtime"]["max_running_nodes"]) - (spec.backup_count - 1 - b_idx))
        backup_store.create(
            variant,
            reason=reason,
            changed_fields=changed,
            created_at=anchor - timedelta(hours=(spec.backup_count - b_idx) * 6),
        )

    (root / MANAGED_MARKER).write_text(
        json.dumps({"mode": "synthetic", "created_at": anchor.isoformat()}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        "target_root": str(root),
        "preset": preset,
        "seed": seed,
        "cores": len(cores_raw),
        "nodes": len(nodes_raw),
        "days": resolved_days,
        "daily_metrics_rows": len(daily_rows),
        "runtime_mode_rows": len(runtime_rows),
        "detection_event_rows": len(detection_rows),
        "operational_event_rows": len(operational_rows),
        "preview_history_rows": len(preview_rows),
        "preview_files_written": total_preview_files,
        "config_backups": spec.backup_count,
        "runtime_state": runtime_state,
    }


def verify_dataset(target_root: str | Path, *, sandbox_root: Path | None = None) -> dict[str, Any]:
    """Validate config parseability, SQLite row counts, and preview file/index consistency."""
    root = safe_root(target_root)
    config_path = root / "config.json"
    if not config_path.is_file():
        raise FileNotFoundError(f"config.json not found under {root}")

    raw = json.loads(config_path.read_bytes())
    agent_path = root / "core_agent.json"
    for path in (config_path, agent_path):
        if path.read_bytes() != path.with_suffix(".json.last-good").read_bytes():
            raise ValueError(f"{path.name} does not match its last-good copy")
    with patch.object(config_module, "PROJECT_ROOT", root):
        parsed = parse_config(deepcopy(raw))
    agent = parse_core_agent_config(json.loads(agent_path.read_bytes()))
    primary = parsed.cores[0]
    if (agent.core_id, agent.paths, agent.global_settings, agent.token, agent.cpu_affinity_enabled) != (
        primary.id, primary.paths, primary.global_settings, primary.token, primary.cpu_affinity_enabled,
    ):
        raise ValueError("core agent configuration does not match the backend core")
    if any((agent.core_auto_restart_enabled, parsed.console.backend_auto_restart_enabled,
            parsed.console.core_auto_restart_enabled, parsed.console.task_center_auto_run_on_backend_startup,
            parsed.notifications.email.enabled, parsed.notifications.email.host, parsed.notifications.email.username,
            parsed.notifications.email.password, parsed.notifications.email.from_email,
            parsed.notifications.defaults.recipients,
            any(policy.enabled or policy.recipients for policy in parsed.notifications.policies))):
        raise ValueError("dataset configuration enables automation or retains email settings")
    for core in raw["cores"]:
        if core["paths"] != build_sandbox_emulator_paths(sandbox_root or root, core["id"]):
            raise ValueError("dataset paths are outside the local emulator sandbox")

    data_dir = root / "data"
    metrics_db, events_db, preview_db, notif_db = (data_dir / name for name in DATABASES)
    for db in (metrics_db, events_db, preview_db, notif_db):
        if not db.is_file():
            raise FileNotFoundError(db)
    previews_dir = data_dir / "previews"

    counts: dict[str, int] = {}
    with closing(sqlite3.connect(metrics_db.as_uri() + "?mode=ro", uri=True)) as conn:
        for tbl in ("daily_node_metrics", "runtime_mode_metrics", "node_detection_events", "task_center_runtime_state"):
            counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])

    with closing(sqlite3.connect(events_db.as_uri() + "?mode=ro", uri=True)) as conn:
        counts["operational_events"] = int(conn.execute("SELECT COUNT(*) FROM operational_events").fetchone()[0])

    missing_history_files = 0
    missing_thumb_files = 0
    invalid_preview_paths = 0
    samples: list[Path] = []
    with closing(sqlite3.connect(preview_db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT core_id, node_id, filename, thumbnail_filename, event_preview FROM preview_history"
        ).fetchall()
        counts["preview_history"] = len(rows)
        counts["preview_history_events"] = sum(1 for r in rows if int(r[4]) == 1)
        for cid, nid, fname, tname, event_preview in rows:
            hdir = previews_dir / str(cid) / "history" / str(nid)
            large_path = hdir / str(fname)
            thumb_path = hdir / str(tname)
            if (
                Path(fname).name != fname or Path(tname).name != tname
                or not str(fname).endswith((".jpg", ".event.png") if int(event_preview) == 1 else ".jpg")
                or not str(tname).endswith(".thumb.jpg")
                or not large_path.resolve().is_relative_to(previews_dir) or not thumb_path.resolve().is_relative_to(previews_dir)
            ):
                invalid_preview_paths += 1
                continue
            if not large_path.is_file():
                missing_history_files += 1
            if not thumb_path.is_file():
                missing_thumb_files += 1
            elif not samples and large_path.is_file():
                samples.extend((large_path, thumb_path))

    latest_present = 0
    for node in parsed.nodes:
        latest = previews_dir / node.core_id / f"{node.node_id}.jpg"
        if latest.is_file():
            latest_present += 1
            if latest_present == 1:
                samples.append(latest)

    daily_store = DailyMetricsStore(metrics_db)
    counts["daily_store_today"] = len(daily_store.get_daily())
    runtime_store = TaskCenterRuntimeStore(metrics_db)
    if counts["task_center_runtime_state"]:
        with patch.object(config_module, "PROJECT_ROOT", root), patch.object(TaskCenter, "_restore_runtime_snapshot", lambda self: None):
            task_center = TaskCenter(commands=_create_dummy_commands(parsed), config=parsed)
        snapshot = runtime_store.load(task_center.runtime_fingerprint())
        if snapshot is None:
            raise ValueError("task center runtime snapshot cannot be loaded with the current config fingerprint")
        counts["runtime_snapshot_nodes"] = len(snapshot.nodes)
        counts["runtime_snapshot_queue"] = len(snapshot.launch_queue)

    events_store = OperationalEventStore(events_db)
    counts["operational_store_sample"] = len(events_store.list(limit=1))
    history_store = PreviewHistoryStore(preview_db)
    if rows:
        cid, nid = str(rows[0][0]), int(rows[0][1])
        counts["preview_store_sample"] = int(history_store.list_page(
            cid, nid, start_at=None, end_at=None, limit=1
        )["total_count"])

    backups_store = ConfigBackupStore(data_dir / "config_backups")
    backup_json_count = len(backups_store.list())
    notif_store = NotificationStateStore(notif_db)
    with closing(sqlite3.connect(notif_db.as_uri() + "?mode=ro", uri=True)) as conn:
        counts["notification_state"] = int(conn.execute("SELECT COUNT(*) FROM notification_state").fetchone()[0])
        first = conn.execute("SELECT policy_id, scope_key FROM notification_state LIMIT 1").fetchone()
    counts["notification_store_sample"] = int(first is not None and notif_store.get(*first) is not None)

    for path in samples:
        if cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR) is None:
            raise ValueError("sample preview image cannot be decoded by OpenCV")

    return {
        "ok": missing_history_files == 0 and missing_thumb_files == 0 and invalid_preview_paths == 0,
        "target_root": str(root),
        "cores": len(parsed.cores),
        "nodes": len(parsed.nodes),
        "latest_previews_present": latest_present,
        "missing_history_files": missing_history_files,
        "missing_thumb_files": missing_thumb_files,
        "invalid_preview_paths": invalid_preview_paths,
        "config_backup_files": backup_json_count,
        "counts": counts,
    }
