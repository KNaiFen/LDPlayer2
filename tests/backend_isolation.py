from __future__ import annotations

import atexit
from contextlib import ExitStack
from dataclasses import dataclass
import importlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import patch

import ldplayer2_core
from backend import notifications as notification_module
from ldplayer2_core import config as config_module
from ldplayer2_core import config_backups as config_backups_module
from ldplayer2_core import operational_events as operational_events_module
from ldplayer2_core import remote_commands as remote_commands_module
from ldplayer2_core.config import AppConfig


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_CONFIG_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "config.test.json"


class FakeCommands:
    def __init__(self, config: AppConfig, *, registry: object | None = None) -> None:
        self.config = config
        self.paths = config.paths
        self.global_settings = config.global_settings
        self.registry = registry
        self.running: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, str | None, int | None]] = []

    def _record(self, action: str, core_id: str | None = None, index: int | None = None) -> None:
        self.calls.append((action, core_id, index))

    async def run_raw(self, command: str, timeout: int = 10, encoding: str = "utf-8") -> str | None:
        _ = command, timeout, encoding
        self._record("run_raw")
        return None

    async def globalsetting(self, core_id: str | None = None) -> str | None:
        self._record("globalsetting", core_id)
        return None

    async def launch(self, index: int, core_id: str | None = None) -> str | None:
        self.running.add((core_id or "default", index))
        self._record("launch", core_id, index)
        return None

    async def quit(self, index: int, core_id: str | None = None) -> str | None:
        self.running.discard((core_id or "default", index))
        self._record("quit", core_id, index)
        return None

    async def quitall(self, core_id: str | None = None) -> str | None:
        if core_id is None:
            self.running.clear()
        else:
            self.running = {item for item in self.running if item[0] != core_id}
        self._record("quitall", core_id)
        return None

    async def reboot(self, index: int, core_id: str | None = None) -> str | None:
        self.running.add((core_id or "default", index))
        self._record("reboot", core_id, index)
        return None

    async def sort_window(self, core_id: str | None = None) -> str | None:
        self._record("sort_window", core_id)
        return None

    async def tap(self, index: int, x: int, y: int, core_id: str | None = None) -> str | None:
        _ = x, y
        self._record("tap", core_id, index)
        return None

    async def start_app(
        self,
        index: int,
        package_name: str,
        activity: str | None = None,
        core_id: str | None = None,
    ) -> str | None:
        _ = package_name, activity
        self._record("start_app", core_id, index)
        return None

    async def screencap_to_shared_pictures(
        self,
        index: int,
        screenshot_name: str,
        core_id: str | None = None,
    ) -> str | None:
        _ = screenshot_name
        self._record("screencap_to_shared_pictures", core_id, index)
        return None

    async def adb_restart(self, core_id: str | None = None) -> None:
        self._record("adb_restart", core_id)

    async def get_running_list(self, core_id: str | None = None) -> list[int]:
        self._record("get_running_list", core_id)
        selected_core = core_id or "default"
        return sorted(index for item_core, index in self.running if item_core == selected_core)

    async def move_shared_screenshot_to_temp(
        self,
        screenshot_name: str,
        core_id: str | None = None,
    ) -> bool:
        _ = screenshot_name
        self._record("move_shared_screenshot_to_temp", core_id)
        return False

    async def screenshot_inspect(self, *args: object, **kwargs: object) -> dict[str, object]:
        _ = args, kwargs
        core_id = kwargs.get("core_id")
        self._record("screenshot_inspect", core_id if isinstance(core_id, str) else None)
        return {"moved": False, "actions": []}

    async def capture_preview(
        self,
        index: int,
        quality: int = 80,
        screenshot_name: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
    ) -> dict[str, object]:
        _ = quality, screenshot_name, compression_mode
        self._record("capture_preview", core_id, index)
        return {"uploaded": False}

    async def publish_screenshot_preview(
        self,
        index: int,
        screenshot_name: str,
        quality: int = 80,
        captured_at: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
        event_preview: bool = False,
    ) -> dict[str, object]:
        _ = screenshot_name, quality, captured_at, compression_mode, event_preview
        self._record("publish_screenshot_preview", core_id, index)
        return {"uploaded": False}

    async def delete_all_temp_files(self, core_id: str | None = None) -> None:
        self._record("delete_all_temp_files", core_id)

    async def delete_number_temp_files(self, target_number: str, core_id: str | None = None) -> None:
        self._record("delete_number_temp_files", core_id, int(target_number))


