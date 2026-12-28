from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterable
from uuid import uuid4

from .identity import validate_core_id
from .sqlite_helpers import SQLiteAccess


_SAFE_REASON = re.compile(r"^.{1,64}$", re.DOTALL)
_SAFE_SNAPSHOT = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
_CATEGORIES = {"abnormal", "completed"}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def _local_time(value: datetime) -> datetime:
    return value.astimezone() if value.tzinfo is not None else value.astimezone()


def _epoch(value: Any) -> float | None:
    parsed = _parse_time(value)
    return parsed.timestamp() if parsed is not None else None


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone()


def parse_timestamp_epoch(value: Any) -> float | None:
    if type(value) not in (str, int, float):
        return None
    if isinstance(value, str):
        value = value.strip()
    try:
        try:
            epoch = float(value)
        except ValueError:
            epoch = datetime.fromisoformat(value).timestamp()
        else:
            if not math.isfinite(epoch):
                return None
            if abs(epoch) > 1e12:
                epoch /= 1000.0
        datetime.fromtimestamp(epoch).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    return epoch


def trace_epoch_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat()


def _trace_entries(lines: Iterable[str]) -> Iterable[tuple[int, dict[str, Any]]]:
    for idx, raw in enumerate(lines):
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict):
            yield idx, item


def summarize_lines_time_range(lines: Iterable[str]) -> tuple[float, float] | None:
    epochs = [ts for _, item in _trace_entries(lines) if (ts := parse_timestamp_epoch(item.get("ts"))) is not None]
    return (min(epochs), max(epochs)) if epochs else None


_TRACE_CATEGORIES = {
    "input": {"click", "swipe"}, "color": {"color"}, "wait": {"wait"},
    "guard": {"guard"}, "meta": {"run", "task", "wait_phase", "hud", "toast"},
}
_TRACE_LABELS = {"click": "点击", "swipe": "滑动", "color": "识色", "wait": "等待",
                 "guard": "兜底", "hud": "HUD", "toast": "提示", "run": "运行",
                 "task": "任务", "wait_phase": "阶段"}


def _split_trace_kinds(value: str) -> list[str]:
    return [part for raw in value.split(",") if (part := raw.strip())]


def _trace_search_text(entry: dict[str, Any], kinds: list[str]) -> str:
    parts = [str(entry[key]) for key in ("t", "seq", "task", "k", "ev", "trigger", "status",
             "reason", "text", "src", "file", "line", "dir", "id", "name", "tag", "detail")
             if entry.get(key) is not None]
    parts.extend(f"#{entry[key]}" for key in ("seq", "id") if entry.get(key) is not None)
    parts.append("/".join(_TRACE_LABELS.get(kind, kind) for kind in kinds))
    if "color" in kinds and type(entry.get("hit")) is bool:
        parts.append("HIT" if entry["hit"] else "MISS")
    if entry.get("file") is not None and entry.get("line") is not None:
        parts.append(f"{entry['file']}:{entry['line']}")
    if entry.get("x") is not None and entry.get("y") is not None:
        parts.extend((f"({entry['x']},{entry['y']})", f"({entry['x']}, {entry['y']})"))
    return " ".join(parts).casefold()


def parse_trace_cursor(cursor: str | None, seq: int | None = None) -> tuple[str, int] | None:
    if cursor is None:
        return ("seq", seq) if seq is not None else None
    match = re.fullmatch(r"(seq|idx):(-?[0-9]+)", cursor)
    if not match:
        raise ValueError("游标格式无效")
    return match.group(1), int(match.group(2))


