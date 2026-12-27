import { useEffect, useRef, useState } from "react";
import {
  fetchLivePreviewFrameBlob,
  getAuthToken,
  isHttpStatusError,
  livePreviewWebSocketUrl,
  pingLivePreview,
  startLivePreview,
  stopLivePreview,
} from "../../api";
import type { LiveInputCommand, LiveInputKey, LivePreviewStatus, NodeInfo } from "../../types";
import { LiveMsePlayer } from "./liveMsePlayer";
import {
  isExtendedLiveInputKey,
  parseLiveBinaryFrame,
  queueLiveSessionOperation,
  startQueuedLiveSession,
  supportsH264Mse,
  validateLiveInputText,
  type LiveInputAck,
  type LiveQualityPreset,
} from "./livePreviewLogic";

const LIVE_POLL_MS = 1000;
const WS_HANDSHAKE_TIMEOUT_MS = 2000;
const WS_PING_MS = 2000;
const MSE_FIRST_FRAME_TIMEOUT_MS = 8000;
const LIVE_INPUT_ACK_TIMEOUT_MS = 4000;
const TERMINAL_STATES = new Set(["ended", "error", "expired", "stopped"]);

type LivePreviewPhase = "starting" | "active" | "ended" | "error";
type FrameDimensions = { width: number; height: number };
type PendingJpeg = { blob: Blob; epoch: number; expectedSize?: FrameDimensions };

const ENDED_REASON_LABELS: Record<string, string> = {
  closed: "直播已关闭",
  lease_expired: "直播租约已失效",
  core_offline: "核心已离线，直播已结束",
  core_stream_closed: "核心推流连接已断开",
  node_stopped: "节点已停止运行，直播已结束",
  frame_timeout: "长时间未收到新画面，直播已超时结束",
  shutdown: "后端正在重启，直播已结束",
  core_credentials_changed: "Core 凭据已变更，直播已结束",
};

type LivePreviewControlCallbacks = {
  onInputAck: (message: Partial<LiveInputAck>) => void;
  clearInteractiveIntent: () => void;
  clearInputFeedback: () => void;
  clearTransientGesture: () => void;
  clearAllRipples: () => void;
};

export type LiveInputDispatchResult = {
  ok: boolean;
  id?: number;
  error?: string;
};

type PendingLiveInput = {
  epoch: number;
  seq: number;
  action: LiveInputCommand["action"];
  timer: ReturnType<typeof setTimeout>;
};

