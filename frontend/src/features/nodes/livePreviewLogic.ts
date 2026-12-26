import type {
  LiveInputAppTarget,
  LiveInputCommand,
  LiveInputKey,
  LiveInputScriptCommand,
  LivePreviewStatus,
} from "../../types";

let liveSessionQueue = Promise.resolve();

export function queueLiveSessionOperation(operation: () => Promise<void>): Promise<void> {
  const result = liveSessionQueue.then(operation);
  liveSessionQueue = result.then(() => undefined, () => undefined);
  return result;
}

export function startQueuedLiveSession({
  start, stop, cancelled, onStarted, previousSessionId,
}: {
  start: () => Promise<LivePreviewStatus>;
  stop: (sessionId: string) => Promise<void>;
  cancelled: () => boolean;
  onStarted: (status: LivePreviewStatus) => void;
  previousSessionId?: string | null;
}): Promise<void> {
  return queueLiveSessionOperation(async () => {
    if (previousSessionId) await stop(previousSessionId);
    if (cancelled()) return;
    const status = await start();
    if (cancelled()) await stop(status.session_id);
    else onStarted(status);
  });
}

export type LiveQualityPresetId = "eco" | "hd" | "source";

export type LiveQualityPreset = {
  id: LiveQualityPresetId;
  label: string;
  max_edge: number;
  quality: number;
};

export const LIVE_QUALITY_STORAGE_KEY = "ldplayer2.live.quality";

export const LIVE_QUALITY_PRESETS: readonly LiveQualityPreset[] = [
  { id: "eco", label: "省流 480p", max_edge: 480, quality: 65 },
  { id: "hd", label: "高清 960p", max_edge: 960, quality: 78 },
  { id: "source", label: "原画 1280p", max_edge: 1280, quality: 80 },
] as const;

export const DEFAULT_LIVE_QUALITY_PRESET: LiveQualityPresetId = "hd";

export function getLiveQualityPreset(id: string | null | undefined): LiveQualityPreset {
  return LIVE_QUALITY_PRESETS.find((item) => item.id === id)
    ?? LIVE_QUALITY_PRESETS.find((item) => item.id === DEFAULT_LIVE_QUALITY_PRESET)
    ?? LIVE_QUALITY_PRESETS[0];
}

export function loadLiveQualityPreset(storage?: Pick<Storage, "getItem"> | null): LiveQualityPresetId {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    const saved = target?.getItem(LIVE_QUALITY_STORAGE_KEY);
    return getLiveQualityPreset(saved).id;
  } catch {
    return DEFAULT_LIVE_QUALITY_PRESET;
  }
}

export function saveLiveQualityPreset(
  id: LiveQualityPresetId,
  storage?: Pick<Storage, "setItem"> | null,
): void {
  try {
    const target = storage ?? (typeof localStorage !== "undefined" ? localStorage : null);
    target?.setItem(LIVE_QUALITY_STORAGE_KEY, id);
  } catch {
    // Ignore storage write failures in restricted environments.
  }
}

export function resolveLiveWebSocketUrl(
  streamPath: string,
  apiBase: string,
  location: { protocol: string; host: string },
): string {
  const normalizedPath = streamPath.startsWith("/") ? streamPath : `/${streamPath}`;
  const trimmedBase = apiBase.trim().replace(/\/+$/, "");
  if (trimmedBase && /^https?:\/\//i.test(trimmedBase)) {
    const wsBase = trimmedBase.replace(/^http/i, (scheme) => (scheme.toLowerCase() === "https" ? "wss" : "ws"));
    return `${wsBase}${normalizedPath}`;
  }
  const wsProtocol = location.protocol === "https:" ? "wss:" : "ws:";
  const prefix = trimmedBase ? (trimmedBase.startsWith("/") ? trimmedBase : `/${trimmedBase}`) : "";
  return `${wsProtocol}//${location.host}${prefix}${normalizedPath}`;
}

