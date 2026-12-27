import React from "react";
import { Plus, Send, Trash2 } from "lucide-react";
import type {
  AppSettingsConfig,
  CoreConfig,
  NodeConfig,
  NotificationAlertPolicy,
  NotificationAlertTrigger,
  NotificationPolicy,
  NotificationReportPolicy,
  NotificationScope,
  NotificationSettings,
} from "../../types";
import {
  NumberField,
  SettingCard,
  TextField,
} from "../shared/ui";
import { draftRowKey, keepDraftRowKey } from "./draftRowKey";
import {
  DEFAULT_PROXY_ANOMALY_CONDITIONS,
  PROXY_ANOMALY_CONDITION_OPTIONS,
  uniqueId,
} from "./logic";
import { TokenListField } from "./TokenListField";

type Props = {
  notifications: NotificationSettings;
  cores: CoreConfig[];
  nodes: NodeConfig[];
  smtpPasswordConfigured: boolean;
  busy: boolean;
  testing: boolean;
  testError: string;
  testNotice: string;
  onChange: (notifications: AppSettingsConfig["notifications"]) => void;
  onSendTestEmail: () => void;
};

export function NotificationSettingsSection({
  notifications,
  cores,
  nodes,
  smtpPasswordConfigured,
  busy,
  testing,
  testError,
  testNotice,
  onChange,
  onSendTestEmail,
}: Props) {
  const alertPolicies = notifications.policies
    .map((policy, index) => ({ policy, index }))
    .filter((item): item is { policy: NotificationAlertPolicy; index: number } => item.policy.kind === "alert");
  const reportPolicies = notifications.policies
    .map((policy, index) => ({ policy, index }))
    .filter((item): item is { policy: NotificationReportPolicy; index: number } => item.policy.kind === "report");

  function updateNotifications(patch: Partial<NotificationSettings>) {
    onChange({
      ...notifications,
      ...patch,
    });
  }

  function updatePolicy(index: number, nextPolicy: NotificationPolicy) {
    updateNotifications({
      policies: notifications.policies.map((policy, currentIndex) => currentIndex === index ? keepDraftRowKey(policy, nextPolicy) : policy),
    });
  }

  function removePolicy(index: number) {
    updateNotifications({
      policies: notifications.policies.filter((_, currentIndex) => currentIndex !== index),
    });
  }

  function addAlertPolicy() {
    updateNotifications({
      policies: [
        ...notifications.policies,
        defaultAlertPolicy(notifications.policies),
      ],
    });
  }

  function addReportPolicy() {
    updateNotifications({
      policies: [
        ...notifications.policies,
        defaultReportPolicy(notifications.policies, cores),
      ],
    });
  }

  return (
    <div className="settings-grid">
      <SettingCard
        title="SMTP 配置"
        action={(
          <div className="config-card-actions">
            {notifications.defaults.recipients.length > 0 && (
              <span className="mono config-card-action-meta">默认收件人 {notifications.defaults.recipients.length}</span>
            )}
            <button className="secondary-button" type="button" disabled={busy || testing} onClick={onSendTestEmail}>
              <Send size={14} aria-hidden="true" />{testing ? "发送中" : "发送测试邮件"}
            </button>
          </div>
        )}
      >
        <div className="settings-form-grid three">
          <label className="sequence-toggle">
            <input
              type="checkbox"
              checked={notifications.email.enabled}
              onChange={(event) => updateNotifications({
                email: { ...notifications.email, enabled: event.target.checked },
              })}
            />
            <span>启用邮件发送</span>
          </label>
          <TextField
            label="SMTP Host"
            value={notifications.email.host}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, host: value } })}
          />
          <NumberField
            label="端口"
            value={notifications.email.port}
            min={1}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, port: value } })}
          />
          <TextField
            label="用户名"
            value={notifications.email.username}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, username: value } })}
          />
          <TextField
            label="SMTP 密码"
            type="password"
            value={notifications.email.password ?? ""}
            placeholder={smtpPasswordConfigured ? "留空表示不修改当前密码" : "输入 SMTP 密码"}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, password: value } })}
          />
          <label className="field-line compact-field">
            加密方式
            <select
              value={notifications.email.security}
              onChange={(event) => updateNotifications({ email: { ...notifications.email, security: event.target.value } })}
            >
              <option value="ssl">SSL</option>
              <option value="starttls">STARTTLS</option>
              <option value="none">无</option>
            </select>
          </label>
          <TextField
            label="发件人名称"
            value={notifications.email.from_name}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, from_name: value } })}
          />
          <TextField
            label="发件邮箱"
            value={notifications.email.from_email}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, from_email: value } })}
          />
          <NumberField
            label="超时（秒）"
            value={notifications.email.timeout_seconds}
            min={1}
            onChange={(value) => updateNotifications({ email: { ...notifications.email, timeout_seconds: value } })}
          />
        </div>
        {testError && <div className="form-error">{testError}</div>}
        {testNotice && <div className="form-success">{testNotice}</div>}
      </SettingCard>

      <SettingCard title="默认收件人与主题前缀">
        <div className="settings-form-grid two">
          <TokenListField
            label="默认收件人"
            values={notifications.defaults.recipients}
            separator={"\n"}
            placeholder="多个邮箱可用逗号、空格或换行分隔"
            onChange={(recipients) => updateNotifications({
              defaults: {
                ...notifications.defaults,
                recipients,
              },
            })}
          />
          <TextField
            label="主题前缀"
            value={notifications.defaults.subject_prefix}
            placeholder="例如 [值班]"
            onChange={(value) => updateNotifications({
              defaults: {
                ...notifications.defaults,
                subject_prefix: value,
              },
            })}
          />
        </div>
      </SettingCard>

      <SettingCard
        title="告警规则"
        action={(
          <button className="dark-button" type="button" onClick={addAlertPolicy}>
            <Plus size={16} aria-hidden="true" />新增告警规则
          </button>
        )}
      >
        <div className="settings-grid compact">
          {alertPolicies.length > 0 ? alertPolicies.map(({ policy, index }) => (
            <AlertPolicyEditor
              key={draftRowKey(policy)}
              policy={policy}
              cores={cores}
              nodes={nodes}
              onChange={(nextPolicy) => updatePolicy(index, nextPolicy)}
              onDelete={() => removePolicy(index)}
            />
          )) : <div className="empty-inline">当前没有告警规则</div>}
        </div>
      </SettingCard>

      <SettingCard
        title="日报任务"
        action={(
          <button className="dark-button" type="button" onClick={addReportPolicy}>
            <Plus size={16} aria-hidden="true" />新增日报任务
          </button>
        )}
      >
        <div className="settings-grid compact">
          {reportPolicies.length > 0 ? reportPolicies.map(({ policy, index }) => (
            <ReportPolicyEditor
              key={draftRowKey(policy)}
              policy={policy}
              cores={cores}
              onChange={(nextPolicy) => updatePolicy(index, nextPolicy)}
              onDelete={() => removePolicy(index)}
            />
          )) : <div className="empty-inline">当前没有日报任务</div>}
        </div>
      </SettingCard>
    </div>
  );
}

