import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, Eye, EyeOff, KeyRound, Lock, ShieldCheck, Upload, X } from "lucide-react";
import { ModalShell } from "../shared/ui";
import {
  createLoginCredentialSession,
  createOpsJobs,
  fetchLoginTemplates,
  fetchLoginVaultNode,
  fetchScriptConfigSchema,
  revokeLoginCredentialSession,
} from "./api";
import {
  buildAccountLoginParams,
  formatLoginVaultError,
  isLoginVaultNotFoundError,
  isLoginVaultUnavailableError,
} from "./logic";
import { parseImportedProfileBundle, type ScriptProfileEntry } from "./scriptConfigLogic";
import type { LoginTemplate, LoginVaultNodeSummary } from "./types";

export interface AccountLoginTargetNode {
  core_id: string;
  node_id: number;
  name?: string;
}

type CredentialMode = "saved" | "manual";

export function AccountLoginModal({
  target,
  onClose,
  onSubmitted,
}: {
  target: AccountLoginTargetNode;
  onClose: () => void;
  onSubmitted?: (jobId?: string) => void;
}) {
  const [templates, setTemplates] = useState<LoginTemplate[]>([]);
  const [loading, setLoading] = useState(true);
  const [templateId, setTemplateId] = useState("");
  const [missingBoundTemplateId, setMissingBoundTemplateId] = useState("");

  const [savedNode, setSavedNode] = useState<LoginVaultNodeSummary | null>(null);
  const [vaultUnavailable, setVaultUnavailable] = useState(false);
  const [credMode, setCredMode] = useState<CredentialMode>("manual");
  const [saveToVault, setSaveToVault] = useState(false);

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [gamePackageOverride, setGamePackageOverride] = useState("");
  const [importedProfiles, setImportedProfiles] = useState<ScriptProfileEntry[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const importInputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);

  const clearPasswordState = useCallback(() => {
    setPassword("");
    setShowPassword(false);
    setImportedProfiles([]);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setVaultUnavailable(false);
    setSavedNode(null);
    setCredMode("manual");
    setSaveToVault(false);

    void Promise.allSettled([
      fetchLoginTemplates(controller.signal),
      fetchLoginVaultNode(target.core_id, target.node_id, controller.signal),
    ])
      .then(([tplRes, vaultRes]) => {
        if (!active || controller.signal.aborted) return;

        let loadedTemplates: LoginTemplate[] = [];
        if (tplRes.status === "fulfilled") {
          loadedTemplates = tplRes.value.items;
          setTemplates(loadedTemplates);
        } else {
          setError(tplRes.reason instanceof Error ? tplRes.reason.message : "加载登号动作模板失败");
        }

        let preferredTemplateId = loadedTemplates[0]?.id ?? "";
        let missingBoundId = "";
        if (vaultRes.status === "fulfilled" && vaultRes.value.has_credential) {
          setSavedNode(vaultRes.value);
          setCredMode("saved");
          const boundTemplateId = vaultRes.value.login_template_id?.trim() ?? "";
          if (boundTemplateId) {
            if (loadedTemplates.some((tpl) => tpl.id === boundTemplateId)) {
              preferredTemplateId = boundTemplateId;
            } else {
              preferredTemplateId = "";
              missingBoundId = boundTemplateId;
            }
          }
        } else if (vaultRes.status === "rejected") {
          if (isLoginVaultUnavailableError(vaultRes.reason)) {
            setVaultUnavailable(true);
          } else if (!isLoginVaultNotFoundError(vaultRes.reason)) {
            // Non-fatal: keep manual mode available without interrupting login.
          }
        }
        setMissingBoundTemplateId(missingBoundId);
        setTemplateId(preferredTemplateId);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [target.core_id, target.node_id]);

  const selectedTemplate = useMemo(
    () => templates.find((item) => item.id === templateId) ?? null,
    [templateId, templates],
  );

  const hasSavedCred = Boolean(savedNode?.has_credential);

  function handleClose() {
    if (submitting) return;
    clearPasswordState();
    setUsername("");
    onClose();
  }

  async function handleImportConfigJson(file: File) {
    if (submitting || loading) return;
    setError("");
    setNotice("");
    try {
      const schema = await fetchScriptConfigSchema();
      const { profiles } = parseImportedProfileBundle(await file.text(), schema);
      const withCreds = profiles.filter((p) => p.account.username.trim() || p.account.password);
      const list = withCreds.length > 0 ? withCreds : profiles;
      setImportedProfiles(list);
      setCredMode("manual");
      if (list.length > 0) {
        setUsername(list[0].account.username.trim());
        setPassword(list[0].account.password);
        setNotice(
          list.length === 1
            ? `已从配置 JSON 载入账号「${list[0].node_name || list[0].account.username}」`
            : `已从配置 JSON 读取 ${list.length} 条记录，默认带入第 1 条，可在下方切换`,
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "解析配置 JSON 失败");
    }
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (submitting) return;
    setError("");
    if (!templateId) {
      setError(
        missingBoundTemplateId
          ? "原绑定模板已失效，请重新选择登号动作模板"
          : (templates.length === 0
            ? "请先在「运维 → 登号模板」创建至少一套登号动作模板"
            : "请选择登号动作模板"),
      );
      return;
    }

    const useSaved = credMode === "saved" && hasSavedCred;
    if (!useSaved) {
      const trimmedUser = username.trim();
      if (!trimmedUser || !password) {
        setError("请输入完整的游戏账号与密码");
        return;
      }
    }

    const submittedUsername = username.trim();
    const submittedPassword = password;
    if (!useSaved) {
      clearPasswordState();
    }
    setSubmitting(true);
    let createdSessionId: string | null = null;
    try {
      let params: Record<string, unknown>;
      if (useSaved) {
        params = buildAccountLoginParams({
          templateId,
          useSavedCredential: true,
          gamePackageOverride,
          concurrency: 1,
        });
      } else {
        const session = await createLoginCredentialSession(
          [
            {
              core_id: target.core_id,
              node_id: target.node_id,
              username: submittedUsername,
              password: submittedPassword,
            },
          ],
          Math.max(1800, (selectedTemplate?.manual_timeout_seconds ?? 900) + 900),
        );
        createdSessionId = session.session_id;
        params = buildAccountLoginParams({
          templateId,
          useSavedCredential: false,
          credentialSessionId: session.session_id,
          saveCredentialsToVault: saveToVault && !vaultUnavailable,
          gamePackageOverride,
          concurrency: 1,
        });
      }

      const res = await createOpsJobs({
        kind: "account_login",
        targets: [{ core_id: target.core_id, node_id: target.node_id }],
        params,
      });
      createdSessionId = null;
      if (!mountedRef.current) return;
      clearPasswordState();
      setUsername("");
      onSubmitted?.(res.jobs[0]?.id);
      onClose();
    } catch (err) {
      if (createdSessionId) {
        void revokeLoginCredentialSession(createdSessionId).catch(() => {});
      }
      if (!mountedRef.current) return;
      setError(formatLoginVaultError(err, "提交自动登号任务失败"));
    } finally {
      if (mountedRef.current) setSubmitting(false);
    }
  }

  return createPortal(
    <ModalShell className="lt-login-modal" backdropClassName="ops-creator-backdrop" onClose={handleClose}>
      <div className="modal-header">
        <div>
          <h2>自动登号 · 节点 #{target.node_id}</h2>
          <span className="modal-subtitle mono">
            {target.core_id}:{target.node_id}{target.name ? ` · ${target.name}` : ""}
          </span>
        </div>
        <button
          type="button"
          className="icon-button"
          aria-label="关闭自动登号弹窗"
          title="关闭自动登号弹窗"
          disabled={submitting}
          onClick={handleClose}
        >
          <X size={18} aria-hidden="true" />
        </button>
      </div>

      <form onSubmit={(e) => void handleSubmit(e)}>
        <div className="lt-login-body">
          <div className="lt-security-banner">
            <ShieldCheck size={15} aria-hidden="true" />
            <span>
              {credMode === "saved" && hasSavedCred
                ? "本次将从本机 DPAPI 加密凭据库直接领取密文，不创建临时会话。"
                : "密码仅通过一次性内存会话传递，不写 SQLite / 日志；登号成功进游戏后自动关机交回调度。"}
            </span>
          </div>

          {vaultUnavailable && (
            <div className="sc-notice is-warning" role="status">
              <AlertTriangle size={13} aria-hidden="true" />
              <span> 凭据库当前不可用（503），仍可使用本次临时输入登号，但无法保存入库。</span>
            </div>
          )}

          {error && <div className="sc-notice is-error" role="alert">{error}</div>}
          {missingBoundTemplateId && !templateId && (
            <div className="sc-notice is-warning" role="alert">
              <AlertTriangle size={13} aria-hidden="true" />
              <span> 原绑定模板已失效（{missingBoundTemplateId}），请重新选择登号动作模板。</span>
            </div>
          )}
          {notice && <div className="sc-notice is-info" role="status">{notice}</div>}

          {hasSavedCred && savedNode && (
            <div className="sc-seg lt-login-mode-seg" role="tablist" aria-label="凭据来源">
              <button
                type="button"
                role="tab"
                aria-selected={credMode === "saved"}
                className={credMode === "saved" ? "is-active" : ""}
                disabled={submitting}
                onClick={() => {
                  setCredMode("saved");
                  setError("");
                }}
              >
                使用已保存凭据（{savedNode.username_hint || "已加密"}）
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={credMode === "manual"}
                className={credMode === "manual" ? "is-active" : ""}
                disabled={submitting}
                onClick={() => {
                  setCredMode("manual");
                  setError("");
                }}
              >
                本次临时输入 / 导入 JSON
              </button>
            </div>
          )}

          <label className="sc-field-row">
            <span className="sc-field-label">登号动作模板</span>
            <select
              aria-label="选择登号动作模板"
              disabled={loading || submitting || templates.length === 0}
              value={templateId}
              onChange={(e) => {
                setTemplateId(e.target.value);
                if (error) setError("");
              }}
            >
              {templates.length === 0 ? (
                <option value="">请先在「运维 → 登号模板」创建模板</option>
              ) : !templateId && (
                <option value="">
                  {missingBoundTemplateId ? "原绑定模板已失效，请重新选择" : "请选择登号动作模板"}
                </option>
              )}
              {templates.map((tpl) => (
                <option key={tpl.id} value={tpl.id}>
                  {tpl.name} ({tpl.steps.length} 步{tpl.game_packages.length > 0 ? ` · ${tpl.game_packages[0]}` : ""})
                </option>
              ))}
            </select>
          </label>

          {credMode === "manual" && (
            <>
              <div className="lt-login-import-bar">
                <input
                  ref={importInputRef}
                  type="file"
                  accept=".json,application/json"
                  hidden
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    e.target.value = "";
                    if (file) void handleImportConfigJson(file);
                  }}
                />
                <button
                  type="button"
                  className="secondary-button sc-mini-btn"
                  disabled={submitting || loading}
                  onClick={() => importInputRef.current?.click()}
                >
                  <Upload size={13} aria-hidden="true" />
                  <span>从脚本配置 JSON 导入账号密码</span>
                </button>
                {importedProfiles.length > 1 && (
                  <select
                    aria-label="选择 JSON 中的账号"
                    disabled={submitting}
                    onChange={(e) => {
                      const chosen = importedProfiles[Number(e.target.value)];
                      if (chosen) {
                        setUsername(chosen.account.username.trim());
                        setPassword(chosen.account.password);
                      }
                    }}
                  >
                    {importedProfiles.map((p, idx) => (
                      <option key={p.id} value={idx}>
                        #{idx + 1} {p.node_name || "未命名"} {p.account.username ? `(${p.account.username})` : ""}
                      </option>
                    ))}
                  </select>
                )}
              </div>

              <div className="lt-login-cred-grid">
                <label className="sc-field-row">
                  <span className="sc-field-label">游戏账号</span>
                  <input
                    type="text"
                    autoComplete="off"
                    disabled={submitting}
                    value={username}
                    placeholder="输入登录账号"
                    onChange={(e) => setUsername(e.target.value)}
                  />
                </label>
                <label className="sc-field-row">
                  <span className="sc-field-label">游戏密码（仅内存传输）</span>
                  <div className="node-vault-pw-wrap">
                    <input
                      type={showPassword ? "text" : "password"}
                      autoComplete="new-password"
                      disabled={submitting}
                      value={password}
                      placeholder="输入登录密码"
                      onChange={(e) => setPassword(e.target.value)}
                    />
                    <button
                      type="button"
                      className="icon-button sc-icon-mini node-vault-pw-toggle"
                      title={showPassword ? "隐藏密码" : "显示密码"}
                      aria-label={showPassword ? "隐藏密码" : "显示密码"}
                      disabled={submitting}
                      onClick={() => setShowPassword((prev) => !prev)}
                    >
                      {showPassword ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                    </button>
                  </div>
                </label>
              </div>

              <label className="switch-row lt-login-save-check">
                <input
                  type="checkbox"
                  checked={saveToVault && !vaultUnavailable}
                  disabled={vaultUnavailable || submitting}
                  onChange={(e) => setSaveToVault(e.target.checked)}
                />
                <span>同时加密保存到节点安全凭据库{vaultUnavailable ? "（凭据库当前不可用）" : ""}</span>
              </label>
            </>
          )}

          <label className="sc-field-row">
            <span className="sc-field-label">覆盖游戏包名（可选，留空按模板/Core 自动匹配）</span>
            <input
              type="text"
              disabled={submitting}
              value={gamePackageOverride}
              placeholder={selectedTemplate?.game_packages[0] || "例如：com.tanyu.cjhwy"}
              onChange={(e) => setGamePackageOverride(e.target.value)}
            />
          </label>
        </div>

        <div className="button-row confirm-actions lt-vault-footer">
          <button type="button" className="secondary-button" disabled={submitting} onClick={handleClose}>取消</button>
          <button
            type="submit"
            className="primary-button"
            disabled={submitting || loading || templates.length === 0 || !templateId}
          >
            {submitting ? <Lock size={14} aria-hidden="true" /> : <KeyRound size={14} aria-hidden="true" />}
            <span>{submitting ? "提交中…" : "提交自动登号任务"}</span>
          </button>
        </div>
      </form>
    </ModalShell>,
    document.body,
  );
}
