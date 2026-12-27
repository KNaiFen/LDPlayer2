from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
import smtplib
import ssl
import sqlite3
from typing import Any, Callable, Protocol

from ldplayer2_core.config import AppConfig, NotificationEmailConfig, NotificationPolicy, NotificationScope
from ldplayer2_core.identity import node_key
from ldplayer2_core.logger import log
from ldplayer2_core.operational_events import OperationalEventStore
from ldplayer2_core.remote_commands import RemoteCoreRegistry
from ldplayer2_core.sqlite_helpers import SQLiteAccess
from ldplayer2_core.supervision import Progress
from ldplayer2_core.task_center import TaskCenter
from ldplayer2_core.vm_config_guard import CONFIG_GUARD_ACTIONS, CONFIG_GUARD_ALERT_ACTIONS
from backend.proxy_service import (
    bound_egress_names, gateway_has_error, live_proxy_status, proxy_ddns_state, proxy_egress_statuses,
    resolve_egress_health_state,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
NOTIFICATION_POLL_INTERVAL_SECONDS = 60
GUARD_ALERT_COOLDOWN = timedelta(minutes=30)
REBOOT_ACTIONS = ("reboot", "scheduler_reboot")
SETTLED_DELIVERY_STATUSES = ("sent", "partial_failed")


class ChannelAdapter(Protocol):
    async def send(self, message: dict[str, Any]) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class NotificationDecision:
    triggered: bool
    status: str
    subject: str | None = None
    body: str | None = None
    recipients: tuple[str, ...] = ()
    scope_key: str = ""
    trigger_key: str = ""
    detail: dict[str, Any] | None = None


PolicyEvaluator = Callable[[NotificationPolicy, datetime], NotificationDecision]


class NotificationStateStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        path = Path(db_path) if db_path is not None else PROJECT_ROOT / "data" / "ldplayer2_notification_state.sqlite3"
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        self.db_path = path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._sqlite = SQLiteAccess(self.db_path, label="notification_state")
        self._init_schema()

    def _init_schema(self) -> None:
        def _init(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_state (
                    policy_id TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    last_sent_at TEXT,
                    last_trigger_key TEXT,
                    last_delivery_status TEXT,
                    last_error TEXT,
                    PRIMARY KEY (policy_id, scope_key)
                )
                """
            )

        self._sqlite.run(_init, action="init notification state schema", write=True)

    def get(self, policy_id: str, scope_key: str) -> dict[str, Any] | None:
        def _get(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                """
                SELECT policy_id, scope_key, last_sent_at, last_trigger_key, last_delivery_status, last_error
                FROM notification_state
                WHERE policy_id = ? AND scope_key = ?
                """,
                (policy_id, scope_key),
            ).fetchone()

        row = self._sqlite.run(_get, action="read notification state", write=False)
        if row is None:
            return None
        return {
            "policy_id": row["policy_id"],
            "scope_key": row["scope_key"],
            "last_sent_at": row["last_sent_at"],
            "last_trigger_key": row["last_trigger_key"],
            "last_delivery_status": row["last_delivery_status"],
            "last_error": row["last_error"],
        }

    def mark_sent(
        self, policy_id: str, scope_key: str, trigger_key: str, when: datetime, *, refusal_error: str | None = None,
    ) -> None:
        self._upsert(
            policy_id,
            scope_key,
            last_sent_at=when.isoformat(),
            last_trigger_key=trigger_key,
            last_delivery_status="partial_failed" if refusal_error else "sent",
            last_error=refusal_error,
        )

    def mark_failed(self, policy_id: str, scope_key: str, trigger_key: str, error: str) -> None:
        state = self.get(policy_id, scope_key) or {}
        self._upsert(
            policy_id,
            scope_key,
            last_sent_at=state.get("last_sent_at"),
            last_trigger_key=trigger_key,
            last_delivery_status="failed",
            last_error=error,
        )

    def reserve_config_guard_alert(self, scope_key: str, now: datetime) -> bool:
        def reserve(conn: sqlite3.Connection) -> bool:
            return conn.execute(
                """
                INSERT INTO notification_state
                    (policy_id, scope_key, last_sent_at, last_trigger_key, last_delivery_status)
                VALUES ('__config_guard__', ?, ?, ?, 'sending')
                ON CONFLICT(policy_id, scope_key) DO UPDATE SET
                    last_sent_at = excluded.last_sent_at, last_trigger_key = excluded.last_trigger_key,
                    last_delivery_status = 'sending', last_error = NULL
                WHERE notification_state.last_sent_at <= ?
                """,
                (scope_key, now.isoformat(), now.isoformat(), (now - GUARD_ALERT_COOLDOWN).isoformat()),
            ).rowcount == 1

        return self._sqlite.run(reserve, action="reserve config guard alert", write=True)

    def _upsert(
        self,
        policy_id: str,
        scope_key: str,
        *,
        last_sent_at: str | None,
        last_trigger_key: str | None,
        last_delivery_status: str | None,
        last_error: str | None,
    ) -> None:
        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO notification_state (
                    policy_id, scope_key, last_sent_at, last_trigger_key, last_delivery_status, last_error
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(policy_id, scope_key) DO UPDATE SET
                    last_sent_at = excluded.last_sent_at,
                    last_trigger_key = excluded.last_trigger_key,
                    last_delivery_status = excluded.last_delivery_status,
                    last_error = excluded.last_error
                """,
                (policy_id, scope_key, last_sent_at, last_trigger_key, last_delivery_status, last_error),
            )

        self._sqlite.run(_write, action="write notification state", write=True)


class PolicyEvaluatorRegistry:
    def __init__(self) -> None:
        self._evaluators: dict[str, PolicyEvaluator] = {}

    def register(self, trigger_type: str, evaluator: PolicyEvaluator) -> None:
        self._evaluators[str(trigger_type)] = evaluator

    def evaluate(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        evaluator = self._evaluators.get(str(policy.trigger.type))
        if evaluator is None:
            return NotificationDecision(triggered=False, status="unsupported_trigger", scope_key=_scope_key(policy.scope))
        return evaluator(policy, now)


class SmtpEmailAdapter:
    def __init__(self, config: NotificationEmailConfig) -> None:
        self.config = config

    async def send(self, message: dict[str, Any]) -> dict[str, Any]:
        delivery = asyncio.create_task(asyncio.to_thread(self._send_sync, message))
        try:
            refused = await asyncio.shield(delivery)
        except asyncio.CancelledError:
            try:
                await delivery
            except (OSError, smtplib.SMTPException) as error:
                log.bind(subsystem="notifications").opt(exception=error).warning("SMTP delivery failed during shutdown")
            raise
        if not refused:
            return {"ok": True}
        details = {
            recipient: {"code": code, "message": reply.decode("utf-8", errors="replace")}
            for recipient, (code, reply) in refused.items()
        }
        summary = "; ".join(f"{recipient}: {item['code']} {item['message']}" for recipient, item in details.items())
        return {"ok": False, "status": "partial_failed", "refused": details, "error": f"SMTP refused some recipients: {summary}"}

    def _send_sync(self, message: dict[str, Any]) -> dict[str, tuple[int, bytes]]:
        email = EmailMessage()
        email["Subject"] = str(message["subject"])
        email["From"] = str(message.get("from_header") or self.config.from_email)
        email["To"] = ", ".join(str(item) for item in message["recipients"])
        email.set_content(str(message["body"]))

        if self.config.security == "ssl":
            context = ssl.create_default_context()
            client = smtplib.SMTP_SSL(self.config.host, self.config.port, timeout=self.config.timeout_seconds, context=context)
        else:
            client = smtplib.SMTP(self.config.host, self.config.port, timeout=self.config.timeout_seconds)

        with client as smtp:
            if self.config.security == "starttls":
                context = ssl.create_default_context()
                smtp.starttls(context=context)
            if self.config.username:
                smtp.login(self.config.username, self.config.password)
            return smtp.send_message(email)


class NotificationService:
    def __init__(
        self,
        *,
        config: AppConfig,
        task_center: TaskCenter,
        operational_events: OperationalEventStore,
        state_store: NotificationStateStore | None = None,
        adapter_factory: Callable[[str, NotificationEmailConfig], ChannelAdapter] | None = None,
        evaluator_registry: PolicyEvaluatorRegistry | None = None,
        event_recorder: Callable[..., None] | None = None,
        poll_interval_seconds: int = NOTIFICATION_POLL_INTERVAL_SECONDS,
        core_registry: RemoteCoreRegistry | None = None,
    ) -> None:
        self.config = config
        self.task_center = task_center
        self.operational_events = operational_events
        self.core_registry = core_registry
        self.state_store = state_store or NotificationStateStore()
        self.adapter_factory = adapter_factory or (lambda channel, email_config: SmtpEmailAdapter(email_config))
        self.evaluator_registry = evaluator_registry or PolicyEvaluatorRegistry()
        self.event_recorder = event_recorder
        self.poll_interval_seconds = max(1, int(poll_interval_seconds))
        self._task: asyncio.Task | None = None
        self._wakeup: asyncio.Event | None = None
        self._stop = False
        self._context_version = 0
        self._boot_relogin_alert_until: dict[str, datetime] = {}
        self._register_default_evaluators()

    def update_context(
        self,
        *,
        config: AppConfig,
        task_center: TaskCenter | None = None,
        operational_events: OperationalEventStore | None = None,
        event_recorder: Callable[..., None] | None = None,
        core_registry: RemoteCoreRegistry | None = None,
    ) -> None:
        self.config = config
        if task_center is not None:
            self.task_center = task_center
        if operational_events is not None:
            self.operational_events = operational_events
        if event_recorder is not None:
            self.event_recorder = event_recorder
        if core_registry is not None:
            self.core_registry = core_registry
        self._context_version += 1

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop = False
        self._wakeup = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())

    async def run_supervised(self, progress: Progress) -> None:
        self._stop = False
        self._wakeup = asyncio.Event()
        try:
            await self._run_loop(progress)
        finally:
            self._wakeup = None

    async def stop(self) -> None:
        self._stop = True
        if self._wakeup is not None:
            self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._wakeup = None

    def request_evaluate(self, reason: str = "manual") -> None:
        _ = reason
        if self._wakeup is not None:
            self._wakeup.set()

    async def notify_config_guard_alert(self, *, core_id: str, node_id: int, action: str, message: str,
                                        detail: dict[str, Any] | None = None) -> dict[str, Any]:
        settings = self.config.notifications
        if not settings.enabled or not settings.email.enabled or action not in CONFIG_GUARD_ALERT_ACTIONS:
            return {"status": "disabled"}
        recipients = settings.defaults.recipients or tuple(dict.fromkeys(
            recipient for policy in settings.policies if policy.enabled and policy.channel == "email"
            for recipient in policy.recipients
        ))
        if not recipients:
            return {"status": "no_recipients"}
        now = datetime.now()
        scope_key = f"{core_id}:{node_id}:{action}"
        if not self.state_store.reserve_config_guard_alert(scope_key, now):
            return {"status": "cooldown"}
        policy_id, trigger_key = "__config_guard__", now.isoformat()
        title = "实例配置恢复失败" if action == "config_guard_restore_failed" else "实例配置守护熔断"
        email = self._email_message(
            email_config=settings.email, recipients=recipients,
            subject=self._prefixed_subject(settings.defaults.subject_prefix, f"[LDPlayer2][告警] {title}"),
            body=f"核心：{core_id}\n实例：{node_id}\n{message}\n请在运维中心检查该实例的配置守护状态。",
        )
        payload = {"policy_id": policy_id, "scope_key": scope_key, "core_id": core_id, "node_id": node_id,
                   "guard_action": action, "detail": detail or {}}
        try:
            result = await self.adapter_factory("email", settings.email).send(email)
        except (OSError, smtplib.SMTPException, ValueError) as error:
            self.state_store.mark_failed(policy_id, scope_key, trigger_key, str(error))
            self._record_event(action="config_guard_alert_send_failed", message=f"配置守护告警邮件发送失败：{error}",
                               severity="warning", payload=payload)
            return {"status": "failed"}
        refusal = result["error"] if result.get("status") == "partial_failed" else None
        self.state_store.mark_sent(policy_id, scope_key, trigger_key, now, refusal_error=refusal)
        status = "partial_failed" if refusal else "sent"
        self._record_event(action=f"config_guard_alert_{status}", message=f"{core_id}:{node_id} {title}邮件：{status}",
                           severity="warning" if refusal else "info", payload=payload)
        return {"status": status}

    async def notify_boot_relogin_alert(self, *, core_id: str, node_id: int, reason: str) -> dict[str, Any]:
        settings = self.config.notifications
        if not settings.enabled or not settings.email.enabled:
            return {"status": "disabled"}
        recipients = settings.defaults.recipients or tuple(dict.fromkeys(
            recipient for policy in settings.policies if policy.enabled and policy.channel == "email"
            for recipient in policy.recipients
        ))
        if not recipients:
            return {"status": "no_recipients"}
        key, now = node_key(core_id, node_id), datetime.now()
        for expired in [item for item, until in self._boot_relogin_alert_until.items() if until <= now]:
            del self._boot_relogin_alert_until[expired]
        if key in self._boot_relogin_alert_until:
            return {"status": "cooldown"}
        self._boot_relogin_alert_until[key] = now + GUARD_ALERT_COOLDOWN
        email = self._email_message(
            email_config=settings.email, recipients=recipients,
            subject=self._prefixed_subject(settings.defaults.subject_prefix, "[LDPlayer2][告警] 节点自动重登熔断"),
            body=f"核心：{core_id}\n实例：{node_id}\n原因：{reason}\n请在运维中心核对登号模板与凭据后再恢复自动重登。",
        )
        try:
            result = await self.adapter_factory("email", settings.email).send(email)
        except (OSError, smtplib.SMTPException, ValueError):
            status = "failed"
        else:
            status = "partial_failed" if result.get("status") == "partial_failed" else "sent"
        self._record_event(action=f"boot_relogin_alert_{status}", message=f"{key} 自动重登熔断邮件：{status}",
                           severity="info" if status == "sent" else "warning",
                           payload={"core_id": core_id, "node_id": node_id, "reason": reason})
        return {"status": status}

    async def send_test_email(
        self,
        *,
        email_config: NotificationEmailConfig,
        recipients: tuple[str, ...],
        subject_prefix: str = "",
    ) -> dict[str, Any]:
        if not recipients:
            raise ValueError("至少需要一个收件人")
        adapter = self.adapter_factory("email", email_config)
        message = self._email_message(
            email_config=email_config,
            recipients=recipients,
            subject=self._prefixed_subject(subject_prefix, "[LDPlayer2][测试邮件] SMTP 配置验证"),
            body="这是一封来自 LDPlayer2 的测试邮件，用于验证 SMTP 配置。",
        )
        try:
            result = await adapter.send(message)
        except Exception as error:
            self._record_event(
                action="test_email_failed",
                message=f"notification test email failed: {error}",
                severity="warning",
                payload={"kind": "test", "recipients": list(recipients), "error": str(error)},
            )
            raise
        if result.get("status") == "partial_failed":
            self._record_event(
                action="test_email_partial_failed",
                message=result["error"],
                severity="warning",
                payload={"kind": "test", "recipients": list(recipients), "refused": result["refused"]},
            )
            return result
        self._record_event(
            action="test_email_sent",
            message="notification test email sent",
            payload={"kind": "test", "recipients": list(recipients)},
        )
        return {"ok": bool(result.get("ok", True))}

    async def evaluate_once(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or datetime.now()
        context_version = self._context_version
        results: list[dict[str, Any]] = []
        for policy in self.config.notifications.policies:
            if not self.config.notifications.enabled or not policy.enabled:
                results.append({"policy_id": policy.id, "status": "disabled"})
                continue
            if policy.channel != "email":
                results.append({"policy_id": policy.id, "status": "unsupported_channel"})
                continue
            if policy.kind not in {"alert", "report"}:
                results.append({"policy_id": policy.id, "status": "unsupported_kind"})
                continue
            decision = self.evaluator_registry.evaluate(policy, now)
            results.append(await self._deliver_policy(policy, decision, now))
            if context_version != self._context_version:
                break
        return results

    async def _run_loop(self, progress: Progress | None = None) -> None:
        while not self._stop:
            try:
                if progress is not None:
                    progress.advance(budget=300, detail="evaluating notification policies")
                await self.evaluate_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.bind(subsystem="notifications").opt(exception=error).warning("notification service cycle failed")
                self._record_event(
                    action="service_cycle_failed",
                    message=f"notification service cycle failed: {error}",
                    severity="warning",
                    payload={"error": str(error)},
                )
            if self._wakeup is None:
                break
            if progress is not None:
                progress.advance(wait=self.poll_interval_seconds, detail="waiting for notification work")
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=self.poll_interval_seconds)
                self._wakeup.clear()
            except asyncio.TimeoutError:
                continue

    async def _deliver_policy(self, policy: NotificationPolicy, decision: NotificationDecision, now: datetime) -> dict[str, Any]:
        if not decision.triggered:
            return {"policy_id": policy.id, "status": decision.status}
        recipients = decision.recipients or self.config.notifications.defaults.recipients
        if not recipients:
            self._record_policy_event(policy, "policy_skipped", "notification policy skipped: no recipients", "warning", decision, {"reason": "no_recipients"})
            return {"policy_id": policy.id, "status": "no_recipients"}
        if not self.config.notifications.email.enabled:
            self._record_policy_event(policy, "policy_skipped", "notification policy skipped: email disabled", "warning", decision, {"reason": "email_disabled"})
            return {"policy_id": policy.id, "status": "email_disabled"}

        state = self.state_store.get(policy.id, decision.scope_key) or {}
        if policy.kind == "alert" and policy.cooldown_minutes > 0:
            last_sent_at = _parse_iso_datetime(state.get("last_sent_at"))
            if last_sent_at is not None and (now - last_sent_at).total_seconds() < policy.cooldown_minutes * 60:
                return {"policy_id": policy.id, "status": "cooldown"}
        if (
            policy.kind == "report"
            and state.get("last_trigger_key") == decision.trigger_key
            and state.get("last_delivery_status") in SETTLED_DELIVERY_STATUSES
        ):
            return {"policy_id": policy.id, "status": "already_sent"}

        adapter = self.adapter_factory(policy.channel, self.config.notifications.email)
        message = self._email_message(
            email_config=self.config.notifications.email,
            recipients=recipients,
            subject=decision.subject or self._prefixed_subject(self.config.notifications.defaults.subject_prefix, policy.name),
            body=decision.body or "",
        )
        try:
            result = await adapter.send(message)
        except Exception as error:
            self.state_store.mark_failed(policy.id, decision.scope_key, decision.trigger_key, str(error))
            self._record_policy_event(
                policy,
                "policy_send_failed",
                f"notification policy {policy.id} send failed: {error}",
                "warning",
                decision,
                {"error": str(error)},
            )
            return {"policy_id": policy.id, "status": "failed"}

        if result.get("status") == "partial_failed":
            self.state_store.mark_sent(policy.id, decision.scope_key, decision.trigger_key, now, refusal_error=result["error"])
            self._record_policy_event(
                policy, "policy_send_partial_failed", result["error"], "warning", decision,
                {"refused": result["refused"]},
            )
            return {"policy_id": policy.id, "status": "partial_failed", "refused": result["refused"]}

        self.state_store.mark_sent(policy.id, decision.scope_key, decision.trigger_key, now)
        self._record_policy_event(policy, "policy_sent", f"notification policy {policy.id} sent", "info", decision, {})
        return {"policy_id": policy.id, "status": "sent"}

    def _register_default_evaluators(self) -> None:
        for trigger_type, evaluator in (
            ("rolling_total_reboots", self._evaluate_rolling_total_reboots),
            ("rolling_node_reboots", self._evaluate_rolling_node_reboots),
            ("rolling_abnormal_nodes", self._evaluate_rolling_abnormal_nodes),
            ("proxy_anomaly", self._evaluate_proxy_anomaly),
            ("daily_report", self._evaluate_daily_report),
        ):
            if trigger_type not in self.evaluator_registry._evaluators:
                self.evaluator_registry.register(trigger_type, evaluator)

    def _evaluate_rolling_total_reboots(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        trigger = policy.trigger
        start_at = now - timedelta(minutes=int(trigger.window_minutes or 0))
        scope_key = _scope_key(policy.scope)
        count = self._count_reboots(policy.scope, start_at, now)
        if count < int(trigger.threshold or 0):
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        return NotificationDecision(
            triggered=True,
            status="triggered",
            subject=self._prefixed_subject(self.config.notifications.defaults.subject_prefix, f"[LDPlayer2][告警] {policy.name}"),
            body=f"规则 {policy.name} 命中：最近 {trigger.window_minutes} 分钟内重启 {count} 次，阈值 {trigger.threshold}。",
            recipients=policy.recipients or self.config.notifications.defaults.recipients,
            scope_key=scope_key,
            trigger_key=f"{trigger.type}:{count}:{now.isoformat()}",
            detail={"count": count},
        )

    def _evaluate_rolling_node_reboots(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        trigger = policy.trigger
        start_at = now - timedelta(minutes=int(trigger.window_minutes or 0))
        scope_key = _scope_key(policy.scope)
        count = self._count_reboots(policy.scope, start_at, now)
        if count < int(trigger.threshold or 0):
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        return NotificationDecision(
            triggered=True,
            status="triggered",
            subject=self._prefixed_subject(self.config.notifications.defaults.subject_prefix, f"[LDPlayer2][告警] {policy.name}"),
            body=f"规则 {policy.name} 命中：节点 {scope_key} 在最近 {trigger.window_minutes} 分钟内重启 {count} 次，阈值 {trigger.threshold}。",
            recipients=policy.recipients or self.config.notifications.defaults.recipients,
            scope_key=scope_key,
            trigger_key=f"{trigger.type}:{count}:{now.isoformat()}",
            detail={"count": count},
        )

    def _evaluate_rolling_abnormal_nodes(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        trigger = policy.trigger
        start_at = now - timedelta(minutes=int(trigger.window_minutes or 0))
        scope_key = _scope_key(policy.scope)
        count = self._count_abnormal_nodes(policy.scope, start_at, now, trigger.severities or ("warning", "critical"))
        if count < int(trigger.threshold or 0):
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        return NotificationDecision(
            triggered=True,
            status="triggered",
            subject=self._prefixed_subject(self.config.notifications.defaults.subject_prefix, f"[LDPlayer2][告警] {policy.name}"),
            body=f"规则 {policy.name} 命中：最近 {trigger.window_minutes} 分钟内共有 {count} 个异常节点，阈值 {trigger.threshold}。",
            recipients=policy.recipients or self.config.notifications.defaults.recipients,
            scope_key=scope_key,
            trigger_key=f"{trigger.type}:{count}:{now.isoformat()}",
            detail={"count": count},
        )

    def _evaluate_proxy_anomaly(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        scope_key = _scope_key(policy.scope)
        if self.core_registry is None:
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        conditions = set(policy.trigger.conditions)
        matches = []
        for core in self.config.cores:
            if policy.scope.type == "core" and core.id != policy.scope.core_id:
                continue
            core_proxy = self.config.proxy.cores.get(core.id)
            if core_proxy is None or not core_proxy.enabled:
                continue
            state, status, _ = live_proxy_status(core.id, self.core_registry)
            label = f"Core {core.name} ({core.id})"
            for condition, matched, description in (
                ("gateway_offline", state == "offline", "代理网关离线"),
                ("gateway_error", gateway_has_error(state, status), "代理网关或配置应用异常"),
                ("monitor_degraded", status.get("monitor_degraded") is True, "代理监控降级"),
                ("ddns_failed", proxy_ddns_state(core_proxy, status.get("ddns")) == "error", "DDNS 同步失败"),
            ):
                if matched and condition in conditions:
                    matches.append(f"{label}：{description}")
            names = bound_egress_names(self.config, core_proxy)
            for egress_id, egress in proxy_egress_statuses(status).items():
                if egress_id not in names:
                    continue
                egress_label = f"{label}，出口 {names[egress_id]} ({egress_id})"
                if "egress_auto_disabled" in conditions and egress.get("auto_disabled") is True:
                    matches.append(f"{egress_label}：出口被自动禁用")
                if (
                    "egress_unhealthy" in conditions
                    and resolve_egress_health_state(egress, core_proxy, now=now.timestamp())[0] == "unhealthy"
                ):
                    matches.append(f"{egress_label}：出口健康检查失败")

        if not matches:
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        return NotificationDecision(
            triggered=True, status="triggered",
            subject=self._prefixed_subject(self.config.notifications.defaults.subject_prefix, f"[LDPlayer2][告警] {policy.name}"),
            body="代理异常：\n" + "\n".join(matches),
            recipients=policy.recipients or self.config.notifications.defaults.recipients,
            scope_key=scope_key,
            trigger_key=f"proxy_anomaly:{now.isoformat()}",
            detail={"count": len(matches)},
        )

    def _evaluate_daily_report(self, policy: NotificationPolicy, now: datetime) -> NotificationDecision:
        send_time = str(policy.trigger.send_time or "")
        send_hour, send_minute = (int(part) for part in send_time.split(":", 1))
        scope_key = _scope_key(policy.scope)
        if (now.hour, now.minute) < (send_hour, send_minute):
            return NotificationDecision(triggered=False, status="not_triggered", scope_key=scope_key)
        report_day = (now.date() - timedelta(days=1)).isoformat()
        state = self.state_store.get(policy.id, scope_key) or {}
        if state.get("last_trigger_key") == report_day and state.get("last_delivery_status") in SETTLED_DELIVERY_STATUSES:
            return NotificationDecision(triggered=False, status="already_sent", scope_key=scope_key)
        body = self._build_daily_report_body(policy.scope, report_day)
        subject = self._prefixed_subject(self.config.notifications.defaults.subject_prefix, f"[LDPlayer2][日报] {report_day}")
        return NotificationDecision(
            triggered=True,
            status="triggered",
            subject=subject,
            body=body,
            recipients=policy.recipients or self.config.notifications.defaults.recipients,
            scope_key=scope_key,
            trigger_key=report_day,
            detail={"report_day": report_day},
        )

    def _build_daily_report_body(self, scope: NotificationScope, report_day: str) -> str:
        runtime_metrics = self.task_center.get_runtime_metrics(range_name="day", day=report_day)
        report_start = datetime.fromisoformat(report_day)
        report_end = report_start + timedelta(days=1) - timedelta(microseconds=1)
        runtime_summary = self._runtime_summary_for_scope(runtime_metrics, scope)
        reboot_summary = self._reboot_summary_for_scope(scope, report_start, report_end)
        abnormal_count = self._count_abnormal_nodes(scope, report_start, report_end, ("warning", "critical"))
        abnormal_events = self._count_abnormal_events(scope, report_start, report_end, ("warning", "critical"))
        scope_text = _scope_label(scope)
        ranking_text = "、".join(f"{item['name']}({item['reboot_count']})" for item in reboot_summary["ranking"]) if reboot_summary["ranking"] else "无"
        return (
            f"范围：{scope_text}\n"
            f"统计日期：{report_day}\n"
            f"成功 {runtime_summary['success_count']} 次，超时 {runtime_summary['timeout_count']} 次，错误 {runtime_summary['error_count']} 次。\n"
            f"总重启 {reboot_summary['total_reboots']} 次，重启排行：{ranking_text}。\n"
            f"异常事件 {abnormal_events} 条，异常节点 {abnormal_count} 个。"
        )

    def _count_reboots(self, scope: NotificationScope, start_at: datetime, end_at: datetime) -> int:
        filters = _event_scope_filters(scope)
        return self.operational_events.count(
            category="node",
            actions=REBOOT_ACTIONS,
            start_at=start_at,
            end_at=end_at,
            core_id=filters.get("core_id"),
            node_id=filters.get("node_id"),
        )

    def _count_abnormal_nodes(
        self,
        scope: NotificationScope,
        start_at: datetime,
        end_at: datetime,
        severities: tuple[str, ...],
    ) -> int:
        node_keys: set[str] = set()
        for severity in severities:
            rows = self._list_events_for_scope(scope, start_at, end_at, severity=severity)
            node_keys.update(str(row["node_key"]) for row in rows if row.get("node_key"))
        return len(node_keys)

    def _count_abnormal_events(
        self,
        scope: NotificationScope,
        start_at: datetime,
        end_at: datetime,
        severities: tuple[str, ...],
    ) -> int:
        total = 0
        for severity in severities:
            total += len(self._list_events_for_scope(scope, start_at, end_at, severity=severity))
        return total

    def _list_events_for_scope(
        self,
        scope: NotificationScope,
        start_at: datetime,
        end_at: datetime,
        *,
        severity: str,
    ) -> list[dict[str, Any]]:
        filters = _event_scope_filters(scope)
        rows = self.operational_events.list(
            category="node",
            severity=severity,
            start_at=start_at,
            end_at=end_at,
            core_id=filters.get("core_id"),
            node_id=filters.get("node_id"),
            limit=5000,
            max_limit=5000,
        )
        return [row for row in rows if row["action"] not in CONFIG_GUARD_ACTIONS
                and not str(row["payload"].get("error_code") or "").startswith("config_guard_")]

    def _runtime_summary_for_scope(self, runtime_metrics: dict[str, Any], scope: NotificationScope) -> dict[str, int]:
        if scope.type == "global":
            summary = runtime_metrics.get("summary", {})
            return {
                "success_count": int(summary.get("success_count") or 0),
                "timeout_count": int(summary.get("timeout_count") or 0),
                "error_count": int(summary.get("error_count") or 0),
            }
        node_keys = self._scope_node_keys(scope)
        summary = {"success_count": 0, "timeout_count": 0, "error_count": 0}
        for group in runtime_metrics.get("groups", []):
            for node in group.get("nodes", []):
                if str(node.get("node_key") or "") not in node_keys:
                    continue
                summary["success_count"] += int(node.get("success_count") or 0)
                summary["timeout_count"] += int(node.get("timeout_count") or 0)
                summary["error_count"] += int(node.get("error_count") or 0)
        return summary

    def _reboot_summary_for_scope(
        self,
        scope: NotificationScope,
        start_at: datetime,
        end_at: datetime,
    ) -> dict[str, Any]:
        filters = _event_scope_filters(scope)
        events = self.operational_events.list(
            category="node",
            actions=REBOOT_ACTIONS,
            start_at=start_at,
            end_at=end_at,
            core_id=filters.get("core_id"),
            node_id=filters.get("node_id"),
            limit=5000,
            max_limit=5000,
        )
        ranking: dict[str, int] = {}
        for event in events:
            event_node_key = str(event.get("node_key") or "")
            if not event_node_key:
                continue
            ranking[event_node_key] = ranking.get(event_node_key, 0) + 1
        ranked = [
            {
                "name": self._node_label(node_key_value),
                "reboot_count": count,
            }
            for node_key_value, count in ranking.items()
        ]
        ranked.sort(key=lambda item: item["reboot_count"], reverse=True)
        return {
            "total_reboots": len(events),
            "ranking": ranked[:5],
        }

    def _scope_node_keys(self, scope: NotificationScope) -> set[str]:
        if scope.type == "global":
            return {str(key) for key in self.task_center.nodes}
        if scope.type == "core":
            return {
                str(key)
                for key, node in self.task_center.nodes.items()
                if str(getattr(node, "core_id", "")) == str(scope.core_id or "")
            }
        return {node_key(str(scope.core_id), int(scope.node_id or 0))}

    def _node_label(self, node_key_value: str) -> str:
        node_config = self.task_center.node_configs.get(node_key_value)
        if node_config is not None and getattr(node_config, "name", ""):
            return str(node_config.name)
        return node_key_value

    @staticmethod
    def _prefixed_subject(prefix: str, subject: str) -> str:
        cleaned = str(prefix or "").strip()
        return f"{cleaned} {subject}".strip() if cleaned else subject

    @staticmethod
    def _email_message(
        *,
        email_config: NotificationEmailConfig,
        recipients: tuple[str, ...],
        subject: str,
        body: str,
    ) -> dict[str, Any]:
        sender_name = str(email_config.from_name or "").strip()
        from_header = f"{sender_name} <{email_config.from_email}>" if sender_name else email_config.from_email
        return {
            "subject": subject,
            "body": body,
            "recipients": recipients,
            "from_header": from_header,
        }

    def _record_policy_event(
        self,
        policy: NotificationPolicy,
        action: str,
        message: str,
        severity: str,
        decision: NotificationDecision,
        extra: dict[str, Any],
    ) -> None:
        payload = {
            "policy_id": policy.id,
            "policy_name": policy.name,
            "kind": policy.kind,
            "scope_key": decision.scope_key,
            "trigger_key": decision.trigger_key,
            "recipients": list(decision.recipients),
            **extra,
        }
        self._record_event(action=action, message=message, severity=severity, payload=payload)

    def _record_event(
        self,
        *,
        action: str,
        message: str,
        severity: str = "info",
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self.event_recorder is None:
            return
        self.event_recorder(
            category="notification",
            action=action,
            message=message,
            severity=severity,
            payload=payload or {},
        )


def _scope_key(scope: NotificationScope) -> str:
    if scope.type == "global":
        return "global"
    if scope.type == "core":
        return str(scope.core_id)
    return node_key(str(scope.core_id), int(scope.node_id or 0))


def _scope_label(scope: NotificationScope) -> str:
    if scope.type == "global":
        return "全局"
    if scope.type == "core":
        return f"核心 {scope.core_id}"
    return f"节点 {node_key(str(scope.core_id), int(scope.node_id or 0))}"


def _event_scope_filters(scope: NotificationScope) -> dict[str, Any]:
    if scope.type == "global":
        return {}
    if scope.type == "core":
        return {"core_id": scope.core_id}
    return {"core_id": scope.core_id, "node_id": int(scope.node_id or 0)}


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed
