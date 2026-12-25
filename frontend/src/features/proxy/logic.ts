import { HttpStatusError, isHttpStatusError } from "../../api";
import type {
  NodeInfo,
  NodeProxyInfo,
  ProxyBindingConflict,
  ProxyBindingJob,
  ProxyBindingRoutesResponse,
  ProxyCoreDetailResponse,
  ProxyCoreOverview,
  ProxyCoreRuntimeInfo,
  ProxyDisableEgressPayload,
  ProxyEgressHealthState,
  ProxyEgressHealthSummary,
  ProxyEgressStatus,
  ProxyEgressTrafficStats,
  ProxyLineMetricItem,
  ProxyReceiverBoundCore,
  ProxyReceiverConfig,
  ProxyReceiverOverview,
  ProxyReceiverTransport,
  ProxyRestartPayload,
  ProxyRevokeSourceResponse,
  ProxySlotBindingConfig,
  ProxyWindowKey,
  ProxyWindowMetrics,
} from "../../types";
import { formatDateTime, formatDuration } from "../../utils";
import {
  collectNodeProxyEgressOptions as collectSharedNodeProxyEgressOptions,
  formatNodeProxyBadge,
  formatNodeProxyEgressOptionLabel,
  formatProxyHealthReason,
  isNodeProxyUnavailableOrOffline,
  nodeProxyHealthLabel,
  nodeProxyMatchesEgressId,
  nodeProxyMatchesEgressName,
  nodeProxyMatchesSearchQuery,
  type NodeProxyEgressOption,
} from "../nodes/logic";
import { maskIpsInText } from "../shared/privacy";
import { extractErrorMessage } from "../settings/logic";
import { DDNS_SOURCE_ID_PATTERN, isValidDdnsSourceId } from "../settings/proxyLogic";

export {
  collectSharedNodeProxyEgressOptions as collectProxyNodeEgressFilterOptions,
  DDNS_SOURCE_ID_PATTERN,
  formatNodeProxyEgressOptionLabel,
  isValidDdnsSourceId,
  maskIpsInText,
  type NodeProxyEgressOption,
};

export function resolveReceiverTransport(value: unknown): ProxyReceiverTransport {
  return value === "tcp" ? "tcp" : "http";
}

export function formatReceiverTransportLabel(transport: ProxyReceiverTransport): string {
  return transport === "tcp" ? "明文 TCP" : "HTTP";
}

export function formatReceiverTransportTag(transport: ProxyReceiverTransport): string {
  return transport === "tcp" ? "TCP" : "HTTP";
}

export function isBindingPreviewHostStale(
  ssHost: string,
  lastPreviewHost: string | null | undefined,
): boolean {
  return ssHost.trim() !== (lastPreviewHost ?? "");
}

export type ProxyStatusTone = "green" | "yellow" | "orange" | "red" | "gray";

export const PROXY_WINDOW_KEYS: ProxyWindowKey[] = ["10m", "1h", "24h", "7d"];

export const DISABLE_DURATION_PRESETS = [
  { id: "1h", label: "1 小时", seconds: 3600 },
  { id: "6h", label: "6 小时", seconds: 21600 },
  { id: "12h", label: "12 小时", seconds: 43200 },
  { id: "24h", label: "24 小时", seconds: 86400 },
  { id: "forever", label: "永久", seconds: null },
  { id: "custom", label: "自定义", seconds: null },
] as const;

export type DisableDurationPresetId = (typeof DISABLE_DURATION_PRESETS)[number]["id"];

const RESTART_FIELD_LABELS: Record<string, string> = {
  "shadowsocks.listen_host": "监听地址",
  "shadowsocks.listen_port_start": "起始端口",
  "shadowsocks.listen_port_end": "结束端口",
  "shadowsocks.method": "加密方式",
  "shadowsocks.password": "Shadowsocks 密码",
  "proxy_defaults.listen_backlog": "监听 Backlog",
};

export function proxyGatewayStateMeta(
  core: Pick<ProxyCoreOverview, "configured" | "proxy_gateway_supported" | "core_online" | "gateway_state">,
): { label: string; tone: ProxyStatusTone } {
  if (!core.configured) return { label: "未配置", tone: "gray" };
  if (!core.proxy_gateway_supported) return { label: "不支持", tone: "gray" };
  if (!core.core_online) return { label: "离线", tone: "red" };
  switch (core.gateway_state) {
    case "running":
      return { label: "运行中", tone: "green" };
    case "disabled":
      return { label: "已停用", tone: "gray" };
    case "starting":
      return { label: "启动中", tone: "orange" };
    case "error":
      return { label: "异常", tone: "red" };
    case "offline":
      return { label: "离线", tone: "red" };
    default:
      return { label: core.gateway_state || "未知", tone: "yellow" };
  }
}

export function proxySnapshotGatewayLabel(gatewayState: string): string {
  switch (gatewayState) {
    case "running":
      return "运行中";
    case "disabled":
      return "已停用";
    case "starting":
      return "启动中";
    case "error":
      return "异常";
    case "offline":
      return "离线";
    case "not_configured":
      return "未配置";
    default:
      return gatewayState || "未知";
  }
}

export function proxyDdnsStateMeta(state: string): { label: string; tone: ProxyStatusTone } {
  switch (state) {
    case "synced":
      return { label: "已同步", tone: "green" };
    case "pending":
      return { label: "等待同步", tone: "yellow" };
    case "error":
      return { label: "异常", tone: "red" };
    case "disabled":
      return { label: "已关闭", tone: "gray" };
    default:
      return { label: state || "未知", tone: "gray" };
  }
}

export function proxyAllocationStrategyLabel(strategy: string | null | undefined): string {
  if (strategy === "explicit_only") return "仅显式绑定";
  if (strategy === "legacy_modulo") return "旧版取模 (legacy_modulo)";
  if (strategy === "fixed_slot_with_fallback") return "固定槽位防漂移";
  return strategy || "—";
}

export function formatRestartFieldLabel(field: string): string {
  const friendly = RESTART_FIELD_LABELS[field];
  return friendly ? `${friendly} (${field})` : field;
}

export function formatProxyUnixTime(unixSeconds: number | null | undefined): string {
  if (unixSeconds === null || unixSeconds === undefined || !Number.isFinite(unixSeconds)) {
    return "无";
  }
  return new Date(unixSeconds * 1000).toLocaleString("zh-CN", { hour12: false });
}

