"""Data-driven automated game login runner, UI snapshot capture, and template matching."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
from time import monotonic
from typing import Any, Awaitable, Callable
from uuid import uuid4
import xml.etree.ElementTree as ET

import cv2
import numpy as np

from .boot_flow import _parse_pm_packages, _parse_resolved_activity, _resolve_game_package
from .config import parse_game_package_patterns
from .guest_maintenance import GuestMaintenance
from .login_templates import INTERFACE_LOCATOR_TYPES, KEYEVENT_ALIASES, LoginTemplateError, validate_template_executable
from .utils import CommandExecutionError, CommandTimeoutError, async_run_exec


BOUNDS_RE = re.compile(r"^\[(\d+),(\d+)\]\[(\d+),(\d+)\]$")
CURRENT_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^\r\n]*?\s+([A-Za-z0-9_.]+/[A-Za-z0-9_.$]+)\}")
FOCUSED_APP_RE = re.compile(r"mFocusedApp=[^\r\n]*?\s+([A-Za-z0-9_.]+/[A-Za-z0-9_.$]+)\b")
CLEAR_TEXT_DEL_COUNT = 32
UI_POLL_INTERVAL_SECONDS = 1.0
MAX_UI_NODES_RETURNED = 300
class LoginAutomationError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def parse_bounds(raw: str | None) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    match = BOUNDS_RE.fullmatch(raw.strip())
    if not match:
        return None
    x1, y1, x2, y2 = (int(match.group(i)) for i in range(1, 5))
    if x2 < x1 or y2 < y1:
        return None
    return x1, y1, x2, y2


def parse_uiautomator_xml(xml_text: str, *, strict: bool = False) -> list[dict[str, Any]]:
    text = str(xml_text or "").strip()
    if not text:
        if strict:
            raise LoginAutomationError("ui_unavailable", "无法读取客机控件树")
        return []
    start = text.find("<")
    if start > 0:
        text = text[start:]
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        if strict:
            raise LoginAutomationError("ui_unavailable", "无法读取客机控件树") from None
        return []
    nodes: list[dict[str, Any]] = []
    for elem in root.iter("node"):
        bounds = parse_bounds(elem.attrib.get("bounds"))
        if bounds is None:
            continue
        x1, y1, x2, y2 = bounds
        if x2 <= x1 or y2 <= y1:
            continue
        rid = str(elem.attrib.get("resource-id") or "").strip()
        label = str(elem.attrib.get("text") or "").strip()
        desc = str(elem.attrib.get("content-desc") or "").strip()
        cls = str(elem.attrib.get("class") or "").strip()
        clickable = elem.attrib.get("clickable") == "true"
        focusable = elem.attrib.get("focusable") == "true"
        enabled = elem.attrib.get("enabled", "true") != "false"
        # Skip pure empty container frames that carry no interactive or textual value.
        if not (rid or label or desc or clickable or focusable or "EditText" in cls or "Button" in cls):
            continue
        nodes.append({
            "resource_id": rid,
            "text": label,
            "content_desc": desc,
            "class_name": cls,
            "clickable": clickable,
            "focusable": focusable,
            "enabled": enabled,
            "bounds": [x1, y1, x2, y2],
            "center": [(x1 + x2) // 2, (y1 + y2) // 2],
        })
    return nodes


def match_ui_nodes(nodes: list[dict[str, Any]], locator: dict[str, Any]) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    rid = locator.get("resource_id")
    exact_text = locator.get("text")
    text_contains = locator.get("text_contains")
    content_desc = locator.get("content_desc")
    class_name = locator.get("class_name")
    for node in nodes:
        if rid:
            n_rid = node.get("resource_id") or ""
            if n_rid != rid and not n_rid.endswith("/" + rid):
                continue
        if exact_text is not None and (node.get("text") or "") != exact_text:
            continue
        if text_contains and text_contains not in (node.get("text") or "") and text_contains not in (node.get("content_desc") or ""):
            continue
        if content_desc and content_desc not in (node.get("content_desc") or ""):
            continue
        if class_name:
            n_cls = node.get("class_name") or ""
            if n_cls != class_name and not n_cls.endswith("." + class_name):
                continue
        matches.append(node)
    if not matches:
        return None
    idx = int(locator.get("index") or 0)
    if idx < 0 or idx >= len(matches):
        return None
    return matches[idx]


def parse_top_activity(dumpsys_output: str) -> str:
    text = str(dumpsys_output or "")
    for pattern in (CURRENT_FOCUS_RE, FOCUSED_APP_RE):
        match = pattern.search(text)
        if match:
            return match.group(1)
    return ""


def scale_point(
    x: int,
    y: int,
    *,
    base_width: int,
    base_height: int,
    screen_width: int,
    screen_height: int,
) -> tuple[int, int]:
    if base_width <= 0 or base_height <= 0 or screen_width <= 0 or screen_height <= 0:
        return max(0, int(x)), max(0, int(y))
    sx = int(round(x * (screen_width / base_width)))
    sy = int(round(y * (screen_height / base_height)))
    return max(0, min(screen_width - 1, sx)), max(0, min(screen_height - 1, sy))


def _match_template_image_detail(
    screen_bgr: np.ndarray,
    template_bgr: np.ndarray,
    *,
    threshold: float = 0.82,
    base_width: int = 1280,
    base_height: int = 720,
    region: list[int] | None = None,
) -> tuple[bool, int | None, int | None, float | None]:
    if screen_bgr is None or template_bgr is None or screen_bgr.size == 0 or template_bgr.size == 0:
        return False, None, None, None
    sh, sw = screen_bgr.shape[:2]
    tpl = template_bgr
    if base_width > 0 and base_height > 0 and (sw != base_width or sh != base_height):
        rw = max(4, int(round(tpl.shape[1] * (sw / base_width))))
        rh = max(4, int(round(tpl.shape[0] * (sh / base_height))))
        tpl = cv2.resize(tpl, (rw, rh), interpolation=cv2.INTER_AREA if rw < tpl.shape[1] else cv2.INTER_LINEAR)

    ox, oy = 0, 0
    roi = screen_bgr
    if region and len(region) == 4:
        x1, y1 = scale_point(region[0], region[1], base_width=base_width, base_height=base_height, screen_width=sw, screen_height=sh)
        x2, y2 = scale_point(region[2], region[3], base_width=base_width, base_height=base_height, screen_width=sw, screen_height=sh)
        x2 = min(sw, max(x1 + 1, x2))
        y2 = min(sh, max(y1 + 1, y2))
        ox, oy = x1, y1
        roi = screen_bgr[y1:y2, x1:x2]

    th, tw = tpl.shape[:2]
    rh, rw = roi.shape[:2]
    if th > rh or tw > rw or th < 2 or tw < 2:
        return False, None, None, None
    if float(np.max(tpl.astype(np.float32).std(axis=(0, 1)))) < 1.5:
        return False, None, None, None
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    score = float(max_val)
    if not np.isfinite(score):
        return False, None, None, None
    cx = ox + int(max_loc[0]) + tw // 2
    cy = oy + int(max_loc[1]) + th // 2
    rounded = round(score, 4)
    return score >= float(threshold), cx, cy, rounded


def match_template_image(
    screen_bgr: np.ndarray,
    template_bgr: np.ndarray,
    *,
    threshold: float = 0.82,
    base_width: int = 1280,
    base_height: int = 720,
    region: list[int] | None = None,
) -> tuple[int, int, float] | None:
    matched, cx, cy, score = _match_template_image_detail(
        screen_bgr,
        template_bgr,
        threshold=threshold,
        base_width=base_width,
        base_height=base_height,
        region=region,
    )
    if not matched or cx is None or cy is None or score is None:
        return None
    return cx, cy, score


def decode_png_bgr(raw_png: bytes) -> np.ndarray | None:
    if not raw_png:
        return None
    arr = np.frombuffer(raw_png, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


async def capture_screencap_png(adb_path: str, serial: str, *, timeout: float = 12.0) -> bytes:
    executable = adb_path.strip('"')
    proc = await asyncio.create_subprocess_exec(
        executable, "-H", "127.0.0.1", "-P", "5037", "-s", serial, "exec-out", "screencap", "-p",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise LoginAutomationError("screencap_timeout", "抓取客机画面超时") from error
    if proc.returncode != 0 or not stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        detail = stderr.decode("utf-8", errors="replace").strip()[:200]
        raise LoginAutomationError("screencap_failed", f"抓取客机画面失败：{detail or f'rc={proc.returncode}'}")
    return stdout


async def dump_uiautomator_xml(guest: GuestMaintenance, *, timeout: float = 12.0, strict: bool = False) -> str:
    remote_tmp = f"/data/local/tmp/ldp_ui_{uuid4().hex[:8]}.xml"
    try:
        await guest.shell("uiautomator", "dump", remote_tmp, timeout=timeout)
        if guest.adb_transport is not None:
            return await guest.shell("cat", remote_tmp, timeout=timeout)
        if guest.run is async_run_exec:
            return (await guest.run([*guest.adb, "-s", guest.serial, "shell", f"cat {remote_tmp}"],
                                    timeout=timeout, log_output=False, log_error=False)).strip()
        return await guest.shell("cat", remote_tmp, timeout=timeout)
    except (CommandExecutionError, CommandTimeoutError, TimeoutError):
        if strict:
            raise
        return ""
    finally:
        try:
            await guest.shell("rm", "-f", remote_tmp, timeout=5)
        except (CommandExecutionError, CommandTimeoutError, TimeoutError):
            pass


async def capture_ui_snapshot(
    adb_path: str,
    node_id: int,
    *,
    run=async_run_exec,
    include_screenshot: bool = True,
    include_ui_tree: bool = True,
    configured_game_packages: str = "",
    capture_bgr: Callable[[], Awaitable[np.ndarray]] | None = None,
    adb_transport=None,
) -> dict[str, Any]:
    """Capture a live node's PNG screenshot, uiautomator control list, and top activity."""
    guest = GuestMaintenance(adb_path, node_id, run, adb_transport=adb_transport)
    await guest.connect()
    png_bytes = b""
    width, height = 0, 0
    if include_screenshot:
        if capture_bgr is not None:
            try:
                image = await capture_bgr()
                if isinstance(image, np.ndarray) and image.ndim == 3 and image.shape[2] == 3:
                    encoded, png = await asyncio.to_thread(cv2.imencode, ".png", image)
                    if encoded:
                        png_bytes = png.tobytes()
                        height, width = int(image.shape[0]), int(image.shape[1])
            except (cv2.error, OSError, RuntimeError, TimeoutError, ValueError):
                png_bytes = b""
        if not png_bytes:
            png_bytes = await capture_screencap_png(adb_path, guest.serial)
        if width == 0 or height == 0:
            decoded = decode_png_bgr(png_bytes)
            if decoded is not None:
                height, width = int(decoded.shape[0]), int(decoded.shape[1])

    ui_nodes: list[dict[str, Any]] = []
    if include_ui_tree:
        xml_text = await dump_uiautomator_xml(guest)
        ui_nodes = parse_uiautomator_xml(xml_text)[:MAX_UI_NODES_RETURNED]

    top_activity = ""
    try:
        win_out = await guest.shell("dumpsys", "window", "windows", timeout=8)
        top_activity = parse_top_activity(win_out)
    except (CommandExecutionError, CommandTimeoutError, TimeoutError):
        pass

    installed_games: list[str] = []
    if configured_game_packages.strip():
        try:
            pm_out = await guest.shell("pm", "list", "packages", "-3", "-e", timeout=8)
            installed = _parse_pm_packages(pm_out)
            patterns = parse_game_package_patterns(configured_game_packages)
            _, matched = _resolve_game_package(patterns, installed, excluded_for_wildcard=set())
            installed_games = matched
        except (CommandExecutionError, CommandTimeoutError, TimeoutError, ValueError):
            pass

    return {
        "ok": True,
        "node_running": True,
        "width": width,
        "height": height,
        "top_activity": top_activity,
        "installed_game_packages": installed_games,
        "ui_nodes": ui_nodes,
        "screenshot_png_base64": base64.b64encode(png_bytes).decode("ascii") if png_bytes else None,
    }


