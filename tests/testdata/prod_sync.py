from __future__ import annotations

from contextlib import closing
from dataclasses import fields
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

from backend.notifications import NotificationStateStore
from ldplayer2_core import config as config_module
from ldplayer2_core.config import ConsoleSettings, parse_config
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.metrics import DailyMetricsStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import PreviewHistoryStore
from ldplayer2_core.task_center import TaskCenter

from .generator import DEFAULT_TEST_PASSWORD, _create_dummy_commands, build_sandbox_emulator_paths, verify_dataset, write_dataset_config
from .paths import DATABASES, DATASET_PATHS, MANAGED_MARKER, locked_target, reject_reparse, safe_root, within_directory
from .preview_synth import encode_thumbnail
from .profile import _copy_sqlite_readonly


def _sync_config(raw: dict[str, Any], target: Path, *, anonymize_names: bool, auth_username: str, auth_password: str) -> dict[str, Any]:
    console_source = raw.get("console") or {}
    console = {
        item.name: console_source[item.name]
        for item in fields(ConsoleSettings)
        if item.name in console_source and item.name not in {"auth_username", "auth_password"}
    }
    console.update({
        "metrics_db": "data/ldplayer2_metrics.sqlite3",
        "frontend_dist": "frontend/dist",
        "cors_origins": ["http://127.0.0.1:5173", "http://localhost:5173"],
        "auth_username": auth_username,
        "auth_password": auth_password,
        "backend_auto_restart_enabled": False,
        "core_auto_restart_enabled": False,
        "task_center_auto_run_on_backend_startup": False,
    })

    cores = []
    for index, core in enumerate(raw.get("cores") or [], start=1):
        core_id = str(core["id"])
        cores.append({
            "id": core_id,
            "name": f"模拟核心 {index:02d}" if anonymize_names else str(core.get("name") or core_id),
            "token": "test_only_prod_sync_token_" + hashlib.sha256(core_id.encode("utf-8")).hexdigest()[:48],
            "paths": build_sandbox_emulator_paths(target, core_id),
            "global_settings": {key: int(core["global_settings"][key]) for key in ("fps", "audio", "fastplay", "cleanmode")},
            "cpu_affinity_enabled": bool(core.get("cpu_affinity_enabled", False)),
        })

    nodes = []
    for index, node in enumerate(raw.get("nodes") or [], start=1):
        clean = {
            "core_id": str(node["core_id"]),
            "node_id": int(node.get("node_id", node.get("id"))),
            "id": int(node.get("node_id", node.get("id"))),
            "name": f"模拟节点 {index:02d}" if anonymize_names else str(node.get("name") or f"节点 {index:02d}"),
            "plan_id": node.get("plan_id"),
            "automation_enabled": bool(node.get("automation_enabled", True)),
        }
        if node.get("runtime_windows") is not None:
            clean["runtime_windows"] = node["runtime_windows"]
        nodes.append(clean)

    source_notifications = raw.get("notifications") or {}
    notification_policies = []
    for policy in source_notifications.get("policies") or []:
        notification_policies.append({
            **{key: policy[key] for key in ("id", "kind", "channel", "scope", "cooldown_minutes", "trigger") if key in policy},
            "name": f"测试通知策略 {len(notification_policies) + 1:02d}",
            "enabled": False,
            "recipients": [],
        })
    notifications = {
        "email": {
            "enabled": False, "host": "", "port": 465, "username": "", "password": "",
            "security": "ssl", "from_name": "LDPlayer2 测试", "from_email": "", "timeout_seconds": 10,
        },
        "defaults": {"recipients": [], "subject_prefix": "[TEST]"},
        "policies": notification_policies,
    }
    return {
        "console": console,
        "runtime": dict(raw.get("runtime") or {}),
        "cores": cores,
        "nodes": nodes,
        "scheduler": dict(raw.get("scheduler") or {}),
        "hash_list": dict(raw.get("hash_list") or {}),
        "click_targets": dict(raw.get("click_targets") or {}),
        "screenshot_detection": dict(raw.get("screenshot_detection") or {"regions": {}, "rules": []}),
        "notifications": notifications,
    }


def _copy_latest_previews(source_data: Path, target_data: Path, nodes: list[dict[str, Any]]) -> int:
    copied = 0
    for node in nodes:
        core_id, node_id = str(node["core_id"]), int(node["node_id"])
        source = source_data / "previews" / core_id / f"{node_id}.jpg"
        reject_reparse(source.parent)
        reject_reparse(source)
        destination = target_data / "previews" / core_id / f"{node_id}.jpg"
        try:
            image = source.read_bytes()
        except FileNotFoundError:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(image)
        copied += 1
    return copied


