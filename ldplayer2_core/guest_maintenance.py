"""Core artifact cache and maintenance actions for an owned, online guest."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager
from hashlib import file_digest, md5, sha256
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

import httpx

from .android_sdk import AndroidSDK, ArtifactError, PACKAGE_NAME
from .config_recovery import atomic_write_bytes, serialize_json
from .cpu_affinity import is_non_idle
from .live_capture import AdbRawCaptureError
from .script_config import validate_config_filename
from .utils import CommandExecutionError, CommandTimeoutError, async_run_exec
from .vm_config_guard import decode_ld_config_bytes, serialize_ld_config


DIGEST = re.compile(r"[0-9a-f]{64}")
EXECUTOR = "com.xxexecutor.app"
EXECUTOR_SU_REQUESTS = frozenset({
    "“NF Executor”正在请求超级用户访问权限。",
    "“XX Executor”正在请求超级用户访问权限。",
})
APP_DIR = PurePosixPath("/data/user/0") / EXECUTOR
SCRIPTS = APP_DIR / "files/scripts"
PREFS = APP_DIR / "shared_prefs/executor.xml"
SU_SETTINGS = "com.android.settings"
SU_WINDOW = SU_SETTINGS + "/" + SU_SETTINGS + ".cyanogenmod.superuser.MultitaskSuRequestActivity"
LAUNCHER_INTENT = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")
BASIC_PERMISSIONS = {
    "READ_EXTERNAL_STORAGE": 23, "WRITE_EXTERNAL_STORAGE": 23,
    "CAMERA": 23, "RECORD_AUDIO": 23, "ACCESS_COARSE_LOCATION": 23, "ACCESS_FINE_LOCATION": 23,
    "SYSTEM_ALERT_WINDOW": 23, "POST_NOTIFICATIONS": 33,
}


def validate_core_transport(url: str, *, secure: str, local: str) -> None:
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Core 后端地址无效")
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = parsed.hostname == "localhost"
    if parsed.scheme != secure and not (parsed.scheme == local and loopback):
        raise PermissionError(f"非回环 Core 后端地址必须使用 {secure.upper()}")


class ArtifactCache:
    def __init__(self, root, connection, *, capacity=2 * 1024**3):
        self.root, self.connection, self.capacity = root, connection, capacity
        self.refs, self.lock = Counter(), asyncio.Lock()

    def _path(self, digest):
        if not DIGEST.fullmatch(digest):
            raise ArtifactError("artifact_identity_mismatch", "Core 收到无效的物料摘要")
        self.root.mkdir(parents=True, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ArtifactError("artifact_cache_unsafe", "Core 物料目录必须是普通目录")
        return self.root / digest

    @staticmethod
    def _size(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ArtifactError("artifact_cache_unsafe", "Core 物料缓存必须是普通文件")
        return info.st_size

    @contextmanager
    def use(self, digest, size):
        path = self._path(digest)
        if self._size(path) != size:
            raise ArtifactError("artifact_cache_missing", "物料缓存已丢失或长度不符，请重试分发")
        os.utime(path)
        self.refs[digest] += 1
        try:
            yield path
        finally:
            self.refs[digest] -= 1
            if not self.refs[digest]:
                del self.refs[digest]

    async def prefetch(self, core_id, artifact_id, digest, size):
        async with self.lock:
            path = self._path(digest)
            cached_size = self._size(path)
            if cached_size == size:
                def hash_file():
                    with path.open("rb") as file:
                        return file_digest(file, "sha256").hexdigest()
                if await asyncio.to_thread(hash_file) == digest:
                    os.utime(path)
                    return True
            if cached_size is not None:
                if self.refs[digest]:
                    raise ArtifactError("artifact_cache_invalid", "正在使用的缓存未通过核验")
                path.unlink()
            url, token, tls = self.connection()
            try:
                validate_core_transport(url, secure="https", local="http")
            except PermissionError:
                raise ArtifactError("artifact_https_required", "非回环物料下载必须使用 HTTPS") from None
            except ValueError:
                raise ArtifactError("artifact_backend_url_invalid", "Core 物料后端地址无效") from None
            endpoint = f"{url.rstrip('/')}/cores/{quote(core_id, safe='')}/ops/artifacts/{quote(artifact_id, safe='')}"
            entries = [(entry, self._size(entry)) for entry in self.root.iterdir() if DIGEST.fullmatch(entry.name)]
            used = sum(length for _, length in entries)
            for entry, length in sorted(entries, key=lambda row: row[0].stat().st_mtime_ns):
                if used + size <= self.capacity:
                    break
                if not self.refs[entry.name]:
                    entry.unlink()
                    used -= length
            if used + size > self.capacity:
                raise ArtifactError("artifact_cache_full", "Core 物料缓存没有足够空间")

            with NamedTemporaryFile(dir=self.root, suffix=".part", delete=False) as file:
                part = Path(file.name)
                hasher, seen = sha256(), 0
                try:
                    async with httpx.AsyncClient(verify=tls or True, trust_env=False, timeout=30) as client:
                        async with client.stream("GET", endpoint, headers={
                            "X-Core-Token": token, "Accept-Encoding": "identity",
                        }) as response:
                            if response.status_code != 200:
                                raise ArtifactError("artifact_download_failed", f"物料下载返回 HTTP {response.status_code}")
                            if (response.headers.get("X-Artifact-Sha256") != digest or
                                    response.headers.get("Content-Length") != str(size)):
                                raise ArtifactError("artifact_identity_mismatch", "下载声明的物料摘要或长度不一致")
                            async for chunk in response.aiter_raw(chunk_size=256 * 1024):
                                seen += len(chunk)
                                if seen > size:
                                    raise ArtifactError("artifact_identity_mismatch", "下载超出登记长度")
                                hasher.update(chunk)
                                file.write(chunk)
                    if seen != size or hasher.hexdigest() != digest:
                        raise ArtifactError("artifact_identity_mismatch", "下载内容的长度或 SHA-256 不一致")
                    file.close()
                    part.replace(path)
                except httpx.HTTPError as error:
                    raise ArtifactError("artifact_download_failed", f"物料下载失败：{type(error).__name__}") from error
                finally:
                    file.close()
                    part.unlink(missing_ok=True)
            return False


class GuestMaintenance:
    def __init__(self, adb, node, run, *, adb_transport=None):
        self.adb = [adb.strip('"'), "-H", "127.0.0.1", "-P", "5037"]
        self.node = int(node)
        self.serial = f"127.0.0.1:{5555 + 2 * self.node}"
        self.run = run
        self.adb_transport = adb_transport
        self.selinux_mode = "unknown"

    async def connect(self):
        if self.adb_transport is not None:
            while True:
                try:
                    if await self.adb_transport.ensure_network_serial(self.node):
                        return
                except ConnectionRefusedError:
                    break
                except (AdbRawCaptureError, OSError, TimeoutError):
                    pass
                await asyncio.sleep(0.5)
        await self.run([self.adb[0], "start-server"], timeout=10, log_output=False,
                       detach_stdio=True, inherit_job=True)
        quiet = {"log_error": False} if self.run is async_run_exec else {}
        while True:
            try:
                await self.run([*self.adb, "connect", self.serial], timeout=10, log_output=False, **quiet)
            except CommandExecutionError:
                pass  # The transport may still appear in devices during guest startup.
            devices = await self.run([*self.adb, "devices"], timeout=5, log_output=False)
            peers = [line.split()[:2] for line in devices.splitlines()]
            if [self.serial, "device"] in peers:
                return
            if [self.serial, "offline"] in peers:
                await self.run([*self.adb, "disconnect", self.serial], timeout=5, log_output=False, **quiet)
            await asyncio.sleep(0.5)

    async def command(self, *args, timeout=10, log_output=False, max_bytes=4 * 1024 * 1024):
        if self.adb_transport is not None and args and args[0] == "shell":
            shell_command = str(args[1]) if len(args) == 2 else shlex.join(map(str, args[1:]))
            try:
                output, returncode = await self.adb_transport.run_shell_checked(
                    self.node, shell_command, timeout=timeout, max_bytes=max_bytes,
                    prefer_network_serial=True,
                )
            except (AdbRawCaptureError, ConnectionError) as error:
                if (getattr(error, "reason", None) != "transport_unavailable"
                        and not isinstance(error, ConnectionError)) or getattr(error, "submitted", False):
                    raise CommandExecutionError(f"ADB TCP shell failed: {error}") from error
            else:
                if returncode != 0:
                    raise CommandExecutionError(
                        f"ADB TCP shell exited with {returncode}", signed_return_code=returncode, stdout=output,
                    )
                return output.strip()
        return (await self.run([*self.adb, "-s", self.serial, *args], timeout=timeout, log_output=log_output)).strip()

    async def shell(self, *args, timeout=10, log_output=False, max_bytes=4 * 1024 * 1024):
        return await self.command(
            "shell", shlex.join(map(str, args)), timeout=timeout, log_output=log_output, max_bytes=max_bytes,
        )

    async def read_script_trace(self, *, executor_package: str = EXECUTOR, max_bytes: int = 1048576,
                                 timeout_seconds: float = 8.0) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", executor_package):
            raise ValueError("executor_package 无效")
        max_bytes = max(1024, min(4194304, int(max_bytes)))
        tail_limit = max_bytes
        public = f"/storage/emulated/0/Android/data/{executor_package}/files/public"
        private = f"/data/user/0/{executor_package}/files/public"
        script = (f"if [ -d {shlex.quote(public)} ]; then d={shlex.quote(public)}; "
                  f"elif [ -d {shlex.quote(private)} ]; then d={shlex.quote(private)}; else d=''; fi; "
                  "printf '__DIR__%s\\n' \"$d\"; "
                  f"for i in 0 1; do sz=0; "
                  f"if [ -n \"$d\" ] && [ -f \"$d/script_trace_$i.jsonl\" ]; then "
                  f"sz=$(wc -c < \"$d/script_trace_$i.jsonl\" 2>/dev/null || echo 0); fi; "
                  f"printf '__SLOT%s_SIZE__%s__\\n' \"$i\" \"$sz\"; "
                  f"if [ -n \"$d\" ] && [ -f \"$d/script_trace_$i.jsonl\" ]; then "
                  f"tail -c {tail_limit} \"$d/script_trace_$i.jsonl\"; fi; printf '\\n__END_SLOT__\\n'; done")
        output = (await self.command(
            "shell", script, timeout=timeout_seconds, log_output=False, max_bytes=max_bytes * 2 + 4096,
        )).replace("\r\n", "\n")
        dir_match = re.search(r"__DIR__(.*?)(?:__SLOT|$)", output, re.S)
        public_dir = dir_match.group(1).strip() if dir_match else ""
        slot_records: list[tuple[int, bool, list[tuple[dict[str, Any], str, int]]]] = []
        total_bytes = 0
        truncated = False
        for slot in ("0", "1"):
            match = re.search(rf"__SLOT{slot}(?:_SIZE__(\d+))?__\n?(.*?)\n?__END_SLOT__", output, re.S)
            reported_size = int(match.group(1)) if match and match.group(1) else None
            raw = match.group(2).strip("\n").encode("utf-8") if match else b""
            total_bytes += len(raw)
            slot_truncated = (reported_size > tail_limit) if reported_size is not None else (len(raw) >= tail_limit)
            rows = raw.splitlines()
            if slot_truncated and rows:
                rows = rows[1:]
            slot_parsed: list[tuple[dict[str, Any], str, int]] = []
            max_seq = -1
            for ordinal, row in enumerate(rows):
                try:
                    decoded = row.decode("utf-8")
                    item = json.loads(decoded)
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(item, dict):
                    slot_parsed.append((item, decoded, ordinal))
                    if type(item.get("seq")) is int and item["seq"] > max_seq:
                        max_seq = item["seq"]
            if slot_parsed:
                slot_records.append((max_seq, slot_truncated, slot_parsed))
        slot_records.sort(key=lambda entry: entry[0])
        parsed: list[tuple[dict[str, Any], str, int]] = []
        if slot_records and slot_records[-1][1]:
            truncated = True
            parsed = list(slot_records[-1][2])
        else:
            for _, slot_truncated, slot_parsed in slot_records:
                truncated |= slot_truncated
                parsed.extend(slot_parsed)
        parsed.sort(key=lambda row: (0, int(row[0]["seq"]), row[2]) if type(row[0].get("seq")) is int else (1, str(row[0].get("ts", "")), row[2]))
        unique: list[tuple[dict[str, Any], str, int]] = []
        seen: set[int] = set()
        for item in parsed:
            seq = item[0].get("seq")
            if type(seq) is int and seq in seen: continue
            if type(seq) is int: seen.add(seq)
            unique.append(item)
        lines: list[str] = []
        used = 0
        for _, line, _ in reversed(unique):
            size = len(line.encode("utf-8")) + (1 if lines else 0)
            if used + size > max_bytes:
                truncated = True
                break
            lines.append(line)
            used += size
        lines.reverse()
        return {"ok": True, "exists": bool(public_dir), "lines": lines, "total_bytes": total_bytes,
                "truncated": truncated, "public_dir": public_dir}

    @staticmethod
    async def instance_root(gate, node, confirm):
        enabled, _ = await GuestMaintenance.enable_instance_root_with_change(gate, node, confirm)
        return enabled

    @staticmethod
    async def enable_instance_root_with_change(gate, node, confirm, *, sample=None):
        path = gate.records.directory.parent / "config" / f"leidian{node}.config"
        config = decode_ld_config_bytes(path.read_bytes())
        key = "basicSettings.rootMode"
        if type(config.get(key)) is not bool:
            raise ArtifactError("instance_root_unknown", "实例配置未提供可识别的 rootMode")
        if not config[key] and confirm:
            sample = await gate.list2() if sample is None else sample
            if (gate.state != "holding_maintenance" or node not in gate.members or node not in sample
                    or is_non_idle(sample[node]) or path.is_symlink()):
                raise ArtifactError("instance_root_not_idle", "只有门禁已确认停机的实例可以启用 ROOT")
            config[key] = True
            atomic_write_bytes(path, serialize_ld_config(config))
            return True, True
        return config[key], False

    async def installed(self, package):
        return f"package:{package}" in (await self.shell("pm", "list", "packages", "--user", 0, package)).splitlines()

    @staticmethod
    def version(package_info):
        code = re.search(r"(?m)^\s+versionCode=(\d+)\b", package_info)
        name = re.search(r"(?m)^\s+versionName=(.*)$", package_info)
        if not code or not name:
            raise ArtifactError("apk_package_unconfirmed", "无法核实已安装应用的版本")
        value = name[1].strip()
        return int(code[1]), "" if value == "null" else value

    async def install(self, local, params, instance_root):
        sdk = AndroidSDK.discover()
        sdk.require()
        meta = params["metadata"]
        package = meta["package_name"]
        if not PACKAGE_NAME.fullmatch(package):
            raise ArtifactError("apk_unreadable", "APK 包名无效")
        api = int(await self.shell("getprop", "ro.build.version.sdk"))
        if api < meta["min_sdk"]:
            raise ArtifactError("apk_min_sdk_incompatible", f"客机 API {api} 低于 APK 最低版本 {meta['min_sdk']}")
        abi = (await self.shell("getprop", "ro.product.cpu.abilist")).split(",")
        if abi == [""]:
            abi = [await self.shell("getprop", prop) for prop in ("ro.product.cpu.abi", "ro.product.cpu.abi2")]
            abi = list(filter(None, abi))
        supported = set(meta["supported_abis"])
        if "noarch" not in supported and not supported.intersection(abi):
            raise ArtifactError("apk_abi_incompatible", "APK 与该客机的 ABI 不兼容")
        digest = await sdk.verify(local, api)
        if api == meta["verified_for_api"] and digest != meta["signing_certificate_digest"]:
            raise ArtifactError("apk_signature_invalid_for_api", "Core 验证的 APK 签名与登记签名不一致")
        previous = None
        if await self.installed(package):
            previous = self.version(await self.shell("dumpsys", "package", package))
            paths = [line.removeprefix("package:") for line in (await self.shell(
                "pm", "path", "--user", 0, package)).splitlines() if line.startswith("package:/")]
            base = paths[0] if len(paths) == 1 else next((path for path in paths if path.endswith("/base.apk")), None)
            if base is None:
                raise ArtifactError("apk_unreadable", "无法定位客机已安装应用的基础 APK")
            with TemporaryDirectory() as tmp:
                installed = Path(tmp) / "installed.apk"
                await self.command("pull", base, str(installed), timeout=35)
                if await sdk.verify(installed, api) != digest:
                    raise ArtifactError("apk_signature_mismatch", "已装包的签名与上传物料不匹配", 409)
            if previous[0] > meta["version_code"]:
                raise ArtifactError("apk_downgrade_forbidden", "APK 版本低于客机已装版本", 409)

        stage = f"/data/local/tmp/ldplayer2-{uuid4().hex}.apk"
        try:
            await self.command("push", str(local), stage, timeout=45)
            try:
                output = await self.shell("pm", "install", "-r", stage, timeout=75, log_output=True)
            except CommandExecutionError as error:
                output = error.stdout
                if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" not in output:
                    raise ArtifactError("apk_install_failed", f"客机 APK 安装失败：{output or error}") from error
            if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in output:
                raise ArtifactError("apk_signature_mismatch", "客机拒绝用不同签名更新已装包", 409)
            if "Success" not in output.splitlines():
                raise ArtifactError("apk_install_failed", f"客机 APK 安装失败：{output}")
        finally:
            await self.shell("rm", "-f", stage)

        package_info = await self.shell("dumpsys", "package", package)
        code, name = self.version(package_info)
        if (code, name) != (meta["version_code"], meta["version_name"]):
            raise ArtifactError("apk_package_unconfirmed", "客机安装版本与物料不一致")
        permissions = await self.grant_permissions(package, api, meta["requested_permissions"]) if params["grant_basic_permissions"] else {}
        root = await self.root_state(package, instance_root) if params["check_or_enable_root"] else None
        updated = re.search(r"(?m)^\s+lastUpdateTime=(.*)$", package_info)
        return {"ok": True, "artifact_id": params["artifact_id"], "sha256": params["sha256"], "package_name": package,
                "version_code": code, "version_name": name, "last_update_time": updated[1].strip() if updated else None,
                "device_api": api, "device_abis": abi, "signing_certificate_digest": digest,
                "reinstalled": previous == (code, name), "permissions": permissions, "root": root}

    async def grant_permissions(self, package, api, requested):
        result = {}
        for short, minimum in BASIC_PERMISSIONS.items():
            permission = "android.permission." + short
            if permission not in requested:
                result[short] = {"status": "skipped_not_requested"}
            elif api < minimum:
                result[short] = {"status": "skipped_unsupported_api"}
            else:
                try:
                    if short == "SYSTEM_ALERT_WINDOW":
                        await self.shell("appops", "set", package, short, "allow")
                        allowed = bool(re.search(r"\bSYSTEM_ALERT_WINDOW:\s*allow\b",
                                                 await self.shell("appops", "get", package, short)))
                    else:
                        await self.shell("pm", "grant", "--user", 0, package, permission)
                        allowed = bool(re.search(rf"(?m)^\s*{re.escape(permission)}:\s*granted=true\b",
                                                 await self.shell("dumpsys", "package", package)))
                    result[short] = {"status": "granted"} if allowed else {
                        "status": "failed", "message": "授权状态读回复核失败"}
                except CommandExecutionError as error:
                    result[short] = {"status": "failed", "message": error.stdout or str(error)}
        return result

    async def root_state(self, package, instance_root):
        adb_root = await self.shell("id", "-u") == "0"
        preferred = None
        if package == EXECUTOR and adb_root:
            preferred = await self.executor_backend()
        return {"instance_root_mode": instance_root, "adb_root_uid0": adb_root,
                "app_su_grant_status": ("instance_root_disabled" if not instance_root else
                                        "remembered_unverified" if preferred == "ROOT" else
                                        "requires_first_manual_confirm"),
                "executor_preferred_backend": preferred, "auto_grant_attempted": False,
                "auto_grant_outcome": None, "auto_grant_detail": None}

    async def executor_backend(self):
        if await self.exists(PREFS):
            return (await self.read_prefs()).findtext("./string[@name='preferredBackend']")
        return None

    @staticmethod
    def ui_bounds(node):
        match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
        if match:
            x1, y1, x2, y2 = map(int, match.groups())
            if x1 < x2 and y1 < y2:
                return x1, y1, x2, y2
        raise ArtifactError("dialog_mismatch", "控件没有有效的触摸范围")

    @staticmethod
    def su_controls(nodes):
        def find(id, cls, **attrs):
            matches = [node for node in nodes if node.get("package") == SU_SETTINGS
                       and node.get("resource-id") == id and node.get("class") == "android.widget." + cls
                       and all(node.get(k) == v for k, v in attrs.items())]
            if len(matches) != 1:
                raise ArtifactError("dialog_mismatch", "前台窗口缺少可唯一识别的雷电超级用户控件")
            return matches[0]

        find("android:id/title", "TextView", text="超级用户请求", enabled="true")
        request = find(f"{SU_SETTINGS}:id/request", "TextView", enabled="true").get("text", "")
        remember = find(f"{SU_SETTINGS}:id/remember_forever", "RadioButton", text="永久记住选择",
                        clickable="true", checkable="true", enabled="true")
        allow = find(f"{SU_SETTINGS}:id/allow", "Button", clickable="true")
        allow_state = allow.get("enabled"), allow.get("text", "")
        if (not request or remember.get("checked") not in {"true", "false"}
                or allow_state != ("true", "允许") and not (
                    allow_state[0] == "false" and re.fullmatch(r"允许 \([0-9]+\)", allow_state[1]))):
            raise ArtifactError("dialog_mismatch", "无法识别请求方文本或弹窗控件状态")
        return request, remember, allow

    async def auto_grant_root(self, package, root, *, cancelled, deadline):
        loop = asyncio.get_running_loop()
        if not root["instance_root_mode"]:
            root["auto_grant_outcome"] = "instance_root_disabled"
        elif not root["adb_root_uid0"]:
            root["auto_grant_outcome"] = "adb_root_unavailable"
        elif cancelled():
            root["auto_grant_outcome"] = "cancelled"
        elif deadline - loop.time() <= 5:
            root["auto_grant_outcome"] = "budget_exhausted"
        if root["auto_grant_outcome"] is not None:
            return

        root["auto_grant_attempted"] = True
        remote = f"/data/local/tmp/ldplayer2-ui-{uuid4().hex}.xml"
        launched = False

        def check_cancelled():
            if cancelled():
                raise ArtifactError("cancelled", "已取消自动确认 ROOT")

        async def focus():
            output = await self.shell("dumpsys", "window", "windows", timeout=3)
            match = re.search(r"(?m)^\s*mCurrentFocus=Window\{[^\n]+?\su0\s+([^\s}]+)\}", output)
            return match[1] if match else None

        async def tree():
            # Remove an old dump first: some Android 7 dump errors still return exit status 0.
            xml = await self.command("shell", f"rm -f {remote} && uiautomator dump {remote} >/dev/null && cat {remote}",
                                     timeout=6)
            return list(ET.fromstring(xml).iter("node"))

        async def input_for(window, *args):
            if await focus() != window:
                raise ArtifactError("dialog_mismatch", "输入前前台窗口已变化")
            check_cancelled()
            await self.shell("input", *args, timeout=3)

        async def tap(window, node):
            x1, y1, x2, y2 = self.ui_bounds(node)
            await input_for(window, "tap", (x1 + x2) // 2, (y1 + y2) // 2)

        cutoff = min(deadline - 4, loop.time() + 22)
        try:
            async with asyncio.timeout_at(cutoff):
                if await focus() == SU_WINDOW:
                    raise ArtifactError("dialog_mismatch", "启动目标应用前已有超级用户请求")
                resolution = await self.shell("cmd", "package", "resolve-activity", "--brief", "--user", 0,
                                              *LAUNCHER_INTENT, "-p", package, timeout=4)
                component = resolution.splitlines()[-1] if resolution else ""
                if not re.fullmatch(rf"{re.escape(package)}/[A-Za-z_.$][\w.$]*", component, re.ASCII):
                    raise ArtifactError("launcher_not_found", "未找到目标应用的主启动界面")
                check_cancelled()
                launched = True
                start = await self.shell("am", "start", "-W", "--user", 0, *LAUNCHER_INTENT, "-n", component,
                                         timeout=6)
                if "Status: ok" not in start.splitlines():
                    raise ArtifactError("launcher_not_found", "无法启动目标应用的主界面")

                observed_until = min(cutoff - 0.25, loop.time() + 12)
                window, triggered, scrolls, already_connected = None, False, 0, False
                while loop.time() < observed_until:
                    check_cancelled()
                    window = await focus()
                    if window == SU_WINDOW:
                        break
                    if window == EXECUTOR + "/com.xxexecutor.ui.MainActivity" and package == EXECUTOR and not triggered:
                        nodes = await tree()
                        if any(n.get("package") == EXECUTOR and "Root：已连接" in n.get("text", "") for n in nodes):
                            already_connected = True
                            break
                        buttons = [n for n in nodes if n.get("package") == EXECUTOR and n.get("resource-id") == ""
                                   and n.get("class") == "android.widget.Button" and n.get("text") == "探测并连接 ROOT"
                                   and n.get("clickable") == "true"]
                        if len(buttons) == 1 and buttons[0].get("enabled") == "true":
                            await tap(window, buttons[0])
                            triggered = True
                        elif not buttons and scrolls < 2:
                            views = [n for n in nodes if n.get("package") == EXECUTOR
                                     and n.get("class") == "android.widget.ScrollView" and n.get("scrollable") == "true"]
                            if len(views) == 1:
                                x1, y1, x2, y2 = self.ui_bounds(views[0])
                                x, h = (x1 + x2) // 2, y2 - y1
                                await input_for(window, "swipe", x, y1 + 7 * h // 8, x, y1 + h // 8, 400)
                                scrolls += 1
                    await asyncio.sleep(0.25)
                if window != SU_WINDOW:
                    check_cancelled()
                    if already_connected:
                        root["executor_preferred_backend"] = await self.executor_backend()
                        if root["executor_preferred_backend"] == "ROOT":
                            root.update(app_su_grant_status="auto_granted_and_remembered",
                                        auto_grant_outcome="granted_and_remembered")
                        else:
                            root.update(app_su_grant_status="auto_grant_failed",
                                        auto_grant_outcome="verification_failed",
                                        auto_grant_detail="界面显示 ROOT 已连接，但执行器后端未确认 ROOT")
                        return
                    if package == EXECUTOR:
                        root["executor_preferred_backend"] = await self.executor_backend()
                        if root["executor_preferred_backend"] == "ROOT":
                            root["app_su_grant_status"] = "remembered_unverified"
                    root["auto_grant_outcome"] = "dialog_not_triggered"
                    return

                request, remember, allow = self.su_controls(await tree())
                if package == EXECUTOR and request not in EXECUTOR_SU_REQUESTS:
                    raise ArtifactError("dialog_mismatch", "超级用户请求方不是 NF Executor / XX Executor")
                if remember.get("checked") == "false":
                    await tap(SU_WINDOW, remember)
                while remember.get("checked") != "true" or allow.get("enabled") != "true":
                    check_cancelled()
                    if await focus() != SU_WINDOW:
                        raise ArtifactError("dialog_mismatch", "超级用户请求在允许前离开前台")
                    current, remember, allow = self.su_controls(await tree())
                    if current != request:
                        raise ArtifactError("dialog_mismatch", "超级用户请求方发生变化")
                await tap(SU_WINDOW, allow)

                while await focus() == SU_WINDOW:
                    check_cancelled()
                    await asyncio.sleep(0.25)
                if package == EXECUTOR:
                    prior = root["executor_preferred_backend"]
                    verified_until = min(cutoff - 0.25, loop.time() + 4)
                    while loop.time() < verified_until:
                        check_cancelled()
                        root["executor_preferred_backend"] = await self.executor_backend()
                        if root["executor_preferred_backend"] == "ROOT" and (prior != "ROOT" or any(
                                n.get("package") == EXECUTOR and "Root：已连接" in n.get("text", "")
                                for n in await tree())):
                            break
                        await asyncio.sleep(0.25)
                    else:
                        raise ArtifactError("verification_failed", "已点击允许，但未证实 XX Executor 连接 ROOT")
                    root.update(app_su_grant_status="auto_granted_and_remembered",
                                auto_grant_outcome="granted_and_remembered")
                else:
                    root.update(app_su_grant_status="remembered_unverified", auto_grant_outcome="allow_clicked_unverified")
        except ArtifactError as error:
            outcome = "verification_failed" if error.code == "executor_preferences_invalid" else error.code
            root.update(auto_grant_outcome=outcome, auto_grant_detail=str(error))
            if error.code != "cancelled":
                root["app_su_grant_status"] = "auto_grant_failed"
        except (TimeoutError, CommandExecutionError, OSError, ET.ParseError, ValueError) as error:
            root.update(app_su_grant_status="auto_grant_failed",
                        auto_grant_outcome="timed_out" if isinstance(error, (TimeoutError, CommandTimeoutError))
                        else "command_failed",
                        auto_grant_detail="自动确认 ROOT 未完成：" + type(error).__name__)
        finally:
            if launched:
                try:
                    async with asyncio.timeout_at(deadline):
                        await self.shell("am", "force-stop", "--user", 0, package, timeout=2)
                except (CommandExecutionError, TimeoutError, OSError):
                    detail = root["auto_grant_detail"]
                    root["auto_grant_detail"] = (detail + "；" if detail else "") + "应用停止未确认"
                try:
                    async with asyncio.timeout_at(deadline):
                        await self.shell("rm", "-f", remote, timeout=1)
                except (CommandExecutionError, TimeoutError, OSError):
                    detail = root["auto_grant_detail"]
                    root["auto_grant_detail"] = (detail + "；" if detail else "") + "临时控件树清理未确认"

    async def exists(self, path):
        quoted = shlex.quote(str(path))
        return await self.command("shell", f"if [ -e {quoted} ] || [ -L {quoted} ]; then echo present; fi") == "present"

    async def context(self, path):
        try:
            output = await self.shell("ls", "-Zd", path)
        except CommandExecutionError as error:
            raise ArtifactError("executor_file_unverified", "无法读取应用文件的 SELinux 标签") from error
        label = re.match(r"(u:object_r:[A-Za-z0-9_:,]+|\?)(?=\s)", output)
        if not label:
            raise ArtifactError("executor_file_unverified", "无法读取应用文件的 SELinux 标签")
        return None if label[0] == "?" else label[0]

    async def detect_selinux(self):
        try:
            reported = (await self.shell("getenforce")).lower()
        except CommandExecutionError:
            reported = "unknown"
        label = await self.context(APP_DIR)
        if reported == "disabled" and label is None and not await self.exists("/sys/fs/selinux/enforce"):
            return "disabled"
        if label is None:
            raise ArtifactError("executor_file_unverified", "客机 SELinux 未确认关闭，且应用目录没有可核验的标签")
        return reported if reported in ("enforcing", "permissive") else "unknown"

    async def identity(self, path):
        try:
            label = None if self.selinux_mode == "disabled" else await self.context(path)
            numbers = (await self.shell("stat", "-c", "%u:%g %a %s", path)).split()
        except CommandExecutionError as error:
            raise ArtifactError("executor_file_unverified", "无法读取应用文件的安全属性") from error
        if ((label is None and self.selinux_mode != "disabled") or len(numbers) != 3
                or not re.fullmatch(r"\d+:\d+", numbers[0])
                or not re.fullmatch(r"[0-7]{3,4}", numbers[1]) or not numbers[2].isdecimal()):
            raise ArtifactError("executor_file_unverified", "无法核实应用文件属主、权限或 SELinux 标签")
        return numbers[0], numbers[1], label, int(numbers[2])

    async def read_prefs(self):
        await self.shell("test", "!", "-L", PREFS)
        if int(await self.shell("stat", "-c", "%s", PREFS)) > 1024**2:
            raise ArtifactError("executor_preferences_invalid", "执行器偏好文件超出读取限额")
        try:
            prefs = ET.fromstring(await self.shell("cat", PREFS))
        except ET.ParseError as error:
            raise ArtifactError("executor_preferences_invalid", "执行器偏好文件 XML 无效") from error
        if prefs.tag != "map":
            raise ArtifactError("executor_preferences_invalid", "执行器偏好文件根节点无效")
        return prefs

    async def ensure_dir(self, directory, owner, label):
        if not await self.exists(directory):
            await self.shell("mkdir", directory)
            await self.shell("chown", owner, directory)
            await self.shell("chmod", "0700", directory)
            if label is not None:
                await self.shell("chcon", label, directory)
        await self.shell("test", "!", "-L", directory)
        await self.shell("test", "-d", directory)
        if (await self.identity(directory))[0] != owner:
            raise ArtifactError("executor_file_unverified", "脚本目录与执行器属主不一致")

    async def verify_file(self, path, owner, mode, label, size, digest, debug):
        await self.shell("test", "!", "-L", path)
        await self.shell("test", "-f", path)
        if await self.identity(path) != (owner, mode, label, size):
            raise ArtifactError("executor_file_unverified", "文件 UID/GID、权限、SELinux 标签或长度核验失败")
        reader = ["run-as", EXECUTOR] if debug else []
        output = (await self.shell(*reader, "sha256sum", path)).split()
        if not output or output[0] != digest:
            raise ArtifactError("executor_file_unverified", "执行器文件 SHA-256 读回复核失败")

    async def publish(self, local, target, owner, mode, label, size, digest, debug):
        if await self.exists(target):
            await self.shell("test", "!", "-L", target)
            await self.shell("test", "-f", target)
        stage = target.parent / f".ldplayer2-{uuid4().hex}.tmp"
        try:
            await self.command("push", str(local), str(stage), timeout=45)
            await self.shell("chown", owner, stage)
            await self.shell("chmod", mode, stage)
            if label is not None:
                await self.shell("chcon", label, stage)
            await self.verify_file(stage, owner, mode, label, size, digest, debug)
            await self.shell("mv", "-f", stage, target)
            await self.verify_file(target, owner, mode, label, size, digest, debug)
        except CommandExecutionError as error:
            raise ArtifactError("executor_file_unverified", "无法发布或读回复核执行器文件") from error
        finally:
            await self.shell("rm", "-f", stage)

    async def push_script(self, local, params):
        if not await self.installed(EXECUTOR):
            raise ArtifactError("executor_not_installed", "客机未安装 XX_Executor")
        if await self.shell("id", "-u") != "0":
            raise ArtifactError("executor_adb_root_required", "无法验证客机 ADB 维护通道为 UID 0")
        for attempt in range(3):
            try:
                await self.shell("am", "force-stop", EXECUTOR, timeout=10)
                break
            except (CommandTimeoutError, TimeoutError) as error:
                if attempt == 2:
                    raise ArtifactError("executor_force_stop_timeout", "停止执行器超时，脚本未发布") from error
                await asyncio.sleep(0.1 * (attempt + 1))
        package = await self.shell("dumpsys", "package", EXECUTOR)
        debug = bool(re.search(r"(?im)^\s*(?:pkg)?flags=\[[^\]\r\n]*\bDEBUGGABLE\b", package))
        self.selinux_mode = await self.detect_selinux()
        owner, _, label, _ = await self.identity(APP_DIR)
        uid = re.search(r"(?m)^\s*userId=(\d+)\b", package)
        if (not uid or uid[1] == "0" or uid[1] != owner.split(":")[0]
                or debug and await self.shell("run-as", EXECUTOR, "id", "-u") != uid[1]):
            raise ArtifactError("executor_file_unverified", "无法验证执行器应用 UID")
        await self.ensure_dir(APP_DIR / "files", owner, label)
        await self.ensure_dir(SCRIPTS, owner, label)
        await self.ensure_dir(PREFS.parent, owner, label)
        has_prefs = await self.exists(PREFS)
        if has_prefs:
            prefs = await self.read_prefs()
        else:
            prefs = ET.Element("map")
        selected = prefs.find("./string[@name='selectedScript']")
        literal = (selected.text or "") if selected is not None else ""
        alias = f"/data/data/{EXECUTOR}/"
        physical = str(APP_DIR) + "/" + literal[len(alias):] if literal.startswith(alias) else literal
        filename = params["filename"]
        if PurePosixPath(filename).name != filename or not filename.endswith((".xsp", ".lua")) or "\\" in filename:
            raise ArtifactError("artifact_filename_invalid", "脚本文件名无效")
        paths = (await self.shell("find", SCRIPTS, "-maxdepth", 2, "-type", "f", "-print0")).strip("\0").split("\0")
        matches = sorted(path for path in paths if PurePosixPath(path).name == filename
                         and PurePosixPath(path).is_relative_to(SCRIPTS))
        if physical in matches:
            target = PurePosixPath(physical)
        elif len(matches) > 1:
            raise ArtifactError("executor_script_conflict", "存在多份同名脚本且当前选中项未命中", 409)
        else:
            target = PurePosixPath(matches[0]) if matches else SCRIPTS / filename
        extras = [path for path in matches if path != str(target)]
        parent = target.parent
        await self.ensure_dir(parent, owner, label)
        _, _, target_label, _ = await self.identity(parent)
        await self.publish(local, target, owner, "600", target_label,
                           params["size_bytes"], params["sha256"], debug)

        changed = physical != str(target) and (params["set_as_selected"] or not literal or (
            PurePosixPath(physical).is_relative_to(SCRIPTS) and physical not in paths))
        if changed:
            if selected is None:
                selected = ET.SubElement(prefs, "string", {"name": "selectedScript"})
            selected.text = str(target)
            data = ET.tostring(prefs, encoding="utf-8", xml_declaration=True)
            with NamedTemporaryFile(suffix=".xml", delete=False) as file:
                local_prefs = Path(file.name)
                try:
                    file.write(data)
                    file.close()
                    _, _, prefs_label, _ = await self.identity(PREFS.parent)
                    await self.publish(local_prefs, PREFS, owner, "660", prefs_label, len(data),
                                       sha256(data).hexdigest(), debug)
                finally:
                    file.close()
                    local_prefs.unlink(missing_ok=True)
        removed = []
        if params["cleanup_duplicate_copies"]:
            for extra in extras:
                await self.shell("rm", extra)
                removed.append(extra)
                folder = PurePosixPath(extra).parent
                if (re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", folder.name)
                        and not await self.shell("ls", "-A", folder)):
                    await self.shell("rmdir", folder)
        return {"ok": True, "artifact_id": params["artifact_id"], "sha256": params["sha256"],
                "target_path": literal if physical == str(target) else str(target),
                "selected_script": str(target) if changed else (literal or None),
                "selection_changed": changed, "duplicate_copies_preserved": [p for p in extras if p not in removed],
                "duplicate_copies_removed": removed, "verification_channel": "run_as" if debug else "adb_root",
                "uid_gid": owner, "mode": "0600", "selinux_mode": self.selinux_mode, "selinux_context": target_label}

    async def resolve_executor_script_config_target(
        self, config_filename: str, *, executor_package: str = EXECUTOR,
    ) -> tuple[str, str, PurePosixPath]:
        pkg = str(executor_package or EXECUTOR).strip() or EXECUTOR
        if not PACKAGE_NAME.fullmatch(pkg):
            raise ArtifactError("executor_package_invalid", "执行器包名无效")
        safe_name = validate_config_filename(config_filename)
        if not await self.installed(pkg):
            raise ArtifactError("executor_not_installed", "客机未安装 XX_Executor")
        if await self.shell("id", "-u") != "0":
            raise ArtifactError("executor_adb_root_required", "无法验证客机 ADB 维护通道为 UID 0")

        app_dir = PurePosixPath("/data/user/0") / pkg
        scripts_dir = app_dir / "files/scripts"
        prefs_path = app_dir / "shared_prefs/executor.xml"
        selected_script = ""
        if await self.exists(prefs_path):
            try:
                raw_xml = await self.shell("cat", prefs_path)
                prefs = ET.fromstring(raw_xml)
                if prefs.tag == "map":
                    node = prefs.find("./string[@name='selectedScript']")
                    candidate = (node.text or "").strip() if node is not None else ""
                    if candidate and await self.exists(candidate):
                        selected_script = candidate
            except (CommandExecutionError, ET.ParseError):
                pass
        if not selected_script:
            if await self.exists(scripts_dir):
                raw_paths = (await self.shell("find", scripts_dir, "-maxdepth", 2, "-type", "f", "-print0")).strip("\0")
                candidates = [
                    p for p in raw_paths.split("\0")
                    if p and p.lower().endswith((".xsp", ".lua")) and PurePosixPath(p).is_relative_to(scripts_dir)
                ]
                candidates.sort(key=lambda item: PurePosixPath(item).name.lower())
                if candidates:
                    selected_script = candidates[0]
        if not selected_script:
            raise ArtifactError("executor_script_missing", "客机未找到已安装脚本，请先推送 .xsp 或 .lua 脚本")

        script_md5 = md5(selected_script.encode("utf-8")).hexdigest()
        ext_root = PurePosixPath("/storage/emulated/0")
        has_ext = await self.command("shell", f"if [ -d {shlex.quote(str(ext_root))} ]; then echo yes; fi") == "yes"
        base_dir = (ext_root / "Android/data" / pkg / "files") if has_ext else (app_dir / "files")
        return selected_script, script_md5, base_dir / script_md5 / safe_name

    async def read_script_config(
        self, config_filename: str, *, executor_package: str = EXECUTOR,
    ) -> dict:
        selected_script, script_md5, target = await self.resolve_executor_script_config_target(
            config_filename, executor_package=executor_package,
        )
        if not await self.exists(target):
            return {
                "ok": True,
                "exists": False,
                "selected_script": selected_script,
                "script_md5": script_md5,
                "config_path": str(target),
                "raw_text": "",
            }
        size = int(await self.shell("stat", "-c", "%s", target))
        if size > 4 * 1024 * 1024:
            raise ArtifactError("script_config_too_large", "客机脚本配置文件超出读取限额")
        raw_text = await self.shell("cat", target)
        return {
            "ok": True,
            "exists": True,
            "selected_script": selected_script,
            "script_md5": script_md5,
            "config_path": str(target),
            "raw_text": raw_text,
        }

    async def write_script_config(
        self,
        config_filename: str,
        dat_bytes: bytes,
        *,
        expected_sha256: str,
        executor_package: str = EXECUTOR,
        restart_script: bool = False,
    ) -> dict:
        pkg = str(executor_package or EXECUTOR).strip() or EXECUTOR
        selected_script, script_md5, target = await self.resolve_executor_script_config_target(
            config_filename, executor_package=pkg,
        )
        await self.shell("mkdir", "-p", target.parent)
        stage = target.parent / f".ldplayer2-cfg-{uuid4().hex}.tmp"
        with NamedTemporaryFile(suffix=".dat", delete=False) as temp_file:
            local_path = Path(temp_file.name)
            temp_file.write(dat_bytes)
        try:
            await self.command("push", str(local_path), str(stage), timeout=25)
            stage_hash = (await self.shell("sha256sum", stage)).split()
            if not stage_hash or stage_hash[0] != expected_sha256:
                raise ArtifactError("script_config_verify_failed", "脚本配置暂存文件 SHA-256 校验失败")
            await self.shell("mv", "-f", stage, target)
            final_hash = (await self.shell("sha256sum", target)).split()
            if not final_hash or final_hash[0] != expected_sha256:
                raise ArtifactError("script_config_verify_failed", "脚本配置落盘 SHA-256 读回复核失败")
        except CommandExecutionError as error:
            raise ArtifactError("script_config_write_failed", f"写入客机脚本配置失败：{error}") from error
        finally:
            local_path.unlink(missing_ok=True)
            try:
                await self.shell("rm", "-f", stage)
            except (CommandExecutionError, OSError, TimeoutError):
                pass

        restarted = False
        if restart_script:
            service = f"{pkg}/com.xxexecutor.engine.EngineForegroundService"
            await self.shell("am", "startservice", "-n", service, "-a", "com.xxexecutor.engine.STOP_KEEP_ARMED")
            await asyncio.sleep(0.6)
            await self.shell(
                "am", "startservice", "-n", service,
                "-a", "com.xxexecutor.engine.RUN_SELECTED", "--ez", "auto_confirm_ui", "true",
            )
            restarted = True

        return {
            "ok": True,
            "selected_script": selected_script,
            "script_md5": script_md5,
            "config_path": str(target),
            "sha256": expected_sha256,
            "size_bytes": len(dat_bytes),
            "restarted_script": restarted,
        }