function AlertPolicyEditor({
  policy,
  cores,
  nodes,
  onChange,
  onDelete,
}: {
  policy: NotificationAlertPolicy;
  cores: CoreConfig[];
  nodes: NodeConfig[];
  onChange: (policy: NotificationAlertPolicy) => void;
  onDelete: () => void;
}) {
  const nodeScoped = policy.trigger.type === "rolling_node_reboots";
  const scopeOptions = nodeScoped ? ["node"] : ["global", "core"];
  const trigger = policy.trigger;

  return (
    <article className="config-card">
      <div className="config-card-header">
        <div>
          <strong>{policy.name || policy.id || "未命名告警"}</strong>
          <span>{policy.trigger.type}</span>
        </div>
        <button className="icon-button danger" type="button" title="删除规则" onClick={onDelete}>
          <Trash2 size={16} />
        </button>
      </div>
      <div className="settings-form-grid three">
        <TextField label="规则 ID" value={policy.id} onChange={(value) => onChange({ ...policy, id: value.trim() })} />
        <TextField label="名称" value={policy.name} onChange={(value) => onChange({ ...policy, name: value })} />
        <label className="sequence-toggle">
          <input type="checkbox" checked={policy.enabled} onChange={(event) => onChange({ ...policy, enabled: event.target.checked })} />
          <span>启用规则</span>
        </label>
        <label className="field-line compact-field">
          触发器
          <select value={policy.trigger.type} onChange={(event) => onChange(setAlertTriggerType(policy, event.target.value, nodes))}>
            <option value="rolling_total_reboots">rolling_total_reboots</option>
            <option value="rolling_node_reboots">rolling_node_reboots</option>
            <option value="rolling_abnormal_nodes">rolling_abnormal_nodes</option>
            <option value="proxy_anomaly">代理网关异常 (proxy_anomaly)</option>
          </select>
        </label>
        <label className="field-line compact-field">
          作用域
          <select
            value={policy.scope.type}
            onChange={(event) => onChange({ ...policy, scope: setScopeType(policy.scope, event.target.value, cores, nodes, nodeScoped) })}
          >
            {scopeOptions.map((option) => <option key={option} value={option}>{option}</option>)}
          </select>
        </label>
        <NumberField
          label="冷却（分钟）"
          value={policy.cooldown_minutes}
          min={0}
          onChange={(value) => onChange({ ...policy, cooldown_minutes: value })}
        />
        <ScopeFields
          scope={policy.scope}
          cores={cores}
          nodes={nodes}
          allowNodeScope={nodeScoped}
          onChange={(scope) => onChange({ ...policy, scope })}
        />
        {trigger.type !== "proxy_anomaly" && (
          <>
            <NumberField
              label="窗口（分钟）"
              value={trigger.window_minutes}
              min={1}
              onChange={(value) => onChange({ ...policy, trigger: { ...trigger, window_minutes: value } as NotificationAlertTrigger })}
            />
            <NumberField
              label="阈值"
              value={trigger.threshold}
              min={1}
              onChange={(value) => onChange({ ...policy, trigger: { ...trigger, threshold: value } as NotificationAlertTrigger })}
            />
          </>
        )}
        {trigger.type === "rolling_abnormal_nodes" && (
          <div role="group" aria-label="异常级别">
            <span>异常级别</span>
            {(["warning", "critical"] as const).map((severity) => (
              <label className="inline-check" key={severity}>
                <input
                  type="checkbox"
                  checked={trigger.severities.includes(severity)}
                  onChange={(event) => onChange({
                    ...policy,
                    trigger: {
                      ...trigger,
                      severities: event.target.checked
                        ? [...trigger.severities, severity]
                        : trigger.severities.filter((item) => item !== severity),
                    },
                  })}
                />
                {severity}
              </label>
            ))}
          </div>
        )}
      </div>
      {trigger.type === "proxy_anomaly" && (
        <div className="proxy-anomaly-conditions" role="group" aria-label="代理异常条件">
          <div className="proxy-anomaly-conditions-head">
            <span>触发条件</span>
            {trigger.conditions.length === 0 && (
              <em className="proxy-anomaly-conditions-error">至少勾选 1 项</em>
            )}
          </div>
          <div className="proxy-anomaly-conditions-grid">
            {PROXY_ANOMALY_CONDITION_OPTIONS.map((option) => (
              <label className="inline-check" key={option.value}>
                <input
                  type="checkbox"
                  checked={trigger.conditions.includes(option.value)}
                  onChange={(event) => {
                    const nextConditions = event.target.checked
                      ? Array.from(new Set([...trigger.conditions, option.value]))
                      : trigger.conditions.filter((item) => item !== option.value);
                    onChange({
                      ...policy,
                      trigger: {
                        type: "proxy_anomaly",
                        conditions: nextConditions,
                      },
                    });
                  }}
                />
                {option.label}
              </label>
            ))}
          </div>
        </div>
      )}
      <PolicyRecipientsField recipients={policy.recipients} onChange={(recipients) => onChange({ ...policy, recipients })} />
    </article>
  );
}

function ReportPolicyEditor({
  policy,
  cores,
  onChange,
  onDelete,
}: {
  policy: NotificationReportPolicy;
  cores: CoreConfig[];
  onChange: (policy: NotificationReportPolicy) => void;
  onDelete: () => void;
}) {
  return (
    <article className="config-card">
      <div className="config-card-header">
        <div>
          <strong>{policy.name || policy.id || "未命名日报"}</strong>
          <span>daily_report</span>
        </div>
        <button className="icon-button danger" type="button" title="删除日报" onClick={onDelete}>
          <Trash2 size={16} />
        </button>
      </div>
      <div className="settings-form-grid three">
        <TextField label="规则 ID" value={policy.id} onChange={(value) => onChange({ ...policy, id: value.trim() })} />
        <TextField label="名称" value={policy.name} onChange={(value) => onChange({ ...policy, name: value })} />
        <label className="sequence-toggle">
          <input type="checkbox" checked={policy.enabled} onChange={(event) => onChange({ ...policy, enabled: event.target.checked })} />
          <span>启用日报</span>
        </label>
        <label className="field-line compact-field">
          作用域
          <select
            value={policy.scope.type}
            onChange={(event) => onChange({ ...policy, scope: setScopeType(policy.scope, event.target.value, cores, [], false) as NotificationReportPolicy["scope"] })}
          >
            <option value="global">global</option>
            <option value="core">core</option>
          </select>
        </label>
        {policy.scope.type === "core" && (
          <label className="field-line compact-field">
            核心
            <select
              value={policy.scope.core_id}
              onChange={(event) => onChange({ ...policy, scope: { type: "core", core_id: event.target.value } })}
            >
              {cores.map((core) => <option key={core.id} value={core.id}>{core.name || core.id}</option>)}
            </select>
          </label>
        )}
        <TextField
          label="发送时间"
          value={policy.trigger.send_time}
          placeholder="08:00"
          onChange={(value) => onChange({ ...policy, trigger: { ...policy.trigger, send_time: value.trim() } })}
        />
      </div>
      <PolicyRecipientsField recipients={policy.recipients} onChange={(recipients) => onChange({ ...policy, recipients })} />
    </article>
  );
}

