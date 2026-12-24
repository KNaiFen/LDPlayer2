from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import json
from pathlib import Path
import tempfile
from typing import Any, Iterator
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import api
from backend import notifications as notification_module
from backend.proxy_binding import BindingState
from ldplayer2_core import config as config_module
from ldplayer2_core import config_backups as config_backups_module
from ldplayer2_core import operational_events as operational_events_module
from ldplayer2_core import remote_commands as remote_commands_module
from ldplayer2_core.config import parse_config
from ldplayer2_core.config_backups import ConfigBackupStore
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCommandAPI, RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import flush_sqlite_background_writes
from ldplayer2_core.task_center import TaskCenter

from tests.backend_isolation import FakeCommands, FakeNotificationAdapter

from .generator import generate_testdata


@contextmanager
def seeded_backend_client(preset: str = "smoke", **options: Any) -> Iterator[TestClient]:
    with tempfile.TemporaryDirectory(prefix="ldp-seeded-api-") as temp, ExitStack() as stack:
        root = Path(temp).resolve()
        generate_testdata(root, preset=preset, **options)
        config_path = root / "config.json"
        for module in (config_module, config_backups_module, operational_events_module, remote_commands_module, notification_module, api):
            stack.enter_context(patch.object(module, "PROJECT_ROOT", root))
        stack.enter_context(patch.object(config_module, "DEFAULT_CONFIG_PATH", config_path))

        config = parse_config(json.loads(config_path.read_text(encoding="utf-8")))
        registry = RemoteCoreRegistry(config=config)
        center = TaskCenter(commands=FakeCommands(config, registry=registry), config=config,
                            proxy_route_resolver=api._resolve_proxy_route)
        events = OperationalEventStore(timeline_event_retention_days=config.console.timeline_event_retention_days)
        notifications = notification_module.NotificationService(
            config=config, task_center=center, operational_events=events,
            adapter_factory=lambda _channel, _config: FakeNotificationAdapter(),
        )
        for name, value in (
            ("config", config), ("core_registry", registry), ("remote_commands", RemoteCommandAPI(registry)),
            ("task_center", center), ("operational_events", events), ("notification_service", notifications),
            ("config_backups", ConfigBackupStore(root / "data" / "config_backups")),
            ("active_auth_tokens", set()), ("login_attempts", {}),
        ):
            stack.enter_context(patch.object(api, name, value))
        bindings = api._new_proxy_binding_service(BindingState(root / "data" / "proxy_bindings_state.json"))
        stack.enter_context(patch.object(api, "proxy_bindings", bindings))
        api.active_auth_tokens.clear()
        api.read_snapshot_cache.invalidate()
        try:
            # Runtime is already installed; the read-only requests need no lifespan workers.
            with closing(TestClient(api.app)) as client:
                yield client
        finally:
            flush_sqlite_background_writes()
            api.active_auth_tokens.clear()
            api.read_snapshot_cache.invalidate()
