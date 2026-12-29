from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from hashlib import sha256
from hmac import digest
from ipaddress import ip_address, IPv6Address
import json
import re
from secrets import token_bytes
from typing import Any, Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from ss2socks5.config import (
        DDNSConfig, MonitorConfig, ProxyDefaults, RequestFilterConfig, ShadowsocksConfig,
    )
    from .config import AppConfig


_STABLE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_DEFAULT_SS_PORT = 8388
_VERSION_KEY = token_bytes(32)


@dataclass(frozen=True)
class ProxyEgressConfig:
    id: str
    name: str
    host: str
    port: int
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    receiver_id: str | None = None
    monitor_probe_host: str | None = None
    monitor_probe_port: int | None = None


@dataclass(frozen=True)
class ProxyReceiverConfig:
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
class ProxyDirectEgressConfig:
    id: str
    name: str
    local_host: str = "0.0.0.0"
    allow_fallback: bool = False


@dataclass(frozen=True)
class ProxySlotBindingConfig:
    slot_id: str
    egress_type: Literal["direct", "socks5"]
    egress_id: str
    enabled: bool = True
    allow_fallback: bool = False
    monitor_enabled: bool = False
    ddns_enabled: bool = False


@dataclass(frozen=True)
class CoreProxyConfig:
    enabled: bool
    source_id: str
    allocation_strategy: Literal["fixed_slot_with_fallback", "legacy_modulo", "explicit_only"]
    shadowsocks: ShadowsocksConfig
    direct_egresses: tuple[ProxyDirectEgressConfig, ...]
    slots: tuple[ProxySlotBindingConfig, ...]
    slot_overrides: dict[str, str]
    proxy_defaults: ProxyDefaults
    request_filter: RequestFilterConfig
    monitor: MonitorConfig
    ddns: DDNSConfig
    node_ports: dict[str, int]
    ss_client_host: str = ""


@dataclass(frozen=True)
class ProxySettings:
    schema_version: int = 1
    egresses: tuple[ProxyEgressConfig, ...] = ()
    receivers: tuple[ProxyReceiverConfig, ...] = ()
    cores: dict[str, CoreProxyConfig] = field(default_factory=dict)


def _object(raw: Any, label: str, model: type | None = None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    if model and raw.keys() - {item.name for item in fields(model) if item.init}:
        raise ValueError(f"{label} contains unsupported fields")
    return raw


def _entries(raw: Any, label: str, model: type | None = None, id_field: str = "id") -> dict:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be an array")
    entries = {}
    for item in raw:
        item = _object(item, label, model)
        key = item.get(id_field)
        if not isinstance(key, str) or not _STABLE_ID.fullmatch(key) or key in entries:
            raise ValueError(f"{label} requires unique {id_field} values matching {_STABLE_ID.pattern}")
        entries[key] = item
    return entries


def parse_ss_client_host(value: Any) -> str:
    error = "ss_client_host must be a hostname or a non-loopback, non-wildcard IP address"
    if not isinstance(value, str):
        raise ValueError(error)
    host = value.strip()
    if not host:
        return ""
    try:
        address = ip_address(host)
    except ValueError:
        name = host.removesuffix(".")
        if (len(name) > 253 or name.lower() == "localhost" or re.fullmatch(r"[0-9.]+", name)
                or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                           for label in name.split("."))):
            raise ValueError(error) from None
    else:
        if "%" in host:
            raise ValueError(error)
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_loopback or address.is_unspecified:
            raise ValueError(error)
    return host


