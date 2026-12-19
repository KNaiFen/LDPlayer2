from __future__ import annotations

import asyncio
from pathlib import Path
from time import monotonic
from typing import Any

PROXY_COMMANDS = {
    "proxy_probe_now": "op.probe_now",
    "proxy_ddns_sync_now": "op.ddns_sync_now",
    "proxy_set_egress_disable": "op.set_egress_disable",
    "proxy_release_egress_disable": "op.release_egress_disable",
    "proxy_restart": "gateway.restart",
}


class ProxyBridge:
    def __init__(self, data_dir: Path, core_id: str) -> None:
        self.data_dir = data_dir
        self.core_id = core_id
        self.updated = asyncio.Event()
        self.config_error: str | None = None
        self.notified: tuple[str, str] | None = None
        self.notify_retry_delays = (10.0, 30.0, 60.0)
        self._notify_generation: tuple[str, str] | None = None
        self._notify_retry_step = 0
        self._notify_retry_at = 0.0

    @staticmethod
    def available() -> bool:
        try:
            from ss2socks5.gateway import send_gateway_control_request  # noqa: F401
        except ImportError:
            return False
        return True

    async def save_desired(self, payload: Any) -> None:
        from ss2socks5.config import atomic_write_json, parse_gateway_config

        try:
            if not isinstance(payload, dict) or payload.get("core_id") != self.core_id:
                raise ValueError("invalid gateway config target")
            parse_gateway_config(payload)
            write = asyncio.create_task(asyncio.to_thread(
                atomic_write_json, self.data_dir / "desired_config.json", payload, last_good=True,
            ))
            # Drain a started write before the next control connection can write a newer version.
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await asyncio.gather(write, return_exceptions=True)
                raise
        except (OSError, TypeError, ValueError, KeyError) as error:
            self.config_error = f"gateway configuration could not be saved ({type(error).__name__})"
        else:
            self.config_error = None
            self.notified = None
        self.updated.set()

    async def status(self, *, notify: bool = True) -> dict:
        from ss2socks5.gateway import send_gateway_control_request

        try:
            status = await send_gateway_control_request(self.data_dir, "status.get", timeout=2)
            if status.get("ok") is not True or not status.get("instance_id"):
                raise ValueError("invalid gateway status receipt")
        except (OSError, ValueError, TypeError, KeyError, TimeoutError) as error:
            status = {"state": "offline", "control_error": type(error).__name__}
        else:
            if notify:
                status = await self._notify_desired(status)
        status.pop("ok", None)
        status["code_update_pending"] = await asyncio.to_thread((self.data_dir / "code_update_pending.json").is_file)
        status["config_error"] = self.config_error
        return status

    @staticmethod
    def _config_converged(status: dict, version: str) -> bool:
        return not status.get("last_apply_error") and (
            status.get("active_config_version") == version
            or (status.get("desired_config_version") == version and status.get("restart_required") is True)
        )

    async def _notify_desired(self, status: dict) -> dict:
        from ss2socks5.config import load_json_object
        from ss2socks5.gateway import send_gateway_control_request

        try:
            desired = await asyncio.to_thread(load_json_object, self.data_dir / "desired_config.json")
        except FileNotFoundError:
            return status
        except (OSError, ValueError) as error:
            return {**status, "control_error": type(error).__name__}
        version = desired.get("config_version")
        if not isinstance(version, str) or not version:
            return status
        generation = status["instance_id"], version
        if generation != self._notify_generation:
            self.notified = None
            self._notify_generation = generation
            self._notify_retry_step = 0
            self._notify_retry_at = 0.0
        # A cold pending configuration may have already changed hot fields while
        # reporting an older active version. A disk rollback still needs notice.
        if status.get("desired_config_version") == version and self._config_converged(status, version):
            self._notify_retry_step = 0
            self._notify_retry_at = 0.0
            return status
        self.notified = None
        if monotonic() < self._notify_retry_at:
            return status

        try:
            receipt = await send_gateway_control_request(self.data_dir, "config.notify", timeout=2)
        except (OSError, ValueError, TypeError, KeyError, TimeoutError) as error:
            status = {**status, "control_error": type(error).__name__}
        else:
            if receipt.get("instance_id"):
                status = receipt
                if receipt.get("ok") is True and self._config_converged(receipt, version):
                    self.notified = self._notify_generation = (receipt["instance_id"], version)
                    self._notify_retry_step = 0
                    self._notify_retry_at = 0.0
                    return status
            else:
                status = {**status, "control_error": "config.notify rejected"}
        last_step = len(self.notify_retry_delays) - 1
        self._notify_retry_at = monotonic() + self.notify_retry_delays[self._notify_retry_step]
        self._notify_retry_step = min(last_step, self._notify_retry_step + 1)
        return status

    async def command(self, command: str, payload: dict) -> dict:
        from ss2socks5.gateway import send_gateway_control_request

        try:
            response = await send_gateway_control_request(self.data_dir, PROXY_COMMANDS[command], payload, timeout=4)
        except (OSError, TimeoutError, ValueError, TypeError, KeyError) as error:
            return {"ok": False, "error": f"gateway unavailable ({type(error).__name__})", "error_code": "gateway_unavailable"}
        if command == "proxy_probe_now" and response.get("ok"):
            response.setdefault("probe_round", None)
        return response
