import { AUTH_KEY, LEGACY_AUTH_KEY, formatHttpErrorMessage, isHttpStatusError } from "../../api";

export const AUTH_SYNC_CHANNEL = "ldplayer2-auth-sync";

export function shouldClearAuthOnVerifyError(error: unknown): boolean {
  return isHttpStatusError(error, 401);
}

export function formatSessionVerifyError(error: unknown): string {
  if (typeof error === "object" && error !== null && (error as { name?: unknown }).name === "TimeoutError") {
    return "连接控制台超时，本地登录态已保留。";
  }
  if (isHttpStatusError(error, 502) || isHttpStatusError(error, 503) || isHttpStatusError(error, 504)) {
    return "后端服务暂不可用，本地登录态已保留。";
  }
  const message = formatHttpErrorMessage(error, "暂时无法连接控制台");
  return `${message}，本地登录态已保留。`;
}

export function formatLoginError(error: unknown): string {
  if (isHttpStatusError(error, 401)) {
    return "账号或密码不正确";
  }
  if (typeof error === "object" && error !== null && (error as { name?: unknown }).name === "TimeoutError") {
    return "登录请求超时，请检查网络连接或后端服务状态。";
  }
  if (isHttpStatusError(error, 502) || isHttpStatusError(error, 503) || isHttpStatusError(error, 504)) {
    return "后端服务暂不可用，请稍后重试。";
  }
  return formatHttpErrorMessage(error, "登录失败，请检查网络连接或稍后重试");
}

export function getStoredAuthToken(): string {
  return localStorage.getItem(AUTH_KEY) ?? localStorage.getItem(LEGACY_AUTH_KEY) ?? "";
}

export function storeAuthToken(token: string) {
  localStorage.setItem(AUTH_KEY, token);
  localStorage.setItem(LEGACY_AUTH_KEY, token);
}

export function clearStoredAuthToken() {
  localStorage.removeItem(AUTH_KEY);
  localStorage.removeItem(LEGACY_AUTH_KEY);
}

export function broadcastAuthCleared() {
  try {
    const channel = new BroadcastChannel(AUTH_SYNC_CHANNEL);
    channel.postMessage({ type: "auth-cleared" });
    channel.close();
  } catch {
    // BroadcastChannel is optional; storage and request 401 handling remain as fallbacks.
  }
}

export function clearStoredAuthTokenAndNotify() {
  clearStoredAuthToken();
  broadcastAuthCleared();
}