def query_trace_page(lines: Iterable[str], *, task: str | None = None, kind: str | None = None,
                     q: str | None = None, order: str = "desc", limit: int = 500,
                     before_seq: int | None = None, after_seq: int | None = None,
                     before_cursor: str | None = None, after_cursor: str | None = None,
                     anchor_epoch: float | None = None) -> dict[str, Any]:
    before = parse_trace_cursor(before_cursor, before_seq)
    after = parse_trace_cursor(after_cursor, after_seq)
    if before is not None and after is not None:
        raise ValueError("before 与 after 不能同时使用")

    wanted_task = task.strip() if task is not None else None
    wanted_kinds = _split_trace_kinds(kind) if kind is not None else None
    needle = (q or "").strip().casefold()
    counts = {"all": 0, **dict.fromkeys(_TRACE_CATEGORIES, 0)}
    tasks: dict[str, None] = {}
    epochs: list[float] = []
    filtered: list[tuple[int, dict[str, Any], float | None]] = []
    for idx, item in _trace_entries(lines):
        value = str(item.get("task") or "").strip()
        kinds = _split_trace_kinds(str(item.get("k", "")))
        epoch = parse_timestamp_epoch(item.get("ts"))
        if epoch is not None:
            epochs.append(epoch)
        if value:
            tasks.pop(value, None)
            tasks[value] = None
        counts["all"] += 1
        for name, allowed in _TRACE_CATEGORIES.items():
            if not allowed.isdisjoint(kinds):
                counts[name] += 1
        if ((wanted_task is None or value == wanted_task)
                and (wanted_kinds is None or not set(kinds).isdisjoint(wanted_kinds))
                and (not needle or needle in _trace_search_text(item, kinds))):
            filtered.append((idx, item, epoch))

    total = len(filtered)
    start, end = max(0, total - limit), total
    anchor = None
    if cursor := before or after:
        cursor_kind, number = cursor
        eligible = []
        for pos, (idx, item, _) in enumerate(filtered):
            value = idx if cursor_kind == "idx" else item.get("seq")
            if type(value) is int and (value < number if before else value > number):
                eligible.append(pos)
        positions = eligible[-limit:] if before else eligible[:limit]
        start = positions[0] if positions else (0 if before else total)
        end = positions[-1] + 1 if positions else start
        window = [filtered[pos] for pos in positions]
    else:
        if anchor_epoch is not None:
            anchor = {"target_ts": trace_epoch_iso(anchor_epoch), "matched": False, "match_mode": "out_of_range",
                      "matched_seq": None, "matched_index": None, "matched_ts": None, "delta_sec": None}
            timed = ((pos, stamp) for pos, (_, _, stamp) in enumerate(filtered) if stamp is not None)
            nearest = min(timed, key=lambda pair: (not 0 <= anchor_epoch - pair[1] <= 5,
                                                   abs(pair[1] - anchor_epoch), -pair[0]), default=None)
            if nearest is not None:
                pos, stamp = nearest
                delta = round(stamp - anchor_epoch, 1)
                if abs(delta) <= 300:
                    end = min(total, pos + 1 + min(25, limit // 10))
                    start = max(0, end - limit)
                    seq = filtered[pos][1].get("seq")
                    anchor.update(matched=True, match_mode="exact" if abs(delta) <= 15 else "nearby",
                                  matched_seq=seq if type(seq) is int else None,
                                  matched_index=end - pos - 1 if order == "desc" else pos - start,
                                  matched_ts=trace_epoch_iso(stamp), delta_sec=delta)
                else:
                    anchor["delta_sec"] = delta
        window = filtered[start:end]

    seqs = [item.get("seq") for _, item, _ in filtered]
    # Positional cursors keep mixed and reset sequences traversable without gaps.
    use_seq = all(type(seq) is int for seq in seqs) and all(a < b for a, b in zip(seqs, seqs[1:]))
    first_seq = last_seq = first_cursor = last_cursor = None
    if window:
        first_idx, first_item, _ = window[0]
        last_idx, last_item, _ = window[-1]
        if use_seq:
            first_seq, last_seq = first_item["seq"], last_item["seq"]
            first_cursor, last_cursor = f"seq:{first_seq}", f"seq:{last_seq}"
        else:
            first_cursor, last_cursor = f"idx:{first_idx}", f"idx:{last_idx}"
    entries = [item for _, item, _ in window]
    if order == "desc":
        entries.reverse()
    return {
        "entries": entries,
        "page": {"order": order, "limit": limit, "has_more": start > 0, "has_newer": end < total,
                 "newer_count": total - end,
                 "next_before_seq": first_seq if start > 0 else None,
                 "next_before_cursor": first_cursor if start > 0 else None,
                 "next_after_seq": last_seq if end < total else None,
                 "next_after_cursor": last_cursor if end < total else None},
        "stats": {"valid_lines": counts["all"], "filtered_total": total, "returned_lines": len(entries),
                  "first_ts": trace_epoch_iso(min(epochs)) if epochs else None,
                  "last_ts": trace_epoch_iso(max(epochs)) if epochs else None,
                  "tasks": list(reversed(tasks)), "category_counts": counts},
        "anchor": anchor,
    }


def parse_trace_lines(lines: Iterable[str], task: str | None = None, kind: str | None = None,
                      tail_lines: int = 200) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for raw in lines:
        if not str(raw).strip():
            continue
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        if task is not None and item.get("task") != task:
            continue
        kinds = {part.strip() for part in str(item.get("k", "")).split(",") if part.strip()}
        if kind is not None and not kinds.intersection(part.strip() for part in kind.split(",") if part.strip()):
            continue
        entries.append(item)
    return entries[-max(1, int(tail_lines)):]


def format_trace_text(header_info: dict[str, Any], entries: Iterable[dict[str, Any]]) -> str:
    core, node = header_info.get("core_id", "?"), header_info.get("node_id", "?")
    details = [f"source={header_info.get('source', 'unknown')}"]
    details.extend(
        f"{key}={value}"
        for key, value in header_info.items()
        if key not in {"core_id", "node_id", "source"} and value is not None
    )
    lines = [f"# {core}:{node} | " + " | ".join(details)]
    for entry in entries:
        stamp = str(entry.get("t") or "")
        if not stamp and entry.get("ts") is not None:
            raw_ts = entry["ts"]
            if isinstance(raw_ts, (int, float)):
                stamp = datetime.fromtimestamp(raw_ts).astimezone().strftime("%H:%M:%S")
            else:
                text_ts = str(raw_ts)
                stamp = text_ts[11:19] if len(text_ts) >= 19 else text_ts
        seq = entry.get("seq")
        seq_prefix = f"#{seq}" if seq is not None else ""
        task, kind = str(entry.get("task") or ""), str(entry.get("k") or "")
        head = " ".join(part for part in (stamp, seq_prefix, f"[{task}]" if task else "", kind) if part)
        parts = [head]
        if kind == "click":
            parts.append(f"({entry.get('x')},{entry.get('y')})")
            if entry.get("src"):
                parts.append(str(entry["src"]))
        elif kind == "swipe":
            parts.append(f"{entry.get('dir', '')} ({entry.get('x')},{entry.get('y')}) dist={entry.get('dist')}")
            if entry.get("dur") is not None:
                parts.append(f"{entry['dur']}ms")
        elif kind == "color":
            cid = entry.get("id")
            cname = str(entry.get("name") or "")
            hit = entry.get("hit")
            status = "HIT" if hit is True else "MISS" if hit is False else "?"
            parts.append(f"#{cid} {cname} {status}".strip())
            if hit is True and entry.get("x") is not None and entry.get("y") is not None:
                parts.append(f"@({entry['x']},{entry['y']})")
            if entry.get("cost") is not None:
                parts.append(f"{entry['cost']}ms")
            if entry.get("n") and int(entry["n"]) > 1:
                dur_part = f", {entry['dur']}ms" if entry.get("dur") is not None else ""
                parts.append(f"(x{entry['n']}{dur_part})")
        elif kind == "wait":
            if entry.get("ms") is not None:
                parts.append(f"req={entry['ms']}ms")
            if entry.get("act") is not None:
                parts.append(f"act={entry['act']}ms")
            if entry.get("n") and int(entry["n"]) > 1:
                parts.append(f"(x{entry['n']})")
        elif kind == "guard":
            tag = str(entry.get("tag") or "")
            detail = str(entry.get("detail") or "")
            parts.append(f"{tag}: {detail}" if detail else tag)
        elif kind in {"hud", "toast"}:
            if entry.get("text") is not None:
                parts.append(str(entry["text"]))
            if entry.get("n") and int(entry["n"]) > 1:
                parts.append(f"(x{entry['n']})")
        elif kind in {"run", "task", "wait_phase"}:
            if entry.get("ev") is not None:
                parts.append(str(entry["ev"]))
            for extra_key in ("trigger", "status", "reason", "dur"):
                if entry.get(extra_key) is not None:
                    parts.append(f"{extra_key}={entry[extra_key]}")
        else:
            parts.extend(
                f"{key}={value}"
                for key, value in entry.items()
                if key not in {"seq", "ts", "t", "dt", "task", "k"} and value is not None
            )
        lines.append(" ".join(part for part in parts if part))
    return "\n".join(lines) + "\n"


PUBLIC_SNAPSHOT_KEYS = (
    "snapshot_id",
    "core_id",
    "node_id",
    "category",
    "reason",
    "rule_id",
    "screenshot_name",
    "captured_at",
    "line_count",
    "size_bytes",
    "truncated",
)


def public_snapshot_meta(item: dict[str, Any] | sqlite3.Row | None) -> dict[str, Any] | None:
    if item is None:
        return None
    mapping = dict(item)
    return {
        "snapshot_id": mapping.get("snapshot_id"),
        "core_id": mapping.get("core_id"),
        "node_id": int(mapping["node_id"]) if mapping.get("node_id") is not None else None,
        "category": mapping.get("category"),
        "reason": mapping.get("reason"),
        "rule_id": mapping.get("rule_id"),
        "screenshot_name": mapping.get("screenshot_name"),
        "captured_at": mapping.get("captured_at"),
        "line_count": int(mapping.get("line_count") or 0),
        "size_bytes": int(mapping.get("size_bytes") or 0),
        "truncated": bool(mapping.get("truncated")),
    }


class ScriptTraceStore:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        root = Path(data_dir or "data")
        if not root.is_absolute():
            root = Path(__file__).resolve().parents[1] / root
        self.data_dir = root.resolve()
        self.root = self.data_dir / "script_traces"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "ldplayer2_script_traces.sqlite3"
        self._lock = threading.RLock()
        self._sqlite = SQLiteAccess(self.db_path, label="script_traces")
        self._init_schema()

    def _init_schema(self) -> None:
        def init(conn: sqlite3.Connection) -> None:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS script_trace_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    core_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    rule_id TEXT,
                    screenshot_name TEXT,
                    captured_at TEXT NOT NULL,
                    captured_at_ts REAL NOT NULL DEFAULT 0,
                    line_count INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    truncated INTEGER NOT NULL,
                    filename TEXT NOT NULL
                )
            """)
            try:
                conn.execute("ALTER TABLE script_trace_snapshots ADD COLUMN captured_at_ts REAL NOT NULL DEFAULT 0")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("UPDATE script_trace_snapshots SET captured_at_ts=unixepoch(captured_at) WHERE captured_at_ts=0")
            except sqlite3.OperationalError:
                pass
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_node_time ON script_trace_snapshots(core_id,node_id,captured_at_ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_category_time ON script_trace_snapshots(category,captured_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_screenshot ON script_trace_snapshots(core_id,node_id,screenshot_name)")
        self._sqlite.run(init, action="init", write=True)

    @staticmethod
    def _validate_ids(core_id: str, node_id: int, snapshot_id: str | None = None) -> tuple[str, int, str | None]:
        safe_core = validate_core_id(str(core_id))
        if type(node_id) is not int or node_id < 0:
            raise ValueError("node_id 必须为非负整数")
        if snapshot_id is not None and not _SAFE_SNAPSHOT.fullmatch(str(snapshot_id)):
            raise ValueError("snapshot_id 无效")
        return safe_core, node_id, snapshot_id

    def _path(self, core_id: str, node_id: int, filename: str) -> Path:
        directory = self.root / core_id / str(node_id)
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink() or not directory.resolve().is_relative_to(self.root):
            raise ValueError("script trace path is unsafe")
        path = directory / filename
        if path.resolve().parent != directory.resolve():
            raise ValueError("script trace filename is unsafe")
        return path

    def save_snapshot(self, *, core_id: str, node_id: int, category: str, reason: str,
                      lines: Iterable[str], captured_at: datetime | None = None,
                      rule_id: str | None = None, screenshot_name: str | None = None,
                      truncated: bool = False, retention_days: int | None = None,
                      max_mb: int | None = None, snapshot_id: str | None = None) -> str:
        core_id, node_id, snapshot_id = self._validate_ids(core_id, node_id, snapshot_id)
        if category not in _CATEGORIES:
            raise ValueError("category must be abnormal or completed")
        reason = str(reason)
        if not _SAFE_REASON.fullmatch(reason):
            raise ValueError("reason 长度必须为 1–64 字符")
        captured = _local_time(captured_at or datetime.now().astimezone())
        captured_text = captured.isoformat()
        snapshot_id = snapshot_id or uuid4().hex
        raw_lines = [str(line).rstrip("\r\n") for line in lines]
        safe_reason = re.sub(r"[^A-Za-z0-9._-]+", "_", reason)[:48]
        filename = f"{captured.strftime('%Y%m%dT%H%M%S%f')}-{category}-{safe_reason}-{snapshot_id[:10]}.trace.jsonl"
        path = self._path(core_id, node_id, filename)
        meta = {"_meta": True, "version": 1, "snapshot_id": snapshot_id, "core_id": core_id,
                "node_id": node_id, "category": category, "reason": reason, "rule_id": rule_id,
                "screenshot_name": screenshot_name, "captured_at": captured_text,
                "line_count": len(raw_lines), "size_bytes": 0, "truncated": bool(truncated)}
        body = ("\n".join(raw_lines) + ("\n" if raw_lines else "")).encode("utf-8")
        while True:
            header = (json.dumps(meta, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            size = len(header) + len(body)
            if meta["size_bytes"] == size:
                break
            meta["size_bytes"] = size
        temp = path.with_suffix(path.suffix + ".tmp")
        with self._lock:
            with temp.open("wb") as stream:
                stream.write(header)
                stream.write(body)
            os.replace(temp, path)
            def insert(conn: sqlite3.Connection) -> None:
                conn.execute("INSERT INTO script_trace_snapshots (snapshot_id,core_id,node_id,category,reason,rule_id,screenshot_name,captured_at,captured_at_ts,line_count,size_bytes,truncated,filename) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (snapshot_id, core_id, node_id, category, reason, rule_id, screenshot_name,
                              captured_text, captured.timestamp(), len(raw_lines), size, 1 if truncated else 0, str(path)))
            self._sqlite.run(insert, action="save_snapshot", write=True)
            if retention_days is not None and max_mb is not None:
                self._prune_category(category, int(retention_days), int(max_mb))
        return snapshot_id

    def _rows(self, where: str = "", params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        def read(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            return conn.execute("SELECT * FROM script_trace_snapshots " + where, params).fetchall()
        return self._sqlite.run(read, action="read_snapshots", write=False)

    def get_snapshot(self, core_id: str, node_id: int, snapshot_id: str) -> dict[str, Any] | None:
        core_id, node_id, snapshot_id = self._validate_ids(core_id, node_id, snapshot_id)
        rows = self._rows("WHERE core_id=? AND node_id=? AND snapshot_id=?", (core_id, node_id, snapshot_id))
        if not rows:
            return None
        row = rows[0]
        path = Path(row["filename"])
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(self.root):
                raise FileNotFoundError
            content = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError, FileNotFoundError):
            self._sqlite.run(lambda conn: conn.execute("DELETE FROM script_trace_snapshots WHERE snapshot_id=?", (snapshot_id,)), action="delete_missing_snapshot", write=True)
            return None
        try:
            meta = json.loads(content[0])
        except (IndexError, ValueError):
            return None
        return {"meta": public_snapshot_meta(meta), "lines": content[1:]}

    def list_snapshots(self, *, core_id: str | None = None, node_id: int | None = None,
                       category: str | None = None, reason: str | None = None,
                       since: datetime | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if core_id is not None: clauses.append("core_id=?"); params.append(str(core_id))
        if node_id is not None: clauses.append("node_id=?"); params.append(int(node_id))
        if category is not None: clauses.append("category=?"); params.append(category)
        if reason is not None: clauses.append("reason=?"); params.append(reason)
        if since is not None: clauses.append("captured_at_ts>=?"); params.append(_local_time(since).timestamp())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._rows(f"{where} ORDER BY captured_at_ts DESC, snapshot_id DESC LIMIT ?", tuple(params) + (max(1, int(limit)),))
        return [public_snapshot_meta(row) for row in rows]

    def find_candidate_snapshots_for_anchor(self, core_id: str, node_id: int, target_ts: float,
                                            screenshot_name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        core_id, node_id, _ = self._validate_ids(core_id, node_id)
        cap = max(1, int(limit))
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        if screenshot_name:
            exact_rows = self._rows(
                "WHERE core_id=? AND node_id=? AND screenshot_name=? ORDER BY abs(captured_at_ts-?) ASC LIMIT ?",
                (core_id, node_id, screenshot_name, float(target_ts), cap),
            )
            for row in exact_rows:
                meta = public_snapshot_meta(row)
                if meta and meta["snapshot_id"] not in seen:
                    seen.add(meta["snapshot_id"])
                    results.append(meta)
        if len(results) < cap:
            range_rows = self._rows(
                "WHERE core_id=? AND node_id=? AND captured_at_ts BETWEEN ? AND ? ORDER BY abs(captured_at_ts-?) ASC LIMIT ?",
                (core_id, node_id, float(target_ts) - 120, float(target_ts) + 7200, float(target_ts), cap),
            )
            for row in range_rows:
                meta = public_snapshot_meta(row)
                if meta and meta["snapshot_id"] not in seen:
                    seen.add(meta["snapshot_id"])
                    results.append(meta)
                    if len(results) >= cap:
                        break
        return results

    def _prune_category(self, category: str, retention_days: int, max_mb: int) -> None:
        cutoff = datetime.now().timestamp() - timedelta(days=max(1, retention_days)).total_seconds()
        max_bytes = max(1, max_mb) * 1024 * 1024

        def prune_rows(conn):
            total = conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM script_trace_snapshots WHERE category=?",
                                 (category,)).fetchone()[0]
            rows = conn.execute(
                "SELECT snapshot_id, filename, captured_at_ts, size_bytes FROM script_trace_snapshots "
                "WHERE category=? AND (captured_at_ts < ? OR ?) ORDER BY captured_at_ts, snapshot_id",
                (category, cutoff, total > max_bytes),
            )
            removed = []
            for row in rows:
                if row["captured_at_ts"] >= cutoff and total <= max_bytes:
                    break
                path = Path(row["filename"])
                try:
                    if not path.is_symlink():
                        path.unlink(missing_ok=True)
                except OSError:
                    continue
                removed.append((row["snapshot_id"],))
                total -= row["size_bytes"]
            if removed:
                conn.executemany("DELETE FROM script_trace_snapshots WHERE snapshot_id=?", removed)

        with self._lock:
            self._sqlite.run(prune_rows, action="prune_snapshots", write=True)

    def prune(self, console_settings: Any) -> None:
        for category in _CATEGORIES:
            prefix = "script_trace_abnormal" if category == "abnormal" else "script_trace_completed"
            self._prune_category(category, getattr(console_settings, prefix + "_retention_days"), getattr(console_settings, prefix + "_max_mb"))

    def storage_summary(self, console_settings: Any) -> dict[str, dict[str, Any]]:
        totals = self._sqlite.run(lambda conn: {
            category: (count, size) for category, count, size in conn.execute(
                "SELECT category, COUNT(*), SUM(size_bytes) FROM script_trace_snapshots GROUP BY category"
            )
        }, action="summarize_snapshots", write=False)
        result = {}
        for category in _CATEGORIES:
            prefix = "script_trace_abnormal" if category == "abnormal" else "script_trace_completed"
            count, size = totals.get(category, (0, 0))
            result[category] = {"enabled": bool(getattr(console_settings, prefix + "_enabled", True)),
                               "retention_days": int(getattr(console_settings, prefix + "_retention_days")),
                               "max_mb": int(getattr(console_settings, prefix + "_max_mb")),
                               "count": count, "total_bytes": size}
        return result

    def find_snapshots_for_events(self, requests: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
        requests = list(requests)
        result: dict[str, dict[str, Any] | None] = {str(req["event_id"]): None for req in requests}
        groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for req in requests: groups.setdefault((str(req["core_id"]), int(req["node_id"])), []).append(req)
        public_keys = ("snapshot_id", "core_id", "node_id", "category", "reason", "rule_id", "screenshot_name", "captured_at", "line_count", "size_bytes", "truncated")
        for (core_id, node_id), group in groups.items():
            targets = [_epoch(req.get("captured_at")) for req in group]
            valid = [target for target in targets if target is not None]
            names = sorted({str(req["screenshot_name"]) for req in group if req.get("screenshot_name")})
            range_clause, range_params = ("captured_at_ts BETWEEN ? AND ?", (min(valid)-120, max(valid)+120)) if valid else ("0", ())
            name_clause = f" OR screenshot_name IN ({','.join('?' for _ in names)})" if names else ""
            rows = self._rows(f"WHERE core_id=? AND node_id=? AND ({range_clause}{name_clause}) ORDER BY captured_at_ts DESC",
                              (core_id, node_id, *range_params, *names))
            for req, target in zip(group, targets):
                matching = [row for row in rows if req.get("screenshot_name") and row["screenshot_name"] == req["screenshot_name"]]
                chosen = matching[0] if matching else None
                if chosen is None and target is not None:
                    nearby = [row for row in rows if abs(float(row["captured_at_ts"]) - target) <= 60]
                    chosen = min(nearby, key=lambda row: abs(float(row["captured_at_ts"]) - target), default=None)
                if chosen is not None: result[str(req["event_id"])] = public_snapshot_meta(chosen)
        return result
