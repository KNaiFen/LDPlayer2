from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass, replace
import ipaddress
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, TypeVar

from .config_values import (
    DEFAULT_PUBLIC_IP_URLS, _parse_float, _parse_int, _parse_optional_object, _parse_optional_port,
    _parse_port, _parse_string_tuple, ddns_v2_api_path, load_json_object,
)
from .receiver_config import (
    DDNSReceiverConfig, DDNSReceiverTargetConfig, ReceiverDDNSConfig,
    _parse_ddns, _parse_ddns_receiver_upstreams, load_ddns_receiver_config,
)


LOG = logging.getLogger(__name__)
T = TypeVar("T")
DDNS_SOURCE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


@dataclass(frozen=True)
class ShadowsocksConfig:
    listen_host: str
    listen_port_start: int
    listen_port_end: int
    method: str
    password: str = field(repr=False)

    @property
    def listen_ports(self) -> range:
        return range(self.listen_port_start, self.listen_port_end + 1)


@dataclass(frozen=True)
class ProxyDefaults:
    connect_timeout_seconds: float = 15.0
    idle_timeout_seconds: float = 300.0
    listen_backlog: int = 512


@dataclass(frozen=True)
class RequestFilterConfig:
    blocked_domains: tuple[str, ...] = ()
    blocked_ip_cidrs: tuple[
        ipaddress.IPv4Network | ipaddress.IPv6Network,
        ...,
    ] = ()
    blocked_domain_set: frozenset[str] = field(init=False, repr=False, compare=False)
    blocked_ipv4_cidrs: tuple[ipaddress.IPv4Network, ...] = field(init=False, repr=False, compare=False)
    blocked_ipv6_cidrs: tuple[ipaddress.IPv6Network, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocked_domain_set", frozenset(self.blocked_domains))
        object.__setattr__(self, "blocked_ipv4_cidrs", tuple(
            network for network in self.blocked_ip_cidrs if isinstance(network, ipaddress.IPv4Network)
        ))
        object.__setattr__(self, "blocked_ipv6_cidrs", tuple(
            network for network in self.blocked_ip_cidrs if isinstance(network, ipaddress.IPv6Network)
        ))


@dataclass(frozen=True)
class MonitorConfig:
    enabled: bool = False
    interval_seconds: float = 30.0
    timeout_seconds: float = 10.0
    probe_mode: str = "tcp_connect"
    target_host: str = "1.1.1.1"
    target_port: int = 443
    auto_disable_enabled: bool = False
    auto_disable_health_threshold: float = 80.0
    auto_disable_min_samples: int = 20
    auto_disable_window_seconds: float = 3600.0
    auto_disable_duration_seconds: float = 12 * 60 * 60
    auto_disable_recovery_window_seconds: float = 5 * 60
    auto_disable_recovery_min_samples: int = 10

    @property
    def stale_after(self) -> float:
        return max(3 * self.interval_seconds + self.timeout_seconds, 90.0)


def _parse_monitor(raw: dict[str, Any]) -> MonitorConfig:
    raw = _parse_optional_object(raw, "monitor")
    interval_seconds = _parse_float(
        raw.get("interval_seconds", 30.0),
        "monitor.interval_seconds",
    )
    timeout_seconds = _parse_float(
        raw.get("timeout_seconds", 10.0),
        "monitor.timeout_seconds",
    )
    probe_mode = str(raw.get("probe_mode", "tcp_connect")).strip().lower()
    target_host = str(raw.get("target_host", "1.1.1.1")).strip()
    target_port = _parse_port(raw.get("target_port", 443), "monitor.target_port")
    auto_disable_enabled = _parse_bool(
        raw.get("auto_disable_enabled", False),
        "monitor.auto_disable_enabled",
    )
    auto_disable_health_threshold = _parse_float(
        raw.get("auto_disable_health_threshold", 80.0),
        "monitor.auto_disable_health_threshold",
    )
    auto_disable_min_samples = _parse_int(
        raw.get("auto_disable_min_samples", 20),
        "monitor.auto_disable_min_samples",
    )
    auto_disable_window_seconds = _parse_float(
        raw.get("auto_disable_window_seconds", 3600.0),
        "monitor.auto_disable_window_seconds",
    )
    auto_disable_duration_seconds = _parse_float(
        raw.get("auto_disable_duration_seconds", 12 * 60 * 60),
        "monitor.auto_disable_duration_seconds",
    )
    auto_disable_recovery_window_seconds = _parse_float(
        raw.get("auto_disable_recovery_window_seconds", 5 * 60),
        "monitor.auto_disable_recovery_window_seconds",
    )
    auto_disable_recovery_min_samples = _parse_int(
        raw.get(
            "auto_disable_recovery_min_samples",
            _default_recovery_min_samples(
                interval_seconds,
                auto_disable_min_samples,
                auto_disable_recovery_window_seconds,
            ),
        ),
        "monitor.auto_disable_recovery_min_samples",
    )
    if interval_seconds <= 0:
        raise ValueError("monitor.interval_seconds must be greater than zero")
    if timeout_seconds <= 0:
        raise ValueError("monitor.timeout_seconds must be greater than zero")
    if probe_mode not in {"tcp_connect", "receiver_tcp", "receiver_tcp_udp"}:
        raise ValueError(
            "monitor.probe_mode must be 'tcp_connect', 'receiver_tcp', "
            "or 'receiver_tcp_udp'"
        )
    if not target_host:
        raise ValueError("monitor.target_host is required")
    host_error = "monitor.target_host must be a valid hostname or IP address"
    try:
        address = ipaddress.ip_address(target_host)
    except ValueError:
        name = target_host.removesuffix(".")
        if (len(name) > 253 or re.fullmatch(r"[0-9.]+", name)
                or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                           for label in name.split("."))):
            raise ValueError(host_error) from None
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if "%" in target_host or address.is_unspecified:
            raise ValueError(host_error)
    if auto_disable_health_threshold < 0 or auto_disable_health_threshold > 100:
        raise ValueError("monitor.auto_disable_health_threshold must be between 0 and 100")
    if auto_disable_min_samples <= 0:
        raise ValueError("monitor.auto_disable_min_samples must be greater than zero")
    if auto_disable_window_seconds <= 0:
        raise ValueError("monitor.auto_disable_window_seconds must be greater than zero")
    if auto_disable_duration_seconds <= 0:
        raise ValueError("monitor.auto_disable_duration_seconds must be greater than zero")
    if auto_disable_recovery_window_seconds <= 0:
        raise ValueError(
            "monitor.auto_disable_recovery_window_seconds must be greater than zero"
        )
    if auto_disable_recovery_min_samples <= 0:
        raise ValueError("monitor.auto_disable_recovery_min_samples must be greater than zero")
    return MonitorConfig(
        interval_seconds=interval_seconds,
        timeout_seconds=timeout_seconds,
        probe_mode=probe_mode,
        target_host=target_host,
        target_port=target_port,
        enabled=_parse_bool(raw.get("enabled", False), "monitor.enabled"),
        auto_disable_enabled=auto_disable_enabled,
        auto_disable_health_threshold=auto_disable_health_threshold,
        auto_disable_min_samples=auto_disable_min_samples,
        auto_disable_window_seconds=auto_disable_window_seconds,
        auto_disable_duration_seconds=auto_disable_duration_seconds,
        auto_disable_recovery_window_seconds=auto_disable_recovery_window_seconds,
        auto_disable_recovery_min_samples=auto_disable_recovery_min_samples,
    )


