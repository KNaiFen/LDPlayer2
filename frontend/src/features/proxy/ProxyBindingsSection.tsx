import React from "react";
import { AlertTriangle, GitBranch, Link2, RefreshCw, ShieldAlert, XCircle } from "lucide-react";
import type { ProxyBindingJob, ProxyCoreDetailResponse } from "../../types";
import {
  bindingJobStateMeta,
  computeBindingProgress,
  isBindingJobActive,
  maskIpsInText,
  maskProxyHost,
  proxyAllocationStrategyLabel,
} from "./logic";

export function ProxyBindingsSection({
  detail,
  bindingJob,
  privacyMode,
  busyAction,
  onOpenSyncModal,
  onOpenRoutesModal,
  onRecover,
  onCancelJob,
}: {
  detail: ProxyCoreDetailResponse;
  bindingJob: ProxyBindingJob | null;
  privacyMode: boolean;
  busyAction: string;
  onOpenSyncModal: () => void;
  onOpenRoutesModal: () => void;
  onRecover: () => void;
  onCancelJob: () => void;
}) {
  const summary = detail.binding_summary ?? null;
  const effectiveJob = bindingJob ?? summary?.active_job ?? null;
  const activeJob = isBindingJobActive(effectiveJob) ? effectiveJob : null;
  const mappedCount = summary?.mapped_node_count ?? Object.keys(detail.config_summary?.node_ports ?? {}).length;
  const unmappedCount = summary?.unmapped_node_count ?? 0;
  const unsyncedCount = summary?.unsynced_node_count ?? 0;
  const needsSyncCount = summary?.needs_sync_node_count ?? 0;
  const pendingSyncCount = unsyncedCount + needsSyncCount;
  const syncedCount = summary?.synced_node_count ?? 0;
  const unpinnedCount = summary?.unpinned_route_count ?? 0;
  const totalNodes = mappedCount + unmappedCount;
  const slotCount = detail.config_summary?.slots?.length ?? 0;
  const ssHost = detail.config_summary?.ss_client_host ?? "";
  const strategy = detail.config_summary?.allocation_strategy ?? "fixed_slot_with_fallback";

  const hasPendingWork = unmappedCount > 0 || pendingSyncCount > 0 || unpinnedCount > 0;
  const syncButtonDisabledReason = activeJob
    ? ""
    : !detail.enabled
      ? "代理网关处于停用状态，请先在设置中启用"
      : !detail.core_online
        ? "Core 当前离线，无法写入模拟器配置"
        : !detail.ss_provision_supported
          ? "当前 Core 在线能力不支持 Shadowsocks 写入（或处于测试模式）"
          : "";
  const routesDisabledReason = slotCount === 0
    ? "该 Core 尚未配置任何可用槽位，请先在设置中配置出口槽位"
    : mappedCount === 0
      ? "尚无已分配端口的节点，请先通过「端口绑定模式」分配端口"
      : "";

  const progress = activeJob ? computeBindingProgress(activeJob) : null;
  const jobMeta = activeJob ? bindingJobStateMeta(activeJob.state) : null;
  const canCancelActive = Boolean(
    activeJob && (activeJob.state === "running" || activeJob.state === "provisioning" || activeJob.state === "waiting_for_slot"),
  );

  return (
    <section className="proxy-section" aria-label="节点端口与线路绑定">
      <div className="proxy-section-header">
        <div className="proxy-section-title">
          <h2>节点端口与线路绑定</h2>
          <span className="proxy-type-tag mono">
            {detail.ss_provision_supported ? "支持 ADB 写入" : detail.core_online ? "未启用 SS 写入" : "Core 离线"}
          </span>
          <span className="mono">{proxyAllocationStrategyLabel(strategy)}</span>
        </div>
        <div className="proxy-binding-actions">
          <button
            className="secondary-button"
            type="button"
            disabled={Boolean(routesDisabledReason) || Boolean(busyAction)}
            title={routesDisabledReason || "预览并热更新节点固定线路（不启动模拟器）"}
            onClick={onOpenRoutesModal}
          >
            <GitBranch size={14} aria-hidden="true" /> 线路分配
          </button>
          <button
            className={activeJob || unmappedCount > 0 || pendingSyncCount > 0 ? "primary-button" : "secondary-button"}
            type="button"
            disabled={Boolean(syncButtonDisabledReason) || Boolean(busyAction)}
            title={syncButtonDisabledReason || (activeJob ? "查看当前端口绑定维护进度" : "进入端口绑定模式，自动分配端口并写入 Shadowsocks 配置")}
            onClick={onOpenSyncModal}
          >
            <Link2 size={14} aria-hidden="true" />
            {activeJob ? "查看绑定进度" : "端口绑定模式"}
          </button>
        </div>
      </div>

      {activeJob?.state === "recovery_required" && (
        <div className="proxy-binding-alert is-recovery" role="alert">
          <div className="proxy-binding-alert-body">
            <ShieldAlert size={16} aria-hidden="true" />
            <div>
              <strong>
                端口绑定维护中断，需要确认恢复
                {activeJob.target_node_id !== null ? `（目标节点 #${activeJob.target_node_id}）` : ""}
              </strong>
              <span className="mono">
                {maskIpsInText(activeJob.error || "调度已加锁保护，请确认维护实例已退出且开机脚本已恢复。", privacyMode)}
              </span>
            </div>
          </div>
          <div className="proxy-binding-alert-actions">
            <button
              className="secondary-button"
              type="button"
              disabled={Boolean(busyAction)}
              onClick={onOpenSyncModal}
            >
              查看详情
            </button>
            <button
              className="primary-button"
              type="button"
              disabled={!detail.ss_provision_supported || Boolean(busyAction)}
              title={!detail.ss_provision_supported ? "需 Core 在线且支持 ss_provision_v1 才可执行恢复" : "向 Core 确认退出实例并恢复开机脚本"}
              onClick={onRecover}
            >
              <RefreshCw size={14} className={busyAction === "binding_recover" ? "spin" : ""} aria-hidden="true" />
              {busyAction === "binding_recover" ? "恢复中..." : "执行恢复"}
            </button>
          </div>
        </div>
      )}

      {activeJob && activeJob.state !== "recovery_required" && jobMeta && progress && (
        <div className="proxy-binding-alert is-active" role="status">
          <div className="proxy-binding-alert-body">
            <span className={`sq ${jobMeta.tone}`} aria-hidden="true" />
            <div>
              <strong>
                端口绑定维护：{jobMeta.label}
                {activeJob.target_node_id !== null ? ` · 节点 #${activeJob.target_node_id}` : ""}
              </strong>
              <span className="mono tabular-nums">
                进度 {progress.done}/{progress.total}
                {activeJob.state === "waiting_for_slot"
                  ? ` · 当前占用 ${activeJob.occupied_count} 个槽位，等待手动释放空位`
                  : ""}
                {activeJob.unavailable_core_ids.length > 0
                  ? ` · 未核清 Core：${activeJob.unavailable_core_ids.join("、")}`
                  : ""}
              </span>
            </div>
          </div>
          <div className="proxy-binding-alert-actions">
            {canCancelActive && (
              <button
                className="danger-button"
                type="button"
                disabled={Boolean(busyAction)}
                onClick={onCancelJob}
              >
                <XCircle size={14} aria-hidden="true" /> 取消维护
              </button>
            )}
            <button
              className="primary-button"
              type="button"
              onClick={onOpenSyncModal}
            >
              {activeJob.state === "waiting_for_slot" ? "处理等待空位" : "查看进度"}
            </button>
          </div>
        </div>
      )}

      <div className="proxy-binding-metrics-strip tabular-nums">
        <div className="proxy-binding-metric">
          <span className="mono">未分配端口</span>
          <strong className={`mono ${unmappedCount > 0 ? "is-accent" : ""}`.trim()}>{unmappedCount}</strong>
          <em className="mono">总节点 {totalNodes} 台</em>
        </div>
        <div className="proxy-binding-metric">
          <span className="mono">待同步 SS</span>
          <strong className={`mono ${pendingSyncCount > 0 ? "is-accent" : ""}`.trim()}>{pendingSyncCount}</strong>
          <em className="mono">未同步 {unsyncedCount} · 需重同步 {needsSyncCount}</em>
        </div>
        <div className="proxy-binding-metric">
          <span className="mono">未固定线路</span>
          <strong className={`mono ${unpinnedCount > 0 ? "is-warn" : ""}`.trim()}>{unpinnedCount}</strong>
          <em className="mono">已映射端口 {mappedCount} 台</em>
        </div>
        <div className="proxy-binding-metric">
          <span className="mono">已同步配置</span>
          <strong className="mono">{syncedCount} / {totalNodes}</strong>
          <em className="mono">
            连接主机 {ssHost ? maskProxyHost(ssHost, privacyMode) : "未设置"}
          </em>
        </div>
      </div>

      {!activeJob && hasPendingWork && (
        <div className="proxy-binding-pending-bar">
          <div className="proxy-binding-pending-text">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>
              存在待处理绑定：
              {[
                unmappedCount > 0 ? `${unmappedCount} 台未分配端口` : "",
                pendingSyncCount > 0 ? `${pendingSyncCount} 台待同步 Shadowsocks` : "",
                unpinnedCount > 0 ? `${unpinnedCount} 台未固定出口线路` : "",
              ].filter(Boolean).join("，")}
            </span>
          </div>
          <div className="proxy-binding-pending-links">
            {detail.ss_provision_supported && detail.enabled && (unmappedCount > 0 || pendingSyncCount > 0) && (
              <button className="inline-link-button" type="button" onClick={onOpenSyncModal}>
                进入端口绑定模式 →
              </button>
            )}
            {mappedCount > 0 && slotCount > 0 && unpinnedCount > 0 && (
              <button className="inline-link-button" type="button" onClick={onOpenRoutesModal}>
                均摊分配线路 →
              </button>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
