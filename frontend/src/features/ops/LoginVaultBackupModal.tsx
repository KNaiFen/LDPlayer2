import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AlertTriangle, Download, Eye, EyeOff, RefreshCw, ShieldCheck, Trash2, Upload, X } from "lucide-react";
import { ConfirmModal, ModalShell } from "../shared/ui";
import {
  exportLoginVaultBundle,
  fetchLoginVaultNodes,
  importLoginVaultBundle,
  resetLoginVault,
} from "./api";
import { formatLoginVaultError, isLoginVaultUnavailableError } from "./logic";

export function LoginVaultBackupModal({
  onClose,
  onVaultChanged,
}: {
  onClose: () => void;
  onVaultChanged?: () => void;
}) {
  const [checking, setChecking] = useState(true);
  const [vaultHealthy, setVaultHealthy] = useState(true);
  const [nodeCount, setNodeCount] = useState<number | null>(null);
  const [statusError, setStatusError] = useState("");

  const [exportPassphrase, setExportPassphrase] = useState("");
  const [exportConfirm, setExportConfirm] = useState("");
  const [showExportPw, setShowExportPw] = useState(false);
  const [exporting, setExporting] = useState(false);

  const [importFileName, setImportFileName] = useState("");
  const [importBundle, setImportBundle] = useState<Record<string, unknown> | null>(null);
  const [importPassphrase, setImportPassphrase] = useState("");
  const [showImportPw, setShowImportPw] = useState(false);
  const [overwrite, setOverwrite] = useState(false);
  const [importing, setImporting] = useState(false);
  const [readingFile, setReadingFile] = useState(false);

  const [resetConfirmOpen, setResetConfirmOpen] = useState(false);
  const [resetting, setResetting] = useState(false);

  const [notice, setNotice] = useState<{ tone: "success" | "warning" | "error" | "info"; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const fileReadSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const actionLockRef = useRef(false);
  const prevVaultHealthyRef = useRef<boolean | null>(null);

  const busy = exporting || importing || resetting || readingFile;

  const clearPassphrases = useCallback(() => {
    setExportPassphrase("");
    setExportConfirm("");
    setShowExportPw(false);
    setImportPassphrase("");
    setShowImportPw(false);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const checkVaultStatus = useCallback(async () => {
    setChecking(true);
    setStatusError("");
    try {
      const res = await fetchLoginVaultNodes();
      if (!mountedRef.current) return;
      const nextHealthy = res.vault_healthy !== false;
      if (prevVaultHealthyRef.current === false && nextHealthy) {
        setOverwrite(false);
      }
      prevVaultHealthyRef.current = nextHealthy;
      setVaultHealthy(nextHealthy);
      setNodeCount(res.nodes.filter((n) => n.has_credential).length);
    } catch (err) {
      if (!mountedRef.current) return;
      if (isLoginVaultUnavailableError(err)) {
        prevVaultHealthyRef.current = false;
        setVaultHealthy(false);
        setNodeCount(null);
        setOverwrite(false);
      } else {
        setStatusError(formatLoginVaultError(err, "检查凭据库状态失败"));
      }
    } finally {
      if (mountedRef.current) setChecking(false);
    }
  }, []);

  useEffect(() => {
    void checkVaultStatus();
  }, [checkVaultStatus]);

  function handleClose() {
    if (busy || actionLockRef.current) return;
    clearPassphrases();
    setImportBundle(null);
    setImportFileName("");
    onClose();
  }

  async function handleExport(event: React.FormEvent) {
    event.preventDefault();
    if (busy || actionLockRef.current || !vaultHealthy) return;
    setNotice(null);
    if (exportPassphrase.length < 8) {
      setNotice({ tone: "warning", text: "迁移口令至少需要 8 个字符" });
      return;
    }
    if (exportPassphrase !== exportConfirm) {
      setNotice({ tone: "warning", text: "两次输入的迁移口令不一致" });
      return;
    }
    const submittedPassphrase = exportPassphrase;
    setExportPassphrase("");
    setExportConfirm("");
    setShowExportPw(false);
    actionLockRef.current = true;
    setExporting(true);
    try {
      const bundle = await exportLoginVaultBundle(submittedPassphrase);
      if (!mountedRef.current) return;
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = "ldp_login_vault_backup.json";
        link.rel = "noopener";
        document.body.appendChild(link);
        link.click();
        link.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      setNotice({
        tone: "success",
        text: `已导出加密备份 ldp_login_vault_backup.json（共 ${bundle.node_count} 个节点凭据）`,
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatLoginVaultError(err, "导出加密备份失败") });
    } finally {
      actionLockRef.current = false;
      if (mountedRef.current) setExporting(false);
    }
  }

  async function handlePickImportFile(file: File) {
    if (exporting || importing || resetting || actionLockRef.current) return;
    const seq = ++fileReadSeqRef.current;
    setReadingFile(true);
    setImportBundle(null);
    setImportFileName("");
    setNotice(null);
    setOverwrite(false);
    try {
      const parsed = JSON.parse(await file.text()) as unknown;
      if (!mountedRef.current || seq !== fileReadSeqRef.current) return;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("备份 JSON 格式无效");
      }
      setImportBundle(parsed as Record<string, unknown>);
      setImportFileName(file.name);
    } catch (err) {
      if (!mountedRef.current || seq !== fileReadSeqRef.current) return;
      setImportBundle(null);
      setImportFileName("");
      setNotice({ tone: "error", text: err instanceof Error ? err.message : "读取备份 JSON 失败" });
    } finally {
      if (mountedRef.current && seq === fileReadSeqRef.current) {
        setReadingFile(false);
      }
    }
  }

  async function handleImport(event: React.FormEvent) {
    event.preventDefault();
    if (busy || actionLockRef.current) return;
    setNotice(null);
    if (!importBundle) {
      setNotice({ tone: "warning", text: "请先选择加密备份 JSON 文件" });
      return;
    }
    if (importPassphrase.length < 8) {
      setNotice({ tone: "warning", text: "请输入至少 8 位迁移口令" });
      return;
    }
    const submittedImportPassphrase = importPassphrase;
    setImportPassphrase("");
    setShowImportPw(false);
    actionLockRef.current = true;
    setImporting(true);
    try {
      const effectiveOverwrite = vaultHealthy ? overwrite : true;
      const result = await importLoginVaultBundle({
        bundle: importBundle,
        passphrase: submittedImportPassphrase,
        overwrite: effectiveOverwrite,
      });
      if (!mountedRef.current) return;
      setImportBundle(null);
      setImportFileName("");
      setOverwrite(false);
      setNotice({
        tone: "success",
        text: `导入完成：导入 ${result.imported} 条、跳过 ${result.skipped} 条（共 ${result.total} 条）。导入后各节点自动重登默认关闭，请在节点详情核对映射后再开启。`,
      });
      await checkVaultStatus();
      onVaultChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice({ tone: "error", text: formatLoginVaultError(err, "导入加密备份失败") });
    } finally {
      actionLockRef.current = false;
      if (mountedRef.current) setImporting(false);
    }
  }

  async function handleResetVault() {
    if (busy || actionLockRef.current) return;
    actionLockRef.current = true;
    setResetting(true);
    setNotice(null);
    try {
      await resetLoginVault();
      if (!mountedRef.current) return;
      setResetConfirmOpen(false);
      clearPassphrases();
      setOverwrite(false);
      setNotice({ tone: "info", text: "凭据库已清空并重建本机主密钥" });
      await checkVaultStatus();
      onVaultChanged?.();
    } catch (err) {
      if (!mountedRef.current) return;
      setResetConfirmOpen(false);
      setNotice({ tone: "error", text: formatLoginVaultError(err, "重置凭据库失败") });
    } finally {
      actionLockRef.current = false;
      if (mountedRef.current) setResetting(false);
    }
  }

  return createPortal(
    <ModalShell className="lt-vault-modal" backdropClassName="ops-creator-backdrop" onClose={handleClose}>
      <div className="modal-header">
        <div>
          <h2>凭据备份 / 迁移</h2>
          <span className="modal-subtitle">
            {checking
              ? "正在检测本机加密凭据库状态…"
              : vaultHealthy
                ? `凭据库健康 · 当前已保存 ${nodeCount ?? 0} 个节点凭据`
                : "凭据库不可用（文件损坏或异机无法解密）"}
          </span>
        </div>
        <div className="lt-vault-header-actions">
          <button
            type="button"
            className="icon-button"
            title="刷新凭据库健康态"
            aria-label="刷新凭据库健康态"
            disabled={checking || busy}
            onClick={() => {
              if (!busy && !actionLockRef.current) void checkVaultStatus();
            }}
          >
            <RefreshCw size={16} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="icon-button"
            aria-label="关闭凭据备份弹窗"
            title="关闭凭据备份弹窗"
            disabled={busy}
            onClick={handleClose}
          >
            <X size={18} aria-hidden="true" />
          </button>
        </div>
      </div>

      <div className="lt-vault-body">
        {!checking && !vaultHealthy && (
          <div className="node-vault-alert is-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <div className="node-vault-alert-copy">
              <strong>本机凭据库当前无法解密</strong>
              <span>可通过下方加密导入覆盖恢复，或清空重置后重新录入。</span>
            </div>
          </div>
        )}

        {statusError && (
          <div className="sc-notice is-error" role="alert">{statusError}</div>
        )}

        {notice && (
          <div className={`sc-notice is-${notice.tone}`} role={notice.tone === "error" ? "alert" : "status"}>
            {notice.text}
          </div>
        )}

        <form className="lt-vault-group" onSubmit={(e) => void handleExport(e)}>
          <div className="lt-vault-group-head">
            <strong>
              <ShieldCheck size={14} aria-hidden="true" />
              <span>口令加密导出</span>
            </strong>
          </div>
          <div className="lt-login-cred-grid">
            <label className="sc-field-row">
              <span className="sc-field-label">迁移口令（≥ 8 位）</span>
              <div className="node-vault-pw-wrap">
                <input
                  type={showExportPw ? "text" : "password"}
                  autoComplete="new-password"
                  disabled={!vaultHealthy || busy}
                  value={exportPassphrase}
                  placeholder="设置导出加密口令"
                  onChange={(e) => setExportPassphrase(e.target.value)}
                />
                <button
                  type="button"
                  className="icon-button sc-icon-mini node-vault-pw-toggle"
                  title={showExportPw ? "隐藏口令" : "显示口令"}
                  aria-label={showExportPw ? "隐藏导出口令" : "显示导出口令"}
                  disabled={busy}
                  onClick={() => setShowExportPw((prev) => !prev)}
                >
                  {showExportPw ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                </button>
              </div>
            </label>
            <label className="sc-field-row">
              <span className="sc-field-label">确认迁移口令</span>
              <input
                type={showExportPw ? "text" : "password"}
                autoComplete="new-password"
                disabled={!vaultHealthy || busy}
                value={exportConfirm}
                placeholder="再次输入口令"
                onChange={(e) => setExportConfirm(e.target.value)}
              />
            </label>
          </div>
          <div>
            <button
              type="submit"
              className="secondary-button sc-mini-btn"
              disabled={!vaultHealthy || busy || exportPassphrase.length < 8}
            >
              <Download size={13} aria-hidden="true" />
              <span>{exporting ? "导出中…" : "导出加密备份 JSON"}</span>
            </button>
          </div>
        </form>

        <form className="lt-vault-group" onSubmit={(e) => void handleImport(e)}>
          <div className="lt-vault-group-head">
            <strong>
              <Upload size={14} aria-hidden="true" />
              <span>口令加密导入</span>
            </strong>
          </div>
          <div className="lt-login-import-bar">
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              hidden
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) void handlePickImportFile(file);
              }}
            />
            <button
              type="button"
              className="secondary-button sc-mini-btn"
              disabled={busy}
              onClick={() => fileInputRef.current?.click()}
            >
              <Upload size={13} aria-hidden="true" />
              <span>选择备份 JSON</span>
            </button>
            <span className="lt-vault-file-name mono">
              {importFileName || "未选择文件"}
            </span>
          </div>
          <div className="lt-vault-import-row">
            <label className="sc-field-row">
              <span className="sc-field-label">备份解密口令</span>
              <div className="node-vault-pw-wrap">
                <input
                  type={showImportPw ? "text" : "password"}
                  autoComplete="new-password"
                  disabled={busy}
                  value={importPassphrase}
                  placeholder="输入导出时设置的口令"
                  onChange={(e) => setImportPassphrase(e.target.value)}
                />
                <button
                  type="button"
                  className="icon-button sc-icon-mini node-vault-pw-toggle"
                  title={showImportPw ? "隐藏口令" : "显示口令"}
                  aria-label={showImportPw ? "隐藏导入口令" : "显示导入口令"}
                  disabled={busy}
                  onClick={() => setShowImportPw((prev) => !prev)}
                >
                  {showImportPw ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                </button>
              </div>
            </label>
            <label className="switch-row lt-vault-overwrite">
              <input
                type="checkbox"
                checked={vaultHealthy ? overwrite : true}
                disabled={!vaultHealthy || busy}
                onChange={(e) => setOverwrite(e.target.checked)}
              />
              <span>覆盖已有节点凭据{!vaultHealthy ? "（损坏恢复必选）" : ""}</span>
            </label>
          </div>
          <div className="lt-vault-import-foot">
            <button
              type="submit"
              className="primary-button sc-mini-btn"
              disabled={busy || !importBundle || importPassphrase.length < 8}
            >
              <Upload size={13} aria-hidden="true" />
              <span>{importing ? "导入中…" : "导入并解密"}</span>
            </button>
            <span className="node-cg-inline-note">导入后自动重登默认关闭，核对节点映射后再开启。</span>
          </div>
        </form>

        <div className="lt-vault-group is-danger-zone">
          <div className="lt-vault-danger-row">
            <div className="lt-vault-danger-copy">
              <strong>重置凭据库</strong>
              <span>仅在异机锁定或文件损坏无法恢复时清空并重建主密钥。</span>
            </div>
            <button
              type="button"
              className="danger-button sc-mini-btn"
              disabled={busy}
              onClick={() => {
                if (!busy && !actionLockRef.current) setResetConfirmOpen(true);
              }}
            >
              <Trash2 size={13} aria-hidden="true" />
              <span>{resetting ? "重置中…" : "清空并重置"}</span>
            </button>
          </div>
        </div>
      </div>

      <div className="button-row confirm-actions lt-vault-footer">
        <button type="button" className="secondary-button" disabled={busy} onClick={handleClose}>关闭</button>
      </div>

      {resetConfirmOpen && createPortal(
        <ConfirmModal
          title="确认清空并重置凭据库"
          description="高危操作 · 不可撤销"
          tone="danger"
          body={(
            <p className="ops-modal-copy">
              将永久清空全部已保存的节点账号密码、模板绑定与熔断记录，并重新生成本机加密主密钥。建议先尝试导出或导入备份。确认重置吗？
            </p>
          )}
          confirmText="确认清空并重置"
          busy={busy}
          onCancel={() => {
            if (!busy && !actionLockRef.current) setResetConfirmOpen(false);
          }}
          onConfirm={() => void handleResetVault()}
        />,
        document.body,
      )}
    </ModalShell>,
    document.body,
  );
}