def _safe_preview_path(root: Path, core_id: str, node_id: int, filename: str) -> Path:
    if Path(filename).name != filename or "\\" in filename or ":" in filename:
        raise ValueError(f"preview history filename must be a basename: {filename!r}")
    result = root / core_id / "history" / str(node_id) / filename
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError("preview history path escapes preview directory")
    for entry in (root / core_id, result.parent.parent, result.parent, result):
        reject_reparse(entry)
    return result


def _sync_preview_history(
    source_data: Path, target_data: Path, mode: str, max_history_per_node: int, console: ConsoleSettings,
) -> dict[str, int]:
    target_db = target_data / DATABASES[2]
    with closing(sqlite3.connect(target_db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if mode == "latest-only":
            conn.execute("DELETE FROM preview_history")
        rows = conn.execute("""
            SELECT core_id, node_id, image_id, filename, thumbnail_filename
            FROM preview_history ORDER BY event_preview DESC, captured_at DESC, image_id DESC
        """).fetchall()
    kept_per_node: dict[tuple[str, int], int] = {}
    dropped = []
    generated = 0
    missing = 0
    preview_root = target_data / "previews"
    for row in rows:
        core_id, node_id = str(row["core_id"]), int(row["node_id"])
        node = (core_id, node_id)
        key = (*node, row["image_id"])
        if mode == "balanced" and kept_per_node.get(node, 0) >= max_history_per_node:
            dropped.append(key)
            continue
        source_large = _safe_preview_path(source_data / "previews", core_id, node_id, str(row["filename"]))
        try:
            image_bytes = source_large.read_bytes()
        except FileNotFoundError:
            dropped.append(key)
            missing += 1
            continue
        source_thumb = _safe_preview_path(source_data / "previews", core_id, node_id, str(row["thumbnail_filename"]))
        try:
            thumbnail = source_thumb.read_bytes()
        except (FileNotFoundError, PermissionError):
            thumbnail = b""
        if not thumbnail or cv2.imdecode(np.frombuffer(thumbnail, dtype=np.uint8), cv2.IMREAD_COLOR) is None:
            image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR) if image_bytes else None
            if image is None:
                dropped.append(key)
                missing += 1
                continue
            thumbnail = encode_thumbnail(
                image, max_edge=console.preview_thumbnail_max_edge, quality=console.preview_thumbnail_jpeg_quality,
            )
            generated += 1
        destination_large = _safe_preview_path(preview_root, core_id, node_id, str(row["filename"]))
        destination_thumb = _safe_preview_path(preview_root, core_id, node_id, str(row["thumbnail_filename"]))
        destination_large.parent.mkdir(parents=True, exist_ok=True)
        destination_large.write_bytes(image_bytes)
        destination_thumb.write_bytes(thumbnail)
        kept_per_node[node] = kept_per_node.get(node, 0) + 1

    with closing(sqlite3.connect(target_db)) as conn, conn:
        conn.executemany("DELETE FROM preview_history WHERE core_id=? AND node_id=? AND image_id=?", dropped)
    now = datetime.now().isoformat()
    PreviewHistoryStore(target_db).set_preview_history_rebuild_status(
        state="completed", cursor_core_id=None, cursor_node_id=None, cursor_image_id=None,
        scanned_nodes=len(kept_per_node), total_nodes=len(kept_per_node), started_at=now, completed_at=now, last_error=None,
    )
    return {"history_copied": sum(kept_per_node.values()), "thumbnail_generated": generated, "history_missing": missing}


def _repair_runtime_snapshot(metrics_db: Path, raw_config: dict[str, Any], target: Path) -> bool:
    with closing(sqlite3.connect(metrics_db)) as conn:
        row = conn.execute("SELECT fingerprint,payload FROM task_center_runtime_state WHERE id='task_center'").fetchone()
        if row is None:
            return False
        with patch.object(config_module, "PROJECT_ROOT", target), patch.object(TaskCenter, "_restore_runtime_snapshot", lambda self: None):
            parsed = parse_config(raw_config)
            center = TaskCenter(commands=_create_dummy_commands(parsed), config=parsed)
        fingerprint = center.runtime_fingerprint()
        payload = json.loads(str(row[1]))
        payload["fingerprint"] = fingerprint
        payload["status"] = "paused"
        conn.execute("UPDATE task_center_runtime_state SET fingerprint=?,status='paused',payload=? WHERE id='task_center'", (fingerprint, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        conn.commit()
        return True


def sync_production_data(
    prod_root: str | Path,
    target_root: str | Path,
    *,
    preview_mode: str = "balanced",
    max_history_per_node: int = 16,
    anonymize_names: bool = False,
    auth_username: str = "admin",
    auth_password: str = DEFAULT_TEST_PASSWORD,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    if preview_mode not in {"balanced", "latest-only", "full"}:
        raise ValueError("preview_mode must be balanced, latest-only, or full")
    if max_history_per_node < 1:
        raise ValueError("max_history_per_node must be at least 1")
    if len(auth_password) < 12:
        raise ValueError("auth_password must contain at least 12 characters")

    source = safe_root(prod_root)
    target = safe_root(target_root)
    config_path = source / "config.json"
    reject_reparse(config_path)
    if not config_path.is_file():
        raise FileNotFoundError(f"production config not found: {config_path}")
    if within_directory(target, source) or (target.exists() and within_directory(source, target)):
        raise ValueError("production source and target must not overlap")
    reject_reparse(source / "data")
    reject_reparse(source / "data" / "previews")
    raw_production = json.loads(config_path.read_text(encoding="utf-8"))
    raw = _sync_config(raw_production, target, anonymize_names=anonymize_names, auth_username=auth_username, auth_password=auth_password)
    with patch.object(config_module, "PROJECT_ROOT", target):
        parsed = parse_config(raw)

    with locked_target(target, allow_overwrite=allow_overwrite), tempfile.TemporaryDirectory(prefix=".ldp-prod-sync-", dir=target) as temp_dir:
        stage = Path(temp_dir) / "stage"
        stage.mkdir()
        stage_data = stage / "data"
        source_data = source / "data"
        stage_data.mkdir()
        write_dataset_config(stage, raw)

        metrics_source = Path((raw_production.get("console") or {}).get("metrics_db") or f"data/{DATABASES[0]}")
        if not metrics_source.is_absolute():
            metrics_source = source / metrics_source
        metrics_source = safe_root(metrics_source)
        if not metrics_source.is_relative_to(source_data):
            raise ValueError("production metrics database must be under the source data directory")
        sources = (metrics_source, *(source_data / name for name in DATABASES[1:]))
        for source_db, target_name in zip(sources, DATABASES, strict=True):
            _copy_sqlite_readonly(source_db, stage_data, target_name=target_name)
        metrics_db, events_db, preview_db, notification_db = (stage_data / name for name in DATABASES)
        DailyMetricsStore(metrics_db, timeline_event_retention_days=int(raw["console"].get("timeline_event_retention_days", 7)))
        OperationalEventStore(events_db, timeline_event_retention_days=int(raw["console"].get("timeline_event_retention_days", 7)))
        NotificationStateStore(notification_db)
        with closing(sqlite3.connect(notification_db)) as conn, conn:
            conn.execute("UPDATE notification_state SET last_error=NULL WHERE last_error IS NOT NULL")
        latest_copied = _copy_latest_previews(source_data, stage_data, raw["nodes"])
        PreviewHistoryStore(preview_db)
        history_stats = _sync_preview_history(source_data, stage_data, preview_mode, max_history_per_node, parsed.console)
        runtime_state_updated = _repair_runtime_snapshot(metrics_db, raw, stage)

        backup_store = ConfigBackupStore(stage_data / "config_backups")
        backup_store.create(raw, reason="prod_sync_sanitized_initial", changed_fields=["console", "cores", "nodes"])
        backup_store.create(raw, reason="prod_sync_sanitized_review", changed_fields=["scheduler", "runtime"])
        (stage / MANAGED_MARKER).write_text(json.dumps({"mode": "prod-sync", "created_at": datetime.now().isoformat()}, indent=2) + "\n", encoding="utf-8")

        report = verify_dataset(stage, sandbox_root=target)
        if not report["ok"]:
            raise RuntimeError(f"staged production sync failed verification: {report}")

        backup_dir = Path(temp_dir) / "previous"
        (backup_dir / "data").mkdir(parents=True)
        replaced: list[Path] = []
        installed: list[Path] = []
        try:
            for name in DATASET_PATHS:
                old = target / name
                if old.exists():
                    old.rename(backup_dir / name)
                    replaced.append(name)
            for name in DATASET_PATHS:
                staged = stage / name
                if staged.exists():
                    staged.rename(target / name)
                    installed.append(name)
            final_report = verify_dataset(target)
            if not final_report["ok"]:
                raise RuntimeError(f"installed production sync failed verification: {final_report}")
        except BaseException:
            for name in reversed(installed):
                (target / name).rename(stage / name)
            for name in reversed(replaced):
                (backup_dir / name).rename(target / name)
            raise

    return {
        "source_root": str(source), "target_root": str(target), "preview_mode": preview_mode,
        "cores": final_report["cores"], "nodes": final_report["nodes"], "copied_databases": list(DATABASES),
        "latest_previews_copied": latest_copied, "runtime_snapshot_updated": runtime_state_updated,
        **history_stats, "verification": final_report,
    }
