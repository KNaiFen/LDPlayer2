"""Cancelable per-node managed Android startup sequence."""
from __future__ import annotations

import asyncio
from fnmatch import fnmatchcase
from pathlib import Path
from time import monotonic
from typing import Any, Awaitable, Callable

import numpy as np

from .config import _ANDROID_ACTIVITY_RE, _ANDROID_PACKAGE_RE, BootFlowConfig, parse_game_package_patterns
from .image_hash import get_hanming, phash_image
from .utils import CommandExecutionError, async_run_exec

DEFAULT_EXECUTOR_PACKAGE = "com.xxexecutor.app"
DEFAULT_EXECUTOR_MAIN_ACTIVITY = "com.xxexecutor.app/com.xxexecutor.ui.MainActivity"
POST_BOOT_SETTLE_SECONDS = 3.0
POST_BOOT_AMS_READY_TIMEOUT_SECONDS = 15.0
COMMAND_RETRY_BACKOFFS = (2.0, 4.0)


def script_signal_remote_path(executor_package: str) -> str:
    pkg = str(executor_package or DEFAULT_EXECUTOR_PACKAGE).strip() or DEFAULT_EXECUTOR_PACKAGE
    return f"/storage/emulated/0/Android/data/{pkg}/files/public/ldp_signal.json"


def _parse_resolved_activity(output: str, package_name: str) -> str | None:
    prefix = f"{package_name}/"
    for raw_line in reversed(output.splitlines()):
        line = raw_line.strip()
        if not line.startswith(prefix):
            continue
        activity = line[len(prefix):].strip()
        if activity and _ANDROID_ACTIVITY_RE.fullmatch(line):
            return line
    return None


def _parse_pm_packages(output: str) -> list[str]:
    packages: list[str] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("package:"):
            continue
        pkg = line[len("package:"):].strip()
        if pkg and _ANDROID_PACKAGE_RE.fullmatch(pkg) and pkg not in seen:
            seen.add(pkg)
            packages.append(pkg)
    return packages


def _resolve_game_package(
    patterns: tuple[str, ...],
    installed_packages: list[str],
    *,
    excluded_for_wildcard: set[str],
) -> tuple[str | None, list[str]]:
    installed_set = set(installed_packages)
    sorted_installed = sorted(installed_set)
    matched: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        if "*" not in pattern:
            if pattern in installed_set and pattern not in seen:
                seen.add(pattern)
                matched.append(pattern)
        else:
            for pkg in sorted_installed:
                if pkg in excluded_for_wildcard or pkg in seen:
                    continue
                if fnmatchcase(pkg, pattern):
                    seen.add(pkg)
                    matched.append(pkg)
    return (matched[0] if len(matched) == 1 else None), matched


