from __future__ import annotations

from .events import LaunchDeferred

from typing import Protocol
from typing import Any


class EmulatorCommandAPI(Protocol):
    async def run_raw(self, command: str, timeout: int = 10, encoding: str = "utf-8") -> str | None: ...

    async def globalsetting(self, core_id: str | None = None) -> str | None: ...

    async def launch(self, index: int, core_id: str | None = None) -> str | LaunchDeferred | None: ...

    async def quit(self, index: int, core_id: str | None = None) -> str | None: ...

    async def quitall(self, core_id: str | None = None) -> str | None: ...

    async def reboot(self, index: int, core_id: str | None = None) -> str | LaunchDeferred | None: ...

    async def sort_window(self, core_id: str | None = None) -> str | None: ...

    async def tap(self, index: int, x: int, y: int, core_id: str | None = None) -> str | None: ...

    async def start_app(self, index: int, package_name: str, activity: str | None = None, core_id: str | None = None) -> str | None: ...

    async def screencap_to_shared_pictures(self, index: int, screenshot_name: str, core_id: str | None = None) -> str | None: ...

    async def adb_restart(self, core_id: str | None = None) -> None: ...

    async def get_running_list(self, core_id: str | None = None) -> list[int] | bool: ...

    async def move_shared_screenshot_to_temp(self, screenshot_name: str, core_id: str | None = None) -> bool: ...

    async def screenshot_inspect(
        self,
        index: int,
        screenshot_name: str,
        previous_screenshot_name: str | None = None,
        detection: dict[str, Any] | None = None,
        hash_list: dict[str, str] | None = None,
        click_targets: dict[str, Any] | None = None,
        min_screenshot_bytes: int = 0,
        core_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def capture_preview(
        self,
        index: int,
        quality: int = 80,
        screenshot_name: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
    ) -> dict[str, Any]: ...

    async def publish_screenshot_preview(
        self,
        index: int,
        screenshot_name: str,
        quality: int = 80,
        captured_at: str | None = None,
        core_id: str | None = None,
        compression_mode: str = "core",
        event_preview: bool = False,
    ) -> dict[str, Any]: ...

    async def delete_all_temp_files(self, core_id: str | None = None) -> None: ...

    async def delete_number_temp_files(self, target_number: str, core_id: str | None = None) -> None: ...
