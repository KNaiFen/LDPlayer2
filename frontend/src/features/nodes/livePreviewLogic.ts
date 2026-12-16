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
export const LDMP_KIND_INIT = 1;
export const LDMP_KIND_KEYFRAME = 2;
export const LDMP_KIND_DELTA = 3;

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
      : params.captureMode === "raw"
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
