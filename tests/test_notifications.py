from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import api
from backend.notifications import NotificationService, NotificationStateStore
from ldplayer2_core import config as config_module
from ldplayer2_core.config import (
    AppConfig,
    cores_to_raw,
    nodes_to_raw,
    parse_config,
    scheduler_config_to_raw,
    screenshot_detection_to_raw,
)
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.task_center import TaskCenter
from tests.helpers import FakeCommands, auth_headers, make_config


def config_to_raw(config: AppConfig) -> dict[str, object]:
    console = asdict(config.console)
    console["cors_origins"] = list(config.console.cors_origins)
    console["auth_username"] = "notification-test-user"
    console["auth_password"] = "notification-test-password"
    return {
        "console": console,
        "runtime": asdict(config.runtime),
        "cores": cores_to_raw(config.cores),
        "click_targets": {key: list(value) for key, value in config.click_targets.items()} or {"tili_gift": [1, 1]},
        "nodes": nodes_to_raw(config.nodes),
        "scheduler": scheduler_config_to_raw(config.scheduler),
        "hash_list": dict(config.hash_list) or {"SampleHash": "0" * 64},
        "screenshot_detection": screenshot_detection_to_raw(config.screenshot_detection),
    }


def sample_notifications(password: str = "smtp-secret") -> dict[str, object]:
    return {
        "email": {
            "enabled": True,
            "host": "smtp.example.com",
            "port": 465,
            "username": "bot@example.com",
            "password": password,
            "security": "ssl",
            "from_name": "LDPlayer2",
            "from_email": "bot@example.com",
            "timeout_seconds": 10,
        },
        "defaults": {
            "recipients": ["ops@example.com"],
            "subject_prefix": "[值班]",
        },
        "policies": [
            {
                "id": "global_reboots",
                "name": "全局重启过多",
                "enabled": True,
                "kind": "alert",
                "channel": "email",
                "scope": {"type": "global"},
                "cooldown_minutes": 30,
                "trigger": {
                    "type": "rolling_total_reboots",
                    "window_minutes": 1440,
                    "threshold": 10,
                },
            },
            {
                "id": "single_node_reboots",
                "name": "单节点重启过多",
                "enabled": True,
                "kind": "alert",
                "channel": "email",
                "scope": {"type": "node", "core_id": "default", "node_id": 1},
                "cooldown_minutes": 60,
                "trigger": {
                    "type": "rolling_node_reboots",
                    "window_minutes": 1440,
                    "threshold": 3,
                },
            },
            {
                "id": "abnormal_nodes",
                "name": "异常节点过多",
                "enabled": True,
                "kind": "alert",
                "channel": "email",
                "scope": {"type": "global"},
                "cooldown_minutes": 30,
                "trigger": {
                    "type": "rolling_abnormal_nodes",
                    "window_minutes": 1440,
                    "threshold": 2,
                    "severities": ["warning", "critical"],
                },
            },
            {
                "id": "daily_ops_report",
                "name": "每日运行汇总",
                "enabled": True,
                "kind": "report",
                "channel": "email",
                "scope": {"type": "global"},
                "trigger": {
                    "type": "daily_report",
                    "send_time": "08:00",
                    "range": "previous_day",
                },
            },
        ],
    }


