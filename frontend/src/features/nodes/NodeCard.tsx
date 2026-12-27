import React, { useCallback, useEffect, useRef, useState } from "react";
import { Camera } from "lucide-react";
import { fetchCardPreviewObjectUrl, fetchLatestScreenshotObjectUrl, isAbortError } from "../../api";
import type { NodeInfo, NodePreviewHealth } from "../../types";
import {
  compactRunPlanText,
  formatDateTime,
  outcomeText,
  stateText,
} from "../../utils";
import { previewHealthText, previewHealthTone, stalePreviewAgeText } from "../shared/previewHealth";
import { maskIpsInText } from "../shared/privacy";
import { cardPreviewScheduler, computeCardPreviewInitialDelayMs } from "./cardPreviewScheduler";
import {
  formatNodeCardRibbonText,
  formatNodeProxyBadge,
  formatNodeProxyIssueSuffix,
  formatPlan,
  isCurrentRunPreviewAvailable,
} from "./logic";
import { isActiveNode } from "./utils";

export const NodeCard = React.memo(function NodeCard({
  node,
  previewHealth = null,
  onOpen,
  compact = false,
  privacyMode = false,
  cardPreviewIntervalSeconds = 30,
  cardPreviewPaused = false,
}: {
  node: NodeInfo;
  previewHealth?: NodePreviewHealth | null;
  onOpen: (node: NodeInfo) => void;
  compact?: boolean;
  privacyMode?: boolean;
  cardPreviewIntervalSeconds?: number;
  cardPreviewPaused?: boolean;
}) {
  const [imageOk, setImageOk] = useState(true);
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [imageSource, setImageSource] = useState<"persistent" | "card" | null>(null);
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [popoverPlacement, setPopoverPlacement] = useState<"down" | "up">("down");
  const [popoverMaxHeight, setPopoverMaxHeight] = useState(420);
  const [popoverWidth, setPopoverWidth] = useState(310);
  const [popoverShiftX, setPopoverShiftX] = useState(0);
  const [previewInView, setPreviewInView] = useState(false);
  const [pageVisible, setPageVisible] = useState(() => document.visibilityState === "visible");
  const cardRef = useRef<HTMLElement | null>(null);
  const actionRef = useRef<HTMLDivElement | null>(null);
  const imageUrlRef = useRef<string | null>(null);
  const imageSourceRef = useRef<"persistent" | "card" | null>(null);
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
  const stalePreviewAgeLabel = imageOk && imageUrl && (!activeNode || (canShowPersistentPreview && imageSource === "persistent"))
    ? stalePreviewAgeText(previewHealth)
    : "";
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const cardPreviewIntervalMs = Math.max(1, Math.floor(cardPreviewIntervalSeconds)) * 1000;
  const proxyBadge = node.proxy ? formatNodeProxyBadge(node.proxy, privacyMode) : null;
  const proxyIssue = formatNodeProxyIssueSuffix(node.proxy, privacyMode);

  const commitImageUrl = useCallback((nextUrl: string, source: "persistent" | "card") => {
    const previousUrl = imageUrlRef.current;
    imageUrlRef.current = nextUrl;
    imageSourceRef.current = source;
    setImageSource(source);
    setImageUrl(nextUrl);
    setImageOk(true);
    if (previousUrl && previousUrl !== nextUrl) URL.revokeObjectURL(previousUrl);
  }, []);

  const releaseImageUrl = useCallback((source?: "persistent" | "card") => {
    if (source && imageSourceRef.current !== source) return;
    const currentUrl = imageUrlRef.current;
    imageUrlRef.current = null;
    imageSourceRef.current = null;
    setImageSource(null);
    setImageUrl(null);
    setImageOk(true);
    if (currentUrl) URL.revokeObjectURL(currentUrl);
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
      releaseImageUrl();
    } else if (!activeNode) {
      releaseImageUrl("card");
    }
  }, [activeNode, pageVisible, previewInView, releaseImageUrl]);

  useEffect(() => {
    const handleVisibilityChange = () => setPageVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => document.removeEventListener("visibilitychange", handleVisibilityChange);
  }, []);

  useEffect(() => {
    const previousUrl = imageUrlRef.current;
    imageUrlRef.current = null;
    imageSourceRef.current = null;
    setImageSource(null);
    setImageUrl(null);
    setImageOk(true);
    if (previousUrl) URL.revokeObjectURL(previousUrl);
    return () => {
      const currentUrl = imageUrlRef.current;
      imageUrlRef.current = null;
      imageSourceRef.current = null;
      if (currentUrl) URL.revokeObjectURL(currentUrl);
    };
  }, [node.node_key]);

  useEffect(() => {
    const prev = prevRunStateRef.current;
    if (prev.nodeKey !== node.node_key) {
      prevRunStateRef.current = { nodeKey: node.node_key, active: activeNode, runStartedAt };
      return;
    }
    const startedNow = !prev.active && activeNode;
    const restarted = activeNode && Boolean(prev.runStartedAt) && Boolean(runStartedAt) && prev.runStartedAt !== runStartedAt;
    if (startedNow || restarted) {
      releaseImageUrl();
    }
    prevRunStateRef.current = { nodeKey: node.node_key, active: activeNode, runStartedAt };
  }, [activeNode, node.node_key, releaseImageUrl, runStartedAt]);

  useEffect(() => {
    if (!previewInView || !pageVisible) return undefined;
    if (activeNode && !canShowPersistentPreview) {
      releaseImageUrl("persistent");
      return undefined;
    }
    if (activeNode && imageSourceRef.current === "card") return undefined;
    if (previewHealth && !previewHealth.latest_file_mtime) {
      if (!imageUrlRef.current) setImageOk(false);
      return undefined;
    }
    const controller = new AbortController();
    let cancelled = false;
    void fetchLatestScreenshotObjectUrl(
      { core_id: coreId, node_id: nodeId, index: node.index },
      controller.signal,
      previewHealth?.latest_file_mtime,
    )
      .then((url) => {
        if (cancelled) {
          if (url) URL.revokeObjectURL(url);
          return;
        }
        if (url && activeNode && imageSourceRef.current === "card") {
          URL.revokeObjectURL(url);
          return;
        }
        if (url) commitImageUrl(url, "persistent");
        else if (!imageUrlRef.current) setImageOk(false);
      })
      .catch((error) => {
        if (!cancelled && !isAbortError(error) && !imageUrlRef.current) {
          setImageOk(false);
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [activeNode, canShowPersistentPreview, commitImageUrl, coreId, node.index, nodeId, pageVisible, previewHealth?.latest_file_mtime, previewInView, releaseImageUrl]);

  const skipCardPreviewSchedule =
    previewHealth?.state === "startup_warmup"
    || previewHealth?.state === "core_offline"
    || previewHealth?.state === "not_running_on_core"
    || previewHealth?.state === "live_paused"
    || node.state === "stopping"
    || node.state === "rebooting";

  useEffect(() => {
    if (!previewInView || !pageVisible || !activeNode || cardPreviewPaused || skipCardPreviewSchedule) {
      return undefined;
    }
    let cancelled = false;
    let timer: number | null = null;
    let controller: AbortController | null = null;

    const schedule = (delayMs: number) => {
      timer = window.setTimeout(() => void capture(), delayMs);
    };
    const capture = async () => {
      if (cancelled) return;
      controller = new AbortController();
      try {
        const nextUrl = await cardPreviewScheduler.schedule(
          { coreId, nodeKey: node.node_key },
          (requestSignal) => fetchCardPreviewObjectUrl({ core_id: coreId, node_id: nodeId, index: node.index }, requestSignal),
          controller.signal,
          { dispose: (url) => URL.revokeObjectURL(url) },
        );
        if (cancelled) {
          URL.revokeObjectURL(nextUrl);
          return;
        }
        commitImageUrl(nextUrl, "card");
      } catch (error) {
        if (isAbortError(error)) return;
      } finally {
        controller = null;
        if (!cancelled) schedule(cardPreviewIntervalMs);
      }
    };

    schedule(computeCardPreviewInitialDelayMs(node.node_key, cardPreviewIntervalMs));
    return () => {
      cancelled = true;
      if (timer !== null) window.clearTimeout(timer);
      controller?.abort();
    };
  }, [activeNode, cardPreviewIntervalMs, cardPreviewPaused, commitImageUrl, coreId, node.index, node.node_key, nodeId, pageVisible, previewInView, runStartedAt, skipCardPreviewSchedule]);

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

  const ribbonText = formatNodeCardRibbonText(activeNode, node.attention_level);
  const showPreviewHealthBadge = Boolean(
    previewHealth && (activeNode || previewHealth.state !== "not_running"),
  );

  return (
    <article
      ref={cardRef}
      className={`node-card ${compact ? "compact" : ""} ${activeNode ? "is-running" : "is-stopped"} ${node.health} attention-${node.attention_level}`}
      onDoubleClick={() => onOpen(node)}
    >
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
      <div className={`node-preview ${privacyMode && imageOk && imageUrl ? "privacy-obscured" : ""}`} onClick={() => onOpen(node)}>
        <div className={`node-id-badge ${activeNode ? "is-running" : "is-stopped"}`}>
          <span className={`node-run-indicator ${activeNode ? "is-running" : "is-stopped"}`} aria-hidden="true" />
          <span>ID</span>
          <strong>{node.index}</strong>
        </div>
        {imageOk && imageUrl ? (
          <img src={imageUrl} alt={`节点 ${node.index} 截图`} onError={() => setImageOk(false)} />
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
        {privacyMode && imageOk && imageUrl && <div className="privacy-preview-mask" aria-hidden="true" />}
        <div className="node-preview-hud-bottom">
          <div
            className={`attention-ribbon ${node.attention_level} ${activeNode ? "is-running" : "is-stopped"}`}
            title={ribbonText}
          >
            <span>{ribbonText}</span>
          </div>
          {(showPreviewHealthBadge || stalePreviewAgeLabel) && (
            <div className="preview-status-row">
              {stalePreviewAgeLabel && (
                <div className="preview-age-badge" aria-label={`预览截图已超过 1 小时，截图时间：${stalePreviewAgeLabel}`}>
                  {stalePreviewAgeLabel}
                </div>
              )}
              {showPreviewHealthBadge && previewHealth && (
                <div className={`preview-health-badge ${previewHealthTone(previewHealth.state)}`}>
                  {previewHealthText(previewHealth.state)}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
      <div className="node-body">
        <div className="node-title">
          <span className={`status-dot ${node.health}`} aria-hidden="true" />
          <strong className={privacyMode ? "privacy-node-name" : ""}>{node.name || `节点 ${node.index}`}</strong>
          <em>{node.plan_name ?? "未分配计划"}</em>
        </div>
        <span className={`node-state-text ${activeNode ? "active" : "idle"}`}>
          {stateText(node.state)}
          {proxyIssue && (
            <span className={`node-proxy-issue-suffix is-${proxyIssue.tone}`} title={proxyIssue.title}>
              {" · "}
              {proxyIssue.label}
            </span>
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
