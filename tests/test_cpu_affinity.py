from __future__ import annotations

import asyncio
import unittest
from typing import Any

from ldplayer2_core.config import cores_to_public_raw, cores_to_raw, parse_cores
from ldplayer2_core.cpu_affinity import (
    PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_SET_INFORMATION,
    CPUAffinityController,
    CpuAffinityError,
    ProcessAffinitySnapshot,
    WindowsProcessAffinityAPI,
    parse_ldplayer_list2,
    select_cpu_index,
)


class FakeWindowsKernel:
    def __init__(self, *, logical_processors: int = 16, pointer_bits: int = 64) -> None:
        self._logical_processors = logical_processors
        self._pointer_bits = pointer_bits
        self.processes: dict[int, dict[str, Any]] = {}
        self.open_calls: list[tuple[int, int]] = []
        self.close_calls: list[int] = []
        self.set_calls: list[tuple[int, int]] = []

    @property
    def pointer_bits(self) -> int:
        return self._pointer_bits

    def active_processor_count(self) -> int:
        return self._logical_processors

    def open_process(self, pid: int, access: int) -> int:
        self.open_calls.append((pid, access))
        if pid not in self.processes:
            raise CpuAffinityError("open_process_failed", "OpenProcess failed winerror=5")
        return pid

    def query_process_image_name(self, handle: int) -> str:
        return str(self.processes[handle]["path"])

    def get_process_affinity(self, handle: int) -> tuple[int, int]:
        process = self.processes[handle]
        return int(process["mask"]), int(process["system_mask"])

    def set_process_affinity(self, handle: int, mask: int) -> None:
        self.set_calls.append((handle, mask))
        self.processes[handle]["mask"] = mask

    def close_handle(self, handle: int) -> None:
        self.close_calls.append(handle)


class FakeProcessAPI:
    def __init__(self, *, logical_processors: int = 4, mask_width: int = 64) -> None:
        self._logical_processors = logical_processors
        self._mask_width = mask_width
        self.snapshots: dict[int, ProcessAffinitySnapshot | CpuAffinityError] = {}
        self.set_calls: list[tuple[int, int]] = []
        self.set_error: CpuAffinityError | None = None

    @property
    def mask_width(self) -> int:
        return self._mask_width

    def total_logical_processors(self) -> int:
        return self._logical_processors

    def read_process(self, pid: int) -> ProcessAffinitySnapshot:
        value = self.snapshots[pid]
        if isinstance(value, CpuAffinityError):
            raise value
        return value

    def set_single_cpu(self, pid: int, cpu_index: int) -> ProcessAffinitySnapshot:
        self.set_calls.append((pid, cpu_index))
        if self.set_error is not None:
            raise self.set_error
        current = self.read_process(pid)
        updated = ProcessAffinitySnapshot(
            pid=pid,
            executable_name=current.executable_name,
            process_mask=1 << cpu_index,
            system_mask=current.system_mask,
        )
        self.snapshots[pid] = updated
        return updated


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def snapshot(pid: int, mask: int, system_mask: int = 0xF) -> ProcessAffinitySnapshot:
    return ProcessAffinitySnapshot(
        pid=pid,
        executable_name="LdVBoxHeadless.exe",
        process_mask=mask,
        system_mask=system_mask,
    )


def core_config_raw() -> dict[str, Any]:
    return {
        "id": "default",
        "name": "Default",
        "token": "test-token",
        "paths": {
            "dnconsole": "D:/LDPlayer/dnconsole.exe",
            "ldconsole": "D:/LDPlayer/ldconsole.exe",
            "ldexe": "D:/LDPlayer/ld.exe",
            "adb": "D:/LDPlayer/adb.exe",
            "temp_folder": "D:/LDPlayer/Temp",
            "output_folder": "D:/LDPlayer/Output",
            "temp_screenshots": "C:/Users/Core/Pictures/Temp_Screenshots",
        },
        "global_settings": {
            "fps": 25,
            "audio": 1,
            "fastplay": 1,
            "cleanmode": 1,
        },
    }


