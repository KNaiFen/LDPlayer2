"""Cancelable per-node managed Android startup sequence."""
from __future__ import annotations

import asyncio
from fnmatch import fnmatchcase
from pathlib import Path
import re
import shlex
from time import monotonic
from typing import Any, Awaitable, Callable

import numpy as np

from .config import _ANDROID_ACTIVITY_RE, _ANDROID_PACKAGE_RE, BootFlowConfig, parse_game_package_patterns
from .image_hash import get_hanming, phash_image
from .live_capture import AdbRawCaptureError
from .utils import CommandExecutionError, CommandTimeoutError, async_run_exec

DEFAULT_EXECUTOR_PACKAGE = "com.xxexecutor.app"
DEFAULT_EXECUTOR_MAIN_ACTIVITY = "com.xxexecutor.app/com.xxexecutor.ui.MainActivity"
POST_BOOT_SETTLE_SECONDS = 3.0
POST_BOOT_AMS_READY_TIMEOUT_SECONDS = 15.0
COMMAND_RETRY_BACKOFFS = (2.0, 4.0)


def script_signal_remote_path(executor_package: str) -> str:
    pkg = str(executor_package or DEFAULT_EXECUTOR_PACKAGE).strip() or DEFAULT_EXECUTOR_PACKAGE
    return f"/storage/emulated/0/Android/data/{pkg}/files/public/ldp_signal.json"


