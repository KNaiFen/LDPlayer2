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

export function formatLiveStreamTelemetry(params: {
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  hasFrame: boolean;
  transportMode: "ws" | "poll";
  captureMode?: string | null;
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
    parts.push(
      params.captureMode === "raw"
        ? "WS 原始流"
        : params.captureMode === "fallback_png"
          ? "WS 兼容抓帧"
          : "WS 推流",
    );
  } else {
    parts.push("HTTP 兼容轮询");
  }
  return parts.join(" · ");
}

export function formatLiveStreamPipelineStats(stats: {
  capture_ms: number;
  encode_ms: number;
  send_ms: number;
  captured: number;
  sent: number;
  skipped_static: number;
  avg_kb: number;
} | null | undefined): string {
  if (!stats || stats.captured <= 0) return "";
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
