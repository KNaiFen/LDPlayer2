"""Exact disk operations and boot evidence for Stage 7 transaction results."""

from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from uuid import UUID
from xml.etree import ElementTree as ET

from .config_recovery import atomic_write_bytes, serialize_json
from .cpu_affinity import is_non_idle
from .logger import log
from .operation_records import RecordError
from .ops_kit import DISK, supports_disk_transactions
from .utils import CommandExecutionError

DISK_TYPES = ("data.vmdk", "sdcard.vmdk")
DISK_JOBS = {"disk_audit", "disk_compact"}
WINDOW_CUTOFF_SECONDS = 60
UNSAFE_DISK = {"dirty_ext4_with_unproven_duplicate_gte", "duplicate_gte_multiple_live"}
DISK_OPTIONS = {"min_savings_mib": 64, "repair_duplicate_gte": True, "repair_ext4": True,
                "keep_backup": True, "compress_system": False}


def window_open(params, now=None):
    return params.get("_window_end") is None or (
        datetime.fromisoformat(params["_window_end"]) - (now or datetime.now(timezone.utc))
    ).total_seconds() > WINDOW_CUTOFF_SECONDS


def unlinked(path):
    for part in (path, *path.parents):
        try:
            attrs = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(attrs.st_mode) or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("磁盘路径存在符号链接或重解析点")
    return path


def vm_uuid(vm):
    path = unlinked(vm / "leidian.vbox")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as error:
        raise ValueError(f"实例配置 XML 无法解析：{path}") from error
    machine = root.find("{*}Machine")
    if machine is None:
        raise ValueError("实例配置缺少 Machine")
    try:
        return str(UUID(machine.attrib["uuid"]))
    except KeyError as error:
        raise ValueError("实例配置缺少 Machine UUID") from error


