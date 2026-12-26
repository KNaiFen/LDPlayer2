from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any

from ldplayer2_core.config import RUNTIME_MINIMUMS
from ldplayer2_core.config_recovery import atomic_write_bytes

from .paths import reject_reparse, safe_root, within_directory

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILE_PATH = PROJECT_ROOT / "tests" / "fixtures" / "production_profile.json"
DEFAULT_PROD_ROOT = Path(r"Y:\Game\LDPlyaer2")

PROFILE_SCHEMA_VERSION = 1

_SECRET_FIELD_FRAGMENTS = (
    "password",
    "token",
    "secret",
    "from_email",
    "recipients",
    "smtp",
)

_UNSAFE_TEXT_RE = re.compile(r"(?i)[A-Z]:[/\\]|\\\\|(?<!:)//[^/]|/(?:Users|home|root|private|tmp|mnt|media|Volumes|var|etc)/|@|ldplayer4|itx7940hs")
_PRODUCTION_NODE_RE = re.compile(r"(?i)\bcore[_ -]?\d+\s*:\s*\d+\b")
LOCAL_CORS_ORIGINS = ("http://127.0.0.1:5173", "http://localhost:5173")


def synthetic_binary_hash(seed_key: str) -> str:
    """Derive a deterministic 64-bit binary pHash string from a symbolic hash key."""
    digest = hashlib.sha256(f"ldplayer2-synthetic-hash:{seed_key}".encode("utf-8")).digest()
    bits = "".join(f"{byte:08b}" for byte in digest[:8])
    return bits[:64]


def _copy_sqlite_readonly(src: Path, dst_dir: Path, *, target_name: str | None = None) -> Path:
    dst = dst_dir / (target_name or src.name)
    reject_reparse(src)
    last_error: Exception | None = None
    for _attempt in range(3):
        for suffix in ("-wal", "-shm"):
            Path(str(dst) + suffix).unlink(missing_ok=True)
        try:
            shutil.copyfile(src, dst)
            for suffix in ("-wal", "-shm"):
                companion = Path(str(src) + suffix)
                try:
                    reject_reparse(companion)
                    shutil.copyfile(companion, Path(str(dst) + suffix))
                except FileNotFoundError:
                    pass
            conn = sqlite3.connect(dst.as_uri() + "?mode=ro", uri=True)
            try:
                if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError(f"quick_check failed for {src.name}")
            finally:
                conn.close()
            return dst
        except (OSError, sqlite3.DatabaseError) as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _scalar_fields(raw: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    fields = {name: raw[name] for name in names if name in raw}
    if any(value is not None and type(value) not in (str, int, bool) for value in fields.values()):
        raise ValueError("production profile contains an invalid scalar field")
    return fields


def _whitelist_scheduler(raw: dict[str, Any]) -> dict[str, Any]:
    mode_values = raw.get("modes") or []
    modes: list[dict[str, Any]] = []
    if isinstance(mode_values, dict):
        mode_values = [dict(value, id=value.get("id") or key) for key, value in mode_values.items()]
    for mode in mode_values if isinstance(mode_values, list) else []:
        if not isinstance(mode, dict):
            continue
        selected = _scalar_fields(mode, ("id", "name", "repeat_last_cycle"))
        sequence = []
        for step in mode.get("sequence") or []:
            if not isinstance(step, dict):
                continue
            clean = _scalar_fields(step, ("cycle", "priority", "require_success", "death_minutes"))
            tasks = []
            for task in step.get("active_tasks") or []:
                if not isinstance(task, dict):
                    continue
                task_clean = _scalar_fields(task, ("id", "name", "enabled", "start_after_seconds"))
                task_clean["steps"] = []
                for sub in task["steps"]:
                    step_fields = {
                        "launch_app": ("package_name", "activity"),
                        "tap": ("x", "y", "target"),
                        "wait": ("seconds",),
                    }[sub["type"]]
                    task_clean["steps"].append(_scalar_fields(sub, ("type", *step_fields)))
                tasks.append(task_clean)
            clean["active_tasks"] = tasks
            sequence.append(clean)
        selected["sequence"] = sequence
        modes.append(selected)
    plans = []
    for plan in raw.get("plans") or []:
        if not isinstance(plan, dict):
            continue
        plans.append({
            **_scalar_fields(plan, ("id", "name")),
            "schedule": [
                _scalar_fields({**entry, "mode_id": entry.get("mode_id", entry.get("mode"))}, ("start", "end", "mode_id"))
                for entry in plan.get("schedule", []) if isinstance(entry, dict)
            ],
        })
    return {**_scalar_fields(raw, ("schema_version",)), "modes": modes, "plans": plans}


def _whitelist_detection(raw: dict[str, Any]) -> dict[str, Any]:
    regions = {
        str(key): [int(v) for v in value]
        for key, value in (raw.get("regions") or {}).items()
        if isinstance(value, (list, tuple)) and len(value) == 4 and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
    }
    rules = []
    for rule in raw.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        conditions = []
        for condition in rule.get("conditions") or []:
            clean = _scalar_fields(condition, ("type", "region", "min_distance", "max_distance"))
            if condition["type"] == "hash_match":
                clean.update(_scalar_fields(condition, ("image",)))
                hashes = condition["hashes"]
                if isinstance(hashes, str):
                    hashes = [hashes]
                if not isinstance(hashes, list) or any(not isinstance(item, str) for item in hashes):
                    raise ValueError("production profile hash references must be strings")
                clean["hashes"] = hashes
            conditions.append(clean)
        action = rule.get("action")
        if isinstance(action, str):
            action = {"type": action}
        rules.append({
            **_scalar_fields(rule, ("id", "enabled", "stop_on_match")),
            "conditions": conditions,
            "action": _scalar_fields(action, ("type", *{"click": ("target",), "warn": ("amount",)}.get(action["type"], ()))),
        })
    return {"regions": regions, "rules": rules}


def _whitelist_runtime(raw: dict[str, Any]) -> dict[str, int]:
    return {key: int(raw[key]) for key in RUNTIME_MINIMUMS if isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool)}