class CpuAffinityConfigTests(unittest.TestCase):
    def test_core_setting_defaults_false_serializes_and_stays_publicly_safe(self) -> None:
        raw = core_config_raw()
        core = parse_cores([raw])[0]
        self.assertFalse(core.cpu_affinity_enabled)

        raw["cpu_affinity_enabled"] = True
        enabled = parse_cores([raw])
        self.assertTrue(cores_to_raw(enabled)[0]["cpu_affinity_enabled"])
        public = cores_to_public_raw(enabled)[0]
        self.assertTrue(public["cpu_affinity_enabled"])
        self.assertNotIn("token", public)

    def test_core_setting_rejects_non_boolean_values(self) -> None:
        raw = core_config_raw()
        raw["cpu_affinity_enabled"] = 1

        with self.assertRaisesRegex(ValueError, "must be boolean"):
            parse_cores([raw])


class List2ParserTests(unittest.TestCase):
    def test_parses_production_ten_field_output_with_sparse_indexes(self) -> None:
        output = "\n".join([
            "0,000不好用的白板,0,0,0,-1,-1,1280,720,240",
            "1,001釢粉丶东,131738,131566,1,12556,18188,1280,720,240",
            "12,012釢粉丶鹤,0,0,0,-1,-1,1280,720,240",
            "26,026釢粉丶臂,525566,132348,1,17980,796,1280,720,240",
            "not,a,valid,row",
        ])

        records = parse_ldplayer_list2(output)

        self.assertEqual(sorted(records), [0, 1, 12, 26])
        self.assertEqual(records[1].title, "001釢粉丶东")
        self.assertTrue(records[1].android_started)
        self.assertEqual(records[1].dnplayer_pid, 12556)
        self.assertEqual(records[1].vbox_pid, 18188)
        self.assertFalse(records[12].android_started)
        self.assertIsNone(records[12].vbox_pid)
        self.assertEqual(records[26].vbox_pid, 796)

    def test_parses_legacy_seven_fields_and_titles_containing_commas(self) -> None:
        records = parse_ldplayer_list2(
            "1,LDPlayer,2032678,1704928,1,7456,3500\n"
            "2,标题,包含,逗号,852422,590830,1,3772,3180"
        )

        self.assertEqual(records[1].vbox_pid, 3500)
        self.assertEqual(records[2].title, "标题,包含,逗号")
        self.assertEqual(records[2].vbox_pid, 3180)

    def test_parses_starting_state_two_with_and_without_vbox_pid(self) -> None:
        output = "\n".join([
            "0,000白板,62718420,28049592,2,35560,-1,1280,720,240",
            "1,001启动中,62718420,28049592,2,35561,23496,1280,720,240",
            "2,LegacyStarting,2032678,1704928,2,7456,3500",
        ])

        records = parse_ldplayer_list2(output)

        self.assertEqual(sorted(records), [0, 1, 2])
        self.assertFalse(records[0].android_started)
        self.assertTrue(records[0].starting)
        self.assertEqual(records[0].dnplayer_pid, 35560)
        self.assertIsNone(records[0].vbox_pid)
        self.assertFalse(records[1].android_started)
        self.assertTrue(records[1].starting)
        self.assertEqual(records[1].dnplayer_pid, 35561)
        self.assertEqual(records[1].vbox_pid, 23496)
        self.assertFalse(records[2].android_started)
        self.assertTrue(records[2].starting)
        self.assertEqual(records[2].dnplayer_pid, 7456)
        self.assertEqual(records[2].vbox_pid, 3500)

    def test_ignores_malformed_rows_without_falling_back_to_legacy_shape(self) -> None:
        records = parse_ldplayer_list2(
            "1,target,invalid,1,1,200,100,1280,720,240\n"
            "2,target,1,1,3,200,101,1280,720,240"
        )

        self.assertEqual(records, {})


