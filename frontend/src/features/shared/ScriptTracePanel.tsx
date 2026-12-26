import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ArrowDown, ArrowUp, Check, Copy, Crosshair, Loader2, RefreshCw, Search, X } from "lucide-react";
import { fetchScriptTrace, formatHttpErrorMessage, isAbortError } from "../../api";
import type { ScriptTraceEntry, ScriptTracePageInfo, ScriptTraceResponse } from "../../types";
import { formatDateTime } from "../../utils";
import {
  buildClientTraceText,
  categoryFilterToKindParam,
  filterTraceEntries,
  findAnchoredEntryIndex,
  formatAnchorBanner,
  formatSnapshotCategoryLabel,
  formatSnapshotOptionLabel,
  formatTraceBytes,
  formatTraceEntrySummary,
  formatTraceStatsSummary,
  isAnchoredTraceEntry,
  mergeScriptTraceEntries,
  normalizeScriptTracePage,
  resolveScriptTraceCategoryCounts,
  resolveScriptTraceTasks,
  resolveTraceEmptyState,
  resolveTraceEntryTime,
  resolveTraceEntryTone,
  resolveTraceKindLabel,
  SCRIPT_TRACE_DEFAULT_PAGE_SIZE,
  SCRIPT_TRACE_KIND_FILTERS,
  SCRIPT_TRACE_SEARCH_DEBOUNCE_MS,
  type ScriptTraceCategoryFilter,
} from "./scriptTraceLogic";

export interface ScriptTraceAnchorRequest {
  targetTs: string;
  screenshotName?: string | null;
  label?: string;
  nonce: number;
}

const EMPTY_PAGE_INFO: ScriptTracePageInfo = {
  order: "desc",
  limit: SCRIPT_TRACE_DEFAULT_PAGE_SIZE,
  has_more: false,
  next_before_seq: null,
  next_before_cursor: null,
  has_newer: false,
  newer_count: 0,
  next_after_seq: null,
  next_after_cursor: null,
};

const SCROLL_LOAD_THRESHOLD_PX = 220;

async function copyTextToClipboard(text: string): Promise<void> {
  if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    await navigator.clipboard.writeText(text);
    return;
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "true");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";
  document.body.appendChild(textarea);
  textarea.select();
  const ok = document.execCommand("copy");
  textarea.remove();
  if (!ok) {
    throw new Error("浏览器未允许写入剪贴板");
  }
}

