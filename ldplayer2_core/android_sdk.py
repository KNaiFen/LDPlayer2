"""Read APK metadata and verify signatures using the host Android SDK."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import xml.etree.ElementTree as ET

from .utils import CommandExecutionError, async_run_cmd, async_run_exec


PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


class ArtifactError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code, self.status = code, status

    @property
    def detail(self):
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class AndroidSDK:
    analyzer: Path | None
    signer: Path | None

    @classmethod
    def discover(cls):
        roots = [Path(os.environ[name]) for name in
                 ("LDPLAYER2_ANDROID_SDK_ROOT", "ANDROID_SDK_ROOT", "ANDROID_HOME") if os.environ.get(name)]
        if os.environ.get("LOCALAPPDATA"):
            roots.append(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
        roots.extend((Path.home() / "Android" / "Sdk", Path.home() / "Library" / "Android" / "sdk"))
        directories = [directory for root in roots for directory in (
            root / "cmdline-tools" / "latest" / "bin",
            *(entry / "bin" for entry in sorted((root / "cmdline-tools").glob("*"), reverse=True)),
            *sorted((root / "build-tools").glob("*"),
                    key=lambda path: tuple(map(int, re.findall(r"\d+", path.name))), reverse=True),
            root / "tools" / "bin", root)]

        java_home = os.environ.get("JAVA_HOME")
        windows_java = (java_home and (Path(java_home) / "bin/java.exe").is_file()) or shutil.which("java.exe")

        def locatable(candidate):
            return candidate.is_file() and (candidate.suffix.lower() != ".bat" or windows_java)

        def locate(name):
            for directory in directories:
                for suffix in ((".exe", ".bat") if os.name == "nt" else ("",)):
                    candidate = directory / (name + suffix)
                    if locatable(candidate):
                        return candidate.resolve()
            candidate = shutil.which(name)
            return Path(candidate).resolve() if candidate and locatable(Path(candidate)) else None

        return cls(locate("apkanalyzer") or locate("aapt2") or locate("aapt"), locate("apksigner"))

    @property
    def status(self):
        missing = [name for name, path in (("apkanalyzer/aapt2/aapt", self.analyzer), ("apksigner", self.signer))
                   if path is None]
        return {"available": not missing, "missing": missing}

    def require(self):
        if missing := self.status["missing"]:
            raise ArtifactError("apk_tools_missing", "缺少 Android SDK 工具：" + "、".join(missing), 503)

    @staticmethod
    async def _run(tool, *args):
        argv = [str(tool), *map(str, args)]
        if os.name == "nt" and tool.suffix.lower() == ".bat":
            if any(re.search(r'["%!\x00-\x1f]', arg) for arg in argv):
                raise ValueError("Android SDK 工具路径含 Windows 批处理不支持的字符")
            return await async_run_cmd(" ".join(f'"{arg}"' for arg in argv), timeout=30,
                                       enforce_kill_on_close_job=True)
        return await async_run_exec(argv, timeout=30, log_output=False, enforce_kill_on_close_job=True)

    async def metadata(self, apk):
        self.require()
        try:
            if self.analyzer.stem.lower() == "apkanalyzer":
                manifest = ET.fromstring(await self._run(self.analyzer, "manifest", "print", apk))
                android = "{http://schemas.android.com/apk/res/android}"
                attr = lambda node, key: node.get(android + key)
                package = manifest.attrib["package"]
                version = attr(manifest, "versionCode")
                name = attr(manifest, "versionName") or ""
                sdk = manifest.find("uses-sdk")
                minimum = (attr(sdk, "minSdkVersion") or "1") if sdk is not None else "1"
                permissions = {attr(node, "name") for node in manifest if node.tag.startswith("uses-permission")}
            else:
                out = await self._run(self.analyzer, "dump", "badging", apk)
                package, version, name = re.search(
                    r"(?m)^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", out).groups()
                sdk = re.search(r"(?m)^sdkVersion:'([^']+)'", out)
                minimum = sdk[1] if sdk else "1"
                permissions = set(re.findall(r"(?m)^uses-permission(?:-sdk-\d+)?: name='([^']+)'", out))
            if not PACKAGE_NAME.fullmatch(package) or int(version) < 0 or int(minimum) < 1:
                raise ValueError("APK package, version or SDK")
            return {"package_name": package, "version_code": int(version), "version_name": name,
                    "min_sdk": int(minimum), "requested_permissions": sorted(permissions - {None})}
        except FileNotFoundError as error:
            raise ArtifactError("apk_tools_missing", "无法启动 Android SDK 清单工具", 503) from error
        except (CommandExecutionError, OSError, ValueError, TypeError, KeyError, AttributeError, ET.ParseError) as error:
            raise ArtifactError("apk_unreadable", "Android SDK 无法读取 APK 清单") from error

    async def verify(self, apk, api):
        if self.signer is None:
            raise ArtifactError("apk_tools_missing", "缺少 Android SDK 工具：apksigner", 503)
        try:
            output = await self._run(self.signer, "verify", "--print-certs", "--min-sdk-version", api,
                                     "--max-sdk-version", api, apk)
        except FileNotFoundError as error:
            raise ArtifactError("apk_tools_missing", "无法启动 Android SDK 工具：apksigner", 503) from error
        except CommandExecutionError as error:
            code = "apk_unreadable" if error.signed_return_code is None else "apk_signature_invalid_for_api"
            raise ArtifactError(code, f"Android SDK 无法确认 APK 在 API {api} 的签名") from error
        digests = sorted(set(re.findall(r"(?im)^signer #\d+ certificate sha-256 digest: ([0-9a-f]{64})\s*$",
                                        output.lower())))
        if not digests:
            raise ArtifactError("apk_signature_invalid_for_api", f"API {api} 验签没有返回签名证书")
        return ",".join(digests)
