export const DEFAULT_CONSOLE_POLL_INTERVAL_SECONDS = 5;

const BACKGROUND_REFRESH_MIN_MS = 60_000;
const MAX_REFRESH_DELAY_MS = 2_147_483_000;

export function normalizeConsolePollIntervalSeconds(value: unknown): number {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 1) {
    return DEFAULT_CONSOLE_POLL_INTERVAL_SECONDS;
  }
  return Math.min(value, Math.floor(MAX_REFRESH_DELAY_MS / 1000));
}

export function consoleRefreshDelayMs(
  pollIntervalSeconds: unknown,
  visibilityState: DocumentVisibilityState,
): number {
  const configuredDelay = normalizeConsolePollIntervalSeconds(pollIntervalSeconds) * 1000;
  return visibilityState === "visible"
    ? configuredDelay
    : Math.max(BACKGROUND_REFRESH_MIN_MS, configuredDelay);
}
