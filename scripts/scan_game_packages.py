#!/usr/bin/env python3
"""Read-only audit script: inspect installed third-party / game packages across LDPlayer 5 instances.

Designed to quickly audit a fleet (e.g. 70+ nodes) for multi-channel game packages such as:
  com.tanyu.cjhwy, com.tanyu.cjhwy.aligames, com.tanyu.cjhwy.m4399
and detect nodes that have multiple game packages installed simultaneously (or none).

Read modes:
- Offline VMDK read-only (default for stopped VMs): reads /data/system/packages.xml and
  /data/app directly from vms/leidian<N>/data.vmdk in ~30 ms per VM without booting VMs
  or writing a single byte.
- Online ADB read-only: queries `pm list packages -3` for currently running VMs (or for all
  targets when --adb-only is set; optionally boots offline VMs when --auto-boot is passed).
"""

from __future__ import annotations

import argparse
import array
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import struct
import sys
import xml.etree.ElementTree as ET
from typing import Any

# Allow running directly as `python scripts/scan_game_packages.py` from repo root or anywhere.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.migrate_launcher_icon_slot import (
    AdbClient,
    LdConsoleController,
    parse_indices,
    resolve_adb_exe,
    resolve_ldconsole_exe,
    run_with_auto_boot,
)


SECTOR = 512
GRAIN = 65536
GT_BYTES = 512 * 4
DEFAULT_GAME_PATTERNS = (
    "com.tanyu.cjhwy",
    "com.tanyu.cjhwy.*",
    "com.tanyu.*",
)
DEFAULT_EXCLUDED_PACKAGES = frozenset({
    "com.github.shadowsocks",
    "com.xxexecutor.app",
    "com.FATQWA.ASRTQAW",
    "com.lonelycatgames.Xplore",
})
_PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
_DATA_APP_DIR_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)-[A-Za-z0-9_=+-]+$")


