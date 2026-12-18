"""Preserve LDPlayer boot scripts while one instance is under maintenance."""

from __future__ import annotations

import base64
from hashlib import sha256
import json
from pathlib import Path

from .config_recovery import atomic_write_bytes, serialize_json


class RecordError(RuntimeError):
    pass


class OperationRecords:
    def __init__(self, ldconsole: str, recovery_path: Path, *, records_dir: Path | None = None) -> None:
        self.directory = (
            records_dir if records_dir is not None
            else Path(ldconsole).resolve().parent / "vms" / "operationRecords"
        )
        self.recovery_path = recovery_path

    def _scan(self) -> tuple[dict, list[tuple[Path, bytes, bytes]]]:
        errors = []
        records = []
        play_on_boot = []
        try:
            paths = sorted(self.directory.iterdir())
        except OSError as error:
            paths = []
            errors.append(f"cannot scan operationRecords ({type(error).__name__})")
        for path in paths:
            if path.suffix.lower() != ".record" or path.is_dir():
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    raise ValueError("not a regular record")
                original = path.read_bytes()
                raw = json.loads(original.decode("utf-8-sig"))
                flag = raw["recordInfo"]["playOnBoot"]
                if type(flag) is not bool:
                    raise ValueError("playOnBoot must be boolean")
                if flag:
                    play_on_boot.append(path.name)
                    raw["recordInfo"]["playOnBoot"] = False
                records.append((path, original, serialize_json(raw) if flag else original))
            except (OSError, ValueError, TypeError, KeyError) as error:
                errors.append(f"{path.name}: invalid record or recordInfo.playOnBoot ({type(error).__name__})")
        if not records:
            errors.append("no recognizable operation records")
        return {
            "ok": not errors, "dir": str(self.directory),
            "play_on_boot_files": play_on_boot, "errors": errors,
        }, records

    def status(self) -> dict:
        return self._scan()[0]

    def _save(self, manifest: dict) -> None:
        atomic_write_bytes(self.recovery_path, serialize_json(manifest))

    def load(self, core_id: str) -> dict | None:
        try:
            data = self.recovery_path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            raw = json.loads(data)
            if (raw["schema_version"] != 1 or raw["core_id"] != core_id
                    or raw["state"] not in ("active", "conflict")
                    or type(raw["node_id"]) is not int or raw["node_id"] < 0
                    or not isinstance(raw["job_id"], str)
                    or type(raw["launched_by_maintenance"]) is not bool
                    or (raw["conflict_reason"] is not None and not isinstance(raw["conflict_reason"], str))
                    or not isinstance(raw["records"], list) or not raw["records"]):
                raise ValueError
            names = set()
            for record in raw["records"]:
                name = record["filename"]
                if (not isinstance(name, str) or any(c in name for c in "/\\:")
                        or Path(name).suffix.lower() != ".record" or name in names
                        or sha256(base64.b64decode(record["original_b64"], validate=True)).hexdigest()
                        != record["original_sha256"]
                        or not isinstance(record["modified_sha256"], str)
                        or len(record["modified_sha256"]) != 64):
                    raise ValueError
                names.add(name)
        except (ValueError, TypeError, KeyError):
            raise RecordError("invalid binding recovery manifest") from None
        return raw

    def disable(self, *, job_id: str, core_id: str, node_id: int) -> dict:
        if self.load(core_id) is not None:
            raise RecordError("unfinished binding recovery")
        status, records = self._scan()
        if not status["ok"]:
            raise RecordError("; ".join(status["errors"]))
        manifest = {
            "schema_version": 1, "job_id": job_id, "core_id": core_id, "node_id": node_id,
            "launched_by_maintenance": False, "state": "active", "conflict_reason": None,
            "records": [{
                "filename": path.name, "original_sha256": sha256(original).hexdigest(),
                "modified_sha256": sha256(modified).hexdigest(),
                "original_b64": base64.b64encode(original).decode("ascii"),
            } for path, original, modified in records],
        }
        self._save(manifest)
        for path, original, modified in records:
            if path.is_symlink() or path.read_bytes() != original:
                raise RecordError(f"{path.name}: changed before disabling the boot script")
            if modified != original:
                atomic_write_bytes(path, modified)
                if path.read_bytes() != modified:
                    raise RecordError(f"{path.name}: boot script write could not be verified")
        return manifest

    def mark_launch(self, manifest: dict) -> None:
        self._save({**manifest, "launched_by_maintenance": True})
        manifest["launched_by_maintenance"] = True

    def restore(self, manifest: dict) -> None:
        errors = []
        for record in manifest["records"]:
            path = self.directory / record["filename"]
            try:
                if path.is_symlink():
                    raise RecordError("record replaced by a link")
                current = sha256(path.read_bytes()).hexdigest()
                if current == record["original_sha256"]:
                    continue
                if current != record["modified_sha256"]:
                    raise RecordError("record was modified externally")
                atomic_write_bytes(path, base64.b64decode(record["original_b64"]))
                if sha256(path.read_bytes()).hexdigest() != record["original_sha256"]:
                    raise RecordError("restored bytes could not be verified")
            except (OSError, RecordError) as error:
                detail = str(error) if isinstance(error, RecordError) else type(error).__name__
                errors.append(f"{path.name}: {detail}")
        if errors:
            reason = "; ".join(errors)
            self._save({**manifest, "state": "conflict", "conflict_reason": reason})
            raise RecordError(reason)