function ScopeFields({
  scope,
  cores,
  nodes,
  allowNodeScope,
  onChange,
}: {
  scope: NotificationScope;
  cores: CoreConfig[];
  nodes: NodeConfig[];
  allowNodeScope: boolean;
  onChange: (scope: NotificationScope) => void;
}) {
  if (scope.type === "global") {
    return null;
  }

  const selectedCoreId = resolveScopeCoreId(scope, cores[0]?.id ?? "default");
  const selectableNodes = nodes.length > 0 ? nodes : [];

  return (
    <>
      <label className="field-line compact-field">
        核心
        <select
          value={selectedCoreId}
          onChange={(event) => {
            const nextCoreId = event.target.value;
            if (scope.type === "node" && allowNodeScope) {
              const nextNode = selectableNodes.find((node) => node.core_id === nextCoreId) ?? selectableNodes[0];
              onChange({ type: "node", core_id: nextCoreId, node_id: nextNode?.node_id ?? 1 });
              return;
            }
            onChange({ type: "core", core_id: nextCoreId });
          }}
        >
          {cores.map((core) => <option key={core.id} value={core.id}>{core.name || core.id}</option>)}
        </select>
      </label>
      {scope.type === "node" && allowNodeScope && (
        <label className="field-line compact-field">
          节点
          <select
            value={String(scope.node_id)}
            onChange={(event) => onChange({ ...scope, node_id: Number(event.target.value) })}
          >
            {selectableNodes
              .filter((node) => node.core_id === selectedCoreId)
              .map((node) => <option key={`${node.core_id}:${node.node_id}`} value={node.node_id}>{node.name || node.node_id}</option>)}
          </select>
        </label>
      )}
    </>
  );
}

