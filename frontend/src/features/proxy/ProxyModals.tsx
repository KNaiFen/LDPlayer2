import React, { useState } from "react";
import { AlertTriangle, X } from "lucide-react";
import type { ProxyEgressStatus, ProxyReleaseEgressPayload } from "../../types";
import { ModalShell } from "../shared/ui";
import {
  buildDisableEgressPayload,
  DISABLE_DURATION_PRESETS,
  formatReceiverTransportLabel,
  formatReceiverTransportTag,
  formatRestartFieldLabel,
  maskIpsInText,
  maskProxyHost,
  resolveReleaseDefaultTarget,
  type DisableDurationPresetId,
  type ProxyReceiverDisplayRow,
  type ProxyRestartModalSnapshot,
  type ProxyRevokeModalSnapshot,
} from "./logic";

export function RestartGatewayConfirmModal({
  snapshot,
  stale,
  privacyMode = false,
  error,
  busy,
  onCancel,
  onConfirm,
}: {
  snapshot: ProxyRestartModalSnapshot;
  stale: boolean;
  privacyMode?: boolean;
  error?: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const maskedCoreName = maskIpsInText(snapshot.coreName, privacyMode);
  const fields = snapshot.restartRequiredFields;
  const instanceId = snapshot.expectedInstanceId;
  const desiredVersion = snapshot.targetConfigVersion;
  const staleOrMissingMessage = stale
    ? "网关实例或目标配置已变化，请关闭弹窗核对后重新确认"
    : !snapshot.canSubmit
      ? "缺少网关实例或配置版本，暂无法安全重启"
      : "";
  const confirmDisabled = busy || stale || !snapshot.canSubmit;

  return (
    <ModalShell className="small" backdropClassName="confirm-modal-backdrop" onClose={() => { if (!busy) onCancel(); }}>
      <div className="modal-header">
        <div>
          <h2>{`确认重启 ${maskedCoreName} 代理网关？`}</h2>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel} disabled={busy}>
          <X size={18} />
        </button>
      </div>
      <div className="modal-warning proxy-impact-neutral">
        <div className="action-impact-body">
          <p>重启网关会短暂中断当前 Shadowsocks 转发连接，并切换到最新期望配置与代码版本。</p>
          <div className="action-impact-panel">
            <strong>核心：{maskedCoreName} ({snapshot.coreId})</strong>
            <span className="mono">实例 ID：{instanceId ? instanceId.slice(0, 12) : "未上报"}</span>
            <span className="mono">目标配置版本：{desiredVersion ? desiredVersion.slice(0, 12) : "未上报"}</span>
            {snapshot.codeUpdatePending && (
              <span className="impact-warning warning">检测到代理源码更新，重启后加载新代码。</span>
            )}
            {fields.length > 0 && (
              <span className="impact-warning warning">
                待生效冷配置：{fields.map(formatRestartFieldLabel).join("、")}
              </span>
            )}
          </div>
        </div>
      </div>
      {staleOrMissingMessage && (
        <div className="proxy-modal-signal-alert" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{staleOrMissingMessage}</span>
        </div>
      )}
      {error && <div className="form-error" role="alert">{error}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={onCancel} disabled={busy}>取消</button>
        <button className="dark-button" type="button" onClick={onConfirm} disabled={confirmDisabled}>
          {busy ? "处理中..." : "确认重启"}
        </button>
      </div>
    </ModalShell>
  );
}

export function DisableEgressModal({
  egress,
  privacyMode = false,
  error = "",
  onClearError,
  busy,
  onCancel,
  onConfirm,
}: {
  egress: ProxyEgressStatus;
  privacyMode?: boolean;
  error?: string;
  onClearError?: () => void;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (payload: { duration_seconds?: number | null; reason?: string }) => void;
}) {
  const [preset, setPreset] = useState<DisableDurationPresetId>("1h");
  const [customMinutes, setCustomMinutes] = useState("30");
  const [reason, setReason] = useState("");
  const [localError, setLocalError] = useState("");
  const displayError = localError || (error ? maskIpsInText(error, privacyMode) : "");

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    const built = buildDisableEgressPayload(preset, customMinutes, reason);
    if (!built.ok) {
      setLocalError(built.error);
      return;
    }
    setLocalError("");
    onClearError?.();
    onConfirm(built.payload);
  }

  return (
    <ModalShell className="small" onClose={() => { if (!busy) onCancel(); }}>
      <div className="modal-header">
        <div>
          <h2>手工禁用出口</h2>
          <p>{maskIpsInText(egress.name || egress.egress_id, privacyMode)} ({egress.egress_id})</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel} disabled={busy}>
          <X size={18} />
        </button>
      </div>
      <form className="proxy-modal-form" onSubmit={handleSubmit}>
        <div className="proxy-modal-section">
          <span className="batch-scope-label">禁用时长</span>
          <div className="proxy-preset-grid" role="group" aria-label="禁用时长预设">
            {DISABLE_DURATION_PRESETS.map((item) => (
              <button
                key={item.id}
                type="button"
                className={preset === item.id ? "active" : ""}
                aria-pressed={preset === item.id}
                onClick={() => {
                  setPreset(item.id);
                  setLocalError("");
                  onClearError?.();
                }}
                disabled={busy}
              >
                {item.label}
              </button>
            ))}
          </div>
        </div>
        {preset === "custom" && (
          <label className="field-line compact-field">
            自定义分钟数
            <input
              type="number"
              min={1}
              step={1}
              value={customMinutes}
              onChange={(event) => {
                setCustomMinutes(event.target.value);
                setLocalError("");
                onClearError?.();
              }}
              disabled={busy}
              data-modal-focus
            />
          </label>
        )}
        <label className="field-line compact-field">
          禁用原因（可选）
          <input
            type="text"
            maxLength={1024}
            value={reason}
            placeholder="例如：上游链路抖动，临时摘除排查"
            onChange={(event) => {
              setReason(event.target.value);
              if (error) onClearError?.();
            }}
            disabled={busy}
            data-modal-focus={preset !== "custom" ? true : undefined}
          />
        </label>
        {displayError && <div className="form-error" role="alert">{displayError}</div>}
        <div className="button-row confirm-actions">
          <button className="secondary-button" type="button" onClick={onCancel} disabled={busy}>取消</button>
          <button className="dark-button" type="submit" disabled={busy}>
            {busy ? "处理中..." : "确认禁用"}
          </button>
        </div>
      </form>
    </ModalShell>
  );
}

