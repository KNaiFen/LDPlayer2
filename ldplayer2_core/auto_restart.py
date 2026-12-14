from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from .config import PROJECT_ROOT


AUTO_RESTART_MARKER_NAME = "backend_auto_restart.marker.json"
DEFAULT_DEBOUNCE_SECONDS = 5
MARKER_MAX_AGE_SECONDS = 300
EXCLUDED_PARTS = {
    ".git",
    ".venv",
    "__pycache__",
    "data",
    "dist",
    "node_modules",
}
EXCLUDED_FILENAMES = {"config.json", "core_agent.json"}


@dataclass(frozen=True)
class AutoRestartSettings:
    enabled: bool = False
    debounce_seconds: int = DEFAULT_DEBOUNCE_SECONDS


class DebouncedSourceChange:
    def __init__(self) -> None:
        self._baseline: Mapping[str, int] | None = None
        self._pending_snapshot: Mapping[str, int] | None = None
        self._last_change_at: float | None = None

    def should_restart(
        self,
        snapshot: Mapping[str, int],
        *,
        enabled: bool,
        debounce_seconds: int,
        now: float | None = None,
    ) -> bool:
        now = time.monotonic() if now is None else now
        if not enabled:
            self._baseline = dict(snapshot)
            self._pending_snapshot = None
            self._last_change_at = None
            return False
        if self._baseline is None:
            self._baseline = dict(snapshot)
            return False
        if dict(snapshot) == dict(self._baseline):
            self._pending_snapshot = None
            self._last_change_at = None
            return False
        if self._pending_snapshot is None or dict(snapshot) != dict(self._pending_snapshot):
            self._pending_snapshot = dict(snapshot)
            self._last_change_at = now
        if self._last_change_at is not None and now - self._last_change_at >= max(1, debounce_seconds):
            self._baseline = dict(snapshot)
            self._pending_snapshot = None
            self._last_change_at = None
            return True
        return False


def backend_restart_marker_path(root: str | Path = PROJECT_ROOT) -> Path:
    return Path(root) / "data" / AUTO_RESTART_MARKER_NAME