function defaultAlertPolicy(policies: NotificationPolicy[]): NotificationAlertPolicy {
  return {
    id: uniqueId("alert_policy", policies.map((policy) => policy.id)),
    name: "新告警规则",
    enabled: true,
    kind: "alert",
    channel: "email",
    scope: { type: "global" },
    recipients: null,
    cooldown_minutes: 30,
    trigger: {
      type: "rolling_total_reboots",
      window_minutes: 1440,
      threshold: 1,
    },
  };
}

function defaultReportPolicy(policies: NotificationPolicy[], cores: CoreConfig[]): NotificationReportPolicy {
  const firstCoreId = cores[0]?.id ?? "default";
  return {
    id: uniqueId("daily_report", policies.map((policy) => policy.id)),
    name: "每日报告",
    enabled: true,
    kind: "report",
    channel: "email",
    scope: { type: "core", core_id: firstCoreId },
    recipients: null,
    trigger: {
      type: "daily_report",
      send_time: "08:00",
      range: "previous_day",
    },
  };
}

function setAlertTriggerType(policy: NotificationAlertPolicy, triggerType: string, nodes: NodeConfig[]): NotificationAlertPolicy {
  if (triggerType === "proxy_anomaly") {
    return {
      ...policy,
      scope: policy.scope.type === "core" ? policy.scope : { type: "global" },
      trigger: {
        type: "proxy_anomaly",
        conditions: [...DEFAULT_PROXY_ANOMALY_CONDITIONS],
      },
    };
  }
  const windowMinutes = "window_minutes" in policy.trigger ? policy.trigger.window_minutes : 1440;
  const threshold = "threshold" in policy.trigger ? policy.trigger.threshold : 1;
  if (triggerType === "rolling_node_reboots") {
    const firstNode = nodes[0];
    return {
      ...policy,
      scope: firstNode ? { type: "node", core_id: firstNode.core_id, node_id: firstNode.node_id } : { type: "node", core_id: "default", node_id: 1 },
      trigger: {
        type: "rolling_node_reboots",
        window_minutes: windowMinutes,
        threshold,
      },
    };
  }
  if (triggerType === "rolling_abnormal_nodes") {
    return {
      ...policy,
      scope: policy.scope.type === "core" ? policy.scope : { type: "global" },
      trigger: {
        type: "rolling_abnormal_nodes",
        window_minutes: windowMinutes,
        threshold,
        severities: ["warning", "critical"],
      },
    };
  }
  return {
    ...policy,
    scope: policy.scope.type === "core" ? policy.scope : { type: "global" },
    trigger: {
      type: "rolling_total_reboots",
      window_minutes: windowMinutes,
      threshold,
    },
  };
}

function setScopeType(
  currentScope: NotificationScope,
  nextType: string,
  cores: CoreConfig[],
  nodes: NodeConfig[],
  allowNodeScope: boolean,
): NotificationScope {
  if (nextType === "global") {
    return { type: "global" };
  }
  if (nextType === "node" && allowNodeScope) {
    const firstNode = nodes[0];
    return {
      type: "node",
      core_id: firstNode?.core_id ?? resolveScopeCoreId(currentScope, cores[0]?.id ?? "default"),
      node_id: firstNode?.node_id ?? 1,
    };
  }
  return {
    type: "core",
    core_id: resolveScopeCoreId(currentScope, cores[0]?.id ?? "default"),
  };
}

function resolveScopeCoreId(scope: NotificationScope, fallback: string): string {
  if ("core_id" in scope && scope.core_id) {
    return scope.core_id;
  }
  return fallback;
}

function PolicyRecipientsField({ recipients, onChange }: {
  recipients?: string[] | null;
  onChange: (recipients: string[] | null) => void;
}) {
  return (
    <TokenListField
      label="覆盖收件人"
      values={recipients ?? []}
      separator={"\n"}
      placeholder="留空使用默认收件人"
      onChange={(values) => onChange(values.length ? values : null)}
    />
  );
}
