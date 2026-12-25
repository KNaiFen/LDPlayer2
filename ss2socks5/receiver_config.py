from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .config_values import (
    DEFAULT_PUBLIC_IP_URLS, _parse_float, _parse_int, _parse_optional_object, _parse_optional_port,
    _parse_string_tuple, ddns_v2_api_path, load_json_object,
)


@dataclass(frozen=True)
class ReceiverDDNSConfig:
    token: str = field(default="", repr=False)
    header_name: str = "X-SS2SOCKS5-Signature"
    timestamp_header_name: str = "X-SS2SOCKS5-Timestamp"
    max_clock_skew_seconds: float = 120.0
    interval_seconds: float = 60.0
    request_timeout_seconds: float = 10.0
    api_path: str = "/sync-source-ip"
    monitor_probe_path: str = "/monitor-probe"
    public_ip_urls: tuple[str, ...] = DEFAULT_PUBLIC_IP_URLS
    receiver_listen_host: str = "0.0.0.0"
    danted_config_path: str = "/etc/danted.conf"
    danted_restart_command: tuple[str, ...] = ("systemctl", "restart", "danted")
    protocol_version: int = 1
    transport: Literal["http", "tcp"] = "http"


@dataclass(frozen=True)
class DDNSReceiverTargetConfig:
    index: int
    name: str
    ddns_api_port_lan: int | None = None
    ddns_api_port_wan: int | None = None
    host: str | None = None
    monitor_probe_host: str | None = None
    monitor_probe_port: int | None = None


@dataclass(frozen=True)
class DDNSReceiverConfig:
    upstream_socks5: tuple[DDNSReceiverTargetConfig, ...]
    ddns: ReceiverDDNSConfig


def load_ddns_receiver_config(path: str | Path) -> DDNSReceiverConfig:
    raw = load_json_object(path)
    ddns = _parse_ddns(raw.get("ddns", {}))
    upstream_socks5 = _parse_ddns_receiver_upstreams(raw.get("upstream_socks5", []))
    return DDNSReceiverConfig(upstream_socks5=upstream_socks5, ddns=ddns)


def _parse_ddns_receiver_upstreams(raw: Any) -> tuple[DDNSReceiverTargetConfig, ...]:
    if raw is None or raw == "":
        raw = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("upstream_socks5 must be an array")

    targets: list[DDNSReceiverTargetConfig] = []
    for offset, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"upstream_socks5[{offset}] must be an object")
        egress_type = str(item.get("type", "socks5")).strip().lower()
        if egress_type == "direct":
            continue
        if egress_type not in {"socks5", "socks"}:
            raise ValueError(
                f"upstream_socks5[{offset}].type must be 'direct' or 'socks5'"
            )
        name = str(item.get("name", f"socks5-{offset + 1}")).strip()
        if not name:
            raise ValueError(f"upstream_socks5[{offset}].name must not be empty")
        legacy_api_port = _parse_optional_port(
            item.get("api_port"),
            f"upstream_socks5[{offset}].api_port",
        )
        ddns_api_port_lan = _parse_optional_port(
            item.get("ddns_api_port_lan"),
            f"upstream_socks5[{offset}].ddns_api_port_lan",
        )
        ddns_api_port_wan = _parse_optional_port(
            item.get("ddns_api_port_wan"),
            f"upstream_socks5[{offset}].ddns_api_port_wan",
        )
        if legacy_api_port is not None:
            if ddns_api_port_lan is None:
                ddns_api_port_lan = legacy_api_port
            if ddns_api_port_wan is None:
                ddns_api_port_wan = legacy_api_port
        host_raw = item.get("host")
        host = None if host_raw in {None, ""} else str(host_raw).strip()
        monitor_probe_host_raw = item.get("monitor_probe_host")
        monitor_probe_host = (
            None
            if monitor_probe_host_raw in {None, ""}
            else str(monitor_probe_host_raw).strip()
        )
        if monitor_probe_host == "":
            raise ValueError(
                f"upstream_socks5[{offset}].monitor_probe_host must not be empty"
            )
        monitor_probe_port = _parse_optional_port(
            item.get("monitor_probe_port"),
            f"upstream_socks5[{offset}].monitor_probe_port",
        )
        targets.append(
            DDNSReceiverTargetConfig(
                index=offset + 1,
                name=name,
                ddns_api_port_lan=ddns_api_port_lan,
                ddns_api_port_wan=ddns_api_port_wan,
                host=host,
                monitor_probe_host=monitor_probe_host,
                monitor_probe_port=monitor_probe_port,
            )
        )
    if not targets:
        raise ValueError("upstream_socks5 must contain at least one SOCKS5 egress")
    return tuple(targets)


