import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowLeft,
  CornerDownLeft,
  Delete,
  Eye,
  EyeOff,
  Gamepad2,
  Hand,
  Home,
  Keyboard,
  Layers,
  Play,
  Radio,
  RefreshCw,
  Send,
  Shield,
  Square,
  Terminal,
  X,
} from "lucide-react";
import type { LiveInputCommand, LiveInputKey, NodeInfo } from "../../types";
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
import { useLiveDirectKeyboard } from "./useLiveDirectKeyboard";
import { useLivePreviewSession } from "./useLivePreviewSession";
import { nodeIdentity } from "./utils";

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
  const [interactiveIntent, setInteractiveIntent] = useState(false);
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  const [directTypingEnabled, setDirectTypingEnabled] = useState(false);
  const [textInput, setTextInput] = useState("");
  const [maskText, setMaskText] = useState(false);
  const [inputFeedback, setInputFeedback] = useState<{ coords: string | null; error: string }>({
    coords: null,
    error: "",
  });
  const [ripples, setRipples] = useState<Array<{ id: number; x: number; y: number }>>([]);
  const [dragTrail, setDragTrail] = useState<{ x1: number; y1: number; x2: number; y2: number } | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const rippleSeqRef = useRef(0);
  const rippleTimersRef = useRef<Set<number>>(new Set());
  const inputErrorTimerRef = useRef<number | null>(null);
  const interceptKeyRef = useRef<(event: KeyboardEvent) => boolean>(() => false);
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
  const { dialog, closeButton } = useLightboxCloseButton(onClose, {
    interceptKey: (event) => interceptKeyRef.current(event),
  });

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
    readyFrameRef,
    sendLiveCommand,
    sendLiveKey,
    sendLiveText,
  } = useLivePreviewSession({
    node,
    preset: activePreset,
    attempt,
    onActiveChange,
    controlCallbacks: {
      onInputAck: handleInputAck,
      clearInteractiveIntent: () => {
        setInteractiveIntent(false);
        setDirectTypingEnabled(false);
      },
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
  const inputTextSupported = inputSupported && status?.input_text_supported === true;
  const canToggleInteractive = interactiveIntent || (phase === "active" && hasFrame && inputSupported);
  const canInteract = interactiveIntent && phase === "active" && hasFrame && inputSupported;
  const canSendText = canInteract && inputTextSupported;

  useEffect(() => {
    if (!canSendText && directTypingEnabled) {
      setDirectTypingEnabled(false);
    }
  }, [canSendText, directTypingEnabled]);

  useEffect(() => {
    if (!interactiveIntent) {
      setKeyboardOpen(false);
      setDirectTypingEnabled(false);
      setTextInput("");
    }
  }, [interactiveIntent]);

  const directKeyboard = useLiveDirectKeyboard({
    enabled: directTypingEnabled && canSendText,
    onSendKey: sendLiveKey,
    onSendText: sendLiveText,
    onError: showInputError,
  });
  interceptKeyRef.current = directKeyboard.interceptModalKey;

  const sendLiveInput = useCallback((command: LiveInputCommand) => {
    if (!canInteract) return;
    const result = sendLiveCommand(command);
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }, [canInteract, sendLiveCommand, showInputError]);

  const triggerLiveKey = useCallback((key: LiveInputKey) => {
    if (!canInteract) return;
    directKeyboard.flush();
    const result = sendLiveKey(key);
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }, [canInteract, directKeyboard, sendLiveKey, showInputError]);

  function handleSubmitText(event: React.FormEvent) {
    event.preventDefault();
    if (!canSendText) return;
    const payload = textInput;
    // Clear input state immediately so text never lingers in component state.
    setTextInput("");
    if (!payload) {
      showInputError("请输入至少 1 个 ASCII 字符");
      return;
    }
    directKeyboard.flush();
    const result = sendLiveText(payload);
    if (!result.ok && result.error) {
      showInputError(result.error);
    }
  }

  function handleToggleDirectTyping() {
    if (!canSendText) return;
    const next = !directTypingEnabled;
    if (!next) directKeyboard.flush();
    setDirectTypingEnabled(next);
    if (next) {
      stageRef.current?.focus({ preventScroll: true });
    }
  }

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
    if (directTypingEnabled && canSendText) {
      stageRef.current?.focus({ preventScroll: true });
    }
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
    if (interactiveIntent) {
      clearInputFeedback();
      setKeyboardOpen(false);
      setDirectTypingEnabled(false);
      setTextInput("");
    }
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
        className={`history-lightbox live-preview-lightbox${interactiveIntent ? " has-controls" : ""}${interactiveIntent && keyboardOpen ? " has-keyboard" : ""}`}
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
          tabIndex={-1}
          className={`history-lightbox-stage live-preview-stage ${canInteract ? "is-interactive" : ""} ${directTypingEnabled && canSendText ? "is-direct-typing" : ""}`.trim()}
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
              <span className={`sq ${canInteract ? "orange" : "gray"}`} aria-hidden="true" />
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
              <span className="live-control-divider" aria-hidden="true" />
              <button
                type="button"
                className={`live-control-key ${keyboardOpen ? "is-active" : ""}`.trim()}
                aria-expanded={keyboardOpen}
                aria-pressed={keyboardOpen}
                disabled={!canInteract}
                title={inputTextSupported ? "展开键盘输入与编辑键" : "当前 Core 版本暂不支持键盘文本输入"}
                onClick={() => setKeyboardOpen((open) => {
                  const next = !open;
                  if (!next) setDirectTypingEnabled(false);
                  return next;
                })}
              >
                <Keyboard size={13} aria-hidden="true" />
                <span>键盘</span>
              </button>
            </div>
          </div>
        )}
        {interactiveIntent && keyboardOpen && (
          <div className="live-keyboard-bar" role="region" aria-label="直播键盘输入">
            <form className="live-keyboard-form" onSubmit={handleSubmitText}>
              <div className="live-keyboard-input-wrap">
                <input
                  type={maskText ? "password" : "text"}
                  className="live-keyboard-input mono"
                  value={textInput}
                  disabled={!canSendText}
                  autoComplete="off"
                  autoCorrect="off"
                  autoCapitalize="off"
                  spellCheck={false}
                  placeholder={inputTextSupported ? "输入可打印 ASCII 文本…" : "当前 Core 暂不支持文本输入"}
                  aria-label="发送至安卓焦点输入框的 ASCII 文本"
                  onChange={(event) => setTextInput(event.target.value)}
                />
                <button
                  type="button"
                  className="live-keyboard-mask-btn"
                  disabled={!canSendText}
                  title={maskText ? "显示输入内容" : "掩码隐藏输入内容"}
                  aria-label={maskText ? "显示输入内容" : "掩码隐藏输入内容"}
                  aria-pressed={maskText}
                  onClick={() => setMaskText((prev) => !prev)}
                >
                  {maskText ? <EyeOff size={13} aria-hidden="true" /> : <Eye size={13} aria-hidden="true" />}
                </button>
              </div>
              <button
                type="submit"
                className="live-control-key live-keyboard-send"
                disabled={!canSendText}
                title={inputTextSupported ? "发送文本到手机焦点框并清空" : "当前 Core 版本暂不支持键盘文本输入"}
              >
                <Send size={12} aria-hidden="true" />
                <span>发送</span>
              </button>
            </form>
            <div className="live-keyboard-actions">
              <button
                type="button"
                className="live-control-key"
                disabled={!canSendText}
                title={inputTextSupported ? "发送回车键 (Enter)" : "当前 Core 版本暂不支持扩展编辑键"}
                onClick={() => triggerLiveKey("enter")}
              >
                <CornerDownLeft size={12} aria-hidden="true" />
                <span>回车</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canSendText}
                title={inputTextSupported ? "发送退格键 (Backspace)" : "当前 Core 版本暂不支持扩展编辑键"}
                onClick={() => triggerLiveKey("del")}
              >
                <Delete size={12} aria-hidden="true" />
                <span>退格</span>
              </button>
              <button
                type="button"
                className="live-control-key"
                disabled={!canSendText}
                title={inputTextSupported ? "发送 Tab 键" : "当前 Core 版本暂不支持扩展编辑键"}
                onClick={() => triggerLiveKey("tab")}
              >
                <span>Tab</span>
              </button>
              <span className="live-control-divider" aria-hidden="true" />
              <button
                type="button"
                className={`live-control-key ${directTypingEnabled ? "is-active" : ""}`.trim()}
                aria-pressed={directTypingEnabled}
                disabled={!canSendText}
                title={inputTextSupported ? "开启后直接敲键盘即可打进手机焦点框（Esc=返回）" : "当前 Core 版本暂不支持键盘文本输入"}
                onClick={handleToggleDirectTyping}
              >
                <span>键盘直输</span>
              </button>
            </div>
            {!inputTextSupported ? (
              <span className="live-keyboard-hint">当前 Core 版本暂不支持键盘文本输入</span>
            ) : directTypingEnabled ? (
              <span className="live-keyboard-hint is-live">直输已开启 · Esc=返回 · Tab/Enter/退格直达</span>
            ) : null}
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
