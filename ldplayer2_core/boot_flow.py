"""Cancelable per-node managed Android startup sequence."""
from __future__ import annotations

import asyncio
from pathlib import Path
from time import monotonic
from typing import Any, Awaitable, Callable

import numpy as np

from .config import BootFlowConfig
from .image_hash import get_hanming, phash_image
from .utils import CommandExecutionError, async_run_exec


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

        async def command(*args: str) -> str:
            return await self.run([adb, "-s", serial, "shell", *args], timeout=8, log_output=False)

        async def connect() -> None:
            await self.run([adb, "connect", serial], timeout=5, log_output=False)

        async def disconnect() -> None:
            try:
                await self.run([adb, "disconnect", serial], timeout=3, log_output=False)
            except (CommandExecutionError, OSError, TimeoutError):
                pass

        async def failed(message: str) -> dict:
            return {"ok": False, "node_id": int(node_id), "status": "failed", "steps": steps,
                    "warnings": warnings, "error": message}

        try:
            deadline = self.clock() + 90
            while True:
                try:
                    await connect()
                    boot_completed = (await command("getprop", "sys.boot_completed")).strip()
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
                    link = await command("ip", "link", "show", "tun0")
                except (CommandExecutionError, OSError, TimeoutError):
                    link = ""
                if "UP" in link.upper():
                    steps.append("proxy_already_up")
                else:
                    if config.proxy_connect_mode == "quick_toggle":
                        await command("am", "start", "-n", f"{config.proxy_package}/.QuickToggleShortcut")
                    else:
                        await command("monkey", "-p", config.proxy_package, "-c",
                                      "android.intent.category.LAUNCHER", "1")
                        await self.sleep(3)
                        await command("input", "tap", str(config.proxy_tap_x), str(config.proxy_tap_y))
                    if config.proxy_verify_vpn:
                        deadline = self.clock() + config.proxy_timeout_seconds
                        while True:
                            try:
                                link = await command("ip", "link", "show", "tun0")
                            except (CommandExecutionError, OSError, TimeoutError):
                                link = ""
                            if "UP" in link.upper():
                                break
                            if self.clock() >= deadline:
                                return await failed("代理 VPN tun0 在限定时间内未进入 UP 状态")
                            await self.sleep(1)
                    steps.append("proxy_started")

            if config.executor_enabled:
                await command("monkey", "-p", config.executor_package, "-c",
                              "android.intent.category.LAUNCHER", "1")
                await self.sleep(config.executor_ready_delay_seconds)
                steps.append("executor_started")

            if config.game_package:
                if config.game_activity:
                    component = config.game_activity if "/" in config.game_activity else \
                        f"{config.game_package}/{config.game_activity}"
                    await command("am", "start", "-n", component)
                else:
                    await command("monkey", "-p", config.game_package, "-c",
                                  "android.intent.category.LAUNCHER", "1")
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
                await command("am", "startservice", "-n",
                              f"{config.executor_package}/com.xxexecutor.engine.EngineForegroundService", "-a",
                              "com.xxexecutor.engine.RUN_SELECTED", "--ez", "auto_confirm_ui",
                              "true" if config.script_auto_confirm_ui else "false")
            else:
                for step in config.script_tap_steps:
                    await command("input", "tap", str(step.x), str(step.y))
                    await self.sleep(step.delay_ms / 1000)
            steps.append("script_triggered")
            return {"ok": True, "node_id": int(node_id), "status": "succeeded", "steps": steps,
                    "warnings": warnings}
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return await failed(str(error))