def _parse_ddns(raw: dict[str, Any]) -> ReceiverDDNSConfig:
    raw = _parse_optional_object(raw, "ddns")
    protocol_version = _parse_int(raw.get("protocol_version", 1), "ddns.protocol_version")
    transport_raw = raw.get("transport")
    transport = "http" if transport_raw is None else transport_raw
    if not isinstance(transport, str) or transport not in ("http", "tcp"):
        raise ValueError("ddns.transport must be 'http' or 'tcp'")
    if protocol_version not in (1, 2):
        raise ValueError("ddns.protocol_version must be 1 or 2")
    token = str(raw.get("token", "")).strip()
    header_name = str(raw.get("header_name", "X-SS2SOCKS5-Signature")).strip()
    timestamp_header_name = str(
        raw.get("timestamp_header_name", "X-SS2SOCKS5-Timestamp")
    ).strip()
    max_clock_skew_seconds = _parse_float(
        raw.get("max_clock_skew_seconds", 120.0),
        "ddns.max_clock_skew_seconds",
    )
    interval_seconds = _parse_float(
        raw.get("interval_seconds", 60.0),
        "ddns.interval_seconds",
    )
    request_timeout_seconds = _parse_float(
        raw.get("request_timeout_seconds", 10.0),
        "ddns.request_timeout_seconds",
    )
    api_path = str(raw.get("api_path", "/sync-source-ip")).strip()
    monitor_probe_path = str(raw.get("monitor_probe_path", "/monitor-probe")).strip()
    public_ip_urls = _parse_string_tuple(
        raw.get(
            "public_ip_urls",
            DEFAULT_PUBLIC_IP_URLS,
        ),
        "ddns.public_ip_urls",
    )
    receiver_listen_host = str(raw.get("receiver_listen_host", "0.0.0.0")).strip()
    danted_config_path = str(raw.get("danted_config_path", "/etc/danted.conf")).strip()
    danted_restart_command = _parse_string_tuple(
        raw.get("danted_restart_command", ("systemctl", "restart", "danted")),
        "ddns.danted_restart_command",
    )

    if not header_name:
        raise ValueError("ddns.header_name must not be empty")
    if not timestamp_header_name:
        raise ValueError("ddns.timestamp_header_name must not be empty")
    if max_clock_skew_seconds <= 0:
        raise ValueError("ddns.max_clock_skew_seconds must be greater than zero")
    if interval_seconds <= 0:
        raise ValueError("ddns.interval_seconds must be greater than zero")
    if request_timeout_seconds <= 0:
        raise ValueError("ddns.request_timeout_seconds must be greater than zero")
    if not api_path.startswith("/"):
        raise ValueError("ddns.api_path must start with '/'")
    if not monitor_probe_path.startswith("/"):
        raise ValueError("ddns.monitor_probe_path must start with '/'")
    if monitor_probe_path == api_path:
        raise ValueError("ddns.monitor_probe_path must be different from ddns.api_path")
    if protocol_version == 2 and monitor_probe_path == ddns_v2_api_path(api_path):
        raise ValueError("ddns.monitor_probe_path must be different from the v2 API path")
    if not public_ip_urls:
        raise ValueError("ddns.public_ip_urls must not be empty")
    if not receiver_listen_host:
        raise ValueError("ddns.receiver_listen_host must not be empty")
    if not danted_config_path:
        raise ValueError("ddns.danted_config_path must not be empty")
    if not danted_restart_command:
        raise ValueError("ddns.danted_restart_command must not be empty")

    return ReceiverDDNSConfig(
        token=token,
        header_name=header_name,
        timestamp_header_name=timestamp_header_name,
        max_clock_skew_seconds=max_clock_skew_seconds,
        interval_seconds=interval_seconds,
        request_timeout_seconds=request_timeout_seconds,
        api_path=api_path,
        monitor_probe_path=monitor_probe_path,
        public_ip_urls=public_ip_urls,
        receiver_listen_host=receiver_listen_host,
        danted_config_path=danted_config_path,
        danted_restart_command=danted_restart_command,
        protocol_version=protocol_version,
        transport=transport,
    )
