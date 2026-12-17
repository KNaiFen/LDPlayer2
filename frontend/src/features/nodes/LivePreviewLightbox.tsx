import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ArrowLeft, Hand, Home, Radio, RefreshCw, X } from "lucide-react";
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
  classifyLivePointerGesture,
  formatLiveStreamPipelineStats,
  formatLiveStreamTelemetry,
  getLiveQualityPreset,
  LIVE_QUALITY_PRESETS,
  LIVE_SWIPE_MIN_DISTANCE_PX,
  loadLiveQualityPreset,
  mapClientPointToLiveMedia,
  parseLiveBinaryFrame,
  saveLiveQualityPreset,
  supportsH264Mse,
  type LiveInputAck,
  type LiveInputCommand,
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
  const [interactiveIntent, setInteractiveIntent] = useState(false);
  const [inputFeedback, setInputFeedback] = useState<{ coords: string | null; error: string }>({
    coords: null,
    error: "",
  });
  const [ripples, setRipples] = useState<Array<{ id: number; x: number; y: number }>>([]);
  const [dragTrail, setDragTrail] = useState<{ x1: number; y1: number; x2: number; y2: number } | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const activeWsRef = useRef<WebSocket | null>(null);
  const stopChainRef = useRef<Promise<void>>(Promise.resolve());
  const inputSeqRef = useRef(0);
  const rippleSeqRef = useRef(0);
  const rippleTimersRef = useRef<Set<number>>(new Set());
  const inputErrorTimerRef = useRef<number | null>(null);
  const activePointerRef = useRef<{
    pointerId: number;
    startClientX: number;
    startClientY: number;
    startX: number;
    startY: number;
    startStageX: number;
    startStageY: number;
    startedAt: number;
    moved: boolean;
  } | null>(null);
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const activePreset = getLiveQualityPreset(qualityPresetId);

  const clearTransientGesture = useCallback(() => {
    activePointerRef.current = null;
    setDragTrail(null);
  }, []);

  const clearAllRipples = useCallback(() => {
    for (const timer of rippleTimersRef.current) {
      window.clearTimeout(timer);
    }
    rippleTimersRef.current.clear();
    setRipples([]);
  }, []);

  const showInputError = useCallback((message: string) => {
    if (inputErrorTimerRef.current !== null) {
      window.clearTimeout(inputErrorTimerRef.current);
      inputErrorTimerRef.current = null;
    }
    setInputFeedback((prev) => ({ ...prev, error: message }));
    inputErrorTimerRef.current = window.setTimeout(() => {
      inputErrorTimerRef.current = null;
      setInputFeedback((prev) => (prev.error === message ? { ...prev, error: "" } : prev));
    }, 3500);
  }, []);

  const spawnRipple = useCallback((x: number, y: number) => {
    const id = ++rippleSeqRef.current;
    setRipples((prev) => [...prev.slice(-5), { id, x, y }]);
    const timer = window.setTimeout(() => {
      rippleTimersRef.current.delete(timer);
      setRipples((prev) => prev.filter((item) => item.id !== id));
    }, 340);
    rippleTimersRef.current.add(timer);
  }, []);

  useEffect(() => () => {
    clearAllRipples();
    if (inputErrorTimerRef.current !== null) {
      window.clearTimeout(inputErrorTimerRef.current);
      inputErrorTimerRef.current = null;
    }
  }, [clearAllRipples]);

  useEffect(() => {
    // Cancel any in-flight pointer gesture if media codec or dimensions change.
    clearTransientGesture();
  }, [activeCodec, clearTransientGesture, frameDims?.height, frameDims?.width]);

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
    setInputFeedback({ coords: null, error: "" });
    clearTransientGesture();
    clearAllRipples();
    activeWsRef.current = null;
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
      if (activeWsRef.current === current) {
        activeWsRef.current = null;
      }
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
        const stopPromise = stopLivePreview(endingSessionId).catch(() => undefined).then(() => undefined);
        stopChainRef.current = stopChainRef.current.then(() => stopPromise);
      }
      if (nextStatus) setStatus(nextStatus);
      setInteractiveIntent(false);
      clearTransientGesture();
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
      if (nextStatus.input_supported === false) {
        setInteractiveIntent(false);
        clearTransientGesture();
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
      setInteractiveIntent(false);
      clearTransientGesture();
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
      setInteractiveIntent(false);
      clearTransientGesture();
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
        activeWsRef.current = socket;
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
            } & Partial<LiveInputAck>;
            if (message.type === "status" && message.payload) {
              applyStatus(message.payload, { fetchFrame: false });
            } else if (message.type === "input.ack") {
              if (message.ok) {
                if (inputErrorTimerRef.current !== null) {
                  window.clearTimeout(inputErrorTimerRef.current);
                  inputErrorTimerRef.current = null;
                }
                const nextCoords = typeof message.x === "number" && typeof message.y === "number"
                  ? `${message.x}, ${message.y}`
                  : message.action === "key"
                    ? (message.key === "back" ? "返回" : message.key === "home" ? "主页" : null)
                    : null;
                setInputFeedback((prev) => ({
                  coords: nextCoords ?? prev.coords,
                  error: "",
                }));
              } else {
                showInputError(typeof message.error === "string" && message.error ? message.error : "操控指令执行失败");
              }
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
        if (activeWsRef.current === socket) {
          activeWsRef.current = null;
        }
        if (event.code === 1008) {
          releaseSession(latestStatus, event.reason || "直播认证失效或会话已结束", { sendStop: false });
          return;
        }
        startHttpFallback(!receivedServerMessage);
      };
    }

    async function openSession() {
      try {
        // Wait for any previous clarity-switch teardown to release the global live lease first.
        await stopChainRef.current;
        if (cancelled) return;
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
        setInteractiveIntent(false);
        clearTransientGesture();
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
      if (endingSessionId) {
        const stopPromise = stopLivePreview(endingSessionId).catch(() => undefined).then(() => undefined);
        stopChainRef.current = stopChainRef.current.then(() => stopPromise);
      }
      clearTransientGesture();
      clearAllRipples();
      onActiveChange(false);
    };
  }, [
    activePreset.max_edge,
    activePreset.quality,
    attempt,
    clearAllRipples,
    clearTransientGesture,
    coreId,
    node.index,
    nodeId,
    onActiveChange,
    showInputError,
  ]);

  function handlePresetChange(nextId: LiveQualityPresetId) {
    if (nextId === qualityPresetId) return;
    clearTransientGesture();
    saveLiveQualityPreset(nextId);
    setQualityPresetId(nextId);
  }

  const inputSupported = transportMode === "ws" && status?.input_supported === true;
  const canToggleInteractive = interactiveIntent || (phase === "active" && hasFrame && inputSupported);
  const canInteract = interactiveIntent && phase === "active" && hasFrame && inputSupported;

  const sendLiveInput = useCallback((command: LiveInputCommand) => {
    const socket = activeWsRef.current;
    if (!canInteract || !socket || socket.readyState !== WebSocket.OPEN) {
      return;
    }
    const nextId = (inputSeqRef.current % 2_147_483_647) + 1;
    inputSeqRef.current = nextId;
    try {
      socket.send(JSON.stringify({ type: "input", id: nextId, ...command }));
    } catch {
      showInputError("发送操控指令失败");
    }
  }, [canInteract, showInputError]);

  const mapPointerEvent = useCallback((event: React.PointerEvent<HTMLDivElement>, clampToBounds: boolean) => {
    const stageEl = stageRef.current;
    const mediaEl = activeCodec === "h264" ? videoRef.current : canvasRef.current;
    if (!stageEl || !mediaEl) return null;
    const intrinsicWidth = activeCodec === "h264"
      ? (videoRef.current?.videoWidth || frameDims?.width || status?.width || 0)
      : (canvasRef.current?.width || frameDims?.width || status?.width || 0);
    const intrinsicHeight = activeCodec === "h264"
      ? (videoRef.current?.videoHeight || frameDims?.height || status?.height || 0)
      : (canvasRef.current?.height || frameDims?.height || status?.height || 0);
    return mapClientPointToLiveMedia({
      clientX: event.clientX,
      clientY: event.clientY,
      mediaRect: mediaEl.getBoundingClientRect(),
      stageRect: stageEl.getBoundingClientRect(),
      intrinsicWidth,
      intrinsicHeight,
      clampToBounds,
    });
  }, [activeCodec, frameDims?.height, frameDims?.width, status?.height, status?.width]);

  function handleStagePointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (!canInteract || !event.isPrimary) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    if (activePointerRef.current !== null) return;
    const mapped = mapPointerEvent(event, false);
    if (!mapped) return;
    event.preventDefault();
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // Ignore pointer capture failures on synthetic or unsupported targets.
    }
    activePointerRef.current = {
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startX: mapped.x,
      startY: mapped.y,
      startStageX: mapped.stageX,
      startStageY: mapped.stageY,
      startedAt: performance.now(),
      moved: false,
    };
  }

  function handleStagePointerMove(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    const mapped = mapPointerEvent(event, true);
    if (!mapped) return;
    const distance = Math.hypot(event.clientX - active.startClientX, event.clientY - active.startClientY);
    if (active.moved || distance >= LIVE_SWIPE_MIN_DISTANCE_PX) {
      active.moved = true;
      setDragTrail({
        x1: active.startStageX,
        y1: active.startStageY,
        x2: mapped.stageX,
        y2: mapped.stageY,
      });
    }
  }

  function handleStagePointerUp(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    activePointerRef.current = null;
    setDragTrail(null);
    try {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    } catch {
      // Ignore capture release failures.
    }
    if (!canInteract) return;
    const mapped = mapPointerEvent(event, true);
    const endX = mapped ? mapped.x : active.startX;
    const endY = mapped ? mapped.y : active.startY;
    const endStageX = mapped ? mapped.stageX : active.startStageX;
    const endStageY = mapped ? mapped.stageY : active.startStageY;
    const command = classifyLivePointerGesture({
      startClientX: active.startClientX,
      startClientY: active.startClientY,
      endClientX: event.clientX,
      endClientY: event.clientY,
      startX: active.startX,
      startY: active.startY,
      endX,
      endY,
      elapsedMs: performance.now() - active.startedAt,
    });
    spawnRipple(endStageX, endStageY);
    sendLiveInput(command);
  }

  function handleStagePointerCancel(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    clearTransientGesture();
  }

  function handleToggleInteractive() {
    if (!canToggleInteractive) return;
    setInteractiveIntent((prev) => {
      const next = !prev;
      clearTransientGesture();
      if (!next) {
        setInputFeedback({ coords: null, error: "" });
      }
      return next;
    });
  }

  const interactiveToggleTitle = interactiveIntent
    ? "退出实时操控"
    : !inputSupported
      ? "当前连接不支持实时操控"
      : !hasFrame
        ? "等待画面就绪"
        : "开启实时操控";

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
            <button
              type="button"
              className={`live-control-toggle ${interactiveIntent ? "active" : ""}`.trim()}
              aria-pressed={interactiveIntent}
              disabled={!canToggleInteractive}
              title={interactiveToggleTitle}
              onClick={handleToggleInteractive}
            >
              <Hand size={14} aria-hidden="true" />
              <span>操控</span>
            </button>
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
        <div
          ref={stageRef}
          className={`history-lightbox-stage live-preview-stage ${canInteract ? "is-interactive" : ""}`.trim()}
          onPointerDown={handleStagePointerDown}
          onPointerMove={handleStagePointerMove}
          onPointerUp={handleStagePointerUp}
          onPointerCancel={handleStagePointerCancel}
          onLostPointerCapture={handleStagePointerCancel}
        >
          <video
            ref={videoRef}
            className={`live-preview-video ${activeCodec === "h264" && hasFrame ? "" : "is-hidden"}`.trim()}
            autoPlay
            muted
            playsInline
            draggable={false}
            aria-label={`节点 ${node.index} H.264 直播画面`}
          />
          <canvas
            ref={canvasRef}
            className={`live-preview-canvas ${activeCodec !== "h264" && hasFrame ? "" : "is-hidden"}`.trim()}
            aria-label={`节点 ${node.index} 直播画面`}
          />
          {(dragTrail || ripples.length > 0) && (
            <div className="live-input-overlay" aria-hidden="true">
              {dragTrail && (
                <svg className="live-input-trail">
                  <line
                    x1={dragTrail.x1}
                    y1={dragTrail.y1}
                    x2={dragTrail.x2}
                    y2={dragTrail.y2}
                  />
                  <circle cx={dragTrail.x1} cy={dragTrail.y1} r={4} className="live-input-trail-start" />
                  <circle cx={dragTrail.x2} cy={dragTrail.y2} r={6} className="live-input-trail-end" />
                </svg>
              )}
              {ripples.map((ripple) => (
                <span
                  key={ripple.id}
                  className="live-input-ripple"
                  style={{ left: `${ripple.x}px`, top: `${ripple.y}px` }}
                />
              ))}
            </div>
          )}
          {!hasFrame && (
            <div className={`history-lightbox-empty ${phase === "error" || phase === "ended" ? "error" : ""}`}>
              {emptyMessage}
            </div>
          )}
        </div>
        {interactiveIntent && (
          <div className="live-control-bar" role="toolbar" aria-label="模拟器快捷操控">
            <div className="live-control-status">
              <span className={`live-control-dot ${canInteract ? "ready" : "waiting"}`} aria-hidden="true" />
              <span className="live-control-label">{canInteract ? "操控中" : "等待画面"}</span>
              {inputFeedback.coords && (
                <span className="live-control-coords mono tabular-nums">{inputFeedback.coords}</span>
              )}
              {inputFeedback.error && (
                <span className="live-control-error">{inputFeedback.error}</span>
              )}
            </div>
            <div className="live-control-keys">
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                onClick={() => sendLiveInput({ action: "key", key: "back" })}
              >
                <ArrowLeft size={13} aria-hidden="true" />
                <span>返回</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                onClick={() => sendLiveInput({ action: "key", key: "home" })}
              >
                <Home size={13} aria-hidden="true" />
                <span>主页</span>
              </button>
            </div>
          </div>
        )}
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
