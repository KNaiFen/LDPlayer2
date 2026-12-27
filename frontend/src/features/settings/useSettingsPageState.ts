import { useEffect, useRef, useState } from "react";
import {
  AUTH_EXPIRED_EVENT,
  diffConfigBackup,
  diffSettingsConfig,
  fetchConfigBackups,
  fetchSettingsConfig,
  restoreConfigBackup,
  saveSettingsConfig,
  sendTestNotificationEmail,
} from "../../api";
import type {
  AppSettingsConfig,
  ConfigBackup,
  ConfigBackupsResponse,
  ConfigDiffResponse,
  PendingRuntimeSwitchItem,
  SchedulerConfig,
  SettingsConfigResponse,
} from "../../types";
import { formatDateTime } from "../../utils";
import { createOpsJobs } from "../ops/api";
import { buildPerformanceModeSwitchPayload, formatOpsQueueError } from "../ops/logic";
import { clearStoredAuthTokenAndNotify } from "../shared/auth";
import {
  clonePlain,
  enrichPendingRuntimeSwitchWithDraft,
  extractErrorMessage,
  hasNonPerformanceSwitchChanges,
  isSettingsDraftDirty,
  parsePendingRuntimeSwitch,
  parseRuntimeSwitchJobs,
  partitionPendingRuntimeSwitch,
  rebaseSettingsDraftAfterSave,
  RUNTIME_SWITCH_MIXED_CHANGES_NOTICE,
  schedulerConfigFromDraft,
  settingsDraftFromResponse,
  stripTransientSettings,
  validateSettingsDraftDetailed,
} from "./logic";
import {
  SETTINGS_TABS,
  type ProxySettingsTab,
  type RecognitionSettingsTab,
  type SchedulerSettingsTab,
  type SettingsTab,
} from "./constants";