export function useLivePreviewSession({
  node,
  preset,
  attempt,
  onActiveChange,
  controlCallbacks,
}: {
  node: NodeInfo;
  preset: LiveQualityPreset;
  attempt: number;
  onActiveChange: (active: boolean) => void;
  controlCallbacks: LivePreviewControlCallbacks;
}) {
  const [phase, setPhase] = useState<LivePreviewPhase>("starting");
  const [status, setStatus] = useState<LivePreviewStatus | null>(null);
  const [hasFrame, setHasFrame] = useState(false);
  const [frameDims, setFrameDims] = useState<FrameDimensions | null>(null);
  const [transportMode, setTransportMode] = useState<"ws" | "poll">("ws");
  const [activeCodec, setActiveCodec] = useState<"h264" | "jpeg">("jpeg");
  const [sessionError, setSessionError] = useState("");
  const [frameError, setFrameError] = useState("");
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const activeWsRef = useRef<WebSocket | null>(null);
  const readyFrameRef = useRef<FrameDimensions | null>(null);
  const phaseRef = useRef<LivePreviewPhase>(phase);
  phaseRef.current = phase;
  const statusRef = useRef<LivePreviewStatus | null>(status);
  statusRef.current = status;
  const hasFrameRef = useRef<boolean>(hasFrame);
  hasFrameRef.current = hasFrame;
  const transportModeRef = useRef<"ws" | "poll">(transportMode);
  transportModeRef.current = transportMode;
  const inputSeqRef = useRef(0);
  const inputEpochRef = useRef(0);
  const latestInputFeedbackSeqRef = useRef(0);
  const pendingInputsRef = useRef<Map<number, PendingLiveInput>>(new Map());
  const coreId = node.core_id ?? "default";
  const nodeId = node.node_id ?? node.index;
  const nodeIndex = node.index;
  const { max_edge: maxEdge, quality } = preset;
  // The running session delivers ACKs and resets controls without reconnecting.
  const controlCallbacksRef = useRef(controlCallbacks);
  controlCallbacksRef.current = controlCallbacks;

  function resetPendingInputs() {
    inputEpochRef.current += 1;
    for (const entry of pendingInputsRef.current.values()) {
      window.clearTimeout(entry.timer);
    }
    pendingInputsRef.current.clear();
  }

  function sendLiveCommand(
    command: LiveInputCommand,
    options?: { requireFrame?: boolean },
  ): LiveInputDispatchResult {
    const socket = activeWsRef.current;
    const currentStatus = statusRef.current;
    if (
      transportModeRef.current !== "ws"
      || phaseRef.current !== "active"
      || currentStatus?.input_supported !== true
      || !socket
      || socket.readyState !== WebSocket.OPEN
    ) {
      return { ok: false, error: "当前连接不支持实时操控" };
    }

    let payload: LiveInputCommand = command;
    const requireFrame = options?.requireFrame ?? (command.action === "tap" || command.action === "swipe");
    if (command.action === "text") {
      if (currentStatus.input_text_supported !== true) {
        return { ok: false, error: "当前 Core 版本暂不支持键盘文本输入" };
      }
      const validated = validateLiveInputText(command.text);
      if (!validated.ok) {
        return { ok: false, error: validated.error };
      }
      payload = { action: "text", text: validated.text };
    } else if (command.action === "key" && isExtendedLiveInputKey(command.key)) {
      if (currentStatus.input_text_supported !== true) {
        return { ok: false, error: "当前 Core 版本暂不支持扩展编辑键" };
      }
    } else if (command.action === "tap" || command.action === "swipe") {
      const frame = readyFrameRef.current;
      if (!hasFrameRef.current || !frame || frame.width < 1 || frame.height < 1 || frame.width > 4096 || frame.height > 4096) {
        return { ok: false, error: "等待画面就绪" };
      }
      payload = { ...command, frame_width: frame.width, frame_height: frame.height };
    } else if (requireFrame && !hasFrameRef.current) {
      return { ok: false, error: "等待画面就绪" };
    }

    const seq = ++inputSeqRef.current;
    const id = ((seq - 1) % 2_147_483_647) + 1;
    const epoch = inputEpochRef.current;
    const action = payload.action;
    try {
      socket.send(JSON.stringify({ type: "input", id, ...payload }));
    } catch {
      latestInputFeedbackSeqRef.current = seq;
      return { ok: false, error: "发送操控指令失败" };
    }
    const timer = window.setTimeout(() => {
      pendingInputsRef.current.delete(id);
      if (epoch !== inputEpochRef.current || seq < latestInputFeedbackSeqRef.current) return;
      latestInputFeedbackSeqRef.current = seq;
      controlCallbacksRef.current.onInputAck({
        id,
        action,
        ok: false,
        error: "操控结果未确认",
      });
    }, LIVE_INPUT_ACK_TIMEOUT_MS);
    pendingInputsRef.current.set(id, { epoch, seq, action, timer });
    return { ok: true, id };
  }

  function sendLiveKey(key: LiveInputKey): LiveInputDispatchResult {
    return sendLiveCommand({ action: "key", key }, { requireFrame: false });
  }

  function sendLiveText(text: string): LiveInputDispatchResult {
    return sendLiveCommand({ action: "text", text }, { requireFrame: false });
  }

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
    let waitingForH264Init = false;
    let downgradeAttempted = false;
    let downgradingToJpeg = false;
    let wsEndedByServer = false;
    let fallbackStarted = false;
    let pingInFlight = false;
    let frameInFlight = false;
    let displayedFrameVersion = 0;
    let latestStatus: LivePreviewStatus | null = null;
    let decoding = false;
    let mediaEpoch = 0;
    let pendingBlob: PendingJpeg | null = null;
    let jpegSinceStatus: Blob | null = null;

    phaseRef.current = "starting";
    statusRef.current = null;
    hasFrameRef.current = false;
    transportModeRef.current = "ws";
    setPhase("starting");
    setStatus(null);
    setHasFrame(false);
    setFrameDims(null);
    setTransportMode("ws");
    setActiveCodec("jpeg");
    setSessionError("");
    setFrameError("");
    readyFrameRef.current = null;
    resetPendingInputs();
    controlCallbacksRef.current.clearInputFeedback();
    controlCallbacksRef.current.clearTransientGesture();
    controlCallbacksRef.current.clearAllRipples();
    activeWsRef.current = null;
    onActiveChange(true);

    function resetMediaFrame() {
      mediaEpoch += 1;
      pendingBlob = null;
      jpegSinceStatus = null;
      readyFrameRef.current = null;
      h264FrameDelivered = false;
      hasFrameRef.current = false;
      setHasFrame(false);
      setFrameDims(null);
      setFrameError("");
      controlCallbacksRef.current.clearTransientGesture();
      if (mseFirstFrameTimer !== null) {
        window.clearTimeout(mseFirstFrameTimer);
        mseFirstFrameTimer = null;
      }
      if (currentCodec === "h264") armMseFirstFrameTimeout();
    }

    function publishMediaFrame(dims: FrameDimensions) {
      const previousFrame = readyFrameRef.current;
      if (!previousFrame || previousFrame.width !== dims.width || previousFrame.height !== dims.height) {
        controlCallbacksRef.current.clearTransientGesture();
        readyFrameRef.current = dims;
        setFrameDims(dims);
      }
      hasFrameRef.current = true;
      setHasFrame(true);
      setFrameError("");
    }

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
        onInitGenerationChange: () => {
          waitingForH264Init = false;
          resetMediaFrame();
        },
        onFrameReady: (dims) => {
          if (cancelled || !sessionId || currentCodec !== "h264" || waitingForH264Init) return;
          if (latestStatus?.width && latestStatus.height
            && (dims.width !== latestStatus.width || dims.height !== latestStatus.height)) return;
          h264FrameDelivered = true;
          if (mseFirstFrameTimer !== null) {
            window.clearTimeout(mseFirstFrameTimer);
            mseFirstFrameTimer = null;
          }
          publishMediaFrame(dims);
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
      if (h264FrameDelivered || mseFirstFrameTimer !== null || cancelled || !sessionId) return;
      mseFirstFrameTimer = window.setTimeout(() => {
        mseFirstFrameTimer = null;
        if (!cancelled && !h264FrameDelivered && currentCodec === "h264") {
          void downgradeFromH264ToJpeg({ forcePoll: false });
        }
      }, MSE_FIRST_FRAME_TIMEOUT_MS);
    }

    function closeSocket() {
      const current = ws;
      ws = null;
      if (activeWsRef.current === current) {
        activeWsRef.current = null;
      }
      if (!current) return;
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
      closeSocket();
      disposeMsePlayer();
      pollingController.abort();
      const endingSessionId = sessionId;
      sessionId = null;
      if (sendStop && endingSessionId) queueLiveSessionStop(endingSessionId);
      resetMediaFrame();
      resetPendingInputs();
      if (nextStatus) {
        statusRef.current = nextStatus;
        setStatus(nextStatus);
      }
      controlCallbacksRef.current.clearInteractiveIntent();
      controlCallbacksRef.current.clearInputFeedback();
      phaseRef.current = "ended";
      setPhase("ended");
      setSessionError(message);
      onActiveChange(false);
    }

    function canPaintJpeg(epoch: number) {
      return !cancelled && sessionId !== null && currentCodec === "jpeg" && mediaEpoch === epoch;
    }

    async function paintBlob({ blob, epoch, expectedSize }: PendingJpeg) {
      const canvas = canvasRef.current;
      if (!canvas || !canPaintJpeg(epoch)) return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;

      const draw = (frame: CanvasImageSource, width: number, height: number) => {
        if (!canPaintJpeg(epoch)) return;
        if (expectedSize && (width !== expectedSize.width || height !== expectedSize.height)) return;
        if (canvas.width !== width || canvas.height !== height) {
          canvas.width = width;
          canvas.height = height;
        }
        ctx.drawImage(frame, 0, 0);
        publishMediaFrame({ width, height });
      };

      if (typeof createImageBitmap === "function") {
        const bitmap = await createImageBitmap(blob);
        try {
          draw(bitmap, bitmap.width, bitmap.height);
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
        draw(img, img.naturalWidth, img.naturalHeight);
      } finally {
        URL.revokeObjectURL(objectUrl);
      }
    }

    function enqueueFrameBlob(blob: Blob, expectedSize?: FrameDimensions) {
      if (!canPaintJpeg(mediaEpoch)) return;
      const entry = { blob, epoch: mediaEpoch, expectedSize };
      if (decoding) {
        pendingBlob = entry;
        return;
      }
      decoding = true;
      void (async () => {
        let current: PendingJpeg | null = entry;
        while (current && !cancelled) {
          try {
            await paintBlob(current);
          } catch (error) {
            if (canPaintJpeg(current.epoch)) setFrameError(readableError(error, "直播画面解码失败"));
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
      const epoch = mediaEpoch;
      frameInFlight = true;
      try {
        const blob = await fetchLivePreviewFrameBlob(expectedSessionId, pollingController.signal);
        if (!canPaintJpeg(epoch) || sessionId !== expectedSessionId || !blob) return;
        displayedFrameVersion = nextVersion;
        enqueueFrameBlob(blob);
      } catch (error) {
        if (canPaintJpeg(epoch)) setFrameError(readableError(error, "直播画面加载失败"));
      } finally {
        frameInFlight = false;
      }
    }

    function applyStatus(nextStatus: LivePreviewStatus, { fetchFrame }: { fetchFrame: boolean }) {
      if (cancelled || !sessionId) return;
      const previous = latestStatus;
      latestStatus = nextStatus;
      statusRef.current = nextStatus;
      setStatus(nextStatus);
      if (TERMINAL_STATES.has(nextStatus.state)) {
        releaseSession(nextStatus, nextStatus.last_error || "直播会话已结束", { sendStop: false });
        return;
      }
      const nextCodec: "h264" | "jpeg" = nextStatus.codec === "h264" ? "h264" : "jpeg";
      const codecChanged = nextCodec !== currentCodec;
      const mimeChanged = (previous?.codec_mime ?? null) !== (nextStatus.codec_mime ?? null);
      const dimensionsChanged = (previous?.width ?? null) !== (nextStatus.width ?? null)
        || (previous?.height ?? null) !== (nextStatus.height ?? null);
      // The JPEG Viewer sends an ordinary frame before its updated status.
      const precedingJpeg = !codecChanged && nextCodec === "jpeg" && previous
        && nextStatus.frame_version > previous.frame_version ? jpegSinceStatus : null;
      jpegSinceStatus = null;
      if (nextCodec === "h264" && previous?.codec_mime && (mimeChanged || dimensionsChanged)) waitingForH264Init = true;
      if (codecChanged) {
        currentCodec = nextCodec;
        setActiveCodec(nextCodec);
        if (nextCodec === "jpeg") {
          waitingForH264Init = false;
          disposeMsePlayer();
        }
      }
      if (codecChanged || mimeChanged || dimensionsChanged) {
        resetMediaFrame();
        if (precedingJpeg && nextStatus.width && nextStatus.height) {
          enqueueFrameBlob(precedingJpeg, { width: nextStatus.width, height: nextStatus.height });
        }
      }
      if (nextCodec === "h264" && nextStatus.codec_mime && msePlayer) {
        msePlayer.setCodecMime(nextStatus.codec_mime);
      }
      if (nextStatus.input_supported === false && previous?.input_supported === true) {
        resetPendingInputs();
        controlCallbacksRef.current.clearInteractiveIntent();
        controlCallbacksRef.current.clearTransientGesture();
        controlCallbacksRef.current.clearInputFeedback();
      }
      phaseRef.current = "active";
      setPhase("active");
      setSessionError(nextStatus.last_error ?? "");
      if (fetchFrame) {
        void loadFrameViaHttp(nextStatus);
      }
    }

    function startSession(preferredCodec?: "h264", forcePoll = false, previousSessionId?: string | null) {
      return startQueuedLiveSession({
        start: () => startLivePreview(
          { core_id: coreId, node_id: nodeId, index: nodeIndex },
          { max_edge: maxEdge, quality, preferred_codec: preferredCodec },
        ),
        stop: stopReleasedLiveSession,
        cancelled: () => cancelled,
        previousSessionId,
        onStarted: (nextStatus) => {
          sessionId = nextStatus.session_id;
          downgradingToJpeg = false;
          applyStatus(nextStatus, { fetchFrame: false });
          if (sessionId) {
            if (forcePoll || nextStatus.transport === "poll") startHttpFallback();
            else connectWebSocket(sessionId, nextStatus.stream_url);
          }
        },
      });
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
      closeSocket();
      disposeMsePlayer();
      const endingSessionId = sessionId;
      sessionId = null;
      currentCodec = "jpeg";
      displayedFrameVersion = 0;
      fallbackStarted = false;
      setActiveCodec("jpeg");
      resetMediaFrame();
      latestStatus = null;
      statusRef.current = null;
      setFrameError("");
      setSessionError("");
      resetPendingInputs();
      controlCallbacksRef.current.clearInteractiveIntent();
      controlCallbacksRef.current.clearInputFeedback();
      phaseRef.current = "starting";
      setPhase("starting");

      try {
        await startSession(undefined, forcePoll, endingSessionId);
      } catch (error) {
        downgradingToJpeg = false;
        if (cancelled) {
          reportLiveSessionCleanupError(error);
          return;
        }
        phaseRef.current = "error";
        setPhase("error");
        setSessionError(readableError(error, "切换兼容直播失败"));
        onActiveChange(false);
      }
    }

    async function pollStatus() {
      if (cancelled || !sessionId || pingInFlight) return;
      const expectedSessionId = sessionId;
      pingInFlight = true;
      try {
        const nextStatus = await pingLivePreview(expectedSessionId, pollingController.signal);
        if (sessionId === expectedSessionId) applyStatus(nextStatus, { fetchFrame: true });
      } catch (error) {
        if (cancelled || sessionId !== expectedSessionId) return;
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
      closeSocket();
      resetPendingInputs();
      controlCallbacksRef.current.clearInteractiveIntent();
      controlCallbacksRef.current.clearTransientGesture();
      controlCallbacksRef.current.clearInputFeedback();
      transportModeRef.current = "poll";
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
        player.pushPacket(parsed.kind, parsed.initGen, parsed.payload);
        return;
      }
      if (parsed.format === "jpeg") {
        if (currentCodec === "h264") {
          currentCodec = "jpeg";
          setActiveCodec("jpeg");
          disposeMsePlayer();
          resetMediaFrame();
        }
        jpegSinceStatus = new Blob([parsed.buffer], { type: "image/jpeg" });
        enqueueFrameBlob(jpegSinceStatus);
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
          const epoch = mediaEpoch;
          void event.data.arrayBuffer().then((buffer) => {
            if (!cancelled && ws === socket && epoch === mediaEpoch) {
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
              if (typeof message.id === "number") {
                const pending = pendingInputsRef.current.get(message.id);
                if (!pending || pending.epoch !== inputEpochRef.current) return;
                window.clearTimeout(pending.timer);
                pendingInputsRef.current.delete(message.id);
                if (pending.seq < latestInputFeedbackSeqRef.current) return;
                latestInputFeedbackSeqRef.current = pending.seq;
              }
              controlCallbacksRef.current.onInputAck(message);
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
        setSessionError("直播 WebSocket 连接异常，等待连接关闭");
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
        await startSession(supportsH264Mse() ? "h264" : undefined);
      } catch (error) {
        if (cancelled) {
          reportLiveSessionCleanupError(error);
          return;
        }
        resetPendingInputs();
        controlCallbacksRef.current.clearInteractiveIntent();
        controlCallbacksRef.current.clearTransientGesture();
        phaseRef.current = "error";
        setPhase("error");
        setSessionError(readableError(error, "直播启动失败"));
        onActiveChange(false);
      }
    }

    void openSession();
    return () => {
      cancelled = true;
      clearTimers();
      closeSocket();
      disposeMsePlayer();
      pollingController.abort();
      const endingSessionId = sessionId;
      sessionId = null;
      if (endingSessionId) queueLiveSessionStop(endingSessionId);
      readyFrameRef.current = null;
      resetPendingInputs();
      controlCallbacksRef.current.clearInputFeedback();
      controlCallbacksRef.current.clearTransientGesture();
      controlCallbacksRef.current.clearAllRipples();
      onActiveChange(false);
    };
  }, [maxEdge, quality, attempt, coreId, nodeIndex, nodeId, onActiveChange]);

  return {
    phase,
    status,
    hasFrame,
    frameDims,
    transportMode,
    activeCodec,
    sessionError,
    frameError,
    canvasRef,
    videoRef,
    activeWsRef,
    readyFrameRef,
    sendLiveCommand,
    sendLiveKey,
    sendLiveText,
  };
}

async function stopReleasedLiveSession(sessionId: string) {
  try {
    await stopLivePreview(sessionId);
  } catch (error) {
    if (!isHttpStatusError(error, 404) && !isHttpStatusError(error, 410)) throw error;
  }
}

function reportLiveSessionCleanupError(error: unknown) {
  console.warn("直播会话清理失败", error);
}

function queueLiveSessionStop(sessionId: string) {
  void queueLiveSessionOperation(() => stopReleasedLiveSession(sessionId)).catch(reportLiveSessionCleanupError);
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