def file_key(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError("无法确认磁盘文件的唯一身份")
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", info.st_ctime_ns)]


def inventory(install, sample):
    usage = shutil.disk_usage(install)
    fs = None
    if os.name == "nt":
        fs = ctypes.create_unicode_buffer(32)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if not kernel.GetVolumeInformationW(install.anchor, None, 0, None, None, None, fs, len(fs)):
            raise ctypes.WinError(ctypes.get_last_error())
        fs = fs.value
    nodes = []
    for index, row in sorted(sample.items()):
        vm = unlinked(install / "vms" / f"leidian{index}")
        if not (vm / "leidian.vbox").is_file():
            continue
        uuid = vm_uuid(vm)
        disks = []
        for kind in (*DISK_TYPES, "system.vmdk"):
            path = unlinked(vm / kind)
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            disks.append({"node_id": index, "vm_uuid": uuid, "disk_type": kind,
                          "disk_path": str(path), "size_bytes": size})
        nodes.append({"node_id": index, "vm_uuid": uuid, "running": is_non_idle(row), "disks": disks})
    return {"volume": {"free_bytes": usage.free, "total_bytes": usage.total, "fs_type": fs}, "nodes": nodes}


# Reuse the verified bundle's VMDK reader, file locks and allocation accounting.
# The current image lock also excludes a concurrent VM opening this disk.
_CLEAN_BACKUP = r"""
import json, os, pathlib, stat, sys
sys.path.insert(0, sys.argv[1])
from ld5_vmdk_compact import Image, allocation, disk_journals, identity, locked_image
disk, backup, journal = map(pathlib.Path, sys.argv[2:5])
expected, file_id = json.loads(sys.argv[5])
for path in (disk, backup, journal):
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("disk or backup path is redirected")
with locked_image(disk) as current:
    info = os.fstat(current.fileno())
    if [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", info.st_ctime_ns)] != file_id:
        raise ValueError("replacement disk identity changed")
    if any(point != "publish_verified" for _, point in disk_journals(journal, disk)):
        raise ValueError("disk recovery is pending")
    observed = identity(Image(current, allow_exact_duplicate_gte=True))
    if observed["header_sha256"] == expected["header_sha256"]:
        raise ValueError("source disk has been restored")
    try:
        raw = locked_image(backup)
        with raw as stream:
            if os.fstat(stream.fileno()).st_nlink != 1 or identity(Image(stream, allow_exact_duplicate_gte=True)) != expected:
                raise ValueError("source backup identity changed")
            size = allocation(backup)
            backup.unlink()
    except FileNotFoundError:
        print(json.dumps({"status": "missing", "freed_bytes": 0}))
    else:
        print(json.dumps({"status": "cleaned", "freed_bytes": size}))
"""


class DiskMaintenance:
    def __init__(self, executor):
        self.ops = executor
        self.path = executor.data_dir / "disk_boot_evidence.json"
        try:
            self.published = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            self.published = {}

    def address(self, disk, kit):
        path = unlinked(kit.install / "vms" / f"leidian{disk['node_id']}" / disk["disk_type"])
        if (disk["disk_type"] not in DISK_TYPES or path != Path(disk["disk_path"])
                or vm_uuid(path.parent) != disk["vm_uuid"]):
            raise ValueError("磁盘路径、类型或 VM UUID 与当前实例不匹配")
        return path

    async def external_block(self, sample, managed):
        runtime = self.ops.runtime
        processes = await runtime.processes()
        if any(p["name"].lower() in {"dnmultiplayer.exe", "dnmultiplayerex.exe"} for p in processes):
            return "external_instance_manager"
        if any(is_non_idle(row) and index not in managed for index, row in sample.items()) or await runtime.unknown_vms(
            sample=sample, processes=processes
        ):
            return "unmanaged_running_instances"
        return None

    async def execute(self, entry, params, gate):
        runtime = self.ops.runtime
        if entry["kind"] == "disk_compact":
            manifest = await asyncio.to_thread(runtime.kit().manifest)
            if not supports_disk_transactions(manifest.get("disk_tx_protocol_version")):
                return {"ok": False, "error_code": "disk_tx_protocol_unsupported"}
        cancelled = lambda: entry["cancel_requested"]
        window_elapsed = {"ok": False, "error_code": "maintenance_window_ending"}
        async with asyncio.timeout(70):
            while gate._regular and not cancelled() and window_open(params):
                await asyncio.sleep(0.25)
        deadline = asyncio.get_running_loop().time() + 180
        while not cancelled() and window_open(params):
            sample = await gate.list2()
            blocked = await self.external_block(sample, params["_managed_node_ids"])
            if not blocked:
                break
            if entry["event"]["wait_reason"] != blocked:
                self.ops._event(entry, "running", "host_blocked", wait_reason=blocked)
            if asyncio.get_running_loop().time() >= deadline and "_window_end" not in params:
                return {"ok": False, "error_code": blocked}
            await asyncio.sleep(3)
        else:
            return {"ok": False} if cancelled() else window_elapsed
        for node, row in sample.items():
            if cancelled() or not window_open(params):
                return {"ok": False} if cancelled() else window_elapsed
            if is_non_idle(row):
                try:
                    await runtime.shutdown(node)
                except (CommandExecutionError, OSError, TimeoutError, ValueError) as error:
                    return {"ok": False, "error_code": "retirement_unconfirmed", "recovery_required": True,
                            "error": str(error) or type(error).__name__}
        if cancelled() or not window_open(params):
            return {"ok": False} if cancelled() else window_elapsed
        sample = await gate.list2()
        if any(is_non_idle(row) for row in sample.values()):
            return {"ok": False, "error_code": "retirement_unconfirmed", "recovery_required": True}
        if blocked := await self.external_block(sample, params["_managed_node_ids"]):
            return {"ok": False, "error_code": blocked}
        return await self.transaction("Compact" if entry["kind"] == "disk_compact" else "Audit", entry, params)

    async def transaction(self, action, entry, params):
        kit = self.ops.runtime.kit()
        disk = params["_disk"]
        manifest = await asyncio.to_thread(kit.manifest)
        if not supports_disk_transactions(manifest.get("disk_tx_protocol_version")):
            return {"ok": False, "error_code": "disk_tx_protocol_unsupported",
                    "recovery_required": action == "Recover"}
        path = await asyncio.to_thread(self.address, disk, kit)
        argv = ["-VmUuid", disk["vm_uuid"], "-DiskType", disk["disk_type"], "-DiskPath", str(path),
                "-MinSavingsMiB", str(params.get("min_savings_mib", 64))]
        if action != "Recover" and params.get("repair_duplicate_gte", True):
            argv.append("-RepairDuplicateGte")
        if action != "Audit":
            argv += ["-TxId", disk["tx_id"], "-InstallId", self.ops.core_id,
                     "-JobId", entry["job_id"], "-ItemId", entry["item_id"]]
        if action == "Compact":
            argv.append("-Execute")
            for enabled, flag in ((not params.get("keep_backup", True), "-DeleteBackup"),
                                  (params.get("repair_ext4", True), "-RepairExt4"),
                                  (disk.get("compress_system", False), "-CompressSystem")):
                if enabled:
                    argv.append(flag)
        if action != "Recover" and entry["state"] != "recovery_required":
            if entry["cancel_requested"]:
                return {"ok": False}
            if not window_open(params):
                return {"ok": False, "error_code": "maintenance_window_ending"}
            self.ops._event(entry, "running", "disk_cli")
        try:
            result = await kit.invoke(DISK, action, *argv, timeout=225 if action == "Recover" else 3600, checked=True)
            rows = result["disks"]
            if len(rows) == 1:
                row = rows[0]
                if (row["node_id"], row["vm_uuid"], row["disk_type"], Path(row["disk_path"])) != (
                    disk["node_id"], disk["vm_uuid"], disk["disk_type"], path
                ) or (row.get("tx_id") is not None and UUID(row["tx_id"]) != UUID(disk["tx_id"])):
                    raise ValueError("工具结果与已冻结的单盘目标不符")
                result["error_code"] = row.get("refusal_code") or result.get("error_code")
            elif action != "Audit" or result["ok"]:
                raise ValueError("工具未确认单盘执行结果")
            for backup in result["backups_created"]:
                info = unlinked(path).stat()
                if (info.st_size, info.st_mtime_ns) != (
                        backup["replaced_identity"]["size"], backup["replaced_identity"]["mtime_ns"]):
                    raise ValueError("发布后的磁盘身份已变化")
                key = backup["host_rel_key"]
                if self.published.get(key, {}).get("backup") != backup:
                    self.published[key] = {"backup": backup, "file_key": file_key(info), "boot_verified_at": None,
                                           "published_at": datetime.now(timezone.utc).isoformat()}
                    atomic_write_bytes(self.path, serialize_json(self.published))
                result["disk_publication_at"] = self.published[key]["published_at"]
            result["recovery_required"] = action != "Audit" and (
                result.get("error_code") in UNSAFE_DISK | {"recovery_required"} or action == "Recover" and not result["ok"]
            )
            return result
        except (CommandExecutionError, OSError, RecordError, TimeoutError, ValueError, KeyError, ET.ParseError) as error:
            return {"ok": False, "recovery_required": action != "Audit", "error": str(error) or type(error).__name__,
                    "error_code": "disk_result_unconfirmed"}

    async def boot_reports(self):
        records = tuple(self.published.values())
        pending = [record for record in records if record["boot_verified_at"] is None]
        if pending:
            try:
                async with asyncio.timeout(6):
                    sample = await self.ops.gate.list2()
                    targets = {r["backup"]["node_id"] for r in pending} & sample.keys()
                    booted = await asyncio.gather(*(self._booted(i) for i in sorted(targets) if sample[i].android_started))
                    for node in set(booted) - {None}:
                        self.record_boot(node)
            except (CommandExecutionError, OSError, RecordError, TimeoutError, ValueError, ET.ParseError) as error:
                log.warning("磁盘启动验活暂未确认：{}", error)
        return [{"node_id": r["backup"]["node_id"], "vm_uuid": r["backup"]["vm_uuid"],
                 "host_rel_key": r["backup"]["host_rel_key"], "replaced_identity": r["backup"]["replaced_identity"],
                 "boot_verified_at": r["boot_verified_at"]} for r in records if r["boot_verified_at"]]

    def record_boot(self, node):
        pending = [r for r in self.published.values() if r["backup"]["node_id"] == node and not r["boot_verified_at"]]
        if not pending:
            return
        kit = self.ops.runtime.kit()
        now = datetime.now(timezone.utc).isoformat()
        for record in pending:
            disk = record["backup"]
            if not Path(disk["source_disk_path"]).is_relative_to(kit.install):
                continue
            try:
                path = self.address({**disk, "disk_path": disk["source_disk_path"]}, kit)
                matches = file_key(path.stat()) == record["file_key"]
            except (OSError, ValueError, ET.ParseError) as error:
                log.debug("替换盘身份已无法确认：{}", error)
                continue
            if matches:
                record["boot_verified_at"] = now
        if any(r["boot_verified_at"] for r in pending):
            atomic_write_bytes(self.path, serialize_json(self.published))

    async def _booted(self, node):
        try:
            runtime = self.ops.runtime
            ops_getter = getattr(runtime, "ops", None)
            is_headless_fn = getattr(runtime, "is_headless_instance", None)
            is_booted_fn = getattr(runtime, "is_booted", None)
            if runtime is not None and callable(is_booted_fn) and (
                (callable(ops_getter) and ops_getter().launch_mode == "headless")
                or (callable(is_headless_fn) and await is_headless_fn(node))
            ):
                return node if await is_booted_fn(node) else None
            result = await self.ops.run([self.ops.paths().ldexe.strip('"'), "-s", str(node),
                                         "getprop sys.boot_completed"], timeout=4, log_output=False)
        except (CommandExecutionError, OSError, TimeoutError) as error:
            log.debug("实例 {} 暂未通过 Android 验活：{}", node, error)
            return None
        return node if result.strip() == "1" else None

    async def cleanup(self, entry, params, gate):
        backup = params["_backup"]
        disk = {**backup, "disk_path": backup["source_disk_path"]}
        kit = self.ops.runtime.kit()
        path = self.address(disk, kit)
        relative = PurePosixPath(backup["host_rel_key"])
        compact = ("vms", path.parent.name, path.name + ".bak")
        parts = relative.parts
        fsck = (len(parts) == 5 and parts[:2] == ("vms", "_ld5_pre_fsck_backup")
                and re.fullmatch(r"[0-9a-f]{32}", parts[2]) and parts[3:] == (path.parent.name, path.name))
        if not (backup["backup_kind"] == "compact_bak" and parts == compact
                or backup["backup_kind"] == "pre_fsck" and fsck):
            raise ValueError("备份路径超出受管目录")
        record = self.published.get(backup["host_rel_key"])
        if (not backup["post_replace_boot_verified"] or not record or not record["boot_verified_at"]
                or any(record["backup"][key] != backup[key] for key in record["backup"])):
            return {"ok": False, "error_code": "backup_boot_unverified"}
        manifest = await asyncio.to_thread(kit.manifest)
        if not supports_disk_transactions(manifest.get("disk_tx_protocol_version")):
            return {"ok": False, "error_code": "disk_tx_protocol_unsupported"}
        async with self.ops.runtime.launch_lock:
            if is_non_idle((await gate.list2())[disk["node_id"]]):
                return {"ok": False, "error_code": "backup_target_running"}
            target = unlinked(kit.install.joinpath(*parts))
            journal = unlinked(kit.work / "vmdk_tx")
            python = shutil.which("python.exe")
            if python is None:
                raise ValueError("找不到工具包的 Python")
            result = await self.ops.run(
                [python, "-I", "-B", "-c", _CLEAN_BACKUP, str(kit.root / "scripts"), str(path), str(target), str(journal),
                 json.dumps([backup["source_identity"], record["file_key"]])],
                timeout=30, log_output=False, enforce_kill_on_close_job=True)
            return {"ok": True, "backup_id": backup["id"], **json.loads(result)}
