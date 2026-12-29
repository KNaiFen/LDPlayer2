import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Camera, Check, RefreshCw } from "lucide-react";
import { fetchCardPreviewObjectUrl, fetchLatestScreenshotObjectUrl, isAbortError } from "../../api";
import type { NodeInfo, NodeOperationRecord, NodePreviewHealth } from "../../types";
import {
  compactRunPlanText,
  formatDateTime,
  outcomeText,
  stateText,
} from "../../utils";
import { nodePreviewAgeText, previewHealthText, previewHealthTone } from "../shared/previewHealth";
import { maskIpsInText } from "../shared/privacy";
import { cardPreviewScheduler } from "./cardPreviewScheduler";
import {
  decodeCurrentPreview,
  formatNodeActiveOpsLabel,
  formatNodeCardRibbonText,
  formatNodeProxyBadge,
  formatNodeProxyIssueSuffix,
  formatPlan,
  isCurrentRunPreviewAvailable,
  isNodeOpsRecoveryRequired,
  isNodeOpsRunning,
} from "./logic";
import { isNodeOperationActive, nodeOperationPhaseLabel } from "./nodeOperationsLogic";
import { isActiveNode } from "./utils";

type CardImage = {
  url: string;
  source: "persistent" | "card";
  time?: string | null;
  timeLabel: "拍摄于" | "更新于";
};


