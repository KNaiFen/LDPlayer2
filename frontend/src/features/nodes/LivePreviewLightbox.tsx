import React, { useCallback, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowLeft,
  Gamepad2,
  Hand,
  Home,
  Layers,
  Play,
  Radio,
  RefreshCw,
  Shield,
  Square,
  Terminal,
  X,
} from "lucide-react";
import type { LiveInputCommand, NodeInfo } from "../../types";
import { formatDateTime } from "../../utils";
import { useLightboxCloseButton } from "../shared/useLightboxCloseButton";
import {
  classifyLivePointerGesture,
  formatLiveInputAckFeedback,
  formatLiveStreamPipelineStats,
  formatLiveStreamTelemetry,
  getLiveQualityPreset,
  LIVE_QUALITY_PRESETS,
  LIVE_SWIPE_MIN_DISTANCE_PX,
  loadLiveQualityPreset,
  mapClientPointToLiveMedia,
  saveLiveQualityPreset,
  type LiveInputAck,
  type LiveQualityPresetId,
} from "./livePreviewLogic";
import { useLivePreviewSession } from "./useLivePreviewSession";
import { nodeIdentity } from "./utils";

const LIVE_INPUT_ACK_TIMEOUT_MS = 4000;

export function LivePreviewLightbox({
  node,
  onClose,
  onActiveChange,
}: {
  node: NodeInfo;
  onClose: () => void;
  onActiveChange: (active: boolean) => void;
}) {
  const { dialog, closeButton } = useLightboxCloseButton(onClose);
  const [attempt, setAttempt] = useState(0);
  const [qualityPresetId, setQualityPresetId] = useState<LiveQualityPresetId>(() => loadLiveQualityPreset());
  const [interactiveIntent, setInteractiveIntent] = useState(false);
  const [inputFeedback, setInputFeedback] = useState<{ coords: string | null; error: string }>({
    coords: null,
    error: "",
  });
  const [ripples, setRipples] = useState<Array<{ id: number; x: number; y: number }>>([]);
  const [dragTrail, setDragTrail] = useState<{ x1: number; y1: number; x2: number; y2: number } | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const inputSeqRef = useRef(0);
  const interactiveEpochRef = useRef(0);
  const latestInputFeedbackSeqRef = useRef(0);
  const pendingInputsRef = useRef(new Map<number, { epoch: number; seq: number; timer: number }>());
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

  const clearInputFeedback = useCallback(() => {
    interactiveEpochRef.current += 1;
    for (const { timer } of pendingInputsRef.current.values()) window.clearTimeout(timer);
    pendingInputsRef.current.clear();
    if (inputErrorTimerRef.current !== null) {
      window.clearTimeout(inputErrorTimerRef.current);
      inputErrorTimerRef.current = null;
    }
    setInputFeedback({ coords: null, error: "" });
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

  const handleInputAck = useCallback((message: Partial<LiveInputAck>) => {
    if (typeof message.id !== "number") return;
    const pending = pendingInputsRef.current.get(message.id);
    if (!pending || pending.epoch !== interactiveEpochRef.current) return;
    window.clearTimeout(pending.timer);
    pendingInputsRef.current.delete(message.id);
    if (pending.seq < latestInputFeedbackSeqRef.current) return;
    latestInputFeedbackSeqRef.current = pending.seq;
    if (message.ok) {
      if (inputErrorTimerRef.current !== null) {
        window.clearTimeout(inputErrorTimerRef.current);
        inputErrorTimerRef.current = null;
      }
      const nextCoords = formatLiveInputAckFeedback(message);
      setInputFeedback((prev) => ({
        coords: nextCoords ?? prev.coords,
        error: "",
      }));
    } else {
      showInputError(typeof message.error === "string" && message.error ? message.error : "操控指令执行失败");
    }
  }, [showInputError]);

  const {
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
  } = useLivePreviewSession({
    node,
    preset: activePreset,
    attempt,
    onActiveChange,
    controlCallbacks: {
      onInputAck: handleInputAck,
      clearInteractiveIntent: () => setInteractiveIntent(false),
      clearInputFeedback,
      clearTransientGesture,
      clearAllRipples,
    },
  });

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
    const frame = readyFrameRef.current;
    if (!canInteract || !frame || !socket || socket.readyState !== WebSocket.OPEN) {
      return;
    }
    if (command.action === "tap" || command.action === "swipe") {
      if (frame.width < 1 || frame.height < 1 || frame.width > 4096 || frame.height > 4096) return;
      command = { ...command, frame_width: frame.width, frame_height: frame.height };
    }
    const seq = ++inputSeqRef.current;
    const id = ((seq - 1) % 2_147_483_647) + 1;
    const epoch = interactiveEpochRef.current;
    try {
      socket.send(JSON.stringify({ type: "input", id, ...command }));
    } catch {
      latestInputFeedbackSeqRef.current = seq;
      showInputError("发送操控指令失败");
      return;
    }
    const timer = window.setTimeout(() => {
      pendingInputsRef.current.delete(id);
      if (epoch !== interactiveEpochRef.current || seq < latestInputFeedbackSeqRef.current) return;
      latestInputFeedbackSeqRef.current = seq;
      showInputError("操控结果未确认");
    }, LIVE_INPUT_ACK_TIMEOUT_MS);
    pendingInputsRef.current.set(id, { epoch, seq, timer });
  }, [activeWsRef, canInteract, readyFrameRef, showInputError]);

  const mapPointerEvent = useCallback((event: React.PointerEvent<HTMLDivElement>, clampToBounds: boolean) => {
    const stageEl = stageRef.current;
    const mediaEl = activeCodec === "h264" ? videoRef.current : canvasRef.current;
    const frame = readyFrameRef.current;
    if (!stageEl || !mediaEl || !frame) return null;
    return mapClientPointToLiveMedia({
      clientX: event.clientX,
      clientY: event.clientY,
      mediaRect: mediaEl.getBoundingClientRect(),
      stageRect: stageEl.getBoundingClientRect(),
      intrinsicWidth: frame.width,
      intrinsicHeight: frame.height,
      clampToBounds,
    });
  }, [activeCodec, canvasRef, readyFrameRef, videoRef]);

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
    const distance = Math.hypot(event.clientX - active.startClientX, event.clientY - active.startClientY);
    const mapped = mapPointerEvent(event, active.moved && distance >= LIVE_SWIPE_MIN_DISTANCE_PX);
    const command = classifyLivePointerGesture({
      startClientX: active.startClientX,
      startClientY: active.startClientY,
      endClientX: event.clientX,
      endClientY: event.clientY,
      startX: active.startX,
      startY: active.startY,
      endX: mapped?.x ?? null,
      endY: mapped?.y ?? null,
      elapsedMs: performance.now() - active.startedAt,
      moved: active.moved,
    });
    if (!command || !mapped) return;
    spawnRipple(mapped.stageX, mapped.stageY);
    sendLiveInput(command);
  }

  function handleStagePointerCancel(event: React.PointerEvent<HTMLDivElement>) {
    const active = activePointerRef.current;
    if (!active || active.pointerId !== event.pointerId) return;
    clearTransientGesture();
  }

  function handleToggleInteractive() {
    if (!canToggleInteractive) return;
    clearTransientGesture();
    if (interactiveIntent) clearInputFeedback();
    setInteractiveIntent(!interactiveIntent);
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
        ref={dialog}
        className={`history-lightbox live-preview-lightbox${interactiveIntent ? " has-controls" : ""}`}
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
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
            <button ref={closeButton} className="icon-button" type="button" title="关闭直播" aria-label="关闭直播" onClick={onClose}>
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
                title="返回上一页"
                onClick={() => sendLiveInput({ action: "key", key: "back" })}
              >
                <ArrowLeft size={13} aria-hidden="true" />
                <span>返回</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="返回桌面"
                onClick={() => sendLiveInput({ action: "key", key: "home" })}
              >
                <Home size={13} aria-hidden="true" />
                <span>主页</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="打开最近任务列表切换后台应用"
                onClick={() => sendLiveInput({ action: "key", key: "app_switch" })}
              >
                <Layers size={13} aria-hidden="true" />
                <span>多任务</span>
              </button>
              <span className="live-control-divider" aria-hidden="true" />
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="切换到游戏前台"
                onClick={() => sendLiveInput({ action: "switch_app", target: "game" })}
              >
                <Gamepad2 size={13} aria-hidden="true" />
                <span>游戏</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="切换到脚本执行器"
                onClick={() => sendLiveInput({ action: "switch_app", target: "executor" })}
              >
                <Terminal size={13} aria-hidden="true" />
                <span>执行器</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="切换到代理应用"
                onClick={() => sendLiveInput({ action: "switch_app", target: "proxy" })}
              >
                <Shield size={13} aria-hidden="true" />
                <span>代理</span>
              </button>
              <span className="live-control-divider" aria-hidden="true" />
              <button
                type="button"
                className="live-control-key"
                disabled={!canInteract}
                title="暂停停止脚本并保留悬浮球待命"
                onClick={() => sendLiveInput({ action: "script", command: "stop" })}
              >
                <Square size={11} aria-hidden="true" />
                <span>停脚本</span>
              </button>
              <button
                type="button"
                className="live-control-key accent-subtle"
                disabled={!canInteract}
                title="按已存配置立即重启脚本"
                onClick={() => sendLiveInput({ action: "script", command: "start" })}
              >
                <Play size={12} aria-hidden="true" />
                <span>启脚本</span>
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
