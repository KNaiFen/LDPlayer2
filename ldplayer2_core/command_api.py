from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import cv2

from .config import AppConfig, EmulatorPaths, GlobalSettings, load_config, parse_screenshot_detection
from .detection import inspect_screenshot_pair_detailed
from .utils import (
    async_listdir,
    async_move,
    async_path_exists,
    async_remove_file,
    async_run_cmd,
)


class LDPlayerCommandAPI:
    """Thin async API around LDPlayer commands.

    Command strings intentionally match the original LDPlayer2.py behavior.
    """

    def __init__(
        self,
        paths: EmulatorPaths | None = None,
        global_settings: GlobalSettings | None = None,
        config: AppConfig | None = None,
    ) -> None:
        self.config = config or load_config()
        self.paths = paths or self.config.paths
        self.global_settings = global_settings or self.config.global_settings

    async def run_raw(self, command: str, timeout: int = 10, encoding: str = "utf-8") -> str | None:
        return await async_run_cmd(command, timeout, encoding)

    async def globalsetting(self, core_id: str | None = None) -> str | None:
        _ = core_id
        settings = self.global_settings
        return await async_run_cmd(
            f"{self.paths.ldconsole} globalsetting --fps {settings.fps} --audio {settings.audio} "
            f"--fastplay {settings.fastplay} --cleanmode {settings.cleanmode}"
        )

    async def launch(self, index: int, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f"{self.paths.ldconsole} launch --index {index}")

    async def quit(self, index: int, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f"{self.paths.ldconsole} quit --index {index}")

    async def quitall(self, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f"{self.paths.ldconsole} quitall")

    async def reboot(self, index: int, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f"{self.paths.ldconsole} reboot --index {index}")

    async def sort_window(self, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f"{self.paths.ldconsole} sortWnd")

    async def tap(self, index: int, x: int, y: int, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(f'{self.paths.ldexe} -s {index} "input tap {x} {y}"')

    async def start_app(self, index: int, package_name: str, activity: str | None = None, core_id: str | None = None) -> str | None:
        _ = core_id
        package = str(package_name).strip()
        activity_text = str(activity or "").strip()
        if activity_text:
            component = activity_text if "/" in activity_text else f"{package}/{activity_text}"
            return await async_run_cmd(f'{self.paths.ldexe} -s {index} "am start -n {component}"')
        return await async_run_cmd(f'{self.paths.ldexe} -s {index} "monkey -p {package} -c android.intent.category.LAUNCHER 1"')

    async def screencap_to_shared_pictures(self, index: int, screenshot_name: str, core_id: str | None = None) -> str | None:
        _ = core_id
        return await async_run_cmd(
            f'{self.paths.ldexe} -s {index} "/system/bin/screencap -p '
            f'/mnt/shared/Pictures/Temp_Screenshots/{screenshot_name}.png"'
        )

    async def adb_restart(self, core_id: str | None = None) -> None:
        _ = core_id
        await async_run_cmd("adb kill-server")

    async def get_running_list(self, core_id: str | None = None) -> list[int] | bool:
        _ = core_id
        try:
            data = await async_run_cmd(f"{self.paths.ldconsole} list2", 3, encoding="gbk")
            if data is None:
                return False
            lines = data.strip().split("\n")
            list2_dict: dict[str, list[str]] = {}
            running_list: list[int] = []
            for line in lines:
                fields = line.split(",")
                key = fields[0]
                value = [field.strip() for field in fields[1:]]
                list2_dict[key] = value
            for key in list2_dict:
                if list2_dict[key][3] == "1":
                    running_list.append(int(key))
            return running_list
        except Exception:
            return False

    async def move_shared_screenshot_to_temp(self, screenshot_name: str, core_id: str | None = None) -> bool:
        _ = core_id
        src = f"{self.paths.temp_screenshots}/{screenshot_name}.png"
        dst = f"{self.paths.temp_folder}/{screenshot_name}.png"
        if await async_path_exists(src):
            await async_move(src, dst)
            return True
        return False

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
    ) -> dict[str, Any]:
        await self.screencap_to_shared_pictures(index, screenshot_name, core_id=core_id)
        moved = await self.move_shared_screenshot_to_temp(screenshot_name, core_id=core_id)
        result: dict[str, Any] = {
            "moved_to_host": moved,
            "screenshot_name": screenshot_name,
            "actions": [],
            "inspection": {
                "status": "skipped",
                "actions": [],
                "matches": [],
                "matched_rule_id": None,
                "matched_action": None,
                "skipped_reason": None,
                "details": {},
            },
        }
        if not moved or previous_screenshot_name is None:
            result["inspection"]["skipped_reason"] = "not_moved" if not moved else "missing_previous_screenshot"
            return result
        previous_path = Path(self.paths.temp_folder) / f"{previous_screenshot_name}.png"
        now_path = Path(self.paths.temp_folder) / f"{screenshot_name}.png"
        previous_exists = previous_path.exists()
        now_exists = now_path.exists()
        previous_size = previous_path.stat().st_size if previous_exists else 0
        now_size = now_path.stat().st_size if now_exists else 0
        result["inspection"]["details"] = {
            "previous_exists": previous_exists,
            "now_exists": now_exists,
            "previous_size": previous_size,
            "now_size": now_size,
            "min_screenshot_bytes": min_screenshot_bytes,
        }
        if (
            not previous_exists
            or not now_exists
            or previous_size <= min_screenshot_bytes
            or now_size <= min_screenshot_bytes
        ):
            result["inspection"]["skipped_reason"] = "invalid_screenshot"
            return result
        detection_config = parse_screenshot_detection(
            detection,
            hash_list=hash_list or self.config.hash_list,
            click_targets={
                key: tuple(value)
                for key, value in (click_targets or self.config.click_targets).items()
            },
        )
        inspection = inspect_screenshot_pair_detailed(
            str(previous_path),
            str(now_path),
            detection_config,
            hash_list or self.config.hash_list,
            click_targets or self.config.click_targets,
        )
        result["inspection"] = inspection
        result["actions"] = inspection["actions"]
        return result

    async def capture_preview(
        self,
        index: int,
        quality: int = 80,
        screenshot_name: str | None = None,
        core_id: str | None = None,
    ) -> dict[str, Any]:
        screenshot_name = screenshot_name or f"{index}_preview"
        await self.screencap_to_shared_pictures(index, screenshot_name, core_id=core_id)
        moved = await self.move_shared_screenshot_to_temp(screenshot_name, core_id=core_id)
        path = Path(self.paths.temp_folder) / f"{screenshot_name}.png"
        if not moved or not path.exists():
            return {"moved_to_host": False, "screenshot_name": screenshot_name}
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            return {"moved_to_host": True, "screenshot_name": screenshot_name, "encoded": False}
        ok, encoded = cv2.imencode(
            ".jpg",
            image,
            [int(cv2.IMWRITE_JPEG_QUALITY), max(1, min(100, int(quality)))],
        )
        if not ok:
            return {"moved_to_host": True, "screenshot_name": screenshot_name, "encoded": False}
        preview_path = Path(self.paths.temp_folder) / f"{screenshot_name}.jpg"
        preview_path.write_bytes(encoded.tobytes())
        return {
            "moved_to_host": True,
            "encoded": True,
            "screenshot_name": screenshot_name,
            "path": str(preview_path),
        }

    async def delete_all_temp_files(self, core_id: str | None = None) -> None:
        _ = core_id
        for folder in (self.paths.temp_folder, self.paths.temp_screenshots):
            for filename in await async_listdir(folder):
                file_path = os.path.join(folder, filename)
                await async_remove_file(file_path)

    async def delete_number_temp_files(self, target_number: str, core_id: str | None = None) -> None:
        _ = core_id
        for filename in await async_listdir(self.paths.temp_folder):
            number = filename.split("_", 1)[0]
            if number == target_number:
                file_path = os.path.join(self.paths.temp_folder, filename)
                await async_remove_file(file_path)