def write_backend_restart_marker(root: str | Path = PROJECT_ROOT, *, reason: str) -> Path:
    marker = backend_restart_marker_path(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "reason": reason,
        "created_at": datetime.now().isoformat(),
        "pid": os.getpid(),
    }
    tmp_path = marker.with_suffix(f"{marker.suffix}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(marker)
    return marker


def peek_backend_restart_marker(
    root: str | Path = PROJECT_ROOT,
    *,
    max_age_seconds: int = MARKER_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    marker = backend_restart_marker_path(root)
    if not marker.exists():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
        created_at = datetime.fromisoformat(str(payload.get("created_at")))
    except Exception:
        return None
    if datetime.now() - created_at > timedelta(seconds=max_age_seconds):
        return None
    return payload if isinstance(payload, dict) else None


def consume_backend_restart_marker(
    root: str | Path = PROJECT_ROOT,
    *,
    max_age_seconds: int = MARKER_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    payload = peek_backend_restart_marker(root, max_age_seconds=max_age_seconds)
    marker = backend_restart_marker_path(root)
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    return payload


def load_auto_restart_settings(role: str, settings_path: str | Path) -> AutoRestartSettings:
    try:
        raw = json.loads(Path(settings_path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return AutoRestartSettings()
    except json.JSONDecodeError:
        return AutoRestartSettings()
    if role == "backend":
        console = raw.get("console") if isinstance(raw.get("console"), dict) else {}
        return AutoRestartSettings(
            enabled=_boolean_or_default(console.get("backend_auto_restart_enabled"), default=False),
            debounce_seconds=_positive_int(console.get("auto_restart_debounce_seconds"), DEFAULT_DEBOUNCE_SECONDS),
        )
    if role == "core":
        auto_restart = raw.get("auto_restart") if isinstance(raw.get("auto_restart"), dict) else {}
        return AutoRestartSettings(
            enabled=_boolean_or_default(
                auto_restart.get("enabled", raw.get("core_auto_restart_enabled")),
                default=False,
            ),
            debounce_seconds=_positive_int(
                auto_restart.get("debounce_seconds", raw.get("auto_restart_debounce_seconds")),
                DEFAULT_DEBOUNCE_SECONDS,
            ),
        )
    raise ValueError(f"unknown supervisor role: {role}")


def _boolean_or_default(value: Any, *, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, parsed)


def is_watched_source(path: str | Path, role: str, root: str | Path = PROJECT_ROOT) -> bool:
    path = Path(path)
    root = Path(root)
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    if path.name in EXCLUDED_FILENAMES:
        return False
    if any(part in EXCLUDED_PARTS for part in rel.parts):
        return False
    if path.suffix != ".py":
        return False
    if role == "backend":
        return rel.parts[:1] in (("backend",), ("ldplayer2_core",))
    if role == "core":
        return rel == Path("run_core_agent.py") or rel.parts[:1] == ("ldplayer2_core",)
    raise ValueError(f"unknown supervisor role: {role}")


def scan_source_mtimes(root: str | Path = PROJECT_ROOT, role: str = "backend") -> dict[str, int]:
    root = Path(root)
    snapshot: dict[str, int] = {}
    for current_root, dir_names, file_names in os.walk(root):
        dir_names[:] = [name for name in dir_names if name not in EXCLUDED_PARTS]
        current_path = Path(current_root)
        if not is_watched_source(current_path / "__scan__.py", role, root) and current_path != root:
            dir_names[:] = []
            continue
        for file_name in file_names:
            if not file_name.endswith(".py"):
                continue
            path = current_path / file_name
            if not is_watched_source(path, role, root):
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            snapshot[path.relative_to(root).as_posix()] = stat.st_mtime_ns
    return snapshot


class ProcessSupervisor:
    def __init__(
        self,
        *,
        role: str,
        command: Sequence[str],
        root: str | Path = PROJECT_ROOT,
        settings_path: str | Path | None = None,
        poll_interval_seconds: float = 1.0,
        popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
    ) -> None:
        if role not in {"backend", "core"}:
            raise ValueError(f"unknown supervisor role: {role}")
        self.role = role
        self.command = list(command)
        self.root = Path(root)
        self.settings_path = Path(settings_path) if settings_path else self.root / ("config.json" if role == "backend" else "core_agent.json")
        self.poll_interval_seconds = max(0.2, poll_interval_seconds)
        self.popen_factory = popen_factory
        self._debounce = DebouncedSourceChange()
        self.process: subprocess.Popen[Any] | None = None
        self._stopping = False

    def run(self) -> int:
        self._install_signal_handlers()
        self._start_child()
        try:
            while self.process is not None:
                code = self.process.poll()
                if code is not None:
                    return int(code)
                settings = load_auto_restart_settings(self.role, self.settings_path)
                snapshot = scan_source_mtimes(self.root, self.role)
                if self._debounce.should_restart(
                    snapshot,
                    enabled=settings.enabled,
                    debounce_seconds=settings.debounce_seconds,
                ):
                    self._restart_child()
                time.sleep(self.poll_interval_seconds)
        finally:
            self._terminate_child(mark_backend_restart=False)
        return 0

    def _install_signal_handlers(self) -> None:
        def handle_signal(signum: int, _frame: object) -> None:
            self._stopping = True
            self._terminate_child(mark_backend_restart=False)
            raise SystemExit(128 + signum)

        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(signum, handle_signal)
            except ValueError:
                pass

    def _start_child(self) -> None:
        print(f"[supervisor:{self.role}] starting: {' '.join(self.command)}", flush=True)
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        self.process = self.popen_factory(self.command, cwd=str(self.root), creationflags=creationflags)

    def _restart_child(self) -> None:
        if self._stopping:
            return
        print(f"[supervisor:{self.role}] source change stable; restarting", flush=True)
        self._terminate_child(mark_backend_restart=self.role == "backend")
        self._start_child()

    def _terminate_child(self, *, mark_backend_restart: bool) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        if mark_backend_restart:
            write_backend_restart_marker(self.root, reason="source_change")
        windows = sys.platform == "win32"
        if windows:
            try:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            except OSError as error:
                print(f"[supervisor:{self.role}] could not send Ctrl+Break: {error}", file=sys.stderr, flush=True)
        else:
            process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            if windows:
                process.terminate()  # TerminateProcess on Windows; kill() is an alias.
            else:
                process.kill()
            process.wait(timeout=5)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LDPlayer2 source-change restart supervisor")
    parser.add_argument("--role", choices=("backend", "core"), required=True)
    parser.add_argument("--root", default=str(PROJECT_ROOT))
    parser.add_argument("--settings", default=None)
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("child command is required after --")
    supervisor = ProcessSupervisor(
        role=args.role,
        command=command,
        root=args.root,
        settings_path=args.settings,
        poll_interval_seconds=args.poll_interval,
    )
    return supervisor.run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
