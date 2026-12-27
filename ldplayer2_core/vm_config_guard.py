"""Protect LDPlayer instance configuration with an install-local identity and baseline."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
from typing import Any
from xml.etree.ElementTree import ParseError

from .config_recovery import atomic_write_bytes, serialize_json
from .disk_maintenance import unlinked, vm_uuid
from .logger import log


WINDOW_GEOMETRY_KEYS = frozenset({
    "basicSettings.left", "basicSettings.top", "basicSettings.width", "basicSettings.height",
    "basicSettings.realWidth", "basicSettings.realHeigh",
})
CONFIG_GUARD_PRELAUNCH_ERROR_CODES = frozenset({
    "config_guard_unmanaged", "config_guard_circuit_open", "config_guard_restore_failed",
})
CONFIG_GUARD_ALERT_ACTIONS = frozenset({"config_guard_restore_failed", "config_guard_circuit_open"})
CONFIG_GUARD_ACTIONS = CONFIG_GUARD_ALERT_ACTIONS | {"config_guard_restored", "config_guard_blocked_unmanaged"}
CONFIG_GUARD_COUNTS = ("total", "enrolled", "unmanaged", "healthy", "drifted", "corrupt", "missing",
                       "vm_uuid_mismatch", "circuit_open", "baseline_invalid")
EDITABLE_VM_CONFIG_KEYS: dict[str, str] = {
    "player_name": "statusSettings.playerName",
    "cpu_count": "advancedSettings.cpuCount",
    "memory_size": "advancedSettings.memorySize",
    "resolution": "advancedSettings.resolution",
    "resolution_dpi": "advancedSettings.resolutionDpi",
    "root_mode": "basicSettings.rootMode",
    "force_landscape": "basicSettings.isForceLandscape",
    "auto_rotate": "basicSettings.autoRotate",
    "lock_window": "basicSettings.lockWindow",
    "adb_debug": "basicSettings.adbDebug",
}
_PLAYER_NAME_BAD_RE = re.compile(r'[\x00-\x1f\x7f"\\<>|*?/:]')


def normalize_vm_config_patch(patch: Any) -> dict[str, Any]:
    if not isinstance(patch, dict) or not patch:
        raise ValueError("config_patch 必须为非空对象")
    unknown = sorted(set(patch) - set(EDITABLE_VM_CONFIG_KEYS))
    if unknown:
        raise ValueError(f"不支持修改的配置项：{', '.join(unknown)}")

    def bounded_int(value: Any, minimum: int, maximum: int, name: str) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{name} 必须为 {minimum}–{maximum} 的整数")
        return value

    normalized: dict[str, Any] = {}
    for field, value in patch.items():
        if field == "player_name":
            if not isinstance(value, str):
                raise ValueError("player_name 必须为字符串")
            cleaned = value.strip()
            if not cleaned or len(cleaned) > 60:
                raise ValueError("player_name 必须为 1–60 个非空字符")
            if _PLAYER_NAME_BAD_RE.search(cleaned):
                raise ValueError("player_name 不能包含非法字符或控制字符")
            normalized[field] = cleaned
        elif field == "cpu_count":
            normalized[field] = bounded_int(value, 1, 16, "cpu_count")
        elif field == "memory_size":
            normalized[field] = bounded_int(value, 512, 16384, "memory_size")
        elif field == "resolution":
            if not isinstance(value, dict) or set(value.keys()) != {"width", "height"}:
                raise ValueError("resolution 必须为包含 width 和 height 的对象")
            normalized[field] = {
                "width": bounded_int(value.get("width"), 320, 3840, "resolution.width"),
                "height": bounded_int(value.get("height"), 320, 3840, "resolution.height"),
            }
        elif field == "resolution_dpi":
            normalized[field] = bounded_int(value, 120, 640, "resolution_dpi")
        elif field in ("root_mode", "force_landscape", "auto_rotate", "lock_window"):
            if type(value) is not bool:
                raise ValueError(f"{field} 必须为布尔值")
            normalized[field] = value
        elif field == "adb_debug":
            if type(value) is not int or value not in (1, 2):
                raise ValueError("adb_debug 仅允许 1（本地连接）或 2（远程连接）")
            normalized[field] = value
    if not normalized:
        raise ValueError("至少需要提供一项有效配置修改")
    return normalized


def extract_editable_vm_config(raw: dict[str, Any]) -> dict[str, Any]:
    resolution = raw["advancedSettings.resolution"]
    auto_rotate = raw.get("basicSettings.autoRotate")
    lock_window = raw.get("basicSettings.lockWindow")
    return {
        "player_name": raw["statusSettings.playerName"],
        "cpu_count": raw["advancedSettings.cpuCount"],
        "memory_size": raw["advancedSettings.memorySize"],
        "resolution": {"width": resolution["width"], "height": resolution["height"]},
        "resolution_dpi": raw["advancedSettings.resolutionDpi"],
        "root_mode": raw["basicSettings.rootMode"],
        "force_landscape": raw["basicSettings.isForceLandscape"],
        "auto_rotate": auto_rotate if type(auto_rotate) is bool else None,
        "lock_window": lock_window if type(lock_window) is bool else None,
        "adb_debug": raw["basicSettings.adbDebug"],
    }


class ConfigGuardError(RuntimeError):
    def __init__(self, error_code: str, message: str, vm_touched: bool = False, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_code, self.message, self.vm_touched, self.detail = error_code, message, vm_touched, detail

    @property
    def release_launch_gate(self) -> bool:
        return not self.vm_touched


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"无效 JSON 常量：{value}")


def decode_ld_config_bytes(data: bytes) -> dict[str, Any]:
    if not data:
        raise ValueError("配置文件为空")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("gbk")
    value = json.loads(text, parse_constant=_reject_json_constant)
    if not isinstance(value, dict):
        raise ValueError("配置文件必须为 JSON 对象")
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_semantic_hash(raw_dict: dict[str, Any]) -> str:
    return sha256(_canonical({k: v for k, v in raw_dict.items() if k not in WINDOW_GEOMETRY_KEYS}).encode()).hexdigest()


def diff_vm_config(baseline: dict[str, Any], current: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    diff = []
    for key in sorted((baseline.keys() | current.keys()) - WINDOW_GEOMETRY_KEYS):
        if key not in baseline:
            change = "added"
        elif key not in current:
            change = "removed"
        elif _canonical(baseline[key]) != _canonical(current[key]):
            change = "modified"
        else:
            continue
        diff.append({"key": key, "baseline": baseline.get(key), "current": current.get(key), "change": change})
    return len(diff), diff[:50]


def validate_vm_config_health(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    def integer(value, minimum, key):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{key} 必须为不小于 {minimum} 的整数")
        return value

    def boolean(key):
        value = raw.get(key)
        if type(value) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
        return value

    def nonblank(key):
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 必须为非空字符串")
        return value.strip()

    cpu = integer(raw.get("advancedSettings.cpuCount"), 1, "advancedSettings.cpuCount")
    memory = integer(raw.get("advancedSettings.memorySize"), 512, "advancedSettings.memorySize")
    resolution = raw.get("advancedSettings.resolution")
    if not isinstance(resolution, dict):
        raise ValueError("advancedSettings.resolution 必须为对象")
    width = integer(resolution.get("width"), 320, "advancedSettings.resolution.width")
    height = integer(resolution.get("height"), 320, "advancedSettings.resolution.height")
    dpi = integer(raw.get("advancedSettings.resolutionDpi"), 120, "advancedSettings.resolutionDpi")
    adb = integer(raw.get("basicSettings.adbDebug"), 1, "basicSettings.adbDebug")
    name = nonblank("statusSettings.playerName")
    for key in ("propertySettings.phoneIMEI", "propertySettings.phoneAndroidId", "propertySettings.macAddress"):
        nonblank(key)
    summary = {"player_name": name, "cpu_count": cpu, "memory_size": memory, "resolution": f"{width}x{height}@{dpi}",
               "adb_debug": adb, "root_mode": boolean("basicSettings.rootMode"),
               "force_landscape": boolean("basicSettings.isForceLandscape")}
    return summary, ["实例仍使用雷电默认名称"] if re.fullmatch(r"雷电模拟器(?:-\d+)?", name) else []


def serialize_ld_config(raw: dict[str, Any]) -> bytes:
    return json.dumps(raw, ensure_ascii=False, indent=4).replace("\n", "\r\n").encode()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clear_circuit(entry: dict) -> None:
    entry.update(consecutive_restores=0, circuit_open=False, circuit_opened_at=None, circuit_reason=None)


class VMConfigGuard:
    def __init__(self, data_dir: Path, install_dir: Path, *, on_event=lambda *args, **kwargs: None):
        self.data_dir, self.on_event = Path(data_dir), on_event
        self.set_install_dir(install_dir)

    def set_install_dir(self, install_dir: Path) -> None:
        self.install_dir = Path(install_dir).resolve()
        self.config_dir = self.install_dir / "vms" / "config"
        key = sha256(str(self.install_dir).casefold().encode()).hexdigest()[:24]
        self.directory = self.data_dir / "vm_config_guard" / key
        self.blobs = self.directory / "blobs"
        self.manifest_path = self.directory / "manifest.json"

    def _manifest(self) -> dict:
        try:
            raw = json.loads(self.manifest_path.read_bytes())
        except FileNotFoundError:
            return {"schema_version": 1, "install_dir": str(self.install_dir), "updated_at": None,
                    "global_config": None, "nodes": {}}
        if (not isinstance(raw, dict) or raw.get("schema_version") != 1
                or not isinstance(raw.get("nodes"), dict) or "global_config" not in raw
                or str(raw.get("install_dir", "")).casefold() != str(self.install_dir).casefold()):
            raise ValueError("黄金基线清单无效")
        return raw

    def _commit(self, manifest: dict) -> None:
        manifest["updated_at"] = _now()
        atomic_write_bytes(self.manifest_path, serialize_json(manifest))
        referenced = {row["blob_sha256"] for row in manifest["nodes"].values()}
        if manifest["global_config"]:
            referenced.add(manifest["global_config"]["blob_sha256"])
        for blob in self.blobs.glob("*.config"):
            if blob.stem not in referenced:
                try:
                    blob.chmod(stat.S_IWRITE | stat.S_IREAD)
                    blob.unlink(missing_ok=True)
                except OSError as error:
                    log.warning("配置守护清理未引用基线失败：{}", error)

    def _save_blob(self, data: bytes) -> str:
        digest = sha256(data).hexdigest()
        path = self.blobs / f"{digest}.config"
        try:
            if path.read_bytes() == data:
                return digest
        except FileNotFoundError:
            pass
        if path.exists():
            path.chmod(stat.S_IWRITE | stat.S_IREAD)
        atomic_write_bytes(path, data)
        path.chmod(stat.S_IREAD)
        return digest

    def _read_blob(self, row: dict, *, global_config: bool = False) -> tuple[bytes, dict]:
        digest = row.get("blob_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("黄金基线的原始哈希无效")
        data = (self.blobs / f"{digest}.config").read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError("黄金基线的原始哈希不符")
        raw = decode_ld_config_bytes(data)
        if global_config:
            if not raw:
                raise ValueError("全局配置基线为空对象")
        else:
            if compute_semantic_hash(raw) != row.get("semantic_hash"):
                raise ValueError("黄金基线的语义哈希不符")
            validate_vm_config_health(raw)
        return data, raw

    def _node_path(self, node_id: int) -> Path:
        return self.config_dir / f"leidian{node_id}.config"

    def _uuid(self, node_id: int) -> str | None:
        vm = self.install_dir / "vms" / f"leidian{node_id}"
        try:
            return vm_uuid(vm)
        except FileNotFoundError:
            return None
        except (OSError, ParseError, ValueError, KeyError) as error:
            raise ValueError("无法读取实例 leidian.vbox 身份") from error

    @staticmethod
    def _read_live(path: Path) -> tuple[bytes | None, dict | None, str | None]:
        try:
            data = unlinked(path).read_bytes()
        except FileNotFoundError:
            return None, None, "missing"
        try:
            return data, decode_ld_config_bytes(data), None
        except ValueError:
            return data, None, "corrupt"

    def inspect(self, node_id: int | None = None, *, running_ids: set[int] | None = None,
                known_ids: Iterable[int] = ()) -> dict:
        manifest = self._manifest()
        entries = manifest["nodes"]
        if node_id is None:
            ids = {int(key) for key in entries} | set(known_ids) | (running_ids or set())
            for path in (*self.config_dir.glob("leidian*.config"), *self.config_dir.parent.glob("leidian*")):
                if match := re.fullmatch(r"leidian(\d+)(?:\.config)?", path.name):
                    ids.add(int(match[1]))
        else:
            ids = {node_id}
        counts = dict.fromkeys(CONFIG_GUARD_COUNTS, 0)
        items = []
        for index in sorted(ids):
            entry = entries.get(str(index))
            summary, current_config, warnings, diff_count, diff = None, None, [], None, None
            current_uuid, error, data = None, None, None
            try:
                current_uuid = self._uuid(index)
                data, raw, reason = self._read_live(self._node_path(index))
                if raw is not None:
                    try:
                        summary, warnings = validate_vm_config_health(raw)
                        current_config = extract_editable_vm_config(raw)
                    except ValueError as exc:
                        reason, error = "corrupt", str(exc)
                status = reason or "unmanaged"
                if entry:
                    if entry["vm_uuid"] and not current_uuid:
                        status, error = "corrupt", "无法读取实例 leidian.vbox 身份，拒绝覆盖配置"
                    elif entry["vm_uuid"] and entry["vm_uuid"] != current_uuid:
                        status, error = "vm_uuid_mismatch", "实例已重建，需要重新纳管"
                    else:
                        try:
                            _, baseline = self._read_blob(entry)
                        except (OSError, ValueError) as exc:
                            status, error = "baseline_invalid", str(exc)
                        else:
                            if raw is not None:
                                diff_count, differences = diff_vm_config(baseline, raw)
                                diff = differences if node_id is not None else None
                                status = reason or ("drifted" if diff_count else "healthy")
            except (OSError, ValueError) as exc:
                status, error = "corrupt", str(exc)
            if entry and entry["circuit_open"] and status != "vm_uuid_mismatch":
                status = "circuit_open"
            counts["total"] += 1
            counts["enrolled"] += bool(entry)
            counts[status] += 1
            items.append({**(entry or {}), "node_id": index, "status": status, "enrolled": bool(entry),
                          "running": None if running_ids is None else index in running_ids,
                          "config_exists": data is not None,
                          "current_vm_uuid": current_uuid, "current_summary": summary,
                          "current_config": current_config,
                          "warnings": warnings, "error": error, "diff_count": diff_count, "diff": diff})
        global_entry = manifest["global_config"]
        try:
            _, raw, reason = self._read_live(self.config_dir / "leidians.config")
            global_status = "healthy" if raw else reason or "corrupt"
        except (OSError, ValueError):
            global_status = "corrupt"
        if global_entry:
            try:
                self._read_blob(global_entry, global_config=True)
                backup_valid = True
            except (OSError, ValueError):
                backup_valid = False
        else:
            backup_valid = False
        return {"items": items, "counts": counts, "global_config": {
            **(global_entry or {}), "status": global_status, "has_backup": global_entry is not None,
            "backup_valid": backup_valid,
        }}

    def enroll(self, node_ids: Iterable[int], *, adopt: bool = False) -> list[dict]:
        manifest = self._manifest()
        results, changed = [], False
        for node_id in node_ids:
            key = str(node_id)
            previous = manifest["nodes"].get(key)
            try:
                data = unlinked(self._node_path(node_id)).read_bytes()
                raw = decode_ld_config_bytes(data)
                summary, warnings = validate_vm_config_health(raw)
                current_uuid = self._uuid(node_id)
                if previous and not adopt and (not previous["vm_uuid"] or previous["vm_uuid"] == current_uuid):
                    raise ValueError("实例已纳管，接纳现场配置请使用 adopt")
                now = _now()
                entry = {
                    "node_id": node_id, "blob_sha256": self._save_blob(data),
                    "semantic_hash": compute_semantic_hash(raw), "vm_uuid": current_uuid,
                    "enrolled_at": previous["enrolled_at"] if previous and previous["vm_uuid"] == current_uuid else now,
                    "updated_at": now, "summary": summary,
                    "restore_count": previous["restore_count"] if previous else 0,
                    "last_restore_at": previous["last_restore_at"] if previous else None,
                    "last_restore_reason": previous["last_restore_reason"] if previous else None,
                }
                _clear_circuit(entry)
                manifest["nodes"][key] = entry
                changed = True
                results.append({"node_id": node_id, "ok": True, "warnings": warnings})
            except (OSError, ValueError) as error:
                results.append({"node_id": node_id, "ok": False, "error": str(error)})
        if changed:
            try:
                data, raw, _ = self._read_live(self.config_dir / "leidians.config")
            except (OSError, ValueError) as error:
                log.warning("配置守护无法读取全局配置备份源：{}", error)
            else:
                if raw:
                    manifest["global_config"] = {"blob_sha256": self._save_blob(data), "updated_at": _now()}
            self._commit(manifest)
        return results

    def unenroll(self, node_ids: Iterable[int]) -> list[dict]:
        manifest = self._manifest()
        results = []
        for node_id in node_ids:
            manifest["nodes"].pop(str(node_id), None)
            results.append({"node_id": node_id, "ok": True})
        self._commit(manifest)
        return results

    def reset_circuit(self, node_ids: Iterable[int]) -> list[dict]:
        manifest = self._manifest()
        results = []
        for node_id in node_ids:
            entry = manifest["nodes"].get(str(node_id))
            if entry is None:
                results.append({"node_id": node_id, "ok": False, "error": "实例未纳管"})
                continue
            _clear_circuit(entry)
            results.append({"node_id": node_id, "ok": True})
        if any(row["ok"] for row in results):
            self._commit(manifest)
        return results

    def update_baseline_key(self, node_id: int, key: str, value: Any) -> None:
        try:
            manifest, entry = self._checked_entry(node_id)
            _, raw = self._read_blob(entry)
            raw[key] = value
            summary, _ = validate_vm_config_health(raw)
            entry.update(blob_sha256=self._save_blob(serialize_ld_config(raw)), semantic_hash=compute_semantic_hash(raw),
                         summary=summary, updated_at=_now())
            self._commit(manifest)
        except (OSError, ValueError) as error:
            raise self.report_restore_failure(node_id, "更新黄金基线失败", after_stop=False) from error

    def update_node_config(self, node_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_vm_config_patch(patch)
        manifest = self._manifest()
        entry = manifest["nodes"].get(str(node_id))
        path = unlinked(self._node_path(node_id))
        data, raw, reason = self._read_live(path)
        if reason == "missing" or data is None:
            raise ValueError("实例配置文件不存在，无法修改")
        if reason == "corrupt" or raw is None:
            raise ValueError("实例配置文件损坏，请先恢复或修复后再修改")
        current_summary, current_warnings = validate_vm_config_health(raw)
        if entry is not None:
            if entry["vm_uuid"]:
                current_uuid = self._uuid(node_id)
                if current_uuid is None:
                    raise ValueError("无法读取实例 leidian.vbox 身份，拒绝修改配置")
                if current_uuid != entry["vm_uuid"]:
                    raise ValueError("实例已重建，请先重新纳管后再修改")
            if entry.get("circuit_open"):
                raise ValueError("实例配置守护已熔断，请先恢复或接纳基线后再修改")
            try:
                self._read_blob(entry)
            except (OSError, ValueError) as exc:
                raise ValueError(f"黄金基线无效，请先接纳新基线后再修改：{exc}") from exc
            if compute_semantic_hash(raw) != entry["semantic_hash"]:
                raise ValueError("实例配置已漂移，请先接纳或恢复基线后再修改")

        updated_raw = dict(raw)
        changed_keys: list[str] = []
        for field, value in normalized.items():
            config_key = EDITABLE_VM_CONFIG_KEYS[field]
            next_value = dict(value) if isinstance(value, dict) else value
            if config_key not in raw or _canonical(raw[config_key]) != _canonical(next_value):
                updated_raw[config_key] = next_value
                changed_keys.append(config_key)
        if not changed_keys:
            return {"node_id": node_id, "ok": True, "changed_keys": [],
                    "summary": current_summary, "warnings": current_warnings}

        summary, warnings = validate_vm_config_health(updated_raw)
        new_bytes = serialize_ld_config(updated_raw)
        new_semantic_hash = compute_semantic_hash(updated_raw)

        if entry is not None:
            new_blob_sha = self._save_blob(new_bytes)
            atomic_write_bytes(path, new_bytes)
            try:
                if compute_semantic_hash(decode_ld_config_bytes(path.read_bytes())) != new_semantic_hash:
                    raise ValueError("写入后的配置语义哈希校验失败")
                entry.update(
                    blob_sha256=new_blob_sha,
                    semantic_hash=new_semantic_hash,
                    summary=summary,
                    updated_at=_now(),
                )
                _clear_circuit(entry)
                self._commit(manifest)
            except BaseException:
                try:
                    atomic_write_bytes(path, data)
                except OSError as rollback_error:
                    log.warning("配置守护回滚实例 {} 现场配置失败：{}", node_id, rollback_error)
                raise
        else:
            atomic_write_bytes(path, new_bytes)
            if compute_semantic_hash(decode_ld_config_bytes(path.read_bytes())) != new_semantic_hash:
                try:
                    atomic_write_bytes(path, data)
                except OSError as rollback_error:
                    log.warning("配置守护回滚实例 {} 现场配置失败：{}", node_id, rollback_error)
                raise ValueError("写入后的配置语义哈希校验失败")

        return {"node_id": node_id, "ok": True, "changed_keys": changed_keys,
                "summary": summary, "warnings": warnings}

    def report_restore_failure(self, node_id: int, message: str, *, after_stop: bool, detail=None) -> ConfigGuardError:
        self.on_event("config_guard_restore_failed", node_id=node_id, severity="critical", message=message,
                      detail=detail)
        code = "config_guard_restore_failed_after_stop" if after_stop else "config_guard_restore_failed"
        return ConfigGuardError(code, message, vm_touched=after_stop, detail=detail)

    def _checked_entry(self, node_id: int, *, after_stop: bool = False, check_circuit: bool = True):
        try:
            manifest = self._manifest()
            entry = manifest["nodes"].get(str(node_id))
        except (OSError, ValueError) as error:
            raise self.report_restore_failure(node_id, "无法读取黄金基线清单", after_stop=after_stop) from error
        reason = None
        if entry is None:
            reason, message = "unmanaged", f"实例 {node_id} 未纳管，请先纳管"
        elif entry["vm_uuid"]:
            try:
                identity = self._uuid(node_id)
            except ValueError:
                identity = None
            if identity is None:
                raise self.report_restore_failure(node_id, "无法读取实例 leidian.vbox 身份，拒绝覆盖配置",
                                                  after_stop=after_stop)
            if identity != entry["vm_uuid"]:
                reason, message = "vm_uuid_mismatch", f"实例 {node_id} 已重建，请重新纳管"
        if reason:
            detail = {"reason": reason}
            self.on_event("config_guard_blocked_unmanaged", node_id=node_id, severity="warning", message=message,
                          detail=detail)
            code = "config_guard_restore_failed_after_stop" if after_stop else "config_guard_unmanaged"
            raise ConfigGuardError(code, message, vm_touched=after_stop, detail=detail)
        if check_circuit and entry["circuit_open"]:
            raise ConfigGuardError("config_guard_circuit_open", f"实例 {node_id} 配置守护已熔断",
                                   vm_touched=after_stop)
        return manifest, entry

    def precheck_enrolled(self, node_id: int) -> None:
        self._checked_entry(node_id)

    def _archive(self, node_id: int, data: bytes, reason: str) -> None:
        archive = self.directory / "corrupt_archive"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        atomic_write_bytes(archive / f"leidian{node_id}.{timestamp}.{reason}.config", data)
        for old in sorted(archive.glob(f"leidian{node_id}.*.config"), reverse=True)[5:]:
            old.unlink(missing_ok=True)

    def _restore_node(self, node_id, path, manifest, entry, data, current, reason, *, automatic):
        baseline_data, baseline = self._read_blob(entry)
        if data is not None:
            self._archive(node_id, data, reason)
        atomic_write_bytes(path, baseline_data)
        if compute_semantic_hash(decode_ld_config_bytes(path.read_bytes())) != entry["semantic_hash"]:
            raise ValueError("恢复后的语义哈希不符")
        entry["restore_count"] += 1
        if automatic:
            entry["consecutive_restores"] += 1
        else:
            _clear_circuit(entry)
        entry.update(last_restore_at=_now(), last_restore_reason=reason)
        self._commit(manifest)
        _, diff = diff_vm_config(baseline, current) if current is not None else (0, [])
        self.on_event("config_guard_restored", node_id=node_id, severity="warning",
                      message=f"已恢复实例 {node_id} 的配置",
                      detail={"reason": reason, "changed_keys": [item["key"] for item in diff]})

    def restore(self, node_id: int) -> None:
        manifest, entry = self._checked_entry(node_id, check_circuit=False)
        try:
            path = unlinked(self._node_path(node_id))
            data, current, _ = self._read_live(path)
            self._restore_node(node_id, path, manifest, entry, data, current, "manual", automatic=False)
        except (OSError, ValueError) as error:
            raise self.report_restore_failure(node_id, f"实例 {node_id} 手动恢复配置失败：{error}",
                                              after_stop=False) from error

    def ensure_ready_for_launch(self, node_id: int, *, is_node_running: bool, host_idle: bool,
                                after_stop: bool = False) -> None:
        manifest, entry = self._checked_entry(node_id, after_stop=after_stop)
        try:
            path = unlinked(self._node_path(node_id))
            data, current, reason = self._read_live(path)
            if current is not None and compute_semantic_hash(current) == entry["semantic_hash"]:
                if entry["consecutive_restores"]:
                    entry["consecutive_restores"] = 0
                    self._commit(manifest)
            else:
                reason = reason or "semantic_drift"
                if entry["consecutive_restores"] >= 2:
                    entry.update(circuit_open=True, circuit_opened_at=_now(), circuit_reason=reason)
                    self._commit(manifest)
                    message = f"实例 {node_id} 连续两次恢复后再次损坏，配置守护已熔断"
                    self.on_event("config_guard_circuit_open", node_id=node_id, severity="critical", message=message,
                                  detail={"reason": reason})
                    raise ConfigGuardError("config_guard_circuit_open", message, vm_touched=after_stop)
                if is_node_running:
                    raise ValueError("实例仍在运行，拒绝覆盖配置")
                self._restore_node(node_id, path, manifest, entry, data, current, reason, automatic=True)
            global_entry = manifest["global_config"]
            if global_entry:
                global_path = self.config_dir / "leidians.config"
                _, raw, _ = self._read_live(global_path)
                if not raw:
                    if not host_idle:
                        raise ValueError("全局 leidians.config 损坏，宿主机仍有运行中的实例，拒绝覆盖")
                    backup, _ = self._read_blob(global_entry, global_config=True)
                    atomic_write_bytes(global_path, backup)
                    self.on_event("config_guard_restored", node_id=node_id, severity="warning",
                                  message="宿主机空闲，已恢复全局 leidians.config",
                                  detail={"reason": "global_config_corrupt", "changed_keys": []})
        except (OSError, ValueError) as error:
            # JSON exceptions report positions, but not the original file contents.
            raise self.report_restore_failure(node_id, f"实例 {node_id} 配置守护失败：{error}",
                                              after_stop=after_stop) from error