class SparseVmdkReader:
    """Minimal read-only reader for LDPlayer 5 monolithicSparse VMDKs (64 KiB grains)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fp = self.path.open("rb")
        try:
            hdr = self._read_raw(0, SECTOR)
            if len(hdr) < SECTOR:
                raise ValueError("VMDK 文件头长度不足")
            magic, version, _flags, cap, grain, _desc, _desc_sz, entries, _rgd, gd, _overhead = (
                struct.unpack_from("<4sIIQQQQIQQQ", hdr)
            )
            if magic != b"KDMV" or version != 1 or grain != 128 or entries != 512:
                raise ValueError(f"不支持的 VMDK 头格式（magic={magic!r}, version={version}, grain={grain}）")
            self.unclean_shutdown = hdr[72] != 0
            self.capacity = cap * SECTOR
            self.entries = entries
            total_grains = (self.capacity + GRAIN - 1) // GRAIN
            num_gts = (total_grains + entries - 1) // entries
            self._gd = array.array("I", self._read_raw(gd * SECTOR, num_gts * 4))
            if sys.byteorder != "little":
                self._gd.byteswap()
            self._gt_cache: dict[int, array.array | None] = {}
        except Exception:
            self._fp.close()
            raise

    def __enter__(self) -> SparseVmdkReader:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._fp.close()

    def _read_raw(self, offset: int, size: int) -> bytes:
        self._fp.seek(offset)
        return self._fp.read(size)

    def read_virtual(self, offset: int, size: int) -> bytes:
        if offset < 0 or size < 0 or offset + size > self.capacity:
            raise ValueError(f"VMDK 虚拟偏移越界：offset={offset}, size={size}")
        out = bytearray()
        while size > 0:
            gidx, within = divmod(offset, GRAIN)
            take = min(size, GRAIN - within)
            gt_i, gte_i = divmod(gidx, self.entries)
            if gt_i not in self._gt_cache:
                gt_sec = self._gd[gt_i] if gt_i < len(self._gd) else 0
                if gt_sec:
                    gt = array.array("I", self._read_raw(gt_sec * SECTOR, GT_BYTES))
                    if sys.byteorder != "little":
                        gt.byteswap()
                    self._gt_cache[gt_i] = gt
                else:
                    self._gt_cache[gt_i] = None
            gt = self._gt_cache[gt_i]
            sec = gt[gte_i] if gt is not None else 0
            if sec:
                out += self._read_raw(sec * SECTOR + within, take)
            else:
                out += bytes(take)
            offset += take
            size -= take
        return bytes(out)


class Ext4ReadOnly:
    """Minimal read-only ext4 file/directory reader for extracting Android package metadata."""

    def __init__(self, vmdk: SparseVmdkReader, base_offset: int) -> None:
        self.vmdk = vmdk
        self.base = base_offset
        sb = vmdk.read_virtual(base_offset + 1024, 1024)
        if struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
            raise ValueError("目标分区不是有效的 ext4 文件系统")
        self.bs = 1024 << struct.unpack_from("<I", sb, 0x18)[0]
        self.inodes_per_group = struct.unpack_from("<I", sb, 0x28)[0]
        self.inode_size = struct.unpack_from("<H", sb, 0x58)[0]
        incompat = struct.unpack_from("<I", sb, 0x60)[0]
        self.needs_recovery = bool(incompat & 0x04)
        self.desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if (incompat & 0x80) else 32
        self.gdt_block = 2 if self.bs == 1024 else 1

    def read_block(self, block_no: int) -> bytes:
        return self.vmdk.read_virtual(self.base + block_no * self.bs, self.bs)

    def read_inode(self, ino: int) -> bytes:
        grp, idx = divmod(ino - 1, self.inodes_per_group)
        gd = self.vmdk.read_virtual(self.base + self.gdt_block * self.bs + grp * self.desc_size, self.desc_size)
        itable_lo = struct.unpack_from("<I", gd, 8)[0]
        itable_hi = struct.unpack_from("<I", gd, 0x28)[0] if self.desc_size >= 64 else 0
        itable_blk = itable_lo | (itable_hi << 32)
        return self.vmdk.read_virtual(self.base + itable_blk * self.bs + idx * self.inode_size, self.inode_size)

    def _collect_extents(self, node_bytes: bytes, block_map: dict[int, int]) -> None:
        magic, entries, _max_entries, depth = struct.unpack_from("<HHHH", node_bytes, 0)
        if magic != 0xF30A:
            raise ValueError(f"ext4 extent 魔数无效：{magic:#x}")
        if depth == 0:
            for i in range(entries):
                ee_block, ee_len, ee_start_hi, ee_start_lo = struct.unpack_from("<IHHI", node_bytes, 12 + i * 12)
                if ee_len & 0x8000:
                    continue
                phys = ee_start_lo | (ee_start_hi << 32)
                for k in range(ee_len & 0x7FFF):
                    block_map[ee_block + k] = phys + k
        else:
            for i in range(entries):
                _ei_block, ei_leaf_lo, ei_leaf_hi = struct.unpack_from("<IIH", node_bytes, 12 + i * 12)
                leaf_blk = ei_leaf_lo | (ei_leaf_hi << 32)
                self._collect_extents(self.read_block(leaf_blk), block_map)

    def read_inode_data(self, ino: int) -> bytes:
        raw = self.read_inode(ino)
        mode = struct.unpack_from("<H", raw, 0)[0]
        size_lo = struct.unpack_from("<I", raw, 4)[0]
        size_hi = struct.unpack_from("<I", raw, 0x6C)[0] if (mode & 0xF000) == 0x8000 else 0
        size = size_lo | (size_hi << 32)
        flags = struct.unpack_from("<I", raw, 0x20)[0]
        iblock = raw[0x28:0x28 + 60]
        nblks = (size + self.bs - 1) // self.bs
        if flags & 0x80000:
            block_map: dict[int, int] = {}
            self._collect_extents(iblock, block_map)
            buf = bytearray()
            for blk_idx in range(nblks):
                phys = block_map.get(blk_idx)
                buf += self.read_block(phys) if phys else bytes(self.bs)
            return bytes(buf[:size])
        ptrs = list(struct.unpack_from("<15I", iblock))
        blocks: list[int] = list(ptrs[:12])
        if ptrs[12]:
            blocks.extend(struct.unpack(f"<{self.bs // 4}I", self.read_block(ptrs[12])))
        if ptrs[13] and len(blocks) < nblks:
            for ind_blk in struct.unpack(f"<{self.bs // 4}I", self.read_block(ptrs[13])):
                if not ind_blk:
                    blocks.extend([0] * (self.bs // 4))
                else:
                    blocks.extend(struct.unpack(f"<{self.bs // 4}I", self.read_block(ind_blk)))
                if len(blocks) >= nblks:
                    break
        buf = bytearray()
        for blk_idx in range(nblks):
            phys = blocks[blk_idx] if blk_idx < len(blocks) else 0
            buf += self.read_block(phys) if phys else bytes(self.bs)
        return bytes(buf[:size])

    def list_dir(self, ino: int) -> dict[str, tuple[int, int]]:
        data = self.read_inode_data(ino)
        pos = 0
        entries: dict[str, tuple[int, int]] = {}
        while pos + 8 <= len(data):
            e_ino, rec_len, name_len, ftype = struct.unpack_from("<IHBB", data, pos)
            if rec_len < 8 or pos + rec_len > len(data):
                break
            if e_ino != 0 and name_len > 0:
                name = data[pos + 8:pos + 8 + name_len].decode("utf-8", errors="replace")
                entries[name] = (e_ino, ftype)
            pos += rec_len
        return entries

    def lookup(self, path: str) -> int | None:
        ino = 2
        for part in [p for p in path.split("/") if p]:
            children = self.list_dir(ino)
            if part not in children:
                return None
            ino = children[part][0]
        return ino


def _find_data_ext4_partitions(vmdk: SparseVmdkReader) -> list[int]:
    """Return candidate byte offsets of ext4 partitions inside a data.vmdk (largest first)."""
    sb0 = vmdk.read_virtual(1024, 1024)
    if struct.unpack_from("<H", sb0, 0x38)[0] == 0xEF53:
        return [0]
    mbr = vmdk.read_virtual(0, 512)
    candidates: list[tuple[int, int]] = []
    for i in range(4):
        off = 446 + i * 16
        lba, secs = struct.unpack_from("<II", mbr, off + 8)
        if not lba or not secs:
            continue
        base = lba * SECTOR
        if base + 2048 > vmdk.capacity:
            continue
        sb = vmdk.read_virtual(base + 1024, 1024)
        if struct.unpack_from("<H", sb, 0x38)[0] == 0xEF53:
            candidates.append((secs, base))
    candidates.sort(reverse=True)
    return [base for _, base in candidates]


def parse_packages_xml_third_party(xml_bytes: bytes) -> list[str]:
    """Extract sorted third-party (/data/app/) package names from Android packages.xml."""
    root = ET.fromstring(xml_bytes)
    packages: set[str] = set()
    for elem in root.findall("package"):
        name = (elem.attrib.get("name") or "").strip()
        code_path = (elem.attrib.get("codePath") or "").strip()
        if name and _PKG_RE.fullmatch(name) and code_path.startswith("/data/app/"):
            packages.add(name)
    return sorted(packages)


def parse_data_app_dir_entries(names: list[str]) -> list[str]:
    """Extract sorted package names from /data/app directory names like com.tanyu.cjhwy-1."""
    packages: set[str] = set()
    for name in names:
        if name in (".", ".."):
            continue
        match = _DATA_APP_DIR_RE.match(name)
        if match:
            packages.add(match.group(1))
        elif _PKG_RE.fullmatch(name):
            packages.add(name)
    return sorted(packages)


def read_packages_from_vmdk(vmdk_path: Path) -> dict[str, Any]:
    """Read third-party packages from a stopped VM's data.vmdk without writing anything."""
    with SparseVmdkReader(vmdk_path) as vmdk:
        bases = _find_data_ext4_partitions(vmdk)
        if not bases:
            raise ValueError("data.vmdk 中未找到有效 ext4 分区")
        last_error: Exception | None = None
        for base in bases:
            try:
                ext4 = Ext4ReadOnly(vmdk, base)
                app_ino = ext4.lookup("app")
                px_ino = ext4.lookup("system/packages.xml") or ext4.lookup("system/packages-backup.xml")
                if app_ino is None and px_ino is None:
                    continue
                packages_from_xml: list[str] | None = None
                packages_from_app: list[str] = []
                warnings: list[str] = []
                if vmdk.unclean_shutdown:
                    warnings.append("vmdk_unclean_shutdown_flag")
                if ext4.needs_recovery:
                    warnings.append("ext4_journal_needs_recovery")
                if app_ino is not None:
                    packages_from_app = parse_data_app_dir_entries(list(ext4.list_dir(app_ino).keys()))
                if px_ino is not None:
                    try:
                        packages_from_xml = parse_packages_xml_third_party(ext4.read_inode_data(px_ino))
                    except Exception as xml_err:
                        warnings.append(f"packages_xml_parse_failed:{xml_err}")
                packages = packages_from_xml if packages_from_xml is not None else packages_from_app
                if packages_from_xml is not None and packages_from_app:
                    if set(packages_from_xml) != set(packages_from_app):
                        warnings.append("packages_xml_and_data_app_differ")
                return {
                    "source": "vmdk_offline",
                    "packages": packages,
                    "data_app_packages": packages_from_app,
                    "warnings": warnings,
                }
            except Exception as err:
                last_error = err
        raise ValueError(f"未能定位 Android /data 分区：{last_error}")


