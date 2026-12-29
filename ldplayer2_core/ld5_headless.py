"""Ephemeral, zero-install-disk state for managed LD5 headless instances."""
from __future__ import annotations

import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from uuid import NAMESPACE_DNS, UUID, uuid5
import xml.etree.ElementTree as ET

from .config_recovery import atomic_write_bytes, serialize_json
from .disk_maintenance import unlinked
from .logger import log
from .utils import CommandExecutionError, async_run_exec


@dataclass(frozen=True)
class HeadlessSpec:
    index: int
    vm_uuid: str
    vm_name: str
    vbox_path: Path
    stop_file: Path
    broker_config_path: Path
    adb_port: int
    width: int
    height: int
    system_disk_mode: str = "own_normal"
    system_disk_path: str | None = None
    system_disk_uuid: str | None = None
    system_disk_fallback_reason: str | None = None
    ephemeral_data: bool = False
    ephemeral_disk_paths: tuple[str, ...] = ()


def read_vmdk_uuid(path: Path, vboxmanage: Path | None = None) -> str | None:
    path = Path(path)
    try:
        with path.open("rb") as stream:
            text = stream.read(65536).decode("latin-1", errors="ignore")
        match = re.search(r'^\s*ddb\.uuid\.image\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
        if match:
            return match.group(1).strip().strip("{}").strip() or None
    except OSError:
        return None
    if vboxmanage is None:
        return None
    try:
        result = subprocess.run([str(vboxmanage), "showhdinfo", str(path)], capture_output=True,
                                text=True, timeout=5, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"^UUID:\s*([\w-]+)", result.stdout, re.MULTILINE | re.IGNORECASE)
    return match.group(1).strip().strip("{}").strip() or None if match else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(parent: ET.Element, name: str) -> ET.Element | None:
    return next((item for item in parent if _local(item.tag) == name), None)


def _find(parent: ET.Element, name: str) -> ET.Element | None:
    return next((item for item in parent.iter() if _local(item.tag) == name), None)


def _decode_config_text(path: Path) -> str:
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


def _config_values(path: Path) -> tuple[dict[str, str], tuple[int, int], int | None, int | None]:
    if not path.is_file():
        return {}, (1280, 720), None, None
    raw_text = _decode_config_text(path)
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        values = {
            "Pictures": str(parsed.get("statusSettings.sharedPictures") or "").strip(),
            "Misc": str(parsed.get("statusSettings.sharedMisc") or "").strip(),
            "Applications": str(parsed.get("statusSettings.sharedApplications") or "").strip(),
        }
        res = parsed.get("advancedSettings.resolution")
        width = res.get("width") if isinstance(res, dict) else parsed.get("width")
        height = res.get("height") if isinstance(res, dict) else parsed.get("height")
        w = int(width) if isinstance(width, int) and not isinstance(width, bool) and width > 0 else 1280
        h = int(height) if isinstance(height, int) and not isinstance(height, bool) and height > 0 else 720
        raw_cpu = parsed.get("advancedSettings.cpuCount")
        raw_mem = parsed.get("advancedSettings.memorySize")
        cpu_count = raw_cpu if type(raw_cpu) is int and 1 <= raw_cpu <= 64 else None
        memory_size = raw_mem if type(raw_mem) is int and raw_mem >= 512 else None
        return values, (w, h), cpu_count, memory_size
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(raw_text)
    flat: dict[str, str] = {}
    if parser.has_section("statusSettings"):
        flat.update({key.casefold(): value.strip() for key, value in parser.items("statusSettings")})
    for line in raw_text.splitlines():
        match = re.match(r"\s*([^=:#]+)\s*=\s*(.*?)\s*$", line)
        if match:
            flat.setdefault(match.group(1).strip().casefold(), match.group(2).strip())
    values = {
        "Pictures": flat.get("sharedpictures", ""),
        "Misc": flat.get("sharedmisc", ""),
        "Applications": flat.get("sharedapplications", ""),
    }
    w = next((int(flat[k]) for k in ("resolutionwidth", "width") if flat.get(k, "").isdigit() and int(flat[k]) > 0), 1280)
    h = next((int(flat[k]) for k in ("resolutionheight", "height") if flat.get(k, "").isdigit() and int(flat[k]) > 0), 720)
    cpu_text = flat.get("cpucount", "")
    mem_text = flat.get("memorysize", "")
    cpu_count = int(cpu_text) if cpu_text.isdigit() and 1 <= int(cpu_text) <= 64 else None
    memory_size = int(mem_text) if mem_text.isdigit() and int(mem_text) >= 512 else None
    return values, (w, h), cpu_count, memory_size


def _ldplayer_install_hash16_text(path_text: str) -> int:
    normalized = path_text.replace("/", "\\").rstrip("\\").lower() + "\\"
    value = 0x4E67C6A7
    for ch in normalized:
        value ^= (((value << 5) & 0xFFFFFFFF) + ord(ch) + (value >> 2)) & 0xFFFFFFFF
    return value & 0x7FFF


def ldplayer_install_hash16(install_dir: Path) -> int:
    """Match dnplycore.dll (RVA 0x923C8..0x923F9) install-directory 15-bit hash."""
    return _ldplayer_install_hash16_text(str(Path(install_dir).resolve()))


def ldplayer_instance_uuids(install_dir: Path, index: int) -> dict[str, str]:
    """Return LDPlayer-native deterministic machine and VMDK UUIDs for an instance."""
    tag = ldplayer_install_hash16(install_dir)
    suffix = f"{tag:04x}-0000{int(index) & 0xFFFFFFFF:08x}"
    return {
        "machine": f"20160302-aaaa-aaaa-{suffix}",
        "system.vmdk": f"20160302-bbbb-bbbb-{suffix}",
        "data.vmdk": f"20160302-cccc-cccc-{suffix}",
        "sdcard.vmdk": f"20160302-dddd-dddd-{suffix}",
    }


def _has_valid_vbox_skeleton(path: Path) -> bool:
    try:
        unlinked(path)
        root = ET.parse(path).getroot()
    except (OSError, ValueError, ET.ParseError):
        return False
    machine = _find(root, "Machine")
    if machine is None:
        return False
    storage = _find(machine, "StorageControllers")
    if storage is None:
        storage = _find(machine, "Storage")
    sata = None if storage is None else [
        item for item in storage
        if _local(item.tag) == "StorageController" and item.get("name", "").casefold() == "sata"
    ]
    if not sata or len(sata) != 1:
        return False
    network = _find(machine, "Network")
    if network is None:
        return False
    adapters = [item for item in network if _local(item.tag) == "Adapter"]
    return any(_child(adapter, "NAT") is not None or adapter.get("enabled", "true").casefold() != "false"
               for adapter in adapters)


def _find_template_vbox(install_dir: Path, index: int, *, preferred_template_id: int | None = None) -> Path | None:
    vms_dir = Path(install_dir).resolve() / "vms"
    candidates: list[Path] = []
    seen_ids: set[int] = {int(index)}

    def add_id(node_id: int) -> None:
        if node_id in seen_ids:
            return
        seen_ids.add(node_id)
        vm_dir = vms_dir / f"leidian{node_id}"
        for name in ("leidian.vbox", f"leidian{node_id}.vbox"):
            candidate = vm_dir / name
            if candidate.is_file():
                candidates.append(candidate)

    if preferred_template_id is not None:
        add_id(int(preferred_template_id))
    add_id(0)
    if vms_dir.is_dir():
        sibling_ids: list[int] = []
        for entry in vms_dir.iterdir():
            match = re.fullmatch(r"leidian(\d+)", entry.name)
            if match and entry.is_dir():
                sibling_ids.append(int(match[1]))
        for node_id in sorted(sibling_ids):
            add_id(node_id)

    for candidate in candidates:
        if _has_valid_vbox_skeleton(candidate):
            return candidate
    return None


def _assert_isolated_disk(disk_path: Path, install_dir: Path, disk_name: str, *, template_dir: Path | None = None) -> None:
    unlinked(disk_path)
    info = disk_path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"实例 {disk_name} 存在硬链接或非常规文件，拒绝修改其 UUID")
    install_disk = install_dir / disk_name
    if install_disk.is_file() and os.path.samefile(disk_path, install_disk):
        raise ValueError(f"实例 {disk_name} 指向安装目录原始磁盘，拒绝修改其 UUID")
    if template_dir is not None:
        tpl_disk = template_dir / disk_name
        if tpl_disk.is_file() and os.path.samefile(disk_path, tpl_disk):
            raise ValueError(f"实例 {disk_name} 与模板机磁盘指向同一文件，拒绝修改其 UUID")


