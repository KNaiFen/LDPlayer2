"""The standalone LD5 bundle is immutable; results and ledgers live outside it."""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .utils import CommandExecutionError, CommandTimeoutError, async_run_exec


FLEET = "ld5_vulkan_fleet"
GUEST = "guest_safe_trim"
ADBLOCK = "ld5_ad_blocker"
DISK = "ld5_vmdk_compact"
STOCK = Path(r"C:\Program Files\ldplayerbox")
FEATURES = ("runtime_vulkan", "tune_running", "guest_trim", "host_adblock", "disk_compact",
            "headless_broker", "host_ram_inspector")
SCRIPTS = {f"scripts/{name}.ps1" for name in (FLEET, GUEST, ADBLOCK, "kit_common", "bundle_common",
                                              DISK, "ld5_ext4_fsck")} | {f"scripts/{DISK}.py"}
STOCK_FILES = {name for name in ("LdVBoxSVC.exe", "LdVBoxHeadless.exe", "VBoxC.dll", "VBoxProxyStub.dll", "VBoxRT.dll")}


def _version(text: str) -> tuple[int, int]:
    match = re.search(r"\b(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else (0, 0)


def _read_json(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"JSON 应为对象：{path.name}")
    return raw


def _linked(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def supports_disk_transactions(version) -> bool:
    return type(version) is int and version >= 2


class HeadlessIdentityError(ValueError):
    """Status 无法确认进程归属，不能回退原版启动。"""


class OpsKit:
    def __init__(self, toolkit_dir, install, work_dir, *, run=async_run_exec,
                 headless_identity_retry_seconds: float = 0.35):
        self.root = Path(toolkit_dir).absolute() if toolkit_dir else None
        self.install = Path(install).absolute()
        self.work = Path(work_dir).absolute()
        self.run = run
        self.headless_identity_retry_seconds = headless_identity_retry_seconds
        self._last_status: dict | None = None

    def manifest(self) -> dict:
        if self.root is None or not self.root.is_dir():
            raise ValueError("未配置工具包目录" if self.root is None else "工具包目录不存在")
        if self.work.is_relative_to(self.root) or _linked(self.root):
            raise ValueError("工具包目录必须独立，且不能是链接")
        path = self.root / "bundle-manifest.json"
        if _linked(path):
            raise ValueError("工具包清单不能是链接")
        manifest = _read_json(path)
        if (type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1
                or type(manifest.get("protocol_version")) is not int or manifest["protocol_version"] != 1
                or not re.fullmatch(r"\d+\.\d+\.\d+", str(manifest.get("bundle_version")))):
            raise ValueError("工具包版本或协议不受支持")
        files = manifest.get("files")
        required = SCRIPTS | {"bin/ld5_host_tuner.exe", "runtime/LdVBoxSVC.exe.manifest",
                              "runtime/LdVBoxHeadless.exe.manifest"} | {f"runtime/{f}" for f in STOCK_FILES}
        if not isinstance(files, dict) or not required <= files.keys():
            raise ValueError("工具包清单缺少必要文件")
        pending = [self.root]
        actual = set()
        while pending:
            for entry in pending.pop().iterdir():
                relative = entry.relative_to(self.root).as_posix()
                if _linked(entry):
                    raise ValueError(f"工具包路径不能是链接：{relative}")
                if entry.is_dir():
                    pending.append(entry)
                elif relative != "bundle-manifest.json":
                    actual.add(relative)
        if actual != files.keys():
            unexpected = sorted(actual.symmetric_difference(files))
            raise ValueError(f"工具包实际文件与清单不一致：{', '.join(unexpected[:5])}")
        seen = set()
        for relative, identity in files.items():
            candidate = self.root / relative
            if (not candidate.is_relative_to(self.root) or candidate == self.root
                    or ".." in candidate.relative_to(self.root).parts or ":" in relative
                    or relative.casefold() in seen):
                raise ValueError(f"工具包清单路径无效：{relative}")
            seen.add(relative.casefold())
            if (not isinstance(identity, dict) or candidate.stat().st_size != identity.get("size")
                    or not candidate.is_file()):
                raise ValueError(f"工具包文件大小不匹配：{relative}")
            with candidate.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != str(identity.get("sha256", "")).lower():
                raise ValueError(f"工具包 SHA-256 不匹配：{relative}")
        return manifest

    async def _version_output(self, argv) -> str:
        try:
            return (await self.run(argv, timeout=5, log_output=False)).strip()
        except (CommandExecutionError, OSError):
            return ""

    async def _python_version(self) -> str:
        version = ""
        for command in (["python", "--version"], ["py", "-3", "--version"]):
            if shutil.which(command[0]):
                found = await self._version_output(command)
                if _version(found) > _version(version):
                    version = found
                if _version(version) >= (3, 12):
                    break
        return version

    async def invoke(self, tool, action, *options, timeout=30, checked=False) -> dict:
        if not checked:
            manifest = await asyncio.to_thread(self.manifest)
            if tool == DISK and not supports_disk_transactions(manifest.get("disk_tx_protocol_version")):
                raise ValueError("磁盘事务工具包协议必须至少为 2")
        pwsh = shutil.which("pwsh")
        if not pwsh:
            raise ValueError("需要 PowerShell 7.2 或以上")
        result = await self._invoke_once(pwsh, tool, action, options, timeout)
        if tool != FLEET or action != "Status" or result["ok"]:
            return result
        code = result.get("error_code")
        if code in (None, "", "fleet_operation_failed"):
            message = result["error"]
            if "Multiple headless processes report VM" in message or "Multiple UI processes report VM" in message:
                code = "headless_pid_identity_invalid"
            elif "Cannot identify LD5 headless PID" in message:
                code = "headless_pid_identity_transient"
        if code == "headless_pid_identity_invalid":
            raise HeadlessIdentityError(result["error"])
        if code == "headless_pid_identity_transient":
            await asyncio.sleep(self.headless_identity_retry_seconds)
            try:
                result = await self._invoke_once(pwsh, tool, action, options, timeout)
            except (CommandExecutionError, OSError, ValueError) as error:
                raise HeadlessIdentityError(str(error)) from error
            if not result["ok"]:
                raise HeadlessIdentityError(result["error"])
        return result

    async def _invoke_once(self, pwsh, tool, action, options, timeout) -> dict:
        with tempfile.TemporaryDirectory(prefix="ld5-result-") as folder:
            result_file = Path(folder) / "result.json"
            argv = [pwsh, "-NoProfile", "-NonInteractive", "-File", self.root / "scripts" / f"{tool}.ps1",
                    "-Action", action, "-WorkDir", self.work, "-ResultJsonPath", result_file, *options]
            if tool in (FLEET, ADBLOCK, DISK):
                argv += ["-InstallDir", self.install]
            # The fleet script launches its SVC with CREATE_BREAKAWAY_FROM_JOB.
            # Its PowerShell launcher and Status probe must see the same parent Job.
            fleet_context = action in ("Status", "StartRuntime")
            try:
                await self.run(argv, timeout=timeout, log_output=False,
                               enforce_kill_on_close_job=not fleet_context,
                               inherit_job=fleet_context, detach_stdio=fleet_context)
            except CommandTimeoutError:
                raise
            except CommandExecutionError:
                if not result_file.is_file():
                    raise
                result = _read_json(result_file)
                if result.get("ok") is not False:
                    raise
            else:
                result = _read_json(result_file)
            valid_body = (isinstance(result.get("ledger"), dict) and isinstance(result.get("disks"), list)
                          and isinstance(result.get("backups_created"), list)) if tool == DISK else (
                              isinstance(result.get("data"), dict))
            if (result.get("schema_version") != (2 if tool == DISK else 1)
                    or result.get("tool") != tool or result.get("action") != action
                    or type(result.get("ok")) is not bool or not valid_body):
                raise ValueError("工具结果 JSON 与请求不匹配")
            return result

    async def status(self, *, checked=False) -> dict:
        result = await self.invoke(FLEET, "Status", checked=checked, timeout=35)
        if not result["ok"]:
            raise ValueError(result["error"])
        data = result["data"]
        services = data["service_ownership"]
        instances = data["Instances"]
        if len(services) != len(data["ServicePids"]):
            mode = "unknown"
        elif len(services) == 1 and services[0]["owned"]:
            mode = "vulkan" if all(i["Com"] == "Isolated" and i["Backend"] == "Vulkan" for i in instances) else "conflict"
        elif (not services or len(services) == 1 and
              str(services[0]["executable_path"]).casefold() == str(STOCK / "LdVBoxSVC.exe").casefold()):
            mode = "stock" if all(i["Com"] == "Stock" and i["Backend"] == "WGL" for i in instances) else "conflict"
        else:
            mode = "conflict"
        snapshot = {**data, "verified_runtime_mode": mode}
        self._last_status = snapshot
        return snapshot

    async def probe(self) -> dict:
        recovery = [str(path.relative_to(self.work)) for glob in ("fleet-guest-*.json", "batch-guest-*.json")
                    for path in sorted(self.work.glob(glob))]
        disk_recovery = []
        for path in sorted(self.work.glob("vmdk_tx/*.json")):
            try:
                resolved = not _linked(path.parent) and not _linked(path) and (
                    _read_json(path).get("decision_point") == "publish_verified")
            except (OSError, ValueError):
                resolved = False
            if not resolved:
                disk_recovery.append(str(path.relative_to(self.work)))
        recovery.extend(disk_recovery)
        result = dict(ok=False, toolkit_configured=self.root is not None, bundle_version=None,
                      protocol_version=None, disk_tx_protocol_version=None, python_version=None, python_version_ok=False,
                      com_baseline_matched=None, job_breakaway_verified="blocked", checks=[], features={},
                      verified_runtime_mode="unknown", active_service=None, running_instances=[], pending_recovery=recovery)

        def check(name, ok, reason=None, **detail):
            result["checks"].append({"name": name, "ok": ok, **({"reason": reason} if not ok else {}), **detail})

        def feature(name, reason=None):
            result["features"][name] = {"available": reason is None, **({"reason": reason} if reason else {})}

        try:
            manifest = await asyncio.to_thread(self.manifest)
        except (OSError, ValueError) as error:
            check("bundle", False, str(error))
            for name in FEATURES:
                feature(name, str(error))
            return result
        check("bundle", True)
        feature("headless_broker", None if {"bin/ld5_headless_broker.exe", "scripts/vbox_headless_prep.py"}
                <= manifest["files"].keys() else "工具包未包含纯无头管家（需 2026.12.5 或以上）")
        feature("host_ram_inspector", None if "scripts/inspect_host_ram_vad.py" in manifest["files"]
                else "工具包未包含宿主内存拆解脚本（需 2026.12.5 或以上）")
        for name in ("bundle_version", "protocol_version", "disk_tx_protocol_version"):
            result[name] = manifest.get(name)
        pwsh, python = await asyncio.gather(
            self._version_output(["pwsh", "--version"]) if shutil.which("pwsh") else asyncio.sleep(0, result=""),
            self._python_version())
        ps_ok = _version(pwsh) >= (7, 2)
        python_ok = _version(python) >= max((3, 12), _version(str(manifest.get("min_python_version", ""))))
        result.update(python_version=python.removeprefix("Python ") or None, python_version_ok=python_ok)
        ps_error = None if ps_ok else "需要 PowerShell 7.2 或以上"
        check("pwsh", ps_ok, ps_error, version=pwsh or None)
        check("python", python_ok, "工具包需要 Python 3.12 或以上", version=result["python_version"])
        image = next((p for p in (self.install / "vbox-img.exe", STOCK / "vbox-img.exe") if p.is_file()), None)
        check("vbox_img", image is not None, "找不到 vbox-img.exe", path=str(image) if image else None)
        try:
            volume = self.install.anchor
            free = shutil.disk_usage(volume).free
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(volume) if os.name == "nt" else None
            disk_ok = drive_type == 3 and free > 0
        except OSError:
            free, drive_type, disk_ok = None, None, False
        check("disk", disk_ok, "安装目录不在有可用空间的本地固定卷", drive_type=drive_type, free_bytes=free)
        runtime_error = ps_error
        if ps_ok:
            try:
                data = await self.status(checked=True)
            except (CommandExecutionError, OSError, ValueError, KeyError, TypeError) as error:
                runtime_error = f"无法核对 Vulkan 运行环境：{error}"
                if isinstance(error, HeadlessIdentityError):
                    result["headless_identity_failed"] = True
                check("runtime_status", False, runtime_error)
            else:
                match = data["com_baseline_matched"] is True
                mismatches = data["stock_file_mismatches"]
                state = data["job_breakaway_verified"]["state"]
                result.update(com_baseline_matched=match, job_breakaway_verified=state,
                              verified_runtime_mode=data["verified_runtime_mode"],
                              active_service=data["service_ownership"][0] if len(data["service_ownership"]) == 1 else None,
                              running_instances=[
                                  {"node_id": vm["Index"], "dnplayer_pid": vm["UiPid"],
                                   "vbox_pid": vm["HeadlessPid"], "backend": vm["Backend"], "com": vm["Com"]}
                                  for vm in data["Instances"]])
                check("com_baseline", match, "COM 基线不匹配", mismatches=data["com_baseline_mismatches"])
                check("stock_files", mismatches == [], "原版运行时文件哈希不匹配", mismatches=mismatches)
                check("svc_breakaway", state in ("verified", "not_required"), "隔离 SVC 无法脱离监督 Job")
                if not match or mismatches != []:
                    runtime_error = "COM 基线或原版运行时文件哈希不匹配"
                elif state not in ("verified", "not_required"):
                    runtime_error = "隔离 SVC 无法脱离监督 Job"
        disk_protocol = supports_disk_transactions(result["disk_tx_protocol_version"])
        check("disk_tx_protocol", disk_protocol, "磁盘事务协议必须至少为 2")
        feature("runtime_vulkan", runtime_error)
        feature("tune_running", ps_error)
        feature("guest_trim", ps_error)
        feature("host_adblock", ps_error)
        feature("disk_compact", ps_error or ("工具包需要 Python 3.12 或以上" if not python_ok else None)
                or ("存在待核对的磁盘事务账本" if disk_recovery else None)
                or (None if image and disk_ok and disk_protocol else "磁盘工具、卷或事务协议不满足要求"))
        check("pending_recovery", True, manifests=recovery)
        result["ok"] = all(item["ok"] for item in result["checks"])
        return result