def parse_pm_list_packages(output: str) -> list[str]:
    packages: set[str] = set()
    for line in output.splitlines():
        text = line.strip()
        if text.startswith("package:"):
            pkg = text[len("package:"):].strip()
            if pkg and _PKG_RE.fullmatch(pkg):
                packages.add(pkg)
    return sorted(packages)


def match_game_packages(
    installed: list[str],
    patterns: tuple[str, ...],
    *,
    excluded_for_wildcard: frozenset[str] = DEFAULT_EXCLUDED_PACKAGES,
) -> list[str]:
    installed_set = set(installed)
    sorted_installed = sorted(installed_set)
    matched: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        if "*" not in pattern:
            if pattern in installed_set and pattern not in seen:
                seen.add(pattern)
                matched.append(pattern)
        else:
            for pkg in sorted_installed:
                if pkg in excluded_for_wildcard or pkg in seen:
                    continue
                if fnmatchcase(pkg, pattern):
                    seen.add(pkg)
                    matched.append(pkg)
    return matched


def discover_indices_from_install_dir(install_dir: Path, config_json: Path | None = None) -> list[int]:
    if config_json and config_json.is_file():
        data = json.loads(config_json.read_text(encoding="utf-8-sig"))
        nodes = data.get("nodes") or []
        indices = sorted({int(item["id"]) for item in nodes if isinstance(item, dict) and "id" in item})
        if indices:
            return indices
    vms_dir = install_dir / "vms"
    indices_set: set[int] = set()
    if vms_dir.is_dir():
        for entry in vms_dir.iterdir():
            match = re.fullmatch(r"leidian(\d+)", entry.name, re.IGNORECASE)
            if match and entry.is_dir() and (entry / "data.vmdk").is_file():
                idx = int(match.group(1))
                if idx > 0:
                    indices_set.add(idx)
    return sorted(indices_set)