def _parse_request_filter(raw: dict[str, Any]) -> RequestFilterConfig:
    raw = _parse_optional_object(raw, "request_filter")
    blocked_domains = tuple(
        normalize_domain_pattern(item, f"request_filter.blocked_domains[{offset}]")
        for offset, item in enumerate(
            _parse_string_tuple(
                raw.get("blocked_domains", ()),
                "request_filter.blocked_domains",
            )
        )
    )
    blocked_ip_cidrs = tuple(
        _parse_ip_network(item, f"request_filter.blocked_ip_cidrs[{offset}]")
        for offset, item in enumerate(
            _parse_string_tuple(
                raw.get("blocked_ip_cidrs", ()),
                "request_filter.blocked_ip_cidrs",
            )
        )
    )
    return RequestFilterConfig(
        blocked_domains=blocked_domains,
        blocked_ip_cidrs=blocked_ip_cidrs,
    )


def normalize_domain_pattern(value: str, name: str) -> str:
    domain = value.strip().lower().rstrip(".")
    if domain.startswith("*."):
        domain = domain[2:]
    elif domain.startswith("."):
        domain = domain[1:]
    if not domain:
        raise ValueError(f"{name} must not be empty")
    try:
        normalized = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError(f"{name} must be a valid domain") from None
    if not normalized or any(ch.isspace() for ch in normalized):
        raise ValueError(f"{name} must be a valid domain")
    return normalized


