"""Import a legacy ShadowsocksToSocks5 configuration and optional SQLite history."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import fields
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ldplayer2_core.config import load_raw_config, parse_cores, write_raw_config
from ldplayer2_core.identity import validate_core_id
from ldplayer2_core.proxy_config import parse_proxy_settings, proxy_config_to_raw
from ss2socks5.config import (
    DDNSConfig, MonitorConfig, ProxyDefaults, ReceiverEndpointConfig, RequestFilterConfig, ShadowsocksConfig,
    _parse_bool, _parse_port,
)
from ss2socks5.monitor import SQLiteHealthStore


def _id(prefix: str, *identity: object) -> str:
    return prefix + "-" + sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()[:24]


def _sqlite_ro_uri(path: Path) -> str:
    uri = path.resolve().as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri[len("file://"):]
    return uri + "?mode=ro"


def convert(source: dict, target: dict, core_id: str, *, enabled: bool = True) -> tuple[dict, dict[tuple[str, str, int], str]]:
    core_ids = {core.id for core in parse_cores(target.get("cores"))}
    existing = parse_proxy_settings(target.get("proxy", {}), core_ids)
    proxy = proxy_config_to_raw(existing)
    ss_raw = source["shadowsocks"]
    ss = {item.name: ss_raw[item.name] for item in fields(ShadowsocksConfig) if item.name in ss_raw}
    configured_range = ss_raw.get("listen_port_range")
    port = ss_raw.get("listen_port", 8388)
    ss["listen_port_start"] = configured_range["start"] if configured_range is not None else port
    ss["listen_port_end"] = configured_range["end"] if configured_range is not None else port
    ss["method"] = ss.get("method", "aes-256-gcm").strip().lower()
    ss["password"] = ss.get("password", "").strip()
    monitor_raw, ddns_raw = source.get("monitor", {}), source.get("ddns", {})
    monitor = {item.name: monitor_raw[item.name] for item in fields(MonitorConfig) if item.name in monitor_raw}
    monitor.setdefault("enabled", bool(monitor_raw))
    ddns = {item.name: ddns_raw[item.name] for item in fields(DDNSConfig) if item.name in ddns_raw}
    proxy_defaults_raw = source.get("proxy_defaults") or {}
    proxy_defaults = {item.name: proxy_defaults_raw[item.name] for item in fields(ProxyDefaults) if item.name in proxy_defaults_raw}
    request_filter_raw = source.get("request_filter") or {}
    request_filter = {
        item.name: request_filter_raw[item.name]
        for item in fields(RequestFilterConfig) if item.init and item.name in request_filter_raw
    }
    receiver_settings = {
        item.name: ddns_raw[item.name] for item in fields(ReceiverEndpointConfig)
        if item.name in ddns_raw and item.name in (
            "token", "header_name", "timestamp_header_name", "max_clock_skew_seconds", "api_path",
            "monitor_probe_path", "protocol_version", "transport",
        )
    }
    egresses = {entry["id"]: entry for entry in proxy["egresses"]}
    receivers = {entry["id"]: entry for entry in proxy["receivers"]}
    direct, slots, mapping, slot_counts = {}, [], {}, {}
    upstreams = source.get("upstream_socks5", [])
    if isinstance(upstreams, dict):
        upstreams = [upstreams]
    ddns_available = False
    for index, entry in enumerate(upstreams, 1):
        kind = entry.get("type", "socks5").strip().lower()
        enabled = _parse_bool(entry.get("enabled", True), "upstream_socks5.enabled")
        if kind == "direct":
            name = entry.get("name", "direct").strip()
            local = entry.get("local_host", entry.get("localhost", entry.get("loccalhost", "0.0.0.0"))).strip()
            id_ = _id("direct", core_id, name, local)
            direct[id_] = {"id": id_, "name": name, "local_host": local}
            ddns_slot = False
        elif kind in ("socks", "socks5"):
            kind = "socks5"
            name = entry.get("name", f"socks5-{index}").strip()
            host = entry["host"].strip()
            port = _parse_port(entry["port"], "upstream_socks5.port")
            id_ = _id("socks", core_id, name, host, port)
            legacy_port = entry.get("api_port")
            lan = entry.get("ddns_api_port_lan") or legacy_port
            wan = entry.get("ddns_api_port_wan") or legacy_port
            lan = _parse_port(lan, "ddns_api_port_lan") if lan not in (None, "") else None
            wan = _parse_port(wan, "ddns_api_port_wan") if wan not in (None, "") else None
            receiver_id = None
            if lan is not None or wan is not None:
                receiver_id = _id("receiver", host, lan, wan)
                receiver = {
                    **receiver_settings, "id": receiver_id, "name": name, "host": host,
                    "ddns_api_port_lan": lan, "ddns_api_port_wan": wan,
                }
                previous = receivers.get(receiver_id)
                if previous is not None and any(
                    key not in {"name"} and previous.get(key) != value for key, value in receiver.items()
                ):
                    raise ValueError(f"migration conflicts with existing Receiver {receiver_id}")
                receivers.setdefault(receiver_id, receiver)
            mapping[name, host, port] = id_
            egresses[id_] = {
                "id": id_, "name": name, "host": host, "port": port,
                "username": entry.get("username") or None, "password": entry.get("password") or None,
                "monitor_probe_host": entry.get("monitor_probe_host") or None,
                "monitor_probe_port": entry.get("monitor_probe_port"), "receiver_id": receiver_id,
            }
            ddns_slot = wan is not None
            ddns_available |= enabled and ddns_slot
        else:
            raise ValueError("legacy upstream type must be direct or socks5")
        slot_counts[id_] = slot_counts.get(id_, 0) + 1
        slots.append({
            "slot_id": f"slot-{id_}-{slot_counts[id_]}", "egress_type": kind, "egress_id": id_,
            "enabled": enabled, "monitor_enabled": kind == "socks5", "ddns_enabled": ddns_slot,
        })

    if not any(slot["enabled"] for slot in slots):
        raise ValueError("legacy config requires at least one enabled egress")
    ddns.setdefault("enabled", ddns_available and bool(str(ddns_raw.get("token", "")).strip()))
    proxy["egresses"] = list(egresses.values())
    proxy["receivers"] = list(receivers.values())
    proxy["cores"][core_id] = {
        "enabled": enabled, "allocation_strategy": "legacy_modulo", "shadowsocks": ss,
        "direct_egresses": list(direct.values()), "slots": slots, "monitor": monitor, "ddns": ddns,
        "proxy_defaults": proxy_defaults, "request_filter": request_filter,
    }
    updated = {**target, "proxy": proxy}
    updated["proxy"] = proxy_config_to_raw(parse_proxy_settings(proxy, core_ids))
    return updated, mapping


def migrate_history(source: Path, target: Path, core_id: str, mapping: dict, *, dry_run: bool) -> dict:
    source = source.resolve()
    if source == target.resolve():
        raise ValueError("source and destination monitor databases must be different")
    with closing(sqlite3.connect(_sqlite_ro_uri(source), uri=True)) as db:
        report = {"probe_samples": 0, "egress_disables": 0, "unmatched_rows": 0}
        release_filter = " AND released_at IS NULL" if any(
            column[1] == "released_at" for column in db.execute("PRAGMA table_info(egress_disables)")
        ) else ""
        selects = (
            ("probe_samples", "SELECT upstream_name, upstream_host, upstream_port, timestamp, ok, latency_ms, error FROM probe_samples"),
            ("egress_disables", "SELECT upstream_name, upstream_host, upstream_port, disabled_until, reason, created_at FROM egress_disables WHERE disabled_until > ?" + release_filter),
        )
        inserts = {
            "probe_samples": """
                INSERT INTO probe_samples (core_id, egress_id, endpoint_fingerprint, timestamp, ok, latency_ms, error)
                SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7 WHERE NOT EXISTS (
                    SELECT 1 FROM probe_samples WHERE core_id=?1 AND egress_id=?2 AND endpoint_fingerprint=?3
                      AND timestamp=?4 AND ok=?5 AND latency_ms IS ?6 AND error IS ?7
                )
            """,
            "egress_disables": """
                INSERT INTO egress_disables
                    (core_id, egress_id, auto_endpoint_fingerprint, auto_disabled_until, auto_reason, auto_created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(core_id, egress_id) DO UPDATE SET
                    auto_endpoint_fingerprint=excluded.auto_endpoint_fingerprint,
                    auto_disabled_until=excluded.auto_disabled_until, auto_reason=excluded.auto_reason,
                    auto_created_at=excluded.auto_created_at, auto_released_at=NULL
                WHERE coalesce(egress_disables.auto_released_at, egress_disables.auto_created_at, 0) < excluded.auto_created_at
            """,
        }
        rows_by_table = {}
        for table, select in selects:
            params = (time.time(),) if table == "egress_disables" else ()
            rows_by_table[table] = rows = []
            for name, host, port, *values in db.execute(select, params):
                egress_id = mapping.get((name, host, port))
                if egress_id is None:
                    report["unmatched_rows"] += 1
                    continue
                rows.append((core_id, egress_id, f"{host}:{port}", *values))
            report[table] = len(rows)
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            with SQLiteHealthStore(target)._transaction() as destination:
                for table, rows in rows_by_table.items():
                    destination.executemany(inserts[table], rows)
        return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-config", required=True, type=Path)
    parser.add_argument("--target-config", required=True, type=Path)
    parser.add_argument("--core-id", default="Core_1")
    parser.add_argument("--source-monitor-db", type=Path)
    parser.add_argument("--target-data-dir", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--disabled", action="store_true", help="Import core proxy config in disabled state")
    args = parser.parse_args()
    try:
        core_id = validate_core_id(args.core_id)
        if args.source_config.resolve() == args.target_config.resolve():
            raise ValueError("source and destination configurations must be different")
        updated, mapping = convert(
            load_raw_config(args.source_config), load_raw_config(args.target_config), core_id,
            enabled=not args.disabled,
        )
        report = {"core_id": core_id, "dry_run": args.dry_run, "socks5_egresses": len(mapping)}
        if args.source_monitor_db is not None:
            target_dir = args.target_data_dir or args.target_config.parent.resolve() / "data" / "proxy" / core_id
            report.update(migrate_history(args.source_monitor_db, target_dir / "monitor.sqlite3", core_id, mapping,
                                          dry_run=args.dry_run))
        if not args.dry_run:
            write_raw_config(updated, args.target_config)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, sqlite3.Error) as error:
        parser.exit(2, f"migration failed ({type(error).__name__}); check legacy config and monitor schema\n")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