def parse_patterns_arg(raw: str) -> tuple[str, ...]:
    tokens: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,，\r\n]+", raw.strip()):
        tok = part.strip()
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    if not tokens:
        raise ValueError("patterns 不能为空")
    return tuple(tokens)


def scan_single_node(
    index: int,
    *,
    install_dir: Path,
    patterns: tuple[str, ...],
    mode: str,
    running_map: dict[int, bool],
    adb_exe: str | None,
    adb_port: int | None,
    controller: LdConsoleController | None,
    auto_boot: bool,
    boot_timeout: float,
) -> dict[str, Any]:
    label = f"vm{index}"
    serial = f"127.0.0.1:{5555 + 2 * index}"
    vmdk_path = install_dir / "vms" / f"leidian{index}" / "data.vmdk"
    is_running = running_map.get(index, False)

    def _query_adb(client: AdbClient) -> dict[str, Any]:
        client.connect()
        out = client.shell("pm list packages -3", timeout=15)
        pkgs = parse_pm_list_packages(out)
        return {"source": "adb_online", "packages": pkgs, "warnings": []}

    try:
        info: dict[str, Any]
        if mode == "adb" or (mode == "auto" and is_running):
            if not adb_exe:
                return {
                    "node_id": index,
                    "target": label,
                    "status": "in_use_running",
                    "matched_games": [],
                    "third_party_packages": [],
                    "note": "实例正在运行，未配置本地 adb.exe，请在本机通过 ADB 查询",
                }
            client = AdbClient(adb_exe, serial, adb_port=adb_port)
            if auto_boot and controller is not None and not is_running:
                info = run_with_auto_boot(
                    controller,
                    client,
                    index,
                    label,
                    boot_timeout=boot_timeout,
                    hide=True,
                    worker=_query_adb,
                )
            else:
                info = _query_adb(client)
        else:
            if not vmdk_path.is_file():
                return {
                    "node_id": index,
                    "target": label,
                    "status": "missing_vmdk",
                    "matched_games": [],
                    "third_party_packages": [],
                    "error": f"缺少磁盘文件：{vmdk_path}",
                }
            try:
                info = read_packages_from_vmdk(vmdk_path)
            except PermissionError:
                if mode == "auto" and adb_exe:
                    client = AdbClient(adb_exe, serial, adb_port=adb_port)
                    info = _query_adb(client)
                else:
                    return {
                        "node_id": index,
                        "target": label,
                        "status": "in_use_running",
                        "matched_games": [],
                        "third_party_packages": [],
                        "note": "data.vmdk 正被运行中的模拟器占用（跳过离线读取）",
                    }

        packages = info["packages"]
        matched = match_game_packages(packages, patterns)
        if len(matched) == 1:
            status = "single_match"
        elif len(matched) > 1:
            status = "multi_match"
        else:
            status = "no_match"
        return {
            "node_id": index,
            "target": label,
            "status": status,
            "source": info.get("source"),
            "matched_games": matched,
            "third_party_packages": packages,
            "warnings": info.get("warnings", []),
        }
    except Exception as error:
        return {
            "node_id": index,
            "target": label,
            "status": "error",
            "matched_games": [],
            "third_party_packages": [],
            "error": str(error),
        }


