import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Radio, RefreshCw, X } from "lucide-react";
import {
  fetchLivePreviewFrameBlob,
  getAuthToken,
  isHttpStatusError,
  livePreviewWebSocketUrl,
  pingLivePreview,
  startLivePreview,
  stopLivePreview,
} from "../../api";
import type { LivePreviewStatus, NodeInfo } from "../../types";
import { formatDateTime } from "../../utils";
import {
  formatLiveStreamPipelineStats,
  formatLiveStreamTelemetry,
  getLiveQualityPreset,
  LIVE_QUALITY_PRESETS,
  loadLiveQualityPreset,
  parseLiveBinaryFrame,
  saveLiveQualityPreset,
  supportsH264Mse,
  type LiveQualityPresetId,
} from "./livePreviewLogic";
import { LiveMsePlayer } from "./liveMsePlayer";
import { nodeIdentity } from "./utils";

const LIVE_POLL_MS = 1000;
const WS_HANDSHAKE_TIMEOUT_MS = 2000;
const WS_PING_MS = 2000;
const MSE_FIRST_FRAME_TIMEOUT_MS = 8000;
const TERMINAL_STATES = new Set(["ended", "error", "expired", "stopped"]);

type LivePreviewPhase = "starting" | "active" | "ended" | "error";

const ENDED_REASON_LABELS: Record<string, string> = {
  closed: "直播已关闭",
  lease_expired: "直播租约已失效",
  core_offline: "核心已离线，直播已结束",
  core_stream_closed: "核心推流连接已断开",
  node_stopped: "节点已停止运行，直播已结束",
  frame_timeout: "长时间未收到新画面，直播已超时结束",
  shutdown: "后端正在重启，直播已结束",
};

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
  const [qualityPresetId, setQualityPresetId] = useState<LiveQualityPresetId>(() => loadLiveQualityPreset());
  const [phase, setPhase] = useState<LivePreviewPhase>("starting");
  const [status, setStatus] = useState<LivePreviewStatus | null>(null);
  const [hasFrame, setHasFrame] = useState(false);
  const [frameDims, setFrameDims] = useState<{ width: number; height: number } | null>(null);
  const [transportMode, setTransportMode] = useState<"ws" | "poll">("ws");
  const [activeCodec, setActiveCodec] = useState<"h264" | "jpeg">("jpeg");
  const [sessionError, setSessionError] = useState("");
  const [frameError, setFrameError] = useState("");
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const activePreset = getLiveQualityPreset(qualityPresetId);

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
    let wsPingTimer: number | null = null;
    let handshakeTimer: number | null = null;
    let mseFirstFrameTimer: number | null = null;
    let ws: WebSocket | null = null;
    let msePlayer: LiveMsePlayer | null = null;
    let currentCodec: "h264" | "jpeg" = "jpeg";
    let h264FrameDelivered = false;
    let downgradeAttempted = false;
    let downgradingToJpeg = false;
    let wsEndedByServer = false;
    let fallbackStarted = false;
    let pingInFlight = false;
    let frameInFlight = false;
    let displayedFrameVersion = 0;
    let latestStatus: LivePreviewStatus | null = null;
    let decoding = false;
    let pendingBlob: Blob | null = null;

    setPhase("starting");
    setStatus(null);
    setHasFrame(false);
    setFrameDims(null);
    setTransportMode("ws");
    setActiveCodec("jpeg");
    setSessionError("");
    setFrameError("");
    onActiveChange(true);

    function clearTimers() {
      if (pollTimer !== null) {
        window.clearInterval(pollTimer);
        pollTimer = null;
      }
      if (wsPingTimer !== null) {
        window.clearInterval(wsPingTimer);
        wsPingTimer = null;
      }
      if (handshakeTimer !== null) {
        window.clearTimeout(handshakeTimer);
        handshakeTimer = null;
      }
      if (mseFirstFrameTimer !== null) {
        window.clearTimeout(mseFirstFrameTimer);
        mseFirstFrameTimer = null;
      }
    }

    function disposeMsePlayer() {
      if (mseFirstFrameTimer !== null) {
        window.clearTimeout(mseFirstFrameTimer);
        mseFirstFrameTimer = null;
      }
      if (msePlayer) {
        msePlayer.dispose();
        msePlayer = null;
      }
    }

    function ensureMsePlayer(): LiveMsePlayer | null {
      if (cancelled) return null;
      if (msePlayer) return msePlayer;
      const video = videoRef.current;
      if (!video) return null;
      msePlayer = new LiveMsePlayer(video, {
        onFrameReady: (dims) => {
          if (cancelled || currentCodec !== "h264") return;
          h264FrameDelivered = true;
          if (mseFirstFrameTimer !== null) {
            window.clearTimeout(mseFirstFrameTimer);
            mseFirstFrameTimer = null;
          }
          setFrameDims((prev) => (
            prev && prev.width === dims.width && prev.height === dims.height ? prev : dims
          ));
          setHasFrame(true);
          setFrameError("");
        },
        onError: () => {
          if (cancelled) return;
          void downgradeFromH264ToJpeg({ forcePoll: false });
        },
      });
      if (latestStatus?.codec_mime) {
        msePlayer.setCodecMime(latestStatus.codec_mime);
      }
      return msePlayer;
    }

    function armMseFirstFrameTimeout() {
      if (h264FrameDelivered || mseFirstFrameTimer !== null || cancelled) return;
      mseFirstFrameTimer = window.setTimeout(() => {
        mseFirstFrameTimer = null;
        if (!cancelled && !h264FrameDelivered && currentCodec === "h264") {
          void downgradeFromH264ToJpeg({ forcePoll: false });
        }
      }, MSE_FIRST_FRAME_TIMEOUT_MS);
    }

    function closeSocket(sendStop: boolean) {
      const current = ws;
      ws = null;
      if (!current) return;
      if (sendStop && current.readyState === WebSocket.OPEN) {
        try {
          current.send(JSON.stringify({ type: "stop" }));
        } catch {
          // Ignore send failures during close.
        }
      }
      try {
        current.onopen = null;
        current.onmessage = null;
        current.onerror = null;
        current.onclose = null;
        if (current.readyState === WebSocket.CONNECTING || current.readyState === WebSocket.OPEN) {
          current.close(1000);
        }
      } catch {
        // Ignore close errors.
      }
    }

    function releaseSession(nextStatus: LivePreviewStatus | null, message: string, { sendStop = true } = {}) {
      if (cancelled) return;
      clearTimers();
      closeSocket(sendStop);
      disposeMsePlayer();
      pollingController.abort();
      const endingSessionId = sessionId;
      sessionId = null;
      if (sendStop && endingSessionId) {
        void stopLivePreview(endingSessionId).catch(() => undefined);
      }
      if (nextStatus) setStatus(nextStatus);
      setPhase("ended");
      setSessionError(message);
      onActiveChange(false);
    }

    async function paintBlob(blob: Blob) {
      const canvas = canvasRef.current;
      if (!canvas || cancelled) return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      if (typeof createImageBitmap === "function") {
        const bitmap = await createImageBitmap(blob);
        try {
          if (cancelled) return;
          const width = bitmap.width;
          const height = bitmap.height;
          if (canvas.width !== width || canvas.height !== height) {
            canvas.width = width;
            canvas.height = height;
          }
          ctx.drawImage(bitmap, 0, 0);
          if (width > 0 && height > 0) {
            setFrameDims((prev) => (
              prev && prev.width === width && prev.height === height
                ? prev
                : { width, height }
            ));
          }
          setHasFrame(true);
          setFrameError("");
        } finally {
          bitmap.close();
        }
        return;
      }

      const objectUrl = URL.createObjectURL(blob);
      try {
        const img = await new Promise<HTMLImageElement>((resolve, reject) => {
          const element = new Image();
          element.onload = () => resolve(element);
          element.onerror = () => reject(new Error("frame decode failed"));
          element.src = objectUrl;
        });
        if (cancelled) return;
        const width = img.naturalWidth || img.width;
        const height = img.naturalHeight || img.height;
        if (canvas.width !== width || canvas.height !== height) {
          canvas.width = width;
          canvas.height = height;
        }
        ctx.drawImage(img, 0, 0);
        setFrameDims((prev) => (prev && prev.width === width && prev.height === height ? prev : { width, height }));
        setHasFrame(true);
        setFrameError("");
      } finally {
        URL.revokeObjectURL(objectUrl);
      }
    }

    function enqueueFrameBlob(blob: Blob) {
      if (cancelled) return;
      if (decoding) {
        pendingBlob = blob;
        return;
      }
      decoding = true;
      void (async () => {
        let current: Blob | null = blob;
        while (current && !cancelled) {
          try {
            await paintBlob(current);
          } catch (error) {
            if (!cancelled) setFrameError(readableError(error, "直播画面解码失败"));
          }
          current = pendingBlob;
          pendingBlob = null;
        }
        decoding = false;
      })();
    }

    async function loadFrameViaHttp(nextStatus: LivePreviewStatus) {
      const nextVersion = Number(nextStatus.frame_version) || 0;
      if (!sessionId || nextVersion <= displayedFrameVersion || frameInFlight) return;
      const expectedSessionId = sessionId;
      frameInFlight = true;
      try {
        const blob = await fetchLivePreviewFrameBlob(expectedSessionId, pollingController.signal);
        if (cancelled || sessionId !== expectedSessionId || !blob) return;
        displayedFrameVersion = nextVersion;
        enqueueFrameBlob(blob);
      } catch (error) {
        if (!pollingController.signal.aborted) setFrameError(readableError(error, "直播画面加载失败"));
      } finally {
        frameInFlight = false;
      }
    }

    function applyStatus(nextStatus: LivePreviewStatus, { fetchFrame }: { fetchFrame: boolean }) {
      if (cancelled) return;
      latestStatus = nextStatus;
      setStatus(nextStatus);
      const nextCodec: "h264" | "jpeg" = nextStatus.codec === "h264" ? "h264" : "jpeg";
      if (nextCodec !== currentCodec) {
        currentCodec = nextCodec;
        setActiveCodec(nextCodec);
        if (nextCodec === "jpeg") {
          disposeMsePlayer();
          h264FrameDelivered = false;
        }
      }
      if (nextCodec === "h264" && nextStatus.codec_mime && msePlayer) {
        msePlayer.setCodecMime(nextStatus.codec_mime);
      }
      if (TERMINAL_STATES.has(nextStatus.state)) {
        releaseSession(nextStatus, nextStatus.last_error || "直播会话已结束", { sendStop: false });
        return;
      }
      setPhase("active");
      setSessionError(nextStatus.last_error ?? "");
      if (fetchFrame) {
        void loadFrameViaHttp(nextStatus);
      }
    }

    async function downgradeFromH264ToJpeg({ forcePoll }: { forcePoll: boolean }) {
      if (cancelled || downgradingToJpeg) return;
      if (downgradeAttempted) {
        releaseSession(latestStatus, "直播播放失败，请点击重试", { sendStop: true });
        return;
      }
      downgradeAttempted = true;
      downgradingToJpeg = true;
      clearTimers();
      closeSocket(true);
      disposeMsePlayer();
      const endingSessionId = sessionId;
      sessionId = null;
      currentCodec = "jpeg";
      h264FrameDelivered = false;
      displayedFrameVersion = 0;
      fallbackStarted = false;
      setActiveCodec("jpeg");
      setHasFrame(false);
      setFrameDims(null);
      setFrameError("");
      setSessionError("");
      setPhase("starting");

      if (endingSessionId) {
        await stopLivePreview(endingSessionId).catch(() => undefined);
      }
      if (cancelled) return;

      try {
        const nextStatus = await startLivePreview(
          { core_id: coreId, node_id: nodeId, index: node.index },
          { max_edge: activePreset.max_edge, quality: activePreset.quality },
        );
        if (cancelled) {
          void stopLivePreview(nextStatus.session_id).catch(() => undefined);
          return;
        }
        sessionId = nextStatus.session_id;
        downgradingToJpeg = false;
        applyStatus(nextStatus, { fetchFrame: false });
        if (sessionId) {
          if (forcePoll || nextStatus.transport === "poll") {
            startHttpFallback();
          } else {
            connectWebSocket(sessionId, nextStatus.stream_url);
          }
        }
      } catch (error) {
        downgradingToJpeg = false;
        if (cancelled) return;
        setPhase("error");
        setSessionError(readableError(error, "切换兼容直播失败"));
        onActiveChange(false);
      }
    }

    async function pollStatus() {
      if (cancelled || !sessionId || pingInFlight) return;
      pingInFlight = true;
      try {
        const nextStatus = await pingLivePreview(sessionId, pollingController.signal);
        applyStatus(nextStatus, { fetchFrame: true });
      } catch (error) {
        if (cancelled) return;
        if (isHttpStatusError(error, 404) || isHttpStatusError(error, 410)) {
          releaseSession(latestStatus, "直播租约已失效", { sendStop: false });
        } else {
          setSessionError(readableError(error, "直播连接中断，正在重试"));
        }
      } finally {
        pingInFlight = false;
      }
    }

    function startHttpFallback(forcePoll = true) {
      if (cancelled || !sessionId || fallbackStarted) return;
      if (currentCodec === "h264") {
        void downgradeFromH264ToJpeg({ forcePoll });
        return;
      }
      fallbackStarted = true;
      if (wsPingTimer !== null) {
        window.clearInterval(wsPingTimer);
        wsPingTimer = null;
      }
      if (handshakeTimer !== null) {
        window.clearTimeout(handshakeTimer);
        handshakeTimer = null;
      }
      closeSocket(false);
      setTransportMode("poll");
      void pollStatus();
      if (pollTimer === null) {
        pollTimer = window.setInterval(() => void pollStatus(), LIVE_POLL_MS);
      }
    }

    function handleBinaryBuffer(buffer: ArrayBuffer) {
      const parsed = parseLiveBinaryFrame(buffer);
      if (parsed.format === "ldmp") {
        if (currentCodec !== "h264") return;
        const player = ensureMsePlayer();
        if (!player) return;
        armMseFirstFrameTimeout();
        player.pushPacket(parsed.kind, parsed.initGen, parsed.payload);
        return;
      }
      if (parsed.format === "jpeg") {
        if (currentCodec === "h264") {
          currentCodec = "jpeg";
          setActiveCodec("jpeg");
          disposeMsePlayer();
        }
        enqueueFrameBlob(new Blob([parsed.buffer], { type: "image/jpeg" }));
      }
    }

    function connectWebSocket(activeSessionId: string, streamPath?: string | null) {
      if (typeof WebSocket === "undefined") {
        startHttpFallback();
        return;
      }
      let socket: WebSocket;
      try {
        socket = new WebSocket(livePreviewWebSocketUrl(activeSessionId, streamPath));
      } catch {
        startHttpFallback();
        return;
      }
      ws = socket;
      socket.binaryType = "arraybuffer";

      let receivedServerMessage = false;
      handshakeTimer = window.setTimeout(() => {
        if (!cancelled && !receivedServerMessage && ws === socket) {
          startHttpFallback();
        }
      }, WS_HANDSHAKE_TIMEOUT_MS);

      socket.onopen = () => {
        if (cancelled || ws !== socket) return;
        try {
          socket.send(JSON.stringify({ type: "auth", token: getAuthToken() }));
        } catch {
          startHttpFallback();
          return;
        }
        wsPingTimer = window.setInterval(() => {
          if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
          try {
            socket.send(JSON.stringify({ type: "ping" }));
          } catch {
            startHttpFallback();
          }
        }, WS_PING_MS);
      };

      socket.onmessage = (event) => {
        if (cancelled || ws !== socket) return;
        if (!receivedServerMessage) {
          receivedServerMessage = true;
          if (handshakeTimer !== null) {
            window.clearTimeout(handshakeTimer);
            handshakeTimer = null;
          }
        }
        if (event.data instanceof ArrayBuffer) {
          handleBinaryBuffer(event.data);
          return;
        }
        if (event.data instanceof Blob) {
          void event.data.arrayBuffer().then((buffer) => {
            if (!cancelled && ws === socket) {
              handleBinaryBuffer(buffer);
            }
          }).catch(() => undefined);
          return;
        }
        if (typeof event.data === "string") {
          try {
            const message = JSON.parse(event.data) as {
              type?: string;
              payload?: LivePreviewStatus;
              reason?: string;
            };
            if (message.type === "status" && message.payload) {
              applyStatus(message.payload, { fetchFrame: false });
            } else if (message.type === "ended") {
              wsEndedByServer = true;
              const reasonText = (message.reason && ENDED_REASON_LABELS[message.reason])
                || latestStatus?.last_error
                || "直播会话已结束";
              releaseSession(latestStatus, reasonText, { sendStop: false });
            }
          } catch {
            // Ignore malformed status frame.
          }
        }
      };

      socket.onerror = () => {
        if (cancelled || ws !== socket || wsEndedByServer || downgradingToJpeg) return;
        startHttpFallback(!receivedServerMessage);
      };

      socket.onclose = (event) => {
        if (cancelled || ws !== socket || wsEndedByServer || downgradingToJpeg) return;
        ws = null;
        if (event.code === 1008) {
          releaseSession(latestStatus, event.reason || "直播认证失效或会话已结束", { sendStop: false });
          return;
        }
        startHttpFallback(!receivedServerMessage);
      };
    }

    async function openSession() {
      try {
        const preferredCodec = supportsH264Mse() ? "h264" : undefined;
        const nextStatus = await startLivePreview(
          { core_id: coreId, node_id: nodeId, index: node.index },
          {
            max_edge: activePreset.max_edge,
            quality: activePreset.quality,
            ...(preferredCodec ? { preferred_codec: preferredCodec } : {}),
          },
        );
        if (cancelled) {
          void stopLivePreview(nextStatus.session_id).catch(() => undefined);
          return;
        }
        sessionId = nextStatus.session_id;
        applyStatus(nextStatus, { fetchFrame: false });
        if (sessionId) {
          if (nextStatus.transport === "poll") {
            startHttpFallback();
          } else {
            connectWebSocket(sessionId, nextStatus.stream_url);
          }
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
      clearTimers();
      closeSocket(true);
      disposeMsePlayer();
      pollingController.abort();
      const endingSessionId = sessionId;
      sessionId = null;
      if (endingSessionId) void stopLivePreview(endingSessionId).catch(() => undefined);
      onActiveChange(false);
    };
  }, [activePreset.max_edge, activePreset.quality, attempt, coreId, node.index, nodeId, onActiveChange]);

  function handlePresetChange(nextId: LiveQualityPresetId) {
    if (nextId === qualityPresetId) return;
    saveLiveQualityPreset(nextId);
    setQualityPresetId(nextId);
  }

  const emptyMessage = phase === "starting"
    ? "正在建立直播..."
    : sessionError || frameError || (phase === "active" ? "等待首帧..." : "直播已结束");
  const statusLabel = phase === "starting"
    ? "连接中"
    : phase === "active"
      ? hasFrame ? "直播中" : "等待画面"
      : phase === "error" ? "启动失败" : "已结束";
  const canRetry = phase === "error" || phase === "ended";
  const telemetryText = formatLiveStreamTelemetry({
    width: frameDims?.width && frameDims.width > 0 ? frameDims.width : status?.width,
    height: frameDims?.height && frameDims.height > 0 ? frameDims.height : status?.height,
    fps: status?.fps,
    hasFrame,
    transportMode,
    captureMode: status?.capture_mode,
    codec: activeCodec,
  });
  const pipelineStatsText = transportMode === "ws"
    ? formatLiveStreamPipelineStats(status?.stream_stats, {
      codec: activeCodec,
      captureMode: status?.capture_mode,
    })
    : "";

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
          <div className="history-lightbox-title">
            <strong>节点 {node.index} 直播</strong>
            <span>{nodeIdentity(node)}</span>
          </div>
          <div className="live-preview-header-actions">
            <div className="live-quality-switch" role="group" aria-label="直播清晰度">
              {LIVE_QUALITY_PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className={`live-quality-option ${qualityPresetId === preset.id ? "active" : ""}`.trim()}
                  aria-pressed={qualityPresetId === preset.id}
                  onClick={() => handlePresetChange(preset.id)}
                >
                  {preset.label}
                </button>
              ))}
            </div>
            <button className="icon-button" type="button" title="关闭直播" aria-label="关闭直播" onClick={onClose}>
              <X size={18} />
            </button>
          </div>
        </div>
        <div className="history-lightbox-stage">
          <video
            ref={videoRef}
            className={`live-preview-video ${activeCodec === "h264" && hasFrame ? "" : "is-hidden"}`.trim()}
            autoPlay
            muted
            playsInline
            aria-label={`节点 ${node.index} H.264 直播画面`}
          />
          <canvas
            ref={canvasRef}
            className={`live-preview-canvas ${activeCodec !== "h264" && hasFrame ? "" : "is-hidden"}`.trim()}
            aria-label={`节点 ${node.index} 直播画面`}
          />
          {!hasFrame && (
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
          {telemetryText && (
            <span
              className="live-preview-telemetry mono tabular-nums"
              title={pipelineStatsText || undefined}
            >
              {telemetryText}
            </span>
          )}
          {pipelineStatsText && (
            <span className="live-preview-pipeline-stats mono tabular-nums">
              {pipelineStatsText}
            </span>
          )}
          {(frameError || (sessionError && hasFrame)) && (
            <span className="live-preview-error">{frameError || sessionError}</span>
          )}
          <div className="live-preview-footer-meta">
            <span className="live-preview-timestamp tabular-nums">
              {status?.last_frame_at ? `最近画面 ${formatDateTime(status.last_frame_at)}` : "尚无画面"}
            </span>
            {canRetry && (
              <button className="secondary-button" type="button" onClick={() => setAttempt((current) => current + 1)}>
                <RefreshCw size={15} />重试
              </button>
            )}
          </div>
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