export const DEFAULT_H264_PROBE_MIME = 'video/mp4; codecs="avc1.42E01E"';
export const DEFAULT_FMP4_TIMESCALE = 90_000;
export const LDMP_KIND_INIT = 1;
export const LDMP_KIND_KEYFRAME = 2;
export const LDMP_KIND_DELTA = 3;

const UINT32_MODULO = 4_294_967_296;

function findMp4Box(
  bytes: Uint8Array,
  start: number,
  end: number,
  targetType: string,
): { contentStart: number; boxEnd: number } | null {
  const limit = Math.min(end, bytes.byteLength);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let offset = Math.max(0, start);
  while (offset + 8 <= limit) {
    let size = view.getUint32(offset, false);
    let headerSize = 8;
    if (size === 1) {
      if (offset + 16 > limit) return null;
      const hi = view.getUint32(offset + 8, false);
      const lo = view.getUint32(offset + 12, false);
      size = hi * UINT32_MODULO + lo;
      headerSize = 16;
    } else if (size === 0) {
      size = limit - offset;
    }
    if (!Number.isSafeInteger(size) || size < headerSize || offset + size > limit) {
      return null;
    }
    const boxEnd = offset + size;
    if (
      bytes[offset + 4] === targetType.charCodeAt(0)
      && bytes[offset + 5] === targetType.charCodeAt(1)
      && bytes[offset + 6] === targetType.charCodeAt(2)
      && bytes[offset + 7] === targetType.charCodeAt(3)
    ) {
      return { contentStart: offset + headerSize, boxEnd };
    }
    offset = boxEnd;
  }
  return null;
}

export function parseFmp4Timescale(initSegment: Uint8Array): number {
  const moov = findMp4Box(initSegment, 0, initSegment.byteLength, "moov");
  if (!moov) return DEFAULT_FMP4_TIMESCALE;
  const trak = findMp4Box(initSegment, moov.contentStart, moov.boxEnd, "trak");
  if (!trak) return DEFAULT_FMP4_TIMESCALE;
  const mdia = findMp4Box(initSegment, trak.contentStart, trak.boxEnd, "mdia");
  if (!mdia) return DEFAULT_FMP4_TIMESCALE;
  const mdhd = findMp4Box(initSegment, mdia.contentStart, mdia.boxEnd, "mdhd");
  if (!mdhd || mdhd.contentStart + 4 > mdhd.boxEnd) return DEFAULT_FMP4_TIMESCALE;

  const view = new DataView(initSegment.buffer, initSegment.byteOffset, initSegment.byteLength);
  const version = initSegment[mdhd.contentStart];
  const timescaleOffset = version === 1 ? mdhd.contentStart + 20 : version === 0 ? mdhd.contentStart + 12 : -1;
  if (timescaleOffset < 0 || timescaleOffset + 4 > mdhd.boxEnd) {
    return DEFAULT_FMP4_TIMESCALE;
  }
  const timescale = view.getUint32(timescaleOffset, false);
  return timescale > 0 ? timescale : DEFAULT_FMP4_TIMESCALE;
}

