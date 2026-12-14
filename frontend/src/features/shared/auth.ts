import { AUTH_KEY, LEGACY_AUTH_KEY } from "../../api";

export const AUTH_SYNC_CHANNEL = "ldplayer2-auth-sync";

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
