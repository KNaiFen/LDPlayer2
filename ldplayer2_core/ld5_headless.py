"""Ephemeral, zero-install-disk state for managed LD5 headless instances."""
from __future__ import annotations

import configparser
import json
import os
from pathlib import Path
import re
import subprocess
import time
from dataclasses import dataclass
from uuid import NAMESPACE_DNS, UUID, uuid5
import xml.etree.ElementTree as ET

from .config_recovery import atomic_write_bytes, serialize_json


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


def prepare_ephemeral_vbox(install_dir: Path, work_dir: Path, index: int, *, shared_system=None) -> HeadlessSpec:
    install_dir = Path(install_dir).resolve()
    source_dir = install_dir / "vms" / f"leidian{index}"
    source_vbox = source_dir / "leidian.vbox"
    if not source_vbox.is_file():
        source_vbox = source_dir / f"leidian{index}.vbox"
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
    for port, name in ((0, "system.vmdk"), (1, "data.vmdk")):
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
                        None)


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


def build_headless_env(kit, mode, work_dir: Path) -> dict[str, str]:
    values = dict(mode) if isinstance(mode, dict) else vars(mode)
    index = int(values.get("index", 0))
    work_dir = Path(work_dir).resolve()
    active = int(values.get("hidden_active_fps", 0))
    idle = int(values.get("hidden_idle_fps", 0))
    skip_present = bool(values.get("skip_minimized_present", False)) or active > 0 or idle > 0
    env = os.environ.copy()
    env.update({"pipeName": f"leidian{index}", "ANDROID_GLESv1_LIB": "<gles2_only_backend>",
                "LD_ANGLE_BACKEND": "vulkan", "LD_ANGLE_CACHE_DIR": str(work_dir / "angle-cache"),
                "LD_ANGLE_BLOB_CACHE": "1", "LD_ANGLE_DOWNSAMPLE_FORMAT": str(values.get("downsample_format", "16f")),
                "LD_ANGLE_ETC_TO_BC": str(int(bool(values.get("etc_to_bc", False)))),
                "LD_ANGLE_SKIP_MINIMIZED_PRESENT": str(int(skip_present)),
                "LD_ANGLE_HOST_SHM_CAPTURE": "1", "LD_ANGLE_HIDDEN_ACTIVE_FPS": str(active),
                "LD_ANGLE_HIDDEN_IDLE_FPS": str(idle),
                "LD_ANGLE_HIDDEN_IDLE_DELAY_MS": str(int(values.get("hidden_idle_delay_ms", 3000)))})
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
