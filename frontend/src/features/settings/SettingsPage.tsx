import React from "react";
import { AlertTriangle, RefreshCw, Save } from "lucide-react";
import { formatDateTime } from "../../utils";
import type { OpsHealthResponse, OpsSubTab } from "../ops/types";
import { ConfirmModal, ModalShell } from "../shared/ui";
import { SETTINGS_RELOAD_CONFIRMATION, SETTINGS_TABS } from "./constants";
import {
  ConfigBackupSection,
  RestoreBackupConfirmBody,
  SettingsDiffModal,
} from "./ConfigBackupSection";
import {
  CommonSettingsSection,
  ConsoleSettingsSection,
  EmulatorSettingsSection,
  RuntimeSettingsSection,
} from "./GeneralSettingsSections";
import { NotificationSettingsSection } from "./NotificationSettingsSection";
import { NodesSettingsSection } from "./NodesSettingsSection";
import { ProxySettingsSection } from "./ProxySettingsSection";
import { RecognitionSettingsSection } from "./RecognitionSettingsSection";
import { SchedulerSettingsSection } from "./SchedulerSettingsSection";
import type { SettingsTab } from "./constants";
import {
  extractPendingRuntimeSwitchInstances,
  LAUNCH_MODE_OPTIONS,
  RUNTIME_SWITCH_MIXED_CHANGES_NOTICE,
} from "./logic";
import { useSettingsPageState } from "./useSettingsPageState";

