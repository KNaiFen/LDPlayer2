"""Controlled template VM cloning with unique device identity refresh and Vulkan-safe rollback."""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import secrets
import shutil
from typing import Any, Callable

from .config_recovery import atomic_write_bytes
from .cpu_affinity import is_non_idle
from .disk_maintenance import unlinked, vm_uuid
from .ld5_headless import ensure_instance_vbox_initialized
from .ld5_runtime import LD5Runtime, call_fresh_list2
from .logger import log
from .ops_kit import FLEET
from .utils import CommandExecutionError, CommandTimeoutError, async_run_exec
from .vm_config_guard import (
    VMConfigGuard,
    decode_ld_config_bytes,
    serialize_ld_config,
    validate_vm_config_health,
)

_INSTANCE_NAME_BAD_RE = re.compile(r'[\x00-\x1f\x7f"\\<>|*?/:]')
_ID_PLACEHOLDER_RE = re.compile(r"\{id(?::0([1-9]))?\}", re.IGNORECASE)
_MIN_FREE_RESERVE_BYTES = 2 * 1024**3


def render_clone_id_placeholders(template: str | None, node_id: int) -> str:
    raw = str(template or "")
    if not raw:
        return ""
    digits = str(int(node_id))

    def _replace(match: re.Match[str]) -> str:
        pad = int(match.group(1)) if match.group(1) else 0
        return digits.zfill(pad) if pad > 0 else digits

    return _ID_PLACEHOLDER_RE.sub(_replace, raw)


def _initial_copy_name(raw_name: str | None, fallback: str) -> str:
    stripped = _ID_PLACEHOLDER_RE.sub("", str(raw_name or "")).strip()
    return sanitize_instance_name(stripped, fallback)


def sanitize_instance_name(name: str | None, fallback: str) -> str:
    cleaned = _INSTANCE_NAME_BAD_RE.sub("_", str(name or "")).strip()
    if not cleaned:
        cleaned = fallback
    return cleaned[:60]


def _luhn_check_digit(prefix14: str) -> str:
    total = 0
    for idx, ch in enumerate(prefix14):
        digit = int(ch)
        if idx % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return str((10 - (total % 10)) % 10)


def generate_random_imei() -> str:
    # 86-prefixed 15-digit Luhn-valid IMEI matching standard LDPlayer virtual devices.
    body = "86" + "".join(str(secrets.randbelow(10)) for _ in range(12))
    return body + _luhn_check_digit(body)


def generate_random_android_id() -> str:
    return secrets.token_hex(8)


def generate_random_mac() -> str:
    # Locally administered unicast MAC in LDPlayer's native 12-char uppercase hex format (no colons).
    first = (secrets.randbits(8) | 0x02) & 0xFE
    rest = [secrets.randbits(8) for _ in range(5)]
    return "".join(f"{octet:02X}" for octet in (first, *rest))


def _normalize_mac(value: str) -> str:
    return re.sub(r"[:\-]", "", value.strip()).upper()


