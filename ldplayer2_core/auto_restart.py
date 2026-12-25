from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import takewhile
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from .config import PROJECT_ROOT
from .identity import validate_core_id


AUTO_RESTART_MARKER_NAME = "backend_auto_restart.marker.json"
DEFAULT_DEBOUNCE_SECONDS = 5
MARKER_MAX_AGE_SECONDS = 300
CHILD_RETRY_DELAYS = (1, 2, 5, 10, 30)
CORE_RESTART_EXIT_CODE = 75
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
    raw = _load_supervisor_config(settings_path)
    if raw is None:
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


def _load_supervisor_config(settings_path: str | Path, *, role: str | None = None) -> dict[str, Any] | None:
    primary = Path(settings_path)
    failures = []
    found = False
    for candidate in (primary, primary.with_name(primary.name + ".last-good")):
        try:
            content = candidate.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            continue
        except OSError as error:
            found = True
            failures.append(type(error).__name__)
            continue
        found = True
        try:
            raw = json.loads(content)
        except (UnicodeError, json.JSONDecodeError) as error:
            failures.append(type(error).__name__)
            continue
        if not isinstance(raw, dict):
            failures.append("configuration is not an object")
            continue
        if role == "core":
            try:
                validate_core_id(raw["core_id"])
            except (KeyError, TypeError, ValueError) as error:
                failures.append(type(error).__name__)
                continue
        return raw
    if not found:
        return None
    raise ValueError(f"unable to read valid supervisor settings ({', '.join(failures)})")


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
    if role == "proxy":
        return rel == Path("run_proxy_gateway.py") or rel.parts[:1] == ("ss2socks5",)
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
        enable_proxy_gateway: bool = True,
        lock_core_instance: bool = True,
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
        self._signal_code = 0
        self._job = None
        self._process_groups = False
        self._lock_core_instance = role == "core" and lock_core_instance
        self._core_test_mode = role == "core" and any(
            arg.startswith("--test") and "--test-mode".startswith(arg)
            for arg in takewhile(lambda arg: arg != "--", self.command)
        )
        self._enable_proxy = role == "core" and enable_proxy_gateway and not self._core_test_mode
        self._core_retry_at = 0.0
        self._core_started_at = 0.0
        self._core_failures = 0
        self.proxy_process: subprocess.Popen[Any] | None = None
        self._proxy_retry_at = 0.0
        self._proxy_started_at = 0.0
        self._proxy_failures = 0
        self._proxy_snapshot: dict[str, int] | None = None
        self._last_auto_restart_settings = AutoRestartSettings()
        self._settings_read_error: str | None = None

    def _core_id(self) -> str:
        raw = _load_supervisor_config(self.settings_path, role="core")
        if raw is None:
            raise ValueError("cannot determine Core ID: supervisor settings are missing")
        return validate_core_id(raw["core_id"])

    def run(self) -> int:
        self._install_signal_handlers()
        with ExitStack() as resources:
            if self.role == "core":
                if self._lock_core_instance or self._enable_proxy:
                    self.core_id = self._core_id()
                    self.proxy_data_dir = self.settings_path.parent.resolve() / "data" / "proxy" / self.core_id
                if self._lock_core_instance:
                    lock_path = self.root / "data" / f"core_supervisor_{self.core_id}.lock"
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    lock = resources.enter_context(lock_path.open("a+b"))
                    try:
                        if os.name == "nt":
                            import msvcrt
                            lock.seek(64)
                            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as error:
                        raise RuntimeError(f"could not acquire Core supervisor lock for {self.core_id}: {error}") from error
                if sys.platform == "win32":
                    from .supervisor_job import SupervisorJob

                    try:
                        name = f"Local\\LDPlayer2Supervisor_{os.getpid()}_{secrets.token_hex(8)}"
                        self._job = SupervisorJob(name=name)
                        resources.callback(self._job.close)
                    except OSError as error:
                        self._warn(f"could not create Windows Job Object: {error}")
                else:
                    self._process_groups = True
            try:
                self._last_auto_restart_settings = load_auto_restart_settings(self.role, self.settings_path)
            except (OSError, ValueError) as error:
                self._settings_read_error = f"{type(error).__name__}: {error}"
                self._warn(f"could not read initial supervisor settings; keeping defaults: {self._settings_read_error}")
            resources.callback(self._stop_children)
            self._start_child()
            while not self._stopping:
                now = time.monotonic()
                if self.process is not None:
                    if now - self._core_started_at >= 60:
                        self._core_failures = 0
                    code = self.process.poll()
                    if code is not None:
                        if self._stopping:
                            break
                        if self.role != "core" or self._core_test_mode or code == 0:
                            return int(code)
                        self.process = None
                        if code == CORE_RESTART_EXIT_CODE:
                            self._core_retry_at = now
                        else:
                            self._delay_core_retry(f"Core Agent exited with code {code}")
                if self._enable_proxy and (
                    self._proxy_snapshot is not None or (self.root / "run_proxy_gateway.py").is_file()
                ):
                    self._tick_proxy()
                try:
                    self._last_auto_restart_settings = load_auto_restart_settings(self.role, self.settings_path)
                    self._settings_read_error = None
                except (OSError, ValueError) as error:
                    detail = f"{type(error).__name__}: {error}"
                    if detail != self._settings_read_error:
                        self._warn(f"could not refresh supervisor settings; keeping last valid settings: {detail}")
                        self._settings_read_error = detail
                settings = self._last_auto_restart_settings
                if self._debounce.should_restart(
                    scan_source_mtimes(self.root, self.role), enabled=settings.enabled,
                    debounce_seconds=settings.debounce_seconds,
                ):
                    self._restart_child()
                elif self.process is None and now >= self._core_retry_at:
                    self._start_child()
                if not self._stopping:
                    time.sleep(self.poll_interval_seconds)
        return self._signal_code

    def _warn(self, message: str) -> None:
        print(f"[supervisor:{self.role}] {message}", file=sys.stderr, flush=True)

    def _has_proxy_config(self) -> bool:
        return any((self.proxy_data_dir / name).is_file() for name in (
            "desired_config.json", "active_config.json",
            "desired_config.json.last-good", "active_config.json.last-good",
        ))

    def _tick_proxy(self) -> None:
        from ss2socks5.config import atomic_write_json
        from ss2socks5.gateway import RESTART_EXIT_CODE

        snapshot = scan_source_mtimes(self.root, "proxy")
        marker = self.proxy_data_dir / "code_update_pending.json"
        if self._proxy_snapshot is not None and snapshot != self._proxy_snapshot:
            try:
                atomic_write_json(marker, {"changed_at": time.time()})
            except OSError as error:
                self._warn(f"could not mark a pending gateway code update: {error}")
            else:
                self._proxy_snapshot = snapshot
        else:
            self._proxy_snapshot = snapshot
        now = time.monotonic()
        if self.proxy_process is not None:
            code = self.proxy_process.poll()
            if code is None:
                return
            self.proxy_process = None
            if code == RESTART_EXIT_CODE:
                self._proxy_retry_at = now
                self._proxy_failures = 0
            elif code == 0:
                self._proxy_retry_at = float("inf")
            else:
                if now - self._proxy_started_at >= 60:
                    self._proxy_failures = 0
                self._delay_proxy_retry(now, f"gateway exited with code {code}")
        if self._stopping or now < self._proxy_retry_at or not self._has_proxy_config():
            return
        try:
            self.proxy_process = self._spawn([
                self.command[0], str(self.root.resolve() / "run_proxy_gateway.py"),
                "--core-id", self.core_id, "--data-dir", str(self.proxy_data_dir),
            ])
        except OSError as error:
            self._delay_proxy_retry(now, f"gateway could not start: {error}")
            return
        self._proxy_started_at = now
        try:
            marker.unlink(missing_ok=True)
        except OSError as error:
            self._warn(f"could not clear the gateway code update marker: {error}")

    def _delay_proxy_retry(self, now: float, message: str) -> None:
        delay = CHILD_RETRY_DELAYS[min(self._proxy_failures, len(CHILD_RETRY_DELAYS) - 1)]
        self._proxy_failures += 1
        self._proxy_retry_at = now + delay
        self._warn(f"{message}; retry in {delay}s")

    def _delay_core_retry(self, message: str) -> None:
        delay = CHILD_RETRY_DELAYS[min(self._core_failures, len(CHILD_RETRY_DELAYS) - 1)]
        self._core_failures += 1
        self._core_retry_at = time.monotonic() + delay
        self._warn(f"{message}; retry in {delay}s")

    def _install_signal_handlers(self) -> None:
        def handle_signal(signum: int, _frame: object) -> None:
            self._stopping = True
            self._signal_code = 128 + signum

        signals = [signal.SIGINT, signal.SIGTERM]
        if sys.platform == "win32":
            signals.append(signal.SIGBREAK)
        for signum in signals:
            try:
                signal.signal(signum, handle_signal)
            except ValueError:
                pass

    def _start_child(self) -> None:
        if self._stopping:
            return
        print(f"[supervisor:{self.role}] starting: {' '.join(self.command)}", flush=True)
        try:
            self.process = self._spawn(self.command)
        except OSError as error:
            if self.role != "core" or self._core_test_mode:
                raise
            self._delay_core_retry(f"Core Agent could not start: {error}")
        else:
            self._core_started_at = time.monotonic()

    def _spawn(self, command: list[str]) -> subprocess.Popen[Any]:
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        options = {"start_new_session": True} if self._process_groups else {}
        kwargs = {"cwd": str(self.root), "creationflags": creationflags, **options}
        if self._job is not None and self._job.name:
            from .supervisor_job import SUPERVISOR_JOB_ENV

            kwargs["env"] = {**os.environ, SUPERVISOR_JOB_ENV: self._job.name}
        process = self.popen_factory(command, **kwargs)
        if self._job is not None:
            try:
                self._job.assign(int(process._handle))
            except OSError as error:
                self._warn(f"could not assign child to Windows Job Object: {error}")
        return process

    def _restart_child(self) -> None:
        if self._stopping:
            return
        print(f"[supervisor:{self.role}] source change stable; restarting", flush=True)
        self._terminate_child(mark_backend_restart=self.role == "backend")
        self.process = None
        self._start_child()

    def _terminate_child(self, *, mark_backend_restart: bool) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        if mark_backend_restart:
            write_backend_restart_marker(self.root, reason="source_change")
        self._signal_child(process)
        self._wait_child(process)

    def _stop_children(self) -> None:
        self._stopping = True
        children = [process for process in (self.process, self.proxy_process)
                    if process is not None and process.poll() is None]
        for process in children:
            self._signal_child(process)
        for process in children:
            self._wait_child(process)

    def _signal_child(self, process: subprocess.Popen[Any]) -> None:
        windows = sys.platform == "win32"
        if windows:
            try:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            except OSError as error:
                print(f"[supervisor:{self.role}] could not send Ctrl+Break: {error}", file=sys.stderr, flush=True)
        elif self._process_groups:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
        else:
            process.terminate()

    def _wait_child(self, process: subprocess.Popen[Any]) -> None:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                process.terminate()  # TerminateProcess on Windows; kill() is an alias.
            elif self._process_groups:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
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
    if args.role == "core" and any(Path(arg).name == "run_core_agent.py" for arg in command):
        command.append("--supervised")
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