export function formatProxyClockFromUnix(unixSeconds: number | null | undefined): string {
  if (unixSeconds === null || unixSeconds === undefined || !Number.isFinite(unixSeconds)) {
    return "—";
  }
  return new Date(unixSeconds * 1000).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatProxyIsoTime(iso: string | null | undefined): string {
  return formatDateTime(iso);
}

export function formatProxyDurationLeft(untilUnixSeconds: number | null | undefined, nowMs = Date.now()): string {
  if (untilUnixSeconds === null || untilUnixSeconds === undefined || !Number.isFinite(untilUnixSeconds)) {
    return "永久";
  }
  const remainingSeconds = Math.floor(untilUnixSeconds - nowMs / 1000);
  if (remainingSeconds <= 0) {
    return "即将自动恢复";
  }
  return `${formatDuration(remainingSeconds)}后恢复`;
}

export function formatProxyRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) {
    return "—";
  }
  return Number.isInteger(rate) ? `${rate}%` : `${rate.toFixed(1)}%`;
}

export function formatProxyLatency(ms: number | null | undefined, compact = false): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) {
    return "—";
  }
  const num = ms < 10 ? ms.toFixed(1) : String(Math.round(ms));
  return compact ? `${num}ms` : `${num} ms`;
}

export function maskProxyIp(ip: string | null | undefined, privacyMode: boolean): string {
  if (!ip) return "未获取";
  return privacyMode ? "•••.•••.•••.•••" : ip;
}

export function maskProxyHost(host: string | null | undefined, privacyMode: boolean): string {
  if (!host) return "—";
  return privacyMode ? "•••" : host;
}

export function formatEgressAddress(egress: ProxyEgressStatus, privacyMode: boolean): string {
  if (egress.egress_type === "direct") {
    const localHost = egress.local_host || "0.0.0.0";
    return privacyMode && localHost !== "0.0.0.0" ? "本机直连 (•••)" : `本机 ${localHost}`;
  }
  const host = maskProxyHost(egress.host, privacyMode);
  return egress.port !== undefined ? `${host}:${egress.port}` : host;
}

export function maskProxyEndpoint(endpoint: string | null | undefined, privacyMode: boolean): string {
  if (!endpoint) return "—";
  if (!privacyMode) return endpoint;
  try {
    const parsed = new URL(endpoint);
    return `${parsed.protocol}//•••${parsed.port ? `:${parsed.port}` : ""}${parsed.pathname}`;
  } catch {
    return "•••";
  }
}

const EGRESS_ERROR_STAGE_LABELS: Record<string, string> = {
  config_missing: "配置缺失",
  connect: "建连阶段",
  socks5_auth: "SOCKS5 认证",
  timeout: "TCP 超时",
  tcp_probe: "TCP 校验",
  udp_associate: "UDP 协商",
  udp_probe: "UDP 校验",
  udp_timeout: "UDP 超时",
};

export function formatProxyErrorStage(stage: string | null | undefined): string | null {
  const trimmed = typeof stage === "string" ? stage.trim() : "";
  if (!trimmed) return null;
  return EGRESS_ERROR_STAGE_LABELS[trimmed] ?? trimmed;
}

export function formatProxyEgressHealthKpi(health: ProxyEgressHealthSummary): {
  primaryValue: string;
  subText: string;
  tone: "normal" | "warn" | "alert";
} {
  const denominator = health.monitored_total ?? health.total;
  const degraded = health.degraded ?? 0;
  const unmonitored = health.unmonitored ?? 0;
  const parts = [
    `退化 ${degraded}`,
    `异常 ${health.unhealthy}`,
    `禁用 ${health.disabled}`,
    `未监测 ${unmonitored}`,
  ];
  if (health.unknown > 0) {
    parts.push(`未知 ${health.unknown}`);
  }
  const tone = health.unhealthy > 0 ? "alert" : degraded > 0 ? "warn" : "normal";
  return {
    primaryValue: `${health.healthy} / ${denominator}`,
    subText: parts.join(" · "),
    tone,
  };
}

export type EgressHealthMeta = {
  state: ProxyEgressHealthState;
  tone: ProxyStatusTone;
  label: string;
  reasonText: string | null;
};

export function resolveEgressHealthMeta(
  egress: Pick<
    ProxyEgressStatus,
    | "egress_type"
    | "monitored"
    | "health_state"
    | "health_reason"
    | "sample_stale"
    | "consecutive_failures"
    | "last_ok"
    | "last_udp_ok"
    | "disabled"
    | "manual_disabled"
    | "auto_disabled"
  >,
  privacyMode = false,
): EgressHealthMeta {
  if (egress.disabled || egress.manual_disabled || egress.auto_disabled || egress.health_state === "disabled") {
    return {
      state: "disabled",
      tone: "gray",
      label: "已禁用",
      reasonText: null,
    };
  }

  let state: ProxyEgressHealthState;
  if (
    egress.health_state === "healthy"
    || egress.health_state === "degraded"
    || egress.health_state === "unhealthy"
    || egress.health_state === "unknown"
    || egress.health_state === "unmonitored"
  ) {
    state = egress.health_state;
  } else if (egress.last_ok === true) {
    state = "healthy";
  } else if (egress.last_ok === false) {
    state = "unhealthy";
  } else if (egress.egress_type === "direct" && egress.monitored !== true) {
    state = "unmonitored";
  } else {
    state = "unknown";
  }

  if (state === "healthy") {
    return { state, tone: "green", label: "健康", reasonText: null };
  }
  if (state === "degraded") {
    const consecutiveFailures = egress.consecutive_failures
      ?? (egress.health_reason === "consecutive_tcp_failures" ? 2 : null);
    const reasonText = formatProxyHealthReason(egress.health_reason, {
      consecutiveFailures,
      privacyMode,
    }) ?? (egress.last_udp_ok === false ? "UDP 探测异常" : "状态波动");
    return { state, tone: "yellow", label: "退化", reasonText };
  }
  if (state === "unhealthy") {
    const reasonText = formatProxyHealthReason(egress.health_reason, {
      consecutiveFailures: egress.consecutive_failures,
      privacyMode,
    });
    return { state, tone: "red", label: "异常", reasonText };
  }
  if (state === "unmonitored") {
    return { state, tone: "gray", label: "未监测", reasonText: null };
  }
  if (egress.sample_stale || egress.health_reason === "sample_stale") {
    return { state: "unknown", tone: "gray", label: "样本过期", reasonText: null };
  }
  if (egress.health_reason === "probe_config_incomplete") {
    return { state: "unknown", tone: "gray", label: "配置缺失", reasonText: null };
  }
  return { state: "unknown", tone: "gray", label: "待探测", reasonText: null };
}

export type EgressTrafficSummary = {
  hasTraffic: boolean;
  latencyLabel: string;
  failRateLabel: string;
  countLabel: string;
  isHighFailure: boolean;
  title: string;
};