export const NodeCard = React.memo(function NodeCard({
  node,
  previewHealth = null,
  onOpen,
  compact = false,
  privacyMode = false,
  cardPreviewPaused = false,
  selectionMode = false,
  selected = false,
  onToggleSelect,
  activeOperation = null,
}: {
  node: NodeInfo;
  previewHealth?: NodePreviewHealth | null;
  onOpen: (node: NodeInfo) => void;
  compact?: boolean;
  privacyMode?: boolean;
  cardPreviewIntervalSeconds?: number;
  cardPreviewPaused?: boolean;
  selectionMode?: boolean;
  selected?: boolean;
  onToggleSelect?: (node: NodeInfo, shiftKey: boolean) => void;
  activeOperation?: NodeOperationRecord | null;
}) {
  const [image, setImage] = useState<CardImage | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshFailed, setRefreshFailed] = useState(false);
  const imageUrl = image?.url;
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [popoverPlacement, setPopoverPlacement] = useState<"down" | "up">("down");
  const [popoverMaxHeight, setPopoverMaxHeight] = useState(420);
  const [popoverWidth, setPopoverWidth] = useState(310);
  const [popoverShiftX, setPopoverShiftX] = useState(0);
  const [previewInView, setPreviewInView] = useState(false);
  const [pageVisible, setPageVisible] = useState(() => document.visibilityState === "visible");
  const cardRef = useRef<HTMLElement | null>(null);
  const actionRef = useRef<HTMLDivElement | null>(null);
  const imageRef = useRef<CardImage | null>(null);
  const imageVersion = useRef(0);
  const manualRequest = useRef<AbortController | null>(null);
  const activeNode = isActiveNode(node);
  const runStartedAt = node.current_run_started_at ?? previewHealth?.current_run_started_at ?? "";
  const canShowPersistentPreview = isCurrentRunPreviewAvailable(node, previewHealth);
  const prevRunStateRef = useRef<{ nodeKey: string; active: boolean; runStartedAt: string }>({
    nodeKey: node.node_key,
    active: activeNode,
    runStartedAt,
  });
  const planLabel = formatPlan(node);
  const compactPlanLabel = compactRunPlanText(node.current_plan, node.current_action ?? (activeNode ? "手动运行" : "—"));
  const primaryReason = node.attention_reasons[0] ?? (activeNode ? "当前运行中" : "暂无异常");
  const previewAgeLabel = imageUrl && image?.source === "persistent" && previewHealth?.state !== "error"
    ? nodePreviewAgeText(previewHealth, activeNode)
    : "";
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const proxyBadge = node.proxy ? formatNodeProxyBadge(node.proxy, privacyMode) : null;
  const proxyIssue = formatNodeProxyIssueSuffix(node.proxy, privacyMode);

  const commitImageUrl = useCallback((next: CardImage) => {
    const previous = imageRef.current;
    imageRef.current = next;
    setImage(next);
    setRefreshFailed(false);
    if (previous && previous.url !== next.url) URL.revokeObjectURL(previous.url);
  }, []);

  const releaseImageUrl = useCallback((source?: CardImage["source"]) => {
    const previous = imageRef.current;
    if (!previous || (source && previous.source !== source)) return;
    imageRef.current = null;
    setImage(null);
    URL.revokeObjectURL(previous.url);
  }, []);

  useEffect(() => {
    const element = cardRef.current;
    if (!element || !("IntersectionObserver" in window)) {
      setPreviewInView(true);
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      setPreviewInView(entries.some((entry) => entry.isIntersecting));
    }, { rootMargin: "160px 0px", threshold: 0.01 });
    observer.observe(element);
    return () => observer.disconnect();
  }, [node.node_key]);

  useEffect(() => {
    if (!previewInView || !pageVisible) {
      releaseImageUrl("persistent");
      releaseImageUrl("card");
    }
  }, [pageVisible, previewInView, releaseImageUrl]);

  useEffect(() => {
    const handleVisibilityChange = () => setPageVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => document.removeEventListener("visibilitychange", handleVisibilityChange);
  }, []);

  useLayoutEffect(() => {
    const prev = prevRunStateRef.current;
    const startedNow = !prev.active && activeNode;
    const restarted = activeNode && prev.runStartedAt !== runStartedAt;
    if (prev.nodeKey !== node.node_key || startedNow || restarted) releaseImageUrl();
    else if (!activeNode) releaseImageUrl("card");
    prevRunStateRef.current = { nodeKey: node.node_key, active: activeNode, runStartedAt };
    setRefreshing(false);
    setRefreshFailed(false);
    return () => {
      imageVersion.current++;
      manualRequest.current?.abort();
      manualRequest.current = null;
    };
  }, [activeNode, node.node_key, releaseImageUrl, runStartedAt]);

  useLayoutEffect(() => {
    if (activeNode && !canShowPersistentPreview) releaseImageUrl("persistent");
  }, [activeNode, canShowPersistentPreview, image?.source, releaseImageUrl]);

  useEffect(() => () => {
    if (imageRef.current) URL.revokeObjectURL(imageRef.current.url);
    imageRef.current = null;
  }, []);

  useEffect(() => {
    if (!previewInView || !pageVisible || (activeNode && !canShowPersistentPreview)) return;
    if (previewHealth && !previewHealth.latest_file_mtime) return;
    const controller = new AbortController();
    const version = ++imageVersion.current;
    const isCurrent = () => !controller.signal.aborted && version === imageVersion.current
      && runStartedAt === prevRunStateRef.current.runStartedAt;
    void fetchLatestScreenshotObjectUrl(
      { core_id: coreId, node_id: nodeId, index: node.index }, controller.signal, previewHealth?.latest_file_mtime,
    ).then((url) => {
      if (!url) return;
      return decodeCurrentPreview(url, isCurrent, () => commitImageUrl({
        url, source: "persistent",
        time: previewHealth?.latest_captured_at ?? previewHealth?.latest_file_mtime,
        timeLabel: previewHealth?.latest_captured_at ? "拍摄于" : "更新于",
      }));
    }).catch((error) => {
      if (!isAbortError(error) && isCurrent()) setRefreshFailed(true);
    });
    return () => controller.abort();
  }, [activeNode, canShowPersistentPreview, commitImageUrl, coreId, node.index, node.node_key, nodeId,
    pageVisible, previewHealth?.latest_file_mtime, previewHealth?.latest_captured_at, previewInView, runStartedAt]);

  const skipCardPreviewSchedule =
    previewHealth?.state === "startup_warmup"
    || previewHealth?.state === "core_offline"
    || previewHealth?.state === "not_running_on_core"
    || previewHealth?.state === "live_paused"
    || node.state === "stopping"
    || node.state === "rebooting";

  useEffect(() => {
    if (cardPreviewPaused || skipCardPreviewSchedule || !previewInView || !pageVisible) {
      manualRequest.current?.abort();
    }
  }, [cardPreviewPaused, pageVisible, previewInView, skipCardPreviewSchedule]);

  async function refreshPreview() {
    if (manualRequest.current) return;
    const controller = new AbortController();
    manualRequest.current = controller;
    setRefreshing(true);
    const version = ++imageVersion.current;
    try {
      const url = await cardPreviewScheduler.schedule(
        { coreId, nodeKey: `${node.node_key}:${runStartedAt}` },
        (signal) => fetchCardPreviewObjectUrl({ core_id: coreId, node_id: nodeId, index: node.index }, signal),
        controller.signal,
        { dispose: (value) => URL.revokeObjectURL(value) },
      );
      await decodeCurrentPreview(url, () => !controller.signal.aborted && version === imageVersion.current
        && runStartedAt === prevRunStateRef.current.runStartedAt,
        () => commitImageUrl({ url, source: "card", time: new Date().toISOString(), timeLabel: "更新于" }));
    } catch (error) {
      if (!isAbortError(error) && version === imageVersion.current) setRefreshFailed(true);
    } finally {
      if (manualRequest.current === controller) {
        manualRequest.current = null;
        setRefreshing(false);
      }
    }
  }

  function openPopover() {
    const rect = actionRef.current?.getBoundingClientRect();
    if (rect) {
      const availableBelow = window.innerHeight - rect.bottom - 24;
      const availableAbove = rect.top - 96;
      const shouldOpenUp = availableBelow < 390 && availableAbove > availableBelow;
      const available = shouldOpenUp ? availableAbove : availableBelow;
      const width = Math.min(310, Math.max(220, window.innerWidth - 32));
      const baseLeft = rect.right - width;
      const maxLeft = Math.max(16, window.innerWidth - width - 16);
      const targetLeft = Math.min(Math.max(baseLeft, 16), maxLeft);
      setPopoverPlacement(shouldOpenUp ? "up" : "down");
      setPopoverMaxHeight(Math.max(180, Math.min(420, available)));
      setPopoverWidth(width);
      setPopoverShiftX(targetLeft - baseLeft);
    } else {
      setPopoverPlacement("down");
      setPopoverMaxHeight(420);
      setPopoverWidth(310);
      setPopoverShiftX(0);
    }
    setPopoverOpen(true);
  }

  function closePopover() {
    setPopoverOpen(false);
  }

  function handlePopoverBlur(event: React.FocusEvent<HTMLDivElement>) {
    const next = event.relatedTarget instanceof Node ? event.relatedTarget : null;
    if (!next || !event.currentTarget.contains(next)) {
      closePopover();
    }
  }

  function openDetail() {
    closePopover();
    onOpen(node);
  }

  const activeOpPhaseText = activeOperation && isNodeOperationActive(activeOperation)
    ? nodeOperationPhaseLabel(activeOperation)
    : "";
  const activeOpsLabel = formatNodeActiveOpsLabel(node.active_ops);
  const isOpsRunning = isNodeOpsRunning(node) && Boolean(activeOpsLabel);
  const isOpsRecovery = isNodeOpsRecoveryRequired(node) && Boolean(activeOpsLabel);
  const isOpsQueued = Boolean(activeOpsLabel) && !isOpsRunning && !isOpsRecovery;
  const displayOpLabel = activeOpPhaseText || activeOpsLabel || "";
  const isOpPulsing = Boolean(activeOpPhaseText) || isOpsRunning;
  const ribbonText = isOpsRunning && !activeNode
    ? "运维中"
    : isOpsRecovery && !activeNode
      ? "运维待恢复"
      : isOpsQueued && !activeNode
        ? "运维排队"
        : formatNodeCardRibbonText(activeNode, node.attention_level);

  const showPreviewHealthBadge = Boolean(
    previewHealth && (activeNode || previewHealth.state !== "not_running"),
  );

  function handleCardPrimaryClick(event: React.MouseEvent) {
    if (selectionMode && onToggleSelect) {
      onToggleSelect(node, event.shiftKey);
      return;
    }
    onOpen(node);
  }

  return (
    <article
      ref={cardRef}
      className={`node-card ${compact ? "compact" : ""} ${activeNode ? "is-running" : "is-stopped"} ${isOpsRunning ? "is-ops-running" : ""} ${node.health} attention-${node.attention_level} ${selectionMode ? "is-selectable" : ""} ${selectionMode && selected ? "is-selected" : ""}`.trim()}
      onDoubleClick={() => {
        if (!selectionMode) onOpen(node);
      }}
    >
      {activeNode && (
        <div className="node-actions preview-refresh">
          <button className="node-more" type="button" aria-label={`刷新节点 ${node.index} 预览`}
            title={refreshing ? "正在刷新" : refreshFailed ? "刷新失败，点击重试" : "刷新预览"} disabled={refreshing || cardPreviewPaused || skipCardPreviewSchedule}
            onDoubleClick={(event) => event.stopPropagation()}
            onClick={(event) => { event.stopPropagation(); void refreshPreview(); }}>
            <RefreshCw size={13} aria-hidden="true" />
          </button>
        </div>
      )}
      <div
        className={`node-actions ${popoverOpen ? "open" : ""} popover-${popoverPlacement}`}
        ref={actionRef}
        onMouseEnter={openPopover}
        onMouseLeave={closePopover}
        onFocus={openPopover}
        onBlur={handlePopoverBlur}
        onKeyDown={(event) => {
          if (event.key === "Escape" && popoverOpen) {
            event.stopPropagation();
            closePopover();
          }
        }}
        style={{
          "--node-popover-max-height": `${popoverMaxHeight}px`,
          "--node-popover-width": `${popoverWidth}px`,
          "--node-popover-shift-x": `${popoverShiftX}px`,
        } as React.CSSProperties}
      >
        <button
          className="node-more"
          type="button"
          title="节点详情"
          aria-label="节点详情"
          aria-expanded={popoverOpen}
          onClick={(event) => {
            event.stopPropagation();
            openDetail();
          }}
        >
          <span aria-hidden="true">···</span>
        </button>
        {popoverOpen && (
          <div className="node-popover">
            <div className="node-popover-head">
              <strong>节点 {node.index} 关键数据</strong>
            </div>
            <div className="node-popover-rows tabular-nums">
              <div className="node-popover-row">
                <span className="node-popover-label">节点名称</span>
                <span className={`node-popover-value ${privacyMode ? "privacy-node-name" : ""}`}>{node.name || String(node.index)}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">运行计划</span>
                <span className="node-popover-value">{node.plan_name ?? "未分配"} · {node.automation_enabled ? "自动化已启用" : "自动化停用"}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">当前计划</span>
                <span className="node-popover-value">{planLabel}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">今日成功/超时</span>
                <span className="node-popover-value">{node.daily_metrics.success_count}/{node.daily_metrics.timeout_count}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">最近结果</span>
                <span className="node-popover-value">{outcomeText(node.daily_metrics.last_outcome)} · {formatDateTime(node.daily_metrics.last_outcome_time)}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">冷却结束</span>
                <span className="node-popover-value">{formatDateTime(node.cooldown_until)}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">计划结束</span>
                <span className="node-popover-value">{formatDateTime(node.death_time)}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">待处理事件</span>
                <span className="node-popover-value">{node.pending_events}</span>
              </div>
              <div className="node-popover-row">
                <span className="node-popover-label">卡死警告分</span>
                <span className="node-popover-value">{node.screenshot_warn ?? 0}</span>
              </div>
              {node.proxy && proxyBadge && (
                <div className="node-popover-row">
                  <span className="node-popover-label">代理路由</span>
                  <span className="node-popover-value mono" title={proxyBadge.title}>
                    {maskIpsInText(proxyBadge.label, privacyMode)}
                  </span>
                </div>
              )}
              <div className="node-popover-row">
                <span className="node-popover-label">最后错误</span>
                <span className={`node-popover-value ${node.last_error ? "is-error" : ""}`.trim()}>{node.last_error ?? "无"}</span>
              </div>
            </div>
          </div>
        )}
      </div>
      <div className={`node-preview ${privacyMode && imageUrl ? "privacy-obscured" : ""}`} onClick={handleCardPrimaryClick}>
        {selectionMode && (
          <button
            type="button"
            role="checkbox"
            aria-checked={selected}
            aria-label={`${selected ? "取消选择" : "选择"}节点 ${node.index}`}
            title={selected ? "取消选择" : "选择节点（按住 Shift 可连续多选）"}
            className={`node-select-box ${selected ? "is-selected" : ""}`.trim()}
            onDoubleClick={(event) => event.stopPropagation()}
            onClick={(event) => {
              event.stopPropagation();
              onToggleSelect?.(node, event.shiftKey);
            }}
          >
            {selected && <Check size={13} strokeWidth={2.75} aria-hidden="true" />}
          </button>
        )}
        <div className={`node-id-badge ${activeNode ? "is-running" : "is-stopped"} ${isOpsRunning ? "is-ops-running" : ""} ${selectionMode ? "is-shifted" : ""}`.trim()}>
          <span className={`node-run-indicator ${activeNode ? "is-running" : "is-stopped"} ${isOpsRunning ? "is-ops-running" : ""}`.trim()} aria-hidden="true" />
          <span>ID</span>
          <strong>{node.index}</strong>
        </div>
        {imageUrl ? (
          <img src={imageUrl} alt={`节点 ${node.index} 截图`} />
        ) : (
          <div className="screenshot-empty">
            <Camera size={24} />
            <span>
              {activeNode && !canShowPersistentPreview
                ? (previewHealth?.state === "startup_warmup" ? "启动预热中…" : "等待本次预览…")
                : "暂无截图"}
            </span>
          </div>
        )}
        {privacyMode && imageUrl && <div className="privacy-preview-mask" aria-hidden="true" />}
        <div className="node-preview-hud-bottom">
          <div
            className={`attention-ribbon ${node.attention_level} ${activeNode ? "is-running" : "is-stopped"} ${isOpsRunning && !activeNode ? "is-ops-running" : ""}`.trim()}
            title={ribbonText}
          >
            <span>{ribbonText}</span>
          </div>
          {(showPreviewHealthBadge || previewAgeLabel) && (
            <div className="preview-status-row">
              {previewAgeLabel && (
                <div
                  className="preview-age-badge"
                  aria-label={activeNode ? `预览截图已过期，截图时间：${previewAgeLabel}` : `上次预览截图时间：${previewAgeLabel}`}
                >
                  {previewAgeLabel}
                </div>
              )}
              {showPreviewHealthBadge && previewHealth && (
                <div className={`preview-health-badge ${previewHealthTone(previewHealth.state)}`}>
                  {previewHealthText(previewHealth.state)}
                  {previewHealth.state === "error" && image?.time && (
                    <> · {image.timeLabel} {new Date(image.time).toTimeString().slice(0, 8)}</>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
      <div
        className="node-body"
        onClick={selectionMode && onToggleSelect ? (event) => onToggleSelect(node, event.shiftKey) : undefined}
      >
        <div className="node-title">
          <span className={`status-dot ${node.health} ${isOpsRunning ? "is-ops-running" : ""}`.trim()} aria-hidden="true" />
          <strong className={privacyMode ? "privacy-node-name" : ""}>{node.name || `节点 ${node.index}`}</strong>
          <em>{node.plan_name ?? "未分配计划"}</em>
        </div>
        <span
          className={`node-state-text ${displayOpLabel ? "is-op-active" : activeNode ? "active" : "idle"}`}
          title={displayOpLabel || undefined}
        >
          {displayOpLabel ? (
            <span className="node-card-op-badge">
              <span className={`sq orange${isOpPulsing ? " is-pulsing" : ""}`} aria-hidden="true" />
              <span>{displayOpLabel}</span>
            </span>
          ) : (
            <>
              {stateText(node.state)}
              {proxyIssue && (
                <span className={`node-proxy-issue-suffix is-${proxyIssue.tone}`} title={proxyIssue.title}>
                  {" · "}
                  {proxyIssue.label}
                </span>
              )}
            </>
          )}
        </span>
        <p className={node.attention_level === "critical" ? "is-critical" : node.attention_level === "warning" ? "is-warning" : ""}>
          {primaryReason}
        </p>
        <span className="node-plan-badge mono" title={planLabel}>{compactPlanLabel}</span>
      </div>
    </article>
  );
});