def _parse_ip_network(
    value: str,
    name: str,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError:
        raise ValueError(f"{name} must be a valid IP network") from None


def _default_recovery_min_samples(
    interval_seconds: float,
    auto_disable_min_samples: int,
    recovery_window_seconds: float,
) -> int:
    if interval_seconds <= 0 or recovery_window_seconds <= 0:
        return 1
    expected_samples = int(recovery_window_seconds / interval_seconds)
    return max(1, min(auto_disable_min_samples, expected_samples))


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    raise ValueError(f"{name} must be a boolean")


@dataclass(frozen=True)
class UpstreamSocks5Config:
    id: str
    name: str
    host: str
    port: int
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    receiver_id: str | None = None
    monitor_probe_host: str | None = None
    monitor_probe_port: int | None = None
    ddns_api_port_lan: int | None = None
    ddns_api_port_wan: int | None = None


@dataclass(frozen=True)
class DirectEgressConfig:
    id: str
    name: str
    local_host: str = "0.0.0.0"
    allow_fallback: bool = False


EgressConfig = DirectEgressConfig | UpstreamSocks5Config


def endpoint_fingerprint(egress: EgressConfig) -> str:
    if isinstance(egress, DirectEgressConfig):
        return f"direct:{egress.local_host}"
    return f"{egress.host}:{egress.port}"


@dataclass(frozen=True)
class SlotBindingConfig:
    slot_id: str
    egress_type: Literal["direct", "socks5"]
    egress_id: str
    enabled: bool = True
    allow_fallback: bool = False
    monitor_enabled: bool = False
    ddns_enabled: bool = False


@dataclass(frozen=True)
class ReceiverEndpointConfig:
    id: str
    name: str
    host: str
    protocol_version: int = 1
    ddns_api_port_lan: int | None = None
    ddns_api_port_wan: int | None = None
    token: str = field(default="", repr=False)
    header_name: str = "X-SS2SOCKS5-Signature"
    timestamp_header_name: str = "X-SS2SOCKS5-Timestamp"
    max_clock_skew_seconds: float = 120.0
    api_path: str = "/sync-source-ip"
    monitor_probe_path: str = "/monitor-probe"
    transport: Literal["http", "tcp"] = "http"


@dataclass(frozen=True)
class DDNSConfig:
    enabled: bool = False
    interval_seconds: float = 60.0
    request_timeout_seconds: float = 10.0
    public_ip_urls: tuple[str, ...] = DEFAULT_PUBLIC_IP_URLS


@dataclass(frozen=True)
class GatewayRuntimeConfig:
    core_id: str
    source_id: str
    config_version: str
    enabled: bool
    shadowsocks: ShadowsocksConfig
    slots: tuple[SlotBindingConfig, ...] = ()
    direct_egresses: Mapping[str, DirectEgressConfig] = field(default_factory=dict)
    socks5_egresses: Mapping[str, UpstreamSocks5Config] = field(default_factory=dict)
    receivers: Mapping[str, ReceiverEndpointConfig] = field(default_factory=dict)
    proxy_defaults: ProxyDefaults = ProxyDefaults()
    request_filter: RequestFilterConfig = RequestFilterConfig()
    monitor: MonitorConfig = MonitorConfig()
    ddns: DDNSConfig = DDNSConfig()
    allocation_strategy: Literal["fixed_slot_with_fallback", "legacy_modulo", "explicit_only"] = "fixed_slot_with_fallback"
    slot_overrides: Mapping[int, str] = field(default_factory=dict)
    schema_version: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "slots", tuple(self.slots))
        for name in ("direct_egresses", "socks5_egresses", "receivers", "slot_overrides"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _positive(value: Any, name: str) -> float:
    result = _parse_float(value, name)
    if result <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return result


def _parse_entries(raw: Any, name: str, model: type[T]) -> dict[str, T]:
    result = {}
    for key, value in _parse_optional_object(raw, name).items():
        item = dict(_parse_optional_object(value, name))
        _text(key, name)
        if item.setdefault("id", key) != key:
            raise ValueError(f"{name} id must match its key")
        _text(item.setdefault("name", key), f"{name}.name")
        if model is DirectEgressConfig:
            _text(item.setdefault("local_host", "0.0.0.0"), f"{name}.local_host")
            item["allow_fallback"] = _parse_bool(item.get("allow_fallback", False), f"{name}.allow_fallback")
        else:
            _text(item.get("host"), f"{name}.host")
            for port in ("ddns_api_port_lan", "ddns_api_port_wan"):
                item[port] = _parse_optional_port(item.get(port), f"{name}.{port}")
            if model is UpstreamSocks5Config:
                item["port"] = _parse_port(item.get("port"), f"{name}.port")
                item["monitor_probe_port"] = _parse_optional_port(item.get("monitor_probe_port"), f"{name}.monitor_probe_port")
                for optional in ("username", "password", "monitor_probe_host", "receiver_id"):
                    if item.get(optional) is not None and not isinstance(item[optional], str):
                        raise ValueError(f"{name}.{optional} must be a string")
            else:
                settings = _parse_ddns(item)
                for attr in ("token", "header_name", "timestamp_header_name", "max_clock_skew_seconds",
                             "api_path", "monitor_probe_path", "protocol_version", "transport"):
                    item[attr] = getattr(settings, attr)
        result[key] = model(**item)
    return result


def parse_gateway_config(raw: dict[str, Any]) -> GatewayRuntimeConfig:
    from .shadowsocks import SUPPORTED_METHODS

    if _parse_int(raw.get("schema_version", 1), "schema_version") != 1:
        raise ValueError("unsupported gateway schema version")
    enabled = _parse_bool(raw.get("enabled", True), "enabled")
    strategy = raw.get("allocation_strategy", "fixed_slot_with_fallback")
    if strategy not in ("fixed_slot_with_fallback", "legacy_modulo", "explicit_only"):
        raise ValueError("unsupported allocation_strategy")
    ss = _parse_optional_object(raw.get("shadowsocks"), "shadowsocks")
    host = _text(ss.get("listen_host", "0.0.0.0"), "shadowsocks.listen_host")
    start = _parse_port(ss.get("listen_port_start"), "shadowsocks.listen_port_start")
    end = _parse_port(ss.get("listen_port_end", start), "shadowsocks.listen_port_end")
    if start > end:
        raise ValueError("shadowsocks listen port range must be ordered")
    method = ss.get("method", "aes-256-gcm")
    if not isinstance(method, str) or method not in SUPPORTED_METHODS:
        raise ValueError("unsupported Shadowsocks method")
    password = ss.get("password", "")
    if not isinstance(password, str) or (enabled and not password):
        raise ValueError("shadowsocks.password is required when enabled")

    direct = _parse_entries(raw.get("direct_egresses"), "direct_egresses", DirectEgressConfig)
    socks5 = _parse_entries(raw.get("socks5_egresses"), "socks5_egresses", UpstreamSocks5Config)
    receivers = _parse_entries(raw.get("receivers"), "receivers", ReceiverEndpointConfig)
    if direct.keys() & socks5.keys():
        raise ValueError("egress ids must be unique across types")
    if any(s.receiver_id is not None and s.receiver_id not in receivers for s in socks5.values()):
        raise ValueError("socks5 egress references an unknown receiver")
    pools = {"direct": direct, "socks5": socks5}
    slots = {}
    raw_slots = raw.get("slots", [])
    if not isinstance(raw_slots, list):
        raise ValueError("slots must be an array")
    for value in raw_slots:
        item = _parse_optional_object(value, "slot")
        slot_id = _text(item.get("slot_id"), "slot_id")
        egress_type = _text(item.get("egress_type"), "egress_type")
        egress_id = _text(item.get("egress_id"), "egress_id")
        if slot_id in slots or egress_type not in pools or egress_id not in pools[egress_type]:
            raise ValueError("slot has a duplicate id or an unknown egress")
        flags = {
            name: _parse_bool(item.get(name, default), f"slot.{name}")
            for name, default in (("enabled", True), ("allow_fallback", False), ("monitor_enabled", False), ("ddns_enabled", False))
        }
        slots[slot_id] = SlotBindingConfig(slot_id, egress_type, egress_id, **flags)
    overrides = {}
    for port, slot_id in _parse_optional_object(raw.get("slot_overrides"), "slot_overrides").items():
        if _text(slot_id, "slot_overrides value") not in slots:
            raise ValueError("slot_overrides references an unknown slot")
        overrides[_parse_port(port, "slot_overrides port")] = slot_id

    defaults = _parse_optional_object(raw.get("proxy_defaults"), "proxy_defaults")
    backlog = _parse_int(defaults.get("listen_backlog", 512), "proxy_defaults.listen_backlog")
    if backlog <= 0:
        raise ValueError("proxy_defaults.listen_backlog must be positive")
    ddns = _parse_optional_object(raw.get("ddns"), "ddns")
    ddns_values = _parse_ddns(ddns)
    source_id = _text(raw.get("source_id"), "source_id")
    ddns_enabled = _parse_bool(ddns.get("enabled", False), "ddns.enabled")
    if enabled and ddns_enabled and any(
        slot.enabled and slot.ddns_enabled and slot.egress_type == "socks5"
        and (receiver_id := socks5[slot.egress_id].receiver_id) is not None
        and receivers[receiver_id].protocol_version == 2
        for slot in slots.values()
    ) and not DDNS_SOURCE_ID_RE.fullmatch(source_id):
        raise ValueError(f"v2 DDNS source_id must match {DDNS_SOURCE_ID_RE.pattern}")
    return GatewayRuntimeConfig(
        core_id=_text(raw.get("core_id"), "core_id"),
        source_id=source_id,
        config_version=_text(raw.get("config_version"), "config_version"),
        enabled=enabled, allocation_strategy=strategy,
        shadowsocks=ShadowsocksConfig(host, start, end, method, password),
        slots=tuple(slots.values()), slot_overrides=overrides,
        direct_egresses=direct, socks5_egresses=socks5, receivers=receivers,
        proxy_defaults=ProxyDefaults(
            _positive(defaults.get("connect_timeout_seconds", 15), "connect timeout"),
            _positive(defaults.get("idle_timeout_seconds", 300), "idle timeout"),
            backlog,
        ),
        request_filter=_parse_request_filter(raw.get("request_filter")),
        monitor=_parse_monitor(raw.get("monitor")),
        ddns=DDNSConfig(
            ddns_enabled,
            ddns_values.interval_seconds, ddns_values.request_timeout_seconds, ddns_values.public_ip_urls,
        ),
    )


def diff_restart_required_fields(active: GatewayRuntimeConfig, desired: GatewayRuntimeConfig) -> list[str]:
    changed = [
        f"shadowsocks.{item.name}" for item in fields(ShadowsocksConfig)
        if getattr(active.shadowsocks, item.name) != getattr(desired.shadowsocks, item.name)
    ]
    if active.proxy_defaults.listen_backlog != desired.proxy_defaults.listen_backlog:
        changed.append("proxy_defaults.listen_backlog")
    return changed


def merge_hot_config(active: GatewayRuntimeConfig, desired: GatewayRuntimeConfig) -> GatewayRuntimeConfig:
    port_range_changed = (
        active.shadowsocks.listen_port_start != desired.shadowsocks.listen_port_start
        or active.shadowsocks.listen_port_end != desired.shadowsocks.listen_port_end
    )
    return replace(
        desired, config_version=active.config_version, shadowsocks=active.shadowsocks,
        proxy_defaults=replace(desired.proxy_defaults, listen_backlog=active.proxy_defaults.listen_backlog),
        **({"slots": active.slots, "slot_overrides": active.slot_overrides,
            "allocation_strategy": active.allocation_strategy}
           if port_range_changed else {}),
    )


def _json_value(value: Any) -> Any:
    if is_dataclass(value):
        return {item.name: _json_value(getattr(value, item.name)) for item in fields(value) if item.init}
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
        return str(value)
    return value


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(name, mode)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_write_json(path: Path, value: Any, *, last_good: bool = False) -> None:
    data = (json.dumps(_json_value(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if last_good:
        backup = path.with_name(path.name + ".last-good")
        try:
            old_backup = backup.read_bytes()
        except FileNotFoundError:
            old_backup = None
        atomic_write_bytes(backup, data)
        try:
            atomic_write_bytes(path, data)
        except BaseException:
            try:
                if old_backup is None:
                    backup.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(backup, old_backup)
            except OSError:
                pass
            raise
    else:
        atomic_write_bytes(path, data)


def recover_json(path: Path, parse: Callable[[dict[str, Any]], T]) -> T | None:
    backup = path.with_name(path.name + ".last-good")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    if raw is not None:
        try:
            return parse(_decode_object(raw))
        except (ValueError, TypeError, KeyError) as exc:
            atomic_write_bytes(path.with_name(path.name + ".corrupt"), raw)
            LOG.warning("invalid %s (%s); checking last-good", path.name, type(exc).__name__)
    try:
        backup_raw = backup.read_bytes()
    except FileNotFoundError:
        if raw is None:
            return None
        raise ValueError(f"{path.name} is invalid and has no last-good")
    try:
        result = parse(_decode_object(backup_raw))
    except (ValueError, TypeError, KeyError):
        raise ValueError(f"{backup.name} is invalid") from None
    atomic_write_bytes(path, backup_raw)
    return result


def _decode_object(data: bytes) -> dict[str, Any]:
    raw = json.loads(data.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("configuration must be an object")
    return raw


def load_gateway_config(path: str | Path) -> GatewayRuntimeConfig | None:
    return recover_json(Path(path), parse_gateway_config)
