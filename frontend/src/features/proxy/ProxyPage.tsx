import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Download,
  RefreshCw,
  RotateCw,
  Settings,
  ShieldAlert,
  ShieldCheck,
  ShieldOff,
} from "lucide-react";
import {
  cancelProxyBindingJob,
  disableProxyEgress,
  exportProxyReceiverConfig,
  fetchProxyBindingJob,
  fetchProxyCoreDetail,
  fetchProxyOverview,
  recoverProxyBindingJob,
  releaseProxyEgress,
  restartProxyGateway,
  revokeProxyReceiverSource,
  triggerProxyDdnsSync,
  triggerProxyProbe,
} from "../../api";
import type {
  NodeInfo,
  ProxyBindingJob,
  ProxyCoreDetailResponse,
  ProxyCoreOverview,
  ProxyDisableEgressPayload,
  ProxyEgressStatus,
  ProxyReceiverOverview,
  ProxyReleaseEgressPayload,
} from "../../types";
import { formatDuration } from "../../utils";
import { ConfirmModal } from "../shared/ui";
import {
  applyRevokeResultToDetail,
  applyRevokeResultToReceivers,
  buildRestartPayload,
  canPerformProxyWriteActions,
  collectRuntimeIssues,
  createRestartModalSnapshot,
  createRevokeSourceSnapshot,
  evaluateProbeRoundStatus,
  extractProxyErrorMessage,
  formatBindingErrorMessage,
  formatEgressAddress,
  formatEgressTrafficSummary,
  formatProxyClockFromUnix,
  formatProxyDurationLeft,
  formatProxyEgressHealthKpi,
  formatProxyErrorStage,
  formatProxyIsoTime,
  formatProxyLatency,
  formatProxyRate,
  formatProxyUnixTime,
  formatProxyWindowSampleCount,
  formatReceiverTransportLabel,
  formatReceiverTransportTag,
  formatReceiverWanAddress,
  formatRestartFieldLabel,
  formatRevokeErrorMessage,
  formatRevokeSuccessNotice,
  formatRouteUpdateNotice,
  getReceiverRevokeCapability,
  isBindingJobActive,
  isRestartSnapshotStale,
  maskIpsInText,
  maskProxyEndpoint,
  maskProxyHost,
  maskProxyIp,
  PROXY_WINDOW_KEYS,
  proxyAllocationStrategyLabel,
  proxyDdnsStateMeta,
  proxyGatewayStateMeta,
  proxySnapshotGatewayLabel,
  resolveEgressHealthMeta,
  resolveProbeExpectedInstanceId,
  resolveReceiverRows,
  resolveReceiverTransport,
  sortedSourceEntries,
  validateRevokeSourceId,
  type ProxyReceiverDisplayRow,
  type ProxyRestartModalSnapshot,
  type ProxyRevokeModalSnapshot,
} from "./logic";
import { BindingSyncModal, RouteAllocationModal } from "./ProxyBindingModals";
import { ProxyBindingsSection } from "./ProxyBindingsSection";
import { ProxyLineMetricsSection } from "./ProxyLineMetricsSection";
import { ProxyNodesSection } from "./ProxyNodesSection";
import {
  DisableEgressModal,
  ExportReceiverConfirmModal,
  ReleaseEgressModal,
  RestartGatewayConfirmModal,
  RevokeSourceConfirmModal,
} from "./ProxyModals";

type EgressActionModalTarget = {
  coreId: string;
  egress: ProxyEgressStatus;
};

export type ProxySubTab = "overview" | "nodes" | "metrics" | "ddns";

export const PROXY_SUBTABS: Array<{ id: ProxySubTab; label: string }> = [
  { id: "overview", label: "出口与总览" },
  { id: "nodes", label: "节点分配与绑定" },
  { id: "metrics", label: "线路质量统计" },
  { id: "ddns", label: "DDNS 与 Receiver" },
];

export type OpenProxySettingsTarget = {
  coreId?: string;
  tab?: "emulator" | "proxy";
  proxyTab?: "egresses" | "receivers" | "cores";
};

