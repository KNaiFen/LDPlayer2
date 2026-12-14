from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

import cv2
from fastapi.testclient import TestClient
import numpy as np

from ldplayer2_core.config import (
    AppConfig,
    ConsoleSettings,
    CoreConfig,
    EmulatorPaths,
    GlobalSettings,
    ModeSequenceStep,
    NodeConfig,
    RuntimeSettings,
    SchedulePlan,
    ScheduleWindow,
    SchedulerConfig,
    SchedulerMode,
    ScreenshotDetectionConfig,
)


class FakeCommands:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.running: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, str | None, int | None]] = []
        self.published_previews: list[dict[str, object]] = []
        self.screenshot_result: dict[str, object] = {"moved": False, "actions": []}
        self.running_list_result: list[int] | bool | None = None
        self.active_calls: list[tuple[str, str | None, int, dict[str, object]]] = []

    async def run_raw(self, command: str, timeout: int = 10, encoding: str = "utf-8") -> str | None:
        return None

    async def globalsetting(self, core_id: str | None = None) -> str | None:
        self.calls.append(("globalsetting", core_id, None))
        return None

    async def launch(self, index: int, core_id: str | None = None) -> str | None:
        self.running.add((core_id or "default", index))
        self.calls.append(("launch", core_id, index))
        return None

    async def quit(self, index: int, core_id: str | None = None) -> str | None:
        self.running.discard((core_id or "default", index))
        self.calls.append(("quit", core_id, index))
        return None

    async def quitall(self, core_id: str | None = None) -> str | None:
        if core_id is None:
            self.running.clear()
        else:
            self.running = {item for item in self.running if item[0] != core_id}
        self.calls.append(("quitall", core_id, None))
        return None

    async def reboot(self, index: int, core_id: str | None = None) -> str | None:
        self.running.add((core_id or "default", index))
        self.calls.append(("reboot", core_id, index))
        return None

    async def sort_window(self, core_id: str | None = None) -> str | None:
        self.calls.append(("sort_window", core_id, None))
        return None

    async def tap(self, index: int, x: int, y: int, core_id: str | None = None) -> str | None:
        self.active_calls.append(("tap", core_id, index, {"x": x, "y": y}))
        self.calls.append(("tap", core_id, index))
        return None

    async def start_app(self, index: int, package_name: str, activity: str | None = None, core_id: str | None = None) -> str | None:
        self.active_calls.append(("start_app", core_id, index, {"package_name": package_name, "activity": activity or ""}))
        self.calls.append(("start_app", core_id, index))
        return None

    async def screencap_to_shared_pictures(self, index: int, screenshot_name: str, core_id: str | None = None) -> str | None:
        return None

    async def adb_restart(self, core_id: str | None = None) -> None:
        self.calls.append(("adb_restart", core_id, None))

    async def get_running_list(self, core_id: str | None = None) -> list[int] | bool:
        if self.running_list_result is not None:
            return self.running_list_result
        return sorted(index for item_core, index in self.running if item_core == (core_id or "default"))

    async def move_shared_screenshot_to_temp(self, screenshot_name: str, core_id: str | None = None) -> bool:
        return False

    async def screenshot_inspect(self, *args: object, **kwargs: object) -> dict[str, object]:
        return self.screenshot_result

    async def capture_preview(self, index: int, quality: int = 80, screenshot_name: str | None = None, core_id: str | None = None) -> dict[str, object]:
        return {"image": b""}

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
        payload = {
            "index": index,
            "screenshot_name": screenshot_name,
            "quality": quality,
            "captured_at": captured_at,
            "core_id": core_id,
            "compression_mode": compression_mode,
            "event_preview": event_preview,
        }
        self.published_previews.append(payload)
        return {"uploaded": True, **payload}

    async def delete_all_temp_files(self, core_id: str | None = None) -> None:
        self.calls.append(("delete_all_temp_files", core_id, None))

    async def delete_number_temp_files(self, target_number: str, core_id: str | None = None) -> None:
        self.calls.append(("delete_number_temp_files", core_id, int(target_number)))


def frozen_datetime(value: datetime) -> type[datetime]:
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            if tz is None:
                return cls.fromtimestamp(value.timestamp())
            return cls.fromtimestamp(value.timestamp(), tz)

    return FrozenDateTime


def today_at_noon() -> datetime:
    return datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)


def make_config(metrics_db: str) -> AppConfig:
    paths = EmulatorPaths(
        dnconsole="dnconsole.exe",
        ldconsole="ldconsole.exe",
        ldexe="ld.exe",
        adb="adb.exe",
        temp_folder="temp",
        output_folder="output",
        temp_screenshots="/sdcard/Pictures",
    )
    core = CoreConfig(
        id="default",
        name="Default",
        token="token",
        paths=paths,
        global_settings=GlobalSettings(fps=60, audio=1, fastplay=1, cleanmode=1),
    )
    nodes = (
        NodeConfig("default", 1, 1, "1", "main", True, None),
        NodeConfig("default", 2, 2, "2", "main", True, None),
    )
    scheduler = SchedulerConfig(
        modes={
            "Run": SchedulerMode(
                id="Run",
                repeat_last_cycle=False,
                sequence=(ModeSequenceStep(cycle=1, priority="normal", require_success=True, death_minutes=30),),
            )
        },
        plans=(
            SchedulePlan(
                id="main",
                name="Main",
                schedule=(ScheduleWindow(start="00:00", end="23:59", mode="Run"),),
            ),
        ),
        warnings=(),
    )
    return AppConfig(
        paths=paths,
        console=ConsoleSettings(metrics_db=metrics_db),
        global_settings=core.global_settings,
        cores=(core,),
        runtime=RuntimeSettings(
            max_running_nodes=1,
            screenshot_interval_seconds=60,
            loop_interval_seconds=60,
            idle_reset_sleep_seconds=60,
            adb_restart_sleep_seconds=0,
            patch_death_extra_minutes=10,
            cooldown_minutes=90,
            random_sleep_base_seconds=0,
            random_sleep_extra_seconds=0,
            min_screenshot_bytes=0,
        ),
        click_targets={},
        nodes=nodes,
        scheduler=scheduler,
        hash_list={},
        screenshot_detection=ScreenshotDetectionConfig(regions={}, rules=(), warnings=()),
    )


def auth_headers(client: TestClient) -> dict[str, str]:
    from backend import api

    response = client.post(
        "/auth/login",
        json={"username": api.config.console.auth_username, "password": api.config.console.auth_password},
    )
    if response.status_code != 200:
        raise AssertionError(response.text)
    return {"Authorization": f"Bearer {response.json()['token']}"}


def preview_jpeg(seed: int, *, width: int = 32, height: int = 18) -> bytes:
    image = np.full((height, width, 3), seed, dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    if not ok:
        raise AssertionError("failed to build preview jpg")
    return encoded.tobytes()


def preview_png(seed: int, *, width: int = 32, height: int = 18) -> bytes:
    image = np.full((height, width, 3), seed, dtype=np.uint8)
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise AssertionError("failed to build preview png")
    return encoded.tobytes()


@contextmanager
def fast_node_sleep():
    async def _yield_once(_seconds: float) -> None:
        await asyncio.sleep(0)

    with patch("ldplayer2_core.node._node_sleep", new=_yield_once):
        yield
