from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from ldplayer2_core.ld5_runtime import LD5Runtime
from ldplayer2_core.ops_kit import FLEET, HeadlessIdentityError, OpsKit


class LD5HeadlessPidRetryTests(unittest.IsolatedAsyncioTestCase):
    def kit(self, *codes, error=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.calls = []
        responses = iter(codes)

        async def run(argv, **kwargs):
            if "--version" in argv:
                return "7.4.0"
            action = argv[argv.index("-Action") + 1]
            self.calls.append(action)
            code = next(responses)
            result = {"schema_version": 1, "tool": FLEET, "action": action, "ok": code == "success",
                      "data": {"service_ownership": [], "ServicePids": [], "Instances": []}}
            if code is not None:
                result["error_code"] = code
            if not result["ok"]:
                result["error"] = error or f"Cannot identify LD5 headless PID {len(self.calls)} from path and --comment."
            argv[argv.index("-ResultJsonPath") + 1].write_text(json.dumps(result), encoding="utf-8")

        self.enterContext(patch("ldplayer2_core.ops_kit.shutil.which", return_value="pwsh"))
        return OpsKit(root / "kit", root, root / "work", run=run)

    async def test_status_retries_transient_once_after_configured_delay(self):
        kit = self.kit("headless_pid_identity_transient", "success")
        with patch("ldplayer2_core.ops_kit.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await kit.status(checked=True)
        self.assertEqual(result["verified_runtime_mode"], "stock")
        self.assertEqual(self.calls, ["Status", "Status"])
        sleep.assert_awaited_once_with(0.35)

    async def test_legacy_text_retries_once_and_second_failure_is_raised(self):
        kit = self.kit(None, "headless_pid_identity_transient")
        kit.headless_identity_retry_seconds = 0
        with self.assertRaisesRegex(HeadlessIdentityError, "Cannot identify LD5 headless PID 2"):
            await kit.invoke(FLEET, "Status", checked=True)
        self.assertEqual(self.calls, ["Status", "Status"])

    async def test_invalid_identity_and_non_status_do_not_retry(self):
        kit = self.kit("headless_pid_identity_invalid", "headless_pid_identity_transient")
        with self.assertRaisesRegex(HeadlessIdentityError, "Cannot identify LD5 headless PID 1"):
            await kit.status(checked=True)
        result = await kit.invoke(FLEET, "TuneRunning", checked=True)
        self.assertFalse(result["ok"])
        self.assertEqual(self.calls, ["Status", "TuneRunning"])

    async def test_identity_failure_blocks_all_launch_modes_without_isolated_service(self):
        for code, error, attempts in (
            ("fleet_operation_failed", "Cannot identify LD5 headless PID 811", 2),
            ("fleet_operation_failed", "Multiple headless processes report VM 1", 1),
            ("fleet_operation_failed", "Multiple UI processes report VM 1", 1),
            ("", "Multiple UI processes report VM 1", 1),
            ("headless_pid_identity_transient", "missing metadata", 2),
            ("headless_pid_identity_invalid", "PID refresh CIM failure", 1),
        ):
            for mode in ("standard", "hidden", "headless"):
                with self.subTest(code=code, error=error, mode=mode):
                    kit = self.kit(*([code] * attempts), error=error)
                    kit.headless_identity_retry_seconds = 0
                    ops = SimpleNamespace(launch_mode=mode, performance_mode=SimpleNamespace(enabled=True),
                                          vm_config_guard_enabled=False, hide_window_enabled=False)
                    runtime = LD5Runtime(lambda: SimpleNamespace(ldconsole="fake"), lambda: ops, lambda: kit,
                                         run=AsyncMock())
                    runtime.processes = AsyncMock(return_value=[])
                    with patch.object(kit, "manifest", return_value={"files": {}}), \
                            self.assertRaisesRegex(HeadlessIdentityError, error):
                        await runtime.launch(1)
                    self.assertEqual(self.calls, ["Status"] * attempts)
                    runtime.run.assert_not_awaited()