class FakeNotificationAdapter:
    deliveries: list[dict[str, Any]] = []

    async def send(self, message: dict[str, Any]) -> dict[str, Any]:
        self.deliveries.append(dict(message))
        return {"ok": True}


@dataclass
class BackendTestIsolation:
    root: Path
    config_path: Path
    api: Any
    patches: ExitStack
    temporary_directory: tempfile.TemporaryDirectory[str]

    def close(self) -> None:
        self.patches.close()
        self.temporary_directory.cleanup()


_ACTIVE: BackendTestIsolation | None = None


def activate_backend_test_isolation() -> BackendTestIsolation:
    global _ACTIVE
    if _ACTIVE is not None:
        return _ACTIVE

    configured_root = os.environ.get("LDP_TEST_ROOT")
    base = Path(configured_root or tempfile.gettempdir()).resolve()
    if base == Path(base.anchor):
        raise RuntimeError("LDP_TEST_ROOT must not be a filesystem root")
    if base.is_relative_to(PROJECT_ROOT):
        raise RuntimeError("backend test isolation root must be outside the project")

    base.mkdir(parents=True, exist_ok=True)
    temporary_directory = tempfile.TemporaryDirectory(prefix="ldplayer2-tests-", dir=base)
    root = Path(temporary_directory.name)

    config_path = root / "config.json"
    config_path.write_text(
        json.dumps(render_test_config(root), ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )

    patches = ExitStack()
    patches.enter_context(patch.object(config_module, "PROJECT_ROOT", root))
    patches.enter_context(patch.object(config_module, "DEFAULT_CONFIG_PATH", config_path))
    patches.enter_context(patch.object(config_backups_module, "PROJECT_ROOT", root))
    patches.enter_context(patch.object(operational_events_module, "PROJECT_ROOT", root))
    patches.enter_context(patch.object(remote_commands_module, "PROJECT_ROOT", root))
    patches.enter_context(patch.object(notification_module, "PROJECT_ROOT", root))

    real_task_center = ldplayer2_core.TaskCenter
    real_notification_service = notification_module.NotificationService

    def create_fake_task_center(
        commands: object | None = None,
        indexes: object | None = None,
        config: AppConfig | None = None,
        proxy_route_resolver=None,
        admission=None,
    ) -> object:
        next_config = config or getattr(commands, "config", None)
        if next_config is None:
            raise ValueError("isolated TaskCenter requires an explicit config")
        fake_commands = FakeCommands(next_config, registry=getattr(commands, "registry", None))
        return real_task_center(
            commands=fake_commands, indexes=indexes, config=next_config, proxy_route_resolver=proxy_route_resolver,
            admission=admission,
        )

    def create_fake_notification_service(*args: object, **kwargs: object) -> object:
        if "state_store" not in kwargs:
            kwargs["state_store"] = notification_module.NotificationStateStore(
                root / "data" / "ldplayer2_notification_state.sqlite3"
            )
        kwargs.setdefault("adapter_factory", lambda _channel, _config: FakeNotificationAdapter())
        return real_notification_service(*args, **kwargs)

    with (
        patch.object(ldplayer2_core, "TaskCenter", create_fake_task_center),
        patch.object(notification_module, "NotificationService", create_fake_notification_service),
    ):
        api = importlib.import_module("backend.api")
        api._initialize_backend_runtime()

    api._backend_startup_automation_enabled = False
    _ACTIVE = BackendTestIsolation(
        root=root,
        config_path=config_path,
        api=api,
        patches=patches,
        temporary_directory=temporary_directory,
    )
    atexit.register(_ACTIVE.close)
    return _ACTIVE


def render_test_config(root: Path) -> dict[str, object]:
    template = json.loads(TEST_CONFIG_FIXTURE.read_text(encoding="utf-8"))
    rendered = _replace_test_root(template, root.resolve().as_posix())
    if not isinstance(rendered, dict):
        raise ValueError("isolated test config fixture must contain a JSON object")
    return rendered


def _replace_test_root(value: object, test_root: str) -> object:
    if isinstance(value, dict):
        return {key: _replace_test_root(item, test_root) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_test_root(item, test_root) for item in value]
    if isinstance(value, str):
        return value.replace("${TEST_ROOT}", test_root)
    return value