export function formatProxyWindowSampleCount(
  stat: Pick<ProxyWindowMetrics, "samples" | "ok_samples"> | null | undefined,
): string {
  if (!stat || stat.samples <= 0) {
    return "0 样本";
  }
  return stat.ok_samples != null ? `${stat.ok_samples}/${stat.samples}` : `n=${stat.samples}`;
}

export function formatEgressTrafficSummary(
  traffic: ProxyEgressTrafficStats | null | undefined,
): EgressTrafficSummary {
  if (!traffic || !Number.isFinite(traffic.tcp_connect_total) || traffic.tcp_connect_total <= 0) {
    return {
      hasTraffic: false,
      latencyLabel: "暂无流量",
      failRateLabel: "",
      countLabel: "",
      isHighFailure: false,
      title: "近 10m 经该出口的端到端真实 TCP 建连（含代理握手，与主动出站测速分开）：暂无流量",
    };
  }
  const hasP95 =
    traffic.tcp_connect_ok >= 5
    && traffic.tcp_connect_p95_ms !== null
    && Number.isFinite(traffic.tcp_connect_p95_ms);
  const latencyLabel = hasP95
    ? `P95 ${formatProxyLatency(traffic.tcp_connect_p95_ms, true)}`
    : traffic.tcp_connect_avg_ms !== null && Number.isFinite(traffic.tcp_connect_avg_ms)
      ? `均 ${formatProxyLatency(traffic.tcp_connect_avg_ms, true)}`
      : "延迟 —";
  const failRate = traffic.tcp_connect_fail_rate;
  const failRateLabel = `失败率 ${formatProxyRate(failRate)}`;
  const isHighFailure = failRate !== null && Number.isFinite(failRate) && failRate > 5;
  const countLabel = `${traffic.tcp_connect_total} 次`;
  const detailParts = [
    `近 10m 经该出口的端到端真实 TCP 建连（含代理握手，与主动出站测速分开）共 ${traffic.tcp_connect_total} 次（成功 ${traffic.tcp_connect_ok} / 超时 ${traffic.tcp_connect_timeout} / 失败 ${traffic.tcp_connect_error}）`,
  ];
  if (traffic.tcp_connect_p50_ms !== null && Number.isFinite(traffic.tcp_connect_p50_ms)) {
    detailParts.push(`P50 ${formatProxyLatency(traffic.tcp_connect_p50_ms, true)}`);
  }
  if (traffic.tcp_connect_p95_ms !== null && Number.isFinite(traffic.tcp_connect_p95_ms)) {
    detailParts.push(`P95 ${formatProxyLatency(traffic.tcp_connect_p95_ms, true)}`);
  }
  return {
    hasTraffic: true,
    latencyLabel,
    failRateLabel,
    countLabel,
    isHighFailure,
    title: detailParts.join(" · "),
  };
}

export type ProbeRoundStatus = "completed" | "restarted" | "pending";

export function resolveProbeExpectedInstanceId(
  responseInstanceId: string | null | undefined,
  runtimeInstanceId: string | null | undefined,
): string | null {
  return normalizeRestartToken(responseInstanceId) ?? normalizeRestartToken(runtimeInstanceId);
}

export function evaluateProbeRoundStatus(
  runtime: Pick<ProxyCoreRuntimeInfo, "instance_id" | "monitor_probe_round"> | null | undefined,
  targetRound: number,
  expectedInstanceId: string | null | undefined,
): ProbeRoundStatus {
  const expectedId = normalizeRestartToken(expectedInstanceId);
  if (!runtime || expectedId === null || typeof targetRound !== "number" || !Number.isFinite(targetRound)) {
    return "pending";
  }
  const currentId = normalizeRestartToken(runtime.instance_id);
  if (currentId !== null && currentId !== expectedId) {
    return "restarted";
  }
  if (currentId !== expectedId) {
    return "pending";
  }
  const round = runtime.monitor_probe_round;
  if (typeof round === "number" && Number.isFinite(round) && round >= targetRound) {
    return "completed";
  }
  return "pending";
}

export function isProbeRoundCompleted(
  runtime: Pick<ProxyCoreRuntimeInfo, "instance_id" | "monitor_probe_round"> | null | undefined,
  targetRound: number,
  expectedInstanceId: string | null | undefined,
): boolean {
  return evaluateProbeRoundStatus(runtime, targetRound, expectedInstanceId) === "completed";
}

export function canPerformProxyWriteActions(
  detail: Pick<ProxyCoreOverview, "configured" | "proxy_gateway_supported" | "core_online"> | null | undefined,
): boolean {
  return Boolean(detail && detail.configured && detail.proxy_gateway_supported && detail.core_online);
}

export type ProxyRestartModalSnapshot = {
  coreId: string;
  coreName: string;
  expectedInstanceId: string | null;
  targetConfigVersion: string | null;
  restartRequiredFields: string[];
  codeUpdatePending: boolean;
  canSubmit: boolean;
};