class NotificationConfigApiTests(unittest.TestCase):
    def setUp(self) -> None:
        api.active_auth_tokens.clear()

    def test_parse_config_accepts_notification_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            raw["notifications"] = sample_notifications()

            with patch.object(config_module, "PROJECT_ROOT", project_root):
                config = parse_config(raw)

        self.assertTrue(config.notifications.email.enabled)
        self.assertEqual(config.notifications.email.host, "smtp.example.com")
        self.assertEqual(config.notifications.defaults.recipients, ("ops@example.com",))
        self.assertEqual(len(config.notifications.policies), 4)
        self.assertEqual(config.notifications.policies[0].trigger.type, "rolling_total_reboots")
        self.assertEqual(config.notifications.policies[1].scope.type, "node")
        self.assertEqual(config.notifications.policies[3].trigger.send_time, "08:00")

    def test_parse_config_accepts_node_zero_notification_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            nodes = raw["nodes"]
            nodes[0].update(node_id=0, id=0, name="基础虚拟机")
            raw["notifications"] = sample_notifications()
            raw["notifications"]["policies"][1]["scope"]["node_id"] = 0

            with patch.object(config_module, "PROJECT_ROOT", project_root):
                config = parse_config(raw)

        self.assertEqual(config.notifications.policies[1].scope.node_id, 0)

    def test_parse_config_rejects_notification_scopes_for_missing_core_or_node(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            raw["notifications"] = sample_notifications()

            for policy_index, scope in (
                (0, {"type": "core", "core_id": "missing_core"}),
                (1, {"type": "node", "core_id": "default", "node_id": 999}),
            ):
                candidate = copy.deepcopy(raw)
                policies = candidate["notifications"]["policies"]
                policies[policy_index]["scope"] = scope
                with self.subTest(scope=scope):
                    with patch.object(config_module, "PROJECT_ROOT", project_root):
                        with self.assertRaisesRegex(ValueError, "notification policy.*scope references unknown"):
                            parse_config(candidate)

    def test_settings_validation_rejects_deleting_core_or_node_referenced_by_notification_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            raw["notifications"] = sample_notifications()
            console = raw["console"]
            self.assertIsInstance(console, dict)
            console["cors_origins"] = list(console["cors_origins"])
            nodes = raw["nodes"]
            self.assertIsInstance(nodes, list)
            target_node = nodes[0]
            self.assertIsInstance(target_node, dict)
            remaining_nodes = nodes[1:]
            if not remaining_nodes:
                replacement = copy.deepcopy(target_node)
                replacement["node_id"] = int(replacement["node_id"]) + 1
                replacement["id"] = replacement["node_id"]
                replacement["name"] = "replacement"
                remaining_nodes = [replacement]
            policies = raw["notifications"]["policies"]
            policies[1]["scope"] = {
                "type": "node",
                "core_id": target_node["core_id"],
                "node_id": target_node["node_id"],
            }

            with patch.object(config_module, "PROJECT_ROOT", project_root):
                with self.assertRaisesRegex(ValueError, "notification policy.*scope references unknown node"):
                    api._validate_settings_raw({"nodes": remaining_nodes}, raw)

            core_raw = copy.deepcopy(raw)
            cores = core_raw["cores"]
            self.assertIsInstance(cores, list)
            retained_core = cores[0]
            self.assertIsInstance(retained_core, dict)
            removed_core = copy.deepcopy(retained_core)
            removed_core["id"] = "retired"
            removed_core["name"] = "Retired core"
            cores.append(removed_core)
            core_policies = core_raw["notifications"]["policies"]
            core_policies[0]["scope"] = {"type": "core", "core_id": "retired"}

            with patch.object(config_module, "PROJECT_ROOT", project_root):
                with self.assertRaisesRegex(ValueError, "notification policy.*scope references unknown core"):
                    api._validate_settings_raw({"cores": [retained_core]}, core_raw)

    def test_settings_config_response_hides_notification_password_and_reports_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            raw["notifications"] = sample_notifications()
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                config = parse_config(raw)

            response = api._settings_config_response(
                raw,
                config,
                warnings=[],
                restart_required=False,
                replan_required=False,
                changed_fields=[],
            )

        email = response["config"]["notifications"]["email"]
        self.assertTrue(response["smtp_password_configured"])
        self.assertNotIn("password", email)

    def test_config_diff_redacts_notification_password(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            current_raw = config_to_raw(make_config(str(project_root / "data" / "metrics.sqlite3")))
            current_raw["notifications"] = sample_notifications("old-secret")
            next_raw = copy.deepcopy(current_raw)
            next_raw["notifications"]["email"]["password"] = "new-secret"
            next_raw["notifications"]["defaults"]["subject_prefix"] = "[升级]"

            with patch.object(config_module, "PROJECT_ROOT", project_root):
                with patch.object(api, "load_raw_config", return_value=current_raw):
                    with TestClient(api.app, raise_server_exceptions=False) as client:
                        headers = auth_headers(client)
                        response = client.post(
                            "/settings/config/diff",
                            headers=headers,
                            json={"config": next_raw},
                        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("old-secret", response.text)
        self.assertNotIn("new-secret", response.text)
        self.assertIn('"password":"***"', response.text.replace(" ", ""))

    def test_test_email_uses_payload_and_does_not_write_config(self) -> None:
        with patch.object(api.notification_service, "send_test_email", AsyncMock(return_value={"ok": True})) as send_test_email:
            with patch.object(api, "write_raw_config") as write_raw_config:
                with TestClient(api.app, raise_server_exceptions=False) as client:
                    headers = auth_headers(client)
                    response = client.post(
                        "/notifications/test-email",
                        headers=headers,
                        json={
                            "email": sample_notifications()["email"],
                            "recipients": ["ops@example.com"],
                        },
                    )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True})
        send_test_email.assert_awaited_once()
        write_raw_config.assert_not_called()


class FakeEmailAdapter:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(self, message: dict[str, object]) -> dict[str, object]:
        self.messages.append(message)
        return {"ok": True}


class NotificationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_unhealthy_email_uses_stable_state_and_accepts_legacy_snapshots(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        raw = config_to_raw(make_config(str(root / "data" / "metrics.sqlite3")))
        notifications = sample_notifications()
        policy = {**notifications["policies"][0],
                  "trigger": {"type": "proxy_anomaly", "conditions": ["egress_unhealthy"]}}
        raw["notifications"] = {**notifications, "policies": [policy]}
        raw["proxy"] = {
            "egresses": [{"id": "exitA", "host": "127.0.0.1", "port": 1080}],
            "cores": {"default": {
                "enabled": True, "shadowsocks": {"password": "fixture-only"},
                "slots": [{"slot_id": "slotA", "egress_type": "socks5", "egress_id": "exitA", "monitor_enabled": True}],
                "monitor": {"enabled": True, "interval_seconds": 10},
            }},
        }
        with patch.object(config_module, "PROJECT_ROOT", root):
            config = parse_config(raw)
        registry = RemoteCoreRegistry(config)
        connection = await registry.register("default", AsyncMock(), {"proxy_gateway": True})
        adapter = FakeEmailAdapter()
        service = NotificationService(
            config=config, task_center=TaskCenter(commands=FakeCommands(config), config=config),
            operational_events=OperationalEventStore(root / "events.sqlite3"),
            state_store=NotificationStateStore(root / "notifications.sqlite3"),
            core_registry=registry, adapter_factory=lambda *_: adapter,
        )
        now = datetime(2026, 7, 5, 12)

        async def evaluate(when, **egress):
            await registry.handle_message(connection, {"type": "core.proxy.status", "payload": {
                "state": "running", "egresses": [{"egress_id": "exitA", "last_ok": False, **egress}],
            }})
            return (await service.evaluate_once(now=when))[0]["status"]

        for health in ("healthy", "degraded", "unknown"):
            self.assertEqual(await evaluate(now, health_state=health, last_probe_at=now.timestamp()), "not_triggered")
        self.assertEqual(await evaluate(now, health_state="unhealthy", last_probe_at=now.timestamp() - 120),
                         "not_triggered")
        self.assertFalse(adapter.messages)
        self.assertEqual(await evaluate(now, health_state="unhealthy", last_probe_at=now.timestamp()), "sent")
        self.assertEqual(await evaluate(now + timedelta(hours=24)), "sent")
        self.assertEqual(len(adapter.messages), 2)

    async def test_rolling_node_reboots_counts_only_the_target_core_and_node(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            raw = config_to_raw(make_config(str(root / "data" / "metrics.sqlite3")))
            notifications = sample_notifications()
            policy = notifications["policies"][1]
            policy["trigger"].update(window_minutes=10, threshold=2)
            raw["notifications"] = {**notifications, "policies": [policy]}
            with patch.object(config_module, "PROJECT_ROOT", root):
                config = parse_config(raw)
            store = OperationalEventStore(root / "events.sqlite3")
            now = datetime(2026, 7, 5, 12)
            adapter = FakeEmailAdapter()
            service = NotificationService(
                config=config, task_center=TaskCenter(commands=FakeCommands(config), config=config),
                operational_events=store, state_store=NotificationStateStore(root / "notification_state.sqlite3"),
                adapter_factory=lambda *_: adapter,
            )
            for core_id, node_id in (("default", 1), ("other", 1), ("default", 2)):
                store.record(category="node", action="reboot", core_id=core_id, node_id=node_id,
                             message="offline regression fixture", when=now - timedelta(minutes=1))
            self.assertEqual((await service.evaluate_once(now=now))[0]["status"], "not_triggered")
            store.record(category="node", action="scheduler_reboot", core_id="default", node_id=1,
                         message="offline regression fixture", when=now)
            self.assertEqual((await service.evaluate_once(now=now))[0]["status"], "sent")
            self.assertEqual(len(adapter.messages), 1)
            self.assertIn("default:1", adapter.messages[0]["body"])

    async def test_alert_cooldown_survives_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            config = make_config(str(project_root / "data" / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            event_store = OperationalEventStore(Path(temp_dir) / "events.sqlite3")
            state_path = Path(temp_dir) / "notification_state.sqlite3"
            raw = config_to_raw(config)
            notifications = sample_notifications()
            notifications["policies"] = [copy.deepcopy(notifications["policies"][0])]
            notifications["policies"][0]["cooldown_minutes"] = 60
            notifications["policies"][0]["trigger"]["threshold"] = 1
            raw["notifications"] = notifications
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                parsed = parse_config(raw)
            now = datetime(2026, 7, 5, 12, 0, 0)
            event_store.record(
                category="node",
                action="scheduler_reboot",
                severity="warning",
                core_id="default",
                node_id=1,
                node_key="default:1",
                message="node default:1 scheduled reboot requested",
                when=now - timedelta(minutes=5),
            )

            first_adapter = FakeEmailAdapter()
            service = NotificationService(
                config=parsed,
                task_center=task_center,
                operational_events=event_store,
                state_store=NotificationStateStore(state_path),
                adapter_factory=lambda *_args, **_kwargs: first_adapter,
            )
            first_results = await service.evaluate_once(now=now)

            second_adapter = FakeEmailAdapter()
            restarted = NotificationService(
                config=parsed,
                task_center=task_center,
                operational_events=event_store,
                state_store=NotificationStateStore(state_path),
                adapter_factory=lambda *_args, **_kwargs: second_adapter,
            )
            second_results = await restarted.evaluate_once(now=now + timedelta(minutes=5))

        self.assertEqual([item["status"] for item in first_results], ["sent"])
        self.assertEqual(len(first_adapter.messages), 1)
        self.assertEqual([item["status"] for item in second_results], ["cooldown"])
        self.assertEqual(len(second_adapter.messages), 0)

    async def test_abnormal_nodes_rule_counts_unique_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            config = make_config(str(project_root / "data" / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            event_store = OperationalEventStore(Path(temp_dir) / "events.sqlite3")
            raw = config_to_raw(config)
            notifications = sample_notifications()
            notifications["policies"] = [copy.deepcopy(notifications["policies"][2])]
            raw["notifications"] = notifications
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                parsed = parse_config(raw)
            now = datetime(2026, 7, 5, 12, 0, 0)
            event_store.record(
                category="node",
                action="launch_failed",
                severity="warning",
                core_id="default",
                node_id=1,
                node_key="default:1",
                message="node default:1 launch failed",
                when=now - timedelta(minutes=30),
            )
            event_store.record(
                category="node",
                action="scheduler_reboot_failed",
                severity="critical",
                core_id="default",
                node_id=1,
                node_key="default:1",
                message="node default:1 reboot failed",
                when=now - timedelta(minutes=20),
            )
            event_store.record(
                category="node",
                action="quit_failed",
                severity="warning",
                core_id="default",
                node_id=2,
                node_key="default:2",
                message="node default:2 quit failed",
                when=now - timedelta(minutes=10),
            )

            adapter = FakeEmailAdapter()
            service = NotificationService(
                config=parsed,
                task_center=task_center,
                operational_events=event_store,
                state_store=NotificationStateStore(Path(temp_dir) / "notification_state.sqlite3"),
                adapter_factory=lambda *_args, **_kwargs: adapter,
            )
            results = await service.evaluate_once(now=now)

        self.assertEqual([item["status"] for item in results], ["sent"])
        self.assertEqual(len(adapter.messages), 1)
        self.assertIn("2", str(adapter.messages[0]["body"]))

    async def test_daily_report_sends_once_per_day(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir).resolve()
            config = make_config(str(project_root / "data" / "metrics.sqlite3"))
            task_center = TaskCenter(commands=FakeCommands(config), config=config)
            raw = config_to_raw(config)
            notifications = sample_notifications()
            notifications["policies"] = [copy.deepcopy(notifications["policies"][3])]
            raw["notifications"] = notifications
            with patch.object(config_module, "PROJECT_ROOT", project_root):
                parsed = parse_config(raw)
            adapter = FakeEmailAdapter()
            state_store = NotificationStateStore(Path(temp_dir) / "notification_state.sqlite3")
            service = NotificationService(
                config=parsed,
                task_center=task_center,
                operational_events=OperationalEventStore(Path(temp_dir) / "events.sqlite3"),
                state_store=state_store,
                adapter_factory=lambda *_args, **_kwargs: adapter,
            )

            first = await service.evaluate_once(now=datetime(2026, 7, 5, 8, 5, 0))
            with patch.object(service, "_build_daily_report_body", side_effect=AssertionError("already delivered")) as build_body:
                second = await service.evaluate_once(now=datetime(2026, 7, 5, 8, 6, 0))
            build_body.assert_not_called()
            third = await service.evaluate_once(now=datetime(2026, 7, 6, 8, 5, 0))

        self.assertEqual([item["status"] for item in first], ["sent"])
        self.assertEqual([item["status"] for item in second], ["already_sent"])
        self.assertEqual([item["status"] for item in third], ["sent"])
        self.assertEqual(len(adapter.messages), 2)

    async def test_smtp_partial_refusal_records_details_without_resending_daily_report(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(str(root / "data" / "metrics.sqlite3"))
            raw = config_to_raw(config)
            notifications = sample_notifications()
            notifications["policies"] = [notifications["policies"][3]]
            notifications["defaults"]["recipients"].append("refused@example.com")
            raw["notifications"] = notifications
            with patch.object(config_module, "PROJECT_ROOT", root):
                parsed = parse_config(raw)
            events = OperationalEventStore(root / "events.sqlite3")
            state_store = NotificationStateStore(root / "state.sqlite3")
            service = NotificationService(
                config=parsed, task_center=TaskCenter(commands=FakeCommands(config), config=config),
                operational_events=events, state_store=state_store,
                event_recorder=events.record,
            )
            now = datetime(2026, 7, 5, 8, 5)
            refused = {"refused@example.com": {"code": 550, "message": "mailbox unavailable"}}
            with patch("backend.notifications.smtplib.SMTP_SSL") as smtp:
                send_message = smtp.return_value.__enter__.return_value.send_message
                send_message.return_value = {"refused@example.com": (550, b"mailbox unavailable")}
                first = await service.evaluate_once(now=now)
                self.assertEqual(await service.evaluate_once(now=now + timedelta(minutes=1)), [
                    {"policy_id": "daily_ops_report", "status": "already_sent"},
                ])
                send_message.assert_called_once()
                test_result = await service.send_test_email(
                    email_config=parsed.notifications.email, recipients=parsed.notifications.defaults.recipients,
                )
            state = state_store.get("daily_ops_report", "global")
            details = events.list(category="notification", actions=("policy_send_partial_failed",))

        self.assertEqual(first, [{"policy_id": "daily_ops_report", "status": "partial_failed", "refused": refused}])
        self.assertFalse(test_result["ok"])
        self.assertEqual(test_result["refused"], refused)
        self.assertEqual(state["last_delivery_status"], "partial_failed")
        self.assertIn("refused@example.com: 550 mailbox unavailable", state["last_error"])
        self.assertEqual(details[0]["payload"]["refused"], refused)

    async def test_configuration_change_settles_in_flight_send_and_skips_other_old_policies(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(str(root / "data" / "metrics.sqlite3"))
            raw = config_to_raw(config)
            notifications = sample_notifications()
            report = notifications["policies"][3]
            notifications["policies"] = [report, {**report, "id": "obsolete_report", "name": "旧策略日报"}]
            raw["notifications"] = notifications
            with patch.object(config_module, "PROJECT_ROOT", root):
                parsed = parse_config(raw)
            state_store = NotificationStateStore(root / "state.sqlite3")
            sending = asyncio.Event()
            release = asyncio.Event()

            async def send(_message: dict) -> dict[str, bool]:
                sending.set()
                await release.wait()
                return {"ok": True}

            adapter = FakeEmailAdapter()
            service = NotificationService(
                config=parsed, task_center=TaskCenter(commands=FakeCommands(config), config=config),
                operational_events=OperationalEventStore(root / "events.sqlite3"), state_store=state_store,
                adapter_factory=lambda *_args: adapter,
            )
            with patch.object(adapter, "send", side_effect=send) as send_mock:
                evaluation = asyncio.create_task(service.evaluate_once(now=datetime(2026, 7, 5, 8, 5)))
                await asyncio.wait_for(sending.wait(), 1)
                service.update_context(config=replace(parsed, notifications=replace(parsed.notifications, policies=())))
                release.set()
                self.assertEqual(await asyncio.wait_for(evaluation, 1), [{"policy_id": "daily_ops_report", "status": "sent"}])
                send_mock.assert_awaited_once()
            self.assertEqual(state_store.get("daily_ops_report", "global")["last_delivery_status"], "sent")
            self.assertIsNone(state_store.get("obsolete_report", "global"))