def _generate_ld_vbox_mac(exclude_mac: str | None = None) -> str:
    excluded = (exclude_mac or "").strip().upper()
    for _ in range(16):
        candidate = "00DB" + secrets.token_hex(4).upper()
        if candidate != excluded:
            return candidate
    return "00DB" + secrets.token_hex(4).upper()


def _build_instance_vbox_bytes(template_vbox: Path, install_dir: Path, index: int, uuids: dict[str, str]) -> bytes:
    source_dir = install_dir / "vms" / f"leidian{index}"
    source_config = install_dir / "vms" / "config" / f"leidian{index}.config"
    tree = ET.parse(template_vbox)
    root = tree.getroot()
    ns = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    if ns:
        ET.register_namespace("", ns)

    def tag(name: str) -> str:
        return f"{{{ns}}}{name}" if ns else name

    machine = _find(root, "Machine")
    if machine is None:
        raise ValueError(f"模板缺少 Machine：{template_vbox}")
    machine.set("uuid", "{" + uuids["machine"] + "}")
    machine.set("name", f"leidian{index}")

    media = _find(machine, "MediaRegistry")
    if media is None:
        media = ET.SubElement(machine, tag("MediaRegistry"))
    hard_disks = _child(media, "HardDisks")
    if hard_disks is None:
        hard_disks = ET.SubElement(media, tag("HardDisks"))

    has_sdcard = (source_dir / "sdcard.vmdk").is_file()
    had_sdcard_entry = False
    for disk in list(hard_disks):
        if _local(disk.tag) != "HardDisk":
            continue
        name = Path(disk.get("location", "").replace("\\", "/")).name.casefold()
        if name in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
            if name == "sdcard.vmdk":
                had_sdcard_entry = True
            hard_disks.remove(disk)

    disk_entries = ["system.vmdk", "data.vmdk"]
    if had_sdcard_entry and has_sdcard:
        disk_entries.append("sdcard.vmdk")
    for name in disk_entries:
        ET.SubElement(hard_disks, tag("HardDisk"), {
            "uuid": "{" + uuids[name] + "}",
            "location": name,
            "format": "VMDK",
            "type": "Normal",
        })

    storage = _find(machine, "StorageControllers")
    if storage is None:
        storage = _find(machine, "Storage")
    sata_matches = [] if storage is None else [
        item for item in storage
        if _local(item.tag) == "StorageController" and item.get("name", "").casefold() == "sata"
    ]
    if len(sata_matches) != 1:
        raise ValueError(f"模板缺少唯一 SATA 控制器：{template_vbox}")
    sata = sata_matches[0]
    attached_by_port = {
        (item.get("port"), item.get("device")): item
        for item in list(sata)
        if _local(item.tag) == "AttachedDevice"
    }
    desired_ports = [("0", "system.vmdk"), ("1", "data.vmdk")]
    if had_sdcard_entry and has_sdcard:
        desired_ports.append(("2", "sdcard.vmdk"))
    elif ("2", "0") in attached_by_port:
        sata.remove(attached_by_port.pop(("2", "0")))

    for port, name in desired_ports:
        attached = attached_by_port.get((port, "0"))
        if attached is None:
            attached = ET.SubElement(sata, tag("AttachedDevice"), {
                "type": "HardDisk",
                "hotpluggable": "false",
                "port": port,
                "device": "0",
            })
        for child in list(attached):
            if _local(child.tag) == "Image":
                attached.remove(child)
        ET.SubElement(attached, tag("Image"), {"uuid": "{" + uuids[name] + "}"})

    hardware = _find(machine, "Hardware")
    if hardware is None:
        hardware = ET.SubElement(machine, tag("Hardware"))
    _, _, cpu_count, memory_size = _config_values(source_config)
    if cpu_count is not None:
        cpu_node = _child(hardware, "CPU")
        if cpu_node is None:
            cpu_node = ET.Element(tag("CPU"))
            hardware.insert(0, cpu_node)
        cpu_node.set("count", str(cpu_count))
    if memory_size is not None:
        memory_node = _child(hardware, "Memory")
        if memory_node is None:
            memory_node = ET.Element(tag("Memory"))
            insert_index = 1 if len(hardware) > 0 and _local(hardware[0].tag) == "CPU" else 0
            hardware.insert(insert_index, memory_node)
        memory_node.set("RAMSize", str(memory_size))

    network = _find(machine, "Network")
    if network is not None:
        for adapter in network:
            if _local(adapter.tag) == "Adapter" and adapter.get("slot") == "0":
                adapter.set("MACAddress", _generate_ld_vbox_mac(adapter.get("MACAddress")))
                break

    folders = _find(machine, "SharedFolders")
    if folders is not None:
        for folder in list(folders):
            folders.remove(folder)

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