class BootFlowRunner:
    def __init__(self, adb_path: str | Path | Callable[[], str], *, run=async_run_exec,
                 capture_frame: Callable[[int], Awaitable[np.ndarray]] | None = None,
                 sleep=asyncio.sleep, clock=monotonic,
                 post_boot_settle_seconds: float = POST_BOOT_SETTLE_SECONDS):
        self.adb_path, self.run, self.capture_frame = adb_path, run, capture_frame
        self.sleep, self.clock = sleep, clock
        self.post_boot_settle_seconds = max(0.0, float(post_boot_settle_seconds))

    def _adb(self) -> str:
        value = self.adb_path() if callable(self.adb_path) else self.adb_path
        return str(value).strip('"')

    async def run_for_node(self, node_id: int, config: BootFlowConfig, *,
                           match_context: dict | None = None, is_headless: bool = False) -> dict:
        serial = f"127.0.0.1:{5555 + 2 * int(node_id)}"
        adb = self._adb()
        steps: list[str] = []
        warnings: list[str] = []
        resolved_game_package: str | None = None

        async def command(*args: str, quiet: bool = False, timeout: float = 15) -> str:
            kwargs = {"timeout": timeout, "log_output": False}
            if quiet and self.run is async_run_exec:
                kwargs["log_error"] = False
            return await self.run([adb, "-s", serial, "shell", *args], **kwargs)

        async def connect() -> None:
            kwargs = {"timeout": 5, "log_output": False}
            if self.run is async_run_exec:
                kwargs["log_error"] = False
            await self.run([adb, "connect", serial], **kwargs)

        async def disconnect() -> None:
            kwargs = {"timeout": 3, "log_output": False}
            if self.run is async_run_exec:
                kwargs["log_error"] = False
            try:
                await self.run([adb, "disconnect", serial], **kwargs)
            except (CommandExecutionError, OSError, TimeoutError):
                pass

        async def reconnect_with_backoff(delay: float) -> None:
            await disconnect()
            await self.sleep(delay)
            try:
                await connect()
                await command("getprop", "sys.boot_completed", quiet=True, timeout=5)
            except (CommandExecutionError, OSError, TimeoutError):
                pass

        async def command_retry(*args: str, timeout: float = 15,
                                backoffs: tuple[float, ...] = COMMAND_RETRY_BACKOFFS) -> str:
            total_attempts = 1 + len(backoffs)
            for attempt in range(total_attempts):
                is_last = attempt == total_attempts - 1
                try:
                    return await command(*args, quiet=not is_last, timeout=timeout)
                except (CommandExecutionError, OSError, TimeoutError):
                    if is_last:
                        raise
                    await reconnect_with_backoff(backoffs[attempt])
            raise RuntimeError("unreachable")

        async def failed(message: str, *, retryable: bool = True) -> dict:
            result: dict[str, Any] = {
                "ok": False, "node_id": int(node_id), "status": "failed",
                "retryable": bool(retryable),
                "steps": steps, "warnings": warnings, "error": message,
            }
            if resolved_game_package:
                result["game_package"] = resolved_game_package
            return result

        try:
            deadline = self.clock() + 90
            while True:
                try:
                    await connect()
                    boot_completed = (await command("getprop", "sys.boot_completed", quiet=True, timeout=8)).strip()
                except (CommandExecutionError, OSError, TimeoutError):
                    boot_completed = ""
                    await disconnect()
                if boot_completed == "1":
                    steps.append("android_booted")
                    break
                if self.clock() >= deadline:
                    return await failed("等待 Android 启动完成超时（90 秒）", retryable=True)
                await self.sleep(1)

            ams_deadline = min(deadline, self.clock() + POST_BOOT_AMS_READY_TIMEOUT_SECONDS)
            while True:
                try:
                    ams_out = await command("service", "check", "activity", quiet=True, timeout=8)
                except (CommandExecutionError, OSError, TimeoutError):
                    ams_out = "not found"
                    await disconnect()
                    try:
                        await connect()
                    except (CommandExecutionError, OSError, TimeoutError):
                        pass
                if "not found" not in ams_out.lower():
                    break
                if self.clock() >= ams_deadline:
                    return await failed("等待 Android ActivityManager 服务就绪超时", retryable=True)
                await self.sleep(1)

            if self.post_boot_settle_seconds > 0:
                await self.sleep(self.post_boot_settle_seconds)

            if config.proxy_enabled:
                try:
                    link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                except (CommandExecutionError, OSError, TimeoutError):
                    link = ""
                if "UP" in link.upper():
                    steps.append("proxy_already_up")
                else:
                    if config.proxy_connect_mode == "quick_toggle":
                        total_toggle_attempts = 1 + len(COMMAND_RETRY_BACKOFFS)
                        for attempt in range(total_toggle_attempts):
                            is_last = attempt == total_toggle_attempts - 1
                            if attempt > 0:
                                await reconnect_with_backoff(COMMAND_RETRY_BACKOFFS[attempt - 1])
                                # QuickToggleShortcut is a toggle: check tun0 before retrying so an already-applied
                                # slow cold-boot toggle is never toggled back OFF.
                                try:
                                    post_link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                                except (CommandExecutionError, OSError, TimeoutError):
                                    post_link = ""
                                if "UP" in post_link.upper():
                                    break
                            try:
                                await command("am", "start", "-n", f"{config.proxy_package}/.QuickToggleShortcut",
                                              quiet=not is_last, timeout=15)
                                break
                            except (CommandExecutionError, OSError, TimeoutError):
                                if is_last:
                                    # Final check in case the last toggle succeeded right as ADB timed out.
                                    await reconnect_with_backoff(1.0)
                                    try:
                                        final_link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                                    except (CommandExecutionError, OSError, TimeoutError):
                                        final_link = ""
                                    if "UP" in final_link.upper():
                                        break
                                    raise
                    else:
                        await command_retry("monkey", "-p", config.proxy_package, "-c",
                                            "android.intent.category.LAUNCHER", "1")
                        await self.sleep(3)
                        await command_retry("input", "tap", str(config.proxy_tap_x), str(config.proxy_tap_y))
                    if config.proxy_verify_vpn:
                        deadline = self.clock() + config.proxy_timeout_seconds
                        while True:
                            try:
                                link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                            except (CommandExecutionError, OSError, TimeoutError):
                                link = ""
                            if "UP" in link.upper():
                                break
                            if self.clock() >= deadline:
                                return await failed("代理 VPN tun0 在限定时间内未进入 UP 状态", retryable=True)
                            await self.sleep(1)
                    steps.append("proxy_started")

            if config.executor_enabled:
                if config.executor_package == DEFAULT_EXECUTOR_PACKAGE:
                    await command_retry("am", "start", "-n", DEFAULT_EXECUTOR_MAIN_ACTIVITY)
                else:
                    await command_retry("monkey", "-p", config.executor_package, "-c",
                                        "android.intent.category.LAUNCHER", "1")
                await self.sleep(config.executor_ready_delay_seconds)
                steps.append("executor_started")

            if config.game_package:
                patterns = parse_game_package_patterns(config.game_package)
                needs_resolve = len(patterns) > 1 or any("*" in pat for pat in patterns)
                if needs_resolve:
                    pm_output = await command_retry("pm", "list", "packages", "-3")
                    installed = _parse_pm_packages(pm_output)
                    excluded = {pkg for pkg in (config.proxy_package, config.executor_package) if pkg}
                    resolved_game_package, matched = _resolve_game_package(
                        patterns, installed, excluded_for_wildcard=excluded,
                    )
                    if len(matched) > 1:
                        return await failed(
                            f"节点同时安装了多个匹配的游戏包（{', '.join(matched)}），"
                            "为避免误启错误渠道服已中止，请先卸载多余包",
                            retryable=False,
                        )
                    if resolved_game_package is None:
                        others = [pkg for pkg in sorted(set(installed)) if pkg not in excluded]
                        return await failed(
                            f"未在节点上找到匹配的游戏包名（配置：{config.game_package}；"
                            f"节点已安装第三方包：{', '.join(others) if others else '无'}）",
                            retryable=False,
                        )
                else:
                    resolved_game_package = patterns[0]

                use_activity = False
                component = ""
                if config.game_activity:
                    if "/" in config.game_activity:
                        activity_pkg = config.game_activity.split("/", 1)[0]
                        if not needs_resolve or activity_pkg == resolved_game_package:
                            component = config.game_activity
                            use_activity = True
                    else:
                        component = f"{resolved_game_package}/{config.game_activity}"
                        use_activity = True
                if not use_activity:
                    try:
                        resolved_out = await command("cmd", "package", "resolve-activity", "--brief",
                                                     resolved_game_package, quiet=True, timeout=8)
                    except (CommandExecutionError, OSError, TimeoutError):
                        resolved_out = ""
                    resolved_component = _parse_resolved_activity(resolved_out, resolved_game_package)
                    if resolved_component:
                        component = resolved_component
                        use_activity = True
                if use_activity:
                    await command_retry("am", "start", "-n", component)
                else:
                    launch_out = await command_retry("monkey", "-p", resolved_game_package, "-c",
                                                     "android.intent.category.LAUNCHER", "1")
                    lower_out = launch_out.lower()
                    if "no activities found to run" in lower_out or "monkey aborted" in lower_out:
                        return await failed(
                            f"启动游戏失败（{resolved_game_package}）：未找到可启动界面，请确认节点已安装对应包名",
                            retryable=False,
                        )
                steps.append("game_started")
                if config.game_wait_mode == "delay":
                    await self.sleep(config.game_wait_seconds)
                else:
                    if not match_context or not self.capture_frame:
                        return await failed("screen_match 缺少就绪区域、哈希上下文或截图采集器", retryable=False)
                    rect = match_context["region_rect"]
                    expected_hashes = match_context["hashes"]
                    await self.sleep(3)
                    deadline = self.clock() + config.game_ready_timeout_seconds
                    matched = False
                    while self.clock() < deadline:
                        try:
                            frame = await self.capture_frame(int(node_id))
                            actual = phash_image(frame, *rect)
                        except (OSError, ValueError, RuntimeError, TimeoutError, CommandExecutionError):
                            actual = None
                        if actual is not None and any(get_hanming(str(expected), actual) <=
                                                      config.game_ready_max_distance
                                                      for expected in expected_hashes.values()):
                            matched = True
                            break
                        remaining = deadline - self.clock()
                        if remaining > 0:
                            await self.sleep(min(2, remaining))
                    if not matched:
                        if config.game_ready_fallback_start:
                            warnings.append("游戏就绪画面匹配超时，按配置继续触发脚本")
                        else:
                            return await failed("游戏就绪画面匹配超时", retryable=True)
                    else:
                        steps.append("game_ready_matched")

            # Remove any stale script reboot signal before starting a fresh script run.
            if config.executor_package:
                try:
                    await command("rm", "-f", script_signal_remote_path(config.executor_package),
                                  quiet=True, timeout=8)
                except (CommandExecutionError, OSError, TimeoutError):
                    pass

            if config.script_trigger_mode == "executor_intent":
                await command_retry("am", "startservice", "-n",
                                    f"{config.executor_package}/com.xxexecutor.engine.EngineForegroundService", "-a",
                                    "com.xxexecutor.engine.RUN_SELECTED", "--ez", "auto_confirm_ui",
                                    "true" if config.script_auto_confirm_ui else "false")
            else:
                for step in config.script_tap_steps:
                    await command_retry("input", "tap", str(step.x), str(step.y))
                    await self.sleep(step.delay_ms / 1000)
            steps.append("script_triggered")
            result: dict[str, Any] = {"ok": True, "node_id": int(node_id), "status": "succeeded",
                                      "steps": steps, "warnings": warnings}
            if resolved_game_package:
                result["game_package"] = resolved_game_package
            return result
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return await failed(str(error), retryable=True)