export function SettingsPage({
  onChanged,
  onDirtyChange,
  requestedTab,
  opsHealth,
  onOpenProxyCore,
  onOpenOpsTab,
}: {
  onChanged: () => void;
  onDirtyChange: (dirty: boolean) => void;
  requestedTab?: { tab: SettingsTab; nonce: number } | null;
  opsHealth?: OpsHealthResponse | null;
  onOpenProxyCore?: (coreId: string) => void;
  onOpenOpsTab?: (tab: OpsSubTab) => void;
}) {
  const state = useSettingsPageState({ onChanged, onDirtyChange, requestedTab });

  if (state.loading) {
    return <div className="loading-state">加载设置...</div>;
  }
  if (!state.draft || !state.response || !state.schedulerConfig) {
    return <div className="content-stack">{state.error && <div className="banner-error">{state.error}</div>}</div>;
  }

  return (
    <>
      <div className="settings-page" inert={state.restoring}>
        <aside className="settings-nav" aria-label="设置分类">
          {SETTINGS_TABS.map((item) => (
            <button className={state.tab === item.id ? "active" : ""} type="button" key={item.id} onClick={() => state.changeTab(item.id)}>
              <strong>{item.title}</strong>
            </button>
          ))}
        </aside>
        <section className="settings-panel">
          <div className="section-heading settings-heading">
            <div>
              <h2>{state.activeMeta.title}</h2>
            </div>
            <button className="secondary-button" type="button" onClick={() => void state.load()} disabled={state.busy}>
              <RefreshCw size={16} />重新载入
            </button>
          </div>

          {state.response.warnings.length > 0 && <div className="config-impact">{state.response.warnings.join("；")}</div>}
          {state.localErrors.length > 0 && <div className="form-error"><AlertTriangle size={16} />{state.localErrors[0]}</div>}
          {state.error && <div className="form-error"><AlertTriangle size={16} />{state.error}</div>}
          {state.notice && (
            <div className="form-success settings-notice-row">
              <span>{state.notice}</span>
              {state.runtimeSwitchJobIds.length > 0 && onOpenOpsTab && (
                <button
                  className="secondary-button ops-inline-retry"
                  type="button"
                  onClick={() => onOpenOpsTab("jobs")}
                >
                  前往任务队列
                </button>
              )}
            </div>
          )}

          {state.tab === "common" && (
            <CommonSettingsSection draft={state.draft} opsHealth={opsHealth} onPatch={state.updateDraft} />
          )}
          {state.tab === "scheduler" && (
            <SchedulerSettingsSection
              config={state.schedulerConfig}
              busy={state.busy}
              activeTab={state.schedulerTab}
              onTabChange={state.setSchedulerTab}
              onChange={state.updateScheduler}
              onError={state.setError}
            />
          )}
          {state.tab === "runtime" && (
            <RuntimeSettingsSection
              runtime={state.draft.runtime}
              opsHealth={opsHealth}
              onChange={(runtime) => state.updateDraft({ runtime })}
            />
          )}
          {state.tab === "emulator" && (
            <EmulatorSettingsSection
              paths={state.draft.paths}
              globalSettings={state.draft.global_settings}
              cores={state.draft.cores}
              regionKeys={Object.keys(state.draft.screenshot_detection?.regions ?? {})}
              hashKeys={Object.keys(state.draft.hash_list ?? {})}
              onPathsChange={(paths) => state.updateDraft({ paths })}
              onGlobalChange={(global_settings) => state.updateDraft({ global_settings })}
              onCoresChange={(cores) => state.updateDraft({ cores })}
              onOpenRecognitionSubTab={(subTab) => {
                state.setRecognitionTab(subTab);
                state.changeTab("recognition");
              }}
            />
          )}
          {state.tab === "console" && (
            <ConsoleSettingsSection
              consoleSettings={state.draft.console}
              onChange={(consoleSettings) => state.updateDraft({ console: consoleSettings })}
            />
          )}
          {state.tab === "notifications" && (
            <NotificationSettingsSection
              notifications={state.draft.notifications}
              cores={state.draft.cores}
              nodes={state.draft.nodes}
              smtpPasswordConfigured={state.response.smtp_password_configured}
              busy={state.busy}
              testing={state.testEmailBusy}
              testError={state.testEmailError}
              testNotice={state.testEmailNotice}
              onChange={(notifications) => state.updateDraft({ notifications })}
              onSendTestEmail={() => void state.sendNotificationTestEmail()}
            />
          )}
          {state.tab === "recognition" && (
            <RecognitionSettingsSection
              hashList={state.draft.hash_list}
              clickTargets={state.draft.click_targets}
              detection={state.draft.screenshot_detection}
              activeTab={state.recognitionTab}
              onTabChange={state.setRecognitionTab}
              onHashChange={(hash_list) => state.updateDraft({ hash_list })}
              onTargetsChange={(click_targets) => state.updateDraft({ click_targets })}
              onDetectionChange={(screenshot_detection) => state.updateDraft({ screenshot_detection })}
              onError={state.setError}
            />
          )}
          {state.tab === "nodes" && (
            <NodesSettingsSection
              nodes={state.draft.nodes}
              cores={state.draft.cores}
              plans={state.draft.scheduler.plans}
              onChange={(nodes) => state.updateDraft({ nodes })}
            />
          )}
          {state.tab === "proxy" && (
            <ProxySettingsSection
              proxy={state.draft.proxy}
              savedProxy={state.response.config.proxy}
              cores={state.draft.cores}
              nodes={state.draft.nodes}
              proxyReferences={state.response.proxy_references}
              activeTab={state.proxyTab}
              onTabChange={state.setProxyTab}
              onChange={(proxy) => state.updateDraft({ proxy })}
              onOpenProxyCore={onOpenProxyCore}
            />
          )}

          <div className={`settings-savebar ${state.dirty ? "is-dirty" : ""}`.trim()}>
            <div className="settings-savebar-status">
              <strong>
                <span className={`settings-savebar-dot ${state.dirty ? "dirty" : "clean"}`} aria-hidden="true" />
                {state.dirty ? "有未保存修改" : "当前配置已保存"}
              </strong>
              {state.localErrors.length > 0 ? (
                <span>需先修正校验错误</span>
              ) : state.response.restart_required ? (
                <span>部分配置需重启生效</span>
              ) : null}
            </div>
            <div className="button-row">
              <button className="secondary-button" type="button" disabled={state.busy || !state.dirty || state.localErrors.length > 0} onClick={() => void state.showCurrentDiff()}>
                <AlertTriangle size={16} />查看变更
              </button>
              <button className="primary-button" type="button" disabled={state.busy || !state.dirty || state.localErrors.length > 0} onClick={() => void state.save()}>
                <Save size={16} />{state.restoring ? "回滚中" : state.busy ? "保存中" : "保存设置"}
              </button>
            </div>
          </div>

          <ConfigBackupSection
            backups={state.backups}
            totalCount={state.backupsTotalCount}
            hasMore={state.backupsHasMore}
            loadingMore={state.backupsLoadingMore}
            backupError={state.backupError}
            busy={state.busy}
            onLoadMore={state.loadMoreBackups}
            onDiff={state.showBackupDiff}
            onRequestRestore={state.prepareRestoreBackup}
          />
        </section>
      </div>
      {state.pendingReloadDiscard && (
        <ConfirmModal
          title={SETTINGS_RELOAD_CONFIRMATION.title}
          body={SETTINGS_RELOAD_CONFIRMATION.body}
          confirmText={SETTINGS_RELOAD_CONFIRMATION.confirmText}
          onCancel={state.cancelReloadDiscard}
          onConfirm={() => void state.load({ force: true })}
        />
      )}
      {state.diffOpen && state.diffResult && (
        <SettingsDiffModal diff={state.diffResult} onClose={state.closeDiff} />
      )}
      {state.pendingRestoreBackup && (
        <ConfirmModal
          title="确认回滚配置？"
          description={`将恢复 ${formatDateTime(state.pendingRestoreBackup.created_at)} 的配置备份。${
            state.dirty ? "当前有未保存修改，回滚后本地草稿将被丢弃；服务端自动备份仅保存已提交配置。" : ""
          }`}
          body={<RestoreBackupConfirmBody backup={state.pendingRestoreBackup} diff={state.restoreDiff} />}
          confirmText="确认回滚"
          busy={state.busy}
          onCancel={state.cancelRestoreBackup}
          onConfirm={() => void state.confirmRestoreBackup()}
        />
      )}
      {state.pendingRuntimeSwitch && (
        <ModalShell className="small" onClose={state.cancelPendingRuntimeSwitch}>
          <div className="modal-header">
            <div>
              <h2>确认切换运行模式</h2>
              <p>目标 Core 存在运行中实例，当前尚未写入持久化配置。</p>
            </div>
          </div>
          <div className="modal-warning settings-runtime-switch-body">
            <p>确认后将先优雅停机受影响实例并提交独占切换任务（<code>performance_mode_switch</code>），待验证生效后再正式写入配置并广播；取消则保持现有运行模式不变。</p>
            {state.pendingRuntimeSwitchHasOtherChanges && (
              <div className="settings-memory-warning" role="note">
                <AlertTriangle size={14} aria-hidden="true" />
                <span>{RUNTIME_SWITCH_MIXED_CHANGES_NOTICE}</span>
              </div>
            )}
            <div className="settings-runtime-switch-list">
              {state.pendingRuntimeSwitch.map((item) => {
                const instanceIds = extractPendingRuntimeSwitchInstances(item.running_instances);
                const launchLabel = item.target_launch_mode
                  ? (LAUNCH_MODE_OPTIONS.find((opt) => opt.value === item.target_launch_mode)?.label ?? item.target_launch_mode)
                  : "";
                return (
                  <div className="settings-runtime-switch-item" key={item.core_id}>
                    <div className="settings-runtime-switch-head">
                      <strong className="mono">{item.core_id}</strong>
                      <span>
                        {item.target_enabled ? "启用 Vulkan 性能优化模式" : "切回原版模式"}
                        {launchLabel ? ` · 启动形态 → ${launchLabel}` : ""}
                      </span>
                    </div>
                    <span className="settings-runtime-switch-instances mono">
                      运行中实例：{instanceIds.length > 0 ? instanceIds.map((id) => `#${id}`).join(", ") : "待核对"}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
          {state.pendingSwitchError && (
            <div className="ops-inline-error ops-modal-error" role="alert">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>{state.pendingSwitchError}</span>
            </div>
          )}
          <div className="button-row confirm-actions">
            <button
              className="secondary-button"
              type="button"
              data-modal-focus
              disabled={state.pendingSwitchBusy}
              onClick={state.cancelPendingRuntimeSwitch}
            >
              取消
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={state.pendingSwitchBusy}
              onClick={() => void state.confirmPendingRuntimeSwitch()}
            >
              {state.pendingSwitchBusy ? "提交中..." : "确认停机并切换"}
            </button>
          </div>
        </ModalShell>
      )}
    </>
  );
}
