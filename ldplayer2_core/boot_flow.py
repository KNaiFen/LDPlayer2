"""Cancelable per-node managed Android startup sequence."""
from __future__ import annotations

import asyncio
from fnmatch import fnmatchcase
from pathlib import Path
from time import monotonic
from typing import Any, Awaitable, Callable

import numpy as np

from .config import _ANDROID_PACKAGE_RE, BootFlowConfig, parse_game_package_patterns
from .image_hash import get_hanming, phash_image
from .utils import CommandExecutionError, async_run_exec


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
                 sleep=asyncio.sleep, clock=monotonic):
        self.adb_path, self.run, self.capture_frame = adb_path, run, capture_frame
        self.sleep, self.clock = sleep, clock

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

        async def command_retry(*args: str, timeout: float = 15) -> str:
            try:
                return await command(*args, quiet=True, timeout=timeout)
            except (CommandExecutionError, OSError, TimeoutError):
                await disconnect()
                await self.sleep(0.5)
                await connect()
                return await command(*args, timeout=timeout)

        async def failed(message: str) -> dict:
            result: dict[str, Any] = {
                "ok": False, "node_id": int(node_id), "status": "failed",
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
                    return await failed("等待 Android 启动完成超时（90 秒）")
                await self.sleep(1)

            if config.proxy_enabled:
                try:
                    link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                except (CommandExecutionError, OSError, TimeoutError):
                    link = ""
                if "UP" in link.upper():
                    steps.append("proxy_already_up")
                else:
                    if config.proxy_connect_mode == "quick_toggle":
                        try:
                            await command("am", "start", "-n", f"{config.proxy_package}/.QuickToggleShortcut",
                                          quiet=True, timeout=15)
                        except (CommandExecutionError, OSError, TimeoutError):
                            await disconnect()
                            await self.sleep(0.5)
                            await connect()
                            # QuickToggleShortcut is a toggle: check tun0 before retrying so an already-applied
                            # slow cold-boot toggle is never toggled back OFF.
                            try:
                                post_link = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
                            except (CommandExecutionError, OSError, TimeoutError):
                                post_link = ""
                            if "UP" not in post_link.upper():
                                await command("am", "start", "-n", f"{config.proxy_package}/.QuickToggleShortcut",
                                              timeout=15)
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
                                return await failed("代理 VPN tun0 在限定时间内未进入 UP 状态")
                            await self.sleep(1)
                    steps.append("proxy_started")

            if config.executor_enabled:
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
                            "为避免误启错误渠道服已中止，请先卸载多余包"
                        )
                    if resolved_game_package is None:
                        others = [pkg for pkg in sorted(set(installed)) if pkg not in excluded]
                        return await failed(
                            f"未在节点上找到匹配的游戏包名（配置：{config.game_package}；"
                            f"节点已安装第三方包：{', '.join(others) if others else '无'}）"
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
                if use_activity:
                    await command_retry("am", "start", "-n", component)
                else:
                    launch_out = await command_retry("monkey", "-p", resolved_game_package, "-c",
                                                     "android.intent.category.LAUNCHER", "1")
                    lower_out = launch_out.lower()
                    if "no activities found to run" in lower_out or "monkey aborted" in lower_out:
                        return await failed(
                            f"启动游戏失败（{resolved_game_package}）：未找到可启动界面，请确认节点已安装对应包名"
                        )
                steps.append("game_started")
                if config.game_wait_mode == "delay":
                    await self.sleep(config.game_wait_seconds)
                else:
                    if not match_context or not self.capture_frame:
                        return await failed("screen_match 缺少就绪区域、哈希上下文或截图采集器")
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
                            return await failed("游戏就绪画面匹配超时")
                    else:
                        steps.append("game_ready_matched")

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
            return await failed(str(error))
