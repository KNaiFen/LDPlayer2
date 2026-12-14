from __future__ import annotations

import asyncio

from .command_api import LDPlayerCommandAPI as _BaseLDPlayerCommandAPI
from .temp_cleanup import delete_all_managed_temp_files, delete_managed_temp_files_for_node


class LDPlayerCommandAPI(_BaseLDPlayerCommandAPI):
    """LDPlayer command API with fail-closed temp cleanup boundaries."""

    async def delete_all_temp_files(self, core_id: str | None = None) -> None:
        _ = core_id
        await asyncio.to_thread(
            delete_all_managed_temp_files,
            self.paths.temp_folder,
            self.paths.temp_screenshots,
        )

    async def delete_number_temp_files(
        self,
        target_number: str,
        core_id: str | None = None,
    ) -> None:
        _ = core_id
        await asyncio.to_thread(
            delete_managed_temp_files_for_node,
            self.paths.temp_folder,
            target_number,
        )