export function parseFmp4DecodeTimeSeconds(
  mediaSegment: Uint8Array,
  timescale = DEFAULT_FMP4_TIMESCALE,
): number | null {
  if (!Number.isFinite(timescale) || timescale <= 0) return null;
  const moof = findMp4Box(mediaSegment, 0, mediaSegment.byteLength, "moof");
  if (!moof) return null;
  const traf = findMp4Box(mediaSegment, moof.contentStart, moof.boxEnd, "traf");
  if (!traf) return null;
  const tfdt = findMp4Box(mediaSegment, traf.contentStart, traf.boxEnd, "tfdt");
  if (!tfdt || tfdt.contentStart + 4 > tfdt.boxEnd) return null;

  const view = new DataView(mediaSegment.buffer, mediaSegment.byteOffset, mediaSegment.byteLength);
  const version = mediaSegment[tfdt.contentStart];
  let decodeTime: number;
  if (version === 0) {
    if (tfdt.contentStart + 8 > tfdt.boxEnd) return null;
    decodeTime = view.getUint32(tfdt.contentStart + 4, false);
  } else if (version === 1) {
    if (tfdt.contentStart + 12 > tfdt.boxEnd) return null;
    const hi = view.getUint32(tfdt.contentStart + 4, false);
    const lo = view.getUint32(tfdt.contentStart + 8, false);
    decodeTime = hi * UINT32_MODULO + lo;
  } else {
    return null;
  }
  const seconds = decodeTime / timescale;
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

export function selectSafeKeyframeTrimEnd(params: {
  earliest: number;
  currentTime: number;
  keyframeTimes: readonly number[];
  keepBehindSeconds: number;
  minTriggerSeconds: number;
  safetyEpsilonSeconds?: number;
}): { trimEnd: number; nextStartKeyframe: number } | null {
  const {
    earliest,
    currentTime,
    keyframeTimes,
    keepBehindSeconds,
    minTriggerSeconds,
    safetyEpsilonSeconds = 0.01,
  } = params;
  if (!Number.isFinite(earliest) || !Number.isFinite(currentTime)) return null;
  const safeCutoff = currentTime - keepBehindSeconds;
  let candidate: number | null = null;
  for (const kfTime of keyframeTimes) {
    if (
      Number.isFinite(kfTime)
      && kfTime <= safeCutoff
      && kfTime - earliest >= minTriggerSeconds
      && kfTime - safetyEpsilonSeconds > earliest + 0.05
      && (candidate === null || kfTime > candidate)
    ) {
      candidate = kfTime;
    }
  }
  if (candidate === null) return null;
  return {
    trimEnd: candidate - safetyEpsilonSeconds,
    nextStartKeyframe: candidate,
  };
}

export type ParsedLiveBinaryFrame =
  | {
    format: "ldmp";
    kind: 1 | 2 | 3;
    initGen: number;
    seq: number;
    payload: Uint8Array;
  }
  | {
    format: "jpeg";
    buffer: ArrayBuffer;
  }
  | {
    format: "unknown";
  };

export function supportsH264Mse(
  mediaSourceCtor?: Pick<typeof MediaSource, "isTypeSupported"> | null,
): boolean {
  const ctor = mediaSourceCtor !== undefined
    ? mediaSourceCtor
    : (typeof MediaSource !== "undefined" ? MediaSource : null);
  try {
    return Boolean(ctor && typeof ctor.isTypeSupported === "function" && ctor.isTypeSupported(DEFAULT_H264_PROBE_MIME));
  } catch {
    return false;
  }
}

export function parseLiveBinaryFrame(buffer: ArrayBuffer): ParsedLiveBinaryFrame {
  if (buffer.byteLength >= 12) {
    const view = new DataView(buffer);
    if (
      view.getUint8(0) === 0x4c // L
      && view.getUint8(1) === 0x44 // D
      && view.getUint8(2) === 0x4d // M
      && view.getUint8(3) === 0x50 // P
    ) {
      const kind = view.getUint8(4);
      const initGen = view.getUint16(5, false);
      const flags = view.getUint8(7);
      const seq = view.getUint32(8, false);
      const validKind = kind === LDMP_KIND_INIT || kind === LDMP_KIND_KEYFRAME || kind === LDMP_KIND_DELTA;
      const validSeq = (seq === 0) === (kind === LDMP_KIND_INIT);
      if (validKind && initGen >= 1 && flags === 0 && validSeq && buffer.byteLength > 12) {
        return {
          format: "ldmp",
          kind,
          initGen,
          seq,
          payload: new Uint8Array(buffer, 12),
        };
      }
      return { format: "unknown" };
    }
  }
  if (buffer.byteLength >= 2) {
    const bytes = new Uint8Array(buffer, 0, 2);
    if (bytes[0] === 0xff && bytes[1] === 0xd8) {
      return { format: "jpeg", buffer };
    }
  }
  return { format: "unknown" };
}

export function formatLiveStreamTelemetry(params: {
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  hasFrame: boolean;
  transportMode: "ws" | "poll";
  captureMode?: string | null;
  codec?: string | null;
}): string {
  const parts: string[] = [];
  if (params.width && params.height && params.width > 0 && params.height > 0) {
    parts.push(`${params.width}×${params.height}`);
  }
  if (params.transportMode === "ws") {
    if (params.hasFrame) {
      if (typeof params.fps === "number" && params.fps > 0.05) {
        parts.push(`${params.fps.toFixed(1)} FPS`);
      } else {
        parts.push("画面静止");
      }
    }
    const modeLabel = params.captureMode === "h264" || params.codec === "h264"
      ? "WS H.264"
      : params.captureMode === "raw" || params.captureMode === "host_shm"
        ? "WS 原始流"
        : params.captureMode === "fallback_png"
          ? "WS 兼容抓帧"
          : "WS 推流";
    parts.push(modeLabel);
  } else {
    parts.push("HTTP 兼容轮询");
  }
  return parts.join(" · ");
}

export function formatLiveStreamPipelineStats(
  stats: {
    capture_ms: number;
    encode_ms: number;
    send_ms: number;
    captured: number;
    sent: number;
    skipped_static: number;
    avg_kb: number;
    bitrate_kb_s?: number | null;
  } | null | undefined,
  options?: { codec?: string | null; captureMode?: string | null },
): string {
  if (!stats || stats.captured <= 0) return "";
  const isH264 = options?.codec === "h264" || options?.captureMode === "h264" || typeof stats.bitrate_kb_s === "number";
  if (isH264) {
    const parts: string[] = [];
    if (typeof stats.bitrate_kb_s === "number" && Number.isFinite(stats.bitrate_kb_s)) {
      parts.push(`码率 ${Math.round(stats.bitrate_kb_s)} KB/s`);
    }
    if (stats.avg_kb > 0) {
      parts.push(`均帧 ${Math.round(stats.avg_kb)}KB`);
    }
    parts.push(`发送 ${Math.round(stats.send_ms)}ms`);
    return parts.join(" · ");
  }
  const parts = [
    `抓帧 ${Math.round(stats.capture_ms)}ms`,
    `编码 ${Math.round(stats.encode_ms)}ms`,
    `发送 ${Math.round(stats.send_ms)}ms`,
    `跳帧 ${stats.skipped_static}/${stats.captured}`,
  ];
  if (stats.avg_kb > 0) {
    parts.push(`${Math.round(stats.avg_kb)}KB`);
  }
  return parts.join(" · ");
}

export const LIVE_SWIPE_MIN_DISTANCE_PX = 8;
export const LIVE_LONG_PRESS_MS = 450;

export type LiveInputAck = {
  id?: number;
  action?: "tap" | "swipe" | "key" | "switch_app" | "script" | string;
  ok: boolean;
  x?: number;
  y?: number;
  key?: LiveInputKey | string;
  target?: LiveInputAppTarget | string;
  command?: LiveInputScriptCommand | string;
  error?: string;
};

export function formatLiveInputAckFeedback(message: Partial<LiveInputAck>): string | null {
  if (typeof message.x === "number" && typeof message.y === "number") {
    return `${message.x}, ${message.y}`;
  }
  if (message.action === "key") {
    if (message.key === "back") return "返回";
    if (message.key === "home") return "主页";
    if (message.key === "app_switch") return "多任务";
    return null;
  }
  if (message.action === "switch_app") {
    if (message.target === "game") return "切至游戏";
    if (message.target === "executor") return "切至执行器";
    if (message.target === "proxy") return "切至代理";
    return null;
  }
  if (message.action === "script") {
    if (message.command === "stop") return "已停脚本";
    if (message.command === "start") return "已启脚本";
    if (message.command === "start_ui") return "已开脚本UI";
    return null;
  }
  return null;
}

export type MappedLiveMediaPoint = {
  x: number;
  y: number;
  stageX: number;
  stageY: number;
};

function roundNormalizedCoord(value: number): number {
  const clamped = Math.max(0, Math.min(1, value));
  return Math.round(clamped * 10_000) / 10_000;
}

export function mapClientPointToLiveMedia(params: {
  clientX: number;
  clientY: number;
  mediaRect: { left: number; top: number; width: number; height: number };
  stageRect: { left: number; top: number };
  intrinsicWidth: number;
  intrinsicHeight: number;
  clampToBounds?: boolean;
}): MappedLiveMediaPoint | null {
  const {
    clientX,
    clientY,
    mediaRect,
    stageRect,
    intrinsicWidth,
    intrinsicHeight,
    clampToBounds = false,
  } = params;
  if (
    !Number.isFinite(clientX)
    || !Number.isFinite(clientY)
    || mediaRect.width <= 0
    || mediaRect.height <= 0
    || intrinsicWidth <= 0
    || intrinsicHeight <= 0
  ) {
    return null;
  }
  const scale = Math.min(mediaRect.width / intrinsicWidth, mediaRect.height / intrinsicHeight);
  const renderedW = intrinsicWidth * scale;
  const renderedH = intrinsicHeight * scale;
  if (renderedW <= 0 || renderedH <= 0) return null;

  const offsetX = (mediaRect.width - renderedW) / 2;
  const offsetY = (mediaRect.height - renderedH) / 2;
  const rawX = clientX - mediaRect.left - offsetX;
  const rawY = clientY - mediaRect.top - offsetY;
  if (!clampToBounds && (rawX < 0 || rawX > renderedW || rawY < 0 || rawY > renderedH)) {
    return null;
  }
  const clampedX = Math.max(0, Math.min(renderedW, rawX));
  const clampedY = Math.max(0, Math.min(renderedH, rawY));
  return {
    x: roundNormalizedCoord(clampedX / renderedW),
    y: roundNormalizedCoord(clampedY / renderedH),
    stageX: mediaRect.left - stageRect.left + offsetX + clampedX,
    stageY: mediaRect.top - stageRect.top + offsetY + clampedY,
  };
}

export function classifyLivePointerGesture(params: {
  startClientX: number;
  startClientY: number;
  endClientX: number;
  endClientY: number;
  startX: number;
  startY: number;
  endX: number | null;
  endY: number | null;
  elapsedMs: number;
  moved?: boolean;
}): LiveInputCommand | null {
  if (params.endX === null || params.endY === null) return null;
  const distance = Math.hypot(params.endClientX - params.startClientX, params.endClientY - params.startClientY);
  const elapsed = Number.isFinite(params.elapsedMs) ? Math.round(params.elapsedMs) : 0;
  if (distance >= LIVE_SWIPE_MIN_DISTANCE_PX) {
    const duration_ms = Math.max(80, Math.min(1500, elapsed));
    return {
      action: "swipe",
      x1: roundNormalizedCoord(params.startX),
      y1: roundNormalizedCoord(params.startY),
      x2: roundNormalizedCoord(params.endX),
      y2: roundNormalizedCoord(params.endY),
      duration_ms,
    };
  }
  if (params.moved) return null;
  if (elapsed >= LIVE_LONG_PRESS_MS) {
    const duration_ms = Math.max(LIVE_LONG_PRESS_MS, Math.min(2000, elapsed));
    const x = roundNormalizedCoord(params.startX);
    const y = roundNormalizedCoord(params.startY);
    return {
      action: "swipe",
      x1: x,
      y1: y,
      x2: x,
      y2: y,
      duration_ms,
    };
  }
  return {
    action: "tap",
    x: roundNormalizedCoord(params.endX),
    y: roundNormalizedCoord(params.endY),
  };
}
