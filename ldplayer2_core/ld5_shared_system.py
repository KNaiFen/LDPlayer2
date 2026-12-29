"""Managed read-only sharing of LD5 system.vmdk images."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
from typing import Any
from uuid import UUID
from enum import Enum

from .config_recovery import atomic_write_bytes, serialize_json
from .disk_maintenance import unlinked
from .ld5_headless import load_states

SECTOR = 512
GRAIN = 65536
GT_BYTES = 512 * 4
_EXTENT_RE = re.compile(r'^\s*(\w+)\s+(\d+)\s+(\w+)\s+"([^"]+)"(?:\s+(\d+))?\s*$')
_UUID_RE = re.compile(r'^\s*ddb\.uuid\.image\s*=\s*["\']([^"\']+)["\']', re.MULTILINE | re.IGNORECASE)


class SharedSystemVmdkReason(str, Enum):
    SOURCE_MISSING = "source_missing"
    INVALID_VMDK = "invalid_vmdk"
    UNSUPPORTED_VMDK_LAYOUT = "unsupported_vmdk_layout"
    UNCLEAN_SHUTDOWN = "unclean_shutdown"
    COMPRESSED_VMDK = "compressed_vmdk"
    SOURCE_UUID_UNREADABLE = "source_uuid_unreadable"
    COPY_FAILED = "copy_failed"
    UUID_ASSIGNMENT_FAILED = "uuid_assignment_failed"
    SHARED_UUID_INVALID = "shared_uuid_invalid"
    SHARED_COPY_INVALID = "shared_copy_invalid"
    NODE_DISK_MISSING = "node_disk_missing"
    NODE_DISK_SOURCE_ALIAS = "node_disk_source_alias"
    CAPACITY_MISMATCH = "capacity_mismatch"
    LOGICAL_CONTENT_MISMATCH = "logical_content_mismatch"
    NODE_DISK_CHANGED_DURING_AUDIT = "node_disk_changed_during_audit"


REASON_CODES = frozenset({
    SharedSystemVmdkReason.SOURCE_MISSING, SharedSystemVmdkReason.INVALID_VMDK,
    SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, SharedSystemVmdkReason.UNCLEAN_SHUTDOWN,
    SharedSystemVmdkReason.COMPRESSED_VMDK, SharedSystemVmdkReason.SOURCE_UUID_UNREADABLE,
    SharedSystemVmdkReason.COPY_FAILED, SharedSystemVmdkReason.UUID_ASSIGNMENT_FAILED,
    SharedSystemVmdkReason.SHARED_UUID_INVALID, SharedSystemVmdkReason.SHARED_COPY_INVALID,
    SharedSystemVmdkReason.NODE_DISK_MISSING, SharedSystemVmdkReason.NODE_DISK_SOURCE_ALIAS,
    SharedSystemVmdkReason.CAPACITY_MISMATCH,
    SharedSystemVmdkReason.LOGICAL_CONTENT_MISMATCH,
    SharedSystemVmdkReason.NODE_DISK_CHANGED_DURING_AUDIT,
})


class SharedSystemVmdkError(ValueError):
    def __init__(self, reason: str, detail: str = "") -> None:
        if reason not in REASON_CODES:
            raise ValueError(f"unknown shared system VMDK reason: {reason}")
        self.reason = reason
        super().__init__(detail or reason)


@dataclass(frozen=True)
class VmdkLogicalInfo:
    capacity_bytes: int
    logical_sha256: str
    vmdk_uuid: str


@dataclass(frozen=True)
class SharedSystemDiskSpec:
    path: Path
    uuid: str
    capacity_bytes: int
    logical_sha256: str
    version_id: str
    source_path: str
    source_uuid: str
    source_size_bytes: int
    source_mtime_ns: int
    prepared_at: str


def _normalize_uuid(value: str | None) -> str | None:
    value = (value or "").strip().strip("{}").strip()
    if not value:
        return None
    try:
        return str(UUID(value))
    except (ValueError, AttributeError):
        return None


def _read_exact(stream, offset: int, size: int) -> bytes:
    try:
        stream.seek(offset)
        data = stream.read(size)
    except OSError as error:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, str(error)) from error
    if len(data) != size:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "truncated VMDK metadata or data")
    return data


def inspect_vmdk(path: Path) -> VmdkLogicalInfo:
    """Validate an LD5 64 KiB monolithicSparse image and hash its logical bytes."""
    path = Path(path)
    try:
        stream = path.open("rb")
    except FileNotFoundError as error:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SOURCE_MISSING, str(path)) from error
    except OSError as error:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, str(error)) from error
    with stream:
        try:
            file_size = path.stat().st_size
        except OSError as error:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, str(error)) from error
        if file_size < SECTOR:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "VMDK header is truncated")
        header = _read_exact(stream, 0, SECTOR)
        (magic, version, flags, capacity_sectors, grain_sectors, descriptor_offset,
         descriptor_size, num_gtes, rgd_offset, gd_offset, overhead) = struct.unpack_from(
            "<4sIIQQQQIQQQ", header
        )
        if magic != b"KDMV":
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "invalid VMDK magic")
        if version != 1 or flags != 0x3 or grain_sectors != 128 or num_gtes != 512:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "unsupported sparse header")
        if header[72] != 0:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNCLEAN_SHUTDOWN, "VMDK was not cleanly closed")
        if struct.unpack_from("<H", header, 77)[0] != 0:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.COMPRESSED_VMDK, "compressed grains are unsupported")
        if capacity_sectors < 1 or descriptor_offset < 1 or descriptor_size < 1 or gd_offset < 1:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "invalid sparse header offsets")
        capacity_bytes = capacity_sectors * SECTOR
        descriptor_start, descriptor_end = descriptor_offset * SECTOR, (descriptor_offset + descriptor_size) * SECTOR
        if descriptor_end > file_size or descriptor_start < SECTOR:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "descriptor is outside the file")
        descriptor = _read_exact(stream, descriptor_start, descriptor_end - descriptor_start).split(b"\0", 1)[0]
        try:
            descriptor_text = descriptor.decode("ascii")
        except UnicodeDecodeError as error:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "descriptor is not ASCII") from error
        lines = [line for line in descriptor_text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        create_type = re.search(r'^\s*createType\s*=\s*["\']([^"\']+)["\']', descriptor_text,
                                re.MULTILINE | re.IGNORECASE)
        parent_cid = re.search(r"^\s*parentCID\s*=\s*([0-9a-f]+)\s*$", descriptor_text,
                               re.MULTILINE | re.IGNORECASE)
        extents = [_EXTENT_RE.match(line) for line in lines]
        extents = [match for match in extents if match]
        if (create_type is None or create_type.group(1) != "monolithicSparse" or parent_cid is None
                or parent_cid.group(1).casefold() != "ffffffff" or len(extents) != 1
                or len([line for line in lines if line.lstrip().startswith(("RW ", "RDONLY ", "NOACCESS "))]) != 1):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "descriptor must contain one extent")
        extent = extents[0]
        if extent.group(1) != "RW" or extent.group(3).upper() != "SPARSE" or extent.group(5) not in (None, "0"):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "descriptor extent is not monolithic sparse")
        extent_name = extent.group(4)
        if not extent_name or any(separator in extent_name for separator in ("/", "\\", ":")) or ".." in extent_name:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "descriptor extent name is not a single file name")
        extent_sectors = int(extent.group(2))
        if (extent_sectors < 1 or extent_sectors > capacity_sectors
                or (extent_sectors != capacity_sectors
                    and ((extent_sectors + grain_sectors - 1) // grain_sectors) * grain_sectors != capacity_sectors)):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "extent capacity differs from sparse header")
        if re.search(r"^\s*parentCID\s*=\s*(?!ffffffff\b)[0-9a-f]+", descriptor_text, re.MULTILINE | re.IGNORECASE) or re.search(
            r"^\s*parentFileNameHint\s*=", descriptor_text, re.MULTILINE | re.IGNORECASE
        ):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "differencing image is unsupported")
        uuid_match = _UUID_RE.search(descriptor_text)
        disk_uuid = _normalize_uuid(uuid_match.group(1) if uuid_match else None)
        if disk_uuid is None:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.SOURCE_UUID_UNREADABLE, "VMDK UUID is missing or invalid")

        grain_count = (capacity_bytes + GRAIN - 1) // GRAIN
        gt_count = (grain_count + num_gtes - 1) // num_gtes
        gd_bytes = gt_count * 4
        gd_start = gd_offset * SECTOR
        gd_sectors = (gd_bytes + SECTOR - 1) // SECTOR
        metadata_ranges: list[tuple[int, int]] = [(0, SECTOR), (descriptor_start, descriptor_end),
                                                   (gd_start, gd_start + gd_sectors * SECTOR)]
        if gd_start + gd_sectors * SECTOR > file_size:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "grain directory is truncated")
        rgd = None
        if rgd_offset:
            rgd_start = rgd_offset * SECTOR
            if rgd_start + gd_sectors * SECTOR > file_size:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "redundant grain directory is truncated")
            metadata_ranges.append((rgd_start, rgd_start + gd_sectors * SECTOR))
            rgd_raw = _read_exact(stream, rgd_start, gd_bytes)
            rgd = struct.unpack(f"<{gt_count}I", rgd_raw)
        gd_raw = _read_exact(stream, gd_start, gd_bytes)
        gd = struct.unpack(f"<{gt_count}I", gd_raw)
        gt_tables: list[tuple[int, ...] | None] = []
        for gt_sector in gd:
            if gt_sector == 0:
                gt_tables.append(None)
                continue
            gt_start = gt_sector * SECTOR
            if gt_start + GT_BYTES > file_size:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "grain table is truncated")
            metadata_ranges.append((gt_start, gt_start + GT_BYTES))
            raw_gt = _read_exact(stream, gt_start, GT_BYTES)
            gt_tables.append(struct.unpack("<512I", raw_gt))
        if rgd is not None:
            for gt_index, (rgt_sector, gt_table) in enumerate(zip(rgd, gt_tables)):
                if rgt_sector == 0:
                    if gt_table is not None:
                        raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT,
                                                    "redundant grain table is missing")
                    continue
                rgt_start = rgt_sector * SECTOR
                if rgt_start + GT_BYTES > file_size:
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK,
                                                "redundant grain table is truncated")
                metadata_ranges.append((rgt_start, rgt_start + GT_BYTES))
                rgt = struct.unpack("<512I", _read_exact(stream, rgt_start, GT_BYTES))
                if gt_table is None or rgt != gt_table:
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT,
                                                f"redundant grain table {gt_index} differs from primary")
        tail_entries = grain_count % num_gtes
        if tail_entries and gt_tables[-1] is not None and any(gt_tables[-1][tail_entries:]):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT,
                                        "grain table allocates data beyond logical capacity")
        metadata_ranges.sort()
        for previous, current in zip(metadata_ranges, metadata_ranges[1:]):
            if previous[1] > current[0]:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "metadata regions overlap")
        if overhead * SECTOR > file_size or overhead < 1:
            raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "invalid overhead boundary")
        if any(end > overhead * SECTOR for _start, end in metadata_ranges):
            raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT,
                                        "metadata extends beyond the overhead boundary")
        metadata_ranges_for_data = tuple(metadata_ranges)
        sha = hashlib.sha256()
        physical_grains: list[tuple[int, int]] = []
        sectors_per_grain = GRAIN // SECTOR
        last_extent_grain = (extent_sectors - 1) // sectors_per_grain
        for grain_index in range(grain_count):
            gt_index, gte_index = divmod(grain_index, num_gtes)
            gt = gt_tables[gt_index]
            grain_sector = gt[gte_index] if gt is not None else 0
            if extent_sectors < capacity_sectors and grain_index > last_extent_grain and grain_sector:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT,
                                            "grain table allocates data beyond descriptor extent")
            valid_bytes = min(GRAIN, capacity_bytes - grain_index * GRAIN)
            if grain_sector:
                grain_start = grain_sector * SECTOR
                grain_end = grain_start + GRAIN
                if grain_start < overhead * SECTOR or grain_end > file_size:
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "allocated grain is outside data area")
                if any(grain_start < end and start < grain_end for start, end in metadata_ranges_for_data):
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "grain overlaps metadata")
                if any(grain_start < end and start < grain_end for start, end in physical_grains):
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.UNSUPPORTED_VMDK_LAYOUT, "grains overlap")
                if extent_sectors < capacity_sectors and grain_index == last_extent_grain:
                    padding_start = grain_start + (extent_sectors * SECTOR - grain_index * GRAIN)
                    if _read_exact(stream, padding_start, grain_end - padding_start) != bytes(grain_end - padding_start):
                        raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK,
                                                    "descriptor extent padding is not zero")
                physical_grains.append((grain_start, grain_end))
                sha.update(_read_exact(stream, grain_start, valid_bytes))
            else:
                sha.update(bytes(valid_bytes))
        return VmdkLogicalInfo(capacity_bytes, sha.hexdigest(), disk_uuid)


def _install_hash(install_dir: Path) -> str:
    normalized = str(Path(install_dir).resolve()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write_bytes(path, serialize_json(value))


def _meta_spec(meta: dict[str, Any], meta_path: Path) -> SharedSystemDiskSpec:
    required = ("version_id", "source_path", "source_uuid", "source_size_bytes", "source_mtime_ns", "path",
                "uuid", "capacity_bytes", "logical_sha256", "prepared_at")
    if any(key not in meta for key in required):
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, "managed metadata is incomplete")
    uuid = _normalize_uuid(str(meta["uuid"]))
    source_uuid = _normalize_uuid(str(meta["source_uuid"]))
    if uuid is None:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_UUID_INVALID)
    if source_uuid is None:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SOURCE_UUID_UNREADABLE)
    source_path = str(meta["source_path"])
    if (not Path(source_path).is_absolute() or any(type(meta[key]) is not int or meta[key] < 0
                                                    for key in ("source_size_bytes", "source_mtime_ns"))
            or type(meta["capacity_bytes"]) is not int or meta["capacity_bytes"] < 1
            or not isinstance(meta["prepared_at"], str)):
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, "managed metadata values are invalid")
    path = Path(str(meta["path"]))
    if not path.is_file() or not path.is_absolute() or path.parent != meta_path.parent:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, "managed copy is missing or outside its version directory")
    try:
        unlinked(path)
    except ValueError as error:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, str(error)) from error
    version_id = str(meta["version_id"])
    if version_id != meta_path.parent.name or not re.fullmatch(r"[0-9a-f]{32}", version_id):
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, "managed version identity is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", str(meta["logical_sha256"])):
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, "managed logical digest is invalid")
    return SharedSystemDiskSpec(path, uuid, int(meta["capacity_bytes"]), str(meta["logical_sha256"]),
                                version_id, source_path, source_uuid,
                                int(meta["source_size_bytes"]), int(meta["source_mtime_ns"]), str(meta["prepared_at"]))


def _is_readonly(path: Path) -> bool:
    return not bool(path.stat().st_mode & stat.S_IWUSR)


def _existing_version(version_dir: Path, expected_hash: str | None = None) -> SharedSystemDiskSpec | None:
    meta_path = version_dir / "meta.json"
    meta = _read_json(meta_path)
    if meta is None:
        return None
    try:
        spec = _meta_spec(meta, meta_path)
        if expected_hash is not None:
            actual = inspect_vmdk(spec.path)
            if actual.logical_sha256 != expected_hash or actual.capacity_bytes != spec.capacity_bytes or actual.vmdk_uuid != spec.uuid:
                return None
        if not _is_readonly(spec.path):
            return None
        return spec
    except (OSError, ValueError, TypeError):
        return None


def _safe_remove_version(path: Path) -> None:
    try:
        for file in path.rglob("*"):
            if file.is_file():
                file.chmod(stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(path)
    except OSError:
        return


def _cleanup_old_versions(hash_dir: Path, current_version: str, work_dir: Path) -> None:
    referenced = set()
    for state in load_states(work_dir).values():
        disk_path = state.get("system_disk_path")
        if disk_path:
            referenced.add(Path(disk_path).parent.resolve())
    for version_dir in hash_dir.iterdir():
        if not version_dir.is_dir() or version_dir.name == current_version or version_dir.name.startswith(".staging-"):
            continue
        if (version_dir / "meta.json").is_file() and version_dir.resolve() not in referenced:
            _safe_remove_version(version_dir)


def _source_stat(source: Path) -> tuple[Path, os.stat_result]:
    try:
        unlinked(source)
        before = source.stat()
    except (OSError, ValueError) as error:
        raise SharedSystemVmdkError(SharedSystemVmdkReason.SOURCE_MISSING, str(source)) from error
    return source.resolve(), before


def _source_identity(source: Path, before: os.stat_result) -> tuple[Path, os.stat_result, VmdkLogicalInfo]:
    info = inspect_vmdk(source)
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise SharedSystemVmdkError(SharedSystemVmdkReason.INVALID_VMDK, "source changed while being read")
    return source.resolve(), after, info


async def prepare_shared_system_vmdk(kit, vboxmanage: Path, run) -> SharedSystemDiskSpec:
    """Prepare or reuse the managed read-only copy; expensive disk work runs off-loop."""
    install_dir = Path(kit.install)
    source = install_dir / "system.vmdk"
    hash_dir = Path(kit.work) / "shared" / _install_hash(install_dir)
    try:
        source_path, initial_stat = await asyncio.to_thread(_source_stat, source)
        hash_dir.mkdir(parents=True, exist_ok=True)
        current = _read_json(hash_dir / "current.json")
        if isinstance(current, dict) and isinstance(current.get("version_id"), str):
            current_dir = hash_dir / current["version_id"]
            existing = _existing_version(current_dir)
            if (existing is not None and existing.source_path == str(source_path)
                    and existing.source_size_bytes == initial_stat.st_size
                    and existing.source_mtime_ns == initial_stat.st_mtime_ns):
                (hash_dir / "last_error.json").unlink(missing_ok=True)
                await asyncio.to_thread(_cleanup_old_versions, hash_dir, existing.version_id, Path(kit.work))
                return existing

        source_path, source_stat, source_info = await asyncio.to_thread(_source_identity, source_path, initial_stat)

        version_id = hashlib.sha256(
            f"{source_path}:{source_stat.st_size}:{source_stat.st_mtime_ns}:{source_info.capacity_bytes}:"
            f"{source_info.logical_sha256}:{source_info.vmdk_uuid}".encode("utf-8")
        ).hexdigest()[:32]
        version_dir = hash_dir / version_id
        existing = await asyncio.to_thread(_existing_version, version_dir, source_info.logical_sha256)
        if existing is not None:
            _write_json(hash_dir / "current.json", {"version_id": version_id})
            (hash_dir / "last_error.json").unlink(missing_ok=True)
            await asyncio.to_thread(_cleanup_old_versions, hash_dir, version_id, Path(kit.work))
            return existing

        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=hash_dir))
        staging_disk = staging / "system.vmdk"
        try:
            try:
                await asyncio.to_thread(shutil.copyfile, source_path, staging_disk)
            except OSError as error:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.COPY_FAILED, str(error)) from error
            try:
                await run([str(vboxmanage), "internalcommands", "sethduuid", str(staging_disk)], timeout=15, log_output=False)
            except Exception as error:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.UUID_ASSIGNMENT_FAILED, str(error)) from error
            try:
                shared_info = await asyncio.to_thread(inspect_vmdk, staging_disk)
            except SharedSystemVmdkError as error:
                if error.reason == SharedSystemVmdkReason.SOURCE_UUID_UNREADABLE:
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_UUID_INVALID) from error
                raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID, str(error)) from error
            if shared_info.vmdk_uuid is None or shared_info.vmdk_uuid == source_info.vmdk_uuid:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_UUID_INVALID)
            if (shared_info.capacity_bytes, shared_info.logical_sha256) != (source_info.capacity_bytes, source_info.logical_sha256):
                raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID)
            try:
                staging_disk.chmod(stat.S_IREAD)
            except OSError as error:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.COPY_FAILED, str(error)) from error
            prepared_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            metadata = {
                "version_id": version_id, "source_path": str(source_path), "source_uuid": source_info.vmdk_uuid,
                "source_size_bytes": source_stat.st_size, "source_mtime_ns": source_stat.st_mtime_ns,
                "path": str((version_dir / "system.vmdk").resolve()), "uuid": shared_info.vmdk_uuid,
                "capacity_bytes": shared_info.capacity_bytes, "logical_sha256": shared_info.logical_sha256,
                "prepared_at": prepared_at,
            }
            _write_json(staging / "meta.json", metadata)
            try:
                os.replace(staging, version_dir)
            except OSError as error:
                existing = await asyncio.to_thread(_existing_version, version_dir, source_info.logical_sha256)
                if existing is None:
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.COPY_FAILED, str(error)) from error
            _write_json(hash_dir / "current.json", {"version_id": version_id})
            (hash_dir / "last_error.json").unlink(missing_ok=True)
            spec = await asyncio.to_thread(_existing_version, version_dir)
            if spec is None:
                raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID)
            await asyncio.to_thread(_cleanup_old_versions, hash_dir, version_id, Path(kit.work))
            return spec
        finally:
            if staging.exists():
                _safe_remove_version(staging)
    except OSError as source_error:
        error = SharedSystemVmdkError(SharedSystemVmdkReason.COPY_FAILED, str(source_error))
        hash_dir.mkdir(parents=True, exist_ok=True)
        _write_json(hash_dir / "last_error.json", {"reason": error.reason,
                                                       "recorded_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")})
        raise error from source_error
    except SharedSystemVmdkError as error:
        hash_dir.mkdir(parents=True, exist_ok=True)
        _write_json(hash_dir / "last_error.json", {"reason": error.reason,
                                                       "recorded_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")})
        raise


def check_node_compatibility(kit, node_id: int, shared: SharedSystemDiskSpec) -> dict[str, Any]:
    node_path = Path(kit.install) / "vms" / f"leidian{int(node_id)}" / "system.vmdk"
    if not node_path.is_file():
        return {"compatible": False, "reason": SharedSystemVmdkReason.NODE_DISK_MISSING, "node_logical_sha256": None}
    try:
        unlinked(node_path)
        before = node_path.stat()
    except (OSError, ValueError):
        return {"compatible": False, "reason": SharedSystemVmdkReason.NODE_DISK_MISSING, "node_logical_sha256": None}
    source_path = Path(kit.install) / "system.vmdk"
    if source_path.is_file() and before.st_nlink > 1 and os.path.samefile(node_path, source_path):
        return {"compatible": False, "reason": SharedSystemVmdkReason.NODE_DISK_SOURCE_ALIAS,
                "node_logical_sha256": None}
    cache_path = Path(kit.work) / "shared" / _install_hash(Path(kit.install)) / "compat_cache.json"
    cache = _read_json(cache_path) or {"entries": []}
    key = (str(node_path.resolve()), before.st_size, before.st_mtime_ns, shared.logical_sha256)
    for entry in cache.get("entries", []):
        if (entry.get("disk_path"), entry.get("disk_size_bytes"), entry.get("disk_mtime_ns"),
                entry.get("shared_logical_sha256")) == key:
            return {"compatible": entry["compatible"], "reason": entry["reason"],
                    "node_logical_sha256": entry["node_logical_sha256"], "entry": entry}
    try:
        info = inspect_vmdk(node_path)
        after = node_path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            reason, node_sha, compatible = SharedSystemVmdkReason.NODE_DISK_CHANGED_DURING_AUDIT, None, False
        elif info.capacity_bytes != shared.capacity_bytes:
            reason, node_sha, compatible = SharedSystemVmdkReason.CAPACITY_MISMATCH, info.logical_sha256, False
        elif info.logical_sha256 != shared.logical_sha256:
            reason, node_sha, compatible = SharedSystemVmdkReason.LOGICAL_CONTENT_MISMATCH, info.logical_sha256, False
        else:
            reason, node_sha, compatible = None, info.logical_sha256, True
    except SharedSystemVmdkError as error:
        try:
            after = node_path.stat()
        except OSError:
            after = None
        if after is None or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            reason = SharedSystemVmdkReason.NODE_DISK_CHANGED_DURING_AUDIT
        else:
            reason = (SharedSystemVmdkReason.NODE_DISK_MISSING if error.reason == SharedSystemVmdkReason.SOURCE_MISSING
                      else error.reason)
        node_sha, compatible = None, False
    entry = {"node_id": int(node_id), "disk_path": key[0], "disk_size_bytes": key[1], "disk_mtime_ns": key[2],
             "shared_logical_sha256": shared.logical_sha256, "compatible": compatible, "reason": reason,
             "node_logical_sha256": node_sha, "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    if reason != SharedSystemVmdkReason.NODE_DISK_CHANGED_DURING_AUDIT:
        entries = [item for item in cache.get("entries", []) if not (
            item.get("disk_path") == key[0] and item.get("shared_logical_sha256") == shared.logical_sha256)]
        entries.append(entry)
        _write_json(cache_path, {"entries": entries})
    return {"compatible": compatible, "reason": reason, "node_logical_sha256": node_sha, "entry": entry}


def inspect_shared_system_vmdk(kit, active_nodes: set[int] | None = None) -> dict[str, Any]:
    """Read metadata, existing cache rows and state files only; never hashes or writes VMDKs."""
    hash_dir = Path(kit.work) / "shared" / _install_hash(Path(kit.install))
    current = _read_json(hash_dir / "current.json")
    shared = None
    shared_hash = None
    if isinstance(current, dict) and isinstance(current.get("version_id"), str):
        meta_path = hash_dir / current["version_id"] / "meta.json"
        meta = _read_json(meta_path)
        if meta is not None:
            try:
                spec = _meta_spec(meta, meta_path)
                if not _is_readonly(spec.path):
                    raise SharedSystemVmdkError(SharedSystemVmdkReason.SHARED_COPY_INVALID,
                                                "managed copy is not read-only")
                shared = {"version_id": spec.version_id, "source_path": spec.source_path, "source_uuid": spec.source_uuid,
                          "source_size_bytes": spec.source_size_bytes, "source_mtime_ns": spec.source_mtime_ns,
                          "path": str(spec.path), "uuid": spec.uuid, "capacity_bytes": spec.capacity_bytes,
                          "logical_sha256": spec.logical_sha256, "prepared_at": spec.prepared_at}
                shared_hash = spec.logical_sha256
            except (OSError, ValueError, TypeError):
                shared = None
    error_obj = _read_json(hash_dir / "last_error.json")
    preparation_error = error_obj.get("reason") if isinstance(error_obj, dict) and error_obj.get("reason") in REASON_CODES else None
    instances = []
    for node_id, state in sorted(load_states(kit.work).items()):
        if active_nodes is not None and node_id not in active_nodes:
            continue
        mode = state.get("system_disk_mode") if state.get("system_disk_mode") in ("shared_readonly", "own_normal") else "unknown"
        instances.append({"node_id": node_id, "mode": mode, "path": state.get("system_disk_path"),
                          "uuid": _normalize_uuid(state.get("system_disk_uuid")),
                          "fallback_reason": state.get("system_disk_fallback_reason") if state.get("system_disk_fallback_reason") in REASON_CODES else None})
    counts = {"shared_readonly": 0, "own_normal": 0, "unknown": 0}
    for item in instances:
        counts[item["mode"]] += 1
    raw_cache = _read_json(hash_dir / "compat_cache.json") or {}
    cache_entries = [item for item in raw_cache.get("entries", []) if shared_hash and item.get("shared_logical_sha256") == shared_hash]
    cache = {"cached": len(cache_entries), "compatible": sum(item.get("compatible") is True for item in cache_entries),
             "incompatible": sum(item.get("compatible") is False for item in cache_entries),
             "entries": cache_entries}
    return {"shared": shared, "preparation_error": preparation_error,
            "runtime": {**counts, "instances": instances}, "cache": cache}
