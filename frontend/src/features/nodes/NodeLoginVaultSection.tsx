import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, Eye, EyeOff, KeyRound, ShieldAlert, Trash2 } from "lucide-react";
import { ConfirmModal } from "../shared/ui";
import {
  deleteLoginVaultNode,
  fetchLoginTemplates,
  fetchLoginVaultNode,
  resetLoginVaultCircuit,
  updateLoginVaultNode,
} from "../ops/api";
import {
  formatLoginVaultError,
  formatOpsTimestamp,
  isLoginVaultNotFoundError,
  isLoginVaultUnavailableError,
  isTemplateUnattendedReady,
  resolveBootReloginStatusLabel,
  resolveOpsErrorCodeLabel,
} from "../ops/logic";
import type { LoginTemplate, LoginVaultNodeSummary } from "../ops/types";

export function NodeLoginVaultSection({
  coreId,
  nodeId,
  busy,
  refreshNonce = 0,
  onChanged,
  onOpenOpsLoginTemplates,
}: {
  coreId: string;
  nodeId: number;
  busy: boolean;
  refreshNonce?: number;
  onChanged?: () => void;
  onOpenOpsLoginTemplates?: () => void;
}) {
  const [summary, setSummary] = useState<LoginVaultNodeSummary | null>(null);
  const [templates, setTemplates] = useState<LoginTemplate[]>([]);
  const [templatesError, setTemplatesError] = useState("");
  const [loading, setLoading] = useState(true);
  const [vaultUnavailable, setVaultUnavailable] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [mutating, setMutating] = useState(false);
  const [notice, setNotice] = useState<{ tone: "success" | "warning" | "error"; text: string } | null>(null);

  const [templateId, setTemplateId] = useState<string>("");
  const [autoRelogin, setAutoRelogin] = useState(false);
  const [bindingDirty, setBindingDirty] = useState(false);

  const [credEditorOpen, setCredEditorOpen] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  const mountedRef = useRef(true);
  const requestRef = useRef<AbortController | null>(null);
  const prevRefreshNonceRef = useRef(refreshNonce);

  const clearCredentialFields = useCallback(() => {
    setUsername("");
    setPassword("");
    setShowPassword(false);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      requestRef.current?.abort();
    };
  }, []);

  const syncFormFromSummary = useCallback((next: LoginVaultNodeSummary | null) => {
    setTemplateId(next?.login_template_id ?? "");
    setAutoRelogin(Boolean(next?.auto_relogin_enabled));
    setBindingDirty(false);
  }, []);

  const loadData = useCallback(async () => {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setLoading(true);
    setLoadError("");
    setTemplatesError("");
    setVaultUnavailable(false);
    try {
      const [vaultResult, tplResult] = await Promise.allSettled([
        fetchLoginVaultNode(coreId, nodeId, controller.signal),
        fetchLoginTemplates(controller.signal),
      ]);
      if (!mountedRef.current || controller.signal.aborted) return;

      if (tplResult.status === "fulfilled") {
        setTemplates(tplResult.value.items);
        setTemplatesError("");
      } else {
        setTemplatesError(formatLoginVaultError(tplResult.reason, "加载登号模板列表失败"));
      }

      if (vaultResult.status === "fulfilled") {
        setSummary(vaultResult.value);
        syncFormFromSummary(vaultResult.value);
      } else if (isLoginVaultNotFoundError(vaultResult.reason)) {
        setSummary(null);
        syncFormFromSummary(null);
      } else if (isLoginVaultUnavailableError(vaultResult.reason)) {
        setSummary(null);
        syncFormFromSummary(null);
        setVaultUnavailable(true);
      } else {
        setLoadError(formatLoginVaultError(vaultResult.reason, "读取节点安全凭据状态失败"));
      }
    } finally {
      if (mountedRef.current && requestRef.current === controller) {
        setLoading(false);
      }
    }
  }, [coreId, nodeId, syncFormFromSummary]);

  useEffect(() => {
    setSummary(null);
    setLoadError("");
    setTemplatesError("");
    setVaultUnavailable(false);
    setNotice(null);
    setCredEditorOpen(false);
    setConfirmDeleteOpen(false);
    clearCredentialFields();
    void loadData();
  }, [clearCredentialFields, coreId, loadData, nodeId]);

  useEffect(() => {
    if (prevRefreshNonceRef.current === refreshNonce) return;
    prevRefreshNonceRef.current = refreshNonce;
    void loadData();
  }, [loadData, refreshNonce]);

  const templateById = useMemo(
    () => new Map(templates.map((tpl) => [tpl.id, tpl])),
    [templates],
  );
  const selectedTemplate = templateId ? templateById.get(templateId) ?? null : null;
  const templateUnknown = Boolean(templateId && !selectedTemplate);
  const boundTemplate = summary?.login_template_id
    ? templateById.get(summary.login_template_id) ?? null
    : null;
  const selectedTemplateReady = isTemplateUnattendedReady(selectedTemplate);
  const hasSavedCred = Boolean(summary?.has_credential);
  const canEnableAutoRelogin = hasSavedCred && Boolean(selectedTemplate) && selectedTemplateReady;
  const disabledAll = busy || mutating || loading || vaultUnavailable || Boolean(loadError);

  const chipMeta = useMemo(() => {
    if (vaultUnavailable) return { tone: "red" as const, label: "保险库锁定" };
    if (summary?.circuit_open) return { tone: "red" as const, label: "已熔断" };
    if (summary?.pending_attempt) return { tone: "orange" as const, label: "待确认" };
    if (summary?.has_credential) return { tone: "green" as const, label: "已保存" };
    return { tone: "gray" as const, label: "未配置" };
  }, [summary, vaultUnavailable]);

  async function handleSaveBinding() {
    if (disabledAll || !hasSavedCred) return;
    setMutating(true);
    setNotice(null);
    try {
      const nextAuto = !templateId
        ? false
        : selectedTemplate
          ? (selectedTemplateReady ? autoRelogin : false)
          : Boolean(summary?.auto_relogin_enabled ?? autoRelogin);
      const updated = await updateLoginVaultNode(coreId, nodeId, {
        login_template_id: templateId || null,
        auto_relogin_enabled: nextAuto,
      });
      if (!mountedRef.current) return;
      setSummary(updated);
      syncFormFromSummary(updated);
      setNotice({ tone: "success", text: "已保存模板绑定与自动重登设置" });
      onChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatLoginVaultError(err, "保存绑定失败") });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  async function handleSaveCredential(event: React.FormEvent) {
    event.preventDefault();
    if (disabledAll) return;
    const trimmedUser = username.trim();
    const submittedPassword = password;
    if (!trimmedUser || !submittedPassword) {
      setNotice({ tone: "warning", text: "请同时填写账号与密码" });
      return;
    }
    setPassword("");
    setShowPassword(false);
    setMutating(true);
    setNotice(null);
    try {
      const nextAuto = !templateId
        ? false
        : selectedTemplate
          ? (selectedTemplateReady ? autoRelogin : false)
          : Boolean(summary?.auto_relogin_enabled ?? autoRelogin);
      const updated = await updateLoginVaultNode(coreId, nodeId, {
        username: trimmedUser,
        password: submittedPassword,
        login_template_id: templateId || null,
        auto_relogin_enabled: nextAuto,
      });
      if (!mountedRef.current) return;
      clearCredentialFields();
      setCredEditorOpen(false);
      setSummary(updated);
      syncFormFromSummary(updated);
      setNotice({ tone: "success", text: "已加密保存节点账号密码（原密文已更新并清除熔断）" });
      onChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatLoginVaultError(err, "保存节点凭据失败（密码已清空，请重新输入）") });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  async function handleResetCircuit() {
    if (disabledAll || !summary) return;
    setMutating(true);
    setNotice(null);
    try {
      const updated = await resetLoginVaultCircuit(coreId, nodeId);
      if (!mountedRef.current) return;
      setSummary(updated);
      syncFormFromSummary(updated);
      setNotice({ tone: "success", text: "已重置熔断并清除调度退避" });
      onChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatLoginVaultError(err, "重置熔断失败") });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  async function handleDeleteCredential() {
    if (disabledAll || !summary) return;
    setMutating(true);
    setNotice(null);
    try {
      await deleteLoginVaultNode(coreId, nodeId);
      if (!mountedRef.current) return;
      setConfirmDeleteOpen(false);
      setSummary(null);
      syncFormFromSummary(null);
      clearCredentialFields();
      setCredEditorOpen(false);
      setNotice({ tone: "success", text: "已删除该节点的加密凭据" });
      onChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setConfirmDeleteOpen(false);
      setNotice({ tone: "error", text: formatLoginVaultError(err, "删除凭据失败") });
    } finally {
      if (mountedRef.current) setMutating(false);
    }
  }

  const autoReloginDisabledReason = useMemo(() => {
    if (!hasSavedCred) return "先选模板，录入账密时一并保存";
    if (!templateId) return "需先绑定模板";
    if (!selectedTemplate) {
      return templatesError
        ? "模板列表加载失败，暂保留原有自动重登状态"
        : "已绑模板暂不可用，请重试或重新选择";
    }
    if (!selectedTemplateReady) return "所选模板未开启掉登检测或缺少有效成功校验";
    return "";
  }, [hasSavedCred, selectedTemplate, selectedTemplateReady, templateId, templatesError]);

  const alertActive = Boolean(summary && (summary.circuit_open || summary.pending_attempt));
  const circuitReasonText = summary?.circuit_reason
    ? resolveOpsErrorCodeLabel(summary.circuit_reason)
    : "";

  return (
    <section className="detail-kv-group detail-kv-group-full tabular-nums node-vault-section" aria-label="安全凭据与自动重登">
      <div className="detail-kv-group-header">
        <h3>安全凭据与开机自动重登</h3>
        <div className="node-cg-header-right">
          <span className="node-cg-banner-label">
            <span className={`sq ${chipMeta.tone}`} aria-hidden="true" />
            <span>{chipMeta.label}</span>
          </span>
          <button
            className="inline-link-button"
            type="button"
            disabled={loading || mutating}
            onClick={() => void loadData()}
          >
            {loading ? "读取中…" : "刷新"}
          </button>
        </div>
      </div>

      {notice && (
        <div className={`node-cg-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
          {notice.text}
        </div>
      )}

      {vaultUnavailable ? (
        <div className="node-vault-alert is-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <div className="node-vault-alert-copy">
            <strong>节点加密凭据库不可用（503）</strong>
            <span>文件损坏或异机 DPAPI 解封失败，当前已只读锁定。请前往「运维 → 登号模板」通过迁移包覆盖恢复或显式重置。</span>
          </div>
          {onOpenOpsLoginTemplates && (
            <button
              type="button"
              className="secondary-button ops-row-btn"
              onClick={onOpenOpsLoginTemplates}
            >
              前往恢复
            </button>
          )}
        </div>
      ) : loadError ? (
        <div className="node-cg-inline-note is-error" role="alert">{loadError}</div>
      ) : loading && !summary ? (
        <div className="node-cg-inline-note">正在读取节点安全凭据状态…</div>
      ) : (
        <div className="node-cg-body">
          {alertActive && summary && (
            <div className={`node-vault-alert ${summary.circuit_open ? "is-error" : "is-warning"}`} role="alert">
              <ShieldAlert size={15} aria-hidden="true" />
              <div className="node-vault-alert-copy">
                <strong>
                  {summary.circuit_open ? "自动重登已熔断" : "上次发密重登待确认"}
                  {summary.consecutive_failures > 0 ? `（连续失败 ${summary.consecutive_failures} 次）` : ""}
                </strong>
                <span>
                  {summary.circuit_open
                    ? (circuitReasonText || "触发安全保护，已暂停自动启动与重登")
                    : `尝试时间 ${formatOpsTimestamp(summary.pending_attempt?.issued_at)}，未收到终态回报`}
                  {summary.last_guard ? ` · 守卫：${summary.last_guard}` : ""}
                </span>
              </div>
              <button
                type="button"
                className="secondary-button ops-row-btn"
                disabled={disabledAll}
                onClick={() => void handleResetCircuit()}
              >
                重置熔断
              </button>
            </div>
          )}

          {templatesError && (
            <div className="node-cg-notice is-warning node-vault-tpl-error" role="alert">
              <span>{templatesError}</span>
              <button
                type="button"
                className="inline-link-button"
                disabled={loading || mutating}
                onClick={() => void loadData()}
              >
                重试
              </button>
            </div>
          )}

          {hasSavedCred || alertActive ? (
            <div className="node-vault-stats">
              <div className="node-vault-stat">
                <span className="detail-kv-label">已保存凭据</span>
                <span className="node-vault-stat-val">
                  {hasSavedCred && summary ? (
                    <>
                      <strong className="mono">{summary.username_hint || "已加密"}</strong>
                      <em className="node-vault-ver mono">v{summary.credential_version}</em>
                    </>
                  ) : (
                    <span className="node-cg-meta">未录入</span>
                  )}
                </span>
              </div>
              <div className="node-vault-stat">
                <span className="detail-kv-label">绑定模板</span>
                <span className="node-vault-stat-val">
                  {summary?.login_template_id ? (
                    <>
                      <span>{boundTemplate?.name ?? summary.login_template_id}</span>
                      {boundTemplate && (
                        <em className={`node-vault-tag ${isTemplateUnattendedReady(boundTemplate) ? "is-ready" : ""}`.trim()}>
                          {isTemplateUnattendedReady(boundTemplate) ? "已开检测" : "未开检测"}
                        </em>
                      )}
                    </>
                  ) : (
                    <span className="node-cg-meta">未绑定</span>
                  )}
                </span>
              </div>
              <div className="node-vault-stat">
                <span className="detail-kv-label">开机自动重登</span>
                <span className="node-vault-stat-val">
                  <strong>{summary?.auto_relogin_enabled ? "已开启" : "已关闭"}</strong>
                </span>
              </div>
              <div className="node-vault-stat">
                <span className="detail-kv-label">最近自动重登</span>
                <span className="node-vault-stat-val">
                  {summary?.last_status ? (
                    <span title={summary.last_error ? resolveOpsErrorCodeLabel(summary.last_error) : undefined}>
                      {resolveBootReloginStatusLabel(summary.last_status)}
                      {summary.last_relogin_at ? ` · ${formatOpsTimestamp(summary.last_relogin_at)}` : ""}
                    </span>
                  ) : (
                    <span className="node-cg-meta">暂无记录</span>
                  )}
                </span>
              </div>
            </div>
          ) : (
            <div className="node-vault-empty-bar">
              <span className="node-cg-meta">未录入加密账密；先选模板，录入账密时一并保存</span>
              <button
                type="button"
                className="secondary-button ops-row-btn"
                disabled={disabledAll}
                onClick={() => {
                  setCredEditorOpen((open) => {
                    if (open) clearCredentialFields();
                    return !open;
                  });
                  setNotice(null);
                }}
              >
                <KeyRound size={12} aria-hidden="true" />
                <span>{credEditorOpen ? "收起录入" : "录入账密"}</span>
              </button>
            </div>
          )}

          <div className="node-vault-controls">
            <label className="node-vault-tpl-field">
              <span className="detail-kv-label">渠道登号模板</span>
              <select
                aria-label="节点绑定登号模板"
                value={templateId}
                disabled={disabledAll}
                onChange={(e) => {
                  const nextTplId = e.target.value;
                  setTemplateId(nextTplId);
                  setBindingDirty(true);
                  const nextTpl = nextTplId ? templateById.get(nextTplId) ?? null : null;
                  if (!nextTplId || (nextTpl && !isTemplateUnattendedReady(nextTpl))) {
                    setAutoRelogin(false);
                  }
                }}
              >
                <option value="">不绑定模板</option>
                {templateUnknown && (
                  <option value={templateId}>
                    {templateId}（{templatesError ? "模板列表未加载" : "模板信息暂不可用"}）
                  </option>
                )}
                {templates.map((tpl) => {
                  const ready = isTemplateUnattendedReady(tpl);
                  return (
                    <option key={tpl.id} value={tpl.id}>
                      {tpl.name}{ready ? "（已开掉登检测）" : "（未开检测）"}
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="node-vault-switch">
              <input
                type="checkbox"
                checked={templateUnknown ? autoRelogin : (canEnableAutoRelogin ? autoRelogin : false)}
                disabled={disabledAll || !canEnableAutoRelogin}
                onChange={(e) => {
                  setAutoRelogin(e.target.checked);
                  setBindingDirty(true);
                }}
              />
              <span>托管开机掉登录自动重登</span>
            </label>
          </div>

          {!canEnableAutoRelogin && autoReloginDisabledReason && (hasSavedCred || alertActive) && (
            <div className="node-cg-inline-note">{autoReloginDisabledReason}</div>
          )}

          {(hasSavedCred || alertActive || summary) && (
            <div className="node-cg-actions">
              {hasSavedCred && (
                <button
                  type="button"
                  className="dark-button ops-row-btn"
                  disabled={disabledAll || !bindingDirty}
                  onClick={() => void handleSaveBinding()}
                >
                  保存绑定
                </button>
              )}
              <button
                type="button"
                className="secondary-button ops-row-btn"
                disabled={disabledAll}
                onClick={() => {
                  setCredEditorOpen((open) => {
                    if (open) clearCredentialFields();
                    return !open;
                  });
                  setNotice(null);
                }}
              >
                <KeyRound size={12} aria-hidden="true" />
                <span>{credEditorOpen ? "收起录入" : hasSavedCred ? "更新账密" : "录入账密"}</span>
              </button>
              {summary && (
                <button
                  type="button"
                  className="danger-button ops-row-btn"
                  disabled={disabledAll}
                  onClick={() => setConfirmDeleteOpen(true)}
                >
                  <Trash2 size={12} aria-hidden="true" />
                  <span>删除凭据</span>
                </button>
              )}
            </div>
          )}

          {credEditorOpen && (
            <form className="node-vault-cred-form" onSubmit={(e) => void handleSaveCredential(e)}>
              <div className="node-vault-cred-grid">
                <label className="node-vault-field">
                  <span className="detail-kv-label">游戏账号</span>
                  <input
                    type="text"
                    autoComplete="off"
                    value={username}
                    disabled={disabledAll}
                    placeholder="输入登录账号"
                    onChange={(e) => setUsername(e.target.value)}
                  />
                </label>
                <label className="node-vault-field">
                  <span className="detail-kv-label">游戏密码（不回显旧密码）</span>
                  <div className="node-vault-pw-wrap">
                    <input
                      type={showPassword ? "text" : "password"}
                      autoComplete="new-password"
                      value={password}
                      disabled={disabledAll}
                      placeholder="输入新密码"
                      onChange={(e) => setPassword(e.target.value)}
                    />
                    <button
                      type="button"
                      className="icon-button sc-icon-mini node-vault-pw-toggle"
                      title={showPassword ? "隐藏密码" : "显示密码"}
                      aria-label={showPassword ? "隐藏密码" : "显示密码"}
                      onClick={() => setShowPassword((prev) => !prev)}
                    >
                      {showPassword ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                    </button>
                  </div>
                </label>
              </div>
              <div className="node-cg-actions">
                <button
                  type="submit"
                  className="primary-button ops-row-btn"
                  disabled={disabledAll || !username.trim() || !password}
                >
                  {mutating ? "保存中…" : "加密保存"}
                </button>
                <button
                  type="button"
                  className="ghost-button ops-row-btn"
                  disabled={mutating}
                  onClick={() => {
                    clearCredentialFields();
                    setCredEditorOpen(false);
                  }}
                >
                  取消
                </button>
              </div>
            </form>
          )}
        </div>
      )}

      {confirmDeleteOpen && createPortal(
        <ConfirmModal
          title="删除节点安全凭据"
          description={`节点 ${coreId}:${nodeId}`}
          body={(
            <p className="ops-modal-copy">
              删除后该节点的加密账密与模板绑定将被移除，托管开机自动重登同时停止。确认删除吗？
            </p>
          )}
          confirmText="确认删除"
          tone="danger"
          busy={mutating}
          onCancel={() => {
            if (!mutating) setConfirmDeleteOpen(false);
          }}
          onConfirm={() => void handleDeleteCredential()}
        />,
        document.body,
      )}
    </section>
  );
}