def _collect_existing_identities(config_dir: Path, *, exclude_node_id: int) -> tuple[set[str], set[str], set[str]]:
    imeis: set[str] = set()
    android_ids: set[str] = set()
    macs: set[str] = set()
    for path in config_dir.glob("leidian*.config"):
        match = re.fullmatch(r"leidian(\d+)\.config", path.name)
        if not match or int(match[1]) == exclude_node_id:
            continue
        try:
            raw = decode_ld_config_bytes(unlinked(path).read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(v := raw.get("propertySettings.phoneIMEI"), str) and v.strip():
            imeis.add(v.strip())
        if isinstance(v := raw.get("propertySettings.phoneAndroidId"), str) and v.strip():
            android_ids.add(v.strip().lower())
        if isinstance(v := raw.get("propertySettings.macAddress"), str) and v.strip():
            macs.add(_normalize_mac(v))
    return imeis, android_ids, macs


def ensure_cloned_instance_identity_and_name(
    install_dir: Path,
    node_id: int,
    template_node_id: int,
    player_name: str,
) -> dict[str, Any]:
    config_dir = Path(install_dir).resolve() / "vms" / "config"
    target_path = unlinked(config_dir / f"leidian{node_id}.config")
    raw = decode_ld_config_bytes(target_path.read_bytes())
    existing_imeis, existing_android_ids, existing_macs = _collect_existing_identities(
        config_dir, exclude_node_id=node_id,
    )
    # Also ensure template identity is included even if its file name differs.
    template_path = config_dir / f"leidian{template_node_id}.config"
    if template_path.is_file():
        try:
            tpl_raw = decode_ld_config_bytes(unlinked(template_path).read_bytes())
            for key, bucket, norm in (
                ("propertySettings.phoneIMEI", existing_imeis, lambda s: s.strip()),
                ("propertySettings.phoneAndroidId", existing_android_ids, lambda s: s.strip().lower()),
                ("propertySettings.macAddress", existing_macs, _normalize_mac),
            ):
                val = tpl_raw.get(key)
                if isinstance(val, str) and val.strip():
                    bucket.add(norm(val))
        except (OSError, ValueError):
            pass

    changed = False
    refreshed_fields: list[str] = []

    if raw.get("statusSettings.playerName") != player_name:
        raw["statusSettings.playerName"] = player_name
        changed = True

    cur_imei = str(raw.get("propertySettings.phoneIMEI") or "").strip()
    if not cur_imei or cur_imei in existing_imeis:
        candidate = generate_random_imei()
        while candidate in existing_imeis:
            candidate = generate_random_imei()
        raw["propertySettings.phoneIMEI"] = candidate
        refreshed_fields.append("imei")
        changed = True

    cur_aid = str(raw.get("propertySettings.phoneAndroidId") or "").strip()
    if not cur_aid or cur_aid.lower() in existing_android_ids:
        candidate = generate_random_android_id()
        while candidate.lower() in existing_android_ids:
            candidate = generate_random_android_id()
        raw["propertySettings.phoneAndroidId"] = candidate
        refreshed_fields.append("android_id")
        changed = True

    cur_mac = str(raw.get("propertySettings.macAddress") or "").strip()
    if not cur_mac or _normalize_mac(cur_mac) in existing_macs:
        candidate = generate_random_mac()
        while _normalize_mac(candidate) in existing_macs:
            candidate = generate_random_mac()
        raw["propertySettings.macAddress"] = candidate
        refreshed_fields.append("mac")
        changed = True

    summary, _ = validate_vm_config_health(raw)
    if changed:
        atomic_write_bytes(target_path, serialize_ld_config(raw))
    return {"summary": summary, "refreshed_fields": refreshed_fields}


def _estimate_template_disk_bytes(install_dir: Path, template_node_id: int) -> int:
    vm_dir = Path(install_dir).resolve() / "vms" / f"leidian{template_node_id}"
    total = 0
    for name in ("data.vmdk", "sdcard.vmdk"):
        path = vm_dir / name
        try:
            total += unlinked(path).stat().st_size
        except FileNotFoundError:
            continue
    return total


async def clone_instances_from_template(
    runtime: Any,
    *,
    template_node_id: int,
    nodes_spec: list[dict[str, Any]],
    config_guard: VMConfigGuard | None = None,
    auto_enroll_config_guard: bool = True,
    cancelled: Callable[[], bool] = lambda: False,
    run: Callable[..., Any] = async_run_exec,
) -> dict[str, Any]:
    if not nodes_spec:
        return {"ok": False, "error": "克隆节点列表为空"}

    async with runtime.launch_lock:
        sample = await call_fresh_list2(runtime)
        if any(is_non_idle(row) for row in sample.values()) or await runtime.unknown_vms(sample=sample):
            return {"ok": False, "error": "宿主机仍有运行中或归属不明的实例，请先全部停机后再克隆"}
        if template_node_id not in sample:
            return {"ok": False, "error": f"模板机 {template_node_id} 不存在于 ldconsole list2 中"}

        kit = runtime.kit()
        install_dir = Path(kit.install).resolve()
        template_vm_dir = install_dir / "vms" / f"leidian{template_node_id}"
        template_cfg_path = install_dir / "vms" / "config" / f"leidian{template_node_id}.config"
        if not (template_vm_dir / "data.vmdk").is_file() or not template_cfg_path.is_file():
            return {"ok": False, "error": f"模板机 {template_node_id} 缺少 data.vmdk 或配置文件"}
        try:
            validate_vm_config_health(decode_ld_config_bytes(unlinked(template_cfg_path).read_bytes()))
        except (OSError, ValueError) as error:
            return {"ok": False, "error": f"模板机 {template_node_id} 配置健康检查未通过：{error}"}

        # Check free disk headroom before cloning.
        per_clone_bytes = _estimate_template_disk_bytes(install_dir, template_node_id)
        required_bytes = per_clone_bytes * len(nodes_spec) + _MIN_FREE_RESERVE_BYTES
        free_bytes = shutil.disk_usage(install_dir).free
        if free_bytes < required_bytes:
            need_gib = required_bytes / (1024**3)
            free_gib = free_bytes / (1024**3)
            return {
                "ok": False,
                "error": f"磁盘剩余空间不足（可用 {free_gib:.1f} GiB，预计至少需要 {need_gib:.1f} GiB）",
            }

        ops = runtime.ops()
        rolled_back_vulkan = False
        vulkan_restored: bool | None = None
        if ops.performance_mode.enabled and kit.root is not None:
            status = await kit.status(checked=True)
            if status.get("verified_runtime_mode") == "vulkan":
                await runtime.wait_idle_service(kit)
                try:
                    rolled = await kit.invoke(FLEET, "StopAndRollback", checked=True)
                except Exception as error:
                    runtime._verified_vulkan = None
                    return {"ok": False, "recovery_required": True, "error": f"暂退隔离 Vulkan 服务异常：{error}"}
                if not rolled.get("ok"):
                    runtime._verified_vulkan = None
                    return {"ok": False, "recovery_required": True, "error": rolled.get("error") or "无法暂退隔离 Vulkan 服务"}
                rolled_back_vulkan = True
                runtime._verified_vulkan = None

        created: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        recovery_required = False
        restore_error: str | None = None

        try:
            for idx, spec in enumerate(nodes_spec):
                if cancelled():
                    break
                fallback_name = f"LDNode_{idx + 1}"
                raw_name = spec.get("name")
                raw_node_name = spec.get("node_name")
                initial_name = _initial_copy_name(raw_name, fallback_name)
                player_name = initial_name
                try:
                    before = set((await call_fresh_list2(runtime)).keys())
                    copy_error: CommandExecutionError | None = None
                    try:
                        await run(
                            runtime.console("copy", "--name", initial_name, "--from", str(template_node_id)),
                            timeout=180,
                            log_output=False,
                        )
                    except CommandTimeoutError:
                        raise
                    except CommandExecutionError as err:
                        # LDPlayer 4/5 ldconsole copy exits with the newly allocated VM index as its return code.
                        copy_error = err
                    after = set((await call_fresh_list2(runtime)).keys())
                    diff = sorted(after - before)
                    if copy_error is not None and not (
                        len(diff) == 1
                        and copy_error.signed_return_code is not None
                        and copy_error.signed_return_code == diff[0]
                    ):
                        raise copy_error
                    if len(diff) != 1:
                        raise ValueError(f"克隆后无法唯一识别新实例编号（新增集合：{diff}）")
                    new_node_id = int(diff[0])
                    player_name = sanitize_instance_name(
                        render_clone_id_placeholders(raw_name, new_node_id),
                        fallback_name,
                    )
                    resolved_node_name = (
                        render_clone_id_placeholders(raw_node_name, new_node_id).strip()[:60]
                        if isinstance(raw_node_name, str) and raw_node_name.strip()
                        else ""
                    )
                    try:
                        await run(
                            runtime.console(
                                "modify", "--index", str(new_node_id),
                                "--imei", "auto", "--androidid", "auto", "--mac", "auto",
                            ),
                            timeout=30,
                            log_output=False,
                        )
                    except (CommandExecutionError, TimeoutError, OSError) as mod_error:
                        log.warning("VM {} ldconsole modify 随机指纹失败，将离线强制刷新：{}", new_node_id, mod_error)

                    identity_info = ensure_cloned_instance_identity_and_name(
                        install_dir, new_node_id, template_node_id, player_name,
                    )
                    vboxmanage_resolver = getattr(runtime, "_vboxmanage", LD5Runtime._vboxmanage)
                    await ensure_instance_vbox_initialized(
                        install_dir,
                        new_node_id,
                        vboxmanage_resolver(kit),
                        run=run,
                        preferred_template_id=template_node_id,
                        only_if_uninitialized_clone=False,
                    )
                    new_uuid = None
                    try:
                        new_uuid = vm_uuid(install_dir / "vms" / f"leidian{new_node_id}")
                    except (OSError, ValueError):
                        pass

                    enrolled = False
                    if config_guard is not None and auto_enroll_config_guard:
                        enroll_rows = config_guard.enroll([new_node_id], adopt=True)
                        enrolled = bool(enroll_rows and enroll_rows[0].get("ok"))

                    created_entry: dict[str, Any] = {
                        "node_id": new_node_id,
                        "name": player_name,
                        "plan_id": spec.get("plan_id") or None,
                        "automation_enabled": bool(spec.get("automation_enabled", False)),
                        "profile_index": spec.get("profile_index", idx),
                        "vm_uuid": new_uuid,
                        "config_guard_enrolled": enrolled,
                        "refreshed_fields": identity_info["refreshed_fields"],
                    }
                    if resolved_node_name:
                        created_entry["node_name"] = resolved_node_name
                    created.append(created_entry)
                except Exception as error:
                    failed.append({
                        "profile_index": spec.get("profile_index", idx),
                        "name": player_name,
                        "error": str(error) or type(error).__name__,
                    })
        finally:
            if rolled_back_vulkan:
                try:
                    release_idle_stock = False
                    if not await runtime.wait_idle_service(kit, stock=True, timeout=6):
                        if runtime._only_idle_stock_service(await runtime.processes()):
                            release_idle_stock = True
                    await runtime._start(kit, ops.performance_mode, release_idle_stock=release_idle_stock)
                    vulkan_restored = True
                except Exception as error:
                    vulkan_restored = False
                    recovery_required = True
                    restore_error = f"克隆后恢复隔离 Vulkan 运行时失败：{error}"

        ok = len(failed) == 0 and len(created) == len(nodes_spec) and not recovery_required
        result: dict[str, Any] = {
            "ok": ok,
            "template_node_id": template_node_id,
            "created": created,
            "failed": failed,
            "vulkan_restored": vulkan_restored,
            "recovery_required": recovery_required,
        }
        if restore_error:
            result["error"] = restore_error
        elif failed:
            result["error"] = f"{len(failed)}/{len(nodes_spec)} 台实例克隆失败：{failed[0]['error']}"
        return result


async def remove_instances(
    runtime: Any,
    *,
    node_ids: list[int],
    config_guard: VMConfigGuard | None = None,
    cancelled: Callable[[], bool] = lambda: False,
    run: Callable[..., Any] = async_run_exec,
) -> dict[str, Any]:
    ordered_ids = list(dict.fromkeys(int(nid) for nid in node_ids))
    if not ordered_ids:
        return {"ok": False, "error": "待删除虚拟机列表为空"}
    if any(nid < 1 for nid in ordered_ids):
        return {"ok": False, "error": "0 号基础虚拟机不可删除"}

    async with runtime.launch_lock:
        sample = await call_fresh_list2(runtime)
        if any(is_non_idle(row) for row in sample.values()) or await runtime.unknown_vms(sample=sample):
            return {"ok": False, "error": "宿主机仍有运行中或归属不明的虚拟机，请先全部停机后再删除"}
        missing = [nid for nid in ordered_ids if nid not in sample]
        if missing:
            return {"ok": False, "error": f"虚拟机 {', '.join(f'#{nid}' for nid in missing)} 不存在于 ldconsole list2 中"}

        kit = runtime.kit()
        ops = runtime.ops()
        rolled_back_vulkan = False
        vulkan_restored: bool | None = None
        if ops.performance_mode.enabled and kit.root is not None:
            status = await kit.status(checked=True)
            if status.get("verified_runtime_mode") == "vulkan":
                await runtime.wait_idle_service(kit)
                try:
                    rolled = await kit.invoke(FLEET, "StopAndRollback", checked=True)
                except Exception as error:
                    runtime._verified_vulkan = None
                    return {"ok": False, "recovery_required": True, "error": f"暂退隔离 Vulkan 服务异常：{error}"}
                if not rolled.get("ok"):
                    runtime._verified_vulkan = None
                    return {"ok": False, "recovery_required": True, "error": rolled.get("error") or "无法暂退隔离 Vulkan 服务"}
                rolled_back_vulkan = True
                runtime._verified_vulkan = None

        removed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        recovery_required = False
        restore_error: str | None = None

        try:
            for nid in ordered_ids:
                if cancelled():
                    break
                try:
                    remove_error: CommandExecutionError | None = None
                    try:
                        await run(
                            runtime.console("remove", "--index", str(nid)),
                            timeout=120,
                            log_output=False,
                        )
                    except CommandTimeoutError:
                        raise
                    except CommandExecutionError as err:
                        remove_error = err

                    after = await call_fresh_list2(runtime)
                    if nid in after:
                        if remove_error is not None:
                            raise remove_error
                        raise ValueError(f"执行删除后虚拟机 #{nid} 仍存在于实例列表")

                    unenrolled = False
                    unenroll_error: str | None = None
                    if config_guard is not None:
                        try:
                            rows = config_guard.unenroll([nid])
                            unenrolled = bool(rows and rows[0].get("ok"))
                        except Exception as guard_err:
                            unenroll_error = str(guard_err) or type(guard_err).__name__
                            log.warning("删除虚拟机 #{} 后移出配置守护失败：{}", nid, unenroll_error)

                    entry_result: dict[str, Any] = {
                        "node_id": nid,
                        "config_guard_unenrolled": unenrolled,
                    }
                    if unenroll_error:
                        entry_result["unenroll_error"] = unenroll_error
                    removed.append(entry_result)
                except Exception as error:
                    failed.append({
                        "node_id": nid,
                        "error": str(error) or type(error).__name__,
                    })
        finally:
            if rolled_back_vulkan:
                try:
                    release_idle_stock = False
                    if not await runtime.wait_idle_service(kit, stock=True, timeout=6):
                        if runtime._only_idle_stock_service(await runtime.processes()):
                            release_idle_stock = True
                    await runtime._start(kit, ops.performance_mode, release_idle_stock=release_idle_stock)
                    vulkan_restored = True
                except Exception as error:
                    vulkan_restored = False
                    recovery_required = True
                    restore_error = f"删除后恢复隔离 Vulkan 运行时失败：{error}"

        ok = len(failed) == 0 and len(removed) == len(ordered_ids) and not recovery_required
        result: dict[str, Any] = {
            "ok": ok,
            "removed": removed,
            "failed": failed,
            "vulkan_restored": vulkan_restored,
            "recovery_required": recovery_required,
        }
        if restore_error:
            result["error"] = restore_error
        elif failed:
            result["error"] = f"{len(failed)}/{len(ordered_ids)} 台虚拟机删除失败：{failed[0]['error']}"
        return result