export function ProxyPage({
  privacyMode,
  syncKey,
  requestedCore,
  nodes = [],
  onOpenNode,
  onNodesChanged,
  onOpenProxySettings,
  onConsumeRequestedCore,
}: {
  privacyMode: boolean;
  syncKey: number;
  requestedCore?: { coreId: string; nonce: number } | null;
  nodes?: NodeInfo[];
  onOpenNode?: (node: NodeInfo) => void;
  onNodesChanged?: () => void;
  onOpenProxySettings: (target?: OpenProxySettingsTarget) => void;
  onConsumeRequestedCore?: () => void;
}) {
  const [cores, setCores] = useState<ProxyCoreOverview[]>([]);
  const [receivers, setReceivers] = useState<ProxyReceiverOverview[]>([]);
  const [selectedCoreId, setSelectedCoreId] = useState<string>("");
  const [subTab, setSubTab] = useState<ProxySubTab>("overview");
  const [detail, setDetail] = useState<ProxyCoreDetailResponse | null>(null);
  const [bindingJob, setBindingJob] = useState<ProxyBindingJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [actionNotice, setActionNotice] = useState("");
  const [busyAction, setBusyAction] = useState<"" | "probe" | "ddns" | "restart" | "disable" | "release" | "export" | "revoke" | "binding_recover" | "binding_cancel">("");
  const [probeWaiting, setProbeWaiting] = useState(false);
  const [restartSnapshot, setRestartSnapshot] = useState<ProxyRestartModalSnapshot | null>(null);
  const [disableTarget, setDisableTarget] = useState<EgressActionModalTarget | null>(null);
  const [disableModalError, setDisableModalError] = useState("");
  const [releaseTarget, setReleaseTarget] = useState<EgressActionModalTarget | null>(null);
  const [releaseModalError, setReleaseModalError] = useState("");
  const [exportTarget, setExportTarget] = useState<ProxyReceiverDisplayRow | null>(null);
  const [exportModalError, setExportModalError] = useState("");
  const [revokeSnapshot, setRevokeSnapshot] = useState<ProxyRevokeModalSnapshot | null>(null);
  const [revokeModalError, setRevokeModalError] = useState("");
  const [bindingSyncModalOpen, setBindingSyncModalOpen] = useState(false);
  const [routeAllocationModalOpen, setRouteAllocationModalOpen] = useState(false);
  const [bindingCancelConfirmOpen, setBindingCancelConfirmOpen] = useState(false);
  const [manualRevokeInputs, setManualRevokeInputs] = useState<Record<string, string>>({});
  const [manualRevokeErrors, setManualRevokeErrors] = useState<Record<string, string>>({});

  const selectedCoreIdRef = useRef(selectedCoreId);
  selectedCoreIdRef.current = selectedCoreId;
  const loadRequestIdRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);
  const inFlightLoadRef = useRef<{ coreId: string } | null>(null);
  const lastSelfRefreshAtRef = useRef(0);
  const prevSyncKeyRef = useRef(syncKey);
  const actionRequestIdRef = useRef(0);
  const bindingPollRequestIdRef = useRef(0);
  const followUpTimerRef = useRef<number | null>(null);
  const probePollTimerRef = useRef<number | null>(null);
  const probePollSessionRef = useRef(0);
  const revokeInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const hasLoadedRef = useRef(false);
  const handledRequestedCoreNonceRef = useRef<number | null>(null);
  const onConsumeRequestedCoreRef = useRef(onConsumeRequestedCore);
  onConsumeRequestedCoreRef.current = onConsumeRequestedCore;
  const prevBindingJobRef = useRef<ProxyBindingJob | null>(null);

  const clearFollowUpTimer = useCallback(() => {
    if (followUpTimerRef.current !== null) {
      window.clearTimeout(followUpTimerRef.current);
      followUpTimerRef.current = null;
    }
  }, []);

  const clearProbePolling = useCallback(() => {
    probePollSessionRef.current += 1;
    if (probePollTimerRef.current !== null) {
      window.clearTimeout(probePollTimerRef.current);
      probePollTimerRef.current = null;
    }
    setProbeWaiting(false);
  }, []);

  const closeAllModals = useCallback(() => {
    setRestartSnapshot(null);
    setDisableTarget(null);
    setDisableModalError("");
    setReleaseTarget(null);
    setReleaseModalError("");
    setExportTarget(null);
    setExportModalError("");
    setRevokeSnapshot(null);
    setRevokeModalError("");
    setBindingSyncModalOpen(false);
    setRouteAllocationModalOpen(false);
    setBindingCancelConfirmOpen(false);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadAbortRef.current?.abort();
      clearFollowUpTimer();
      clearProbePolling();
    };
  }, [clearFollowUpTimer, clearProbePolling]);

  const loadProxyState = useCallback(async (preferredCoreId?: string, options: { silent?: boolean } = {}) => {
    const requestedTargetCoreId = preferredCoreId ?? selectedCoreIdRef.current;
    if (options.silent && inFlightLoadRef.current && inFlightLoadRef.current.coreId === requestedTargetCoreId) {
      return;
    }
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    inFlightLoadRef.current = { coreId: requestedTargetCoreId };
    const requestId = ++loadRequestIdRef.current;
    if (!options.silent) {
      if (!hasLoadedRef.current) setLoading(true);
      setDetailLoading(true);
    }
    try {
      const overview = await fetchProxyOverview(controller.signal);
      if (controller.signal.aborted || !mountedRef.current || requestId !== loadRequestIdRef.current) return;
      setCores(overview.cores);
      setReceivers(overview.receivers ?? []);
      const prevCoreId = selectedCoreIdRef.current;
      const nextCoreId = pickCoreId(overview.cores, preferredCoreId ?? prevCoreId);
      inFlightLoadRef.current = { coreId: nextCoreId };
      if (nextCoreId !== prevCoreId) {
        if (prevCoreId) {
          clearFollowUpTimer();
          clearProbePolling();
          closeAllModals();
          actionRequestIdRef.current += 1;
          bindingPollRequestIdRef.current += 1;
          lastSelfRefreshAtRef.current = 0;
          setBusyAction("");
          setDetail(null);
          setBindingJob(null);
          prevBindingJobRef.current = null;
          setActionError("");
          setActionNotice("");
        }
        selectedCoreIdRef.current = nextCoreId;
        setSelectedCoreId(nextCoreId);
      }
      if (!nextCoreId) {
        setDetail(null);
        setBindingJob(null);
        prevBindingJobRef.current = null;
        hasLoadedRef.current = true;
        setError("");
        return;
      }
      const [detailResult, jobResult] = await Promise.allSettled([
        fetchProxyCoreDetail(nextCoreId, controller.signal),
        fetchProxyBindingJob(nextCoreId, controller.signal),
      ]);
      if (controller.signal.aborted || !mountedRef.current || requestId !== loadRequestIdRef.current) return;
      if (selectedCoreIdRef.current !== nextCoreId) return;
      if (detailResult.status === "rejected") throw detailResult.reason;
      const nextDetail = detailResult.value;
      setDetail(nextDetail);
      const nextJob = jobResult.status === "fulfilled"
        ? jobResult.value.job
        : (nextDetail.binding_summary?.active_job ?? null);
      prevBindingJobRef.current = nextJob;
      setBindingJob(nextJob);
      hasLoadedRef.current = true;
      setError("");
    } catch (err) {
      if (controller.signal.aborted || !mountedRef.current || requestId !== loadRequestIdRef.current) return;
      setError(extractProxyErrorMessage(err));
    } finally {
      if (requestId === loadRequestIdRef.current) {
        inFlightLoadRef.current = null;
      }
      if (!controller.signal.aborted && mountedRef.current && requestId === loadRequestIdRef.current) {
        setLoading(false);
        setDetailLoading(false);
      }
    }
  }, [clearFollowUpTimer, clearProbePolling, closeAllModals]);

  useEffect(() => {
    const syncKeyChanged = syncKey !== prevSyncKeyRef.current;
    prevSyncKeyRef.current = syncKey;
    const preferredCoreId = requestedCore && requestedCore.nonce !== handledRequestedCoreNonceRef.current
      ? requestedCore.coreId
      : undefined;
    if (requestedCore && requestedCore.nonce !== handledRequestedCoreNonceRef.current) {
      handledRequestedCoreNonceRef.current = requestedCore.nonce;
      onConsumeRequestedCoreRef.current?.();
    }
    if (!preferredCoreId && hasLoadedRef.current && !syncKeyChanged) {
      return;
    }
    if (preferredCoreId && preferredCoreId !== selectedCoreIdRef.current) {
      clearFollowUpTimer();
      clearProbePolling();
      closeAllModals();
      actionRequestIdRef.current += 1;
      bindingPollRequestIdRef.current += 1;
      lastSelfRefreshAtRef.current = 0;
      selectedCoreIdRef.current = preferredCoreId;
      setSelectedCoreId(preferredCoreId);
      setDetail(null);
      setBindingJob(null);
      prevBindingJobRef.current = null;
      setBusyAction("");
      setError("");
      setActionError("");
      setActionNotice("");
    } else if (!preferredCoreId && hasLoadedRef.current && Date.now() - lastSelfRefreshAtRef.current < 1500) {
      return;
    }
    void loadProxyState(preferredCoreId, { silent: hasLoadedRef.current && !preferredCoreId });
  }, [clearFollowUpTimer, clearProbePolling, closeAllModals, loadProxyState, requestedCore?.coreId, requestedCore?.nonce, syncKey]);

  function scheduleFollowUpRefresh(coreId: string) {
    clearFollowUpTimer();
    followUpTimerRef.current = window.setTimeout(() => {
      followUpTimerRef.current = null;
      if (!mountedRef.current || selectedCoreIdRef.current !== coreId) return;
      void loadProxyState(coreId, { silent: true });
    }, 1500);
  }

  function selectCore(coreId: string) {
    if (coreId === selectedCoreId) return;
    clearFollowUpTimer();
    clearProbePolling();
    closeAllModals();
    actionRequestIdRef.current += 1;
    bindingPollRequestIdRef.current += 1;
    lastSelfRefreshAtRef.current = 0;
    selectedCoreIdRef.current = coreId;
    setSelectedCoreId(coreId);
    setDetail(null);
    setBindingJob(null);
    prevBindingJobRef.current = null;
    setBusyAction("");
    setError("");
    setActionError("");
    setActionNotice("");
    void loadProxyState(coreId);
  }

  const matchedDetail = detail && detail.core_id === selectedCoreId ? detail : null;
  const matchedBindingJob = bindingJob && bindingJob.core_id === selectedCoreId ? bindingJob : null;
  const shouldPollBindingJob = Boolean(
    selectedCoreId && isBindingJobActive(matchedBindingJob),
  );

  useEffect(() => {
    if (!shouldPollBindingJob || !selectedCoreId) return undefined;
    const coreId = selectedCoreId;
    let cancelled = false;
    let timer: number | null = null;

    const scheduleNext = () => {
      if (cancelled || !mountedRef.current || selectedCoreIdRef.current !== coreId) return;
      timer = window.setTimeout(() => {
        timer = null;
        void pollJob();
      }, 2000);
    };

    const pollJob = async () => {
      const pollId = ++bindingPollRequestIdRef.current;
      try {
        const res = await fetchProxyBindingJob(coreId);
        if (cancelled || !mountedRef.current || selectedCoreIdRef.current !== coreId || pollId !== bindingPollRequestIdRef.current) {
          return;
        }
        const prev = prevBindingJobRef.current;
        const next = res.job;
        prevBindingJobRef.current = next;
        setBindingJob(next);
        const transitionedToTerminal = Boolean(
          prev && prev.core_id === coreId && isBindingJobActive(prev) && (!next || !isBindingJobActive(next)),
        );
        const progressAdvanced = Boolean(
          prev && next && prev.job_id === next.job_id && next.results.length !== prev.results.length,
        );
        if (transitionedToTerminal || progressAdvanced) {
          lastSelfRefreshAtRef.current = Date.now();
          void loadProxyState(coreId, { silent: true });
          onNodesChanged?.();
        }
      } catch {
        // Transient poll errors do not interrupt live progress modal; main refresh handles persistent outages.
      } finally {
        if (!cancelled && mountedRef.current && selectedCoreIdRef.current === coreId) {
          scheduleNext();
        }
      }
    };

    scheduleNext();
    return () => {
      cancelled = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [loadProxyState, onNodesChanged, selectedCoreId, shouldPollBindingJob]);

  async function runBindingRecover() {
    if (!matchedDetail || busyAction) return;
    const targetCoreId = matchedDetail.core_id;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("binding_recover");
      setActionError("");
      setActionNotice("");
      const res = await recoverProxyBindingJob(targetCoreId);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      prevBindingJobRef.current = res.job;
      setBindingJob(res.job);
      setActionNotice(res.recovered ? "已完成维护恢复并解除调度锁定。" : "当前无挂起恢复项，调度锁定已解除。");
      lastSelfRefreshAtRef.current = Date.now();
      await loadProxyState(targetCoreId, { silent: true });
      onNodesChanged?.();
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function confirmBindingCancel() {
    if (!matchedDetail || busyAction) return;
    const targetCoreId = matchedDetail.core_id;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("binding_cancel");
      setActionError("");
      setActionNotice("");
      const res = await cancelProxyBindingJob(targetCoreId);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setBindingCancelConfirmOpen(false);
      prevBindingJobRef.current = res.job;
      setBindingJob(res.job);
      setActionNotice(
        res.job?.state === "recovery_required"
          ? "已请求中止维护，当前需执行恢复以确认实例退出及脚本还原。"
          : "已取消端口绑定维护任务。",
      );
      lastSelfRefreshAtRef.current = Date.now();
      await loadProxyState(targetCoreId, { silent: true });
      onNodesChanged?.();
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setBindingCancelConfirmOpen(false);
      setActionError(formatBindingErrorMessage(err, privacyMode));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function runProbe() {
    if (!matchedDetail || busyAction || probeWaiting) return;
    const targetCoreId = matchedDetail.core_id;
    const fallbackInstanceId = matchedDetail.runtime?.instance_id ?? null;
    const actionId = ++actionRequestIdRef.current;
    clearProbePolling();
    try {
      setBusyAction("probe");
      setActionError("");
      setActionNotice("");
      const res = await triggerProxyProbe(targetCoreId);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;

      if (res.reason === "no_monitored_egresses" && (res.probe_round === null || res.probe_round === undefined)) {
        setActionNotice("当前 Core 暂无已启用监控的出口，未触发探测");
        await loadProxyState(targetCoreId, { silent: true });
        return;
      }

      if (typeof res.probe_round === "number") {
        const expectedInstanceId = resolveProbeExpectedInstanceId(res.instance_id, fallbackInstanceId);
        if (!expectedInstanceId) {
          setActionNotice("已提交立即探测，当前无法校验网关实例，请稍后关注状态刷新");
          await loadProxyState(targetCoreId, { silent: true });
          return;
        }
        const targetRound = res.probe_round;
        const pollSession = ++probePollSessionRef.current;
        setProbeWaiting(true);
        setActionNotice("已受理立即探测，正在等待本轮探测结果...");

        const deadline = Date.now() + 15000;
        const pollRound = async () => {
          if (
            !mountedRef.current
            || selectedCoreIdRef.current !== targetCoreId
            || probePollSessionRef.current !== pollSession
          ) {
            return;
          }
          try {
            const latestDetail = await fetchProxyCoreDetail(targetCoreId);
            if (
              !mountedRef.current
              || selectedCoreIdRef.current !== targetCoreId
              || probePollSessionRef.current !== pollSession
            ) {
              return;
            }
            const roundStatus = evaluateProbeRoundStatus(latestDetail.runtime, targetRound, expectedInstanceId);
            if (roundStatus === "completed" || roundStatus === "restarted") {
              setDetail(latestDetail);
              setProbeWaiting(false);
              probePollTimerRef.current = null;
              setActionNotice(
                roundStatus === "restarted"
                  ? "探测期间代理网关已重启，已刷新最新状态"
                  : "探测完成，结果已更新",
              );
              void loadProxyState(targetCoreId, { silent: true });
              return;
            }
          } catch {
            // Ignore transient poll errors until deadline.
          }
          if (
            !mountedRef.current
            || selectedCoreIdRef.current !== targetCoreId
            || probePollSessionRef.current !== pollSession
          ) {
            return;
          }
          if (Date.now() >= deadline) {
            setProbeWaiting(false);
            probePollTimerRef.current = null;
            setActionNotice("探测请求仍在后台处理，尚未确认本轮完成，稍后自动刷新");
            void loadProxyState(targetCoreId, { silent: true });
            return;
          }
          probePollTimerRef.current = window.setTimeout(() => void pollRound(), 1500);
        };

        probePollTimerRef.current = window.setTimeout(() => void pollRound(), 1500);
        return;
      }

      setActionNotice("已触发立即探测");
      await loadProxyState(targetCoreId, { silent: true });
      if (mountedRef.current && selectedCoreIdRef.current === targetCoreId) {
        scheduleFollowUpRefresh(targetCoreId);
      }
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionError(extractProxyErrorMessage(err));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function runDdnsSync() {
    if (!matchedDetail || busyAction) return;
    const targetCoreId = matchedDetail.core_id;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("ddns");
      setActionError("");
      setActionNotice("");
      await triggerProxyDdnsSync(targetCoreId);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionNotice("已下发即时 DDNS 公网 IP 同步指令。");
      await loadProxyState(targetCoreId, { silent: true });
      if (mountedRef.current && selectedCoreIdRef.current === targetCoreId) {
        scheduleFollowUpRefresh(targetCoreId);
      }
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionError(extractProxyErrorMessage(err));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  function openRestartModal() {
    if (!matchedDetail || !canPerformProxyWriteActions(matchedDetail) || busyAction) return;
    const snapshot = createRestartModalSnapshot(matchedDetail);
    if (!snapshot.canSubmit) return;
    setActionError("");
    setRestartSnapshot(snapshot);
  }

  async function confirmRestart() {
    if (!restartSnapshot || busyAction) return;
    const payload = buildRestartPayload(restartSnapshot);
    if (!payload || isRestartSnapshotStale(restartSnapshot, matchedDetail)) return;
    const targetCoreId = restartSnapshot.coreId;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("restart");
      setActionError("");
      setActionNotice("");
      await restartProxyGateway(targetCoreId, payload);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setRestartSnapshot(null);
      setActionNotice("已发送代理网关重启指令，网关正在热换代。");
      await loadProxyState(targetCoreId, { silent: true });
      if (mountedRef.current && selectedCoreIdRef.current === targetCoreId) {
        scheduleFollowUpRefresh(targetCoreId);
      }
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionError(extractProxyErrorMessage(err));
      void loadProxyState(targetCoreId, { silent: true });
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function confirmDisable(payload: ProxyDisableEgressPayload) {
    if (!disableTarget || busyAction) return;
    const { coreId: targetCoreId, egress } = disableTarget;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("disable");
      setDisableModalError("");
      setActionError("");
      setActionNotice("");
      await disableProxyEgress(targetCoreId, egress.egress_id, payload);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionNotice(`已手工禁用出口 ${egress.name || egress.egress_id}。`);
      setDisableTarget(null);
      setDisableModalError("");
      await loadProxyState(targetCoreId, { silent: true });
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setDisableModalError(extractProxyErrorMessage(err));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function confirmRelease(payload: ProxyReleaseEgressPayload) {
    if (!releaseTarget || busyAction) return;
    const { coreId: targetCoreId, egress } = releaseTarget;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("release");
      setReleaseModalError("");
      setActionError("");
      setActionNotice("");
      await releaseProxyEgress(targetCoreId, egress.egress_id, payload);
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setActionNotice(`已解除出口 ${egress.name || egress.egress_id} 禁用状态。`);
      setReleaseTarget(null);
      setReleaseModalError("");
      await loadProxyState(targetCoreId, { silent: true });
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== targetCoreId) return;
      setReleaseModalError(extractProxyErrorMessage(err));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  async function confirmExport() {
    if (!exportTarget || busyAction) return;
    const startCoreId = selectedCoreIdRef.current;
    const actionId = ++actionRequestIdRef.current;
    try {
      setBusyAction("export");
      setExportModalError("");
      setActionError("");
      setActionNotice("");
      const result = await exportProxyReceiverConfig(exportTarget.id);
      if (!mountedRef.current || selectedCoreIdRef.current !== startCoreId) return;
      setActionNotice(`已下载 ${result.filename}（包含明文 DDNS Token，请直接拷贝至对应 VPS 使用）。`);
      setExportTarget(null);
      setExportModalError("");
    } catch (err) {
      if (!mountedRef.current || selectedCoreIdRef.current !== startCoreId) return;
      setExportModalError(extractProxyErrorMessage(err));
    } finally {
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  function openRevokeModal(receiverId: string, fallbackName: string, sourceId: string) {
    if (busyAction) return;
    const overview = receivers.find((item) => item.id === receiverId);
    const snapshot = createRevokeSourceSnapshot(
      overview ?? { id: receiverId, name: fallbackName, bound_ddns_cores: [] },
      sourceId,
    );
    setActionError("");
    setRevokeModalError("");
    setRevokeSnapshot(snapshot);
  }

  function submitManualRevoke(receiver: ProxyReceiverOverview) {
    if (busyAction) return;
    const capability = getReceiverRevokeCapability(receiver);
    if (!capability.canRevoke) return;
    const validation = validateRevokeSourceId(manualRevokeInputs[receiver.id] ?? "");
    if (!validation.ok) {
      setManualRevokeErrors((current) => ({ ...current, [receiver.id]: validation.error }));
      return;
    }
    setManualRevokeErrors((current) => {
      if (!current[receiver.id]) return current;
      const next = { ...current };
      delete next[receiver.id];
      return next;
    });
    openRevokeModal(receiver.id, receiver.name || receiver.id, validation.sourceId);
  }

  async function confirmRevoke() {
    if (!revokeSnapshot || busyAction || revokeInFlightRef.current) return;
    const snapshot = revokeSnapshot;
    const actionId = ++actionRequestIdRef.current;
    revokeInFlightRef.current = true;
    try {
      setBusyAction("revoke");
      setRevokeModalError("");
      setActionError("");
      setActionNotice("");
      const result = await revokeProxyReceiverSource(snapshot.receiverId, snapshot.sourceId);
      if (!mountedRef.current || actionId !== actionRequestIdRef.current) return;
      const revokedAt = new Date().toISOString();
      setReceivers((current) => applyRevokeResultToReceivers(current, result, revokedAt));
      setDetail((current) => applyRevokeResultToDetail(current, result, revokedAt));
      setManualRevokeInputs((current) => {
        if ((current[snapshot.receiverId] ?? "").trim() !== snapshot.sourceId) return current;
        return { ...current, [snapshot.receiverId]: "" };
      });
      setManualRevokeErrors((current) => {
        if (!current[snapshot.receiverId]) return current;
        const next = { ...current };
        delete next[snapshot.receiverId];
        return next;
      });
      setRevokeSnapshot(null);
      setActionNotice(formatRevokeSuccessNotice(snapshot.receiverName, result, false));
      await loadProxyState(selectedCoreIdRef.current || undefined, { silent: true });
    } catch (err) {
      if (!mountedRef.current || actionId !== actionRequestIdRef.current) return;
      setRevokeModalError(formatRevokeErrorMessage(err, false));
    } finally {
      revokeInFlightRef.current = false;
      if (mountedRef.current && actionId === actionRequestIdRef.current) setBusyAction("");
    }
  }

  const v2Receivers = receivers.filter((item) => item.protocol_version === 2);

  if (loading && !matchedDetail && cores.length === 0 && v2Receivers.length === 0) {
    return <div className="loading-state">加载代理状态...</div>;
  }

  if (error && cores.length === 0 && v2Receivers.length === 0) {
    return (
      <div className="proxy-page">
        <div className="proxy-empty-state">
          <div className="banner-error">{maskIpsInText(error, privacyMode)}</div>
          <button
            className="secondary-button"
            type="button"
            onClick={() => {
              setLoading(true);
              setError("");
              void loadProxyState();
            }}
          >
            <RefreshCw size={15} aria-hidden="true" /> 重新加载
          </button>
        </div>
      </div>
    );
  }

  const globalV2Section = v2Receivers.length > 0 ? (
    <section className="proxy-section" aria-label="多宽带共享 Receiver（v2）">
      <div className="proxy-section-header">
        <div className="proxy-section-title">
          <h2>多宽带共享 Receiver（v2）</h2>
          <span className="mono tabular-nums">{v2Receivers.length} 个共享节点</span>
        </div>
        <span className="proxy-section-note mono">
          按 source_id 独立登记与撤销
        </span>
      </div>
      <div className="proxy-v2-list">
        {v2Receivers.map((receiver) => {
          const capability = getReceiverRevokeCapability(receiver);
          const transport = resolveReceiverTransport(receiver.transport);
          const transportTag = formatReceiverTransportTag(transport);
          const transportLabel = formatReceiverTransportLabel(transport);
          const maskedName = maskIpsInText(receiver.name || receiver.id, privacyMode);
          const wanAddress = formatReceiverWanAddress(receiver.host, receiver.ddns_api_port_wan, privacyMode);
          const manualValue = manualRevokeInputs[receiver.id] ?? "";
          const manualError = manualRevokeErrors[receiver.id] ?? "";
          const hasAnySourceRecord = receiver.last_revoked_sources !== null || receiver.last_synced_sources !== null;

          return (
            <article className="proxy-v2-row" key={receiver.id}>
              <div className="proxy-v2-head">
                <div className="proxy-receiver-title">
                  <span className={`sq ${capability.canRevoke ? "green" : "yellow"}`} aria-hidden="true" />
                  <strong>{maskedName}</strong>
                  <span className="proxy-core-tab-id mono">{receiver.id}</span>
                  <span className="proxy-receiver-inline-meta mono">v2</span>
                  {transport === "tcp" ? (
                    <span className="proxy-type-tag mono is-yellow">{transportTag}</span>
                  ) : (
                    <span className="proxy-receiver-inline-meta mono">{transportTag}</span>
                  )}
                </div>
                <div className="proxy-receiver-meta mono tabular-nums">
                  <span>WAN {wanAddress}</span>
                  {transport === "tcp" ? (
                    <span>传输：{transportLabel}</span>
                  ) : (
                    <span>路径 {privacyMode ? "已隐藏" : receiver.api_path}</span>
                  )}
                  <span>{receiver.token_configured ? "Token 已配置" : "未配置 Token"}</span>
                </div>
              </div>

              <div className="proxy-v2-cores">
                <span className="proxy-v2-label mono">绑定 DDNS Core</span>
                {receiver.bound_ddns_cores.length === 0 ? (
                  <span className="proxy-v2-muted mono">暂无 Core 绑定（仍可按来源 ID 撤销历史残留）</span>
                ) : (
                  <div className="proxy-v2-core-chips">
                    {receiver.bound_ddns_cores.map((core) => (
                      <span
                        key={`${core.core_id}-${core.source_id}`}
                        className={`proxy-v2-core-chip mono ${core.enabled ? "is-active" : "is-inactive"}`}
                      >
                        <span className={`sq ${core.enabled ? "green" : "gray"}`} aria-hidden="true" />
                        <span>{maskIpsInText(core.name || core.core_id, privacyMode)}</span>
                        <span className="proxy-v2-core-meta">
                          ({core.core_id} · {core.source_id || "未设"} · {core.enabled ? "已启用" : "未启用"})
                        </span>
                      </span>
                    ))}
                  </div>
                )}
              </div>

              {hasAnySourceRecord ? (
                <ReceiverV2SourcePanels
                  lastRevokedSources={receiver.last_revoked_sources}
                  lastRevokedAt={receiver.last_revoked_at}
                  syncedSources={receiver.last_synced_sources}
                  lastSyncedAt={receiver.last_synced_at}
                  canRevoke={capability.canRevoke}
                  revokeDisabledReason={capability.reason}
                  busy={Boolean(busyAction)}
                  privacyMode={privacyMode}
                  onRequestRevoke={(sourceId) => openRevokeModal(receiver.id, receiver.name || receiver.id, sourceId)}
                />
              ) : (
                <div className="proxy-v2-muted mono">尚无来源同步或撤销记录</div>
              )}

              <form
                className="proxy-v2-manual-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  submitManualRevoke(receiver);
                }}
              >
                <label className="proxy-v2-manual-field">
                  <span className="mono">按来源 ID 撤销</span>
                  <input
                    type="text"
                    value={manualValue}
                    placeholder="输入历史残留 source_id（如 broadband_a）"
                    disabled={Boolean(busyAction)}
                    onChange={(event) => {
                      const nextValue = event.target.value;
                      setManualRevokeInputs((current) => ({ ...current, [receiver.id]: nextValue }));
                      if (manualError) {
                        setManualRevokeErrors((current) => {
                          const next = { ...current };
                          delete next[receiver.id];
                          return next;
                        });
                      }
                    }}
                  />
                </label>
                <button
                  className="secondary-button"
                  type="submit"
                  disabled={!capability.canRevoke || Boolean(busyAction)}
                  title={capability.canRevoke ? "校验来源 ID 并打开撤销确认" : capability.reason}
                >
                  撤销来源
                </button>
              </form>
              {!capability.canRevoke && (
                <div className="proxy-v2-inline-hint mono">{capability.reason}</div>
              )}
              {manualError && (
                <div className="proxy-v2-inline-error" role="alert">{manualError}</div>
              )}
            </article>
          );
        })}
      </div>
    </section>
  ) : null;

  if (cores.length === 0) {
    return (
      <div className="proxy-page">
        {error && (
          <div className="proxy-banner is-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{maskIpsInText(error, privacyMode)}</span>
          </div>
        )}
        {actionError && (
          <div className="proxy-banner is-error" role="alert">
            <AlertTriangle size={15} aria-hidden="true" />
            <span>{maskIpsInText(actionError, privacyMode)}</span>
          </div>
        )}
        {actionNotice && (
          <div className="proxy-banner is-success" role="status">
            <ShieldCheck size={15} aria-hidden="true" />
            <span>{maskIpsInText(actionNotice, privacyMode)}</span>
          </div>
        )}
        <div className={`proxy-empty-state ${v2Receivers.length > 0 ? "is-compact" : ""}`.trim()}>
          <div className="proxy-empty-box">
            <strong>暂无可管理的 Core</strong>
            <p>请先在设置中添加 Core 节点。</p>
            <button
              className="primary-button"
              type="button"
              onClick={() => onOpenProxySettings({ tab: "emulator" })}
            >
              <Settings size={15} aria-hidden="true" /> 前往设置 → 核心与模拟器
            </button>
          </div>
        </div>
        {globalV2Section}
        {revokeSnapshot && (
          <RevokeSourceConfirmModal
            snapshot={revokeSnapshot}
            privacyMode={privacyMode}
            error={revokeModalError}
            busy={busyAction === "revoke"}
            onCancel={() => {
              if (busyAction !== "revoke") {
                setRevokeSnapshot(null);
                setRevokeModalError("");
              }
            }}
            onConfirm={() => void confirmRevoke()}
          />
        )}
      </div>
    );
  }

  const selectedCoreOverview = cores.find((item) => item.core_id === selectedCoreId) ?? null;
  const selectedCoreLabel = maskIpsInText(
    selectedCoreOverview ? (selectedCoreOverview.name || selectedCoreOverview.core_id) : (selectedCoreId || "当前核心"),
    privacyMode,
  );
  const gatewayMeta = matchedDetail ? proxyGatewayStateMeta(matchedDetail) : { label: "加载中", tone: "gray" as const };
  const canWrite = canPerformProxyWriteActions(matchedDetail);
  const monitorEnabled = Boolean(matchedDetail?.config_summary?.monitor?.enabled);
  const ddnsEnabled = Boolean(matchedDetail?.ddns?.enabled);
  const ddnsMeta = proxyDdnsStateMeta(matchedDetail?.ddns?.state ?? "disabled");
  const routing = matchedDetail?.runtime?.routing_summary ?? null;
  const ss = matchedDetail?.config_summary?.shadowsocks ?? null;
  const restartFields = matchedDetail?.runtime?.restart_required_fields ?? [];
  const runtimeIssues = matchedDetail ? collectRuntimeIssues(matchedDetail, privacyMode) : [];
  const receiverRows = matchedDetail ? resolveReceiverRows(matchedDetail, receivers) : [];
  const restartCandidate = matchedDetail ? createRestartModalSnapshot(matchedDetail) : null;

  const probeDisabledReason = !canWrite
    ? "Core 离线或不支持代理操作"
    : !matchedDetail?.enabled
      ? "代理网关处于停用状态"
      : !monitorEnabled
        ? "未启用出口健康监控"
        : "";
  const ddnsDisabledReason = !canWrite
    ? "Core 离线或不支持代理操作"
    : !matchedDetail?.enabled
      ? "代理网关处于停用状态"
      : !ddnsEnabled
        ? "未启用 DDNS 自动同步"
        : "";
  const restartDisabledReason = !canWrite
    ? "Core 离线或不支持代理操作"
    : !restartCandidate?.canSubmit
      ? "缺少网关实例或配置版本，暂无法安全重启"
      : "";
  const overviewHasAlert = Boolean(
    matchedDetail?.configured
    && (
      matchedDetail.restart_required
      || matchedDetail.code_update_pending
      || matchedDetail.egresses.some((egress) => {
        const disabled = egress.disabled || egress.manual_disabled || egress.auto_disabled;
        if (disabled) return false;
        return resolveEgressHealthMeta(egress, privacyMode).state === "unhealthy";
      })
    ),
  );
  const nodesHasActiveJob = isBindingJobActive(matchedBindingJob);
  const ddnsHasIssue = Boolean(
    matchedDetail?.configured
    && (matchedDetail.ddns?.state === "error" || receiverRows.some((row) => row.status === "error")),
  );
  const showSubnav = matchedDetail
    ? matchedDetail.configured
    : Boolean(selectedCoreOverview?.configured);

  return (
    <div className="proxy-page">
      {cores.length === 1 ? (
        <div className="proxy-core-single" aria-label="当前核心">
          <span className={`sq ${cores[0].core_online ? proxyGatewayStateMeta(cores[0]).tone : "red"}`} aria-hidden="true" />
          <strong>{maskIpsInText(cores[0].name || cores[0].core_id, privacyMode)}</strong>
          <span className="proxy-core-tab-id mono">{cores[0].core_id}</span>
          <span className="proxy-core-tab-state mono">{proxyGatewayStateMeta(cores[0]).label}</span>
          {cores[0].restart_required && <span className="proxy-restart-chip mono">待重启</span>}
        </div>
      ) : (
        <div className="proxy-core-bar" role="tablist" aria-label="Core 代理列表">
          {cores.map((core) => {
            const meta = proxyGatewayStateMeta(core);
            const active = core.core_id === selectedCoreId;
            return (
              <button
                key={core.core_id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`proxy-core-tab ${active ? "active" : ""}`.trim()}
                onClick={() => selectCore(core.core_id)}
              >
                <span className={`sq ${core.core_online ? meta.tone : "red"}`} aria-hidden="true" />
                <span className="proxy-core-tab-name">{maskIpsInText(core.name || core.core_id, privacyMode)}</span>
                <span className="proxy-core-tab-id mono">{core.core_id}</span>
                <span className="proxy-core-tab-state mono">{meta.label}</span>
                {core.restart_required && (
                  <span className="proxy-restart-chip mono">待重启</span>
                )}
              </button>
            );
          })}
        </div>
      )}

      {showSubnav && (
        <nav className="proxy-subnav" aria-label="代理功能页签">
          {PROXY_SUBTABS.map((item) => {
            const active = subTab === item.id;
            const dotTone = item.id === "overview" && overviewHasAlert
              ? "red"
              : item.id === "nodes" && nodesHasActiveJob
                ? "orange"
                : item.id === "ddns" && ddnsHasIssue
                  ? "red"
                  : "";
            return (
              <button
                key={item.id}
                type="button"
                className={`proxy-subnav-tab ${active ? "active" : ""}`.trim()}
                aria-current={active ? "page" : undefined}
                onClick={() => setSubTab(item.id)}
              >
                <span>{item.label}</span>
                {dotTone && <span className={`sq ${dotTone}`} aria-hidden="true" />}
              </button>
            );
          })}
        </nav>
      )}

      {matchedDetail && error && (
        <div className="proxy-banner is-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{maskIpsInText(error, privacyMode)}</span>
        </div>
      )}
      {actionError && (
        <div className="proxy-banner is-error" role="alert">
          <AlertTriangle size={15} aria-hidden="true" />
          <span>{maskIpsInText(actionError, privacyMode)}</span>
        </div>
      )}
      {actionNotice && (
        <div className="proxy-banner is-success" role="status">
          <ShieldCheck size={15} aria-hidden="true" />
          <span>{maskIpsInText(actionNotice, privacyMode)}</span>
        </div>
      )}

      {!matchedDetail ? (
        error && !detailLoading ? (
          <div className="proxy-empty-state" role="alert">
            <div className="proxy-empty-box">
              <strong>加载 {selectedCoreLabel} 代理详情失败</strong>
              <p>{maskIpsInText(error, privacyMode)}</p>
              <button
                className="secondary-button"
                type="button"
                onClick={() => {
                  setError("");
                  void loadProxyState(selectedCoreId || undefined);
                }}
              >
                <RefreshCw size={15} aria-hidden="true" /> 重试加载
              </button>
            </div>
          </div>
        ) : (
          <div className="loading-state" role="status">
            正在加载 {selectedCoreLabel} 代理详情...
          </div>
        )
      ) : !matchedDetail.configured ? (
        <>
          <div className={`proxy-empty-state ${v2Receivers.length > 0 ? "is-compact" : ""}`.trim()}>
            <div className="proxy-empty-box">
              <strong>{maskIpsInText(matchedDetail.name || matchedDetail.core_id, privacyMode)} 尚未配置代理网络</strong>
              <p>请在设置中初始化监听端口与出口槽位。</p>
              <button
                className="primary-button"
                type="button"
                onClick={() => onOpenProxySettings({ coreId: matchedDetail.core_id, tab: "proxy", proxyTab: "cores" })}
              >
                <Settings size={15} aria-hidden="true" /> 前往设置 → 代理网络
              </button>
            </div>
          </div>
          {globalV2Section}
        </>
      ) : (
        <>
          {matchedDetail.core_online && (matchedDetail.restart_required || matchedDetail.code_update_pending) && (
            <div className="proxy-banner is-warning" role="status">
              <div className="proxy-banner-content">
                <AlertTriangle size={15} aria-hidden="true" />
                <div>
                  <strong>需要重启代理网关以生效冷变更</strong>
                  <span className="mono">
                    {[
                      restartFields.length > 0 ? `变更字段：${restartFields.map(formatRestartFieldLabel).join("、")}` : "",
                      matchedDetail.code_update_pending ? "代理源码已更新" : "",
                      canWrite && !restartCandidate?.canSubmit ? "缺少网关实例或配置版本，暂无法安全重启" : "",
                    ].filter(Boolean).join(" · ")}
                  </span>
                </div>
              </div>
              <button
                className="primary-button"
                type="button"
                disabled={Boolean(restartDisabledReason) || Boolean(busyAction)}
                title={restartDisabledReason || undefined}
                onClick={openRestartModal}
              >
                <RotateCw size={14} aria-hidden="true" /> 重启代理
              </button>
            </div>
          )}

          {runtimeIssues.length > 0 && (
            <div className="proxy-banner is-error" role="status">
              <AlertTriangle size={15} aria-hidden="true" />
              <div className="proxy-issue-list">
                {runtimeIssues.map((issue, idx) => (
                  <span key={`${idx}-${issue}`}>{issue}</span>
                ))}
              </div>
            </div>
          )}

          {!matchedDetail.core_online && (
            <div className="proxy-banner is-stale" role="status">
              <AlertTriangle size={15} aria-hidden="true" />
              <span>
                Core 当前离线，当前为缓存快照（上次：{proxySnapshotGatewayLabel(matchedDetail.gateway_state)} ·{" "}
                {formatProxyIsoTime(matchedDetail.last_seen_at)}），写操作已禁用。
              </span>
            </div>
          )}

          {subTab === "overview" && (
            <>
              <section className="proxy-command-strip" aria-label="代理运行控制栏">
            <div className="proxy-command-meta">
              <span className="proxy-gateway-badge mono">
                <span className={`sq ${gatewayMeta.tone}`} aria-hidden="true" />
                <strong>{gatewayMeta.label}</strong>
              </span>
              {matchedDetail.status_stale && matchedDetail.core_online && (
                <span className="proxy-stale-tag mono">
                  快照陈旧 · 上报 {formatProxyIsoTime(matchedDetail.last_seen_at)}
                </span>
              )}
              <span className="proxy-runtime-sub mono tabular-nums">
                {[
                  matchedDetail.runtime?.pid ? `PID ${matchedDetail.runtime.pid}` : "",
                  matchedDetail.runtime?.stats?.uptime_s !== undefined ? `运行时长 ${formatDuration(matchedDetail.runtime.stats.uptime_s)}` : "",
                  matchedDetail.runtime?.active_config_version ? `生效版本 ${matchedDetail.runtime.active_config_version.slice(0, 8)}` : "",
                  matchedDetail.last_seen_at ? `上报 ${formatProxyIsoTime(matchedDetail.last_seen_at)}` : "",
                ].filter(Boolean).join(" · ")}
              </span>
            </div>
            <div className="proxy-command-actions">
              <button
                className="secondary-button"
                type="button"
                disabled={Boolean(probeDisabledReason) || Boolean(busyAction) || probeWaiting}
                title={probeDisabledReason || "立即触发一次全出口探测"}
                onClick={() => void runProbe()}
              >
                <RefreshCw size={14} className={busyAction === "probe" || probeWaiting ? "spin" : ""} aria-hidden="true" />
                {busyAction === "probe" || probeWaiting ? "探测中..." : "立即探测"}
              </button>
              <button
                className="secondary-button"
                type="button"
                disabled={Boolean(ddnsDisabledReason) || Boolean(busyAction)}
                title={ddnsDisabledReason || "立即获取公网 IP 并同步至 Receiver"}
                onClick={() => void runDdnsSync()}
              >
                <RefreshCw size={14} className={busyAction === "ddns" ? "spin" : ""} aria-hidden="true" />
                {busyAction === "ddns" ? "同步中..." : "立即同步 DDNS"}
              </button>
              <button
                className="secondary-button"
                type="button"
                disabled={Boolean(restartDisabledReason) || Boolean(busyAction)}
                title={restartDisabledReason || "热重启代理网关进程"}
                onClick={openRestartModal}
              >
                <RotateCw size={14} aria-hidden="true" />
                {busyAction === "restart" ? "重启中..." : "重启代理"}
              </button>
            </div>
          </section>

          <section className="proxy-kpi-band" aria-label="代理核心指标">
            <div className="proxy-kpi-cell">
              <span className="proxy-kpi-label mono">网关与监听</span>
              <strong className={`proxy-kpi-value ${gatewayMeta.tone === "red" ? "is-alert" : ""}`.trim()}>
                {gatewayMeta.label}
              </strong>
              <span className="proxy-kpi-sub mono tabular-nums">
                {ss
                  ? `${maskProxyHost(ss.listen_host, privacyMode)}:${ss.listen_port_start}${ss.listen_port_end !== ss.listen_port_start ? `-${ss.listen_port_end}` : ""} · ${ss.method}`
                  : "监听参数未上报"}
              </span>
              <span className="proxy-kpi-sub mono">
                策略 {proxyAllocationStrategyLabel(matchedDetail.config_summary?.allocation_strategy)}
              </span>
            </div>

            <div className="proxy-kpi-cell">
              <span className="proxy-kpi-label mono">实时连接与端口</span>
              <strong className="proxy-kpi-value mono tabular-nums">
                TCP {matchedDetail.tcp_active} / UDP {matchedDetail.udp_sessions_active}
              </strong>
              <span className="proxy-kpi-sub mono tabular-nums">
                {routing
                  ? `可用 ${routing.available_ports} / ${routing.port_count} 端口 · 回退 ${routing.fallback_ports} · 不可用 ${routing.unavailable_ports}`
                  : "等待端口路由快照"}
              </span>
            </div>

            {(() => {
              const healthKpi = formatProxyEgressHealthKpi(matchedDetail.egress_health);
              return (
                <div className="proxy-kpi-cell">
                  <span className="proxy-kpi-label mono">绑定出口健康</span>
                  <strong
                    className={`proxy-kpi-value mono tabular-nums ${
                      healthKpi.tone === "alert" ? "is-alert" : healthKpi.tone === "warn" ? "is-warn" : ""
                    }`.trim()}
                  >
                    {healthKpi.primaryValue}
                  </strong>
                  <span className="proxy-kpi-sub mono tabular-nums">
                    {healthKpi.subText}
                  </span>
                </div>
              );
            })()}

            <div className="proxy-kpi-cell">
              <span className="proxy-kpi-label mono">公网 IP 与 DDNS</span>
              <strong className="proxy-kpi-value mono tabular-nums">
                {maskProxyIp(matchedDetail.ddns.current_public_ip, privacyMode)}
              </strong>
              <span className="proxy-kpi-sub mono tabular-nums">
                <span className={`sq ${ddnsMeta.tone}`} aria-hidden="true" />{" "}
                {ddnsMeta.label} · 检查 {formatProxyClockFromUnix(matchedDetail.ddns.last_checked_at)}
              </span>
              {matchedDetail.ddns.last_error && (
                <span className="proxy-kpi-error mono" title={maskIpsInText(matchedDetail.ddns.last_error, privacyMode)}>
                  {maskIpsInText(matchedDetail.ddns.last_error, privacyMode)}
                </span>
              )}
            </div>
          </section>

          <section className="proxy-section" aria-label="出口健康矩阵">
            <div className="proxy-section-header">
              <div className="proxy-section-title">
                <h2>出口健康矩阵</h2>
                <span className="mono tabular-nums">{matchedDetail.egresses.length} 个出口</span>
              </div>
              <span className="proxy-section-note mono">
                10m P50 · 1h P95 · 24h/7d 均值
                {detailLoading ? " · 刷新中" : ""}
              </span>
            </div>

            {matchedDetail.egresses.length === 0 ? (
              <div className="proxy-section-empty">
                该 Core 尚未配置槽位绑定，请前往「设置 → 代理网络」添加出口槽位。
              </div>
            ) : (
              <div className="proxy-egress-matrix">
                <div className="proxy-egress-head mono" aria-hidden="true">
                  <span>出口与槽位</span>
                  <span>目标地址</span>
                  <span>承载端口</span>
                  <span>最近探测</span>
                  <span>窗口统计 (10m · 1h · 24h · 7d)</span>
                  <span>近 10m 真实建连</span>
                  <span>禁用状态</span>
                  <span>操作</span>
                </div>
                {matchedDetail.egresses.map((egress) => {
                  const isDisabled = egress.disabled || egress.manual_disabled || egress.auto_disabled;
                  const healthMeta = resolveEgressHealthMeta(egress, privacyMode);
                  const trafficSummary = formatEgressTrafficSummary(egress.traffic);
                  const maskedLastError = egress.last_error ? maskIpsInText(egress.last_error, privacyMode) : "";
                  const errorStageLabel = formatProxyErrorStage(egress.last_error_stage);
                  const errorTooltip = [errorStageLabel, maskedLastError].filter(Boolean).join(" · ");
                  const hasUdpProbe = egress.last_udp_ok != null || egress.last_udp_rtt_ms != null;
                  const tcpRtt = egress.last_tcp_rtt_ms ?? egress.last_latency_ms;
                  const tcpFailed = egress.last_tcp_ok === false;
                  const hasProbeTelemetry =
                    egress.last_probe_at != null
                    || tcpRtt != null
                    || egress.last_tcp_ok != null
                    || hasUdpProbe;
                  const rowStateClass = isDisabled || healthMeta.state === "disabled"
                    ? "is-disabled"
                    : healthMeta.state === "unhealthy"
                      ? "is-unhealthy"
                      : healthMeta.state === "degraded"
                        ? "is-degraded"
                        : "";
                  return (
                    <article
                      key={egress.egress_id}
                      className={`proxy-egress-row ${rowStateClass}`.trim()}
                    >
                      <div className="proxy-egress-cell proxy-egress-identity">
                        <div className="proxy-egress-name-line">
                          <strong>{maskIpsInText(egress.name || egress.egress_id, privacyMode)}</strong>
                          <span className="proxy-type-tag mono">
                            {egress.egress_type === "direct" ? "直连" : "SOCKS5"}
                          </span>
                        </div>
                        <span className="proxy-egress-sub mono">
                          {egress.egress_id} · 主槽位 {egress.primary_slot_ids.join(", ") || "无"}
                        </span>
                      </div>

                      <div className="proxy-egress-cell proxy-egress-address">
                        <span className="proxy-mobile-label">地址</span>
                        <span className="mono">{formatEgressAddress(egress, privacyMode)}</span>
                      </div>

                      <div className="proxy-egress-cell proxy-egress-ports">
                        <span className="proxy-mobile-label">承载端口</span>
                        <strong className="mono tabular-nums">{egress.active_port_count}</strong>
                      </div>

                      <div className="proxy-egress-cell proxy-egress-probe" title={errorTooltip || undefined}>
                        <span className="proxy-mobile-label">最近探测</span>
                        <div className="proxy-probe-line">
                          <span className={`sq ${healthMeta.tone}`} aria-hidden="true" />
                          <span>{healthMeta.label}</span>
                        </div>
                        {healthMeta.reasonText && (
                          <span className={`proxy-probe-reason is-${healthMeta.tone}`}>
                            {healthMeta.reasonText}
                          </span>
                        )}
                        {hasProbeTelemetry ? (
                          <div className="proxy-probe-metrics mono tabular-nums">
                            {tcpFailed ? (
                              <span className="proxy-probe-metric is-fail">TCP 失败</span>
                            ) : tcpRtt != null ? (
                              <span className="proxy-probe-metric">TCP {formatProxyLatency(tcpRtt, true)}</span>
                            ) : egress.last_tcp_ok === true ? (
                              <span className="proxy-probe-metric">TCP 正常</span>
                            ) : null}
                            {hasUdpProbe && (
                              egress.last_udp_ok === false ? (
                                <span className={`proxy-probe-metric ${tcpFailed ? "is-fail" : "is-warn"}`}>
                                  UDP 失败
                                </span>
                              ) : egress.last_udp_rtt_ms != null ? (
                                <span className="proxy-probe-metric">UDP {formatProxyLatency(egress.last_udp_rtt_ms, true)}</span>
                              ) : (
                                <span className="proxy-probe-metric">UDP 正常</span>
                              )
                            )}
                          </div>
                        ) : (
                          <span className="proxy-egress-sub mono">
                            {healthMeta.state === "unmonitored"
                              ? "未开启探测"
                              : healthMeta.label === "配置缺失"
                                ? "请补全配置"
                                : "暂无样本"}
                          </span>
                        )}
                        {egress.last_probe_at != null && (
                          <span className="proxy-egress-sub mono tabular-nums">
                            {formatProxyClockFromUnix(egress.last_probe_at)}
                          </span>
                        )}
                      </div>

                      <div className="proxy-egress-cell proxy-egress-windows">
                        <span className="proxy-mobile-label">窗口统计 (10m · 1h · 24h · 7d)</span>
                        <div className="proxy-window-grid">
                          {PROXY_WINDOW_KEYS.map((winKey) => {
                            const stat = egress.windows?.[winKey];
                            const hasSamples = Boolean(stat && stat.samples > 0);
                            const lowHealth = hasSamples && stat.health_rate !== null && stat.health_rate < 80;
                            const countText = formatProxyWindowSampleCount(stat);
                            const latencyText = !hasSamples
                              ? "—"
                              : winKey === "10m" && stat.p50_latency_ms != null
                                ? `P50 ${formatProxyLatency(stat.p50_latency_ms, true)}`
                                : winKey === "1h" && stat.p95_latency_ms != null
                                  ? `P95 ${formatProxyLatency(stat.p95_latency_ms, true)}`
                                  : stat.avg_latency_ms != null
                                    ? `均 ${formatProxyLatency(stat.avg_latency_ms, true)}`
                                    : "—";
                            const hasUdpStats = hasSamples && (stat.udp_health_rate != null || stat.udp_avg_latency_ms != null);
                            return (
                              <div key={winKey} className={`proxy-window-cell ${lowHealth ? "is-warn" : ""}`.trim()}>
                                <div className="proxy-window-top mono tabular-nums">
                                  <span className="proxy-window-key">{winKey}</span>
                                  <span className="proxy-window-count">{countText}</span>
                                </div>
                                <strong className="mono tabular-nums">
                                  {hasSamples ? formatProxyRate(stat.health_rate) : "—"}
                                </strong>
                                <em className="mono tabular-nums">
                                  {hasSamples ? latencyText : "暂无样本"}
                                </em>
                                {hasUdpStats && (
                                  <span className="proxy-window-udp mono tabular-nums">
                                    UDP {formatProxyRate(stat.udp_health_rate)}
                                    {stat.udp_avg_latency_ms != null ? ` · ${formatProxyLatency(stat.udp_avg_latency_ms, true)}` : ""}
                                  </span>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      </div>

                      <div className="proxy-egress-cell proxy-egress-traffic" title={trafficSummary.title}>
                        <span className="proxy-mobile-label">近 10m 真实建连</span>
                        {trafficSummary.hasTraffic ? (
                          <>
                            <div className="proxy-traffic-top mono tabular-nums">
                              <strong>{trafficSummary.latencyLabel}</strong>
                              <span className="proxy-traffic-count">{trafficSummary.countLabel}</span>
                            </div>
                            <span className={`proxy-traffic-fail mono tabular-nums ${trafficSummary.isHighFailure ? "is-warn" : ""}`.trim()}>
                              {trafficSummary.failRateLabel}
                            </span>
                          </>
                        ) : (
                          <span className="proxy-state-normal mono">{trafficSummary.latencyLabel}</span>
                        )}
                      </div>

                      <div className="proxy-egress-cell proxy-egress-disable-state">
                        <span className="proxy-mobile-label">禁用状态</span>
                        {!isDisabled ? (
                          <span className="proxy-state-normal mono">正常参与路由</span>
                        ) : (
                          <div className="proxy-disable-stack">
                            {egress.manual_disabled && (
                              <div className="proxy-disable-item is-manual">
                                <strong className="mono">
                                  手工禁用 · {formatProxyDurationLeft(egress.manual_disabled_until)}
                                </strong>
                                {egress.manual_disabled_until !== null && (
                                  <span className="mono">到期 {formatProxyUnixTime(egress.manual_disabled_until)}</span>
                                )}
                                {egress.manual_reason && <span>原因：{maskIpsInText(egress.manual_reason, privacyMode)}</span>}
                              </div>
                            )}
                            {egress.auto_disabled && (
                              <div className="proxy-disable-item is-auto">
                                <strong className="mono">
                                  自动禁用 · {formatProxyDurationLeft(egress.auto_disabled_until)}
                                </strong>
                                {egress.auto_disabled_until !== null && (
                                  <span className="mono">到期 {formatProxyUnixTime(egress.auto_disabled_until)}</span>
                                )}
                                {egress.auto_reason && <span>原因：{maskIpsInText(egress.auto_reason, privacyMode)}</span>}
                              </div>
                            )}
                          </div>
                        )}
                      </div>

                      <div className="proxy-egress-cell proxy-egress-actions">
                        <button
                          className="secondary-button"
                          type="button"
                          disabled={!canWrite || Boolean(busyAction)}
                          title={!canWrite ? "Core 离线或不支持代理操作" : "手工禁用此出口"}
                          onClick={() => {
                            setActionError("");
                            setDisableModalError("");
                            setDisableTarget({ coreId: matchedDetail.core_id, egress });
                          }}
                        >
                          <ShieldOff size={14} aria-hidden="true" /> 手工禁用
                        </button>
                        {isDisabled && (
                          <button
                            className="primary-button"
                            type="button"
                            disabled={!canWrite || Boolean(busyAction)}
                            title={!canWrite ? "Core 离线或不支持代理操作" : "解除当前禁用状态"}
                            onClick={() => {
                              setActionError("");
                              setReleaseModalError("");
                              setReleaseTarget({ coreId: matchedDetail.core_id, egress });
                            }}
                          >
                            <ShieldAlert size={14} aria-hidden="true" /> 解除禁用
                          </button>
                        )}
                      </div>

                      {maskedLastError && (
                        <div className={`proxy-egress-error mono ${healthMeta.state === "unhealthy" ? "" : "is-warn"}`.trim()}>
                          最近探测异常{errorStageLabel ? `（${errorStageLabel}）` : ""}：{maskedLastError}
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
            )}
          </section>
            </>
          )}

          {subTab === "nodes" && (
            <>
              <ProxyBindingsSection
                detail={matchedDetail}
                bindingJob={matchedBindingJob}
                privacyMode={privacyMode}
                busyAction={busyAction}
                onOpenSyncModal={() => {
                  setActionError("");
                  setBindingSyncModalOpen(true);
                }}
                onOpenRoutesModal={() => {
                  setActionError("");
                  setRouteAllocationModalOpen(true);
                }}
                onRecover={() => void runBindingRecover()}
                onCancelJob={() => setBindingCancelConfirmOpen(true)}
              />

              <ProxyNodesSection
                coreId={matchedDetail.core_id}
                nodes={nodes}
                privacyMode={privacyMode}
                onOpenNode={onOpenNode}
              />
            </>
          )}

          {subTab === "metrics" && (
            <ProxyLineMetricsSection
              coreId={matchedDetail.core_id}
              privacyMode={privacyMode}
              syncKey={syncKey}
            />
          )}

          {subTab === "ddns" && (
            <>
              <section className="proxy-section" aria-label="DDNS 与 VPS Receiver 状态">
                <div className="proxy-section-header">
                  <div className="proxy-section-title">
                    <h2>DDNS 与 VPS Receiver</h2>
                    <span className="mono tabular-nums">{receiverRows.length} 个关联节点</span>
                  </div>
                  <div className="proxy-ddns-header-right">
                    <span className="proxy-section-note mono tabular-nums">
                      公网 IP {maskProxyIp(matchedDetail.ddns.current_public_ip, privacyMode)} · {ddnsMeta.label} · 导出含明文 Token
                    </span>
                    <button
                      className="secondary-button proxy-compact-action"
                      type="button"
                      disabled={Boolean(ddnsDisabledReason) || Boolean(busyAction)}
                      title={ddnsDisabledReason || "立即获取公网 IP 并同步至 Receiver"}
                      onClick={() => void runDdnsSync()}
                    >
                      <RefreshCw size={14} className={busyAction === "ddns" ? "spin" : ""} aria-hidden="true" />
                      {busyAction === "ddns" ? "同步中..." : "立即同步 DDNS"}
                    </button>
                  </div>
                </div>

            {receiverRows.length === 0 ? (
              <div className="proxy-section-empty">
                当前 Core 绑定的出口未关联任何 VPS Receiver。
              </div>
            ) : (
              <div className="proxy-receiver-list">
                {receiverRows.map((row) => {
                  const statusTone = row.status === "synced"
                    ? "green"
                    : row.status === "error"
                      ? "red"
                      : row.status === "pending"
                        ? "yellow"
                        : "gray";
                  const statusLabel = row.status === "synced"
                    ? "已同步"
                    : row.status === "error"
                      ? "同步失败"
                      : row.status === "pending"
                        ? "等待同步"
                        : row.status === "unreferenced"
                          ? "未开启槽位 DDNS"
                          : "DDNS 已关闭";
                  return (
                    <article className="proxy-receiver-row" key={row.id}>
                      <div className="proxy-receiver-main">
                        <div className="proxy-receiver-title">
                          <span className={`sq ${statusTone}`} aria-hidden="true" />
                          <strong>{maskIpsInText(row.name, privacyMode)}</strong>
                          <span className="proxy-core-tab-id mono">{row.id}</span>
                          <span className="proxy-receiver-inline-meta mono">v{row.protocolVersion}</span>
                          {row.transport === "tcp" ? (
                            <span className="proxy-type-tag mono is-yellow">
                              {formatReceiverTransportTag(row.transport)}
                            </span>
                          ) : (
                            <span className="proxy-receiver-inline-meta mono">
                              {formatReceiverTransportTag(row.transport)}
                            </span>
                          )}
                          <span
                            className={`proxy-receiver-inline-meta mono ${
                              row.status === "error" ? "is-error" : row.status === "pending" ? "is-warn" : ""
                            }`.trim()}
                          >
                            {statusLabel}
                          </span>
                        </div>
                        <div className="proxy-receiver-meta mono tabular-nums">
                          <span>LAN 端口 {row.config?.ddns_api_port_lan ?? "—"}</span>
                          <span>WAN 端口 {row.config?.ddns_api_port_wan ?? "—"}</span>
                          <span>同步 IP {row.syncedIp ? maskProxyIp(row.syncedIp, privacyMode) : "未同步"}</span>
                          <span>上次同步 {formatProxyUnixTime(row.lastSyncedAt)}</span>
                          {row.transport === "tcp" && <span>传输：{formatReceiverTransportLabel(row.transport)}</span>}
                          {row.endpoint && <span>接口 {maskProxyEndpoint(row.endpoint, privacyMode)}</span>}
                        </div>
                        {row.protocolVersion === 2 && (row.activeSources !== null || row.lastRevokedSources !== null) && (
                          <div className="proxy-receiver-sources">
                            <ReceiverV2SourcePanels
                              lastRevokedSources={row.lastRevokedSources}
                              lastRevokedAt={row.lastRevokedAt}
                              syncedSources={row.activeSources}
                              lastSyncedAt={row.lastSyncedAt}
                              canRevoke={row.canRevoke}
                              revokeDisabledReason={row.revokeDisabledReason}
                              busy={Boolean(busyAction)}
                              privacyMode={privacyMode}
                              onRequestRevoke={(sourceId) => openRevokeModal(row.id, row.name, sourceId)}
                            />
                            {!row.canRevoke && row.revokeDisabledReason && (
                              <div className="proxy-v2-inline-hint mono">{row.revokeDisabledReason}</div>
                            )}
                          </div>
                        )}
                        {row.lastError && (
                          <div className="proxy-receiver-error mono">
                            同步错误：{maskIpsInText(row.lastError, privacyMode)}
                          </div>
                        )}
                      </div>
                      <div className="proxy-receiver-actions">
                        <button
                          className="secondary-button"
                          type="button"
                          disabled={!row.canExport || Boolean(busyAction)}
                          title={row.canExport ? "下载该 VPS Receiver 的兼容配置 JSON" : row.exportDisabledReason}
                          onClick={() => {
                            setActionError("");
                            setExportModalError("");
                            setExportTarget(row);
                          }}
                        >
                          <Download size={14} aria-hidden="true" /> 下载 VPS 配置
                        </button>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </section>
              {globalV2Section}
            </>
          )}
        </>
      )}

      {restartSnapshot && restartSnapshot.coreId === selectedCoreId && (
        <RestartGatewayConfirmModal
          snapshot={restartSnapshot}
          stale={isRestartSnapshotStale(restartSnapshot, matchedDetail)}
          privacyMode={privacyMode}
          error={actionError ? maskIpsInText(actionError, privacyMode) : ""}
          busy={busyAction === "restart"}
          onCancel={() => { if (busyAction !== "restart") setRestartSnapshot(null); }}
          onConfirm={() => void confirmRestart()}
        />
      )}

      {disableTarget && disableTarget.coreId === selectedCoreId && (
        <DisableEgressModal
          egress={disableTarget.egress}
          privacyMode={privacyMode}
          error={disableModalError}
          onClearError={() => setDisableModalError("")}
          busy={busyAction === "disable"}
          onCancel={() => {
            if (busyAction !== "disable") {
              setDisableTarget(null);
              setDisableModalError("");
            }
          }}
          onConfirm={(payload) => void confirmDisable(payload)}
        />
      )}

      {releaseTarget && releaseTarget.coreId === selectedCoreId && (
        <ReleaseEgressModal
          egress={releaseTarget.egress}
          privacyMode={privacyMode}
          error={releaseModalError}
          onClearError={() => setReleaseModalError("")}
          busy={busyAction === "release"}
          onCancel={() => {
            if (busyAction !== "release") {
              setReleaseTarget(null);
              setReleaseModalError("");
            }
          }}
          onConfirm={(payload) => void confirmRelease(payload)}
        />
      )}

      {exportTarget && (
        <ExportReceiverConfirmModal
          receiver={exportTarget}
          privacyMode={privacyMode}
          error={exportModalError}
          busy={busyAction === "export"}
          onCancel={() => {
            if (busyAction !== "export") {
              setExportTarget(null);
              setExportModalError("");
            }
          }}
          onConfirm={() => void confirmExport()}
        />
      )}

      {revokeSnapshot && (
        <RevokeSourceConfirmModal
          snapshot={revokeSnapshot}
          privacyMode={privacyMode}
          error={revokeModalError}
          busy={busyAction === "revoke"}
          onCancel={() => {
            if (busyAction !== "revoke") {
              setRevokeSnapshot(null);
              setRevokeModalError("");
            }
          }}
          onConfirm={() => void confirmRevoke()}
        />
      )}

      {bindingSyncModalOpen && matchedDetail && matchedDetail.configured && (
        <BindingSyncModal
          coreId={matchedDetail.core_id}
          coreName={matchedDetail.name || matchedDetail.core_id}
          slots={matchedDetail.config_summary?.slots ?? []}
          initialSsClientHost={matchedDetail.config_summary?.ss_client_host ?? ""}
          initialStrategy={matchedDetail.config_summary?.allocation_strategy ?? "fixed_slot_with_fallback"}
          gatewayEnabled={matchedDetail.enabled}
          ssProvisionSupported={Boolean(matchedDetail.ss_provision_supported)}
          job={matchedBindingJob}
          nodes={nodes}
          privacyMode={privacyMode}
          onJobChange={(nextJob) => {
            if (selectedCoreIdRef.current !== matchedDetail.core_id) return;
            prevBindingJobRef.current = nextJob;
            setBindingJob(nextJob);
          }}
          onRefreshCore={async () => {
            lastSelfRefreshAtRef.current = Date.now();
            await loadProxyState(matchedDetail.core_id, { silent: true });
            onNodesChanged?.();
          }}
          onClose={() => setBindingSyncModalOpen(false)}
        />
      )}

      {routeAllocationModalOpen && matchedDetail && matchedDetail.configured && (
        <RouteAllocationModal
          coreId={matchedDetail.core_id}
          coreName={matchedDetail.name || matchedDetail.core_id}
          slots={matchedDetail.config_summary?.slots ?? []}
          initialStrategy={matchedDetail.config_summary?.allocation_strategy ?? "fixed_slot_with_fallback"}
          privacyMode={privacyMode}
          onApplied={async (result) => {
            setRouteAllocationModalOpen(false);
            const targetSummary = result.route_change_count > 0
              ? `${result.route_change_count} 处线路映射（涉及 ${result.updated_ports.length} 个端口）`
              : "线路策略配置";
            setActionNotice(formatRouteUpdateNotice(result, targetSummary));
            lastSelfRefreshAtRef.current = Date.now();
            await loadProxyState(matchedDetail.core_id, { silent: true });
            onNodesChanged?.();
          }}
          onClose={() => setRouteAllocationModalOpen(false)}
        />
      )}

      {bindingCancelConfirmOpen && matchedBindingJob && (
        <ConfirmModal
          title="确认取消端口绑定维护？"
          description={`核心：${selectedCoreLabel} (${matchedBindingJob.core_id})`}
          body={matchedBindingJob.state === "provisioning"
            ? "当前正在写入模拟器配置，取消维护将中止当前操作并进入「需要恢复」状态。"
            : "取消维护后将停止后续节点的写入任务，并恢复调度中心原运行状态。"}
          confirmText="确认取消维护"
          busy={busyAction === "binding_cancel"}
          onCancel={() => { if (busyAction !== "binding_cancel") setBindingCancelConfirmOpen(false); }}
          onConfirm={() => void confirmBindingCancel()}
        />
      )}
    </div>
  );
}

function ReceiverV2SourcePanels({
  lastRevokedSources,
  lastRevokedAt,
  syncedSources,
  lastSyncedAt,
  canRevoke,
  revokeDisabledReason,
  busy,
  privacyMode,
  onRequestRevoke,
}: {
  lastRevokedSources: Record<string, string> | null;
  lastRevokedAt: string | null;
  syncedSources: Record<string, string> | null;
  lastSyncedAt: number | null;
  canRevoke: boolean;
  revokeDisabledReason: string;
  busy: boolean;
  privacyMode: boolean;
  onRequestRevoke: (sourceId: string) => void;
}) {
  const revokedEntries = sortedSourceEntries(lastRevokedSources);
  const syncedEntries = sortedSourceEntries(syncedSources);

  return (
    <div className="proxy-v2-sources-wrap">
      {revokedEntries !== null && (
        <div className="proxy-source-group is-revoked">
          <div className="proxy-source-group-head">
            <span className="proxy-source-kind-tag is-revoked mono">最新撤销回执</span>
            <span className="proxy-source-time mono tabular-nums">
              {lastRevokedAt ? formatProxyIsoTime(lastRevokedAt) : "时间未知"}
            </span>
          </div>
          {revokedEntries.length === 0 ? (
            <span className="proxy-v2-muted mono">来源表为空</span>
          ) : (
            <div className="proxy-source-items">
              {revokedEntries.map(([sourceId, ip]) => (
                <div className="proxy-source-item" key={`revoked-${sourceId}`}>
                  <span className="proxy-source-item-id mono">{sourceId}</span>
                  <span className="proxy-source-item-ip mono tabular-nums">{maskProxyIp(ip, privacyMode)}</span>
                  <button
                    className="secondary-button proxy-source-revoke-btn"
                    type="button"
                    disabled={!canRevoke || busy}
                    title={canRevoke ? `撤销来源 ${sourceId}` : revokeDisabledReason}
                    onClick={() => onRequestRevoke(sourceId)}
                  >
                    撤销
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {syncedEntries !== null && (
        <div className="proxy-source-group is-synced">
          <div className="proxy-source-group-head">
            <span className="proxy-source-kind-tag mono">上次同步</span>
            <span className="proxy-source-time mono tabular-nums">
              {formatProxyUnixTime(lastSyncedAt)}
            </span>
          </div>
          {syncedEntries.length === 0 ? (
            <span className="proxy-v2-muted mono">来源表为空</span>
          ) : (
            <div className="proxy-source-items">
              {syncedEntries.map(([sourceId, ip]) => (
                <div className="proxy-source-item" key={`synced-${sourceId}`}>
                  <span className="proxy-source-item-id mono">{sourceId}</span>
                  <span className="proxy-source-item-ip mono tabular-nums">{maskProxyIp(ip, privacyMode)}</span>
                  <button
                    className="secondary-button proxy-source-revoke-btn"
                    type="button"
                    disabled={!canRevoke || busy}
                    title={canRevoke ? `撤销来源 ${sourceId}` : revokeDisabledReason}
                    onClick={() => onRequestRevoke(sourceId)}
                  >
                    撤销
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function pickCoreId(cores: ProxyCoreOverview[], current: string): string {
  if (current && cores.some((item) => item.core_id === current)) {
    return current;
  }
  return cores.find((item) => item.configured)?.core_id ?? cores[0]?.core_id ?? "";
}
