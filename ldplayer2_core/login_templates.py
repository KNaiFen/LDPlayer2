"""Reusable login action template models, validation, asset storage, and starter presets."""

from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import stat
from typing import Any
from uuid import uuid4

import cv2
import numpy as np

from .config import _ANDROID_PACKAGE_RE
from .config_recovery import atomic_write_bytes, serialize_json


TEMPLATE_SCHEMA_VERSION = 1
MAX_TEMPLATES = 100
MAX_STEPS_PER_TEMPLATE = 40
MAX_GUARDS_PER_TEMPLATE = 20
MAX_REMOTE_CHALLENGES_PER_TEMPLATE = 10
MAX_PRE_DETECT_TAPS = 6
MAX_ASSETS_PER_TEMPLATE = 30
MAX_ASSET_BYTES = 2 * 1024 * 1024
MAX_DISPATCH_ASSETS_B64_BYTES = 600 * 1024
MAX_PACKAGE_PATTERNS = 16

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
ASSET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
UNSET = object()

STEP_ACTIONS = frozenset({
    "wait",
    "wait_ui",
    "tap",
    "input_text",
    "keyevent",
    "pause_manual",
    "assert_success",
})
INTERFACE_LOCATOR_TYPES = frozenset({"ui", "image", "activity"})
LOCATOR_TYPES = INTERFACE_LOCATOR_TYPES | {"none", "coords"}
INPUT_SOURCES = frozenset({"username", "password", "literal"})
TIMEOUT_POLICIES = frozenset({"fail", "skip", "manual"})
KEYEVENT_ALIASES = {
    "back": 4,
    "home": 3,
    "enter": 66,
    "tab": 61,
    "del": 67,
    "app_switch": 187,
    "escape": 111,
}


class LoginTemplateError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _slugify_id(raw: str | None, fallback_prefix: str = "tpl") -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    if cleaned and TEMPLATE_ID_RE.fullmatch(cleaned):
        return cleaned
    return f"{fallback_prefix}_{uuid4().hex[:8]}"


def validate_template_id(template_id: str) -> str:
    value = str(template_id or "").strip()
    if not TEMPLATE_ID_RE.fullmatch(value):
        raise LoginTemplateError(
            "invalid_template_id",
            "模板 ID 仅允许小写字母、数字、下划线和连字符（1-48 字符）",
            422,
        )
    return value


def validate_asset_id(asset_id: str) -> str:
    value = str(asset_id or "").strip()
    if not ASSET_ID_RE.fullmatch(value):
        raise LoginTemplateError(
            "invalid_asset_id",
            "素材 ID 仅允许小写字母、数字、下划线和连字符（1-48 字符）",
            422,
        )
    return value