export function useSettingsPageState({
  onChanged,
  onDirtyChange,
  requestedTab,
  onConsumeRequestedTab,
}: {
  onChanged: () => void;
  onDirtyChange: (dirty: boolean) => void;
  requestedTab?: { tab: SettingsTab; proxyTab?: ProxySettingsTab; coreId?: string; nonce: number } | null;
  onConsumeRequestedTab?: () => void;
}) {
  const [response, setResponse] = useState<SettingsConfigResponse | null>(null);
  const [draft, setDraft] = useState<AppSettingsConfig | null>(null);
  const [tab, setTab] = useState<SettingsTab>(() => requestedTab?.tab ?? "runtime");
  const [schedulerTab, setSchedulerTab] = useState<SchedulerSettingsTab>("modes");
  const [recognitionTab, setRecognitionTab] = useState<RecognitionSettingsTab>("rules");
  const [proxyTab, setProxyTab] = useState<ProxySettingsTab>(() => requestedTab?.proxyTab ?? "egresses");
  const [proxySelectedCoreId, setProxySelectedCoreId] = useState<string>(() => requestedTab?.coreId ?? "");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const restoringRef = useRef(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pendingReloadDiscard, setPendingReloadDiscard] = useState(false);
  const [backupPage, setBackupPage] = useState<ConfigBackupsResponse | null>(null);
  const [backupsLoading, setBackupsLoading] = useState(true);
  const [backupsLoadingMore, setBackupsLoadingMore] = useState(false);
  const backupRequestRef = useRef<AbortController | null>(null);
  const [backupError, setBackupError] = useState("");
  const [diffResult, setDiffResult] = useState<ConfigDiffResponse | null>(null);
  const [diffOpen, setDiffOpen] = useState(false);
  const [pendingRestoreBackup, setPendingRestoreBackup] = useState<ConfigBackup | null>(null);
  const [restoreDiff, setRestoreDiff] = useState<ConfigDiffResponse | null>(null);
  const [restoreError, setRestoreError] = useState("");
  const [testEmailBusy, setTestEmailBusy] = useState(false);
  const [testEmailError, setTestEmailError] = useState("");
  const [testEmailNotice, setTestEmailNotice] = useState("");
  const [pendingRuntimeSwitch, setPendingRuntimeSwitch] = useState<PendingRuntimeSwitchItem[] | null>(null);
  const [pendingRuntimeSwitchHasOtherChanges, setPendingRuntimeSwitchHasOtherChanges] = useState(false);
  const [pendingSwitchBusy, setPendingSwitchBusy] = useState(false);
  const [pendingSwitchError, setPendingSwitchError] = useState("");
  const [runtimeSwitchJobIds, setRuntimeSwitchJobIds] = useState<string[]>([]);
  const [queuedRuntimeSwitchCores, setQueuedRuntimeSwitchCores] = useState<Record<string, string[]>>({});
  const onConsumeRequestedTabRef = useRef(onConsumeRequestedTab);
  onConsumeRequestedTabRef.current = onConsumeRequestedTab;

  async function loadConfigBackups(cursor?: string): Promise<boolean> {
    if (cursor && backupRequestRef.current) return false;
    backupRequestRef.current?.abort();
    const controller = new AbortController();
    backupRequestRef.current = controller;
    if (cursor) {
      setBackupsLoadingMore(true);
    } else {
      setBackupsLoading(true);
    }
    try {
      const backupData = await fetchConfigBackups({ cursor }, controller.signal);
      if (backupRequestRef.current !== controller) return false;
      setBackupPage((current) => cursor && current
        ? { ...backupData, backups: [...current.backups, ...backupData.backups] }
        : backupData);
      setBackupError("");
      return true;
    } catch (err) {
      if (backupRequestRef.current === controller) {
        setBackupError(`${cursor ? "加载更多备份失败" : "备份列表刷新失败"}：${err instanceof Error ? err.message : "接口请求失败"}`);
      }
      return false;
    } finally {
      if (backupRequestRef.current === controller) {
        backupRequestRef.current = null;
        setBackupsLoading(false);
        setBackupsLoadingMore(false);
      }
    }
  }

  function loadMoreBackups() {
    if (backupPage?.has_more && backupPage.next_cursor) void loadConfigBackups(backupPage.next_cursor);
  }

  async function load(options: { force?: boolean } = {}) {
    if (!options.force && isSettingsDraftDirty(draft, response)) {
      setPendingReloadDiscard(true);
      return;
    }
    if (options.force) {
      setPendingReloadDiscard(false);
    }
    void loadConfigBackups();
    try {
      setLoading(true);
      const next = await fetchSettingsConfig();
      setResponse(next);
      setDraft(settingsDraftFromResponse(next.config));
      setError("");
      setNotice("");
      setTestEmailError("");
      setTestEmailNotice("");
      setQueuedRuntimeSwitchCores({});
      setRuntimeSwitchJobIds([]);
      setPendingReloadDiscard(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载设置失败");
    } finally {
      setLoading(false);
    }
  }

  async function save() {
    if (!draft) {
      return;
    }
    const submittedDraft = clonePlain(draft);
    const localErrorItems = validateSettingsDraftDetailed(
      draft,
      response?.available_priorities ?? ["quick", "normal"],
      { savedProxy: response?.config.proxy, proxyReferences: response?.proxy_references },
    );
    if (localErrorItems.length > 0) {
      setError(localErrorItems[0].message);
      return;
    }
    try {
      setBusy(true);
      setError("");
      setNotice("");
      const saved = await saveSettingsConfig(stripTransientSettings(draft));
      const pendingSwitch = parsePendingRuntimeSwitch(saved);
      if (pendingSwitch && pendingSwitch.length > 0) {
        const enrichedSwitch = enrichPendingRuntimeSwitchWithDraft(
          pendingSwitch,
          submittedDraft,
          response?.config ?? null,
        );
        const { pending, alreadyQueued } = partitionPendingRuntimeSwitch(enrichedSwitch, queuedRuntimeSwitchCores);
        if (pending.length === 0 && alreadyQueued.length > 0) {
          const queuedIds = Array.from(
            new Set(alreadyQueued.flatMap((item) => queuedRuntimeSwitchCores[item.core_id] ?? [])),
          );
          setNotice(
            `目标 Core（${alreadyQueued.map((item) => item.core_id).join("、")}）切换任务已排队等待生效（${queuedIds.join("、")}），请勿重复提交。`,
          );
          return;
        }
        setPendingRuntimeSwitchHasOtherChanges(
          hasNonPerformanceSwitchChanges(submittedDraft, response?.config ?? null, enrichedSwitch),
        );
        setPendingSwitchError("");
        setPendingRuntimeSwitch(pending);
        return;
      }
      const queuedSwitchJobs = parseRuntimeSwitchJobs(saved);
      if (queuedSwitchJobs && queuedSwitchJobs.length > 0) {
        const hasOtherChanges = hasNonPerformanceSwitchChanges(
          submittedDraft,
          response?.config ?? null,
        );
        setRuntimeSwitchJobIds(queuedSwitchJobs);
        setNotice(
          `性能模式切换任务已异步排队（共 ${queuedSwitchJobs.length} 项：${queuedSwitchJobs.join("、")}），可前往任务队列查看进度。${
            hasOtherChanges ? RUNTIME_SWITCH_MIXED_CHANGES_NOTICE : ""
          }`,
        );
        return;
      }
      const savedResponse = saved as SettingsConfigResponse;
      setResponse(savedResponse);
      const savedDraft = settingsDraftFromResponse(savedResponse.config);
      setDraft((current) => rebaseSettingsDraftAfterSave(savedDraft, submittedDraft, current ?? submittedDraft));
      setQueuedRuntimeSwitchCores({});
      setRuntimeSwitchJobIds([]);
      setTestEmailError("");
      setTestEmailNotice("");
      if (savedResponse.auth_session_invalidated) {
        clearStoredAuthTokenAndNotify();
        window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
        return;
      }
      const backupsOk = await loadConfigBackups();
      const hints = [
        savedResponse.replan_required ? "调度已重新规划" : "",
        savedResponse.restart_required ? "部分控制台配置需要重启后完全生效" : "",
        backupsOk ? "" : "备份列表刷新失败",
      ].filter(Boolean);
      setNotice(hints.length > 0 ? `保存成功，${hints.join("，")}。` : "保存成功。");
      onChanged();
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function showCurrentDiff() {
    if (!draft) {
      return;
    }
    try {
      setBusy(true);
      setError("");
      const result = await diffSettingsConfig(stripTransientSettings(draft));
      setDiffResult(result);
      setDiffOpen(true);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function showBackupDiff(backup: ConfigBackup) {
    try {
      setBusy(true);
      setError("");
      const result = await diffConfigBackup(backup.id);
      setDiffResult(result);
      setDiffOpen(true);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function prepareRestoreBackup(backup: ConfigBackup) {
    try {
      setBusy(true);
      setError("");
      setRestoreError("");
      const result = await diffConfigBackup(backup.id);
      setRestoreDiff(result);
      setPendingRestoreBackup(backup);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function restoreBackup(backup: ConfigBackup): Promise<boolean> {
    if (restoringRef.current) return false;
    restoringRef.current = true;
    setRestoring(true);
    try {
      setBusy(true);
      setError("");
      setRestoreError("");
      const saved = await restoreConfigBackup(backup.id);
      setResponse(saved);
      setDraft(settingsDraftFromResponse(saved.config));
      setQueuedRuntimeSwitchCores({});
      setRuntimeSwitchJobIds([]);
      setTestEmailError("");
      setTestEmailNotice("");
      if (saved.auth_session_invalidated) {
        clearStoredAuthTokenAndNotify();
        window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
        return true;
      }
      const backupsOk = await loadConfigBackups();
      setNotice(`已恢复配置备份 ${formatDateTime(backup.created_at)}。${backupsOk ? "" : "备份列表刷新失败。"}`);
      onChanged();
      return true;
    } catch (err) {
      const message = extractErrorMessage(err);
      setRestoreError(message);
      setError(message);
      return false;
    } finally {
      restoringRef.current = false;
      setRestoring(false);
      setBusy(false);
    }
  }

  async function confirmRestoreBackup() {
    if (!pendingRestoreBackup) {
      return;
    }
    const restored = await restoreBackup(pendingRestoreBackup);
    if (restored) {
      setPendingRestoreBackup(null);
      setRestoreDiff(null);
      setRestoreError("");
    }
  }

  useEffect(() => {
    void load({ force: true });
    return () => {
      backupRequestRef.current?.abort();
      backupRequestRef.current = null;
    };
  }, []);

  const dirty = isSettingsDraftDirty(draft, response);

  useEffect(() => {
    if (!requestedTab?.tab) return;
    setTab(requestedTab.tab);
    if (requestedTab.proxyTab) {
      setProxyTab(requestedTab.proxyTab);
    }
    if (requestedTab.coreId) {
      setProxySelectedCoreId(requestedTab.coreId);
    }
    window.scrollTo({ top: 0, left: 0 });
    onConsumeRequestedTabRef.current?.();
  }, [requestedTab?.nonce, requestedTab?.tab, requestedTab?.proxyTab, requestedTab?.coreId]);

  useEffect(() => {
    onDirtyChange(dirty);
  }, [dirty, onDirtyChange]);

  const schedulerConfig = draft && response ? schedulerConfigFromDraft(draft, response) : null;
  const localErrorItems = draft && response
    ? validateSettingsDraftDetailed(draft, response.available_priorities, {
      savedProxy: response.config.proxy,
      proxyReferences: response.proxy_references,
    })
    : [];
  const localErrors = localErrorItems.map((item) => item.message);
  const activeMeta = SETTINGS_TABS.find((item) => item.id === tab) ?? SETTINGS_TABS[0];

  function updateDraft(patch: Partial<AppSettingsConfig>) {
    if (restoringRef.current) return;
    setDraft((current) => current ? { ...current, ...patch } : current);
    if ("cores" in patch) {
      setQueuedRuntimeSwitchCores({});
    }
    setError("");
    setNotice("");
    setTestEmailError("");
    setTestEmailNotice("");
  }

  function updateScheduler(nextScheduler: Pick<SchedulerConfig, "modes" | "plans">) {
    if (draft) updateDraft({
      scheduler: { ...draft.scheduler, ...nextScheduler, schema_version: draft.scheduler.schema_version ?? 2 },
    });
  }

  async function sendNotificationTestEmail() {
    if (!draft) {
      return;
    }
    try {
      setTestEmailBusy(true);
      setTestEmailError("");
      setTestEmailNotice("");
      await sendTestNotificationEmail({
        email: draft.notifications.email,
        recipients: draft.notifications.defaults.recipients,
      });
      setTestEmailNotice("测试邮件已发送。");
    } catch (err) {
      setTestEmailError(extractErrorMessage(err));
    } finally {
      setTestEmailBusy(false);
    }
  }

  function changeTab(nextTab: SettingsTab) {
    setTab(nextTab);
    window.scrollTo({ top: 0, left: 0 });
  }

  function cancelRestoreBackup() {
    if (!busy) {
      setPendingRestoreBackup(null);
      setRestoreDiff(null);
      setRestoreError("");
    }
  }

  function cancelPendingRuntimeSwitch() {
    if (!pendingSwitchBusy) {
      if (runtimeSwitchJobIds.length > 0 && !notice) {
        setNotice(`已提交部分性能模式切换任务（${runtimeSwitchJobIds.join("、")}），等待生效后再继续保存。`);
      }
      setPendingRuntimeSwitch(null);
      setPendingRuntimeSwitchHasOtherChanges(false);
      setPendingSwitchError("");
    }
  }

  async function confirmPendingRuntimeSwitch() {
    if (!pendingRuntimeSwitch || pendingSwitchBusy) return;
    const hadOtherChanges = pendingRuntimeSwitchHasOtherChanges;
    const itemsToDispatch = [...pendingRuntimeSwitch];
    setPendingSwitchBusy(true);
    setPendingSwitchError("");
    let accumulatedIds = [...runtimeSwitchJobIds];
    const newlyCreatedIds: string[] = [];
    try {
      for (const item of itemsToDispatch) {
        const created = await createOpsJobs(buildPerformanceModeSwitchPayload(item));
        const itemJobIds = created.jobs.map((job) => job.id);
        newlyCreatedIds.push(...itemJobIds);
        accumulatedIds = Array.from(new Set([...accumulatedIds, ...itemJobIds]));
        setRuntimeSwitchJobIds(accumulatedIds);
        setQueuedRuntimeSwitchCores((prev) => ({
          ...prev,
          [item.core_id]: Array.from(new Set([...(prev[item.core_id] ?? []), ...itemJobIds])),
        }));
        setPendingRuntimeSwitch((prev) => {
          if (!prev) return null;
          const remaining = prev.filter((entry) => entry.core_id !== item.core_id);
          return remaining.length > 0 ? remaining : null;
        });
      }
      setPendingRuntimeSwitch(null);
      setPendingRuntimeSwitchHasOtherChanges(false);
      setNotice(
        `已提交性能模式切换任务（${accumulatedIds.join("、")}），验证生效后将自动持久化并广播配置。${
          hadOtherChanges ? RUNTIME_SWITCH_MIXED_CHANGES_NOTICE : ""
        }`,
      );
      onChanged();
    } catch (err) {
      const partial = newlyCreatedIds.length > 0
        ? `（本次已排队并移出重试：${newlyCreatedIds.join("、")}，请勿重复提交）`
        : "";
      setPendingSwitchError(`${formatOpsQueueError(err, "create")}${partial}`);
    } finally {
      setPendingSwitchBusy(false);
    }
  }

  return {
    response,
    draft,
    tab,
    schedulerTab,
    recognitionTab,
    proxyTab,
    proxySelectedCoreId,
    loading,
    busy,
    restoring,
    error,
    notice,
    pendingReloadDiscard,
    backups: backupPage?.backups ?? [],
    backupsTotalCount: backupPage?.total_count ?? 0,
    backupsHasMore: backupPage?.has_more ?? false,
    backupsLoading,
    backupsLoadingMore,
    backupError,
    diffResult,
    diffOpen,
    pendingRestoreBackup,
    restoreDiff,
    restoreError,
    testEmailBusy,
    testEmailError,
    testEmailNotice,
    pendingRuntimeSwitch,
    pendingRuntimeSwitchHasOtherChanges,
    pendingSwitchBusy,
    pendingSwitchError,
    runtimeSwitchJobIds,
    queuedRuntimeSwitchCores,
    dirty,
    schedulerConfig,
    localErrors,
    localErrorItems,
    activeMeta,
    setSchedulerTab,
    setRecognitionTab,
    setProxyTab,
    setProxySelectedCoreId,
    setError,
    load,
    retryBackups: () => {
      void loadConfigBackups();
    },
    loadMoreBackups,
    save,
    showCurrentDiff,
    showBackupDiff,
    prepareRestoreBackup,
    confirmRestoreBackup,
    sendNotificationTestEmail,
    changeTab,
    updateDraft,
    updateScheduler,
    closeDiff: () => setDiffOpen(false),
    cancelReloadDiscard: () => setPendingReloadDiscard(false),
    cancelRestoreBackup,
    cancelPendingRuntimeSwitch,
    confirmPendingRuntimeSwitch,
  };
}