async def ensure_instance_vbox_initialized(
    install_dir: Path,
    index: int,
    vboxmanage: Path,
    *,
    run: Callable[..., Any] = async_run_exec,
    preferred_template_id: int | None = None,
    only_if_uninitialized_clone: bool = False,
) -> dict[str, Any]:
    """Initialize LDPlayer-native disk UUIDs and leidian.vbox for a freshly copied VM."""
    install_dir = Path(install_dir).resolve()
    source_dir = install_dir / "vms" / f"leidian{index}"
    target_vbox = source_dir / "leidian.vbox"
    alt_vbox = source_dir / f"leidian{index}.vbox"
    if target_vbox.is_file() or alt_vbox.is_file():
        return {"initialized": False, "vbox_path": str(target_vbox if target_vbox.is_file() else alt_vbox)}

    config_path = install_dir / "vms" / "config" / f"leidian{index}.config"
    has_required_disks = (source_dir / "system.vmdk").is_file() and (source_dir / "data.vmdk").is_file()
    if only_if_uninitialized_clone:
        if not (source_dir.is_dir() and has_required_disks and config_path.is_file()):
            return {"initialized": False, "vbox_path": None}

    if not source_dir.is_dir():
        raise ValueError(f"实例目录不存在：{source_dir}")
    for required in ("system.vmdk", "data.vmdk"):
        if not (source_dir / required).is_file():
            raise ValueError(f"实例 leidian{index} 缺少磁盘文件：{required}")

    template_vbox = _find_template_vbox(install_dir, index, preferred_template_id=preferred_template_id)
    if template_vbox is None:
        if only_if_uninitialized_clone:
            return {"initialized": False, "vbox_path": None}
        raise ValueError(f"实例 leidian{index} 缺少 leidian.vbox，且未找到可用的兄弟实例模板")

    template_dir = template_vbox.parent
    uuids = ldplayer_instance_uuids(install_dir, index)
    updated_disks: list[str] = []
    for disk_name in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
        disk_path = source_dir / disk_name
        if not disk_path.is_file():
            continue
        _assert_isolated_disk(disk_path, install_dir, disk_name, template_dir=template_dir)
        expected_uuid = uuids[disk_name]
        current_uuid = read_vmdk_uuid(disk_path)
        if current_uuid is None or current_uuid.casefold() != expected_uuid.casefold():
            await run(
                [str(vboxmanage), "internalcommands", "sethduuid", str(disk_path), expected_uuid],
                timeout=30,
                log_output=False,
            )
            verified_uuid = read_vmdk_uuid(disk_path)
            if verified_uuid is None or verified_uuid.casefold() != expected_uuid.casefold():
                raise ValueError(f"实例 leidian{index} 设置 {disk_name} UUID 校验失败（预期 {expected_uuid}，实得 {verified_uuid}）")
            updated_disks.append(disk_name)

    vbox_bytes = _build_instance_vbox_bytes(template_vbox, install_dir, index, uuids)
    unlinked(target_vbox)
    atomic_write_bytes(target_vbox, vbox_bytes)
    log.info("VM {} 已初始化雷电原生磁盘 UUID（{}）并生成 {}", index, ",".join(updated_disks) or "已一致", target_vbox)
    return {
        "initialized": True,
        "vbox_path": str(target_vbox),
        "vm_uuid": uuids["machine"],
        "updated_disks": updated_disks,
        "template_vbox": str(template_vbox),
    }