def _normalize_weights(counts: Counter[str] | dict[str, int]) -> dict[str, float]:
    filtered = {str(k): int(v) for k, v in counts.items() if k is not None and int(v) > 0}
    total = sum(filtered.values())
    if total <= 0:
        return {}
    return {k: round(v / total, 6) for k, v in sorted(filtered.items(), key=lambda item: (-item[1], item[0]))}


def _safe_float(value: Any, default: float = 0.0, digits: int = 4) -> float:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _sanitize_console(raw_console: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = (
        "poll_interval_seconds",
        "screenshot_cache_seconds",
        "preview_jpeg_quality",
        "preview_large_max_edge",
        "preview_thumbnail_max_edge",
        "preview_thumbnail_jpeg_quality",
        "preview_live_max_edge",
        "preview_live_jpeg_quality",
        "preview_compression_mode",
        "preview_active_interval_seconds",
        "preview_inactive_interval_seconds",
        "preview_request_spacing_seconds",
        "preview_history_limit",
        "preview_event_retention_days",
        "timeline_event_retention_days",
        "script_trace_abnormal_enabled",
        "script_trace_abnormal_retention_days",
        "script_trace_abnormal_max_mb",
        "script_trace_completed_enabled",
        "script_trace_completed_retention_days",
        "script_trace_completed_max_mb",
        "auto_restart_debounce_seconds",
    )
    sanitized = _scalar_fields(raw_console, allowed_keys)
    sanitized["metrics_db"] = "data/ldplayer2_metrics.sqlite3"
    sanitized["frontend_dist"] = "frontend/dist"
    sanitized["cors_origins"] = list(LOCAL_CORS_ORIGINS)
    sanitized["backend_auto_restart_enabled"] = False
    sanitized["core_auto_restart_enabled"] = False
    sanitized["task_center_auto_run_on_backend_startup"] = False
    return sanitized


def _sanitize_cores(raw_cores: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for index, core in enumerate(raw_cores, start=1):
        core_id = str(core.get("id") or f"Core_{index}")
        sanitized.append(
            {
                "id": core_id,
                "name": f"核心主机 {index}",
                "global_settings": {
                    key: int((core.get("global_settings") or {}).get(key, default))
                    for key, default in (("fps", 24), ("audio", 1), ("fastplay", 1), ("cleanmode", 1))
                },
                "cpu_affinity_enabled": bool(core.get("cpu_affinity_enabled", False)),
            }
        )
    return sanitized


def _sanitize_nodes(raw_nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for order, node in enumerate(raw_nodes, start=1):
        core_id = str(node.get("core_id") or "Core_1")
        node_id = _safe_int(node.get("node_id", node.get("id")), order)
        plan_id = node.get("plan_id")
        sanitized.append(
            {
                "core_id": core_id,
                "node_id": node_id,
                "name": f"模拟节点 {order:02d}",
                "plan_id": str(plan_id) if plan_id is not None else None,
                "automation_enabled": bool(node.get("automation_enabled", True)),
                "has_runtime_windows": bool(node.get("runtime_windows")),
            }
        )
    return sanitized


def _extract_metrics_stats(db_path: Path, tmp_dir: Path, *, lookback_days: int = 30) -> dict[str, Any]:
    if not db_path.is_file():
        return {}
    local_copy = _copy_sqlite_readonly(db_path, tmp_dir)
    conn = sqlite3.connect(local_copy.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        max_day_row = conn.execute("SELECT MAX(day) AS max_day, MIN(day) AS min_day, COUNT(*) AS total FROM daily_node_metrics").fetchone()
        max_day_text = str(max_day_row["max_day"]) if max_day_row and max_day_row["max_day"] else None
        cutoff_day = "1970-01-01"
        if max_day_text:
            try:
                cutoff_day = (datetime.strptime(max_day_text, "%Y-%m-%d").date() - timedelta(days=lookback_days)).isoformat()
            except ValueError:
                cutoff_day = "1970-01-01"

        daily_agg = conn.execute(
            """
            SELECT
                COUNT(*) AS rows,
                COUNT(DISTINCT day) AS days,
                AVG(run_seconds) AS avg_run_seconds,
                MIN(run_seconds) AS min_run_seconds,
                MAX(run_seconds) AS max_run_seconds,
                AVG(launch_count) AS avg_launch_count,
                AVG(quit_count) AS avg_quit_count,
                AVG(reboot_count) AS avg_reboot_count,
                AVG(screenshot_count) AS avg_screenshot_count,
                AVG(success_count) AS avg_success_count,
                AVG(timeout_count) AS avg_timeout_count
            FROM daily_node_metrics
            WHERE day >= ?
            """,
            (cutoff_day,),
        ).fetchone()

        outcome_rows = conn.execute(
            """
            SELECT COALESCE(last_outcome, 'none') AS outcome, COUNT(*) AS cnt
            FROM daily_node_metrics
            WHERE day >= ?
            GROUP BY COALESCE(last_outcome, 'none')
            """,
            (cutoff_day,),
        ).fetchall()
        outcome_weights = _normalize_weights({str(r["outcome"]): int(r["cnt"]) for r in outcome_rows})

        runtime_rows = conn.execute(
            """
            SELECT
                plan_id,
                plan_name,
                mode_id,
                cycle,
                priority,
                require_success,
                death_minutes,
                COUNT(*) AS row_count,
                SUM(success_count) AS total_success,
                SUM(success_run_seconds) AS total_success_seconds,
                SUM(timeout_count) AS total_timeout,
                SUM(error_count) AS total_error
            FROM runtime_mode_metrics
            WHERE day >= ?
            GROUP BY plan_id, plan_name, mode_id, cycle, priority, require_success, death_minutes
            ORDER BY plan_id, mode_id, cycle, plan_name, priority, require_success, death_minutes
            """,
            (cutoff_day,),
        ).fetchall()

        runtime_profiles: list[dict[str, Any]] = []
        for row in runtime_rows:
            total_success = _safe_int(row["total_success"])
            total_timeout = _safe_int(row["total_timeout"])
            total_error = _safe_int(row["total_error"])
            total_attempts = total_success + total_timeout + total_error
            avg_success_seconds = (
                round(_safe_int(row["total_success_seconds"]) / total_success, 1)
                if total_success > 0
                else 0.0
            )
            runtime_profiles.append(
                {
                    "plan_id": str(row["plan_id"]),
                    "plan_name": str(row["plan_name"]),
                    "mode_id": str(row["mode_id"]),
                    "cycle": _safe_int(row["cycle"], 1),
                    "priority": str(row["priority"]),
                    "require_success": bool(row["require_success"]),
                    "death_minutes": _safe_int(row["death_minutes"], 30),
                    "avg_daily_attempts_per_active_node": _safe_float(
                        total_attempts / max(1, _safe_int(row["row_count"])), 1.0, 3
                    ),
                    "success_rate": _safe_float(total_success / total_attempts, 0.0) if total_attempts else 0.0,
                    "timeout_rate": _safe_float(total_timeout / total_attempts, 0.0) if total_attempts else 0.0,
                    "error_rate": _safe_float(total_error / total_attempts, 0.0) if total_attempts else 0.0,
                    "avg_success_run_seconds": avg_success_seconds,
                }
            )

        det_result_rows = conn.execute(
            "SELECT result, COUNT(*) AS cnt FROM node_detection_events GROUP BY result"
        ).fetchall()
        det_rule_rows = conn.execute(
            """
            SELECT result, matched_rule_id, matched_action, COUNT(*) AS cnt
            FROM node_detection_events
            WHERE matched_rule_id IS NOT NULL
            GROUP BY result, matched_rule_id, matched_action
            ORDER BY cnt DESC, result, matched_rule_id, matched_action
            """
        ).fetchall()

        return {
            "lookback_days": lookback_days,
            "observed_total_daily_rows": _safe_int(max_day_row["total"]) if max_day_row else 0,
            "daily_node_metrics": {
                "avg_run_seconds": _safe_float(daily_agg["avg_run_seconds"], 12000.0, 1),
                "min_run_seconds": _safe_int(daily_agg["min_run_seconds"], 0),
                "max_run_seconds": _safe_int(daily_agg["max_run_seconds"], 45000),
                "avg_launch_count": _safe_float(daily_agg["avg_launch_count"], 8.0, 2),
                "avg_quit_count": _safe_float(daily_agg["avg_quit_count"], 7.5, 2),
                "avg_reboot_count": _safe_float(daily_agg["avg_reboot_count"], 1.8, 2),
                "avg_screenshot_count": _safe_float(daily_agg["avg_screenshot_count"], 100.0, 2),
                "avg_success_count": _safe_float(daily_agg["avg_success_count"], 3.5, 2),
                "avg_timeout_count": _safe_float(daily_agg["avg_timeout_count"], 0.5, 2),
                "last_outcome_weights": outcome_weights,
            },
            "runtime_mode_profiles": runtime_profiles,
            "detection_result_weights": _normalize_weights(
                {str(r["result"]): int(r["cnt"]) for r in det_result_rows}
            ),
            "detection_rule_breakdown": [
                {
                    "result": str(r["result"]),
                    "matched_rule_id": str(r["matched_rule_id"]),
                    "matched_action": str(r["matched_action"]) if r["matched_action"] is not None else None,
                    "count": _safe_int(r["cnt"]),
                }
                for r in det_rule_rows
            ],
        }
    finally:
        conn.close()


def _extract_operational_event_stats(db_path: Path, tmp_dir: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {}
    local_copy = _copy_sqlite_readonly(db_path, tmp_dir)
    conn = sqlite3.connect(local_copy.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        total = _safe_int(conn.execute("SELECT COUNT(*) FROM operational_events").fetchone()[0])
        cat_rows = conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM operational_events GROUP BY category"
        ).fetchall()
        sev_rows = conn.execute(
            "SELECT severity, COUNT(*) AS cnt FROM operational_events GROUP BY severity"
        ).fetchall()
        act_rows = conn.execute(
            "SELECT category, action, severity, COUNT(*) AS cnt FROM operational_events GROUP BY category, action, severity ORDER BY cnt DESC, category, action, severity"
        ).fetchall()
        return {
            "observed_total_rows": total,
            "category_weights": _normalize_weights({str(r["category"]): int(r["cnt"]) for r in cat_rows}),
            "severity_weights": _normalize_weights({str(r["severity"]): int(r["cnt"]) for r in sev_rows}),
            "action_breakdown": [
                {
                    "category": str(r["category"]),
                    "action": str(r["action"]),
                    "severity": str(r["severity"]),
                    "weight": round(_safe_int(r["cnt"]) / max(1, total), 6),
                }
                for r in act_rows
            ],
        }
    finally:
        conn.close()


def _extract_preview_stats(db_path: Path, tmp_dir: Path) -> dict[str, Any]:
    if not db_path.is_file():
        return {}
    local_copy = _copy_sqlite_readonly(db_path, tmp_dir)
    conn = sqlite3.connect(local_copy.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM (SELECT DISTINCT core_id, node_id FROM preview_history)) AS node_count,
                COUNT(*) AS total_rows,
                SUM(CASE WHEN event_preview = 1 THEN 1 ELSE 0 END) AS event_rows,
                AVG(size) AS avg_size
            FROM preview_history
            """
        ).fetchone()
        total = _safe_int(row["total_rows"]) if row else 0
        event_rows = _safe_int(row["event_rows"]) if row else 0
        node_count = max(1, _safe_int(row["node_count"], 1)) if row else 1
        return {
            "observed_nodes": node_count,
            "observed_total_rows": total,
            "avg_rows_per_node": round(total / node_count, 1) if total else 0.0,
            "event_preview_ratio": round(event_rows / total, 4) if total else 0.12,
            "avg_jpeg_bytes": _safe_int(row["avg_size"], 115000) if row else 115000,
            "image_width": 1280,
            "image_height": 720,
            "thumbnail_max_edge": 142,
        }
    finally:
        conn.close()


def assert_profile_sanitized(profile: dict[str, Any]) -> None:
    """Fail-closed audit ensuring no credentials, emails, or real host paths leak into the fixture."""
    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                _walk(key)
                if any(part in key.casefold() for part in _SECRET_FIELD_FRAGMENTS) and item not in (None, "", [], {}):
                    raise ValueError("production profile contains a non-empty secret field")
                _walk(item)
        elif isinstance(value, list):
            for item in value:
                _walk(item)
        elif isinstance(value, str) and value not in LOCAL_CORS_ORIGINS and (
            _UNSAFE_TEXT_RE.search(value) or _PRODUCTION_NODE_RE.search(value)
        ):
            raise ValueError("production profile contains a path, email address or production identifier")

    _walk(profile)


def extract_production_profile(
    prod_root: str | Path = DEFAULT_PROD_ROOT,
    *,
    output_path: str | Path | None = None,
    lookback_days: int = 30,
) -> dict[str, Any]:
    """Read-only extraction of sanitized topology and statistical distributions from a live prod root."""
    source_root = safe_root(prod_root)
    config_path = source_root / "config.json"
    reject_reparse(config_path)
    if not config_path.is_file():
        raise FileNotFoundError(f"production config not found: {config_path}")
    target = Path(output_path).resolve() if output_path is not None else None
    if target is not None and within_directory(target, source_root):
        raise ValueError("profile output must be outside the production directory")
    reject_reparse(source_root / "data")

    raw_config = json.loads(config_path.read_text(encoding="utf-8"))
    raw_hash_list = raw_config.get("hash_list") or {}
    sanitized_hashes = {str(key): synthetic_binary_hash(str(key)) for key in sorted(raw_hash_list.keys())}

    with tempfile.TemporaryDirectory(prefix="ldp-profile-extract-") as tmp:
        tmp_dir = Path(tmp)
        metrics_stats = _extract_metrics_stats(
            source_root / "data" / "ldplayer2_metrics.sqlite3",
            tmp_dir,
            lookback_days=lookback_days,
        )
        operational_stats = _extract_operational_event_stats(
            source_root / "data" / "ldplayer2_operational_events.sqlite3",
            tmp_dir,
        )
        preview_stats = _extract_preview_stats(
            source_root / "data" / "ldplayer2_preview_history.sqlite3",
            tmp_dir,
        )

    profile: dict[str, Any] = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "source_description": "Sanitized topology and statistical profile extracted from production LDPlayer2 deployment",
        "console": _sanitize_console(raw_config.get("console") or {}),
        "runtime": _whitelist_runtime(raw_config.get("runtime") or {}),
        "cores": _sanitize_cores(raw_config.get("cores") or []),
        "nodes": _sanitize_nodes(raw_config.get("nodes") or []),
        "scheduler": _whitelist_scheduler(raw_config.get("scheduler") or {}),
        "click_targets": {
            str(key): [int(value[0]), int(value[1])]
            for key, value in (raw_config.get("click_targets") or {"tili_gift": [770, 650]}).items()
            if isinstance(value, (list, tuple)) and len(value) == 2 and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        },
        "hash_list": sanitized_hashes,
        "screenshot_detection": _whitelist_detection(raw_config.get("screenshot_detection") or {"regions": {}, "rules": []}),
        "metrics_stats": metrics_stats,
        "operational_event_stats": operational_stats,
        "preview_stats": preview_stats,
    }

    assert_profile_sanitized(profile)

    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, (json.dumps(profile, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    return profile


def load_production_profile(path: str | Path = DEFAULT_PROFILE_PATH) -> dict[str, Any]:
    profile_path = Path(path)
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    if not isinstance(profile, dict):
        raise ValueError(f"invalid production profile at {profile_path}")
    assert_profile_sanitized(profile)
    return profile