def _encode_android_input_text(value: str) -> str:
    """Validate printable ASCII and prepare a shell-safe `input text` shell command."""
    if not value:
        return ""
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code > 0x7E:
            raise LoginAutomationError(
                "non_ascii_input_unsupported",
                "账号或密码包含非 ASCII 字符，请改用直播窗人工输入",
            )
    # Android `input text` interprets `%s` as space. Single-quoting in Android sh prevents
    # variable expansion ($), globbing (*), command substitution (`), and shell operators.
    encoded = value.replace(" ", "%s")
    quoted = "'" + encoded.replace("'", "'\"'\"'") + "'"
    return f"input text {quoted}"


@dataclass
class ManualGate:
    event: asyncio.Event
    action: str | None = None


class LoginAutomationRunner:
    """Executes a declarative login action template against an owned online guest."""

    def __init__(
        self,
        adb_path: str,
        node_id: int,
        template: dict[str, Any],
        assets_b64: dict[str, str],
        credentials: dict[str, str],
        *,
        game_packages: tuple[str, ...] = (),
        game_package_override: str | None = None,
        run=async_run_exec,
        capture_png: Callable[[], Awaitable[bytes]] | None = None,
        capture_bgr: Callable[[], Awaitable[np.ndarray]] | None = None,
        adb_transport=None,
        dump_ui: Callable[[], Awaitable[str]] | None = None,
        get_top_activity: Callable[[], Awaitable[str]] | None = None,
        cancelled: Callable[[], bool] = lambda: False,
        on_progress: Callable[[str, dict[str, Any]], None] | None = None,
        on_waiting_manual: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
        allow_remote_challenge: bool = False,
        on_remote_challenge: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
    ) -> None:
        self.adb_path = adb_path
        self.node_id = node_id
        self.template = template
        self.credentials = credentials
        self.game_packages = game_packages
        self.game_package_override = str(game_package_override or "").strip() or None
        self.run = run
        self.guest = GuestMaintenance(adb_path, node_id, run, adb_transport=adb_transport)
        self._capture_png = capture_png
        self._capture_bgr = capture_bgr
        self._dump_ui = dump_ui
        self._get_top_activity = get_top_activity
        self.cancelled = cancelled
        self.on_progress = on_progress
        self.on_waiting_manual = on_waiting_manual
        self.allow_remote_challenge = allow_remote_challenge
        self.on_remote_challenge = on_remote_challenge
        self._remote_challenge_attempts: dict[str, int] = {}

        self.base_width = int(template.get("base_width") or 1280)
        self.base_height = int(template.get("base_height") or 720)
        self.step_timeout = float(template.get("step_timeout_seconds") or 25.0)
        self.manual_timeout = float(template.get("manual_timeout_seconds") or 900.0)
        self.settle_seconds = float(template.get("settle_seconds", 5.0))
        self.screen_width = self.base_width
        self.screen_height = self.base_height

        self._decoded_assets: dict[str, np.ndarray] = {}
        for aid, raw_b64 in (assets_b64 or {}).items():
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
                img = decode_png_bgr(raw_bytes)
                if img is not None:
                    self._decoded_assets[aid] = img
            except (ValueError, TypeError):
                continue

    async def _run_secret_shell(self, shell_command: str, *, timeout: float = 15.0) -> None:
        """Execute an adb shell command containing sensitive input without ever logging arguments."""
        cmd = [*self.guest.adb, "-s", self.guest.serial, "shell", shell_command]
        kwargs: dict[str, Any] = {"timeout": timeout, "log_output": False}
        if self.run is async_run_exec:
            kwargs["log_error"] = False
            kwargs["command_label"] = f"adb -s {self.guest.serial} shell input text <redacted>"
        try:
            await self.run(cmd, **kwargs)
        except (CommandExecutionError, CommandTimeoutError, TimeoutError, OSError):
            raise LoginAutomationError("input_text_failed", "输入凭据文本失败（命令已脱敏）") from None

    async def _read_screen_size(self, *, strict: bool = False) -> tuple[int, int]:
        try:
            out = await self.guest.shell("wm", "size", timeout=6)
            matches = re.findall(r"(\d+)x(\d+)", out)
            if matches:
                w, h = int(matches[-1][0]), int(matches[-1][1])
                # In landscape templates, normalize reported portrait dimensions if game runs landscape.
                if w > 0 and h > 0:
                    if (self.base_width > self.base_height) != (w > h):
                        w, h = h, w
                    self.screen_width, self.screen_height = w, h
                    return w, h
        except (CommandExecutionError, CommandTimeoutError, TimeoutError, ValueError):
            pass
        if strict:
            raise LoginAutomationError("screen_size_unavailable", "无法确认客机屏幕尺寸")
        return self.screen_width, self.screen_height

    async def _take_screen_bgr(self) -> np.ndarray | None:
        if self._capture_bgr is not None:
            try:
                img = await self._capture_bgr()
            except (OSError, RuntimeError, TimeoutError, ValueError):
                img = None
            if isinstance(img, np.ndarray) and img.ndim == 3 and img.shape[2] == 3:
                self.screen_height, self.screen_width = int(img.shape[0]), int(img.shape[1])
                return img
        if self._capture_png is not None:
            raw = await self._capture_png()
        else:
            raw = await capture_screencap_png(self.adb_path, self.guest.serial)
        img = decode_png_bgr(raw)
        if img is not None:
            self.screen_height, self.screen_width = int(img.shape[0]), int(img.shape[1])
        return img

    async def _take_ui_nodes(self, *, strict: bool = False) -> list[dict[str, Any]]:
        if self._dump_ui is not None:
            xml = await self._dump_ui()
        else:
            xml = await dump_uiautomator_xml(self.guest, strict=strict)
        return parse_uiautomator_xml(xml, strict=strict)

    async def _take_top_activity(self, *, strict: bool = False) -> str:
        if self._get_top_activity is not None:
            activity = await self._get_top_activity()
        else:
            try:
                out = await self.guest.shell("dumpsys", "window", "windows", timeout=8)
                activity = parse_top_activity(out)
            except (CommandExecutionError, CommandTimeoutError, TimeoutError):
                if strict:
                    raise
                return ""
        if strict and not activity:
            raise LoginAutomationError("activity_unavailable", "无法读取客机前台 Activity")
        return activity

    async def _launch_target_game(self) -> str | None:
        if self.game_package_override:
            patterns: tuple[str, ...] = (self.game_package_override,)
        else:
            tpl_packages = tuple(self.template.get("game_packages") or ())
            patterns = tpl_packages or self.game_packages
        if not patterns:
            return None
        pm_out = await self.guest.shell("pm", "list", "packages", "-3", "-e", timeout=10)
        installed = _parse_pm_packages(pm_out)
        resolved, matched = _resolve_game_package(patterns, installed, excluded_for_wildcard=set())
        if resolved is None:
            if matched:
                resolved = matched[0]
            else:
                raise LoginAutomationError(
                    "game_package_not_found",
                    f"客机未找到匹配的游戏包名（期望：{', '.join(patterns)}）",
                )
        if self.template.get("force_stop_before_launch", True):
            try:
                await self.guest.shell("am", "force-stop", resolved, timeout=10)
            except (CommandExecutionError, CommandTimeoutError, TimeoutError):
                pass
            await asyncio.sleep(0.5)
        try:
            resolved_out = await self.guest.shell("cmd", "package", "resolve-activity", "--brief", resolved, timeout=8)
        except (CommandExecutionError, CommandTimeoutError, TimeoutError):
            resolved_out = ""
        component = _parse_resolved_activity(resolved_out, resolved)
        if component:
            await self.guest.shell("am", "start", "-n", component, timeout=12)
        else:
            await self.guest.shell(
                "monkey", "-p", resolved, "-c", "android.intent.category.LAUNCHER", "1",
                timeout=12,
            )
        return resolved

    def _offset_locator_point(self, cx: int, cy: int, locator: dict[str, Any]) -> tuple[int, int]:
        dx = round(int(locator.get("offset_x") or 0) * (self.screen_width / self.base_width))
        dy = round(int(locator.get("offset_y") or 0) * (self.screen_height / self.base_height))
        return (max(0, min(self.screen_width - 1, cx + dx)),
                max(0, min(self.screen_height - 1, cy + dy)))

    async def _evaluate_locator(
        self,
        locator: dict[str, Any],
        *,
        cache: dict[str, Any],
    ) -> dict[str, Any] | None:
        ltype = locator.get("type")
        if ltype == "none":
            return {"matched": True}
        if ltype == "coords":
            x, y = scale_point(
                int(locator["x"]),
                int(locator["y"]),
                base_width=self.base_width,
                base_height=self.base_height,
                screen_width=self.screen_width,
                screen_height=self.screen_height,
            )
            return {"matched": True, "point": (x, y)}
        if ltype == "activity":
            if "activity" not in cache:
                cache["activity"] = await self._take_top_activity(strict=cache.get("strict", False))
            target = str(locator.get("activity_contains") or "")
            if target and target in cache["activity"]:
                return {"matched": True, "activity": cache["activity"]}
            return None
        if ltype == "ui":
            if "ui_nodes" not in cache:
                cache["ui_nodes"] = await self._take_ui_nodes(strict=cache.get("strict", False))
            ui_nodes = cache["ui_nodes"]
            max_x = max((n["bounds"][2] for n in ui_nodes), default=0)
            max_y = max((n["bounds"][3] for n in ui_nodes), default=0)
            if (max_x > self.screen_width or max_y > self.screen_height) and (
                max_x <= self.screen_height and max_y <= self.screen_width
            ):
                self.screen_width, self.screen_height = self.screen_height, self.screen_width
            node = match_ui_nodes(ui_nodes, locator)
            if node is None:
                return None
            point = self._offset_locator_point(*node["center"], locator)
            return {"matched": True, "point": point, "node": node}
        if ltype == "image":
            aid = str(locator.get("asset_id") or "")
            tpl_img = self._decoded_assets.get(aid)
            if tpl_img is None:
                raise LoginAutomationError("template_assets_missing", f"模板缺少参考图：{aid}")
            if "screen" not in cache:
                cache["screen"] = await self._take_screen_bgr()
            screen = cache["screen"]
            if screen is None:
                if cache.get("strict"):
                    raise LoginAutomationError("screencap_failed", "无法读取客机画面")
                return None
            hit = match_template_image(
                screen,
                tpl_img,
                threshold=float(locator.get("threshold") or 0.82),
                base_width=self.base_width,
                base_height=self.base_height,
                region=locator.get("region"),
            )
            if hit is None:
                return None
            cx, cy, score = hit
            return {"matched": True, "point": self._offset_locator_point(cx, cy, locator), "score": score}
        return None

    async def _check_guards(self, cache: dict[str, Any]) -> dict[str, Any] | None:
        for guard in self.template.get("manual_guards") or ():
            if not guard.get("enabled", True):
                continue
            hit = await self._evaluate_locator(guard["locator"], cache=cache)
            if hit is not None:
                return guard
        return None

    async def detect_login_state(
        self,
        relogin_detection: dict[str, Any],
        *,
        pre_tap_cooldown: float | None = None,
        pre_coords_cooldown: float | None = None,
        pre_tap_max_triggers: int | None = None,
        pre_coords_max_triggers: int | None = None,
    ) -> dict[str, Any]:
        pre_taps = list(relogin_detection.get("pre_detect_taps") or ())
        configured_cooldown = float(relogin_detection.get("pre_tap_cooldown_seconds") or 2.5)
        configured_max_triggers = int(relogin_detection.get("pre_tap_max_triggers") or 6)
        pre_tap_cooldown = configured_cooldown if pre_tap_cooldown is None else pre_tap_cooldown
        pre_coords_cooldown = configured_cooldown if pre_coords_cooldown is None else pre_coords_cooldown
        pre_tap_max_triggers = configured_max_triggers if pre_tap_max_triggers is None else pre_tap_max_triggers
        pre_coords_max_triggers = configured_max_triggers if pre_coords_max_triggers is None else pre_coords_max_triggers
        tap_counts = [0] * len(pre_taps)
        last_tap_at: list[float | None] = [None] * len(pre_taps)
        try:
            async with asyncio.timeout(relogin_detection["detect_timeout_seconds"]):
                await self._read_screen_size()
                while not self.cancelled():
                    cache: dict[str, Any] = {"strict": True}
                    matched: dict[str, int] = {}
                    try:
                        for state in ("logged_in", "logged_out"):
                            for index, locator in enumerate(relogin_detection[f"{state}_locators"]):
                                if await self._evaluate_locator(locator, cache=cache) is not None:
                                    matched[state] = index
                                    break
                    except (CommandExecutionError, OSError, TimeoutError, LoginAutomationError):
                        # An unreadable side cannot establish an exclusive hit this round.
                        pass
                    else:
                        if matched:
                            state = "ambiguous" if len(matched) == 2 else next(iter(matched))
                            return {"state": state, "matched": matched}
                        if pre_taps:
                            now = monotonic()
                            pre_cache: dict[str, Any] = {**cache, "strict": False}
                            for idx, locator in enumerate(pre_taps):
                                is_coords = locator.get("type") == "coords"
                                max_triggers = pre_coords_max_triggers if is_coords else pre_tap_max_triggers
                                cooldown = pre_coords_cooldown if is_coords else pre_tap_cooldown
                                if tap_counts[idx] >= max_triggers:
                                    continue
                                if last_tap_at[idx] is not None and (now - last_tap_at[idx]) < cooldown:
                                    continue
                                try:
                                    hit = await self._evaluate_locator(locator, cache=pre_cache)
                                except (CommandExecutionError, OSError, TimeoutError, LoginAutomationError):
                                    continue
                                point = hit.get("point") if hit else None
                                if not point:
                                    continue
                                try:
                                    await self.guest.shell("input", "tap", str(point[0]), str(point[1]), timeout=8)
                                except (CommandExecutionError, CommandTimeoutError, OSError, TimeoutError):
                                    break
                                tap_counts[idx] += 1
                                last_tap_at[idx] = monotonic()
                                break
                    await asyncio.sleep(relogin_detection["poll_interval_seconds"])
        except TimeoutError:
            pass
        return {"state": "timeout"}

    async def _request_manual(
        self,
        *,
        step_index: int,
        step_name: str,
        prompt: str,
        matched_guard: str | None = None,
        reason: str = "manual_intervention_required",
    ) -> str:
        if self.on_waiting_manual is None:
            raise LoginAutomationError("manual_intervention_unavailable", prompt)
        decision = await self.on_waiting_manual({
            "template_id": self.template["id"],
            "template_name": self.template["name"],
            "node_id": self.node_id,
            "step_index": step_index,
            "step_name": step_name,
            "matched_guard": matched_guard,
            "manual_prompt": prompt,
            "reason": reason,
            "live_preview_available": True,
        })
        if decision not in {"resume", "mark_succeeded", "cancel"}:
            return "cancel"
        return decision

    async def _wait_for_locator(
        self,
        locator: dict[str, Any],
        *,
        timeout: float,
        step_index: int,
        step_name: str,
        unattended: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Poll until locator matches, a manual guard fires, cancellation occurs, or timeout elapses.

        Returns (match_result, control_signal) where control_signal is None | 'mark_succeeded' | 'cancelled'.
        """
        deadline = monotonic() + timeout
        challenge_attempts = self._remote_challenge_attempts
        while True:
            if self.cancelled():
                return None, "cancelled"
            cache: dict[str, Any] = {}
            guard = await self._check_guards(cache)
            if guard is not None:
                if unattended:
                    return guard, "guard_triggered"
                decision = await self._request_manual(
                    step_index=step_index,
                    step_name=step_name,
                    prompt=guard["prompt"],
                    matched_guard=guard["name"],
                    reason=f"guard:{guard['id']}",
                )
                if decision == "mark_succeeded":
                    return None, "mark_succeeded"
                if decision == "cancel":
                    return None, "cancelled"
                # User resolved the issue manually; grant a fresh timeout window for this step.
                deadline = monotonic() + timeout
                await asyncio.sleep(0.5)
                continue
            if self.allow_remote_challenge:
                for rule in self.template.get("remote_challenges", ()):
                    if not rule.get("enabled", True):
                        continue
                    challenge_hit = await self._evaluate_locator(rule["locator"], cache=cache)
                    if challenge_hit is None:
                        continue
                    used = challenge_attempts.get(rule["id"], 0)
                    if used >= rule["max_attempts"]:
                        return None, "challenge_max_attempts"
                    if self.on_remote_challenge is None:
                        return None, "challenge_timeout"
                    try:
                        code = await self.on_remote_challenge({
                            "rule_id": rule["id"], "rule_name": rule["name"], "challenge_type": rule["challenge_type"],
                            "prompt": rule["prompt"], "max_length": rule["max_length"],
                            "digits_only": rule["digits_only"], "timeout_seconds": rule["timeout_seconds"],
                            "attempts_used": used, "max_attempts": rule["max_attempts"],
                        })
                    except LoginAutomationError as error:
                        return None, error.code
                    if self.cancelled():
                        return None, "cancelled"
                    challenge_attempts[rule["id"]] = used + 1
                    input_hit = await self._evaluate_locator(rule["input_locator"], cache={})
                    if input_hit is None:
                        deadline = monotonic() + timeout
                        continue
                    if point := input_hit.get("point"):
                        await self.guest.shell("input", "tap", str(point[0]), str(point[1]), timeout=8)
                    if rule["clear_first"]:
                        clear_keys = " ".join(["123", *("67" for _ in range(CLEAR_TEXT_DEL_COUNT))])
                        await self.guest.shell("input", "keyevent", *clear_keys.split(), timeout=10)
                    try:
                        await self._run_secret_shell(_encode_android_input_text(code), timeout=15)
                    finally:
                        code = ""
                    if rule.get("submit_locator"):
                        submit_hit = await self._evaluate_locator(rule["submit_locator"], cache={})
                        if submit_hit and (point := submit_hit.get("point")):
                            await self.guest.shell("input", "tap", str(point[0]), str(point[1]), timeout=8)
                    await self._delay(float(rule["after_delay_seconds"]))
                    deadline = monotonic() + timeout
                    break
                else:
                    hit = await self._evaluate_locator(locator, cache=cache)
                    if hit is not None:
                        return hit, None
                    if monotonic() >= deadline:
                        return None, None
                    await asyncio.sleep(min(UI_POLL_INTERVAL_SECONDS, max(0.05, deadline - monotonic())))
                    continue
                continue
            hit = await self._evaluate_locator(locator, cache=cache)
            if hit is not None:
                return hit, None
            if monotonic() >= deadline:
                return None, None
            await asyncio.sleep(min(UI_POLL_INTERVAL_SECONDS, max(0.05, deadline - monotonic())))

    async def run_flow(
        self, *, skip_launch_game: bool = False, unattended: bool = False,
        allow_remote_challenge: bool | None = None,
    ) -> dict[str, Any]:
        if allow_remote_challenge is not None:
            self.allow_remote_challenge = allow_remote_challenge
        self._remote_challenge_attempts.clear()
        try:
            validate_template_executable(self.template)
        except LoginTemplateError as error:
            raise LoginAutomationError(error.code, error.message) from error
        launched_package: str | None = None

        steps = [step for step in (self.template.get("steps") or ()) if step.get("enabled", True)]
        completed_steps: list[dict[str, Any]] = []
        manual_interventions = 0
        marked_manual_success = False
        password_entered = success_verified = False

        def aborted(
            outcome: str,
            code: str,
            *,
            guard: dict[str, Any] | None = None,
            error: str | None = None,
        ) -> dict[str, Any]:
            result = {"ok": False, "outcome": outcome, "matched_guard": guard["name"] if guard else None,
                      "guard_id": guard["id"] if guard else None, "error_code": code,
                      "completed_steps": completed_steps}
            if error is not None:
                result["error"] = error
            return result

        if unattended and not self.credentials["password"].isascii():
            return aborted("manual_required", "non_ascii_input_unsupported")
        await self._read_screen_size()
        if not skip_launch_game and self.template.get("launch_game", True):
            self._emit("launching_game", {"template_id": self.template["id"], "step_name": "启动游戏"})
            launched_package = await self._launch_target_game()

        idx = 0
        relogin_detection = self.template.get("relogin_detection") or {}
        if (
            not skip_launch_game
            and relogin_detection.get("enabled")
            and relogin_detection.get("logged_out_locators")
        ):
            timeout_seconds = relogin_detection.get("detect_timeout_seconds") or 30
            timeout_label = f"{timeout_seconds:g}"
            while True:
                if self.cancelled():
                    return {
                        "ok": False,
                        "cancelled": True,
                        "template_id": self.template["id"],
                        "game_package": launched_package,
                        "completed_steps": completed_steps,
                        "manual_interventions": manual_interventions,
                    }
                self._emit("detecting_login_state", {
                    "template_id": self.template["id"], "step_name": "检测登录界面",
                })
                detect = await self.detect_login_state(relogin_detection)
                if self.cancelled():
                    return {
                        "ok": False,
                        "cancelled": True,
                        "template_id": self.template["id"],
                        "game_package": launched_package,
                        "completed_steps": completed_steps,
                        "manual_interventions": manual_interventions,
                    }
                detect_state = detect.get("state")
                if detect_state == "logged_out":
                    break
                if detect_state == "logged_in":
                    return aborted(
                        "failed",
                        "already_logged_in",
                        error="节点当前已有已登录的账号，请先退出旧账号后再执行登号",
                    )

                if detect_state == "timeout":
                    error_code = "login_state_detect_timeout"
                    prompt = f"在 {timeout_label} 秒内未检测到登录界面特征，请打开直播窗检查登录状态后选择继续"
                else:
                    error_code = "login_state_ambiguous"
                    prompt = "同时匹配到已登录和掉登录特征，无法判定登录界面，请打开直播窗检查后选择继续"
                if unattended:
                    error = (
                        f"在 {timeout_label} 秒内未检测到登录界面特征"
                        if detect_state == "timeout"
                        else "同时匹配到已登录和掉登录特征，无法判定登录界面"
                    )
                    return aborted("manual_required", error_code, error=error)
                manual_interventions += 1
                decision = await self._request_manual(
                    step_index=-1,
                    step_name="检测登录界面",
                    prompt=prompt,
                    reason=f"detect_{detect_state}",
                )
                if decision == "cancel":
                    return {
                        "ok": False,
                        "cancelled": True,
                        "template_id": self.template["id"],
                        "game_package": launched_package,
                        "completed_steps": completed_steps,
                        "manual_interventions": manual_interventions,
                    }
                if decision == "mark_succeeded":
                    marked_manual_success = True
                    idx = len(steps)
                    break

        while idx < len(steps):
            if self.cancelled():
                return {
                    "ok": False,
                    "cancelled": True,
                    "template_id": self.template["id"],
                    "game_package": launched_package,
                    "completed_steps": completed_steps,
                    "manual_interventions": manual_interventions,
                }
            step = steps[idx]
            action = step["action"]
            step_name = step["name"]
            step_timeout = float(step.get("timeout_seconds") or self.step_timeout)
            on_timeout = step.get("on_timeout") or ("skip" if step.get("optional") else "fail")
            if unattended and action in {"wait", "keyevent", "pause_manual"}:
                if guard := await self._check_guards({}):
                    return aborted("guard_triggered", "login_guard_triggered", guard=guard)
            self._emit(
                f"step:{idx + 1}/{len(steps)}",
                {
                    "template_id": self.template["id"],
                    "template_name": self.template["name"],
                    "step_index": idx,
                    "step_total": len(steps),
                    "step_id": step["id"],
                    "step_name": step_name,
                    "action": action,
                    "game_package": launched_package,
                },
            )

            if action == "wait":
                duration = float(step.get("duration_seconds") or 1.0)
                end_at = monotonic() + duration
                while monotonic() < end_at:
                    if self.cancelled():
                        return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
                    await asyncio.sleep(min(0.5, max(0.05, end_at - monotonic())))
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "done"})
                idx += 1
                continue

            if action == "keyevent":
                raw_key = str(step.get("key") or "back").lower()
                keycode = KEYEVENT_ALIASES.get(raw_key, int(raw_key) if raw_key.isdigit() else 4)
                await self.guest.shell("input", "keyevent", str(keycode), timeout=8)
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "done"})
                await self._delay(float(step.get("after_delay_seconds") or 0))
                idx += 1
                continue

            if action == "pause_manual":
                if unattended:
                    return aborted("manual_required", "explicit_pause_step")
                manual_interventions += 1
                decision = await self._request_manual(
                    step_index=idx,
                    step_name=step_name,
                    prompt=step.get("manual_prompt") or "请在实时直播窗完成人工操作后点击继续",
                    reason="explicit_pause_step",
                )
                if decision == "cancel":
                    return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "manual_done"})
                if decision == "mark_succeeded":
                    marked_manual_success = True
                    break
                await self._delay(float(step.get("after_delay_seconds") or 0))
                idx += 1
                continue

            locator = step.get("locator") or {"type": "none"}
            hit, signal = await self._wait_for_locator(
                locator,
                timeout=step_timeout,
                step_index=idx,
                step_name=step_name,
                unattended=unattended,
            )
            if signal == "guard_triggered":
                return aborted("guard_triggered", "login_guard_triggered", guard=hit)
            if signal == "cancelled":
                return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
            if signal in {"challenge_timeout", "challenge_max_attempts"}:
                return aborted(signal, signal)
            if signal == "cancelled":
                return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
            if signal == "mark_succeeded":
                manual_interventions += 1
                marked_manual_success = True
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "manual_succeeded"})
                break
            if hit is None:
                if on_timeout == "skip":
                    completed_steps.append({"step_id": step["id"], "name": step_name, "status": "skipped"})
                    idx += 1
                    continue
                if on_timeout == "manual":
                    if unattended:
                        return aborted("manual_required", "step_timeout_manual")
                    manual_interventions += 1
                    decision = await self._request_manual(
                        step_index=idx,
                        step_name=step_name,
                        prompt=f"步骤「{step_name}」在 {int(step_timeout)} 秒内未匹配到目标界面，请打开直播窗检查并处理后点击继续",
                        reason=f"step_timeout:{step['id']}",
                    )
                    if decision == "cancel":
                        return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
                    if decision == "mark_succeeded":
                        marked_manual_success = True
                        completed_steps.append({"step_id": step["id"], "name": step_name, "status": "manual_succeeded"})
                        break
                    # Retry the same step after user clicks resume.
                    continue
                if unattended:
                    return aborted("failed", "login_step_timeout")
                raise LoginAutomationError("login_step_timeout", f"步骤「{step_name}」超时未找到目标元素")

            if action == "wait_ui" or action == "assert_success":
                if action == "assert_success" and locator["type"] in INTERFACE_LOCATOR_TYPES and on_timeout != "skip":
                    success_verified = True
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "done"})
                await self._delay(float(step.get("after_delay_seconds") or 0))
                idx += 1
                continue

            if action == "tap":
                point = hit.get("point")
                if not point:
                    raise LoginAutomationError("login_step_no_point", f"步骤「{step_name}」未得到可点击坐标")
                await self.guest.shell("input", "tap", str(point[0]), str(point[1]), timeout=8)
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "done"})
                await self._delay(float(step.get("after_delay_seconds") or 0))
                idx += 1
                continue

            if action == "input_text":
                source = step.get("input_source") or "username"
                if unattended and source == "password":
                    if password_entered:
                        return aborted("failed", "repeated_password_input")
                    password_entered = True
                    success_verified = False
                point = hit.get("point")
                if point:
                    await self.guest.shell("input", "tap", str(point[0]), str(point[1]), timeout=8)
                    await asyncio.sleep(0.3)
                if step.get("clear_first", True):
                    clear_keys = " ".join(["123", *(["67"] * CLEAR_TEXT_DEL_COUNT)])
                    await self.guest.shell("input", "keyevent", *clear_keys.split(), timeout=10)
                    await asyncio.sleep(0.2)
                if source == "username":
                    text_to_send = str(self.credentials.get("username") or "")
                elif source == "password":
                    text_to_send = str(self.credentials.get("password") or "")
                else:
                    text_to_send = str(step.get("literal_value") or "")
                if text_to_send:
                    try:
                        shell_cmd = _encode_android_input_text(text_to_send)
                    except LoginAutomationError as err:
                        if unattended and err.code == "non_ascii_input_unsupported":
                            return aborted("manual_required", err.code)
                        if err.code == "non_ascii_input_unsupported" and self.on_waiting_manual is not None:
                            manual_interventions += 1
                            decision = await self._request_manual(
                                step_index=idx,
                                step_name=step_name,
                                prompt=f"步骤「{step_name}」包含非 ASCII 字符，请打开直播窗手工输入后点击继续",
                                reason="non_ascii_input",
                            )
                            if decision == "cancel":
                                return {"ok": False, "cancelled": True, "template_id": self.template["id"], "completed_steps": completed_steps}
                            if decision == "mark_succeeded":
                                marked_manual_success = True
                                break
                            completed_steps.append({"step_id": step["id"], "name": step_name, "status": "manual_input"})
                            idx += 1
                            continue
                        raise
                    await self._run_secret_shell(shell_cmd, timeout=15)
                if step.get("hide_keyboard"):
                    await asyncio.sleep(0.2)
                    try:
                        await self.guest.shell("input", "keyevent", "4", timeout=6)
                    except (CommandExecutionError, CommandTimeoutError, TimeoutError):
                        pass
                completed_steps.append({"step_id": step["id"], "name": step_name, "status": "done"})
                await self._delay(float(step.get("after_delay_seconds") or 0))
                idx += 1
                continue

        if self.settle_seconds > 0 and not self.cancelled():
            self._emit("settling", {"template_id": self.template["id"], "step_name": "等待登录态稳定落盘"})
            await self._delay(self.settle_seconds)

        if unattended:
            if guard := await self._check_guards({}):
                return aborted("guard_triggered", "login_guard_triggered", guard=guard)
            if not success_verified:
                return aborted("failed", "unattended_missing_success_evidence")

        return {
            "ok": True,
            "template_id": self.template["id"],
            "template_name": self.template["name"],
            "game_package": launched_package,
            "completed_steps": completed_steps,
            "manual_interventions": manual_interventions,
            "marked_manual_success": marked_manual_success,
            "success_verified": success_verified,
        }

    async def _delay(self, seconds: float) -> None:
        if seconds <= 0:
            return
        end_at = monotonic() + seconds
        while monotonic() < end_at:
            if self.cancelled():
                return
            await asyncio.sleep(min(0.4, max(0.05, end_at - monotonic())))

    def _emit(self, phase: str, detail: dict[str, Any]) -> None:
        if self.on_progress is not None:
            self.on_progress(phase, detail)


async def test_locator_on_device(
    adb_path: str,
    node_id: int,
    *,
    locator: dict[str, Any],
    base_width: int = 1280,
    base_height: int = 720,
    assets_b64: dict[str, str] | None = None,
    run=async_run_exec,
    capture_bgr: Callable[[], Awaitable[np.ndarray]] | None = None,
    adb_transport=None,
) -> dict[str, Any]:
    """Evaluate one locator with the same matching rules as a login step."""
    started = monotonic()
    runner = LoginAutomationRunner(
        adb_path, node_id, {"base_width": base_width, "base_height": base_height}, assets_b64 or {}, {}, run=run,
        capture_bgr=capture_bgr, adb_transport=adb_transport,
    )
    await runner.guest.connect()
    ltype = locator["type"]
    hit: dict[str, Any] | None = None
    best_score: float | None = None
    cache: dict[str, Any] = {"strict": True}

    if ltype == "image":
        aid = str(locator.get("asset_id") or "")
        tpl_img = runner._decoded_assets.get(aid)
        if tpl_img is None:
            raise LoginAutomationError("template_assets_missing", f"模板缺少参考图：{aid}")
        screen = await runner._take_screen_bgr()
        if screen is None:
            raise LoginAutomationError("screencap_failed", "无法读取客机画面")
        sh, sw = screen.shape[:2]
        runner.screen_width, runner.screen_height = sw, sh
        threshold = float(locator.get("threshold") or 0.82)
        matched, cx, cy, best_score = _match_template_image_detail(
            screen,
            tpl_img,
            threshold=threshold,
            base_width=base_width,
            base_height=base_height,
            region=locator.get("region"),
        )
        if matched and cx is not None and cy is not None:
            hit = {"matched": True, "point": runner._offset_locator_point(cx, cy, locator), "score": best_score}
    else:
        await runner._read_screen_size(strict=True)
        if ltype == "ui":
            ui_nodes = cache["ui_nodes"] = await runner._take_ui_nodes(strict=True)
            max_x = max((n["bounds"][2] for n in ui_nodes), default=0)
            max_y = max((n["bounds"][3] for n in ui_nodes), default=0)
            if (max_x > runner.screen_width or max_y > runner.screen_height) and (
                max_x <= runner.screen_height and max_y <= runner.screen_width
            ):
                runner.screen_width, runner.screen_height = runner.screen_height, runner.screen_width
        hit = await runner._evaluate_locator(locator, cache=cache)

    width, height = runner.screen_width, runner.screen_height
    point = hit.get("point") if hit else None
    score = hit.get("score") if hit else best_score
    node = hit.get("node") if hit else None
    activity = cache.get("activity") or None
    if hit is None:
        if ltype == "image" and best_score is not None:
            threshold = float(locator.get("threshold") or 0.82)
            message = f"当前画面未匹配到目标（最高相似度 {best_score:.2f}，低于阈值 {threshold:.2f}）"
        else:
            message = "当前画面未匹配到目标"
    elif score is not None:
        message = f"命中参考图（相似度 {score:.2f}，落点 {point[0]}, {point[1]}）"
    elif point is not None:
        label = "命中控件" if node is not None else "已换算坐标"
        message = f"{label}（落点 {point[0]}, {point[1]}）"
    else:
        message = "命中前台 Activity"
    return {
        "matched": hit is not None,
        "locator_type": ltype,
        "score": score,
        "point": list(point) if point is not None else None,
        "base_point": list(scale_point(
            *point, base_width=width, base_height=height, screen_width=base_width, screen_height=base_height,
        )) if point is not None else None,
        "screen_width": width,
        "screen_height": height,
        "activity": activity,
        "matched_node": (
            {key: node[key] for key in ("text", "resource_id", "content_desc", "class_name", "bounds")}
            if node is not None else None
        ),
        "duration_ms": round((monotonic() - started) * 1000),
        "message": message,
    }