async def create_ephemeral_disks(
    install_dir: Path,
    work_dir: Path,
    index: int,
    vboxmanage: Path,
    *,
    run: Callable[..., Any] = async_run_exec,
) -> dict[str, Path]:
    source_dir = Path(install_dir).resolve() / "vms" / f"leidian{index}"
    folder = Path(work_dir).resolve() / "headless" / f"leidian{index}"
    folder.mkdir(parents=True, exist_ok=True)
    result: dict[str, Path] = {}
    suffix = secrets.token_hex(8)
    for name in ("data.vmdk", "sdcard.vmdk"):
        source = source_dir / name
        if not source.is_file():
            continue
        target = folder / f"ephemeral_{Path(name).stem}_{suffix}.vmdk"
        await run([str(vboxmanage), "createmedium", "disk", "--filename", str(target),
                   "--diffparent", str(source), "--format", "VMDK"], timeout=60, log_output=False)
        for medium in (target, source):
            try:
                await run([str(vboxmanage), "closemedium", "disk", str(medium)], timeout=30, log_output=False)
            except CommandExecutionError as error:
                detail = str(error).casefold()
                if "not found" not in detail and "object_not_found" not in detail and "vbox_e_object_not_found" not in detail:
                    raise
        if not target.is_file():
            raise OSError(f"差异盘创建后文件不存在：{target}")
        result[name] = target
    return result


def cleanup_ephemeral_disks(work_dir: Path, index: int, paths: tuple[str, ...] | list[str] = ()) -> None:
    folder = Path(work_dir).resolve() / "headless" / f"leidian{index}"
    candidates = {Path(path).resolve() for path in paths}
    if folder.is_dir():
        candidates.update(path.resolve() for path in folder.glob("ephemeral_*.vmdk"))
    for path in sorted(candidates):
        if not path.is_relative_to(folder) or not path.name.startswith("ephemeral_") or path.suffix.casefold() != ".vmdk":
            raise ValueError(f"无头差异盘路径不在实例工作目录：{path}")
        path.unlink(missing_ok=True)
        if path.exists():
            raise OSError(f"无头差异盘清理失败：{path}")