function normalizeRestartToken(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

export function createRestartModalSnapshot(
  detail: Pick<ProxyCoreDetailResponse, "core_id" | "name" | "code_update_pending" | "runtime">,
): ProxyRestartModalSnapshot {
  const expectedInstanceId = normalizeRestartToken(detail.runtime?.instance_id);
  const targetConfigVersion = normalizeRestartToken(detail.runtime?.desired_config_version);
  return {
    coreId: detail.core_id,
    coreName: detail.name || detail.core_id,
    expectedInstanceId,
    targetConfigVersion,
    restartRequiredFields: [...(detail.runtime?.restart_required_fields ?? [])],
    codeUpdatePending: Boolean(detail.code_update_pending),
    canSubmit: Boolean(expectedInstanceId && targetConfigVersion),
  };
}

export function isRestartSnapshotStale(
  snapshot: ProxyRestartModalSnapshot | null | undefined,
  latestDetail: Pick<ProxyCoreDetailResponse, "core_id" | "runtime"> | null | undefined,
): boolean {
  if (!snapshot || !latestDetail) return false;
  if (latestDetail.core_id !== snapshot.coreId) return false;
  const latestInstanceId = normalizeRestartToken(latestDetail.runtime?.instance_id);
  const latestDesiredVersion = normalizeRestartToken(latestDetail.runtime?.desired_config_version);
  return (
    latestInstanceId !== snapshot.expectedInstanceId
    || latestDesiredVersion !== snapshot.targetConfigVersion
  );
}

export function buildRestartPayload(
  source: ProxyRestartModalSnapshot | Pick<ProxyCoreDetailResponse, "runtime">,
): ProxyRestartPayload | null {
  const expectedInstanceId = "expectedInstanceId" in source
    ? normalizeRestartToken(source.expectedInstanceId)
    : normalizeRestartToken(source.runtime?.instance_id);
  const targetConfigVersion = "targetConfigVersion" in source
    ? normalizeRestartToken(source.targetConfigVersion)
    : normalizeRestartToken(source.runtime?.desired_config_version);
  if (!expectedInstanceId || !targetConfigVersion) {
    return null;
  }
  return {
    expected_instance_id: expectedInstanceId,
    target_config_version: targetConfigVersion,
  };
}

export function buildDisableEgressPayload(
  preset: DisableDurationPresetId,
  customMinutesInput: string,
  reason: string,
): { ok: true; payload: ProxyDisableEgressPayload } | { ok: false; error: string } {
  let durationSeconds: number | null = null;
  if (preset === "custom") {
    const minutes = Number(customMinutesInput.trim());
    if (!Number.isFinite(minutes) || minutes <= 0) {
      return { ok: false, error: "自定义禁用时长必须大于 0 分钟" };
    }
    durationSeconds = Math.round(minutes * 60);
    if (durationSeconds <= 0) {
      return { ok: false, error: "自定义禁用时长必须大于 0 秒" };
    }
  } else {
    const found = DISABLE_DURATION_PRESETS.find((item) => item.id === preset);
    durationSeconds = found?.seconds ?? null;
  }
  return {
    ok: true,
    payload: {
      duration_seconds: durationSeconds,
      reason: reason.trim(),
    },
  };
}

export function resolveReleaseDefaultTarget(egress: ProxyEgressStatus): "manual" | "auto" | "all" {
  if (egress.manual_disabled && egress.auto_disabled) return "all";
  if (egress.manual_disabled) return "manual";
  if (egress.auto_disabled) return "auto";
  return "all";
}

export type ProxyReceiverDisplayRow = {
  id: string;
  name: string;
  protocolVersion: 1 | 2;
  transport: ProxyReceiverTransport;
  config: ProxyReceiverConfig | null;
  status: string;
  endpoint: string | null;
  syncedIp: string | null;
  lastSyncedAt: number | null;
  lastError: string | null;
  activeSources: Record<string, string> | null;
  lastRevokedSources: Record<string, string> | null;
  lastRevokedAt: string | null;
  canExport: boolean;
  exportDisabledReason: string;
  canRevoke: boolean;
  revokeDisabledReason: string;
};

export function getReceiverRevokeCapability(
  receiver: {
    protocol_version?: number;
    host?: string | null;
    ddns_api_port_wan?: number | null;
    token_configured?: boolean | null;
  } | null | undefined,
): { canRevoke: boolean; reason: string } {
  if (!receiver) {
    return { canRevoke: false, reason: "未关联可用 Receiver 配置" };
  }
  if (receiver.protocol_version !== 2) {
    return { canRevoke: false, reason: "仅 v2 Receiver 支持撤销来源" };
  }
  const missing: string[] = [];
  if (!(receiver.host ?? "").trim()) missing.push("主机地址");
  if (receiver.ddns_api_port_wan === null || receiver.ddns_api_port_wan === undefined) {
    missing.push("WAN API 端口");
  }
  if (!receiver.token_configured) missing.push("DDNS Token");
  if (missing.length > 0) {
    return { canRevoke: false, reason: `缺少 ${missing.join("、")}，无法执行撤销` };
  }
  return { canRevoke: true, reason: "" };
}

export function formatReceiverWanAddress(
  host: string | null | undefined,
  wanPort: number | null | undefined,
  privacyMode: boolean,
): string {
  const trimmedHost = (host ?? "").trim();
  const maskedHost = trimmedHost ? maskProxyHost(trimmedHost, privacyMode) : "未配置主机";
  if (wanPort === null || wanPort === undefined || !Number.isFinite(wanPort)) {
    return `${maskedHost}:未设端口`;
  }
  return `${maskedHost}:${wanPort}`;
}

export function sortedSourceEntries(
  sources: Record<string, string> | null | undefined,
): Array<[string, string]> | null {
  if (!sources || typeof sources !== "object") return null;
  return Object.entries(sources).sort(([left], [right]) => left.localeCompare(right));
}

export function validateRevokeSourceId(
  input: string,
): { ok: true; sourceId: string } | { ok: false; error: string } {
  const trimmed = input.trim();
  if (!trimmed) {
    return { ok: false, error: "请输入要撤销的 source_id" };
  }
  if (!isValidDdnsSourceId(trimmed)) {
    return {
      ok: false,
      error: "source_id 须以字母开头，仅含字母、数字、_ 或 -，长度不超过 64",
    };
  }
  return { ok: true, sourceId: trimmed };
}

export type ProxyRevokeModalSnapshot = {
  receiverId: string;
  receiverName: string;
  sourceId: string;
  activeBoundCoreNames: string[];
};

export function createRevokeSourceSnapshot(
  receiver: Pick<ProxyReceiverOverview, "id" | "name"> & {
    bound_ddns_cores?: readonly ProxyReceiverBoundCore[];
  },
  sourceId: string,
): ProxyRevokeModalSnapshot {
  const normalizedSourceId = sourceId.trim();
  const activeBoundCoreNames = (receiver.bound_ddns_cores ?? [])
    .filter((core) => core.enabled && core.source_id === normalizedSourceId)
    .map((core) => {
      const label = (core.name ?? "").trim();
      return label && label !== core.core_id ? `${label} (${core.core_id})` : core.core_id;
    });
  return {
    receiverId: receiver.id,
    receiverName: (receiver.name ?? "").trim() || receiver.id,
    sourceId: normalizedSourceId,
    activeBoundCoreNames,
  };
}

export function applyRevokeResultToReceivers(
  receivers: readonly ProxyReceiverOverview[],
  result: Pick<ProxyRevokeSourceResponse, "receiver_id" | "sources">,
  revokedAt: string,
): ProxyReceiverOverview[] {
  return receivers.map((item) => (
    item.id === result.receiver_id
      ? { ...item, last_revoked_sources: { ...result.sources }, last_revoked_at: revokedAt }
      : item
  ));
}

export function applyRevokeResultToDetail(
  detail: ProxyCoreDetailResponse | null,
  result: Pick<ProxyRevokeSourceResponse, "receiver_id" | "sources">,
  revokedAt: string,
): ProxyCoreDetailResponse | null {
  if (!detail?.ddns?.receivers?.[result.receiver_id]) return detail;
  const current = detail.ddns.receivers[result.receiver_id];
  return {
    ...detail,
    ddns: {
      ...detail.ddns,
      receivers: {
        ...detail.ddns.receivers,
        [result.receiver_id]: {
          ...current,
          last_revoked_sources: { ...result.sources },
          last_revoked_at: revokedAt,
        },
      },
    },
  };
}

export function formatRevokeSuccessNotice(
  receiverName: string,
  result: Pick<ProxyRevokeSourceResponse, "source_id" | "changed" | "sources">,
  privacyMode: boolean,
): string {
  const safeName = maskIpsInText(receiverName, privacyMode);
  const statusText = result.changed ? "已移除" : "来源本就不存在（幂等确认）";
  const count = Object.keys(result.sources ?? {}).length;
  return `已从 ${safeName} 撤销来源 ${result.source_id}：${statusText}（当前回执剩余 ${count} 个来源）。`;
}

function errorHttpStatus(err: unknown): number | null {
  for (const code of [503, 502, 422, 409, 404]) {
    if (isHttpStatusError(err, code)) return code;
  }
  if (err && typeof err === "object" && "status" in err && typeof (err as { status?: unknown }).status === "number") {
    return (err as { status: number }).status;
  }
  return null;
}

export function formatRevokeErrorMessage(err: unknown, privacyMode: boolean): string {
  const status = errorHttpStatus(err);
  const raw = extractProxyErrorMessage(err);
  const isTimeout =
    (err instanceof Error && err.name === "TimeoutError")
    || /timed?\s*out|timeout|idempotent|请求超时/i.test(raw);
  if ((status === 503 || status === null) && isTimeout) {
    return "请求超时，远端可能已提交变更，可安全重试撤销";
  }
  if (status === 503) {
    return maskIpsInText(raw ? `无法连接到 Receiver：${raw}` : "无法连接到 Receiver，请检查网络与端口配置", privacyMode);
  }
  if (status === 409) {
    return maskIpsInText(raw ? `当前 Receiver 不支持撤销（${raw}）` : "v1 Receiver 不支持撤销来源", privacyMode);
  }
  if (status === 422) {
    return maskIpsInText(raw ? `参数或 Receiver 配置不完整：${raw}` : "请求参数或 Receiver 配置不完整", privacyMode);
  }
  if (status === 502) {
    return maskIpsInText(raw ? `远端 Receiver 返回异常：${raw}` : "远端 Receiver 返回异常", privacyMode);
  }
  return maskIpsInText(raw || "撤销来源失败", privacyMode);
}

export function resolveReceiverRows(
  detail: ProxyCoreDetailResponse,
  overviewReceivers: readonly ProxyReceiverOverview[] = [],
): ProxyReceiverDisplayRow[] {
  const rows: ProxyReceiverDisplayRow[] = [];
  const seen = new Set<string>();
  const runtimeById = detail.ddns?.receivers ?? {};
  const overviewById = new Map(overviewReceivers.map((item) => [item.id, item]));

  for (const receiver of detail.receivers ?? []) {
    seen.add(receiver.id);
    const runtime = runtimeById[receiver.id];
    const overview = overviewById.get(receiver.id);
    const protocolVersion: 1 | 2 = (runtime?.protocol_version ?? receiver.protocol_version ?? overview?.protocol_version) === 2
      ? 2
      : 1;
    const transport: ProxyReceiverTransport = resolveReceiverTransport(
      receiver.transport ?? overview?.transport ?? (runtime?.endpoint?.startsWith("tcp://") ? "tcp" : "http"),
    );
    const hasPort = receiver.ddns_api_port_lan !== null && receiver.ddns_api_port_lan !== undefined;
    const hasToken = Boolean(receiver.token_configured);
    const canExport = hasPort && hasToken;
    const exportDisabledReason = !hasPort && !hasToken
      ? "未配置 LAN API 端口与 DDNS Token"
      : !hasPort
        ? "未配置 LAN API 端口"
        : !hasToken
          ? "未配置 DDNS Token"
          : "";
    const revokeCap = getReceiverRevokeCapability({
      protocol_version: protocolVersion,
      host: receiver.host,
      ddns_api_port_wan: receiver.ddns_api_port_wan,
      token_configured: receiver.token_configured,
    });
    const fallbackEndpoint = receiver.ddns_api_port_wan
      ? transport === "tcp"
        ? `tcp://${receiver.host}:${receiver.ddns_api_port_wan}${protocolVersion === 2 ? "/v2" : ""}`
        : `http://${receiver.host}:${receiver.ddns_api_port_wan}${receiver.api_path}`
      : null;
    rows.push({
      id: receiver.id,
      name: runtime?.name || receiver.name || receiver.id,
      protocolVersion,
      transport,
      config: receiver,
      status: runtime?.status ?? (detail.ddns?.enabled ? "unreferenced" : "disabled"),
      endpoint: runtime?.endpoint ?? fallbackEndpoint,
      syncedIp: runtime?.synced_ip ?? null,
      lastSyncedAt: runtime?.last_synced_at ?? (protocolVersion === 2 ? overview?.last_synced_at ?? null : null),
      lastError: runtime?.last_error ?? null,
      activeSources: protocolVersion === 2
        ? (runtime?.active_sources !== undefined ? runtime.active_sources : (overview?.last_synced_sources ?? null))
        : null,
      lastRevokedSources: protocolVersion === 2
        ? (runtime?.last_revoked_sources !== undefined ? runtime.last_revoked_sources : (overview?.last_revoked_sources ?? null))
        : null,
      lastRevokedAt: protocolVersion === 2
        ? (runtime?.last_revoked_at !== undefined ? runtime.last_revoked_at : (overview?.last_revoked_at ?? null))
        : null,
      canExport,
      exportDisabledReason,
      canRevoke: revokeCap.canRevoke,
      revokeDisabledReason: revokeCap.reason,
    });
  }

  for (const [id, runtime] of Object.entries(runtimeById)) {
    if (seen.has(id)) continue;
    const overview = overviewById.get(id);
    const protocolVersion: 1 | 2 = (runtime.protocol_version ?? overview?.protocol_version) === 2 ? 2 : 1;
    const transport: ProxyReceiverTransport = resolveReceiverTransport(
      overview?.transport ?? (runtime.endpoint?.startsWith("tcp://") ? "tcp" : "http"),
    );
    const revokeCap = getReceiverRevokeCapability(overview ?? null);
    rows.push({
      id,
      name: runtime.name || id,
      protocolVersion,
      transport,
      config: null,
      status: runtime.status,
      endpoint: runtime.endpoint,
      syncedIp: runtime.synced_ip,
      lastSyncedAt: runtime.last_synced_at ?? (protocolVersion === 2 ? overview?.last_synced_at ?? null : null),
      lastError: runtime.last_error,
      activeSources: protocolVersion === 2
        ? (runtime.active_sources !== undefined ? runtime.active_sources : (overview?.last_synced_sources ?? null))
        : null,
      lastRevokedSources: protocolVersion === 2
        ? (runtime.last_revoked_sources !== undefined ? runtime.last_revoked_sources : (overview?.last_revoked_sources ?? null))
        : null,
      lastRevokedAt: protocolVersion === 2
        ? (runtime.last_revoked_at !== undefined ? runtime.last_revoked_at : (overview?.last_revoked_at ?? null))
        : null,
      canExport: false,
      exportDisabledReason: "未关联可用 Receiver 配置",
      canRevoke: revokeCap.canRevoke,
      revokeDisabledReason: revokeCap.reason,
    });
  }

  return rows;
}

export function collectRuntimeIssues(
  detail: Pick<ProxyCoreDetailResponse, "runtime"> | null | undefined,
  privacyMode: boolean,
): string[] {
  const issues: string[] = [];
  const runtime = detail?.runtime;
  if (!runtime) return issues;
  if (runtime.config_error) {
    issues.push(`配置同步异常：${maskIpsInText(runtime.config_error, privacyMode)}`);
  }
  if (runtime.control_error) {
    issues.push(`控制通道异常：${maskIpsInText(runtime.control_error, privacyMode)}`);
  }
  if (runtime.last_apply_error) {
    issues.push(`配置应用失败：${maskIpsInText(runtime.last_apply_error, privacyMode)}`);
  }
  if (runtime.last_error && runtime.last_error !== runtime.last_apply_error) {
    issues.push(`网关运行异常：${maskIpsInText(runtime.last_error, privacyMode)}`);
  }
  if (runtime.monitor_degraded) {
    const monitorError = runtime.monitor_error
      ? maskIpsInText(runtime.monitor_error, privacyMode)
      : "SQLite 暂时不可用，保留最近禁用集";
    issues.push(`监控存储降级：${monitorError}`);
  } else if (runtime.monitor_error) {
    issues.push(`监控运行异常：${maskIpsInText(runtime.monitor_error, privacyMode)}`);
  }
  return issues;
}

export function extractProxyErrorMessage(err: unknown): string {
  if (err instanceof Error) {
    return extractErrorMessage(err);
  }
  if (err && typeof err === "object" && "message" in err && typeof (err as { message?: unknown }).message === "string") {
    return extractErrorMessage(new Error((err as { message: string }).message));
  }
  return "操作失败";
}

export const PROXY_LINE_METRICS_DAY_PRESETS = [1, 3, 7, 14, 30] as const;

export type ProxyLineMetricsSortKey = "total" | "timeout" | "stuck_reboot" | "per_node";

export const BINDING_TERMINAL_STATES = new Set(["completed", "failed", "cancelled"]);

export function isBindingJobTerminal(state: string | null | undefined): boolean {
  return Boolean(state && BINDING_TERMINAL_STATES.has(state));
}

export function isBindingJobActive(job: Pick<ProxyBindingJob, "state"> | null | undefined): boolean {
  return Boolean(job && !isBindingJobTerminal(job.state));
}

export function bindingJobStateMeta(state: string | null | undefined): { label: string; tone: ProxyStatusTone } {
  switch (state) {
    case "preparing":
      return { label: "准备维护", tone: "orange" };
    case "running":
      return { label: "执行中", tone: "orange" };
    case "waiting_for_slot":
      return { label: "等待空位", tone: "yellow" };
    case "provisioning":
      return { label: "写入校验中", tone: "orange" };
    case "recovering":
      return { label: "正在恢复", tone: "orange" };
    case "recovery_required":
      return { label: "需要恢复", tone: "red" };
    case "completed":
      return { label: "已完成", tone: "green" };
    case "failed":
      return { label: "存在失败", tone: "red" };
    case "cancelled":
      return { label: "已取消", tone: "gray" };
    default:
      return { label: state || "未知状态", tone: "gray" };
  }
}

export function bindingRouteActionMeta(action: string): { label: string; tone: ProxyStatusTone } {
  switch (action) {
    case "assign":
      return { label: "新分配", tone: "green" };
    case "change":
      return { label: "变更 IP", tone: "orange" };
    case "keep":
      return { label: "保持", tone: "gray" };
    case "unassigned":
      return { label: "未分配", tone: "yellow" };
    default:
      return { label: action || "—", tone: "gray" };
  }
}

export function nodeSyncStateMeta(syncState: string | null | undefined): { label: string; tone: ProxyStatusTone } {
  switch (syncState) {
    case "synced":
      return { label: "已同步", tone: "green" };
    case "needs_sync":
      return { label: "需重同步", tone: "yellow" };
    case "unsynced":
    default:
      return { label: "未同步", tone: "gray" };
  }
}

export function formatBindingConflict(conflict: ProxyBindingConflict): string {
  switch (conflict.type) {
    case "duplicate_node_port":
      return `端口 :${conflict.port} 被多个节点重复绑定（节点 ${conflict.node_ids.join("、")}）`;
    case "manual_override":
      return `端口 :${conflict.port} 存在未绑定节点的槽位覆盖占用`;
    case "route_without_port":
      return `节点 #${conflict.node_id} 尚未绑定端口，无法分配线路`;
    case "unpinned_ports_on_explicit_switch": {
      const portsText = conflict.ports.map((port) => `:${port}`).join("、");
      const nodesText = conflict.node_ids.map((id) => `#${id}`).join("、");
      const detailParts = [
        portsText ? `端口 ${portsText}` : "",
        nodesText ? `节点 ${nodesText}` : "",
      ].filter(Boolean);
      const scope = detailParts.length > 0 ? `（${detailParts.join("；")}）` : "";
      return `切换为仅显式绑定前，仍有未固定线路的端口${scope}，请先批量分配固定线路`;
    }
    default:
      return "绑定方案存在冲突";
  }
}

export function formatRouteUpdateNotice(
  result: ProxyBindingRoutesResponse,
  targetLabel?: string,
): string {
  const cleanLabel = targetLabel?.trim();
  const savedPrefix = cleanLabel ? `${cleanLabel} 配置已保存` : "固定线路配置已保存";
  if (result.route_overrides_effective === false) {
    return `${savedPrefix}，但当前 Core 为旧版取模策略（legacy_modulo），固定线路覆盖尚未生效，需先切换为仅显式绑定。`;
  }
  if (result.gateway_applied === false) {
    return `${savedPrefix}，但代理网关当前离线或尚未确认应用，待网关同步后生效。`;
  }
  const tcpNotice = result.tcp_notice?.trim() ?? "";
  const effectiveLead = cleanLabel
    ? `${cleanLabel} 已热切换生效。`
    : `已热更新 ${result.route_change_count} 处线路映射（涉及 ${result.updated_ports.length} 个端口），已热切换生效。`;
  return tcpNotice ? `${effectiveLead}${tcpNotice}` : effectiveLead;
}

function readStructuredErrorDetail(err: unknown): unknown {
  if (err instanceof HttpStatusError && err.detail !== undefined) {
    return err.detail;
  }
  if (err instanceof Error) {
    try {
      const parsed = JSON.parse(err.message) as { detail?: unknown };
      return parsed && typeof parsed === "object" && "detail" in parsed ? parsed.detail : parsed;
    } catch {
      return undefined;
    }
  }
  return undefined;
}

const KNOWN_BINDING_ERROR_TRANSLATIONS: Array<[RegExp, string]> = [
  [/binding plan revision changed/i, "绑定方案已过期（节点或代理配置已变更），请重新预览后再提交"],
  [/Core has unfinished binding recovery/i, "Core 存在未完成的绑定恢复状态，请先执行恢复"],
  [/another binding operation is active/i, "当前已有另一个绑定或恢复任务正在进行"],
  [/proxy gateway is disabled/i, "代理网关处于停用状态，请先在设置中启用"],
  [/Core does not support Shadowsocks provisioning/i, "当前 Core 不支持 Shadowsocks 端口写入同步（或处于测试模式）"],
  [/ss_client_host and a Shadowsocks password are required/i, "请先设置模拟器连接地址（ss_client_host）和 Shadowsocks 密码"],
  [/ss_client_host must be a hostname or a non-loopback, non-wildcard IP address/i, "模拟器连接地址不能使用 0.0.0.0、127.0.0.1、localhost、::、::1 等不可直连地址"],
  [/Core is offline/i, "Core 当前离线，请先确认 Core Agent 在线"],
  [/Core did not acknowledge the binding preflight/i, "Core 未响应绑定预检，请检查连接后重试"],
  [/maintenance admission did not settle/i, "等待调度中心进入维护状态超时，请稍后或检查恢复状态"],
  [/proxy binding maintenance is active/i, "端口绑定维护正在进行中，暂不允许冲突操作"],
  [/binding job is not waiting for a slot/i, "当前任务未处于等待空位状态，无需复检"],
  [/no cancellable binding job/i, "当前没有可取消的端口绑定任务"],
  [/Core recovery could not be confirmed/i, "Core 尚未确认实例退出或开机脚本恢复"],
  [/binding recovery is still required/i, "Core 仍处于待恢复状态，请检查报错或脚本文件后重试"],
  [/use bindings\/routes for a route-only update/i, "纯改线请使用「线路分配」热更新通道"],
  [/bindings\/routes accepts only route changes/i, "线路热更新接口仅支持线路调整"],
  [/ports_only cannot switch allocation_strategy to explicit_only/i, "仅分配端口（ports_only）时不支持切换为仅显式绑定策略，请同时分配固定线路或保持当前策略"],
  [/line override must reference an enabled slot/i, "手动选择的线路必须是已启用的槽位"],
  [/route changes must reference selected nodes/i, "改线节点不在本次预览目标范围内"],
  [/binding plan references an unknown node/i, "绑定方案引用了不存在的节点，请刷新后重试"],
];

function translateBindingErrorText(text: string): string {
  for (const [pattern, replacement] of KNOWN_BINDING_ERROR_TRANSLATIONS) {
    if (pattern.test(text)) return replacement;
  }
  return text;
}

export function formatBindingErrorMessage(err: unknown, privacyMode: boolean): string {
  const detail = readStructuredErrorDetail(err);
  let formatted = "";

  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const obj = detail as {
      message?: unknown;
      conflicts?: unknown;
      port_shortage?: unknown;
      suggested_port_end?: unknown;
      errors?: unknown;
    };
    const parts: string[] = [];
    const shortage = typeof obj.port_shortage === "number" ? obj.port_shortage : 0;
    const suggestedEnd = typeof obj.suggested_port_end === "number" ? obj.suggested_port_end : null;
    if (shortage > 0) {
      parts.push(
        `监听端口不足（缺少 ${shortage} 个端口${suggestedEnd ? `，建议将结束端口调整至 ${suggestedEnd}` : ""}）`,
      );
    }
    if (Array.isArray(obj.conflicts) && obj.conflicts.length > 0) {
      const conflictTexts = obj.conflicts
        .filter((item): item is ProxyBindingConflict => Boolean(item && typeof item === "object" && "type" in item))
        .map(formatBindingConflict);
      if (conflictTexts.length > 0) {
        parts.push(...conflictTexts);
      }
    }
    if (Array.isArray(obj.errors) && obj.errors.length > 0) {
      const recordErrors = obj.errors.map((item) => String(item)).filter(Boolean);
      if (recordErrors.length > 0) {
        parts.push(`开机脚本校验异常：${recordErrors.join("；")}`);
      }
    }
    if (parts.length > 0) {
      formatted = parts.join("；");
    } else if (typeof obj.message === "string" && obj.message.trim()) {
      formatted = translateBindingErrorText(obj.message.trim());
    }
  } else if (Array.isArray(detail)) {
    const msgs = detail
      .map((item) => (item && typeof item === "object" && "msg" in item ? String((item as { msg: unknown }).msg) : String(item)))
      .filter(Boolean)
      .map(translateBindingErrorText);
    if (msgs.length > 0) formatted = msgs.join("；");
  } else if (typeof detail === "string" && detail.trim()) {
    formatted = translateBindingErrorText(detail.trim());
  }

  if (!formatted) {
    formatted = translateBindingErrorText(extractProxyErrorMessage(err));
  }
  return maskIpsInText(formatted, privacyMode);
}

