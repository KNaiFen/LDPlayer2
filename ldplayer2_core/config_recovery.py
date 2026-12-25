from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Callable, Generic, TypeVar


T = TypeVar("T")
ConfigValidator = Callable[[dict[str, Any]], T]


@dataclass(frozen=True)
class ConfigErrorSummary:
    error_type: str
    summary: str

    def as_dict(self) -> dict[str, str]:
        return {
            "error_type": self.error_type,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ConfigRecoveryWarning:
    stage: str
    error_type: str
    summary: str

    def as_dict(self) -> dict[str, str]:
        return {
            "stage": self.stage,
            "error_type": self.error_type,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ConfigLoadResult(Generic[T]):
    value: T
    raw: dict[str, Any]
    source: str
    primary_error: ConfigErrorSummary | None = None
    warnings: tuple[ConfigRecoveryWarning, ...] = ()
    repaired: bool = False

    def event_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "primary_error": self.primary_error.as_dict() if self.primary_error else None,
            "repaired": self.repaired,
            "warnings": [warning.as_dict() for warning in self.warnings],
        }


@dataclass(frozen=True)
class ConfigPersistenceResult:
    primary_path: Path
    last_good_path: Path
    last_good_changed: bool


class ConfigRecoveryError(RuntimeError):
    def __init__(
        self,
        *,
        attempted_sources: tuple[str, ...],
        primary_error: ConfigErrorSummary,
        warnings: tuple[ConfigRecoveryWarning, ...] = (),
    ) -> None:
        self.attempted_sources = attempted_sources
        self.primary_error = primary_error
        self.warnings = warnings
        sources = ", ".join(attempted_sources)
        warning_summary = ", ".join(
            f"{warning.stage}:{warning.error_type}:{warning.summary}"
            for warning in warnings
        ) or "none"
        super().__init__(
            "configuration recovery failed "
            f"(sources: {sources}; primary_error={primary_error.error_type}: {primary_error.summary}; "
            f"warnings={warning_summary})"
        )


def last_good_config_path(primary_path: str | Path) -> Path:
    path = Path(primary_path)
    return path.with_name(f"{path.name}.last-good")


def corrupt_config_path(primary_path: str | Path) -> Path:
    path = Path(primary_path)
    return path.with_name(f"{path.name}.corrupt")


def summarize_config_error(error: BaseException) -> ConfigErrorSummary:
    error_type = error.__class__.__name__
    if isinstance(error, json.JSONDecodeError):
        summary = f"invalid JSON at line {error.lineno} column {error.colno}"
    elif isinstance(error, FileNotFoundError):
        summary = "file not found"
    elif isinstance(error, PermissionError):
        summary = "permission denied"
    elif isinstance(error, UnicodeError):
        summary = "invalid UTF-8 text"
    elif isinstance(error, OSError):
        summary = f"filesystem error errno={error.errno}" if error.errno is not None else "filesystem error"
    elif isinstance(error, (AttributeError, KeyError, TypeError, ValueError)):
        summary = "semantic validation failed"
    else:
        summary = "configuration processing failed"
    return ConfigErrorSummary(error_type=error_type, summary=summary)


def recovery_warning(stage: str, error: BaseException) -> ConfigRecoveryWarning:
    summary = summarize_config_error(error)
    return ConfigRecoveryWarning(
        stage=stage,
        error_type=summary.error_type,
        summary=summary.summary,
    )


def serialize_json(raw: dict[str, Any]) -> bytes:
    return (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary_path = Path(temporary_name)
    handle = None
    try:
        handle = os.fdopen(file_descriptor, "wb")
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, target)
        _sync_directory_best_effort(target.parent)
    except BaseException:
        if handle is None:
            try:
                os.close(file_descriptor)
            except OSError:
                pass
        try:
            temporary_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def atomic_write_bytes_if_changed(path: str | Path, data: bytes) -> bool:
    target = Path(path)
    try:
        if target.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    atomic_write_bytes(target, data)
    return True


def write_json_with_last_good(
    raw: dict[str, Any],
    primary_path: str | Path,
) -> ConfigPersistenceResult:
    primary = Path(primary_path)
    last_good = last_good_config_path(primary)
    data = serialize_json(raw)
    try:
        old_last_good = last_good.read_bytes()
    except FileNotFoundError:
        old_last_good = None
    last_good_changed = atomic_write_bytes_if_changed(last_good, data)
    try:
        atomic_write_bytes(primary, data)
    except BaseException:
        try:
            if old_last_good is None:
                last_good.unlink(missing_ok=True)
            else:
                atomic_write_bytes(last_good, old_last_good)
        except OSError:
            pass
        raise
    return ConfigPersistenceResult(
        primary_path=primary,
        last_good_path=last_good,
        last_good_changed=last_good_changed,
    )


def preserve_corrupt_primary(primary_path: str | Path) -> ConfigRecoveryWarning | None:
    primary = Path(primary_path)
    try:
        data = primary.read_bytes()
    except FileNotFoundError:
        return None
    except Exception as error:
        return recovery_warning("corrupt_backup_read", error)
    try:
        atomic_write_bytes(corrupt_config_path(primary), data)
    except Exception as error:
        return recovery_warning("corrupt_backup_write", error)
    return None


def load_json_config(
    primary_path: str | Path,
    validator: ConfigValidator[T],
    *,
    history_directory: str | Path | None = None,
) -> ConfigLoadResult[T]:
    primary = Path(primary_path)
    try:
        raw, value, primary_bytes = _load_path_candidate(primary, validator)
    except Exception as error:
        primary_error = summarize_config_error(error)
    else:
        warnings: list[ConfigRecoveryWarning] = []
        try:
            atomic_write_bytes_if_changed(last_good_config_path(primary), primary_bytes)
        except Exception as error:
            warnings.append(recovery_warning("last_good_refresh", error))
        return ConfigLoadResult(
            value=value,
            raw=raw,
            source="primary",
            warnings=tuple(warnings),
        )

    warnings = []
    corrupt_warning = preserve_corrupt_primary(primary)
    if corrupt_warning is not None:
        warnings.append(corrupt_warning)

    attempted_sources = ["primary", "last-good"]
    selected_candidate: tuple[str, dict[str, Any], T] | None = None
    try:
        last_good_raw, last_good_value, _ = _load_path_candidate(last_good_config_path(primary), validator)
    except Exception:
        pass
    else:
        selected_candidate = ("last-good", last_good_raw, last_good_value)

    if selected_candidate is None and history_directory is not None:
        attempted_sources.append("history")
        selected_candidate = _load_history_candidates(Path(history_directory), validator)

    if selected_candidate is None:
        raise ConfigRecoveryError(
            attempted_sources=tuple(attempted_sources),
            primary_error=primary_error,
            warnings=tuple(warnings),
        )

    source, raw, value = selected_candidate
    try:
        write_json_with_last_good(raw, primary)
    except Exception as error:
        warnings.append(recovery_warning("recovery_repair", error))
        raise ConfigRecoveryError(
            attempted_sources=tuple(attempted_sources),
            primary_error=primary_error,
            warnings=tuple(warnings),
        ) from None
    return ConfigLoadResult(
        value=value,
        raw=raw,
        source=source,
        primary_error=primary_error,
        warnings=tuple(warnings),
        repaired=True,
    )


def _load_path_candidate(
    path: Path,
    validator: ConfigValidator[T],
) -> tuple[dict[str, Any], T, bytes]:
    data = path.read_bytes()
    raw = _decode_json_object(data)
    return raw, validator(raw), data


def _load_history_candidates(
    directory: Path,
    validator: ConfigValidator[T],
) -> tuple[str, dict[str, Any], T] | None:
    entries: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    try:
        directory_stat = directory.lstat()
        if not stat.S_ISDIR(directory_stat.st_mode) or _is_link_or_reparse_point(directory_stat):
            return None
        paths = list(directory.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            file_stat = path.lstat()
            if not stat.S_ISREG(file_stat.st_mode) or _is_link_or_reparse_point(file_stat):
                continue
            entry = _decode_json_object(path.read_bytes())
        except (OSError, ValueError):
            continue
        raw = entry.get("config")
        if not isinstance(raw, dict):
            continue
        sort_key = (
            str(entry.get("created_at") or ""),
            str(entry.get("id") or ""),
            path.name,
        )
        entries.append((sort_key, raw))

    for _, raw in sorted(entries, key=lambda item: item[0], reverse=True):
        try:
            value = validator(raw)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        return "history", raw, value
    return None


def _is_link_or_reparse_point(file_stat: os.stat_result) -> bool:
    return stat.S_ISLNK(file_stat.st_mode) or bool(
        getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _decode_json_object(data: bytes) -> dict[str, Any]:
    raw = json.loads(data.decode("utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("configuration root must be an object")
    return raw


def _sync_directory_best_effort(directory: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        file_descriptor = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(file_descriptor)
    except OSError:
        pass
    finally:
        os.close(file_descriptor)
