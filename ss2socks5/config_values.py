from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


DEFAULT_PUBLIC_IP_URLS: tuple[str, ...] = (
    "https://api4.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://v4.ident.me",
)


def ddns_v2_api_path(api_path: str) -> str:
    return "/" + "/".join([part for part in api_path.split("/") if part] + ["v2"])


def load_json_object(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    with config_path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("config root must be an object")
    return raw


def _parse_optional_object(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _parse_string_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be an array")
    values = tuple(str(item).strip() for item in value)
    if any(not item for item in values):
        raise ValueError(f"{name} must not contain empty values")
    return values


def _parse_port(value: Any, name: str) -> int:
    if value is None:
        raise ValueError(f"{name} is required")
    port = _parse_int(value, name)
    if port < 1 or port > 65535:
        raise ValueError(f"{name} must be between 1 and 65535")
    return port


def _parse_optional_port(value: Any, name: str) -> int | None:
    if value is None or value == "":
        return None
    return _parse_port(value, name)


def _parse_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        signless = text[1:] if text[:1] in {"+", "-"} else text
        if signless.isdecimal():
            return int(text, 10)
    raise ValueError(f"{name} must be an integer")


def _parse_float(value: Any, name: str) -> float:
    try:
        number = float(value)
        if not isinstance(value, bool) and math.isfinite(number):
            return number
        raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