export function computeBindingProgress(job: ProxyBindingJob): {
  total: number;
  done: number;
  succeeded: number;
  failed: number;
  percent: number;
} {
  const total = job.sync_target_node_ids.length;
  const done = job.results.length;
  const succeeded = job.results.filter((item) => item.ok).length;
  const failed = done - succeeded;
  const percent = total > 0
    ? Math.min(100, Math.round((done / total) * 100))
    : isBindingJobTerminal(job.state)
      ? 100
      : 0;
  return { total, done, succeeded, failed, percent };
}

export function filterSelectableSlotsForRoutes(
  slots: readonly ProxySlotBindingConfig[],
  includeDirect: boolean,
): ProxySlotBindingConfig[] {
  return slots.filter((slot) => slot.enabled && (slot.egress_type === "socks5" || includeDirect));
}

export function clampLineMetricsDays(value: number): number {
  if (!Number.isFinite(value)) return 7;
  return Math.max(1, Math.min(90, Math.trunc(value)));
}

export function sortProxyLineMetrics(
  lines: readonly ProxyLineMetricItem[],
  sortKey: ProxyLineMetricsSortKey,
): ProxyLineMetricItem[] {
  return [...lines].sort((left, right) => {
    if (sortKey === "timeout") {
      return (
        right.timeout_count - left.timeout_count
        || right.total_incidents - left.total_incidents
        || left.active_egress_id.localeCompare(right.active_egress_id)
      );
    }
    if (sortKey === "stuck_reboot") {
      return (
        right.stuck_reboot_count - left.stuck_reboot_count
        || right.total_incidents - left.total_incidents
        || left.active_egress_id.localeCompare(right.active_egress_id)
      );
    }
    if (sortKey === "per_node") {
      const leftRatio = left.incidents_per_bound_node ?? -1;
      const rightRatio = right.incidents_per_bound_node ?? -1;
      return (
        rightRatio - leftRatio
        || right.total_incidents - left.total_incidents
        || left.active_egress_id.localeCompare(right.active_egress_id)
      );
    }
    return (
      right.total_incidents - left.total_incidents
      || right.timeout_count - left.timeout_count
      || left.active_egress_id.localeCompare(right.active_egress_id)
    );
  });
}