export function ScriptTracePanel({
  coreId,
  nodeId,
  lockedSnapshotId = null,
  hideLockedMeta = false,
  className = "",
  variant = "drawer",
  anchorRequest = null,
  onClearAnchor,
}: {
  coreId: string;
  nodeId: number;
  lockedSnapshotId?: string | null;
  hideLockedMeta?: boolean;
  className?: string;
  variant?: "drawer" | "modal";
  anchorRequest?: ScriptTraceAnchorRequest | null;
  onClearAnchor?: () => void;
}) {
  const isLocked = Boolean(lockedSnapshotId);
  const [requestMode, setRequestMode] = useState<"auto" | "live" | "snapshot">(isLocked ? "snapshot" : "auto");
  const [requestSnapshotId, setRequestSnapshotId] = useState<string | null>(lockedSnapshotId);
  const [activeAnchorReq, setActiveAnchorReq] = useState<ScriptTraceAnchorRequest | null>(() => anchorRequest);
  const [anchorBannerDismissed, setAnchorBannerDismissed] = useState(false);
  const [fetchControl, setFetchControl] = useState<{ nonce: number; refresh: boolean; useCache: boolean }>({
    nonce: 0,
    refresh: false,
    useCache: false,
  });

  const [data, setData] = useState<ScriptTraceResponse | null>(null);
  const [entries, setEntries] = useState<ScriptTraceEntry[]>([]);
  const [pageInfo, setPageInfo] = useState<ScriptTracePageInfo>(EMPTY_PAGE_INFO);
  const [anchorIndexOffset, setAnchorIndexOffset] = useState(0);
  const [anchorScrollToken, setAnchorScrollToken] = useState(0);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState("");
  const [loadingNewer, setLoadingNewer] = useState(false);
  const [newerError, setNewerError] = useState("");

  const [copyState, setCopyState] = useState<"idle" | "copying" | "copied" | "error">("idle");
  const [copyError, setCopyError] = useState("");

  const [categoryFilter, setCategoryFilter] = useState<ScriptTraceCategoryFilter>("all");
  const [taskFilter, setTaskFilter] = useState("");
  const [keyword, setKeyword] = useState("");
  const [debouncedKeyword, setDebouncedKeyword] = useState("");

  const listRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const mainAbortRef = useRef<AbortController | null>(null);
  const olderAbortRef = useRef<AbortController | null>(null);
  const newerAbortRef = useRef<AbortController | null>(null);
  const requestGenerationRef = useRef(0);
  const lastProcessedAnchorNonceRef = useRef<number | null>(anchorRequest?.nonce ?? null);
  const lastScrolledAnchorTokenRef = useRef(0);
  const lastScrollTopRef = useRef(0);
  const entriesRef = useRef<ScriptTraceEntry[]>([]);
  entriesRef.current = entries;
  const pendingPrependScrollRef = useRef<{ prevScrollHeight: number; prevScrollTop: number } | null>(null);

  const abortPagination = useCallback(() => {
    olderAbortRef.current?.abort();
    olderAbortRef.current = null;
    newerAbortRef.current?.abort();
    newerAbortRef.current = null;
    setLoadingOlder(false);
    setOlderError("");
    setLoadingNewer(false);
    setNewerError("");
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      mainAbortRef.current?.abort();
      olderAbortRef.current?.abort();
      newerAbortRef.current?.abort();
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (isLocked) {
      setRequestMode("snapshot");
      setRequestSnapshotId(lockedSnapshotId);
    }
  }, [isLocked, lockedSnapshotId]);

  useEffect(() => {
    const trimmed = keyword.trim();
    if (trimmed === debouncedKeyword) return undefined;
    const timer = window.setTimeout(() => {
      setDebouncedKeyword(trimmed);
      setActiveAnchorReq(null);
      setAnchorBannerDismissed(false);
      onClearAnchor?.();
      setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
    }, SCRIPT_TRACE_SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [debouncedKeyword, keyword, onClearAnchor]);

  useEffect(() => {
    if (!anchorRequest) {
      lastProcessedAnchorNonceRef.current = null;
      return;
    }
    if (anchorRequest.nonce === lastProcessedAnchorNonceRef.current) return;
    lastProcessedAnchorNonceRef.current = anchorRequest.nonce;
    setCategoryFilter("all");
    setTaskFilter("");
    setKeyword("");
    setDebouncedKeyword("");
    if (!isLocked) {
      setRequestMode("auto");
      setRequestSnapshotId(null);
    }
    setActiveAnchorReq(anchorRequest);
    setAnchorBannerDismissed(false);
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: false }));
  }, [anchorRequest, isLocked]);

  const kindParam = useMemo(() => categoryFilterToKindParam(categoryFilter), [categoryFilter]);

  useEffect(() => {
    mainAbortRef.current?.abort();
    abortPagination();
    const controller = new AbortController();
    mainAbortRef.current = controller;
    const generation = ++requestGenerationRef.current;

    const effectiveSource = isLocked ? "snapshot" : requestMode;
    const effectiveSnapshotId = isLocked ? lockedSnapshotId : (requestMode === "snapshot" ? requestSnapshotId : null);

    setLoading(true);
    setError("");
    setAnchorIndexOffset(0);
    pendingPrependScrollRef.current = null;

    fetchScriptTrace(
      { core_id: coreId, node_id: nodeId },
      {
        source: effectiveSource,
        snapshot_id: effectiveSnapshotId,
        order: "desc",
        limit: SCRIPT_TRACE_DEFAULT_PAGE_SIZE,
        anchor_ts: activeAnchorReq?.targetTs ?? null,
        screenshot_name: activeAnchorReq?.screenshotName ?? null,
        task: taskFilter || null,
        kind: kindParam ?? null,
        q: debouncedKeyword || null,
        refresh: fetchControl.refresh ? true : undefined,
        use_cache: fetchControl.useCache,
      },
      controller.signal,
    )
      .then((response) => {
        if (!mountedRef.current || controller.signal.aborted || generation !== requestGenerationRef.current) return;
        const normalizedPage = normalizeScriptTracePage(response, "desc");
        setData(response);
        entriesRef.current = response.entries;
        setEntries(response.entries);
        setPageInfo(normalizedPage);
        if (response.anchor?.matched) {
          setAnchorScrollToken((token) => token + 1);
        } else if (listRef.current) {
          listRef.current.scrollTop = 0;
          lastScrollTopRef.current = 0;
        }
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted || isAbortError(err) || generation !== requestGenerationRef.current) return;
        setError(formatHttpErrorMessage(err, "读取脚本日志失败"));
      })
      .finally(() => {
        if (mountedRef.current && !controller.signal.aborted && generation === requestGenerationRef.current) {
          setLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [
    abortPagination,
    activeAnchorReq,
    coreId,
    debouncedKeyword,
    fetchControl,
    isLocked,
    kindParam,
    lockedSnapshotId,
    nodeId,
    requestMode,
    requestSnapshotId,
    taskFilter,
  ]);

  const scrollToAnchoredRow = useCallback((behavior: ScrollBehavior = "auto") => {
    const listEl = listRef.current;
    if (!listEl) return;
    const rowEl = listEl.querySelector<HTMLElement>('[data-trace-anchored="true"]');
    if (!rowEl) return;
    const listRect = listEl.getBoundingClientRect();
    const rowRect = rowEl.getBoundingClientRect();
    const rowTopWithinList = rowRect.top - listRect.top + listEl.scrollTop;
    const targetTop = Math.max(0, rowTopWithinList - (listEl.clientHeight - rowEl.offsetHeight) / 2);
    if (behavior === "auto") {
      listEl.scrollTop = targetTop;
      lastScrollTopRef.current = listEl.scrollTop;
    } else {
      lastScrollTopRef.current = targetTop;
      listEl.scrollTo({ top: targetTop, behavior });
    }
  }, []);

  useLayoutEffect(() => {
    const pending = pendingPrependScrollRef.current;
    if (pending && listRef.current) {
      pendingPrependScrollRef.current = null;
      const heightDelta = listRef.current.scrollHeight - pending.prevScrollHeight;
      const nextTop = pending.prevScrollTop + Math.max(0, heightDelta);
      listRef.current.scrollTop = nextTop;
      lastScrollTopRef.current = nextTop;
    }
  }, [entries]);

  useLayoutEffect(() => {
    if (anchorScrollToken === 0 || loading || anchorScrollToken === lastScrolledAnchorTokenRef.current) return;
    lastScrolledAnchorTokenRef.current = anchorScrollToken;
    scrollToAnchoredRow("auto");
  }, [anchorScrollToken, loading, scrollToAnchoredRow]);

  const snapshots = data?.snapshots ?? [];
  const tasks = useMemo(() => resolveScriptTraceTasks(data, entries), [data, entries]);

  useEffect(() => {
    if (!loading && data && !data.stats.tasks && taskFilter && tasks.length > 0 && !tasks.includes(taskFilter)) {
      setTaskFilter("");
    }
  }, [data, loading, taskFilter, tasks]);

  const categoryCounts = useMemo(() => resolveScriptTraceCategoryCounts(data, entries), [data, entries]);

  const displayEntries = useMemo(
    () => (data && !data.page
      ? filterTraceEntries(entries, { category: categoryFilter, task: taskFilter, keyword: debouncedKeyword })
      : entries),
    [categoryFilter, data, debouncedKeyword, entries, taskFilter],
  );

  const activeSource = data?.source ?? (isLocked ? "snapshot" : "none");
  const activeSnapshotId = isLocked
    ? (lockedSnapshotId ?? "")
    : (data?.source === "snapshot" ? (data.snapshot?.snapshot_id ?? requestSnapshotId ?? "") : "");

  const canPaginateOlder = Boolean(
    pageInfo.has_more
    && (pageInfo.next_before_cursor !== null || pageInfo.next_before_seq !== null)
    && activeSource !== "none",
  );
  const canPaginateNewer = Boolean(
    pageInfo.has_newer
    && (pageInfo.next_after_cursor !== null || pageInfo.next_after_seq !== null)
    && activeSource !== "none",
  );

  const loadOlderEntries = useCallback(() => {
    if (loading || loadingOlder || loadingNewer || !canPaginateOlder || olderAbortRef.current || newerAbortRef.current) return;
    const generation = requestGenerationRef.current;
    const controller = new AbortController();
    olderAbortRef.current = controller;
    const prevCursor = pageInfo.next_before_cursor;
    const prevSeq = pageInfo.next_before_seq;

    setLoadingOlder(true);
    setOlderError("");

    fetchScriptTrace(
      { core_id: coreId, node_id: nodeId },
      {
        source: activeSource === "live" || activeSource === "snapshot" ? activeSource : "auto",
        snapshot_id: activeSource === "snapshot" ? (activeSnapshotId || null) : null,
        order: "desc",
        limit: SCRIPT_TRACE_DEFAULT_PAGE_SIZE,
        before_cursor: prevCursor,
        before_seq: prevSeq,
        task: taskFilter || null,
        kind: kindParam ?? null,
        q: debouncedKeyword || null,
        use_cache: true,
      },
      controller.signal,
    )
      .then((response) => {
        if (!mountedRef.current || controller.signal.aborted || generation !== requestGenerationRef.current) return;
        const nextPage = normalizeScriptTracePage(response, "desc");
        const { entries: merged, addedCount } = mergeScriptTraceEntries(entriesRef.current, response.entries, "append", "desc");
        entriesRef.current = merged;
        const cursorStuck = nextPage.next_before_cursor === prevCursor && nextPage.next_before_seq === prevSeq;
        setEntries((prev) => mergeScriptTraceEntries(prev, response.entries, "append", "desc").entries);
        setData((prev) => (prev ? {
          ...prev,
          stats: {
            ...prev.stats,
            bytes: Math.max(prev.stats.bytes, response.stats.bytes),
            returned_lines: merged.length,
            truncated: prev.stats.truncated || response.stats.truncated,
            valid_lines: response.stats.valid_lines ?? prev.stats.valid_lines,
            filtered_total: response.stats.filtered_total ?? prev.stats.filtered_total,
            first_ts: response.stats.first_ts ?? prev.stats.first_ts,
            last_ts: prev.stats.last_ts ?? response.stats.last_ts,
            tasks: response.stats.tasks ?? prev.stats.tasks,
            category_counts: response.stats.category_counts ?? prev.stats.category_counts,
          },
          warnings: response.warnings.length > 0 ? response.warnings : prev.warnings,
        } : response));
        setPageInfo((prev) => ({
          ...prev,
          has_more: nextPage.has_more && !(addedCount === 0 && cursorStuck),
          next_before_seq: nextPage.next_before_seq,
          next_before_cursor: nextPage.next_before_cursor,
        }));
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted || isAbortError(err) || generation !== requestGenerationRef.current) return;
        setOlderError(formatHttpErrorMessage(err, "加载更早日志失败"));
      })
      .finally(() => {
        if (olderAbortRef.current === controller) {
          olderAbortRef.current = null;
        }
        if (mountedRef.current && generation === requestGenerationRef.current) {
          setLoadingOlder(false);
        }
      });
  }, [
    activeSnapshotId,
    activeSource,
    canPaginateOlder,
    coreId,
    debouncedKeyword,
    kindParam,
    loading,
    loadingNewer,
    loadingOlder,
    nodeId,
    pageInfo.next_before_cursor,
    pageInfo.next_before_seq,
    taskFilter,
  ]);

  const loadNewerEntries = useCallback(() => {
    if (loading || loadingNewer || loadingOlder || !canPaginateNewer || newerAbortRef.current || olderAbortRef.current) return;
    const generation = requestGenerationRef.current;
    const controller = new AbortController();
    newerAbortRef.current = controller;
    const prevCursor = pageInfo.next_after_cursor;
    const prevSeq = pageInfo.next_after_seq;

    setLoadingNewer(true);
    setNewerError("");

    fetchScriptTrace(
      { core_id: coreId, node_id: nodeId },
      {
        source: activeSource === "live" || activeSource === "snapshot" ? activeSource : "auto",
        snapshot_id: activeSource === "snapshot" ? (activeSnapshotId || null) : null,
        order: "desc",
        limit: SCRIPT_TRACE_DEFAULT_PAGE_SIZE,
        after_cursor: prevCursor,
        after_seq: prevSeq,
        task: taskFilter || null,
        kind: kindParam ?? null,
        q: debouncedKeyword || null,
        use_cache: true,
      },
      controller.signal,
    )
      .then((response) => {
        if (!mountedRef.current || controller.signal.aborted || generation !== requestGenerationRef.current) return;
        const listEl = listRef.current;
        if (listEl) {
          pendingPrependScrollRef.current = {
            prevScrollHeight: listEl.scrollHeight,
            prevScrollTop: listEl.scrollTop,
          };
        }
        const nextPage = normalizeScriptTracePage(response, "desc");
        const { entries: merged, addedCount } = mergeScriptTraceEntries(entriesRef.current, response.entries, "prepend", "desc");
        entriesRef.current = merged;
        const cursorStuck = nextPage.next_after_cursor === prevCursor && nextPage.next_after_seq === prevSeq;
        if (addedCount > 0) {
          setAnchorIndexOffset((offset) => offset + addedCount);
        }
        setEntries((prev) => mergeScriptTraceEntries(prev, response.entries, "prepend", "desc").entries);
        setData((prev) => (prev ? {
          ...prev,
          stats: {
            ...prev.stats,
            bytes: Math.max(prev.stats.bytes, response.stats.bytes),
            returned_lines: merged.length,
            truncated: prev.stats.truncated || response.stats.truncated,
            valid_lines: response.stats.valid_lines ?? prev.stats.valid_lines,
            filtered_total: response.stats.filtered_total ?? prev.stats.filtered_total,
            first_ts: response.stats.first_ts ?? prev.stats.first_ts,
            last_ts: response.stats.last_ts ?? prev.stats.last_ts,
            tasks: response.stats.tasks ?? prev.stats.tasks,
            category_counts: response.stats.category_counts ?? prev.stats.category_counts,
          },
          warnings: response.warnings.length > 0 ? response.warnings : prev.warnings,
        } : response));
        setPageInfo((prev) => ({
          ...prev,
          has_newer: nextPage.has_newer && !(addedCount === 0 && cursorStuck),
          newer_count: nextPage.has_newer ? nextPage.newer_count : 0,
          next_after_seq: nextPage.next_after_seq,
          next_after_cursor: nextPage.next_after_cursor,
        }));
      })
      .catch((err) => {
        if (!mountedRef.current || controller.signal.aborted || isAbortError(err) || generation !== requestGenerationRef.current) return;
        setNewerError(formatHttpErrorMessage(err, "加载更新日志失败"));
      })
      .finally(() => {
        if (newerAbortRef.current === controller) {
          newerAbortRef.current = null;
        }
        if (mountedRef.current && generation === requestGenerationRef.current) {
          setLoadingNewer(false);
        }
      });
  }, [
    activeSnapshotId,
    activeSource,
    canPaginateNewer,
    coreId,
    debouncedKeyword,
    kindParam,
    loading,
    loadingNewer,
    loadingOlder,
    nodeId,
    pageInfo.next_after_cursor,
    pageInfo.next_after_seq,
    taskFilter,
  ]);

  useEffect(() => {
    if (!canPaginateOlder || loading || loadingOlder || loadingNewer || olderError || displayEntries.length === 0) return undefined;
    const listEl = listRef.current;
    const sentinelEl = sentinelRef.current;
    if (!listEl || !sentinelEl || typeof IntersectionObserver === "undefined") return undefined;

    const observer = new IntersectionObserver(
      (observerEntries) => {
        if (observerEntries.some((entry) => entry.isIntersecting)) {
          loadOlderEntries();
        }
      },
      { root: listEl, rootMargin: `${SCROLL_LOAD_THRESHOLD_PX}px 0px` },
    );
    observer.observe(sentinelEl);
    return () => observer.disconnect();
  }, [canPaginateOlder, displayEntries.length, loadOlderEntries, loading, loadingNewer, loadingOlder, olderError]);

  const handleListScroll = useCallback((event: React.UIEvent<HTMLDivElement>) => {
    const target = event.currentTarget;
    const currentTop = target.scrollTop;
    const prevTop = lastScrollTopRef.current;
    lastScrollTopRef.current = currentTop;
    if (loading || loadingOlder || loadingNewer) return;

    if (canPaginateNewer && !newerError && currentTop <= SCROLL_LOAD_THRESHOLD_PX && currentTop < prevTop) {
      loadNewerEntries();
      return;
    }

    if (canPaginateOlder && !olderError && target.scrollHeight > target.clientHeight) {
      const distanceToBottom = target.scrollHeight - currentTop - target.clientHeight;
      if (distanceToBottom <= SCROLL_LOAD_THRESHOLD_PX) {
        loadOlderEntries();
      }
    }
  }, [
    canPaginateNewer,
    canPaginateOlder,
    loadNewerEntries,
    loadOlderEntries,
    loading,
    loadingNewer,
    loadingOlder,
    newerError,
    olderError,
  ]);

  const handleListWheel = useCallback((event: React.WheelEvent<HTMLDivElement>) => {
    if (loading || loadingOlder || loadingNewer) return;
    const target = event.currentTarget;
    if (event.deltaY < 0 && canPaginateNewer && !newerError && target.scrollTop <= SCROLL_LOAD_THRESHOLD_PX) {
      loadNewerEntries();
      return;
    }
    if (event.deltaY > 0 && canPaginateOlder && !olderError) {
      const distanceToBottom = target.scrollHeight - target.scrollTop - target.clientHeight;
      if (distanceToBottom <= SCROLL_LOAD_THRESHOLD_PX) {
        loadOlderEntries();
      }
    }
  }, [
    canPaginateNewer,
    canPaginateOlder,
    loadNewerEntries,
    loadOlderEntries,
    loading,
    loadingNewer,
    loadingOlder,
    newerError,
    olderError,
  ]);

  const handleCheckLiveContinuation = useCallback(() => {
    if (isLocked || !activeAnchorReq) return;
    setRequestMode("live");
    setRequestSnapshotId(null);
    setActiveAnchorReq((prev) => (prev ? { ...prev, screenshotName: null } : prev));
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: false }));
  }, [activeAnchorReq, isLocked]);

  const resetAnchorState = useCallback(() => {
    setActiveAnchorReq(null);
    setAnchorBannerDismissed(false);
    onClearAnchor?.();
  }, [onClearAnchor]);

  const handleRefresh = useCallback(() => {
    resetAnchorState();
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: true, useCache: false }));
  }, [resetAnchorState]);

  const handleReturnToLatest = useCallback(() => {
    resetAnchorState();
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: false }));
  }, [resetAnchorState]);

  const handleSelectLive = useCallback(() => {
    if (isLocked) return;
    resetAnchorState();
    if (requestMode === "live" && data?.source === "live") {
      setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: true, useCache: false }));
      return;
    }
    setRequestMode("live");
    setRequestSnapshotId(null);
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: false }));
  }, [data?.source, isLocked, requestMode, resetAnchorState]);

  const handleSelectSnapshot = useCallback((snapshotId: string) => {
    if (!snapshotId || isLocked) return;
    resetAnchorState();
    setRequestMode("snapshot");
    setRequestSnapshotId(snapshotId);
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
  }, [isLocked, resetAnchorState]);

  const handleChangeCategory = useCallback((category: ScriptTraceCategoryFilter) => {
    if (category === categoryFilter) return;
    resetAnchorState();
    setCategoryFilter(category);
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
  }, [categoryFilter, resetAnchorState]);

  const handleChangeTask = useCallback((nextTask: string) => {
    if (nextTask === taskFilter) return;
    resetAnchorState();
    setTaskFilter(nextTask);
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
  }, [resetAnchorState, taskFilter]);

  const handleClearKeyword = useCallback(() => {
    setKeyword("");
    if (debouncedKeyword !== "") {
      setDebouncedKeyword("");
      resetAnchorState();
      setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
    }
  }, [debouncedKeyword, resetAnchorState]);

  const handleClearFilters = useCallback(() => {
    resetAnchorState();
    setCategoryFilter("all");
    setTaskFilter("");
    setKeyword("");
    setDebouncedKeyword("");
    setFetchControl((prev) => ({ nonce: prev.nonce + 1, refresh: false, useCache: true }));
  }, [resetAnchorState]);

  const handleCopyText = useCallback(async () => {
    if (!data || displayEntries.length === 0 || copyState === "copying") return;
    setCopyState("copying");
    setCopyError("");

    try {
      const text = buildClientTraceText(data, displayEntries, {
        task: taskFilter || undefined,
        kind: kindParam,
        keyword: debouncedKeyword.trim() || undefined,
      });
      await copyTextToClipboard(text);
      if (!mountedRef.current) return;
      setCopyState("copied");
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        if (mountedRef.current) setCopyState("idle");
      }, 1800);
    } catch (err) {
      if (!mountedRef.current) return;
      setCopyState("error");
      setCopyError(formatHttpErrorMessage(err, "复制失败"));
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        if (mountedRef.current) setCopyState("idle");
      }, 2800);
    }
  }, [copyState, data, debouncedKeyword, displayEntries, kindParam, taskFilter]);

  const hasFilters = categoryFilter !== "all" || Boolean(taskFilter) || Boolean(debouncedKeyword.trim());
  const emptyState = resolveTraceEmptyState(data, displayEntries.length, hasFilters);
  const warnings = data?.warnings ?? [];
  const truncated = Boolean(data?.stats.truncated);
  const activeAnchor = data?.anchor ?? null;
  const anchorBanner = activeAnchor && !anchorBannerDismissed
    ? formatAnchorBanner(activeAnchor, data?.stats, activeAnchorReq?.label)
    : null;
  const anchoredRowIndex = useMemo(
    () => findAnchoredEntryIndex(displayEntries, activeAnchor, anchorIndexOffset),
    [activeAnchor, anchorIndexOffset, displayEntries],
  );
  const statsSummary = formatTraceStatsSummary(displayEntries.length, data, hasFilters);

  const handleJumpToAnchor = useCallback(() => {
    const prefersReduced = typeof window !== "undefined"
      && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    scrollToAnchoredRow(prefersReduced ? "auto" : "smooth");
  }, [scrollToAnchoredRow]);

  return (
    <section
      className={`script-trace-panel is-${variant} ${className}`.trim()}
      aria-label="脚本执行日志"
      aria-busy={loading}
    >
      <div className="script-trace-toolbar">
        {!isLocked ? (
          <div className="script-trace-source-group">
            <div className="script-trace-source-seg" role="group" aria-label="日志来源">
              <button
                className={activeSource === "live" ? "active" : ""}
                type="button"
                aria-pressed={activeSource === "live"}
                disabled={loading}
                onClick={handleSelectLive}
              >
                实时抓取
              </button>
            </div>
            <label className="script-trace-snapshot-select">
              <span className="sr-only">选择历史留档</span>
              <select
                aria-label="历史留档快照"
                value={activeSnapshotId}
                disabled={loading || snapshots.length === 0}
                onChange={(event) => handleSelectSnapshot(event.target.value)}
              >
                {snapshots.length === 0 ? (
                  <option value="">暂无历史留档</option>
                ) : (
                  <>
                    {activeSource !== "snapshot" && (
                      <option value="">切换历史留档（{snapshots.length}）</option>
                    )}
                    {snapshots.map((item) => (
                      <option key={item.snapshot_id} value={item.snapshot_id}>
                        {formatSnapshotOptionLabel(item)}
                      </option>
                    ))}
                  </>
                )}
              </select>
            </label>
          </div>
        ) : hideLockedMeta ? (
          <div className="script-trace-locked-meta mono tabular-nums">
            <span>快照 {lockedSnapshotId}</span>
            {statsSummary && (
              <>
                <span aria-hidden="true">·</span>
                <span>{statsSummary}</span>
              </>
            )}
          </div>
        ) : (
          <div className="script-trace-locked-meta tabular-nums">
            {data?.snapshot ? (
              <>
                <span className="script-trace-cat-tag">
                  <span
                    className={`sq ${data.snapshot.category === "completed" ? "green" : "orange"}`}
                    aria-hidden="true"
                  />
                  <span>{formatSnapshotCategoryLabel(data.snapshot.category)}</span>
                </span>
                <span className="mono">{formatDateTime(data.snapshot.captured_at)}</span>
                {data.snapshot.reason && (
                  <span className="script-trace-meta-reason" title={data.snapshot.reason}>
                    {data.snapshot.rule_id || data.snapshot.reason}
                  </span>
                )}
              </>
            ) : (
              <span className="mono">快照 {lockedSnapshotId}</span>
            )}
          </div>
        )}

        <div className="script-trace-actions">
          {statsSummary && !(isLocked && hideLockedMeta) && (
            <span className="script-trace-stats mono tabular-nums">{statsSummary}</span>
          )}
          <button
            className="secondary-button script-trace-action-btn"
            type="button"
            disabled={loading}
            onClick={handleRefresh}
          >
            <RefreshCw size={13} className={loading ? "is-spinning" : ""} aria-hidden="true" />
            <span>刷新</span>
          </button>
          <button
            className={`secondary-button script-trace-action-btn ${copyState === "copied" ? "is-copied" : ""}`.trim()}
            type="button"
            disabled={loading || !data || displayEntries.length === 0 || copyState === "copying"}
            onClick={() => void handleCopyText()}
          >
            {copyState === "copied" ? (
              <Check size={13} aria-hidden="true" />
            ) : (
              <Copy size={13} aria-hidden="true" />
            )}
            <span>{copyState === "copied" ? "已复制" : "复制纯文本"}</span>
          </button>
        </div>
      </div>

      {!isLocked && data?.source === "snapshot" && data.snapshot && (
        <div className="script-trace-snapshot-bar tabular-nums">
          <span className="script-trace-cat-tag">
            <span
              className={`sq ${data.snapshot.category === "completed" ? "green" : "orange"}`}
              aria-hidden="true"
            />
            <span>{formatSnapshotCategoryLabel(data.snapshot.category)}</span>
          </span>
          <span className="mono">{formatDateTime(data.snapshot.captured_at)}</span>
          {data.snapshot.rule_id && <span className="mono">{data.snapshot.rule_id}</span>}
          {data.snapshot.reason && <span className="script-trace-meta-reason">{data.snapshot.reason}</span>}
          <span className="mono">{data.snapshot.line_count} 条</span>
        </div>
      )}

      {anchorBanner && (
        <div
          className={`script-trace-anchor-bar ${anchorBanner.matched ? "is-matched" : "is-unmatched"}`}
          role="status"
          aria-live="polite"
        >
          <div className="script-trace-anchor-copy tabular-nums">
            <span className={`sq ${anchorBanner.matched ? "orange" : "yellow"}`} aria-hidden="true" />
            {anchorBanner.matched ? (
              <>
                <strong>{anchorBanner.headline}</strong>
                {anchorBanner.matchMeta && (
                  <span className="script-trace-anchor-meta mono">{anchorBanner.matchMeta}</span>
                )}
                {anchorBanner.deltaLabel && (
                  <span className="script-trace-anchor-delta">{anchorBanner.deltaLabel}</span>
                )}
              </>
            ) : (
              <span>{anchorBanner.unmatchedMessage}</span>
            )}
          </div>
          <div className="script-trace-anchor-actions">
            {anchorBanner.matched ? (
              <>
                <button
                  className="script-trace-inline-btn"
                  type="button"
                  disabled={loading || anchoredRowIndex < 0}
                  onClick={handleJumpToAnchor}
                >
                  <Crosshair size={12} aria-hidden="true" />
                  <span>回到定位点</span>
                </button>
                {!isLocked && activeSource === "snapshot" && !pageInfo.has_newer && data?.online && data?.capability_supported && data?.node_running !== false && (
                  <button
                    className="script-trace-inline-btn"
                    type="button"
                    disabled={loading}
                    onClick={handleCheckLiveContinuation}
                  >
                    <ArrowUp size={12} aria-hidden="true" />
                    <span>实时查后续</span>
                  </button>
                )}
                <button
                  className="script-trace-inline-btn"
                  type="button"
                  disabled={loading}
                  onClick={handleReturnToLatest}
                >
                  <span>回到最新</span>
                </button>
              </>
            ) : (
              <button
                className="script-trace-inline-btn"
                type="button"
                onClick={() => {
                  setAnchorBannerDismissed(true);
                  onClearAnchor?.();
                }}
              >
                <span>关闭提示</span>
              </button>
            )}
          </div>
        </div>
      )}

      {(warnings.length > 0 || truncated || copyError) && (
        <div className="script-trace-warnings" role="status">
          {warnings.map((warning, idx) => (
            <div className="script-trace-warning-line" key={`${warning}-${idx}`}>
              <AlertTriangle size={13} aria-hidden="true" />
              <span>{warning}</span>
            </div>
          ))}
          {truncated && data && (
            <div className="script-trace-warning-line tabular-nums">
              <AlertTriangle size={13} aria-hidden="true" />
              <span>
                {activeSource === "snapshot"
                  ? `该留档抓取时已达单份上限（${displayEntries.length.toLocaleString("en-US")} / ${(data.stats.valid_lines ?? data.stats.total_lines).toLocaleString("en-US")} 条 · ${formatTraceBytes(data.stats.bytes)}），更早日志未收录；可在「设置 → 控制台与安全 → 脚本执行日志留档」调大上限。`
                  : `已达实时抓取或客机双槽上限（${displayEntries.length.toLocaleString("en-US")} / ${(data.stats.valid_lines ?? data.stats.total_lines).toLocaleString("en-US")} 条 · ${formatTraceBytes(data.stats.bytes)}），更早日志未收录或已被覆盖。`}
              </span>
            </div>
          )}
          {copyError && (
            <div className="script-trace-warning-line is-error">
              <AlertTriangle size={13} aria-hidden="true" />
              <span>{copyError}</span>
            </div>
          )}
        </div>
      )}

      <div className="script-trace-filters">
        <div className="script-trace-kind-bar" role="group" aria-label="动作类型筛选">
          {SCRIPT_TRACE_KIND_FILTERS.map((item) => {
            const count = categoryCounts[item.value];
            const active = categoryFilter === item.value;
            return (
              <button
                key={item.value}
                className={active ? "active" : ""}
                type="button"
                aria-pressed={active}
                onClick={() => handleChangeCategory(item.value)}
              >
                <span>{item.label}</span>
                <em className="tabular-nums">{count.toLocaleString("en-US")}</em>
              </button>
            );
          })}
        </div>

        <div className="script-trace-search-row">
          <select
            aria-label="按任务筛选"
            value={taskFilter}
            disabled={tasks.length === 0 && !taskFilter}
            onChange={(event) => handleChangeTask(event.target.value)}
          >
            <option value="">全部任务</option>
            {taskFilter && !tasks.includes(taskFilter) && (
              <option value={taskFilter}>{taskFilter}</option>
            )}
            {tasks.map((task) => (
              <option key={task} value={task}>
                {task}
              </option>
            ))}
          </select>

          <div className="script-trace-keyword-wrap">
            <Search size={13} className="script-trace-keyword-icon" aria-hidden="true" />
            <input
              type="search"
              aria-label="关键字过滤"
              value={keyword}
              placeholder="筛选关键字、坐标、标签…"
              onChange={(event) => setKeyword(event.target.value)}
            />
            {keyword && (
              <button
                className="script-trace-keyword-clear"
                type="button"
                title="清空关键字"
                aria-label="清空关键字"
                onClick={handleClearKeyword}
              >
                <X size={12} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
      </div>

      {error && !loading ? (
        <div className="script-trace-state is-error" role="alert">
          <AlertTriangle size={16} aria-hidden="true" />
          <div className="script-trace-state-text">
            <strong>读取脚本日志失败</strong>
            <span>{error}</span>
          </div>
          <button className="secondary-button script-trace-action-btn" type="button" onClick={handleRefresh}>
            重试
          </button>
        </div>
      ) : loading && !data ? (
        <div className="script-trace-skeleton" aria-label="正在加载脚本日志">
          {Array.from({ length: 6 }).map((_, index) => (
            <div className="script-trace-skeleton-row" key={index}>
              <span className="sk-time" />
              <span className="sk-kind" />
              <span className="sk-body" style={{ width: `${52 + ((index * 13) % 34)}%` }} />
            </div>
          ))}
        </div>
      ) : displayEntries.length === 0 ? (
        <div className="script-trace-state">
          <div className="script-trace-state-text">
            <strong>{emptyState.title}</strong>
            <span>{emptyState.detail}</span>
          </div>
          {emptyState.canClearFilter && (
            <button className="secondary-button script-trace-action-btn" type="button" onClick={handleClearFilters}>
              清空筛选
            </button>
          )}
        </div>
      ) : (
        <div className="script-trace-feed">
          {pageInfo.has_newer && (
            <div className="script-trace-newer-bar tabular-nums" role="status">
              <span className="script-trace-newer-copy">
                {loadingNewer ? (
                  <>
                    <Loader2 size={13} className="script-trace-spinner" aria-hidden="true" />
                    <span>正在加载更新日志…</span>
                  </>
                ) : newerError ? (
                  <span className="script-trace-inline-error">{newerError}</span>
                ) : (
                  <span>
                    {pageInfo.newer_count > 0
                      ? `上方还有 ${pageInfo.newer_count.toLocaleString("en-US")} 条更新日志（上滚自动加载）`
                      : "上方还有更新日志（上滚自动加载）"}
                  </span>
                )}
              </span>
              <div className="script-trace-newer-actions">
                <button
                  className="script-trace-inline-btn"
                  type="button"
                  disabled={loading || loadingNewer || loadingOlder || !canPaginateNewer}
                  onClick={loadNewerEntries}
                >
                  <ArrowUp size={12} aria-hidden="true" />
                  <span>{newerError ? "重试加载更新" : `加载更新 ${SCRIPT_TRACE_DEFAULT_PAGE_SIZE} 条`}</span>
                </button>
                <button
                  className="script-trace-inline-btn"
                  type="button"
                  disabled={loading}
                  onClick={handleReturnToLatest}
                >
                  <span>回到最新</span>
                </button>
              </div>
            </div>
          )}

          <div
            ref={listRef}
            className={`script-trace-list ${loading ? "is-refreshing" : ""}`.trim()}
            role="list"
            aria-label="轨迹条目"
            onScroll={handleListScroll}
            onWheel={handleListWheel}
          >
            {displayEntries.map((entry, idx) => {
              const tone = resolveTraceEntryTone(entry);
              const summary = formatTraceEntrySummary(entry);
              const stamp = resolveTraceEntryTime(entry);
              const kindLabel = resolveTraceKindLabel(String(entry.k ?? ""));
              const taskLabel = typeof entry.task === "string" ? entry.task.trim() : "";
              const anchored = isAnchoredTraceEntry(entry, idx, activeAnchor, anchorIndexOffset);
              const rowKey = typeof entry.seq === "number" && Number.isFinite(entry.seq)
                ? `seq-${entry.seq}`
                : `${stamp}-${entry.k ?? ""}-${idx}`;

              return (
                <div
                  className={`script-trace-row is-${tone} ${anchored ? "is-anchored" : ""}`.trim()}
                  role="listitem"
                  key={rowKey}
                  data-trace-anchored={anchored ? "true" : undefined}
                >
                  <div className="script-trace-row-meta mono tabular-nums">
                    <span className="script-trace-time">{stamp}</span>
                    {entry.seq !== undefined && (
                      <span className="script-trace-seq">#{entry.seq}</span>
                    )}
                    <span className={`script-trace-kind is-${tone}`}>{kindLabel}</span>
                    {anchored && (
                      <span className="script-trace-anchor-badge">
                        <span className="sq orange" aria-hidden="true" />
                        <span>定位点</span>
                      </span>
                    )}
                    {taskLabel && (
                      <span className="script-trace-task" title={taskLabel}>
                        {taskLabel}
                      </span>
                    )}
                  </div>

                  <div className="script-trace-row-body tabular-nums">
                    <span className="script-trace-primary mono">{summary.primary}</span>
                    {summary.badge && (
                      <span className={`script-trace-result is-${summary.badge === "HIT" ? "hit" : "miss"}`}>
                        {summary.badge}
                      </span>
                    )}
                    {summary.slowWaitLabel && (
                      <span className="script-trace-slow-wait mono">{summary.slowWaitLabel}</span>
                    )}
                    {summary.repeatChip && (
                      <span className="script-trace-repeat mono">{summary.repeatChip}</span>
                    )}
                    {summary.secondary && (
                      <span className="script-trace-secondary mono">{summary.secondary}</span>
                    )}
                  </div>
                </div>
              );
            })}

            {canPaginateOlder && !loading && !olderError && (
              <div ref={sentinelRef} className="script-trace-sentinel" aria-hidden="true" />
            )}

            <div className="script-trace-footer tabular-nums" role="status">
              {loadingOlder ? (
                <span className="script-trace-footer-status">
                  <Loader2 size={13} className="script-trace-spinner" aria-hidden="true" />
                  <span>正在加载更早日志…</span>
                </span>
              ) : olderError ? (
                <div className="script-trace-footer-error">
                  <span className="script-trace-inline-error">{olderError}</span>
                  <button className="script-trace-inline-btn" type="button" onClick={loadOlderEntries}>
                    <span>重试加载更早日志</span>
                  </button>
                </div>
              ) : canPaginateOlder ? (
                <button
                  className="script-trace-inline-btn"
                  type="button"
                  disabled={loading || loadingNewer || loadingOlder}
                  onClick={loadOlderEntries}
                >
                  <ArrowDown size={12} aria-hidden="true" />
                  <span>加载更早 {SCRIPT_TRACE_DEFAULT_PAGE_SIZE} 条</span>
                </button>
              ) : (
                <span className="script-trace-footer-done">
                  已加载全部 {displayEntries.length.toLocaleString("en-US")} 条
                  {truncated
                    ? (activeSource === "snapshot" ? "（该留档已达抓取上限）" : "（已达实时/双槽上限）")
                    : ""}
                </span>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