def prepare_ephemeral_vbox(
    install_dir: Path,
    work_dir: Path,
    index: int,
    *,
    shared_system=None,
    ephemeral_data: bool = False,
    ephemeral_disk_paths: Mapping[str, Path] | None = None,
) -> HeadlessSpec:
    install_dir = Path(install_dir).resolve()
    source_dir = install_dir / "vms" / f"leidian{index}"
    source_vbox = source_dir / "leidian.vbox"
    if not source_vbox.is_file():
        source_vbox = source_dir / f"leidian{index}.vbox"
    if not source_vbox.is_file():
        raise FileNotFoundError(f"实例 leidian{index} 缺少 leidian.vbox：{source_dir / 'leidian.vbox'}")
    if shared_system is None:
        install_system = install_dir / "system.vmdk"
        node_system = source_dir / "system.vmdk"
        if install_system.is_file() and node_system.is_file() and os.path.samefile(node_system, install_system):
            raise ValueError("节点 system.vmdk 指向安装目录原始磁盘，拒绝以 Normal 可写挂载")
    source_config = install_dir / "vms" / "config" / f"leidian{index}.config"
    tree = ET.parse(source_vbox)
    root = tree.getroot()
    ns = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    if ns:
        ET.register_namespace("", ns)

    def tag(name: str) -> str:
        return f"{{{ns}}}{name}" if ns else name

    machine = _find(root, "Machine")
    if machine is None:
        raise ValueError(f"模板缺少 Machine：{source_vbox}")
    vm_uuid = str(uuid5(NAMESPACE_DNS, f"ld5-headless:{install_dir}:{index}"))
    vm_name = f"ld5_headless_{index}"
    machine.set("uuid", "{" + vm_uuid + "}")
    machine.set("name", vm_name)

    media = _find(machine, "MediaRegistry")
    if media is None:
        media = ET.SubElement(machine, tag("MediaRegistry"))
    hard_disks = _child(media, "HardDisks")
    if hard_disks is None:
        hard_disks = ET.SubElement(media, tag("HardDisks"))
    media_by_name: dict[str, ET.Element] = {}
    system_media = [disk for disk in hard_disks if _local(disk.tag) == "HardDisk"
                    and Path(disk.get("location", "").replace("\\", "/")).name.casefold() == "system.vmdk"]
    if shared_system is not None and len(system_media) != 1:
        raise ValueError("共享 system.vmdk 要求 MediaRegistry 中存在唯一 HardDisk")
    for disk in list(hard_disks):
        if _local(disk.tag) != "HardDisk":
            continue
        location = disk.get("location", "")
        name = Path(location.replace("\\", "/")).name.casefold()
        if name not in ("system.vmdk", "data.vmdk", "sdcard.vmdk"):
            continue
        disk_path = source_dir / name
        disk.set("location", str(disk_path.resolve()))
        disk.set("type", "Normal")
        media_by_name[name] = disk
    for name in ("system.vmdk", "data.vmdk"):
        disk_path = source_dir / name
        if not disk_path.is_file():
            raise ValueError(f"模板缺少磁盘文件：{disk_path.name}")
        disk = media_by_name.get(name)
        if disk is None and disk_path.is_file():
            disk_uuid = read_vmdk_uuid(disk_path)
            if disk_uuid is None:
                raise ValueError(f"无法读取 VMDK UUID：{disk_path.name}")
            disk = ET.SubElement(hard_disks, tag("HardDisk"), {"uuid": "{" + disk_uuid + "}",
                                      "location": str(disk_path.resolve()), "format": "VMDK", "type": "Normal"})
            media_by_name[name] = disk

    storage = _find(machine, "StorageControllers")
    if storage is None:
        storage = _find(machine, "Storage")
    sata = None if storage is None else next((item for item in storage if _local(item.tag) == "StorageController"
                                                  and item.get("name", "").casefold() == "sata"), None)
    if shared_system is not None:
        sata_matches = [] if storage is None else [item for item in storage if _local(item.tag) == "StorageController"
                                                     and item.get("name", "").casefold() == "sata"]
        if len(sata_matches) != 1:
            raise ValueError(f"共享 system.vmdk 要求唯一 SATA 控制器：{source_vbox}")
        sata = sata_matches[0]
    if sata is None:
        raise ValueError(f"模板缺少 SATA 控制器：{source_vbox}")
    if shared_system is not None:
        port_zero = [item for item in sata if _local(item.tag) == "AttachedDevice"
                     and item.get("port") == "0" and item.get("device") == "0"]
        if len(port_zero) != 1:
            raise ValueError("共享 system.vmdk 要求唯一 SATA port 0/device 0 AttachedDevice")
        images = [item for item in port_zero[0] if _local(item.tag) == "Image"]
        if len(images) != 1:
            raise ValueError("共享 system.vmdk 的 port 0 AttachedDevice 要求唯一 Image")
        shared_uuid = str(shared_system.uuid).strip().strip("{}")
        if not shared_uuid:
            raise ValueError("共享 system.vmdk UUID 为空")
        try:
            shared_uuid = str(UUID(shared_uuid))
        except ValueError as error:
            raise ValueError("共享 system.vmdk UUID 无效") from error
        if not Path(shared_system.path).is_file():
            raise ValueError("共享 system.vmdk 文件不存在")
        shared_uuid = "{" + shared_uuid + "}"
        system_media[0].set("location", str(Path(shared_system.path).resolve()))
        system_media[0].set("uuid", shared_uuid)
        system_media[0].set("type", "Readonly")
        images[0].set("uuid", shared_uuid)
    attached_by_port = {(item.get("port"), item.get("device")): item for item in sata
                        if _local(item.tag) == "AttachedDevice"}

    ephemeral_paths = dict(ephemeral_disk_paths or {})
    if ephemeral_data and not ephemeral_paths:
        raise ValueError("无痕验号缺少差异盘")
    if ephemeral_data:
        for name, diff_path in ephemeral_paths.items():
            if name not in ("data.vmdk", "sdcard.vmdk") or not Path(diff_path).is_file():
                raise ValueError(f"无效的无痕差异盘：{name}")
            parent = media_by_name.get(name)
            if parent is None and name == "sdcard.vmdk":
                base_path = source_dir / name
                base_uuid = read_vmdk_uuid(base_path)
                if base_uuid:
                    parent = ET.SubElement(hard_disks, tag("HardDisk"), {
                        "uuid": "{" + base_uuid + "}", "location": str(base_path.resolve()),
                        "format": "VMDK", "type": "Normal",
                    })
                    media_by_name[name] = parent
            if parent is None:
                raise ValueError(f"模板缺少可写磁盘：{name}")
            parent_path = source_dir / name
            parent_uuid = (parent.get("uuid", "").strip().strip("{}") or read_vmdk_uuid(parent_path))
            diff_uuid = read_vmdk_uuid(Path(diff_path))
            if not parent_uuid or not diff_uuid:
                raise ValueError(f"无法读取无痕差异盘 UUID：{name}")
            for child in list(parent):
                if _local(child.tag) == "HardDisk":
                    parent.remove(child)
            parent.set("uuid", "{" + parent_uuid + "}")
            parent.set("location", str(parent_path.resolve()))
            parent.set("type", "Normal")
            ET.SubElement(parent, tag("HardDisk"), {
                "uuid": "{" + diff_uuid + "}", "location": str(Path(diff_path).resolve()),
                "format": "VMDK",
            })
            port = "1" if name == "data.vmdk" else "2"
            attached = attached_by_port.get((port, "0"))
            if attached is None:
                attached = ET.SubElement(sata, tag("AttachedDevice"), {
                    "type": "HardDisk", "hotpluggable": "false", "port": port, "device": "0",
                })
            image = next((item for item in attached if _local(item.tag) == "Image"), None)
            if image is None:
                image = ET.SubElement(attached, tag("Image"))
            image.set("uuid", "{" + diff_uuid + "}")
            attached_by_port[(port, "0")] = attached
    for port, name in ((0, "system.vmdk"), (1, "data.vmdk")):
        if ephemeral_data and name in ephemeral_paths:
            continue
        disk = media_by_name.get(name)
        attached = attached_by_port.get((str(port), "0"))
        if disk is not None and attached is None:
            attached = ET.SubElement(sata, tag("AttachedDevice"), {"type": "HardDisk", "hotpluggable": "false",
                                                               "port": str(port), "device": "0"})
            ET.SubElement(attached, tag("Image"), {"uuid": disk.get("uuid", "")})
    sdcard_path = source_dir / "sdcard.vmdk"
    if sdcard_path.is_file() and ("sdcard.vmdk" not in media_by_name or ("2", "0") not in attached_by_port):
        disk = media_by_name.get("sdcard.vmdk")
        if disk is None:
            disk_uuid = read_vmdk_uuid(sdcard_path)
            if disk_uuid is None:
                raise ValueError("无法读取 sdcard.vmdk UUID")
            disk = ET.SubElement(hard_disks, tag("HardDisk"), {"uuid": "{" + disk_uuid + "}",
                                      "location": str(sdcard_path.resolve()), "format": "VMDK", "type": "Normal"})
        if ("2", "0") not in attached_by_port:
            attached = ET.SubElement(sata, tag("AttachedDevice"), {"type": "HardDisk", "hotpluggable": "false",
                                                               "port": "2", "device": "0"})
            ET.SubElement(attached, tag("Image"), {"uuid": disk.get("uuid", "")})

    network = _find(machine, "Network")
    nat = None
    if network is not None:
        adapters = [item for item in network if _local(item.tag) == "Adapter"]
        for adapter in adapters:
            nat = _child(adapter, "NAT")
            if nat is not None:
                break
        if nat is None:
            adapter = next((item for item in adapters if item.get("enabled", "true").casefold() != "false"), None)
            if adapter is not None:
                nat = ET.SubElement(adapter, tag("NAT"))
    if nat is None:
        raise ValueError(f"模板缺少 NAT 适配器：{source_vbox}")
    for rule in list(nat):
        if _local(rule.tag) == "Forwarding":
            nat.remove(rule)
    ET.SubElement(nat, tag("Forwarding"), {"name": "ld5_adb", "proto": "1", "hostip": "127.0.0.1",
                                       "hostport": str(5555 + 2 * index), "guestport": "5555"})

    hardware = _find(machine, "Hardware")
    if hardware is None:
        hardware = ET.SubElement(machine, tag("Hardware"))
    folders = _find(machine, "SharedFolders")
    if folders is None:
        folders = ET.SubElement(hardware, tag("SharedFolders"))
    for folder in list(folders):
        folders.remove(folder)
    shared_paths, (width, height), cpu_count, memory_size = _config_values(source_config)
    if cpu_count is not None:
        cpu_node = _child(hardware, "CPU")
        if cpu_node is None:
            cpu_node = ET.Element(tag("CPU"))
            hardware.insert(0, cpu_node)
        cpu_node.set("count", str(cpu_count))
    if memory_size is not None:
        memory_node = _child(hardware, "Memory")
        if memory_node is None:
            memory_node = ET.Element(tag("Memory"))
            insert_index = 1 if len(hardware) > 0 and _local(hardware[0].tag) == "CPU" else 0
            hardware.insert(insert_index, memory_node)
        memory_node.set("RAMSize", str(memory_size))
    for name in ("Pictures", "Misc", "Applications"):
        host_path = Path(shared_paths[name]) if shared_paths.get(name) else None
        if host_path is not None and host_path.is_dir():
            ET.SubElement(folders, tag("SharedFolder"), {"name": name, "hostPath": str(host_path.resolve()),
                                                         "writable": "true", "autoMount": "true"})

    folder = Path(work_dir).resolve() / "headless" / f"leidian{index}"
    vbox_path = folder / "leidian.vbox"
    stop_file = folder / "stop.flag"
    broker_config_path = folder / "broker-config.json"
    folder.mkdir(parents=True, exist_ok=True)
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    atomic_write_bytes(vbox_path, data)
    system_disk = media_by_name["system.vmdk"]
    own_uuid = (system_disk.get("uuid", "").strip().strip("{}")
                or read_vmdk_uuid(source_dir / "system.vmdk"))
    return HeadlessSpec(index, vm_uuid, vm_name, vbox_path, stop_file, broker_config_path,
                        5555 + 2 * index, width, height,
                        "shared_readonly" if shared_system is not None else "own_normal",
                        str(Path(shared_system.path).resolve()) if shared_system is not None else str((source_dir / "system.vmdk").resolve()),
                        str(shared_system.uuid).strip().strip("{}") if shared_system is not None else own_uuid,
                        None, ephemeral_data, tuple(str(Path(path).resolve()) for path in ephemeral_paths.values()))


