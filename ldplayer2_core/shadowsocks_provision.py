"""Configure Shadowsocks on one stopped LDPlayer instance using its local gateway."""

from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import re
from pathlib import Path
import sqlite3
import tempfile

from .cpu_affinity import is_non_idle
from .live_capture import AdbServerCoordinator
from .operation_records import LaunchGate, RecordError
from .proxy_config import parse_ss_client_host
from .utils import async_run_exec, CommandExecutionError


_APP = "com.github.shadowsocks"
_APP_DIR = f"/data/data/{_APP}"
_DATABASES = f"{_APP_DIR}/databases"
_DE_DATABASES = f"/data/user_de/0/{_APP}/databases"


class ProvisionError(RuntimeError):
    pass


class DatabaseReplacementError(ProvisionError):
    pass


class DatabaseRollbackError(DatabaseReplacementError):
    pass


def _profile_settings(host: str, port: int, method: str, password: str) -> dict[str, tuple[int, bytes]]:
    return {
        "proxy": (5, host.encode()), "remotePortNum": (5, str(port).encode()),
        "encMethod": (5, method.encode()), "sitekey": (5, password.encode()),
        "profileDirty": (1, b"\x00"),
    }


def _integrity(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ProvisionError("profile.db integrity check failed")


def _prepare_profile(directory: Path, host: str, port: int, method: str, password: str) -> int:
    with closing(sqlite3.connect(directory / "profile.db")) as source:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"Profile", "KeyValuePair"} <= tables:
            raise ProvisionError("profile.db requires Profile and KeyValuePair tables")
        count = source.execute("SELECT COUNT(*) FROM Profile").fetchone()[0]
        if count != 1:
            raise ProvisionError(f"profile.db requires exactly one Profile row; found {count}")
        profile_id = source.execute("SELECT id FROM Profile").fetchone()[0]
        with closing(sqlite3.connect((directory / "config.db").as_uri() + "?mode=ro", uri=True)) as config:
            entry = config.execute("SELECT valueType, value FROM KeyValuePair WHERE key='profileId'").fetchone()
            if (entry is None or entry[0] != 4 or not isinstance(entry[1], bytes)
                    or len(entry[1]) != 8 or int.from_bytes(entry[1], "big", signed=True) != profile_id):
                raise ProvisionError("config.db profileId does not match the only Profile row")

        # Capture committed WAL contents in both standalone copies.
        for name in ("original.db", "updated.db"):
            with closing(sqlite3.connect(directory / name)) as copy:
                source.backup(copy)
                if name == "updated.db":
                    with copy:
                        copy.execute(
                            "UPDATE Profile SET host=?, remotePort=?, method=?, password=? WHERE id=?",
                            (host, port, method, password, profile_id),
                        )
                        copy.executemany(
                            """INSERT INTO KeyValuePair(key, valueType, value) VALUES(?, ?, ?)
                               ON CONFLICT(key) DO UPDATE SET valueType=excluded.valueType, value=excluded.value""",
                            [(key, *entry) for key, entry in _profile_settings(host, port, method, password).items()],
                        )
                if (copy.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0
                        or copy.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",)):
                    raise ProvisionError("profile.db could not be checkpointed")
                _integrity(copy)
    return profile_id


def _verify_profile(path: Path, profile_id: int, host: str, port: int, method: str, password: str) -> None:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as copy:
        _integrity(copy)
        if copy.execute("SELECT id, host, remotePort, method, password FROM Profile").fetchall() != [
            (profile_id, host, port, method, password),
        ]:
            raise ProvisionError("device Profile verification failed")
        for key, expected in _profile_settings(host, port, method, password).items():
            if copy.execute("SELECT valueType, value FROM KeyValuePair WHERE key=?", (key,)).fetchone() != expected:
                raise ProvisionError(f"device KeyValuePair verification failed for {key}")


class ShadowsocksProvision:
    def __init__(self, paths, bridge, *, gate: LaunchGate,
                 coordinator: AdbServerCoordinator | None = None, run=async_run_exec, launch=None,
                 headless: bool = False) -> None:
        self.paths = paths
        self.bridge = bridge
        self.gate = gate
        self._coordinator = coordinator or AdbServerCoordinator()
        self._run = run
        self._launch = launch
        self._headless = headless

    def _quiet(self, **kwargs):
        if self._run is async_run_exec:
            kwargs["log_error"] = False
        return kwargs

    async def _adb(self, *argv: str, timeout: float = 15, quiet: bool = False) -> str:
        kwargs = self._quiet(timeout=timeout, log_output=False) if quiet else {"timeout": timeout, "log_output": False}
        return await self._run([self.paths.adb.strip('"'), *argv], **kwargs)

    async def _wait_boot(self, node_id: int, timeout: float) -> str:
        emulator, network = f"emulator-{5554 + 2 * node_id}", f"127.0.0.1:{5555 + 2 * node_id}"
        ld = self.paths.ldexe.strip('"')
        try:
            async with asyncio.timeout(timeout):
                async with self._coordinator.lock():
                    await self._adb("start-server")
                while True:
                    if self._headless:
                        try:
                            await self._adb("connect", network, timeout=5, quiet=True)
                            devices = [line.split()[:2] for line in (await self._adb("devices", timeout=5, quiet=True)).splitlines()]
                        except (CommandExecutionError, OSError, TimeoutError):
                            devices = []
                        if [network, "device"] in devices:
                            try:
                                boot = await self._adb("-s", network, "shell", "getprop", "sys.boot_completed", timeout=5, quiet=True)
                            except (CommandExecutionError, OSError, TimeoutError):
                                boot = ""
                                try:
                                    await self._adb("disconnect", network, timeout=3, quiet=True)
                                except (CommandExecutionError, OSError, TimeoutError):
                                    pass
                            if boot.strip() == "1":
                                return network
                        elif [network, "offline"] in devices:
                            try:
                                await self._adb("disconnect", network, timeout=3, quiet=True)
                            except (CommandExecutionError, OSError, TimeoutError):
                                pass
                        await asyncio.sleep(0.5)
                        continue
                    try:
                        boot = await self._run(
                            [ld, "-s", str(node_id), "getprop sys.boot_completed"],
                            **self._quiet(timeout=5, log_output=False),
                        )
                    except CommandExecutionError:
                        boot = ""
                    if boot.strip() == "1":
                        try:
                            devices = [line.split()[:2] for line in (await self._adb("devices", quiet=True)).splitlines()]
                        except CommandExecutionError:
                            devices = []
                        for serial in (emulator, network):
                            if [serial, "device"] in devices:
                                return serial
                        if [network, "offline"] in devices:
                            try:
                                await self._adb("disconnect", network, timeout=3, quiet=True)
                            except (CommandExecutionError, OSError, TimeoutError):
                                pass
                        elif any([serial, "offline"] in devices for serial in (emulator, network)):
                            try:
                                await self._adb("reconnect", "offline", quiet=True)
                            except CommandExecutionError:
                                pass
                        elif node_id >= 16 or not any(line and line[0] == emulator for line in devices):
                            try:
                                await self._adb("connect", network, quiet=True)
                            except CommandExecutionError:
                                pass
                    await asyncio.sleep(0.5)
        except TimeoutError:
            raise ProvisionError("Android boot or matching ADB device timed out") from None

    async def _stage_db(self, serial: str, path: Path, owner: str) -> None:
        tmp = f"{_DATABASES}/profile.db.ldp_tmp"
        await self._adb("-s", serial, "push", str(path), tmp)
        await self._adb("-s", serial, "shell", f"chown {owner} {tmp} && chmod 660 {tmp}")

    async def _replace_db(self, serial: str) -> None:
        db = f"{_DATABASES}/profile.db"
        await self._adb("-s", serial, "shell", f"mv {db}.ldp_tmp {db} && rm -f {db}-wal {db}-shm && sync")

    async def _configure(self, serial: str, host: str, port: int, method: str, password: str) -> None:
        await self._adb("-s", serial, "shell", "am", "force-stop", _APP)
        owner = (await self._adb("-s", serial, "shell", "stat", "-c", "'%u:%g'", _APP_DIR)).strip()
        if not re.fullmatch(r"[0-9]+:[0-9]+", owner):
            raise ProvisionError("invalid Shadowsocks data directory owner")
        with tempfile.TemporaryDirectory(prefix="ldp-ss-binding-") as tmp:
            directory = Path(tmp)
            for name, remote_dir in (("profile.db", _DATABASES), ("config.db", _DE_DATABASES)):
                remote = f"{remote_dir}/{name}"
                await self._adb("-s", serial, "pull", remote, str(directory / name))
                for suffix in ("-wal", "-shm"):
                    exists = (await self._adb(
                        "-s", serial, "shell", f"if test -f {remote}{suffix}; then echo 1; else echo 0; fi",
                    )).strip()
                    if exists == "1":
                        await self._adb("-s", serial, "pull", remote + suffix, str(directory / (name + suffix)))
                    elif exists != "0":
                        raise ProvisionError(f"could not verify presence of {name}{suffix}")
            profile_id = _prepare_profile(directory, host, port, method, password)
            await self._stage_db(serial, directory / "updated.db", owner)
            try:
                await self._replace_db(serial)
                verified = directory / "verified.db"
                await self._adb("-s", serial, "pull", f"{_DATABASES}/profile.db", str(verified))
                _verify_profile(verified, profile_id, host, port, method, password)
            except (OSError, sqlite3.Error, CommandExecutionError, ProvisionError, asyncio.CancelledError) as error:
                try:
                    await self._stage_db(serial, directory / "original.db", owner)
                    await self._replace_db(serial)
                    restored = directory / "restored.db"
                    await self._adb("-s", serial, "pull", f"{_DATABASES}/profile.db", str(restored))
                    if restored.read_bytes() != (directory / "original.db").read_bytes():
                        raise ProvisionError("database rollback verification failed")
                except (OSError, CommandExecutionError, ProvisionError) as rollback:
                    raise DatabaseRollbackError(
                        f"profile.db replacement failed; rollback failed ({type(rollback).__name__}); "
                        "manually inspect or resynchronize this node"
                    ) from None
                if isinstance(error, asyncio.CancelledError):
                    raise
                detail = str(error) if isinstance(error, ProvisionError) else type(error).__name__
                raise DatabaseReplacementError(f"profile.db replacement failed; original restored ({detail})") from None

    async def provision(self, payload: dict) -> dict:
        from ss2socks5.config import load_json_object, parse_gateway_config

        stage = "validate request"
        try:
            if payload.keys() - {
                "job_id", "node_id", "port", "ss_client_host", "expected_method",
                "expected_password_fingerprint", "expected_gateway_version",
            }:
                raise ProvisionError("unsupported provisioning arguments")
            job_id = payload["job_id"]
            node_id = payload["node_id"]
            port = payload["port"]
            host = parse_ss_client_host(payload["ss_client_host"])
            if (not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", job_id)
                    or type(node_id) is not int or not 0 <= node_id <= 29990
                    or type(port) is not int or not host or node_id not in self.gate.members):
                raise ProvisionError("invalid provisioning arguments")
            stage = "verify target occupancy"
            records = await self.gate.list2()
            if node_id not in records or is_non_idle(records[node_id]):
                raise ProvisionError("target is missing from list2 or still running")
            stage = "verify active gateway"
            status = await self.bridge.status(notify=False)
            version = payload["expected_gateway_version"]
            if (status.get("state") != "running" or status.get("restart_required") or status.get("last_apply_error")
                    or status.get("config_error") or status.get("active_config_version") != version):
                raise ProvisionError("gateway does not have the required active configuration")
            active = parse_gateway_config(load_json_object(self.bridge.data_dir / "active_config.json"))
            ss = active.shadowsocks
            if (active.core_id != self.bridge.core_id or active.config_version != version or not active.enabled
                    or port not in ss.listen_ports or ss.method != payload["expected_method"]
                    or sha256(ss.password.encode()).hexdigest()[:12] != payload["expected_password_fingerprint"]):
                raise ProvisionError("active Shadowsocks configuration does not match requested binding")
        except (KeyError, ValueError, TypeError, OSError, CommandExecutionError, ProvisionError) as error:
            detail = str(error) if isinstance(error, ProvisionError) else type(error).__name__
            return {"ok": False, "recovery_required": False, "error": f"{stage}: {detail}"}

        try:
            stage = "protect boot scripts"
            scripts = self.gate.records.status()
            if not scripts["ok"] or scripts["play_on_boot_files"]:
                raise ProvisionError("boot scripts changed before launch")
            stage = "launch target"
            self.gate.mark_launch(node_id)
            async with asyncio.timeout(self.gate.budget.boot):
                if self._launch is not None:
                    await self._launch(node_id, hidden=True)
                else:
                    await self._run([self.paths.ldconsole.strip('"'), "launch", "--index", str(node_id), "--hide"],
                                    timeout=self.gate.budget.boot, log_output=False)
                stage = "wait for Android and ADB"
                serial = await self._wait_boot(node_id, self.gate.budget.boot)
            stage = "configure Shadowsocks database"
            async with asyncio.timeout(self.gate.budget.operation):
                await self._configure(serial, host, port, ss.method, ss.password)
        except (OSError, sqlite3.Error, ProvisionError, RecordError, CommandExecutionError, TimeoutError, ValueError) as error:
            detail = str(error) if isinstance(error, (ProvisionError, RecordError)) else type(error).__name__
            rollback_failed = isinstance(error, DatabaseRollbackError)
            return {"ok": False, "error": f"{stage}: {detail}", "recovery_required": rollback_failed,
                    "database_replacement_failed": isinstance(error, DatabaseReplacementError),
                    "database_rollback_failed": rollback_failed}
        return {"ok": True, "database_verified": True}