def normalize_asset_region(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4 or any(type(value) is not int for value in raw):
        raise LoginTemplateError("invalid_asset_region", "参考图默认区域必须为 [x1, y1, x2, y2] 整数坐标", 422)
    x1, y1, x2, y2 = raw
    if not (0 <= x1 < x2 <= 8192 and 0 <= y1 < y2 <= 8192):
        raise LoginTemplateError("invalid_asset_region", "参考图默认区域坐标范围无效", 422)
    return [x1, y1, x2, y2]


def _validate_package_patterns(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,，\r\n]+", raw) if p.strip()]
    elif isinstance(raw, list):
        parts = [str(p).strip() for p in raw if str(p).strip()]
    else:
        raise LoginTemplateError("invalid_game_packages", "适用游戏包名必须是字符串或列表", 422)
    if len(parts) > MAX_PACKAGE_PATTERNS:
        raise LoginTemplateError("invalid_game_packages", f"适用游戏包名最多配置 {MAX_PACKAGE_PATTERNS} 个", 422)
    deduped: list[str] = []
    for pkg in parts:
        if "*" in pkg:
            if not re.fullmatch(r"[A-Za-z0-9_.*-]{3,160}", pkg):
                raise LoginTemplateError("invalid_game_packages", f"游戏包名通配符无效：{pkg}", 422)
        elif not _ANDROID_PACKAGE_RE.fullmatch(pkg):
            raise LoginTemplateError("invalid_game_packages", f"游戏包名格式无效：{pkg}", 422)
        if pkg not in deduped:
            deduped.append(pkg)
    return deduped


def _as_int(value: Any, field: str, minimum: int, maximum: int, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if type(value) is bool or not isinstance(value, (int, float)):
        raise LoginTemplateError("invalid_field", f"字段 {field} 必须是整数", 422)
    num = int(round(value))
    if not minimum <= num <= maximum:
        raise LoginTemplateError("invalid_field", f"字段 {field} 超出范围（{minimum}-{maximum}）", 422)
    return num


def _as_float(value: Any, field: str, minimum: float, maximum: float, default: float | None = None) -> float:
    if value is None and default is not None:
        return default
    if type(value) is bool or not isinstance(value, (int, float)):
        raise LoginTemplateError("invalid_field", f"字段 {field} 必须是数值", 422)
    num = float(value)
    if not minimum <= num <= maximum:
        raise LoginTemplateError("invalid_field", f"字段 {field} 超出范围（{minimum}-{maximum}）", 422)
    return round(num, 3)


def normalize_locator(raw: Any, *, allow_none: bool = False, field_prefix: str = "locator") -> dict[str, Any]:
    if raw is None:
        if allow_none:
            return {"type": "none"}
        raise LoginTemplateError("invalid_locator", f"{field_prefix} 不能为空", 422)
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_locator", f"{field_prefix} 必须是对象", 422)
    ltype = str(raw.get("type") or ("none" if allow_none else "")).strip()
    if ltype not in LOCATOR_TYPES or (ltype == "none" and not allow_none):
        raise LoginTemplateError("invalid_locator", f"{field_prefix}.type 无效：{ltype}", 422)
    if ltype == "none":
        return {"type": "none"}
    if ltype == "coords":
        return {
            "type": "coords",
            "x": _as_int(raw.get("x"), f"{field_prefix}.x", 0, 8192),
            "y": _as_int(raw.get("y"), f"{field_prefix}.y", 0, 8192),
        }
    if ltype == "ui":
        out: dict[str, Any] = {"type": "ui"}
        for key in ("resource_id", "text", "text_contains", "content_desc", "class_name"):
            val = str(raw.get(key) or "").strip()
            if val:
                if len(val) > 200:
                    raise LoginTemplateError("invalid_locator", f"{field_prefix}.{key} 过长", 422)
                out[key] = val
        if len(out) == 1:
            raise LoginTemplateError(
                "invalid_locator",
                f"{field_prefix}（控件定位）至少需要填写 resource_id、text、text_contains、content_desc 或 class_name 之一",
                422,
            )
        if raw.get("index") is not None:
            out["index"] = _as_int(raw.get("index"), f"{field_prefix}.index", 0, 50)
        if raw.get("offset_x") is not None:
            out["offset_x"] = _as_int(raw.get("offset_x"), f"{field_prefix}.offset_x", -2000, 2000)
        if raw.get("offset_y") is not None:
            out["offset_y"] = _as_int(raw.get("offset_y"), f"{field_prefix}.offset_y", -2000, 2000)
        return out
    if ltype == "image":
        asset_id = validate_asset_id(str(raw.get("asset_id") or ""))
        out = {
            "type": "image",
            "asset_id": asset_id,
            "threshold": _as_float(raw.get("threshold"), f"{field_prefix}.threshold", 0.5, 0.99, default=0.82),
        }
        region = raw.get("region")
        if region is not None:
            if not isinstance(region, list) or len(region) != 4:
                raise LoginTemplateError("invalid_locator", f"{field_prefix}.region 必须为 [x1, y1, x2, y2]", 422)
            x1 = _as_int(region[0], f"{field_prefix}.region[0]", 0, 8192)
            y1 = _as_int(region[1], f"{field_prefix}.region[1]", 0, 8192)
            x2 = _as_int(region[2], f"{field_prefix}.region[2]", 1, 8192)
            y2 = _as_int(region[3], f"{field_prefix}.region[3]", 1, 8192)
            if x2 <= x1 or y2 <= y1:
                raise LoginTemplateError("invalid_locator", f"{field_prefix}.region 坐标范围无效", 422)
            out["region"] = [x1, y1, x2, y2]
        if raw.get("offset_x") is not None:
            out["offset_x"] = _as_int(raw.get("offset_x"), f"{field_prefix}.offset_x", -2000, 2000)
        if raw.get("offset_y") is not None:
            out["offset_y"] = _as_int(raw.get("offset_y"), f"{field_prefix}.offset_y", -2000, 2000)
        return out
    # activity
    activity_contains = str(raw.get("activity_contains") or "").strip()
    if not activity_contains or len(activity_contains) > 200:
        raise LoginTemplateError("invalid_locator", f"{field_prefix}.activity_contains 不能为空且不超过 200 字符", 422)
    return {"type": "activity", "activity_contains": activity_contains}


def normalize_step(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_step", f"第 {index + 1} 步必须是对象", 422)
    action = str(raw.get("action") or "").strip()
    if action not in STEP_ACTIONS:
        raise LoginTemplateError("invalid_step", f"第 {index + 1} 步动作类型无效：{action}", 422)
    raw_id = str(raw.get("id") or f"step_{index + 1}").strip()
    step_id = raw_id if STEP_ID_RE.fullmatch(raw_id) else f"step_{index + 1}_{uuid4().hex[:6]}"
    name = str(raw.get("name") or f"步骤 {index + 1}").strip()[:80]
    optional = bool(raw.get("optional", False))
    on_timeout = str(raw.get("on_timeout") or ("skip" if optional else "fail")).strip()
    if on_timeout not in TIMEOUT_POLICIES:
        raise LoginTemplateError("invalid_step", f"第 {index + 1} 步 on_timeout 无效：{on_timeout}", 422)
    if optional and on_timeout == "fail":
        on_timeout = "skip"
    step: dict[str, Any] = {
        "id": step_id,
        "name": name,
        "action": action,
        "enabled": bool(raw.get("enabled", True)),
        "optional": on_timeout == "skip",
        "on_timeout": on_timeout,
        "after_delay_seconds": _as_float(raw.get("after_delay_seconds"), "after_delay_seconds", 0.0, 30.0, default=0.5),
    }
    if raw.get("timeout_seconds") is not None:
        step["timeout_seconds"] = _as_float(raw.get("timeout_seconds"), "timeout_seconds", 1.0, 180.0)
    if action == "wait":
        step["duration_seconds"] = _as_float(raw.get("duration_seconds"), "duration_seconds", 0.1, 120.0, default=2.0)
        return step
    if action in ("wait_ui", "assert_success"):
        loc = normalize_locator(raw.get("locator"), allow_none=action == "assert_success",
                                field_prefix=f"steps[{index}].locator")
        if loc["type"] == "coords":
            raise LoginTemplateError("invalid_step", f"第 {index + 1} 步界面等待或成功校验不能使用纯坐标定位", 422)
        step["locator"] = loc
        return step
    if action == "tap":
        loc = normalize_locator(raw.get("locator"), allow_none=False, field_prefix=f"steps[{index}].locator")
        if loc["type"] == "activity":
            raise LoginTemplateError("invalid_step", f"第 {index + 1} 步点击动作不能使用 activity 定位器", 422)
        step["locator"] = loc
        return step
    if action == "input_text":
        source = str(raw.get("input_source") or "username").strip()
        if source not in INPUT_SOURCES:
            raise LoginTemplateError("invalid_step", f"第 {index + 1} 步 input_source 无效：{source}", 422)
        loc = normalize_locator(raw.get("locator"), allow_none=True, field_prefix=f"steps[{index}].locator")
        if loc["type"] == "activity":
            raise LoginTemplateError("invalid_step", f"第 {index + 1} 步输入动作不能使用 activity 定位器", 422)
        step["locator"] = loc
        step["input_source"] = source
        if source == "literal":
            literal = str(raw.get("literal_value") or "")
            if len(literal) > 256:
                raise LoginTemplateError("invalid_step", f"第 {index + 1} 步固定文本过长", 422)
            step["literal_value"] = literal
        step["clear_first"] = bool(raw.get("clear_first", True))
        step["hide_keyboard"] = bool(raw.get("hide_keyboard", False))
        return step
    if action == "keyevent":
        raw_key = raw.get("key")
        if isinstance(raw_key, int) and not isinstance(raw_key, bool) and 1 <= raw_key <= 300:
            step["key"] = str(raw_key)
        elif isinstance(raw_key, str) and (raw_key.strip().lower() in KEYEVENT_ALIASES or (
            raw_key.strip().isdigit() and 1 <= int(raw_key.strip()) <= 300
        )):
            step["key"] = raw_key.strip().lower()
        else:
            raise LoginTemplateError("invalid_step", f"第 {index + 1} 步按键无效：{raw_key}", 422)
        return step
    if action == "pause_manual":
        prompt = str(raw.get("manual_prompt") or "请在实时直播窗完成人工操作后点击继续").strip()[:240]
        step["manual_prompt"] = prompt or "请在实时直播窗完成人工操作后点击继续"
        return step


def normalize_guard(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_guard", f"第 {index + 1} 条异常守卫必须是对象", 422)
    raw_id = str(raw.get("id") or f"guard_{index + 1}").strip()
    guard_id = raw_id if STEP_ID_RE.fullmatch(raw_id) else f"guard_{index + 1}_{uuid4().hex[:6]}"
    name = str(raw.get("name") or f"异常守卫 {index + 1}").strip()[:80]
    prompt = str(raw.get("prompt") or f"命中异常规则「{name}」，请在直播窗人工处理后继续").strip()[:240]
    locator = normalize_locator(raw.get("locator"), allow_none=False, field_prefix=f"manual_guards[{index}].locator")
    if locator["type"] == "coords":
        raise LoginTemplateError("invalid_guard", f"第 {index + 1} 条异常守卫不能使用纯坐标定位", 422)
    return {
        "id": guard_id,
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "prompt": prompt,
        "locator": locator,
    }


def normalize_remote_challenge(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战必须是对象", 422)
    allowed_keys = {
        "id", "name", "enabled", "challenge_type", "locator", "input_locator", "submit_locator",
        "max_length", "digits_only", "timeout_seconds", "max_attempts", "clear_first",
        "after_delay_seconds", "prompt",
    }
    unknown_keys = set(raw) - allowed_keys
    if unknown_keys:
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战含未知字段", 422)
    rule_id_raw = raw.get("id")
    name_raw = raw.get("name")
    if not isinstance(rule_id_raw, str) or not isinstance(name_raw, str):
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 ID 和名称必须是字符串", 422)
    rule_id = rule_id_raw.strip()
    name = name_raw.strip()
    prompt = raw.get("prompt")
    if not STEP_ID_RE.fullmatch(rule_id) or not name or len(name) > 80:
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 ID 或名称无效", 422)
    if type(raw.get("enabled", True)) is not bool:
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 enabled 必须是布尔值", 422)
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.strip()) > 240:
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 prompt 必须为 1–240 字符", 422)
    if raw.get("challenge_type", "sms_otp") != "sms_otp":
        raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战类型无效", 422)
    for key, default in (("digits_only", True), ("clear_first", True)):
        if type(raw.get(key, default)) is not bool:
            raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 {key} 必须是布尔值", 422)
    for key in ("max_length", "timeout_seconds", "max_attempts"):
        if raw.get(key) is not None and type(raw[key]) is not int:
            raise LoginTemplateError("invalid_remote_challenge", f"第 {index + 1} 条远程挑战 {key} 必须是整数", 422)
    locator = normalize_locator(raw.get("locator"), allow_none=False,
                                field_prefix=f"remote_challenges[{index}].locator")
    if locator["type"] in {"none", "coords"}:
        raise LoginTemplateError("invalid_remote_challenge", "远程挑战定位不能使用 none 或 coords", 422)
    input_locator = normalize_locator(raw.get("input_locator"), allow_none=False,
                                      field_prefix=f"remote_challenges[{index}].input_locator")
    if input_locator["type"] == "none":
        raise LoginTemplateError("invalid_remote_challenge", "验证码输入定位不能使用 none", 422)
    submit_locator = None
    if raw.get("submit_locator") is not None:
        submit_locator = normalize_locator(raw["submit_locator"], allow_none=False,
                                           field_prefix=f"remote_challenges[{index}].submit_locator")
        if submit_locator["type"] == "none":
            raise LoginTemplateError("invalid_remote_challenge", "验证码提交定位不能使用 none", 422)
    return {
        "id": rule_id,
        "name": name,
        "enabled": raw.get("enabled", True),
        "challenge_type": "sms_otp",
        "locator": locator,
        "input_locator": input_locator,
        "submit_locator": submit_locator,
        "max_length": _as_int(raw.get("max_length"), "remote_challenge.max_length", 1, 32, default=6),
        "digits_only": raw.get("digits_only", True),
        "timeout_seconds": _as_int(raw.get("timeout_seconds"), "remote_challenge.timeout_seconds", 10, 300, default=120),
        "max_attempts": _as_int(raw.get("max_attempts"), "remote_challenge.max_attempts", 1, 5, default=3),
        "clear_first": raw.get("clear_first", True),
        "after_delay_seconds": _as_float(raw.get("after_delay_seconds"), "remote_challenge.after_delay_seconds", 0, 30, default=1.5),
        "prompt": prompt.strip(),
    }


def normalize_relogin_detection(raw: Any = None) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_relogin_detection", "重登检测必须是对象", 422)
    enabled = raw.get("enabled", False)
    policy = raw.get("on_detect_timeout", "fallback_start")
    if type(enabled) is not bool or policy not in ("fallback_start", "reboot"):
        raise LoginTemplateError("invalid_relogin_detection", "重登检测开关或超时策略无效", 422)
    result = {
        "enabled": enabled,
        "detect_timeout_seconds": _as_float(raw.get("detect_timeout_seconds"), "detect_timeout_seconds", 5, 300, 30),
        "poll_interval_seconds": _as_float(raw.get("poll_interval_seconds"), "poll_interval_seconds", 0.5, 5, 1.5),
        "pre_tap_cooldown_seconds": _as_float(
            raw.get("pre_tap_cooldown_seconds"), "pre_tap_cooldown_seconds", 0.5, 30, 2.5,
        ),
        "pre_tap_max_triggers": _as_int(raw.get("pre_tap_max_triggers"), "pre_tap_max_triggers", 1, 30, 6),
        "on_detect_timeout": policy,
    }
    for key in ("logged_in_locators", "logged_out_locators"):
        locators = raw.get(key, [])
        if not isinstance(locators, list) or len(locators) > 8:
            raise LoginTemplateError("invalid_relogin_detection", f"{key} 必须是列表且最多包含 8 条定位条件", 422)
        normalized = [normalize_locator(loc, allow_none=False, field_prefix=key) for loc in locators]
        if any(loc["type"] == "coords" for loc in normalized):
            raise LoginTemplateError("invalid_relogin_detection", "重登检测不能使用坐标定位", 422)
        result[key] = normalized
    raw_pre_taps = raw.get("pre_detect_taps", [])
    if raw_pre_taps is None:
        raw_pre_taps = []
    if not isinstance(raw_pre_taps, list) or len(raw_pre_taps) > MAX_PRE_DETECT_TAPS:
        raise LoginTemplateError(
            "invalid_relogin_detection",
            f"pre_detect_taps 必须是列表且最多包含 {MAX_PRE_DETECT_TAPS} 条前置点击",
            422,
        )
    normalized_pre_taps = [normalize_locator(loc, allow_none=False, field_prefix="pre_detect_taps") for loc in raw_pre_taps]
    if any(loc["type"] == "activity" for loc in normalized_pre_taps):
        raise LoginTemplateError("invalid_relogin_detection", "检测前自动点击不能使用 activity 定位", 422)
    result["pre_detect_taps"] = normalized_pre_taps
    if enabled and (not result["logged_out_locators"] or (policy == "reboot" and not result["logged_in_locators"])):
        raise LoginTemplateError("invalid_relogin_detection", "须配置掉登录定位；超时重启还须配置已登录定位", 422)
    return result


def normalize_login_template(
    raw: dict[str, Any],
    *,
    template_id: str | None = None,
    existing_created_at: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise LoginTemplateError("invalid_template", "登号模板必须是 JSON 对象", 422)
    name = str(raw.get("name") or "").strip()[:80]
    if not name:
        raise LoginTemplateError("invalid_template", "模板名称不能为空", 422)
    tid = validate_template_id(template_id if template_id is not None else _slugify_id(raw.get("id") or name))
    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_STEPS_PER_TEMPLATE:
        raise LoginTemplateError(
            "invalid_template",
            f"模板必须包含 1 到 {MAX_STEPS_PER_TEMPLATE} 个动作步骤",
            422,
        )
    steps = [normalize_step(item, idx) for idx, item in enumerate(raw_steps)]
    raw_guards = raw.get("manual_guards") or []
    if not isinstance(raw_guards, list) or len(raw_guards) > MAX_GUARDS_PER_TEMPLATE:
        raise LoginTemplateError(
            "invalid_template",
            f"异常守卫最多配置 {MAX_GUARDS_PER_TEMPLATE} 条",
            422,
        )
    guards = [normalize_guard(item, idx) for idx, item in enumerate(raw_guards)]
    raw_challenges = raw.get("remote_challenges", [])
    if not isinstance(raw_challenges, list) or len(raw_challenges) > MAX_REMOTE_CHALLENGES_PER_TEMPLATE:
        raise LoginTemplateError("invalid_template", f"远程挑战最多配置 {MAX_REMOTE_CHALLENGES_PER_TEMPLATE} 条", 422)
    challenges = [normalize_remote_challenge(item, idx) for idx, item in enumerate(raw_challenges)]
    if len({item["id"] for item in challenges}) != len(challenges):
        raise LoginTemplateError("invalid_template", "远程挑战 ID 不能重复", 422)
    now = _utc_now()
    return {
        "schema_version": TEMPLATE_SCHEMA_VERSION,
        "id": tid,
        "name": name,
        "description": str(raw.get("description") or "").strip()[:300],
        "game_packages": _validate_package_patterns(raw.get("game_packages")),
        "base_width": _as_int(raw.get("base_width"), "base_width", 320, 4096, default=1280),
        "base_height": _as_int(raw.get("base_height"), "base_height", 320, 4096, default=720),
        "launch_game": bool(raw.get("launch_game", True)),
        "force_stop_before_launch": bool(raw.get("force_stop_before_launch", True)),
        "step_timeout_seconds": _as_float(raw.get("step_timeout_seconds"), "step_timeout_seconds", 3.0, 120.0, default=25.0),
        "manual_timeout_seconds": _as_int(raw.get("manual_timeout_seconds"), "manual_timeout_seconds", 60, 3600, default=900),
        "settle_seconds": _as_float(raw.get("settle_seconds"), "settle_seconds", 0.0, 30.0, default=5.0),
        "steps": steps,
        "manual_guards": guards,
        "remote_challenges": challenges,
        "relogin_detection": normalize_relogin_detection(raw.get("relogin_detection")),
        "created_at": existing_created_at or str(raw.get("created_at") or now),
        "updated_at": now,
    }


def _detect_asset_ids(detection: dict[str, Any]) -> set[str]:
    return {loc["asset_id"] for key in ("pre_detect_taps", "logged_in_locators", "logged_out_locators")
            for loc in detection.get(key, ()) if loc["type"] == "image"}


def referenced_asset_ids(template: dict[str, Any]) -> set[str]:
    return _detect_asset_ids(template.get("relogin_detection") or {}) | {
        loc["asset_id"]
        for key in ("steps", "manual_guards") for item in (template.get(key) or ())
        if isinstance(loc := item.get("locator"), dict) and loc.get("type") == "image"
        and isinstance(loc.get("asset_id"), str)
    } | {
        loc["asset_id"]
        for item in (template.get("remote_challenges") or ())
        for key in ("locator", "input_locator", "submit_locator")
        if isinstance(loc := item.get(key), dict) and loc.get("type") == "image"
        and isinstance(loc.get("asset_id"), str)
    }


def build_official_starter_template(template_id: str = "cjhwy_official") -> dict[str, Any]:
    """Return an editable starter skeleton for the official server (com.tanyu.cjhwy)."""
    return normalize_login_template(
        {
            "id": template_id,
            "name": "超进化物语 - 官服（起手模板）",
            "description": "官服通用登号步骤骨架；请在在线节点打开游戏未登录页后，用编辑器顶部的「从在线节点抓屏取点」补齐各步骤坐标/控件或参考图。",
            "game_packages": ["com.tanyu.cjhwy"],
            "base_width": 1280,
            "base_height": 720,
            "launch_game": True,
            "force_stop_before_launch": True,
            "step_timeout_seconds": 25,
            "manual_timeout_seconds": 900,
            "settle_seconds": 5,
            "relogin_detection": {
                "enabled": False,
                "logged_in_locators": [{"type": "ui", "text_contains": text} for text in ("进入游戏", "主城")],
                "logged_out_locators": [{"type": "ui", "text_contains": text} for text in ("账号", "密码")],
            },
            "steps": [
                {
                    "id": "wait_boot",
                    "name": "等待游戏冷启动加载",
                    "action": "wait",
                    "duration_seconds": 8,
                    "after_delay_seconds": 0.5,
                },
                {
                    "id": "agree_privacy",
                    "name": "同意隐私/用户协议（可选）",
                    "action": "tap",
                    "optional": True,
                    "on_timeout": "skip",
                    "timeout_seconds": 6,
                    "locator": {"type": "ui", "text_contains": "同意"},
                    "after_delay_seconds": 1.0,
                },
                {
                    "id": "open_account_login",
                    "name": "进入账号密码登录页",
                    "action": "tap",
                    "on_timeout": "manual",
                    "timeout_seconds": 15,
                    "locator": {"type": "ui", "text_contains": "账号"},
                    "after_delay_seconds": 1.0,
                },
                {
                    "id": "input_username",
                    "name": "输入游戏账号",
                    "action": "input_text",
                    "input_source": "username",
                    "clear_first": True,
                    "on_timeout": "manual",
                    "locator": {"type": "ui", "class_name": "android.widget.EditText", "index": 0},
                    "after_delay_seconds": 0.5,
                },
                {
                    "id": "input_password",
                    "name": "输入游戏密码",
                    "action": "input_text",
                    "input_source": "password",
                    "clear_first": True,
                    "hide_keyboard": True,
                    "on_timeout": "manual",
                    "locator": {"type": "ui", "class_name": "android.widget.EditText", "index": 1},
                    "after_delay_seconds": 0.5,
                },
                {
                    "id": "submit_login",
                    "name": "点击登录按钮",
                    "action": "tap",
                    "on_timeout": "manual",
                    "locator": {"type": "ui", "text": "登录"},
                    "after_delay_seconds": 2.0,
                },
                {
                    "id": "enter_game",
                    "name": "点击进入游戏",
                    "action": "tap",
                    "on_timeout": "manual",
                    "timeout_seconds": 25,
                    "locator": {"type": "ui", "text_contains": "进入游戏"},
                    "after_delay_seconds": 3.0,
                },
                {
                    "id": "verify_entered",
                    "name": "等待进入主城（或人工确认已登进游戏）",
                    "action": "assert_success",
                    "on_timeout": "manual",
                    "timeout_seconds": 25,
                    "locator": {"type": "ui", "text_contains": "主城"},
                    "after_delay_seconds": 0.5,
                },
            ],
            "manual_guards": [
                {
                    "id": "guard_captcha",
                    "name": "图形/滑块/短信验证码",
                    "prompt": "检测到验证码或安全验证弹窗，请在直播窗手工完成验证后点「继续执行」",
                    "locator": {"type": "ui", "text_contains": "验证码"},
                },
                {
                    "id": "guard_realname",
                    "name": "实名认证弹窗",
                    "prompt": "检测到实名认证提示，请在直播窗手工处理后继续",
                    "locator": {"type": "ui", "text_contains": "实名"},
                },
                {
                    "id": "guard_wrong_pwd",
                    "name": "账号或密码错误",
                    "prompt": "检测到账号或密码错误提示，请在直播窗确认或取消后重新输入凭据",
                    "locator": {"type": "ui", "text_contains": "密码错误"},
                },
            ],
        },
        template_id=template_id,
    )


def _ensure_regular_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise LoginTemplateError("template_storage_unsafe", "登号模板目录不能是符号链接或重解析点", 500)
    return path


def _validate_png_bytes(data: bytes) -> tuple[int, int]:
    if not data or len(data) > MAX_ASSET_BYTES:
        raise LoginTemplateError("invalid_asset", f"参考图大小必须在 1 字节到 {MAX_ASSET_BYTES // 1024} KB 之间", 422)
    if not data.startswith(PNG_SIGNATURE):
        raise LoginTemplateError("invalid_asset", "参考图必须是合法的 PNG 图片", 422)
    arr = np.frombuffer(data, dtype=np.uint8)
    decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if decoded is None:
        raise LoginTemplateError("invalid_asset", "无法解码参考图 PNG 内容", 422)
    height, width = decoded.shape[:2]
    if width < 4 or height < 4 or width > 4096 or height > 4096:
        raise LoginTemplateError("invalid_asset", "参考图尺寸必须在 4×4 到 4096×4096 之间", 422)
    if float(np.max(decoded.astype(np.float32).std(axis=(0, 1)))) < 1.5:
        raise LoginTemplateError(
            "invalid_asset",
            "参考图为纯色或几乎无视觉特征，OpenCV 匹配会误命中，请框选包含清晰文字或图标的区域",
            422,
        )
    return int(width), int(height)


def validate_template_executable(template: dict[str, Any]) -> None:
    """Reject hollow draft templates that would trivially report ok=True without any action or check."""
    enabled_steps = [step for step in (template.get("steps") or ()) if step.get("enabled", True)]
    if not enabled_steps:
        raise LoginTemplateError("template_not_executable", "登号模板没有已启用的步骤，无法执行", 409)
    has_interactive_or_evidence = False
    for step in enabled_steps:
        action = step.get("action")
        on_timeout = step.get("on_timeout") or ("skip" if step.get("optional") else "fail")
        if action in ("wait_ui", "assert_success"):
            loc = step.get("locator") or {}
            step_name = step.get("name") or step.get("id")
            label = "等待界面" if action == "wait_ui" else "成功校验"
            if not isinstance(loc, dict) or loc.get("type") not in INTERFACE_LOCATOR_TYPES:
                raise LoginTemplateError(
                    "template_not_executable", f"{label}步骤「{step_name}」必须配置控件、参考图或 Activity 定位", 409,
                )
            if action == "assert_success" and on_timeout == "skip":
                raise LoginTemplateError(
                    "template_not_executable",
                    f"成功校验步骤「{step_name}」不能设为超时跳过",
                    409,
                )
            has_interactive_or_evidence |= on_timeout != "skip"
        elif action == "pause_manual":
            has_interactive_or_evidence = True
        elif action in ("tap", "input_text") and on_timeout != "skip":
            has_interactive_or_evidence = True
    if not has_interactive_or_evidence:
        raise LoginTemplateError(
            "template_not_executable",
            "登号模板尚未配置任何非跳过的点击/输入/界面校验或人工确认步骤，请先在「登号模板」完善后再执行",
            409,
        )


def validate_template_for_unattended_relogin(template: dict[str, Any]) -> None:
    validate_template_executable(template)
    detection = normalize_relogin_detection(template.get("relogin_detection"))
    if not detection["enabled"]:
        raise LoginTemplateError("template_relogin_not_executable", "登号模板尚未启用重登检测", 409)
    enabled_actions = {step["action"] for step in template["steps"] if step.get("enabled", True)}
    if "pause_manual" in enabled_actions:
        raise LoginTemplateError("template_relogin_not_executable", "无人值守重登不能包含已启用的人工暂停步骤", 409)
    if "assert_success" not in enabled_actions:
        raise LoginTemplateError("template_relogin_not_executable", "无人值守重登须包含不可跳过的界面成功校验", 409)


def validate_template_for_auto_verification(template: dict[str, Any]) -> None:
    validate_template_executable(template)
    enabled_steps = [step for step in template.get("steps", ()) if step.get("enabled", True)]
    if any(step["action"] == "pause_manual" for step in enabled_steps):
        raise LoginTemplateError("template_auto_verification_invalid", "自动验证模板不能包含已启用的人工暂停步骤", 409)
    if not any(step["action"] == "assert_success" and step.get("on_timeout") != "skip"
               and step.get("locator", {}).get("type") in INTERFACE_LOCATOR_TYPES for step in enabled_steps):
        raise LoginTemplateError("template_auto_verification_invalid", "自动验证须配置不可跳过的界面成功校验", 409)


class LoginTemplateStore:
    """Atomic JSON + PNG asset store for multi-channel login action templates."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.index_path = self.root / "templates.json"
        self.assets_root = self.root / "assets"

    def _read_all(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.exists():
            return {}
        try:
            raw = json.loads(self.index_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise LoginTemplateError("template_store_corrupted", f"读取登号模板库失败：{error}", 500) from error
        items = raw.get("templates") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return {}
        return {str(k): {**v, "relogin_detection": normalize_relogin_detection(v.get("relogin_detection"))}
                for k, v in items.items() if isinstance(v, dict)}

    def _write_all(self, templates: dict[str, dict[str, Any]]) -> None:
        _ensure_regular_dir(self.root)
        payload = {"schema_version": TEMPLATE_SCHEMA_VERSION, "templates": templates}
        atomic_write_bytes(self.index_path, serialize_json(payload))

    def _asset_dir(self, template_id: str, *, create: bool = False) -> Path:
        tid = validate_template_id(template_id)
        if create:
            _ensure_regular_dir(self.assets_root)
            return _ensure_regular_dir(self.assets_root / tid)
        return self.assets_root / tid

    def _asset_meta_path(self, template_id: str) -> Path:
        return self._asset_dir(template_id) / "manifest.json"

    def _read_asset_meta(self, template_id: str) -> dict[str, dict[str, Any]]:
        path = self._asset_meta_path(template_id)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_asset_meta(self, template_id: str, meta: dict[str, dict[str, Any]]) -> None:
        asset_dir = self._asset_dir(template_id, create=True)
        atomic_write_bytes(asset_dir / "manifest.json", serialize_json(meta))

    def list_assets(self, template_id: str) -> list[dict[str, Any]]:
        tid = validate_template_id(template_id)
        asset_dir = self._asset_dir(tid)
        if not asset_dir.is_dir():
            return []
        meta = self._read_asset_meta(tid)
        items: list[dict[str, Any]] = []
        for png_path in sorted(asset_dir.glob("*.png")):
            aid = png_path.stem
            if not ASSET_ID_RE.fullmatch(aid):
                continue
            info = meta.get(aid) if isinstance(meta.get(aid), dict) else {}
            size = png_path.stat().st_size
            try:
                default_region = normalize_asset_region(info.get("default_region"))
            except LoginTemplateError:
                default_region = None
            items.append({
                "asset_id": aid,
                "label": str(info.get("label") or aid),
                "width": info.get("width"),
                "height": info.get("height"),
                "size_bytes": size,
                "sha256": info.get("sha256"),
                "created_at": info.get("created_at"),
                "default_region": default_region,
            })
        return items

    def list_templates(self) -> list[dict[str, Any]]:
        templates = self._read_all()
        result = []
        for tid, tpl in templates.items():
            assets = self.list_assets(tid)
            result.append({**deepcopy(tpl), "assets": assets})
        result.sort(key=lambda item: (str(item.get("updated_at") or ""), str(item.get("id") or "")), reverse=True)
        return result

    def get_template(self, template_id: str) -> dict[str, Any] | None:
        tid = validate_template_id(template_id)
        tpl = self._read_all().get(tid)
        if tpl is None:
            return None
        return {**deepcopy(tpl), "assets": self.list_assets(tid)}

    def create_template(self, raw: dict[str, Any]) -> dict[str, Any]:
        templates = self._read_all()
        if len(templates) >= MAX_TEMPLATES:
            raise LoginTemplateError("template_limit_reached", f"最多创建 {MAX_TEMPLATES} 套登号模板", 409)
        requested_id = raw.get("id")
        if requested_id:
            tid = validate_template_id(str(requested_id))
        else:
            base_id = _slugify_id(raw.get("name"), "login")
            tid = base_id
            while tid in templates:
                tid = f"{base_id[:38]}_{uuid4().hex[:6]}"
        if tid in templates:
            raise LoginTemplateError("template_already_exists", f"模板 ID 已存在：{tid}", 409)
        normalized = normalize_login_template(raw, template_id=tid)
        templates[tid] = normalized
        self._write_all(templates)
        return {**deepcopy(normalized), "assets": self.list_assets(tid)}

    def update_template(self, template_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        tid = validate_template_id(template_id)
        templates = self._read_all()
        existing = templates.get(tid)
        if existing is None:
            raise LoginTemplateError("template_not_found", f"找不到登号模板：{tid}", 404)
        normalized = normalize_login_template(
            raw,
            template_id=tid,
            existing_created_at=str(existing.get("created_at") or ""),
        )
        templates[tid] = normalized
        self._write_all(templates)
        return {**deepcopy(normalized), "assets": self.list_assets(tid)}

    def delete_template(self, template_id: str) -> bool:
        tid = validate_template_id(template_id)
        templates = self._read_all()
        if tid not in templates:
            return False
        del templates[tid]
        self._write_all(templates)
        asset_dir = self._asset_dir(tid)
        if asset_dir.is_dir():
            shutil.rmtree(asset_dir, ignore_errors=True)
        return True

    def duplicate_template(self, template_id: str, *, new_name: str | None = None, new_id: str | None = None) -> dict[str, Any]:
        tid = validate_template_id(template_id)
        templates = self._read_all()
        source = templates.get(tid)
        if source is None:
            raise LoginTemplateError("template_not_found", f"找不到源登号模板：{tid}", 404)
        if len(templates) >= MAX_TEMPLATES:
            raise LoginTemplateError("template_limit_reached", f"最多创建 {MAX_TEMPLATES} 套登号模板", 409)
        target_name = str(new_name or f"{source['name']}（副本）").strip()[:80]
        if new_id:
            target_id = validate_template_id(new_id)
        else:
            stem = tid[:38]
            target_id = f"{stem}_{uuid4().hex[:6]}"
        if target_id in templates:
            raise LoginTemplateError("template_already_exists", f"模板 ID 已存在：{target_id}", 409)
        copied = normalize_login_template({**deepcopy(source), "id": target_id, "name": target_name}, template_id=target_id)
        templates[target_id] = copied
        self._write_all(templates)
        src_assets = self._asset_dir(tid)
        if src_assets.is_dir():
            dst_assets = self._asset_dir(target_id, create=True)
            for item in src_assets.iterdir():
                if item.is_file() and (item.suffix == ".png" or item.name == "manifest.json"):
                    atomic_write_bytes(dst_assets / item.name, item.read_bytes())
        return {**deepcopy(copied), "assets": self.list_assets(target_id)}

    def save_asset(
        self,
        template_id: str,
        png_bytes: bytes,
        *,
        asset_id: str | None = None,
        label: str | None = None,
        default_region: list[int] | None = None,
    ) -> dict[str, Any]:
        tid = validate_template_id(template_id)
        if tid not in self._read_all():
            raise LoginTemplateError("template_not_found", f"找不到登号模板：{tid}", 404)
        region = normalize_asset_region(default_region)
        width, height = _validate_png_bytes(png_bytes)
        existing_assets = self.list_assets(tid)
        aid = validate_asset_id(asset_id) if asset_id else f"img_{uuid4().hex[:10]}"
        existing_ids = {item["asset_id"] for item in existing_assets}
        if aid not in existing_ids and len(existing_ids) >= MAX_ASSETS_PER_TEMPLATE:
            raise LoginTemplateError("asset_limit_reached", f"单个模板最多保存 {MAX_ASSETS_PER_TEMPLATE} 张参考图", 409)
        asset_dir = self._asset_dir(tid, create=True)
        digest = sha256(png_bytes).hexdigest()
        atomic_write_bytes(asset_dir / f"{aid}.png", png_bytes)
        meta = self._read_asset_meta(tid)
        entry = {
            "asset_id": aid,
            "label": str(label or aid).strip()[:64] or aid,
            "width": width,
            "height": height,
            "size_bytes": len(png_bytes),
            "sha256": digest,
            "created_at": _utc_now(),
            "default_region": region,
        }
        meta[aid] = entry
        self._write_asset_meta(tid, meta)
        return entry

    def update_asset_metadata(
        self,
        template_id: str,
        asset_id: str,
        *,
        label: Any = UNSET,
        default_region: Any = UNSET,
    ) -> dict[str, Any]:
        tid = validate_template_id(template_id)
        aid = validate_asset_id(asset_id)
        if tid not in self._read_all():
            raise LoginTemplateError("template_not_found", f"找不到登号模板：{tid}", 404)
        if self.read_asset_bytes(tid, aid) is None:
            raise LoginTemplateError("asset_not_found", f"找不到参考图素材：{aid}", 404)
        if label is UNSET and default_region is UNSET:
            return next(item for item in self.list_assets(tid) if item["asset_id"] == aid)
        meta = self._read_asset_meta(tid)
        entry = meta.get(aid) if isinstance(meta.get(aid), dict) else {}
        if label is not UNSET:
            entry["label"] = str(label or aid).strip()[:64] or aid
        if default_region is not UNSET:
            entry["default_region"] = normalize_asset_region(default_region)
        meta[aid] = entry
        self._write_asset_meta(tid, meta)
        return next(item for item in self.list_assets(tid) if item["asset_id"] == aid)

    def read_asset_bytes(self, template_id: str, asset_id: str) -> bytes | None:
        tid = validate_template_id(template_id)
        aid = validate_asset_id(asset_id)
        path = self._asset_dir(tid) / f"{aid}.png"
        if not path.is_file():
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise LoginTemplateError("template_storage_unsafe", "参考图文件不安全", 500)
        return path.read_bytes()

    def delete_asset(self, template_id: str, asset_id: str) -> bool:
        tid = validate_template_id(template_id)
        aid = validate_asset_id(asset_id)
        template = self._read_all().get(tid)
        if template is not None and aid in referenced_asset_ids(template):
            raise LoginTemplateError(
                "asset_in_use", "该参考图仍被模板步骤或检测规则引用，请先解除引用并保存后再删除", 409,
            )
        path = self._asset_dir(tid) / f"{aid}.png"
        removed = False
        if path.is_file():
            path.unlink()
            removed = True
        meta = self._read_asset_meta(tid)
        if aid in meta:
            del meta[aid]
            self._write_asset_meta(tid, meta)
            removed = True
        return removed

    def build_execution_bundle(self, template_id: str) -> dict[str, Any]:
        """Package a template with only its referenced PNG assets encoded in base64 for Core dispatch."""
        tpl = self.get_template(template_id)
        if tpl is None:
            raise LoginTemplateError("template_not_found", f"找不到登号模板：{template_id}", 404)
        validate_template_executable(tpl)
        clean_tpl = {k: v for k, v in tpl.items() if k != "assets"}
        return {"template": clean_tpl, "assets_b64": self._bundle_assets(tpl["id"], referenced_asset_ids(tpl))}

    def build_detect_bundle(self, template_id: str) -> dict[str, Any]:
        tpl = self.get_template(template_id)
        if tpl is None:
            raise LoginTemplateError("template_not_found", "找不到登号模板", 404)
        detection = tpl["relogin_detection"]
        return {
            "template_id": tpl["id"], "template_name": tpl["name"], "updated_at": tpl["updated_at"],
            "game_packages": tpl["game_packages"], "base_width": tpl["base_width"], "base_height": tpl["base_height"],
            "relogin_detection": detection, "assets_b64": self._bundle_assets(tpl["id"], _detect_asset_ids(detection)),
        }

    def _bundle_assets(self, template_id: str, refs: set[str]) -> dict[str, str]:
        assets_b64: dict[str, str] = {}
        missing: list[str] = []
        total_b64_bytes = 0
        for aid in sorted(refs):
            raw = self.read_asset_bytes(template_id, aid)
            if raw is None:
                missing.append(aid)
            else:
                encoded = base64.b64encode(raw).decode("ascii")
                total_b64_bytes += len(encoded)
                assets_b64[aid] = encoded
        if missing:
            raise LoginTemplateError(
                "template_assets_missing",
                f"登号模板缺少参考图素材：{', '.join(missing)}",
                409,
            )
        if total_b64_bytes > MAX_DISPATCH_ASSETS_B64_BYTES:
            raise LoginTemplateError(
                "template_assets_payload_too_large",
                f"模板引用的参考图总编码体积（{total_b64_bytes // 1024} KB）超过单次派发上限（{MAX_DISPATCH_ASSETS_B64_BYTES // 1024} KB），请裁剪更紧凑的按钮/图标区域",
                409,
            )
        return assets_b64

    def export_template_bundle(self, template_id: str) -> dict[str, Any]:
        tpl = self.get_template(template_id)
        if tpl is None:
            raise LoginTemplateError("template_not_found", f"找不到登号模板：{template_id}", 404)
        assets_out: list[dict[str, Any]] = []
        for meta in tpl["assets"]:
            raw = self.read_asset_bytes(tpl["id"], meta["asset_id"])
            if raw is None:
                continue
            assets_out.append({
                "asset_id": meta["asset_id"],
                "label": meta.get("label") or meta["asset_id"],
                "png_base64": base64.b64encode(raw).decode("ascii"),
                "default_region": meta.get("default_region"),
            })
        clean_tpl = {k: v for k, v in tpl.items() if k != "assets"}
        return {
            "schema_version": TEMPLATE_SCHEMA_VERSION,
            "kind": "ldp_login_template_bundle",
            "exported_at": _utc_now(),
            "template": clean_tpl,
            "assets": assets_out,
        }

    def import_template_bundle(self, bundle: dict[str, Any], *, overwrite: bool = False) -> dict[str, Any]:
        if not isinstance(bundle, dict):
            raise LoginTemplateError("invalid_bundle", "导入文件必须是 JSON 对象", 422)
        raw_tpl = bundle.get("template") if "template" in bundle and isinstance(bundle["template"], dict) else bundle
        raw_assets = bundle.get("assets") if isinstance(bundle.get("assets"), list) else []
        if len(raw_assets) > MAX_ASSETS_PER_TEMPLATE:
            raise LoginTemplateError("asset_limit_reached", f"导入素材超过上限 {MAX_ASSETS_PER_TEMPLATE} 张", 422)
        decoded_assets: list[tuple[str, str, bytes, list[int] | None]] = []
        for idx, item in enumerate(raw_assets):
            if not isinstance(item, dict):
                raise LoginTemplateError("invalid_bundle", f"第 {idx + 1} 个素材项无效", 422)
            aid = validate_asset_id(str(item.get("asset_id") or ""))
            label = str(item.get("label") or aid).strip()[:64] or aid
            default_region = normalize_asset_region(item.get("default_region"))
            b64 = str(item.get("png_base64") or "").strip()
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except (ValueError, TypeError) as error:
                raise LoginTemplateError("invalid_asset", f"素材 {aid} 的 Base64 数据无效", 422) from error
            _validate_png_bytes(raw_bytes)
            decoded_assets.append((aid, label, raw_bytes, default_region))

        templates = self._read_all()
        candidate_id = _slugify_id(raw_tpl.get("id") or raw_tpl.get("name"), "login")
        if candidate_id in templates:
            if overwrite:
                created = self.update_template(candidate_id, raw_tpl)
            else:
                unique_id = f"{candidate_id[:38]}_{uuid4().hex[:6]}"
                created = self.create_template({**raw_tpl, "id": unique_id})
        else:
            created = self.create_template({**raw_tpl, "id": candidate_id})

        for aid, label, raw_bytes, default_region in decoded_assets:
            self.save_asset(created["id"], raw_bytes, asset_id=aid, label=label, default_region=default_region)
        return self.get_template(created["id"]) or created
