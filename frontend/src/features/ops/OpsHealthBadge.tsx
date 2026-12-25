import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchOpsHealth } from "./api";
import {
  computeOpsBadgeSummary,
  OPS_HEALTH_POLL_MS,
  readStoredCursorId,
  writeStoredCursorId,
} from "./logic";
import type { OpsHealthResponse } from "./types";

export const OPS_HEALTH_WAKE_COOLDOWN_MS = 1500;

export function shouldTriggerOpsHealthWake(
  lastWakeAtMs: number,
  nowMs: number,
  cooldownMs = OPS_HEALTH_WAKE_COOLDOWN_MS,
): boolean {
  return lastWakeAtMs <= 0 || nowMs - lastWakeAtMs >= cooldownMs;
}

export function useOpsHealthBadge() {
  const [health, setHealth] = useState<OpsHealthResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [lastUpdatedAt, setLastUpdatedAt] = useState<Date | null>(null);
  const [readCursorId, setReadCursorId] = useState<number | null>(() => readStoredCursorId());

  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);
  const requestIdRef = useRef(0);
  const cursorRef = useRef<number | null>(readCursorId);
  const lastWakeRefreshAtRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
      controllerRef.current = null;
    };
  }, []);

  const refreshHealth = useCallback(async (overrideSinceId?: number | null) => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    const requestId = ++requestIdRef.current;
    const requestedCursor = overrideSinceId !== undefined ? overrideSinceId : cursorRef.current;

    if (mountedRef.current) setRefreshing(true);
    try {
      const response = await fetchOpsHealth(requestedCursor, controller.signal);
      if (!mountedRef.current || controller.signal.aborted || requestId !== requestIdRef.current) {
        return;
      }
      if (requestedCursor === null && cursorRef.current === null) {
        const persisted = writeStoredCursorId(response.unread_baseline_latest_id);
        if (persisted !== null) {
          cursorRef.current = persisted;
          setReadCursorId(persisted);
        }
      }
      setHealth(response);
      setError("");
      setLastUpdatedAt(new Date());
    } catch (err) {
      if (!mountedRef.current || controller.signal.aborted || requestId !== requestIdRef.current) {
        return;
      }
      setError(err instanceof Error && err.message ? err.message : "健康状态读取失败");
    } finally {
      if (mountedRef.current && requestId === requestIdRef.current) {
        setRefreshing(false);
        setLoading(false);
      }
    }
  }, []);

  const markAllRead = useCallback((latestId?: number | null) => {
    const candidate = typeof latestId === "number"
      ? latestId
      : health?.unread_baseline_latest_id;
    if (candidate === undefined || candidate === null) return false;
    const persisted = writeStoredCursorId(candidate);
    if (persisted === null) return false;
    cursorRef.current = persisted;
    setReadCursorId(persisted);
    setHealth((current) => (current ? { ...current, error_count_since: 0 } : current));
    void refreshHealth(persisted);
    return true;
  }, [health?.unread_baseline_latest_id, refreshHealth]);

  useEffect(() => {
    void refreshHealth();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        void refreshHealth();
      }
    }, OPS_HEALTH_POLL_MS);

    const triggerWakeRefresh = () => {
      if (document.visibilityState !== "visible") return;
      const now = Date.now();
      if (!shouldTriggerOpsHealthWake(lastWakeRefreshAtRef.current, now)) return;
      lastWakeRefreshAtRef.current = now;
      void refreshHealth();
    };

    document.addEventListener("visibilitychange", triggerWakeRefresh);
    window.addEventListener("focus", triggerWakeRefresh);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", triggerWakeRefresh);
      window.removeEventListener("focus", triggerWakeRefresh);
    };
  }, [refreshHealth]);

  const badge = useMemo(
    () => computeOpsBadgeSummary(health, error),
    [error, health],
  );

  return {
    health,
    loading,
    refreshing,
    error,
    lastUpdatedAt,
    readCursorId,
    badge,
    refreshHealth,
    markAllRead,
  };
}

export function OpsHealthBadge({
  health,
  error,
  active,
  onClick,
}: {
  health: OpsHealthResponse | null;
  error: string;
  active?: boolean;
  onClick: () => void;
}) {
  const summary = useMemo(
    () => computeOpsBadgeSummary(health, error),
    [error, health],
  );

  return (
    <button
      className={`ops-health-badge is-${summary.tone} ${active ? "is-active" : ""}`.trim()}
      type="button"
      title={summary.title}
      aria-label={summary.ariaLabel}
      onClick={onClick}
    >
      <span className={`sq ${summary.squareTone}`} aria-hidden="true" />
      <span className="ops-health-badge-full tabular-nums">{summary.label}</span>
      <span className="ops-health-badge-compact tabular-nums">{summary.compactLabel}</span>
    </button>
  );
}