def parse_proxy_settings(raw: Any, core_ids: set[str]) -> ProxySettings:
    raw = _object(raw, "proxy", ProxySettings)
    if type(raw.get("schema_version", 1)) is not int or raw.get("schema_version", 1) != 1:
        raise ValueError("proxy.schema_version must be 1")
    if not any(raw.get(key, default) != default for key, default in (
        ("egresses", []), ("receivers", []), ("cores", {}),
    )):
        return ProxySettings()

    from ss2socks5.config import (
        DDNSConfig, MonitorConfig, ProxyDefaults, RequestFilterConfig, ShadowsocksConfig,
        parse_gateway_config,
    )

    socks = _entries(raw.get("egresses", []), "proxy.egresses", ProxyEgressConfig)
    socks = {key: dict(item) for key, item in socks.items()}
    receivers = _entries(raw.get("receivers", []), "proxy.receivers", ProxyReceiverConfig)
    for key, item in socks.items():
        if bool(item.get("username")) != bool(item.get("password")):
            raise ValueError(f"proxy egress {key} requires both username and password or neither")
        for name in ("username", "password"):
            value = item.get(name)
            if value is not None and (not isinstance(value, str) or len(value.encode("utf-8")) > 255):
                raise ValueError(f"proxy egress {key} {name} must be a string up to 255 bytes")
            item[name] = value or None
    for key, item in receivers.items():
        if not isinstance(item.get("token", ""), str):
            raise ValueError(f"proxy receiver {key} token must be a string")
        headers = (
            item.get(name, getattr(ProxyReceiverConfig, name))
            for name in ("header_name", "timestamp_header_name")
        )
        signature, timestamp = headers
        if not all(isinstance(header, str) and _HEADER.fullmatch(header) for header in (signature, timestamp)):
            raise ValueError(f"proxy receiver {key} has an invalid header name")
        if signature.lower() == timestamp.lower():
            raise ValueError(f"proxy receiver {key} requires distinct header names")

    # Reuse the runtime parser for shared fields so a saved config can always reach IPC.
    globals_config = parse_gateway_config({
        "core_id": "validation", "source_id": "validation", "config_version": "validation",
        "enabled": False, "shadowsocks": {"listen_port_start": _DEFAULT_SS_PORT},
        "socks5_egresses": socks, "receivers": receivers,
    })
    egresses = tuple(ProxyEgressConfig(**{
        item.name: getattr(egress, item.name) for item in fields(ProxyEgressConfig)
    }) for egress in globals_config.socks5_egresses.values())
    receiver_settings = tuple(ProxyReceiverConfig(**asdict(receiver)) for receiver in globals_config.receivers.values())

    cores = {}
    ddns_owners: dict[tuple[str, str], str] = {}
    for core_id, value in _object(raw.get("cores", {}), "proxy.cores").items():
        if core_id not in core_ids:
            raise ValueError("proxy.cores references an unknown core_id")
        item = _object(value, f"proxy.cores.{core_id}", CoreProxyConfig)
        if type(item.get("enabled", False)) is not bool:
            raise ValueError("proxy core enabled must be a boolean")
        blocks = {key: dict(_object(item.get(key, {}), f"proxy.{key}", model)) for key, model in (
            ("shadowsocks", ShadowsocksConfig), ("proxy_defaults", ProxyDefaults),
            ("request_filter", RequestFilterConfig), ("monitor", MonitorConfig), ("ddns", DDNSConfig),
        )}
        blocks["shadowsocks"].setdefault("listen_port_start", _DEFAULT_SS_PORT)
        direct = _entries(item.get("direct_egresses", []), "proxy.direct_egresses", ProxyDirectEgressConfig)
        slots = _entries(item.get("slots", []), "proxy.slots", ProxySlotBindingConfig, "slot_id")
        overrides = _object(item.get("slot_overrides", {}), "proxy.slot_overrides")
        if any(not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", key) for key in overrides):
            raise ValueError("proxy.slot_overrides keys must be decimal port strings")
        runtime = parse_gateway_config({
            **blocks, "core_id": core_id, "config_version": "validation",
            "source_id": item.get("source_id", core_id), "enabled": item.get("enabled", False),
            "allocation_strategy": item.get("allocation_strategy", "fixed_slot_with_fallback"),
            "direct_egresses": direct, "socks5_egresses": socks, "receivers": receivers,
            "slots": list(slots.values()), "slot_overrides": overrides,
        })
        ports = runtime.shadowsocks.listen_ports
        node_ports = _object(item.get("node_ports", {}), "proxy.node_ports")
        if any(not isinstance(key, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)", key) for key in node_ports):
            raise ValueError("proxy.node_ports keys must be non-negative decimal node ID strings")
        if any(type(port) is not int or port not in ports for port in node_ports.values()):
            raise ValueError("proxy.node_ports values must be integers in the listen port range")
        if any(port not in ports for port in runtime.slot_overrides):
            raise ValueError("proxy.slot_overrides ports must be in the listen port range")
        for slot in runtime.slots:
            if not (runtime.enabled and runtime.ddns.enabled and slot.enabled and slot.ddns_enabled
                    and slot.egress_type == "socks5"):
                continue
            receiver_id = runtime.socks5_egresses[slot.egress_id].receiver_id
            if receiver_id is not None:
                version = runtime.receivers[receiver_id].protocol_version
                owner = ddns_owners.setdefault((receiver_id, "" if version == 1 else runtime.source_id), core_id)
                if owner != core_id:
                    if version == 1:
                        raise ValueError(f"v1 Receiver {receiver_id} supports DDNS from only one Core ({owner}, {core_id})")
                    raise ValueError(
                        f"v2 Receiver {receiver_id} requires unique DDNS source_id values "
                        f"({owner} and {core_id} both use {runtime.source_id})"
                    )
        cores[core_id] = CoreProxyConfig(
            runtime.enabled, runtime.source_id, runtime.allocation_strategy, runtime.shadowsocks,
            tuple(ProxyDirectEgressConfig(**asdict(entry)) for entry in runtime.direct_egresses.values()),
            tuple(ProxySlotBindingConfig(**asdict(slot)) for slot in runtime.slots),
            {str(port): slot for port, slot in runtime.slot_overrides.items()},
            runtime.proxy_defaults, runtime.request_filter, runtime.monitor, runtime.ddns, dict(node_ports),
            parse_ss_client_host(item.get("ss_client_host", "")),
        )
    return ProxySettings(egresses=egresses, receivers=receiver_settings, cores=cores)


def _core_raw(core: CoreProxyConfig) -> dict:
    from ss2socks5.config import _json_value

    return _json_value(core)


def proxy_config_to_raw(proxy: ProxySettings) -> dict:
    return {
        "schema_version": proxy.schema_version,
        "egresses": [asdict(entry) for entry in proxy.egresses],
        "receivers": [asdict(entry) for entry in proxy.receivers],
        "cores": {key: _core_raw(core) for key, core in proxy.cores.items()},
    }


def _secret_entries(raw: dict):
    for collection, secret in (("egresses", "password"), ("receivers", "token")):
        for key, item in _entries(raw.get(collection, []), f"proxy.{collection}").items():
            yield (collection, key), item, secret
    for key, core in _object(raw.get("cores", {}), "proxy.cores").items():
        core = _object(core, "proxy core")
        if "shadowsocks" in core:
            yield ("cores", key), _object(core["shadowsocks"], "proxy.shadowsocks"), "password"


def proxy_config_to_public_raw(proxy: ProxySettings) -> dict:
    raw = proxy_config_to_raw(proxy)
    for _, item, secret in _secret_entries(raw):
        value = item.pop(secret)
        item[f"{secret}_configured"] = bool(value)
        item[f"{secret}_fingerprint"] = sha256(value.encode("utf-8")).hexdigest()[:12] if value else None
    return raw


def merge_proxy_secrets(incoming_proxy_raw: dict, current_proxy_raw: dict) -> dict:
    incoming = deepcopy(_object(incoming_proxy_raw, "proxy"))
    previous = {key: item for key, item, _ in _secret_entries(current_proxy_raw)}
    # A whole Shadowsocks block can be absent on an update to a disabled Core.
    for key, core in _object(incoming.get("cores", {}), "proxy.cores").items():
        core = _object(core, "proxy core")
        if ("cores", key) in previous:
            core.setdefault("shadowsocks", deepcopy(previous["cores", key]))
    for key, item, secret in _secret_entries(incoming):
        old = previous.get(key, {})
        item.pop(f"{secret}_configured", None)
        item.pop(f"{secret}_fingerprint", None)
        if key[0] == "egresses":
            clear = item.pop("clear_password", False)
            if type(clear) is not bool:
                raise ValueError("proxy.egresses.clear_password must be a boolean")
            if clear:
                item.update(username=None, password=None)
                continue
            if item.get("username") in (None, "") and old.get("password"):
                item["username"] = old.get("username")
        value = item.get(secret)
        if value is None or isinstance(value, str) and not value.strip():
            if secret in old:
                item[secret] = old[secret]
            elif key[0] == "egresses":
                item[secret] = None
            else:
                item[secret] = ""
    return incoming


class ProxyReferenceConflict(ValueError):
    pass


def protect_proxy_deletions(raw: dict, previous: dict, core_ids: set[str]) -> None:
    cores = _object(raw.get("cores", {}), "proxy.cores")
    for key, core in previous.get("cores", {}).items():
        if key not in core_ids or key not in cores:
            if core.get("enabled") is True:
                raise ProxyReferenceConflict(f"disable proxy on Core {key} before removing it")
    for key in previous.get("cores", {}).keys() - core_ids:
        cores.pop(key, None)

    egresses = _entries(raw.get("egresses", []), "proxy.egresses")
    receivers = _entries(raw.get("receivers", []), "proxy.receivers")
    removed_egresses = {item["id"] for item in previous.get("egresses", [])} - egresses.keys()
    removed_receivers = {item["id"] for item in previous.get("receivers", [])} - receivers.keys()
    for core_id, core in cores.items():
        for slot in _entries(_object(core, "proxy core").get("slots", []), "proxy.slots", id_field="slot_id").values():
            if slot.get("egress_type") == "socks5" and slot.get("egress_id") in removed_egresses:
                raise ProxyReferenceConflict(f"proxy egress is still referenced by Core {core_id}, slot {slot['slot_id']}")
    for key, egress in egresses.items():
        if egress.get("receiver_id") in removed_receivers:
            raise ProxyReferenceConflict(f"proxy receiver is still referenced by egress {key}")


def proxy_references(proxy: ProxySettings) -> dict:
    egresses: dict[str, list] = {entry.id: [] for entry in proxy.egresses}
    receivers: dict[str, list] = {entry.id: [] for entry in proxy.receivers}
    for core_id, core in proxy.cores.items():
        for slot in core.slots:
            if slot.egress_type == "socks5":
                egresses[slot.egress_id].append({"core_id": core_id, "slot_id": slot.slot_id})
    for entry in proxy.egresses:
        if entry.receiver_id is not None:
            receivers[entry.receiver_id].append(entry.id)
    return {"egresses": egresses, "receivers": receivers}


def _gateway_receiver_payload(entry: ProxyReceiverConfig) -> dict:
    raw = asdict(entry)
    # Omit default "http" transport so an older running gateway can still parse desired_config.json
    # and accept Web UI gateway.restart during a rolling upgrade.
    if raw.get("transport") == "http":
        raw.pop("transport", None)
    return raw


def build_core_gateway_payload(app_config: AppConfig, core_id: str, config_version: str) -> dict:
    proxy = app_config.proxy
    core = proxy.cores[core_id]
    direct = {slot.egress_id for slot in core.slots if slot.egress_type == "direct"}
    socks = {slot.egress_id for slot in core.slots if slot.egress_type == "socks5"}
    raw = _core_raw(core)
    raw.pop("node_ports")
    raw.pop("ss_client_host")
    raw["direct_egresses"] = {entry["id"]: entry for entry in raw["direct_egresses"] if entry["id"] in direct}
    raw["socks5_egresses"] = {entry.id: asdict(entry) for entry in proxy.egresses if entry.id in socks}
    receiver_ids = {entry["receiver_id"] for entry in raw["socks5_egresses"].values()}
    raw["receivers"] = {entry.id: _gateway_receiver_payload(entry) for entry in proxy.receivers if entry.id in receiver_ids}
    return {**raw, "schema_version": proxy.schema_version, "core_id": core_id, "config_version": config_version}


def gateway_config_version(payload: dict) -> str:
    canonical = json.dumps({key: value for key, value in payload.items() if key != "config_version"},
                           sort_keys=True, separators=(",", ":"), allow_nan=False)
    return digest(_VERSION_KEY, canonical.encode("utf-8"), "sha256").hex()
