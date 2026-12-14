import React, { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Radio, RefreshCw, X } from "lucide-react";
import {
  fetchLivePreviewFrameObjectUrl,
  isHttpStatusError,
  pingLivePreview,
  startLivePreview,
  stopLivePreview,
} from "../../api";
import type { LivePreviewStatus, NodeInfo } from "../../types";
import { formatDateTime } from "../../utils";
import { nodeIdentity } from "./utils";

const LIVE_POLL_MS = 1000;
const TERMINAL_STATES = new Set(["ended", "error", "expired", "stopped"]);

type LivePreviewPhase = "starting" | "active" | "ended" | "error";

export function LivePreviewLightbox({
  node,
  onClose,
  onActiveChange,
}: {
  node: NodeInfo;
  onClose: () => void;
  onActiveChange: (active: boolean) => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<LivePreviewPhase>("starting");
  const [status, setStatus] = useState<LivePreviewStatus | null>(null);
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [sessionError, setSessionError] = useState("");
  const [frameError, setFrameError] = useState("");
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;

  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopImmediatePropagation();
      onClose();
    };
    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [onClose]);

  useEffect(() => {
    let cancelled = false;
    const pollingController = new AbortController();
    let sessionId: string | null = null;
    let pollTimer: number | null = null;
    let pingInFlight = false;
    let frameInFlight = false;
    let displayedFrameVersion = 0;
    let currentObjectUrl: string | null = null;
    let latestStatus: LivePreviewStatus | null = null;

    setPhase("starting");
    setStatus(null);
    setImageUrl(null);
    setSessionError("");
    setFrameError("");
    onActiveChange(true);

    function clearPollTimer() {
      if (pollTimer === null) return;
      window.clearInterval(pollTimer);
      pollTimer = null;
    }

    function releaseSession(nextStatus: LivePreviewStatus | null, message: string) {
      if (cancelled) return;
      clearPollTimer();
      pollingController.abort();
      const endingSessionId = sessionId;
      sessionId = null;
      if (endingSessionId) void stopLivePreview(endingSessionId).catch(() => undefined);
      if (nextStatus) setStatus(nextStatus);
      setPhase("ended");
      setSessionError(message);
      onActiveChange(false);
    }

    async function loadFrame(nextStatus: LivePreviewStatus) {
      const nextVersion = Number(nextStatus.frame_version) || 0;
      if (!sessionId || nextVersion <= displayedFrameVersion || frameInFlight) return;
      const expectedSessionId = sessionId;
      frameInFlight = true;
      try {
        const nextObjectUrl = await fetchLivePreviewFrameObjectUrl(expectedSessionId, pollingController.signal);
        if (cancelled || sessionId !== expectedSessionId) {
          if (nextObjectUrl) URL.revokeObjectURL(nextObjectUrl);
          return;
        }
        if (!nextObjectUrl) return;
        if (currentObjectUrl) URL.revokeObjectURL(currentObjectUrl);
        currentObjectUrl = nextObjectUrl;
        displayedFrameVersion = nextVersion;
        setImageUrl(nextObjectUrl);
        setFrameError("");
      } catch (error) {
        if (!pollingController.signal.aborted) setFrameError(readableError(error, "直播画面加载失败"));
      } finally {
        frameInFlight = false;
      }
    }

    function applyStatus(nextStatus: LivePreviewStatus) {
      if (cancelled) return;
      latestStatus = nextStatus;
      setStatus(nextStatus);
      if (TERMINAL_STATES.has(nextStatus.state)) {
        releaseSession(nextStatus, nextStatus.last_error || "直播会话已结束");
        return;
      }
      setPhase("active");
      setSessionError(nextStatus.last_error ?? "");
      void loadFrame(nextStatus);
    }

    async function pollStatus() {
      if (cancelled || !sessionId || pingInFlight) return;
      pingInFlight = true;
      try {
        const nextStatus = await pingLivePreview(sessionId, pollingController.signal);
        applyStatus(nextStatus);
      } catch (error) {
        if (cancelled) return;
        if (isHttpStatusError(error, 404) || isHttpStatusError(error, 410)) {
          releaseSession(latestStatus, "直播租约已失效");
        } else {
          setSessionError(readableError(error, "直播连接中断，正在重试"));
        }
      } finally {
        pingInFlight = false;
      }
    }

    async function openSession() {
      try {
        const nextStatus = await startLivePreview({
          core_id: coreId,
          node_id: nodeId,
          index: node.index,
        });
        if (cancelled) {
          void stopLivePreview(nextStatus.session_id).catch(() => undefined);
          return;
        }
        sessionId = nextStatus.session_id;
        applyStatus(nextStatus);
        if (sessionId && pollTimer === null) {
          pollTimer = window.setInterval(() => void pollStatus(), LIVE_POLL_MS);
        }
      } catch (error) {
        if (cancelled) return;
        setPhase("error");
        setSessionError(readableError(error, "直播启动失败"));
        onActiveChange(false);
      }
    }

    void openSession();
    return () => {
      cancelled = true;
      pollingController.abort();
      clearPollTimer();
      const endingSessionId = sessionId;
      sessionId = null;
      if (endingSessionId) void stopLivePreview(endingSessionId).catch(() => undefined);
      if (currentObjectUrl) URL.revokeObjectURL(currentObjectUrl);
      onActiveChange(false);
    };
  }, [attempt, coreId, node.index, nodeId, onActiveChange]);

  const emptyMessage = phase === "starting"
    ? "正在建立直播..."
    : sessionError || frameError || (phase === "active" ? "等待首帧..." : "直播已结束");
  const statusLabel = phase === "starting"
    ? "连接中"
    : phase === "active"
      ? imageUrl ? "直播中" : "等待画面"
      : phase === "error" ? "启动失败" : "已结束";
  const canRetry = phase === "error" || phase === "ended";

  return createPortal(
    <div className="history-lightbox-backdrop" onMouseDown={onClose}>
      <section
        className="history-lightbox live-preview-lightbox"
        role="dialog"
        aria-modal="true"
        aria-label={`节点 ${node.index} 直播`}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="history-lightbox-header">
          <div>
            <strong>节点 {node.index} 直播</strong>
            <span>{nodeIdentity(node)}</span>
          </div>
          <button className="icon-button" type="button" title="关闭直播" aria-label="关闭直播" onClick={onClose}>
            <X size={18} />
          </button>
        </div>
        <div className="history-lightbox-stage">
          {imageUrl ? (
            <img src={imageUrl} alt={`节点 ${node.index} 直播画面`} />
          ) : (
            <div className={`history-lightbox-empty ${phase === "error" || phase === "ended" ? "error" : ""}`}>
              {emptyMessage}
            </div>
          )}
        </div>
        <div className="live-preview-footer" aria-live="polite">
          <span className={`live-preview-state ${phase}`}>
            <Radio size={15} aria-hidden="true" />
            {statusLabel}
          </span>
          <span className="live-preview-timestamp tabular-nums">{status?.last_frame_at ? `最近画面 ${formatDateTime(status.last_frame_at)}` : "尚无画面"}</span>
          {(frameError || (sessionError && imageUrl)) && (
            <span className="live-preview-error">{frameError || sessionError}</span>
          )}
          {canRetry && (
            <button className="secondary-button" type="button" onClick={() => setAttempt((current) => current + 1)}>
              <RefreshCw size={15} />重试
            </button>
          )}
        </div>
      </section>
    </div>,
    document.body,
  );
}

function readableError(error: unknown, fallback: string): string {
  if (!(error instanceof Error) || !error.message) return fallback;
  try {
    const payload = JSON.parse(error.message) as { detail?: unknown; message?: unknown };
    if (typeof payload.detail === "string" && payload.detail) return payload.detail;
    if (typeof payload.message === "string" && payload.message) return payload.message;
  } catch {
    // Plain-text API errors are already suitable for display.
  }
  return error.message;
}
