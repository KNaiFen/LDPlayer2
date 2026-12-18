from __future__ import annotations

import asyncio
from contextlib import suppress
import hmac
import json
import logging
import os
from dataclasses import replace
from pathlib import Path
import secrets
import time
from uuid import uuid4

from .config import (
    DirectEgressConfig, GatewayRuntimeConfig, atomic_write_json, diff_restart_required_fields, load_json_object,
    merge_hot_config, parse_gateway_config, recover_json,
)
from .ddns_sender import ProxyDDNSService
from .monitor import ProxyMonitorService
from .routing import PortRouteSnapshot, build_port_route_snapshot
from .runtime_stats import RuntimeStats
from .server import SS2Socks5Server, wait_closed
from .shutdown import StopSignalHandlers


LOG = logging.getLogger(__name__)
RESTART_EXIT_CODE = 75
CONTROL_HOST = "127.0.0.1"
CONTROL_READ_TIMEOUT = 15.0


class ProxyGateway:
    def __init__(self, core_id: str, data_dir: Path) -> None:
        self.core_id = core_id
        self.data_dir = Path(data_dir)
        self.instance_id = uuid4().hex
        self.token = secrets.token_urlsafe(32)
        self.started_at = time.time()
        self.stop = asyncio.Event()
        self.exit_code = 0
        self.state = "starting"
        self.last_error: str | None = None
        self.last_apply_error: str | None = None
        self.active: GatewayRuntimeConfig | None = None
        self.desired: GatewayRuntimeConfig | None = None
        self.server: SS2Socks5Server | None = None
        self.ddns = ProxyDDNSService()
        self.monitor = ProxyMonitorService(self.data_dir / "monitor.sqlite3", self._refresh_routes)
        self._idle_stats = RuntimeStats()
        self._control: asyncio.Server | None = None
        self._clients: set[asyncio.Task] = set()
        self._apply_lock = asyncio.Lock()

    async def run(self) -> int:
        signals = StopSignalHandlers(self.stop)
        signals.install()
        try:
            await self.start()
            await self.stop.wait()
            return self.exit_code
        finally:
            try:
                await self.close()
            finally:
                signals.close()

    async def start(self) -> None:
        async with self._apply_lock:
            self._control = await asyncio.start_server(self._handle_control, CONTROL_HOST, 0)
            atomic_write_json(self.data_dir / "control.json", {
                "instance_id": self.instance_id, "pid": os.getpid(), "host": CONTROL_HOST,
                "port": self._control.sockets[0].getsockname()[1], "token": self.token,
                "started_at": self.started_at,
            })
            await self._startup_config()

    def _read_config(self, filename: str) -> GatewayRuntimeConfig | None:
        def parse(raw: dict) -> GatewayRuntimeConfig:
            config = parse_gateway_config(raw)
            if config.core_id != self.core_id:
                raise ValueError("configuration core_id does not match the gateway")
            return config

        return recover_json(self.data_dir / filename, parse)

    async def _startup_config(self) -> None:
        active = desired = None
        read_error = None
        for filename in ("active_config.json", "desired_config.json"):
            try:
                config = self._read_config(filename)
                if filename == "active_config.json":
                    active = config
                else:
                    desired = config
            except (OSError, ValueError) as exc:
                read_error = f"{filename}: {exc}"
                LOG.warning("%s", read_error)
        self.desired = desired

        marker_path = self.data_dir / "apply_desired_restart.json"
        marker = None
        try:
            marker = load_json_object(marker_path)
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            read_error = f"restart marker: {exc}"
        finally:
            marker_path.unlink(missing_ok=True)

        if marker is not None:
            if desired is not None and desired.config_version == marker.get("target_config_version"):
                if await self._try_apply(desired, persist=True):
                    return
                failure = self.last_apply_error
                if active is not None and await self._try_apply(active, persist=False):
                    self.last_error = self.last_apply_error = failure
                elif active is not None:
                    self.last_error = self.last_apply_error = f"{failure}; fallback failed: {self.last_apply_error}"
                return
            read_error = "restart target does not match desired_config.json"

        if active is not None:
            candidate = active
            if desired is not None and marker is None:
                candidate = self._candidate(active, desired)
            if await self._try_apply(candidate, persist=candidate != active):
                self.last_error = read_error
            elif candidate != active:
                failure = self.last_apply_error
                if await self._try_apply(active, persist=False):
                    self.last_error = self.last_apply_error = failure
                else:
                    self.last_error = self.last_apply_error = f"{failure}; fallback failed: {self.last_apply_error}"
        elif desired is not None and marker is None:
            await self._try_apply(desired, persist=True)
        else:
            self.last_error = read_error
            self.state = "error" if read_error else "disabled"

    @staticmethod
    def _candidate(active: GatewayRuntimeConfig, desired: GatewayRuntimeConfig) -> GatewayRuntimeConfig:
        if not desired.enabled or not diff_restart_required_fields(active, desired):
            return desired
        return replace(merge_hot_config(active, desired), enabled=active.enabled)

    async def _try_apply(self, config: GatewayRuntimeConfig, *, persist: bool) -> bool:
        try:
            await self._apply(config, persist=persist)
        except (OSError, ValueError) as exc:
            self.last_error = self.last_apply_error = f"apply {config.config_version}: {exc}"
            LOG.error("%s", self.last_apply_error)
            if self.server is None:
                self.state = "error"
            return False
        self.last_error = self.last_apply_error = None
        return True

    async def _apply(self, config: GatewayRuntimeConfig, *, persist: bool) -> None:
        if config.enabled and self.server is None:
            await self.monitor.configure(config)
            candidate = SS2Socks5Server(config, self._routes(config))
            try:
                await candidate.start()
                await candidate.update_runtime_state(config, self._routes(config, candidate.snapshot))
                if persist:
                    atomic_write_json(self.data_dir / "active_config.json", config, last_good=True)
            except (Exception, asyncio.CancelledError):
                await candidate.close()
                if self.active is None:
                    await self.monitor.stop()
                else:
                    await self.monitor.configure(self.active)
                raise
            self.server = candidate
        else:
            if persist:
                atomic_write_json(self.data_dir / "active_config.json", config, last_good=True)
            if not config.enabled and self.server is not None:
                server, self.server = self.server, None
                await server.close()
            await self.monitor.configure(config)
            if self.server is not None:
                await self.server.update_runtime_state(config, self._routes(config, self.server.snapshot))
        self.active = config
        await self.ddns.configure(config)
        self.state = "running" if config.enabled else "disabled"

    def _routes(self, config: GatewayRuntimeConfig, old: PortRouteSnapshot | None = None) -> PortRouteSnapshot:
        return build_port_route_snapshot(config, self.monitor.disabled_egress_ids, old)

    async def _refresh_routes(self) -> None:
        server = self.server
        if server is not None:
            await server.update_runtime_state(server.config, self._routes(server.config, server.snapshot))

    def status(self) -> dict:
        cold_fields = (
            diff_restart_required_fields(self.active, self.desired)
            if self.active and self.desired and self.desired.enabled else []
        )
        routes = self.server.snapshot.routes if self.server else {}
        by_egress: dict[str, int] = {}
        available = fallback = 0
        for route in routes.values():
            if route.active_egress:
                id_ = route.active_egress.id
                by_egress[id_] = by_egress.get(id_, 0) + 1
                available += 1
                fallback += route.is_fallback
        return {
            "instance_id": self.instance_id, "pid": os.getpid(), "core_id": self.core_id,
            "state": self.state, "started_at": self.started_at,
            "active_config_version": self.active.config_version if self.active else None,
            "desired_config_version": self.desired.config_version if self.desired else None,
            "restart_required": bool(cold_fields), "restart_required_fields": cold_fields,
            "last_error": self.last_error, "last_apply_error": self.last_apply_error,
            "stats": (self.server.stats if self.server else self._idle_stats).snapshot(),
            "routing_summary": {
                "port_count": len(routes), "available_ports": available, "fallback_ports": fallback,
                "unavailable_ports": len(routes) - available, "active_ports_by_egress": by_egress,
            },
            "port_routes": {
                str(port): {
                    "primary_slot_id": route.primary_slot_id,
                    "primary_egress_id": route.primary_egress_id,
                    "active_egress_id": route.active_egress.id if route.active_egress else None,
                    "active_egress_type": (
                        "direct" if isinstance(route.active_egress, DirectEgressConfig)
                        else "socks5" if route.active_egress is not None else None
                    ),
                    "is_fallback": route.is_fallback,
                    "unavailable_reason": route.unavailable_reason,
                }
                for port, route in routes.items()
            },
            "egresses": self.monitor.egresses, "ddns": self.ddns.snapshot(),
            "monitor_degraded": self.monitor.error is not None, "monitor_error": self.monitor.error,
            "monitor_probe_round": self.monitor.completed_probe_round,
            "monitor_last_completed_at": self.monitor.last_probe_completed_at,
        }

    async def _dispatch(self, action: str, payload: dict) -> dict:
        if action == "status.get":
            return {"ok": True, **self.status()}
        async with self._apply_lock:
            if self.exit_code == RESTART_EXIT_CODE:
                return {"ok": False, "error": "gateway is restarting"}
            if action == "config.notify":
                desired = self._read_config("desired_config.json")
                if desired is None:
                    raise ValueError("desired_config.json is missing")
                self.desired = desired
                candidate = self._candidate(self.active, desired) if self.active else desired
                ok = await self._try_apply(candidate, persist=candidate != self.active)
                return {"ok": ok, **self.status()}
            if action == "gateway.restart":
                expected = payload.get("expected_instance_id")
                target = payload.get("target_config_version")
                if not isinstance(expected, str) or not expected:
                    raise ValueError("expected_instance_id must be a non-empty string")
                if not isinstance(target, str) or not target:
                    raise ValueError("target_config_version must be a non-empty string")
                if expected != self.instance_id:
                    raise ValueError("expected_instance_id does not match")
                desired = self._read_config("desired_config.json")
                if desired is None or target != desired.config_version:
                    raise ValueError("target_config_version does not match desired config")
                atomic_write_json(self.data_dir / "apply_desired_restart.json", {
                    "target_config_version": desired.config_version, "requested_at": time.time(),
                })
                self.exit_code = RESTART_EXIT_CODE
                return {"ok": True, "accepted": True}
            if action == "op.probe_now":
                result = self.monitor.trigger_probe_now()
                # Older Core callers treat accepted as an IPC acknowledgement, even with no target.
                return {**result, "ok": True, "accepted": True, "op_id": uuid4().hex, "instance_id": self.instance_id}
            elif action == "op.ddns_sync_now":
                self.ddns.trigger_sync_now()
            elif action in ("op.set_egress_disable", "op.release_egress_disable"):
                id_, reason = payload.get("egress_id"), payload.get("reason", "")
                active = self.active
                if not isinstance(id_, str) or active is None or (
                    id_ not in active.direct_egresses and id_ not in active.socks5_egresses
                ):
                    raise ValueError("unknown egress_id")
                if not isinstance(reason, str):
                    raise ValueError("reason must be a string")
                if action == "op.set_egress_disable":
                    duration = payload.get("duration_seconds")
                    if duration is not None and (
                        type(duration) not in (int, float) or not 0 < duration <= 1e15
                    ):
                        raise ValueError("duration_seconds must be positive and finite or null")
                    await self.monitor.set_manual_disable(id_, duration, reason)
                else:
                    target = payload.get("target")
                    if target not in ("manual", "auto", "all"):
                        raise ValueError("target must be manual, auto or all")
                    await self.monitor.release_disable(id_, target, reason)
            else:
                raise ValueError("unknown action")
            return {"ok": True, "accepted": True, "op_id": uuid4().hex}

    async def _handle_control(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            while line := await asyncio.wait_for(reader.readline(), CONTROL_READ_TIMEOUT):
                restart = False
                try:
                    request = json.loads(line)
                except ValueError:
                    return
                try:
                    token = request.get("token") if isinstance(request, dict) else None
                    if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.token.encode()):
                        return
                    action, payload = request.get("action"), request.get("payload", {})
                    if not isinstance(action, str) or not isinstance(payload, dict):
                        raise ValueError("expected action string and object payload")
                    response = await self._dispatch(action, payload)
                    restart = action == "gateway.restart" and response["ok"]
                except (ValueError, TypeError) as exc:
                    response = {"ok": False, "error": str(exc)}
                except Exception as exc:
                    LOG.exception("control request failed")
                    response = {"ok": False, "error": type(exc).__name__}
                try:
                    writer.write(json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
                    await asyncio.wait_for(writer.drain(), CONTROL_READ_TIMEOUT)
                finally:
                    if restart:
                        self.stop.set()
                if restart:
                    return
        except (OSError, TimeoutError, ValueError):
            LOG.debug("control connection closed during I/O", exc_info=True)
        finally:
            try:
                writer.close()
                await wait_closed(writer)
            finally:
                self._clients.discard(task)

    async def close(self) -> None:
        if self._control is not None:
            self._control.close()
            await self._control.wait_closed()
            self._control = None
        # Let any accepted configuration mutation finish before shutting down services.
        async with self._apply_lock:
            clients = tuple(self._clients)
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await self.ddns.configure(None)
            await self.monitor.stop()
            if self.server is not None:
                await self.server.close()
                self.server = None
            path = self.data_dir / "control.json"
            with suppress(FileNotFoundError):
                if load_json_object(path).get("instance_id") == self.instance_id:
                    path.unlink()


async def send_gateway_control_request(data_dir, action, payload=None, timeout=5.0) -> dict:
    async with asyncio.timeout(timeout):
        control = await asyncio.to_thread(load_json_object, Path(data_dir) / "control.json")
        if control["host"] != CONTROL_HOST:
            raise ValueError("gateway control host must be loopback")
        reader, writer = await asyncio.open_connection(CONTROL_HOST, control["port"], limit=8 * 1024 * 1024)
        try:
            message = {"token": control["token"], "action": action, "payload": {} if payload is None else payload}
            writer.write(json.dumps(message, allow_nan=False).encode("utf-8") + b"\n")
            await writer.drain()
            line = await reader.readline()
            if not line:
                raise ConnectionError("gateway closed the control connection without a reply")
            return json.loads(line)
        finally:
            writer.close()
            await wait_closed(writer)