def build_summary(results: list[dict[str, Any]], patterns: tuple[str, ...]) -> dict[str, Any]:
    by_status = Counter(r["status"] for r in results)
    by_channel: dict[str, list[int]] = {}
    multi_nodes: list[dict[str, Any]] = []
    no_match_nodes: list[dict[str, Any]] = []
    running_skipped: list[int] = []
    error_nodes: list[dict[str, Any]] = []

    for row in results:
        st = row["status"]
        nid = row["node_id"]
        if st == "single_match":
            pkg = row["matched_games"][0]
            by_channel.setdefault(pkg, []).append(nid)
        elif st == "multi_match":
            multi_nodes.append({"node_id": nid, "matched_games": row["matched_games"]})
        elif st == "no_match":
            no_match_nodes.append({"node_id": nid, "third_party_packages": row["third_party_packages"]})
        elif st == "in_use_running":
            running_skipped.append(nid)
        elif st in ("error", "missing_vmdk"):
            error_nodes.append({"node_id": nid, "error": row.get("error", "")})

    return {
        "total_nodes": len(results),
        "patterns": list(patterns),
        "counts": dict(by_status),
        "by_channel": {pkg: {"count": len(ids), "node_ids": sorted(ids)} for pkg, ids in sorted(by_channel.items())},
        "multi_match_nodes": multi_nodes,
        "no_match_nodes": no_match_nodes,
        "in_use_running_nodes": sorted(running_skipped),
        "error_nodes": error_nodes,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "只读巡检脚本：扫描雷电 5 全部节点已安装的游戏渠道服包名，排查是否存在单节点装有多个渠道服的情况。"
            "停机节点默认直接只读解析 data.vmdk（几十毫秒/台，零开机零写盘）；运行中节点走 ADB pm list packages -3。"
        )
    )
    parser.add_argument("--install-dir", required=True, help="雷电安装目录（例如 D:\\Game\\LEIDIAN\\LDPlayer4）")
    parser.add_argument("--config-json", help="可选 LDPlyaer2 config.json 路径（用于读取已配置的节点 ID 列表）")
    parser.add_argument("--indices", help="显式指定节点列表或区间，例如 1-71,73（留空自动发现全部节点）")
    parser.add_argument(
        "--patterns",
        default=", ".join(DEFAULT_GAME_PATTERNS),
        help="待匹配的游戏包名/通配符列表，逗号分隔（默认匹配官服/9you/4399 及 com.tanyu.*）",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "vmdk", "adb"),
        default="auto",
        help="auto=运行中走ADB/停机直读VMDK（默认）；vmdk=纯离线直读VMDK；adb=强制走ADB",
    )
    parser.add_argument("--adb", help="显式指定 adb.exe 路径")
    parser.add_argument("--adb-port", type=int, help="可选 ADB 服务端口")
    parser.add_argument("--auto-boot", action="store_true", help="仅在 --mode adb 下生效：自动拉起停机节点查询后再优雅关机")
    parser.add_argument("--concurrency", type=int, default=4, help="并发扫描线程数（默认 4）")
    parser.add_argument("--boot-timeout", type=float, default=90.0, help="--auto-boot 等待启动超时秒数（默认 90）")
    parser.add_argument("--json", action="store_true", dest="json_output", help="输出完整 JSON 明细（默认输出精简中文摘要 + 异常列表）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    install_dir = Path(args.install_dir)
    config_json = Path(args.config_json) if args.config_json else None
    patterns = parse_patterns_arg(args.patterns)

    if args.indices:
        indices = parse_indices(args.indices)
    else:
        indices = discover_indices_from_install_dir(install_dir, config_json=config_json)
    if not indices:
        print("错误：未发现任何可扫描节点，请检查 --install-dir / --indices", file=sys.stderr)
        return 2

    adb_exe: str | None = None
    controller: LdConsoleController | None = None
    running_map: dict[int, bool] = {}

    if args.mode in ("auto", "adb"):
        try:
            adb_exe = resolve_adb_exe(str(install_dir), args.adb)
        except FileNotFoundError:
            if args.mode == "adb":
                raise
            adb_exe = None
        if adb_exe:
            try:
                ldconsole_exe = resolve_ldconsole_exe(str(install_dir), adb_exe)
                controller = LdConsoleController(ldconsole_exe)
                from scripts.migrate_launcher_icon_slot import parse_ldconsole_list2_running
                running_map = parse_ldconsole_list2_running(controller._run("list2", timeout=15))
            except Exception:
                controller = None
                running_map = {}

    workers = max(1, min(args.concurrency, len(indices)))
    ordered: list[dict[str, Any] | None] = [None] * len(indices)

    def _scan(idx: int) -> dict[str, Any]:
        return scan_single_node(
            idx,
            install_dir=install_dir,
            patterns=patterns,
            mode=args.mode,
            running_map=running_map,
            adb_exe=adb_exe,
            adb_port=args.adb_port,
            controller=controller,
            auto_boot=args.auto_boot,
            boot_timeout=args.boot_timeout,
        )

    if workers == 1:
        for pos, idx in enumerate(indices):
            ordered[pos] = _scan(idx)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fmap = {pool.submit(_scan, idx): pos for pos, idx in enumerate(indices)}
            for fut in as_completed(fmap):
                ordered[fmap[fut]] = fut.result()

    results = [r for r in ordered if r is not None]
    summary = build_summary(results, patterns)

    if args.json_output:
        print(json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2))
    else:
        print(f"扫描完成：共 {summary['total_nodes']} 个节点（模式：{args.mode}）")
        print("渠道服分布（单包匹配）：")
        for pkg, info in summary["by_channel"].items():
            ids_str = ", ".join(str(i) for i in info["node_ids"])
            print(f"  - {pkg} ({info['count']} 台): [{ids_str}]")
        if summary["multi_match_nodes"]:
            print(f"⚠ 发现多服并存节点（{len(summary['multi_match_nodes'])} 台）：")
            for item in summary["multi_match_nodes"]:
                print(f"  - 节点 {item['node_id']}: {', '.join(item['matched_games'])}")
        else:
            print("✔ 未发现任何单节点同时安装多个渠道服的情况")
        if summary["no_match_nodes"]:
            print(f"⚠ 未匹配到游戏包的节点（{len(summary['no_match_nodes'])} 台）：")
            for item in summary["no_match_nodes"]:
                print(f"  - 节点 {item['node_id']}: 第三方包={item['third_party_packages']}")
        if summary["in_use_running_nodes"]:
            print(f"ℹ 运行中跳过离线直读（{len(summary['in_use_running_nodes'])} 台）：{summary['in_use_running_nodes']}")
        if summary["error_nodes"]:
            print(f"✖ 扫描出错节点（{len(summary['error_nodes'])} 台）：")
            for item in summary["error_nodes"]:
                print(f"  - 节点 {item['node_id']}: {item['error']}")

    return 1 if summary["error_nodes"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