def script_state_remote_path(executor_package: str) -> str:
    pkg = str(executor_package or DEFAULT_EXECUTOR_PACKAGE).strip() or DEFAULT_EXECUTOR_PACKAGE
    return f"/storage/emulated/0/Android/data/{pkg}/files/public/ldp_state.json"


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
                 adb_shell: Callable[..., Awaitable[tuple[str, int]]] | None = None,
                 adb_transport=None,
                 sleep=asyncio.sleep, clock=monotonic,
                 post_boot_settle_seconds: float = POST_BOOT_SETTLE_SECONDS,
                 boot_relogin_hook=None):
        self.adb_path, self.run, self.capture_frame = adb_path, run, capture_frame
        self.adb_shell, self.adb_transport = adb_shell, adb_transport
        self.sleep, self.clock = sleep, clock
        self.post_boot_settle_seconds = max(0.0, float(post_boot_settle_seconds))
        self.boot_relogin_hook = boot_relogin_hook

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
        memory_trim_applied = False

        async def command(*args: str, quiet: bool = False, timeout: float = 15) -> str:
            parts = tuple(map(str, args))
            safe_tcp = (
                parts[:2] == ("getprop", "sys.boot_completed")
                or parts[:3] == ("service", "check", "activity")
                or parts == ("id", "-u")
                or parts[:4] == ("ip", "link", "show", "tun0")
                or parts[:3] == ("pm", "list", "packages") and "-3" in parts
                or parts[:3] == ("cmd", "package", "resolve-activity")
                or parts[:2] == ("rm", "-f") and any("ldp_signal.json" in part or "ldp_state.json" in part for part in parts[2:])
            )
            if safe_tcp and self.adb_shell is not None:
                shell_command = str(args[0]) if len(args) == 1 else shlex.join(parts)
                try:
                    output, returncode = await self.adb_shell(
                        node_id, shell_command, timeout=timeout, max_bytes=4 * 1024 * 1024,
                        prefer_network_serial=True,
                    )
                except Exception as error:
                    if ((getattr(error, "reason", None) != "transport_unavailable"
                         and not isinstance(error, ConnectionError)) or getattr(error, "submitted", False)):
                        raise CommandExecutionError(f"ADB TCP command failed: {error}") from error
                else:
                    if returncode != 0:
                        raise CommandExecutionError(
                            f"ADB TCP command exited with {returncode}",
                            signed_return_code=returncode, stdout=output,
                        )
                    return output
            kwargs = {"timeout": timeout, "log_output": False}
            if quiet and self.run is async_run_exec:
                kwargs["log_error"] = False
            return await self.run([adb, "-s", serial, "shell", *args], **kwargs)

        async def connect() -> None:
            if self.adb_transport is not None:
                try:
                    if await self.adb_transport.ensure_network_serial(int(node_id)):
                        return
                    raise CommandExecutionError(f"ADB TCP connect failed for {serial}")
                except ConnectionRefusedError:
                    pass
                except (AdbRawCaptureError, OSError, TimeoutError) as error:
                    raise CommandExecutionError(f"ADB TCP connect failed: {error}") from error
            kwargs = {"timeout": 5, "log_output": False}
            if self.run is async_run_exec:
                kwargs["log_error"] = False
            await self.run([adb, "connect", serial], **kwargs)

        async def disconnect() -> None:
            if self.adb_transport is not None:
                disconnect_fn = getattr(self.adb_transport, "disconnect_network_serial", None)
                if callable(disconnect_fn):
                    try:
                        await disconnect_fn(int(node_id))
                    except (AdbRawCaptureError, ConnectionError, OSError, TimeoutError):
                        pass
                else:
                    clear_fn = getattr(self.adb_transport, "clear_serial_cache", None)
                    if callable(clear_fn):
                        clear_fn(int(node_id))
                return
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

        async def _probe_tun0() -> str:
            try:
                output = await command("ip", "link", "show", "tun0", quiet=True, timeout=8)
            except (CommandTimeoutError, OSError, TimeoutError):
                return "unknown"
            except CommandExecutionError as error:
                text = f"{error}\n{error.stdout}\n{error.stderr}".lower()
                if "tun0" in text and any(marker in text for marker in (
                    "does not exist", "can't find device", "cannot find device", "no such device",
                )):
                    return "down"
                return "unknown"
            return "up" if "UP" in output.upper() else "down"

        async def probe_tun0_with_reconnect() -> str:
            state = await _probe_tun0()
            for delay in COMMAND_RETRY_BACKOFFS:
                if state != "unknown":
                    return state
                await reconnect_with_backoff(delay)
                state = await _probe_tun0()
            return state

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
                "memory_trim_applied": memory_trim_applied,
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

            if config.guest_memory_trim_enabled:
                trim_cmd = (
                    "stop cameraserver; service_camera=$?; stop drm; service_drm=$?; "
                    "stop mediadrm; service_mediadrm=$?; "
                    "if [ $service_camera -eq 0 ] && [ $service_drm -eq 0 ] && [ $service_mediadrm -eq 0 ]; "
                    "then echo MEMORY_TRIM_1=ok; else echo MEMORY_TRIM_1=failed; fi; "
                    "setprop phone.disable_audio 1 && echo MEMORY_TRIM_2=ok || echo MEMORY_TRIM_2=failed; "
                    "logcat -G 64K && echo MEMORY_TRIM_3=ok || echo MEMORY_TRIM_3=failed; "
                    "found=0; failed=0; "
                    "for f in /sys/block/sd*/queue/read_ahead_kb; do [ -w $f ] || continue; "
                    "found=1; echo 16 > $f || failed=1; done; "
                    "if [ $found -eq 1 ] && [ $failed -eq 0 ]; then echo MEMORY_TRIM_4=ok; "
                    "else echo MEMORY_TRIM_4=failed; fi; "
                    "failed=0; echo 200 > /proc/sys/vm/vfs_cache_pressure || failed=1; "
                    "echo 2 > /proc/sys/vm/dirty_background_ratio || failed=1; "
                    "echo 5 > /proc/sys/vm/dirty_ratio || failed=1; "
                    "echo 100 > /proc/sys/vm/dirty_expire_centisecs || failed=1; "
                    "if [ $failed -eq 0 ]; then echo MEMORY_TRIM_5=ok; else echo MEMORY_TRIM_5=failed; fi"
                )
                try:
                    uid = (await command("id", "-u", quiet=True, timeout=5)).strip()
                    if uid != "0":
                        warnings.append("客机轻量化未执行：ADB shell 不是 UID 0")
                    else:
                        output = await command(trim_cmd, timeout=20)
                        statuses = re.findall(
                            r"(?m)^MEMORY_TRIM_([1-5])=(ok|failed)\r?$",
                            output.replace("\r\n", "\n"),
                        )
                        memory_trim_applied = (
                            {number for number, _ in statuses} == {"1", "2", "3", "4", "5"}
                            and all(status == "ok" for _, status in statuses)
                        )
                        if not memory_trim_applied:
                            failed_steps = [f"步骤 {number} {status}" for number, status in statuses if status != "ok"]
                            reported = {number for number, _ in statuses}
                            failed_steps.extend(f"步骤 {number} 无结果" for number in "12345" if number not in reported)
                            warnings.append("客机轻量化部分操作失败：" + ", ".join(failed_steps))
                        else:
                            steps.append("guest_memory_trim_applied")
                except Exception as error:
                    warnings.append(f"客机轻量化未执行：{error}")

            if config.proxy_enabled:
                tun_state = await probe_tun0_with_reconnect()
                if tun_state == "unknown":
                    return await failed("检查代理 VPN tun0 状态时 ADB 通信异常", retryable=True)
                if tun_state == "up":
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
                                post_state = await probe_tun0_with_reconnect()
                                if post_state == "unknown":
                                    return await failed("检查代理 VPN tun0 状态时 ADB 通信异常", retryable=True)
                                if post_state == "up":
                                    break
                            try:
                                await command("am", "start", "-n", f"{config.proxy_package}/.QuickToggleShortcut",
                                              quiet=not is_last, timeout=15)
                                break
                            except (CommandExecutionError, OSError, TimeoutError):
                                if is_last:
                                    # Final check in case the last toggle succeeded right as ADB timed out.
                                    await reconnect_with_backoff(1.0)
                                    final_state = await probe_tun0_with_reconnect()
                                    if final_state == "up":
                                        break
                                    if final_state == "unknown":
                                        return await failed("检查代理 VPN tun0 状态时 ADB 通信异常", retryable=True)
                                    raise
                    else:
                        await command_retry("monkey", "-p", config.proxy_package, "-c",
                                            "android.intent.category.LAUNCHER", "1")
                        await self.sleep(3)
                        await command_retry("input", "tap", str(config.proxy_tap_x), str(config.proxy_tap_y))
                    if config.proxy_verify_vpn:
                        deadline = self.clock() + config.proxy_timeout_seconds
                        while True:
                            tun_state = await _probe_tun0()
                            if tun_state == "up":
                                break
                            if self.clock() >= deadline:
                                return await failed("代理 VPN tun0 在限定时间内未进入 UP 状态", retryable=True)
                            if tun_state == "unknown":
                                await reconnect_with_backoff(1.0)
                            else:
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
                        if activity_pkg == resolved_game_package:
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
                relogin = await self._boot_relogin(node_id, resolved_game_package, steps, warnings)
                if relogin == "reboot":
                    return await failed("自动重登双态检测超时", retryable=True)
                if relogin == "abort":
                    return {**(await failed("自动重登已中止", retryable=False)), "boot_relogin_aborted": True}
                if relogin is None and config.game_wait_mode == "delay":
                    await self.sleep(config.game_wait_seconds)
                elif relogin is None:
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
                try:
                    await command("rm", "-f", script_state_remote_path(config.executor_package),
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
                                      "steps": steps, "warnings": warnings,
                                      "memory_trim_applied": memory_trim_applied}
            if resolved_game_package:
                result["game_package"] = resolved_game_package
            return result
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return await failed(str(error), retryable=True)

    async def _boot_relogin(self, node_id: int, package: str, steps: list[str], warnings: list[str]) -> str | None:
        hook = self.boot_relogin_hook
        if hook is None:
            return None
        # login_automation also uses this module's game package resolver.
        from .login_automation import LoginAutomationError, LoginAutomationRunner

        safe_error_codes = frozenset({
            "login_guard_triggered", "explicit_pause_step", "step_timeout_manual",
            "non_ascii_input_unsupported", "repeated_password_input", "unattended_missing_success_evidence",
            "login_step_timeout", "login_step_no_point", "input_text_failed",
            "screencap_timeout", "screencap_failed", "relogin_timeout", "relogin_failed",
        })

        def normalize_error_code(code: Any) -> str:
            text = str(code or "").strip()
            return text if text in safe_error_codes else "relogin_failed"

        async def report(outcome: str, **details: Any) -> bool:
            if "error_code" in details and details["error_code"] is not None:
                details["error_code"] = normalize_error_code(details["error_code"])
            try:
                result = await hook.report(node_id, outcome=outcome, **details)
                if isinstance(result, dict) and result.get("stale"):
                    warnings.append("自动重登报告已过期")
                    return False
                return True
            except (OSError, TimeoutError, ValueError):
                warnings.append("未能确认自动重登报告")
                return False

        try:
            try:
                async with asyncio.timeout(5):
                    plan = await hook.fetch_detect_plan(node_id, package)
            except (OSError, TimeoutError, ValueError):
                warnings.append("未能获取自动重登检测计划")
                return None
            if not plan["eligible"]:
                return None

            detection = plan["relogin_detection"]
            await self.sleep(3)
            try:
                runner = LoginAutomationRunner(
                    self._adb(), node_id, plan, plan["assets_b64"], {}, run=self.run,
                    capture_bgr=(lambda: self.capture_frame(node_id)) if self.capture_frame is not None else None,
                    adb_transport=self.adb_transport,
                )
                state = (await runner.detect_login_state(detection))["state"]
            except (LoginAutomationError, CommandExecutionError, OSError, TimeoutError, ValueError):
                state = "timeout"
            if state == "logged_in":
                await report("logged_in")
                steps.append("boot_relogin_already_logged_in")
                return "continue"
            if state in {"timeout", "ambiguous"}:
                await report("detect_timeout")
                warnings.append("自动重登双态检测超时" if state == "timeout" else "自动重登双态同时命中，略过重登")
                return "reboot" if state == "timeout" and detection["on_detect_timeout"] == "reboot" else "continue"

            try:
                acquired = await hook.acquire(node_id, package)
            except ValueError as error:
                if getattr(error, "status_code", None) == 409:
                    warnings.append("自动重登计划在领密前已变更，回退常规启动")
                    return "continue"
                warnings.append("未能领取自动重登凭据")
                return "abort"
            except (OSError, TimeoutError):
                warnings.append("未能领取自动重登凭据")
                return "abort"
            credentials = acquired["credentials"]
            try:
                async with asyncio.timeout(90):
                    runner = LoginAutomationRunner(
                        self._adb(), node_id, acquired["template"], acquired["assets_b64"], credentials, run=self.run,
                        capture_bgr=(lambda: self.capture_frame(node_id)) if self.capture_frame is not None else None,
                        adb_transport=self.adb_transport,
                    )
                    result = await runner.run_flow(skip_launch_game=True, unattended=True)
            except TimeoutError:
                result = {"outcome": "failed", "error_code": "relogin_timeout"}
            except LoginAutomationError as error:
                result = {"outcome": "failed", "error_code": normalize_error_code(error.code)}
            except Exception:
                # Once issued, all execution errors go through the same credential-free terminal report.
                result = {"outcome": "failed", "error_code": "relogin_failed"}
            finally:
                credentials.clear()
            attempt_id = acquired["attempt_id"]
            if result.get("ok"):
                if await report("succeeded", attempt_id=attempt_id):
                    steps.append("boot_relogin_succeeded")
                    return "continue"
            else:
                await report(
                    result.get("outcome") or "failed",
                    attempt_id=attempt_id,
                    matched_guard=result.get("guard_id"),
                    error_code=normalize_error_code(result.get("error_code") or "relogin_failed"),
                )
            return "abort"
        finally:
            finish_node = getattr(hook, "finish_node", None)
            if callable(finish_node):
                finish_node(node_id)