def _state_path(work_dir: Path, index: int) -> Path:
    return Path(work_dir) / "headless" / f"leidian{index}" / "state.json"


def save_state(work_dir: Path, state: dict) -> None:
    atomic_write_bytes(_state_path(work_dir, int(state["index"])), serialize_json(state))


def load_state(work_dir: Path, index: int) -> dict | None:
    try:
        raw = json.loads(_state_path(work_dir, index).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(raw, dict) and type(raw.get("index")) is int and raw["index"] == index:
        return raw
    return None


def load_states(work_dir: Path) -> dict[int, dict]:
    root = Path(work_dir) / "headless"
    states = {}
    if not root.is_dir():
        return states
    for path in root.glob("leidian*/state.json"):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if type(raw.get("index")) is int:
            states[raw["index"]] = raw
    return states


def clear_state(work_dir: Path, index: int) -> None:
    _state_path(work_dir, index).unlink(missing_ok=True)


VK_PIPELINE_CACHE_DIRNAME = "vkcache"
VK_PIPELINE_CACHE_MIN_GOLDEN_BYTES = 64 * 1024
VK_PIPELINE_CACHE_MAX_GOLDEN_BYTES = 64 * 1024 * 1024
VK_PIPELINE_CACHE_RETAIN_GOLDEN = 2
_VK_GOLDEN_RE = re.compile(r"^golden_(\d+)_([0-9a-f]{8})\.parc$", re.IGNORECASE)


def vk_pipeline_cache_dir(work_dir: Path) -> Path:
    return Path(work_dir).resolve() / VK_PIPELINE_CACHE_DIRNAME


def _valid_vk_parc_stat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size < VK_PIPELINE_CACHE_MIN_GOLDEN_BYTES or info.st_size > VK_PIPELINE_CACHE_MAX_GOLDEN_BYTES:
        return None
    return info


def _list_vk_golden_caches(vk_dir: Path) -> list[tuple[tuple[int, int, str], Path, int]]:
    if not vk_dir.is_dir():
        return []
    found: list[tuple[tuple[int, int, str], Path, int]] = []
    try:
        entries = list(vk_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _VK_GOLDEN_RE.fullmatch(entry.name)
        if not match:
            continue
        info = _valid_vk_parc_stat(entry)
        if info is None:
            continue
        found.append(((int(match.group(1)), int(info.st_mtime_ns), entry.name), entry, int(info.st_size)))
    found.sort(key=lambda item: item[0])
    return found


def latest_vk_golden_cache(work_dir: Path) -> Path | None:
    entries = _list_vk_golden_caches(vk_pipeline_cache_dir(work_dir))
    return entries[-1][1] if entries else None


def _unlink_vm_vk_parc_files(vk_dir: Path, index: int, *, min_keep_bytes: int | None = None) -> None:
    if not vk_dir.is_dir():
        return
    prefix = f"vm_{int(index)}"
    candidates = [vk_dir / f"{prefix}.parc"]
    try:
        candidates.extend(sorted(vk_dir.glob(f"{prefix}_*.parc")))
    except OSError:
        pass
    seen: set[Path] = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            if min_keep_bytes is not None and info.st_size >= min_keep_bytes:
                continue
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_old_vk_golden_caches(vk_dir: Path, *, retain: int = VK_PIPELINE_CACHE_RETAIN_GOLDEN) -> None:
    entries = _list_vk_golden_caches(vk_dir)
    if len(entries) <= retain:
        return
    for _, old_path, _ in entries[:-retain]:
        try:
            old_path.unlink(missing_ok=True)
        except OSError:
            # Windows keeps older golden_*.parc open while previously launched VMs still read it.
            pass


def promote_vk_pipeline_cache(work_dir: Path, index: int) -> Path | None:
    """Promote a cold-compiled per-VM AMD .parc cache to an immutable shared read-only golden file."""
    vk_dir = vk_pipeline_cache_dir(work_dir)
    candidate = vk_dir / f"vm_{int(index)}.parc"
    cand_stat = _valid_vk_parc_stat(candidate)
    if cand_stat is None:
        return None
    existing = _list_vk_golden_caches(vk_dir)
    latest_ts, latest_path, latest_size = (
        (existing[-1][0][0], existing[-1][1], existing[-1][2]) if existing else (0, None, 0)
    )
    if latest_path is not None:
        # Guard against replacing a full base golden cache with a small incremental delta archive.
        min_replace_bytes = max(VK_PIPELINE_CACHE_MIN_GOLDEN_BYTES, int(latest_size * 0.75))
        if cand_stat.st_size < min_replace_bytes:
            return None
    try:
        data = candidate.read_bytes()
    except OSError:
        return None
    if len(data) < VK_PIPELINE_CACHE_MIN_GOLDEN_BYTES or len(data) > VK_PIPELINE_CACHE_MAX_GOLDEN_BYTES:
        return None
    digest = hashlib.sha256(data).hexdigest()
    if latest_path is not None:
        try:
            if hashlib.sha256(latest_path.read_bytes()).hexdigest() == digest:
                _unlink_vm_vk_parc_files(vk_dir, index)
                return None
        except OSError:
            pass
    ts_ms = max(int(time.time() * 1000), latest_ts + 1)
    golden_path = vk_dir / f"golden_{ts_ms}_{digest[:8]}.parc"
    try:
        vk_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(golden_path, data)
    except OSError as error:
        log.warning("VM {} 晋升共享 AMD Vulkan 管线缓存失败：{}", index, error)
        return None
    _unlink_vm_vk_parc_files(vk_dir, index)
    _prune_old_vk_golden_caches(vk_dir)
    log.info("VM {} 已更新共享只读 AMD Vulkan 管线缓存：{} ({} KiB)",
             index, golden_path.name, round(len(data) / 1024, 1))
    return golden_path


def prepare_vk_pipeline_cache_for_launch(work_dir: Path, index: int) -> Path | None:
    """Recover any exited VM's .parc into golden storage and clear stale per-VM writable stubs before launch."""
    promote_vk_pipeline_cache(work_dir, index)
    vk_dir = vk_pipeline_cache_dir(work_dir)
    latest = latest_vk_golden_cache(work_dir)
    if latest is not None:
        _unlink_vm_vk_parc_files(vk_dir, index)
    else:
        _unlink_vm_vk_parc_files(vk_dir, index, min_keep_bytes=VK_PIPELINE_CACHE_MIN_GOLDEN_BYTES)
    return latest


def build_headless_env(kit, mode, work_dir: Path) -> dict[str, str]:
    values = dict(mode) if isinstance(mode, dict) else vars(mode)
    index = int(values.get("index", 0))
    work_dir = Path(work_dir).resolve()
    active = int(values.get("hidden_active_fps", 0))
    idle = int(values.get("hidden_idle_fps", 0))
    env = os.environ.copy()
    headless_pbuffer = env.get("LD_ANGLE_HEADLESS_PBUFFER") or "1"
    skip_present = (
        bool(values.get("skip_minimized_present", False))
        or active > 0
        or idle > 0
        or headless_pbuffer == "1"
    )
    raw_shm_max = values.get("host_shm_max_bytes")
    default_shm_max = 8 * 1024 * 1024 if raw_shm_max is None else int(raw_shm_max)
    shm_max_bytes = env.get("LD_ANGLE_HOST_SHM_MAX_BYTES") or str(default_shm_max)
    env.update({"pipeName": f"leidian{index}", "ANDROID_GLESv1_LIB": "<gles2_only_backend>",
                "LD_ANGLE_BACKEND": "vulkan", "LD_ANGLE_CACHE_DIR": str(work_dir / "angle-cache"),
                "LD_ANGLE_BLOB_CACHE": "1", "LD_ANGLE_DOWNSAMPLE_FORMAT": str(values.get("downsample_format", "16f")),
                "LD_ANGLE_ETC_TO_BC": str(int(bool(values.get("etc_to_bc", False)))),
                "LD_ANGLE_SKIP_MINIMIZED_PRESENT": str(int(skip_present)),
                "LD_ANGLE_HEADLESS_PBUFFER": headless_pbuffer,
                "LD_ANGLE_HOST_SHM_CAPTURE": "1", "LD_ANGLE_HOST_SHM_MAX_BYTES": shm_max_bytes,
                "LD_ANGLE_HIDDEN_ACTIVE_FPS": str(active),
                "LD_ANGLE_HIDDEN_IDLE_FPS": str(idle),
                "LD_ANGLE_HIDDEN_IDLE_DELAY_MS": str(int(values.get("hidden_idle_delay_ms", 3000)))})
    shared_vk_cache_enabled = (
        values.get("amd_vk_shared_cache") is not False
        and env.get("LD_ANGLE_AMD_VK_SHARED_CACHE") != "0"
    )
    if shared_vk_cache_enabled:
        vk_dir = vk_pipeline_cache_dir(work_dir)
        try:
            vk_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if not env.get("AMD_VK_PIPELINE_CACHE_PATH"):
            env["AMD_VK_PIPELINE_CACHE_PATH"] = str(vk_dir)
        if not env.get("AMD_VK_PIPELINE_CACHE_FILENAME"):
            env["AMD_VK_PIPELINE_CACHE_FILENAME"] = f"vm_{index}"
        if not env.get("AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME"):
            try:
                using_managed_dir = Path(env["AMD_VK_PIPELINE_CACHE_PATH"]).resolve() == vk_dir
            except OSError:
                using_managed_dir = False
            if using_managed_dir:
                golden = latest_vk_golden_cache(work_dir)
                if golden is not None:
                    # AMDVLK requires the exact filename including the .parc extension.
                    env["AMD_VK_PIPELINE_CACHE_READ_ONLY_FILENAME"] = golden.name
    if not values.get("allow_third_party_layers", False):
        env["VK_LOADER_LAYERS_DISABLE"] = "VK_LAYER_RTSS,VK_LAYER_OBS_HOOK"
    else:
        env.pop("VK_LOADER_LAYERS_DISABLE", None)
    return env


def _start_ticks(pid: int) -> int:
    if os.name != "nt":
        return int(time.time_ns() // 100)
    import ctypes
    from ctypes import wintypes
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        raise OSError("OpenProcess failed while reading process start time")
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    try:
        if not ctypes.windll.kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                                      ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetProcessTimes failed while reading process start time")
        # Win32 FILETIME starts in 1601; PowerShell DateTime.Ticks starts in year 1.
        return 504911232000000000 + (created.dwHighDateTime << 32) + created.dwLowDateTime
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def spawn_detached(argv, *, cwd, env, breakaway_from_job, launcher=None) -> tuple[int, int]:
    if launcher is not None:
        result = launcher(argv, cwd=cwd, env=env, breakaway_from_job=breakaway_from_job)
        if isinstance(result, tuple):
            return result
        return int(result.pid), _start_ticks(int(result.pid))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if breakaway_from_job:
        flags |= getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags,
                               close_fds=True)
    return process.pid, _start_ticks(process.pid)