export function formatIncidentsPerNode(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  const rounded = Math.round(value * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return rounded.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}

export function formatLineMetricName(
  line: Pick<ProxyLineMetricItem, "active_egress_id" | "is_unknown" | "egress_name">,
  privacyMode: boolean,
): string {
  if (line.is_unknown) return "未确认/未绑定";
  const raw = line.egress_name || line.active_egress_id || "未命名线路";
  return maskIpsInText(raw, privacyMode);
}

export const PROXY_NODES_COLLAPSED_LIMIT = 12;

export type ProxyNodeStatusFilter = "all" | "issue" | "pending_sync" | "unbound";

export type FilterProxyCoreNodesOptions = {
  statusFilter?: ProxyNodeStatusFilter;
  egressFilter?: string;
  egressIdFilter?: string;
  query?: string;
};

export function filterNodesByCore(nodes: readonly NodeInfo[], coreId: string): NodeInfo[] {
  return nodes
    .filter((node) => (node.core_id ?? "default") === coreId)
    .sort((left, right) => (left.node_id ?? left.index) - (right.node_id ?? right.index));
}

export function collectProxyNodeEgressOptions(coreNodes: readonly NodeInfo[]): string[] {
  const names = new Set<string>();
  for (const node of coreNodes) {
    const proxy = node.proxy;
    if (!proxy) continue;
    const pinned = (proxy.pinned_egress_name || proxy.pinned_egress_id || "").trim();
    const primary = (proxy.primary_egress_name || proxy.primary_egress_id || "").trim();
    const active = (proxy.active_egress_name || proxy.active_egress_id || "").trim();
    if (pinned) names.add(pinned);
    if (primary) names.add(primary);
    if (active) names.add(active);
  }
  return Array.from(names).sort((left, right) => left.localeCompare(right, "zh-CN"));
}

export function isProxyNodeIssue(node: NodeInfo): boolean {
  const proxy = node.proxy;
  if (!proxy) return false;
  return proxy.is_fallback || isNodeProxyUnavailableOrOffline(proxy);
}

export function isProxyNodePendingSync(node: NodeInfo): boolean {
  const proxy = node.proxy;
  if (!proxy) return false;
  return proxy.sync_state !== "synced";
}

export function nodeMatchesProxyCoreFilters(
  node: NodeInfo,
  options: FilterProxyCoreNodesOptions = {},
): boolean {
  const statusFilter = options.statusFilter ?? "all";
  const egressFilter = (options.egressFilter ?? "all").trim();
  const egressIdFilter = (options.egressIdFilter ?? "all").trim();
  const query = (options.query ?? "").trim().toLowerCase();

  if (statusFilter === "issue" && !isProxyNodeIssue(node)) return false;
  if (statusFilter === "pending_sync" && !isProxyNodePendingSync(node)) return false;
  if (statusFilter === "unbound" && node.proxy != null) return false;

  if (egressIdFilter && egressIdFilter !== "all") {
    const proxy = node.proxy;
    if (!proxy || !nodeProxyMatchesEgressId(proxy, egressIdFilter)) {
      return false;
    }
  } else if (egressFilter && egressFilter !== "all") {
    const proxy = node.proxy;
    if (!proxy || !nodeProxyMatchesEgressName(proxy, egressFilter)) {
      return false;
    }
  }

  if (!query) return true;
  const proxy = node.proxy;
  if (/^:\d+$/.test(query)) {
    const portPart = query.slice(1);
    return proxy != null && String(proxy.port).includes(portPart);
  }
  const nodeIdText = String(node.node_id ?? node.index);
  const proxyMatched = proxy != null && nodeProxyMatchesSearchQuery(proxy, query);
  return nodeIdText.includes(query)
    || `#${nodeIdText}`.includes(query)
    || node.name.toLowerCase().includes(query)
    || (node.node_key ?? "").toLowerCase().includes(query)
    || proxyMatched;
}

export function filterProxyCoreNodes(
  nodes: readonly NodeInfo[],
  coreId: string,
  options: FilterProxyCoreNodesOptions = {},
): NodeInfo[] {
  return filterNodesByCore(nodes, coreId).filter((node) => nodeMatchesProxyCoreFilters(node, options));
}

export function formatProxyNodePinnedLabel(
  proxy: NodeProxyInfo,
  privacyMode: boolean,
): { text: string; slotId: string | null; isPinned: boolean } {
  if (!proxy.pinned_slot_id) {
    return { text: "未固定", slotId: null, isPinned: false };
  }
  const raw = proxy.pinned_egress_name || proxy.pinned_egress_id || proxy.pinned_slot_id;
  return {
    text: maskIpsInText(raw, privacyMode),
    slotId: proxy.pinned_slot_id,
    isPinned: true,
  };
}

export function formatProxyNodeActiveRoute(
  proxy: NodeProxyInfo,
  privacyMode: boolean,
): {
  text: string;
  title: string;
  tone: "normal" | "warn" | "error" | "muted";
  squareTone: ProxyStatusTone;
  healthLabel: string;
} {
  const badge = formatNodeProxyBadge(proxy, privacyMode);
  const portPrefix = `:${proxy.port} · `;
  const text = badge.label.startsWith(portPrefix)
    ? badge.label.slice(portPrefix.length)
    : badge.label;
  return {
    text,
    title: badge.title,
    tone: badge.tone,
    squareTone: badge.squareTone,
    healthLabel: nodeProxyHealthLabel(proxy),
  };
}
