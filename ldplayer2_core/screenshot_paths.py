from __future__ import annotations

from pathlib import Path
import re


SCREENSHOT_NAME_MAX_LENGTH = 128
_SCREENSHOT_NAME_RE = re.compile(
    rf"[A-Za-z0-9][A-Za-z0-9_-]{{0,{SCREENSHOT_NAME_MAX_LENGTH - 1}}}"
)


def validate_screenshot_name(value: object) -> str:
    if not isinstance(value, str) or _SCREENSHOT_NAME_RE.fullmatch(value) is None:
        raise ValueError("screenshot name is invalid")
    return value


def resolve_screenshot_path(root: str | Path, screenshot_name: object) -> Path:
    safe_name = validate_screenshot_name(screenshot_name)
    try:
        resolved_root = Path(root).resolve(strict=False)
        resolved_path = (resolved_root / f"{safe_name}.png").resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError("screenshot path is invalid") from error
    if resolved_path.parent != resolved_root:
        raise ValueError("screenshot path is invalid")
    return resolved_path