export function ReleaseEgressModal({
  egress,
  privacyMode = false,
  error = "",
  onClearError,
  busy,
  onCancel,
  onConfirm,
}: {
  egress: ProxyEgressStatus;
  privacyMode?: boolean;
  error?: string;
  onClearError?: () => void;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (payload: ProxyReleaseEgressPayload) => void;
}) {
  const [target, setTarget] = useState<"manual" | "auto" | "all">(() => resolveReleaseDefaultTarget(egress));
  const [reason, setReason] = useState("");
  const bothDisabled = egress.manual_disabled && egress.auto_disabled;
  const displayError = error ? maskIpsInText(error, privacyMode) : "";

  function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    onClearError?.();
    onConfirm({ target, reason: reason.trim() });
  }

  return (
    <ModalShell className="small" onClose={() => { if (!busy) onCancel(); }}>
      <div className="modal-header">
        <div>
          <h2>解除出口禁用</h2>
          <p>{maskIpsInText(egress.name || egress.egress_id, privacyMode)} ({egress.egress_id})</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel} disabled={busy}>
          <X size={18} />
        </button>
      </div>
      <form className="proxy-modal-form" onSubmit={handleSubmit}>
        <div className="proxy-modal-section">
          <span className="batch-scope-label">解除范围</span>
          {bothDisabled ? (
            <div className="proxy-release-options" role="group" aria-label="解除禁用目标">
              {([
                { value: "all", label: "全部解除 (all)" },
                { value: "manual", label: "仅手工禁用 (manual)" },
                { value: "auto", label: "仅自动禁用 (auto)" },
              ] as const).map((option) => (
                <button
                  key={option.value}
                  type="button"
                  className={target === option.value ? "active" : ""}
                  aria-pressed={target === option.value}
                  onClick={() => {
                    setTarget(option.value);
                    if (error) onClearError?.();
                  }}
                  disabled={busy}
                >
                  {option.label}
                </button>
              ))}
            </div>
          ) : (
            <div className="proxy-release-summary mono">
              当前处于{egress.manual_disabled ? "手工禁用" : egress.auto_disabled ? "自动禁用" : "禁用"}状态，将按{" "}
              <strong>{target}</strong> 解除并触发路由恢复。
            </div>
          )}
        </div>
        <label className="field-line compact-field">
          操作备注（可选）
          <input
            type="text"
            maxLength={1024}
            value={reason}
            placeholder="例如：链路验证已恢复"
            onChange={(event) => {
              setReason(event.target.value);
              if (error) onClearError?.();
            }}
            disabled={busy}
            data-modal-focus
          />
        </label>
        {displayError && <div className="form-error" role="alert">{displayError}</div>}
        <div className="button-row confirm-actions">
          <button className="secondary-button" type="button" onClick={onCancel} disabled={busy}>取消</button>
          <button className="primary-button" type="submit" disabled={busy}>
            {busy ? "处理中..." : "确认解除"}
          </button>
        </div>
      </form>
    </ModalShell>
  );
}

