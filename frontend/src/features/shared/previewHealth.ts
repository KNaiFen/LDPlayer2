import type { NodePreviewHealth } from "../../types";

const NODE_PREVIEW_STALE_BADGE_SECONDS = 60 * 60;
const NON_ATTENTION_STATES = new Set([
  "fresh",
  "not_running",
  "startup_warmup",
  "not_running_on_core",
  "refresh_pending",
  "live",
  "live_paused",
]);

export function previewHealthText(state: string): string {
  return {
    fresh: "预览正常",
    stale: "预览过期",
    missing: "暂无预览",
    error: "预览暂不可用",
    core_offline: "核心离线",
    not_running: "未运行",
    startup_warmup: "启动保护",
    not_running_on_core: "核心已停",
    refresh_pending: "等待刷新",
    live: "直播中",
    live_paused: "普通预览已暂停",
  }[state] ?? state;
}

export function previewHealthTone(state: string): string {
  if (state === "error") return "idle";
  if (state === "fresh" || state === "live") return "healthy";
  if (state === "not_running" || state === "startup_warmup" || state === "not_running_on_core" || state === "refresh_pending" || state === "live_paused") return "idle";
  if (state === "stale" || state === "missing") return "warning";
  return "critical";
}

export function previewHealthNeedsAttention(state: string): boolean {
  return !NON_ATTENTION_STATES.has(state);
}

export function formatPreviewAgeText(ageSeconds: number): string {
  const safeSeconds = Math.max(0, Math.floor(ageSeconds));
  if (safeSeconds < 60) return "刚刚";
  if (safeSeconds < 3600) return `${Math.floor(safeSeconds / 60)}分钟前`;
  if (safeSeconds < 86400) return `${Math.floor(safeSeconds / 3600)}小时前`;
  return `${Math.floor(safeSeconds / 86400)}天前`;
}

export function stalePreviewAgeText(previewHealth: NodePreviewHealth | null): string {
  const ageSeconds = previewAgeSeconds(previewHealth);
  if (ageSeconds === null || ageSeconds < NODE_PREVIEW_STALE_BADGE_SECONDS) return "";
  return formatPreviewAgeText(ageSeconds);
}

export function nodePreviewAgeText(previewHealth: NodePreviewHealth | null, activeNode: boolean): string {
  const ageSeconds = previewAgeSeconds(previewHealth);
  if (ageSeconds === null) return "";
  if (activeNode && ageSeconds < NODE_PREVIEW_STALE_BADGE_SECONDS) return "";
  return formatPreviewAgeText(ageSeconds);
}

export function previewAgeSeconds(previewHealth: NodePreviewHealth | null): number | null {
  if (!previewHealth) return null;
  if (Number.isFinite(previewHealth.age_seconds)) return Math.max(0, Math.floor(previewHealth.age_seconds ?? 0));
  const fallbackTime = previewHealth.latest_captured_at ?? previewHealth.latest_file_mtime;
  if (!fallbackTime) return null;
  const capturedAt = new Date(fallbackTime).getTime();
  if (!Number.isFinite(capturedAt)) return null;
  return Math.max(0, Math.floor((Date.now() - capturedAt) / 1000));
}
