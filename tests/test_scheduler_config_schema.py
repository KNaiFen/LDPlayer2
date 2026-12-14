from __future__ import annotations

import unittest

from ldplayer2_core.config import RuntimeSettings, scheduler_config_to_raw, validate_scheduler_raw


def runtime_settings() -> RuntimeSettings:
    return RuntimeSettings(
        max_running_nodes=1,
        screenshot_interval_seconds=120,
        loop_interval_seconds=5,
        idle_reset_sleep_seconds=1,
        adb_restart_sleep_seconds=1,
        patch_death_extra_minutes=1,
        cooldown_minutes=1,
        random_sleep_base_seconds=0,
        random_sleep_extra_seconds=0,
        min_screenshot_bytes=1,
    )


class SchedulerConfigSchemaTests(unittest.TestCase):
    def test_legacy_scheduler_is_normalized_to_schema_v2(self) -> None:
        scheduler, warnings = validate_scheduler_raw(
            {
                "modes": {
                    "Run_PIG": {
                        "repeat_last_cycle": True,
                        "sequence": [
                            {
                                "cycle": 1,
                                "priority": "normal",
                                "require_success": True,
                                "death_minutes": 110,
                            },
                        ],
                    },
                },
                "plans": [
                    {
                        "id": "normal_cycle",
                        "name": "常规循环计划",
                        "schedule": [
                            {"start": "00:00", "end": "23:59", "mode": "Run_PIG"},
                        ],
                    },
                ],
            },
            (),
            runtime_settings(),
        )

        self.assertEqual(warnings, ())
        normalized = scheduler_config_to_raw(scheduler)
        self.assertEqual(normalized["schema_version"], 2)
        self.assertEqual(normalized["modes"][0]["id"], "Run_PIG")
        self.assertEqual(normalized["modes"][0]["name"], "Run_PIG")
        self.assertEqual(normalized["plans"][0]["schedule"][0]["mode_id"], "Run_PIG")
        self.assertNotIn("mode", normalized["plans"][0]["schedule"][0])

    def test_schema_v2_scheduler_accepts_mode_name_and_mode_id_reference(self) -> None:
        scheduler, _ = validate_scheduler_raw(
            {
                "schema_version": 2,
                "modes": [
                    {
                        "id": "Run_PIG",
                        "name": "跑猪模式",
                        "repeat_last_cycle": True,
                        "sequence": [
                            {
                                "cycle": 1,
                                "priority": "normal",
                                "require_success": True,
                                "death_minutes": 110,
                            },
                        ],
                    },
                ],
                "plans": [
                    {
                        "id": "normal_cycle",
                        "name": "常规循环计划",
                        "schedule": [
                            {"start": "00:00", "end": "23:59", "mode_id": "Run_PIG"},
                        ],
                    },
                ],
            },
            (),
            runtime_settings(),
        )

        self.assertEqual(scheduler.modes["Run_PIG"].name, "跑猪模式")
        self.assertEqual(scheduler.plans[0].schedule[0].mode_id, "Run_PIG")

    def test_sequence_step_accepts_active_tasks(self) -> None:
        scheduler, _ = validate_scheduler_raw(
            {
                "schema_version": 2,
                "modes": [
                    {
                        "id": "Run_PIG",
                        "name": "跑猪模式",
                        "repeat_last_cycle": True,
                        "sequence": [
                            {
                                "cycle": 1,
                                "priority": "quick",
                                "require_success": False,
                                "death_minutes": 2,
                                "active_tasks": [
                                    {
                                        "id": "OpenApp",
                                        "name": "启动APP并点击",
                                        "enabled": True,
                                        "start_after_seconds": 30,
                                        "steps": [
                                            {"type": "launch_app", "package_name": "com.example.app"},
                                            {"type": "wait", "seconds": 2},
                                            {"type": "tap", "x": 520, "y": 360},
                                        ],
                                    }
                                ],
                            },
                        ],
                    },
                ],
                "plans": [
                    {
                        "id": "normal_cycle",
                        "name": "常规循环计划",
                        "schedule": [
                            {"start": "00:00", "end": "23:59", "mode_id": "Run_PIG"},
                        ],
                    },
                ],
            },
            (),
            runtime_settings(),
        )

        step = scheduler.modes["Run_PIG"].sequence[0]
        self.assertEqual(step.active_tasks[0].id, "OpenApp")
        self.assertEqual(step.active_tasks[0].steps[0].type, "launch_app")
        self.assertEqual(step.active_tasks[0].steps[2].x, 520)
        normalized = scheduler_config_to_raw(scheduler)
        task = normalized["modes"][0]["sequence"][0]["active_tasks"][0]
        self.assertEqual(task["steps"][0]["package_name"], "com.example.app")
        self.assertEqual(task["steps"][2]["y"], 360)

    def test_active_task_validation_rejects_duplicates_and_late_tasks(self) -> None:
        base = {
            "schema_version": 2,
            "modes": [
                {
                    "id": "Run",
                    "name": "普通模式",
                    "sequence": [
                        {
                            "cycle": 1,
                            "priority": "normal",
                            "require_success": True,
                            "death_minutes": 1,
                            "active_tasks": [
                                {
                                    "id": "OpenApp",
                                    "start_after_seconds": 70,
                                    "steps": [{"type": "tap", "x": 1, "y": 2}],
                                },
                            ],
                        },
                    ],
                },
            ],
            "plans": [],
        }
        with self.assertRaisesRegex(ValueError, "active task.*death_minutes"):
            validate_scheduler_raw(base, (), runtime_settings())

        base["modes"][0]["sequence"][0]["active_tasks"] = [
            {"id": "Same", "start_after_seconds": 1, "steps": [{"type": "tap", "x": 1, "y": 2}]},
            {"id": "Same", "start_after_seconds": 2, "steps": [{"type": "tap", "x": 3, "y": 4}]},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate active task"):
            validate_scheduler_raw(base, (), runtime_settings())

    def test_scheduler_mode_names_must_be_unique(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate scheduler mode name"):
            validate_scheduler_raw(
                {
                    "schema_version": 2,
                    "modes": [
                        {
                            "id": "Run_A",
                            "name": "重复模式",
                            "sequence": [
                                {"cycle": 1, "priority": "normal", "require_success": True, "death_minutes": 1},
                            ],
                        },
                        {
                            "id": "Run_B",
                            "name": "重复模式",
                            "sequence": [
                                {"cycle": 1, "priority": "normal", "require_success": True, "death_minutes": 1},
                            ],
                        },
                    ],
                    "plans": [],
                },
                (),
                runtime_settings(),
            )

    def test_scheduler_plan_names_must_be_unique(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate scheduler plan name"):
            validate_scheduler_raw(
                {
                    "schema_version": 2,
                    "modes": [
                        {
                            "id": "Run",
                            "name": "普通模式",
                            "sequence": [
                                {"cycle": 1, "priority": "normal", "require_success": True, "death_minutes": 1},
                            ],
                        },
                    ],
                    "plans": [
                        {"id": "main", "name": "重复计划", "schedule": []},
                        {"id": "other", "name": "重复计划", "schedule": []},
                    ],
                },
                (),
                runtime_settings(),
            )

    def test_schedule_window_must_reference_mode_id(self) -> None:
        with self.assertRaisesRegex(ValueError, "references unknown mode"):
            validate_scheduler_raw(
                {
                    "schema_version": 2,
                    "modes": [
                        {
                            "id": "Run",
                            "name": "普通模式",
                            "sequence": [
                                {"cycle": 1, "priority": "normal", "require_success": True, "death_minutes": 1},
                            ],
                        },
                    ],
                    "plans": [
                        {
                            "id": "main",
                            "name": "常规计划",
                            "schedule": [
                                {"start": "00:00", "end": "23:59", "mode_id": "Missing"},
                            ],
                        },
                    ],
                },
                (),
                runtime_settings(),
            )


if __name__ == "__main__":
    unittest.main()
