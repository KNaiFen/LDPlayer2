"""Configure Shadowsocks on one stopped LDPlayer instance using its local gateway."""

from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import os
import re
from pathlib import Path
import sqlite3
import tempfile

from .cpu_affinity import LDPlayerProcessRecord, parse_ldplayer_list2
from .live_capture import AdbServerCoordinator
from .logger import log
from .operation_records import OperationRecords, RecordError
from .proxy_config import parse_ss_client_host
from .utils import async_run_exec, CommandExecutionError


PROVISION_COMMANDS = frozenset({"ss_provision_preflight", "ss_provision_node", "ss_provision_recover"})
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


def _running(record: LDPlayerProcessRecord | None) -> bool:
    return record is not None and (
        record.android_started or record.starting or record.dnplayer_pid is not None or record.vbox_pid is not None
    )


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
    quit_timeout_seconds: float = 35.0
    quit_retry_interval_seconds: float = 5.0
    quit_force_kill_after_seconds: float = 15.0
    quit_poll_interval_seconds: float = 0.5
    quit_settle_seconds: float = 1.0

    def __init__(self, commands, bridge, *, records_dir: Path | None = None,
                 coordinator: AdbServerCoordinator | None = None, run=async_run_exec) -> None:
        self.commands = commands
        self.bridge = bridge
        self.records = OperationRecords(
            commands.paths.ldconsole, bridge.data_dir / "binding_recovery.json", records_dir=records_dir,
        )
        self._coordinator = coordinator or AdbServerCoordinator()
        self._run = run
        self._allow_force_kill = os.name == "nt"

    async def _list2(self) -> dict[int, LDPlayerProcessRecord]:
        output = await self._run([self.commands.paths.ldconsole, "list2"], timeout=5, encoding="gbk", log_output=False)
        records = parse_ldplayer_list2(output)
        if not records or len(records) != sum(bool(line.strip()) for line in output.splitlines()) or "\ufffd" in output:
            raise ProvisionError("ldconsole list2 output could not be parsed")
        return records

    def _recovery_state(self) -> dict:
        try:
            manifest = self.records.load(self.bridge.core_id)
        except (OSError, RecordError) as error:
            message = str(error) if isinstance(error, RecordError) else type(error).__name__
            return {"pending": True, "conflict": True, "node_id": None, "job_id": None, "error": message}
        return {
            "pending": manifest is not None, "conflict": bool(manifest and manifest["state"] == "conflict"),
            "node_id": manifest["node_id"] if manifest else None, "job_id": manifest["job_id"] if manifest else None,
            "error": manifest["conflict_reason"] if manifest else None,
        }

    async def preflight(self) -> dict:
        try:
            records = await self._list2()
        except (CommandExecutionError, ProvisionError) as error:
            list2_ok, running, list2_error = False, [], str(error)
        else:
            list2_ok, list2_error = True, None
            running = [{"node_id": r.index, "android_started": r.android_started,
                        "dnplayer_pid": r.dnplayer_pid, "vbox_pid": r.vbox_pid}
                       for r in records.values() if _running(r)]
        scripts = self.records.status()
        recovery = self._recovery_state()
        gateway = await self.bridge.status(notify=False)
        return {
            "ok": list2_ok and scripts["ok"] and not recovery["pending"],
            "list2_ok": list2_ok, "list2_error": list2_error, "running_instances": running,
            "records_status": scripts, "recovery_state": recovery,
            "gateway_status": {
                **{key: gateway.get(key) for key in ("state", "active_config_version", "desired_config_version")},
                **{key: bool(gateway.get(key)) for key in ("restart_required", "last_apply_error", "config_error")},
            },
        }

    async def _force_kill_instance(self, node_id: int, record: LDPlayerProcessRecord) -> None:
        if not self._allow_force_kill:
            return
        targets: list[tuple[int, str]] = []
        if record.dnplayer_pid is not None:
            targets.append((record.dnplayer_pid, "dnplayer.exe"))
        if record.vbox_pid is not None:
            targets.append((record.vbox_pid, "LdVBoxHeadless.exe"))
            targets.append((record.vbox_pid, "Ld9BoxHeadless.exe"))
        if not targets:
            return
        log.warning(
            f"maintenance quit fallback taskkill core={self.bridge.core_id} node={node_id} "
            f"dnplayer_pid={record.dnplayer_pid} vbox_pid={record.vbox_pid}"
        )
        for pid, image in targets:
            try:
                await self._run(
                    ["taskkill", "/F", "/PID", str(pid), "/FI", f"IMAGENAME eq {image}"],
                    timeout=5, log_output=False,
                )
            except (CommandExecutionError, OSError):
                pass

    async def _quit(self, manifest: dict, *, recovering: bool) -> None:
        node_id = manifest["node_id"]
        record = (await self._list2()).get(node_id)
        if recovering and not _running(record):
            return
        await self.commands.quit(node_id)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        last_quit_at = started_at
        last_kill_at: float | None = None
        last_record = record
        try:
            async with asyncio.timeout(self.quit_timeout_seconds):
                while _running(last_record := (await self._list2()).get(node_id)):
                    now = loop.time()
                    elapsed = now - started_at
                    if elapsed >= self.quit_force_kill_after_seconds and (
                        last_kill_at is None or now - last_kill_at >= self.quit_retry_interval_seconds
                    ):
                        last_kill_at = now
                        await self._force_kill_instance(node_id, last_record)
                    elif now - last_quit_at >= self.quit_retry_interval_seconds:
                        last_quit_at = now
                        try:
                            await self.commands.quit(node_id)
                        except CommandExecutionError:
                            pass
                    await asyncio.sleep(self.quit_poll_interval_seconds)
                await asyncio.sleep(self.quit_settle_seconds)
        except TimeoutError:
            detail = (
                f"android_started={last_record.android_started}, dnplayer_pid={last_record.dnplayer_pid}, "
                f"vbox_pid={last_record.vbox_pid}" if last_record is not None else "record=None"
            )
            log.warning(f"maintenance quit timed out core={self.bridge.core_id} node={node_id} {detail}")
            raise ProvisionError(f"TimeoutError ({detail})") from None

    async def _cleanup(self, *, recovering: bool) -> list[str]:
        try:
            manifest = self.records.load(self.bridge.core_id)
        except (OSError, RecordError) as error:
            return [f"recovery manifest: {type(error).__name__}"]
        if manifest is None:
            return []
        errors = []
        try:
            if manifest["launched_by_maintenance"]:
                await self._quit(manifest, recovering=recovering)
        except Exception as error:
            detail = str(error) if isinstance(error, ProvisionError) else type(error).__name__
            errors.append(f"instance exit confirmation: {detail}")
        try:
            self.records.restore(manifest)
        except (OSError, RecordError) as error:
            detail = str(error) if isinstance(error, RecordError) else type(error).__name__
            errors.append(f"boot script restoration: {detail}")
        if not errors:
            try:
                self.records.recovery_path.unlink()
            except OSError as error:
                errors.append(f"remove recovery manifest: {type(error).__name__}")
        return errors

    async def recover(self) -> dict:
        pending = self._recovery_state()["pending"]
        errors = await self._cleanup(recovering=True)
        if errors:
            return {"ok": False, "recovery_required": True, "error": "; ".join(errors)}
        return {"ok": True, "recovered": pending}

    async def _adb(self, *argv: str, timeout: float = 15) -> str:
        return await self._run([self.commands.paths.adb, *argv], timeout=timeout, log_output=False)

    async def _wait_boot(self, node_id: int, timeout: int) -> str:
        emulator, network = f"emulator-{5554 + 2 * node_id}", f"127.0.0.1:{5555 + 2 * node_id}"
        ld = self.commands.paths.ldexe
        try:
            async with asyncio.timeout(timeout):
                async with self._coordinator.lock():
                    await self._adb("start-server")
                while True:
                    try:
                        boot = await self._run(
                            [ld, "-s", str(node_id), "getprop sys.boot_completed"],
                            timeout=5, log_output=False,
                        )
                    except CommandExecutionError:
                        boot = ""
                    if boot.strip() == "1":
                        try:
                            devices = [line.split()[:2] for line in (await self._adb("devices")).splitlines()]
                        except CommandExecutionError:
                            devices = []
                        for serial in (emulator, network):
                            if [serial, "device"] in devices:
                                return serial
                        if any([serial, "offline"] in devices for serial in (emulator, network)):
                            try:
                                await self._adb("reconnect", "offline")
                            except CommandExecutionError:
                                pass
                        elif node_id >= 16 or not any(line and line[0] == emulator for line in devices):
                            try:
                                await self._adb("connect", network)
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

        pending = self._recovery_state()
        if pending["pending"]:
            return {"ok": False, "recovery_required": True, "error": pending["error"] or "unfinished binding recovery"}
        stage = "validate request"
        try:
            if payload.keys() - {
                "job_id", "node_id", "port", "ss_client_host", "expected_method",
                "expected_password_fingerprint", "expected_gateway_version", "boot_timeout_seconds",
            }:
                raise ProvisionError("unsupported provisioning arguments")
            job_id = payload["job_id"]
            node_id = payload["node_id"]
            port = payload["port"]
            host = parse_ss_client_host(payload["ss_client_host"])
            boot_timeout = payload.get("boot_timeout_seconds", 90)
            if (not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", job_id)
                    or type(node_id) is not int or not 0 <= node_id <= 29990
                    or type(port) is not int or not host or type(boot_timeout) is not int
                    or not 1 <= boot_timeout <= 90):
                raise ProvisionError("invalid provisioning arguments")
            stage = "verify target occupancy"
            records = await self._list2()
            if node_id not in records or _running(records[node_id]):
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

        errors = []
        configured = False
        replacement_failed = False
        rollback_failed = False
        stage = "protect boot scripts"
        try:
            manifest = self.records.disable(job_id=job_id, core_id=self.bridge.core_id, node_id=node_id)
            scripts = self.records.status()
            if not scripts["ok"] or scripts["play_on_boot_files"]:
                raise ProvisionError("boot scripts changed before launch")
            stage = "launch target"
            self.records.mark_launch(manifest)
            await self.commands.launch(node_id)
            stage = "wait for Android and ADB"
            serial = await self._wait_boot(node_id, boot_timeout)
            stage = "configure Shadowsocks database"
            await self._configure(serial, host, port, ss.method, ss.password)
            configured = True
        except Exception as error:
            replacement_failed = isinstance(error, DatabaseReplacementError)
            rollback_failed = isinstance(error, DatabaseRollbackError)
            detail = str(error) if isinstance(error, (ProvisionError, RecordError)) else type(error).__name__
            errors.append(f"{stage}: {detail}")
        finally:
            cleanup = asyncio.create_task(self._cleanup(recovering=False))
            try:
                cleanup_errors = await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        return {
            "ok": not (errors or cleanup_errors), "recovery_required": rollback_failed or bool(cleanup_errors),
            **({"database_verified": True} if configured else {}),
            **({"database_replacement_failed": True} if replacement_failed else {}),
            **({"error": "; ".join(errors + cleanup_errors)} if errors or cleanup_errors else {}),
        }