export function ExportReceiverConfirmModal({
  receiver,
  privacyMode,
  error = "",
  busy,
  onCancel,
  onConfirm,
}: {
  receiver: ProxyReceiverDisplayRow;
  privacyMode: boolean;
  error?: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const maskedName = maskIpsInText(receiver.name, privacyMode);
  const transportLabel = formatReceiverTransportLabel(receiver.transport);
  const transportTag = formatReceiverTransportTag(receiver.transport);
  const displayError = error ? maskIpsInText(error, privacyMode) : "";

  return (
    <ModalShell
      className="small"
      backdropClassName={`confirm-modal-backdrop ${privacyMode ? "privacy-mode" : ""}`.trim()}
      onClose={() => { if (!busy) onCancel(); }}
    >
      <div className="modal-header">
        <div>
          <h2>{`确认下载 ${maskedName} VPS 配置？`}</h2>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel} disabled={busy}>
          <X size={18} />
        </button>
      </div>
      <div className="modal-warning proxy-impact-neutral">
        <div className="action-impact-body">
          <p>导出的 JSON 文件包含该 Receiver 的明文 DDNS Token，仅限直接拷贝至对应 VPS 部署，前端不会缓存或展示该凭据。</p>
          <div className="action-impact-panel">
            <strong>{maskedName} ({receiver.id})</strong>
            <span className="mono">
              传输模式：{transportLabel}（{transportTag}） · 协议 v{receiver.protocolVersion}
            </span>
            <span className="mono">
              主机：{maskProxyHost(receiver.config?.host, privacyMode)} · LAN 端口：{receiver.config?.ddns_api_port_lan ?? "—"} · WAN 端口：{receiver.config?.ddns_api_port_wan ?? "—"}
            </span>
            {receiver.transport === "tcp" && (
              <span className="impact-warning warning">
                纯明文 TCP 无加密，请确保 VPS Receiver 与 Core 已升级到支持 TCP 模式的版本。
              </span>
            )}
          </div>
        </div>
      </div>
      {displayError && <div className="form-error" role="alert">{displayError}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={onCancel} disabled={busy}>取消</button>
        <button className="dark-button" type="button" onClick={onConfirm} disabled={busy}>
          {busy ? "处理中..." : "下载配置"}
        </button>
      </div>
    </ModalShell>
  );
}

export function RevokeSourceConfirmModal({
  snapshot,
  privacyMode,
  error,
  busy,
  onCancel,
  onConfirm,
}: {
  snapshot: ProxyRevokeModalSnapshot;
  privacyMode: boolean;
  error?: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const maskedReceiverName = maskIpsInText(snapshot.receiverName, privacyMode);
  const maskedActiveCores = snapshot.activeBoundCoreNames
    .map((name) => maskIpsInText(name, privacyMode))
    .join("、");

  return (
    <ModalShell className="small" backdropClassName="confirm-modal-backdrop" onClose={() => { if (!busy) onCancel(); }}>
      <div className="modal-header">
        <div>
          <h2>确认撤销 DDNS 来源？</h2>
          <p className="mono">{maskedReceiverName} ({snapshot.receiverId})</p>
        </div>
        <button className="icon-button" type="button" title="关闭" aria-label="关闭" onClick={onCancel} disabled={busy}>
          <X size={18} />
        </button>
      </div>
      <div className="modal-warning proxy-impact-neutral">
        <div className="action-impact-body">
          <p>
            将向该 v2 Receiver 提交 <code className="mono">remove</code> 指令移除来源登记；若其他来源仍使用相同公网 IP，对应放行规则会继续保留。
          </p>
          <div className="action-impact-panel">
            <strong>目标 Receiver：{maskedReceiverName} ({snapshot.receiverId})</strong>
            <span className="mono">撤销来源 ID：{snapshot.sourceId}</span>
          </div>
        </div>
      </div>
      {snapshot.activeBoundCoreNames.length > 0 && (
        <div className="proxy-modal-signal-alert" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>
            该来源仍被已启用的 Core（{maskedActiveCores}）持续同步；若未先停用该 Core 的 DDNS，下一轮同步会重新登记此来源
          </span>
        </div>
      )}
      {error && <div className="form-error" role="alert">{maskIpsInText(error, privacyMode)}</div>}
      <div className="button-row confirm-actions">
        <button className="secondary-button" type="button" data-modal-focus onClick={onCancel} disabled={busy}>
          取消
        </button>
        <button className="dark-button" type="button" onClick={onConfirm} disabled={busy}>
          {busy ? "撤销中..." : "确认撤销"}
        </button>
      </div>
    </ModalShell>
  );
}
