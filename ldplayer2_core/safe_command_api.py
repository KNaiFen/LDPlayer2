from __future__ import annotations

import asyncio
import os
import shlex

from .command_api import LDPlayerCommandAPI as _BaseLDPlayerCommandAPI
from .cpu_affinity import is_non_idle, read_list2
from .logger import log
from .temp_cleanup import delete_all_managed_temp_files, delete_managed_temp_files_for_node
from .utils import CommandExecutionError, async_run_exec


class LDPlayerCommandAPI(_BaseLDPlayerCommandAPI):
    """LDPlayer command API with fail-closed temp cleanup boundaries."""

    runtime = None

    def _hidden(self):
        return self.runtime is not None and (
            self.runtime.ops().launch_mode in ("hidden", "headless")
            or self.runtime.ops().hide_window_enabled
            or self.runtime.hidden()
        )

    async def _headless_identity(self, index):
        lookup = getattr(self.runtime, "headless_identity", None)
        if lookup is None:
            return await self.runtime.is_headless_instance(index)
        return await lookup(index)

    async def _headless_adb(self, index, *args, identity, retry_once: bool = False):
        adb = self.paths.adb.strip('"')
        serial = f"127.0.0.1:{5555 + 2 * int(index)}"
        connected = self.runtime.connected_adb if isinstance(identity, tuple) else {}
        quiet = {"log_error": False} if self.runtime.run is async_run_exec else {}
        while True:
            try:
                if connected.get(serial) != identity:
                    connected.pop(serial, None)
                    await self.runtime.run([adb, "connect", serial], timeout=5, log_output=False, **quiet)
                    if isinstance(identity, tuple) and await self.runtime.headless_identity(index) != identity:
                        break
                result = await self.runtime.run([adb, "-s", serial, *args], timeout=10, log_output=False, **quiet)
                connected[serial] = identity
                return result
            except asyncio.CancelledError:
                connected.pop(serial, None)
                raise
            except (CommandExecutionError, OSError, TimeoutError):
                connected.pop(serial, None)
                try:
                    await self.runtime.run([adb, "disconnect", serial], timeout=2, log_output=False, **quiet)
                except (CommandExecutionError, OSError, TimeoutError) as error:
                    log.debug("VM {} ADB disconnect failed: {}", index, error)
                if not retry_once:
                    raise
                retry_once = False
        raise CommandExecutionError(f"headless instance {index} changed")

    async def _headless_adb_tcp(self, index, shell_command, identity):
        if self.runtime.run is not async_run_exec:
            return False
        capturer = getattr(self.runtime, "adb_raw_capturer", None)
        if capturer is None:
            return False
        if await self.runtime.headless_identity(index) != identity:
            raise CommandExecutionError(f"headless instance {index} changed")
        serial = f"127.0.0.1:{5555 + 2 * int(index)}"
        try:
            await capturer._run_exec_ok(
                int(index), shell_command, 10.0, label="headless ADB command", prefer_network_serial=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if (
                getattr(error, "reason", None) == "transport_unavailable" or isinstance(error, ConnectionError)
            ) and not getattr(error, "submitted", False):
                return False
            capturer.clear_serial_cache(int(index))
            self.runtime.connected_adb.pop(serial, None)
            raise CommandExecutionError(f"headless ADB command failed: {error}") from error
        if await self.runtime.headless_identity(index) != identity:
            capturer.clear_serial_cache(int(index))
            self.runtime.connected_adb.pop(serial, None)
            raise CommandExecutionError(f"headless instance {index} changed during ADB command")
        self.runtime.connected_adb[serial] = identity
        return True

    async def launch(self, index, core_id=None):
        if self.runtime is not None and (os.name == "nt" or self.runtime.ops().vm_config_guard_enabled):
            return await self.runtime.launch(index)
        return await super().launch(index, core_id)

    async def quit(self, index, core_id=None):
        headless = self.runtime is not None and (
            self.runtime.ops().launch_mode == "headless" or await self.runtime.is_headless_instance(index)
        )
        if headless or self.runtime is not None and self.runtime.ops().graceful_shutdown_enabled:
            output = await self.runtime.shutdown(index)
        else:
            output = await super().quit(index, core_id)
            if self.runtime is not None:
                await self.runtime._collect_vm_memory_log(int(index))
        if self.runtime is not None and self.runtime.ops().performance_mode.enabled:
            kit = self.runtime.kit()
            if kit.root is not None and not any(is_non_idle(r) for r in (await self.runtime.list2()).values()):
                await self.runtime.wait_idle_service(kit)
        return output

    async def quitall(self, core_id=None):
        if self.runtime is not None:
            rows = await self.runtime.list2()
            orphaned = set(await self.runtime.orphaned_broker_indices())
            if self.runtime.ops().launch_mode == "headless":
                targets = {index for index, row in rows.items() if is_non_idle(row)} | orphaned
                await asyncio.gather(*(self.runtime.shutdown(index) for index in sorted(targets)))
                if self.runtime.ops().performance_mode.enabled:
                    kit = self.runtime.kit()
                    if kit.root is not None and not any(is_non_idle(r) for r in (await self.runtime.list2()).values()):
                        await self.runtime.wait_idle_service(kit)
                return None
            headless = [index for index, row in rows.items()
                        if is_non_idle(row) and await self.runtime.is_headless_instance(index)]
            headless.extend(index for index in orphaned if index not in headless)
            if headless:
                await asyncio.gather(*(self.quit(index, core_id) for index in headless))
                rows = {index: row for index, row in rows.items() if index not in set(headless)}
                if not any(is_non_idle(row) for row in rows.values()):
                    return None
        if self.runtime is not None and self.runtime.ops().graceful_shutdown_enabled:
            rows = await self.runtime.list2()
            await asyncio.gather(*(self.quit(i, core_id) for i, row in rows.items() if is_non_idle(row)))
            return None
        output = await super().quitall(core_id)
        if self.runtime is not None:
            for index, row in rows.items():
                if is_non_idle(row):
                    await self.runtime._collect_vm_memory_log(int(index))
        return output

    async def reboot(self, index, core_id=None, *, before_stop=None):
        if self.runtime is not None:
            ops = self.runtime.ops()
            if (os.name == "nt" or ops.vm_config_guard_enabled or self._hidden()
                    or ops.graceful_shutdown_enabled or ops.performance_mode.enabled
                    or await self.runtime.is_headless_instance(index)):
                return await self.runtime.reboot(index, before_stop=before_stop)
        if before_stop is not None:
            before_stop()
        output = await super().reboot(index, core_id)
        if self.runtime is not None:
            await self.runtime._collect_vm_memory_log(int(index))
        return output

    async def sort_window(self, core_id=None):
        if not self._hidden():
            return await super().sort_window(core_id)

    async def adb_restart(self, core_id: str | None = None) -> None:
        if self.runtime is not None:
            self.runtime.forget_adb_connection()
        if adb := self.paths.adb.strip('"'):
            await async_run_exec((adb, "kill-server"), timeout=10)
        else:
            await super().adb_restart(core_id)

    async def get_admission_sample(self, core_id: str | None = None) -> tuple[list[int], list[int]]:
        records = (await self.runtime.list2() if self.runtime is not None else
                   await read_list2((str(self.paths.ldconsole).strip('"'), "list2"), async_run_exec, timeout=3))
        return (
            [index for index, record in records.items() if record.android_started],
            [index for index, record in records.items() if is_non_idle(record)],
        )

    async def get_running_list(self, core_id: str | None = None):
        if self.runtime is not None:
            return [index for index, record in (await self.runtime.list2()).items() if record.android_started]
        return await super().get_running_list(core_id)

    async def tap(self, index, x, y, core_id=None):
        if self.runtime is not None:
            headless_mode = self.runtime.ops().launch_mode == "headless"
            if identity := await self._headless_identity(index):
                if await self._headless_adb_tcp(
                    index, shlex.join(("input", "tap", str(x), str(y))), identity,
                ):
                    return None
                return await self._headless_adb(index, "shell", "input", "tap", str(x), str(y), identity=identity)
            if headless_mode:
                raise CommandExecutionError(f"headless instance {index} is not running")
        return await super().tap(index, x, y, core_id)

    async def start_app(self, index, package_name, activity=None, core_id=None):
        if self.runtime is not None:
            headless_mode = self.runtime.ops().launch_mode == "headless"
            if identity := await self._headless_identity(index):
                package = str(package_name).strip()
                if activity:
                    component = activity if "/" in activity else f"{package}/{activity}"
                    if await self._headless_adb_tcp(
                        index, shlex.join(("am", "start", "-n", component)), identity,
                    ):
                        return None
                    return await self._headless_adb(index, "shell", "am", "start", "-n", component, identity=identity)
                if await self._headless_adb_tcp(
                    index,
                    shlex.join(("monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")),
                    identity,
                ):
                    return None
                return await self._headless_adb(index, "shell", "monkey", "-p", package,
                                                "-c", "android.intent.category.LAUNCHER", "1", identity=identity)
            if headless_mode:
                raise CommandExecutionError(f"headless instance {index} is not running")
        return await super().start_app(index, package_name, activity, core_id)

    async def screencap_to_shared_pictures(self, index, screenshot_name, core_id=None):
        if self.runtime is not None:
            headless_mode = self.runtime.ops().launch_mode == "headless"
            if identity := await self._headless_identity(index):
                path = shlex.quote(f"/mnt/shared/Pictures/Temp_Screenshots/{screenshot_name}.png")
                return await self._headless_adb(
                    index, "shell", f"/system/bin/screencap -p {path}; rc=$?; "
                    f'if [ "$rc" = 0 ]; then size=$(wc -c < {path} 2>/dev/null) && echo "__png_bytes=$size"; fi; '
                    'exit "$rc"', identity=identity, retry_once=True,
                )
            if headless_mode:
                raise CommandExecutionError(f"headless instance {index} is not running")
        return await super().screencap_to_shared_pictures(index, screenshot_name, core_id)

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