class CpuSelectionTests(unittest.TestCase):
    def test_sequential_and_overflow_order_for_sixteen_processors(self) -> None:
        masks: list[int] = []
        selected: list[int] = []
        for _ in range(33):
            cpu_index = select_cpu_index(0xFFFF, masks)
            selected.append(cpu_index)
            masks.append(1 << cpu_index)

        self.assertEqual(selected[:16], list(range(16)))
        self.assertEqual(selected[16:32], list(reversed(range(16))))
        self.assertEqual(selected[32], 15)

    def test_reuses_lowest_free_cpu_and_ignores_multibit_masks(self) -> None:
        masks = [1 << index for index in range(16) if index != 3]
        masks.append(0xFFFF)

        self.assertEqual(select_cpu_index(0xFFFF, masks), 3)
        self.assertEqual(select_cpu_index(0x1, [0x1, 0x1]), 0)
        self.assertEqual(select_cpu_index((1 << 64) - 1, []), 0)


class WindowsProcessAffinityAPITests(unittest.TestCase):
    def test_validates_name_sets_expected_bit_and_closes_handle(self) -> None:
        gateway = FakeWindowsKernel()
        gateway.processes[18188] = {
            "path": "D:/Game/LEIDIAN/LDPlayer4/LdVBoxHeadless.exe",
            "mask": 0xFFFF,
            "system_mask": 0xFFFF,
        }
        api = WindowsProcessAffinityAPI(gateway)

        result = api.set_single_cpu(18188, 15)

        self.assertEqual(result.process_mask, 0x8000)
        self.assertEqual(gateway.set_calls, [(18188, 0x8000)])
        self.assertEqual(
            gateway.open_calls,
            [(18188, PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_INFORMATION)],
        )
        self.assertEqual(gateway.close_calls, [18188])

    def test_rejects_pid_reuse_and_still_closes_handle(self) -> None:
        gateway = FakeWindowsKernel()
        gateway.processes[18188] = {
            "path": "C:/Windows/System32/notepad.exe",
            "mask": 0xFFFF,
            "system_mask": 0xFFFF,
        }
        api = WindowsProcessAffinityAPI(gateway)

        with self.assertRaisesRegex(CpuAffinityError, "unexpected process"):
            api.read_process(18188)

        self.assertEqual(gateway.set_calls, [])
        self.assertEqual(gateway.close_calls, [18188])

    def test_permission_failure_does_not_attempt_to_close_missing_handle(self) -> None:
        gateway = FakeWindowsKernel()
        api = WindowsProcessAffinityAPI(gateway)

        with self.assertRaisesRegex(CpuAffinityError, "winerror=5"):
            api.read_process(999)

        self.assertEqual(gateway.close_calls, [])


class CpuAffinityControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_polls_until_pid_appears_then_uses_lowest_free_cpu(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            100: snapshot(100, 0xF),
            101: snapshot(101, 0x1),
            102: snapshot(102, 0x2),
        }
        outputs = [
            "1,target,0,0,0,-1,-1,1280,720,240",
            "\n".join([
                "1,target,1,1,1,200,100,1280,720,240",
                "2,other-a,1,1,1,201,101,1280,720,240",
                "3,other-b,1,1,1,202,102,1280,720,240",
            ]),
        ]
        calls: list[tuple[str, float]] = []

        async def run_list2(path: str, timeout: float) -> str:
            calls.append((path, timeout))
            return outputs.pop(0)

        clock = FakeClock()
        controller = CPUAffinityController(
            process_api,
            clock=clock,
            sleep=clock.sleep,
            list2_runner=run_list2,
        )

        result = await controller.apply_after_start(1, "D:/LDPlayer/ldconsole.exe")

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["pid"], 100)
        self.assertEqual(result["cpu_index"], 2)
        self.assertEqual(result["mask"], "0x4")
        self.assertEqual(process_api.set_calls, [(100, 2)])
        self.assertEqual(len(calls), 2)

    async def test_keeps_existing_single_cpu_binding(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots[100] = snapshot(100, 0x8)

        async def run_list2(_path: str, _timeout: float) -> str:
            return "1,target,1,1,1,200,100,1280,720,240"

        controller = CPUAffinityController(process_api, list2_runner=run_list2)
        result = await controller.apply_after_start(1, "ldconsole.exe")

        self.assertEqual(result["status"], "already_bound")
        self.assertEqual(result["cpu_index"], 3)
        self.assertEqual(process_api.set_calls, [])

    async def test_reboot_waits_for_pid_to_change_before_binding(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            90: snapshot(90, 0x1),
            100: snapshot(100, 0xF),
        }
        outputs = [
            "1,target,1,1,1,190,90,1280,720,240",
            "1,target,1,1,1,200,100,1280,720,240",
        ]

        async def run_list2(_path: str, _timeout: float) -> str:
            return outputs.pop(0)

        clock = FakeClock()
        controller = CPUAffinityController(
            process_api,
            clock=clock,
            sleep=clock.sleep,
            list2_runner=run_list2,
        )
        result = await controller.apply_after_start(
            1,
            "ldconsole.exe",
            previous_pid=90,
        )

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["pid"], 100)
        self.assertEqual(process_api.set_calls, [(100, 0)])
        self.assertEqual(outputs, [])

    async def test_known_pid_skips_polling_and_takes_one_load_balance_snapshot(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            100: snapshot(100, 0xF),
            101: snapshot(101, 0x1),
        }
        calls = 0

        async def run_list2(_path: str, _timeout: float) -> str:
            nonlocal calls
            calls += 1
            return "1,target,10,20,2,200,100,1280,720,240\n2,other,10,20,2,201,101,1280,720,240"

        controller = CPUAffinityController(process_api, list2_runner=run_list2)
        result = await controller.apply_after_start(1, "ldconsole.exe", previous_pid=90, known_pid=100)

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["pid"], 100)
        self.assertEqual(result["cpu_index"], 1)
        self.assertEqual(calls, 1)

    async def test_known_pid_already_bound_skips_snapshot_and_failure_uses_tracked_load(self) -> None:
        api = FakeProcessAPI()
        api.snapshots = {100: snapshot(100, 0x1), 101: snapshot(101, 0xF)}
        calls = 0

        async def unavailable(_timeout):
            nonlocal calls
            calls += 1
            raise TimeoutError("list2")

        controller = CPUAffinityController(api, records_provider=unavailable)
        first = await controller.apply_after_start(1, "ldconsole.exe", known_pid=100)
        self.assertEqual(first["status"], "already_bound")
        self.assertEqual(calls, 0)
        second = await controller.apply_after_start(2, "ldconsole.exe", known_pid=101)
        self.assertEqual(second["cpu_index"], 1)
        self.assertEqual(calls, 1)

    async def test_reboot_binds_same_pid_after_poll_window(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots[90] = snapshot(90, 0xF)

        async def run_list2(_path: str, _timeout: float) -> str:
            return "1,target,1,1,1,190,90,1280,720,240"

        clock = FakeClock()
        controller = CPUAffinityController(
            process_api,
            poll_timeout_seconds=1,
            poll_interval_seconds=0.5,
            clock=clock,
            sleep=clock.sleep,
            list2_runner=run_list2,
        )
        result = await controller.apply_after_start(
            1,
            "ldconsole.exe",
            previous_pid=90,
        )

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["pid"], 90)
        self.assertEqual(process_api.set_calls, [(90, 0)])
        self.assertEqual(clock.now, 1)

    async def test_timeout_and_permission_errors_become_warnings(self) -> None:
        clock = FakeClock()

        async def no_pid(_path: str, _timeout: float) -> str:
            return "1,target,0,0,0,-1,-1,1280,720,240"

        timeout_controller = CPUAffinityController(
            FakeProcessAPI(),
            poll_timeout_seconds=1,
            poll_interval_seconds=0.5,
            clock=clock,
            sleep=clock.sleep,
            list2_runner=no_pid,
        )
        timeout_result = await timeout_controller.apply_after_start(1, "ldconsole.exe")
        self.assertEqual(timeout_result["status"], "warning")
        self.assertEqual(timeout_result["warning_code"], "vbox_pid_timeout")

        denied_api = FakeProcessAPI()
        denied_api.snapshots[100] = CpuAffinityError(
            "open_process_failed",
            "OpenProcess failed winerror=5",
        )

        async def target_pid(_path: str, _timeout: float) -> str:
            return "1,target,1,1,1,200,100,1280,720,240"

        denied_controller = CPUAffinityController(denied_api, list2_runner=target_pid)
        denied_result = await denied_controller.apply_after_start(1, "ldconsole.exe")
        self.assertEqual(denied_result["status"], "warning")
        self.assertEqual(denied_result["warning_code"], "open_process_failed")
        self.assertEqual(denied_result["pid"], 100)
        self.assertEqual(denied_result["logical_processor_count"], 4)
        self.assertEqual(denied_api.set_calls, [])

    async def test_set_failure_reports_attempted_cpu_and_mask(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            100: snapshot(100, 0xF),
            101: snapshot(101, 0x1),
        }
        process_api.set_error = CpuAffinityError(
            "set_affinity_failed",
            "SetProcessAffinityMask failed winerror=5",
        )

        async def run_list2(_path: str, _timeout: float) -> str:
            return "\n".join([
                "1,target,1,1,1,200,100,1280,720,240",
                "2,other,1,1,1,201,101,1280,720,240",
            ])

        controller = CPUAffinityController(process_api, list2_runner=run_list2)
        result = await controller.apply_after_start(1, "ldconsole.exe")

        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["warning_code"], "set_affinity_failed")
        self.assertEqual(result["pid"], 100)
        self.assertEqual(result["cpu_index"], 1)
        self.assertEqual(result["mask"], "0x2")
        self.assertEqual(result["logical_processor_count"], 4)
        self.assertEqual(result["available_processor_count"], 4)

    async def test_binds_immediately_during_starting_state_two(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            100: snapshot(100, 0xF),
        }
        outputs = [
            "1,target,10,20,2,200,-1,1280,720,240",
            "1,target,10,20,2,200,100,1280,720,240",
        ]

        async def run_list2(_path: str, _timeout: float) -> str:
            return outputs.pop(0)

        clock = FakeClock()
        controller = CPUAffinityController(
            process_api,
            clock=clock,
            sleep=clock.sleep,
            list2_runner=run_list2,
        )

        result = await controller.apply_after_start(1, "ldconsole.exe")

        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["pid"], 100)
        self.assertEqual(result["cpu_index"], 0)
        self.assertEqual(result["mask"], "0x1")
        self.assertEqual(process_api.set_calls, [(100, 0)])

    async def test_concurrent_apply_after_start_assigns_distinct_cpus(self) -> None:
        process_api = FakeProcessAPI()
        process_api.snapshots = {
            100: snapshot(100, 0xF),
            101: snapshot(101, 0xF),
        }
        both_polled = asyncio.Event()
        polled_count = 0
        snapshots_by_call = [
            "1,node-1,10,20,2,200,100,1280,720,240\n2,node-2,0,0,0,-1,-1,1280,720,240",
            "1,node-1,0,0,0,-1,-1,1280,720,240\n2,node-2,10,20,2,201,101,1280,720,240",
        ]

        async def run_list2(_path: str, _timeout: float) -> str:
            nonlocal polled_count
            index = polled_count
            polled_count += 1
            if polled_count == 2:
                both_polled.set()
            await both_polled.wait()
            return snapshots_by_call[index]

        controller = CPUAffinityController(process_api, list2_runner=run_list2)
        first, second = await asyncio.gather(
            controller.apply_after_start(1, "ldconsole.exe"),
            controller.apply_after_start(2, "ldconsole.exe"),
        )

        self.assertEqual(first["status"], "applied")
        self.assertEqual(second["status"], "applied")
        self.assertEqual({first["cpu_index"], second["cpu_index"]}, {0, 1})

    async def test_more_than_sixty_four_processors_is_reported_before_list2(self) -> None:
        process_api = FakeProcessAPI(logical_processors=65)
        called = False

        async def run_list2(_path: str, _timeout: float) -> str:
            nonlocal called
            called = True
            return ""

        controller = CPUAffinityController(process_api, list2_runner=run_list2)
        result = await controller.apply_after_start(1, "ldconsole.exe")

        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["warning_code"], "unsupported_processor_groups")
        self.assertFalse(called)
